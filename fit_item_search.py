"""Catalog search for the fit editor's item browser (PURE).

The host hands :meth:`SearchIndex.build` the bundled type catalog rows
(``fit_types.json`` items: a type-id key -> ``{"n": name, "c": categoryID,
"g": groupID, "s": "high" | "med" | "low" | "rig" | "subsystem" | None}``) and
the group-name table, once, on a worker thread.  :meth:`SearchIndex.query` then
answers each keystroke from that in-memory index.

Ranking (case-insensitive, curly apostrophes folded to ``'``; every
whitespace token must be a substring of the name or of the group name -- a
token never spans the two):

* tier 0 -- the name starts with the whole (normalised) query, leading quote
  characters ignored on BOTH (``'notos`` and ``notos`` both reach
  ``'Notos' ...``);
* tier 1 -- some word of the name starts with a piece of a token (names and
  tokens split on the same non-alphanumeric boundaries, so ``auto-targeting``
  reaches the word ``auto``);
* tier 2 -- substring matches only (including group-name-only matches).

Inside a tier: meta group Tech I (1), then Tech II (2), then faction (4), then
everything else; then the name without its leading quotes (so ``'Arbalest'``
sorts among the A's, after ``Abyssal``).  Text queries return at most
``limit`` hits.

An empty query with a category filter lists the WHOLE filtered set (``limit``
does not apply) by group name, then name; an empty query WITHOUT a filter
lists nothing (the browser never dumps the catalog).  A blank string filter
is no filter.

Searchable categories: those behind the :data:`CATEGORY_FILTERS` pills, plus
-- only while no pill is active -- boosters (category 20, group 303) and
deployables (category 22), so doctrine cargo such as a mobile depot can be
found.  Ships and implants are never hits.

The optional ``fits`` predicate (the host's "fits this ship" rule) runs AFTER
ranking and lazily -- only until ``limit`` hits survive.  A predicate that
raises counts as "does not fit" for that hit.

Pure by design: no GUI toolkit, no network, no file I/O, no module-level
mutable state.  The index is immutable once built and is safe to hand from the
worker that built it to the Tk thread.
"""
from __future__ import annotations

import re
from types import MappingProxyType
from typing import Callable, Iterable, Mapping, NamedTuple

__all__ = ["CATEGORY_FILTERS", "Hit", "SearchIndex"]

#: Category pills -> SDE categoryIDs.  "Modules" and "Rigs" share category 7
#: and are told apart by the catalog row's slot (``s == "rig"``).
CATEGORY_FILTERS: Mapping[str, tuple[int, ...]] = MappingProxyType({
    "Modules": (7,),
    "Rigs": (7,),
    "Charges": (8,),
    "Drones": (18,),
    "Fighters": (87,),
    "Subsystems": (32,),
})

#: Categories behind the pills.
_SEARCHABLE = frozenset(c for cats in CATEGORY_FILTERS.values() for c in cats)

#: Searchable only while no pill is active (they belong to no pill): every
#: deployable (category 22), and the Booster group (303) of category 20 --
#: the rest of category 20 is implants, which stay out, as do ships (6).
_DEPLOYABLE_CATEGORY = 22
_BOOSTER_CATEGORY = 20
_BOOSTER_GROUPS = frozenset({303})

#: metaGroupID -> tie-break rank (T1, T2, faction first; the rest after).
_META_RANK = MappingProxyType({1: 0, 2: 1, 4: 2})
_META_OTHER = 3

#: Curly single quotes fold to the ASCII apostrophe (names and queries).
_QUOTE_FOLD = MappingProxyType(
    str.maketrans(chr(0x2018) + chr(0x2019), "''"))
_LEADING_QUOTES = "'\""

_WORD_SPLIT = re.compile(r"[^0-9a-z]+")


class Hit(NamedTuple):
    type_id: int
    name: str
    group_name: str
    category_id: int
    slot: str | None
    meta: int


def _fold(text: str) -> str:
    return text.lower().translate(_QUOTE_FOLD)


def _is_searchable(category: int | None, group_id: int | None) -> bool:
    return (category in _SEARCHABLE
            or category == _DEPLOYABLE_CATEGORY
            or (category == _BOOSTER_CATEGORY
                and group_id in _BOOSTER_GROUPS))


def _fits_safely(fits: Callable[[int], bool], type_id: int) -> bool:
    try:
        return bool(fits(type_id))
    except Exception:
        return False


class _Entry(NamedTuple):
    hit: Hit
    name_l: str                   # folded name
    lead_l: str                   # folded name, leading quotes stripped
    hay: str                      # folded name + "\n" + folded group name
    words: tuple[str, ...]        # the folded name's words
    meta_rank: int
    filters: frozenset            # CATEGORY_FILTERS keys this entry belongs to


def _filters_of(category: int, slot: str | None) -> frozenset:
    out = []
    for label, cats in CATEGORY_FILTERS.items():
        if category not in cats:
            continue
        if label == "Modules" and slot == "rig":
            continue
        if label == "Rigs" and slot != "rig":
            continue
        out.append(label)
    return frozenset(out)


def _as_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _group_table(group_names) -> dict[int, str]:
    """``{groupID: name}``.  Accepts int or str keys and, as a convenience, the
    raw ``inv_groups.json`` value shape (``{"name": ...}``)."""
    table: dict[int, str] = {}
    for key, value in (group_names or {}).items():
        gid = _as_int(key)
        if gid is None:
            continue
        if isinstance(value, Mapping):
            value = value.get("name")
        if isinstance(value, str):
            table[gid] = value
    return table


class SearchIndex:
    """Immutable search index over the type catalog.  Build with
    :meth:`build`; never construct directly."""

    __slots__ = ("_entries",)

    def __init__(self, entries: tuple[_Entry, ...]):
        # Entries are kept in (group name, name) order so the empty-query
        # listing is a plain filtered walk.
        self._entries = entries

    def __len__(self) -> int:
        return len(self._entries)

    @classmethod
    def build(cls, rows: Iterable[tuple[int, dict]],
              group_names: Mapping[int, str],
              meta_of: Callable[[int], int] = lambda t: 0) -> "SearchIndex":
        """Index ``rows`` (``(type_id, row)`` pairs -- ``fit_types.json``
        ``.items()`` works as is; str ids are coerced).  Rows that are
        malformed, nameless or outside the searchable categories are skipped
        (the catalog generator emits published types only).
        ``meta_of(type_id)`` supplies the metaGroupID (``dogma_data.type_meta``
        once the dogma table is loaded); a raise or a non-integer answer
        counts as 0."""
        groups = _group_table(group_names)
        entries = []
        for raw_id, row in rows:
            type_id = _as_int(raw_id)
            if type_id is None or not isinstance(row, Mapping):
                continue
            category = _as_int(row.get("c"))
            gid = _as_int(row.get("g"))
            if not _is_searchable(category, gid):
                continue
            name = row.get("n")
            if not isinstance(name, str) or not name.strip():
                continue
            name = name.strip()
            slot = row.get("s")
            slot = slot if isinstance(slot, str) and slot else None
            group_name = groups.get(gid, "") if gid is not None else ""
            try:
                meta = _as_int(meta_of(type_id)) or 0
            except Exception:
                meta = 0
            name_l = _fold(name)
            hit = Hit(type_id, name, group_name, category, slot, meta)
            entries.append(_Entry(
                hit=hit,
                name_l=name_l,
                lead_l=name_l.lstrip(_LEADING_QUOTES),
                hay=name_l + "\n" + _fold(group_name),
                words=tuple(w for w in _WORD_SPLIT.split(name_l) if w),
                meta_rank=_META_RANK.get(meta, _META_OTHER),
                filters=_filters_of(category, slot),
            ))
        entries.sort(key=lambda e: (e.hit.group_name.lower(), e.lead_l,
                                    e.hit.type_id))
        return cls(tuple(entries))

    def query(self, text: str, *, filters: tuple[str, ...] = (),
              fits: Callable[[int], bool] | None = None,
              limit: int = 200) -> list[Hit]:
        """Ranked hits for ``text`` (see the module docstring).  ``filters``
        names :data:`CATEGORY_FILTERS` keys (their union; an unknown name
        matches nothing; a bare string is one name, a blank one none).  ``fits(type_id)`` drops
        hits after ranking (a raise = does not fit).  ``limit`` caps text
        queries only: the empty-text filtered listing is always complete."""
        if isinstance(filters, str):
            filters = (filters,) if filters.strip() else ()
        tokens = _fold(text or "").split()
        wanted = frozenset(filters or ())
        if not tokens:
            if not wanted:
                return []
            # Already group-then-name; the whole filtered set, no limit.
            return [e.hit for e in self._entries
                    if not e.filters.isdisjoint(wanted)
                    and (fits is None or _fits_safely(fits, e.hit.type_id))]
        if limit <= 0:
            return []
        pool = self._entries
        if wanted:
            pool = [e for e in pool if not e.filters.isdisjoint(wanted)]
        whole = " ".join(tokens)
        whole = whole.lstrip(_LEADING_QUOTES) or whole
        pieces = tuple(p for tok in tokens for p in _WORD_SPLIT.split(tok) if p)
        scored = []
        for e in pool:
            hay = e.hay
            if not all(tok in hay for tok in tokens):
                continue
            if e.lead_l.startswith(whole):
                tier = 0
            elif any(w.startswith(p) for w in e.words for p in pieces):
                tier = 1
            else:
                tier = 2
            scored.append((tier, e.meta_rank, e.lead_l, e.hit.type_id, e))
        scored.sort(key=lambda s: s[:4])
        out: list[Hit] = []
        for s in scored:
            hit = s[4].hit
            if fits is not None and not _fits_safely(fits, hit.type_id):
                continue
            out.append(hit)
            if len(out) >= limit:
                break
        return out
