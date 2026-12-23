"""Unidirectional HTTP beacon client for FCToolPilot.

Posts gzipped pre-aggregated ``IngestPayload`` dicts to ``POST /v1/ingest``
on FCToolHub. Silent while idle (periodic heartbeat only), honors
``X-FCT-Interval-Ms`` adaptive cadence, applies random 0-5 s connect jitter
on MOTD auto-link, hard-stops on 401/410, and records a bounded Outbound
Data Inspector ring buffer so pilots can verify every packet sent.

Zero Tk; communicates status via optional ``on_status(dict)`` callback.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable

import requests

import hub_protocol as hp
from telemetry_collector import TelemetryCollector

log = logging.getLogger(__name__)

_BACKOFF_STEPS_S = (2.0, 4.0, 8.0, 15.0, 30.0)


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S UTC")


class BeaconClient:
    """Daemon worker pushing telemetry rollups to FCToolHub ingest port."""

    def __init__(
        self,
        collector: TelemetryCollector,
        client_ver: str = "pilot-0.1.0",
        *,
        on_status: Callable[[dict[str, Any]], None] | None = None,
        heartbeat_interval_s: float = 15.0,
        jitter_range: tuple[float, float] = (0.0, 5.0),
        inspector_size: int = 30,
        session: requests.Session | None = None,
    ) -> None:
        self.collector = collector
        self.client_ver = str(client_ver or "pilot-0.1.0")
        self._on_status = on_status
        self.heartbeat_interval_s = max(5.0, float(heartbeat_interval_s))
        self._jitter_range = (max(0.0, float(jitter_range[0])),
                              max(0.0, float(jitter_range[1])))
        self._session = session or requests.Session()

        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self._hub_url: str = ""
        self._room_code: str = ""
        self._pilot_name: str = ""
        self._enabled: bool = True
        self._terminal_state: str = ""   # "closed" | "invalid_code" | ""
        self._next_send_at: float = 0.0
        self._last_send_at: float = 0.0
        self._backoff_idx: int = 0

        self.adaptive_interval_ms: int = 1500
        self.packets_sent: int = 0
        self.packets_failed: int = 0
        self.last_http_status: int | None = None
        self.last_error: str = ""
        self._inspector: deque[dict[str, Any]] = deque(maxlen=max(1, int(inspector_size)))

    # -- configuration ------------------------------------------------------

    def configure(
        self,
        hub_url: str,
        pilot_name: str,
        enabled: bool = True,
    ) -> None:
        clean_url = (hub_url or "").strip().rstrip("/")
        clean_pilot = (pilot_name or "").strip()
        with self._lock:
            changed = (
                clean_url != self._hub_url
                or clean_pilot != self._pilot_name
                or bool(enabled) != self._enabled
            )
            self._hub_url = clean_url
            self._pilot_name = clean_pilot
            self._enabled = bool(enabled)
            if changed:
                self._backoff_idx = 0
                if clean_url:
                    self._terminal_state = ""
        self._wake.set()
        self._emit_status()

    def link_code(self, code: str, *, from_motd: bool = False) -> None:
        clean = hp.normalize_member_code(code)
        if not clean:
            self.unlink()
            return
        jitter = 0.0
        if from_motd and self._jitter_range[1] > self._jitter_range[0]:
            jitter = random.uniform(*self._jitter_range)
        with self._lock:
            self._room_code = clean
            self._terminal_state = ""
            self._backoff_idx = 0
            self._last_send_at = 0.0
            self._next_send_at = time.monotonic() + jitter
        self._wake.set()
        self._emit_status(state="linked")

    def unlink(self) -> None:
        with self._lock:
            self._room_code = ""
            self._terminal_state = ""
            self._backoff_idx = 0
        self._wake.set()
        self._emit_status(state="idle")

    def trigger_flush(self) -> None:
        """Wake worker immediately (e.g., scout pressed Send to FC)."""
        with self._lock:
            self._next_send_at = 0.0
        self._wake.set()

    def inspect_recent(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._inspector)

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            if not self._enabled:
                state = "disabled"
            elif self._terminal_state:
                state = self._terminal_state
            elif not self._hub_url:
                state = "no_url"
            elif not self._pilot_name:
                state = "no_pilot"
            elif not self._room_code:
                state = "waiting"
            else:
                state = "linked"
            return {
                "state": state,
                "hub_url": self._hub_url,
                "room_code": self._room_code,
                "pilot_name": self._pilot_name,
                "adaptive_interval_ms": self.adaptive_interval_ms,
                "packets_sent": self.packets_sent,
                "packets_failed": self.packets_failed,
                "last_http_status": self.last_http_status,
                "last_error": self.last_error,
            }

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="pilot-beacon"
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        t = self._thread
        self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        try:
            self._session.close()
        except Exception:
            pass

    # -- worker -------------------------------------------------------------

    def _emit_status(self, *, state: str | None = None) -> None:
        cb = self._on_status
        if cb is None:
            return
        snap = self.status_snapshot()
        if state is not None:
            snap["state"] = state
        try:
            cb(snap)
        except Exception:
            log.debug("[beacon] on_status callback raised", exc_info=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            wait_s = self._step()
            if wait_s > 0.0:
                self._wake.wait(timeout=wait_s)

    def send_once(self, *, force_heartbeat: bool = False) -> int | None:
        """Synchronously attempt one send (used by worker and tests)."""
        with self._lock:
            enabled = self._enabled
            hub_url = self._hub_url
            room_code = self._room_code
            pilot = self._pilot_name
            terminal = self._terminal_state
            interval_ms = self.adaptive_interval_ms
        if not (enabled and hub_url and room_code and pilot) or terminal:
            return None

        payload = self.collector.pop_payload(
            code=room_code,
            pilot=pilot,
            client_ver=self.client_ver,
            window_ms=interval_ms,
            force_heartbeat=force_heartbeat,
        )
        if payload is None:
            return None

        body = hp.encode_ingest_gzip(payload)
        if len(body) > hp.MAX_INGEST_BYTES:
            log.warning("[beacon] gzipped payload exceeded %d bytes (%d); dropping",
                        hp.MAX_INGEST_BYTES, len(body))
            with self._lock:
                self.packets_failed += 1
                self.last_error = "payload too large"
            self._emit_status()
            return 413

        url = f"{hub_url}/v1/ingest"
        headers = {
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
            "X-FCT-Code": room_code,
        }
        status: int | None = None
        err = ""
        retry_after_s = 0.0
        try:
            resp = self._session.post(
                url, data=body, headers=headers, timeout=(4.0, 8.0)
            )
            status = resp.status_code
            if status == 204:
                raw_interval = resp.headers.get("X-FCT-Interval-Ms")
                if raw_interval:
                    try:
                        parsed = int(raw_interval)
                        with self._lock:
                            self.adaptive_interval_ms = max(1000, min(10_000, parsed))
                    except ValueError:
                        pass
            elif status == 429:
                ra = resp.headers.get("Retry-After")
                if ra:
                    try:
                        retry_after_s = max(1.0, min(60.0, float(ra)))
                    except ValueError:
                        retry_after_s = 5.0
                else:
                    retry_after_s = 5.0
                err = "rate limited"
            elif status == 410:
                err = "room closed"
            elif status == 401:
                err = "invalid code"
            else:
                err = f"HTTP {status}"
        except requests.RequestException as exc:
            err = type(exc).__name__

        now = time.monotonic()
        with self._lock:
            self.last_http_status = status
            self.last_error = err
            self._inspector.append({
                "utc": _utc_stamp(),
                "status": status if status is not None else 0,
                "bytes_gz": len(body),
                "payload": payload,
            })
            if status == 204:
                self.packets_sent += 1
                self._backoff_idx = 0
                self._last_send_at = now
                self._next_send_at = now + (self.adaptive_interval_ms / 1000.0)
            elif status == 410:
                self.packets_failed += 1
                self._terminal_state = "closed"
                self._room_code = ""
            elif status == 401:
                self.packets_failed += 1
                self._terminal_state = "invalid_code"
            elif status == 429:
                self.packets_failed += 1
                self._next_send_at = now + retry_after_s
            else:
                self.packets_failed += 1
                delay = _BACKOFF_STEPS_S[min(self._backoff_idx, len(_BACKOFF_STEPS_S) - 1)]
                self._backoff_idx = min(self._backoff_idx + 1, len(_BACKOFF_STEPS_S) - 1)
                self._next_send_at = now + delay
                # Preserve scout episodes across transient network outages.
                ep = payload.get("scout_episode")
                if isinstance(ep, dict):
                    self.collector.queue_scout_episode(ep)

        self._emit_status()
        return status

    def _step(self) -> float:
        now = time.monotonic()
        with self._lock:
            ready = (
                self._enabled
                and bool(self._hub_url)
                and bool(self._room_code)
                and bool(self._pilot_name)
                and not self._terminal_state
            )
            next_at = self._next_send_at
            last_at = self._last_send_at
            interval_s = self.adaptive_interval_ms / 1000.0

        if not ready:
            return 1.0

        if now < next_at:
            return min(next_at - now, 1.0)

        has_activity = self.collector.has_activity()
        due_heartbeat = (last_at <= 0.0) or ((now - last_at) >= self.heartbeat_interval_s)
        if not has_activity and not due_heartbeat:
            return min(0.5, max(0.1, self.heartbeat_interval_s - (now - last_at)))

        self.send_once(force_heartbeat=not has_activity and due_heartbeat)
        if self.collector.has_pending_episodes():
            with self._lock:
                self._next_send_at = time.monotonic() + 0.1
            return 0.1
        return min(interval_s, 1.0)
