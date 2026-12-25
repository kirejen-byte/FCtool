"""Rescue of misread pilot names from an Intel capture episode.

A name the overview OCR left unresolved, cut off ("..." or clipped by its
column) or unsure of, a one-word ESI match in an NPC corp (``esi_suspect``,
decision D4), or one ESI resolved to a character whose corporation /
alliance ticker contradicts the ticker shown in the row, is matched to a
real character:

* candidates: single-edit spelling variants of the read (a fixed OCR
  confusion table) checked ESI-exact in ONE batch, plus -- for a cut-off,
  unresolved or suspect read -- a non-strict ESI search (whole prefix, else
  the longest word), at most ``max_searches`` per episode, pilots showing an
  evidence-grade tag first. A suspect's own match competes (it makes a
  near-twin ambiguous) but is never picked: a ticker cannot tell a whole
  one-word name from the first word of a longer one, so a suspect keeps
  its "?" until the user confirms it. For the same reason any one-word
  character in an NPC corp competes but is never picked (D4 applied to the
  rescue's own candidates);
* name fit: a cut-off read must be a prefix of the candidate (and long
  enough to be one, as for ``ScanSession.find``), any other read a
  ``difflib`` ratio of at least ``NAME_FIT_RATIO``;
* acceptance: EXACTLY ONE name-fit candidate whose corp / alliance agrees
  with every tag the pilot showed, at least one CLOSED ticker or org name
  agreeing (basis ``"ticker"`` / ``"org-name"``). Two or more, or any fit
  whose name, affiliation or ticker is unknown, or a search ESI cut at its
  500-hit cap, is never guessed. With no tag shown at all, an ESI-exact
  spelling variant whose alliance has at least ``CONTEXT_MIN_MATES``
  resolved pilots in the episode is accepted with basis ``"context"``
  (decision D5: the pilot stays uncertain) -- never for a suspect, and only
  once the pilot's search has run. A char_id two pilots would be rescued
  onto is given to neither.

Each capture's overview tab kind (corp tickers or alliance tickers) is
INFERRED from the pilots ESI already resolved (``capture_kinds``); a bracket
shape is only a hint for a capture the inference cannot tell.

Pure: no Tk, no disk, no clock, no network outside the injected
:class:`RescueEsi`, stdlib only. An exception from ``esi`` propagates: the
caller decides how a failed rescue is reported.
"""
from __future__ import annotations

import difflib
from collections import Counter
from dataclasses import dataclass
from typing import Iterable, Mapping, Protocol, Sequence

from overview_scan import _MIN_CLIP_KEY, OrgTag, Pilot, SeenTag, _norm

#: difflib ratio (on ``overview_scan._norm``) a whole read needs to a
#: candidate's name.
NAME_FIT_RATIO = 0.75
#: Below this OCR confidence a name is worth rescuing (= Pilot.uncertain's).
LOW_CONF = 0.85
#: A capture's tab kind needs this many resolved-pilot tags agreeing ...
KIND_MIN_VOTES = 2
#: ... and this share of the tags that matched either ticker.
KIND_MIN_SHARE = 0.8
#: D5: resolved pilots of the candidate's alliance an untagged rescue needs.
CONTEXT_MIN_MATES = 3
#: A cut-off ("partial") tag shorter than this never votes on a tab kind.
MIN_PARTIAL_EVIDENCE = 2
#: EVE character names are 3-37 characters.
NAME_MIN, NAME_MAX = 3, 37
#: Shortest name key a "..." truncated read is a usable prefix from (the
#: ScanSession.find rule); a geometry clip needs overview_scan._MIN_CLIP_KEY.
MIN_TRUNC_KEY = 4
#: ESI's cap on one character search: a result this long may miss the pilot.
SEARCH_CAP = 500
#: Pilots showing a closed "]" tag and a closed ">" tag in one capture that
#: make it show both kinds without a resolved pilot proving it.
BOTH_BRACKET_PILOTS = 2
#: NPC corporations (D4). Mirrors overview_scan_wiring.NPC_CORP_IDS; kept
#: here so this module stays pure. A one-word character in one of these is
#: never picked: a ticker cannot tell his name from a longer name's first word.
NPC_CORP_IDS = range(1_000_000, 2_000_000)

_RESOLVED = ("hostile", "friendly", "unknown")
_ROUND = ("0", "O", "o")
_CONFUSABLE = ("O0oD", "Il1", "S5", "B8")
_MULTI = (("rn", "m"), ("cl", "d"), ("vv", "w"))
# Tickers are upper-cased by the parser, so an "l" read for an "I" arrives
# as "L": both sides fold the same way, then must be equal.
_TICKER_FOLD = str.maketrans({"0": "O", "1": "I", "L": "I", "5": "S", "8": "B"})

_AGREE, _DISAGREE, _UNKNOWN, _NEUTRAL = "agree", "disagree", "unknown", "neutral"


class RescueEsi(Protocol):
    """What the rescue needs from ESI (the wiring adapts ``ESIAuth``)."""

    def exact_ids(self, names: list[str]) -> dict[str, int]:
        """Character name (ESI's spelling) -> id, exact, case-insensitive."""

    def search_ids(self, query: str) -> list[int]:
        """Character ids whose name contains ``query`` (non-strict). The
        list must be as long as ESI's own answer -- before any dedup or
        id cleaning -- since ``SEARCH_CAP`` hits means ESI cut it off."""

    def names(self, ids: list[int]) -> dict[int, str]:
        """Id -> character name."""

    def affiliations(self, ids: list[int]) -> list[dict]:
        """ESI affiliation dicts: character_id, corporation_id, alliance_id?"""

    def tickers(self, corp_ids: list[int], alliance_ids: list[int]) -> dict[int, str]:
        """Org id -> ticker (may cover only part of the request)."""

    def org_ids(self, names: list[str]) -> dict[str, int]:
        """Corporation / alliance name -> id, exact."""


@dataclass(frozen=True)
class Rescue:
    """``new_name`` equals ``old_name`` (case aside) in two cases only: a
    cut-off read ("...", or a clip) that is a whole name (the cut goes), and
    a read ESI never checked (standing "" -- the worker's check failed or was
    skipped) that is a character's whole name, found by the search and
    confirmed by ticker. Never a D4 suspect onto its own match, and never
    any pilot onto a one-word character in an NPC corp (``NPC_CORP_IDS``)."""
    number: int
    old_name: str
    new_name: str
    char_id: int
    corp_id: int
    alliance_id: int | None
    basis: str          # "ticker" | "org-name" | "context"


# ---------------------------------------------------------------------------
# Spelling variants
# ---------------------------------------------------------------------------

def spelling_variants(name: str, cap: int = 300) -> list[str]:
    """Single-edit variants of ``name`` an OCR misread would explain, at most
    ``cap``: INSERTIONS first (a round glyph beside a space, a round glyph
    anywhere, a space anywhere), then SUBSTITUTIONS (``O 0 o D``, ``I l 1``,
    ``S 5``, ``B 8``, ``rn``/``m``, ``cl``/``d``, ``vv``/``w``, a space read
    for a round glyph), then one space removed. 3-37 characters, no leading /
    trailing / double space, deduplicated case-insensitively (ESI matches
    names that way; the first spelling is kept), never ``name`` itself."""
    name = name or ""
    out: dict[str, str] = {name.casefold(): name}

    def add(v: str) -> None:
        if (len(out) <= cap and NAME_MIN <= len(v) <= NAME_MAX
                and v == v.strip() and "  " not in v):
            out.setdefault(v.casefold(), v)

    spaces = [i for i, ch in enumerate(name) if ch == " "]
    for i in spaces:                          # "zer Ocelot" -> "zero Ocelot"
        for g in _ROUND:
            add(name[:i] + g + name[i:])
            add(name[:i + 1] + g + name[i + 1:])
    for i in range(len(name) + 1):            # a dropped round glyph anywhere
        for g in _ROUND:
            add(name[:i] + g + name[i:])
    for i in range(1, len(name)):             # a glued word boundary
        add(name[:i] + " " + name[i:])
    for i, ch in enumerate(name):             # confusable glyphs
        for group in _CONFUSABLE:
            if ch in group:
                for alt in group:
                    if alt != ch:
                        add(name[:i] + alt + name[i + 1:])
    for a, b in _MULTI:
        for src, dst in ((a, b), (b, a)):
            start = name.find(src)
            while start >= 0:
                add(name[:start] + dst + name[start + len(src):])
                start = name.find(src, start + 1)
    for i in spaces:                          # a round glyph read as a gap
        for g in _ROUND:
            add(name[:i] + g + name[i + 1:])
    for i in spaces:                          # a gap that is not there
        add(name[:i] + name[i + 1:])
    out.pop(name.casefold())
    return list(out.values())


# ---------------------------------------------------------------------------
# Tags: effective kind and verdicts
# ---------------------------------------------------------------------------

def _fold(ticker: str) -> str:
    return (ticker or "").upper().translate(_TICKER_FOLD)


def _ticker_hit(tag: OrgTag, ticker: str | None) -> bool | None:
    """Does ``tag`` read ``ticker``? None when the ticker is not known. A
    partial (cut-off) tag is a PREFIX of the real ticker."""
    if not ticker:
        return None
    read, real = _fold(tag.text), _fold(ticker)
    return real.startswith(read) if tag.partial else read == real


def _weak(tag: OrgTag) -> bool:
    """A cut-off tag too short to vote on a tab kind."""
    return tag.partial and len(tag.text.strip()) < MIN_PARTIAL_EVIDENCE


def _is_ticker(st: SeenTag) -> bool:
    return st.tag.kind != "name"


def _closed_ticker(st: SeenTag) -> bool:
    return _is_ticker(st) and not st.tag.partial


def _evidence(st: SeenTag) -> bool:
    """A tag that can confirm a candidate: a closed ticker or an org name. A
    cut-off ticker only ever stays neutral or agrees as a prefix."""
    return not _is_ticker(st) or not st.tag.partial


def _effective_kind(st: SeenTag, kinds: Mapping[int, str]) -> str:
    """``"corp"`` / ``"alliance"`` / ``"either"`` / ``"name"``: a header tag's
    column, else its capture's inferred tab kind, else (an ``"unknown"``
    capture) a cleanly read ``]`` / ``>``, else either."""
    kind = st.tag.kind
    if kind == "name":
        return "name"
    if st.from_header and kind in ("corp", "alliance"):
        return kind
    tab = kinds.get(st.capture, "unknown")
    if tab in ("corp", "alliance"):
        return tab
    return kind if kind in ("corp", "alliance") else "either"


def _org_of(aff: Mapping) -> tuple[int | None, int | None]:
    def pos(v):
        try:
            v = int(v)
        except (TypeError, ValueError):
            return None
        return v if v > 0 else None
    return pos(aff.get("corporation_id")), pos(aff.get("alliance_id"))


def _verdict(st: SeenTag, kind: str, org: tuple[int | None, int | None],
             tickers: Mapping[int, str],
             org_ids: Mapping[str, int] | None = None) -> str:
    """One tag against one character's (corp, alliance). A partial tag and an
    org-name tag only ever AGREE or stay NEUTRAL: neither is a contradiction
    (a cut ticker / a name cut by the capture edge reads as something else)."""
    corp_id, alliance_id = org
    tag = st.tag
    if kind == "name":
        oid = (org_ids or {}).get(tag.text.strip().casefold())
        return _AGREE if oid and oid in (corp_id, alliance_id) else _NEUTRAL
    targets: list[int | None] = []
    if kind in ("corp", "either"):
        targets.append(corp_id)
    if kind in ("alliance", "either") and alliance_id:
        targets.append(alliance_id)
    if not targets:        # alliance tag, no alliance: never satisfied
        return _NEUTRAL if tag.partial else _DISAGREE
    hits = [_ticker_hit(tag, tickers.get(t) if t else None) for t in targets]
    if True in hits:
        return _AGREE
    if tag.partial:
        return _NEUTRAL
    return _UNKNOWN if None in hits else _DISAGREE


def _suspect(p: Pilot) -> bool:
    return bool(getattr(p, "esi_suspect", False))


def _cheap_needs(p: Pilot) -> bool:
    return (p.standing not in _RESOLVED or p.name_truncated or p.name_clipped
            or p.name_conf < LOW_CONF or _suspect(p))


def needs_rescue(p: Pilot, aff: Mapping | None = None,
                 tickers: Mapping[int, str] | None = None,
                 kinds: Mapping[int, str] | None = None) -> bool:
    """True when ``p`` is unresolved (standing neither hostile nor friendly),
    truncated or clipped, read with confidence < 0.85, ``esi_suspect``, or --
    given its ESI affiliation ``aff`` and the ``tickers`` -- resolved with a
    tag that fails under its effective kind (``kinds``: capture -> inferred
    tab kind, see :func:`capture_kinds`; absent = unknown). Without ``aff``
    and ``tickers`` the contradiction cannot be told and is not assumed."""
    if _cheap_needs(p):
        return True
    if not aff or tickers is None:
        return False
    org, kinds = _org_of(aff), kinds or {}
    return any(_verdict(st, _effective_kind(st, kinds), org, tickers) == _DISAGREE
               for st in p.orgs)


def worth_rescuing(pilots: Iterable[Pilot]) -> bool:
    """Whether :func:`rescue` can do anything: some pilot :func:`needs_rescue`
    without ESI data, or some resolved pilot shows a closed ticker (which may
    contradict its affiliation -- told only once the tickers are fetched)."""
    return any(_cheap_needs(p) or any(_closed_ticker(st) for st in p.orgs)
               for p in pilots)


def capture_kinds(pilots: Sequence[Pilot], affs: Mapping[int, Mapping],
                  tickers: Mapping[int, str]) -> dict[int, str]:
    """Capture index -> ``"corp"`` / ``"alliance"`` / ``"unknown"``, for every
    capture any pilot's tag came from. ``affs``: ``Pilot.number`` -> ESI
    affiliation, for the RESOLVED, non-suspect pilots only.

    Each of their non-header ticker tags votes corp or alliance by which real
    ticker it reads -- only when both of that pilot's tickers are known (or he
    has no alliance): an unknown ticker is not "not that ticker". A ticker
    that is both counts for neither, a weak cut tag not at all. A capture is
    ``"corp"`` with at least ``KIND_MIN_VOTES`` corp votes making at least
    ``KIND_MIN_SHARE`` of its votes; ``"alliance"`` likewise. A capture where
    one of these resolved pilots shows closed tags reading BOTH his own corp
    ticker and his own alliance ticker shows both kinds (corp and alliance
    columns, or a glued "[CORP] <ALLY>"): ``"unknown"``, so each tag falls
    back on its bracket. Without such a pilot, a capture still shows both
    kinds when at least ``BOTH_BRACKET_PILOTS`` pilots (resolved or not)
    each show there a closed ``]``-tag AND a closed ``>``-tag: a garbled or
    "any" closer ("(AB)") never counts, so one row of junk never flips a
    capture. Cut tags and header tags never decide it."""
    votes: dict[int, list[int]] = {}
    both: set[int] = set()
    bracketed: Counter = Counter()      # capture -> pilots showing "]" and ">"
    for p in pilots:
        shapes: dict[int, set[str]] = {}
        for st in p.orgs:
            votes.setdefault(st.capture, [0, 0])
            if (not st.from_header and _closed_ticker(st)
                    and st.tag.kind in ("corp", "alliance")):
                shapes.setdefault(st.capture, set()).add(st.tag.kind)
        bracketed.update(c for c, kinds in shapes.items() if len(kinds) == 2)
    both.update(c for c, n in bracketed.items() if n >= BOTH_BRACKET_PILOTS)
    for p in pilots:
        aff = affs.get(p.number)
        if not aff:
            continue
        corp_id, alliance_id = _org_of(aff)
        ct = tickers.get(corp_id) if corp_id else None
        at = tickers.get(alliance_id) if alliance_id else None
        if not ct or (alliance_id and not at):
            continue
        if at and _fold(ct) != _fold(at):     # his corp AND his alliance shown
            seen: dict[int, set[str]] = {}
            for st in p.orgs:
                if not st.from_header and _closed_ticker(st):
                    for real in (ct, at):
                        if _ticker_hit(st.tag, real):
                            seen.setdefault(st.capture, set()).add(real)
            both.update(c for c, reals in seen.items() if len(reals) == 2)
        for st in p.orgs:
            if st.from_header or not _is_ticker(st) or _weak(st.tag):
                continue
            is_corp = _ticker_hit(st.tag, ct) is True
            is_ally = _ticker_hit(st.tag, at) is True
            if is_corp != is_ally:
                votes[st.capture][0 if is_corp else 1] += 1
    out = {}
    for capture, (n_corp, n_ally) in votes.items():
        total = n_corp + n_ally
        if capture in both:
            out[capture] = "unknown"
        elif n_corp >= KIND_MIN_VOTES and n_corp >= KIND_MIN_SHARE * total:
            out[capture] = "corp"
        elif n_ally >= KIND_MIN_VOTES and n_ally >= KIND_MIN_SHARE * total:
            out[capture] = "alliance"
        else:
            out[capture] = "unknown"
    return out


# ---------------------------------------------------------------------------
# Name fit and search queries
# ---------------------------------------------------------------------------

def _cut(p: Pilot) -> bool:
    return bool(p.name_truncated or p.name_clipped)


def _cut_usable(p: Pilot) -> bool:
    """A cut-off read long enough to be a prefix worth matching: 4 key
    characters after a "...", ``_MIN_CLIP_KEY`` after a geometry clip."""
    n = len(_norm(p.name or ""))
    return n >= (MIN_TRUNC_KEY if p.name_truncated else _MIN_CLIP_KEY)


def name_fits(p: Pilot, candidate: str) -> bool:
    """A cut-off read must be a usable (:func:`_cut_usable`) case-folded
    prefix of ``candidate``; any other read needs a ``difflib`` ratio of at
    least ``NAME_FIT_RATIO``."""
    read, cand = _norm(p.name or ""), _norm(candidate or "")
    if not read or not cand:
        return False
    if _cut(p):
        return _cut_usable(p) and cand.startswith(read)
    return difflib.SequenceMatcher(None, read, cand).ratio() >= NAME_FIT_RATIO


def _search_query(p: Pilot) -> str:
    """The whole prefix of a usable cut-off read, else the longest word of 4+
    characters of a whole read (the first of equals); "" = no search."""
    name = (p.name or "").strip()
    if _cut(p):
        return name if _cut_usable(p) and len(name) >= NAME_MIN else ""
    words = [w for w in name.split() if len(w) >= 4]
    return max(words, key=len) if words else ""


def _add_org(corps: dict, allys: dict, org: tuple[int | None, int | None],
             known: Mapping[int, str]) -> None:
    corp_id, alliance_id = org
    if corp_id and corp_id not in known:
        corps.setdefault(corp_id)
    if alliance_id and alliance_id not in known:
        allys.setdefault(alliance_id)


def _pos_int(v) -> int | None:
    try:
        v = int(v)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


# ---------------------------------------------------------------------------
# The rescue
# ---------------------------------------------------------------------------

def rescue(pilots: list[Pilot], esi: RescueEsi, resolved_affs: Mapping[int, dict],
           context_alliances: Counter, max_searches: int = 25, *,
           resolved_ids: Mapping[str, int] | None = None) -> list[Rescue]:
    """The rescues for ``pilots`` (one episode's session), in pilot order.

    ``resolved_ids``: name -> char_id of EVERY name ESI resolved in this
    episode, D4 suspects INCLUDED (matched case-insensitively). It links a
    pilot to his affiliation: without it no capture kind is inferred and no
    contradiction found. ``resolved_affs``: char_id -> ESI affiliation for
    those ids (suspects included). ``context_alliances``: alliance id ->
    resolved pilots in it (D5).

    Held ids: every ``resolved_ids`` value and ``resolved_affs`` key (and a
    suspect's own match, looked up in the exact batch when ``resolved_ids``
    lacks it) -- never rescued onto. A suspect's own match is a COMPETITOR
    among his candidates: it makes another fit ambiguous, is never picked
    (the suspect stays uncertain for the user to confirm), and is never a D5
    candidate; so is any one-word character in an NPC corp (D5 aside). An id
    two pilots would claim goes to neither. A claim is a pick; the confirmed
    fits of a pilot left ambiguous; or the fits a blocked or unsure pilot
    (unknown affiliation / ticker, unnamed hit, capped search) cannot rule
    out by a contradicting tag. Suspects never vote on a capture's tab kind.

    ESI calls, each at most once except searches: tickers of the resolved
    pilots' orgs (only when one shows a ticker), exact_ids (the variants of
    every target -- for a cut-off read only those that can prefix-fit -- and
    the suspects' own names), search_ids (<= ``max_searches`` distinct
    queries, pilots showing an evidence-grade tag first), names (search
    hits), affiliations (name-fit candidates only), tickers (orgs of the
    name-fit candidates of pilots showing a closed ticker, minus those
    already known), org_ids (org-name tags)."""
    by_name: dict[str, int] = {}
    for k, v in (resolved_ids or {}).items():
        cid = _pos_int(v)
        if k and cid:
            by_name[str(k).casefold()] = cid
    own = [by_name.get((p.name or "").casefold()) for p in pilots]
    held = set(by_name.values()) | {c for c in map(_pos_int, resolved_affs) if c}

    # The resolved pilots' affiliations, by pilot number. A suspect's match
    # "proves nothing": he never votes on a tab kind.
    aff_by_number: dict[int, Mapping] = {}
    for p, cid in zip(pilots, own):
        if cid and cid in resolved_affs and not _suspect(p) \
                and p.standing in _RESOLVED:
            aff_by_number[p.number] = resolved_affs[cid]

    # Phase 1: tickers of the resolved pilots' orgs (kind inference and the
    # contradiction test), requested before any candidate's.
    tickers: dict[int, str] = {}
    corps: dict[int, None] = {}
    allys: dict[int, None] = {}
    for p in pilots:
        aff = aff_by_number.get(p.number)
        if aff and any(_is_ticker(st) for st in p.orgs):
            _add_org(corps, allys, _org_of(aff), tickers)
    if corps or allys:
        tickers.update(esi.tickers(list(corps), list(allys)) or {})
    kinds = capture_kinds(pilots, aff_by_number, tickers)

    targets = [i for i, p in enumerate(pilots)
               if needs_rescue(p, aff_by_number.get(p.number), tickers, kinds)]
    if not targets:
        return []
    suspects = {i for i in targets if _suspect(pilots[i])}

    # Phase 2: candidates. cands[i]: char_id -> [name | None, from_exact]
    cands: dict[int, dict[int, list]] = {i: {} for i in targets}
    unsure: set[int] = set()        # a fit might exist that cannot be told
    owners: dict[str, list[int]] = {}
    own_lookup: dict[str, list[int]] = {}
    batch: dict[str, str] = {}
    for i in targets:
        p = pilots[i]
        variants = spelling_variants(p.name)
        if _cut(p):
            read = _norm(p.name)
            variants = ([v for v in variants if _norm(v).startswith(read)]
                        if _cut_usable(p) else [])
        for v in variants:
            batch.setdefault(v.casefold(), v)
            owners.setdefault(v.casefold(), []).append(i)
        if i in suspects and own[i] is None and p.name:
            batch.setdefault(p.name.casefold(), p.name)
            own_lookup.setdefault(p.name.casefold(), []).append(i)
    if batch:
        for nm, cid in (esi.exact_ids(list(batch.values())) or {}).items():
            cid = _pos_int(cid)
            if cid:
                for i in own_lookup.get(str(nm).casefold(), ()):
                    own[i] = cid
                for i in dict.fromkeys(owners.get(str(nm).casefold(), ())):
                    cands[i][cid] = [str(nm), True]
    for i in suspects:
        if own[i]:
            held.add(own[i])                  # held for everyone else
            cands[i][own[i]] = [pilots[i].name, False]

    searchable = [i for i in targets
                  if _cut(pilots[i]) or pilots[i].standing not in _RESOLVED
                  or i in suspects]
    searchable.sort(key=lambda i: (not any(_evidence(st) for st in pilots[i].orgs), i))
    searched: set[int] = set()       # pilots whose search ran, or who have none
    done: dict[str, list[int]] = {}
    budget = max(0, int(max_searches))
    for i in targets:
        if i not in searchable or not _search_query(pilots[i]):
            searched.add(i)
    for i in searchable:
        q = _search_query(pilots[i])
        if not q:
            continue
        key = q.casefold()
        if key not in done:
            if budget <= 0:
                continue
            budget -= 1
            done[key] = list(esi.search_ids(q) or [])
        searched.add(i)
        hits = done[key]
        if len(hits) >= SEARCH_CAP:
            unsure.add(i)              # ESI cut the list: the pilot may be past it
        for cid in hits:
            cid = _pos_int(cid)
            if cid:
                cands[i].setdefault(cid, [None, False])

    # Never an id another pilot holds (a suspect keeps his own match).
    for i in targets:
        blocked = held - {own[i]} if i in suspects else held
        for cid in [c for c in cands[i] if c in blocked]:
            del cands[i][cid]
    unnamed = [cid for c in cands.values() for cid, (nm, _e) in c.items()
               if nm is None]
    if unnamed:
        named = esi.names(list(dict.fromkeys(unnamed))) or {}
        for i, c in cands.items():
            for cid, entry in list(c.items()):
                if entry[0] is None:
                    entry[0] = named.get(cid)
                if not entry[0]:
                    unsure.add(i)          # a hit we cannot judge
                    del c[cid]

    fits: dict[int, list[tuple[int, str, bool]]] = {
        i: [(cid, nm, exact_hit) for cid, (nm, exact_hit) in cands[i].items()
            if name_fits(pilots[i], nm)]
        for i in targets}
    fit_ids = list(dict.fromkeys(cid for i in targets for cid, _n, _e in fits[i]))
    if not fit_ids:
        return []
    affs: dict[int, Mapping] = {}
    for a in esi.affiliations(fit_ids) or []:
        if isinstance(a, Mapping):
            cid = _pos_int(a.get("character_id"))
            if cid:
                affs[cid] = a

    # Phase 3: tickers of the name-fit candidates' orgs, for pilots showing a
    # closed ticker; org ids for org-name tags.
    corps, allys = {}, {}
    names_wanted: dict[str, str] = {}
    for i in targets:
        p = pilots[i]
        if any(_closed_ticker(st) for st in p.orgs):
            for cid, _n, _e in fits[i]:
                if cid in affs:
                    _add_org(corps, allys, _org_of(affs[cid]), tickers)
        if fits[i]:
            for st in p.orgs:
                text = st.tag.text.strip()
                if not _is_ticker(st) and text:
                    names_wanted.setdefault(text.casefold(), text)
    if corps or allys:
        tickers.update(esi.tickers(list(corps), list(allys)) or {})
    org_ids: dict[str, int] = {}
    if names_wanted:
        for nm, oid in (esi.org_ids(list(names_wanted.values())) or {}).items():
            oid = _pos_int(oid)
            if oid:
                org_ids[str(nm).strip().casefold()] = oid

    picks: list[tuple[int, int, str, str]] = []
    claims: Counter = Counter()     # picks + ids an undecided pilot might claim
    for i in targets:
        p = pilots[i]
        maybe = ({cid for cid, _n, _e in fits[i]
                  if _could_be(p, cid, affs, tickers, kinds, org_ids)}
                 if i in unsure else set())
        if i not in unsure:
            pick = _decide(p, fits[i], affs, tickers, kinds, org_ids,
                           context_alliances, i in searched, i in suspects,
                           own[i] if i in suspects else None, maybe)
            if pick is not None:
                picks.append((i, *pick))
                maybe = {pick[0]}
        claims.update(maybe)
    out: list[Rescue] = []
    for i, cid, nm, basis in picks:
        if claims[cid] > 1:          # two pilots, one character: never guess
            continue
        corp_id, alliance_id = _org_of(affs[cid])
        out.append(Rescue(pilots[i].number, pilots[i].name, nm, cid,
                          corp_id or 0, alliance_id, basis))
    return out


def _npc_one_word(name: str, aff: Mapping) -> bool:
    """A one-word character in an NPC corp (the D4 shape)."""
    corp_id, _ally = _org_of(aff)
    return " " not in (name or "").strip() and corp_id in NPC_CORP_IDS


def _could_be(p: Pilot, cid: int, affs: Mapping[int, Mapping],
              tickers: Mapping[int, str], kinds: Mapping[int, str],
              org_ids: Mapping[str, int]) -> bool:
    """Whether ``p`` might be ``cid``: no tag of his contradicts it (an
    unknown affiliation or ticker cannot rule it out)."""
    if cid not in affs:
        return True
    org = _org_of(affs[cid])
    return all(_verdict(st, _effective_kind(st, kinds), org, tickers,
                        org_ids) != _DISAGREE for st in p.orgs)


def _decide(p: Pilot, fits: Sequence[tuple[int, str, bool]],
            affs: Mapping[int, Mapping], tickers: Mapping[int, str],
            kinds: Mapping[int, str], org_ids: Mapping[str, int],
            context_alliances: Counter, searched: bool,
            suspect: bool, competitor: int | None,
            maybe: set[int]) -> tuple[int, str, str] | None:
    """``(char_id, name, basis)`` or None (no candidate, or ambiguous). A fit
    whose affiliation or ticker is unknown might have been confirmed too, so
    it blocks the pick (never guess) and goes into ``maybe`` with the
    confirmed ones: ids this pilot might still claim (an ambiguous pilot's
    confirmed ones go there too). ``competitor`` (a suspect's own match) and
    a one-word NPC-corp character can make the pick ambiguous but are never
    picked."""
    if not fits:
        return None
    if any(_evidence(st) for st in p.orgs):
        confirmed, blocked = [], False
        for cid, nm, _exact in fits:
            if cid not in affs:
                maybe.add(cid)
                blocked = True
                continue
            org = _org_of(affs[cid])
            verdicts = [(st, _verdict(st, _effective_kind(st, kinds), org,
                                      tickers, org_ids)) for st in p.orgs]
            states = {v for _st, v in verdicts}
            if _DISAGREE in states:
                continue
            if _UNKNOWN in states:
                maybe.add(cid)         # might be confirmed: never guess
                blocked = True
                continue
            if any(v == _AGREE and _closed_ticker(st) for st, v in verdicts):
                confirmed.append((cid, nm, "ticker"))
            elif any(v == _AGREE and not _is_ticker(st) for st, v in verdicts):
                confirmed.append((cid, nm, "org-name"))
        if blocked or len(confirmed) > 1:   # undecided: contests them all
            maybe.update(cid for cid, _n, _b in confirmed)
            return None
        if len(confirmed) != 1:
            return None
        cid, nm, _basis = confirmed[0]
        if cid == competitor or _npc_one_word(nm, affs[cid]):
            return None                # competes, never picked
        return confirmed[0]
    if p.orgs or suspect or not searched:
        return None
    # D5: no tag shown -- the one name fit, an ESI-exact spelling variant,
    # in an alliance with enough resolved pilots in the episode.
    if len(fits) != 1 or fits[0][0] not in affs:
        return None
    cid, nm, exact = fits[0]
    _corp, alliance_id = _org_of(affs[cid])
    if exact and alliance_id and context_alliances.get(alliance_id, 0) >= CONTEXT_MIN_MATES:
        return cid, nm, "context"
    return None
