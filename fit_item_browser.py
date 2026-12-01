"""Item search panel for the fit editor (plan 2026-11-30, Task 7).

:class:`FitItemBrowser` is the left column of the temporary-fit pop-out: a
search ``Entry`` (with a dim placeholder), one-or-none category pills, a
``Fits this ship`` toggle, a quantity ``Spinbox`` and a results ``Treeview``
(name, group, slot / size, CPU, PG, volume).  It answers every question from a
:class:`fit_item_search.SearchIndex` the host builds on a worker and hands over
with :meth:`FitItemBrowser.set_index`; until then the panel says
``Loading items...`` and queries nothing.

What a hit can do:

* double-click it, or press ``Return`` on the selected one ->
  ``on_add(type_id, quantity)``;
* press on it and move past :data:`DRAG_THRESHOLD_PX` -> ONE
  ``controller.begin_external(Pos("new", type_id=..., quantity=...), event)``
  on the :class:`fit_edit_view.DragController` the host passed in; from then on
  the controller owns the drag (Tk's implicit pointer grab keeps the motion on
  the Treeview, which carries the controller's bindtag until the drag ends).

The Treeview is registered as the controller's ``trash`` target, so dragging a
fitted row back onto the list removes it from the fit.

The host's ``fits_for()`` returns its current "fits this ship" predicate (or
None when there is nothing to check against).  While the toggle is on, that
predicate is handed to ``SearchIndex.query`` as ``fits``; the index calls it
at most ONCE per hit per query (an empty-text pill listing walks the whole
filtered set -- ~3,351 calls for "Modules" -- on the Tk thread; keeping the
predicate cheap is the host's job).  **The predicate must answer True for
cargo-only items -- charges, boosters, deployables -- or they vanish from the
list while the toggle is on.**  A predicate that raises counts as "does not
fit" (the index's rule).

Quantities: 1 for modules, drones, fighters, subsystems, boosters and
deployables, 100 for charges; whatever the user types is remembered per
category for the life of the panel.  The category follows the selected hit,
or the active pill when a pill is picked.

Rules this module keeps (``docs/agents/map/facts.md``): Tk thread only; no
``grab_set()``; one pending ``after`` for the 150 ms keystroke debounce,
cancelled when the panel is destroyed; colours from ``ui_theme``; the Spinbox
text is clamped where it is READ (Tk bounds only the arrow buttons).
"""
from __future__ import annotations

import logging
import math
import tkinter as tk
from tkinter import ttk
from typing import Callable

import dogma_data
import ui_theme
from fit_edit import Pos
from fit_item_search import CATEGORY_FILTERS, Hit

log = logging.getLogger(__name__)

__all__ = ["FitItemBrowser", "QUERY_DELAY_MS", "DRAG_THRESHOLD_PX",
           "SEARCH_PLACEHOLDER", "LOADING_TEXT"]

#: Keystroke debounce: the query runs this long after the LAST keystroke.
QUERY_DELAY_MS = 150
#: A press must move further than this (pixels) before it becomes a drag --
#: the same threshold as the layout view, so a click stays a click.
DRAG_THRESHOLD_PX = 6
#: Text queries return at most this many hits (an empty-text pill listing is
#: always complete -- the index's rule).
TEXT_LIMIT = 200

SEARCH_PLACEHOLDER = "Search modules, charges, drones" + chr(0x2026)
LOADING_TEXT = "Loading items" + chr(0x2026)
HINT_TEXT = "Type to search, or pick a category."
NO_MATCH_TEXT = "No items match."

QTY_MIN, QTY_MAX = 1, 1_000_000
_CHARGE_CATEGORY = 8
_DEFAULT_QTY = {_CHARGE_CATEGORY: 100}       # every other category: 1
_MODULE_CATEGORY = 7

# Dogma attribute ids (SDE dogmaAttributes) for the number columns.
_ATTR_CPU = 50
_ATTR_PG = 30
_ATTR_VOLUME = 161
_ATTR_CHARGE_SIZE = 128
_ATTR_RIG_SIZE = 1547
_SIZE_LETTER = {1: "S", 2: "M", 3: "L", 4: "XL"}

COLUMNS = (
    # (id, heading, width, anchor)
    ("name", "Name", 230, tk.W),
    ("group", "Group", 140, tk.W),
    ("slot", "Slot / size", 72, tk.W),
    ("cpu", "CPU", 52, tk.E),
    ("pg", "PG", 60, tk.E),
    ("volume", "m3", 60, tk.E),
)

_FONT = ("Consolas", 9)
_ENTRY_FONT = ("Consolas", 10)


def default_quantity(category_id: int) -> int:
    """The starting quantity for a category (100 charges, 1 everything else)."""
    return _DEFAULT_QTY.get(category_id, 1)


def parse_quantity(text) -> int | None:
    """The Spinbox text as an int, or None when it is not a plain decimal
    number (empty, letters, a superscript digit, absurdly long).  Not clamped."""
    s = str(text or "").strip().replace(",", "")
    if not s or len(s) > 12 or not s.isdecimal():
        return None
    try:
        return int(s)
    except ValueError:
        return None


def clamp_quantity(value: int) -> int:
    return max(QTY_MIN, min(QTY_MAX, int(value)))


def _num(value) -> str:
    """``1100.5`` -> ``"1,100.5"``; ``15.0`` -> ``"15"``; None -> ``""``."""
    if value is None:
        return ""
    text = f"{value:,.2f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _pill_category(label: str) -> int:
    cats = CATEGORY_FILTERS.get(label) or (_MODULE_CATEGORY,)
    return int(cats[0])


def row_values(hit: Hit, dogma_ready: bool) -> tuple[str, ...]:
    """The Treeview values of one hit.  CPU / PG / volume and the size letter
    come from the dogma table only while it is loaded; blank otherwise."""
    attrs: dict = {}
    if dogma_ready:
        try:
            if dogma_data.has_type(hit.type_id):
                attrs = dogma_data.type_attrs(hit.type_id)
        except (dogma_data.DogmaUnavailable, KeyError, ValueError):
            attrs = {}
    size = attrs.get(_ATTR_RIG_SIZE) or attrs.get(_ATTR_CHARGE_SIZE)
    letter = _SIZE_LETTER.get(int(size)) if size else None
    slot = " ".join(part for part in (hit.slot, letter) if part)
    return (hit.name, hit.group_name, slot, _num(attrs.get(_ATTR_CPU)),
            _num(attrs.get(_ATTR_PG)), _num(attrs.get(_ATTR_VOLUME)))


class FitItemBrowser:
    """The search panel.  ``.frame`` is the outer widget (the host packs or
    grids it).

    ``index``: a built ``SearchIndex`` or None (``Loading items...`` until
    :meth:`set_index`).  ``on_add(type_id, quantity)``: double-click /
    ``Return`` on a hit.  ``fits_for()``: the host's current "fits this ship"
    predicate or None (see the module docstring -- it must pass cargo-only
    items).  ``controller``: the layout view's drag controller, or None (drags
    from the list are then inert); :meth:`set_controller` swaps it."""

    def __init__(self, parent, *, index, on_add: Callable[[int, int], None],
                 fits_for: Callable[[], Callable[[int], bool] | None],
                 controller=None) -> None:
        self._index = index
        self._on_add = on_add
        self._fits_for = fits_for
        self._controller = None
        self._query_after = None
        self._destroyed = False
        self._hits: list[Hit] = []
        self._iids: dict[int, str] = {}
        self.active_pill: str | None = None
        self._qty_memory: dict[int, int] = {}
        self._qty_category = _MODULE_CATEGORY
        self._qty_setting = False
        self._press = None          # (hit, x_root, y_root, handled) or None
        self._placeholder_active = False

        bg = ui_theme.BG_DARK
        self.frame = tk.Frame(parent, bg=bg)

        # -- search entry -----------------------------------------------------------
        self._text_var = tk.StringVar(master=self.frame)
        self.entry = tk.Entry(self.frame, textvariable=self._text_var,
                              font=_ENTRY_FONT, bg=ui_theme.BG_ENTRY,
                              fg=ui_theme.FG_TEXT,
                              insertbackground=ui_theme.FG_TEXT,
                              relief=tk.FLAT)
        self.entry.pack(fill=tk.X, padx=4, pady=(4, 2), ipady=2)
        self._show_placeholder()
        self._text_trace = self._text_var.trace_add("write", self._on_text)
        self.entry.bind("<FocusIn>", self._on_focus_in, add="+")
        self.entry.bind("<FocusOut>", self._on_focus_out, add="+")
        self.entry.bind("<Return>", lambda _e: self.flush_query(), add="+")

        # -- category pills (one or none) ---------------------------------------------
        pills = tk.Frame(self.frame, bg=bg)
        pills.pack(fill=tk.X, padx=4, pady=2)
        self.pill_buttons: dict[str, tk.Button] = {}
        for label in CATEGORY_FILTERS:
            btn = tk.Button(pills, text=label, font=_FONT, relief=tk.RIDGE,
                            bd=1, padx=6, pady=0, cursor="hand2",
                            bg=ui_theme.BG_ENTRY, fg=ui_theme.FG_TEXT,
                            command=lambda k=label: self._toggle_pill(k))
            btn.pack(side=tk.LEFT, padx=(0, 4))
            self.pill_buttons[label] = btn
        self._restyle_pills()

        # -- options: fits toggle + quantity -------------------------------------------
        opts = tk.Frame(self.frame, bg=bg)
        opts.pack(fill=tk.X, padx=4, pady=2)
        self.fits_var = tk.BooleanVar(master=self.frame, value=True)
        self.fits_button = tk.Checkbutton(
            opts, text="Fits this ship", variable=self.fits_var,
            command=self.flush_query, font=_FONT, bg=bg, fg=ui_theme.FG_TEXT,
            selectcolor=ui_theme.BG_ENTRY, activebackground=bg,
            activeforeground=ui_theme.FG_TEXT, highlightthickness=0, bd=0)
        self.fits_button.pack(side=tk.LEFT)
        self.quantity_var = tk.StringVar(master=self.frame,
                                         value=str(default_quantity(
                                             self._qty_category)))
        self.quantity_box = tk.Spinbox(
            opts, from_=QTY_MIN, to=QTY_MAX, increment=1, width=9,
            textvariable=self.quantity_var, font=_FONT,
            bg=ui_theme.BG_ENTRY, fg=ui_theme.FG_TEXT,
            buttonbackground=ui_theme.BG_PANEL,
            insertbackground=ui_theme.FG_TEXT, relief=tk.FLAT)
        self.quantity_box.pack(side=tk.RIGHT)
        tk.Label(opts, text="Qty", font=_FONT, bg=bg,
                 fg=ui_theme.FG_DIM).pack(side=tk.RIGHT, padx=(0, 4))
        self._qty_trace = self.quantity_var.trace_add("write", self._on_qty)

        # -- results ---------------------------------------------------------------
        self._status_label = tk.Label(self.frame, text="", font=_FONT, bg=bg,
                                      fg=ui_theme.FG_DIM, anchor=tk.W)
        self._status_label.pack(side=tk.BOTTOM, fill=tk.X, padx=4,
                                pady=(0, 2))
        body = tk.Frame(self.frame, bg=bg)
        body.pack(fill=tk.BOTH, expand=True, padx=4, pady=(2, 2))
        self.tree = ttk.Treeview(body, columns=[c[0] for c in COLUMNS],
                                 show="headings", selectmode="browse",
                                 style="Dark.Treeview")
        for cid, heading, width, anchor in COLUMNS:
            self.tree.heading(cid, text=heading, anchor=anchor)
            self.tree.column(cid, width=width, anchor=anchor,
                             stretch=(cid == "name"))
        scroll = ttk.Scrollbar(body, orient=tk.VERTICAL,
                               command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        for seq, handler in (("<ButtonPress-1>", self._on_press),
                             ("<B1-Motion>", self._on_motion),
                             ("<ButtonRelease-1>", self._on_release),
                             ("<Double-Button-1>", self._on_double),
                             ("<Return>", self._on_return),
                             ("<<TreeviewSelect>>", self._on_select)):
            self.tree.bind(seq, handler, add="+")

        self.frame.bind("<Destroy>", self._on_destroy, add="+")
        if controller is not None:
            self.set_controller(controller)
        self._refresh_status()

    # -- public ---------------------------------------------------------------------
    def set_index(self, index) -> None:
        """Hand over the built index (from the host's worker, marshalled onto
        the Tk thread); whatever is typed or picked runs at once."""
        self._index = index
        if not self._destroyed:
            self.flush_query()

    def set_controller(self, controller) -> None:
        """Use ``controller`` (a ``DragController``, or None) for drags from
        the list, and register the list as its ``trash`` target.  Call again
        whenever the host builds a new layout view."""
        self._controller = controller
        self._press = None
        if controller is not None:
            try:
                controller.register_trash(self.tree)
            except Exception:
                log.exception("fit item browser: register_trash failed")

    def flush_query(self) -> None:
        """Run the query now (cancelling the pending debounce)."""
        self._cancel_query()
        self._run_query()

    def quantity(self) -> int:
        """The quantity to add: the Spinbox text clamped to 1..1,000,000, or
        the category's remembered value when the text is not a number."""
        value = parse_quantity(self.quantity_var.get())
        if value is None:
            value = self._qty_memory.get(
                self._qty_category, default_quantity(self._qty_category))
        return clamp_quantity(value)

    @property
    def status_text(self) -> str:
        return self._status_label.cget("text")

    def listed(self) -> list[int]:
        """Type ids in the list, top to bottom."""
        return [hit.type_id for hit in self._hits]

    def iid_of(self, type_id: int) -> str | None:
        return self._iids.get(type_id)

    def destroy(self) -> None:
        try:
            self.frame.destroy()
        except tk.TclError:
            pass

    # -- placeholder ----------------------------------------------------------------
    def _show_placeholder(self) -> None:
        """Display the dim hint.  It is real Entry content, but every query
        reads through :meth:`_entry_text`, which reports "" while it shows,
        and the text trace ignores the change."""
        self._placeholder_active = True
        self.entry.delete(0, tk.END)
        self.entry.insert(0, SEARCH_PLACEHOLDER)
        self.entry.configure(fg=ui_theme.FG_DIM)

    def _clear_placeholder(self) -> None:
        if not self._placeholder_active:
            return
        self.entry.delete(0, tk.END)       # the trace still ignores this
        self.entry.configure(fg=ui_theme.FG_TEXT)
        self._placeholder_active = False

    def _entry_text(self) -> str:
        """The real query text: "" while the placeholder shows.  The ONE way
        the panel reads the Entry."""
        if self._placeholder_active:
            return ""
        return self.entry.get()

    def _on_focus_in(self, _event=None) -> None:
        self._clear_placeholder()

    def _on_focus_out(self, _event=None) -> None:
        if not self._placeholder_active and not self.entry.get():
            self._show_placeholder()

    # -- querying -------------------------------------------------------------------
    def _on_text(self, *_args) -> None:
        if self._placeholder_active or self._destroyed:
            return
        self._cancel_query()
        try:
            self._query_after = self.frame.after(QUERY_DELAY_MS,
                                                 self._debounced)
        except tk.TclError:
            self._query_after = None

    def _debounced(self) -> None:
        self._query_after = None
        self._run_query()

    def _cancel_query(self) -> None:
        handle, self._query_after = self._query_after, None
        if handle is not None:
            try:
                self.frame.after_cancel(handle)
            except (tk.TclError, ValueError):
                pass

    def _run_query(self) -> None:
        if self._destroyed:
            return
        index = self._index
        text = self._entry_text().strip()
        filters = (self.active_pill,) if self.active_pill else ()
        if index is None or (not text and not filters):
            self._fill([])
            return
        fits = None
        if self.fits_var.get():
            try:
                fits = self._fits_for() if self._fits_for else None
            except Exception:
                log.exception("fit item browser: fits_for failed")
                fits = None
        try:
            hits = index.query(text, filters=filters, fits=fits,
                               limit=TEXT_LIMIT)
        except Exception:
            log.exception("fit item browser: query failed")
            hits = []
        self._fill(list(hits))

    def _fill(self, hits: list) -> None:
        """Replace the list with ``hits`` in one pass."""
        tree = self.tree
        self._press = None
        try:
            children = tree.get_children()
            if children:
                tree.delete(*children)
        except tk.TclError:
            return
        self._hits = hits
        self._iids = {}
        ready = dogma_data.is_loaded()
        insert = tree.insert
        for i, hit in enumerate(hits):
            iid = f"h{i}"
            insert("", tk.END, iid=iid, values=row_values(hit, ready))
            self._iids.setdefault(hit.type_id, iid)
        self._refresh_status()

    def _refresh_status(self) -> None:
        if self._destroyed:
            return
        if self._index is None:
            text = LOADING_TEXT
        elif self._hits:
            n = len(self._hits)
            text = f"{n:,} item" + ("" if n == 1 else "s")
            if self._entry_text().strip() and n >= TEXT_LIMIT:
                text = (f"First {n:,} items " + chr(0x2014)
                        + " type more to narrow the search.")
        elif self._entry_text().strip() or self.active_pill:
            text = NO_MATCH_TEXT
        else:
            text = HINT_TEXT
        try:
            self._status_label.configure(text=text)
        except tk.TclError:
            pass

    # -- pills ----------------------------------------------------------------------
    def _toggle_pill(self, label: str) -> None:
        if self.active_pill == label:
            self.active_pill = None
        else:
            self.active_pill = label
            self._use_quantity_category(_pill_category(label))
        self._restyle_pills()
        self.flush_query()

    def _restyle_pills(self) -> None:
        for label, btn in self.pill_buttons.items():
            try:
                if label == self.active_pill:
                    btn.configure(relief=tk.SUNKEN, bg=ui_theme.FG_ACCENT,
                                  fg=ui_theme.BG_DARK,
                                  activebackground=ui_theme.FG_ACCENT,
                                  activeforeground=ui_theme.BG_DARK)
                else:
                    btn.configure(relief=tk.RIDGE, bg=ui_theme.BG_ENTRY,
                                  fg=ui_theme.FG_TEXT,
                                  activebackground=ui_theme.BG_ENTRY,
                                  activeforeground=ui_theme.FG_TEXT)
            except tk.TclError:
                pass

    # -- quantity -------------------------------------------------------------------
    def _on_qty(self, *_args) -> None:
        """Remember a typed in-range value for the current category."""
        if self._qty_setting:
            return
        value = parse_quantity(self.quantity_var.get())
        if value is not None and QTY_MIN <= value <= QTY_MAX:
            self._qty_memory[self._qty_category] = value

    def _use_quantity_category(self, category_id: int) -> None:
        if category_id == self._qty_category:
            return
        self._qty_category = category_id
        value = self._qty_memory.get(category_id,
                                     default_quantity(category_id))
        self._qty_setting = True
        try:
            self.quantity_var.set(str(value))
        finally:
            self._qty_setting = False

    # -- the list -------------------------------------------------------------------
    def _hit_of(self, iid) -> Hit | None:
        if not iid or not isinstance(iid, str) or not iid.startswith("h"):
            return None
        try:
            return self._hits[int(iid[1:])]
        except (ValueError, IndexError):
            return None

    def _selected_hit(self) -> Hit | None:
        try:
            selection = self.tree.selection()
        except tk.TclError:
            return None
        return self._hit_of(selection[0]) if selection else None

    def _on_select(self, _event=None) -> None:
        hit = self._selected_hit()
        if hit is not None:
            self._use_quantity_category(hit.category_id)

    def _add(self, hit: Hit | None) -> None:
        if hit is None or self._index is None:
            return
        self._use_quantity_category(hit.category_id)
        quantity = self.quantity()
        try:
            self._on_add(hit.type_id, quantity)
        except Exception:
            log.exception("fit item browser: on_add failed")

    def _on_double(self, event):
        self._press = None
        try:
            iid = self.tree.identify_row(event.y)
        except tk.TclError:
            return None
        self._add(self._hit_of(iid))
        return "break"

    def _on_return(self, _event=None):
        try:
            iid = self.tree.focus() or (self.tree.selection() or ("",))[0]
        except tk.TclError:
            return None
        self._add(self._hit_of(iid))
        return "break"

    # -- drag source ------------------------------------------------------------------
    def _on_press(self, event) -> None:
        self._press = None
        if self._index is None:
            return
        try:
            hit = self._hit_of(self.tree.identify_row(event.y))
        except tk.TclError:
            return
        if hit is not None:
            self._press = (hit, int(event.x_root), int(event.y_root), False)

    def _on_motion(self, event) -> None:
        press = self._press
        if press is None or press[3]:
            return
        hit, x0, y0, _handled = press
        if math.hypot(int(event.x_root) - x0,
                      int(event.y_root) - y0) <= DRAG_THRESHOLD_PX:
            return
        # One attempt per press: once handed over (or refused) the controller,
        # not this panel, owns the rest of the gesture.
        self._press = (hit, x0, y0, True)
        controller = self._controller
        if controller is None:
            return
        self._use_quantity_category(hit.category_id)
        src = Pos("new", type_id=hit.type_id, quantity=self.quantity())
        try:
            controller.begin_external(src, event)
        except Exception:
            log.exception("fit item browser: begin_external failed")

    def _on_release(self, _event=None) -> None:
        self._press = None

    # -- lifetime -------------------------------------------------------------------
    def _on_destroy(self, event) -> None:
        if str(event.widget) != str(self.frame):
            return
        self._destroyed = True
        self._cancel_query()
        for var, trace in ((self._text_var, self._text_trace),
                           (self.quantity_var, self._qty_trace)):
            try:
                var.trace_remove("write", trace)
            except (tk.TclError, ValueError):
                pass
