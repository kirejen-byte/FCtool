"""Origin metadata formatting and helpers for group-imported doctrines.

Pure module (stdlib + ``fit_models`` only; no Tkinter, no network). Used by
``group_apply`` to stamp ``group_source`` onto doctrines touched by a group
import, and by ``fc_gui`` to render the badge, tooltip, and detail source line.
"""

from __future__ import annotations

import datetime
import logging
import os
import re
import time

from fit_models import normalize_group_source

log = logging.getLogger(__name__)

BACKFILL_MARKER_KEY = "doctrine_source_backfill_done"
_BACKFILL_WINDOW_S = 120.0
_AND_MORE_RE = re.compile(r"^and \d+ more$")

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


def _parse_iso_utc(value) -> datetime.datetime | None:
    """Parse an ISO-8601 UTC/offset timestamp string into a UTC-aware datetime."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _within_import_window(
    created_str: str,
    at_str: str,
    window_s: float = _BACKFILL_WINDOW_S,
) -> bool:
    """True when ``created_str`` falls within ``window_s`` seconds before ``at_str``.

    Compares at whole-second granularity because ``fittings_store._now()`` stores
    microseconds while ``group_state.utc_now_iso()`` truncates to whole seconds.
    """
    created_dt = _parse_iso_utc(created_str)
    at_dt = _parse_iso_utc(at_str)
    if created_dt is None or at_dt is None:
        return False
    created_s = created_dt.replace(microsecond=0)
    at_s = at_dt.replace(microsecond=0)
    delta_s = (at_s - created_s).total_seconds()
    return 0.0 <= delta_s <= float(window_s)


def _is_modified_later(modified_str: str, created_str: str) -> bool:
    """True when both timestamps parse and ``modified_str`` is strictly later."""
    mod_dt = _parse_iso_utc(modified_str)
    cre_dt = _parse_iso_utc(created_str)
    if mod_dt is None or cre_dt is None:
        return False
    return mod_dt > cre_dt


def _doctrines_added_list(entry: dict) -> list[str]:
    """Return the ``added`` list from a history entry's ``fittings.doctrines`` item."""
    items = entry.get("items")
    if not isinstance(items, list):
        return []
    for item in items:
        if isinstance(item, dict) and item.get("item_id") == "fittings.doctrines":
            added = item.get("added")
            if isinstance(added, list):
                return [x for x in added if isinstance(x, str)]
            return []
    return []


def compute_legacy_group_sources(
    imports: list[dict],
    backup_doctrine_ids: dict[str, set[str]],
    doctrines,
) -> dict[str, dict]:
    """Determine ``group_source`` dicts for doctrines added by older group imports.

    Pure helper: takes ``imports`` (oldest first from ``group_config_state.json``),
    ``backup_doctrine_ids`` (``{backup_name: {doctrine_id, ...}}`` for backups
    whose folder and fittings library were readable), and ``doctrines`` (iterable
    of ``Doctrine`` objects). Returns ``{doctrine_id: group_source}`` without
    mutating any doctrine.
    """
    doc_list = list(doctrines)
    updates: dict[str, dict] = {}
    for entry in imports:
        if not isinstance(entry, dict):
            continue
        if entry.get("status") != "applied":
            continue
        if entry.get("kind", "import") != "import":
            continue
        backup = entry.get("backup")
        if not isinstance(backup, str) or backup not in backup_doctrine_ids:
            continue
        raw_added = _doctrines_added_list(entry)
        if not raw_added:
            continue
        added_names: set[str] = set()
        has_truncated = False
        for name in raw_added:
            if _AND_MORE_RE.fullmatch(name.strip()):
                has_truncated = True
            elif name:
                added_names.add(name)
        if not added_names and not has_truncated:
            continue
        at_str = entry.get("at")
        if _parse_iso_utc(at_str) is None:
            continue
        backup_ids = backup_doctrine_ids[backup]
        all_window_new = [
            d for d in doc_list
            if d.id not in backup_ids and _within_import_window(d.created, at_str)
        ]
        eligible = [
            d for d in all_window_new
            if normalize_group_source(d.group_source) is None and d.id not in updates
        ]
        matched_names = {d.name for d in all_window_new if d.name in added_names}
        remaining_added = added_names - matched_names
        by_name = [d for d in eligible if d.name in added_names]
        all_unmatched = [d for d in all_window_new if d.name not in added_names]
        eligible_unmatched = [d for d in eligible if d.name not in added_names]
        matched_docs = list(by_name)
        if (
            len(all_unmatched) == 1
            and len(eligible_unmatched) == 1
            and (bool(remaining_added) or has_truncated)
        ):
            matched_docs.append(eligible_unmatched[0])
        bundle = entry.get("bundle")
        bundle = bundle if isinstance(bundle, dict) else {}
        for doc in matched_docs:
            src = make_group_source(
                bundle.get("id", ""),
                bundle.get("name", ""),
                bundle.get("revision", 0),
                at_str,
                merged=False,
            )
            if src is None:
                continue
            if _is_modified_later(doc.modified, doc.created):
                src["modified"] = True
                src = normalize_group_source(src)
            if src is not None:
                updates[doc.id] = src
    return updates


def backfill_legacy_group_sources(app_dir, fittings_store) -> int | None:
    """One-time startup backfill of ``group_source`` for doctrines added before
    provenance stamping existed.

    Returns:
      - ``None`` when the state file, a relevant backup, or the fittings library
        could not be read or saved (marker is NOT written, so next start retries).
      - ``0`` when nothing needed updating (no sidecar yet, marker already set,
        or no matching doctrines).
      - ``> 0`` count of doctrines stamped and saved.
    """
    if getattr(fittings_store, "save_blocked", False):
        return None
    if getattr(fittings_store, "load_status", "ok") in ("unreadable", "newer_version"):
        return None
    import group_apply
    import group_state

    try:
        state_path = group_state._path(app_dir, group_state.STATE_FILE)
    except ValueError:
        return None
    stored = group_state._read_small(state_path, time.sleep, encoding="utf-8-sig")
    if stored is group_state._MISSING:
        return 0
    if not isinstance(stored, dict):
        return None
    if stored.get(BACKFILL_MARKER_KEY) is True:
        return 0

    raw_imports = stored.get("imports")
    if raw_imports is None:
        imports: list[dict] = []
    elif isinstance(raw_imports, list):
        imports = [e for e in raw_imports if isinstance(e, dict)]
    else:
        return None

    backup_doctrine_ids: dict[str, set[str]] = {}
    for entry in imports:
        if entry.get("status") != "applied":
            continue
        if entry.get("kind", "import") != "import":
            continue
        if not _doctrines_added_list(entry):
            continue
        backup_name = entry.get("backup")
        if not isinstance(backup_name, str) or not backup_name:
            continue
        if backup_name in backup_doctrine_ids:
            continue
        folder = group_state._backup_folder(app_dir, backup_name)
        if folder is None or group_state._is_link(folder) or not os.path.isdir(folder):
            continue
        manifest = group_state._read_manifest(folder, time.sleep)
        if manifest is group_state._BUSY or manifest is None:
            return None
        fittings_entry = next(
            (f for f in manifest.get("files", ()) if f.get("key") == "fittings"),
            None,
        )
        if fittings_entry is None:
            continue
        if not fittings_entry.get("existed"):
            backup_doctrine_ids[backup_name] = set()
            continue
        lib_path = os.path.join(folder, fittings_entry["name"])
        data = group_state._read_json(lib_path, time.sleep)
        if not isinstance(data, dict):
            return None
        raw_docs = data.get("doctrines")
        if raw_docs is not None and not isinstance(raw_docs, dict):
            return None
        backup_doctrine_ids[backup_name] = set((raw_docs or {}).keys())

    updates = compute_legacy_group_sources(
        imports, backup_doctrine_ids, fittings_store.list_doctrines()
    )
    updated = 0
    if updates:
        updated = fittings_store.stamp_legacy_group_sources(updates)
        if updated > 0:
            try:
                fittings_store.save()
            except Exception:
                log.warning(
                    "doctrine source backfill: failed to save fittings library; will retry next start",
                    exc_info=True,
                )
                return None
    group_apply.mark_doctrine_source_backfill_done(app_dir, key=BACKFILL_MARKER_KEY)
    return updated
