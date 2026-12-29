"""Wiring for Co-FC fleet view (Part A2).

Keeps ``fc_gui.py`` and ``hub_wiring.py`` thin by isolating:
- FC-side optional fleet-view payload collection (UI thread) and
  wings/settings ESI reads (worker thread, only while a Co-FC is connected,
  settings rate-limited to 60 s and re-sent on every sync).
- Co-FC-side snapshot handling, coalesced ``GET /fleet-view`` and
  ``GET /doctrine-fits`` fetches, worker-thread bulk name resolution
  (offline-first system/region lookup + ``/universe/names/`` + negative cache
  for unresolved IDs so the Tk thread never freezes), mirror apply/clear, and
  banner age/staleness updates.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Callable

import fleet_mirror
import hub_client
import hub_protocol
import system_cache
import system_coords
import ui_theme
import zkill_monitor

log = logging.getLogger(__name__)

SETTINGS_REFRESH_INTERVAL_S = 60.0
AGE_TICK_MS = 5000
_UNIVERSE_NAMES_CHUNK = 1000

_LOSS_LEVEL_COLORS: dict[str, str] = {
    "dim": ui_theme.FG_DIM,
    "green": ui_theme.FG_GREEN,
    "yellow": ui_theme.FG_YELLOW,
    "orange": ui_theme.FG_ORANGE,
    "red": ui_theme.FG_RED,
}

_FRESHNESS_COLORS: dict[str, str] = {
    "fresh": ui_theme.FG_DIM,
    "stale": ui_theme.FG_YELLOW,
    "old": ui_theme.FG_ORANGE,
}


def init_state(host: Any) -> None:
    """Initialize A2 fleet-view state attributes on an ``FCToolGUI`` host."""
    host._fleet_view_client_id = uuid.uuid4().hex[:24]
    host._fleet_view_source = ""  # "", "own", or "mirror"
    host._fleet_view_mirrored = None
    host._mirrored_fleet_guidance = None
    host._fleet_view_last_key = ("", 0)
    host._fleet_view_fetch_inflight = False
    host._fleet_view_fetch_pending = False
    host._fleet_view_pending_room_id = ""
    host._fleet_view_fetched_mono = 0.0
    host._fleet_view_base_age_s = None
    host._fleet_view_doc_fits_ver = 0
    host._fleet_view_doc_fits_inflight = False
    host._fleet_view_age_after_id = None
    host._fv_cache_lock = threading.Lock()
    host._fv_cached_wings_fid = None
    host._fv_cached_wings = None
    host._fv_cached_settings_fid = None
    host._fv_cached_settings = None
    host._fv_settings_fetched_mono = 0.0


def reset_fc_cache(host: Any) -> None:
    """Clear FC-side cached wings and fleet settings (e.g. room closed/left)."""
    lock = getattr(host, "_fv_cache_lock", None)
    if lock is not None:
        with lock:
            host._fv_cached_wings_fid = None
            host._fv_cached_wings = None
            host._fv_cached_settings_fid = None
            host._fv_cached_settings = None
            host._fv_settings_fetched_mono = 0.0
    else:
        host._fv_cached_wings_fid = None
        host._fv_cached_wings = None
        host._fv_cached_settings_fid = None
        host._fv_cached_settings = None
        host._fv_settings_fetched_mono = 0.0


def has_own_boss_fleet(host: Any) -> bool:
    """True if this client is boss of its own fleet (own fleet wins over mirror)."""
    if bool(getattr(host, "_last_polled_fleet_is_boss", False)) and bool(
        getattr(host, "_last_polled_fleet_id", None)
    ):
        return True
    if getattr(host, "_hub_pending_own_fleet", None) is not None:
        return True
    return False


def make_system_name_fn() -> Callable[[int], str | None]:
    """Offline-first system lookup: bundled coords, then permanent zKill cache."""
    def _lookup(system_id: int) -> str | None:
        try:
            sid = int(system_id)
        except (TypeError, ValueError):
            return None
        if sid <= 0:
            return None
        name = system_coords.get_name(sid)
        if name:
            return name
        cached = zkill_monitor._name_cache.get(("solar_system", sid))
        if isinstance(cached, str) and cached and cached != str(sid):
            return cached
        return None

    return _lookup


def make_region_name_fn(
    system_name_fn: Callable[[int], str | None],
) -> Callable[[int], str | None]:
    """Offline region lookup backed by ``system_cache.get_region_map()``."""
    try:
        region_map = system_cache.get_region_map()
    except Exception:
        region_map = {}

    def _lookup(system_id: int) -> str | None:
        return region_map.get(str(system_id), "")

    return _lookup


def _is_unresolved_text(raw_name: Any, entity_id: int) -> bool:
    if not isinstance(raw_name, str):
        return True
    cleaned = raw_name.strip()
    return not cleaned or cleaned == str(entity_id)


def make_offline_is_tackle_fn(type_catalog: Any = None) -> Callable[[int], bool]:
    """Pure offline tackle predicate (zero HTTP calls on unknown hulls)."""
    import ship_classes

    def _lookup(type_id: int) -> bool:
        try:
            tid = int(type_id)
        except (TypeError, ValueError):
            return False
        if tid <= 0:
            return False
        if tid in ship_classes.INTERDICTORS or tid in ship_classes.LOGISTICS_FRIGATES:
            return False
        gid: int | None = None
        if type_catalog is not None:
            try:
                raw_gid = type_catalog.group_of(tid, offline=True)
                if isinstance(raw_gid, int) and not isinstance(raw_gid, bool):
                    gid = raw_gid
            except Exception:
                gid = None
        if gid is None:
            cached = ship_classes._group_cache.get(tid)
            if isinstance(cached, int) and not isinstance(cached, bool):
                gid = cached
        if gid is None:
            return False
        if gid in (
            ship_classes.GROUP_INTERDICTORS,
            ship_classes.GROUP_COMMAND_DESTROYERS,
            ship_classes.GROUP_LOGISTICS_FRIGATES,
        ):
            return False
        return gid in ship_classes.TACKLE_GROUP_IDS

    return _lookup


def prime_and_resolve_view_names_worker(
    raw_view: Any,
    *,
    type_catalog: Any = None,
    esi_post_fn: Callable[[str, Any], Any] | None = None,
) -> fleet_mirror.MirroredFleetView:
    """Resolve missing/numeric IDs off the Tk thread, parse, and prime caches.

    Order:
    1. Resolve unknown ship types offline via ``type_catalog.name_of(tid, offline=True)``.
    2. Bulk-resolve remaining unknown character/type/J-space system IDs via one
       chunked ``POST /universe/names/`` call (errors swallowed cleanly).
    3. Parse ``raw_view`` with offline system/region lookups + ``is_tackle``.
    4. Prime valid names from the view into ``zkill_monitor._name_cache`` (G4:
       never overwrites cached names with numeric IDs).
    5. Neg-cache any IDs still absent from ``_name_cache`` so the Tk thread
       renders immediately with zero HTTP lookups.
    """
    raw_members = raw_view.get("members") if isinstance(raw_view, dict) else None
    unknown_chars: set[int] = set()
    unknown_types: set[int] = set()
    unknown_systems: set[int] = set()
    type_primes: list[tuple[str, int, str]] = []

    if isinstance(raw_members, (list, tuple)):
        for m in raw_members:
            if not isinstance(m, dict):
                continue
            cid = m.get("character_id")
            if isinstance(cid, int) and not isinstance(cid, bool) and cid > 0:
                if _is_unresolved_text(m.get("name"), cid) and not zkill_monitor.is_name_known(
                    cid, "character"
                ):
                    unknown_chars.add(cid)
            tid = m.get("ship_type_id")
            if isinstance(tid, int) and not isinstance(tid, bool) and tid > 0:
                if _is_unresolved_text(m.get("ship_name"), tid) and not zkill_monitor.is_name_known(
                    tid, "type"
                ):
                    resolved_type = ""
                    if type_catalog is not None:
                        try:
                            val = type_catalog.resolve_name(tid, offline=True)
                            if isinstance(val, str) and val.strip() and val.strip() != str(tid):
                                resolved_type = val.strip()
                        except Exception:
                            resolved_type = ""
                    if resolved_type:
                        type_primes.append(("type", tid, resolved_type))
                    else:
                        unknown_types.add(tid)
            sid = m.get("solar_system_id")
            if isinstance(sid, int) and not isinstance(sid, bool) and sid > 0:
                if not system_coords.get_name(sid) and not zkill_monitor.is_name_known(
                    sid, "solar_system"
                ):
                    unknown_systems.add(sid)

    if type_primes:
        zkill_monitor.prime_names(type_primes)

    bulk_ids = sorted(unknown_chars | unknown_types | unknown_systems)
    if bulk_ids:
        post_fn = esi_post_fn
        if post_fn is None:
            try:
                from esi_auth import ESIAuth

                post_fn = ESIAuth.esi_post_public
            except Exception:
                post_fn = None
        if post_fn is not None:
            resolved_rows: list[tuple[str, int, str]] = []
            for idx in range(0, len(bulk_ids), _UNIVERSE_NAMES_CHUNK):
                chunk = bulk_ids[idx : idx + _UNIVERSE_NAMES_CHUNK]
                try:
                    data = post_fn("/universe/names/", chunk)
                except Exception:
                    data = None
                if not isinstance(data, list):
                    continue
                for row in data:
                    if not isinstance(row, dict):
                        continue
                    cat = row.get("category")
                    eid = row.get("id")
                    nm = row.get("name")
                    if (
                        cat in ("character", "inventory_type", "solar_system")
                        and isinstance(eid, int)
                        and not isinstance(eid, bool)
                        and eid > 0
                        and isinstance(nm, str)
                        and nm.strip()
                        and nm.strip() != str(eid)
                    ):
                        mapped_cat = "type" if cat == "inventory_type" else cat
                        resolved_rows.append((mapped_cat, eid, nm.strip()))
            if resolved_rows:
                zkill_monitor.prime_names(resolved_rows)

    sys_name_fn = make_system_name_fn()
    reg_name_fn = make_region_name_fn(sys_name_fn)
    try:
        is_tackle_fn: Callable[[int], bool] | None = make_offline_is_tackle_fn(type_catalog)
    except Exception:
        is_tackle_fn = None

    view = fleet_mirror.parse_fleet_view(
        raw_view,
        system_name_fn=sys_name_fn,
        region_name_fn=reg_name_fn,
        is_tackle_fn=is_tackle_fn,
    )
    fleet_mirror.prime_view_names(view)
    import ship_classes
    group_cat = type_catalog
    if group_cat is None:
        try:
            group_cat = ship_classes._get_offline_type_catalog()
        except Exception:
            group_cat = None
    if group_cat is not None:
        for hull in view.ship_counts:           # the roles list asks this on the Tk thread
            try:
                gid = group_cat.group_of(hull, offline=True)
            except Exception:
                gid = None
            if isinstance(gid, int) and not isinstance(gid, bool):
                with ship_classes._group_cache_lock:
                    ship_classes._group_cache.setdefault(hull, gid)

    # Neg-cache any IDs still absent from _name_cache so Tk thread never hits HTTP.
    unresolved: list[tuple[str, int]] = []
    for m in view.members:
        cid = m.get("character_id") or 0
        if cid > 0 and not zkill_monitor.is_name_cached(cid, "character"):
            unresolved.append(("character", cid))
        tid = m.get("ship_type_id") or 0
        if tid > 0 and not zkill_monitor.is_name_cached(tid, "type"):
            unresolved.append(("type", tid))
        sid = m.get("solar_system_id")
        if sid and sid > 0 and not system_coords.get_name(sid) and not zkill_monitor.is_name_cached(
            sid, "solar_system"
        ):
            unresolved.append(("solar_system", sid))
    if unresolved:
        zkill_monitor.mark_names_unresolved(unresolved)

    return view


# ── FC-side payload builders ────────────────────────────────────────────────


def _serialize_losses(host: Any) -> dict[str, Any] | None:
    lt = getattr(host, "_loss_tracker", None)
    if lt is None:
        return None
    try:
        baseline = int(getattr(lt, "initial_size", 0) or 0)
        if baseline <= 0:
            return None
        deaths = int(getattr(lt, "deaths_count", 0) or 0)
        relevant = int(getattr(lt, "relevant_deaths_count", 0) or 0)
        pct = float(getattr(lt, "loss_percentage", 0.0) or 0.0)
        mode = str(getattr(lt, "mode", "main") or "main")[:24]
    except Exception:
        return None
    level = "green"
    if pct >= 50:
        level = "red"
    elif pct >= 25:
        level = "orange"
    elif pct >= 10:
        level = "yellow"
    text = ""
    lbl = getattr(host, "_loss_status_label", None)
    if lbl is not None:
        try:
            text = str(lbl.cget("text") or "")
        except Exception:
            text = ""
    if not text:
        mode_label = "Mainline Fleet" if mode == "main" else "Support Fleet"
        if mode == "main" and deaths > relevant:
            text = f"Losses: {relevant} / {baseline} ({pct:.1f}%) [{mode_label}] (+{deaths - relevant} tackle)"
        else:
            text = f"Losses: {relevant} / {baseline} ({pct:.1f}%) [{mode_label}]"
    pct = max(0.0, min(hub_protocol.MAX_FLEET_LOSS_PCT, pct))
    return {
        "deaths": max(0, min(100_000, deaths)),
        "relevant_deaths": max(0, min(100_000, relevant)),
        "baseline": max(0, min(100_000, baseline)),
        "pct": round(pct, 2),
        "mode": mode,
        "text": hub_protocol.sanitize_text(text, 200),
        "level": level,
    }


def _serialize_guidance(host: Any) -> dict[str, Any] | None:
    rep = getattr(host, "_fleet_guidance", None)
    if rep is None:
        return None
    roles_raw = getattr(rep, "roles", None)
    if not isinstance(roles_raw, dict):
        return None
    roles_out: list[dict[str, Any]] = []
    for tag, rr in list(roles_raw.items())[: hub_protocol.MAX_FLEET_GUIDANCE_ROLES]:
        clean_tag = hub_protocol.sanitize_text(str(tag or getattr(rr, "tag", "")), 32)
        if not clean_tag:
            continue
        status = str(getattr(rr, "status", "unknown") or "unknown").lower()
        if status not in fleet_mirror.GUIDANCE_STATUSES:
            status = "unknown"
        t_min = getattr(rr, "target_min", 0)
        t_max = getattr(rr, "target_max", None)
        cur = getattr(rr, "current", None)
        delta = getattr(rr, "delta", 0)
        roles_out.append(
            {
                "tag": clean_tag,
                "target_min": max(0, min(10_000, int(t_min or 0))),
                "target_max": max(0, min(10_000, int(t_max))) if t_max is not None else None,
                "current": max(0, min(10_000, int(cur))) if cur is not None else None,
                "status": status,
                "delta": max(-10_000, min(10_000, int(delta or 0))),
            }
        )
    return {
        "roles": roles_out,
        "links_suppressed": bool(getattr(rep, "links_suppressed", False)),
        "has_live_fleet": bool(getattr(rep, "has_live_fleet", True)),
        "excluded_from_pct": max(0, min(10_000, int(getattr(rep, "excluded_from_pct", 0) or 0))),
    }


def _serialize_doctrine_entry(doc: Any) -> dict[str, str] | None:
    if doc is None:
        return None
    did = hub_protocol.sanitize_text(str(getattr(doc, "id", "") or ""), 64)
    dname = hub_protocol.sanitize_text(
        str(getattr(doc, "name", "") or ""), hub_protocol.MAX_NAME_LEN
    )
    if not did or not dname:
        return None
    return {"id": did, "name": dname}


def collect_fc_sync_extras_ui(host: Any, fleet_id: int | None) -> dict[str, Any]:
    """Snapshot FC-side optional fleet-view fields on the Tk thread."""
    client_id = str(getattr(host, "_fleet_view_client_id", "") or "")
    if not client_id:
        client_id = uuid.uuid4().hex[:24]
        host._fleet_view_client_id = client_id

    doctrines: list[dict[str, str]] = []
    fittings = getattr(host, "fittings", None)
    if fittings is not None and callable(getattr(fittings, "list_doctrines", None)):
        try:
            for d in fittings.list_doctrines() or ():
                entry = _serialize_doctrine_entry(d)
                if entry is not None:
                    doctrines.append(entry)
                    if len(doctrines) >= hub_protocol.MAX_FLEET_DOCTRINES:
                        break
        except Exception:
            doctrines = []

    active_doc = None
    doc_getter = getattr(host, "_active_fleet_doctrine", None)
    if callable(doc_getter):
        try:
            active_doc = _serialize_doctrine_entry(doc_getter())
        except Exception:
            active_doc = None

    cfg = getattr(host, "config", None)
    hub_cfg = cfg.get("hub") if isinstance(cfg, dict) else None
    raw_controls = hub_cfg.get("fleet_controls") if isinstance(hub_cfg, dict) else None
    controls = hub_protocol.sanitize_fleet_controls(
        raw_controls if isinstance(raw_controls, dict) else {"mode": "keys", "paused": False}
    )
    controls["paused"] = bool(getattr(host, "_hub_fleet_controls_paused", False))

    snap = getattr(host, "_hub_latest_snapshot", None)
    connected_fcs = 0
    if isinstance(snap, dict):
        try:
            connected_fcs = int(snap.get("connected_fcs") or 0)
        except (TypeError, ValueError):
            connected_fcs = 0

    return {
        "client_id": client_id,
        "losses": _serialize_losses(host),
        "guidance": _serialize_guidance(host),
        "doctrines": doctrines,
        "active_doctrine": active_doc,
        "controls": controls,
        "has_cofc": connected_fcs > 1,
        "fleet_id": fleet_id,
    }


def _sanitize_wings(raw_wings: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw_wings, list):
        return None
    out: list[dict[str, Any]] = []
    for rw in raw_wings[: hub_protocol.MAX_FLEET_WINGS]:
        if not isinstance(rw, dict):
            continue
        wid = rw.get("id")
        if isinstance(wid, bool) or not isinstance(wid, int) or wid < 1:
            continue
        squads: list[dict[str, Any]] = []
        raw_sq = rw.get("squads")
        if isinstance(raw_sq, list):
            for rs in raw_sq[: hub_protocol.MAX_FLEET_SQUADS_PER_WING]:
                if not isinstance(rs, dict):
                    continue
                sid = rs.get("id")
                if isinstance(sid, bool) or not isinstance(sid, int) or sid < 1:
                    continue
                squads.append(
                    {
                        "id": sid,
                        "name": hub_protocol.sanitize_text(
                            str(rs.get("name") or ""), hub_protocol.MAX_NAME_LEN
                        ),
                    }
                )
        out.append(
            {
                "id": wid,
                "name": hub_protocol.sanitize_text(
                    str(rw.get("name") or ""), hub_protocol.MAX_NAME_LEN
                ),
                "squads": squads,
            }
        )
    return out


def _sanitize_settings(raw_settings: Any) -> dict[str, Any] | None:
    if not isinstance(raw_settings, dict):
        return None
    fm = raw_settings.get("is_free_move", False)
    motd_raw = raw_settings.get("motd", "")
    motd = hub_protocol.sanitize_text(
        str(motd_raw or ""), hub_protocol.MAX_FLEET_MOTD_LEN, allow_newline=True
    )
    return {"is_free_move": bool(fm) if isinstance(fm, bool) else False, "motd": motd}


def fetch_fc_esi_extras_worker(
    host: Any,
    boss_auth: Any,
    fleet_id: int | None,
    has_cofc: bool,
    *,
    now_mono: float | None = None,
) -> tuple[Any, Any]:
    """Fetch wings (every poll) and settings (60 s cap) ONLY while a Co-FC is connected.

    Always returns the last known cached wings/settings for ``fleet_id`` so two
    FCTools sharing one key never overwrite each other's MOTD with ``null``
    (Round 29 note). Returns ``(hub_client._UNSET, hub_client._UNSET)`` when
    nothing is cached for this fleet.
    """
    now = time.monotonic() if now_mono is None else float(now_mono)
    lock = getattr(host, "_fv_cache_lock", None)
    if lock is None:
        lock = threading.Lock()
        host._fv_cache_lock = lock

    with lock:
        if getattr(host, "_fv_cached_wings_fid", None) != fleet_id:
            host._fv_cached_wings_fid = fleet_id
            host._fv_cached_wings = None
        if getattr(host, "_fv_cached_settings_fid", None) != fleet_id:
            host._fv_cached_settings_fid = fleet_id
            host._fv_cached_settings = None
            host._fv_settings_fetched_mono = 0.0
        cached_wings = getattr(host, "_fv_cached_wings", None)
        cached_settings = getattr(host, "_fv_cached_settings", None)
        last_settings_at = float(getattr(host, "_fv_settings_fetched_mono", 0.0) or 0.0)

    if has_cofc and fleet_id and boss_auth is not None:
        is_auth = bool(getattr(boss_auth, "is_authenticated", False))
        if is_auth:
            # 1. Wings every poll (15 s cadence)
            try:
                import fleet_esi

                session = fleet_esi.AuthEsiSession(boss_auth)
                raw_wings = fleet_esi.get_wings(session, int(fleet_id))
                clean_wings = _sanitize_wings(raw_wings)
                if clean_wings is not None:
                    cached_wings = clean_wings
                    with lock:
                        if getattr(host, "_fv_cached_wings_fid", None) == fleet_id:
                            host._fv_cached_wings = clean_wings
            except Exception:
                log.debug("[fleet-view] wings fetch failed for fleet %s", fleet_id, exc_info=True)

            # 2. Settings at most once per 60 s (or first read)
            need_settings = (
                cached_settings is None
                or last_settings_at == 0.0
                or (now - last_settings_at) >= SETTINGS_REFRESH_INTERVAL_S
            )
            if need_settings and callable(getattr(boss_auth, "get_fleet", None)):
                try:
                    raw_fleet = boss_auth.get_fleet(int(fleet_id))
                    clean_settings = _sanitize_settings(raw_fleet)
                    if clean_settings is not None:
                        cached_settings = clean_settings
                        with lock:
                            if getattr(host, "_fv_cached_settings_fid", None) == fleet_id:
                                host._fv_cached_settings = clean_settings
                                host._fv_settings_fetched_mono = now
                except Exception:
                    log.debug(
                        "[fleet-view] fleet settings fetch failed for fleet %s",
                        fleet_id,
                        exc_info=True,
                    )

    wings_out = cached_wings if cached_wings is not None else hub_client._UNSET
    settings_out = cached_settings if cached_settings is not None else hub_client._UNSET
    return wings_out, settings_out


# ── Co-FC banner + age timer ────────────────────────────────────────────────


def _cancel_age_timer(host: Any) -> None:
    aid = getattr(host, "_fleet_view_age_after_id", None)
    host._fleet_view_age_after_id = None
    if aid is not None:
        root = getattr(host, "root", None)
        if root is not None:
            try:
                root.after_cancel(aid)
            except Exception:
                pass


def _update_banner_ui(host: Any, fc_character: str, age_s: float | None) -> None:
    lbl = getattr(host, "_fleet_mirror_banner_lbl", None)
    if lbl is None:
        return
    try:
        text = fleet_mirror.format_banner_text(fc_character, age_s)
        state = fleet_mirror.view_freshness_state(age_s)
        color = _FRESHNESS_COLORS.get(state, ui_theme.FG_DIM)
        lbl.configure(text=text, fg=color)
        if callable(getattr(lbl, "winfo_manager", None)) and not lbl.winfo_manager():
            lbl.pack(side="right", padx=(8, 2))
    except Exception:
        pass


def _hide_banner_ui(host: Any) -> None:
    lbl = getattr(host, "_fleet_mirror_banner_lbl", None)
    if lbl is None:
        return
    try:
        lbl.configure(text="")
        if callable(getattr(lbl, "winfo_manager", None)) and lbl.winfo_manager():
            lbl.pack_forget()
    except Exception:
        pass


def _current_mirror_age_s(host: Any) -> float | None:
    base = getattr(host, "_fleet_view_base_age_s", None)
    fetched = float(getattr(host, "_fleet_view_fetched_mono", 0.0) or 0.0)
    if base is None:
        return None
    if fetched <= 0.0:
        return float(base)
    return max(0.0, float(base) + (time.monotonic() - fetched))


def _schedule_age_tick(host: Any) -> None:
    if getattr(host, "_fleet_view_source", "") != "mirror":
        _cancel_age_timer(host)
        return
    if getattr(host, "_fleet_view_age_after_id", None) is not None:
        return
    root = getattr(host, "root", None)
    if root is None:
        return

    def _tick() -> None:
        host._fleet_view_age_after_id = None
        if getattr(host, "_fleet_view_source", "") != "mirror":
            return
        mv = getattr(host, "_fleet_view_mirrored", None)
        if mv is not None:
            _update_banner_ui(host, mv.fc_character, _current_mirror_age_s(host))
        _schedule_age_tick(host)

    try:
        host._fleet_view_age_after_id = root.after(AGE_TICK_MS, _tick)
    except Exception:
        host._fleet_view_age_after_id = None


# ── Co-FC snapshot / fetch / apply / clear ──────────────────────────────────


def _maybe_fetch_doctrine_fits(host: Any, snap: dict[str, Any], room_id: str) -> None:
    if host._hub_is_role_owner():
        return
    if not callable(getattr(host, "_post_ui", None)):
        return
    if "fit_check" not in (snap.get("features") or ()):
        return
    try:
        d_ver = int(snap.get("doctrine_fits_version", 0) or 0)
    except (TypeError, ValueError):
        d_ver = 0
    if d_ver <= 0:
        if getattr(host, "_fleet_view_doc_fits_ver", 0) != 0:
            host._fleet_view_doc_fits_ver = 0
            host._hub_doctrine_fits_payload = None
        return
    if d_ver == int(getattr(host, "_fleet_view_doc_fits_ver", 0) or 0):
        return
    if getattr(host, "_fleet_view_doc_fits_inflight", False):
        return

    tok = str(getattr(host, "_hub_room_token_override", "") or "")
    host._fleet_view_doc_fits_inflight = True

    def _apply(payload: dict[str, Any] | None, err: bool) -> None:
        host._fleet_view_doc_fits_inflight = False
        if not host._hub_matches_room(room_id):
            return
        if err:
            return
        host._fleet_view_doc_fits_ver = d_ver
        if isinstance(payload, dict) and payload.get("hulls"):
            host._hub_doctrine_fits_payload = {**payload, "version": d_ver}
        else:
            host._hub_doctrine_fits_payload = None
        latest = getattr(host, "_hub_latest_snapshot", None)
        if isinstance(latest, dict):
            host._hub_update_fit_compliance(latest)

    def _work() -> None:
        payload = None
        err = False
        try:
            payload = host._hub_client.get_doctrine_fits(room_id, token_override=tok)
        except Exception as exc:
            err = True
            log.debug("[fleet-view] doctrine-fits fetch failed: %s", exc)
        host._post_ui(_apply, payload, err)

    threading.Thread(target=_work, daemon=True, name="hub-doc-fits-get").start()


def _trigger_fleet_view_fetch(host: Any, room_id: str) -> None:
    if not callable(getattr(host, "_post_ui", None)):
        return
    if getattr(host, "_fleet_view_fetch_inflight", False):
        host._fleet_view_fetch_pending = True
        host._fleet_view_pending_room_id = room_id
        return
    host._fleet_view_fetch_inflight = True
    host._fleet_view_fetch_pending = False
    tok = str(getattr(host, "_hub_room_token_override", "") or "")
    cat = getattr(host, "type_catalog", None)

    def _finish(view: fleet_mirror.MirroredFleetView | None) -> None:
        host._fleet_view_fetch_inflight = False
        pending = bool(getattr(host, "_fleet_view_fetch_pending", False))
        pending_rid = str(getattr(host, "_fleet_view_pending_room_id", "") or "")
        host._fleet_view_fetch_pending = False
        host._fleet_view_pending_room_id = ""
        if view is not None and host._hub_matches_room(room_id):
            apply_mirrored_view(host, view, room_id)
        if pending and pending_rid and host._hub_matches_room(pending_rid):
            _trigger_fleet_view_fetch(host, pending_rid)

    def _work() -> None:
        view = None
        try:
            raw = host._hub_client.get_fleet_view(room_id, token_override=tok)
            view = prime_and_resolve_view_names_worker(raw, type_catalog=cat)
        except Exception as exc:
            log.debug("[fleet-view] fetch failed: %s", exc)
        host._post_ui(_finish, view)

    threading.Thread(target=_work, daemon=True, name="hub-fleet-view-get").start()


def on_snapshot(host: Any, snap: dict[str, Any], room_id: str) -> None:
    """Handle snapshot ``fleet_view`` summary and Co-FC ``doctrine_fits_version``."""
    if not isinstance(snap, dict) or not room_id:
        return
    if not host._hub_matches_room(room_id):
        return
    features = snap.get("features") or ()
    if "fleet_view" not in features:
        return

    _maybe_fetch_doctrine_fits(host, snap, room_id)

    if snap.get("fleet_ended") is True:
        clear_mirror(host, keep_own_display=has_own_boss_fleet(host))
        return

    fv = hub_protocol.sanitize_fleet_view_summary(snap.get("fleet_view"))
    if fv is None:
        return
    if fv["client_id"] and fv["client_id"] == getattr(host, "_fleet_view_client_id", ""):
        if getattr(host, "_fleet_view_source", "") == "mirror":
            clear_mirror(host)
        return          # my own list: never a mirror

    if has_own_boss_fleet(host):
        if getattr(host, "_fleet_view_source", "") == "mirror":
            clear_mirror(host)
        host._fleet_view_source = "own"
        _cancel_age_timer(host)
        _hide_banner_ui(host)
        return

    # Round 28 note: after a hub restart, rev==0 and age_s is None until the
    # FC's next poll arrives. Do NOT blank an active mirrored view.
    if fv["rev"] == 0 and fv["age_s"] is None:
        if getattr(host, "_fleet_view_source", "") == "mirror":
            mv = getattr(host, "_fleet_view_mirrored", None)
            if mv is not None:
                _update_banner_ui(host, mv.fc_character, _current_mirror_age_s(host))
                _schedule_age_tick(host)
        return

    # Refresh banner age from hub summary when already mirrored.
    if getattr(host, "_fleet_view_source", "") == "mirror":
        host._fleet_view_base_age_s = fv["age_s"]
        host._fleet_view_fetched_mono = time.monotonic()
        mv = getattr(host, "_fleet_view_mirrored", None)
        if mv is not None:
            _update_banner_ui(host, mv.fc_character, fv["age_s"])
            mv.controls = dict(fv["controls"])
            import fleet_controls_ui

            fleet_controls_ui.sync_mirrored_doctrine_combo(host)
            fleet_controls_ui.sync_motd_button(host)

    want_key = (fv["id"], fv["rev"])
    if want_key != getattr(host, "_fleet_view_last_key", ("", 0)):
        _trigger_fleet_view_fetch(host, room_id)


def apply_mirrored_view(
    host: Any,
    view: fleet_mirror.MirroredFleetView,
    room_id: str,
) -> None:
    """Feed a decoded ``MirroredFleetView`` into FCTool's own display methods (Tk thread).

    NEVER sets ``_last_polled_fleet_is_boss`` or ``_booster_is_boss`` to True,
    NEVER calls ``_hub_on_fleet_roster``, and NEVER writes ``_hub_last_enriched_members``.
    """
    if not host._hub_matches_room(room_id):
        return
    if has_own_boss_fleet(host):
        if getattr(host, "_fleet_view_source", "") == "mirror":
            clear_mirror(host)
        host._fleet_view_source = "own"
        _cancel_age_timer(host)
        _hide_banner_ui(host)
        return

    # Empty roster with rev > 0 means the fleet cleared out.
    if view.rev > 0 and view.total == 0:
        clear_mirror(host, keep_own_display=False)
        host._fleet_view_last_key = (view.view_id, view.rev)
        return

    was_mirror = getattr(host, "_fleet_view_source", "") == "mirror"
    host._fleet_view_source = "mirror"
    host._fleet_view_mirrored = view
    host._mirrored_fleet_guidance = view.guidance
    host._fleet_view_last_key = (view.view_id, view.rev)
    host._fleet_view_base_age_s = view.age_s
    host._fleet_view_fetched_mono = time.monotonic()
    pend_doc = getattr(host, "_mirrored_pending_doctrine", None)
    if isinstance(pend_doc, tuple) and len(pend_doc) >= 3 and (pend_doc[0], pend_doc[1]) != (view.view_id, view.rev):
        host._mirrored_pending_doctrine = None
    if not was_mirror:
        host._motd_fleet_id = None
        host._motd_is_boss = False
        ref_motd = getattr(host, "_motd_refresh_fleet_status", None)
        if callable(ref_motd):
            try:
                ref_motd()
            except Exception:
                pass

    host._update_fleet_composition(view.ship_counts, view.total)
    host._apply_fleet_locations(view.locations)
    host._update_specialized_roles(view.members, view.ship_counts, view.total)
    host._push_fleet_to_map(view.enriched)

    # Losses: mirror FC's line directly — never call _process_loss_tracking.
    if view.losses is not None and view.losses.text:
        color = _LOSS_LEVEL_COLORS.get(view.losses.level, ui_theme.FG_DIM)
        host._set_loss_status(view.losses.text, fg=color)
    else:
        host._set_loss_status("Losses: (waiting for fleet)", fg=ui_theme.FG_DIM)

    _update_banner_ui(host, view.fc_character, view.age_s)
    _schedule_age_tick(host)
    import fleet_controls_ui

    fleet_controls_ui.sync_mirrored_doctrine_combo(host)
    fleet_controls_ui.sync_motd_button(host)


def on_own_roster(host: Any) -> None:
    """The own boss fleet answered: it replaces a mirrored view (Tk thread)."""
    clear_mirror(host, keep_own_display=True)


def clear_mirror(host: Any, *, keep_own_display: bool = False) -> None:
    """Clear mirrored fleet state (and optionally wipe UI when no own fleet)."""
    _cancel_age_timer(host)
    was_mirror = getattr(host, "_fleet_view_source", "") == "mirror"
    host._fleet_view_mirrored = None
    host._mirrored_fleet_guidance = None
    host._fleet_view_last_key = ("", 0)
    host._fleet_view_base_age_s = None
    host._fleet_view_fetched_mono = 0.0
    host._relay_fleet_session = None
    host._relay_latest_mirror_view = None
    host._mirrored_pending_doctrine = None
    _hide_banner_ui(host)

    if keep_own_display:
        host._fleet_view_source = "own"
        if was_mirror:
            import fleet_controls_ui

            fleet_controls_ui.restore_own_doctrine_combo(host)
            fleet_controls_ui.sync_motd_button(host)
        return

    if was_mirror:
        host._fleet_view_source = ""
        import fleet_controls_ui

        fleet_controls_ui.restore_own_doctrine_combo(host)
        fleet_controls_ui.sync_motd_button(host)
        for fn_name, args in (
            ("_update_fleet_composition", ({}, 0)),
            ("_apply_fleet_locations", ({},)),
            ("_clear_fleet_snapshot", (False,)),
            ("_push_fleet_to_map", ([],)),
        ):
            fn = getattr(host, fn_name, None)
            if callable(fn):
                try:
                    fn(*args)
                except Exception:
                    log.debug("[fleet-view] clear %s failed", fn_name, exc_info=True)
        set_loss = getattr(host, "_set_loss_status", None)
        if callable(set_loss):
            try:
                set_loss("Losses: (waiting for fleet)", fg=ui_theme.FG_DIM)
            except Exception:
                pass


def shutdown(host: Any) -> None:
    """Cancel timers and clear FC cache cleanly on exit."""
    _cancel_age_timer(host)
    reset_fc_cache(host)
