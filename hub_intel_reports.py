"""Fleet intel reports: the store and its texts (FCTool only, no Tk).

Holds quick scout reports, Local / D-scan reports and the report side of
overview captures, summarises them, and merges them per system for the map.
The Intelligence tab's "Fleet Intel" list that shows them is
``fleet_intel_list``.

FCPilot must NEVER import this module.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import re
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable

import app_io
import type_catalog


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
DETAIL_MAX_LEN = 4000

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


#: What FCPilot puts first in the note of a capture it sends late.
_OLD_NOTE = re.compile(r"Captured ((?:[01][0-9]|2[0-3]):[0-5][0-9])(?: EVE time)?, "
                       r"([1-9][0-9]{0,2}) (min|h|d) ago(?:, |\Z)")
_UNIT_S = {"min": 60.0, "h": 3600.0, "d": 86400.0}


def old_capture(note: Any, ts: float) -> tuple[str, float] | None:
    """``(clock time, when it was taken)`` of a capture that was old already
    when it came in at ``ts``, by its note; None for any other note. The note is
    another player's text: only this exact shape counts, and it can only make
    his capture older."""
    m = _OLD_NOTE.match(str(note or ""))
    return (m[1], float(ts) - int(m[2]) * _UNIT_S[m[3]]) if m else None


def captured_text(old: tuple[str, float], now: float) -> str:
    """``Captured 11:45, 2 h ago`` for an :func:`old_capture`."""
    age = max(0.0, float(now) - old[1])
    ago = (f"{int(age // 86400)} d" if age >= 172_800 else
           f"{int(age // 3600)} h" if age >= 7_200 else f"{int(age // 60)} min")
    return f"Captured {old[0]}, {ago} ago"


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


HUB_SOURCE = "[HUB] "
#: Written after a "-" at the end of a word inside a part of a source, so only
#: the dividers read " - ". Invisible, and never in text that came from the hub
#: (``hub_protocol.sanitize_text`` drops it).
_NOT_A_DIVIDER = "\u200e"
_WORD_END_DASH = re.compile(r"-(?=\s|$)")


def _known_system(name: str) -> bool:
    try:
        import system_cache
        return (system_cache.resolve_system_offline(name) is not None
                or system_cache.is_wormhole_system_name(name))
    except Exception:
        return False


def split_source(source: Any) -> tuple[str, str, str]:
    """``(scout, where it was taken, system)`` of an ``Episode.source``. A hub
    capture's is ``"[HUB] Scout - where - system"``, the last two only when
    known (:func:`join_source`); any other one is the FC's own capture: no
    scout, no system. An older source, from before the parts were marked,
    reads as well as it can."""
    text = str(source or "")
    if not text.startswith(HUB_SOURCE):
        return "", text, ""
    scout, *rest = (part.replace(_NOT_A_DIVIDER, "")
                    for part in text[len(HUB_SOURCE):].split(" - "))
    if len(rest) > 1 or (rest and _known_system(rest[0])):
        return scout, " - ".join(rest[:-1]), rest[-1]
    return scout, "".join(rest), ""


def join_source(scout: str, where: str, system: str) -> str:
    """The ``Episode.source`` that :func:`split_source` reads back, whatever
    text the parts are."""
    parts = [_WORD_END_DASH.sub("-" + _NOT_A_DIVIDER, p) for p in (scout, where, system)]
    # an empty place is kept when the system would be taken for the place
    return HUB_SOURCE + " - ".join(
        p for i, p in enumerate(parts)
        if p or (i == 1 and system and not _known_system(system)))


def source_text(source: Any) -> str:
    """An ``Episode.source`` for people to read: without the marks and the
    empty place :func:`join_source` puts in."""
    text = str(source or "")
    if not text.startswith(HUB_SOURCE):
        return text
    return HUB_SOURCE + " - ".join(p for p in split_source(text) if p)


def same_scout(ep: Any, scout: str) -> bool:
    """Whether ``scout`` made this capture. A capture id is chosen by its
    sender, so another scout can use the same one. The FC's own captures name
    no scout: any."""
    by = sanitize_single_line(split_source(getattr(ep, "source", ""))[0], 80)
    return not by or by.casefold() == str(scout or "").casefold()


def local_cf(rec: Any) -> frozenset[str]:
    """The casefolded names of a report's Local (kept with the report)."""
    got = rec.extra.get("local_cf")
    if got is None:
        got = rec.extra["local_cf"] = frozenset(
            n.casefold() for n in rec.extra.get("local_names") or ())
    return got


def dismiss_id(key: tuple[Any, ...]) -> str:
    """The id a deleted report is remembered by (saved, so at most 40
    characters): the report id, or one made from the store key."""
    if key[0] == "intel_report":
        return str(key[1])
    if key[0] == "episode" and len(str(key[1])) <= 36:
        return f"ep:{key[1]}"
    return "k:" + hashlib.sha1(repr(key).encode("utf-8", "replace")).hexdigest()[:30]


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
        self._sys_local_names_cf: dict[str, frozenset[str]] = {}
        self._chat_by_sys: dict[str, dict[str, Any]] = {}
        self._save_lock = threading.Lock()
        self._save_timer: threading.Timer | None = None
        self._save_path: str = ""
        self._dismissed_report_ids: dict[str, bool] = {}     # dismiss_id()s, oldest first
        # Injected by the Fleet Intel list: capture id -> intel_episodes.Episode (names checked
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
            if key in self._seen_keys or dismiss_id(key) in self._dismissed_report_ids:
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
        scout, _where, system = split_source(getattr(ep, "source", ""))
        scout = sanitize_single_line(scout, 80) or "Scout"
        system = sanitize_single_line(system, 80)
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
            extra={"episode_id": ep_id, "hostile_count": n_hostile, "episode": ep},
        )
        with self._lock:
            self._prune_locked(now_ts)
            if key in self._by_key:
                # Upgrade stub or existing episode in place without marking unread.
                self._by_key[key] = rec
                self._rev += 1
                return (rec, False)
            if key in self._seen_keys or dismiss_id(key) in self._dismissed_report_ids:
                return (None, False)
            self._seen_keys.add(key)
            self._by_key[key] = rec
            self._rev += 1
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
        summary = f"Capture, {cnt} pilot" + ("s" if cnt != 1 else "")
        key = ("episode", ep_id) if ep_id else ("episode_ts", _raw_ts_key(item), scout.casefold())
        with self._lock:
            self._prune_locked(now_ts)
            if key in self._by_key:
                return (self._by_key[key], False)
            if key in self._seen_keys or dismiss_id(key) in self._dismissed_report_ids:
                return (None, False)
            rec = FleetIntelReport(
                key=key,
                ts=ts,
                scout=scout,
                system=system,
                summary=summary,
                kind="episode",
                detail=summary,
                extra={"episode_id": ep_id, "stub": True, "pilots": cnt},
            )
            self._seen_keys.add(key)
            self._by_key[key] = rec
            self._rev += 1
            self._trim_locked()
            return (rec, True)

    def _is_rid_dismissed_locked(self, rid: str) -> bool:
        if rid in self._dismissed_report_ids:
            return True
        if rid.startswith("fccap-"):
            head, sep, _tail = rid.rpartition("-")
            if sep and head != "fccap" and f"{head}-" in self._dismissed_report_ids:
                return True
        return False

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
            if self._is_rid_dismissed_locked(rid):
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

    def affiliations(self) -> tuple[int, dict[str, dict[str, Any]]]:
        """``(revision, name_cf -> affiliation)``, to read only."""
        with self._lock:
            return self._aff_rev, self._affiliations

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
                        if self._sys_local_names_cf.get(ck[0], frozenset()) & changed_cfs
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
        muted_scouts: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        """Merge structured ``intel_report`` entries, and captures that came on
        their own (``episode``), per system (memoized by store rev).

        - The newest capture counts, however it came; one that came both ways is
          one report (the ``intel_report``). One on its own needs a system and
          something in it. ``muted_scouts`` (casefolded): theirs do not count.
          One sent late (:func:`old_capture`) counts from when it was taken, and
          is dropped from when it came in.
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

        with self._lock:
            self._prune_locked(now_ts)
            structured = [
                r for r in self._by_key.values()
                if r.kind == "intel_report" or (r.kind == "episode" and r.system)
            ]
            if max_age_s is not None:
                cutoff = now_ts - max(0.0, float(max_age_s))
                structured = [r for r in structured if r.ts >= cutoff]
            aff_snapshot = dict(self._affiliations)
            rev_snapshot = self._rev

        # Report key -> (the wire copy, the name-checked capture or None).
        caps: dict[tuple[Any, ...], tuple[dict[str, Any], Any]] = {}
        olds: dict[tuple[Any, ...], tuple[str, float]] = {}     # of those sent late
        in_report: set[tuple[str, str]] = set()
        for rec in structured:
            if rec.kind == "episode":
                cap_id = str(rec.extra.get("episode_id") or "")
                raw = {"id": cap_id, "size": rec.extra.get("pilots", 0)}
                cap_ep = self.episode(cap_id) or rec.extra.get("episode")
                has = (bool(getattr(cap_ep, "pilots", None) or getattr(cap_ep, "unnamed", None))
                       if cap_ep is not None else raw["size"] > 0)
            else:
                raw = rec.extra.get("capture")
                has = _has_capture(raw) and not raw.get("deleted")
                cap_ep = self.episode(_capture_id(raw)) if has else None
                if cap_ep is not None and not same_scout(cap_ep, rec.scout):
                    cap_ep = None
                if has and rec.system and _capture_id(raw):
                    in_report.add((rec.scout.casefold(), _capture_id(raw)))
            if has and rec.scout.casefold() not in muted_scouts:
                caps[rec.key] = (raw, cap_ep)
                old = old_capture(
                    raw.get("note") if cap_ep is None else getattr(cap_ep, "note", ""), rec.ts)
                if old is not None:
                    olds[rec.key] = old

        def cap_ts(r: FleetIntelReport) -> float:
            return olds[r.key][1] if r.key in olds else r.ts

        def seen_ts(r: FleetIntelReport) -> float:
            """When the scout saw what the report says."""
            return cap_ts(r) if r.kind == "episode" or _only_capture(r.extra) else r.ts

        by_sys: dict[str, list[FleetIntelReport]] = defaultdict(list)
        for rec in structured:
            if rec.kind == "episode":
                if rec.key not in caps or (
                        rec.scout.casefold(), rec.extra.get("episode_id")) in in_report:
                    continue
            elif rec.key not in caps and _only_capture(rec.extra):
                continue        # a muted scout's, or the user deleted the capture
            sys_key = rec.system.casefold() if rec.system else f"_nosys:{rec.key[1]}"
            by_sys[sys_key].append(rec)

        merged: list[dict[str, Any]] = []
        live_cache_keys: set[tuple[str, float | None]] = set()
        for sys_key, reps in by_sys.items():
            reps.sort(key=seen_ts, reverse=True)
            newest = reps[0]
            newest_report = next((r for r in reps if r.kind == "intel_report"), newest)
            ck = (sys_key, max_age_s)
            live_cache_keys.add(ck)
            # Newest capture: the name-checked episode when this PC has it, else the
            # wire copy. A re-check changes the episode in place, so its pilots are
            # part of the signature.
            newest_cap = max((r for r in reps if r.key in caps), key=cap_ts, default=None)
            old_cap = olds.get(newest_cap.key) if newest_cap is not None else None
            cap_raw, cap_ep = caps[newest_cap.key] if newest_cap is not None else ({}, None)
            cap_sig: tuple[Any, ...] = ()
            if newest_cap is not None:
                cap_sig = (newest_cap.key, cap_raw.get("size"), old_cap) + _episode_sig(cap_ep)
            # Newest Local and newest D-scan independently.
            local_reps = [r for r in reps if r.extra.get("local_names")]
            dscan_reps = [r for r in reps if isinstance(r.extra.get("dscan"), dict)]
            newest_local = local_reps[0] if local_reps else None    # these are never old
            newest_dscan = dscan_reps[0] if dscan_reps else None
            ours = (
                newest_dscan is not None
                and bool(fleet_sys_cf)
                and newest.system.casefold() == fleet_sys_cf
                and entered_ts_val is not None
                and newest_dscan.ts >= entered_ts_val
            )
            # AN4/AO5: Per-system cache keyed by in-window report tuple + the part of
            # the context that counts here: a fleet change leaves most systems alone.
            # Affiliation edits selectively evict ONLY affected systems in update_affiliations().
            sig = (
                tuple((r.key, r.ts, seen_ts(r), r.scout, bool(r.extra.get("incomplete", False)))
                      for r in reps),
                (f_ids, own_alliance_id, fleet_cf & local_cf(newest_local))
                if newest_local is not None else None,
                (fleet_ships_cf if ours else None, id(catalog))
                if newest_dscan is not None else None,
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
                if abs(seen_ts(newest) - seen_ts(r)) <= CONFIRM_WINDOW_S:
                    sc_cf = r.scout.casefold()
                    if sc_cf not in seen_sc:
                        seen_sc.add(sc_cf)
                        confirmed_scouts.append(r.scout)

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
                dscan_breakdown = _summarize_dscan(
                    newest_dscan.extra["dscan"],
                    subtract_ships_cf=dict(fleet_ships_cf) if ours else {},
                    catalog=catalog,
                )

            merged_note = ""
            for r in reps:
                if abs(seen_ts(newest) - seen_ts(r)) <= CONFIRM_WINDOW_S:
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
                "incomplete": bool(newest_report.extra.get("incomplete", False)),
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
                    _summarize_capture(cap_raw, cap_ep)
                    if newest_cap is not None else None
                ),
                "capture_ts": newest_cap.ts if newest_cap is not None else None,
                "capture_scout": newest_cap.scout if newest_cap is not None else "",
                "capture_old": old_cap,
                "sent_late": seen_ts(newest) != newest.ts,
            }
            with self._lock:
                if newest_local is not None:
                    self._sys_local_names_cf[sys_key] = local_cf(newest_local)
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
        dismissed = list(self._dismissed_report_ids)[-500:]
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
            if self._is_rid_dismissed_locked(rid):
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

    def dismiss(self, key: tuple[Any, ...]) -> None:
        """The user deleted this report: it goes, and a later copy of it (the
        hub resends them on each reconnect) is refused, after a restart too."""
        with self._lock:
            self._dismissed_report_ids[dismiss_id(key)] = True
            if self._by_key.pop(key, None) is not None:
                self._rev += 1
                self._sys_cache.clear()

    def is_dismissed(self, key: tuple[Any, ...]) -> bool:
        with self._lock:
            did = dismiss_id(key)
            if key[0] == "intel_report":
                return self._is_rid_dismissed_locked(did)
            return did in self._dismissed_report_ids

    def undismiss(self, key: tuple[Any, ...]) -> bool:
        """The scout sent a deleted capture again himself: let it in as new."""
        with self._lock:
            if self._dismissed_report_ids.pop(dismiss_id(key), None) is None:
                return False
            self._seen_keys.discard(key)
            return True

    def correct_capture_system(self, ep_id: str, scout: str, system: str) -> bool:
        """The scout sent this capture again with another system: move every
        report of his that carries it. True when one of them changed."""
        changed = False
        with self._lock:
            for r in self._by_key.values():
                cap = r.extra.get("capture")
                if (ep_id not in (r.extra.get("episode_id"),
                                  cap.get("id") if isinstance(cap, dict) else None)
                        or r.scout.casefold() != scout.casefold()
                        or r.system.casefold() == system.casefold()):
                    continue
                r.system = system
                changed = True
            if changed:
                self._rev += 1
                self._sys_cache.clear()
        return changed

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


def _only_capture(extra: dict[str, Any]) -> bool:
    """A report whose one part with something in it is its capture."""
    return (_has_capture(extra.get("capture")) and not extra.get("local_names")
            and not isinstance(extra.get("dscan"), dict))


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


def standing_counts(standings: Any) -> dict[str, int]:
    """How many pilots of a capture are what, for every text and marker.
    ``hostile``: EVE named his corporation and it is not blue (neutrals too);
    ``friendly``: blue; ``unresolved``: EVE knows no such name (mostly misread);
    ``unidentified``: EVE did not answer, or nobody asked."""
    n = Counter(standings)
    known = {k: n[k] for k in ("hostile", "friendly", "unresolved")}
    return {**known, "unidentified": sum(n.values()) - sum(known.values())}


def counts_text(counts: dict[str, Any]) -> str:
    """:func:`standing_counts` in words, the same ones everywhere."""
    bits = [f"{counts['hostile']} hostile"]
    n = counts["unresolved"]
    if n:
        bits.append(f"{n} unreadable name" + ("s" if n != 1 else ""))
    if counts["unidentified"]:
        bits.append(f"{counts['unidentified']} unknown")
    if counts["friendly"]:
        bits.append(f"{counts['friendly']} blue")
    return ", ".join(bits)


def episode_counts_text(ep: Any) -> str:
    return counts_text(standing_counts(
        str(getattr(p, "standing", "") or "") for p in getattr(ep, "pilots", ()) or ()))


#: One pilot's standing in the words of :func:`counts_text`.
STANDING_WORDS = {"hostile": "hostile", "friendly": "blue", "unresolved": "unreadable name"}


def standing_word(standing: Any) -> str:
    return STANDING_WORDS.get(str(standing or ""), "unknown")


def _summarize_capture(raw: dict[str, Any], ep: Any = None) -> dict[str, Any]:
    """One overview capture. ``ep`` = its name-checked episode (names, standings);
    without it the wire copy gives names and ships only: a standing that came over
    the wire is another player's opinion and is never read. ``raw["size"]``: all
    that is known of a capture the hub only listed."""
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
    order = {"friendly": 2, "unknown": 1, "": 1}
    return {
        "episode_id": _capture_id(raw),
        "resolved": ep is not None,
        "total": len(rows) if rows or ep is not None else int(raw.get("size") or 0),
        **standing_counts(r[2] for r in rows),
        "unnamed": len(unnamed),
        "by_ship": by_ship,
        "rows": sorted(rows, key=lambda r: order.get(r[2], 0)),   # stable: hostile first
    }


def _fleet_on_scan(rec: FleetIntelReport, fleet_system: str,
                   entered_ts: float | None) -> bool:
    """Our own fleet is on a scan made after it entered that system."""
    return bool(fleet_system) and entered_ts is not None and (
        rec.system.casefold() == fleet_system.strip().casefold()
        and rec.ts >= float(entered_ts))


def report_context_sig(rec: FleetIntelReport, aff_rev: int, ctx: dict[str, Any]) -> tuple:
    """What of the affiliations and of ``ctx`` changes this report's
    :func:`summarize_report`: equal means the same result. ``ctx`` has frozen
    sets, the fleet's names casefolded."""
    local = ships = None
    if rec.extra.get("local_names"):
        local = (aff_rev, ctx.get("friendly_ids"), ctx.get("own_alliance_id"),
                 local_cf(rec) & ctx.get("fleet_pilot_names", frozenset()))
    if isinstance(rec.extra.get("dscan"), dict):
        ours = _fleet_on_scan(rec, str(ctx.get("fleet_system") or ""),
                              ctx.get("fleet_system_entered_ts"))
        ships = (id(ctx.get("catalog")),
                 tuple(sorted((ctx.get("fleet_ship_counts") or {}).items())) if ours else None)
    return local, ships


def summarize_report(
    rec: FleetIntelReport | None,
    affiliations: dict[str, dict[str, Any]],
    *,
    capture: dict[str, Any] | None = None,
    friendly_ids: set[int] | None = None,
    own_alliance_id: int | None = None,
    fleet_pilot_names: set[str] | None = None,
    fleet_system: str = "",
    fleet_system_entered_ts: float | None = None,
    fleet_ship_counts: dict[str, int] | None = None,
    catalog: Any = None,
) -> dict[str, Any]:
    """The parts of ONE report, in the shape of a ``merged_systems`` entry (so
    the text functions below take it). ``rec`` None: only a ``capture``."""
    extra = rec.extra if rec is not None else {}
    names, dscan = extra.get("local_names"), extra.get("dscan")
    local = _summarize_local(
        names, affiliations, friendly_ids=set(friendly_ids or ()),
        own_alliance_id=own_alliance_id,
        fleet_pilot_names={str(n).strip().casefold() for n in fleet_pilot_names or ()},
    ) if names else None
    ships = None
    if isinstance(dscan, dict):
        ships = _summarize_dscan(dscan, catalog=catalog, subtract_ships_cf={
            str(k).strip().casefold(): max(0, int(v))
            for k, v in (fleet_ship_counts or {}).items()}
            if _fleet_on_scan(rec, fleet_system, fleet_system_entered_ts) else {})
    return {
        "local": local, "dscan": ships, "capture": capture,
        "note": str(extra.get("note") or ""),
        "incomplete": bool(extra.get("incomplete", False)),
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


def _pilot_text(name: str, ship: str, standing: str) -> str:
    """One pilot of a name-checked capture."""
    word = standing_word(standing)
    return _pilot_line(name, ship) + ("" if word == "hostile" else f" ({word})")


def _episode_texts(ep: Any) -> tuple[str, str, int]:
    """``(headline, detail, hostile count)`` of a plain ``episode`` row."""
    cap = _summarize_capture({}, ep)
    headline = f"Capture, {counts_text(cap)}"
    lines = [headline] + [_pilot_text(*r) for r in cap["rows"] if r[0]]
    return headline, sanitize_plain_text("\n".join(lines), DETAIL_MAX_LEN), cap["hostile"]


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
    if cap["resolved"] and cap["total"]:
        body += f", {counts_text(cap)}"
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
        cap_age, old = "", merged_sys.get("capture_old")
        if show_ages and not old:
            cap_age = "{capture_age}" if age_token else _format_hover_part_age(float(cts), now_ts)
        lines.append((f"{captured_text(old, now_ts)}: " if old else "")
                     + format_capture_summary_line(cap, age_str=cap_age))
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
    if merged_sys.get("sent_late"):
        age_txt = f"received {age_txt}"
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


def _seen_part_ts(merged_sys: dict[str, Any], cutoff: float = 0.0) -> list[float]:
    """When each part that came in since ``cutoff`` was seen by its scout."""
    old = merged_sys.get("capture_old")
    return [
        float(old[1]) if old and k == "capture_ts" else float(merged_sys[k])
        for k in _PART_TS_KEYS
        if merged_sys.get(k) is not None and float(merged_sys[k]) >= cutoff
    ]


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
        cand_ts = _seen_part_ts(merged_sys, cutoff)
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
        part_ts = _seen_part_ts(merged_sys)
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
    if cap["total"]:
        hdr += f", {counts_text(cap)}" if cap["resolved"] else ", names not checked"
        if cap["unnamed"]:
            hdr += f", {cap['unnamed']} without a name"
    if age_txt:
        hdr += f", {age_txt} old"
    lines = [hdr + "):"]
    if cap["by_ship"]:
        lines.append("  Ships: " + sanitize_single_line(
            ", ".join(f"{n} {s}" for s, n in cap["by_ship"]), 1200))
    room -= sum(len(ln) + 1 for ln in lines) + len("  +0000 more") + 1
    for i, (name, ship, standing) in enumerate(cap["rows"]):
        ln = "  " + (_pilot_text(name, ship, standing) if cap["resolved"]
                     else _pilot_line(name, ship))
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
