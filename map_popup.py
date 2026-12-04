"""The ``fcmap`` popup host: a small star-map window over one EVE client.

A fleet-chat ``fcmap`` line opens this over the client of the character who
typed it (plan: ``docs/superpowers/plans/2026-12-03-fcmap-command.md``, Task 2).
The window is a HOST only: the map itself is built by the caller's
``make_map(parent_frame)`` factory (a compact ``MapTab`` in production, a fake
in the tests) and this module never reaches into it beyond six members:
``.frame``, ``.canvas``, ``.on_shown()``, ``.frame_region(...)``,
``.shutdown_nowait()`` and ``.dispose()``.

House rules, shared with ``client_toast`` (read its docstring for the why):

* Placement ONLY via ``win32.set_window_pos`` in PHYSICAL px, on the GA_ROOT
  hwnd -- never Tk geometry, which is logical px under PMv2. That includes the
  title-bar drag: deltas of ``event.x_root`` (physical, measured -- see
  ``preview_tile._ewar_icon_under``) applied to the last PLACED origin.
* ``WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`` on the GA_ROOT hwnd BEFORE the first
  map, and again after every ``-alpha`` change (Tk rewrites the whole ex-style
  word on the opaque<->layered transition). A click on the popup therefore
  never pulls the foreground off the EVE client.
* It never activates, grabs or focuses anything: a Tk grab deafens every
  FCPreview tile app-wide, and stealing focus from the client is the one thing
  a window over a live game must not do. It never touches the EVE hwnd either;
  it only receives the client's rect.
* Teardown is ``shutdown_nowait``, then (after the window is destroyed)
  ``dispose``: never the map's normal hide path, which joins its worker
  threads (up to ~6 s) on the Tk thread.
* Tk-thread only. Workers marshal via the host's ``_post_ui``.

Idle auto-close: any mouse input on the popup (press, hover or drag motion,
wheel) pushes the deadline out. The map's own canvas handlers return "break",
so an ``add="+"`` binding on the canvas would never run after them; instead
the popup inserts its OWN bindtag FIRST in the bindtags of every widget in the
window (the canvas included). Its callbacks return None, so the map's handlers
still run after them.
"""
from __future__ import annotations

import logging
import math
import time
import tkinter as tk

from client_toast import RETOP_MS, dpi_scale
from ui_theme import BG_DARK, BG_PANEL, FG_ACCENT, FG_DIM, FG_RED

log = logging.getLogger(__name__)

#: Popup size as a fraction of the client rect (owner decision D3: 40 %).
DEFAULT_FRAC = 0.4
#: Size bounds in px at the 96-dpi baseline; scaled by ``dpi_scale``.
MIN_WH = (520, 380)
MAX_WH = (1100, 800)
#: Ceiling on the dpi scale ``popup_rect`` accepts (Windows tops out at 500 %
#: = 5.0; anything past this is junk, and an unbounded one overflows).
MAX_DPI_SCALE = 8.0
#: Idle auto-close default in seconds (owner decision D2: 2 min).
IDLE_CLOSE_S = 120.0
#: The close button's glyph (heavy multiplication X).
CLOSE_GLYPH = chr(0x2715)

#: If the map's canvas has not reported mapped-and-sized by then, run the
#: first ``on_shown`` anyway (a missed event must not leave a blank map).
FIRST_SHOW_FALLBACK_MS = 750
_FIRST_SHOW_SEQUENCES = ("<Map>", "<Configure>")

#: The mouse events that count as "input" for the idle timer. ``<Motion>``
#: covers hover AND drags (Tk matches a binding whose modifiers are a subset
#: of the event's, so a button-held motion matches it too).
_INPUT_SEQUENCES = ("<ButtonPress>", "<Motion>", "<MouseWheel>")
#: Upper bound on the idle auto-close, seconds (a typo'd 10**9 must not mean
#: "never"; 0 is the way to say that).
MAX_IDLE_S = 3600.0


def idle_seconds(value):
    """The idle auto-close in seconds from a caller/config value. Total:
    junk, NaN and inf -> ``IDLE_CLOSE_S``; <= 0 -> 0.0 (never); anything above
    ``MAX_IDLE_S`` (a huge int included, which ``float()`` overflows on) ->
    ``MAX_IDLE_S``."""
    if isinstance(value, bool):
        return IDLE_CLOSE_S
    if isinstance(value, int):
        if value <= 0:
            return 0.0
        if value >= MAX_IDLE_S:
            return MAX_IDLE_S
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return IDLE_CLOSE_S
    if not math.isfinite(f):
        return IDLE_CLOSE_S
    if f <= 0:
        return 0.0
    return min(f, MAX_IDLE_S)


def _finite_pair(pair, default, k):
    """``pair`` scaled by ``k`` as two positive ints; ``default`` (scaled) for
    junk, NaN, inf or a non-positive member."""
    try:
        a, b = (float(v) * k for v in pair)
        if all(math.isfinite(v) and v > 0 for v in (a, b)):
            return int(round(a)), int(round(b))
    except (TypeError, ValueError, OverflowError):
        pass
    return int(round(default[0] * k)), int(round(default[1] * k))


def popup_rect(client_rect, frac=DEFAULT_FRAC, min_wh=MIN_WH, max_wh=MAX_WH,
               dpi_scale=1.0):
    """``(x, y, w, h)`` in physical px for the popup over ``client_rect``.

    ``client_rect`` is ``(left, top, right, bottom)`` EDGES (GetWindowRect,
    physical px, virtual-desktop coordinates -- negative on a monitor left of
    or above the primary). The size is ``frac`` of the client's, clamped to
    ``[min_wh, max_wh]`` (both multiplied by ``dpi_scale``), and then never
    larger than the client itself; the box is centred in the client.

    Returns None for a missing, junk or degenerate rect (width or height
    <= 0, or an edge that is NaN / inf). Junk ``frac`` / ``dpi_scale`` /
    bounds fall back to the defaults; ``frac`` is clamped into (0, 1]. Pure;
    never raises."""
    try:
        left, top, right, bottom = (int(v) for v in client_rect)
    except (TypeError, ValueError, OverflowError):
        return None
    cw, ch = right - left, bottom - top
    if cw <= 0 or ch <= 0:
        return None
    k = min(_finite_positive(dpi_scale, 1.0), MAX_DPI_SCALE)
    f = min(_finite_positive(frac, DEFAULT_FRAC), 1.0)
    min_w, min_h = _finite_pair(min_wh, MIN_WH, k)
    max_w, max_h = _finite_pair(max_wh, MAX_WH, k)
    try:
        w = min(max(int(round(cw * f)), min_w), max_w)
        h = min(max(int(round(ch * f)), min_h), max_h)
    except (ValueError, OverflowError):    # cw * f past float range
        w, h = max_w, max_h
    w = max(1, min(w, cw))
    h = max(1, min(h, ch))
    return (left + (cw - w) // 2, top + (ch - h) // 2, w, h)


def _finite_positive(value, default):
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return v if math.isfinite(v) and v > 0 else default


class MapPopup:
    """One over-client map window. Tk-thread only.

    Lifecycle: construct (nothing is built yet), ``show()`` builds once and
    maps, ``retarget()`` moves it over another client, ``close()`` ends it for
    good. A closed popup never reopens: ``show``/``retarget`` on it are no-ops,
    and the caller builds a new one."""

    def __init__(self, root, *, make_map, idle_close_s=IDLE_CLOSE_S,
                 on_closed=None, win32=None):
        if win32 is None:                                  # pragma: no cover
            from preview_tile import _real_tile_win32
            win32 = _real_tile_win32()
        self._root = root
        self._win32 = win32
        self._make_map = make_map
        self._on_closed = on_closed
        self._idle_s = idle_seconds(idle_close_s)
        #: Set by the caller (which character's client this sits over); the
        #: popup only stores it.
        self.owner_key = None
        self.top = None
        self.map = None
        self._hwnd = None
        self._title_lbl = None
        self._close_lbl = None
        self._built = False
        self._closed = False
        self._rect = None             # (x, y, w, h) last PLACED, physical px
        self._drag = None             # (x_root, y_root, x, y) at title press
        self._clock = time.monotonic
        self._last_input = 0.0
        self._idle_after = None
        self._retop_after = None
        self._first_show_after = None
        self._map_shown = False       # on_shown has run
        self._pending_frame = None    # (region_id, own_system_id) to frame
        self._input_tag = "MapPopupInput%d" % id(self)

    # -- public surface ------------------------------------------------------
    @property
    def is_open(self):
        if not self._built or self._closed or self.top is None:
            return False
        try:
            return bool(self.top.winfo_exists())
        except tk.TclError:
            return False

    @property
    def hwnd(self):
        return self._hwnd

    def show(self, client_rect, region_id, own_system_id, title):
        """Build (once), place over ``client_rect`` (EDGES, physical px), map,
        then hand the map its first frame. A degenerate rect on the FIRST show
        closes the popup rather than parking it at a guessed position."""
        if self._closed:
            return
        if self._built:
            self.retarget(client_rect, region_id, own_system_id, title)
            return
        # The rect first: a degenerate one builds nothing at all. The root
        # shares the popup's interpreter, so it reports the same tk scaling.
        rect = popup_rect(client_rect, dpi_scale=dpi_scale(self._root))
        if rect is None:
            self.close()
            return
        if not self._build(title):
            self.close()
            return
        # Map INVISIBLE, place, lay out, then go opaque (client_toast's
        # anti-flash order): the window carries no Tk geometry, so it maps at
        # Tk's default spot first, and alpha 0 hides that frame.
        self._set_alpha(0.0)
        try:
            self.top.deiconify()
        except tk.TclError:
            self.close()
            return
        self._place(rect)
        try:
            self.top.update_idletasks()
        except tk.TclError:
            pass
        self._set_alpha(1.0)
        self._pending_frame = (region_id, own_system_id)
        self._install_input_tag()
        # on_shown sizes the map's render surface from its canvas, and the
        # canvas is only MAPPED and SIZED once Tk has processed the queued
        # Map/Configure events -- an idle flush is not enough (measured on
        # the hidden desktop: after deiconify + SetWindowPos +
        # update_idletasks the canvas is still unmapped at 1x1; one event
        # pass later it is mapped at the popup's size). Nothing here may
        # spin a nested event loop (this runs inside a _post_ui callback), so
        # the first show is driven by those events: the input bindtag also
        # carries <Map>/<Configure>, with a timed fallback.
        try:
            self._bind_tag(_FIRST_SHOW_SEQUENCES, self._maybe_first_show)
        except tk.TclError:
            pass
        try:
            self._first_show_after = self.top.after(
                FIRST_SHOW_FALLBACK_MS,
                lambda: self._maybe_first_show(force=True))
        except tk.TclError:
            pass
        self._maybe_first_show()
        self._schedule_retop()
        self._touch()

    def set_idle_close(self, value):
        """Adopt a new idle auto-close (Settings changed while open). Same
        rules as the constructor (``idle_seconds``; 0 = never). The deadline
        still counts from the LAST input, so a shorter value that has already
        run out closes the popup on the next timer tick, never inside this
        call."""
        self._idle_s = idle_seconds(value)
        if self._closed or not self._built:
            return                      # show() arms the timer itself
        self._cancel(("_idle_after",))
        if self._idle_s > 0:
            left = self._idle_s - (self._clock() - self._last_input)
            self._arm_idle(max(left, 0.001))

    def retarget(self, client_rect, region_id, own_system_id, title):
        """Move/resize over another client, retitle, re-frame, reset idle.
        A degenerate rect keeps the current position (the re-frame still
        runs)."""
        if self._closed:
            return
        if not self._built:
            self.show(client_rect, region_id, own_system_id, title)
            return
        self._set_title(title)
        self._drag = None       # a drag in flight would snap back afterwards
        rect = popup_rect(client_rect, dpi_scale=dpi_scale(self.top))
        if rect is not None:
            self._place(rect)
            try:
                self.top.update_idletasks()
            except tk.TclError:
                pass
            self._schedule_retop()
        self._install_input_tag()
        if self._map_shown:
            self._call_map("frame_region", region_id,
                           mark_system_id=own_system_id)
        else:
            self._pending_frame = (region_id, own_system_id)
        self._touch()

    def close(self):
        """End the popup. Idempotent, and the order is load-bearing: cancel
        timers -> ``map.shutdown_nowait()`` (never its joining hide path) ->
        destroy the window -> ``map.dispose()`` (releases the map's Tk
        Variables / PhotoImages on THIS thread, so no finaliser runs Tcl on a
        worker later) -> ``on_closed()``. Each step is guarded so a raising
        one never skips the rest; each runs exactly once. Also reached from an
        outside destroy (``<Destroy>`` on the Toplevel, e.g. root teardown)."""
        if self._closed:
            return
        self._closed = True
        try:
            self._cancel(("_idle_after", "_retop_after", "_first_show_after"))
        except Exception:
            log.exception("map_popup: timer cancel failed")
        self._drag = None
        m = self.map
        if m is not None:
            try:
                m.shutdown_nowait()
            except Exception:
                log.exception("map_popup: shutdown_nowait failed")
        top = self.top
        if top is not None:
            self._unbind_tag(_INPUT_SEQUENCES + _FIRST_SHOW_SEQUENCES)
            try:
                top.destroy()
            except Exception:
                log.exception("map_popup: destroy failed")
        if m is not None:
            try:
                m.dispose()
            except Exception:
                log.exception("map_popup: dispose failed")
        # Drop the reference: a caller that keeps the closed popup around
        # must not pin the map (and a deferred renderer release) with it.
        self.map = None
        cb = self._on_closed
        if cb is not None:
            try:
                cb()
            except Exception:
                log.exception("map_popup: on_closed failed")

    # -- build ---------------------------------------------------------------
    def _build(self, title):
        """Build the hidden window and the map inside it. False on failure."""
        self._built = True
        try:
            top = tk.Toplevel(self._root)
            top.withdraw()        # before ANY flush: an idle flush maps a
            top.overrideredirect(True)   # non-withdrawn Toplevel at (0, 0)
            top.configure(bg=FG_ACCENT)  # 1 px accent border via padding
            self.top = top

            inner = tk.Frame(top, bg=BG_PANEL)
            inner.pack(fill="both", expand=True, padx=1, pady=1)

            bar = tk.Frame(inner, bg=BG_PANEL)
            bar.pack(fill="x", side="top")
            self._close_lbl = tk.Label(
                bar, text=CLOSE_GLYPH, bg=BG_PANEL, fg=FG_DIM,
                font=("Segoe UI", 9), padx=6, cursor="hand2")
            self._close_lbl.pack(side="right")
            self._title_lbl = tk.Label(
                bar, text=str(title), bg=BG_PANEL, fg=FG_ACCENT, anchor="w",
                font=("Consolas", 9, "bold"), padx=6, pady=2)
            self._title_lbl.pack(side="left", fill="x", expand=True)
            self._bar = bar

            body = tk.Frame(inner, bg=BG_DARK)
            body.pack(fill="both", expand=True, side="top")
            self._body = body
        except tk.TclError:
            log.exception("map_popup: window build failed")
            return False

        for w in (bar, self._title_lbl):
            w.bind("<ButtonPress-1>", self._on_title_press)
            w.bind("<B1-Motion>", self._on_title_motion)
            w.bind("<ButtonRelease-1>", self._on_title_release)
        self._close_lbl.bind("<ButtonPress-1>", self._on_close_click)
        self._close_lbl.bind(
            "<Enter>", lambda _e: self._close_lbl.configure(fg=FG_RED))
        self._close_lbl.bind(
            "<Leave>", lambda _e: self._close_lbl.configure(fg=FG_DIM))
        # Destroyed from outside (the root going away): still shut the map
        # down and tell the caller. <Destroy> on a Toplevel also fires for
        # every descendant through the bindtags, hence the widget check.
        top.bind("<Destroy>", self._on_destroy, add="+")

        try:
            self._bind_tag(_INPUT_SEQUENCES, self._on_input)
        except tk.TclError:
            log.exception("map_popup: input bindtag failed")

        try:
            self.map = self._make_map(body)
            self.map.frame.pack(fill="both", expand=True)
        except Exception:
            log.exception("map_popup: make_map failed")
            return False

        # Resolve the REAL top-level hwnd and style it while still WITHDRAWN.
        try:
            top.update_idletasks()
        except tk.TclError:
            return False
        try:
            self._hwnd = self._win32.get_root_hwnd(top.winfo_id())
        except Exception:
            log.exception("map_popup: get_root_hwnd failed")
            return False
        self._restyle()
        return True

    # -- internals -----------------------------------------------------------
    def _bind_tag(self, sequences, fn):
        """Bind ``fn`` (called with no arguments) to ``sequences`` on the
        popup's input tag. The Tcl command is registered on the popup's OWN
        Toplevel, so Tk deletes it with the window -- ``bind_class`` would
        register it on the ROOT, where it (and, through the bound method, this
        popup and its whole map) would live for the rest of the session. The
        script ignores the callback's result: these handlers never break."""
        cmd = self.top.register(fn)
        for seq in sequences:
            self.top.tk.call("bind", self._input_tag, seq, cmd)

    def _unbind_tag(self, sequences):
        """Blank the tag's scripts (the commands die with the Toplevel)."""
        for seq in sequences:
            try:
                self.top.tk.call("bind", self._input_tag, seq, "")
            except (tk.TclError, AttributeError):
                pass

    def _restyle(self):
        try:
            self._win32.exclude_from_alt_tab(self._hwnd)
        except Exception:
            pass

    def _set_alpha(self, a):
        try:
            self.top.attributes("-alpha", a)
        except tk.TclError:
            return
        self._restyle()

    def _place(self, rect):
        x, y, w, h = (int(v) for v in rect)
        self._rect = (x, y, w, h)
        try:
            self._win32.set_window_pos(self._hwnd, x, y, w, h)
        except Exception:
            log.exception("map_popup: set_window_pos failed")

    def _set_title(self, title):
        try:
            self._title_lbl.configure(text=str(title))
        except (tk.TclError, AttributeError):
            pass

    def _call_map(self, name, *args, **kwargs):
        if self.map is None:          # closed (close() drops the map)
            return None
        try:
            return getattr(self.map, name)(*args, **kwargs)
        except Exception:
            log.exception("map_popup: map.%s failed", name)
            return None

    def _install_input_tag(self):
        """Put the popup's input bindtag FIRST on every widget in the window
        (idempotent). Walked at show and retarget so widgets the map built
        late are covered too."""
        tag = self._input_tag
        stack = [self.top]
        canvas = getattr(self.map, "canvas", None)
        if canvas is not None:
            stack.append(canvas)
        seen = set()
        while stack:
            w = stack.pop()
            key = str(w)
            if key in seen:
                continue
            seen.add(key)
            try:
                tags = w.bindtags()
                if tag not in tags:
                    w.bindtags((tag,) + tuple(tags))
                stack.extend(w.winfo_children())
            except tk.TclError:
                continue

    def _maybe_first_show(self, _ev=None, force=False):
        """Run ``on_shown`` then ``frame_region`` exactly once, as soon as the
        map's canvas is mapped with a real size (or on the fallback timer)."""
        if self._map_shown or self._closed or self.map is None:
            return
        if not force:
            try:
                cv = self.map.canvas
                if not (cv.winfo_ismapped() and cv.winfo_width() > 1
                        and cv.winfo_height() > 1):
                    return
            except (tk.TclError, AttributeError):
                return
        self._map_shown = True
        self._cancel(("_first_show_after",))
        self._unbind_tag(_FIRST_SHOW_SEQUENCES)
        self._call_map("on_shown")
        pending, self._pending_frame = self._pending_frame, None
        if pending is not None:
            self._call_map("frame_region", pending[0],
                           mark_system_id=pending[1])

    def _on_input(self, _ev=None):
        self._touch()
        # None: the widget's own (and the map's) handlers still run.

    def _touch(self):
        """Record mouse input now and make sure the idle timer is armed."""
        self._last_input = self._clock()
        if self._idle_s > 0 and self._idle_after is None and not self._closed:
            self._arm_idle(self._idle_s)

    def _arm_idle(self, secs):
        try:
            self._idle_after = self.top.after(
                max(1, int(math.ceil(secs * 1000))), self._on_idle_timer)
        except (tk.TclError, AttributeError):
            self._idle_after = None

    def _on_idle_timer(self):
        """Deadline check: close if no input for ``idle_close_s``, else re-arm
        for the remainder. One pending ``after`` at most, however many motion
        events arrive."""
        self._idle_after = None
        if self._closed or self._idle_s <= 0:
            return
        left = self._idle_s - (self._clock() - self._last_input)
        if left <= 0:
            self.close()
            return
        self._arm_idle(left)

    def _schedule_retop(self):
        self._cancel(("_retop_after",))
        try:
            self._retop_after = self.top.after(RETOP_MS, self._retop_once)
        except tk.TclError:
            self._retop_after = None

    def _retop_once(self):
        self._retop_after = None
        if self._closed:
            return
        try:
            self._win32.retop(self._hwnd)
        except Exception:
            pass

    def _cancel(self, names):
        for name in names:
            aid = getattr(self, name, None)
            setattr(self, name, None)
            if aid is None or self.top is None:
                continue
            try:
                self.top.after_cancel(aid)
            except (tk.TclError, ValueError):
                pass

    def _on_destroy(self, ev):
        if str(ev.widget) == str(self.top) and not self._closed:
            self.close()

    def _on_close_click(self, _ev=None):
        self.close()
        return "break"

    # -- title-bar drag (physical px, set_window_pos only) --------------------
    def _on_title_press(self, ev):
        if self._rect is not None:
            self._drag = (ev.x_root, ev.y_root, self._rect[0], self._rect[1])
        return "break"

    def _on_title_motion(self, ev):
        drag = self._drag
        if drag is None or self._rect is None:
            return "break"
        x = drag[2] + (ev.x_root - drag[0])
        y = drag[3] + (ev.y_root - drag[1])
        if (x, y) != self._rect[:2]:
            self._place((x, y, self._rect[2], self._rect[3]))
        return "break"

    def _on_title_release(self, ev):
        self._on_title_motion(ev)
        self._drag = None
        return "break"
