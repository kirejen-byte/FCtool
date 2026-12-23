"""Bidirectional FC control and SSE streaming client for FCTool.

Uses ``requests`` only (zero new PyInstaller dependencies). Connects to
FCToolHub's private FC control port (``127.0.0.1:8202`` or tailnet URL)
using either an org FC API key (``fctk_...``) or a per-room ``fc_code``
secret.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import socket
import threading
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

log = logging.getLogger(__name__)

_RECONNECT_STEPS_S = (1.0, 2.0, 4.0, 8.0, 15.0)
_BAD_URL_MSG = "Hub URL must use https:// (http:// allowed only for localhost)"


def is_https_or_loopback(url: str) -> bool:
    """Return True iff *url* uses ``https://`` or ``http://`` to loopback."""
    try:
        parsed = urlsplit((url or "").strip())
    except ValueError:
        return False
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if scheme == "https":
        return True
    if scheme != "http":
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _sanitize_motd_prefix(prefix: str) -> str:
    return "".join(ch for ch in str(prefix or "").strip() if ch.isalnum())[:8]


def _shutdown_response_socket(resp: requests.Response | None, *, close_resp: bool = True) -> None:
    """Force-shutdown the underlying TCP socket of a streaming response."""
    if resp is None:
        return
    raw = getattr(resp, "raw", None)
    socks = []
    conn = getattr(raw, "_connection", None)
    if conn is not None:
        s1 = getattr(conn, "sock", None)
        if s1 is not None:
            socks.append(s1)
    fp = getattr(raw, "_fp", None)
    fp_inner = getattr(fp, "fp", None)
    fp_raw = getattr(fp_inner, "raw", None)
    s2 = getattr(fp_raw, "_sock", None)
    if s2 is not None and s2 not in socks:
        socks.append(s2)
    for sock in socks:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
    if close_resp:
        try:
            resp.close()
        except Exception:
            pass


_GENERIC_AUTH_DETAILS = frozenset({
    "invalid credentials",
    "invalid bearer token",
    "missing bearer token",
    "wrong organization",
})


class HubClientError(RuntimeError):
    """Raised when an FC REST call fails."""

    def __init__(self, status: int, detail: str, *, code: str = "") -> None:
        self.status = int(status)
        self.detail = str(detail)
        self.code = str(code or "")
        super().__init__(self._format_message())

    def _format_message(self) -> str:
        detail_low = self.detail.strip().lower()
        if self.status in (401, 403) and detail_low in _GENERIC_AUTH_DETAILS:
            return "Your hub key was refused. Check Settings."
        if self.detail and not self.detail.startswith("HTTP "):
            if self.status in (401, 403):
                return f"{self.detail} (code {self.status})"
            if self.status == 404:
                return f"{self.detail} (not found)"
            return f"{self.detail} (HTTP {self.status})" if self.status else self.detail
        if self.status == 401:
            return "Your hub key was refused. Check Settings."
        if self.status == 403:
            return "You do not have permission for this action."
        if self.status == 404:
            return "The room could not be found on the hub."
        return f"HTTP {self.status}: {self.detail}" if self.status else self.detail

    def __str__(self) -> str:
        return self._format_message()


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
        if not is_https_or_loopback(url):
            raise HubClientError(0, _BAD_URL_MSG)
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
                method, full, json=body, headers=headers, timeout=timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise HubClientError(0, f"Hub unreachable ({type(exc).__name__})") from exc
        if 300 <= resp.status_code < 400:
            raise HubClientError(resp.status_code, "Hub redirect rejected")
        if resp.status_code >= 400:
            detail = ""
            err_code = ""
            try:
                data = resp.json()
                if isinstance(data, dict):
                    detail = str(data.get("detail") or "")
                    err_code = str(data.get("code") or data.get("error") or "")
            except ValueError:
                detail = (resp.text or "")[:160]
            raise HubClientError(
                resp.status_code,
                detail or f"HTTP {resp.status_code}",
                code=err_code,
            )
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
        manual: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "eve_fleet_id": int(eve_fleet_id) if eve_fleet_id else None,
            "fc_character": str(fc_character or "").strip(),
            "motd_prefix": _sanitize_motd_prefix(motd_prefix),
            "manual": bool(manual),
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
        eve_fleet_id: int | None = None,
        token_override: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "members": list(members)[:500],
            "doctrine_name": str(doctrine_name or "").strip()[:80],
            "allowed_weapons": dict(allowed_weapons or {}),
            "allowed_ammo": dict(allowed_ammo or {}),
        }
        if eve_fleet_id is not None:
            body["eve_fleet_id"] = int(eve_fleet_id)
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

    def close_room(
        self,
        room_id: str,
        *,
        disband: bool = False,
        token_override: str = "",
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/fc/v1/rooms/{room_id}/close",
            body={"disband": bool(disband)},
            token_override=token_override,
        )

    def me(self) -> dict[str, Any]:
        return self._request_json("GET", "/fc/v1/me")

    def release_pilot(
        self, room_id: str, pilot: str, *, token_override: str = ""
    ) -> dict[str, Any]:
        return self._request_json(
            "POST", f"/fc/v1/rooms/{room_id}/release-pilot",
            body={"pilot": str(pilot or "").strip()},
            token_override=token_override,
        )

    def bind_fleet(
        self, room_id: str, eve_fleet_id: int, *, token_override: str = ""
    ) -> dict[str, Any]:
        return self._request_json(
            "POST", f"/fc/v1/rooms/{room_id}/bind-fleet",
            body={"eve_fleet_id": int(eve_fleet_id)},
            token_override=token_override,
        )

    def mark_fleet_ended(self, room_id: str, *, token_override: str = "") -> dict[str, Any]:
        return self._request_json(
            "POST", f"/fc/v1/rooms/{room_id}/fleet-ended", token_override=token_override
        )

    def rotate_secret(self, room_id: str, *, token_override: str = "") -> dict[str, Any]:
        return self._request_json(
            "POST", f"/fc/v1/rooms/{room_id}/rotate-secret", token_override=token_override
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
        on_secret_rotated: Callable[[dict[str, Any]], None] | None = None,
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
        if not is_https_or_loopback(url):
            log.warning("[hub] rejected non-https non-loopback Hub URL")
            if on_state:
                on_state("error")
            return

        callbacks = {
            "snapshot": on_snapshot,
            "scout_intel": on_scout_intel,
            "scout_episode": on_scout_episode,
            "discrete_event": on_discrete_event,
            "room_closed": on_room_closed,
            "secret_rotated": on_secret_rotated,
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
                            timeout=(5.0, 20.0),
                            allow_redirects=False,
                        )
                        with self._lock:
                            if self._stream_stop is stop:
                                self._stream_resp = resp
                            elif resp is not None:
                                _shutdown_response_socket(resp)
                                return
                        if 300 <= resp.status_code < 400:
                            if on_state:
                                on_state("error")
                            return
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
                                    if ev == "revoked":
                                        if on_state:
                                            on_state("auth_error")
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
                        log.warning("[hub] SSE disconnected (%s); retrying", type(exc).__name__)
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
        with self._lock:
            if self._stream_stop is stop:
                self._stream_thread = t
            else:
                return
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
            log.warning("[hub] bad SSE JSON for event %s", event_name)
            return
        if isinstance(obj, dict):
            try:
                cb(obj)
            except Exception:
                log.warning("[hub] SSE callback %s raised", event_name, exc_info=True)

    def stop_stream(self, timeout: float = 1.5) -> None:
        """Stop the SSE stream without blocking the caller thread."""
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
        if resp is None and (t is None or not t.is_alive()):
            return

        def _teardown() -> None:
            _shutdown_response_socket(resp)
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=timeout)

        threading.Thread(target=_teardown, daemon=True, name="hub-sse-stop").start()

    def stop_stream_blocking(self, timeout: float = 2.0) -> None:
        """Blocking variant of :meth:`stop_stream`, intended for tests only."""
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
        _shutdown_response_socket(resp, close_resp=False)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)
        if resp is not None and (t is None or not t.is_alive()):
            try:
                resp.close()
            except Exception:
                pass

    def close(self) -> None:
        self.stop_stream()
        try:
            self._session.close()
        except Exception:
            pass
