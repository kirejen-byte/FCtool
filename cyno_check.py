"""
CynoCheck — a character's recent cyno LOSSES, and the group they fly with.

Given an EVE ``character_id``, look at the character's killboard over the past
6 months and report:

* every loss, in ANY hull, that had a Cynosural Field Generator (standard,
  covert or industrial) fitted in a high slot, counted per cyno type and per
  ship class;
* the group the pilot belongs to, or most likely flies with, with a label that
  says how good the evidence is.

It works WITHOUT login: zKillboard's REST API and the ESI calls used here are
public. All HTTP goes through a small injectable fetcher
(:class:`_HttpFetcher`) so tests can run fully offline.

Data sources
------------
* zKillboard losses: ``https://zkillboard.com/api/losses/characterID/{cid}/``
  and ``.../page/{n}/`` for n > 1 (TRAILING SLASH REQUIRED). Newest first, 200
  per page. Each entry is a FULL killmail in ESI's snake_case shape
  (``killmail_id``, ``killmail_time``, ``solar_system_id``, ``victim`` with
  ``items[]``, ``attackers``) plus ``zkb``, so no ESI killmail request is made.
  Only an entry without a ``victim`` falls back to
  ``{ESI_BASE}/killmails/{id}/{hash}/`` (immutable, cached forever).
* zKillboard kills: ``https://zkillboard.com/api/kills/characterID/{cid}/``,
  the newest 200 kills in the same shape, with the pilot among the
  ``attackers``.
* zKillboard "related" battle: ``https://zkillboard.com/api/related/{system_id}/{YYYYMMDDHH00}/``
  — the cluster of killmails around a fight (the ~1h battle report for a system
  at a given HOUR). zKill's related endpoint only accepts an HOUR-ALIGNED
  timestamp (``…HH00``); a non-aligned minute returns HTTP 500, so we floor the
  loss time to the hour (and, near hour boundaries, also try the previous hour).
  The response is a team-summary object, NOT a bare list of killmail stubs:
  ``{"summary": {"teamA": {...}, "teamB": {...}}}`` where each team carries a
  ``kills`` DICT keyed by killID. Each kill object holds the ``victim`` party and
  an ``involved`` list (ALL participants, the victim included with
  ``isVictim: true``) INLINE — camelCase fields (``characterID``,
  ``corporationID``, ``allianceID``, ``shipTypeID``) plus ``allianceName`` /
  ``corporationName``. Cached FOREVER (immutable history), keyed by
  ``(system_id, YYYYMMDDHH00)``.
* zKillboard character stats: ``https://zkillboard.com/api/stats/characterID/{cid}/``
  — an all-time aggregate of who the character most flies with. zKill's
  ``topLists`` is frequently empty in practice, so we fall back to the populated
  ``topAllTime`` section (confirmed via live API inspection).
* Public ESI affiliation: ``POST {ESI_BASE}/characters/affiliation/`` with
  ``[character_id]`` — the character's current corp/alliance.

Which group
-----------
The first rule that answers wins. ``association`` carries its ``label`` and
``basis``:

  0. ``member`` / ``membership`` — in an alliance now, or else at the latest
     cyno loss. No kills, battle or stats request is made.
  1. ``likely`` / ``kills`` — one group is at least half of the company on the
     pilot's own kills, over 2 or more fights' worth of votes.
  2. ``possible`` / ``kills`` — the same count with lower thresholds.
  3. ``possible`` / ``battles`` — who fought the pilot's killers in the battles
     around recent cyno losses.
  4. ``possible`` / ``stats`` — the all-time zKill stats aggregate.
  5. ``unknown``.

Rules 1 and 2 are :func:`company_from_kills`; the thresholds were measured on a
year of killmails, so do not tune them by feel. Killmails show who a pilot
FLIES WITH, not who they work for, and :func:`format_result_lines` says so.

A failed request never crashes the run: it marks the result partial and the
next rule gets its turn. Once zKillboard blocks us (403/429) the run makes no
further zKillboard request.

Caching
-------
``cyno_cache.json`` (in :func:`app_path.app_dir`, cloned from the StandingsCache
atomic-write pattern) stores the per-character analysis result + a timestamp +
:data:`RESULT_VERSION` (any other version reads as stale) and exposes
``is_stale(max_age_hours)``. Partial results are not cached. Killmails fetched
from ESI (immutable) are cached forever in the same file under ``"killmails"``;
inline killmails are not stored. "related" battle clusters (immutable history)
are cached forever under ``"related"``, keyed by ``<system_id>:<YYYYMMDDHH00>``
(the hour-floored battle key).
"""

from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
from fractions import Fraction

import requests

from app_io import atomic_write_json
from app_log import get_logger
from app_path import app_dir
from esi_constants import ESI_BASE, ESI_HEADERS_JSON as HEADERS
from rate_limiter import rate_limit
from ship_classes import (
    CYNO_MODULE_TYPES,
    cyno_loss_hull_class,
)

log = get_logger(__name__)

ZKILL_API = "https://zkillboard.com/api"

# zKillboard REST returns up to 200 mails per page (its real page size; a short
# page therefore means the last page).
# We stop at the first mail older than the cutoff, so the page bound only limits
# the worst case.
ZKILL_PAGE_SIZE = 200
MAX_LOSS_PAGES = 10  # safety bound: 10 * 200 = 2000 losses max

# Shape of the cached analysis result. Bump it whenever a field changes meaning:
# a cached result with any other version is stale and never rendered.
RESULT_VERSION = 2

LOOKBACK_DAYS = 182  # ~6 months

# Cache retention window for CynoCache's age-prune-on-load (OPTIMIZATION_REVIEW
# C1: 9.8 MB / 79 entries measured, "grows forever"). No analysis ever looks
# back further than LOOKBACK_DAYS, so a results/killmails/related entry older
# than this is guaranteed dead weight -- it will never be read again. 2x
# lookback is a safety margin (covers a CynoChecker built with a smaller custom
# lookback_days, and avoids pruning right at the exact edge of the window). All
# three caches hold immutable/idempotent data, so a wrongly-pruned entry is
# simply re-fetched next time it's needed -- pruning is never a correctness
# hazard, only a disk-size one.
_RETENTION_DAYS = 2 * LOOKBACK_DAYS  # ~364 days

# Battle-inferred association bound. We sample at most the MAX_BATTLES most
# recent qualifying cyno losses. Each battle is ONE related-endpoint fetch whose
# response already carries every kill's victim + attackers inline, so there is no
# per-killmail fan-out to bound — we scan all of a battle's kills in memory.
MAX_BATTLES = 8

# Own-kills rule (company_from_kills). Measured on a year of killmails
# (Dec 2025 - Dec 2026): keep the values and the counting order together.
FIGHT_BLOCK_S = 7200          # a fight = one system in one 2-hour block
LIKELY_MIN_VOTES = 2.0        # one vote per fight, split between its groups
LIKELY_MIN_SHARE = 0.50
POSSIBLE_MIN_VOTES = 0.4
POSSIBLE_MIN_SHARE = 0.40

# NPC (starter / faction) corporations: never a group.
NPC_CORP_IDS = range(1_000_000, 2_000_000)

# Class label of a cyno loss whose hull is unlisted or could not be resolved.
OTHER_HULL_LABEL = "Other"

# High-slot inventory flags (EVE SDE). A cyno generator only counts if it is
# actually FITTED in a high slot, not sitting in cargo/hold. HiSlot0..HiSlot7.
HIGH_SLOT_FLAGS = set(range(27, 35))  # 27..34 inclusive

# Module slot "flag" string variants seen on ESI killmails. ESI returns an int
# `flag`; we accept the int range above. (Some historic exports used strings
# like "HiSlot0"; we tolerate those defensively.)
_HIGH_SLOT_FLAG_NAMES = {f"HiSlot{i}" for i in range(8)}


def six_month_cutoff(now: datetime | None = None) -> datetime:
    """Return the timezone-aware UTC cutoff: now - ~6 months."""
    base = now or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    return base - timedelta(days=LOOKBACK_DAYS)


def _parse_km_time(value) -> datetime | None:
    """Parse an ESI killmail_time ISO-8601 string to an aware UTC datetime."""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _is_high_slot(flag) -> bool:
    """True if an item `flag` denotes a high (fitted) slot."""
    if isinstance(flag, bool):  # bool is a subclass of int — reject explicitly
        return False
    if isinstance(flag, int):
        return flag in HIGH_SLOT_FLAGS
    if isinstance(flag, str):
        return flag in _HIGH_SLOT_FLAG_NAMES
    return False


def _iter_items(items):
    """Yield every item dict in a victim.items[] list, recursing into nested
    container contents (`items` on a container module). Defensive against
    non-list/non-dict entries."""
    if not isinstance(items, list):
        return
    for it in items:
        if not isinstance(it, dict):
            continue
        yield it
        nested = it.get("items")
        if isinstance(nested, list):
            yield from _iter_items(nested)


def victim_cyno_types(items) -> list[str]:
    """The cyno types ("Standard", "Covert", "Industrial") fitted in a HIGH slot
    of victim.items[], sorted, each once.

    Recurses into nested container items. A cyno generator in cargo, a hold, or
    a low/med slot does NOT count — only a fitted one makes it a cyno ship.
    """
    found: set[str] = set()
    for it in _iter_items(items):
        type_id = it.get("item_type_id")
        if (isinstance(type_id, int) and type_id in CYNO_MODULE_TYPES
                and _is_high_slot(it.get("flag"))):
            found.add(CYNO_MODULE_TYPES[type_id])
    return sorted(found)


# ── who a pilot flies with (pure) ────────────────────────────────────────────

def _valid_id(value) -> int | None:
    """``value`` if it is a usable EVE id (a positive int), else None."""
    return value if type(value) is int and value > 0 else None


def _is_npc_corp(entity_id) -> bool:
    return entity_id in NPC_CORP_IDS


def _company_entity(party) -> tuple[int, str] | None:
    """``(id, kind)`` of a killmail party's group, or None.

    The alliance, else the PLAYER corporation. Only for real pilots
    (``character_id`` present); an NPC corp is not a group.
    """
    if not isinstance(party, dict) or not _valid_id(party.get("character_id")):
        return None
    alliance = _valid_id(party.get("alliance_id"))
    if alliance:
        return alliance, "alliance"
    corp = _valid_id(party.get("corporation_id"))
    if corp and not _is_npc_corp(corp):
        return corp, "corporation"
    return None


def _pilots_per_entity(attackers, kinds: dict[int, str],
                       skip_character=None) -> dict[int, int]:
    """Count the pilots of each group in one ``attackers`` list. Fills ``kinds``
    ({entity id: "alliance" | "corporation"}) on the way."""
    pilots: dict[int, set] = {}
    for party in attackers if isinstance(attackers, list) else ():
        entity = _company_entity(party)
        if entity is None or party["character_id"] == skip_character:
            continue
        pilots.setdefault(entity[0], set()).add(party["character_id"])
        kinds[entity[0]] = entity[1]
    return {eid: len(chars) for eid, chars in pilots.items()}


def _add_vote(votes: dict[int, Fraction], counts: dict[int, int]) -> None:
    """Add one vote to ``votes``, split in proportion to ``counts``. Fractions,
    so the sums and the threshold tests do not depend on order or rounding."""
    total = sum(counts.values())
    for eid, count in counts.items():
        votes[eid] = votes.get(eid, Fraction(0)) + Fraction(count, total)


def killer_votes(loss_killmails) -> dict[int, float]:
    """{entity id: votes} of the groups that killed the pilot: one vote per loss,
    split by the number of attackers per group."""
    votes: dict[int, Fraction] = {}
    for km in loss_killmails:
        if isinstance(km, dict):
            _add_vote(votes, _pilots_per_entity(km.get("attackers"), {}))
    return {eid: float(v) for eid, v in votes.items()}


def company_from_kills(kills, character_id: int, own_corps, cutoff: datetime,
                       killers: dict[int, float] | None = None) -> dict:
    """Count who ``character_id`` flies with on their own kills. Pure.

    ``kills`` are full killmails with the pilot among the ``attackers``. Only
    kills since ``cutoff`` made while the pilot was in no alliance count.

    1. A fight is one system in one :data:`FIGHT_BLOCK_S` block. Per kill, count
       the other pilots of each group; per fight, keep each group's MAXIMUM.
    2. A fight has one vote, split in proportion to those numbers.
    3. Only then drop the pilot's own corps: ``own_corps`` plus every corp on the
       pilot's own rows in ``kills``. Share = votes / the votes that remain.

    The top group (ties: an alliance first, then the lowest id) is ``"likely"``
    or ``"possible"`` by the module thresholds, but never when it has at least as
    many ``killers`` votes (:func:`killer_votes`) as company votes.

    Returns ``{"label": "likely" | "possible" | None, "id", "kind", "votes",
    "share", "fights", "all_votes"}``. ``fights`` is the number of distinct
    fights behind the share: those with a pilot of any group but the pilot's own
    corps. ``id`` and ``kind`` are None when there is no such fight.
    """
    own = {c for c in own_corps if c}
    kinds: dict[int, str] = {}
    fights: dict[tuple[int, int], dict[int, int]] = {}
    for kill in kills if isinstance(kills, list) else ():
        attackers = kill.get("attackers") if isinstance(kill, dict) else None
        if not isinstance(attackers, list):
            continue
        me = next((a for a in attackers if isinstance(a, dict)
                   and a.get("character_id") == character_id), None)
        if me is None:
            continue
        own_corp = _valid_id(me.get("corporation_id"))
        if own_corp:
            own.add(own_corp)
        when = _parse_km_time(kill.get("killmail_time"))
        system_id = _valid_id(kill.get("solar_system_id"))
        if (me.get("alliance_id") or when is None or when < cutoff
                or system_id is None):
            continue
        fight = fights.setdefault(
            (system_id, int(when.timestamp()) // FIGHT_BLOCK_S), {})
        for eid, n in _pilots_per_entity(attackers, kinds, character_id).items():
            fight[eid] = max(fight.get(eid, 0), n)

    votes: dict[int, Fraction] = {}
    for counts in fights.values():
        _add_vote(votes, counts)
    votes = {eid: v for eid, v in votes.items() if eid not in own}
    out = {"label": None, "id": None, "kind": None, "votes": 0.0, "share": 0.0,
           "fights": sum(1 for counts in fights.values() if counts.keys() - own),
           "all_votes": {eid: float(v) for eid, v in votes.items()}}
    if not votes:
        return out

    top = min(votes, key=lambda e: (-votes[e], kinds[e] != "alliance", e))
    top_votes = float(votes[top])
    share = float(votes[top] / sum(votes.values()))
    out.update(id=top, kind=kinds[top], votes=top_votes, share=share)
    if (killers or {}).get(top, 0.0) >= top_votes:
        return out
    if top_votes >= LIKELY_MIN_VOTES and share >= LIKELY_MIN_SHARE:
        out["label"] = "likely"
    elif top_votes >= POSSIBLE_MIN_VOTES and share >= POSSIBLE_MIN_SHARE:
        out["label"] = "possible"
    return out


# ── result text (pure) ───────────────────────────────────────────────────────

def _plural(n, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _losses_text(total: int) -> str:
    if not total:
        return "No cyno losses in the last 6 months"
    return f"{_plural(total, 'cyno loss', 'cyno losses')} in the last 6 months"


def _counts_text(counts: dict[str, int]) -> str:
    """``"Covert 8 · Industrial 4"``: highest count first, then by name."""
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return " · ".join(f"{name} {n}" for name, n in ranked)


def _group_lines(assoc: dict, partial: bool) -> list[str]:
    label, basis = assoc.get("label"), assoc.get("basis")
    if label not in ("member", "likely", "possible") or not assoc.get("name"):
        # A partial run may have missed the evidence: don't call it lacking.
        return ["Group: unknown" if partial
                else "Group: unknown, not enough evidence"]
    group = f"{assoc['name']} ({assoc.get('kind')})"
    if label == "member":
        if assoc.get("current"):
            return [f"Member of {group}"]
        now = ", in no alliance now" if assoc.get("current") is False else ""
        return [f"Was in {group} at the latest cyno loss{now}"]

    also = ""
    if basis == "kills":
        why = (f"{assoc['share']:.0%} of company over "
               f"{_plural(assoc['fights'], 'fight', 'fights')}")
    elif basis == "battles":
        why = (f"on the same side in {assoc['battle_count']} of "
               f"{_plural(assoc['sample_total'], 'battle', 'battles')}")
        also = " · ".join(f"{r['name']} {r['battle_count']}"
                          for r in assoc.get("runners_up") or [])
    else:
        why = "from zKillboard all-time stats"
    adverb = "Likely" if label == "likely" else "Possibly"
    lines = [f"{adverb} flies with {group}: {why}"]
    if also:
        lines.append(f"  also: {also}")
    lines.append("  Shows who they fly with, not who they work for.")
    return lines


def format_result_lines(name: str, result: dict) -> list[str]:
    """The text lines the GUI shows for an ``analyze_character`` result. Pure."""
    total = result.get("total") or 0
    partial = bool(result.get("partial"))
    lines = [name, "", _losses_text(total) + ("" if total else ".")]
    if result.get("cyno_types"):
        lines.append(f"  Cyno: {_counts_text(result['cyno_types'])}")
    if result.get("breakdown"):
        lines.append(f"  Ships: {_counts_text(result['breakdown'])}")
    lines += _group_lines(result.get("association") or {}, partial)
    if partial:
        lines.append(f"Note: {result.get('status')}")
    return lines


class _HttpFetcher:
    """Thin, injectable HTTP layer.

    All network access in CynoChecker routes through this object so tests can
    substitute a fake. Each method applies the correct rate-limit bucket and
    returns parsed JSON (or None on any failure). A shared ``requests.Session``
    is used for connection reuse; ``status`` of the last response is exposed so
    callers can back off on 403/429.
    """

    def __init__(self, session: requests.Session | None = None, timeout: float = 15.0):
        self._session = session or requests.Session()
        self._session.headers.update(HEADERS)
        self.timeout = timeout
        self.last_status: int | None = None
        # Set True once we see a 403/429 from zKill so the checker can stop hammering.
        self.zkill_blocked = False

    # -- low-level --------------------------------------------------------
    def _get(self, url: str, bucket: str, extra_headers: dict | None = None):
        try:
            rate_limit(bucket)
        except Exception as exc:
            if type(exc).__name__ == "RateLimitedError":
                self.last_status = 429
                return None
            raise
        try:
            resp = self._session.get(
                url, timeout=self.timeout, headers=extra_headers or None
            )
        except requests.RequestException as exc:
            print(f"[cyno_check] GET {url} failed: {exc}", file=sys.stderr)
            self.last_status = None
            return None
        self.last_status = resp.status_code
        if resp.status_code in (420, 429) and bucket == "esi":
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
        if resp.status_code in (403, 420, 429):
            if bucket == "zkill_api":
                self.zkill_blocked = True
            print(f"[cyno_check] GET {url} -> {resp.status_code} (backing off)",
                  file=sys.stderr)
            return None
        if not resp.ok:
            print(f"[cyno_check] GET {url} -> {resp.status_code}", file=sys.stderr)
            return None
        try:
            return resp.json()
        except ValueError:
            print(f"[cyno_check] GET {url} returned non-JSON body", file=sys.stderr)
            return None

    # -- zKillboard -------------------------------------------------------
    def _zkill_mails(self, url: str):
        """GET a zKill killmail list: a list, or None on failure (an answer that
        is not a list, such as an error object, is a failure too)."""
        # Accept gzip — zKill encourages compressed responses for the REST API.
        data = self._get(url, "zkill_api", extra_headers={"Accept-Encoding": "gzip"})
        return data if isinstance(data, list) else None

    def zkill_losses_page(self, character_id: int, page: int):
        """GET one page of a character's losses, newest first (full killmails),
        or None on failure. TRAILING SLASH is required by zKill's REST router."""
        url = f"{ZKILL_API}/losses/characterID/{character_id}/"
        if page > 1:
            url += f"page/{page}/"
        return self._zkill_mails(url)

    def zkill_kills(self, character_id: int):
        """GET a character's newest 200 kills (full killmails) or None on
        failure."""
        return self._zkill_mails(f"{ZKILL_API}/kills/characterID/{character_id}/")

    def zkill_stats(self, character_id: int):
        """GET zKillboard stats for a character: a dict, or None on failure.

        An answer that is not a dict means zKill holds nothing usable: ``{}``."""
        url = f"{ZKILL_API}/stats/characterID/{character_id}/"
        data = self._get(url, "zkill_api", extra_headers={"Accept-Encoding": "gzip"})
        if data is None:
            return None
        return data if isinstance(data, dict) else {}

    def zkill_related(self, solar_system_id: int, ts_hour: str):
        """GET the zKillboard "related" battle for a system at a given HOUR.

        ``ts_hour`` is the killmail time floored to the hour as ``YYYYMMDDHH00``
        (UTC). zKill's related endpoint returns HTTP 500 for any non-hour-aligned
        timestamp, so the caller MUST pass an ``…HH00`` value. Returns the parsed
        team-summary object (a dict ``{"summary": {"teamA": {...},
        "teamB": {...}}}``), or None on failure. TRAILING SLASH is required by
        zKill's REST router. The result is an immutable slice of history, so the
        caller caches it forever.
        """
        url = f"{ZKILL_API}/related/{solar_system_id}/{ts_hour}/"
        data = self._get(url, "zkill_api", extra_headers={"Accept-Encoding": "gzip"})
        if data is None:
            return None
        # zKill returns a team-summary dict; tolerate anything else by returning
        # it as-is and letting the parser degrade (it never crashes on odd shapes).
        return data

    # -- ESI (public) -----------------------------------------------------
    def esi_killmail(self, killmail_id: int, killmail_hash: str):
        """GET a public, immutable ESI killmail (dict) or None."""
        url = f"{ESI_BASE}/killmails/{killmail_id}/{killmail_hash}/"
        data = self._get(url, "esi")
        return data if isinstance(data, dict) else None

    def esi_affiliation(self, character_id: int):
        """POST public /characters/affiliation/ for one character.

        Returns the single affiliation dict ({character_id, corporation_id,
        alliance_id, ...}) or None. No auth required.
        """
        rate_limit("esi")
        url = f"{ESI_BASE}/characters/affiliation/"
        try:
            resp = self._session.post(
                url,
                json=[character_id],
                headers={"Content-Type": "application/json"},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            print(f"[cyno_check] affiliation POST failed: {exc}", file=sys.stderr)
            return None
        self.last_status = resp.status_code
        if not resp.ok:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return data[0]
        return None

    def esi_names(self, ids):
        """POST public /universe/names/ to resolve a list of ids to names.

        Returns a list of {id, name, category} dicts (possibly empty)."""
        ids = [i for i in ids if i]
        if not ids:
            return []
        rate_limit("esi")
        url = f"{ESI_BASE}/universe/names/"
        try:
            resp = self._session.post(
                url,
                json=ids,
                headers={"Content-Type": "application/json"},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            print(f"[cyno_check] names POST failed: {exc}", file=sys.stderr)
            return []
        self.last_status = resp.status_code
        if not resp.ok:
            return []
        try:
            data = resp.json()
        except ValueError:
            return []
        return data if isinstance(data, list) else []


class CynoCache:
    """Per-character CynoCheck result cache.

    Clones the StandingsCache atomic-write (tmp + os.replace) and is_stale()
    pattern. Stores:
      * ``results``  : {str(character_id): {"result": <analysis>, "fetched_at": iso,
                       "version": RESULT_VERSION}}
      * ``killmails``: {str(killmail_id): <esi killmail dict>}  (immutable, forever;
                       only losses zKill did not send inline)
      * ``related``  : {"<system_id>:<YYYYMMDDHH00>": <team-summary dict>}
                       (immutable battle history, forever; keyed by the
                       hour-floored battle timestamp)
    """

    def __init__(self, path: str):
        self.path = path
        self.results: dict[str, dict] = {}
        self.killmails: dict[str, dict] = {}
        self.related: dict[str, dict] = {}
        self._loaded = False

    def load(self) -> None:
        self._loaded = True
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            # A corrupt/unreadable cache is silently discarded (we just start with
            # empty caches). Log it so the discard isn't invisible.
            log.warning("cyno cache load failed; starting empty", exc_info=True)
            return
        if isinstance(data, dict):
            res = data.get("results")
            kms = data.get("killmails")
            rel = data.get("related")
            if isinstance(res, dict):
                self.results = res
            if isinstance(kms, dict):
                self.killmails = kms
            if isinstance(rel, dict):
                self.related = rel
        self._prune_aged_entries()

    def _prune_aged_entries(self) -> None:
        """Age-prune all three caches in memory (OPTIMIZATION_REVIEW C1).

        Runs once, right after the on-disk data is parsed and BEFORE first use,
        so both the in-memory dicts and the next natural save() shrink. This
        does NOT write the file itself -- forcing a save here would trade a
        startup read storm for a startup write storm; a pruned dict simply
        rides along on whatever save() the caller was already going to do
        (e.g. the end of a successful analyze_character()).

        An entry is dropped only when its embedded timestamp positively proves
        it is older than ``_RETENTION_DAYS``:
          * ``results``  values carry ``fetched_at`` (ISO-8601, see put_result);
          * ``killmails``values carry ``killmail_time`` (ESI ISO-8601);
          * ``related``  keys carry the hour-floored timestamp inline
            (``<system_id>:<YYYYMMDDHH00>``, see _related_key).
        A missing/unparseable timestamp is left ALONE -- pruning only ever
        removes what it can prove is stale, never guesses.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(days=_RETENTION_DAYS)
        pruned = 0

        for cid, entry in list(self.results.items()):
            fetched_at = None
            if isinstance(entry, dict):
                ts = entry.get("fetched_at")
                if isinstance(ts, str):
                    fetched_at = _parse_km_time(ts)
            if fetched_at is not None and fetched_at < cutoff:
                del self.results[cid]
                pruned += 1

        for kid, km in list(self.killmails.items()):
            kt = _parse_km_time(km.get("killmail_time")) if isinstance(km, dict) else None
            if kt is not None and kt < cutoff:
                del self.killmails[kid]
                pruned += 1

        for key in list(self.related.keys()):
            kt = self._related_key_time(key)
            if kt is not None and kt < cutoff:
                del self.related[key]
                pruned += 1

        if pruned:
            log.info("cyno cache: pruned %d aged entries (older than %d days)",
                      pruned, _RETENTION_DAYS)

    def save(self) -> None:
        payload = {
            "results": self.results,
            "killmails": self.killmails,
            "related": self.related,
        }
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        # The original hand-rolled tmp+os.replace used json.dump(payload, f) with
        # no indent kwarg (compact) and the default ensure_ascii=True. Preserve
        # both: indent=None keeps the file compact, ensure_ascii=True matches.
        atomic_write_json(self.path, payload, indent=None, ensure_ascii=True)

    # -- result cache -----------------------------------------------------
    def get_result(self, character_id: int):
        if not self._loaded:
            self.load()
        return self.results.get(str(character_id))

    def is_stale(self, character_id: int, max_age_hours: float = 2.0) -> bool:
        entry = self.get_result(character_id)
        if not isinstance(entry, dict) or entry.get("version") != RESULT_VERSION:
            return True  # missing, or written in another result shape
        ts = entry.get("fetched_at")
        fetched_at = _parse_km_time(ts) if isinstance(ts, str) else None
        if fetched_at is None:
            return True
        return (datetime.now(timezone.utc) - fetched_at) > timedelta(hours=max_age_hours)

    def put_result(self, character_id: int, result: dict) -> None:
        if not self._loaded:
            self.load()
        self.results[str(character_id)] = {
            "result": result,
            "version": RESULT_VERSION,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }

    # -- killmail cache (immutable) ---------------------------------------
    def get_killmail(self, killmail_id: int):
        if not self._loaded:
            self.load()
        return self.killmails.get(str(killmail_id))

    def put_killmail(self, killmail_id: int, killmail: dict) -> None:
        if not self._loaded:
            self.load()
        self.killmails[str(killmail_id)] = killmail

    # -- related-battle cache (immutable history) -------------------------
    @staticmethod
    def _related_key(system_id, ts_hour) -> str:
        return f"{system_id}:{ts_hour}"

    @staticmethod
    def _related_key_time(key: str) -> datetime | None:
        """Parse the hour-floored UTC timestamp embedded in a ``related`` cache
        key (``<system_id>:<YYYYMMDDHH00>``), or None if ``key`` doesn't match
        the expected shape. Used only by age-pruning; a malformed key is left
        alone rather than guessed at."""
        if not isinstance(key, str) or ":" not in key:
            return None
        _, _, ts_hour = key.rpartition(":")
        try:
            return datetime.strptime(ts_hour, "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            return None

    def get_related(self, system_id, ts_hour):
        if not self._loaded:
            self.load()
        return self.related.get(self._related_key(system_id, ts_hour))

    def put_related(self, system_id, ts_hour, battle) -> None:
        if not self._loaded:
            self.load()
        self.related[self._related_key(system_id, ts_hour)] = battle


def default_cache_path() -> str:
    return os.path.join(app_dir(), "cyno_cache.json")


class CynoChecker:
    """Analyze a character's recent cyno losses and who they fly with.

    Construct with optional ``fetcher`` (HTTP layer) and ``cache`` overrides for
    testing; both default to live implementations. The public entry point is
    :meth:`analyze_character`.
    """

    def __init__(self, fetcher: _HttpFetcher | None = None,
                 cache: CynoCache | None = None,
                 lookback_days: int = LOOKBACK_DAYS):
        self.fetcher = fetcher or _HttpFetcher()
        self.cache = cache if cache is not None else CynoCache(default_cache_path())
        self.lookback_days = lookback_days

    # -- public API -------------------------------------------------------
    def analyze_character(self, character_id: int, progress=None,
                          use_cache: bool = True,
                          max_age_hours: float = 2.0) -> dict:
        """Analyze ``character_id``'s cyno losses over the past ~6 months.

        Returns a result dict with fields:
          * ``total``       : int — number of cyno losses (any hull)
          * ``breakdown``   : dict[str, int] — losses per ship class
          * ``cyno_types``  : dict[str, int] — losses per cyno type ("Standard",
                              "Covert", "Industrial"); a loss with two types
                              counts once under each
          * ``latest``      : {"killmail_id", "url", "time"} | None — most recent
          * ``association`` : dict — the pilot's group. ``label`` is "member",
                              "likely", "possible" or "unknown"; the last is
                              exactly {"kind": "unknown", "label": "unknown"}.
                              The others carry name, id, kind ("alliance" /
                              "corporation") and ``basis``:
              - "membership": current — True (in it now), False (left it since
                the latest cyno loss) or None (could not be checked);
              - "kills": share (0..1), votes, fights (see company_from_kills);
              - "battles": battle_count of sample_total battles (count is the
                same number), runners_up — up to 2 of
                {name, id, kind, battle_count};
              - "stats": count, sample_total, battle_count None, runners_up []
          * ``losses``      : list[dict] — per-loss display rows (newest first)
          * ``partial``     : bool — some data was unavailable
          * ``status``      : str — human-readable status / partial-result note

        ``progress`` is an optional ``callable(str)`` for streaming status lines
        to a GUI. ``character_id`` invalid / falsy returns an empty result with a
        status. Never raises on network/parse errors — returns partial results.
        """
        def _emit(msg: str) -> None:
            if progress:
                try:
                    progress(msg)
                except Exception:
                    pass

        if not character_id or not isinstance(character_id, int) or character_id <= 0:
            return self._empty_result("invalid character_id")

        if use_cache and self.cache is not None:
            try:
                if not self.cache.is_stale(character_id, max_age_hours):
                    cached = self.cache.get_result(character_id)
                    if cached and isinstance(cached.get("result"), dict):
                        _emit("Using cached CynoCheck result")
                        return cached["result"]
            except Exception:
                pass  # cache problems must never block a live analysis

        cutoff = six_month_cutoff() if self.lookback_days == LOOKBACK_DAYS else (
            datetime.now(timezone.utc) - timedelta(days=self.lookback_days)
        )

        # A zKill block applies to the run that hit it, not to later checks on
        # this shared checker (the flag used to latch for the whole session).
        self.fetcher.zkill_blocked = False
        _emit(f"Scanning losses for character {character_id} ...")
        losses, loss_kms, partial = self._scan_losses(character_id, cutoff)
        if self.fetcher.zkill_blocked:
            _emit("zKillboard rate-limited; returning partial results")

        breakdown: dict[str, int] = {}
        cyno_types: dict[str, int] = {}
        for row in losses:
            breakdown[row["hull_class"]] = breakdown.get(row["hull_class"], 0) + 1
            for cyno in row["cyno_types"]:
                cyno_types[cyno] = cyno_types.get(cyno, 0) + 1

        latest = None
        if losses:
            latest = {k: losses[0][k] for k in ("killmail_id", "url", "time")}

        _emit("Resolving group ...")
        association, group_partial = self._find_group(
            character_id, losses, loss_kms, cutoff, _emit)
        partial = partial or group_partial

        result = {
            "total": len(losses),
            "breakdown": breakdown,
            "cyno_types": cyno_types,
            "latest": latest,
            "association": association,
            "losses": losses,
            "partial": partial,
            "status": self._build_status(len(losses), partial,
                                         association["label"] == "unknown"),
        }

        # Persist (best-effort; never fatal). Don't cache obviously-partial runs
        # so a transient outage doesn't get pinned for the whole TTL.
        if self.cache is not None and not partial:
            try:
                self.cache.put_result(character_id, result)
                self.cache.save()
            except Exception as exc:
                print(f"[cyno_check] cache save failed: {exc}", file=sys.stderr)

        _emit("Done")
        return result

    # -- losses -----------------------------------------------------------
    def _scan_losses(self, character_id, cutoff):
        """Scan the character's loss pages newest-first until older than cutoff.

        Returns ``(rows, killmails, partial)``: the qualifying display rows
        (newest first), their full killmails by id (in memory only: the group
        rules need the victim and attackers), and True if anything could not be
        fetched, so the count may be incomplete. Never raises.
        """
        rows: list[dict] = []
        killmails: dict[int, dict] = {}
        partial = False
        try:
            for page in range(1, MAX_LOSS_PAGES + 1):
                entries = self.fetcher.zkill_losses_page(character_id, page)
                if entries is None:
                    partial = True
                    break  # network/HTTP failure
                stop = False
                for entry in entries:
                    entry = entry if isinstance(entry, dict) else {}
                    km_id = _valid_id(entry.get("killmail_id"))
                    if not km_id or km_id in killmails:
                        continue  # unusable, or shifted here from the last page
                    zkb = entry.get("zkb")
                    km_hash = zkb.get("hash") if isinstance(zkb, dict) else None
                    killmail = entry
                    if not isinstance(entry.get("victim"), dict):
                        # Not a full killmail: fetch it from ESI instead.
                        if not km_hash:
                            continue
                        killmail = self._get_killmail(km_id, km_hash)
                        if killmail is None:
                            partial = True
                            continue
                    kt = _parse_km_time(killmail.get("killmail_time"))
                    if kt is not None and kt < cutoff:
                        stop = True  # newest-first: everything after is older
                        break
                    row = self._qualify(km_id, killmail)
                    if row is not None:
                        row["killmail_hash"] = km_hash
                        rows.append(row)
                        killmails[km_id] = killmail
                if stop or len(entries) < ZKILL_PAGE_SIZE:
                    break  # past the cutoff, or the last (short) page
        except Exception as exc:  # defensive: keep what was found so far
            print(f"[cyno_check] loss scan crashed: {exc}", file=sys.stderr)
            partial = True
        # Newest first; a loss without a usable time sorts last.
        oldest = datetime.min.replace(tzinfo=timezone.utc)
        rows.sort(key=lambda r: _parse_km_time(r["time"]) or oldest, reverse=True)
        return rows, killmails, partial

    def _qualify(self, killmail_id, killmail):
        """Return a per-loss row if a cyno generator was fitted in a high slot
        (including nested container contents), else None. The hull only decides
        the class label, never whether the loss counts."""
        victim = killmail.get("victim")
        if not isinstance(victim, dict):
            return None
        cyno_types = victim_cyno_types(victim.get("items"))
        if not cyno_types:
            return None
        ship_type_id = victim.get("ship_type_id")
        return {
            "killmail_id": killmail_id,
            "hull_class": cyno_loss_hull_class(ship_type_id) or OTHER_HULL_LABEL,
            "cyno_types": cyno_types,
            "ship_type_id": ship_type_id,
            "time": killmail.get("killmail_time"),
            "url": f"https://zkillboard.com/kill/{killmail_id}/",
            "solar_system_id": killmail.get("solar_system_id"),
        }

    # -- group ------------------------------------------------------------
    def _find_group(self, character_id, losses, loss_kms, cutoff, emit):
        """The pilot's group by the first rule that answers (see the module
        docstring). Returns ``(association, partial)``. Never raises."""
        # 0. Member: now, else at the latest cyno loss.
        try:
            affiliation = self.fetcher.esi_affiliation(character_id)
        except Exception as exc:
            print(f"[cyno_check] affiliation failed: {exc}", file=sys.stderr)
            affiliation = None
        checked = isinstance(affiliation, dict)
        partial = not checked
        affiliation = affiliation if checked else {}
        alliance_id = _valid_id(affiliation.get("alliance_id"))
        if alliance_id:
            return self._member(alliance_id, True), partial
        victims = [loss_kms[row["killmail_id"]]["victim"] for row in losses]
        alliance_id = _valid_id(victims[0].get("alliance_id")) if victims else None
        if alliance_id:
            return self._member(alliance_id, False if checked else None), partial

        own_corp = _valid_id(affiliation.get("corporation_id"))

        # 1 + 2. Likely / possible: the pilot's own kills.
        if self.fetcher.zkill_blocked:
            return self._unknown(), True
        emit("Reading kills ...")
        try:
            kills = self.fetcher.zkill_kills(character_id)
            if kills is None:
                partial = True
            else:
                own_corps = {own_corp, *(_valid_id(v.get("corporation_id"))
                                         for v in victims)}
                company = company_from_kills(kills, character_id, own_corps, cutoff,
                                             killer_votes(loss_kms.values()))
                if company["label"]:
                    return {
                        "name": self._resolve_name(company["id"]),
                        **{k: company[k] for k in
                           ("id", "kind", "label", "share", "fights", "votes")},
                        "basis": "kills",
                    }, partial
        except Exception as exc:
            print(f"[cyno_check] own-kills rule failed: {exc}", file=sys.stderr)
            partial = True

        # 3. Possible: the battles around recent cyno losses.
        if self.fetcher.zkill_blocked:
            return self._unknown(), True
        try:
            association, battle_partial = self._associate_from_battles(
                losses, loss_kms, {own_corp} - {None}, emit)
            partial = partial or battle_partial
        except Exception as exc:
            print(f"[cyno_check] battle association failed: {exc}", file=sys.stderr)
            association, partial = None, True
        if association is not None:
            return association, partial

        # 4. Possible: the all-time zKill stats aggregate.
        if self.fetcher.zkill_blocked:
            return self._unknown(), True
        try:
            stats = self.fetcher.zkill_stats(character_id)
            if stats is None:
                partial = True
            else:
                association = self._associate_from_stats(stats, own_corp)
        except Exception as exc:
            print(f"[cyno_check] stats association failed: {exc}", file=sys.stderr)
            partial = True
        return association or self._unknown(), partial

    def _member(self, alliance_id, current) -> dict:
        return {
            "name": self._resolve_name(alliance_id),
            "id": alliance_id,
            "kind": "alliance",
            "label": "member",
            "basis": "membership",
            "current": current,
        }

    @staticmethod
    def _unknown() -> dict:
        return {"kind": "unknown", "label": "unknown"}

    def _get_killmail(self, killmail_id, killmail_hash):
        """Fetch an ESI killmail with a forever-cache (immutable)."""
        if self.cache is not None:
            cached = self.cache.get_killmail(killmail_id)
            if cached is not None:
                return cached
        km = self.fetcher.esi_killmail(killmail_id, killmail_hash)
        if km is not None and self.cache is not None:
            try:
                self.cache.put_killmail(killmail_id, km)
            except Exception:
                pass
        return km

    # -- group: battle-inferred -------------------------------------------
    @staticmethod
    def _entity_of(party) -> int | None:
        """Reduce an ESI attacker/victim dict to its association entity id.

        Used for the pilot's OWN loss killmail (ESI-shaped, snake_case).
        Prefer alliance, else corporation. Returns None for NPCs (no
        ``character_id``) and faction-only / structure parties (no corp or
        alliance), so they never pollute the friendly/enemy tallies.
        """
        if not isinstance(party, dict):
            return None
        if not party.get("character_id"):
            return None  # NPC / structure / faction-only — not a real pilot
        return party.get("alliance_id") or party.get("corporation_id")

    @staticmethod
    def _entity_of_inline(party) -> int | None:
        """Reduce a zKill related-battle party to its association entity id.

        The related endpoint's inline ``victim``/``involved`` parties use
        **camelCase** keys (``characterID``, ``allianceID``, ``corporationID``)
        — NOT the snake_case of the ESI killmail format. Prefer alliance, else
        corporation. Returns None for NPCs/structures (no ``characterID``), so
        they never pollute the tallies.
        """
        if not isinstance(party, dict):
            return None
        if not party.get("characterID"):
            return None  # NPC / structure — not a real pilot
        return party.get("allianceID") or party.get("corporationID")

    @staticmethod
    def _iter_battle_kills(battle):
        """Yield each kill object from a zKill related team-summary response.

        The real shape is ``{"summary": {"teamA": {...}, "teamB": {...}}}`` where
        each team carries a ``kills`` DICT keyed by killID; each value is a kill
        object holding ``victim`` and ``involved`` (the full participant list,
        victim included with ``isVictim: true``) INLINE in camelCase. Both teams
        can report the same killID (one per side), so we DEDUPE by killID.

        Degrades silently on any missing/odd shape (yields nothing) so the caller
        falls back to stats and never crashes.
        """
        if not isinstance(battle, dict):
            return
        summary = battle.get("summary")
        if not isinstance(summary, dict):
            return
        seen: set = set()
        for team_key in ("teamA", "teamB"):
            team = summary.get(team_key)
            if not isinstance(team, dict):
                continue
            kills = team.get("kills")
            if not isinstance(kills, dict):
                continue
            for kid, kill in kills.items():
                if not isinstance(kill, dict):
                    continue
                key = kill.get("killID") or kid
                if key in seen:
                    continue
                seen.add(key)
                yield kill

    @classmethod
    def _enemy_set(cls, loss_killmail) -> set[int]:
        """The set of enemy entity ids = the association entity of each ATTACKER
        on the pilot's loss killmail (these are who killed the pilot)."""
        enemies: set[int] = set()
        if not isinstance(loss_killmail, dict):
            return enemies
        for atk in loss_killmail.get("attackers") or []:
            eid = cls._entity_of(atk)
            if eid:
                enemies.add(eid)
        return enemies

    @staticmethod
    def _hour_keys(kt) -> list[str]:
        """Return the related-battle hour keys to try for a loss time ``kt``.

        zKill's related endpoint only accepts an HOUR-ALIGNED timestamp; the
        loss minute (~never ``:00``) would 500. We floor to the hour and, for
        robustness near hour boundaries (a fight that straddles ``:59``/``:00``),
        ALSO offer the previous hour as a fallback. Each is ``YYYYMMDDHH00``.
        """
        floored = kt.astimezone(timezone.utc).replace(
            minute=0, second=0, microsecond=0)
        prev = floored - timedelta(hours=1)
        return [floored.strftime("%Y%m%d%H00"), prev.strftime("%Y%m%d%H00")]

    def _associate_from_battles(self, qualifying, loss_kms, own_ids, emit):
        """Infer the pilot's blues from the battles around recent cyno losses.

        Returns ``(association | None, partial)``. ``association`` is None when
        the scan found no usable friendly entity (so the caller falls back to
        stats); ``partial`` is True if any related-battle fetch failed/errored
        (so the run is marked partial).

        For each of the MAX_BATTLES newest losses (pilot = victim):
          * enemy set E = entities of the loss's attackers (who killed us), read
            from ``loss_kms`` (the loss killmails already in memory);
          * fetch the hour-floored battle (cached forever); if that hour yields no
            usable battle, also try the PREVIOUS hour. The related response
            carries every kill's victim + attackers INLINE (camelCase), so we scan
            ALL of a battle's kills in memory — no per-killmail ESI re-fetch.
            Score who fought ON OUR SIDE:
              - K.victim in E  -> K's (non-enemy) attackers are friendly;
              - K.attackers hit E (and K.victim not in E) -> K.victim is friendly.
          * skip NPCs, and skip the pilot's own corp (``own_ids``). An NPC corp is
            never NAMED, though it is scored like any other.

        Counting is PER-BATTLE PRESENCE, not raw observations: each battle
        contributes a SET of friendly entities, and an entity's ``battle_count``
        increments by ONE per distinct battle it is present in. Raw observations
        (summed over kills) are kept as ``obs`` and used only as a tiebreak. This
        stops a single huge-fleet battle from out-tallying a group the pilot flies
        with consistently across MORE battles.

        The top friendly entity (most battles present, alliance-over-corp and raw
        obs as tiebreaks) is the association; its display name comes from the
        inline ``allianceName`` / ``corporationName``.
        """
        # Distinct battles each friendly entity was PRESENT in (the primary rank).
        battle_count: dict[int, int] = {}
        # Raw friendly observations summed over kills across all battles (tiebreak).
        obs: dict[int, int] = {}
        # Track which friendly ids came in as an alliance vs only-corporation so
        # we can prefer alliances when picking the top (mirrors the stats path).
        kinds: dict[int, str] = {}
        # Collected inline display names: {entity_id: name}.
        names: dict[int, str] = {}
        partial = False
        battles_scanned = 0

        recent = [r for r in qualifying[:MAX_BATTLES]
                  if r.get("solar_system_id") and r.get("time")]
        n = len(recent)
        for idx, row in enumerate(recent, start=1):
            emit(f"Reading battle {idx}/{n} ...")
            kt = _parse_km_time(row.get("time"))
            if kt is None:
                continue
            system_id = row.get("solar_system_id")

            enemies = self._enemy_set(loss_kms.get(row["killmail_id"]))
            if not enemies:
                continue  # solo gank / unknown attackers — nothing to anchor on

            # Try the floored hour first; if it has no usable battle, fall back to
            # the previous hour (boundary robustness). A None fetch -> partial.
            battle = None
            for ts_hour in self._hour_keys(kt):
                fetched = self._get_related(system_id, ts_hour)
                if self.fetcher.zkill_blocked:
                    break  # no further zKill request, not even the other hour
                if fetched is None:
                    partial = True
                    continue
                if self._has_kills(fetched):
                    battle = fetched
                    break  # usable battle found — don't query the other hour
            if self.fetcher.zkill_blocked:
                partial = True
                break
            if battle is None:
                continue
            battles_scanned += 1
            # Per-battle fold: PRESENCE bumps battle_count once; obs accumulates.
            b_present, b_obs, b_kinds, b_names = self._score_battle(
                battle, enemies, own_ids)
            for eid in b_present:
                battle_count[eid] = battle_count.get(eid, 0) + 1
            for eid, c in b_obs.items():
                obs[eid] = obs.get(eid, 0) + c
            for eid, k in b_kinds.items():
                # Alliance evidence (from any battle) wins over a bare corp.
                if k == "alliance":
                    kinds[eid] = "alliance"
                else:
                    kinds.setdefault(eid, "corporation")
            for eid, nm in b_names.items():
                if eid not in names:
                    names[eid] = nm

        ranked = [e for e in self._rank_entities(battle_count, obs, kinds)
                  if not _is_npc_corp(e)]
        if not ranked:
            return None, partial

        top_eid = ranked[0]
        top_battle_count = battle_count.get(top_eid, 0)
        kind = "alliance" if kinds.get(top_eid) == "alliance" else "corporation"
        name = names.get(top_eid) or str(top_eid)
        runners_up = []
        for eid in ranked[1:3]:
            runners_up.append({
                "name": names.get(eid) or str(eid),
                "id": eid,
                "kind": "alliance" if kinds.get(eid) == "alliance" else "corporation",
                "battle_count": battle_count.get(eid, 0),
            })
        return {
            "name": name,
            "id": top_eid,
            "kind": kind,
            # count mirrors battle_count (per-battle presence of the top entity).
            "count": top_battle_count,
            "battle_count": top_battle_count,
            "sample_total": battles_scanned,
            "runners_up": runners_up,
            "label": "possible",
            "basis": "battles",
        }, partial

    @classmethod
    def _has_kills(cls, battle) -> bool:
        """True if a related team-summary response holds at least one kill."""
        for _ in cls._iter_battle_kills(battle):
            return True
        return False

    def _score_battle(self, battle, enemies, own_ids):
        """Reduce ONE battle's INLINE kills to its per-battle friendly tallies.

        ``battle`` is the zKill related team-summary dict. Every kill's victim and
        attackers (``involved`` minus the victim) are read inline in camelCase —
        no killmail fetch, no per-battle cap (one in-memory scan of all kills).

        Returns ``(present, obs, kinds, names)`` for THIS battle alone:
          * ``present``: set[int] — every friendly entity that the two-branch
            side-inference bumps at least once in this battle (the per-battle
            PRESENCE set);
          * ``obs``: dict[int, int] — raw friendly observation count per entity
            (sum over this battle's kills), used downstream as a TIEBREAK;
          * ``kinds``: dict[int, str] — "alliance" vs "corporation" per entity;
          * ``names``: dict[int, str] — inline ``allianceName`` /
            ``corporationName`` per entity, so the association can be labelled
            without an ESI /universe/names/ call.

        The own-corp + enemy exclusion and BOTH side-inference branches
        are unchanged from the previous in-place version — only the counting
        granularity (per-battle, folded by the caller) differs.
        """
        present: set[int] = set()
        obs: dict[int, int] = {}
        kinds: dict[int, str] = {}
        names: dict[int, str] = {}

        def _bump(eid, party):
            if not eid or eid in own_ids or eid in enemies:
                return
            present.add(eid)
            obs[eid] = obs.get(eid, 0) + 1
            # An alliance id (party carried allianceID) outranks a bare corp.
            if isinstance(party, dict) and party.get("allianceID") == eid:
                kinds[eid] = "alliance"
                nm = party.get("allianceName")
            else:
                kinds.setdefault(eid, "corporation")
                nm = party.get("corporationName") if isinstance(party, dict) else None
            if nm and eid not in names:
                names[eid] = nm

        for kill in self._iter_battle_kills(battle):
            victim = kill.get("victim") if isinstance(kill.get("victim"), dict) else {}
            victim_e = self._entity_of_inline(victim)
            # Attackers = every `involved` party that is not the victim.
            attackers = [p for p in (kill.get("involved") or [])
                         if isinstance(p, dict) and not p.get("isVictim")]
            attacker_es = {self._entity_of_inline(a) for a in attackers}
            attacker_es.discard(None)

            if victim_e in enemies:
                # K's attackers fought the enemy -> they're on our side.
                for atk in attackers:
                    _bump(self._entity_of_inline(atk), atk)
            elif (attacker_es & enemies) and victim_e not in enemies:
                # K's victim was killed BY the enemy -> the victim is on our side.
                _bump(victim_e, victim)

        return present, obs, kinds, names

    def _get_related(self, system_id, ts_hour):
        """Fetch a related battle with a forever-cache (immutable history).

        Cached per hour key so the floored hour and the previous-hour fallback
        are stored independently.
        """
        if self.cache is not None:
            cached = self.cache.get_related(system_id, ts_hour)
            if cached is not None:
                return cached
        battle = self.fetcher.zkill_related(system_id, ts_hour)
        if battle is not None and self.cache is not None:
            try:
                self.cache.put_related(system_id, ts_hour, battle)
            except Exception:
                pass
        return battle

    @staticmethod
    def _rank_entities(battle_count: dict[int, int], obs: dict[int, int],
                       kinds: dict[int, str]) -> list[int]:
        """Return friendly entity ids ranked best-first.

        Ranking key (each successive field is a tiebreak):
          1. ``battle_count`` DESC — present-as-friendly in the MOST distinct
             battles wins (the inflation fix: distinct-battle presence, not raw
             kill-observation tallies);
          2. is-alliance DESC — an alliance outranks a bare corp on a tie;
          3. ``obs`` DESC — raw friendly observations break a further tie;
          4. ``eid`` ASC — final deterministic tiebreak.

        Returns ``[]`` when there is no friendly entity.
        """
        eids = [e for e in battle_count if e]
        eids.sort(key=lambda e: (
            -battle_count.get(e, 0),
            0 if kinds.get(e) == "alliance" else 1,
            -obs.get(e, 0),
            e,
        ))
        return eids

    # -- group: stats aggregate -------------------------------------------
    def _associate_from_stats(self, stats, own_corp_id):
        """The group the character most often shares kills with in zKill's
        all-time stats aggregate, or None.

          1. Prefer ``topLists`` but it is often empty; fall back to the
             populated ``topAllTime`` section.
          2. Pick the alliance with the most shared kills; else the top
             corporation (excluding NPC corps and the pilot's own).
          3. Resolve the chosen entity's name via public ESI /universe/names/.
        """
        chosen = self._pick_top(self._extract_counts(stats, "alliance", "allianceID"))
        kind = "alliance"
        if chosen is None:
            corps = self._extract_counts(stats, "corporation", "corporationID")
            chosen = self._pick_top(
                {c: n for c, n in corps.items() if not _is_npc_corp(c)},
                exclude=own_corp_id)
            kind = "corporation"
        if chosen is None:
            return None

        entity_id, count = chosen
        return {
            "name": self._resolve_name(entity_id),
            "id": entity_id,
            "kind": kind,
            "count": count,
            # The stats path has no per-battle notion.
            "battle_count": None,
            "sample_total": self._sample_total(stats),
            "runners_up": [],
            "label": "possible",
            "basis": "stats",
        }

    @staticmethod
    def _extract_counts(stats: dict, list_type: str, id_field: str) -> dict[int, int]:
        """Build {entity_id: kills} for a given association type from zKill stats.

        Tries ``topLists`` first (array of {type, title, values}); if that
        element is missing or empty, falls back to ``topAllTime`` (array of
        {type, data}). Confirmed via live API: ``topAllTime`` data entries look
        like {"kills": N, "allianceID": X} or {"kills": N, "corporationID": X};
        ``topLists`` values (when present) carry id/kills under similar keys.
        """
        counts: dict[int, int] = {}

        def _accumulate(rows):
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                eid = row.get(id_field) or row.get("id")
                if not eid:
                    continue
                kills = row.get("kills")
                if not isinstance(kills, (int, float)):
                    kills = 1  # presence without an explicit count still ranks
                counts[int(eid)] = counts.get(int(eid), 0) + int(kills)

        # 1) topLists (preferred per spec; frequently empty in practice)
        top_lists = stats.get("topLists")
        if isinstance(top_lists, list):
            for element in top_lists:
                if not isinstance(element, dict):
                    continue
                if element.get("type") == list_type:
                    _accumulate(element.get("values"))

        if counts:
            return counts

        # 2) topAllTime fallback (the populated section on real responses)
        top_all = stats.get("topAllTime")
        if isinstance(top_all, list):
            for element in top_all:
                if not isinstance(element, dict):
                    continue
                if element.get("type") == list_type:
                    _accumulate(element.get("data"))
        return counts

    @staticmethod
    def _pick_top(counts: dict[int, int], exclude=None):
        """Return (entity_id, count) with the highest count, skipping `exclude`
        and any falsy id, or None if nothing qualifies."""
        best = None
        for eid, cnt in counts.items():
            if not eid or (exclude is not None and eid == exclude):
                continue
            if best is None or cnt > best[1]:
                best = (eid, cnt)
        return best

    @staticmethod
    def _sample_total(stats: dict):
        """A rough denominator for the association count, for display context.

        Uses zKill's total ships destroyed when available."""
        for key in ("shipsDestroyed", "allTimeSum"):
            v = stats.get(key)
            if isinstance(v, (int, float)):
                return int(v)
        return None

    def _resolve_name(self, entity_id):
        """The entity's name via public ESI, or its id as text. Never raises, so
        a failed lookup cannot lose the answer it belongs to."""
        try:
            names = self.fetcher.esi_names([entity_id])
        except Exception as exc:
            print(f"[cyno_check] name lookup failed: {exc}", file=sys.stderr)
            names = []
        for entry in names or []:
            if isinstance(entry, dict) and entry.get("id") == entity_id:
                nm = entry.get("name")
                if nm:
                    return nm
        return str(entity_id)

    # -- helpers ----------------------------------------------------------
    @staticmethod
    def _build_status(total: int, partial: bool, group_unknown: bool) -> str:
        parts = [_losses_text(total)]
        if partial:
            parts.append("partial results (some data unavailable)")
        if group_unknown:
            parts.append("group unknown")
        return "; ".join(parts)

    @classmethod
    def _empty_result(cls, status: str) -> dict:
        return {
            "total": 0,
            "breakdown": {},
            "cyno_types": {},
            "latest": None,
            "association": cls._unknown(),
            "losses": [],
            "partial": True,
            "status": status,
        }


# Process-lifetime CynoChecker singleton (OPTIMIZATION_REVIEW C1): building a
# fresh CynoChecker per call means a fresh CynoCache() -> load() of the whole
# on-disk cache (9.8 MB / 79 entries measured in production) on every button
# press. One shared instance keeps that cache warm in memory for the rest of
# the process, so CynoCache.load() only runs once (plus once more per caller
# that explicitly opts into a `fresh` instance).
_shared_checker_lock = threading.Lock()
_shared_checker_instance: CynoChecker | None = None


def _shared_checker() -> CynoChecker:
    """Return the process-lifetime CynoChecker, creating it on first use.

    Double-checked locking: the lock only guards the (rare) first-call
    construction race; callers never contend on it afterwards.
    """
    global _shared_checker_instance
    if _shared_checker_instance is None:
        with _shared_checker_lock:
            if _shared_checker_instance is None:
                _shared_checker_instance = CynoChecker()
    return _shared_checker_instance


def analyze_character(character_id: int, progress=None, fresh: bool = False,
                      **kwargs) -> dict:
    """Module-level convenience wrapper: analyze via the process-lifetime
    CynoChecker singleton (see :func:`_shared_checker`), so repeated calls
    reuse one already-loaded CynoCache instead of reloading + rewriting the
    on-disk cache from scratch every time (OPTIMIZATION_REVIEW C1).

    Pass ``fresh=True`` to bypass the singleton and build a brand-new
    CynoChecker for this one call instead (its own fresh CynoCache reload) --
    an escape hatch for a caller that specifically needs an isolated instance.

    The GUI can call this directly; tests typically construct ``CynoChecker``
    with an injected fetcher instead.
    """
    checker = CynoChecker() if fresh else _shared_checker()
    return checker.analyze_character(character_id, progress=progress, **kwargs)
