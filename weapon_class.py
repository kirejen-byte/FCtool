"""Offline weapon classifier for combat readouts (Tk-free, no network).

Maps an EVE weapon/charge/drone name from a combat log line into one of the
four wire-protocol weapon classes: ``"gun" | "drone" | "area" | "other"``.

SDE group IDs verified against the bundled ``inv_groups.json``:
- Guns (53 Energy, 55 Projectile, 74 Hybrid, 1986 Precursor)
- Drones (97 Proximity, 100 Combat, 5239 Hybrid -- NOT Fighters)
- Area (72 Smart Bomb, 90 Bomb, 842 Burst Projectors, 862 Missile Launcher Bomb,
  863 Bomb ECM, 864 Bomb Energy, 1328 Structure Guided Bomb Launcher,
  1331 Structure Burst Projector, 1548 Guided Bomb, 4060 Vorton Projector)
"""
from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from type_catalog import TypeCatalog

GUN_GROUPS: frozenset[int] = frozenset({53, 55, 74, 1986})
DRONE_GROUPS: frozenset[int] = frozenset({97, 100, 5239})
AREA_GROUPS: frozenset[int] = frozenset({
    72, 90, 842, 862, 863, 864, 1328, 1331, 1548, 4060,
})

_GROUP_OF_PREFIX_RE = re.compile(r"^group\s+of\s+", re.IGNORECASE)
_AREA_SUBSTRINGS: tuple[str, ...] = (
    "smartbomb",
    "vorton projector",
    "burst projector",
)
_BOMB_WORD_RE = re.compile(r"\bbombs?\b")

_DEFAULT_CATALOG_LOCK = threading.Lock()
_DEFAULT_CATALOG: "TypeCatalog | None" = None


def _get_default_catalog() -> "TypeCatalog":
    global _DEFAULT_CATALOG
    if _DEFAULT_CATALOG is None:
        with _DEFAULT_CATALOG_LOCK:
            if _DEFAULT_CATALOG is None:
                from type_catalog import TypeCatalog
                _DEFAULT_CATALOG = TypeCatalog(esi=None)
    return _DEFAULT_CATALOG


def classify_weapon(
    weapon_name: str,
    catalog: "TypeCatalog | None" = None,
) -> str:
    """Classify an EVE weapon name as ``"gun" | "drone" | "area" | "other"``.

    Uses an offline ``TypeCatalog`` lookup first. Substring fallback runs ONLY
    when the name cannot be resolved to a bundled type ID (e.g. mutated,
    abyssal, or unrecognized names).
    """
    if not isinstance(weapon_name, str):
        return "other"
    cleaned = _GROUP_OF_PREFIX_RE.sub("", weapon_name.strip()).strip()
    if not cleaned:
        return "other"

    cat = catalog if catalog is not None else _get_default_catalog()
    tid = cat.resolve_id(cleaned)
    if tid is not None:
        gid = cat.group_of(tid, offline=True)
        if gid in GUN_GROUPS:
            return "gun"
        if gid in DRONE_GROUPS:
            return "drone"
        if gid in AREA_GROUPS:
            return "area"
        return "other"

    low = cleaned.lower()
    if any(token in low for token in _AREA_SUBSTRINGS) or _BOMB_WORD_RE.search(low):
        return "area"
    return "other"
