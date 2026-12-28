"""FCTool-only "Assign…" window and EVE-mail wiring for Intel capture episodes.

Split out of ``intel_flow_wiring.py`` so FCPilot (which reuses
:class:`intel_flow_wiring.IntelFlowMixin`) never imports ``intel_assign``,
``intel_assign_ui``, ``evemail_send``, or ``fleet_stats``.

``FCToolGUI`` inherits :class:`IntelAssignMixin` ahead of
``overview_scan_wiring.OverviewScanMixin`` (which inherits
``intel_flow_wiring.IntelFlowMixin``), so the lifecycle hooks
(``_intelflow_init`` / ``_intelflow_start``) and ``_intelflow_extra_actions``
plug straight into the shared panel without changing FCTool's UI or behavior.
"""
from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import intel_assign as ia
import intel_episodes as ie
from app_log import exc_where

log = logging.getLogger(__name__)

_where = exc_where
TEMP_FIT_TAG = " (temporary)"     # suffix on a fit-map name taken from a live temp fit


_ACTIVE = object()                # "whatever doctrine the app uses now"
NO_ROSTER_NOTE = ("No fleet roster: you must be fleet boss for ESI to list members. "
                  "Press Refresh fleet, or type pilot names into a list's 'Also assign'.")


def _target(p: ie.EpisodePilot) -> ia.Hostile:
    return ia.Hostile(p.name, p.char_id, p.ship, p.ship_type_id, p.group)


def hostiles_of(ep: ie.Episode) -> list[ia.Hostile]:
    """The episode's hostile side as ``intel_assign.Hostile``: no blues, and no
    pilots nobody checked (:func:`unknown_of`)."""
    return [_target(p) for p in ep.hostiles() if p.name and p.standing]


def unknown_of(ep: ie.Episode) -> list[ia.Hostile]:
    """The pilots EVE did not identify: no answer ("unknown") or never asked
    (""). A name that also stands in the list as a blue (the same pilot read
    twice) is that blue."""
    blue = {p.name.casefold() for p in ep.pilots if p.standing == "friendly"}
    return [_target(p) for p in ep.pilots
            if p.standing in ("unknown", "") and p.name
            and p.name.casefold() not in blue]


class _FleetPull:
    """One fleet pull, with the names read for it: a doctrine change evaluates
    the same pull again and must not ask EVE for anything twice."""

    def __init__(self, members=(), at=None):
        self.members = [m for m in (members or ()) if isinstance(m, dict)]
        self.at = at
        self.lock = threading.Lock()      # held by the worker that reads the names
        self.names: dict[int, str] | None = None
        self.ship_names: dict[int, str] = {}


def _title(ep: ie.Episode) -> str:
    return f"Assign - {ep.summary()}"


class IntelAssignMixin:
    """FCTool-only Assign window and EVE-mail mixin."""

    def _intelflow_init(self):
        super()._intelflow_init()
        self._intelflow_assign = {}

    def _intelflow_start(self):
        """Re-apply the saved mail-scope opt-in BEFORE the first token refresh
        or login that needs it, then delegate to ``IntelFlowMixin``."""
        try:
            if self._ovscan_cfg().get("mail_scope"):
                import esi_auth
                esi_auth.enable_optional_scope(esi_auth.MAIL_SEND_SCOPE)
        except Exception as exc:
            log.warning("[intel] mail scope opt-in failed: %s", _where(exc))
        super()._intelflow_start()

    def _intelflow_extra_actions(self):
        """Insert ``Assign…`` between Export… and Delete in FCTool."""
        return (("Assign…", self._intelflow_assign_open),) + tuple(
            super()._intelflow_extra_actions()
        )

    # -- 3. utilization: the Assign window ----------------------------------------
    def _intelflow_doctrine(self):
        for attr in ("_active_fleet_doctrine", "_active_doctrine_obj"):
            fn = getattr(self, attr, None)
            if callable(fn):
                try:
                    doc = fn()
                except Exception:
                    doc = None
                if doc is not None:
                    return doc
        return None

    def _intelflow_fit_map(self, hull_ids, doctrine=_ACTIVE):
        """Tk thread: ``(fit map, doctrine, temp count)``. The map is hull type
        id -> (fit name, module kinds); ``temp count`` is how many LIVE
        temporary fits contributed to those kinds.

        ESI gives only the pilot's hull, so a hull a doctrine fields in several
        slots is UNION-ed (owner decision): every pilot on it counts as carrying
        everything ANY of its slots' fits carries, temp fits included. Per slot
        (``doctrine_fit_ids``: every slot's active fit id, best first) a live
        temp fit replaces the library fit it was made from; the name is the
        first slot's, tagged ``TEMP_FIT_TAG`` when a temp fit contributed.

        A hull the doctrine does not name (or no doctrine active): a single live
        temp fit of that hull wins over the library's lone fit when no doctrine
        is active, and stands in when the hull has no fit at all; two or more
        live temp fits of one hull are ambiguous (none). The session is only
        read. ``doctrine``: the one to use (None = none), by default the
        active one."""
        out = {}
        n_temp = 0
        store = getattr(self, "fittings", None)
        if store is None:
            return out, None, n_temp
        try:
            import fleet_stats
            if doctrine is _ACTIVE:
                doctrine = self._intelflow_doctrine()
            fits_by_hull = fleet_stats.index_fits(store.list_fits())
            doctrine_ids = fleet_stats.doctrine_fit_ids(doctrine, fits_by_hull)
        except Exception as exc:
            log.warning("[intel] fit lookup failed: %s", _where(exc))
            return out, None, n_temp
        group_of = None
        try:
            import dogma_data
            if dogma_data.is_loaded():
                group_of = dogma_data.type_group
        except Exception:
            group_of = None
        session = None
        try:
            getter = getattr(self, "_temp_fit_session", None)
            session = getter() if callable(getter) else None
            live_temps = list(session.live()) if session is not None else []
        except Exception as exc:
            log.warning("[intel] temporary fit lookup failed: %s", _where(exc))
            session, live_temps = None, []

        def mods_of(obj):
            return getattr(getattr(obj, "parsed", None), "modules", ()) or ()

        def lone_temp(hull):
            same = [t for t in live_temps
                    if int(getattr(t.parsed, "ship_type_id", 0) or 0) == hull]
            return same[0] if len(same) == 1 else None

        for hull in hull_ids:
            try:
                ids = list(doctrine_ids.get(hull) or ()) if doctrine is not None else []
                by_id = {str(getattr(f, "id", "")): f for f in (fits_by_hull.get(hull) or ())}
                slots = [by_id[i] for i in dict.fromkeys(str(i) for i in ids) if i in by_id]
                if slots:
                    modules, name, used_temp = [], "", 0
                    for fit in slots:
                        temp = None
                        if live_temps:
                            found = session.find(getattr(doctrine, "id", ""),
                                                 getattr(fit, "id", ""), store.find_member)
                            temp = found if found is not None and found.is_live else None
                        modules.extend(mods_of(temp if temp is not None else fit))
                        used_temp += temp is not None
                        if not name:
                            name = getattr(temp if temp is not None else fit, "name", "")
                    kinds = ia.fit_kinds(modules, group_of)
                    n_temp += used_temp
                    out[hull] = (name + (TEMP_FIT_TAG if used_temp else ""), kinds)
                    continue
                temp = lone_temp(hull) if live_temps else None
                if temp is not None:
                    n_temp += 1
                    out[hull] = (f"{temp.name}{TEMP_FIT_TAG}",
                                 ia.fit_kinds(mods_of(temp), group_of))
                    continue
                fit = fleet_stats.fit_for_hull(hull, doctrine, fits_by_hull, doctrine_ids,
                                               doctrine_active=doctrine is not None)
                if fit is not None:
                    out[hull] = (getattr(fit, "name", ""),
                                 ia.fit_kinds(mods_of(fit), group_of))
            except Exception as exc:
                log.warning("[intel] fit lookup failed: %s", _where(exc))
        return out, doctrine, n_temp

    def _intelflow_fleet_members(self):
        cached = getattr(self, "_last_specialized_args", None)
        if cached:
            try:
                return list(cached[0] or []), getattr(self, "_intelflow_fleet_at", None)
            except Exception:
                pass
        return [], None

    def _intelflow_roster(self, pull, done, doctrine=_ACTIVE):
        """One :class:`_FleetPull` under one doctrine -> roster on a worker
        (names need ESI, once per pull), then ``done(roster, note, cover)`` on
        the Tk thread."""
        hulls = {int(m.get("ship_type_id") or 0) for m in pull.members}
        fit_map, doctrine, n_temp = self._intelflow_fit_map(hulls, doctrine)
        unflown = self._intelflow_unflown_kinds(doctrine, hulls)
        catalog = getattr(self, "type_catalog", None)

        def read_names():
            names, ship_names = {}, {}
            try:
                from esi_auth import ESIAuth
                from zkill_monitor import resolve_name
                ESIAuth._prime_character_names(pull.members)
                for m in pull.members:
                    cid = int(m.get("character_id") or 0)
                    if cid:
                        n = resolve_name(cid, "character")
                        if n and not str(n).isdecimal():   # an unresolved id comes back as its digits
                            names[cid] = n
            except Exception as exc:
                log.warning("[intel] fleet names failed: %s", _where(exc))
            for hull in hulls:
                nm = ""
                try:
                    nm = catalog.resolve_name(hull) if catalog is not None else ""
                except Exception:
                    nm = ""
                ship_names[hull] = nm or ""
            pull.names, pull.ship_names = names, ship_names

        def work():
            with pull.lock:
                if pull.names is None:
                    read_names()
            pulled_at = pull.at
            roster = ia.roster_from_fleet(pull.members, pull.names, pull.ship_names, fit_map)
            cover = ia.FitCover(str(getattr(doctrine, "id", "") or ""),
                                str(getattr(doctrine, "name", "") or ""),
                                ia.uncovered_hulls(roster, fit_map), unflown)
            with_kit = sum(1 for f in roster if f.kinds)
            doc = f"doctrine {doctrine.name}" if doctrine is not None else "no doctrine active"
            if n_temp:
                doc += f", incl. {n_temp} temporary fit{'s' if n_temp != 1 else ''}"
            when = (time.strftime(" at %H:%M", time.localtime(pulled_at))
                    if pulled_at else "")
            note = (f"Fleet: {len(roster)} pilots from the fleet ESI pull{when}; "
                    f"{with_kit} carry EWAR / tackle per their fit ({doc}).")
            if not roster:
                note = NO_ROSTER_NOTE
            self._post_ui(done, roster, note, cover)

        threading.Thread(target=work, daemon=True, name="intel-roster").start()

    def _intelflow_unflown_kinds(self, doctrine, hulls):
        """Tk thread: the module kinds of the doctrine's fits for hulls nobody
        in the fleet flies."""
        store = getattr(self, "fittings", None)
        if doctrine is None or store is None:
            return frozenset()
        try:
            import fleet_stats
            fielded = set(fleet_stats.doctrine_fit_ids(
                doctrine, fleet_stats.index_fits(store.list_fits())))
            fit_map = self._intelflow_fit_map(fielded - set(hulls), doctrine)[0]
            return frozenset(k for _name, kinds in fit_map.values() for k in kinds)
        except Exception as exc:
            log.warning("[intel] fit lookup failed: %s", _where(exc))
            return frozenset()

    def _intelflow_doctrines(self):
        """``[(id, name)]`` of every doctrine, by name (the window's drop-down)."""
        try:
            docs = [(str(d.id), str(d.name or "")) for d in self.fittings.list_doctrines()]
        except Exception as exc:
            log.warning("[intel] doctrine list failed: %s", _where(exc))
            return []
        return sorted(docs, key=lambda d: (d[1].casefold(), d[0]))

    def _intelflow_evaluate(self, box, choice, done):
        """Tk thread: evaluate the last fleet pull (no new one) for one Assign
        window. ``choice``: a doctrine id, "" for no doctrine, None to follow
        the active one. A deleted doctrine falls back to the active one; the
        ``cover`` handed to ``done`` says which doctrine was used."""
        doctrine = None
        if choice:
            try:
                doctrine = self.fittings.get_doctrine(choice)
            except Exception as exc:
                log.warning("[intel] doctrine lookup failed: %s", _where(exc))
        if choice is None or (choice and doctrine is None):
            doctrine = self._intelflow_doctrine()
        if not box.pull.members:
            box.pull = _FleetPull(*self._intelflow_fleet_members())
        if not box.pull.members:
            done([], NO_ROSTER_NOTE, ia.FitCover(str(getattr(doctrine, "id", "") or ""),
                                                 str(getattr(doctrine, "name", "") or "")))
            return
        self._intelflow_roster(box.pull, done, doctrine)

    def _intelflow_refresh_fleet(self, box, done):
        """Pull the fleet into ``box``; ``done(error)`` on the Tk thread
        ("" = the pull worked and can be evaluated)."""
        auth = self._active_auth_for_intel()
        if auth is None:
            done("No SSO character to pull the fleet with.")
            return

        def pulled(members):
            box.pull = _FleetPull(members, time.time())
            done("")

        def work():
            try:
                members, status = auth.get_fleet_members_ex()
            except Exception as exc:
                log.warning("[intel] fleet pull failed: %s", _where(exc))
                members, status = None, 0
            if members is None:
                why = {403: "ESI refused: you are not the fleet boss",
                       404: "not in a fleet"}.get(status, f"ESI error {status}")
                self._post_ui(done, f"Fleet pull failed: {why}.")
                return
            self._post_ui(pulled, members)

        threading.Thread(target=work, daemon=True, name="intel-fleet").start()

    def _intelflow_resolve_ids(self, names, done):
        auth = self._active_auth_for_intel()
        if auth is None:
            return

        def work():
            try:
                if hasattr(auth, "resolve_names_to_ids_ex"):
                    found, _failed, err = auth.resolve_names_to_ids_ex(list(names))
                    if err:
                        log.warning("[intel_assign] resolve_names_to_ids failed: %s", err)
                else:
                    found = auth.resolve_names_to_ids(list(names)) or {}
            except Exception:
                found = {}
            self._post_ui(done, found)

        threading.Thread(target=work, daemon=True, name="intel-ids").start()

    def _intelflow_mail_auth(self):
        """The ESIAuth the mails go out from: the primary SSO character."""
        return self._active_auth_for_intel()

    def _intelflow_mail_ready(self):
        import esi_auth
        auth = self._intelflow_mail_auth()
        if auth is None:
            return False, "No SSO character is logged in."
        try:
            ok = auth.has_scope(esi_auth.MAIL_SEND_SCOPE)
        except Exception:
            ok = False
        if not ok:
            return False, (f"{getattr(auth, 'character_name', 'This character')} has "
                           "not granted FCTool the EVE-mail permission.")
        return True, ""

    def _intelflow_authorize_mail(self):
        import esi_auth
        esi_auth.enable_optional_scope(esi_auth.MAIL_SEND_SCOPE)
        self._ovscan_cfg()["mail_scope"] = True
        self._save_config()
        login = getattr(self, "_esi_login", None)
        if callable(login):
            login()

    def _intelflow_send(self, mails, on_progress, on_done):
        import evemail_send
        auth = self._intelflow_mail_auth()
        if auth is None:
            return None
        queued = [evemail_send.QueuedMail(m.subject, m.body, m.recipients, m.list_title)
                  for m in mails if m.recipients]
        q = evemail_send.MailQueue(
            auth, queued,
            on_progress=lambda *a: self._post_ui(on_progress, *a),
            on_done=lambda *a: self._post_ui(on_done, *a))
        q.start()
        return q

    # -- opening the window -------------------------------------------------
    def _intelflow_assign_episode(self, ep_id):
        """One capture by id, from this PC's list or the hub's; None if gone."""
        ep_id = str(ep_id or "")
        if not ep_id:
            return None
        store = getattr(self, "_intelflow_store", None)
        ep = store.get(ep_id) if store is not None else None
        if ep is None:
            hub_get = getattr(self, "_hub_get_episode", None)
            ep = hub_get(ep_id) if callable(hub_get) else None
        return ep

    def _intelflow_own_pilots(self):
        """``(names, character ids)`` of the user's logged-in characters."""
        names, ids = set(), set()
        accounts = list(getattr(self, "esi_accounts", None) or ())
        try:
            accounts.append(self._active_auth_for_intel())
            ids |= {int(i) for i in (self._own_character_ids() or ())}
        except Exception:
            pass
        for acct in accounts:
            name = getattr(acct, "character_name", None)
            cid = getattr(acct, "character_id", None)
            if name:
                names.add(str(name))
            if cid:
                ids.add(int(cid))
        return names, ids

    def _intelflow_assign_open(self):
        ep = self._intelflow_selected()
        if self._intelflow_ready(ep):
            self._intelflow_assign_show(ep)

    def _intelflow_assign_for(self, ep_id) -> bool:
        """Open Assign for one capture (the Fleet intel reports panel). False:
        the capture is not on this PC. When it is but there is nothing to
        open, ``_intelflow_assign_note`` says why."""
        self._intelflow_assign_note = ""
        ep = self._intelflow_assign_episode(ep_id)
        if ep is None:
            return False
        if self._intelflow_ready(ep):
            self._intelflow_assign_note = self._intelflow_assign_show(ep)
        else:
            self._intelflow_assign_note = "That capture is still being read, or failed."
        return True

    def _intelflow_episode_updated(self, ep_id):
        """Tk thread: a re-check or a name fix changed this capture's pilots.
        Its open Assign window and the Fleet intel reports follow."""
        ep_id = str(ep_id or "")
        win = (getattr(self, "_intelflow_assign", None) or {}).get(ep_id)
        if win is not None and win.exists():
            ep = self._intelflow_assign_episode(ep_id)
            if ep is not None:
                win.set_hostiles(hostiles_of(ep), unknown_of(ep), title=_title(ep))
        refresh = getattr(self, "_hub_schedule_intel_refresh", None)
        if callable(refresh):
            refresh()

    def _intelflow_assign_show(self, ep) -> str:
        """Open (or bring back) the Assign window of ``ep``; "" or why not."""
        from intel_assign_ui import AssignActions, AssignWindow
        if getattr(self, "_intelflow_assign", None) is None:
            self._intelflow_assign = {}
        hostiles, unknown = hostiles_of(ep), unknown_of(ep)
        win = self._intelflow_assign.get(ep.id)
        if win is not None and win.exists():
            win.set_hostiles(hostiles, unknown, title=_title(ep))
            win.show()
            return ""
        own_names, own_ids = self._intelflow_own_pilots()
        if not hostiles and not ia.without_pilots(unknown, own_names, own_ids):
            msg = ("Nobody to assign: everyone in that capture is friendly."
                   if any(p.name for p in ep.pilots)
                   else "Nobody to assign: no pilot name was read in that capture.")
            self._intelflow_set_status(msg, "#ff8c00")
            return msg
        members, pulled_at = self._intelflow_fleet_members()
        box = SimpleNamespace(pull=_FleetPull(members, pulled_at))   # this window's last pull
        actions = AssignActions(
            pull_fleet=lambda done: self._intelflow_refresh_fleet(box, done),
            evaluate=lambda choice, done: self._intelflow_evaluate(box, choice, done),
            doctrines=self._intelflow_doctrines,
            resolve_ids=self._intelflow_resolve_ids,
            send=self._intelflow_send,
            mail_ready=self._intelflow_mail_ready,
            authorize_mail=self._intelflow_authorize_mail,
            sender_name=lambda: getattr(self._intelflow_mail_auth(), "character_name", "")
            or "",
            copy=self._ovscan_copy)
        win = AssignWindow(self.root, title=_title(ep),
                           hostiles=hostiles, roster=[],
                           fleet_note="Reading the latest fleet pull…",
                           actions=actions, stamp=ep.eve_stamp(),
                           unknown=unknown, own_names=own_names, own_ids=own_ids,
                           doctrine_id=str(getattr(self._intelflow_doctrine(), "id", "") or ""))
        self._intelflow_assign[ep.id] = win
        if box.pull.members:
            win.evaluate()
        else:
            win.refresh_fleet()
        return ""
