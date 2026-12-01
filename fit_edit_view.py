"""Tk layout of one fit for the drag-and-drop fit editor (plan 2026-11-30, Task 4).

:class:`FitLayoutView` draws a fit as the Fittings detail pane always has --
rack headers, the fitted modules, subsystems, drones, cargo -- and adds what an
editor needs: one ``[empty <rack> slot]`` row per free slot, a ``Drones`` header
that is the drone-bay drop target and a ``Cargo`` header (shown even when the
hold is empty) that is the cargo drop target.  Its :class:`DragController`
turns a press-and-drag between those rows into ONE ``on_move(src, dst)`` call
with two :class:`fit_edit.Pos` values.

The view is THIN: it renders and routes.  Every fitting question goes to
``fit_edit`` -- ``hull_slots`` for the empty rows, ``apply_move`` +
``static_problems`` to tint the row under the pointer while dragging (green: the
static rules pass, red: they fail and the first problem shows in the status
line).  The row under the pointer gets a 2 px ring: :data:`ok_ring` (the theme
accent, distinct from the green header text) or the theme red.  Budgets
(``try_move``, ~25 ms) are never computed on hover; the HOST calls
``try_move`` from ``on_move`` and reports the verdict back through
:meth:`FitLayoutView.set_status`.

Two hosts use it: the library detail pane (``mark_line`` draws a row with its
market mark) and the temporary-fit pop-out (``compact=True``, a plain label).

Rules this module keeps (see ``docs/agents/map/facts.md``):

* No ``grab_set()`` -- a grab deafens the FCPreview tiles.  Tk's implicit
  pointer grab (motion and release go to the widget that saw the press) is all
  a drag needs; the drop target is found with ``winfo_containing`` at the
  pointer's root coordinates.
* Every drag binding lives on ONE private bindtag (``controller.tag``) added to
  the rows -- never a plain ``bind`` on a widget the host owns -- and the tag's
  bindings, the ghost window and any tag lent to a foreign widget
  (:meth:`DragController.begin_external`) are torn down by
  :meth:`FitLayoutView.destroy` AND by the frame's ``<Destroy>``, so a host
  that clears its pane mid-drag leaves no stray ``Toplevel`` behind.
* Tk thread only.  While the dogma table is not loaded (``dogma_ready=False``)
  the rows render but every drag is inert and the status says so.
"""
from __future__ import annotations

import math
import tkinter as tk
from tkinter import ttk
from typing import Callable, NamedTuple

import dogma_data
import fit_edit
import ui_theme
from fit_edit import RACKS, Pos
from fit_models import ParsedFit

#: A press must move further than this (pixels, either axis combined) before
#: it becomes a drag, so a plain click stays a click (owner decision D1).
DRAG_THRESHOLD_PX = 6

LOADING_STATUS = "Fitting data loading" + chr(0x2026)
IDLE_HINT = "Drag rows to move modules, drones and cargo."
TRASH_HINT = "Release to remove it from the fit."
CARGO_EMPTY_TEXT = "(empty " + chr(0x2014) + " drop items here)"
DRONES_EMPTY_TEXT = "(empty " + chr(0x2014) + " drop drones here)"

#: Ctrl+Z, also with Caps Lock on (keysym ``Z``). Both hosts (the library
#: pane and the temporary-fit pop-out) bind these for their undo key.
UNDO_SEQUENCES = ("<Control-z>", "<Control-Z>")
#: Tk's ``event.state`` Shift bit: Ctrl+Shift+Z (either case) is not undo.
SHIFT_MASK = 0x1

# Ghost offset from the pointer: far enough that ``winfo_containing`` at the
# pointer never lands on the ghost itself.
_GHOST_DX = 14
_GHOST_DY = 10

_FONT = ("Consolas", 9)
_FONT_BOLD = ("Consolas", 9, "bold")
_RING_PX = 2          # every row's ring, tinted or not (no reflow on hover)


def ok_ring() -> str:
    """The hover ring of a drop the static rules accept (read at use time,
    so it follows the palette)."""
    return ui_theme.FG_ACCENT


def empty_slot_text(rack: str) -> str:
    """The label of one free slot of ``rack``."""
    return f"[empty {rack} slot]"


def module_text(module) -> str:
    """A fitted module's row text: ``Name, Charge`` plus ``/offline``."""
    text = module.name or f"Type {module.type_id}"
    if module.charge_type_id is not None:
        text += f", {module.charge_name or f'Type {module.charge_type_id}'}"
    if module.offline:
        text += " /offline"
    return text


#: Indent of a charge's own line under its weapon (compact rows).
CHARGE_INDENT = "  "


def compact_module_text(module) -> str:
    """What a compact row SHOWS for a fitted module: the charge on its own
    indented line under the module (``Name /offline`` then ``  Charge``), so a
    narrow column never clips a charge name.  The row's identity text
    (:attr:`RowInfo.text`, the drag ghost) stays :func:`module_text`."""
    text = module.name or f"Type {module.type_id}"
    if module.offline:
        text += " /offline"
    if module.charge_type_id is not None:
        charge = module.charge_name or f"Type {module.charge_type_id}"
        text += "\n" + CHARGE_INDENT + charge
    return text


def stack_text(stack) -> str:
    """A drone or cargo row's text: ``Name xN``."""
    return f"{stack.name or f'Type {stack.type_id}'} x{stack.quantity}"


class RowInfo(NamedTuple):
    """One drawn row.  ``pos`` is None for a static row (a rack header, a
    subsystem, a module in a non-editable slot)."""
    pos: Pos | None
    widget: tk.Widget          # the row's holder frame (the hover tint)
    text: str
    source: bool               # can be dragged
    target: bool               # accepts a drop


def _silent(src: Pos, dst: Pos) -> bool:
    """A drop that is no move at all: a module onto itself, cargo onto the
    hold it is in (a cargo row, the header, the placeholder), a drone onto
    its own bay, a new item onto the trash (the browser it came from).  No
    ring, no status; a release there cancels."""
    if src.kind == "slot":
        return (dst.kind == "slot" and dst.rack == src.rack
                and dst.index == src.index)
    if src.kind == "cargo":
        return dst.kind in ("cargo", "hold")
    if src.kind == "drone":
        return dst.kind in ("drone", "bay")
    if src.kind == "new":
        return dst.kind == "trash"
    return False


class DragController:
    """Press / drag / drop routing for one :class:`FitLayoutView`.

    ``<ButtonPress-1>`` on a source row records it; motion past
    :data:`DRAG_THRESHOLD_PX` starts the drag (a ghost ``Toplevel`` follows the
    pointer); the row under the pointer is tinted green or red; release on a
    target calls the view's ``on_move(src, dst)``, release anywhere else or
    ``Escape`` cancels.  A drop into the container the item is already in
    (see :func:`_silent`) is no target at all.  A cross-container move that
    ``fit_edit.apply_move`` calls structurally impossible (a drone onto a
    slot, a fitted module onto the drone bay) is a REFUSAL: red ring, the
    ``ValueError`` text in the status, and a release there cancels
    (``on_move`` is not called) -- so the user gets a reason either way, as
    for the same item coming from the cargo."""

    def __init__(self, view: "FitLayoutView") -> None:
        self._view = view
        #: The private bindtag every row (and a foreign drag source, for the
        #: length of its drag) carries.
        self.tag = f"FitEditDrag{id(self)}"
        self._rows: dict[str, tuple[tk.Widget, Pos, bool, bool]] = {}
        self._trash: list[tk.Widget] = []
        self._press: tuple[Pos, int, int, str] | None = None
        self._dragging = False
        self.ghost: tk.Toplevel | None = None
        self._hover = None  # (key, holder, dst, problems, refused) or None
        self._tinted: tk.Widget | None = None
        self._external: tk.Widget | None = None
        self._prev_focus = None
        self._torn_down = False
        frame = view.frame
        for seq, handler in (("<ButtonPress-1>", self._on_press),
                             ("<B1-Motion>", self._on_motion),
                             ("<ButtonRelease-1>", self._on_release),
                             ("<KeyPress-Escape>", self._on_escape)):
            # Registered on the view's frame (freed with it); bound on the tag.
            frame._bind(("bind", self.tag), seq, handler, None)
        if view._on_context is not None:     # opt-in: the temp-fit pop-out
            frame._bind(("bind", self.tag), "<Button-3>",
                        self._on_context_click, None)
        frame.bindtags((self.tag,) + tuple(frame.bindtags()))

    # -- public ----------------------------------------------------------------
    @property
    def active(self) -> bool:
        """True while a drag (past the threshold) is in flight."""
        return self._dragging

    def begin_external(self, src: Pos, event) -> bool:
        """Start a drag from a FOREIGN widget (the item browser) with ``src``
        (normally a ``new`` position).  ``event`` is the foreign widget's
        motion event: its ``widget`` keeps receiving the pointer (Tk's
        implicit grab), so it carries this controller's tag until the drag
        ends.  The caller applies its own threshold first and stops handling
        motion once this returns True.  False = the view is inert (dogma table
        not loaded, locked by :meth:`FitLayoutView.set_locked`, or torn
        down)."""
        if self._torn_down or not self._view._draggable:
            return False
        self.cancel()
        widget = event.widget
        if isinstance(widget, str):
            try:
                widget = self._view.frame.nametowidget(widget)
            except (KeyError, tk.TclError):
                return False
        text = self._view._name(src.type_id)
        if src.quantity > 1:
            text += f" x{src.quantity}"
        try:
            tags = tuple(widget.bindtags())
            if self.tag not in tags:
                widget.bindtags((self.tag,) + tags)
        except tk.TclError:
            return False
        self._external = widget
        self._press = (src, int(event.x_root), int(event.y_root), text)
        self._start(text)
        self._move(int(event.x_root), int(event.y_root))
        return True

    def register_trash(self, widget: tk.Widget) -> None:
        """Make a foreign widget (and everything inside it) a ``trash`` drop
        target.  Survives re-renders; forgotten once the widget is gone."""
        if widget not in self._trash:
            self._trash.append(widget)

    def cancel(self) -> None:
        """End any press or drag without a move."""
        self._end()

    # -- view hooks --------------------------------------------------------------
    def _reset_rows(self) -> None:
        self._end()
        self._rows.clear()

    def _add_row(self, holder: tk.Widget, pos: Pos, source: bool,
                 target: bool) -> None:
        self._rows[str(holder)] = (holder, pos, source, target)
        stack = [holder]
        while stack:
            widget = stack.pop()
            tags = tuple(widget.bindtags())
            if self.tag not in tags:
                widget.bindtags((self.tag,) + tags)
            stack.extend(widget.winfo_children())

    def _teardown(self) -> None:
        if self._torn_down:
            return
        self._end()
        self._torn_down = True
        self._rows.clear()
        self._trash.clear()
        try:
            for seq in self._view.frame.tk.splitlist(
                    self._view.frame.tk.call("bind", self.tag)):
                self._view.frame.tk.call("bind", self.tag, seq, "")
        except tk.TclError:
            pass

    # -- event handlers ------------------------------------------------------------
    def _on_press(self, event):
        if self._torn_down or self._dragging or not self._view._draggable:
            return None
        found = self._row_of(event.widget)
        if found is None or not found[2]:
            return None
        holder, pos = found[0], found[1]
        self._press = (pos, int(event.x_root), int(event.y_root),
                       self._view._row_text(holder))
        return None

    def _on_motion(self, event):
        if self._press is None:
            return None
        x, y = int(event.x_root), int(event.y_root)
        if not self._dragging:
            _src, x0, y0, text = self._press
            if math.hypot(x - x0, y - y0) <= DRAG_THRESHOLD_PX:
                return None
            self._start(text)
        self._move(x, y)
        return None

    def _on_release(self, event):
        if self._press is None:
            return None
        if not self._dragging:
            self._press = None            # a click: nothing to do
            return None
        src = self._press[0]
        # The ghost trails the LAST motion: a fast release can land on it,
        # so it goes BEFORE the hit test.
        self._drop_ghost()
        hover = self._evaluate(int(event.x_root), int(event.y_root))
        self._end()
        if hover is not None and not hover[4]:
            # LAST: the host may re-render (destroy this view) inside on_move.
            self._view._on_move(src, hover[2])
        return None

    def _on_escape(self, _event):
        if self._press is None:
            return None
        self._end()
        return "break"

    def _on_context_click(self, event):
        """``<Button-3>`` on an item row (a fitted module, a drone or a cargo
        stack -- the rows a drag can start from): hand its ``Pos`` to the
        view's ``on_context``.  Inert on every other row, while a press or a
        drag is in flight (the drag carries on), and while the view is not
        draggable (table not loaded, locked).  Never ``"break"``: other
        bindings on the row still run."""
        if (self._torn_down or self._press is not None or self._dragging
                or not self._view._draggable):
            return None
        found = self._row_of(event.widget)
        callback = self._view._on_context
        if found is None or not found[2] or callback is None:
            return None
        callback(found[1], event)
        return None

    # -- drag mechanics --------------------------------------------------------------
    def _start(self, text: str) -> None:
        self._dragging = True
        self._view._drag_started()
        self.ghost = self._create_ghost(text)
        frame = self._view.frame
        try:
            self._prev_focus = frame.focus_get()
        except (KeyError, tk.TclError):
            self._prev_focus = None
        try:
            frame.focus_set()             # so Escape reaches the tag
        except tk.TclError:
            pass

    def _move(self, x: int, y: int) -> None:
        if self.ghost is not None:
            try:
                self.ghost.geometry(f"+{x + _GHOST_DX}+{y + _GHOST_DY}")
            except tk.TclError:
                pass
        hover = self._evaluate(x, y)
        if hover is not None and self._hover is not None \
                and hover[0] == self._hover[0]:
            return
        self._hover = hover
        self._untint()
        if hover is None:
            self._view._show_drag_status(None)
            return
        _key, holder, dst, problems, _refused = hover
        if dst.kind == "trash" and not problems:  # a foreign widget: no ring
            self._view._show_drag_status(TRASH_HINT, error=False)
            return
        self._tint(holder, ui_theme.FG_RED if problems else ok_ring())
        if problems:
            self._view._show_drag_status(problems[0], error=True)
        else:
            self._view._show_drag_status(None)

    def _end(self) -> None:
        external, self._external = self._external, None
        was_dragging = self._dragging
        self._press = None
        self._dragging = False
        self._hover = None
        self._untint()
        self._drop_ghost()
        if external is not None:
            try:
                tags = tuple(external.bindtags())
                if self.tag in tags:
                    external.bindtags(tuple(t for t in tags if t != self.tag))
            except tk.TclError:
                pass
        prev, self._prev_focus = self._prev_focus, None
        if prev is not None:
            try:
                if prev.winfo_exists():
                    prev.focus_set()
            except (tk.TclError, AttributeError):
                pass
        if was_dragging and not self._torn_down:
            self._view._drag_ended()

    def _drop_ghost(self) -> None:
        ghost, self.ghost = self.ghost, None
        if ghost is not None:
            try:
                ghost.destroy()
            except tk.TclError:
                pass

    def _create_ghost(self, text: str):
        """The drag ghost: a borderless, slightly transparent label that
        follows the pointer.  A child of the view's frame, so it dies with it."""
        try:
            ghost = tk.Toplevel(self._view.frame)
            ghost.wm_overrideredirect(True)
            try:
                ghost.attributes("-topmost", True)
                ghost.attributes("-alpha", 0.85)
            except tk.TclError:
                pass
            tk.Label(ghost, text=text, bg=ui_theme.FG_ACCENT,
                     fg=ui_theme.BG_DARK, font=_FONT, padx=6, pady=2,
                     relief=tk.SOLID, borderwidth=1).pack()
            return ghost
        except tk.TclError:
            return None

    def _tint(self, holder: tk.Widget, colour: str) -> None:
        try:
            holder.configure(highlightbackground=colour, highlightcolor=colour)
            self._tinted = holder
        except tk.TclError:
            self._tinted = None

    def _untint(self) -> None:
        holder, self._tinted = self._tinted, None
        if holder is None:
            return
        try:
            bg = holder.cget("bg")
            holder.configure(highlightbackground=bg, highlightcolor=bg)
        except tk.TclError:
            pass

    # -- hit testing -------------------------------------------------------------------
    def _row_of(self, widget):
        """Walk up from ``widget`` to the registered row holding it."""
        while widget is not None and not isinstance(widget, str):
            hit = self._rows.get(str(widget))
            if hit is not None:
                return hit
            widget = widget.master
        return None

    def _target_at(self, x: int, y: int):
        """``(holder, Pos)`` of the drop target under root point (x, y)."""
        try:
            widget = self._view.frame.winfo_containing(x, y)
        except (KeyError, tk.TclError):
            return None
        ghost = str(self.ghost) if self.ghost is not None else None
        live_trash = []
        for item in self._trash:
            try:
                if item.winfo_exists():
                    live_trash.append(item)
            except tk.TclError:
                pass
        self._trash[:] = live_trash
        trash = {str(item): item for item in live_trash}
        while widget is not None and not isinstance(widget, str):
            path = str(widget)
            if ghost is not None and (path == ghost
                                      or path.startswith(ghost + ".")):
                return None
            hit = self._rows.get(path)
            if hit is not None:
                return (hit[0], hit[1]) if hit[3] else None
            if path in trash:
                return trash[path], Pos("trash")
            widget = widget.master
        return None

    def _evaluate(self, x: int, y: int):
        """``(key, holder, dst, problems, refused)`` for the target under the
        pointer, or None when there is none (or the table went away).
        ``refused`` = ``apply_move`` called the pair structurally impossible;
        ``problems`` then holds its message.  Static rules only -- budgets are
        the host's business."""
        if self._press is None:
            return None
        hit = self._target_at(x, y)
        if hit is None:
            return None
        holder, dst = hit
        src = self._press[0]
        if _silent(src, dst):
            return None
        key = (str(holder), dst)
        if self._hover is not None and self._hover[0] == key:
            return self._hover
        view = self._view
        try:
            after, _notes = fit_edit.apply_move(view.parsed, src, dst,
                                                name_of=view._name_of)
            problems = fit_edit.static_problems(
                view.parsed, after, name_of=view._name_of,
                group_name_of=view._group_name_of)
        except ValueError as exc:
            return key, holder, dst, (str(exc),), True
        except dogma_data.DogmaUnavailable:
            return None
        return key, holder, dst, tuple(problems), False


class FitLayoutView:
    """One fit's slot / drone / cargo rows with drag-and-drop editing.

    ``mark_line(parent, type_id, text) -> tk.Widget`` draws one item row inside
    ``parent`` (a holder frame the view owns); a widget it returns unpacked is
    packed by the view.  ``on_move(src, dst)`` receives every drop on a valid
    target -- the host runs ``fit_edit.try_move`` and answers with
    :meth:`set_status` / :meth:`update_fit`.  ``name_of(type_id)`` names
    subsystems and ``new`` items (rows carry their own names);
    ``group_name_of`` names ``maxGroupFitted`` groups in hover problems.
    ``on_context(pos, event)`` (OPT-IN; only the temporary-fit pop-out passes
    it) receives a right-click (``<Button-3>``) on an item row -- a fitted
    module, a drone or a cargo stack -- with the row's ``Pos`` and the Tk
    event (its ``x_root`` / ``y_root`` place a menu).  Never called on empty
    slots, headers or static rows, during a press or drag, or while the view
    is inert; without it the rows get no right-click binding at all.

    The view is a plain frame and never scrolls itself: a host that needs
    scrolling wraps :attr:`frame` in its own canvas.  :meth:`update_fit`
    re-renders INSIDE the same frame, so Tk keeps that canvas's pixel origin.

    The status line above the rows is at least two lines tall and its height
    is frozen for the length of a drag, so a wrapping hover message never
    moves the rows under the pointer."""

    def __init__(self, parent, parsed: ParsedFit, *, slot_order, slot_labels,
                 mark_line: Callable, on_move: Callable[[Pos, Pos], None],
                 dogma_ready: bool, name_of: Callable[[int], str | None],
                 compact: bool = False,
                 group_name_of: Callable[[int], str | None] | None = None,
                 on_context: Callable[[Pos, object], None] | None = None,
                 ) -> None:
        self.parsed = parsed
        self.dogma_ready = bool(dogma_ready)
        self.compact = bool(compact)
        self._slot_order = tuple(slot_order)
        self._slot_labels = dict(slot_labels)
        self._mark_line = mark_line
        self._on_move = on_move
        self._name_of = name_of
        self._group_name_of = group_name_of
        self._on_context = on_context
        self._live = False
        self._locked = False
        self._destroyed = False
        self._dragging = False
        self._base_status = ("", False)
        self._drag_status: tuple[str, bool] | None = None
        self._undo_command = None
        self._texts: dict[str, str] = {}
        self.rows: list[RowInfo] = []

        try:
            bg = parent.cget("bg")
        except (tk.TclError, AttributeError):
            bg = ui_theme.BG_PANEL
        self._bg = bg
        self._pad = 6 if self.compact else 12
        self.frame = tk.Frame(parent, bg=bg)
        status_row = tk.Frame(self.frame, bg=bg)
        status_row.pack(fill=tk.X, padx=self._pad, pady=(2 if self.compact
                                                         else 4, 0))
        self._status_row = status_row
        self._status_label = tk.Label(
            status_row, text="x\nx", font=_FONT, bg=bg, fg=ui_theme.FG_DIM,
            anchor=tk.NW, justify=tk.LEFT,
            wraplength=300 if self.compact else 380)
        if self.compact:
            # The pop-out's column is elastic: the line wraps at whatever
            # width the label is GIVEN (width=1 keeps a long message from
            # widening the column instead).
            self._status_label.configure(width=1)
            self._status_label.bind("<Configure>", self._on_status_configure,
                                    add="+")
        # A two-line strut: the line never shrinks below two lines, so the
        # one-line idle hint and a two-line message stand at the same height.
        self._status_strut = tk.Frame(
            status_row, bg=bg, width=1,
            height=self._status_label.winfo_reqheight())
        self._status_strut.pack(side=tk.LEFT)
        self._status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._undo_button = ttk.Button(status_row, text="Undo move",
                                       style="Dark.TButton",
                                       command=self._undo)
        self._body = tk.Frame(self.frame, bg=bg)
        self._body.pack(fill=tk.X)
        self.controller = DragController(self)
        self.frame.bind("<Destroy>", self._on_frame_destroy, add="+")
        self._render()
        self._refresh_status()

    # -- public ------------------------------------------------------------------------
    @property
    def status_text(self) -> str:
        return self._status_label.cget("text")

    @property
    def status_error(self) -> bool:
        return self._status_label.cget("fg") == ui_theme.FG_RED

    def set_status(self, text: str, *, error: bool) -> None:
        """Show the host's verdict (a refusal, the move's notes, ...).  An
        empty text restores the default line (the drag hint, or the loading
        notice while the dogma table is not loaded)."""
        self._base_status = (text or "", bool(error))
        self._refresh_status()

    @property
    def locked(self) -> bool:
        return self._locked

    def set_locked(self, locked: bool) -> None:
        """Lock (or unlock) editing WITHOUT re-rendering: the rows -- empty
        slots included -- stay exactly where they are, any drag in flight is
        cancelled, and new drags (rows or :meth:`DragController.
        begin_external`) are inert while locked.  The pop-out locks an
        expired temporary fit this way, so the layout does not jump."""
        self._locked = bool(locked)
        if self._locked:
            self.controller.cancel()

    @property
    def _draggable(self) -> bool:
        return self._live and not self._locked

    def set_undo(self, enabled: bool, command=None) -> None:
        """Show (with ``command``) or hide the ``Undo move`` button."""
        if self._destroyed:
            return
        if enabled:
            self._undo_command = command
            # Packed BEFORE the label, so a long status cannot crowd it out.
            self._undo_button.pack(side=tk.RIGHT, padx=(6, 0),
                                   before=self._status_label)
        else:
            self._undo_command = None
            self._undo_button.pack_forget()

    def update_fit(self, parsed: ParsedFit, dogma_ready: bool) -> None:
        """Re-render in place for ``parsed`` (any drag in flight is cancelled).

        The rows are rebuilt inside the SAME frame in one Tk callback, so an
        enclosing canvas keeps its pixel origin by itself; restoring a scroll
        FRACTION would jump whenever the row count changes."""
        if self._destroyed:
            return
        self.parsed = parsed
        self.dogma_ready = bool(dogma_ready)
        self._render()
        self._refresh_status()

    def destroy(self) -> None:
        """Tear down the drag machinery and the frame.  Idempotent."""
        if self._destroyed:
            return
        self._destroyed = True
        self.controller._teardown()
        try:
            self.frame.destroy()
        except tk.TclError:
            pass

    # -- rendering -----------------------------------------------------------------------
    def _render(self) -> None:
        self.controller._reset_rows()
        for child in self._body.winfo_children():
            child.destroy()
        self.rows = []
        self._texts = {}
        parsed = self.parsed
        hull = None
        if self.dogma_ready:
            try:
                hull = fit_edit.hull_slots(parsed)
            except dogma_data.DogmaUnavailable:
                hull = None
        self._live = hull is not None

        by_rack: dict[str, list] = {rack: [] for rack in RACKS}
        by_slot: dict[str, list] = {}
        for module in parsed.modules:
            if module.slot in RACKS:
                by_rack[module.slot].append(module)
            else:
                by_slot.setdefault(module.slot or "other", []).append(module)

        shown = set()
        for slot in self._slot_order:
            shown.add(slot)
            if slot in RACKS:
                self._render_rack(slot, by_rack[slot], hull)
            elif slot == "subsystem":
                self._render_subsystems(by_slot.get(slot) or [])
            else:
                mods = by_slot.get(slot) or []
                if mods:
                    self._header(self._label_for(slot))
                    for module in mods:
                        self._item_row(None, module.type_id,
                                       module_text(module))
        if "subsystem" not in shown:      # D5 rows are never dropped
            shown.add("subsystem")
            self._render_subsystems(by_slot.get("subsystem") or [])
        other = [m for rack in RACKS if rack not in shown
                 for m in by_rack[rack]]
        other += [m for slot, mods in by_slot.items() if slot not in shown
                  for m in mods]
        if other:
            self._header("Other")
            for module in other:
                self._item_row(None, module.type_id, module_text(module))

        if parsed.drones or self._has_drone_bay():
            self._header("Drones", Pos("bay"))
            for i, stack in enumerate(parsed.drones):
                self._item_row(Pos("drone", index=i, type_id=stack.type_id,
                                   quantity=stack.quantity),
                               stack.type_id, stack_text(stack))
            if not parsed.drones:
                self._plain_row(Pos("bay"), DRONES_EMPTY_TEXT)
        self._header("Cargo", Pos("hold"))
        for i, stack in enumerate(parsed.cargo):
            self._item_row(Pos("cargo", index=i, type_id=stack.type_id,
                               quantity=stack.quantity),
                           stack.type_id, stack_text(stack))
        if not parsed.cargo:
            self._plain_row(Pos("hold"), CARGO_EMPTY_TEXT)

    def _render_subsystems(self, modules: list) -> None:
        subs = list(self.parsed.subsystems or ())
        if not subs and not modules:
            return
        self._header(self._label_for("subsystem"))
        for module in modules:
            self._item_row(None, module.type_id, module_text(module))
        for type_id in subs:
            self._item_row(None, type_id, self._name(type_id))

    def _has_drone_bay(self) -> bool:
        """True when the fit has a drone bay: the hull's ``droneCapacity``
        plus every fitted subsystem's own (a Tech III cruiser's bay comes from
        a subsystem -- effect 3799 adds it to the ship) is above 0.  The same
        sum ``fit_edit.budgets`` reaches, read straight from the table (one
        dict lookup per type, not a fit evaluation).  False while the table is
        not loaded: the rows are inert then, and the header shows only when
        drones are present."""
        if not self._live:
            return False
        total = 0.0
        for type_id in (self.parsed.ship_type_id,
                        *(self.parsed.subsystems or ())):
            try:
                attrs = dogma_data.type_attrs(type_id)
            except (KeyError, ValueError):
                continue
            except dogma_data.DogmaUnavailable:
                return False
            total += float(attrs.get(fit_edit.ATTR_DRONE_CAPACITY) or 0)
        return total > 0

    def _render_rack(self, rack: str, modules: list, hull) -> None:
        free = 0
        if hull is not None:
            free = max(0, int(getattr(hull, rack)) - len(modules))
        if not modules and not free:
            return
        self._header(self._label_for(rack))
        for i, module in enumerate(modules):
            self._item_row(Pos("slot", rack, i, module.type_id),
                           module.type_id, module_text(module),
                           display=(compact_module_text(module)
                                    if self.compact else None))
        for _ in range(free):
            self._plain_row(Pos("empty", rack), empty_slot_text(rack))

    def _label_for(self, slot: str) -> str:
        return self._slot_labels.get(slot, slot.title())

    def _holder(self, pady) -> tk.Frame:
        holder = tk.Frame(self._body, bg=self._bg,
                          highlightthickness=_RING_PX,
                          highlightbackground=self._bg,
                          highlightcolor=self._bg)
        holder.pack(fill=tk.X, anchor=tk.W, pady=pady)
        return holder

    def _header(self, text: str, pos: Pos | None = None) -> None:
        holder = self._holder((3 if self.compact else 6, 0))
        tk.Label(holder, text=text, font=_FONT_BOLD, fg=ui_theme.FG_GREEN,
                 bg=self._bg, anchor=tk.W).pack(anchor=tk.W, padx=self._pad)
        self._register(holder, pos, text, source=False, target=pos is not None)

    def _plain_row(self, pos: Pos, text: str) -> None:
        holder = self._holder(0)
        tk.Label(holder, text=text, font=_FONT, fg=ui_theme.FG_DIM,
                 bg=self._bg, anchor=tk.W).pack(anchor=tk.W,
                                                padx=self._pad + 2)
        self._register(holder, pos, text, source=False, target=True)

    def _item_row(self, pos: Pos | None, type_id: int, text: str, *,
                  display: str | None = None) -> None:
        """One item row.  ``text`` is the row's identity (``RowInfo.text``,
        the drag ghost); ``display`` -- when given -- is what ``mark_line``
        draws instead (compact weapon rows: the charge on its own line)."""
        holder = self._holder(0)
        widget = self._mark_line(holder, type_id,
                                 text if display is None else display)
        if isinstance(widget, tk.Misc):
            try:
                if not widget.winfo_manager():
                    widget.pack(anchor=tk.W, fill=tk.X, padx=self._pad + 2)
            except tk.TclError:
                pass
        draggable = pos is not None
        self._register(holder, pos, text, source=draggable, target=draggable)

    def _register(self, holder, pos, text, *, source, target) -> None:
        live = self._live and pos is not None
        self.rows.append(RowInfo(pos, holder, text, source and live,
                                 target and live))
        self._texts[str(holder)] = text
        if live:
            self.controller._add_row(holder, pos, source, target)

    # -- helpers -------------------------------------------------------------------------
    def _name(self, type_id: int) -> str:
        try:
            name = self._name_of(type_id) if self._name_of else None
        except Exception:                  # a lookup failure costs the name only
            name = None
        return name or f"Type {type_id}"

    def _row_text(self, holder) -> str:
        return self._texts.get(str(holder), "")

    def _undo(self) -> None:
        if self._undo_command is not None:
            self._undo_command()

    # -- status ----------------------------------------------------------------------------
    def _drag_started(self) -> None:
        self._dragging = True
        self._drag_status = None
        self._freeze_status_row()
        if self._base_status[1]:          # an old refusal belongs to no drag
            self._base_status = ("", False)
        self._refresh_status()

    def _drag_ended(self) -> None:
        self._dragging = False
        self._drag_status = None
        self._refresh_status()
        self._thaw_status_row()

    def _freeze_status_row(self) -> None:
        """Pin the status row at its current size for the drag: hover
        messages may wrap, the rows below must not move."""
        row = self._status_row
        try:
            row.update_idletasks()
            height = row.winfo_height()
            if height <= 1:
                height = row.winfo_reqheight()
            row.configure(width=row.winfo_reqwidth(), height=height)
            row.pack_propagate(False)
        except tk.TclError:
            pass

    def _thaw_status_row(self) -> None:
        row = self._status_row
        try:
            row.pack_propagate(True)
            row.configure(width=0, height=0)
        except tk.TclError:
            pass

    def _show_drag_status(self, text, *, error: bool = False) -> None:
        """A hover verdict while dragging; None falls back to the base line."""
        self._drag_status = None if text is None else (text, bool(error))
        self._refresh_status()

    def _refresh_status(self) -> None:
        if self._destroyed:
            return
        if self._dragging and self._drag_status is not None:
            text, error = self._drag_status
            fg = ui_theme.FG_RED if error else ui_theme.FG_TEXT
        elif self._base_status[0]:
            text, error = self._base_status
            fg = ui_theme.FG_RED if error else ui_theme.FG_TEXT
        elif not self._live:
            text, fg = LOADING_STATUS, ui_theme.FG_DIM
        else:
            text, fg = IDLE_HINT, ui_theme.FG_DIM
        try:
            self._status_label.configure(text=text, fg=fg)
        except tk.TclError:
            pass

    def _on_status_configure(self, event) -> None:
        """Compact mode: wrap the status line at the label's real width."""
        try:
            self._status_label.configure(
                wraplength=max(40, int(event.width) - 4))
        except tk.TclError:
            pass

    def _on_frame_destroy(self, event) -> None:
        if str(event.widget) != str(self.frame):
            return
        self._destroyed = True
        self.controller._teardown()
