"""Pure intel report parsing, draft assembly, and wire chunking (no Tk, no ESI).

Used by FCToolPilot to turn clipboard Local / D-scan pastes and overview captures
into bounded ``intel_report`` wire parts matching ``hub_protocol.py``.
"""
from __future__ import annotations

import os
import re
import secrets
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import hub_protocol as hp
import intel_paste
import type_catalog

MIN_LOCAL_NAMES = 3
_EFT_HEADER_RE = re.compile(r"^\[[^,\[\]]+,[^\[\]]+\]$")
_STARGATE_SYS_RE = re.compile(r"\(([^()]{2,24})\)")
_CELESTIAL_SYS_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9\- ]{1,24}?)\s+(?:[IVXLC]+(?:\s*-\s*(?:Moon|Asteroid Belt).*)?|\-\s+.*)$")


def _canon_system_lookup(raw: str, kspace_canon: dict[str, str] | None) -> str:
    clean = str(raw or "").strip()
    if not clean:
        return ""
    if kspace_canon:
        hit = kspace_canon.get(clean.casefold())
        if hit:
            return hit
    return ""


def _detect_system_from_dscan_rows(
    rows: list[intel_paste.DScanRow],
    kspace_canon: dict[str, str] | None,
) -> str:
    if not kspace_canon:
        return ""
    hits: Counter[str] = Counter()
    for row in rows:
        item = str(row.item_name or "").strip()
        if not item:
            continue
        # Planets / moons / belts often start with the current system name: "ABC-12 IV - Moon 1"
        m = _CELESTIAL_SYS_RE.match(item)
        if m:
            sys_hit = _canon_system_lookup(m.group(1), kspace_canon)
            if sys_hit:
                hits[sys_hit] += 2
                continue
        # Gates carry the DESTINATION name inside parens, so only use them weakly if no celestial matched.
        if item.casefold().startswith("stargate"):
            continue
        m_p = _STARGATE_SYS_RE.search(item)
        if m_p:
            sys_hit = _canon_system_lookup(m_p.group(1), kspace_canon)
            if sys_hit:
                hits[sys_hit] += 1
    if not hits:
        return ""
    return hits.most_common(1)[0][0]


@dataclass
class ParsedClipboardIntel:
    ok: bool
    kind: str = ""  # "local" | "dscan" | ""
    error: str = ""
    local_names: list[str] = field(default_factory=list)
    dscan: dict[str, Any] | None = None
    detected_system: str = ""
    left_out: int = 0  # lines of a mixed paste that were neither


def split_clipboard_intel(
    text: str,
    *,
    catalog: Any = None,
    kspace_canon: dict[str, str] | None = None,
) -> list[ParsedClipboardIntel]:
    """Parse a paste into one result per kind.

    D-scan rows are tab-separated and Local lines are not, so a paste holding
    both gives ``[local, dscan]``. Anything else gives the single result of
    :func:`parse_clipboard_intel`, refusals included. Lines next to a D-scan
    that are no Local list are counted in ``left_out``.
    """
    lines = [ln for ln in str(text or "").splitlines() if ln.strip()]
    tabbed = [ln for ln in lines if "\t" in ln]
    plain = [ln for ln in lines if "\t" not in ln]

    def _parse(part: list[str]) -> ParsedClipboardIntel:
        return parse_clipboard_intel(
            "\n".join(part), catalog=catalog, kspace_canon=kspace_canon
        )

    if tabbed and plain and not _EFT_HEADER_RE.match(lines[0].strip()):
        dscan = _parse(tabbed)
        if dscan.ok and dscan.kind == "dscan":
            local = _parse(plain)
            if local.ok and local.kind == "local":
                return [local, dscan]
            dscan.left_out = len(plain)
            return [dscan]
    return [_parse(lines)]


def parse_clipboard_intel(
    text: str,
    *,
    catalog: Any = None,
    kspace_canon: dict[str, str] | None = None,
) -> ParsedClipboardIntel:
    """Detect and parse a D-scan or Local clipboard paste without any ESI calls.

    - D-scan: keeps ships ONLY (via offline ``TypeCatalog``), drops ``item_name``,
      counts capsules separately, puts non-ships in ``omitted``, and attempts to
      read the system name from celestials.
    - Local: requires at least ``MIN_LOCAL_NAMES`` (3) valid character names,
      deduplicates preserving order, caps at ``MAX_INTEL_LOCAL_MAX_NAMES``.
    """
    raw = str(text or "")
    if not raw.strip():
        return ParsedClipboardIntel(ok=False, error="This is not a D-scan or a Local list")

    # AM13: Refuse EFT/pyfa ship fit headers outright (e.g. "[Abaddon, Fleet Fit]").
    first_line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
    if first_line and _EFT_HEADER_RE.match(first_line):
        return ParsedClipboardIntel(ok=False, error="This is not a D-scan or a Local list")

    parsed = intel_paste.detect_and_parse(raw)
    if isinstance(parsed, intel_paste.DScan):
        if not parsed.rows:
            return ParsedClipboardIntel(ok=False, error="This is not a D-scan or a Local list")
        ship_counts: Counter[tuple[str, int, bool]] = Counter()
        omitted = 0
        for row in parsed.rows:
            gid = (
                catalog.group_of(row.type_id, offline=True)
                if catalog is not None and hasattr(catalog, "group_of")
                else None
            )
            if gid is not None:
                is_ship = gid in type_catalog.SHIP_GROUP_NAMES
                if not is_ship:
                    omitted += 1
                    continue
                is_cap = (gid == 29 or row.type_name.strip().casefold() == "capsule")
                ship_name = hp.sanitize_text(row.type_name, hp.MAX_NAME_LEN, allow_newline=False)
                if not ship_name:
                    omitted += 1
                    continue
                ship_counts[(ship_name, int(row.type_id or 0), is_cap)] += 1
            else:
                # Offline-only fallback: accept explicit capsules; count unknown as omitted.
                if row.type_name.strip().casefold() == "capsule":
                    ship_counts[("Capsule", int(row.type_id or 0), True)] += 1
                else:
                    omitted += 1

        ordered = sorted(ship_counts.items(), key=lambda kv: (-kv[1], kv[0][0].casefold()))
        ships_out: list[dict[str, Any]] = []
        for (ship_name, tid, is_cap), cnt in ordered:
            if len(ships_out) >= hp.MAX_INTEL_DSCAN_TYPES:
                omitted += cnt
                continue
            ships_out.append({
                "ship": ship_name,
                "count": int(cnt),
                "type_id": int(tid),
                "is_capsule": bool(is_cap),
            })
        detected = _detect_system_from_dscan_rows(parsed.rows, kspace_canon)
        return ParsedClipboardIntel(
            ok=True,
            kind="dscan",
            dscan={"ships": ships_out, "omitted": int(omitted)},
            detected_system=detected,
        )

    if isinstance(parsed, intel_paste.LocalScan):
        # AN7: EVE character names have at most 3 words and 37 characters.
        # Refuse the list if any non-blank line violates that bound.
        for raw_ln in raw.splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            if len(ln) > 37 or len(ln.split()) > 3:
                return ParsedClipboardIntel(ok=False, error="This is not a D-scan or a Local list")
        deduped: list[str] = []
        seen_cf: set[str] = set()
        item_hits = 0
        has_resolve = catalog is not None and hasattr(catalog, "resolve_id")
        for nm in parsed.pilot_names:
            clean = hp.sanitize_text(nm, hp.MAX_NAME_LEN, allow_newline=False)
            if not clean:
                continue
            # AM13: Exclude lines that match EVE item/ship names in the offline catalog.
            if has_resolve and catalog.resolve_id(clean) is not None:
                item_hits += 1
                continue
            cf = clean.casefold()
            if cf not in seen_cf:
                seen_cf.add(cf)
                deduped.append(clean)
            if len(deduped) >= hp.MAX_INTEL_LOCAL_MAX_NAMES:
                break
        if deduped and not item_hits and len(deduped) < MIN_LOCAL_NAMES:
            return ParsedClipboardIntel(
                ok=False, error="This is not a D-scan, and a Local list needs at least "
                                f"{MIN_LOCAL_NAMES} names")
        if len(deduped) < MIN_LOCAL_NAMES or (item_hits > 0 and item_hits >= len(deduped)):
            return ParsedClipboardIntel(ok=False, error="This is not a D-scan or a Local list")
        return ParsedClipboardIntel(ok=True, kind="local", local_names=deduped)

    return ParsedClipboardIntel(ok=False, error="This is not a D-scan or a Local list")


def format_dscan_preview(dscan: dict[str, Any] | None) -> str:
    if not isinstance(dscan, dict):
        return ""
    ships = list(dscan.get("ships") or ())
    total_ships = sum(int(s.get("count", 0)) for s in ships if not s.get("is_capsule"))
    total_caps = sum(int(s.get("count", 0)) for s in ships if s.get("is_capsule"))
    top = [
        f"{int(s.get('count', 0))} {s.get('ship', '')}"
        for s in ships
        if not s.get("is_capsule") and int(s.get("count", 0)) > 0
    ][:3]
    parts = [f"{total_ships} ship{'' if total_ships == 1 else 's'}"]
    if total_caps:
        parts.append(f"{total_caps} pod{'' if total_caps == 1 else 's'}")
    summary = ", ".join(parts)
    if top:
        summary += f"  ({', '.join(top)})"
    omitted = int(dscan.get("omitted", 0) or 0)
    if omitted:
        summary += f"  [{omitted} non-ship omitted]"
    return summary


@dataclass
class IntelReportDraft:
    local_names: list[str] = field(default_factory=list)
    dscan: dict[str, Any] | None = None
    capture: dict[str, Any] | None = None
    system: str = ""
    system_from: str = ""  # "log" | "dscan" | "typed" | ""
    note: str = ""
    dscan_detected_system: str = ""
    #: kind -> time.monotonic() of the Send it was taken back from.
    made: dict[str, float] = field(default_factory=dict)

    def has_content(self) -> bool:
        return bool(self.local_names or self.dscan is not None or self.capture is not None)

    def apply_paste(self, parsed: ParsedClipboardIntel) -> None:
        if not parsed.ok:
            return
        self.made.pop(parsed.kind, None)
        if parsed.kind == "local":
            self.local_names = list(parsed.local_names)
        elif parsed.kind == "dscan":
            self.dscan = dict(parsed.dscan) if parsed.dscan is not None else None
            self.dscan_detected_system = parsed.detected_system or ""

    def clear_part(self, kind: str) -> None:
        self.made.pop(kind, None)
        if kind == "local":
            self.local_names = []
        elif kind == "dscan":
            self.dscan = None
            self.dscan_detected_system = ""
        elif kind == "capture":
            self.capture = None

    def only(self, kind: str) -> IntelReportDraft:
        """A draft with just the ``kind`` part ("local" | "dscan" | "capture"),
        the system and the note: each kind goes out as its own report."""
        return IntelReportDraft(
            local_names=list(self.local_names) if kind == "local" else [],
            dscan=self.dscan if kind == "dscan" else None,
            capture=self.capture if kind == "capture" else None,
            system=self.system,
            system_from=self.system_from,
            note=self.note,
            dscan_detected_system=self.dscan_detected_system if kind == "dscan" else "",
        )

    def put_back(self, kind: str, sent: IntelReportDraft, made: float) -> None:
        """Undo :meth:`only` + :meth:`clear_part`: ``sent`` is in the form again."""
        if kind == "local":
            self.local_names = list(sent.local_names)
        else:
            self.dscan = sent.dscan
            self.dscan_detected_system = sent.dscan_detected_system
        self.system, self.system_from, self.note = sent.system, sent.system_from, sent.note
        self.made[kind] = made

    def clear(self) -> None:
        self.local_names = []
        self.dscan = None
        self.capture = None
        self.note = ""
        self.dscan_detected_system = ""

    def build_wire_parts(self, *, report_id: str | None = None) -> list[dict[str, Any]]:
        if not self.has_content():
            return []
        rid = hp.sanitize_text(report_id or secrets.token_hex(8), hp.MAX_INTEL_REPORT_ID_LEN, allow_newline=False)
        clean_sys = hp.sanitize_text(self.system, hp.MAX_NAME_LEN, allow_newline=False)
        sys_from = self.system_from if self.system_from in ("log", "dscan", "typed", "") else ""
        clean_note = hp.sanitize_text(self.note, hp.MAX_INTEL_REPORT_NOTE_LEN, allow_newline=False)

        names = list(self.local_names[: hp.MAX_INTEL_LOCAL_MAX_NAMES])
        chunk_size = hp.MAX_INTEL_LOCAL_PART_NAMES
        chunks = [names[i : i + chunk_size] for i in range(0, len(names), chunk_size)] if names else []
        total_parts = len(chunks)

        if total_parts == 0:
            part: dict[str, Any] = {
                "report_id": rid,
                "system": clean_sys,
                "system_from": sys_from,
                "age_s": 0.0,
                "note": clean_note,
                "local": [],
                "local_part": 1,
                "local_parts": 0,
            }
            if self.dscan is not None:
                part["dscan"] = self.dscan
            if self.capture is not None:
                part["capture"] = self.capture
            return [part]

        out: list[dict[str, Any]] = []
        # AM7: Send D-scan / capture in its OWN part BEFORE Local chunks so large
        # reports never overflow a single packet.
        if self.dscan is not None or self.capture is not None:
            ds_part: dict[str, Any] = {
                "report_id": rid,
                "system": clean_sys,
                "system_from": sys_from,
                "age_s": 0.0,
                "note": clean_note,
                "local": [],
                "local_part": 1,
                "local_parts": total_parts,
            }
            if self.dscan is not None:
                ds_part["dscan"] = self.dscan
            if self.capture is not None:
                ds_part["capture"] = self.capture
            out.append(ds_part)

        for idx, chunk in enumerate(chunks, start=1):
            part = {
                "report_id": rid,
                "system": clean_sys,
                "system_from": sys_from,
                "age_s": 0.0,
                "note": clean_note if (idx == 1 and not out) else "",
                "local": chunk,
                "local_part": idx,
                "local_parts": total_parts,
            }
            out.append(part)
        return out


def detect_best_system(
    logs_path: str,
    tracked_names: list[str],
    detect_fn,
    *,
    last_focused_char: str = "",
) -> tuple[str, str]:
    """Return ``(system_name, source_label)`` preferring last-focused character."""
    if not logs_path or not os.path.isdir(logs_path):
        return ("", "")
    ordered: list[str] = []
    if last_focused_char:
        ordered.append(last_focused_char)
    for nm in tracked_names or ():
        if nm and nm.casefold() != (last_focused_char or "").casefold():
            ordered.append(nm)
    for nm in ordered:
        try:
            sys_name = str(detect_fn(logs_path, nm) or "").strip()
        except Exception:
            sys_name = ""
        if sys_name:
            return (sys_name, f"from {nm}'s Local")
    return ("", "")
