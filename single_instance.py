"""One FCTool per Windows logon session.

Without this, a second FCTool.exe (the opt-in Startup shortcut plus a manual launch, two
shortcuts, two install folders) boots fully: it builds its own preview tile for every EVE
client at the same saved spots, fights the first one over the global hotkeys ("in use by
another application") and over ``config.json`` (the last close wins). The conflict is over
the same EVE windows and the same hotkeys, so the scope is the LOGON SESSION, whatever folder
the exe runs from: a named mutex in the ``Local\\`` namespace with a fixed name.

How the second launch finds the first window. The root title changes at run time ("FCTool -
Fleet Commander Assistant", ">>> FLEET READY! <<<", ...), so nothing here matches a title.
The lock owner publishes ``(pid, root hwnd)`` in a small named shared-memory block
(``Local\\FCTool.SingleInstance.Owner``, paging-file backed). Shared memory and not a pid file
beside the config because the scope is the session, not the folder: a file in ``app_dir()``
is invisible to a copy installed somewhere else, and a file outlives a crash while the
mapping dies with its last handle. The reader takes the published root hwnd (resolved to its
top-level ancestor at READ time: published before the root's first map, ``wm frame`` still
names Tk's inner child window, and only the reader runs late enough to see the wrapper) when
it is still a visible window of that pid, else the first visible, unowned, non-tool-window
``TkTopLevel`` window of that pid (the preview tiles are tool windows), restores it when
minimised and asks for the foreground. Anything that fails there ends in a native
``MessageBoxW`` (``ALREADY_RUNNING_TEXT``) - no Tk window is ever created by the second
process.

Fail OPEN: an unexpected error while TAKING the lock lets the launch boot as before (and is
logged). Once the lock is known to be held by someone else, a failure to focus or to show the
message still ends the launch - a second FCTool is the bug this module exists for.

Restart hand-offs (``fc_gui.main``): the self-update relaunch (``self_update.
relaunch_and_watch``, whose old process stays alive watching the new exe) and the plain
restart (``app_restart.relaunch``) both run AFTER ``release()`` in ``main()``'s ``finally``.
``claim`` also polls for ``ACQUIRE_WAIT_S`` while the holder shows no window (still booting)
and for ``CLOSING_WAIT_S`` while the holder says it is closing - ``FCToolGUI._on_close`` is wrapped
in :func:`guard_close`, which calls :func:`mark_closing` first (the record's window becomes
``CLOSING_HWND``) and :func:`unmark_closing` when a failed close leaves the window open - so
a launch that lands during a close waits for the lock instead of focusing a window about to vanish
and leaving nobody running. After focusing a live window it watches the holder for
``RECHECK_S`` (a close that began a moment after the record was read). A launch next to a
running FCTool focuses it and leaves.

The update child (``fc_gui.main`` -> :func:`settle`): a refused start that the updater is
watching stays alive (``group_boot.await_update_verdict``) until the update's verdict is
in, and claims again - and boots - when the FCTool that won the lock dies first
(:func:`lock_gone`): it never outlives the process it stands in for.

Scoped locks (``SCOPE_ENV``, ``FCTOOL_INSTANCE_SCOPE``). When that environment variable holds
a non-empty value, a sanitised copy of it is appended to BOTH object names (``names()``), so
the process meets only other processes with the same scope - never the owner's live FCTool.
Release smokes of a frozen build and dev runs next to a live app set it; ``tests/conftest.py``
sets it per test process. Unset or empty = the shipped names. The updater's and the plain
restart's relaunches copy the environment, so a scoped app restarts into the same scope.

The group boot hook asks :func:`held_elsewhere` - a probe that opens the existing mutex and
reads the owner record, never takes the lock and never waits - so a launch that is about to
be refused does not apply a staged group import first.

Stdlib + ctypes only; on a platform without Win32 every call is a no-op that "acquires".
``release`` must run on the thread that called ``claim`` (a mutex is owned by a thread);
``fc_gui.main`` does both on the main thread. The OS releases the mutex when its owner dies -
that is the backstop, not the plan.
"""

import functools
import logging
import os
import struct
import sys
import time

log = logging.getLogger(__name__)

#: The lock: one FCTool per logon session, any install folder.
MUTEX_NAME = "Local\\FCTool.SingleInstance"
#: Where the lock owner publishes ``(pid, root hwnd)`` for a second launch to read.
MAPPING_NAME = "Local\\FCTool.SingleInstance.Owner"
#: How long a launch keeps trying while the holder shows no window to focus.
ACQUIRE_WAIT_S = 5.0
POLL_S = 0.25
#: How long a launch waits for a holder that said it is closing (``mark_closing``) to let go.
#: A close that takes longer than this is a hung close: the user is told, Task Manager named.
CLOSING_WAIT_S = 30.0
#: After focusing the holder, how long a launch keeps an eye on it: a holder that starts to
#: close (or lets go) in that moment is waited for, not left behind with nobody running.
RECHECK_S = 1.0
#: How often a refused start may claim again after the FCTool it stood in for died
#: (:func:`settle`).
SETTLE_ROUNDS = 3

#: Set to a non-empty value to use a lock of its own (module docstring, "Scoped locks").
SCOPE_ENV = "FCTOOL_INSTANCE_SCOPE"
_SCOPE_MAX = 64                         # characters of the sanitised scope that are kept
_SCOPE_JOIN = ".scope."                 # never equal to ".Owner": a scoped mutex name can
                                        # never be the (unscoped) mapping name

TITLE = "FCTool"
ALREADY_RUNNING_TEXT = ("FCTool is already running. If you can't see it, end FCTool.exe in "
                        "Task Manager.")
PILOT_TITLE = "FCToolPilot"
PILOT_ALREADY_RUNNING_TEXT = ("FCToolPilot is already running. If you can't see it, end "
                              "FCToolPilot.exe in Task Manager.")

TK_ROOT_CLASS = "TkTopLevel"

_RECORD = struct.Struct("<IIQ")         # magic, pid, root hwnd
_MAGIC = 0x46435449                     # "FCTI"
#: The hwnd field while the holder is closing (``mark_closing``) - no window to focus.
CLOSING_HWND = 0xFFFFFFFFFFFFFFFF

_held = None                            # the live _Hold while this process owns the lock


class _Hold:
    """What this process keeps while it owns the lock: the mutex and the owner record."""

    __slots__ = ("api", "mutex", "record")

    def __init__(self, api, mutex, record):
        self.api = api
        self.mutex = mutex
        self.record = record


class WindowInfo:
    """One top-level window as :func:`pick_window` sees it."""

    __slots__ = ("hwnd", "pid", "cls", "visible", "owned", "tool")

    def __init__(self, hwnd, pid, cls, visible=True, owned=False, tool=False):
        self.hwnd = hwnd
        self.pid = pid
        self.cls = cls
        self.visible = visible
        self.owned = owned
        self.tool = tool


def pick_window(pid, hint, windows):
    """The window of ``pid`` to bring forward, or ``None``.

    ``hint`` (the published root hwnd) wins while it is still a visible window of ``pid``;
    otherwise the first visible, unowned, non-tool-window Tk top level of ``pid``. A preview
    tile or an info tile (tool windows) is never the answer: focusing one would not show the
    user the app.
    """
    if not pid:
        return None
    mine = [w for w in windows if w.pid == pid and w.visible]
    if hint:
        for w in mine:
            if w.hwnd == hint:
                return w.hwnd
    for w in mine:
        if w.cls == TK_ROOT_CLASS and not w.owned and not w.tool:
            return w.hwnd
    return None


def claim(*, api=None, wait_s=None, poll_s=None, sleep=time.sleep, now=time.monotonic,
          pid=None, closing_wait_s=None, recheck_s=None) -> bool:
    """Take the session lock. ``True``: boot (we own it, or the guard failed open).
    ``False``: another FCTool runs and has been focused or announced - exit with code 0 and
    create no window. Never raises.

    The holder's record decides how long this waits. A window to focus: focus it, then
    watch the holder for ``recheck_s`` - if it starts closing or lets go in that moment,
    keep trying instead of leaving nobody running. A holder that is closing
    (:func:`mark_closing`): no focus, wait up to ``closing_wait_s`` for it to let go. A
    holder with no window yet (booting) or no record: ``wait_s``. Then the user is told."""
    global _held
    try:
        if api is None:
            api = _default_api()
            if api is not None and _scope_suffix():
                log.info("[single-instance] scoped lock %s (%s is set)", api.mutex_name,
                         SCOPE_ENV)
        if api is None:
            return True                 # no Win32 here: nothing to guard
        if _held is not None:
            return True                 # this process already owns it
        me = os.getpid() if pid is None else pid
        wait = ACQUIRE_WAIT_S if wait_s is None else max(0.0, float(wait_s))
        step = POLL_S if poll_s is None else max(0.01, float(poll_s))
        closing_wait = (CLOSING_WAIT_S if closing_wait_s is None
                        else max(0.0, float(closing_wait_s)))
        recheck = RECHECK_S if recheck_s is None else max(0.0, float(recheck_s))
        deadline = now() + wait
        budget = int(wait / step) + 2   # a stubbed clock that never moves cannot hang us
    except Exception as exc:
        log.warning("[single-instance] guard skipped (%s: %s)", type(exc).__name__, exc)
        return True

    owner = None
    extended = False
    tries = 0
    while tries < budget:
        tries += 1
        try:
            mutex = api.take()
        except Exception as exc:
            log.warning("[single-instance] guard skipped (%s: %s)", type(exc).__name__, exc)
            return True
        if mutex is not None:
            record = None
            try:
                record = api.publish(me)
            except Exception as exc:
                log.warning("[single-instance] owner record not published (%s: %s)",
                            type(exc).__name__, exc)
            else:
                if record is None:
                    log.warning("[single-instance] owner record not published (no shared "
                                "memory) - a second launch cannot find this window")
            _held = _Hold(api, mutex, record)
            log.info("[single-instance] lock acquired (pid %s)", me)
            return True
        owner, hwnd, closing = _owner_window(api)
        if hwnd and not closing:
            log.info("[single-instance] already running -> focusing pid %s", owner)
            if not _focus(api, hwnd):
                _tell(api)
                return False
            if _still_held(api, sleep, step, recheck):
                return False
            closing = True              # it began to close / let go: wait for it below
        if closing and not extended:
            extended = True
            log.info("[single-instance] pid %s is closing -> waiting up to %.0f s for it",
                     owner, closing_wait)
            close_log_files()           # the closing FCTool may roll its log over
            try:
                deadline = max(deadline, now() + closing_wait)
            except Exception:
                pass
            budget = max(budget, tries + int(closing_wait / step) + 2)
        try:
            if now() >= deadline:
                break
        except Exception:
            break
        try:
            sleep(step)
        except Exception:
            pass

    log.info("[single-instance] already running (pid %s), no window to focus -> telling "
             "the user", owner if owner else "unknown")
    _tell(api)
    return False


def settle(stand_in=None, *, rounds=SETTLE_ROUNDS) -> bool:
    """``fc_gui.main()``'s whole guard: ``True`` - boot; ``False`` - leave with exit code 0
    and no window. Never raises (anything unexpected from :func:`claim` fails OPEN).

    A refused start lets go of its log files (:func:`close_log_files`) and then asks
    ``stand_in()`` - ``group_boot.await_update_verdict``, which keeps the updater's watched
    child alive until the update's verdict is in. ``"winner_gone"`` from it means the FCTool
    that won the lock died before that verdict: this start must not outlive it as a
    stand-in, so it claims again and, when it wins, boots - being the update's child, it
    then reports ``booted`` itself (a healthy update stays) or dies (the watcher rolls the
    broken build back). At most ``rounds`` claims.

    Accepted, deliberately (review N3): while the marker still says ``launched``, a refused
    start waiting here comes up when the user closes the FCTool that holds the lock, so
    FCTool reappears after a close. There are never two at once: it boots only once it holds
    the lock. That start is either the update's child (the winner was closed before it
    reported ``booted``) or an ordinary start that cannot be told from one, because a fresh
    ``launched`` marker has no live watcher (a failed ``mark_booted``, or a winner of another
    version). It is rare, and accepted over keeping a broken update or rolling back a
    healthy one. Accepted (review N5): the worst case
    is ``rounds`` x (the claim's waits + the verdict wait), a few minutes of an invisible
    process that ends on its own."""
    for _ in range(max(1, int(rounds))):
        try:
            if claim():
                return True
        except Exception:
            return True
        close_log_files()
        try:
            verdict = stand_in() if callable(stand_in) else "not_watched"
        except Exception:
            verdict = "error"
        if verdict != "not_watched":
            log.info("[single-instance] refused update child, verdict: %s", verdict)
        if verdict != "winner_gone":
            return False
        log.info("[single-instance] the FCTool that won the lock is gone -> claiming again")
    return False


def mark_closing() -> None:
    """Tell later launches that this FCTool is closing: the owner record's window becomes
    ``CLOSING_HWND``, so a launch landing while the window tears down waits for the lock
    (``CLOSING_WAIT_S``) instead of focusing a window about to vanish and leaving nobody
    running. Call it first thing in the close path, on the Tk thread. Never raises; a no-op
    without the lock or a record."""
    try:
        hold = _held
        if hold is None or hold.record is None:
            return
        hold.api.set_window(hold.record, CLOSING_HWND)
    except Exception as exc:
        log.debug("[single-instance] closing not published (%s: %s)", type(exc).__name__, exc)


def unmark_closing(root) -> None:
    """Undo :func:`mark_closing` after a close that FAILED with ``root`` still alive: the
    record names the live window again (``0`` - "find it" - when its hwnd cannot be read),
    so later launches focus it instead of waiting ``CLOSING_WAIT_S`` for a close that is
    not happening. Nothing when the root is gone or this process holds no lock. Never
    raises."""
    try:
        hold = _held
        if hold is None or hold.record is None or root is None:
            return
        if not root.winfo_exists():
            return
    except Exception:
        return
    try:
        hwnd = int(str(root.wm_frame()), 0)
    except Exception:
        hwnd = 0
    try:
        hold.api.set_window(hold.record, hwnd or 0)
    except Exception as exc:
        log.debug("[single-instance] closing not undone (%s: %s)", type(exc).__name__, exc)


def guard_close(close):
    """Decorator for the app's close method (``FCToolGUI._on_close``). Before the close
    runs: :func:`mark_closing`. When the close RAISES and the instance's ``root`` still
    exists - a failed close leaves the app open (``_restart_app`` re-raises on purpose, a
    Tk protocol callback only reports it) - :func:`unmark_closing` puts the live window
    back in the record before the exception goes on. It never swallows anything."""
    @functools.wraps(close)
    def closing(self, *args, **kwargs):
        mark_closing()
        try:
            return close(self, *args, **kwargs)
        except BaseException:
            unmark_closing(getattr(self, "root", None))
            raise

    return closing


def lock_gone(*, api=None) -> bool:
    """Has the lock's mutex vanished - every process that held a handle on it is gone?
    ``True`` ONLY when Windows answers "no such object"; a mutex that exists (also one an
    elevated holder keeps from us), no Win32, and every failure are ``False``: the caller
    (the update child standing in for the winner) must never leave on a guess. Never
    raises, never logs, never creates or takes the mutex."""
    try:
        if api is None:
            api = _default_api()
        if api is None:
            return False
        return api.gone() is True
    except Exception:
        return False


def close_log_files() -> None:
    """Let go of every log FILE the root logger has open: flush and close the stream of each
    APPEND-mode ``logging.FileHandler`` (``RotatingFileHandler`` included) and leave the
    handler in place - it opens its file again (append mode) at its next record. A handler
    of any other mode is left alone: reopening a ``"w"`` handler would truncate its file. A
    refused start calls it before it waits or shows its message box, so the running FCTool
    can roll ``fctool.log`` over meanwhile. Never raises."""
    try:
        handlers = list(logging.getLogger().handlers)
    except Exception:
        return
    for handler in handlers:
        if not isinstance(handler, logging.FileHandler):
            continue
        if not str(getattr(handler, "mode", "")).startswith("a"):
            continue
        try:
            handler.acquire()
            try:
                stream, handler.stream = handler.stream, None
                if stream is not None:
                    stream.flush()
                    stream.close()
            finally:
                handler.release()
        except Exception:
            pass


def publish_window(root) -> None:
    """Record the Tk root's wrapper hwnd for a later launch to focus. Call it on the Tk
    thread once the root exists. Never raises; a no-op when this process holds no lock."""
    try:
        hold = _held
        if hold is None or hold.record is None or root is None:
            return
        hwnd = int(str(root.wm_frame()), 0)
        if hwnd:
            hold.api.set_window(hold.record, hwnd)
    except Exception as exc:
        log.debug("[single-instance] window not published (%s: %s)", type(exc).__name__, exc)


def release() -> None:
    """Let go of the lock (idempotent, never raises, never logs - it runs on the way out,
    around ``logging.shutdown()``). Must run before any relaunch of FCTool."""
    global _held
    hold, _held = _held, None
    if hold is None:
        return
    try:
        if hold.record is not None:
            hold.api.unpublish(hold.record)
    except Exception:
        pass
    try:
        hold.api.drop(hold.mutex)
    except Exception:
        pass


def held() -> bool:
    """Whether this process owns the lock right now."""
    return _held is not None


def held_elsewhere(*, api=None, pid=None) -> bool:
    """Does ANOTHER live FCTool (same scope) own the lock right now? A probe for the group
    boot hook, which runs before :func:`claim`: it opens the existing mutex without taking
    it and reads the owner record - it never creates the mutex, never owns it and never
    waits. ``True`` only when the mutex exists AND the owner record names a process other
    than this one; anything else, a failure included, is ``False`` (fail open: "not held"
    lets the start go on exactly as without the probe). Never raises, never logs."""
    try:
        if _held is not None:
            return False                # we own it ourselves
        if api is None:
            api = _default_api()
        if api is None:
            return False
        if not api.exists():
            return False
        owner = api.read_owner()
        if not owner:
            return False
        me = os.getpid() if pid is None else pid
        return bool(owner[0]) and owner[0] != me
    except Exception:
        return False


def names(environ=None):
    """``(mutex name, mapping name)`` this process uses: the module-level names (tests may
    re-point them), each with ``.scope.<scope>`` appended while ``SCOPE_ENV`` is set."""
    suffix = _scope_suffix(environ)
    if not suffix:
        return MUTEX_NAME, MAPPING_NAME
    return MUTEX_NAME + _SCOPE_JOIN + suffix, MAPPING_NAME + _SCOPE_JOIN + suffix


# -- helpers -------------------------------------------------------------------------------

def _owner_window(api):
    """``(owner pid or None, hwnd to focus or None, closing)``; never raises."""
    try:
        owner = api.read_owner()
    except Exception:
        return None, None, False
    if not owner:
        return None, None, False
    pid, hint = owner
    if hint == CLOSING_HWND:
        return pid, None, True
    if hint:
        # Published before the root's first map, the hint is Tk's inner child window: the
        # top-level wrapper it sits in now is the window to focus (module docstring).
        try:
            hint = api.root_of(hint) or hint
        except Exception:
            pass
    try:
        return pid, pick_window(pid, hint, api.windows_of(pid)), False
    except Exception:
        return pid, None, False


def _still_held(api, sleep, step, recheck) -> bool:
    """After a focus: does the holder still hold, not closing, for ``recheck`` seconds?
    ``False`` as soon as its record is gone or says closing. A record that cannot be read
    counts as "still held" - the old answer, never a reason to boot a second FCTool."""
    for _ in range(int(recheck / step)):
        try:
            sleep(step)
        except Exception:
            pass
        try:
            owner = api.read_owner()
        except Exception:
            continue
        if not owner or owner[1] == CLOSING_HWND:
            return False
    return True


def _focus(api, hwnd) -> bool:
    try:
        return bool(api.focus(hwnd))
    except Exception:
        return False


def _tell(api) -> None:
    close_log_files()                   # the box may stay up for hours
    try:
        if _scope_suffix() == "pilot":
            api.message_box(PILOT_ALREADY_RUNNING_TEXT, PILOT_TITLE)
        else:
            api.message_box(ALREADY_RUNNING_TEXT, TITLE)
    except Exception as exc:
        log.debug("[single-instance] message box failed (%s: %s)", type(exc).__name__, exc)


def _scope_suffix(environ=None) -> str:
    """The sanitised ``SCOPE_ENV`` value, or ``""`` when it is unset or empty. Only ASCII
    letters, digits, ``.``, ``_`` and ``-`` are kept as they are (anything else becomes
    ``_``: a ``\\`` would leave the ``Local\\`` namespace), at most ``_SCOPE_MAX`` of them.
    A value that cannot be read counts as unset."""
    try:
        source = os.environ if environ is None else environ
        raw = source.get(SCOPE_ENV)
    except Exception:
        return ""
    if not isinstance(raw, str) or not raw:
        return ""
    return "".join(ch if ch.isascii() and (ch.isalnum() or ch in "._-") else "_"
                   for ch in raw[:_SCOPE_MAX])


def _default_api():
    """The real Win32 seam with :func:`names` (the CURRENT module-level names, scoped), or
    ``None`` off Windows."""
    if sys.platform != "win32":
        return None
    return Win32Api(*names())


# -- Win32 -----------------------------------------------------------------------------------

_WAIT_OBJECT_0 = 0x00
_WAIT_ABANDONED = 0x80                  # its last owner died holding it: it is ours now
_WAIT_TIMEOUT = 0x102                   # the ONLY answer that means "someone else owns it"
_SYNCHRONIZE = 0x00100000
_ERROR_ACCESS_DENIED = 5                # OpenMutexW: it exists, we may not open it
_ERROR_FILE_NOT_FOUND = 2               # OpenMutexW: no such object - every holder is gone
_GA_ROOT = 2
_PAGE_READWRITE = 0x04
_FILE_MAP_WRITE = 0x02
_FILE_MAP_READ = 0x04
_GW_OWNER = 4
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_SW_RESTORE = 9
_MB_FLAGS = 0x00000040 | 0x00010000 | 0x00040000   # ICONINFORMATION | SETFOREGROUND | TOPMOST


class Win32Api:
    """The real seam: named mutex, owner record in shared memory, window lookup, focus and
    the native message box. Every method may raise; :func:`claim` decides what that means."""

    def __init__(self, mutex_name, mapping_name):
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self.mutex_name = mutex_name
        self.mapping_name = mapping_name
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        H = wintypes.HANDLE
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = H
        k32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        k32.OpenMutexW.restype = H
        k32.WaitForSingleObject.argtypes = [H, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.ReleaseMutex.argtypes = [H]
        k32.ReleaseMutex.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [H]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CreateFileMappingW.argtypes = [H, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                           wintypes.DWORD, wintypes.LPCWSTR]
        k32.CreateFileMappingW.restype = H
        k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        k32.OpenFileMappingW.restype = H
        k32.MapViewOfFile.argtypes = [H, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                      ctypes.c_size_t]
        k32.MapViewOfFile.restype = ctypes.c_void_p
        k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
        k32.UnmapViewOfFile.restype = wintypes.BOOL
        self._enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        u32.EnumWindows.argtypes = [self._enum_proc, wintypes.LPARAM]
        u32.EnumWindows.restype = wintypes.BOOL
        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetWindowThreadProcessId.restype = wintypes.DWORD
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetClassNameW.restype = ctypes.c_int
        u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        u32.GetWindow.restype = wintypes.HWND
        u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u32.GetAncestor.restype = wintypes.HWND
        u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.GetWindowLongW.restype = wintypes.LONG
        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL
        u32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindowAsync.restype = wintypes.BOOL
        u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        u32.SetForegroundWindow.restype = wintypes.BOOL
        u32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                    wintypes.UINT]
        u32.MessageBoxW.restype = ctypes.c_int
        self._k32 = k32
        self._u32 = u32

    # the lock
    def take(self):
        """A handle on the mutex owned by this thread, or ``None``: someone else owns it
        (``WAIT_TIMEOUT``, and nothing else, means that). Never waits. Any other answer -
        ``WAIT_FAILED`` above all - raises, so :func:`claim` fails OPEN instead of refusing
        every launch for good."""
        handle = self._k32.CreateMutexW(None, False, self.mutex_name)
        if not handle:
            raise OSError(self._ctypes.get_last_error(), "CreateMutexW failed")
        answer = self._k32.WaitForSingleObject(handle, 0)
        if answer == _WAIT_OBJECT_0:
            return handle
        if answer == _WAIT_ABANDONED:
            log.info("[single-instance] lock taken over from an owner that died holding it")
            return handle
        error = self._ctypes.get_last_error()
        self._k32.CloseHandle(handle)
        if answer == _WAIT_TIMEOUT:
            return None
        raise OSError(error, "WaitForSingleObject answered 0x%X" % (answer & 0xFFFFFFFF))

    def exists(self):
        """Does the mutex exist (someone holds a handle on it)? Opens it WITHOUT taking it
        and closes it again; never creates it."""
        handle = self._k32.OpenMutexW(_SYNCHRONIZE, False, self.mutex_name)
        if handle:
            self._k32.CloseHandle(handle)
            return True
        return self._ctypes.get_last_error() == _ERROR_ACCESS_DENIED

    def gone(self):
        """``True`` only when the mutex does not exist (no process holds a handle on it).
        Never creates it."""
        handle = self._k32.OpenMutexW(_SYNCHRONIZE, False, self.mutex_name)
        if handle:
            self._k32.CloseHandle(handle)
            return False
        return self._ctypes.get_last_error() == _ERROR_FILE_NOT_FOUND

    def drop(self, handle):
        self._k32.ReleaseMutex(handle)
        self._k32.CloseHandle(handle)

    # the owner record
    def publish(self, pid):
        invalid = self._ctypes.c_void_p(-1).value
        mapping = self._k32.CreateFileMappingW(invalid, None, _PAGE_READWRITE, 0,
                                               _RECORD.size, self.mapping_name)
        if not mapping:
            return None
        view = self._k32.MapViewOfFile(mapping, _FILE_MAP_WRITE, 0, 0, _RECORD.size)
        if not view:
            self._k32.CloseHandle(mapping)
            return None
        data = _RECORD.pack(_MAGIC, int(pid) & 0xFFFFFFFF, 0)
        self._ctypes.memmove(view, data, _RECORD.size)
        return (mapping, view, int(pid))

    def set_window(self, record, hwnd):
        mapping, view, pid = record
        data = _RECORD.pack(_MAGIC, pid & 0xFFFFFFFF, int(hwnd) & 0xFFFFFFFFFFFFFFFF)
        self._ctypes.memmove(view, data, _RECORD.size)

    def unpublish(self, record):
        mapping, view, _pid = record
        try:
            self._ctypes.memmove(view, b"\0" * _RECORD.size, _RECORD.size)
        finally:
            self._k32.UnmapViewOfFile(view)
            self._k32.CloseHandle(mapping)

    def read_owner(self):
        """``(pid, hwnd)`` from the owner record, or ``None``."""
        mapping = self._k32.OpenFileMappingW(_FILE_MAP_READ, False, self.mapping_name)
        if not mapping:
            return None
        try:
            view = self._k32.MapViewOfFile(mapping, _FILE_MAP_READ, 0, 0, _RECORD.size)
            if not view:
                return None
            try:
                magic, pid, hwnd = _RECORD.unpack(self._ctypes.string_at(view, _RECORD.size))
            finally:
                self._k32.UnmapViewOfFile(view)
        finally:
            self._k32.CloseHandle(mapping)
        if magic != _MAGIC or not pid:
            return None
        return pid, hwnd

    # the window
    def windows_of(self, pid):
        ctypes = self._ctypes
        from ctypes import wintypes

        u32 = self._u32
        found = []

        def visit(hwnd, _lparam):
            try:
                owner_pid = wintypes.DWORD(0)
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
                if owner_pid.value == pid:
                    buf = ctypes.create_unicode_buffer(64)
                    u32.GetClassNameW(hwnd, buf, 64)
                    found.append(WindowInfo(
                        hwnd=int(hwnd), pid=pid, cls=buf.value,
                        visible=bool(u32.IsWindowVisible(hwnd)),
                        owned=bool(u32.GetWindow(hwnd, _GW_OWNER)),
                        tool=bool(u32.GetWindowLongW(hwnd, _GWL_EXSTYLE) & _WS_EX_TOOLWINDOW)))
            except Exception:
                pass
            return True

        u32.EnumWindows(self._enum_proc(visit), 0)
        return found

    def root_of(self, hwnd):
        """The top-level window ``hwnd`` sits in (itself when it is one), or ``0``."""
        return int(self._u32.GetAncestor(hwnd, _GA_ROOT) or 0)

    def focus(self, hwnd):
        """Restore a minimised window (asynchronously: a busy target must not hang this
        launch) and ask for the foreground. ``True`` when Windows granted it."""
        u32 = self._u32
        if u32.IsIconic(hwnd):
            u32.ShowWindowAsync(hwnd, _SW_RESTORE)
        return bool(u32.SetForegroundWindow(hwnd))

    def message_box(self, text, title):
        self._u32.MessageBoxW(None, text, title, _MB_FLAGS)
