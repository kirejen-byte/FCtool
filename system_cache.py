"""
EVE System Name Cache
Downloads and caches all K-space system names from ESI for autocomplete.
Also builds a system->region mapping for display.
Excludes wormhole systems (J-space) unless they have known EVE Scout connections.
"""

import json
import os
import time
import threading
import requests
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from rate_limiter import rate_limit
from app_path import app_dir
from app_io import atomic_write_json
from app_log import get_logger
from esi_constants import ESI_BASE, ESI_HEADERS as HEADERS

log = get_logger(__name__)

CACHE_FILE = os.path.join(app_dir(), "systems_cache.json")
REGION_CACHE_FILE = os.path.join(app_dir(), "regions_cache.json")
CACHE_MAX_AGE = 7 * 24 * 3600  # Refresh weekly (system list rarely changes)

_refresh_lock = threading.Lock()
_refreshing = False

# ── Shutdown latch ─────────────────────────────────────────────────────────
# The region-map build fans ~67 region + ~1100 constellation ESI calls out over
# a ThreadPoolExecutor, and it runs on EVERY boot while regions_cache.json is
# absent (i.e. every fresh install). Executor workers are NON-daemon, and
# CPython's threading._shutdown joins them with NO timeout after the last
# non-daemon thread returns — draining every queued task first. With the whole
# work list submitted up front that kept the (console-less) frozen FCTool.exe
# alive, invisibly, for minutes after its window closed.
#
# So: the fan-out is bounded (at most _REGION_FETCH_WORKERS in flight, the rest
# submitted only as slots free up) and cancellable. fc_gui._on_close calls
# request_shutdown(); the submit loop then stops feeding, cancels what is
# pending and releases the pool without waiting, and the individual fetches
# short-circuit to a None sentinel instead of opening another socket.
_REGION_FETCH_WORKERS = 10
_shutdown = threading.Event()


def request_shutdown() -> None:
    """Ask any in-progress ESI fan-out to stop as soon as it can.

    Idempotent and safe from any thread (including the Tk thread at close).
    An aborted run returns empty maps, so nothing is written to the cache."""
    _shutdown.set()


def _reset_for_tests() -> None:
    """Clear the shutdown latch. Tests only — never called by the app."""
    _shutdown.clear()


def _bounded_gather(fn, items, workers: int = _REGION_FETCH_WORKERS):
    """Apply `fn` to every item with at most `workers` calls in flight.

    Returns ``(results, aborted)``. ``results`` holds every non-None return
    value **in input order** (so callers see exactly what ``executor.map``
    used to hand them); ``aborted`` is True when request_shutdown() fired
    mid-run, in which case the remaining items were never submitted, the
    pending futures were cancelled and the pool was released without waiting.

    Exceptions raised by `fn` propagate, as they did through executor.map —
    the pool is still released on the way out, and pending work is cancelled
    so that release cannot block."""
    items = list(items)
    if not items:
        return [], False
    if _shutdown.is_set():
        return [], True

    width = min(workers, len(items))
    ex = ThreadPoolExecutor(max_workers=width)
    pending = iter(enumerate(items))
    inflight: set = set()
    collected: list[tuple[int, object]] = []
    aborted = False

    def _submit_next() -> bool:
        if _shutdown.is_set():
            return False
        nxt = next(pending, None)
        if nxt is None:
            return False
        idx, item = nxt
        fut = ex.submit(fn, item)
        fut._sc_idx = idx           # completion order != input order
        inflight.add(fut)
        return True

    try:
        for _ in range(width):
            if not _submit_next():
                break
        while inflight:
            done = wait(inflight, return_when=FIRST_COMPLETED).done
            for fut in done:
                inflight.discard(fut)
                res = fut.result()
                if res is not None:
                    collected.append((fut._sc_idx, res))
            if _shutdown.is_set():
                aborted = True
                for fut in inflight:
                    fut.cancel()
                break
            for _ in range(len(done)):
                if not _submit_next():
                    break
    finally:
        # Clean/exception exits wait (nothing is left queued, so it returns at
        # once); an aborted exit must NOT — that wait is the whole bug.
        ex.shutdown(wait=not aborted, cancel_futures=True)

    collected.sort(key=lambda pair: pair[0])
    return [value for _, value in collected], aborted

# In-memory memo of parsed on-disk cache JSON, keyed by absolute file path, so
# repeated calls to get_system_names()/get_region_map()/get_region_name_to_id()
# (and thus search_region()) within one process don't each re-open and
# re-parse a 100-200KB+ cache file (C4). Guarded by _refresh_lock (already
# used for refresh coordination — no new lock introduced). Keyed by path
# (not a single slot) so tests that monkeypatch CACHE_FILE/REGION_CACHE_FILE
# to different tmp paths never see cross-test staleness. save_cache() and
# save_region_cache() invalidate the entry for the path they just wrote so
# the NEXT read reflects the write instead of serving a stale in-memory copy.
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
# Maps system_id -> region_name, built top-down: regions -> constellations -> systems

MIN_VALID_REGION_SYSTEMS = 8000
_mem_partial_region_map: dict[str, str] | None = None
_mem_partial_region_ids: dict[str, int] | None = None
_mem_partial_retry_at: float = 0.0


def _download_region_data_ex() -> tuple[dict[str, str], dict[str, int], bool]:
    """NET-3: download region map and report whether ALL requests succeeded."""
    if _shutdown.is_set():
        return {}, {}, False

    print("[RegionCache] Building region map from ESI...")
    had_error = False

    # Step 1: Get all region IDs
    rate_limit("esi")
    resp = requests.get(f"{ESI_BASE}/universe/regions/", headers=HEADERS, timeout=30)
    try:
        from rate_limiter import note_esi_response
        note_esi_response(resp, route_group="universe")
    except Exception:
        pass
    if not resp.ok:
        print(f"[RegionCache] Failed to fetch region IDs: {resp.status_code}")
        return {}, {}, False
    region_ids = resp.json()

    # Step 2: Fetch all regions (name + constellation list)
    region_names: dict[int, str] = {}
    constellation_to_region: dict[int, int] = {}

    def fetch_region(rid):
        if _shutdown.is_set():
            return None
        rate_limit("esi")
        if _shutdown.is_set():
            return None
        try:
            r = requests.get(f"{ESI_BASE}/universe/regions/{rid}/", headers=HEADERS, timeout=10)
            try:
                from rate_limiter import note_esi_response
                note_esi_response(r, route_group="universe")
            except Exception:
                pass
            if r.ok:
                data = r.json()
                return rid, data.get("name", ""), data.get("constellations", []), True
        except Exception:
            pass
        return rid, "", [], False

    print(f"[RegionCache] Fetching {len(region_ids)} regions...")
    region_results, aborted = _bounded_gather(fetch_region, region_ids)
    if aborted or _shutdown.is_set():
        return {}, {}, False
    for row in region_results:
        rid, name, consts = row[0], row[1], row[2]
        ok = row[3] if len(row) > 3 else bool(name)
        if not ok:
            had_error = True
        if name:
            region_names[rid] = name
            for cid in consts:
                constellation_to_region[cid] = rid

    region_name_to_id: dict[str, int] = {
        name: rid for rid, name in region_names.items()
    }

    # Step 3: Fetch all constellations to get system lists
    system_to_region: dict[str, str] = {}
    constellation_ids = list(constellation_to_region.keys())

    def fetch_constellation(cid):
        if _shutdown.is_set():
            return None
        rate_limit("esi")
        if _shutdown.is_set():
            return None
        try:
            r = requests.get(f"{ESI_BASE}/universe/constellations/{cid}/", headers=HEADERS, timeout=10)
            try:
                from rate_limiter import note_esi_response
                note_esi_response(r, route_group="universe")
            except Exception:
                pass
            if r.ok:
                return cid, r.json().get("systems", []), True
        except Exception:
            pass
        return cid, [], False

    print(f"[RegionCache] Fetching {len(constellation_ids)} constellations...")
    const_results, aborted = _bounded_gather(fetch_constellation, constellation_ids)
    if aborted or _shutdown.is_set():
        return {}, {}, False
    for row in const_results:
        cid, system_ids = row[0], row[1]
        ok = row[2] if len(row) > 2 else bool(system_ids)
        if not ok:
            had_error = True
        rid = constellation_to_region.get(cid)
        if rid and rid in region_names:
            rname = region_names[rid]
            for sid in system_ids:
                system_to_region[str(sid)] = rname

    complete = (not had_error) and bool(system_to_region)
    print(
        f"[RegionCache] Done. {len(system_to_region)} systems mapped to "
        f"{len(region_name_to_id)} regions (complete={complete})."
    )
    return system_to_region, region_name_to_id, complete


def _download_region_data() -> tuple[dict[str, str], dict[str, int]]:
    sys_map, id_map, _complete = _download_region_data_ex()
    return sys_map, id_map


def save_region_cache(region_map: dict[str, str],
                      region_ids: dict[str, int] | None = None):
    """Save region mapping to disk and invalidate the in-memory parse memo.

    Persists the system_id -> region_name map under "regions" (unchanged) and,
    when provided, the region_name -> region_id map under "region_ids" so
    region resolution can be served locally. The extra key is additive; readers
    that only look at "regions" are unaffected."""
    data = {"timestamp": time.time(), "regions": region_map}
    if region_ids:
        data["region_ids"] = region_ids
    atomic_write_json(REGION_CACHE_FILE, data, indent=None)
    _invalidate_json_memo(REGION_CACHE_FILE)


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


def load_region_cache() -> dict[str, str] | None:
    """Load the system_id -> region_name map from disk (unchanged contract).

    Shares the memoized parse of REGION_CACHE_FILE with load_region_ids_cache
    below (both read the same file) — see _read_cached_json."""
    try:
        data = _read_cached_json(REGION_CACHE_FILE)
    except FileNotFoundError:
        return None
    except Exception:
        log.exception(
            "Failed to load region cache %s; discarding", REGION_CACHE_FILE
        )
        return None
    # NET-3: treat truncated/incomplete region caches as missing so they rebuild.
    regions = data.get("regions", {})
    if not isinstance(regions, dict) or len(regions) < MIN_VALID_REGION_SYSTEMS:
        return None
    return regions


def load_region_ids_cache() -> dict[str, int] | None:
    """Load the region_name -> region_id map from disk, if present.

    Returns None when the cache file is missing or has no "region_ids" key
    (e.g. an older cache written before this map was added). Shares the
    memoized parse of REGION_CACHE_FILE with load_region_cache above."""
    try:
        data = _read_cached_json(REGION_CACHE_FILE)
    except FileNotFoundError:
        return None
    except Exception:
        log.exception(
            "Failed to load region id cache %s; discarding", REGION_CACHE_FILE
        )
        return None
    # AX5/NET-3: reject region_ids when the cached regions map is incomplete.
    regions = data.get("regions", {})
    if not isinstance(regions, dict) or len(regions) < MIN_VALID_REGION_SYSTEMS:
        return None
    region_ids = data.get("region_ids")
    if isinstance(region_ids, dict) and region_ids:
        # JSON object keys are strings; coerce values to int defensively.
        out: dict[str, int] = {}
        for name, rid in region_ids.items():
            try:
                out[name] = int(rid)
            except (TypeError, ValueError):
                continue
        return out or None
    return None


def get_region_map() -> dict[str, str]:
    """
    Get system_id -> region_name mapping. Uses cache if available.
    Keeps an incomplete map in memory for this session (AX5/NET-3) instead of
    re-fetching all ~1,200 endpoints on every call.
    """
    global _mem_partial_region_map, _mem_partial_region_ids, _mem_partial_retry_at
    cached = load_region_cache()
    if cached:
        return cached
    if _mem_partial_region_map is not None and time.monotonic() < _mem_partial_retry_at:
        return _mem_partial_region_map

    system_to_region, region_name_to_id, complete = _download_region_data_ex()
    if complete and len(system_to_region) >= MIN_VALID_REGION_SYSTEMS:
        _mem_partial_region_map = None
        _mem_partial_region_ids = None
        _mem_partial_retry_at = 0.0
        save_region_cache(system_to_region, region_name_to_id)
    elif system_to_region:
        _mem_partial_region_map = system_to_region
        _mem_partial_region_ids = region_name_to_id
        _mem_partial_retry_at = time.monotonic() + 300.0
    return system_to_region


def get_region_name_to_id() -> dict[str, int]:
    """
    Get region_name -> region_id mapping for instant/local region resolution.
    """
    global _mem_partial_region_map, _mem_partial_region_ids, _mem_partial_retry_at
    cached = load_region_ids_cache()
    if cached:
        return cached
    if _mem_partial_region_ids is not None and time.monotonic() < _mem_partial_retry_at:
        return _mem_partial_region_ids

    system_to_region, region_name_to_id, complete = _download_region_data_ex()
    if complete and region_name_to_id and len(system_to_region) >= MIN_VALID_REGION_SYSTEMS:
        _mem_partial_region_map = None
        _mem_partial_region_ids = None
        _mem_partial_retry_at = 0.0
        save_region_cache(system_to_region, region_name_to_id)
    elif region_name_to_id:
        _mem_partial_region_map = system_to_region
        _mem_partial_region_ids = region_name_to_id
        _mem_partial_retry_at = time.monotonic() + 300.0
    return region_name_to_id


def get_all_region_names() -> list[str]:
    """Return a sorted, de-duplicated list of all region names from the cache.

    Backed by get_region_name_to_id() (local cache first, ESI fallback). The
    map's keys are already unique region names; sorting gives a stable order
    suitable for autocomplete dropdowns."""
    return sorted(get_region_name_to_id().keys())


def search_region(name: str) -> int | None:
    """Resolve a region name to its region_id.

    Tries the local name->id cache first (exact, then case-insensitive match).
    Falls back to esi_auth's /universe/ids/ resolver when the name isn't in the
    cache. Returns None for empty input, unknown regions, or on failure."""
    if not name or not name.strip():
        return None
    query = name.strip()

    name_to_id = get_region_name_to_id()
    if name_to_id:
        # Exact match first.
        if query in name_to_id:
            return name_to_id[query]
        # Case-insensitive fallback.
        folded = query.casefold()
        for rname, rid in name_to_id.items():
            if rname.casefold() == folded:
                return rid

    # Not in the local cache — fall back to ESI /universe/ids/ via esi_auth.
    try:
        import esi_auth
        # resolve_region is an instance method; it only needs esi_post_public
        # (a staticmethod) for region lookups, so a throwaway unauthenticated
        # instance is sufficient and avoids requiring stored credentials.
        # Point it at a non-existent token file so construction performs no
        # token load / network refresh as a side effect.
        resolver = esi_auth.ESIAuth(
            client_id="", client_secret="",
            token_file=os.path.join(app_dir(), "_region_resolver_no_tokens.json"),
        )
        result = resolver.resolve_region(query)
        if result and result.get("id"):
            return int(result["id"])
    except Exception:
        pass
    return None
