"""Pure move model for the fit editor: positions, moves and static fitting rules.

The drag-and-drop fit editor (library detail pane and the temporary-fit
window) describes every gesture as a move from one :class:`Pos` to another.
This module answers two questions about such a move, and nothing else:

* :func:`apply_move` -- what does the fit look like afterwards?  It returns a
  NEW :class:`~fit_models.ParsedFit` (the input is never touched) plus notes
  about loaded charges (owner decision D2), and raises ``ValueError`` for a
  pair that makes no structural sense (a drone onto a slot, cargo onto the
  cargo hold it is already in, an index out of range, ...).
* :func:`static_problems` -- does the move break a FITTING RULE: wrong rack,
  not a module, no free slot, no free hardpoint, wrong rig size, a
  ``canFitShip*`` restriction, ``maxGroupFitted`` / ``maxTypeFitted``, a charge
  the module cannot use, a non-drone in the drone bay.  Owner decision D3
  ("don't make it worse"): a problem is reported only when the move made it
  WORSE than it was before, so a fit imported already broken stays editable.

On top of those two, :func:`budgets` reads the fit's all-V resource budgets
(CPU, powergrid, calibration, cargo and drone-bay volume, drone bandwidth) from
ONE engine evaluation, and :func:`try_move` is the single question the views
ask: apply the move, collect the static problems, compare the budgets before
and after (D3 again: only an overflow the move CREATES or ENLARGES refuses it),
and answer with a :class:`MoveResult`.  :class:`UndoStack` holds the session's
per-fit undo history (owner decision D1).

Positions.  ``Pos.kind`` is one of

* ``"slot"`` -- the ``index``-th module of ``rack`` in ORDER OF APPEARANCE in
  ``parsed.modules`` (modules of other racks are skipped when counting);
* ``"cargo"`` / ``"drone"`` -- ``parsed.cargo[index]`` / ``parsed.drones[index]``;
  as a TARGET a cargo row means the hold and a drone row means the bay;
* targets only: ``"empty"`` (a free slot of ``rack``), ``"hold"``, ``"bay"``,
  ``"trash"``;
* source only: ``"new"`` (``type_id`` x ``quantity`` from the item browser).

Subsystems are not editable (owner decision D5): they live on
``parsed.subsystems``, are never addressed by a ``Pos``, and only feed
:func:`hull_slots`.

PURE: standard library + the dogma table + the fit-sim stack below it.  No Tk,
no I/O, no module-level state.  Every dogma read raises
``dogma_data.DogmaUnavailable`` until the table is loaded; the caller decides
what an unloaded table means (the views render the fit inert).
"""
from __future__ import annotations

import collections
import dataclasses
from typing import Callable, Hashable, NamedTuple

import dogma_data
import fit_sim
import fit_sim_stats
from fit_models import CargoStack, DroneStack, ParsedFit, ParsedModule

#: The racks a :class:`Pos` can address, in display order.
RACKS = ("high", "med", "low", "rig")

# -- attribute ids (SDE dogmaAttributes; the table carries no names) ----------
ATTR_HIGH_SLOTS = 14            # hiSlots
ATTR_MED_SLOTS = 13             # medSlots
ATTR_LOW_SLOTS = 12             # lowSlots
ATTR_RIG_SLOTS = 1137           # rigSlots
ATTR_TURRET_HARDPOINTS = 102    # turretSlotsLeft (the hull's total)
ATTR_LAUNCHER_HARDPOINTS = 101  # launcherSlotsLeft (the hull's total)
ATTR_CALIBRATION = 1132         # upgradeCapacity
ATTR_RIG_SIZE = 1547            # rigSize (hull AND rig)
ATTR_MAX_GROUP_FITTED = 1544    # maxGroupFitted
ATTR_MAX_TYPE_FITTED = 2431     # maxTypeFitted
ATTR_HIGH_SLOT_MOD = 1374       # hiSlotModifier (T3 subsystem)
ATTR_MED_SLOT_MOD = 1375        # medSlotModifier
ATTR_LOW_SLOT_MOD = 1376        # lowSlotModifier
ATTR_TURRET_MOD = 1368          # turretHardPointModifier
ATTR_LAUNCHER_MOD = 1369        # launcherHardPointModifier
# budgets
ATTR_CPU = 50                   # cpu (a module's need)
ATTR_POWER = 30                 # power (a module's need)
ATTR_CPU_OUTPUT = 48            # cpuOutput (the ship's total)
ATTR_POWER_OUTPUT = 11          # powerOutput (the ship's total)
ATTR_UPGRADE_COST = 1153        # upgradeCost (a rig's calibration)
ATTR_CAPACITY = 38              # capacity: the HULL's cargo; on a module the
                                # charge capacity (:func:`_can_load`)
ATTR_VOLUME = 161               # volume (modules carry their PACKAGED volume)
ATTR_DRONE_CAPACITY = 283       # droneCapacity (the bay)
ATTR_DRONE_BANDWIDTH = 1271     # droneBandwidth (the ship's total)
ATTR_DRONE_BANDWIDTH_USED = 1272  # droneBandwidthUsed (per drone)
#: The holds D4 merges into the ONE cargo hold: the cargo itself (MODIFIED, so
#: an expanded cargohold counts) plus the bays a capital / black-ops EFT's
#: cargo section also fills.  Each reads 0 when the hull lacks it.
ATTR_FUEL_BAY = 1549            # specialFuelBayCapacity
ATTR_AMMO_HOLD = 1573           # specialAmmoHoldCapacity
ATTR_FLEET_HANGAR = 912         # fleetHangarCapacity
CARGO_HOLD_ATTRS = (ATTR_CAPACITY, ATTR_FUEL_BAY, ATTR_AMMO_HOLD,
                    ATTR_FLEET_HANGAR)
#: Fighters live in the fighter bay, which Step 1 does not budget: they never
#: count against the cargo hold or the drone bay.
CATEGORY_FIGHTER = 87

#: ``canFitShipGroup01`` .. ``canFitShipGroup20`` -- NON-contiguous ids (the
#: names are zero-padded in the SDE; measured on build 3693310).
CAN_FIT_SHIP_GROUP_ATTRS = (1298, 1299, 1300, 1301, 1872, 1879, 1880, 1881,
                            2065, 2396, 2476, 2477, 2478, 2479, 2480, 2481,
                            2482, 2483, 2484, 2485)
#: ``canFitShipType1`` .. ``canFitShipType12`` -- NON-contiguous, not padded.
CAN_FIT_SHIP_TYPE_ATTRS = (1302, 1303, 1304, 1305, 1944, 2103, 2463, 2486,
                           2487, 2488, 2758, 5948)

# -- effect ids ----------------------------------------------------------------
EFFECT_LO_POWER = 11
EFFECT_HI_POWER = 12
EFFECT_MED_POWER = 13
EFFECT_RIG_SLOT = 2663
EFFECT_SUBSYSTEM = 3772

#: Slot effect -> rack, in the order :func:`rack_of` tests them.
_RACK_EFFECTS = ((EFFECT_HI_POWER, "high"), (EFFECT_MED_POWER, "med"),
                 (EFFECT_LO_POWER, "low"), (EFFECT_RIG_SLOT, "rig"))

_SOURCE_KINDS = ("slot", "cargo", "drone", "new")
_TARGET_KINDS = ("slot", "cargo", "drone", "empty", "hold", "bay", "trash")


class Pos(NamedTuple):
    """One end of a move. See the module docstring for the kinds."""
    kind: str
    rack: str | None = None
    index: int = 0
    type_id: int = 0
    quantity: int = 1


class HullSlots(NamedTuple):
    """The hull's slot layout plus every fitted subsystem's modifiers."""
    high: int
    med: int
    low: int
    rig: int
    turrets: int
    launchers: int
    calibration: float
    rig_size: int


# -- dogma reads ---------------------------------------------------------------
def _attrs(type_id: int) -> dict:
    """The type's own attribute values, ``{}`` for a type the table lacks.
    ``DogmaUnavailable`` propagates."""
    try:
        return dogma_data.type_attrs(type_id)
    except (KeyError, ValueError):
        return {}


def _attr(attrs: dict, attr_id: int) -> float:
    """One attribute with the table's default filled in (absent = default)."""
    value = attrs.get(attr_id)
    if value is None:
        return dogma_data.attr_info(attr_id).default
    return float(value)


def _effects(type_id: int) -> tuple[int, ...]:
    try:
        return dogma_data.type_effects(type_id)
    except KeyError:
        return ()


def _category(type_id: int) -> int:
    try:
        return dogma_data.type_category(type_id)
    except KeyError:
        return 0


def _group(type_id: int) -> int:
    try:
        return dogma_data.type_group(type_id)
    except KeyError:
        return 0


def hull_slots(parsed: ParsedFit) -> HullSlots:
    """Slot counts, hardpoints, calibration and rig size of the fit's hull.

    A Tech III hull publishes no slot counts at all (absent = 0): its fitted
    subsystems' slot and hardpoint modifiers are added on top.  An unknown
    hull reads as all zeros.  Needs the dogma table."""
    hull = _attrs(parsed.ship_type_id)
    high = _attr(hull, ATTR_HIGH_SLOTS)
    med = _attr(hull, ATTR_MED_SLOTS)
    low = _attr(hull, ATTR_LOW_SLOTS)
    turrets = _attr(hull, ATTR_TURRET_HARDPOINTS)
    launchers = _attr(hull, ATTR_LAUNCHER_HARDPOINTS)
    for subsystem_id in parsed.subsystems or ():
        sub = _attrs(subsystem_id)
        high += _attr(sub, ATTR_HIGH_SLOT_MOD)
        med += _attr(sub, ATTR_MED_SLOT_MOD)
        low += _attr(sub, ATTR_LOW_SLOT_MOD)
        turrets += _attr(sub, ATTR_TURRET_MOD)
        launchers += _attr(sub, ATTR_LAUNCHER_MOD)
    return HullSlots(
        high=int(high), med=int(med), low=int(low),
        rig=int(_attr(hull, ATTR_RIG_SLOTS)),
        turrets=int(turrets), launchers=int(launchers),
        calibration=float(_attr(hull, ATTR_CALIBRATION)),
        rig_size=int(_attr(hull, ATTR_RIG_SIZE)))


def rack_of(type_id: int) -> str | None:
    """The rack a module fits (its slot effect), or None when the type is not a
    fittable module -- a charge, a drone, a subsystem (D5), a hull, or a type
    the table does not carry.  Needs the dogma table."""
    effects = _effects(type_id)
    for effect_id, rack in _RACK_EFFECTS:
        if effect_id in effects:
            return rack
    return None


def _can_load(module_type_id: int, charge_type_id: int) -> bool:
    """Can this module LOAD this charge?  The stats engine's own loadability
    test (charge group + size + category, :func:`fit_sim_stats._weapon_accepts`
    -- not changed here: its Tk-thread timings are pinned) AND the charge's
    ``volume`` fits the module's ``capacity``, as EVE refuses a Cap Booster
    3200 in a Medium Capacitor Booster.  The volume test is skipped when
    either attribute is absent (the table cannot say).  Needs the table."""
    if not fit_sim_stats._weapon_accepts(module_type_id, charge_type_id):
        return False
    capacity = _attrs(module_type_id).get(ATTR_CAPACITY)
    volume = _attrs(charge_type_id).get(ATTR_VOLUME)
    if capacity is None or volume is None:
        return True
    return float(volume) <= float(capacity)


def _article(name: str) -> str:
    """``"an"`` before a vowel (Apostle, Eos, Ishtar), else ``"a"``."""
    return "an" if name[:1].lower() in ("a", "e", "i", "o", "u") else "a"


# -- moves -----------------------------------------------------------------------
def _label(name: str | None, type_id: int, name_of=None) -> str:
    """A row's display name: its own, else ``name_of``'s, else the id."""
    if name:
        return name
    if name_of is not None:
        resolved = name_of(type_id)
        if resolved:
            return resolved
    return str(type_id)


def _copy(parsed: ParsedFit) -> ParsedFit:
    """A deep-enough copy: new lists AND new row objects, so a caller mutating
    the result can never reach the input."""
    return dataclasses.replace(
        parsed,
        modules=[dataclasses.replace(m) for m in parsed.modules],
        drones=[dataclasses.replace(d) for d in parsed.drones],
        cargo=[dataclasses.replace(c) for c in parsed.cargo],
        subsystems=list(parsed.subsystems or ()))


def _slot_index(parsed: ParsedFit, rack, index: int) -> int:
    """``parsed.modules`` index of the ``index``-th module of ``rack``."""
    if rack not in RACKS:
        raise ValueError(f"no such rack: {rack!r}")
    positions = [i for i, m in enumerate(parsed.modules) if m.slot == rack]
    if not 0 <= index < len(positions):
        raise ValueError(f"no module at {rack} slot {index}")
    return positions[index]


def _row_index(rows: list, index: int, what: str) -> int:
    if not 0 <= index < len(rows):
        raise ValueError(f"no {what} row {index}")
    return index


def _merge(rows: list, factory, type_id: int, name: str, quantity: int) -> None:
    """Add ``quantity`` to the first same-type stack, else append a new one."""
    for row in rows:
        if row.type_id == type_id:
            row.quantity += quantity
            return
    rows.append(factory(type_id=type_id, name=name, quantity=quantity))


def _append_to_rack(modules: list, module: ParsedModule) -> None:
    """Insert right after the rack's last module (at the end when it has none)."""
    last = -1
    for i, existing in enumerate(modules):
        if existing.slot == module.slot:
            last = i
    if last < 0:
        modules.append(module)
    else:
        modules.insert(last + 1, module)


def _unload_note(module: ParsedModule, notes: list, name_of) -> None:
    if module.charge_type_id is not None:
        notes.append(
            f"{_label(module.charge_name, module.charge_type_id, name_of)} "
            f"unloaded from {_label(module.name, module.type_id, name_of)}")


def _load_charge(module: ParsedModule, type_id: int, name: str, notes: list,
                 name_of) -> None:
    """D2: a charge dropped onto a fitted module loads it (nothing displaced,
    the cargo stack is not consumed); a different charge already loaded is
    unloaded first."""
    if module.charge_type_id is not None and module.charge_type_id != type_id:
        _unload_note(module, notes, name_of)
    module.charge_type_id = type_id
    module.charge_name = name
    notes.append(f"{_label(name, type_id, name_of)} loaded into "
                 f"{_label(module.name, module.type_id, name_of)}")


def _replace_in_slot(after: ParsedFit, at: int, type_id: int, name: str,
                     notes: list, name_of, *, keep_displaced: bool) -> None:
    """ONE unit of ``type_id`` takes slot ``at``, online.  The displaced module
    goes to the cargo (merged) when ``keep_displaced`` -- a swap with a cargo
    stack -- and is discarded otherwise: a ``new`` item from the browser
    REPLACES the module, as in pyfa (pushing it into the hold made every
    replace on a full hold a cargo refusal).  D2: the incoming module keeps
    the displaced one's charge iff it can load it, otherwise the charge is
    dropped."""
    old = after.modules[at]
    incoming = ParsedModule(type_id=type_id, name=name, slot=old.slot)
    if old.charge_type_id is not None:
        charge = _label(old.charge_name, old.charge_type_id, name_of)
        label = _label(name, type_id, name_of)
        if _can_load(type_id, old.charge_type_id):
            incoming.charge_type_id = old.charge_type_id
            incoming.charge_name = old.charge_name
            notes.append(f"{charge} loaded into {label}")
        else:
            notes.append(f"{charge} dropped: {label} cannot use it")
    after.modules[at] = incoming
    if keep_displaced:
        _merge(after.cargo, CargoStack, old.type_id, old.name, 1)


def _into_slot(after: ParsedFit, at: int, type_id: int, name: str,
               notes: list, name_of, *, keep_displaced: bool) -> bool:
    """Drop one ``type_id`` onto slot ``at``. True when it was a charge that got
    LOADED (nothing displaced, the source not consumed), False when it took
    the slot (``keep_displaced``: see :func:`_replace_in_slot`)."""
    if _category(type_id) == fit_sim.CATEGORY_CHARGE:
        _load_charge(after.modules[at], type_id, name, notes, name_of)
        return True
    _replace_in_slot(after, at, type_id, name, notes, name_of,
                     keep_displaced=keep_displaced)
    return False


def apply_move(parsed: ParsedFit, src: Pos, dst: Pos, *,
               name_of: Callable[[int], str | None] | None = None,
               ) -> tuple[ParsedFit, tuple[str, ...]]:
    """Apply one move. Returns ``(new_fit, notes)``; ``parsed`` is never
    mutated.  ``notes`` names every charge loaded, dropped or unloaded (D2).

    A module dropped onto a fitted module takes its slot: from the cargo it
    is a SWAP (the displaced module goes to the cargo), a ``new`` item
    REPLACES it (the displaced module is discarded, as in pyfa).

    Raises ``ValueError`` for a structurally impossible pair: an unknown kind,
    a target-only kind as the source (or the reverse), an index or rack that
    does not exist, a module onto itself, cargo onto the hold / a drone onto
    the bay it is already in, a drone onto a slot, a fitted module onto the
    drone bay, a ``new`` item into the trash, a ``new`` item with no type or a
    quantity below 1 (hold / bay only -- a slot takes one unit regardless).

    A move that breaks a fitting RULE is NOT an error here: it is applied and
    :func:`static_problems` reports it.  ``name_of`` names ``new`` items (the
    id when it answers nothing); existing rows keep their own names.  Needs
    the dogma table only when the target is a slot (charge detection, D2)."""
    if src.kind not in _SOURCE_KINDS:
        raise ValueError(f"cannot move from {src.kind!r}")
    if dst.kind not in _TARGET_KINDS:
        raise ValueError(f"cannot move to {dst.kind!r}")
    target = {"cargo": "hold", "drone": "bay"}.get(dst.kind, dst.kind)
    after = _copy(parsed)
    notes: list[str] = []

    if target == "slot":
        dst_at = _slot_index(after, dst.rack, dst.index)
    elif target == "empty" and dst.rack not in RACKS:
        raise ValueError(f"no such rack: {dst.rack!r}")

    if src.kind == "slot":
        at = _slot_index(after, src.rack, src.index)
        if target == "slot":
            if at == dst_at:
                raise ValueError("a module cannot be moved onto itself")
            moving, other = after.modules[at], after.modules[dst_at]
            moving.slot, other.slot = other.slot, moving.slot
            after.modules[at], after.modules[dst_at] = other, moving
        elif target == "empty":
            moving = after.modules.pop(at)
            moving.slot = dst.rack
            _append_to_rack(after.modules, moving)
        elif target in ("hold", "trash"):
            moving = after.modules.pop(at)
            _unload_note(moving, notes, name_of)
            if target == "hold":
                _merge(after.cargo, CargoStack, moving.type_id, moving.name, 1)
        else:
            raise ValueError("a fitted module cannot go in the drone bay")

    elif src.kind == "cargo":
        at = _row_index(after.cargo, src.index, "cargo")
        stack = after.cargo[at]
        if target == "hold":
            raise ValueError("the item is already in the cargo hold")
        if target in ("slot", "empty"):
            loaded = False
            if target == "slot":
                loaded = _into_slot(after, dst_at, stack.type_id, stack.name,
                                    notes, name_of, keep_displaced=True)
            else:
                _append_to_rack(after.modules, ParsedModule(
                    type_id=stack.type_id, name=stack.name, slot=dst.rack))
            if not loaded:                  # a loaded charge is not consumed
                stack.quantity -= 1
                if stack.quantity <= 0:
                    after.cargo[:] = [row for row in after.cargo
                                      if row is not stack]
        elif target == "bay":
            after.cargo.pop(at)
            _merge(after.drones, DroneStack, stack.type_id, stack.name,
                   stack.quantity)
        else:                                               # trash
            after.cargo.pop(at)

    elif src.kind == "drone":
        at = _row_index(after.drones, src.index, "drone")
        if target in ("slot", "empty"):
            raise ValueError("a drone cannot be fitted to a slot")
        if target == "bay":
            raise ValueError("the drone is already in the drone bay")
        stack = after.drones.pop(at)
        if target == "hold":
            _merge(after.cargo, CargoStack, stack.type_id, stack.name,
                   stack.quantity)

    else:                                                   # new
        if src.type_id <= 0:
            raise ValueError("a new item needs a type id")
        name = _label(None, src.type_id, name_of)
        if target == "trash":
            raise ValueError("a new item cannot go in the trash")
        if target == "slot":
            _into_slot(after, dst_at, src.type_id, name, notes, name_of,
                       keep_displaced=False)
        elif target == "empty":
            _append_to_rack(after.modules, ParsedModule(
                type_id=src.type_id, name=name, slot=dst.rack))
        else:
            if src.quantity < 1:
                raise ValueError("a new item needs a quantity of at least 1")
            rows, factory = ((after.cargo, CargoStack) if target == "hold"
                             else (after.drones, DroneStack))
            _merge(rows, factory, src.type_id, name, src.quantity)

    return after, tuple(notes)


# -- static rules ------------------------------------------------------------------
def _bump(found: dict, key: tuple, amount: float, message: str) -> None:
    measure, _ = found.get(key, (0, message))
    found[key] = (measure + amount, message)


def _hull_group_limits(hull_id: int) -> dict:
    """``{group_id: limit}`` the HULL forces on a whole group: every hull
    effect row that postAssigns ``maxGroupFitted`` (1544) to a group of the
    ship location, valued at the hull's own modifying attribute.  Today that is
    the six force auxiliaries' effect 8029 (one capacitor booster: the
    boosters carry no ``maxGroupFitted`` of their own).  The hull's limit
    REPLACES a module's own one.

    A hull value of 0 imposes nothing -- deliberately: no row of the shipped
    table has that shape, and EVE / pyfa read a ``maxGroupFitted`` of 0 as "no
    limit", so the modules' own limit (if any) then holds."""
    forced: dict = {}
    hull = _attrs(hull_id)
    for effect_id in _effects(hull_id):
        definition = dogma_data.effect(effect_id)
        for modifier in (definition.modifiers if definition else ()):
            if (modifier.domain == fit_sim.DOMAIN_SHIP
                    and modifier.func == fit_sim.FUNC_LOCATION_GROUP
                    and modifier.modified_attr == ATTR_MAX_GROUP_FITTED
                    and modifier.operation == fit_sim.OP_POST_ASSIGN
                    and modifier.group_id is not None):
                limit = int(_attr(hull, modifier.modifying_attr))
                if limit > 0:
                    forced[int(modifier.group_id)] = limit
    return forced


def _measure_problems(parsed: ParsedFit, name_of, group_name_of) -> dict:
    """Every static problem in ``parsed`` as ``{key: (measure, message)}``, in
    the order the fit presents them.  A measure is a count (offending modules,
    or how far over a limit) so two fits can be compared key by key."""
    found: dict = {}
    slots = hull_slots(parsed)
    hull_id = parsed.ship_type_id
    hull_group = _group(hull_id)
    hull_name = _label(parsed.ship_name, hull_id, name_of)
    rack_used = {rack: 0 for rack in RACKS}
    turrets = launchers = 0
    group_count: dict = {}
    group_limit: dict = {}
    group_label: dict = {}
    group_first: dict = {}
    type_count: dict = {}
    type_limit: dict = {}
    type_label: dict = {}

    for module in parsed.modules:
        if module.slot not in RACKS:
            continue
        type_id = module.type_id
        name = _label(module.name, type_id, name_of)
        attrs = _attrs(type_id)
        effects = _effects(type_id)
        rack_used[module.slot] += 1
        rack = rack_of(type_id)
        if rack is None:
            _bump(found, ("fittable", type_id), 1,
                  f"{name} is not a fittable module")
        elif rack != module.slot:
            _bump(found, ("rack", type_id, module.slot), 1,
                  f"{name} fits a {rack} slot, not a {module.slot} slot")
        if fit_sim_stats.TURRET_FITTED in effects:
            turrets += 1
        if fit_sim_stats.LAUNCHER_FITTED in effects:
            launchers += 1
        if rack == "rig":
            size = int(_attr(attrs, ATTR_RIG_SIZE))
            if size and slots.rig_size and size != slots.rig_size:
                _bump(found, ("rig_size", type_id), 1,
                      f"{name} is the wrong rig size for this hull")
        groups = {int(_attr(attrs, a)) for a in CAN_FIT_SHIP_GROUP_ATTRS} - {0}
        types = {int(_attr(attrs, a)) for a in CAN_FIT_SHIP_TYPE_ATTRS} - {0}
        if (groups or types) and hull_group not in groups \
                and hull_id not in types:
            _bump(found, ("hull", type_id), 1,
                  f"{name} cannot be fitted to {_article(hull_name)} "
                  f"{hull_name}")
        charge_id = module.charge_type_id
        if charge_id is not None and not _can_load(type_id, charge_id):
            charge = _label(module.charge_name, charge_id, name_of)
            _bump(found, ("charge", type_id, charge_id), 1,
                  f"{name} cannot use {charge}")
        group_id = _group(type_id)
        group_count[group_id] = group_count.get(group_id, 0) + 1
        group_first.setdefault(group_id, name)
        limit = int(_attr(attrs, ATTR_MAX_GROUP_FITTED))
        if limit > 0 and (group_id not in group_limit
                          or limit < group_limit[group_id]):
            group_limit[group_id] = limit
            group_label.setdefault(group_id, name)
        type_count[type_id] = type_count.get(type_id, 0) + 1
        limit = int(_attr(attrs, ATTR_MAX_TYPE_FITTED))
        if limit > 0:
            type_limit[type_id] = limit
            type_label.setdefault(type_id, name)

    totals = {"high": slots.high, "med": slots.med, "low": slots.low,
              "rig": slots.rig}
    for rack in RACKS:
        over = rack_used[rack] - totals[rack]
        if over > 0:
            _bump(found, ("slots", rack), over, f"no free {rack} slot")
    for kind, used, total in (("turret", turrets, slots.turrets),
                              ("launcher", launchers, slots.launchers)):
        if used > total:
            _bump(found, ("hardpoint", kind), used - total,
                  f"no free {kind} hardpoint")
    forced = _hull_group_limits(hull_id)
    for group_id, count in group_count.items():
        limit = forced.get(group_id, group_limit.get(group_id, 0))
        if limit > 0 and count > limit:
            label = (group_name_of(group_id) if group_name_of else None) \
                or group_label.get(group_id) or group_first[group_id]
            _bump(found, ("max_group", group_id), count - limit,
                  f"only {limit} {label} can be fitted")
    for type_id, limit in type_limit.items():
        if type_count[type_id] > limit:
            _bump(found, ("max_type", type_id), type_count[type_id] - limit,
                  f"only {limit} {type_label[type_id]} can be fitted")

    for stack in parsed.drones:
        if _category(stack.type_id) != fit_sim.CATEGORY_DRONE:
            name = _label(stack.name, stack.type_id, name_of)
            _bump(found, ("drone", stack.type_id), stack.quantity,
                  f"{name} is not a drone")
    return found


def static_problems(before: ParsedFit, after: ParsedFit, *,
                    name_of: Callable[[int], str | None] | None = None,
                    group_name_of: Callable[[int], str | None] | None = None,
                    ) -> list[str]:
    """The fitting rules ``after`` breaks WORSE than ``before`` did (D3).

    Each problem is measured in both fits (a count of offending modules, or how
    far over a slot / hardpoint / group / type limit) and reported only when
    the move increased it -- a fit imported already broken stays editable, and
    a move that leaves an old problem as it was is not blamed for it.  Message
    texts are pinned by the tests; order follows ``after``'s modules, then slot
    and hardpoint counts, then group / type limits, then the drone bay.

    Names come from the fit rows; ``name_of`` fills a row with no name.
    ``group_name_of`` names a ``maxGroupFitted`` group (the first offending
    module's name otherwise -- the table carries no group names).  Needs the
    dogma table."""
    old = _measure_problems(before, name_of, group_name_of)
    new = _measure_problems(after, name_of, group_name_of)
    out: list[str] = []
    for key, (measure, message) in new.items():
        if measure > old.get(key, (0, ""))[0] and message not in out:
            out.append(message)
    return out


# -- budgets -----------------------------------------------------------------------
class Budget(NamedTuple):
    """One resource: how much the fit uses of how much the hull offers."""
    used: float
    total: float

    @property
    def over(self) -> bool:
        """Over iff ``round(used, 2) > round(total, 2)`` -- the readout shows two
        decimals, so a sub-display overflow is float noise, not a problem."""
        return round(self.used, 2) > round(self.total, 2)


class FitBudgets(NamedTuple):
    """The fit's all-V budgets.  ``bandwidth`` is informational only (D4): it is
    shown, never a reason to refuse a move."""
    cpu: Budget
    pg: Budget
    calibration: Budget
    cargo: Budget
    drone_bay: Budget
    bandwidth: Budget


def _stack_volume(rows) -> float:
    """Sum of ``volume x quantity`` over cargo or drone rows, from the table
    (packaged volumes for modules and ships).  An unknown type weighs nothing;
    a fighter is skipped (it lives in the fighter bay, not budgeted here)."""
    total = 0.0
    for row in rows:
        if _category(row.type_id) == CATEGORY_FIGHTER:
            continue
        total += _attr(_attrs(row.type_id), ATTR_VOLUME) * row.quantity
    return total


def budgets(parsed: ParsedFit) -> FitBudgets:
    """The fit's budgets at All-V skills, from ONE engine evaluation.

    * CPU / powergrid: the MODIFIED ``cpu`` / ``power`` of every module that is
      not offline, against the ship's MODIFIED ``cpuOutput`` / ``powerOutput``
      (so CPU Management, a co-processor or a reactor control unit count, and
      an offline co-processor does not).  A Tech III cruiser's subsystems are
      evaluated (``fit_sim.build_fit(..., subsystems=True)``), so their
      ``cpuOutput`` / ``powerOutput`` / drone bay / bandwidth bonuses reach
      the totals; subsystems use no CPU or powergrid and are never summed;
    * calibration: every module's ``upgradeCost`` (only rigs carry one), an
      offline one included (EVE cannot offline a rig), against the hull's
      ``upgradeCapacity``;
    * cargo (D4: one hold): ``volume x quantity`` of every cargo row except
      fighters, against the ship's MODIFIED ``capacity`` (an expanded
      cargohold counts) PLUS its fuel bay, ammo hold and fleet hangar
      (:data:`CARGO_HOLD_ATTRS`) -- a capital's EFT cargo carries its fuel;
    * drone bay: ``volume x quantity`` of every drone row except fighters,
      against ``droneCapacity``;
    * bandwidth: ``droneBandwidthUsed`` of the drone stacks counted greedily
      in fit order, capped at ``maxActiveDrones`` units in all, against
      ``droneBandwidth`` (fighter stacks skipped).  Informational only.

    Unknown types are skipped by the engine and weigh nothing.  Raises
    ``dogma_data.DogmaUnavailable`` while the table is not loaded."""
    fit = fit_sim.evaluate(fit_sim.build_fit(parsed, subsystems=True))
    ship = fit.ship
    cpu = pg = calibration = 0.0
    for item in fit.modules:
        calibration += fit_sim.attr(item, ATTR_UPGRADE_COST)
        if item.state == fit_sim.STATE_OFFLINE:
            continue
        cpu += fit_sim.attr(item, ATTR_CPU)
        pg += fit_sim.attr(item, ATTR_POWER)

    slots_left = fit_sim_stats._max_active_drones(fit)
    bandwidth = 0.0
    for drone in fit.drones:
        if drone.category_id == CATEGORY_FIGHTER:
            continue
        active = max(0, min(drone.quantity, slots_left))
        slots_left -= active
        bandwidth += active * fit_sim.attr(drone, ATTR_DRONE_BANDWIDTH_USED)

    return FitBudgets(
        cpu=Budget(cpu, fit_sim.attr(ship, ATTR_CPU_OUTPUT)),
        pg=Budget(pg, fit_sim.attr(ship, ATTR_POWER_OUTPUT)),
        calibration=Budget(calibration, fit_sim.attr(ship, ATTR_CALIBRATION)),
        cargo=Budget(_stack_volume(parsed.cargo),
                     sum(fit_sim.attr(ship, a) for a in CARGO_HOLD_ATTRS)),
        drone_bay=Budget(_stack_volume(parsed.drones),
                         fit_sim.attr(ship, ATTR_DRONE_CAPACITY)),
        bandwidth=Budget(bandwidth, fit_sim.attr(ship, ATTR_DRONE_BANDWIDTH)))


#: ``(field, message prefix, unit suffix)`` of every BLOCKING budget, in the
#: order problems are reported.  ``bandwidth`` is deliberately absent (D4).
_BUDGET_MESSAGES = (
    ("cpu", "not enough CPU", " tf"),
    ("pg", "not enough powergrid", " MW"),
    ("calibration", "not enough calibration", ""),
    ("cargo", "not enough cargo space", " m3"),
    ("drone_bay", "not enough drone bay space", " m3"),
)


def _overflow(budget: Budget) -> float:
    """How far over, at the display precision (<= 0 when not over)."""
    return round(round(budget.used, 2) - round(budget.total, 2), 2)


def budget_problems(before: FitBudgets, after: FitBudgets) -> list[str]:
    """The blocking budgets ``after`` overflows WORSE than ``before`` (D3): an
    overflow the move created, or one it made larger.  A fit imported already
    over stays editable by every move that does not add to the overflow."""
    out = []
    for field, prefix, unit in _BUDGET_MESSAGES:
        new = getattr(after, field)
        if not new.over:
            continue
        old = getattr(before, field)
        if old.over and _overflow(new) <= _overflow(old):
            continue
        out.append(f"{prefix}: {new.used:.2f} / {new.total:.2f}{unit}")
    return out


# -- try_move ------------------------------------------------------------------------
class MoveResult(NamedTuple):
    """The verdict on one move.

    ``ok`` is True iff ``problems`` is empty.  ``after`` is the moved fit
    whenever the pair was structurally possible -- also when the move is
    refused, so a view can preview it -- and None only for a structurally
    impossible pair, whose ``ValueError`` text is then the one problem.
    ``before`` / ``after_budgets`` are the budgets either side (the latter
    None exactly when ``after`` is)."""
    ok: bool
    after: ParsedFit | None
    problems: tuple[str, ...]
    notes: tuple[str, ...]
    before: FitBudgets
    after_budgets: FitBudgets | None


def try_move(parsed: ParsedFit, src: Pos, dst: Pos, *,
             name_of: Callable[[int], str | None] | None = None,
             group_name_of: Callable[[int], str | None] | None = None,
             previous: MoveResult | None = None,
             ) -> MoveResult:
    """Should this move be allowed?  Applies it (:func:`apply_move`), then
    collects the static rule problems (:func:`static_problems`) followed by the
    blocking budget problems (:func:`budget_problems`), both D3-aware.

    Never raises for a bad pair: ``apply_move``'s ``ValueError`` becomes
    ``ok=False`` with its text as the one problem.  ``name_of`` reaches both
    ``apply_move`` and ``static_problems``; ``group_name_of`` reaches
    ``static_problems`` (it names a ``maxGroupFitted`` group).

    ``previous`` is the :class:`MoveResult` of the move that PRODUCED
    ``parsed``: its ``after_budgets`` then are ``budgets(parsed)`` and save
    one engine evaluation.  It is used only when ``previous.ok`` and
    ``previous.after is parsed`` (identity, not equality) -- any other
    previous (a refused move, an undo, a reload, another fit) is ignored and
    the budgets are computed fresh, so a stale result can never feed D3 the
    wrong "before".  ``parsed`` is never mutated.
    ``dogma_data.DogmaUnavailable`` propagates (the views render inert)."""
    if (previous is not None and previous.ok
            and previous.after is parsed
            and previous.after_budgets is not None):
        before = previous.after_budgets
    else:
        before = budgets(parsed)
    try:
        after, notes = apply_move(parsed, src, dst, name_of=name_of)
    except ValueError as exc:
        return MoveResult(ok=False, after=None, problems=(str(exc),),
                          notes=(), before=before, after_budgets=None)
    problems = static_problems(parsed, after, name_of=name_of,
                               group_name_of=group_name_of)
    after_budgets = budgets(after)
    problems.extend(budget_problems(before, after_budgets))
    return MoveResult(ok=not problems, after=after, problems=tuple(problems),
                      notes=tuple(notes), before=before,
                      after_budgets=after_budgets)


# -- undo ----------------------------------------------------------------------------
class UndoStack:
    """Per-key undo history (owner decision D1): ``limit`` fits deep per key,
    the oldest dropped first.  A key is any hashable -- a library fit id or a
    temporary-fit key.  Instance state only (session-scoped, never persisted).

    The stack stores the fit objects it is given, not copies: callers replace
    ``fit.parsed`` with :func:`try_move`'s NEW fit rather than mutating the
    old one, so the stored object stays as it was."""

    def __init__(self, limit: int = 20):
        if int(limit) < 1:
            raise ValueError("an undo stack needs a limit of at least 1")
        self.limit = int(limit)
        self._stacks: dict = {}

    def push(self, key: Hashable, parsed: ParsedFit) -> None:
        stack = self._stacks.get(key)
        if stack is None:
            stack = self._stacks[key] = collections.deque(maxlen=self.limit)
        stack.append(parsed)

    def pop(self, key: Hashable) -> ParsedFit | None:
        """The most recent fit pushed under ``key``, or None when empty."""
        stack = self._stacks.get(key)
        if not stack:
            return None
        parsed = stack.pop()
        if not stack:
            del self._stacks[key]
        return parsed

    def depth(self, key: Hashable) -> int:
        return len(self._stacks.get(key) or ())

    def clear(self, key: Hashable) -> None:
        self._stacks.pop(key, None)
