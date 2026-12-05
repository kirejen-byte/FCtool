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
from typing import Iterable, Mapping, Sequence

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
# A corp / alliance ticker ("[GOON]", "<HORDE>"). The closing bracket is
# optional: OCR loses it at a column edge. Such a cell is never a pilot name.
_TICKER = re.compile(r"^[\[<(].{1,8}[\]>)]?$")
# The same with BOTH brackets read: never a hull either, even when its letters
# spell one ("[RAVEN]"). A lone leading "[" may be OCR junk on a Type cell.
_CLOSED_TICKER = re.compile(r"^[\[<(].{1,8}[\]>)]$")
_NAME_CHARS = re.compile(r"[^0-9A-Za-z' \-.]")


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
    an overview icon misread as ``|`` is dropped."""
    body, truncated = strip_ellipsis(text.replace("’", "'"))
    body = _NAME_CHARS.sub(" ", body)
    body = re.sub(r"\s+", " ", body).strip(" -.'")
    return body, truncated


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
    past, so that row is left out."""
    name_key = _norm(clean_pilot_name(name_text)[0])
    type_key = _norm(strip_ellipsis(type_text)[0])
    if not name_key or not type_key:
        return False
    if name_key == type_key:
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


@dataclass(frozen=True)
class ParsedScan:
    rows: tuple[ScanRow, ...]
    ignored: tuple[str, ...]     # type texts of non-ship / NPC rows
    mode: str                    # "header" | "content" | "empty"
    columns: tuple[str, ...] = ()  # header roles found, left to right


def _content_parse(rows, ships: ShipIndex):
    """No header: classify each cell by what it says (see module docstring)."""
    staged = []          # (ship, ship_text, distance, [free cells])
    ignored = []
    free_all: list[Cell] = []
    for row in rows:
        best = None
        hulls = []           # every cell that reads as a hull
        for c in row:
            # A distance or a ticker is never the Type, even when it reads
            # as one: pilot "Pilot Gamma" in a Raven with ticker [RAVEN].
            text = c.text.strip()
            if _DISTANCE.match(text) or _CLOSED_TICKER.match(text):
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
                and re.search(r"[A-Za-z]", c.text)]
        free_all.extend(free)
        staged.append((best[0], best[1].text, distance, free))
    # The name column = leftmost cluster of free-text left edges that at least
    # half as many rows populate as the most populated cluster.
    name_x = None
    if free_all:
        tol = max(4.0, 0.8 * _median([c.y1 - c.y0 for c in free_all]))
        xs = sorted(c.x0 for c in free_all)
        clusters: list[list[float]] = [[xs[0]]]
        for x in xs[1:]:
            if x - clusters[-1][-1] <= tol:
                clusters[-1].append(x)
            else:
                clusters.append([x])
        top = max(len(c) for c in clusters)
        chosen = next(c for c in clusters if len(c) * 2 >= top)
        name_x = (min(chosen) - tol, max(chosen) + tol)
    out = []
    for ship, raw_type, distance, free in staged:
        cell = None
        if name_x is not None:
            cell = next((c for c in free if name_x[0] <= c.x0 <= name_x[1]), None)
        if cell is not None and is_npc_row(cell.text, raw_type, ships):
            ignored.append(raw_type)
            continue
        name, trunc = clean_pilot_name(cell.text) if cell else ("", False)
        out.append(ScanRow(name, trunc, cell.conf if cell else 0.0,
                           ship, distance, raw_type))
    return out, ignored


def _header_parse(rows, header_idx, ships: ShipIndex):
    header = rows[header_idx]
    cols = [(c.x0, header_role(c.text)) for c in header]
    pad = 0.5 * _median([c.y1 - c.y0 for c in header])
    starts = [x - pad for x, _ in cols]

    def column_of(cell: Cell) -> str | None:
        role = None
        for start, (_, r) in zip(starts, cols):
            if cell.cx >= start:
                role = r
        return role

    out, ignored = [], []
    for row in rows[header_idx + 1:]:
        by_role: dict[str, Cell] = {}
        for c in row:
            role = column_of(c)
            if role and role not in by_role:
                by_role[role] = c
            elif role:   # two cells in one column = one cell the detector split
                prev = by_role[role]
                by_role[role] = Cell(prev.x0, min(prev.y0, c.y0), c.x1,
                                     max(prev.y1, c.y1),
                                     prev.text + " " + c.text,
                                     min(prev.conf, c.conf))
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
        name, trunc = clean_pilot_name(name_cell.text) if name_cell else ("", False)
        dist = by_role.get("distance")
        out.append(ScanRow(name, trunc, name_cell.conf if name_cell else 0.0,
                           ship, dist.text if dist else "", type_cell.text))
    return out, ignored, tuple(r for _, r in cols if r)


def parse_overview(lines: Iterable, ships: ShipIndex) -> ParsedScan:
    """OCR lines of one capture -> :class:`ParsedScan`."""
    cells = as_cells(lines)
    rows = group_rows(cells)
    if not rows:
        return ParsedScan((), (), "empty")
    h = find_header(rows)
    if h is not None:
        roles = {header_role(c.text) for c in rows[h]}
        if "type" in roles:
            parsed, ignored, columns = _header_parse(rows, h, ships)
            return ParsedScan(tuple(parsed), tuple(ignored), "header", columns)
        rows = rows[h + 1:]   # a header without Type: fall back, minus the header
    parsed, ignored = _content_parse(rows, ships)
    return ParsedScan(tuple(parsed), tuple(ignored), "content")


# ---------------------------------------------------------------------------
# Session: dedup across captures, stable numbering, standings
# ---------------------------------------------------------------------------

FRIENDLY_BUCKETS = frozenset({"ours", "allies", "friendly"})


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
    standing: str = ""      # "" unknown, "hostile", "friendly", "unresolved"

    @property
    def key(self) -> str:
        return _norm(self.name)

    @property
    def display_name(self) -> str:
        return self.name + ("..." if self.name_truncated else "")

    @property
    def uncertain(self) -> bool:
        """Name the OCR was unsure of, or that ESI could not resolve."""
        return (self.name_truncated or self.name_conf < 0.85
                or self.standing == "unresolved")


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
        # Highest pilot number ever handed out. Numbers are never reused
        # within a session (a stale "ECM on #3" must not retarget onto a
        # different pilot after #3 was removed); only clear() restarts them.
        self._last_number = 0

    def clear(self) -> None:
        self.pilots.clear()
        self.unnamed.clear()
        self.ignored.clear()
        self.ignored_total = 0
        self.scans = 0
        self.last_mode = ""
        self._last_number = 0

    # -- matching --------------------------------------------------------
    def find(self, name: str, truncated: bool, ship: Ship) -> Pilot | None:
        key = _norm(name)
        if not key:
            return None
        for p in self.pilots:
            if p.key == key:
                return p
        # Truncation, either direction: a cut-off name is the prefix of a full one.
        for p in self.pilots:
            if truncated and len(key) >= 4 and p.key.startswith(key):
                return p
            if p.name_truncated and len(p.key) >= 4 and key.startswith(p.key):
                return p
        budget = _fuzzy_budget(key)
        if budget:
            best = None
            for p in self.pilots:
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
        self.unnamed = [r for r in parsed.rows if not r.name]
        self.ignored = list(parsed.ignored)
        self.ignored_total += len(self.ignored)
        new: list[Pilot] = []
        updated: set[int] = set()     # id() of KNOWN pilots this capture touched
        for row in parsed.rows:
            if not row.name:
                continue
            p = self.find(row.name, row.name_truncated, row.ship)
            if p is not None:
                updated.add(id(p))
            else:
                # A second sighting inside this same capture: still one NEW
                # pilot, not "1 new + 1 updated".
                p = next((q for q in new if q.key == _norm(row.name)), None)
            if p is None:
                new.append(Pilot(0, row.name, row.name_truncated, row.name_conf,
                                 row.ship, row.distance, self.scans, self.scans))
                continue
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

    def _merge(self, p: Pilot, row: ScanRow) -> None:
        # A full spelling beats a truncated one; otherwise the more confident
        # reading wins.
        better = ((p.name_truncated and not row.name_truncated)
                  or (p.name_truncated == row.name_truncated
                      and row.name_conf > p.name_conf))
        if better:
            p.name, p.name_truncated, p.name_conf = (
                row.name, row.name_truncated, row.name_conf)
        if row.ship.type_id != p.ship.type_id:
            p.previous_ships.append(p.ship.name)
            p.ship = row.ship
        if row.distance:
            p.distance = row.distance
        p.last_scan = self.scans

    def apply_standings(self, buckets: Mapping[str, str],
                        canonical: Mapping[str, str] | None = None) -> None:
        """``buckets``: pilot name -> "ours" / "allies" / "enemies", or
        "unresolved" (ESI knows no such character). Names absent stay unknown.
        ``canonical``: name -> ESI's own spelling. ESI matches names
        case-insensitively, so a resolved name is known to be READ right and
        takes ESI's capitalisation (the OCR's casing is the least reliable part)."""
        folded = {_norm(k): v for k, v in buckets.items()}
        spelled = {_norm(k): v for k, v in (canonical or {}).items()}
        for p in self.pilots:
            b = folded.get(p.key)
            if b is None:
                continue
            p.standing = ("friendly" if b in FRIENDLY_BUCKETS
                          else "unresolved" if b == "unresolved" else "hostile")
            if p.key in spelled and b != "unresolved":
                p.name, p.name_truncated = spelled[p.key], False
                p.name_conf = max(p.name_conf, 0.99)

    def remove(self, numbers: Iterable[int]) -> None:
        drop = set(numbers)
        self.pilots = [p for p in self.pilots if p.number not in drop]

    def rename(self, number: int, name: str) -> Pilot | None:
        """A user correction: the typed name is authoritative (confidence 1,
        not truncated) and its standing is unknown again until re-checked.
        If the corrected name is a pilot the session already has, the two
        rows are the same person: the edited row is folded into that one."""
        name, _ = clean_pilot_name(name)
        p = next((q for q in self.pilots if q.number == number), None)
        if p is None or not name:
            return None
        twin = next((q for q in self.pilots
                     if q is not p and q.key == _norm(name)), None)
        if twin is not None:
            self.pilots.remove(p)
            twin.name, twin.name_truncated, twin.name_conf = name, False, 1.0
            return twin
        p.name, p.name_truncated, p.name_conf = name, False, 1.0
        p.standing = ""
        return p

    # -- views -----------------------------------------------------------
    def _sort_key(self, p: Pilot):
        return (tier_of(p.ship.group, self.tiers), p.ship.group, p.ship.name,
                p.number or 0, p.key)

    def table(self, include_friendly: bool = False) -> list[Pilot]:
        """Pilots in target-priority order (tier, group, hull, number)."""
        rows = [p for p in self.pilots
                if include_friendly or p.standing != "friendly"]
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
