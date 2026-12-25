"""Pure fleet fit compliance comparison and aggregation (Step 5, spec part 7).

ZERO Tk, ZERO network, ZERO ``fit_parser`` imports — shared directly by both
FCTool and FCToolPilot.

Privacy invariant: ``compare_ship_to_doctrine()`` outputs ONLY doctrine version,
hull id/name, compliance status, missing doctrine module names, data age, and
matched fit name. Raw fitted module lists never leave the pilot's PC.
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter
from typing import Any, Callable

log = logging.getLogger(__name__)

_VP_CACHE: tuple[dict[int, int], frozenset[int]] | None = None
# AQ2: fit_models uses SLOT_MED = "med", while fit_compliance/hub protocol use "mid".
_SLOT_ALIASES: dict[str, str] = {
    "high": "high",
    "mid": "mid",
    "med": "mid",
    "middle": "mid",
    "low": "low",
    "rig": "rig",
    "subsystem": "subsystem",
}


def load_variation_parents(path: str | None = None) -> tuple[dict[int, int], frozenset[int]]:
    """Load CCP SDE ``variation_parents.json`` lazily (cached).

    Returns ``(child_to_parent, parent_ids)`` so base T1 items share the same
    ``vp:<parent_id>`` key as their T2/Compact/Enduring/Faction/Abyssal variants.
    """
    global _VP_CACHE
    if path is None and _VP_CACHE is not None:
        return _VP_CACHE
    candidates: list[str] = []
    if path:
        candidates.append(path)
    else:
        try:
            import app_path
            candidates.append(os.path.join(app_path.resource_dir(), "variation_parents.json"))
        except Exception:
            pass
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "variation_parents.json"))
    vp_map: dict[int, int] = {}
    for cand in candidates:
        if cand and os.path.isfile(cand):
            try:
                with open(cand, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                parents_raw = raw.get("parents") if isinstance(raw, dict) else None
                if isinstance(parents_raw, dict):
                    vp_map = {int(k): int(v) for k, v in parents_raw.items()}
                    break
            except Exception:
                continue
    parent_ids = frozenset(vp_map.values())
    if path is None:
        _VP_CACHE = (vp_map, parent_ids)
    return (vp_map, parent_ids)

SLOT_BUCKETS: tuple[str, ...] = ("high", "mid", "low", "rig", "subsystem")

ESI_FLAG_TO_SLOT: dict[str, str] = {
    **{f"HiSlot{i}": "high" for i in range(8)},
    **{f"MedSlot{i}": "mid" for i in range(8)},
    **{f"LoSlot{i}": "low" for i in range(8)},
    **{f"RigSlot{i}": "rig" for i in range(3)},
    **{f"SubSystemSlot{i}": "subsystem" for i in range(4)},
}

# Only fitted hardware counts; charges/ammo/scripts/drones/fighters/cargo/implants are ignored.
_HARDWARE_CATEGORIES = frozenset({"module", "subsystem"})

_FACTION_PREFIXES: tuple[str, ...] = (
    "imperial navy ",
    "federation navy ",
    "republic fleet ",
    "caldari navy ",
    "amarr navy ",
    "khanid navy ",
    "dark blood ",
    "true sansha ",
    "dread guristas ",
    "shadow serpentis ",
    "domination ",
    "syndicate ",
    "ore ",
    "sisters ",
    "abyssal ",
    "coreli ",
    "corelum ",
    "core ",
    "corpii ",
    "corpum ",
    "corpus ",
    "centii ",
    "centum ",
    "centus ",
    "gistii ",
    "gistum ",
    "gist ",
    "pithii ",
    "pithum ",
    "pith ",
    "a-type ",
    "b-type ",
    "c-type ",
    "x-type ",
    "estamel's ",
    "kaikka's ",
    "thon's ",
    "vepas' ",
    "brynn's ",
    "chelm's ",
    "selynne's ",
    "vizan's ",
    "mizuro's ",
    "raias' ",
    "ahremen's ",
    "draclira's ",
    "brokara's ",
    "tuvan's ",
    "cormack's ",
    "tobias' ",
    "gotan's ",
    "hakim's ",
    "setele's ",
    "tairei's ",
    "unit ",
    "prototype ",
    "experimental ",
    "limited ",
    "upgraded ",
    "initiated ",
    "eutectic ",
)
_ABYSSAL_PREFIX = "abyssal "
_ROMAN_SUFFIX_RE = re.compile(r"\s+(?:i|ii|iii|iv|v)$", re.IGNORECASE)
_META_WORDS_RE = re.compile(
    r"\b(?:compact|enduring|restrained|scoped|modal|monopropellant|catalyzed|upgraded|modified)\b",
    re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")

_UNKNOWN_ABYSSAL = "__unknown_abyssal__"
_MIN_CHECKED_FOR_LIGHT = 5
_MIN_FLEET_SHARE_FOR_LIGHT = 0.25
STALE_DATA_AMBER_S = 900.0  # 15 min


def normalize_module_name(name: str) -> str:
    """Strip faction/deadspace/officer/abyssal prefixes and Tech I/II suffixes."""
    s = _WS_RE.sub(" ", str(name or "").strip().lower())
    if not s:
        return ""
    changed = True
    while changed:
        changed = False
        for pfx in _FACTION_PREFIXES:
            if s.startswith(pfx):
                s = s[len(pfx) :].strip()
                changed = True
                break
    s = _META_WORDS_RE.sub(" ", s)
    s = _ROMAN_SUFFIX_RE.sub("", s).strip()
    return _WS_RE.sub(" ", s)


def is_abyssal_name(name: str) -> bool:
    return "abyssal" in str(name or "").strip().lower()


def module_family_key(
    type_id: int,
    name: str = "",
    *,
    catalog: Any = None,
    variation_parents: dict[int, int] | None = None,
) -> str | None:
    """Return a stable variation-family key so T2/T1/faction/known-abyssal match.

    Returns ``_UNKNOWN_ABYSSAL`` for an abyssal module whose base family cannot be
    determined offline, or ``None`` if neither name nor parent id is available.
    """
    tid = int(type_id or 0)
    if variation_parents is not None:
        vp_map = variation_parents
        vp_parents = frozenset(vp_map.values())
    else:
        vp_map, vp_parents = load_variation_parents()
    if tid > 0:
        if tid in vp_map:
            return f"vp:{int(vp_map[tid])}"
        if tid in vp_parents:
            return f"vp:{tid}"

    resolved_name = str(name or "").strip()
    gid: int | None = None
    if catalog is not None:
        if not resolved_name and hasattr(catalog, "resolve_name"):
            try:
                resolved_name = str(catalog.resolve_name(tid, offline=True) or "").strip()
            except TypeError:
                resolved_name = str(catalog.resolve_name(tid) or "").strip()
        if hasattr(catalog, "group_of"):
            try:
                gid = catalog.group_of(tid, offline=True)
            except TypeError:
                gid = catalog.group_of(tid)

    if not resolved_name:
        return f"tid:{tid}" if tid > 0 else None

    if is_abyssal_name(resolved_name):
        # All unambiguous abyssal modules are already mapped in variation_parents.json.
        # Any unmapped module with "abyssal" in its name (e.g. ambiguous armor plate sizes)
        # returns _UNKNOWN_ABYSSAL so we never falsely mark a ship wrong.
        return _UNKNOWN_ABYSSAL

    base = normalize_module_name(resolved_name)
    if not base:
        return f"tid:{tid}" if tid > 0 else None
    return f"g:{gid}:{base}" if gid is not None else f"n:{base}"


def extract_fitted_modules_from_assets(
    assets: list[dict[str, Any]] | None,
    ship_item_id: int,
    *,
    catalog: Any = None,
) -> dict[str, list[dict[str, Any]]]:
    """Filter ESI character assets to hardware modules fitted to ``ship_item_id``.

    Excludes loaded ammo/charges/scripts, drones, fighters, cargo, and implants.
    In space, ESI lists the modules whose ``location_id == ship_item_id`` even
    when the ship hull row itself is omitted.
    """
    out: dict[str, list[dict[str, Any]]] = {s: [] for s in SLOT_BUCKETS}
    sid = int(ship_item_id or 0)
    if not assets or sid <= 0:
        return out
    for item in assets:
        if not isinstance(item, dict):
            continue
        try:
            loc_id = int(item.get("location_id") or 0)
            tid = int(item.get("type_id") or 0)
        except (TypeError, ValueError):
            continue
        if loc_id != sid or tid <= 0:
            continue
        flag = str(item.get("location_flag") or "")
        slot = ESI_FLAG_TO_SLOT.get(flag)
        if slot is None:
            continue
        if catalog is not None and hasattr(catalog, "category_of"):
            try:
                cat = catalog.category_of(tid, offline=True)
            except TypeError:
                cat = catalog.category_of(tid)
            if cat is not None and cat not in _HARDWARE_CATEGORIES:
                continue
        qty = 1
        try:
            q_raw = item.get("quantity", 1)
            qty = max(1, int(q_raw)) if q_raw is not None else 1
        except (TypeError, ValueError):
            qty = 1
        name = ""
        if catalog is not None and hasattr(catalog, "resolve_name"):
            try:
                name = str(catalog.resolve_name(tid, offline=True) or "")
            except TypeError:
                name = str(catalog.resolve_name(tid) or "")
        for _ in range(qty):
            out[slot].append({"type_id": tid, "name": name})
    return out


def build_doctrine_payload(
    doctrine: Any,
    fits_by_id: dict[str, Any],
    *,
    catalog: Any = None,
    variation_parents: dict[int, int] | None = None,
    exemptions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Serialize an active doctrine and all its refits into a hub upload payload.

    Excludes ammo, charges, drones, fighters, and cargo.
    """
    hulls: dict[str, list[dict[str, Any]]] = {}
    seen_fit_ids: set[str] = set()
    for member in getattr(doctrine, "members", ()) or ():
        candidate_ids: list[str] = []
        active_id = str(getattr(member, "fit_id", "") or "")
        if active_id:
            candidate_ids.append(active_id)
        for rid in getattr(member, "refits", ()) or ():
            r_str = str(rid or "")
            if r_str and r_str not in candidate_ids:
                candidate_ids.append(r_str)
        for fid in candidate_ids:
            if fid in seen_fit_ids:
                continue
            fit = fits_by_id.get(fid)
            if fit is None:
                continue
            parsed = getattr(fit, "parsed", None)
            if parsed is None:
                continue
            hull_tid = int(getattr(fit, "hull_type_id", 0) or getattr(parsed, "ship_type_id", 0) or 0)
            if hull_tid <= 0:
                continue
            seen_fit_ids.add(fid)
            hull_name = str(getattr(fit, "hull_name", "") or getattr(parsed, "ship_name", "") or "")
            slot_counts: dict[str, Counter[tuple[int, str, str]]] = {s: Counter() for s in SLOT_BUCKETS}
            for mod in getattr(parsed, "modules", ()) or ():
                raw_sl = str(getattr(mod, "slot", "") or "").strip().lower()
                if raw_sl == "service":
                    continue
                sl = _SLOT_ALIASES.get(raw_sl)
                if sl is None:
                    log.warning("[fit_compliance] unknown slot %r on fit %s", raw_sl, fid)
                    continue
                mtid = int(getattr(mod, "type_id", 0) or 0)
                mname = str(getattr(mod, "name", "") or "")
                if not mname and catalog is not None and mtid > 0:
                    try:
                        mname = str(catalog.resolve_name(mtid, offline=True) or "")
                    except TypeError:
                        mname = str(catalog.resolve_name(mtid) or "")
                if not mname:
                    continue
                fam = module_family_key(mtid, mname, catalog=catalog, variation_parents=variation_parents) or f"tid:{mtid}"
                slot_counts[sl][(mtid, mname, fam)] += 1
            for sub_tid in getattr(parsed, "subsystems", ()) or ():
                stid = int(sub_tid or 0)
                if stid <= 0:
                    continue
                sname = ""
                if catalog is not None:
                    try:
                        sname = str(catalog.resolve_name(stid, offline=True) or "")
                    except TypeError:
                        sname = str(catalog.resolve_name(stid) or "")
                sname = sname or f"Subsystem {stid}"
                fam = module_family_key(stid, sname, catalog=catalog, variation_parents=variation_parents) or f"tid:{stid}"
                slot_counts["subsystem"][(stid, sname, fam)] += 1

            slots_out: dict[str, list[dict[str, Any]]] = {}
            for sl, ctr in slot_counts.items():
                if ctr:
                    slots_out[sl] = [
                        {"type_id": mtid, "name": mname, "count": int(cnt), "family": fam}
                        for (mtid, mname, fam), cnt in sorted(ctr.items(), key=lambda kv: kv[0][1].lower())
                    ]
            hulls.setdefault(str(hull_tid), []).append({
                "fit_id": fid,
                "fit_name": str(getattr(fit, "name", "") or hull_name),
                "hull_type_id": hull_tid,
                "hull_name": hull_name,
                "slots": slots_out,
            })

    return {
        "doctrine_name": str(getattr(doctrine, "name", "") or ""),
        "hulls": hulls,
        "exemptions": list(exemptions) if exemptions is not None else [],
    }


def compare_ship_to_doctrine(
    hull_type_id: int,
    hull_name: str,
    fitted_by_slot: dict[str, list[dict[str, Any] | int]],
    doctrine_payload: dict[str, Any] | None,
    *,
    catalog: Any = None,
    data_age_s: float = 0.0,
    variation_parents: dict[int, int] | None = None,
) -> dict[str, Any]:
    """Compare one ship's fitted hardware against all doctrine fits/refits for its hull.

    Returns ONLY privacy-safe status fields (never raw fitted modules).
    """
    tid = int(hull_type_id or 0)
    d_ver = int((doctrine_payload or {}).get("version", 0) or 0)
    age = max(0.0, min(86_400.0, float(data_age_s or 0.0)))
    hulls = (doctrine_payload or {}).get("hulls") or {}
    candidates = hulls.get(str(tid)) or []
    if not candidates:
        return {
            "doctrine_version": d_ver,
            "hull_type_id": tid,
            "hull_name": str(hull_name or ""),
            "status": "off_doctrine",
            "missing_modules": [],
            "data_age_s": round(age, 1),
            "matched_fit_name": "",
        }

    # AP1: Keep both type_id counts (exact match FIRST, even when unknown to catalog)
    # and variation-family Counters per slot bucket. Normalize "med" -> "mid" (AQ2).
    fitted_norm: dict[str, list[dict[str, Any] | int]] = {s: [] for s in SLOT_BUCKETS}
    for raw_k, vals in (fitted_by_slot or {}).items():
        nk = _SLOT_ALIASES.get(str(raw_k or "").strip().lower())
        if nk is not None and vals:
            fitted_norm[nk].extend(vals)
    fitted_tids: dict[str, Counter[int]] = {s: Counter() for s in SLOT_BUCKETS}
    fitted_entries: dict[str, list[tuple[int, str, str | None]]] = {s: [] for s in SLOT_BUCKETS}
    total_fitted = 0
    for sl in SLOT_BUCKETS:
        for entry in fitted_norm[sl]:
            if isinstance(entry, dict):
                mtid = int(entry.get("type_id", 0) or 0)
                mname = str(entry.get("name") or "")
            else:
                mtid = int(entry or 0)
                mname = ""
            if mtid <= 0 and not mname:
                continue
            total_fitted += 1
            if mtid > 0:
                fitted_tids[sl][mtid] += 1
            fam = module_family_key(mtid, mname, catalog=catalog, variation_parents=variation_parents)
            fitted_entries[sl].append((mtid, mname, fam))

    # AP2: Ship missing from ESI's stale asset list (0 fitted hardware modules total)
    # must report "unknown", NEVER "14 modules differ"!
    any_required = any(
        bool(mod_list)
        for fit_spec in candidates
        for mod_list in (fit_spec.get("slots") or {}).values()
    )
    if total_fitted == 0 and any_required:
        return {
            "doctrine_version": d_ver,
            "hull_type_id": tid,
            "hull_name": str(hull_name or ""),
            "status": "unknown",
            "unknown_reason": "ship_not_in_assets",
            "missing_modules": [],
            "data_age_s": round(age, 1),
            "matched_fit_name": "",
        }

    best_tuple: tuple[int, int, str, str, list[str]] | None = None
    for fit_spec in candidates:
        missing: list[str] = []
        unk_covered = 0
        raw_slots_spec = fit_spec.get("slots") or {}
        slots_spec: dict[str, list[dict[str, Any]]] = {s: [] for s in SLOT_BUCKETS}
        for raw_sk, sl_list in raw_slots_spec.items():
            nsk = _SLOT_ALIASES.get(str(raw_sk or "").strip().lower())
            if nsk is not None and sl_list:
                slots_spec[nsk].extend(sl_list)
        for sl in SLOT_BUCKETS:
            # Pass 1: consume exact type_id matches FIRST (works even for unknown type_ids!).
            avail_tids = Counter(fitted_tids[sl])
            unmatched_req: list[dict[str, Any]] = []
            for mod_spec in slots_spec.get(sl) or ():
                req_cnt = max(1, int(mod_spec.get("count", 1) or 1))
                req_tid = int(mod_spec.get("type_id", 0) or 0)
                exact = min(req_cnt, avail_tids.get(req_tid, 0)) if req_tid > 0 else 0
                if exact:
                    avail_tids[req_tid] -= exact
                rem = req_cnt - exact
                if rem > 0:
                    unmatched_req.append({**mod_spec, "_rem": rem})

            # Build remaining family counts from unconsumed fitted entries.
            rem_tids_left = Counter(avail_tids)
            avail_fams: Counter[str] = Counter()
            unk_left = 0
            for mtid, _mname, fam in fitted_entries[sl]:
                if mtid > 0:
                    if rem_tids_left.get(mtid, 0) > 0:
                        rem_tids_left[mtid] -= 1
                    else:
                        continue
                if fam == _UNKNOWN_ABYSSAL:
                    unk_left += 1
                elif fam is not None:
                    avail_fams[fam] += 1

            # Pass 2: match remaining requirements by variation family.
            slot_missing: list[str] = []
            for mod_spec in unmatched_req:
                req_cnt = int(mod_spec["_rem"])
                mname = str(mod_spec.get("name") or "")
                req_tid = int(mod_spec.get("type_id", 0) or 0)
                # Always prefer local variation_parents table over stale payload family field!
                fam = module_family_key(
                    req_tid,
                    mname,
                    catalog=catalog,
                    variation_parents=variation_parents,
                )
                matched = min(req_cnt, avail_fams.get(fam, 0)) if fam else 0
                if matched:
                    avail_fams[fam] -= matched
                shortfall = req_cnt - matched
                for _ in range(shortfall):
                    slot_missing.append(mname)
            if slot_missing and unk_left > 0:
                covered = min(len(slot_missing), unk_left)
                unk_covered += covered
                missing.extend(slot_missing)
            else:
                missing.extend(slot_missing)

        if not missing:
            status = "match"
            rank = (0, 0)
        elif unk_covered >= len(missing):
            status = "unknown"
            rank = (1, len(missing))
        else:
            status = "no_match"
            rank = (2, len(missing))

        cand = (rank[0], rank[1], status, str(fit_spec.get("fit_name") or ""), missing[:40])
        if best_tuple is None or (cand[0], cand[1]) < (best_tuple[0], best_tuple[1]):
            best_tuple = cand

    assert best_tuple is not None
    _r0, _r1, status, fit_name, missing_out = best_tuple
    out: dict[str, Any] = {
        "doctrine_version": d_ver,
        "hull_type_id": tid,
        "hull_name": str(hull_name or ""),
        "status": status,
        "missing_modules": missing_out if status == "no_match" else [],
        "data_age_s": round(age, 1),
        "matched_fit_name": fit_name,
    }
    if status == "unknown":
        out["unknown_reason"] = "unknown_module"
    return out


def compliance_light(checked: int, matching: int, doctrine_fleet_total: int) -> tuple[str, float | None]:
    """Return ``(light, pct)`` following exact spec part 7 thresholds.

    - ``grey``: fewer than 5 checked, or < 25% of doctrine ships in fleet checked.
    - ``green``: strictly > 90.0%.
    - ``yellow``: 70.0% <= pct <= 90.0%.
    - ``red``: strictly < 70.0%.
    """
    if checked < _MIN_CHECKED_FOR_LIGHT:
        pct = (matching / checked * 100.0) if checked > 0 else None
        return ("grey", pct)
    if doctrine_fleet_total > 0 and checked < (doctrine_fleet_total * _MIN_FLEET_SHARE_FOR_LIGHT):
        return ("grey", matching / checked * 100.0)
    pct = matching / checked * 100.0
    if pct > 90.0:
        return ("green", pct)
    if pct >= 70.0:
        return ("yellow", pct)
    return ("red", pct)


def aggregate_fleet_compliance(
    fit_checks: dict[str, dict[str, Any]] | None,
    roster_ships_by_pilot: dict[str, int] | None,
    doctrine_payload: dict[str, Any] | None,
    *,
    is_exempt_fn: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Aggregate pilot fit checks into fleet light, summary line, and mismatch list."""
    hulls = (doctrine_payload or {}).get("hulls") or {}
    doctrine_hulls = {int(k) for k in hulls.keys() if str(k).isdecimal()}
    d_ver = int((doctrine_payload or {}).get("version", 0) or 0)

    def _exempt(tid: int) -> bool:
        if is_exempt_fn is None or tid <= 0:
            return False
        try:
            return bool(is_exempt_fn(tid))
        except Exception:
            return False

    roster = roster_ships_by_pilot or {}
    roster_cf = {str(k).casefold(): int(v or 0) for k, v in roster.items()}
    doctrine_fleet_total = sum(
        1 for tid in roster_cf.values()
        if tid in doctrine_hulls and not _exempt(tid)
    )
    off_doctrine_count = sum(
        1 for tid in roster_cf.values()
        if tid > 0 and tid not in doctrine_hulls and not _exempt(tid)
    )

    checked = 0
    matching = 0
    oldest_age_s = 0.0
    mismatches: list[dict[str, Any]] = []
    seen_off_from_checks = 0

    for pk, rec in (fit_checks or {}).items():
        if not isinstance(rec, dict):
            continue
        if d_ver > 0 and int(rec.get("doctrine_version", 0) or 0) != d_ver:
            continue
        hull_tid = int(rec.get("hull_type_id", 0) or 0)
        # AP7: When a fleet roster is known, ignore pilots who left or swapped hull!
        if roster_cf:
            pk_cf = str(pk).casefold()
            if pk_cf not in roster_cf or roster_cf[pk_cf] != hull_tid:
                continue
        if _exempt(hull_tid):
            continue
        st = str(rec.get("status") or "")
        if st == "off_doctrine" or (hull_tid > 0 and hull_tid not in doctrine_hulls):
            seen_off_from_checks += 1
            continue
        if st == "unknown":
            continue
        age_s = max(0.0, float(rec.get("data_age_s", 0.0) or 0.0))
        if age_s > oldest_age_s:
            oldest_age_s = age_s
        checked += 1
        if st == "match":
            matching += 1
        elif st == "no_match":
            missing = list(rec.get("missing_modules") or ())
            mismatches.append({
                "pilot": str(rec.get("pilot") or pk),
                "hull_name": str(rec.get("hull_name") or f"Ship {hull_tid}"),
                "missing_modules": missing,
                "missing_count": len(missing),
                "data_age_s": age_s,
                "stale_amber": age_s > STALE_DATA_AMBER_S,
            })

    if not roster:
        off_doctrine_count = seen_off_from_checks
    mismatches.sort(key=lambda m: (m["missing_count"], m["pilot"].lower()))
    if not roster:
        # FCHUB-7: never show green when there is no fleet roster to verify coverage.
        pct = (matching / checked * 100.0) if checked > 0 else None
        light = "grey"
    else:
        light, pct = compliance_light(checked, matching, doctrine_fleet_total)
    total_label = max(doctrine_fleet_total, checked)
    oldest_min = int(round(oldest_age_s / 60.0))
    if light == "grey":
        pct_txt = f"{int(round(pct))}%" if pct is not None else "--"
        summary = f"FITS  \u25cf GREY  {pct_txt}  ({checked} of {total_label} checked)"
    else:
        pct_txt = f"{int(round(pct or 0.0))}%"
        word = light.upper()
        summary = (
            f"FITS  \u25cf {word}  {pct_txt}  {matching} of {checked} match"
            f"  ({checked} of {total_label} checked, oldest {oldest_min} min)"
        )
    if off_doctrine_count:
        summary += f"  · {off_doctrine_count} not in doctrine"
    if checked > 0:
        short_summary = f"FITS \u25cf {int(round(pct or 0.0))}%  {matching}/{checked}"
    else:
        short_summary = f"FITS \u25cf --  0/{total_label}"

    return {
        "light": light,
        "pct": pct,
        "checked": checked,
        "matching": matching,
        "doctrine_fleet_total": doctrine_fleet_total,
        "off_doctrine_count": off_doctrine_count,
        "oldest_age_s": oldest_age_s,
        "mismatches": mismatches,
        "summary": summary,
        "short_summary": short_summary,
    }


def format_pilot_self_status(result: dict[str, Any] | None) -> str:
    """Format the pilot's own fit compliance status line."""
    if not isinstance(result, dict):
        return ""
    hull = str(result.get("hull_name") or "Ship")
    st = str(result.get("status") or "")
    if st == "match":
        return f"Your {hull}: matches doctrine"
    if st == "off_doctrine":
        return f"Your {hull}: not in active doctrine"
    if st == "unknown":
        if result.get("unknown_reason") == "ship_not_in_assets":
            return f"Your {hull}: not checked yet, EVE's data can be up to an hour old"
        return f"Your {hull}: could not verify (unknown module)"
    if st == "no_match":
        missing = list(result.get("missing_modules") or ())
        n = len(missing)
        word = "module differs" if n == 1 else "modules differ"
        detail = ", ".join(missing[:4])
        if n > 4:
            detail += f" (+{n - 4} more)"
        return f"Your {hull}: {n} {word}: {detail}" if detail else f"Your {hull}: {n} {word}"
    return ""
