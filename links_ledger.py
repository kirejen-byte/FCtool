"""Persistent, fleet-scoped command-burst links ledger (no Tk, no network).

Implements the time-ordered combined-list rule from the shared links ledger
spec (sections 4 and 5) so late restarts, EVE relogs, manual removals, resets,
tracked-character switches, and 3-minute leaver expirations behave consistently
even without a hub.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from app_io import atomic_write_json, decode_bom_text, read_bytes_retrying
from charge_tracker import CoverageStatus
from command_bursts import DISCIPLINES, DISCIPLINE_CHARGES, parse_charges
import hub_protocol

log = logging.getLogger(__name__)

# Fixed 12-bit charge order (shield 0-2, armor 3-5, skirmish 6-8, info 9-11).
# New charges may only be appended at the end; a test pins this tuple.
BIT_CHARGES: tuple[tuple[str, str], ...] = tuple(
    (disc, charge)
    for disc in DISCIPLINES
    for charge in DISCIPLINE_CHARGES[disc]
)
_CHARGE_TO_BIT: dict[tuple[str, str], int] = {
    key: idx for idx, key in enumerate(BIT_CHARGES)
}

REMOVAL_UPTO_PAD_S = 5
LEAVER_GRACE_S = 180.0
MAX_FLEETS = 3
STATE_TTL_S = 86400.0
SAVE_DEBOUNCE_S = 2.0
LOG_READ_ATTEMPTS = 3
LOG_READ_BACKOFF_S = 15.0
STATE_FILENAME = "links_ledger_state.json"
STATE_VERSION = 1

_DEFAULT_FLEET_KEY = "_default"
_FLEET_CHAN_RE = re.compile(r"^(?:fleet_)?(\d+)$", re.IGNORECASE)


def charges_to_mask(charges: Iterable[tuple[str, str]]) -> int:
    mask = 0
    for key in charges:
        bit = _CHARGE_TO_BIT.get(key)
        if bit is not None:
            mask |= 1 << bit
    return mask


def mask_to_charges(mask: int) -> set[tuple[str, str]]:
    """Decode known charge bits; unknown high bits are silently ignored."""
    if not isinstance(mask, int) or isinstance(mask, bool) or mask <= 0:
        return set()
    out: set[tuple[str, str]] = set()
    for idx, key in enumerate(BIT_CHARGES):
        if mask & (1 << idx):
            out.add(key)
    return out


def parse_fleet_channel_id(channel_id: str | int | None) -> int | None:
    if isinstance(channel_id, bool) or channel_id is None:
        return None
    if isinstance(channel_id, int):
        return channel_id if channel_id > 0 else None
    text = str(channel_id).strip()
    if not text:
        return None
    m = _FLEET_CHAN_RE.match(text)
    if not m:
        return None
    try:
        val = int(m.group(1))
    except ValueError:
        return None
    return val if val > 0 else None


def canonical_fleet_key(channel_id: str | int | None) -> str | None:
    fid = parse_fleet_channel_id(channel_id)
    if fid is None:
        return None
    return f"fleet_{fid}"


def eve_ts_seconds(ts: datetime | int | float | None) -> int | None:
    """Convert an EVE chat-log timestamp to whole UTC seconds.

    Naive datetimes from EVE logs are already UTC. Never substitutes the PC clock.
    """
    if ts is None or isinstance(ts, bool):
        return None
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            return int(ts.replace(tzinfo=timezone.utc).timestamp())
        return int(ts.astimezone(timezone.utc).timestamp())
    if isinstance(ts, (int, float)):
        val = int(ts)
        return val if val >= 0 else None
    return None


@dataclass
class FleetLinksState:
    fleet_key: str
    fleet_id: int | None
    pilots: dict[str, tuple[str, int]] = field(default_factory=dict)       # name_cf -> (name, mask)
    own_lines: dict[str, tuple[str, int, int]] = field(default_factory=dict)  # name_cf -> (name, mask, t)
    since: int | None = None        # None = no list yet; 0 = speaks for everything before too
    upto: int = 0
    last: int = 0
    first_read_ts: int | None = None
    room_id: str = ""
    synced_tag: str = ""
    open_removals: dict[str, int] = field(default_factory=dict)
    updated_wall: float = 0.0
    # In-memory only (not persisted):
    hidden: bool = True
    has_hub_list: bool = False
    log_read_done: bool = False
    log_read_attempts_left: int = LOG_READ_ATTEMPTS
    read_retry_after_mono: float = 0.0
    missing_since: dict[str, float] = field(default_factory=dict)


def _has_list(state: FleetLinksState) -> bool:
    return not (state.since is None and state.upto == 0 and not state.pilots)


def _combined_map(state: FleetLinksState) -> dict[str, tuple[str, int]]:
    """Apply section-4 combined-list rule to produce {name_cf: (name, mask)}."""
    if not _has_list(state):
        return {k: (n, m) for k, (n, m, _t) in state.own_lines.items()}
    eff_since = 0 if state.since is None else state.since
    out = dict(state.pilots)
    for k, (n, m, t) in state.own_lines.items():
        if t > state.upto:
            out[k] = (n, m)
        elif t < eff_since and k not in state.pilots:
            out[k] = (n, m)
    return out


def _prepare_writer_mutation(state: FleetLinksState) -> None:
    """Section-4 writer preamble: materialize combined list before any change."""
    comb = _combined_map(state)
    state.pilots = dict(comb)
    max_own = max((t for _n, _m, t in state.own_lines.values()), default=0)
    if max_own > state.upto:
        state.upto = max_own
    if state.first_read_ts is not None:
        if state.since is None or (state.since > 0 and state.first_read_ts < state.since):
            state.since = state.first_read_ts


def _snapshot_from_map(comb: dict[str, tuple[str, int]]) -> list[tuple[str, set[tuple[str, str]]]]:
    return [(name, mask_to_charges(mask)) for name, mask in comb.values()]


def _coverage_from_map(comb: dict[str, tuple[str, int]]) -> dict[str, CoverageStatus]:
    counts: dict[tuple[str, str], int] = {}
    for _name, mask in comb.values():
        for key in mask_to_charges(mask):
            counts[key] = counts.get(key, 0) + 1
    result: dict[str, CoverageStatus] = {}
    for disc in DISCIPLINES:
        disc_charges = DISCIPLINE_CHARGES[disc]
        present = [c for c in disc_charges if counts.get((disc, c), 0) > 0]
        missing = [c for c in disc_charges if counts.get((disc, c), 0) == 0]
        redundancy = min(counts.get((disc, c), 0) for c in disc_charges)
        result[disc] = CoverageStatus(
            discipline=disc,
            present=sorted(present),
            missing=sorted(missing),
            full=not missing,
            redundancy=redundancy,
        )
    return result


def _empty_coverage() -> dict[str, CoverageStatus]:
    return _coverage_from_map({})


def _normalize_member_name(member: dict[str, Any]) -> str | None:
    if not isinstance(member, dict):
        return None
    raw = member.get("character_name")
    if raw is None or raw == "":
        raw = member.get("name")
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    cid = member.get("character_id")
    if cid is not None and cleaned == str(cid).strip():
        return None
    if cleaned.isdigit():
        return None
    return cleaned


def content_from_dict(data: dict[str, Any]) -> dict[str, Any] | None:
    """Validate and canonicalize a links payload dict received from the hub."""
    try:
        fleet = int(data.get("fleet") or 0)
        since = int(data.get("since") or 0)
        upto = int(data.get("upto") or 0)
        pilots = data.get("pilots")
        if fleet <= 0 or since < 0 or upto < since or not isinstance(pilots, list):
            return None
        return hub_protocol.canonical_links_content(fleet, since, upto, pilots)
    except (TypeError, ValueError, IndexError):
        return None


_content_from_dict = content_from_dict


class LinksLedger:
    """Thread-safe, persistent, fleet-scoped links ledger (ChargeTracker-compatible)."""

    def __init__(
        self,
        *,
        state_path: str | None = None,
        clock_wall: Callable[[], float] = time.time,
        clock_mono: Callable[[], float] = time.monotonic,
        save_debounce_s: float = SAVE_DEBOUNCE_S,
        max_fleets: int = MAX_FLEETS,
        ttl_s: float = STATE_TTL_S,
    ) -> None:
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._state_path = state_path
        self._clock_wall = clock_wall
        self._clock_mono = clock_mono
        self._save_debounce_s = max(0.0, float(save_debounce_s))
        self._max_fleets = max(1, int(max_fleets))
        self._ttl_s = max(1.0, float(ttl_s))

        self._fleets: dict[str, FleetLinksState] = {}
        self._pinned_fleet_key: str | None = None
        self._room_fleet_key: str | None = None
        self._room_is_writer: bool = False
        self._blocked_room_keys: set[str] = set()
        self._screen_hidden: bool = False
        self._dirty: bool = False
        self._save_timer: threading.Timer | None = None
        self._save_error_logged: bool = False
        self._matched_fleet_logged: set[int] = set()
        self._mismatch_fleet_logged: set[int] = set()
        self._tracked_char_cf: str | None = None

        if self._state_path:
            self._load_state()

    # ── Fleet selection & pruning ──────────────────────────────────────────

    def _get_or_create_locked(self, fleet_key: str, *, touch_wall: bool = False) -> FleetLinksState:
        st = self._fleets.get(fleet_key)
        if st is None:
            st = FleetLinksState(
                fleet_key=fleet_key,
                fleet_id=parse_fleet_channel_id(fleet_key),
                updated_wall=float(self._clock_wall()),
            )
            self._fleets[fleet_key] = st
            self._prune_fleets_locked(keep_key=fleet_key)
        elif touch_wall:
            st.updated_wall = float(self._clock_wall())
        return st

    def _prune_fleets_locked(self, *, keep_key: str | None = None) -> bool:
        now = float(self._clock_wall())
        changed = False
        expired = [
            k
            for k, st in self._fleets.items()
            if st.updated_wall > 0.0 and (now - st.updated_wall) > self._ttl_s
        ]
        for k in expired:
            del self._fleets[k]
            changed = True
        while len(self._fleets) > self._max_fleets:
            # Drop the oldest fleet (lowest updated_wall, deterministic tiebreak by key).
            oldest_key = min(
                self._fleets,
                key=lambda k: (k == keep_key, self._fleets[k].updated_wall, k),
            )
            del self._fleets[oldest_key]
            changed = True
        return changed

    def _active_key_locked(self) -> str | None:
        # Section 5 display order:
        # 1. Writer in a hub room (if a line of its chat was read, or it has a hub list).
        room_ok = bool(
            self._room_fleet_key and self._room_fleet_key not in self._blocked_room_keys
        )
        if room_ok and self._room_is_writer:
            st_room = self._fleets.get(self._room_fleet_key)
            if st_room is not None and (
                st_room.first_read_ts is not None
                or bool(st_room.own_lines)
                or st_room.has_hub_list
            ):
                return self._room_fleet_key
        # 2. Pinned fleet log's fleet (only when visible; else fall through to rule 3).
        if self._pinned_fleet_key is not None:
            st = self._fleets.get(self._pinned_fleet_key)
            if st is not None and not (st.hidden and not st.has_hub_list):
                return self._pinned_fleet_key
        # 3. Room fleet fallback (viewer without chat log, or older/hidden pinned log).
        if room_ok:
            st_room = self._fleets.get(self._room_fleet_key)
            if st_room is not None and st_room.has_hub_list:
                return self._room_fleet_key
        # Legacy fallback when no fleet channel ID was ever pinned.
        if self._pinned_fleet_key is None:
            st_def = self._fleets.get(_DEFAULT_FLEET_KEY)
            if st_def is not None and not (st_def.hidden and not st_def.has_hub_list):
                return _DEFAULT_FLEET_KEY
        return None

    def active_fleet_key(self) -> str | None:
        """Return the fleet key currently selected for display, or None."""
        with self._lock:
            return self._active_key_locked()

    def _resolve_target_key_locked(self, fleet_id: str | int | None) -> str | None:
        if fleet_id is not None:
            return canonical_fleet_key(fleet_id)
        return self._active_key_locked()

    def _visible_comb_locked(self, fleet_id: str | int | None = None) -> dict[str, tuple[str, int]]:
        if fleet_id is None and self._screen_hidden:
            active_k = self._active_key_locked()
            st = self._fleets.get(active_k) if active_k else None
            if st is None or not st.has_hub_list:
                return {}
        key = self._resolve_target_key_locked(fleet_id)
        if not key:
            return {}
        st = self._fleets.get(key)
        if st is None or (st.hidden and not st.has_hub_list):
            return {}
        return _combined_map(st)

    def _mark_dirty_locked(self) -> None:
        self._dirty = True
        if self._state_path:
            self._schedule_save_locked()

    def _record_ts_locked(self, st: FleetLinksState, t: int) -> bool:
        """Update first_read_ts and last; return True if either changed."""
        changed = False
        if st.first_read_ts is None or t < st.first_read_ts:
            st.first_read_ts = t
            changed = True
        if t > st.last:
            st.last = t
            changed = True
        return changed

    # ── Public ChargeTracker-compatible + L1 API ───────────────────────────

    def observe_line(
        self,
        channel_id: str | int | None,
        timestamp: datetime | int | float | None,
        *,
        is_writer: bool = True,  # kept for L2 symmetry
    ) -> None:
        """Record a non-link fleet line's timestamp into first_read_ts and last."""
        _ = is_writer
        fk = canonical_fleet_key(channel_id)
        t = eve_ts_seconds(timestamp)
        if fk is None or t is None:
            return
        with self._lock:
            st = self._get_or_create_locked(fk, touch_wall=False)
            if self._record_ts_locked(st, t):
                st.updated_wall = float(self._clock_wall())
                self._prune_fleets_locked(keep_key=fk)
                self._mark_dirty_locked()

    def record(
        self,
        sender: str,
        message: str,
        *,
        timestamp: datetime | int | float | None = None,
        channel_id: str | int | None = None,
        live: bool = True,
        is_writer: bool = True,
    ) -> bool:
        """Parse a fleet-chat line; update own line and (if writer) stored list.

        Returns True iff the visible combined list changed.
        """
        t_parsed = eve_ts_seconds(timestamp)
        raw_sender = str(sender or "").strip()
        charges = parse_charges(message) if raw_sender else set()

        with self._lock:
            fk = canonical_fleet_key(channel_id) if channel_id is not None else None
            if fk is None:
                fk = self._pinned_fleet_key or _DEFAULT_FLEET_KEY
            if not charges and t_parsed is None:
                return False

            before_vis = self._visible_comb_locked()
            st = self._get_or_create_locked(fk, touch_wall=bool(charges))

            prev_last = st.last
            persisted_changed = False
            if t_parsed is not None:
                t = t_parsed
                if self._record_ts_locked(st, t):
                    persisted_changed = True
            else:
                # Legacy caller with no chat-log timestamp: avoid PC clock.
                k_legacy = raw_sender.casefold()
                mask_legacy = charges_to_mask(charges)
                if live and st.pilots.get(k_legacy) == (raw_sender, mask_legacy):
                    st.hidden = False
                    self._screen_hidden = False
                    after_vis = self._visible_comb_locked()
                    return after_vis != before_vis
                t = max(st.last, st.upto) + (1 if live else 0)
                if self._record_ts_locked(st, t):
                    persisted_changed = True

            if live and t >= prev_last:
                st.hidden = False
                self._screen_hidden = False

            if not charges:
                if persisted_changed:
                    st.updated_wall = float(self._clock_wall())
                    self._prune_fleets_locked(keep_key=fk)
                    self._mark_dirty_locked()
                after_vis = self._visible_comb_locked()
                return after_vis != before_vis

            mask = charges_to_mask(charges)
            k = raw_sender.casefold()
            prev_own = st.own_lines.get(k)
            is_dup = prev_own is not None and prev_own[2] == t and prev_own[1] == mask
            is_new = bool(live and not is_dup and t >= prev_last)

            if prev_own is None or t > prev_own[2] or (t == prev_own[2] and (prev_own[0], prev_own[1]) != (raw_sender, mask)):
                st.own_lines[k] = (raw_sender, mask, t)
                persisted_changed = True

            if is_writer:
                if is_new:
                    _prepare_writer_mutation(st)
                    if st.pilots.get(k) != (raw_sender, mask):
                        st.pilots[k] = (raw_sender, mask)
                        persisted_changed = True
                    if t > st.upto:
                        st.upto = t
                        persisted_changed = True
                    st.missing_since.pop(k, None)
                elif t > st.upto:
                    _prepare_writer_mutation(st)
                    if st.pilots.get(k) != (raw_sender, mask):
                        st.pilots[k] = (raw_sender, mask)
                        persisted_changed = True
                    if t > st.upto:
                        st.upto = t
                        persisted_changed = True
                    st.missing_since.pop(k, None)

            if persisted_changed:
                st.updated_wall = float(self._clock_wall())
                self._prune_fleets_locked(keep_key=fk)
                self._mark_dirty_locked()

            after_vis = self._visible_comb_locked()
            return after_vis != before_vis

    def remove_pilot(
        self,
        sender: str,
        *,
        fleet_id: str | int | None = None,
        is_writer: bool = True,
    ) -> bool:
        """Remove a pilot from the active (or given) fleet's list."""
        k = str(sender or "").strip().casefold()
        if not k or not is_writer:
            return False
        with self._lock:
            key = self._resolve_target_key_locked(fleet_id)
            if not key:
                return False
            st = self._fleets.get(key)
            if st is None:
                return False
            comb = _combined_map(st)
            if k not in comb:
                return False
            _prepare_writer_mutation(st)
            st.pilots.pop(k, None)
            new_upto = max(st.upto, st.last + REMOVAL_UPTO_PAD_S)
            st.upto = new_upto
            st.open_removals[k] = new_upto
            st.missing_since.pop(k, None)
            st.updated_wall = float(self._clock_wall())
            self._prune_fleets_locked(keep_key=key)
            self._mark_dirty_locked()
            return True

    def clear(
        self,
        fleet_id: str | int | None = None,
        *,
        is_writer: bool = True,
    ) -> None:
        """Explicit user reset (↻): empty list, since=0, upto=last+5."""
        if not is_writer:
            return
        with self._lock:
            key = self._resolve_target_key_locked(fleet_id) or self._pinned_fleet_key
            if not key:
                return
            st = self._fleets.get(key)
            if st is None:
                return
            _prepare_writer_mutation(st)
            st.pilots.clear()
            st.since = 0
            new_upto = max(st.upto, st.last + REMOVAL_UPTO_PAD_S)
            st.upto = new_upto
            st.open_removals["*"] = new_upto
            st.missing_since.clear()
            st.updated_wall = float(self._clock_wall())
            self._prune_fleets_locked(keep_key=key)
            self._mark_dirty_locked()

    def hide(self, fleet_id: str | int | None = None) -> bool:
        """Hide links on screen without deleting or writing to disk."""
        with self._lock:
            before_vis = self._visible_comb_locked()
            if fleet_id is None:
                key = self._active_key_locked()
                if key is not None:
                    st = self._fleets.get(key)
                    if st is not None and st.has_hub_list:
                        return False
                    if st is not None:
                        st.hidden = True
                self._screen_hidden = True
            else:
                key = canonical_fleet_key(fleet_id)
                st = self._fleets.get(key) if key else None
                if st is None or st.has_hub_list:
                    return False
                st.hidden = True
            after_vis = self._visible_comb_locked()
            return after_vis != before_vis

    def unhide(self, fleet_id: str | int | None) -> bool:
        """Show a fleet's stored list again (in-memory only; never writes disk)."""
        key = canonical_fleet_key(fleet_id)
        if not key:
            return False
        with self._lock:
            before_vis = self._visible_comb_locked()
            self._screen_hidden = False
            st = self._fleets.get(key)
            if st is not None:
                st.hidden = False
            after_vis = self._visible_comb_locked()
            return after_vis != before_vis

    def set_pinned_fleet(self, channel_id: str | int | None) -> bool:
        """Select the fleet of the tracked character's newest fleet chat log."""
        new_key = canonical_fleet_key(channel_id)
        with self._lock:
            before_vis = self._visible_comb_locked()
            if new_key != self._pinned_fleet_key:
                self._pinned_fleet_key = new_key
            after_vis = self._visible_comb_locked()
            return after_vis != before_vis

    def pinned_fleet_key(self) -> str | None:
        """Return the canonical fleet key currently pinned from chat logs, or None."""
        with self._lock:
            return self._pinned_fleet_key

    def set_room_fleet(self, fleet_id: str | int | None, *, is_writer: bool = False) -> bool:
        """Select the active hub room's fleet and whether this FCTool writes it."""
        new_key = canonical_fleet_key(fleet_id)
        with self._lock:
            before_vis = self._visible_comb_locked()
            prev_key = self._room_fleet_key
            if prev_key is not None and prev_key != new_key:
                prev_st = self._fleets.get(prev_key)
                if prev_st is not None:
                    prev_st.has_hub_list = False
            self._room_fleet_key = new_key
            self._room_is_writer = bool(new_key and is_writer)
            after_vis = self._visible_comb_locked()
            return after_vis != before_vis

    def set_room_fleet_blocked(self, fleet_id: str | int | None, blocked: bool) -> bool:
        """Hide/disable hub room list display when chat channel ID != ESI fleet ID."""
        key = canonical_fleet_key(fleet_id)
        if not key:
            return False
        with self._lock:
            before_vis = self._visible_comb_locked()
            if blocked:
                self._blocked_room_keys.add(key)
            else:
                self._blocked_room_keys.discard(key)
            after_vis = self._visible_comb_locked()
            return after_vis != before_vis

    @staticmethod
    def _sync_state_dict_locked(st: FleetLinksState | None, rid: str) -> dict[str, Any]:
        if st is None:
            return {
                "exists": False,
                "has_chat_read": False,
                "log_read_pending": False,
                "has_hub_list": False,
                "synced_tag": "",
                "room_id": "",
                "open_removals": {},
                "combined_pilots": [],
                "since": 0,
                "upto": 0,
                "last": 0,
            }
        comb = _combined_map(st)
        pilots = sorted(
            [[n, int(m)] for n, m in comb.values()],
            key=lambda r: (r[0].casefold(), r[0]),
        )
        max_own = max((t for _n, _m, t in st.own_lines.values()), default=0)
        if st.since is not None:
            eff_since = max(0, int(st.since))
        elif st.first_read_ts is not None:
            eff_since = max(0, int(st.first_read_ts))
        else:
            eff_since = 0
        eff_upto = max(eff_since, int(st.upto), int(max_own))
        return {
            "exists": True,
            "has_chat_read": bool(st.first_read_ts is not None or st.own_lines),
            "log_read_pending": bool(not st.log_read_done and st.log_read_attempts_left > 0),
            "has_hub_list": bool(st.has_hub_list),
            "synced_tag": st.synced_tag if (rid and st.room_id == rid) else "",
            "room_id": st.room_id,
            "open_removals": dict(st.open_removals),
            "combined_pilots": pilots,
            "since": eff_since,
            "upto": eff_upto,
            "last": int(st.last),
        }

    def get_sync_state(self, fleet_id: str | int | None, room_id: str) -> dict[str, Any]:
        """Return a lock-safe snapshot of one fleet's sync inputs for LinksSyncController."""
        key = canonical_fleet_key(fleet_id)
        rid = str(room_id or "")
        if not key:
            return self._sync_state_dict_locked(None, rid)
        with self._lock:
            return self._sync_state_dict_locked(self._fleets.get(key), rid)

    def prepare_send_state(self, fleet_id: str | int | None, room_id: str) -> dict[str, Any]:
        """Run section-4 writer preamble and return sync state for an outgoing POST."""
        key = canonical_fleet_key(fleet_id)
        rid = str(room_id or "")
        if not key:
            return self._sync_state_dict_locked(None, rid)
        with self._lock:
            st = self._fleets.get(key)
            if st is None:
                return self._sync_state_dict_locked(None, rid)
            before = (dict(st.pilots), st.since, st.upto)
            _prepare_writer_mutation(st)
            if (st.pilots, st.since, st.upto) != before:
                st.updated_wall = float(self._clock_wall())
                self._prune_fleets_locked(keep_key=key)
                self._mark_dirty_locked()
            return self._sync_state_dict_locked(st, rid)

    def mark_sent(
        self,
        fleet_id: str | int | None,
        *,
        room_id: str,
        tag: str,
        sent_open_removals: dict[str, int] | None = None,
    ) -> None:
        """Record a confirmed POST /links (HTTP 200)."""
        key = canonical_fleet_key(fleet_id)
        if not key:
            return
        with self._lock:
            st = self._get_or_create_locked(key, touch_wall=False)
            st.room_id = str(room_id or "")
            st.synced_tag = str(tag or "")
            st.has_hub_list = True
            if sent_open_removals:
                for rk, rv in sent_open_removals.items():
                    if st.open_removals.get(rk) == rv:
                        st.open_removals.pop(rk, None)
            st.updated_wall = float(self._clock_wall())
            self._prune_fleets_locked(keep_key=key)
            self._mark_dirty_locked()

    def confirm_hub_list(
        self,
        fleet_id: str | int | None,
        *,
        room_id: str,
        tag: str,
    ) -> bool:
        """Mark a persisted synced list confirmed when hub snapshot tag matches.

        In-memory only (no disk write). Keeps L1 M1 intact when no hub confirms
        the exact (room_id, tag) pair.
        """
        key = canonical_fleet_key(fleet_id)
        rid = str(room_id or "")
        t = str(tag or "").strip()
        if not key or not rid or not t:
            return False
        with self._lock:
            before_vis = self._visible_comb_locked()
            st = self._fleets.get(key)
            if st is None or st.room_id != rid or st.synced_tag != t:
                return False
            st.has_hub_list = True
            if key not in self._blocked_room_keys:
                st.hidden = False
                self._screen_hidden = False
            after_vis = self._visible_comb_locked()
            return after_vis != before_vis

    def clear_hub_list_empty(self, fleet_id: str | int | None, *, room_id: str) -> None:
        """Record that the hub currently has no list for this room (tag == '')."""
        key = canonical_fleet_key(fleet_id)
        if not key:
            return
        with self._lock:
            st = self._fleets.get(key)
            if st is None:
                return
            changed = (st.room_id != str(room_id or "") or st.synced_tag != "")
            st.room_id = str(room_id or "")
            st.synced_tag = ""
            st.has_hub_list = False
            if changed:
                st.updated_wall = float(self._clock_wall())
                self._prune_fleets_locked(keep_key=key)
                self._mark_dirty_locked()

    def take_over_hub_list(
        self,
        fleet_id: str | int | None,
        *,
        room_id: str,
        tag: str,
        since: int,
        upto: int,
        pilots: list[Any],
        is_writer: bool,
    ) -> bool:
        """Replace stored list with fetched hub list (preserving own lines per section 4).

        When ``is_writer`` is True, re-applies open removals unless the pilot has a
        newer own line (``own_t > rem_ts``). Returns True iff visible list changed.
        """
        key = canonical_fleet_key(fleet_id)
        if not key:
            return False
        new_pilots: dict[str, tuple[str, int]] = {}
        for row in pilots or ():
            if isinstance(row, (list, tuple)) and len(row) == 2 and isinstance(row[0], str):
                nm = row[0].strip()
                m = row[1]
                if nm and isinstance(m, int) and not isinstance(m, bool) and 1 <= m <= 65535:
                    new_pilots[nm.casefold()] = (nm, m)
        with self._lock:
            before_vis = self._visible_comb_locked()
            st = self._get_or_create_locked(key, touch_wall=True)
            st.pilots = new_pilots
            st.since = max(0, int(since))
            st.upto = max(st.since, int(upto))
            if st.upto > st.last:
                st.last = st.upto
            st.room_id = str(room_id or "")
            st.synced_tag = str(tag or "")
            st.has_hub_list = True
            if key not in self._blocked_room_keys:
                st.hidden = False
                self._screen_hidden = False

            if is_writer:
                _prepare_writer_mutation(st)
            if is_writer and st.open_removals:
                reset_ts = st.open_removals.get("*")
                if reset_ts is not None:
                    st.pilots.clear()
                    st.since = 0
                    if reset_ts > st.upto:
                        st.upto = reset_ts
                    # Preserve own lines strictly newer than the open reset.
                    for ok, (oname, omask, ot) in st.own_lines.items():
                        if ot > reset_ts:
                            st.pilots[ok] = (oname, omask)
                            if ot > st.upto:
                                st.upto = ot
                for pk in [k for k in list(st.open_removals) if k != "*"]:
                    rem_ts = st.open_removals[pk]
                    own = st.own_lines.get(pk)
                    if own is not None and own[2] > rem_ts:
                        st.open_removals.pop(pk, None)
                    else:
                        st.pilots.pop(pk, None)
                        if rem_ts > st.upto:
                            st.upto = rem_ts
            elif not is_writer and st.open_removals:
                st.open_removals.clear()

            st.updated_wall = float(self._clock_wall())
            self._prune_fleets_locked(keep_key=key)
            self._mark_dirty_locked()
            after_vis = self._visible_comb_locked()
            return after_vis != before_vis

    def on_lost_writer(self, fleet_id: str | int | None) -> bool:
        """Drop open removals and forget synced_tag when no longer room writer."""
        key = canonical_fleet_key(fleet_id)
        with self._lock:
            before_vis = self._visible_comb_locked()
            if key and self._room_fleet_key == key:
                self._room_is_writer = False
            if key:
                st = self._fleets.get(key)
                if st is not None:
                    changed = bool(st.open_removals or st.synced_tag)
                    st.open_removals.clear()
                    st.synced_tag = ""
                    if changed:
                        st.updated_wall = float(self._clock_wall())
                        self._prune_fleets_locked(keep_key=key)
                        self._mark_dirty_locked()
            after_vis = self._visible_comb_locked()
            return after_vis != before_vis

    def viewer_reset(self, fleet_id: str | int | None = None) -> bool:
        """Viewer reset (↻): drop own lines and synced_tag so next fetch reloads FC list."""
        with self._lock:
            before_vis = self._visible_comb_locked()
            key = canonical_fleet_key(fleet_id) if fleet_id is not None else self._active_key_locked()
            if key:
                st = self._fleets.get(key)
                if st is not None:
                    st.own_lines.clear()
                    st.pilots.clear()
                    st.since = None
                    st.upto = 0
                    st.synced_tag = ""
                    st.open_removals.clear()
                    st.updated_wall = float(self._clock_wall())
                    self._prune_fleets_locked(keep_key=key)
                    self._mark_dirty_locked()
            after_vis = self._visible_comb_locked()
            return after_vis != before_vis

    def is_log_read_pending(self, channel_id: str | int | None) -> bool:
        """True while the fleet's initial session log read has not finished."""
        fk = canonical_fleet_key(channel_id)
        if not fk:
            return False
        with self._lock:
            st = self._fleets.get(fk)
            if st is None:
                return True
            return not st.log_read_done and st.log_read_attempts_left > 0

    def set_tracked_character(self, tracked_char: str | None) -> bool:
        """Reset session-log read state when the tracked character changes."""
        norm = (tracked_char or "").strip().casefold()
        with self._lock:
            if self._tracked_char_cf is None:
                self._tracked_char_cf = norm
                return False
            if norm == self._tracked_char_cf:
                return False
            self._tracked_char_cf = norm
            for st in self._fleets.values():
                st.log_read_done = False
                st.log_read_attempts_left = LOG_READ_ATTEMPTS
                st.read_retry_after_mono = 0.0
            return True

    def snapshot(self, fleet_id: str | int | None = None) -> list[tuple[str, set[tuple[str, str]]]]:
        with self._lock:
            return _snapshot_from_map(self._visible_comb_locked(fleet_id))

    def coverage(self, fleet_id: str | int | None = None) -> dict[str, CoverageStatus]:
        with self._lock:
            return _coverage_from_map(self._visible_comb_locked(fleet_id))

    def reconcile_fleet_members(
        self,
        fleet_id: int | str | None,
        members: Iterable[dict[str, Any]] | None,
        *,
        now_mono: float | None = None,
        is_writer: bool = True,
    ) -> list[str]:
        """Expire pilots absent from boss member lists of the SAME fleet for >= 180 s.

        If ANY member name is missing, bare numeric, or equals its character_id,
        returns [] immediately without starting or advancing any timer.
        """
        if not is_writer or not members:
            return []
        key = canonical_fleet_key(fleet_id)
        if not key:
            return []

        present_cf: set[str] = set()
        for m in members:
            nm = _normalize_member_name(m)
            if nm is None:
                return []
            present_cf.add(nm.casefold())
        if not present_cf:
            return []

        now = float(self._clock_mono()) if now_mono is None else float(now_mono)
        removed: list[str] = []
        with self._lock:
            st = self._fleets.get(key)
            if st is None:
                return []
            comb = _combined_map(st)
            if not comb:
                st.missing_since.clear()
                return []
            # Drop timers for pilots no longer in the combined list.
            for mk in [mk for mk in st.missing_since if mk not in comb]:
                st.missing_since.pop(mk, None)
            to_remove: list[tuple[str, str]] = []
            for k, (display_name, _mask) in comb.items():
                if k in present_cf:
                    st.missing_since.pop(k, None)
                    continue
                first_missing = st.missing_since.setdefault(k, now)
                if (now - first_missing) >= LEAVER_GRACE_S:
                    to_remove.append((k, display_name))
            if to_remove:
                _prepare_writer_mutation(st)
                new_upto = max(st.upto, st.last + REMOVAL_UPTO_PAD_S)
                for k, display_name in to_remove:
                    st.pilots.pop(k, None)
                    st.open_removals[k] = new_upto
                    st.missing_since.pop(k, None)
                    removed.append(display_name)
                st.upto = new_upto
                st.updated_wall = float(self._clock_wall())
                self._prune_fleets_locked(keep_key=key)
                self._mark_dirty_locked()
        return removed

    def read_session_log_if_needed(
        self,
        channel_id: str | int | None,
        find_or_path: str | Callable[[], str | None] | None,
        *,
        read_fn: Callable[[str], list[Any]] | None = None,
        is_writer: bool = True,
    ) -> bool:
        """Read a fleet's session log once from byte 0 before live lines count.

        Worker-thread only. Holds ``_io_lock`` during file I/O, never ``_lock``.
        Retries up to LOG_READ_ATTEMPTS (spaced by LOG_READ_BACKOFF_S) on OSError
        or missing log without marking done or setting since.
        """
        fk = canonical_fleet_key(channel_id)
        if not fk:
            return False
        with self._io_lock:
            with self._lock:
                st = self._get_or_create_locked(fk, touch_wall=False)
                if st.log_read_done or st.log_read_attempts_left <= 0:
                    return False
                now_m = float(self._clock_mono())
                if st.read_retry_after_mono > 0.0 and now_m < st.read_retry_after_mono:
                    return False
                before_vis = self._visible_comb_locked()

            try:
                filepath = find_or_path() if callable(find_or_path) else find_or_path
                if not filepath:
                    with self._lock:
                        st = self._get_or_create_locked(fk, touch_wall=False)
                        st.log_read_attempts_left = max(0, st.log_read_attempts_left - 1)
                        st.read_retry_after_mono = float(self._clock_mono()) + LOG_READ_BACKOFF_S
                    return False
                if read_fn is None:
                    import chat_monitor
                    messages = chat_monitor.read_full_session(filepath)
                else:
                    messages = read_fn(filepath)
            except OSError:
                log.warning("[Links] Failed reading session log for %s", fk, exc_info=True)
                with self._lock:
                    st = self._get_or_create_locked(fk, touch_wall=False)
                    st.log_read_attempts_left = max(0, st.log_read_attempts_left - 1)
                    st.read_retry_after_mono = float(self._clock_mono()) + LOG_READ_BACKOFF_S
                return False

            # Process in chronological order (stable sort preserves line order on ties).
            # Apply each line with is_writer=False so a pending future own_line cannot
            # bump upto mid-batch and drop older posts in this same log.
            ordered = sorted(
                enumerate(messages or ()),
                key=lambda item: (eve_ts_seconds(getattr(item[1], "timestamp", None)) or 0, item[0]),
            )
            touched_keys: set[str] = {fk}
            for _idx, msg in ordered:
                msg_cid = getattr(msg, "channel_id", None) or fk
                mk = canonical_fleet_key(msg_cid)
                if mk:
                    touched_keys.add(mk)
                self.record(
                    getattr(msg, "sender", ""),
                    getattr(msg, "message", ""),
                    timestamp=getattr(msg, "timestamp", None),
                    channel_id=msg_cid,
                    live=False,
                    is_writer=False,
                )

            with self._lock:
                if is_writer:
                    for tk in touched_keys:
                        st_t = self._fleets.get(tk)
                        if st_t is None:
                            continue
                        comb = _combined_map(st_t)
                        max_own = max((t for _n, _m, t in st_t.own_lines.values()), default=0)
                        if comb != st_t.pilots or max_own > st_t.upto:
                            old_upto = st_t.upto
                            _prepare_writer_mutation(st_t)
                            for ok, (_on, _om, ot) in st_t.own_lines.items():
                                if ot > old_upto:
                                    st_t.missing_since.pop(ok, None)
                            st_t.updated_wall = float(self._clock_wall())
                            self._prune_fleets_locked(keep_key=tk)
                            self._mark_dirty_locked()
                st = self._get_or_create_locked(fk, touch_wall=False)
                st.log_read_done = True
                st.log_read_attempts_left = 0
                st.read_retry_after_mono = 0.0
                after_vis = self._visible_comb_locked()
                return after_vis != before_vis

    def log_fleet_id_match_once(
        self,
        esi_fleet_id: int | str | None,
        chat_channel_id: str | int | None,
    ) -> None:
        """Log once per ESI fleet whether its ID matches the chat channel number."""
        esi_id = parse_fleet_channel_id(esi_fleet_id)
        chan_id = parse_fleet_channel_id(chat_channel_id)
        if esi_id is None or chan_id is None:
            return
        matched = (esi_id == chan_id)
        with self._lock:
            if matched:
                if esi_id in self._matched_fleet_logged:
                    return
                self._matched_fleet_logged.add(esi_id)
            else:
                if esi_id in self._matched_fleet_logged or esi_id in self._mismatch_fleet_logged:
                    return
                self._mismatch_fleet_logged.add(esi_id)
        log.info(
            "[Links] fleet_id_match=%s (esi_fleet_id=%s, chat_channel_id=%s)",
            matched,
            esi_id,
            chan_id,
        )

    # ── Persistence ────────────────────────────────────────────────────────

    def _serialize_locked(self) -> dict[str, Any]:
        fleets_out: dict[str, dict[str, Any]] = {}
        for k, st in self._fleets.items():
            if k == _DEFAULT_FLEET_KEY and not st.pilots and not st.own_lines and st.since is None:
                continue
            fleets_out[k] = {
                "fleet_id": st.fleet_id,
                "pilots": [[n, int(m)] for n, m in st.pilots.values()],
                "own_lines": [[n, int(m), int(t)] for n, m, t in st.own_lines.values()],
                "since": st.since,
                "upto": int(st.upto),
                "last": int(st.last),
                "first_read_ts": st.first_read_ts,
                "room_id": st.room_id,
                "synced_tag": st.synced_tag,
                "open_removals": {str(rk): int(rv) for rk, rv in st.open_removals.items()},
                "updated_wall": float(st.updated_wall),
            }
        return {"version": STATE_VERSION, "fleets": fleets_out}

    def _load_state(self) -> None:
        if not self._state_path or not os.path.isfile(self._state_path):
            return
        try:
            import json
            raw_bytes = read_bytes_retrying(self._state_path)
            raw = json.loads(decode_bom_text(raw_bytes))
        except Exception:
            log.warning("[Links] Ignoring unreadable state file %s", self._state_path, exc_info=True)
            return
        if not isinstance(raw, dict) or raw.get("version") != STATE_VERSION:
            return
        raw_fleets = raw.get("fleets")
        if not isinstance(raw_fleets, dict):
            return

        now = float(self._clock_wall())
        loaded: dict[str, FleetLinksState] = {}
        for fk, entry in raw_fleets.items():
            if not isinstance(fk, str) or not isinstance(entry, dict):
                continue
            try:
                updated_wall = float(entry.get("updated_wall", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if updated_wall > 0.0 and (now - updated_wall) > self._ttl_s:
                continue
            pilots: dict[str, tuple[str, int]] = {}
            for row in entry.get("pilots") or ():
                if isinstance(row, list) and len(row) == 2 and isinstance(row[0], str):
                    nm = row[0].strip()
                    m = row[1]
                    if nm and isinstance(m, int) and not isinstance(m, bool) and 0 < m <= 65535:
                        pilots[nm.casefold()] = (nm, m)
            own_lines: dict[str, tuple[str, int, int]] = {}
            for row in entry.get("own_lines") or ():
                if isinstance(row, list) and len(row) == 3 and isinstance(row[0], str):
                    nm, m, t = row[0].strip(), row[1], row[2]
                    if (
                        nm
                        and isinstance(m, int) and not isinstance(m, bool) and 0 < m <= 65535
                        and isinstance(t, int) and not isinstance(t, bool) and t >= 0
                    ):
                        own_lines[nm.casefold()] = (nm, m, t)
            raw_since = entry.get("since")
            since = raw_since if isinstance(raw_since, int) and not isinstance(raw_since, bool) and raw_since >= 0 else None
            raw_upto = entry.get("upto", 0)
            upto = raw_upto if isinstance(raw_upto, int) and not isinstance(raw_upto, bool) and raw_upto >= 0 else 0
            raw_last = entry.get("last", 0)
            last = raw_last if isinstance(raw_last, int) and not isinstance(raw_last, bool) and raw_last >= 0 else 0
            raw_first = entry.get("first_read_ts")
            first_read_ts = raw_first if isinstance(raw_first, int) and not isinstance(raw_first, bool) and raw_first >= 0 else None
            open_rem: dict[str, int] = {}
            if isinstance(entry.get("open_removals"), dict):
                for rk, rv in entry["open_removals"].items():
                    if isinstance(rk, str) and isinstance(rv, int) and not isinstance(rv, bool) and rv >= 0:
                        open_rem[rk] = rv
            loaded[fk] = FleetLinksState(
                fleet_key=fk,
                fleet_id=parse_fleet_channel_id(entry.get("fleet_id") or fk),
                pilots=pilots,
                own_lines=own_lines,
                since=since,
                upto=upto,
                last=last,
                first_read_ts=first_read_ts,
                room_id=str(entry.get("room_id") or ""),
                synced_tag=str(entry.get("synced_tag") or ""),
                open_removals=open_rem,
                updated_wall=updated_wall,
            )

        with self._lock:
            self._fleets = loaded
            self._prune_fleets_locked()

    def _schedule_save_locked(self) -> None:
        if self._save_timer is not None:
            return
        timer = threading.Timer(self._save_debounce_s, self._save_worker)
        timer.daemon = True
        self._save_timer = timer
        timer.start()

    def _save_worker(self) -> None:
        with self._lock:
            self._save_timer = None
            if not self._dirty:
                return
            payload = self._serialize_locked()
            self._dirty = False
        self._write_payload(payload)

    def _write_payload(self, payload: dict[str, Any]) -> None:
        if not self._state_path:
            return
        with self._io_lock:
            try:
                parent = os.path.dirname(self._state_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                atomic_write_json(self._state_path, payload)
                self._save_error_logged = False
            except Exception:
                if not self._save_error_logged:
                    self._save_error_logged = True
                    log.warning("[Links] Failed writing %s", self._state_path, exc_info=True)
                with self._lock:
                    self._dirty = True

    def flush(self) -> None:
        """Cancel any pending timer and write synchronously iff dirty."""
        with self._lock:
            timer = self._save_timer
            self._save_timer = None
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
            if not self._dirty or not self._state_path:
                return
            payload = self._serialize_locked()
            self._dirty = False
        self._write_payload(payload)
