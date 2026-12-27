"""A small, transient, over-client toast: one tiny override-redirect Toplevel
positioned over an EVE client's window rect, auto-dismissing after a few seconds.

Built for the implant-removal reminder (see ``implant_reminder.py`` and
``docs/superpowers/spikes/2026-07-25-implant-reminder/RESEARCH.md``), but the
window itself is content-agnostic — title + body + callbacks.

**Why this and not ``eveo_overlay.OverlayWindow``.** The overlay spans the whole
virtual desktop (``GetSystemMetrics(76..79)``) AND is colour-keyed
(``-transparentcolor``); a layered window covering the game's full render surface
forces DWM off its independent-flip / MPO fast path, which is what produced the
in-game FPS drops the project hit twice. The culprit is COVERAGE, not re-assert
frequency: shipped FCPreview tiles are layered, topmost AND re-topped at 4 Hz
with no complaint. This toast is in the tile's size class, lives ~10 s, and only
appears while the pilot is docked in station — the lowest-stakes seconds in the
game. It re-tops exactly twice (once at show, once ~1 s later against a
z-order insertion race), never on a tick.

House rules honoured here:

* Placement is ONLY via ``win32.set_window_pos`` in PHYSICAL px — never Tk
  ``geometry()``, which is logical px under PMv2 and would misplace on a
  mixed-DPI desktop (the trap documented at ``preview_tile.py:11``).
* Ex-styles ``WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`` are applied to the GA_ROOT
  hwnd BEFORE the first map, so the toast never lands in Alt-Tab and a click on
  it never pulls focus off the EVE client.
* Tk's ``wm attributes -alpha`` REWRITES the whole ``GWL_EXSTYLE`` word on the
  opaque↔layered transition, so the ex-style bits are re-asserted after EVERY
  ``set_alpha`` (the shipped ``TileWindow._exclude_from_alt_tab`` pattern).
* It positions its OWN hwnd only. ``window_activator`` remains the only module
  that touches a real client window's state — the same carve-out ``preview_tile``
  already has.
* Tk-thread only. Workers marshal via the host's ``_post_ui``.

All Win32 sits behind an injectable backend (``preview_tile._real_tile_win32`` by
default, which is exactly the styling/placement surface this needs); tests inject
a fake and never touch ctypes.
"""
from __future__ import annotations

import math
import tkinter as tk

from ui_theme import BG_PANEL, FG_DIM, FG_TEXT, FG_YELLOW

#: Default toast box in DESIGN px — the PHYSICAL size on a 96-dpi box (``tk
#: scaling`` 1.333), which is where it was measured. Wide enough for a character
#: name plus three implant names, short enough to stay out of the way of the
#: client's HUD. The CONSTRUCTOR scales this — and any ``width=``/``height=`` a
#: caller passes — for the display's ``tk scaling``, because every label here is
#: POINT-sized and so grows with the monitor while a fixed px box would not (see
#: ``ClientToast._size_for_display``). ``place_over`` and ``height_for`` stay in
#: design px, pure, and unchanged by any of it; ``ClientToast.size`` is the
#: physical box that came out.
DEFAULT_W = 430
DEFAULT_H = 78
#: One re-assert of the topmost band, ~1 s after showing, in case another
#: topmost window was inserted right behind us. NOT a tick — see the module
#: docstring on why coverage, not cadence, is what costs frames.
RETOP_MS = 1000
#: Fade-out shape: total ms and step count, applied after the hold expires.
FADE_MS = 500
FADE_STEPS = 10
#: Resting opacity. Slightly translucent so the client stays readable beneath.
ALPHA = 0.94
#: The hint line's shipped wording, and the default every existing caller gets
#: without asking. The right-click half is a PROMISE about ``on_snooze``: a
#: caller that wires no snooze (the FC HUD's intel pop-up) must pass its own
#: hint, or the toast advertises a "not this session" nobody implemented.
DEFAULT_HINT = "click to dismiss  ·  right-click: not this session"
#: One BODY line's height in DESIGN px -- Consolas 9's line space on this box
#: at the 96-dpi baseline, measured, not guessed. ``DEFAULT_H`` already carries
#: one such line (plus the title, the hint and the 1 px accent border), so a
#: multi-line body costs this much per EXTRA line. Scaled with the rest of the
#: box by the constructor, like ``DEFAULT_H`` itself. See ``height_for``.
BODY_LINE_PX = 14


def height_for(body_lines):
    """Toast height for a body of `body_lines` lines. Pure.

    ``DEFAULT_H`` is the ONE-line box every shipped caller uses, so that is
    both the answer for 1 and the floor: a shorter box would only clip the
    title or the hint. Junk degrades to the same floor rather than raising --
    this runs on a user click, and a mis-sized toast beats no toast."""
    try:
        lines = int(body_lines)
    except (TypeError, ValueError):
        lines = 1
    return DEFAULT_H + max(0, lines - 1) * BODY_LINE_PX


def place_over(client_rect, w=DEFAULT_W, h=DEFAULT_H):
    """Top-left corner (physical px) for a ``w`` x ``h`` toast over ``client_rect``.

    ``client_rect`` is ``(left, top, right, bottom)`` EDGES, matching
    ``eve_client_tracker.get_rect`` (and the ``monitor_pin`` convention) — NOT
    x/y/w/h. The toast is centred on BOTH axes over the client, then clamped so
    it can never sit outside the client on either axis (a client narrower or
    shorter than the toast pins it to the client's top-left corner).

    Returns ``None`` for a missing or degenerate rect, so the caller can decide
    on its own fallback rather than guessing a screen position here. Pure."""
    try:
        left, top, right, bottom = (int(v) for v in client_rect)
    except (TypeError, ValueError):
        return None
    cw, ch = right - left, bottom - top
    if cw <= 0 or ch <= 0:
        return None
    w = max(1, int(w))
    h = max(1, int(h))
    x = left + (cw - w) // 2
    y = top + (ch - h) // 2
    # Clamp inside the client rect (never past the right/bottom edge, never
    # before the left/top edge — the max() runs last so a too-small client
    # still yields the client's own origin).
    x = max(left, min(x, right - w))
    y = max(top, min(y, bottom - h))
    return (x, y)


#: ``tk scaling`` on a 96-dpi box — Windows at 100% display scaling, which is
#: where EVERY px constant in this module and in its two sibling toasts
#: (``range_check.RangeToast``, ``refit_toast.RefitToast``) was MEASURED. Tk
#: sets its scaling from the monitor's dpi (pixels per point = dpi/72) and
#: FCTool is Per-Monitor-DPI-Aware-V2, so on a 125%/150% display it is 1.667 /
#: 2.0 and every point-sized label is that much wider — which is why all THREE
#: toasts size themselves against this ratio rather than against bare px.
BASELINE_SCALING = 96.0 / 72.0


def dpi_scale(widget, baseline=BASELINE_SCALING):
    """How much wider ``widget``'s point-sized text is than at ``baseline``.

    A ONE-WAY ratchet: never below 1.0. Below the baseline nothing is shrunk —
    a smaller ceiling would clip content the shipped constants have always
    fitted, and it would quietly change the meaning of every ``<= MAX_W``
    assertion in the suite on a 96-dpi box.

    TOTAL by design. This runs inside a toast constructor, reached from the
    chat worker's marshalled UI callback, where a raise costs the FC the whole
    answer: a dead interpreter, a foreign/unreadable one or a junk scaling
    (non-numeric, NaN, inf, <= 0) all degrade to 1.0 — the unscaled constants,
    i.e. exactly the behaviour that shipped before this helper existed."""
    try:
        scaling = float(widget.tk.call("tk", "scaling"))
        base = float(baseline)
    except (AttributeError, TypeError, ValueError, RuntimeError, tk.TclError):
        # The documented cases, each named: no ``tk`` attribute (None, a stub,
        # a fake widget) -> AttributeError; a destroyed INTERPRETER (the root
        # torn down under the widget) or a foreign one -> tk.TclError;
        # Tkinter called off the main loop -> RuntimeError; a junk scaling
        # string or a junk baseline -> ValueError / TypeError. Narrow, but
        # still total for everything this seam can actually be handed.
        return 1.0
    if not math.isfinite(scaling) or scaling <= 0:
        return 1.0
    if not math.isfinite(base) or base <= 0:
        return 1.0
    return max(1.0, scaling / base)


def scaled_bounds(widget, max_w, max_h, baseline=BASELINE_SCALING):
    """``(max_w, max_h)`` in px, grown for ``widget``'s display scaling.

    The toasts' size ceilings are FIXED px while their labels are sized in
    POINTS, so the content grows with the monitor's dpi and the ceiling does
    not: measured on the range toast's widest realistic report, the row grid
    goes 743px at tk scaling 1.333, 844px at 1.667 (125% Windows scaling) and
    1,022px at 2.0 (150%) against a 760px ceiling — from ~125% upward the
    rightmost hull verdicts and the distance are eaten by the window edge,
    over a live client, with no ellipsis to say so.

    Scaling the ceiling by the same factor the fonts scale by keeps the
    ceiling doing its ONE job — stopping absurd content (a 500-char pasted
    token, a long config string) growing a screen-wide window — without it
    also clipping the content it was sized to fit. RE-MEASURED 2026-09-19 over
    a 0.01-step sweep of tk scaling 1.0..4.0 (plus a 0.001-step pass over
    1.330..1.760): the range toast's 4-column slack under the scaled ceiling
    never drops below the 17px it already has AT the baseline, which is the
    smallest slack anywhere on the sweep. Above the baseline the tightest
    point is 18px, at the first scaling Tcl actually keeps above it (1.33596 —
    a REQUEST of 1.334 is quantised straight back onto the baseline on this
    box, since ``tk scaling`` round-trips through the screen's integer mm) —
    and the tightest trough at a CONTENT step is 20px at 1.501, where the
    Consolas 9pt advance steps 7px -> 8px and the grid jumps 751 -> 836. At
    and below the baseline every number is unchanged.

    Chosen over a font-metric signal (the 9pt advance's ratio to its baseline
    px) by measurement: the toast's dim 7pt and bold 11pt labels step at
    DIFFERENT scalings than the 9pt grid, so the advance ratio leaves as
    little as 9px of slack (at 1.391, where its ceiling is still 760 against
    751px of content) where the linear factor leaves 42px.

    Junk bounds degrade to 1 rather than raising (see ``dpi_scale``)."""
    k = dpi_scale(widget, baseline)
    return (_scaled(max_w, k), _scaled(max_h, k))


def _scaled(value, k):
    """One bound, scaled to a positive int. Junk floors at 1 px."""
    try:
        out = int(round(float(value) * k))
    except (TypeError, ValueError):
        return 1
    return max(1, out)


#: Ceiling on the MEASURED growth in ``_size_for_display``, in design px at the
#: 96-dpi baseline — the same pair both sibling toasts use (``range_check``,
#: ``refit_toast``), deliberately shared so the three cannot each grow a
#: differently-absurd window over a live client. Run through ``scaled_bounds``
#: per toast; the live value is ``ClientToast.max_size``. It bounds the GROWTH
#: only and is floored at the caller's own scaled box, so a legitimately tall
#: request (``height_for`` of a 40-line intel report) is never cut down to it.
MAX_W = 760
MAX_H = 560


class ClientToast:
    """One transient over-client message. Tk-thread only.

    Lifecycle: ``ClientToast(...)`` builds it hidden, ``show(rect)`` places and
    maps it, the hold timer fades and destroys it. ``dismiss()`` is idempotent
    and safe to call from any of the callbacks."""

    def __init__(self, root, title, body, *, win32=None, seconds=12.0,
                 width=DEFAULT_W, height=DEFAULT_H,
                 on_dismiss=None, on_snooze=None, accent=FG_YELLOW,
                 hint=DEFAULT_HINT, subtitle=None, subtitle_fg=None):
        if win32 is None:                                  # pragma: no cover
            from preview_tile import _real_tile_win32
            win32 = _real_tile_win32()
        self._win32 = win32
        self._on_dismiss = on_dismiss
        self._on_snooze = on_snooze
        self._w = max(1, int(width))
        self._h = max(1, int(height))
        self._x = None
        self._y = None
        self._fit_content = subtitle is not None
        try:
            self._seconds = max(0.5, float(seconds))
        except (TypeError, ValueError):
            self._seconds = 12.0
        self._alive = True
        self._after_ids: list = []
        self._alpha = ALPHA

        self.top = tk.Toplevel(root)
        self.top.overrideredirect(True)
        self.top.configure(bg=accent)          # 1px accent border via padding
        self.top.withdraw()

        inner = tk.Frame(self.top, bg=BG_PANEL)
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        self._title_lbl = tk.Label(
            inner, text=str(title), bg=BG_PANEL, fg=accent, anchor="w",
            font=("Consolas", 11, "bold"))
        self._title_lbl.pack(fill="x", padx=8, pady=(6, 0))

        if subtitle is not None:
            self._subtitle_lbl = tk.Label(
                inner, text=str(subtitle), bg=BG_PANEL,
                fg=(subtitle_fg or accent), anchor="w", justify="left",
                font=("Consolas", 9, "bold"))
            self._subtitle_lbl.pack(fill="x", padx=8, pady=(1, 1))
        else:
            self._subtitle_lbl = None

        self._body_lbl = tk.Label(
            inner, text=str(body), bg=BG_PANEL, fg=FG_TEXT, anchor="w",
            justify="left", font=("Consolas", 9))
        self._body_lbl.pack(fill="x", padx=8)

        self._hint_lbl = tk.Label(
            inner, text=str(hint), bg=BG_PANEL, fg=FG_DIM, anchor="w",
            font=("Consolas", 7))
        self._hint_lbl.pack(fill="x", padx=8, pady=(1, 4))

        bind_widgets = [self.top, inner, self._title_lbl, self._body_lbl,
                        self._hint_lbl]
        if self._subtitle_lbl is not None:
            bind_widgets.append(self._subtitle_lbl)
        for w in bind_widgets:
            w.bind("<Button-1>", self._on_click)
            w.bind("<Button-3>", self._on_right_click)

        # Resolve the REAL top-level hwnd and style it BEFORE the first map, so
        # the toast is never briefly Alt-Tab-able / activatable. The same idle
        # flush is what the size below measures on — it runs while STILL
        # WITHDRAWN, so it cannot flash the window, and show() must not flush at
        # all (see its comment on the one-frame-flash trap).
        self.top.update_idletasks()
        self._size_for_display()
        self._hwnd = self._win32.get_root_hwnd(self.top.winfo_id())
        self._restyle()

    # ── internals ────────────────────────────────────────────────────────────
    def _size_for_display(self):
        """Turn the caller's DESIGN px box into this display's PHYSICAL one.

        Called exactly once, from the constructor. Two steps, and the second
        only ever grows the box:

        * scale it LINEARLY by ``dpi_scale`` — the labels are point-sized and
          grow with the monitor's dpi while a fixed px box does not;
        * ABOVE the baseline only, grow it to what the labels actually
          requested, bounded by ``max_size``.

        Why the second step exists, MEASURED 2026-09-19 over a 0.01-step sweep
        of ``tk scaling`` 1.0..4.0 (a fresh interpreter per point — tuple-font
        caches are per-interpreter — reading back the scaling Tcl KEPT, which
        is quantised) against the longest body each of the three shipped
        callers can produce: the linear box alone is 1px SHORT of the FC HUD's
        intel pop-up at a requested 1.51 (kept 1.5085), where the Consolas 9pt
        advance steps 7px -> 8px and the 58-glyph wrap jumps 430px -> 488px
        against a 487px box; a 14-line one's HEIGHT runs 8px short there, 1-6px
        short at five more points up to 1.63, and meets the box with ZERO slack
        at three others up to 1.96, because ``BODY_LINE_PX`` scales smoothly
        while a font's line space steps. The
        implant and ozone bodies need no help — above the baseline the linear
        box alone leaves the login body >= 15px of width (tightest at 1.51),
        the dock body >= 87px, the ozone body >= 157px and all three >= 5px of
        height. WITH the growth step, not one of the eight bodies swept is
        clipped at any of the 267 scalings above the baseline.

        At or below the baseline ``dpi_scale`` is exactly 1.0, ``_scaled`` is
        the identity on an int, and the growth step is skipped — so the stored
        box is the caller's own ints byte for byte, and a body that overflows
        the shipped 430x78 on a 96-dpi box still clips exactly as it always
        has. Total, like the helpers it is built on: a measurement that raises
        leaves the linear box."""
        k = dpi_scale(self.top)
        w, h = _scaled(self._w, k), _scaled(self._h, k)
        # Floored at the caller's own scaled box: the ceiling is here to stop
        # ABSURD CONTENT growing a screen-wide window, not to cut down a box
        # the caller deliberately asked for.
        self._max_w = max(w, _scaled(MAX_W, k))
        self._max_h = max(h, _scaled(MAX_H, k))
        if k > 1.0 or self._fit_content:
            try:
                w = max(w, min(int(self.top.winfo_reqwidth()), self._max_w))
                h = max(h, min(int(self.top.winfo_reqheight()), self._max_h))
            except tk.TclError:                            # pragma: no cover
                pass
        self._w, self._h = w, h

    def _restyle(self):
        """(Re-)assert WS_EX_TOOLWINDOW|WS_EX_NOACTIVATE on our own hwnd.
        Idempotent in the backend, so re-asserting after every alpha change is
        cheap — and mandatory, because -alpha rewrites the whole ex-style word."""
        try:
            self._win32.exclude_from_alt_tab(self._hwnd)
        except Exception:
            pass

    def _set_alpha(self, a):
        self._alpha = a
        try:
            self.top.attributes("-alpha", a)
        except tk.TclError:
            return
        self._restyle()

    def _after(self, ms, fn):
        if not self._alive:
            return
        try:
            self._after_ids.append(self.top.after(int(ms), fn))
        except tk.TclError:
            pass

    def _cancel_timers(self):
        for aid in self._after_ids:
            try:
                self.top.after_cancel(aid)
            except (tk.TclError, ValueError):
                pass
        self._after_ids = []

    def _on_click(self, _ev=None):
        self.dismiss()

    def _on_right_click(self, _ev=None):
        """Dismiss, then snooze if the caller wired one. With no ``on_snooze``
        it is a plain dismiss -- which is exactly why the hint line is a
        parameter (see ``DEFAULT_HINT``): a toast that cannot snooze must not
        advertise one."""
        cb = self._on_snooze
        self.dismiss()
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    # ── public surface ───────────────────────────────────────────────────────
    @property
    def hwnd(self):
        return self._hwnd

    @property
    def size(self):
        """The toast's ACTUAL ``(width, height)`` in physical px.

        NOT the ``width=``/``height=`` the caller passed: those are design px
        at the 96-dpi baseline and this is what they became on this display
        (see ``_size_for_display``). A caller that needs to position the toast
        itself — the FC HUD computes a fallback anchor with ``place_over`` —
        must measure with THIS, or it centres a box of the wrong size."""
        return (self._w, self._h)

    @property
    def max_size(self):
        """The effective ``(width, height)`` growth ceiling — ``(MAX_W,
        MAX_H)`` scaled for this display, floored at the caller's own scaled
        box.

        ``size == max_size`` on an axis USUALLY means the measured growth was
        CLAMPED there, i.e. absurd content is clipped at the window edge — but
        it is a hint, not a test, and it fails in both directions. At or below
        the baseline there is no growth step at all, so an over-long body in
        a box under the ceiling clips there (exactly as it shipped) without
        the two ever being equal. And the two ARE equal with nothing clamped
        anywhere when the caller's own scaled box already reaches the scaled
        ceiling — a ``height_for`` of a 40-line intel report does — because
        the floor raised ``max_size`` to ``size``, not because the growth was
        cut down to it."""
        return (self._max_w, self._max_h)

    def current_alpha(self):
        """Last requested window alpha (mirror for tests / logging)."""
        return self._alpha

    @property
    def alive(self):
        return self._alive

    @property
    def rect(self):
        """Current ``(left, top, right, bottom)`` rect in physical px, or None."""
        if self._x is None or self._y is None:
            return None
        return (self._x, self._y, self._x + self._w, self._y + self._h)

    def update_text(self, *, title=None, subtitle=None, body=None,
                    bounds_rect=None, reset_timer=True):
        """Update toast text in place, optionally grow to fit and reset timer."""
        if not self._alive:
            return False
        if title is not None:
            try:
                self._title_lbl.configure(text=str(title))
            except tk.TclError:
                return False
        if subtitle is not None and self._subtitle_lbl is not None:
            try:
                self._subtitle_lbl.configure(text=str(subtitle))
            except tk.TclError:
                return False
        if body is not None:
            try:
                self._body_lbl.configure(text=str(body))
            except tk.TclError:
                return False
        if reset_timer:
            self._cancel_timers()
            if self._alpha < ALPHA:
                self._set_alpha(ALPHA)
            self._after(RETOP_MS, self._retop_once)
            self._after(int(self._seconds * 1000), self._begin_fade)
        try:
            self.top.update_idletasks()
            req_w = int(self.top.winfo_reqwidth())
            req_h = int(self.top.winfo_reqheight())
        except tk.TclError:
            return True
        new_w = max(self._w, min(req_w, self._max_w))
        new_h = max(self._h, min(req_h, self._max_h))
        if self._x is not None and self._y is not None:
            x, y = self._x, self._y
            if bounds_rect is not None:
                try:
                    bl, bt, br, bb = (int(v) for v in bounds_rect)
                    if br > bl and bb > bt:
                        x = max(bl, min(x, br - new_w))
                        y = max(bt, min(y, bb - new_h))
                except (TypeError, ValueError):
                    pass
            if (x, y, new_w, new_h) != (self._x, self._y, self._w, self._h):
                self._x, self._y, self._w, self._h = x, y, new_w, new_h
                try:
                    self._win32.set_window_pos(self._hwnd, x, y, new_w, new_h)
                except Exception:
                    pass
        else:
            self._w, self._h = new_w, new_h
        return True

    def show(self, client_rect, fallback_xy=None):
        """Place over ``client_rect`` (EDGES, physical px) and start the hold.

        Falls back to ``fallback_xy`` when the rect is missing/degenerate; with
        neither, the toast is not shown at all and self-destructs — better than
        parking a mystery box at (0, 0)."""
        if not self._alive:
            return False
        xy = place_over(client_rect, self._w, self._h)
        if xy is None:
            xy = fallback_xy
        if xy is None:
            self.dismiss()
            return False
        x, y = int(xy[0]), int(xy[1])
        self._x, self._y = x, y
        # Map INVISIBLE, place, then raise the opacity. The Toplevel carries no
        # Tk geometry (placement is SetWindowPos-only, physical px), so anything
        # that lets it paint before the move — a stray update_idletasks() in
        # particular — can flash it opaque at Tk's default position
        # (primary-monitor top-left) for one frame before it jumps over the
        # client. The shipped precedent, TileWindow.place, deiconifies and places
        # with NOTHING in between; do the same, and belt-and-braces it with
        # alpha 0 across the map. Each _set_alpha re-asserts the ex-style word,
        # which -alpha rewrites on the opaque<->layered transition.
        self._set_alpha(0.0)
        try:
            self.top.deiconify()
        except tk.TclError:
            return False
        try:
            self._win32.set_window_pos(self._hwnd, x, y, self._w, self._h)
        except Exception:
            pass
        self._set_alpha(ALPHA)
        self._after(RETOP_MS, self._retop_once)
        self._after(int(self._seconds * 1000), self._begin_fade)
        return True

    def _retop_once(self):
        if not self._alive:
            return
        try:
            self._win32.retop(self._hwnd)
        except Exception:
            pass

    def _begin_fade(self, step=0):
        if not self._alive:
            return
        if step >= FADE_STEPS:
            self.dismiss()
            return
        self._set_alpha(ALPHA * (1.0 - (step + 1) / float(FADE_STEPS)))
        self._after(max(1, FADE_MS // FADE_STEPS),
                    lambda: self._begin_fade(step + 1))

    def dismiss(self):
        """Destroy the toast. Idempotent; safe from a bound callback."""
        if not self._alive:
            return
        self._alive = False
        self._cancel_timers()
        try:
            self.top.destroy()
        except tk.TclError:
            pass
        cb = self._on_dismiss
        if cb is not None:
            try:
                cb()
            except Exception:
                pass
