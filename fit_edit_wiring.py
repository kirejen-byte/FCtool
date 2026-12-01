"""Drag-and-drop fit rearranging in the Fittings detail pane - the app's side.

``FCToolGUI`` inherits :class:`FitEditWiringMixin`. The main module keeps the
import, the base class, the ``__init__`` state below and the call sites (the
pane render, the two undo-key widgets, the history resets in Edit fitting /
Rename, the close-path cancel). This module never imports the main module.

The engine is ``fit_edit`` (moves, rules, all-V budgets, the undo stack) and
the rows are ``fit_edit_view.FitLayoutView``; this module only persists.

State the host creates in ``__init__``
--------------------------------------
``_fit_edit_undo``      ``fit_edit.UndoStack``; entries are ``(parsed, dna,
                        raw_text)`` snapshots, per fit id, session only
``_fit_edit_view``      the view on screen, or ``None``
``_fit_edit_fit_id``    the fit it shows, or ``None``
``_fit_edit_loading``   a dogma-load worker is in flight (one at a time)
``_refit_change_after`` ``{doctrine_id: after id}`` of :meth:`_refit_change_soon`

``_fit_edit_scroll_keep`` (``fit_id``, pixel top to restore, pixel top right
                        after the rebuild) remembered by a move until the
                        stats land; set by this module, not ``__init__``

What it needs from its host
---------------------------
``root``, ``fittings``, ``type_catalog``, ``_post_ui``, ``_show_fit_detail``,
``_render_eft``, ``_after_refit_change``, ``_market_marked_line``,
``_FIT_SLOT_ORDER`` / ``_FIT_SLOT_LABELS``, ``_fit_detail_canvas`` (optional),
and a call to :meth:`_fit_edit_restore_scroll` from ``_fit_sim_apply``.

Rules
-----
* ONE writer: every accepted move and every undo ends in ``_fit_edit_persist``.
* ``dogma_data.load()`` runs only in ``_fit_edit_ensure_dogma`` (a worker,
  listed in ``tests/test_no_worker_after.py::WORKER_METHODS``).
* ``fit_edit.try_move`` runs on the Tk thread (~25 ms, plan-sanctioned).
* Names come from the catalog's bundled table + disk cache only (never ESI).
"""

import logging
import threading
import tkinter as tk

import dogma_data
import fit_dna
import fit_edit
import fit_edit_view
import overview_templates
# The undo key (with Caps Lock) and its Shift exclusion, shared with the
# temporary-fit window: defined once, in fit_edit_view.
from fit_edit_view import SHIFT_MASK, UNDO_SEQUENCES
from fittings_store import slot_fit_ids

log = logging.getLogger(__name__)

#: Shown when the dogma table could not be read at all (missing / corrupt).
UNAVAILABLE_STATUS = "Fitting data unavailable"
#: The refit chain's settle time after the last edit (owner plan, 2.0 s).
REFIT_CHANGE_DELAY_MS = 2000
#: How far (pixels) the view may differ from the post-rebuild top and still
#: count as "not moved" (canvas coordinates are floats).
SCROLL_SLACK_PX = 0.5


class FitEditWiringMixin:
    """The Fittings detail pane's drag-and-drop persistence and undo."""

    # -- the pane --------------------------------------------------------------------
    def _fit_edit_begin_render(self):
        """Called by ``_show_fit_detail`` right after it clears the pane: the
        old view is gone, so nothing may act on it any more."""
        self._fit_edit_view = self._fit_edit_fit_id = None
        self._fit_edit_scroll_keep = None

    def _fit_edit_render(self, parent, fit, comp_map):
        """Build the slot / drone / cargo rows of ``fit`` inside ``parent``.
        Until the dogma table is loaded they are inert and one worker loads
        it; its answer re-renders whichever fit is shown by then."""
        ready = dogma_data.is_loaded()
        view = self._fit_edit_view = fit_edit_view.FitLayoutView(
            parent, fit.parsed, slot_order=self._FIT_SLOT_ORDER,
            slot_labels=self._FIT_SLOT_LABELS,
            mark_line=lambda row, tid, text: self._market_marked_line(
                row, tid, text, comp_map),
            on_move=lambda src, dst: self._fit_edit_on_move(fit.id, src, dst),
            dogma_ready=ready, name_of=self._fit_edit_local_name,
            group_name_of=self._fit_edit_group_name)
        view.frame.pack(anchor=tk.W, fill=tk.X)
        self._fit_edit_fit_id = fit.id
        if self._fit_edit_undo.depth(fit.id):
            view.set_undo(True, lambda: self._fit_edit_undo_move(fit.id))
        if not ready and not self._fit_edit_loading:
            self._fit_edit_loading = True
            try:
                threading.Thread(target=self._fit_edit_ensure_dogma, args=(),
                                 daemon=True).start()
            except Exception:
                # No worker means no answer: a latch left True would keep
                # every later render from ever trying again.
                self._fit_edit_loading = False
                log.debug("[fit-edit] dogma loader did not start",
                          exc_info=True)
        return view

    def _fit_edit_ensure_dogma(self):
        """Decode the dogma table. WORKER THREAD (``load`` is idempotent and
        lock-guarded); the answer goes back through ``_post_ui``."""
        ok = dogma_data.load()
        self._post_ui(self._fit_edit_dogma_ready, ok)

    def _fit_edit_dogma_ready(self, ok):
        """Tk thread. The NEWEST pane wins: the view and fit id are read now,
        not when the load started, so a late answer for fit A brings fit B's
        rows live (with B's layout) when B is the one shown."""
        self._fit_edit_loading = False
        view = self._fit_edit_view
        fit_id = self._fit_edit_fit_id
        fit = self.fittings.get_fit(fit_id) if fit_id else None
        if view is None or fit is None or view.dogma_ready:
            return
        if ok and dogma_data.is_loaded():
            view.update_fit(fit.parsed, True)
        else:
            view.set_status(UNAVAILABLE_STATUS, error=True)

    def _fit_edit_local_name(self, type_id):
        """Catalog name from the bundled table + disk cache only: the view
        calls this on the Tk thread, where ``resolve_name``'s ESI fallback
        could block."""
        entry = getattr(self.type_catalog, "_by_id", {}).get(type_id) or {}
        name = entry.get("n")
        return name if isinstance(name, str) and name else None

    def _fit_edit_group_name(self, group_id):
        """SDE group name for a ``maxGroupFitted`` refusal; the bundled
        ``inv_groups.json`` (~100 KB) is read once, on first use."""
        groups = getattr(self, "_fit_edit_groups", None)
        if groups is None:
            try:
                groups = overview_templates.load_tables()[0]
            except Exception:
                log.debug("[fit-edit] inv_groups.json unreadable",
                          exc_info=True)
                groups = {}
            self._fit_edit_groups = groups
        row = groups.get(str(group_id))
        return row.get("name") if isinstance(row, dict) else None

    # -- moves and undo ----------------------------------------------------------------
    def _fit_edit_on_move(self, fit_id, src, dst):
        """One drop. ``fit_edit.try_move`` judges it; only an accepted move is
        written. A pane that no longer shows the stored fit (a failed save,
        say) is re-rendered instead: its row positions are not the fit's."""
        fit = self.fittings.get_fit(fit_id)
        view = self._fit_edit_view
        if fit is None or view is None:
            return
        if view.parsed is not fit.parsed:
            self._show_fit_detail(fit_id)
            return
        try:
            result = fit_edit.try_move(
                fit.parsed, src, dst, name_of=self._fit_edit_local_name,
                group_name_of=self._fit_edit_group_name)
        except dogma_data.DogmaUnavailable:
            view.set_status(fit_edit_view.LOADING_STATUS, error=False)
            return
        if not result.ok:
            view.set_status("; ".join(result.problems), error=True)
            return
        self._fit_edit_undo.push(fit_id, (fit.parsed, fit.dna, fit.raw_text))
        fit.parsed = result.after
        try:
            fit.dna = fit_dna.to_dna(result.after, self.type_catalog)
        except Exception:
            log.debug("[fit-edit] to_dna failed; dna kept", exc_info=True)
        fit.raw_text = self._render_eft(fit)      # AFTER parsed: Copy EFT uses it
        self._fit_edit_persist(fit, "; ".join(result.notes) or "Moved.")

    def _fit_edit_undo_move(self, fit_id):
        """Undo the last move of ``fit_id`` (button / Ctrl+Z): the snapshot's
        parsed, dna and raw_text come back verbatim. A snapshot of another
        hull is refused and the history dropped (never a hybrid fit)."""
        fit = self.fittings.get_fit(fit_id) if fit_id else None
        snap = self._fit_edit_undo.pop(fit_id) if fit is not None else None
        if snap is None:
            return
        parsed, dna, raw_text = snap
        if parsed.ship_type_id != fit.hull_type_id:
            self._fit_edit_undo.clear(fit_id)
            if self._fit_edit_view is not None:
                self._fit_edit_view.set_undo(False)   # nothing left to undo
                self._fit_edit_view.set_status(
                    "Undo history cleared: the fit's hull changed.",
                    error=True)
            return
        fit.parsed, fit.dna, fit.raw_text = parsed, dna, raw_text
        self._fit_edit_persist(fit, "Move undone.")

    def _fit_edit_undo_key(self, event=None):
        """Ctrl+Z on the detail canvas or the fits list. Caps Lock turns the
        keysym into ``Z``, so both cases are bound; Ctrl+Shift+Z (the Shift
        bit, either case) is left alone on purpose."""
        if event is not None and getattr(event, "state", 0) & SHIFT_MASK:
            return None
        self._fit_edit_undo_move(self._fit_edit_fit_id)
        return "break"

    def _fit_edit_bind_undo_keys(self, *widgets):
        """Ctrl+Z undoes a move while ``widgets`` have the focus (with or
        without Caps Lock; never Ctrl+Shift+Z); an accepted move gives the
        detail canvas the focus."""
        for widget in widgets:
            for sequence in UNDO_SEQUENCES:
                widget.bind(sequence, self._fit_edit_undo_key, add="+")

    def _fit_edit_persist(self, fit, status):
        """THE writer of a move and its undo: save, rebuild the pane ONCE (no
        list refresh: a move changes no list column, and the refresh's
        re-select would rebuild the pane again and wipe ``status``), then the
        debounced refit chain of every doctrine whose slot holds the fit.

        The rebuilt stats block is one "computing..." line, so the shorter
        pane clamps the scroll up; the pixel top is kept and restored when the
        stats land (:meth:`_fit_edit_restore_scroll`). A second persist before
        those stats (a fast double undo) still sees the CLAMPED view: while
        the view has not moved since the first rebuild, the first keep's top
        is carried over instead of re-read."""
        top = self._fit_edit_scroll_top()
        pending = getattr(self, "_fit_edit_scroll_keep", None)
        if (pending and top is not None and pending[0] == fit.id
                and abs(top - pending[2]) <= SCROLL_SLACK_PX):
            top = pending[1]
        self.fittings.update_fit(fit)
        self.fittings.save()
        self._show_fit_detail(fit.id)
        if top is not None and self._fit_edit_fit_id == fit.id:
            settled = self._fit_edit_settled_top()
            if settled is not None:
                self._fit_edit_scroll_keep = (fit.id, top, settled)
        for doc in self.fittings.list_doctrines():
            if any(fit.id in slot_fit_ids(m) for m in doc.members):
                self._refit_change_soon(doc.id)
        if self._fit_edit_view is not None:
            self._fit_edit_view.set_status(status, error=False)
        try:
            self._fit_detail_canvas.focus_set()   # Ctrl+Z right after a drop
        except (AttributeError, tk.TclError):
            pass

    def _fit_edit_scroll_top(self):
        """The detail canvas's pixel top, or ``None`` without a canvas."""
        try:
            return self._fit_detail_canvas.canvasy(0)
        except (AttributeError, tk.TclError):
            return None

    def _fit_edit_settled_top(self):
        """The detail canvas's pixel top once the rebuilt pane is laid out
        (the clamp happens in idle geometry work), or ``None``."""
        try:
            self._fit_detail_canvas.update_idletasks()
            return self._fit_detail_canvas.canvasy(0)
        except (AttributeError, tk.TclError):
            return None

    def _fit_edit_restore_scroll(self):
        """Called by ``_fit_sim_apply`` once the stats block is painted: put
        the pane back at the pixel top a move left it at. Only for the fit
        the move rebuilt (a new selection clears the keep), only once, and
        only while the view is still where the rebuild left it: a user scroll
        (or anything else that moved it) in between is never yanked back."""
        keep = getattr(self, "_fit_edit_scroll_keep", None)
        self._fit_edit_scroll_keep = None
        if not keep or keep[0] != self._fit_edit_fit_id:
            return
        canvas = getattr(self, "_fit_detail_canvas", None)
        if canvas is None:
            return
        try:
            if abs(canvas.canvasy(0) - keep[2]) > SCROLL_SLACK_PX:
                return                     # moved since the rebuild: leave it
            canvas.update_idletasks()      # the block's new height, now
            region = canvas.bbox("all")
            if not region:
                return
            canvas.configure(scrollregion=region)
            height = region[3] - region[1]
            if height > 0:
                canvas.yview_moveto((keep[1] - region[1]) / height)
        except tk.TclError:
            pass

    # -- the debounced refit chain (shared with temporary-fit edits) ----------------
    def _refit_change_soon(self, doctrine_id, delay_ms=REFIT_CHANGE_DELAY_MS):
        """Run ``_after_refit_change(doctrine_id)`` once, ``delay_ms`` after
        the LAST call for that doctrine: one pending ``after`` per doctrine
        id, re-armed by every call. For edits that arrive in bursts (library
        drag moves; temporary-fit edits reuse it) so a run of drops costs one
        preview rebuild and at most one MOTD auto-push. Tk thread only."""
        pending = self._refit_change_after
        old = pending.pop(doctrine_id, None)
        if old is not None:
            try:
                self.root.after_cancel(old)
            except tk.TclError:
                pass
        pending[doctrine_id] = self.root.after(
            delay_ms, self._refit_change_fire, doctrine_id)

    def _refit_change_fire(self, doctrine_id):
        self._refit_change_after.pop(doctrine_id, None)
        self._after_refit_change(doctrine_id)

    def _refit_change_cancel(self, doctrine_id):
        """Drop ``doctrine_id``'s pending chain (it did NOT run); True when
        one was pending. The temp-fit close push uses it to make its push
        the only one, then runs the owed chain itself with ``push=False``."""
        pending = getattr(self, "_refit_change_after", None) or {}
        after_id = pending.pop(doctrine_id, None)
        if after_id is None:
            return False
        try:
            self.root.after_cancel(after_id)
        except tk.TclError:
            pass
        return True

    def _refit_change_cancel_all(self):
        """Drop every pending chain (the close path). Idempotent."""
        pending = getattr(self, "_refit_change_after", None) or {}
        for after_id in list(pending.values()):
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                pass
        pending.clear()
