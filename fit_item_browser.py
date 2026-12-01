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
  ``on_add(type_id, quantity)``.  A double-click adds on the RELEASE of its
  second press, and only if neither press crossed the drag threshold (Tk pairs
  two presses within 500 ms / 5 px as a double-click even when one of them was
  a drag -- a drag must never add);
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

**The host must call** :meth:`FitItemBrowser.flush_query` **when the dogma
table finishes loading** (the CPU / PG / volume columns and the size letters
fill in only then) **and whenever the inputs of its fits predicate change**
(the fit was edited, the hull changed): the panel does not watch either.
``on_add`` is NOT gated on the dogma table -- an add while it is still loading
reaches the host, which decides what "loading" means.

Quantities: 1 for modules, drones, fighters, subsystems, boosters and
deployables, 100 for charges; each category remembers its last valid value for
the life of the panel.  The category follows the selected hit, or the active
pill when a pill is picked.  A value TYPED since the last category switch
survives the next switch (and becomes that category's value too) only between
cargo-only categories -- charges, drones, fighters, boosters, deployables -- so
"type 500, double-click a charge" adds 500.  A typed value never crosses into
or out of a FITTED category (modules, rigs, subsystems): a module add uses the
module category's own value (1 unless typed while a module was selected), so a
charge quantity never becomes 500 modules through the host's cargo fallback.
A value typed before any row or pill picked a category carries anywhere.
Reading the box: a number above
1,000,000 counts as 1,000,000; anything else that is not a whole number of at
least 1 counts as the category's remembered value.

The list is filled in ONE Tcl call (a per-row ``insert`` from Python takes
~38 s for 3,351 rows while a CPU-bound Python thread holds the GIL -- the
convoy in ``map/facts.md``), and each row's values are cached per type id for
the panel's life.  Column widths are measured from the Treeview style's fonts
when the panel is built, so headings and values fit at any ``tk scaling``;
Name stretches, and a horizontal scrollbar takes over when the panel is
narrower than the columns.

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
_QTY_MAX_DIGITS = len(str(QTY_MAX))
_CHARGE_CATEGORY = 8
_DEFAULT_QTY = {_CHARGE_CATEGORY: 100}       # every other category: 1
_MODULE_CATEGORY = 7
#: Categories whose CPU / PG read "0" (not blank) once the table is loaded.
#: A typed quantity never carries into or out of these (modules, subsystems).
_FITTED_CATEGORIES = frozenset({7, 32})
#: The quantity box's category before any row or pill picked one.
_NO_CATEGORY = 0

# Dogma attribute ids (SDE dogmaAttributes) for the number columns.
_ATTR_CPU = 50
_ATTR_PG = 30
_ATTR_VOLUME = 161
_ATTR_CHARGE_SIZE = 128
_ATTR_RIG_SIZE = 1547
_SIZE_LETTER = {1: "S", 2: "M", 3: "L", 4: "XL"}

#: (id, heading, anchor, widest cell texts the column must show whole).
COLUMNS = (
    ("name", "Name", tk.W, ()),
    ("group", "Group", tk.W, ()),
    ("slot", "Slot / size", tk.W, ("subsystem", "high XL")),
    ("cpu", "CPU", tk.E, ("1,234.5",)),
    ("pg", "PG", tk.E, ("125,000", "12,345.5")),
    ("volume", "m3", tk.E, ("1,234,567",)),
)
#: Base widths (in "0" glyphs of the cell font) of the two text columns.
#: Name stretches from its base and never shrinks below it.
NAME_BASE_CHARS = 20
GROUP_CHARS = 12
#: Cell text sits 4 px in from each column edge (ttk, measured) + slack.
_CELL_PAD = 12
_PILL_COLUMNS = 3

_FONT = ("Consolas", 9)
_ENTRY_FONT = ("Consolas", 10)

#: Fill the Treeview in ONE Tcl call: ``apply`` over a flat
#: ``iid values iid values ...`` list (values = a Tcl list per row).
_FILL_SCRIPT = ("{w rows} {foreach {iid vals} $rows "
                "{$w insert {} end -id $iid -values $vals}}")


def default_quantity(category_id: int) -> int:
    """The starting quantity for a category (100 charges, 1 everything else)."""
    return _DEFAULT_QTY.get(category_id, 1)


def typed_quantity_carries(from_category: int, to_category: int) -> bool:
    """True when a value typed under ``from_category`` may carry over to
    ``to_category``: from "no category yet" it carries anywhere; otherwise
    only when neither side is a fitted category (modules, subsystems)."""
    if from_category == _NO_CATEGORY:
        return True
    return (from_category not in _FITTED_CATEGORIES
            and to_category not in _FITTED_CATEGORIES)


def parse_quantity(text) -> int | None:
    """The Spinbox text as a usable quantity: a whole decimal number (commas
    allowed) of at least 1, capped at 1,000,000 whatever its length.  None
    for anything else (empty, letters, a sign, a fraction, 0)."""
    s = str(text or "").strip().replace(",", "")
    if not s or not s.isdecimal():
        return None
    digits = s.lstrip("0")
    if not digits:
        return None                        # 0, 00, ...
    if len(digits) > _QTY_MAX_DIGITS:
        return QTY_MAX                     # never int() an unbounded string
    try:
        value = int(digits)
    except ValueError:
        return None
    return min(value, QTY_MAX)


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
    come from the dogma table only while it is loaded; blank otherwise.  Once
    loaded, a module's or subsystem's missing CPU / PG reads ``0``."""
    attrs: dict = {}
    known = False
    if dogma_ready:
        try:
            if dogma_data.has_type(hit.type_id):
                attrs = dogma_data.type_attrs(hit.type_id)
                known = True
        except (dogma_data.DogmaUnavailable, KeyError, ValueError):
            attrs, known = {}, False
    size = attrs.get(_ATTR_RIG_SIZE) or attrs.get(_ATTR_CHARGE_SIZE)
    letter = _SIZE_LETTER.get(int(size)) if size else None
    slot = " ".join(part for part in (hit.slot, letter) if part)
    fitted = known and hit.category_id in _FITTED_CATEGORIES
    cpu = attrs.get(_ATTR_CPU, 0.0 if fitted else None)
    pg = attrs.get(_ATTR_PG, 0.0 if fitted else None)
    return (hit.name, hit.group_name, slot, _num(cpu), _num(pg),
            _num(attrs.get(_ATTR_VOLUME)))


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
        self._row_cache: dict[tuple[int, bool], tuple[str, ...]] = {}
        self.active_pill: str | None = None
        self._qty_memory: dict[int, int] = {}
        self._qty_category = _NO_CATEGORY
        self._qty_setting = False
        self._qty_typed = False     # typed since the last category switch
        self._press = None          # (hit, x_root, y_root, handled) or None
        self._press_dragged = False  # the current/last press crossed 6 px
        self._pending_double = None  # hit to add on release (a double-click)
        self._placeholder_active = False

        bg = ui_theme.BG_DARK
        self.frame = tk.Frame(parent, bg=bg)

        # -- search entry -----------------------------------------------------------
        self._text_var = tk.StringVar(master=self.frame)
        self.entry = tk.Entry(self.frame, textvariable=self._text_var,
                              font=_ENTRY_FONT, bg=ui_theme.BG_ENTRY,
                              fg=ui_theme.FG_TEXT, width=1,
                              insertbackground=ui_theme.FG_TEXT,
                              relief=tk.FLAT)
        self.entry.pack(fill=tk.X, padx=4, pady=(4, 2), ipady=2)
        self._show_placeholder()
        self._text_trace = self._text_var.trace_add("write", self._on_text)
        self.entry.bind("<FocusIn>", self._on_focus_in, add="+")
        self.entry.bind("<FocusOut>", self._on_focus_out, add="+")
        self.entry.bind("<Return>", lambda _e: self.flush_query(), add="+")

        # -- category pills (one or none), a grid so all six stay on screen ------------
        pills = tk.Frame(self.frame, bg=bg)
        pills.pack(fill=tk.X, padx=4, pady=2)
        self.pill_buttons: dict[str, tk.Button] = {}
        for i, label in enumerate(CATEGORY_FILTERS):
            btn = tk.Button(pills, text=label, font=_FONT, relief=tk.RIDGE,
                            bd=1, padx=4, pady=0, cursor="hand2",
                            bg=ui_theme.BG_ENTRY, fg=ui_theme.FG_TEXT,
                            command=lambda k=label: self._toggle_pill(k))
            row, col = divmod(i, _PILL_COLUMNS)
            btn.grid(row=row, column=col, sticky="ew", padx=(0, 3),
                     pady=(0, 2))
            self.pill_buttons[label] = btn
        for col in range(_PILL_COLUMNS):
            pills.grid_columnconfigure(col, weight=1, uniform="pill")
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
        # width=1: the status line never widens the panel; it wraps instead.
        self._status_label = tk.Label(self.frame, text="", font=_FONT, bg=bg,
                                      fg=ui_theme.FG_DIM, anchor=tk.W,
                                      justify=tk.LEFT, width=1)
        self._status_label.pack(side=tk.BOTTOM, fill=tk.X, padx=4,
                                pady=(0, 2))
        self._status_label.bind(
            "<Configure>",
            lambda e: self._status_label.configure(
                wraplength=max(40, int(e.width) - 4)), add="+")
        body = tk.Frame(self.frame, bg=bg)
        body.pack(fill=tk.BOTH, expand=True, padx=4, pady=(2, 2))
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(body, columns=[c[0] for c in COLUMNS],
                                 show="headings", selectmode="browse",
                                 style="Dark.Treeview")
        self.yscroll = ttk.Scrollbar(body, orient=tk.VERTICAL,
                                     command=self.tree.yview)
        self.xscroll = ttk.Scrollbar(body, orient=tk.HORIZONTAL,
                                     command=self.tree.xview)
        self.tree.configure(yscrollcommand=self.yscroll.set,
                            xscrollcommand=self.xscroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.yscroll.grid(row=0, column=1, sticky="ns")
        self.xscroll.grid(row=1, column=0, sticky="ew")
        self._size_columns()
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
        self._row_cache.clear()
        if not self._destroyed:
            self.flush_query()

    def set_controller(self, controller) -> None:
        """Use ``controller`` (a ``DragController``, or None) for drags from
        the list, and register the list as its ``trash`` target.  Call again
        whenever the host builds a new layout view."""
        self._controller = controller
        self._press = None
        self._pending_double = None
        if controller is not None:
            try:
                controller.register_trash(self.tree)
            except Exception:
                log.exception("fit item browser: register_trash failed")

    def flush_query(self) -> None:
        """Run the query now (cancelling the pending debounce).  The host
        calls this when the dogma table loads or its fits inputs change."""
        self._cancel_query()
        self._run_query()

    def quantity(self) -> int:
        """The quantity to add: the Spinbox number capped at 1,000,000, or the
        category's remembered value when the text is not a number >= 1."""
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

    # -- layout ---------------------------------------------------------------------
    def _size_columns(self) -> None:
        """Column widths from the fonts the Treeview really draws with, so the
        headings and the widest expected values fit at any ``tk scaling``."""
        tree = self.tree
        style = ttk.Style(tree)
        name = str(tree.cget("style") or "Treeview")
        cell = (style.lookup(name, "font") or style.lookup("Treeview", "font")
                or "TkDefaultFont")
        head = (style.lookup(name + ".Heading", "font")
                or style.lookup("Heading", "font") or "TkHeadingFont")

        def measure(font, text: str) -> int:
            try:
                return int(tree.tk.call("font", "measure", font, text))
            except tk.TclError:
                return 7 * len(text)

        for cid, heading, anchor, samples in COLUMNS:
            if cid == "name":
                width = measure(cell, "0" * NAME_BASE_CHARS)
            elif cid == "group":
                width = measure(cell, "0" * GROUP_CHARS)
            else:
                width = max([measure(cell, s) for s in samples] or [0])
            width = max(width, measure(head, heading)) + _CELL_PAD
            tree.heading(cid, text=heading, anchor=anchor)
            tree.column(cid, width=width, minwidth=width, anchor=anchor,
                        stretch=(cid == "name"))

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
        """Replace the list with ``hits``: one Tcl call to delete, one to
        insert (see the module docstring)."""
        tree = self.tree
        path = str(tree)
        self._press = None
        self._pending_double = None
        try:
            children = tree.tk.call(path, "children", "")
            if children:
                tree.tk.call(path, "delete", children)
        except tk.TclError:
            return
        self._hits = hits
        self._iids = {}
        ready = dogma_data.is_loaded()
        cache = self._row_cache
        flat: list = []
        for i, hit in enumerate(hits):
            key = (hit.type_id, ready)
            values = cache.get(key)
            if values is None:
                values = cache[key] = row_values(hit, ready)
            iid = f"h{i}"
            flat.append(iid)
            flat.append(values)
            self._iids.setdefault(hit.type_id, iid)
        if flat:
            try:
                tree.tk.call("apply", _FILL_SCRIPT, path, tuple(flat))
            except tk.TclError:
                log.exception("fit item browser: fill failed")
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
        """A user write (typing, the arrows): remember a valid value for the
        current category and mark the box as typed."""
        if self._qty_setting:
            return
        self._qty_typed = True
        value = parse_quantity(self.quantity_var.get())
        if value is not None:
            self._qty_memory[self._qty_category] = value

    def _use_quantity_category(self, category_id: int) -> None:
        """Switch the box to ``category_id``.  A valid value typed since the
        last switch stays in the box and is remembered for the new category
        when :func:`typed_quantity_carries` allows it; otherwise the box shows
        that category's remembered value."""
        if category_id == self._qty_category:
            return
        previous = self._qty_category
        self._qty_category = category_id
        typed = self._qty_typed
        self._qty_typed = False
        if typed and typed_quantity_carries(previous, category_id):
            value = parse_quantity(self.quantity_var.get())
            if value is not None:
                self._qty_memory[category_id] = value
                return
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

    def _on_return(self, _event=None):
        try:
            iid = self.tree.focus() or (self.tree.selection() or ("",))[0]
        except tk.TclError:
            return None
        self._add(self._hit_of(iid))
        return "break"

    # -- press / double-click / drag ------------------------------------------------------
    def _begin_press(self, event) -> Hit | None:
        self._press = None
        self._pending_double = None
        self._press_dragged = False
        if self._index is None:
            return None
        try:
            hit = self._hit_of(self.tree.identify_row(event.y))
        except tk.TclError:
            return None
        if hit is not None:
            self._press = (hit, int(event.x_root), int(event.y_root), False)
        return hit

    def _on_press(self, event) -> None:
        self._begin_press(event)

    def _on_double(self, event) -> None:
        """The second press of a Tk double-click.  If the FIRST press was a
        drag this is just a press; otherwise the add waits for the release and
        is dropped if this press turns into a drag."""
        after_drag = self._press_dragged
        hit = self._begin_press(event)
        if hit is not None and not after_drag:
            self._pending_double = hit

    def _on_motion(self, event) -> None:
        press = self._press
        if press is None or press[3]:
            return
        hit, x0, y0, _handled = press
        if math.hypot(int(event.x_root) - x0,
                      int(event.y_root) - y0) <= DRAG_THRESHOLD_PX:
            return
        # One attempt per press: once handed over (or refused) the controller,
        # not this panel, owns the rest of the gesture -- and it never adds.
        self._press = (hit, x0, y0, True)
        self._press_dragged = True
        self._pending_double = None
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
        pending, self._pending_double = self._pending_double, None
        self._press = None
        if pending is not None and not self._press_dragged:
            self._add(pending)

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
