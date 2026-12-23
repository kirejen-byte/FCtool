"""Unidirectional HTTP beacon client for FCToolPilot.

Posts gzipped pre-aggregated ``IngestPayload`` dicts to ``POST /v1/ingest``
on FCToolHub. Silent while idle (periodic heartbeat only), honors
``X-FCT-Interval-Ms`` adaptive cadence, stores/sends ``X-FCT-Beacon-Token``
per ``(hub_url, room_code, pilot_name)``, enforces HTTPS (loopback HTTP only),
refuses redirects, applies random 0-5 s connect jitter on MOTD auto-link,
requeues transient failures, hard-stops on 401/410, and records a bounded
Outbound Data Inspector ring buffer so pilots can verify every packet sent.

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
        on_room_closed: Callable[[str], None] | None = None,
        heartbeat_interval_s: float = 15.0,
        jitter_range: tuple[float, float] = (0.0, 5.0),
        inspector_size: int = 30,
        session: requests.Session | None = None,
    ) -> None:
        self.collector = collector
        self.client_ver = str(client_ver or "pilot-0.1.0")
        self._on_status = on_status
        self._on_room_closed = on_room_closed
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
        self._terminal_state: str = ""   # "closed" | "invalid_code" | "insecure_url" | ""
        self._next_send_at: float = 0.0
        self._last_send_at: float = 0.0
        self._backoff_idx: int = 0
        self._beacon_tokens: dict[tuple[str, str, str], str] = {}

        self.adaptive_interval_ms: int = 1500
        self.packets_sent: int = 0
        self.packets_failed: int = 0
        self.last_http_status: int | None = None
        self.last_error: str = ""
        self._inspector: deque[dict[str, Any]] = deque(maxlen=max(1, int(inspector_size)))

    # -- internal helpers ---------------------------------------------------

    def _is_ready_locked(self) -> bool:
        return bool(
            self._enabled
            and self._hub_url
            and self._room_code
            and self._pilot_name
            and not self._terminal_state
        )

    def _sync_collector_active(self, ready: bool, *, clear_now: bool = False) -> None:
        if clear_now:
            self.collector.clear()
        self.collector.set_active(ready)

    def _clear_token_locked(self, hub_url: str, room_code: str, pilot_name: str) -> None:
        if hub_url or room_code or pilot_name:
            self._beacon_tokens.pop((hub_url, room_code, pilot_name), None)

    # -- configuration ------------------------------------------------------

    def configure(
        self,
        hub_url: str,
        pilot_name: str,
        enabled: bool = True,
    ) -> None:
        clean_url = (hub_url or "").strip().rstrip("/")
        clean_pilot = (pilot_name or "").strip()
        url_ok = True
        url_err = ""
        if clean_url:
            url_ok, url_err = hp.is_valid_hub_url(clean_url)

        clear_collector = False
        with self._lock:
            old_url = self._hub_url
            old_pilot = self._pilot_name
            old_code = self._room_code
            old_enabled = self._enabled

            changed_identity = (
                (bool(old_url) and clean_url != old_url)
                or (bool(old_pilot) and clean_pilot.casefold() != old_pilot.casefold())
            )
            if changed_identity or (old_enabled and not bool(enabled)):
                clear_collector = True
                self._clear_token_locked(old_url, old_code, old_pilot)
                self._beacon_tokens.clear()

            changed = (
                clean_url != old_url
                or clean_pilot != old_pilot
                or bool(enabled) != old_enabled
            )
            self._hub_url = clean_url
            self._pilot_name = clean_pilot
            self._enabled = bool(enabled)

            if clean_url and not url_ok:
                self._terminal_state = "insecure_url"
                self.last_error = url_err
                clear_collector = True
                log.warning("[beacon] rejected hub url: %s", url_err)
            elif changed:
                self._backoff_idx = 0
                if clean_url:
                    self._terminal_state = ""
                    self.last_error = ""
            ready = self._is_ready_locked()

        self.collector.set_pilot_filter(clean_pilot)
        self._sync_collector_active(ready, clear_now=clear_collector)
        self._wake.set()
        self._emit_status()

    def link_code(self, code: str, *, from_motd: bool = False) -> None:
        clean = hp.normalize_member_code(code)
        if not clean:
            self.unlink()
            return
        if not hp.is_valid_header_code(clean):
            log.warning("[beacon] rejected non-ASCII or malformed room code")
            with self._lock:
                self._room_code = ""
                self._terminal_state = "invalid_code"
                self.last_error = "invalid room code format"
                self._beacon_tokens.clear()
            self._sync_collector_active(False, clear_now=True)
            self._wake.set()
            self._emit_status()
            return

        jitter = 0.0
        if from_motd and self._jitter_range[1] > self._jitter_range[0]:
            jitter = random.uniform(*self._jitter_range)

        clear_collector = False
        with self._lock:
            old_code = self._room_code
            if old_code and old_code != clean:
                clear_collector = True
                self._clear_token_locked(self._hub_url, old_code, self._pilot_name)
                self._beacon_tokens.clear()
            self._room_code = clean
            if self._terminal_state in ("closed", "invalid_code"):
                self._terminal_state = ""
                self.last_error = ""
            self._backoff_idx = 0
            self._last_send_at = 0.0
            self._next_send_at = time.monotonic() + jitter
            ready = self._is_ready_locked()

        self._sync_collector_active(ready, clear_now=clear_collector)
        self._wake.set()
        self._emit_status()

    def unlink(self) -> None:
        with self._lock:
            self._clear_token_locked(self._hub_url, self._room_code, self._pilot_name)
            self._beacon_tokens.clear()
            self._room_code = ""
            if self._terminal_state in ("closed", "invalid_code"):
                self._terminal_state = ""
            self._backoff_idx = 0
            self.last_error = ""
            self.last_http_status = None
        self._sync_collector_active(False, clear_now=True)
        self._wake.set()
        self._emit_status()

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
            log.warning("[beacon] on_status callback raised", exc_info=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._wake.clear()
                wait_s = self._step()
                if wait_s > 0.0:
                    self._wake.wait(timeout=wait_s)
            except Exception as exc:
                log.warning("[beacon] worker loop error: %s: %s",
                            type(exc).__name__, exc, exc_info=True)
                self._wake.wait(timeout=2.0)

    def send_once(self, *, force_heartbeat: bool = False) -> int | None:
        """Synchronously attempt one send (used by worker and tests)."""
        with self._lock:
            enabled = self._enabled
            hub_url = self._hub_url
            room_code = self._room_code
            pilot = self._pilot_name
            terminal = self._terminal_state
            interval_ms = self.adaptive_interval_ms
            token_key = (hub_url, room_code, pilot)
            beacon_token = self._beacon_tokens.get(token_key, "")
        if not (enabled and hub_url and room_code and pilot) or terminal:
            return None

        if not hp.is_valid_header_code(room_code):
            log.warning("[beacon] refusing to send invalid non-ASCII room code")
            with self._lock:
                self._room_code = ""
                self._terminal_state = "invalid_code"
                self.last_error = "invalid room code format"
                self._beacon_tokens.clear()
            self._sync_collector_active(False, clear_now=True)
            self._emit_status()
            return 401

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
                self.last_http_status = 413
            self._emit_status()
            return 413

        url = f"{hub_url}/v1/ingest"
        headers = {
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
            "X-FCT-Code": room_code,
        }
        if beacon_token:
            headers["X-FCT-Beacon-Token"] = beacon_token

        status: int | None = None
        err = ""
        retry_after_s = 0.0
        new_token = ""
        transient = False
        try:
            resp = self._session.post(
                url,
                data=body,
                headers=headers,
                timeout=(4.0, 8.0),
                allow_redirects=False,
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
                raw_tok = resp.headers.get("X-FCT-Beacon-Token")
                if raw_tok and isinstance(raw_tok, str):
                    cand = raw_tok.strip()
                    if 1 <= len(cand) <= 64 and all(33 <= ord(ch) <= 126 for ch in cand):
                        new_token = cand
                    else:
                        log.warning("[beacon] ignored malformed X-FCT-Beacon-Token header")
            elif 300 <= status < 400:
                err = f"redirect refused (HTTP {status})"
                log.warning("[beacon] hub returned redirect HTTP %d; refusing to follow", status)
            elif status == 429:
                transient = True
                ra = resp.headers.get("Retry-After")
                if ra:
                    try:
                        retry_after_s = max(1.0, min(60.0, float(ra)))
                    except ValueError:
                        retry_after_s = 5.0
                else:
                    retry_after_s = 5.0
                err = "rate limited"
                log.warning("[beacon] HTTP 429 rate limited; retry after %.1fs", retry_after_s)
            elif status == 410:
                err = "room closed"
                log.warning("[beacon] HTTP 410 room closed")
            elif status == 401:
                err = "invalid code"
                log.warning("[beacon] HTTP 401 invalid code")
            elif status >= 500:
                transient = True
                err = f"HTTP {status}"
                log.warning("[beacon] HTTP %d server error; will retry", status)
            else:
                err = f"HTTP {status}"
                log.warning("[beacon] HTTP %d ingest error", status)
        except requests.RequestException as exc:
            transient = True
            err = type(exc).__name__
            log.warning("[beacon] request failed: %s", err)

        now = time.monotonic()
        closed_code = ""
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
                if new_token and self._hub_url == hub_url and self._room_code == room_code and self._pilot_name == pilot:
                    self._beacon_tokens[token_key] = new_token
            elif status == 410:
                self.packets_failed += 1
                self._terminal_state = "closed"
                closed_code = self._room_code
                self._room_code = ""
                self._clear_token_locked(hub_url, room_code, pilot)
                self._beacon_tokens.clear()
            elif status == 401:
                self.packets_failed += 1
                self._terminal_state = "invalid_code"
                self._room_code = ""
                self._clear_token_locked(hub_url, room_code, pilot)
                self._beacon_tokens.clear()
            elif status == 429:
                self.packets_failed += 1
                self._next_send_at = now + retry_after_s
            else:
                self.packets_failed += 1
                delay = _BACKOFF_STEPS_S[min(self._backoff_idx, len(_BACKOFF_STEPS_S) - 1)]
                self._backoff_idx = min(self._backoff_idx + 1, len(_BACKOFF_STEPS_S) - 1)
                self._next_send_at = now + delay

        if status == 410:
            self._sync_collector_active(False, clear_now=True)
            cb_closed = self._on_room_closed
            if cb_closed is not None:
                try:
                    cb_closed(closed_code or room_code)
                except Exception:
                    log.warning("[beacon] on_room_closed callback raised", exc_info=True)
        elif status == 401:
            self._sync_collector_active(False, clear_now=True)
        elif transient:
            # Preserve all telemetry across transient failures (429 / 5xx / network).
            self.collector.requeue_payload(payload)

        self._emit_status()
        return status

    def _step(self) -> float:
        now = time.monotonic()
        with self._lock:
            ready = self._is_ready_locked()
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

        status = self.send_once(force_heartbeat=not has_activity and due_heartbeat)
        # P6: fast-drain episodes ONLY when the immediately preceding send returned 204.
        if status == 204 and self.collector.has_pending_episodes():
            with self._lock:
                self._next_send_at = time.monotonic() + 0.1
            return 0.1
        with self._lock:
            wait = max(0.0, self._next_send_at - time.monotonic())
        return min(wait if wait > 0.0 else interval_s, 1.0)
