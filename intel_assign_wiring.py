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

import intel_assign as ia
import intel_episodes as ie
from app_log import exc_where

log = logging.getLogger(__name__)

_where = exc_where
TEMP_FIT_TAG = " (temporary)"     # suffix on a fit-map name taken from a live temp fit


def hostiles_of(ep: ie.Episode) -> list[ia.Hostile]:
    """The episode's hostile side as ``intel_assign.Hostile`` (blues out)."""
    return [ia.Hostile(p.name, p.char_id, p.ship, p.ship_type_id, p.group)
            for p in ep.hostiles() if p.name]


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

    def _intelflow_fit_map(self, hull_ids):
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
        read."""
        out = {}
        n_temp = 0
        store = getattr(self, "fittings", None)
        if store is None:
            return out, None, n_temp
        try:
            import fleet_stats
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

    def _intelflow_roster(self, members, done, pulled_at=None):
        """Members -> roster on a worker (names need ESI), then
        ``done(roster, note)`` on the Tk thread."""
        hulls = {int(m.get("ship_type_id") or 0) for m in members if isinstance(m, dict)}
        fit_map, doctrine, n_temp = self._intelflow_fit_map(hulls)
        catalog = getattr(self, "type_catalog", None)

        def work():
            names = {}
            try:
                from esi_auth import ESIAuth
                from zkill_monitor import resolve_name
                ESIAuth._prime_character_names(members)
                for m in members:
                    cid = int(m.get("character_id") or 0)
                    if cid:
                        n = resolve_name(cid, "character")
                        if n and not str(n).isdecimal():   # an unresolved id comes back as its digits
                            names[cid] = n
            except Exception as exc:
                log.warning("[intel] fleet names failed: %s", _where(exc))
            ship_names = {}
            for hull in hulls:
                nm = ""
                try:
                    nm = catalog.resolve_name(hull) if catalog is not None else ""
                except Exception:
                    nm = ""
                ship_names[hull] = nm or ""
            roster = ia.roster_from_fleet(members, names, ship_names, fit_map)
            with_kit = sum(1 for f in roster if f.kinds)
            doc = f"doctrine {doctrine.name}" if doctrine is not None else "no doctrine active"
            if n_temp:
                doc += f", incl. {n_temp} temporary fit{'s' if n_temp != 1 else ''}"
            when = (time.strftime(" at %H:%M", time.localtime(pulled_at))
                    if pulled_at else "")
            note = (f"Fleet: {len(roster)} pilots from the fleet ESI pull{when}; "
                    f"{with_kit} carry EWAR / tackle per their fit ({doc}).")
            if not roster:
                note = ("No fleet roster: you must be fleet boss for ESI to list "
                        "members. Press Refresh fleet, or type pilot names into "
                        "a list's 'Also assign'.")
            self._post_ui(done, roster, note)

        threading.Thread(target=work, daemon=True, name="intel-roster").start()

    def _intelflow_refresh_fleet(self, done):
        auth = self._active_auth_for_intel()
        if auth is None:
            done(None, "No SSO character to pull the fleet with.")
            return

        def work():
            try:
                members, status = auth.get_fleet_members_ex()
            except Exception as exc:
                log.warning("[intel] fleet pull failed: %s", _where(exc))
                members, status = None, 0
            if members is None:
                why = {403: "ESI refused: you are not the fleet boss",
                       404: "not in a fleet"}.get(status, f"ESI error {status}")
                self._post_ui(done, None, f"Fleet pull failed: {why}.")
                return
            self._post_ui(self._intelflow_roster, members, done, time.time())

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

    def _intelflow_assign_open(self):
        from intel_assign_ui import AssignActions, AssignWindow
        ep = self._intelflow_selected()
        if not self._intelflow_ready(ep):
            return
        if getattr(self, "_intelflow_assign", None) is None:
            self._intelflow_assign = {}
        win = self._intelflow_assign.get(ep.id)
        if win is not None and win.exists():
            win.show()
            return
        hostiles = hostiles_of(ep)
        unk_count = sum(1 for p in ep.pilots if p.standing == "unknown")
        if not hostiles:
            msg = (
                f"No confirmed hostiles to assign ({unk_count} pilot{'s' if unk_count != 1 else ''} skipped: EVE did not say who they are)."
                if unk_count
                else "No hostiles in that capture."
            )
            self._intelflow_set_status(msg, "#ff8c00")
            return
        actions = AssignActions(
            refresh_fleet=self._intelflow_refresh_fleet,
            resolve_ids=self._intelflow_resolve_ids,
            send=self._intelflow_send,
            mail_ready=self._intelflow_mail_ready,
            authorize_mail=self._intelflow_authorize_mail,
            sender_name=lambda: getattr(self._intelflow_mail_auth(), "character_name", "")
            or "",
            copy=self._ovscan_copy)
        members, pulled_at = self._intelflow_fleet_members()
        win = AssignWindow(self.root, title=f"Assign - {ep.summary()}",
                           hostiles=hostiles, roster=[],
                           fleet_note="Reading the latest fleet pull…",
                           actions=actions, stamp=ep.eve_stamp(),
                           unknown_count=unk_count)
        self._intelflow_assign[ep.id] = win
        if members:
            self._intelflow_roster(members, win.set_roster, pulled_at)
        else:
            win.refresh_fleet()
