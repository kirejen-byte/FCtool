"""
Intelligence Fusion — Intel Channel Monitor & Parser
Parses EVE Online intel channel messages, extracts system names, hostile reports,
d-scan links, and fuses intel data for the web dashboard.
"""

import os
import re
import glob
import time
from dataclasses import dataclass
from datetime import datetime, date
from typing import Callable

import log_dir_index
from chat_monitor import ChatMessage, MAX_SESSION_SPAN_S
from app_log import get_logger

log = get_logger(__name__)

# ── Report Coalescing ────────────────────────────────────────────────────────
# Tracks recent reports by (reporter, channel) to merge rapid-fire posts.
# Key: (reporter, channel) → IntelReport
_coalesce_buffer: dict[tuple[str, str], "IntelReport"] = {}
_COALESCE_WINDOW_SECONDS = 60  # Merge messages within this window


# ── Constants ────────────────────────────────────────────────────────────────

# First-run seed for the user's tracked intel channels. Intentionally empty so a
# fresh install is group-neutral; the GUI/web layers let users add their own
# channels, and this set is imported elsewhere purely as that initial seed.
INTEL_CHANNELS: set[str] = set()

# EVE writes one UTF-16LE log per channel-session, named
#   "<ChannelName>_YYYYMMDD_HHMMSS[_<charid>].txt"
# The trailing "_<charid>" exists in newer clients and is absent in old ones.
# The channel name is the substring BEFORE this suffix and may itself contain
# spaces, dots, dashes, brackets, parentheses, '+', and '&'.
CHAT_LOG_SUFFIX_PATTERN = re.compile(r"_(\d{8})_(\d{6})(?:_\d+)?\.txt$")

# EVE chat-log header lines, e.g. "  Channel ID:      -84651075". The value is
# captured raw (string): player channels use a NEGATIVE integer, built-in
# channels a small positive one, and the token could in principle be a
# non-integer — so callers must NOT int()-parse it. The leading "﻿?" tolerates a
# stray BOM if the line is read without BOM-stripping; ``open(encoding="utf-16")``
# already consumes the BOM, but the optional match keeps this robust either way.
CHANNEL_ID_HEADER_PATTERN = re.compile(
    r"^﻿?\s*Channel ID:\s*(.+?)\s*$", re.MULTILINE
)
CHANNEL_NAME_HEADER_PATTERN = re.compile(
    r"^﻿?\s*Channel Name:\s*(.+?)\s*$", re.MULTILINE
)

# Regex for detecting d-scan URLs from the common public d-scan hosts.
DSCAN_URL_PATTERN = re.compile(
    r"(https?://(?:dscan\.info|dscan\.me|adashboard\.info)/\S+)",
    re.IGNORECASE,
)

# Regex for hostile count: "5+ reds", "10 hostiles", "3 neuts", etc.
# Matches numbers followed by an explicit hostile/count keyword.
COUNT_PATTERN = re.compile(
    r"(\d+)\+?\s*(?:reds?|hostiles?|neuts?|pilots?|in\s+local)", re.IGNORECASE
)

# Tier 1: explicit plus-sign count forms — "+5", "5+" — unambiguous in EVE intel.
# Boundary on the non-'+' side prevents matches inside tokens like "1DQ1-A".
# The right side of "+5" deliberately allows a trailing letter (e.g. "+5s jita")
# since the plus already disambiguates; same for the left of "5+".
EXPLICIT_PLUS_COUNT_PATTERN = re.compile(
    r"(?<![A-Za-z\-\d])\+(\d+)(?![\-\d])"    # +5, +5s, +30 jita
    r"|"
    r"(?<![A-Za-z\-\d])(\d+)\+(?![A-Za-z\-\d])"  # 5+, 30+
)

# Tier 2: bare integer. Kept for callers that want the raw regex, but the parser
# gates its use with HOSTILE_CONTEXT_PATTERN so bare digits only count when the
# message has a hostile-context keyword (avoids matching clock times, ticket
# numbers, ISK amounts, etc.).
BARE_COUNT_PATTERN = re.compile(
    r"(?<![A-Za-z\-\d:#/])(\d+)(?![A-Za-z\-\d:])", re.IGNORECASE
)

# Hostile-context keywords that license a bare digit as a pilot count.
# Case-insensitive word-boundary match anywhere in the normalized message.
HOSTILE_CONTEXT_PATTERN = re.compile(
    r"\b(?:hostiles?|reds?|neuts?|enem(?:y|ies)|clr|pilots?|dudes?|guys?|gang)\b",
    re.IGNORECASE,
)

# How close (in characters, either side) a hostile-context keyword must be to
# a bare-digit candidate for that digit to be accepted as a pilot count.
# Tuned so the keyword and digit stay in the same clause: small enough to
# reject "the reds left, 5 jumps to go" but wide enough to accept
# "gang of 8" and short adjacency phrases like "clr 5".
BARE_COUNT_PROXIMITY = 10

# Regex for clear reports (MAP-4/AX8: "nv"/"nvi" mean no visual; negated clear is not clear)
CLEAR_PATTERN = re.compile(r"\bclr\b|\bclear\b", re.IGNORECASE)
_NEGATED_CLEAR_RE = re.compile(
    r"\b(?:not|no\s+longer|isn['\u2019\u2018]?t|ain['\u2019\u2018]?t)\s+(?:\w+\s+)?(?:clr|clear)\b",
    re.IGNORECASE,
)
_URL_STRIP_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_QUESTION_CLEAR_RE = re.compile(r"\b(?:clr|clear)\s*\?", re.IGNORECASE)


def is_clear_text(text: str) -> bool:
    """True iff *text* states an un-negated, non-question all-clear ('clear'/'clr')."""
    if not text:
        return False
    cleaned = _URL_STRIP_RE.sub("", text).strip()
    if not cleaned:
        return False
    if cleaned.rstrip("! ").endswith("?"):
        return False
    if _QUESTION_CLEAR_RE.search(cleaned):
        return False
    if _NEGATED_CLEAR_RE.search(cleaned):
        return False
    return bool(CLEAR_PATTERN.search(cleaned))

# Regex for gate camp / bubble mentions
CAMP_PATTERN = re.compile(r"\bcamp\b|\bbubble[ds]?\b|\bgate\s*camp", re.IGNORECASE)

# Regex for spike
SPIKE_PATTERN = re.compile(r"\bspike\b", re.IGNORECASE)

# Regex for cyno mentions (cyno / cynosural)
CYNO_PATTERN = re.compile(r"\bcyno(?:sural)?\b", re.I)


# ── Data Model ───────────────────────────────────────────────────────────────

@dataclass
class IntelReport:
    timestamp: datetime
    channel: str
    reporter: str
    system_name: str  # Extracted system name, or "" if not identified
    system_id: int | None = None
    region_name: str = ""
    report_type: str = "hostile"  # hostile, clear, dscan, info
    raw_message: str = ""
    pilot_count: int | None = None
    dscan_url: str = ""
    dscan_ships: dict[str, int] | None = None
    dscan_total: int = 0
    dscan_summary: str = ""  # Short summary: "15 ships, 8 Retributions"
    route_from_staging: str = ""
    has_camp: bool = False
    has_spike: bool = False
    has_cyno_beacon: bool = False
    characters: list[dict] | None = None  # [{name, id, corp, alliance}]

    def serialize(self) -> dict:
        return {
            "type": "intel",
            "timestamp": self.timestamp.isoformat() if self.timestamp else "",
            "channel": self.channel,
            "reporter": self.reporter,
            "system_name": self.system_name,
            "system_id": self.system_id,
            "region_name": self.region_name,
            "report_type": self.report_type,
            "raw_message": self.raw_message,
            "pilot_count": self.pilot_count,
            "dscan_url": self.dscan_url,
            "dscan_ships": self.dscan_ships,
            "dscan_total": self.dscan_total,
            "dscan_summary": self.dscan_summary,
            "route_from_staging": self.route_from_staging,
            "has_camp": self.has_camp,
            "has_spike": self.has_spike,
            "has_cyno_beacon": self.has_cyno_beacon,
            "characters": self.characters,
            "dotlan_url": f"https://evemaps.dotlan.net/system/{self.system_name.replace(' ', '_')}" if self.system_name else "",
        }


@dataclass
class Resolution:
    name: str
    character_id: int | None
    corporation_id: int | None
    corporation: str
    alliance_id: int | None
    alliance: str
    standing: str  # 'friendly' | 'hostile' | 'neutral' | 'unknown'


def coalesce_report(report: "IntelReport") -> tuple["IntelReport", bool]:
    """
    Merge rapid-fire posts from the same reporter into a single report.

    Returns (report, is_new):
      - is_new=True  → this is a fresh report, display it
      - is_new=False → this was merged into an existing report, push an update
    """
    key = (report.reporter, report.channel)
    now = report.timestamp

    # Check if there's a recent report from the same person
    existing = _coalesce_buffer.get(key)
    if existing and (now - existing.timestamp).total_seconds() <= _COALESCE_WINDOW_SECONDS:
        # Merge into existing report
        existing.raw_message += "  //  " + report.raw_message
        # Upgrade fields if the new report has better data
        if report.system_name and not existing.system_name:
            existing.system_name = report.system_name
            existing.system_id = report.system_id
        if report.pilot_count and (not existing.pilot_count or report.pilot_count > existing.pilot_count):
            existing.pilot_count = report.pilot_count
        if report.dscan_url and not existing.dscan_url:
            existing.dscan_url = report.dscan_url
        if report.has_camp:
            existing.has_camp = True
        if report.has_spike:
            existing.has_spike = True
        if report.report_type == "dscan" and existing.report_type != "dscan":
            existing.report_type = "dscan"
        if report.characters:
            existing.characters = (existing.characters or []) + report.characters
        return existing, False

    # New report — store it
    _coalesce_buffer[key] = report

    # Clean up old entries
    cutoff = now
    for k in list(_coalesce_buffer):
        if (cutoff - _coalesce_buffer[k].timestamp).total_seconds() > _COALESCE_WINDOW_SECONDS * 3:
            del _coalesce_buffer[k]

    return report, True


def make_dscan_summary(ships: dict[str, int], total: int) -> str:
    """Create a short summary like '15 ships, 8 Retributions'."""
    if not ships or total == 0:
        return ""
    top_name, top_count = max(ships.items(), key=lambda x: x[1])
    return f"{total} ships, {top_count} {top_name}"


# ── Message Parsing ──────────────────────────────────────────────────────────

def parse_intel_message(
    msg: ChatMessage,
    resolve_system: Callable[[str], int | None],
) -> IntelReport | None:
    """
    Parse an intel channel message into an IntelReport.

    Args:
        msg: ChatMessage from the chat log monitor
        resolve_system: Function that takes a system name and returns its ID or None
                       (typically jump_range.search_system)

    Returns:
        IntelReport or None if the message can't be parsed as intel
    """
    text = msg.message.strip()
    if not text:
        return None

    # Skip very short messages that are just punctuation or emotes
    if len(text) <= 1:
        return None

    # Per-message resolver memo: _extract_system_name and _strip_system_refs
    # each probe overlapping tokens, so the same token can be resolved several
    # times within one message. Cache token->result (including None) for the
    # lifetime of this call so each distinct token hits the injected resolver
    # at most once. No cross-message state lives here — jump_range's own
    # positive/negative caches handle persistence across messages.
    _resolve_memo: dict[str, int | None] = {}

    def resolve(token: str) -> int | None:
        if token not in _resolve_memo:
            _resolve_memo[token] = resolve_system(token)
        return _resolve_memo[token]

    report = IntelReport(
        timestamp=msg.timestamp,
        channel=msg.channel,
        reporter=msg.sender,
        system_name="",
        raw_message=text,
    )

    # Extract dscan URL if present
    dscan_match = DSCAN_URL_PATTERN.search(text)
    if dscan_match:
        report.dscan_url = dscan_match.group(1)
        # Remove the URL from text for further parsing
        text = text[:dscan_match.start()] + text[dscan_match.end():]
        text = text.strip()

    # Detect camp/bubble mentions
    if CAMP_PATTERN.search(text):
        report.has_camp = True

    # Detect spike mentions
    if SPIKE_PATTERN.search(text):
        report.has_spike = True

    # Try to extract system name from the beginning of the message
    # EVE system names: letters, numbers, dashes (e.g., "C-N4OD", "1DQ1-A", "NOL-M9")
    # Also multi-word names like "Korasen" or "Old Man Star"
    system_name, remaining = _extract_system_name(text, resolve)
    # MAP-6: if line start has no system, fall back to a unique system mentioned anywhere.
    if not system_name:
        unique_sys: dict[int, str] = {}
        try:
            import intel_stream as _is
            spans = _is.annotate(text)
        except Exception:
            spans = []
        for sp in spans:
            if getattr(sp, "kind", None) == "system":
                tok = str(getattr(sp, "value", "") or "").strip("*!?.,;:")
                sid = (getattr(sp, "payload", None) or {}).get("system_id")
                if not sid and tok:
                    sid = resolve(tok)
                if sid and tok:
                    unique_sys[int(sid)] = tok
        if not unique_sys:
            wh_hits: dict[str, str] = {}
            for raw_tok in text.split():
                tok = raw_tok.strip("*!?.,;:")
                if not tok:
                    continue
                sid = resolve(tok)
                if sid:
                    unique_sys[int(sid)] = tok
                elif _WORMHOLE_J_RE.match(tok):
                    wh_hits[tok.upper()] = tok.upper()
            if not unique_sys and len(wh_hits) == 1:
                only_wh = next(iter(wh_hits.values()))
                system_name = only_wh
                remaining = re.sub(re.escape(only_wh), " ", text, count=1, flags=re.IGNORECASE).strip()
        if len(unique_sys) == 1:
            only_sid, only_name = next(iter(unique_sys.items()))
            system_name = only_name
            remaining = re.sub(re.escape(only_name), " ", text, count=1, flags=re.IGNORECASE).strip()

    if system_name:
        report.system_name = system_name
        report.system_id = resolve(system_name)

        # Classify the remaining text
        remaining = remaining.strip()

        if is_clear_text(remaining):
            report.report_type = "clear"
        elif report.dscan_url:
            report.report_type = "dscan"
        else:
            report.report_type = "hostile"

        # Extract pilot count using a three-tier approach:
        #   1. Keyword-adjacent count (COUNT_PATTERN)  — "5 hostiles", "3 neuts"
        #   2. Explicit plus-sign form (EXPLICIT_PLUS)  — "+5", "5+"
        #   3. Bare integer, ONLY if a hostile-context keyword
        #      (HOSTILE_CONTEXT_PATTERN) is *within BARE_COUNT_PROXIMITY
        #      characters* of the digit on either side. A whole-message
        #      gate is too loose — e.g. "the reds left, 5 jumps to go"
        #      would otherwise produce pilot_count=5. Proximity keeps the
        #      digit and the licensing keyword in the same clause.
        # Strip system-name-like tokens first (e.g. "in XY-503") so their
        # digits aren't mistaken for pilot counts.
        cleaned = _strip_system_refs(remaining, resolve)

        count_match = COUNT_PATTERN.search(remaining)
        if count_match:
            report.pilot_count = int(count_match.group(1))
        else:
            plus_match = EXPLICIT_PLUS_COUNT_PATTERN.search(cleaned)
            if plus_match:
                val = int(plus_match.group(1) or plus_match.group(2))
                if val >= 1:
                    report.pilot_count = val
            else:
                # Proximity-gated bare-digit tier: accept the first bare
                # digit whose surrounding window contains a hostile keyword.
                for bare_match in BARE_COUNT_PATTERN.finditer(cleaned):
                    window_start = max(0, bare_match.start() - BARE_COUNT_PROXIMITY)
                    window_end = bare_match.end() + BARE_COUNT_PROXIMITY
                    window = cleaned[window_start:window_end]
                    if HOSTILE_CONTEXT_PATTERN.search(window):
                        val = int(bare_match.group(1))
                        if val >= 1:
                            report.pilot_count = val
                            break

    elif report.dscan_url:
        # Has dscan link but no system name identified
        report.report_type = "dscan"
    else:
        # No system name found — treat as general info
        report.report_type = "info"

    return report


_WORMHOLE_J_RE = re.compile(r"^J\d{6}$", re.IGNORECASE)


def _extract_system_name(
    text: str,
    resolve_system: Callable[[str], int | None],
) -> tuple[str, str]:
    """
    Try to extract an EVE system name from the start of a message.
    Returns (system_name, remaining_text) or ("", original_text).
    """
    # Split on whitespace, try matching progressively fewer tokens
    tokens = text.split()
    if not tokens:
        return "", text

    # Try up to 3 tokens (handles names like "Old Man Star")
    max_tokens = min(3, len(tokens))
    for n in range(max_tokens, 0, -1):
        candidate = " ".join(tokens[:n])
        # Clean common prefixes/suffixes from system names in intel
        candidate_clean = candidate.strip("*!?.,;:")
        if not candidate_clean:
            continue

        system_id = resolve_system(candidate_clean)
        if system_id:
            remaining = " ".join(tokens[n:])
            return candidate_clean, remaining
        if n == 1 and _WORMHOLE_J_RE.match(candidate_clean):
            remaining = " ".join(tokens[n:])
            return candidate_clean.upper(), remaining

    return "", text


def _strip_system_refs(
    text: str,
    resolve_system: Callable[[str], int | None],
) -> str:
    """
    Remove system-name-like tokens from text so their numbers aren't
    mistaken for pilot counts.  E.g. "+30 in XY-503" → "+30 in "
    """
    tokens = text.split()
    result = []
    i = 0
    while i < len(tokens):
        token = tokens[i].strip("*!?.,;:")
        if token and (resolve_system(token) or _WORMHOLE_J_RE.match(token)):
            i += 1  # skip this token — it's a system name
            continue
        result.append(tokens[i])
        i += 1
    return " ".join(result)


# ── Channel Scanning ─────────────────────────────────────────────────────────

def scan_available_channels(
    logs_path: str,
    tracked_character: str | None = None,
    channels=None,
) -> list[dict]:
    """
    Scan chat log directory to find which intel channels are currently active.

    Args:
        logs_path: Directory containing EVE chat logs.
        tracked_character: If set, only count log files whose "Listener:" header
            (matched here against the first 2KB of the file) contains this name.
        channels: Iterable of channel names to check. Defaults to INTEL_CHANNELS
            when None, preserving the original behavior for existing callers.

    Returns list of dicts: {name, active, file_path}
    A channel is "active" if it has a log file modified today.
    """
    if channels is None:
        channels = INTEL_CHANNELS

    results = []
    today = date.today()
    ordered = sorted(channels)

    # PERFORMANCE, load-bearing: ONE pass over the shared log_dir_index
    # snapshot (lower-cased names and mtimes precomputed, shared with the chat
    # monitors and discover_channels), never a glob + per-channel basename/
    # lower + per-file getmtime — that was O(channels x files) on a 57k-file
    # Chatlogs folder at startup. Prefixes match case-INSENSITIVELY, so
    # case-sensitive filesystems (Linux) behave like Windows.
    buckets = {cn: [] for cn in {c.lower() for c in ordered}}
    prefixes = tuple(buckets)
    for e in log_dir_index.snapshot(logs_path).entries:
        lname = e.lname
        # One C-level test against every prefix first: almost no file of a
        # 57k-file folder belongs to a scanned channel. The inner loop stays,
        # because prefixes can overlap ("Delve" and "Delve Intel").
        if not lname.startswith(prefixes):
            continue
        for cn_lower in prefixes:
            if lname.startswith(cn_lower):
                buckets[cn_lower].append(e)

    want = tracked_character.lower() if tracked_character else None
    now_wall = time.time()
    for channel_name in ordered:
        matching = _refresh_lagging_mtimes(buckets[channel_name.lower()],
                                           today, now_wall)
        if want is None:
            active, latest_file = _scan_bucket(matching, today)
        else:
            active, latest_file = _scan_bucket_listener(matching, today, want)
        results.append({
            "name": channel_name,
            "active": active,
            "file_path": latest_file,
        })

    return results


def _refresh_lagging_mtimes(matching, today, now_wall):
    """``matching`` with a FRESH mtime for every entry the directory listing
    may be lagging on.

    NTFS updates a directory entry's timestamps lazily for a file that is held
    open, and EVE holds a chat log open for its whole session - so after local
    midnight a live log can still LIST with yesterday's mtime and its channel
    would read inactive (``gamelog_monitor`` documents the same lag). Only an
    entry whose listed date is not today but whose listed mtime is within
    ``chat_monitor.MAX_SESSION_SPAN_S`` (no session survives a downtime, so an
    older listing cannot hide a live file) is re-stat'ed; that is at most a
    day of sessions per channel, never the folder. A failed stat keeps the
    listed value."""
    out = None
    for i, e in enumerate(matching):
        age = now_wall - e.mtime
        if not 0.0 <= age < MAX_SESSION_SPAN_S:
            continue
        try:
            if date.fromtimestamp(e.mtime) == today:
                continue
            fresh = os.stat(e.path).st_mtime
        except (OSError, OverflowError, ValueError):
            continue
        if fresh != e.mtime:
            if out is None:
                out = list(matching)
            out[i] = e._replace(mtime=fresh)
    return matching if out is None else out


def _scan_bucket(matching, today):
    """(active, latest path) over ``matching`` in enumeration order: active =
    ANY file modified today; latest = the FIRST file holding the strictly
    greatest mtime above 0. A file whose local date cannot be computed
    (OSError) counts for neither."""
    active = False
    latest_file = None
    latest_mtime = 0
    for e in matching:
        try:
            mod_date = date.fromtimestamp(e.mtime)
        except OSError:
            continue
        if mod_date == today:
            active = True
        if e.mtime > latest_mtime:
            latest_mtime = e.mtime
            latest_file = e.path
    return active, latest_file


def _scan_bucket_listener(matching, today, want):
    """:func:`_scan_bucket` restricted to files whose 2 KB header contains
    ``want`` (lower-cased), reading as FEW headers as the answer needs.

    Files are visited newest-first (a stable sort, so equal mtimes keep
    enumeration order and the tie-break matches :func:`_scan_bucket`). A
    header is read only while it can still change the result: before the
    latest match is found (any positive-mtime file may be it), or — while
    nothing matched is "today" yet — for a file dated today. ``active`` and
    ``latest`` are decided independently because a FUTURE-dated mtime can make
    the newest match differ from the one modified today."""
    active = False
    latest_file = None
    for e in sorted(matching, key=_entry_mtime, reverse=True):
        if latest_file is not None and active:
            break
        try:
            mod_date = date.fromtimestamp(e.mtime)
        except OSError:
            continue
        is_today = mod_date == today
        if not ((latest_file is None and e.mtime > 0)
                or (not active and is_today)):
            continue
        try:
            with open(e.path, "r", encoding="utf-16-le", errors="replace") as f:
                header = f.read(2048)
        except OSError:
            continue
        if want not in header.lower():
            continue
        if is_today:
            active = True
        if latest_file is None and e.mtime > 0:
            latest_file = e.path
    return active, latest_file


def _entry_mtime(e):
    return e.mtime


def discover_channels(
    logs_path: str,
    tracked_character: str | None = None,
    max_age_days: int | None = 30,
) -> list[dict]:
    """
    Discover every chat channel that has a log file in ``logs_path``, derived
    purely from the on-disk filenames.

    Unlike :func:`scan_available_channels`, this does not start from a fixed set
    of channel names — it returns ALL channels found on disk so a UI layer can
    filter as it sees fit. This helper is intentionally decision-neutral: no
    intel-name filtering, no noise filtering beyond the ``max_age_days`` bound.

    Channel-name derivation:
        EVE log files are named "<ChannelName>_YYYYMMDD_HHMMSS[_<charid>].txt".
        The channel name is the substring BEFORE the trailing timestamp/charid
        suffix (see ``CHAT_LOG_SUFFIX_PATTERN``). The "_<charid>" segment is
        optional (present in newer clients, absent in old ones), and channel
        names may legitimately contain spaces, '.', '-', '[', ']', '(', ')',
        '+', and '&'. Files whose names do not match the pattern are skipped,
        making this robust against unrelated files in the directory.

    Multiple sessions/charids of the same channel collapse into ONE entry,
    keyed by the derived channel name. The entry reports the newest matching
    file.

    Args:
        logs_path: Directory containing EVE chat logs. A missing, empty, or
            non-directory path yields an empty list.
        tracked_character: If provided, narrows results to channels whose newest
            log file lists this character in its "Listener:" header. To stay
            efficient, the header is read lazily for at most ONE file per
            distinct channel (the newest), rather than for every session file
            across years of history. Matching is case-insensitive substring,
            mirroring :func:`scan_available_channels`.
        max_age_days: Exclude channels whose newest matching file is older than
            this many days (bounds noise from years of accumulated logs). Pass
            ``None`` to include channels of any age.

    Returns:
        A list of dicts sorted by name (case-insensitive), each shaped::

            {
                "name": str,            # derived channel name
                "active": bool,         # newest file modified within the last day (today)
                "last_modified": float, # epoch seconds of the newest matching file
                "file_path": str,       # absolute path of the newest matching file
            }
    """
    if not logs_path or not os.path.isdir(logs_path):
        return []

    today = date.today()

    # Aggregate newest file per distinct channel name.
    # name -> {"name": str, "last_modified": float, "file_path": str}
    newest: dict[str, dict] = {}

    # PERFORMANCE, load-bearing: read every mtime from the shared
    # log_dir_index snapshot (one os.scandir listing, DirEntry stat data),
    # never os.path.getmtime(). Windows fills a DirEntry's stat data straight
    # from the directory enumeration, so it costs no extra syscall, whereas
    # os.path.getmtime() is one stat per file. On the owner's real Chatlogs
    # folder (52,793 files, one OneDrive-backed directory) that difference is
    # 16.5s vs 0.24s — a 70x speedup for byte-identical output. This function
    # is called from the startup channel scan and from the MOTD palette's
    # channel search, so the slow form was a multi-second stall; do not
    # "simplify" it back. The snapshot also serves the intel scans and the
    # chat monitors, so startup lists the folder once. It INCLUDES names
    # starting with "." (the owner's folder holds such a channel), which
    # discovery has always listed. Each entry's "path" is exactly
    # os.path.join(logs_path, name), so "file_path" is spelled as it always
    # was. A listing that fails (ok=False) finds nothing, as before.
    snap = log_dir_index.snapshot(logs_path)
    if not snap.ok:
        return []
    for entry in snap.entries:
        filename = entry.name
        match = CHAT_LOG_SUFFIX_PATTERN.search(filename)
        if not match:
            continue  # not an EVE chat log filename — skip junk

        channel_name = filename[: match.start()]
        if not channel_name:
            continue  # defensive: no name before the suffix

        mtime = entry.mtime
        prev = newest.get(channel_name)
        if prev is None or mtime > prev["last_modified"]:
            newest[channel_name] = {
                "name": channel_name,
                "last_modified": mtime,
                "file_path": entry.path,
            }

    results = []
    # Age bound: drop channels whose newest file is too old (the rule lives
    # in filter_channels_by_age so callers deriving a window agree with it).
    for info in filter_channels_by_age(list(newest.values()), max_age_days,
                                       today):
        mtime = info["last_modified"]

        # Optional character narrowing: read the Listener header of only the
        # newest file for this channel (one header read per distinct channel).
        if tracked_character:
            try:
                with open(info["file_path"], "r", encoding="utf-16-le",
                          errors="replace") as f:
                    header = f.read(2048)
            except OSError:
                continue
            if tracked_character.lower() not in header.lower():
                continue

        active = date.fromtimestamp(mtime) == today

        results.append({
            "name": info["name"],
            "active": active,
            "last_modified": mtime,
            "file_path": info["file_path"],
        })

    results.sort(key=lambda d: d["name"].lower())
    return results


def filter_channels_by_age(
    found: list[dict],
    max_age_days: int | None,
    today: date | None = None,
) -> list[dict]:
    """Keep the entries of ``found`` (dicts carrying ``"last_modified"`` epoch
    seconds, e.g. :func:`discover_channels` results) whose newest file is at
    most ``max_age_days`` days old — EXACTLY :func:`discover_channels`' age
    rule: an entry is dropped when
    ``(today - date.fromtimestamp(last_modified)).days > max_age_days``
    (local calendar days; a future-dated mtime is never dropped).
    ``max_age_days=None`` keeps everything. ``today`` defaults to
    ``date.today()``. Returns a new list in the input order; the dicts are the
    input's own (not copied)."""
    if max_age_days is None:
        return list(found)
    if today is None:
        today = date.today()
    return [d for d in found
            if (today - date.fromtimestamp(d["last_modified"])).days
            <= max_age_days]


def read_channel_id(logs_path: str, channel_name: str) -> str | None:
    """Read a channel's numeric ID from the header of its newest log file.

    EVE chat logs begin (after a UTF-16 BOM) with a header block that, for a
    PLAYER channel, carries ``Channel ID:  -84651075`` (a NEGATIVE integer) and
    ``Channel Name:  <name>``. This finds the candidate ``.txt`` logs for
    ``channel_name`` using the SAME case-insensitive filename-prefix matching as
    :func:`scan_available_channels`/:func:`discover_channels`, then — among those
    whose header ``Channel Name:`` equals ``channel_name`` (case-insensitive,
    stripped) — reads the NEWEST by mtime and returns its raw ``Channel ID``.

    The id is returned as a STRING with any leading minus preserved and is NOT
    int()-parsed: it is treated as an opaque token (it could be a hex/UUID form
    in some clients), and the caller decides how to interpret it.

    Args:
        logs_path: Directory containing EVE chat logs.
        channel_name: The channel's display name (matched case-insensitively).

    Returns:
        The raw ``Channel ID`` value as a string, or ``None`` if no candidate
        log, no name-matching header, or no id could be read (including on any
        I/O or decode error).
    """
    if not logs_path or not channel_name or not os.path.isdir(logs_path):
        return None

    cn_lower = channel_name.lower()
    want_name = channel_name.strip().lower()

    # Same case-insensitive filename-prefix match used elsewhere in this module,
    # over the shared log_dir_index listing (no glob + stat per file on every
    # MOTD channel-link miss; dot-names included, as discovery lists them).
    snap = log_dir_index.snapshot(logs_path)
    if not snap.ok:
        return None
    candidates = [e for e in snap.entries if e.lname.startswith(cn_lower)]

    # Sort newest-first so the first header whose Channel Name matches wins.
    candidates.sort(key=lambda e: e.mtime, reverse=True)
    candidates = [e.path for e in candidates]

    # Bound the header reads: a real channel's newest session file matches on the
    # first read, so reading more than a handful means the name never matches
    # (e.g. a partial/renamed channel). Cap the work so a folder with years of
    # logs can't turn this into a multi-second scan.
    reads = 0
    for filepath in candidates:
        if reads >= 60:
            break
        try:
            # encoding="utf-16" consumes the BOM EVE writes at the top of the file.
            with open(filepath, encoding="utf-16") as f:
                header = f.read(2048)
            reads += 1
        except (OSError, UnicodeError, ValueError):
            continue

        name_match = CHANNEL_NAME_HEADER_PATTERN.search(header)
        if not name_match:
            continue
        if name_match.group(1).strip().lower() != want_name:
            continue

        id_match = CHANNEL_ID_HEADER_PATTERN.search(header)
        if not id_match:
            # Newest name-matching file has no id — treat as not found rather
            # than falling back to an older session that might be a different
            # channel that merely shares this filename prefix.
            return None
        return id_match.group(1).strip()

    return None


# ── D-Scan Parsing ───────────────────────────────────────────────────────────

# Capital ship names for dscan classification. A LITERAL on purpose (no catalog
# I/O at import), but it must be exactly the catalog names of the
# ship_classes capital sets — DREADNOUGHTS (incl. Lancers), CARRIERS,
# COMMAND_CARRIERS, FAX, SUPERCARRIERS, TITANS, CAPITAL_INDUSTRIALS — which
# tests/test_capital_classes.py asserts through the bundled fit_types.json.
# Matching is an exact, case-sensitive whole-cell compare.
CAPITAL_SHIP_NAMES = {
    # Dreadnoughts
    "Revelation", "Naglfar", "Moros", "Phoenix",
    "Chemosh", "Caiman", "Zirnitra", "Vehement", "Sarathiel",
    "Revelation Navy Issue", "Moros Navy Issue", "Phoenix Navy Issue",
    "Naglfar Fleet Issue",
    # Lancer Dreadnoughts (count as dreads)
    "Hubris", "Bane", "Karura", "Valravn",
    # Carriers
    "Archon", "Thanatos", "Nidhoggur", "Chimera",
    # Command Carriers
    "Salvation", "Simurgh", "Gaia", "Ymir",
    # FAX
    "Apostle", "Ninazu", "Lif", "Minokawa", "Dagon", "Loggerhead",
    # Supercarriers
    "Aeon", "Nyx", "Hel", "Wyvern", "Vendetta", "Revenant",
    # Titans
    "Avatar", "Erebus", "Ragnarok", "Leviathan", "Molok", "Komodo",
    "Azariel", "Vanquisher",
    # Rorqual
    "Rorqual",
}


# Regex for extracting ship rows from Alliance Auth intel tool HTML tables
# Matches: <td>ShipName</td> ... <td>Count</td> patterns in table rows
# The middle cells are matched with a TEMPERED dot, (?:(?!</t[dr]>|<tr\b).)*,
# so one cell can never run past its own </td>, the row's </tr>, or the next
# row's <tr (a row that never closes). The lazy `.*?` it replaces could: on
# rows with no numeric last cell it backtracked across every later cell and
# row (x8.5 per extra row -- an 8-row, 528-character page did not finish in
# 20 s), and a row whose count was not a number borrowed the NEXT row's count.
# Each alternative is pinned by a test; a cell may still hold any other markup.
_HTML_TABLE_ROW = re.compile(
    r"<tr[^>]*>\s*<td[^>]*>(?:<[^>]+>)*\s*([^<]+?)\s*(?:</[^>]+>)*</td>"
    r"(?:\s*<td[^>]*>(?:(?!</t[dr]>|<tr\b).)*</td>)*?"
    r"\s*<td[^>]*>\s*(\d+)\s*</td>\s*</tr>",
    re.IGNORECASE | re.DOTALL,
)

# Detect whether text is HTML
_IS_HTML = re.compile(r"<\s*(?:html|head|body|table|div)\b", re.IGNORECASE)


def _dscan_count(text: str) -> "int | None":
    """A d-scan count cell as an int, or None when it is not a number.

    The cell is third-party page content. ``str.isdigit()`` cannot gate
    ``int()``: it is True for digit-LIKE characters ``int()`` refuses
    (superscript two, circled digits). ``isdecimal()`` is exactly the set
    ``int()`` accepts. More than 9 digits is not a ship count either: the
    bound keeps ``int()`` inside its parsing limit (4,300 digits) AND keeps
    the summed total printable -- two 4,300-digit counts add up to a total
    ``make_dscan_summary`` could not format. A cell that is not a count is
    skipped like any other non-number row."""
    if not text.isdecimal() or len(text) > 9:
        return None
    return int(text)


def parse_dscan_text(text: str) -> dict:
    """
    Parse d-scan output from various formats:
    - Raw EVE d-scan paste (tab-separated)
    - dscan.info summary pages
    - Alliance Auth intel tool HTML (e.g. an Alliance-Auth /intel/scan/ page)

    Returns: {ships: {name: count}, total: int, capital_count: int}
    """
    # If it looks like HTML, try dscan.info <ul id="ships"> first, then Alliance Auth tables.
    if _IS_HTML.search(text[:500]):
        if re.search(r'id=["\']?ships["\']?', text, re.IGNORECASE):
            try:
                import dscan_links
                page = dscan_links.parse_dscan_info_html(text)
                if page is not None and page.kind == "dscan" and isinstance(page.dscan, dict):
                    ships_map: dict[str, int] = {}
                    total = 0
                    cap_cnt = 0
                    for entry in page.dscan.get("ships") or ():
                        nm = str(entry.get("ship") or "").strip()
                        cnt = int(entry.get("count", 0) or 0)
                        if nm and cnt > 0:
                            ships_map[nm] = ships_map.get(nm, 0) + cnt
                            total += cnt
                            if nm in CAPITAL_SHIP_NAMES:
                                cap_cnt += cnt
                    return {"ships": ships_map, "total": total, "capital_count": cap_cnt}
            except Exception:
                pass
        return _parse_dscan_html(text)

    ships: dict[str, int] = {}
    total = 0
    capital_count = 0

    for line in text.strip().split("\n"):
        line = line.strip()
        if not line:
            continue

        # Try tab-separated format (raw dscan paste)
        parts = line.split("\t")
        if len(parts) >= 2:
            ship_name = parts[1].strip()
            # Count each line as 1 ship
            ships[ship_name] = ships.get(ship_name, 0) + 1
            total += 1
            if ship_name in CAPITAL_SHIP_NAMES:
                capital_count += 1
            continue

        # Try "Ship Name    Count" format (dscan.info summary)
        match = re.match(r"^(.+?)\s{2,}(\d+)$", line)
        if match:
            ship_name = match.group(1).strip()
            count = _dscan_count(match.group(2))
            if count is None:
                continue
            ships[ship_name] = ships.get(ship_name, 0) + count
            total += count
            if ship_name in CAPITAL_SHIP_NAMES:
                capital_count += count

    return {
        "ships": ships,
        "total": total,
        "capital_count": capital_count,
    }


def _parse_dscan_html(html: str) -> dict:
    """
    Parse d-scan data from Alliance Auth intel tool HTML pages
    (e.g. an Alliance-Auth /intel/scan/ page).

    The page has tables with "Ship Class" / "Count" columns.
    The first table under "All Ships" contains the aggregate data.
    """
    ships: dict[str, int] = {}
    total = 0
    capital_count = 0

    # Find the "All Ships" section — it's the first table after that heading
    # The HTML structure: <h3>All Ships (N)</h3> ... <table>...</table>
    all_ships_marker = re.search(
        r"All Ships\s*\(?(\d+)\)?", html, re.IGNORECASE
    )
    if all_ships_marker:
        # Search for the first table after the marker
        search_start = all_ships_marker.end()
        table_match = re.search(
            r"<table\b[^>]*>(.*?)</table>",
            html[search_start:search_start + 10000],
            re.IGNORECASE | re.DOTALL,
        )
        if table_match:
            table_html = table_match.group(1)
            # Extract rows: <td>ShipName</td><td>Count</td>
            # The actual structure has images and sorting controls inside tds,
            # so we strip tags from the ship name cell
            for row_match in re.finditer(
                r"<tr[^>]*>(.*?)</tr>", table_html, re.DOTALL | re.IGNORECASE
            ):
                row = row_match.group(1)
                cells = re.findall(
                    r"<td[^>]*>(.*?)</td>", row, re.DOTALL | re.IGNORECASE
                )
                if len(cells) >= 2:
                    # Strip HTML tags from ship name
                    name = re.sub(r"<[^>]+>", "", cells[0]).strip()
                    count_text = re.sub(r"<[^>]+>", "", cells[-1]).strip()
                    count = _dscan_count(count_text)
                    if name and count is not None:
                        ships[name] = ships.get(name, 0) + count
                        total += count
                        if name in CAPITAL_SHIP_NAMES:
                            capital_count += count
            if ships:
                return {
                    "ships": ships,
                    "total": total,
                    "capital_count": capital_count,
                }

    # Fallback: try to find ANY table rows with name/count pattern
    for row_match in _HTML_TABLE_ROW.finditer(html):
        name = re.sub(r"<[^>]+>", "", row_match.group(1)).strip()
        count_text = row_match.group(2).strip()
        count = _dscan_count(count_text)
        if name and count is not None and not name.startswith("Ship"):
            ships[name] = ships.get(name, 0) + count
            total += count
            if name in CAPITAL_SHIP_NAMES:
                capital_count += count

    return {"ships": ships, "total": total, "capital_count": capital_count}


# ── Character Resolution ─────────────────────────────────────────────────────

from esi_constants import ESI_BASE, ESI_HEADERS

# ── Standings cache ───────────────────────────────────────────────────────────
# Entity IDs (characters, corps, alliances) split by contact standing:
#   _standings_whitelist — positive standing (friendly)
#   _standings_hostile   — negative standing (hostile)
# An entity in NEITHER set is "neutral" (resolved but unlisted); see
# classify_standing(). The legacy is_hostile() still treats not-friendly as
# hostile for its callers.
_standings_whitelist: set[int] = set()
_standings_hostile: set[int] = set()
_standings_loaded: bool = False


def load_standings(esi_auth) -> tuple[set[int], set[int]]:
    """Load (friendly, hostile) entity-id sets from ESI contacts for the
    authenticated character's personal, corp, and alliance contact lists.
    friendly = standing > 0 (plus the owner's own corp and alliance);
    hostile = standing < 0.

    The session-lifetime latch is armed ONLY on a complete load — the owner's
    corp resolved and the alliance question was answered definitively (a corp
    with no alliance counts as complete). A degraded load (no auth yet, no
    character id, an ESI failure, an unusable character/corp sheet) is retried
    on the next call. The caller always gets whatever was gathered, but the
    module-level sets are republished only from the tail, and only when this
    load is complete or nothing has latched yet: the two guard clauses return
    without touching them, and a degraded load racing behind a latched good
    result neither overwrites nor un-latches it."""
    global _standings_whitelist, _standings_hostile, _standings_loaded
    if _standings_loaded:
        return _standings_whitelist, _standings_hostile

    friendly: set[int] = set()
    hostile: set[int] = set()
    complete = False
    if not esi_auth or not hasattr(esi_auth, "esi_get"):
        # No usable auth: leave the module sets untouched and DON'T latch, so
        # the next call (post-login) actually loads.
        return friendly, hostile

    try:
        char_id = getattr(esi_auth, "_character_id", None)
        if not char_id:
            # Intel started before SSO finished — same deal, retry next call.
            return friendly, hostile

        def _bucket(rows):
            for c in rows or []:
                st = c.get("standing", 0)
                cid = c.get("contact_id")
                if cid is None:
                    continue
                if st > 0:
                    friendly.add(cid)
                elif st < 0:
                    hostile.add(cid)

        _bucket(esi_auth.esi_get(f"/characters/{char_id}/contacts/"))

        corp_id = None
        char_info = esi_auth.esi_get(f"/characters/{char_id}/")
        if isinstance(char_info, dict):
            corp_id = char_info.get("corporation_id")
        if corp_id:
            friendly.add(corp_id)  # own corp implicitly friendly
            _bucket(esi_auth.esi_get(f"/corporations/{corp_id}/contacts/"))
            corp_info = esi_auth.esi_get(f"/corporations/{corp_id}/")
            if isinstance(corp_info, dict):
                alliance_id = corp_info.get("alliance_id")
                if alliance_id:
                    friendly.add(alliance_id)  # own alliance implicitly friendly
                    _bucket(esi_auth.esi_get(f"/alliances/{alliance_id}/contacts/"))
                # The alliance question is answered: either the corp has one
                # (added above) or it legitimately has none. Both are complete.
                complete = True
    except Exception as e:
        log.warning("Error loading standings: %s", e)
        log.debug("load_standings failure detail", exc_info=True)

    # Intel can be restarted while a load is still in flight — each start
    # spawns its own daemon thread and stopping neither joins nor cancels it —
    # so two bodies can sit past the top-of-function flag check at once. A
    # degraded straggler must not overwrite, nor un-latch, a good result a
    # concurrent load already published. Plain unlocked read of the flag: this
    # module has no lock, and the guard narrows the window rather than closing
    # it (the last writer still wins between two loads of equal completeness,
    # which is harmless).
    published = complete or not _standings_loaded
    if published:
        _standings_whitelist = friendly
        _standings_hostile = hostile
        _standings_loaded = complete
    if complete:
        log.info("Loaded standings: %d friendly, %d hostile",
                 len(friendly), len(hostile))
    elif published:
        # ASCII only in the emitted text: the console sink re-encodes, and a
        # non-ASCII dash lands as a replacement char on this box.
        log.warning(
            "Standings load INCOMPLETE (%d friendly, %d hostile) -- using "
            "partial data; not latched, will retry on the next load",
            len(friendly), len(hostile))
    else:
        log.warning(
            "Standings load INCOMPLETE (%d friendly, %d hostile) -- discarded, "
            "a concurrent complete load is already cached",
            len(friendly), len(hostile))
    return friendly, hostile


def load_standings_whitelist(esi_auth) -> set[int]:
    """Backward-compatible wrapper: returns only the friendly set.
    Delegates to load_standings so the friendly/hostile split is built once."""
    friendly, _hostile = load_standings(esi_auth)
    return friendly


def classify_standing(info: dict, friendly: set[int], hostile: set[int]) -> str:
    """Bucket a resolved-character info dict into one standing label.
    'friendly' if any of char/corp/alliance id is in friendly; 'hostile' if any
    is in hostile (friendly checked first); 'neutral' if resolved (has a
    character_id) but in neither; 'unknown' if unresolved (no character_id)."""
    char_id = info.get("character_id")
    corp_id = info.get("corporation_id")
    alliance_id = info.get("alliance_id")
    ids = [i for i in (char_id, corp_id, alliance_id) if i]
    if any(i in friendly for i in ids):
        return "friendly"
    if any(i in hostile for i in ids):
        return "hostile"
    if char_id:
        return "neutral"
    return "unknown"


def is_hostile(character_info: dict, whitelist: set[int] | None = None) -> bool:
    """
    Check if a character is hostile (not on the positive-standing whitelist).
    If no whitelist is available, assumes hostile.
    """
    if whitelist is None:
        whitelist = _standings_whitelist

    char_id = character_info.get("character_id", 0)
    if char_id and char_id in whitelist:
        return False

    # Check corp/alliance membership: a pilot in a blue corp or alliance is
    # friendly even when their own character_id is not individually whitelisted.
    # resolve_characters stores both the names and the numeric ids, so match on
    # the ids against the standings whitelist (which holds entity ids).
    corp_id = character_info.get("corporation_id", 0)
    if corp_id and corp_id in whitelist:
        return False

    alliance_id = character_info.get("alliance_id", 0)
    if alliance_id and alliance_id in whitelist:
        return False

    return True

# Keywords/tokens that should NOT be treated as character names
_INTEL_KEYWORDS = {
    "clr", "clear", "nv", "nvi", "spike", "camp", "bubble", "bubbles",
    "gate", "gatecamp", "reds", "red", "hostiles", "hostile", "neuts",
    "neut", "pilots", "pilot", "local", "in", "on", "at", "to", "from",
    "and", "or", "the", "a", "an", "with", "no", "yes", "afk",
    "+1", "+2", "+3", "+4", "+5", "status", "warp", "jump", "cyno",
    "titan", "bridge", "dread", "fax", "carrier", "super", "rorqual",
}


def resolve_names(
    names: list[str],
    friendly: set[int],
    hostile: set[int],
) -> list[Resolution]:
    """Resolve pilot-name candidates to Resolutions via the public ESI
    /universe/ids/ endpoint plus corp/alliance lookups, bucketing each by
    classify_standing(friendly, hostile). Shared by resolve_characters and the
    async IntelResolver (DRY). Never raises; returns [] on failure.

    Corp/alliance NAME lookups are routed through zkill_monitor.resolve_name
    (permanent (category, id) cache there) instead of raw ESI GETs, and are
    additionally memoized per-invocation below so N pilots sharing one
    corp/alliance in a single resolve burst cost exactly one lookup each,
    not N (B7). The per-character detail fetch stays a direct ESI call:
    resolve_name only maps id->name, it can't tell us a character's corp/
    alliance membership."""
    import requests as _req
    import zkill_monitor
    if not names:
        return []
    results: list[Resolution] = []
    alliance_names: dict[int, str] = {}
    corp_names: dict[int, str] = {}
    try:
        resp = _req.post(
            f"{ESI_BASE}/universe/ids/",
            json=list(names),
            headers=ESI_HEADERS,
            timeout=8,
        )
        if not resp.ok:
            return []
        data = resp.json()
        for char in data.get("characters", []):
            corp_id = None
            alliance_id = None
            corp_name = ""
            alliance_name = ""
            try:
                cresp = _req.get(
                    f"{ESI_BASE}/characters/{char['id']}/",
                    headers=ESI_HEADERS, timeout=5,
                )
                if cresp.ok:
                    cdata = cresp.json()
                    corp_id = cdata.get("corporation_id")
                    alliance_id = cdata.get("alliance_id")
                    if alliance_id:
                        if alliance_id in alliance_names:
                            alliance_name = alliance_names[alliance_id]
                        else:
                            alliance_name = zkill_monitor.resolve_name(
                                alliance_id, "alliance",
                            )
                            alliance_names[alliance_id] = alliance_name
                    if corp_id:
                        if corp_id in corp_names:
                            corp_name = corp_names[corp_id]
                        else:
                            corp_name = zkill_monitor.resolve_name(
                                corp_id, "corporation",
                            )
                            corp_names[corp_id] = corp_name
            except Exception:
                log.debug(
                    "resolve_names: failed to fetch corp/alliance detail "
                    "for character_id=%s", char.get("id"), exc_info=True,
                )
            info = {"character_id": char["id"],
                    "corporation_id": corp_id, "alliance_id": alliance_id}
            standing = classify_standing(info, friendly, hostile)
            results.append(Resolution(
                name=char["name"],
                character_id=char["id"],
                corporation_id=corp_id,
                corporation=corp_name,
                alliance_id=alliance_id,
                alliance=alliance_name,
                standing=standing,
            ))
    except Exception:
        # Whole-batch failure is worth surfacing at default log levels (it can
        # be a genuine non-transient fault, not just an ESI blip); the noisy
        # traceback stays at debug.
        log.warning(
            "resolve_names: ESI /universe/ids/ resolution failed for "
            "%d candidate(s)", len(names),
        )
        log.debug("resolve_names: /universe/ids/ failure detail", exc_info=True)
    return results


def resolve_characters(
    raw_message: str,
    system_name: str,
    resolve_system: Callable[[str], int | None],
) -> list[dict]:
    """
    Try to identify character names in an intel message and resolve them via ESI.
    Returns list of {name, character_id, corporation, alliance} dicts.

    Uses the public ESI /universe/ids/ endpoint (no auth needed). Tokenising is
    shared with the firehose via intel_stream.candidate_names (DRY).
    """
    from intel_stream import candidate_names

    candidates = candidate_names(raw_message)
    if not candidates:
        return []

    friendly = _standings_whitelist
    hostile = _standings_hostile
    resolutions = resolve_names(candidates, friendly, hostile)
    out: list[dict] = []
    for r in resolutions:
        out.append({
            "name": r.name,
            "character_id": r.character_id,
            "corporation_id": r.corporation_id,
            "corporation": r.corporation,
            "alliance_id": r.alliance_id,
            "alliance": r.alliance,
            "hostile": r.standing == "hostile",
        })
    return out
