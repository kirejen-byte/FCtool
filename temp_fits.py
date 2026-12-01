"""Temporary doctrine fits: a PURE, memory-only session.

The FC can copy a doctrine slot's fit into a TEMPORARY workspace (MOTD tab,
``Refits`` menu -> "Create temporary fit"), edit it in a pop-out window, and
have the MOTD link that slot to the edited copy until the fleet ends, another
fit is picked for the slot, or FCTool closes. This module owns the session
state and the lifetime rules; the Tk window and the fc_gui wiring consume it.

Design notes (plan ``2026-11-30-fit-drag-drop-editor``, Task 8, D6-D11):

* **Never touches disk.** No file, no JSON, no config: a temp fit lives only in
  a :class:`TempFitSession` instance and dies with it. The only way a temp fit
  reaches the library is the host's "Save as refit" path, which goes through
  the store like any other new fit.
* **Keyed by slot, not by active fit.** :class:`TempKey` names a doctrine slot
  by its DEFAULT refit id (``refits[0]``, or ``fit_id`` for a plain slot) taken
  at creation, and every lookup resolves it through the injected
  ``find_member`` (which matches a slot's active fit OR any of its refits), so
  an active-refit swap never orphans the key.
* **The store API only.** Slot fits are enumerated with
  :func:`fittings_store.slot_fit_ids` -- this module never reads ``refits``
  itself (the refits design rule in ``map/motd-fittings.md``).
* **Injected callables, real shapes:**
  ``find_member(doctrine_id: str, fit_id: str) -> DoctrineMember | None``
  (``FittingsStore.find_member``), ``get_fit(fit_id: str) -> Fit | None``
  (``FittingsStore.get_fit``), ``to_dna(parsed: ParsedFit) -> str`` (the host
  binds ``fit_dna.to_dna(parsed, type_catalog)``) and
  ``canonical(fit_id: str) -> str | None`` -- the CANONICAL DNA of a library
  fit (the host binds ``get_fit`` + ``_canonical_fit_dna(fit.dna,
  fit.parsed)``; None when the fit is missing or has no DNA).
* **Single-threaded.** Every method runs on the Tk thread (the fleet-poll
  worker marshals its answer through ``_post_ui``); there is no lock.

``generation`` advances on every create / update / discard / expire so the
host's MOTD substitution memo can key on it.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Callable, NamedTuple, Optional

from fit_models import DoctrineMember, Fit, ParsedFit
from fittings_store import slot_fit_ids

# Expiry reasons (shown in the pop-out's banner).
REASON_FLEET_ENDED = "fleet ended"
REASON_DISBANDED = "fleet disbanded"
REASON_PICKED = "another fit was selected"
REASON_SLOT_REMOVED = "slot removed"

FindMember = Callable[[str, str], Optional[DoctrineMember]]
GetFit = Callable[[str], Optional[Fit]]
ToDna = Callable[[ParsedFit], str]
Canonical = Callable[[str], Optional[str]]


class TempKey(NamedTuple):
    """One doctrine slot: its doctrine id + its DEFAULT refit id at creation."""

    doctrine_id: str
    slot_fit_id: str


def slot_key(doctrine_id: str, member: DoctrineMember) -> TempKey:
    """The :class:`TempKey` for a slot: ``refits[0]`` (the default), or the
    plain member's ``fit_id`` -- the first id of ``slot_fit_ids``."""
    return TempKey(doctrine_id, slot_fit_ids(member)[0])


@dataclass
class TempFit:
    """One temporary fit. Owned by the session: callers read, never mutate."""

    key: TempKey
    base_fit_id: str
    name: str                      # the base fit's name, captured (D7)
    parsed: ParsedFit              # a private deep copy, never the library's
    dna: str
    bound_fleet_id: int | None     # None until the first fleet answer (D11)
    expired: str | None = None     # the reason, once expired
    revision: int = 0              # bumps on every update

    @property
    def is_live(self) -> bool:
        return self.expired is None


class TempFitSession:
    """Every temporary fit of one FCTool run. Instance state only."""

    def __init__(self) -> None:
        self._fits: dict[TempKey, TempFit] = {}
        self._generation = 0

    # -- reads ----------------------------------------------------------------
    @property
    def generation(self) -> int:
        return self._generation

    def get(self, key: TempKey) -> TempFit | None:
        """The temp fit for ``key``, live OR expired (an expired one keeps its
        fit so the window can still "Save as refit"); None when unknown."""
        return self._fits.get(key)

    def live(self) -> list[TempFit]:
        """Every live temp fit, in creation order."""
        return [t for t in self._fits.values() if t.is_live]

    # -- lifecycle -------------------------------------------------------------
    def create(self, key: TempKey, base_fit: Fit, *, fleet_id: int | None,
               to_dna: ToDna) -> TempFit:
        """Start a temp fit for ``key`` as a copy of ``base_fit``.

        D6: one per slot -- a LIVE temp fit for ``key`` is returned unchanged
        (no generation bump). An expired one is replaced. ``fleet_id`` is the
        fleet the FC is in now (None = not in a fleet: binds later).
        """
        existing = self._fits.get(key)
        if existing is not None and existing.is_live:
            return existing
        parsed = copy.deepcopy(base_fit.parsed)
        try:
            dna = to_dna(parsed)
        except Exception:
            dna = base_fit.dna
        temp = TempFit(
            key=key,
            base_fit_id=base_fit.id,
            name=base_fit.name or base_fit.hull_name,
            parsed=parsed,
            dna=dna,
            bound_fleet_id=fleet_id,
        )
        # Re-insert so live() keeps creation order after a replacement.
        self._fits.pop(key, None)
        self._fits[key] = temp
        self._bump()
        return temp

    def update(self, key: TempKey, parsed: ParsedFit, *,
               to_dna: ToDna) -> TempFit:
        """Replace the temp fit's layout. ``KeyError`` for an unknown key,
        ``ValueError`` for an expired one. A raising ``to_dna`` keeps the old
        DNA (the library edit path does the same)."""
        temp = self._fits[key]
        if not temp.is_live:
            raise ValueError(f"temporary fit expired: {temp.expired}")
        temp.parsed = copy.deepcopy(parsed)
        try:
            temp.dna = to_dna(temp.parsed)
        except Exception:
            pass
        temp.revision += 1
        self._bump()
        return temp

    def discard(self, key: TempKey) -> None:
        """Forget ``key`` entirely (live or expired). Unknown key: no-op."""
        if self._fits.pop(key, None) is not None:
            self._bump()

    def expire(self, key: TempKey, reason: str) -> bool:
        """Mark a LIVE temp fit expired; True when it just expired."""
        temp = self._fits.get(key)
        if temp is None or not temp.is_live:
            return False
        temp.expired = reason
        self._bump()
        return True

    # -- expiry hooks ------------------------------------------------------------
    def on_fleet_answer(self, fleet_id: int | None) -> list[TempKey]:
        """A DEFINITE answer from the primary character's fleet poll (D11).

        An unbound live fit binds to the first non-None id; a bound one
        expires "fleet ended" when the answer differs (another id or None).
        Returns the keys that just expired."""
        gone: list[TempKey] = []
        for temp in self.live():
            if temp.bound_fleet_id is None:
                if fleet_id is not None:
                    temp.bound_fleet_id = fleet_id
            elif fleet_id != temp.bound_fleet_id:
                if self.expire(temp.key, REASON_FLEET_ENDED):
                    gone.append(temp.key)
        return gone

    def on_disband(self) -> list[TempKey]:
        """Disband Fleet completed: every live temp fit ends."""
        return self._expire_where(lambda _temp: True, REASON_DISBANDED)

    def on_slot_pick(self, doctrine_id: str, picked_fit_id: str | None,
                     find_member: FindMember) -> list[TempKey]:
        """A fit was picked for a slot of ``doctrine_id`` (D10): the slot's
        temp fit ends -- even when the picked fit was already active.

        ``picked_fit_id=None`` means "every slot of the doctrine" (Reset to
        defaults). A pick that resolves to no slot ends nothing."""
        if picked_fit_id is None:
            return self._expire_where(
                lambda temp: temp.key.doctrine_id == doctrine_id,
                REASON_PICKED)
        picked = _safe_member(find_member, doctrine_id, picked_fit_id)
        if picked is None:
            return []

        def same_slot(temp: TempFit) -> bool:
            if temp.key.doctrine_id != doctrine_id:
                return False
            mine = _safe_member(find_member, doctrine_id, temp.key.slot_fit_id)
            if mine is None:
                return False
            return mine is picked or picked_fit_id in slot_fit_ids(mine)

        return self._expire_where(same_slot, REASON_PICKED)

    def on_library_change(self, find_member: FindMember,
                          get_fit: GetFit) -> list[TempKey]:
        """The library changed: a temp fit whose slot (or doctrine) is gone,
        or whose base fit was deleted, ends "slot removed". A rename changes
        nothing -- the name was captured at creation (D7)."""

        def removed(temp: TempFit) -> bool:
            # A RAISING provider proves nothing: keep the fit (never expire
            # on an error), unlike a definite None.
            key = temp.key
            try:
                if find_member(key.doctrine_id, key.slot_fit_id) is None:
                    return True
                return get_fit(temp.base_fit_id) is None
            except Exception:
                return False

        return self._expire_where(removed, REASON_SLOT_REMOVED)

    # -- MOTD -------------------------------------------------------------------
    def substitutions(self, doctrine, canonical: Canonical,
                      find_member: FindMember) -> dict[str, tuple[str, str]]:
        """``{canonical dna: (temp dna, name)}`` for ``doctrine``'s live temp
        fits: EVERY fit of the slot (``slot_fit_ids``, the active included)
        maps to the temp fit, under the base fit's captured name (D7).

        Tolerates a missing doctrine, a vanished slot and a canonical provider
        that returns None or raises (that fit simply contributes nothing)."""
        doctrine_id = getattr(doctrine, "id", None)
        if doctrine_id is None:
            return {}
        out: dict[str, tuple[str, str]] = {}
        for temp in self.live():
            if temp.key.doctrine_id != doctrine_id:
                continue
            member = _safe_member(find_member, doctrine_id,
                                  temp.key.slot_fit_id)
            if member is None:
                continue
            target = (temp.dna, temp.name)
            for fit_id in slot_fit_ids(member):
                try:
                    canon = canonical(fit_id)
                except Exception:
                    continue
                if canon:
                    out[canon] = target
        return out

    # -- internals ----------------------------------------------------------------
    def _bump(self) -> None:
        self._generation += 1

    def _expire_where(self, predicate: Callable[[TempFit], bool],
                      reason: str) -> list[TempKey]:
        gone: list[TempKey] = []
        for temp in self.live():
            if predicate(temp) and self.expire(temp.key, reason):
                gone.append(temp.key)
        return gone


def _safe_member(find_member: FindMember, doctrine_id: str,
                 fit_id: str) -> DoctrineMember | None:
    """``find_member`` with a raising provider read as "no such slot"."""
    try:
        return find_member(doctrine_id, fit_id)
    except Exception:
        return None
