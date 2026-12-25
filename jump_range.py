"""
Jump Range Calculator
Uses ESI to calculate stargate routes and determine if systems are within
capital jump drive range using system coordinates.
"""

import csv
import hashlib
import io
import json
import math
import os
import requests
import threading
from collections import deque
from rate_limiter import rate_limit
from app_path import app_dir, bundle_dir
from app_io import atomic_write_json
from app_log import get_logger
from esi_constants import ESI_BASE, ESI_HEADERS as HEADERS
import system_coords

log = get_logger(__name__)

# 1 light year in meters — CCP's official in-game value: 9,460,000,000,000,000.0 m (9.46e15).
# Source: EVE map-data developer docs. Used for jump-drive LY distance calculations.
LY_IN_METERS = 9.46e15

# ── Persistent disk caches ─────────────────────────────────────────────────
# System data essentially never changes, so cache everything to disk.
_CACHE_DIR = app_dir()
_ROUTE_CACHE_FILE = os.path.join(_CACHE_DIR, "routes_cache.json")
_SYSTEM_CACHE_FILE = os.path.join(_CACHE_DIR, "esi_cache.json")

# Route key -> path ([] = no route); plus one str entry, _GRAPH_FP_KEY.
_route_disk_cache: dict[str, list[int] | str] = {}
_system_disk_cache: dict[str, dict] = {}  # system_id -> {position, name, ...}
_system_name_cache: dict[str, int] = {}   # lowered name -> system_id
# In-memory only (never persisted): lowered names ESI has definitively
# reported are NOT systems. Guards search_system against re-POSTing every
# non-system token during an intel spike. Transient errors are excluded so
# they stay retryable; not written to disk so a "not a system" verdict can't
# outlive an ESI hiccup or a newly-added system.
_system_name_negative: set[str] = set()
_NEGATIVE_CACHE_MAX = 50_000
_cache_lock = threading.Lock()
_cache_dirty = False


def _load_caches():
    global _route_disk_cache, _system_disk_cache, _system_name_cache
    try:
        if os.path.exists(_ROUTE_CACHE_FILE):
            with open(_ROUTE_CACHE_FILE, "r") as f:
                _route_disk_cache = json.load(f)
            print(f"[Cache] Loaded {len(_route_disk_cache)} cached routes")
    except Exception:
        log.warning("Route cache unreadable/corrupt; ignoring", exc_info=True)
        _route_disk_cache = {}
    try:
        if os.path.exists(_SYSTEM_CACHE_FILE):
            with open(_SYSTEM_CACHE_FILE, "r") as f:
                data = json.load(f)
            _system_disk_cache = data.get("systems", {})
            _system_name_cache = data.get("names", {})
            print(f"[Cache] Loaded {len(_system_disk_cache)} systems, {len(_system_name_cache)} name lookups")
    except Exception:
        log.warning("System cache unreadable/corrupt; ignoring", exc_info=True)
        _system_disk_cache = {}
        _system_name_cache = {}


def save_route_cache():
    """Save all caches to disk. Call periodically or on shutdown."""
    global _cache_dirty
    if not _cache_dirty:
        return
    try:
        with _cache_lock:
            atomic_write_json(_ROUTE_CACHE_FILE, _route_disk_cache, indent=None)
            atomic_write_json(
                _SYSTEM_CACHE_FILE,
                {"systems": _system_disk_cache, "names": _system_name_cache},
                indent=None,
            )
            _cache_dirty = False
    except Exception:
        log.exception("Failed to save jump-range caches to disk")


# Load on import
_load_caches()


# ── Local stargate graph (for Zarzakh-free routing) ─────────────────────────
# ESI's route API routes through Zarzakh, which the in-game autopilot does not.
# We download the stargate connection map from the EVE SDE and do BFS locally
# when ESI returns a route containing Zarzakh.
ZARZAKH_ID = 30100000
_JUMPS_CACHE_FILE = os.path.join(_CACHE_DIR, "stargate_jumps.json")
_stargate_graph: dict[int, set[int]] = {}  # system_id -> set of connected system_ids
_stargate_graph_loaded = False
_stargate_graph_lock = threading.Lock()


def _load_stargate_graph():
    """Load or download the stargate connection graph."""
    global _stargate_graph, _stargate_graph_loaded
    if _stargate_graph_loaded:
        return

    with _stargate_graph_lock:
        if _stargate_graph_loaded:
            return

        # Try loading from disk cache first (app_dir), then the bundled copy.
        jumps_file = _JUMPS_CACHE_FILE
        if not os.path.exists(jumps_file):
            bundled = os.path.join(bundle_dir(), "stargate_jumps.json")
            if os.path.exists(bundled):
                jumps_file = bundled
        if os.path.exists(jumps_file):
            try:
                with open(jumps_file, "r") as f:
                    data = json.load(f)
                for sys_id, neighbors in data.items():
                    _stargate_graph[int(sys_id)] = set(neighbors)
                _stargate_graph_loaded = True
                print(f"[Graph] Loaded stargate graph: {len(_stargate_graph)} systems")
                return
            except Exception:
                log.warning(
                    "Stargate graph cache unreadable/corrupt (%s); will re-download",
                    jumps_file,
                    exc_info=True,
                )

        # Download from fuzzwork SDE
        try:
            print("[Graph] Downloading stargate connection map...")
            resp = requests.get(
                "https://www.fuzzwork.co.uk/dump/latest/csv/mapSolarSystemJumps.csv",
                timeout=30
            )
            if resp.ok:
                reader = csv.DictReader(io.StringIO(resp.text))
                for row in reader:
                    from_sys = int(row["fromSolarSystemID"])
                    to_sys = int(row["toSolarSystemID"])
                    _stargate_graph.setdefault(from_sys, set()).add(to_sys)
                    _stargate_graph.setdefault(to_sys, set()).add(from_sys)

                # Save to disk
                serializable = {str(k): list(v) for k, v in _stargate_graph.items()}
                atomic_write_json(_JUMPS_CACHE_FILE, serializable, indent=None)
                _stargate_graph_loaded = True
                print(f"[Graph] Downloaded stargate graph: {len(_stargate_graph)} systems")
        except Exception as e:
            print(f"[Graph] Failed to download stargate graph: {e}")


def _bfs_route(origin_id: int, dest_id: int,
               exclude: set[int] | None = None,
               extra_connections: list[str] | None = None) -> list[int] | None:
    """
    BFS shortest path through the stargate graph, with optional exclusions
    and extra connections (Ansiblex gates).
    """
    _load_stargate_graph()
    if not _stargate_graph:
        return None

    if exclude is None:
        exclude = set()

    # Build ansiblex adjacency
    ansiblex_adj: dict[int, set[int]] = {}
    if extra_connections:
        for conn in extra_connections:
            parts = conn.split("|")
            if len(parts) == 2:
                a, b = int(parts[0]), int(parts[1])
                ansiblex_adj.setdefault(a, set()).add(b)
                ansiblex_adj.setdefault(b, set()).add(a)

    # BFS with parent tracking (memory efficient)
    if origin_id == dest_id:
        return [origin_id]

    parent: dict[int, int] = {origin_id: -1}
    queue = deque([origin_id])

    while queue:
        current = queue.popleft()

        # Get neighbors from stargates + ansiblex
        neighbors = _stargate_graph.get(current, set())
        if current in ansiblex_adj:
            neighbors = neighbors | ansiblex_adj[current]

        for neighbor in neighbors:
            if neighbor in parent or neighbor in exclude:
                continue
            parent[neighbor] = current
            if neighbor == dest_id:
                # Reconstruct path
                path = []
                node = dest_id
                while node != -1:
                    path.append(node)
                    node = parent[node]
                path.reverse()
                return path
            queue.append(neighbor)

    return None


# ── Depth-limited gate-jump "ball" (FCPreview intel flash) ──────────────────
# "Which systems are at most N gate jumps from here?" — the neighbourhood the
# preview intel flash asks about. DIRECT STARGATES ONLY, deliberately: no
# Ansiblex / extra-connection support anywhere in this path, because a jump
# bridge would silently widen the neighbourhood the user calibrated in gates.
#
# Memo: balls are keyed (origin, max_jumps) and only ever re-derived when a
# character changes system or the user retunes the radius, so a bounded
# clear-on-full dict is plenty (radius <= 7 keeps each ball to a few hundred
# ids). Guarded by its own lock because the callers are worker threads.
_BALL_MEMO_MAX = 256
_ball_memo: dict[tuple[int, int], frozenset[int]] = {}
_ball_memo_lock = threading.Lock()


def _bfs_ball(graph: dict[int, set[int]], origin: int, max_jumps: int,
              exclude: set[int]) -> frozenset[int]:
    """Pure breadth-limited BFS: `origin` plus every system reachable from it
    in at most `max_jumps` gate hops.

    `exclude` is a hard wall — an excluded system is never in the result and is
    never expanded through (so it cannot bridge two neighbourhoods). An origin
    that is itself excluded yields the empty set. `max_jumps <= 0` yields just
    the origin. Takes the graph as an argument: no I/O, no module state, safe
    to unit-test against a hand-built dict."""
    if origin in exclude:
        return frozenset()
    if max_jumps <= 0:
        return frozenset({origin})
    seen = {origin}
    frontier = [origin]
    for _ in range(max_jumps):
        nxt = []
        for sid in frontier:
            for neighbor in graph.get(sid, ()):
                if neighbor in seen or neighbor in exclude:
                    continue
                seen.add(neighbor)
                nxt.append(neighbor)
        if not nxt:
            break                       # ball closed early (disconnected/edge)
        frontier = nxt
    return frozenset(seen)


def systems_within_jumps(origin_id: int, max_jumps: int) -> frozenset[int]:
    """Every system within `max_jumps` STARGATE jumps of `origin_id` (inclusive).

    Excludes Zarzakh, same as routing. Returns ``frozenset({origin_id})`` for
    ``max_jumps <= 0`` and an EMPTY frozenset when the stargate graph is
    unavailable — callers treat empty as "no ball" and fall back rather than
    concluding "nothing is near me".

    The unavailable case is kept OUT of this module's memo, but that alone does
    not promise a retry: a caller that caches the returned ball decides how long
    an empty one lives. fc_gui's per-character reach tuple caches it until the
    (system, radius) key changes — deliberately, see the note at that store site.

    Safe to call from a worker thread — and it should ONLY be called from one:
    the graph is 210 KB on disk, but with no cached AND no bundled copy the
    first call DOWNLOADS the SDE dump (30 s timeout)."""
    origin_id = int(origin_id)
    max_jumps = int(max_jumps)
    if max_jumps <= 0:
        return frozenset({origin_id})

    memo_key = (origin_id, max_jumps)
    with _ball_memo_lock:
        hit = _ball_memo.get(memo_key)
    if hit is not None:
        return hit

    _load_stargate_graph()
    if not _stargate_graph:
        return frozenset()
    ball = _bfs_ball(_stargate_graph, origin_id, max_jumps, {ZARZAKH_ID})
    with _ball_memo_lock:
        if len(_ball_memo) >= _BALL_MEMO_MAX:
            _ball_memo.clear()
        _ball_memo[memo_key] = ball
    return ball


def get_system_info(system_id: int) -> dict | None:
    """Get system info including position from ESI. Persistently cached to disk."""
    global _cache_dirty
    key = str(system_id)
    with _cache_lock:
        if key in _system_disk_cache:
            return _system_disk_cache[key]
    try:
        rate_limit("esi")
        resp = requests.get(
            f"{ESI_BASE}/universe/systems/{system_id}/",
            headers=HEADERS, timeout=10
        )
        if resp.status_code in (420, 429):
            try:
                from rate_limiter import record_backoff
                raw_wait = (
                    resp.headers.get("X-ESI-Error-Limit-Reset")
                    if resp.status_code == 420
                    else resp.headers.get("Retry-After")
                )
                record_backoff("esi", status=resp.status_code, retry_after=raw_wait)
            except Exception:
                pass
            return None
        if resp.ok:
            data = resp.json()
            with _cache_lock:
                _system_disk_cache[key] = data
                _cache_dirty = True
            return data
    except Exception:
        # ESI unreachable/error — distinct from a valid "no such system".
        log.exception("get_system_info: ESI request failed for system %s", system_id)
    return None


def search_system(name: str) -> int | None:
    """Search for a system by name, return its ID. Persistently cached to disk."""
    global _cache_dirty
    local_id = system_coords.resolve_name(name)
    if local_id is not None:
        return local_id
    lower = name.lower()
    with _cache_lock:
        if lower in _system_name_cache:
            return _system_name_cache[lower]
        if lower in _system_name_negative:
            return None
    try:
        rate_limit("esi")
        resp = requests.post(
            f"{ESI_BASE}/universe/ids/",
            json=[name],
            headers={**HEADERS, "Content-Type": "application/json"},
            timeout=10,
        )
        if resp.ok:
            systems = resp.json().get("systems", [])
            result_id = None
            # Find exact match (case-insensitive)
            for s in systems:
                if s["name"].lower() == lower:
                    result_id = s["id"]
                    break
            if result_id is None and systems:
                result_id = systems[0]["id"]
            if result_id is not None:
                with _cache_lock:
                    _system_name_cache[lower] = result_id
                    _cache_dirty = True
                return result_id
            # resp.ok + no matching system == definitive "not a system".
            # Negative-cache in memory only (do NOT set _cache_dirty) so we
            # stop re-POSTing this token, without pinning the verdict to disk.
            with _cache_lock:
                if len(_system_name_negative) >= _NEGATIVE_CACHE_MAX:
                    _system_name_negative.clear()
                _system_name_negative.add(lower)
            return None
    except Exception:
        # ESI unreachable/error — distinct from a valid "no such system".
        # Stays retryable: not negative-cached.
        log.exception("search_system: ESI request failed for name %r", name)
    return None


# -- Route cache <-> stargate graph fingerprint --------------------------------
# routes_cache.json keeps every route (and every "no route" []) forever, so a
# refreshed stargate graph (a new bundle after a CCP patch) must invalidate
# it. The cache carries the fingerprint of the graph its routes came from
# under _GRAPH_FP_KEY; a different (or absent) fingerprint drops every cached
# route, once per process, before the first lookup. The key never collides
# with a route key ("o:d[:conns]"), an older build never looks it up, and the
# fc_gui Ansiblex purge (keys with ':' and '|') never matches it.
_GRAPH_FP_KEY = "__graph__"
_route_graph_checked = False


def _graph_fingerprint(graph: dict[int, set[int]]) -> str | None:
    """'<systems>:<links>:<sha1 prefix>' of a stargate graph; None if empty."""
    if not graph:
        return None
    h = hashlib.sha1()
    n_dir = 0
    for sid in sorted(graph):
        nbrs = sorted(graph[sid])
        n_dir += len(nbrs)
        h.update(f"{sid}:{','.join(map(str, nbrs))};".encode("ascii"))
    return f"{len(graph)}:{n_dir // 2}:{h.hexdigest()[:12]}"


def _check_route_cache_graph() -> None:
    """Drop the cached routes when they came from a different stargate graph.

    Runs once per process (one bool test afterwards). It loads the graph
    itself, so it covers both the disk and the download branch of
    _load_stargate_graph and runs BEFORE any cache lookup. With no graph at
    all there is nothing to compare: the cache is left as it is."""
    global _route_graph_checked, _cache_dirty
    if _route_graph_checked:
        return
    _load_stargate_graph()                  # outside _cache_lock: may download
    fp = _graph_fingerprint(_stargate_graph)
    with _cache_lock:
        if _route_graph_checked:
            return
        _route_graph_checked = True
        if fp is None or _route_disk_cache.get(_GRAPH_FP_KEY) == fp:
            return
        dropped = sum(1 for k in _route_disk_cache if k != _GRAPH_FP_KEY)
        _route_disk_cache.clear()           # in place: fc_gui holds this dict
        _route_disk_cache[_GRAPH_FP_KEY] = fp
        _cache_dirty = True
    log.info("Stargate graph changed (%s); dropped %d cached routes", fp, dropped)


def get_stargate_route(origin_id: int, destination_id: int,
                       preference: str = "shortest",
                       connections: list[str] | None = None) -> list[int] | None:
    """
    Get a stargate route between two systems using local BFS pathfinding.
    Excludes Zarzakh (ESI treats its gates as normal stargates but in-game
    autopilot does not route through Zarzakh).

    Uses a persistent disk cache, valid for one stargate graph: the cache is
    dropped once when the loaded graph's fingerprint differs from the one it
    was built with (_check_route_cache_graph).

    connections: optional list of Ansiblex pairs as "id1|id2" strings.
                 These are added as extra edges in the BFS graph.
    """
    global _cache_dirty
    _check_route_cache_graph()
    # Include connections in cache key so Ansiblex routes cache separately
    conn_suffix = ""
    if connections:
        conn_suffix = ":" + ",".join(sorted(connections))
    cache_key = f"{origin_id}:{destination_id}{conn_suffix}"

    # Check disk cache first
    with _cache_lock:
        if cache_key in _route_disk_cache:
            val = _route_disk_cache[cache_key]
            return val if val else None

    # Local BFS (primary method — accurate, no Zarzakh)
    route = _bfs_route(origin_id, destination_id,
                       exclude={ZARZAKH_ID},
                       extra_connections=connections)

    if route:
        with _cache_lock:
            _route_disk_cache[cache_key] = route
            _cache_dirty = True
        return route

    # Cache negative result
    with _cache_lock:
        _route_disk_cache[cache_key] = []
        _cache_dirty = True
    return None


def calculate_ly_distance(system_a_id: int, system_b_id: int) -> float | None:
    """Light-year distance between two systems. Uses the local coordinate table
    when available; falls back to ESI get_system_info for systems not in it."""
    pos_a = system_coords.get_position(system_a_id)
    if pos_a is None:
        info_a = get_system_info(system_a_id)
        pos_a = info_a.get("position") if info_a else None
    pos_b = system_coords.get_position(system_b_id)
    if pos_b is None:
        info_b = get_system_info(system_b_id)
        pos_b = info_b.get("position") if info_b else None
    if not pos_a or not pos_b:
        return None

    dx = pos_a["x"] - pos_b["x"]
    dy = pos_a["y"] - pos_b["y"]
    dz = pos_a["z"] - pos_b["z"]
    distance_m = math.sqrt(dx * dx + dy * dy + dz * dz)
    return distance_m / LY_IN_METERS


def is_in_jump_range(origin_id: int, destination_id: int, range_ly: float) -> tuple[bool, float | None]:
    """
    Check if destination is within jump drive range of origin.
    Returns (in_range, distance_ly).
    """
    dist = calculate_ly_distance(origin_id, destination_id)
    if dist is None:
        return False, None
    return dist <= range_ly, round(dist, 2)


class JumpRangeChecker:
    """
    Checks jump range between systems for capital ships.
    Also provides stargate route calculation.
    """

    # Base jump ranges in LY (at JDC 5) — each value is the hull base × 2.0.
    SHIP_RANGES = {
        "Dreadnought": 7.0,
        "Lancer Dreadnought": 8.0,
        "Carrier": 7.0,
        "Command Carrier": 7.5,
        "Force Auxiliary": 7.0,
        "Supercarrier": 6.0,
        "Titan": 6.0,
        "Black Ops": 8.0,
        "Jump Freighter": 10.0,
        "Rorqual": 10.0,
    }

    def __init__(self, ship_type: str = "Dreadnought", jdc_level: int = 5,
                 custom_ranges: dict | None = None):
        self.ship_type = ship_type
        self.jdc_level = jdc_level
        # Own a per-instance copy so custom_ranges never mutates the shared
        # class dict (which would bleed user-edited ranges into every later
        # checker, including the no-custom threshold checkers).
        if custom_ranges:
            self.SHIP_RANGES = {**JumpRangeChecker.SHIP_RANGES, **custom_ranges}
        else:
            self.SHIP_RANGES = dict(JumpRangeChecker.SHIP_RANGES)

    @property
    def jump_range(self) -> float:
        base = self.SHIP_RANGES.get(self.ship_type, 7.0)
        # JDC adds 20% of the hull base per level; the dict value is the JDC-5
        # range (hull base × 2.0), so range(L) = base_jdc5 * (1 + 0.20*L) / 2.0.
        return base * (1 + 0.20 * self.jdc_level) / 2.0

    def check_range(self, origin: str, destination: str,
                    connections: list[str] | None = None,
                    include_route: bool = True) -> dict:
        """
        Check if destination is in jump range of origin.
        Accepts system names.
        Returns dict with results.
        """
        origin_id = search_system(origin)
        dest_id = search_system(destination)

        if not origin_id:
            return {"error": f"System not found: {origin}"}
        if not dest_id:
            return {"error": f"System not found: {destination}"}

        in_range, distance = is_in_jump_range(origin_id, dest_id, self.jump_range)

        result = {
            "origin": origin,
            "destination": destination,
            "origin_id": origin_id,
            "destination_id": dest_id,
            "distance_ly": distance,
            "jump_range_ly": round(self.jump_range, 2),
            "ship_type": self.ship_type,
            "in_range": in_range,
        }

        result["legal_destination"] = system_coords.is_legal_jump_destination(dest_id)
        result["reachable"] = bool(in_range and result["legal_destination"])

        if include_route:
            route = get_stargate_route(origin_id, dest_id, connections=connections)
            result["gate_jumps"] = len(route) - 1 if route else None
        else:
            result["gate_jumps"] = None

        return result

    def range_to_targets(self, origin_id: int, target_ids: list[int]) -> list[dict]:
        """Distance + in-range + legality from origin to each target id.
        Pure local when the coordinate table covers the systems. No BFS routing."""
        rng = self.jump_range
        rows: list[dict] = []
        for tid in target_ids:
            dist = calculate_ly_distance(origin_id, tid)
            rows.append({
                "system_id": tid,
                "distance_ly": round(dist, 2) if dist is not None else None,
                "in_range": dist is not None and dist <= rng,
                "legal_destination": system_coords.is_legal_jump_destination(tid),
            })
        return rows
