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
    FG_TEXT,
    FG_WHITE,
)

MAX_REPORTS = 50
MAX_PERSISTED_REPORTS = 200
TTL_SECONDS = 1800.0
PERSIST_TTL_SECONDS = 86_400.0
CONFIRM_WINDOW_S = 180.0
AFF_CACHE_TTL_S = 86_400.0
AFF_BREAKER_THRESHOLD = 3
AFF_BREAKER_COOLDOWN_S = 60.0
AFF_BATCH_SIZE = 500
LIST_PREVIEW_MAX_LEN = 120
REFRESH_COALESCE_MS = 80
AGE_REFRESH_MS = 15_000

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
    """Human compact age like ``<1 m`` or ``4 m``."""
    age = max(0.0, float(now) - float(ts))
    if age < 60.0:
        return "<1 m"
    return f"{int(age // 60)} m"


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
        self._save_lock = threading.Lock()
        self._save_timer: threading.Timer | None = None
        self._save_path: str = ""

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
        try:
            hostiles = list(ep.hostiles())
        except Exception:
            hostiles = list(getattr(ep, "pilots", ()) or ())
        headline = f"Capture, {len(hostiles)} hostile(s)"
        lines = [headline]
        for p in hostiles:
            pname = sanitize_single_line(getattr(p, "name", ""), 80)
            pship = sanitize_single_line(getattr(p, "ship", ""), 60)
            if pname:
                lines.append(f"{pname} - {pship}" if pship else pname)
        detail = sanitize_plain_text("\n".join(lines), 4000)
        key = ("episode", ep_id) if ep_id else ("episode_ts", round(ts, 3), scout.casefold())
        rec = FleetIntelReport(
            key=key,
            ts=ts,
            scout=scout,
            system=system,
            summary=headline,
            kind="episode",
            detail=detail,
            extra={"episode_id": ep_id, "hostile_count": len(hostiles)},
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
        rid = sanitize_single_line(item.get("report_id") or "", 40)
        if not rid:
            return (None, False)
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
            pcnt = len(raw_cap.get("pilots") or ())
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
        with self._lock:
            for k, v in aff_map.items():
                if not k or not isinstance(v, dict):
                    continue
                cf = str(k).strip().casefold()
                if self._affiliations.get(cf) != v:
                    self._affiliations[cf] = dict(v)
                    updated += 1
            if updated:
                self._rev += 1
                self._aff_rev += 1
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
        fleet_ship_counts: dict[str, int] | None = None,
        catalog: Any = None,
        max_age_s: float | None = None,
    ) -> list[dict[str, Any]]:
        """Merge structured ``intel_report`` entries per system (memoized by store rev).

        - Newest Local and newest D-scan each count (NEVER sums two scouts!).
        - Distinct scouts reporting within 180 s count toward ``confirmed_scouts``.
        - Friendly pilots (own fleet / own alliance / blue standings) are separated
          from hostile top 3; unresolved names are counted as ``unknown``, never hostile.
        - When FC's fleet is in the same system, subtracts ``fleet_ship_counts`` from D-scan.
        - ``max_age_s`` optionally restricts reports (e.g. 1800 s for the map layer).
        """
        now_ts = time.time() if now is None else float(now)
        f_ids = frozenset(int(x) for x in (friendly_ids or ()))
        fleet_cf = frozenset(str(n).strip().casefold() for n in (fleet_pilot_names or ()) if str(n).strip())
        fleet_sys_cf = str(fleet_system or "").strip().casefold()
        fleet_ships_cf = tuple(sorted(
            (str(k).strip().casefold(), max(0, int(v))) for k, v in (fleet_ship_counts or {}).items()
        ))
        cache_key = (f_ids, own_alliance_id, fleet_cf, fleet_sys_cf, fleet_ships_cf, id(catalog))

        with self._lock:
            self._prune_locked(now_ts)
            structured = [r for r in self._by_key.values() if r.kind == "intel_report"]
            if max_age_s is not None:
                cutoff = now_ts - max(0.0, float(max_age_s))
                structured = [r for r in structured if r.ts >= cutoff]
            aff_rev = self._aff_rev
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
            # AN4: Per-system cache keyed by in-window report tuple + context + aff rev.
            # Works identically with max_age_s=1800 (map) and max_age_s=None (tab).
            sig = (
                tuple((r.key, r.ts, bool(r.extra.get("incomplete", False))) for r in reps),
                cache_key,
                aff_rev,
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
                sub = dict(fleet_ships_cf) if (fleet_sys_cf and newest.system.casefold() == fleet_sys_cf) else {}
                dscan_breakdown = _summarize_dscan(
                    newest_dscan.extra["dscan"],
                    subtract_ships_cf=sub,
                    catalog=catalog,
                )

            entry = {
                "system": sys_name,
                "ts": newest.ts,
                "age_s": max(0.0, now_ts - newest.ts),
                "scout": newest.scout,
                "note": newest.extra.get("note", ""),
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
            }
            with self._lock:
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
        return {"v": 2, "affiliations": shared_aff, "reports": entries}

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

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_key)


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
    corps_by_alliance: dict[str, Counter[str]] = defaultdict(Counter)

    for nm in names:
        cf = nm.casefold()
        aff = affiliations.get(cf)
        if not aff:
            if cf in fleet_pilot_names:
                friendly_count += 1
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
        if is_friendly:
            friendly_count += 1
            continue
        hostile_count += 1
        ally_label = sanitize_single_line(
            aff.get("alliance_ticker") or aff.get("alliance_name") or aff.get("corporation_name") or "No Alliance",
            32,
        ) or "No Alliance"
        corp_label = sanitize_single_line(aff.get("corporation_name") or "", 40)
        alliances[ally_label] += 1
        if corp_label:
            corps_by_alliance[ally_label][corp_label] += 1

    top_alliances = alliances.most_common()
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
    }


def _summarize_dscan(
    dscan: dict[str, Any],
    *,
    subtract_ships_cf: dict[str, int],
    catalog: Any = None,
) -> dict[str, Any]:
    remaining_sub = dict(subtract_ships_cf)
    ships_out: Counter[str] = Counter()
    classes_out: Counter[str] = Counter()
    capsules = 0
    for entry in dscan.get("ships") or ():
        if not isinstance(entry, dict):
            continue
        name = sanitize_single_line(entry.get("ship") or "", 80)
        cnt = max(0, int(entry.get("count", 0) or 0))
        if not name or cnt <= 0:
            continue
        if entry.get("is_capsule"):
            capsules += cnt
            continue
        key_cf = name.casefold()
        sub = min(cnt, remaining_sub.get(key_cf, 0))
        if sub:
            remaining_sub[key_cf] -= sub
            cnt -= sub
        if cnt <= 0:
            continue
        ships_out[name] += cnt
        cls_name = "Other"
        if catalog is not None and hasattr(catalog, "group_of"):
            tid = int(entry.get("type_id", 0) or 0)
            if tid:
                gid = catalog.group_of(tid, offline=True)
                if gid is not None:
                    cls_name = type_catalog.SHIP_GROUP_NAMES.get(gid, "Other")
        classes_out[cls_name] += cnt
    total_ships = sum(ships_out.values())
    return {
        "total_ships": total_ships,
        "capsules": capsules,
        "omitted": max(0, int(dscan.get("omitted", 0) or 0)),
        "by_ship": ships_out.most_common(),
        "by_class": classes_out.most_common(),
    }


def format_local_short(local: dict[str, Any] | None) -> str:
    if not local:
        return "-"
    parts = [f"{cnt} {a['label']}" for a in (local.get("alliances") or ())[:3] for cnt in (a["count"],)]
    if not parts:
        unk = int(local.get("unknown", 0) or 0)
        if unk:
            parts.append(f"{unk} unknown")
    text = " · ".join(parts) if parts else f"{int(local.get('total', 0) or 0)} pilots"
    fr = int(local.get("friendly", 0) or 0)
    if fr:
        text += f"  (+{fr})"
    return text


def format_dscan_short(dscan: dict[str, Any] | None) -> str:
    if not dscan:
        return "-"
    top = [f"{cnt} {nm}" for nm, cnt in (dscan.get("by_ship") or ())[:3]]
    caps = int(dscan.get("capsules", 0) or 0)
    if not top and caps:
        return f"{caps} Capsule"
    return " · ".join(top) if top else f"{int(dscan.get('total_ships', 0) or 0)} ships"


def format_headline(merged_sys: dict[str, Any]) -> str:
    bits: list[str] = []
    loc = merged_sys.get("local")
    if loc:
        hostile = int(loc.get("hostile", 0) or 0)
        unk = int(loc.get("unknown", 0) or 0)
        top_a = (loc.get("alliances") or [None])[0]
        if hostile and top_a:
            bits.append(f"About {hostile} hostiles, mostly {top_a['label']}")
        elif unk:
            bits.append(f"{int(loc.get('total', 0) or 0)} in Local ({unk} unknown)")
        else:
            bits.append(f"{int(loc.get('total', 0) or 0)} in Local")
    ds = merged_sys.get("dscan")
    if ds:
        tot = int(ds.get("total_ships", 0) or 0)
        top_s = (ds.get("by_ship") or [None])[0]
        if top_s:
            bits.append(f"{tot} ships on scan ({top_s[1]} {top_s[0]})")
        else:
            bits.append(f"{tot} ships on scan")
    return "; ".join(bits) + "." if bits else "No details."


def format_hover_lines(merged_sys: dict[str, Any], *, now: float | None = None) -> list[str]:
    now_ts = time.time() if now is None else float(now)
    age_s = max(0.0, now_ts - float(merged_sys.get("ts", now_ts)))
    age_txt = "<1 min ago" if age_s < 60.0 else f"{int(age_s // 60)} min ago"
    lines = [f"{merged_sys.get('system', '?')} · {age_txt} · {merged_sys.get('scout', 'Scout')}"]
    loc = merged_sys.get("local")
    if loc:
        fr = int(loc.get("friendly", 0) or 0)
        fr_txt = f"  (+{fr} friendly)" if fr else ""
        lines.append(f"Local {int(loc.get('total', 0) or 0)}: {format_local_short(loc).split('  (+')[0]}{fr_txt}")
    ds = merged_sys.get("dscan")
    if ds:
        lines.append(f"D-scan {int(ds.get('total_ships', 0) or 0)}: {format_dscan_short(ds)}")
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


class FleetIntelReportsPanel:
    """Compact auto-showing block at the top of FCTool's Intelligence tab."""

    def __init__(
        self,
        parent: tk.Misc,
        store: FleetIntelReportStore,
        *,
        copy_cb: Callable[[str], Any] | None = None,
        before: tk.Widget | None = None,
    ) -> None:
        self._parent = parent
        self.store = store
        self._copy_cb = copy_cb
        self._before = before
        self._has_room = False
        self._refresh_after: str | None = None
        self._age_after: str | None = None
        self._iid_to_key: dict[str, tuple[Any, ...]] = {}
        self._rendered_keys: list[tuple[Any, ...]] = []
        self._selected_key: tuple[Any, ...] | None = None
        self._detail_shown_key: tuple[Any, ...] | None = None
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

        # Extension toolbar (Step 4 can add controls here).
        self.toolbar_frame = tk.Frame(self.frame, bg=BG_PANEL)
        self.toolbar_frame.pack(fill=tk.X, padx=6, pady=(2, 2))
        self._lbl_count = tk.Label(
            self.toolbar_frame, text="No reports yet.", font=("Consolas", 8),
            fg=FG_DIM, bg=BG_PANEL, anchor="w",
        )
        self._lbl_count.pack(side=tk.LEFT)
        self._btn_copy = ttk.Button(
            self.toolbar_frame, text="Copy", style="Dark.TButton",
            state=tk.DISABLED, command=self._on_copy,
        )
        self._btn_copy.pack(side=tk.RIGHT)

        tree_wrap = tk.Frame(self.frame, bg=BG_PANEL)
        tree_wrap.pack(fill=tk.X, padx=6, pady=(0, 4))
        self._tree = ttk.Treeview(
            tree_wrap,
            columns=("age", "system", "report", "sender"),
            show="headings",
            height=5,
            style="Dark.Treeview",
            selectmode="browse",
        )
        self._tree.heading("age", text="Age")
        self._tree.heading("system", text="System")
        self._tree.heading("report", text="Report")
        self._tree.heading("sender", text="From")
        self._tree.column("age", width=56, minwidth=44, stretch=False, anchor="w")
        self._tree.column("system", width=110, minwidth=70, stretch=False, anchor="w")
        self._tree.column("report", width=420, minwidth=140, stretch=True, anchor="w")
        self._tree.column("sender", width=150, minwidth=90, stretch=False, anchor="w")
        sb = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self._tree.yview)
        self._tree.configure(yscrollcommand=sb.set)
        self._tree.pack(side=tk.LEFT, fill=tk.X, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self._tree.bind("<<TreeviewSelect>>", self._on_select)

        # Detail pane shown only when a report row is clicked.
        self.detail_frame = tk.Frame(self.frame, bg=BG_PANEL)
        self._detail_meta = tk.Label(
            self.detail_frame, text="", font=("Consolas", 8, "bold"),
            fg=FG_ACCENT, bg=BG_PANEL, anchor="w", justify=tk.LEFT,
        )
        self._detail_meta.pack(fill=tk.X, padx=6, pady=(0, 2))
        self._detail_text = tk.Text(
            self.detail_frame, height=4, font=("Consolas", 9),
            bg=BG_ENTRY, fg=FG_TEXT, relief=tk.RIDGE, bd=1,
            wrap=tk.WORD, state=tk.DISABLED,
        )
        self._detail_text.pack(fill=tk.X, padx=6, pady=(0, 4))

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

    def refresh(self, now: float | None = None) -> None:
        if not self.exists():
            return
        now_ts = time.time() if now is None else float(now)
        reports = self.store.list_reports(now_ts)
        self._sync_visibility()
        new_keys = [r.key for r in reports]
        try:
            # AH7: If the report list order is unchanged, update ONLY ages in place
            # so a reading scroll position never jumps back to the top.
            if new_keys == self._rendered_keys and self._rendered_keys:
                for idx, r in enumerate(reports):
                    iid = f"fir:{idx}"
                    if self._tree.exists(iid):
                        self._tree.set(iid, "age", format_age(r.ts, now_ts))
                if self._selected_key is not None:
                    rep = self.store.get(self._selected_key)
                    if rep is not None:
                        self._show_detail(rep, now_ts)
            else:
                self._tree.delete(*self._tree.get_children(""))
                self._iid_to_key.clear()
                self._rendered_keys = list(new_keys)
                restore_iid = None
                for idx, r in enumerate(reports):
                    iid = f"fir:{idx}"
                    self._iid_to_key[iid] = r.key
                    vals = (
                        format_age(r.ts, now_ts),
                        sanitize_single_line(r.system, 40) or "-",
                        r.preview_text(LIST_PREVIEW_MAX_LEN),
                        sanitize_single_line(r.scout, 40),
                    )
                    self._tree.insert("", tk.END, iid=iid, values=vals)
                    if self._selected_key is not None and r.key == self._selected_key:
                        restore_iid = iid
                n = len(reports)
                if n == 0:
                    self._lbl_count.configure(text="No reports yet.", fg=FG_DIM)
                elif n == 1:
                    self._lbl_count.configure(text="1 report (last 30 min)", fg=FG_DIM)
                else:
                    self._lbl_count.configure(text=f"{n} reports (last 30 min)", fg=FG_DIM)
                if restore_iid is not None:
                    self._tree.selection_set(restore_iid)
                    self._show_detail(self.store.get(self._selected_key), now_ts)
                else:
                    self._selected_key = None
                    self._hide_detail()
        except tk.TclError:
            return
        if reports:
            self._schedule_age_tick()
        else:
            self._cancel_age_tick()

    def _on_select(self, _event: Any = None) -> None:
        try:
            sel = self._tree.selection()
        except tk.TclError:
            return
        if not sel:
            self._selected_key = None
            self._hide_detail()
            return
        key = self._iid_to_key.get(sel[0])
        self._selected_key = key
        rep = self.store.get(key) if key is not None else None
        if rep is None:
            self._hide_detail()
            return
        self._show_detail(rep, time.time())

    def _show_detail(self, rep: FleetIntelReport | None, now_ts: float) -> None:
        if rep is None or not self.exists():
            self._hide_detail()
            return
        try:
            sys_part = sanitize_single_line(rep.system, 60) or "Unknown system"
            meta = f"{sys_part} · {format_age(rep.ts, now_ts)} ago · from {sanitize_single_line(rep.scout, 60)}"
            self._detail_meta.configure(text=meta)
            full_txt = sanitize_plain_text(rep.full_text(), 4000)
            if rep.key != self._detail_shown_key or full_txt != self._detail_shown_text:
                self._detail_text.configure(state=tk.NORMAL)
                self._detail_text.delete("1.0", tk.END)
                self._detail_text.insert("1.0", full_txt)
                self._detail_text.configure(state=tk.DISABLED)
                self._detail_shown_key = rep.key
                self._detail_shown_text = full_txt
            self._btn_copy.configure(state=tk.NORMAL)
            if not self.detail_frame.winfo_manager():
                self.detail_frame.pack(fill=tk.X)
        except tk.TclError:
            pass

    def _hide_detail(self) -> None:
        self._detail_shown_key = None
        self._detail_shown_text = ""
        try:
            if self.detail_frame.winfo_manager():
                self.detail_frame.pack_forget()
            self._btn_copy.configure(state=tk.DISABLED)
        except tk.TclError:
            pass

    def _on_copy(self) -> None:
        if self._selected_key is None:
            return
        rep = self.store.get(self._selected_key)
        if rep is None:
            return
        header = " | ".join(
            p for p in (
                sanitize_single_line(rep.system, 60),
                sanitize_single_line(rep.scout, 60),
            ) if p
        )
        text = f"{header}: {rep.full_text()}" if header else rep.full_text()
        if callable(self._copy_cb):
            self._copy_cb(text)
            return
        try:
            self.frame.clipboard_clear()
            self.frame.clipboard_append(text)
        except tk.TclError:
            pass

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
