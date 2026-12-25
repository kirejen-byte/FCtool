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
the file. An ENOENT on a file that was just seen is not taken as "missing"
(this box's AV filter fails opens of existing files that way) unless the
directory listing agrees. A file in a format newer than this module's is left
untouched (store empty, saves blocked), so a downgrade never rewrites it. A
file that was read but cannot be used (torn / not JSON / wrong shape) is first
copied, byte for byte, to ``intel_episodes.json.corrupt`` (``.corrupt.1``,
``.2``, ... when an older backup is there; never overwritten; a backup already
holding the same bytes is reused), then replaced by an empty store, which
saves normally. Inside a usable file, an entry with a number FCTool cannot use
(Infinity, a 400-digit int, a time the clock rejects) is dropped on its own.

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
import math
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
    def non_friendly(self) -> list[EpisodePilot]:
        """All pilots that are NOT friendly (hostile, unknown, unresolved, unchecked)."""
        return [p for p in self.pilots if p.standing != "friendly"]

    def hostiles(self) -> list[EpisodePilot]:
        """Confirmed/likely hostiles for Assign lists (excludes friendly & unknown)."""
        return [p for p in self.pilots if p.standing not in ("friendly", "unknown")]

    def stamp(self) -> str:
        """Local ``HH:MM``; ``?`` for a time the clock cannot show (never
        raises: the Intel tab draws this while FCTool starts)."""
        try:
            return time.strftime("%H:%M", time.localtime(self.created))
        except (OverflowError, OSError, ValueError, TypeError):
            return "?"

    def eve_stamp(self) -> str:
        try:
            when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(self.created))
        except (OverflowError, OSError, ValueError, TypeError):
            when = "?"
        return when + " EVE"

    def summary(self) -> str:
        hostile = self.hostiles()
        aff_unknown = sum(1 for p in self.pilots if p.standing == "unknown")
        unresolved = sum(1 for p in hostile if p.standing == "unresolved")
        friendly = sum(1 for p in self.pilots if p.standing == "friendly")
        bits = [self.stamp()]
        if self.source:
            bits.append(self.source)
        if self.status == "processing":
            bits.append(f"{self.captures} capture(s), reading...")
        elif self.status == "failed":
            bits.append("failed" + (f": {self.note}" if self.note else ""))
        else:
            bits.append(f"{len(hostile)} hostile" + ("" if len(hostile) == 1 else "s"))
            if aff_unknown:
                bits.append(f"{aff_unknown} unknown")
            if unresolved:
                bits.append(f"{unresolved} unresolved")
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
    pilots = ep.pilots if include_friendly else ep.non_friendly()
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
    aff_unknown = sum(1 for p in ep.pilots if p.standing == "unknown")
    title = f"# Hostiles: {hostile}"
    if aff_unknown:
        title += f", Unknown: {aff_unknown}"
    out = [f"{title} ({ep.eve_stamp()})", ""]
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


def _why(exc: BaseException) -> str:
    """An exception for the log: its type (and errno), never ``str(exc)``,
    which carries the user's full path."""
    errno_ = getattr(exc, "errno", None)
    return type(exc).__name__ + (f" errno {errno_}" if errno_ else "")


def _may_exist(path: str) -> bool:
    """False only when ``path`` is verifiably gone. This box's AV filter
    fails opens (and stats) of EXISTING files with ENOENT for a moment, and
    ``os.path.isfile`` / ``lexists`` turn any stat error into False, so an
    ENOENT is checked against the directory listing (which does not open the
    file); any other doubt counts as "there"."""
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        pass
    except OSError:
        return True
    try:
        names = os.listdir(os.path.dirname(os.path.abspath(path)) or ".")
    except OSError:
        return True
    want = os.path.normcase(os.path.basename(path))
    return any(os.path.normcase(n) == want for n in names)


def _same_bytes(path: str, raw: bytes) -> bool:
    try:
        if os.path.getsize(path) != len(raw):
            return False
        with open(path, "rb") as fh:
            return fh.read() == raw
    except OSError:
        return False


def _write_backup(path: str, raw: bytes) -> tuple[str, bool]:
    """Keep ``raw`` in a ``<path>.corrupt`` / ``.corrupt.N`` backup; return
    ``(name, created)``. A backup already holding exactly these bytes is
    reused (a bad file seen on every launch is copied once); otherwise the
    first free name is created exclusively and fsync'd, so an existing backup
    is never replaced. Raises ``OSError`` when none could be written."""
    names = [path + BACKUP_SUFFIX + (f".{n}" if n else "") for n in range(_MAX_BACKUPS)]
    for backup in names:
        if _same_bytes(backup, raw):
            return backup, False
    for backup in names:
        try:
            fh = open(backup, "xb")
        except FileExistsError:
            continue
        try:
            with fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            try:
                os.remove(backup)       # ours, half-written: not a usable copy
            except OSError:
                pass
            raise
        return backup, True
    raise OSError(f"no free backup name ({_MAX_BACKUPS} taken)")


# A number JSON accepts but FCTool cannot use (Infinity, 1e999, a 400-digit
# int, a NaN or out-of-range time) makes its entry malformed: these are what
# int() / float() / the clock raise on such values.
_BAD_NUMBER = (TypeError, ValueError, OverflowError, OSError)
_INT_LIMIT = 2 ** 63                    # ESI ids and counts fit a signed int64


def _int_field(value) -> int:
    n = int(value or 0)
    if not -_INT_LIMIT <= n < _INT_LIMIT:
        raise OverflowError("integer out of range")
    return n


def _time_field(value) -> float:
    """Epoch seconds the clock can show (``stamp()`` / ``eve_stamp()``):
    finite, not before 1970, and accepted by ``localtime`` and ``gmtime``
    (Windows stops at year 3000); anything else raises."""
    t = float(value or 0.0)
    if not math.isfinite(t) or t < 0:
        raise ValueError("unusable time")
    time.localtime(t)
    time.gmtime(t)
    return t


def _pilot_from(d: dict) -> EpisodePilot | None:
    if not isinstance(d, dict) or not d.get("ship") and not d.get("name"):
        return None
    try:
        return EpisodePilot(
            name=str(d.get("name", "")), ship=str(d.get("ship", "")),
            ship_type_id=_int_field(d.get("ship_type_id")),
            group=str(d.get("group", "")), char_id=_int_field(d.get("char_id")),
            standing=str(d.get("standing", "")), distance=str(d.get("distance", "")),
            uncertain=bool(d.get("uncertain", False)),
            previous_ships=[str(x) for x in _as_list(d.get("previous_ships"))])
    except _BAD_NUMBER:
        return None


def _episode_from(d: dict, drops: dict | None = None) -> Episode | None:
    """One episode from its JSON; None when it is malformed. ``drops`` (when
    given) counts the malformed pilots left out under ``"pilots"``."""
    if not isinstance(d, dict) or not d.get("id"):
        return None
    try:
        ep_id = str(d["id"])
        ep_id.encode("utf-8")      # a lone surrogate would break every re-render
        ep = Episode(ep_id, _time_field(d.get("created")),
                     str(d.get("source", "")), _int_field(d.get("captures")))
    except _BAD_NUMBER:
        return None
    raw_pilots = _as_list(d.get("pilots"))
    ep.pilots = [p for p in (_pilot_from(x) for x in raw_pilots) if p]
    if drops is not None:
        drops["pilots"] = drops.get("pilots", 0) + len(raw_pilots) - len(ep.pilots)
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
    file (it stayed locked through the retries), could not back up an
    unusable one, or found one made by a newer FCTool: the episodes still
    work in memory, but :meth:`save` writes nothing, so the file survives."""

    def __init__(self, path: str | None = None, limit: int = MAX_EPISODES):
        self.path = path
        self.limit = limit
        self.episodes: list[Episode] = []
        self.save_blocked = False
        self._lock = threading.Lock()
        self._save_failures_logged: set[str] = set()
        self.load()

    def load(self) -> None:
        self.episodes = []
        self.save_blocked = False
        if not self.path:
            return
        name = os.path.basename(self.path)
        # isfile() says False on ANY stat error: only a verifiably absent
        # file is a first run; anything else is read (or blocks saves).
        if not os.path.isfile(self.path) and not _may_exist(self.path):
            return                              # first run: nothing to keep
        try:
            raw = app_io.read_bytes_retrying(self.path)
        except OSError as e:
            if isinstance(e, FileNotFoundError) and not _may_exist(self.path):
                return                          # really gone since the check
            self.save_blocked = True
            log.warning("%s could not be read (%s); starting with an empty list "
                        "and NOT saving over the file this session", name, _why(e))
            return
        try:
            data = json.loads(app_io.decode_bom_text(raw))
        except (ValueError, RecursionError) as e:    # incl. JSON / Unicode errors
            self._set_aside(raw, f"not readable JSON ({type(e).__name__})")
            return
        version = data.get("version") if isinstance(data, dict) else None
        if type(version) is int and version > _VERSION:
            # Read as v1 and saved back as v1 it would lose what the newer
            # format added. Not damaged, just newer: leave it exactly as it is
            # (no backup, no rewrite), so going back to the newer build later
            # finds its list intact. This session starts empty and saves nothing.
            self.save_blocked = True
            log.warning("%s was made by a newer FCTool (format %d, this one reads "
                        "%d); starting with an empty list and not saving this "
                        "session", name, version, _VERSION)
            return
        items = data.get("episodes") if isinstance(data, dict) else None
        if not isinstance(items, list):
            self._set_aside(raw, "no episode list in it")
            return
        drops: dict = {}
        eps = [e for e in (_episode_from(x, drops) for x in items) if e]
        bad_eps, bad_pilots = len(items) - len(eps), drops.get("pilots", 0)
        if bad_eps or bad_pilots:
            log.warning("%s: dropped %d malformed episode(s) and %d malformed "
                        "pilot(s) while loading", name, bad_eps, bad_pilots)
        eps.sort(key=lambda e: -e.created)
        self.episodes = eps[: self.limit]

    def _set_aside(self, raw: bytes, why: str) -> None:
        """Keep the unusable file's bytes before the store starts empty; if no
        copy can be kept, block saves instead (the file is the only copy).
        With the copy kept, the file is replaced by the empty store at once,
        so the next launch does not find (and back up) the same bad file."""
        name = os.path.basename(self.path)
        try:
            backup, created = _write_backup(self.path, raw)
        except OSError as e:
            self.save_blocked = True
            log.warning("%s is unusable (%s) and could not be backed up (%s); "
                        "starting with an empty list and NOT saving over the file "
                        "this session", name, why, _why(e))
            return
        log.warning("%s is unusable (%s); %s %s, starting with an empty list",
                    name, why, "backed up to" if created else "already backed up in",
                    os.path.basename(backup))
        self.save()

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
                except OSError as e:
                    # The previous file stays; say so once per kind of failure
                    # (a save runs on every change), by type only: no path.
                    kind = type(e).__name__
                    if kind not in self._save_failures_logged:
                        self._save_failures_logged.add(kind)
                        log.warning("%s could not be saved (%s); the previous "
                                    "file is kept", os.path.basename(self.path), kind)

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
