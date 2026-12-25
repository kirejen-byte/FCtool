"""
Pure-function analyzers for parsed intel.

Each analyzer takes a ParsedScan plus context (ESI auth, standings sets,
session state) and returns a structured result that the GUI renders.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

from intel_paste import (
    DScan,
    FleetComposition,
    FleetSummary,
    LocalScan,
)
from ship_classes import is_ship_type
from standings_cache import is_friendly


@dataclass
class LocalScanResult:
    total: int
    friendly_count: int
    hostile_count: int
    unresolved_names: list[str]
    hostile_pilots: list[tuple[str, int | None, int | None]]  # (name, corp_id, alliance_id)
    top_hostile_alliances: list[tuple[int, int]]  # [(alliance_id, count), ...]
    top_hostile_corps: list[tuple[int, int]]
    unknown_affiliations: list[str] = field(default_factory=list)


def analyze_local_scan(
    scan: LocalScan,
    auth,
    friendly_ids: set[int],
    own_character_ids: set[int],
) -> LocalScanResult:
    if hasattr(auth, "resolve_names_to_ids_ex"):
        name_to_id, failed_names, _err = auth.resolve_names_to_ids_ex(scan.pilot_names)
    else:
        name_to_id = auth.resolve_names_to_ids(scan.pilot_names)
        failed_names = []
    failed_set = {n.casefold() for n in (failed_names or ())}
    unresolved = [
        n for n in scan.pilot_names
        if n not in name_to_id and n.casefold() not in failed_set
    ]

    if hasattr(auth, "get_affiliations_ex"):
        affiliations, _failed_ids, _aff_err = auth.get_affiliations_ex(list(name_to_id.values()))
    else:
        affiliations = auth.get_affiliations(list(name_to_id.values()))
    aff_by_char = {a["character_id"]: a for a in affiliations if a.get("character_id")}

    friendly = 0
    hostile = 0
    unknown_affiliations: list[str] = [
        n for n in scan.pilot_names if n not in name_to_id and n.casefold() in failed_set
    ]
    hostile_pilots: list[tuple[str, int | None, int | None]] = []
    hostile_corp_counter: Counter[int] = Counter()
    hostile_alliance_counter: Counter[int] = Counter()

    for name, cid in name_to_id.items():
        if cid not in aff_by_char:
            if is_friendly(cid, None, None, friendly_ids, own_character_ids):
                friendly += 1
            else:
                unknown_affiliations.append(name)
            continue
        aff = aff_by_char[cid]
        corp = aff.get("corporation_id")
        alliance = aff.get("alliance_id")
        if is_friendly(cid, corp, alliance, friendly_ids, own_character_ids):
            friendly += 1
        else:
            hostile += 1
            hostile_pilots.append((name, corp, alliance))
            if corp is not None:
                hostile_corp_counter[corp] += 1
            if alliance is not None:
                hostile_alliance_counter[alliance] += 1

    # NOTE: unresolved names and missing affiliations are reported separately
    # (see formatter). They are NOT folded into hostile_count.

    return LocalScanResult(
        total=len(scan.pilot_names),
        friendly_count=friendly,
        hostile_count=hostile,
        unresolved_names=unresolved,
        hostile_pilots=hostile_pilots,
        top_hostile_alliances=hostile_alliance_counter.most_common(5),
        top_hostile_corps=hostile_corp_counter.most_common(5),
        unknown_affiliations=unknown_affiliations,
    )


@dataclass
class LocalScanTrend:
    minutes_ago: int
    prior: int
    current: int
    delta: int


def compute_local_scan_trend(
    current_count: int,
    prior_count: int | None,
    minutes_ago: int,
) -> LocalScanTrend | None:
    """Return a trend block comparing the current local-scan total to a prior one.

    Returns None when there is no prior scan.
    """
    if prior_count is None:
        return None
    return LocalScanTrend(
        minutes_ago=minutes_ago,
        prior=prior_count,
        current=current_count,
        delta=current_count - prior_count,
    )


class DScanSource(Enum):
    PASTED = "pasted"
    ESI = "esi"
    NONE = "none"


@dataclass
class DScanResult:
    total_ships: int
    source: DScanSource
    friendly_count: int | None
    hostile_count: int | None
    hostile_by_type: list[tuple[str, int]]
    friendly_by_type: list[tuple[str, int]]
    dscan_by_type: list[tuple[str, int]]
    note: str = ""


def _roster_type_counts(roster) -> Counter[str]:
    counts: Counter[str] = Counter()
    if isinstance(roster, FleetSummary):
        for row in roster.rows:
            counts[row.ship_name] += row.count
    elif isinstance(roster, FleetComposition):
        for member in roster.members:
            counts[member.ship_name] += 1
    return counts


def analyze_dscan(
    scan: DScan,
    friendly_source: DScanSource | None,
    fleet_roster,
) -> DScanResult:
    ship_rows = [r for r in scan.rows if is_ship_type(r.type_id)]
    dscan_counts: Counter[str] = Counter(r.type_name for r in ship_rows)
    total = sum(dscan_counts.values())

    if friendly_source is None or friendly_source == DScanSource.NONE or fleet_roster is None:
        return DScanResult(
            total_ships=total,
            source=DScanSource.NONE,
            friendly_count=None,
            hostile_count=None,
            hostile_by_type=[],
            friendly_by_type=[],
            dscan_by_type=dscan_counts.most_common(),
            note="No fleet roster: paste a fleet composition, or be fleet boss to use ESI.",
        )

    roster_counts = _roster_type_counts(fleet_roster)
    friendly_counts: Counter[str] = Counter()
    hostile_counts: Counter[str] = Counter()
    for type_name, count in dscan_counts.items():
        f = min(count, roster_counts.get(type_name, 0))
        friendly_counts[type_name] = f
        hostile_counts[type_name] = count - f

    return DScanResult(
        total_ships=total,
        source=friendly_source,
        friendly_count=sum(friendly_counts.values()),
        hostile_count=sum(hostile_counts.values()),
        hostile_by_type=[(t, c) for t, c in hostile_counts.most_common() if c > 0],
        friendly_by_type=[(t, c) for t, c in friendly_counts.most_common() if c > 0],
        dscan_by_type=dscan_counts.most_common(),
    )


@dataclass
class DScanTrend:
    minutes_ago: int
    hostile_prior: int
    hostile_current: int
    hostile_delta: int
    type_delta: list[tuple[str, int]]
    new_types: list[str]


def compute_dscan_trend(
    current_result: DScanResult,
    prior_result: DScanResult | None,
    minutes_ago: int,
) -> DScanTrend | None:
    if prior_result is None:
        return None

    prior_hostile = dict(prior_result.hostile_by_type)
    current_hostile = dict(current_result.hostile_by_type)

    type_deltas: dict[str, int] = {}
    for t in set(prior_hostile) | set(current_hostile):
        delta = current_hostile.get(t, 0) - prior_hostile.get(t, 0)
        if delta != 0:
            type_deltas[t] = delta

    new_types = [t for t in current_hostile if t not in prior_hostile]
    sorted_deltas = sorted(type_deltas.items(), key=lambda kv: abs(kv[1]), reverse=True)

    prior_total = prior_result.hostile_count or 0
    current_total = current_result.hostile_count or 0
    return DScanTrend(
        minutes_ago=minutes_ago,
        hostile_prior=prior_total,
        hostile_current=current_total,
        hostile_delta=current_total - prior_total,
        type_delta=sorted_deltas,
        new_types=new_types,
    )


def format_local_scan_result(
    r: LocalScanResult,
    trend: "LocalScanTrend | None" = None,
    resolve_name: Callable[[int, str], str] | None = None,
) -> str:
    def _name(eid: int | None, category: str, fallback: str) -> str:
        if eid is None:
            return fallback
        if resolve_name is None:
            return f"{fallback} {eid}"
        try:
            return resolve_name(eid, category)
        except Exception:
            return f"{fallback} {eid}"

    lines = [f"Local — {r.total} pilots"]
    lines.append(f"  Friendly: {r.friendly_count}")
    effective_hostile = r.hostile_count + len(r.unresolved_names)
    if r.unresolved_names:
        lines.append(
            f"  Hostile:  {effective_hostile} "
            f"(of which {len(r.unresolved_names)} unresolved — name mismatch or deleted)"
        )
    else:
        lines.append(f"  Hostile:  {r.hostile_count}")
    if r.unknown_affiliations:
        n = len(r.unknown_affiliations)
        lines.append(
            f"  Unknown:  {n} (ESI did not answer for {n} pilot{'s' if n != 1 else ''})"
        )
    if r.top_hostile_alliances:
        lines.append("  Top hostile alliances:")
        for aid, count in r.top_hostile_alliances:
            name = _name(aid, "alliance", "Alliance")
            lines.append(f"    {name} × {count}")
    if r.hostile_pilots:
        shown = r.hostile_pilots[:5]
        lines.append("  Hostile pilots:")
        for pilot, corp_id, alliance_id in shown:
            tag_id = alliance_id if alliance_id is not None else corp_id
            tag_cat = "alliance" if alliance_id is not None else "corporation"
            tag_fallback = "Alliance" if alliance_id is not None else "Corp"
            tag = _name(tag_id, tag_cat, tag_fallback) if tag_id is not None else "Independent"
            lines.append(f"    {pilot} [{tag}]")
        remaining = len(r.hostile_pilots) - len(shown)
        if remaining > 0:
            lines.append(f"    … and {remaining} more")
    if trend is not None:
        sign = "+" if trend.delta >= 0 else ""
        lines.append("")
        lines.append(f"Trend (vs scan {trend.minutes_ago}m ago):")
        lines.append(f"  Pilots: {trend.prior} → {trend.current} ({sign}{trend.delta})")
    return "\n".join(lines)


def format_dscan_result(
    r: DScanResult,
    trend: "DScanTrend | None",
    roster_age_minutes: int | None,
) -> str:
    lines = [f"D-Scan — {r.total_ships} ships in range"]
    if r.source == DScanSource.NONE:
        lines.append(f"  {r.note}")
        if r.dscan_by_type:
            lines.append("  Ships seen:")
            for type_name, count in r.dscan_by_type:
                lines.append(f"    {type_name} × {count}")
        return "\n".join(lines)

    label = "pasted fleet" if r.source == DScanSource.PASTED else "ESI fleet"
    if roster_age_minutes is not None:
        lines.append(f"  Friendly (from {label}, {roster_age_minutes}m old): {r.friendly_count}")
    else:
        lines.append(f"  Friendly (from {label}): {r.friendly_count}")
    lines.append(f"  Hostile (estimate):                   {r.hostile_count}")
    for type_name, count in r.hostile_by_type:
        lines.append(f"    {type_name} × {count}")

    lines.append("⚠ Other friendly fleets in system would inflate the hostile count.")
    if roster_age_minutes is not None and roster_age_minutes >= 5:
        lines.append(f"⚠ Pasted roster is {roster_age_minutes}m old. Refresh if it has changed.")

    if trend is not None:
        sign = "+" if trend.hostile_delta >= 0 else ""
        lines.append("")
        lines.append(f"Trend (vs scan {trend.minutes_ago}m ago):")
        lines.append(f"  Hostile: {trend.hostile_prior} → {trend.hostile_current} ({sign}{trend.hostile_delta})")
        if trend.type_delta:
            parts = []
            for type_name, delta in trend.type_delta:
                marker = " (new)" if type_name in trend.new_types else ""
                parts.append(f"{'+' if delta > 0 else ''}{delta} {type_name}{marker}")
            lines.append("  " + ", ".join(parts))

    return "\n".join(lines)
