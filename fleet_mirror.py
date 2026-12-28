"""Pure, Tk-free, network-free Co-FC fleet view decoder and shaper.

Turns the hub's ``GET /fc/v1/rooms/{id}/fleet-view`` payload into the exact
member, composition, location, enriched-roster, loss-line, and guidance shapes
that FCTool's own fleet poll produces, without making any network or Tk calls.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable

import fleet_guidance
import hub_protocol
import system_coords

LOSS_LEVELS: tuple[str, ...] = ("dim", "green", "yellow", "orange", "red")
GUIDANCE_STATUSES: tuple[str, ...] = ("under", "in", "over", "unknown")
STALE_AGE_S = 60.0
OLD_AGE_S = 180.0


@dataclass(frozen=True)
class MirroredLossLine:
    text: str = ""
    level: str = "dim"
    deaths: int = 0
    relevant_deaths: int = 0
    baseline: int = 0
    pct: float = 0.0
    mode: str = "main"


@dataclass
class MirroredFleetView:
    view_id: str = ""
    rev: int = 0
    age_s: float | None = None
    eve_fleet_id: int | None = None
    fc_character: str = ""
    doctrine_name: str = ""
    members: list[dict[str, Any]] = field(default_factory=list)
    ship_counts: dict[int, int] = field(default_factory=dict)
    total: int = 0
    locations: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    enriched: list[dict[str, Any]] = field(default_factory=list)
    wings: list[dict[str, Any]] = field(default_factory=list)
    settings: dict[str, Any] | None = None
    losses: MirroredLossLine | None = None
    guidance: fleet_guidance.GuidanceReport | None = None
    doctrines: list[dict[str, str]] = field(default_factory=list)
    active_doctrine: dict[str, str] | None = None
    controls: dict[str, Any] = field(
        default_factory=lambda: {"mode": "nobody", "paused": False}
    )
    prime_entries: list[tuple[str, int, str]] = field(default_factory=list)


def empty_fleet_view() -> MirroredFleetView:
    """Return an empty ``MirroredFleetView`` with safe defaults."""
    return MirroredFleetView()


def _safe_int(
    value: Any,
    *,
    default: int | None = None,
    min_val: int = 0,
    max_val: int = hub_protocol.MAX_INT64,
) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    if value < min_val or value > max_val:
        return default
    return value


def _safe_float(
    value: Any,
    *,
    default: float | None = 0.0,
    min_val: float = 0.0,
    max_val: float = 86_400.0,
) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    f = float(value)
    if not math.isfinite(f):
        return default
    if f < min_val:
        return default
    return min(max_val, f)


def _safe_str(value: Any, max_len: int, *, allow_newline: bool = False) -> str:
    if not isinstance(value, str):
        return ""
    return hub_protocol.sanitize_text(value, max_len, allow_newline=allow_newline)


def _load_region_cache_offline() -> dict[str, str]:
    """Load the local disk region cache only; never triggers HTTP."""
    try:
        from system_cache import load_region_cache

        cached = load_region_cache()
        if isinstance(cached, dict):
            return cached
    except Exception:
        pass
    return {}


def _parse_wings(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for raw_wing in raw[: hub_protocol.MAX_FLEET_WINGS]:
        if not isinstance(raw_wing, dict):
            continue
        wid = _safe_int(raw_wing.get("id"), default=None, min_val=1)
        if wid is None:
            continue
        wname = _safe_str(raw_wing.get("name"), hub_protocol.MAX_NAME_LEN)
        squads_out: list[dict[str, Any]] = []
        raw_squads = raw_wing.get("squads")
        if isinstance(raw_squads, (list, tuple)):
            for raw_sq in raw_squads[: hub_protocol.MAX_FLEET_SQUADS_PER_WING]:
                if not isinstance(raw_sq, dict):
                    continue
                sid = _safe_int(raw_sq.get("id"), default=None, min_val=1)
                if sid is None:
                    continue
                sname = _safe_str(raw_sq.get("name"), hub_protocol.MAX_NAME_LEN)
                squads_out.append({"id": sid, "name": sname})
        out.append({"id": wid, "name": wname, "squads": squads_out})
    return out


def _parse_settings(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    raw_fm = raw.get("is_free_move", False)
    is_free_move = raw_fm if isinstance(raw_fm, bool) else False
    motd = _safe_str(
        raw.get("motd"),
        hub_protocol.MAX_FLEET_MOTD_LEN,
        allow_newline=True,
    )
    return {"is_free_move": is_free_move, "motd": motd}


def _parse_losses(raw: Any) -> MirroredLossLine | None:
    if not isinstance(raw, dict):
        return None
    level_raw = _safe_str(raw.get("level"), 16).lower()
    level = level_raw if level_raw in LOSS_LEVELS else "dim"
    deaths = _safe_int(raw.get("deaths"), default=0, min_val=0, max_val=100_000) or 0
    relevant = _safe_int(
        raw.get("relevant_deaths"), default=0, min_val=0, max_val=100_000
    ) or 0
    baseline = _safe_int(raw.get("baseline"), default=0, min_val=0, max_val=100_000) or 0
    pct = _safe_float(raw.get("pct"), default=0.0, min_val=0.0, max_val=1000.0) or 0.0
    mode = _safe_str(raw.get("mode"), 24) or "main"
    text = _safe_str(raw.get("text"), 200)
    return MirroredLossLine(
        text=text,
        level=level,
        deaths=deaths,
        relevant_deaths=relevant,
        baseline=baseline,
        pct=pct,
        mode=mode,
    )


def _parse_guidance(raw: Any) -> fleet_guidance.GuidanceReport | None:
    if not isinstance(raw, dict):
        return None
    roles: dict[str, fleet_guidance.RoleRollup] = {}
    raw_roles = raw.get("roles")
    if isinstance(raw_roles, (list, tuple)):
        for item in raw_roles[: hub_protocol.MAX_FLEET_GUIDANCE_ROLES]:
            if not isinstance(item, dict):
                continue
            tag = _safe_str(item.get("tag"), 32)
            if not tag:
                continue
            status_raw = _safe_str(item.get("status"), 16).lower()
            status = status_raw if status_raw in GUIDANCE_STATUSES else "unknown"
            target_min = _safe_int(
                item.get("target_min"), default=0, min_val=0, max_val=10_000
            ) or 0
            target_max = _safe_int(
                item.get("target_max"), default=None, min_val=0, max_val=10_000
            )
            current = _safe_int(
                item.get("current"), default=None, min_val=0, max_val=10_000
            )
            delta = _safe_int(
                item.get("delta"), default=0, min_val=-10_000, max_val=10_000
            ) or 0
            roles[tag] = fleet_guidance.RoleRollup(
                tag=tag,
                target_min=target_min,
                target_max=target_max,
                current=current,
                status=status,
                delta=delta,
            )
    raw_sup = raw.get("links_suppressed", False)
    links_suppressed = raw_sup if isinstance(raw_sup, bool) else False
    raw_live = raw.get("has_live_fleet", True)
    has_live_fleet = raw_live if isinstance(raw_live, bool) else True
    excluded = _safe_int(
        raw.get("excluded_from_pct"), default=0, min_val=0, max_val=10_000
    ) or 0
    return fleet_guidance.GuidanceReport(
        fits=[],
        roles=roles,
        links_suppressed=links_suppressed,
        has_live_fleet=has_live_fleet,
        excluded_from_pct=excluded,
    )


def _parse_doctrine_entry(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    did = _safe_str(raw.get("id"), 64)
    dname = _safe_str(raw.get("name"), hub_protocol.MAX_NAME_LEN)
    if not did or not dname:
        return None
    return {"id": did, "name": dname}


def parse_fleet_view(
    raw: Any,
    *,
    system_name_fn: Callable[[int], str | None] | None = None,
    region_name_fn: Callable[[int], str | None] | None = None,
    is_tackle_fn: Callable[[int], bool] | None = None,
) -> MirroredFleetView:
    """Decode a hub fleet-view JSON dict into own-poll shapes.

    Total: missing, partial, or malformed fields produce an empty or partial
    ``MirroredFleetView`` and never raise an exception. Makes zero network calls.
    """
    if not isinstance(raw, dict):
        return empty_fleet_view()

    view_id = _safe_str(raw.get("id"), 64)
    rev = _safe_int(raw.get("rev"), default=0, min_val=0) or 0
    age_raw = _safe_float(raw.get("age_s"), default=None, min_val=0.0, max_val=86_400.0)
    age_s = round(age_raw, 1) if age_raw is not None else None
    eve_fleet_id = _safe_int(raw.get("eve_fleet_id"), default=None, min_val=1)
    fc_character = _safe_str(raw.get("fc_character"), hub_protocol.MAX_NAME_LEN)
    doctrine_name = _safe_str(raw.get("doctrine_name"), hub_protocol.MAX_NAME_LEN)

    members: list[dict[str, Any]] = []
    ship_counts: dict[int, int] = {}
    locations: dict[str, tuple[str, str, str]] = {}
    enriched: list[dict[str, Any]] = []
    prime_entries: list[tuple[str, int, str]] = []
    seen_prime: set[tuple[str, int]] = set()

    region_cache: dict[str, str] | None = None
    raw_members = raw.get("members")
    if isinstance(raw_members, (list, tuple)):
        for m in raw_members:
            if not isinstance(m, dict):
                continue
            char_id = _safe_int(m.get("character_id"), default=0, min_val=0) or 0
            char_name = _safe_str(m.get("name"), hub_protocol.MAX_NAME_LEN)
            ship_type_id = _safe_int(m.get("ship_type_id"), default=0, min_val=0) or 0
            ship_name = _safe_str(m.get("ship_name"), hub_protocol.MAX_NAME_LEN)
            role = _safe_str(m.get("role"), 32) or "squad_member"
            if not char_name and char_id <= 0 and ship_type_id <= 0:
                continue

            sys_id_raw = _safe_int(m.get("solar_system_id"), default=None, min_val=0)
            sys_id = sys_id_raw if (sys_id_raw is not None and sys_id_raw > 0) else None
            station_id = _safe_int(m.get("station_id"), default=None, min_val=0)
            structure_id = _safe_int(m.get("structure_id"), default=None, min_val=0)
            wing_id = _safe_int(m.get("wing_id"), default=-1, min_val=-1)
            squad_id = _safe_int(m.get("squad_id"), default=-1, min_val=-1)

            sys_name = ""
            region_name = ""
            if sys_id is not None:
                resolved_sys: str | None = None
                try:
                    if system_name_fn is not None:
                        resolved_sys = system_name_fn(sys_id)
                    else:
                        resolved_sys = system_coords.get_name(sys_id)
                except Exception:
                    resolved_sys = None
                sys_name = resolved_sys if isinstance(resolved_sys, str) and resolved_sys else "???"

                if char_name:
                    try:
                        if region_name_fn is not None:
                            rname = region_name_fn(sys_id)
                            region_name = rname if isinstance(rname, str) else ""
                        else:
                            if region_cache is None:
                                region_cache = _load_region_cache_offline()
                            rname = region_cache.get(str(sys_id), "")
                            region_name = rname if isinstance(rname, str) else ""
                    except Exception:
                        region_name = ""

            tackle = False
            if is_tackle_fn is not None and ship_type_id > 0:
                try:
                    tackle = bool(is_tackle_fn(ship_type_id))
                except Exception:
                    tackle = False

            members.append(
                {
                    "character_id": char_id,
                    "ship_type_id": ship_type_id,
                    "solar_system_id": sys_id,
                    "station_id": station_id,
                    "structure_id": structure_id,
                    "wing_id": wing_id,
                    "squad_id": squad_id,
                    "role": role,
                }
            )
            if ship_type_id > 0:
                ship_counts[ship_type_id] = ship_counts.get(ship_type_id, 0) + 1
            if char_name and sys_id is not None:
                locations[char_name] = (sys_name, region_name, ship_name)
            enriched.append(
                {
                    "character_id": char_id,
                    "character_name": char_name,
                    "ship_type_id": ship_type_id,
                    "ship_name": ship_name,
                    "solar_system_id": sys_id,
                    "system_name": sys_name,
                    "station_id": station_id,
                    "structure_id": structure_id,
                    "role": role,
                    "is_tackle": tackle,
                }
            )

            if char_id > 0 and char_name and ("character", char_id) not in seen_prime:
                seen_prime.add(("character", char_id))
                prime_entries.append(("character", char_id, char_name))
            if ship_type_id > 0 and ship_name and ("type", ship_type_id) not in seen_prime:
                seen_prime.add(("type", ship_type_id))
                prime_entries.append(("type", ship_type_id, ship_name))
            if (
                sys_id is not None
                and sys_name
                and sys_name != "???"
                and ("solar_system", sys_id) not in seen_prime
            ):
                seen_prime.add(("solar_system", sys_id))
                prime_entries.append(("solar_system", sys_id, sys_name))

    doctrines: list[dict[str, str]] = []
    raw_doctrines = raw.get("doctrines")
    if isinstance(raw_doctrines, (list, tuple)):
        for raw_doc in raw_doctrines[: hub_protocol.MAX_FLEET_DOCTRINES]:
            entry = _parse_doctrine_entry(raw_doc)
            if entry is not None:
                doctrines.append(entry)

    return MirroredFleetView(
        view_id=view_id,
        rev=rev,
        age_s=age_s,
        eve_fleet_id=eve_fleet_id,
        fc_character=fc_character,
        doctrine_name=doctrine_name,
        members=members,
        ship_counts=ship_counts,
        total=len(members),
        locations=locations,
        enriched=enriched,
        wings=_parse_wings(raw.get("wings")),
        settings=_parse_settings(raw.get("settings")),
        losses=_parse_losses(raw.get("losses")),
        guidance=_parse_guidance(raw.get("guidance")),
        doctrines=doctrines,
        active_doctrine=_parse_doctrine_entry(raw.get("active_doctrine")),
        controls=hub_protocol.sanitize_fleet_controls(raw.get("controls")),
        prime_entries=prime_entries,
    )


def prime_view_names(
    view: MirroredFleetView | None,
    *,
    prime_fn: Callable[[list[tuple[str, int, str]]], Any] | None = None,
) -> int:
    """Seed the local name cache from ``view.prime_entries`` off the Tk thread."""
    if view is None:
        return 0
    entries = getattr(view, "prime_entries", None)
    if not entries:
        return 0
    items = list(entries)
    try:
        fn = prime_fn
        if fn is None:
            from zkill_monitor import prime_names

            fn = prime_names
        fn(items)
        return len(items)
    except Exception:
        return 0


def view_freshness_state(age_s: float | None) -> str:
    """Return ``'fresh'`` (<60 s), ``'stale'`` (60..179 s), or ``'old'`` (>=180 s)."""
    age = _safe_float(age_s, default=None, min_val=0.0, max_val=86_400.0)
    if age is None or age < STALE_AGE_S:
        return "fresh"
    if age < OLD_AGE_S:
        return "stale"
    return "old"


def format_banner_text(fc_character: str, age_s: float | None) -> str:
    """Format the compact Co-FC fleet banner text (no Tk)."""
    who = _safe_str(fc_character, hub_protocol.MAX_NAME_LEN) or "FC"
    age = _safe_float(age_s, default=None, min_val=0.0, max_val=86_400.0)
    if age is None:
        return f"{who}'s fleet"
    return f"{who}'s fleet, {int(age)} s old"
