"""
EVE System Name Cache
Downloads and caches all K-space system names from ESI for autocomplete.
Also maps systems to region names for display, from the bundled tables only.
Excludes wormhole systems (J-space) unless they have known EVE Scout connections.
"""

import json
import os
import time
import threading
import requests
from rate_limiter import rate_limit
from app_path import app_dir, resolve_data_file
from app_io import atomic_write_json
from app_log import get_logger
from esi_constants import ESI_BASE, ESI_HEADERS as HEADERS

log = get_logger(__name__)

CACHE_FILE = os.path.join(app_dir(), "systems_cache.json")
CACHE_MAX_AGE = 7 * 24 * 3600  # Refresh weekly (system list rarely changes)

_refresh_lock = threading.Lock()
_refreshing = False

# In-memory memo of parsed on-disk cache JSON, keyed by absolute file path, so
# repeated calls to get_system_names() within one process don't each re-open
# and re-parse a 100-200KB+ cache file (C4). Guarded by _refresh_lock (already
# used for refresh coordination — no new lock introduced). Keyed by path
# (not a single slot) so tests that monkeypatch CACHE_FILE to different tmp
# paths never see cross-test staleness. save_cache() invalidates the entry for
# the path it just wrote so the NEXT read reflects the write instead of serving
# a stale in-memory copy.
_parsed_json_memo: dict[str, dict] = {}


def _read_cached_json(path: str) -> dict:
    """Return the parsed JSON dict at `path`, from the in-memory memo when
    present.

    Raises FileNotFoundError if the path doesn't exist (never memoized, so a
    file created later is picked up immediately). Propagates the underlying
    OSError/ValueError on a corrupt/unreadable file (also never memoized, so
    the caller's existing discard-and-log handling is unchanged and a
    fixed/rewritten file is retried on the next call). A successful parse IS
    memoized."""
    with _refresh_lock:
        cached = _parsed_json_memo.get(path)
    if cached is not None:
        return cached
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    with open(path, "r") as f:
        data = json.load(f)
    with _refresh_lock:
        _parsed_json_memo[path] = data
    return data


def _invalidate_json_memo(path: str) -> None:
    """Drop the memoized parse for `path`, if any, so the next read is fresh
    from disk. Called after a successful write to that path."""
    with _refresh_lock:
        _parsed_json_memo.pop(path, None)


def _is_kspace_system(system_id: int) -> bool:
    """K-space systems have IDs 30000000-30999999. J-space is 31000000+."""
    return 30000000 <= system_id <= 30999999


def download_system_names() -> dict[str, int]:
    """
    Download all K-space system names from ESI.
    Returns {name: system_id} dict.
    """
    print("[SystemCache] Downloading system list from ESI...")

    # Step 1: Get all system IDs
    rate_limit("esi")
    resp = requests.get(f"{ESI_BASE}/universe/systems/", headers=HEADERS, timeout=30)
    try:
        from rate_limiter import note_esi_response
        note_esi_response(resp, route_group="universe")
    except Exception:
        pass
    if not resp.ok:
        print(f"[SystemCache] Failed to fetch system IDs: {resp.status_code}")
        return {}

    all_ids = resp.json()
    # Filter to K-space only
    kspace_ids = [sid for sid in all_ids if _is_kspace_system(sid)]
    print(f"[SystemCache] {len(kspace_ids)} K-space systems found, resolving names...")

    # Step 2: Batch resolve names (ESI accepts up to 1000 per request)
    systems = {}
    batch_size = 1000
    for i in range(0, len(kspace_ids), batch_size):
        batch = kspace_ids[i:i + batch_size]
        rate_limit("esi")
        resp = requests.post(
            f"{ESI_BASE}/universe/names/",
            json=batch,
            headers={**HEADERS, "Content-Type": "application/json"},
            timeout=30,
        )
        if resp.ok:
            for entry in resp.json():
                if entry.get("category") == "solar_system":
                    systems[entry["name"]] = entry["id"]
        else:
            print(f"[SystemCache] Batch {i//batch_size + 1} failed: {resp.status_code}")
            # A partial name table would silently hide systems until the next
            # refresh: bail out so the bundled seed is used and we retry next launch.
            return {}

        # Progress
        done = min(i + batch_size, len(kspace_ids))
        print(f"[SystemCache] Resolved {done}/{len(kspace_ids)} systems...")

    print(f"[SystemCache] Done. {len(systems)} systems cached.")
    return systems


def save_cache(systems: dict[str, int]):
    """Save system cache to disk and invalidate the in-memory parse memo so
    the next load reflects this write."""
    data = {
        "timestamp": time.time(),
        "systems": systems,
    }
    atomic_write_json(CACHE_FILE, data, indent=None)
    _invalidate_json_memo(CACHE_FILE)


def load_cache() -> dict[str, int] | None:
    """Load system cache from disk if fresh enough.

    The parsed JSON is memoized in-memory per path (see _read_cached_json) so
    repeated calls within a process don't re-open/re-parse the file;
    save_cache() invalidates the memo so a fresh write is observed on the
    very next call. File-absent/corrupt semantics are unchanged: a missing
    file returns None silently, a corrupt/unreadable one returns None and
    logs."""
    try:
        data = _read_cached_json(CACHE_FILE)
    except FileNotFoundError:
        return None
    except Exception:
        log.exception("Failed to load system cache %s; discarding", CACHE_FILE)
        return None
    age = time.time() - data.get("timestamp", 0)
    if age > CACHE_MAX_AGE:
        print("[SystemCache] Cache expired, will refresh.")
        return None
    return data.get("systems", {})


def _seed_from_coords() -> dict[str, int]:
    """K-space {name: id} from the bundled static table (system_coords.json)."""
    try:
        import system_coords
        return system_coords.get_kspace_name_to_id()
    except Exception:
        log.exception("Failed to seed system names from system_coords")
        return {}


def _refresh_cache_async() -> None:
    """Download the latest system list from ESI in a background thread and cache
    it, so the next launch is current. Guarded so only one refresh runs at once."""
    global _refreshing
    with _refresh_lock:
        if _refreshing:
            return
        _refreshing = True

    def _work():
        global _refreshing
        try:
            systems = download_system_names()
            if systems:
                save_cache(systems)
        except Exception:
            log.exception("Background system-name refresh failed")
        finally:
            with _refresh_lock:
                _refreshing = False

    threading.Thread(target=_work, daemon=True).start()


def get_system_names() -> dict[str, int]:
    """All K-space system names as {name: system_id}.

    Prefers a fresh on-disk ESI cache; otherwise seeds INSTANTLY from the bundled
    static table (so autocomplete works offline / on a fresh install / when ESI is
    unreachable) and refreshes from ESI in the background. Only falls back to a
    blocking ESI download if no bundled table is available."""
    cached = load_cache()
    if cached:
        return cached
    seed = _seed_from_coords()
    if seed:
        _refresh_cache_async()
        return seed
    systems = download_system_names()
    if systems:
        save_cache(systems)
    return systems


def get_sorted_names() -> list[str]:
    """Get a sorted list of all K-space system names for autocomplete."""
    systems = get_system_names()
    return sorted(systems.keys())


# ── Region Mapping ─────────────────────────────────────────────────────────
# Which region a system is in never changes between SDE updates, so it comes
# from the tables shipped with the app: system_coords.json (system -> region id)
# and map_layout.json (region id -> name). It used to be downloaded, one ESI
# request per region and constellation (~1,200), which held a fresh install at
# 100% CPU for minutes. Do not bring a download back here. A regions_cache.json
# left by an older version is ignored.

# Regions outside K-space (wormholes, Abyssal, ...). The star-map table has only
# K-space regions, but the intel filter offers these names too.
NON_KSPACE_REGIONS: tuple[tuple[int, str], ...] = (
    (11000001, "A-R00001"), (11000002, "A-R00002"), (11000003, "A-R00003"),
    (11000004, "B-R00004"), (11000005, "B-R00005"), (11000006, "B-R00006"),
    (11000007, "B-R00007"), (11000008, "B-R00008"), (11000009, "C-R00009"),
    (11000010, "C-R00010"), (11000011, "C-R00011"), (11000012, "C-R00012"),
    (11000013, "C-R00013"), (11000014, "C-R00014"), (11000015, "C-R00015"),
    (11000016, "D-R00016"), (11000017, "D-R00017"), (11000018, "D-R00018"),
    (11000019, "D-R00019"), (11000020, "D-R00020"), (11000021, "D-R00021"),
    (11000022, "D-R00022"), (11000023, "D-R00023"), (11000024, "E-R00024"),
    (11000025, "E-R00025"), (11000026, "E-R00026"), (11000027, "E-R00027"),
    (11000028, "E-R00028"), (11000029, "E-R00029"), (11000030, "F-R00030"),
    (11000031, "G-R00031"), (11000032, "H-R00032"), (11000033, "K-R00033"),
    (12000001, "ADR01"), (12000002, "ADR02"), (12000003, "ADR03"),
    (12000004, "ADR04"), (12000005, "ADR05"), (14000001, "VR-01"),
    (14000002, "VR-02"), (14000003, "VR-03"), (14000004, "VR-04"),
    (14000005, "VR-05"), (19000001, "GPMR-01"),
)

_region_lock = threading.Lock()
_region_map: dict[str, str] | None = None
_region_names_failure_logged = False


def _bundled_region_names() -> dict[int, str]:
    """{region_id: name} of the K-space regions from the bundled map_layout.json.

    A bad record is skipped on its own. {} if the file is missing or unreadable:
    that is logged once, but every call tries the file again."""
    global _region_names_failure_logged
    try:
        path = resolve_data_file("map_layout.json")
        if path is None:
            if not _region_names_failure_logged:
                _region_names_failure_logged = True
                log.warning("map_layout.json not found; no K-space region names")
            return {}
        with open(path, "r", encoding="utf-8") as f:
            regions = json.load(f)["regions"]
        names = {}
        for rid, rec in regions.items():
            name = rec.get("name") if isinstance(rec, dict) else None
            if not name or not isinstance(name, str):
                continue
            try:
                names[int(rid)] = name
            except ValueError:
                continue
        return names
    except Exception:
        if not _region_names_failure_logged:
            _region_names_failure_logged = True
            log.exception("Failed to read the region names from map_layout.json")
        return {}


def _bundled_system_regions() -> dict[int, int]:
    """{system_id: region_id} of every K-space system in the bundled
    system_coords.json; {} on any failure."""
    try:
        import system_coords
        return {sid: system_coords.get_region_id(sid)
                for sid in system_coords.get_kspace_name_to_id().values()}
    except Exception:
        log.exception("Failed to read the system regions from system_coords")
        return {}


def get_region_map() -> dict[str, str]:
    """{str(system_id): region name} for every bundled K-space system.

    Local tables only: no network, never raises. Built once and shared, so do
    not modify the result. The lock makes startup threads that ask together
    share one build. An empty build is not kept, so a later call reads
    map_layout.json again; system_coords reads its own file only once per
    process, so a failure there lasts until the app restarts."""
    global _region_map
    with _region_lock:
        if _region_map is not None:
            return _region_map
        names = _bundled_region_names()
        built = {str(sid): names[rid]
                 for sid, rid in _bundled_system_regions().items()
                 if isinstance(rid, int) and rid in names}
        if built:
            _region_map = built
        return built


def get_region_names() -> list[str]:
    """Sorted names of every region, K-space and not, as a new list.

    Local tables only: no network, never raises."""
    return sorted({*_bundled_region_names().values(),
                   *(name for _rid, name in NON_KSPACE_REGIONS)})


def _reset_region_memo_for_tests() -> None:
    """Forget the built region map and the logged failure. Tests only - never
    called by the app."""
    global _region_map, _region_names_failure_logged
    with _region_lock:
        _region_map = None
        _region_names_failure_logged = False


import re

THERA_SYSTEM_ID = 31000005
_WORMHOLE_J_RE = re.compile(r"^J\d{6}$", re.IGNORECASE)
_offline_lower_cache: tuple[int, dict[str, int]] | None = None


def is_wormhole_system_name(name: str) -> bool:
    """True for Thera or J-space wormhole codes (J######)."""
    clean = str(name or "").strip()
    if not clean:
        return False
    return clean.casefold() == "thera" or bool(_WORMHOLE_J_RE.match(clean))


def resolve_system_offline(name: str) -> int | None:
    """AY3/AX6/MAP-3: O(1) offline system lookup covering k-space AND Thera.

    Checks ``Thera`` (31000005) and ``system_coords.resolve_name`` first, then a
    memoized lowercase map over locally cached ``system_names.json``.
    J###### wormhole names have no offline numeric id (handled by callers via
    :func:`is_wormhole_system_name`). NEVER makes any network/ESI request."""
    global _offline_lower_cache
    clean = str(name or "").strip()
    if not clean:
        return None
    if clean.casefold() == "thera":
        return THERA_SYSTEM_ID
    try:
        import system_coords as _sc
        sid = _sc.resolve_name(clean)
        if sid is not None:
            return int(sid)
    except Exception:
        pass
    try:
        cached = load_cache()
        if isinstance(cached, dict):
            # Format is {name: id}; also tolerate {id: name}. Memoize lowercase map by dict id.
            if _offline_lower_cache is None or _offline_lower_cache[0] != id(cached):
                lmap: dict[str, int] = {}
                for k, v in cached.items():
                    if isinstance(k, str) and isinstance(v, int):
                        lmap[k.casefold()] = v
                    elif isinstance(v, str):
                        try:
                            lmap[v.casefold()] = int(k)
                        except (TypeError, ValueError):
                            pass
                _offline_lower_cache = (id(cached), lmap)
            hit = _offline_lower_cache[1].get(clean.casefold())
            if hit is not None:
                return hit
    except Exception:
        pass
    return None
