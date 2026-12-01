"""The pyfa-style pop-out that edits one TEMPORARY doctrine fit (plan
2026-11-30, Task 9).

:class:`TempFitWindow` composes three columns, left to right as pyfa lays them
out:

* the item browser (:class:`fit_item_browser.FitItemBrowser`): search, pills,
  double-click / ``Return`` to add, drag a hit onto the layout;
* the slot layout (:class:`fit_edit_view.FitLayoutView`, ``compact=True``) in
  a scrollable canvas: drag rows between slots, cargo and the drone bay, or
  right-click an item row for ``Remove`` / ``Move to cargo``
  (:data:`CONTEXT_ENTRIES`, each one ``_on_move`` -- the drag's own path);
* the resource bars (CPU, Powergrid, Calibration, Cargo, Drone bay,
  Bandwidth) above the stats readout (:class:`fit_sim_panel.FitStatsPanel`);

with ``Undo`` / ``Save as refit...`` / ``Discard`` / ``Close`` underneath.

The window is THIN: every edit is ONE ``fit_edit.try_move``.  Accepted ->
``undo.push`` + the host's ``on_change(after)`` + re-render + the bars from
``MoveResult.after_budgets`` + a stats request.  Refused -> the problems in
the layout's status line, and nothing else happens.  It never writes anything
anywhere: the HOST owns the temporary-fit session (``temp_fits``) and the MOTD.

Stats are NEVER computed here.  The window calls the injected
``request_stats(parsed, request)`` where ``request`` is a :class:`StatsRequest`
carrying the readout's options (``.tier``, ``.disciplines``, ``.ammo`` -- the
exact ``fit_sim_stats.simulate`` arguments) and is called back ON THE TK
THREAD as ``request(stats)`` or ``request(None, reason)``.  A superseded
request, or one answered after the window died, is dropped silently.

Owner decisions this module keeps:

* D8 -- ``Close`` and the window manager's close button HIDE the window; only
  ``Discard`` ends the temporary fit (via the host).  :meth:`mark_expired`
  shows a banner and leaves only ``Save as refit...`` and ``Close`` working.
* Review Focus 5 -- built with ``dogma_ready=False`` the rows render inert
  with the loading line, nothing can be added, the bars read ``--``;
  :meth:`set_dogma_ready` ``(True)`` re-renders live and paints the bars.
* The host REFUSES an edit by raising from ``on_change``; expiry is one-way
  (a new temporary fit gets a new window); with the simulator switched off
  (``fit_sim_panel.settings`` "enabled" False) there is no stats panel and no
  request is ever sent.

House rules (``docs/agents/map/facts.md``): a plain NON-MODAL ``Toplevel``
placed with ``ui_helpers.center_over`` (dialogs open centred over the main
window); **no ``grab_set()``** -- a grab deafens the FCPreview tiles (an AST
test pins it); Tk thread only; colours read from ``ui_theme`` at call time so
a palette applies; glyphs written as ``chr(...)``.
"""
from __future__ import annotations

import logging
import tkinter as tk
import weakref
from tkinter import font as tkfont
from tkinter import ttk
from typing import Callable

import dogma_data
import fit_edit
import fit_sim_links
import fit_sim_panel
import fit_sim_stats
import ui_theme
from fit_edit import RACKS, Pos
from fit_edit_view import (LOADING_STATUS, SHIFT_MASK, UNDO_SEQUENCES,
                           FitLayoutView)
from fit_item_browser import FitItemBrowser
from fit_models import ParsedFit
from ui_helpers import (attach_tooltip, begin_hidden, center_over,
                        parent_work_area)

log = logging.getLogger(__name__)

__all__ = ["TempFitWindow", "StatsRequest", "ResourceBar", "window_title",
           "EXPLAINER"]

_DASH = chr(0x2014)
_DOT = chr(0x00B7)
_ELLIPSIS = chr(0x2026)

EXPLAINER = ("The MOTD links this fit for its slot until the fleet ends, "
             "another fit is picked, or FCTool closes.")
EXPIRED_BANNER = "This temporary fit ended: {reason}."
EXPIRED_STATUS = ("Editing is off " + _DASH
                  + " Save as refit" + _ELLIPSIS + " keeps this fit.")
CHANGE_FAILED = "That change could not be applied."
UNDONE_STATUS = "Move undone."
MOVED_STATUS = "Moved."
BANDWIDTH_TIP = ("Drone bandwidth is shown for information only; it never "
                 "blocks a move.")

UNDO_LABEL = "Undo"
SAVE_LABEL = "Save as refit" + _ELLIPSIS
DISCARD_LABEL = "Discard"
CLOSE_LABEL = "Close"

REMOVE_LABEL = "Remove"
TO_CARGO_LABEL = "Move to cargo"
#: The right-click menu of an item row, per row kind: ``(label, destination
#: kind)``.  Each entry is ONE ``_on_move(src, Pos(<kind>))`` -- the drag's own
#: path (try_move checks, undo, ``on_change``, status).
CONTEXT_ENTRIES = {
    "slot": ((REMOVE_LABEL, "trash"), (TO_CARGO_LABEL, "hold")),
    "drone": ((REMOVE_LABEL, "trash"), (TO_CARGO_LABEL, "hold")),
    "cargo": ((REMOVE_LABEL, "trash"),),
}

SLOT_ORDER = ("high", "med", "low", "rig", "subsystem", "service")
SLOT_LABELS = {"high": "High Slots", "med": "Mid Slots", "low": "Low Slots",
               "rig": "Rigs", "subsystem": "Subsystems",
               "service": "Service Slots"}

#: ``(FitBudgets field, label, unit, blocking)`` in display order.  Bandwidth
#: is informational (owner decision D4): over is ORANGE, never red.
RESOURCES = (
    ("cpu", "CPU", " tf", True),
    ("pg", "Powergrid", " MW", True),
    ("calibration", "Calibration", "", True),
    ("cargo", "Cargo", " m3", True),
    ("drone_bay", "Drone bay", " m3", True),
    ("bandwidth", "Bandwidth", " Mbit/s", False),
)

# Category ids (SDE) the "fits this ship" predicate decides on.
_CAT_MODULE = 7
_CAT_CHARGE = 8
_CAT_DRONE = 18
_CAT_SUBSYSTEM = 32
_CAT_FIGHTER = 87
_ATTR_DRONE_CAPACITY = 283
_ATTR_FIGHTER_CAPACITY = 2055

_FONT = ("Consolas", 9)
_FONT_BOLD = ("Consolas", 9, "bold")
_TITLE_FONT = ("Consolas", 11, "bold")
#: The layout column is at least this many average characters wide.  Compact
#: rows put a weapon's charge on its own indented line
#: (``fit_edit_view.compact_module_text``), so the widest line is one NAME:
#: every charge (<= 44 + the 2-char indent), a charge stack in cargo
#: ("<44 chars> x10000"), 99 % of modules (<= 49; only a few officer modules
#: reach 58).  The column is elastic beyond that.
_CENTRE_CHARS = 52
#: The browser's columns when it is narrower than all six (Group and m3 go).
NARROW_BROWSER_COLUMNS = ("name", "slot", "cpu", "pg")
_BAR_HEIGHT = 6
#: Default window height (px at tk scaling 1.33) when the screen has room.
_DEFAULT_HEIGHT = 700
_MARGIN = 8


def window_title(name: str, hull_name: str) -> str:
    """``Temporary fit -- <name> . <hull>`` (em dash, middle dot)."""
    return f"Temporary fit {_DASH} {name} {_DOT} {hull_name}"


def _fmt(value: float) -> str:
    return f"{value:,.2f}"


class StatsRequest:
    """One stats request handed to the host's ``request_stats``.

    ``tier`` / ``disciplines`` / ``ammo`` are the ``fit_sim_stats.simulate``
    arguments the readout asks for (``links=tier``).  The host simulates on
    its worker and calls the request back ON THE TK THREAD: ``request(stats)``
    with a ``FitStats``, or ``request(None, reason)``.  A superseded request,
    or one answered after the window was destroyed, is dropped; calling it
    never raises.  It holds only a WEAK reference to the window, so a request
    parked in the host's worker queue never keeps a closed window alive."""

    __slots__ = ("tier", "disciplines", "ammo", "_window", "_gen")

    def __init__(self, window: "TempFitWindow", gen: int, *, tier: str,
                 disciplines: str, ammo: str) -> None:
        self.tier = tier
        self.disciplines = disciplines
        self.ammo = ammo
        self._window = weakref.ref(window)
        self._gen = gen

    @property
    def current(self) -> bool:
        w = self._window()
        return (w is not None and not w._destroyed
                and w.stats_panel is not None
                and self._gen == w._stats_gen)

    def __call__(self, stats=None, reason: str = "") -> None:
        if not self.current:
            return
        panel = self._window().stats_panel
        try:
            if stats is None:
                panel.set_unavailable(str(reason or ""))
            else:
                panel.set_result(stats)
        except tk.TclError:
            pass
        except Exception:
            log.exception("temp fit window: painting stats failed")


class ResourceBar:
    """One resource row: ``Name   used / total unit`` over a thin bar.
    ``blocking=False`` (bandwidth) paints an overflow orange, not red."""

    def __init__(self, parent, name: str, unit: str, blocking: bool) -> None:
        self.name = name
        self.unit = unit
        self.blocking = blocking
        self.used: float | None = None
        self.total: float | None = None
        self.over = False
        self.text = "--"
        bg = ui_theme.BG_PANEL
        self.frame = tk.Frame(parent, bg=bg)
        top = tk.Frame(self.frame, bg=bg)
        top.pack(fill=tk.X)
        self.name_label = tk.Label(top, text=name, font=_FONT_BOLD, bg=bg,
                                   fg=ui_theme.FG_DIM, anchor=tk.W)
        self.name_label.pack(side=tk.LEFT)
        self.value_label = tk.Label(top, text=self.text, font=_FONT, bg=bg,
                                    fg=ui_theme.FG_TEXT, anchor=tk.E)
        self.value_label.pack(side=tk.RIGHT)
        self.canvas = tk.Canvas(self.frame, height=_BAR_HEIGHT, bg=ui_theme.
                                BG_ENTRY, highlightthickness=0, bd=0)
        self.canvas.pack(fill=tk.X, pady=(1, 0))
        self.canvas.bind("<Configure>", lambda _e: self._draw(), add="+")
        if not blocking:
            attach_tooltip(self.name_label, BANDWIDTH_TIP)

    @property
    def colour(self) -> str:
        if self.over:
            return ui_theme.FG_RED if self.blocking else ui_theme.FG_ORANGE
        return ui_theme.FG_ACCENT

    def set(self, budget) -> None:
        """Paint one ``fit_edit.Budget``; None = unknown (``--``)."""
        if budget is None:
            self.used = self.total = None
            self.over = False
            self.text = "--"
        else:
            self.used, self.total = budget.used, budget.total
            self.over = bool(budget.over)
            self.text = f"{_fmt(budget.used)} / {_fmt(budget.total)}{self.unit}"
        try:
            self.value_label.configure(
                text=self.text,
                fg=self.colour if self.over else ui_theme.FG_TEXT)
        except tk.TclError:
            return
        self._draw()

    def _draw(self) -> None:
        try:
            canvas = self.canvas
            canvas.delete("all")
            if self.used is None:
                return
            width = canvas.winfo_width()
            total = self.total or 0.0
            if total > 0:
                frac = max(0.0, min(1.0, self.used / total))
            else:
                frac = 1.0 if self.used > 0 else 0.0
            if frac > 0 and width > 1:
                canvas.create_rectangle(0, 0, max(1, int(width * frac)),
                                        _BAR_HEIGHT, fill=self.colour,
                                        width=0)
        except tk.TclError:
            pass


class TempFitWindow:
    """The pop-out for one :class:`temp_fits.TempFit`.

    ``master``            the main window (the dialog is centred over it).
    ``temp``              the ``TempFit`` (its ``key`` keys the undo history,
                          its ``name`` titles the window, ``parsed`` is the
                          starting fit, ``expired`` is honoured).
    ``hull_name``         the hull's display name (title).
    ``index``             a built ``fit_item_search.SearchIndex`` or None
                          (``Loading items...`` until :meth:`set_index`).
    ``name_of``           ``type_id -> name | None`` (Tk-thread safe: no ESI).
    ``on_change(parsed)`` every accepted edit and every undo, with the NEW fit,
                          BEFORE the window commits it.  **To refuse the edit
                          the host RAISES** (e.g. the session says the fit has
                          expired): the window then commits nothing and shows
                          :data:`CHANGE_FAILED`.  The host may call
                          :meth:`refresh` from inside ``on_change``; that echo
                          is absorbed (no second render).
    ``on_save_as_refit()`` / ``on_discard()``  the two buttons (the host asks
                          for the refit name; Discard asks nothing).
    ``on_close()``        optional: the USER closed the window (``Close`` or
                          the title-bar X), called right AFTER the hide (the
                          host pushes the MOTD). Never from :meth:`hide`,
                          :meth:`destroy` or Discard; a raise is logged.
    ``request_stats(parsed, request)``  see :class:`StatsRequest`.
    ``dogma_ready``       whether ``dogma_data`` is loaded.
    ``group_name_of``     ``group_id -> name | None`` for maxGroupFitted
                          refusals (optional).
    ``stats_settings``    optional ``fit_sim_panel.settings(config)`` 4-tuple
                          ``(enabled, tier, disciplines, ammo_mode)`` (or the
                          3-tuple without ``enabled``).  ``enabled`` False =
                          the simulator is off: no stats panel, no requests.
                          The pickers are per window and never persisted.

    Expiry is one-way: there is no un-expire.  A new temporary fit for the
    slot gets a NEW window from the host.

    Keys: ``Ctrl+Z`` (``<Control-z>``, and ``<Control-Z>`` for Caps Lock;
    outside text fields) undoes, the same chords the library pane binds;
    ``Ctrl+Shift+Z`` (the Shift bit) is deliberately left alone there and
    here.
    """

    def __init__(self, master, temp, *, hull_name: str, index,
                 name_of: Callable[[int], str | None],
                 on_change: Callable[[ParsedFit], None],
                 on_save_as_refit: Callable[[], None],
                 on_discard: Callable[[], None],
                 request_stats: Callable[[ParsedFit, Callable], None],
                 dogma_ready: bool,
                 group_name_of: Callable[[int], str | None] | None = None,
                 stats_settings=None,
                 on_close: Callable[[], None] | None = None) -> None:
        self.master = master
        self._on_close = on_close
        self._temp = temp
        self._hull_name = str(hull_name or "")
        self._name_of = name_of
        self._group_name_of = group_name_of
        self._on_change = on_change
        self._on_save_as_refit = on_save_as_refit
        self._on_discard = on_discard
        self._request_stats_fn = request_stats
        self._dogma_ready = bool(dogma_ready)
        self._expired: str | None = None
        self._destroyed = False
        self._parsed: ParsedFit = temp.parsed
        self._budgets = None
        #: The MoveResult that produced the fit shown (or a seed built from
        #: ``budgets(parsed)``) -- handed to ``try_move`` as ``previous``.
        self._last_result = None
        self._fits_cache = None
        self._stats_gen = 0
        self._in_change = False
        self._echo_expired: str | None = None
        self._browser_full_w = 0
        self._browser_narrow = False
        self._undo = fit_edit.UndoStack(limit=20)
        self._index = index               # handed to the browser in _build
        #: The ONE right-click menu (a child of the window, refilled per
        #: right-click), None until the first one.
        self.context_menu: tk.Menu | None = None

        enabled, tier, disciplines, ammo = self._seed_settings(stats_settings)
        self._stats_enabled = enabled
        self._default_ammo = ammo

        bg = ui_theme.BG_DARK
        self.win = tk.Toplevel(master, bg=bg)
        self.win.title(window_title(temp.name, self._hull_name))
        restore = begin_hidden(self.win)
        try:
            self._tier_var = tk.StringVar(master=self.win, value=tier)
            self._disciplines_var = tk.StringVar(master=self.win,
                                                 value=disciplines)
            self._ammo_var = tk.StringVar(
                master=self.win, value=fit_sim_panel.ammo_label(ammo))
            self._build()
            self.win.protocol("WM_DELETE_WINDOW", self.close)
            self.win.bind("<MouseWheel>", self._on_wheel, add="+")
            for sequence in UNDO_SEQUENCES:
                self.win.bind(sequence, self._on_ctrl_z, add="+")
            self.win.bind("<Destroy>", self._on_win_destroy, add="+")
            size = self._size_window()
            center_over(self.win, master, size=size, hide=restore is None)
        finally:
            if restore is not None:
                restore()

        self._seed_result()
        self._paint_bars()
        self._refresh_buttons()
        self._request_stats()
        if getattr(temp, "expired", None):
            self.mark_expired(temp.expired)

    # -- construction --------------------------------------------------------------
    @staticmethod
    def _seed_settings(settings) -> tuple[bool, str, str, str]:
        enabled = True
        tier = fit_sim_panel.DEFAULTS["sim_links_tier"]
        disciplines = fit_sim_panel.DEFAULTS["sim_links_disciplines"]
        ammo = fit_sim_panel.DEFAULTS["sim_ammo"]
        try:
            values = tuple(settings or ())
            if len(values) == 4:
                enabled = bool(values[0])
                values = values[1:]
            if len(values) == 3:
                t, d, a = (str(v) for v in values)
                tier = t if t in fit_sim_links.TIERS else tier
                disciplines = (d if d in fit_sim_links.DISCIPLINE_MODES
                               else disciplines)
                ammo = a if a in fit_sim_stats.AMMO_MODES else ammo
        except TypeError:
            pass
        return enabled, tier, disciplines, ammo

    def _build(self) -> None:
        bg = ui_theme.BG_DARK
        win = self.win
        title = window_title(self._temp.name, self._hull_name)

        self._header = tk.Frame(win, bg=bg)
        self._header.pack(side=tk.TOP, fill=tk.X, padx=_MARGIN,
                          pady=(_MARGIN, 2))
        self.title_label = tk.Label(self._header, text=title,
                                    font=_TITLE_FONT, bg=bg,
                                    fg=ui_theme.FG_ACCENT, anchor=tk.W)
        self.title_label.pack(anchor=tk.W)
        self.explainer_label = tk.Label(self._header, text=EXPLAINER,
                                        font=_FONT, bg=bg, fg=ui_theme.FG_DIM,
                                        anchor=tk.W)
        self.explainer_label.pack(anchor=tk.W)
        self.banner_label = tk.Label(win, text="", font=_FONT_BOLD,
                                     bg=ui_theme.BG_PANEL,
                                     fg=ui_theme.FG_RED, anchor=tk.W,
                                     padx=6, pady=3)

        # Bottom row BEFORE the body, so a short window never clips it.
        bottom = tk.Frame(win, bg=bg)
        bottom.pack(side=tk.BOTTOM, fill=tk.X, padx=_MARGIN, pady=_MARGIN)
        self.undo_button = ttk.Button(bottom, text=UNDO_LABEL,
                                      style="Dark.TButton",
                                      command=self.undo)
        self.save_button = ttk.Button(bottom, text=SAVE_LABEL,
                                      style="Dark.TButton",
                                      command=self._save_clicked)
        self.discard_button = ttk.Button(bottom, text=DISCARD_LABEL,
                                         style="Dark.TButton",
                                         command=self._discard_clicked)
        self.close_button = ttk.Button(bottom, text=CLOSE_LABEL,
                                       style="Dark.TButton",
                                       command=self.close)
        self.undo_button.pack(side=tk.LEFT)
        self.close_button.pack(side=tk.RIGHT)
        self.discard_button.pack(side=tk.RIGHT, padx=(0, 6))
        self.save_button.pack(side=tk.RIGHT, padx=(0, 6))
        self.buttons = (self.undo_button, self.save_button,
                        self.discard_button, self.close_button)

        body = tk.Frame(win, bg=bg)
        body.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=_MARGIN)
        body.grid_rowconfigure(0, weight=1)
        # Browser and layout share any extra width; the right column keeps
        # its requested width.
        body.grid_columnconfigure(0, weight=1)
        body.grid_columnconfigure(1, weight=1)
        self._body = body

        # -- left: the item browser ----------------------------------------------
        left = tk.Frame(body, bg=bg)
        left.grid(row=0, column=0, sticky="nsew")

        # -- centre: the layout in a scrollable canvas ----------------------------
        centre = tk.Frame(body, bg=bg)
        centre.grid(row=0, column=1, sticky="nsew", padx=(6, 6))
        width = tkfont.Font(root=self.win, font=_FONT).measure("0")
        width = width * _CENTRE_CHARS
        self._canvas = tk.Canvas(centre, bg=bg, highlightthickness=0, bd=0,
                                 width=width, height=200)
        scroll = ttk.Scrollbar(centre, orient=tk.VERTICAL,
                               command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._inner = tk.Frame(self._canvas, bg=bg)
        self._inner_item = self._canvas.create_window(0, 0,
                                                      window=self._inner,
                                                      anchor="nw")
        self._inner.bind("<Configure>", self._on_inner_configure, add="+")
        self._canvas.bind("<Configure>", self._on_canvas_configure, add="+")
        self.view = FitLayoutView(
            self._inner, self._parsed, slot_order=SLOT_ORDER,
            slot_labels=SLOT_LABELS, mark_line=self._mark_line,
            on_move=self._on_move, dogma_ready=self._dogma_ready,
            name_of=self._name_of, compact=True,
            group_name_of=self._group_name_of, on_context=self._on_context)
        self.view.frame.pack(fill=tk.X)

        # The browser is built after the view so it can take its controller.
        self.browser = FitItemBrowser(left, index=self._index,
                                      on_add=self._on_add,
                                      fits_for=self.fits_for,
                                      controller=self.view.controller)
        self.browser.frame.pack(fill=tk.BOTH, expand=True)
        left.bind("<Configure>", self._on_left_configure, add="+")

        # -- right: resource bars over the stats readout -------------------------
        right = tk.Frame(body, bg=ui_theme.BG_PANEL)
        right.grid(row=0, column=2, sticky="nsew")
        bars = tk.Frame(right, bg=ui_theme.BG_PANEL)
        bars.pack(side=tk.TOP, fill=tk.X, padx=6, pady=(6, 4))
        self.bars = []
        for _field, label, unit, blocking in RESOURCES:
            bar = ResourceBar(bars, label, unit, blocking)
            bar.frame.pack(fill=tk.X, pady=(0, 4))
            self.bars.append(bar)
        self.stats_panel = None
        if self._stats_enabled:
            self.stats_panel = fit_sim_panel.FitStatsPanel(
                right, tier_var=self._tier_var,
                disciplines_var=self._disciplines_var,
                ammo_var=self._ammo_var, on_change=self._request_stats)
            self.stats_panel.frame.pack(side=tk.TOP, fill=tk.X, padx=6,
                                        pady=(4, 6))
        self.columns = (left, centre, right)

    def _size_window(self) -> tuple[int, int]:
        """Minimum size = what the three columns, the header and the button
        row request, measured with the ammo box at its WIDEST
        (``fit_sim_panel.AMMO_COMBO_MAX_CHARS``) so a long charge name offered
        later never pushes a column off; the first size is that width and a
        comfortable height, both clamped to the monitor the window opens on."""
        win = self.win
        if self.stats_panel is not None:
            try:
                self.stats_panel.ammo_combo.configure(
                    width=fit_sim_panel.AMMO_COMBO_MAX_CHARS)
            except tk.TclError:
                pass
        win.update_idletasks()
        self._browser_full_w = int(self.columns[0].winfo_reqwidth())
        min_w = int(win.winfo_reqwidth())
        min_h = int(win.winfo_reqheight())
        area = parent_work_area(win, self.master)
        if area is not None:
            avail_w = max(200, area[2] - area[0] - 2 * _MARGIN)
            avail_h = max(200, area[3] - area[1] - 2 * _MARGIN)
        else:
            avail_w = max(200, int(win.winfo_screenwidth()) - 2 * _MARGIN)
            avail_h = max(200, int(win.winfo_screenheight()) - 2 * _MARGIN)
        min_w, min_h = min(min_w, avail_w), min(min_h, avail_h)
        win.minsize(min_w, min_h)
        scale = float(win.tk.call("tk", "scaling")) / 1.3333
        height = min(max(min_h, int(_DEFAULT_HEIGHT * max(scale, 0.75))),
                     avail_h)
        win.geometry(f"{min_w}x{height}")
        return (min_w, height)

    # -- public --------------------------------------------------------------------
    @property
    def parsed(self) -> ParsedFit:
        """The fit as the window shows it now."""
        return self._parsed

    @property
    def expired(self) -> str | None:
        return self._expired

    @property
    def stats_enabled(self) -> bool:
        return self._stats_enabled

    def show(self) -> None:
        """Bring the window back (D6 re-opens it): deiconify + lift + focus."""
        if self._destroyed:
            return
        try:
            self.win.deiconify()
            self.win.lift()
            self.win.focus_set()
        except tk.TclError:
            pass

    def close(self) -> None:
        """The USER's close (``Close`` and the title-bar X): :meth:`hide`,
        then the host's ``on_close``. The hide always happens first, so a
        raising ``on_close`` (logged) cannot keep the window up."""
        if self._destroyed:
            return
        self.hide()
        if self._on_close is None:
            return
        try:
            self._on_close()
        except Exception:
            log.exception("temp fit window: on_close failed")

    def hide(self) -> None:
        """Hide, never discard (D8); :meth:`close` is the user's way here.
        A drag in flight is cancelled first (no orphan ghost)."""
        if self._destroyed:
            return
        try:
            self.view.controller.cancel()
        except Exception:
            pass
        try:
            self.win.withdraw()
        except tk.TclError:
            pass

    def refresh(self, temp) -> None:
        """Adopt the host's current ``TempFit``.  Re-renders only when its fit
        differs from the one shown, so the host echoing an edit back costs
        nothing -- and an echo from INSIDE ``on_change`` is absorbed entirely
        (the window commits that edit itself right after).  An expired
        ``temp`` expires the window (one-way)."""
        if self._destroyed or temp is None:
            return
        self._temp = temp
        reason = getattr(temp, "expired", None)
        if self._in_change:
            if reason:
                self._echo_expired = str(reason)
            return
        parsed = getattr(temp, "parsed", None)
        if parsed is not None and parsed != self._parsed:
            self._set_parsed(parsed)
        if reason and self._expired is None:
            self.mark_expired(reason)

    def mark_expired(self, reason) -> None:
        """D8: banner, editing off (drags, adds, Undo and Discard), while
        ``Save as refit...`` and ``Close`` keep working.  The rows stay as
        they are (the view is LOCKED, not re-rendered), so nothing jumps."""
        if self._destroyed:
            return
        self._expired = str(reason or "ended")
        try:
            self.banner_label.configure(
                text=EXPIRED_BANNER.format(reason=self._expired))
            if not self.banner_label.winfo_manager():
                self.banner_label.pack(side=tk.TOP, fill=tk.X, padx=_MARGIN,
                                       pady=(2, 4), after=self._header)
        except tk.TclError:
            pass
        self._fits_cache = None
        self.view.set_locked(True)
        self.view.set_status(EXPIRED_STATUS, error=False)
        self._refresh_buttons()

    def set_index(self, index) -> None:
        """Hand the browser its search index (built on the host's worker)."""
        if not self._destroyed:
            self.browser.set_index(index)

    def set_dogma_ready(self, ready: bool) -> None:
        """The dogma table finished loading (or went away): re-render, repaint
        the bars, re-run the browser's query and ask for stats again.  A call
        that changes nothing is a no-op: a live window keeps its status line,
        its browser selection and any drag in flight."""
        if self._destroyed or bool(ready) == self._dogma_ready:
            return
        self._dogma_ready = bool(ready)
        self._fits_cache = None
        self._seed_result()
        self.view.update_fit(self._parsed, self._dogma_ready)
        if self._expired is None:
            self.view.set_status("", error=False)
        self._paint_bars()
        self.browser.flush_query()
        if self._dogma_ready:
            self._request_stats()

    def undo(self) -> None:
        """Pop the last edit and re-apply the older fit through the accepted
        path (the host's ``on_change`` sees it, and may refuse it)."""
        if self._destroyed or not self._editable():
            return
        key = self._temp.key
        parsed = self._undo.pop(key)
        if parsed is None:
            return
        if not self._call_on_change(parsed):
            self._undo.push(key, parsed)
            self._after_change()
            return
        self._set_parsed(parsed)
        self.view.set_status(UNDONE_STATUS, error=False)
        self._refresh_buttons()
        self._after_change()

    def destroy(self) -> None:
        """Tear the window down.  Idempotent; late stats answers are dropped."""
        if self._destroyed:
            return
        self._destroyed = True
        for part in (self.view, self.browser):
            try:
                part.destroy()
            except Exception:
                pass
        try:
            self.win.destroy()
        except tk.TclError:
            pass

    def fits_for(self):
        """The browser's "fits this ship" predicate for the fit shown, or None
        while the dogma table is not loaded (or the fit expired).  The
        predicate depends on the hull and its subsystems only, so it is built
        once per ``(ship_type_id, subsystems)``; every type's answer is cached
        inside it (a Modules listing asks ~3,351 times on the Tk thread).
        Cargo-only items (charges, implants and boosters, deployables,
        anything not a module / drone / fighter / subsystem) and types the
        table does not carry are always True."""
        if not self._live_ready() or not dogma_data.is_loaded():
            return None
        parsed = self._parsed
        key = (parsed.ship_type_id, tuple(parsed.subsystems or ()))
        cached = self._fits_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            predicate = _fits_predicate(parsed)
        except dogma_data.DogmaUnavailable:
            return None
        self._fits_cache = (key, predicate)
        return predicate

    # -- moves ---------------------------------------------------------------------
    def _live_ready(self) -> bool:
        return self._dogma_ready and self._expired is None

    def _editable(self) -> bool:
        return self._expired is None and not self._destroyed

    def _try(self, src: Pos, dst: Pos):
        """One ``fit_edit.try_move`` on the fit shown; None when the table is
        not loaded (the loading line then shows)."""
        try:
            # ``previous`` = the result that produced the fit shown (or the
            # seed built from its budgets): try_move reuses its after_budgets
            # only when ``previous.after is parsed``, saving one evaluation.
            return fit_edit.try_move(self._parsed, src, dst,
                                     name_of=self._name_of,
                                     group_name_of=self._group_name_of,
                                     previous=self._last_result)
        except dogma_data.DogmaUnavailable:
            self.view.set_status(LOADING_STATUS, error=False)
            return None

    def _on_move(self, src: Pos, dst: Pos) -> None:
        """A drop from the layout view (or a browser drag)."""
        if self._destroyed or not self._live_ready():
            return
        result = self._try(src, dst)
        if result is None:
            return
        if not result.ok:
            self.view.set_status("; ".join(result.problems), error=True)
            return
        # Read the rows off the fit shown BEFORE ``_accept`` replaces it.
        self._accept(result, self._move_status(src, dst, result.notes))

    def _row_at(self, pos: Pos):
        """The module / stack ``pos`` addresses in the fit shown, else None."""
        parsed = self._parsed
        try:
            if pos.kind == "slot":
                rack = [m for m in parsed.modules if m.slot == pos.rack]
                return rack[pos.index] if pos.index >= 0 else None
            if pos.kind in ("cargo", "drone"):
                rows = parsed.cargo if pos.kind == "cargo" else parsed.drones
                return rows[pos.index] if pos.index >= 0 else None
        except (IndexError, TypeError, AttributeError):
            pass
        return None

    def _move_status(self, src: Pos, dst: Pos, notes) -> str:
        """The status line of an accepted move: the D2 charge notes FIRST
        (as in ``_on_add``), then what the move did -- "Removed X.", "Moved X
        to cargo.", "Replaced X with Y." -- else the notes alone or
        :data:`MOVED_STATUS`."""
        row = self._row_at(src)
        type_id = getattr(row, "type_id", 0) or src.type_id
        what = getattr(row, "name", None) or self._name(type_id)
        if src.kind in ("cargo", "drone"):
            what += f" x{getattr(row, 'quantity', src.quantity)}"
        action = None
        if dst.kind == "trash":
            action = f"Removed {what}."
        elif dst.kind in ("hold", "cargo") and src.kind != "new":
            action = f"Moved {what} to cargo."
        elif src.kind == "new" and dst.kind == "slot":
            try:
                charge = (dogma_data.has_type(src.type_id) and
                          dogma_data.type_category(src.type_id) == _CAT_CHARGE)
            except (dogma_data.DogmaUnavailable, KeyError):
                charge = False
            old = self._row_at(dst)
            if not charge and old is not None:
                old_name = old.name or self._name(old.type_id)
                action = f"Replaced {old_name} with {what}."
        if action is None:
            return "; ".join(notes) or MOVED_STATUS
        return "; ".join((*notes, action))

    def _on_add(self, type_id: int, quantity: int) -> None:
        """Double-click / Return in the browser: the first empty slot of the
        item's rack, else the cargo hold (drones: the drone bay)."""
        if self._destroyed or not self._live_ready():
            return
        try:
            quantity = max(1, int(quantity))
        except (TypeError, ValueError):
            quantity = 1
        src = Pos("new", type_id=int(type_id), quantity=quantity)
        try:
            rack = fit_edit.rack_of(src.type_id)
            category = (dogma_data.type_category(src.type_id)
                        if dogma_data.has_type(src.type_id) else 0)
        except dogma_data.DogmaUnavailable:
            self.view.set_status(LOADING_STATUS, error=False)
            return
        except KeyError:
            rack, category = None, 0
        name = self._name(src.type_id)
        slot_problems: tuple[str, ...] = ()
        if rack in RACKS:
            result = self._try(src, Pos("empty", rack))
            if result is None:
                return
            if result.ok:
                status = "; ".join(result.notes) or f"Added {name}."
                self._accept(result, status)
                return
            slot_problems = result.problems
        drone = category == _CAT_DRONE
        result = self._try(src, Pos("bay") if drone else Pos("hold"))
        if result is None:
            return
        if not result.ok:
            problems = list(slot_problems)
            problems += [p for p in result.problems if p not in problems]
            self.view.set_status("; ".join(problems), error=True)
            return
        where = "the drone bay" if drone else "the cargo"
        if slot_problems:
            status = (f"Not fitted ({slot_problems[0]}); {name} x{quantity} "
                      f"added to {where}.")
        else:
            status = f"Added {name} x{quantity} to {where}."
        if result.notes:
            status = "; ".join(result.notes) + "; " + status
        self._accept(result, status)

    def _on_context(self, src: Pos, event) -> None:
        """A right-click on an item row (``FitLayoutView(on_context=)``):
        post the row kind's :data:`CONTEXT_ENTRIES`.  No menu while editing
        is off (expired, table not loaded) or a drag is in flight.  No grab:
        ``tk_popup`` only, and the one menu is refilled, never re-created."""
        entries = CONTEXT_ENTRIES.get(src.kind)
        if (not entries or self._destroyed or not self._live_ready()
                or self.view.controller.active):
            return
        menu = self._fresh_context_menu()
        if menu is None:
            return
        shown = self._parsed
        for label, kind in entries:
            menu.add_command(
                label=label,
                command=lambda dst=Pos(kind): self._context_move(shown, src,
                                                                 dst))
        try:
            menu.tk_popup(int(event.x_root), int(event.y_root))
        except tk.TclError:
            pass
        finally:
            try:
                menu.grab_release()
            except tk.TclError:
                pass

    def _fresh_context_menu(self):
        """The window's one right-click menu, emptied (its entries' Tcl
        commands go with them) and themed from ``ui_theme`` at call time.  A
        child of the window, so it dies with it."""
        menu = self.context_menu
        try:
            if menu is None or not menu.winfo_exists():
                menu = self.context_menu = tk.Menu(self.win, tearoff=0)
            else:
                menu.delete(0, tk.END)
            menu.configure(bg=ui_theme.BG_PANEL, fg=ui_theme.FG_TEXT,
                           activebackground=ui_theme.FG_ACCENT,
                           activeforeground=ui_theme.BG_DARK)
        except tk.TclError:
            return None
        return menu

    def _context_move(self, shown: ParsedFit, src: Pos, dst: Pos) -> None:
        """A menu entry: the drag's single path, ``_on_move(src, dst)`` --
        dropped when the fit changed since the menu was posted (``src``
        indexes THAT fit), editing went off, or a drag started."""
        if (self._destroyed or self._parsed is not shown
                or not self._live_ready() or self.view.controller.active):
            return
        self._on_move(src, dst)            # LAST: it re-renders the view

    def _call_on_change(self, parsed: ParsedFit) -> bool:
        """The host's ``on_change``; False (and the failure status) when it
        raised -- the host's way to refuse an edit."""
        self._in_change = True
        try:
            self._on_change(parsed)
        except Exception:
            log.exception("temp fit window: on_change refused the edit")
            self.view.set_status(CHANGE_FAILED, error=True)
            return False
        finally:
            self._in_change = False
        return True

    def _after_change(self) -> None:
        """Apply an expiry the host reported from inside ``on_change``."""
        reason, self._echo_expired = self._echo_expired, None
        if reason and self._expired is None:
            self.mark_expired(reason)

    def _accept(self, result, status: str) -> None:
        """The ONE accepted-edit path: host first, then undo + re-render."""
        old = self._parsed
        if not self._call_on_change(result.after):
            self._after_change()
            return
        self._undo.push(self._temp.key, old)
        self._set_parsed(result.after, result)
        self.view.set_status(status, error=False)
        self._refresh_buttons()
        self._after_change()

    def _set_parsed(self, parsed: ParsedFit, result=None) -> None:
        """Show ``parsed``.  ``result`` = the accepted MoveResult that produced
        it (its budgets are reused); otherwise the budgets are computed.
        The browser is NOT re-queried: its "fits this ship" filter depends on
        the hull and subsystems only, which no edit here changes, and a
        refill would drop its selection (Return-to-add would stop working
        after the first add).  ``set_dogma_ready`` / ``set_index`` re-query."""
        self._parsed = parsed
        if result is not None:
            self._last_result = result
            self._budgets = result.after_budgets
        else:
            self._seed_result()
        self.view.update_fit(parsed, self._dogma_ready)
        self._paint_bars()
        self._request_stats()

    # -- bars and stats --------------------------------------------------------------
    def _seed_result(self) -> None:
        """Budgets of the fit shown, and the ``previous`` seed for the next
        ``try_move`` (``MoveResult(True, parsed, (), (), b, b)``).  None of
        either while the table is not loaded."""
        budgets = None
        if self._dogma_ready:
            budgets = self._safe_budgets(self._parsed)
        self._budgets = budgets
        self._last_result = (
            fit_edit.MoveResult(True, self._parsed, (), (), budgets, budgets)
            if budgets is not None else None)

    def _safe_budgets(self, parsed):
        try:
            return fit_edit.budgets(parsed)
        except dogma_data.DogmaUnavailable:
            return None
        except Exception:
            log.exception("temp fit window: budgets failed")
            return None

    def _paint_bars(self) -> None:
        budgets = self._budgets
        for bar, (field, _l, _u, _b) in zip(self.bars, RESOURCES):
            bar.set(getattr(budgets, field) if budgets is not None else None)

    def _request_stats(self) -> None:
        """Ask the host for stats of the fit shown (``StatsRequest``).  Never
        while the simulator is switched off."""
        if self._destroyed or self.stats_panel is None:
            return
        self._stats_gen += 1
        panel = self.stats_panel
        ammo_types = []
        if dogma_data.is_loaded():
            try:
                ammo_types = fit_sim_stats.fit_ammo_types(self._parsed)
            except Exception:
                ammo_types = []
        values = fit_sim_panel.ammo_values(ammo_types)
        try:
            panel.set_ammo_values(values)
            label = self._ammo_var.get()
            if label not in values:
                label = fit_sim_panel.ammo_label(self._default_ammo)
                self._ammo_var.set(label)
            panel.set_pending()
        except tk.TclError:
            return
        request = StatsRequest(
            self, self._stats_gen, tier=self._tier_var.get(),
            disciplines=self._disciplines_var.get(),
            ammo=fit_sim_panel.ammo_choice(label, ammo_types))
        try:
            self._request_stats_fn(self._parsed, request)
        except Exception:
            log.exception("temp fit window: request_stats failed")
            request(None, "stats request failed")

    # -- buttons -----------------------------------------------------------------------
    def _refresh_buttons(self) -> None:
        if self._destroyed:
            return
        editable = self._editable()
        can_undo = editable and self._undo.depth(self._temp.key) > 0
        try:
            self.undo_button.configure(
                state="normal" if can_undo else "disabled")
            self.discard_button.configure(
                state="normal" if editable else "disabled")
            self.save_button.configure(state="normal")
            self.close_button.configure(state="normal")
        except tk.TclError:
            pass

    def _save_clicked(self) -> None:
        if self._destroyed:
            return
        try:
            self._on_save_as_refit()
        except Exception:
            log.exception("temp fit window: on_save_as_refit failed")

    def _discard_clicked(self) -> None:
        if self._destroyed or not self._editable():
            return
        try:
            self._on_discard()
        except Exception:
            log.exception("temp fit window: on_discard failed")

    # -- small helpers -------------------------------------------------------------------
    def _name(self, type_id: int, fallback: str | None = None) -> str:
        try:
            name = self._name_of(type_id) if self._name_of else None
        except Exception:
            name = None
        return name or fallback or f"Type {type_id}"

    def _mark_line(self, parent, _type_id, text):
        """The pop-out's plain row (no market marks)."""
        try:
            bg = parent.cget("bg")
        except tk.TclError:
            bg = ui_theme.BG_DARK
        return tk.Label(parent, text=text, font=_FONT, bg=bg,
                        fg=ui_theme.FG_TEXT, anchor=tk.W, justify=tk.LEFT)

    def _on_left_configure(self, event) -> None:
        """A browser column narrower than its six columns hides Group and m3
        (Name keeps the room); they come back once the column is wide enough
        again.  Hiding only ever SHRINKS the column's request, so the column
        cannot flip back and forth."""
        full = self._browser_full_w
        if full <= 1:
            return
        width = int(event.width)
        narrow = width < full - 1
        if narrow == self._browser_narrow:
            return
        self._browser_narrow = narrow
        try:
            self.browser.tree.configure(
                displaycolumns=NARROW_BROWSER_COLUMNS if narrow else ("#all",))
        except tk.TclError:
            pass

    def _on_inner_configure(self, _event=None) -> None:
        try:
            self._canvas.configure(scrollregion=self._canvas.bbox("all"))
        except tk.TclError:
            pass

    def _on_canvas_configure(self, event) -> None:
        try:
            self._canvas.itemconfigure(self._inner_item, width=event.width)
        except tk.TclError:
            pass

    def _on_wheel(self, event):
        """Wheel over the layout column scrolls it (the browser's Treeview
        scrolls itself through its own class binding)."""
        path = str(event.widget)
        canvas = str(self._canvas)
        if not (path == canvas or path.startswith(canvas + ".")):
            return None
        try:
            delta = int(event.delta)
        except (TypeError, ValueError):
            return None
        if delta:
            steps = -1 if delta > 0 else 1
            try:
                self._canvas.yview_scroll(steps * max(1, abs(delta) // 120),
                                          "units")
            except tk.TclError:
                pass
        return "break"

    def _on_ctrl_z(self, event=None):
        """``<Control-z>`` / ``<Control-Z>`` (Caps Lock), the library pane's
        chords; a set Shift bit (Ctrl+Shift+Z) is left alone, and a text field
        keeps its own Ctrl+Z."""
        if getattr(event, "state", 0) & SHIFT_MASK:
            return None
        if isinstance(getattr(event, "widget", None), (tk.Entry, tk.Spinbox)):
            return None
        self.undo()
        return "break"

    def _on_win_destroy(self, event) -> None:
        if str(event.widget) == str(self.win):
            self._destroyed = True


def _fits_predicate(parsed: ParsedFit) -> Callable[[int], bool]:
    """A cheap, per-fit "could this go on this ship" test for the browser.

    Per-hull facts are read ONCE here; each type's answer is memoised in the
    closure.  Modules: a rack the hull has, a hardpoint when it needs one, the
    rig size, ``canFitShip*``.  Drones / fighters: the hull has that bay.
    Subsystems: the hull takes subsystems.  Everything else is cargo and fits.
    A type the table lacks is "cannot say" -> True.  Raises
    ``DogmaUnavailable`` while the table is not loaded."""
    hull = fit_edit.hull_slots(parsed)
    ship = parsed.ship_type_id
    try:
        ship_attrs = dogma_data.type_attrs(ship)
        ship_group = dogma_data.type_group(ship)
    except KeyError:
        ship_attrs, ship_group = {}, 0
    racks = {"high": hull.high, "med": hull.med, "low": hull.low,
             "rig": hull.rig}
    drone_bay = float(ship_attrs.get(_ATTR_DRONE_CAPACITY) or 0) > 0
    fighter_bay = float(ship_attrs.get(_ATTR_FIGHTER_CAPACITY) or 0) > 0
    takes_subsystems = bool(parsed.subsystems)
    memo: dict[int, bool] = {}

    def decide(type_id: int) -> bool:
        try:
            if not dogma_data.has_type(type_id):
                return True
            category = dogma_data.type_category(type_id)
        except (KeyError, dogma_data.DogmaUnavailable):
            return True
        if category == _CAT_DRONE:
            return drone_bay
        if category == _CAT_FIGHTER:
            return fighter_bay
        if category == _CAT_SUBSYSTEM:
            return takes_subsystems
        if category != _CAT_MODULE:
            return True
        try:
            rack = fit_edit.rack_of(type_id)
            if rack is None or racks.get(rack, 0) <= 0:
                return False
            effects = dogma_data.type_effects(type_id)
            attrs = dogma_data.type_attrs(type_id)
        except (KeyError, dogma_data.DogmaUnavailable):
            return True
        if fit_sim_stats.TURRET_FITTED in effects and hull.turrets <= 0:
            return False
        if fit_sim_stats.LAUNCHER_FITTED in effects and hull.launchers <= 0:
            return False
        if rack == "rig":
            size = int(float(attrs.get(fit_edit.ATTR_RIG_SIZE) or 0))
            if size and hull.rig_size and size != hull.rig_size:
                return False
        groups = {int(float(attrs[a])) for a in fit_edit.CAN_FIT_SHIP_GROUP_ATTRS
                  if attrs.get(a)}
        types = {int(float(attrs[a])) for a in fit_edit.CAN_FIT_SHIP_TYPE_ATTRS
                 if attrs.get(a)}
        if groups or types:
            return ship_group in groups or ship in types
        return True

    def fits(type_id) -> bool:
        try:
            type_id = int(type_id)
        except (TypeError, ValueError):
            return False
        answer = memo.get(type_id)
        if answer is None:
            answer = memo[type_id] = decide(type_id)
        return answer

    return fits
