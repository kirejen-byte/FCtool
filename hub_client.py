"""Bidirectional FC control and SSE streaming client for FCTool.

Uses ``requests`` only (zero new PyInstaller dependencies). Connects to
FCToolHub's private FC control port (``127.0.0.1:8202`` or tailnet URL)
using either an org FC API key (``fctk_...``) or a per-room ``fc_code``
secret.
"""
from __future__ import annotations

import http.client
import json
import logging
import queue
import re
import socket
import threading
from typing import Any, Callable
from urllib.parse import quote

import requests

import hub_identity
import hub_protocol

log = logging.getLogger(__name__)

_RECONNECT_STEPS_S = (1.0, 2.0, 4.0, 8.0, 15.0)
_BAD_URL_MSG = "Hub URL must use https:// (http:// allowed only for localhost)"
_ROOM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MAX_REST_JSON_BYTES = 2 * 1024 * 1024  # 2 MB
_UNSET: Any = object()
_MAX_SSE_EVENT_BYTES = 1 * 1024 * 1024  # 1 MB
_HTML_STYLE_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.IGNORECASE | re.DOTALL)
_HTML_SCRIPT_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_SESSION_POOL_SIZE = 4


def _validate_room_id(room_id: str) -> str:
    rid = str(room_id or "").strip()
    if not _ROOM_ID_RE.match(rid):
        raise HubClientError(
            400, "That room ID does not look right. Check it and try again."
        )
    return rid


def _validate_id(raw: str, label: str) -> str:
    val = str(raw or "").strip()
    if not _ROOM_ID_RE.match(val):
        raise HubClientError(400, f"That {label} does not look right.")
    return val


def _org_query(org_id: str) -> str:
    oid = str(org_id or "").strip()
    if not oid:
        return ""
    return f"?org_id={quote(_validate_id(oid, 'group ID'), safe='')}"


def _reject_json_constant(val: str) -> None:
    raise ValueError(f"Non-finite JSON constant rejected: {val}")


def _has_bad_token_chars(tok: str) -> bool:
    return any(not (33 <= ord(ch) <= 126) for ch in tok)


def _strip_html_error(text: str, limit: int = 160) -> str:
    plain = _HTML_STYLE_RE.sub(" ", text or "")
    plain = _HTML_SCRIPT_RE.sub(" ", plain)
    plain = _HTML_TAG_RE.sub(" ", plain)
    plain = _WS_RE.sub(" ", plain).strip()
    return plain[:limit]


def _read_bounded_body(
    resp: requests.Response, max_bytes: int, *, truncate: bool = False
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=8192):
        if not chunk:
            continue
        remaining = max_bytes - total
        if len(chunk) > remaining:
            if truncate:
                if remaining > 0:
                    chunks.append(chunk[:remaining])
                break
            raise HubClientError(resp.status_code, "Hub response was too large")
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def is_https_or_loopback(url: str) -> bool:
    """Return True iff *url* uses ``https://`` or ``http://`` to loopback."""
    return bool(hub_protocol.is_valid_hub_url(url)[0])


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
    "fc api key or room secret is required",
    "org key required",
    "org fc key required",
    "missing authorization header",
    "invalid authorization header",
    "unauthorized",
    "forbidden",
    "your hub key was refused. check settings.",
})

_JARGON_MESSAGES = {
    "fc api key or room secret is required": "Your hub key was refused. Check Settings.",
    "org key required": "Your hub key was refused. Check Settings.",
    "org fc key required": "Your hub key was refused. Check Settings.",
    "rate limit exceeded": "Too many requests to the hub. Wait a moment and try again.",
    "invalid request payload": "The hub could not read that request. Check your settings and try again.",
}


_JARGON_WORDS = (
    "token",
    "bearer",
    "jwt",
    "nonce",
    "hmac",
    "api key",
    "pydantic",
    "traceback",
    "invalid_grant",
    "schema",
    "sqlite",
)


class HubClientError(RuntimeError):
    """Raised when an FC REST call fails."""

    def __init__(
        self,
        status: int,
        detail: str,
        *,
        code: str = "",
        retry_after_s: float | None = None,
    ) -> None:
        self.status = int(status)
        self.detail = str(detail)
        self.code = str(code or "")
        self.retry_after_s: float | None = retry_after_s
        super().__init__(self._format_message())

    def _generic_status_message(self) -> str:
        if self.status == 401:
            return "Your hub key was refused. Check Settings."
        if self.status == 403:
            return "You do not have permission for this action."
        if self.status == 404:
            return "The room could not be found on the hub."
        if self.status == 429:
            return "Too many requests to the hub. Wait a moment and try again."
        if self.status == 422:
            return "The hub could not read that request. Check your settings and try again."
        if self.status >= 500:
            return "The hub had a server problem. Try again in a moment."
        return (
            "The hub could not process that request. Check Settings and try again."
            if self.status
            else "Hub error"
        )

    def _format_message(self) -> str:
        raw_detail = self.detail.strip()
        detail_low = raw_detail.lower()
        if detail_low in _JARGON_MESSAGES:
            return _JARGON_MESSAGES[detail_low]
        if self.status in (401, 403) and detail_low in _GENERIC_AUTH_DETAILS:
            return "Your hub key was refused. Check Settings."
        if any(w in detail_low for w in _JARGON_WORDS):
            if self.status in (401, 403):
                return "Your hub key was refused. Check Settings."
            return self._generic_status_message()
        if self.status == 429 and (
            not raw_detail or raw_detail.startswith("HTTP ") or "rate limit" in detail_low
        ):
            return "Too many requests to the hub. Wait a moment and try again."
        if self.status == 422 and (
            not raw_detail or raw_detail.startswith("HTTP ") or "invalid request" in detail_low
        ):
            return "The hub could not read that request. Check your settings and try again."
        if self.status >= 500 and (
            not raw_detail or detail_low == f"http {self.status}"
        ):
            return "The hub had a server problem. Try again in a moment."
        if not raw_detail or detail_low == f"http {self.status}":
            if self.status in (401, 403, 404, 429, 422) or self.status >= 500:
                return self._generic_status_message()
            return f"Hub error (HTTP {self.status})" if self.status else "Hub error"
        if not raw_detail.startswith("HTTP "):
            if self.status in (401, 403):
                return f"{raw_detail} (code {self.status})"
            if self.status == 404:
                return f"{raw_detail} (not found)"
            if self.status >= 500:
                return f"{raw_detail} (server error {self.status})"
            return f"{raw_detail} (HTTP {self.status})" if self.status else raw_detail
        return raw_detail

    def __str__(self) -> str:
        return self._format_message()


class HubClient:
    """Thread-safe REST + SSE client for FCToolHub FC endpoints."""

    def __init__(self, hub_url: str = "", token: str = "") -> None:
        self._lock = threading.Lock()
        self._hub_url = (hub_url or "").strip().rstrip("/")
        self._token = (token or "").strip()
        self._session_pool: queue.Queue[requests.Session] = queue.Queue(
            maxsize=_SESSION_POOL_SIZE
        )
        self._closed = False

        self._stream_stop: threading.Event | None = None
        self._stream_thread: threading.Thread | None = None
        self._stream_resp: requests.Response | None = None
        self._stream_room_id: str = ""
        self._stream_token: str = ""

    def _acquire_session(self) -> requests.Session:
        try:
            return self._session_pool.get_nowait()
        except queue.Empty:
            return requests.Session()

    def _release_session(self, sess: requests.Session) -> None:
        close_now = False
        with self._lock:
            if self._closed:
                close_now = True
            else:
                try:
                    self._session_pool.put_nowait(sess)
                except queue.Full:
                    close_now = True
        if close_now:
            try:
                sess.close()
            except Exception:
                pass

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
        with self._lock:
            t = self._stream_thread
            stop = self._stream_stop
        return bool(
            t is not None
            and t.is_alive()
            and stop is not None
            and not stop.is_set()
        )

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
        headers = {
            "Accept": "application/json",
            hub_protocol.FC_ACCEPT_INTEL_REPORTS_HEADER: "1",
        }
        if tok:
            if _has_bad_token_chars(tok):
                raise HubClientError(401, "Your hub key was refused. Check Settings.")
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
        send_auth: bool = True,
        extra_headers: dict[str, str] | None = None,
        allow_no_content: bool = False,
    ) -> Any:
        url, headers = self._auth_headers(token_override)
        if not send_auth:
            headers.pop("Authorization", None)
        elif require_auth and "Authorization" not in headers:
            raise HubClientError(401, "FC API key or room secret is required")
        if extra_headers:
            headers.update(extra_headers)
        full = f"{url}{path}"
        sess = self._acquire_session()
        try:
            try:
                resp = sess.request(
                    method, full, json=body, headers=headers, timeout=timeout,
                    allow_redirects=False, stream=True,
                )
            except requests.RequestException as exc:
                log.debug("[hub] request failed: %s", exc)
                raise HubClientError(
                    0, "Could not reach the hub. Check your connection and try again."
                ) from exc
            try:
                if 300 <= resp.status_code < 400:
                    raise HubClientError(resp.status_code, "Hub redirect rejected")
                if resp.status_code >= 400:
                    detail = ""
                    err_code = ""
                    try:
                        raw_bytes = _read_bounded_body(
                            resp, _MAX_REST_JSON_BYTES, truncate=True
                        )
                    except (requests.RequestException, http.client.IncompleteRead, OSError) as exc:
                        log.debug("[hub] error response body interrupted: %s", exc)
                        raise HubClientError(
                            0, "Hub connection was interrupted. Try again in a moment."
                        ) from exc
                    raw_text = raw_bytes.decode("utf-8", errors="replace")
                    try:
                        data = json.loads(raw_text, parse_constant=_reject_json_constant)
                        if isinstance(data, dict):
                            detail = str(data.get("detail") or "")
                            err_code = str(data.get("code") or data.get("error") or "")
                    except ValueError:
                        detail = _strip_html_error(raw_text, 160)
                    retry_after_s: float | None = None
                    if resp.status_code == 429:
                        ra_raw = str((resp.headers or {}).get("Retry-After") or "").strip()
                        if ra_raw:
                            try:
                                ra_val = float(ra_raw)
                                if ra_val == ra_val and ra_val != float("inf") and ra_val != float("-inf"):
                                    retry_after_s = max(1.0, min(15.0, ra_val))
                            except ValueError:
                                retry_after_s = None
                    raise HubClientError(
                        resp.status_code,
                        detail or f"HTTP {resp.status_code}",
                        code=err_code,
                        retry_after_s=retry_after_s,
                    )
                if allow_no_content and resp.status_code == 204:
                    return None
                try:
                    raw_bytes = _read_bounded_body(
                        resp, _MAX_REST_JSON_BYTES, truncate=False
                    )
                except (requests.RequestException, http.client.IncompleteRead, OSError) as exc:
                    log.debug("[hub] response body interrupted: %s", exc)
                    raise HubClientError(
                        0, "Hub connection was interrupted. Try again in a moment."
                    ) from exc
                raw_text = raw_bytes.decode("utf-8", errors="replace")
                try:
                    data = json.loads(raw_text, parse_constant=_reject_json_constant)
                except ValueError as exc:
                    raise HubClientError(resp.status_code, "Invalid response from hub") from exc
                return data if isinstance(data, dict) else {"data": data}
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
        finally:
            self._release_session(sess)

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
        rid = _validate_room_id(room_id)
        return self._request_json(
            "GET", f"/fc/v1/rooms/{rid}/snapshot", token_override=token_override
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
        client_id: str = "",
        wings: Any = _UNSET,
        settings: Any = _UNSET,
        losses: Any = _UNSET,
        guidance: Any = _UNSET,
        doctrines: Any = _UNSET,
        active_doctrine: Any = _UNSET,
        controls: Any = _UNSET,
        token_override: str = "",
    ) -> dict[str, Any]:
        rid = _validate_room_id(room_id)
        # SYS-15: stop sending dead allowed_weapons / allowed_ammo fields
        # (kept as ignored optional kwargs above for caller compatibility).
        body: dict[str, Any] = {
            "members": list(members)[:500],
            "doctrine_name": str(doctrine_name or "").strip()[:80],
        }
        if eve_fleet_id is not None:
            body["eve_fleet_id"] = int(eve_fleet_id)
        if client_id:
            body["client_id"] = str(client_id).strip()[:64]
        for key, val in (
            ("wings", wings),
            ("settings", settings),
            ("losses", losses),
            ("guidance", guidance),
            ("doctrines", doctrines),
            ("active_doctrine", active_doctrine),
            ("controls", controls),
        ):
            if val is not _UNSET:
                body[key] = val
        return self._request_json(
            "POST", f"/fc/v1/rooms/{rid}/roster", body=body,
            token_override=token_override,
        )

    def get_fleet_view(self, room_id: str, *, token_override: str = "") -> dict[str, Any]:
        """Fetch the full in-memory Co-FC fleet view for ``room_id``."""
        rid = _validate_room_id(room_id)
        return self._request_json(
            "GET", f"/fc/v1/rooms/{rid}/fleet-view", token_override=token_override
        )

    def get_links(self, room_id: str, *, token_override: str = "") -> dict[str, Any]:
        """Fetch the room's shared command-burst links list (or ``{"tag": ""}``)."""
        rid = _validate_room_id(room_id)
        return self._request_json(
            "GET", f"/fc/v1/rooms/{rid}/links", token_override=token_override
        )

    def post_links(
        self,
        room_id: str,
        payload: dict[str, Any],
        *,
        token_override: str = "",
    ) -> dict[str, Any]:
        """Publish an updated shared command-burst links list using tag CAS."""
        rid = _validate_room_id(room_id)
        return self._request_json(
            "POST",
            f"/fc/v1/rooms/{rid}/links",
            body=payload,
            token_override=token_override,
        )

    def get_doctrine_fits(
        self, room_id: str, *, token_override: str = ""
    ) -> dict[str, Any] | None:
        """Fetch the room's sanitized active-doctrine fits, or None on 204."""
        rid = _validate_room_id(room_id)
        data = self._request_json(
            "GET",
            f"/fc/v1/rooms/{rid}/doctrine-fits",
            token_override=token_override,
            allow_no_content=True,
        )
        return data if isinstance(data, dict) else None

    def push_doctrine_fits(
        self,
        room_id: str,
        payload: dict[str, Any],
        *,
        token_override: str = "",
    ) -> dict[str, Any]:
        """Upload sanitized active-doctrine fits (no ammo/drones/cargo) for Step 5 fit checks."""
        rid = _validate_room_id(room_id)
        return self._request_json(
            "POST", f"/fc/v1/rooms/{rid}/doctrine-fits", body=dict(payload),
            token_override=token_override,
        )

    def set_tidi(self, room_id: str, tidi: float, *, token_override: str = "") -> dict[str, Any]:
        rid = _validate_room_id(room_id)
        return self._request_json(
            "POST", f"/fc/v1/rooms/{rid}/tidi",
            body={"tidi": max(0.1, min(1.0, float(tidi)))},
            token_override=token_override,
        )

    def set_muted(
        self, room_id: str, pilot: str, muted: bool = True, *, token_override: str = ""
    ) -> dict[str, Any]:
        rid = _validate_room_id(room_id)
        return self._request_json(
            "POST", f"/fc/v1/rooms/{rid}/mute",
            body={"pilot": str(pilot or "").strip(), "muted": bool(muted)},
            token_override=token_override,
        )

    def close_room(
        self,
        room_id: str,
        *,
        disband: bool = False,
        aborted: bool = False,
        token_override: str = "",
    ) -> dict[str, Any]:
        rid = _validate_room_id(room_id)
        body: dict[str, Any] = {"disband": bool(disband)}
        if aborted:
            body["aborted"] = True
        return self._request_json(
            "POST",
            f"/fc/v1/rooms/{rid}/close",
            body=body,
            token_override=token_override,
        )

    def me(self) -> dict[str, Any]:
        return self._request_json("GET", "/fc/v1/me")

    def list_groups(self) -> list[dict[str, Any]]:
        data = self._request_json("GET", "/fc/v1/groups")
        groups = data.get("groups")
        return groups if isinstance(groups, list) else []

    def create_group(self, name: str, callsign: str) -> dict[str, Any]:
        return self._request_json(
            "POST",
            "/fc/v1/groups",
            body={
                "name": str(name or "").strip(),
                "callsign": str(callsign or "").strip(),
            },
        )

    def rename_group(self, org_id: str, name: str) -> dict[str, Any]:
        oid = _validate_id(org_id, "group ID")
        return self._request_json(
            "PATCH",
            f"/fc/v1/groups/{oid}",
            body={"name": str(name or "").strip()},
        )

    def remove_group_access(self, org_id: str) -> dict[str, Any]:
        oid = _validate_id(org_id, "group ID")
        return self._request_json("POST", f"/fc/v1/groups/{oid}/remove-access")

    def list_org_keys(self, *, org_id: str = "") -> list[dict[str, Any]]:
        data = self._request_json("GET", f"/fc/v1/orgs/keys{_org_query(org_id)}")
        keys = data.get("keys")
        return keys if isinstance(keys, list) else []

    def create_org_key(
        self, callsign: str, *, role: str = "fc", org_id: str = ""
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/fc/v1/orgs/keys{_org_query(org_id)}",
            body={
                "callsign": str(callsign or "").strip(),
                "role": str(role or "fc").strip(),
            },
        )

    def replace_org_key(self, fc_id: str, *, org_id: str = "") -> dict[str, Any]:
        fid = _validate_id(fc_id, "FC ID")
        return self._request_json(
            "POST", f"/fc/v1/orgs/keys/{fid}/replace{_org_query(org_id)}"
        )

    def revoke_org_key(self, fc_id: str, *, org_id: str = "") -> dict[str, Any]:
        fid = _validate_id(fc_id, "FC ID")
        return self._request_json(
            "DELETE", f"/fc/v1/orgs/keys/{fid}{_org_query(org_id)}"
        )

    def update_org_key_role(
        self, fc_id: str, role: str, *, org_id: str = ""
    ) -> dict[str, Any]:
        fid = _validate_id(fc_id, "FC ID")
        return self._request_json(
            "PATCH",
            f"/fc/v1/orgs/keys/{fid}{_org_query(org_id)}",
            body={"role": str(role or "fc").strip()},
        )

    def get_fc_list(self, *, org_id: str = "") -> list[dict[str, Any]]:
        data = self._request_json("GET", f"/fc/v1/orgs/fc-list{_org_query(org_id)}")
        entries = data.get("entries")
        return entries if isinstance(entries, list) else []

    def update_fc_list(
        self,
        *,
        add: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
        remove: list[int] | tuple[int, ...] = (),
        org_id: str = "",
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/fc/v1/orgs/fc-list{_org_query(org_id)}",
            body={"add": list(add or ()), "remove": [int(x) for x in (remove or ())]},
        )

    def cofc_login(self, eve_jwt: str) -> dict[str, Any]:
        """Exchange an online-only EVE JWT for a short-lived ``fcts_...`` session.

        Hard pre-send guard refuses any token that is not strictly online-only
        (or empty scope) BEFORE any network request leaves this PC.
        """
        tok = str(eve_jwt or "").strip()
        if not hub_identity.is_allowed_hub_identity_jwt(tok):
            raise HubClientError(
                0,
                "Refused to send an EVE sign-in token with extra or unknown rights.",
            )
        if _has_bad_token_chars(tok):
            raise HubClientError(0, "Invalid EVE sign-in token.")
        return self._request_json(
            "POST",
            "/fc/v1/cofc/login",
            body=None,
            require_auth=False,
            send_auth=False,
            extra_headers={hub_protocol.EVE_JWT_HEADER: tok},
        )

    def cofc_rooms(self, session_token: str) -> list[dict[str, Any]]:
        """List open rooms this co-FC session may currently join."""
        tok = str(session_token or "").strip()
        if not tok:
            raise HubClientError(401, "Co-FC session token is required")
        data = self._request_json(
            "GET",
            "/fc/v1/cofc/rooms",
            token_override=tok,
        )
        rooms = data.get("rooms")
        return rooms if isinstance(rooms, list) else []

    def release_pilot(
        self, room_id: str, pilot: str, *, token_override: str = ""
    ) -> dict[str, Any]:
        rid = _validate_room_id(room_id)
        return self._request_json(
            "POST", f"/fc/v1/rooms/{rid}/release-pilot",
            body={"pilot": str(pilot or "").strip()},
            token_override=token_override,
        )

    def bind_fleet(
        self, room_id: str, eve_fleet_id: int, *, token_override: str = ""
    ) -> dict[str, Any]:
        rid = _validate_room_id(room_id)
        return self._request_json(
            "POST", f"/fc/v1/rooms/{rid}/bind-fleet",
            body={"eve_fleet_id": int(eve_fleet_id)},
            token_override=token_override,
        )

    def mark_fleet_ended(self, room_id: str, *, token_override: str = "") -> dict[str, Any]:
        rid = _validate_room_id(room_id)
        return self._request_json(
            "POST", f"/fc/v1/rooms/{rid}/fleet-ended", token_override=token_override
        )

    def rotate_secret(self, room_id: str, *, token_override: str = "") -> dict[str, Any]:
        rid = _validate_room_id(room_id)
        return self._request_json(
            "POST", f"/fc/v1/rooms/{rid}/rotate-secret", token_override=token_override
        )

    def publish_role_state(
        self,
        room_id: str,
        payload: dict[str, Any],
        *,
        token_override: str = "",
    ) -> dict[str, Any]:
        """Publish authoritative role waiting list, statuses, and slot summary."""
        rid = _validate_room_id(room_id)
        return self._request_json(
            "POST",
            f"/fc/v1/rooms/{rid}/role-state",
            body=dict(payload or {}),
            token_override=token_override,
        )

    def send_role_command(
        self,
        room_id: str,
        payload: dict[str, Any],
        *,
        token_override: str = "",
    ) -> tuple[bool, dict[str, Any]]:
        """Send a co-FC role change command and wait for the FC's FCTool answer."""
        try:
            rid = _validate_room_id(room_id)
            data = self._request_json(
                "POST",
                f"/fc/v1/rooms/{rid}/role-commands",
                body=dict(payload or {}),
                token_override=token_override,
                timeout=(5.0, 15.0),
            )
            return True, data
        except HubClientError as exc:
            err_dict: dict[str, Any] = {
                "ok": False,
                "reason": str(exc),
                "error": str(exc),
                "status": exc.status,
                "code": exc.code,
            }
            if exc.retry_after_s is not None:
                err_dict["retry_after_s"] = exc.retry_after_s
            return False, err_dict
        except Exception as exc:
            log.warning("[hub] send_role_command failed: %s", exc)
            return False, {
                "ok": False,
                "reason": "The FC's FCTool did not answer.",
                "error": "Could not reach the hub.",
                "status": 0,
                "code": "",
            }

    def send_fleet_command(
        self,
        room_id: str,
        payload: dict[str, Any],
        *,
        token_override: str = "",
    ) -> tuple[bool, dict[str, Any]]:
        """Send a co-FC fleet command and wait for the FC's FCTool answer.

        Retries once with the exact same payload (same ``cmd_id``) on a
        network/transport error only — never on HTTP 4xx/5xx answers.
        """
        try:
            rid = _validate_room_id(room_id)
        except Exception as exc:
            reason = str(exc) or "Invalid room ID."
            return False, {
                "ok": False,
                "running": False,
                "reason": reason,
                "error": reason,
                "status": 0,
                "code": "",
            }
        body_copy = dict(payload or {})
        for attempt in range(2):
            try:
                data = self._request_json(
                    "POST",
                    f"/fc/v1/rooms/{rid}/fleet-commands",
                    body=body_copy,
                    token_override=token_override,
                    timeout=(5.0, 15.0),
                )
                return True, data
            except HubClientError as exc:
                if not exc.status and attempt == 0:
                    continue
                raw_detail = str(exc.detail or "").strip()
                detail_low = raw_detail.lower()
                if (
                    raw_detail
                    and not raw_detail.startswith("HTTP ")
                    and detail_low not in _GENERIC_AUTH_DETAILS
                    and detail_low not in _JARGON_MESSAGES
                    and not any(w in detail_low for w in _JARGON_WORDS)
                ):
                    reason = raw_detail
                else:
                    reason = str(exc)
                err_dict: dict[str, Any] = {
                    "ok": False,
                    "running": False,
                    "reason": reason,
                    "error": reason,
                    "status": exc.status,
                    "code": exc.code,
                }
                if exc.retry_after_s is not None:
                    err_dict["retry_after_s"] = exc.retry_after_s
                return False, err_dict
            except Exception as exc:
                if attempt == 0:
                    continue
                log.warning("[hub] send_fleet_command failed: %s", exc)
                return False, {
                    "ok": False,
                    "running": False,
                    "reason": "The FC's FCTool did not answer.",
                    "error": "Could not reach the hub.",
                    "status": 0,
                    "code": "",
                }
        return False, {
            "ok": False,
            "running": False,
            "reason": "The FC's FCTool did not answer.",
            "error": "Could not reach the hub.",
            "status": 0,
            "code": "",
        }

    def claim_fleet_command(
        self,
        room_id: str,
        cmd_id: str,
        *,
        client_id: str = "",
        token_override: str = "",
    ) -> tuple[bool, str]:
        """Claim a queued fleet command on the boss FC's PC before acting."""
        try:
            rid = _validate_room_id(room_id)
            cid = _validate_id(cmd_id, "command ID")
            extra: dict[str, str] = {}
            clean_client = str(client_id or "").strip()[:hub_protocol.MAX_CLIENT_ID_LEN]
            if clean_client:
                extra[hub_protocol.FC_CLIENT_ID_HEADER] = clean_client
            data = self._request_json(
                "POST",
                f"/fc/v1/rooms/{rid}/fleet-commands/{cid}/claim",
                body={},
                token_override=token_override,
                extra_headers=extra or None,
                timeout=(5.0, 8.0),
            )
            claimed = bool(data.get("claim") or data.get("ok"))
            return claimed, str(data.get("reason") or "")
        except HubClientError as exc:
            return False, str(exc)
        except Exception as exc:
            log.debug("[hub] claim_fleet_command failed: %s", exc)
            return False, "Could not reach the hub."

    def report_fleet_command_result(
        self,
        room_id: str,
        cmd_id: str,
        result_payload: dict[str, Any],
        *,
        client_id: str = "",
        token_override: str = "",
    ) -> bool:
        """Report the outcome of a claimed fleet command to FCToolHub.

        Retries on network/5xx errors; never retries on 409 (already finalized/expired).
        """
        try:
            rid = _validate_room_id(room_id)
            cid = _validate_id(cmd_id, "command ID")
        except HubClientError:
            return False
        extra: dict[str, str] = {}
        clean_client = str(client_id or "").strip()[:hub_protocol.MAX_CLIENT_ID_LEN]
        if clean_client:
            extra[hub_protocol.FC_CLIENT_ID_HEADER] = clean_client
        body = dict(result_payload or {})
        for attempt in range(3):
            try:
                self._request_json(
                    "POST",
                    f"/fc/v1/rooms/{rid}/fleet-commands/{cid}/result",
                    body=body,
                    token_override=token_override,
                    extra_headers=extra or None,
                    timeout=(5.0, 10.0),
                )
                return True
            except HubClientError as exc:
                if 400 <= exc.status < 500:
                    return False
                log.debug("[hub] report_fleet_command_result attempt %d failed: %s", attempt + 1, exc)
            except Exception as exc:
                log.debug("[hub] report_fleet_command_result attempt %d failed: %s", attempt + 1, exc)
        return False

    def update_fleet_controls(
        self,
        room_id: str,
        *,
        paused: bool,
        mode: str | None = None,
        token_override: str = "",
    ) -> dict[str, Any]:
        """Update the active fleet's Co-FC control pause/mode setting on the hub."""
        rid = _validate_room_id(room_id)
        body: dict[str, Any] = {"paused": bool(paused)}
        if mode is not None:
            body["mode"] = str(mode).strip().lower()
        return self._request_json(
            "POST",
            f"/fc/v1/rooms/{rid}/fleet-controls",
            body=body,
            token_override=token_override,
        )

    def send_intel_report(
        self,
        room_id: str,
        payload: dict[str, Any],
        *,
        token_override: str = "",
    ) -> tuple[bool, dict[str, Any]]:
        """Share one ``IntelReportItem`` part with connected FCs/Co-FCs in a room."""
        try:
            rid = _validate_room_id(room_id)
            data = self._request_json(
                "POST",
                f"/fc/v1/rooms/{rid}/intel-reports",
                body=dict(payload or {}),
                token_override=token_override,
                timeout=(5.0, 10.0),
            )
            return True, data
        except HubClientError as exc:
            if exc.status == 429:
                err_msg = "Wait a few seconds before sharing again."
            elif exc.status == 404:
                err_msg = "Room is closed."
            elif exc.status in (401, 403):
                err_msg = "Not authorized for this room."
            elif exc.status == 409:
                err_msg = "This report ID already belongs to another sender."
            else:
                raw_detail = str(exc.detail or "").strip()
                err_msg = (
                    raw_detail
                    if raw_detail and not raw_detail.startswith("HTTP ")
                    else (str(exc) or "Could not reach the hub.")
                )
            err_dict: dict[str, Any] = {
                "ok": False,
                "error": err_msg,
                "status": exc.status,
                "code": exc.code,
            }
            if exc.retry_after_s is not None:
                err_dict["retry_after_s"] = exc.retry_after_s
            return False, err_dict
        except Exception as exc:
            log.warning("[hub] send_intel_report failed: %s", exc)
            return False, {
                "ok": False,
                "error": "Could not reach the hub.",
                "status": 0,
                "code": "",
            }

    def send_fc_message(
        self,
        room_id: str,
        text: str,
        groups: list[str] | tuple[str, ...],
        hulls: list[str] | tuple[str, ...],
        *,
        sender_character: str = "",
        client_msg_id: str = "",
        token_override: str = "",
    ) -> tuple[bool, dict[str, Any]]:
        """Send a short FC message to selected ship groups/hulls.

        Returns ``(True, response_dict)`` on success or
        ``(False, {"error": ..., "status": ..., "code": ...})`` on error
        (429, 403, 404, 422, 5xx, network failure).
        """
        try:
            rid = _validate_room_id(room_id)
            body: dict[str, Any] = {
                "text": str(text or ""),
                "groups": list(groups or ()),
                "hulls": list(hulls or ()),
            }
            sender = hub_protocol.sanitize_text(sender_character, hub_protocol.MAX_NAME_LEN)
            if sender:
                body["sender_character"] = sender
            cid = str(client_msg_id or "").strip()[:64]
            if cid:
                body["client_msg_id"] = cid
            data = self._request_json(
                "POST",
                f"/fc/v1/rooms/{rid}/messages",
                body=body,
                token_override=token_override,
            )
            return True, data
        except HubClientError as exc:
            err_msg = str(exc)
            if exc.status == 429 and "wait" not in err_msg.lower():
                err_msg = "Too many messages sent. Wait a moment and try again."
            err_dict: dict[str, Any] = {
                "error": err_msg,
                "status": exc.status,
                "code": exc.code,
            }
            if exc.retry_after_s is not None:
                err_dict["retry_after_s"] = exc.retry_after_s
            return False, err_dict
        except Exception as exc:
            log.warning("[hub] send_fc_message failed: %s", exc)
            return False, {
                "error": "Could not reach the hub. Check your connection and try again.",
                "status": 0,
                "code": "",
            }

    # -- SSE stream ---------------------------------------------------------

    def start_stream(
        self,
        room_id: str,
        *,
        token_override: str = "",
        client_id: str = "",
        on_snapshot: Callable[[dict[str, Any]], None] | None = None,
        on_scout_intel: Callable[[dict[str, Any]], None] | None = None,
        on_scout_episode: Callable[[dict[str, Any]], None] | None = None,
        on_intel_report: Callable[[dict[str, Any]], None] | None = None,
        on_discrete_event: Callable[[dict[str, Any]], None] | None = None,
        on_room_closed: Callable[[dict[str, Any]], None] | None = None,
        on_secret_rotated: Callable[[dict[str, Any]], None] | None = None,
        on_role_command: Callable[[dict[str, Any]], None] | None = None,
        on_fleet_command: Callable[[dict[str, Any]], None] | None = None,
        on_fleet_command_done: Callable[[dict[str, Any]], None] | None = None,
        on_state: Callable[[str], None] | None = None,
    ) -> None:
        self.stop_stream()
        with self._lock:
            url = self._hub_url
            tok = (token_override or self._token).strip()
        if not url or not tok or not room_id:
            if on_state:
                on_state("unconfigured")
            return
        try:
            room_id = _validate_room_id(room_id)
        except HubClientError:
            log.warning("[hub] rejected invalid room ID for SSE stream")
            if on_state:
                on_state("error")
            return
        if _has_bad_token_chars(tok):
            log.warning("[hub] rejected hub key with invalid characters")
            if on_state:
                on_state("auth_error")
            return
        if not is_https_or_loopback(url):
            log.warning("[hub] rejected non-https non-loopback Hub URL")
            if on_state:
                on_state("error")
            return
        stop = threading.Event()
        with self._lock:
            self._stream_stop = stop
            self._stream_room_id = room_id
            self._stream_token = tok

        callbacks = {
            "snapshot": on_snapshot,
            "scout_intel": on_scout_intel,
            "scout_episode": on_scout_episode,
            "intel_report": on_intel_report,
            "discrete_event": on_discrete_event,
            "room_closed": on_room_closed,
            "secret_rotated": on_secret_rotated,
            "role_command": on_role_command,
            "fleet_command": on_fleet_command,
            "fleet_command_done": on_fleet_command_done,
        }
        clean_client_id = str(client_id or "").strip()[:hub_protocol.MAX_CLIENT_ID_LEN]

        def _run() -> None:
            backoff_idx = 0
            stream_url = f"{url}/fc/v1/rooms/{room_id}/stream"
            # Dedicated Session on this worker thread avoids cross-thread pool races.
            sse_session = requests.Session()
            try:
                while not stop.is_set():
                    resp = None
                    try:
                        with self._lock:
                            current_tok = (self._stream_token or self._token).strip()
                        if not current_tok or _has_bad_token_chars(current_tok):
                            if on_state:
                                on_state("auth_error")
                            return
                        headers = {
                            "Authorization": f"Bearer {current_tok}",
                            "Accept": "text/event-stream",
                            hub_protocol.FC_ACCEPT_INTEL_REPORTS_HEADER: "1",
                            hub_protocol.FC_COMPACT_INTEL_HEADER: "1",
                            hub_protocol.FC_ACCEPT_ROLE_COMMANDS_HEADER: "1",
                            hub_protocol.FC_ACCEPT_FLEET_COMMANDS_HEADER: "1",
                        }
                        if clean_client_id:
                            headers[hub_protocol.FC_CLIENT_ID_HEADER] = clean_client_id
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
                        ct = str((resp.headers or {}).get("Content-Type") or "").strip().lower()
                        if not ct.startswith("text/event-stream"):
                            raise HubClientError(resp.status_code, "Unexpected SSE content type")

                        backoff_idx = 0
                        if on_state:
                            on_state("connected")
                        buf = bytearray()
                        pending_cr = False
                        event_name = ""
                        data_lines: list[str] = []
                        data_bytes = 0

                        def _handle_line(line_bytes: bytes) -> str | None:
                            nonlocal event_name, data_lines, data_bytes
                            line = line_bytes.decode("utf-8", errors="replace")
                            if not line:
                                if data_lines:
                                    payload_str = "\n".join(data_lines)
                                    ev = event_name or "message"
                                    event_name = ""
                                    data_lines = []
                                    data_bytes = 0
                                    self._dispatch_sse(ev, payload_str, callbacks)
                                    if ev == "room_closed":
                                        return "closed"
                                    if ev == "revoked":
                                        return "auth_error"
                                return None
                            if line.startswith(":"):
                                return None
                            if line.startswith("event:"):
                                event_name = line[6:].strip()
                            elif line.startswith("data:"):
                                val = line[5:].lstrip(" ")
                                data_bytes += len(val.encode("utf-8")) + 1
                                if data_bytes > _MAX_SSE_EVENT_BYTES:
                                    raise HubClientError(0, "SSE event exceeded size limit")
                                data_lines.append(val)
                            return None

                        for chunk in resp.iter_content(chunk_size=8192):
                            if stop.is_set():
                                return
                            if not chunk:
                                continue
                            if isinstance(chunk, str):
                                chunk = chunk.encode("utf-8", errors="replace")
                            pos = 0
                            n = len(chunk)
                            if pending_cr:
                                pending_cr = False
                                if n > 0 and chunk[0] == 10:
                                    pos = 1
                            while pos < n:
                                cr = chunk.find(b"\r", pos)
                                lf = chunk.find(b"\n", pos)
                                if cr == -1 and lf == -1:
                                    buf.extend(chunk[pos:])
                                    if len(buf) > _MAX_SSE_EVENT_BYTES:
                                        raise HubClientError(0, "SSE line exceeded size limit")
                                    break
                                if cr != -1 and (lf == -1 or cr < lf):
                                    buf.extend(chunk[pos:cr])
                                    if len(buf) > _MAX_SSE_EVENT_BYTES:
                                        raise HubClientError(0, "SSE line exceeded size limit")
                                    line_bytes = bytes(buf)
                                    buf.clear()
                                    term = _handle_line(line_bytes)
                                    if term is not None:
                                        if on_state:
                                            on_state(term)
                                        return
                                    if cr + 1 < n:
                                        pos = cr + 2 if chunk[cr + 1] == 10 else cr + 1
                                    else:
                                        pending_cr = True
                                        pos = n
                                else:
                                    buf.extend(chunk[pos:lf])
                                    if len(buf) > _MAX_SSE_EVENT_BYTES:
                                        raise HubClientError(0, "SSE line exceeded size limit")
                                    line_bytes = bytes(buf)
                                    buf.clear()
                                    term = _handle_line(line_bytes)
                                    if term is not None:
                                        if on_state:
                                            on_state(term)
                                        return
                                    pos = lf + 1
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
            obj = json.loads(payload_str, parse_constant=_reject_json_constant)
        except ValueError:
            log.warning("[hub] bad SSE JSON for event %s", event_name)
            return
        if isinstance(obj, dict):
            try:
                cb(obj)
            except Exception:
                log.warning("[hub] SSE callback %s raised", event_name, exc_info=True)

    def update_stream_token(self, new_token: str) -> bool:
        """Replace the bearer token used by the active SSE stream on reconnect."""
        tok = str(new_token or "").strip()
        if not tok or _has_bad_token_chars(tok):
            return False
        with self._lock:
            changed = tok != self._stream_token
            self._stream_token = tok
            return changed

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
        sessions: list[requests.Session] = []
        with self._lock:
            self._closed = True
            while True:
                try:
                    sessions.append(self._session_pool.get_nowait())
                except queue.Empty:
                    break
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass
