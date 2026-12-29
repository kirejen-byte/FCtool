"""FCTool fleet-member mode (Job 5a, Part 1): shared MOTD helpers, FCPilot sender mark,
and multi-character auto-linking manager.

Zero Tk, zero ``fc_gui``/``pilot_gui``/``message_targets`` imports.
Both FCPilot and FCTool import the shared MOTD helpers and sender-mark rules from here.

Security invariants:
- NEVER passes ``eve_jwt_provider`` to ``BeaconClient`` (member links send no
  EVE token). To link you as co-FC, FCTool sends the hub a short-lived sign-in
  token that can only read your online status. Your full EVE login never leaves
  this PC.
- Only ``https://`` (or loopback ``http://``) URLs are accepted.
- Tokens persist in ``member_beacon_tokens.json`` (separate from FCPilot's
  ``pilot_beacon_tokens.json``).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import app_version
import beacon_client
import chat_monitor
import hub_protocol
import motd_autolink
import telemetry_collector

log = logging.getLogger(__name__)

MEMBER_BEACON_TOKENS_NAME = "member_beacon_tokens.json"
MEMBER_CHAT_STATE_NAME = "member_chat_state.json"
REFUSED_CODE_TTL_S = 600.0
OLD_FLEET_LOG_AGE_S = 12.0 * 3600.0
RELOGIN_GRACE_S = 15.0
_MAX_CODE_TRACK = 32
_MAX_OWN_SENT_IDS = 128
_MAX_SEEN_EVERYONE_IDS = 256
_SLOW_CONFLICT_RETRY_S = 60.0

_LOCAL_LOG_WITH_ID_RE = re.compile(r"^local_(\d{8})_(\d{6})_(\d+)\.txt$", re.IGNORECASE)
_LOCAL_LOG_NO_ID_RE = re.compile(r"^local_(\d{8})_(\d{6})\.txt$", re.IGNORECASE)
_LOG_CHAR_ID_RE = re.compile(r"_(\d{8})_(\d{6})_(\d+)\.txt$", re.IGNORECASE)

_MUTEX_PREFIX = "Local\\FCTool.PilotSender."
_MEMBER_MUTEX_PREFIX = "Local\\FCTool.MemberSender."
TAKEOVER_WAIT_S = 62.0
_SCOPE_ENV = "FCTOOL_INSTANCE_SCOPE"
_SCOPE_MAX = 64
_SYNCHRONIZE = 0x00100000


# ── Shared MOTD helpers (used by both FCPilot and FCTool) ───────────────────

def is_real_fleet_motd(motd: Any) -> bool:
    """Accept only authentic Fleet channel MOTDs with a ``fleet_`` channel ID (P8)."""
    channel = str(getattr(motd, "channel", "") or "").strip()
    if channel != "Fleet":
        return False
    channel_id = str(getattr(motd, "channel_id", "") or "").strip()
    if not channel_id or not channel_id.startswith("fleet_"):
        return False
    return True


def is_allowed_hub_url(url: str) -> bool:
    """Allow ``https://`` always; allow ``http://`` ONLY for loopback."""
    clean = str(url or "").strip()
    if not clean:
        return False
    return bool(hub_protocol.is_valid_hub_url(clean)[0])


class RefusedCodeTracker:
    """Bounded TTL tracker for hub-refused MOTD member codes."""

    def __init__(self, ttl_s: float = REFUSED_CODE_TTL_S, max_entries: int = _MAX_CODE_TRACK) -> None:
        self._ttl_s = float(ttl_s)
        self._max_entries = max(1, int(max_entries))
        self._entries: OrderedDict[str, float] = OrderedDict()

    def prune(self, now: float | None = None) -> bool:
        if not self._entries:
            return False
        cur = time.monotonic() if now is None else float(now)
        expired = [
            k for k, ts in self._entries.items()
            if not isinstance(ts, (int, float)) or (cur - float(ts)) >= self._ttl_s
        ]
        for k in expired:
            self._entries.pop(k, None)
        return bool(expired)

    def record(self, code: str, now: float | None = None) -> None:
        norm = hub_protocol.normalize_member_code(code)
        if not norm:
            return
        cur = time.monotonic() if now is None else float(now)
        self.prune(cur)
        if norm in self._entries:
            self._entries[norm] = cur
            self._entries.move_to_end(norm)
        else:
            while len(self._entries) >= self._max_entries:
                self._entries.popitem(last=False)
            self._entries[norm] = cur

    def is_refused(self, code: str, now: float | None = None) -> bool:
        norm = hub_protocol.normalize_member_code(code)
        if not norm:
            return False
        self.prune(now)
        return norm in self._entries

    def clear(self) -> None:
        self._entries.clear()


class ClosedCodeTracker:
    """Bounded tracker for room-closed (HTTP 410) MOTD member codes."""

    def __init__(self, max_entries: int = _MAX_CODE_TRACK) -> None:
        self._max_entries = max(1, int(max_entries))
        self._codes: set[str] = set()

    def record(self, code: str) -> None:
        norm = hub_protocol.normalize_member_code(code)
        if not norm:
            return
        if len(self._codes) >= self._max_entries:
            self._codes.clear()
        self._codes.add(norm)

    def is_closed(self, code: str) -> bool:
        norm = hub_protocol.normalize_member_code(code)
        return bool(norm and norm in self._codes)

    def clear(self) -> None:
        self._codes.clear()


# ── Cross-app sender mark (FCPilot holds, FCTool only checks existence) ──────

def _scope_suffix() -> str:
    raw = os.environ.get(_SCOPE_ENV, "")
    if not raw:
        return ""
    safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in raw)
    safe = safe[:_SCOPE_MAX].strip("._")
    if not safe or safe.casefold() == "pilot":
        return ""
    return f".scope.{safe}"


def pilot_sender_mutex_name(pilot_name: str) -> str:
    """Session-scoped Win32 named mutex path for a hashed character name (FCPilot)."""
    norm = str(pilot_name or "").strip().casefold()
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]
    return f"{_MUTEX_PREFIX}{digest}{_scope_suffix()}"


def member_sender_mutex_name(pilot_name: str) -> str:
    """Session-scoped Win32 named mutex path for a hashed character name (FCTool member)."""
    norm = str(pilot_name or "").strip().casefold()
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]
    return f"{_MEMBER_MUTEX_PREFIX}{digest}{_scope_suffix()}"


def _win32_kernel32():
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenMutexW.restype = wintypes.HANDLE
    k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    k32.ReleaseMutex.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


class _NamedSenderMark:
    """Session-scoped Win32 mutex holder keyed by hashed character name."""

    def __init__(self, name_fn: Callable[[str], str] = pilot_sender_mutex_name) -> None:
        self._name_fn = name_fn
        self._lock = threading.RLock()
        self._handles: dict[str, Any] = {}  # casefold key -> HANDLE
        self._k32 = None
        try:
            self._k32 = _win32_kernel32()
        except Exception:
            self._k32 = None

    def active_keys(self) -> set[str]:
        with self._lock:
            return set(self._handles.keys())

    def hold(self, pilot_name: str) -> bool:
        key = str(pilot_name or "").strip().casefold()
        if not key or self._k32 is None:
            return False
        with self._lock:
            if key in self._handles:
                return True
            mname = self._name_fn(key)
            try:
                h = self._k32.CreateMutexW(None, True, mname)
                if h:
                    self._handles[key] = h
                    return True
            except Exception:
                log.debug("[member-mark] CreateMutexW failed", exc_info=True)
            return False

    def release(self, pilot_name: str) -> None:
        key = str(pilot_name or "").strip().casefold()
        if not key:
            return
        with self._lock:
            h = self._handles.pop(key, None)
        self._close_handle(h)

    def sync_active(self, pilot_names: Iterable[str]) -> None:
        want = {str(n or "").strip().casefold() for n in pilot_names if str(n or "").strip()}
        with self._lock:
            to_drop = [k for k in self._handles if k not in want]
            dropped_handles = [self._handles.pop(k) for k in to_drop]
        for h in dropped_handles:
            self._close_handle(h)
        for key in want:
            self.hold(key)

    def close_all(self) -> None:
        with self._lock:
            handles = list(self._handles.values())
            self._handles.clear()
        for h in handles:
            self._close_handle(h)

    def _close_handle(self, h: Any) -> None:
        if not h or self._k32 is None:
            return
        try:
            self._k32.ReleaseMutex(h)
        except Exception:
            pass
        try:
            self._k32.CloseHandle(h)
        except Exception:
            pass


class PilotSenderMark(_NamedSenderMark):
    """Held by FCPilot ONLY for characters it is actively sending telemetry for."""

    def __init__(self) -> None:
        super().__init__(pilot_sender_mutex_name)


class MemberSenderMark(_NamedSenderMark):
    """Held by FCTool ONLY for characters it is actively sending telemetry for."""

    def __init__(self) -> None:
        super().__init__(member_sender_mutex_name)


def _probe_sender_mutex(pilot_name: str, name_fn: Callable[[str], str]) -> bool:
    key = str(pilot_name or "").strip().casefold()
    if not key:
        return False
    try:
        k32 = _win32_kernel32()
        if k32 is None:
            return False
        mname = name_fn(key)
        h = k32.OpenMutexW(_SYNCHRONIZE, False, mname)
        if not h:
            return False
        try:
            k32.CloseHandle(h)
        except Exception:
            pass
        return True
    except Exception:
        return False


def is_fcpilot_sending(pilot_name: str) -> bool:
    """Non-owning check used by FCTool: True iff FCPilot holds the sender mark."""
    return _probe_sender_mutex(pilot_name, pilot_sender_mutex_name)


def is_fctool_sending(pilot_name: str) -> bool:
    """Non-owning check used by FCPilot: True iff FCTool holds the sender mark."""
    return _probe_sender_mutex(pilot_name, member_sender_mutex_name)


# ── Character slot & manager for FCTool fleet-member mode ───────────────────

def is_old_fleet_log(fp: str | None, max_age_s: float = OLD_FLEET_LOG_AGE_S) -> bool:
    """Return True if ``fp`` exists and was last modified more than ``max_age_s`` ago."""
    if not fp:
        return False
    try:
        return (time.time() - os.path.getmtime(fp)) > max_age_s
    except OSError:
        return False


def _record_local_entry(
    name: str,
    full_path: str,
    by_char_id: dict[str, datetime],
    no_id_locals: list[tuple[datetime, str]],
) -> None:
    m_id = _LOCAL_LOG_WITH_ID_RE.match(name)
    if m_id:
        d, t, cid = m_id.group(1), m_id.group(2), m_id.group(3)
        try:
            dt = datetime(int(d[:4]), int(d[4:6]), int(d[6:]),
                          int(t[:2]), int(t[2:4]), int(t[4:]))
        except ValueError:
            return
        prev = by_char_id.get(cid)
        if prev is None or dt > prev:
            by_char_id[cid] = dt
        return
    m_noid = _LOCAL_LOG_NO_ID_RE.match(name)
    if m_noid:
        d, t = m_noid.group(1), m_noid.group(2)
        try:
            dt = datetime(int(d[:4]), int(d[4:6]), int(d[6:]),
                          int(t[:2]), int(t[2:4]), int(t[4:]))
        except ValueError:
            return
        no_id_locals.append((dt, full_path))


def _finalize_local_index(
    by_char_id: dict[str, datetime],
    no_id_locals: list[tuple[datetime, str]],
    target: dict[str, Any],
) -> None:
    target["by_char_id"] = by_char_id
    target["no_id_locals"] = sorted(no_id_locals, key=lambda item: item[0], reverse=True)[:50]


def scan_local_login_index(logs_path: str) -> dict[str, Any]:
    """Scan ``Local_*.txt`` filenames in ``logs_path`` without opening files.

    Used only as a fallback by callers that did not already pass
    ``local_stamps_out`` to :func:`scan_newest_fleet_logs`.
    """
    by_char_id: dict[str, datetime] = {}
    no_id_locals: list[tuple[datetime, str]] = []
    if logs_path and os.path.isdir(logs_path):
        try:
            with os.scandir(logs_path) as it:
                for entry in it:
                    nm_low = entry.name.lower()
                    if not nm_low.startswith("local_") or not nm_low.endswith(".txt"):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    _record_local_entry(entry.name, entry.path, by_char_id, no_id_locals)
        except OSError:
            pass
    out: dict[str, Any] = {}
    _finalize_local_index(by_char_id, no_id_locals, out)
    return out


def has_later_local_login(
    fleet_fp: str | None,
    pilot_name: str | None,
    local_index: dict[str, Any] | None,
    *,
    grace_s: float = RELOGIN_GRACE_S,
    max_no_id_opens: int = 20,
) -> bool:
    """Return True if a newer ``Local_*.txt`` login exists for the same character.

    EVE creates a new ``Local_YYYYMMDD_HHMMSS_<charID>.txt`` on every login.
    A grace window allows ``Local_`` and ``Fleet_`` files created at the same
    login to differ by a few seconds.
    """
    if not fleet_fp or not local_index:
        return False
    base = os.path.basename(fleet_fp)
    m_fleet = chat_monitor._match_session_stamp(base)
    if not m_fleet:
        return False
    try:
        fleet_dt = chat_monitor._stamp_datetime(m_fleet)
    except ValueError:
        return False

    m_cid = _LOG_CHAR_ID_RE.search(base)
    char_id = m_cid.group(3) if m_cid else ""
    if char_id:
        newest_local = (local_index.get("by_char_id") or {}).get(char_id)
        if newest_local is not None and (newest_local - fleet_dt).total_seconds() > grace_s:
            return True

    no_id_locals = local_index.get("no_id_locals") or ()
    target_cf = str(pilot_name or "").strip().casefold()
    if no_id_locals and target_cf:
        opens = 0
        for loc_dt, loc_fp in no_id_locals:
            if (loc_dt - fleet_dt).total_seconds() <= grace_s:
                break
            if opens >= max_no_id_opens:
                break
            opens += 1
            meta = chat_monitor._header_meta(loc_fp)
            if meta is None:
                continue
            found_listener, found_ch, _found_cid = meta
            if (
                found_ch
                and found_ch.strip().lower() == "local"
                and found_listener
                and found_listener.strip().casefold() == target_cf
            ):
                return True
    return False


def scan_newest_fleet_logs(
    logs_path: str,
    channel: str = "Fleet",
    wanted: Iterable[str] | None = None,
    *,
    max_age_s: float = 14.0 * 86400.0,
    max_opens: int = 400,
    local_stamps_out: dict[str, Any] | None = None,
) -> dict[str, tuple[str, str]]:
    """Single shared ``os.scandir`` pass matching newest ``Fleet*.txt`` per pilot.

    If *wanted* is ``None``, returns the newest authentic ``fleet_`` log for every
    listener seen within *max_age_s*. When *local_stamps_out* is given, also
    collects ``Local_*.txt`` login timestamps from the same directory scan
    (zero extra folder walks). Returns ``{listener_casefold: (filepath, channel_id)}``.
    """
    if not logs_path or not os.path.isdir(logs_path):
        if local_stamps_out is not None:
            _finalize_local_index({}, [], local_stamps_out)
        return {}
    wanted_set: set[str] | None = None
    if wanted is not None:
        wanted_set = {
            str(nm or "").strip().casefold()
            for nm in wanted
            if str(nm or "").strip()
        }
        if not wanted_set:
            if local_stamps_out is not None:
                _finalize_local_index({}, [], local_stamps_out)
            return {}
    prefix = (channel or "Fleet").strip().lower()
    cloud_mask = int(getattr(chat_monitor, "_CLOUD_PLACEHOLDER_ATTRS", 0) or 0)
    cutoff = (time.time() - float(max_age_s)) if max_age_s and max_age_s > 0 else 0.0
    candidates: list[tuple[tuple, str]] = []
    by_char_id: dict[str, datetime] = {}
    no_id_locals: list[tuple[datetime, str]] = []
    try:
        with os.scandir(logs_path) as it:
            for entry in it:
                nm_low = entry.name.lower()
                if local_stamps_out is not None and nm_low.startswith("local_") and nm_low.endswith(".txt"):
                    try:
                        if entry.is_file(follow_symlinks=False):
                            _record_local_entry(entry.name, entry.path, by_char_id, no_id_locals)
                    except OSError:
                        pass
                    continue
                if prefix and not nm_low.startswith(prefix):
                    continue
                if not nm_low.endswith(".txt"):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if cloud_mask and (getattr(st, "st_file_attributes", 0) & cloud_mask):
                    continue
                if cutoff and st.st_mtime < cutoff:
                    continue
                full = entry.path
                m = chat_monitor._match_session_stamp(entry.name)
                if m:
                    try:
                        sort_key: tuple = (1, chat_monitor._stamp_datetime(m), full)
                    except ValueError:
                        sort_key = (0, st.st_mtime, full)
                else:
                    sort_key = (0, st.st_mtime, full)
                candidates.append((sort_key, full))
    except OSError:
        if local_stamps_out is not None:
            _finalize_local_index(by_char_id, no_id_locals, local_stamps_out)
        return {}

    if local_stamps_out is not None:
        _finalize_local_index(by_char_id, no_id_locals, local_stamps_out)

    if not candidates:
        return {}
    candidates.sort(key=lambda item: item[0], reverse=True)

    found: dict[str, tuple[str, str]] = {}
    remaining = set(wanted_set) if wanted_set is not None else None
    opens = 0
    open_cap = max(0, int(max_opens))
    for _sort_key, full in candidates:
        if remaining is not None and not remaining:
            break
        if opens >= open_cap:
            break
        opens += 1
        meta = chat_monitor._header_meta(full)
        if meta is None:
            continue
        found_listener, found_ch, found_cid = meta
        if not found_listener:
            continue
        if found_ch and found_ch.strip().lower() != "fleet":
            continue
        cid = str(found_cid or "").strip()
        if not cid.lower().startswith("fleet_"):
            continue
        ln_cf = found_listener.strip().casefold()
        if remaining is not None:
            if ln_cf in remaining:
                found[ln_cf] = (full, cid)
                remaining.discard(ln_cf)
        elif ln_cf not in found:
            found[ln_cf] = (full, cid)
    return found


@dataclass
class MemberSlot:
    name: str
    key: str
    collector: telemetry_collector.TelemetryCollector
    motd_linker: motd_autolink.MotdAutoLinker
    beacon: beacon_client.BeaconClient
    current_fleet_channel_id: str = ""
    linked_fleet_file: str = ""
    motd_state: str = "none"          # "none" | "no_code" | "has_code"
    fcpilot_active: bool = False
    takeover_until_mono: float = 0.0
    seen_via_live_client: bool = False
    missing_live_ticks: int = 0
    last_status_state: str = "idle"
    last_status_detail: str = ""
    role_state: dict[str, Any] = field(default_factory=dict)
    prev_role_states: dict[str, str] = field(default_factory=dict)
    role_ops_accepted: dict[str, int] = field(default_factory=dict)
    role_pending_clicks: dict[str, dict[str, Any]] = field(default_factory=dict)
    doctrine_version: int = 0
    doctrine_fits_payload: dict[str, Any] | None = None
    doctrine_gen: int = 0
    fit_check_result: dict[str, Any] | None = None
    fit_check_text: str = ""
    fit_check_status: str = ""


def _classify_beacon_state(snap: dict[str, Any]) -> tuple[str, str]:
    """Map exact ``BeaconClient.status_snapshot()`` keys to plain user-facing state."""
    st = str(snap.get("state") or "idle").strip().lower()
    err = str(snap.get("last_error") or "").strip().lower()
    http_status = int(snap.get("last_http_status") or 0)
    packets_sent = int(snap.get("packets_sent") or 0)
    if http_status == 404:
        return ("needs_update", "this hub needs an update")
    if snap.get("in_fleet") is False:
        return ("not_in_fleet", "not in this fleet")
    if st == "conflict" or bool(snap.get("conflict")):
        return ("conflict", "sent by another program")
    if http_status == 429 or "too many" in err or "claim" in err or "rate limit" in err:
        return ("too_many", "too many characters from this network")
    if st in ("closed", "invalid_code", "insecure_url"):
        return ("waiting", "waiting for a code in the MOTD")
    if st == "disabled":
        return ("off", "off")
    if st == "linked":
        if err and (http_status == 0 or http_status >= 500 or packets_sent == 0):
            return ("unreachable", "hub not reachable")
        return ("linked", "linked, sending")
    if snap.get("room_code"):
        return ("connecting", "waiting for hub reply")
    return ("waiting", "waiting for a code in the MOTD")


class MemberLinkManager:
    """Owns FCTool's fleet-member telemetry links (one BeaconClient per character).

    Thread-safe: ``ChatMonitor`` and ``GamelogMonitor`` threads may call
    ``observe_motd`` / ``observe_gamelog_event`` concurrently with Tk ticks.
    """

    def __init__(
        self,
        *,
        app_dir: str,
        get_hub_url: Callable[[], str],
        get_motd_prefix: Callable[[], str] = lambda: hub_protocol.DEFAULT_MOTD_PREFIX,
        get_logs_path: Callable[[], str] = lambda: "",
        is_enabled: Callable[[], bool] = lambda: True,
        get_disabled_chars: Callable[[], Iterable[str]] = lambda: (),
        discover_chars_fn: Callable[[], Iterable[str]] | None = None,
        on_toast: Callable[[str, str, dict[str, Any]], None] | None = None,
        on_status_changed: Callable[[], None] | None = None,
        fcpilot_active_fn: Callable[[str], bool] = is_fcpilot_sending,
        beacon_factory: Callable[..., beacon_client.BeaconClient] | None = None,
        chat_monitor_factory: Callable[..., chat_monitor.ChatMonitor] | None = None,
        client_ver: str | None = None,
        heartbeat_interval_s: float = 15.0,
        get_esi_accounts: Callable[[], Iterable[Any]] | None = None,
        get_local_doctrine_payload: Callable[[], dict[str, Any] | None] | None = None,
        get_type_catalog: Callable[[], Any] | None = None,
        on_role_state_changed: Callable[[], None] | None = None,
        on_role_placed: Callable[[str, dict[str, Any]], None] | None = None,
        on_fit_check_changed: Callable[[], None] | None = None,
        on_links: Callable[[dict[str, Any]], None] | None = None,
        get_fc_room_fleet_id: Callable[[], int | None] | None = None,
        get_screen_fleet_id: Callable[[], int | None] | None = None,
        get_tracked_char: Callable[[], str] | None = None,
    ) -> None:
        self._app_dir = str(app_dir or "")
        self._get_hub_url = get_hub_url
        self._get_motd_prefix = get_motd_prefix
        self._get_logs_path = get_logs_path
        self._is_enabled = is_enabled
        self._get_disabled_chars = get_disabled_chars
        self._discover_chars_fn = discover_chars_fn
        self._on_toast = on_toast
        self._on_status_changed = on_status_changed
        self._fcpilot_active_fn = fcpilot_active_fn
        self._beacon_factory = beacon_factory or beacon_client.BeaconClient
        self._chat_monitor_factory = chat_monitor_factory or chat_monitor.ChatMonitor
        self._get_esi_accounts = get_esi_accounts
        self._get_local_doctrine_payload = get_local_doctrine_payload
        self._get_type_catalog = get_type_catalog
        self._on_role_state_changed = on_role_state_changed
        self._on_role_placed = on_role_placed
        self._on_fit_check_changed = on_fit_check_changed
        self._on_links_cb = on_links
        self._get_fc_room_fleet_id = get_fc_room_fleet_id
        self._get_screen_fleet_id = get_screen_fleet_id
        self._get_tracked_char = get_tracked_char
        self._links_payload: dict[str, Any] | None = None
        self._links_requester_key: str = ""
        self._fit_assets_cache: dict[str, tuple[list[Any], float | None, float, float]] = {}
        self._fit_ship_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._fit_last_sig: dict[str, tuple[int, int, int]] = {}
        self._fit_err_until: dict[str, float] = {}
        self._fit_poll_inflight = False
        self._fit_last_poll_mono = 0.0
        self._client_ver = str(client_ver or f"fctool-{app_version.APP_VERSION}")
        self._heartbeat_interval_s = max(5.0, float(heartbeat_interval_s))

        self._token_store_path = (
            os.path.join(self._app_dir, MEMBER_BEACON_TOKENS_NAME) if self._app_dir else None
        )
        self._token_store_lock = beacon_client._token_store_lock_for(self._token_store_path)

        self._lock = threading.RLock()
        self._slots: dict[str, MemberSlot] = {}
        self._seen_chars: dict[str, str] = {}   # casefold -> display name
        self._last_motds: dict[str, Any] = {}   # casefold -> latest MotdEvent
        self._live_keys: set[str] | None = None
        self._prev_fleet_file: dict[str, tuple[str, int, float]] = {}
        self._scanned_live_keys: set[str] = set()
        self._pending_live_scan: set[str] = set()
        self._member_marks = MemberSenderMark()
        self._takeover_wait_s: float = TAKEOVER_WAIT_S
        self._refused = RefusedCodeTracker()
        self._closed = ClosedCodeTracker()
        self._own_sent_ids: OrderedDict[int, float] = OrderedDict()
        self._seen_everyone: OrderedDict[tuple[str, str, int], float] = OrderedDict()

        self._chat_mon: chat_monitor.ChatMonitor | None = None
        self._chat_logs_path: str = ""
        self._chat_stop = threading.Event()
        self._chat_thread: threading.Thread | None = None
        self._running = False
        self._last_url = ""
        self._last_prefix = ""

    # ── Public queries ──────────────────────────────────────────────────────

    def _active_url(self) -> str:
        raw = str(self._get_hub_url() or "").strip().rstrip("/")
        return raw if is_allowed_hub_url(raw) else ""

    def _active_prefix(self) -> str:
        raw = str(self._get_motd_prefix() or hub_protocol.DEFAULT_MOTD_PREFIX).strip().upper()
        return raw if (raw and raw.isascii() and raw.isalnum()) else hub_protocol.DEFAULT_MOTD_PREFIX

    def _disabled_keys(self) -> set[str]:
        try:
            raw = self._get_disabled_chars() or ()
        except Exception:
            raw = ()
        return {str(n or "").strip().casefold() for n in raw if str(n or "").strip()}

    def wants_gamelog(self) -> bool:
        """True iff member mode is enabled AND a valid hub URL is configured."""
        return bool(self._active_url() and self._is_enabled())

    def seen_characters(self) -> list[str]:
        """Sorted display names of characters seen on this PC."""
        with self._lock:
            names = list(self._seen_chars.values())
        names.sort(key=str.casefold)
        return names

    def record_own_sent_message(self, msg_id: Any) -> None:
        """Remember a message ID sent by THIS FCTool so we ack it without showing a toast."""
        if not isinstance(msg_id, int) or isinstance(msg_id, bool) or msg_id < 1:
            return
        with self._lock:
            self._own_sent_ids[msg_id] = time.monotonic()
            self._own_sent_ids.move_to_end(msg_id)
            while len(self._own_sent_ids) > _MAX_OWN_SENT_IDS:
                self._own_sent_ids.popitem(last=False)

    def _is_own_sent_message(self, msg_id: int) -> bool:
        with self._lock:
            return msg_id in self._own_sent_ids

    # ── Lifecycle ───────────────────────────────────────────────────────────

    def start_or_sync(self) -> None:
        """Start, sync, or stop member mode based on current hub URL & enabled flag."""
        url = self._active_url()
        prefix = self._active_prefix()
        enabled = bool(self._is_enabled())

        if not url or not enabled:
            if self._running or self._chat_mon is not None or self._slots:
                self.stop()
            self._last_url = url
            self._last_prefix = prefix
            return

        self._running = True
        url_changed = bool(self._last_url and self._last_url != url)
        self._last_url = url
        self._last_prefix = prefix

        if url_changed:
            self._refused.clear()
            self._closed.clear()
            self._stop_all_slots()

        # Sync discovered live characters (never from FCTool's login list).
        # None (or exception) keeps existing slots for this pass; an empty list
        # means no clients are running and drops slots after 2 checks (J5a-11).
        live_keys: set[str] | None = None
        if callable(self._discover_chars_fn):
            try:
                raw_live = self._discover_chars_fn()
                discover_ok = raw_live is not None
            except Exception:
                raw_live = None
                discover_ok = False
            if discover_ok:
                live_set: dict[str, str] = {}
                for nm in (raw_live or ()):
                    clean = str(nm or "").strip()
                    if clean:
                        live_set[clean.casefold()] = clean
                with self._lock:
                    live_keys = set(live_set.keys())
                    self._live_keys = set(live_keys)
                    for lk, disp in live_set.items():
                        self._seen_chars[lk] = disp
                        if lk not in self._scanned_live_keys:
                            self._scanned_live_keys.add(lk)
                            self._pending_live_scan.add(lk)
                        slot_existing = self._slots.get(lk)
                        if slot_existing is not None:
                            slot_existing.seen_via_live_client = True
                            slot_existing.missing_live_ticks = 0
                    for old_k in list(self._scanned_live_keys):
                        if old_k not in live_keys and old_k not in self._slots:
                            self._scanned_live_keys.discard(old_k)
                            self._pending_live_scan.discard(old_k)

        # Ensure Fleet chat monitor watches ALL listeners when a logs folder exists.
        logs_path = str(self._get_logs_path() or "").strip()
        if logs_path and os.path.isdir(logs_path):
            if self._chat_mon is None or self._chat_logs_path != logs_path:
                self._stop_chat_monitor()
                self._start_chat_monitor(logs_path)
        else:
            self._stop_chat_monitor()

        # Sync per-character FCPilot sender marks, takeover wait, disabled filter, closed clients.
        now_m = time.monotonic()
        disabled = self._disabled_keys()
        to_stop: list[MemberSlot] = []
        to_reconfig: list[tuple[MemberSlot, bool, str]] = []
        with self._lock:
            for key, slot in list(self._slots.items()):
                if key in disabled:
                    to_stop.append(self._slots.pop(key))
                    self._last_motds.pop(key, None)
                    self._prev_fleet_file.pop(key, None)
                    continue
                if live_keys is not None and key not in live_keys:
                    slot.missing_live_ticks += 1
                    if slot.missing_live_ticks >= 2:
                        to_stop.append(self._slots.pop(key))
                        self._seen_chars.pop(key, None)
                        self._last_motds.pop(key, None)
                        self._prev_fleet_file.pop(key, None)
                        self._scanned_live_keys.discard(key)
                        self._pending_live_scan.discard(key)
                        continue
                slot.motd_linker.set_prefix(prefix)
                snap = slot.beacon.status_snapshot()
                fc_active = bool(self._fcpilot_active_fn(slot.name))
                if fc_active:
                    slot.takeover_until_mono = 0.0
                elif slot.fcpilot_active:
                    # FCPilot just exited/released mark: wait 62s before first try (avoid 403 conflict).
                    slot.takeover_until_mono = now_m + self._takeover_wait_s
                waiting_takeover = (not fc_active) and (slot.takeover_until_mono > now_m)
                if not fc_active and not waiting_takeover and slot.takeover_until_mono:
                    slot.takeover_until_mono = 0.0
                want_enabled = (not fc_active) and (not waiting_takeover)
                need_cfg = (
                    snap.get("hub_url") != url
                    or fc_active != slot.fcpilot_active
                    or (snap.get("state") == "disabled" and want_enabled)
                    or (snap.get("state") != "disabled" and not want_enabled)
                )
                slot.fcpilot_active = fc_active
                if need_cfg:
                    code = slot.motd_linker.effective_code if want_enabled else ""
                    to_reconfig.append((slot, want_enabled, code))
            cached_motds = list(self._last_motds.items())

        for slot in to_stop:
            self._stop_slot(slot)
        for slot, want_enabled, code in to_reconfig:
            slot.beacon.configure(url, slot.name, enabled=want_enabled)
            if want_enabled and code:
                slot.beacon.link_code(
                    code, from_motd=True, fleet_channel_id=slot.current_fleet_channel_id
                )

        # Only re-observe cached MOTDs for characters that are currently LIVE (J5a-3).
        for key, ev in cached_motds:
            if key in disabled:
                continue
            if live_keys is not None and key not in live_keys:
                continue
            with self._lock:
                exists = key in self._slots
            if not exists:
                self.observe_motd(ev)
        self.sync_links_requester()

        # Initial fleet-log scans for newly appearing live pilots happen on the
        # background chat thread (_chat_loop) to avoid stalling the UI (J5a-12).
        self._sync_own_marks()
        self._notify_status()

    def _sync_own_marks(self) -> None:
        active: list[str] = []
        with self._lock:
            for slot in self._slots.values():
                if slot.fcpilot_active or slot.takeover_until_mono > time.monotonic():
                    continue
                snap = slot.beacon.status_snapshot()
                if (
                    bool(snap.get("hub_url"))
                    and bool(snap.get("room_code"))
                    and str(snap.get("state") or "")
                    not in ("disabled", "closed", "invalid_code", "insecure_url", "no_url", "no_pilot", "waiting", "conflict")
                ):
                    active.append(slot.name)
        self._member_marks.sync_active(active)

    def stop(self, timeout: float = 1.0) -> None:
        """Stop chat monitor and all member beacons quickly and cleanly."""
        self._running = False
        with self._lock:
            self._scanned_live_keys.clear()
            self._pending_live_scan.clear()
        self._stop_chat_monitor()
        self._stop_all_slots(timeout=timeout)
        self._member_marks.close_all()
        self._notify_status()

    def _start_chat_monitor(self, logs_path: str) -> None:
        state_path = (
            os.path.join(self._app_dir, MEMBER_CHAT_STATE_NAME) if self._app_dir else None
        )
        cm = self._chat_monitor_factory(
            logs_path=logs_path,
            poll_interval=1.0,
            channel_filter="Fleet",
            listener_filter=None,  # Watch ALL characters on this PC.
            state_path=state_path,
        )
        cm.on_motd(self.observe_motd)
        self._chat_mon = cm
        self._chat_logs_path = logs_path
        stop_ev = threading.Event()
        self._chat_stop = stop_ev
        t = threading.Thread(
            target=self._chat_loop,
            args=(cm, logs_path, stop_ev),
            daemon=True,
            name="member-chat-mon",
        )
        self._chat_thread = t
        t.start()

    def _chat_loop(
        self,
        cm: chat_monitor.ChatMonitor,
        logs_path: str,
        stop_ev: threading.Event,
    ) -> None:
        # Start-up backfill: find Fleet MOTD codes written before FCTool started.
        try:
            self._backfill_motds(logs_path)
        except Exception:
            log.debug("[member] startup MOTD backfill failed", exc_info=True)
        while not stop_ev.is_set():
            try:
                cm.poll()
                with self._lock:
                    pending_scan = set(self._pending_live_scan)
                    self._pending_live_scan.clear()
                if pending_scan:
                    self._check_live_fleet_logs(logs_path, pending_scan)
                self._poll_pinned_fleet_sessions(cm)
            except Exception:
                log.warning("[member] chat poll failed", exc_info=True)
            stop_ev.wait(1.0)

    def _poll_pinned_fleet_sessions(self, cm: chat_monitor.ChatMonitor) -> None:
        """Detect newly created Fleet logs (MOTD written at file birth, J5a-2)
        and new Fleet logs without a MOTD code (auto-unlink old room, J5a-6)."""
        pin_fn = getattr(cm, "pinned_session_file", None)
        if not callable(pin_fn):
            return
        with self._lock:
            live_snapshot = list(self._live_keys) if self._live_keys is not None else list(self._slots.keys())
            names_map = dict(self._seen_chars)
        now_m = time.monotonic()
        for key in live_snapshot:
            name = names_map.get(key)
            if not name:
                continue
            try:
                pinned = pin_fn("Fleet", name)
            except Exception:
                continue
            if not pinned:
                continue
            fp, ch_id = pinned
            fp = str(fp or "")
            ch_id = str(ch_id or "").strip()
            if not fp or not ch_id.lower().startswith("fleet_"):
                continue
            try:
                cur_size = os.path.getsize(fp)
            except OSError:
                cur_size = -1
            with self._lock:
                prev_fp, prev_size, last_probe = self._prev_fleet_file.get(key, ("", -1, 0.0))
            if fp != prev_fp:
                with self._lock:
                    self._prev_fleet_file[key] = (fp, cur_size, now_m)
                if not prev_fp and is_old_fleet_log(fp):
                    continue
                try:
                    latest = chat_monitor.read_latest_motd(fp)
                except Exception:
                    latest = None
                if latest is not None:
                    self.observe_motd(latest)
                elif prev_fp:
                    # Genuinely new Fleet session without a MOTD code -> unlink old room (J5a-6).
                    self._unlink_for_new_fleet(key, ch_id, fp)
            elif prev_size >= 0 and cur_size > prev_size and (now_m - last_probe) >= 15.0:
                with self._lock:
                    slot = self._slots.get(key)
                    has_code = bool(slot and slot.motd_linker.effective_code)
                if not has_code:
                    with self._lock:
                        self._prev_fleet_file[key] = (fp, cur_size, now_m)
                    try:
                        latest = chat_monitor.read_latest_motd(fp)
                    except Exception:
                        latest = None
                    if latest is not None:
                        self.observe_motd(latest)

    def _unlink_for_new_fleet(self, key: str, ch_id: str, fp: str) -> None:
        with self._lock:
            slot = self._slots.get(key)
            self._last_motds.pop(key, None)
        if slot is None:
            return
        log.info("[member] new Fleet session without code (%s); auto-unlinking", slot.name)
        slot.motd_linker.clear_auto()
        slot.motd_state = "no_code"
        slot.current_fleet_channel_id = ch_id
        slot.linked_fleet_file = fp
        with self._lock:
            slot.role_state = {}
            slot.prev_role_states = {}
            slot.role_pending_clicks = {}
        slot.collector.clear()
        slot.beacon.unlink()
        self._sync_own_marks()
        self._notify_role_state()
        self._notify_status()

    def _check_live_fleet_logs(self, logs_path: str, live_keys: set[str]) -> None:
        with self._lock:
            need = [k for k in live_keys if k not in self._slots and k not in self._disabled_keys()]
        if not need:
            return
        local_index: dict[str, Any] = {}
        matched = scan_newest_fleet_logs(
            logs_path, channel="Fleet", wanted=need, local_stamps_out=local_index
        )
        for ln_cf, (fp, ch_id) in matched.items():
            with self._lock:
                prev_fp = self._prev_fleet_file.get(ln_cf, ("", -1, 0.0))[0]
                disp_name = self._seen_chars.get(ln_cf, ln_cf)
            if fp == prev_fp:
                continue
            try:
                cur_size = os.path.getsize(fp)
            except OSError:
                cur_size = -1
            with self._lock:
                self._prev_fleet_file[ln_cf] = (fp, cur_size, time.monotonic())
            if is_old_fleet_log(fp) or has_later_local_login(fp, disp_name, local_index):
                continue
            try:
                ev = chat_monitor.read_latest_motd(fp)
                if ev is not None:
                    ev_name = str(getattr(ev, "listener", "") or disp_name)
                    if has_later_local_login(fp, ev_name, local_index):
                        continue
                    self.observe_motd(ev)
            except Exception:
                continue

    def _backfill_motds(self, logs_path: str) -> None:
        with self._lock:
            wanted = list(self._live_keys) if self._live_keys is not None else None
            if wanted:
                for k in wanted:
                    self._scanned_live_keys.add(k)
                    self._pending_live_scan.discard(k)
        if wanted is not None and not wanted:
            return
        local_index: dict[str, Any] = {}
        matched = scan_newest_fleet_logs(
            logs_path, channel="Fleet", wanted=wanted, local_stamps_out=local_index
        )
        for ln_cf, (fp, _cid) in matched.items():
            if self._chat_stop.is_set():
                return
            with self._lock:
                disp_name = self._seen_chars.get(ln_cf, ln_cf)
            try:
                cur_size = os.path.getsize(fp)
            except OSError:
                cur_size = -1
            with self._lock:
                self._prev_fleet_file[ln_cf] = (fp, cur_size, time.monotonic())
            if is_old_fleet_log(fp) or has_later_local_login(fp, disp_name, local_index):
                continue
            try:
                ev = chat_monitor.read_latest_motd(fp)
                if ev is not None:
                    ev_name = str(getattr(ev, "listener", "") or disp_name)
                    if has_later_local_login(fp, ev_name, local_index):
                        continue
                    self.observe_motd(ev)
            except Exception:
                continue

    def _stop_chat_monitor(self) -> None:
        self._chat_stop.set()
        cm = self._chat_mon
        self._chat_mon = None
        self._chat_logs_path = ""
        if cm is not None:
            try:
                cm.stop()
            except Exception:
                pass
        t = self._chat_thread
        self._chat_thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=0.5)

    def _stop_slot(self, slot: MemberSlot, timeout: float = 0.5) -> None:
        try:
            slot.beacon.stop(timeout=timeout)
        except Exception:
            pass

    def _stop_all_slots(self, timeout: float = 1.0) -> None:
        with self._lock:
            slots = list(self._slots.values())
            self._slots.clear()
        if not slots:
            return
        per_slot = max(0.1, min(0.5, float(timeout)))
        threads = [
            threading.Thread(
                target=self._stop_slot, args=(s, per_slot), daemon=True, name="member-stop"
            )
            for s in slots
        ]
        for t in threads:
            t.start()
        deadline = time.monotonic() + float(timeout)
        for t in threads:
            rem = max(0.0, deadline - time.monotonic())
            t.join(timeout=rem)

    # ── MOTD & slot management ──────────────────────────────────────────────

    def _ensure_slot(self, pilot_name: str, hub_url: str, prefix: str) -> MemberSlot:
        key = pilot_name.casefold()
        with self._lock:
            existing = self._slots.get(key)
            if existing is not None:
                return existing
            idx = len(self._slots)
            col = telemetry_collector.TelemetryCollector()
            col.set_pilot_filter(pilot_name)
            linker = motd_autolink.MotdAutoLinker(
                prefix=prefix,
                auto_enabled=True,
                tracked_character=pilot_name,
            )
            # Spread sending over the interval so many clients never spike together.
            spread = (idx * 2.5) % self._heartbeat_interval_s
            beacon = self._beacon_factory(
                col,
                client_ver=self._client_ver,
                token_store_path=self._token_store_path,
                token_store_lock=self._token_store_lock,
                eve_jwt_provider=None,  # SECURITY: NEVER send FCTool's EVE login to hub!
                heartbeat_interval_s=self._heartbeat_interval_s,
                jitter_range=(spread, min(spread + 2.0, self._heartbeat_interval_s)),
                conflict_backoff_s=_SLOW_CONFLICT_RETRY_S,
                on_status=lambda st, _k=key: self._on_beacon_status(_k, st),
                on_room_closed=lambda code, _k=key: self._on_room_closed(_k, code),
                on_invalid_code=lambda code, _k=key: self._on_invalid_code(_k, code),
                on_fc_message=lambda msg, _k=key, _n=pilot_name: self._on_fc_message(_k, _n, msg),
                on_role_state=lambda rs, _k=key: self._on_role_state(_k, rs),
                on_role_ops_accepted=lambda ops, _k=key: self._on_role_ops_accepted(_k, ops),
                on_doctrine_version=lambda ver, _k=key: self._on_doctrine_version(_k, ver),
                on_links=lambda p, _k=key: self._on_links(_k, p),
            )
            fc_active = bool(self._fcpilot_active_fn(pilot_name))
            slot = MemberSlot(
                name=pilot_name,
                key=key,
                collector=col,
                motd_linker=linker,
                beacon=beacon,
                fcpilot_active=fc_active,
            )
            self._slots[key] = slot
        # Configure & start outside self._lock to avoid lock-order inversions with BeaconClient callbacks.
        beacon.configure(hub_url, pilot_name, enabled=not fc_active)
        beacon.start()
        return slot

    def observe_motd(self, motd: Any) -> None:
        """Observe a ``chat_monitor.MotdEvent`` for any character on this PC."""
        if not self._running:
            return
        if not is_real_fleet_motd(motd):
            return
        listener = str(getattr(motd, "listener", "") or "").strip()
        if not listener:
            return
        key = listener.casefold()
        with self._lock:
            # J5a-3: when client discovery is active, NEVER create slots for logged-off pilots.
            if self._live_keys is not None and key not in self._live_keys:
                return
            self._seen_chars.setdefault(key, listener)
            self._last_motds[key] = motd

        if not self._is_enabled():
            return
        if key in self._disabled_keys():
            return
        url = self._active_url()
        if not url:
            return
        prefix = self._active_prefix()
        text = str(getattr(motd, "text", "") or "")
        extracted = hub_protocol.extract_member_code(text, prefix=prefix)
        ch_id = str(getattr(motd, "channel_id", "") or "").strip()

        if extracted and (self._closed.is_closed(extracted) or self._refused.is_refused(extracted)):
            return

        slot = self._ensure_slot(listener, url, prefix)
        slot.motd_linker.set_prefix(prefix)
        if extracted:
            slot.motd_state = "has_code"
        else:
            slot.motd_state = "no_code"
        action, code = slot.motd_linker.observe_motd(motd)
        prev_ch = slot.current_fleet_channel_id
        fleet_changed = bool(ch_id and prev_ch and ch_id != prev_ch)
        if fleet_changed:
            slot.collector.clear()
        if ch_id:
            slot.current_fleet_channel_id = ch_id
        role_changed = fleet_changed or action in ("linked", "changed", "unlinked")
        if role_changed:
            with self._lock:
                slot.role_state = {}
                slot.prev_role_states = {}
                slot.role_pending_clicks = {}

        fc_active = bool(self._fcpilot_active_fn(listener))
        now_m = time.monotonic()
        if fc_active:
            slot.takeover_until_mono = 0.0
        waiting_takeover = (not fc_active) and (slot.takeover_until_mono > now_m)
        slot.fcpilot_active = fc_active
        want_enabled = (not fc_active) and (not waiting_takeover)
        slot.beacon.configure(url, listener, enabled=want_enabled)
        if not want_enabled:
            self._sync_own_marks()
            if role_changed:
                self._notify_role_state()
            self._notify_status()
            return
        if code and action in ("linked", "changed"):
            slot.beacon.link_code(code, from_motd=True, fleet_channel_id=ch_id)
        elif action == "unlinked":
            slot.beacon.unlink()
        self.sync_links_requester()
        self._sync_own_marks()
        if role_changed:
            self._notify_role_state()
        self._notify_status()

    # ── Shared GamelogMonitor dispatch ──────────────────────────────────────

    def observe_gamelog_event(self, ev: Any, method_name: str, system_name: str = "") -> bool:
        """Feed one gamelog event to the character's collector iff eligible.

        Returns True if the event was accepted by a collector.
        Strict gates:
        - Member mode enabled and valid hub URL
        - Character not unticked (``member_disabled_chars``)
        - FCPilot not actively sending for this character
        - Slot linked with a code and hub has not reported ``in_fleet == False``
        """
        if not self._running or not self._is_enabled():
            return False
        ev_name = str(getattr(ev, "character_name", "") or "").strip()
        if not ev_name:
            return False
        key = ev_name.casefold()
        if key in self._disabled_keys():
            return False
        with self._lock:
            slot = self._slots.get(key)
        if slot is None:
            return False
        if slot.fcpilot_active:
            return False
        snap = slot.beacon.status_snapshot()
        if not snap.get("room_code") or snap.get("in_fleet") is False:
            return False
        if snap.get("state") in ("conflict", "closed", "invalid_code"):
            return False
        if method_name == "observe_cyno_active":
            slot.collector.observe_cyno_active(ev, system_name)
        elif method_name == "observe_decloak":
            slot.collector.observe_decloak(ev, system_name)
        else:
            fn = getattr(slot.collector, method_name, None)
            if callable(fn):
                fn(ev)
            else:
                return False
        return True

    # ── Beacon callbacks ────────────────────────────────────────────────────

    def _on_beacon_status(self, key: str, st: dict[str, Any]) -> None:
        reconnected = False
        with self._lock:
            slot = self._slots.get(key)
            if slot is None:
                return
            prev_state = slot.last_status_state
            code_state, detail = _classify_beacon_state(st)
            slot.last_status_state = code_state
            slot.last_status_detail = detail
            if code_state == "linked" and prev_state in ("unreachable", "connecting", "waiting", "idle"):
                reconnected = True
        if reconnected:
            self.resend_last_fit_check(key)
        self.sync_links_requester()
        self._notify_status()

    def _on_room_closed(self, key: str, closed_code: str) -> None:
        self._closed.record(closed_code)
        with self._lock:
            slot = self._slots.get(key)
            if slot is not None:
                slot.role_state = {}
                slot.prev_role_states = {}
                slot.role_pending_clicks = {}
        if slot is not None:
            slot.motd_linker.clear_auto()
            slot.motd_state = "none"
        self.sync_links_requester()
        self._notify_role_state()
        self._notify_status()

    def _on_invalid_code(self, key: str, bad_code: str) -> None:
        self._refused.record(bad_code)
        with self._lock:
            slot = self._slots.get(key)
            if slot is not None:
                slot.role_state = {}
                slot.prev_role_states = {}
                slot.role_pending_clicks = {}
        if slot is not None:
            slot.motd_linker.clear_auto()
            slot.motd_state = "none"
        self.sync_links_requester()
        self._notify_role_state()
        self._notify_status()

    def _on_fc_message(self, pilot_key: str, pilot_name: str, msg: dict[str, Any]) -> None:
        if not isinstance(msg, dict):
            return
        msg_id = msg.get("id")
        if not isinstance(msg_id, int) or isinstance(msg_id, bool) or msg_id < 1:
            return
        # Suppress toast for messages sent from THIS FCTool (BeaconClient still acks it!).
        if self._is_own_sent_message(msg_id):
            return
        # Deduplicate "everyone" messages across multiple linked characters on this PC.
        if bool(msg.get("everyone", False)):
            with self._lock:
                slot = self._slots.get(pilot_key)
                snap = slot.beacon.status_snapshot() if slot is not None else {}
                dedup_key = (
                    str(snap.get("hub_url") or "").strip().rstrip("/"),
                    str(snap.get("room_code") or "").strip().upper(),
                    msg_id,
                )
                if dedup_key in self._seen_everyone:
                    return
                self._seen_everyone[dedup_key] = time.monotonic()
                while len(self._seen_everyone) > _MAX_SEEN_EVERYONE_IDS:
                    self._seen_everyone.popitem(last=False)
        if callable(self._on_toast):
            try:
                self._on_toast(pilot_key, pilot_name, msg)
            except Exception:
                log.debug("[member] on_toast failed", exc_info=True)

    def current_links_payload(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._links_payload) if isinstance(self._links_payload, dict) else None

    def sync_links_requester(self) -> str:
        """Let at most one linked member slot ask for links; prefer the fleet on screen."""
        import links_ledger

        fc_fid: int | None = None
        fc_fn = getattr(self, "_get_fc_room_fleet_id", None)
        if callable(fc_fn):
            try:
                fc_fid = links_ledger.parse_fleet_channel_id(fc_fn())
            except Exception:
                fc_fid = None
        screen_fid: int | None = None
        scr_fn = getattr(self, "_get_screen_fleet_id", None)
        if callable(scr_fn):
            try:
                screen_fid = links_ledger.parse_fleet_channel_id(scr_fn())
            except Exception:
                screen_fid = None
        tracked_key = ""
        tr_fn = getattr(self, "_get_tracked_char", None)
        if callable(tr_fn):
            try:
                tracked_key = str(tr_fn() or "").strip().casefold()
            except Exception:
                tracked_key = ""
        disabled = self._disabled_keys()
        with self._lock:
            slot_items = sorted(self._slots.items())
        eligible: list[tuple[str, MemberSlot, int | None]] = []
        for k, slot in slot_items:
            if k in disabled or slot.fcpilot_active:
                continue
            st = slot.beacon.status_snapshot()
            is_linked = (
                str(st.get("state") or "") == "linked"
                and bool(st.get("room_code"))
                and st.get("in_fleet") is True
                and not st.get("last_error")
                and st.get("last_http_status") in (None, 200, 204)
            )
            if not is_linked:
                continue
            slot_fid = links_ledger.parse_fleet_channel_id(slot.current_fleet_channel_id)
            if fc_fid is not None and slot_fid == fc_fid:
                continue
            eligible.append((k, slot, slot_fid))
        chosen = ""
        if screen_fid is not None:
            in_screen = [k for k, _s, fid in eligible if fid == screen_fid]
            if tracked_key and tracked_key in in_screen:
                chosen = tracked_key
            elif in_screen:
                chosen = in_screen[0]
        else:
            elig_keys = [k for k, _s, _fid in eligible]
            if tracked_key and tracked_key in elig_keys:
                chosen = tracked_key
            elif elig_keys:
                chosen = elig_keys[0]
        for k, slot in slot_items:
            setter = getattr(slot.beacon, "set_want_links", None)
            if callable(setter):
                setter(k == chosen)
        with self._lock:
            changed = chosen != self._links_requester_key
            self._links_requester_key = chosen
            held_fid = (
                self._links_payload.get("fleet")
                if isinstance(self._links_payload, dict)
                else None
            )
        if chosen and changed:
            for k, slot in slot_items:
                kept = getattr(slot.beacon, "links_state", None) if k == chosen else None
                if (
                    isinstance(kept, dict)
                    and links_ledger.parse_fleet_channel_id(kept.get("fleet")) == screen_fid
                    and held_fid != screen_fid
                ):
                    self._on_links(chosen, kept)
        return chosen

    def reset_links_for_viewer(self) -> None:
        """Forget cached links tag on the active requester so the next reply reloads it."""
        with self._lock:
            self._links_payload = None
            req_k = self._links_requester_key
            if req_k and req_k in self._slots:
                targets = [self._slots[req_k]]
            else:
                targets = list(self._slots.values())
        for slot in targets:
            rst = getattr(slot.beacon, "reset_links_tag", None)
            if callable(rst):
                rst()

    def _on_links(self, _key: str, payload: dict[str, Any]) -> None:
        import links_ledger

        if not isinstance(payload, dict):
            return
        tag = str(payload.get("tag") or "").strip()
        canon = links_ledger.content_from_dict(payload)
        if not tag or canon is None:
            return
        fc_fn = getattr(self, "_get_fc_room_fleet_id", None)
        if callable(fc_fn):
            try:
                fc_fid = links_ledger.parse_fleet_channel_id(fc_fn())
            except Exception:
                fc_fid = None
            if fc_fid is not None and fc_fid == canon["fleet"]:
                return
        clean = {"tag": tag, **canon}
        with self._lock:
            self._links_payload = clean
        cb = getattr(self, "_on_links_cb", None)
        if callable(cb):
            try:
                cb(dict(clean))
            except Exception:
                log.debug("[member] on_links callback failed", exc_info=True)

    def _on_role_state(self, key: str, role_state: dict[str, Any]) -> None:
        if not isinstance(role_state, dict):
            return
        newly_placed: list[tuple[str, dict[str, Any]]] = []
        with self._lock:
            slot = self._slots.get(key)
            if slot is None:
                return
            slot.role_state = dict(role_state)
            raw_list = role_state.get("my_roles")
            if not isinstance(raw_list, list):
                raw_list = role_state.get("statuses") if isinstance(role_state.get("statuses"), list) else (
                    role_state.get("my_statuses") if isinstance(role_state.get("my_statuses"), list) else []
                )
            cur_states: dict[str, str] = {}
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                rk = str(item.get("role_key") or item.get("role") or "").strip().casefold()
                st = str(item.get("state") or item.get("status") or "").strip().lower()
                if not rk:
                    continue
                cur_states[rk] = st
                if st == "placed" and slot.prev_role_states.get(rk) != "placed":
                    if not slot.fcpilot_active and slot.takeover_until_mono <= time.monotonic():
                        newly_placed.append((slot.name, dict(item)))
            slot.prev_role_states = cur_states
            now_m = time.monotonic()
            for prk, pinfo in list(slot.role_pending_clicks.items()):
                act = str(pinfo.get("action") or "")
                age = now_m - float(pinfo.get("ts") or 0.0)
                st_now = cur_states.get(prk, "")
                if age >= 30.0:
                    slot.role_pending_clicks.pop(prk, None)
                elif act == "join" and st_now in ("waiting", "placed"):
                    slot.role_pending_clicks.pop(prk, None)
                elif act == "leave" and st_now not in ("waiting", "placed"):
                    slot.role_pending_clicks.pop(prk, None)
        cb_placed = self._on_role_placed
        if callable(cb_placed):
            for pilot_name, item in newly_placed:
                try:
                    cb_placed(pilot_name, item)
                except Exception:
                    log.debug("[member] on_role_placed failed", exc_info=True)
        self._notify_role_state()
        self._notify_status()

    def _on_role_ops_accepted(self, key: str, ops: Any) -> None:
        if isinstance(ops, dict):
            pairs = list(ops.items())
        elif isinstance(ops, (list, tuple)):
            pairs = list(ops)
        else:
            return
        with self._lock:
            slot = self._slots.get(key)
            if slot is None:
                return
            for item in pairs:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    continue
                rk_raw, oid_raw = item
                rk = str(rk_raw or "").strip().casefold()
                if not rk:
                    continue
                try:
                    oid = int(oid_raw)
                except (TypeError, ValueError):
                    continue
                slot.role_ops_accepted[rk] = oid
                pinfo = slot.role_pending_clicks.get(rk)
                if isinstance(pinfo, dict) and oid >= int(pinfo.get("op_id") or 0):
                    pinfo["hub_accepted"] = True
                    if pinfo.get("action") == "leave" and slot.prev_role_states.get(rk, "") not in ("waiting", "placed"):
                        slot.role_pending_clicks.pop(rk, None)
        self._notify_role_state()

    def _notify_role_state(self) -> None:
        cb = self._on_role_state_changed
        if callable(cb):
            try:
                cb()
            except Exception:
                pass

    def _notify_fit_check(self) -> None:
        cb = self._on_fit_check_changed
        if callable(cb):
            try:
                cb()
            except Exception:
                pass

    def queue_role_signup(self, pilot_key: str, role_key: str, action: str) -> int:
        """Queue a ``join`` or ``leave`` role sign-up op for an eligible linked ship."""
        act = str(action or "").strip().lower()
        rk = str(role_key or "").strip().casefold()
        if act not in ("join", "leave") or not rk:
            return 0
        if not self._running or not self._is_enabled():
            return 0
        key = str(pilot_key or "").strip().casefold()
        if not key or key in self._disabled_keys():
            return 0
        with self._lock:
            slot = self._slots.get(key)
        if slot is None:
            return 0
        if slot.fcpilot_active or slot.takeover_until_mono > time.monotonic():
            return 0
        snap = slot.beacon.status_snapshot()
        if not snap.get("room_code") or snap.get("in_fleet") is False:
            return 0
        if snap.get("state") in ("conflict", "closed", "invalid_code", "disabled"):
            return 0
        enq = getattr(slot.beacon, "enqueue_role_signup", None)
        if not callable(enq):
            return 0
        op_id = int(enq(rk, act) or 0)
        if op_id > 0:
            with self._lock:
                slot.role_pending_clicks[rk] = {
                    "action": act,
                    "op_id": op_id,
                    "hub_accepted": False,
                    "ts": time.monotonic(),
                }
        trig = getattr(slot.beacon, "trigger_flush", None)
        if op_id > 0 and callable(trig):
            try:
                trig()
            except Exception:
                pass
        self._notify_role_state()
        return op_id

    def get_role_view(self) -> dict[str, Any]:
        """Return role sign-up state for eligible linked ships (excluding FCPilot-owned)."""
        import role_presets
        now_m = time.monotonic()
        disabled = self._disabled_keys()
        fallback_presets = [
            {"key": k, "label": lbl, "letter": lt, "title": ttl, "cap": cap}
            for k, (lbl, lt, ttl, cap) in zip(
                role_presets.BUILTIN_ROLE_KEYS, role_presets.BUILTIN_PRESETS
            )
        ]
        with self._lock:
            slots = sorted(self._slots.values(), key=lambda s: s.name.casefold())
        eligible: list[dict[str, Any]] = []
        blocked_by_fcpilot = False
        for slot in slots:
            if slot.key in disabled:
                continue
            if slot.fcpilot_active or slot.takeover_until_mono > now_m:
                blocked_by_fcpilot = True
                continue
            snap = slot.beacon.status_snapshot()
            rc = str(snap.get("room_code") or "").strip().upper()
            if not rc or snap.get("in_fleet") is False:
                continue
            if snap.get("state") in ("conflict", "closed", "invalid_code", "disabled"):
                continue
            rs = slot.role_state if isinstance(slot.role_state, dict) else {}
            raw_presets = rs.get("presets")
            presets = list(raw_presets) if isinstance(raw_presets, list) and raw_presets else list(fallback_presets)
            my_roles = rs.get("my_roles")
            if not isinstance(my_roles, list):
                my_roles = rs.get("statuses") if isinstance(rs.get("statuses"), list) else (
                    rs.get("my_statuses") if isinstance(rs.get("my_statuses"), list) else []
                )
            slot_summary = rs.get("slot_summary") if isinstance(rs.get("slot_summary"), list) else []
            pending_fn = getattr(slot.beacon, "pending_role_ops", None)
            pending_ops = dict(pending_fn()) if callable(pending_fn) else {}
            with self._lock:
                for prk, pinfo in list(slot.role_pending_clicks.items()):
                    if (now_m - float(pinfo.get("ts") or 0.0)) >= 30.0:
                        slot.role_pending_clicks.pop(prk, None)
                    else:
                        pending_ops[prk] = dict(pinfo)
            eligible.append({
                "key": slot.key,
                "name": slot.name,
                "room_code": rc,
                "presets": presets,
                "my_roles": list(my_roles),
                "slot_summary": list(slot_summary),
                "pending_ops": pending_ops,
            })
        return {"eligible_slots": eligible, "blocked_by_fcpilot": blocked_by_fcpilot}

    # ── Own fit check (Job 5b: ship + assets only, NO implants/ozone) ────────

    def resend_last_fit_check(self, pilot_key: str) -> bool:
        """Re-send the cached fit_check result after a hub restart or reconnect (J9-4)."""
        key = str(pilot_key or "").strip().casefold()
        if not key or not self._running or not self._is_enabled() or key in self._disabled_keys():
            return False
        with self._lock:
            slot = self._slots.get(key)
            if slot is None or slot.fcpilot_active or slot.takeover_until_mono > time.monotonic():
                return False
            res = dict(slot.fit_check_result) if isinstance(slot.fit_check_result, dict) else None
            doc_ver = int(slot.doctrine_version or 0)
        if res is None:
            return False
        if doc_ver > 0 and int(res.get("doctrine_version", -1) or -1) != doc_ver:
            return False
        snap = slot.beacon.status_snapshot()
        if not snap.get("room_code") or snap.get("in_fleet") is False:
            return False
        if snap.get("state") in ("conflict", "closed", "invalid_code", "disabled"):
            return False
        queued = slot.collector.set_fit_check(res)
        trig = getattr(slot.beacon, "trigger_flush", None)
        if queued and callable(trig):
            try:
                trig()
            except Exception:
                pass
        return bool(queued)

    def _on_doctrine_version(self, key: str, ver: int) -> None:
        with self._lock:
            slot = self._slots.get(key)
            if slot is None:
                return
            if int(ver or 0) <= 0:
                slot.doctrine_version = 0
                slot.doctrine_fits_payload = None
                slot.doctrine_gen += 1
                slot.fit_check_result = None
                slot.fit_check_text = ""
                slot.fit_check_status = ""
                self._fit_last_sig.pop(key, None)
                cleared = True
            else:
                slot.doctrine_version = int(ver)
                slot.doctrine_gen += 1
                cleared = False
        if cleared:
            self._notify_fit_check()
            self._notify_status()
            return
        self.resend_last_fit_check(key)
        local_fn = self._get_local_doctrine_payload
        local_doc = local_fn() if callable(local_fn) else None
        if isinstance(local_doc, dict) and local_doc.get("hulls"):
            self.schedule_fit_check_poll(force=True)
            return
        fetch_fn = getattr(slot.beacon, "fetch_doctrine_fits", None)
        if not callable(fetch_fn):
            return

        def _fetch() -> None:
            try:
                data = fetch_fn()
            except Exception:
                data = None
            if not isinstance(data, dict):
                return
            with self._lock:
                cur = self._slots.get(key)
                if cur is None:
                    return
                # Keep downloaded doctrine strictly in memory on the slot (never in FC library).
                cur.doctrine_fits_payload = dict(data)
                cur.doctrine_gen += 1
            self.schedule_fit_check_poll(force=True)

        threading.Thread(target=_fetch, daemon=True, name="member-doc-fits").start()

    @staticmethod
    def _parse_http_date(raw: Any) -> float | None:
        if not raw or not isinstance(raw, str):
            return None
        try:
            import email.utils
            dt = email.utils.parsedate_to_datetime(raw.strip())
            return float(dt.timestamp()) if dt is not None else None
        except Exception:
            return None

    def _resolve_doctrine_for_slot(self, slot: MemberSlot) -> dict[str, Any] | None:
        """Prefer FC's own local doctrine in memory; otherwise hub-downloaded payload."""
        local_fn = self._get_local_doctrine_payload
        if callable(local_fn):
            try:
                local_doc = local_fn()
            except Exception:
                local_doc = None
            if isinstance(local_doc, dict) and local_doc.get("hulls"):
                # Copy shallowly so we never mutate the FC's object.
                out = dict(local_doc)
                if slot.doctrine_version > 0 and not int(out.get("version") or 0):
                    out["version"] = int(slot.doctrine_version)
                return out
        if isinstance(slot.doctrine_fits_payload, dict):
            return dict(slot.doctrine_fits_payload)
        return None

    def run_fit_check_once(
        self,
        now: float | None = None,
        wall_now: float | None = None,
    ) -> int:
        """Check own fitted ship against active doctrine for eligible linked slots.

        Reuses ``fit_compliance`` with the same ``Expires``/``Last-Modified`` asset
        cache as ``pilot_char_checks`` so no more ESI calls are made than FCPilot.
        Never calls implant or ozone endpoints and never sends EVE JWTs to the hub.
        """
        if not self._running or not self._is_enabled():
            return 0
        accts_fn = self._get_esi_accounts
        if not callable(accts_fn):
            return 0
        try:
            accounts = list(accts_fn() or ())
        except Exception:
            return 0
        auth_by_key: dict[str, Any] = {}
        for acct in accounts:
            if not getattr(acct, "is_authenticated", True):
                continue
            nm = str(getattr(acct, "character_name", "") or "").strip()
            if nm:
                auth_by_key[nm.casefold()] = acct

        now_m = time.monotonic() if now is None else float(now)
        w_now = time.time() if wall_now is None else float(wall_now)
        disabled = self._disabled_keys()
        with self._lock:
            slots = list(self._slots.values())

        import fit_compliance
        cat = None
        if callable(self._get_type_catalog):
            try:
                cat = self._get_type_catalog()
            except Exception:
                cat = None

        updated = 0
        for slot in slots:
            if slot.key in disabled or slot.fcpilot_active or slot.takeover_until_mono > now_m:
                if slot.fit_check_text or slot.fit_check_status:
                    with self._lock:
                        slot.fit_check_text = ""
                        slot.fit_check_status = ""
                        slot.fit_check_result = None
                    updated += 1
                continue
            snap = slot.beacon.status_snapshot()
            if not snap.get("room_code") or snap.get("in_fleet") is False:
                continue
            if snap.get("state") in ("conflict", "closed", "invalid_code", "disabled"):
                continue
            auth = auth_by_key.get(slot.key)
            if auth is None:
                continue
            doc_payload = self._resolve_doctrine_for_slot(slot)
            if not isinstance(doc_payload, dict):
                continue
            err_until = self._fit_err_until.get(slot.key, 0.0)
            if now_m < err_until:
                continue

            # Ship poll cached 30s (matches pilot_char_checks._TILE_SHIP_EVERY_S).
            cached_ship = self._fit_ship_cache.get(slot.key)
            if cached_ship is not None and (now_m - cached_ship[0]) < 30.0:
                ship = cached_ship[1]
            else:
                try:
                    ship = auth.get_ship_type()
                except Exception:
                    self._fit_err_until[slot.key] = now_m + 300.0
                    continue
                if not isinstance(ship, dict):
                    continue
                self._fit_ship_cache[slot.key] = (now_m, ship)

            try:
                hull_tid = int(ship.get("ship_type_id") or 0)
                ship_item_id = int(ship.get("ship_item_id") or 0)
            except (TypeError, ValueError):
                continue
            if hull_tid <= 0 or ship_item_id <= 0:
                continue

            doc_ver = int(doc_payload.get("version", 0) or 0)
            cur_sig = (slot.doctrine_gen, doc_ver, ship_item_id)
            cached_assets = self._fit_assets_cache.get(slot.key)
            cache_valid = cached_assets is not None and w_now < float(cached_assets[2])
            if self._fit_last_sig.get(slot.key) == cur_sig and cache_valid and slot.fit_check_result is not None:
                continue

            if cache_valid and cached_assets is not None:
                assets, last_mod_ts, _expires_ts, fetched_wall_ts = cached_assets
            else:
                try:
                    assets, complete = auth.get_assets(with_status=True)
                except Exception:
                    self._fit_err_until[slot.key] = now_m + 300.0
                    continue
                if not complete or not isinstance(assets, list):
                    self._fit_err_until[slot.key] = now_m + 300.0
                    continue
                hdrs = getattr(auth, "last_assets_headers", None) or {}
                last_mod_ts = self._parse_http_date(hdrs.get("last_modified"))
                expires_ts = self._parse_http_date(hdrs.get("expires"))
                if expires_ts is None or expires_ts <= w_now:
                    expires_ts = w_now + 3600.0
                fetched_wall_ts = w_now
                self._fit_assets_cache[slot.key] = (assets, last_mod_ts, expires_ts, fetched_wall_ts)

            ref_ts = last_mod_ts if last_mod_ts is not None else fetched_wall_ts
            data_age_s = max(0.0, w_now - ref_ts)
            fitted = fit_compliance.extract_fitted_modules_from_assets(assets, ship_item_id, catalog=cat)
            hull_name = ""
            if cat is not None:
                try:
                    hull_name = str(cat.resolve_name(hull_tid, offline=True) or "")
                except Exception:
                    hull_name = ""
            res = fit_compliance.compare_ship_to_doctrine(
                hull_tid, hull_name, fitted, doc_payload, catalog=cat, data_age_s=data_age_s,
            )
            txt = fit_compliance.format_pilot_self_status(res)
            st_val = str(res.get("status") or "")
            with self._lock:
                slot.fit_check_result = dict(res)
                slot.fit_check_text = txt
                slot.fit_check_status = st_val
                self._fit_last_sig[slot.key] = cur_sig
            queued = slot.collector.set_fit_check(res)
            trig = getattr(slot.beacon, "trigger_flush", None)
            if queued and callable(trig):
                try:
                    trig()
                except Exception:
                    pass
            updated += 1

        if updated:
            self._notify_fit_check()
            self._notify_status()
        return updated

    def schedule_fit_check_poll(self, *, force: bool = False) -> None:
        if not self._running or not self._is_enabled() or not callable(self._get_esi_accounts):
            return
        now_m = time.monotonic()
        with self._lock:
            if self._fit_poll_inflight:
                return
            if not force and (now_m - self._fit_last_poll_mono) < 15.0:
                return
            self._fit_poll_inflight = True
            self._fit_last_poll_mono = now_m

        def _work() -> None:
            try:
                self.run_fit_check_once()
            except Exception:
                log.debug("[member] fit check poll failed", exc_info=True)
            finally:
                with self._lock:
                    self._fit_poll_inflight = False

        threading.Thread(target=_work, daemon=True, name="member-fit-check").start()

    # ── Summary & tooltip for "My ships:" line & HUB badge ──────────────────

    def _notify_status(self) -> None:
        cb = self._on_status_changed
        if callable(cb):
            try:
                cb()
            except Exception:
                pass

    def get_slot_hub_room(self, pilot_key: str) -> tuple[str, str]:
        """Return ``(hub_url, room_code)`` for *pilot_key*, or ``("", "")``."""
        key = str(pilot_key or "").strip().casefold()
        with self._lock:
            slot = self._slots.get(key)
        if slot is None:
            return ("", "")
        try:
            snap = slot.beacon.status_snapshot()
            return (str(snap.get("hub_url") or ""), str(snap.get("room_code") or ""))
        except Exception:
            return ("", "")

    def status_summary(self) -> dict[str, Any]:
        """Return summary dict for the Hub tab ``My ships:`` line and badge."""
        url = self._active_url()
        enabled = bool(self._is_enabled())
        disabled = self._disabled_keys()
        with self._lock:
            seen_items = sorted(self._seen_chars.items(), key=lambda kv: kv[1].casefold())
            slots = dict(self._slots)

        rows: list[tuple[str, str, str]] = []  # (name, state_code, label)
        linked_count = 0
        eligible_count = 0
        for key, display in seen_items:
            if not url:
                rows.append((display, "no_url", "no hub address"))
                continue
            if not enabled:
                rows.append((display, "off", "off"))
                continue
            if key in disabled:
                rows.append((display, "disabled", "unticked"))
                continue
            eligible_count += 1
            slot = slots.get(key)
            if slot is None:
                rows.append((display, "waiting", "waiting for a code in the MOTD"))
                continue
            if slot.fcpilot_active:
                rows.append((display, "fcpilot", "sent by FCPilot"))
                continue
            if slot.takeover_until_mono > time.monotonic():
                rows.append((display, "taking_over", "taking over from FCPilot"))
                continue
            snap = slot.beacon.status_snapshot()
            st_code, label = _classify_beacon_state(snap)
            if st_code == "linked":
                linked_count += 1
            rows.append((display, st_code, label))

        if not url:
            line = ""
            badge = ""
        elif not enabled:
            line = "off"
            badge = "HUB: off"
        elif linked_count > 0:
            line = f"{linked_count} of {eligible_count} linked, sending"
            badge = "HUB: linked" if linked_count == eligible_count else f"HUB: {linked_count}/{eligible_count}"
        elif any(sc == "fcpilot" for _, sc, _ in rows):
            line = "sent by FCPilot"
            badge = "HUB: FCPilot"
        elif any(sc == "taking_over" for _, sc, _ in rows):
            line = "taking over from FCPilot"
            badge = "HUB: taking over"
        elif any(sc == "needs_update" for _, sc, _ in rows):
            line = "this hub needs an update"
            badge = "HUB: update hub"
        elif any(sc == "conflict" for _, sc, _ in rows):
            line = "sent by another program"
            badge = "HUB: other"
        elif any(sc == "too_many" for _, sc, _ in rows):
            line = "too many characters from this network"
            badge = "HUB: limit"
        elif any(sc == "unreachable" for _, sc, _ in rows):
            line = "hub not reachable"
            badge = "HUB: offline"
        elif any(sc == "not_in_fleet" for _, sc, _ in rows):
            line = "not in this fleet"
            badge = "HUB: not in fleet"
        elif eligible_count == 0:
            line = "waiting for EVE clients"
            badge = "HUB: waiting"
        else:
            line = "waiting for a code in the MOTD"
            badge = "HUB: waiting"

        fit_lines: list[str] = []
        fit_short_single = ""
        fit_match = 0
        fit_differ = 0
        fit_off = 0
        fit_status = ""
        now_m = time.monotonic()
        for key, display in seen_items:
            slot = slots.get(key)
            if slot is None or slot.fcpilot_active or slot.takeover_until_mono > now_m:
                continue
            if slot.fit_check_text:
                fit_lines.append(f"{display}: {slot.fit_check_text}")
                st_f = str(slot.fit_check_status or "")
                if st_f == "no_match":
                    fit_differ += 1
                    fit_status = "no_match"
                elif st_f == "off_doctrine":
                    fit_off += 1
                    if fit_status != "no_match":
                        fit_status = "off_doctrine"
                elif st_f == "match":
                    fit_match += 1
                    if not fit_status:
                        fit_status = "match"
                elif not fit_status and st_f:
                    fit_status = st_f
                if not fit_short_single:
                    # Keep the bar text short (J9-2); full module list goes in tooltip.
                    short_part = slot.fit_check_text
                    if ":" in short_part:
                        parts = [p.strip() for p in short_part.split(":")]
                        if len(parts) >= 3:
                            short_part = parts[1]
                        elif len(parts) == 2 and parts[0].lower().startswith("your "):
                            short_part = parts[1]
                    fit_short_single = f"{display}: {short_part}"
        if len(fit_lines) == 1:
            fit_line = fit_short_single
        elif fit_lines:
            # J10-1: "OK" ONLY when every checked ship is a doctrine match.
            n_tot = len(fit_lines)
            if fit_match == n_tot:
                fit_line = f"{fit_match} fits OK"
            elif fit_differ and fit_off:
                fit_line = f"{fit_differ} differ, {fit_off} not in doctrine"
            elif fit_differ:
                fit_line = f"{fit_differ} of {n_tot} fits differ"
            elif fit_off == n_tot:
                fit_line = f"{fit_off} not in doctrine"
            elif fit_off:
                fit_line = f"{fit_off} of {n_tot} not in doctrine"
            else:
                fit_line = f"{n_tot} fits checked"
        else:
            fit_line = ""
        fit_tooltip = "\n".join(fit_lines)
        tooltip = "\n".join(f"{name}: {label}" for name, _sc, label in rows) if rows else (
            "No characters seen yet." if url else ""
        )
        if fit_lines:
            tooltip = (tooltip + "\n" if tooltip else "") + fit_tooltip
        return {
            "has_url": bool(url),
            "enabled": enabled,
            "linked": linked_count,
            "total": eligible_count,
            "line": line,
            "badge": badge,
            "tooltip": tooltip,
            "rows": rows,
            "fit_line": fit_line,
            "fit_status": fit_status,
            "fit_tooltip": fit_tooltip,
        }
