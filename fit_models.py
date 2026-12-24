"""Fit / doctrine domain dataclasses + content hashing.

Pure data model for the Fittings tab: parsed fits (`ParsedModule`,
`DroneStack`, `CargoStack`, `ParsedFit`), stored library fits (`Fit`), and
doctrines (`DoctrineMember`, `Doctrine`). Also the default tag vocabulary and a
stable, order-independent `fit_content_hash` used to de-dupe fits on import.

No Tkinter, no network. JSON (de)serialization helpers (`to_dict`/`from_dict`)
keep persistence concerns out of the storage layer's hot path.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

# ── Fitting slots ────────────────────────────────────────────────────────────
SLOT_HIGH = "high"
SLOT_MED = "med"
SLOT_LOW = "low"
SLOT_RIG = "rig"
SLOT_SUBSYSTEM = "subsystem"
SLOT_SERVICE = "service"

# ── Default tag vocabulary (stored in the library file; user-extensible) ──────
DEFAULT_TAGS = [
    "DPS",
    "Links",
    "Logi",
    "EWAR",
    "Webs",
    "Defenders",
    "Tackle",
    "Special",
]


# ── Parsed fit (derived from an EFT/DNA/pyfa/ESI source) ──────────────────────
@dataclass
class ParsedModule:
    type_id: int
    name: str
    slot: str  # one of the SLOT_* values
    charge_type_id: int | None = None
    charge_name: str | None = None
    offline: bool = False


@dataclass
class DroneStack:
    type_id: int
    name: str
    quantity: int


@dataclass
class CargoStack:
    type_id: int
    name: str
    quantity: int


@dataclass
class ParsedFit:
    ship_type_id: int
    ship_name: str
    modules: list[ParsedModule]
    drones: list[DroneStack]
    cargo: list[CargoStack]
    subsystems: list[int]
    name_hint: str | None = None  # fit name parsed from an EFT header, if any


# ── Stored library fit ────────────────────────────────────────────────────────
@dataclass
class Fit:
    id: str
    name: str
    hull_type_id: int
    hull_name: str
    source: str  # one of {"eft", "dna", "pyfa", "esi"}
    raw_text: str
    parsed: ParsedFit
    dna: str
    notes: str
    esi_fitting_ids: dict[int, int]  # character_id -> fitting_id
    created: str
    modified: str


# ── Doctrines ─────────────────────────────────────────────────────────────────
@dataclass
class DoctrineMember:
    fit_id: str
    tags: list[str]
    order: int
    ideal_mode: str | None = None      # "percent" | "count" | "off" | None
    ideal_min: int | None = None
    ideal_max: int | None = None       # None = no upper bound (e.g. defenders)
    # Per-fit market seed target (units of THIS fit that count as "fully seeded").
    # None = "inherit the doctrine's seed_target (which itself falls back to the
    # global config["market"]["seed_target"] default)". Lets a doctrine seed e.g.
    # 50 stabbers / 20 scythes / 10 bifrosts rather than a flat N of every hull.
    # Resolved via fc_gui._market_seed_target(doctrine, member).
    seed_target: int | None = None
    # Alternate fits this slot can fly ("refits"), ordered; `[0]` is the DEFAULT
    # (what "Reset refits" returns to) and `fit_id` is the ACTIVE one. An EMPTY
    # list means a plain member — exactly today's shape, serialized to a
    # byte-identical dict (the zero-migration guarantee).
    #
    # Invariants on a store-managed member: `refits == []` OR `fit_id in refits`,
    # and every refit shares the active fit's `hull_type_id` (a refit is the same
    # ship, differently fitted — a different hull is a different slot). Both are
    # enforced by `fittings_store.add_refit`, NOT by this loader: a hand-edited
    # library that breaks either is tolerated on load (consumers read `fit_id`
    # and see one fit per slot regardless) and normalised by the store's first
    # mutation of that slot. Never mutate on load.
    #
    # Design rule (see fittings_store's module docstring): `fit_id` is what every
    # "which fit is this ship" consumer reads; only the MOTD palette, the market
    # enumerators and the library membership views may enumerate `refits`.
    refits: list[str] = field(default_factory=list)


_GROUP_SOURCE_STRIP_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


def _clean_group_source_str(value, max_len: int) -> str:
    if not isinstance(value, str):
        return ""
    return _GROUP_SOURCE_STRIP_RE.sub("", value).strip()[:max_len].rstrip()


def normalize_group_source(raw) -> dict | None:
    """Validate and clean a doctrine's ``group_source`` metadata dict.

    Returns ``None`` when ``raw`` is not a dict or carries neither a non-empty
    ``group_id`` nor a non-empty ``group_name``. Strips control characters
    (``0x00–0x1F``, ``0x7F–0x9F``) and lone surrogates (``0xD800–0xDFFF``),
    trims whitespace, and clips fields to their maximum lengths. Only includes
    ``"merged": True`` / ``"modified": True`` when explicitly ``True``."""
    if not isinstance(raw, dict):
        return None
    group_id = _clean_group_source_str(raw.get("group_id"), 64)
    group_name = _clean_group_source_str(raw.get("group_name"), 80)
    rev_raw = raw.get("revision")
    revision = (
        rev_raw
        if isinstance(rev_raw, int) and not isinstance(rev_raw, bool) and rev_raw >= 0
        else 0
    )
    imported_at = _clean_group_source_str(raw.get("imported_at"), 40)
    if not group_id and not group_name:
        return None
    out: dict = {
        "group_id": group_id,
        "group_name": group_name,
        "revision": revision,
        "imported_at": imported_at,
    }
    if raw.get("merged") is True:
        out["merged"] = True
    if raw.get("modified") is True:
        out["modified"] = True
    return out


@dataclass
class Doctrine:
    id: str
    name: str
    description: str
    members: list[DoctrineMember]
    created: str
    modified: str
    # Per-doctrine ideal-% exemptions. Tagged-union entry dicts:
    #   {"kind": "capital"} | {"kind": "group", "id": int, "name": str}
    #   | {"kind": "type", "id": int, "name": str}
    # Semantics: None = "use STANDARD_EXEMPTIONS" (never customized); [] = explicitly
    # none; [...] = that explicit list. See fleet_guidance.effective_exemptions.
    exemptions: list[dict] | None = None
    # Per-doctrine market seed target (how many of each fit counts as "fully
    # seeded"). None = "use the global config["market"]["seed_target"] default"
    # — a throwaway-frigate doctrine and a battleship doctrine can want very
    # different targets. Resolved via fc_gui._market_seed_target.
    seed_target: int | None = None
    # Optional origin metadata stamped when a doctrine arrives from (or is
    # merged with) a group configuration file. Omitted from JSON when None.
    group_source: dict | None = None


# ── Content hashing (order-independent, for de-dupe) ──────────────────────────
def _orderable(value):
    """Ordering stand-in for a column that may be ``None``.

    ``charge_type_id`` is None for an empty gun and an int for a loaded one, so
    a fit carrying both of the SAME module type -- one loaded launcher and one
    empty, an entirely ordinary EFT -- made the raw tuple sort raise
    ``TypeError`` comparing None with an int. (``quantity`` is the same hazard
    one column over: a stored ``"quantity": null`` loads as None, because
    ``dict.get`` returns the stored None rather than the default.)

    ``-1`` is the stand-in: every real type id and quantity is >= 0, so an
    absent value sorts below all of them, and the relative order of values that
    never mixed None with an int is EXACTLY what it was. This is used as a sort
    KEY only -- the hashed tuples are the originals, so every fit that hashed
    before this fix keeps the hash it had.
    """
    return -1 if value is None else value


def fit_content_hash(parsed: ParsedFit) -> str:
    """Return a stable, order-independent hash of a fit's contents.

    Canonicalizes the hull plus sorted module/drone/cargo/subsystem tuples so
    two fits with identical contents in a different order hash the same. Slot
    and loaded-charge identity are part of a module's identity; instance order
    and display names are not.

    The sorts are keyed through :func:`_orderable` so a None charge or quantity
    orders instead of raising; see that function for why the digests are
    unchanged.
    """
    modules = sorted(
        ((m.type_id, m.slot, m.charge_type_id, bool(m.offline))
         for m in parsed.modules),
        key=lambda row: (row[0], row[1], _orderable(row[2]), row[3]),
    )
    drones = sorted(((d.type_id, d.quantity) for d in parsed.drones),
                    key=lambda row: (row[0], _orderable(row[1])))
    cargo = sorted(((c.type_id, c.quantity) for c in parsed.cargo),
                   key=lambda row: (row[0], _orderable(row[1])))
    subsystems = sorted(parsed.subsystems)
    canonical = (parsed.ship_type_id, modules, drones, cargo, subsystems)
    return hashlib.sha1(repr(canonical).encode("utf-8")).hexdigest()


# ── JSON (de)serialization helpers ────────────────────────────────────────────
def parsed_fit_to_dict(parsed: ParsedFit) -> dict:
    return {
        "ship_type_id": parsed.ship_type_id,
        "ship_name": parsed.ship_name,
        "modules": [
            {
                "type_id": m.type_id,
                "name": m.name,
                "slot": m.slot,
                "charge_type_id": m.charge_type_id,
                "charge_name": m.charge_name,
                "offline": m.offline,
            }
            for m in parsed.modules
        ],
        "drones": [
            {"type_id": d.type_id, "name": d.name, "quantity": d.quantity}
            for d in parsed.drones
        ],
        "cargo": [
            {"type_id": c.type_id, "name": c.name, "quantity": c.quantity}
            for c in parsed.cargo
        ],
        "subsystems": list(parsed.subsystems),
        "name_hint": parsed.name_hint,
    }


def parsed_fit_from_dict(data: dict) -> ParsedFit:
    return ParsedFit(
        ship_type_id=data["ship_type_id"],
        ship_name=data.get("ship_name", ""),
        modules=[
            ParsedModule(
                type_id=m["type_id"],
                name=m.get("name", ""),
                slot=m.get("slot", ""),
                charge_type_id=m.get("charge_type_id"),
                charge_name=m.get("charge_name"),
                offline=m.get("offline", False),
            )
            for m in data.get("modules", [])
        ],
        drones=[
            DroneStack(type_id=d["type_id"], name=d.get("name", ""),
                       quantity=d.get("quantity", 0))
            for d in data.get("drones", [])
        ],
        cargo=[
            CargoStack(type_id=c["type_id"], name=c.get("name", ""),
                       quantity=c.get("quantity", 0))
            for c in data.get("cargo", [])
        ],
        subsystems=list(data.get("subsystems", [])),
        name_hint=data.get("name_hint"),
    )


def fit_to_dict(fit: Fit) -> dict:
    return {
        "id": fit.id,
        "name": fit.name,
        "hull_type_id": fit.hull_type_id,
        "hull_name": fit.hull_name,
        "source": fit.source,
        "raw_text": fit.raw_text,
        "parsed": parsed_fit_to_dict(fit.parsed),
        "dna": fit.dna,
        "notes": fit.notes,
        # JSON object keys are always strings; coerce character ids on the way out.
        "esi_fitting_ids": {str(k): v for k, v in fit.esi_fitting_ids.items()},
        "created": fit.created,
        "modified": fit.modified,
    }


def fit_from_dict(data: dict) -> Fit:
    raw_ids = data.get("esi_fitting_ids", {}) or {}
    esi_fitting_ids: dict[int, int] = {}
    for k, v in raw_ids.items():
        try:
            esi_fitting_ids[int(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return Fit(
        id=data["id"],
        name=data.get("name", ""),
        hull_type_id=data.get("hull_type_id", 0),
        hull_name=data.get("hull_name", ""),
        source=data.get("source", ""),
        raw_text=data.get("raw_text", ""),
        parsed=parsed_fit_from_dict(data.get("parsed", {})),
        dna=data.get("dna", ""),
        notes=data.get("notes", ""),
        esi_fitting_ids=esi_fitting_ids,
        created=data.get("created", ""),
        modified=data.get("modified", ""),
    )


def doctrine_member_to_dict(member: DoctrineMember) -> dict:
    d = {"fit_id": member.fit_id, "tags": list(member.tags), "order": member.order}
    if member.ideal_mode is not None:
        d["ideal_mode"] = member.ideal_mode
    if member.ideal_min is not None:
        d["ideal_min"] = member.ideal_min
    if member.ideal_max is not None:
        d["ideal_max"] = member.ideal_max
    # Serialize seed_target ONLY when overridden (None omitted so absence ==
    # "inherit the doctrine seed target"; older libraries without the key load
    # back as None, unaffected). Mirrors the doctrine-level seed_target/exemptions.
    if member.seed_target is not None:
        d["seed_target"] = member.seed_target
    # Serialize refits ONLY when the slot HAS them (same omit-when-default
    # discipline as seed_target). A plain member therefore produces a dict
    # byte-identical to the one it produced before refits existed — that is the
    # zero-migration guarantee, and an older build reading a newer library just
    # ignores the extra key on the slots that do carry it.
    if member.refits:
        d["refits"] = list(member.refits)
    return d


def doctrine_member_from_dict(d: dict) -> DoctrineMember:
    return DoctrineMember(
        fit_id=d["fit_id"],
        tags=list(d.get("tags", [])),
        order=d.get("order", 0),
        ideal_mode=d.get("ideal_mode"),
        ideal_min=d.get("ideal_min"),
        ideal_max=d.get("ideal_max"),
        seed_target=d.get("seed_target"),
        # Absent key (every library written before refits existed) => []. So does
        # any non-list value: a stored null, and a hand-edited `"refits": "abc"`
        # — which `list()` would otherwise turn into the three fit ids
        # ['a', 'b', 'c'] rather than rejecting. The CONTENTS are loaded
        # verbatim: normalisation is the store's job, on mutation, never here.
        refits=list(d["refits"]) if isinstance(d.get("refits"), list) else [],
    )


def doctrine_to_dict(doctrine: Doctrine) -> dict:
    d = {
        "id": doctrine.id,
        "name": doctrine.name,
        "description": doctrine.description,
        "members": [doctrine_member_to_dict(m) for m in doctrine.members],
        "created": doctrine.created,
        "modified": doctrine.modified,
    }
    # Serialize exemptions ONLY when customized (None omitted so absence == "use
    # STANDARD_EXEMPTIONS"; an explicit [] is preserved to mean "no exemptions").
    if doctrine.exemptions is not None:
        d["exemptions"] = [dict(e) for e in doctrine.exemptions]
    # Serialize seed_target ONLY when overridden (None omitted so absence == "use
    # the global market seed_target default"; older libraries without the key load
    # back as None, unaffected).
    if doctrine.seed_target is not None:
        d["seed_target"] = doctrine.seed_target
    src = normalize_group_source(doctrine.group_source)
    if src is not None:
        d["group_source"] = src
    return d


def doctrine_from_dict(data: dict) -> Doctrine:
    return Doctrine(
        id=data["id"],
        name=data.get("name", ""),
        description=data.get("description", ""),
        members=[doctrine_member_from_dict(m) for m in data.get("members", [])],
        created=data.get("created", ""),
        modified=data.get("modified", ""),
        exemptions=data.get("exemptions"),
        seed_target=data.get("seed_target"),
        group_source=normalize_group_source(data.get("group_source")),
    )
