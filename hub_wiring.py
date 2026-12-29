"""FCTool FC-side Hub integration mixin (``HubWiringMixin``).

Inherited by ``FCToolGUI`` as its 6th base class. Never imports ``fc_gui``.
Follows ``overview_scan_wiring.py``'s config rule: ``config["hub"]`` is NOT
seeded into ``default_config.DEFAULT_CONFIG`` (whose top-level key set is
pinned by release gates); it is read through ``self.config`` per call and
normalized per key here.
"""
from __future__ import annotations

import hashlib
import heapq
import itertools
import json
import logging
import math
import os
import queue
import re
import secrets
import threading
import time
import tkinter as tk
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import app_path
import cofc_link
import dpapi_helper
import fast_calls
import fc_toast_helper
import fleet_commands
import fleet_controls_ui
import fleet_view_wiring
import hotkey_service
import hub_client
import hub_protocol
import hub_toasts
import intel_episodes as ie
import intel_stream
import links_ledger
import links_sync
import member_link
import role_cap
import role_presets
import role_signup
import ui_helpers
from ui_theme import (
    BG_DARK,
    BG_ENTRY,
    BG_PANEL,
    FG_ACCENT,
    FG_DIM,
    FG_GREEN,
    FG_ORANGE,
    FG_RED,
    FG_TEXT,
    FG_WHITE,
    FG_YELLOW,
)

log = logging.getLogger(__name__)

CONFIG_KEY = "hub"
HUB_EPISODES_FILE = "hub_episodes.json"
MAX_HUB_EPISODES = 15
_HUB_EPISODES_SAVE_MS = 2000        # what happens within it is one write
_LOOKUP_GATHER_S = 0.3              # the captures of one reconnect arrive within it
_MAX_SAVED_FC_CODES = 25
_NON_BOSS_ROSTER_MSG = (
    "Only the fleet boss can send the fleet list. "
    "Take boss, or ask the boss to run FCTool."
)
_BOSS_HANDOFF_ROSTER_MSG = "Taking over the fleet list, about 1 minute."
_CLOSED_BY_HAND_MSG = (
    "This fleet's room was closed. Click Start / Join to open a new one."
)
_MOTD_EMBED_INTERVAL_S = 60.0
_FLEET_LOG_NUDGE_WINDOW_S = 120.0
_FLEET_LOG_STARTUP_MAX_AGE_S = 6 * 3600.0
_FLEET_LOG_WATCH_MS = 4000
_FLEET_LOG_RESCAN_BACKSTOP_S = 60.0
_MAX_FLEET_LOG_READS_PER_SCAN = 16
_UNREACHABLE_RETRY_MS = 30000
_UNREACHABLE_RETRY_S = 30.0
_MOTD_TAG_RE = re.compile(r"<[^>]*>")
_MOTD_EMPTY_TAG_RE = re.compile(
    r"<(?P<tag>[a-zA-Z]+)(?:=[^>]*)?>\s*</(?P=tag)>", re.IGNORECASE
)
_MOTD_BR_SPLIT_RE = re.compile(r"(<br\s*/?>)", re.IGNORECASE)


def _prune_empty_inline_tags(markup: str) -> str:
    cur = markup
    while True:
        nxt = _MOTD_EMPTY_TAG_RE.sub("", cur)
        if nxt == cur:
            return cur
        cur = nxt
_CROCKFORD_BODY = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
_TRAILING_COLOR_CLOSE_RE = re.compile(r"(</color>)(\s*)$", re.IGNORECASE)


def _is_standalone_member_code(text: str, prefix: str = "MC") -> bool:
    """Return True iff *text* is solely a member code matching ``prefix`` or ``MC``."""
    clean = str(text or "").strip()
    if not clean:
        return False
    p = "".join(ch for ch in str(prefix or "MC").strip().upper() if ch.isascii() and ch.isalnum())[:8] or "MC"
    prefixes = {p, hub_protocol.DEFAULT_MOTD_PREFIX}
    pat = r"^(?:" + "|".join(re.escape(px) for px in sorted(prefixes)) + r")[" + _CROCKFORD_BODY + r"]{6}$"
    return bool(re.match(pat, clean))


def embed_hub_code_in_motd(existing_motd: str, code: str, prefix: str = "MC") -> tuple[str, bool]:
    """Ensure member *code* appears as a standalone line in *existing_motd*.

    Returns ``(updated_motd, changed)``. Preserves colours, fit links, and all
    non-code lines verbatim. Replaces any standalone old code line matching
    *prefix* (or default ``MC``). Empty/whitespace/tags-only MOTDs become just
    ``code``.
    """
    target = str(code or "").strip().upper()
    if not target or not hub_protocol.is_valid_header_code(target):
        return (str(existing_motd or ""), False)
    raw = str(existing_motd or "")
    plain_all = _MOTD_TAG_RE.sub(" ", _MOTD_BR_SPLIT_RE.sub("\n", raw))
    visible_all = "".join(ch for ch in plain_all if not ch.isspace())
    if not visible_all:
        return (f" {target} ", True)

    token_re = re.compile(r"(?<![A-Za-z0-9])" + re.escape(target) + r"(?![A-Za-z0-9])", re.IGNORECASE)
    if token_re.search(plain_all):
        return (raw, False)

    parts = _MOTD_BR_SPLIT_RE.split(raw)
    replaced = False
    last_code_slot: tuple[int, int] | None = None
    split_sublines: list[list[str]] = []
    for i, part in enumerate(parts):
        if i % 2 == 1:
            split_sublines.append([part])
            continue
        subs = re.split(r"(\r?\n)", part)
        split_sublines.append(subs)
        for j, sub in enumerate(subs):
            if j % 2 == 1:
                continue
            plain_line = _MOTD_TAG_RE.sub("", sub).strip()
            if _is_standalone_member_code(plain_line, prefix=prefix):
                last_code_slot = (i, j)

    if last_code_slot is not None:
        si, sj = last_code_slot
        orig = split_sublines[si][sj]
        plain_line = _MOTD_TAG_RE.sub("", orig).strip()
        target_up = plain_line.upper()
        # Locate plain_line only outside <...> tags so hex color digits never match.
        rebuilt: list[str] = []
        plain_buf: list[str] = []
        plain_spans: list[tuple[int, int]] = []  # (plain_idx -> raw_idx)
        in_tag = False
        for idx_ch, ch in enumerate(orig):
            if ch == "<":
                in_tag = True
            elif ch == ">":
                in_tag = False
            elif not in_tag:
                plain_spans.append((len(plain_buf), idx_ch))
                plain_buf.append(ch)
        plain_full = "".join(plain_buf)
        ppos = plain_full.upper().find(target_up)
        if ppos >= 0 and (ppos + len(plain_line) - 1) < len(plain_spans):
            raw_start = plain_spans[ppos][1]
            raw_end = plain_spans[ppos + len(plain_line) - 1][1] + 1
            rebuilt.append(orig[:raw_start].rstrip(" "))
            rebuilt.append(f" {target} ")
            rebuilt.append(orig[raw_end:].lstrip(" "))
            split_sublines[si][sj] = "".join(rebuilt)
            replaced = True
    if replaced:
        out = "".join("".join(subs) for subs in split_sublines)
        return (out, out != raw)

    m_close = _TRAILING_COLOR_CLOSE_RE.search(raw)
    if m_close:
        idx = m_close.start()
        return (f"{raw[:idx]}<br> {target} {raw[idx:]}", True)
    return (f"{raw}<br> {target} ", True)


def strip_hub_code_from_motd(motd: str, prefix: str = "MC") -> str:
    """Remove standalone Hub member code lines (and one adjacent break) from *motd*."""
    raw = str(motd or "")
    if not raw:
        return ""
    parts = _MOTD_BR_SPLIT_RE.split(raw)
    tokens: list[tuple[str, str]] = []  # ("br"|"nl"|"txt", value)
    for i, part in enumerate(parts):
        if i % 2 == 1:
            tokens.append(("br", part))
            continue
        subs = re.split(r"(\r?\n)", part)
        for j, sub in enumerate(subs):
            if j % 2 == 1:
                tokens.append(("nl", sub))
            else:
                tokens.append(("txt", sub))

    keep = [True] * len(tokens)
    for idx, (kind, val) in enumerate(tokens):
        if kind != "txt":
            continue
        plain_line = _MOTD_TAG_RE.sub("", val).strip()
        if not _is_standalone_member_code(plain_line, prefix=prefix):
            continue
        tokens[idx] = ("txt", _prune_empty_inline_tags("".join(_MOTD_TAG_RE.findall(val))))
        if idx > 0 and tokens[idx - 1][0] in ("br", "nl") and keep[idx - 1]:
            keep[idx - 1] = False
        elif idx + 1 < len(tokens) and tokens[idx + 1][0] in ("br", "nl") and keep[idx + 1]:
            keep[idx + 1] = False
    return "".join(val for flag, (_kind, val) in zip(keep, tokens) if flag)
_HUB_INIT_LOCK = threading.Lock()
_lookup_no = itertools.count()      # two captures of one moment: first come, first served
DEFAULT_QUICK_TEXTS: tuple[str, ...] = ()
_MAX_QUICK_TEXTS = 12
DEFAULTS: dict[str, Any] = {
    "url": "",
    "fc_api_key": "",
    "motd_prefix": "MC",
    "auto_create_room": True,
    "auto_embed_motd": True,
    "cofc_auto_link": True,
    "toasts_enabled": False,
    "quick_texts": [],
    "saved_calls": [],
    "calls_hotkey": "",
    "enabled": None,
    "popped_out": False,
    "popout_geometry": "",
    "member_enabled": True,
    "member_disabled_chars": [],
    "fleet_controls": {"mode": "keys", "paused": False},
}


def _hub_is_cofc_token_room(room: Any) -> bool:
    """True when *room* authenticates with a co-FC invite or FC-list session."""
    return bool(
        isinstance(room, dict)
        and (room.get("is_cofc_secret", False) or room.get("is_cofc_session", False))
    )


def _count_conflicts(conflicts: Any) -> int:
    if not isinstance(conflicts, (list, tuple)):
        return 0
    seen: set[str] = set()
    for item in conflicts:
        if isinstance(item, dict):
            p = str(item.get("pilot") or "").strip()
        elif isinstance(item, str):
            p = item.strip()
        else:
            p = ""
        if p:
            seen.add(p.casefold())
    return len(seen)


def _parse_age_s(raw: Any) -> float | None:
    """Return finite non-negative float age in seconds, or ``None``."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        secs = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(secs) or secs < 0.0:
        return None
    return secs


def _fmt_intel_age(age_s: Any) -> str:
    """Return ``" (N min ago)"`` when *age_s* >= 60 s, else ``""``."""
    secs = _parse_age_s(age_s)
    if secs is None or secs < 60.0:
        return ""
    return f" ({int(secs // 60)} min ago)"


def _safe_nonneg_int(raw: Any, default: int = 0) -> int:
    """Return non-negative int, rejecting booleans and non-finite floats."""
    if raw is None or isinstance(raw, bool):
        return default
    try:
        if isinstance(raw, float) and not math.isfinite(raw):
            return default
        n = int(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    return n if n >= 0 else default


def _is_hub_unreachable_error(status: int, message: str) -> bool:
    """Return True for connection/timeout/5xx hub failures (not auth/config)."""
    st = int(status or 0)
    if 500 <= st <= 599:
        return True
    if st != 0:
        return False
    low = str(message or "").lower()
    for bad in (
        "https://",
        "not configured",
        "refused",
        "401",
        "403",
        "size limit",
        "invalid response",
    ):
        if bad in low:
            return False
    return True


def _enrich_fleet_members(members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Enrich raw ESI fleet member records with names and tackle flags."""
    try:
        from zkill_monitor import resolve_name
    except Exception:
        resolve_name = None
    try:
        from ship_classes import is_tackle
    except Exception:
        is_tackle = None
    enriched: list[dict[str, Any]] = []
    for m in members or ():
        char_id = m.get("character_id", 0)
        stid = m.get("ship_type_id", 0)
        sys_id = m.get("solar_system_id", 0)
        ship_name = resolve_name(stid, "type") if (stid and resolve_name) else ""
        if stid and not ship_name:
            try:
                import message_targets
                ship_name = message_targets.resolve_ship_name_offline(stid)
            except Exception:
                pass
        enriched.append({
            "character_id": char_id,
            "character_name": resolve_name(char_id, "character") if (char_id and resolve_name) else "",
            "ship_type_id": stid,
            "ship_name": ship_name,
            "solar_system_id": sys_id,
            "system_name": resolve_name(sys_id, "solar_system") if (sys_id and resolve_name) else "",
            "station_id": m.get("station_id"),
            "structure_id": m.get("structure_id"),
            "wing_id": m.get("wing_id"),
            "squad_id": m.get("squad_id"),
            "role": m.get("role", ""),
            "join_time": str(m.get("join_time") or "")[:40],
            "is_tackle": is_tackle(stid) if (stid and is_tackle) else False,
        })
    return enriched


def _hub_episode_from_wire(ep_data: dict[str, Any]) -> ie.Episode:
    """Convert a wire ``scout_episode`` dict into an ``intel_episodes.Episode``."""
    from hub_intel_reports import join_source
    scout = hub_protocol.sanitize_text(ep_data.get("scout"), 80) or "Scout"
    orig_source = hub_protocol.sanitize_text(ep_data.get("source"), 80)
    system = hub_protocol.sanitize_text(ep_data.get("system"), 80)
    now_ts = time.time()
    age_s = _parse_age_s(ep_data.get("age_s"))
    if age_s is not None:
        created = now_ts - age_s
    else:
        raw_created = ep_data.get("created")
        created = now_ts
        if raw_created is not None and not isinstance(raw_created, bool):
            try:
                c_val = float(raw_created)
                if math.isfinite(c_val):
                    created = min(c_val, now_ts)
            except (TypeError, ValueError, OverflowError):
                created = now_ts
    raw_pilots = ep_data.get("pilots")
    pilots: list[ie.EpisodePilot] = []
    if isinstance(raw_pilots, (list, tuple)):
        for p in raw_pilots:
            if not isinstance(p, dict):
                continue
            pilots.append(ie.EpisodePilot(
                name=hub_protocol.sanitize_text(p.get("name"), 80),
                ship=hub_protocol.sanitize_text(p.get("ship"), 80),
                ship_type_id=_safe_nonneg_int(p.get("ship_type_id")),
                group=hub_protocol.sanitize_text(p.get("group"), 80),
                char_id=_safe_nonneg_int(p.get("char_id")),
                # R12/AT1: Never trust a scout-claimed friendly/hostile standing from
                # the wire; preserve "unknown" so an FC without SSO still sees it as unknown.
                standing=("unknown" if str(p.get("standing") or "").strip().lower() == "unknown" else ""),
                distance=hub_protocol.sanitize_text(p.get("distance"), 32),
                uncertain=bool(p.get("uncertain", False)),
            ))
    raw_unnamed = ep_data.get("unnamed")
    unnamed = [
        clean for u in (raw_unnamed if isinstance(raw_unnamed, (list, tuple)) else ())
        if (clean := hub_protocol.sanitize_text(u, 80))
    ]
    note = hub_protocol.sanitize_text(ep_data.get("note"), 500)
    captures = min(500, _safe_nonneg_int(ep_data.get("captures")))
    ep_id = hub_protocol.sanitize_text(ep_data.get("id"), 64)
    if not ep_id:
        hash_src = (
            f"{scout}|{orig_source}|{system}|{captures}|"
            f"{[(p.name, p.ship, p.ship_type_id, p.char_id) for p in pilots]}|"
            f"{unnamed}|{note}"
        )
        digest = hashlib.sha256(hash_src.encode("utf-8", errors="ignore")).hexdigest()[:16]
        ep_id = f"hub_{digest}"
    return ie.Episode(
        id=ep_id,
        created=created,
        source=join_source(scout, orig_source, system),
        captures=captures,
        pilots=pilots,
        unnamed=unnamed,
        status="ready",
        note=note,
    )


def _note_sent_system(host: Any, ep_id: str, scout: Any, system: Any) -> str | None:
    """Remember the system a capture was last sent alone with; returns the one
    before it (casefolded), None when there was none."""
    clean = hub_protocol.sanitize_text(system, 80).casefold()
    if not clean:
        return None
    sent = getattr(host, "_hub_capture_sent", None)
    if sent is None:
        sent = host._hub_capture_sent = OrderedDict()
    key = (hub_protocol.sanitize_text(scout, 80).casefold(), ep_id)
    before = sent.pop(key, None)
    sent[key] = clean
    while len(sent) > 200:
        sent.popitem(last=False)
    return before


class HubWiringMixin:
    """FC-side FCToolHub integration attached to ``FCToolGUI``."""

    # Class-level defaults so bare instances (without _hub_init()) never raise AttributeError.
    _hub_ep_lock: threading.Lock | None = None
    _hub_known_ep_ids: set[str] | None = None
    _hub_episode_store: ie.EpisodeStore | None = None
    _hub_episodes_unsaved: ie.EpisodeStore | None = None
    _hub_episodes_save_after: Any = None
    _hub_seen_episode_ids: OrderedDict[str, None] | None = None
    _hub_room: dict[str, Any] | None = None
    _hub_state: str = "idle"
    _hub_auth_failed: bool = False
    _hub_key_unreadable: bool = False
    _hub_roster_sync_pending_motd: bool = False
    _hub_roster_synced_once: bool = False
    _hub_roster_forbidden_room_id: str = ""
    _hub_roster_retry_after: float = 0.0
    _hub_disbanded_fleet_ids: set[int] | None = None
    _hub_suppressed_fleet_ids: set[int] | None = None
    _hub_closed_fleet_ids: set[int] | None = None
    _hub_disband_grace_until: dict[int, float] | None = None
    _hub_closed_notice: str = ""
    _hub_closed_notice_fleet_id: int | None = None
    _hub_auto_retry_fleet_id: int | None = None
    _hub_left_fleet_ids: set[int] | None = None
    _hub_last_error_msg: str = ""
    _hub_last_error_color: str = FG_RED
    _hub_bind_forbidden_room_id: str = ""
    _hub_manual_open_inflight: bool = False
    _hub_boss_auth: Any = None
    _hub_pending_own_fleet: tuple[int | None, list[dict[str, Any]], Any] | None = None
    _hub_auto_retry_after_id: Any = None
    _fleet_log_seen: dict[str, float] | None = None
    _fleet_log_seen_dir: str = ""
    _fleet_log_dir_mtime: float | None = None
    _fleet_log_last_scan_mono: float = 0.0
    _fleet_log_pending_paths: set[str] | None = None
    _fleet_log_lock: threading.Lock | None = None
    _fleet_log_nudge_chars: dict[str, float] | None = None
    _fleet_log_startup_once_chars: set[str] | None = None
    _fleet_nudge_until: float = 0.0
    _fleet_log_watch_after_id: Any = None
    _hub_tab_host: Any = None
    _hub_event_buffer: deque[str] | None = None

    def _hub_get_ep_lock(self) -> threading.Lock:
        lock = getattr(self, "_hub_ep_lock", None)
        if lock is None:
            with _HUB_INIT_LOCK:
                lock = getattr(self, "_hub_ep_lock", None)
                if lock is None:
                    lock = threading.Lock()
                    self._hub_ep_lock = lock
        return lock

    def _hub_fleet_id_sets(self) -> tuple[set[int], set[int], set[int]]:
        closed = getattr(self, "_hub_closed_fleet_ids", None)
        if closed is None:
            closed = set()
            self._hub_closed_fleet_ids = closed
        disbanded = getattr(self, "_hub_disbanded_fleet_ids", None)
        if disbanded is None:
            disbanded = set()
            self._hub_disbanded_fleet_ids = disbanded
        suppressed = getattr(self, "_hub_suppressed_fleet_ids", None)
        if suppressed is None:
            suppressed = set()
            self._hub_suppressed_fleet_ids = suppressed
        return closed, disbanded, suppressed

    def _hub_disband_grace(self) -> dict[int, float]:
        grace = getattr(self, "_hub_disband_grace_until", None)
        if grace is None:
            grace = {}
            self._hub_disband_grace_until = grace
        return grace

    def _hub_left_fleet_id_set(self) -> set[int]:
        left = getattr(self, "_hub_left_fleet_ids", None)
        if left is None:
            left = set()
            self._hub_left_fleet_ids = left
        return left

    def _hub_pending_roster_message(self, *, forbidden: bool = False) -> str:
        if getattr(self, "_hub_boss_auth", None) is not None:
            if forbidden:
                return _BOSS_HANDOFF_ROSTER_MSG
            if time.monotonic() < float(getattr(self, "_hub_roster_retry_after", 0.0) or 0.0):
                return _BOSS_HANDOFF_ROSTER_MSG
            return "Waiting for fleet list before posting code..."
        is_boss = bool(getattr(self, "_last_polled_fleet_is_boss", False))
        polled_fid = getattr(self, "_last_polled_fleet_id", None)
        if forbidden:
            return _BOSS_HANDOFF_ROSTER_MSG if is_boss else _NON_BOSS_ROSTER_MSG
        if polled_fid is not None and not is_boss:
            return _NON_BOSS_ROSTER_MSG
        if time.monotonic() < float(getattr(self, "_hub_roster_retry_after", 0.0) or 0.0):
            return _BOSS_HANDOFF_ROSTER_MSG if is_boss else _NON_BOSS_ROSTER_MSG
        return "Waiting for fleet list before posting code..."

    def _hub_on_fleet_non_boss(self, fleet_id: int | None) -> None:
        if fleet_id is not None:
            try:
                self._hub_left_fleet_id_set().discard(int(fleet_id))
            except (TypeError, ValueError):
                pass
        room = getattr(self, "_hub_room", None)
        if not room or _hub_is_cofc_token_room(room):
            return
        # FCHUB-4: mark roster stale when primary lost boss and schedule one alt check.
        self._hub_roster_stale_non_boss = True
        if getattr(self, "_hub_roster_sync_pending_motd", False):
            self._hub_set_badge("HUB: waiting for fleet list", FG_ORANGE)
            panel = getattr(self, "_hub_panel", None)
            if panel is not None and panel.exists():
                panel.set_message(_NON_BOSS_ROSTER_MSG, FG_ORANGE)
        elif room.get("is_owner", False) and not getattr(self, "_hub_boss_auth", None):
            panel = getattr(self, "_hub_panel", None)
            if panel is not None and panel.exists():
                panel.set_message("Fleet list is no longer updated.", FG_ORANGE)
            # AW5/FCHUB-4: trigger one scan of other signed-in characters per lost-boss fleet.
            if getattr(self, "_hub_non_boss_nudged_fleet_id", None) != fleet_id:
                self._hub_non_boss_nudged_fleet_id = fleet_id
                self._hub_nudge_fleet_poll()

    def _hub_nudge_fleet_poll(self) -> None:
        """AW5/FCHUB-4: trigger a single check of all signed-in alt accounts."""
        if getattr(self, "_hub_nudge_poll_inflight", False):
            return
        primary = getattr(self, "esi_auth", None)
        primary_id = getattr(primary, "character_id", None) if primary is not None else None
        primary_cf = str(getattr(primary, "character_name", "") or "").strip().casefold() if primary is not None else ""
        alt_names: list[str] = []
        for acct in getattr(self, "esi_accounts", None) or ():
            if acct is None or not getattr(acct, "is_authenticated", False) or acct is primary:
                continue
            cid = getattr(acct, "character_id", None)
            cname_cf = str(getattr(acct, "character_name", "") or "").strip().casefold()
            if (primary_id is not None and cid == primary_id) or (primary_cf and cname_cf == primary_cf):
                continue
            if cname_cf:
                alt_names.append(cname_cf)
        if not alt_names:
            return
        with self._hub_get_fleet_log_lock():
            startup_set = self._hub_startup_once_chars_set()
            for nm in alt_names:
                startup_set.add(nm)
        self._hub_nudge_poll_inflight = True

        def _work() -> None:
            try:
                self._hub_poll_alt_boss_fleet()
            finally:
                self._hub_nudge_poll_inflight = False

        threading.Thread(target=_work, daemon=True, name="hub-alt-nudge").start()

    def _hub_init(self) -> None:
        self._hub_client = hub_client.HubClient()
        self._links_sync = None
        self._hub_links_log_read_inflight = False
        self._cofc_linker = cofc_link.CofcAutoLinker()
        self._cofc_tick_inflight = False
        self._cofc_recover_inflight_rid = ""
        self._cofc_timer_after_id = None
        fleet_view_wiring.init_state(self)
        self._fleet_motd_override = fleet_commands.MotdOverrideTracker()
        self._fleet_cmd_executor: fleet_commands.FleetCommandExecutor | None = None
        self._hub_fleet_cmd_exec_rid: str = ""
        self._hub_fleet_controls_paused: bool = False
        self._hub_pending_fleet_cmds: dict[str, Any] = {}
        self._hub_activity_clear_after_id: str | None = None
        self._hub_post_cmd_refresh_after_id: str | None = None
        self._own_fleet_wings_cache: tuple[int, float, list[dict[str, Any]]] | None = None
        self._hub_toasts = hub_toasts.HubToastEngine(enabled=False)
        self._hub_room: dict[str, Any] | None = None
        self._hub_room_token_override: str = ""
        self._hub_latest_snapshot: dict[str, Any] | None = None
        self._hub_snapshot_at: float | None = None
        self._hub_panel = None
        self._hub_state: str = "idle"
        self._hub_auto_fleet_id: int | None = None
        self._hub_auto_retry_after: float = 0.0
        self._hub_auto_inflight: bool = False
        self._hub_roster_inflight = False
        self._hub_seen_episode_ids: OrderedDict[str, None] = OrderedDict()
        self._hub_ep_lock = threading.Lock()
        self._hub_known_ep_ids: set[str] = set()
        self._hub_my_fc_id: str = ""
        self._hub_me_info: dict[str, Any] | None = None
        self._hub_keys_dlg: Any = None
        self._hub_stream_gen: int = 0
        self._hub_closed_fleet_ids: set[int] = set()
        self._hub_disbanded_fleet_ids: set[int] = set()
        self._hub_suppressed_fleet_ids: set[int] = set()
        self._hub_disband_grace_until: dict[int, float] = {}
        self._hub_closed_notice: str = ""
        self._hub_closed_notice_fleet_id: int | None = None
        self._hub_auto_retry_fleet_id: int | None = None
        self._hub_left_fleet_ids: set[int] = set()
        self._hub_last_error_msg: str = ""
        self._hub_last_error_color: str = FG_RED
        self._hub_failed_call_retry: tuple[Any, ...] | None = None
        self._hub_non_boss_nudged_fleet_id: int | None = None
        self._hub_nudge_poll_inflight: bool = False
        self._hub_intel_refetch_at: float = 0.0
        self._hub_intel_refetch_inflight: bool = False
        self._hub_bind_forbidden_room_id: str = ""
        self._hub_manual_open_inflight: bool = False
        self._hub_roster_forbidden_room_id: str = ""
        self._hub_roster_retry_after: float = 0.0
        self._hub_last_roster_fleet_id: int | None = None
        self._hub_last_enriched_members: list[dict[str, Any]] = []
        self._hub_enrich_q: queue.Queue = queue.PriorityQueue(maxsize=32)
        self._hub_enrich_worker_started = False
        self._hub_enrich_lock = threading.Lock()
        self._hub_recreate_after: float = 0.0
        self._hub_auth_failed: bool = False
        self._hub_key_unreadable: bool = False
        self._hub_episode_store: ie.EpisodeStore | None = None
        self._hub_saved_fc_codes: dict[str, str] = {}
        self._hub_roster_synced_once: bool = False
        self._hub_roster_sync_pending_motd: bool = False
        self._hub_pending_bind_fleet_id: int | None = None
        self._hub_motd_embed_inflight: bool = False
        self._hub_motd_embed_next_at: float = 0.0
        self._hub_motd_embed_last_code: str = ""
        self._hub_motd_embed_stuck_counts: dict[tuple[str, str], int] = {}
        self._hub_boss_auth: Any = None
        self._hub_pending_own_fleet: tuple[int | None, list[dict[str, Any]], Any] | None = None
        self._hub_auto_retry_after_id: Any = None
        self._fleet_log_seen: dict[str, float] | None = None
        self._fleet_log_seen_dir: str = ""
        self._fleet_log_dir_mtime: float | None = None
        self._fleet_log_last_scan_mono: float = 0.0
        self._fleet_log_pending_paths: set[str] = set()
        self._fleet_log_lock = threading.Lock()
        self._fleet_log_nudge_chars: dict[str, float] = {}
        self._fleet_log_startup_once_chars: set[str] = set()
        self._fleet_nudge_until: float = 0.0
        self._fleet_log_watch_after_id: Any = None
        self._hub_tab_host: Any = None
        self._hub_event_buffer: deque[str] = deque(maxlen=200)
        self._hub_call_queue = fast_calls.CallSendQueue()
        self._hub_call_retry_after_id: Any = None
        self._hub_calls_hotkey_svc: hotkey_service.HotkeyService | None = None
        self._hub_calls_hotkey_poll_id: Any = None
        self._hub_calls_hotkey_map: dict[int, dict[str, Any]] = {}
        self._hub_calls_editor_dlg: Any = None
        self._hub_call_popup_dlg: Any = None
        self._hub_last_call_desc: str = ""
        self._hub_role_publish_after_id: Any = None
        self._hub_role_publish_inflight: bool = False
        self._hub_role_publish_dirty: bool = False
        self._hub_role_last_published_json: str = ""
        self._hub_role_cmd_history: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._hub_role_pending_done_cmds: list[dict[str, Any]] = []
        self._hub_cofc_role_view_active: bool = False
        self._hub_role_cmd_inflight: bool = False
        self._hub_role_cmd_gen: int = 0
        self._hub_awaiting_role_adopt: bool = False
        self._hub_role_hidden_pack_meta: dict[str, dict[str, Any]] = {}
        self._hub_own_replace_inflight: bool = False
        self._hub_own_key_once_dlg: Any = None
        self._hub_intel_reports_store: Any = None
        self._hub_intel_reports_panel: Any = None
        self._intel_reports_unread: int = 0
        self._hub_own_shared_report_ids: set[str] = set()
        self._hub_own_shared_ep_rids: dict[str, set[str]] = {}
        self._hub_intel_share_inflight: set[str] = set()
        self._hub_role_slots_restored: bool = False
        wl = getattr(self, "_role_waiting", None)
        if wl is None:
            wl = role_signup.RoleWaitingList()
            self._role_waiting = wl
        self._hub_role_waiting = wl
        try:
            wl.load_from_file(self._hub_role_state_path())
        except Exception:
            log.debug("[hub] failed to load role_signup_state.json", exc_info=True)
        if isinstance(getattr(self, "config", None), dict):
            self._hub_ensure_key_encrypted()
        self._member_init()

    # -- Job 5a: FCTool fleet-member mode (no FC key required) --------------

    def _member_init(self) -> None:
        self._member_sync_after_id: Any = None
        self._member_choose_dlg: Any = None
        self._member_roles_dlg: Any = None
        self._member_roles_body: Any = None
        self._member_active_toasts: list[Any] = []

        def _safe_hub_cfg() -> dict[str, Any]:
            if not isinstance(getattr(self, "config", None), dict):
                return {}
            return self._hub_cfg(create=False, side_effects=False)

        def _member_effective_enabled() -> bool:
            cfg = _safe_hub_cfg()
            if cfg.get("enabled") is False:
                return False
            return bool(cfg.get("member_enabled", True))

        self._member_link = member_link.MemberLinkManager(
            app_dir=app_path.app_dir(),
            get_hub_url=lambda: str(_safe_hub_cfg().get("url") or "").strip(),
            get_motd_prefix=lambda: str(_safe_hub_cfg().get("motd_prefix") or "MC"),
            get_logs_path=self._member_resolve_chat_logs_path,
            is_enabled=_member_effective_enabled,
            get_disabled_chars=lambda: list(_safe_hub_cfg().get("member_disabled_chars") or ()),
            discover_chars_fn=self._member_discover_live_clients,
            on_toast=lambda k, n, m: self._post_ui(self._member_show_fc_toast, k, n, m),
            on_status_changed=lambda: self._post_ui(self._member_refresh_ui),
            get_esi_accounts=lambda: list(getattr(self, "esi_accounts", None) or ()),
            get_local_doctrine_payload=lambda: getattr(self, "_hub_doctrine_fits_payload", None),
            get_type_catalog=lambda: getattr(self, "type_catalog", None),
            on_role_state_changed=lambda: self._post_ui(self._member_refresh_roles_dialog),
            on_role_placed=lambda n, it: self._post_ui(self._member_show_role_placed_toast, n, it),
            on_fit_check_changed=lambda: self._post_ui(self._member_refresh_ui),
            on_links=lambda p: self._post_ui(self._member_on_links, p),
            get_fc_room_fleet_id=self._member_fc_room_fleet_id,
            get_screen_fleet_id=self._member_screen_fleet_id,
            get_tracked_char=lambda: str(
                (getattr(self, "config", None) or {}).get("tracked_character") or ""
            ).strip(),
        )

    def _member_screen_fleet_id(self) -> int | None:
        ct = getattr(self, "charge_tracker", None)
        if not isinstance(ct, links_ledger.LinksLedger):
            return None
        return links_ledger.parse_fleet_channel_id(ct.pinned_fleet_key())

    def _member_has_links_for_fleet(self, fleet_id: int | str | None = None) -> bool:
        ct = getattr(self, "charge_tracker", None)
        if not isinstance(ct, links_ledger.LinksLedger):
            return False
        target_key = (
            links_ledger.canonical_fleet_key(fleet_id)
            if fleet_id is not None
            else ct.active_fleet_key()
        )
        if not target_key:
            return False
        st = ct.get_sync_state(target_key, "member_beacon")
        return bool(st.get("has_hub_list") and st.get("room_id") == "member_beacon")

    def _member_fc_room_fleet_id(self) -> int | None:
        room = getattr(self, "_hub_room", None)
        if not isinstance(room, dict) or not self._hub_supports_links_ledger():
            return None
        fid = links_ledger.parse_fleet_channel_id(room.get("eve_fleet_id"))
        if fid is None:
            snap = getattr(self, "_hub_latest_snapshot", None)
            if isinstance(snap, dict):
                fid = links_ledger.parse_fleet_channel_id(snap.get("eve_fleet_id"))
        return fid

    def _member_on_links(self, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        tag = str(payload.get("tag") or "").strip()
        canon = links_ledger.content_from_dict(payload)
        if not tag or canon is None:
            return
        fc_fid = self._member_fc_room_fleet_id()
        if fc_fid is not None and fc_fid == canon["fleet"]:
            return
        ct = getattr(self, "charge_tracker", None)
        if not isinstance(ct, links_ledger.LinksLedger):
            return
        if fc_fid is None:
            ct.set_room_fleet(canon["fleet"], is_writer=False)
        changed = ct.take_over_hub_list(
            canon["fleet"],
            room_id="member_beacon",
            tag=tag,
            since=canon["since"],
            upto=canon["upto"],
            pilots=canon["pilots"],
            is_writer=False,
        )
        if changed:
            sched = getattr(self, "_schedule_booster_refresh", None)
            if callable(sched):
                sched()

    def _member_resolve_chat_logs_path(self) -> str:
        raw = ""
        cfg = getattr(self, "config", None)
        if isinstance(cfg, dict):
            raw = str(cfg.get("eve_logs_path") or "").strip()
        try:
            import eve_paths
            return str(eve_paths.resolve_eve_logs_path(raw) or "").strip()
        except Exception:
            return raw

    @staticmethod
    def _member_discover_live_clients() -> list[str] | None:
        try:
            import eve_client_tracker
            return [
                str(getattr(c, "char_name", "") or getattr(c, "key", "")).strip()
                for c in eve_client_tracker.find_clients()
                if not getattr(c, "is_login", False)
                and str(getattr(c, "char_name", "") or getattr(c, "key", "")).strip()
            ]
        except Exception:
            return None

    def _member_sync(self) -> None:
        ml = getattr(self, "_member_link", None)
        if ml is None:
            return
        try:
            ml.start_or_sync()
        except Exception:
            log.debug("[member] start_or_sync failed", exc_info=True)
        sync_gl = getattr(self, "_sync_shared_gamelog", None)
        if callable(sync_gl):
            try:
                sync_gl()
            except Exception:
                log.debug("[member] _sync_shared_gamelog failed", exc_info=True)
        try:
            ml.schedule_fit_check_poll()
        except Exception:
            log.debug("[member] schedule_fit_check_poll failed", exc_info=True)
        self._member_refresh_ui()
        self._member_schedule_tick()

    def _member_hub_explicitly_off(self) -> bool:
        """True iff config['hub']['enabled'] is explicitly False (missing stays ON)."""
        cfg_root = getattr(self, "config", None)
        if not isinstance(cfg_root, dict):
            return False
        try:
            getter = getattr(self, "_hub_cfg", None)
            if callable(getter):
                hub_cfg = getter(create=False, side_effects=False)
            else:
                hub_cfg = cfg_root.get("hub")
            return isinstance(hub_cfg, dict) and hub_cfg.get("enabled") is False
        except Exception:
            return False

    def _member_schedule_tick(self) -> None:
        root = getattr(self, "root", None)
        ml = getattr(self, "_member_link", None)
        if root is None or ml is None:
            return
        old_id = getattr(self, "_member_sync_after_id", None)
        if old_id is not None:
            try:
                root.after_cancel(old_id)
            except Exception:
                pass
            self._member_sync_after_id = None
        if self._member_hub_explicitly_off():
            return
        if not ml.status_summary().get("has_url"):
            return
        try:
            self._member_sync_after_id = root.after(3000, self._member_tick)
        except Exception:
            self._member_sync_after_id = None

    def _member_tick(self) -> None:
        self._member_sync_after_id = None
        self._member_sync()

    def _member_cancel_tick(self) -> None:
        aid = getattr(self, "_member_sync_after_id", None)
        self._member_sync_after_id = None
        if aid is not None:
            root = getattr(self, "root", None)
            if root is not None:
                try:
                    root.after_cancel(aid)
                except Exception:
                    pass

    def _member_get_status(self) -> dict[str, Any]:
        ml = getattr(self, "_member_link", None)
        if ml is None:
            return {"has_url": False, "enabled": False, "linked": 0, "total": 0, "line": "", "badge": "", "tooltip": "", "rows": []}
        return ml.status_summary()

    def _member_refresh_ui(self) -> None:
        summary = self._member_get_status()
        for ui in self._hub_msg_targets_ui():
            fn = getattr(ui, "update_member_status", None)
            if callable(fn):
                try:
                    fn(summary)
                except Exception:
                    pass
        # J5a-4: NEVER overwrite the FC/co-FC badge while a room or FC key exists.
        cfg = (
            self._hub_cfg(create=False, side_effects=False)
            if isinstance(getattr(self, "config", None), dict)
            else {}
        )
        if not getattr(self, "_hub_room", None) and not str(cfg.get("fc_api_key") or "").strip():
            self._hub_restore_normal_badge()

    def _member_toggle_enabled(self, enabled: bool) -> None:
        cfg = self._hub_cfg(create=True)
        cfg["member_enabled"] = bool(enabled)
        try:
            self._save_config()
        except Exception:
            log.warning("[member] failed to save member_enabled", exc_info=True)
        self._member_sync()

    def _member_open_choose_dialog(self) -> None:
        import tkinter as tk
        from tkinter import ttk

        dlg = getattr(self, "_member_choose_dlg", None)
        if dlg is not None:
            try:
                if dlg.winfo_exists():
                    dlg.deiconify()
                    dlg.lift()
                    dlg.focus_set()
                    return
            except Exception:
                pass
        root = getattr(self, "root", None)
        ml = getattr(self, "_member_link", None)
        if root is None or ml is None:
            return
        win = tk.Toplevel(root)
        self._member_choose_dlg = win
        win.title("My ships")
        win.geometry("320x300")
        win.minsize(260, 200)
        win.configure(bg=BG_DARK)
        try:
            win.transient(root)
        except tk.TclError:
            pass

        def _close() -> None:
            self._member_choose_dlg = None
            try:
                if win.winfo_exists():
                    win.destroy()
            except tk.TclError:
                pass

        win.protocol("WM_DELETE_WINDOW", _close)
        # Pack buttons at BOTTOM FIRST so Save/Cancel are never pushed off by many pilots (J5a-7).
        vars_map: list[tuple[str, tk.BooleanVar]] = []

        def _save() -> None:
            # Save ONLY the unticked names so new characters default ON.
            new_disabled = [nm for nm, v in vars_map if not v.get()]
            # Preserve previously unticked characters not currently seen.
            seen_cf = {nm.casefold() for nm, _v in vars_map}
            kept = [
                str(n).strip()
                for n in (self._hub_cfg(create=False, side_effects=False).get("member_disabled_chars") or ())
                if str(n).strip() and str(n).strip().casefold() not in seen_cf
            ]
            c = self._hub_cfg(create=True)
            c["member_disabled_chars"] = sorted(set(kept + new_disabled), key=str.casefold)
            try:
                self._save_config()
            except Exception:
                log.warning("[member] failed to save member_disabled_chars", exc_info=True)
            self._member_sync()
            _close()

        btns = tk.Frame(win, bg=BG_DARK)
        btns.pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=(4, 8))
        ttk.Button(btns, text="Cancel", style="Dark.TButton", command=_close).pack(side=tk.RIGHT, padx=(4, 0))
        ttk.Button(btns, text="Save", style="Dark.TButton", command=_save).pack(side=tk.RIGHT)

        tk.Label(
            win,
            text="Untick any character you do not want to send:",
            font=("Consolas", 8), fg=FG_TEXT, bg=BG_DARK, wraplength=290, justify="left",
        ).pack(side=tk.TOP, anchor="w", padx=10, pady=(8, 4))

        wrap = tk.Frame(win, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        wrap.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=10, pady=4)
        canvas = tk.Canvas(wrap, bg=BG_PANEL, bd=0, highlightthickness=0)
        sb = ttk.Scrollbar(wrap, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        body = tk.Frame(canvas, bg=BG_PANEL)
        body_win = canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(body_win, width=max(1, e.width)))

        def _on_wheel(e: Any) -> None:
            d = getattr(e, "delta", 0)
            if d:
                canvas.yview_scroll(-1 if d > 0 else 1, "units")

        canvas.bind("<MouseWheel>", _on_wheel)
        body.bind("<MouseWheel>", _on_wheel)

        cfg = self._hub_cfg(create=True)
        disabled_cf = {str(n or "").strip().casefold() for n in (cfg.get("member_disabled_chars") or ()) if str(n or "").strip()}
        chars = ml.seen_characters()
        if not chars:
            tk.Label(
                body, text="No characters seen yet.", font=("Consolas", 8),
                fg=FG_DIM, bg=BG_PANEL,
            ).pack(anchor="w", padx=8, pady=8)
        else:
            for nm in chars:
                v = tk.BooleanVar(value=(nm.casefold() not in disabled_cf))
                vars_map.append((nm, v))
                chk = tk.Checkbutton(
                    body, text=nm, variable=v, font=("Consolas", 8),
                    fg=FG_TEXT, bg=BG_PANEL, activebackground=BG_PANEL,
                    activeforeground=FG_WHITE, selectcolor=BG_ENTRY, bd=0,
                    highlightthickness=0, anchor="w",
                )
                chk.pack(fill=tk.X, padx=8, pady=2)
                chk.bind("<MouseWheel>", _on_wheel)
        ui_helpers.center_over(win, root)

    def _member_open_roles_dialog(self) -> None:
        import tkinter as tk
        from tkinter import ttk

        existing = getattr(self, "_member_roles_dlg", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.lift()
                    self._member_refresh_roles_dialog()
                    return
            except Exception:
                pass

        root = getattr(self, "root", None)
        if root is None:
            return
        dlg = tk.Toplevel(root)
        dlg.title("My roles")
        dlg.configure(bg=BG_PANEL)
        dlg.resizable(True, True)
        dlg.minsize(380, 260)
        try:
            dlg.transient(root)
        except Exception:
            pass
        self._member_roles_dlg = dlg

        btns = tk.Frame(dlg, bg=BG_PANEL)
        btns.pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=(4, 10))
        ttk.Button(
            btns, text="Close", style="Dark.TButton",
            command=lambda: (dlg.destroy(), setattr(self, "_member_roles_dlg", None)),
        ).pack(side=tk.RIGHT)

        body_wrap = tk.Frame(dlg, bg=BG_PANEL)
        body_wrap.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=10, pady=(10, 4))
        canvas = tk.Canvas(body_wrap, bg=BG_PANEL, highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(body_wrap, orient=tk.VERTICAL, command=canvas.yview)
        body = tk.Frame(canvas, bg=BG_PANEL)
        win_id = canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_id, width=e.width))
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        def _on_wheel(e: Any) -> None:
            canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")

        canvas.bind("<MouseWheel>", _on_wheel)
        body.bind("<MouseWheel>", _on_wheel)
        self._member_roles_canvas = canvas
        self._member_roles_on_wheel = _on_wheel
        self._member_roles_body = body
        dlg.protocol("WM_DELETE_WINDOW", lambda: (dlg.destroy(), setattr(self, "_member_roles_dlg", None)))
        self._member_refresh_roles_dialog()
        ui_helpers.center_over(dlg, root)

    def _member_refresh_roles_dialog(self) -> None:
        import tkinter as tk
        from tkinter import ttk

        dlg = getattr(self, "_member_roles_dlg", None)
        body = getattr(self, "_member_roles_body", None)
        ml = getattr(self, "_member_link", None)
        if dlg is None or body is None or ml is None:
            return
        try:
            if not dlg.winfo_exists():
                return
        except Exception:
            return
        for child in list(body.winfo_children()):
            child.destroy()

        view = ml.get_role_view()
        slots = view.get("eligible_slots") or []
        if not slots:
            msg = (
                "Sent by FCPilot — manage roles in FCPilot."
                if view.get("blocked_by_fcpilot")
                else "Join a fleet with a hub code first."
            )
            tk.Label(body, text=msg, font=("Consolas", 9), fg=FG_DIM, bg=BG_PANEL, anchor="w").pack(
                fill=tk.X, pady=8
            )
            return

        for slot_info in slots:
            pk = slot_info["key"]
            hdr = f"{slot_info['name']} ({slot_info['room_code']})"
            tk.Label(
                body, text=hdr, font=("Consolas", 9, "bold"), fg=FG_ACCENT, bg=BG_PANEL, anchor="w"
            ).pack(fill=tk.X, pady=(6, 2))
            status_by_role: dict[str, dict[str, Any]] = {}
            for st in slot_info.get("my_roles") or ():
                if isinstance(st, dict):
                    rk_s = str(st.get("role_key") or st.get("role") or "").strip().casefold()
                    sv = str(st.get("state") or st.get("status") or "").strip().lower()
                    if rk_s and sv:
                        status_by_role[rk_s] = st
            pending = slot_info.get("pending_ops") or {}
            for p in slot_info.get("presets") or ():
                if not isinstance(p, dict):
                    continue
                rk = str(p.get("key") or "").strip().casefold()
                title = str(p.get("title") or p.get("label") or rk).strip()
                if not rk:
                    continue
                st_obj = status_by_role.get(rk)
                st_key = str((st_obj or {}).get("state") or (st_obj or {}).get("status") or "").strip().lower()
                is_pending = rk in pending
                if is_pending:
                    pinfo = pending.get(rk) if isinstance(pending.get(rk), dict) else {}
                    disp_state = (
                        "Sent, waiting for the FC"
                        if pinfo.get("hub_accepted")
                        else "Sending..."
                    )
                    st_fg = FG_ACCENT if pinfo.get("hub_accepted") else FG_YELLOW
                elif st_obj is not None:
                    formatted = role_signup.format_pilot_role_status(st_obj, title)
                    prefix = f"{title}: "
                    disp_state = formatted[len(prefix):] if formatted.startswith(prefix) else formatted
                    st_fg = FG_GREEN if st_key == "placed" else (
                        FG_ORANGE if st_key == "removed" else (
                            FG_YELLOW if st_key == "waiting" else FG_DIM
                        )
                    )
                else:
                    disp_state = "—"
                    st_fg = FG_DIM
                row = tk.Frame(body, bg=BG_PANEL)
                row.pack(fill=tk.X, pady=1)
                lbl_t = tk.Label(
                    row, text=title, font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL, width=18, anchor="w"
                )
                lbl_t.pack(side=tk.LEFT)
                lbl_s = tk.Label(
                    row, text=disp_state, font=("Consolas", 8), fg=st_fg, bg=BG_PANEL, width=26, anchor="w"
                )
                lbl_s.pack(side=tk.LEFT)
                on_wheel = getattr(self, "_member_roles_on_wheel", None)
                if callable(on_wheel):
                    for w in (row, lbl_t, lbl_s):
                        w.bind("<MouseWheel>", on_wheel)
                if is_pending:
                    btn = ttk.Button(row, text="Waiting...", style="HubCompact.TButton", state="disabled")
                    btn.pack(side=tk.RIGHT, padx=(2, 0))
                elif st_key in ("waiting", "placed"):
                    btn = ttk.Button(
                        row, text="Cancel", style="HubCompact.TButton",
                        command=lambda _pk=pk, _rk=rk: (
                            ml.queue_role_signup(_pk, _rk, "leave"),
                            self._member_refresh_roles_dialog(),
                        ),
                    )
                    btn.pack(side=tk.RIGHT, padx=(2, 0))
                else:
                    btn = ttk.Button(
                        row, text="Sign up", style="HubCompact.TButton",
                        command=lambda _pk=pk, _rk=rk: (
                            ml.queue_role_signup(_pk, _rk, "join"),
                            self._member_refresh_roles_dialog(),
                        ),
                    )
                    btn.pack(side=tk.RIGHT, padx=(2, 0))
                if callable(on_wheel):
                    btn.bind("<MouseWheel>", on_wheel)

    def _member_show_role_placed_toast(self, pilot_name: str, status_item: dict[str, Any]) -> None:
        if HubWiringMixin._member_hub_explicitly_off(self):
            return
        root = getattr(self, "root", None)
        if root is None or not isinstance(status_item, dict):
            return
        import client_toast

        slot_name = str(status_item.get("slot") or status_item.get("role_key") or "Role").strip()
        try:
            num = int(status_item.get("number") or 0)
        except (TypeError, ValueError):
            num = 0
        body = (
            f"You are up: {slot_name}, number {num}"
            if num > 0
            else f"You are up: {slot_name}"
        )
        title = f"Role tracker ({pilot_name})" if pilot_name else "Role tracker"
        toasts = getattr(self, "_member_active_toasts", None)
        if toasts is None:
            toasts = []
            self._member_active_toasts = toasts
        ref: list[Any] = []

        def _dismiss() -> None:
            if ref and ref[0] in toasts:
                try:
                    toasts.remove(ref[0])
                except ValueError:
                    pass

        try:
            toast = client_toast.ClientToast(
                root, title, body, seconds=10.0,
                accent=FG_GREEN, hint="click to dismiss", on_dismiss=_dismiss,
            )
            ref.append(toast)
            toasts.append(toast)
            sw = int(root.winfo_screenwidth() or 1280)
            sh = int(root.winfo_screenheight() or 720)
            offset_y = (len(toasts) - 1) * (client_toast.height_for(1) + 6)
            fallback_xy = (
                max(0, sw - client_toast.DEFAULT_W - 24),
                max(0, sh // 6 + offset_y),
            )
            toast.show(None, fallback_xy=fallback_xy)
        except Exception:
            log.debug("[member] role placed toast failed", exc_info=True)

    def _find_fc_toast_rect(
        self, pilot_name: str
    ) -> tuple[tuple[int, int, int, int] | None, bool, tuple[int, int] | None]:
        """Locate physical-px rect for *pilot_name*'s EVE client window."""
        return fc_toast_helper.find_toast_target(pilot_name, getattr(self, "root", None))

    def _member_show_fc_toast(self, pilot_key: str, pilot_name: str, msg: dict[str, Any]) -> None:
        if HubWiringMixin._member_hub_explicitly_off(self):
            return
        root = getattr(self, "root", None)
        if root is None or not isinstance(msg, dict):
            return
        import client_toast

        sender = hub_protocol.sanitize_text(msg.get("sender"), hub_protocol.MAX_NAME_LEN, allow_newline=False) or "FC"
        text = hub_protocol.sanitize_fc_message_text(msg.get("text"))
        if not text:
            return
        is_everyone = bool(msg.get("everyone", False))
        hub_url = ""
        room_code = ""
        mgr = getattr(self, "_member_link", None)
        if mgr is not None:
            getter = getattr(mgr, "get_slot_hub_room", None)
            if callable(getter):
                try:
                    hub_url, room_code = getter(pilot_key)
                except Exception:
                    hub_url, room_code = "", ""
        toasts = getattr(self, "_member_active_toasts", None)
        if toasts is None:
            toasts = []
            self._member_active_toasts = toasts
        rect, _is_fb, fallback_xy = self._find_fc_toast_rect(pilot_name)
        msg_key = fc_toast_helper.make_message_key(hub_url, room_code, msg.get("id"))
        try:
            fc_toast_helper.show_or_merge_fc_toast(
                root,
                toasts,
                msg_key=msg_key,
                sender=sender,
                text=text,
                pilot_name=pilot_name,
                everyone=is_everyone,
                rect=rect,
                fallback_xy=fallback_xy,
                seconds=10.0,
                accent=FG_ACCENT,
                hint="click to dismiss",
                toast_cls=client_toast.ClientToast,
            )
        except Exception:
            log.debug("[member] failed to display FC message toast", exc_info=True)

    # -- Part 10a: Fleet log watcher, alt boss check, unreachable retry -----

    def _hub_signed_in_accounts(self) -> list[Any]:
        """Return deduplicated list of signed-in ESIAuth objects (primary + alts)."""
        out: list[Any] = []
        seen_ids: set[int] = set()
        seen_names: set[str] = set()
        candidates: list[Any] = []
        primary = getattr(self, "esi_auth", None)
        if primary is not None:
            candidates.append(primary)
        for acct in (getattr(self, "esi_accounts", None) or ()):
            candidates.append(acct)
        for acct in candidates:
            if acct is None or not getattr(acct, "is_authenticated", False):
                continue
            cid = getattr(acct, "character_id", None)
            cname = str(getattr(acct, "character_name", "") or "").strip().casefold()
            if cid is not None and cid in seen_ids:
                continue
            if cname and cname in seen_names:
                continue
            if cid is not None:
                seen_ids.add(cid)
            if cname:
                seen_names.add(cname)
            out.append(acct)
        return out

    def _hub_active_boss_auth(self, boss_auth: Any = None) -> Any:
        """Return the ESIAuth to use for room creation / MOTD embed."""
        if boss_auth is not None and getattr(boss_auth, "is_authenticated", False):
            return boss_auth
        stored = getattr(self, "_hub_boss_auth", None)
        if stored is not None and getattr(stored, "is_authenticated", False):
            return stored
        return getattr(self, "esi_auth", None)

    def _hub_get_fleet_log_lock(self) -> threading.Lock:
        lock = getattr(self, "_fleet_log_lock", None)
        if lock is None:
            with _HUB_INIT_LOCK:
                lock = getattr(self, "_fleet_log_lock", None)
                if lock is None:
                    lock = threading.Lock()
                    self._fleet_log_lock = lock
        return lock

    def _hub_nudge_chars_map(self) -> dict[str, float]:
        m = getattr(self, "_fleet_log_nudge_chars", None)
        if m is None:
            m = {}
            self._fleet_log_nudge_chars = m
        return m

    def _hub_startup_once_chars_set(self) -> set[str]:
        s = getattr(self, "_fleet_log_startup_once_chars", None)
        if s is None:
            s = set()
            self._fleet_log_startup_once_chars = s
        return s

    def _hub_is_enabled(self) -> bool:
        """Tri-state enablement: explicit bool wins; else True iff Hub URL is saved."""
        try:
            cfg = self._hub_cfg(create=False, side_effects=False)
        except Exception:
            return False
        if not isinstance(cfg, dict):
            return False
        explicit = cfg.get("enabled")
        if isinstance(explicit, bool):
            return explicit
        return bool(str(cfg.get("url") or "").strip())

    def _hub_has_fc_key(self) -> bool:
        try:
            cfg = self._hub_cfg(create=False, side_effects=False)
        except Exception:
            return False
        if not isinstance(cfg, dict):
            return False
        return bool(str(cfg.get("url") or "").strip() and str(cfg.get("fc_api_key") or "").strip())

    def _hub_cofc_auto_enabled(self) -> bool:
        """True when Hub is enabled, URL is configured, and co-FC auto-linking is on."""
        if not self._hub_is_enabled():
            return False
        try:
            cfg = self._hub_cfg(create=False, side_effects=False)
        except Exception:
            return False
        if not isinstance(cfg, dict):
            return False
        url = str(cfg.get("url") or "").strip()
        return bool(url and cfg.get("cofc_auto_link", True))

    def _cofc_get_linker(self) -> cofc_link.CofcAutoLinker:
        linker = getattr(self, "_cofc_linker", None)
        if linker is None:
            linker = cofc_link.CofcAutoLinker()
            self._cofc_linker = linker
        return linker

    def _hub_own_char_names(self) -> set[str]:
        names: set[str] = set()
        for acct in (getattr(self, "esi_accounts", None) or ()):
            nm = str(getattr(acct, "character_name", "") or "").strip()
            if nm:
                names.add(nm.casefold())
        for attr in ("esi_auth", "_hub_boss_auth"):
            acct = getattr(self, attr, None)
            nm = str(getattr(acct, "character_name", "") or "").strip()
            if nm:
                names.add(nm.casefold())
        return names

    def _hub_own_char_ids(self) -> set[int]:
        ids: set[int] = set()
        for acct in (getattr(self, "esi_accounts", None) or ()):
            cid = getattr(acct, "character_id", None)
            if isinstance(cid, int) and not isinstance(cid, bool) and cid > 0:
                ids.add(cid)
        for attr in ("esi_auth", "_hub_boss_auth"):
            acct = getattr(self, attr, None)
            cid = getattr(acct, "character_id", None)
            if isinstance(cid, int) and not isinstance(cid, bool) and cid > 0:
                ids.add(cid)
        return ids

    def _cofc_get_auth_for_char(self, char_id: int) -> Any:
        """Return ONLY the existing login object in ``esi_accounts`` (never creates one)."""
        try:
            cid = int(char_id or 0)
        except (TypeError, ValueError):
            return None
        if cid <= 0:
            return None
        for acct in (getattr(self, "esi_accounts", None) or ()):
            if acct is None or not getattr(acct, "is_authenticated", False):
                continue
            try:
                if int(getattr(acct, "character_id", 0) or 0) == cid:
                    return acct
            except (TypeError, ValueError):
                continue
        primary = getattr(self, "esi_auth", None)
        if primary is not None and getattr(primary, "is_authenticated", False):
            try:
                if int(getattr(primary, "character_id", 0) or 0) == cid:
                    return primary
            except (TypeError, ValueError):
                pass
        return None

    def _cofc_open_char_keys(self) -> set[str]:
        provider = getattr(self, "_cofc_open_char_keys_fn", None)
        if callable(provider):
            return {
                str(k or "").strip().casefold()
                for k in (provider() or ())
                if str(k or "").strip()
            }
        try:
            import eve_client_tracker

            return {
                c.key.casefold()
                for c in eve_client_tracker.find_clients()
                if not c.is_login and c.key
            }
        except Exception:
            log.debug("[cofc-link] open EVE client lookup failed", exc_info=True)
            return set()

    def _cofc_report_member_fleet(self, char_id: Any, char_name: str, fleet_id: Any) -> None:
        if not self._hub_cofc_auto_enabled():
            return
        try:
            cid = int(char_id or 0)
            fid = int(fleet_id or 0)
        except (TypeError, ValueError):
            return
        if cid <= 0 or fid <= 0:
            return
        self._cofc_get_linker().report_member_fleet(cid, char_name, fid)
        post_ui = getattr(self, "_post_ui", None)
        if threading.current_thread() is threading.main_thread():
            self._cofc_arm_timer()
        elif callable(post_ui):
            post_ui(self._cofc_arm_timer)

    def _cofc_report_no_fleet(self, char_id: Any) -> None:
        try:
            cid = int(char_id or 0)
        except (TypeError, ValueError):
            return
        if cid <= 0:
            return
        self._cofc_get_linker().report_no_fleet(cid)

    def _cofc_needs_timer(self) -> bool:
        if not self._hub_cofc_auto_enabled():
            return False
        room = getattr(self, "_hub_room", None)
        if isinstance(room, dict) and room.get("_auto_linked_with_key"):
            return True
        if isinstance(room, dict) and room.get("room_id"):
            if room.get("_auto_linked") or room.get("is_cofc_session"):
                return self._cofc_get_linker().has_tracked_fleets()
            return False
        return self._cofc_get_linker().has_tracked_fleets()

    def _cofc_cancel_timer(self) -> None:
        aid = getattr(self, "_cofc_timer_after_id", None)
        self._cofc_timer_after_id = None
        if aid is not None:
            root = getattr(self, "root", None)
            if root is not None and callable(getattr(root, "after_cancel", None)):
                try:
                    root.after_cancel(aid)
                except Exception:
                    pass

    def _cofc_arm_timer(self) -> None:
        if getattr(self, "_cofc_timer_after_id", None) is not None:
            return
        if not self._cofc_needs_timer():
            return
        root = getattr(self, "root", None)
        if root is None or not callable(getattr(root, "after", None)):
            return
        try:
            self._cofc_timer_after_id = root.after(
                int(cofc_link.ROOMS_POLL_INTERVAL_S * 1000),
                self._cofc_timer_tick,
            )
        except Exception:
            self._cofc_timer_after_id = None

    def _cofc_timer_tick(self) -> None:
        self._cofc_timer_after_id = None
        if not self._cofc_needs_timer():
            return
        self._cofc_tick_async()
        self._cofc_arm_timer()

    def _cofc_my_org_id(self) -> str:
        me = getattr(self, "_hub_me_info", None)
        if isinstance(me, dict):
            oid = str(me.get("org_id") or "").strip()
            if oid:
                return oid
        cfg = self._hub_cfg(create=False, side_effects=False)
        url = str(cfg.get("url") or "").strip()
        key = str(cfg.get("fc_api_key") or "").strip()
        if not url or not key:
            return ""
        try:
            self._hub_client.configure(url, key)
            info = self._hub_client.me()
        except Exception:
            return ""
        if isinstance(info, dict):
            oid = str(info.get("org_id") or "").strip()
            if oid:
                self._hub_me_info = dict(info)
                return oid
        return ""

    def _cofc_warn_missing_scope(self, _char_name: str) -> None:
        msg = cofc_link.MISSING_ONLINE_SCOPE_MSG
        panel = getattr(self, "_hub_panel", None)
        if panel is not None and panel.exists():
            panel.set_message(msg, FG_ORANGE)
        log.info("[cofc-link] %s (%s)", msg, _char_name)

    def _cofc_tick_async(self) -> bool:
        if not self._hub_cofc_auto_enabled():
            return False
        if (
            getattr(self, "_cofc_tick_inflight", False)
            or getattr(self, "_hub_auto_inflight", False)
            or getattr(self, "_hub_manual_open_inflight", False)
        ):
            return False
        cfg = self._hub_cfg(create=False, side_effects=False)
        url = str(cfg.get("url") or "").strip()
        raw_key = str(cfg.get("fc_api_key") or "").strip()
        if not url or not hub_client.is_https_or_loopback(url):
            return False
        self._hub_client.configure(url, raw_key)
        room_snap = dict(self._hub_room) if isinstance(getattr(self, "_hub_room", None), dict) else None
        boss_auth = getattr(self, "_hub_boss_auth", None) or getattr(self, "esi_auth", None)
        boss_cid = 0
        if boss_auth is not None and getattr(self, "_hub_pending_own_fleet", None) is not None:
            try:
                boss_cid = int(getattr(boss_auth, "character_id", 0) or 0)
            except (TypeError, ValueError):
                boss_cid = 0
        self._cofc_tick_inflight = True

        def _work() -> None:
            try:
                self._cofc_get_linker().tick(
                    enabled=True,
                    hub_url=url,
                    client=self._hub_client,
                    current_room=room_snap,
                    has_org_key=bool(raw_key),
                    get_my_org_id=self._cofc_my_org_id,
                    get_auth_for_char=self._cofc_get_auth_for_char,
                    get_open_char_keys=self._cofc_open_char_keys,
                    on_join_session=lambda r, tok, cid, cname: self._hub_open_auto_cofc_room(
                        r, tok, cid, cname, use_org_key=False, hub_url=url, org_key=raw_key
                    ),
                    on_join_org_key=lambda r, cid, cname: self._hub_open_auto_cofc_room(
                        r, "", cid, cname, use_org_key=True, hub_url=url, org_key=raw_key
                    ),
                    on_quiet_detach=lambda rid: self._post_ui(self._cofc_quiet_detach, rid),
                    on_warn_missing_scope=lambda cn: self._post_ui(self._cofc_warn_missing_scope, cn),
                    boss_first_char_id=boss_cid,
                )
            except Exception as exc:
                log.debug("[cofc-link] tick error: %s", type(exc).__name__)
            finally:
                self._cofc_tick_inflight = False

        threading.Thread(target=_work, daemon=True, name="cofc-autolink-tick").start()
        return True

    def _hub_open_auto_cofc_room(
        self,
        room_info: dict[str, Any],
        session_token: str,
        char_id: int,
        char_name: str,
        *,
        use_org_key: bool,
        hub_url: str,
        org_key: str,
    ) -> None:
        """Worker-thread fetch + UI-thread attach for an auto-linked co-FC room."""
        rid = str(room_info.get("room_id") or "").strip()
        if not rid:
            return
        tok_override = "" if use_org_key else str(session_token or "").strip()
        if not use_org_key and not tok_override:
            return
        self._hub_client.configure(hub_url, org_key)
        try:
            snap = self._hub_client.get_snapshot(rid, token_override=tok_override)
        except Exception as exc:
            status = int(getattr(exc, "status", 0) or 0)
            if status in (401, 403) and not use_org_key:
                self._cofc_get_linker().clear_char_session(char_id)
            log.debug("[cofc-link] auto-join snapshot failed (%s)", status)
            return
        meta = {
            "room_id": snap.get("room_id", rid),
            "member_code": snap.get("member_code", ""),
            "fc_code": None,
            "eve_fleet_id": snap.get("eve_fleet_id", room_info.get("eve_fleet_id")),
            "owner_fc_id": str(snap.get("owner_fc_id") or ""),
            "is_owner": False if not use_org_key else (snap.get("is_owner") if isinstance(snap.get("is_owner"), bool) else None),
            "can_manage_roles": False if not use_org_key else (snap.get("can_manage_roles") if isinstance(snap.get("can_manage_roles"), bool) else None),
            "is_cofc_secret": False,
            "is_cofc_session": not use_org_key,
            "_joined_by_room_id": True,
            "_auto_linked": True,
            "_auto_linked_with_key": bool(use_org_key),
            "_auto_linked_char_id": int(char_id or 0),
            "_auto_created": False,
            "_created": False,
        }
        stream_tok = org_key if use_org_key else tok_override
        self._post_ui(self._cofc_apply_auto_room, meta, snap, stream_tok, char_id, use_org_key)

    def _cofc_apply_auto_room(
        self,
        meta: dict[str, Any],
        snap: dict[str, Any],
        stream_tok: str,
        char_id: int,
        use_org_key: bool,
    ) -> None:
        if not self._hub_cofc_auto_enabled():
            return
        # Never replace an already-open room or override a manual Leave.
        if getattr(self, "_hub_room", None):
            return
        fid = meta.get("eve_fleet_id")
        linker = self._cofc_get_linker()
        if linker.is_fleet_left(fid):
            return
        rid = str(meta.get("room_id") or "").strip()
        if use_org_key:
            linker.set_active_key_room(rid, char_id)
        else:
            linker.set_active_session_char(char_id)
        self._hub_room_ready(meta, snap, stream_tok)
        panel = getattr(self, "_hub_panel", None)
        if panel is not None and panel.exists():
            panel.set_message(cofc_link.LINKED_MESSAGE, FG_GREEN)
        if use_org_key:
            self._cofc_arm_timer()

    def _cofc_recover_auth_lost_async(self, room_id: str, char_id: int) -> None:
        rid = str(room_id or "").strip()
        if not rid or getattr(self, "_cofc_recover_inflight_rid", "") == rid:
            return
        # S7: checkbox off -> quiet detach without sending any EVE sign-in token.
        if not self._hub_cofc_auto_enabled():
            self._cofc_quiet_detach(rid)
            return
        cfg = self._hub_cfg(create=False, side_effects=False)
        url = str(cfg.get("url") or "").strip()
        raw_key = str(cfg.get("fc_api_key") or "").strip()
        self._cofc_recover_inflight_rid = rid

        def _work() -> None:
            try:
                self._cofc_get_linker().recover_session_auth_lost(
                    rid,
                    char_id,
                    hub_url=url,
                    client=self._hub_client,
                    get_auth_for_char=self._cofc_get_auth_for_char,
                    on_replace_token=lambda r, tok: self._post_ui(self._cofc_replace_session_token, r, tok),
                    on_quiet_detach=lambda r: self._post_ui(self._cofc_quiet_detach, r),
                    on_warn_missing_scope=lambda cn: self._post_ui(self._cofc_warn_missing_scope, cn),
                )
            except Exception as exc:
                log.debug("[cofc-link] session recovery failed: %s", type(exc).__name__)
                self._post_ui(self._cofc_quiet_detach, rid)
            finally:
                if getattr(self, "_cofc_recover_inflight_rid", "") == rid:
                    self._cofc_recover_inflight_rid = ""

        threading.Thread(target=_work, daemon=True, name="cofc-recover").start()

    def _cofc_replace_session_token(self, room_id: str, new_token: str) -> None:
        if not self._hub_matches_room(room_id):
            return
        room = getattr(self, "_hub_room", None)
        if not isinstance(room, dict) or not room.get("is_cofc_session"):
            return
        self._hub_room_token_override = new_token
        self._hub_client.update_stream_token(new_token)
        ls = getattr(self, "_links_sync", None)
        if ls is not None and callable(getattr(ls, "update_token_override", None)):
            ls.update_token_override(new_token)
        self._hub_start_room_stream(room_id, new_token)

    def _cofc_quiet_detach(self, room_id: str) -> None:
        if not self._hub_matches_room(room_id):
            return
        self._cofc_get_linker().reset_room_tracking()
        self._hub_detach_room(mark_ended=False, reason_state="idle")
        if self._cofc_needs_timer():
            self._cofc_arm_timer()

    def _hub_auto_watch_enabled(self) -> bool:
        """True when Hub is enabled with URL and either FC key or co-FC auto-link."""
        return self._hub_has_fc_key() or self._hub_cofc_auto_enabled()

    def _hub_get_event_buffer(self) -> deque[str]:
        buf = getattr(self, "_hub_event_buffer", None)
        if buf is None:
            buf = deque(maxlen=200)
            self._hub_event_buffer = buf
        return buf

    def _hub_record_event_line(self, line: str) -> None:
        text = str(line or "")
        self._hub_get_event_buffer().append(text)
        panel = getattr(self, "_hub_panel", None)
        if panel is not None and panel.exists():
            panel.append_event_line(text)

    def _hub_save_popout_cfg(self, popped_out: bool, geometry: str) -> None:
        cfg = self._hub_cfg(create=True)
        changed = False
        pop_b = bool(popped_out)
        if cfg.get("popped_out") != pop_b:
            cfg["popped_out"] = pop_b
            changed = True
        geom = str(geometry or "").strip()
        if geom and cfg.get("popout_geometry") != geom:
            cfg["popout_geometry"] = geom
            changed = True
        if changed:
            try:
                self._save_config()
            except Exception:
                log.warning("[hub] failed to save pop-out state", exc_info=True)

    def _hub_apply_fleet_log_nudge(self) -> None:
        self._fleet_refresh_asap = True
        arm_fn = getattr(self, "_arm_fleet_refresh", None)
        if callable(arm_fn):
            arm_fn(100)

    def _hub_scan_fleet_logs_async(self) -> bool:
        """Coalesced daemon-thread wrapper for :meth:`_hub_scan_fleet_logs` (Y12)."""
        if not self._hub_auto_watch_enabled():
            return False
        with self._hub_get_fleet_log_lock():
            if getattr(self, "_fleet_log_scan_inflight", False):
                return False
            self._fleet_log_scan_inflight = True

        def _worker() -> None:
            try:
                self._hub_scan_fleet_logs()
            except Exception as exc:
                log.debug("[hub] fleet log scan error: %s", exc)
            finally:
                with self._hub_get_fleet_log_lock():
                    self._fleet_log_scan_inflight = False

        try:
            threading.Thread(
                target=_worker, daemon=True, name="hub-fleet-log-scan"
            ).start()
            return True
        except Exception as exc:
            with self._hub_get_fleet_log_lock():
                self._fleet_log_scan_inflight = False
            log.debug("[hub] failed to start fleet log scan thread: %s", exc)
            return False

    def _hub_scan_fleet_logs(self) -> bool:
        """Lightweight mtime-gated os.scandir check for new Fleet*.txt logs.

        On first call (baseline for the directory), records all existing files
        without opening them, and checks only headers of recent local logs
        (mtime within 6 h, capped, skipping cloud placeholders) to populate
        ``_fleet_log_startup_once_chars`` for one-shot startup boss checks.

        On subsequent calls, skips ``os.scandir`` whenever ``logs_dir``'s mtime
        is unchanged (with a 60 s backstop) unless a freshly created log is
        still waiting for its header. Reads headers only for newly appearing
        local Fleet*.txt files (capped) whose ``Channel ID`` starts with
        ``fleet_`` and nudges the fleet poll when a signed-in character matches
        the ``Listener:`` header. Returns True if a nudge fired.
        """
        if not self._hub_auto_watch_enabled():
            return False
        cfg = getattr(self, "config", None)
        raw_dir = str((cfg or {}).get("eve_logs_path") or "").strip() if isinstance(cfg, dict) else ""
        if not raw_dir or not os.path.isdir(raw_dir):
            return False
        logs_dir = os.path.normpath(raw_dir)
        accounts = self._hub_signed_in_accounts()
        if not accounts:
            return False
        primary = getattr(self, "esi_auth", None)
        primary_cf = str(getattr(primary, "character_name", "") or "").strip().casefold() if primary is not None else ""
        signed_names = {
            str(getattr(a, "character_name", "") or "").strip().casefold()
            for a in accounts
            if str(getattr(a, "character_name", "") or "").strip()
        }
        if not signed_names:
            return False

        import chat_monitor

        now_wall = time.time()
        now_mono = time.monotonic()
        seen = getattr(self, "_fleet_log_seen", None)
        is_baseline = seen is None or getattr(self, "_fleet_log_seen_dir", "") != logs_dir
        pending_paths = getattr(self, "_fleet_log_pending_paths", None)
        if pending_paths is None:
            pending_paths = set()
            self._fleet_log_pending_paths = pending_paths

        try:
            dir_mtime = os.path.getmtime(logs_dir)
        except OSError:
            return False

        if not is_baseline:
            last_dir_mtime = getattr(self, "_fleet_log_dir_mtime", None)
            last_scan_mono = float(getattr(self, "_fleet_log_last_scan_mono", 0.0) or 0.0)
            if (
                not pending_paths
                and last_dir_mtime is not None
                and dir_mtime == last_dir_mtime
                and (now_mono - last_scan_mono) < _FLEET_LOG_RESCAN_BACKSTOP_S
            ):
                return False

        if is_baseline:
            seen = {}
            self._fleet_log_seen = seen
            self._fleet_log_seen_dir = logs_dir
            pending_paths.clear()

        self._fleet_log_dir_mtime = dir_mtime
        self._fleet_log_last_scan_mono = now_mono

        cloud_attrs = chat_monitor._CLOUD_PLACEHOLDER_ATTRS
        new_entries: list[tuple[float, str]] = []
        try:
            with os.scandir(logs_dir) as it:
                for entry in it:
                    name_low = entry.name.lower()
                    if not (name_low.startswith("fleet") and name_low.endswith(".txt")):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    mtime = st.st_mtime
                    path = entry.path
                    if getattr(st, "st_file_attributes", 0) & cloud_attrs:
                        seen[path] = mtime
                        pending_paths.discard(path)
                        continue
                    if is_baseline:
                        seen[path] = mtime
                        if (now_wall - mtime) <= _FLEET_LOG_STARTUP_MAX_AGE_S:
                            new_entries.append((mtime, path))
                    elif path not in seen:
                        new_entries.append((mtime, path))
        except OSError:
            return False

        if not new_entries:
            pending_paths.clear()
            return False

        new_entries.sort(key=lambda item: item[0], reverse=True)
        to_read = new_entries[:_MAX_FLEET_LOG_READS_PER_SCAN]
        if not is_baseline:
            for mtime, path in new_entries[_MAX_FLEET_LOG_READS_PER_SCAN:]:
                seen[path] = mtime
                pending_paths.discard(path)

        if is_baseline:
            matched_startup: list[str] = []
            for _mtime, path in to_read:
                meta = chat_monitor._header_meta(path)
                if not meta:
                    continue
                listener, channel_name, channel_id = meta
                if channel_name and channel_name.strip().casefold() != "fleet":
                    continue
                if not (channel_id or "").strip().lower().startswith("fleet_"):
                    continue
                char_cf = (listener or "").strip().casefold()
                if not char_cf or char_cf not in signed_names:
                    continue
                if char_cf != primary_cf:
                    matched_startup.append(char_cf)
            if matched_startup:
                with self._hub_get_fleet_log_lock():
                    startup_chars = self._hub_startup_once_chars_set()
                    startup_chars.update(matched_startup)
            return False

        new_pending: set[str] = set()
        matched_chars: list[str] = []
        for mtime, path in to_read:
            meta = chat_monitor._header_meta(path)
            if meta is None or (not meta[0] and (now_wall - mtime) < 30.0):
                if (now_wall - mtime) >= 30.0:
                    seen[path] = mtime
                else:
                    new_pending.add(path)
                continue
            seen[path] = mtime
            listener, channel_name, channel_id = meta
            if channel_name and channel_name.strip().casefold() != "fleet":
                continue
            if not (channel_id or "").strip().lower().startswith("fleet_"):
                continue
            char_cf = (listener or "").strip().casefold()
            if not char_cf or char_cf not in signed_names:
                continue
            matched_chars.append(char_cf)
        self._fleet_log_pending_paths = new_pending

        with self._hub_get_fleet_log_lock():
            nudge_chars = self._hub_nudge_chars_map()
            for char_cf in matched_chars:
                nudge_chars[char_cf] = now_mono + _FLEET_LOG_NUDGE_WINDOW_S
            # Prune expired entries while holding the lock.
            for k in [k for k, exp in nudge_chars.items() if exp <= now_mono]:
                nudge_chars.pop(k, None)
            if matched_chars:
                cur_until = float(getattr(self, "_fleet_nudge_until", 0.0) or 0.0)
                self._fleet_nudge_until = max(cur_until, now_mono + _FLEET_LOG_NUDGE_WINDOW_S)

        if matched_chars:
            post_ui = getattr(self, "_post_ui", None)
            if callable(post_ui):
                post_ui(self._hub_apply_fleet_log_nudge)
            else:
                self._hub_apply_fleet_log_nudge()
            return True
        return False

    def _hub_start_fleet_log_watch(self) -> None:
        """Start the lightweight periodic Fleet*.txt log watcher."""
        self._hub_cancel_fleet_log_watch()
        if not self._hub_is_enabled():
            return
        try:
            self._hub_sync_calls_hotkeys()
        except Exception as exc:
            log.debug("[hub] calls hotkey sync skipped: %s", exc)
        try:
            self._hub_scan_fleet_logs_async()
        except Exception as exc:
            log.debug("[hub] initial fleet log scan skipped: %s", exc)
        root = getattr(self, "root", None)
        if root is not None and callable(getattr(root, "after", None)):
            try:
                self._fleet_log_watch_after_id = root.after(
                    _FLEET_LOG_WATCH_MS, self._hub_fleet_log_watch_tick
                )
            except Exception:
                self._fleet_log_watch_after_id = None

    def _hub_fleet_log_watch_tick(self) -> None:
        self._fleet_log_watch_after_id = None
        if not self._hub_is_enabled():
            return
        try:
            self._hub_scan_fleet_logs_async()
        except Exception as exc:
            log.debug("[hub] fleet log scan error: %s", exc)
        root = getattr(self, "root", None)
        if root is not None and callable(getattr(root, "after", None)):
            try:
                self._fleet_log_watch_after_id = root.after(
                    _FLEET_LOG_WATCH_MS, self._hub_fleet_log_watch_tick
                )
            except Exception:
                self._fleet_log_watch_after_id = None

    def _hub_cancel_fleet_log_watch(self) -> None:
        aid = getattr(self, "_fleet_log_watch_after_id", None)
        self._fleet_log_watch_after_id = None
        if aid is not None:
            root = getattr(self, "root", None)
            if root is not None and callable(getattr(root, "after_cancel", None)):
                try:
                    root.after_cancel(aid)
                except Exception:
                    pass

    def _hub_poll_alt_boss_fleet(self) -> bool:
        """Worker-thread check for a non-primary signed-in fleet boss.

        Polls ONLY non-primary accounts that have an active Fleet log nudge,
        a one-shot recent Fleet log at startup, or are already the active
        ``_hub_boss_auth`` for an open room / pending own fleet.
        """
        if not self._hub_auto_watch_enabled():
            return False
        now_mono = time.monotonic()
        with self._hub_get_fleet_log_lock():
            nudge_chars = self._hub_nudge_chars_map()
            for k in [k for k, exp in nudge_chars.items() if exp <= now_mono]:
                nudge_chars.pop(k, None)
            active_nudge_names = set(nudge_chars.keys())
            startup_set = self._hub_startup_once_chars_set()
            startup_once = set(startup_set)

        active_alt = getattr(self, "_hub_boss_auth", None)
        if active_alt is not None and not getattr(active_alt, "is_authenticated", False):
            active_alt = None
        if active_alt is not None and not (
            getattr(self, "_hub_room", None)
            or getattr(self, "_hub_pending_own_fleet", None)
            or getattr(self, "_hub_auto_retry_after_id", None) is not None
        ):
            active_alt = None

        cofc_auto_fn = getattr(self, "_hub_cofc_auto_enabled", None)
        cofc_auto = bool(callable(cofc_auto_fn) and cofc_auto_fn())
        tracked_cofc_ids = (
            self._cofc_get_linker().tracked_char_ids()
            if cofc_auto
            else set()
        )
        if not active_nudge_names and not startup_once and active_alt is None and not tracked_cofc_ids:
            return False

        primary = getattr(self, "esi_auth", None)
        primary_id = getattr(primary, "character_id", None) if primary is not None else None
        primary_cf = str(getattr(primary, "character_name", "") or "").strip().casefold() if primary is not None else ""

        candidates: list[Any] = []
        seen_accts: set[int] = set()
        for acct in (getattr(self, "esi_accounts", None) or ()):
            if acct is None or not getattr(acct, "is_authenticated", False):
                continue
            if acct is primary:
                continue
            cid = getattr(acct, "character_id", None)
            try:
                cid_int = int(cid or 0)
            except (TypeError, ValueError):
                cid_int = 0
            cname_cf = str(getattr(acct, "character_name", "") or "").strip().casefold()
            if primary_id is not None and cid == primary_id:
                continue
            if primary_cf and cname_cf == primary_cf:
                continue
            is_active = (acct is active_alt)
            if (
                not is_active
                and cname_cf not in active_nudge_names
                and cname_cf not in startup_once
                and cid_int not in tracked_cofc_ids
            ):
                continue
            if id(acct) in seen_accts:
                continue
            seen_accts.add(id(acct))
            candidates.append(acct)

        if active_alt is not None and id(active_alt) not in seen_accts:
            if active_alt is not primary:
                candidates.append(active_alt)

        if not candidates:
            return False

        # S4/W3: without an FC key, probe /fc/v1/health only when there is an alt
        # to poll (cached 1 h on "no") so keyless users in no fleet make 0 calls.
        has_key_pre = getattr(self, "_hub_has_fc_key", None)
        if callable(has_key_pre) and isinstance(getattr(self, "config", None), dict) and not has_key_pre():
            cfg = self._hub_cfg(create=False, side_effects=False)
            url = str(cfg.get("url") or "").strip()
            if not url or not hub_client.is_https_or_loopback(url):
                return False
            self._hub_client.configure(url, "")
            if not self._cofc_get_linker().check_fc_list_supported(self._hub_client, url):
                return False

        def _clear_startup_once(name_cf: str) -> None:
            if not name_cf:
                return
            with self._hub_get_fleet_log_lock():
                self._hub_startup_once_chars_set().discard(name_cf)

        active_alt_end_mark: bool | None = None
        for acct in candidates:
            acct_cf = str(getattr(acct, "character_name", "") or "").strip().casefold()
            try:
                get_info_ex = getattr(acct, "get_fleet_info_ex", None)
                if callable(get_info_ex):
                    info, info_status = get_info_ex()
                else:
                    info = acct.get_fleet_info()
                    info_status = 200 if info else 404
            except Exception as exc:
                log.debug("[hub] alt fleet info poll failed: %s", exc)
                continue
            if (
                info_status is None
                or info_status in (0, 420, 429)
                or info_status >= 500
            ):
                continue
            if not info or not info.get("fleet_id"):
                _clear_startup_once(acct_cf)
                if acct is active_alt:
                    active_alt_end_mark = True
                else:
                    # S9a: require 3 consecutive 404 misses before dropping an alt watch.
                    try:
                        alt_cid = int(getattr(acct, "character_id", 0) or 0)
                    except (TypeError, ValueError):
                        alt_cid = 0
                    if alt_cid > 0:
                        miss_map = getattr(self, "_cofc_alt_no_fleet_misses", None)
                        if not isinstance(miss_map, dict):
                            miss_map = {}
                            self._cofc_alt_no_fleet_misses = miss_map
                        misses = int(miss_map.get(alt_cid, 0) or 0) + 1
                        if misses >= 3:
                            miss_map.pop(alt_cid, None)
                            no_fl_fn = getattr(self, "_cofc_report_no_fleet", None)
                            if callable(no_fl_fn):
                                no_fl_fn(alt_cid)
                        else:
                            miss_map[alt_cid] = misses
                continue
            miss_map = getattr(self, "_cofc_alt_no_fleet_misses", None)
            if isinstance(miss_map, dict):
                try:
                    miss_map.pop(int(getattr(acct, "character_id", 0) or 0), None)
                except (TypeError, ValueError):
                    pass
            is_boss_fn = getattr(acct, "is_boss", None)
            if not callable(is_boss_fn) or not is_boss_fn(info, getattr(acct, "character_id", None)):
                _clear_startup_once(acct_cf)
                mem_fl_fn = getattr(self, "_cofc_report_member_fleet", None)
                if callable(mem_fl_fn):
                    mem_fl_fn(
                        getattr(acct, "character_id", 0),
                        str(getattr(acct, "character_name", "") or ""),
                        info.get("fleet_id"),
                    )
                if acct is active_alt:
                    # Still in fleet, just no longer boss -> do NOT mark fleet ended.
                    active_alt_end_mark = False
                continue
            fleet_id = info["fleet_id"]
            try:
                get_members_ex = getattr(acct, "get_fleet_members_ex", None)
                if callable(get_members_ex):
                    members, m_status = get_members_ex(fleet_id=fleet_id)
                else:
                    members = acct.get_fleet_members(fleet_id=fleet_id)
                    m_status = 200 if members is not None else 404
            except Exception as exc:
                log.debug("[hub] alt fleet members poll failed: %s", exc)
                continue
            if (
                m_status is None
                or m_status in (0, 420, 429)
                or m_status >= 500
            ):
                continue
            _clear_startup_once(acct_cf)
            if not members:
                if acct is active_alt:
                    active_alt_end_mark = True
                continue
            has_key_fn = getattr(self, "_hub_has_fc_key", None)
            mem_fl_fn = getattr(self, "_cofc_report_member_fleet", None)
            if callable(has_key_fn) and not has_key_fn():
                # S9b: without an FC key, only report to co-FC auto-linker (no roster
                # takeover banner and keep 60 s poll cadence).
                if callable(mem_fl_fn):
                    mem_fl_fn(
                        getattr(acct, "character_id", 0),
                        str(getattr(acct, "character_name", "") or ""),
                        fleet_id,
                    )
                continue
            enriched = _enrich_fleet_members(members)
            ct = getattr(self, "charge_tracker", None)
            reconcile_fn = getattr(ct, "reconcile_fleet_members", None)
            viewer_fn = getattr(self, "_hub_is_links_viewer", None)
            is_w = not bool(callable(viewer_fn) and viewer_fn(fleet_id))
            if callable(reconcile_fn) and reconcile_fn(
                fleet_id,
                enriched,
                is_writer=is_w,
            ):
                sched_fn = getattr(self, "_schedule_booster_refresh", None)
                if callable(sched_fn):
                    sched_fn()
                ls = getattr(self, "_links_sync", None)
                if ls is not None:
                    ls.on_local_change()
            self._hub_alt_no_fleet_misses = 0
            with self._hub_get_fleet_log_lock():
                self._fleet_nudge_until = 0.0
            self._post_ui(self._hub_on_fleet_roster, fleet_id, enriched, acct)
            return True

        if active_alt_end_mark is True and active_alt is not None:
            # FCHUB-3: require 3 consecutive misses before ending alt fleet (matches primary).
            misses = int(getattr(self, "_hub_alt_no_fleet_misses", 0) or 0) + 1
            self._hub_alt_no_fleet_misses = misses
            if misses >= 3:
                self._hub_alt_no_fleet_misses = 0
                self._post_ui(self._hub_on_alt_fleet_ended, active_alt, True)
        elif active_alt_end_mark is False and active_alt is not None:
            self._hub_alt_no_fleet_misses = 0
            self._post_ui(self._hub_on_alt_fleet_ended, active_alt, False)
        needs_timer_fn = getattr(self, "_cofc_needs_timer", None)
        tick_fn = getattr(self, "_cofc_tick_async", None)
        if callable(needs_timer_fn) and needs_timer_fn() and callable(tick_fn):
            tick_fn()
        return False

    def _hub_on_alt_fleet_ended(self, ended_auth: Any, mark_ended: bool = True) -> None:
        was_active = getattr(self, "_hub_boss_auth", None) is ended_auth
        if was_active:
            self._hub_boss_auth = None
            self._hub_last_fleet_id = None
            self._hub_last_boss_auth = None
        pending = getattr(self, "_hub_pending_own_fleet", None)
        if pending is not None and len(pending) >= 3 and pending[2] is ended_auth:
            self._hub_clear_pending_own_fleet()
        room = getattr(self, "_hub_room", None)
        if room is not None and not (
            room.get("eve_fleet_id") is None
            or _hub_is_cofc_token_room(room)
            or (room.get("_joined_by_room_id", False) and not room.get("is_owner", False))
        ):
            self._hub_detach_room(mark_ended=bool(mark_ended))
        elif was_active and room is None and getattr(self, "_hub_auto_retry_after_id", None) is not None:
            self._hub_cancel_auto_retry()
            self._hub_auto_retry_after = 0.0
            if getattr(self, "_hub_last_error_msg", "") == "Hub unreachable — retrying in 30s.":
                self._hub_last_error_msg = ""
                self._hub_last_error_color = FG_DIM
            self._hub_restore_normal_badge()

    def _hub_on_primary_no_fleet(self) -> None:
        """Called on main thread when primary hits NO_FLEET_GRACE."""
        pending = getattr(self, "_hub_pending_own_fleet", None)
        if pending is not None and len(pending) >= 3 and pending[2] is None:
            self._hub_clear_pending_own_fleet()
        if getattr(self, "_hub_boss_auth", None) is not None:
            return
        if getattr(self, "_hub_auto_retry_after_id", None) is not None:
            self._hub_cancel_auto_retry()
            self._hub_auto_retry_after = 0.0
            if getattr(self, "_hub_last_error_msg", "") == "Hub unreachable — retrying in 30s.":
                self._hub_last_error_msg = ""
                self._hub_last_error_color = FG_DIM
            if not getattr(self, "_hub_room", None):
                self._hub_restore_normal_badge()

    def _hub_schedule_auto_retry(self, delay_ms: int = _UNREACHABLE_RETRY_MS) -> None:
        self._hub_cancel_auto_retry()
        root = getattr(self, "root", None)
        if root is not None and callable(getattr(root, "after", None)):
            try:
                self._hub_auto_retry_after_id = root.after(
                    delay_ms, self._hub_auto_retry_tick
                )
            except Exception:
                self._hub_auto_retry_after_id = None

    def _hub_cancel_auto_retry(self) -> None:
        aid = getattr(self, "_hub_auto_retry_after_id", None)
        self._hub_auto_retry_after_id = None
        if aid is not None:
            root = getattr(self, "root", None)
            if root is not None and callable(getattr(root, "after_cancel", None)):
                try:
                    root.after_cancel(aid)
                except Exception:
                    pass

    def _hub_auto_retry_tick(self) -> None:
        self._hub_auto_retry_after_id = None
        if not self._hub_is_enabled():
            return
        if getattr(self, "_hub_room", None) or getattr(self, "_hub_auto_inflight", False):
            return
        cfg = self._hub_cfg()
        if not cfg.get("auto_create_room", True):
            return
        if not str(cfg.get("url") or "").strip() or not str(cfg.get("fc_api_key") or "").strip():
            return
        fid = getattr(self, "_hub_last_roster_fleet_id", None)
        if fid is None:
            return
        closed, disbanded, suppressed = self._hub_fleet_id_sets()
        left_ids = self._hub_left_fleet_id_set()
        try:
            fid_int = int(fid)
            if fid_int in closed or fid_int in disbanded or fid_int in suppressed or fid_int in left_ids:
                return
        except (TypeError, ValueError):
            return
        self._hub_auto_retry_after = 0.0
        self._hub_auto_retry_fleet_id = None
        self._hub_auto_inflight = True
        self._hub_start_or_join_room(
            eve_fleet_id=fid,
            _auto_created=True,
            boss_auth=getattr(self, "_hub_boss_auth", None),
        )

    def _hub_set_pending_own_fleet(
        self, fleet_id: int | None, members: list[dict[str, Any]], boss_auth: Any
    ) -> None:
        self._hub_pending_own_fleet = (fleet_id, list(members or ()), boss_auth)
        panel = getattr(self, "_hub_panel", None)
        if panel is not None and panel.exists():
            fn = getattr(panel, "set_own_fleet_banner", None)
            if callable(fn):
                fn(True)

    def _hub_clear_pending_own_fleet(self) -> None:
        self._hub_pending_own_fleet = None
        panel = getattr(self, "_hub_panel", None)
        if panel is not None and panel.exists():
            fn = getattr(panel, "set_own_fleet_banner", None)
            if callable(fn):
                fn(False)

    def _hub_can_open_own_fleet(
        self, own_fid: Any, *, auto_created: bool = False
    ) -> tuple[bool, int | None]:
        """Validate hub config, readable key, and fleet_id guards BEFORE leaving a co-FC room."""
        if auto_created and not self._hub_is_enabled():
            return False, None
        cfg = self._hub_cfg()
        if auto_created and not cfg.get("auto_create_room", True):
            return False, None
        if auto_created and getattr(self, "_hub_auto_inflight", False):
            return False, None
        url = str(cfg.get("url") or "").strip()
        raw_key = str(cfg.get("fc_api_key") or "").strip()
        if raw_key.startswith("dpapi:"):
            plain, key_ok = dpapi_helper.unprotect_secret_checked(raw_key)
            key = plain.strip() if key_ok else ""
        else:
            key = "" if getattr(self, "_hub_key_unreadable", False) else raw_key
        if not url or not key:
            return False, None
        if own_fid is None:
            return (False, None) if auto_created else (True, None)
        if isinstance(own_fid, bool):
            return False, None
        try:
            fid_int = int(own_fid)
        except (TypeError, ValueError):
            return False, None
        if auto_created:
            closed, disbanded, suppressed = self._hub_fleet_id_sets()
            left_ids = self._hub_left_fleet_id_set()
            if (
                fid_int in closed
                or fid_int in disbanded
                or fid_int in suppressed
                or fid_int in left_ids
            ):
                return False, None
        return True, fid_int

    def _hub_start_own_fleet_room(self, *, _auto_created: bool = False) -> bool:
        """Leave the co-FC/other room and start a room for the FC's own fleet."""
        pending = getattr(self, "_hub_pending_own_fleet", None)
        if not pending:
            self._hub_clear_pending_own_fleet()
            return False
        own_fid, own_members, own_boss_auth = pending
        ok, fid_int = self._hub_can_open_own_fleet(own_fid, auto_created=_auto_created)
        if not ok:
            return False
        self._hub_clear_pending_own_fleet()
        old_fid = (
            self._hub_room.get("eve_fleet_id")
            if isinstance(getattr(self, "_hub_room", None), dict)
            else None
        )
        if _auto_created:
            self._hub_auto_inflight = True
        if self._hub_room:
            self._hub_leave_room()
        if not _auto_created and fid_int is not None:
            self._hub_left_fleet_id_set().discard(fid_int)
        self._hub_boss_auth = own_boss_auth
        self._hub_last_roster_fleet_id = own_fid
        self._hub_last_enriched_members = list(own_members or ())
        if _auto_created:
            self._hub_closed_notice = ""
            self._hub_closed_notice_fleet_id = None
            self._hub_auto_retry_after = 0.0
            self._hub_auto_retry_fleet_id = None
        try:
            self._hub_start_or_join_room(
                eve_fleet_id=fid_int if fid_int is not None else own_fid,
                _auto_created=_auto_created,
                boss_auth=own_boss_auth,
            )
        except Exception:
            if _auto_created:
                self._hub_auto_inflight = False
            raise
        if old_fid is not None:
            try:
                old_fid_int = int(old_fid)
                if fid_int is None or old_fid_int != fid_int:
                    self._hub_left_fleet_id_set().add(old_fid_int)
            except (TypeError, ValueError):
                pass
        return True

    def _hub_maybe_open_pending_own_fleet(
        self, pending: tuple[int | None, list[dict[str, Any]], Any] | None
    ) -> bool:
        """If the other room closed while FC has their own fleet, open it automatically."""
        if not self._hub_is_enabled():
            return False
        if not pending or getattr(self, "_hub_room", None):
            return False
        own_fid, own_members, own_boss_auth = pending
        self._hub_clear_pending_own_fleet()
        cfg = self._hub_cfg()
        if (
            not cfg.get("auto_create_room", True)
            or not str(cfg.get("url") or "").strip()
            or not str(cfg.get("fc_api_key") or "").strip()
            or own_fid is None
        ):
            return False
        closed, disbanded, suppressed = self._hub_fleet_id_sets()
        left_ids = self._hub_left_fleet_id_set()
        try:
            fid_int = int(own_fid)
            if fid_int in closed or fid_int in disbanded or fid_int in suppressed or fid_int in left_ids:
                return False
        except (TypeError, ValueError):
            return False
        self._hub_boss_auth = own_boss_auth
        self._hub_last_roster_fleet_id = own_fid
        self._hub_last_enriched_members = list(own_members or ())
        self._hub_closed_notice = ""
        self._hub_closed_notice_fleet_id = None
        self._hub_auto_retry_after = 0.0
        self._hub_auto_retry_fleet_id = None
        self._hub_auto_inflight = True
        self._hub_start_or_join_room(
            eve_fleet_id=own_fid,
            _auto_created=True,
            boss_auth=own_boss_auth,
        )
        return True

    def _hub_notify_key_unreadable(self) -> None:
        self._hub_set_badge("HUB: check key", FG_ORANGE)
        msg = "Enter your hub key again in Hub > Setup."
        tab_host = getattr(self, "_hub_tab_host", None)
        if tab_host is not None:
            tab_host.set_message(msg, FG_ORANGE)
        panel = getattr(self, "_hub_panel", None)
        if panel is not None and panel.exists():
            panel.set_message(msg, FG_ORANGE)

    def _hub_ensure_key_encrypted(self) -> None:
        raw_cfg = getattr(self, "config", None)
        if not isinstance(raw_cfg, dict):
            return
        hub_cfg = raw_cfg.get(CONFIG_KEY)
        if not isinstance(hub_cfg, dict):
            return
        stored = str(hub_cfg.get("fc_api_key") or "").strip()
        if not stored:
            self._hub_key_unreadable = False
            return
        if stored.startswith("dpapi:"):
            _plain, ok = dpapi_helper.unprotect_secret_checked(stored)
            if not ok:
                self._hub_key_unreadable = True
                log.warning("[hub] stored hub key could not be decrypted on this PC")
            else:
                self._hub_key_unreadable = False
            return
        protected = dpapi_helper.protect_secret(stored)
        if protected.startswith("dpapi:"):
            hub_cfg["fc_api_key"] = protected
            self._hub_key_unreadable = False
            try:
                self._save_config()
            except Exception:
                log.warning("[hub] failed to persist encrypted hub key", exc_info=True)

    def _hub_cfg(self, create: bool = False, *, side_effects: bool = True) -> dict[str, Any]:
        if not create and CONFIG_KEY not in self.config:
            return dict(DEFAULTS)
        cfg = self.config.get(CONFIG_KEY)
        if not isinstance(cfg, dict):
            if not create:
                return dict(DEFAULTS)
            cfg = self.config[CONFIG_KEY] = {}
        if not create:
            out = dict(DEFAULTS)
            out.update(cfg)
            out.pop("fc_codes", None)
            stored = str(out.get("fc_api_key") or "").strip()
            if stored and not stored.startswith("dpapi:"):
                if side_effects:
                    protected = dpapi_helper.protect_secret(stored)
                    if protected.startswith("dpapi:"):
                        cfg["fc_api_key"] = protected
                        self._hub_key_unreadable = False
                        try:
                            self._save_config()
                        except Exception:
                            log.warning("[hub] failed to persist encrypted hub key", exc_info=True)
                out["fc_api_key"] = stored
            else:
                plain, ok = dpapi_helper.unprotect_secret_checked(stored)
                out["fc_api_key"] = plain
                if side_effects:
                    if not ok:
                        if not getattr(self, "_hub_key_unreadable", False):
                            self._hub_key_unreadable = True
                            log.warning("[hub] stored hub key could not be decrypted on this PC")
                            if threading.current_thread() is threading.main_thread():
                                self._hub_notify_key_unreadable()
                            else:
                                post_ui = getattr(self, "_post_ui", None)
                                if callable(post_ui):
                                    post_ui(self._hub_notify_key_unreadable)
                    else:
                        self._hub_key_unreadable = False
            return out
        for k, v in DEFAULTS.items():
            cfg.setdefault(k, v)
        return cfg

    def _hub_restore_normal_badge(self) -> None:
        if not self._hub_is_enabled():
            ms = self._member_get_status() if not getattr(self, "_hub_room", None) else {}
            if ms.get("has_url") and ms.get("enabled"):
                badge = str(ms.get("badge") or "HUB: waiting")
                color = FG_GREEN if ms.get("linked", 0) > 0 else FG_TEXT
                self._hub_set_badge(badge, color)
                return
            lbl = getattr(self, "_hub_status", None)
            if lbl is not None:
                try:
                    if lbl.winfo_manager():
                        lbl.pack_forget()
                except Exception:
                    pass
            return
        if getattr(self, "_hub_key_unreadable", False):
            self._hub_set_badge("HUB: check key", FG_ORANGE)
        elif getattr(self, "_hub_auth_failed", False):
            self._hub_set_badge("HUB: check key", FG_RED)
        elif not getattr(self, "_hub_room", None):
            # Tester mode (URL only, no FC key): show member-mode state instead of "set up".
            cfg = self._hub_cfg(create=False, side_effects=False)
            has_key = bool(str(cfg.get("fc_api_key") or "").strip())
            if not has_key and str(cfg.get("url") or "").strip():
                ms = self._member_get_status()
                badge = str(ms.get("badge") or "HUB: waiting")
                color = FG_GREEN if ms.get("linked", 0) > 0 else (
                    FG_DIM if not ms.get("enabled", True) else FG_TEXT
                )
                self._hub_set_badge(badge, color)
            elif getattr(self, "_hub_auto_retry_after_id", None) is not None:
                self._hub_set_badge("HUB: RETRY", FG_ORANGE)
            else:
                self._hub_set_badge("HUB: --", FG_DIM)
        else:
            snap = getattr(self, "_hub_latest_snapshot", None)
            conflict_count = _count_conflicts(
                snap.get("conflicts") if isinstance(snap, dict) else None
            )
            if conflict_count > 0:
                label = (
                    "HUB: ! 1 conflict"
                    if conflict_count == 1
                    else f"HUB: ! {conflict_count} conflicts"
                )
                self._hub_set_badge(label, FG_ORANGE)
            elif getattr(self, "_hub_roster_sync_pending_motd", False):
                self._hub_set_badge("HUB: waiting for fleet list", FG_ORANGE)
            elif isinstance(snap, dict) and snap.get("fleet_ended") is True:
                self._hub_set_badge("HUB: ended", FG_ORANGE)
            else:
                code = str(self._hub_room.get("member_code") or "")
                self._hub_set_badge(f"HUB: {code}" if code else "HUB: ON", FG_GREEN)

    def _hub_save_cfg(self, values: dict[str, Any]) -> None:
        cfg = self._hub_cfg(create=True)
        # Never store enabled=False for a member who never switched the hub off.
        if "enabled" not in values and not isinstance(cfg.get("enabled"), bool):
            if self._hub_is_enabled():
                cfg["enabled"] = True
        old_url = str(cfg.get("url") or "").strip()
        old_stored = str(cfg.get("fc_api_key") or "").strip()
        old_key, old_ok = dpapi_helper.unprotect_secret_checked(old_stored)
        old_key = old_key.strip()
        old_fc_raw = cfg.get("fleet_controls")
        old_fc_mode = (
            str(old_fc_raw.get("mode") or "keys").strip().lower()
            if isinstance(old_fc_raw, dict)
            else "keys"
        )
        for k in DEFAULTS:
            if k == "fc_api_key":
                continue
            if k == "fleet_controls":
                if k in values and isinstance(values[k], dict):
                    raw_mode = str(values[k].get("mode") or "keys").strip().lower()
                    if raw_mode not in hub_protocol.FLEET_CONTROLS_MODES:
                        raw_mode = "keys"
                    # Paused is per-fleet in memory; never persist paused=True.
                    cfg["fleet_controls"] = {"mode": raw_mode, "paused": False}
                continue
            if k in values:
                cfg[k] = values[k]
        new_fc_raw = cfg.get("fleet_controls")
        new_fc_mode = (
            str(new_fc_raw.get("mode") or "keys").strip().lower()
            if isinstance(new_fc_raw, dict)
            else "keys"
        )
        entered_new_key = False
        preserve_unreadable = False
        if "fc_api_key" in values:
            typed = str(values["fc_api_key"] or "").strip()
            if typed:
                raw_key = typed
                entered_new_key = True
            elif not old_ok and old_stored.startswith("dpapi:"):
                raw_key = ""
                preserve_unreadable = True
            else:
                raw_key = ""
        elif not old_ok and old_stored.startswith("dpapi:"):
            raw_key = ""
            preserve_unreadable = True
        else:
            raw_key = old_key
        new_url = str(cfg.get("url") or "").strip()
        if preserve_unreadable:
            cfg["fc_api_key"] = old_stored
            self._hub_key_unreadable = True
        else:
            cfg["fc_api_key"] = dpapi_helper.protect_secret(raw_key)
            if entered_new_key or not raw_key:
                self._hub_key_unreadable = False
        prefix = "".join(
            ch for ch in str(cfg.get("motd_prefix") or "MC").strip().upper() if ch.isalnum()
        )[:8]
        cfg["motd_prefix"] = prefix or "MC"
        creds_changed = (new_url != old_url) or (raw_key != old_key)
        if creds_changed and not preserve_unreadable:
            self._hub_auth_failed = False
            self._hub_last_error_msg = ""
            self._hub_last_error_color = FG_DIM
            self._hub_me_info = None
            self._hub_close_fc_keys_dialog()
        self._hub_toasts.set_enabled(bool(cfg.get("toasts_enabled", False)))
        self._hub_client.configure(new_url, raw_key)
        try:
            self._save_config()
        except Exception:
            log.warning("[hub] config save failed", exc_info=True)
        if not cfg.get("auto_create_room", True):
            self._hub_cancel_auto_retry()
        if not cfg.get("cofc_auto_link", True):
            self._cofc_cancel_timer()
        if new_url.rstrip("/") != old_url.rstrip("/"):
            self._cofc_get_linker().reset_health_cache()
        if new_fc_mode != old_fc_mode:
            fleet_controls_ui.push_controls_async(
                self,
                paused=bool(getattr(self, "_hub_fleet_controls_paused", False)),
                mode=new_fc_mode,
            )
        if preserve_unreadable:
            self._hub_notify_key_unreadable()
        elif self._hub_auth_failed:
            self._hub_set_badge("HUB: check key", FG_RED)
        elif self._hub_room:
            if new_url.rstrip("/") != old_url.rstrip("/"):
                self._hub_detach_room(mark_ended=False)
            elif creds_changed:
                rid = str(self._hub_room["room_id"])
                is_cofc = _hub_is_cofc_token_room(self._hub_room)
                tok = self._hub_room_token_override if is_cofc else raw_key
                self._hub_state = "connecting"
                self._hub_set_badge("HUB: ...", FG_YELLOW)
                self._hub_start_room_stream(rid, tok)
            else:
                self._hub_restore_normal_badge()
        else:
            if creds_changed and self._hub_last_roster_fleet_id is not None:
                self._hub_cancel_auto_retry()
                self._hub_auto_retry_after = 0.0
                self._hub_auto_retry_fleet_id = None
            self._hub_set_badge("HUB: --", FG_DIM)
        self._hub_refresh_motd_preview()
        self._member_sync()
        if self._cofc_needs_timer():
            self._cofc_arm_timer()
            self._cofc_tick_async()

    def _hub_save_fc_code(self, room_id: str, code: str) -> None:
        rid = str(room_id or "").strip()
        secret = str(code or "").strip()
        if not rid or not secret:
            return
        self._hub_saved_fc_codes[rid] = secret
        cfg = self._hub_cfg(create=True)
        codes = cfg.get("fc_codes")
        if not isinstance(codes, dict):
            codes = cfg["fc_codes"] = {}
        codes[rid] = dpapi_helper.protect_secret(secret)
        while len(codes) > _MAX_SAVED_FC_CODES:
            oldest = next(iter(codes))
            codes.pop(oldest, None)
        try:
            self._save_config()
        except Exception:
            log.warning("[hub] failed to persist encrypted fc_code", exc_info=True)

    def _hub_get_saved_fc_code(self, room_id: str) -> str:
        rid = str(room_id or "").strip()
        if not rid:
            return ""
        cached = self._hub_saved_fc_codes.get(rid)
        if cached:
            return cached
        cfg = self.config.get(CONFIG_KEY)
        if not isinstance(cfg, dict):
            return ""
        codes = cfg.get("fc_codes")
        if not isinstance(codes, dict):
            return ""
        stored = codes.get(rid)
        if not stored:
            return ""
        plain = dpapi_helper.unprotect_secret(str(stored))
        if plain:
            self._hub_saved_fc_codes[rid] = plain
        return plain

    def _hub_motd_code(self, fleet_id: int | None = None) -> str:
        """Discreet member code to append to MOTD, or ``""``.

        When *fleet_id* is omitted (e.g. MOTD tab composing for the primary
        character's fleet) and an alt's room is open (``_hub_boss_auth`` set),
        require an exact match with the primary's ``_last_polled_fleet_id`` so
        the alt's room code is never leaked into the primary's fleet MOTD (Y24).
        """
        if not self._hub_is_enabled():
            return ""
        if getattr(self, "_hub_auth_failed", False):
            return ""
        if getattr(self, "_hub_state", "") in ("not_found", "auth_error"):
            return ""
        if getattr(self, "_hub_roster_sync_pending_motd", False):
            return ""
        room = getattr(self, "_hub_room", None)
        if not room:
            return ""
        if not self._hub_cfg().get("auto_embed_motd", True):
            return ""
        room_fid = room.get("eve_fleet_id")
        if room_fid is not None:
            if fleet_id is not None:
                cur_fleet = fleet_id
            elif getattr(self, "_hub_boss_auth", None) is not None:
                cur_fleet = getattr(self, "_last_polled_fleet_id", None)
                if cur_fleet is None:
                    return ""
            elif hasattr(self, "_last_polled_fleet_id"):
                cur_fleet = getattr(self, "_last_polled_fleet_id")
            else:
                cur_fleet = getattr(self, "_hub_last_roster_fleet_id", None)
            if cur_fleet is not None:
                try:
                    if int(room_fid) != int(cur_fleet):
                        return ""
                except (TypeError, ValueError):
                    return ""
        return str(room.get("member_code") or "").strip().upper()

    def _hub_snapshot(self) -> dict[str, Any] | None:
        """Read-only seam for ``info_tiles.HudHost.hub_snapshot``."""
        snap = getattr(self, "_hub_latest_snapshot", None)
        if not isinstance(snap, dict):
            return None
        snap_at = getattr(self, "_hub_snapshot_at", None)
        age_s = 999.0 if snap_at is None else round(max(0.0, time.monotonic() - snap_at), 1)
        out = dict(snap)
        out["_stream_state"] = getattr(self, "_hub_state", "idle")
        out["_age_s"] = age_s
        return out

    def _hub_set_badge(self, text: str, color: str = FG_DIM) -> None:
        lbl = getattr(self, "_hub_status", None)
        if lbl is None:
            return
        try:
            if not self._hub_is_enabled():
                if lbl.winfo_manager():
                    lbl.pack_forget()
                return
            lbl.configure(text=text, fg=color)
            if not lbl.winfo_manager():
                import tkinter as tk
                clock = getattr(self, "_eve_clock", None)
                if clock is not None and clock.master == lbl.master and clock.winfo_manager() == "pack":
                    lbl.pack(side=tk.RIGHT, padx=(8, 4), after=clock)
                else:
                    lbl.pack(side=tk.RIGHT, padx=(8, 4))
        except Exception:
            pass

    def _hub_motd_embed_busy(self, *, include_self: bool = True) -> bool:
        if include_self and getattr(self, "_hub_motd_embed_inflight", False):
            return True
        if (
            getattr(self, "_motd_autopush_inflight", False)
            or getattr(self, "_motd_quiet_inflight", False)
            or getattr(self, "_motd_refit_inflight", False)
            or getattr(self, "_motd_manual_inflight", False)
            or getattr(getattr(self, "_form_controller", None), "push_inflight", False)
        ):
            return True
        df = getattr(self, "_disband_flow", None)
        if df is not None and getattr(df, "busy", False):
            return True
        return False

    def _hub_maybe_embed_motd_async(self, fleet_id: int | None, *, force: bool = False) -> None:
        """Boss-only background check: ensure the room code is in the in-game fleet MOTD."""
        if not self._hub_is_enabled():
            return
        cfg = self._hub_cfg(create=False)
        if not cfg.get("auto_embed_motd", True):
            return
        if not getattr(self, "_hub_roster_synced_once", False):
            return
        code = self._hub_motd_code(fleet_id=fleet_id)
        if not code:
            return
        room = getattr(self, "_hub_room", None)
        if not room or _hub_is_cofc_token_room(room):
            return
        room_fid = room.get("eve_fleet_id")
        if room_fid is None or fleet_id is None:
            return
        try:
            fid_int = int(fleet_id)
            if int(room_fid) != fid_int:
                return
        except (TypeError, ValueError):
            return
        if self._hub_motd_embed_busy():
            return
        now = time.monotonic()
        last_code = getattr(self, "_hub_motd_embed_last_code", "")
        next_at = float(getattr(self, "_hub_motd_embed_next_at", 0.0) or 0.0)
        if not (force and code != last_code) and now < next_at:
            return
        auth = self._hub_active_boss_auth()
        if auth is None or not getattr(auth, "is_authenticated", False):
            return
        get_fleet_fn = getattr(auth, "get_fleet", None)
        if not callable(get_fleet_fn):
            return

        rid = str(room.get("room_id") or "")
        prefix = str(cfg.get("motd_prefix") or "MC")
        budget_fn = getattr(self, "_motd_budget", None)
        try:
            budget = int(budget_fn()) if callable(budget_fn) else 3000
        except (TypeError, ValueError):
            budget = 3000
        if budget <= 0:
            budget = 3000
        stuck_snap = dict(getattr(self, "_hub_motd_embed_stuck_counts", None) or {})
        self._hub_motd_embed_inflight = True
        self._hub_motd_embed_next_at = now + _MOTD_EMBED_INTERVAL_S
        self._hub_motd_embed_last_code = code

        def _report_err(_rid: str, msg: str) -> None:
            if not self._hub_matches_room(_rid):
                return
            self._hub_motd_embed_last_err = msg
            panel = getattr(self, "_hub_panel", None)
            if panel is not None and panel.exists():
                panel.set_message(msg, FG_ORANGE)

        def _clear_err(_rid: str) -> None:
            if not self._hub_matches_room(_rid):
                return
            last_err = getattr(self, "_hub_motd_embed_last_err", "")
            if not last_err:
                return
            self._hub_motd_embed_last_err = ""
            panel = getattr(self, "_hub_panel", None)
            if panel is None or not panel.exists():
                return
            msg_lbl = getattr(panel, "_msg_lbl", None)
            if msg_lbl is not None:
                try:
                    cur_txt = str(msg_lbl.cget("text") or "")
                except Exception:
                    cur_txt = last_err
                if cur_txt != last_err:
                    return
            panel.set_message("", FG_DIM)

        def _inc_stuck(_rid: str, key: tuple[str, str]) -> None:
            if not self._hub_matches_room(_rid):
                return
            counts = getattr(self, "_hub_motd_embed_stuck_counts", None)
            if counts is None:
                counts = {}
                self._hub_motd_embed_stuck_counts = counts
            counts[key] = int(counts.get(key, 0) or 0) + 1

        def _clear_stuck_for_code(_rid: str, target_code: str) -> None:
            if not self._hub_matches_room(_rid):
                return
            counts = getattr(self, "_hub_motd_embed_stuck_counts", None)
            if counts:
                for k in [k for k in counts if len(k) == 2 and k[1] == target_code]:
                    counts.pop(k, None)
            _clear_err(_rid)

        def _work() -> None:
            try:
                get_info_fn = getattr(auth, "get_fleet_info", None)
                is_boss_fn = getattr(auth, "is_boss", None)
                if callable(get_info_fn) and callable(is_boss_fn):
                    info = get_info_fn()
                    if not info:
                        return
                    try:
                        if int(info.get("fleet_id") or 0) != fid_int:
                            return
                    except (TypeError, ValueError):
                        return
                    if not is_boss_fn(info, getattr(auth, "character_id", None)):
                        return
                fleet = get_fleet_fn(fid_int)
                if not isinstance(fleet, dict):
                    self._post_ui(
                        _report_err,
                        rid,
                        "Could not read fleet MOTD to add room code. Retrying in 60s.",
                    )
                    return
                raw_motd = str(fleet.get("motd") or "")
                try:
                    import disband_dialog
                    disband_text = str(disband_dialog.DISBAND_MOTD or "").casefold()
                except Exception:
                    disband_text = "fleet is over"
                plain_motd = _MOTD_TAG_RE.sub(" ", _MOTD_BR_SPLIT_RE.sub(" ", raw_motd)).casefold()
                if disband_text and disband_text in plain_motd:
                    return
                updated, changed = embed_hub_code_in_motd(raw_motd, code, prefix=prefix)
                if not changed:
                    self._post_ui(_clear_stuck_for_code, rid, code)
                    return
                motd_hash = hashlib.sha256(raw_motd.encode("utf-8", errors="ignore")).hexdigest()[:16]
                stuck_key = (motd_hash, code)
                if len(updated) > budget:
                    self._post_ui(_report_err, rid, "MOTD too long for the code")
                    return
                if int(stuck_snap.get(stuck_key, 0) or 0) >= 2:
                    self._post_ui(_report_err, rid, "MOTD too long for the code")
                    return
                if self._hub_motd_embed_busy(include_self=False):
                    return
                if not self._hub_matches_room(rid) or self._hub_motd_code(fleet_id=fid_int) != code:
                    return
                # Re-read fleet MOTD right before PUT so a concurrent EVE edit is not clobbered (Y24).
                fresh_fleet = get_fleet_fn(fid_int)
                if not isinstance(fresh_fleet, dict):
                    self._post_ui(
                        _report_err,
                        rid,
                        "Could not read fleet MOTD to add room code. Retrying in 60s.",
                    )
                    return
                fresh_motd = str(fresh_fleet.get("motd") or "")
                if fresh_motd != raw_motd:
                    fresh_plain = _MOTD_TAG_RE.sub(" ", _MOTD_BR_SPLIT_RE.sub(" ", fresh_motd)).casefold()
                    if disband_text and disband_text in fresh_plain:
                        return
                    updated, changed = embed_hub_code_in_motd(fresh_motd, code, prefix=prefix)
                    if not changed:
                        self._post_ui(_clear_stuck_for_code, rid, code)
                        return
                    motd_hash = hashlib.sha256(fresh_motd.encode("utf-8", errors="ignore")).hexdigest()[:16]
                    stuck_key = (motd_hash, code)
                    if len(updated) > budget:
                        self._post_ui(_report_err, rid, "MOTD too long for the code")
                        return
                    if int(stuck_snap.get(stuck_key, 0) or 0) >= 2:
                        self._post_ui(_report_err, rid, "MOTD too long for the code")
                        return
                if self._hub_motd_embed_busy(include_self=False):
                    return
                if not self._hub_matches_room(rid) or self._hub_motd_code(fleet_id=fid_int) != code:
                    return
                put_ex = getattr(auth, "set_fleet_motd_ex", None)
                if callable(put_ex):
                    res = put_ex(fid_int, updated)
                    ok = bool(res[0]) if isinstance(res, tuple) and res else bool(res)
                else:
                    ok = bool(auth.set_fleet_motd(fid_int, updated))
                if not ok:
                    self._post_ui(
                        _report_err,
                        rid,
                        "Could not add room code to fleet MOTD (check boss / length). Retrying in 60s.",
                    )
                else:
                    self._post_ui(_inc_stuck, rid, stuck_key)
                    self._post_ui(_clear_err, rid)
            except Exception as exc:
                log.warning("[hub] auto-embed MOTD check failed: %s", exc)
                self._post_ui(
                    _report_err,
                    rid,
                    "Could not update fleet MOTD with room code. Retrying in 60s.",
                )
            finally:
                self._post_ui(lambda: setattr(self, "_hub_motd_embed_inflight", False))

        try:
            threading.Thread(target=_work, daemon=True, name="hub-motd-embed").start()
        except Exception as exc:
            self._hub_motd_embed_inflight = False
            log.warning("[hub] failed to start auto-embed MOTD thread: %s", exc)

    def _hub_refresh_motd_preview(self) -> None:
        fn = getattr(self, "_rebuild_motd_preview", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _hub_build_callbacks(self, *, on_close=None):
        from hub_telemetry_panel import HubPanelCallbacks

        def _copy(text: str) -> None:
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(text)
                self.root.update()
            except Exception:
                pass

        tab_host = getattr(self, "_hub_tab_host", None)

        def _open_setup() -> None:
            host = getattr(self, "_hub_tab_host", None)
            if host is not None:
                host.open_setup()

        def _toggle_popout() -> None:
            host = getattr(self, "_hub_tab_host", None)
            if host is None:
                return
            if host.is_popped_out:
                host.bring_back()
            else:
                host.pop_out()

        def _is_popped_out() -> bool:
            host = getattr(self, "_hub_tab_host", None)
            return bool(host.is_popped_out) if host is not None else False

        return HubPanelCallbacks(
            get_cfg=lambda: dict(self._hub_cfg()),
            save_cfg=self._hub_save_cfg,
            start_room=lambda rid, tok: self._hub_start_or_join_room(
                eve_fleet_id=(
                    getattr(self, "_last_polled_fleet_id", None)
                    or getattr(self, "_hub_last_fleet_id", None)
                ),
                room_id=rid,
                token_override=tok,
                _auto_created=False,
            ),
            close_room=self._hub_close_room,
            set_tidi=self._hub_set_tidi,
            toggle_mute=self._hub_toggle_mute,
            copy_text=_copy,
            on_close=(on_close if on_close is not None else (lambda: setattr(self, "_hub_panel", None))),
            get_toast_rule_count=lambda: len(self._hub_toasts.list_rules()),
            release_conflicts=self._hub_release_conflicts,
            release_single_pilot=self._hub_release_single_pilot,
            rotate_secret=self._hub_rotate_secret,
            leave_room=self._hub_leave_room,
            start_own_fleet=self._hub_start_own_fleet_room,
            send_fc_message=self._hub_send_fc_message,
            get_quick_texts=self._hub_get_quick_texts,
            save_quick_texts=self._hub_save_quick_texts,
            open_setup=(_open_setup if tab_host is not None else None),
            toggle_popout=(_toggle_popout if tab_host is not None else None),
            is_popped_out=(_is_popped_out if tab_host is not None else None),
            on_toggle_calls=self._hub_toggle_calls_tile,
            get_saved_calls=self._hub_get_saved_calls,
            save_calls_lists=self._hub_save_calls_lists,
            open_calls_editor=self._hub_open_calls_editor,
            get_doctrine_context=self._hub_message_doctrine_context,
            toggle_member_enabled=self._member_toggle_enabled,
            open_member_choose=self._member_open_choose_dialog,
            open_member_roles=self._member_open_roles_dialog,
            get_member_status=self._member_get_status,
            probe_hub_me=self._hub_probe_me,
            open_fc_keys=self._hub_open_fc_keys,
            get_own_char_names=self._hub_own_char_names,
            get_fleet_controls=self._hub_get_fleet_controls,
            set_fleet_controls=self._hub_set_fleet_controls,
        )

    def _hub_close_fc_keys_dialog(self) -> None:
        dlg = getattr(self, "_hub_keys_dlg", None)
        self._hub_keys_dlg = None
        if dlg is not None:
            try:
                dlg.close()
            except Exception:
                pass

    def _hub_probe_me(self, on_done: Callable[[dict[str, Any] | None], None]) -> None:
        """Probe GET /fc/v1/me off the Tk thread to gate the FC keys button."""
        if not self._hub_is_enabled():
            on_done(None)
            return
        cfg = self._hub_cfg(create=False, side_effects=False)
        url = str(cfg.get("url") or "").strip()
        raw_stored = str(cfg.get("fc_api_key") or "").strip()
        raw_key, key_ok = dpapi_helper.unprotect_secret_checked(raw_stored)
        raw_key = raw_key.strip()
        if not url or not raw_key or not key_ok or not hub_client.is_https_or_loopback(url):
            on_done(None)
            return
        self._hub_client.configure(url, raw_key)

        def _work() -> None:
            try:
                info = self._hub_client.me()
            except Exception as exc:
                log.debug("[hub] /fc/v1/me probe skipped: %s", type(exc).__name__)
                self._post_ui(on_done, None)
                return
            if isinstance(info, dict):
                self._post_ui(self._hub_on_me_probed, info, on_done)
            else:
                self._post_ui(on_done, None)

        threading.Thread(target=_work, daemon=True, name="hub-me-probe").start()

    def _hub_on_me_probed(
        self, info: dict[str, Any], on_done: Callable[[dict[str, Any] | None], None]
    ) -> None:
        fc_id = str(info.get("fc_id") or "").strip()
        if fc_id:
            self._hub_my_fc_id = fc_id
        self._hub_me_info = dict(info)
        on_done(dict(info))

    def _hub_get_raw_api_key(self) -> str:
        cfg = self._hub_cfg(create=False, side_effects=False)
        raw_stored = str(cfg.get("fc_api_key") or "").strip()
        if not raw_stored:
            return ""
        plain, ok = dpapi_helper.unprotect_secret_checked(raw_stored)
        return plain.strip() if ok else ""

    def _hub_begin_own_replace(self) -> bool:
        if getattr(self, "_hub_own_replace_inflight", False):
            return False
        self._hub_own_replace_inflight = True
        return True

    def _hub_end_own_replace(self) -> None:
        self._hub_own_replace_inflight = False

    def _hub_is_own_replace_inflight(self) -> bool:
        return bool(getattr(self, "_hub_own_replace_inflight", False))

    def _hub_open_fc_keys(self, parent: Any, me_info: dict[str, Any]) -> None:
        if not self._hub_is_enabled():
            return
        dlg = getattr(self, "_hub_keys_dlg", None)
        if dlg is not None and dlg.exists():
            dlg.bring_to_front()
            return
        import hub_keys_dialog
        cfg = self._hub_cfg(create=False, side_effects=False)
        hub_url = str(cfg.get("url") or "").strip()
        tab_host = getattr(self, "_hub_tab_host", None)

        def _copy(text: str) -> None:
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(text)
                self.root.update_idletasks()
            except Exception:
                pass

        self._hub_keys_dlg = hub_keys_dialog.HubKeysDialog(
            parent,
            client=self._hub_client,
            me_info=me_info,
            hub_url=hub_url,
            copy_text=_copy,
            on_own_key_replaced=self._hub_on_own_key_replaced,
            on_own_key_replace_failed=self._hub_on_own_key_replace_failed,
            on_self_demoted=self._hub_on_self_demoted,
            on_close=lambda: setattr(self, "_hub_keys_dlg", None),
            post_ui=self._post_ui,
            app_post_ui=self._post_ui,
            begin_own_replace=self._hub_begin_own_replace,
            end_own_replace=self._hub_end_own_replace,
            is_own_replace_inflight=self._hub_is_own_replace_inflight,
            get_hub_creds=lambda: (
                str(self._hub_cfg(create=False, side_effects=False).get("url") or "").strip(),
                self._hub_get_raw_api_key(),
            ),
            resolve_names=hub_keys_dialog.resolve_character_names_public,
        )
        if tab_host is not None and getattr(self, "_hub_room", None):
            tab_host.update_room_meta(self._hub_room, self._hub_state)

    def _hub_on_self_demoted(self) -> None:
        self._hub_me_info = None
        tab_host = getattr(self, "_hub_tab_host", None)
        setup_dlg = getattr(tab_host, "_setup_dlg", None) if tab_host is not None else None
        if setup_dlg is not None and setup_dlg.exists():
            try:
                setup_dlg._refresh_fc_keys_button()
            except Exception:
                pass

    def _hub_clear_stale_auth_text(self) -> None:
        for obj in (getattr(self, "_hub_panel", None), getattr(self, "_hub_tab_host", None)):
            if obj is None:
                continue
            try:
                ap = getattr(obj, "active_panel", None) or obj
                lbl = getattr(ap, "_msg_lbl", None)
                cur_msg = str(lbl.cget("text") or "") if lbl is not None else ""
                if "did not accept your fc key" in cur_msg.lower():
                    obj.set_message("", FG_DIM)
            except Exception:
                pass

    def _hub_close_prev_own_key_once_dlg(self, *, hub_url: str = "") -> None:
        # E8(d): Only close an earlier unsaved key window if it belongs to the same hub URL.
        prev = getattr(self, "_hub_own_key_once_dlg", None)
        if prev is None:
            return
        try:
            if not prev.exists():
                self._hub_own_key_once_dlg = None
                return
        except Exception:
            self._hub_own_key_once_dlg = None
            return
        want = str(hub_url or "").strip()
        prev_url = str(getattr(prev, "_hub_url", "") or "").strip()
        if want and prev_url and prev_url != want:
            return
        self._hub_own_key_once_dlg = None
        try:
            prev.close()
        except Exception:
            pass

    def _hub_active_keys_dlg(self, fallback: Any = None) -> Any:
        cur = getattr(self, "_hub_keys_dlg", None)
        if cur is not None:
            try:
                if cur.exists():
                    return cur
            except Exception:
                pass
        if fallback is not None:
            try:
                if fallback.exists():
                    return fallback
            except Exception:
                pass
        return None

    def _hub_on_own_key_replace_failed(
        self, message: str, dialog: Any = None, expected_url: str = ""
    ) -> None:
        # E8(b): Free buttons ONLY in the dialog that started the request, and write
        # failure status into the active dialog ONLY if its hub URL matches.
        if dialog is not None:
            try:
                if dialog.exists():
                    dialog._set_busy(False)
            except Exception:
                pass
        active = self._hub_active_keys_dlg(dialog)
        if active is not None:
            exp_u = str(expected_url or "").strip()
            act_u = str(getattr(active, "_hub_url", "") or "").strip()
            if exp_u and act_u and act_u != exp_u:
                return
            try:
                active._set_status(str(message or ""), FG_RED)
            except Exception:
                pass

    def _hub_on_own_key_replaced(
        self,
        new_raw_key: str,
        *,
        dialog: Any = None,
        callsign: str = "",
        group_name: str = "",
        expected_url: str = "",
        expected_old_key: str = "",
    ) -> bool:
        """Persist a replaced own FC key, activate it on the hub, restart SSE, and rotate own codes."""
        raw_key = str(new_raw_key or "").strip()
        if not raw_key:
            return False
        cfg = self._hub_cfg(create=True)
        url = str(cfg.get("url") or "").strip()
        cur_raw_key = self._hub_get_raw_api_key()
        active_dlg = self._hub_active_keys_dlg(dialog)

        # N3(b): If the user switched to another hub or key while the request was
        # in flight, do NOT overwrite the new hub's config — show the key window.
        exp_url = str(expected_url or "").strip()
        exp_old = str(expected_old_key or "").strip()
        if (exp_url and url != exp_url) or (exp_old and cur_raw_key != exp_old):
            if dialog is not None:
                try:
                    if dialog.exists():
                        dialog._set_busy(False)
                except Exception:
                    pass
            if active_dlg is not None:
                act_u = str(getattr(active_dlg, "_hub_url", "") or "").strip()
                if active_dlg is dialog or (exp_url and act_u == exp_url) or (not act_u):
                    try:
                        active_dlg._set_status(
                            "Hub changed while waiting. Copy your new key from the window.",
                            FG_ORANGE,
                        )
                    except Exception:
                        pass
            import hub_keys_dialog
            # E8(d): Close any earlier unsaved key window only for the same hub URL.
            self._hub_close_prev_own_key_once_dlg(hub_url=exp_url or url)
            # N3(c): Always parent unsaved key window to self.root so closing FC keys keeps it open.
            self._hub_own_key_once_dlg = hub_keys_dialog.KeyOnceDialog(
                self.root,
                callsign=callsign,
                api_key=raw_key,
                hub_url=exp_url or url,
                group_name=group_name,
                save_failed=True,
                copy_text=(getattr(active_dlg or dialog, "_copy_text_cb", None)),
            )
            return False

        cfg["fc_api_key"] = dpapi_helper.protect_secret(raw_key)
        self._hub_auth_failed = False
        self._hub_key_unreadable = False
        self._hub_last_error_msg = ""
        self._hub_last_error_color = FG_DIM
        self._hub_client.configure(url, raw_key)

        # N3(a): Always drop ALL saved fc_codes and any code on the open room
        # (even if not owned by us) so a dead invite can never be copied.
        self._hub_saved_fc_codes.clear()
        cfg.pop("fc_codes", None)

        room = getattr(self, "_hub_room", None)
        cur_rid = ""
        cur_is_owned = False
        if isinstance(room, dict) and room.get("room_id"):
            if room.get("fc_code"):
                room["fc_code"] = ""
            if not _hub_is_cofc_token_room(room):
                cur_rid = str(room["room_id"])
                cur_is_owned = bool(room.get("is_owner"))
                # N2: Advance stream gen ONLY when we are actually going to restart the stream.
                if self._hub_is_enabled():
                    self._hub_stream_gen = getattr(self, "_hub_stream_gen", 0) + 1
                if cur_is_owned:
                    room["_fc_code_needs_rotate"] = True

        try:
            saved_ok = bool(self._save_config())
        except Exception:
            log.warning("[hub] failed saving replaced own FC key", exc_info=True)
            saved_ok = False

        tab_host = getattr(self, "_hub_tab_host", None)
        setup_dlg = getattr(tab_host, "_setup_dlg", None) if tab_host is not None else None
        if setup_dlg is not None and setup_dlg.exists():
            try:
                setup_dlg._token_var.set(raw_key)
            except Exception:
                pass
        self._hub_clear_stale_auth_text()
        self._hub_restore_normal_badge()
        self._hub_refresh_motd_preview()
        if tab_host is not None and isinstance(room, dict) and room.get("room_id"):
            tab_host.update_room_meta(room, self._hub_state)

        if not saved_ok:
            if active_dlg is not None:
                try:
                    active_dlg._set_busy(False)
                    active_dlg._set_status(
                        "New key could not be saved. Copy it from the window.", FG_RED
                    )
                except Exception:
                    pass
            import hub_keys_dialog
            # E8(d): Close any earlier unsaved key window only for the same hub URL.
            self._hub_close_prev_own_key_once_dlg(hub_url=url)
            # N3(c): Always parent to self.root so closing FC keys keeps it open.
            self._hub_own_key_once_dlg = hub_keys_dialog.KeyOnceDialog(
                self.root,
                callsign=callsign,
                api_key=raw_key,
                hub_url=url,
                group_name=group_name,
                save_failed=True,
                copy_text=(getattr(active_dlg or dialog, "_copy_text_cb", None)),
            )
        else:
            # E8(c): Save succeeded -> close any earlier dead-key window for this same hub.
            self._hub_close_prev_own_key_once_dlg(hub_url=url)
            if active_dlg is not None:
                try:
                    active_dlg._set_busy(False)
                    active_dlg._set_status("New key saved to your Hub Setup.", FG_GREEN)
                except Exception:
                    pass

        # K1: Zero network when hub is switched off; pending key stays ready on the hub.
        if not self._hub_is_enabled():
            return saved_ok

        if cur_rid:
            self._hub_state = "connecting"
            self._hub_set_badge("HUB: ...", FG_YELLOW)
        my_fc_id = str(getattr(self, "_hub_my_fc_id", "") or "").strip()

        def _activate_and_rotate() -> None:
            # First request with the pending key promotes it on the hub atomically.
            try:
                self._hub_client.me()
            except Exception as exc:
                log.debug("[hub] pending own key activation call failed: %s", type(exc).__name__)
            if cur_rid:
                self._post_ui(self._hub_restart_stream_after_own_key, cur_rid, raw_key, dialog)
            else:
                self._post_ui(self._hub_refresh_keys_dlg_if_open, dialog)

            target_rids: list[str] = []
            if cur_rid and cur_is_owned:
                target_rids.append(cur_rid)
            try:
                for r in self._hub_client.list_rooms():
                    if not isinstance(r, dict):
                        continue
                    r_id = str(r.get("room_id") or "").strip()
                    owner_id = str(r.get("owner_fc_id") or "").strip()
                    if r_id and my_fc_id and owner_id == my_fc_id and r_id not in target_rids:
                        target_rids.append(r_id)
            except Exception as exc:
                log.debug("[hub] list_rooms during own key rotate skipped: %s", type(exc).__name__)

            for r_id in target_rids:
                new_code = ""
                for attempt in range(2):
                    try:
                        res = self._hub_client.rotate_secret(r_id)
                        new_code = str((res or {}).get("fc_code") or "").strip() if isinstance(res, dict) else ""
                        if new_code:
                            break
                    except Exception as exc:
                        log.debug(
                            "[hub] rotate_secret attempt %d failed for room %s: %s",
                            attempt + 1, r_id, type(exc).__name__,
                        )
                    if attempt == 0:
                        time.sleep(0.5)
                if new_code:
                    self._post_ui(self._hub_apply_own_rotated_code, r_id, new_code)
                elif r_id == cur_rid:
                    self._post_ui(self._hub_on_own_rotate_failed, r_id)

        threading.Thread(target=_activate_and_rotate, daemon=True, name="hub-own-rotate").start()
        return saved_ok

    def _hub_restart_stream_after_own_key(self, rid: str, raw_key: str, dialog: Any) -> None:
        if self._hub_is_enabled() and self._hub_matches_room(rid) and self._hub_room:
            if not _hub_is_cofc_token_room(self._hub_room):
                self._hub_start_room_stream(rid, raw_key)
        self._hub_refresh_keys_dlg_if_open(dialog)

    def _hub_refresh_keys_dlg_if_open(self, dialog: Any = None) -> None:
        # D6(a): Always reload the currently open FC keys window if any.
        target = self._hub_active_keys_dlg(dialog)
        if target is not None:
            try:
                if getattr(target, "_hub_admin", False):
                    # E8(a): Keep whichever group is selected when the answer arrives.
                    target._load_groups(select_org_id="", preserve_status=True)
                else:
                    target._load_keys(preserve_status=True)
            except Exception:
                pass

    def _hub_on_own_rotate_failed(self, rid: str) -> None:
        if not self._hub_matches_room(rid) or not self._hub_room:
            return
        self._hub_room["_fc_code_needs_rotate"] = True
        self._hub_room["fc_code"] = ""
        tab_host = getattr(self, "_hub_tab_host", None)
        msg = "Could not make a new co-FC code. Click New co-FC code."
        if tab_host is not None:
            tab_host.update_room_meta(self._hub_room, self._hub_state)
            tab_host.set_message(msg, FG_ORANGE)
        elif self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(self._hub_room, self._hub_state)
            self._hub_panel.set_message(msg, FG_ORANGE)

    def _hub_apply_own_rotated_code(self, rid: str, new_code: str) -> None:
        self._hub_save_fc_code(rid, new_code)
        if not self._hub_matches_room(rid) or not self._hub_room:
            return
        self._hub_room["fc_code"] = new_code
        self._hub_room.pop("_fc_code_needs_rotate", None)
        tab_host = getattr(self, "_hub_tab_host", None)
        if tab_host is not None:
            tab_host.update_room_meta(self._hub_room, self._hub_state)
        elif self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(self._hub_room, self._hub_state)

    def _hub_hydrate_panel(self, panel) -> None:
        if hasattr(panel, "set_calls_hotkey_hint"):
            panel.set_calls_hotkey_hint(bool(self._hub_get_calls_hotkey()))
        if self._hub_room:
            panel.update_room_meta(self._hub_room, self._hub_state)
        if getattr(self, "_hub_pending_own_fleet", None) is not None:
            fn = getattr(panel, "set_own_fleet_banner", None)
            if callable(fn):
                fn(True)
        cynos = getattr(self, "_hub_active_cynos", None)
        if isinstance(cynos, dict):
            now_m = time.monotonic()
            for key, info in list(cynos.items()):
                if (now_m - float(info["lit_mono"])) >= 600.0:
                    del cynos[key]
                else:
                    panel.set_cyno_active(
                        info["pilot"],
                        system=info.get("system", ""),
                        generator=info.get("generator", ""),
                        lit_mono=info["lit_mono"],
                    )
        snap_at = getattr(self, "_hub_snapshot_at", None)
        if (
            self._hub_latest_snapshot
            and self._hub_state == "connected"
            and snap_at is not None
            and (time.monotonic() - snap_at) <= 30.0
        ):
            panel.update_snapshot(self._hub_latest_snapshot)
        elif (
            self._hub_room
            and isinstance(self._hub_latest_snapshot, dict)
            and self._hub_latest_snapshot.get("status", "open") == "open"
            and self._hub_supports_fast_calls()
            and getattr(panel, "_calls_strip", None) is not None
        ):
            panel._calls_strip.set_connected(True)
            if "message_reach" in self._hub_latest_snapshot:
                panel._calls_strip.update_reach(self._hub_latest_snapshot.get("message_reach"))
        if getattr(self, "_hub_key_unreadable", False):
            panel.set_message("Enter your hub key again in Hub > Setup.", FG_ORANGE)
        elif getattr(self, "_hub_roster_sync_pending_motd", False):
            panel.set_message(self._hub_pending_roster_message(), FG_ORANGE)
        elif not self._hub_room and getattr(self, "_hub_closed_notice", ""):
            panel.set_message(self._hub_closed_notice, FG_ORANGE)
        elif not self._hub_room and getattr(self, "_hub_last_error_msg", ""):
            panel.set_message(
                self._hub_last_error_msg,
                getattr(self, "_hub_last_error_color", FG_RED) or FG_RED,
            )
        elif not self._hub_room and getattr(self, "_hub_auth_failed", False):
            panel.set_message("The hub did not accept your FC key. Open Hub > Setup and enter it again.", FG_RED)
        buf = getattr(self, "_hub_event_buffer", None)
        if buf:
            for ev_line in list(buf):
                panel.append_event_line(ev_line)
        last_fc = getattr(self, "_hub_last_fit_compliance", None)
        if last_fc is not None:
            panel.set_fit_compliance(last_fc, on_click=self._hub_show_fit_mismatches)

    def _hub_set_enabled(self, enabled: bool) -> bool:
        """Enable or disable the Hub tab, watcher, and badge. Returns False if cancelled."""
        tab_host = getattr(self, "_hub_tab_host", None)
        if enabled:
            cfg = self._hub_cfg(create=True)
            cfg["enabled"] = True
            try:
                self._save_config()
            except Exception:
                log.warning("[hub] failed to save hub enabled state", exc_info=True)
            if tab_host is not None:
                has_url = bool(str(self._hub_cfg(create=False, side_effects=False).get("url") or "").strip())
                tab_host.set_enabled(True, prefer_embedded=(not has_url))
            self._hub_restore_normal_badge()
            self._hub_start_fleet_log_watch()
            self._member_sync()
            if tab_host is not None:
                tab_host.bring_to_front()
                if not str(self._hub_cfg(create=False, side_effects=False).get("url") or "").strip():
                    tab_host.open_setup()
            room = getattr(self, "_hub_room", None)
            if room and not bool(self._hub_client.is_streaming):
                rid = str(room.get("room_id") or "").strip()
                if rid:
                    if _hub_is_cofc_token_room(room):
                        tok = str(getattr(self, "_hub_room_token_override", "") or "").strip()
                        if not tok:
                            if room.get("is_cofc_session"):
                                self._cofc_quiet_detach(rid)
                                return True
                            self._hub_detach_room(mark_ended=False)
                            self._hub_set_badge("HUB: check key", FG_ORANGE)
                            msg = "Co-FC session secret missing. Paste the co-FC invite to rejoin."
                            if tab_host is not None:
                                tab_host.set_message(msg, FG_ORANGE)
                            panel = getattr(self, "_hub_panel", None)
                            if panel is not None and panel.exists():
                                panel.set_message(msg, FG_ORANGE)
                            return True
                    else:
                        raw_stored = str(
                            self._hub_cfg(create=True).get("fc_api_key") or ""
                        ).strip()
                        tok, key_ok = dpapi_helper.unprotect_secret_checked(raw_stored)
                        tok = tok.strip()
                        if not key_ok and raw_stored.startswith("dpapi:"):
                            self._hub_key_unreadable = True
                            self._hub_notify_key_unreadable()
                            return True
                        if not tok:
                            self._hub_state = "unconfigured"
                            self._hub_set_badge("HUB: set up", FG_DIM)
                            if tab_host is not None:
                                tab_host.update_room_meta(room, "unconfigured")
                            return True
                    self._hub_state = "connecting"
                    self._hub_set_badge("HUB: ...", FG_YELLOW)
                    if tab_host is not None:
                        tab_host.update_room_meta(room, "connecting")
                    self._hub_start_room_stream(rid, tok)
            return True

        room = getattr(self, "_hub_room", None)
        if room:
            from tkinter import messagebox
            parent = getattr(self, "root", None)
            is_owner = bool(room.get("is_owner", False))
            if is_owner:
                ans = messagebox.askyesnocancel(
                    "Turn off fleet hub",
                    "A hub room is currently open.\n\n"
                    "Close the room for everyone?\n\n"
                    "Yes: Close the room for everyone and turn off the hub\n"
                    "No: Keep the room open on the hub (disconnect locally)\n"
                    "Cancel: Keep the hub on",
                    parent=parent,
                )
                if ans is None:
                    return False
                if ans is True:
                    self._hub_client.stop_stream()
                    self._hub_close_room()
                else:
                    self._hub_leave_room()
            else:
                ans = messagebox.askyesno(
                    "Turn off fleet hub",
                    "Leave the hub room and turn off the hub?",
                    parent=parent,
                )
                if not ans:
                    return False
                self._hub_leave_room()

        cfg = self._hub_cfg(create=True)
        cfg["enabled"] = False
        try:
            self._save_config()
        except Exception:
            log.warning("[hub] failed to save hub disabled state", exc_info=True)
        self._member_cancel_tick()
        self._member_sync()
        for toast in list(getattr(self, "_member_active_toasts", ()) or ()):
            try:
                toast.dismiss()
            except Exception:
                pass
        self._hub_cancel_fleet_log_watch()
        self._hub_cancel_auto_retry()
        self._cofc_cancel_timer()
        self._hub_stop_calls_hotkeys()
        self._hub_cancel_call_queue_drain()
        self._hub_close_calls_dialogs()
        self._hub_close_fc_keys_dialog()
        self._hub_me_info = None
        resolver = getattr(self, "_hub_intel_aff_resolver", None)
        if resolver is not None:
            try:
                resolver.stop()
            except Exception:
                pass
        store = getattr(self, "_hub_intel_reports_store", None)
        if store is not None:
            try:
                store.flush_save(self._hub_intel_state_path())
            except Exception:
                pass
        if tab_host is not None:
            tab_host.set_enabled(False)
        self._hub_restore_normal_badge()
        return True

    def _hub_open_panel(self) -> None:
        tab_host = getattr(self, "_hub_tab_host", None)
        if tab_host is not None:
            if not self._hub_is_enabled():
                return
            tab_host.bring_to_front()
            return
        from hub_telemetry_panel import HubTelemetryPanel
        panel = getattr(self, "_hub_panel", None)
        if panel is not None and panel.exists():
            panel.bring_to_front()
            return
        cbs = self._hub_build_callbacks(on_close=lambda: setattr(self, "_hub_panel", None))
        self._hub_panel = HubTelemetryPanel(self.root, cbs)
        self._hub_hydrate_panel(self._hub_panel)

    # -- room lifecycle -----------------------------------------------------

    def _hub_start_or_join_room(
        self,
        eve_fleet_id: int | None = None,
        room_id: str = "",
        token_override: str = "",
        _auto_created: bool = False,
        boss_auth: Any = None,
    ) -> None:
        if _auto_created and not self._hub_is_enabled():
            self._hub_auto_inflight = False
            return
        if not _auto_created and not room_id:
            if getattr(self, "_hub_manual_open_inflight", False):
                return
            if (
                eve_fleet_id is None
                and self._hub_room
                and self._hub_room.get("eve_fleet_id") is None
                and not _hub_is_cofc_token_room(self._hub_room)
            ):
                code = str(self._hub_room.get("member_code") or "")
                if self._hub_panel and self._hub_panel.exists():
                    self._hub_panel.set_message(f"Room already open ({code}).", FG_ORANGE)
                return
        if not _auto_created:
            self._hub_cancel_auto_retry()
            self._hub_closed_notice = ""
            self._hub_closed_notice_fleet_id = None
            self._hub_auto_retry_fleet_id = None
            self._hub_left_fleet_id_set().clear()
            self._cofc_get_linker().clear_left_fleets()
            if eve_fleet_id is not None:
                try:
                    fid_int = int(eve_fleet_id)
                    closed, disbanded, suppressed = self._hub_fleet_id_sets()
                    closed.discard(fid_int)
                    disbanded.discard(fid_int)
                    suppressed.discard(fid_int)
                    self._hub_disband_grace().pop(fid_int, None)
                except (TypeError, ValueError):
                    pass
        cfg = self._hub_cfg()
        url = str(cfg.get("url") or "").strip()
        saved_tok = str(cfg.get("fc_api_key") or "").strip()
        using_room_secret = bool(room_id and str(token_override or "").strip())
        tok = str(token_override).strip() if using_room_secret else saved_tok
        if not url or not tok:
            self._hub_auto_inflight = False
            if not _auto_created and not room_id:
                self._hub_manual_open_inflight = False
            if not using_room_secret and getattr(self, "_hub_key_unreadable", False):
                self._hub_notify_key_unreadable()
            else:
                self._hub_set_badge("HUB: set up", FG_ORANGE)
                if self._hub_panel and self._hub_panel.exists():
                    self._hub_panel.set_message("Set Hub URL and Org FC Key first.", FG_ORANGE)
            return
        if not hub_client.is_https_or_loopback(url):
            self._hub_room_error(
                "Hub URL must use https:// (http:// allowed only for localhost)",
                is_cofc_join=using_room_secret,
                auto_created=_auto_created,
            )
            return
        self._hub_client.configure(url, saved_tok)
        self._hub_toasts.set_enabled(bool(cfg.get("toasts_enabled", False)))
        fc_char = ""
        auth = self._hub_active_boss_auth(boss_auth)
        if auth is not None:
            fc_char = str(getattr(auth, "character_name", "") or "")
        prefix = "".join(
            ch for ch in str(cfg.get("motd_prefix") or "MC").strip().upper() if ch.isalnum()
        )[:8] or "MC"
        if not using_room_secret or not self._hub_room:
            self._hub_set_badge("HUB: ...", FG_YELLOW)
        if not _auto_created and not room_id:
            self._hub_manual_open_inflight = True

        def _work() -> None:
            try:
                if room_id:
                    snap = self._hub_client.get_snapshot(room_id, token_override=tok)
                    meta = {
                        "room_id": snap.get("room_id", room_id),
                        "member_code": snap.get("member_code", ""),
                        "fc_code": None,
                        "eve_fleet_id": snap.get("eve_fleet_id"),
                        "owner_fc_id": str(snap.get("owner_fc_id") or ""),
                        "is_owner": snap.get("is_owner") if isinstance(snap.get("is_owner"), bool) else None,
                        "can_manage_roles": snap.get("can_manage_roles") if isinstance(snap.get("can_manage_roles"), bool) else None,
                        "is_cofc_secret": using_room_secret,
                        "is_cofc_session": False,
                        "_joined_by_room_id": bool(room_id),
                        "_auto_created": _auto_created,
                        "_created": False,
                    }
                    self._post_ui(self._hub_room_ready, meta, snap, tok)
                else:
                    res = self._hub_client.create_or_join_room(
                        eve_fleet_id=eve_fleet_id,
                        fc_character=fc_char,
                        motd_prefix=prefix,
                        manual=not _auto_created,
                    )
                    meta = {
                        "room_id": res["room_id"],
                        "member_code": res.get("member_code", ""),
                        "fc_code": res.get("fc_code"),
                        "eve_fleet_id": res.get("eve_fleet_id"),
                        "owner_fc_id": str(res.get("owner_fc_id") or ""),
                        "is_owner": res.get("is_owner") if isinstance(res.get("is_owner"), bool) else None,
                        "can_manage_roles": res.get("can_manage_roles") if isinstance(res.get("can_manage_roles"), bool) else None,
                        "is_cofc_secret": False,
                        "is_cofc_session": False,
                        "_joined_by_room_id": False,
                        "_auto_created": _auto_created,
                        "_created": bool(res.get("created")),
                    }
                    self._post_ui(self._hub_room_ready, meta, None, tok)
            except Exception as exc:
                _err_msg = str(exc)
                _err_status = getattr(exc, "status", 0)
                _err_code = str(getattr(exc, "code", "") or "")
                self._post_ui(
                    lambda m=_err_msg, s=_err_status, c=using_room_secret, a=_auto_created, f=eve_fleet_id, ec=_err_code:
                        self._hub_room_error(m, s, c, auto_created=a, fleet_id=f, err_code=ec)
                )

        threading.Thread(target=_work, daemon=True, name="hub-room-open").start()

    def _hub_start_room_stream(self, rid: str, token: str) -> None:
        self._hub_stream_gen = getattr(self, "_hub_stream_gen", 0) + 1
        sgen = self._hub_stream_gen
        self._hub_client.start_stream(
            rid,
            token_override=token,
            client_id=str(getattr(self, "_fleet_view_client_id", "") or ""),
            on_snapshot=lambda s, _rid=rid: self._post_ui(self._hub_apply_snapshot, s, _rid),
            on_scout_intel=lambda i, _rid=rid: self._post_ui(self._hub_on_scout_intel, i, _rid),
            on_scout_episode=lambda e, _rid=rid: self._hub_on_scout_episode(e, _rid),
            on_intel_report=lambda r, _rid=rid: self._post_ui(self._hub_on_intel_report, r, _rid),
            on_discrete_event=lambda ev, _rid=rid: self._post_ui(self._hub_on_discrete_event, ev, _rid),
            on_room_closed=lambda c, _rid=rid: self._post_ui(self._hub_on_room_closed, c, _rid),
            on_secret_rotated=lambda d, _rid=rid: self._post_ui(self._hub_on_secret_rotated, d, _rid),
            on_role_command=lambda cmd, _rid=rid: self._post_ui(self._hub_on_role_command, cmd, _rid),
            on_fleet_command=lambda cmd, _rid=rid: self._post_ui(self._hub_on_fleet_command, cmd, _rid),
            on_fleet_command_done=lambda ev, _rid=rid: self._post_ui(self._hub_on_fleet_command_done, ev, _rid),
            on_state=lambda st, _rid=rid, _g=sgen: self._post_ui(self._hub_on_stream_state, st, _rid, _g),
        )

    def _hub_room_ready(
        self, meta: dict[str, Any], initial_snap: dict[str, Any] | None, token: str
    ) -> None:
        self._hub_auto_inflight = False
        old_rid = str((getattr(self, "_hub_room", None) or {}).get("room_id") or "")
        if old_rid and old_rid != str(meta.get("room_id") or ""):
            fleet_view_wiring.clear_mirror(self)
            self._fleet_view_doc_fits_ver = 0
            self._hub_doctrine_fits_payload = None
            ls = getattr(self, "_links_sync", None)
            if ls is not None:
                ls.clear_room()
        if (
            not meta.get("_auto_created")
            and not _hub_is_cofc_token_room(meta)
            and not meta.get("_auto_linked")
        ):
            self._hub_manual_open_inflight = False
        self._hub_cancel_auto_retry()
        self._hub_auto_retry_after = 0.0
        self._hub_auto_retry_fleet_id = None

        if not self._hub_is_enabled():
            rid = str(meta.get("room_id") or "").strip()
            if meta.get("_created") and rid and not _hub_is_cofc_token_room(meta):
                tok_override = str(token or "").strip()

                def _close_aborted() -> None:
                    try:
                        self._hub_client.close_room(
                            rid, disband=False, aborted=True, token_override=tok_override
                        )
                    except Exception:
                        log.debug("[hub] best-effort close of aborted room %s failed", rid, exc_info=True)

                threading.Thread(
                    target=_close_aborted, daemon=True, name="hub-close-aborted"
                ).start()
            self._hub_detach_room(mark_ended=False)
            return

        # R6: If an auto-created room returns after the fleet changed or ended,
        # detach cleanly instead of attaching the stale room.
        if meta.get("_auto_created") and meta.get("eve_fleet_id") is not None:
            cur_boss_auth = getattr(self, "_hub_boss_auth", None)
            if cur_boss_auth is not None:
                cur_fleet = getattr(self, "_hub_last_roster_fleet_id", None)
            elif hasattr(self, "_last_polled_fleet_id"):
                cur_fleet = getattr(self, "_last_polled_fleet_id")
            else:
                cur_fleet = getattr(self, "_hub_last_roster_fleet_id", None)
            try:
                stale = cur_fleet is None or int(cur_fleet) != int(meta["eve_fleet_id"])
            except (TypeError, ValueError):
                stale = True
            if stale:
                log.info(
                    "[hub] discarding stale auto-created room %s for fleet %s (current=%s)",
                    meta.get("room_id"), meta.get("eve_fleet_id"), cur_fleet,
                )
                self._hub_detach_room(mark_ended=False)
                cfg = self._hub_cfg()
                closed, _disbanded, _suppressed = self._hub_fleet_id_sets()
                if (
                    self._hub_is_enabled()
                    and cur_fleet is not None
                    and cfg.get("auto_create_room", True)
                    and int(cur_fleet) not in closed
                ):
                    self._hub_auto_inflight = True
                    self._hub_start_or_join_room(
                        eve_fleet_id=int(cur_fleet),
                        _auto_created=True,
                        boss_auth=cur_boss_auth,
                    )
                return

        rid = str(meta["room_id"])
        is_cofc = _hub_is_cofc_token_room(meta)

        # R11: Persist new co-FC secret encrypted via DPAPI, or restore on rejoin.
        if meta.get("fc_code"):
            self._hub_save_fc_code(rid, str(meta["fc_code"]))
        elif not is_cofc:
            restored = self._hub_get_saved_fc_code(rid)
            if restored:
                meta["fc_code"] = restored

        # R26: Record our FC identity when known and compute is_owner.
        owner_id = str(meta.get("owner_fc_id") or "")
        if owner_id and (meta.get("_created") or meta.get("is_owner") is True) and not is_cofc:
            self._hub_my_fc_id = owner_id
        if is_cofc:
            meta["is_owner"] = False
            meta["can_manage_roles"] = False
        elif isinstance(meta.get("is_owner"), bool):
            pass
        elif owner_id and self._hub_my_fc_id:
            meta["is_owner"] = (self._hub_my_fc_id == owner_id)
        else:
            meta["is_owner"] = False
        if not isinstance(meta.get("can_manage_roles"), bool):
            meta["can_manage_roles"] = bool(meta["is_owner"])

        prev_room = getattr(self, "_hub_room", None)
        old_rid = str(prev_room.get("room_id") or "") if isinstance(prev_room, dict) else ""
        self._hub_auth_failed = False
        self._hub_last_error_msg = ""
        self._hub_last_error_color = FG_DIM
        self._hub_closed_notice = ""
        self._hub_closed_notice_fleet_id = None
        self._hub_room = meta
        if rid != old_rid:
            cq = getattr(self, "_hub_call_queue", None)
            if cq is not None:
                cq.drop_other_rooms(rid)
                if not cq.has_pending():
                    self._hub_cancel_call_queue_drain()
                    self._hub_set_calls_waiting(False)
            self._hub_cancel_role_publish()
            self._hub_role_last_published_json = ""
            self._hub_role_publish_dirty = False
            self._hub_cofc_role_state = None
            self._hub_role_cmd_history.clear()
            self._hub_role_pending_done_cmds.clear()
            self._hub_role_cmd_inflight = False
            self._hub_role_cmd_gen = getattr(self, "_hub_role_cmd_gen", 0) + 1
            self._hub_awaiting_role_adopt = False
            self._hub_set_role_cofc_activity("")
        self._hub_sync_intel_share_ui()

        # D1: Run the 3-rule origin transition on BOTH rid != old_rid AND rid == old_rid
        # (Start/Join for the SAME room at hand-over must never empty the fleet's roles).
        entering_cofc = not bool(meta.get("can_manage_roles", False))
        wl = getattr(self, "_role_waiting", None) or getattr(self, "_hub_role_waiting", None)
        if wl is not None:
            export_fn = getattr(self, "_export_role_slots_for_save", None)
            live_slots = export_fn() if callable(export_fn) else []
            saved_slots = getattr(wl, "saved_slots", None) or []
            own_slots = getattr(wl, "own_slots", None) or []
            has_hub_rs = isinstance(initial_snap, dict) and isinstance(initial_snap.get("role_state"), dict)
            tr = role_signup.plan_role_list_transition(
                origin=getattr(wl, "origin", "own"),
                origin_room_id=getattr(wl, "origin_room_id", ""),
                saved_room_id=getattr(wl, "room_id", ""),
                fleet_room_id=getattr(wl, "fleet_room_id", ""),
                has_live_slots=bool(live_slots),
                has_saved_slots=bool(saved_slots),
                has_own_slots=bool(own_slots),
                event=("enter_unmanaged_room" if entering_cofc else "manage_room"),
                room_id=rid,
                is_owner=bool(meta.get("is_owner", False)),
                has_hub_state=has_hub_rs,
            )
            if tr["stash"] == "live" and live_slots:
                wl.set_own_slots(live_slots)
            elif tr["stash"] == "saved" and saved_slots:
                wl.set_own_slots(saved_slots)

            persisted_rid = getattr(wl, "room_id", "") or getattr(wl, "queue_room_id", "")
            switching_room = bool(
                (old_rid and old_rid != rid)
                or (not old_rid and persisted_rid and persisted_rid != rid and not wl.has_session_signups)
            )
            if switching_room and rid != old_rid:
                wl.reset_all()
            if tr["clear_saved_slots"]:
                wl.set_saved_slots([])
            if tr["clear_live"]:
                clear_fn = getattr(self, "_clear_live_role_slots_widgets", None)
                if callable(clear_fn):
                    clear_fn()
            if tr["restore_own"]:
                own_now = wl.own_slots
                if own_now:
                    restore_fn = getattr(self, "_restore_role_slots_from_save", None)
                    if callable(restore_fn):
                        try:
                            restore_fn(own_now)
                        except Exception:
                            log.debug("[hub] failed to restore own role slots", exc_info=True)
            if tr["clear_own_slots"]:
                wl.set_own_slots([])
            if tr["restore_saved_if_live_empty"]:
                s_now = getattr(wl, "saved_slots", None)
                if s_now and not getattr(self, "_role_slots", None):
                    restore_fn = getattr(self, "_restore_role_slots_from_save", None)
                    if callable(restore_fn):
                        try:
                            restore_fn(s_now)
                        except Exception:
                            log.debug("[hub] failed to restore role slots", exc_info=True)
            if tr["adopt_hub"] and has_hub_rs:
                adopt_fn = getattr(self, "_adopt_hub_role_state", None)
                if callable(adopt_fn):
                    adopt_fn(
                        initial_snap.get("role_state"),
                        initial_snap.get("role_signups") if isinstance(initial_snap.get("role_signups"), list) else None,
                        initial_snap.get("role_leaves") if isinstance(initial_snap.get("role_leaves"), list) else None,
                    )
            self._hub_awaiting_role_adopt = bool(tr["await_adopt"])
            if hasattr(wl, "set_origin"):
                wl.set_origin(tr["new_origin"], tr["new_origin_room_id"])
            if hasattr(wl, "set_fleet_room_id"):
                wl.set_fleet_room_id(tr["new_fleet_room_id"])
            set_rid = getattr(wl, "set_room_id", None)
            if callable(set_rid):
                set_rid(rid)
            if hasattr(wl, "set_queue_room_id"):
                wl.set_queue_room_id("")
            self._hub_role_slots_restored = True
            self._hub_save_role_waiting_state()
            if tr["show_cofc_view"]:
                self._hub_enter_cofc_role_view()
            else:
                self._hub_exit_cofc_role_view()
        else:
            if entering_cofc:
                self._hub_enter_cofc_role_view()
            else:
                self._hub_exit_cofc_role_view()
        ref_fn = getattr(self, "_refresh_role_waiting_ui", None)
        if callable(ref_fn):
            try:
                ref_fn()
            except Exception:
                pass
        self._hub_room_token_override = token if is_cofc else ""
        self._hub_auto_fleet_id = meta.get("eve_fleet_id")
        self._hub_pending_bind_fleet_id = None
        self._hub_bind_forbidden_room_id = ""
        self._hub_roster_forbidden_room_id = ""
        self._hub_roster_retry_after = 0.0
        if initial_snap is not None:
            self._hub_latest_snapshot = initial_snap
            self._hub_snapshot_at = time.monotonic()
        elif rid != old_rid:
            self._hub_latest_snapshot = None
            self._hub_snapshot_at = None

        # S21: Hold back MOTD code for EVERY own room until roster is synced,
        # unless the hub snapshot already reports roster.synced == True.
        already_synced = bool(
            isinstance(initial_snap, dict)
            and (initial_snap.get("roster") or {}).get("synced") is True
        )
        room_fid = meta.get("eve_fleet_id")
        roster_fid = self._hub_last_roster_fleet_id
        has_matching_roster = False
        if not is_cofc and room_fid is not None and roster_fid is not None and self._hub_last_enriched_members:
            try:
                has_matching_roster = int(room_fid) == int(roster_fid)
            except (TypeError, ValueError):
                has_matching_roster = False
        if not is_cofc and not already_synced:
            self._hub_roster_synced_once = False
            self._hub_roster_sync_pending_motd = True
            if has_matching_roster:
                self._hub_push_roster_async(
                    rid,
                    list(self._hub_last_enriched_members),
                    is_initial_motd_gate=True,
                    eve_fleet_id=room_fid,
                )
        else:
            self._hub_roster_synced_once = already_synced
            self._hub_roster_sync_pending_motd = False

        code = meta.get("member_code") or ""
        if self._hub_roster_sync_pending_motd:
            self._hub_set_badge("HUB: waiting for fleet list", FG_ORANGE)
        else:
            self._hub_set_badge(f"HUB: {code}" if code else "HUB: ON", FG_GREEN)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(meta, "connecting")
            if self._hub_roster_sync_pending_motd:
                self._hub_panel.set_message(self._hub_pending_roster_message(), FG_ORANGE)
            else:
                self._hub_panel.set_message(f"Room ready ({code}).", FG_GREEN)
            if initial_snap is not None:
                self._hub_panel.update_snapshot(initial_snap)
        self._hub_refresh_motd_preview()
        if not is_cofc and already_synced:
            self._hub_maybe_embed_motd_async(room_fid, force=True)

        # R26: Resolve our fc_id via /fc/v1/me when joining an existing room.
        if not is_cofc and not self._hub_my_fc_id:
            def _fetch_me() -> None:
                try:
                    info = self._hub_client.me()
                except Exception as exc:
                    log.debug("[hub] /fc/v1/me skipped: %s", exc)
                    return
                if isinstance(info, dict):
                    self._post_ui(self._hub_apply_me, rid, info)

            threading.Thread(target=_fetch_me, daemon=True, name="hub-me").start()

        self._hub_start_room_stream(rid, token)

    def _hub_apply_me(self, expected_room_id: str, info: dict[str, Any]) -> None:
        fc_id = str(info.get("fc_id") or "").strip()
        if not fc_id:
            return
        self._hub_my_fc_id = fc_id
        if not self._hub_matches_room(expected_room_id):
            return
        room = self._hub_room
        if not room or _hub_is_cofc_token_room(room):
            return
        owner_id = str(room.get("owner_fc_id") or "")
        if owner_id:
            room["is_owner"] = (self._hub_my_fc_id == owner_id)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.update_room_meta(room, self._hub_state)

    def _hub_room_error(
        self,
        message: str,
        status: int = 0,
        is_cofc_join: bool = False,
        *,
        auto_created: bool = False,
        fleet_id: int | None = None,
        err_code: str = "",
    ) -> None:
        self._hub_auto_inflight = False
        if not auto_created and not is_cofc_join:
            self._hub_manual_open_inflight = False
        low = str(message or "").lower()
        code_low = str(err_code or "").strip().lower()
        if (
            auto_created
            and int(status or 0) == 409
            and (
                "closed" in low
                or code_low == "fleet_closed_by_owner"
                or "fleet_closed_by_owner" in low
            )
        ):
            self._hub_auto_retry_after = time.monotonic() + 60.0
            try:
                closed_fid: int | None = int(fleet_id) if fleet_id is not None else None
            except (TypeError, ValueError):
                closed_fid = None
            self._hub_auto_retry_fleet_id = closed_fid
            msg = _CLOSED_BY_HAND_MSG
            self._hub_closed_notice = msg
            self._hub_closed_notice_fleet_id = closed_fid
            log.info("[hub] auto-create waiting 60s for closed fleet %s", fleet_id)
            if not self._hub_room:
                self._hub_set_badge("HUB: --", FG_DIM)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message(msg, FG_ORANGE)
            return
        is_auth = int(status or 0) in (401, 403) or "refused" in low or "401" in low or "403" in low
        if is_cofc_join:
            # S6: Failed co-FC join must only display an error without breaking own room.
            log.warning("[hub] co-FC join failed (%s): %s", status, message)
            if self._hub_panel and self._hub_panel.exists():
                if is_auth:
                    self._hub_panel.set_message(
                        "Co-FC code was refused. Ask your FC for the code.", FG_RED
                    )
                else:
                    self._hub_panel.set_message(message, FG_RED)
            if self._hub_room:
                self._hub_restore_normal_badge()
            elif getattr(self, "_hub_key_unreadable", False):
                self._hub_set_badge("HUB: check key", FG_ORANGE)
            elif getattr(self, "_hub_auth_failed", False):
                self._hub_set_badge("HUB: check key", FG_RED)
            else:
                self._hub_set_badge("HUB: --", FG_DIM)
            return
        self._hub_auto_retry_after = time.monotonic() + _UNREACHABLE_RETRY_S
        self._hub_auto_retry_fleet_id = None
        if is_auth:
            self._hub_cancel_auto_retry()
            self._hub_last_error_msg = "The hub did not accept your FC key. Open Hub > Setup and enter it again."
            self._hub_last_error_color = FG_RED
            self._hub_set_badge("HUB: check key", FG_RED)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message("The hub did not accept your FC key. Open Hub > Setup and enter it again.", FG_RED)
            self._hub_auth_failed = True
            self._hub_refresh_motd_preview()
            log.warning("[hub] room auth failed (%s): %s", status, message)
            return
        if auto_created and _is_hub_unreachable_error(status, message):
            retry_msg = "Hub unreachable — retrying in 30s."
            self._hub_last_error_msg = retry_msg
            self._hub_last_error_color = FG_ORANGE
            log.warning("[hub] hub unreachable (%s): %s; retrying in 30s", status, message)
            self._hub_set_badge("HUB: RETRY", FG_ORANGE)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message(retry_msg, FG_ORANGE)
            if self._hub_cfg().get("auto_create_room", True):
                self._hub_schedule_auto_retry(_UNREACHABLE_RETRY_MS)
            return
        self._hub_last_error_msg = str(message or "")
        self._hub_last_error_color = FG_RED
        log.warning("[hub] room operation failed: %s", message)
        self._hub_set_badge("HUB: offline", FG_RED)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.set_message(message, FG_RED)

    def _hub_detach_room(self, mark_ended: bool = False, *, reason_state: str = "closed") -> None:
        """Stop local streaming and clear local room state without closing the room remotely."""
        room = self._hub_room
        tok_override = self._hub_room_token_override
        if mark_ended and room:
            rid = str(room["room_id"])
            threading.Thread(
                target=lambda: self._safe_rest(
                    self._hub_client.mark_fleet_ended, rid, token_override=tok_override
                ),
                daemon=True, name="hub-fleet-ended",
            ).start()
        self._hub_cancel_auto_retry()
        self._hub_client.stop_stream()
        self._hub_auto_fleet_id = None
        self._hub_roster_synced_once = False
        self._hub_roster_sync_pending_motd = False
        self._hub_roster_forbidden_room_id = ""
        self._hub_roster_retry_after = 0.0
        self._hub_pending_bind_fleet_id = None
        self._hub_bind_forbidden_room_id = ""
        self._hub_boss_auth = None
        self._hub_clear_pending_own_fleet()
        self._hub_clear_room_state(reason_state=reason_state)

    def _hub_leave_room(self) -> None:
        """Non-owner leave: detach locally without closing the room for everyone."""
        room = getattr(self, "_hub_room", None)
        fid = room.get("eve_fleet_id") if isinstance(room, dict) else None
        if fid is not None:
            try:
                self._hub_left_fleet_id_set().add(int(fid))
            except (TypeError, ValueError):
                pass
            self._cofc_get_linker().note_manual_leave(fid)
        self._hub_detach_room(mark_ended=False, reason_state="left")
        self._hub_boss_auth = None
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.set_message(
                "You left this room. Click Start / Join to return.",
                FG_ORANGE,
            )

    def _hub_close_room(self, *, from_disband: bool = False) -> None:
        self._hub_cancel_auto_retry()
        room = self._hub_room
        tok_override = self._hub_room_token_override
        if not room:
            self._hub_client.stop_stream()
            self._hub_clear_room_state()
            return
        rid = str(room["room_id"])
        fleet_id = room.get("eve_fleet_id")

        def _work() -> None:
            try:
                self._hub_client.close_room(
                    rid, disband=bool(from_disband), token_override=tok_override
                )
            except hub_client.HubClientError as exc:
                if exc.status == 404:
                    self._post_ui(self._hub_close_succeeded, rid, fleet_id, from_disband)
                elif exc.status == 403:
                    log.warning("[hub] close_room refused (403) for %s", rid)
                    self._post_ui(
                        self._hub_close_failed,
                        rid,
                        "Only the FC who opened this room can close it. Use Leave instead.",
                    )
                else:
                    log.warning("[hub] close_room failed (%s): %s", exc.status, exc)
                    self._post_ui(self._hub_close_failed, rid, f"Could not close room: {exc}")
                return
            except Exception as exc:
                log.warning("[hub] close_room failed: %s", exc)
                self._post_ui(self._hub_close_failed, rid, f"Could not close room: {exc}")
                return
            self._post_ui(self._hub_close_succeeded, rid, fleet_id, from_disband)

        threading.Thread(target=_work, daemon=True, name="hub-room-close").start()

    def _hub_close_succeeded(
        self, rid: str, fleet_id: Any, from_disband: bool = False
    ) -> None:
        fid_int: int | None = None
        if fleet_id is not None:
            try:
                fid_int = int(fleet_id)
                closed, disbanded, suppressed = self._hub_fleet_id_sets()
                closed.add(fid_int)
                if from_disband:
                    disbanded.add(fid_int)
                else:
                    suppressed.add(fid_int)
            except (TypeError, ValueError):
                fid_int = None
        self._hub_cancel_auto_retry()
        cur = getattr(self, "_hub_room", None)
        if cur is not None and str(cur.get("room_id") or "") != str(rid):
            # User re-enabled and opened a different room while the slow close ran.
            return
        self._hub_client.stop_stream()
        self._hub_auto_fleet_id = None
        self._hub_boss_auth = None
        self._hub_clear_room_state(rid)
        if not from_disband:
            self._hub_closed_notice = _CLOSED_BY_HAND_MSG
            self._hub_closed_notice_fleet_id = fid_int
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message(_CLOSED_BY_HAND_MSG, FG_ORANGE)

    def _hub_close_failed(self, rid: str, message: str) -> None:
        if not self._hub_matches_room(rid):
            return
        if not self._hub_is_enabled():
            try:
                from tkinter import messagebox
                messagebox.showwarning(
                    "Could not close hub room",
                    str(message or "Could not close the hub room."),
                    parent=getattr(self, "root", None),
                )
            except Exception:
                log.warning("[hub] failed to show close-failed dialog: %s", message)
            return
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.set_message(message, FG_ORANGE)

    def _hub_rotate_secret(self) -> None:
        room = self._hub_room
        if not room or _hub_is_cofc_token_room(room):
            return
        rid = str(room["room_id"])

        def _work() -> None:
            try:
                res = self._hub_client.rotate_secret(rid)
            except Exception as exc:
                log.warning("[hub] rotate_secret failed: %s", exc)
                self._post_ui(
                    self._hub_panel_msg_if_room,
                    rid,
                    f"Could not create a new co-FC code: {exc}",
                    FG_RED,
                )
                return
            new_code = str(res.get("fc_code") or "").strip() if isinstance(res, dict) else ""
            if new_code:
                self._post_ui(self._hub_secret_rotated_manual, rid, new_code)

        threading.Thread(target=_work, daemon=True, name="hub-rotate-secret").start()

    def _hub_panel_msg_if_room(self, rid: str, message: str, color: str) -> None:
        if not self._hub_matches_room(rid):
            return
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.set_message(message, color)

    def _hub_secret_rotated_manual(self, rid: str, new_code: str) -> None:
        if not self._hub_matches_room(rid) or not self._hub_room:
            return
        self._hub_save_fc_code(rid, new_code)
        self._hub_room["fc_code"] = new_code
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(self._hub_room, self._hub_state)
            self._hub_panel.set_message("New co-FC code ready.", FG_GREEN)

    def _hub_release_single_pilot(self, pilot: str) -> None:
        name = str(pilot or "").strip()
        if not name:
            return
        self._hub_release_conflicts([name])

    def _hub_release_conflicts(self, pilots: list[str]) -> None:
        room = self._hub_room
        if not room:
            return
        names = [str(p or "").strip() for p in (pilots or ()) if str(p or "").strip()]
        if not names:
            return
        rid = str(room["room_id"])
        tok_override = self._hub_room_token_override

        def _work() -> None:
            ok_count = 0
            last_err = ""
            for pilot in names:
                try:
                    self._hub_client.release_pilot(rid, pilot, token_override=tok_override)
                    ok_count += 1
                except Exception as exc:
                    last_err = str(exc)
                    log.warning("[hub] release_pilot failed: %s", exc)
            if ok_count:
                self._post_ui(
                    self._hub_panel_msg_if_room,
                    rid,
                    f"Switched client for {ok_count} pilot(s).",
                    FG_GREEN,
                )
            elif last_err:
                self._post_ui(
                    self._hub_panel_msg_if_room,
                    rid,
                    f"Could not switch pilot client: {last_err}",
                    FG_RED,
                )

        threading.Thread(target=_work, daemon=True, name="hub-release-conflicts").start()

    def _hub_clear_room_state(
        self, expected_room_id: str | None = None, *, reason_state: str = "closed"
    ) -> None:
        if expected_room_id is not None:
            cur = self._hub_room
            if cur is not None and str(cur.get("room_id") or "") != str(expected_room_id):
                return
        self._hub_motd_embed_next_at = 0.0
        self._hub_motd_embed_last_code = ""
        self._hub_motd_embed_stuck_counts = {}
        self._hub_active_cynos = {}
        self._hub_room = None
        self._hub_room_token_override = ""
        self._cofc_get_linker().reset_room_tracking()
        if not self._cofc_needs_timer():
            self._cofc_cancel_timer()
        self._hub_latest_snapshot = None
        self._hub_snapshot_at = None
        self._hub_state = "idle"
        self._hub_last_error_msg = ""
        self._hub_last_error_color = FG_DIM
        self._hub_last_call_desc = ""
        self._hub_failed_call_retry = None
        self._hub_non_boss_nudged_fleet_id = None
        self._hub_cancel_role_publish()
        self._hub_role_last_published_json = ""
        self._hub_role_publish_dirty = False
        self._hub_role_slots_restored = False
        self._hub_cofc_role_state = None
        self._hub_role_cmd_history.clear()
        self._hub_role_pending_done_cmds.clear()
        self._hub_role_cmd_inflight = False
        self._hub_role_cmd_gen = getattr(self, "_hub_role_cmd_gen", 0) + 1
        self._hub_awaiting_role_adopt = False
        self._hub_on_fleet_ended_controls()
        pending_fc = getattr(self, "_hub_pending_fleet_cmds", None)
        if isinstance(pending_fc, dict):
            pending_fc.clear()
        self._hub_set_role_cofc_activity("")
        self._hub_clear_pending_own_fleet()
        self._hub_sync_intel_share_ui()
        wl = getattr(self, "_role_waiting", None) or getattr(self, "_hub_role_waiting", None)
        if wl is not None:
            tr = role_signup.plan_role_list_transition(
                origin=getattr(wl, "origin", "own"),
                origin_room_id=getattr(wl, "origin_room_id", ""),
                saved_room_id=getattr(wl, "room_id", ""),
                fleet_room_id=getattr(wl, "fleet_room_id", ""),
                has_live_slots=bool(getattr(self, "_role_slots", None)),
                has_saved_slots=bool(getattr(wl, "saved_slots", None)),
                has_own_slots=bool(getattr(wl, "own_slots", None)),
                event="leave_or_close_room",
            )
            wl.reset_all()
            if tr["clear_saved_slots"]:
                wl.set_saved_slots([])
            if tr["clear_live"]:
                clear_fn = getattr(self, "_clear_live_role_slots_widgets", None)
                if callable(clear_fn):
                    clear_fn()
            if tr["restore_own"]:
                own_now = wl.own_slots
                if own_now:
                    restore_fn = getattr(self, "_restore_role_slots_from_save", None)
                    if callable(restore_fn):
                        try:
                            restore_fn(own_now)
                        except Exception:
                            log.debug("[hub] failed to restore own role slots", exc_info=True)
            if tr["clear_own_slots"]:
                wl.set_own_slots([])
            if hasattr(wl, "set_origin"):
                wl.set_origin(tr["new_origin"], tr["new_origin_room_id"])
            if hasattr(wl, "set_fleet_room_id"):
                wl.set_fleet_room_id(tr["new_fleet_room_id"])
            # E1: Use _hub_save_role_waiting_state() so restored own slots are written to disk.
            self._hub_role_slots_restored = True
            self._hub_save_role_waiting_state()
        self._hub_exit_cofc_role_view()
        ref_fn = getattr(self, "_refresh_role_waiting_ui", None)
        if callable(ref_fn):
            try:
                ref_fn()
            except Exception:
                pass
        self._hub_cancel_call_queue_drain()
        cq = getattr(self, "_hub_call_queue", None)
        if cq is not None:
            cq.clear()
        calls_strip = self._hub_calls_tile_strip()
        if calls_strip is not None:
            try:
                calls_strip.reset_room_state()
            except Exception:
                pass
        # P1: Cancel pending doctrine-fits debounce and clear cached fit compliance state.
        deb_after = getattr(self, "_hub_doc_fits_debounce_after", None)
        self._hub_doc_fits_debounce_after = None
        self._hub_doc_fits_debounce_key = None
        if deb_after is not None:
            root = getattr(self, "root", None)
            if root is not None:
                try:
                    root.after_cancel(deb_after)
                except Exception:
                    pass
        self._hub_last_fit_compliance = None
        self._hub_doctrine_fits_payload = None
        fleet_view_wiring.clear_mirror(self)
        self._fleet_view_doc_fits_ver = 0
        fleet_view_wiring.reset_fc_cache(self)
        ls = getattr(self, "_links_sync", None)
        if ls is not None:
            ls.clear_room()
        self._hub_sync_links_tooltip()
        ml = getattr(self, "_member_link", None)
        sync_ml = getattr(ml, "sync_links_requester", None)
        if callable(sync_ml):
            sync_ml()
        self._hub_doc_fits_last_hash = ""
        self._hub_doc_fits_last_room = ""
        self._hub_doc_fits_last_rev = None
        self._hub_doc_fits_last_doc_id = None
        self._hub_doc_fits_pending_hash = ""
        self._hub_doc_fits_pending_rev = None
        self._hub_doc_fits_pending_doc_id = None
        self._hub_doc_fits_pending_room = ""
        self._hub_doc_fits_last_try_mono = 0.0
        flbl = getattr(self, "_lbl_fleet_fits", None)
        if flbl is not None:
            try:
                flbl.configure(text="")
                ui_helpers.update_tooltip(flbl, "")
                if callable(getattr(flbl, "winfo_manager", None)) and flbl.winfo_manager():
                    flbl.pack_forget()
            except Exception:
                pass
        self._hub_set_badge("HUB: --", FG_DIM)
        tab_host = getattr(self, "_hub_tab_host", None)
        if tab_host is not None:
            fn = getattr(tab_host, "set_own_fleet_banner", None)
            if callable(fn):
                fn(False)
            fc_fn = getattr(tab_host, "set_fit_compliance", None)
            if callable(fc_fn):
                fc_fn(None)
            cs = getattr(tab_host, "clear_snapshot", None)
            if callable(cs):
                cs()
            tab_host.update_room_meta({}, reason_state)
            tab_host.set_message("", FG_DIM)
        elif self._hub_panel and self._hub_panel.exists():
            fn = getattr(self._hub_panel, "set_own_fleet_banner", None)
            if callable(fn):
                fn(False)
            fc_fn = getattr(self._hub_panel, "set_fit_compliance", None)
            if callable(fc_fn):
                fc_fn(None)
            self._hub_panel.update_room_meta({}, reason_state)
            self._hub_panel.set_message("", FG_DIM)
        self._hub_refresh_motd_preview()

    def _hub_set_tidi(self, tidi: float) -> None:
        room = self._hub_room
        if not room:
            return
        rid = str(room["room_id"])
        tok_override = self._hub_room_token_override
        threading.Thread(
            target=lambda: self._safe_rest(
                self._hub_client.set_tidi, rid, tidi, token_override=tok_override
            ),
            daemon=True, name="hub-tidi",
        ).start()

    def _hub_toggle_mute(self, pilot: str, muted: bool) -> None:
        room = self._hub_room
        if not room or not pilot:
            return
        rid = str(room["room_id"])
        tok_override = self._hub_room_token_override

        def _do_mute() -> None:
            try:
                self._hub_client.set_muted(rid, pilot, muted, token_override=tok_override)
            except Exception as exc:
                log.warning("[hub] set_muted failed: %s", exc)
                # FCHUB-13: surface Mute failure on the Hub panel instead of swallowing silently.
                msg = f"Mute failed for {pilot}: {exc}"
                def _show() -> None:
                    panel = getattr(self, "_hub_panel", None)
                    if panel is not None and panel.exists():
                        panel.set_message(msg, FG_RED)
                self._post_ui(_show)

        threading.Thread(target=_do_mute, daemon=True, name="hub-mute").start()

    def _hub_migrate_legacy_quick_texts(self) -> None:
        raw_cfg = getattr(self, "config", None)
        if not isinstance(raw_cfg, dict):
            return
        hub_cfg = raw_cfg.get(CONFIG_KEY)
        if not isinstance(hub_cfg, dict):
            return
        if fast_calls.migrate_legacy_quick_texts(hub_cfg):
            try:
                self._save_config()
            except Exception:
                log.warning("[hub] failed to persist quick texts migration", exc_info=True)

    def _hub_get_quick_texts(self) -> list[str]:
        self._hub_migrate_legacy_quick_texts()
        cfg = self._hub_cfg(create=False, side_effects=False)
        return fast_calls.sanitize_quick_texts(cfg.get("quick_texts"))

    def _hub_save_quick_texts(self, texts: list[str]) -> list[str]:
        out = fast_calls.sanitize_quick_texts(texts)
        cfg = self._hub_cfg(create=True)
        cfg["quick_texts"] = list(out)
        cfg["quick_texts_defaults_cleared"] = True
        try:
            self._save_config()
        except Exception:
            log.warning("[hub] failed to save quick texts", exc_info=True)
        self._hub_push_calls_config(out, self._hub_get_saved_calls())
        return out

    def _hub_save_calls_lists(
        self, quick_texts: list[str], saved_calls: list[dict[str, Any]]
    ) -> tuple[list[str], list[dict[str, Any]]]:
        clean_qt = fast_calls.sanitize_quick_texts(quick_texts)
        clean_sc = fast_calls.sanitize_saved_calls(saved_calls)
        cfg = self._hub_cfg(create=True)
        cfg["quick_texts"] = list(clean_qt)
        cfg["saved_calls"] = [dict(c) for c in clean_sc]
        cfg["quick_texts_defaults_cleared"] = True
        try:
            self._save_config()
        except Exception:
            log.warning("[hub] failed to save calls lists", exc_info=True)
        self._hub_push_calls_config(clean_qt, clean_sc)
        return (clean_qt, clean_sc)

    def _hub_get_saved_calls(self) -> list[dict[str, Any]]:
        cfg = self._hub_cfg(create=False, side_effects=False)
        return fast_calls.sanitize_saved_calls(cfg.get("saved_calls"))

    def _hub_get_calls_hotkey(self) -> str:
        cfg = self._hub_cfg(create=False, side_effects=False)
        return fast_calls.sanitize_calls_hotkey(cfg.get("calls_hotkey"))

    def _hub_save_calls_config(
        self,
        quick_texts: list[str],
        saved_calls: list[dict[str, Any]],
        calls_hotkey: str,
    ) -> bool | str:
        clean_qt = fast_calls.sanitize_quick_texts(quick_texts)
        clean_sc = fast_calls.sanitize_saved_calls(saved_calls)
        clean_hk = fast_calls.sanitize_calls_hotkey(calls_hotkey)
        conflict = self._hub_check_calls_hotkey_conflicts(clean_hk, clean_sc)
        if conflict:
            return conflict
        raw_cfg = self.config.get(CONFIG_KEY) if isinstance(getattr(self, "config", None), dict) else None
        raw_dict = raw_cfg if isinstance(raw_cfg, dict) else {}
        has_qt = "quick_texts" in raw_dict
        has_sc = "saved_calls" in raw_dict
        has_hk = "calls_hotkey" in raw_dict
        prev_qt = raw_dict.get("quick_texts")
        prev_sc = raw_dict.get("saved_calls")
        prev_hk = raw_dict.get("calls_hotkey")
        cfg = self._hub_cfg(create=True)
        cfg["quick_texts"] = list(clean_qt)
        cfg["saved_calls"] = [dict(c) for c in clean_sc]
        cfg["calls_hotkey"] = clean_hk
        cfg["quick_texts_defaults_cleared"] = True
        reg_err = self._hub_sync_calls_hotkeys(report_to_ui=False)
        if reg_err:
            # AD10: Do NOT save a conflicting hotkey; restore previous bindings cleanly.
            if has_qt:
                cfg["quick_texts"] = prev_qt
            else:
                cfg.pop("quick_texts", None)
            if has_sc:
                cfg["saved_calls"] = prev_sc
            else:
                cfg.pop("saved_calls", None)
            if has_hk:
                cfg["calls_hotkey"] = prev_hk
            else:
                cfg.pop("calls_hotkey", None)
            self._hub_sync_calls_hotkeys(report_to_ui=False)
            return reg_err
        try:
            self._save_config()
        except Exception:
            log.warning("[hub] failed to save fast calls config", exc_info=True)
        self._hub_push_calls_config(clean_qt, clean_sc)
        return True

    def _hub_calls_tile_strip(self) -> Any:
        ctrl = getattr(self, "_info_tiles", None)
        if ctrl is None:
            return None
        get_r = getattr(ctrl, "get_renderer", None)
        renderer = get_r("calls") if callable(get_r) else None
        return getattr(renderer, "strip", None) if renderer is not None else None

    def _hub_msg_targets_ui(self) -> list[Any]:
        out: list[Any] = []
        tab_host = getattr(self, "_hub_tab_host", None)
        if tab_host is not None and tab_host.exists():
            out.append(tab_host)
        panel = getattr(self, "_hub_panel", None)
        if panel is not None and panel.exists() and panel is not tab_host:
            out.append(panel)
        return out

    def _hub_push_calls_config(
        self, quick_texts: list[str], saved_calls: list[dict[str, Any]]
    ) -> None:
        for ui in self._hub_msg_targets_ui():
            fn = getattr(ui, "update_calls_config", None)
            if callable(fn):
                try:
                    fn(quick_texts, saved_calls)
                except Exception:
                    pass
        strip = self._hub_calls_tile_strip()
        if strip is not None:
            try:
                strip.update_config(quick_texts, saved_calls)
            except Exception:
                pass

    def _hub_set_calls_waiting(self, waiting: bool, queued: int = 0) -> None:
        for ui in self._hub_msg_targets_ui():
            fn = getattr(ui, "set_calls_waiting", None)
            if callable(fn):
                try:
                    fn(waiting, queued=queued)
                except TypeError:
                    try:
                        fn(waiting)
                    except Exception:
                        pass
                except Exception:
                    pass
        strip = self._hub_calls_tile_strip()
        if strip is not None:
            try:
                strip.set_waiting(waiting, queued=queued)
            except TypeError:
                try:
                    strip.set_waiting(waiting)
                except Exception:
                    pass
            except Exception:
                pass

    def _hub_begin_calls_send(self) -> None:
        for ui in self._hub_msg_targets_ui():
            fn = getattr(ui, "begin_calls_send", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
        strip = self._hub_calls_tile_strip()
        if strip is not None:
            fn = getattr(strip, "begin_send", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    def _hub_restore_failed_call(
        self,
        text: str,
        groups: list[str] | tuple[str, ...],
        hulls: list[str] | tuple[str, ...],
        *,
        targets: list[Any] | tuple[Any, ...] | None = None,
    ) -> None:
        for ui in self._hub_msg_targets_ui():
            fn = getattr(ui, "restore_failed_call", None)
            if callable(fn):
                try:
                    fn(text, list(groups), list(hulls), targets=targets)
                except Exception:
                    log.debug("[hub] restore_failed_call failed on hub UI", exc_info=True)
        strip = self._hub_calls_tile_strip()
        if strip is not None:
            fn = getattr(strip, "restore_failed_call", None)
            if callable(fn):
                try:
                    fn(text, list(groups), list(hulls), targets=targets)
                except Exception:
                    log.debug("[hub] restore_failed_call failed on tile strip", exc_info=True)

    def _hub_set_calls_error(self, text: str, *, is_rate_limit: bool = False) -> None:
        q = getattr(self, "_hub_call_queue", None)
        q_count = q.pending_count() if q is not None else 0
        for ui in self._hub_msg_targets_ui():
            try:
                if q_count > 0:
                    ui.set_message_send_result(
                        text, is_error=True, is_rate_limit=is_rate_limit, waiting_count=q_count
                    )
                else:
                    ui.set_message_send_result(
                        text, is_error=True, is_rate_limit=is_rate_limit
                    )
            except TypeError:
                try:
                    ui.set_message_send_result(
                        text, is_error=True, is_rate_limit=is_rate_limit
                    )
                except Exception:
                    pass
            except Exception:
                pass
        strip = self._hub_calls_tile_strip()
        if strip is not None:
            try:
                if is_rate_limit or q_count > 0:
                    strip.set_waiting(True, queued=q_count)
                    if not is_rate_limit:
                        strip.set_last_status(text, FG_RED)
                else:
                    strip.set_waiting(False)
                    strip.set_last_status(text, FG_RED)
            except TypeError:
                try:
                    if not is_rate_limit:
                        strip.set_last_status(text, FG_RED)
                except Exception:
                    pass
            except Exception:
                pass

    def _hub_supports_fast_calls(self) -> bool:
        snap = getattr(self, "_hub_latest_snapshot", None)
        if not isinstance(snap, dict):
            return False
        feats = snap.get("features")
        return (
            isinstance(feats, (list, tuple, set, frozenset))
            and "fast_calls" in feats
        )

    def _hub_supports_role_signup(self) -> bool:
        snap = getattr(self, "_hub_latest_snapshot", None)
        if not isinstance(snap, dict):
            return False
        feats = snap.get("features")
        return (
            isinstance(feats, (list, tuple, set, frozenset))
            and "role_signup" in feats
        )

    def _hub_supports_fit_check(self) -> bool:
        snap = getattr(self, "_hub_latest_snapshot", None)
        if not isinstance(snap, dict):
            return False
        feats = snap.get("features")
        return (
            isinstance(feats, (list, tuple, set, frozenset))
            and "fit_check" in feats
        )

    def _hub_supports_message_targets(self) -> bool:
        snap = getattr(self, "_hub_latest_snapshot", None)
        if not isinstance(snap, dict):
            return False
        feats = snap.get("features")
        return (
            isinstance(feats, (list, tuple, set, frozenset))
            and "message_targets" in feats
        )

    def _hub_message_doctrine_context(self) -> tuple[str, dict[int, set[str]]]:
        """Return ``(doctrine_name, tag_index)`` for message target resolution."""
        try:
            doc_fn = getattr(self, "_active_fleet_doctrine", None)
            doc = doc_fn() if callable(doc_fn) else None
            if doc is None:
                return ("", {})
            dname = str(getattr(doc, "name", "") or "").strip()
            fittings = getattr(self, "fittings", None)
            if fittings is None:
                return (dname, {})
            import fleet_composer
            return (dname, fleet_composer.build_tag_index(doc, fittings))
        except Exception:
            return ("", {})

    def _hub_role_state_path(self) -> str:
        return os.path.join(app_path.app_dir(), role_signup.ROLE_STATE_FILE)

    def _hub_is_role_owner(self) -> bool:
        room = getattr(self, "_hub_room", None)
        if not room:
            return True
        if _hub_is_cofc_token_room(room):
            return False
        if isinstance(room.get("can_manage_roles"), bool):
            return room["can_manage_roles"]
        return room.get("is_owner") is True

    def _hub_supports_cofc_roles(self) -> bool:
        snap = getattr(self, "_hub_latest_snapshot", None)
        if not isinstance(snap, dict):
            return False
        feats = snap.get("features")
        return isinstance(feats, (list, tuple, set, frozenset)) and "cofc_roles" in feats

    def _hub_supports_links_ledger(self) -> bool:
        snap = getattr(self, "_hub_latest_snapshot", None)
        if not isinstance(snap, dict):
            return False
        feats = snap.get("features")
        return isinstance(feats, (list, tuple, set, frozenset)) and "links_ledger" in feats

    def _hub_is_links_viewer(self, fleet_id: int | str | None = None) -> bool:
        room = getattr(self, "_hub_room", None)
        if room and self._hub_supports_links_ledger():
            room_fid = links_ledger.parse_fleet_channel_id(room.get("eve_fleet_id"))
            if room_fid is None:
                snap = getattr(self, "_hub_latest_snapshot", None)
                if isinstance(snap, dict):
                    room_fid = links_ledger.parse_fleet_channel_id(snap.get("eve_fleet_id"))
            ct = getattr(self, "charge_tracker", None)
            target_key = (
                links_ledger.canonical_fleet_key(fleet_id)
                if fleet_id is not None
                else (ct.active_fleet_key() if hasattr(ct, "active_fleet_key") else None)
            )
            if room_fid is not None and (
                target_key is None
                or links_ledger.parse_fleet_channel_id(target_key) == room_fid
            ):
                if self._hub_is_role_owner():
                    return False
                ls = getattr(self, "_links_sync", None)
                if ls is not None and ls.is_fleet_mismatched(room_fid):
                    return False
                return True
        mem_fn = getattr(self, "_member_has_links_for_fleet", None)
        return bool(callable(mem_fn) and mem_fn(fleet_id))

    def _hub_ensure_links_sync(self) -> links_sync.LinksSyncController | None:
        ls = getattr(self, "_links_sync", None)
        if isinstance(ls, links_sync.LinksSyncController):
            return ls
        ct = getattr(self, "charge_tracker", None)
        client = getattr(self, "_hub_client", None)
        if not isinstance(ct, links_ledger.LinksLedger) or client is None:
            return None
        ls = links_sync.LinksSyncController(
            ct,
            client,
            on_changed=lambda: self._post_ui(self._schedule_booster_refresh),
        )
        self._links_sync = ls
        return ls

    def _hub_sync_links_tooltip(self) -> None:
        room = getattr(self, "_hub_room", None)
        tip = "Reset link tracking"
        if room and self._hub_supports_links_ledger() and self._hub_is_role_owner():
            room_fid = links_ledger.parse_fleet_channel_id(room.get("eve_fleet_id"))
            if room_fid is None:
                snap = getattr(self, "_hub_latest_snapshot", None)
                if isinstance(snap, dict):
                    room_fid = links_ledger.parse_fleet_channel_id(snap.get("eve_fleet_id"))
            ct = getattr(self, "charge_tracker", None)
            active_key = ct.active_fleet_key() if hasattr(ct, "active_fleet_key") else None
            active_fid = links_ledger.parse_fleet_channel_id(active_key) if active_key else None
            if room_fid is not None and (active_fid is None or active_fid == room_fid):
                tip = "Clears the list for everyone in the fleet"
        glyph = getattr(self, "_links_reset_glyph", None)
        if glyph is not None:
            try:
                ui_helpers.update_tooltip(glyph, tip)
            except Exception:
                pass
        ctrl = getattr(self, "_info_tiles", None)
        setter = getattr(ctrl, "_set_strip_action_tooltip", None)
        if callable(setter):
            try:
                setter("fleet", tip)
            except Exception:
                pass

    def _hub_can_send_role_commands(self) -> bool:
        if not getattr(self, "_hub_room", None):
            return False
        snap = getattr(self, "_hub_latest_snapshot", None)
        if not isinstance(snap, dict):
            return False
        return bool(self._hub_supports_cofc_roles() and snap.get("role_commands") is True)

    def _hub_set_role_cofc_activity(
        self,
        text: str,
        *,
        show_pause_link: bool = False,
        auto_clear_ms: int = 0,
    ) -> None:
        old_aid = getattr(self, "_hub_activity_clear_after_id", None)
        self._hub_activity_clear_after_id = None
        root = getattr(self, "root", None)
        if old_aid is not None and root is not None:
            try:
                root.after_cancel(old_aid)
            except Exception:
                pass
        lbl = getattr(self, "_role_cofc_activity_lbl", None)
        if lbl is None:
            return
        bar = getattr(self, "_role_cofc_activity_bar", None)
        pause_link = getattr(self, "_role_cofc_pause_link", None)
        clean = str(text or "").strip()
        try:
            if clean:
                lbl.config(text=clean)
                if bar is not None:
                    if not bar.winfo_manager():
                        outer = getattr(self, "_role_outer", None)
                        if outer is not None and outer.winfo_manager() == "pack":
                            bar.pack(fill=tk.X, padx=12, pady=(0, 2), after=outer)
                        else:
                            bar.pack(fill=tk.X, padx=12, pady=(0, 2))
                    if not lbl.winfo_manager():
                        lbl.pack(side=tk.LEFT)
                    if pause_link is not None:
                        want_pause = bool(
                            show_pause_link
                            and not getattr(self, "_hub_fleet_controls_paused", False)
                        )
                        if want_pause and not pause_link.winfo_manager():
                            pause_link.pack(side=tk.LEFT, padx=(10, 0))
                        elif not want_pause and pause_link.winfo_manager():
                            pause_link.pack_forget()
                else:
                    if not lbl.winfo_manager():
                        outer = getattr(self, "_role_outer", None)
                        if outer is not None and outer.winfo_manager() == "pack":
                            lbl.pack(fill=tk.X, padx=12, pady=(0, 2), after=outer)
                        else:
                            lbl.pack(fill=tk.X, padx=12, pady=(0, 2))
                if auto_clear_ms > 0 and root is not None:
                    def _clear_later() -> None:
                        self._hub_activity_clear_after_id = None
                        self._hub_set_role_cofc_activity("")

                    try:
                        self._hub_activity_clear_after_id = root.after(int(auto_clear_ms), _clear_later)
                    except Exception:
                        self._hub_activity_clear_after_id = None
            else:
                lbl.config(text="")
                if lbl.winfo_manager():
                    lbl.pack_forget()
                if pause_link is not None and pause_link.winfo_manager():
                    pause_link.pack_forget()
                if bar is not None and bar.winfo_manager():
                    bar.pack_forget()
        except Exception:
            log.warning("[hub] failed to update role activity label", exc_info=True)

    # -- B2: Co-FC fleet controls -------------------------------------------

    def _hub_get_fleet_controls(self) -> dict[str, Any]:
        return fleet_controls_ui.get_controls_state(self)

    def _hub_set_fleet_controls(
        self, mode: str | None = None, paused: bool | None = None
    ) -> None:
        if mode is not None:
            fleet_controls_ui.set_controls_mode(self, mode)
        if paused is not None:
            fleet_controls_ui.set_controls_paused(self, paused)

    def _hub_pause_fleet_controls_clicked(self) -> None:
        fleet_controls_ui.set_controls_paused(self, True)

    def _hub_on_fc_touched_motd(self) -> None:
        tracker = getattr(self, "_fleet_motd_override", None)
        if tracker is not None:
            tracker.on_fc_touched_motd()

    def _hub_should_skip_auto_motd(self) -> tuple[bool, str]:
        tracker = getattr(self, "_fleet_motd_override", None)
        if tracker is None:
            return (False, "")
        return tracker.should_skip_auto_motd()

    def _hub_stop_fleet_cmd_executor(self) -> None:
        ex = getattr(self, "_fleet_cmd_executor", None)
        self._fleet_cmd_executor = None
        self._hub_fleet_cmd_exec_rid = ""
        if ex is not None:
            try:
                ex.stop(timeout=0.0)
            except Exception:
                pass
        aid = getattr(self, "_hub_post_cmd_refresh_after_id", None)
        self._hub_post_cmd_refresh_after_id = None
        root = getattr(self, "root", None)
        if aid is not None and root is not None:
            try:
                root.after_cancel(aid)
            except Exception:
                pass

    def _hub_on_fleet_ended_controls(self) -> None:
        self._hub_fleet_controls_paused = False
        tracker = getattr(self, "_fleet_motd_override", None)
        if tracker is not None:
            tracker.on_fleet_ended()
        self._hub_stop_fleet_cmd_executor()

    def _hub_on_fleet_command(
        self, cmd: dict[str, Any], expected_room_id: str | None = None
    ) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        if not isinstance(cmd, dict):
            return
        room = getattr(self, "_hub_room", None) or {}
        if _hub_is_cofc_token_room(room):
            return
        rid = str(room.get("room_id") or "").strip()
        if not rid:
            return
        ex = self._hub_ensure_fleet_cmd_executor(rid)
        ex.submit(cmd)

    def _hub_on_fleet_command_done(
        self, ev: dict[str, Any], expected_room_id: str | None = None
    ) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        fleet_controls_ui.on_fleet_command_done(self, ev)

    def _hub_schedule_post_cmd_refresh(self, delay_s: float) -> None:
        if getattr(self, "_hub_post_cmd_refresh_after_id", None) is not None:
            return
        root = getattr(self, "root", None)
        if root is None:
            return
        delay_ms = max(0, int(float(delay_s or 0.0) * 1000))

        def _fire() -> None:
            self._hub_post_cmd_refresh_after_id = None
            ex = getattr(self, "_fleet_cmd_executor", None)
            if ex is not None:
                ex.mark_refresh_completed()
            self._fleet_refresh_asap = True
            ref = getattr(self, "_refresh_fleet_locations", None)
            if callable(ref):
                try:
                    ref()
                except Exception:
                    pass

        try:
            self._hub_post_cmd_refresh_after_id = root.after(delay_ms, _fire)
        except Exception:
            self._hub_post_cmd_refresh_after_id = None

    def _hub_record_fleet_cmd_activity(self, text: str) -> None:
        clean = str(text or "").strip()
        if not clean:
            return
        self._hub_set_role_cofc_activity(
            clean,
            show_pause_link=True,
            auto_clear_ms=fleet_controls_ui.ACTIVITY_AUTO_CLEAR_MS,
        )
        tab_host = getattr(self, "_hub_tab_host", None)
        if tab_host is not None and callable(getattr(tab_host, "append_event_line", None)):
            tab_host.append_event_line(f"[Co-FC] {clean}")
        elif self._hub_panel and self._hub_panel.exists():
            self._hub_panel.append_event_line(f"[Co-FC] {clean}")

    def _hub_motd_budget_plain(self) -> int:
        try:
            import motd_builder

            default_b = motd_builder.MOTD_BUDGET_DEFAULT
        except Exception:
            default_b = 3000
        try:
            val = int(
                ((getattr(self, "config", None) or {}).get("fittings") or {}).get(
                    "motd_budget", default_b
                )
            )
            return val if val > 0 else default_b
        except (TypeError, ValueError):
            return default_b

    def _hub_active_boss_fleet_id_plain(self) -> int | None:
        if getattr(self, "_hub_boss_auth", None) is not None:
            fid = getattr(self, "_hub_last_roster_fleet_id", None)
        else:
            fid = getattr(self, "_last_polled_fleet_id", None)
        try:
            return int(fid) if fid is not None else None
        except (TypeError, ValueError):
            return None

    def _hub_apply_cofc_motd_worker(self, motd_text: str, sender: str) -> fleet_commands.CommandResult:
        import fleet_esi
        import motd_builder

        tracker = getattr(self, "_fleet_motd_override", None)
        if tracker is None:
            tracker = fleet_commands.MotdOverrideTracker()
            self._fleet_motd_override = tracker

        fid = self._hub_active_boss_fleet_id_plain()
        auth = self._hub_active_boss_auth()
        if not fid or auth is None or not getattr(auth, "is_authenticated", False):
            return fleet_commands.CommandResult(
                False, "The FC is no longer fleet boss.", esi_status=403
            )

        def _ensure_code_and_check(text: str) -> tuple[bool, str, str]:
            final_text = str(text or "")
            budget = self._hub_motd_budget_plain()
            hub_cfg = self._hub_cfg(create=False, side_effects=False)
            hub_prefix = str(hub_cfg.get("motd_prefix") or "MC")
            if bool(hub_cfg.get("auto_embed_motd", True)):
                code = self._hub_motd_code(fleet_id=fid)
                if code:
                    embedded, _ = embed_hub_code_in_motd(final_text, code, prefix=hub_prefix)
                    final_text = embedded
            if motd_builder.estimate_length(final_text) > budget:
                return (
                    False,
                    "",
                    f"MOTD is too long ({motd_builder.estimate_length(final_text)} of {budget} chars).",
                )
            return (True, final_text, "")

        def _wait_idle() -> bool:
            deadline = time.monotonic() + 15.0
            while True:
                busy = bool(
                    getattr(self, "_motd_autopush_inflight", False)
                    or getattr(self, "_motd_quiet_inflight", False)
                    or getattr(self, "_motd_refit_inflight", False)
                    or getattr(self, "_hub_motd_embed_inflight", False)
                    or getattr(self, "_motd_manual_inflight", False)
                    or getattr(getattr(self, "_form_controller", None), "push_inflight", False)
                )
                if not busy:
                    return True
                may_act_fn = fleet_commands.current_may_act_fn()
                if may_act_fn is not None and not may_act_fn()[0]:
                    return False
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)

        def _run_on_ui(fn: Callable[[], Any], timeout_s: float = 3.0) -> None:
            done = threading.Event()

            def _wrap() -> None:
                try:
                    fn()
                finally:
                    done.set()

            self._post_ui(_wrap)
            done.wait(timeout=timeout_s)

        def _disarm() -> None:
            def _do() -> None:
                fn = getattr(self, "_motd_disarm_link", None)
                if callable(fn):
                    fn()
                else:
                    self._motd_link_enabled = False

            _run_on_ui(_do)

        def _rearm() -> None:
            def _do() -> None:
                var = getattr(self, "_motd_link_var", None)
                tog = getattr(self, "_motd_toggle_link", None)
                if var is not None and callable(tog):
                    var.set(True)
                    tog()
                else:
                    self._motd_link_enabled = True

            _run_on_ui(_do)

        def _write(final_text: str) -> tuple[bool, int | None, str, dict[str, str]]:
            ex_fn = getattr(auth, "set_fleet_motd_ex", None)
            if callable(ex_fn):
                ok_w, st_w, detail_w = ex_fn(fid, final_text)
                status_w = int(st_w) if isinstance(st_w, int) and not isinstance(st_w, bool) else None
                err_w = (
                    "The FC is no longer fleet boss."
                    if status_w == 403
                    else str(detail_w or "")
                )
            else:
                ok_w = bool(auth.set_fleet_motd(fid, final_text))
                status_w = 204 if ok_w else None
                err_w = "" if ok_w else "EVE refused the MOTD change."
            hdrs = fleet_commands.extract_retry_headers(auth) if auth is not None else {}
            if ok_w:
                # Update baseline WITHOUT calling _motd_record_manual_push so FC's
                # draft and doctrine targets remain untouched.
                def _note_baseline() -> None:
                    self._motd_last_pushed_markup = final_text
                    self._motd_baseline_gen = getattr(self, "_motd_baseline_gen", 0) + 1

                _run_on_ui(_note_baseline)
            return (bool(ok_w), status_w, err_w, hdrs)

        return tracker.apply_cofc_motd(
            sender=sender,
            motd_text=motd_text,
            wait_idle_fn=_wait_idle,
            is_auto_update_on_fn=lambda: bool(getattr(self, "_motd_link_enabled", False)),
            disarm_auto_update_fn=_disarm,
            rearm_auto_update_fn=_rearm,
            write_motd_fn=_write,
            ensure_code_and_check_fn=_ensure_code_and_check,
        )

    def _hub_apply_cofc_doctrine_worker(
        self, doctrine_id: str, sender: str
    ) -> fleet_commands.CommandResult:
        fittings = getattr(self, "fittings", None)
        target = None
        if fittings is not None and callable(getattr(fittings, "list_doctrines", None)):
            for d in fittings.list_doctrines() or ():
                if str(getattr(d, "id", "") or "") == doctrine_id:
                    target = d
                    break
        if target is None:
            return fleet_commands.CommandResult(False, "Doctrine not found.")
        dname = str(getattr(target, "name", "") or "")
        done = threading.Event()
        err_holder: list[str] = []

        def _apply() -> None:
            try:
                fvar = getattr(self, "_fleet_doctrine_var", None)
                if fvar is None:
                    err_holder.append("Doctrine selector unavailable.")
                    return
                fvar.set(dname)
                fn = getattr(self, "_on_fleet_doctrine_change", None)
                if callable(fn):
                    fn()
            except Exception as exc:
                err_holder.append(str(exc))
            finally:
                done.set()

        self._post_ui(_apply)
        done.wait(timeout=3.0)
        if err_holder:
            return fleet_commands.CommandResult(False, err_holder[0])
        return fleet_commands.CommandResult(True, f"{sender} changed the doctrine to {dname}")

    def _hub_is_fc_sorting(self) -> bool:
        win = getattr(self, "_fleet_template_window", None)
        if win is not None and not getattr(win, "_is_mirror_mode", False):
            if getattr(win, "mode", "") == "live":
                return True
            ex_open = getattr(win, "_executor", None)
            if ex_open is not None:
                try:
                    if ex_open.pending_pilot_ids():
                        return True
                except Exception:
                    pass
        ex_last = getattr(self, "_fleet_template_last_executor", None)
        if ex_last is not None:
            try:
                worker = getattr(ex_last, "_worker", None)
                if worker is not None and worker.is_alive() and ex_last.pending_pilot_ids():
                    return True
            except Exception:
                pass
        return False

    def _hub_ensure_fleet_cmd_executor(self, rid: str) -> fleet_commands.FleetCommandExecutor:
        cur = getattr(self, "_fleet_cmd_executor", None)
        if cur is not None and getattr(self, "_hub_fleet_cmd_exec_rid", "") == rid:
            return cur
        if cur is not None:
            self._hub_stop_fleet_cmd_executor()

        client_id = str(getattr(self, "_fleet_view_client_id", "") or "")

        def _claim(cmd_id: str) -> bool:
            ok_c, _why = self._hub_client.claim_fleet_command(
                rid, cmd_id, client_id=client_id,
                token_override=str(getattr(self, "_hub_room_token_override", "") or ""),
            )
            return ok_c

        def _report(cmd_id: str, res: fleet_commands.CommandResult) -> None:
            self._hub_client.report_fleet_command_result(
                rid, cmd_id, res.to_payload(), client_id=client_id,
                token_override=str(getattr(self, "_hub_room_token_override", "") or ""),
            )

        def _get_session() -> Any:
            import fleet_esi

            auth = self._hub_active_boss_auth()
            if auth is None or not getattr(auth, "is_authenticated", False):
                return None
            return fleet_esi.AuthEsiSession(auth)

        def _get_capsule_ids() -> set[int]:
            import ship_classes

            return set(ship_classes.CAPSULE_TYPE_IDS)

        def _is_boss() -> bool:
            if getattr(self, "_hub_boss_auth", None) is not None:
                return bool(getattr(self, "_hub_boss_auth").is_authenticated)
            return bool(getattr(self, "_last_polled_fleet_is_boss", False))

        def _refresh_now() -> tuple[bool, int | None, dict[str, str]]:
            import fleet_esi

            auth = self._hub_active_boss_auth()
            fid = self._hub_active_boss_fleet_id_plain()
            if not fid or auth is None or not getattr(auth, "is_authenticated", False):
                return (False, 403, {})
            gex = getattr(auth, "get_fleet_members_ex", None)
            if callable(gex):
                members, status = gex(fleet_id=fid)
                hdrs = fleet_commands.extract_retry_headers(auth)
                ok_r = status == 200 and isinstance(members, list)
            else:
                members = auth.get_fleet_members(fleet_id=fid)
                status = 200 if isinstance(members, list) else 500
                hdrs = {}
                ok_r = isinstance(members, list)
            if ok_r:
                try:
                    import fleet_view_wiring

                    fleet_view_wiring.fetch_fc_esi_extras_worker(self, auth, fid, True)
                except Exception:
                    pass

                def _nudge() -> None:
                    self._fleet_refresh_asap = True
                    ref = getattr(self, "_refresh_fleet_locations", None)
                    if callable(ref):
                        ref()

                self._post_ui(_nudge)
            return (ok_r, status, hdrs)

        def _resolve_name_offline(cid: int) -> str:
            import zkill_monitor

            cached = zkill_monitor._name_cache.get(("character", int(cid)))
            return cached if isinstance(cached, str) else ""

        ex = fleet_commands.FleetCommandExecutor(
            claim_fn=_claim,
            report_result_fn=_report,
            get_controls_state=lambda: fleet_controls_ui.get_controls_state(self),
            get_active_fleet_id=self._hub_active_boss_fleet_id_plain,
            is_boss=_is_boss,
            is_local_busy=lambda: bool(
                getattr(getattr(self, "_disband_flow", None), "busy", False)
                or getattr(self, "_kick_pods_inflight", False)
            ),
            is_fc_sorting=self._hub_is_fc_sorting,
            get_own_char_ids=self._hub_own_char_ids,
            get_fc_name=lambda: str(getattr(self._hub_active_boss_auth(), "character_name", "") or ""),
            get_session=_get_session,
            get_auth=self._hub_active_boss_auth,
            get_capsule_ids=_get_capsule_ids,
            refresh_fleet_fn=_refresh_now,
            set_motd_fn=self._hub_apply_cofc_motd_worker,
            set_doctrine_fn=self._hub_apply_cofc_doctrine_worker,
            on_boss_lost_fn=lambda: self._post_ui(
                self._hub_on_fleet_non_boss, self._hub_active_boss_fleet_id_plain()
            ),
            on_schedule_refresh_fn=lambda delay_s: self._post_ui(
                self._hub_schedule_post_cmd_refresh, delay_s
            ),
            on_activity_fn=lambda txt: self._post_ui(self._hub_record_fleet_cmd_activity, txt),
            resolve_char_name_fn=_resolve_name_offline,
        )
        self._fleet_cmd_executor = ex
        self._hub_fleet_cmd_exec_rid = rid
        return ex

    def _hub_restore_own_slots_on_startup(self) -> None:
        if getattr(self, "_hub_room", None):
            return
        wl = getattr(self, "_role_waiting", None) or getattr(self, "_hub_role_waiting", None)
        if wl is None or not hasattr(wl, "own_slots"):
            return
        tr = role_signup.plan_role_list_transition(
            origin=getattr(wl, "origin", "own"),
            origin_room_id=getattr(wl, "origin_room_id", ""),
            saved_room_id=getattr(wl, "room_id", ""),
            fleet_room_id=getattr(wl, "fleet_room_id", ""),
            has_live_slots=bool(getattr(self, "_role_slots", None)),
            has_saved_slots=bool(getattr(wl, "saved_slots", None)),
            has_own_slots=bool(wl.own_slots),
            event="startup_without_room",
        )
        prev_orig = getattr(wl, "origin", "own")
        prev_fl_rid = getattr(wl, "fleet_room_id", "")
        changed = bool(
            tr["clear_live"]
            or tr["clear_saved_slots"]
            or tr["restore_own"]
            or tr["restore_saved_if_live_empty"]
            or tr["clear_own_slots"]
            or tr["new_origin"] != prev_orig
            or tr["new_fleet_room_id"] != prev_fl_rid
        )
        if not changed:
            return
        # E1: When starting without a room from origin "fleet", reset_all() clears the
        # fleet's room_id, saved_slots, and waiting pilots while keeping own_slots and
        # fleet_room_id intact so a second restart still keeps the user's own list.
        if prev_orig == "fleet":
            wl.reset_all()
        if tr["clear_saved_slots"]:
            wl.set_saved_slots([])
        if tr["clear_live"]:
            clear_fn = getattr(self, "_clear_live_role_slots_widgets", None)
            if callable(clear_fn):
                clear_fn()
        if tr["restore_own"]:
            own = wl.own_slots
            if own and not getattr(self, "_role_slots", None):
                restore_fn = getattr(self, "_restore_role_slots_from_save", None)
                if callable(restore_fn):
                    try:
                        restore_fn(own)
                    except Exception:
                        log.debug("[hub] failed to restore own role slots", exc_info=True)
        if tr["restore_saved_if_live_empty"]:
            s_now = getattr(wl, "saved_slots", None)
            if s_now and not getattr(self, "_role_slots", None):
                restore_fn = getattr(self, "_restore_role_slots_from_save", None)
                if callable(restore_fn):
                    try:
                        restore_fn(s_now)
                    except Exception:
                        log.debug("[hub] failed to restore role slots", exc_info=True)
        if tr["clear_own_slots"]:
            wl.set_own_slots([])
        if hasattr(wl, "set_origin"):
            wl.set_origin(tr["new_origin"], tr["new_origin_room_id"])
        if hasattr(wl, "set_fleet_room_id"):
            wl.set_fleet_room_id(tr["new_fleet_room_id"])
        self._hub_role_slots_restored = True
        self._hub_save_role_waiting_state()

    def _hub_enter_cofc_role_view(self) -> None:
        clear_fn = getattr(self, "_clear_live_role_slots_widgets", None)
        if callable(clear_fn):
            try:
                clear_fn()
            except Exception:
                pass
        meta_map = getattr(self, "_hub_role_hidden_pack_meta", None)
        if meta_map is None:
            meta_map = {}
            self._hub_role_hidden_pack_meta = meta_map
        for attr in ("_role_add_btn", "_role_reset_btn", "_preset_container"):
            w = getattr(self, attr, None)
            if w is None:
                continue
            try:
                if w.winfo_manager() == "pack":
                    if attr not in meta_map:
                        info = dict(w.pack_info())
                        parent = w.nametowidget(info["in"])
                        slaves = list(parent.pack_slaves())
                        idx = slaves.index(w) if w in slaves else -1
                        before_w = slaves[idx + 1] if 0 <= idx < len(slaves) - 1 else None
                        info["_before_widget"] = before_w
                        meta_map[attr] = info
                    w.pack_forget()
            except Exception:
                pass
        empty_lbl = getattr(self, "_role_empty_label", None)
        if empty_lbl is not None:
            try:
                empty_lbl.grid_remove()
            except Exception:
                pass
        self._hub_cofc_role_view_active = True
        view = getattr(self, "_role_cofc_view", None)
        if view is not None:
            try:
                view.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=2, pady=2)
            except Exception:
                pass
        self._hub_refresh_cofc_role_view()
        sync_h = getattr(self, "_sync_role_area_height", None)
        if callable(sync_h):
            sync_h()

    def _hub_exit_cofc_role_view(self) -> None:
        self._hub_cofc_role_view_active = False
        view = getattr(self, "_role_cofc_view", None)
        if view is not None:
            try:
                if hasattr(view, "close_prompts"):
                    view.close_prompts()
                view.grid_remove()
            except Exception:
                pass
        meta_map = getattr(self, "_hub_role_hidden_pack_meta", None) or {}
        # C8: Restore _role_reset_btn BEFORE _role_add_btn so pack(before=...) keeps order.
        for attr in ("_preset_container", "_role_reset_btn", "_role_add_btn"):
            w = getattr(self, attr, None)
            if w is None:
                continue
            try:
                if not w.winfo_manager() and attr in meta_map:
                    info = dict(meta_map.pop(attr))
                    before_w = info.pop("_before_widget", None)
                    info.pop("in", None)
                    if before_w is not None:
                        try:
                            if before_w.winfo_manager() == "pack":
                                info["before"] = before_w
                        except Exception:
                            pass
                    w.pack(**info)
            except Exception:
                pass
        sync_h = getattr(self, "_sync_role_area_height", None)
        if callable(sync_h):
            sync_h()

    def _hub_refresh_cofc_role_view(self) -> None:
        if not getattr(self, "_hub_cofc_role_view_active", False):
            return
        view = getattr(self, "_role_cofc_view", None)
        if view is None:
            return
        rs = getattr(self, "_hub_cofc_role_state", None)
        if not isinstance(rs, dict):
            snap = getattr(self, "_hub_latest_snapshot", None)
            rs = snap.get("role_state") if isinstance(snap, dict) else {}
        try:
            view.update_state(
                rs,
                can_send=self._hub_can_send_role_commands(),
                supports_cofc_roles=self._hub_supports_cofc_roles(),
                busy=bool(getattr(self, "_hub_role_cmd_inflight", False)),
            )
        except Exception:
            log.debug("[hub] failed to refresh co-FC role view", exc_info=True)

    def _hub_record_role_cmd_done(self, cmd_id: str, ok: bool, reason: str) -> None:
        clean_id = str(cmd_id or "").strip()[:hub_protocol.MAX_ROLE_CMD_ID_LEN]
        if not clean_id:
            return
        entry = {"cmd_id": clean_id, "ok": bool(ok), "reason": str(reason or "")[:120]}
        hist = self._hub_role_cmd_history
        hist[clean_id] = entry
        hist.move_to_end(clean_id)
        while len(hist) > 200:
            hist.popitem(last=False)
        pending = self._hub_role_pending_done_cmds
        if not any(d.get("cmd_id") == clean_id for d in pending):
            pending.append(entry)

    def _hub_find_role_slot_by_id(self, slot_id: str) -> Any:
        target = str(slot_id or "").strip()
        if not target:
            return None
        for s in getattr(self, "_role_slots", None) or ():
            if str(s.get("slot_id") or "").strip() == target:
                return s
        return None

    def _hub_on_role_command(self, cmd: dict[str, Any], expected_room_id: str | None = None) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        if not self._hub_is_role_owner() or not isinstance(cmd, dict):
            return
        cmd_id = str(cmd.get("cmd_id") or "").strip()[:hub_protocol.MAX_ROLE_CMD_ID_LEN]
        if not cmd_id:
            return
        if cmd_id in self._hub_role_cmd_history:
            cached = self._hub_role_cmd_history[cmd_id]
            pending = self._hub_role_pending_done_cmds
            if not any(d.get("cmd_id") == cmd_id for d in pending):
                pending.append(dict(cached))
            if not getattr(self, "_hub_role_publish_inflight", False):
                self._hub_publish_role_state_now(force=True)
            return

        action = str(cmd.get("action") or "").strip()
        sender = hub_protocol.sanitize_text(cmd.get("sender") or "Co-FC", hub_protocol.MAX_NAME_LEN) or "Co-FC"
        role_key = str(cmd.get("role_key") or "").strip()
        pilot = hub_protocol.sanitize_text(cmd.get("pilot") or "", hub_protocol.MAX_NAME_LEN)
        slot_id = str(cmd.get("slot_id") or "").strip()
        preset_key = str(cmd.get("preset_key") or "").strip()
        raw_letter = cmd.get("letter")
        raw_title = cmd.get("title")
        letter = hub_protocol.sanitize_text(raw_letter, 8) if raw_letter is not None else None
        title = hub_protocol.sanitize_text(raw_title, 48) if raw_title is not None else None
        cap_raw = cmd.get("cap")
        clear_cap = bool(cmd.get("clear_cap", False))
        cap_val = int(cap_raw) if isinstance(cap_raw, int) and not isinstance(cap_raw, bool) and 1 <= cap_raw <= 500 else None

        wl = getattr(self, "_role_waiting", None) or getattr(self, "_hub_role_waiting", None)
        slots = getattr(self, "_role_slots", None) or []
        ok = False
        reason = ""
        activity = ""

        try:
            if action == "place_waiting":
                if wl is None or not role_key or not pilot or not wl.has_waiting(role_key, pilot):
                    reason = "Already placed or gone."
                else:
                    rk_cf = role_key.casefold()
                    target = None
                    if slot_id:
                        explicit = self._hub_find_role_slot_by_id(slot_id)
                        if explicit is None:
                            reason = "Role slot not found."
                        else:
                            s_cap = role_cap.effective_cap(explicit["cap_enabled_var"].get(), explicit["cap_var"].get())
                            if any(k.casefold() == pilot.casefold() for k in explicit["people"]):
                                reason = "Already placed or gone."
                            elif not role_cap.has_room(len(explicit["people"]), s_cap):
                                reason = "Role slot is full."
                            else:
                                target = explicit
                    else:
                        matching_slots = [s for s in slots if self._resolve_slot_role_key(s) == rk_cf]
                        if matching_slots and any(
                            k.casefold() == pilot.casefold()
                            for s in matching_slots
                            for k in s["people"]
                        ):
                            reason = "Already placed or gone."
                        else:
                            for s in matching_slots:
                                s_cap = role_cap.effective_cap(s["cap_enabled_var"].get(), s["cap_var"].get())
                                if role_cap.has_room(len(s["people"]), s_cap):
                                    target = s
                                    break
                            # C3: When all matching slots are full, open a new preset slot
                            # (like the FC's own [+]), up to the 32-slot limit.
                            if target is None:
                                if len(self._role_slots) >= hub_protocol.MAX_ROLE_SLOTS:
                                    reason = "No more than 32 slots."
                                else:
                                    preset = next(
                                        (p for p in self._role_presets_payload() if p["key"].casefold() == rk_cf),
                                        None,
                                    )
                                    if preset is None:
                                        reason = "No matching role slot or preset."
                                    else:
                                        self._add_role_preset(
                                            preset["letter"], preset["title"], preset["cap"],
                                            role_key=role_key, fill_waiting=False,
                                        )
                                        target = self._role_slots[-1] if self._role_slots else None
                    if target is not None:
                        entry = wl.pop_one(role_key, pilot)
                        if entry is None:
                            reason = "Already placed or gone."
                        else:
                            self._add_person_to_slot(
                                target, entry["pilot"],
                                datetime.fromtimestamp(float(entry["ts"]), tz=timezone.utc),
                            )
                            slot_title = target["title_var"].get().strip() or target["letter_var"].get().strip().upper() or "role"
                            ok = True
                            activity = f"{sender} placed {entry['pilot']} in {slot_title}"
            elif action == "move_up_waiting":
                if wl is not None and role_key and pilot and wl.move_up(role_key, pilot):
                    ok = True
                    activity = f"{sender} moved {pilot} up"
                else:
                    reason = "Pilot cannot be moved up."
            elif action == "remove_waiting":
                if wl is not None and role_key and pilot and wl.remove_waiting(role_key, pilot):
                    ok = True
                    activity = f"{sender} removed {pilot} from waiting"
                else:
                    reason = "Pilot is no longer waiting."
            elif action == "clear_waiting":
                if wl is not None and wl.clear_waiting():
                    ok = True
                    activity = f"{sender} cleared waiting list"
                else:
                    reason = "Waiting list is already empty."
            elif action == "remove_pilot":
                slot = self._hub_find_role_slot_by_id(slot_id)
                if slot is None:
                    reason = "Role slot not found."
                else:
                    match_name = next(
                        (k for k in list(slot["people"].keys()) if k.casefold() == pilot.casefold()),
                        None,
                    )
                    if match_name is None:
                        reason = "Pilot is not in that slot."
                    else:
                        info = slot["people"].pop(match_name)
                        row = info.get("row")
                        if row is not None:
                            try:
                                row.destroy()
                            except Exception:
                                pass
                        self._update_role_count_label(slot)
                        slot_rk = self._resolve_slot_role_key(slot)
                        if slot_rk and wl is not None:
                            wl.mark_slot_removed(slot_rk, match_name)
                        slot_title = slot["title_var"].get().strip() or "role"
                        ok = True
                        activity = f"{sender} removed {match_name} from {slot_title}"
            elif action == "add_slot":
                if len(self._role_slots) >= hub_protocol.MAX_ROLE_SLOTS:
                    reason = "No more than 32 slots."
                elif preset_key:
                    pk_cf = preset_key.casefold()
                    preset = next(
                        (p for p in self._role_presets_payload() if p["key"].casefold() == pk_cf),
                        None,
                    )
                    if preset is None:
                        reason = "Preset not found."
                    else:
                        self._add_role_preset(
                            preset["letter"], preset["title"], preset["cap"],
                            role_key=preset["key"], fill_waiting=True,
                        )
                        ok = True
                        activity = f"{sender} added {preset['title']}"
                elif title:
                    self._add_role_slot(letter=(letter or ""), title=title, cap=cap_val)
                    ok = True
                    activity = f"{sender} added {title}"
                else:
                    reason = "Enter a role title."
            elif action == "edit_slot":
                slot = self._hub_find_role_slot_by_id(slot_id)
                if slot is None:
                    reason = "Role slot not found."
                else:
                    # C4: Only overwrite fields explicitly included in the delta command.
                    if title is not None and title:
                        slot["title_var"].set(title)
                    if letter is not None:
                        slot["letter_var"].set(letter)
                    if clear_cap:
                        slot["cap_enabled_var"].set(False)
                        tog = slot.get("toggle_cap")
                        if callable(tog):
                            tog(apply=False)
                        slot["cap_var"].set("")
                    elif cap_val is not None:
                        slot["cap_enabled_var"].set(True)
                        tog = slot.get("toggle_cap")
                        if callable(tog):
                            tog(apply=False)
                        slot["cap_var"].set(str(cap_val))
                    self._apply_role_cap(slot)
                    self._update_role_count_label(slot)
                    slot_title = slot["title_var"].get().strip() or "role"
                    ok = True
                    activity = f"{sender} edited {slot_title}"
            elif action == "clear_slot":
                slot = self._hub_find_role_slot_by_id(slot_id)
                if slot is None:
                    reason = "Role slot not found."
                else:
                    slot_title = slot["title_var"].get().strip() or "role"
                    self._clear_role_slot(slot)
                    ok = True
                    activity = f"{sender} cleared {slot_title}"
            elif action == "remove_slot":
                slot = self._hub_find_role_slot_by_id(slot_id)
                if slot is None:
                    reason = "Role slot not found."
                else:
                    slot_title = slot["title_var"].get().strip() or "role"
                    frame = slot.get("frame")
                    if frame is not None:
                        try:
                            frame.destroy()
                        except Exception:
                            pass
                    self._role_slots = [s for s in self._role_slots if s is not slot]
                    self._relayout_role_slots()
                    ok = True
                    activity = f"{sender} removed {slot_title}"
            else:
                reason = "Unknown role command."
        except Exception as exc:
            log.warning("[hub] role command %s failed: %s", action, exc)
            ok = False
            reason = "Could not apply role change."

        self._hub_record_role_cmd_done(cmd_id, ok, reason)
        if activity:
            self._hub_set_role_cofc_activity(activity)
        self._hub_save_role_waiting_state()
        ref_fn = getattr(self, "_refresh_role_waiting_ui", None)
        if callable(ref_fn):
            ref_fn()
        self._hub_role_publish_dirty = True
        if not getattr(self, "_hub_role_publish_inflight", False):
            self._hub_publish_role_state_now(force=True)

    def _hub_send_role_command(
        self,
        action: str,
        *,
        role_key: str = "",
        pilot: str = "",
        slot_id: str = "",
        preset_key: str = "",
        letter: str | None = "",
        title: str | None = "",
        cap: int | None = None,
        clear_cap: bool = False,
    ) -> None:
        if self._hub_is_role_owner():
            return
        if not self._hub_can_send_role_commands():
            self._hub_set_role_cofc_activity("The FC's FCTool must be running and up to date to change roles.")
            return
        if getattr(self, "_hub_role_cmd_inflight", False):
            return
        room = getattr(self, "_hub_room", None)
        if not room:
            return
        rid = str(room.get("room_id") or "").strip()
        if not rid:
            return
        cmd_id = f"rc_{secrets.token_hex(8)}"
        body: dict[str, Any] = {
            "cmd_id": cmd_id,
            "action": str(action),
            "sender_character": self._hub_active_sender_character(),
            "role_key": str(role_key or ""),
            "pilot": str(pilot or ""),
            "slot_id": str(slot_id or ""),
            "preset_key": str(preset_key or ""),
            "letter": None if letter is None else str(letter),
            "title": None if title is None else str(title),
            "cap": cap,
            "clear_cap": bool(clear_cap),
        }
        tok_override = getattr(self, "_hub_room_token_override", "")
        cmd_gen = getattr(self, "_hub_role_cmd_gen", 0)
        self._hub_role_cmd_inflight = True
        self._hub_refresh_cofc_role_view()
        ref_fn = getattr(self, "_refresh_role_waiting_ui", None)
        if callable(ref_fn):
            ref_fn()

        def _work() -> None:
            ok_http = False
            res: dict[str, Any] = {}
            try:
                ok_http, res = self._hub_client.send_role_command(
                    rid, body, token_override=tok_override
                )
            except Exception as exc:
                log.warning("[hub] send_role_command failed: %s", exc)
                res = {"ok": False, "reason": "The FC's FCTool did not answer."}

            def _done() -> None:
                # C9(e): Ignore late answers from before leave/rejoin.
                if cmd_gen != getattr(self, "_hub_role_cmd_gen", 0):
                    return
                self._hub_role_cmd_inflight = False
                if self._hub_matches_room(rid):
                    if ok_http and isinstance(res, dict) and res.get("ok"):
                        self._hub_set_role_cofc_activity("")
                    else:
                        msg = (
                            str(res.get("reason") or res.get("error") or "")
                            if isinstance(res, dict)
                            else ""
                        ) or "The FC's FCTool did not answer."
                        self._hub_set_role_cofc_activity(msg)
                    self._hub_refresh_cofc_role_view()
                    rf = getattr(self, "_refresh_role_waiting_ui", None)
                    if callable(rf):
                        rf()

            post = getattr(self, "_post_ui", None)
            if callable(post):
                post(_done)
            else:
                _done()

        threading.Thread(target=_work, daemon=True, name="hub-role-cmd").start()

    def _hub_role_ship_map(self) -> tuple[set[str], dict[str, str]]:
        in_fleet: set[str] = set()
        ships: dict[str, str] = {}
        for m in getattr(self, "_hub_last_enriched_members", None) or ():
            if not isinstance(m, dict):
                continue
            # AE3: Enriched roster rows store pilot names under character_name.
            nm = str(m.get("character_name") or m.get("name") or "").strip()
            if not nm:
                continue
            in_fleet.add(nm)
            ship = str(m.get("ship_name") or m.get("ship") or "").strip()
            if ship:
                ships[nm] = ship
        return in_fleet, ships

    def _hub_save_role_waiting_state(self) -> None:
        wl = getattr(self, "_role_waiting", None) or getattr(self, "_hub_role_waiting", None)
        if wl is None:
            return
        try:
            room = getattr(self, "_hub_room", None)
            rid = (
                str(room.get("room_id") or "").strip()
                if isinstance(room, dict)
                else ""
            ) or str(getattr(wl, "room_id", "") or "")
            export_fn = getattr(self, "_export_role_slots_for_save", None)
            if (
                not getattr(self, "_hub_role_slots_restored", False)
                and not getattr(self, "_role_slots", None)
                and getattr(wl, "saved_slots", None)
            ):
                # AE4: Never overwrite persisted slots with [] before _hub_room_ready restores them.
                slots_data = None
            else:
                slots_data = export_fn() if callable(export_fn) else None
            if not isinstance(room, dict) and slots_data:
                # E1 + F2: Slots prepared/saved while NO room is open belong to no room (""),
                # never to a previously closed room ID. Remember the queue's room ID in its
                # own field so opening a different fleet clears yesterday's waiting pilots.
                if rid and hasattr(wl, "set_queue_room_id") and not getattr(wl, "queue_room_id", ""):
                    wl.set_queue_room_id(rid)
                rid = ""
            wl.save_to_file(
                self._hub_role_state_path(),
                room_id=rid,
                slots=slots_data,
            )
        except Exception:
            log.debug("[hub] failed to save role_signup_state.json", exc_info=True)

    def _hub_cancel_role_publish(self) -> None:
        aid = getattr(self, "_hub_role_publish_after_id", None)
        self._hub_role_publish_after_id = None
        if aid is not None:
            root = getattr(self, "root", None)
            if root is not None:
                try:
                    root.after_cancel(aid)
                except Exception:
                    pass

    def _hub_schedule_role_state_publish(self, *, immediate: bool = False) -> None:
        if not self._hub_is_role_owner() or getattr(self, "_hub_awaiting_role_adopt", False):
            return
        room = getattr(self, "_hub_room", None)
        if not room or not self._hub_supports_role_signup():
            return
        self._hub_role_publish_dirty = True
        if getattr(self, "_hub_role_publish_inflight", False):
            return
        root = getattr(self, "root", None)
        if root is None or immediate:
            self._hub_publish_role_state_now()
            return
        if getattr(self, "_hub_role_publish_after_id", None) is not None:
            return
        try:
            self._hub_role_publish_after_id = root.after(
                400, self._hub_publish_role_state_now
            )
        except Exception:
            self._hub_publish_role_state_now()

    def _hub_build_role_state_payload(self) -> dict[str, Any]:
        wl = getattr(self, "_role_waiting", None) or getattr(self, "_hub_role_waiting", None)
        if wl is None:
            return {"presets": [], "statuses_by_pilot": {}, "slot_summary": [], "removed_ops": []}
        slots_fn = getattr(self, "_role_slots_data", None)
        presets_fn = getattr(self, "_role_presets_payload", None)
        slots_data = slots_fn() if callable(slots_fn) else []
        if callable(presets_fn):
            presets_data = presets_fn()
        else:
            presets_data = [
                {
                    "key": role_presets.preset_role_key(p, index=i),
                    "label": p[0],
                    "letter": p[1],
                    "title": p[2],
                    "cap": p[3],
                }
                for i, p in enumerate(role_presets.default_presets(getattr(self, "config", None)))
            ]
        return wl.build_published_state(slots_data, presets_data)

    def _hub_publish_role_state_now(self, *, force: bool = False) -> None:
        self._hub_role_publish_after_id = None
        if not self._hub_is_role_owner() or getattr(self, "_hub_awaiting_role_adopt", False):
            return
        room = getattr(self, "_hub_room", None)
        if not room or not self._hub_supports_role_signup():
            return
        rid = str(room.get("room_id") or "").strip()
        if not rid:
            return
        payload = self._hub_build_role_state_payload()
        import json as _json

        canon = _json.dumps(payload, sort_keys=True, separators=(",", ":"))
        pending_done = list(self._hub_role_pending_done_cmds[: hub_protocol.MAX_ROLE_DONE_CMDS])
        if not force and not pending_done and canon == getattr(self, "_hub_role_last_published_json", ""):
            self._hub_role_publish_dirty = False
            return
        send_payload = dict(payload)
        sent_ids: set[str] = set()
        if pending_done:
            send_payload["done_cmds"] = pending_done
            sent_ids = {str(d.get("cmd_id") or "") for d in pending_done if d.get("cmd_id")}
        self._hub_role_publish_dirty = False
        self._hub_role_publish_inflight = True
        tok_override = getattr(self, "_hub_room_token_override", "")

        def _work() -> None:
            ok = False
            try:
                res = self._hub_client.publish_role_state(
                    rid, send_payload, token_override=tok_override
                )
                ok = res is not False
            except Exception as exc:
                log.warning("[hub] publish_role_state failed: %s", exc)
            finally:
                def _done() -> None:
                    self._hub_role_publish_inflight = False
                    if self._hub_matches_room(rid):
                        if ok:
                            self._hub_role_last_published_json = canon
                            if sent_ids:
                                self._hub_role_pending_done_cmds = [
                                    d for d in self._hub_role_pending_done_cmds
                                    if str(d.get("cmd_id") or "") not in sent_ids
                                ]
                            if self._hub_role_pending_done_cmds:
                                self._hub_publish_role_state_now(force=True)
                            elif getattr(self, "_hub_role_publish_dirty", False):
                                self._hub_schedule_role_state_publish()
                        else:
                            # AE5: Keep dirty and clear hash so next snapshot retries.
                            self._hub_role_publish_dirty = True
                            self._hub_role_last_published_json = ""
                post = getattr(self, "_post_ui", None)
                if callable(post):
                    post(_done)
                else:
                    _done()

        threading.Thread(target=_work, daemon=True, name="hub-role-state").start()

    def _hub_sync_roles_from_snapshot(self, snap: dict[str, Any]) -> None:
        wl = getattr(self, "_role_waiting", None) or getattr(self, "_hub_role_waiting", None)
        if wl is None or not isinstance(snap, dict):
            return
        is_owner = self._hub_is_role_owner()
        if not is_owner:
            raw_rs = snap.get("role_state")
            if isinstance(raw_rs, dict):
                self._hub_cofc_role_state = dict(raw_rs)
                ref_fn = getattr(self, "_refresh_role_waiting_ui", None)
                if callable(ref_fn):
                    ref_fn()
                if isinstance(raw_rs.get("statuses_by_pilot"), dict):
                    return
        else:
            self._hub_cofc_role_state = None
        raw_signups = snap.get("role_signups")
        raw_leaves = snap.get("role_leaves")
        has_role_data = ("role_signups" in snap) or ("role_leaves" in snap)
        dirty_retry = bool(
            is_owner
            and self._hub_supports_role_signup()
            and getattr(self, "_hub_role_publish_dirty", False)
        )
        if not has_role_data and not dirty_retry:
            return
        in_fleet, ships = self._hub_role_ship_map()
        now_wall = time.time()
        changed = False
        if isinstance(raw_leaves, list) and hasattr(wl, "sync_hub_leaves"):
            left_pairs = wl.sync_hub_leaves(raw_leaves)
            if left_pairs:
                changed = True
                if is_owner:
                    leave_fn = getattr(self, "_remove_pilots_from_role_slots_for_leave", None)
                    if callable(leave_fn):
                        leave_fn(left_pairs)
        if isinstance(raw_signups, list):
            if wl.sync_hub_signups(
                raw_signups, now_wall=now_wall, ship_by_pilot=ships
            ):
                changed = True
        if in_fleet and not getattr(self, "_hub_roster_stale_non_boss", False):
            if wl.update_fleet_presence(in_fleet, ships, now_wall=now_wall):
                changed = True
        elif isinstance(raw_signups, list):
            # FCHUB-5: when our own fleet list is frozen (non-boss/handover), trust hub's in_fleet flag.
            hub_in_fleet = {
                str(e.get("pilot") or "").strip().casefold()
                for e in raw_signups
                if isinstance(e, dict) and e.get("in_fleet") is True
            }
            if hub_in_fleet and wl.update_fleet_presence(hub_in_fleet, ships, now_wall=now_wall):
                changed = True
        if wl.expire_stale(now_wall=now_wall):
            changed = True
        # AE2: Auto-fill open slots from waiting list on every Hub sync.
        if is_owner:
            fill_fn = getattr(self, "_fill_open_role_slots_from_waiting", None)
            if callable(fill_fn):
                if fill_fn(notify=False):
                    changed = True
        if changed:
            if is_owner:
                self._hub_save_role_waiting_state()
                self._hub_schedule_role_state_publish()
            ref_fn = getattr(self, "_refresh_role_waiting_ui", None)
            if callable(ref_fn):
                ref_fn()
        elif (
            is_owner
            and self._hub_supports_role_signup()
            and (
                getattr(self, "_hub_role_publish_dirty", False)
                or not getattr(self, "_hub_role_last_published_json", "")
            )
        ):
            self._hub_schedule_role_state_publish(immediate=True)

    def _hub_is_connected_legacy_without_fast_calls(self) -> bool:
        if not getattr(self, "_hub_room", None):
            return False
        if getattr(self, "_hub_state", "") != "connected":
            return False
        snap = getattr(self, "_hub_latest_snapshot", None)
        if not isinstance(snap, dict):
            return False
        feats = snap.get("features")
        if isinstance(feats, (list, tuple, set, frozenset)):
            return "fast_calls" not in feats
        return snap.get("status") == "open" or "features" not in snap

    def _hub_toggle_calls_tile(self) -> None:
        if not self._hub_is_enabled():
            return
        ctrl = getattr(self, "_info_tiles", None)
        if ctrl is None:
            return
        cur = bool(getattr(ctrl, "_tile_enabled", lambda _k: False)("calls"))
        if not cur and self._hub_is_connected_legacy_without_fast_calls():
            return
        try:
            ctrl.set_tile_enabled("calls", not cur)
        except Exception:
            log.debug("[hub] toggle calls tile failed", exc_info=True)

    def _hub_calls_callbacks(self) -> dict[str, Any]:
        return {
            "on_send": self._hub_send_fc_message,
            "on_open_editor": self._hub_open_calls_editor,
            "get_quick_texts": self._hub_get_quick_texts,
            "get_saved_calls": self._hub_get_saved_calls,
            "on_update_saved": self._hub_save_calls_lists,
            "on_open_type_popup": self._hub_open_call_popup_from_tile,
            "get_doctrine_context": self._hub_message_doctrine_context,
        }

    def _hub_active_sender_character(self) -> str:
        try:
            boss_auth = self._hub_active_boss_auth()
            name = str(getattr(boss_auth, "character_name", "") or "").strip()
            if name:
                return name
        except Exception:
            pass
        primary = getattr(self, "esi_auth", None)
        return str(getattr(primary, "character_name", "") or "").strip()

    def _hub_get_call_queue(self) -> fast_calls.CallSendQueue:
        q = getattr(self, "_hub_call_queue", None)
        if q is None:
            q = fast_calls.CallSendQueue()
            self._hub_call_queue = q
        return q

    def _hub_cancel_call_queue_drain(self) -> None:
        aid = getattr(self, "_hub_call_retry_after_id", None)
        self._hub_call_retry_after_id = None
        if aid is not None:
            root = getattr(self, "root", None)
            if root is not None:
                try:
                    root.after_cancel(aid)
                except Exception:
                    pass

    def _hub_schedule_call_queue_drain(self, delay_ms: int) -> None:
        self._hub_cancel_call_queue_drain()
        root = getattr(self, "root", None)
        if root is None or not callable(getattr(root, "after", None)):
            return
        ms = max(50, int(delay_ms or 50))
        try:
            self._hub_call_retry_after_id = root.after(
                ms, self._hub_drain_call_queue
            )
        except Exception:
            self._hub_call_retry_after_id = None

    def _hub_drain_call_queue(self) -> None:
        self._hub_call_retry_after_id = None
        room = getattr(self, "_hub_room", None)
        q = self._hub_get_call_queue()
        if not room:
            q.clear()
            self._hub_set_calls_waiting(False, queued=0)
            return
        cur_rid = str(room["room_id"])
        q.drop_other_rooms(cur_rid)
        now = time.monotonic()
        item = q.pop_if_ready(now)
        if item is None:
            if q.has_pending():
                self._hub_set_calls_waiting(True, queued=q.pending_count())
                self._hub_schedule_call_queue_drain(q.remaining_ms(now))
            else:
                self._hub_set_calls_waiting(False, queued=0)
            return
        self._hub_dispatch_fc_message(
            cur_rid,
            item.text,
            list(item.groups),
            list(item.hulls),
            desc=item.desc,
            client_msg_id=item.client_msg_id,
            targets=list(item.targets) if item.targets else None,
        )

    def _hub_resolve_message_targets_now(
        self,
        targets: list[tuple[str, str]],
    ) -> tuple[bool, list[str], list[str], str]:
        """Resolve *targets* against current fleet snapshot & doctrine right before sending.

        Returns ``(ok, groups, hulls, error_msg)``.
        """
        import message_targets as mt

        snap = getattr(self, "_hub_latest_snapshot", None)
        reach = snap.get("message_reach") if isinstance(snap, dict) else {}
        _dname, tag_idx = self._hub_message_doctrine_context()
        mode, resolved_hulls = mt.resolve_targets_to_fleet_hulls(targets, reach, tag_idx)
        if mode == "everyone":
            return (True, ["everyone"], [], "")
        if not resolved_hulls:
            return (False, [], [], "Nobody in the fleet flies that")
        max_hulls = (
            hub_protocol.MAX_FC_MESSAGE_HULLS
            if self._hub_supports_message_targets()
            else hub_protocol.LEGACY_MAX_FC_MESSAGE_HULLS
        )
        if len(resolved_hulls) > max_hulls:
            return (False, [], [], "Too many ship types for this hub version")
        return (True, [], resolved_hulls, "")

    def _hub_dispatch_fc_message(
        self,
        rid: str,
        clean_text: str,
        clean_groups: list[str],
        clean_hulls: list[str],
        *,
        desc: str = "",
        client_msg_id: str = "",
        targets: list[Any] | tuple[Any, ...] | None = None,
    ) -> bool:
        import message_targets as mt

        q = self._hub_get_call_queue()
        norm_targets = (
            mt.normalize_targets(targets)
            if targets is not None
            else mt.normalize_targets(mt.migrate_legacy_targets(clean_groups, clean_hulls))
        )
        summary = (
            mt.format_targets_summary(norm_targets)
            if norm_targets
            else fast_calls.format_target_summary(clean_groups, clean_hulls)
        )
        call_desc = str(desc or "").strip() or f'{summary} "{clean_text}"'
        eff_msg_id = str(client_msg_id or "").strip() or secrets.token_hex(12)

        # Resolve targets at the moment the message actually leaves (never freeze ships in queue).
        if norm_targets:
            ok_res, send_groups, send_hulls, err_msg = self._hub_resolve_message_targets_now(norm_targets)
            if not ok_res:
                self._hub_set_calls_error(err_msg, is_rate_limit=False)
                self._hub_failed_call_retry = (
                    rid, clean_text, mt.canonical_targets_tuple(norm_targets), eff_msg_id
                )
                self._hub_restore_failed_call(
                    clean_text, [], [], targets=mt.targets_to_dicts(norm_targets)
                )
                if q.has_pending():
                    self._hub_set_calls_waiting(True, queued=q.pending_count())
                    self._hub_schedule_call_queue_drain(q.remaining_ms(time.monotonic()))
                else:
                    self._hub_set_calls_waiting(False, queued=0)
                return False
        else:
            send_groups = list(clean_groups)
            send_hulls = list(clean_hulls)

        now = time.monotonic()
        q.record_sent(now)
        # AD1: Do NOT set _hub_last_call_desc until the hub accepts with a valid msg_id.
        if q.has_pending():
            self._hub_set_calls_waiting(True, queued=q.pending_count())
            self._hub_schedule_call_queue_drain(q.remaining_ms(now))
        else:
            self._hub_set_calls_waiting(False, queued=0)
        tok_override = getattr(self, "_hub_room_token_override", "")
        sender_char = self._hub_active_sender_character()
        sent_call = (
            clean_text,
            list(send_groups),
            list(send_hulls),
            call_desc,
            eff_msg_id,
            tuple(norm_targets),
        )

        def _work() -> None:
            kwargs: dict[str, Any] = {
                "token_override": tok_override,
                "client_msg_id": eff_msg_id,
            }
            if sender_char:
                kwargs["sender_character"] = sender_char
            ok, res = self._hub_client.send_fc_message(
                rid,
                clean_text,
                send_groups,
                send_hulls,
                **kwargs,
            )
            self._post_ui(self._hub_on_fc_message_sent, rid, ok, res, sent_call)

        threading.Thread(target=_work, daemon=True, name="hub-fc-msg").start()
        return True

    def _hub_send_fc_message(
        self,
        text: str,
        groups: list[str] = (),  # type: ignore[assignment]
        hulls: list[str] = (),   # type: ignore[assignment]
        desc: str = "",
        *,
        targets: list[Any] | tuple[Any, ...] | None = None,
    ) -> bool:
        import message_targets as mt

        self._hub_last_call_desc = ""
        self._hub_begin_calls_send()
        room = getattr(self, "_hub_room", None)
        if not room:
            self._hub_set_calls_error("Open or join a room first.")
            return False
        clean_text = hub_protocol.sanitize_fc_message_text(text)
        if not clean_text:
            self._hub_set_calls_error("Enter a message first.")
            return False
        clean_groups = [str(g or "").strip().lower() for g in (groups or ()) if str(g or "").strip()]
        clean_hulls = [str(h or "").strip() for h in (hulls or ()) if str(h or "").strip()]
        norm_targets = (
            mt.normalize_targets(targets)
            if targets is not None
            else mt.normalize_targets(mt.migrate_legacy_targets(clean_groups, clean_hulls))
        )
        if not norm_targets and not clean_groups and not clean_hulls:
            self._hub_set_calls_error("Select at least one recipient.")
            return False
        rid = str(room["room_id"])
        summary = (
            mt.format_targets_summary(norm_targets)
            if norm_targets
            else fast_calls.format_target_summary(clean_groups, clean_hulls)
        )
        call_desc = str(desc or "").strip() or f'{summary} "{clean_text}"'
        # Retry dedupe key hangs on FC's CHOICE, never on the resolved hull list.
        canon_choice = (
            mt.canonical_targets_tuple(norm_targets)
            if norm_targets
            else (tuple(sorted(clean_groups)), tuple(sorted(clean_hulls)))
        )
        call_key = (rid, clean_text, canon_choice)
        retry_info = getattr(self, "_hub_failed_call_retry", None)
        if retry_info is not None and len(retry_info) == 4 and retry_info[:3] == call_key:
            eff_msg_id = str(retry_info[3])
            self._hub_failed_call_retry = None
        else:
            self._hub_failed_call_retry = None
            eff_msg_id = secrets.token_hex(12)
        q = self._hub_get_call_queue()
        now = time.monotonic()
        # Only reset retries when completely idle with no active 429 backoff.
        if not q.has_pending() and not q.in_backoff(now) and q.can_send(now):
            q.reset_retries()
        if not q.can_send(now):
            if not q.enqueue(
                clean_text, clean_groups, clean_hulls, now,
                room_id=rid, desc=call_desc, client_msg_id=eff_msg_id,
                targets=norm_targets or None,
            ):
                self._hub_set_calls_error("Wait a moment")
                return False
            self._hub_set_calls_waiting(True, queued=q.pending_count())
            self._hub_schedule_call_queue_drain(q.remaining_ms(now))
            return True
        return self._hub_dispatch_fc_message(
            rid, clean_text, clean_groups, clean_hulls,
            desc=call_desc, client_msg_id=eff_msg_id,
            targets=norm_targets or None,
        )

    def _hub_on_fc_message_sent(
        self,
        rid: str,
        ok: bool,
        result: dict[str, Any],
        sent_call: tuple[Any, ...] | None = None,
    ) -> None:
        if not self._hub_matches_room(rid):
            return
        sc_text = str(sent_call[0]) if sent_call is not None else ""
        sc_groups = list(sent_call[1]) if sent_call is not None else []
        sc_hulls = list(sent_call[2]) if sent_call is not None else []
        sc_msg_id = str(sent_call[4]) if (sent_call is not None and len(sent_call) >= 5) else ""
        sc_targets = list(sent_call[5]) if (sent_call is not None and len(sent_call) >= 6) else None
        import message_targets as _mt
        sc_canon_choice = (
            _mt.canonical_targets_tuple(sc_targets)
            if sc_targets
            else (tuple(sorted(sc_groups)), tuple(sorted(sc_hulls)))
        )
        sc_desc = (
            str(sent_call[3])
            if (sent_call is not None and len(sent_call) >= 4 and sent_call[3])
            else (
                f'{_mt.format_targets_summary(sc_targets)} "{sc_text}"'
                if sc_targets
                else (
                    f'{fast_calls.format_target_summary(sc_groups, sc_hulls)} "{sc_text}"'
                    if sent_call is not None
                    else ""
                )
            )
        )
        data = result if isinstance(result, dict) else {}
        if not ok:
            err = str(data.get("error") or "Could not send message.")
            status = int(data.get("status") or 0)
            if status == 429:
                q = self._hub_get_call_queue()
                now = time.monotonic()
                retry_after = data.get("retry_after_s")
                requeued = True
                if sent_call is not None:
                    requeued = q.requeue_front(
                        sc_text, sc_groups, sc_hulls,
                        room_id=rid, desc=sc_desc, client_msg_id=sc_msg_id,
                        targets=sc_targets,
                    )
                if not requeued:
                    self._hub_set_calls_error("Wait a moment")
                    if sent_call is not None:
                        if sc_msg_id:
                            self._hub_failed_call_retry = (
                                rid, sc_text, sc_canon_choice, sc_msg_id
                            )
                        self._hub_restore_failed_call(
                            sc_text, sc_groups, sc_hulls,
                            targets=(_mt.targets_to_dicts(sc_targets) if sc_targets else None),
                        )
                    return
                hold_until = q.record_rate_limited(now, retry_after_s=retry_after)
                if hold_until is None:
                    self._hub_cancel_call_queue_drain()
                    dropped_total = q.last_dropped_count
                    extra = max(0, dropped_total - (1 if sent_call is not None else 0))
                    err_msg = (
                        f"Hub busy (rate limited). {extra} queued message(s) not sent."
                        if extra > 0
                        else "Hub busy (rate limited). Please try again."
                    )
                    self._hub_set_calls_error(err_msg, is_rate_limit=False)
                    if sent_call is not None:
                        if sc_msg_id:
                            self._hub_failed_call_retry = (
                                rid, sc_text, sc_canon_choice, sc_msg_id
                            )
                        self._hub_restore_failed_call(
                            sc_text, sc_groups, sc_hulls,
                            targets=(_mt.targets_to_dicts(sc_targets) if sc_targets else None),
                        )
                    return
                self._hub_set_calls_waiting(True, queued=q.pending_count())
                self._hub_schedule_call_queue_drain(q.remaining_ms(now))
                return
            self._hub_set_calls_error(err, is_rate_limit=False)
            if sent_call is not None:
                if sc_msg_id:
                    self._hub_failed_call_retry = (
                        rid, sc_text, sc_canon_choice, sc_msg_id
                    )
                self._hub_restore_failed_call(
                    sc_text, sc_groups, sc_hulls,
                    targets=(_mt.targets_to_dicts(sc_targets) if sc_targets else None),
                )
            return
        self._hub_failed_call_retry = None
        q = self._hub_get_call_queue()
        q.reset_retries()
        raw_id = data.get("id")
        if raw_id is None:
            raw_id = data.get("msg_id")
        if raw_id is None:
            raw_id = data.get("message_id")
        msg_id: int | None = None
        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
            msg_id = raw_id
        shown = data.get("acked", data.get("shown", data.get("delivered", 0)))
        total = data.get(
            "targeted",
            data.get("total", data.get("recipient_count", data.get("sent_to", 0))),
        )
        try:
            shown_i = max(0, int(shown or 0))
        except (TypeError, ValueError):
            shown_i = 0
        try:
            total_i = max(0, int(total or 0))
        except (TypeError, ValueError):
            total_i = 0
        # AD1: Only record _hub_last_call_desc when hub returned a valid msg_id.
        desc = sc_desc if msg_id is not None else ""
        if msg_id is not None:
            self._hub_last_call_desc = desc
            ml = getattr(self, "_member_link", None)
            if ml is not None:
                ml.record_own_sent_message(msg_id)
        else:
            self._hub_last_call_desc = ""
        waiting_count = q.pending_count()
        for ui in self._hub_msg_targets_ui():
            try:
                if waiting_count > 0:
                    ui.track_sent_fc_message(
                        msg_id, shown_i, total_i, desc=desc, waiting_count=waiting_count,
                        text=sc_text, groups=sc_groups, hulls=sc_hulls,
                    )
                else:
                    ui.track_sent_fc_message(
                        msg_id, shown_i, total_i, desc=desc,
                        text=sc_text, groups=sc_groups, hulls=sc_hulls,
                    )
            except TypeError:
                try:
                    ui.track_sent_fc_message(msg_id, shown_i, total_i, desc=desc)
                except TypeError:
                    try:
                        ui.track_sent_fc_message(msg_id, shown_i, total_i)
                    except Exception:
                        pass
                except Exception:
                    pass
            except Exception:
                pass
        strip = self._hub_calls_tile_strip()
        if strip is not None:
            try:
                if waiting_count > 0:
                    strip.set_waiting(True, queued=waiting_count)
                else:
                    strip.set_waiting(False, queued=0)
                try:
                    strip.track_sent_message(
                        msg_id, shown_i, total_i, desc=desc,
                        text=sc_text, groups=sc_groups, hulls=sc_hulls,
                    )
                except TypeError:
                    strip.track_sent_message(msg_id, shown_i, total_i, desc=desc)
            except Exception:
                pass

    # -- Fast Calls editor, popup & global hotkeys --------------------------

    def _hub_open_calls_editor(self) -> None:
        from calls_panel import CallsEditorDialog

        dlg = getattr(self, "_hub_calls_editor_dlg", None)
        if dlg is not None and dlg.exists():
            dlg.bring_to_front()
            return
        parent = getattr(self, "root", None)
        if parent is None:
            return
        snap = getattr(self, "_hub_latest_snapshot", None)
        active_hulls: list[str] = []
        if isinstance(snap, dict):
            reach = snap.get("message_reach")
            if isinstance(reach, dict) and isinstance(reach.get("by_hull"), dict):
                active_hulls = [str(k) for k in reach["by_hull"].keys() if str(k).strip()]
        self._hub_calls_editor_dlg = CallsEditorDialog(
            parent,
            quick_texts=self._hub_get_quick_texts(),
            saved_calls=self._hub_get_saved_calls(),
            calls_hotkey=self._hub_get_calls_hotkey(),
            on_save=self._hub_save_calls_config,
            on_close=lambda: setattr(self, "_hub_calls_editor_dlg", None),
            active_hulls=active_hulls,
            get_doctrine_context=self._hub_message_doctrine_context,
            get_reach=lambda: (
                getattr(self, "_hub_latest_snapshot", None).get("message_reach", {})
                if isinstance(getattr(self, "_hub_latest_snapshot", None), dict)
                else {}
            ),
        )

    def _hub_open_call_popup_from_tile(
        self,
        groups: list[str] | tuple[str, ...] = (),
        hulls: list[str] | tuple[str, ...] = (),
        text: str = "",
        *,
        targets: list[Any] | tuple[Any, ...] | None = None,
    ) -> None:
        prefill = None
        if targets or groups or hulls or text:
            prefill = {
                "groups": list(groups or ()),
                "hulls": list(hulls or ()),
                "text": str(text or ""),
            }
            if targets is not None:
                prefill["targets"] = list(targets)
        self._hub_open_call_popup(prefill_call=prefill)

    def _hub_open_call_popup(self, prefill_call: dict[str, Any] | None = None) -> None:
        from calls_panel import CallHotkeyPopup

        if not self._hub_is_enabled():
            return
        if self._hub_is_connected_legacy_without_fast_calls():
            return
        has_room = bool(getattr(self, "_hub_room", None))
        is_connected = has_room and self._hub_supports_fast_calls()
        dlg = getattr(self, "_hub_call_popup_dlg", None)
        if dlg is not None and dlg.exists():
            try:
                dlg.cancel()
            except Exception:
                pass
        parent = getattr(self, "root", None)
        if parent is None:
            return

        def _get_reach() -> dict[str, Any]:
            snap = getattr(self, "_hub_latest_snapshot", None)
            if isinstance(snap, dict) and isinstance(snap.get("message_reach"), dict):
                return snap["message_reach"]
            return {}

        self._hub_call_popup_dlg = CallHotkeyPopup(
            parent,
            get_reach=_get_reach,
            on_send=self._hub_send_fc_message,
            prefill_call=(prefill_call if is_connected else None),
            on_close=lambda: setattr(self, "_hub_call_popup_dlg", None),
            on_focus_failed=lambda msg: self._hub_set_calls_error(msg),
            get_doctrine_context=self._hub_message_doctrine_context,
            connected=is_connected,
        )

    def _hub_close_calls_dialogs(self) -> None:
        ed = getattr(self, "_hub_calls_editor_dlg", None)
        self._hub_calls_editor_dlg = None
        if ed is not None:
            try:
                ed.close()
            except Exception:
                pass
        pop = getattr(self, "_hub_call_popup_dlg", None)
        self._hub_call_popup_dlg = None
        if pop is not None:
            try:
                pop.cancel()
            except Exception:
                pass

    def _hub_external_hotkey_specs(self) -> dict[tuple[int, int], str]:
        """Collect existing preview / overview-scan hotkey specs so they always win."""
        out: dict[tuple[int, int], str] = {}
        # 1. Preview hotkeys (live service bindings or config)
        prev_svc = getattr(self, "_preview_hotkeys", None)
        prev_bindings = getattr(prev_svc, "_bindings", None) if prev_svc is not None else None
        if isinstance(prev_bindings, dict) and prev_bindings:
            for spec in prev_bindings.values():
                if isinstance(spec, tuple) and len(spec) == 2:
                    out[spec] = "preview"
        else:
            prev_cfg_fn = getattr(self, "_preview_cfg", None)
            prev_build_fn = getattr(self, "_preview_hotkey_bindings", None)
            if callable(prev_cfg_fn) and callable(prev_build_fn):
                try:
                    pcfg = prev_cfg_fn() or {}
                    live_keys = {
                        c.key
                        for c in (getattr(self, "_preview_clients", None) or {}).values()
                        if not getattr(c, "is_login", False)
                    }
                    b_map, _a_map, _errs = prev_build_fn(pcfg.get("hotkeys", {}), live_keys)
                    for spec in (b_map or {}).values():
                        if isinstance(spec, tuple) and len(spec) == 2:
                            out[spec] = "preview"
                except Exception:
                    pass
        # 2. Overview scan hotkey (live service bindings or config)
        ov_svc = getattr(self, "_ovscan_hotkeys", None)
        ov_bindings = getattr(ov_svc, "_bindings", None) if ov_svc is not None else None
        if isinstance(ov_bindings, dict) and ov_bindings:
            for spec in ov_bindings.values():
                if isinstance(spec, tuple) and len(spec) == 2:
                    out[spec] = "overview scan"
        else:
            ov_cfg_fn = getattr(self, "_ovscan_cfg", None)
            if callable(ov_cfg_fn):
                try:
                    combo = str((ov_cfg_fn() or {}).get("hotkey") or "").strip()
                    if combo:
                        out[hotkey_service.parse_hotkey(combo)] = "overview scan"
                except Exception:
                    pass
        return out

    def _hub_check_calls_hotkey_conflicts(
        self, calls_hotkey: str, saved_calls: list[dict[str, Any]]
    ) -> str:
        """Check internal duplicates and collisions with existing preview/ovscan hotkeys."""
        external = self._hub_external_hotkey_specs()
        seen: dict[tuple[int, int], str] = {}
        if calls_hotkey:
            try:
                spec = hotkey_service.parse_hotkey(calls_hotkey)
            except ValueError:
                return f"Invalid hotkey: {calls_hotkey}"
            if spec in external:
                return f"Hotkey conflict: {calls_hotkey} is already used by {external[spec]}."
            seen[spec] = "quick-message hotkey"
        for call in saved_calls:
            hk = str(call.get("hotkey") or "").strip()
            if not hk:
                continue
            try:
                spec = hotkey_service.parse_hotkey(hk)
            except ValueError:
                return f"Invalid hotkey: {hk}"
            if spec in external:
                return f"Hotkey conflict: {hk} is already used by {external[spec]}."
            if spec in seen:
                return f"Hotkey conflict: {hk} is already used by {seen[spec]}."
            seen[spec] = str(call.get("label") or call.get("text") or "saved message")
        return ""

    def _hub_build_calls_hotkey_bindings(self) -> tuple[dict[int, tuple[int, int]], dict[int, dict[str, Any]]]:
        bindings: dict[int, tuple[int, int]] = {}
        mapping: dict[int, dict[str, Any]] = {}
        external = self._hub_external_hotkey_specs()
        seen_specs: set[tuple[int, int]] = set(external.keys())
        next_id = 100
        global_hk = self._hub_get_calls_hotkey()
        if global_hk:
            try:
                spec = hotkey_service.parse_hotkey(global_hk)
                if spec in external:
                    log.warning(
                        "[hub] calls hotkey skipped (used by %s): %s",
                        external[spec],
                        global_hk,
                    )
                else:
                    seen_specs.add(spec)
                    bindings[next_id] = spec
                    mapping[next_id] = {"kind": "input", "hotkey": global_hk}
                    next_id += 1
            except ValueError:
                pass
        for call in self._hub_get_saved_calls():
            hk = str(call.get("hotkey") or "").strip()
            if not hk:
                continue
            try:
                spec = hotkey_service.parse_hotkey(hk)
            except ValueError:
                continue
            if spec in seen_specs:
                log.warning(
                    "[hub] duplicate calls hotkey skipped for saved call %r: %s",
                    call.get("label", ""),
                    hk,
                )
                continue
            seen_specs.add(spec)
            bindings[next_id] = spec
            mapping[next_id] = {"kind": "saved", "call": dict(call), "hotkey": hk}
            next_id += 1
        return bindings, mapping

    def _hub_sync_calls_hotkeys(self, *, report_to_ui: bool = True) -> str:
        if not self._hub_is_enabled():
            self._hub_stop_calls_hotkeys()
            return ""
        bindings, mapping = self._hub_build_calls_hotkey_bindings()
        if not bindings:
            self._hub_stop_calls_hotkeys()
            return ""
        self._hub_calls_hotkey_map = mapping
        _panel = getattr(self, "_hub_panel", None)
        if _panel is not None:
            _ap = getattr(_panel, "active_panel", None)
            if _ap is not None:
                _ap.set_calls_hotkey_hint(bool(self._hub_get_calls_hotkey()))
        svc = getattr(self, "_hub_calls_hotkey_svc", None)
        if svc is None:
            svc = hotkey_service.HotkeyService()
            self._hub_calls_hotkey_svc = svc
        svc.start(bindings)
        warn_text = ""
        failures = getattr(svc, "failures", None)
        if isinstance(failures, dict) and failures:
            failed_msgs: list[str] = []
            for hk_id, err_code in failures.items():
                entry = mapping.get(hk_id) or {}
                hk_label = str(entry.get("hotkey") or hk_id)
                desc = hotkey_service.format_error(int(err_code))
                log.warning("[hub] calls hotkey %s failed: %s", hk_label, desc)
                failed_msgs.append(f"{hk_label} ({desc})")
            warn_text = "Message hotkey failed: " + ", ".join(failed_msgs)
            if report_to_ui:
                for ui in self._hub_msg_targets_ui():
                    try:
                        ui.set_message(warn_text, FG_ORANGE)
                    except Exception:
                        pass
                ed = getattr(self, "_hub_calls_editor_dlg", None)
                if ed is not None and ed.exists():
                    try:
                        ed._status_lbl.configure(text=warn_text, fg=FG_ORANGE)
                    except Exception:
                        pass
        self._hub_schedule_calls_hotkey_poll()
        return warn_text

    def _hub_schedule_calls_hotkey_poll(self) -> None:
        if getattr(self, "_hub_calls_hotkey_poll_id", None) is not None:
            return
        root = getattr(self, "root", None)
        if root is None or not callable(getattr(root, "after", None)):
            return
        try:
            self._hub_calls_hotkey_poll_id = root.after(
                100, self._hub_poll_calls_hotkeys
            )
        except Exception:
            self._hub_calls_hotkey_poll_id = None

    def _hub_poll_calls_hotkeys(self) -> None:
        self._hub_calls_hotkey_poll_id = None
        svc = getattr(self, "_hub_calls_hotkey_svc", None)
        if svc is None or not self._hub_is_enabled():
            return
        mapping = getattr(self, "_hub_calls_hotkey_map", {})
        while True:
            try:
                hk_id = svc.events.get_nowait()
            except queue.Empty:
                break
            entry = mapping.get(hk_id)
            if not entry:
                continue
            if entry.get("kind") == "saved":
                self._hub_open_call_popup(prefill_call=entry.get("call"))
            else:
                self._hub_open_call_popup(prefill_call=None)
        self._hub_schedule_calls_hotkey_poll()

    def _hub_stop_calls_hotkeys(self) -> None:
        aid = getattr(self, "_hub_calls_hotkey_poll_id", None)
        self._hub_calls_hotkey_poll_id = None
        if aid is not None:
            root = getattr(self, "root", None)
            if root is not None:
                try:
                    root.after_cancel(aid)
                except Exception:
                    pass
        svc = getattr(self, "_hub_calls_hotkey_svc", None)
        self._hub_calls_hotkey_svc = None
        self._hub_calls_hotkey_map = {}
        if svc is not None:
            try:
                svc.stop()
            except Exception:
                pass

    @staticmethod
    def _safe_rest(fn, *args, **kwargs) -> None:
        try:
            fn(*args, **kwargs)
        except Exception as exc:
            log.warning("[hub] REST call failed: %s", exc)

    def _hub_matches_room(self, expected_room_id: str | None) -> bool:
        if expected_room_id is None:
            return True
        cur = getattr(self, "_hub_room", None)
        return cur is not None and str(cur.get("room_id") or "") == str(expected_room_id)

    # -- SSE handlers -------------------------------------------------------

    def _hub_on_stream_state(
        self, state: str, expected_room_id: str | None = None, stream_gen: int | None = None
    ) -> None:
        if stream_gen is not None and stream_gen != getattr(self, "_hub_stream_gen", 0):
            return
        if not self._hub_matches_room(expected_room_id):
            return
        self._hub_state = state
        room = self._hub_room or {}
        code = room.get("member_code") or ""
        if state == "connected":
            self._hub_auth_failed = False
            self._hub_last_error_msg = ""
            self._hub_last_error_color = FG_DIM
            self._hub_restore_normal_badge()
            self._hub_refresh_motd_preview()
            if self._hub_panel and self._hub_panel.exists():
                try:
                    ap = getattr(self._hub_panel, "active_panel", None) or self._hub_panel
                    lbl = getattr(ap, "_msg_lbl", None)
                    cur_msg = str(lbl.cget("text") or "") if lbl is not None else ""
                except Exception:
                    cur_msg = ""
                if (
                    cur_msg in ("Reconnecting to hub...", "Connecting to hub...")
                    or "did not accept your fc key" in cur_msg.lower()
                ):
                    if code:
                        self._hub_panel.set_message(f"Room ready ({code}).", FG_GREEN)
                    else:
                        self._hub_panel.set_message("", FG_DIM)
        elif state == "auth_error":
            self._hub_active_cynos = {}
            if bool(room.get("is_cofc_session")):
                rid = str(room.get("room_id") or "")
                cid = int(room.get("_auto_linked_char_id") or 0)
                if not cid:
                    cid = self._cofc_get_linker().get_active_session_char()
                self._cofc_recover_auth_lost_async(rid, cid)
                return
            if bool(room.get("is_cofc_secret")):
                self._hub_last_error_msg = "Ask your FC for the new code."
                self._hub_last_error_color = FG_RED
                self._hub_set_badge("HUB: check key", FG_RED)
                if self._hub_panel and self._hub_panel.exists():
                    self._hub_panel.set_message("Ask your FC for the new code.", FG_RED)
            else:
                self._hub_auth_failed = True
                self._hub_last_error_msg = "The hub did not accept your FC key. Open Hub > Setup and enter it again."
                self._hub_last_error_color = FG_RED
                self._hub_refresh_motd_preview()
                self._hub_set_badge("HUB: check key", FG_RED)
                if self._hub_panel and self._hub_panel.exists():
                    self._hub_panel.set_message("The hub did not accept your FC key. Open Hub > Setup and enter it again.", FG_RED)
        elif state == "not_found":
            fid = room.get("eve_fleet_id")
            if fid is None:
                fid = self._hub_last_roster_fleet_id
            is_other_room = bool(
                _hub_is_cofc_token_room(room)
                or (room.get("_joined_by_room_id", False) and not room.get("is_owner", False))
            )
            pending = getattr(self, "_hub_pending_own_fleet", None)
            self._hub_detach_room(mark_ended=False)
            if is_other_room and pending is not None and self._hub_maybe_open_pending_own_fleet(pending):
                return
            cfg = self._hub_cfg()
            closed, _disbanded, _suppressed = self._hub_fleet_id_sets()
            try:
                fleet_closed = fid is not None and int(fid) in closed
            except (TypeError, ValueError):
                fleet_closed = False
            if (
                not is_other_room
                and self._hub_is_enabled()
                and cfg.get("auto_create_room", True)
                and not fleet_closed
                and time.monotonic() >= self._hub_recreate_after
            ):
                self._hub_recreate_after = time.monotonic() + 30.0
                self._hub_auto_retry_after = max(
                    self._hub_auto_retry_after, self._hub_recreate_after
                )
                self._hub_set_badge("HUB: ...", FG_YELLOW)
                self._hub_auto_inflight = True
                # FCHUB-6: preserve alt boss_auth when reopening a room the hub lost.
                saved_boss = getattr(self, "_hub_boss_auth", None) or getattr(self, "_hub_last_boss_auth", None)
                self._hub_start_or_join_room(
                    eve_fleet_id=fid,
                    _auto_created=True,
                    boss_auth=saved_boss,
                )
            else:
                self._hub_auto_retry_after = max(
                    self._hub_auto_retry_after, self._hub_recreate_after
                )
                self._hub_set_badge("HUB: --", FG_DIM)
            return
        elif state == "unconfigured":
            self._hub_set_badge("HUB: set up", FG_ORANGE)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message("Set Hub URL and Org FC Key first.", FG_ORANGE)
        elif state == "error":
            self._hub_last_error_msg = "Cannot reach the hub. Check your internet, then the address in Hub > Setup."
            self._hub_last_error_color = FG_RED
            self._hub_set_badge("HUB: offline", FG_RED)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message("Cannot reach the hub. Check your internet, then the address in Hub > Setup.", FG_RED)
        elif state == "closed":
            pending = getattr(self, "_hub_pending_own_fleet", None)
            self._hub_auto_fleet_id = None
            self._hub_boss_auth = None
            self._hub_clear_room_state(expected_room_id)
            if pending is not None:
                self._hub_maybe_open_pending_own_fleet(pending)
            return
        elif state in ("connecting", "reconnecting"):
            self._hub_set_badge("HUB: ...", FG_YELLOW)
            if self._hub_panel and self._hub_panel.exists():
                cur_msg = ""
                try:
                    ap = getattr(self._hub_panel, "active_panel", None) or self._hub_panel
                    lbl = getattr(ap, "_msg_lbl", None)
                    if lbl is not None:
                        cur_msg = str(lbl.cget("text") or "")
                except Exception:
                    cur_msg = ""
                if cur_msg.startswith("Room ready"):
                    self._hub_panel.set_message(
                        "Reconnecting to hub..." if state == "reconnecting" else "Connecting to hub...",
                        FG_YELLOW,
                    )
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(room, state)

    def _hub_on_secret_rotated(
        self, payload: dict[str, Any], expected_room_id: str | None = None
    ) -> None:
        if not self._hub_matches_room(expected_room_id) or not self._hub_room:
            return
        new_code = str((payload or {}).get("fc_code") or "").strip() if isinstance(payload, dict) else ""
        if not new_code:
            return
        rid = str(self._hub_room["room_id"])
        self._hub_save_fc_code(rid, new_code)
        self._hub_room["fc_code"] = new_code
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(self._hub_room, self._hub_state)
            self._hub_panel.set_message("Co-FC code rotated automatically.", FG_YELLOW)

    def _hub_apply_snapshot(self, snap: dict[str, Any], expected_room_id: str | None = None) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        self._hub_latest_snapshot = snap
        self._hub_note_muted(snap)
        self._hub_snapshot_at = time.monotonic()
        # SYS-3/AW2/AW13: follow role/doctrine ownership separately from hard room owner.
        cur_room = getattr(self, "_hub_room", None)
        if cur_room is not None and isinstance(snap, dict):
            if not _hub_is_cofc_token_room(cur_room):
                if isinstance(snap.get("is_owner"), bool):
                    cur_room["is_owner"] = snap["is_owner"]
                if isinstance(snap.get("can_manage_roles"), bool):
                    prev_can = bool(cur_room.get("can_manage_roles", cur_room.get("is_owner", False)))
                    cur_room["can_manage_roles"] = snap["can_manage_roles"]
                    wl_snap = getattr(self, "_role_waiting", None) or getattr(self, "_hub_role_waiting", None)
                    need_adopt = bool(
                        (not prev_can and snap["can_manage_roles"])
                        or (snap["can_manage_roles"] and getattr(self, "_hub_awaiting_role_adopt", False))
                    )
                    if need_adopt and isinstance(snap.get("role_state"), dict):
                        # E4: Prefer the fresh snapshot role_state over cached _hub_cofc_role_state.
                        rs_adopt = snap.get("role_state")
                        if not isinstance(rs_adopt, dict):
                            rs_adopt = getattr(self, "_hub_cofc_role_state", None)
                        hub_signups = snap.get("role_signups") if isinstance(snap.get("role_signups"), list) else None
                        hub_leaves = snap.get("role_leaves") if isinstance(snap.get("role_leaves"), list) else None
                        tr_adopt = True
                        tr_publish = True
                        if wl_snap is not None:
                            export_fn = getattr(self, "_export_role_slots_for_save", None)
                            live_slots = export_fn() if callable(export_fn) else []
                            saved_slots = getattr(wl_snap, "saved_slots", None) or []
                            own_slots = getattr(wl_snap, "own_slots", None) or []
                            tr = role_signup.plan_role_list_transition(
                                origin=getattr(wl_snap, "origin", "own"),
                                origin_room_id=getattr(wl_snap, "origin_room_id", ""),
                                saved_room_id=getattr(wl_snap, "room_id", ""),
                                fleet_room_id=getattr(wl_snap, "fleet_room_id", ""),
                                has_live_slots=bool(live_slots),
                                has_saved_slots=bool(saved_slots),
                                has_own_slots=bool(own_slots),
                                event="manage_room",
                                room_id=str(cur_room.get("room_id") or ""),
                                is_owner=bool(cur_room.get("is_owner", False)),
                                has_hub_state=True,
                            )
                            tr_adopt = bool(tr["adopt_hub"])
                            tr_publish = bool(tr["publish"])
                            if tr["stash"] == "live" and live_slots:
                                wl_snap.set_own_slots(live_slots)
                            elif tr["stash"] == "saved" and saved_slots:
                                wl_snap.set_own_slots(saved_slots)
                            if tr["clear_saved_slots"]:
                                wl_snap.set_saved_slots([])
                            if tr["clear_live"]:
                                clear_fn = getattr(self, "_clear_live_role_slots_widgets", None)
                                if callable(clear_fn):
                                    clear_fn()
                            if tr["restore_own"]:
                                own_now = wl_snap.own_slots
                                if own_now:
                                    restore_fn = getattr(self, "_restore_role_slots_from_save", None)
                                    if callable(restore_fn):
                                        try:
                                            restore_fn(own_now)
                                        except Exception:
                                            log.debug("[hub] failed to restore own role slots", exc_info=True)
                            if tr["clear_own_slots"]:
                                wl_snap.set_own_slots([])
                            if hasattr(wl_snap, "set_origin"):
                                wl_snap.set_origin(tr["new_origin"], tr["new_origin_room_id"])
                            if hasattr(wl_snap, "set_fleet_room_id"):
                                wl_snap.set_fleet_room_id(tr["new_fleet_room_id"])
                        self._hub_awaiting_role_adopt = False
                        self._hub_exit_cofc_role_view()
                        if tr_adopt:
                            adopt_fn = getattr(self, "_adopt_hub_role_state", None)
                            if callable(adopt_fn):
                                try:
                                    adopt_fn(rs_adopt, hub_signups, hub_leaves)
                                except TypeError:
                                    adopt_fn(rs_adopt, hub_signups)
                        self._hub_cofc_role_state = None
                        self._hub_save_role_waiting_state()
                        self._hub_push_doctrine_fits()
                        if tr_publish:
                            self._hub_schedule_role_state_publish(immediate=True)
                    elif prev_can and not snap["can_manage_roles"]:
                        if wl_snap is not None:
                            export_fn = getattr(self, "_export_role_slots_for_save", None)
                            live_slots = export_fn() if callable(export_fn) else []
                            saved_slots = getattr(wl_snap, "saved_slots", None) or []
                            own_slots = getattr(wl_snap, "own_slots", None) or []
                            tr = role_signup.plan_role_list_transition(
                                origin=getattr(wl_snap, "origin", "own"),
                                origin_room_id=getattr(wl_snap, "origin_room_id", ""),
                                saved_room_id=getattr(wl_snap, "room_id", ""),
                                fleet_room_id=getattr(wl_snap, "fleet_room_id", ""),
                                has_live_slots=bool(live_slots),
                                has_saved_slots=bool(saved_slots),
                                has_own_slots=bool(own_slots),
                                event="enter_unmanaged_room",
                                room_id=str(cur_room.get("room_id") or ""),
                                is_owner=False,
                                has_hub_state=isinstance(snap.get("role_state"), dict),
                            )
                            if tr["stash"] == "live" and live_slots:
                                wl_snap.set_own_slots(live_slots)
                            elif tr["stash"] == "saved" and saved_slots:
                                wl_snap.set_own_slots(saved_slots)
                            if hasattr(wl_snap, "set_origin"):
                                wl_snap.set_origin(tr["new_origin"], tr["new_origin_room_id"])
                            if hasattr(wl_snap, "set_fleet_room_id"):
                                wl_snap.set_fleet_room_id(tr["new_fleet_room_id"])
                            self._hub_save_role_waiting_state()
                        self._hub_awaiting_role_adopt = False
                        self._hub_cofc_role_state = (
                            dict(snap["role_state"]) if isinstance(snap.get("role_state"), dict) else None
                        )
                        self._hub_enter_cofc_role_view()
            if getattr(self, "_hub_cofc_role_view_active", False):
                self._hub_refresh_cofc_role_view()
        # SYS-13/AW4: reconcile active cynos from snapshot with lit_mono and generator.
        if isinstance(snap, dict) and isinstance(snap.get("active_cynos"), list):
            now_cy = time.monotonic()
            cynos: dict[str, Any] = {}
            for cy in snap["active_cynos"]:
                if isinstance(cy, dict) and cy.get("pilot"):
                    try:
                        age_val = max(0.0, float(cy.get("age_s") or 0.0))
                    except (TypeError, ValueError):
                        age_val = 0.0
                    cynos[str(cy["pilot"]).strip().casefold()] = {
                        "pilot": str(cy["pilot"]),
                        "system": str(cy.get("system") or ""),
                        "generator": str(cy.get("generator") or ""),
                        "kind": str(cy.get("kind") or "cyno_active"),
                        "age_s": age_val,
                        "lit_mono": now_cy - age_val,
                    }
            self._hub_active_cynos = cynos
        if (
            getattr(self, "_hub_roster_sync_pending_motd", False)
            and isinstance(snap, dict)
            and (snap.get("roster") or {}).get("synced") is True
        ):
            self._hub_roster_sync_pending_motd = False
            self._hub_roster_synced_once = True
            self._hub_roster_retry_after = 0.0
            self._hub_roster_forbidden_room_id = ""
            if self._hub_panel and self._hub_panel.exists():
                code = str((self._hub_room or {}).get("member_code") or "")
                self._hub_panel.set_message(f"Room ready ({code}).", FG_GREEN)
            self._hub_refresh_motd_preview()
            self._hub_maybe_embed_motd_async(
                (self._hub_room or {}).get("eve_fleet_id"), force=True
            )
            self._hub_push_doctrine_fits()
        conflict_count = _count_conflicts(
            snap.get("conflicts") if isinstance(snap, dict) else None
        )
        if conflict_count > 0:
            label = (
                "HUB: ! 1 conflict"
                if conflict_count == 1
                else f"HUB: ! {conflict_count} conflicts"
            )
            self._hub_set_badge(label, FG_ORANGE)
        else:
            self._hub_restore_normal_badge()
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_snapshot(snap)
        self._hub_sync_intel_share_ui()
        if isinstance(snap, dict):
            self._hub_ingest_snapshot_intel(snap)
            self._hub_update_fit_compliance(snap)
            cur_rid = expected_room_id or str((getattr(self, "_hub_room", None) or {}).get("room_id") or "")
            fleet_view_wiring.on_snapshot(self, snap, cur_rid)
            ls = self._hub_ensure_links_sync()
            if ls is not None:
                cur_room = getattr(self, "_hub_room", None) or {}
                cur_fid = snap.get("eve_fleet_id")
                if cur_fid is None:
                    cur_fid = cur_room.get("eve_fleet_id")
                ls.on_snapshot(
                    room_id=cur_rid,
                    fleet_id=cur_fid,
                    links_tag=snap.get("links_tag"),
                    is_writer=self._hub_is_role_owner(),
                    supports_links=self._hub_supports_links_ledger(),
                    token_override=str(getattr(self, "_hub_room_token_override", "") or ""),
                )
                fid_int = links_ledger.parse_fleet_channel_id(cur_fid)
                tracker = getattr(self, "charge_tracker", None)
                read_fn = getattr(self, "_links_read_session_for_channel", None)
                if (
                    fid_int is not None
                    and self._hub_supports_links_ledger()
                    and not ls.is_fleet_mismatched(fid_int)
                    and isinstance(tracker, links_ledger.LinksLedger)
                    and callable(read_fn)
                    and not getattr(self, "_hub_links_log_read_inflight", False)
                    and tracker.is_log_read_pending(fid_int)
                ):
                    self._hub_links_log_read_inflight = True

                    def _read_links_log(_fid: int = fid_int, _read_fn: Any = read_fn, _tracker: links_ledger.LinksLedger = tracker) -> None:
                        changed = False
                        try:
                            changed = bool(_read_fn(_fid))
                        except Exception:
                            log.debug("[LinksSync] hub room log read failed for %s", _fid, exc_info=True)
                        finally:
                            self._hub_links_log_read_inflight = False
                        if changed:
                            self._post_ui(self._schedule_booster_refresh)
                        if changed or not _tracker.is_log_read_pending(_fid):
                            ls_cur = getattr(self, "_links_sync", None)
                            if ls_cur is not None:
                                ls_cur.on_local_change()

                    threading.Thread(
                        target=_read_links_log,
                        daemon=True,
                        name="hub-links-log-read",
                    ).start()
            self._hub_sync_links_tooltip()
            ml_cur = getattr(self, "_member_link", None)
            sync_ml = getattr(ml_cur, "sync_links_requester", None)
            if callable(sync_ml):
                sync_ml()
        # AF5: If we already have a pending own fleet (co-FC in ended room) and
        # the snapshot now reports fleet_ended=True, open our own room automatically.
        pending = getattr(self, "_hub_pending_own_fleet", None)
        room = getattr(self, "_hub_room", None)
        is_other_room = room is not None and bool(
            _hub_is_cofc_token_room(room)
            or (room.get("_joined_by_room_id", False) and not room.get("is_owner", False))
        )
        if (
            pending is not None
            and is_other_room
            and isinstance(snap, dict)
            and snap.get("fleet_ended") is True
            and self._hub_start_own_fleet_room(_auto_created=True)
        ):
            return
        self._hub_sync_roles_from_snapshot(snap)
        # Toast plumbing ONLY (empty rule registry by default).
        self._hub_toasts.evaluate(snap)

    def _hub_schedule_doctrine_fits_push(self, delay_ms: int = 2000, *, rev_key: tuple[int, str] | None = None) -> None:
        """AP6/AQ4/AR4: Debounce doctrine/refit/library edits into one upload per 2 s.

        No-ops immediately when no hub room is active. Never cancels an
        already-pending timer for the SAME ``(revision, doc_id)`` so 1 Hz
        snapshots do not starve the upload indefinitely.
        """
        if not getattr(self, "_hub_room", None):
            return
        root = getattr(self, "root", None)
        if root is None:
            self._hub_push_doctrine_fits()
            return
        if rev_key is None:
            doc_fn = getattr(self, "_active_fleet_doctrine", None)
            fittings = getattr(self, "fittings", None)
            doc = doc_fn() if callable(doc_fn) else None
            cur_rev = fittings.revision() if (fittings is not None and callable(getattr(fittings, "revision", None))) else 0
            cur_doc_id = str(getattr(doc, "id", "") or "") if doc is not None else ""
            rev_key = (cur_rev, cur_doc_id)
        prev = getattr(self, "_hub_doc_fits_debounce_after", None)
        if prev is not None and getattr(self, "_hub_doc_fits_debounce_key", None) == rev_key:
            return
        if prev is not None:
            try:
                root.after_cancel(prev)
            except Exception:
                pass
            self._hub_doc_fits_debounce_after = None

        def _fire() -> None:
            self._hub_doc_fits_debounce_after = None
            self._hub_doc_fits_debounce_key = None
            self._hub_push_doctrine_fits()

        try:
            self._hub_doc_fits_debounce_key = rev_key
            self._hub_doc_fits_debounce_after = root.after(int(delay_ms), _fire)
        except Exception:
            self._hub_doc_fits_debounce_after = None
            self._hub_doc_fits_debounce_key = None

    def _hub_push_doctrine_fits(self, *, force: bool = False) -> None:
        """Step 5 / AP5 / AP6 / AQ1 / AQ6: Upload sanitized active doctrine fits when fit_check is advertised.

        - Clears hub fits (uploads ``hulls: {}``) when "No doctrine" is selected.
        - Stores last-synced hash/rev/doc_id ONLY after upload succeeds so failures retry (AQ6).
        """
        room = getattr(self, "_hub_room", None)
        client = getattr(self, "_hub_client", None)
        if not room or client is None:
            return
        if not self._hub_is_role_owner():
            return
        # Never POST doctrine fits to an old hub lacking fit_check.
        snap = getattr(self, "_hub_latest_snapshot", None)
        if isinstance(snap, dict) and "fit_check" not in (snap.get("features") or ()):
            return
        doc_fn = getattr(self, "_active_fleet_doctrine", None)
        fittings = getattr(self, "fittings", None)
        if not callable(doc_fn) or fittings is None:
            return
        doc = doc_fn()
        cur_rev = fittings.revision() if callable(getattr(fittings, "revision", None)) else 0
        cur_doc_id = str(getattr(doc, "id", "") or "") if doc is not None else ""
        if doc is None:
            payload: dict[str, Any] = {"doctrine_name": "", "hulls": {}, "exemptions": []}
        else:
            try:
                import fit_compliance
                import fleet_guidance
                from types import SimpleNamespace

                fits_by_id = {}
                extra_members = []
                for member in getattr(doc, "members", ()) or ():
                    for fid in [getattr(member, "fit_id", "")] + list(getattr(member, "refits", ()) or ()):
                        if fid and fid not in fits_by_id:
                            f = fittings.get_fit(fid)
                            if f is not None:
                                fits_by_id[fid] = f
                # FIT-5: include active temporary fits of this doctrine.
                tf_session = getattr(self, "_temp_fits", None)
                if tf_session is not None and callable(getattr(tf_session, "live", None)):
                    for tf in tf_session.live():
                        if getattr(getattr(tf, "key", None), "doctrine_id", None) != doc.id:
                            continue
                        tf_parsed = getattr(tf, "parsed", None)
                        if tf_parsed is None:
                            continue
                        tf_id = f"temp:{tf.key.slot_fit_id}:{tf.revision}"
                        tf_hull_tid = int(getattr(tf_parsed, "ship_type_id", 0) or 0)
                        tf_hull_name = str(getattr(tf_parsed, "ship_name", "") or "")
                        tf_fit = SimpleNamespace(
                            id=tf_id,
                            name=str(getattr(tf, "name", "") or tf_hull_name),
                            hull_type_id=tf_hull_tid,
                            hull_name=tf_hull_name,
                            parsed=tf_parsed,
                        )
                        fits_by_id[tf_id] = tf_fit
                        extra_members.append(SimpleNamespace(fit_id=tf_id, refits=()))
                doc_for_payload = (
                    SimpleNamespace(
                        id=doc.id,
                        name=getattr(doc, "name", ""),
                        members=list(getattr(doc, "members", ()) or ()) + extra_members,
                    )
                    if extra_members
                    else doc
                )
                payload = fit_compliance.build_doctrine_payload(
                    doc_for_payload,
                    fits_by_id,
                    catalog=getattr(self, "type_catalog", None),
                    exemptions=fleet_guidance.effective_exemptions(doc),
                )
            except Exception as exc:
                log.debug("[hub] build_doctrine_payload failed: %s", exc)
                return

        canon = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(canon).hexdigest()
        now_m = time.monotonic()
        rid = str(room.get("room_id") or "")
        if not rid:
            return
        last_try = float(getattr(self, "_hub_doc_fits_last_try_mono", 0.0) or 0.0)
        if not force and digest == getattr(self, "_hub_doc_fits_last_hash", "") and rid == getattr(self, "_hub_doc_fits_last_room", ""):
            self._hub_doc_fits_last_rev = cur_rev
            self._hub_doc_fits_last_doc_id = cur_doc_id
            return
        if (
            not force
            and digest == getattr(self, "_hub_doc_fits_pending_hash", "")
            and digest != getattr(self, "_hub_doc_fits_last_hash", "")
            and rid == getattr(self, "_hub_doc_fits_pending_room", "")
            and last_try > 0.0
            and (now_m - last_try) < 30.0
        ):
            return
        if force and last_try > 0.0 and (now_m - last_try) < 30.0:
            return
        self._hub_doc_fits_last_try_mono = now_m
        self._hub_doc_fits_pending_hash = digest
        self._hub_doc_fits_pending_rev = cur_rev
        self._hub_doc_fits_pending_doc_id = cur_doc_id
        self._hub_doc_fits_pending_room = rid
        self._hub_doctrine_fits_payload = payload if doc is not None else None

        def _upload() -> None:
            try:
                res = client.push_doctrine_fits(rid, payload)
                ver = int((res or {}).get("version", 0) or 0)
                # AQ6: Mark synced ONLY after successful upload.
                self._hub_doc_fits_last_hash = digest
                self._hub_doc_fits_last_room = rid
                self._hub_doc_fits_last_rev = cur_rev
                self._hub_doc_fits_last_doc_id = cur_doc_id
                if ver > 0 and isinstance(getattr(self, "_hub_doctrine_fits_payload", None), dict):
                    self._hub_doctrine_fits_payload["version"] = ver
            except Exception as exc:
                log.debug("[hub] push_doctrine_fits skipped: %s", exc)

        threading.Thread(target=_upload, daemon=True, name="hub-doc-fits").start()

    def _hub_update_fit_compliance(self, snap: dict[str, Any]) -> None:
        """Step 5 / AP5 / AP6 / AP11 / AQ4 / AQ6: Aggregate pilot fit_checks and update displays."""
        import fit_compliance
        import fleet_guidance

        def _hide_fits() -> None:
            self._hub_last_fit_compliance = None
            panel = getattr(self, "_hub_panel", None)
            if panel is not None:
                panel.set_fit_compliance(None)
            flbl = getattr(self, "_lbl_fleet_fits", None)
            if flbl is not None:
                try:
                    flbl.configure(text="")
                    ui_helpers.update_tooltip(flbl, "")
                    if callable(getattr(flbl, "winfo_manager", None)) and flbl.winfo_manager():
                        flbl.pack_forget()
                except Exception:
                    pass

        fit_checks = snap.get("fit_checks")
        d_ver = int(snap.get("doctrine_fits_version", 0) or 0)
        if "fit_check" not in (snap.get("features") or ()):
            _hide_fits()
            return
        room = getattr(self, "_hub_room", None)
        is_owner = self._hub_is_role_owner()
        if is_owner:
            doc_fn = getattr(self, "_active_fleet_doctrine", None)
            fittings = getattr(self, "fittings", None)
            doc = doc_fn() if callable(doc_fn) else None
            cur_rev = fittings.revision() if (fittings is not None and callable(getattr(fittings, "revision", None))) else 0
            cur_doc_id = str(getattr(doc, "id", "") or "") if doc is not None else ""
            now_m = time.monotonic()
            last_try = float(getattr(self, "_hub_doc_fits_last_try_mono", 0.0) or 0.0)
            pending_hash = getattr(self, "_hub_doc_fits_pending_hash", "")
            last_hash = getattr(self, "_hub_doc_fits_last_hash", "")
            rid = str((room or {}).get("room_id") or "")
            same_pending = (
                bool(pending_hash)
                and pending_hash != last_hash
                and rid == getattr(self, "_hub_doc_fits_pending_room", "")
                and (cur_rev, cur_doc_id) == (
                    getattr(self, "_hub_doc_fits_pending_rev", None),
                    getattr(self, "_hub_doc_fits_pending_doc_id", None),
                )
            )
            # AP5: Hub restarted (d_ver == 0) -> re-upload after 30 s cooldown.
            if d_ver == 0 and doc is not None:
                if last_try == 0.0 or (now_m - last_try) >= 30.0:
                    self._hub_push_doctrine_fits(force=True)
            # AQ6/AR4: Previous upload failed -> retry strictly after 30 s, never every 2-3 s.
            elif same_pending:
                if (now_m - last_try) >= 30.0:
                    self._hub_push_doctrine_fits(force=True)
            # AP6/AQ4: Doctrine/refit/library changed -> debounced upload (keeps existing timer!).
            elif (cur_rev, cur_doc_id) != (
                getattr(self, "_hub_doc_fits_last_rev", None),
                getattr(self, "_hub_doc_fits_last_doc_id", None),
            ):
                self._hub_schedule_doctrine_fits_push(2000, rev_key=(cur_rev, cur_doc_id))

        doc_payload = getattr(self, "_hub_doctrine_fits_payload", None)
        # AP11: Co-FC without the active doctrine payload must hide the readout
        # instead of showing every ship as "not in doctrine".
        if not isinstance(fit_checks, dict) or doc_payload is None:
            _hide_fits()
            return
        if isinstance(doc_payload, dict) and d_ver > 0 and int(doc_payload.get("version", 0) or 0) == 0:
            doc_payload = {**doc_payload, "version": d_ver}
            self._hub_doctrine_fits_payload = doc_payload
        cat = getattr(self, "type_catalog", None)
        exempt_list = (doc_payload or {}).get("exemptions") or []
        is_exempt_fn = None
        if exempt_list and cat is not None:
            def _is_ex(tid: int) -> bool:
                return fleet_guidance.is_exempt_type(
                    tid,
                    exempt_list,
                    lambda t: cat.group_of(t, offline=True),
                    lambda _t: False,
                )
            is_exempt_fn = _is_ex
        roster = getattr(self, "_booster_roster", None)
        # FCHUB-7/AW7: fall back to last enriched fleet list (real key: character_name).
        if not isinstance(roster, dict) or not roster:
            if getattr(self, "_fleet_view_source", "") == "mirror":
                mv = getattr(self, "_fleet_view_mirrored", None)
                src_members = getattr(mv, "enriched", None) if mv is not None else None
            else:
                src_members = getattr(self, "_hub_last_enriched_members", None)
            if isinstance(src_members, list) and src_members:
                roster = {}
                for m in src_members:
                    if not isinstance(m, dict):
                        continue
                    nm = str(m.get("character_name") or m.get("name") or "").strip().casefold()
                    if nm:
                        roster[nm] = int(m.get("ship_type_id") or 0)
        agg = fit_compliance.aggregate_fleet_compliance(
            fit_checks,
            roster if isinstance(roster, dict) else None,
            doc_payload,
            is_exempt_fn=is_exempt_fn,
        )
        self._hub_last_fit_compliance = agg
        panel = getattr(self, "_hub_panel", None)
        if panel is not None:
            panel.set_fit_compliance(agg, on_click=self._hub_show_fit_mismatches)
        flbl = getattr(self, "_lbl_fleet_fits", None)
        if flbl is not None:
            try:
                col = {
                    "green": FG_GREEN,
                    "yellow": FG_YELLOW,
                    "red": FG_RED,
                }.get(agg["light"], FG_DIM)
                flbl.configure(text=agg["short_summary"], fg=col)
                ui_helpers.update_tooltip(flbl, f"{agg['summary']}\nClick for details")
                if callable(getattr(flbl, "winfo_manager", None)) and not flbl.winfo_manager():
                    flbl.pack(side="right", padx=(8, 0))
            except Exception:
                pass

    def _hub_show_fit_mismatches(self) -> None:
        """Step 5 / AQ3: Non-grab popup listing mismatched ships, missing doctrine modules, and age."""
        import tkinter as tk
        from tkinter import ttk

        agg = getattr(self, "_hub_last_fit_compliance", None)
        if not isinstance(agg, dict):
            return
        root = getattr(self, "root", None)
        if root is None:
            return
        prev = getattr(self, "_hub_fit_mismatch_win", None)
        if prev is not None:
            try:
                if prev.winfo_exists():
                    prev.lift()
                    return
            except Exception:
                pass
        win = tk.Toplevel(root)
        win.title("Fit Compliance — Mismatches")
        win.configure(bg=BG_DARK)
        win.geometry("620x380")
        self._hub_fit_mismatch_win = win
        hdr_lbl = tk.Label(
            win, text=str(agg.get("summary") or "Fit Compliance"),
            font=("Consolas", 9, "bold"), fg=FG_ACCENT, bg=BG_DARK,
            anchor="w", justify=tk.LEFT, wraplength=590,
        )
        hdr_lbl.pack(fill=tk.X, padx=10, pady=(8, 4))
        win.bind(
            "<Configure>",
            lambda e, _w=win, _lbl=hdr_lbl: (
                _lbl.configure(wraplength=max(200, e.width - 24))
                if e.widget is _w else None
            ),
        )
        body = tk.Frame(win, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        body.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 8))
        txt = tk.Text(
            body, bg=BG_ENTRY, fg=FG_TEXT, font=("Consolas", 9),
            wrap=tk.WORD, relief=tk.FLAT,
        )
        sb = ttk.Scrollbar(body, orient=tk.VERTICAL, command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        txt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        txt.tag_configure("amber", foreground=FG_ORANGE)
        mismatches = agg.get("mismatches") or []
        if not mismatches:
            txt.insert(tk.END, "No mismatched ships reported.\n")
        else:
            for row in mismatches:
                n = int(row["missing_count"])
                word = "module off" if n == 1 else "modules off"
                age_m = int(round(float(row["data_age_s"]) / 60.0))
                missing_str = ", ".join(row["missing_modules"][:8])
                txt.insert(tk.END, f"{row['pilot']} — {row['hull_name']} ({n} {word}): ")
                if missing_str:
                    txt.insert(tk.END, f"{missing_str} ")
                age_tag = "amber" if row.get("stale_amber") else None
                if age_tag:
                    txt.insert(tk.END, f"[{age_m} min ago]\n", age_tag)
                else:
                    txt.insert(tk.END, f"[{age_m} min ago]\n")
        txt.configure(state=tk.DISABLED)
        ui_helpers.center_over(win, root)

    def _hub_on_discrete_event(self, ev: dict[str, Any], expected_room_id: str | None = None) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        pilot = str(ev.get("pilot") or "?")
        kind = str(ev.get("kind") or "event")
        detail = str(ev.get("generator") or ev.get("cause") or ev.get("detail") or "")
        sys_name = str(ev.get("system") or "")
        cynos = getattr(self, "_hub_active_cynos", None)
        if not isinstance(cynos, dict):
            cynos = {}
            self._hub_active_cynos = cynos
        pkey = pilot.strip().casefold()
        if kind == "cyno_active" and pkey and pkey != "?":
            try:
                ev_age = max(0.0, float(ev.get("age_s") or 0.0))
            except (TypeError, ValueError):
                ev_age = 0.0
            lit_mono = time.monotonic() - ev_age
            cynos[pkey] = {
                "pilot": pilot,
                "system": sys_name,
                "generator": str(ev.get("generator") or ""),
                "lit_mono": lit_mono,
            }
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_cyno_active(
                    pilot,
                    system=sys_name,
                    generator=str(ev.get("generator") or ""),
                    lit_mono=lit_mono,
                )
        elif kind == "cyno_down" and pkey:
            cynos.pop(pkey, None)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.clear_cyno(pilot)
        line = f"[{kind}] {pilot}"
        if sys_name:
            line += f" ({sys_name})"
        if detail:
            line += f" - {detail}"
        rec = getattr(self, "_hub_record_event_line", None)
        if callable(rec):
            rec(line)
        elif self._hub_panel and self._hub_panel.exists():
            self._hub_panel.append_event_line(line)
        self._hub_toasts.evaluate(self._hub_latest_snapshot, ev)

    def _hub_on_room_closed(self, payload: dict[str, Any], expected_room_id: str | None = None) -> None:
        closed_rid = payload.get("room_id") if isinstance(payload, dict) else None
        target_rid = expected_room_id or (str(closed_rid) if closed_rid else None)
        if not self._hub_matches_room(target_rid):
            return
        reason = str((payload or {}).get("reason") or "").strip() if isinstance(payload, dict) else ""
        pending = getattr(self, "_hub_pending_own_fleet", None)
        show_closed_notice = False
        if reason in ("owner_closed", "admin_closed"):
            room = self._hub_room or {}
            fid = room.get("eve_fleet_id")
            fid_int: int | None = None
            if fid is not None:
                try:
                    fid_int = int(fid)
                except (TypeError, ValueError):
                    fid_int = None
            if room.get("is_owner") is True:
                if fid_int is not None:
                    closed, disbanded, suppressed = self._hub_fleet_id_sets()
                    closed.add(fid_int)
                    if fid_int not in disbanded:
                        suppressed.add(fid_int)
            else:
                self._hub_auto_retry_after = time.monotonic() + 60.0
                self._hub_auto_retry_fleet_id = fid_int
                self._hub_closed_notice = _CLOSED_BY_HAND_MSG
                self._hub_closed_notice_fleet_id = fid_int
                show_closed_notice = True
        elif reason == "disbanded":
            room = self._hub_room or {}
            fid = room.get("eve_fleet_id")
            if fid is not None:
                try:
                    fid_int = int(fid)
                    closed, disbanded, _suppressed = self._hub_fleet_id_sets()
                    closed.add(fid_int)
                    disbanded.add(fid_int)
                    self._hub_disband_grace()[fid_int] = time.monotonic() + 30.0
                except (TypeError, ValueError):
                    pass
        aar = (payload.get("aar") or {}) if isinstance(payload, dict) else {}
        log.info("[hub] room closed (reason=%s packets=%s peak=%s)",
                 reason or "unknown", aar.get("total_packets", 0), aar.get("peak_beacons", 0))
        self._hub_auto_fleet_id = None
        self._hub_boss_auth = None
        self._hub_clear_room_state(target_rid)
        if pending is not None and self._hub_maybe_open_pending_own_fleet(pending):
            return
        if show_closed_notice and self._hub_panel and self._hub_panel.exists():
            self._hub_panel.set_message(self._hub_closed_notice, FG_ORANGE)

    # -- fleet lifecycle hooks ----------------------------------------------

    def _hub_mark_roster_forbidden(self, expected_room_id: str) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        self._hub_roster_retry_after = time.monotonic() + 60.0
        self._hub_roster_forbidden_room_id = str(expected_room_id)
        if getattr(self, "_hub_roster_sync_pending_motd", False):
            panel = getattr(self, "_hub_panel", None)
            if panel is not None and panel.exists():
                panel.set_message(self._hub_pending_roster_message(forbidden=True), FG_ORANGE)

    def _hub_push_roster_async(
        self,
        rid: str,
        enriched_members: list[dict[str, Any]],
        *,
        is_initial_motd_gate: bool = False,
        eve_fleet_id: int | None = None,
    ) -> None:
        if time.monotonic() < float(getattr(self, "_hub_roster_retry_after", 0.0) or 0.0):
            return
        if eve_fleet_id is None:
            cur_room = getattr(self, "_hub_room", None)
            if isinstance(cur_room, dict) and cur_room.get("eve_fleet_id") is not None:
                eve_fleet_id = cur_room.get("eve_fleet_id")
            else:
                eve_fleet_id = getattr(self, "_hub_last_roster_fleet_id", None)
        try:
            fid_param: int | None = int(eve_fleet_id) if eve_fleet_id is not None else None
        except (TypeError, ValueError):
            fid_param = None
        members_payload = [
            {
                "character_id": int(m.get("character_id") or 0),
                "name": str(m.get("character_name") or m.get("name") or ""),
                "ship_type_id": int(m.get("ship_type_id") or 0),
                "ship_name": str(m.get("ship_name") or ""),
                "role": str(m.get("role") or "squad_member"),
                "solar_system_id": m.get("solar_system_id"),
                "station_id": m.get("station_id"),
                "structure_id": m.get("structure_id"),
                "wing_id": m.get("wing_id"),
                "squad_id": m.get("squad_id"),
                "join_time": str(m.get("join_time") or "")[:40],
            }
            for m in (enriched_members or ())
            if (m.get("character_name") or m.get("name"))
        ]
        doctrine_name = ""
        doc_getter = getattr(self, "_active_fleet_doctrine", None)
        if callable(doc_getter):
            try:
                doc_obj = doc_getter()
                doctrine_name = str(getattr(doc_obj, "name", doc_obj) or "")[:80]
            except Exception:
                doctrine_name = ""
        fv_extras = fleet_view_wiring.collect_fc_sync_extras_ui(self, fid_param)
        boss_auth = self._hub_active_boss_auth()
        self._hub_roster_inflight = True

        def _clear_roster_backoff(_rid: str = rid) -> None:
            if self._hub_matches_room(_rid):
                self._hub_roster_retry_after = 0.0
                self._hub_roster_forbidden_room_id = ""

        def _sync() -> None:
            ok = False
            got_403 = False
            try:
                wings_out, settings_out = fleet_view_wiring.fetch_fc_esi_extras_worker(
                    self, boss_auth, fid_param, bool(fv_extras["has_cofc"])
                )
                self._hub_client.sync_roster(
                    rid,
                    members_payload,
                    doctrine_name=doctrine_name,
                    eve_fleet_id=fid_param,
                    client_id=fv_extras["client_id"],
                    wings=wings_out,
                    settings=settings_out,
                    losses=fv_extras["losses"],
                    guidance=fv_extras["guidance"],
                    doctrines=fv_extras["doctrines"],
                    active_doctrine=fv_extras["active_doctrine"],
                    controls=fv_extras["controls"],
                )
                ok = True
                self._post_ui(_clear_roster_backoff)
            except Exception as exc:
                status = int(getattr(exc, "status", 0) or 0)
                if status == 403:
                    got_403 = True
                    log.warning(
                        "[hub] roster sync forbidden (403) for room %s; retrying in 60s", rid
                    )
                    self._post_ui(self._hub_mark_roster_forbidden, rid)
                else:
                    log.warning("[hub] roster sync failed: %s", exc)
            finally:
                self._post_ui(lambda: setattr(self, "_hub_roster_inflight", False))
                if is_initial_motd_gate or (
                    not getattr(self, "_hub_roster_synced_once", False)
                    and getattr(self, "_hub_roster_sync_pending_motd", False)
                ):
                    self._post_ui(self._hub_finish_initial_roster_sync, rid, ok, got_403)

        threading.Thread(target=_sync, daemon=True, name="hub-roster-sync").start()

    def _hub_finish_initial_roster_sync(
        self, expected_room_id: str, ok: bool = True, forbidden: bool = False
    ) -> None:
        if not self._hub_matches_room(expected_room_id):
            # S25: Stale sync result from an old room must not release new room's code.
            return
        if ok:
            was_pending = bool(getattr(self, "_hub_roster_sync_pending_motd", False))
            self._hub_roster_synced_once = True
            self._hub_roster_sync_pending_motd = False
            self._hub_roster_retry_after = 0.0
            self._hub_roster_forbidden_room_id = ""
            self._hub_restore_normal_badge()
            if was_pending and self._hub_panel and self._hub_panel.exists():
                code = str((self._hub_room or {}).get("member_code") or "")
                self._hub_panel.set_message(f"Room ready ({code}).", FG_GREEN)
            self._hub_refresh_motd_preview()
            self._hub_maybe_embed_motd_async(
                (self._hub_room or {}).get("eve_fleet_id"), force=True
            )
            self._hub_push_doctrine_fits()
        else:
            self._hub_set_badge("HUB: waiting for fleet list", FG_ORANGE)
            if self._hub_panel and self._hub_panel.exists():
                msg = self._hub_pending_roster_message(forbidden=forbidden)
                self._hub_panel.set_message(msg, FG_ORANGE)
            log.warning("[hub] initial roster sync failed; keeping MOTD code withheld until retry succeeds")

    def _hub_on_fleet_roster(
        self,
        fleet_id: int | None,
        enriched_members: list[dict[str, Any]],
        boss_auth: Any = None,
    ) -> None:
        if not self._hub_is_enabled():
            return
        if fleet_id is not None:
            with self._hub_get_fleet_log_lock():
                self._fleet_nudge_until = 0.0
        # Part 10a: Co-FC in someone else's room while boss of own fleet -> keep
        # the co-FC room attached and show a one-line banner with "Start room".
        room = self._hub_room
        if room is not None and fleet_id is not None:
            is_other_room = bool(
                _hub_is_cofc_token_room(room)
                or (room.get("_joined_by_room_id", False) and not room.get("is_owner", False))
            )
            if is_other_room:
                room_fid = room.get("eve_fleet_id")
                diff_fleet = room_fid is None
                if not diff_fleet:
                    try:
                        diff_fleet = int(room_fid) != int(fleet_id)
                    except (TypeError, ValueError):
                        diff_fleet = True
                if diff_fleet:
                    snap = getattr(self, "_hub_latest_snapshot", None)
                    self._hub_set_pending_own_fleet(fleet_id, enriched_members, boss_auth)
                    if isinstance(snap, dict) and snap.get("fleet_ended") is True:
                        if self._hub_start_own_fleet_room(_auto_created=True):
                            log.info(
                                "[hub] co-FC room fleet ended; opened own room for fleet %s",
                                fleet_id,
                            )
                            return
                    self._hub_refresh_motd_preview()
                    return
                if getattr(self, "_hub_pending_own_fleet", None) is not None:
                    self._hub_clear_pending_own_fleet()
        elif getattr(self, "_hub_pending_own_fleet", None) is not None:
            self._hub_clear_pending_own_fleet()

        self._hub_boss_auth = boss_auth
        # S5: if this open room belongs to the user's own boss fleet, drop any
        # auto-link key watch so an alt leaving fleet never throws the boss out.
        if room is not None and fleet_id is not None and room.get("_auto_linked_with_key"):
            r_fid = room.get("eve_fleet_id")
            try:
                same_fid = r_fid is not None and int(r_fid) == int(fleet_id)
            except (TypeError, ValueError):
                same_fid = False
            if same_fid:
                room.pop("_auto_linked_with_key", None)
                room.pop("_auto_linked", None)
                room.pop("_auto_linked_char_id", None)
                self._cofc_get_linker().reset_room_tracking()
        # FCHUB-4/FCHUB-8: remember last valid fleet/boss and mark roster fresh.
        self._hub_roster_stale_non_boss = False
        self._hub_non_boss_nudged_fleet_id = None
        if fleet_id is not None:
            self._hub_last_fleet_id = fleet_id
            self._hub_last_boss_auth = boss_auth

        prev_fid = getattr(self, "_hub_last_roster_fleet_id", None)
        try:
            fleet_changed = (
                fleet_id is not None
                and (prev_fid is None or int(prev_fid) != int(fleet_id))
            )
        except (TypeError, ValueError):
            fleet_changed = False
        left_ids = self._hub_left_fleet_id_set()
        if fleet_id is not None:
            try:
                cur_fid_int = int(fleet_id)
            except (TypeError, ValueError):
                cur_fid_int = None
            if cur_fid_int is not None:
                notice_fid = getattr(self, "_hub_closed_notice_fleet_id", None)
                if notice_fid is not None and notice_fid != cur_fid_int:
                    self._hub_closed_notice = ""
                    self._hub_closed_notice_fleet_id = None
                    if self._hub_panel and self._hub_panel.exists():
                        self._hub_panel.set_message("", FG_DIM)
                retry_fid = getattr(self, "_hub_auto_retry_fleet_id", None)
                if retry_fid is not None and retry_fid != cur_fid_int:
                    self._hub_auto_retry_after = 0.0
                    self._hub_auto_retry_fleet_id = None
                if fleet_changed:
                    left_ids.intersection_update({cur_fid_int})
        self._hub_last_roster_fleet_id = fleet_id
        self._hub_last_enriched_members = list(enriched_members or ())

        # S11: After disband, the FC stays in the same fleet ID. Once other pilots
        # join again (>= 2 members), forget the disbanded ID so auto-create resumes.
        # S10: Suppressed IDs (owner_closed, timeout, admin_closed, owner manual close)
        # are NEVER cleared here; only an explicit manual Start/Join clears them.
        closed, disbanded, suppressed = self._hub_fleet_id_sets()
        if fleet_id is not None and len(enriched_members or ()) >= 2:
            try:
                fid_int = int(fleet_id)
                if time.monotonic() >= self._hub_disband_grace().get(fid_int, 0.0):
                    disbanded.discard(fid_int)
                    if fid_int not in suppressed:
                        closed.discard(fid_int)
            except (TypeError, ValueError):
                pass

        # R6: If the polled fleet ID differs from the attached room's fleet ID,
        # detach immediately and auto-create/join a room for the new fleet.
        # T20 / U17 / V1: Keep co-FC secret rooms and non-owner room-ID joins attached;
        # detach non-owners who took boss or owners who joined their own room by ID.
        room = self._hub_room
        if (
            room is not None
            and not _hub_is_cofc_token_room(room)
            and not (room.get("_joined_by_room_id", False) and not room.get("is_owner", False))
            and room.get("eve_fleet_id") is not None
            and fleet_id is not None
        ):
            try:
                if int(room["eve_fleet_id"]) != int(fleet_id):
                    log.info(
                        "[hub] fleet changed %s -> %s; switching room immediately",
                        room["eve_fleet_id"], fleet_id,
                    )
                    self._hub_on_fleet_ended_controls()
                    self._hub_detach_room(mark_ended=False)
                    self._hub_boss_auth = boss_auth
                    room = None
            except (TypeError, ValueError):
                pass

        if room is not None and room.get("eve_fleet_id") is not None and fleet_id is not None:
            try:
                if int(room["eve_fleet_id"]) != int(fleet_id):
                    self._hub_refresh_motd_preview()
            except (TypeError, ValueError):
                pass

        cfg = self._hub_cfg()
        try:
            fid_check = int(fleet_id) if fleet_id is not None else None
            fleet_closed = fid_check is not None and (
                fid_check in closed
                or fid_check in disbanded
                or fid_check in suppressed
                or fid_check in left_ids
            )
        except (TypeError, ValueError):
            fleet_closed = False

        now = time.monotonic()
        if (
            not self._hub_room
            and not self._hub_auto_inflight
            and now >= self._hub_auto_retry_after
            and now >= self._hub_recreate_after
            and cfg.get("auto_create_room", True)
            and str(cfg.get("url") or "").strip()
            and str(cfg.get("fc_api_key") or "").strip()
            and fleet_id
            and fleet_id != self._hub_auto_fleet_id
            and not fleet_closed
        ):
            self._hub_auto_inflight = True
            self._hub_start_or_join_room(
                eve_fleet_id=fleet_id,
                _auto_created=True,
                boss_auth=boss_auth,
            )
            return

        room = self._hub_room
        if not room:
            return
        if _hub_is_cofc_token_room(room):
            return
        room_fleet_id = room.get("eve_fleet_id")

        # R10: Room started before first fleet poll -> bind fleet ID on arrival.
        if room_fleet_id is None and fleet_id is not None:
            rid = str(room["room_id"])
            if (
                room.get("is_owner") is not True
                or getattr(self, "_hub_bind_forbidden_room_id", "") == rid
            ):
                return
            fid_int = int(fleet_id)
            if self._hub_pending_bind_fleet_id != fid_int:
                self._hub_pending_bind_fleet_id = fid_int

                def _bind() -> None:
                    try:
                        self._hub_client.bind_fleet(rid, fid_int)
                    except Exception as exc:
                        status = int(getattr(exc, "status", 0) or 0)
                        log.warning("[hub] bind_fleet failed (%s): %s", status, exc)
                        self._post_ui(self._hub_bind_failed, rid, fid_int, status)
                        return
                    self._post_ui(self._hub_bind_succeeded, rid, fid_int)

                threading.Thread(target=_bind, daemon=True, name="hub-bind-fleet").start()
            return

        if self._hub_roster_inflight:
            return
        if room_fleet_id is None or fleet_id is None:
            return
        try:
            if int(room_fleet_id) != int(fleet_id):
                return
        except (TypeError, ValueError):
            return
        rid = str(room["room_id"])
        self._hub_push_roster_async(rid, list(enriched_members or ()), eve_fleet_id=fleet_id)
        self._hub_maybe_embed_motd_async(fleet_id, force=False)

    def _hub_bind_succeeded(self, rid: str, fleet_id: int) -> None:
        self._hub_pending_bind_fleet_id = None
        if not self._hub_matches_room(rid) or not self._hub_room:
            return
        self._hub_room["eve_fleet_id"] = int(fleet_id)
        self._hub_auto_fleet_id = int(fleet_id)
        if self._hub_last_enriched_members and not self._hub_roster_inflight:
            self._hub_push_roster_async(
                rid, list(self._hub_last_enriched_members), eve_fleet_id=fleet_id
            )

    def _hub_bind_failed(self, rid: str, fleet_id: int, status: int = 0) -> None:
        if self._hub_pending_bind_fleet_id == fleet_id:
            self._hub_pending_bind_fleet_id = None
        if int(status or 0) == 403:
            self._hub_bind_forbidden_room_id = str(rid)
            return
        if int(status or 0) == 409 and self._hub_matches_room(rid):
            room = self._hub_room or {}
            was_auto = bool(room.get("_auto_created", True))
            was_owner = bool(room.get("is_owner", False))
            log.info(
                "[hub] bind_fleet conflict (409) for room %s fleet %s; switching to existing room",
                rid, fleet_id,
            )
            if was_owner:
                def _maybe_close_orphan(_rid: str = rid) -> None:
                    try:
                        snap = self._hub_client.get_snapshot(_rid)
                    except Exception as exc:
                        log.warning(
                            "[hub] bind_fleet 409 snapshot check failed for %s: %s",
                            _rid, exc,
                        )
                        return
                    if not isinstance(snap, dict) or snap.get("eve_fleet_id") is not None:
                        log.info(
                            "[hub] skipping orphan close for %s (already bound or invalid snapshot)",
                            _rid,
                        )
                        return
                    beacons = snap.get("beacons")
                    if beacons is not None and (
                        not isinstance(beacons, (list, tuple)) or len(beacons) > 0
                    ):
                        log.info("[hub] skipping orphan close for %s (has beacons)", _rid)
                        return
                    fleet_obj = snap.get("fleet") if isinstance(snap.get("fleet"), dict) else {}
                    for val in (
                        snap.get("total_beacons"),
                        snap.get("active_beacons"),
                        fleet_obj.get("total_beacons"),
                        fleet_obj.get("active_beacons"),
                    ):
                        if val is None:
                            continue
                        try:
                            if int(val) != 0:
                                log.info(
                                    "[hub] skipping orphan close for %s (non-zero beacon count)",
                                    _rid,
                                )
                                return
                        except (TypeError, ValueError, OverflowError):
                            return
                    self._safe_rest(self._hub_client.close_room, _rid, disband=False)

                threading.Thread(
                    target=_maybe_close_orphan,
                    daemon=True,
                    name="hub-orphan-close",
                ).start()
            self._hub_detach_room(mark_ended=False)
            if was_auto and not self._hub_is_enabled():
                return
            self._hub_start_or_join_room(eve_fleet_id=fleet_id, _auto_created=was_auto)

    def _hub_on_fleet_ended(self) -> None:
        # Y5: An alt boss room has its own fleet check (_hub_on_alt_fleet_ended).
        if getattr(self, "_hub_boss_auth", None) is not None:
            return
        # T20 / U17 / V1: Keep unbound manual rooms and co-FC rooms open.
        room = getattr(self, "_hub_room", None)
        if room is not None and (
            room.get("eve_fleet_id") is None
            or _hub_is_cofc_token_room(room)
            or (room.get("_joined_by_room_id", False) and not room.get("is_owner", False))
        ):
            return
        self._hub_boss_auth = None
        self._hub_last_fleet_id = None
        self._hub_last_boss_auth = None
        self._hub_detach_room(mark_ended=True)

    def _hub_on_fleet_disbanded(self, res: Any) -> None:
        """Close the Hub room remotely only after a confirmed successful disband."""
        if not self._hub_room:
            return
        ok = (
            res is not None
            and bool(getattr(res, "reread_ok", False))
            and int(getattr(res, "failed", 1)) == 0
            and int(getattr(res, "skipped", 1)) == 0
            and (
                int(getattr(res, "kicked", 0)) > 0
                or int(getattr(res, "left", 0)) > 0
                or bool(getattr(res, "motd_ok", False))
            )
        )
        if ok:
            fid = self._hub_room.get("eve_fleet_id")
            if fid is not None:
                try:
                    fid_int = int(fid)
                    closed, disbanded, _suppressed = self._hub_fleet_id_sets()
                    closed.add(fid_int)
                    disbanded.add(fid_int)
                    self._hub_disband_grace()[fid_int] = time.monotonic() + 30.0
                except (TypeError, ValueError):
                    pass
            self._hub_auto_fleet_id = None
            self._hub_last_fleet_id = None
            self._hub_last_boss_auth = None
            self._hub_on_fleet_ended_controls()
            self._hub_close_room(from_disband=True)
        else:
            log.info("[hub] disband incomplete; keeping room open")

    # -- scout intel / episode ingest ---------------------------------------

    def _hub_ensure_episode_store_locked(self) -> ie.EpisodeStore:
        """Return (and lazily load) the Hub episode store. Caller holds ``_hub_ep_lock``."""
        intel_store = getattr(self, "_intelflow_store", None)
        intel_path = str(getattr(intel_store, "path", "") or "") if intel_store is not None else ""
        base_dir = os.path.dirname(intel_path) if intel_path else app_path.app_dir()
        if not base_dir:
            base_dir = app_path.app_dir()
        target_path = os.path.join(base_dir, HUB_EPISODES_FILE)
        store = getattr(self, "_hub_episode_store", None)
        if store is None or os.path.normpath(str(getattr(store, "path", "") or "")) != os.path.normpath(target_path):
            store = ie.EpisodeStore(
                target_path,
                limit=MAX_HUB_EPISODES,
            )
            self._hub_episode_store = store
            self._hub_known_ep_ids = {
                str(e.id) for e in store.episodes if getattr(e, "id", "")
            }
        elif getattr(self, "_hub_known_ep_ids", None) is None:
            self._hub_known_ep_ids = {
                str(e.id) for e in store.episodes if getattr(e, "id", "")
            }
        if getattr(self, "_hub_seen_episode_ids", None) is None:
            self._hub_seen_episode_ids = OrderedDict()
        return store

    def _hub_get_episode_store(self) -> ie.EpisodeStore:
        with self._hub_get_ep_lock():
            return self._hub_ensure_episode_store_locked()

    def _hub_save_episodes_soon(self, store: ie.EpisodeStore) -> None:
        """Tk thread. Save the scouts' captures in a moment: after a reconnect
        many arrive, and are answered, at once, and each save writes them all.
        ``_hub_shutdown`` writes what is still waiting."""
        if self._hub_episodes_unsaved not in (None, store):
            self._hub_flush_episodes()
        self._hub_episodes_unsaved = store
        if self._hub_episodes_save_after is None and not getattr(self, "_intelflow_closed", False):
            try:
                self._hub_episodes_save_after = self.root.after(
                    _HUB_EPISODES_SAVE_MS, self._hub_flush_episodes)
            except Exception as exc:
                log.debug("[hub] captures saved at once: %s", type(exc).__name__)
        if self._hub_episodes_save_after is None:       # FCTool is closing
            self._hub_flush_episodes()

    def _hub_flush_episodes(self) -> None:
        """Tk thread. Write what :meth:`_hub_save_episodes_soon` still owes."""
        after_id, self._hub_episodes_save_after = self._hub_episodes_save_after, None
        store, self._hub_episodes_unsaved = self._hub_episodes_unsaved, None
        if after_id is not None:
            try:
                self.root.after_cancel(after_id)
            except Exception:
                pass
        if store is not None:
            store.save()

    def _hub_extra_episodes(self) -> list[ie.Episode]:
        with self._hub_get_ep_lock():
            return list(self._hub_ensure_episode_store_locked().episodes)

    def _hub_get_episode(self, ep_id: str) -> ie.Episode | None:
        with self._hub_get_ep_lock():
            return self._hub_ensure_episode_store_locked().get(ep_id)

    def _hub_delete_episode(self, ep_id: str) -> bool:
        with self._hub_get_ep_lock():
            store = self._hub_ensure_episode_store_locked()
            if store.get(ep_id) is None:
                return False
            store.remove(ep_id)
            if self._hub_known_ep_ids is not None:
                self._hub_known_ep_ids.discard(str(ep_id))
            if self._hub_seen_episode_ids is not None:
                self._hub_seen_episode_ids.pop(str(ep_id), None)
            store.save()
        self._hub_forget_report_capture(str(ep_id))
        return True

    def _hub_rename_episode(self, ep_id: str, note: str) -> bool:
        with self._hub_get_ep_lock():
            store = self._hub_ensure_episode_store_locked()
            ep = store.get(ep_id)
            if ep is None:
                return False
            ep.note = str(note or "")
            self._hub_save_episodes_soon(store)
        return True

    def _hub_refresh_episode_row(self, ep_id: str) -> None:
        """Tk thread. The episode's pilots changed: bring its Fleet intel
        reports row up to date (never a new row, never unread again)."""
        try:
            store = self._hub_get_intel_reports_store()
            ep = self._hub_get_episode(ep_id)
            if ep is not None and self._hub_episode_row(store, ep_id) is not None:
                store.add_episode(ep)
            self._hub_after_intel_report(False)
        except Exception as exc:
            log.warning("[hub] fleet intel report refresh failed: %s", type(exc).__name__)

    # A capture can arrive on its own (``scout_episode``), inside an
    # ``intel_report``, or both, under one id. It is stored once; when a report
    # carries it, the report's row stands for it and it gets no row of its own
    # (a row that is already there stays).

    @staticmethod
    def _hub_episode_row(store: Any, ep_id: str) -> Any:
        return store.get(("episode", hub_protocol.sanitize_text(ep_id, 64)))

    def _hub_is_report_capture(self, store: Any, ep_id: str) -> bool:
        if ep_id in (getattr(self, "_hub_report_capture_ids", None) or ()):
            return True      # also when that report was removed meanwhile
        return any(
            isinstance(cap := r.extra.get("capture"), dict)
            and cap.get("id") == ep_id and not cap.get("deleted")
            for r in store.list_reports()
        )

    def _hub_forget_report_capture(self, ep_id: str) -> None:
        """The user deleted this capture: a later copy of the report that
        carried it (each reconnect resends them) must not bring it back."""
        store = getattr(self, "_hub_intel_reports_store", None)
        if store is None:
            return
        try:
            marked = False
            for rep in store.list_reports():
                cap = rep.extra.get("capture")
                if isinstance(cap, dict) and cap.get("id") == ep_id:
                    # a new dict: the store's save thread may be reading the old one
                    rep.extra["capture"] = {**cap, "deleted": True}
                    marked = True
            if marked:
                store.schedule_save(self._hub_intel_state_path())
        except Exception as exc:
            log.warning("[hub] capture delete mark failed: %s", type(exc).__name__)

    def _hub_ingest_report_capture(
        self, rep: Any, expected_room_id: str | None = None, *, is_new: bool = False
    ) -> None:
        """Tk thread. Feed the capture inside a stored ``intel_report`` through
        the ``scout_episode`` path: same lookup, same store, wire standings
        never trusted. Scout, age and system are the report's.
        ``is_new``: it came in just now (``live`` below)."""
        cap = rep.extra.get("capture") if rep is not None else None
        if not isinstance(cap, dict) or cap.get("deleted"):
            return
        pilots = cap.get("pilots")
        if not isinstance(pilots, (list, tuple)) or not pilots:
            return
        try:
            ep_data = dict(cap)
            ep_data["scout"] = rep.scout
            ep_data["system"] = rep.system or cap.get("system")
            ep_data["age_s"] = max(0.0, time.time() - float(rep.ts))
            # Without an id: the one the scout_episode path derives (stable, it
            # hashes the content).
            ep_id = (hub_protocol.sanitize_text(cap.get("id"), 64)
                     or _hub_episode_from_wire(ep_data).id)
            ep_data["id"] = ep_id
            if cap.get("id") != ep_id:
                rep.extra["capture"] = {**cap, "id": ep_id}
            ids = getattr(self, "_hub_report_capture_ids", None)
            if ids is None:
                ids = self._hub_report_capture_ids = set()
            ids.add(ep_id)
            with self._hub_get_ep_lock():
                eps = self._hub_ensure_episode_store_locked().episodes
                if len(eps) >= MAX_HUB_EPISODES and rep.ts <= min(e.created for e in eps):
                    return      # the full list already holds only newer ones
            self._hub_on_scout_episode(ep_data, expected_room_id, live=is_new,
                                       in_report=True)
        except Exception as exc:
            log.warning("[hub] capture in intel report skipped: %s", type(exc).__name__)

    def _hub_ensure_enrich_worker(self) -> None:
        with self._hub_enrich_lock:
            if self._hub_enrich_worker_started:
                return
            self._hub_enrich_worker_started = True
        threading.Thread(
            target=self._hub_enrich_worker_loop,
            daemon=True,
            name="hub-ep-enrich-worker",
        ).start()

    def _hub_queue_lookup(self, work: Callable[[], None], created: float) -> bool:
        """Tk thread. Have the ONE lookup worker run ``work`` when its turn
        comes: after a reconnect many captures arrive at once, and EVE must not
        be asked for all of them in parallel (R30). The newest capture
        (``created``) goes first. False: the queue is full."""
        self._hub_ensure_enrich_worker()
        try:
            self._hub_enrich_q.put_nowait((-float(created), next(_lookup_no), work))
        except queue.Full:
            log.warning("[hub] name lookup queue full; asking later")
            return False
        return True

    def _hub_enrich_worker_loop(self) -> None:
        """``(-capture time, number, work)`` items, the newest capture first; a
        ``work`` of None ends the loop."""
        q = self._hub_enrich_q
        while True:
            idle = q.empty()
            item = q.get()
            if idle:            # the first of a batch is often its oldest
                time.sleep(_LOOKUP_GATHER_S)
                with q.mutex:
                    item = heapq.heappushpop(q.queue, item)
            if item[2] is None:
                return
            try:
                item[2]()
            except Exception as exc:
                log.warning("[hub] name lookup failed: %s", type(exc).__name__)

    def _hub_check_leftover_captures(self) -> None:
        """Tk thread. Look up the listed captures nobody was asked about:
        FCTool closed before the answer, or no character was logged in. Once a
        session for each."""
        check = getattr(self, "_intelflow_first_check", None)
        auth_fn = getattr(self, "_active_auth_for_intel", None)
        if not callable(check) or not callable(auth_fn):
            return
        for ep in self._hub_extra_episodes():
            if (ep.id not in self._intelflow_first_done
                    and any(p.name and not p.standing for p in ep.pilots)
                    and auth_fn() is not None):
                check(ep.id, quiet=True)

    def _hub_on_scout_episode(
        self, ep_data: dict[str, Any], expected_room_id: str | None = None,
        *, live: bool = True, in_report: bool = False,
    ) -> None:
        """Called on the SSE worker thread, and on the Tk thread for a capture
        inside an intel report (``in_report``). The capture is listed at once,
        its names unchecked; the commit starts the lookup.

        ``live``: the scout sent it just now (not a copy the hub resends). A
        capture that is here already then only brings its system up to date;
        one the user deleted, or that fell off the full list, is new again."""
        if not self._hub_matches_room(expected_room_id):
            return
        if not isinstance(ep_data, dict):
            return
        ep_id = hub_protocol.sanitize_text(ep_data.get("id"), 64)
        if ep_id:
            with self._hub_get_ep_lock():
                eps = self._hub_ensure_episode_store_locked()
                assert self._hub_seen_episode_ids is not None
                assert self._hub_known_ep_ids is not None
                if live and ep_id in self._hub_known_ep_ids and eps.get(ep_id) is None:
                    self._hub_known_ep_ids.discard(ep_id)
                    self._hub_seen_episode_ids.pop(ep_id, None)
                here = ep_id in self._hub_seen_episode_ids or ep_id in self._hub_known_ep_ids
                if not here and not in_report:
                    _note_sent_system(self, ep_id, ep_data.get("scout"), ep_data.get("system"))
                self._hub_seen_episode_ids[ep_id] = None
                while len(self._hub_seen_episode_ids) > 200:
                    self._hub_seen_episode_ids.popitem(last=False)
            if here:
                if live:
                    self._post_ui(self._hub_correct_capture_system, ep_id,
                                  ep_data.get("scout"), ep_data.get("system"),
                                  expected_room_id, not in_report, in_report)
                return
            reports = getattr(self, "_hub_intel_reports_store", None)
            if reports is not None and reports.is_dismissed(("episode", ep_id)):
                if not live:
                    with self._hub_get_ep_lock():
                        self._hub_seen_episode_ids.pop(ep_id, None)
                    return
                reports.undismiss(("episode", ep_id))
                if not in_report:       # it came on its own now: a row of its own
                    (getattr(self, "_hub_report_capture_ids", None) or set()).discard(ep_id)
                reports.schedule_save(self._hub_intel_state_path())

        ep = _hub_episode_from_wire(ep_data)
        needs_resolve = any(p.name for p in ep.pilots)
        auth_fn = getattr(self, "_active_auth_for_intel", None)
        auth = auth_fn() if (needs_resolve and callable(auth_fn)) else None
        # R12/AT1: a standing the scout sent is never kept: "" = not checked here.
        # "unknown" stays when the FC has no SSO auth to check it with.
        for p in ep.pilots:
            if auth is None and p.standing == "unknown":
                p.uncertain = True
            else:
                p.standing = ""
        self._post_ui(self._hub_commit_scout_episode, ep, expected_room_id)

    def _hub_correct_capture_system(
        self, ep_id: str, scout: Any, system: Any, expected_room_id: str | None = None,
        count_unread: bool = True, in_report: bool = False, first: Any = None,
    ) -> None:
        """Tk thread. A capture that is here already was sent again. When the
        same scout names another system now, the capture and its row move
        there; pilots, standings and name fixes stay.

        On its own (not ``in_report``) a capture can carry the system of the
        scout's log while his report has the one he typed, and the hub repeats
        it every second. So only a CHANGE of the system it is sent alone with
        counts. Without an earlier value (``first``: the oldest one the hub
        lists) a typed report's system stands."""
        if not self._hub_matches_room(expected_room_id):
            return
        scout = hub_protocol.sanitize_text(scout, 80)
        system = hub_protocol.sanitize_text(system, 80)
        if not system or not scout:
            return
        import hub_intel_reports as hir
        if not in_report:
            before = _note_sent_system(self, ep_id, scout, system)
            if before is None and any(
                r.extra.get("system_from") == "typed"
                and r.scout.casefold() == scout.casefold()
                and isinstance(cap := r.extra.get("capture"), dict) and cap.get("id") == ep_id
                for r in self._hub_get_intel_reports_store().list_reports()
            ):
                before = hub_protocol.sanitize_text(first, 80).casefold() or system.casefold()
            if before == system.casefold():
                return
        changed = False
        with self._hub_get_ep_lock():
            store = self._hub_ensure_episode_store_locked()
            ep = store.get(ep_id)
            if ep is not None:
                by, where, was = hir.split_source(ep.source)
                if by.casefold() == scout.casefold() and was.casefold() != system.casefold():
                    ep.source = hir.join_source(by, where, system)
                    changed = True
                    self._hub_save_episodes_soon(store)
            elif (ep_id in (self._hub_seen_episode_ids or ())
                    and ep_id not in (self._hub_known_ep_ids or ())):
                # its commit is still waiting for the Tk thread, and applies it
                pending = getattr(self, "_hub_capture_systems", None)
                if pending is None:
                    pending = self._hub_capture_systems = {}
                pending[ep_id] = (scout, system)
        reports = self._hub_get_intel_reports_store()
        if reports.correct_capture_system(ep_id, scout, system):
            reports.schedule_save(self._hub_intel_state_path())
            changed = True
        if changed:
            self._hub_after_intel_report(True, count_unread=count_unread)

    def _hub_commit_scout_episode(
        self, ep: ie.Episode, expected_room_id: str | None = None
    ) -> None:
        if not self._hub_matches_room(expected_room_id):
            ep_id = str(getattr(ep, "id", "") or "")
            if ep_id:
                with self._hub_get_ep_lock():
                    if self._hub_seen_episode_ids is not None:
                        self._hub_seen_episode_ids.pop(ep_id, None)
            return
        import hub_intel_reports as hir
        # deleted (as a row the hub only listed) while this waited for the Tk thread
        dropped = self._hub_get_intel_reports_store().is_dismissed(("episode", str(ep.id)))
        scout, system = (getattr(self, "_hub_capture_systems", None) or {}).pop(
            str(ep.id), ("", ""))
        with self._hub_get_ep_lock():
            store = self._hub_ensure_episode_store_locked()
            assert self._hub_known_ep_ids is not None
            if dropped:
                if self._hub_seen_episode_ids is not None:
                    self._hub_seen_episode_ids.pop(str(ep.id), None)
                return
            if ep.id and str(ep.id) in self._hub_known_ep_ids:
                return
            by, where, _was = hir.split_source(ep.source)
            if system and by.casefold() == scout.casefold():
                ep.source = hir.join_source(by, where, system)
            store.add(ep)
            # a report resent after a restart can be older than the listed ones
            store.episodes.sort(key=lambda e: -e.created)
            if ep.id:
                self._hub_known_ep_ids.add(str(ep.id))
            self._hub_save_episodes_soon(store)
        start = getattr(self, "_intelflow_first_check" if any(
            p.name and not p.standing for p in ep.pilots)
            else "_intelflow_recheck_schedule", None)
        checking = callable(start) and start(ep.id)
        n = len(ep.pilots)
        size = f"{n} pilot" + ("s" if n != 1 else "")
        set_st = getattr(self, "_intelflow_set_status", None)
        if callable(set_st):
            set_st("Scout capture received: " + (
                f"{size}. Checking names…" if checking
                else f"{hir.episode_counts_text(ep)}."), FG_ACCENT)
        ev_line = f"[scout_episode] {hir.source_text(ep.source)} -> {size}"
        age_suffix = _fmt_intel_age(max(0.0, time.time() - float(ep.created)))
        if age_suffix:
            ev_line += age_suffix
        rec = getattr(self, "_hub_record_event_line", None)
        if callable(rec):
            rec(ev_line)
        elif self._hub_panel and self._hub_panel.exists():
            self._hub_panel.append_event_line(ev_line)
        try:
            store = self._hub_get_intel_reports_store()
            if expected_room_id:
                store.set_room_id(str(expected_room_id))
            is_new = False
            ep_id = str(ep.id or "")
            if (self._hub_episode_row(store, ep_id) is not None
                    or not self._hub_is_report_capture(store, ep_id)):
                _rep, is_new = store.add_episode(ep)
            self._hub_after_intel_report(is_new)
        except Exception as exc:
            log.warning("[hub] fleet intel report (episode) failed: %s", exc)

    def _hub_get_intel_reports_store(self):
        store = getattr(self, "_hub_intel_reports_store", None)
        if store is None:
            import hub_intel_reports
            store = hub_intel_reports.FleetIntelReportStore()
            try:
                loaded = store.load_state(self._hub_intel_state_path())
            except Exception:
                loaded = 0
            self._hub_intel_reports_store = store
            # AN5: Retry unresolved names from persisted reports after loading state.
            if loaded:
                try:
                    missing = store.unresolved_local_names()
                    if missing:
                        self._hub_ensure_intel_aff_resolver().enqueue(missing)
                except Exception:
                    pass
        return store

    def _hub_intel_system_info(self, system_name: str) -> tuple[str, bool]:
        """Return ``(region_name, on_map)`` using the loaded MapTab model (no ESI)."""
        clean = str(system_name or "").strip().casefold()
        if not clean:
            return ("", False)
        mt = getattr(self, "map_tab", None)
        st = getattr(mt, "state", None)
        model = getattr(st, "model", None)
        name_to_id = getattr(st, "_name_to_id", None)
        # AO2: Before the map model finishes loading, never misclassify Jita/etc. as "not on map".
        if model is None or not isinstance(name_to_id, dict) or not name_to_id:
            return ("", True)
        sid = name_to_id.get(clean)
        if sid is None:
            return ("", False)
        sys_obj = model.systems.get(sid)
        if sys_obj is None:
            return ("", False)
        # AO3: Region names live in model.region_anchors[region_id][0].
        anchor = model.region_anchors.get(sys_obj.region_id)
        reg = str(anchor[0]) if anchor else ""
        return (reg, True)

    def _hub_intel_jumps(self, system_name: str) -> int | None:
        """Gate jump distance from own system using the loaded MapTab model (zero ESI)."""
        clean = str(system_name or "").strip().casefold()
        if not clean:
            return None
        mt = getattr(self, "map_tab", None)
        st = getattr(mt, "state", None)
        model = getattr(st, "model", None)
        name_to_id = getattr(st, "_name_to_id", None)
        if model is None or not isinstance(name_to_id, dict) or not name_to_id:
            return None
        # AO3: MapTabState uses own_system_id (and FCToolGUI tracks _own_location_sid).
        own_sid = st.own_system_id if st.own_system_id is not None else getattr(self, "_own_location_sid", None)
        target_sid = name_to_id.get(clean)
        if own_sid is None or target_sid is None:
            return None
        try:
            own_i = int(own_sid)
            target_i = int(target_sid)
        except (TypeError, ValueError):
            return None
        cache = getattr(self, "_hub_intel_jump_cache", None)
        if isinstance(cache, tuple) and len(cache) == 2 and cache[0] == own_i:
            dists = cache[1]
        else:
            dists = model.gate_distances(own_i)
            self._hub_intel_jump_cache = (own_i, dists)
        val = dists.get(target_i)
        return int(val) if val is not None else None

    def _hub_intel_merge_context(self) -> dict[str, Any]:
        """AO1: Friendly/fleet/catalog context from FCToolGUI's REAL attributes (zero ESI)."""
        ctx: dict[str, Any] = {}
        cat = getattr(self, "type_catalog", None)
        if cat is not None:
            ctx["catalog"] = cat
        sc = getattr(self, "_standings_cache", None)
        if sc is not None:
            if sc.friendly_ids:
                ctx["friendly_ids"] = set(sc.friendly_ids)
            if sc.own_alliance_id:
                ctx["own_alliance_id"] = int(sc.own_alliance_id)
        roster = getattr(self, "_booster_roster", None)
        if isinstance(roster, dict) and roster:
            ctx["fleet_pilot_names"] = set(roster.keys())
            if cat is not None:
                counts: dict[str, int] = {}
                for tid in roster.values():
                    sname = cat.resolve_name(int(tid), offline=True) if tid else None
                    if sname:
                        counts[sname] = counts.get(sname, 0) + 1
                if counts:
                    ctx["fleet_ship_counts"] = counts
        own_sid = getattr(self, "_own_location_sid", None)
        if own_sid:
            sys_name = ""
            mt = getattr(self, "map_tab", None)
            model = getattr(getattr(mt, "state", None), "model", None)
            if model is not None:
                sys_obj = model.systems.get(int(own_sid))
                if sys_obj is not None:
                    sys_name = str(sys_obj.name)
            if not sys_name and callable(getattr(self, "_system_name_from_id", None)):
                sys_name = str(self._system_name_from_id(int(own_sid)) or "")
            if sys_name:
                ctx["fleet_system"] = sys_name
        entered_ts = getattr(self, "_own_location_entered_ts", None)
        if entered_ts is not None:
            ctx["fleet_system_entered_ts"] = float(entered_ts)
        return ctx

    def _hub_schedule_intel_refresh(self, delay_ms: int = 1000) -> None:
        """AO5: Coalesce rapid affiliation/standings/roster updates into one refresh + map push."""
        root = getattr(self, "root", None)
        if root is None:
            return
        if getattr(self, "_hub_intel_refresh_after", None) is not None:
            return

        def _flush() -> None:
            self._hub_intel_refresh_after = None
            panel = getattr(self, "_hub_intel_reports_panel", None)
            if panel is not None:
                try:
                    panel.refresh()
                except Exception:
                    pass
            self._hub_push_intel_markers_to_map()

        try:
            self._hub_intel_refresh_after = root.after(int(delay_ms), _flush)
        except Exception:
            self._hub_intel_refresh_after = None

    def _hub_note_muted(self, snap: Any) -> None:
        """Tk thread. Remember who is muted in the room: his captures leave the
        map (the hub still sends the ones it had)."""
        beacons = snap.get("beacons") if isinstance(snap, dict) else None
        if not isinstance(beacons, (list, tuple)):
            return
        muted = frozenset(
            str(b.get("pilot") or "").strip().casefold()
            for b in beacons if isinstance(b, dict) and b.get("muted")
        )
        if muted != getattr(self, "_hub_muted_scouts", frozenset()):
            self._hub_muted_scouts = muted
            self._hub_schedule_intel_refresh()

    def _hub_push_intel_markers_to_map(self) -> None:
        """Push 30-min structured intel report markers, chat lines, and 'clr' hover entries to all live maps."""
        import hub_intel_reports
        import map_fanout

        store = getattr(self, "_hub_intel_reports_store", None)
        if store is None:
            return
        now_ts = time.time()
        try:
            merged = store.merged_systems(
                now=now_ts,
                max_age_s=1800.0,
                muted_scouts=getattr(self, "_hub_muted_scouts", frozenset()),
                **self._hub_intel_merge_context(),
            )
            chat_by_sys = store.active_chat_systems(now=now_ts, max_age_s=1800.0)
        except Exception:
            return
        merged_by_cf: dict[str, dict[str, Any]] = {}
        for m in merged:
            sys_name = str(m.get("system") or "").strip()
            if not sys_name or sys_name == "(unknown)":
                continue
            merged_by_cf[sys_name.casefold()] = m

        markers: dict[str, dict[str, Any]] = {}
        all_keys = set(merged_by_cf.keys()) | set(chat_by_sys.keys())
        for sys_cf in all_keys:
            m = merged_by_cf.get(sys_cf)
            c_info = chat_by_sys.get(sys_cf)
            sys_name = str(
                (m.get("system") if isinstance(m, dict) else None)
                or (c_info.get("system") if isinstance(c_info, dict) else "")
                or ""
            ).strip()
            if not sys_name or sys_name == "(unknown)":
                continue
            _reg, on_map = self._hub_intel_system_info(sys_name)
            if not on_map:
                continue
            entry = hub_intel_reports.format_system_hover_entry(
                m, c_info, now=now_ts, age_token=True
            )
            if entry is not None:
                markers[sys_name] = entry
        map_fanout.push(self, "set_intel_markers", markers)

    def _hub_after_intel_report(self, is_new: bool, *, count_unread: bool = True) -> None:
        panel = getattr(self, "_hub_intel_reports_panel", None)
        if panel is not None:
            try:
                panel.schedule_refresh()
            except Exception:
                pass
        self._hub_push_intel_markers_to_map()
        if not is_new or not count_unread:
            return
        is_sel = getattr(self, "_is_intel_tab_selected", None)
        try:
            viewing = bool(is_sel()) if callable(is_sel) else False
        except Exception:
            viewing = False
        if not viewing:
            self._intel_reports_unread = max(0, int(getattr(self, "_intel_reports_unread", 0) or 0)) + 1
            sync_title = getattr(self, "_sync_intel_tab_title", None)
            if callable(sync_title):
                try:
                    sync_title()
                except Exception:
                    pass

    def _hub_intel_state_path(self) -> str:
        import app_path
        return os.path.join(app_path.app_dir(), "intel_reports_state.json")

    def _hub_ensure_intel_aff_resolver(self):
        resolver = getattr(self, "_hub_intel_aff_resolver", None)
        if resolver is not None:
            return resolver
        import hub_intel_reports

        def _resolve_batch(names: list[str]) -> dict[str, dict[str, Any]]:
            # Direct public ESI batch POSTs (NO recursive bisection; raises on non-200
            # or network failure so BoundedAffiliationResolver's circuit breaker trips
            # cleanly after 3 failures and keeps ESI calls < 10/min when ESI is down).
            import requests

            esi_base = "https://esi.evetech.net/latest"
            r_ids = requests.post(
                f"{esi_base}/universe/ids/",
                json=names[:500],
                timeout=6.0,
            )
            if r_ids.status_code != 200:
                raise RuntimeError(f"ESI universe/ids HTTP {r_ids.status_code}")
            chars = (r_ids.json() or {}).get("characters") or []
            name_to_id: dict[str, int] = {}
            for entry in chars:
                if isinstance(entry, dict) and entry.get("name") and entry.get("id"):
                    name_to_id[str(entry["name"])] = int(entry["id"])
            if not name_to_id:
                return {}

            ids = list(dict.fromkeys(name_to_id.values()))
            r_aff = requests.post(
                f"{esi_base}/characters/affiliation/",
                json=ids[:1000],
                timeout=6.0,
            )
            if r_aff.status_code != 200:
                raise RuntimeError(f"ESI characters/affiliation HTTP {r_aff.status_code}")
            aff_rows = r_aff.json() or []
            by_cid = {
                int(r["character_id"]): r
                for r in aff_rows
                if isinstance(r, dict) and r.get("character_id")
            }

            org_cache = getattr(self, "_hub_intel_org_names", None)
            if not isinstance(org_cache, dict):
                org_cache = {}
                self._hub_intel_org_names = org_cache
            missing_org_ids: list[int] = []
            seen_org: set[int] = set()
            for row in by_cid.values():
                for key_id in ("corporation_id", "alliance_id"):
                    oid = int(row.get(key_id, 0) or 0)
                    if oid > 0 and oid not in org_cache and oid not in seen_org:
                        seen_org.add(oid)
                        missing_org_ids.append(oid)
            if missing_org_ids:
                r_names = requests.post(
                    f"{esi_base}/universe/names/",
                    json=missing_org_ids[:1000],
                    timeout=6.0,
                )
                if r_names.status_code != 200:
                    raise RuntimeError(f"ESI universe/names HTTP {r_names.status_code}")
                for item in r_names.json() or []:
                    if isinstance(item, dict) and item.get("id") and item.get("name"):
                        org_cache[int(item["id"])] = str(item["name"])

            tickers: dict[int, str] = {}
            ticker_auth = getattr(self, "esi_auth", None)
            if ticker_auth is None and callable(getattr(self, "_active_auth_for_intel", None)):
                try:
                    ticker_auth = self._active_auth_for_intel()
                except Exception:
                    ticker_auth = None
            get_tickers = getattr(ticker_auth, "get_org_tickers", None) if ticker_auth is not None else None
            if callable(get_tickers) and by_cid:
                c_ids = sorted({int(r.get("corporation_id") or 0) for r in by_cid.values() if int(r.get("corporation_id") or 0) > 0})
                a_ids = sorted({int(r.get("alliance_id") or 0) for r in by_cid.values() if int(r.get("alliance_id") or 0) > 0})
                if c_ids or a_ids:
                    try:
                        tickers = get_tickers(c_ids, a_ids) or {}
                    except Exception:
                        tickers = {}

            out: dict[str, dict[str, Any]] = {}
            for nm, cid in name_to_id.items():
                row = by_cid.get(int(cid))
                if row:
                    corp_id = int(row.get("corporation_id", 0) or 0)
                    ally_id = int(row.get("alliance_id", 0) or 0)
                    out[nm.casefold()] = {
                        "character_id": int(cid),
                        "corporation_id": corp_id,
                        "alliance_id": ally_id,
                        "corporation_name": org_cache.get(corp_id, ""),
                        "alliance_name": org_cache.get(ally_id, ""),
                        "corporation_ticker": str(tickers.get(corp_id, "") or ""),
                        "alliance_ticker": str(tickers.get(ally_id, "") or ""),
                    }
            return out

        def _on_resolved(aff_map: dict[str, dict[str, Any]]) -> None:
            def _apply() -> None:
                store = self._hub_get_intel_reports_store()
                if store.update_affiliations(aff_map):
                    store.schedule_save(self._hub_intel_state_path())
                    self._hub_schedule_intel_refresh()
                    refresh_fn = getattr(self, "_intel_refresh_url_summaries", None)
                    if callable(refresh_fn):
                        try:
                            refresh_fn()
                        except Exception:
                            pass
            self._post_ui(_apply)

        resolver = hub_intel_reports.BoundedAffiliationResolver(
            resolve_batch_fn=_resolve_batch,
            on_resolved=_on_resolved,
        )
        self._hub_intel_aff_resolver = resolver
        return resolver

    def _hub_record_local_paste_report(
        self,
        system: str,
        pilot_names: list[str],
        *,
        affiliations: dict[str, dict[str, Any]] | None = None,
        report_id: str | None = None,
        scout: str = "You",
        ts: float | None = None,
    ) -> str | None:
        """Record a Local scan locally (FC paste or dscan.info link). NEVER sends to the hub."""
        import secrets

        clean_names = [str(n).strip() for n in (pilot_names or ()) if str(n).strip()][:3000]
        if not clean_names:
            return None
        clean_sys = str(system or "").strip()
        if clean_sys.casefold() == "unknown":
            clean_sys = ""
        rid = str(report_id or f"paste-local-{secrets.token_hex(6)}")
        now_ts = time.time()
        age_s = max(0.0, now_ts - float(ts)) if ts is not None else 0.0
        store = self._hub_get_intel_reports_store()
        item: dict[str, Any] = {
            "report_id": rid,
            "scout": str(scout or "You").strip() or "You",
            "system": clean_sys,
            "age_s": age_s,
            "local": clean_names,
        }
        if affiliations:
            item["affiliations"] = dict(affiliations)
        rep, is_new = store.add_intel_report(item, now=now_ts)
        if rep is not None:
            unresolved = [
                nm for nm in rep.extra.get("local_names") or []
                if nm.casefold() not in (affiliations or {})
            ]
            if unresolved:
                try:
                    self._hub_ensure_intel_aff_resolver().enqueue(unresolved)
                except Exception as exc:
                    log.debug("[hub] local paste affiliation enqueue skipped: %s", exc)
            store.schedule_save(self._hub_intel_state_path())
            self._hub_after_intel_report(is_new)
        return rid

    def _hub_record_dscan_paste_report(
        self,
        system: str,
        dscan: dict[str, Any],
        *,
        report_id: str | None = None,
        scout: str = "You",
        ts: float | None = None,
    ) -> str | None:
        """Record a D-scan locally (FC paste or dscan.info link). NEVER sends to the hub."""
        import secrets

        if not isinstance(dscan, dict):
            return None
        clean_sys = str(system or "").strip()
        if clean_sys.casefold() == "unknown":
            clean_sys = ""
        rid = str(report_id or f"paste-dscan-{secrets.token_hex(6)}")
        now_ts = time.time()
        age_s = max(0.0, now_ts - float(ts)) if ts is not None else 0.0
        store = self._hub_get_intel_reports_store()
        rep, is_new = store.add_intel_report(
            {
                "report_id": rid,
                "scout": str(scout or "You").strip() or "You",
                "system": clean_sys,
                "age_s": age_s,
                "dscan": dscan,
            },
            now=now_ts,
        )
        if rep is not None:
            store.schedule_save(self._hub_intel_state_path())
            self._hub_after_intel_report(is_new)
        return rid

    def _hub_supports_fc_intel_share(self) -> bool:
        """True only when hub is enabled, a room is open, and hub advertises ``fc_intel_share``."""
        if not self._hub_is_enabled():
            return False
        if not getattr(self, "_hub_room", None):
            return False
        snap = getattr(self, "_hub_latest_snapshot", None)
        if not isinstance(snap, dict):
            return False
        feats = snap.get("features")
        return isinstance(feats, (list, tuple, set, frozenset)) and "fc_intel_share" in feats

    def _hub_sync_intel_share_ui(self) -> None:
        """Tk thread. Show or hide the Share buttons in Fleet Intel and open Assign windows."""
        visible = self._hub_supports_fc_intel_share()
        lst = getattr(self, "_fleet_intel", None)
        sync_lst = getattr(lst, "sync_share_visibility", None) if lst is not None else None
        if callable(sync_lst):
            try:
                sync_lst()
            except Exception:
                pass
        assign_map = getattr(self, "_intelflow_assign", None)
        if isinstance(assign_map, dict):
            for win in list(assign_map.values()):
                if win is None or not getattr(win, "exists", lambda: False)():
                    continue
                is_own = bool(getattr(win, "_share_is_own", False))
                bind_fn = getattr(win, "set_share_visible", None)
                if callable(bind_fn):
                    try:
                        bind_fn(bool(visible and is_own))
                    except Exception:
                        pass

    def _hub_own_shared_sets(self) -> tuple[set[str], dict[str, set[str]], set[str]]:
        rids = getattr(self, "_hub_own_shared_report_ids", None)
        if not isinstance(rids, set):
            rids = set()
            self._hub_own_shared_report_ids = rids
        ep_map = getattr(self, "_hub_own_shared_ep_rids", None)
        if not isinstance(ep_map, dict):
            ep_map = {}
            self._hub_own_shared_ep_rids = ep_map
        inflight = getattr(self, "_hub_intel_share_inflight", None)
        if not isinstance(inflight, set):
            inflight = set()
            self._hub_intel_share_inflight = inflight
        return rids, ep_map, inflight

    def _hub_is_own_shared_report(self, item: dict[str, Any]) -> bool:
        """Return True if ``item`` is the hub's echo of a scan this PC shared."""
        if not isinstance(item, dict):
            return False
        rid = str(item.get("report_id") or "").strip()
        rids, _ep_map, _inflight = self._hub_own_shared_sets()
        if rid and rid in rids:
            return True
        if rid.startswith("fccap-") and isinstance(item.get("capture"), dict):
            cap_id = str(item["capture"].get("id") or "").strip()
            own_store = getattr(self, "_intelflow_store", None)
            if cap_id and own_store is not None:
                for own_ep in getattr(own_store, "episodes", ()) or ():
                    eid = str(getattr(own_ep, "id", "") or "")
                    if eid and (cap_id == eid or cap_id.startswith(f"{eid[:55]}-")):
                        return True
        return False

    def _hub_capture_wire_rids(self, ep: Any) -> set[str]:
        """Compute deterministic wire report IDs for an own capture (with/without blues)."""
        import zlib
        eid = str(getattr(ep, "id", "") or "").strip()
        if not eid:
            return set()
        out: set[str] = set()
        pilots_all = list(getattr(ep, "pilots", ()) or ())
        non_friendly = list(ep.non_friendly()) if callable(getattr(ep, "non_friendly", None)) else pilots_all
        unnamed = list(getattr(ep, "unnamed", ()) or ())
        for cand_pilots in (non_friendly, pilots_all):
            seen = json.dumps([
                sorted([str(getattr(p, "name", "") or "")[:hub_protocol.MAX_NAME_LEN],
                        str(getattr(p, "ship", "") or "")[:hub_protocol.MAX_NAME_LEN]]
                       for p in cand_pilots[: hub_protocol.MAX_LIST_ITEMS]),
                sorted(str(u or "")[:hub_protocol.MAX_NAME_LEN] for u in unnamed[: hub_protocol.MAX_LIST_ITEMS]),
            ])
            crc = zlib.crc32(seen.encode("utf-8"))
            out.add(f"fccap-{eid[:24]}-{crc:08x}"[: hub_protocol.MAX_INTEL_REPORT_ID_LEN])
        return out

    def _hub_forget_own_shared_episode(self, ep_id: str, ep: Any = None) -> None:
        """Dismiss shared report IDs linked to a deleted own capture."""
        eid = str(ep_id or "").strip()
        if not eid:
            return
        _rids, ep_map, _inflight = self._hub_own_shared_sets()
        dismiss_ids: set[str] = set(ep_map.pop(eid, None) or ())
        if ep is None:
            own_store = getattr(self, "_intelflow_store", None)
            if own_store is not None:
                ep = own_store.get(eid)
        if ep is not None:
            dismiss_ids.update(self._hub_capture_wire_rids(ep))
        dismiss_ids.add(f"fccap-{eid[:24]}-")
        store = self._hub_get_intel_reports_store()
        for rid in dismiss_ids:
            store.dismiss(("intel_report", rid))
        store.schedule_save(self._hub_intel_state_path())

    @staticmethod
    def _hub_format_old_capture_note(created_ts: float) -> str:
        age = max(0.0, time.time() - float(created_ts))
        ago = (
            f"{int(age // 86400)} d" if age >= 172_800
            else f"{int(age // 3600)} h" if age >= 7_200
            else f"{max(1, int(age // 60))} min"
        )
        when = datetime.fromtimestamp(float(created_ts), tz=timezone.utc)
        return f"Captured {when:%H:%M} EVE time, {ago} ago"

    def _hub_share_intel_row(
        self,
        *,
        row: Any = None,
        ep: Any = None,
        on_done: Callable[[bool, str], None] | None = None,
    ) -> tuple[bool, str]:
        """Tk thread. Share one own scan/capture to connected FCs/Co-FCs on explicit click."""
        import intel_episodes as ie
        import intel_report_builder as irb
        import secrets
        import zlib

        if not self._hub_supports_fc_intel_share():
            msg = "This hub does not support sharing FC intel scans."
            if callable(on_done):
                on_done(False, msg)
            return False, msg
        room = getattr(self, "_hub_room", None)
        room_id = str((room or {}).get("room_id") or "").strip()
        if not room_id:
            msg = "Join or open a hub room first."
            if callable(on_done):
                on_done(False, msg)
            return False, msg
        tok_override = str(getattr(self, "_hub_room_token_override", "") or "")
        rids, ep_map, inflight = self._hub_own_shared_sets()
        own_store = getattr(self, "_intelflow_store", None)
        ep_id_str = ""
        parts: list[dict[str, Any]] = []
        rid = ""
        orig_rid = ""
        is_paste = False
        partial_retry = False
        trunc_note = ""
        retry_map = getattr(self, "_hub_own_shared_retry_rids", None)
        if not isinstance(retry_map, dict):
            retry_map = {}
            self._hub_own_shared_retry_rids = retry_map

        if ep is not None:
            ep_id_str = str(getattr(ep, "id", "") or "")
            if own_store is None or own_store.get(ep_id_str) is None:
                msg = "Only your own captures can be shared."
                if callable(on_done):
                    on_done(False, msg)
                return False, msg
            if getattr(ep, "status", "") != "ready":
                msg = "Wait until the capture finishes reading."
                if callable(on_done):
                    on_done(False, msg)
                return False, msg
            inc_blues = bool(
                getattr(self, "_intelflow_include_blues", lambda: False)()
            )
            if inc_blues:
                wire_ep = ep
            else:
                wire_ep = ie.Episode(
                    id=ep.id,
                    created=ep.created,
                    source=ep.source,
                    captures=ep.captures,
                    pilots=list(ep.non_friendly()),
                    unnamed=list(ep.unnamed),
                    status=ep.status,
                    note=ep.note,
                )
            if not wire_ep.pilots and not wire_ep.unnamed:
                msg = "No hostile or unknown pilots to share."
                if callable(on_done):
                    on_done(False, msg)
                return False, msg
            row_sys = str(getattr(row, "system", "") or "").strip() if row is not None else ""
            created_ts = float(getattr(ep, "created", 0.0) or 0.0)
            if row_sys:
                system, sys_from = row_sys, "typed"
            else:
                ctx = self._hub_intel_merge_context()
                fleet_sys = str(ctx.get("fleet_system") or "").strip()
                entered_ts = ctx.get("fleet_system_entered_ts")
                src_text = str(getattr(ep, "source", "") or "").strip()
                main_name = str(
                    getattr(getattr(self, "esi_auth", None), "character_name", "") or ""
                ).strip()
                src_other = False
                if " in " in src_text:
                    src_char = src_text.split(" in ", 1)[0].strip()
                    if not main_name or src_char.casefold() != main_name.casefold():
                        src_other = True
                elif src_text.casefold() == "manual":
                    accs = getattr(self, "esi_accounts", None)
                    if isinstance(accs, (list, tuple)):
                        signed = sum(1 for a in accs if getattr(a, "is_authenticated", True))
                        if signed > 1:
                            src_other = True
                else:
                    if not main_name or src_text.casefold() != main_name.casefold():
                        src_other = True
                ep_age_s = max(0.0, time.time() - created_ts) if created_ts > 0.0 else 0.0
                poll_mono = getattr(self, "_own_location_mono", None)
                poll_fresh = (
                    isinstance(poll_mono, (int, float))
                    and not isinstance(poll_mono, bool)
                    and float(poll_mono) > 0.0
                    and (time.monotonic() - float(poll_mono)) + 5.0 <= ep_age_s
                )
                if (
                    fleet_sys
                    and not src_other
                    and poll_fresh
                    and entered_ts is not None
                    and created_ts > 0.0
                    and float(entered_ts) <= created_ts
                ):
                    system, sys_from = fleet_sys, "log"
                else:
                    system, sys_from = "", ""
            payload = hub_protocol.serialize_episode(wire_ep, system=system)
            if len(wire_ep.pilots) > len(payload["pilots"]):
                trunc_note = f"Shared the first {len(payload['pilots'])} of {len(wire_ep.pilots)} pilots."
            seen = json.dumps(
                [
                    sorted([p["name"], p["ship"]] for p in payload["pilots"]),
                    sorted(payload["unnamed"]),
                ]
            )
            crc = zlib.crc32(seen.encode("utf-8"))
            payload["id"] = f"{payload['id'][:55]}-{crc:08x}"
            rid = f"fccap-{ep_id_str[:24]}-{crc:08x}"[: hub_protocol.MAX_INTEL_REPORT_ID_LEN]
            age = max(0.0, time.time() - created_ts) if created_ts > 0.0 else 0.0
            if age > hub_protocol.INTEL_REPORT_TTL_S and created_ts > 0.0:
                old_txt = self._hub_format_old_capture_note(created_ts)
                prev_note = str(payload.get("note") or "").strip()
                payload["note"] = ", ".join(x for x in (old_txt, prev_note) if x)[:500]
                item_age_s = 0.0
            else:
                item_age_s = round(min(hub_protocol.INTEL_REPORT_TTL_S - 1.0, age), 1)
                payload["age_s"] = item_age_s
            parts = [
                {
                    "report_id": rid,
                    "system": hub_protocol.sanitize_text(system, hub_protocol.MAX_NAME_LEN),
                    "system_from": sys_from,
                    "age_s": item_age_s,
                    "note": "",
                    "local": [],
                    "local_part": 1,
                    "local_parts": 0,
                    "capture": payload,
                }
            ]
        elif row is not None and getattr(row, "scout", "") == "You":
            rep = getattr(row, "report", None)
            extra = getattr(rep, "extra", None) if rep is not None else None
            if not isinstance(extra, dict):
                msg = "Select one of your own scans to share."
                if callable(on_done):
                    on_done(False, msg)
                return False, msg
            local_names = list(extra.get("local_names") or ())
            dscan = extra.get("dscan") if isinstance(extra.get("dscan"), dict) else None
            if not local_names and dscan is None:
                msg = "This report has no Local or D-scan data to share."
                if callable(on_done):
                    on_done(False, msg)
                return False, msg
            orig_rid = hub_protocol.sanitize_text(
                extra.get("report_id") or "", hub_protocol.MAX_INTEL_REPORT_ID_LEN
            )
            if not orig_rid:
                orig_rid = f"fc-{secrets.token_hex(8)}"
            is_paste = True
            prev_retry = retry_map.get(orig_rid)
            if isinstance(prev_retry, tuple) and len(prev_retry) == 2:
                prev_rid, prev_mono = prev_retry
                if (
                    prev_mono is None
                    or (time.monotonic() - float(prev_mono)) < hub_protocol.INTEL_REPORT_PART_TIMEOUT_S
                ):
                    rid = str(prev_rid)
                    if prev_mono is not None:
                        partial_retry = True
                else:
                    rid = f"fc-{secrets.token_hex(8)}"
                    store = self._hub_get_intel_reports_store()
                    store.dismiss(("intel_report", rid))
                    store.schedule_save(self._hub_intel_state_path())
            else:
                rid = str(prev_retry) if prev_retry else orig_rid
            system = str(getattr(row, "system", "") or "").strip()
            note = str(extra.get("note") or "").strip()
            rep_ts = float(getattr(row, "ts", 0.0) or 0.0)
            age = max(0.0, time.time() - rep_ts) if rep_ts > 0.0 else 0.0
            if age > hub_protocol.INTEL_REPORT_TTL_S and rep_ts > 0.0:
                msg = "Not sent: it is more than 30 minutes old."
                if callable(on_done):
                    on_done(False, msg)
                return False, msg
            item_age_s = round(min(hub_protocol.INTEL_REPORT_TTL_S - 1.0, age), 1)
            draft = irb.IntelReportDraft(
                system=system,
                system_from=("typed" if system else ""),
                local_names=local_names,
                dscan=dscan,
                note=note[: hub_protocol.MAX_INTEL_REPORT_NOTE_LEN],
            )
            parts = draft.build_wire_parts(report_id=rid)
            for p in parts:
                p["age_s"] = item_age_s
        else:
            msg = "Select one of your own scans to share."
            if callable(on_done):
                on_done(False, msg)
            return False, msg

        if not parts:
            msg = "Nothing to share."
            if callable(on_done):
                on_done(False, msg)
            return False, msg
        if rid in inflight:
            msg = "Already sharing this report."
            if callable(on_done):
                on_done(False, msg)
            return False, msg
        inflight.add(rid)
        rids.add(rid)
        if ep_id_str:
            ep_map.setdefault(ep_id_str, set()).add(rid)

        def _finish(
            ok: bool,
            err_msg: str,
            sent_any: bool,
            first_part_mono: float = 0.0,
            final_rid: str = "",
            rotated: bool = False,
        ) -> None:
            final_rid = final_rid or rid
            inflight.discard(rid)
            if rotated:
                rids.add(final_rid)
            if not ok and not sent_any:
                if rotated:
                    rids.discard(final_rid)
                else:
                    prev = retry_map.get(orig_rid) if is_paste and orig_rid else None
                    if not (isinstance(prev, tuple) and len(prev) == 2 and prev[0] == rid):
                        rids.discard(rid)
                if ep_id_str and ep_id_str in ep_map:
                    ep_map[ep_id_str].discard(rid)
                    if not ep_map[ep_id_str]:
                        ep_map.pop(ep_id_str, None)
            elif ok and is_paste and orig_rid:
                if orig_rid in retry_map or rotated:
                    retry_map[orig_rid] = (final_rid, None)
            elif not ok and sent_any and is_paste and orig_rid:
                prev = retry_map.get(orig_rid)
                if rotated or not (
                    isinstance(prev, tuple)
                    and len(prev) == 2
                    and prev[0] == final_rid
                    and prev[1] is not None
                ):
                    retry_map[orig_rid] = (final_rid, first_part_mono or time.monotonic())
            msg_out = (trunc_note or "Shared with room.") if ok else (err_msg or "Could not share report.")
            set_st = getattr(self, "_intelflow_set_status", None)
            if callable(set_st):
                try:
                    set_st(msg_out, FG_GREEN if ok else FG_ORANGE)
                except Exception:
                    pass
            if callable(on_done):
                on_done(ok, msg_out)

        def _work() -> None:
            cur_rid = rid
            cur_parts = parts
            rotated = False
            sent_any = False
            first_part_mono = 0.0
            idx = 0
            try:
                while idx < len(cur_parts):
                    ok, resp = self._hub_client.send_intel_report(
                        room_id, cur_parts[idx], token_override=tok_override
                    )
                    if not ok:
                        err = str((resp or {}).get("error") or "Could not share report.")
                        self._post_ui(_finish, False, err, sent_any, first_part_mono, cur_rid, rotated)
                        return
                    if (
                        idx == 0
                        and partial_retry
                        and not rotated
                        and len(cur_parts) > 1
                        and isinstance(resp, dict)
                        and resp.get("ready") is True
                    ):
                        cur_rid = f"fc-{secrets.token_hex(8)}"
                        rotated = True
                        store = self._hub_get_intel_reports_store()
                        store.dismiss(("intel_report", cur_rid))
                        store.schedule_save(self._hub_intel_state_path())
                        cur_parts = [{**p, "report_id": cur_rid} for p in cur_parts]
                        sent_any = False
                        first_part_mono = 0.0
                        idx = 0
                        continue
                    if not sent_any:
                        first_part_mono = time.monotonic()
                    sent_any = True
                    idx += 1
                self._post_ui(_finish, True, "", sent_any, first_part_mono, cur_rid, rotated)
            except Exception as exc:
                log.warning("[hub] intel share worker failed: %s", exc)
                self._post_ui(_finish, False, "Could not reach the hub.", sent_any, first_part_mono, cur_rid, rotated)

        threading.Thread(target=_work, daemon=True, name="hub-intel-share").start()
        return True, "Sharing with room…"

    def _hub_on_intel_report(
        self, item: dict[str, Any], expected_room_id: str | None = None
    ) -> None:
        """Ingest a structured Step 4 ``intel_report`` (never via chat text search)."""
        if not self._hub_matches_room(expected_room_id):
            return
        if not isinstance(item, dict):
            return
        if self._hub_is_own_shared_report(item):
            return
        store = self._hub_get_intel_reports_store()
        if expected_room_id:
            store.set_room_id(str(expected_room_id))
        rep, is_new = store.add_intel_report(item)
        if rep is not None:
            local_names = rep.extra.get("local_names") or []
            if local_names:
                try:
                    self._hub_ensure_intel_aff_resolver().enqueue(local_names)
                except Exception as exc:
                    log.debug("[hub] affiliation enqueue skipped: %s", exc)
            store.schedule_save(self._hub_intel_state_path())
            self._hub_after_intel_report(is_new)
            self._hub_ingest_report_capture(rep, expected_room_id, is_new=is_new)

    def _hub_ingest_snapshot_intel(self, snap: dict[str, Any]) -> None:
        raw_intel = snap.get("recent_scout_intel")
        raw_eps = snap.get("recent_episodes")
        raw_reports = snap.get("recent_intel_reports")
        if not raw_intel and not raw_eps and not raw_reports:
            return
        store = self._hub_get_intel_reports_store()
        room = getattr(self, "_hub_room", None)
        if isinstance(room, dict) and room.get("room_id"):
            store.set_room_id(str(room["room_id"]))
        added_any = False
        if isinstance(raw_intel, (list, tuple)):
            for item in raw_intel:
                if isinstance(item, dict):
                    _rep, is_new = store.add_scout_intel(item)
                    if is_new:
                        added_any = True
        last: dict[str, dict[str, Any]] = {}
        first: dict[str, Any] = {}
        if isinstance(raw_eps, (list, tuple)):
            in_reports = {
                hub_protocol.sanitize_text(r["capture"].get("id"), 64)
                for r in (raw_reports if isinstance(raw_reports, (list, tuple)) else ())
                if isinstance(r, dict) and isinstance(r.get("capture"), dict)
            }
            stubs = [item for item in raw_eps if isinstance(item, dict)]
            # a capture sent twice is listed twice, its latest system last
            last = {hub_protocol.sanitize_text(it.get("id"), 64): it for it in stubs}
            for item in stubs:
                sid = hub_protocol.sanitize_text(item.get("id"), 64)
                first.setdefault(sid, item.get("system"))
                if not sid or last[sid] is item:
                    if (sid and self._hub_episode_row(store, sid) is None
                            and (sid in in_reports or self._hub_is_report_capture(store, sid))):
                        continue        # its report's row shows it
                    _rep, is_new = store.add_recent_episode_stub(item)
                    if is_new:
                        added_any = True
        if isinstance(raw_reports, (list, tuple)):
            refetch_counts = getattr(self, "_hub_intel_refetch_counts", None)
            if not isinstance(refetch_counts, dict):
                refetch_counts = {}
                self._hub_intel_refetch_counts = refetch_counts
            missing_rids: list[str] = []
            with_capture: list[Any] = []
            for item in raw_reports:
                if not isinstance(item, dict):
                    continue
                if self._hub_is_own_shared_report(item):
                    continue
                if item.get("compact"):
                    rid_cmp = str(item.get("report_id") or "").strip()
                    if (
                        rid_cmp
                        and not store.has_or_dismissed_report(rid_cmp)
                        and refetch_counts.get(rid_cmp, 0) < 3
                    ):
                        missing_rids.append(rid_cmp)
                    continue
                rep, is_new = store.add_intel_report(item)
                if rep is not None and rep.extra.get("capture"):
                    with_capture.append(rep)
                if is_new:
                    added_any = True
                    local_names = rep.extra.get("local_names") or [] if rep else []
                    if local_names:
                        try:
                            self._hub_ensure_intel_aff_resolver().enqueue(local_names)
                        except Exception:
                            pass
            # oldest first, and no more than the capture list can hold
            rid = str(room["room_id"]) if isinstance(room, dict) and room.get("room_id") else None
            for rep in sorted(with_capture, key=lambda r: r.ts)[-MAX_HUB_EPISODES:]:
                self._hub_ingest_report_capture(rep, rid)
            if missing_rids and isinstance(room, dict) and room.get("room_id"):
                self._hub_refetch_full_intel_snapshot(str(room["room_id"]), missing_rids)
        for sid, item in last.items():
            if sid:         # a correction sent while this PC was not connected
                self._hub_correct_capture_system(
                    sid, item.get("scout"), item.get("system"), count_unread=False,
                    first=first.get(sid))
        leftovers = getattr(self, "_hub_check_leftover_captures", None)
        if callable(leftovers):
            leftovers()
        if added_any:
            store.schedule_save(self._hub_intel_state_path())
            self._hub_after_intel_report(False)

    def _hub_refetch_full_intel_snapshot(self, room_id: str, missing_rids: list[str] | None = None) -> None:
        """AW8/AX10/SYS-1: fetch full snapshot when a compact stub is missing (max 3 tries/report)."""
        now_m = time.monotonic()
        if getattr(self, "_hub_intel_refetch_inflight", False):
            return
        last_at = float(getattr(self, "_hub_intel_refetch_at", 0.0) or 0.0)
        if last_at > 0.0 and (now_m - last_at) < 10.0:
            return
        refetch_counts = getattr(self, "_hub_intel_refetch_counts", None)
        if not isinstance(refetch_counts, dict):
            refetch_counts = {}
            self._hub_intel_refetch_counts = refetch_counts
        if missing_rids:
            for r_id in missing_rids:
                refetch_counts[r_id] = refetch_counts.get(r_id, 0) + 1
        self._hub_intel_refetch_at = now_m
        self._hub_intel_refetch_inflight = True
        tok_override = getattr(self, "_hub_room_token_override", "")

        def _work() -> None:
            try:
                full_snap = self._hub_client.get_snapshot(room_id, token_override=tok_override)
                if isinstance(full_snap, dict):
                    for rep in full_snap.get("recent_intel_reports") or ():
                        if isinstance(rep, dict) and not rep.get("compact"):
                            self._post_ui(self._hub_on_intel_report, rep, room_id)
            except Exception:
                log.debug("[hub] full intel snapshot refetch failed", exc_info=True)
            finally:
                self._hub_intel_refetch_inflight = False

        threading.Thread(target=_work, daemon=True, name="hub-intel-refetch").start()

    def _hub_on_scout_intel(
        self, item: dict[str, Any], expected_room_id: str | None = None
    ) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        if not isinstance(item, dict):
            return
        scout = hub_protocol.sanitize_text(item.get("scout"), 80) or "Scout"
        system = hub_protocol.sanitize_text(item.get("system"), 80)
        summary = hub_protocol.sanitize_text(item.get("summary"), 500)
        text = f"{system} {summary}".strip()
        if not text:
            return
        channel = f"HUB - {scout}"
        age_s = _parse_age_s(item.get("age_s")) or 0.0
        age_suffix = _fmt_intel_age(age_s)
        intel_text = text
        rec = getattr(self, "_hub_record_event_line", None)
        if callable(rec):
            rec(f"[scout_intel] {scout}: {text}{age_suffix}")
        elif self._hub_panel and self._hub_panel.exists():
            self._hub_panel.append_event_line(f"[scout_intel] {scout}: {text}{age_suffix}")
        try:
            store = self._hub_get_intel_reports_store()
            if expected_room_id:
                store.set_room_id(str(expected_room_id))
            _rep, is_new = store.add_scout_intel(item)
            self._hub_after_intel_report(is_new)
        except Exception as exc:
            log.warning("[hub] fleet intel report failed: %s", exc)
        ingest = getattr(self, "_intel_stream_ingest", None)
        if not callable(ingest):
            return
        try:
            from chat_monitor import ChatMessage
            # MAP-9: chat stream timestamps are naive UTC (EVE time), matching chat logs.
            msg_ts = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=age_s)
            msg = ChatMessage(
                timestamp=msg_ts,
                sender=scout,
                message=intel_text,
                channel=channel,
                raw_line=intel_text,
            )
            spans = ()
            report = None
            priority = False
            try:
                spans = intel_stream.annotate(intel_text)
            except Exception as exc:
                log.warning("[hub] scout intel annotate failed: %s", exc)
                spans = ()
            if age_s > 120.0:
                report = None
                priority = False
                spans = tuple(sp for sp in spans if getattr(sp, "kind", None) != "system")
            else:
                try:
                    import intel_monitor
                    import system_cache
                    report = intel_monitor.parse_intel_message(msg, system_cache.resolve_system_offline)
                except Exception as exc:
                    log.warning("[hub] scout intel parse failed: %s", exc)
                    report = None
            ingest(msg, spans, report, priority)
        except Exception as exc:
            log.warning("[hub] scout intel ingest failed: %s", exc)

    # -- shutdown -----------------------------------------------------------

    def _hub_shutdown(self) -> None:
        self._hub_on_fleet_ended_controls()
        fleet_view_wiring.shutdown(self)
        ls = getattr(self, "_links_sync", None)
        if ls is not None:
            ls.shutdown()
        self._hub_flush_episodes()
        self._hub_cancel_fleet_log_watch()
        self._hub_cancel_auto_retry()
        self._cofc_cancel_timer()
        self._hub_cancel_role_publish()
        self._hub_stop_calls_hotkeys()
        self._hub_cancel_call_queue_drain()
        self._hub_close_calls_dialogs()
        self._hub_close_fc_keys_dialog()
        self._hub_me_info = None
        self._member_cancel_tick()
        dlg = getattr(self, "_member_choose_dlg", None)
        if dlg is not None:
            try:
                dlg.destroy()
            except Exception:
                pass
            self._member_choose_dlg = None
        rdlg = getattr(self, "_member_roles_dlg", None)
        if rdlg is not None:
            try:
                rdlg.destroy()
            except Exception:
                pass
            self._member_roles_dlg = None
        for toast in list(getattr(self, "_member_active_toasts", ()) or ()):
            try:
                toast.dismiss()
            except Exception:
                pass
        ml = getattr(self, "_member_link", None)
        if ml is not None:
            try:
                ml.stop(timeout=1.0)
            except Exception:
                pass
        stop_gl = getattr(self, "_preview_stop_gamelog", None)
        if callable(stop_gl):
            try:
                stop_gl(force=True)
            except Exception:
                pass
        resolver = getattr(self, "_hub_intel_aff_resolver", None)
        if resolver is not None:
            try:
                resolver.stop()
            except Exception:
                pass
        store = getattr(self, "_hub_intel_reports_store", None)
        if store is not None:
            try:
                store.flush_save(self._hub_intel_state_path())
            except Exception:
                pass
        tab_host = getattr(self, "_hub_tab_host", None)
        if tab_host is not None:
            try:
                tab_host.shutdown()
            except Exception:
                pass
        try:
            self._hub_client.close()
        except Exception:
            pass
