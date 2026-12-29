"""The Quick Capture popup: its button, or "Intel" typed in any EVE chat channel.

A small always-on-top window with a live PREVIEW of the saved overview area
and three buttons:

* **Pick area**: drag a box over the overview once; it is remembered
  (``config["overview_scan"]["region"]``, shared with the Advanced
  Capture window), so later popups capture straight away.
* **Capture**: take one screenshot of the area. Press it again after
  scrolling the overview: every capture of this popup is one EPISODE, and
  pilots seen in several captures are merged.
* **Done**: close the popup and hand the captures to FCTool for reading
  (OCR, ESI check), which lands in the Intel tab's capture list.

Closing the popup (X / Esc) discards its captures (after asking, when there
are any).

The preview is for aiming only: it is redrawn about once a second while the
popup is open and is never read or kept. Only a Capture press produces
anything that is read, so the tool still reads nothing on its own.

Tk only; the host passes the screen access in as callables (see
:class:`IntelCapturePopup`), so this module grabs no pixels itself and is
testable under Xvfb.
"""
from __future__ import annotations

import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable

from screen_capture import FULLSCREEN_TIP
from ui_helpers import attach_tooltip
from ui_theme import BG_DARK, BORDER_COLOR, FG_ACCENT, FG_DIM, FG_GREEN, FG_RED, FG_TEXT

FONT = ("Consolas", 9)
FONT_B = ("Consolas", 10, "bold")


def centre_on(work, size, screen=None):
    """``(x, y)`` that centres a ``size = (w, h)`` window exactly on ``work``
    (work-area EDGES ``(l, t, r, b)``), kept inside it. With no ``work``, the
    same on ``screen`` (x, y, w, h); with neither, a 1920x1080 desktop."""
    w, h = size
    if work and work[2] > work[0] and work[3] > work[1]:
        l, t, r, b = work
    else:
        sx, sy, sw, sh = screen if screen and screen[2] > 0 else (0, 0, 1920, 1080)
        l, t, r, b = sx, sy, sx + sw, sy + sh
    x = l + ((r - l) - w) // 2
    y = t + ((b - t) - h) // 2
    return (int(max(l, min(x, r - w))), int(max(t, min(y, b - h))))


def _overlaps(a, b) -> bool:
    if not a or not b:
        return False
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def shrink(rgb, max_w: int, max_h: int):
    """Box-filter ``rgb`` (HxWx3 uint8) down to fit ``max_w x max_h`` (never
    up). numpy only: the preview must not need Pillow."""
    import numpy as np
    h, w = rgb.shape[:2]
    step = max(1, -(-w // max(1, max_w)), -(-h // max(1, max_h)))
    if step == 1:
        return rgb
    hh, ww = (h // step) * step, (w // step) * step
    if hh == 0 or ww == 0:
        return rgb[::step, ::step]
    block = rgb[:hh, :ww].reshape(hh // step, step, ww // step, step, -1)
    return block.mean(axis=(1, 3)).astype(np.uint8)


def photo_of(rgb, max_w: int, max_h: int) -> tk.PhotoImage:
    small = shrink(rgb, max_w, max_h)
    h, w = small.shape[:2]
    ppm = b"P6 %d %d 255\n" % (w, h) + small[:, :, :3].tobytes()
    return tk.PhotoImage(data=ppm, format="PPM")


class IntelCapturePopup:
    """One capture popup. The host supplies:

    ``get_region()``           the saved area (x, y, w, h) or None
    ``pick_region(done)``      run the drag-to-select overlay; ``done(box|None)``
                               (the popup hides itself around it)
    ``grab(region)``           one screenshot -> HxWx3 RGB array; raises with
                               a user-facing message on failure
    ``on_done(captures)``      Done pressed with >= 1 capture
    ``on_close()``             the popup went away (either way)
    ``screen``                 (x, y, w, h) of the virtual desktop
    ``work_area``              work-area EDGES (l, t, r, b) of the monitor to
                               open on (the sender's), or None for ``screen``
    ``anchor``                 the sending character's client rect, or None

    The popup opens exactly centred on ``work_area`` and NEVER moves itself
    afterwards: picking an area or capturing (which hide it for a moment)
    puts it back where the user left it.
    """

    PREVIEW_W, PREVIEW_H = 380, 280
    THUMB_H = 46
    LIVE_MS = 1000
    SIZE = (412, 470)

    def __init__(self, parent: tk.Misc, *, title: str,
                 get_region: Callable, pick_region: Callable, grab: Callable,
                 on_done: Callable, on_close: Callable | None = None,
                 screen=None, anchor=None, work_area=None,
                 live_preview: bool = True):
        self._get_region = get_region
        self._pick = pick_region
        self._grab = grab
        self._on_done = on_done
        self._on_close = on_close
        self._screen = screen
        self._work_area = work_area
        self._live = live_preview
        self.captures: list = []
        self._photos: list = []          # keep PhotoImages alive
        self._live_after = None
        self._busy = False
        self._closed = False

        win = self.win = tk.Toplevel(parent)
        win.withdraw()        # stay unmapped until _place_initial has centred it
        win.title(title)
        win.configure(bg=BG_DARK)
        win.resizable(False, False)
        try:
            win.attributes("-topmost", True)
        except tk.TclError:
            pass
        win.protocol("WM_DELETE_WINDOW", self.cancel)
        win.bind("<Escape>", lambda e: self.cancel())
        win.bind("<Return>", lambda e: self.capture())
        self._build(title)
        self._refresh_state()
        self._place_initial()
        self._schedule_live(150)
        try:
            win.lift()
            win.focus_force()
        except tk.TclError:
            pass

    # -- layout -------------------------------------------------------------
    def _build(self, title):
        win = self.win
        tk.Label(win, text="■ " + title, font=FONT_B, fg=FG_ACCENT, bg=BG_DARK,
                 anchor="w").pack(fill=tk.X, padx=10, pady=(8, 2))
        frame = tk.Frame(win, bg="black", highlightbackground=BORDER_COLOR,
                         highlightthickness=1, width=self.PREVIEW_W,
                         height=self.PREVIEW_H)
        frame.pack(padx=10, pady=4)
        frame.pack_propagate(False)       # fixed pixel size, text or image
        self.preview = tk.Label(frame, bg="black", fg=FG_DIM, font=FONT,
                                compound="center", wraplength=self.PREVIEW_W - 20)
        self.preview.pack(fill=tk.BOTH, expand=True)
        self.thumbs = tk.Frame(win, bg=BG_DARK, height=self.THUMB_H + 4)
        self.thumbs.pack(fill=tk.X, padx=10)
        self.count_var = tk.StringVar(value="")
        tk.Label(win, textvariable=self.count_var, font=FONT, fg=FG_TEXT,
                 bg=BG_DARK, anchor="w").pack(fill=tk.X, padx=10)
        row = tk.Frame(win, bg=BG_DARK)
        row.pack(fill=tk.X, padx=10, pady=6)
        self.pick_btn = ttk.Button(row, text="Pick area", style="Dark.TButton",
                                   command=self.pick)
        self.pick_btn.pack(side=tk.LEFT)
        self.capture_btn = ttk.Button(row, text="Capture", style="Dark.TButton",
                                      command=self.capture)
        self.capture_btn.pack(side=tk.LEFT, padx=6)
        self.done_btn = ttk.Button(row, text="Done", style="Dark.TButton",
                                   command=self.done)
        self.done_btn.pack(side=tk.RIGHT)
        for btn in (self.pick_btn, self.capture_btn):
            attach_tooltip(btn, FULLSCREEN_TIP, topmost=True)
        self.mode_hint = tk.Label(win, text=FULLSCREEN_TIP, font=FONT, fg=FG_DIM,
                                  bg=BG_DARK, anchor="w", justify=tk.LEFT,
                                  wraplength=self.SIZE[0] - 20)
        self.mode_hint.pack(fill=tk.X, padx=10, pady=(0, 4))
        self.status = tk.Label(win, text="", font=FONT, fg=FG_DIM, bg=BG_DARK,
                               anchor="w", justify=tk.LEFT,
                               wraplength=self.SIZE[0] - 20)
        self.status.pack(fill=tk.X, padx=10, pady=(0, 8))

    def _place_initial(self):
        """Centre on the work area, using the window's ACTUAL size (per-monitor
        DPI scaling makes it differ from SIZE). Called once, at open."""
        size = self.SIZE
        try:
            try:
                self.win.update_idletasks()
                rw, rh = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
                if rw > 1 and rh > 1:
                    size = (rw, rh)
            except tk.TclError:
                pass
            x, y = centre_on(self._work_area, size, self._screen)
            try:
                self.win.geometry(f"+{x}+{y}")
            except tk.TclError:
                pass
        finally:
            # The window was withdrawn in __init__ so it never maps at
            # Windows' default cascade spot; show it only once positioned.
            try:
                self.win.deiconify()
            except tk.TclError:
                pass

    def _pos(self):
        try:
            self.win.update_idletasks()
            return (self.win.winfo_x(), self.win.winfo_y())
        except tk.TclError:
            return None

    def _restore_pos(self, pos):
        if pos is None:
            return
        try:
            self.win.geometry(f"+{pos[0]}+{pos[1]}")
        except tk.TclError:
            pass

    def rect(self):
        try:
            self.win.update_idletasks()
            return (self.win.winfo_rootx(), self.win.winfo_rooty(),
                    self.win.winfo_width(), self.win.winfo_height())
        except tk.TclError:
            return None

    def exists(self) -> bool:
        try:
            return not self._closed and bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def set_status(self, text, color=FG_DIM):
        try:
            self.status.config(text=text, fg=color)
        except tk.TclError:
            pass

    def _refresh_state(self):
        region = self._get_region()
        n = len(self.captures)
        self.count_var.set(f"{n} capture{'s' if n != 1 else ''} in this episode"
                           + ("" if n else " - capture, scroll the overview, "
                              "capture again; then Done."))
        try:
            self.capture_btn.state(["!disabled"] if region else ["disabled"])
            self.done_btn.state(["!disabled"] if n else ["disabled"])
        except tk.TclError:
            pass
        if not region:
            self._show_text("No overview area yet.\n\nPress 'Pick area' and drag a "
                            "box over your overview, header row included. It is "
                            "remembered for next time.")
            self.set_status("Pick the area once; it is remembered.")

    def _show_text(self, text):
        try:
            self.preview.config(image="", text=text)
        except tk.TclError:
            pass

    def _show_rgb(self, rgb):
        photo = photo_of(rgb, self.PREVIEW_W, self.PREVIEW_H)
        self._preview_photo = photo
        try:
            self.preview.config(image=photo, text="")
        except tk.TclError:
            pass

    # -- live preview ---------------------------------------------------------
    def _schedule_live(self, ms=None):
        if not self._live or self._closed:
            return
        try:
            self._live_after = self.win.after(ms or self.LIVE_MS, self._live_tick)
        except tk.TclError:
            pass

    def _live_tick(self):
        self._live_after = None
        if self._closed:
            return
        region = self._get_region()
        if region and not self._busy:
            if _overlaps(self.rect(), region):
                self._show_text("Preview paused: this window is over the "
                                "capture area. Move it aside (Capture still "
                                "works: the window steps out of the way).")
            else:
                try:
                    self._show_rgb(self._grab(region))
                except Exception as exc:
                    self._show_text(f"Preview unavailable:\n{exc}")
        self._schedule_live()

    # -- actions --------------------------------------------------------------
    def pick(self):
        if self._busy or self._closed:
            return
        self._busy = True
        pos = self._pos()
        self.win.withdraw()

        def done(box):
            self._busy = False
            if self._closed:
                return
            try:
                self._restore_pos(pos)
                self.win.deiconify()
                self.win.lift()
            except tk.TclError:
                return
            if box is not None:
                self.set_status(f"Area saved: {box[2]}x{box[3]}. Press Capture.",
                                FG_GREEN)
            else:
                self.set_status("Area pick cancelled.")
            self._refresh_state()

        def start():
            try:
                self._pick(done)
            except Exception:
                done(None)      # a picker that fails is a cancel, never a stranded popup

        self.win.after(120, start)

    def capture(self):
        region = self._get_region()
        if self._busy or self._closed or not region:
            return
        self._busy = True
        if _overlaps(self.rect(), region):
            pos = self._pos()
            self.win.withdraw()
            self.win.after(120, lambda: self._do_capture(region, True, pos))
        else:
            self._do_capture(region, False)

    def _do_capture(self, region, reshow, pos=None):
        try:
            rgb = self._grab(region)
        except Exception as exc:
            rgb = None
            self.set_status(str(exc) or "Capture failed.", FG_RED)
        finally:
            self._busy = False
            if reshow and not self._closed:
                try:
                    self._restore_pos(pos)
                    self.win.deiconify()
                    self.win.lift()
                except tk.TclError:
                    pass
        if rgb is None:
            return
        try:
            from screen_capture import looks_blank
            if looks_blank(rgb):
                self.set_status("That capture is blank: is EVE minimised or in "
                                "exclusive fullscreen? Use windowed / fixed-window "
                                "mode.", FG_RED)
                return
        except Exception:
            pass
        self.captures.append(rgb)
        self._add_thumb(rgb)
        self._show_rgb(rgb)
        self.set_status(f"Captured at {time.strftime('%H:%M:%S')}. Scroll the "
                        "overview and Capture again, or press Done.", FG_GREEN)
        self._refresh_state()

    def _add_thumb(self, rgb):
        h = self.THUMB_H
        photo = photo_of(rgb, h * 3, h)
        self._photos.append(photo)
        lbl = tk.Label(self.thumbs, image=photo, bg=BG_DARK, bd=1,
                       relief=tk.SOLID)
        lbl.pack(side=tk.LEFT, padx=(0, 4), pady=2)
        kids = self.thumbs.winfo_children()
        if len(kids) > 6:            # keep the strip one row: show the latest
            kids[0].destroy()

    def done(self):
        if self._busy or self._closed or not self.captures:
            return
        caps = list(self.captures)
        self._close()
        self._on_done(caps)

    def cancel(self):
        if self._closed:
            return
        if self.captures:
            try:
                ok = messagebox.askyesno(
                    "Discard captures?",
                    f"Close without reading the {len(self.captures)} capture(s)?",
                    parent=self.win)
            except tk.TclError:
                ok = True
            if not ok:
                return
        self._close()

    def _close(self):
        self._closed = True
        if self._live_after is not None:
            try:
                self.win.after_cancel(self._live_after)
            except tk.TclError:
                pass
        try:
            self.win.destroy()
        except tk.TclError:
            pass
        if self._on_close is not None:
            self._on_close()

    def bring_to_front(self, anchor=None):
        """A second "Intel" while open: lift this one instead of a new popup.
        It is never moved. `anchor` is accepted for caller compatibility and
        unused. While Pick area / a capture hides the window, do nothing."""
        if self._busy or self._closed:
            return
        try:
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
        except tk.TclError:
            pass
