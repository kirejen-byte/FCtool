"""Capture episodes: every "Intel" capture run, kept for the Intel tab's list.

An EPISODE is one press of Done in the capture popup: the screenshots taken
between "Intel" in chat and Done, read by the OCR into ONE deduplicated list
of pilots (name, character id when ESI knew it, hull, class, standing). The
Intel tab lists every episode, newest first, so an FC can go back to the
capture from five minutes ago, copy it, export it, or assign against it.

Pure: no Tk, no ESI. :class:`EpisodeStore` persists to a JSON file in the
app's data dir (``intel_episodes.json``; user data, gitignored) and keeps the
newest :data:`MAX_EPISODES`.

The file is the owner's only copy of the lists, so a load never lets a later
save destroy it: a refused open is retried (``app_io.read_bytes_retrying``,
the config loader's helper) and, if it stays refused, the store opens empty
with :attr:`EpisodeStore.save_blocked` set, so this session never writes over
the file. A file that was read but cannot be used (torn / not JSON / wrong
shape) is first copied, byte for byte, to ``intel_episodes.json.corrupt``
(``.corrupt.1``, ``.2``, ... when an older backup is there; never overwritten),
then the store starts empty and saves normally.

Export formats
--------------
* Markdown table (``.md``, the default "Export"): readable as plain text,
  renders as a table in Discord / GitHub / Obsidian, and FCTool's own
  "Import table" reads it back. Best for a scout handing a list to an FC.
* TSV (``.txt`` and "Copy"): pastes straight into a spreadsheet or another
  FCTool, the same columns as the overview-scan window's TSV.
* CSV (``.csv``): for spreadsheets that want commas.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field

import app_io

log = logging.getLogger(__name__)

MAX_EPISODES = 50
FILE_NAME = "intel_episodes.json"
_VERSION = 1


@dataclass
class EpisodePilot:
    name: str
    ship: str
    ship_type_id: int = 0
    group: str = ""
    char_id: int = 0
    standing: str = ""          # "hostile" / "friendly" / "unresolved" / ""
    distance: str = ""
    uncertain: bool = False
    previous_ships: list[str] = field(default_factory=list)


@dataclass
class Episode:
    id: str
    created: float               # epoch seconds
    source: str = ""             # "Pilot Name in Local" / "Overview scan window"
    captures: int = 0
    pilots: list[EpisodePilot] = field(default_factory=list)
    unnamed: list[str] = field(default_factory=list)   # hulls with no readable name
    status: str = "ready"        # "processing" / "ready" / "failed"
    note: str = ""               # status detail ("2 names unknown to ESI", ...)

    # -- views ----------------------------------------------------------
    def hostiles(self) -> list[EpisodePilot]:
        return [p for p in self.pilots if p.standing != "friendly"]

    def stamp(self) -> str:
        return time.strftime("%H:%M", time.localtime(self.created))

    def eve_stamp(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M", time.gmtime(self.created)) + " EVE"

    def summary(self) -> str:
        hostile = self.hostiles()
        unknown = sum(1 for p in hostile if p.standing == "unresolved")
        bits = [self.stamp()]
        if self.source:
            bits.append(self.source)
        if self.status == "processing":
            bits.append(f"{self.captures} capture(s), reading...")
        elif self.status == "failed":
            bits.append("failed" + (f": {self.note}" if self.note else ""))
        else:
            bits.append(f"{len(hostile)} hostile" + ("" if len(hostile) == 1 else "s"))
            if unknown:
                bits.append(f"{unknown} unknown")
            friendly = len(self.pilots) - len(hostile)
            if friendly:
                bits.append(f"{friendly} blue")
            bits.append(f"{self.captures} shot" + ("" if self.captures == 1 else "s"))
        return " · ".join(bits)


def new_episode(source: str, captures: int) -> Episode:
    return Episode(uuid.uuid4().hex[:12], time.time(), source, captures,
                   status="processing")


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------

COLUMNS = ("#", "Pilot", "Ship", "Group", "Distance", "Standing")


def export_rows(ep: Episode, include_friendly: bool = False) -> list[list[str]]:
    rows = [list(COLUMNS)]
    pilots = ep.pilots if include_friendly else ep.hostiles()
    for i, p in enumerate(pilots, 1):
        rows.append([str(i), p.name + ("?" if p.uncertain else ""), p.ship,
                     p.group, p.distance, p.standing or "?"])
    for hull in ep.unnamed:
        rows.append(["", "", hull, "", "", "?"])
    return rows


def to_tsv(ep: Episode, include_friendly: bool = False) -> str:
    return "\n".join("\t".join(c.replace("\t", " ") for c in r)
                     for r in export_rows(ep, include_friendly))


def to_csv(ep: Episode, include_friendly: bool = False) -> str:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows(export_rows(ep, include_friendly))
    return buf.getvalue()


def _md_cell(text: str) -> str:
    return str(text).replace("|", "/").replace("\n", " ")


def to_markdown(ep: Episode, include_friendly: bool = False) -> str:
    """A Markdown document: a title line, then the table."""
    rows = export_rows(ep, include_friendly)
    hostile = len(ep.hostiles())
    out = [f"# Hostiles: {hostile} ({ep.eve_stamp()})", ""]
    if ep.source:
        out += [f"Source: {ep.source}", ""]
    out.append("| " + " | ".join(rows[0]) + " |")
    out.append("|" + "|".join("---" for _ in rows[0]) + "|")
    for r in rows[1:]:
        out.append("| " + " | ".join(_md_cell(c) for c in r) + " |")
    if any(p.uncertain for p in ep.pilots):
        out += ["", "`?` after a name: the OCR or ESI was unsure of it."]
    return "\n".join(out) + "\n"


def export_text(ep: Episode, path: str, include_friendly: bool = False) -> str:
    """The text to write for ``path``, picked by its extension."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        return to_csv(ep, include_friendly)
    if ext in (".txt", ".tsv"):
        return to_tsv(ep, include_friendly)
    return to_markdown(ep, include_friendly)


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

BACKUP_SUFFIX = ".corrupt"
_MAX_BACKUPS = 100


def _as_list(value) -> list:
    """A JSON list as-is; anything else (a number, a bool, a string, an
    object) is malformed and reads as empty."""
    return value if isinstance(value, list) else []


def _write_backup(path: str, raw: bytes) -> str:
    """Write ``raw`` to the first free ``<path>.corrupt`` / ``.corrupt.N`` and
    return that name. An existing backup is never replaced (exclusive create).
    Raises ``OSError`` when none could be written."""
    for n in range(_MAX_BACKUPS):
        backup = path + BACKUP_SUFFIX + (f".{n}" if n else "")
        try:
            with open(backup, "xb") as fh:
                fh.write(raw)
            return backup
        except FileExistsError:
            continue
    raise OSError(f"no free backup name for {path}")


def _pilot_from(d: dict) -> EpisodePilot | None:
    if not isinstance(d, dict) or not d.get("ship") and not d.get("name"):
        return None
    try:
        return EpisodePilot(
            name=str(d.get("name", "")), ship=str(d.get("ship", "")),
            ship_type_id=int(d.get("ship_type_id") or 0),
            group=str(d.get("group", "")), char_id=int(d.get("char_id") or 0),
            standing=str(d.get("standing", "")), distance=str(d.get("distance", "")),
            uncertain=bool(d.get("uncertain", False)),
            previous_ships=[str(x) for x in d.get("previous_ships") or []])
    except (TypeError, ValueError):
        return None


def _episode_from(d: dict) -> Episode | None:
    if not isinstance(d, dict) or not d.get("id"):
        return None
    try:
        ep = Episode(str(d["id"]), float(d.get("created") or 0.0),
                     str(d.get("source", "")), int(d.get("captures") or 0))
    except (TypeError, ValueError):
        return None
    ep.pilots = [p for p in (_pilot_from(x) for x in _as_list(d.get("pilots"))) if p]
    ep.unnamed = [str(x) for x in _as_list(d.get("unnamed"))]
    status = str(d.get("status", "ready"))
    # A "processing" episode on disk is one the app closed under: its
    # screenshots are gone, so it can never finish.
    ep.status = "failed" if status == "processing" else status
    ep.note = ("app closed while reading" if status == "processing"
               else str(d.get("note", "")))
    return ep


class EpisodeStore:
    """Newest-first list of episodes, persisted. Tk-thread use; the lock only
    guards the file write against an overlapping save.

    ``save_blocked`` is True after a load that could not READ an existing
    file (it stayed locked through the retries): the episodes still work in
    memory, but :meth:`save` writes nothing, so the unread file survives."""

    def __init__(self, path: str | None = None, limit: int = MAX_EPISODES):
        self.path = path
        self.limit = limit
        self.episodes: list[Episode] = []
        self.save_blocked = False
        self._lock = threading.Lock()
        self.load()

    def load(self) -> None:
        self.episodes = []
        self.save_blocked = False
        if not self.path or not os.path.isfile(self.path):
            return                              # first run: nothing to keep
        try:
            raw = app_io.read_bytes_retrying(self.path)
        except FileNotFoundError:
            return                              # gone since the check: missing
        except OSError as e:
            self.save_blocked = True
            log.warning("%s could not be read (%s); starting with an empty list "
                        "and NOT saving over the file this session", self.path, e)
            return
        try:
            data = json.loads(app_io.decode_bom_text(raw))
        except (ValueError, RecursionError) as e:    # incl. JSON / Unicode errors
            self._set_aside(raw, f"not readable JSON ({e})")
            return
        items = data.get("episodes") if isinstance(data, dict) else None
        if not isinstance(items, list):
            self._set_aside(raw, "no episode list in it")
            return
        eps = [e for e in (_episode_from(x) for x in items) if e]
        eps.sort(key=lambda e: -e.created)
        self.episodes = eps[: self.limit]

    def _set_aside(self, raw: bytes, why: str) -> None:
        """Keep the unusable file's bytes before the store starts empty; if no
        copy can be kept, block saves instead (the file is the only copy)."""
        try:
            backup = _write_backup(self.path, raw)
        except OSError as e:
            self.save_blocked = True
            log.warning("%s is unusable (%s) and could not be backed up (%s); "
                        "starting with an empty list and NOT saving over the file "
                        "this session", self.path, why, e)
            return
        log.warning("%s is unusable (%s); backed up to %s, starting with an "
                    "empty list", self.path, why, backup)

    def save(self) -> None:
        if not self.path or self.save_blocked:
            return
        data = {"version": _VERSION,
                "episodes": [asdict(e) for e in self.episodes[: self.limit]]}
        with self._lock:
            try:
                from app_io import atomic_write_json
                atomic_write_json(self.path, data)
            except Exception:
                try:
                    tmp = self.path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(data, f)
                    os.replace(tmp, self.path)
                except OSError:
                    pass

    def add(self, ep: Episode) -> Episode:
        self.episodes.insert(0, ep)
        del self.episodes[self.limit:]
        return ep

    def get(self, ep_id: str) -> Episode | None:
        return next((e for e in self.episodes if e.id == ep_id), None)

    def remove(self, ep_id: str) -> None:
        self.episodes = [e for e in self.episodes if e.id != ep_id]

    def clear(self) -> None:
        self.episodes = []
