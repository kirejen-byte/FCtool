"""Origin metadata formatting and helpers for group-imported doctrines.

Pure module (stdlib + ``fit_models`` only; no Tkinter, no network). Used by
``group_apply`` to stamp ``group_source`` onto doctrines touched by a group
import, and by ``fc_gui`` to render the badge, tooltip, and detail source line.
"""

from __future__ import annotations

import datetime
import re

from fit_models import normalize_group_source

UNTAGGED_WARN_TOOLTIP = (
    "Some fits without tags assigned \u2014 MOTD function may not work properly."
)

_MONTHS = (
    "",
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)

_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:$|[T\sZ+\-])")


def format_import_date(iso_str: str) -> str:
    """Parse a leading ``YYYY-MM-DD`` from a UTC ISO timestamp and format as
    ``"24 Dec 2026"`` using a fixed English month table (locale-independent).
    Returns ``""`` on blank or invalid input."""
    if not isinstance(iso_str, str):
        return ""
    match = _ISO_DATE_RE.match(iso_str.strip())
    if match is None:
        return ""
    try:
        year, month, day = (int(g) for g in match.groups())
        dt = datetime.date(year, month, day)
    except ValueError:
        return ""
    return f"{dt.day} {_MONTHS[dt.month]} {dt.year}"


def format_group_source(group_source) -> str:
    """Format a doctrine's ``group_source`` metadata for tooltips and detail
    headers. Returns ``""`` when absent or invalid."""
    src = normalize_group_source(group_source)
    if src is None:
        return ""
    prefix = (
        "Contains fits from the group file"
        if src.get("merged")
        else "From the group file"
    )
    text = f"{prefix} '{src['group_name']}'" if src["group_name"] else prefix
    if src["revision"] > 0:
        text += f", revision {src['revision']}"
    date_str = format_import_date(src["imported_at"])
    if date_str:
        text += f", imported {date_str}"
    text += "."
    if src.get("modified"):
        text += " You changed it since."
    return text


def doctrine_row_tooltip(group_source, has_untagged_warn: bool) -> str:
    """Combine the group-source line and untagged-fit warning (when present)
    with a newline. Returns ``""`` if neither applies."""
    parts = []
    src_line = format_group_source(group_source)
    if src_line:
        parts.append(src_line)
    if has_untagged_warn:
        parts.append(UNTAGGED_WARN_TOOLTIP)
    return "\n".join(parts)


def make_group_source(
    group_id: str,
    group_name: str,
    revision: int,
    imported_at: str,
    *,
    merged: bool = False,
) -> dict | None:
    """Build and normalize a ``group_source`` dict."""
    raw: dict = {
        "group_id": group_id,
        "group_name": group_name,
        "revision": revision,
        "imported_at": imported_at,
    }
    if merged:
        raw["merged"] = True
    return normalize_group_source(raw)


def same_group_source(existing, target) -> bool:
    """True iff both normalize cleanly, ``existing`` is not marked modified,
    and ``(group_id, group_name, revision, bool(merged))`` match identically
    (ignoring ``imported_at`` so re-importing the same unchanged revision is
    idempotent)."""
    a = normalize_group_source(existing)
    b = normalize_group_source(target)
    if a is None or b is None:
        return False
    if not a["group_id"]:
        return False
    if a.get("modified"):
        return False
    return (
        a["group_id"],
        a["group_name"],
        a["revision"],
        bool(a.get("merged")),
    ) == (
        b["group_id"],
        b["group_name"],
        b["revision"],
        bool(b.get("merged")),
    )
