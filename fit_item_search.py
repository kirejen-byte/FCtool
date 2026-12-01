"""Catalog search for the fit editor's item browser (PURE).

The host hands :meth:`SearchIndex.build` the bundled type catalog rows
(``fit_types.json`` items: a type-id key -> ``{"n": name, "c": categoryID,
"g": groupID, "s": "high" | "med" | "low" | "rig" | "subsystem" | None}``) and
the group-name table, once, on a worker thread.  :meth:`SearchIndex.query` then
answers each keystroke from that in-memory index.

Ranking (case-insensitive; every whitespace token must be a substring of the
name or of the group name):

* tier 0 -- the name starts with the whole (normalised) query;
* tier 1 -- some word of the name starts with one of the tokens;
* tier 2 -- substring matches only.

Inside a tier: meta group Tech I (1), then Tech II (2), then faction (4), then
everything else; then the name.  An empty query with a category filter lists
the whole filtered set by group name, then name; an empty query WITHOUT a
filter lists nothing (the browser never dumps the catalog).

The optional ``fits`` predicate (the host's "fits this ship" rule) runs AFTER
ranking and lazily -- only until ``limit`` hits survive.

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

#: Categories the browser can show at all; ships, implants, deployables and
#: anything else in the catalog are never hits.
_SEARCHABLE = frozenset(c for cats in CATEGORY_FILTERS.values() for c in cats)

#: metaGroupID -> tie-break rank (T1, T2, faction first; the rest after).
_META_RANK = MappingProxyType({1: 0, 2: 1, 4: 2})
_META_OTHER = 3

#: Row keys that, when present and falsy, mark an unpublished type.
_PUBLISHED_KEYS = ("pub", "p", "published")

_WORD_SPLIT = re.compile(r"[^0-9a-z]+")


class Hit(NamedTuple):
    type_id: int
    name: str
    group_name: str
    category_id: int
    slot: str | None
    meta: int


class _Entry(NamedTuple):
    hit: Hit
    name_l: str
    hay: str                      # name + "\n" + group name, lowercased
    words: tuple[str, ...]        # the name's words, lowercased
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
        malformed, unpublished, nameless or outside the searchable categories
        are skipped.  ``meta_of(type_id)`` supplies the metaGroupID
        (``dogma_data.type_meta`` once the dogma table is loaded); a raise or a
        non-integer answer counts as 0."""
        groups = _group_table(group_names)
        entries = []
        for raw_id, row in rows:
            type_id = _as_int(raw_id)
            if type_id is None or not isinstance(row, Mapping):
                continue
            category = _as_int(row.get("c"))
            if category not in _SEARCHABLE:
                continue
            if any(k in row and not row[k] for k in _PUBLISHED_KEYS):
                continue
            name = row.get("n")
            if not isinstance(name, str) or not name.strip():
                continue
            name = name.strip()
            slot = row.get("s")
            slot = slot if isinstance(slot, str) and slot else None
            gid = _as_int(row.get("g"))
            group_name = groups.get(gid, "") if gid is not None else ""
            try:
                meta = _as_int(meta_of(type_id)) or 0
            except Exception:
                meta = 0
            name_l = name.lower()
            hit = Hit(type_id, name, group_name, category, slot, meta)
            entries.append(_Entry(
                hit=hit,
                name_l=name_l,
                hay=name_l + "\n" + group_name.lower(),
                words=tuple(w for w in _WORD_SPLIT.split(name_l) if w),
                meta_rank=_META_RANK.get(meta, _META_OTHER),
                filters=_filters_of(category, slot),
            ))
        entries.sort(key=lambda e: (e.hit.group_name.lower(), e.name_l,
                                    e.hit.type_id))
        return cls(tuple(entries))

    def query(self, text: str, *, filters: tuple[str, ...] = (),
              fits: Callable[[int], bool] | None = None,
              limit: int = 200) -> list[Hit]:
        """Ranked hits for ``text`` (see the module docstring).  ``filters``
        names :data:`CATEGORY_FILTERS` keys (their union; an unknown name
        matches nothing).  ``fits(type_id)`` drops hits after ranking."""
        if limit <= 0:
            return []
        tokens = (text or "").lower().split()
        wanted = frozenset(filters or ())
        pool = self._entries
        if wanted:
            pool = [e for e in pool if not e.filters.isdisjoint(wanted)]
        if not tokens:
            if not wanted:
                return []
            ranked = pool                     # already group-then-name
        else:
            whole = " ".join(tokens)
            scored = []
            for e in pool:
                hay = e.hay
                if not all(tok in hay for tok in tokens):
                    continue
                if e.name_l.startswith(whole):
                    tier = 0
                elif any(w.startswith(tok) for w in e.words for tok in tokens):
                    tier = 1
                else:
                    tier = 2
                scored.append((tier, e.meta_rank, e.name_l, e.hit.type_id, e))
            scored.sort(key=lambda s: s[:4])
            ranked = [s[4] for s in scored]
        out: list[Hit] = []
        for e in ranked:
            if fits is not None and not fits(e.hit.type_id):
                continue
            out.append(e.hit)
            if len(out) >= limit:
                break
        return out
