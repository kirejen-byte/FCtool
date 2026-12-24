"""FCTool FC-side Hub integration mixin (``HubWiringMixin``).

Inherited by ``FCToolGUI`` as its 6th base class. Never imports ``fc_gui``.
Follows ``overview_scan_wiring.py``'s config rule: ``config["hub"]`` is NOT
seeded into ``default_config.DEFAULT_CONFIG`` (whose top-level key set is
pinned by release gates); it is read through ``self.config`` per call and
normalized per key here.
"""
from __future__ import annotations

import hashlib
import logging
import math
import os
import queue
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import Any

import app_path
import dpapi_helper
import hub_client
import hub_protocol
import hub_toasts
import intel_episodes as ie
import intel_stream
from ui_theme import FG_ACCENT, FG_DIM, FG_GREEN, FG_ORANGE, FG_RED, FG_YELLOW

log = logging.getLogger(__name__)

CONFIG_KEY = "hub"
HUB_EPISODES_FILE = "hub_episodes.json"
MAX_HUB_EPISODES = 15
_MAX_SAVED_FC_CODES = 25
_NON_BOSS_ROSTER_MSG = (
    "Only the fleet boss can send the fleet list. "
    "Take boss, or ask the boss to run FCTool."
)
_BOSS_HANDOFF_ROSTER_MSG = "Taking over the fleet list, about 1 minute."
_MOTD_EMBED_INTERVAL_S = 60.0
_MOTD_TAG_RE = re.compile(r"<[^>]*>")
_MOTD_BR_SPLIT_RE = re.compile(r"(<br\s*/?>)", re.IGNORECASE)
_CROCKFORD_BODY = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
_TRAILING_COLOR_CLOSE_RE = re.compile(r"(</color>)(\s*)$", re.IGNORECASE)


def _is_standalone_member_code(text: str, prefix: str = "MC") -> bool:
    """Return True iff *text* is solely a member code matching ``prefix`` or ``MC``."""
    clean = str(text or "").strip().upper()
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
_HUB_INIT_LOCK = threading.Lock()
DEFAULTS: dict[str, Any] = {
    "url": "",
    "fc_api_key": "",
    "motd_prefix": "MC",
    "auto_create_room": True,
    "auto_embed_motd": True,
    "toasts_enabled": False,
}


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


def _hub_episode_from_wire(ep_data: dict[str, Any]) -> ie.Episode:
    """Convert a wire ``scout_episode`` dict into an ``intel_episodes.Episode``."""
    scout = hub_protocol.sanitize_text(ep_data.get("scout"), 80) or "Scout"
    orig_source = hub_protocol.sanitize_text(ep_data.get("source"), 80)
    system = hub_protocol.sanitize_text(ep_data.get("system"), 80)
    source_parts = [f"[HUB] {scout}"]
    if orig_source:
        source_parts.append(orig_source)
    if system:
        source_parts.append(system)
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
                # R12: Never trust a scout-claimed standing from the wire.
                standing="",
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
        source=" - ".join(source_parts),
        captures=captures,
        pilots=pilots,
        unnamed=unnamed,
        status="ready",
        note=note,
    )


class HubWiringMixin:
    """FC-side FCToolHub integration attached to ``FCToolGUI``."""

    # Class-level defaults so bare instances (without _hub_init()) never raise AttributeError.
    _hub_ep_lock: threading.Lock | None = None
    _hub_known_ep_ids: set[str] | None = None
    _hub_episode_store: ie.EpisodeStore | None = None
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
        if not room or room.get("is_cofc_secret", False):
            return
        if getattr(self, "_hub_roster_sync_pending_motd", False):
            self._hub_set_badge("HUB: WAIT ROSTER", FG_ORANGE)
            panel = getattr(self, "_hub_panel", None)
            if panel is not None and panel.exists():
                panel.set_message(_NON_BOSS_ROSTER_MSG, FG_ORANGE)

    def _hub_init(self) -> None:
        self._hub_client = hub_client.HubClient()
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
        self._hub_bind_forbidden_room_id: str = ""
        self._hub_manual_open_inflight: bool = False
        self._hub_roster_forbidden_room_id: str = ""
        self._hub_roster_retry_after: float = 0.0
        self._hub_last_roster_fleet_id: int | None = None
        self._hub_last_enriched_members: list[dict[str, Any]] = []
        self._hub_enrich_q: queue.Queue = queue.Queue(maxsize=32)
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
        if isinstance(getattr(self, "config", None), dict):
            self._hub_ensure_key_encrypted()

    def _hub_notify_key_unreadable(self) -> None:
        self._hub_set_badge("HUB: KEY", FG_ORANGE)
        panel = getattr(self, "_hub_panel", None)
        if panel is not None and panel.exists():
            panel.set_message("Enter your hub key again on this PC.", FG_ORANGE)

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

    def _hub_cfg(self, create: bool = False) -> dict[str, Any]:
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
                if not ok:
                    if not getattr(self, "_hub_key_unreadable", False):
                        self._hub_key_unreadable = True
                        log.warning("[hub] stored hub key could not be decrypted on this PC")
                        self._hub_notify_key_unreadable()
                else:
                    self._hub_key_unreadable = False
            return out
        for k, v in DEFAULTS.items():
            cfg.setdefault(k, v)
        return cfg

    def _hub_restore_normal_badge(self) -> None:
        if getattr(self, "_hub_key_unreadable", False):
            self._hub_set_badge("HUB: KEY", FG_ORANGE)
        elif getattr(self, "_hub_auth_failed", False):
            self._hub_set_badge("HUB: KEY", FG_RED)
        elif not getattr(self, "_hub_room", None):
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
                self._hub_set_badge("HUB: WAIT ROSTER", FG_ORANGE)
            else:
                code = str(self._hub_room.get("member_code") or "")
                self._hub_set_badge(f"HUB: {code}" if code else "HUB: ON", FG_GREEN)

    def _hub_save_cfg(self, values: dict[str, Any]) -> None:
        cfg = self._hub_cfg(create=True)
        old_url = str(cfg.get("url") or "").strip()
        old_stored = str(cfg.get("fc_api_key") or "").strip()
        old_key, old_ok = dpapi_helper.unprotect_secret_checked(old_stored)
        old_key = old_key.strip()
        for k in DEFAULTS:
            if k == "fc_api_key":
                continue
            if k in values:
                cfg[k] = values[k]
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
        self._hub_toasts.set_enabled(bool(cfg.get("toasts_enabled", False)))
        self._hub_client.configure(new_url, raw_key)
        try:
            self._save_config()
        except Exception:
            log.warning("[hub] config save failed", exc_info=True)
        if preserve_unreadable:
            self._hub_notify_key_unreadable()
        elif self._hub_auth_failed:
            self._hub_set_badge("HUB: KEY", FG_RED)
        elif self._hub_room:
            if new_url.rstrip("/") != old_url.rstrip("/"):
                self._hub_detach_room(mark_ended=False)
            elif creds_changed:
                rid = str(self._hub_room["room_id"])
                is_cofc = bool(self._hub_room.get("is_cofc_secret"))
                tok = self._hub_room_token_override if is_cofc else raw_key
                self._hub_state = "connecting"
                self._hub_set_badge("HUB: ...", FG_YELLOW)
                self._hub_start_room_stream(rid, tok)
            else:
                self._hub_restore_normal_badge()
        else:
            if creds_changed and self._hub_last_roster_fleet_id is not None:
                self._hub_auto_retry_after = 0.0
                self._hub_auto_retry_fleet_id = None
            self._hub_set_badge("HUB: --", FG_DIM)
        self._hub_refresh_motd_preview()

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

    def _hub_motd_code(self) -> str:
        """Discreet member code to append to MOTD, or ``""``."""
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
            if hasattr(self, "_last_polled_fleet_id"):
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
            cfg = self._hub_cfg(create=False)
            should_show = bool(self._hub_room) or bool(str(cfg.get("url") or "").strip())
            if should_show:
                lbl.configure(text=text, fg=color)
                if not lbl.winfo_manager():
                    import tkinter as tk
                    clock = getattr(self, "_eve_clock", None)
                    if clock is not None and clock.master == lbl.master and clock.winfo_manager() == "pack":
                        lbl.pack(side=tk.RIGHT, padx=(8, 4), after=clock)
                    else:
                        lbl.pack(side=tk.RIGHT, padx=(8, 4))
            else:
                if lbl.winfo_manager():
                    lbl.pack_forget()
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
        cfg = self._hub_cfg(create=False)
        if not cfg.get("auto_embed_motd", True):
            return
        if not getattr(self, "_hub_roster_synced_once", False):
            return
        code = self._hub_motd_code()
        if not code:
            return
        room = getattr(self, "_hub_room", None)
        if not room or room.get("is_cofc_secret", False):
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
        sel_fn = getattr(self, "_motd_selected_fc_auth", None)
        auth = (sel_fn() if callable(sel_fn) else None) or getattr(self, "esi_auth", None)
        if auth is None or not getattr(auth, "is_authenticated", False):
            return
        get_fleet_fn = getattr(auth, "get_fleet", None)
        if not callable(get_fleet_fn):
            return

        rid = str(room.get("room_id") or "")
        prefix = str(cfg.get("motd_prefix") or "MC")
        self._hub_motd_embed_inflight = True
        self._hub_motd_embed_next_at = now + _MOTD_EMBED_INTERVAL_S
        self._hub_motd_embed_last_code = code

        def _report_err(_rid: str, msg: str) -> None:
            if not self._hub_matches_room(_rid):
                return
            panel = getattr(self, "_hub_panel", None)
            if panel is not None and panel.exists():
                panel.set_message(msg, FG_ORANGE)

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
                    return
                if self._hub_motd_embed_busy(include_self=False):
                    return
                if not self._hub_matches_room(rid) or self._hub_motd_code() != code:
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

    def _hub_open_panel(self) -> None:
        from hub_telemetry_panel import HubPanelCallbacks, HubTelemetryPanel
        panel = getattr(self, "_hub_panel", None)
        if panel is not None and panel.exists():
            panel.bring_to_front()
            return

        def _copy(text: str) -> None:
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(text)
                self.root.update()
            except Exception:
                pass

        cbs = HubPanelCallbacks(
            get_cfg=lambda: dict(self._hub_cfg()),
            save_cfg=self._hub_save_cfg,
            start_room=lambda rid, tok: self._hub_start_or_join_room(
                eve_fleet_id=getattr(self, "_last_polled_fleet_id", None),
                room_id=rid,
                token_override=tok,
                _auto_created=False,
            ),
            close_room=self._hub_close_room,
            set_tidi=self._hub_set_tidi,
            toggle_mute=self._hub_toggle_mute,
            copy_text=_copy,
            on_close=lambda: setattr(self, "_hub_panel", None),
            get_toast_rule_count=lambda: len(self._hub_toasts.list_rules()),
            release_conflicts=self._hub_release_conflicts,
            release_single_pilot=self._hub_release_single_pilot,
            rotate_secret=self._hub_rotate_secret,
            leave_room=self._hub_leave_room,
        )
        self._hub_panel = HubTelemetryPanel(self.root, cbs)
        if self._hub_room:
            self._hub_panel.update_room_meta(self._hub_room, self._hub_state)
        cynos = getattr(self, "_hub_active_cynos", None)
        if isinstance(cynos, dict):
            now_m = time.monotonic()
            for key, info in list(cynos.items()):
                if (now_m - float(info["lit_mono"])) >= 600.0:
                    del cynos[key]
                else:
                    self._hub_panel.set_cyno_active(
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
            self._hub_panel.update_snapshot(self._hub_latest_snapshot)
        if getattr(self, "_hub_key_unreadable", False):
            self._hub_panel.set_message("Enter your hub key again on this PC.", FG_ORANGE)
        elif getattr(self, "_hub_roster_sync_pending_motd", False):
            self._hub_panel.set_message(self._hub_pending_roster_message(), FG_ORANGE)
        elif not self._hub_room and getattr(self, "_hub_closed_notice", ""):
            self._hub_panel.set_message(self._hub_closed_notice, FG_ORANGE)
        elif not self._hub_room and getattr(self, "_hub_last_error_msg", ""):
            self._hub_panel.set_message(
                self._hub_last_error_msg,
                getattr(self, "_hub_last_error_color", FG_RED) or FG_RED,
            )
        elif not self._hub_room and getattr(self, "_hub_auth_failed", False):
            self._hub_panel.set_message("Your hub key was refused. Check Settings.", FG_RED)

    # -- room lifecycle -----------------------------------------------------

    def _hub_start_or_join_room(
        self,
        eve_fleet_id: int | None = None,
        room_id: str = "",
        token_override: str = "",
        _auto_created: bool = False,
    ) -> None:
        if not _auto_created and not room_id:
            if getattr(self, "_hub_manual_open_inflight", False):
                return
            if (
                eve_fleet_id is None
                and self._hub_room
                and self._hub_room.get("eve_fleet_id") is None
                and not self._hub_room.get("is_cofc_secret", False)
            ):
                code = str(self._hub_room.get("member_code") or "")
                if self._hub_panel and self._hub_panel.exists():
                    self._hub_panel.set_message(f"Room already open ({code}).", FG_ORANGE)
                return
        if not _auto_created:
            self._hub_closed_notice = ""
            self._hub_closed_notice_fleet_id = None
            self._hub_auto_retry_fleet_id = None
            self._hub_left_fleet_id_set().clear()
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
                self._hub_set_badge("HUB: NO CFG", FG_ORANGE)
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
        auth = getattr(self, "esi_auth", None)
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
                        "is_cofc_secret": using_room_secret,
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
                        "is_cofc_secret": False,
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
        self._hub_client.start_stream(
            rid,
            token_override=token,
            on_snapshot=lambda s, _rid=rid: self._post_ui(self._hub_apply_snapshot, s, _rid),
            on_scout_intel=lambda i, _rid=rid: self._post_ui(self._hub_on_scout_intel, i, _rid),
            on_scout_episode=lambda e, _rid=rid: self._hub_on_scout_episode(e, _rid),
            on_discrete_event=lambda ev, _rid=rid: self._post_ui(self._hub_on_discrete_event, ev, _rid),
            on_room_closed=lambda c, _rid=rid: self._post_ui(self._hub_on_room_closed, c, _rid),
            on_secret_rotated=lambda d, _rid=rid: self._post_ui(self._hub_on_secret_rotated, d, _rid),
            on_state=lambda st, _rid=rid: self._post_ui(self._hub_on_stream_state, st, _rid),
        )

    def _hub_room_ready(
        self, meta: dict[str, Any], initial_snap: dict[str, Any] | None, token: str
    ) -> None:
        self._hub_auto_inflight = False
        if not meta.get("_auto_created") and not meta.get("is_cofc_secret"):
            self._hub_manual_open_inflight = False
        self._hub_auto_retry_after = 0.0
        self._hub_auto_retry_fleet_id = None

        # R6: If an auto-created room returns after the fleet changed or ended,
        # detach cleanly instead of attaching the stale room.
        if meta.get("_auto_created") and meta.get("eve_fleet_id") is not None:
            if hasattr(self, "_last_polled_fleet_id"):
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
                    cur_fleet is not None
                    and cfg.get("auto_create_room", True)
                    and int(cur_fleet) not in closed
                ):
                    self._hub_auto_inflight = True
                    self._hub_start_or_join_room(eve_fleet_id=int(cur_fleet), _auto_created=True)
                return

        rid = str(meta["room_id"])
        is_cofc = bool(meta.get("is_cofc_secret"))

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
        elif isinstance(meta.get("is_owner"), bool):
            pass
        elif owner_id and self._hub_my_fc_id:
            meta["is_owner"] = (self._hub_my_fc_id == owner_id)
        else:
            meta["is_owner"] = False

        prev_room = getattr(self, "_hub_room", None)
        old_rid = str(prev_room.get("room_id") or "") if isinstance(prev_room, dict) else ""
        self._hub_auth_failed = False
        self._hub_last_error_msg = ""
        self._hub_last_error_color = FG_DIM
        self._hub_closed_notice = ""
        self._hub_closed_notice_fleet_id = None
        self._hub_room = meta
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
            self._hub_set_badge("HUB: WAIT ROSTER", FG_ORANGE)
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
        if not room or room.get("is_cofc_secret"):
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
            msg = "This fleet's room was closed. Click Start / Join Room to open a new one."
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
                self._hub_set_badge("HUB: KEY", FG_ORANGE)
            elif getattr(self, "_hub_auth_failed", False):
                self._hub_set_badge("HUB: KEY", FG_RED)
            else:
                self._hub_set_badge("HUB: --", FG_DIM)
            return
        self._hub_auto_retry_after = time.monotonic() + 30.0
        self._hub_auto_retry_fleet_id = None
        if is_auth:
            self._hub_last_error_msg = "Your hub key was refused. Check Settings."
            self._hub_last_error_color = FG_RED
            self._hub_set_badge("HUB: KEY", FG_RED)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message("Your hub key was refused. Check Settings.", FG_RED)
            self._hub_auth_failed = True
            self._hub_refresh_motd_preview()
            log.warning("[hub] room auth failed (%s): %s", status, message)
            return
        self._hub_last_error_msg = str(message or "")
        self._hub_last_error_color = FG_RED
        log.warning("[hub] room operation failed: %s", message)
        self._hub_set_badge("HUB: ERR", FG_RED)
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
        self._hub_client.stop_stream()
        self._hub_auto_fleet_id = None
        self._hub_roster_synced_once = False
        self._hub_roster_sync_pending_motd = False
        self._hub_roster_forbidden_room_id = ""
        self._hub_roster_retry_after = 0.0
        self._hub_pending_bind_fleet_id = None
        self._hub_bind_forbidden_room_id = ""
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
        self._hub_detach_room(mark_ended=False, reason_state="left")
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.set_message(
                "You left this room. Click Start / Join Room to return.",
                FG_ORANGE,
            )

    def _hub_close_room(self, *, from_disband: bool = False) -> None:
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
                pass
        self._hub_client.stop_stream()
        self._hub_auto_fleet_id = None
        self._hub_clear_room_state(rid)

    def _hub_close_failed(self, rid: str, message: str) -> None:
        if not self._hub_matches_room(rid):
            return
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.set_message(message, FG_ORANGE)

    def _hub_rotate_secret(self) -> None:
        room = self._hub_room
        if not room or room.get("is_cofc_secret"):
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
        self._hub_active_cynos = {}
        self._hub_room = None
        self._hub_room_token_override = ""
        self._hub_latest_snapshot = None
        self._hub_snapshot_at = None
        self._hub_state = "idle"
        self._hub_last_error_msg = ""
        self._hub_last_error_color = FG_DIM
        self._hub_set_badge("HUB: --", FG_DIM)
        if self._hub_panel and self._hub_panel.exists():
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
        threading.Thread(
            target=lambda: self._safe_rest(
                self._hub_client.set_muted, rid, pilot, muted, token_override=tok_override
            ),
            daemon=True, name="hub-mute",
        ).start()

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

    def _hub_on_stream_state(self, state: str, expected_room_id: str | None = None) -> None:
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
        elif state == "auth_error":
            self._hub_active_cynos = {}
            if bool(room.get("is_cofc_secret")):
                self._hub_last_error_msg = "Ask your FC for the new code."
                self._hub_last_error_color = FG_RED
                self._hub_set_badge("HUB: KEY", FG_RED)
                if self._hub_panel and self._hub_panel.exists():
                    self._hub_panel.set_message("Ask your FC for the new code.", FG_RED)
            else:
                self._hub_auth_failed = True
                self._hub_last_error_msg = "Your hub key was refused. Check Settings."
                self._hub_last_error_color = FG_RED
                self._hub_refresh_motd_preview()
                self._hub_set_badge("HUB: KEY", FG_RED)
                if self._hub_panel and self._hub_panel.exists():
                    self._hub_panel.set_message("Your hub key was refused. Check Settings.", FG_RED)
        elif state == "not_found":
            fid = room.get("eve_fleet_id")
            if fid is None:
                fid = self._hub_last_roster_fleet_id
            is_cofc = bool(room.get("is_cofc_secret"))
            self._hub_detach_room(mark_ended=False)
            cfg = self._hub_cfg()
            closed, _disbanded, _suppressed = self._hub_fleet_id_sets()
            try:
                fleet_closed = fid is not None and int(fid) in closed
            except (TypeError, ValueError):
                fleet_closed = False
            if (
                not is_cofc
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
                self._hub_start_or_join_room(eve_fleet_id=fid, _auto_created=True)
            else:
                self._hub_auto_retry_after = max(
                    self._hub_auto_retry_after, self._hub_recreate_after
                )
                self._hub_set_badge("HUB: --", FG_DIM)
            return
        elif state == "unconfigured":
            self._hub_set_badge("HUB: NO CFG", FG_ORANGE)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message("Set Hub URL and Org FC Key first.", FG_ORANGE)
        elif state == "error":
            self._hub_last_error_msg = "Hub connection error. Check Settings or network."
            self._hub_last_error_color = FG_RED
            self._hub_set_badge("HUB: ERR", FG_RED)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message("Hub connection error. Check Settings or network.", FG_RED)
        elif state == "closed":
            self._hub_auto_fleet_id = None
            self._hub_clear_room_state(expected_room_id)
            return
        elif state in ("connecting", "reconnecting"):
            self._hub_set_badge("HUB: ...", FG_YELLOW)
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
        self._hub_snapshot_at = time.monotonic()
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
        # Toast plumbing ONLY (empty rule registry by default).
        self._hub_toasts.evaluate(snap)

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
        if self._hub_panel and self._hub_panel.exists():
            line = f"[{kind}] {pilot}"
            if sys_name:
                line += f" ({sys_name})"
            if detail:
                line += f" - {detail}"
            self._hub_panel.append_event_line(line)
        self._hub_toasts.evaluate(self._hub_latest_snapshot, ev)

    def _hub_on_room_closed(self, payload: dict[str, Any], expected_room_id: str | None = None) -> None:
        closed_rid = payload.get("room_id") if isinstance(payload, dict) else None
        target_rid = expected_room_id or (str(closed_rid) if closed_rid else None)
        if not self._hub_matches_room(target_rid):
            return
        reason = str((payload or {}).get("reason") or "").strip() if isinstance(payload, dict) else ""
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
                self._hub_closed_notice = (
                    "This fleet's room was closed. Click Start / Join Room to open a new one."
                )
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
        self._hub_clear_room_state(target_rid)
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
        self._hub_roster_inflight = True

        def _clear_roster_backoff(_rid: str = rid) -> None:
            if self._hub_matches_room(_rid):
                self._hub_roster_retry_after = 0.0
                self._hub_roster_forbidden_room_id = ""

        def _sync() -> None:
            ok = False
            got_403 = False
            try:
                self._hub_client.sync_roster(
                    rid, members_payload, doctrine_name=doctrine_name, eve_fleet_id=fid_param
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
        else:
            self._hub_set_badge("HUB: WAIT ROSTER", FG_ORANGE)
            if self._hub_panel and self._hub_panel.exists():
                msg = self._hub_pending_roster_message(forbidden=forbidden)
                self._hub_panel.set_message(msg, FG_ORANGE)
            log.warning("[hub] initial roster sync failed; keeping MOTD code withheld until retry succeeds")

    def _hub_on_fleet_roster(self, fleet_id: int | None, enriched_members: list[dict[str, Any]]) -> None:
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
            and not room.get("is_cofc_secret", False)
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
                    self._hub_detach_room(mark_ended=False)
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
            self._hub_start_or_join_room(eve_fleet_id=fleet_id, _auto_created=True)
            return

        room = self._hub_room
        if not room:
            return
        if room.get("is_cofc_secret", False):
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
            self._hub_start_or_join_room(eve_fleet_id=fleet_id, _auto_created=was_auto)

    def _hub_on_fleet_ended(self) -> None:
        # T20 / U17 / V1: Keep unbound manual rooms and co-FC rooms open.
        room = getattr(self, "_hub_room", None)
        if room is not None and (
            room.get("eve_fleet_id") is None
            or room.get("is_cofc_secret", False)
            or (room.get("_joined_by_room_id", False) and not room.get("is_owner", False))
        ):
            return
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
        return True

    def _hub_rename_episode(self, ep_id: str, note: str) -> bool:
        with self._hub_get_ep_lock():
            store = self._hub_ensure_episode_store_locked()
            ep = store.get(ep_id)
            if ep is None:
                return False
            ep.note = str(note or "")
            store.save()
        return True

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

    def _hub_enrich_worker_loop(self) -> None:
        while True:
            item = self._hub_enrich_q.get()
            if item is None:
                return
            ep, expected_room_id, auth = item
            try:
                from overview_scan_wiring import resolve_names
                from standings_cache import is_friendly
                friendly_ids = set(getattr(getattr(self, "_standings_cache", None),
                                           "friendly_ids", ()) or ())
                own_fn = getattr(self, "_own_character_ids", None)
                own_ids = set(own_fn() or ()) if callable(own_fn) else set()
                names = [p.name for p in ep.pilots if p.name]
                buckets, canonical, ids, _suspect, _affs = resolve_names(
                    names, auth, friendly_ids, own_ids, is_friendly
                )
                for p in ep.pilots:
                    if not p.name:
                        continue
                    orig_name = p.name
                    if orig_name in canonical:
                        p.name = canonical[orig_name]
                    if not p.standing and orig_name in buckets:
                        b = buckets[orig_name]
                        p.standing = "friendly" if b == "friendly" else (
                            "hostile" if b == "enemies" else "unresolved"
                        )
                    if p.char_id <= 0 and orig_name in ids:
                        p.char_id = int(ids[orig_name])
            except Exception as exc:
                log.warning("[hub] FC-side episode enrichment skipped: %s", exc)
            finally:
                self._post_ui(self._hub_commit_scout_episode, ep, expected_room_id)

    def _hub_on_scout_episode(
        self, ep_data: dict[str, Any], expected_room_id: str | None = None
    ) -> None:
        """Called on SSE worker thread. Offloads FC-side ESI standings
        resolution to a single bounded daemon worker queue (R30)."""
        if not self._hub_matches_room(expected_room_id):
            return
        if not isinstance(ep_data, dict):
            return
        ep_id = hub_protocol.sanitize_text(ep_data.get("id"), 64)
        if ep_id:
            with self._hub_get_ep_lock():
                self._hub_ensure_episode_store_locked()
                assert self._hub_seen_episode_ids is not None
                assert self._hub_known_ep_ids is not None
                if ep_id in self._hub_seen_episode_ids or ep_id in self._hub_known_ep_ids:
                    self._hub_seen_episode_ids[ep_id] = None
                    return
                self._hub_seen_episode_ids[ep_id] = None
                while len(self._hub_seen_episode_ids) > 200:
                    self._hub_seen_episode_ids.popitem(last=False)

        ep = _hub_episode_from_wire(ep_data)
        # R12: Always clear scout-supplied standing before FC-side enrichment.
        for p in ep.pilots:
            p.standing = ""

        needs_resolve = any(p.name for p in ep.pilots)
        auth_fn = getattr(self, "_active_auth_for_intel", None)
        auth = auth_fn() if (needs_resolve and callable(auth_fn)) else None
        if needs_resolve and auth is not None:
            self._hub_ensure_enrich_worker()
            try:
                self._hub_enrich_q.put_nowait((ep, expected_room_id, auth))
            except queue.Full:
                log.warning("[hub] enrichment queue full; committing episode without ESI lookup")
                self._post_ui(self._hub_commit_scout_episode, ep, expected_room_id)
            return

        self._post_ui(self._hub_commit_scout_episode, ep, expected_room_id)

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
        with self._hub_get_ep_lock():
            store = self._hub_ensure_episode_store_locked()
            assert self._hub_known_ep_ids is not None
            if ep.id and str(ep.id) in self._hub_known_ep_ids:
                return
            store.add(ep)
            if ep.id:
                self._hub_known_ep_ids.add(str(ep.id))
            store.save()
        render_fn = getattr(self, "_intelflow_render", None)
        if callable(render_fn):
            render_fn()
        set_st = getattr(self, "_intelflow_set_status", None)
        if callable(set_st):
            set_st(f"Scout capture received: {len(ep.hostiles())} hostile(s).", FG_ACCENT)
        if self._hub_panel and self._hub_panel.exists():
            ev_line = f"[scout_episode] {ep.source} -> {len(ep.hostiles())} hostile(s)"
            age_suffix = _fmt_intel_age(max(0.0, time.time() - float(ep.created)))
            if age_suffix:
                ev_line += age_suffix
            self._hub_panel.append_event_line(ev_line)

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
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.append_event_line(f"[scout_intel] {scout}: {text}{age_suffix}")
        ingest = getattr(self, "_intel_stream_ingest", None)
        if not callable(ingest):
            return
        try:
            from chat_monitor import ChatMessage
            msg_ts = datetime.now() - timedelta(seconds=age_s)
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
                    import system_coords
                    report = intel_monitor.parse_intel_message(msg, system_coords.resolve_name)
                except Exception as exc:
                    log.warning("[hub] scout intel parse failed: %s", exc)
                    report = None
            ingest(msg, spans, report, priority)
        except Exception as exc:
            log.warning("[hub] scout intel ingest failed: %s", exc)

    # -- shutdown -----------------------------------------------------------

    def _hub_shutdown(self) -> None:
        try:
            self._hub_client.close()
        except Exception:
            pass
