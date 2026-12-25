"""Temporary doctrine fits from the MOTD tab's ``Refits`` menu - the app's side
(plan 2026-11-30, Task 10).

``FCToolGUI`` inherits :class:`TempFitWiringMixin`. The main module keeps the
import, the base class, the ``__init__`` state below and the call sites; every
call site goes through :func:`notify`, which is a no-op on a host that has no
session (test hosts) and never raises into the store mutation that called it.
This module never imports the main module.

The session is ``temp_fits.TempFitSession`` (PURE, memory only) and the window
is ``temp_fit_window.TempFitWindow``; this module only wires them to the
library, the MOTD composer and the fleet poll.

State the host creates in ``__init__``
--------------------------------------
``_temp_fits``               the ``TempFitSession`` (never written anywhere)
``_temp_fit_windows``        ``{TempKey: TempFitWindow}``, keyed by the key
                             the session RETURNED; dropped on ``<Destroy>``
``_temp_fit_index``          the built ``fit_item_search.SearchIndex`` or None
``_temp_fit_index_loading``  an index worker is in flight (one at a time)

What it needs from its host
---------------------------
``root``, ``config``, ``fittings``, ``type_catalog``, ``_post_ui``,
``_fit_sim_worker`` (its ``reply=`` form), ``_render_eft``,
``_after_refit_change``, ``_refit_change_soon`` (fit_edit_wiring),
``_fit_edit_local_name`` / ``_fit_edit_group_name``, ``_motd_fit_compact_label``,
``_canonical_fit_dna``, ``_motd_selected_doctrine``, ``_rebuild_motd_preview``,
``_motd_maybe_autopush``, ``_motd_refit_active``, ``_motd_set_fleet_status``,
``_motd_push_after_refit`` (chat no-op that ended a temp fit),
``_last_polled_fleet_id``; for the close push ``_set_fleet_motd`` (its
``quiet=True, on_done=`` form), ``_motd_output_markup``,
``_motd_selected_fc_auth``, ``esi_auth``, ``_disband_flow`` (its ``busy``),
``_refit_change_cancel`` (fit_edit_wiring); the in-flight bools
``_motd_quiet_inflight`` / ``_motd_refit_inflight`` /
``_motd_autopush_inflight`` and ``_form_controller.push_inflight``; fc_gui
notifies ``motd_idle`` from the ``_done`` of a quiet Set, of a chat refit
push and of an autopush.
``_temp_fit_close_dna`` (``{TempKey: dna}``) is created on first use, and
``_temp_fit_quiet_pending`` (the ONE queued user push, latest wins) on the
first queue.

Rules
-----
* EXPIRY NEVER PUSHES (Review Focus 1): an expired temporary fit refreshes the
  composer's tray and preview only. After Disband Fleet the only thing keeping
  the "Fleet is over" MOTD up is the auto-update link being OFF; nothing here
  calls ``_motd_maybe_autopush`` on expiry or touches the link.
* The one exception is a USER pick (chip, menu, reset, chat ``refit``) that
  ended a temp fit: the pick hooks return how many they ended, and fc_gui then
  runs the refresh + push path a real swap from that source runs (the swap's
  ``_after_refit_change``; for a chat no-op :meth:`_temp_fit_chat_ended`), so
  the fleet stops linking the dead fit. Fleet answer, disband and library
  changes still never push on their own: with auto-update on, the autopush
  loop sends the changed text on its next tick; after Disband the link is off.
* An ENDED temp fit stays in the session (its window hidden, never popped
  up) until a new Create on its slot, Save as refit or FCTool close (Discard
  is off on an ended window, D8); the MOTD menu offers "Open ended temporary
  fit..." for it.
* Edits are pushed through the shared per-doctrine debouncer
  (``_refit_change_soon``): a burst of edits is ONE auto-push.
* Two USER actions push the fleet MOTD whatever the Auto-update box says,
  via ONE helper (:meth:`_temp_fit_user_push`): closing the window of a
  LIVE, changed temp fit (owner request 2026-12-01;
  :meth:`_temp_fit_window_closed`) and Discarding a LIVE one from its window
  or the MOTD menu (owner decision 2026-12-01; :meth:`_temp_fit_discard`).
  Auto-update ON: the normal chain WITH push (autopush's rules apply).
  OFF: "Set as fleet MOTD" in its QUIET form (``_set_fleet_motd(quiet=True)``)
  - every refusal or failure is a status line, never a modal dialog. One
  quiet push at a time: a request while a quiet push, an auto-update push or
  a chat refit push is out is queued (latest wins; a Close replacing a
  queued Discard of the same doctrine can no longer veto it) and re-run from that push's done (``motd_idle``) - unless the
  fleet poll saw another fleet meanwhile.
  Expiry, ``destroy``, a discard of an ENDED fit and FCTool close never reach
  it.
* ``dogma_data.load()`` runs only in ``_temp_fit_build_index`` (a worker,
  listed in ``tests/test_no_worker_after.py::WORKER_METHODS``); stats go
  through the existing ``_fit_sim_worker``.
* Nothing temporary reaches disk: the only write is "Save as refit", through
  the library like any other new fit.
"""

import copy
import json
import logging
import threading
import tkinter as tk
from tkinter import ttk

import dogma_data
import fit_dna
import fit_item_search
import fit_sim_panel
import overview_templates
import temp_fit_window
import temp_fits
import ui_theme
from app_path import resolve_data_file
from doctrine_refits import TEMP_EXPIRED, TEMP_LIVE
from fit_models import Fit
from fittings_store import slot_fit_ids
from ui_helpers import make_modal

log = logging.getLogger(__name__)

#: "Save as refit" prompt: the default name's suffix (owner decision D9).
EDITED_SUFFIX = " (edited)"
SAVE_TITLE = "Save temporary fit as refit"
SAVE_PROMPT = "Name of the new refit:"
UNAVAILABLE_STATUS = "Fitting data unavailable"
#: The chat ``refit`` toast line when a no-op line ended temp fits (M1).
CHAT_ENDED_ONE = "Temporary fit ended"
CHAT_ENDED_MANY = "Temporary fits ended ({count})"


def ended_count(value):
    """A hook answer as an ended-fit count: anything not a number is 0."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def ended_line(count):
    """The chat ``refit`` toast line for ``count`` ended temp fits; ""
    (dropped by the toast) when none ended. fc_gui's chat swap / reset
    toasts pass the count ``_refits_swap`` / ``_refits_reset`` leave in
    ``_refits_temp_ended``; the no-op path passes the hook's answer."""
    try:
        count = int(count or 0)
    except (TypeError, ValueError):
        return ""
    if count <= 0:
        return ""
    return (CHAT_ENDED_ONE if count == 1
            else CHAT_ENDED_MANY.format(count=count))


def _never_vetoes(check):
    """Is a queued user push UNCONDITIONAL (no ``check``, i.e. a Discard, or
    one wrapped by :func:`_no_veto`)?"""
    return check is None or getattr(check, "never_vetoes", False)


def _no_veto(check):
    """``check`` still runs (a Close records the DNA it sends) but never
    vetoes: a request replacing a queued Discard must still push."""
    def wrapped():
        check()
        return True
    wrapped.never_vetoes = True
    return wrapped


def notify(host, event, *args):
    """fc_gui's ONE way into this module: run ``host._temp_fit_on_<event>``
    and return its answer (the pick hooks answer how many temp fits they
    ended). None on a host without the method (a test host grafting a few
    real methods), and it never raises (None then too): the call sites sit
    right after a store mutation that already committed, or on the poll /
    disband path."""
    method = getattr(host, "_temp_fit_on_" + event, None)
    if method is None:
        return None
    try:
        return method(*args)
    except Exception:
        log.exception("[temp-fit] %s hook failed", event)
        return None


class TempFitWiringMixin:
    """Temporary doctrine fits: menu, windows, MOTD overlay, expiry."""

    # -- small reads ----------------------------------------------------------------
    def _temp_fit_session(self):
        """The session, or None on a host built without ``__init__``."""
        return getattr(self, "_temp_fits", None)

    def _temp_fit_find(self, doctrine_id, fit_id):
        """The temp fit (live preferred) of the slot ``fit_id`` names."""
        session = self._temp_fit_session()
        if session is None or not doctrine_id or not fit_id:
            return None
        return session.find(doctrine_id, fit_id, self.fittings.find_member)

    def _temp_fit_to_dna(self, parsed):
        return fit_dna.to_dna(parsed, self.type_catalog)

    def _temp_fit_canonical(self, fit_id):
        """Canonical DNA of a library fit, bound exactly as
        ``_motd_build_refit_map`` does: missing fit or empty dna -> None."""
        fit = self.fittings.get_fit(fit_id)
        if fit is None or not fit.dna:
            return None
        return self._canonical_fit_dna(fit.dna, fit.parsed)

    def _temp_fit_status(self, text, *, error=False):
        """One line on the MOTD tab's status label (when that tab exists)."""
        setter = getattr(self, "_motd_set_fleet_status", None)
        if setter is None:
            return
        try:
            setter(text, ui_theme.FG_RED if error else ui_theme.FG_DIM)
        except Exception:
            log.debug("[temp-fit] status line failed", exc_info=True)

    # -- the Refits menu (MOTD host) ------------------------------------------------
    def _temp_fit_menu_hooks(self, doctrine):
        """``temp_state_of`` for ``doctrine_refits.menu_spec`` plus the three
        ``on_temp_*`` callbacks for ``build_refit_menu``, all bound to
        ``doctrine``. Create vs Edit is decided by ``session.find`` +
        ``is_live``, never by comparing keys (a slot can hold an expired temp
        fit under an old key AND a live one). A slot holding only an ENDED
        one answers ``TEMP_EXPIRED`` ("Open ended temporary fit..." above
        the Create entries: its edits stay reachable for Save as refit)."""
        doctrine_id = getattr(doctrine, "id", None)

        def state_of(member):
            temp = self._temp_fit_find(doctrine_id,
                                       getattr(member, "fit_id", None))
            if temp is None:
                return None
            return TEMP_LIVE if temp.is_live else TEMP_EXPIRED

        return {
            "temp_state_of": state_of,
            "on_temp_create": lambda slot_id, fit_id: self._temp_fit_create(
                doctrine_id, slot_id, fit_id),
            "on_temp_open": lambda slot_id: self._temp_fit_open(
                doctrine_id, slot_id),
            "on_temp_discard": lambda slot_id: self._temp_fit_discard_slot(
                doctrine_id, slot_id),
        }

    def _temp_fit_create(self, doctrine_id, slot_fit_id, base_fit_id):
        """"Create temporary fit" -> a slot -> a fit. D6: a slot that already
        has a live one re-opens its window. Any refusal (the fit left the
        slot, a DNA failure) is a status line: no window, nothing changed."""
        session = self._temp_fit_session()
        if session is None:
            return None
        find = self.fittings.find_member
        member = find(doctrine_id, base_fit_id) if base_fit_id else None
        base = self.fittings.get_fit(base_fit_id) if base_fit_id else None
        if member is None or base is None:
            self._temp_fit_status(
                "Temporary fit: that fit is no longer in the doctrine.",
                error=True)
            return None
        old = session.find(doctrine_id, base_fit_id, find)
        if old is not None and old.is_live:
            self._temp_fit_show(old)
            return old
        try:
            temp = session.create(
                temp_fits.slot_key(doctrine_id, member), base,
                fleet_id=getattr(self, "_last_polled_fleet_id", None),
                to_dna=self._temp_fit_to_dna, find_member=find,
                name=base.name or self._motd_fit_compact_label(base))
        except Exception as exc:
            log.warning("[temp-fit] create refused: %s", exc)
            self._temp_fit_status(f"Temporary fit not created: {exc}",
                                  error=True)
            return None
        if old is not None and old is not temp:
            # An expired temp fit of this slot: its window would now act on
            # the new one (same key) or on a dead one. Close it; forget it.
            self._temp_fit_close_window(old.key)
            if old.key != temp.key:
                session.discard(old.key)
        self._temp_fit_show(temp)
        self._temp_fit_motd_refresh(doctrine_id, push=True)
        self._temp_fit_notify_hub()
        self._temp_fit_status(f"Temporary fit: {temp.name}")
        return temp

    def _temp_fit_open(self, doctrine_id, slot_fit_id):
        """"Edit temporary fit..." / "Open ended temporary fit...": raise the
        slot's window (D6), rebuilt if it is gone; an ended one opens with
        its banner (only Save as refit + Close)."""
        temp = self._temp_fit_find(doctrine_id, slot_fit_id)
        if temp is None:
            self._temp_fit_status("That slot has no temporary fit.",
                                  error=True)
            return
        self._temp_fit_show(temp)

    def _temp_fit_discard_slot(self, doctrine_id, slot_fit_id):
        temp = self._temp_fit_find(doctrine_id, slot_fit_id)
        if temp is not None:
            self._temp_fit_discard(temp.key)

    def _temp_fit_discard(self, key):
        """Discard (the window's button or the MOTD menu - both USER
        actions): the session forgets it, its window goes, the composer
        re-resolves to the library fit, THEN the fleet MOTD is pushed through
        :meth:`_temp_fit_user_push` whatever the Auto-update box says (owner
        decision 2026-12-01), so the fleet stops linking the discarded fit.
        No "changed" test: a discard always changes what the MOTD should link
        (an unchanged markup is still skipped).

        A discarded ENDED temp fit never pushes (Review Focus 1). When the
        helper refused or skipped, the owed refresh chain runs here once and
        an ARMED auto-update link sends the change as before - never after a
        push the helper dispatched, so one discard is at most one push."""
        session = self._temp_fit_session()
        if session is None:
            return
        doctrine_id = key.doctrine_id
        temp = session.get(key)
        was_live = temp is not None and temp.is_live
        session.discard(key)
        self._temp_fit_close_window(key)
        if was_live:
            self._temp_fit_notify_hub()
        if not was_live:
            self._temp_fit_motd_refresh(doctrine_id, push=False)
            return
        if self._temp_fit_user_push(doctrine_id, "discarded"):
            return
        # Refused by the Disband gate: the chain must not autopush over
        # "Fleet is over" either (the status line said "not pushed").
        push = not getattr(getattr(self, "_disband_flow", None), "busy",
                           False)
        if self._refit_change_cancel(doctrine_id):
            self._after_refit_change(doctrine_id, push=push)
        else:
            self._temp_fit_motd_refresh(doctrine_id, push=push)

    # -- the window -----------------------------------------------------------------
    def _temp_fit_show(self, temp):
        """Show ``temp``'s window, building it on first use."""
        window = self._temp_fit_windows.get(temp.key)
        if window is None:
            window = self._temp_fit_build_window(temp)
        window.refresh(temp)
        window.show()
        self._temp_fit_ensure_index()
        return window

    def _temp_fit_build_window(self, temp):
        key = temp.key
        base = self.fittings.get_fit(temp.base_fit_id)
        hull = ((getattr(base, "hull_name", "") if base is not None else "")
                or self._fit_edit_local_name(temp.parsed.ship_type_id) or "")
        window = temp_fit_window.TempFitWindow(
            self.root, temp, hull_name=hull,
            index=getattr(self, "_temp_fit_index", None) or None,
            name_of=self._fit_edit_local_name,
            group_name_of=self._fit_edit_group_name,
            on_change=lambda parsed: self._temp_fit_on_change(key, parsed),
            on_save_as_refit=lambda: self._temp_fit_save_as_refit(key),
            on_discard=lambda: self._temp_fit_discard(key),
            request_stats=self._temp_fit_request_stats,
            dogma_ready=dogma_data.is_loaded(),
            stats_settings=fit_sim_panel.settings(self.config),
            on_close=lambda: self._temp_fit_window_closed(key))
        self._temp_fit_windows[key] = window
        self._temp_fit_close_baselines()[key] = self._temp_fit_slot_dna(temp)
        window.win.bind(
            "<Destroy>",
            lambda event, w=window: self._temp_fit_window_gone(key, w, event),
            add="+")
        return window

    def _temp_fit_window_gone(self, key, window, event):
        """``<Destroy>`` of a window's toplevel: drop it from the dict (only
        that window: a newer one may already hold the key)."""
        if str(getattr(event, "widget", "")) != str(window.win):
            return
        if self._temp_fit_windows.get(key) is window:
            self._temp_fit_windows.pop(key, None)
            self._temp_fit_close_baselines().pop(key, None)

    def _temp_fit_close_window(self, key):
        self._temp_fit_close_baselines().pop(key, None)
        window = self._temp_fit_windows.pop(key, None)
        if window is not None:
            try:
                window.destroy()
            except Exception:
                log.debug("[temp-fit] window destroy failed", exc_info=True)

    def _temp_fit_slot_dna(self, temp):
        """The DNA ``temp``'s slot linked BEFORE the temp fit existed: the
        slot's active library fit, canonical (the form ``temp.dna`` takes),
        or None when the slot or its fit is gone (then any live temp fit
        reads as changed)."""
        try:
            member = self._temp_fits.slot_of(temp, self.fittings.find_member)
            fit_id = getattr(member, "fit_id", None) if member else None
            return self._temp_fit_canonical(fit_id) if fit_id else None
        except Exception:
            log.debug("[temp-fit] slot dna failed", exc_info=True)
            return None

    def _temp_fit_close_baselines(self):
        """``{TempKey: dna}``: the fit each open window's MOTD last carried -
        at window build the slot's PRE-temp active fit
        (:meth:`_temp_fit_slot_dna`: a temp fit made from another refit and
        closed untouched still pushes; edited back to the active fit it does
        not), then the DNA of each CONFIRMED close push (its worker's
        ``on_done(True)``; linked, the hand-off to the auto-update chain).
        A refused, superseded or failed push never moves it. Created on
        first use."""
        baselines = getattr(self, "_temp_fit_close_dna", None)
        if baselines is None:
            baselines = self._temp_fit_close_dna = {}
        return baselines

    def _temp_fit_window_closed(self, key):
        """The USER closed ``key``'s window (``Close`` / the title-bar X; the
        window hid itself first). Pushes through :meth:`_temp_fit_user_push`
        - but only while the temp fit is still LIVE (expired / discarded
        never push from here, Review Focus 1) and its DNA differs from the
        window's baseline (:meth:`_temp_fit_close_baselines`: nothing new to
        send). The baseline moves to the DNA a push actually carried, and
        only once it is CONFIRMED (``on_done(True)``) - for this window still
        (a rebuilt window under the same key keeps its own seed) and only
        while the baseline is still the one it saw at dispatch (a late success
        never overwrites a newer one): a refused,
        queued-then-superseded or failed push leaves it, so the next Close
        retries. ``check`` runs at (re)dispatch time, so a Close queued
        behind another push records the DNA it really sent. Returns True
        when a push was dispatched or queued."""
        session = self._temp_fit_session()
        temp = session.get(key) if session is not None else None
        if temp is None or not temp.is_live:
            return False
        baselines = self._temp_fit_close_baselines()
        if baselines.get(key) == temp.dna:
            return False
        window = self._temp_fit_windows.get(key)
        sent = []
        seen = []                   # the baseline at (re)dispatch time

        def still_live():
            current = session.get(key)
            if current is None or not current.is_live:
                return False
            sent[:] = [current.dna]
            seen[:] = [baselines.get(key)]
            return True

        def done(ok):
            # A late success never overwrites a NEWER baseline (one set
            # while this push was out, e.g. a linked hand-off).
            if (ok and sent and key in baselines
                    and baselines.get(key) == seen[0]
                    and self._temp_fit_windows.get(key) is window):
                baselines[key] = sent[0]
        return self._temp_fit_user_push(key.doctrine_id, "edited",
                                        check=still_live, on_done=done)

    def _temp_fit_user_push(self, doctrine_id, what, *, check=None,
                            on_done=None):
        """THE push of a USER temp-fit action (window Close, Discard),
        whatever the Auto-update box says - but only when (else one status
        line "Temporary fit <what> - MOTD not pushed (<why>).", never a
        dialog):

        * the composer shows ``doctrine_id`` (else the composed MOTD does not
          carry it);
        * Disband Fleet is not running (its "Fleet is over" MOTD must not be
          overwritten between its write and its end);
        * an FC character is authenticated (the fleet and the boss are
          re-resolved by the push itself: a stale cached "not boss" never
          refuses here).

        Auto-update ON: never a manual push - the doctrine's pending
        debounce is flushed through the normal chain WITH push
        (``_after_refit_change`` / ``_temp_fit_motd_refresh(push=True)``), so
        autopush's in-flight, budget and staging rules apply; ``check()``
        then ``on_done(True)`` (the link owns delivery and retries).

        Auto-update OFF: flush to ONE push: cancel the pending debounce, run
        the chain it owed without its autopush (or just re-resolve the
        composer), so the composer shows the change at once. SINGLE FLIGHT:
        while a quiet push (``_motd_quiet_inflight``), a chat refit push
        (``_motd_refit_inflight``) or an auto-update PUT is out, the request
        is QUEUED instead (``_temp_fit_quiet_pending``, latest wins, a
        superseded request's ``on_done`` never runs, one that replaces a
        queued Discard of the same doctrine keeps its ``check`` only to
        record the DNA - it can no longer veto; the polled fleet id is
        kept with it; status line "MOTD push queued") and :meth:`_temp_fit_on_motd_idle` re-runs
        this whole method from that push's done - gates, composition and
        ``check`` again; a fleet-chat form push owns the MOTD, so that one
        refuses. Then compose, ask ``check()`` (the caller's last word;
        False aborts), skip when the markup is what was last pushed, and
        send it QUIETLY through "Set as fleet MOTD"
        (``_set_fleet_motd(quiet=True)``: its fleet/boss re-resolve, status
        line and manual-push record, but no warning, confirm or error box -
        no modal dialogs on top of a live fight); ``on_done(ok)`` is its
        worker's answer.

        System endings (fleet end, disband, library deletes, expiry,
        shutdown) never reach this (Review Focus 1); a Disband that ran
        drops a queued request. Returns True when a push was dispatched or
        queued (or, linked, handed to the chain)."""
        def refuse(why):
            self._temp_fit_status(
                f"Temporary fit {what} - MOTD not pushed ({why}).")
            return False

        selected = None
        if getattr(self, "_motd_doctrine_var", None) is not None:
            try:
                selected = self._motd_selected_doctrine()
            except Exception:
                selected = None
        if selected is None:
            return refuse("no doctrine in the MOTD composer")
        if getattr(selected, "id", None) != doctrine_id:
            return refuse("composer shows another doctrine")
        if getattr(getattr(self, "_disband_flow", None), "busy", False):
            return refuse("Disband Fleet is running")
        try:
            auth = self._motd_selected_fc_auth() or self.esi_auth
        except Exception:
            auth = None
        if auth is None or not getattr(auth, "is_authenticated", False):
            return refuse("no authenticated FC character")
        if getattr(self, "_motd_link_enabled", False):
            if self._refit_change_cancel(doctrine_id):
                self._after_refit_change(doctrine_id)
            else:
                self._temp_fit_motd_refresh(doctrine_id, push=True)
            handed = check() if check is not None else True
            if handed and on_done is not None:
                on_done(True)
            return handed
        if self._refit_change_cancel(doctrine_id):
            self._after_refit_change(doctrine_id, push=False)
        else:
            self._temp_fit_motd_refresh(doctrine_id, push=False)
        busy = self._temp_fit_push_busy()
        if busy == "form":
            return refuse("another MOTD push is in flight")
        if busy is not None:
            previous = getattr(self, "_temp_fit_quiet_pending", None)
            if (previous is not None and previous[0] == doctrine_id
                    and _never_vetoes(previous[2])
                    and not _never_vetoes(check)):
                # It replaces an unconditional request (a Discard) of the
                # SAME doctrine: its own check may no longer veto, or that
                # push would be lost.
                check = _no_veto(check)
            self._temp_fit_quiet_pending = (
                doctrine_id, what, check, on_done,
                getattr(self, "_last_polled_fleet_id", None))
            self._temp_fit_status(f"Temporary fit {what} - MOTD push queued "
                                  "(another MOTD push is in flight).")
            return True
        self._temp_fit_quiet_pending = None       # this one is the latest
        try:
            markup = self._motd_output_markup()[0]
        except Exception:
            log.exception("[temp-fit] %s: composing the MOTD failed", what)
            return False
        if check is not None and not check():
            return False
        if markup == getattr(self, "_motd_last_pushed_markup", None):
            return False
        try:
            return bool(self._set_fleet_motd(quiet=True, on_done=on_done))
        except Exception as exc:
            log.exception("[temp-fit] %s: Set as fleet MOTD failed", what)
            self._temp_fit_status(f"MOTD not pushed: {exc}", error=True)
            return False

    def _temp_fit_push_busy(self):
        """Which MOTD writer is out (plain bools, Tk thread): "quiet" (a
        quiet "Set as fleet MOTD", or a chat refit push - a request queues
        behind either and goes out from its ``motd_idle``), "autopush",
        "form" (a fleet-chat form push) or None."""
        if getattr(self, "_motd_quiet_inflight", False) or \
                getattr(self, "_motd_refit_inflight", False):
            return "quiet"
        if getattr(self, "_motd_autopush_inflight", False):
            return "autopush"
        if getattr(getattr(self, "_form_controller", None), "push_inflight",
                   False):
            return "form"
        return None

    def _temp_fit_on_motd_idle(self):
        """A quiet, auto-update or chat refit MOTD push reported back (fc_gui's
        ``_done`` of any, after its latch cleared): send the queued request, if any,
        by re-running :meth:`_temp_fit_user_push` from the top - its gates
        (composer doctrine, Disband running, FC auth), composition and
        ``check`` are re-asked NOW. Still busy (another writer is out):
        stays queued for that writer's done. The fleet poll saw another
        fleet (``_last_polled_fleet_id``) since it was queued: dropped with
        a status line, its ``on_done`` never runs."""
        pending = getattr(self, "_temp_fit_quiet_pending", None)
        if pending is None or self._temp_fit_push_busy() in ("quiet",
                                                             "autopush"):
            return
        self._temp_fit_quiet_pending = None
        doctrine_id, what, check, on_done, fleet_id = pending
        if getattr(self, "_last_polled_fleet_id", None) != fleet_id:
            self._temp_fit_status(
                f"Temporary fit {what} - MOTD not pushed (fleet changed).")
            return
        self._temp_fit_user_push(doctrine_id, what, check=check,
                                 on_done=on_done)

    def _temp_fit_on_change(self, key, parsed):
        """Every accepted edit. ``update`` RAISES to refuse (expired / unknown
        / a DNA failure) and the window then keeps its old fit. The MOTD
        follows through the shared debouncer: a burst = one auto-push."""
        self._temp_fits.update(key, parsed, to_dna=self._temp_fit_to_dna)
        self._refit_change_soon(key.doctrine_id)

    def _temp_fit_request_stats(self, parsed, request):
        """The window's stats ask, on the fittings pane's own worker."""
        threading.Thread(
            target=self._fit_sim_worker,
            args=(0, parsed, request.tier, request.disciplines, request.ammo),
            kwargs={"reply": request}, daemon=True).start()

    # -- the item search index ----------------------------------------------------------
    def _temp_fit_ensure_index(self):
        """Build the browser's search index once, on a worker, after the
        dogma table loads (one worker at a time). A worker that does not
        start releases the latch (the next show retries) and never raises
        into ``_temp_fit_create``, whose MOTD refresh and status still run."""
        if (getattr(self, "_temp_fit_index", None) is not None
                or getattr(self, "_temp_fit_index_loading", False)):
            return
        self._temp_fit_index_loading = True
        try:
            threading.Thread(target=self._temp_fit_build_index, args=(),
                             daemon=True).start()
        except Exception:
            self._temp_fit_index_loading = False
            log.warning("[temp-fit] item index worker did not start",
                        exc_info=True)

    def _temp_fit_build_index(self):
        """WORKER THREAD: decode the dogma table, then index the bundled
        ``fit_types.json`` + ``inv_groups.json`` (never the catalog's private,
        worker-mutated ``_by_id``). The answer goes back through ``_post_ui``."""
        ok = dogma_data.load()
        index = None
        try:
            path = resolve_data_file("fit_types.json", prefer="bundle")
            with open(path, encoding="utf-8") as fh:
                rows = json.load(fh)
            groups = overview_templates.load_tables()[0]
            meta_of = dogma_data.type_meta if ok else (lambda _tid: 0)
            index = fit_item_search.SearchIndex.build(rows.items(), groups,
                                                      meta_of)
        except Exception:
            log.warning("[temp-fit] item index build failed", exc_info=True)
        self._post_ui(self._temp_fit_index_ready, index, ok)

    def _temp_fit_index_ready(self, index, ok):
        """Tk thread: hand the index to every open window, and bring their
        rows live now that the dogma table is in."""
        self._temp_fit_index_loading = False
        if index is not None:
            self._temp_fit_index = index
        for window in list(self._temp_fit_windows.values()):
            try:
                if index is not None:
                    window.set_index(index)
                if ok and dogma_data.is_loaded():
                    window.set_dogma_ready(True)
                else:
                    window.view.set_status(UNAVAILABLE_STATUS, error=True)
            except Exception:
                log.debug("[temp-fit] window update failed", exc_info=True)

    # -- MOTD ------------------------------------------------------------------------------
    def _temp_fit_overlay(self, doctrine, table, names=None):
        """The SECOND input of ``_motd_refit_active``: write the live temp
        fits' substitutions over ``table`` (temp wins, the ACTIVE fit's pill
        included) and return the DNAs they claimed. When ``names`` (the
        refit map's tooltip names) is given, each claimed DNA names its temp
        fit there too, so ``_motd_refit_active_name`` - the chip tooltip
        "follows the temporary fit -> <name>" - names the temp fit, never
        the pill's own label (the substitute name is blank, D7)."""
        session = self._temp_fit_session()
        if session is None:
            return frozenset()
        subs = session.substitutions(doctrine, self._temp_fit_canonical,
                                     self.fittings.find_member)
        table.update(subs)
        if names is not None and subs:
            doctrine_id = getattr(doctrine, "id", None)
            by_dna = {temp.dna: temp.name for temp in session.live()
                      if temp.key.doctrine_id == doctrine_id}
            for dna, (temp_dna, _blank) in subs.items():
                names[dna] = by_dna.get(temp_dna) or ""
        return frozenset(subs)

    def _motd_follows_temp(self, dna, doctrine=None):
        """``ResolveContext.follows_temp``: does a temp fit answer ``dna``?"""
        if self._motd_refit_active(dna, doctrine) is None:
            return False
        claimed = getattr(self, "_motd_refit_temp", None) or ()
        if dna in claimed:
            return True
        return bool(claimed) and self._canonical_fit_dna(dna) in claimed

    def _temp_fit_notify_hub(self):
        """FIT-5: schedule a doctrine-fits upload so active/ended temp fits sync."""
        sched = getattr(self, "_hub_schedule_doctrine_fits_push", None)
        if callable(sched):
            try:
                sched(500)
                return
            except Exception:
                log.debug("[temp-fit] hub schedule failed", exc_info=True)
        push = getattr(self, "_hub_push_doctrine_fits", None)
        if callable(push):
            try:
                push()
            except Exception:
                log.debug("[temp-fit] hub push failed", exc_info=True)

    def _temp_fit_motd_refresh(self, doctrine_id, *, push):
        """Re-resolve the composer when it shows ``doctrine_id``: tray +
        synchronous preview, and ONLY when ``push`` an armed auto-update.
        Expiry always passes ``push=False`` (Review Focus 1)."""
        if getattr(self, "_motd_doctrine_var", None) is None:
            return
        try:
            selected = self._motd_selected_doctrine()
        except Exception:
            selected = None
        if selected is None or getattr(selected, "id", None) != doctrine_id:
            return
        palette = getattr(self, "_motd_palette", None)
        if palette is not None:
            palette.refresh_tray()
        if getattr(self, "_motd_preview", None) is not None:
            self._rebuild_motd_preview()
        if push and getattr(self, "_motd_link_enabled", False):
            self._motd_maybe_autopush()

    # -- expiry hooks (reached through notify) -----------------------------------------
    def _temp_fit_expired(self, keys):
        """Every key that just expired: its window shows the banner (D8),
        then each doctrine's composer refreshes WITHOUT a push. Returns how
        many expired. A hidden window stays hidden (no pop-up over the game
        at fleet end): the MOTD menu reaches it again."""
        session = self._temp_fit_session()
        keys = list(keys or ())
        doctrines = []
        for key in keys:
            temp = session.get(key) if session is not None else None
            window = self._temp_fit_windows.get(key)
            if window is not None and temp is not None:
                try:
                    window.mark_expired(temp.expired)
                except Exception:
                    log.debug("[temp-fit] mark_expired failed", exc_info=True)
            if key.doctrine_id not in doctrines:
                doctrines.append(key.doctrine_id)
        for doctrine_id in doctrines:
            self._temp_fit_motd_refresh(doctrine_id, push=False)
        if keys:
            self._temp_fit_notify_hub()
        return len(keys)

    def _temp_fit_on_fleet_answer(self, fleet_id):
        """The primary's fleet poll gave a DEFINITE answer (D11)."""
        session = self._temp_fit_session()
        if session is not None:
            self._temp_fit_expired(session.on_fleet_answer(fleet_id))

    def _temp_fit_on_disband(self, res):
        """Disband Fleet finished a run (``res`` None = the run failed and
        the fleet is not over). The link is already off (DisbandFlow._go);
        this never pushes and never touches it. A run that ended the fleet
        also drops a queued Close / Discard push (it must never land over
        "Fleet is over")."""
        if res is not None:
            self._temp_fit_quiet_pending = None
        session = self._temp_fit_session()
        if session is not None and res is not None:
            self._temp_fit_expired(session.on_disband())

    def _temp_fit_on_pick(self, doctrine_id, fit_id):
        """A fit was picked for a slot (chip, menu, chat swap), D10: even a
        re-pick of the active fit ends that slot's temp fit. Returns how many
        ended: non-zero makes fc_gui treat the pick as a real change (M1)."""
        session = self._temp_fit_session()
        if session is None or not doctrine_id or not fit_id:
            return 0
        return self._temp_fit_expired(session.on_slot_pick(
            doctrine_id, fit_id, self.fittings.find_member))

    def _temp_fit_on_reset(self, doctrine_id):
        """Reset to defaults (menu, chat, ``form``): the doctrine's temp fits
        end, every slot. Returns how many ended (see ``_temp_fit_on_pick``)."""
        session = self._temp_fit_session()
        if session is None or not doctrine_id:
            return 0
        return self._temp_fit_expired(session.on_reset(doctrine_id))

    def _temp_fit_on_chat_noop(self, doctrine_id, command, resolution):
        """The chat ``refit`` command resolved to a NO-OP, which never reaches
        ``_refits_swap`` / ``_refits_reset``: a reset ends the doctrine's temp
        fits; a re-pick of the active fit ends that slot's (D10). Only a line
        that names exactly ONE fit is a pick: an ambiguous line whose every
        match was already active (``refit 1`` at defaults) ends nothing.
        Returns how many ended (fc_gui then runs
        :meth:`_temp_fit_chat_ended`)."""
        if getattr(command, "reset", False):
            return self._temp_fit_on_reset(doctrine_id)
        repicked = tuple(getattr(resolution, "repicked", ()) or ())
        if len(repicked) != 1:
            return 0
        return self._temp_fit_on_pick(doctrine_id, repicked[0])

    def _temp_fit_chat_ended(self, doctrine_id, count):
        """A chat no-op ended ``count`` temp fits: run the chat SWAP path (the
        refit chain, then ``_motd_push_after_refit``) so the fleet stops
        linking the dead fit. Returns the toast's extra lines."""
        self._after_refit_change(doctrine_id)
        return [ended_line(count), self._motd_push_after_refit(doctrine_id)]

    def _temp_fit_on_library_change(self):
        """A delete / removal moved the library: a temp fit whose slot or base
        fit is gone ends "slot removed" (a rename changes nothing)."""
        session = self._temp_fit_session()
        if session is not None and session.live():
            self._temp_fit_expired(session.on_library_change(
                self.fittings.find_member, self.fittings.get_fit))

    # -- Save as refit (D9) ------------------------------------------------------------------
    def _temp_fit_save_as_refit(self, key):
        """Ask for a name (non-grabbing), then :meth:`_temp_fit_commit_refit`.
        Works for an expired temp fit too (D8)."""
        session = self._temp_fit_session()
        temp = session.get(key) if session is not None else None
        if temp is None:
            return
        base = self.fittings.get_fit(temp.base_fit_id)
        stem = (getattr(base, "name", "") if base is not None else "") \
            or temp.name
        window = self._temp_fit_windows.get(key)
        self._temp_fit_prompt_name(
            stem + EDITED_SUFFIX,
            lambda name: self._temp_fit_commit_refit(key, temp, name),
            parent=window.win if window is not None else None)

    def _temp_fit_commit_refit(self, key, temp, name):
        """The library write: a new ``eft`` Fit from the temp fit, added as a
        refit of its slot NOW (``slot_of``, an id of THAT member) and made
        active, saved; the temp fit ends, the refit chain runs (it pushes as
        any refit change does). Slot gone -> a library-only save."""
        session = self._temp_fit_session()
        name = str(name or "").strip()
        if session is None or not name:
            return False
        if session.get(key) is not temp:
            self._temp_fit_status("That temporary fit is gone.", error=True)
            return False
        parsed = copy.deepcopy(temp.parsed)
        base = self.fittings.get_fit(temp.base_fit_id)
        hull_id = parsed.ship_type_id or getattr(base, "hull_type_id", 0)
        hull_name = ((getattr(base, "hull_name", "") if base is not None
                      else "") or self._fit_edit_local_name(hull_id) or "")
        fit = Fit(id="", name=name, hull_type_id=hull_id, hull_name=hull_name,
                  source="eft", raw_text="", parsed=parsed, dna=temp.dna,
                  notes="", esi_fitting_ids={}, created="", modified="")
        try:
            fit.dna = fit_dna.to_dna(parsed, self.type_catalog)
        except Exception:
            log.debug("[temp-fit] to_dna failed; the temp dna kept",
                      exc_info=True)
        fit.raw_text = self._render_eft(fit)
        doctrine_id = key.doctrine_id
        new_id = self.fittings.add_fit(fit)
        member = session.slot_of(temp, self.fittings.find_member)
        if member is None:
            outcome = (f"Saved '{name}' to the library (its doctrine slot "
                       "is gone).")
        elif not self.fittings.add_refit(doctrine_id, slot_fit_ids(member)[0],
                                         new_id):
            outcome = (f"Saved '{name}' to the library (its doctrine slot "
                       "did not accept it as a refit).")
        elif not self.fittings.set_active_refit(doctrine_id, new_id):
            outcome = (f"Saved '{name}' as a refit (it could not be made "
                       "the active one).")
        else:
            outcome = None
        slotted = outcome is None
        self.fittings.save()
        session.discard(key)
        self._temp_fit_close_window(key)
        self._after_refit_change(doctrine_id)
        refresh = getattr(self, "_refit_refresh_library_views", None)
        if refresh is not None:
            refresh()
        self._temp_fit_status(
            outcome or f"Saved '{name}' as the active refit.",
            error=not slotted)
        return slotted

    def _temp_fit_prompt_name(self, default, on_ok, parent=None):
        """A small NON-grabbing name prompt (a grab deafens the FCPreview
        tiles), centred over ``parent`` (the pop-out) or the main window.
        ``on_ok(name)`` runs on Save / Return; Cancel / Escape / closing it
        run nothing."""
        parent = parent if parent is not None else self.root
        win = tk.Toplevel(parent)
        win.title(SAVE_TITLE)
        make_modal(win, parent, on_cancel=win.destroy, grab=False)
        bg = ui_theme.BG_DARK
        tk.Label(win, text=SAVE_PROMPT, font=("Consolas", 9),
                 fg=ui_theme.FG_TEXT, bg=bg).pack(anchor=tk.W, padx=12,
                                                  pady=(12, 4))
        var = tk.StringVar(master=win, value=default)
        entry = tk.Entry(win, textvariable=var, width=44, font=("Consolas", 10),
                         bg=ui_theme.BG_ENTRY, fg=ui_theme.FG_TEXT,
                         insertbackground=ui_theme.FG_TEXT)
        entry.pack(fill=tk.X, padx=12)
        entry.select_range(0, tk.END)

        def ok(_event=None):
            name = var.get().strip()
            if not name:
                return "break"
            win.destroy()
            on_ok(name)
            return "break"

        buttons = tk.Frame(win, bg=bg)
        buttons.pack(fill=tk.X, padx=12, pady=12)
        ttk.Button(buttons, text="Cancel", style="Dark.TButton",
                   command=win.destroy).pack(side=tk.RIGHT, padx=4)
        ttk.Button(buttons, text="Save", style="Green.TButton",
                   command=ok).pack(side=tk.RIGHT, padx=4)
        entry.bind("<Return>", ok, add="+")
        entry.focus_set()
        win.prompt_entry = entry          # test seam
        win.prompt_ok = ok
        return win
