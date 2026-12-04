# log_dir_index.py
"""One shared, short-lived ``os.scandir`` snapshot of a log directory.

EVE's Chatlogs folder can hold tens of thousands of files. Several monitors
(chat, intel, the intel channel scans) each used to ``glob`` it and then call
``basename``/``stat`` per file - at startup all at once, which starved the
map render thread and the Tk thread of the GIL. ``snapshot`` enumerates the
directory once and hands every caller the same immutable listing.

Contract:

* ``*.txt`` glob parity: regular files only, extension matched
  case-insensitively, names starting with ``"."`` skipped. An entry whose
  ``stat()`` fails (deleted between readdir and stat) is left out.
* ``LogEntry.path`` is exactly ``os.path.join(logs_path, name)`` for the
  ``logs_path`` THIS caller passed (state sidecars are keyed by that
  spelling), even when another spelling of the same directory built the
  cached listing.
* The cache is keyed by ``os.path.normcase(os.path.abspath(logs_path))``. A
  listing is reused while it is younger than ``max_age_s`` AND the
  directory's ``st_mtime_ns`` still equals the value read just before it was
  enumerated - a file EVE creates bumps the directory mtime, so it shows up
  on the next call. ``max_age_s <= 0`` always rebuilds. A failed listing
  (``ok=False``) is never cached.
* The "racily clean" rule (git's name for it): Windows stamps a directory's
  mtime from a coarse clock (~15.6 ms tick), so two files created in one tick
  leave the mtime IDENTICAL, and a listing taken between them would look
  current forever. A listing whose directory mtime is within
  ``RACY_WINDOW_S`` BEFORE the wall-clock time the enumeration started
  (``is_racy``) is returned but never cached; the next call enumerates again
  until the mtime has aged out of the window. A directory mtime in the FUTURE
  (cloud-sync clock skew) is not racy: it caches normally, otherwise that
  directory would never cache again. The monitors' own directory-mtime gates
  use the same ``is_racy`` helper.
* One lock per directory: concurrent callers enumerate once; a caller that
  waited re-checks the cache before building (a racy listing was not cached,
  so a waiter then lists again - bounded by ``RACY_WINDOW_S``).

Pure stdlib, no Tk, no logging on the hot path.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import NamedTuple

__all__ = ["LogEntry", "DirSnapshot", "snapshot", "invalidate",
           "is_racy", "RACY_WINDOW_S"]

#: A directory mtime this close (seconds) before "now" may still be shared by
#: a file created after the read - see the module doc. Well above the
#: ~15.6 ms Windows tick, and wide enough for FAT's 2 s mtime granularity.
RACY_WINDOW_S = 2.0


class LogEntry(NamedTuple):
    name: str      # as enumerated
    lname: str     # name.lower(), computed once
    path: str      # os.path.join(logs_path, name) - exact spelling contract
    mtime: float   # DirEntry.stat().st_mtime
    size: int
    attrs: int     # st_file_attributes, 0 where absent (non-Windows)


@dataclass(frozen=True)
class DirSnapshot:
    logs_path: str
    ok: bool                     # False: dir missing / enumeration OSError
    entries: tuple[LogEntry, ...]


#: Monotonic clock; a module attribute so tests can drive the TTL.
_now = time.monotonic
#: Wall clock for the racy rule; a module attribute so tests can drive it.
_wall = time.time


def is_racy(dir_mtime: float | None, now_wall: float) -> bool:
    """True when ``dir_mtime`` (wall-clock seconds) lies within
    ``RACY_WINDOW_S`` at or before ``now_wall``: a file created right after
    the read could share that coarse mtime, so a listing - or a monitor's
    "directory unchanged" gate - keyed by it must not be trusted yet. A
    future mtime (clock skew) and ``None`` are not racy."""
    if dir_mtime is None:
        return False
    return 0.0 <= now_wall - dir_mtime < RACY_WINDOW_S


class _Cached:
    """One built listing plus its per-spelling views."""
    __slots__ = ("taken", "dir_mtime_ns", "views")

    def __init__(self, taken, dir_mtime_ns, snap):
        self.taken = taken
        self.dir_mtime_ns = dir_mtime_ns
        self.views = {snap.logs_path: snap}

    def view(self, logs_path):
        snap = self.views.get(logs_path)
        if snap is None:
            base = next(iter(self.views.values()))
            join = os.path.join
            snap = DirSnapshot(logs_path, True, tuple(
                e._replace(path=join(logs_path, e.name))
                for e in base.entries))
            self.views[logs_path] = snap
        return snap


_guard = threading.Lock()        # protects _cache and _locks
_cache: dict = {}                # key -> _Cached
_locks: dict = {}                # key -> threading.Lock


def _key(logs_path):
    return os.path.normcase(os.path.abspath(logs_path))


def _lock_for(key):
    with _guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.Lock()
        return lock


def _enumerate(logs_path):
    """List ``logs_path`` with glob ``*.txt`` parity; None on OSError."""
    join = os.path.join
    out = []
    append = out.append
    try:
        with os.scandir(logs_path) as it:
            for entry in it:
                name = entry.name
                if name[:1] == ".":
                    continue
                lname = name.lower()
                if not lname.endswith(".txt"):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                append(LogEntry(name, lname, join(logs_path, name),
                                st.st_mtime, st.st_size,
                                getattr(st, "st_file_attributes", 0) or 0))
    except OSError:
        return None
    return tuple(out)


def snapshot(logs_path: str, max_age_s: float = 5.0) -> DirSnapshot:
    """Return the ``*.txt`` listing of ``logs_path`` (see the module doc)."""
    key = _key(logs_path)
    with _lock_for(key):
        try:
            dir_mtime_ns = os.stat(logs_path).st_mtime_ns
        except OSError:
            with _guard:
                _cache.pop(key, None)
            return DirSnapshot(logs_path, False, ())
        if max_age_s > 0:
            with _guard:
                cached = _cache.get(key)
            if (cached is not None
                    and cached.dir_mtime_ns == dir_mtime_ns
                    and _now() - cached.taken < max_age_s):
                return cached.view(logs_path)
        taken = _now()
        # Racy rule: read the wall clock BEFORE enumerating. A directory mtime
        # this fresh may be shared by a file created after the listing, so the
        # listing is returned but never cached.
        racy = is_racy(dir_mtime_ns / 1e9, _wall())
        entries = _enumerate(logs_path)
        if entries is None:
            with _guard:
                _cache.pop(key, None)
            return DirSnapshot(logs_path, False, ())
        snap = DirSnapshot(logs_path, True, entries)
        with _guard:
            if racy:
                _cache.pop(key, None)
            else:
                _cache[key] = _Cached(taken, dir_mtime_ns, snap)
        return snap


def invalidate(logs_path: str | None = None) -> None:
    """Drop the cached listing of ``logs_path`` (any spelling), or all."""
    with _guard:
        if logs_path is None:
            _cache.clear()
        else:
            _cache.pop(_key(logs_path), None)
