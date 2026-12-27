"""Pure role sign-up waiting list logic (Tk-free, no network).

Shared semantics for Part 6 (Role sign-up):
- Tracks waiting pilots keyed by ``(role_key, pilot_cf)`` (one pilot, one role,
  one entry).
- Merges EVE fleet chat letters and FCPilot app sign-ups, keeping the earliest
  authoritative timestamp (Hub ``received_ts`` or chat log timestamp; NEVER the
  pilot's clock) and displaying ``"chat"``, ``"app"``, or ``"chat + app"``.
- Supports 2-minute left-fleet grace (relog keeps queue place) and 30-minute
  expiry for chat-only waiting entries.
- Tracks FC-removed ``op_id``s so later Hub syncs do not resurrect a removed
  pilot, while a newer sign-up (``op_id > removed_op_id``) re-adds them.
- Persists cleanly via ``app_io.atomic_write_json``.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any

import app_io
import hub_protocol as hp

CHAT_WAIT_TTL_S = 1800.0
LEFT_FLEET_GRACE_S = 120.0
ROLE_STATE_FILE = "role_signup_state.json"

# Offline EVE SDE group IDs considered appropriate for each built-in role.
# Used ONLY for an advisory amber mark; sign-up is never blocked.
_EXPECTED_GROUPS_BY_ROLE: dict[str, frozenset[int]] = {
    "dictor": frozenset({541}),  # Interdictor
    "fax": frozenset({1538}),  # Force Auxiliary
    "dread": frozenset({485, 4594}),  # Dreadnought, Lancer Dreadnought
    "defender": frozenset({420, 541, 1305, 1534}),  # Destroyers / Dictors / T3D / CD
    "bridge_titan": frozenset({30}),  # Titan
    "conduit_carrier": frozenset({547, 659}),  # Carrier, Supercarrier
    "conduit_command_carrier": frozenset({5120}),  # Command Carrier
    "cyno": frozenset({
        25, 28, 324, 380, 420, 541, 830, 831, 833, 834,
        893, 894, 898, 963, 1202, 1305, 1527, 1534,
    }),
}

_CATALOG_LOCK = threading.Lock()
_CATALOG_CACHE: Any = None
_CATALOG_FAILED = False


def _get_offline_catalog() -> Any:
    global _CATALOG_CACHE, _CATALOG_FAILED
    with _CATALOG_LOCK:
        if _CATALOG_CACHE is not None:
            return _CATALOG_CACHE
        if _CATALOG_FAILED:
            return None
        try:
            import type_catalog

            _CATALOG_CACHE = type_catalog.TypeCatalog(esi=None)
            return _CATALOG_CACHE
        except Exception:
            _CATALOG_FAILED = True
            return None


def _finite_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool):
        return default
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _pos_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return n if n > 0 else default


def _format_source(has_chat: bool, has_app: bool) -> str:
    if has_chat and has_app:
        return "chat + app"
    if has_app:
        return "app"
    return "chat"


def match_chat_role_letter(text: str, letter: str, *, has_open_slot: bool) -> bool:
    """Match a fleet chat line against a role key letter.

    - With an open slot: exact match or ``"<letter> ..."`` (existing behavior).
    - Without an open slot: EXACT match only, keeping normal chat out.
    """
    t = str(text or "").strip().lower()
    lt = str(letter or "").strip().lower()
    if not t or not lt:
        return False
    if has_open_slot:
        return t == lt or t.startswith(lt + " ")
    return t == lt


def _norm_role_key(raw: Any) -> str:
    return hp.sanitize_text(raw, hp.MAX_ROLE_KEY_LEN).casefold()


def is_wrong_ship_for_role(role_key: str, ship_name: str, *, catalog: Any = None) -> bool:
    """Return True only when *ship_name* is known offline AND outside the role's hull group.

    Unknown ships, blank ships, and custom roles always return False (advisory
    amber marker only; never blocks sign-up).
    """
    expected = _EXPECTED_GROUPS_BY_ROLE.get(_norm_role_key(role_key))
    if not expected:
        return False
    clean_ship = str(ship_name or "").strip()
    if not clean_ship:
        return False
    cat = catalog if catalog is not None else _get_offline_catalog()
    if cat is None:
        return False
    try:
        tid = cat.resolve_id(clean_ship)
        if not tid:
            return False
        gid = cat.group_of(tid)
        if gid is None:
            return False
        return int(gid) not in expected
    except Exception:
        return False


def format_pilot_role_status(status: dict[str, Any], role_title: str = "") -> str:
    """Format one ``PilotRoleStatus`` dict for display in FCPilot."""
    title = str(role_title or status.get("role_key") or "").strip()
    state = str(status.get("state") or "")
    if state == "waiting":
        pos = _pos_int(status.get("pos"), 0)
        total = _pos_int(status.get("total"), 0)
        if pos > 0 and total > 0:
            ord_txt = _ordinal(pos)
            return f"{title}: waiting, {ord_txt} of {total}"
        if pos > 0:
            return f"{title}: waiting (#{pos})"
        return f"{title}: waiting"
    if state == "placed":
        slot = str(status.get("slot") or title).strip()
        num = _pos_int(status.get("number"), 0)
        if num > 0:
            return f"{title}: you are up, {slot}, #{num}"
        return f"{title}: you are up, {slot}"
    if state == "removed":
        return f"{title}: removed"
    return f"{title}: {state}" if state else title


def _ordinal(n: int) -> str:
    if 10 <= (n % 100) <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def utc_timestamp(dt: Any) -> float:
    """Convert a ``datetime`` (treating naive datetimes as UTC) to POSIX seconds.

    ``chat_monitor`` parses EVE fleet logs as naive UTC datetimes; calling
    ``.timestamp()`` directly on a naive datetime interprets it as local time
    (e.g. +28800 s skew on PST), which breaks leave-vs-chat ordering (AE1).
    """
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc).timestamp()
        return dt.timestamp()
    if hasattr(dt, "timestamp"):
        return float(dt.timestamp())
    return time.time()


def _sanitize_saved_slots(raw_slots: Any) -> list[dict[str, Any]]:
    """Normalize persisted role tracker slots for safe save/load."""
    if not isinstance(raw_slots, list):
        return []
    out: list[dict[str, Any]] = []
    for raw in raw_slots[: hp.MAX_ROLE_SLOTS]:
        if not isinstance(raw, dict):
            continue
        title = hp.sanitize_text(raw.get("title"), 48)
        slot_id = hp.sanitize_text(raw.get("slot_id"), 64)
        letter = hp.sanitize_text(raw.get("letter"), 8)
        rk = _norm_role_key(raw.get("role_key"))
        cap_raw = raw.get("cap")
        cap = _pos_int(cap_raw, 0)
        cap_val = min(500, cap) if cap > 0 else None
        people_out: list[dict[str, Any]] = []
        for rp in (raw.get("people") or ())[: hp.MAX_ROLE_SLOT_PILOTS]:
            if isinstance(rp, dict):
                nm = hp.sanitize_text(rp.get("name") or rp.get("pilot"), hp.MAX_NAME_LEN)
                ts = _finite_float(rp.get("ts"), 0.0)
                note = hp.sanitize_text(rp.get("note"), 30)
                placed_by_chat = bool(rp.get("placed_by_chat", False))
            elif isinstance(rp, (list, tuple)) and len(rp) >= 1:
                nm = hp.sanitize_text(rp[0], hp.MAX_NAME_LEN)
                ts = _finite_float(rp[1], 0.0) if len(rp) >= 2 else 0.0
                note = hp.sanitize_text(rp[2], 30) if len(rp) >= 3 else ""
                placed_by_chat = bool(rp[3]) if len(rp) >= 4 else False
            else:
                continue
            if not nm:
                continue
            people_out.append({
                "name": nm,
                "ts": ts if ts > 0.0 else time.time(),
                "note": note,
                "placed_by_chat": placed_by_chat,
            })
        out.append({
            "slot_id": slot_id,
            "title": title,
            "letter": letter,
            "role_key": rk,
            "cap": cap_val,
            "people": people_out,
        })
    return out


def plan_role_list_transition(
    *,
    origin: str,
    origin_room_id: str,
    saved_room_id: str,
    fleet_room_id: str = "",
    has_live_slots: bool,
    has_saved_slots: bool,
    has_own_slots: bool,
    event: str,
    room_id: str = "",
    is_owner: bool = False,
    has_hub_state: bool = False,
) -> dict[str, Any]:
    """Pure 3-rule state machine for D1 role-list ownership across room transitions.

    ``origin`` is either ``"own"`` (the FC's own local/room list) or
    ``"fleet"`` (a list belonging to ``origin_room_id``).
    ``fleet_room_id`` remembers which room a persisted fleet list belonged to
    across restarts so re-entering that room adopts the hub's list instead of
    overwriting it.
    """
    orig = "fleet" if str(origin or "").strip().lower() == "fleet" else "own"
    orig_rid = str(origin_room_id or "").strip() if orig == "fleet" else ""
    fl_rid = str(fleet_room_id or "").strip() or orig_rid
    s_rid = str(saved_room_id or "").strip()
    rid = str(room_id or "").strip()
    stash_source = "live" if has_live_slots else ("saved" if has_saved_slots else "")

    out: dict[str, Any] = {
        "stash": "",
        "clear_live": False,
        "clear_saved_slots": False,
        "restore_saved_if_live_empty": False,
        "restore_own": False,
        "clear_own_slots": False,
        "adopt_hub": False,
        "await_adopt": False,
        "show_cofc_view": False,
        "publish": False,
        "new_origin": orig,
        "new_origin_room_id": orig_rid,
        "new_fleet_room_id": fl_rid,
    }

    if event == "startup_without_room":
        # Rule 1: No room open -> screen always shows own list.
        if orig == "fleet":
            out["clear_live"] = True
            out["clear_saved_slots"] = True
            out["restore_own"] = bool(has_own_slots)
            out["clear_own_slots"] = True
            out["new_origin"] = "own"
            out["new_origin_room_id"] = ""
            out["new_fleet_room_id"] = orig_rid or fl_rid or s_rid
        else:
            if has_own_slots:
                out["restore_own"] = True
                out["clear_own_slots"] = True
            elif has_saved_slots and not s_rid:
                out["restore_saved_if_live_empty"] = True
            out["new_origin"] = "own"
            out["new_origin_room_id"] = ""
            out["new_fleet_room_id"] = fl_rid
        return out

    if event == "leave_or_close_room":
        # Rule 1 + Rule 3: No room open -> discard fleet list, clear fleet_room_id, show own.
        if orig == "fleet":
            out["clear_live"] = True
            out["clear_saved_slots"] = True
            out["restore_own"] = bool(has_own_slots)
            out["clear_own_slots"] = True
        else:
            if has_own_slots and not has_live_slots:
                out["restore_own"] = True
                out["clear_own_slots"] = True
        out["new_origin"] = "own"
        out["new_origin_room_id"] = ""
        out["new_fleet_room_id"] = ""
        return out

    # Rule 3: Entering another room clears fleet_room_id.
    eff_fl_rid = "" if (fl_rid and rid and rid != fl_rid) else fl_rid

    if event == "enter_unmanaged_room":
        # Rule 2 (not managing roles): put own list aside (only when origin is own), co-FC view.
        # E2: If screen is empty and origin is own, stash saved_slots too.
        if orig == "own" and stash_source:
            out["stash"] = stash_source
        out["clear_live"] = True
        out["show_cofc_view"] = True
        out["new_origin"] = "fleet"
        out["new_origin_room_id"] = rid
        out["new_fleet_room_id"] = rid
        return out

    if event == "manage_room":
        # Rule 2 (managing roles): own list iff is_owner AND room is not fleet_room_id.
        is_own_list = bool(is_owner and rid != eff_fl_rid)
        if is_own_list:
            if orig == "fleet":
                out["clear_live"] = True
                out["clear_saved_slots"] = True
                out["restore_own"] = bool(has_own_slots)
                out["clear_own_slots"] = True
            else:
                out["restore_saved_if_live_empty"] = bool(s_rid and s_rid == rid)
            out["new_origin"] = "own"
            out["new_origin_room_id"] = ""
            out["new_fleet_room_id"] = ""
            out["publish"] = True
            return out
        # Not own list: put own aside (only when origin is own), adopt hub state before publish.
        # E2: If screen is empty and origin is own, stash saved_slots too.
        if orig == "own" and stash_source:
            out["stash"] = stash_source
        out["new_origin"] = "fleet"
        out["new_origin_room_id"] = rid
        out["new_fleet_room_id"] = rid
        if has_hub_state:
            out["adopt_hub"] = True
            out["publish"] = True
        else:
            out["await_adopt"] = True
            out["clear_live"] = (
                orig == "own"
                or (orig == "fleet" and bool(orig_rid) and orig_rid != rid)
            )
        return out

    raise ValueError(f"unknown role list transition event: {event!r}")


class RoleWaitingList:
    """In-memory waiting list for role sign-ups, serializable to JSON."""

    def __init__(self, *, catalog: Any = None) -> None:
        self._lock = threading.Lock()
        self._catalog = catalog
        # (role_key, pilot_cf) -> entry dict
        self._entries: dict[tuple[str, str], dict[str, Any]] = {}
        # (role_key, pilot_cf) -> max op_id consumed/removed (prevents resurrection on sync)
        self._removed_op_ids: dict[tuple[str, str], int] = {}
        # (role_key, pilot_cf) -> {"pilot": str, "role_key": str, "op_id": int}
        # Explicitly removed by FC -> emits state="removed" AND removed_ops.
        self._removed_pilots: dict[tuple[str, str], dict[str, Any]] = {}
        # Silently consumed (placed, left-fleet >120s, expired, cleared) -> emits
        # removed_ops ONLY so Hub deletes them without emitting state="removed".
        self._consumed_ops: dict[tuple[str, str], dict[str, Any]] = {}
        # (role_key, pilot_cf) -> max Hub leave op_id applied (AE1).
        self._applied_leave_ops: dict[tuple[str, str], int] = {}
        # (role_key, pilot_cf) -> received_ts of latest applied leave (AE1).
        self._applied_leave_ts: dict[tuple[str, str], float] = {}
        # Persisted room context and open slots across FCTool restarts (AE4).
        self._room_id: str = ""
        # F2: Room ID that the persisted waiting queue belongs to when room_id is cleared
        # for offline-prepared slots (cleared on reset_all and when entering a room).
        self._queue_room_id: str = ""
        self._saved_slots: list[dict[str, Any]] = []
        # Own slots stashed while viewing a co-FC role view (never cleared by reset_all).
        self._own_slots: list[dict[str, Any]] = []
        # D1: Authoritative origin of the live/saved role list ("own" | "fleet").
        self._origin: str = "own"
        self._origin_room_id: str = ""
        # D1: Remembers which room a persisted fleet list belonged to across restarts.
        self._fleet_room_id: str = ""
        # AW6/FCHUB-10: True when sign-ups arrived during this session (before first room open).
        self._has_session_signups: bool = False
        self._rev: int = 0

    @property
    def has_session_signups(self) -> bool:
        with self._lock:
            return self._has_session_signups

    @property
    def room_id(self) -> str:
        with self._lock:
            return self._room_id

    def set_room_id(self, room_id: str) -> None:
        clean = str(room_id or "").strip()
        with self._lock:
            self._room_id = clean

    @property
    def queue_room_id(self) -> str:
        with self._lock:
            return self._queue_room_id

    def set_queue_room_id(self, room_id: str) -> None:
        clean = str(room_id or "").strip()
        with self._lock:
            self._queue_room_id = clean

    @property
    def saved_slots(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    **s,
                    "people": [dict(p) for p in s.get("people") or ()],
                }
                for s in self._saved_slots
            ]

    def set_saved_slots(self, slots: list[dict[str, Any]] | None) -> None:
        clean = _sanitize_saved_slots(slots or [])
        with self._lock:
            self._saved_slots = clean

    @property
    def own_slots(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    **s,
                    "people": [dict(p) for p in s.get("people") or ()],
                }
                for s in self._own_slots
            ]

    def set_own_slots(self, slots: list[dict[str, Any]] | None) -> None:
        clean = _sanitize_saved_slots(slots or [])
        with self._lock:
            self._own_slots = clean

    @property
    def origin(self) -> str:
        with self._lock:
            return self._origin

    @property
    def origin_room_id(self) -> str:
        with self._lock:
            return self._origin_room_id

    def set_origin(self, origin: str, room_id: str = "") -> None:
        clean_orig = "fleet" if str(origin or "").strip().lower() == "fleet" else "own"
        clean_rid = str(room_id or "").strip() if clean_orig == "fleet" else ""
        with self._lock:
            self._origin = clean_orig
            self._origin_room_id = clean_rid

    @property
    def fleet_room_id(self) -> str:
        with self._lock:
            return self._fleet_room_id

    def set_fleet_room_id(self, room_id: str) -> None:
        clean = str(room_id or "").strip()
        with self._lock:
            self._fleet_room_id = clean

    def has_waiting(self, role_key: str, pilot: str, *, now_wall: float | None = None) -> bool:
        clean_role = _norm_role_key(role_key)
        pilot_cf = str(pilot or "").strip().casefold()
        if not clean_role or not pilot_cf:
            return False
        self.expire_stale(now_wall=now_wall)
        with self._lock:
            entry = self._entries.get((clean_role, pilot_cf))
            return entry is not None and entry.get("left_fleet_ts") is None

    def adopt_from_published(
        self,
        statuses_by_pilot: dict[str, Any] | None,
        hub_signups: list[dict[str, Any]] | None = None,
        *,
        hub_leaves: list[dict[str, Any]] | None = None,
        fleet_names: dict[str, str] | None = None,
        published_ts: float | None = None,
        now_wall: float | None = None,
    ) -> int:
        """Adopt the FC's last published waiting order on role hand-over."""
        now = time.time() if now_wall is None else _finite_float(now_wall, time.time())
        real_names: dict[str, str] = {}
        if isinstance(fleet_names, dict):
            for k, v in fleet_names.items():
                ck = str(k or "").strip().casefold()
                cv = hp.sanitize_text(v, hp.MAX_NAME_LEN)
                if ck and cv:
                    real_names[ck] = cv
        signup_meta: dict[tuple[str, str], dict[str, Any]] = {}
        earliest_hub = now
        for raw in hub_signups or ():
            if not isinstance(raw, dict):
                continue
            rk = _norm_role_key(raw.get("role_key"))
            pilot = hp.sanitize_text(raw.get("pilot"), hp.MAX_NAME_LEN)
            if not rk or not pilot:
                continue
            pcf = pilot.casefold()
            signup_meta[(rk, pcf)] = raw
            r_ts = _finite_float(raw.get("received_ts"), 0.0)
            if r_ts > 0.0 and r_ts < earliest_hub:
                earliest_hub = r_ts
            if pcf not in real_names:
                real_names[pcf] = pilot

        waiting_by_role: dict[str, list[tuple[int, str, int]]] = {}
        placed_keys: set[tuple[str, str]] = set()
        if isinstance(statuses_by_pilot, dict):
            for raw_pilot, items in statuses_by_pilot.items():
                pilot_name = hp.sanitize_text(raw_pilot, hp.MAX_NAME_LEN)
                if not pilot_name or not isinstance(items, list):
                    continue
                pcf = pilot_name.casefold()
                for st in items:
                    if not isinstance(st, dict):
                        continue
                    rk = _norm_role_key(st.get("role_key"))
                    state = str(st.get("state") or "").strip().lower()
                    if not rk:
                        continue
                    if state == "placed":
                        placed_keys.add((rk, pcf))
                    elif state == "waiting":
                        pos = _pos_int(st.get("pos"), 0)
                        op_id = _pos_int(st.get("op_id"), 0)
                        meta = signup_meta.get((rk, pcf))
                        disp = (
                            real_names.get(pcf)
                            or (hp.sanitize_text(meta.get("pilot"), hp.MAX_NAME_LEN) if meta else "")
                            or pilot_name
                        )
                        waiting_by_role.setdefault(rk, []).append((pos or 999_999, disp, op_id))

        new_entries: dict[tuple[str, str], dict[str, Any]] = {}
        # C5(a): Always place adopted waiting pilots strictly ahead of sign-ups
        # received while the FC was away, even after subsequent sync_hub_signups().
        base_ts = min(now - 10.0, earliest_hub - 100.0)
        with self._lock:
            for rk, rows in waiting_by_role.items():
                rows.sort(key=lambda t: (t[0], t[1].casefold()))
                for idx, (_pos, disp, st_op_id) in enumerate(rows):
                    pcf = disp.casefold()
                    key = (rk, pcf)
                    if key in placed_keys:
                        continue
                    meta = signup_meta.get(key) or {}
                    ship = hp.sanitize_text(meta.get("ship"), hp.MAX_NAME_LEN)
                    op_id = max(st_op_id, _pos_int(meta.get("op_id"), 0))
                    syn_ts = base_ts + idx * 0.001
                    has_app = bool(meta) or op_id > 0
                    has_chat = not has_app
                    new_entries[key] = {
                        "role_key": rk,
                        "pilot": real_names.get(pcf, disp),
                        "pilot_cf": pcf,
                        "ts": syn_ts,
                        # D2: Keep order via front_ts only; set chat_ts to hand-over time
                        # so chat pilots do not immediately expire after 30 minutes.
                        "chat_ts": now if has_chat else None,
                        "app_ts": syn_ts if has_app else None,
                        "front_ts": syn_ts,
                        "has_chat": has_chat,
                        "has_app": has_app,
                        "op_id": op_id,
                        "ship": ship,
                        "wrong_ship": self._wrong_ship(rk, ship),
                        "left_fleet_ts": None,
                        "source": _format_source(has_chat, has_app),
                    }
            tail_by_role: dict[str, list[tuple[float, tuple[str, str], dict[str, Any]]]] = {}
            for key, meta in signup_meta.items():
                if key in new_entries or key in placed_keys:
                    continue
                op_id = _pos_int(meta.get("op_id"), 0)
                if op_id > 0 and op_id <= self._removed_op_ids.get(key, 0):
                    continue
                recv_ts = _finite_float(meta.get("received_ts"), now)
                if recv_ts <= 0.0:
                    recv_ts = now
                tail_by_role.setdefault(key[0], []).append((recv_ts, key, meta))
            for rk, tail_rows in tail_by_role.items():
                tail_rows.sort(key=lambda t: (t[0], t[1][1]))
                tail_base = max(earliest_hub, base_ts + len(waiting_by_role.get(rk, ())) * 0.001 + 1.0)
                for idx, (recv_ts, key, meta) in enumerate(tail_rows):
                    _rk, pcf = key
                    disp = real_names.get(pcf) or hp.sanitize_text(meta.get("pilot"), hp.MAX_NAME_LEN)
                    if not disp:
                        continue
                    op_id = _pos_int(meta.get("op_id"), 0)
                    ship = hp.sanitize_text(meta.get("ship"), hp.MAX_NAME_LEN)
                    syn_ts = max(recv_ts, tail_base + idx * 0.001)
                    new_entries[key] = {
                        "role_key": rk,
                        "pilot": disp,
                        "pilot_cf": pcf,
                        "ts": syn_ts,
                        "chat_ts": None,
                        "app_ts": syn_ts,
                        "front_ts": None,
                        "has_chat": False,
                        "has_app": True,
                        "op_id": op_id,
                        "ship": ship,
                        "wrong_ship": self._wrong_ship(rk, ship),
                        "left_fleet_ts": None,
                        "source": "app",
                    }
            # D3 + E3: Only mark leaves from BEFORE the FC's last published state as done.
            # Newer leaves (received_ts > published_ts) remain unapplied so they kick
            # pilots who left while the FC was away, AND drop any waiting entry (chat or
            # app) for that pilot/role so chat pilots do not stay in the queue (E3).
            # Older hubs without published_ts keep the prior behavior.
            pub_ts = _finite_float(published_ts, 0.0) if published_ts is not None else 0.0
            for raw_lv in hub_leaves or ():
                if not isinstance(raw_lv, dict):
                    continue
                rk = _norm_role_key(raw_lv.get("role_key"))
                pilot = hp.sanitize_text(raw_lv.get("pilot"), hp.MAX_NAME_LEN)
                op_id = _pos_int(raw_lv.get("op_id"), 0)
                recv_ts = _finite_float(raw_lv.get("received_ts"), 0.0)
                if not rk or not pilot or op_id < 1:
                    continue
                lk = (rk, pilot.casefold())
                if pub_ts > 0.0 and recv_ts > pub_ts:
                    new_entries.pop(lk, None)
                    continue
                self._applied_leave_ops[lk] = max(self._applied_leave_ops.get(lk, 0), op_id)
                if recv_ts > 0.0:
                    self._applied_leave_ts[lk] = max(self._applied_leave_ts.get(lk, 0.0), recv_ts)
            self._entries = new_entries
            self._bump_rev_locked()
            return len(new_entries)

    def applied_leave_ts(self, role_key: str, pilot: str) -> float:
        """Return the Hub ``received_ts`` of the latest applied leave, or 0.0."""
        rk = _norm_role_key(role_key)
        pcf = str(pilot or "").strip().casefold()
        if not rk or not pcf:
            return 0.0
        with self._lock:
            return float(self._applied_leave_ts.get((rk, pcf), 0.0))

    def _consume_entry_locked(self, entry: dict[str, Any]) -> None:
        op_id = _pos_int(entry.get("op_id"), 0)
        if op_id <= 0:
            return
        rk = _norm_role_key(entry.get("role_key"))
        pilot = hp.sanitize_text(entry.get("pilot"), hp.MAX_NAME_LEN)
        if not rk or not pilot:
            return
        key = (rk, pilot.casefold())
        prev_op = self._removed_op_ids.get(key, 0)
        eff_op = max(prev_op, op_id)
        self._removed_op_ids[key] = eff_op
        self._consumed_ops[key] = {
            "pilot": pilot,
            "role_key": rk,
            "op_id": eff_op,
        }

    @property
    def rev(self) -> int:
        with self._lock:
            return self._rev

    def _bump_rev_locked(self) -> None:
        self._rev += 1

    def _recompute_ts_locked(self, entry: dict[str, Any]) -> None:
        if entry.get("front_ts") is not None:
            entry["ts"] = float(entry["front_ts"])
        else:
            cands: list[float] = []
            if entry.get("has_chat") and entry.get("chat_ts") is not None:
                cands.append(float(entry["chat_ts"]))
            if entry.get("has_app") and entry.get("app_ts") is not None:
                cands.append(float(entry["app_ts"]))
            if cands:
                entry["ts"] = min(cands)
        entry["source"] = _format_source(
            bool(entry.get("has_chat")), bool(entry.get("has_app"))
        )

    def _wrong_ship(self, role_key: str, ship: str) -> bool:
        return is_wrong_ship_for_role(role_key, ship, catalog=self._catalog)

    def merge_chat_letter(
        self,
        pilot: str,
        role_key: str,
        chat_ts: float,
        *,
        ship: str = "",
        has_open_slot: bool = False,
    ) -> bool:
        """Add or merge a chat-letter sign-up. Returns True if waiting list changed."""
        del has_open_slot  # Callers handle direct slot placement when an open slot matches.
        clean_pilot = hp.sanitize_text(pilot, hp.MAX_NAME_LEN)
        clean_role = _norm_role_key(role_key)
        if not clean_pilot or not clean_role:
            return False
        pilot_cf = clean_pilot.casefold()
        ts = _finite_float(chat_ts, time.time())
        clean_ship = hp.sanitize_text(ship, hp.MAX_NAME_LEN)
        key = (clean_role, pilot_cf)

        with self._lock:
            # Typing the letter in chat is an intentional fresh sign-up; clear any
            # displayed "removed" badge (while keeping _removed_op_ids so stale app
            # ops don't resurrect themselves).
            self._removed_pilots.pop(key, None)

            existing = self._entries.get(key)
            if existing is not None:
                changed = False
                if not existing["has_chat"]:
                    existing["has_chat"] = True
                    changed = True
                old_chat_ts = existing.get("chat_ts")
                if old_chat_ts is None or ts < float(old_chat_ts):
                    existing["chat_ts"] = ts
                    changed = True
                if clean_ship and clean_ship != existing.get("ship"):
                    existing["ship"] = clean_ship
                    existing["wrong_ship"] = self._wrong_ship(clean_role, clean_ship)
                    changed = True
                self._recompute_ts_locked(existing)
                if changed:
                    self._bump_rev_locked()
                return changed

            entry = {
                "role_key": clean_role,
                "pilot": clean_pilot,
                "pilot_cf": pilot_cf,
                "ts": ts,
                "chat_ts": ts,
                "app_ts": None,
                "front_ts": None,
                "has_chat": True,
                "has_app": False,
                "op_id": 0,
                "ship": clean_ship,
                "wrong_ship": self._wrong_ship(clean_role, clean_ship),
                "left_fleet_ts": None,
                "source": "chat",
            }
            self._entries[key] = entry
            self._has_session_signups = True
            self._bump_rev_locked()
            return True

    def sync_hub_signups(
        self,
        hub_signups: list[dict[str, Any]] | None,
        *,
        now_wall: float | None = None,
        ship_by_pilot: dict[str, str] | None = None,
    ) -> bool:
        """Reconcile app sign-ups from the Hub snapshot.

        ALWAYS uses the Hub's ``received_ts`` — never any pilot-supplied clock.
        """
        now = time.time() if now_wall is None else _finite_float(now_wall, time.time())
        ships_cf: dict[str, str] = {}
        if isinstance(ship_by_pilot, dict):
            for k, v in ship_by_pilot.items():
                ck = str(k or "").strip().casefold()
                if ck:
                    ships_cf[ck] = hp.sanitize_text(v, hp.MAX_NAME_LEN)

        seen_keys: set[tuple[str, str]] = set()
        changed = False
        with self._lock:
            for raw in hub_signups or ():
                if not isinstance(raw, dict):
                    continue
                clean_role = _norm_role_key(raw.get("role_key"))
                clean_pilot = hp.sanitize_text(raw.get("pilot"), hp.MAX_NAME_LEN)
                if not clean_role or not clean_pilot:
                    continue
                op_id = _pos_int(raw.get("op_id"), 0)
                pilot_cf = clean_pilot.casefold()
                key = (clean_role, pilot_cf)

                # Skip sign-ups already removed or consumed (placed/expired/cleared).
                rem_op = self._removed_op_ids.get(key, 0)
                if rem_op > 0 and op_id <= rem_op:
                    continue
                if rem_op > 0 and op_id > rem_op:
                    self._removed_pilots.pop(key, None)
                    self._consumed_ops.pop(key, None)

                # Authoritative Hub timestamp ONLY (never pilot clock).
                raw_recv = raw.get("received_ts")
                if raw_recv is None or isinstance(raw_recv, bool):
                    app_ts = now
                else:
                    app_ts = _finite_float(raw_recv, now)

                seen_keys.add(key)
                ship = ships_cf.get(pilot_cf, "")
                existing = self._entries.get(key)
                if existing is not None:
                    entry_changed = False
                    if not existing["has_app"]:
                        existing["has_app"] = True
                        entry_changed = True
                    if existing.get("app_ts") != app_ts:
                        existing["app_ts"] = app_ts
                        entry_changed = True
                    if op_id > int(existing.get("op_id") or 0):
                        existing["op_id"] = op_id
                        entry_changed = True
                    if existing.get("pilot") != clean_pilot:
                        existing["pilot"] = clean_pilot
                    if ship and ship != existing.get("ship"):
                        existing["ship"] = ship
                        existing["wrong_ship"] = self._wrong_ship(clean_role, ship)
                        entry_changed = True
                    self._recompute_ts_locked(existing)
                    if entry_changed:
                        changed = True
                else:
                    self._entries[key] = {
                        "role_key": clean_role,
                        "pilot": clean_pilot,
                        "pilot_cf": pilot_cf,
                        "ts": app_ts,
                        "chat_ts": None,
                        "app_ts": app_ts,
                        "front_ts": None,
                        "has_chat": False,
                        "has_app": True,
                        "op_id": op_id,
                        "ship": ship,
                        "wrong_ship": self._wrong_ship(clean_role, ship),
                        "left_fleet_ts": None,
                        "source": "app",
                    }
                    self._has_session_signups = True
                    changed = True

            # Drop app part for entries that disappeared from Hub sign-ups.
            to_delete: list[tuple[str, str]] = []
            for key, entry in self._entries.items():
                if key in seen_keys or not entry.get("has_app"):
                    continue
                entry["has_app"] = False
                entry["app_ts"] = None
                entry["op_id"] = 0
                if entry.get("has_chat"):
                    self._recompute_ts_locked(entry)
                    changed = True
                else:
                    to_delete.append(key)
                    changed = True
            for key in to_delete:
                self._entries.pop(key, None)

            if changed:
                self._bump_rev_locked()
        return changed

    def sync_hub_leaves(
        self,
        raw_leaves: list[dict[str, Any]] | None,
    ) -> list[tuple[str, str]]:
        """Apply Hub ``role_leaves`` ops (AE1).

        For each leave whose ``op_id`` exceeds ``_applied_leave_ops[key]``:
        - Records ``_applied_leave_ops[key]`` and ``_removed_op_ids[key]``.
        - Removes the waiting entry (both app and chat halves UNLESS the entry
          has a chat timestamp strictly later than ``received_ts``).
        - Clears superseded ``_removed_pilots`` / ``_consumed_ops`` entries.
        - Returns ``(role_key, pilot)`` pairs so callers can also remove the
          pilot from matching open slots (unless placed by a later chat letter).
        """
        out: list[tuple[str, str]] = []
        changed = False
        with self._lock:
            for raw in raw_leaves or ():
                if not isinstance(raw, dict):
                    continue
                clean_role = _norm_role_key(raw.get("role_key"))
                clean_pilot = hp.sanitize_text(raw.get("pilot"), hp.MAX_NAME_LEN)
                op_id = _pos_int(raw.get("op_id"), 0)
                if not clean_role or not clean_pilot or op_id <= 0:
                    continue
                pilot_cf = clean_pilot.casefold()
                key = (clean_role, pilot_cf)
                if op_id <= self._applied_leave_ops.get(key, 0):
                    continue
                recv_raw = raw.get("received_ts")
                received_ts = (
                    0.0
                    if (recv_raw is None or isinstance(recv_raw, bool))
                    else _finite_float(recv_raw, 0.0)
                )
                self._applied_leave_ops[key] = op_id
                if received_ts > 0.0:
                    prev_ts = self._applied_leave_ts.get(key, 0.0)
                    if received_ts > prev_ts:
                        self._applied_leave_ts[key] = received_ts
                self._removed_op_ids[key] = max(
                    self._removed_op_ids.get(key, 0), op_id
                )

                rem = self._removed_pilots.get(key)
                if rem is not None and op_id >= _pos_int(rem.get("op_id"), 0):
                    self._removed_pilots.pop(key, None)
                    changed = True
                cons = self._consumed_ops.get(key)
                if cons is not None and op_id >= _pos_int(cons.get("op_id"), 0):
                    self._consumed_ops.pop(key, None)
                    changed = True

                kept_by_later_chat = False
                kept_by_newer_app = False
                entry = self._entries.get(key)
                if entry is not None:
                    if int(entry.get("op_id") or 0) > op_id:
                        # A newer app sign-up superseded this leave.
                        kept_by_newer_app = True
                    else:
                        chat_ts = entry.get("chat_ts")
                        if (
                            entry.get("has_chat")
                            and chat_ts is not None
                            and received_ts > 0.0
                            and float(chat_ts) > received_ts
                        ):
                            kept_by_later_chat = True
                            if entry.get("has_app") or entry.get("app_ts") is not None or int(entry.get("op_id") or 0) > 0:
                                entry["has_app"] = False
                                entry["app_ts"] = None
                                entry["op_id"] = 0
                                self._recompute_ts_locked(entry)
                                changed = True
                        else:
                            self._entries.pop(key, None)
                            changed = True
                if not kept_by_later_chat and not kept_by_newer_app:
                    out.append((clean_role, clean_pilot))
            if changed:
                self._bump_rev_locked()
        return out

    def update_fleet_presence(
        self,
        in_fleet_pilots: set[str],
        ship_by_pilot: dict[str, str] | None = None,
        *,
        now_wall: float | None = None,
    ) -> bool:
        """Update fleet membership (2-min grace) and current ships."""
        now = time.time() if now_wall is None else _finite_float(now_wall, time.time())
        in_cf = {str(p or "").strip().casefold() for p in (in_fleet_pilots or ()) if str(p or "").strip()}
        ships_cf: dict[str, str] = {}
        if isinstance(ship_by_pilot, dict):
            for k, v in ship_by_pilot.items():
                ck = str(k or "").strip().casefold()
                if ck:
                    ships_cf[ck] = hp.sanitize_text(v, hp.MAX_NAME_LEN)

        changed = False
        to_delete: list[tuple[str, str]] = []
        with self._lock:
            for key, entry in self._entries.items():
                pilot_cf = entry["pilot_cf"]
                if pilot_cf in ships_cf:
                    new_ship = ships_cf[pilot_cf]
                    if new_ship != entry.get("ship"):
                        entry["ship"] = new_ship
                        entry["wrong_ship"] = self._wrong_ship(entry["role_key"], new_ship)
                        changed = True
                if pilot_cf in in_cf:
                    if entry.get("left_fleet_ts") is not None:
                        entry["left_fleet_ts"] = None
                        changed = True
                else:
                    lft = entry.get("left_fleet_ts")
                    if lft is None:
                        entry["left_fleet_ts"] = now
                        changed = True
                    elif (now - float(lft)) >= LEFT_FLEET_GRACE_S:
                        to_delete.append(key)
                        changed = True
            for key in to_delete:
                removed = self._entries.pop(key, None)
                if removed is not None:
                    self._consume_entry_locked(removed)
            if changed:
                self._bump_rev_locked()
        return changed

    def expire_stale(self, *, now_wall: float | None = None) -> bool:
        """Drop chat-only entries older than 30 min and left-fleet entries older than 2 min."""
        now = time.time() if now_wall is None else _finite_float(now_wall, time.time())
        to_delete: list[tuple[str, str]] = []
        with self._lock:
            for key, entry in self._entries.items():
                lft = entry.get("left_fleet_ts")
                if lft is not None and (now - float(lft)) >= LEFT_FLEET_GRACE_S:
                    to_delete.append(key)
                    continue
                if entry.get("has_chat") and not entry.get("has_app"):
                    ref_ts = entry.get("chat_ts")
                    if ref_ts is None:
                        ref_ts = entry.get("ts", now)
                    if (now - float(ref_ts)) >= CHAT_WAIT_TTL_S:
                        to_delete.append(key)
            if to_delete:
                for key in to_delete:
                    removed = self._entries.pop(key, None)
                    if removed is not None:
                        self._consume_entry_locked(removed)
                self._bump_rev_locked()
                return True
        return False

    def _sorted_entries_locked(self, role_key: str) -> list[dict[str, Any]]:
        rows = [e for e in self._entries.values() if e["role_key"] == role_key]
        rows.sort(key=lambda e: (float(e["ts"]), str(e["pilot_cf"])))
        return rows

    def pop_for_slot(
        self,
        role_key: str,
        cap: int | None,
        *,
        now_wall: float | None = None,
        exclude_pilots: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Pop earliest eligible waiting pilots for *role_key* up to *cap* (all if None).

        Purges stale chat/left-fleet entries first (AE14) and skips pilots who
        currently have ``left_fleet_ts`` set (AE3) or appear in *exclude_pilots*.
        """
        clean_role = _norm_role_key(role_key)
        if not clean_role:
            return []
        self.expire_stale(now_wall=now_wall)
        limit = None if (cap is None or cap <= 0) else int(cap)
        excluded_cf = {
            str(p or "").strip().casefold()
            for p in (exclude_pilots or ())
            if str(p or "").strip()
        }
        with self._lock:
            rows = [
                e
                for e in self._sorted_entries_locked(clean_role)
                if e.get("left_fleet_ts") is None
                and e["pilot_cf"] not in excluded_cf
            ]
            take = rows if limit is None else rows[:limit]
            if not take:
                return []
            out: list[dict[str, Any]] = []
            for entry in take:
                key = (clean_role, entry["pilot_cf"])
                self._entries.pop(key, None)
                self._consume_entry_locked(entry)
                out.append(dict(entry))
            self._bump_rev_locked()
            return out

    def pop_one(
        self,
        role_key: str,
        pilot: str,
        *,
        now_wall: float | None = None,
    ) -> dict[str, Any] | None:
        """Pop a single named waiting pilot for *role_key* (e.g. [+] button).

        Purges stale entries first (AE14) and skips pilots who have left the
        fleet (AE3).
        """
        clean_role = _norm_role_key(role_key)
        pilot_cf = str(pilot or "").strip().casefold()
        if not clean_role or not pilot_cf:
            return None
        self.expire_stale(now_wall=now_wall)
        with self._lock:
            key = (clean_role, pilot_cf)
            entry = self._entries.get(key)
            if entry is None or entry.get("left_fleet_ts") is not None:
                return None
            self._entries.pop(key, None)
            self._consume_entry_locked(entry)
            self._bump_rev_locked()
            return dict(entry)

    def mark_slot_removed(
        self,
        role_key: str,
        pilot: str,
        *,
        op_id: int | None = None,
    ) -> bool:
        """Record that the FC removed *pilot* from an open slot (AE13).

        Ensures ``build_published_state`` emits ``state="removed"`` instead of
        silently dropping the pilot's status.
        """
        clean_role = _norm_role_key(role_key)
        clean_pilot = hp.sanitize_text(pilot, hp.MAX_NAME_LEN)
        if not clean_role or not clean_pilot:
            return False
        pilot_cf = clean_pilot.casefold()
        key = (clean_role, pilot_cf)
        with self._lock:
            prev_op = self._removed_op_ids.get(key, 0)
            cons = self._consumed_ops.get(key)
            cons_op = _pos_int(cons.get("op_id") if cons else 0, 0)
            arg_op = _pos_int(op_id, 0)
            eff_op = max(prev_op, cons_op, arg_op, 1)
            self._removed_op_ids[key] = max(prev_op, eff_op)
            if cons is not None and eff_op >= cons_op:
                self._consumed_ops.pop(key, None)
            self._removed_pilots[key] = {
                "pilot": clean_pilot,
                "role_key": clean_role,
                "op_id": eff_op,
            }
            self._bump_rev_locked()
            return True

    def return_to_front(
        self,
        role_key: str,
        pilots: list[str],
        *,
        ship_by_pilot: dict[str, str] | None = None,
        now_wall: float | None = None,
    ) -> int:
        """Return bumped pilots to the front of *role_key*'s waiting list in order."""
        clean_role = _norm_role_key(role_key)
        if not clean_role or not pilots:
            return 0
        now = time.time() if now_wall is None else _finite_float(now_wall, time.time())
        ships_cf: dict[str, str] = {}
        if isinstance(ship_by_pilot, dict):
            for k, v in ship_by_pilot.items():
                ck = str(k or "").strip().casefold()
                if ck:
                    ships_cf[ck] = hp.sanitize_text(v, hp.MAX_NAME_LEN)

        unique: list[str] = []
        seen: set[str] = set()
        for raw in pilots:
            nm = hp.sanitize_text(raw, hp.MAX_NAME_LEN)
            if not nm:
                continue
            cf = nm.casefold()
            if cf in seen:
                continue
            seen.add(cf)
            unique.append(nm)
        if not unique:
            return 0

        with self._lock:
            existing_rows = self._sorted_entries_locked(clean_role)
            earliest = float(existing_rows[0]["ts"]) if existing_rows else now
            base = earliest - len(unique) - 1.0
            for idx, nm in enumerate(unique):
                cf = nm.casefold()
                key = (clean_role, cf)
                front_ts = base + float(idx)
                self._removed_pilots.pop(key, None)
                ship = ships_cf.get(cf, "")
                entry = self._entries.get(key)
                if entry is not None:
                    entry["front_ts"] = front_ts
                    entry["has_chat"] = True
                    if entry.get("chat_ts") is None:
                        entry["chat_ts"] = now
                    if ship:
                        entry["ship"] = ship
                        entry["wrong_ship"] = self._wrong_ship(clean_role, ship)
                    self._recompute_ts_locked(entry)
                else:
                    self._entries[key] = {
                        "role_key": clean_role,
                        "pilot": nm,
                        "pilot_cf": cf,
                        "ts": front_ts,
                        "chat_ts": now,
                        "app_ts": None,
                        "front_ts": front_ts,
                        "has_chat": True,
                        "has_app": False,
                        "op_id": 0,
                        "ship": ship,
                        "wrong_ship": self._wrong_ship(clean_role, ship),
                        "left_fleet_ts": None,
                        "source": "chat",
                    }
            self._bump_rev_locked()
            return len(unique)

    def move_up(self, role_key: str, pilot: str) -> bool:
        """Move *pilot* one position earlier in *role_key*'s waiting list."""
        clean_role = _norm_role_key(role_key)
        pilot_cf = str(pilot or "").strip().casefold()
        if not clean_role or not pilot_cf:
            return False
        with self._lock:
            rows = self._sorted_entries_locked(clean_role)
            idx = next((i for i, e in enumerate(rows) if e["pilot_cf"] == pilot_cf), -1)
            if idx <= 0:
                return False
            prev = rows[idx - 1]
            cur = rows[idx]
            prev_ts = float(prev["ts"])
            cur_ts = float(cur["ts"])
            if cur_ts > prev_ts:
                cur_new = prev_ts
                prev_new = cur_ts
            else:
                cur_new = prev_ts - 0.001
                prev_new = prev_ts
            cur["ts"] = cur_new
            cur["front_ts"] = cur_new
            prev["ts"] = prev_new
            prev["front_ts"] = prev_new
            # Keep any earlier rows ahead of prev strictly before cur_new if needed.
            if cur.get("app_ts") is not None and float(cur["app_ts"]) < cur_new:
                cur["app_ts"] = cur_new
            if prev.get("app_ts") is not None and float(prev["app_ts"]) < prev_new:
                prev["app_ts"] = prev_new
            self._bump_rev_locked()
            return True

    def remove_waiting(
        self,
        role_key: str,
        pilot: str,
        *,
        op_id: int | None = None,
    ) -> bool:
        """Remove *pilot* from *role_key*'s waiting list and record removed ``op_id``."""
        clean_role = _norm_role_key(role_key)
        clean_pilot = hp.sanitize_text(pilot, hp.MAX_NAME_LEN)
        if not clean_role or not clean_pilot:
            return False
        pilot_cf = clean_pilot.casefold()
        key = (clean_role, pilot_cf)
        with self._lock:
            entry = self._entries.pop(key, None)
            entry_op = _pos_int(entry.get("op_id") if entry else 0, 0)
            arg_op = _pos_int(op_id, 0)
            prev_op = self._removed_op_ids.get(key, 0)
            eff_op = max(entry_op, arg_op, prev_op)
            if eff_op > 0:
                self._removed_op_ids[key] = eff_op
                self._consumed_ops.pop(key, None)
                self._removed_pilots[key] = {
                    "pilot": str(entry["pilot"]) if entry else clean_pilot,
                    "role_key": clean_role,
                    "op_id": eff_op,
                }
            if entry is not None or (eff_op > prev_op):
                self._bump_rev_locked()
                return True
            return False

    def clear_waiting(self) -> int:
        """Clear waiting entries while keeping active ``removed_op_ids`` and consuming app ops."""
        with self._lock:
            n = len(self._entries)
            for entry in self._entries.values():
                self._consume_entry_locked(entry)
            self._entries.clear()
            if n:
                self._bump_rev_locked()
            return n

    def reset_all(self) -> None:
        """Full reset on room close or new fleet."""
        with self._lock:
            had_data = bool(
                self._entries
                or self._removed_op_ids
                or self._removed_pilots
                or self._consumed_ops
                or self._applied_leave_ops
                or self._applied_leave_ts
                or self._room_id
                or self._queue_room_id
                or self._saved_slots
            )
            self._entries.clear()
            self._removed_op_ids.clear()
            self._removed_pilots.clear()
            self._consumed_ops.clear()
            self._applied_leave_ops.clear()
            self._applied_leave_ts.clear()
            self._room_id = ""
            self._queue_room_id = ""
            self._saved_slots = []
            self._has_session_signups = False
            if had_data:
                self._bump_rev_locked()

    def waiting_count(self, role_key: str) -> int:
        clean_role = _norm_role_key(role_key)
        with self._lock:
            return sum(1 for e in self._entries.values() if e["role_key"] == clean_role)

    def total_waiting(self) -> int:
        with self._lock:
            return len(self._entries)

    def all_waiting_role_keys(self) -> list[str]:
        with self._lock:
            return sorted({e["role_key"] for e in self._entries.values()})

    def waiting_for_role(
        self,
        role_key: str,
        *,
        placed_labels_by_pilot: dict[str, list[str]] | None = None,
    ) -> list[dict[str, Any]]:
        clean_role = _norm_role_key(role_key)
        placed_cf: dict[str, list[str]] = {}
        if isinstance(placed_labels_by_pilot, dict):
            for k, v in placed_labels_by_pilot.items():
                ck = str(k or "").strip().casefold()
                if ck and v:
                    placed_cf[ck] = [str(lbl) for lbl in v if str(lbl).strip()]

        with self._lock:
            rows = self._sorted_entries_locked(clean_role)
            total = len(rows)
            out: list[dict[str, Any]] = []
            for idx, e in enumerate(rows, start=1):
                labels = placed_cf.get(e["pilot_cf"], [])
                out.append({
                    "pos": idx,
                    "total": total,
                    "role_key": e["role_key"],
                    "pilot": e["pilot"],
                    "ship": e.get("ship", ""),
                    "source": e.get("source", "chat"),
                    "left_fleet": e.get("left_fleet_ts") is not None,
                    "wrong_ship": bool(e.get("wrong_ship", False)),
                    "placed_as": ", ".join(labels),
                    "placed_labels": list(labels),
                    "ts": float(e["ts"]),
                    "op_id": int(e.get("op_id") or 0),
                })
            return out

    def build_published_state(
        self,
        slots_data: list[dict[str, Any]],
        presets: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Build a bounded ``RoleStatePublishRequest`` payload for the Hub."""
        clean_presets: list[dict[str, Any]] = []
        for raw_p in (presets or ())[: hp.MAX_ROLE_PRESETS]:
            if not isinstance(raw_p, dict):
                continue
            key = _norm_role_key(raw_p.get("key"))
            label = hp.sanitize_text(raw_p.get("label"), 40)
            title = hp.sanitize_text(raw_p.get("title"), 40)
            letter = hp.sanitize_text(raw_p.get("letter"), 4)
            cap = _pos_int(raw_p.get("cap"), 0)
            if not key or not label or not title:
                continue
            clean_presets.append({
                "key": key,
                "label": label,
                "title": title,
                "letter": letter,
                "cap": min(500, cap) if cap > 0 else None,
            })

        slot_summary: list[dict[str, Any]] = []
        statuses: dict[str, list[dict[str, Any]]] = {}
        pilot_display: dict[str, str] = {}
        placed_keys: set[tuple[str, str]] = set()

        def _append_status(pilot_name: str, status_obj: dict[str, Any]) -> None:
            cf = pilot_name.casefold()
            disp = pilot_display.setdefault(cf, pilot_name)
            lst = statuses.setdefault(disp, [])
            if len(lst) < hp.MAX_ROLE_STATUSES_PER_PILOT:
                lst.append(status_obj)

        for raw_s in (slots_data or ())[: hp.MAX_ROLE_SLOTS]:
            if not isinstance(raw_s, dict):
                continue
            slot_name = hp.sanitize_text(raw_s.get("slot") or raw_s.get("title"), 48)
            slot_id = hp.sanitize_text(raw_s.get("slot_id"), 64)
            letter = hp.sanitize_text(raw_s.get("letter"), 8)
            role_key = _norm_role_key(raw_s.get("role_key"))
            cap_val = _pos_int(raw_s.get("cap"), 0)
            pilots_out: list[str] = []
            for num, raw_p in enumerate(
                (raw_s.get("pilots") or ())[: hp.MAX_ROLE_SLOT_PILOTS], start=1
            ):
                p_name = hp.sanitize_text(raw_p, hp.MAX_NAME_LEN)
                if not p_name:
                    continue
                pilots_out.append(p_name)
                if role_key:
                    placed_keys.add((role_key, p_name.casefold()))
                    _append_status(p_name, {
                        "role_key": role_key,
                        "state": "placed",
                        "pos": 0,
                        "total": 0,
                        "slot": slot_name,
                        "number": min(500, num),
                        "op_id": 0,
                    })
            slot_summary.append({
                "slot": slot_name,
                "slot_id": slot_id,
                "letter": letter,
                "role_key": role_key,
                "cap": min(500, cap_val) if cap_val > 0 else None,
                "pilots": pilots_out,
            })

        with self._lock:
            waiting_keys = set(self._entries.keys())
            by_role = sorted({e["role_key"] for e in self._entries.values()})
            for rk in by_role:
                rows = self._sorted_entries_locked(rk)
                total = min(500, len(rows))
                for idx, e in enumerate(rows, start=1):
                    if (rk, e["pilot_cf"]) in placed_keys:
                        continue
                    _append_status(e["pilot"], {
                        "role_key": rk,
                        "state": "waiting",
                        "pos": min(500, idx),
                        "total": total,
                        "slot": "",
                        "number": 0,
                        "op_id": int(e.get("op_id") or 0),
                    })

            removed_ops_map: dict[tuple[str, str], dict[str, Any]] = {}
            for source_map in (self._consumed_ops, self._removed_pilots):
                for key, rem in list(source_map.items()):
                    op_id = _pos_int(rem.get("op_id"), 0)
                    if op_id <= 0:
                        continue
                    rk = _norm_role_key(rem.get("role_key"))
                    p_name = hp.sanitize_text(rem.get("pilot"), hp.MAX_NAME_LEN)
                    if not rk or not p_name:
                        continue
                    norm_key = (rk, p_name.casefold())
                    prev = removed_ops_map.get(norm_key)
                    if prev is None or op_id >= int(prev["op_id"]):
                        removed_ops_map[norm_key] = {
                            "pilot": p_name,
                            "role_key": rk,
                            "op_id": op_id,
                        }
            removed_ops = list(removed_ops_map.values())[: hp.MAX_ROLE_REMOVED_OPS]

            for key, rem in list(self._removed_pilots.items()):
                op_id = _pos_int(rem.get("op_id"), 0)
                if op_id <= 0:
                    continue
                rk = _norm_role_key(rem.get("role_key"))
                p_name = hp.sanitize_text(rem.get("pilot"), hp.MAX_NAME_LEN)
                if not rk or not p_name:
                    continue
                if key not in waiting_keys and key not in placed_keys:
                    _append_status(p_name, {
                        "role_key": rk,
                        "state": "removed",
                        "pos": 0,
                        "total": 0,
                        "slot": "",
                        "number": 0,
                        "op_id": op_id,
                    })

        # Bound total pilots in statuses_by_pilot.
        if len(statuses) > hp.MAX_ROLE_STATUS_PILOTS:
            trimmed: dict[str, list[dict[str, Any]]] = {}
            for k in list(statuses.keys())[: hp.MAX_ROLE_STATUS_PILOTS]:
                trimmed[k] = statuses[k]
            statuses = trimmed

        return {
            "presets": clean_presets,
            "statuses_by_pilot": statuses,
            "slot_summary": slot_summary,
            "removed_ops": removed_ops,
        }

    def save_to_file(
        self,
        path: str,
        *,
        room_id: str | None = None,
        slots: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Atomically persist waiting entries, op IDs, room_id, and open slots."""
        if not path:
            return False
        with self._lock:
            if room_id is not None:
                self._room_id = str(room_id or "").strip()
            if slots is not None:
                self._saved_slots = _sanitize_saved_slots(slots)
            payload = {
                "v": 1,
                "room_id": self._room_id,
                "queue_room_id": self._queue_room_id,
                "origin": self._origin,
                "origin_room_id": self._origin_room_id,
                "fleet_room_id": self._fleet_room_id,
                "slots": [
                    {
                        **s,
                        "people": [dict(p) for p in s.get("people") or ()],
                    }
                    for s in self._saved_slots
                ],
                "own_slots": [
                    {
                        **s,
                        "people": [dict(p) for p in s.get("people") or ()],
                    }
                    for s in self._own_slots
                ],
                "entries": [dict(e) for e in self._entries.values()],
                "removed_op_ids": [
                    {"role_key": rk, "pilot_cf": pcf, "op_id": op}
                    for (rk, pcf), op in self._removed_op_ids.items()
                    if op > 0
                ],
                "removed_pilots": [
                    dict(v) for v in self._removed_pilots.values()
                    if _pos_int(v.get("op_id"), 0) > 0
                ],
                "consumed_ops": [
                    dict(v) for v in self._consumed_ops.values()
                    if _pos_int(v.get("op_id"), 0) > 0
                ],
                "applied_leave_ops": [
                    {"role_key": rk, "pilot_cf": pcf, "op_id": op}
                    for (rk, pcf), op in self._applied_leave_ops.items()
                    if op > 0
                ],
                "applied_leave_ts": [
                    {"role_key": rk, "pilot_cf": pcf, "received_ts": ts}
                    for (rk, pcf), ts in self._applied_leave_ts.items()
                    if ts > 0.0
                ],
            }
        try:
            parent = os.path.dirname(os.path.abspath(path))
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            app_io.atomic_write_json(path, payload, indent=2)
            return True
        except Exception:
            return False

    def load_from_file(self, path: str) -> bool:
        """Load persisted state. Total: never raises on missing/corrupt file."""
        if not path or not os.path.isfile(path):
            return False
        with self._lock:
            self._has_session_signups = False
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return False
        if not isinstance(data, dict):
            return False

        entries: dict[tuple[str, str], dict[str, Any]] = {}
        for raw in data.get("entries") or ():
            if not isinstance(raw, dict):
                continue
            rk = _norm_role_key(raw.get("role_key"))
            pilot = hp.sanitize_text(raw.get("pilot"), hp.MAX_NAME_LEN)
            if not rk or not pilot:
                continue
            pcf = pilot.casefold()
            ts = _finite_float(raw.get("ts"), 0.0)
            if ts <= 0.0:
                continue
            has_chat = bool(raw.get("has_chat", False))
            has_app = bool(raw.get("has_app", False))
            if not has_chat and not has_app:
                has_chat = True
            ship = hp.sanitize_text(raw.get("ship"), hp.MAX_NAME_LEN)
            lft_raw = raw.get("left_fleet_ts")
            lft = None if lft_raw is None else _finite_float(lft_raw, 0.0)
            if lft is not None and lft <= 0.0:
                lft = None
            chat_ts_raw = raw.get("chat_ts")
            app_ts_raw = raw.get("app_ts")
            front_ts_raw = raw.get("front_ts")
            entries[(rk, pcf)] = {
                "role_key": rk,
                "pilot": pilot,
                "pilot_cf": pcf,
                "ts": ts,
                "chat_ts": None if chat_ts_raw is None else _finite_float(chat_ts_raw, ts),
                "app_ts": None if app_ts_raw is None else _finite_float(app_ts_raw, ts),
                "front_ts": None if front_ts_raw is None else _finite_float(front_ts_raw, ts),
                "has_chat": has_chat,
                "has_app": has_app,
                "op_id": _pos_int(raw.get("op_id"), 0),
                "ship": ship,
                "wrong_ship": bool(raw.get("wrong_ship", False)),
                "left_fleet_ts": lft,
                "source": _format_source(has_chat, has_app),
            }

        removed_op_ids: dict[tuple[str, str], int] = {}
        for raw in data.get("removed_op_ids") or ():
            if not isinstance(raw, dict):
                continue
            rk = _norm_role_key(raw.get("role_key"))
            pcf = str(raw.get("pilot_cf") or "").strip().casefold()
            op = _pos_int(raw.get("op_id"), 0)
            if rk and pcf and op > 0:
                removed_op_ids[(rk, pcf)] = max(removed_op_ids.get((rk, pcf), 0), op)

        removed_pilots: dict[tuple[str, str], dict[str, Any]] = {}
        for raw in data.get("removed_pilots") or ():
            if not isinstance(raw, dict):
                continue
            rk = _norm_role_key(raw.get("role_key"))
            pilot = hp.sanitize_text(raw.get("pilot"), hp.MAX_NAME_LEN)
            op = _pos_int(raw.get("op_id"), 0)
            if rk and pilot and op > 0:
                removed_pilots[(rk, pilot.casefold())] = {
                    "pilot": pilot,
                    "role_key": rk,
                    "op_id": op,
                }

        consumed_ops: dict[tuple[str, str], dict[str, Any]] = {}
        for raw in data.get("consumed_ops") or ():
            if not isinstance(raw, dict):
                continue
            rk = _norm_role_key(raw.get("role_key"))
            pilot = hp.sanitize_text(raw.get("pilot"), hp.MAX_NAME_LEN)
            op = _pos_int(raw.get("op_id"), 0)
            if rk and pilot and op > 0:
                consumed_ops[(rk, pilot.casefold())] = {
                    "pilot": pilot,
                    "role_key": rk,
                    "op_id": op,
                }

        applied_leave_ops: dict[tuple[str, str], int] = {}
        for raw in data.get("applied_leave_ops") or ():
            if not isinstance(raw, dict):
                continue
            rk = _norm_role_key(raw.get("role_key"))
            pcf = str(raw.get("pilot_cf") or "").strip().casefold()
            op = _pos_int(raw.get("op_id"), 0)
            if rk and pcf and op > 0:
                applied_leave_ops[(rk, pcf)] = max(applied_leave_ops.get((rk, pcf), 0), op)

        applied_leave_ts: dict[tuple[str, str], float] = {}
        for raw in data.get("applied_leave_ts") or ():
            if not isinstance(raw, dict):
                continue
            rk = _norm_role_key(raw.get("role_key"))
            pcf = str(raw.get("pilot_cf") or "").strip().casefold()
            ts = _finite_float(raw.get("received_ts"), 0.0)
            if rk and pcf and ts > 0.0:
                applied_leave_ts[(rk, pcf)] = max(applied_leave_ts.get((rk, pcf), 0.0), ts)

        room_id = str(data.get("room_id") or "").strip()
        queue_room_id = str(data.get("queue_room_id") or "").strip()
        raw_orig = str(data.get("origin") or "own").strip().lower()
        origin = "fleet" if raw_orig == "fleet" else "own"
        origin_room_id = str(data.get("origin_room_id") or "").strip() if origin == "fleet" else ""
        fleet_room_id = str(data.get("fleet_room_id") or "").strip()
        saved_slots = _sanitize_saved_slots(data.get("slots"))
        own_slots = _sanitize_saved_slots(data.get("own_slots"))

        with self._lock:
            self._entries = entries
            self._removed_op_ids = removed_op_ids
            self._removed_pilots = removed_pilots
            self._consumed_ops = consumed_ops
            self._applied_leave_ops = applied_leave_ops
            self._applied_leave_ts = applied_leave_ts
            self._room_id = room_id
            self._queue_room_id = queue_room_id
            self._origin = origin
            self._origin_room_id = origin_room_id
            self._fleet_room_id = fleet_room_id
            self._saved_slots = saved_slots
            self._own_slots = own_slots
            self._bump_rev_locked()
        return True
