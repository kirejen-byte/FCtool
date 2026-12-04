# log_dir_index.py
"""One shared, short-lived ``os.scandir`` snapshot of a log directory.

EVE's Chatlogs folder can hold tens of thousands of files. Several monitors
(chat, intel, the intel channel scans) each used to ``glob`` it and then call
``basename``/``stat`` per file - at startup all at once, which starved the
map render thread and the Tk thread of the GIL. ``snapshot`` enumerates the
directory once and hands every caller the same immutable listing.

Contract:

* Every ``*.txt`` log: regular files only, extension matched
  case-insensitively, names starting with ``"."`` INCLUDED. (``glob``'s
  ``*`` skips dot-names, so the monitors built on it never read a channel
  whose log names start with ``"."`` - while channel discovery listed it,
  so it could be picked and then never stream.) An entry whose ``stat()``
  fails (deleted between readdir and stat) is left out.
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
* Memory: a listing of a ~58k-file folder is ~27 MB, so it must not outlive
  its usefulness. EVERY ``snapshot`` call first sweeps out every cached
  listing (any directory, with all its per-spelling views) older than its
  keep time - ``max(max_age_s, DEFAULT_MAX_AGE_S)`` of the call that built it.
* The "racily clean" rule (git's name for it): Windows stamps a directory's
  mtime from a coarse clock (~15.6 ms tick), so two files created in one tick
  leave the mtime IDENTICAL, and a listing taken between them would look
  current forever. A listing whose directory mtime is within
  ``RACY_WINDOW_S`` of the wall-clock time the enumeration started
  (``is_racy``) is cached as RACY. A racy listing is served from the cache
  only to a caller that names a ``consumer`` (any object; the monitors pass
  themselves) which has NOT received that listing yet, and only while the
  directory mtime is unchanged and still racy at request time. So a
  consumer never gets the same racy listing twice and a file created in the
  racy tick is still found, though it can surface one poll LATER than when
  racy listings were never cached (a consumer may be handed a listing another
  consumer took before that file existed; its next poll then enumerates
  afresh - ``test_a_consumer_never_gets_the_same_racy_listing_twice``) -
  while the several monitors polling one folder share each racy enumeration
  instead of each enumerating on every poll (one build per poll round, not
  one per monitor).
  A caller without a ``consumer`` is never served a racy listing from the
  cache. Every consumer that receives a racy listing sees a racy mtime too,
  so its own gate records nothing and polls again; the first request after
  the window enumerates afresh. A slightly FUTURE mtime (an NTP step back,
  an SMB server's clock) is racy too; one at least ``RACY_WINDOW_S`` in the
  future (cloud-sync clock skew) is not, otherwise that directory would never
  cache again. The monitors' own directory-mtime gates use the same
  ``is_racy`` helper.
* One lock per directory: concurrent callers enumerate once, except inside a
  racy window, where a caller without a ``consumer`` is never served the
  cached listing and so enumerates again; a caller that waited re-checks the
  cache before building.

Pure stdlib, no Tk, no logging on the hot path.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import NamedTuple

__all__ = ["LogEntry", "DirSnapshot", "snapshot", "invalidate",
           "is_racy", "RACY_WINDOW_S", "DEFAULT_MAX_AGE_S"]

#: A directory mtime this close (seconds) to "now" may still be shared by a
#: file created after the read - see the module doc. Well above the ~15.6 ms
#: Windows tick, and wide enough for FAT's 2 s mtime granularity.
RACY_WINDOW_S = 2.0

#: ``snapshot``'s default TTL, and the shortest time a built listing is kept
#: before the sweep may drop it.
DEFAULT_MAX_AGE_S = 5.0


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
    ``RACY_WINDOW_S`` of ``now_wall``, on either side: a file created right
    after the read could share that coarse mtime, so a listing - or a
    monitor's "directory unchanged" gate - keyed by it must not be trusted
    yet. A slightly future mtime (an NTP step back, an SMB server's clock) is
    just as untrustworthy; one ``RACY_WINDOW_S`` or more in the future
    (cloud-sync clock skew) is not racy - otherwise that directory would
    rescan forever. ``None`` is not racy."""
    if dir_mtime is None:
        return False
    return abs(now_wall - dir_mtime) < RACY_WINDOW_S


class _Cached:
    """One built listing plus its per-spelling views."""
    __slots__ = ("taken", "dir_mtime_ns", "racy", "served", "keep_s", "views")

    def __init__(self, taken, dir_mtime_ns, racy, consumer, keep_s, snap):
        self.taken = taken
        self.dir_mtime_ns = dir_mtime_ns
        self.racy = racy          # served only while is_racy still holds
        # id()s of the consumers a RACY listing went to: never served twice to
        # one (a recycled id only costs that newcomer one extra enumeration).
        self.served = set() if consumer is None else {id(consumer)}
        self.keep_s = keep_s      # the sweep drops it this long after `taken`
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
    """The directory's lock - after sweeping out every expired listing (of
    ANY directory), so a listing never outlives its keep time by more than
    the gap to the next ``snapshot`` call."""
    with _guard:
        now = _now()
        expired = [k for k, c in _cache.items() if now - c.taken >= c.keep_s]
        for k in expired:
            del _cache[k]
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.Lock()
        return lock


def _enumerate(logs_path):
    """List the ``*.txt`` regular files of ``logs_path`` (dot-names
    included); None on OSError."""
    join = os.path.join
    out = []
    append = out.append
    try:
        with os.scandir(logs_path) as it:
            for entry in it:
                name = entry.name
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


def snapshot(logs_path: str, max_age_s: float = DEFAULT_MAX_AGE_S, *,
             consumer: object = None) -> DirSnapshot:
    """Return the ``*.txt`` listing of ``logs_path`` (see the module doc).

    ``consumer`` identifies a repeat caller (a monitor passes itself) so a
    racy listing can be shared with OTHER consumers without ever being served
    twice to the same one."""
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
                if not cached.racy:
                    return cached.view(logs_path)
                # A RACY listing: only to a consumer that has not had it yet,
                # and only while the (unchanged) mtime is still racy NOW - the
                # first request after the window enumerates again.
                if (consumer is not None
                        and id(consumer) not in cached.served
                        and is_racy(dir_mtime_ns / 1e9, _wall())):
                    cached.served.add(id(consumer))
                    return cached.view(logs_path)
        taken = _now()
        # Racy rule: read the wall clock BEFORE enumerating. A directory mtime
        # this fresh may be shared by a file created after the listing.
        racy = is_racy(dir_mtime_ns / 1e9, _wall())
        entries = _enumerate(logs_path)
        if entries is None:
            with _guard:
                _cache.pop(key, None)
            return DirSnapshot(logs_path, False, ())
        snap = DirSnapshot(logs_path, True, entries)
        with _guard:
            _cache[key] = _Cached(taken, dir_mtime_ns, racy, consumer,
                                  max(max_age_s, DEFAULT_MAX_AGE_S), snap)
        return snap


def invalidate(logs_path: str | None = None) -> None:
    """Drop the cached listing of ``logs_path`` (any spelling), or all."""
    with _guard:
        if logs_path is None:
            _cache.clear()
        else:
            _cache.pop(_key(logs_path), None)
