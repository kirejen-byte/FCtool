"""
TypeCatalog — resolve EVE type IDs to names, categories, and fitting slots.

Loads a bundled, SDE-derived ``fit_types.json`` (typeID -> name/category/slot)
for fully offline resolution, and falls back to an injected ESI id->name
adapter for unknown / newly-released type IDs. ESI-resolved entries are cached
to ``fit_types_cache.json`` in ``app_dir()`` (atomic temp+replace, mirroring
``esi_cache.json``) so subsequent lookups — even in a fresh process — never hit
the network again.

Pure logic, Tk-free. Network access only ever happens through the injected
``esi`` adapter, never directly from this module.

Bundled schema: ``{"<type_id>": {"n": name, "c": category_id, "g": group_id,
"s": slot_or_null}}``. The cache file uses the same shape so cached entries are
indistinguishable from bundled ones at read time.

The injected ``esi`` adapter must expose
``resolve_names(type_ids: list[int]) -> {type_id: {"name": str, "category": str}}``.
Slot/category for an ESI-only entry stay ``None`` / ``"other"`` — the bundled SDE
is the source of truth for slot data.
"""

from __future__ import annotations

import json
import os
import threading
import time

from app_io import atomic_write_json
from app_log import get_logger
from app_path import app_dir, bundle_dir, resolve_data_file

log = get_logger(__name__)

# Numeric SDE categoryID -> our string category. categoryID 87 here is the
# Fighter inventory category (a different namespace from the SDE flagID 87 =
# DroneBay); do not conflate the two.
CATEGORY_NAMES: dict[int, str] = {
    6: "ship",
    7: "module",
    8: "charge",
    18: "drone",
    87: "fighter",
    32: "subsystem",
}

SHIP_CATEGORY_ID = 6

# In-memory negative cache for ids ESI could not resolve: a hit is cached
# forever, but a miss used to be re-asked on EVERY lookup, so a fitting-DNA
# string of bogus ids meant hundreds of synchronous round trips per parse.
# A miss is remembered for NEGATIVE_TTL_S (so a type released after the bundle
# was built, or a transient network failure, is retried) and the memory is
# bounded to NEGATIVE_MAX entries, oldest dropped first. Never persisted.
NEGATIVE_TTL_S = 600
# A FAILURE (adapter raised / returned a non-dict) is retried much sooner than a
# definite miss, so a start-up network blip doesn't hide a real new type. NOTE:
# the app's own ESI adapter returns an empty ``{}`` (a definite miss, 600 s)
# for ESI's 404 and 400 (a malformed id); it RAISES for everything else
# (network error, 420, 5xx, no account), so an outage takes the 30 s failure
# path. An id outside the type-id range (1..0x7FFFFFFF) is never asked at all.
# A failure also trips a catalogue-wide outage breaker (``_down_until``): no
# unknown-id lookup is attempted (nor the id remembered) for a window that
# starts at NEGATIVE_FAIL_TTL_S and doubles with each consecutive failure
# (30, 60, 120, 240 s, capped at BREAKER_MAX_S). Any answered call (hit or
# definite miss) resets it, so an outage costs few blocking calls, not one per id.
NEGATIVE_FAIL_TTL_S = 30
BREAKER_MAX_S = 300
NEGATIVE_MAX = 5000
# Miss budget (token bucket, MISSES only): at most MISS_BURST lookups may END in
# a miss back-to-back, then one more per MISS_REFILL_S. While it is spent an
# unknown id is answered None WITHOUT asking and WITHOUT being remembered: a
# budget-skipped id is asked again on a later lookup when a token is free, and
# ids earlier in the same text are tried first. A hit never spends it, so a batch of
# genuinely new types resolves in full, while the FIRST parse of a DNA string
# of bogus ids costs at most MISS_BURST round trips.
MISS_BURST = 8
MISS_REFILL_S = 5.0

# SDE ship groupID -> display name, for every ship group present in the bundled
# fit_types.json. The names are the authoritative ESI /universe/groups/{id}/
# names, so a rule value chosen from ship_group_names() matches exactly what
# ship_classes.get_group_name() (same ESI endpoint) reports for a live hull.
# Used to populate the overlay Label-rules "ship_group" value autocomplete
# (which otherwise had no source of group names — the bundle carries group ids
# but no group names). "Shuttle" (group 31) is included so shuttles are
# reachable by group as well as by type.
SHIP_GROUP_NAMES: dict[int, str] = {
    25: "Frigate",
    26: "Cruiser",
    27: "Battleship",
    28: "Hauler",
    29: "Capsule",
    30: "Titan",
    31: "Shuttle",
    237: "Corvette",
    324: "Assault Frigate",
    358: "Heavy Assault Cruiser",
    380: "Deep Space Transport",
    419: "Combat Battlecruiser",
    420: "Destroyer",
    463: "Mining Barge",
    485: "Dreadnought",
    513: "Freighter",
    540: "Command Ship",
    541: "Interdictor",
    543: "Exhumer",
    547: "Carrier",
    659: "Supercarrier",
    830: "Covert Ops",
    831: "Interceptor",
    832: "Logistics",
    833: "Force Recon Ship",
    834: "Stealth Bomber",
    883: "Capital Industrial Ship",
    893: "Electronic Attack Ship",
    894: "Heavy Interdiction Cruiser",
    898: "Black Ops",
    900: "Marauder",
    902: "Jump Freighter",
    906: "Combat Recon Ship",
    941: "Industrial Command Ship",
    963: "Strategic Cruiser",
    1022: "Prototype Exploration Ship",
    1201: "Attack Battlecruiser",
    1202: "Blockade Runner",
    1283: "Expedition Frigate",
    1305: "Tactical Destroyer",
    1527: "Logistics Frigate",
    1534: "Command Destroyer",
    1538: "Force Auxiliary",
    1972: "Flag Cruiser",
    4594: "Lancer Dreadnought",
    4902: "Expedition Command Ship",
    5087: "Special Edition Yachts",
    5120: "Command Carrier",
}


class TypeCatalog:
    """Resolve type IDs to names/categories/slots from bundled SDE + ESI fallback."""

    def __init__(
        self,
        bundled_path: str | None = None,
        cache_path: str | None = None,
        esi=None,
    ) -> None:
        if bundled_path is None:
            # Pristine shipped SDE table: prefer the bundled copy so a stray
            # writable-dir file can't shadow it (resolve_data_file prefer=
            # "bundle"). The `or` keeps the historic unconditional bundle path
            # when the file is absent everywhere (a missing table is non-fatal;
            # _ingest_file just returns None).
            bundled_path = (resolve_data_file("fit_types.json", prefer="bundle")
                            or os.path.join(bundle_dir(), "fit_types.json"))
        if cache_path is None:
            # WRITE target (ESI-resolved entries persist here), so it MUST live
            # in the writable app_dir() — not a resolve_data_file lookup, which
            # could hand back a read-only bundled path.
            cache_path = os.path.join(app_dir(), "fit_types_cache.json")
        self._bundled_path = bundled_path
        self._cache_path = cache_path
        self._esi = esi

        self._by_id: dict[int, dict] = {}
        self._by_name: dict[str, int] = {}
        # Serialises the ESI ``_resolve_unknown`` fallback: the market scanner
        # resolves categories from a POOL of worker threads (one per in-flight
        # contract), so without this two workers could double-fetch the same
        # unknown id AND race the disk-cache temp+replace write. A double-check
        # inside the lock skips the network call if a peer already resolved it.
        # ``prime()`` takes the same lock around its own register+write section
        # (see ``prime``) so the two writers can never interleave either.
        self._resolve_lock = threading.Lock()

        # type_id -> monotonic expiry of a remembered ESI miss (insertion
        # ordered, so the oldest entry is first). Reads are single dict ops;
        # every mutation happens under _resolve_lock. ``_now`` is a test seam.
        self._neg: dict[int, float] = {}
        self._now = time.monotonic
        # Miss budget state (see MISS_BURST); mutated under _resolve_lock only.
        self._miss_burst = float(MISS_BURST)
        self._miss_tokens = self._miss_burst
        self._miss_at: float | None = None
        # Outage breaker: monotonic time before which no unknown-id lookup is
        # attempted (set by a FAILURE; under _resolve_lock).
        self._down_until: float = 0.0
        self._down_fails = 0
        self._down_window = float(NEGATIVE_FAIL_TTL_S)

        # In-memory mirror of the on-disk cache file's raw content (str(type_id)
        # -> entry), seeded by _load_cache() below and kept in sync by every
        # subsequent _write_cache_entries() call from THIS instance. Lets
        # _write_cache_entries merge-and-write from memory instead of
        # re-reading + re-parsing the whole (potentially large) cache file
        # before every single resolved id, while still writing through to disk
        # on every call so a resolved id is immediately visible to a fresh
        # TypeCatalog instance over the same cache_path (e.g. process restart).
        self._cache_snapshot: dict[str, dict] = {}

        self._load_bundled()
        self._load_cache()

    # ── Loading ──────────────────────────────────────────────────────────────

    def _load_bundled(self) -> None:
        """Load the bundled SDE table. A missing/corrupt file is non-fatal:
        the catalog then relies entirely on the ESI fallback."""
        self._ingest_file(self._bundled_path)

    def _load_cache(self) -> None:
        """Load previously ESI-resolved entries so they survive process
        restarts without another network call.

        Also seeds self._cache_snapshot with the raw parsed dict so later
        writes (see _write_cache_entries) start from exactly what's on disk
        without a second read."""
        data = self._ingest_file(self._cache_path, keep_known=True)
        if isinstance(data, dict):
            self._cache_snapshot = data

    def _ingest_file(self, path: str, keep_known: bool = False) -> dict | None:
        """Parse `path` as a type-catalog JSON file, register every valid
        entry into self._by_id/_by_name, and return the raw parsed dict (or
        None if the file is absent/unreadable/corrupt/not-a-dict).

        ``keep_known`` (the on-disk cache): skip an id the bundled table
        already holds, so a stub cached from ESI can never outrank a bundle
        that knows the type properly."""
        if not path or not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            log.warning("Discarding unreadable/corrupt type catalog file: %s", path)
            return None
        if not isinstance(data, dict):
            return None
        for raw_id, entry in data.items():
            try:
                tid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if not isinstance(entry, dict):
                continue
            if keep_known and tid in self._by_id:
                continue
            self._register(tid, entry)
        return data

    def _register(self, type_id: int, entry: dict) -> None:
        self._by_id[type_id] = entry
        name = entry.get("n")
        if isinstance(name, str) and name:
            self._by_name[name.strip().lower()] = type_id

    # ── Lookups ──────────────────────────────────────────────────────────────

    def resolve_name(self, type_id: int, *, offline: bool = False) -> str | None:
        """Return the display name for ``type_id``, or ``None`` if unresolvable."""
        entry = self._by_id.get(type_id)
        if entry is None and not offline:
            entry = self._resolve_unknown(type_id)
        if entry is None:
            return None
        name = entry.get("n")
        return name if isinstance(name, str) else None

    def resolve_id(self, name: str) -> int | None:
        """Return the type ID for a name (case-insensitive), or ``None``."""
        if not name:
            return None
        return self._by_name.get(name.strip().lower())

    def search_prefix(self, prefix: str, limit: int = 20) -> list[str]:
        """Display names whose lowercased name starts with `prefix` (case-
        insensitive), sorted, capped at `limit`. Prefixes shorter than 2 chars
        return [] so a keystroke never dumps the whole catalog."""
        p = (prefix or "").strip().lower()
        if len(p) < 2:
            return []
        out: list[str] = []
        for low, tid in self._by_name.items():
            if low.startswith(p):
                entry = self._by_id.get(tid)
                name = entry.get("n") if isinstance(entry, dict) else None
                if isinstance(name, str) and name:
                    out.append(name)
        out.sort()
        return out[:limit]

    def ship_type_names(self, prefix: str = "", limit: int = 1000) -> list[str]:
        """Ship (categoryID 6) type names only, sorted, capped at ``limit``.

        With no prefix, returns the whole ship roster (used to seed the overlay
        rule "ship_type" value autocomplete, which filters client-side as the
        user types). With a prefix, returns ship names whose lowercased name
        contains it (substring, so "shuttle" finds "Amarr Shuttle"). Modules,
        charges, drones etc. are excluded — this is the source that guarantees
        shuttles are reachable under ship_type.
        """
        p = (prefix or "").strip().lower()
        out: list[str] = []
        for tid, entry in self._by_id.items():
            if not isinstance(entry, dict) or entry.get("c") != SHIP_CATEGORY_ID:
                continue
            name = entry.get("n")
            if not isinstance(name, str) or not name:
                continue
            if p and p not in name.lower():
                continue
            out.append(name)
        out.sort()
        return out[:limit]

    def type_names_in_categories(self, categories) -> list[str]:
        """Every known type name whose categoryID is in ``categories``,
        sorted and de-duplicated. Offline: the bundled table plus the on-disk
        cache, never ESI (the overview scan's non-ship vocabulary). A
        hand-edited cache entry with a non-int categoryID is skipped."""
        cats = set(categories)
        names = set()
        for entry in list(self._by_id.values()):
            if not isinstance(entry, dict):
                continue
            c = entry.get("c")
            if isinstance(c, int) and not isinstance(c, bool) and c in cats:
                names.add(entry.get("n"))
        return sorted(n for n in names if isinstance(n, str) and n)

    def ship_group_names(self) -> list[str]:
        """Distinct ship group NAMES for the overlay rule "ship_group" value
        autocomplete, sorted.

        Catalog-aligned: only groups that actually appear among the bundled
        ship types are offered (so the list tracks the shipped SDE), resolved
        to authoritative ESI names via SHIP_GROUP_NAMES. Any ship group id
        missing from the map is skipped rather than shown as a bare number. If
        no ship types are loaded at all (corrupt/missing bundle), falls back to
        the full SHIP_GROUP_NAMES value set so the field is never empty.
        """
        present: set[int] = set()
        for entry in self._by_id.values():
            if isinstance(entry, dict) and entry.get("c") == SHIP_CATEGORY_ID:
                gid = entry.get("g")
                if isinstance(gid, int):
                    present.add(gid)
        if present:
            names = {SHIP_GROUP_NAMES[g] for g in present if g in SHIP_GROUP_NAMES}
        else:
            names = set(SHIP_GROUP_NAMES.values())
        return sorted(names)

    def category_of(self, type_id: int, *, offline: bool = False) -> str | None:
        """Return one of ship/module/charge/drone/fighter/subsystem/other, or
        ``None`` if the type cannot be resolved at all."""
        entry = self._by_id.get(type_id)
        if entry is None and not offline:
            entry = self._resolve_unknown(type_id)
        if entry is None:
            return None
        return CATEGORY_NAMES.get(entry.get("c"), "other")

    def group_of(self, type_id: int, *, offline: bool = False) -> int | None:
        """Return the SDE groupID for ``type_id``, or ``None`` if unknown.

        Used to order Tech III subsystems by subsystem slot when serializing a
        fit to DNA/ESI. ESI-only entries carry no group, so they return ``None``.

        ``offline=True`` answers from the bundled table + on-disk cache only and
        NEVER asks ESI for an unknown id (the market scanner's contract volume
        pre-filter: an unknown group there just disables the filter).
        """
        entry = self._by_id.get(type_id)
        if entry is None and not offline:
            entry = self._resolve_unknown(type_id)
        if entry is None:
            return None
        group = entry.get("g")
        return group if isinstance(group, int) else None

    def slot_of(self, type_id: int) -> str | None:
        """Return the fitting slot (high/med/low/rig/subsystem/service) or
        ``None`` — for non-modules and for ESI-only entries with no slot data."""
        entry = self._by_id.get(type_id)
        if entry is None:
            entry = self._resolve_unknown(type_id)
        if entry is None:
            return None
        slot = entry.get("s")
        return slot if isinstance(slot, str) else None

    # ── Batch priming ────────────────────────────────────────────────────────

    def prime(self, type_ids) -> None:
        """Resolve every currently-unknown id in ``type_ids`` in ONE ESI batch.

        Deduplicates the input, keeps only ids not already known (neither in the
        bundled table nor the cache), and — if any remain and an ESI adapter is
        set — resolves them all with a single ``esi.resolve_names`` call (the
        adapter batches via POST /universe/names/). Each resolved entry is
        registered in-memory and persisted to the same ``fit_types_cache.json``
        that ``resolve_name``/``category_of`` read from, in a single disk write.

        Fully defensive: any failure (bad input, ESI error, malformed response,
        disk error) is swallowed — priming is an optimization, never a hard
        dependency, so this method never raises. After ``prime(ids)``,
        ``resolve_name(id)`` for those ids returns the primed name without a
        further ESI call.

        THREAD-SAFE: the network fetch runs unlocked (so it never blocks a
        concurrent ``_resolve_unknown``), but registering the results into
        ``_by_id``/``_by_name`` and the single cache write are serialised by
        ``self._resolve_lock`` — the same lock ``_resolve_unknown`` holds for
        its own register+write — so the two writers can never interleave and
        corrupt/clobber the on-disk cache (each write fully completes before
        the other starts). A double-check inside the lock skips re-registering
        any id a peer already resolved while the batch fetch was in flight."""
        if self._esi is None:
            return
        try:
            unknown: list[int] = []
            seen: set[int] = set()
            for raw in type_ids or ():
                try:
                    tid = int(raw)
                except (TypeError, ValueError):
                    continue
                if tid in seen:
                    continue
                seen.add(tid)
                if tid not in self._by_id:
                    unknown.append(tid)
            if not unknown:
                return
            try:
                resolved = self._esi.resolve_names(unknown)
            except Exception:
                return
            if not isinstance(resolved, dict):
                return
            new_entries: dict[int, dict] = {}
            with self._resolve_lock:
                for tid in unknown:
                    if tid in self._by_id:
                        # A peer thread (e.g. _resolve_unknown) registered this
                        # id while our batch fetch was in flight — reuse it
                        # rather than clobber with our own (identically-shaped)
                        # entry.
                        continue
                    info = resolved.get(tid)
                    if not isinstance(info, dict):
                        continue
                    name = info.get("name")
                    if not isinstance(name, str) or not name:
                        continue
                    entry = {"n": name, "c": None, "g": None, "s": None}
                    self._register(tid, entry)
                    self._neg.pop(tid, None)
                    new_entries[tid] = entry
                if new_entries:
                    self._write_cache_entries(new_entries)
        except Exception:
            # Priming is best-effort; never let it propagate.
            return

    # ── ESI fallback + cache ─────────────────────────────────────────────────

    def _resolve_unknown(self, type_id: int) -> dict | None:
        """Resolve a type ID missing from bundled+cache data via the injected
        ESI adapter, persist it to the cache, and return the new entry.

        Returns ``None`` if there is no adapter or it can't resolve the id.
        Slot stays ``None`` and category falls back to ``"other"`` because the
        public ``/universe/names/`` resolver carries no slot data and only a
        coarse ESI category.

        THREAD-SAFE: the network fetch, the ``_by_id`` mutation, and the disk-cache
        write are serialised by ``self._resolve_lock`` because the market scanner
        drives ``category_of`` from a pool of worker threads. The double-check
        inside the lock means an id resolved by a peer while this thread waited is
        returned without a second ESI call (and keeps the disk write single-writer).
        This is a rare path (an unknown id), so the coarse lock's contention is
        acceptable.

        Misses are remembered in the in-memory negative cache (``_neg``), and
        misses are rate-limited by the token-bucket miss budget (MISS_BURST).

        An id that cannot be an EVE type id (not an int, or outside
        1..0x7FFFFFFF) is answered ``None`` without asking, remembering or
        spending budget. A FAILURE arms the catalogue-wide outage breaker: for
        a window that grows with consecutive failures (30, 60, 120, 240 s, capped
        at BREAKER_MAX_S) no lookup is attempted and no id is remembered; any
        answered call (hit or definite miss) resets it."""
        if self._esi is None:
            return None
        if type(type_id) is not int or not 0 < type_id <= 0x7FFFFFFF:
            return None
        # Remembered miss still fresh: answer without the lock or the network.
        until = self._neg.get(type_id)
        if until is not None and self._now() < until:
            return None
        with self._resolve_lock:
            # A peer thread may have resolved this id while we waited on the lock.
            existing = self._by_id.get(type_id)
            if existing is not None:
                return existing
            until = self._neg.get(type_id)
            if until is not None and self._now() < until:
                return None
            # Breaker closed only while the remaining time is within the current
            # window (a clock set back cannot hold it shut).
            # (+1 s absorbs the float ulp of (now + window) - now and a lookup
            # in the same coarse clock tick as the failure.)
            if 0.0 < self._down_until - self._now() <= self._down_window + 1.0:
                return None   # outage window: no ask, id not remembered
            if not self._miss_budget_left():
                return None
            entry, definite = self._ask_esi(type_id)
            if not definite:
                self._down_window = float(min(
                    NEGATIVE_FAIL_TTL_S * (2 ** min(self._down_fails, 8)),
                    BREAKER_MAX_S))
                self._down_fails += 1
                self._down_until = self._now() + self._down_window
            else:
                self._down_until = 0.0
                self._down_fails = 0
                self._down_window = float(NEGATIVE_FAIL_TTL_S)
            if entry is None:
                self._miss_tokens -= 1.0
                self._remember_miss(
                    type_id, NEGATIVE_TTL_S if definite else NEGATIVE_FAIL_TTL_S)
                return None
            self._neg.pop(type_id, None)
            self._register(type_id, entry)
            self._write_cache_entry(type_id, entry)
            return entry

    def _ask_esi(self, type_id: int) -> tuple[dict | None, bool]:
        """One ESI lookup -> ``(entry, definite)``. ``entry`` is ``None`` on a
        miss; ``definite`` is True when ESI answered (id absent / no usable
        name) and False for a failure (adapter raised or returned a non-dict)."""
        try:
            resolved = self._esi.resolve_names([type_id])
        except Exception:
            return None, False
        if not isinstance(resolved, dict):
            return None, False
        info = resolved.get(type_id)
        if not isinstance(info, dict):
            return None, True
        name = info.get("name")
        if not isinstance(name, str) or not name:
            return None, True
        return {"n": name, "c": None, "g": None, "s": None}, True

    def _miss_budget_left(self) -> bool:
        """Refill the miss budget for the time elapsed; True when one more
        lookup may be made. Caller must hold self._resolve_lock."""
        now = self._now()
        if self._miss_at is not None:
            self._miss_tokens = min(
                self._miss_burst,
                self._miss_tokens
                + max(0.0, now - self._miss_at) / MISS_REFILL_S)
        self._miss_at = now
        return self._miss_tokens >= 1.0

    def _remember_miss(self, type_id: int, ttl: float) -> None:
        """Record an ESI miss for ``ttl`` seconds, dropping the oldest inserted
        entries when over NEGATIVE_MAX. Caller must hold self._resolve_lock."""
        self._neg.pop(type_id, None)  # re-insert at the newest end
        while len(self._neg) >= NEGATIVE_MAX:
            del self._neg[next(iter(self._neg))]
        self._neg[type_id] = self._now() + ttl

    def _write_cache_entry(self, type_id: int, entry: dict) -> None:
        """Merge one resolved entry into the on-disk cache (atomic temp+replace).

        Caller must hold self._resolve_lock (see _resolve_unknown)."""
        self._write_cache_entries({type_id: entry})

    def _write_cache_entries(self, entries: dict[int, dict]) -> None:
        """Merge one or more resolved entries into the in-memory cache mirror
        and flush it to disk in a SINGLE atomic temp+replace write.

        Caller must hold self._resolve_lock (both call sites — _resolve_unknown
        and prime() — do). self._cache_snapshot mirrors the on-disk cache
        file's raw content: seeded once from disk in _load_cache() at
        construction and updated here on every write this instance performs,
        so repeated calls (e.g. many individually-resolved unknown ids across
        one market scan) merge-and-write from memory instead of re-reading and
        re-parsing the whole, potentially large, cache file before every single
        write — the write itself still happens on every call (never deferred),
        preserving the existing contract that a resolved id is immediately
        visible to a fresh TypeCatalog instance over the same cache_path."""
        if not entries:
            return
        for type_id, entry in entries.items():
            self._cache_snapshot[str(type_id)] = entry

        parent = os.path.dirname(self._cache_path)
        if parent and not os.path.isdir(parent):
            try:
                os.makedirs(parent, exist_ok=True)
            except OSError:
                return
        try:
            atomic_write_json(self._cache_path, self._cache_snapshot, indent=None)
        except Exception:
            log.exception(
                "Failed to write type catalog cache: %s", self._cache_path
            )
