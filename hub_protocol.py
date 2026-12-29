"""Mirrored Hub wire protocol v1 helpers for FCTool and FCToolPilot.

Pure stdlib (no Pydantic, no requests, no Tk) so FCTool.exe and
FCToolPilot.exe gain zero extra dependencies. Mirrors
``FCToolHub/hub/protocol.py`` constants and bounded schemas.
"""
from __future__ import annotations

import gzip
import hashlib
import ipaddress
import json
import math
import re
import secrets
from typing import Any, Literal
from urllib.parse import urlsplit

PROTO_VERSION = 1
MAX_INGEST_BYTES = 32_768
MAX_LIST_ITEMS = 100
MAX_TEXT_LEN = 500
MAX_NAME_LEN = 80
MAX_EVE_JWT_LEN = 4096
MAX_COMBAT_DMG = 500_000
MAX_TOTAL_COMBAT_DMG = 2_000_000
MAX_COMBAT_SHOTS = 500
MAX_COMBAT_MISSES = 500
MAX_COMBAT_AGE_S = 600.0
MAX_EVENTS_AGE_S = 60.0
MAX_SCOUT_AGE_S = 1800.0
MAX_EWAR_AGE_S = 60.0
COMBAT_BUCKET_S = 5.0
MAX_INTEL_ROW_KEYS = 12
MAX_INTEL_KEY_LEN = 32
MAX_INTEL_VAL_STR_LEN = 120
MAX_INT64 = 9_223_372_036_854_775_807

# Crockford-style Base32 omitting visually ambiguous 0, 1, I, L, O.
CROCKFORD_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
DEFAULT_MOTD_PREFIX = "MC"
MEMBER_CODE_BODY_LEN = 6

# Part 9: minimal FC -> pilot ship-group message protocol (mirror of hub/protocol.py)
FEATURES_HEADER = "X-FCT-Features"
HUB_FEATURES: tuple[str, ...] = ("fc_readouts", "fast_calls", "role_signup", "intel_reports", "fit_check", "message_targets", "fc_keys", "cofc_roles", "fc_list_store", "fc_list", "fleet_view", "links_ledger", "fleet_commands", "fc_intel_share")
EVE_JWT_HEADER = "X-FCT-EVE-JWT"
HUB_IDENTITY_SCOPE = "esi-location.read_online.v1"
HUB_ALLOWED_IDENTITY_SCOPES: frozenset[str] = frozenset({HUB_IDENTITY_SCOPE})
COFC_SESSION_PREFIX = "fcts_"
COFC_SESSION_TTL_S = 12 * 3600.0
COFC_ROSTER_GRACE_S = 120.0
COFC_NEW_LINK_ROSTER_MAX_AGE_S = 900.0
COFC_STREAM_RECHECK_S = 15.0
LINKS_TAG_HEADER = "X-FCT-Links-Tag"
MAX_LINKS_PILOTS = 128
MAX_LINKS_BODY_BYTES = 4096
MAX_LINKS_TAG_LEN = 32
MAX_LINKS_MASK = 65535


def canonical_links_content(
    fleet: int,
    since: int,
    upto: int,
    pilots: list[Any],
) -> dict[str, Any]:
    """Return canonical content dict for a room's shared command-burst links list."""
    rows: list[list[Any]] = []
    for entry in pilots:
        name = str(entry[0]).strip()
        mask = int(entry[1])
        rows.append([name, mask])
    rows.sort(key=lambda r: (r[0].casefold(), r[0]))
    return {
        "fleet": int(fleet),
        "since": int(since),
        "upto": int(upto),
        "pilots": rows,
    }


def compute_links_tag(content: dict[str, Any]) -> str:
    """First 12 lowercase hex chars of SHA-256 over canonical stored links JSON."""
    raw = json.dumps(
        content,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]
MAX_FC_BODY_BYTES = 262_144
MAX_GROUPS = 20
MAX_ACTIVE_KEYS_PER_GROUP = 100
MAX_FC_LIST_ENTRIES = 300
MAX_FC_LIST_BATCH = 500
MAX_CLIENT_ID_LEN = 64
FC_CLIENT_ID_HEADER = "X-FCT-Client-Id"
MAX_FLEET_WINGS = 32
MAX_FLEET_SQUADS_PER_WING = 32
MAX_FLEET_MOTD_LEN = 4096
MAX_FLEET_LOSS_PCT = 1_000_000.0
MAX_FLEET_GUIDANCE_ROLES = 16
MAX_FLEET_DOCTRINES = 100
FLEET_CONTROLS_MODES: tuple[str, ...] = ("nobody", "keys", "all")
FleetControlsMode = Literal["nobody", "keys", "all"]
FleetLossLevel = Literal["dim", "green", "yellow", "orange", "red"]
FleetGuidanceStatus = Literal["under", "in", "over", "unknown"]
FC_ACCEPT_ROLE_COMMANDS_HEADER = "X-FCT-Accept-Role-Commands"
FC_ACCEPT_FLEET_COMMANDS_HEADER = "X-FCT-Accept-Fleet-Commands"
MAX_FLEET_CMD_ID_LEN = 64
MAX_FLEET_DONE_CMDS = 200
MAX_PENDING_FLEET_CMDS_PER_ROOM = 50
FLEET_CMD_TIMEOUT_S = 10.0
FLEET_CMD_MAX_PER_MIN = 120
FLEET_CMD_SINGLE_KICK_LIMIT = 5
FLEET_CMD_SINGLE_KICK_WINDOW_S = 600.0
FLEET_CMD_DATA_MAX_AGE_S = 180.0
MAX_FLEET_CMD_REASON_LEN = 160
MAX_FLEET_CMD_DATA_BYTES = 4096
MAX_FLEET_CMD_HEADER_LEN = 64
MAX_KICK_PODS_IDS = 256
FLEET_CMD_RETRY_HEADERS: tuple[str, ...] = (
    "Retry-After",
    "X-Ratelimit-Remaining",
    "X-ESI-Error-Limit-Reset",
)
FLEET_MEMBER_ROLES: tuple[str, ...] = (
    "fleet_commander",
    "wing_commander",
    "squad_commander",
    "squad_member",
)
FleetMemberRole = Literal[
    "fleet_commander",
    "wing_commander",
    "squad_commander",
    "squad_member",
]
FLEET_COMMAND_ACTIONS: tuple[str, ...] = (
    "refresh_fleet",
    "kick_member",
    "kick_pods",
    "move_member",
    "set_free_move",
    "set_motd",
    "set_doctrine",
    "create_wing",
    "rename_wing",
    "delete_wing",
    "create_squad",
    "rename_squad",
    "delete_squad",
)
FleetCommandAction = Literal[
    "refresh_fleet",
    "kick_member",
    "kick_pods",
    "move_member",
    "set_free_move",
    "set_motd",
    "set_doctrine",
    "create_wing",
    "rename_wing",
    "delete_wing",
    "create_squad",
    "rename_squad",
    "delete_squad",
]
MAX_ROLE_CMD_ID_LEN = 64
MAX_ROLE_DONE_CMDS = 64
MAX_PENDING_ROLE_CMDS_PER_ROOM = 50
ROLE_CMD_TIMEOUT_S = 10.0
ROLE_COMMAND_ACTIONS: tuple[str, ...] = (
    "place_waiting",
    "move_up_waiting",
    "remove_waiting",
    "clear_waiting",
    "remove_pilot",
    "add_slot",
    "edit_slot",
    "clear_slot",
    "remove_slot",
)
RoleCommandAction = Literal[
    "place_waiting",
    "move_up_waiting",
    "remove_waiting",
    "clear_waiting",
    "remove_pilot",
    "add_slot",
    "edit_slot",
    "clear_slot",
    "remove_slot",
]
WEAPON_CLASSES: tuple[str, ...] = ("gun", "drone", "area", "other")
WeaponClass = Literal["gun", "drone", "area", "other"]
ACCEPT_MESSAGES_HEADER = "X-FCT-Accept-Messages"
ACCEPT_ROLES_HEADER = "X-FCT-Accept-Roles"
ACCEPT_INTEL_ACKS_HEADER = "X-FCT-Accept-Intel-Acks"
FC_ACCEPT_INTEL_REPORTS_HEADER = "X-FCT-Accept-Intel-Reports"
FC_COMPACT_INTEL_HEADER = "X-FCT-Compact-Intel"
DOCTRINE_VERSION_HEADER = "X-FCT-Doctrine-Version"
MAX_DOCTRINE_FITS_BYTES = 131_072
MAX_FIT_CHECK_MISSING = 40
FIT_CHECK_TTL_S = 7200.0
FIT_CHECK_SLOT_KEYS: tuple[str, ...] = ("high", "mid", "low", "rig", "subsystem")
ROLE_REV_HEADER = "X-FCT-Role-Rev"
IDLE_INTERVAL_HEADER = "X-FCT-Idle-Interval-Ms"
MAX_INTEL_REPORT_ID_LEN = 40
MAX_INTEL_REPORT_NOTE_LEN = 120
MAX_INTEL_LOCAL_PART_NAMES = 500
MAX_INTEL_LOCAL_MAX_NAMES = 3000
MAX_INTEL_LOCAL_PARTS = 6
MAX_INTEL_DSCAN_TYPES = 200
MAX_INTEL_REPORTS_PER_ROOM = 100
INTEL_REPORT_TTL_S = 1800.0
INTEL_REPORT_PART_TIMEOUT_S = 20.0
INTEL_REPORT_RATE_WINDOW_S = 10.0
INTEL_REPORT_RATE_BURST = 3
MAX_INTEL_ACKS = 20
BUILTIN_ROLE_KEYS: tuple[str, ...] = (
    "cyno",
    "dictor",
    "fax",
    "dread",
    "defender",
    "bridge_titan",
    "conduit_carrier",
    "conduit_command_carrier",
)
MAX_ROLE_SIGNUP_OPS = 16
MAX_ROLE_KEY_LEN = 48
MAX_ROLE_PRESETS = 32
MAX_ROLE_SLOTS = 32
MAX_ROLE_STATUS_PILOTS = 500
MAX_ROLE_STATUSES_PER_PILOT = 16
MAX_ROLE_SLOT_PILOTS = 200
MAX_ROLE_REMOVED_OPS = 500
MAX_FC_MESSAGE_LEN = 120
MAX_FC_MESSAGE_BODY_BYTES = 8192
MAX_FC_MESSAGE_HULLS = 256
LEGACY_MAX_FC_MESSAGE_HULLS = 64
MAX_FC_MESSAGE_ACK_IDS = 32
FC_MESSAGE_TTL_S = 60.0
FC_MESSAGE_RATE_LIMIT_S = 2.0
IDLE_POLL_INTERVAL_OPEN_ROOM_MS = 5000
SHIP_MESSAGE_GROUPS: tuple[str, ...] = (
    "everyone",
    "dreads",
    "carriers_supers",
    "titans",
    "fax",
    "blops",
    "logi",
    "links",
    "dictors_hics",
    "webs",
    "cyno",
)
SHIP_MESSAGE_GROUP_LABELS: dict[str, str] = {
    "everyone": "Everyone",
    "dreads": "Dreads",
    "carriers_supers": "Carriers & Supers",
    "titans": "Titans",
    "fax": "FAX",
    "blops": "Black Ops",
    "logi": "Logi",
    "links": "Links",
    "dictors_hics": "Dictors & HICs",
    "webs": "Webs",
    "cyno": "Cyno ships",
}

EWAR_EFFECTS: tuple[str, ...] = (
    "jam",
    "scramble",
    "disruption",
    "neut",
    "nos",
)

DEFAULT_EWAR_CYCLE_S: dict[str, float] = {
    "jam": 20.0,
    "scramble": 30.0,
    "disruption": 30.0,
    "neut": 12.0,
    "nos": 12.0,
}

QUALITY_KEYS: tuple[str, ...] = (
    "wreck",
    "smash",
    "pen",
    "hit",
    "glance",
    "graze",
)

QUALITY_WORD_MAP: dict[str, str] = {
    "wrecks": "wreck",
    "smashes": "smash",
    "penetrates": "pen",
    "hits": "hit",
    "glances off": "glance",
    "grazes": "graze",
}

_TAG_RE = re.compile(r"<[^>]*>")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_BIDI_RE = re.compile(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def sanitize_text(text: Any, max_len: int = MAX_TEXT_LEN, *, allow_newline: bool = False) -> str:
    """Strip lone surrogates, ASCII control chars, and BiDi overrides, then clip."""
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""
    # Drop lone UTF-16 surrogates so JSON/UTF-8 encoding never chokes.
    s = s.encode("utf-8", errors="ignore").decode("utf-8")
    s = _CTRL_RE.sub("", s)
    s = _BIDI_RE.sub("", s)
    if not allow_newline:
        s = s.replace("\r", " ").replace("\n", " ")
    else:
        s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = s.strip()
    return s[: max(0, int(max_len))]


def sanitize_intel_rows(rows: Any) -> list[dict[str, Any]]:
    """Enforce strict flat dict rows for ``scout_intel[].rows``.

    At most ``MAX_LIST_ITEMS`` rows, max 12 keys per row (1..32 chars), and
    scalar values only (``str`` <= 120 chars, ``int``, finite ``float``,
    ``bool``, ``None``). Non-conforming entries are dropped.
    """
    if not isinstance(rows, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for raw_row in rows:
        if len(out) >= MAX_LIST_ITEMS:
            break
        if not isinstance(raw_row, dict):
            continue
        clean_row: dict[str, Any] = {}
        for raw_k, raw_v in raw_row.items():
            if len(clean_row) >= MAX_INTEL_ROW_KEYS:
                break
            if not isinstance(raw_k, str):
                continue
            k = sanitize_text(raw_k, MAX_INTEL_KEY_LEN, allow_newline=False)
            if not k:
                continue
            if raw_v is None or isinstance(raw_v, bool):
                clean_row[k] = raw_v
            elif isinstance(raw_v, int):
                if abs(raw_v) <= MAX_INT64:
                    clean_row[k] = raw_v
            elif isinstance(raw_v, float):
                if math.isfinite(raw_v):
                    clean_row[k] = raw_v
            elif isinstance(raw_v, str):
                clean_row[k] = sanitize_text(raw_v, MAX_INTEL_VAL_STR_LEN, allow_newline=False)
        if clean_row:
            out.append(clean_row)
    return out


def sanitize_intel_report_part(raw: Any) -> dict[str, Any] | None:
    """Validate and sanitize a single ``intel_report`` wire dict (zero Pydantic)."""
    if not isinstance(raw, dict):
        return None
    rid = sanitize_text(raw.get("report_id"), MAX_INTEL_REPORT_ID_LEN, allow_newline=False)
    if not rid:
        return None
    system = sanitize_text(raw.get("system"), MAX_NAME_LEN, allow_newline=False)
    sys_from = str(raw.get("system_from") or "").strip().lower()
    if sys_from not in ("log", "dscan", "typed", ""):
        sys_from = ""
    raw_age = raw.get("age_s", 0.0)
    try:
        age_s = 0.0 if isinstance(raw_age, bool) else float(raw_age)
        if not math.isfinite(age_s) or age_s < 0.0:
            age_s = 0.0
        age_s = min(86_400.0, age_s)
    except (TypeError, ValueError):
        age_s = 0.0
    note = sanitize_text(raw.get("note"), MAX_INTEL_REPORT_NOTE_LEN, allow_newline=False)
    local_out: list[str] = []
    for n in raw.get("local") or ():
        if len(local_out) >= MAX_INTEL_LOCAL_PART_NAMES:
            break
        clean_n = sanitize_text(n, MAX_NAME_LEN, allow_newline=False)
        if clean_n:
            local_out.append(clean_n)
    try:
        local_parts = int(raw.get("local_parts", 0) or 0)
        local_part = int(raw.get("local_part", 1) or 1)
    except (TypeError, ValueError):
        local_parts, local_part = 0, 1
    local_parts = max(0, min(MAX_INTEL_LOCAL_PARTS, local_parts))
    local_part = max(1, min(MAX_INTEL_LOCAL_PARTS, local_part))
    if local_parts > 0 and local_part > local_parts:
        local_part = local_parts
    dscan_out: dict[str, Any] | None = None
    raw_ds = raw.get("dscan")
    if isinstance(raw_ds, dict):
        ships_out: list[dict[str, Any]] = []
        for entry in raw_ds.get("ships") or ():
            if len(ships_out) >= MAX_INTEL_DSCAN_TYPES or not isinstance(entry, dict):
                continue
            ship_name = sanitize_text(entry.get("ship"), MAX_NAME_LEN, allow_newline=False)
            if not ship_name:
                continue
            try:
                cnt = int(entry.get("count", 0))
            except (TypeError, ValueError):
                continue
            if cnt <= 0 or isinstance(entry.get("count"), bool):
                continue
            try:
                tid = int(entry.get("type_id", 0) or 0)
                if tid < 0 or isinstance(entry.get("type_id"), bool):
                    tid = 0
            except (TypeError, ValueError):
                tid = 0
            ships_out.append({
                "ship": ship_name,
                "count": min(10_000, cnt),
                "type_id": min(MAX_INT64, tid),
                "is_capsule": bool(entry.get("is_capsule", False)),
            })
        try:
            omitted = max(0, min(100_000, int(raw_ds.get("omitted", 0) or 0)))
        except (TypeError, ValueError):
            omitted = 0
        dscan_out = {"ships": ships_out, "omitted": omitted}
    cap_out = raw.get("capture") if isinstance(raw.get("capture"), dict) else None
    if not ((local_out and local_parts >= 1) or dscan_out is not None or cap_out is not None):
        return None
    out: dict[str, Any] = {
        "report_id": rid,
        "system": system,
        "system_from": sys_from,
        "age_s": round(age_s, 3),
        "note": note,
        "local": local_out,
        "local_part": local_part,
        "local_parts": local_parts,
    }
    if dscan_out is not None:
        out["dscan"] = dscan_out
    if cap_out is not None:
        out["capture"] = cap_out
    return out


def parse_intel_acks(raw: Any) -> list[dict[str, str]]:
    """Parse bounded ``intel_acks`` from hub 200 JSON responses."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw[:MAX_INTEL_ACKS]:
        if not isinstance(item, dict):
            continue
        rid = sanitize_text(item.get("report_id"), MAX_INTEL_REPORT_ID_LEN, allow_newline=False)
        st = str(item.get("status") or "").strip().lower()
        if rid and st in ("hub", "fc", "rate_limited"):
            out.append({"report_id": rid, "status": st})
    return out


def is_valid_hub_url(url: str) -> tuple[bool, str]:
    """Validate Hub ingest URL.

    Allows ``https://...`` or ``http://`` strictly for loopback hosts
    (``localhost``, ``127.0.0.1``, ``[::1]``). Rejects plain ``http://`` to
    remote hosts and all non-HTTP schemes.
    """
    raw = str(url or "").strip()
    if not raw:
        return False, "Hub URL is empty"
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return False, "Hub URL contains invalid whitespace or control characters"
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False, "Hub URL is malformed"
    scheme = (parts.scheme or "").lower()
    if scheme not in ("https", "http"):
        return False, "Hub URL must use https:// (or http://localhost)"
    if parts.username is not None or parts.password is not None:
        return False, "Hub URL must not contain embedded credentials"
    if parts.query or parts.fragment:
        return False, "Hub URL must not contain a query string or fragment"
    host = (parts.hostname or "").lower()
    if not host:
        return False, "Hub URL is missing a hostname"
    if scheme == "http":
        is_loopback = host in ("localhost", "127.0.0.1", "::1")
        if not is_loopback:
            try:
                addr = ipaddress.ip_address(host)
                is_loopback = bool(
                    addr.is_loopback and getattr(addr, "ipv4_mapped", None) is None
                )
            except ValueError:
                is_loopback = False
        if not is_loopback:
            return False, "Plain http:// is only allowed for localhost/loopback; use https://"
    try:
        port = parts.port
    except ValueError:
        return False, "Hub URL has an invalid port"
    if port == 0:
        return False, "Hub URL has an invalid port"
    return True, ""


def is_valid_header_code(code: str) -> bool:
    """Return True iff ``code`` is safe to place in an HTTP header."""
    if not isinstance(code, str):
        return False
    c = code.strip()
    return bool(c) and len(c) <= 40 and c.isascii() and c.isalnum()


def _clean_prefix(prefix: str) -> str:
    clean = (prefix or DEFAULT_MOTD_PREFIX).strip().upper()
    if not clean or not clean.isalnum():
        raise ValueError("member code prefix must be non-empty alphanumeric")
    return clean


def normalize_member_code(raw: str) -> str:
    """Return canonical uppercase stripped form of a member code."""
    return (raw or "").strip().upper()


def generate_member_code(
    prefix: str = DEFAULT_MOTD_PREFIX,
    length: int = MEMBER_CODE_BODY_LEN,
) -> str:
    """Generate a discreet member code such as ``MC7K4Q9P``."""
    clean_prefix = _clean_prefix(prefix)
    if length < 4 or length > 16:
        raise ValueError("member code length must be between 4 and 16")
    body = "".join(secrets.choice(CROCKFORD_ALPHABET) for _ in range(length))
    return f"{clean_prefix}{body}"


def is_valid_member_code(
    raw: str,
    prefix: str = DEFAULT_MOTD_PREFIX,
    length: int = MEMBER_CODE_BODY_LEN,
) -> bool:
    """Validate format (not existence) of a member code."""
    code = normalize_member_code(raw)
    try:
        clean_prefix = _clean_prefix(prefix)
    except ValueError:
        return False
    if not code.startswith(clean_prefix):
        return False
    body = code[len(clean_prefix):]
    if len(body) != length:
        return False
    allowed = set(CROCKFORD_ALPHABET)
    return all(ch in allowed for ch in body)


def extract_member_code(
    text: str,
    prefix: str = DEFAULT_MOTD_PREFIX,
    length: int = MEMBER_CODE_BODY_LEN,
) -> str | None:
    """Extract the last discreet member code from MOTD text (markup-safe).

    Returns uppercase canonical code (e.g. ``"MC7K4Q9P"``) or ``None``.
    """
    if not isinstance(text, str) or not text:
        return None
    try:
        clean_prefix = _clean_prefix(prefix)
    except ValueError:
        return None
    if length < 4 or length > 16:
        return None
    plain = _TAG_RE.sub(" ", text)
    # Case-sensitive uppercase match so names like "McKenney" / "Mcdonald"
    # are never misclassified as member codes (P21).
    pattern = re.compile(
        rf"(?<![A-Za-z0-9]){re.escape(clean_prefix)}"
        rf"[{CROCKFORD_ALPHABET}]{{{length}}}(?![A-Za-z0-9])"
    )
    last_match = None
    for m in pattern.finditer(plain):
        last_match = m
    # Part 11a: EVE drops <br> line breaks when writing MOTDs to chat logs, so a
    # code at the end can stick to the preceding word or digit
    # (e.g. "SomewhereMC7K4Q9P" or "+9MC7K4Q9P"). Compare position so whichever
    # code occurs LAST in the MOTD wins (Y29).
    tail_pattern = re.compile(
        rf"{re.escape(clean_prefix)}[{CROCKFORD_ALPHABET}]{{{length}}}\s*$"
    )
    m_tail = tail_pattern.search(plain)
    if m_tail is not None and (last_match is None or m_tail.start() >= last_match.start()):
        return m_tail.group(0).strip()
    return last_match.group(0) if last_match is not None else None


def compute_adaptive_interval_ms(active_pilots: int, tidi: float = 1.0) -> int:
    """Mirror of ``FCToolHub/hub/protocol.py`` adaptive interval math."""
    n = max(0, int(active_pilots))
    if n <= 60:
        base = 1500
    elif n <= 149:
        base = 2000
    else:
        base = 3000

    try:
        t = float(tidi)
    except (TypeError, ValueError):
        t = 1.0
    if t < 0.7:
        scaled = min(5000.0, base / max(0.25, t))
        rounded = int(round(scaled / 500.0) * 500)
        return max(3000, min(5000, rounded))
    return base


def _clip(value: Any, limit: int, *, allow_newline: bool = False) -> str:
    return sanitize_text(value, limit, allow_newline=allow_newline)


def _int_nonneg(value: Any, default: int = 0) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return n if n > 0 else 0


def serialize_episode(ep: Any, system: str = "") -> dict[str, Any]:
    """Convert an ``intel_episodes.Episode`` (or dict) to wire format.

    Output conforms to ``ScoutEpisodePayload`` in ``FCToolHub/hub/protocol.py``
    and strictly respects list/string bounds.
    """
    if isinstance(ep, dict):
        get = ep.get
    else:
        get = lambda k, d=None: getattr(ep, k, d)

    raw_pilots = get("pilots", ()) or ()
    pilots_out: list[dict[str, Any]] = []
    for p in raw_pilots:
        if len(pilots_out) >= MAX_LIST_ITEMS:
            break
        pget = p.get if isinstance(p, dict) else (lambda k, d=None, _p=p: getattr(_p, k, d))
        orgs_raw = pget("orgs", ()) or ()
        orgs = [_clip(o, 32) for o in orgs_raw if str(o or "").strip()][:4]
        pilots_out.append({
            "name": _clip(pget("name", ""), MAX_NAME_LEN),
            "ship": _clip(pget("ship", ""), MAX_NAME_LEN),
            "ship_type_id": _int_nonneg(pget("ship_type_id", 0)),
            "group": _clip(pget("group", ""), MAX_NAME_LEN),
            "char_id": _int_nonneg(pget("char_id", 0)),
            "standing": _clip(pget("standing", ""), 24),
            "distance": _clip(pget("distance", ""), 32),
            "uncertain": bool(pget("uncertain", False)),
            "orgs": orgs,
        })

    unnamed_raw = get("unnamed", ()) or ()
    unnamed = [_clip(u, MAX_NAME_LEN) for u in unnamed_raw if str(u or "").strip()][:MAX_LIST_ITEMS]

    try:
        created = float(get("created", 0.0) or 0.0)
        if not math.isfinite(created) or created < 0.0:
            created = 0.0
    except (TypeError, ValueError, OverflowError):
        created = 0.0

    return {
        "id": _clip(get("id", ""), 64),
        "created": created,
        "source": _clip(get("source", ""), MAX_NAME_LEN),
        "system": _clip(system or get("system", ""), MAX_NAME_LEN),
        "captures": min(500, _int_nonneg(get("captures", 0))),
        "pilots": pilots_out,
        "unnamed": unnamed,
        "note": _clip(get("note", ""), MAX_TEXT_LEN),
    }


def generate_session_id() -> str:
    """Generate a random per-run client session ID for packet deduplication."""
    return secrets.token_hex(8)


def clamp_combat_damage(
    items: list[dict[str, Any]],
    max_item_dmg: int = MAX_COMBAT_DMG,
    max_total_dmg: int = MAX_TOTAL_COMBAT_DMG,
) -> list[dict[str, Any]]:
    """Return a copy of combat rows with damage clamped per-item and proportionally total."""
    out: list[dict[str, Any]] = []
    dmgs: list[int] = []
    for raw in items or ():
        row = dict(raw)
        try:
            d = int(row.get("dmg", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            d = 0
        if d < 0:
            d = 0
        elif d > max_item_dmg:
            d = max_item_dmg
        row["dmg"] = d
        out.append(row)
        dmgs.append(d)

    total = sum(dmgs)
    if total <= max_total_dmg or total <= 0:
        return out

    scale = max_total_dmg / float(total)
    raw_scaled = [d * scale for d in dmgs]
    floors = [int(v) for v in raw_scaled]
    remainder = max_total_dmg - sum(floors)
    if remainder > 0:
        order = sorted(
            (idx for idx, d in enumerate(dmgs) if d > 0),
            key=lambda idx: raw_scaled[idx] - floors[idx],
            reverse=True,
        )
        for idx in order[:remainder]:
            floors[idx] += 1
    for row, clamped_d in zip(out, floors):
        row["dmg"] = clamped_d
    return out


def encode_ingest_gzip(payload: dict[str, Any]) -> bytes:
    """Serialize ingest dict to compact UTF-8 JSON and gzip-compress it."""
    raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw, compresslevel=6)


def sanitize_fc_message_text(text: Any) -> str:
    """Return clean single-line plain text capped at ``MAX_FC_MESSAGE_LEN`` chars."""
    raw = str(text or "")
    raw = raw.encode("utf-8", errors="ignore").decode("utf-8")
    cleaned = _BIDI_RE.sub("", raw)
    cleaned = _CTRL_RE.sub(" ", cleaned)
    return " ".join(cleaned.split())[:MAX_FC_MESSAGE_LEN].strip()


def sanitize_fit_check(item: Any) -> dict[str, Any] | None:
    """Validate and sanitize a privacy-safe ``fit_check`` payload (no raw modules)."""
    if not isinstance(item, dict):
        return None
    status = str(item.get("status") or "").strip()
    if status not in ("match", "no_match", "unknown", "off_doctrine"):
        return None
    try:
        d_ver = max(0, min(MAX_INT64, int(item.get("doctrine_version", 0) or 0)))
        hull_tid = max(0, min(MAX_INT64, int(item.get("hull_type_id", 0) or 0)))
        age_s = float(item.get("data_age_s", 0.0) or 0.0)
        if not math.isfinite(age_s):
            age_s = 0.0
        age_s = max(0.0, min(86_400.0, age_s))
    except (TypeError, ValueError):
        return None
    missing_raw = item.get("missing_modules") or ()
    missing: list[str] = []
    if isinstance(missing_raw, (list, tuple)):
        for m in missing_raw[:MAX_FIT_CHECK_MISSING]:
            clean = sanitize_text(m, MAX_NAME_LEN, allow_newline=False)
            if clean:
                missing.append(clean)
    return {
        "doctrine_version": d_ver,
        "hull_type_id": hull_tid,
        "hull_name": sanitize_text(item.get("hull_name", ""), MAX_NAME_LEN, allow_newline=False),
        "status": status,
        "missing_modules": missing,
        "data_age_s": round(age_s, 1),
        "matched_fit_name": sanitize_text(item.get("matched_fit_name", ""), MAX_NAME_LEN, allow_newline=False),
    }


def sanitize_fleet_controls(raw: Any) -> dict[str, Any]:
    """Normalize ``fleet_view.controls`` to ``{"mode": ..., "paused": bool}``."""
    if not isinstance(raw, dict):
        return {"mode": "nobody", "paused": False}
    raw_mode = raw.get("mode")
    mode = raw_mode.strip().lower() if isinstance(raw_mode, str) else ""
    if mode not in FLEET_CONTROLS_MODES:
        mode = "nobody"
    raw_paused = raw.get("paused", False)
    paused = raw_paused if isinstance(raw_paused, bool) else False
    return {"mode": mode, "paused": paused}


def sanitize_fleet_view_summary(raw: Any) -> dict[str, Any] | None:
    """Validate snapshot's compact ``fleet_view`` summary dict (zero Pydantic)."""
    if not isinstance(raw, dict):
        return None
    raw_id = raw.get("id")
    if not isinstance(raw_id, str):
        return None
    view_id = sanitize_text(raw_id, 64, allow_newline=False)
    if not view_id:
        return None
    raw_rev = raw.get("rev")
    if isinstance(raw_rev, bool) or not isinstance(raw_rev, int):
        return None
    if raw_rev < 0 or raw_rev > MAX_INT64:
        return None
    raw_age = raw.get("age_s")
    age_s: float | None = None
    if raw_age is not None and not isinstance(raw_age, bool):
        try:
            f_age = float(raw_age)
            if math.isfinite(f_age) and f_age >= 0.0:
                age_s = round(min(86_400.0, f_age), 1)
        except (TypeError, ValueError, OverflowError):
            age_s = None
    return {
        "id": view_id,
        "rev": raw_rev,
        "age_s": age_s,
        "client_id": sanitize_text(raw.get("client_id"), 64, allow_newline=False),
        "controls": sanitize_fleet_controls(raw.get("controls")),
    }


def filter_fleet_cmd_headers(raw: Any) -> dict[str, str]:
    """Keep only allowlisted ESI rate-limit/retry headers (zero Pydantic)."""
    if not isinstance(raw, dict):
        return {}
    allowed_low = {h.lower(): h for h in FLEET_CMD_RETRY_HEADERS}
    out: dict[str, str] = {}
    for raw_k, raw_v in raw.items():
        if not isinstance(raw_k, str) or raw_v is None:
            continue
        canon = allowed_low.get(raw_k.strip().lower())
        if canon is None:
            continue
        cleaned = sanitize_text(str(raw_v), MAX_FLEET_CMD_HEADER_LEN, allow_newline=False).strip()
        if cleaned:
            out[canon] = cleaned
    return out
