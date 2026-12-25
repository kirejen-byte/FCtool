"""Shared atomic JSON writer.

Provides :func:`atomic_write_json`, a small helper used across the app to
persist JSON config/cache files durably. The write goes to a sibling temp
file with a per-writer-unique suffix (``<path>.<pid>.<n>.tmp``), is flushed
(and optionally fsync'd) while the handle is still open, and then atomically
moved into place with ``os.replace`` (retried a few times on a transient
Windows file lock from OneDrive/antivirus). The unique suffix means two
concurrent writers of the same path can never collide on a single temp file
(finding A4): whoever ``os.replace``s last wins and every replace is atomic.
This guarantees that ``path`` is never observed in a partially-written state:
a reader sees either the old contents or the fully-written new contents,
never a truncated mix.

The helper RAISES on any failure (e.g. a value that cannot be serialized,
or an I/O error), cleaning up the temp file first. Callers are expected to
catch and log; the original file on disk is left untouched on failure.

The read side: :func:`read_bytes_retrying` retries a refused open (the same
transient lock) before a caller gives up on a file, and :func:`decode_bom_text`
decodes a hand-edited file saved with a BOM or as UTF-16.
"""

import codecs
from dataclasses import dataclass
import itertools
import json
import locale
import os
import time


# os.replace can raise PermissionError (WinError 32) on Windows when the
# destination file is momentarily held open by another process — most often
# OneDrive or antivirus syncing/scanning it. The lock clears in milliseconds, so
# retry a few times with a short backoff before giving up.
_REPLACE_ATTEMPTS = 5
_REPLACE_BACKOFF_S = 0.08


def _replace_with_retry(tmp: str, path: str) -> None:
    last = None
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as e:
            last = e
            if attempt < _REPLACE_ATTEMPTS - 1:
                time.sleep(_REPLACE_BACKOFF_S * (attempt + 1))
    raise last


# The READ side has the same hazard: an open can be refused for a moment by the
# same OneDrive / antivirus hold. A caller that treats a failed read as "corrupt"
# or "empty" would then save defaults over the user's real file, so a refused
# open is retried first. 3 x 0.15 s = 0.3 s of waiting at most, and only when the
# read keeps failing (some callers hold a lock, some run on the Tk thread).
READ_ATTEMPTS = 3
READ_DELAY_S = 0.15

# Longer retry budget (~3 s) for settings / token files so transient AV / OneDrive
# locks rarely fall back to defaults with saves blocked.
SETTINGS_READ_ATTEMPTS = 20
SETTINGS_READ_DELAY_S = 0.15
SETTINGS_UNREADABLE_MSG = (
    "Settings could not be read, changes are not saved. Restart to try again."
)
SETTINGS_SAVE_FAILED_MSG = (
    "Settings could not be saved. Changes may be lost after restart."
)
_MAX_CORRUPT_BACKUPS = 100


@dataclass
class JsonLoadResult:
    status: str  # "ok" | "missing" | "unreadable" | "corrupt" | "newer_version"
    data: object = None
    save_blocked: bool = False
    backup_path: str | None = None
    error: str = ""


def backup_corrupt_bytes(path: str, raw: bytes) -> str | None:
    """Save ``raw`` beside ``path`` as ``.corrupt`` (``.corrupt.1``, ...) without
    ever overwriting an existing backup. Reuses an existing backup with identical
    bytes. Returns the backup path, or ``None`` if writing failed."""
    for i in range(_MAX_CORRUPT_BACKUPS):
        cand = f"{path}.corrupt" if i == 0 else f"{path}.corrupt.{i}"
        try:
            with open(cand, "rb") as existing:
                if existing.read() == raw:
                    return cand
            continue
        except FileNotFoundError:
            try:
                fd = os.open(cand, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                continue
            except OSError:
                return None
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(raw)
                    out.flush()
            except OSError:
                return None
            return cand
        except OSError:
            continue
    return None


def load_json_safe(
    path: str,
    *,
    max_version: int | None = None,
    version_key: str = "version",
    require_dict: bool = True,
    attempts: int = SETTINGS_READ_ATTEMPTS,
    delay: float = SETTINGS_READ_DELAY_S,
) -> JsonLoadResult:
    """Shared safe JSON loader for settings, templates, and stores.

    - Missing file: ``status="missing"``, ``save_blocked=False`` (normal first run).
    - Locked / unreadable after retries: ``status="unreadable"``, ``save_blocked=True``.
    - Damaged / wrong shape: ``.corrupt`` backup (never overwrites older backups),
      ``status="corrupt"``, ``save_blocked=False``.
    - Newer schema version: untouched, ``status="newer_version"``, ``save_blocked=True``.
    """
    if not os.path.exists(path):
        return JsonLoadResult(status="missing", data=None, save_blocked=False)
    try:
        raw = read_bytes_retrying(path, attempts=attempts, delay=delay)
    except FileNotFoundError:
        if not os.path.exists(path):
            return JsonLoadResult(status="missing", data=None, save_blocked=False)
        return JsonLoadResult(
            status="unreadable", data=None, save_blocked=True, error="FileNotFoundError"
        )
    except OSError as exc:
        return JsonLoadResult(
            status="unreadable",
            data=None,
            save_blocked=True,
            error=type(exc).__name__,
        )
    try:
        data = json.loads(decode_bom_text(raw))
    except (UnicodeDecodeError, ValueError) as exc:
        bak = backup_corrupt_bytes(path, raw)
        return JsonLoadResult(
            status="corrupt",
            data=None,
            save_blocked=(bak is None),
            backup_path=bak,
            error=type(exc).__name__,
        )
    if require_dict and not isinstance(data, dict):
        bak = backup_corrupt_bytes(path, raw)
        return JsonLoadResult(
            status="corrupt",
            data=None,
            save_blocked=(bak is None),
            backup_path=bak,
            error=f"Expected dict, got {type(data).__name__}",
        )
    if max_version is not None and isinstance(data, dict):
        ver = data.get(version_key, 1)
        if isinstance(ver, int) and not isinstance(ver, bool) and ver > max_version:
            return JsonLoadResult(
                status="newer_version",
                data=None,
                save_blocked=True,
                error=f"version {ver} > {max_version}",
            )
    return JsonLoadResult(status="ok", data=data, save_blocked=False)


def _sleep(seconds):
    """The read retry's wait (a seam: tests replace it and never wait)."""
    time.sleep(seconds)


def read_bytes_retrying(path, *, attempts=READ_ATTEMPTS, delay=READ_DELAY_S):
    """Return the bytes of ``path``. An ``OSError`` on open or read is retried,
    ``attempts`` tries in all, ``delay`` seconds apart; the last one is re-raised.
    A read that works the first time is one open and no wait."""
    attempts = max(1, int(attempts))
    for attempt in range(attempts):
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except OSError:
            if attempt >= attempts - 1:
                raise
            _sleep(delay)


def decode_bom_text(raw):
    """Decode a hand-editable text file: a UTF-8 or UTF-16 byte-order mark is
    honoured and dropped; else UTF-8; else the locale encoding a plain ``open()``
    used. Raises ``UnicodeDecodeError`` when none of them fits. ASCII (every file
    the app writes itself, ``ensure_ascii=True``) decodes the same in all of them."""
    if raw.startswith(codecs.BOM_UTF8):
        return raw[len(codecs.BOM_UTF8):].decode("utf-8")
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode(locale.getpreferredencoding(False))


# A process-wide monotonic counter: combined with the pid it makes every temp
# file name unique per writer (see _unique_tmp). itertools.count().__next__ is
# atomic under the GIL, so concurrent threads never draw the same value.
_TMP_COUNTER = itertools.count()


def _unique_tmp(path: str) -> str:
    """Return a temp path sibling to ``path``, unique to THIS write call.

    Shape ``f"{path}.{pid}.{n}.tmp"``: the pid disambiguates separate processes
    (two app instances over a OneDrive-synced dir, or a frozen exe plus a dev
    run) and the monotonic counter disambiguates concurrent writers inside one
    process (the worker-thread + Tk-thread save race, finding A4). Two writers
    of the same ``path`` therefore never select the same temp file and cannot
    truncate each other's in-flight write; whichever calls ``os.replace`` last
    wins, and every replace is atomic, so the destination is still never
    observed partially written.

    (itertools.count + os.getpid over uuid4: the counter's next() is atomic
    under the GIL and cheaper than uuid, and the pid already supplies the
    cross-process uniqueness uuid would add — uuid's global uniqueness buys
    nothing extra here.)
    """
    return f"{path}.{os.getpid()}.{next(_TMP_COUNTER)}.tmp"


def atomic_write_json(path, data, *, indent=2, ensure_ascii=True, fsync=True):
    """Atomically write ``data`` as JSON to ``path``.

    The data is first written to a per-writer-unique temp file beside ``path``
    (see :func:`_unique_tmp`; in the same directory as ``path`` so that
    ``os.replace`` is an atomic rename on the same filesystem), flushed,
    optionally fsync'd to durable storage, and then moved into place. The
    replace is retried a few times on a transient Windows file lock (e.g.
    OneDrive/antivirus). The destination ``path`` is therefore never left in a
    partially-written state.

    Args:
        path: Destination file path.
        data: Any JSON-serializable object.
        indent: Indentation passed to ``json.dump`` (default 2).
        ensure_ascii: Passed to ``json.dump`` (default True).
        fsync: If True (default), ``os.fsync`` the file before replacing,
            providing a stronger durability guarantee at some I/O cost.

    Raises:
        Exception: Re-raises any error encountered while serializing or
            writing (e.g. ``TypeError`` for non-serializable data, or
            ``OSError`` for I/O failures). The temp file is removed first
            and the original ``path`` is left untouched.
    """
    tmp = _unique_tmp(path)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent, ensure_ascii=ensure_ascii)
            f.flush()
            if fsync:
                os.fsync(f.fileno())
        _replace_with_retry(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
