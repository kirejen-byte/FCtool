"""Tail EVE combat Gamelogs (UTF-8) and emit incoming-damage events.

Parallel of chat_monitor.py, NOT a reuse: Gamelogs are UTF-8 (chat is UTF-16LE),
so the byte-alignment (`& ~1`), half-byte handling, and `*2` position math of
chat_monitor are DELIBERATELY absent here — UTF-8 positions advance by the raw
byte length of the consumed text. Everything else (rotation/truncation via the
tail-fingerprint, partial-line buffering, per-file position persistence, glob
discovery, seed-to-EOF, 1 s poll) mirrors chat_monitor.py.

Gamelogs live in `<Documents>/EVE/logs/Gamelogs` — the sibling of Chatlogs;
resolution reuses eve_paths' redirection-aware Documents root (see
eve_paths.gamelogs_dir_for). New Gamelog files appear on every jump/warp/session
change, so the discovery loop tolerates constant rotation exactly as
chat_monitor._discover_files does.

Scope note (SCAN EVERY PREVIEW CHARACTER, cheaply): the monitor globs the whole
Gamelogs dir and maps each file to its character via the `Listener:` header, so
all characters with a live preview tile can be covered. Files whose Listener does
not resolve to a tracked character are header-read ONCE then skipped until the
tracked set changes (set_tracked_characters). Incremental byte-offset tailing +
the cheap "(combat)" prefix reject keep N-client scanning sub-millisecond.

Header-read economics (PERF PV2 / QUALITY_AUDIT C2-18, fixed 2026-07-28): a real
Gamelogs folder is an ARCHIVE, not a working set — 13,544 files on the owner's
box, of which only ~70 were written in the last week. Two rules keep the poll
thread off that archive:
  * a resolved `Listener:` is cached by MEMBERSHIP, so an empty header (~48% of
    the folder predates the `Listener:` line) is a real answer to the TAILER,
    never a per-poll miss — but the gated scan still re-asks an empty answer,
    because a transient open failure and EVE's create-then-write-the-header gap
    both LOOK like "no header", so a live file self-heals within one backstop;
  * only a file that could still be live — written inside
    `_SEED_TAIL_WINDOW_SECONDS`, or already holding unread bytes — pays the 2 KB
    header read at seed. Older files are registered at EOF with the read
    DEFERRED and are resolved lazily if they ever show a sign of life.

Damage source classification (2026-09-26 — orange NPC vs red player flash):
every DamageEvent carries `source` = "player" | "npc" | "unknown", decided on
the poll thread from the log line alone (no ESI, no bundled NPC table).
Measured over the owner's local archive (648,626 incoming-damage lines,
2021-2026, spec 2026-09-26-npc-vs-player-damage-flash §2):
  * a bracketed attacker `Name[TICKER](Ship)` was ALWAYS a player — hulls,
    player structures, player drones (521,227 lines, no NPC ever seen in it);
  * a BARE attacker `Name` was overwhelmingly an NPC (127,399 lines): NPC
    turrets write NO weapon segment, NPC missiles name the CHARGE;
  * bare PLAYERS do exist (ballpark lag in 100+-ship fights, unresolved drone
    owners, bombs) and every one of them carried a weapon segment — every bare
    line with a NON-missile weapon was a player. Bare + missile charge is
    ambiguous from the line alone (player missiles name the charge too), so a
    bounded, session-only memory of names seen bracketed on ANY tailed
    character settles it (see classify_damage_source);
  * EXCEPT a T2 charge (Rage / Fury / Javelin / Precision): a replay over
    651,916 incoming lines found 19/19 bare lines naming one came from
    bracket-confirmed players (18 from a name seen bracketed only on a LATER
    day — out of any session memory's reach), and 0 NPC lines carried a T2
    charge (NPCs fire plain, faction or Abyssal/Triglavian charges). So a
    bare T2 missile charge is "player" outright.
The final " - " segment is always one of six hit-quality words
(HIT_QUALITIES). An unrecognised final word is KEPT as the weapon, so a parse
surprise fails toward "player" (red) — never toward silencing a hostile.

EWAR cut-off (spec 10.3): a line is news only if its file was already caught
up before the read that delivered it. Windows on the tiles expire on ARRIVAL
time, so a backlog that reached them would light a calm tile for up to 30 s:
history reads therefore never fire the EWAR sink. This tailer is the one place
that KNOWS which reads are history (see _caught_up); damage, decloak and cyno
dispatch are not affected, and nothing downstream re-checks a timestamp.

ENGLISH CLIENT ONLY: the `(combat) … from` keyword match assumes the English
localization. Localized clients use translated keywords and are out of scope
for v1 (documented in the settings fine print).
"""
from __future__ import annotations

import glob
import json
import os
import re
import threading
import time
from dataclasses import dataclass, replace as _dc_replace

import log_dir_index
from app_io import atomic_write_json
from app_log import get_logger
from app_path import app_dir  # same import chat_monitor uses (chat_monitor.py:56)

# Reuse chat_monitor's verified header pattern verbatim (identical log header).
from chat_monitor import HEADER_LISTENER_PATTERN
# Incoming-EWAR line parser (pure: no I/O, no Tk, no clock). The dependency is
# ONE-WAY by design -- ewar_parse imports nothing from here. It keeps its own
# copy of the tag-stripping regex instead of importing _TAG_RE back, because
# that name is defined far BELOW this import block (either module would see a
# half-initialised other) and because importing THIS module is not free: it
# pulls in dozens of others, and the module-level get_logger() call below
# CONFIGURES THE ROOT LOGGER and opens fctool.log. None of that is something a
# line parser should need in order to be loaded or tested. (It is NOT a write
# probe -- app_dir() hard-codes writable=True on the from-source branch,
# app_path.py:223-227; the probe runs only in the frozen branches.) See
# ewar_parse's module docstring, which records the same reason: re-pointing
# _TAG_RE the other way was considered and rejected.
#
# `EwarHit` is imported for EwarEvent's annotation and as a deliberate
# re-export -- this module is where consumers and tests reach the event types.
# `from __future__ import annotations` turns that annotation into a string, so
# an unused-import sweep will read the name as dead. It is not. Keep it.
from ewar_parse import EwarHit, EwarOutgoingHit, parse_ewar_line, parse_ewar_outgoing_line, parse_peer_fields

log = get_logger(__name__)

STATE_FILE_PATH = os.path.join(app_dir(), "gamelog_monitor_state.json")

# Gamelog header line 1 is the literal word "Gamelog" (Chatlogs say "Channel ...").
_GAMELOG_HEADER_TOKEN = "Gamelog"

# PELD-parity timestamp + incoming-damage regexes (English client).
_GAMELOG_TS = r"\[\s*(?P<ts>\d{4}\.\d{2}\.\d{2}\s+\d{2}:\d{2}:\d{2})\s*\]"
DAMAGE_IN_RE = re.compile(
    _GAMELOG_TS
    + r"\s*\(combat\)\s*<[^>]*><b>(?P<dmg>\d+)</b>.*?>\s*from\b.*?"
      r"<b>(?:<[^>]*>)*(?P<attacker>[^<]+)</b>",
    re.IGNORECASE,
)
# NOTE (2026 fix): the attacker clause allows zero-or-more nested tags between
# the opening <b> and the name — the 2026 client wraps the attacker name in a
# nested <color=..> tag INSIDE the <b>…</b>, e.g.
#   … from</font> <b><color=0xffffffff>Corpum Dark Priest</b> …
# The pre-fix `<b>([^<]+)</b>` could not span that nested tag, so it matched 0%
# of real incoming-combat lines and the damage flash was silently suppressed.
# Simpler PELD fallback if a client variant slips past the full pattern; still
# gated on `from` (never `to`) so outgoing damage is never matched.
DAMAGE_IN_FALLBACK_RE = re.compile(
    r"\(combat\)\s*<.*?><b>(?P<dmg>\d+).*?>\s*from\b",
    re.IGNORECASE,
)

# Outgoing damage ("... to ...") and misses ("misses ... completely").
DAMAGE_OUT_RE = re.compile(
    _GAMELOG_TS
    + r"\s*\(combat\)\s*<[^>]*><b>(?P<dmg>\d+)</b>.*?>\s*to\b.*?"
      r"<b>(?:<[^>]*>)*(?P<target>[^<]+)</b>",
    re.IGNORECASE,
)
_MISS_OUT_RE = re.compile(
    r"Your\s+(?P<weapon>.+?)\s+misses\s+(?P<target>.+?)\s+completely",
    re.IGNORECASE,
)
_MISS_IN_RE = re.compile(
    r"(?P<attacker>.+?)\s+misses\s+you\s+completely",
    re.IGNORECASE,
)
_QUALITY_KEY_MAP = {
    "wrecks": "wreck",
    "smashes": "smash",
    "penetrates": "pen",
    "hits": "hit",
    "glances off": "glance",
    "grazes": "graze",
}

# ── Damage source classification (see the module docstring) ─────────────────
# The last " - " segment of an incoming-damage line is the hit quality. This is
# the WHOLE vocabulary observed in 648,626 real lines ("misses you completely"
# is not damage and never reaches here). Compared case-insensitively.
HIT_QUALITIES = frozenset(
    {"Hits", "Penetrates", "Smashes", "Grazes", "Glances Off", "Wrecks"})
_HIT_QUALITIES_CF = frozenset(q.casefold() for q in HIT_QUALITIES)

# A player attacker renders as `Name[TICKER](Ship)` — one bracket pair, one
# paren pair, measured on every bracketed line of a 310k-line sample. The
# ticker may be empty; the name may not. Character names cannot contain
# brackets, so `[^\[\]]` bounds the name without guessing its alphabet.
_PLAYER_ATTACKER_RE = re.compile(
    r"^\s*(?P<name>[^\[\]]*?)\s*\[[^\[\]]*\]\s*\(.*\)\s*$", re.DOTALL)

# A missile-ish weapon (the CHARGE is what the log names): NPC missile users
# write one, NPC turret users write none. "Bomb" is deliberately NOT here —
# bombs are player-only, and a bare bomber is a player whose name lagged.
# Plurals included ("Torpedoes" — the `e` is why `torpedo` needs its own tail).
_MISSILE_WEAPON_RE = re.compile(
    r"\b(?:missiles?|torpedo(?:e?s)?|rockets?)\b", re.IGNORECASE)

# A T2 missile CHARGE (Rage / Fury / Javelin / Precision), matched as a whole
# word. NPCs fire plain, faction ("Caldari Navy …", "Guristas …") or
# Abyssal/Triglavian charges — never a T2 one — so a bare attacker naming one
# is a player whose name lagged (see classify_damage_source rule 4b).
_T2_MISSILE_CHARGE_RE = re.compile(
    r"\b(?:rage|fury|javelin|precision)\b", re.IGNORECASE)

# ── Decloak notify line (English client) ─────────────────────────────────────
# EVE writes a (notify) line to the character's OWN Gamelog the instant their
# cloak drops. TWO templates share one prefix — the cause object varies widely
# (stargates, Ansiblex, Keepstar/Fortizar/Astrahus/POS, ships, ESS "Invisible
# Cloud - Disallow Cloaking", a Mobile Observatory pulse, …):
#   … (notify) Your cloak deactivates due to proximity to a nearby Stargate (…).
#   … (notify) Your cloak deactivates due to a pulse from a Mobile Observatory …
# Capture whatever follows "deactivates due to " up to the trailing period, so
# BOTH templates match and the cause is reported for logging.
#
# NEAR-MISS lines that appear in real logs and must NOT match (they are not
# decloaks): "Your cloaking systems are unable to activate due to …",
# "You cannot cloak your ship as you are being targeted…", and "Your targeting
# attempt fails because your ship is cloaked." — none contain the exact
# "cloak deactivates due to" phrase this pattern anchors on.
DECLOAK_RE = re.compile(
    r"\(notify\)\s+Your cloak deactivates due to\s+(?P<cause>.+?)\.?\s*$",
    re.IGNORECASE,
)


# ── Cyno-active lines (English client) ───────────────────────────────────────
# EVE writes NO line when a cynosural field is lit — the only evidence in the
# Gamelog is one of two CONDITIONAL lines the client emits while a field is
# already burning, both of which name the generator type verbatim:
#   … (hint) Cynosural Field Generator I is already active.
#   … (notify) You are unable to dock because while Cynosural Field Generator I
#     is active your docking systems are unusable.
# Either one proves a field is lit right now, which is all the ozone watch needs
# (it decrements the last known ozone figure by one activation — ESI's assets
# cache will not show the burn for up to an hour).
#
# NEAR-MISS lines that must NOT match: the module-activation hints for anything
# else ("… is already active" is emitted for any module re-click, so the gate
# substring alone is NOT sufficient — the captured name is what identifies it,
# and the ozone watch only acts on a name it recognises as a generator).
# Both gate substrings are matched CASE-INSENSITIVELY, to agree with the
# IGNORECASE regexes behind them: a gate stricter than its regex is a silent
# filter, and the client has changed the capitalisation of notify text before.
# One `.lower()` per candidate line is paid only after the raw-substring fast
# path misses, so the ordinary line still costs two `in` tests and nothing else.
_CYNO_ALREADY_ACTIVE_GATE = "is already active"
_CYNO_DOCKING_GATE = "is active your docking systems"


def _cyno_gate(line: str) -> bool:
    """Cheap "could this be a cyno-active line?" test, case-insensitive."""
    if _CYNO_ALREADY_ACTIVE_GATE in line or _CYNO_DOCKING_GATE in line:
        return True
    low = line.lower()
    return _CYNO_ALREADY_ACTIVE_GATE in low or _CYNO_DOCKING_GATE in low

# The client wraps the module name in markup (`<b>`, `<color=…>`, `<font …>`)
# and BREAKS IT UP: `<color=..><b>Cynosural Field Generator I</b> is already
# active.` A pattern anchored on the name therefore cannot span the closing tag
# — so the line is stripped of tags FIRST and these patterns read plain text.
# Both gate substrings survive stripping intact (the phrases are contiguous in
# the rendered text), which is what lets the cheap gate stay on the raw line.
_TAG_RE = re.compile(r"<[^>]*>")

_CYNO_ALREADY_ACTIVE_RE = re.compile(
    r"\(hint\)\s*(?P<gen>.+?)\s+is already active",
    re.IGNORECASE,
)
_CYNO_DOCKING_RE = re.compile(
    r"\bwhile\s+(?P<gen>.+?)\s+is active your docking systems",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DamageEvent:
    """One incoming-damage line for one tailed character.

    ``source`` is ``"player"`` / ``"npc"`` / ``"unknown"`` from
    :func:`classify_damage_source`. It is the LAST field and defaults to
    ``"unknown"`` so every pre-classification 4-argument construction keeps
    working; a consumer must treat ``"unknown"`` exactly like ``"player"`` (the
    fail-safe direction — an unclassifiable hit is never quietly downgraded)."""
    timestamp: str          # "YYYY.MM.DD HH:MM:SS" as written in the log
    character_name: str     # from the file's "Listener:" header
    amount: int
    attacker: str           # raw "Name[CORP](Ship)" blob, may be "" via fallback
    source: str = "unknown"  # "player" | "npc" | "unknown"
    weapon: str = ""
    quality: str = ""       # wreck | smash | pen | hit | glance | graze | ""


@dataclass(frozen=True)
class DecloakEvent:
    timestamp: str          # "YYYY.MM.DD HH:MM:SS" as written in the log
    character_name: str     # from the file's "Listener:" header
    cause: str              # e.g. "proximity to a nearby Stargate (Caldari System)"


@dataclass(frozen=True)
class CynoActiveEvent:
    """A line proving a cynosural field is burning right now.

    Same three-field shape as its two siblings above, for the same reason: the
    consumer needs to know WHO, and the timestamp is what lets a replayed file
    (the tailer re-reads from the top on rotation) be told from a live line."""
    timestamp: str          # "YYYY.MM.DD HH:MM:SS" as written in the log
    character_name: str     # from the file's "Listener:" header
    generator_name: str     # e.g. "Covert Cynosural Field Generator I", verbatim


@dataclass(frozen=True)
class EwarEvent:
    """One INCOMING electronic-/capacitor-warfare line for one tailed character.

    Same WHO + WHEN + WHAT shape as its three siblings above. The timestamp is
    the line's OWN, as written in the log. Nothing compares it to anything: a
    stale line never becomes an EwarEvent at all (see _caught_up), and a guard
    on the consumer's side that inferred staleness from stamps is what the
    cut-off replaced."""
    timestamp: str          # "YYYY.MM.DD HH:MM:SS" as written in the log
    character_name: str     # from the file's "Listener:" header
    hit: EwarHit            # effect / player-vs-npc / module / amount


@dataclass(frozen=True)
class CombatOutEvent:
    """One outgoing damage line for a tailed character (live-only)."""
    timestamp: str
    character_name: str
    amount: int
    target: str
    ship: str = ""
    corp: str = ""
    weapon: str = ""
    ammo: str = ""
    quality: str = ""       # wreck | smash | pen | hit | glance | graze | ""


@dataclass(frozen=True)
class CombatMissEvent:
    """One outgoing or incoming miss line for a tailed character (live-only)."""
    timestamp: str
    character_name: str
    direction: str          # "out" | "in"
    peer: str
    ship: str = ""
    weapon: str = ""
    source: str = "unknown"  # "player" | "npc" | "unknown" (for direction=="in")


@dataclass(frozen=True)
class EwarOutgoingEvent:
    """One outgoing EWAR line for a tailed character (live-only)."""
    timestamp: str
    character_name: str
    hit: EwarOutgoingHit


def _weapon_and_quality_of(tail: str) -> tuple[str, str]:
    """Return ``(weapon, quality_key)`` from text after the attacker's ``</b>``.

    Tags are stripped (the measured tail is ``<font size=10><color=…>TEXT``),
    the text is split on ``" - "`` into stripped non-empty segments, and the
    LAST segment is dropped iff it is a hit-quality word. What remains is
    re-joined with ``" - "`` (a weapon name may itself contain one) — ``""``
    when nothing remains, which is how an NPC turret hit reads. An unrecognised
    final word is kept AS the weapon: the fail-safe direction (see
    classify_damage_source rule 4). ``quality_key`` is normalized via
    ``_QUALITY_KEY_MAP`` (``wreck|smash|pen|hit|glance|graze|""``)."""
    segments = [s.strip() for s in _TAG_RE.sub("", tail).split(" - ")]
    segments = [s for s in segments if s]
    quality = ""
    if segments and segments[-1].casefold() in _HIT_QUALITIES_CF:
        last = segments.pop()
        quality = _QUALITY_KEY_MAP.get(last.casefold(), "")
    return (" - ".join(segments), quality)


def _weapon_of(tail: str) -> str:
    """The weapon named by the text after the attacker's closing ``</b>``."""
    return _weapon_and_quality_of(tail)[0]


def parse_damage_in_detail(line: str) -> tuple[int, str, str, str] | None:
    """Return ``(dmg:int, attacker:str, weapon:str, quality:str)`` for an
    INCOMING combat line, else None.

    ``weapon`` is ``""`` when the line names none (NPC turrets) and ``quality``
    is normalized to ``wreck|smash|pen|hit|glance|graze|""``. The fallback
    regex knows none of them: ``(dmg, "", "", "")``. Outgoing ('to'), mining,
    notify, and malformed lines all yield None.
    """
    if not line or "(combat)" not in line:
        return None
    m = DAMAGE_IN_RE.search(line)
    if m:
        try:
            dmg = int(m.group("dmg"))
        except (TypeError, ValueError):
            return None
        weapon, quality = _weapon_and_quality_of(line[m.end():])
        return (dmg, m.group("attacker").strip(), weapon, quality)
    m = DAMAGE_IN_FALLBACK_RE.search(line)
    if m:
        try:
            return (int(m.group("dmg")), "", "", "")
        except (TypeError, ValueError):
            return None
    return None


def parse_damage_detail(line: str):
    """Return ``(dmg:int, attacker:str, weapon:str)`` for an INCOMING combat
    line, else None.

    ``weapon`` is ``""`` when the line names none (NPC turrets) — see
    _weapon_of. The fallback regex (a client variant the full pattern misses;
    0 hits in the measured archive) knows neither party: ``(dmg, "", "")``.
    Outgoing ('to'), mining, notify, and malformed lines all yield None.
    """
    hit = parse_damage_in_detail(line)
    return None if hit is None else hit[:3]


def parse_damage_line(line: str):
    """Return (dmg:int, attacker:str) for an INCOMING combat line, else None.

    Outgoing ('to'), mining, notify, and malformed lines all yield None.
    Thin delegate kept for its callers/tests: the first two elements of
    :func:`parse_damage_detail`.
    """
    hit = parse_damage_detail(line)
    return None if hit is None else hit[:2]


def player_name_of(attacker):
    """Casefolded character name of a ``Name[TICKER](Ship)`` attacker blob —
    the part before ``[``, stripped — else None (a bare/empty/malformed blob).

    An empty ticker (``Name[](Ship)``) is still the player shape. Never raises."""
    if not attacker or not isinstance(attacker, str):
        return None
    m = _PLAYER_ATTACKER_RE.match(attacker)
    if not m:
        return None
    name = m.group("name").strip()
    return name.casefold() if name else None


def classify_damage_source(attacker, weapon, known_players) -> str:
    """``"player"`` / ``"npc"`` / ``"unknown"`` for one incoming-damage hit.

    Pure, never raises. ``known_players`` is anything answering ``in`` with a
    casefolded name (the monitor passes its bounded session memory). First
    matching rule wins (the measured basis is in the module docstring):
      6. no attacker at all (the fallback regex) → "unknown" — checked FIRST so
         the rules below never see an empty name;
      1. ``Name[TICKER](Ship)`` → "player" (hulls, structures, drones);
      2. bare name already seen bracketed this session → "player";
      3. bare, no weapon segment → "npc" (NPC turrets);
      4. bare, a weapon that is NOT a missile/torpedo/rocket → "player"
         (drones, turrets, smartbombs, bombs — no NPC was ever seen here);
      4b. bare, a missile-ish weapon naming a T2 CHARGE (a whole-word
         Rage / Fury / Javelin / Precision) → "player" (no NPC ever fired
         one; every such bare line came from a bracket-confirmed player);
      5. bare, any other missile-ish weapon → "npc" (NPCs name the charge).
    Rule 5 is the one ambiguous call (a lagged player firing T1 / faction
    missiles reads the same); rule 2 rescues it once the name has been seen
    bracketed, rule 4b whenever the charge is T2 — even for a name only ever
    seen bracketed LATER, which no session memory can reach."""
    name = attacker.strip() if isinstance(attacker, str) else ""
    if not name:
        return "unknown"
    if player_name_of(name) is not None:
        return "player"
    try:
        if name.casefold() in known_players:
            return "player"
    except Exception:
        # A memory that cannot answer `in` (None, wrong type) knows nobody —
        # the shape rules below still decide, and this must never raise on
        # the poll thread.
        pass
    w = weapon.strip() if isinstance(weapon, str) else ""
    if not w:
        return "npc"
    if _MISSILE_WEAPON_RE.search(w) is None:
        return "player"
    if _T2_MISSILE_CHARGE_RE.search(w) is not None:
        return "player"
    return "npc"


def parse_decloak_line(line: str):
    """Return the decloak CAUSE (str) for a "(notify) Your cloak deactivates …"
    line, else None.

    Matches BOTH the proximity template and the Mobile Observatory template
    (they share the "cloak deactivates due to" prefix); rejects the near-miss
    "unable to activate" / "cannot cloak" / "targeting attempt fails" notify
    lines. Short-circuits on the cheap "cloak deactivates" substring so the
    tailer only runs the regex on candidate lines."""
    if not line or "cloak deactivates" not in line:
        return None
    m = DECLOAK_RE.search(line)
    if m:
        return (m.group("cause") or "").strip()
    return None


def parse_cyno_active_line(line: str, character_name: str = ""):
    """Return a :class:`CynoActiveEvent` for a cyno-is-burning line, else None.

    Matches BOTH conditional templates (the ``(hint) … is already active``
    re-click and the ``unable to dock because while … is active your docking
    systems are unusable`` notify) and captures the module name each names
    verbatim, stripped of the client's markup tags. The timestamp is read off
    the line; ``character_name`` is supplied by the tailer from the file's
    ``Listener:`` header, exactly as for the damage and decloak events.

    **Neither line is an ACTIVATION** — both are rejected-action lines and a
    pilot can emit a dozen of either during one cycle, so a consumer must
    de-duplicate (``ozone_watch.WatchState.observe_cyno_lit`` does, per
    generator cycle). Treating each line as one burn walks a full hold down to
    a fabricated number in seconds.

    Short-circuits on the two cheap gate substrings so the tailer runs no regex
    on an ordinary line. The gate is deliberately NOT specific to cyno
    generators — ``is already active`` is emitted for any module re-click — so
    the name is the identification and the caller filters it
    (``ozone_watch.is_generator_name``). Never raises."""
    if not line or not _cyno_gate(line):
        return None
    plain = _TAG_RE.sub(" ", line)
    for pattern in (_CYNO_DOCKING_RE, _CYNO_ALREADY_ACTIVE_RE):
        m = pattern.search(plain)
        if m:
            name = (m.group("gen") or "").strip()
            if name:
                return CynoActiveEvent(timestamp=_ts_of(line),
                                       character_name=str(character_name or ""),
                                       generator_name=name)
    return None


def _ts_of(line: str) -> str:
    m = re.search(_GAMELOG_TS, line)
    return m.group("ts") if m else ""


def parse_damage_out_line(line: str, character_name: str = "") -> CombatOutEvent | None:
    """Return a :class:`CombatOutEvent` for an OUTGOING combat line, else None."""
    if not line or "(combat)" not in line:
        return None
    if " to " not in line and ">to" not in line and " to<" not in line:
        return None
    m = DAMAGE_OUT_RE.search(line)
    if not m:
        return None
    try:
        dmg = int(m.group("dmg"))
    except (TypeError, ValueError):
        return None
    raw_target = m.group("target").strip()
    target_name, corp, ship = parse_peer_fields(raw_target)
    tail = line[m.end():]
    segments = [s.strip() for s in _TAG_RE.sub("", tail).split(" - ")]
    segments = [s for s in segments if s]
    quality = ""
    if segments and segments[-1].casefold() in _QUALITY_KEY_MAP:
        quality = _QUALITY_KEY_MAP[segments.pop().casefold()]
    weapon = ""
    ammo = ""
    if len(segments) >= 2:
        weapon = segments[0]
        ammo = " - ".join(segments[1:])
    elif len(segments) == 1:
        weapon = segments[0]
    return CombatOutEvent(
        timestamp=m.group("ts"),
        character_name=str(character_name or ""),
        amount=dmg,
        target=target_name or raw_target,
        ship=ship,
        corp=corp,
        weapon=weapon,
        ammo=ammo,
        quality=quality,
    )


def parse_miss_line(line: str, character_name: str = "",
                    known_players=()) -> CombatMissEvent | None:
    """Return a :class:`CombatMissEvent` for an out/in miss line, else None."""
    if not line or "(combat)" not in line or "misses" not in line or "completely" not in line.lower():
        return None
    plain = _TAG_RE.sub("", line)
    if "(combat)" in plain:
        plain = plain.split("(combat)", 1)[1].strip()
    if len(plain) > 1024:
        return None
    m = _MISS_IN_RE.search(plain)
    if m:
        att_raw = m.group("attacker").strip()
        name, _corp, ship = parse_peer_fields(att_raw)
        source = classify_damage_source(att_raw, "", known_players)
        return CombatMissEvent(
            timestamp=_ts_of(line),
            character_name=str(character_name or ""),
            direction="in",
            peer=name or att_raw,
            ship=ship,
            weapon="",
            source=source,
        )
    m = _MISS_OUT_RE.search(plain)
    if m:
        weapon = re.sub(r"^group\s+of\s+", "", m.group("weapon").strip(), flags=re.IGNORECASE)
        target_raw = m.group("target").strip()
        name, _corp, ship = parse_peer_fields(target_raw)
        return CombatMissEvent(
            timestamp=_ts_of(line),
            character_name=str(character_name or ""),
            direction="out",
            peer=name or target_raw,
            ship=ship,
            weapon=weapon,
            source="unknown",
        )
    return None


# ── source diagnostics ───────────────────────────────────────────────────────
# The damage-flash AND decloak features both read the Gamelogs folder, so a
# missing/empty/mis-detected folder kills BOTH silently (the friend-box bug:
# flashes work for the owner, dead for a friend whose Documents layout differs).
# The monitor keeps a cheap immutable status snapshot — computed on its OWN poll
# thread, read by the settings status line via status_snapshot() — so the source
# is diagnosable at a glance without any per-tick IO on the Tk thread.
@dataclass(frozen=True)
class GamelogStatus:
    logs_dir: str           # the effective Gamelogs directory ("" if none)
    dir_exists: bool        # os.path.isdir(logs_dir)
    scanning: bool          # True once a live poll produced this (vs a static probe)
    file_count: int         # gamelog files discovered in the folder
    active_count: int       # discovered files whose Listener is a tracked character
    unmatched: tuple        # tracked characters with no discovered gamelog file yet


def compute_status(logs_dir, positions, listeners, tracked, *,
                   scanning, dir_exists=None):
    """Build a :class:`GamelogStatus` from the monitor's in-memory dicts.

    Does at most one cheap ``os.path.isdir`` stat (NEVER a glob — the mtime-gate
    invariant forbids per-poll globbing) unless ``dir_exists`` is supplied.
    ``positions`` is ``{path: offset}``; ``listeners`` is ``{path: char}`` whose
    value may also be ``""`` (read, no `Listener:` line) or ``None`` (header read
    DEFERRED at seed) — both are falsy here, so such a file counts toward
    ``file_count`` but never toward ``active_count`` or ``present``.
    ``tracked`` is the lowercased tracked-char set, or ``None`` (track everything).
    Pure apart from the optional single stat — fully unit-testable."""
    d = logs_dir or ""
    if dir_exists is None:
        try:
            dir_exists = bool(d) and os.path.isdir(d)
        except OSError:
            dir_exists = False
    tset = (None if tracked is None
            else {str(t).strip().lower() for t in tracked if str(t).strip()})
    present = set()
    active = 0
    for path in positions:
        ln = (listeners.get(path) or "").strip().lower()
        if not ln:
            continue
        present.add(ln)
        if tset is None or ln in tset:
            active += 1
    unmatched = tuple(sorted(tset - present)) if tset else ()
    return GamelogStatus(logs_dir=d, dir_exists=bool(dir_exists),
                         scanning=bool(scanning), file_count=len(positions),
                         active_count=active, unmatched=unmatched)


_UNSET = object()


def probe_status(logs_dir):
    """Static (monitor-not-running) snapshot: folder existence only, no scan."""
    return compute_status(logs_dir, {}, {}, None, scanning=False)


def gamelog_status_line(snap):
    """Concise, actionable one-liner for the settings status label. Pure.

    Order matters: absence beats emptiness beats character-mismatch, so the most
    actionable message always wins."""
    if snap is None:
        return "Gamelogs: source unknown"
    d = snap.logs_dir
    if not d:
        return "Gamelogs: no folder found — set one with Browse…"
    if not snap.dir_exists:
        return f"Gamelogs: folder not found — {d}"
    if not snap.scanning:
        return f"Gamelogs: {d}"                 # idle: monitor not running yet
    if snap.file_count == 0:
        return ("Gamelogs: folder has no gamelog files — enable EVE ▸ "
                "Settings ▸ 'Log game events to file'")
    if snap.active_count == 0:
        return (f"Gamelogs: {snap.file_count} file(s) found, none for your "
                f"previewed characters yet")
    if snap.unmatched:
        return (f"Gamelogs: watching {snap.active_count} file(s) — no recent log "
                f"for {', '.join(snap.unmatched)}")
    return f"Gamelogs: watching {snap.active_count} file(s)"


class GamelogMonitor:
    """UTF-8 Gamelog tailer. on_event(DamageEvent) is called on the polling
    thread; the fc_gui wiring (Task B6) marshals to the Tk thread. An optional
    on_decloak(DecloakEvent) callback rides the SAME tailing pass — each complete
    line is checked for a decloak notify alongside the incoming-damage parse — so
    covering decloaks costs one extra (short-circuited) regex per line and no
    second file read.

    Structure mirrors chat_monitor.ChatMonitor: a discovery loop over the
    Gamelogs dir + per-file tailer with rotation/truncation detection. The
    ONLY substantive differences are UTF-8 decode + no byte-alignment on the
    read position.

    Each DamageEvent is classified (``source``) on the poll thread, against a
    bounded session memory of player names seen bracketed on ANY tailed file.
    """

    # Bound on the seen-bracketed player-name memory (see _remember_player).
    # A 100+-ship fight shows a few hundred distinct attackers; 2,048 keeps a
    # long session's worth of them for well under 1 MB. A class attribute so
    # tests can shrink it.
    _KNOWN_PLAYERS_CAP = 2048

    def __init__(self, on_event, logs_dir=None, state_path=STATE_FILE_PATH,
                 poll_interval=1.0, on_decloak=None, on_cyno_active=None,
                 on_ewar=None, on_damage_out=None, on_miss=None,
                 on_ewar_out=None, live_only_all: bool = False):
        self._on_event = on_event
        self._on_decloak = on_decloak        # optional DecloakEvent sink (parallel of on_event)
        # optional CynoActiveEvent sink ("Watch my ozone"); same shape again.
        # An UNSET callback is the cheap gate: no sink, no parse, so a consumer
        # that does not want these lines pays nothing per line.
        self._on_cyno_active = on_cyno_active
        # optional EwarEvent sink (the preview tiles' EWAR icon bar); fourth
        # sink, same deal. An UNSET callback is again the cheap gate -- no sink,
        # no parse, not even ewar_parse's four substring tests. `on_ewar` is the
        # LAST keyword on purpose: every existing positional construction of
        # this monitor keeps working unchanged.
        self._on_ewar = on_ewar
        # Optional live-only telemetry sinks (FCToolPilot Hub beacon). Same
        # _caught_up cutoff as on_ewar so history never replays into the Hub.
        self._on_damage_out = on_damage_out
        self._on_miss = on_miss
        self._on_ewar_out = on_ewar_out
        # When True (FCToolPilot), gate on_event/on_decloak/on_cyno_active on
        # live_ok (_caught_up) as well so history never replays to telemetry.
        self._live_only_all = bool(live_only_all)
        self._logs_dir = logs_dir            # resolved lazily (see B6 wiring)
        self._state_path = state_path
        self._poll_interval = poll_interval
        self._positions: dict[str, int] = {}         # path -> byte offset
        self._fingerprints: dict[str, bytes] = {}    # path -> tail bytes
        self._buffers: dict[str, str] = {}           # path -> partial-line text
        # path -> `Listener:` for that file. FOUR states, all load-bearing:
        #   ABSENT   never registered (only reachable before seed_file runs);
        #   None     header read DEFERRED at seed (archive file — see seed_file);
        #   ""       read produced no name. Usually final (~48% of a real folder
        #            predates the header line) but NOT always — see discover_files;
        #   "Name"   resolved and authoritative.
        self._listeners: dict[str, str | None] = {}
        # The EWAR cut-off (spec 10.3): paths whose file had been read through
        # to EOF at the last look. A line is news only if its file was ALREADY
        # here before the read that delivered it; a read from any other path
        # is history, so the EWAR sink stays shut for it and the path joins
        # once that read has consumed the file. Membership is earned at three
        # places, each through _mark_caught_up: seed_file at a real EOF, and
        # poll_file after a read and when it finds nothing to read. It is lost
        # when the tailer loses its place or stops looking: a rotation, an
        # untracked file, a re-pointed folder, or a gap between looks past
        # _CAUGHT_UP_MAX_GAP_SECONDS, whatever caused it. So it FAILS CLOSED:
        # any route nobody thought of reads as history. The cost is that a
        # first read can swallow up to one poll of fresh lines, which is the
        # right way round for a tile that must never show a fight that is over.
        # Poll-thread state, except that set_logs_dir clears it from the Tk
        # thread, before its neighbours above (see there).
        self._caught_up: set[str] = set()
        # path -> time.monotonic() of the last look that left it caught up. Set
        # only by _mark_caught_up, so a failed stat or open is not a look. An
        # entry a removal leaves behind is harmless: joining stamps it anew.
        self._last_look: dict[str, float] = {}
        # New-file discovery gate (see discover_files) — mirrors chat_monitor's
        # `_last_dir_mtime` gate verbatim: re-globbing the Gamelogs directory is
        # O(files-in-dir) and, like Chatlogs, it accumulates files indefinitely
        # over a long session, so an unconditional glob every 1s poll holds the
        # GIL long enough to stall the Tk main thread. A new Gamelog file bumps
        # the directory's mtime (creation), while damage/decloak lines appended
        # to already-tracked files do not, so we glob only when the directory
        # changed since the last scan, with a backstop interval as a safety net.
        # A "racy" mtime (log_dir_index.is_racy) is never recorded here.
        self._last_dir_mtime: float | None = None
        self._last_full_scan_monotonic: float = 0.0
        # Set of lowercased character names with a live preview tile; None means
        # "track everything" (before the tick has told us otherwise).
        self._tracked: set[str] | None = None
        # Casefolded names of attackers seen in the bracketed PLAYER shape,
        # used as an insertion-ordered set (values are None; oldest first,
        # re-sighting moves a name to the end). ONE memory shared across every
        # tailed character, so a gang seen bracketed on one alt classifies as
        # players where it renders bare on another. Bounded by
        # _KNOWN_PLAYERS_CAP. Read and written ONLY on the poll thread (inside
        # poll_file), so it needs no lock. These are THIRD-PARTY player names:
        # session-only — never persisted (the state file holds tail positions
        # only) and never logged. Not path-scoped, so set_logs_dir keeps it.
        self._known_players: dict[str, None] = {}
        # Daemon thread / stop-event fields (mirror ChatMonitor).
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state_dirty = False
        self._last_state_flush = 0.0
        self._persisted_state: dict[str, dict] = self._load_state()
        # Cheap diagnostic snapshot read by the settings status line via
        # status_snapshot(); refreshed at the end of every poll_once and whenever
        # the watched dir is re-pointed. Immutable → atomic reference swap, so the
        # Tk thread reads it without a lock. Seeded here so a reader before the
        # first poll gets a valid (idle) snapshot rather than None.
        self._status = probe_status(self._logs_dir)
        # The O(files) status aggregation (compute_status) is cached against
        # this generation: every mutation of the key set of _positions, the
        # values of _listeners, _tracked or _logs_dir goes through a helper
        # that calls _bump_status(), and poll_once re-aggregates only when the
        # generation moved. (gen, GamelogStatus) or None.
        self._status_gen = 0
        self._status_lock = threading.Lock()
        self._status_cache = None

    def _bump_status(self) -> None:
        """Mark the cached status aggregate stale (any thread).

        INVARIANT: mutate FIRST, then bump. The reader (_refresh_status)
        snapshots the generation before aggregating, so a bump that lands
        before its mutation lets a status built from the old state be cached
        under the new generation and stick. The increment is locked (writers
        run on the Tk and poll threads); the reader's read stays lock-free."""
        with self._status_lock:
            self._status_gen += 1

    def _set_position(self, path, value) -> None:
        """Store a tail offset. Only a NEW key changes the status (it counts
        files); an offset update for a known key never does."""
        is_new = path not in self._positions
        self._positions[path] = value
        if is_new:
            self._bump_status()

    def _set_listener(self, path, listener) -> None:
        """Store a listener; a changed value (or new key) stales the status."""
        changed = self._listeners.get(path, _UNSET) != listener
        self._listeners[path] = listener
        if changed:
            self._bump_status()

    def _refresh_status(self) -> None:
        """Publish the status snapshot. The one cheap isdir runs every call;
        the loop over every known file runs only when the generation moved."""
        gen = self._status_gen          # read BEFORE aggregating (race-safe)
        d = self._logs_dir
        try:
            exists = bool(d) and os.path.isdir(d)
        except OSError:
            exists = False
        cache = self._status_cache
        if (cache is None or cache[0] != gen
                or cache[1].logs_dir != (d or "")):
            status = compute_status(d, self._positions, self._listeners,
                                    self._tracked, scanning=True,
                                    dir_exists=exists)
        else:
            status = cache[1]
            if status.dir_exists != exists:
                status = _dc_replace(status, dir_exists=exists)
        self._status_cache = (gen, status)
        self._status = status

    # --- public interface --------------------------------------------------

    def status_snapshot(self):
        """Return the latest :class:`GamelogStatus` (atomic reference read; the
        poll thread swaps in a fresh immutable snapshot each cycle)."""
        return self._status

    def set_logs_dir(self, logs_dir) -> None:
        """Re-point the monitor at a new Gamelogs directory (settings override
        change) WITHOUT a restart.

        Clears per-file tail state so the old dir's files stop being tailed,
        resets the discovery mtime-gate so the new dir is re-globbed on the next
        poll, and refreshes the status snapshot immediately. A no-op when the
        directory is unchanged (so a redundant Clear/Browse never wipes live
        tail positions)."""
        new = logs_dir or None
        if new == self._logs_dir:
            return
        self._logs_dir = new
        self._bump_status()
        # The cut-off FIRST: the poll thread keeps running through this method,
        # and a read landing just after _positions.clear() starts from byte 0.
        # Were its path still in the set, the whole file would arrive as news
        # (forced: 400 of 400 old lines).
        self._caught_up.clear()
        self._last_look.clear()
        self._positions.clear()
        self._bump_status()
        self._fingerprints.clear()
        self._buffers.clear()
        self._listeners.clear()
        self._bump_status()
        # _known_players is deliberately NOT cleared: player names are not
        # path-scoped, and it is poll-thread-owned (this runs on the Tk thread).
        self._last_dir_mtime = None
        self._last_full_scan_monotonic = 0.0
        self._status = probe_status(self._logs_dir)

    def set_tracked_characters(self, names) -> None:
        """Restrict active tailing to these character names (lowercased match).

        Called from the fc_gui tick when the set of live preview tiles changes.
        Pass None to track every discovered character.
        """
        if names is None:
            new = None
        else:
            new = {str(n).strip().lower() for n in names if str(n).strip()}
        changed = new != self._tracked
        self._tracked = new
        if changed:
            self._bump_status()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=2)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:
                log.exception("[preview] gamelog poll failed")
            self._stop.wait(self._poll_interval)

    # --- header (identical to chat_monitor: read first ~2KB, find Listener) ---

    def _read_listener(self, path) -> str:
        try:
            with open(path, "rb") as f:
                head = f.read(2048)
            text = head.decode("utf-8", errors="replace")   # UTF-8, not UTF-16LE
        except OSError:
            return ""
        if _GAMELOG_HEADER_TOKEN not in text:
            return ""                                        # not a Gamelog file
        for ln in text.splitlines():
            m = HEADER_LISTENER_PATTERN.search(ln)
            if m:
                return m.group(1).strip()
        return ""

    def _listener_for(self, path) -> str:
        """Cached `Listener:` for `path` — reads the 2 KB header AT MOST ONCE.

        MEMBERSHIP-based on purpose. The shape this replaces,
        ``self._listeners.get(path) or self._read_listener(path)``, treated a
        legitimately EMPTY header ("") as a cache MISS, so every headerless file
        was re-opened and re-parsed on EVERY 1 s poll, forever — ~6,500 files on
        the owner's folder (~48% of it predates the `Listener:` header line), at
        0.15–4.45 ms each. That alone kept the poll thread permanently saturated
        (PERF PV2 / QUALITY_AUDIT C2-18).

        A stored ``None`` means the header read was DEFERRED at seed time (see
        seed_file): resolving it here is the lazy path, taken only once the file
        has earned an open by actually having content to tail. A stored ``""`` is
        returned verbatim — re-asking an empty answer is the gated scan's job
        alone (discover_files), never the tailer's, or the per-poll re-read this
        cache exists to kill comes straight back.
        """
        cached = self._listeners.get(path)
        if cached is not None:          # "" is a REAL answer (headerless file)
            return cached
        listener = self._read_listener(path)
        self._set_listener(path, listener)
        return listener

    def _within_tail_window(self, mtime) -> bool:
        """True when `mtime` is recent enough that EVE could still be appending."""
        if mtime is None:
            return False
        return (time.time() - mtime) <= self._SEED_TAIL_WINDOW_SECONDS

    def _at_eof(self, path, position) -> bool:
        """True when a real stat puts EOF exactly at `position`.

        A real stat, never a pre-fetched ``st``: see seed_file."""
        try:
            return os.path.getsize(path) == position
        except OSError:
            return False

    def _mark_caught_up(self, path) -> None:
        """This file has been read to EOF, as of now: the ONE way into the set,
        so a member always has a last look to expire from (see poll_file)."""
        self._last_look[path] = time.monotonic()
        self._caught_up.add(path)

    def _is_tracked(self, listener: str) -> bool:
        if self._tracked is None:
            return True
        return bool(listener) and listener.lower() in self._tracked

    # --- discovery ---------------------------------------------------------

    def _logs_directory(self):
        return self._logs_dir

    # Backstop: force a full directory re-glob at least this often even when the
    # directory mtime looks unchanged, mirroring chat_monitor._discover_files's
    # _DIR_RESCAN_INTERVAL_SECONDS. 60s bounds worst-case new-file discovery
    # latency while cutting the per-second glob by ~60x on a long session.
    _DIR_RESCAN_INTERVAL_SECONDS = 60.0

    # How long caught-up stays true without a look at the file (spec 10.3).
    # Staleness equals the gap between looks. Real cycles run 1.01-1.08 s, so
    # 3 failed polls (a gap of about 4 s; a 3.0 s outage measured 4.03 s) are
    # tolerated and a fourth is not (a 4.5 s outage gave a 5.05 s gap and
    # swallowed 18 lines): the real tolerance is 3 polls. Past this a read is
    # history whatever caused the gap. Kept above an antivirus read blip (the
    # transient failed open _read_listener's retry exists for), which must not
    # swallow a one-shot scramble.
    _CAUGHT_UP_MAX_GAP_SECONDS = 5.0

    # Live tail window (PERF PV2). A file whose last write is older than this
    # cannot be one a client still holds open — EVE opens a NEW Gamelog per
    # session, and a week of silence means that session is long over — so its
    # `Listener:` header is not worth reading at seed time. Measured file ages in
    # the owner's 13,544-file folder: 4 within 1 h, 12 within 6 h, 45 within 24 h,
    # 71 within 7 days. A week therefore header-reads ~0.5% of the folder
    # (~11–36 ms) instead of all of it (~60 s), while keeping every file the
    # client could conceivably still be appending to on the EAGER path.
    _SEED_TAIL_WINDOW_SECONDS = 7 * 24 * 3600.0

    def _dir_stat_index(self, logs_dir):
        """``{path: os.stat_result}`` for the whole Gamelogs dir, from ONE
        directory enumeration. ``{}`` on any failure: that scan then registers
        nothing, and the next gated scan (directory-mtime change or the
        backstop) enumerates again.

        ``os.scandir`` serves size/mtime out of the enumeration itself, whereas
        ``os.stat``/``getsize`` re-opens each file — which on this directory
        class (OneDrive-hosted, real-time AV filter) costs 71–85 µs per file and
        never warms up. Measured on the owner's 13,544-file folder: **62 ms for
        the whole sweep vs 963 ms of individual stats**. Called ONLY from
        discover_files' already-gated scan branch (directory-mtime change or the
        60 s backstop) — never per poll."""
        index = {}
        try:
            with os.scandir(logs_dir) as it:
                for entry in it:
                    try:
                        if not entry.is_file():
                            continue
                        # Key as ``os.path.join(logs_dir, name)`` (the spelling
                        # glob.glob used to produce), so the index and
                        # self._positions share one path spelling.
                        index[os.path.join(logs_dir, entry.name)] = entry.stat()
                    except OSError:
                        continue
        except OSError:
            return {}
        return index

    def _resolve_deferred(self, path, st) -> None:
        """Promote a file whose listener is not yet a real name — DEFERRED at seed
        (``None``) or an empty ``""`` that may have been transient (see
        discover_files) — once it shows a sign of life: unread bytes past our
        recorded position, or a write inside the live tail window.

        The store is unconditional and lands BEFORE any tail emission this cycle
        (poll_once runs discover_files first), so a promoted file is attributed
        from its very next line; a re-read that is still headerless simply stores
        ``""`` again, harmlessly.

        Runs on discover_files' gated scan, reusing the stat that scan already
        holds, so a dead archive file costs nothing at all — no open, and no
        per-poll stat either. Checking growth per POLL instead is not viable at
        this scale: 13,544 individual stats measure ~0.96 s on this folder class,
        which would re-saturate exactly the thread PV2 frees. The cost of that
        choice is bounded promotion latency (one backstop interval, 60 s) for a
        file the client cannot actually be writing to (see
        _SEED_TAIL_WINDOW_SECONDS)."""
        if st is None:
            return
        if (st.st_size > self._positions.get(path, 0)
                or self._within_tail_window(st.st_mtime)):
            self._set_listener(path, self._read_listener(path))

    def discover_files(self):
        """Register any new Gamelog files (seed to EOF). Constant-rotation safe:
        new files appear every jump/warp/session change.

        Skips the (potentially very expensive) directory glob when the Gamelogs
        directory is unchanged since the last scan: a new Gamelog file bumps the
        directory's mtime, whereas appends to already-tracked files do not, so a
        stable mtime means there is no new file to discover. A long backstop
        interval still forces an occasional full re-glob as a safety net. The
        "racily clean" rule guards the gate: a directory mtime within
        log_dir_index.RACY_WINDOW_S before the scan started is NOT recorded (a
        second Gamelog created in the same coarse mtime tick would leave it
        unchanged), so polls keep scanning until that mtime has aged out. This
        keeps the once-per-second poll off the GIL-heavy glob that otherwise
        stalls the Tk main thread once the Gamelogs folder accumulates many
        files over a long session (mirrors chat_monitor._discover_files)."""
        logs_dir = self._logs_directory()
        if not logs_dir:
            return
        now_monotonic = time.monotonic()
        try:
            dir_mtime = os.path.getmtime(logs_dir)
        except OSError:
            dir_mtime = None
        unchanged = (dir_mtime is not None
                     and dir_mtime == self._last_dir_mtime)
        within_backstop = (
            (now_monotonic - self._last_full_scan_monotonic)
            < self._DIR_RESCAN_INTERVAL_SECONDS)
        if unchanged and within_backstop:
            return  # directory unchanged since last scan — no new files to find
        # Racy rule (log_dir_index.is_racy): the wall clock is read BEFORE the
        # enumeration. A directory mtime that fresh may be shared by a Gamelog
        # created a moment later in the same coarse clock tick, so it is not
        # recorded and the next poll scans again, until it ages out.
        scan_start_wall = time.time()
        self._last_dir_mtime = (
            None if log_dir_index.is_racy(dir_mtime, scan_start_wall)
            else dir_mtime)
        self._last_full_scan_monotonic = now_monotonic
        # ONE enumeration feeds the path list, seed sizing and deferred
        # promotion; see _dir_stat_index for why it is not one stat per file.
        # `*.txt` glob parity on Windows: case-insensitive suffix, and a leading
        # dot is never matched by a glob wildcard.
        stats = self._dir_stat_index(logs_dir)
        paths = [p for p in stats
                 if (b := os.path.basename(p)).lower().endswith(".txt")
                 and not b.startswith(".")]
        for path in paths:
            if path not in self._positions:
                self.seed_file(path, st=stats.get(path))
            elif not self._listeners.get(path):
                # FALSY listener — retry it here, gated by _resolve_deferred's
                # "grew OR still inside the tail window" test (PERF PV2). All
                # three falsy states earn that retry:
                #   None   → header read DEFERRED at seed (archive file);
                #   ""     → a read that found no `Listener:`. Usually the real,
                #            final answer — but _read_listener ALSO returns "" on
                #            an OSError (this box's real-time AV filter fails
                #            opens transiently, a documented class) and for a live
                #            file whose first 2 KB do not hold the header YET:
                #            creating the file bumps the dir mtime and therefore
                #            arms the very next gated scan, which races EVE's
                #            header write. Treating those as authoritative forever
                #            silently kills damage flash + decloak alerts for that
                #            character until restart, so the empty answer must
                #            stay retryable HERE (self-heals within one backstop,
                #            ≤60 s) even though it is authoritative to the tailer;
                #   absent → never resolved at all; same treatment.
                # The archive cost model is unchanged: an out-of-window file that
                # has not grown fails _resolve_deferred's gate and is never opened
                # (~6,500 such files on the owner's box), and an in-window empty
                # header is retried at most once per gated scan (backstop 60 s,
                # but a dir-mtime bump — e.g. a new gamelog being created — can
                # arm one sooner) — a few dozen (71 in-window files measured).
                self._resolve_deferred(path, stats.get(path))

    def seed_file(self, path, st=None):
        """Register a file and set its position to EOF (existing lines not replayed).

        `st` is an optional pre-fetched ``os.stat_result`` (see _dir_stat_index);
        omit it and the file is stat'ed directly.

        HEADER-READ POLICY (PERF PV2): the 2 KB `Listener:` header read is paid
        only for a file that could still be LIVE — last written inside
        `_SEED_TAIL_WINDOW_SECONDS`, or already holding unread bytes (a
        persisted-state resume gap means we are about to tail it anyway). Every
        older file is registered at EOF with its listener DEFERRED (`None`) and
        is never opened; `_resolve_deferred` reads its header on a later gated
        scan if it ever grows, and attribution works from that point on.
        Before this, enabling previews header-read the whole folder — 13,533
        files × 4.45 ms ≈ **60 s of blocking I/O**, re-paid on every
        `set_logs_dir`."""
        if st is None:
            try:
                st = os.stat(path)
            except OSError:
                st = None
        size = st.st_size if st is not None else 0
        mtime = st.st_mtime if st is not None else None
        # Resume from persisted state when the file is known and hasn't shrunk.
        key = self._state_key(path)
        prior = self._persisted_state.get(key)
        resume = size
        if prior:
            try:
                saved = int(prior.get("last_pos", 0))
            except (TypeError, ValueError):
                saved = 0
            if 0 <= saved <= size:
                resume = saved
        self._set_position(path, resume)
        self._fingerprints[path] = b""
        self._buffers[path] = ""
        eager = resume < size or self._within_tail_window(mtime)
        self._set_listener(path, self._read_listener(path) if eager else None)
        # The EWAR cut-off: only a file that really resumes at EOF starts out
        # caught up. `size` cannot answer that. `st` is normally a directory
        # enumeration entry, and that LAGS a file a writer holds open (measured
        # on NTFS: 100 bytes reported for 25,100 written, until something
        # opened the file). EVE holds its gamelog open, so on the very relaunch
        # this rule exists for, a persisted position behind the real EOF equals
        # the enumerated size. The extra stat is paid only here, once, by the
        # few eager files, which have just paid a header read anyway.
        # A DEFERRED file stays out as well: nothing reads it until the gated
        # scan promotes it, so its bytes pile up exactly as a hidden tile's do.
        # The discard matters when the path is already in the set: the poll
        # thread can add it back just after set_logs_dir cleared the set.
        if eager and self._at_eof(path, resume):
            self._mark_caught_up(path)
        else:
            self._caught_up.discard(path)

    def poll_once(self):
        """One cycle: discover new files, then tail each tracked file."""
        self.discover_files()
        for path in list(self._positions):
            if self._listeners.get(path, "") is None:
                # DEFERRED (None): the seed skipped the 2 KB header read (archive
                # file, older than the live tail window). Not opened and not even
                # stat'ed here — discover_files' gated scan owns EVERY promotion;
                # this site never re-asks a question that would cost an open.
                # (That asymmetry with discover_files' `not …` test is deliberate:
                # the gated scan retries falsy listeners nearly for free off a
                # stat it already holds, whereas retrying here would be per-poll.)
                # The "" default is load-bearing — it maps the fourth state,
                # ABSENT, onto "never resolved" (resolved by _listener_for below)
                # rather than onto "deferred". The remaining two states fall
                # through by design: a real name is tailed, and "" reaches
                # _is_tracked, which rejects it whenever a tracked set exists
                # (fc_gui always supplies one; `None` = track-everything is only
                # the pre-first-tick state).
                continue
            listener = self._listener_for(path)
            if not self._is_tracked(listener):
                # Its unread bytes pile up while the tile is away and would
                # otherwise arrive as one stale batch when it returns.
                self._caught_up.discard(path)
                continue
            self.poll_file(path)
        self._maybe_flush_state()
        # Refresh the diagnostic snapshot from the just-updated in-memory state
        # (one cheap isdir, no glob). Runs on the poll thread — never the Tk one.
        self._refresh_status()

    def _remember_player(self, name: str) -> None:
        """Record a casefolded bracket-confirmed player name (poll thread only).

        Insert or move-to-end, then evict oldest-first beyond
        _KNOWN_PLAYERS_CAP — so an attacker still shooting is always the LAST
        to be evicted (least-recently-seen goes first). Never persisted, never
        logged."""
        known = self._known_players
        known.pop(name, None)            # re-sighting refreshes recency
        known[name] = None
        cap = max(1, int(self._KNOWN_PLAYERS_CAP))
        while len(known) > cap:
            del known[next(iter(known))]     # dicts iterate oldest-first

    def poll_file(self, path):
        """One tailing pass over `path`. UTF-8, NO byte alignment.

        Mirrors chat_monitor._tail_file (rotation/truncation via fingerprint,
        partial-line buffer) EXCEPT:
          - read_start = self._positions.get(path, 0)   # NOT `& ~1`
          - decode raw bytes as UTF-8
          - new position = read_start + len(consumed raw bytes)
        For each COMPLETE line, parse_damage_detail(); on a hit, a bracketed
        (player-shape) attacker is remembered FIRST, then a
        DamageEvent(timestamp=_ts_of(line), character_name=listener, ...,
        source=classify_damage_source(...)) is emitted. The
        SAME line is also run through parse_decloak_line() (short-circuited on a
        cheap substring); on a hit a DecloakEvent is emitted via on_decloak, and
        again through parse_cyno_active_line() for on_cyno_active, and again
        through parse_ewar_line() for on_ewar (which additionally requires a
        non-empty listener and a live read -- see the comment where `ewar_sink`
        is decided). All three extra parses are skipped entirely when their
        sink is None.

        The file's `Listener:` is resolved only once there is actually new text
        to attribute (below), so a pass that finds nothing new never opens the
        file for its header (PERF PV2). That resolve is DEFENCE IN DEPTH for
        DIRECT callers only: reached via poll_once, a still-deferred (`None`)
        file is `continue`d before it ever gets here, so in the running monitor
        the deferred→resolved promotion always happens on discover_files' gated
        scan instead. Keep the call — it makes poll_file correct standalone.
        """
        # Caught-up is only true as of the last look (spec 10.3). No look on
        # record expires as well, so that fails closed too.
        if path in self._caught_up:
            looked = self._last_look.get(path)
            if (looked is None or time.monotonic() - looked
                    > self._CAUGHT_UP_MAX_GAP_SECONDS):
                self._caught_up.discard(path)
        read_start = self._positions.get(path, 0)
        fingerprint = self._fingerprints.get(path, b"")
        try:
            size = os.path.getsize(path)
        except OSError:
            return

        # Truncation/rotation guard (mirrors chat_monitor._check_rotation, minus
        # the `& ~1` alignment): a shrunk file OR a changed tail fingerprint means
        # the file was replaced/rewritten — reseed from 0.
        rotated = False
        check_failed = False
        if size < read_start:
            rotated = True
        if not rotated and fingerprint and read_start >= len(fingerprint) \
                and size >= read_start:
            try:
                with open(path, "rb") as f:
                    f.seek(read_start - len(fingerprint))
                    tail_sample = f.read(len(fingerprint))
            except OSError:
                tail_sample = b""
                check_failed = True
            if tail_sample and tail_sample != fingerprint:
                rotated = True
        if rotated:
            read_start = 0
            self._buffers[path] = ""
            self._fingerprints[path] = b""
            fingerprint = b""
            # Before the re-read, and on the set rather than a local: the
            # fingerprint is gone, so if that read fails the next pass cannot
            # see a rotation at all and resumes from the old position.
            self._caught_up.discard(path)

        if size <= read_start:
            self._set_position(path, read_start)
            if not check_failed:                     # a failed open is no look
                self._mark_caught_up(path)           # nothing left unread
            return

        try:
            with open(path, "rb") as f:
                f.seek(read_start)
                raw = f.read(size - read_start)
        except OSError:
            return
        if not raw:
            return

        # There IS new text — now the header is worth resolving (cached after the
        # first read; a deferred seed resolves here, lazily, exactly once).
        listener = self._listener_for(path)
        text = self._buffers.get(path, "") + raw.decode("utf-8", errors="replace")
        lines = text.split("\n")
        self._buffers[path] = lines.pop()            # trailing partial line
        # Incoming EWAR's sink for THIS read, decided once (spec 10.3): shut
        # unless the file was caught up before the read, which is why it costs
        # no per-line state. An UNSET callback stays the cheap gate: no sink, no
        # parse at all.
        #
        # `and listener` is NOT defensive noise: "" is one of this tailer's
        # four real listener states (see _listeners above) and ~48% of a
        # live Gamelogs folder predates the `Listener:` header line. The
        # consumer keys its per-character icon state on the name, so an
        # event named "" would smear ONE headerless file's EWAR across
        # every other headerless character's tile. A nameless event is one
        # the consumer cannot use, so it is dropped here instead.
        live_ok = bool(listener and path in self._caught_up)
        event_sink = self._on_event if (live_ok or not self._live_only_all) else None
        decloak_sink = self._on_decloak if (live_ok or not self._live_only_all) else None
        cyno_sink = self._on_cyno_active if (live_ok or not self._live_only_all) else None
        ewar_sink = self._on_ewar if live_ok else None
        dmg_out_sink = self._on_damage_out if live_ok else None
        miss_sink = self._on_miss if live_ok else None
        ewar_out_sink = self._on_ewar_out if live_ok else None
        for ln in lines:
            hit = parse_damage_in_detail(ln)
            if hit is not None:
                dmg, attacker, weapon, quality = hit
                # Learn a bracket-confirmed player BEFORE classifying, so the
                # memory is current for this line and every later one — on this
                # file and on every other tailed character's.
                confirmed = player_name_of(attacker)
                if confirmed is not None:
                    self._remember_player(confirmed)
                if event_sink is not None:
                    source = classify_damage_source(attacker, weapon,
                                                    self._known_players)
                    event_sink(DamageEvent(timestamp=_ts_of(ln),
                                           character_name=listener,
                                           amount=dmg, attacker=attacker,
                                           source=source,
                                           weapon=weapon, quality=quality))
            # Decloak notify (same pass; short-circuited inside parse_decloak_line
            # so it's ~free on the overwhelming majority of lines).
            if decloak_sink is not None:
                cause = parse_decloak_line(ln)
                if cause is not None:
                    decloak_sink(DecloakEvent(timestamp=_ts_of(ln),
                                              character_name=listener,
                                              cause=cause))
            # Cyno-is-burning ("Watch my ozone"); same pass, same deal — the
            # parser short-circuits on two cheap substrings, and no sink means
            # not even that runs. The event is NOT filtered to cyno generators
            # here: "is already active" is emitted for any module and the name
            # is the identification, so the consumer filters
            # (ozone_watch.is_generator_name).
            if cyno_sink is not None:
                ev = parse_cyno_active_line(ln, listener)
                if ev is not None:
                    cyno_sink(ev)
            # Incoming EWAR (the preview tiles' icon bar); same pass. The only
            # sink this read may shut (see `ewar_sink` above).
            #
            # `ewar_hit`, not `hit`: `hit` above is the damage tuple, and one
            # name carrying two types in one loop body is what a later edit
            # trips over.
            if ewar_sink is not None:
                ewar_hit = parse_ewar_line(ln)
                if ewar_hit is not None:
                    ewar_sink(EwarEvent(timestamp=_ts_of(ln),
                                        character_name=listener,
                                        hit=ewar_hit))
            if dmg_out_sink is not None:
                out_ev = parse_damage_out_line(ln, listener)
                if out_ev is not None:
                    dmg_out_sink(out_ev)
            if miss_sink is not None:
                miss_ev = parse_miss_line(ln, listener, self._known_players)
                if miss_ev is not None:
                    miss_sink(miss_ev)
            if ewar_out_sink is not None:
                out_ewar = parse_ewar_outgoing_line(ln)
                if out_ewar is not None:
                    ewar_out_sink(EwarOutgoingEvent(timestamp=_ts_of(ln),
                                                    character_name=listener,
                                                    hit=out_ewar))

        new_pos = read_start + len(raw)              # raw byte length; no *2
        self._set_position(path, new_pos)
        self._mark_caught_up(path)                   # the file is consumed
        # Record a tail fingerprint of what we just consumed (up to 64 bytes) so
        # a truncate-then-rewrite with unchanged size is still caught next poll.
        fp_len = min(64, len(raw))
        if fp_len > 0:
            self._fingerprints[path] = raw[-fp_len:]
        self._persisted_state[self._state_key(path)] = {
            "last_pos": new_pos,
            "last_updated": time.time(),
        }
        self._state_dirty = True

    # --- state persistence (mirrors chat_monitor) --------------------------

    @staticmethod
    def _state_key(filepath: str) -> str:
        return os.path.abspath(filepath)

    def _load_state(self) -> dict[str, dict]:
        try:
            with open(self._state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {}

    def _maybe_flush_state(self) -> None:
        if not self._state_dirty:
            return
        now = time.time()
        if (now - self._last_state_flush) <= 30.0:
            return
        self._save_state()
        self._last_state_flush = now
        self._state_dirty = False

    def _save_state(self) -> None:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self._state_path)) or ".",
                        exist_ok=True)
        except OSError:
            pass
        try:
            atomic_write_json(self._state_path, self._persisted_state,
                              indent=None, ensure_ascii=True)
        except Exception:
            log.exception("[preview] failed to persist gamelog monitor state to %s",
                          self._state_path)
