"""The main window reopens where it was closed: position, size, maximized state.

Saved as one block in config.json, absent until the user first moves the window::

    "main_window": {"x": 100, "y": 80, "width": 1200, "height": 900, "maximized": false}

``x`` / ``y`` are the frame's top left corner and ``width`` / ``height`` the client
area: exactly the four numbers of a Tk geometry string, in physical pixels. Tk sets and
reports that same mix, so what is read at close is what is asked for at the next start
and the window cannot creep by the size of its frame. While the window is maximized the
four numbers stay those of the last NORMAL rectangle (Tk reports the maximized size
then), so un-maximizing after a restart gives the old size back.

Rules
-----
* The spot is kept exactly as long as the title bar can still be grabbed on some
  monitor. Judged per monitor: the box around all monitors has holes in it. Otherwise
  the window opens whole on the primary monitor, shrunk to fit.
* A start never writes. What the window looks like when it first appears is the
  baseline, and only a difference from it is saved - so a monitor that is unplugged
  for one evening does not cost the user the spot on it.
* Minimized and withdrawn say nothing about where the window belongs (Windows parks a
  minimized window near -32000): the last look before that counts.
* Nothing here may stop FCTool from starting or closing. Without a usable block, or
  without a monitor list (Linux), the window opens at the caller's default.

Main thread only. fc_gui holds three lines of wiring: the import, ``attach`` after the
config is loaded, ``flush`` when the window closes.
"""
from __future__ import annotations

from typing import NamedTuple

import monitor_pin
import ui_helpers
from app_log import get_logger

log = get_logger(__name__)

# Deliberately not in DEFAULT_CONFIG (no block = never moved) and in no group item: the
# spot belongs to this PC's monitors.
CONFIG_KEY = "main_window"
DEBOUNCE_MS = 1000

# A top-level window's frame at 96 dpi (measured, Windows 11): what it adds to the
# client size, and where its title bar can be grabbed. The rest scales with the dpi.
FRAME_W, FRAME_H = 16, 39           # 8 px borders; 31 px title bar + 8 px border
_BORDER, _TITLE_H = 8, 31
_CAPTION_BUTTONS = 150              # minimize / maximize / close do not drag the window
_GRAB_W, _GRAB_H = 100, 16          # this much title bar on one monitor is enough

_MAX_COORD = 30000                  # beyond any desktop, short of the -32000 parking spot
_BINDTAG = "FCToolWindowPlacement"


class Placement(NamedTuple):
    x: int
    y: int
    width: int
    height: int
    maximized: bool = False


# -- pure rules -----------------------------------------------------------------------
def normalize(block) -> Placement | None:
    """The saved block as a Placement, or None for anything unusable."""
    if not isinstance(block, dict):
        return None
    values = [block.get(key) for key in ("x", "y", "width", "height")]
    # type(), not isinstance(): True is an int to isinstance.
    if any(type(v) is not int or abs(v) > _MAX_COORD for v in values):
        return None
    if values[2] <= 0 or values[3] <= 0:
        return None
    return Placement(*values, maximized=block.get("maximized") is True)


def _edges(p) -> tuple:
    return (p.x, p.y, p.x + p.width, p.y + p.height)


def _room(monitor, scale) -> tuple:
    """The largest client size whose whole frame fits the monitor's work area."""
    w, h = monitor.work_size
    return (max(1, w - round(FRAME_W * scale)), max(1, h - round(FRAME_H * scale)))


def _grab_width(p, monitor, scale) -> int:
    """How many pixels of draggable title bar show on ``monitor`` (0 = out of reach).
    The WORK area: a title bar under the taskbar cannot be grabbed either."""
    l, t, r, b = monitor.work
    if min(p.y + _TITLE_H * scale, b) - max(p.y, t) < _GRAB_H * scale:
        return 0
    left = p.x + _BORDER * scale
    right = p.x + p.width - _CAPTION_BUTTONS * scale
    shown = min(right, r) - max(left, l)
    return shown if shown >= _GRAB_W * scale else 0


def _fit(p, monitor, min_size, scale) -> Placement:
    """``p`` shrunk to fit ``monitor`` and never under the minimum size, unless the
    monitor itself is smaller. The position is left alone."""
    room = _room(monitor, scale)
    w, h = (max(min(size, most), min(least, most))
            for size, most, least in zip((p.width, p.height), room, min_size))
    return p._replace(width=w, height=h)


def choose(saved, monitors, min_size=(1, 1), scale=1.0) -> Placement | None:
    """Where to open for the ``saved`` placement; None = the caller's default."""
    if saved is None or not monitors:
        return None
    home = max(monitors, key=lambda m: _grab_width(saved, m, scale))
    if _grab_width(saved, home, scale):
        # Reachable: the user's own spot, untouched - also when it hangs over an edge
        # or spans two monitors. Only the minimum size is enforced.
        least = _fit(saved, home, min_size, scale)
        return saved._replace(width=max(saved.width, least.width),
                              height=max(saved.height, least.height))
    target = next((m for m in monitors if m.primary), monitors[0])
    fitted = _fit(saved, target, min_size, scale)
    room_w, room_h = _room(target, scale)
    l, t, _r, _b = target.work
    return fitted._replace(x=l + (room_w - fitted.width) // 2,
                           y=t + (room_h - fitted.height) // 2)


def follow_monitor(normal, seen, monitors, min_size=(1, 1), scale=1.0) -> Placement:
    """The normal rectangle for a window that is maximized at the ``seen`` edges.

    Win+Shift+arrow carries a maximized window to another monitor with no normal state
    in between, which leaves the last normal rectangle on the monitor it came from - and
    Windows maximizes onto the monitor of the normal rectangle at the next start. So the
    rectangle moves along: same offset, whole on the monitor the window is really on.
    """
    home = monitor_pin.find_monitor_for_rect(_edges(normal), monitors)
    actual = monitor_pin.find_monitor_for_rect(seen, monitors)
    if actual is None or actual == home:
        return normal
    from_l, from_t = (home or actual).work[:2]
    l, t, _r, _b = actual.work
    moved = _fit(normal, actual, min_size, scale)
    room_w, room_h = _room(actual, scale)
    x = l + max(0, min(normal.x - from_l, room_w - moved.width))
    y = t + max(0, min(normal.y - from_t, room_h - moved.height))
    return moved._replace(x=x, y=y)


# -- the controller -------------------------------------------------------------------
class WindowPlacement:
    """Restores and saves one root window's placement. Use ``attach``.

    ``get_config`` is asked every time: Save Settings replaces the config dict.
    ``save`` writes the config and returns False when that did not land.
    """

    def __init__(self, root, get_config, save, monitors=None):
        self._root = root
        self._get_config = get_config
        self._save = save
        self._monitors_fn = monitors or monitor_pin.list_monitors
        self._min_size = (1, 1)
        self._scale = 1.0
        self._normal = None         # the last normal (not maximized) Placement seen
        self._zoomed_at = None      # edges of the maximized window, None = not maximized
        self._shown = False         # nothing is saved before the window first appears
        self._last = None           # the baseline, then whatever was last written
        self._timer = None

    def restore(self):
        """Apply the saved placement to the not yet shown window."""
        self._min_size = tuple(self._root.minsize())
        self._scale = max(1.0, float(self._root.winfo_fpixels("1i")) / 96.0)
        saved = normalize(self._get_config().get(CONFIG_KEY))
        spot = choose(saved, self._monitors(), self._min_size, self._scale)
        if spot is None:
            return
        # "+-1200" is Tk's spelling of a negative position; "-1200" would count from the
        # right edge of the screen.
        self._root.geometry("%dx%d+%d+%d" % (spot.width, spot.height, spot.x, spot.y))
        if spot.width < self._min_size[0] or spot.height < self._min_size[1]:
            # A monitor smaller than the minimum size: Tk would grow the window past it.
            self._root.minsize(min(spot.width, self._min_size[0]),
                               min(spot.height, self._min_size[1]))
        self._normal = spot._replace(maximized=False)
        if spot.maximized:
            # Before the window exists this only sets how it will first be shown.
            self._root.state("zoomed")

    def watch(self):
        # A tag of its own instead of root.bind: a toplevel's bindings also fire for
        # every widget inside it, which is thousands of calls while the tabs are built.
        self._root.bindtags((_BINDTAG,) + tuple(self._root.bindtags()))
        self._root.bind_class(_BINDTAG, "<Map>", self._on_map)
        self._root.bind_class(_BINDTAG, "<Configure>", self._on_configure)

    def flush(self):
        """Save now if the placement differs from the last one written. Never raises."""
        try:
            self._cancel_timer()
            if not self._shown:
                return
            self._look()
            now = self._current()
            if now is None or now == self._last:
                return
            self._get_config()[CONFIG_KEY] = now._asdict()
            if self._save() is not False:
                self._last = now    # a failed save is tried again at the next chance
        except Exception:
            log.exception("[window] placement not saved")

    # -- events ------------------------------------------------------------------------
    def _on_map(self, event):
        if event.widget is not self._root or self._shown:
            return
        try:
            self._look()
            self._last = self._current()
        except Exception:
            log.debug("[window] first look failed", exc_info=True)
        self._shown = True

    def _on_configure(self, event):
        if event.widget is not self._root or not self._shown:
            return
        try:
            # Looked at now, not when the timer runs: a move followed by a quick
            # maximize would otherwise lose the rectangle to go back to.
            self._look()
            self._cancel_timer()
            self._timer = self._root.after(DEBOUNCE_MS, self.flush)
        except Exception:
            log.debug("[window] placement event failed", exc_info=True)

    def _cancel_timer(self):
        timer, self._timer = self._timer, None
        if timer is not None:
            self._root.after_cancel(timer)

    # -- reading the window ------------------------------------------------------------
    def _look(self):
        """Note where the window is now. Minimized and withdrawn change nothing."""
        root = self._root
        state = str(root.state())
        if state == "normal":
            parsed = ui_helpers._parse_geometry(root.geometry())
            if parsed is None:
                return
            w, h, x, y = parsed
            seen = normalize({"x": x, "y": y, "width": w, "height": h})
            if seen is not None:
                self._normal, self._zoomed_at = seen, None
        elif state == "zoomed":
            x, y = root.winfo_rootx(), root.winfo_rooty()
            self._zoomed_at = (x, y, x + root.winfo_width(), y + root.winfo_height())

    def _current(self):
        if self._normal is None or self._zoomed_at is None:
            return self._normal
        spot = follow_monitor(self._normal, self._zoomed_at, self._monitors(),
                              self._min_size, self._scale)
        return spot._replace(maximized=True)

    def _monitors(self) -> list:
        try:
            return list(self._monitors_fn() or [])
        except Exception:
            log.debug("[window] no monitor list", exc_info=True)
            return []


def attach(root, get_config, save, monitors=None) -> WindowPlacement:
    """Place ``root`` as saved and keep the saved block up to date. Never raises.

    Call it after the default geometry and minsize are set and before the window is
    first shown, so that it appears in the right place at once.
    """
    ctl = WindowPlacement(root, get_config, save, monitors)
    for step in (ctl.restore, ctl.watch):
        try:
            step()
        except Exception:
            log.exception("[window] placement %s failed", step.__name__)
    return ctl
