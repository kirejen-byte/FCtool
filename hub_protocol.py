"""Mirrored Hub wire protocol v1 helpers for FCTool and FCToolPilot.

Pure stdlib (no Pydantic, no requests, no Tk) so FCTool.exe and
FCToolPilot.exe gain zero extra dependencies. Mirrors
``FCToolHub/hub/protocol.py`` constants and bounded schemas.
"""
from __future__ import annotations

import gzip
import json
import re
import secrets
from typing import Any

PROTO_VERSION = 1
MAX_INGEST_BYTES = 32_768
MAX_LIST_ITEMS = 100
MAX_TEXT_LEN = 500
MAX_NAME_LEN = 80

# Crockford-style Base32 omitting visually ambiguous 0, 1, I, L, O.
CROCKFORD_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
DEFAULT_MOTD_PREFIX = "MC"
MEMBER_CODE_BODY_LEN = 6

EWAR_EFFECTS: tuple[str, ...] = (
    "jam",
    "scramble",
    "disruption",
    "neut",
    "nos",
)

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
    pattern = re.compile(
        rf"(?<![A-Za-z0-9]){re.escape(clean_prefix)}"
        rf"[{CROCKFORD_ALPHABET}]{{{length}}}(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    matches = pattern.findall(plain)
    if not matches:
        return None
    return matches[-1].upper()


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


def _clip(value: Any, limit: int) -> str:
    s = str(value or "").strip()
    return s[:limit]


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
        if created < 0.0:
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


def encode_ingest_gzip(payload: dict[str, Any]) -> bytes:
    """Serialize ingest dict to compact UTF-8 JSON and gzip-compress it."""
    raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return gzip.compress(raw, compresslevel=6)
