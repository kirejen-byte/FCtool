"""Shared minimal-scope Hub identity helpers for FCTool and FCToolPilot.

Pure stdlib + ``app_io`` / ``app_log`` / ``app_path`` / ``hub_protocol``
(zero ``tkinter``, ``pygame``, ``requests``, or ``esi_auth`` imports).

Security model:
- FCTool's full EVE login token (which can manage fleets, send mail, etc.)
  MUST NEVER be sent to the Hub.
- Only a separately requested, short-lived JWT whose ``scp`` claim is empty or
  contains solely ``esi-location.read_online.v1`` may pass
  :func:`is_allowed_hub_identity_jwt`.
- Small tokens live strictly in separate attributes (``_hub_access_token``,
  ``_hub_expires_at``) on the existing ``esi_accounts`` ``ESIAuth`` object,
  guarded by that object's ``_refresh_lock``. They never touch ``_access_token``
  or ``_expires_at``.
- If a subsequent normal refresh after a small-token request shows fewer scopes
  than before, :func:`disable_small_tokens_permanently` writes a persistent
  marker file (``hub_identity_disabled.json``) so this PC stops requesting small
  tokens for good, even across restarts.
"""
from __future__ import annotations

import base64
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import os
import sys
import threading
import time
from typing import Any

import app_io
from app_log import get_logger
from app_path import app_dir
import hub_protocol

log = get_logger(__name__)

# Same public EVE SSO app ID used by FCTool and FCToolPilot (and the hub's
# DEFAULT_EVE_CLIENT_ID). Custom client_id / confidential client_secret setups
# never request small tokens.
DEFAULT_EVE_CLIENT_ID = "5373b3f588614a7eae20f409c5adbdc4"
DEFAULT_SSO_TOKEN_URL = "https://login.eveonline.com/v2/oauth/token"

HUB_IDENTITY_SCOPE = hub_protocol.HUB_IDENTITY_SCOPE
HUB_ALLOWED_SCOPES: frozenset[str] = hub_protocol.HUB_ALLOWED_IDENTITY_SCOPES

DISABLED_STATE_FILE = "hub_identity_disabled.json"

_REFRESH_BACKOFF_FIRST_S = 60.0
_REFRESH_BACKOFF_MAX_S = 300.0
_EXPIRY_MARGIN_S = 5.0
_MISSING = object()
_disabled_lock = threading.Lock()


def decode_jwt_payload(token: Any) -> dict[str, Any]:
    """Decode the unverified JSON payload of a JWT string, or ``{}``."""
    if not isinstance(token, str):
        return {}
    parts = token.strip().split(".")
    if len(parts) != 3 or not all(parts):
        return {}
    try:
        payload_b64 = parts[1]
        padding = (-len(payload_b64)) % 4
        if padding:
            payload_b64 += "=" * padding
        raw = base64.urlsafe_b64decode(payload_b64.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def decode_jwt_scopes(token: Any) -> set[str] | None:
    """Return the ``scp`` scope set of *token*, or ``None`` if undecodable/invalid."""
    if not isinstance(token, str):
        return None
    parts = token.strip().split(".")
    if len(parts) != 3 or not all(parts):
        return None
    payload = decode_jwt_payload(token)
    if not payload:
        return None
    scp = payload.get("scp")
    if scp is None:
        return set()
    if isinstance(scp, str):
        return {s for s in scp.split() if s}
    if isinstance(scp, (list, tuple)):
        if not all(isinstance(s, str) for s in scp):
            return None
        return {s for s in scp if s}
    return None


def is_allowed_hub_identity_jwt(token: Any) -> bool:
    """Hard pre-send guard for any EVE JWT leaving FCTool/FCToolPilot to a Hub.

    Allows ONLY ``scp`` claims whose scopes are a subset of
    ``HUB_ALLOWED_SCOPES`` (empty or solely ``esi-location.read_online.v1``).
    Returns ``False`` if any extra scope is present or if the JWT cannot be
    decoded to confirm its scopes.
    """
    scopes = decode_jwt_scopes(token)
    if scopes is None:
        return False
    return scopes <= HUB_ALLOWED_SCOPES


def is_default_eve_app(auth: Any) -> bool:
    """True iff *auth* uses the default public PKCE EVE app with no secret."""
    if auth is None:
        return False
    client_id = str(getattr(auth, "client_id", "") or "").strip()
    client_secret = str(getattr(auth, "client_secret", "") or "").strip()
    return client_id == DEFAULT_EVE_CLIENT_ID and not client_secret


def _disabled_state_path() -> str:
    return os.path.join(app_dir(), DISABLED_STATE_FILE)


def _load_state_unlocked() -> dict[str, Any] | None:
    path = _disabled_state_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except Exception:
        log.warning("[hub-identity] could not read %s; keeping small tokens disabled", DISABLED_STATE_FILE)
        return None
    return data if isinstance(data, dict) else None


def _persist_baseline_scopes(auth: Any, scopes: frozenset[str] | set[str]) -> None:
    """S3: persist scope names ONLY (never tokens) by char ID before small token."""
    raw_cid = getattr(auth, "_character_id", None) or getattr(auth, "character_id", None)
    try:
        cid = int(raw_cid or 0)
    except (TypeError, ValueError):
        cid = 0
    if cid <= 0:
        return
    clean_scopes = sorted({str(s).strip() for s in scopes if str(s).strip()})
    with _disabled_lock:
        data = _load_state_unlocked()
        if data is None or bool(data.get("disabled", False)):
            return
        baselines = data.get("baselines")
        if not isinstance(baselines, dict):
            baselines = {}
        baselines[str(cid)] = clean_scopes
        payload = {"disabled": False, "baselines": baselines}
        path = _disabled_state_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            app_io.atomic_write_json(path, payload)
        except Exception:
            log.debug("[hub-identity] failed to persist scope baseline", exc_info=True)


def _pop_persisted_baseline(auth: Any) -> set[str] | None:
    raw_cid = getattr(auth, "_character_id", None) or getattr(auth, "character_id", None)
    try:
        cid = int(raw_cid or 0)
    except (TypeError, ValueError):
        cid = 0
    if cid <= 0:
        return None
    with _disabled_lock:
        data = _load_state_unlocked()
        if not data or bool(data.get("disabled", False)):
            return None
        baselines = data.get("baselines")
        if not isinstance(baselines, dict):
            return None
        raw_list = baselines.pop(str(cid), None)
        if not isinstance(raw_list, list):
            return None
        path = _disabled_state_path()
        try:
            app_io.atomic_write_json(path, {"disabled": False, "baselines": baselines})
        except Exception:
            pass
        return {str(s).strip() for s in raw_list if str(s).strip()}


def is_small_token_disabled() -> bool:
    """True when this PC permanently disabled small-token requests."""
    with _disabled_lock:
        data = _load_state_unlocked()
        if data is None:
            return True
        if not data:
            return False
        return bool(data.get("disabled", False))


def disable_small_tokens_permanently(
    reason: str,
    *,
    lost_scopes: list[str] | tuple[str, ...] = (),
) -> None:
    """Persistently stop requesting small EVE identity tokens on this PC."""
    clean_lost = sorted({str(s).strip() for s in (lost_scopes or ()) if str(s).strip()})
    payload = {
        "disabled": True,
        "reason": str(reason or "scope loss detected").strip()[:200],
        "lost_scopes": clean_lost,
        "disabled_at": round(time.time(), 3),
    }
    with _disabled_lock:
        path = _disabled_state_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            app_io.atomic_write_json(path, payload)
        except Exception:
            log.warning("[hub-identity] failed to persist %s", DISABLED_STATE_FILE, exc_info=True)
    log.warning(
        "[hub-identity] small-token requests disabled permanently: %s (lost=%s)",
        payload["reason"],
        ", ".join(clean_lost) if clean_lost else "none",
    )


def read_auth_scopes(auth: Any) -> set[str] | None:
    """Non-blocking read of granted scopes for *auth*.

    Inspects only in-memory ``_access_token`` and ``_last_scopes``; never reads
    ``auth.access_token`` (zero SSO POSTs). Returns ``None`` if unknown.
    """
    if auth is None:
        return set()
    raw_at = getattr(auth, "_access_token", _MISSING)
    raw_rt = getattr(auth, "_refresh_token", _MISSING)
    raw_last = getattr(auth, "_last_scopes", _MISSING)
    if (raw_at is not _MISSING) or (raw_rt is not _MISSING) or (raw_last is not _MISSING):
        token = None if raw_at is _MISSING else raw_at
        if isinstance(token, str) and token:
            scopes = decode_jwt_scopes(token)
            if scopes is not None:
                return scopes
        cached = None if raw_last is _MISSING else raw_last
        if cached is not None:
            try:
                return set(cached)
            except TypeError:
                pass
        rt = None if raw_rt is _MISSING else raw_rt
        if rt:
            return None
        return set()
    checker = getattr(auth, "has_scope", None)
    if callable(checker):
        try:
            return {HUB_IDENTITY_SCOPE} if bool(checker(HUB_IDENTITY_SCOPE)) else set()
        except Exception:
            return set()
    return set()


def auth_has_online_scope(auth: Any) -> bool | None:
    """Return ``True`` if online scope is granted, ``False`` if missing, ``None`` if unknown."""
    scopes = read_auth_scopes(auth)
    if scopes is None:
        return None
    return HUB_IDENTITY_SCOPE in scopes


def _resolve_sso_token_url(token_url: str) -> str:
    explicit = str(token_url or "").strip()
    if explicit:
        return explicit
    mod = sys.modules.get("esi_auth")
    mod_url = str(getattr(mod, "SSO_TOKEN_URL", "") or "").strip() if mod is not None else ""
    return mod_url or DEFAULT_SSO_TOKEN_URL


def _in_hub_refresh_backoff(auth: Any) -> bool:
    retry_at = float(getattr(auth, "_hub_refresh_retry_at", 0.0) or 0.0)
    if retry_at <= 0.0:
        return False
    return time.monotonic() < retry_at


def _note_hub_refresh_failure(auth: Any) -> None:
    prev = float(getattr(auth, "_hub_refresh_backoff", 0.0) or 0.0)
    delay = _REFRESH_BACKOFF_FIRST_S if prev <= 0.0 else min(prev * 2.0, _REFRESH_BACKOFF_MAX_S)
    auth._hub_refresh_backoff = delay
    auth._hub_refresh_retry_at = time.monotonic() + delay


def _clear_hub_refresh_backoff(auth: Any) -> None:
    auth._hub_refresh_backoff = 0.0
    auth._hub_refresh_retry_at = 0.0


def _capture_baseline_if_needed(auth: Any, access_token: Any = None, *, persist: bool = False) -> None:
    existing = getattr(auth, "_hub_small_token_baseline_scopes", None)
    if existing is not None:
        if persist:
            _persist_baseline_scopes(auth, existing)
        return
    tok = access_token if access_token is not None else getattr(auth, "_access_token", None)
    scopes = decode_jwt_scopes(tok) if isinstance(tok, str) and tok else None
    if scopes is None:
        cached = getattr(auth, "_last_scopes", None)
        if cached is not None:
            try:
                scopes = set(cached)
            except TypeError:
                scopes = None
    if scopes is not None:
        frozen = frozenset(scopes)
        auth._hub_small_token_baseline_scopes = frozen
        if persist:
            _persist_baseline_scopes(auth, frozen)


def capture_baseline_scopes(auth: Any, old_access_token: Any) -> None:
    """Capture the pre-refresh scope baseline when a small token was used."""
    if auth is None or not getattr(auth, "_hub_small_token_used", False):
        return
    _capture_baseline_if_needed(auth, old_access_token)


def check_normal_refresh_scopes(auth: Any, new_access_token: Any) -> bool:
    """Check a completed normal refresh's scopes against the pre-small-token baseline.

    Never alters ``_access_token``, ``_refresh_token``, ``_expires_at``, or the
    token file. If any scope disappeared after a small-token request (even across
    a restart, via persisted scope-name baselines in ``hub_identity_disabled.json``),
    disables small tokens permanently on this PC, clears cached small-token fields,
    logs a warning, and returns ``False``.
    """
    if auth is None:
        return True
    used_mem = bool(getattr(auth, "_hub_small_token_used", False))
    new_scopes = decode_jwt_scopes(new_access_token)
    if new_scopes is None:
        return True
    baseline = getattr(auth, "_hub_small_token_baseline_scopes", None) if used_mem else None
    from_disk = False
    if baseline is None:
        disk_base = _pop_persisted_baseline(auth)
        if disk_base is not None:
            baseline = frozenset(disk_base)
            from_disk = True
        elif not used_mem:
            return True
    if baseline is None:
        auth._hub_small_token_baseline_scopes = frozenset(new_scopes)
        return True
    lost = sorted(s for s in baseline if s not in new_scopes)
    if lost:
        char_name = str(getattr(auth, "_character_name", "") or getattr(auth, "character_name", "") or "character")
        disable_small_tokens_permanently(
            f"normal refresh for {char_name} lost scopes after small-token request",
            lost_scopes=lost,
        )
        auth._hub_access_token = None
        auth._hub_expires_at = None
        auth._hub_small_token_used = False
        log.warning(
            "[hub-identity] %s lost ESI scope(s) (%s) at normal refresh; please re-authorize",
            char_name,
            ", ".join(lost),
        )
        return False
    if not from_disk:
        _pop_persisted_baseline(auth)
    auth._hub_small_token_baseline_scopes = frozenset(new_scopes)
    return True


def request_hub_identity_jwt(
    auth: Any,
    *,
    token_url: str = "",
    force_refresh: bool = False,
) -> str:
    """Return a cached or freshly requested online-only Hub JWT for *auth*.

    Uses ONLY separate ``_hub_*`` fields on *auth* under ``auth._refresh_lock``.
    Never reads or modifies ``_access_token`` or ``_expires_at``, and never
    constructs another ``ESIAuth`` instance. Persists any rotated
    ``refresh_token`` immediately via ``auth._save_tokens()``.
    Must NOT be called on the Tk main thread.
    """
    if auth is None or is_small_token_disabled() or not is_default_eve_app(auth):
        return ""

    margin = timedelta(seconds=_EXPIRY_MARGIN_S)
    if not force_refresh:
        now = datetime.now(timezone.utc)
        cached = getattr(auth, "_hub_access_token", None)
        exp = getattr(auth, "_hub_expires_at", None)
        if cached and exp and now + margin < exp:
            return cached.strip() if is_allowed_hub_identity_jwt(cached) else ""

    lock = getattr(auth, "_refresh_lock", None)
    ctx = lock if lock is not None else nullcontext()
    with ctx:
        if is_small_token_disabled() or not is_default_eve_app(auth):
            return ""
        now = datetime.now(timezone.utc)
        if not force_refresh:
            cached = getattr(auth, "_hub_access_token", None)
            exp = getattr(auth, "_hub_expires_at", None)
            if cached and exp and now + margin < exp:
                return cached.strip() if is_allowed_hub_identity_jwt(cached) else ""
        rt = str(getattr(auth, "_refresh_token", "") or "")
        if not rt:
            return ""
        if _in_hub_refresh_backoff(auth):
            return ""

        _capture_baseline_if_needed(auth, persist=True)
        auth._hub_small_token_used = True

        session = getattr(auth, "_session", None)
        if session is None:
            return ""
        url = _resolve_sso_token_url(token_url)
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        data = {
            "grant_type": "refresh_token",
            "refresh_token": rt,
            "client_id": str(getattr(auth, "client_id", "") or "").strip(),
            "scope": HUB_IDENTITY_SCOPE,
        }
        try:
            resp = session.post(url, headers=headers, data=data, timeout=15)
        except Exception as exc:
            log.warning("[hub-identity] small-token refresh failed: %s", type(exc).__name__)
            auth._hub_access_token = None
            auth._hub_expires_at = None
            _note_hub_refresh_failure(auth)
            return ""

        if not getattr(resp, "ok", False):
            status = getattr(resp, "status_code", 0)
            log.warning("[hub-identity] small-token refresh returned HTTP %s", status)
            auth._hub_access_token = None
            auth._hub_expires_at = None
            _note_hub_refresh_failure(auth)
            return ""

        try:
            body = resp.json()
        except Exception as exc:
            log.warning("[hub-identity] small-token response parse error: %s", type(exc).__name__)
            auth._hub_access_token = None
            auth._hub_expires_at = None
            _note_hub_refresh_failure(auth)
            return ""

        # Persist rotated refresh_token immediately without touching _access_token.
        new_rt = body.get("refresh_token") if isinstance(body, dict) else None
        if isinstance(new_rt, str) and new_rt and new_rt != rt:
            auth._refresh_token = new_rt
            saver = getattr(auth, "_save_tokens", None)
            if callable(saver):
                try:
                    saver()
                except Exception:
                    log.warning("[hub-identity] failed to persist rotated refresh token", exc_info=True)

        candidate = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(candidate, str) or not is_allowed_hub_identity_jwt(candidate):
            log.warning("[hub-identity] rejecting small token (extra or undecodable scopes)")
            auth._hub_access_token = None
            auth._hub_expires_at = None
            _note_hub_refresh_failure(auth)
            return ""

        clean = candidate.strip()
        try:
            expires_in = int((body.get("expires_in", 1199) if isinstance(body, dict) else 1199) or 1199)
        except (TypeError, ValueError):
            expires_in = 1199
        auth._hub_access_token = clean
        auth._hub_expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(1, expires_in))
        _clear_hub_refresh_backoff(auth)
        return clean
