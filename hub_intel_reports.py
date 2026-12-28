"""Fleet intel reports store and Intelligence-tab panel (FCTool only).

Shows quick scout reports, paste summaries, and overview captures received from
FCPilot right at the top of the Intelligence tab without needing Intelligence
Fusion or the Intel tile enabled. Built with clean extension hooks
(``toolbar_frame``, ``detail_frame``, ``store``) so Step 4 intel reports can
extend the same block.

FCPilot must NEVER import this module.
"""
from __future__ import annotations

import json
import math
import os
import queue
import re
import threading
import time
import tkinter as tk
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from tkinter import ttk
from typing import Any, Callable

import app_io
import type_catalog

from ui_theme import (
    BG_DARK,
    BG_ENTRY,
    BG_PANEL,
    BORDER_COLOR,
    FG_ACCENT,
    FG_DIM,
    FG_GREEN,
    FG_ORANGE,
    FG_TEXT,
    FG_WHITE,
)

MAX_REPORTS = 50
MAX_PERSISTED_REPORTS = 200
TTL_SECONDS = 1800.0
PERSIST_TTL_SECONDS = 86_400.0
CONFIRM_WINDOW_S = 180.0
PART_AGE_SPLIT_S = 180.0
HEADLINE_PART_MAX_AGE_S = 1800.0
AFF_CACHE_TTL_S = 86_400.0
AFF_BREAKER_THRESHOLD = 3
AFF_BREAKER_COOLDOWN_S = 60.0
AFF_BATCH_SIZE = 500
LIST_PREVIEW_MAX_LEN = 120
REFRESH_COALESCE_MS = 80
AGE_REFRESH_MS = 15_000
DETAIL_MAX_LEN = 4000
CAPTURE_SETTLE_S = 30.0      # a capture this fresh may still be having its names checked

_CTRL_SINGLE_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+")
_CTRL_MULTI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+")
_WS_RE = re.compile(r"\s+")


def sanitize_single_line(raw: Any, max_len: int = LIST_PREVIEW_MAX_LEN) -> str:
    """Strip control/BiDi chars, collapse line breaks, and elide long text."""
    text = _CTRL_SINGLE_RE.sub(" ", str(raw or ""))
    text = _WS_RE.sub(" ", text).strip()
    if max_len > 1 and len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def sanitize_plain_text(raw: Any, max_len: int = 2000) -> str:
    """Plain text preserving newlines (for the detail view and Copy)."""
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _CTRL_MULTI_RE.sub("", text).strip()
    if max_len > 1 and len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def format_age(ts: float, now: float) -> str:
    """Human compact age like ``<1 m``, ``4 m``, or ``2 h``."""
    age = max(0.0, float(now) - float(ts))
    if age < 60.0:
        return "<1 m"
    if age < 3600.0:
        return f"{int(age // 60)} m"
    return f"{int(age // 3600)} h"


def _effective_now(merged_sys: dict[str, Any], now: float | None) -> float:
    if now is not None:
        return float(now)
    if "ts" in merged_sys and "age_s" in merged_sys:
        try:
            return float(merged_sys["ts"]) + float(merged_sys["age_s"])
        except (TypeError, ValueError):
            pass
    return time.time()


def _parts_split_ages(merged_sys: dict[str, Any]) -> bool:
    try:
        ages = [
            float(merged_sys[k]) for k in ("local_ts", "dscan_ts", "capture_ts")
            if merged_sys.get(k) is not None
        ]
    except (TypeError, ValueError):
        return False
    return len(ages) > 1 and max(ages) - min(ages) > PART_AGE_SPLIT_S


def _format_hover_part_age(ts: float, now: float) -> str:
    age_s = max(0.0, float(now) - float(ts))
    if age_s < 60.0:
        return "<1 min ago"
    if age_s < 3600.0:
        return f"{int(age_s // 60)} min ago"
    return f"{int(age_s // 3600)} h ago"


def _parse_age_s(item: dict[str, Any]) -> float:
    """Return finite non-negative ``age_s`` (defaults to ``0.0`` when absent).

    NOTE: Never treat ``item["ts"]`` as wall-clock time — FCToolHub emits
    ``time.monotonic()`` there. Use ``ts`` strictly as an opaque dedup key.
    """
    raw_age = item.get("age_s")
    if raw_age is not None and not isinstance(raw_age, bool):
        try:
            val = float(raw_age)
            if math.isfinite(val) and val >= 0.0:
                return val
        except (TypeError, ValueError):
            pass
    return 0.0


def _raw_ts_key(item: dict[str, Any]) -> Any:
    raw_ts = item.get("ts")
    if raw_ts is not None and not isinstance(raw_ts, bool):
        try:
            val = float(raw_ts)
            if math.isfinite(val):
                return round(val, 3)
        except (TypeError, ValueError):
            pass
    return "no_ts"


@dataclass
class FleetIntelReport:
    key: tuple[Any, ...]
    ts: float
    scout: str
    system: str
    summary: str
    kind: str = "chat"
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def preview_text(self, max_len: int = LIST_PREVIEW_MAX_LEN) -> str:
        return sanitize_single_line(self.summary, max_len)

    def full_text(self) -> str:
        return self.detail if self.detail else self.summary


class FleetIntelReportStore:
    """Thread-safe bounded in-memory store (max 50, 30 min TTL, deduplicated)."""

    def __init__(self, *, max_reports: int = MAX_REPORTS, ttl_s: float = TTL_SECONDS) -> None:
        self._lock = threading.Lock()
        self._max_reports = max(1, int(max_reports))
        self._ttl_s = max(1.0, float(ttl_s))
        self._by_key: dict[tuple[Any, ...], FleetIntelReport] = {}
        self._seen_keys: set[tuple[Any, ...]] = set()
        self._affiliations: dict[str, dict[str, Any]] = {}
        self._room_id: str = ""
        self._rev: int = 0
        self._aff_rev: int = 0
        self._sys_cache: dict[tuple[str, float | None], tuple[tuple[Any, ...], dict[str, Any]]] = {}
        self._sys_local_names_cf: dict[str, set[str]] = {}
        self._chat_by_sys: dict[str, dict[str, Any]] = {}
        self._save_lock = threading.Lock()
        self._save_timer: threading.Timer | None = None
        self._save_path: str = ""
        # Injected by the panel: capture id -> intel_episodes.Episode (names checked
        # with EVE) or None. Called without holding ``_lock``.
        self.episode_fn: Callable[[str], Any] | None = None

    def episode(self, ep_id: str) -> Any:
        """The name-checked capture behind ``ep_id``, or None when it is not here."""
        fn = self.episode_fn
        if not ep_id or not callable(fn):
            return None
        try:
            return fn(ep_id)
        except Exception:
            return None

    def set_room_id(self, room_id: str) -> None:
        """Reset legacy room-scoped reports on room switch, preserving 24h structured reports."""
        rid = str(room_id or "").strip()
        with self._lock:
            if rid and rid != self._room_id:
                self._room_id = rid
                legacy_keys = [k for k, r in self._by_key.items() if r.kind != "intel_report"]
                for k in legacy_keys:
                    del self._by_key[k]
                self._seen_keys = {k for k in self._seen_keys if k and k[0] == "intel_report"}
                self._rev += 1

    def _prune_locked(self, now: float) -> bool:
        legacy_cutoff = now - self._ttl_s
        struct_cutoff = now - PERSIST_TTL_SECONDS
        stale = [
            k for k, r in self._by_key.items()
            if r.ts < (struct_cutoff if r.kind == "intel_report" else legacy_cutoff)
        ]
        for k in stale:
            del self._by_key[k]
        if stale:
            self._rev += 1
        return bool(stale)

    def _trim_locked(self) -> None:
        legacy = [r for r in self._by_key.values() if r.kind != "intel_report"]
        struct = [r for r in self._by_key.values() if r.kind == "intel_report"]
        removed = False
        if len(legacy) > self._max_reports:
            legacy.sort(key=lambda r: r.ts, reverse=True)
            for r in legacy[self._max_reports :]:
                self._by_key.pop(r.key, None)
                removed = True
        if len(struct) > MAX_PERSISTED_REPORTS:
            struct.sort(key=lambda r: r.ts, reverse=True)
            for r in struct[MAX_PERSISTED_REPORTS :]:
                self._by_key.pop(r.key, None)
                removed = True
        if removed:
            self._rev += 1

    def add_scout_intel(
        self, item: dict[str, Any], *, now: float | None = None
    ) -> tuple[FleetIntelReport | None, bool]:
        if not isinstance(item, dict):
            return (None, False)
        now_ts = time.time() if now is None else float(now)
        age_s = _parse_age_s(item)
        if age_s > self._ttl_s:
            return (None, False)
        ts = now_ts - age_s
        scout = sanitize_single_line(item.get("scout") or "Scout", 80) or "Scout"
        system = sanitize_single_line(item.get("system") or "", 80)
        summary = sanitize_plain_text(item.get("summary") or "", 1000)
        kind = sanitize_single_line(item.get("kind") or "chat", 32) or "chat"
        if not system and not summary:
            return (None, False)
        # AH1/AH2: `item["ts"]` is hub monotonic seconds, so use it ONLY as a dedup key.
        key = ("intel", _raw_ts_key(item), scout.casefold(), system.casefold(), summary)
        rec = FleetIntelReport(
            key=key,
            ts=ts,
            scout=scout,
            system=system,
            summary=summary,
            kind=kind,
            detail=summary,
        )
        with self._lock:
            self._prune_locked(now_ts)
            if key in self._by_key:
                return (self._by_key[key], False)
            if key in self._seen_keys:
                # Already shown and expired/pruned in this room — never resurrect!
                return (None, False)
            self._seen_keys.add(key)
            self._by_key[key] = rec
            self._trim_locked()
            return (rec, True)

    def add_episode(
        self, ep: Any, *, now: float | None = None
    ) -> tuple[FleetIntelReport | None, bool]:
        if ep is None:
            return (None, False)
        now_ts = time.time() if now is None else float(now)
        raw_created = getattr(ep, "created", None)
        try:
            ts = float(raw_created) if raw_created is not None else now_ts
            if not math.isfinite(ts) or ts <= 0.0:
                ts = now_ts
        except (TypeError, ValueError):
            ts = now_ts
        if (now_ts - ts) > self._ttl_s:
            return (None, False)
        ep_id = sanitize_single_line(getattr(ep, "id", ""), 64)
        scout = sanitize_single_line(getattr(ep, "source", "") or "Scout", 80) or "Scout"
        system = sanitize_single_line(getattr(ep, "system", "") or "", 80)
        headline, detail, n_hostile = _episode_texts(ep)
        key = ("episode", ep_id) if ep_id else ("episode_ts", round(ts, 3), scout.casefold())
        rec = FleetIntelReport(
            key=key,
            ts=ts,
            scout=scout,
            system=system,
            summary=headline,
            kind="episode",
            detail=detail,
            extra={"episode_id": ep_id, "hostile_count": n_hostile},
        )
        with self._lock:
            self._prune_locked(now_ts)
            if key in self._by_key:
                # Upgrade stub or existing episode in place without marking unread.
                self._by_key[key] = rec
                return (rec, False)
            if key in self._seen_keys:
                return (None, False)
            self._seen_keys.add(key)
            self._by_key[key] = rec
            self._trim_locked()
            return (rec, True)

    def add_recent_episode_stub(
        self, item: dict[str, Any], *, now: float | None = None
    ) -> tuple[FleetIntelReport | None, bool]:
        if not isinstance(item, dict):
            return (None, False)
        now_ts = time.time() if now is None else float(now)
        age_s = _parse_age_s(item)
        if age_s > self._ttl_s:
            return (None, False)
        ts = now_ts - age_s
        ep_id = sanitize_single_line(item.get("id") or "", 64)
        scout = sanitize_single_line(item.get("scout") or item.get("source") or "Scout", 80) or "Scout"
        system = sanitize_single_line(item.get("system") or "", 80)
        try:
            cnt = max(0, int(item.get("pilots") or 0))
        except (TypeError, ValueError):
            cnt = 0
        summary = f"Capture, {cnt} pilot(s)"
        key = ("episode", ep_id) if ep_id else ("episode_ts", _raw_ts_key(item), scout.casefold())
        with self._lock:
            self._prune_locked(now_ts)
            if key in self._by_key:
                return (self._by_key[key], False)
            if key in self._seen_keys:
                return (None, False)
            rec = FleetIntelReport(
                key=key,
                ts=ts,
                scout=scout,
                system=system,
                summary=summary,
                kind="episode",
                detail=summary,
                extra={"episode_id": ep_id, "stub": True},
            )
            self._seen_keys.add(key)
            self._by_key[key] = rec
            self._trim_locked()
            return (rec, True)

    def add_intel_report(
        self, item: dict[str, Any], *, now: float | None = None
    ) -> tuple[FleetIntelReport | None, bool]:
        """Store or upgrade a structured Step 4 ``intel_report`` dict.

        Dedupes strictly by ``("intel_report", report_id)``. Computes ``ts = now - age_s``.
        Never passes names through ``intel_stream`` chat text search.
        """
        if not isinstance(item, dict):
            return (None, False)
        if item.get("compact"):
            return (None, False)
        rid = sanitize_single_line(item.get("report_id") or "", 40)
        if not rid:
            return (None, False)
        # SYS-1 / FCHUB-11: check known or dismissed report_id BEFORE cleaning names.
        key = ("intel_report", rid)
        with self._lock:
            dismissed = getattr(self, "_dismissed_report_ids", None)
            if dismissed is not None and rid in dismissed:
                return (None, False)
            existing = self._by_key.get(key)
            if existing is not None:
                return (existing, False)
        now_ts = time.time() if now is None else float(now)
        age_s = _parse_age_s(item)
        if age_s > PERSIST_TTL_SECONDS:
            return (None, False)
        ts = now_ts - age_s
        scout = sanitize_single_line(item.get("scout") or "Scout", 80) or "Scout"
        system = sanitize_single_line(item.get("system") or "", 80)
        sys_from = sanitize_single_line(item.get("system_from") or "", 16)
        note = sanitize_single_line(item.get("note") or "", 120)
        incomplete = bool(item.get("incomplete", False))
        local_names = [
            nm for nm in (sanitize_single_line(x, 80) for x in (item.get("local") or ()))
            if nm
        ][:3000]
        raw_ds = item.get("dscan")
        dscan_clean: dict[str, Any] | None = None
        if isinstance(raw_ds, dict):
            ships_clean: list[dict[str, Any]] = []
            for s in raw_ds.get("ships") or ():
                if not isinstance(s, dict):
                    continue
                sname = sanitize_single_line(s.get("ship") or "", 80)
                if not sname:
                    continue
                try:
                    cnt = int(s.get("count", 0))
                    tid = int(s.get("type_id", 0) or 0)
                except (TypeError, ValueError):
                    continue
                if cnt > 0:
                    ships_clean.append({
                        "ship": sname,
                        "count": cnt,
                        "type_id": max(0, tid),
                        "is_capsule": bool(s.get("is_capsule", False)),
                    })
            try:
                omitted = max(0, int(raw_ds.get("omitted", 0) or 0))
            except (TypeError, ValueError):
                omitted = 0
            dscan_clean = {"ships": ships_clean, "omitted": omitted}
        raw_cap = item.get("capture") if isinstance(item.get("capture"), dict) else None
        key = ("intel_report", rid)

        parts_sum: list[str] = []
        if local_names:
            parts_sum.append(f"Local {len(local_names)}")
        if dscan_clean is not None:
            scnt = sum(int(s["count"]) for s in dscan_clean["ships"] if not s["is_capsule"])
            parts_sum.append(f"D-scan {scnt} ships")
        if raw_cap is not None:
            pcnt = len(_wire_list(raw_cap, "pilots"))
            parts_sum.append(f"Capture {pcnt}")
        if incomplete:
            parts_sum.append("incomplete")
        summary = " · ".join(parts_sum) or "Intel report"
        if note:
            summary = f"{summary} — {note}"
        rec = FleetIntelReport(
            key=key,
            ts=ts,
            scout=scout,
            system=system,
            summary=summary,
            kind="intel_report",
            detail=summary,
            extra={
                "report_id": rid,
                "system_from": sys_from,
                "note": note,
                "incomplete": incomplete,
                "local_names": local_names,
                "dscan": dscan_clean,
                "capture": raw_cap,
            },
        )
        inline_aff = item.get("affiliations")
        with self._lock:
            self._prune_locked(now_ts)
            if isinstance(inline_aff, dict):
                for k, v in inline_aff.items():
                    if k and isinstance(v, dict):
                        cf = str(k).strip().casefold()
                        if self._affiliations.get(cf) != v:
                            self._affiliations[cf] = dict(v)
                            self._aff_rev += 1
            if key in self._by_key:
                existing = self._by_key[key]
                # Only overwrite incomplete -> complete or keep richer payload.
                if existing.extra.get("incomplete") and not incomplete:
                    self._by_key[key] = rec
                    self._rev += 1
                return (self._by_key[key], False)
            if key in self._seen_keys:
                return (None, False)
            self._seen_keys.add(key)
            self._by_key[key] = rec
            self._rev += 1
            self._trim_locked()
            return (rec, True)

    def update_affiliations(self, aff_map: dict[str, dict[str, Any]]) -> int:
        """Merge resolved ``name_cf -> affiliation dict`` into the shared store table."""
        if not aff_map:
            return 0
        updated = 0
        changed_cfs: set[str] = set()
        with self._lock:
            for k, v in aff_map.items():
                if not k or not isinstance(v, dict):
                    continue
                cf = str(k).strip().casefold()
                if self._affiliations.get(cf) != v:
                    self._affiliations[cf] = dict(v)
                    changed_cfs.add(cf)
                    updated += 1
            if updated:
                self._rev += 1
                self._aff_rev += 1
                # AO5: Invalidate ONLY cached systems whose Local contains a changed pilot name.
                if self._sys_cache and changed_cfs:
                    drop_keys = [
                        ck for ck in self._sys_cache
                        if self._sys_local_names_cf.get(ck[0], set()) & changed_cfs
                    ]
                    for ck in drop_keys:
                        del self._sys_cache[ck]
        return updated

    def unresolved_local_names(self, now: float | None = None) -> list[str]:
        """Return unique Local pilot names in active reports lacking resolved affiliations."""
        now_ts = time.time() if now is None else float(now)
        out: list[str] = []
        seen: set[str] = set()
        with self._lock:
            self._prune_locked(now_ts)
            for rec in self._by_key.values():
                if rec.kind != "intel_report":
                    continue
                for nm in rec.extra.get("local_names") or ():
                    cf = nm.casefold()
                    if cf not in seen and cf not in self._affiliations:
                        seen.add(cf)
                        out.append(nm)
        return out

    def merged_systems(
        self,
        now: float | None = None,
        *,
        friendly_ids: set[int] | None = None,
        own_alliance_id: int | None = None,
        fleet_pilot_names: set[str] | None = None,
        fleet_system: str = "",
        fleet_system_entered_ts: float | None = None,
        fleet_ship_counts: dict[str, int] | None = None,
        catalog: Any = None,
        max_age_s: float | None = None,
    ) -> list[dict[str, Any]]:
        """Merge structured ``intel_report`` entries per system (memoized by store rev).

        - Newest Local and newest D-scan each count (NEVER sums two scouts!).
        - Distinct scouts reporting within 180 s count toward ``confirmed_scouts``.
        - Friendly pilots (own fleet / own alliance / blue standings) are separated
          from hostile top 3; unresolved names are counted as ``unknown``, never hostile.
        - When FC's fleet is in the same system, subtracts ``fleet_ship_counts`` from D-scan
          ONLY when ``fleet_system_entered_ts`` is known and the scan was made after entry.
        - ``max_age_s`` optionally restricts reports (e.g. 1800 s for the map layer).
        """
        now_ts = time.time() if now is None else float(now)
        f_ids = frozenset(int(x) for x in (friendly_ids or ()))
        fleet_cf = frozenset(str(n).strip().casefold() for n in (fleet_pilot_names or ()) if str(n).strip())
        fleet_sys_cf = str(fleet_system or "").strip().casefold()
        entered_ts_val = float(fleet_system_entered_ts) if fleet_system_entered_ts is not None else None
        fleet_ships_cf = tuple(sorted(
            (str(k).strip().casefold(), max(0, int(v))) for k, v in (fleet_ship_counts or {}).items()
        ))
        cache_key = (f_ids, own_alliance_id, fleet_cf, fleet_sys_cf, entered_ts_val, fleet_ships_cf, id(catalog))

        with self._lock:
            self._prune_locked(now_ts)
            structured = [r for r in self._by_key.values() if r.kind == "intel_report"]
            if max_age_s is not None:
                cutoff = now_ts - max(0.0, float(max_age_s))
                structured = [r for r in structured if r.ts >= cutoff]
            aff_snapshot = dict(self._affiliations)
            rev_snapshot = self._rev

        by_sys: dict[str, list[FleetIntelReport]] = defaultdict(list)
        for rec in structured:
            sys_key = rec.system.casefold() if rec.system else f"_nosys:{rec.key[1]}"
            by_sys[sys_key].append(rec)

        merged: list[dict[str, Any]] = []
        live_cache_keys: set[tuple[str, float | None]] = set()
        for sys_key, reps in by_sys.items():
            reps.sort(key=lambda r: r.ts, reverse=True)
            newest = reps[0]
            ck = (sys_key, max_age_s)
            live_cache_keys.add(ck)
            # Newest capture: the name-checked episode when this PC has it, else the
            # wire copy. A re-check changes the episode in place, so its pilots are
            # part of the signature.
            newest_cap = next((r for r in reps if _has_capture(r.extra.get("capture"))), None)
            cap_ep = None
            cap_sig: tuple[Any, ...] = ()
            if newest_cap is not None:
                cap_ep = self.episode(_capture_id(newest_cap.extra["capture"]))
                cap_sig = (newest_cap.key,) + _episode_sig(cap_ep)
            # AN4/AO5: Per-system cache keyed by in-window report tuple + context.
            # Affiliation edits selectively evict ONLY affected systems in update_affiliations().
            sig = (
                tuple((r.key, r.ts, bool(r.extra.get("incomplete", False))) for r in reps),
                cache_key,
                cap_sig,
            )
            with self._lock:
                cached = self._sys_cache.get(ck)
            if cached is not None and cached[0] == sig:
                entry = cached[1]
                merged.append({**entry, "age_s": max(0.0, now_ts - float(entry["ts"]))})
                continue

            sys_name = newest.system or "(unknown)"

            # Confirmation window: distinct scouts within 180 s of newest report.
            confirmed_scouts: list[str] = []
            seen_sc: set[str] = set()
            for r in reps:
                if abs(newest.ts - r.ts) <= CONFIRM_WINDOW_S:
                    sc_cf = r.scout.casefold()
                    if sc_cf not in seen_sc:
                        seen_sc.add(sc_cf)
                        confirmed_scouts.append(r.scout)

            # Newest Local and newest D-scan independently.
            local_reps = [r for r in reps if r.extra.get("local_names")]
            dscan_reps = [r for r in reps if isinstance(r.extra.get("dscan"), dict)]
            newest_local = local_reps[0] if local_reps else None
            newest_dscan = dscan_reps[0] if dscan_reps else None

            local_breakdown: dict[str, Any] | None = None
            prev_local_count: int | None = None
            prev_local_age_s: float | None = None
            if newest_local is not None:
                local_breakdown = _summarize_local(
                    newest_local.extra["local_names"],
                    aff_snapshot,
                    friendly_ids=set(f_ids),
                    own_alliance_id=own_alliance_id,
                    fleet_pilot_names=set(fleet_cf),
                )
                for prev_r in local_reps[1:]:
                    if abs(newest_local.ts - prev_r.ts) > CONFIRM_WINDOW_S:
                        prev_local_count = len(prev_r.extra["local_names"])
                        prev_local_age_s = max(0.0, now_ts - prev_r.ts)
                        break

            dscan_breakdown: dict[str, Any] | None = None
            if newest_dscan is not None:
                sub = (
                    dict(fleet_ships_cf)
                    if (
                        fleet_sys_cf
                        and newest.system.casefold() == fleet_sys_cf
                        and entered_ts_val is not None
                        and newest_dscan.ts >= entered_ts_val
                    )
                    else {}
                )
                dscan_breakdown = _summarize_dscan(
                    newest_dscan.extra["dscan"],
                    subtract_ships_cf=sub,
                    catalog=catalog,
                )

            merged_note = ""
            for r in reps:
                if abs(newest.ts - r.ts) <= CONFIRM_WINDOW_S:
                    n_txt = str(r.extra.get("note") or "").strip()
                    if n_txt:
                        merged_note = n_txt
                        break

            entry = {
                "system": sys_name,
                "ts": newest.ts,
                "age_s": max(0.0, now_ts - newest.ts),
                "scout": newest.scout,
                "note": merged_note,
                "incomplete": bool(newest.extra.get("incomplete", False)),
                "confirmed_scouts": confirmed_scouts,
                "report_count": len(reps),
                "local": local_breakdown,
                "dscan": dscan_breakdown,
                "prev_local_count": prev_local_count,
                "prev_local_age_s": prev_local_age_s,
                "latest_report_key": newest.key,
                "local_ts": newest_local.ts if newest_local is not None else None,
                "dscan_ts": newest_dscan.ts if newest_dscan is not None else None,
                "capture": (
                    _summarize_capture(newest_cap.extra["capture"], cap_ep)
                    if newest_cap is not None else None
                ),
                "capture_ts": newest_cap.ts if newest_cap is not None else None,
                "capture_scout": newest_cap.scout if newest_cap is not None else "",
            }
            with self._lock:
                if newest_local is not None:
                    self._sys_local_names_cf[sys_key] = {
                        nm.casefold() for nm in newest_local.extra["local_names"]
                    }
                else:
                    self._sys_local_names_cf.pop(sys_key, None)
                if self._rev == rev_snapshot:
                    self._sys_cache[ck] = (sig, entry)
            merged.append(entry)

        # Prune stale cache keys for this max_age_s window.
        with self._lock:
            stale_ck = [k for k in self._sys_cache if k[1] == max_age_s and k not in live_cache_keys]
            for k in stale_ck:
                del self._sys_cache[k]

        merged.sort(key=lambda m: m["ts"], reverse=True)
        return merged

    def _build_state_snapshot(self, now_ts: float) -> dict[str, Any]:
        cutoff = now_ts - PERSIST_TTL_SECONDS
        with self._lock:
            candidates = [
                r for r in self._by_key.values()
                if r.kind == "intel_report" and r.ts >= cutoff
            ]
            candidates.sort(key=lambda r: r.ts, reverse=True)
            entries = []
            used_names: set[str] = set()
            for r in candidates[:MAX_PERSISTED_REPORTS]:
                lnames = list(r.extra.get("local_names") or ())
                for nm in lnames:
                    used_names.add(nm.casefold())
                entries.append({
                    "report_id": r.extra.get("report_id", ""),
                    "ts": r.ts,
                    "scout": r.scout,
                    "system": r.system,
                    "system_from": r.extra.get("system_from", ""),
                    "note": r.extra.get("note", ""),
                    "incomplete": bool(r.extra.get("incomplete", False)),
                    "local": lnames,
                    "dscan": r.extra.get("dscan"),
                    "capture": r.extra.get("capture"),
                })
            shared_aff = {
                cf: dict(info)
                for cf, info in self._affiliations.items()
                if cf in used_names
            }
        dismissed = list((getattr(self, "_dismissed_report_ids", None) or {}).keys())[-500:]
        return {"v": 2, "affiliations": shared_aff, "reports": entries, "dismissed_ids": dismissed}

    def save_state(self, path: str, *, now: float | None = None) -> bool:
        """Persist up to 200 structured reports (<24h old) atomically (v2 shared affiliations)."""
        now_ts = time.time() if now is None else float(now)
        payload = self._build_state_snapshot(now_ts)
        try:
            with self._save_lock:
                app_io.atomic_write_json(path, payload)
            return True
        except Exception:
            return False

    def schedule_save(self, path: str, *, delay_s: float = 3.0) -> None:
        """Debounced off-thread persistence so Tk thread never blocks on disk writes."""
        if not path:
            return
        with self._save_lock:
            self._save_path = path
            if self._save_timer is not None:
                self._save_timer.cancel()

            def _run_save(target_path=path) -> None:
                with self._save_lock:
                    self._save_timer = None
                self.save_state(target_path)

            t = threading.Timer(max(0.05, float(delay_s)), _run_save)
            t.daemon = True
            self._save_timer = t
            t.start()

    def flush_save(self, path: str | None = None) -> bool:
        """Cancel any pending timer and persist immediately (called on shutdown)."""
        with self._save_lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
                self._save_timer = None
            target = path or self._save_path
        if not target:
            return False
        return self.save_state(target)

    def load_state(self, path: str, *, now: float | None = None) -> int:
        """Load persisted structured reports (v1 or v2), dropping entries >24h old."""
        if not path or not os.path.isfile(path):
            return 0
        now_ts = time.time() if now is None else float(now)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return 0
        if not isinstance(data, dict):
            return 0
        shared_aff = data.get("affiliations")
        if isinstance(shared_aff, dict):
            self.update_affiliations(shared_aff)
        raw_dismissed = data.get("dismissed_ids")
        if isinstance(raw_dismissed, list):
            with self._lock:
                if not hasattr(self, "_dismissed_report_ids"):
                    self._dismissed_report_ids = {}
                for drid in raw_dismissed[-500:]:
                    clean_id = sanitize_single_line(drid or "", 40)
                    if clean_id:
                        self._dismissed_report_ids[clean_id] = True
        raw_reports = data.get("reports")
        if not isinstance(raw_reports, list):
            return 0
        loaded = 0
        for raw in raw_reports[:MAX_PERSISTED_REPORTS]:
            if not isinstance(raw, dict):
                continue
            raw_ts = raw.get("ts")
            try:
                ts = float(raw_ts) if raw_ts is not None else now_ts
            except (TypeError, ValueError):
                continue
            age_s = max(0.0, now_ts - ts)
            if age_s > PERSIST_TTL_SECONDS:
                continue
            item = dict(raw)
            item["age_s"] = age_s
            _rep, is_new = self.add_intel_report(item, now=now_ts)
            if is_new:
                loaded += 1
        return loaded

    def prune(self, now: float | None = None) -> bool:
        now_ts = time.time() if now is None else float(now)
        with self._lock:
            return self._prune_locked(now_ts)

    def list_reports(self, now: float | None = None) -> list[FleetIntelReport]:
        now_ts = time.time() if now is None else float(now)
        with self._lock:
            self._prune_locked(now_ts)
            return sorted(self._by_key.values(), key=lambda r: r.ts, reverse=True)

    def get(self, key: tuple[Any, ...]) -> FleetIntelReport | None:
        with self._lock:
            return self._by_key.get(key)

    def has_or_dismissed_report(self, report_id: str) -> bool:
        """AW8/SYS-1: True if ``report_id`` is already stored or was dismissed."""
        rid = sanitize_single_line(report_id or "", 40)
        if not rid:
            return False
        with self._lock:
            dismissed = getattr(self, "_dismissed_report_ids", None)
            if dismissed is not None and rid in dismissed:
                return True
            return ("intel_report", rid) in self._by_key

    def add_chat_line(
        self,
        system: str,
        sender: str,
        text: str,
        *,
        ts: float | None = None,
        is_clear: bool = False,
        now: float | None = None,
    ) -> bool:
        """Record a non-scan intel chat line or 'clr' report for 30-min map hover."""
        sys_name = sanitize_single_line(system, 80)
        if not sys_name:
            return False
        now_ts = time.time() if now is None else float(now)
        line_ts = now_ts if ts is None else float(ts)
        if (now_ts - line_ts) > self._ttl_s:
            return False
        sys_cf = sys_name.casefold()
        with self._lock:
            entry = self._chat_by_sys.get(sys_cf)
            if entry is None:
                entry = {"system": sys_name, "lines": [], "clear_ts": None}
                self._chat_by_sys[sys_cf] = entry
            else:
                entry["system"] = sys_name
            cutoff = now_ts - self._ttl_s
            entry["lines"] = [ln for ln in entry["lines"] if float(ln["ts"]) >= cutoff]
            if entry["clear_ts"] is not None and float(entry["clear_ts"]) < cutoff:
                entry["clear_ts"] = None
            if is_clear:
                if entry["clear_ts"] is None or line_ts >= float(entry["clear_ts"]):
                    entry["clear_ts"] = line_ts
                entry["lines"] = [
                    ln for ln in entry["lines"] if float(ln["ts"]) > float(entry["clear_ts"])
                ]
            else:
                clean_sender = sanitize_single_line(sender or "Pilot", 40) or "Pilot"
                clean_text = sanitize_single_line(text, 80)
                if not clean_text:
                    return False
                if entry["clear_ts"] is not None and line_ts <= float(entry["clear_ts"]):
                    return False
                dedupe_key = (round(line_ts, 1), clean_sender.casefold(), clean_text)
                if any(
                    (round(float(ln["ts"]), 1), ln["sender"].casefold(), ln["text"]) == dedupe_key
                    for ln in entry["lines"]
                ):
                    return False
                entry["lines"].append({"ts": line_ts, "sender": clean_sender, "text": clean_text})
                entry["lines"].sort(key=lambda ln: float(ln["ts"]), reverse=True)
                entry["lines"] = entry["lines"][:3]
                if entry["clear_ts"] is not None and line_ts > float(entry["clear_ts"]):
                    entry["clear_ts"] = None
            self._rev += 1
        return True

    def active_chat_systems(
        self,
        now: float | None = None,
        *,
        max_age_s: float = TTL_SECONDS,
    ) -> dict[str, dict[str, Any]]:
        """Return ``{sys_cf: {"system", "lines", "clear_ts"}}`` for systems active within ``max_age_s``."""
        now_ts = time.time() if now is None else float(now)
        cutoff = now_ts - max(0.0, float(max_age_s))
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            dead: list[str] = []
            for sys_cf, entry in self._chat_by_sys.items():
                lines = [dict(ln) for ln in entry["lines"] if float(ln["ts"]) >= cutoff]
                clear_ts = entry["clear_ts"]
                if clear_ts is not None and float(clear_ts) < cutoff:
                    clear_ts = None
                entry["lines"] = lines
                entry["clear_ts"] = clear_ts
                if not lines and clear_ts is None:
                    dead.append(sys_cf)
                    continue
                out[sys_cf] = {
                    "system": entry["system"],
                    "lines": lines,
                    "clear_ts": clear_ts,
                }
            for sys_cf in dead:
                self._chat_by_sys.pop(sys_cf, None)
        return out

    def remove_key(self, key: tuple[Any, ...]) -> int:
        """Remove a single report by key and invalidate caches."""
        with self._lock:
            if key in self._by_key:
                rep = self._by_key[key]
                rid = str((getattr(rep, "extra", None) or {}).get("report_id") or "").strip()
                if rid:
                    if not hasattr(self, "_dismissed_report_ids"):
                        self._dismissed_report_ids = {}
                    self._dismissed_report_ids[rid] = True
                del self._by_key[key]
                self._rev += 1
                self._sys_cache.clear()
                return 1
            return 0

    def remove_system(self, system_name: str) -> int:
        """Remove all structured ``intel_report`` entries for a system."""
        target = str(system_name or "").strip().casefold()
        if not target:
            return 0
        # FCHUB-11: UI displays "(unknown)" when stored system name is "".
        if target == "(unknown)":
            target = ""
        removed = 0
        with self._lock:
            to_del = [
                k for k, r in self._by_key.items()
                if r.kind == "intel_report" and r.system.casefold() == target
            ]
            for k in to_del:
                rep = self._by_key[k]
                rid = str((getattr(rep, "extra", None) or {}).get("report_id") or "").strip()
                if rid:
                    if not hasattr(self, "_dismissed_report_ids"):
                        self._dismissed_report_ids = {}
                    self._dismissed_report_ids[rid] = True
                del self._by_key[k]
                removed += 1
            if removed:
                self._rev += 1
                self._sys_cache.clear()
        return removed

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_key)


_CAPSULE_TYPE_IDS = frozenset((670, 33328))
_SPECIAL_SHUTTLE_NAMES = frozenset(("leopard", "apotheosis"))


def _local_group_label(aff: dict[str, Any]) -> str:
    """Return alliance ticker -> alliance name -> corp ticker -> corp name -> 'unknown'."""
    try:
        ally_id = int(aff.get("alliance_id") or 0)
    except (TypeError, ValueError):
        ally_id = 0
    if ally_id > 0:
        raw = aff.get("alliance_ticker") or aff.get("alliance_name") or ""
        return sanitize_single_line(raw, 32) or "unknown"
    raw = aff.get("corporation_ticker") or aff.get("corporation_name") or ""
    return sanitize_single_line(raw, 32) or "unknown"


def _is_minor_hull(name: str, tid: int, gid: int | None, is_capsule_flag: bool) -> bool:
    """True for capsules and shuttles (excluded from D-scan top 3 when other ships exist)."""
    nm_low = name.casefold()
    if is_capsule_flag or tid in _CAPSULE_TYPE_IDS or gid == 29 or "capsule" in nm_low:
        return True
    if gid == 31 or "shuttle" in nm_low or nm_low in _SPECIAL_SHUTTLE_NAMES:
        return True
    return False


def _summarize_local(
    names: list[str],
    affiliations: dict[str, dict[str, Any]],
    *,
    friendly_ids: set[int],
    own_alliance_id: int | None,
    fleet_pilot_names: set[str],
) -> dict[str, Any]:
    friendly_count = 0
    unknown_count = 0
    hostile_count = 0
    alliances: Counter[str] = Counter()
    friendly_alliances: Counter[str] = Counter()
    corps_by_alliance: dict[str, Counter[str]] = defaultdict(Counter)

    for nm in names:
        cf = nm.casefold()
        aff = affiliations.get(cf)
        if not aff:
            if cf in fleet_pilot_names:
                friendly_count += 1
                friendly_alliances["Friendly"] += 1
            else:
                unknown_count += 1
            continue
        char_id = int(aff.get("character_id", 0) or 0)
        corp_id = int(aff.get("corporation_id", 0) or 0)
        ally_id = int(aff.get("alliance_id", 0) or 0)
        is_friendly = (
            cf in fleet_pilot_names
            or (own_alliance_id and ally_id == own_alliance_id)
            or (char_id and char_id in friendly_ids)
            or (corp_id and corp_id in friendly_ids)
            or (ally_id and ally_id in friendly_ids)
        )
        ally_label = _local_group_label(aff)
        if is_friendly:
            friendly_count += 1
            friendly_alliances[ally_label if ally_label != "unknown" else "Friendly"] += 1
            continue
        hostile_count += 1
        corp_label = sanitize_single_line(aff.get("corporation_name") or "", 40)
        alliances[ally_label] += 1
        if corp_label:
            corps_by_alliance[ally_label][corp_label] += 1

    top_alliances = alliances.most_common()
    top_friendly = friendly_alliances.most_common()
    return {
        "total": len(names),
        "hostile": hostile_count,
        "friendly": friendly_count,
        "unknown": unknown_count,
        "alliances": [
            {
                "label": label,
                "count": cnt,
                "share": (cnt / hostile_count) if hostile_count else 0.0,
                "corps": corps_by_alliance[label].most_common(3),
            }
            for label, cnt in top_alliances
        ],
        "friendly_alliances": [
            {"label": label, "count": cnt}
            for label, cnt in top_friendly
        ],
    }


def _summarize_dscan(
    dscan: dict[str, Any],
    *,
    subtract_ships_cf: dict[str, int],
    catalog: Any = None,
) -> dict[str, Any]:
    remaining_sub = dict(subtract_ships_cf)
    ships_out: Counter[str] = Counter()
    minor_out: Counter[str] = Counter()
    classes_out: Counter[str] = Counter()
    capsules = 0
    for entry in dscan.get("ships") or ():
        if not isinstance(entry, dict):
            continue
        name = sanitize_single_line(entry.get("ship") or "", 80)
        cnt = max(0, int(entry.get("count", 0) or 0))
        if not name or cnt <= 0:
            continue
        tid = int(entry.get("type_id", 0) or 0)
        gid: int | None = None
        if catalog is not None and hasattr(catalog, "group_of") and tid:
            try:
                gid = catalog.group_of(tid, offline=True)
            except Exception:
                gid = None
        is_cap = bool(entry.get("is_capsule")) or tid in _CAPSULE_TYPE_IDS or gid == 29 or "capsule" in name.casefold()
        is_minor = _is_minor_hull(name, tid, gid, is_cap)
        if is_cap:
            capsules += cnt
            minor_out[name] += cnt
            continue
        key_cf = name.casefold()
        sub = min(cnt, remaining_sub.get(key_cf, 0))
        if sub:
            remaining_sub[key_cf] -= sub
            cnt -= sub
        if cnt <= 0:
            continue
        if is_minor:
            minor_out[name] += cnt
            continue
        ships_out[name] += cnt
        cls_name = type_catalog.SHIP_GROUP_NAMES.get(gid, "Other") if gid is not None else "Other"
        classes_out[cls_name] += cnt
    total_ships = sum(ships_out.values())
    return {
        "total_ships": total_ships,
        "capsules": capsules,
        "omitted": max(0, int(dscan.get("omitted", 0) or 0)),
        "by_ship": ships_out.most_common(),
        "by_minor": minor_out.most_common(),
        "by_class": classes_out.most_common(),
    }


def _wire_list(raw: dict[str, Any], key: str) -> list[Any]:
    val = raw.get(key)
    return list(val) if isinstance(val, (list, tuple)) else []


def _has_capture(raw: Any) -> bool:
    return isinstance(raw, dict) and bool(_wire_list(raw, "pilots") or _wire_list(raw, "unnamed"))


def _capture_id(raw: dict[str, Any]) -> str:
    return sanitize_single_line(raw.get("id") or "", 64)


def _episode_sig(ep: Any) -> tuple[Any, ...]:
    if ep is None:
        return (None,)
    return (
        tuple(
            (getattr(p, "name", ""), getattr(p, "ship", ""), getattr(p, "standing", ""))
            for p in getattr(ep, "pilots", ()) or ()
        ),
        tuple(getattr(ep, "unnamed", ()) or ()),
    )


def _summarize_capture(raw: dict[str, Any], ep: Any = None) -> dict[str, Any]:
    """One overview capture. ``ep`` = its name-checked episode (names, standings);
    without it the wire copy gives names and ships only: a standing that came over
    the wire is another player's opinion and is never read."""
    rows: list[tuple[str, str, str]] = []
    if ep is not None:
        for p in getattr(ep, "pilots", ()) or ():
            rows.append((
                sanitize_single_line(getattr(p, "name", ""), 80),
                sanitize_single_line(getattr(p, "ship", ""), 60),
                str(getattr(p, "standing", "") or ""),
            ))
        unnamed_raw = list(getattr(ep, "unnamed", ()) or ())
    else:
        for p in _wire_list(raw, "pilots"):
            if isinstance(p, dict):
                rows.append((
                    sanitize_single_line(p.get("name") or "", 80),
                    sanitize_single_line(p.get("ship") or "", 60),
                    "",
                ))
        unnamed_raw = _wire_list(raw, "unnamed")
    unnamed = [u for u in (sanitize_single_line(x, 60) for x in unnamed_raw) if u]
    ships = Counter(s for s in [r[1] for r in rows] + unnamed if s)
    by_ship = sorted(
        ships.items(), key=lambda kv: (_is_minor_hull(kv[0], 0, None, False), -kv[1], kv[0])
    )
    standings = Counter(r[2] for r in rows)
    order = {"friendly": 2, "unknown": 1, "": 1}
    return {
        "episode_id": _capture_id(raw),
        "resolved": ep is not None,
        "total": len(rows),
        "hostile": standings["hostile"],
        "friendly": standings["friendly"],
        "unresolved": standings["unresolved"],
        "unidentified": standings["unknown"] + standings[""],
        "unnamed": len(unnamed),
        "by_ship": by_ship,
        "rows": sorted(rows, key=lambda r: order.get(r[2], 0)),   # stable: hostile first
    }


def _capture_marker_count(cap: dict[str, Any]) -> int:
    return max(0, int(cap["total"]) + int(cap["unnamed"]) - int(cap["friendly"]))


def _capture_size(cap: dict[str, Any]) -> str:
    n = int(cap["total"])
    if n:
        return f"{n} pilot" + ("s" if n != 1 else "")
    n = int(cap["unnamed"])
    return f"{n} ship" + ("s" if n != 1 else "")


def _pilot_line(name: str, ship: str) -> str:
    name = name or "(no readable name)"
    return f"{name} - {ship}" if ship else name


def _episode_texts(ep: Any) -> tuple[str, str, int]:
    """``(headline, detail, hostile count)`` of a plain ``episode`` row."""
    pilots = list(getattr(ep, "pilots", ()) or ())
    unknown: list[Any] = []
    try:
        hostiles = list(ep.hostiles())
        unknown = [p for p in pilots if getattr(p, "standing", "") == "unknown"]
    except Exception:
        hostiles = pilots
    headline = f"Capture, {len(hostiles)} hostile(s)"
    if unknown:
        headline += f", {len(unknown)} unknown"

    def _rows(people: list[Any]) -> list[str]:
        return [
            _pilot_line(nm, sanitize_single_line(getattr(p, "ship", ""), 60))
            for p in people
            if (nm := sanitize_single_line(getattr(p, "name", ""), 80))
        ]

    lines = [headline] + _rows(hostiles)
    if unknown:
        lines += ["", "Not identified by EVE:"] + _rows(unknown)
    return headline, sanitize_plain_text("\n".join(lines), DETAIL_MAX_LEN), len(hostiles)


def _local_ranked_items(local: dict[str, Any] | None) -> list[tuple[int, str]]:
    """Hostile/neutral groups first, then largest friendly group(s) by name, then unknown."""
    if not local:
        return []
    items: list[tuple[int, str]] = []
    for a in local.get("alliances") or ():
        cnt = int(a.get("count", 0) or 0)
        lbl = str(a.get("label") or "").strip()
        if cnt > 0 and lbl:
            items.append((cnt, lbl))
    friendly_groups = list(local.get("friendly_alliances") or ())
    if friendly_groups:
        for fa in friendly_groups:
            cnt = int(fa.get("count", 0) or 0)
            lbl = str(fa.get("label") or "").strip()
            if cnt > 0 and lbl:
                items.append((cnt, lbl))
    else:
        fr = int(local.get("friendly", 0) or 0)
        if fr > 0:
            items.append((fr, "friendly"))
    unk = int(local.get("unknown", 0) or 0)
    if unk > 0:
        items.append((unk, "unknown"))
    return items


def _dscan_ranked_items(dscan: dict[str, Any] | None) -> list[tuple[int, str]]:
    """Top ships excluding capsules/shuttles whenever non-minor ships are present."""
    if not dscan:
        return []
    primary = [
        (int(cnt), str(nm))
        for nm, cnt in (dscan.get("by_ship") or ())
        if int(cnt) > 0 and str(nm).strip()
    ]
    if primary:
        return primary
    minor = [
        (int(cnt), str(nm))
        for nm, cnt in (dscan.get("by_minor") or ())
        if int(cnt) > 0 and str(nm).strip()
    ]
    if minor:
        return minor
    caps = int(dscan.get("capsules", 0) or 0)
    if caps > 0:
        return [(caps, "Capsule")]
    return []


def format_local_summary_line(local: dict[str, Any] | None, *, age_str: str = "") -> str:
    """Canonical Local scan summary line (shared by map hover, report block, and intel list)."""
    if not local:
        return ""
    items = _local_ranked_items(local)
    if not items:
        tot = int(local.get("total", 0) or 0)
        if tot <= 0:
            return ""
        body = f"{tot} pilots"
    else:
        body = ", ".join(f"{cnt} {lbl}" for cnt, lbl in items[:3])
        if len(items) > 3:
            body += "..."
    suffix = f" (Local scan, {age_str})" if age_str else " (Local scan)"
    return body + suffix


def format_dscan_summary_line(dscan: dict[str, Any] | None, *, age_str: str = "") -> str:
    """Canonical D-scan summary line (shared by map hover, report block, and intel list)."""
    if not dscan:
        return ""
    items = _dscan_ranked_items(dscan)
    if not items:
        tot = int(dscan.get("total_ships", 0) or 0)
        if tot <= 0:
            return ""
        body = f"{tot} ships"
    else:
        body = ", ".join(f"{cnt} {nm}" for cnt, nm in items[:3])
        if len(items) > 3:
            body += "..."
    suffix = f" (D-scan, {age_str})" if age_str else " (D-scan)"
    return body + suffix


def format_capture_summary_line(cap: dict[str, Any] | None, *, age_str: str = "") -> str:
    """Overview capture summary line (map hover, headline and Copy)."""
    if not cap:
        return ""
    body = _capture_size(cap)
    if cap["friendly"]:
        body += f", {cap['friendly']} friendly"
    ships = cap["by_ship"]
    if ships:
        body += ": " + ", ".join(f"{n} {s}" for s, n in ships[:3])
        if len(ships) > 3:
            body += "..."
    return body + (f" (Capture, {age_str})" if age_str else " (Capture)")


def format_summary_lines(
    merged_sys: dict[str, Any],
    *,
    now: float | None = None,
    age_token: bool = False,
    include_ages: bool | None = None,
) -> list[str]:
    """Return canonical Local, D-scan and capture summary lines (<=30 min old)."""
    now_ts = _effective_now(merged_sys, now)
    show_ages = _parts_split_ages(merged_sys) if include_ages is None else bool(include_ages)
    lines: list[str] = []

    loc = merged_sys.get("local")
    lts = merged_sys.get("local_ts")
    loc_fresh = True
    if loc and lts is not None:
        try:
            loc_fresh = (now_ts - float(lts)) <= HEADLINE_PART_MAX_AGE_S
        except (TypeError, ValueError):
            loc_fresh = True
    if loc and loc_fresh:
        loc_age = ""
        if show_ages and lts is not None:
            loc_age = "{local_age}" if age_token else _format_hover_part_age(float(lts), now_ts)
        ln = format_local_summary_line(loc, age_str=loc_age)
        if ln:
            lines.append(ln)

    ds = merged_sys.get("dscan")
    dts = merged_sys.get("dscan_ts")
    ds_fresh = True
    if ds and dts is not None:
        try:
            ds_fresh = (now_ts - float(dts)) <= HEADLINE_PART_MAX_AGE_S
        except (TypeError, ValueError):
            ds_fresh = True
    if ds and ds_fresh:
        ds_age = ""
        if show_ages and dts is not None:
            ds_age = "{dscan_age}" if age_token else _format_hover_part_age(float(dts), now_ts)
        ln = format_dscan_summary_line(ds, age_str=ds_age)
        if ln:
            lines.append(ln)

    cap = merged_sys.get("capture")
    cts = merged_sys.get("capture_ts")
    if cap and cts is not None and (now_ts - float(cts)) <= HEADLINE_PART_MAX_AGE_S:
        cap_age = ""
        if show_ages:
            cap_age = "{capture_age}" if age_token else _format_hover_part_age(float(cts), now_ts)
        lines.append(format_capture_summary_line(cap, age_str=cap_age))
    return lines


def format_local_short(local: dict[str, Any] | None) -> str:
    if not local:
        return "-"
    items = _local_ranked_items(local)
    if not items:
        tot = int(local.get("total", 0) or 0)
        return f"{tot} pilots" if tot > 0 else "-"
    text = ", ".join(f"{cnt} {lbl}" for cnt, lbl in items[:3])
    if len(items) > 3:
        text += "..."
    return text


def format_dscan_short(dscan: dict[str, Any] | None) -> str:
    if not dscan:
        return "-"
    items = _dscan_ranked_items(dscan)
    if not items:
        tot = int(dscan.get("total_ships", 0) or 0)
        return f"{tot} ships" if tot > 0 else "-"
    text = ", ".join(f"{cnt} {nm}" for cnt, nm in items[:3])
    if len(items) > 3:
        text += "..."
    return text


def format_capture_short(cap: dict[str, Any] | None) -> str:
    return _capture_size(cap) if cap else "-"


def format_headline(merged_sys: dict[str, Any], *, now: float | None = None) -> str:
    parts = format_summary_lines(merged_sys, now=now, age_token=False)
    if parts:
        return " · ".join(parts)
    loc = merged_sys.get("local")
    ds = merged_sys.get("dscan")
    return "No recent details." if (loc or ds or merged_sys.get("capture")) else "No details."


def format_hover_lines(
    merged_sys: dict[str, Any],
    *,
    now: float | None = None,
    age_token: bool = False,
) -> list[str]:
    now_ts = _effective_now(merged_sys, now)
    age_txt = "{age}" if age_token else _format_hover_part_age(float(merged_sys.get("ts", now_ts)), now_ts)
    lines = [f"{merged_sys.get('system', '?')} · {age_txt} · {merged_sys.get('scout', 'Scout')}"]
    lines.extend(format_summary_lines(merged_sys, now=now_ts, age_token=age_token))
    lines.append("Click for the full report")
    return lines


class BoundedAffiliationResolver:
    """Single-worker ESI affiliation resolver with 24h cache and circuit breaker.

    Unlike recursive ``resolve_names_to_ids`` bisection, stops after
    ``AFF_BREAKER_THRESHOLD`` consecutive failures and waits
    ``AFF_BREAKER_COOLDOWN_S`` before retrying (well under 10 calls/min when ESI
    is down).
    """

    def __init__(
        self,
        *,
        resolve_batch_fn: Callable[[list[str]], dict[str, dict[str, Any]]] | None = None,
        on_resolved: Callable[[dict[str, dict[str, Any]]], None] | None = None,
        cache_ttl_s: float = AFF_CACHE_TTL_S,
        breaker_threshold: int = AFF_BREAKER_THRESHOLD,
        breaker_cooldown_s: float = AFF_BREAKER_COOLDOWN_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._resolve_batch_fn = resolve_batch_fn
        self._on_resolved = on_resolved
        self._cache_ttl_s = float(cache_ttl_s)
        self._breaker_threshold = max(1, int(breaker_threshold))
        self._breaker_cooldown_s = max(1.0, float(breaker_cooldown_s))
        self._clock = clock
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._negative_cache: dict[str, float] = {}
        self._pending_retry: set[str] = set()
        self._retry_timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0
        self._q: queue.Queue[list[str] | None] = queue.Queue(maxsize=16)
        self._worker: threading.Thread | None = None

    def circuit_open(self) -> bool:
        with self._lock:
            return self._clock() < self._open_until

    def _schedule_retry_locked(self) -> None:
        if self._retry_timer is not None or not self._pending_retry:
            return
        now = self._clock()
        if now < self._open_until:
            delay = max(1.0, self._open_until - now)
        else:
            delay = min(15.0, self._breaker_cooldown_s)

        def _fire() -> None:
            with self._lock:
                self._retry_timer = None
            self.retry_pending()

        t = threading.Timer(delay, _fire)
        t.daemon = True
        self._retry_timer = t
        t.start()

    def retry_pending(self) -> bool:
        """Re-enqueue names skipped during a circuit break once cooldown passes."""
        with self._lock:
            if not self._pending_retry or self._clock() < self._open_until:
                return False
            batch = sorted(self._pending_retry)
            self._pending_retry.clear()
        return self.enqueue(batch)

    def enqueue(self, names: list[str]) -> bool:
        """Queue unresolved names for background resolution; returns False if skipped."""
        if not names or self._resolve_batch_fn is None:
            return False
        now = self._clock()
        with self._lock:
            cached_hits: dict[str, dict[str, Any]] = {}
            missing: list[str] = []
            seen: set[str] = set()
            for raw in names:
                nm = sanitize_single_line(raw, 80)
                if not nm:
                    continue
                cf = nm.casefold()
                if cf in seen:
                    continue
                seen.add(cf)
                hit = self._cache.get(cf)
                if hit is not None and (now - hit[0]) < self._cache_ttl_s:
                    cached_hits[cf] = dict(hit[1])
                elif (now - self._negative_cache.get(cf, -1e18)) < self._cache_ttl_s:
                    continue
                else:
                    missing.append(nm)
            if now < self._open_until:
                if missing:
                    self._pending_retry.update(missing)
                    self._schedule_retry_locked()
                return False
        if cached_hits and self._on_resolved is not None:
            self._on_resolved(cached_hits)
        if not missing:
            return True
        self._ensure_worker()
        try:
            self._q.put_nowait(missing)
            return True
        except queue.Full:
            with self._lock:
                self._pending_retry.update(missing)
            return False

    def resolve_sync(self, names: list[str]) -> dict[str, dict[str, Any]]:
        """Process ``names`` synchronously in chunks of ``AFF_BATCH_SIZE`` with circuit breaker."""
        if not names or self._resolve_batch_fn is None:
            return {}
        now = self._clock()
        out: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        seen: set[str] = set()
        with self._lock:
            for raw in names:
                nm = sanitize_single_line(raw, 80)
                if not nm:
                    continue
                cf = nm.casefold()
                if cf in seen:
                    continue
                seen.add(cf)
                hit = self._cache.get(cf)
                if hit is not None and (now - hit[0]) < self._cache_ttl_s:
                    out[cf] = dict(hit[1])
                elif (now - self._negative_cache.get(cf, -1e18)) < self._cache_ttl_s:
                    continue
                else:
                    missing.append(nm)
            if now < self._open_until:
                if missing:
                    self._pending_retry.update(missing)
                return out

        for start in range(0, len(missing), AFF_BATCH_SIZE):
            with self._lock:
                if self._clock() < self._open_until:
                    self._pending_retry.update(missing[start:])
                    self._schedule_retry_locked()
                    break
            chunk = missing[start : start + AFF_BATCH_SIZE]
            try:
                res = self._resolve_batch_fn(chunk) or {}
            except Exception:
                with self._lock:
                    self._pending_retry.update(chunk)
                    self._failures += 1
                    if self._failures >= self._breaker_threshold:
                        self._open_until = self._clock() + self._breaker_cooldown_s
                        self._failures = 0
                    # AN5: Schedule a retry after EVERY failure, not only when breaker opens.
                    self._schedule_retry_locked()
                continue
            ts_done = self._clock()
            with self._lock:
                self._failures = 0
                found_cf: set[str] = set()
                for k, v in res.items():
                    if k and isinstance(v, dict):
                        cf = str(k).strip().casefold()
                        found_cf.add(cf)
                        self._cache[cf] = (ts_done, dict(v))
                        self._negative_cache.pop(cf, None)
                        out[cf] = dict(v)
                for raw in chunk:
                    cf = raw.casefold()
                    if cf not in found_cf:
                        self._negative_cache[cf] = ts_done
        return out

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            t = threading.Thread(target=self._run_loop, daemon=True, name="hub-intel-aff")
            self._worker = t
            t.start()

    def _run_loop(self) -> None:
        while True:
            batch = self._q.get()
            if batch is None:
                return
            res = self.resolve_sync(batch)
            if res and self._on_resolved is not None:
                try:
                    self._on_resolved(res)
                except Exception:
                    pass

    def stop(self) -> None:
        with self._lock:
            rt = self._retry_timer
            self._retry_timer = None
            w = self._worker
            self._worker = None
        if rt is not None:
            rt.cancel()
        if w is not None and w.is_alive():
            try:
                self._q.put_nowait(None)
            except queue.Full:
                pass


_PART_TS_KEYS = ("local_ts", "dscan_ts", "capture_ts")


def _marker_count(merged_sys: dict[str, Any]) -> int:
    loc = merged_sys.get("local")
    ds = merged_sys.get("dscan")
    cap = merged_sys.get("capture")
    if loc:
        return int(loc.get("hostile", 0) or 0)
    if ds:
        return int(ds.get("total_ships", 0) or 0)
    return _capture_marker_count(cap) if cap else 0


def _live_capture_age(entry: dict[str, Any], merged_sys: dict[str, Any]) -> None:
    """The map keeps Local's and D-scan's ages live by name, any other line's by
    its place in ``line_ts``: hand it the capture line's age that way."""
    if any("{capture_age}" in ln for ln in entry["lines"]):
        line_ts = list(entry.get("line_ts") or ())
        token = f"{{line_age_{len(line_ts)}}}"
        entry["lines"] = [ln.replace("{capture_age}", token) for ln in entry["lines"]]
        entry["line_ts"] = line_ts + [float(merged_sys["capture_ts"])]


def format_system_hover_entry(
    merged_sys: dict[str, Any] | None,
    chat_info: dict[str, Any] | None,
    *,
    now: float | None = None,
    age_token: bool = False,
) -> dict[str, Any] | None:
    """Build a finished ``map_tab.set_intel_markers`` entry combining reports, chat lines, and 'clr'."""
    now_ts = time.time() if now is None else float(now)
    cutoff = now_ts - HEADLINE_PART_MAX_AGE_S

    clear_ts: float | None = None
    chat_lines: list[dict[str, Any]] = []
    chat_sys = ""
    if isinstance(chat_info, dict):
        chat_sys = str(chat_info.get("system") or "").strip()
        raw_clear = chat_info.get("clear_ts")
        if raw_clear is not None and float(raw_clear) >= cutoff:
            clear_ts = float(raw_clear)
        chat_lines = [
            ln for ln in (chat_info.get("lines") or ())
            if isinstance(ln, dict) and float(ln.get("ts", 0.0)) >= cutoff
        ][:3]

    scan_ts: float | None = None
    if isinstance(merged_sys, dict):
        cand_ts = [
            float(t) for t in (merged_sys.get(k) for k in _PART_TS_KEYS)
            if t is not None and float(t) >= cutoff
        ]
        if cand_ts:
            scan_ts = max(cand_ts)
        elif merged_sys.get("ts") is not None and float(merged_sys["ts"]) >= cutoff:
            scan_ts = float(merged_sys["ts"])

    # Case 1: Active "clr" newer than (or without) scans.
    if clear_ts is not None and (scan_ts is None or clear_ts >= scan_ts):
        clear_age = "{clear_age}" if age_token else _format_hover_part_age(clear_ts, now_ts)
        lines = [f"Reported clear {clear_age}"]
        has_scan = bool(
            isinstance(merged_sys, dict)
            and any(
                merged_sys.get(k) is not None and float(merged_sys[k]) >= cutoff
                for k in _PART_TS_KEYS
            )
        )
        cnt = 0
        if has_scan and isinstance(merged_sys, dict):
            lines.extend(
                format_summary_lines(merged_sys, now=now_ts, age_token=age_token, include_ages=True)
            )
            lines.append("Click for the full report")
            cnt = _marker_count(merged_sys)
        entry: dict[str, Any] = {
            "count": cnt,
            "ts": max(clear_ts, scan_ts or 0.0),
            "clear_ts": clear_ts,
            "draw_marker": has_scan,
            "lines": lines,
        }
        if isinstance(merged_sys, dict):
            if merged_sys.get("local_ts") is not None:
                entry["local_ts"] = float(merged_sys["local_ts"])
            if merged_sys.get("dscan_ts") is not None:
                entry["dscan_ts"] = float(merged_sys["dscan_ts"])
            _live_capture_age(entry, merged_sys)
        return entry

    # Case 2: Active structured report (scan/capture).
    if isinstance(merged_sys, dict) and scan_ts is not None:
        cnt = _marker_count(merged_sys)
        lines = format_hover_lines(merged_sys, now=now_ts, age_token=age_token)
        part_ts = [
            float(t) for t in (merged_sys.get(k) for k in _PART_TS_KEYS)
            if t is not None
        ]
        newest_scan_ts = max(part_ts) if part_ts else float(merged_sys["ts"])
        newer_chat = [ln for ln in chat_lines if float(ln["ts"]) > newest_scan_ts][:3]
        line_ts: list[float] = []
        if newer_chat:
            chat_rows: list[str] = []
            for idx, ln in enumerate(newer_chat):
                lts = float(ln["ts"])
                line_ts.append(lts)
                l_age = f"{{line_age_{idx}}}" if age_token else _format_hover_part_age(lts, now_ts)
                chat_rows.append(f"{ln['sender']} · {l_age} · {ln['text']}")
            if lines and lines[-1] == "Click for the full report":
                lines = lines[:-1] + chat_rows + [lines[-1]]
            else:
                lines.extend(chat_rows)
        entry = {
            "count": cnt,
            "ts": float(merged_sys["ts"]),
            "draw_marker": True,
            "lines": lines,
        }
        if line_ts:
            entry["line_ts"] = line_ts
        if merged_sys.get("local_ts") is not None:
            entry["local_ts"] = float(merged_sys["local_ts"])
        if merged_sys.get("dscan_ts") is not None:
            entry["dscan_ts"] = float(merged_sys["dscan_ts"])
        _live_capture_age(entry, merged_sys)
        return entry

    # Case 3: Chat lines without a scan (30-min hover, no permanent circle marker).
    if chat_lines:
        lines = [chat_sys or "?"]
        line_ts: list[float] = []
        for idx, ln in enumerate(chat_lines[:3]):
            lts = float(ln["ts"])
            line_ts.append(lts)
            l_age = f"{{line_age_{idx}}}" if age_token else _format_hover_part_age(lts, now_ts)
            lines.append(f"{ln['sender']} · {l_age} · {ln['text']}")
        return {
            "count": 0,
            "ts": max(line_ts),
            "line_ts": line_ts,
            "draw_marker": False,
            "lines": lines,
        }
    return None


def _capture_detail_lines(cap: dict[str, Any], age_txt: str, room: int) -> list[str]:
    """The capture's part of the detail text, in at most ``room`` characters."""
    hdr = f"Capture ({_capture_size(cap)}"
    if cap["resolved"]:
        bits = [
            f"{cap[key]} {word}" for key, word in (
                ("hostile", "hostile"), ("friendly", "friendly"),
                ("unresolved", "with a name EVE does not know"),
                ("unidentified", "not identified by EVE"),
            ) if cap[key]
        ]
        if bits:
            hdr += ": " + ", ".join(bits)
    elif cap["total"]:
        hdr += ", names not checked"
    if cap["total"] and cap["unnamed"]:
        hdr += f", plus {cap['unnamed']} with no readable name"
    if age_txt:
        hdr += f", {age_txt} old"
    lines = [hdr + "):"]
    if cap["by_ship"]:
        lines.append("  Ships: " + sanitize_single_line(
            ", ".join(f"{n} {s}" for s, n in cap["by_ship"]), 1200))
    tags = {"friendly": " (friendly)", "unknown": " (not identified)",
            "unresolved": " (name not known to EVE)"}
    room -= sum(len(ln) + 1 for ln in lines) + len("  +0000 more") + 1
    for i, (name, ship, standing) in enumerate(cap["rows"]):
        ln = f"  {_pilot_line(name, ship)}{tags.get(standing, '')}"
        room -= len(ln) + 1
        if room < 0:
            lines.append(f"  +{len(cap['rows']) - i} more")
            break
        lines.append(ln)
    return lines


def format_full_detail_text(
    merged_sys: dict[str, Any],
    *,
    now: float | None = None,
    include_headline: bool = True,
) -> str:
    """Comprehensive plain-text breakdown for the Intelligence tab detail pane."""
    now_ts = _effective_now(merged_sys, now)
    split = _parts_split_ages(merged_sys)
    lines: list[str] = [format_headline(merged_sys, now=now_ts)] if include_headline else []
    loc = merged_sys.get("local")
    if loc:
        if lines:
            lines.append("")
        fr = int(loc.get("friendly", 0) or 0)
        unk = int(loc.get("unknown", 0) or 0)
        hdr = f"Local ({int(loc.get('total', 0) or 0)} total: {int(loc.get('hostile', 0) or 0)} hostile"
        if fr:
            hdr += f", {fr} friendly"
        if unk:
            hdr += f", {unk} unknown"
        lts = merged_sys.get("local_ts")
        if lts is not None and (split or (now_ts - float(lts)) > HEADLINE_PART_MAX_AGE_S):
            hdr += f", {format_age(float(lts), now_ts)} old"
        hdr += "):"
        lines.append(hdr)
        for idx, a in enumerate(loc.get("alliances") or ()):
            pct = int(round(float(a.get("share", 0.0)) * 100.0))
            lines.append(f"  {a['label']}: {a['count']} ({pct}%)")
            if idx < 3:
                corps = a.get("corps") or ()
                if corps:
                    corp_txt = ", ".join(f"{cname} ({ccnt})" for cname, ccnt in corps)
                    lines.append(f"    Corps: {corp_txt}")
        prev_cnt = merged_sys.get("prev_local_count")
        prev_age = merged_sys.get("prev_local_age_s")
        if prev_cnt is not None and prev_age is not None:
            p_age_txt = "<1 m" if prev_age < 60.0 else f"{int(prev_age // 60)} m"
            lines.append(f"  Trend: {int(loc.get('total', 0) or 0)} in Local, was {int(prev_cnt)} {p_age_txt} ago")
    ds = merged_sys.get("dscan")
    if ds:
        if lines:
            lines.append("")
        hdr = f"D-scan ({int(ds.get('total_ships', 0) or 0)} ships"
        caps = int(ds.get("capsules", 0) or 0)
        omit = int(ds.get("omitted", 0) or 0)
        if caps:
            hdr += f", {caps} capsules"
        if omit:
            hdr += f", {omit} non-ship omitted"
        dts = merged_sys.get("dscan_ts")
        if dts is not None and (split or (now_ts - float(dts)) > HEADLINE_PART_MAX_AGE_S):
            hdr += f", {format_age(float(dts), now_ts)} old"
        hdr += "):"
        lines.append(hdr)
        by_cls = ds.get("by_class") or ()
        if by_cls:
            lines.append("  Classes: " + ", ".join(f"{c} {n}" for c, n in by_cls))
        by_ship = ds.get("by_ship") or ()
        if by_ship:
            lines.append("  Ships: " + ", ".join(f"{n} {s}" for s, n in by_ship))
    note = sanitize_single_line(merged_sys.get("note") or "", 120)
    cap = merged_sys.get("capture")
    if cap:
        if lines:
            lines.append("")
        cts = merged_sys.get("capture_ts")
        age_txt = ""
        if cts is not None and (split or (now_ts - float(cts)) > HEADLINE_PART_MAX_AGE_S):
            age_txt = format_age(float(cts), now_ts)
        used = sum(len(ln) + 1 for ln in lines) + (len(note) + 8 if note else 0)
        lines.extend(_capture_detail_lines(cap, age_txt, DETAIL_MAX_LEN - used))
    if note:
        if lines:
            lines.append("")
        lines.append(f"Note: {note}")
    return sanitize_plain_text("\n".join(lines), DETAIL_MAX_LEN)


class FleetIntelReportsPanel:
    """Compact auto-showing block at the top of FCTool's Intelligence tab (Step 4)."""

    def __init__(
        self,
        parent: tk.Misc,
        store: FleetIntelReportStore,
        *,
        copy_cb: Callable[[str], Any] | None = None,
        before: tk.Widget | None = None,
        on_show_map: Callable[[str], Any] | None = None,
        on_remove: Callable[[str, tuple[Any, ...] | None], Any] | None = None,
        on_mute: Callable[[str], Any] | None = None,
        on_change: Callable[[], Any] | None = None,
        system_info_fn: Callable[[str], tuple[str, bool]] | None = None,
        jumps_fn: Callable[[str], int | None] | None = None,
        context_fn: Callable[[], dict[str, Any]] | None = None,
        on_assign: Callable[[str], Any] | None = None,
        episode_fn: Callable[[str], Any] | None = None,
    ) -> None:
        """``on_assign(capture id)``: opens Assign; False = that capture is not on
        this PC, a text = why nothing opened. ``episode_fn(capture id)``: the
        name-checked capture or None (also used by the map markers, via the store)."""
        self._parent = parent
        self.store = store
        if episode_fn is not None:
            store.episode_fn = episode_fn
        self._on_assign = on_assign
        self._copy_cb = copy_cb
        self._before = before
        self._on_show_map = on_show_map
        self._on_remove = on_remove
        self._on_mute = on_mute
        self._on_change = on_change
        self._system_info_fn = system_info_fn
        self._jumps_fn = jumps_fn
        self._context_fn = context_fn
        self._has_room = False
        self._refresh_after: str | None = None
        self._age_after: str | None = None
        self._iid_to_entry: dict[str, tuple[str, Any]] = {}
        self._rendered_ids: list[str] = []
        self._selected_id: str | None = None
        self._merged_by_sys: dict[str, dict[str, Any]] = {}
        self._detail_shown_id: str | None = None
        self._detail_shown_text: str = ""
        self._destroyed = False

        self.frame = tk.LabelFrame(
            parent,
            text="Fleet intel reports",
            font=("Consolas", 10, "bold"),
            fg=FG_ACCENT,
            bg=BG_PANEL,
            bd=1,
            relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )

        self.toolbar_frame = tk.Frame(self.frame, bg=BG_PANEL)
        self.toolbar_frame.pack(fill=tk.X, padx=6, pady=(2, 2))
        # Buttons first: a narrow panel cuts the count, never a button.
        self._btn_copy = ttk.Button(
            self.toolbar_frame, text="Copy summary", style="Dark.TButton",
            state=tk.DISABLED, command=self._on_copy,
        )
        self._btn_copy.pack(side=tk.RIGHT)
        self._btn_assign = ttk.Button(
            self.toolbar_frame, text="Assign EWAR / tackle…", style="Dark.TButton",
            state=tk.DISABLED, command=self._on_assign_click,
        )
        self._btn_assign.pack(side=tk.RIGHT, padx=(0, 6))
        self._lbl_count = tk.Label(
            self.toolbar_frame, text="No reports yet.", font=("Consolas", 8),
            fg=FG_DIM, bg=BG_PANEL, anchor="w",
        )
        self._lbl_count.pack(side=tk.LEFT)
        # Why "Assign" could not open; packed only while it has something to say.
        self._lbl_msg = tk.Label(
            self.frame, text="", font=("Consolas", 9), fg=FG_ORANGE, bg=BG_PANEL,
            anchor="w", justify=tk.LEFT, wraplength=740,
        )
        self._lbl_msg.bind(
            "<Configure>", lambda e: self._lbl_msg.configure(wraplength=max(260, e.width - 6)))

        tree_wrap = tk.Frame(self.frame, bg=BG_PANEL)
        tree_wrap.pack(fill=tk.X, padx=6, pady=(0, 4))
        self._tree_wrap = tree_wrap
        self._tree = ttk.Treeview(
            tree_wrap,
            columns=("age", "system", "local", "dscan", "capture", "sender"),
            show="headings",
            height=5,
            style="Dark.Treeview",
            selectmode="browse",
        )
        self._tree.heading("age", text="Age")
        self._tree.heading("system", text="System")
        self._tree.heading("local", text="Local")
        self._tree.heading("dscan", text="D-scan")
        self._tree.heading("capture", text="Capture")
        self._tree.heading("sender", text="From")
        self._tree.column("age", width=50, minwidth=42, stretch=False, anchor="w")
        self._tree.column("system", width=100, minwidth=70, stretch=False, anchor="w")
        self._tree.column("local", width=140, minwidth=110, stretch=True, anchor="w")
        self._tree.column("dscan", width=125, minwidth=100, stretch=True, anchor="w")
        self._tree.column("capture", width=180, minwidth=110, stretch=False, anchor="w")
        self._tree.column("sender", width=120, minwidth=85, stretch=False, anchor="w")
        sb = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self._tree.yview)
        self._tree.configure(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self._tree.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._tree.bind("<<TreeviewSelect>>", self._on_select)
        self._tree.bind("<Double-1>", self._on_double_click)

        # Detail pane shown only when a report row is clicked.
        self.detail_frame = tk.Frame(self.frame, bg=BG_PANEL)
        self._detail_meta = tk.Label(
            self.detail_frame, text="", font=("Consolas", 8, "bold"),
            fg=FG_ACCENT, bg=BG_PANEL, anchor="w", justify=tk.LEFT, wraplength=740,
        )
        self._detail_meta.pack(fill=tk.X, padx=6, pady=(0, 2))
        self._detail_headline = tk.Label(
            self.detail_frame, text="", font=("Consolas", 9, "bold"),
            fg=FG_TEXT, bg=BG_PANEL, anchor="w", justify=tk.LEFT, wraplength=740,
        )
        self._detail_headline.pack(fill=tk.X, padx=6, pady=(0, 2))
        # AO7: 12-line scrollable detail box (headline shown once above, not duplicated).
        detail_wrap = tk.Frame(self.detail_frame, bg=BG_PANEL)
        self._detail_wrap = detail_wrap
        detail_wrap.pack(fill=tk.X, padx=6, pady=(0, 3))
        def _sync_detail_wrap(event: Any) -> None:
            if event.widget is not self.detail_frame:
                return
            wl = max(260, int(event.width) - 20)
            try:
                self._detail_meta.configure(wraplength=wl)
                self._detail_headline.configure(wraplength=wl)
            except tk.TclError:
                pass
        self.detail_frame.bind("<Configure>", _sync_detail_wrap, add="+")
        self._detail_text = tk.Text(
            detail_wrap, height=12, font=("Consolas", 9),
            bg=BG_ENTRY, fg=FG_TEXT, relief=tk.RIDGE, bd=1,
            wrap=tk.WORD, state=tk.DISABLED,
        )
        detail_sb = ttk.Scrollbar(detail_wrap, orient=tk.VERTICAL, command=self._detail_text.yview)
        self._detail_text.configure(yscrollcommand=detail_sb.set)
        self._detail_text.pack(side=tk.LEFT, fill=tk.X, expand=True)
        detail_sb.pack(side=tk.RIGHT, fill=tk.Y)

        btn_row = tk.Frame(self.detail_frame, bg=BG_PANEL)
        btn_row.pack(fill=tk.X, padx=6, pady=(0, 4))
        self._btn_show_map = ttk.Button(
            btn_row, text="Show on map", style="Dark.TButton",
            command=self._on_show_map_click,
        )
        self._btn_show_map.pack(side=tk.LEFT, padx=(0, 6))
        self._btn_remove = ttk.Button(
            btn_row, text="Remove", style="Dark.TButton",
            command=self._on_remove_click,
        )
        self._btn_remove.pack(side=tk.LEFT, padx=(0, 6))
        self._btn_mute = ttk.Button(
            btn_row, text="Mute sender", style="Dark.TButton",
            command=self._on_mute_click,
        )
        self._btn_mute.pack(side=tk.LEFT)

        self.frame.bind("<Destroy>", self._on_destroy, add="+")
        self.refresh()

    def exists(self) -> bool:
        if self._destroyed:
            return False
        try:
            return bool(self.frame.winfo_exists())
        except tk.TclError:
            return False

    def set_has_room(self, has_room: bool) -> None:
        self._has_room = bool(has_room)
        self._sync_visibility()

    def _sync_visibility(self) -> None:
        if not self.exists():
            return
        should_show = self._has_room or (len(self.store) > 0)
        try:
            shown = bool(self.frame.winfo_manager())
            if should_show and not shown:
                kw: dict[str, Any] = {"fill": tk.X, "padx": 10, "pady": (2, 5)}
                if self._before is not None and self._before.winfo_exists():
                    kw["before"] = self._before
                self.frame.pack(**kw)
            elif not should_show and shown:
                self.frame.pack_forget()
                try:
                    self._parent.configure(height=1)
                except tk.TclError:
                    pass
        except tk.TclError:
            pass

    def schedule_refresh(self) -> None:
        if not self.exists() or self._refresh_after is not None:
            return
        try:
            self._refresh_after = self.frame.after(REFRESH_COALESCE_MS, self._flush_refresh)
        except tk.TclError:
            self._refresh_after = None

    def _flush_refresh(self) -> None:
        self._refresh_after = None
        self.refresh()

    def _merge_kwargs(self) -> dict[str, Any]:
        if callable(self._context_fn):
            try:
                ctx = self._context_fn()
                if isinstance(ctx, dict):
                    return dict(ctx)
            except Exception:
                pass
        return {}

    def select_system(self, system_name: str) -> bool:
        """Select and open the merged structured report for ``system_name`` (map click)."""
        target = str(system_name or "").strip().casefold()
        if not target or not self.exists():
            return False
        self.refresh()
        entry_id = f"sys:{target}"
        for iid, (kind, payload) in self._iid_to_entry.items():
            if kind == "merged" and str(payload).casefold() == target:
                try:
                    self._tree.selection_set(iid)
                    self._tree.see(iid)
                except tk.TclError:
                    pass
                if entry_id != self._selected_id:
                    self._show_message("")
                self._selected_id = entry_id
                m = self._merged_by_sys.get(target)
                if m is not None:
                    self._show_merged_detail(m, time.time())
                    return True
        return False

    def refresh(self, now: float | None = None) -> None:
        if not self.exists():
            return
        now_ts = time.time() if now is None else float(now)
        mkw = self._merge_kwargs()
        merged_list = self.store.merged_systems(now=now_ts, **mkw)
        legacy_list = [r for r in self.store.list_reports(now_ts) if r.kind != "intel_report"]
        self._merged_by_sys = {
            str(m.get("system") or "").casefold(): m for m in merged_list
        }
        # A capture that also arrived inside a report shown above has its row there.
        in_reports = {m["capture"]["episode_id"] for m in merged_list if m.get("capture")} - {""}
        legacy_list = [r for r in legacy_list if r.extra.get("episode_id") not in in_reports]
        self._sync_visibility()

        rows: list[tuple[str, str, Any, tuple[str, str, str, str, str, str]]] = []
        for m in merged_list:
            sys_name = sanitize_single_line(m.get("system") or "(unknown)", 40)
            sys_cf = sys_name.casefold()
            eid = f"sys:{sys_cf}"
            scouts = list(m.get("confirmed_scouts") or ())
            sender_txt = sanitize_single_line(m.get("scout") or "Scout", 32)
            if len(scouts) >= 2:
                sender_txt = f"{sender_txt}  ({len(scouts)} scouts)"
            loc_txt = format_local_short(m.get("local"))
            ds_txt = format_dscan_short(m.get("dscan"))
            cap_txt = format_capture_short(m.get("capture"))
            if _parts_split_ages(m):
                lts = m.get("local_ts")
                dts = m.get("dscan_ts")
                if lts is not None and loc_txt != "-":
                    loc_txt = f"{loc_txt} ({format_age(float(lts), now_ts)})"
                if dts is not None and ds_txt != "-":
                    ds_txt = f"{ds_txt} ({format_age(float(dts), now_ts)})"
                if m.get("capture_ts") is not None:
                    cap_txt = f"{cap_txt} ({format_age(float(m['capture_ts']), now_ts)})"
            if m.get("incomplete"):
                loc_txt = f"{loc_txt} [partial]" if loc_txt != "-" else "[partial]"
            sys_disp = sys_name
            if callable(self._system_info_fn):
                try:
                    _reg, on_map = self._system_info_fn(sys_name)
                    if not on_map:
                        sys_disp = f"{sys_name} *"
                except Exception:
                    pass
            rows.append((eid, "merged", sys_cf, (
                format_age(float(m["ts"]), now_ts),
                sys_disp,
                loc_txt,
                ds_txt,
                cap_txt,
                sender_txt,
            )))

        for r in legacy_list:
            eid = f"leg:{id(r.key)}:{r.key}"
            text = r.preview_text(LIST_PREVIEW_MAX_LEN)
            cap_txt = "-"
            if r.kind == "episode":
                # The column is called "Capture" already.
                cap_txt = self._episode_row_texts(r)[0].removeprefix("Capture, ")
                text = "-"
            rows.append((eid, "legacy", r.key, (
                format_age(r.ts, now_ts),
                sanitize_single_line(r.system, 40) or "-",
                text,
                "-",
                cap_txt,
                sanitize_single_line(r.scout, 40),
            )))

        new_ids = [row[0] for row in rows]
        try:
            # AH7: If row ordering is unchanged, update ONLY ages in place
            # so a reading scroll position never jumps back to the top.
            if new_ids == self._rendered_ids and self._rendered_ids:
                for idx, (eid, kind, payload, vals) in enumerate(rows):
                    iid = f"fir:{idx}"
                    if self._tree.exists(iid):
                        self._tree.set(iid, "age", vals[0])
                        self._tree.set(iid, "capture", vals[4])
                        if kind == "merged":
                            self._tree.set(iid, "local", vals[2])
                            self._tree.set(iid, "dscan", vals[3])
                            self._tree.set(iid, "sender", vals[5])
                if self._selected_id is not None:
                    self._refresh_selected_detail(now_ts)
            else:
                self._tree.delete(*self._tree.get_children(""))
                self._iid_to_entry.clear()
                self._rendered_ids = list(new_ids)
                restore_iid = None
                for idx, (eid, kind, payload, vals) in enumerate(rows):
                    iid = f"fir:{idx}"
                    self._iid_to_entry[iid] = (kind, payload)
                    self._tree.insert("", tk.END, iid=iid, values=vals)
                    if self._selected_id is not None and eid == self._selected_id:
                        restore_iid = iid
                n_sys = len(merged_list)
                n_leg = len(legacy_list)
                if n_sys == 0 and n_leg == 0:
                    self._lbl_count.configure(text="No reports yet.", fg=FG_DIM)
                else:
                    parts = []
                    if n_sys:
                        parts.append(f"{n_sys} system" + ("s" if n_sys != 1 else "") + " (last 24 h)")
                    if n_leg:
                        parts.append(f"{n_leg} note" + ("s" if n_leg != 1 else "") + " (last 30 m)")
                    self._lbl_count.configure(text=" · ".join(parts), fg=FG_DIM)
                if restore_iid is not None:
                    self._tree.selection_set(restore_iid)
                    self._refresh_selected_detail(now_ts)
                else:
                    self._selected_id = None
                    self._hide_detail()
        except tk.TclError:
            return
        if rows:
            self._schedule_age_tick()
        else:
            self._cancel_age_tick()

    def _refresh_selected_detail(self, now_ts: float) -> None:
        sid = self._selected_id
        if not sid:
            self._hide_detail()
            return
        if sid.startswith("sys:"):
            m = self._merged_by_sys.get(sid[4:])
            if m is not None:
                self._show_merged_detail(m, now_ts)
            else:
                self._hide_detail()
            return
        for _iid, (kind, payload) in self._iid_to_entry.items():
            if kind == "legacy" and f"leg:{id(payload)}:{payload}" == sid:
                rep = self.store.get(payload)
                if rep is not None:
                    self._show_legacy_detail(rep, now_ts)
                    return
        self._hide_detail()

    def _on_select(self, _event: Any = None) -> None:
        try:
            sel = self._tree.selection()
        except tk.TclError:
            return
        if not sel:
            self._selected_id = None
            self._hide_detail()
            return
        entry = self._iid_to_entry.get(sel[0])
        if entry is None:
            self._hide_detail()
            return
        kind, payload = entry
        now_ts = time.time()
        if self._entry_id(kind, payload) != self._selected_id:
            self._show_message("")          # it was about the row selected before
        if kind == "merged":
            self._selected_id = f"sys:{payload}"
            m = self._merged_by_sys.get(str(payload))
            if m is not None:
                self._show_merged_detail(m, now_ts)
            else:
                self._hide_detail()
        else:
            self._selected_id = f"leg:{id(payload)}:{payload}"
            rep = self.store.get(payload)
            if rep is not None:
                self._show_legacy_detail(rep, now_ts)
            else:
                self._hide_detail()

    @staticmethod
    def _entry_id(kind: str, payload: Any) -> str:
        return f"sys:{payload}" if kind == "merged" else f"leg:{id(payload)}:{payload}"

    def _episode_row_texts(self, rep: FleetIntelReport) -> tuple[str, str]:
        """``(headline, detail)`` of an ``episode`` row, from the capture as it is
        now: a later name check changes the counts."""
        ep = self.store.episode(str(rep.extra.get("episode_id") or ""))
        if ep is None:
            return rep.summary, rep.full_text()
        headline, detail, _n = _episode_texts(ep)
        return headline, detail

    def _legacy_text(self, rep: FleetIntelReport) -> str:
        return self._episode_row_texts(rep)[1] if rep.kind == "episode" else rep.full_text()

    # -- Assign from a report ---------------------------------------------------
    def _selected_capture(self) -> tuple[str, float, str] | None:
        """``(capture id, epoch seconds, scout)`` of the selected row, if any."""
        sid = self._selected_id or ""
        if sid.startswith("sys:"):
            m = self._merged_by_sys.get(sid[4:]) or {}
            ep_id = str((m.get("capture") or {}).get("episode_id") or "")
            return (ep_id, float(m["capture_ts"]), str(m["capture_scout"])) if ep_id else None
        _sys, _scout, key = self._current_sys_and_scout()
        rep = self.store.get(key) if key is not None else None
        ep_id = str(rep.extra.get("episode_id") or "") if rep is not None else ""
        return (ep_id, rep.ts, rep.scout) if ep_id else None

    def _sync_assign_btn(self) -> None:
        on = callable(self._on_assign) and self._selected_capture() is not None
        self._btn_assign.configure(state=(tk.NORMAL if on else tk.DISABLED))

    def _on_assign_click(self) -> None:
        cap = self._selected_capture()
        if cap is None or not callable(self._on_assign):
            return
        ep_id, ts, scout = cap
        res = self._on_assign(ep_id)
        if isinstance(res, str):
            self._show_message(res)
        elif res:
            self._show_message("")
        elif time.time() - ts < CAPTURE_SETTLE_S:
            self._show_message("This capture is still being checked. Try again in a moment.")
        else:
            # An episode row's sender is its source: "[HUB] Name - where - system".
            who = sanitize_single_line(scout.removeprefix("[HUB] ").split(" - ")[0], 40)
            who = who or "the scout"
            self._show_message("This capture is not on this PC any more. "
                               f"Ask {who} to send a new one.")

    def _on_double_click(self, event: Any) -> str | None:
        iid = self._tree.identify_row(event.y)
        if not iid or self._tree.identify_region(event.x, event.y) != "cell":
            return None
        if iid not in self._tree.selection():
            self._tree.selection_set(iid)
        self._on_select()
        self._on_assign_click()
        return "break"

    def _show_message(self, text: str) -> None:
        try:
            self._lbl_msg.configure(text=text)
            shown = bool(self._lbl_msg.winfo_manager())
            if text and not shown:
                self._lbl_msg.pack(fill=tk.X, padx=6, pady=(0, 3), before=self._tree_wrap)
            elif shown and not text:
                self._lbl_msg.pack_forget()
        except tk.TclError:
            pass

    def _show_merged_detail(self, m: dict[str, Any], now_ts: float) -> None:
        if not self.exists():
            return
        sys_name = sanitize_single_line(m.get("system") or "Unknown system", 60)
        region = ""
        on_map = True
        if callable(self._system_info_fn):
            try:
                region, on_map = self._system_info_fn(sys_name)
            except Exception:
                region, on_map = "", True
        meta_bits = [sys_name]
        if region:
            meta_bits.append(sanitize_single_line(region, 40))
        if not on_map:
            meta_bits.append("not on map")
        elif callable(self._jumps_fn):
            try:
                j = self._jumps_fn(sys_name)
                if j is not None:
                    meta_bits.append(f"{j} jump" + ("s" if j != 1 else ""))
            except Exception:
                pass
        meta_bits.append(f"{format_age(float(m['ts']), now_ts)} ago")
        scouts = list(m.get("confirmed_scouts") or ())
        if len(scouts) >= 2:
            meta_bits.append("confirmed by " + ", ".join(sanitize_single_line(s, 32) for s in scouts))
        else:
            meta_bits.append(f"from {sanitize_single_line(m.get('scout') or 'Scout', 40)}")
        eid = f"sys:{sys_name.casefold()}"
        headline = format_headline(m, now=now_ts)
        full_txt = format_full_detail_text(m, now=now_ts, include_headline=False)
        try:
            self._detail_meta.configure(text=" · ".join(meta_bits))
            self._detail_headline.configure(text=headline)
            if not self._detail_headline.winfo_manager():
                dw = getattr(self, "_detail_wrap", None)
                if dw is not None and dw.winfo_exists():
                    self._detail_headline.pack(fill=tk.X, padx=6, pady=(0, 2), before=dw)
                else:
                    self._detail_headline.pack(fill=tk.X, padx=6, pady=(0, 2))
            if eid != self._detail_shown_id or full_txt != self._detail_shown_text:
                self._detail_text.configure(state=tk.NORMAL)
                self._detail_text.delete("1.0", tk.END)
                self._detail_text.insert("1.0", full_txt)
                self._detail_text.configure(state=tk.DISABLED)
                self._detail_shown_id = eid
                self._detail_shown_text = full_txt
            self._btn_copy.configure(state=tk.NORMAL)
            self._sync_assign_btn()
            self._btn_show_map.configure(state=(tk.NORMAL if on_map else tk.DISABLED))
            self._btn_remove.configure(state=tk.NORMAL)
            self._btn_mute.configure(state=tk.NORMAL)
            if not self.detail_frame.winfo_manager():
                self.detail_frame.pack(fill=tk.X)
        except tk.TclError:
            pass

    def _show_legacy_detail(self, rep: FleetIntelReport, now_ts: float) -> None:
        if not self.exists():
            return
        on_map = bool(rep.system)
        if on_map and callable(self._system_info_fn):
            try:
                _reg, on_map = self._system_info_fn(rep.system)
            except Exception:
                on_map = bool(rep.system)
        try:
            sys_part = sanitize_single_line(rep.system, 60) or "Unknown system"
            meta = f"{sys_part} · {format_age(rep.ts, now_ts)} ago · from {sanitize_single_line(rep.scout, 60)}"
            self._detail_meta.configure(text=meta)
            self._detail_headline.configure(text="")
            if self._detail_headline.winfo_manager():
                self._detail_headline.pack_forget()
            full_txt = sanitize_plain_text(self._legacy_text(rep), DETAIL_MAX_LEN)
            eid = f"leg:{id(rep.key)}:{rep.key}"
            if eid != self._detail_shown_id or full_txt != self._detail_shown_text:
                self._detail_text.configure(state=tk.NORMAL)
                self._detail_text.delete("1.0", tk.END)
                self._detail_text.insert("1.0", full_txt)
                self._detail_text.configure(state=tk.DISABLED)
                self._detail_shown_id = eid
                self._detail_shown_text = full_txt
            self._btn_copy.configure(state=tk.NORMAL)
            self._sync_assign_btn()
            self._btn_show_map.configure(state=(tk.NORMAL if on_map else tk.DISABLED))
            self._btn_remove.configure(state=tk.NORMAL)
            self._btn_mute.configure(state=tk.NORMAL)
            if not self.detail_frame.winfo_manager():
                self.detail_frame.pack(fill=tk.X)
        except tk.TclError:
            pass

    def _hide_detail(self) -> None:
        self._detail_shown_id = None
        self._detail_shown_text = ""
        self._show_message("")
        try:
            if self.detail_frame.winfo_manager():
                self.detail_frame.pack_forget()
            self._btn_copy.configure(state=tk.DISABLED)
            self._btn_assign.configure(state=tk.DISABLED)
        except tk.TclError:
            pass

    def _current_sys_and_scout(self) -> tuple[str, str, tuple[Any, ...] | None]:
        sid = self._selected_id
        if not sid:
            return ("", "", None)
        if sid.startswith("sys:"):
            m = self._merged_by_sys.get(sid[4:])
            if m is not None:
                return (str(m.get("system") or ""), str(m.get("scout") or ""), None)
        for _iid, (kind, payload) in self._iid_to_entry.items():
            if kind == "legacy" and f"leg:{id(payload)}:{payload}" == sid:
                rep = self.store.get(payload)
                if rep is not None:
                    return (rep.system, rep.scout, rep.key)
        return ("", "", None)

    def _on_copy(self) -> None:
        sid = self._selected_id
        if not sid:
            return
        if sid.startswith("sys:"):
            m = self._merged_by_sys.get(sid[4:])
            if m is None:
                return
            text = f"{m.get('system', '')}: {format_full_detail_text(m)}"
        else:
            _s, _sc, key = self._current_sys_and_scout()
            rep = self.store.get(key) if key is not None else None
            if rep is None:
                return
            header = " | ".join(
                p for p in (sanitize_single_line(rep.system, 60), sanitize_single_line(rep.scout, 60)) if p
            )
            body = self._legacy_text(rep)
            text = f"{header}: {body}" if header else body
        if callable(self._copy_cb):
            self._copy_cb(text)
            return
        try:
            self.frame.clipboard_clear()
            self.frame.clipboard_append(text)
        except tk.TclError:
            pass

    def _on_show_map_click(self) -> None:
        sys_name, _sc, _key = self._current_sys_and_scout()
        if sys_name and callable(self._on_show_map):
            self._on_show_map(sys_name)

    def _on_remove_click(self) -> None:
        sys_name, _sc, key = self._current_sys_and_scout()
        if key is not None:
            self.store.remove_key(key)
        elif sys_name:
            cap = self._selected_capture()
            self.store.remove_system(sys_name)
            if cap is not None:             # its own row, hidden while the report showed it
                self.store.remove_key(("episode", cap[0]))
        else:
            return
        self._selected_id = None
        if callable(self._on_remove):
            self._on_remove(sys_name, key)
        if callable(self._on_change):
            self._on_change()
        self.refresh()

    def _on_mute_click(self) -> None:
        _sys_name, scout, _key = self._current_sys_and_scout()
        if scout and callable(self._on_mute):
            self._on_mute(scout)

    def _schedule_age_tick(self) -> None:
        if not self.exists() or self._age_after is not None:
            return
        try:
            self._age_after = self.frame.after(AGE_REFRESH_MS, self._on_age_tick)
        except tk.TclError:
            self._age_after = None

    def _cancel_age_tick(self) -> None:
        aid = self._age_after
        self._age_after = None
        if aid is not None:
            try:
                self.frame.after_cancel(aid)
            except tk.TclError:
                pass

    def _on_age_tick(self) -> None:
        self._age_after = None
        if not self.exists():
            return
        self.refresh()

    def _on_destroy(self, event: Any = None) -> None:
        if event is not None and event.widget is not self.frame:
            return
        self._destroyed = True
        if self._refresh_after is not None:
            try:
                self.frame.after_cancel(self._refresh_after)
            except tk.TclError:
                pass
            self._refresh_after = None
        self._cancel_age_tick()
