"""
Ship classification data for EVE Online fleet composition tracking.
Hardcoded type_id sets for known ship categories, with dynamic ESI
fallback for unknown destroyer-class hulls.
"""

import requests
import threading
import time

from esi_constants import ESI_BASE, ESI_HEADERS_JSON as HEADERS

# ── EVE Online Group IDs (from SDE) ─────────────────────────────────────────
GROUP_COMMAND_SHIPS = 540
GROUP_COMMAND_DESTROYERS = 1534
GROUP_LOGISTICS_CRUISERS = 832
GROUP_LOGISTICS_FRIGATES = 1527
GROUP_DESTROYERS = 420
GROUP_TACTICAL_DESTROYERS = 1305  # T3D
GROUP_INTERDICTORS = 541
GROUP_FRIGATE = 25                # T1 frigates (combat/exploration/mining)
GROUP_ASSAULT_FRIGATE = 324       # T2 assault frigates
GROUP_INTERCEPTOR = 831           # T2 interceptors
GROUP_ELECTRONIC_ATTACK_SHIP = 893  # T2 EAFs

# Cyno-capable hull groups (used by CynoCheck to label a cyno loss).
GROUP_HIC = 894                    # Heavy Interdiction Cruiser (normal cyno)
GROUP_FORCE_RECON = 833            # Force Recon Ship (normal OR covert cyno)
GROUP_STRATEGIC_CRUISER = 963      # Strategic Cruiser / T3C (covert cyno)
GROUP_STEALTH_BOMBER = 834         # Stealth Bomber (covert cyno)
GROUP_COVERT_OPS = 830             # Covert Ops (covert cyno)
GROUP_BLACK_OPS = 898              # Black Ops (covert cyno)
GROUP_HAULER = 28                  # T1 hauler (industrial cyno)
GROUP_DEEP_SPACE_TRANSPORT = 380   # Deep Space Transport (industrial cyno)
GROUP_BLOCKADE_RUNNER = 1202       # Blockade Runner (industrial cyno)

# Victim hull group_id -> the short class label CynoCheck counts a cyno loss
# under. These are LABELS, not a gate: a loss qualifies on the fitted module
# alone, whatever the hull. Whole groups only (a subset of
# ozone_watch.CYNO_HULL_GROUPS); the hulls the SDE allows one by one are in
# CYNO_LOSS_TYPES. See cyno_check.py.
CYNO_LOSS_GROUPS: dict[int, str] = {
    GROUP_HIC: "HIC",
    GROUP_FORCE_RECON: "Force Recon",
    GROUP_STRATEGIC_CRUISER: "Strategic Cruiser",
    GROUP_STEALTH_BOMBER: "Stealth Bomber",
    GROUP_COVERT_OPS: "Covert Ops",
    GROUP_BLACK_OPS: "Black Ops",
    GROUP_HAULER: "Hauler",
    GROUP_DEEP_SPACE_TRANSPORT: "Deep Space Transport",
    GROUP_BLOCKADE_RUNNER: "Blockade Runner",
}

# Hulls that can fit a cyno although their group as a whole cannot (the same
# types as ozone_watch.CYNO_HULL_TYPE_NAMES) -> label.
CYNO_LOSS_TYPES: dict[int, str] = {
    32880: "Venture",
    89648: "Venture",       # Venture Consortium Issue
    33697: "Prospect",
    32790: "Logistics",     # Etana
    42245: "Logistics",     # Rabisu
    97904: "Combat Recon",  # Penitence
}

# Cynosural Field Generator type_ids -> the cyno type CynoCheck reports.
CYNO_MODULE_TYPES: dict[int, str] = {
    21096: "Standard",    # Cynosural Field Generator I
    28646: "Covert",      # Covert Cynosural Field Generator I
    52694: "Industrial",  # Industrial Cynosural Field Generator
}
CYNO_MODULE_IDS: set[int] = set(CYNO_MODULE_TYPES)

# Tackle = cheap/expendable ships that should NOT trigger loss alerts in
# a main (heavy) fleet. Used by loss_tracker to classify "minor" losses.
TACKLE_GROUP_IDS = {
    GROUP_FRIGATE,
    GROUP_ASSAULT_FRIGATE,
    GROUP_INTERCEPTOR,
    GROUP_ELECTRONIC_ATTACK_SHIP,
    GROUP_DESTROYERS,
    GROUP_TACTICAL_DESTROYERS,
}

# ── Hardcoded type_id sets ──────────────────────────────────────────────────

COMMAND_SHIPS = {
    22448,  # Absolution  (Armor + Information)
    22474,  # Damnation   (Armor + Information)
    22470,  # Nighthawk   (Shield + Information)
    22446,  # Vulture     (Shield + Information)
    22466,  # Astarte     (Armor + Skirmish)
    22442,  # Eos         (Armor + Skirmish)
    22444,  # Sleipnir    (Shield + Skirmish)
    22468,  # Claymore    (Shield + Skirmish)
}

COMMAND_DESTROYERS = {
    37480,  # Bifrost   (Shield + Skirmish)
    37481,  # Pontifex  (Armor + Information)
    37482,  # Stork     (Shield + Information)
    37483,  # Magus     (Armor + Skirmish)
    52254,  # Draugur
    89649,  # Outrider
}

LOGISTICS_CRUISERS = {
    11987,  # Guardian
    11989,  # Oneiros
    11978,  # Scimitar
    11985,  # Basilisk
    49713,  # Zarmazd (Triglavian)
    32790,  # Etana
    42245,  # Rabisu
}

LOGISTICS_FRIGATES = {
    37457,  # Deacon
    37459,  # Thalia
    37458,  # Kirin
    37460,  # Scalpel
}

T1_LOGI_FRIGATES = {
    590,    # Inquisitor
    592,    # Navitas
    582,    # Bantam
    599,    # Burst
}

T1_LOGI_CRUISERS = {
    49712,  # Rodiva
    625,    # Augoror
    634,    # Exequror
    620,    # Osprey
    631,    # Scythe
}

TACTICAL_DESTROYERS = {
    34562,  # Svipul
    34828,  # Jackdaw
    34317,  # Confessor
    35683,  # Hecate
    89808,  # Skua
}

INTERDICTORS = {
    22456,  # Sabre
    22452,  # Heretic
    22460,  # Eris
    22464,  # Flycatcher
}

# All Force Recons (group 833) — every hull in the group is cyno-capable
# (normal or covert), so this set is the whole group's roster, not a curated
# subset.
CYNO_SHIPS = {
    11957,  # Falcon
    11963,  # Rapier
    11969,  # Arazu
    11965,  # Pilgrim
    44995,  # Enforcer
    33395,  # Moracha
    33675,  # Chameleon
    45531,  # Victor
    48635,  # Tiamat
    85229,  # Cobra
}

WEB_SHIPS = {
    17920,  # Bhaalgorn
    17922,  # Ashimmu
    11961,  # Huginn
    11387,  # Hyena
    37454,  # Vigil Fleet Issue
}

HICS = {
    11995,  # Onyx
    12013,  # Broadsword
    12017,  # Devoter
    12021,  # Phobos
    35781,  # Fiend
    60764,  # Laelaps
}

FAX = {
    37604,  # Apostle
    37606,  # Lif
    37605,  # Minokawa
    37607,  # Ninazu
    42242,  # Dagon
    45645,  # Loggerhead
}

# Dreadnoughts (group 485) plus Lancer Dreadnoughts (group 4594) — Lancers
# count as dreads for fleet-composition purposes.
DREADNOUGHTS = {
    19720,  # Revelation
    19722,  # Naglfar
    19724,  # Moros
    19726,  # Phoenix
    52907,  # Zirnitra
    42243,  # Chemosh
    45647,  # Caiman
    42124,  # Vehement
    87381,  # Sarathiel
    73790,  # Revelation Navy Issue
    73792,  # Moros Navy Issue
    73793,  # Phoenix Navy Issue
    73787,  # Naglfar Fleet Issue
    77281,  # Hubris
    77283,  # Bane
    77284,  # Karura
    77288,  # Valravn
}

TITANS = {
    671,    # Erebus
    3764,   # Leviathan
    11567,  # Avatar
    23773,  # Ragnarok
    42241,  # Molok
    45649,  # Komodo
    78576,  # Azariel
    42126,  # Vanquisher
}

# Carriers (group 547).
CARRIERS = {
    23757,  # Archon
    23911,  # Thanatos
    23915,  # Chimera
    24483,  # Nidhoggur
}

# Supercarriers (group 659).
SUPERCARRIERS = {
    3514,   # Revenant
    22852,  # Hel
    23913,  # Nyx
    23917,  # Wyvern
    23919,  # Aeon
    42125,  # Vendetta
}

# Command Carriers (group 5120) — Cradle of War, June 2026.
COMMAND_CARRIERS = {
    92822,  # Salvation
    92823,  # Simurgh
    92824,  # Gaia
    92825,  # Ymir
}

# Capital Industrial Ships (group 883) — the Rorqual is the whole group.
CAPITAL_INDUSTRIALS = {
    28352,  # Rorqual
}

BLACK_OPS = {
    22428,  # Redeemer
    22430,  # Sin
    22436,  # Widow
    22440,  # Panther
    44996,  # Marshal
    85236,  # Python
}

# Capsules (pods) — group 29. Used by the Fleet Management "Kick Pods" action.
CAPSULE_TYPE_IDS = {
    670,    # Capsule
    33328,  # Capsule - Genolution 'Auroral' 197-variant
}

# ── Convenience unions ──────────────────────────────────────────────────────
ALL_LINKS_COMMAND = COMMAND_SHIPS | COMMAND_DESTROYERS
ALL_LOGISTICS = (LOGISTICS_CRUISERS | LOGISTICS_FRIGATES
                 | T1_LOGI_FRIGATES | T1_LOGI_CRUISERS)
ALL_CYNO = CYNO_SHIPS
ALL_WEBS = WEB_SHIPS
ALL_HICS = HICS
ALL_FAX = FAX
ALL_DREADS = DREADNOUGHTS
ALL_BRIDGE = TITANS | BLACK_OPS

# ── Dynamic group_id resolution cache ───────────────────────────────────────
_group_cache: dict[int, int | None] = {}
_group_cache_lock = threading.Lock()

# A cached None (a failed ESI lookup) expires after this many seconds so one
# transient error does not blank a type for the whole session. Positives never
# expire. Miss times live in a separate map keyed by (cache name, id); an entry
# with no recorded miss time (seeded directly) is treated as permanent.
_NEG_TTL_S = 300.0
_miss_times: dict[tuple[str, int], float] = {}


def _neg_expired(name: str, cache: dict, key: int) -> bool:
    """True (and the stale None is dropped) when cache[key] is a None older than
    the TTL. Caller holds the cache's lock."""
    if cache.get(key, 0) is not None:
        return False
    t = _miss_times.get((name, key))
    if t is None or time.monotonic() - t < _NEG_TTL_S:
        return False
    cache.pop(key, None)
    _miss_times.pop((name, key), None)
    return True


def _note_miss(name: str, key: int) -> None:
    _miss_times[(name, key)] = time.monotonic()


def get_group_id(type_id: int) -> int | None:
    """Resolve a type_id to its group_id via ESI, with thread-safe caching."""
    with _group_cache_lock:
        if type_id in _group_cache and not _neg_expired("group", _group_cache, type_id):
            return _group_cache[type_id]

    try:
        from rate_limiter import rate_limit
        rate_limit("esi")
        resp = requests.get(
            f"{ESI_BASE}/universe/types/{type_id}/",
            timeout=5, headers=HEADERS
        )
        if resp.ok:
            gid = resp.json().get("group_id")
            with _group_cache_lock:
                _group_cache[type_id] = gid
            return gid
    except Exception:
        pass

    with _group_cache_lock:
        _group_cache[type_id] = None
        _note_miss("group", type_id)
    return None


# ── Base layer HP (dogma attrs 263/265/9) ────────────────────────────────────
# dogma attribute ids for base layer HP (verified): 263 shield, 265 armor, 9 hull
_LAYER_HP_ATTRS = {"shield": 263, "armor": 265, "hull": 9}
_layer_hp_cache: dict[int, dict | None] = {}
_layer_hp_lock = threading.Lock()


def get_layer_hp(type_id: int) -> dict | None:
    """Base dogma layer HP {'shield','armor','hull'} for a hull type_id (values
    may be None if an attribute is absent), or None on total failure. Cached.
    These are BASE hull values — fitted ships have more (the UI says so)."""
    if not type_id:
        return None
    with _layer_hp_lock:
        if type_id in _layer_hp_cache:
            return _layer_hp_cache[type_id]
    result = None
    try:
        from rate_limiter import rate_limit
        rate_limit("esi")
        resp = requests.get(f"{ESI_BASE}/universe/types/{type_id}/",
                            timeout=5, headers=HEADERS)
        if resp.ok:
            attrs = {a.get("attribute_id"): a.get("value")
                     for a in resp.json().get("dogma_attributes", [])}
            result = {layer: attrs.get(attr_id)
                      for layer, attr_id in _LAYER_HP_ATTRS.items()}
    except Exception:
        result = None
    with _layer_hp_lock:
        _layer_hp_cache[type_id] = result
    return result


def classify_ship(type_id: int) -> str | None:
    """Return the role category string for a ship type_id, or None."""
    if type_id in COMMAND_SHIPS:
        return "command_ship"
    if type_id in COMMAND_DESTROYERS:
        return "command_destroyer"
    if type_id in LOGISTICS_CRUISERS:
        return "logi_cruiser"
    if type_id in LOGISTICS_FRIGATES:
        return "logi_frigate"
    if type_id in T1_LOGI_FRIGATES:
        return "t1_logi_frigate"
    if type_id in T1_LOGI_CRUISERS:
        return "t1_logi_cruiser"
    if type_id in TACTICAL_DESTROYERS:
        return "t3_destroyer"
    if type_id in INTERDICTORS:
        return "interdictor"
    return None


def cyno_loss_hull_class(type_id: int) -> str | None:
    """Return the CynoCheck class label of a cyno-capable hull, else None.

    The hulls the SDE names one by one (CYNO_LOSS_TYPES) need no lookup. Any
    other hull's group comes from the bundled type table, and from ESI only when
    the table lacks the type, rather than from a hard-coded type-id roster, so
    newly released hulls in these groups are covered automatically. A falsy/None/non-int type_id yields None.
    """
    if not type_id or not isinstance(type_id, int):
        return None
    label = CYNO_LOSS_TYPES.get(type_id)
    if label is not None:
        return label
    gid = _fetch_group_id_for_type(type_id)
    if gid is None:
        return None
    return CYNO_LOSS_GROUPS.get(gid)


def has_cyno_module(item_type_ids) -> bool:
    """Return True if any type_id in `item_type_ids` is a Cynosural Field
    Generator (standard, covert or industrial).

    `item_type_ids` is any iterable of type_ids (ints). Non-int / None entries
    are ignored. A None or empty iterable yields False.
    """
    if not item_type_ids:
        return False
    for tid in item_type_ids:
        if tid in CYNO_MODULE_IDS:
            return True
    return False


def is_defender(type_id: int) -> bool:
    """Check if a ship is a destroyer-class hull but NOT an interdictor."""
    if type_id in INTERDICTORS:
        return False
    if type_id in TACTICAL_DESTROYERS:
        return True
    gid = get_group_id(type_id)
    return gid == GROUP_DESTROYERS


def is_tackle(type_id: int) -> bool:
    """Check if a ship is considered 'tackle' (cheap/expendable) for loss tracking.

    Includes: T1 frigates, Assault Frigates, Interceptors, Electronic Attack
    Frigates, T1 Destroyers, Tactical Destroyers.

    Excludes (major): Logistics frigates (1527), Interdictors (541),
    Command Destroyers (1534), Covert Ops (830), Stealth Bombers (834).
    """
    if not type_id:
        return False
    # Explicit exclusions (these share destroyer/frigate hull sizes but are NOT tackle)
    if type_id in INTERDICTORS or type_id in LOGISTICS_FRIGATES:
        return False
    gid = get_group_id(type_id)
    if gid is None:
        return False
    # Interdictors and Command Destroyers happen to inherit from destroyer-ish
    # groups, so also exclude by group ID just in case future types are added.
    if gid in (GROUP_INTERDICTORS, GROUP_COMMAND_DESTROYERS, GROUP_LOGISTICS_FRIGATES):
        return False
    return gid in TACKLE_GROUP_IDS


# ── Ship-type predicate ─────────────────────────────────────────────────────

# Canonical EVE Ship category (category_id 6) groups. Hardcoded so d-scan
# filtering doesn't depend on a per-type ESI category lookup. Must EQUAL the
# category-6 groups in the bundled fit_types.json EXCEPT group 29 Capsule —
# pods are deliberately NOT ships here (d-scan counts ships, not pods; owner
# decision 2026-09-22). Guarded by tests/test_ship_classes_ids.py — a
# regenerated catalog names any new group.
_SHIP_GROUP_IDS_KNOWN: set[int] = {
    GROUP_COMMAND_SHIPS,
    GROUP_COMMAND_DESTROYERS,
    GROUP_LOGISTICS_CRUISERS,
    GROUP_LOGISTICS_FRIGATES,
    GROUP_DESTROYERS,
    GROUP_TACTICAL_DESTROYERS,
    GROUP_INTERDICTORS,
    GROUP_FRIGATE,
    GROUP_ASSAULT_FRIGATE,
    GROUP_INTERCEPTOR,
    GROUP_ELECTRONIC_ATTACK_SHIP,
    # Combat cruisers / battlecruisers / battleships
    26, 358, 833, 906, 963, 419, 1201, 27, 900, 898,
    # Cyno-capable covert hulls (Covert Ops 830, Stealth Bomber 834);
    # Force Recon 833, T3C 963, HIC 894 already covered above/below.
    GROUP_COVERT_OPS, GROUP_STEALTH_BOMBER,
    # Capital classes (5120 = Command Carrier)
    547, 1538, 485, 4594, 513, 883, 902, 659, 30, 5120,
    # Industrial / mining / hauling (visible on d-scan; treat as ships)
    28, 380, 463, 543, 941, 1283,
    # Faction / utility / event
    894, 1202, 1972,
    # Shuttle, Corvette (rookie ships), Prototype Exploration Ship (Zephyr),
    # Expedition Command Ship (Odysseus), Special Edition Yachts
    31, 237, 1022, 4902, 5087,
}

# Cache for ESI group-id lookups (separate from `_group_cache` so it's
# independently monkeypatchable in tests)
_type_group_cache: dict[int, int | None] = {}
_type_group_lock = threading.Lock()
_offline_catalog = None
_offline_catalog_failed = False


def _get_offline_type_catalog():
    """MAP-2: lazy offline bundled TypeCatalog so ship classification never hits ESI."""
    global _offline_catalog, _offline_catalog_failed
    with _type_group_lock:
        if _offline_catalog is not None:
            return _offline_catalog
        if _offline_catalog_failed:
            return None
        try:
            import type_catalog
            _offline_catalog = type_catalog.TypeCatalog(esi=None)
            return _offline_catalog
        except Exception:
            _offline_catalog_failed = True
            return None


def _fetch_group_id_for_type(type_id: int) -> int | None:
    """Resolve a type_id to its group_id via offline catalog first, then ESI."""
    with _type_group_lock:
        if type_id in _type_group_cache and not _neg_expired("type_group", _type_group_cache, type_id):
            return _type_group_cache[type_id]
    cat = _get_offline_type_catalog()
    if cat is not None:
        try:
            gid = cat.group_of(int(type_id))
            if gid is not None:
                with _type_group_lock:
                    _type_group_cache[type_id] = gid
                return gid
        except Exception:
            pass
    try:
        from rate_limiter import rate_limit, record_backoff
        rate_limit("esi")
        resp = requests.get(
            f"{ESI_BASE}/universe/types/{type_id}/",
            timeout=5,
            headers=HEADERS,
        )
        if resp.status_code in (420, 429):
            raw_wait = (
                resp.headers.get("X-ESI-Error-Limit-Reset")
                if resp.status_code == 420
                else resp.headers.get("Retry-After")
            )
            record_backoff("esi", status=resp.status_code, retry_after=raw_wait)
            return None
        if resp.ok:
            gid = resp.json().get("group_id")
            with _type_group_lock:
                _type_group_cache[type_id] = gid
            return gid
    except Exception:
        pass
    with _type_group_lock:
        _type_group_cache[type_id] = None
        _note_miss("type_group", type_id)
    return None


# Hardcoded ship type_ids we already classify (computed once at module load)
_KNOWN_SHIP_TYPE_IDS: set[int] = (
    COMMAND_SHIPS
    | COMMAND_DESTROYERS
    | LOGISTICS_CRUISERS
    | LOGISTICS_FRIGATES
    | T1_LOGI_FRIGATES
    | T1_LOGI_CRUISERS
    | TACTICAL_DESTROYERS
    | INTERDICTORS
    | CYNO_SHIPS
    | WEB_SHIPS
    | HICS
    | FAX
    | DREADNOUGHTS
    | TITANS
    | CARRIERS
    | SUPERCARRIERS
    | COMMAND_CARRIERS
    | CAPITAL_INDUSTRIALS
    | BLACK_OPS
)


def is_ship_type(type_id: int) -> bool:
    """Return True if type_id is a ship hull, False for structures/drones/etc.
    and for capsules (pods are not counted as ships — see
    _SHIP_GROUP_IDS_KNOWN; Kick Pods reads CAPSULE_TYPE_IDS directly and loss
    tracking keeps its own loss_tracker.CAPSULE_TYPE_IDS)."""
    if type_id in _KNOWN_SHIP_TYPE_IDS:
        return True
    if classify_ship(type_id) is not None:
        return True
    gid = _fetch_group_id_for_type(type_id)
    if gid is None:
        return False
    return gid in _SHIP_GROUP_IDS_KNOWN


# ── Capital / subcap classification ──────────────────────────────────────────

# Group ids treated as "capital" for fleet routing (verified against ESI
# /universe/groups/{gid}/ at implementation time):
#   30   Titan
#   485  Dreadnought
#   547  Carrier
#   659  Supercarrier
#   883  Capital Industrial Ship (Rorqual)
#   902  Jump Freighter
#   513  Freighter
#   1538 Force Auxiliary (FAX)
#   4594 Lancer Dreadnought
#   5120 Command Carrier (Cradle of War, June 2026)
CAPITAL_GROUP_IDS: set[int] = {30, 485, 547, 659, 883, 902, 513, 1538, 4594,
                               5120}

# group_id -> group name cache (separate namespace from the type->group caches).
_group_name_cache: dict[int, str | None] = {}
_group_name_lock = threading.Lock()


def _fetch_group_name(group_id: int) -> str | None:
    """Resolve a group_id to its display name via ESI, thread-safe + cached.

    ESI /universe/groups/{gid}/ carries a "name" field. Any failure caches and
    returns None; the None is cached but expires after 300 s so a transient
    failure is retried."""
    if not group_id:
        return None
    with _group_name_lock:
        if group_id in _group_name_cache and not _neg_expired("group_name", _group_name_cache, group_id):
            return _group_name_cache[group_id]
    name: str | None = None
    try:
        from rate_limiter import rate_limit
        rate_limit("esi")
        resp = requests.get(
            f"{ESI_BASE}/universe/groups/{group_id}/",
            timeout=5, headers=HEADERS,
        )
        if resp.ok:
            got = resp.json().get("name")
            if isinstance(got, str) and got:
                name = got
    except Exception:
        pass
    with _group_name_lock:
        _group_name_cache[group_id] = name
        if name is None:
            _note_miss("group_name", group_id)
    return name


def is_capital(type_id: int) -> bool:
    """True iff type_id is a ship hull whose group is in CAPITAL_GROUP_IDS."""
    if not type_id:
        return False
    if not is_ship_type(type_id):
        return False
    return get_group_id(type_id) in CAPITAL_GROUP_IDS


def is_subcap(type_id: int) -> bool:
    """True iff type_id is a ship hull that is NOT a capital."""
    if not type_id:
        return False
    if not is_ship_type(type_id):
        return False
    return get_group_id(type_id) not in CAPITAL_GROUP_IDS


def get_group_name(type_id: int) -> str | None:
    """Human group name for a hull (e.g. 'Heavy Assault Cruiser'), or None.

    Two cached hops: type_id -> group_id (get_group_id) -> group name
    (_fetch_group_name). Network-free once both are cached."""
    if not type_id:
        return None
    gid = get_group_id(type_id)
    if gid is None:
        return None
    return _fetch_group_name(gid)
