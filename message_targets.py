"""Pure message-target taxonomy, doctrine-aware roles, search, and migration (FCTool only).

Tk-free, no network, never imports ``fc_gui`` or mutates ``ship_classes``.
FCPilot must NEVER import this module.
"""
from __future__ import annotations

import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import ship_classes
import type_catalog

# ── Fixed 14 buttons (exact order & labels on Hub tab, HUD tile & editor) ────

@dataclass(frozen=True)
class TargetChoice:
    kind: str  # "everyone" | "role" | "cyno" | "class" | "dreads" | "carriers" | "category" | "ship"
    name: str


FIXED_BUTTONS: tuple[tuple[str, str, str], ...] = (
    # (kind, canonical_name, button_label)
    # Row 1
    ("everyone", "Everyone", "Everyone"),
    ("role", "DPS", "DPS"),
    ("role", "Logi", "Logi"),
    ("role", "EWAR", "EWAR"),
    ("role", "Webs", "Webs"),
    # Row 2
    ("role", "Tackle", "Tackle"),
    ("class", "Interdictor", "Dictors"),
    ("class", "Heavy Interdiction Cruiser", "HICs"),
    ("cyno", "Cyno", "Cyno"),
    # Row 3
    ("dreads", "Dreads", "Dreads"),
    ("carriers", "Carriers", "Carriers"),
    ("category", "Capitals", "Capitals"),
    ("class", "Titan", "Titans"),
    ("category", "Supercapitals", "Supercapitals"),
)

FIXED_BUTTON_ROWS: tuple[tuple[int, ...], ...] = (
    (0, 1, 2, 3, 4),
    (5, 6, 7, 8),
    (9, 10, 11, 12, 13),
)

VALID_TARGET_KINDS: frozenset[str] = frozenset(
    {"everyone", "role", "cyno", "class", "dreads", "carriers", "category", "ship"}
)

CATEGORIES: tuple[str, ...] = ("Subcapitals", "Capitals", "Supercapitals")
FALLBACK_ROLES: tuple[str, ...] = ("DPS", "Logi", "EWAR", "Webs", "Tackle", "Links")

# Explicit message-only ship sets (never modifies ship_classes.py or uses is_tackle).
_GROUP_CAPSULE = 29
_GROUP_TITAN = 30
_GROUP_DREAD = 485
_GROUP_LANCER = 4594
_GROUP_CARRIER = 547
_GROUP_COMMAND_CARRIER = 5120
_GROUP_SUPERCARRIER = 659
_GROUP_FORCE_RECON = 833
_GROUP_COMBAT_RECON = 906
_GROUP_EAF = 893
_GROUP_INTERCEPTOR = 831
_GROUP_INTERDICTOR = 541
_GROUP_HIC = 894
_GROUP_COMMAND_SHIP = 540
_GROUP_COMMAND_DESTROYER = 1534
_GROUP_LOGI_CRUISER = 832
_GROUP_LOGI_FRIGATE = 1527

_NESTOR_ID = 33472
_HYENA_ID = 11387
_RAPIER_ID = 11963

_LOGI_EXTRA_IDS: frozenset[int] = frozenset({_NESTOR_ID})
_EWAR_EXPLICIT_IDS: frozenset[int] = frozenset({
    584,    # Griffin
    37455,  # Griffin Navy Issue
    609,    # Maulus
    37456,  # Maulus Navy Issue
    2161,   # Crucifier
    37453,  # Crucifier Navy Issue
    3766,   # Vigil (NOT Vigil Fleet Issue 37454)
    632,    # Blackbird
    633,    # Celestis
    628,    # Arbitrator
    630,    # Bellicose
    640,    # Scorpion
    22436,  # Widow
})
_WEB_IDS: frozenset[int] = frozenset(ship_classes.WEB_SHIPS) | {_RAPIER_ID}

# Non-combat subcap groups excluded from fallback DPS.
_NON_COMBAT_SUBCAP_GROUPS: frozenset[int] = frozenset({
    28,    # Hauler
    29,    # Capsule
    31,    # Shuttle
    237,   # Corvette
    380,   # Deep Space Transport
    463,   # Mining Barge
    543,   # Exhumer
    941,   # Industrial Command Ship
    1022,  # Prototype Exploration Ship
    1202,  # Blockade Runner
    1283,  # Expedition Frigate
    4902,  # Expedition Command Ship
    5087,  # Special Edition Yachts
})

_SUPERCAP_GROUPS: frozenset[int] = frozenset({_GROUP_TITAN, _GROUP_SUPERCARRIER})
_CAPITAL_NO_SUPER_GROUPS: frozenset[int] = frozenset(ship_classes.CAPITAL_GROUP_IDS) - _SUPERCAP_GROUPS

# Short-word aliases -> list of (kind, name) targets to match.
SHORT_ALIASES: dict[str, tuple[tuple[str, str], ...]] = {
    "everyone": (("everyone", "Everyone"),),
    "all": (("everyone", "Everyone"),),
    "fleet": (("everyone", "Everyone"),),
    "dictor": (("class", "Interdictor"),),
    "dictors": (("class", "Interdictor"),),
    "hic": (("class", "Heavy Interdiction Cruiser"),),
    "hics": (("class", "Heavy Interdiction Cruiser"),),
    "blops": (("class", "Black Ops"),),
    "blackops": (("class", "Black Ops"),),
    "fax": (("class", "Force Auxiliary"),),
    "super": (("class", "Supercarrier"), ("category", "Supercapitals")),
    "supers": (("class", "Supercarrier"), ("category", "Supercapitals")),
    "supercap": (("category", "Supercapitals"),),
    "supercaps": (("category", "Supercapitals"),),
    "hac": (("class", "Heavy Assault Cruiser"),),
    "hacs": (("class", "Heavy Assault Cruiser"),),
    "recon": (("class", "Force Recon Ship"), ("class", "Combat Recon Ship")),
    "recons": (("class", "Force Recon Ship"), ("class", "Combat Recon Ship")),
    "eaf": (("class", "Electronic Attack Ship"),),
    "eafs": (("class", "Electronic Attack Ship"),),
    "bs": (("class", "Battleship"),),
    "bc": (("class", "Combat Battlecruiser"), ("class", "Attack Battlecruiser")),
    "jf": (("class", "Jump Freighter"),),
    "marauder": (("class", "Marauder"),),
    "marauders": (("class", "Marauder"),),
    "lancer": (("class", "Lancer Dreadnought"),),
    "lancers": (("class", "Lancer Dreadnought"),),
    "cc": (("class", "Command Carrier"),),
    "ca": (("class", "Carrier"),),
    "carrier": (("carriers", "Carriers"),),
    "carriers": (("carriers", "Carriers"),),
    "dread": (("dreads", "Dreads"),),
    "dreads": (("dreads", "Dreads"),),
    "titan": (("class", "Titan"),),
    "titans": (("class", "Titan"),),
    "sub": (("category", "Subcapitals"),),
    "subcap": (("category", "Subcapitals"),),
    "subcaps": (("category", "Subcapitals"),),
    "subcapital": (("category", "Subcapitals"),),
    "subcapitals": (("category", "Subcapitals"),),
    "cap": (("category", "Capitals"),),
    "caps": (("category", "Capitals"),),
    "capital": (("category", "Capitals"),),
    "capitals": (("category", "Capitals"),),
    "logi": (("role", "Logi"), ("class", "Logistics"), ("class", "Logistics Frigate")),
    "logistics": (("role", "Logi"), ("class", "Logistics"), ("class", "Logistics Frigate")),
    "dps": (("role", "DPS"),),
    "ewar": (("role", "EWAR"),),
    "web": (("role", "Webs"),),
    "webs": (("role", "Webs"),),
    "tackle": (("role", "Tackle"),),
    "link": (("role", "Links"),),
    "links": (("role", "Links"),),
    "cyno": (("cyno", "Cyno"),),
    "cynos": (("cyno", "Cyno"),),
}

# Exact quick-message keyword overrides (single winner for short form like "logi align out").
_QUICK_EXACT_MAP: dict[str, tuple[tuple[str, str], ...]] = {
    "everyone": (("everyone", "Everyone"),),
    "all": (("everyone", "Everyone"),),
    "fleet": (("everyone", "Everyone"),),
    "dps": (("role", "DPS"),),
    "logi": (("role", "Logi"),),
    "logistics": (("role", "Logi"),),
    "ewar": (("role", "EWAR"),),
    "web": (("role", "Webs"),),
    "webs": (("role", "Webs"),),
    "tackle": (("role", "Tackle"),),
    "link": (("role", "Links"),),
    "links": (("role", "Links"),),
    "cyno": (("cyno", "Cyno"),),
    "cynos": (("cyno", "Cyno"),),
    "titan": (("class", "Titan"),),
    "titans": (("class", "Titan"),),
    "dread": (("dreads", "Dreads"),),
    "dreads": (("dreads", "Dreads"),),
    "dreadnought": (("dreads", "Dreads"),),
    "dreadnoughts": (("dreads", "Dreads"),),
    "capital": (("category", "Capitals"),),
    "capitals": (("category", "Capitals"),),
    "cap": (("category", "Capitals"),),
    "caps": (("category", "Capitals"),),
    "subcap": (("category", "Subcapitals"),),
    "subcaps": (("category", "Subcapitals"),),
    "subcapital": (("category", "Subcapitals"),),
    "subcapitals": (("category", "Subcapitals"),),
    "supercap": (("category", "Supercapitals"),),
    "supercaps": (("category", "Supercapitals"),),
    "supercapital": (("category", "Supercapitals"),),
    "supercapitals": (("category", "Supercapitals"),),
    "fax": (("class", "Force Auxiliary"),),
    "blops": (("class", "Black Ops"),),
    "blackops": (("class", "Black Ops"),),
    "dictor": (("class", "Interdictor"),),
    "dictors": (("class", "Interdictor"),),
    "dictors_hics": (("class", "Interdictor"), ("class", "Heavy Interdiction Cruiser")),
    "hic": (("class", "Heavy Interdiction Cruiser"),),
    "hics": (("class", "Heavy Interdiction Cruiser"),),
    "carriers_supers": (
        ("carriers", "Carriers"),
        ("class", "Supercarrier"),
    ),
    "cc": (("class", "Command Carrier"),),
    "ca": (("class", "Carrier"),),
    "carrier": (("carriers", "Carriers"),),
    "carriers": (("carriers", "Carriers"),),
    "super": (("class", "Supercarrier"),),
    "supers": (("class", "Supercarrier"),),
    "hac": (("class", "Heavy Assault Cruiser"),),
    "hacs": (("class", "Heavy Assault Cruiser"),),
    "eaf": (("class", "Electronic Attack Ship"),),
    "bs": (("class", "Battleship"),),
    "jf": (("class", "Jump Freighter"),),
    "marauder": (("class", "Marauder"),),
    "lancer": (("class", "Lancer Dreadnought"),),
}

_KIND_ORDER: dict[str, int] = {
    "category": 0,
    "everyone": 0,
    "role": 1,
    "cyno": 1,
    "dreads": 2,
    "carriers": 2,
    "class": 2,
    "ship": 3,
}

# ── Offline cached ship catalog ──────────────────────────────────────────────

_CAT_LOCK = threading.Lock()
_CAT_INSTANCE: type_catalog.TypeCatalog | None = None
_SHIP_INDEX: dict[int, tuple[str, int, str]] | None = None  # tid -> (name, group_id, group_name)
_SHIP_NAME_TO_ID: dict[str, int] = {}
_CLASS_NAMES_LIST: list[str] = []


def _ensure_ship_index() -> tuple[
    type_catalog.TypeCatalog,
    dict[int, tuple[str, int, str]],
    dict[str, int],
    list[str],
]:
    global _CAT_INSTANCE, _SHIP_INDEX, _SHIP_NAME_TO_ID, _CLASS_NAMES_LIST
    with _CAT_LOCK:
        if _CAT_INSTANCE is not None and _SHIP_INDEX is not None:
            return (_CAT_INSTANCE, _SHIP_INDEX, _SHIP_NAME_TO_ID, _CLASS_NAMES_LIST)
        cat = type_catalog.TypeCatalog(esi=None)
        idx: dict[int, tuple[str, int, str]] = {}
        name_to_id: dict[str, int] = {}
        gnames_seen: dict[str, str] = {}
        for tid, entry in cat._by_id.items():
            if not isinstance(entry, dict) or entry.get("c") != type_catalog.SHIP_CATEGORY_ID:
                continue
            name = str(entry.get("n") or "").strip()
            if not name:
                continue
            try:
                gid = int(entry.get("g") or 0)
            except (TypeError, ValueError):
                gid = 0
            gname = type_catalog.SHIP_GROUP_NAMES.get(gid, "")
            idx[int(tid)] = (name, gid, gname)
            name_to_id[name.casefold()] = int(tid)
            if gname and gname.casefold() != "capsule":
                gnames_seen.setdefault(gname.casefold(), gname)
        classes_sorted = sorted(gnames_seen.values(), key=str.casefold)
        _CAT_INSTANCE = cat
        _SHIP_INDEX = idx
        _SHIP_NAME_TO_ID = name_to_id
        _CLASS_NAMES_LIST = classes_sorted
        return (cat, idx, name_to_id, classes_sorted)


def resolve_ship_name_offline(type_id: int) -> str:
    """Resolve a ship type_id to its canonical hull name from bundled fit_types.json."""
    try:
        tid = int(type_id or 0)
    except (TypeError, ValueError):
        return ""
    if tid <= 0:
        return ""
    cat, idx, _n2i, _classes = _ensure_ship_index()
    row = idx.get(tid)
    if row is not None:
        return row[0]
    try:
        return str(cat.resolve_name(tid, offline=True) or "")
    except Exception:
        return ""


def _resolve_hull_info(hull_name: str) -> tuple[int, str, int, str]:
    """Return ``(type_id, canon_name, group_id, group_name)`` for *hull_name*."""
    clean = str(hull_name or "").strip()
    if not clean:
        return (0, "", 0, "")
    _cat, idx, n2i, _classes = _ensure_ship_index()
    tid = n2i.get(clean.casefold(), 0)
    if tid and tid in idx:
        nm, gid, gname = idx[tid]
        return (tid, nm, gid, gname)
    return (0, clean, 0, "")


# ── Normalization & fixed-button helpers ─────────────────────────────────────

def normalize_target(raw: Any) -> tuple[str, str] | None:
    """Return canonical ``(kind, name)`` tuple or ``None`` if invalid."""
    kind = ""
    name = ""
    if isinstance(raw, TargetChoice):
        kind, name = raw.kind, raw.name
    elif isinstance(raw, Mapping):
        kind = str(raw.get("kind") or "")
        name = str(raw.get("name") or "")
    elif isinstance(raw, (list, tuple)) and len(raw) >= 2:
        kind = str(raw[0] or "")
        name = str(raw[1] or "")
    else:
        return None
    k = kind.strip().lower()
    n = " ".join(name.strip().split())
    if k not in VALID_TARGET_KINDS:
        return None
    if k == "everyone":
        return ("everyone", "Everyone")
    if k == "cyno":
        return ("cyno", "Cyno")
    if k == "dreads":
        return ("dreads", "Dreads")
    if k == "carriers":
        return ("carriers", "Carriers")
    if not n:
        return None
    if k == "category":
        for cat_name in CATEGORIES:
            if n.casefold() == cat_name.casefold():
                return ("category", cat_name)
        return None
    if k == "role":
        for rname in FALLBACK_ROLES:
            if n.casefold() == rname.casefold():
                return ("role", rname)
        return ("role", n)
    if k == "class":
        if n.casefold() == "capsule":
            # Capsule is offered once (as ship).
            return ("ship", "Capsule")
        _cat, _idx, _n2i, classes = _ensure_ship_index()
        for cn in classes:
            if n.casefold() == cn.casefold():
                return ("class", cn)
        return ("class", n)
    # kind == "ship"
    _tid, canon, _gid, _gn = _resolve_hull_info(n)
    return ("ship", canon)


def normalize_targets(raw_targets: Iterable[Any] | None) -> list[tuple[str, str]]:
    """Deduplicate and normalize an iterable of target specs."""
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_targets or ():
        norm = normalize_target(item)
        if norm is None:
            continue
        key = (norm[0], norm[1].casefold())
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
    return out


def targets_to_dicts(targets: Iterable[Any] | None) -> list[dict[str, str]]:
    return [{"kind": k, "name": n} for k, n in normalize_targets(targets)]


def target_key(kind: str, name: str) -> tuple[str, str]:
    return (str(kind).strip().lower(), str(name).strip().casefold())


def fixed_button_index(kind: str, name: str) -> int | None:
    """Return 0..13 if ``(kind, name)`` maps to one of the 14 fixed buttons."""
    want = target_key(kind, name)
    for idx, (bk, bn, _bl) in enumerate(FIXED_BUTTONS):
        if (bk, bn.casefold()) == want:
            return idx
    return None


def target_display_label(kind: str, name: str) -> str:
    idx = fixed_button_index(kind, name)
    if idx is not None:
        return FIXED_BUTTONS[idx][2]
    return str(name or "").strip()


def format_targets_summary(targets: Iterable[Any] | None) -> str:
    norm = normalize_targets(targets)
    if not norm:
        return ""
    if any(k == "everyone" for k, _n in norm):
        # Still show selected items in FC summary? Keep everyone first and rest in order.
        ordered = [t for t in norm if t[0] == "everyone"] + [t for t in norm if t[0] != "everyone"]
        return ", ".join(target_display_label(k, n) for k, n in ordered)
    return ", ".join(target_display_label(k, n) for k, n in norm)


def canonical_targets_tuple(targets: Iterable[Any] | None) -> tuple[tuple[str, str], ...]:
    """Stable hashable representation of FC's target choice for retry dedupe."""
    norm = normalize_targets(targets)
    return tuple(sorted((k, n.casefold()) for k, n in norm))


# ── Legacy saved-message migration ───────────────────────────────────────────

def migrate_legacy_targets(
    groups: Iterable[str] | None,
    hulls: Iterable[str] | None,
) -> list[dict[str, str]]:
    """Migrate legacy ``groups``/``hulls`` to the new ``targets`` dict list."""
    raw: list[tuple[str, str]] = []
    for g in groups or ():
        gk = str(g or "").strip().lower()
        if not gk:
            continue
        if gk == "everyone":
            raw.append(("everyone", "Everyone"))
        elif gk == "dreads":
            raw.append(("dreads", "Dreads"))
        elif gk == "titans":
            raw.append(("class", "Titan"))
        elif gk == "logi":
            raw.append(("role", "Logi"))
        elif gk == "webs":
            raw.append(("role", "Webs"))
        elif gk == "links":
            raw.append(("role", "Links"))
        elif gk == "cyno":
            raw.append(("cyno", "Cyno"))
        elif gk == "fax":
            raw.append(("class", "Force Auxiliary"))
        elif gk == "blops":
            raw.append(("class", "Black Ops"))
        elif gk == "carriers_supers":
            raw.extend([
                ("carriers", "Carriers"),
                ("class", "Supercarrier"),
            ])
        elif gk == "carriers":
            raw.append(("carriers", "Carriers"))
        elif gk == "dictors_hics":
            raw.extend([
                ("class", "Interdictor"),
                ("class", "Heavy Interdiction Cruiser"),
            ])
        elif gk == "dps":
            raw.append(("role", "DPS"))
        elif gk == "ewar":
            raw.append(("role", "EWAR"))
        elif gk == "tackle":
            raw.append(("role", "Tackle"))
        elif gk == "capitals":
            raw.append(("category", "Capitals"))
        elif gk == "subcapitals":
            raw.append(("category", "Subcapitals"))
        elif gk == "supercapitals":
            raw.append(("category", "Supercapitals"))
    for h in hulls or ():
        hs = str(h or "").strip()
        if hs:
            raw.append(("ship", hs))
    return targets_to_dicts(raw)


# ── Role & ship-membership classification ────────────────────────────────────

def fallback_roles_for_ship(type_id: int, group_id: int) -> set[str]:
    """Return fallback role names (case-sensitive canonical) from the spec table."""
    if not type_id and not group_id:
        return set()
    roles: set[str] = set()
    if (
        type_id in ship_classes.ALL_LOGISTICS
        or group_id in (_GROUP_LOGI_CRUISER, _GROUP_LOGI_FRIGATE)
        or type_id in _LOGI_EXTRA_IDS
    ):
        roles.add("Logi")
    if (
        group_id in (_GROUP_COMBAT_RECON, _GROUP_FORCE_RECON)
        or (group_id == _GROUP_EAF and type_id != _HYENA_ID)
        or type_id in _EWAR_EXPLICIT_IDS
    ):
        roles.add("EWAR")
    if type_id in _WEB_IDS:
        roles.add("Webs")
    if group_id in (_GROUP_INTERCEPTOR, _GROUP_INTERDICTOR, _GROUP_HIC):
        roles.add("Tackle")
    if group_id in (_GROUP_COMMAND_SHIP, _GROUP_COMMAND_DESTROYER):
        roles.add("Links")
    # DPS: subcapital combat ship with none of the above roles and not excluded non-combat.
    if (
        not roles
        and group_id
        and group_id not in ship_classes.CAPITAL_GROUP_IDS
        and group_id not in _NON_COMBAT_SUBCAP_GROUPS
    ):
        roles.add("DPS")
    return roles


def roles_for_ship(
    type_id: int,
    group_id: int,
    doctrine_tag_index: Mapping[int, Iterable[str]] | None = None,
) -> set[str]:
    """Return active roles for a ship (doctrine overrides fallback table per ship)."""
    if doctrine_tag_index and type_id:
        raw_tags = doctrine_tag_index.get(type_id)
        if raw_tags:
            cleaned = {str(t).strip() for t in raw_tags if str(t).strip()}
            if cleaned:
                return cleaned
    return fallback_roles_for_ship(type_id, group_id)


def hull_matches_target(
    hull_name: str,
    target: tuple[str, str],
    doctrine_tag_index: Mapping[int, Iterable[str]] | None = None,
) -> bool:
    """Return True if *hull_name* matches a single normalized *(kind, name)* target."""
    kind, name = target
    if kind == "everyone":
        return True
    tid, canon, gid, gname = _resolve_hull_info(hull_name)
    if kind == "ship":
        return canon.casefold() == name.casefold() or str(hull_name).strip().casefold() == name.casefold()
    if kind == "class":
        return bool(gname) and gname.casefold() == name.casefold()
    if kind == "cyno":
        # Always by Force Recon class, NEVER overridden by doctrine tags.
        return tid in ship_classes.CYNO_SHIPS or gid == _GROUP_FORCE_RECON
    if kind == "dreads":
        # Dreadnoughts + Lancer Dreadnoughts.
        return tid in ship_classes.DREADNOUGHTS or gid in (_GROUP_DREAD, _GROUP_LANCER)
    if kind == "carriers":
        # Carriers + Command Carriers (without Supercarriers).
        return (
            tid in ship_classes.CARRIERS
            or tid in ship_classes.COMMAND_CARRIERS
            or gid in (_GROUP_CARRIER, _GROUP_COMMAND_CARRIER)
        )
    if kind == "category":
        if name == "Supercapitals":
            return gid in _SUPERCAP_GROUPS or tid in ship_classes.TITANS or tid in ship_classes.SUPERCARRIERS
        if name == "Capitals":
            return gid in _CAPITAL_NO_SUPER_GROUPS
        if name == "Subcapitals":
            return bool(gid) and gid not in ship_classes.CAPITAL_GROUP_IDS and gid != _GROUP_CAPSULE
        return False
    if kind == "role":
        want_cf = name.casefold()
        rset = roles_for_ship(tid, gid, doctrine_tag_index)
        return any(r.casefold() == want_cf for r in rset)
    return False


# ── Resolution, reach, and tooltips against message_reach.by_hull ────────────

def _active_by_hull(message_reach: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(message_reach, Mapping):
        return {}
    by_hull = message_reach.get("by_hull")
    if not isinstance(by_hull, Mapping):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in by_hull.items():
        ks = str(k or "").strip()
        if ks and isinstance(v, Mapping):
            out[ks] = dict(v)
    return out


def _entry_pair(entry: Mapping[str, Any]) -> tuple[int, int]:
    total = int(entry.get("total", entry.get("fleet", entry.get("count", 0))) or 0)
    linked = int(
        entry.get("with_pilot", entry.get("linked", entry.get("with_beacon", entry.get("reachable", 0)))) or 0
    )
    return (max(0, linked), max(0, total))


def matching_hulls_for_targets(
    targets: Iterable[Any] | None,
    message_reach: Any,
    doctrine_tag_index: Mapping[int, Iterable[str]] | None = None,
) -> list[str]:
    norm = normalize_targets(targets)
    if not norm:
        return []
    by_hull = _active_by_hull(message_reach)
    if not by_hull:
        return []
    out: list[str] = []
    for hname, entry in by_hull.items():
        _l, total = _entry_pair(entry)
        if total <= 0:
            continue
        if any(hull_matches_target(hname, t, doctrine_tag_index) for t in norm):
            out.append(hname)
    out.sort(key=str.casefold)
    return out


def resolve_targets_to_fleet_hulls(
    targets: Iterable[Any] | None,
    message_reach: Any,
    doctrine_tag_index: Mapping[int, Iterable[str]] | None = None,
) -> tuple[str, list[str]]:
    """Resolve FC choices at send time against the current fleet.

    Returns ``("everyone", [])`` if Everyone is selected, else
    ``("hulls", sorted_fleet_hull_names)``.
    """
    norm = normalize_targets(targets)
    if any(k == "everyone" for k, _n in norm):
        return ("everyone", [])
    return ("hulls", matching_hulls_for_targets(norm, message_reach, doctrine_tag_index))


def compute_targets_reach(
    targets: Iterable[Any] | None,
    message_reach: Any,
    doctrine_tag_index: Mapping[int, Iterable[str]] | None = None,
) -> tuple[int, int]:
    """Return deduplicated ``(with_pilot, total)`` pilots matching *targets*."""
    import fast_calls

    norm = normalize_targets(targets)
    if not norm:
        return (0, 0)
    if any(k == "everyone" for k, _n in norm):
        return fast_calls.compute_selected_reach(message_reach, ["everyone"], [])
    hulls = matching_hulls_for_targets(norm, message_reach, doctrine_tag_index)
    if not hulls:
        return (0, 0)
    return fast_calls.compute_selected_reach(message_reach, [], hulls)


def tooltip_for_target(
    target: tuple[str, str],
    message_reach: Any,
    doctrine_tag_index: Mapping[int, Iterable[str]] | None = None,
) -> str:
    """Tooltip listing matching fleet ships sorted biggest-first."""
    norm = normalize_target(target)
    if norm is None:
        return ""
    kind, name = norm
    prefix = ""
    if kind == "category" and name == "Capitals":
        prefix = "Without Titans and Supercarriers."
    elif kind == "carriers":
        prefix = "With Command Carriers. Without Supercarriers."
    if kind == "everyone":
        linked, total = compute_targets_reach([norm], message_reach, doctrine_tag_index)
        return f"Everyone in fleet ({linked}/{total})" if total else "Everyone in fleet"
    by_hull = _active_by_hull(message_reach)
    hits: list[tuple[int, str]] = []
    for hname, entry in by_hull.items():
        _l, total = _entry_pair(entry)
        if total <= 0:
            continue
        if hull_matches_target(hname, norm, doctrine_tag_index):
            hits.append((total, hname))
    hits.sort(key=lambda pair: (-pair[0], pair[1].casefold()))
    if not hits:
        return prefix or "None in fleet"
    parts = [f"{hn} {cnt}" for cnt, hn in hits]
    shown = ", ".join(parts[:16])
    if len(parts) > 16:
        shown += f", +{len(parts) - 16} more"
    return f"{prefix}\n{shown}" if prefix else shown


def format_count_pair(linked: int, total: int) -> str:
    if total <= 0:
        return "0"
    if linked == total:
        return f"{total}/{total}"
    return f"{linked}/{total}"


# ── Search across categories, roles, classes, and ships ──────────────────────

def _active_doctrine_role_tags(
    doctrine_tag_index: Mapping[int, Iterable[str]] | None,
) -> dict[str, str]:
    """Return ``{tag_cf: display_tag}`` for every tag in the active doctrine."""
    out: dict[str, str] = {}
    if not doctrine_tag_index:
        return out
    for tags in doctrine_tag_index.values():
        for t in tags or ():
            clean = str(t or "").strip()
            if clean:
                out.setdefault(clean.casefold(), clean)
    return out


def search_targets(
    query: str,
    message_reach: Any = None,
    doctrine_name: str = "",
    doctrine_tag_index: Mapping[int, Iterable[str]] | None = None,
    *,
    max_results: int = 12,
) -> list[dict[str, Any]]:
    """Search categories, roles, ship classes, and ships (max 12 results).

    Ordering:
      1. In-fleet (total > 0) first
      2. Starts-with match before contains match
      3. Kind order: category, role, class, ship
      4. total desc
      5. name casefold asc
    """
    q = str(query or "").strip().casefold()
    if not q:
        return []

    _cat, idx, _n2i, classes = _ensure_ship_index()
    doc_roles = _active_doctrine_role_tags(doctrine_tag_index)
    doc_label = str(doctrine_name or "").strip()

    # Build full searchable candidate pool once per call (430 ships + ~60 roles/classes/cats).
    pool: list[tuple[str, str, str]] = []  # (kind, name, kind_label)
    pool.append(("everyone", "Everyone", "all"))
    for c in CATEGORIES:
        pool.append(("category", c, "category"))

    roles_seen: dict[str, tuple[str, str]] = {}
    for r in FALLBACK_ROLES:
        src = f"role, {doc_label}" if (doc_label and r.casefold() in doc_roles) else "role, by ship"
        roles_seen[r.casefold()] = (r, src)
    for rcf, rname in doc_roles.items():
        if rcf not in roles_seen:
            src = f"role, {doc_label}" if doc_label else "role, doctrine"
            roles_seen[rcf] = (rname, src)
    for rname, src in roles_seen.values():
        pool.append(("role", rname, src))

    pool.append(("cyno", "Cyno", "role, by ship"))
    pool.append(("dreads", "Dreads", "class"))
    pool.append(("carriers", "Carriers", "class"))

    for cname in classes:
        pool.append(("class", cname, "class"))

    for _tid, (sname, _gid, _gn) in idx.items():
        pool.append(("ship", sname, "ship"))

    # Match via direct name or short-word alias.
    # Exact alias match ranks first even if not currently in fleet (e.g. "ca" -> Carrier, "dread" -> Dreads).
    alias_exact_order: dict[tuple[str, str], int] = {}
    alias_starts: set[tuple[str, str]] = set()
    alias_contains: set[tuple[str, str]] = set()
    for alias, targets_t in SHORT_ALIASES.items():
        if alias == q:
            for pos, (ak, an) in enumerate(targets_t):
                alias_exact_order.setdefault(target_key(ak, an), pos)
        elif alias.startswith(q):
            for ak, an in targets_t:
                alias_starts.add(target_key(ak, an))
        elif q in alias:
            for ak, an in targets_t:
                alias_contains.add(target_key(ak, an))

    ranked: list[tuple[Any, dict[str, Any]]] = []
    seen_keys: set[tuple[str, str]] = set()
    for kind, name, kind_label in pool:
        tk = target_key(kind, name)
        if tk in seen_keys:
            continue
        name_cf = name.casefold()
        is_alias_exact = tk in alias_exact_order
        match_rank: int | None = None
        if is_alias_exact or name_cf == q:
            match_rank = 0
        elif name_cf.startswith(q) or tk in alias_starts:
            match_rank = 1
        elif q in name_cf or tk in alias_contains:
            match_rank = 2
        if match_rank is None:
            continue
        seen_keys.add(tk)
        linked, total = compute_targets_reach([(kind, name)], message_reach, doctrine_tag_index)
        cnt_str = format_count_pair(linked, total)
        in_fleet_rank = 0 if total > 0 else 1
        alias_exact_rank = 0 if is_alias_exact else 1
        alias_pos = alias_exact_order.get(tk, 999)
        # Avoid redundant "Cyno" vs "Force Recon" clutter only when unrelated; keep both clear.
        display = f"{name:<22} {kind_label:<18} {cnt_str}"
        item = {
            "kind": kind,
            "name": name,
            "kind_label": kind_label,
            "value_key": f"{kind}:{name}",
            "display_label": display,
            "with_pilot": linked,
            "total": total,
        }
        sort_key = (
            alias_exact_rank,
            alias_pos,
            in_fleet_rank,
            match_rank,
            _KIND_ORDER.get(kind, 9),
            -total,
            name_cf,
        )
        ranked.append((sort_key, item))

    ranked.sort(key=lambda pair: pair[0])
    return [it for _k, it in ranked[: max(1, int(max_results))]]


# ── Quick message parser (single & multi-recipient "logi, dps: align out") ───

def _resolve_single_quick_token(
    raw_tok: str,
    message_reach: Any,
    doctrine_name: str,
    doctrine_tag_index: Mapping[int, Iterable[str]] | None,
) -> tuple[str, list[tuple[str, str]], list[str]]:
    """Return ``(status, targets, match_labels)`` for one recipient token."""
    tok = str(raw_tok or "").strip().casefold()
    if not tok:
        return ("no_match", [], [])
    if tok in _QUICK_EXACT_MAP:
        tgts = normalize_targets(_QUICK_EXACT_MAP[tok])
        return ("ok", tgts, [target_display_label(k, n) for k, n in tgts])
    # Exact doctrine role match.
    doc_roles = _active_doctrine_role_tags(doctrine_tag_index)
    if tok in doc_roles:
        return ("ok", [("role", doc_roles[tok])], [doc_roles[tok]])
    # Exact ship or class name match.
    _cat, _idx, n2i, classes = _ensure_ship_index()
    for cn in classes:
        if cn.casefold() == tok:
            return ("ok", [("class", cn)], [cn])
    if tok in n2i:
        nm = resolve_ship_name_offline(n2i[tok])
        if nm:
            return ("ok", [("ship", nm)], [nm])
    # Prefix search fallback.
    hits = search_targets(tok, message_reach, doctrine_name, doctrine_tag_index, max_results=5)
    if not hits:
        return ("no_match", [], [])
    # Exact prefix winner: single hit, or first hit starts with tok and is the only exact alias/prefix.
    if len(hits) == 1:
        h = hits[0]
        return ("ok", [(h["kind"], h["name"])], [target_display_label(h["kind"], h["name"])])
    exact_hits = [h for h in hits if h["name"].casefold() == tok]
    if len(exact_hits) == 1:
        h = exact_hits[0]
        return ("ok", [(h["kind"], h["name"])], [target_display_label(h["kind"], h["name"])])
    return ("ambiguous", [], [target_display_label(h["kind"], h["name"]) for h in hits])


def parse_quick_message_input(
    raw_text: str,
    message_reach: Any = None,
    doctrine_name: str = "",
    doctrine_tag_index: Mapping[int, Iterable[str]] | None = None,
) -> dict[str, Any]:
    """Parse ``"<targets>: <message>"`` or ``"<target> <message>"``."""
    raw = str(raw_text or "").strip()
    if not raw:
        return {
            "status": "empty",
            "targets": [],
            "groups": [],
            "hulls": [],
            "text": "",
            "matches": [],
            "label": "",
        }

    # Multi-recipient colon form: "logi, dps: align out"
    # Treat ':' as separator ONLY when every comma-separated token on the left resolves to ok,
    # so short-form messages containing a time (e.g. "logi align at 12:30") still parse cleanly.
    if ":" in raw:
        left, right = raw.split(":", 1)
        msg_text = " ".join(right.strip().split())
        tokens = [t.strip() for t in left.split(",") if t.strip()]
        if tokens:
            all_targets: list[tuple[str, str]] = []
            all_ok = True
            for tok in tokens:
                st, tgts, _labels = _resolve_single_quick_token(
                    tok, message_reach, doctrine_name, doctrine_tag_index
                )
                if st != "ok":
                    all_ok = False
                    break
                all_targets.extend(tgts)
            if all_ok:
                norm = normalize_targets(all_targets)
                summary = format_targets_summary(norm)
                if not msg_text:
                    return {
                        "status": "no_text",
                        "targets": targets_to_dicts(norm),
                        "groups": [],
                        "hulls": [],
                        "text": "",
                        "matches": [summary],
                        "label": summary,
                    }
                return {
                    "status": "ok",
                    "targets": targets_to_dicts(norm),
                    "groups": [],
                    "hulls": [],
                    "text": msg_text,
                    "matches": [summary],
                    "label": summary,
                }

    # Single-recipient form: check longest multi-word prefix first (class/ship/alias), then first word.
    raw_cf = raw.casefold()
    _cat, _idx, n2i, classes = _ensure_ship_index()
    prefix_candidates: list[str] = list(_QUICK_EXACT_MAP.keys()) + [c.casefold() for c in classes]
    doc_roles = _active_doctrine_role_tags(doctrine_tag_index)
    prefix_candidates.extend(doc_roles.keys())
    # Include active fleet hulls and matching ship names starting with first word.
    by_hull = _active_by_hull(message_reach)
    for hn in by_hull:
        prefix_candidates.append(hn.casefold())
    first_word = raw_cf.split(None, 1)[0]
    for sname_cf in n2i:
        if sname_cf.startswith(first_word):
            prefix_candidates.append(sname_cf)
    prefix_candidates = sorted(set(prefix_candidates), key=len, reverse=True)

    matched_prefix = ""
    for cand in prefix_candidates:
        clen = len(cand)
        if raw_cf == cand or (raw_cf.startswith(cand) and raw[clen].isspace()):
            matched_prefix = cand
            break

    if matched_prefix:
        msg_text = " ".join(raw[len(matched_prefix):].strip().split())
        st, tgts, labels = _resolve_single_quick_token(
            matched_prefix, message_reach, doctrine_name, doctrine_tag_index
        )
    else:
        parts = raw.split(None, 1)
        tok = parts[0]
        msg_text = " ".join(parts[1].strip().split()) if len(parts) > 1 else ""
        st, tgts, labels = _resolve_single_quick_token(
            tok, message_reach, doctrine_name, doctrine_tag_index
        )

    if st != "ok":
        return {
            "status": st,
            "targets": [],
            "groups": [],
            "hulls": [],
            "text": msg_text,
            "matches": labels,
            "label": "",
        }
    norm = normalize_targets(tgts)
    summary = format_targets_summary(norm)
    if not msg_text:
        return {
            "status": "no_text",
            "targets": targets_to_dicts(norm),
            "groups": [],
            "hulls": [],
            "text": "",
            "matches": [summary],
            "label": summary,
        }
    return {
        "status": "ok",
        "targets": targets_to_dicts(norm),
        "groups": [],
        "hulls": [],
        "text": msg_text,
        "matches": [summary],
        "label": summary,
    }


def format_send_preview(
    targets: Iterable[Any] | None,
    text: str,
    message_reach: Any,
    doctrine_tag_index: Mapping[int, Iterable[str]] | None = None,
    *,
    connected: bool = True,
) -> str:
    """Format preview line: ``To Logi, Moa: "Align out"   reaches 16 of 19``."""
    norm = normalize_targets(targets)
    summary = format_targets_summary(norm)
    clean_text = " ".join(str(text or "").strip().split())
    if not summary and not clean_text:
        return "Select target & message"
    if not summary:
        return f'Select target for: "{clean_text}"'
    if not connected:
        if not clean_text:
            return f"To {summary}"
        return f'To {summary}: "{clean_text}"'
    linked, total = compute_targets_reach(norm, message_reach, doctrine_tag_index)
    if not clean_text:
        return f"To {summary}   reaches {linked} of {total}"
    return f'To {summary}: "{clean_text}"   reaches {linked} of {total}'


_SPLIT_RE = re.compile(r"\s*,\s*")


def split_quick_recipient_prefix(raw_text: str) -> tuple[str, str]:
    """Return ``(fixed_prefix, active_token)`` for autocomplete in Quick message."""
    raw = str(raw_text or "")
    if ":" in raw:
        return ("", "")
    if "," in raw:
        head, tail = raw.rsplit(",", 1)
        return (f"{head}, ", tail.lstrip())
    return ("", raw.strip())
