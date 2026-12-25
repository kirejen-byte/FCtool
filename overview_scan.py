"""Overview scan - turn OCR'd overview text into a deduplicated hostile table.

Pure: stdlib only, no Tk, no ESI, no numpy, no clock, no disk. The OCR lines
arrive as plain ``(x0, y0, x1, y1, text, conf)`` objects (``overview_ocr``
produces them); the ship catalogue arrives as a :class:`ShipIndex`; standings
arrive as a ``{name: bucket}`` mapping. Every outside fact is injected, so the
whole pipeline is testable from literal tuples.

The pipeline, and the decision each step can get silently wrong:

1. **Rows.** Lines are grouped by vertical centre. One overview row is one
   line of text, so the tolerance is half the median line height. Anything
   larger would merge neighbouring rows on a tightly packed overview.
2. **Columns.** When the capture includes the overview's HEADER row ("Name",
   "Type", "Distance", ...), each cell goes to the column whose header span
   holds the cell's centre. That is exact, and it is what the UI asks the
   user to capture. Without a header, cells are classified by CONTENT: the cell
   that matches a ship is the type, a ``12 km`` / ``3.2 AU`` cell is the
   distance, a ``[TICK]`` cell is a corp ticker, and the pilot's name is the
   leftmost free-text column that most rows populate. That is right for the
   default overview layout, and the result window shows which mode was used
   (``ParsedScan.mode``) so a wrong guess is visible, not silent.
   Before either mode runs, the detector's splits and fusions are undone:
   ``"924"`` + ``"km"`` becomes one distance, ``"924 km Axel Corbo"`` two
   cells. A name read in pieces is rejoined in both modes (header: every
   piece in the Name column; content: pieces within ``_WORD_GAP`` that do
   not belong to another column, up to a clipped "..." piece), a lone
   split-off glyph within ``_GLYPH_GAP`` without a space. Corp / alliance
   tickers, brackets OCR-garbled ("{WINGS]"), are split off the name they
   are glued to and kept per row (``ScanRow.orgs``); they are never a name
   or a hull. Header Corporation / Alliance columns fill it too.
3. **Ships are fuzzy-matched against the catalogue, never trusted verbatim.**
   Overview text is truncated with "..." when a column is narrow, and the OCR
   makes near-misses. :meth:`ShipIndex.match` accepts an exact name, a unique
   prefix for truncated text, then a close match (difflib ratio >= 0.82).
   **Non-ships are excluded by the Type column.** The index also holds a
   non-ship vocabulary (celestials, structures, deployables, and the
   catalogue's drones and fighters). An exact non-ship, a type with a non-ship
   word in it ("Sun G5 (Yellow)"), a type that scores at least as close to a
   non-ship as to any hull ("Celestial" vs the Celestis), or an unellipsised
   type that could be a CLIPPED non-ship ("Celesti") is not a ship. Drones
   and fighters show their type as their Name, so they never contest a
   "..."-truncated hull ("Federati..." stays the Federation Navy Comet, not
   the Federation Navy Hammerhead): the name rule below drops their rows. A
   row whose name equals its type, or prefixes it either way (an NPC or
   object: "Amarr Sentry" / "Amarr Se"), is not a pilot either. Every such
   row is counted in ``ParsedScan.ignored`` and disclosed, never dropped
   quietly.
4. **Pilots are deduplicated across captures.** An overview longer than the
   window takes several captures, and the user re-scans as the fight evolves.
   :class:`ScanSession` keys pilots by normalised name and folds in:
   truncated names (``"Tyrel Mournbl..."``) into the full name they prefix,
   and OCR near-misses (edit distance 1, or 2 for long names) when the ship
   type agrees. Two DIFFERENT pilots one letter apart in DIFFERENT ships stay
   two pilots. The ship agreement is what makes the fuzzy merge safe.
5. **Target numbers are stable.** A pilot keeps the number it got when first
   seen, so "ECM 1 on #3" stays valid after a re-scan. New pilots are numbered
   after the existing ones, in priority order within their capture.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Container, Iterable, Mapping, Sequence

# ---------------------------------------------------------------------------
# Ship catalogue + priority
# ---------------------------------------------------------------------------

# Default EWAR target priority by ship GROUP name (type_catalog.SHIP_GROUP_NAMES
# spelling). Lower tier = called first. Groups not listed land in DEFAULT_TIER.
# Supercarriers and titans are EWAR-immune, and capsules and shuttles are not
# targets, so they sort last. They still COUNT in the summary.
DEFAULT_TIERS: dict[str, int] = {
    "Logistics": 1, "Logistics Frigate": 1, "Force Auxiliary": 1,
    "Electronic Attack Ship": 2, "Combat Recon Ship": 2, "Force Recon Ship": 2,
    "Command Ship": 2, "Command Destroyer": 2,
    "Heavy Interdiction Cruiser": 3, "Interdictor": 3,
    "Stealth Bomber": 3, "Black Ops": 3,
    "Strategic Cruiser": 4, "Heavy Assault Cruiser": 4, "Marauder": 4,
    "Tactical Destroyer": 4, "Flag Cruiser": 4,
    "Dreadnought": 7, "Lancer Dreadnought": 7, "Carrier": 7,
    "Supercarrier": 8, "Titan": 8,
    "Capsule": 9, "Shuttle": 9,
}
DEFAULT_TIER = 5
NOT_A_TARGET_TIER = 9

# Short labels for the class summary line ("Logi 6 · Recon 3 · HAC 12").
GROUP_SHORT: dict[str, str] = {
    "Logistics": "Logi", "Logistics Frigate": "Logi frig",
    "Force Auxiliary": "FAX", "Electronic Attack Ship": "EAF",
    "Combat Recon Ship": "Recon", "Force Recon Ship": "Recon",
    "Command Ship": "Command", "Command Destroyer": "Cmd dessie",
    "Heavy Interdiction Cruiser": "HIC", "Interdictor": "Dictor",
    "Heavy Assault Cruiser": "HAC", "Strategic Cruiser": "T3C",
    "Tactical Destroyer": "T3D", "Stealth Bomber": "Bomber",
    "Combat Battlecruiser": "BC", "Attack Battlecruiser": "BC",
    "Battleship": "BS", "Assault Frigate": "AF",
}


@dataclass(frozen=True)
class Ship:
    type_id: int
    name: str
    group: str          # group display name, "" when unknown


def _norm(text: str) -> str:
    """Case-folded, punctuation-light, single-spaced comparison key."""
    text = text.casefold().replace("’", "'")
    text = re.sub(r"[^0-9a-z' \-.]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


_ELLIPSIS = re.compile(r"(\.\.\.|…|\.\.)\s*$")


def strip_ellipsis(text: str) -> tuple[str, bool]:
    """``("Tyrel Mournbl", True)`` for ``"Tyrel Mournbl..."``."""
    stripped = _ELLIPSIS.sub("", text).rstrip()
    return stripped, stripped != text.rstrip()


# Overview Type-column texts that are never a player's ship: celestials, NPC
# objects, structures, deployables. Pragmatic, not exhaustive. What matters is
# the rule in ShipIndex.match: a text closer to one of these than to any hull
# is not a pilot. ``overview_scan_wiring`` adds the catalogue's deployable
# names on top (``not_ships``), and its drone and fighter names
# (``self_named``).
NON_SHIP_TYPES: tuple[str, ...] = (
    # celestials and NPC objects
    "Celestial", "Sun", "Planet", "Moon", "Asteroid Belt", "Asteroid",
    "Stargate", "Station", "Beacon", "Cosmic Signature", "Cosmic Anomaly",
    "Wreck", "Cargo Container", "Secure Cargo Container",
    "Jettisoned Cargo Container", "Biomass", "Cynosural Field",
    "Customs Office", "Customs Office Gantry", "Control Tower", "Force Field",
    "Sentry Gun", "Billboard", "Infrastructure Hub", "Territorial Claim Unit",
    "Sovereignty Hub",
    # deployables
    "Mobile Depot", "Mobile Tractor Unit", "Mobile Cyno Inhibitor",
    "Mobile Cynosural Inhibitor", "Mobile Scan Inhibitor", "Mobile Siphon Unit",
    "Mobile Warp Disruptor", "Interdiction Sphere", "Warp Disruption Probe",
    # Upwell and other structures
    "Astrahus", "Fortizar", "Keepstar", "Raitaru", "Azbel", "Sotiyo",
    "Athanor", "Tatara", "Ansiblex Jump Gate", "Ansiblex Jump Bridge",
    "Pharolux Cyno Beacon", "Tenebrex Cyno Jammer", "Metenox Moon Drill",
    "Orbital Skyhook", "Mercenary Den", "Upwell Palatine Keepstar",
    "'Moreau' Fortizar", "'Draccous' Fortizar", "'Horizon' Fortizar",
    "'Marginis' Fortizar", "'Prometheus' Fortizar",
)

# A whole word that marks a type text as a non-ship however the rest reads
# ("Sun G5 (Yellow)", "Caldari Navy Sentry Gun", "Planet IV - Station").
# ShipIndex drops any word that also occurs in a real ship name.
NON_SHIP_WORDS: frozenset[str] = frozenset({
    "celestial", "sun", "planet", "moon", "asteroid", "stargate", "station",
    "beacon", "wreck", "container", "sentry", "billboard", "biomass",
    "astrahus", "fortizar", "keepstar", "raitaru", "azbel", "sotiyo",
    "athanor", "tatara", "ansiblex", "pharolux", "tenebrex", "metenox",
    "skyhook",
})


class ShipIndex:
    """Name -> :class:`Ship` lookup tolerant of OCR and truncation, that
    refuses text which reads more like a non-ship (see :meth:`match`)."""

    MIN_PREFIX = 4        # a truncated cell must keep at least this many chars
    FUZZY_CUTOFF = 0.82

    def __init__(self, ships: Iterable[Ship], not_ships: Iterable[str] = (),
                 self_named: Iterable[str] = ()):
        """``not_ships`` join the built-in non-ship vocabulary. ``self_named``
        are non-ships whose overview Name IS their type (drones, fighters):
        their rows already go by :func:`is_npc_row`, so they refuse an exact,
        word or fuzzy match but never contest a truncated hull."""
        self._by_key: dict[str, Ship] = {}
        for ship in ships:
            if ship.name:
                self._by_key.setdefault(_norm(ship.name), ship)
        self._keys = sorted(self._by_key)
        # Ships win on exact equality: a real hull name is never a non-ship.
        contest = {_norm(t) for t in (*NON_SHIP_TYPES, *not_ships) if t}
        named = {_norm(t) for t in self_named if t}
        self._contest_keys = sorted(k for k in contest
                                    if k and k not in self._by_key)
        self._ns_keys = sorted(k for k in contest | named
                               if k and k not in self._by_key)
        self._named_keys = sorted(k for k in named if k and k not in self._by_key)
        self._ns_set = frozenset(self._ns_keys)
        ship_words = {w for k in self._keys for w in k.split()}
        self._ns_words = NON_SHIP_WORDS - ship_words

    def __len__(self) -> int:
        return len(self._by_key)

    def exact(self, text: str) -> Ship | None:
        """The ship whose name is exactly ``text`` (case / spacing folded):
        no truncation, no fuzz."""
        return self._by_key.get(_norm(text))

    def prefixes_self_named(self, text: str) -> bool:
        """True when ``text`` (ellipsis stripped, MIN_PREFIX+ chars) is a
        strict prefix of a ``self_named`` non-ship: the clipped Name or Type
        of a drone or fighter row could read like this ("Caldari Navy..."
        for a Caldari Navy Hornet)."""
        key = _norm(strip_ellipsis(text)[0])
        return len(key) >= self.MIN_PREFIX and any(
            k != key and k.startswith(key) for k in self._named_keys)

    def spells_same_self_named(self, a: str, b: str) -> bool:
        """True when ``a`` and ``b`` (ellipsis stripped, MIN_PREFIX+ chars)
        both prefix (or equal) one ``self_named`` name: two clips of the same
        drone or fighter ("Caldari" and "Caldari Navy..." of a Caldari Navy
        Hornet), not a pilot's Alliance "Federation Pact" beside a
        "Federati..." clip of his Comet."""
        ka = _norm(strip_ellipsis(a)[0])
        kb = _norm(strip_ellipsis(b)[0])
        if min(len(ka), len(kb)) < self.MIN_PREFIX:
            return False
        return any(k.startswith(ka) and k.startswith(kb)
                   for k in self._named_keys)

    def _best(self, key: str, truncated: bool, keys: Sequence[str],
              unique: bool) -> tuple[str, float] | None:
        """``(candidate, score)`` for ``key`` among ``keys``: a prefix of a
        truncated text scores 1.0, otherwise the difflib ratio. With
        ``unique`` an ambiguous answer (two prefixes, two near-equal fuzzy
        candidates) is None; without it any candidate will do."""
        if truncated and len(key) >= self.MIN_PREFIX:
            cands = [k for k in keys if k.startswith(key)]
            if cands:
                if unique and len(cands) > 1:
                    return None   # ambiguous prefix: refuse rather than guess
                return cands[0], 1.0
        close = difflib.get_close_matches(key, keys, n=2,
                                          cutoff=self.FUZZY_CUTOFF)
        if not close:
            return None
        r0 = difflib.SequenceMatcher(None, key, close[0]).ratio()
        # Two near-equal candidates ("Sabre"/"Sabr" style) = not confident.
        if unique and len(close) == 2:
            r1 = difflib.SequenceMatcher(None, key, close[1]).ratio()
            if r0 - r1 < 0.05:
                return None
        return close[0], r0

    def match(self, text: str) -> Ship | None:
        """The ship ``text`` names, or None.

        An exact ship name wins. An exact non-ship, or a text with a non-ship
        word in it, is None. Otherwise the best ship candidate (unique prefix
        of "..."-truncated text, else difflib ratio >= FUZZY_CUTOFF) must beat
        the best non-ship candidate scored the same way, so "Celestial" is not
        fuzzed into the Celestis. EVE also CLIPS a narrow column without an
        ellipsis ("Celesti"), so a text of MIN_PREFIX+ chars that prefixes a
        non-ship is refused too: it is ambiguous, and guessing adds a phantom
        hostile, while refusing drops the row into ``ParsedScan.ignored``
        where the count is disclosed.

        A ``self_named`` non-ship (drone, fighter) never ties a truncated
        hull: when the ship candidate is a "..."-prefix, when the text is an
        unellipsised clip of it (a strict prefix: "Caldari Navy Ho" fuzzes
        closer to the Caldari Navy Hornet drone than to the Hookbill), and in
        the clip rule, only the built-ins and ``not_ships`` compete. Their
        own rows go by :func:`is_npc_row` (Name "Federation Navy Hammerhead" /
        Type "Federati..."), so a pilot in a Federation Navy Comet keeps his
        hull."""
        body, truncated = strip_ellipsis(text)
        key = _norm(body)
        if not key:
            return None
        hit = self._by_key.get(key)
        if hit is not None:
            return hit
        if key in self._ns_set or not self._ns_words.isdisjoint(key.split()):
            return None
        ship = self._best(key, truncated, self._keys, unique=True)
        if ship is None:
            return None
        prefix = truncated and ship[1] == 1.0
        clip = not truncated and ship[0].startswith(key)
        pool = self._contest_keys if prefix or clip else self._ns_keys
        other = self._best(key, truncated, pool, unique=False)
        if other is not None and other[1] >= ship[1]:
            return None
        if not truncated and len(key) >= self.MIN_PREFIX \
                and any(k.startswith(key) for k in self._contest_keys):
            return None
        return self._by_key[ship[0]]


def tier_of(group: str, tiers: Mapping[str, int] | None = None) -> int:
    return (tiers or DEFAULT_TIERS).get(group, DEFAULT_TIER)


# ---------------------------------------------------------------------------
# Rows and columns
# ---------------------------------------------------------------------------

HEADER_WORDS: dict[str, str] = {
    "name": "name", "type": "type", "ship type": "type", "ship": "type",
    "distance": "distance", "corporation": "corporation", "corp": "corporation",
    "alliance": "alliance", "tag": "tag", "velocity": "velocity",
    "faction": "faction", "militia": "militia", "size": "size",
}
_DISTANCE = re.compile(r"^[<>~]?\s*\d[\d,.\s]*\s*(m|km|au)$", re.IGNORECASE)
# A Velocity cell ("1,234 m/s", "<1 m/s", "0 m/s"), or its unit split off
# ("m/s"): never a name, a hull or a ticker. Read as free text it once named
# pilots "0 m s" / "1 m s" in header-less captures.
_VELOCITY = re.compile(r"^[<>~]?[\d,.\s]*m\s*/\s*s(?:ec)?$", re.IGNORECASE)
# A corp / alliance ticker ("[GOON]", "<HORDE>"), its brackets as the OCR
# garbles them ("{GOON]", "(GOON}", "|GOON|"). The closing bracket is
# optional: OCR loses it at a column edge, and so is the opening one, but a
# half-bracketed ticker is upper case, as parse_org_tag reads it ("GOON]",
# "{GOON"): "[Rex" is the name "Rex" behind a stray bracket. A "|" opens one
# only with a closer: alone it is an overview icon misread before a name
# ("|Xan Vortan"). Such a cell is never a pilot name.
_TICKER = re.compile(r"^(?:[\[<({|].{1,8}[\]>)}|]|[\[<({][A-Z0-9.\-]{1,5}"
                     r"|[A-Z0-9.\-]{1,5}[\]>)}])$")
# The same with BOTH brackets read: never a hull either, even when its letters
# spell one ("[RAVEN]"). A lone leading "[" may be OCR junk on a Type cell.
_CLOSED_TICKER = re.compile(r"^[\[<({|].{1,8}[\]>)}|]$")
_NAME_CHARS = re.compile(r"[^0-9A-Za-z' \-.]")
# A distance the detector split in two ("924" | "km"). A unit cell is never a
# name or a free-text cell: six of them once won the header-less name-column
# vote, naming six pilots "km". Same number grammar as _DISTANCE ("1 882",
# "~ 5,000"). Only "km" / "AU" are units on their own: a lone "m" / "M" is a
# unit only after a number (see _unit_ids), else it is a letter of a name.
_NUMBER_ONLY = re.compile(r"^[<>~]?\s*\d[\d,.\s]*$")
_UNIT_ONLY = re.compile(r"^(m|km|au)$", re.IGNORECASE)
_LONG_UNIT = re.compile(r"^(km|au)$", re.IGNORECASE)
_DISTANCE_JOIN = 1.5     # max number -> unit gap, in median text heights
# ... or fused with the cell beside it ("924 km Axel Corbo"): the detector
# bridges a right-aligned distance and a narrow column gap.
_FUSED_DISTANCE = re.compile(
    r"^([<>~]?\s*\d[\d,.\s]*?\s*(?:m|km|au))\s+(\S.*)$", re.IGNORECASE)
# Max gap between two pieces of ONE name in header-less mode, in median text
# heights (box coordinates). The detector's boxes are unclipped, so a split's
# box gap is NOT the ink gap: forced splits of rendered names (Tahoma, Segoe
# UI, Verdana, Arial at 11-13 px) measured -0.53 h .. +0.60 h, letter and
# word splits alike. 1.2 h keeps a 2x margin over that; a neighbouring
# column is held off by the column rule in _join_name_pieces, not by the gap.
_WORD_GAP = 1.2
# The measured maximum split gap above (+0.60 h). A lone glyph farther than
# this from its neighbour is no letter the detector cut off (a Tag column's
# "1"), and a one-row capture, which has no other row to show a column,
# joins nothing farther than this.
_GLYPH_GAP = 0.6
# Header mode: a Name cell whose right edge comes within this many header
# heights of the next column's header text may be cut off with its "..."
# lost (ScanRow.name_clipped). Its ESI check decides (ScanSession.resolve_clipped).
_CLIP_ZONE = 0.6
# Never an EVE name character: a piece holding one (a garbled ticker
# "{WINGS]", a velocity "1,234 m/s") ends a header-less name join.
_NOT_NAME = re.compile(r"[\[\]{}()<>|/]")


@dataclass(frozen=True)
class OrgTag:
    """A corporation / alliance the overview showed beside a pilot.

    ``text``: the ticker, upper-cased ("WINGS"), or for ``kind == "name"``
    the full corporation / alliance name as read. ``kind``: ``"corp"``
    (closing ``]``), ``"alliance"`` (closing ``>``), ``"any"`` (closing
    bracket unreadable or garbled), ``"name"`` (a full name from a header
    Corporation / Alliance column). The bracket kind is only a HINT: one
    episode's captures can come from overview tabs that show corp tickers
    and tabs that show alliance tickers, and OCR garbles the brackets that
    would tell them apart. Only a header Corporation / Alliance column sets
    the kind with authority (``ScanRow.header_orgs``).

    ``partial``: the closing bracket is MISSING ("{WNG", the column or the
    OCR may have cut the ticker short), so ``text`` is only a PREFIX of the
    real ticker: compare it as a prefix, never count it as a contradiction.
    A garbled closer (``}`` ``)`` ``|``) is still a closer, and a 5-character
    ticker (EVE's maximum) cannot have been cut, so neither is partial."""
    text: str
    kind: str
    partial: bool = False


_ORG_OPENERS = "[{(<|"
_ORG_CLOSERS = "]})>|"
_ORG_KIND = {"]": "corp", ">": "alliance"}
_TICKER_MAX = 5           # EVE's longest ticker
# A ticker glued to the front or back of a name cell ("[WINGS] Axel Corbo",
# "Axel Corbo <SNIGG>"). A glued ticker must be upper case (EVE's are), so
# a type text's "(Blue)" stays put. Half-bracketed forms must also stand
# apart by a space: a name never holds a bracket, but "Bob]" may be a name
# with edge junk, while "WINGS]" is a ticker that lost its opener. A fully
# bracketed span (_LEAD_SPAN / _TRAIL_SPAN) at an end that is no ticker
# ("[ABC DE]", "(Blue)") ends the peeling at that end: its halves are never
# tickers of their own.
_LEAD_SPAN = re.compile(r"\s*([\[{(<|][^\[\]{}()<>|]{1,12}[\]})>|])")
_TRAIL_SPAN = re.compile(r"([\[{(<|][^\[\]{}()<>|]{1,12}[\]})>|])\s*$")
_GLUED_CLOSED = re.compile(r"[\[{(<|][A-Z0-9.\- ]{1,9}[\]})>|]")
_LEAD_HALF = re.compile(r"\s*([\[{(<][A-Z0-9.\-]{1,5}|[A-Z0-9.\-]{1,5}[\]>)}])"
                        r"(?=\s+\S)")
_TRAIL_HALF = re.compile(r"(?<=\s)([\[{(<][A-Z0-9.\-]{1,5}|[A-Z0-9.\-]{1,5}[\]>)}])"
                         r"\s*$")
# A trailing ticker the column cut off ("Axel Corbo <SN..."): the "..." is
# the ticker's, so the name before it is whole. Dropped, never a tag. Not
# after "(": a type text is cut inside its parentheses ("Sun G5 (Y..."), nor
# after a lone "|": an icon misread before a cut name ("|AXEL...").
_CUT_TAG = re.compile(r"(?:(?<=\s)|^)([\[{<][A-Z0-9.\-]{1,5}?(?:\.\.\.|…|\.\.))"
                      r"\s*$")
# A name beside a HALF-bracketed ticker ("[AXE Corbo": ticker AXE + "Corbo",
# or the name "AXE Corbo" behind a stray "["), peeled off one cell or split
# off by the detector, reads below Pilot.uncertain's 0.85, so it stays
# uncertain and goes to the rescue.
_HALF_TAG_CONF = 0.84


def parse_org_tag(text: str) -> OrgTag | None:
    """The ticker ``text`` reads as, or None. Openers ``[ { ( < |`` and
    closers ``] } ) > |`` (OCR garbles them), 1-5 ticker characters (any case
    when both brackets are read, else upper case and no space), upper-cased.
    A "|" counts only beside another bracket. A "..." clip is never a
    ticker, nor is a distance ("<500 m", "<5AU"), a velocity ("(0 m/s)")
    or a bare number ("<500",
    a velocity that lost its unit). Linear: no regex backtracking."""
    t = (text or "").strip()
    if not t or _DISTANCE.match(t) or _NUMBER_ONLY.match(t):
        return None
    opener = t[0] if t[0] in _ORG_OPENERS else ""
    body = t[1:] if opener else t
    closer = body[-1] if body and body[-1] in _ORG_CLOSERS else ""
    body = re.sub(r"\s+", " ", (body[:-1] if closer else body).strip())
    if not (opener or closer) or not 1 <= len(body) <= _TICKER_MAX \
            or _VELOCITY.match(body):
        return None
    if (not re.fullmatch(r"[A-Za-z0-9.\- ]+", body)
            or not re.search(r"[A-Za-z0-9]", body) or body.endswith("..")):
        return None
    if not (opener and closer) and (
            (opener or closer) == "|"
            or not re.fullmatch(r"[A-Z0-9.\-]+", body)):
        return None
    return OrgTag(body.upper(), _ORG_KIND.get(closer, "any"),
                  partial=not closer and len(body) < _TICKER_MAX)


def _is_half_tag(text: str) -> bool:
    """A ticker that misses its opener or its closer ("[AXE", "CORBO]")."""
    t = text.strip()
    return (parse_org_tag(t) is not None
            and not (t[0] in _ORG_OPENERS and t[-1] in _ORG_CLOSERS))


def _peel_org_tags(text: str) -> tuple[int, int, list]:
    """``(start, end, pieces)``: ``text[start:end]`` is what is left of a
    cell once the tickers glued to its front and back are peeled off;
    ``pieces`` = ``(start, end, OrgTag | None, half)`` per peeled span, None
    for a cut-off trailing ticker (dropped), ``half`` for a half-bracketed
    one. A whole-cell ticker is one piece and an empty rest."""
    n = len(text)
    whole = parse_org_tag(text)
    if whole is not None:
        return n, n, [(0, n, whole, _is_half_tag(text))]
    pieces: list = []
    s, e = 0, n

    def closed(m) -> OrgTag | None:
        span = m.group(1)
        return parse_org_tag(span) if _GLUED_CLOSED.fullmatch(span) else None

    while s < e:            # leading tickers
        m = _LEAD_SPAN.match(text, s, e)
        half = m is None
        if half:
            m = _LEAD_HALF.match(text, s, e)
        tag = None if m is None else (parse_org_tag(m.group(1)) if half
                                      else closed(m))
        if tag is None:
            break
        pieces.append((m.start(1), m.end(1), tag, half))
        s = m.end(1)
    m = _CUT_TAG.search(text[s:e])
    if m is not None:
        pieces.append((s + m.start(1), s + m.end(1), None, False))
        e = s + m.start(1)
    while s < e:            # trailing tickers
        seg = text[s:e]
        m = _TRAIL_SPAN.search(seg)
        half = m is None
        if half:
            m = _TRAIL_HALF.search(seg)
        tag = None if m is None else (parse_org_tag(m.group(1)) if half
                                      else closed(m))
        if tag is None:
            break
        pieces.append((s + m.start(1), s + m.end(1), tag, half))
        e = s + m.start(1)
    return s, e, pieces


def split_org_tags(text: str) -> tuple[str, tuple[OrgTag, ...]]:
    """``(rest, tags)``: ``text`` with the tickers glued to its front and
    back split off (``"[WINGS] Axel Corbo <SNIGG>"`` -> ``"Axel Corbo"``,
    WINGS and SNIGG). A cut-off trailing ticker is dropped."""
    s, e, pieces = _peel_org_tags(text)
    tags = tuple(p[2] for p in sorted(pieces, key=lambda p: p[0])
                 if p[2] is not None)
    return text[s:e].strip(), tags


@dataclass(frozen=True)
class Cell:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    conf: float

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2.0


def as_cells(lines: Iterable) -> list[Cell]:
    """Accept ``overview_ocr.OcrLine`` objects or plain 6-tuples."""
    out = []
    for ln in lines:
        if isinstance(ln, Cell):
            out.append(ln)
        elif hasattr(ln, "text"):
            out.append(Cell(ln.x0, ln.y0, ln.x1, ln.y1, ln.text, ln.conf))
        else:
            x0, y0, x1, y1, text, conf = ln
            out.append(Cell(x0, y0, x1, y1, text, conf))
    return [c for c in out if c.text.strip()]


def _median(values: Sequence[float]) -> float:
    s = sorted(values)
    if not s:
        return 0.0
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0


def group_rows(cells: Sequence[Cell]) -> list[list[Cell]]:
    """Cells grouped into visual rows, top to bottom, each row left to right."""
    if not cells:
        return []
    tol = 0.5 * _median([c.y1 - c.y0 for c in cells])
    rows: list[list[Cell]] = []
    centre = None
    for c in sorted(cells, key=lambda c: c.cy):
        if rows and abs(c.cy - centre) <= tol:
            rows[-1].append(c)
            centre = sum(x.cy for x in rows[-1]) / len(rows[-1])
        else:
            rows.append([c])
            centre = c.cy
    return [sorted(r, key=lambda c: c.x0) for r in rows]


def _number_ids(row: Sequence[Cell]) -> set[int]:
    """id()s of the cells in ``row`` (left to right) that are distance
    numbers: number-only, and not a digit glyph of a name (a ONE-character
    number-only piece within ``_GLYPH_GAP`` of a letter-bearing piece on its
    left, the "0" of "D" | "0" | "m"). A longer number beside a name
    ("Quintessential O" | "1,882" | "km") is a distance number."""
    glyph = _GLYPH_GAP * _median([c.y1 - c.y0 for c in row])
    out: set[int] = set()
    for i, c in enumerate(row):
        text = c.text.strip()
        if not _NUMBER_ONLY.match(text):
            continue
        prev = row[i - 1] if i else None
        if (len(text) == 1 and prev is not None
                and re.search(r"[A-Za-z]", prev.text)
                and c.x0 - prev.x1 <= glyph):
            continue
        out.add(id(c))
    return out


def _unit_ids(row: Sequence[Cell]) -> set[int]:
    """id()s of the unit cells in ``row`` (left to right): ``km`` / ``AU``
    alone, or ``m`` / ``M`` right after a distance number. A lone "M"
    anywhere else is a letter the detector cut off a name ("M" | "ira")."""
    numbers = _number_ids(row)
    out: set[int] = set()
    for i, c in enumerate(row):
        text = c.text.strip()
        if _LONG_UNIT.match(text) or (
                _UNIT_ONLY.match(text) and i and id(row[i - 1]) in numbers):
            out.add(id(c))
    return out


def merge_split_distances(row: Sequence[Cell]) -> list[Cell]:
    """``row`` (left to right) with each distance-number cell that is
    followed, within ``_DISTANCE_JOIN`` median text heights, by a unit-only
    cell (``m`` / ``km`` / ``AU``) folded into ONE ``"<num> <unit>"`` cell."""
    cells = list(row)
    if not cells:
        return []
    limit = _DISTANCE_JOIN * _median([c.y1 - c.y0 for c in cells])
    numbers = _number_ids(cells)
    out: list[Cell] = []
    i = 0
    while i < len(cells):
        c = cells[i]
        nxt = cells[i + 1] if i + 1 < len(cells) else None
        if (nxt is not None and id(c) in numbers
                and _UNIT_ONLY.match(nxt.text.strip())
                and nxt.x0 - c.x1 <= limit):
            out.append(Cell(c.x0, min(c.y0, nxt.y0), max(c.x1, nxt.x1),
                            max(c.y1, nxt.y1),
                            c.text.strip() + " " + nxt.text.strip(),
                            min(c.conf, nxt.conf)))
            i += 2
        else:
            out.append(c)
            i += 1
    return out


def split_fused_distances(row: Sequence[Cell]) -> list[Cell]:
    """``row`` with each cell that reads ``"<distance> <rest>"`` (the
    detector fused a right-aligned distance with the name beside it:
    ``"924 km Axel Corbo"``) split in two. The x span is apportioned by
    character count, so header mode's cell-centre test can file each part
    in its own column. A name that only starts with digits ("88 Dragons")
    has no unit and stays whole."""
    out: list[Cell] = []
    for c in row:
        text = c.text.strip()
        m = _FUSED_DISTANCE.match(text)
        if m is None:
            out.append(c)
            continue
        per = (c.x1 - c.x0) / float(len(text))
        out.append(Cell(c.x0, c.y0, c.x0 + per * m.end(1), c.y1,
                        m.group(1), c.conf))
        out.append(Cell(c.x0 + per * m.start(2), c.y0, c.x1, c.y1,
                        m.group(2), c.conf))
    return sorted(out, key=lambda c: c.x0)


#: split_glued_tags's anchors: ``id(cell) -> (cell, x0)``. The cell itself
#: is kept so a lookup checks identity (:func:`_anchor_x`): an id() can be
#: reused once its cell is gone (merge_split_distances replaces cells).
Anchors = dict[int, tuple[Cell, float]]


def _anchor_x(anchors: Mapping[int, tuple[Cell, float]], cell: Cell,
              default: float) -> float:
    hit = anchors.get(id(cell))
    return hit[1] if hit is not None and hit[0] is cell else default


def split_glued_tags(row: Sequence[Cell]) -> tuple[list[Cell], Anchors]:
    """``(cells, anchors)``: ``row`` with each ticker glued to the front or
    back of a cell (``"[WINGS] Axel Corbo <SNIGG>"``) split into its own
    cell, x span apportioned by character count (as split_fused_distances),
    so header mode files each part and a name never carries a ticker. A
    trailing ticker the column cut off ("<SN...") is dropped. A rest that
    lost a HALF-bracketed ticker keeps at most ``_HALF_TAG_CONF``: the split
    is a guess ("[AXE Corbo"). ``anchors``: each rest cell that lost a
    LEADING ticker -> the x0 the detector box started at, so header-less
    mode can align names behind tickers of different widths (_content_parse
    votes with and without them)."""
    out: list[Cell] = []
    anchors: Anchors = {}
    for c in row:
        text = c.text.strip()
        s, e, pieces = _peel_org_tags(text)
        if not pieces or (len(pieces) == 1 and pieces[0][2] is not None
                          and (pieces[0][0], pieces[0][1]) == (0, len(text))):
            out.append(c)
            continue
        per = (c.x1 - c.x0) / float(len(text))
        out.extend(Cell(c.x0 + per * a, c.y0, c.x0 + per * b, c.y1,
                        text[a:b], c.conf) for a, b, tag, _ in pieces if tag)
        rest = text[s:e]
        a = s + len(rest) - len(rest.lstrip())
        b = e - (len(rest) - len(rest.rstrip()))
        if b > a:
            conf = c.conf
            if any(half for *_, half in pieces):
                conf = min(conf, _HALF_TAG_CONF)
            cell = Cell(c.x0 + per * a, c.y0, c.x0 + per * b, c.y1,
                        text[a:b], conf)
            out.append(cell)
            if s > 0:
                anchors[id(cell)] = (cell, c.x0)
    return sorted(out, key=lambda c: c.x0), anchors


def _piece_sep(prev_piece: str, piece: str, gap: float,
               height: float) -> str | None:
    """Separator between two pieces of one split cell, ``gap`` px apart
    (box gap; ``height`` = median text height). A lone glyph within
    ``_GLYPH_GAP`` heights is a letter the detector cut off its word (after
    an open "A" / "C", around a round "O" / "0"), so it is glued on (``""``).
    A lone glyph farther off is no split-off letter: ``None``, which ends a
    header-less join and becomes a space in header mode. Anything longer is
    a word, joined with a space. Box geometry cannot tell a letter split
    from a word split (see _WORD_GAP). A piece's trailing ellipsis does not
    count as glyphs: a split-off last letter carrying the clip ("0...") is a
    lone glyph too, and past the split gap it stays a word (a space), since
    the "..." already ends the name.

    Known limitation: a lone glyph at a word boundary whose space also split
    glues the two words, "Mira" | "C" | "orvane" -> "MiraCorvane". The name
    rescue compensates: its spelling variants insert a space or a round
    glyph at any position. A lone glyph whose spaces BOTH split loses two
    spaces, "Joe" | "A" | "Smith" -> "JoeASmith"; the rescue's single-edit
    variants cannot restore that, accepted as rare."""
    body, clipped = strip_ellipsis(piece)
    if len(prev_piece.strip()) == 1 or len(body.strip()) == 1:
        if gap <= _GLYPH_GAP * height:
            return ""
        return " " if clipped else None
    return " "


def header_role(text: str) -> str | None:
    key = _norm(text)
    if key in HEADER_WORDS:
        return HEADER_WORDS[key]
    close = difflib.get_close_matches(key, list(HEADER_WORDS), n=1, cutoff=0.8)
    return HEADER_WORDS[close[0]] if close else None


def find_header(rows: Sequence[Sequence[Cell]]) -> int | None:
    """Index of the header row: >= 2 header words, one of them Name or Type."""
    for i, row in enumerate(rows):
        roles = [header_role(c.text) for c in row]
        hits = [r for r in roles if r]
        if len(hits) >= 2 and ("name" in hits or "type" in hits) \
                and len(hits) * 2 >= len(row):
            return i
    return None


def clean_pilot_name(text: str) -> tuple[str, bool]:
    """``(name, truncated)``. Keeps only EVE's character-name alphabet
    (letters, digits, space, apostrophe, hyphen, period). Edge junk such as
    an overview icon misread as ``|`` is dropped, and so are tickers glued
    to either end (:func:`split_org_tags`)."""
    text, _ = split_org_tags(text.replace("’", "'").strip())
    body, truncated = strip_ellipsis(text)
    body = _NAME_CHARS.sub(" ", body)
    body = re.sub(r"\s+", " ", body).strip(" -.'")
    return body, truncated


#: EVE's shortest character name. A shorter cleaned read is a fragment (the
#: "A" of a split "Axel Corbo", a stray "km"), never a pilot: both parse
#: modes leave that row unnamed.
MIN_NAME_LEN = 3


def _row_name(cell: Cell | None) -> tuple[str, bool, float]:
    """``(name, truncated, conf)`` of a row's Name cell; ``("", False, 0.0)``
    when there is none or it cleans to fewer than :data:`MIN_NAME_LEN`
    characters."""
    if cell is None:
        return "", False, 0.0
    name, truncated = clean_pilot_name(cell.text)
    if len(name) < MIN_NAME_LEN:
        return "", False, 0.0
    return name, truncated, cell.conf


def is_npc_row(name_text: str, type_text: str, ships: ShipIndex) -> bool:
    """NPCs and objects show their type (or a variant) as their name:
    Name "Amarr Sentry" / Type "Amarr Se", Name "Blinding Leshak" / Type
    "Blinding Leshak". True when the two are equal, or the shorter (5+ chars,
    ellipsis stripped) prefixes the longer. A pilot named after his hull
    stays a pilot: when the Type is the shorter side and the name runs on
    past the full name of the hull it matches ("Hurricane Joe" in a
    "Hurrican" clip of the Hurricane), and "Raven Lord" with Type "Raven..."
    (an exact hull name wins over the ellipsis) is kept. A Type that matches
    no hull (an ambiguous or non-ship clip) gives the name nothing to run
    past, so that row is left out.

    Equality is also tested with every space removed, so an NPC name the
    detector split mid-word ("Guard" | "ian") still matches. The prefix test
    is not: a squashed "Raven Na..." clip ("ravenna") would prefix pilot
    "Ravenna Blackwood"."""
    name_key = _norm(clean_pilot_name(name_text)[0])
    type_key = _norm(strip_ellipsis(type_text)[0])
    if not name_key or not type_key:
        return False
    if name_key == type_key \
            or name_key.replace(" ", "") == type_key.replace(" ", ""):
        return True
    short, long_ = sorted((name_key, type_key), key=len)
    if len(short) < 5 or not long_.startswith(short):
        return False
    if short != type_key:
        return True
    hit = ships.match(type_text)
    hull = _norm(hit.name) if hit is not None else ""
    return not (hull and len(name_key) > len(hull)
                and name_key.startswith(hull))


@dataclass(frozen=True)
class ScanRow:
    name: str            # "" when the capture carried no readable name
    name_truncated: bool
    name_conf: float
    ship: Ship
    distance: str
    raw_type: str
    # Possibly cut off with no readable "...": header mode saw the Name cell
    # run up to the next column (_CLIP_ZONE). Content mode never sets it.
    name_clipped: bool = False
    # Every ticker / org name the row showed, left to right: tickers glued to
    # the name or in a cell of their own, and header Corporation / Alliance
    # columns. Never a Tag column. header_orgs = the subset read from a header
    # Corporation / Alliance column (kind authoritative, SeenTag.from_header).
    orgs: tuple[OrgTag, ...] = ()
    header_orgs: tuple[OrgTag, ...] = ()


@dataclass(frozen=True)
class ParsedScan:
    rows: tuple[ScanRow, ...]
    ignored: tuple[str, ...]     # type texts of non-ship / NPC rows
    mode: str                    # "header" | "content" | "empty"
    columns: tuple[str, ...] = ()  # header roles found, left to right


def _join_name_pieces(first: Cell, row: Sequence[Cell], type_cell: Cell,
                      columns: set[int], max_gap: float = _WORD_GAP) -> Cell:
    """``first`` (the name-column cell) plus every piece to its right whose
    gap to the previous piece is at most ``max_gap`` median text heights.
    Stops at the Type cell, a distance, a ticker, a unit, a piece holding a
    character no name has (``_NOT_NAME``), a letterless piece of two or more
    characters (a split velocity "345", a security status "-5.2"; a lone
    "..." still joins), a cell of another populated text column
    (``columns``: ids), or a lone glyph past ``_GLYPH_GAP``. A clipped
    piece ("Quintessenti..." or a lone "...") ends the name: whatever
    follows it is another column. So a numeric word split off a name
    ("Agent" | "47") is lost, the accepted trade-off. A text cell of a
    column that only ONE row populates is not in ``columns`` and joins
    when within the gap (see _content_parse)."""
    if strip_ellipsis(first.text)[1]:
        return first
    height = _median([c.y1 - c.y0 for c in row])
    limit = max_gap * height
    units = _unit_ids(row)
    start = next(i for i, c in enumerate(row) if c is first)
    joined, last = first, first
    for c in row[start + 1:]:
        text = c.text.strip()
        gap = c.x0 - last.x1
        if (c is type_cell or _DISTANCE.match(text) or _TICKER.match(text)
                or _VELOCITY.match(text) or id(c) in units or id(c) in columns
                or _NOT_NAME.search(text) or gap > limit
                or (len(strip_ellipsis(text)[0]) > 1
                    and not re.search(r"[A-Za-z]", text))):
            break
        body, clipped = strip_ellipsis(text)
        sep = "" if not body else _piece_sep(last.text, text, gap, height)
        if sep is None:
            break
        joined = Cell(joined.x0, min(joined.y0, c.y0), max(joined.x1, c.x1),
                      max(joined.y1, c.y1), joined.text.rstrip() + sep + text,
                      min(joined.conf, c.conf))
        last = c
        if clipped:
            break
    return joined


def _dedup(tags: Iterable[OrgTag]) -> tuple[OrgTag, ...]:
    return tuple(dict.fromkeys(tags))


def _half_tag_beside(row: Sequence[Cell], name: Cell) -> bool:
    """A half-bracketed ticker cell ("[AXE", "CORBO]") within ``_WORD_GAP``
    of the (joined) ``name`` cell, either side: the detector split a read
    such as "[AXE Corbo" at the space, so the ticker / name boundary is a
    guess, as when split_glued_tags peels it (``_HALF_TAG_CONF``)."""
    lim = _WORD_GAP * _median([c.y1 - c.y0 for c in row])
    for c in row:
        if c is name or not _is_half_tag(c.text):
            continue
        if c.x0 < name.x0 and name.x0 - c.x1 <= lim:
            return True
        if c.x0 > name.x0 and c.x0 - name.x1 <= lim:
            return True
    return False


def _content_parse(rows, ships: ShipIndex, anchors: Anchors | None = None):
    """No header: classify each cell by what it says (see module docstring).
    ``anchors``: split_glued_tags's (a name cell -> the x0 its detector box
    started at, before a leading ticker was peeled off)."""
    anchors = anchors or {}
    # A label "[TICK] Name" starts its NAME at a different x on every row
    # (tickers differ in width). Anchored, a name sits at its label's start:
    # split_glued_tags's anchor, or the x0 of a ticker within a word gap on
    # its left (the detector split the label at the space).
    adj: dict[int, tuple[Cell, float]] = {}
    for row in rows:
        h = _median([c.y1 - c.y0 for c in row])
        for p, c in zip(row, row[1:]):
            if (parse_org_tag(p.text) is not None
                    and c.x0 - p.x1 <= _WORD_GAP * h):
                start = _anchor_x(adj, p, _anchor_x(anchors, p, p.x0))
                adj[id(c)] = (c, start)

    def anchored(c: Cell) -> float:
        return _anchor_x(adj, c, _anchor_x(anchors, c, c.x0))

    def raw(c: Cell) -> float:
        return c.x0

    left = raw
    staged = []          # (ship, type cell, distance, [free cells], row)
    ignored = []
    free_all: list[tuple[Cell, int]] = []      # (free cell, staged index)
    for row in rows:
        best = None
        hulls = []           # every cell that reads as a hull
        units = _unit_ids(row)
        for c in row:
            # A distance, a velocity or a ticker is never the Type, even when
            # it reads as one: pilot "Pilot Gamma" in a Raven with [RAVEN].
            text = c.text.strip()
            if _DISTANCE.match(text) or _CLOSED_TICKER.match(text) \
                    or _VELOCITY.match(text) \
                    or parse_org_tag(text) is not None or id(c) in units:
                continue
            hit = ships.match(c.text)
            if hit is None:
                continue
            hulls.append(c)
            if best is None or c.conf > best[1].conf:
                best = (hit, c)
        distance = next((c.text for c in row if _DISTANCE.match(c.text.strip())), "")
        if best is None:
            # A row of pure free text with no ship is a drone/NPC/structure,
            # or noise. Disclose the longest text as the "type" it had.
            if len(row) >= 2:
                ignored.append(max(row, key=lambda c: len(c.text)).text)
            continue
        # Name and Type both read as the hull (an NPC "Guardian" / Guardian):
        # without a header either could be the name, so it is an NPC only
        # when it is one both ways round. The real Type cell may sit outside
        # the name column, so the column test below would miss it.
        #
        # A drone or fighter row is that case with only ONE hull reading:
        # self-named types never contest a truncated hull (ShipIndex.match),
        # so Name "Caldari Navy..." reads as the Hookbill while its Type
        # "Caldari" reads as nothing. When the chosen text prefixes such a
        # name, every other text cell that spells the SAME drone is a rival
        # too. Only then: always doing it would drop real pilots (pilot
        # "Algos Navy Issue Fan" next to an "Algos Na" clip of his hull passes
        # the test both ways round), and so would any cell (a Comet pilot's
        # Alliance "Federation Pact" beside his "Federati..." Type).
        rivals = hulls
        if ships.prefixes_self_named(best[1].text):
            rivals = [c for c in row if not _DISTANCE.match(c.text.strip())
                      and not _TICKER.match(c.text.strip())
                      and (c in hulls
                           or ships.spells_same_self_named(c.text,
                                                           best[1].text))]
        if any(c is not best[1]
               and is_npc_row(c.text, best[1].text, ships)
               and is_npc_row(best[1].text, c.text, ships) for c in rivals):
            ignored.append(best[1].text)
            continue
        free = [c for c in row if c is not best[1]
                and not _DISTANCE.match(c.text.strip())
                and not _TICKER.match(c.text.strip())
                and not _VELOCITY.match(c.text.strip())
                and id(c) not in units
                and re.search(r"[A-Za-z]", c.text)]
        free_all.extend((c, len(staged)) for c in free)
        staged.append((best[0], best[1], distance, free, row))
    # The name column = leftmost cluster of free-text left edges that at least
    # half as many rows populate as the most populated cluster.
    #
    # Voted twice: on the raw left edges and on the anchored ones (above),
    # keeping whichever finds a name on more rows (raw on a tie). Neither
    # alone is safe: anchored, a ticker COLUMN that a few rows' names are
    # fused with (or that only some rows populate) drags those names to the
    # ticker's x and can win the leftmost vote; raw, label names behind
    # tickers of different widths scatter into several clusters.
    name_x = None
    columns: set[int] = set()   # id() of free cells in ANOTHER text column
    if free_all:
        height = _median([c.y1 - c.y0 for c, _ in free_all])
        tol = max(4.0, 0.8 * height)

        def vote(pos):
            ordered = sorted(free_all, key=lambda ci: pos(ci[0]))
            clusters: list[list[tuple[Cell, int]]] = [[ordered[0]]]
            for ci in ordered[1:]:
                if pos(ci[0]) - pos(clusters[-1][-1][0]) <= tol:
                    clusters[-1].append(ci)
                else:
                    clusters.append([ci])
            top = max(len(c) for c in clusters)
            chosen = next(c for c in clusters if len(c) * 2 >= top)
            span = (pos(chosen[0][0]) - tol, pos(chosen[-1][0]) + tol)
            found = sum(any(span[0] <= pos(c) <= span[1] for c in st[3])
                        for st in staged)
            return found, clusters, chosen, span, pos

        _, clusters, chosen, name_x, left = max(
            (vote(raw), vote(anchored)), key=lambda v: v[0])
        # Another column (Corporation, Alliance) = a cluster at least half
        # the rows populate, or at least two rows do and one of its cells
        # sits more than a word gap clear of its left neighbour (a sparse
        # Alliance column after the shorter names). Second pieces of split
        # names that happen to line up are a minority within split gaps, so
        # they still join their names.
        #
        # Declared limit: a cluster on ONE row is never a column, so an
        # Alliance / Corp cell that a single row populates joins its name
        # when it sits within _WORD_GAP of it, in a capture of any size
        # ("Quintessential O" + "Cold Harbour" 6 px on). Only the gap
        # differs: a one-row capture joins within _GLYPH_GAP (max_gap below).
        need = max(2, (len(staged) + 1) // 2)

        def left_gap(cell: Cell, row) -> float:
            lefts = [x.x1 for x in row if x.x0 < cell.x0]
            return cell.x0 - max(lefts) if lefts else float("inf")

        for cl in clusters:
            rows_in = {i for _, i in cl}
            if cl is chosen or len(rows_in) < 2:
                continue
            if len(rows_in) >= need or any(
                    left_gap(c, staged[i][4]) > _WORD_GAP * height
                    for c, i in cl):
                columns.update(id(c) for c, _ in cl)
    # One row: no other row can show a column, so only a split-sized gap joins.
    max_gap = _WORD_GAP if len(staged) >= 2 else _GLYPH_GAP
    out = []
    for ship, type_cell, distance, free, row in staged:
        raw_type = type_cell.text
        cell = None
        if name_x is not None:
            cell = next((c for c in free if name_x[0] <= left(c) <= name_x[1]),
                        None)
        if cell is not None:
            cell = _join_name_pieces(cell, row, type_cell, columns, max_gap)
        if cell is not None and is_npc_row(cell.text, raw_type, ships):
            ignored.append(raw_type)
            continue
        name, trunc, conf = _row_name(cell)
        if name and _half_tag_beside(row, cell):
            conf = min(conf, _HALF_TAG_CONF)
        # Every ticker in the row is the pilot's (one row = one entity). A
        # full corp / alliance NAME cannot be told from other free text here,
        # and a Tag column holds no brackets: neither is an org.
        orgs = _dedup(t for t in (parse_org_tag(c.text) for c in row
                                  if c is not type_cell) if t is not None)
        out.append(ScanRow(name, trunc, conf, ship, distance, raw_type,
                           orgs=orgs))
    return out, ignored


#: Header columns whose tickers are the pilot's, and the columns whose kind
#: is authoritative. A Tag column (fleet / target tags) is never an org.
_ORG_ROLES = frozenset({"name", "type", "corporation", "alliance"})
_ORG_COLUMN_KIND = {"corporation": "corp", "alliance": "alliance"}


def _header_parse(rows, header_idx, ships: ShipIndex):
    header = rows[header_idx]
    cols = [(c.x0, header_role(c.text)) for c in header]
    header_h = _median([c.y1 - c.y0 for c in header])
    pad = 0.5 * header_h
    starts = [x - pad for x, _ in cols]
    # Where the Name column ends: the next header cell's text start (None
    # when Name is the last column, or absent). The header row is in x order.
    name_x = next((x for x, r in cols if r == "name"), None)
    name_end = (None if name_x is None
                else next((x for x, _ in cols if x > name_x), None))

    def column_of(cell: Cell) -> int | None:
        index = None
        for i, start in enumerate(starts):
            if cell.cx >= start:
                index = i
        return index

    # Each column's end: the next header cell's text start (None = last).
    col_end = {r: (cols[i + 1][0] if i + 1 < len(cols) else None)
               for i, (_, r) in enumerate(cols) if r}

    def at_edge(role: str, cell: Cell) -> bool:
        """``cell`` ends within _CLIP_ZONE of its column's end: the column
        may have cut it with no "..." left to show it."""
        end = col_end.get(role)
        return end is not None and end - cell.x1 <= _CLIP_ZONE * header_h

    out, ignored = [], []
    for row in rows[header_idx + 1:]:
        by_role: dict[str, Cell] = {}
        last: dict[str, Cell] = {}     # each column's latest piece
        tags: list[OrgTag] = []        # tickers, left to right
        header_tags: list[OrgTag] = []
        # The Name column held a half-bracketed ticker ("[AXE" | "Corbo"):
        # where the ticker ends and the name starts is a guess.
        half_in_name = False
        height = _median([c.y1 - c.y0 for c in row])
        for c in row:
            index = column_of(c)
            role = None if index is None else cols[index][1]
            text = c.text.strip()
            tag = parse_org_tag(text) if role in _ORG_ROLES else None
            if tag is not None:
                half_in_name = half_in_name or (role == "name"
                                                and _is_half_tag(text))
                if tag.partial and at_edge(role, c):
                    continue   # unclosed at the column edge: maybe cut short
                if role in _ORG_COLUMN_KIND:
                    tag = OrgTag(tag.text, _ORG_COLUMN_KIND[role], tag.partial)
                    header_tags.append(tag)
                # Under Type a ticker is still the pilot's, never the hull.
                tags.append(tag)
                continue
            if role == "type" and _CLOSED_TICKER.match(text):
                continue
            if role and role not in by_role:
                by_role[role] = c
            elif role:   # two cells in one column = one cell the detector split
                prev = by_role[role]
                sep = _piece_sep(last[role].text, c.text,
                                 c.x0 - last[role].x1, height)
                by_role[role] = Cell(prev.x0, min(prev.y0, c.y0), c.x1,
                                     max(prev.y1, c.y1),
                                     prev.text + (" " if sep is None else sep)
                                     + c.text,
                                     min(prev.conf, c.conf))
            if role:
                last[role] = c
        type_cell = by_role.get("type")
        if type_cell is None:
            continue
        ship = ships.match(type_cell.text)
        if ship is None:
            ignored.append(type_cell.text)
            continue
        name_cell = by_role.get("name")
        if name_cell is not None and is_npc_row(name_cell.text, type_cell.text,
                                                ships):
            ignored.append(type_cell.text)
            continue
        name, trunc, conf = _row_name(name_cell)
        if name and half_in_name:
            conf = min(conf, _HALF_TAG_CONF)
        clipped = (bool(name) and not trunc and name_end is not None
                   and name_end - name_cell.x1 <= _CLIP_ZONE * header_h)
        dist = by_role.get("distance")
        # A Corporation / Alliance cell that is no ticker is the org's full
        # name. A cut one ("Wandering Fo...", or one running up to the next
        # column with its "..." lost) could never resolve exactly.
        for role in _ORG_COLUMN_KIND:
            cell = by_role.get(role)
            body, cut = strip_ellipsis(cell.text) if cell else ("", True)
            body = re.sub(r"\s+", " ", body).strip()
            if (not cut and not at_edge(role, cell)
                    and re.search(r"[A-Za-z0-9]", body)):
                header_tags.append(OrgTag(body, "name"))
                tags.append(header_tags[-1])
        out.append(ScanRow(name, trunc, conf, ship, dist.text if dist else "",
                           type_cell.text, clipped, orgs=_dedup(tags),
                           header_orgs=_dedup(header_tags)))
    return out, ignored, tuple(r for _, r in cols if r)


def parse_overview(lines: Iterable, ships: ShipIndex) -> ParsedScan:
    """OCR lines of one capture -> :class:`ParsedScan`."""
    cells = as_cells(lines)
    # Undo the detector's splits and fusions before any cell is classified,
    # and split glued tickers off their names.
    rows, anchors = [], {}
    for r in group_rows(cells):
        split, anchored = split_glued_tags(split_fused_distances(r))
        anchors.update(anchored)
        rows.append(merge_split_distances(split))
    if not rows:
        return ParsedScan((), (), "empty")
    h = find_header(rows)
    if h is not None:
        roles = {header_role(c.text) for c in rows[h]}
        if "type" in roles:
            parsed, ignored, columns = _header_parse(rows, h, ships)
            return ParsedScan(tuple(parsed), tuple(ignored), "header", columns)
        rows = rows[h + 1:]   # a header without Type: fall back, minus the header
    parsed, ignored = _content_parse(rows, ships, anchors)
    return ParsedScan(tuple(parsed), tuple(ignored), "content")


# ---------------------------------------------------------------------------
# Session: dedup across captures, stable numbering, standings
# ---------------------------------------------------------------------------

FRIENDLY_BUCKETS = frozenset({"ours", "allies", "friendly"})


@dataclass(frozen=True)
class SeenTag:
    """One org tag of one capture: ``capture`` = ScanSession.scans when it
    was added (parse_overview does not know it). The same ticker read in two
    captures is two entries: they may come from a corp-ticker tab and an
    alliance-ticker tab. ``from_header``: read from a header Corporation /
    Alliance column, so ``tag.kind`` is authoritative, not a bracket hint."""
    capture: int
    tag: OrgTag
    from_header: bool = False


@dataclass
class Pilot:
    number: int
    name: str
    name_truncated: bool
    name_conf: float
    ship: Ship
    distance: str = ""
    first_scan: int = 0
    last_scan: int = 0
    previous_ships: list[str] = field(default_factory=list)
    standing: str = ""      # "" unset, "hostile", "friendly", "unresolved", "unknown"
    # ScanRow.name_clipped, until resolve_clipped settles it: a name ESI
    # resolves is complete, any other becomes name_truncated.
    name_clipped: bool = False
    # The spelling is known whole (ESI resolved it, or the user typed it):
    # a later cut read of the same text never re-cuts it (_merge).
    name_confirmed: bool = False
    # One capture read this spelling for two rows in different hulls (D2):
    # kept as separate pilots, told apart only by hull (find), and uncertain
    # until a rename gives this one a spelling no other pilot shares.
    duplicate_read: bool = False
    # Every org tag seen on this pilot's rows, per capture (ScanSession.add,
    # _merge, and a rename fold union them).
    orgs: set[SeenTag] = field(default_factory=set)
    # ESI matched this one-word name to a character in an NPC corp (D4):
    # most likely the first word of a longer name, so the match is not
    # trusted -- uncertain, unconfirmed, left for the rescue. A later check
    # that does not flag it, a rename, or a new spelling clears it.
    esi_suspect: bool = False
    # The Intel name rescue renamed this pilot (apply_rescues): its basis,
    # "ticker" / "org-name" (confirmed) or "context" (D5: guessed from
    # alliance mates, so still uncertain); "" = not rescued. ``char_id`` is
    # the rescued character (0 for a "context" guess). A new spelling or a
    # rename clears both.
    rescued: str = ""
    char_id: int = 0

    @property
    def key(self) -> str:
        return _norm(self.name)

    @property
    def display_name(self) -> str:
        return self.name + ("..." if self.name_truncated else "")

    @property
    def uncertain(self) -> bool:
        """Name the OCR was unsure of, that may be cut off, that ESI could
        not resolve or matched only suspectly, that one capture read for two
        pilots, or that the rescue only guessed from alliance mates (D5)."""
        return (self.name_truncated or self.name_clipped
                or self.name_conf < 0.85 or self.standing in ("unresolved", "unknown")
                or self.duplicate_read or self.esi_suspect
                or self.rescued == "context")


def edit_distance(a: str, b: str, limit: int = 3) -> int:
    """Levenshtein distance, short-circuiting once it exceeds ``limit``."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) > limit:
            return limit + 1
        prev = cur
    return prev[-1]


#: Shortest name key a geometry-clipped read prefix-matches with (a "..."
#: truncation needs 4): the clip is only inferred.
_MIN_CLIP_KEY = 6


def _fuzzy_budget(key: str) -> int:
    return 0 if len(key) < 5 else (1 if len(key) < 12 else 2)


class ScanSession:
    """Every pilot seen since the last :meth:`clear`, deduplicated."""

    def __init__(self, tiers: Mapping[str, int] | None = None):
        self.tiers = dict(tiers or DEFAULT_TIERS)
        self.pilots: list[Pilot] = []
        self.unnamed: list[ScanRow] = []   # latest capture's nameless ship rows
        self.ignored: list[str] = []       # latest capture's non-ship / NPC rows
        self.ignored_total = 0             # ... counted over every capture
        self.scans = 0
        self.last_mode = ""
        # Across every capture (the episode note must not judge them all by
        # the last one): captures per parse mode, and per hull the most
        # unnamed rows any ONE capture held (the same nameless ship read
        # again is not a second one).
        self.mode_counts: dict[str, int] = {}
        self.unnamed_by_hull: dict[str, int] = {}
        # Highest pilot number ever handed out. Numbers are never reused
        # within a session (a stale "ECM on #3" must not retarget onto a
        # different pilot after #3 was removed); only clear() restarts them.
        self._last_number = 0
        # Name keys the user typed or confirmed (rename): trusted, so a later
        # capture's ESI check never flags them esi_suspect again (D4).
        self.user_named: set[str] = set()

    def clear(self) -> None:
        self.pilots.clear()
        self.unnamed.clear()
        self.ignored.clear()
        self.ignored_total = 0
        self.scans = 0
        self.last_mode = ""
        self.mode_counts.clear()
        self.unnamed_by_hull.clear()
        self._last_number = 0
        self.user_named.clear()

    # -- matching --------------------------------------------------------
    def find(self, name: str, truncated: bool, ship: Ship,
             clipped: bool = False,
             exclude: Container[int] = ()) -> Pilot | None:
        """The known pilot a read of ``name`` in ``ship`` is, or ``None``.
        ``exclude``: ``id()`` of pilots never returned (add(): the pilots
        this capture already placed)."""
        key = _norm(name)
        if not key:
            return None
        pilots = [p for p in self.pilots if id(p) not in exclude]
        # A duplicate_read pilot shares his spelling with another one, so
        # only his hull tells them apart: every route to him needs it.
        for p in pilots:
            if p.key == key and (not p.duplicate_read
                                 or p.ship.type_id == ship.type_id):
                return p
        # Truncation, either direction: a cut-off name is the prefix of a full
        # one. A geometry clip (no "...") is only inferred, so it must keep
        # more of the name AND sit in the same hull ("Mira Ke" in a Sabre is
        # not "Mira Kell" in a Muninn).
        for p in pilots:
            same_hull = p.ship.type_id == ship.type_id
            if p.duplicate_read and not same_hull:
                continue
            if p.key.startswith(key) and (
                    (truncated and len(key) >= 4)
                    or (clipped and same_hull and len(key) >= _MIN_CLIP_KEY)):
                return p
            if key.startswith(p.key) and (
                    (p.name_truncated and len(p.key) >= 4)
                    or (p.name_clipped and same_hull
                        and len(p.key) >= _MIN_CLIP_KEY)):
                return p
        budget = _fuzzy_budget(key)
        if budget:
            best = None
            for p in pilots:
                if p.ship.type_id != ship.type_id:
                    continue
                d = edit_distance(key, p.key, budget)
                if d <= budget and (best is None or d < best[0]):
                    best = (d, p)
            if best:
                return best[1]
        return None

    def add(self, parsed: ParsedScan) -> dict:
        """Fold one capture in. Returns ``{"new": n, "updated": n,
        "unnamed": n, "ignored": n}`` for the status line."""
        self.scans += 1
        self.last_mode = parsed.mode
        self.mode_counts[parsed.mode] = self.mode_counts.get(parsed.mode, 0) + 1
        self.unnamed = [r for r in parsed.rows if not r.name]
        here: dict[str, int] = {}
        for r in self.unnamed:
            here[r.ship.name] = here.get(r.ship.name, 0) + 1
        for hull, n in here.items():
            self.unnamed_by_hull[hull] = max(self.unnamed_by_hull.get(hull, 0), n)
        self.ignored = list(parsed.ignored)
        self.ignored_total += len(self.ignored)
        new: list[Pilot] = []
        updated: set[int] = set()     # id() of KNOWN pilots this capture touched
        # The hull each pilot took in THIS capture (id() -> type_id). One
        # overview lists a pilot once, so a second row that matches a pilot
        # this capture already placed in ANOTHER hull is somebody else: never
        # a reship. Same spelling = a duplicate read (D2): both are kept and
        # flagged. A same-hull second row is a detector echo and merges.
        placed: dict[int, int] = {}

        def same_hull_hit(row: ScanRow) -> bool:
            p = self.find(row.name, row.name_truncated, row.ship,
                          row.name_clipped)
            return p is not None and p.ship.type_id == row.ship.type_id

        # Rows that re-read a known pilot in his own hull go first, so the
        # other row of a same-name pair can never reship him (stable sort).
        named = sorted((r for r in parsed.rows if r.name),
                       key=lambda r: not same_hull_hit(r))

        def blocked(p: Pilot | None, row: ScanRow) -> bool:
            return p is not None and placed.get(id(p), row.ship.type_id) \
                != row.ship.type_id

        for row in named:
            key = _norm(row.name)
            p = self.find(row.name, row.name_truncated, row.ship,
                          row.name_clipped)
            if blocked(p, row) and p.key != key:
                # Another spelling (a "..." prefix) hit a pilot already placed
                # in another hull: try once more among the unplaced ones. The
                # same spelling never retries: that is a duplicate read.
                p = self.find(row.name, row.name_truncated, row.ship,
                              row.name_clipped, exclude=placed)
            known = p is not None
            if p is None:
                # A second sighting inside this same capture: still one NEW
                # pilot, not "1 new + 1 updated". The same hull first.
                same = [q for q in new if q.key == key]
                p = next((q for q in same if q.ship.type_id == row.ship.type_id),
                         same[0] if same else None)
            duplicate = False
            if blocked(p, row):
                if p.key == key:
                    p.duplicate_read = duplicate = True
                p = None
            if p is None:
                # A later read of a duplicated spelling in a third hull cannot
                # be told apart either: it is a duplicate too.
                duplicate = duplicate or any(
                    q.duplicate_read and q.key == key
                    for q in (*self.pilots, *new))
                p = Pilot(0, row.name, row.name_truncated, row.name_conf,
                          row.ship, row.distance, self.scans, self.scans,
                          name_clipped=row.name_clipped,
                          duplicate_read=duplicate, orgs=self._seen(row))
                new.append(p)
                placed[id(p)] = row.ship.type_id
                continue
            if known:
                updated.add(id(p))
            placed[id(p)] = row.ship.type_id
            self._merge(p, row)
        # Monotonic: never below a number already handed out, even if that
        # pilot has since been removed or folded into another by rename().
        start = max(self._last_number,
                    max((p.number for p in self.pilots), default=0))
        for i, p in enumerate(sorted(new, key=self._sort_key), 1):
            p.number = start + i
        self._last_number = start + len(new)
        self.pilots.extend(new)
        return {"new": len(new), "updated": len(updated),
                "unnamed": len(self.unnamed), "ignored": len(self.ignored)}

    def _seen(self, row: ScanRow) -> set[SeenTag]:
        """``row``'s org tags, stamped with the current capture."""
        return {SeenTag(self.scans, t, t in row.header_orgs)
                for t in (*row.orgs, *row.header_orgs)}

    def _merge(self, p: Pilot, row: ScanRow) -> None:
        p.orgs |= self._seen(row)
        # A full spelling beats a clipped one (possibly whole), which beats a
        # truncated one; otherwise the more confident reading wins. One
        # exception: a truncated read LONGER than a clipped one it extends
        # wins (its "..." ends at a glyph, so all of it is a proven prefix).
        # Two clipped reads go by confidence: a fused cell ("Axel Corbo
        # WINGS") or a partial glyph also runs into the next column.
        def cut(truncated: bool, clipped: bool) -> int:
            return 2 if truncated else (1 if clipped else 0)
        p_cut = cut(p.name_truncated, p.name_clipped)
        row_cut = cut(row.name_truncated, row.name_clipped)
        row_key = _norm(row.name)
        same_text = row_key == p.key
        if p_cut + row_cut == 3 and not same_text and (
                row_key.startswith(p.key) or p.key.startswith(row_key)):
            better = len(row_key) > len(p.key)
        else:
            better = (row_cut < p_cut
                      or (row_cut == p_cut and row.name_conf > p.name_conf))
        # The same text read twice: one "..." proves it cut; a header-less
        # read carries no geometry, so its missing clip is no evidence the
        # name is whole. A name ESI or the user confirmed is never re-cut,
        # and an OCR read of the same text never replaces its spelling.
        confirmed_same = same_text and p.name_confirmed
        truncated = p.name_truncated or row.name_truncated
        clipped = not truncated and (p.name_clipped or row.name_clipped)
        if better and not confirmed_same:
            p.name_confirmed = False      # a new spelling is unconfirmed
            if not same_text:             # ...and not the suspect one (D4)
                p.esi_suspect = False     # ...nor the rescued one
                p.rescued, p.char_id = "", 0
            p.name, p.name_truncated, p.name_conf, p.name_clipped = (
                row.name, row.name_truncated, row.name_conf, row.name_clipped)
        if same_text and not confirmed_same:
            p.name_truncated, p.name_clipped = truncated, clipped
        if row.ship.type_id != p.ship.type_id:
            p.previous_ships.append(p.ship.name)
            p.ship = row.ship
        if row.distance:
            p.distance = row.distance
        p.last_scan = self.scans

    def resolve_clipped(self, resolved: Iterable[str],
                        checked: Iterable[str] | None = None) -> None:
        """Settle every geometry-clipped pilot after its ESI check:
        ``resolved`` = the names ESI knows (any spelling). A clipped name ESI
        resolves is complete; any other is taken as cut off
        (``name_truncated``: shown with "...", prefix-merges from 4 chars).
        ``checked``: the names this ESI call was asked about; a clipped pilot
        outside it (seen in an earlier, unchecked capture) is left as it is.
        ``None`` = every pilot was checked."""
        known = {_norm(n) for n in resolved}
        asked = None if checked is None else {_norm(n) for n in checked}
        for p in self.pilots:
            if p.name_clipped and (asked is None or p.key in asked):
                p.name_clipped = False
                if p.key in known:
                    p.name_confirmed = True
                else:
                    p.name_truncated = True

    def apply_standings(self, buckets: Mapping[str, str],
                        canonical: Mapping[str, str] | None = None,
                        suspect: Iterable[str] = frozenset()) -> None:
        """``buckets``: pilot name -> "ours" / "allies" / "enemies", or
        "unresolved" (ESI knows no such character). Names absent stay unknown.
        ``canonical``: name -> ESI's own spelling. ESI matches names
        case-insensitively, so a resolved name is known to be READ right and
        takes ESI's capitalisation (the OCR's casing is the least reliable part).
        ``suspect``: resolved names whose match is not trusted (D4, a one-word
        name in an NPC corp): the pilot takes the standing but stays
        ``esi_suspect`` -- uncertain, NOT confirmed, its OCR spelling and
        confidence kept, eligible for the rescue. A checked name not in
        ``suspect`` clears the flag, and a name the user typed or confirmed
        (``user_named``) is never flagged."""
        folded = {_norm(k): v for k, v in buckets.items()}
        spelled = {_norm(k): v for k, v in (canonical or {}).items()}
        doubted = {_norm(n) for n in suspect} - self.user_named
        for p in self.pilots:
            b = folded.get(p.key)
            if b is None:
                continue
            p.standing = ("friendly" if b in FRIENDLY_BUCKETS
                          else "unresolved" if b == "unresolved"
                          else "unknown" if b == "unknown" else "hostile")
            p.esi_suspect = b not in ("unresolved", "unknown") and p.key in doubted
            if p.esi_suspect:
                p.name_confirmed = False
            elif p.key in spelled and b != "unresolved":
                p.name, p.name_truncated = spelled[p.key], False
                p.name_clipped, p.name_confirmed = False, True
                p.name_conf = max(p.name_conf, 0.99)

    def remove(self, numbers: Iterable[int]) -> None:
        drop = set(numbers)
        self.pilots = [p for p in self.pilots if p.number not in drop]

    def rename(self, number: int, name: str) -> Pilot | None:
        """A user correction: the typed name is authoritative (confidence 1,
        not truncated) and its standing is unknown again until re-checked.
        If the corrected name is a pilot the session already has, the two
        rows are the same person: the edited row is folded into that one.

        Duplicate reads (D2): retyping a pilot's own spelling never folds
        him into a pilot sharing it, and a twin that is a duplicate read
        only takes a row in its own hull. After a rename without a fold,
        ``duplicate_read`` says whether another pilot still shares the
        spelling."""
        name, _ = clean_pilot_name(name)
        p = next((q for q in self.pilots if q.number == number), None)
        if p is None or not name:
            return None
        key = _norm(name)
        self.user_named.add(key)       # trusted from now on (D4)
        twin = None if key == p.key else next(
            (q for q in self.pilots if q is not p and q.key == key
             and (not q.duplicate_read or q.ship.type_id == p.ship.type_id)),
            None)
        if twin is not None:
            self.pilots.remove(p)
            twin.orgs |= p.orgs        # the same person: keep both sightings
            twin.name, twin.name_truncated, twin.name_conf = name, False, 1.0
            twin.name_clipped, twin.name_confirmed = False, True
            twin.esi_suspect = False
            twin.rescued, twin.char_id = "", 0
            return twin
        p.name, p.name_truncated, p.name_conf = name, False, 1.0
        p.name_clipped, p.name_confirmed = False, True
        p.esi_suspect = False
        p.rescued, p.char_id = "", 0
        p.duplicate_read = any(q is not p and q.key == key for q in self.pilots)
        p.standing = ""
        return p

    def apply_rescues(self, rescues: Iterable, buckets: Mapping[str, str]) -> int:
        """Apply ``intel_name_rescue.Rescue`` results; returns how many applied.

        Each renames pilot ``number`` (still named ``old_name``; a stale one
        is skipped) to ``new_name``, which is whole: ``name_truncated`` and
        ``name_clipped`` go. ``new_name`` may equal ``old_name`` (a cut read
        that is a whole name). ``rescued`` takes the basis and ``char_id``
        the character -- never for a ``"context"`` guess (it stays 0, so a
        guessed id never reaches the episode's mail links). ``buckets``: new
        name -> "friendly" / "enemies" (the ``is_friendly`` rule of
        :meth:`apply_standings`); a name absent keeps its standing.

        Basis ``"ticker"`` / ``"org-name"``: confirmed -- confidence 0.99,
        ``name_confirmed``, no longer ``esi_suspect``. Basis ``"context"``
        (D5, a guess from alliance mates): the pilot stays ``uncertain``.

        Every rename of the batch is applied FIRST (each matched by number
        and ``old_name`` before any other changes a name), THEN a new name
        another pilot already has folds the rescued row into that twin, as
        :meth:`rename` does (a duplicate read only in its own hull) -- but
        never into a pilot rescued in this batch: ``rescue()`` never gives
        one character to two pilots, so that twin is someone else. The
        result does not depend on the batch's order. ``duplicate_read`` is
        recomputed for every pilot touched."""
        folded = {_norm(k): v for k, v in (buckets or {}).items()}

        def take(target: Pilot, name: str, r) -> None:
            target.name, target.name_truncated, target.name_clipped = name, False, False
            # a D5 guess never carries a char_id (it would reach mail links)
            target.rescued = r.basis
            target.char_id = int(r.char_id) if r.basis != "context" else 0
            b = folded.get(_norm(name))
            if b is not None and b != "unresolved":
                target.standing = (
                    "friendly" if b in FRIENDLY_BUCKETS
                    else "unknown" if b == "unknown" else "hostile"
                )
            if r.basis != "context":
                target.name_conf = max(target.name_conf, 0.99)
                target.name_confirmed, target.esi_suspect = True, False

        # 1. every rename, against the names as they were before the batch
        renamed: list[tuple[Pilot, str, object, str]] = []   # + the old key
        for r in rescues:
            p = next((q for q in self.pilots if q.number == r.number), None)
            name = (r.new_name or "").strip()
            if (p is None or p.name != r.old_name or not name
                    or any(p is q for q, _n, _r, _k in renamed)):
                continue
            renamed.append((p, name, r, p.key))
        for p, name, r, _k in renamed:
            take(p, name, r)
        # 2. folds, only into pilots this batch did not rescue; a pilot whose
        # spelling did not change never folds (as rename: his own spelling)
        in_batch = {id(p) for p, _n, _r, _k in renamed}
        touched: list[Pilot] = []
        for p, name, r, old_key in renamed:
            twin = None if p.key == old_key else next(
                (q for q in self.pilots
                 if id(q) not in in_batch and q.key == p.key
                 and (not q.duplicate_read or q.ship.type_id == p.ship.type_id)),
                None)
            if twin is None:
                touched.append(p)
                continue
            self.pilots.remove(p)
            twin.orgs |= p.orgs            # the same person: keep both sightings
            take(twin, name, r)
            touched.append(twin)
        # 3. who still shares a spelling with another pilot
        for p in touched:
            p.duplicate_read = any(q is not p and q.key == p.key for q in self.pilots)
        return len(renamed)

    # -- views -----------------------------------------------------------
    def _sort_key(self, p: Pilot):
        return (tier_of(p.ship.group, self.tiers), p.ship.group, p.ship.name,
                p.number or 0, p.key)

    def table(self, include_friendly: bool = False) -> list[Pilot]:
        """Pilots in target-priority order (tier, group, hull, number)."""
        rows = [p for p in self.pilots
                if include_friendly or p.standing not in ("friendly", "unknown")]
        return sorted(rows, key=self._sort_key)

    def ship_counts(self, include_friendly: bool = False) -> list[tuple[Ship, int]]:
        counts: dict[int, list] = {}
        for p in self.table(include_friendly):
            counts.setdefault(p.ship.type_id, [p.ship, 0])[1] += 1
        for r in self.unnamed:
            counts.setdefault(r.ship.type_id, [r.ship, 0])[1] += 1
        return sorted(((s, n) for s, n in counts.values()),
                      key=lambda sn: (tier_of(sn[0].group, self.tiers),
                                      -sn[1], sn[0].name))

    def group_counts(self, include_friendly: bool = False) -> list[tuple[str, int]]:
        counts: dict[str, int] = {}
        for ship, n in self.ship_counts(include_friendly):
            label = GROUP_SHORT.get(ship.group, ship.group or "Other")
            counts[label] = counts.get(label, 0) + n
        return sorted(counts.items(), key=lambda kv: -kv[1])


# ---------------------------------------------------------------------------
# EWAR assignment
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Assignment:
    ewar_pilot: str
    label: str           # optional role label from the pilot line ("ECM")
    target: Pilot


def parse_ewar_pilots(text: str) -> list[tuple[str, str]]:
    """One pilot per line, optionally ``Name: label`` or ``Name - label``.
    A separator with nothing after it (``Name:``) means no label (``""``).
    Blank lines and ``#`` comments are skipped; duplicates keep the first."""
    out, seen = [], set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^(.*?)\s*(?::|\s-(?=\s|$)|=)\s*(.*)$", line)
        name, label = (m.group(1).strip(), m.group(2).strip()) if m else (line, "")
        if name and _norm(name) not in seen:
            seen.add(_norm(name))
            out.append((name, label))
    return out


def assign(ewar: Sequence[tuple[str, str]], targets: Sequence[Pilot],
           mode: str = "one_each", tiers: Mapping[str, int] | None = None,
           ) -> tuple[list[Assignment], list[Pilot]]:
    """Pair EWAR pilots with targets (already in priority order).

    ``one_each``: EWAR pilot *i* takes target *i*. Extra EWAR pilots wrap
    around onto the top targets again (doubling up on the logi), and targets
    past the last pilot are returned UNASSIGNED rather than piled on.
    ``spread``: every target is assigned, round-robin over the EWAR pilots.
    Returns ``(assignments, unassigned_targets)``.
    """
    targets = [t for t in targets
               if tier_of(t.ship.group, tiers) < NOT_A_TARGET_TIER]
    if not ewar or not targets:
        return [], list(targets)
    out: list[Assignment] = []
    if mode == "spread":
        for i, t in enumerate(targets):
            name, label = ewar[i % len(ewar)]
            out.append(Assignment(name, label, t))
        return out, []
    for i, (name, label) in enumerate(ewar):
        out.append(Assignment(name, label, targets[i % len(targets)]))
    return out, list(targets[len(ewar):])


# ---------------------------------------------------------------------------
# Output: fleet chat, Discord, TSV
# ---------------------------------------------------------------------------

# EVE's chat input takes a single line. Keep each paste well inside the
# client's limit so a long hostile list becomes several short messages,
# never one silently truncated message.
DEFAULT_CHAT_BUDGET = 400


def split_messages(items: Sequence[str], budget: int = DEFAULT_CHAT_BUDGET,
                   sep: str = " | ", head: str = "") -> list[str]:
    """Join ``items`` into as few messages as fit ``budget`` characters,
    never splitting an item. Every message starts with ``head``. Continuations
    are marked ``(2/3)``."""
    msgs: list[list[str]] = []
    size = 0
    for item in items:
        extra = len(item) + (len(sep) if msgs and msgs[-1] else 0)
        if not msgs or size + extra > budget - len(head) - 8:
            msgs.append([item])
            size = len(item)
        else:
            msgs[-1].append(item)
            size += extra
    if not msgs:
        return []
    n = len(msgs)
    return [f"{head}{'' if n == 1 else f'({i}/{n}) '}{sep.join(m)}"
            for i, m in enumerate(msgs, 1)]


def target_label(p: Pilot) -> str:
    return f"#{p.number} {p.ship.name} {p.display_name}"


def summary_items(session: ScanSession, include_friendly: bool = False) -> list[str]:
    return [f"{n}x {s.name}" for s, n in session.ship_counts(include_friendly)]


def chat_summary(session: ScanSession, include_friendly: bool = False,
                 budget: int = DEFAULT_CHAT_BUDGET) -> list[str]:
    counts = session.ship_counts(include_friendly)
    total = sum(n for _, n in counts)
    classes = " ".join(f"{k} {v}" for k, v in session.group_counts(include_friendly)[:6])
    head = f"Hostiles {total} ({classes}): " if classes else f"Hostiles {total}: "
    return split_messages(summary_items(session, include_friendly), budget,
                          sep=", ", head=head)


def chat_targets(session: ScanSession, include_friendly: bool = False,
                 budget: int = DEFAULT_CHAT_BUDGET) -> list[str]:
    items = [target_label(p) for p in session.table(include_friendly)
             if tier_of(p.ship.group, session.tiers) < NOT_A_TARGET_TIER]
    return split_messages(items, budget, head="Targets: ")


def chat_assignments(assignments: Sequence[Assignment],
                     budget: int = DEFAULT_CHAT_BUDGET) -> list[str]:
    items = []
    for a in assignments:
        who = f"{a.ewar_pilot} ({a.label})" if a.label else a.ewar_pilot
        items.append(f"{who} > {target_label(a.target)}")
    return split_messages(items, budget, head="EWAR: ")


EXPORT_COLUMNS = ("#", "Pilot", "Ship", "Group", "Distance", "Standing",
                  "Previous ships")


def export_rows(session: ScanSession, include_friendly: bool = False) -> list[list[str]]:
    """The shared table, header first. One definition for the TSV copy, the
    CSV / TSV files and (in reverse) :func:`parse_shared_table`."""
    rows = [list(EXPORT_COLUMNS)]
    for p in session.table(include_friendly):
        rows.append([str(p.number), p.display_name, p.ship.name, p.ship.group,
                     p.distance, p.standing or "?", ", ".join(p.previous_ships)])
    for r in session.unnamed:
        rows.append(["", "", r.ship.name, r.ship.group, r.distance, "?", ""])
    return rows


def table_tsv(session: ScanSession, include_friendly: bool = False) -> str:
    """Tab-separated, header first: pastes straight into a spreadsheet, and
    back into another FCTool's "Import table"."""
    return "\n".join("\t".join(c.replace("\t", " ") for c in row)
                     for row in export_rows(session, include_friendly))


def table_csv(session: ScanSession, include_friendly: bool = False) -> str:
    """RFC-4180 CSV (what "Save table…" writes for .csv)."""
    import csv
    import io
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerows(export_rows(session, include_friendly))
    return buf.getvalue()


# -- import: a table another FCTool (a scout) produced ----------------------

_DISCORD_LINE = re.compile(r"^\s*(\d+)x\s+(.+?)\s{2,}(.*)$")
_DISCORD_ROW = re.compile(r"^\s*(\d+)x\s+(\S.*?)\s*$")
_DISCORD_HEAD = re.compile(r"^\s*Hostiles:\s*\d+\s*$", re.IGNORECASE)
_DISCORD_REST = re.compile(r"^(#\d|\d+ unnamed\b)")
_DISCORD_PILOT = re.compile(r"^#?\d*\s*(.+?)$")
_LOOSE_SPLIT = re.compile(r"\t+|\s+[|\u2014\u2013]\s+|\s+-\s+|\s*,\s*|\s{2,}")
# The pre-fix exporter padded the hull to this width + ONE space, so only a
# hull at least this long was ever followed by a single space.
_DISCORD_OLD_PAD = 22


def _discord_split(line: str, ships: ShipIndex) -> tuple[int, str, str] | None:
    """``(count, hull, rest)`` for one Discord block line, else None.

    The exporter puts 2+ spaces after the hull. Exports written before that
    fix put ONE space after a hull of 22+ characters; such a line is read
    only when that prefix is EXACTLY a known hull of 22+ characters and the
    rest starts like the exporter's own output (``#N ...`` / ``N unnamed``),
    so a multi-word hull is never split at a guessed single space."""
    m = _DISCORD_LINE.match(line)
    if m and ships.match(m.group(2).strip()) is not None:
        return int(m.group(1)), m.group(2).strip(), m.group(3)
    r = _DISCORD_ROW.match(line)
    if r:
        body = r.group(2)
        for i, ch in enumerate(body):
            if (ch == " " and i >= _DISCORD_OLD_PAD
                    and ships.exact(body[:i]) is not None
                    and _DISCORD_REST.match(body[i + 1:])):
                return int(r.group(1)), body[:i], body[i + 1:]
    if m:   # 2+ spaces but an unknown hull: the caller discloses the hull
        return int(m.group(1)), m.group(2).strip(), m.group(3)
    return None


def _imported(name: str, ship: Ship, distance: str = "") -> ScanRow:
    name, trunc = clean_pilot_name(name)
    return ScanRow(name, trunc, 1.0 if name else 0.0, ship, distance, ship.name)


def parse_shared_table(text: str, ships: ShipIndex) -> ParsedScan:
    """Read a shared hostile table back into rows (``mode == "import"``).

    Accepts, in order of preference:

    * this module's TSV / CSV export (a header row naming Pilot and Ship);
    * the Discord block (``  4x Guardian   #1 Xan Vortan, #2 Mira Kell``);
    * loose lines of a name and a hull in either order, split by a tab, a
      comma, `` - ``, `` | `` or two spaces (``Xan Vortan - Guardian``).

    The scout's Standing column is NOT imported: standings are relative to
    whoever looks, so the importing FC's own ESI check decides blue or red.
    A line whose hull matches no ship is disclosed in ``ignored``."""
    import csv
    lines = [ln for ln in (text or "").replace("\r\n", "\n").split("\n")
             if ln.strip() and ln.strip() != "```"]
    if not lines:
        return ParsedScan((), (), "empty")
    # 0. A Markdown table (the Intel tab's .md export): keep only the table
    # rows, drop the |---| rule, and read it as TSV below.
    table = [ln.strip() for ln in lines if ln.strip().startswith("|")]
    if len(table) >= 2:
        cells = [[c.strip() for c in ln.strip("|").split("|")] for ln in table]
        cells = [r for r in cells
                 if not all(re.fullmatch(r":?-{2,}:?", c) for c in r if c)]
        lines = ["\t".join(r) for r in cells]
    rows: list[ScanRow] = []
    ignored: list[str] = []

    # 1. Header-led TSV / CSV.
    first = lines[0]
    delim = "\t" if "\t" in first else ("," if "," in first else None)
    if delim:
        header = [h.strip().casefold() for h in next(csv.reader([first], delimiter=delim))]
        col = {k: i for i, k in enumerate(header)}
        pilot_i = col.get("pilot", col.get("name", col.get("character")))
        ship_i = col.get("ship", col.get("type", col.get("ship type")))
        if pilot_i is not None and ship_i is not None:
            dist_i = col.get("distance")
            for rec in csv.reader(lines[1:], delimiter=delim):
                if len(rec) <= max(pilot_i, ship_i):
                    continue
                ship = ships.match(rec[ship_i])
                if ship is None:
                    if rec[ship_i].strip():
                        ignored.append(rec[ship_i].strip())
                    continue
                dist = rec[dist_i].strip() if dist_i is not None and dist_i < len(rec) else ""
                rows.append(_imported(rec[pilot_i], ship, dist))
            return ParsedScan(tuple(rows), tuple(ignored), "import")

    # 2. Discord block.
    discord = [_discord_split(ln, ships) for ln in lines]
    if sum(1 for m in discord if m) >= max(1, len(lines) // 2):
        for ln, m in zip(lines, discord):
            if not m:
                # Never swallow a line silently; only the block's own
                # "Hostiles: N" header carries nothing to import.
                if not _DISCORD_HEAD.match(ln):
                    ignored.append(ln.strip()[:60])
                continue
            count, hull, rest = m
            ship = ships.match(hull)
            if ship is None:
                ignored.append(hull)
                continue
            named = 0
            for part in (x.strip() for x in rest.split(",")):
                if not part or re.match(r"^\d+\s+unnamed$", part):
                    continue
                pm = _DISCORD_PILOT.match(part)
                if pm:
                    rows.append(_imported(pm.group(1), ship))
                    named += 1
            rows.extend(_imported("", ship) for _ in range(max(0, count - named)))
        return ParsedScan(tuple(rows), tuple(ignored), "import")

    # 3. Loose "name / hull" lines.
    for ln in lines:
        parts = [x.strip() for x in _LOOSE_SPLIT.split(ln.strip()) if x.strip()]
        hit = None
        for i, part in enumerate(parts):
            ship = ships.match(part)
            if ship is not None:
                hit = (i, ship)
                break
        if hit is None:
            ignored.append(ln.strip()[:60])
            continue
        others = [p for j, p in enumerate(parts) if j != hit[0]
                  and not _DISTANCE.match(p) and not p.lstrip("#").isdecimal()]
        rows.append(_imported(others[0] if others else "", hit[1]))
    return ParsedScan(tuple(rows), tuple(ignored), "import")


def table_discord(session: ScanSession, include_friendly: bool = False) -> str:
    """A fixed-width block for Discord (``` fenced), grouped by hull."""
    out = ["```"]
    counts = session.ship_counts(include_friendly)
    out.append(f"Hostiles: {sum(n for _, n in counts)}")
    by_ship: dict[int, list[Pilot]] = {}
    for p in session.table(include_friendly):
        by_ship.setdefault(p.ship.type_id, []).append(p)
    # The import side splits hull from pilots at 2+ spaces: pad every hull
    # to one block-wide column at least 2 spaces past the longest hull name.
    width = max([22] + [len(ship.name) + 1 for ship, _ in counts])
    for ship, n in counts:
        pilots = by_ship.get(ship.type_id, [])
        names = ", ".join(f"#{p.number} {p.display_name}" for p in pilots)
        unnamed = n - len(pilots)
        if unnamed:
            names += (", " if names else "") + f"{unnamed} unnamed"
        out.append(f"{n:>3}x {ship.name:<{width}} {names}")
    out.append("```")
    return "\n".join(out)
