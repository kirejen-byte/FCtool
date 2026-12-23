"""Bidirectional FC control and SSE streaming client for FCTool.

Uses ``requests`` only (zero new PyInstaller dependencies). Connects to
FCToolHub's private FC control port (``127.0.0.1:8202`` or tailnet URL)
using either an org FC API key (``fctk_...``) or a per-room ``fc_code``
secret.
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Any, Callable

import requests

log = logging.getLogger(__name__)

_RECONNECT_STEPS_S = (1.0, 2.0, 4.0, 8.0, 15.0)


class HubClientError(RuntimeError):
    """Raised when an FC REST call fails."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}" if status else detail)
        self.status = int(status)
        self.detail = str(detail)


class HubClient:
    """Thread-safe REST + SSE client for FCToolHub FC endpoints."""

    def __init__(self, hub_url: str = "", token: str = "") -> None:
        self._lock = threading.Lock()
        self._hub_url = (hub_url or "").strip().rstrip("/")
        self._token = (token or "").strip()
        self._session = requests.Session()

        self._stream_stop: threading.Event | None = None
        self._stream_thread: threading.Thread | None = None
        self._stream_resp: requests.Response | None = None
        self._stream_room_id: str = ""

    # -- configuration ------------------------------------------------------

    def configure(self, hub_url: str, token: str) -> None:
        with self._lock:
            self._hub_url = (hub_url or "").strip().rstrip("/")
            self._token = (token or "").strip()

    @property
    def hub_url(self) -> str:
        with self._lock:
            return self._hub_url

    @property
    def is_streaming(self) -> bool:
        t = self._stream_thread
        return bool(t is not None and t.is_alive())

    @property
    def stream_room_id(self) -> str:
        with self._lock:
            return self._stream_room_id

    def _auth_headers(self, token_override: str = "") -> tuple[str, dict[str, str]]:
        with self._lock:
            url = self._hub_url
            tok = (token_override or self._token).strip()
        if not url:
            raise HubClientError(0, "Hub URL is not configured")
        headers = {"Accept": "application/json"}
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        return url, headers

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        timeout: tuple[float, float] = (5.0, 12.0),
        token_override: str = "",
        require_auth: bool = True,
    ) -> dict[str, Any]:
        url, headers = self._auth_headers(token_override)
        if require_auth and "Authorization" not in headers:
            raise HubClientError(401, "FC API key or room secret is required")
        full = f"{url}{path}"
        try:
            resp = self._session.request(
                method, full, json=body, headers=headers, timeout=timeout
            )
        except requests.RequestException as exc:
            raise HubClientError(0, f"Hub unreachable ({type(exc).__name__})") from exc
        if resp.status_code >= 400:
            detail = ""
            try:
                data = resp.json()
                if isinstance(data, dict):
                    detail = str(data.get("detail") or "")
            except ValueError:
                detail = (resp.text or "")[:160]
            raise HubClientError(resp.status_code, detail or f"HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise HubClientError(resp.status_code, "invalid JSON response") from exc
        return data if isinstance(data, dict) else {"data": data}

    # -- REST API -----------------------------------------------------------

    def health(self) -> dict[str, Any]:
        return self._request_json("GET", "/fc/v1/health", require_auth=False)

    def create_or_join_room(
        self,
        eve_fleet_id: int | None = None,
        fc_character: str = "",
        motd_prefix: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "eve_fleet_id": int(eve_fleet_id) if eve_fleet_id else None,
            "fc_character": str(fc_character or "").strip(),
            "motd_prefix": str(motd_prefix or "").strip(),
        }
        return self._request_json("POST", "/fc/v1/rooms", body=body)

    def list_rooms(self) -> list[dict[str, Any]]:
        data = self._request_json("GET", "/fc/v1/rooms")
        rooms = data.get("rooms")
        return rooms if isinstance(rooms, list) else []

    def get_snapshot(self, room_id: str, *, token_override: str = "") -> dict[str, Any]:
        return self._request_json(
            "GET", f"/fc/v1/rooms/{room_id}/snapshot", token_override=token_override
        )

    def sync_roster(
        self,
        room_id: str,
        members: list[dict[str, Any]],
        *,
        doctrine_name: str = "",
        allowed_weapons: dict[str, list[str]] | None = None,
        allowed_ammo: dict[str, list[str]] | None = None,
        token_override: str = "",
    ) -> dict[str, Any]:
        body = {
            "members": list(members)[:500],
            "doctrine_name": str(doctrine_name or "").strip(),
            "allowed_weapons": dict(allowed_weapons or {}),
            "allowed_ammo": dict(allowed_ammo or {}),
        }
        return self._request_json(
            "POST", f"/fc/v1/rooms/{room_id}/roster", body=body,
            token_override=token_override,
        )

    def set_tidi(self, room_id: str, tidi: float, *, token_override: str = "") -> dict[str, Any]:
        return self._request_json(
            "POST", f"/fc/v1/rooms/{room_id}/tidi",
            body={"tidi": max(0.1, min(1.0, float(tidi)))},
            token_override=token_override,
        )

    def set_muted(
        self, room_id: str, pilot: str, muted: bool = True, *, token_override: str = ""
    ) -> dict[str, Any]:
        return self._request_json(
            "POST", f"/fc/v1/rooms/{room_id}/mute",
            body={"pilot": str(pilot or "").strip(), "muted": bool(muted)},
            token_override=token_override,
        )

    def close_room(self, room_id: str, *, token_override: str = "") -> dict[str, Any]:
        return self._request_json(
            "POST", f"/fc/v1/rooms/{room_id}/close", token_override=token_override
        )

    # -- SSE stream ---------------------------------------------------------

    def start_stream(
        self,
        room_id: str,
        *,
        token_override: str = "",
        on_snapshot: Callable[[dict[str, Any]], None] | None = None,
        on_scout_intel: Callable[[dict[str, Any]], None] | None = None,
        on_scout_episode: Callable[[dict[str, Any]], None] | None = None,
        on_discrete_event: Callable[[dict[str, Any]], None] | None = None,
        on_room_closed: Callable[[dict[str, Any]], None] | None = None,
        on_state: Callable[[str], None] | None = None,
    ) -> None:
        self.stop_stream()
        stop = threading.Event()
        with self._lock:
            url = self._hub_url
            tok = (token_override or self._token).strip()
            self._stream_stop = stop
            self._stream_room_id = room_id
        if not url or not tok or not room_id:
            if on_state:
                on_state("unconfigured")
            return

        callbacks = {
            "snapshot": on_snapshot,
            "scout_intel": on_scout_intel,
            "scout_episode": on_scout_episode,
            "discrete_event": on_discrete_event,
            "room_closed": on_room_closed,
        }

        def _run() -> None:
            backoff_idx = 0
            stream_url = f"{url}/fc/v1/rooms/{room_id}/stream"
            headers = {
                "Authorization": f"Bearer {tok}",
                "Accept": "text/event-stream",
            }
            # Dedicated Session on this worker thread avoids cross-thread pool races.
            sse_session = requests.Session()
            try:
                while not stop.is_set():
                    resp = None
                    try:
                        if on_state:
                            on_state("connecting")
                        resp = sse_session.get(
                            stream_url,
                            headers=headers,
                            stream=True,
                            timeout=(5.0, 35.0),
                        )
                        with self._lock:
                            if self._stream_stop is stop:
                                self._stream_resp = resp
                        if resp.status_code in (401, 403):
                            if on_state:
                                on_state("auth_error")
                            return
                        if resp.status_code == 404:
                            if on_state:
                                on_state("not_found")
                            return
                        if resp.status_code >= 400:
                            raise HubClientError(resp.status_code, "SSE rejected")

                        backoff_idx = 0
                        if on_state:
                            on_state("connected")
                        event_name = ""
                        data_lines: list[str] = []
                        for raw_line in resp.iter_lines(decode_unicode=True):
                            if stop.is_set():
                                return
                            if raw_line is None:
                                continue
                            line = raw_line
                            if not line:
                                if data_lines:
                                    payload_str = "\n".join(data_lines)
                                    ev = event_name or "message"
                                    event_name = ""
                                    data_lines = []
                                    self._dispatch_sse(ev, payload_str, callbacks)
                                    if ev == "room_closed":
                                        if on_state:
                                            on_state("closed")
                                        return
                                continue
                            if line.startswith(":"):
                                continue
                            if line.startswith("event:"):
                                event_name = line[6:].strip()
                            elif line.startswith("data:"):
                                data_lines.append(line[5:].lstrip(" "))
                    except (requests.RequestException, HubClientError,
                            AttributeError, OSError, ValueError) as exc:
                        if stop.is_set():
                            return
                        log.debug("[hub] SSE disconnected (%s); retrying", type(exc).__name__)
                        if on_state:
                            on_state("reconnecting")
                    finally:
                        with self._lock:
                            if self._stream_resp is resp:
                                self._stream_resp = None
                        if resp is not None:
                            try:
                                resp.close()
                            except Exception:
                                pass
                    delay = _RECONNECT_STEPS_S[min(backoff_idx, len(_RECONNECT_STEPS_S) - 1)]
                    backoff_idx = min(backoff_idx + 1, len(_RECONNECT_STEPS_S) - 1)
                    stop.wait(delay)
            finally:
                try:
                    sse_session.close()
                except Exception:
                    pass

        t = threading.Thread(target=_run, daemon=True, name="hub-fc-sse")
        self._stream_thread = t
        t.start()

    @staticmethod
    def _dispatch_sse(
        event_name: str,
        payload_str: str,
        callbacks: dict[str, Callable[[dict[str, Any]], None] | None],
    ) -> None:
        cb = callbacks.get(event_name)
        if cb is None:
            return
        try:
            obj = json.loads(payload_str)
        except ValueError:
            log.debug("[hub] bad SSE JSON for event %s", event_name)
            return
        if isinstance(obj, dict):
            try:
                cb(obj)
            except Exception:
                log.warning("[hub] SSE callback %s raised", event_name, exc_info=True)

    def stop_stream(self, timeout: float = 1.5) -> None:
        with self._lock:
            stop = self._stream_stop
            resp = self._stream_resp
            t = self._stream_thread
            self._stream_stop = None
            self._stream_resp = None
            self._stream_thread = None
            self._stream_room_id = ""
        if stop is not None:
            stop.set()
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)

    def close(self) -> None:
        self.stop_stream()
        try:
            self._session.close()
        except Exception:
            pass
