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
* One lock per directory: concurrent callers enumerate once; a caller that
  waited re-checks the cache before building.

Pure stdlib, no Tk, no logging on the hot path.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import NamedTuple

__all__ = ["LogEntry", "DirSnapshot", "snapshot", "invalidate"]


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
        entries = _enumerate(logs_path)
        if entries is None:
            with _guard:
                _cache.pop(key, None)
            return DirSnapshot(logs_path, False, ())
        snap = DirSnapshot(logs_path, True, entries)
        with _guard:
            _cache[key] = _Cached(taken, dir_mtime_ns, snap)
        return snap


def invalidate(logs_path: str | None = None) -> None:
    """Drop the cached listing of ``logs_path`` (any spelling), or all."""
    with _guard:
        if logs_path is None:
            _cache.clear()
        else:
            _cache.pop(_key(logs_path), None)
