"""FCTool-only "Assign…" window and EVE-mail wiring for Intel capture episodes.

Split out of ``intel_flow_wiring.py`` so FCPilot (which reuses
:class:`intel_flow_wiring.IntelFlowMixin`) never imports ``intel_assign``,
``intel_assign_ui``, ``evemail_send``, or ``fleet_stats``.

``FCToolGUI`` inherits :class:`IntelAssignMixin` ahead of
``overview_scan_wiring.OverviewScanMixin`` (which inherits
``intel_flow_wiring.IntelFlowMixin``), so the lifecycle hooks
(``_intelflow_init`` / ``_intelflow_start``) plug straight into the shared code.
Its base :class:`fleet_intel_list.FleetIntelMixin` hosts the Fleet Intel list,
whose rows open Assign.
"""
from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import hub_intel_reports as hir
import intel_assign as ia
import intel_episodes as ie
from app_log import exc_where
from fleet_intel_list import FleetIntelMixin

log = logging.getLogger(__name__)

_where = exc_where
TEMP_FIT_TAG = " (temporary)"     # suffix on a fit-map name taken from a live temp fit


_ACTIVE = object()                # "whatever doctrine the app uses now"
NO_ROSTER_HINT = "Press Refresh fleet, or type pilot names into a list's 'Also assign'."


def _no_roster_note(box) -> str:
    """Why this window has no fleet members at all."""
    why = box.error or ("EVE listed nobody in it" if box.read
                        else "the fleet was not read yet")
    return f"No fleet roster: {why}. {NO_ROSTER_HINT}"


def _target(p: ie.EpisodePilot) -> ia.Hostile:
    return ia.Hostile(p.name, p.char_id, p.ship, p.ship_type_id, p.group)


def hostiles_of(ep: ie.Episode) -> list[ia.Hostile]:
    """The episode's hostile side as ``intel_assign.Hostile``: no blues, and no
    pilots nobody checked (:func:`unknown_of`)."""
    return [_target(p) for p in ep.hostiles() if p.name and p.standing]


def unknown_of(ep: ie.Episode) -> list[ia.Hostile]:
    """The pilots not identified yet: no answer ("unknown") or never asked
    (""). A name that also stands in the list as a blue (the same pilot read
    twice) is that blue."""
    blue = {p.name.casefold() for p in ep.pilots if p.standing == "friendly"}
    return [_target(p) for p in ep.pilots
            if p.standing in ("unknown", "") and p.name
            and p.name.casefold() not in blue]


def blues_of(ep: ie.Episode) -> list[ia.Hostile]:
    return [_target(p) for p in ep.pilots if p.standing == "friendly" and p.name]


class _FleetPull:
    """One fleet pull, with the names read for it: a doctrine change evaluates
    the same pull again and must not ask EVE for anything twice."""

    def __init__(self, members=(), at=None):
        self.members = [m for m in (members or ()) if isinstance(m, dict)]
        self.at = at
        self.lock = threading.Lock()      # held by the worker that reads the names
        self.ids = frozenset(int(m.get("character_id") or 0) for m in self.members) - {0}
        self.names: dict[int, str] = {}   # what EVE did not name is asked again
        self.ship_names: dict[int, str] = {}


#: From this age on the Assign window says that the capture is old.
OLD_CAPTURE_S = 30 * 60


def _captured(ep: ie.Episode) -> tuple[str, float]:
    """``(clock time to show, when)`` the capture was taken: not when it came in,
    for one its scout sent late (his note gives the time in EVE time)."""
    try:
        at = float(ep.created or 0.0)
    except (TypeError, ValueError):
        at = 0.0
    old = hir.old_capture(ep.note, at)
    return (f"{old[0]} EVE time", old[1]) if old else (ep.stamp(), at)


def _old_note(ep: ie.Episode) -> str:
    clock, at = _captured(ep)
    now = time.time()
    if not now - at > OLD_CAPTURE_S:
        return ""
    return (hir.captured_text((clock, at), now)
            + ": old intel, the targets may be gone or in other ships.")


def _title(ep: ie.Episode) -> str:
    """The counts and the source in the words the Fleet Intel list uses."""
    shots = f"{ep.captures} shot" + ("" if ep.captures == 1 else "s")
    return "Assign - " + " · ".join(
        b for b in (_captured(ep)[0], hir.source_text(ep.source), hir.episode_counts_text(ep), shots) if b)


class IntelAssignMixin(FleetIntelMixin):
    """FCTool-only Assign window and EVE-mail mixin."""

    def _intelflow_init(self):
        super()._intelflow_init()
        self._intelflow_assign = {}
        self._intelflow_sent = {}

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

    def _intelflow_doctrine_candidates(self):
        """Tk thread: ``(the Fleet tab's doctrine, the MOTD composer's)``, None
        where there is none. The composer's counts only when the FC chose it."""
        motd = None
        if getattr(self, "_motd_doctrine_explicit", False):
            try:
                motd = self._motd_selected_doctrine()
            except Exception:
                motd = None
        active = self._intelflow_doctrine()
        tab = getattr(self, "_fleet_doctrine_var", None)
        if tab is not None and not tab.get() and active is motd:
            active = None                # _active_fleet_doctrine fell back to the MOTD's
        return active, motd

    def _intelflow_auto_doctrine(self, members):
        """Tk thread: the doctrine for a window whose FC picked none, judged by
        the ships flown: ``(doctrine, reason, misfit)``. ``misfit``: None, or
        ``(crew, hulls, choices)`` when it does not fit those ships. Never
        guesses another doctrine: ``choices`` are offered to the FC."""
        tab, motd = self._intelflow_doctrine_candidates()
        doctrine = tab if tab is not None else motd
        reason = ("from the Fleet tab" if tab is not None else
                  "from the MOTD" if motd is not None else "none picked on the Fleet tab")
        crew = self._intelflow_crew(members)
        store = getattr(self, "fittings", None)
        if not crew or store is None:
            return doctrine, reason, None
        try:
            import fleet_stats
            fits_by_hull = fleet_stats.index_fits(store.list_fits())

            def hulls_of(doc):
                return frozenset(fleet_stats.doctrine_fit_ids(doc, fits_by_hull))

            hulls = hulls_of(doctrine)
            if tab is not None and motd is not None and motd is not tab:
                theirs = hulls_of(motd)
                if ia.prefer_motd(crew, hulls, theirs):
                    doctrine, hulls = motd, theirs
                    reason = "from the MOTD, it fits the ships flown"
            if ia.fits_fleet(crew, hulls):
                return doctrine, reason, None
            choices = ia.fitting_doctrines(crew, hulls, (
                (str(d.id), str(d.name or ""), hulls_of(d))
                for d in store.list_doctrines()))
            return doctrine, reason, (crew, hulls, choices)
        except Exception as exc:
            log.warning("[intel] doctrine choice failed: %s", _where(exc))
            return doctrine, reason, None

    def _intelflow_crew(self, members):
        """``{hull type id: pilots}`` of a fleet pull, without pods, shuttles
        and the like. Bundled ship data only: nothing is asked of EVE."""
        group_of = getattr(getattr(self, "type_catalog", None), "group_of", None)
        crew: dict[int, int] = {}
        for m in members:
            hull = int(m.get("ship_type_id") or 0)
            if hull:
                crew[hull] = crew.get(hull, 0) + 1
        if callable(group_of):
            try:
                crew = {h: n for h, n in crew.items()
                        if group_of(h, offline=True) not in ia.NO_DOCTRINE_GROUPS}
            except Exception as exc:
                log.warning("[intel] ship group lookup failed: %s", _where(exc))
        return crew

    def _intelflow_doctrine_state(self):
        """Tk thread: changes whenever the doctrine of a window that follows the
        app can change: another pick on the Fleet tab or in the MOTD composer,
        an edited doctrine or fit, a temporary fit. Cheap, no disk and no EVE."""
        revision = getattr(getattr(self, "fittings", None), "revision", None)
        return (tuple(str(getattr(d, "id", "") or "")
                      for d in self._intelflow_doctrine_candidates()),
                revision() if callable(revision) else 0,
                getattr(getattr(self, "_temp_fits", None), "generation", 0))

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

    def _intelflow_roster(self, pull, done, doctrine=_ACTIVE, reason="", misfit=None):
        """One :class:`_FleetPull` under one doctrine -> roster on a worker
        (names need ESI, once per pull), then ``done(roster, note, cover)`` on
        the Tk thread. ``reason``, ``misfit``: why this doctrine, and the ships
        it does not fit (:meth:`_intelflow_auto_doctrine`)."""
        hulls = {int(m.get("ship_type_id") or 0) for m in pull.members}
        fit_map, doctrine, n_temp = self._intelflow_fit_map(hulls, doctrine)
        unflown = self._intelflow_unflown_kinds(doctrine, hulls)
        catalog = getattr(self, "type_catalog", None)

        def read_names():
            """The names this pull still lacks."""
            names, ship_names = dict(pull.names), dict(pull.ship_names)
            try:
                from esi_auth import ESIAuth
                from zkill_monitor import resolve_name
                if pull.ids - names.keys():
                    ESIAuth._prime_character_names(
                        [m for m in pull.members if m.get("character_id") not in names])
                for cid in pull.ids:
                    if cid not in names:
                        n = resolve_name(cid, "character")
                        if n and not str(n).isdecimal():   # an unresolved id comes back as its digits
                            names[cid] = n
            except Exception as exc:
                log.warning("[intel] fleet names failed: %s", _where(exc))
            for hull in hulls:
                if ship_names.get(hull):
                    continue
                nm = ""
                try:
                    nm = catalog.resolve_name(hull) if catalog is not None else ""
                except Exception:
                    nm = ""
                ship_names[hull] = nm or ""
            pull.names, pull.ship_names = names, ship_names

        def work():
            with pull.lock:
                read_names()
            pulled_at = pull.at
            nameless = len(pull.ids - pull.names.keys())
            roster = ia.roster_from_fleet(pull.members, pull.names, pull.ship_names, fit_map)
            warning, choices = "", ()
            if misfit is not None and roster:
                crew, doctrine_hulls, choices = misfit
                warning = ia.misfit_text(
                    crew, doctrine_hulls,
                    None if doctrine is None else doctrine.name or "(no name)",
                    pull.ship_names, choices=bool(choices))
            cover = ia.FitCover(str(getattr(doctrine, "id", "") or ""),
                                str(getattr(doctrine, "name", "") or ""),
                                ia.uncovered_hulls(roster, fit_map), unflown,
                                reason, warning, choices, pull.ids, nameless)
            with_kit = sum(1 for f in roster if f.kinds)
            doc = f"doctrine {doctrine.name}" if doctrine is not None else "no doctrine active"
            if n_temp:
                doc += f", incl. {n_temp} temporary fit{'s' if n_temp != 1 else ''}"
            when = (time.strftime(" at %H:%M", time.localtime(pulled_at))
                    if pulled_at else "")
            of = f" of {len(pull.ids)}" if nameless else ""
            note = (f"Fleet: {len(roster)}{of} pilots from the fleet ESI pull{when}; "
                    f"{with_kit} carry EWAR / tackle per their fit ({doc}).")
            if not roster:
                note = (f"EVE gave no name for any of the {len(pull.ids)} pilots in your "
                        "fleet yet. Press Refresh fleet in a few minutes, or type pilot "
                        "names into a list's 'Also assign'.")
            elif nameless:
                note += (f" EVE gave no name for {nameless}, who could be among the "
                         "targets: press Refresh fleet in a few minutes.")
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
        window. ``choice``: a doctrine id, "" for no doctrine, None for the
        automatic one. A deleted doctrine falls back to the automatic one; the
        ``cover`` handed to ``done`` says which doctrine was used, and why."""
        doctrine, reason, misfit = None, "your pick", None
        if choice:
            try:
                doctrine = self.fittings.get_doctrine(choice)
            except Exception as exc:
                log.warning("[intel] doctrine lookup failed: %s", _where(exc))
        if not box.pull.members and not box.read:
            box.pull = _FleetPull(*self._intelflow_fleet_members())
        if choice is None or (choice and doctrine is None):
            doctrine, reason, misfit = self._intelflow_auto_doctrine(box.pull.members)
        if not box.pull.members:
            done([], _no_roster_note(box), ia.FitCover(str(getattr(doctrine, "id", "") or ""),
                                                 str(getattr(doctrine, "name", "") or ""),
                                                 reason=reason))
            return
        self._intelflow_roster(box.pull, done, doctrine, reason, misfit)

    def _intelflow_refresh_fleet(self, box, done):
        """Pull the fleet into ``box``; ``done(error)`` on the Tk thread
        ("" = the pull worked and can be evaluated)."""
        auth = self._active_auth_for_intel()
        if auth is None:
            box.error = "no EVE character is logged in"
            done("No SSO character to pull the fleet with.")
            return

        def pulled(members):
            box.pull, box.error, box.read = _FleetPull(members, time.time()), "", True
            done("")

        def failed(why):
            box.error = why
            done(f"Fleet pull failed: {why}.")

        def work():
            try:
                members, status = auth.get_fleet_members_ex()
            except Exception as exc:
                log.warning("[intel] fleet pull failed: %s", _where(exc))
                members, status = None, 0
            if members is None:
                why = {403: "ESI refused: you are not the fleet boss",
                       404: "not in a fleet"}.get(status, f"ESI error {status}")
                self._post_ui(failed, why)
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

    def _intelflow_known_fleet(self, members):
        """Tk thread: ``(names, character ids)`` of the last fleet pull, with the
        names FCTool already has: nothing is asked of EVE."""
        ids = _FleetPull(members).ids
        try:
            from zkill_monitor import _name_cache
            names = {_name_cache.get(("character", i)) for i in ids}
        except Exception:
            names = set()
        return {n for n in names if n and not str(n).isdecimal()}, ids

    def _intelflow_episode_updated(self, ep_id):
        """Tk thread: a re-check or a name fix changed this capture's pilots.
        Its open Assign window, the status line and the Fleet Intel list follow."""
        ep_id = str(ep_id or "")
        record = (getattr(self, "_intelflow_sent", None) or {}).get(ep_id)
        ep = self._intelflow_assign_episode(ep_id) if record is not None else None
        if ep is not None:
            record.follow(ep.pilots)
            win = self._intelflow_assign.get(ep_id)
            if win is not None and win.exists():
                win.set_hostiles(hostiles_of(ep), unknown_of(ep), title=_title(ep),
                                 blue=blues_of(ep))
            self._intelflow_say_mailed_friends(ep, record)
        refresh = getattr(self, "_hub_schedule_intel_refresh", None)
        if callable(refresh):
            refresh()

    def _intelflow_say_mailed_friends(self, ep, record):
        """The status line says when somebody mailed as target is a friend after
        all: the Assign window can be closed by then."""
        own_names, own_ids = self._intelflow_own_pilots()
        names, ids = self._intelflow_known_fleet(self._intelflow_fleet_members()[0])
        blue = blues_of(ep)
        text = record.friends_text([b.name for b in blue], [b.char_id for b in blue],
                                   own_names | names, own_ids | ids)
        if text:
            self._intelflow_mailed_friends = (
                ". ".join(text.splitlines()) + f" (capture of {_captured(ep)[0]}).")
            self._intelflow_set_status(self._intelflow_mailed_friends, "#ff4444")

    def _intelflow_recheck_done(self, *args):
        """The re-check's own status line comes after the warning of
        :meth:`_intelflow_say_mailed_friends` and would hide it: say both."""
        self._intelflow_mailed_friends = ""
        super()._intelflow_recheck_done(*args)
        warning = self._intelflow_mailed_friends
        said = str(self._intelflow_status_base[0])
        if warning and warning not in said:
            self._intelflow_set_status(f"{warning} {said}".strip(), "#ff4444")

    def _intelflow_assign_show(self, ep) -> None:
        """Open (or bring back) the Assign window of ``ep``, or say why not."""
        from intel_assign_ui import AssignActions, AssignWindow
        if getattr(self, "_intelflow_assign", None) is None:
            self._intelflow_assign = {}
        if getattr(self, "_intelflow_sent", None) is None:
            self._intelflow_sent = {}
        hostiles, unknown, blue = hostiles_of(ep), unknown_of(ep), blues_of(ep)
        record = self._intelflow_sent.setdefault(ep.id, ia.SendRecord())
        record.follow(ep.pilots)
        win = self._intelflow_assign.get(ep.id)
        if win is not None and win.exists():
            win.set_hostiles(hostiles, unknown, title=_title(ep), blue=blue)
            win.show()
            return
        own_names, own_ids = self._intelflow_own_pilots()
        members, pulled_at = self._intelflow_fleet_members()
        fleet_names, fleet_ids = self._intelflow_known_fleet(members)
        if not ia.without_pilots(hostiles + unknown, own_names | fleet_names,
                                 own_ids | fleet_ids):
            msg = ("Nobody to assign: everyone in that capture is friendly or in your fleet."
                   if any(p.name for p in ep.pilots)
                   else "Nobody to assign: no pilot name was read in that capture.")
            mailed = record.friends_text([b.name for b in blue], [b.char_id for b in blue],
                                         own_names | fleet_names, own_ids | fleet_ids)
            self._intelflow_set_status(". ".join([msg.rstrip("."), *mailed.splitlines()])
                                       + ".", "#ff8c00")
            return
        def send(mails, on_progress, on_done):
            def done(*result):
                on_done(*result)     # EVE can have answered while a mail was on its way
                self._intelflow_say_mailed_friends(
                    self._intelflow_assign_episode(ep.id) or ep, record)
            return self._intelflow_send(mails, on_progress, done)

        own_store = getattr(self, "_intelflow_store", None)
        is_own = own_store is not None and own_store.get(ep.id) is not None
        share_fn = getattr(self, "_hub_share_intel_row", None)
        supports_share_fn = getattr(self, "_hub_supports_fc_intel_share", None)
        share_cb = (
            (lambda done, _eid=ep.id: self._hub_share_intel_row(
                ep=self._intelflow_assign_episode(_eid) or ep, on_done=done
            ))
            if is_own and callable(share_fn)
            else None
        )
        # this window's last pull; read = it asked EVE itself and got an answer
        box = SimpleNamespace(pull=_FleetPull(members, pulled_at), error="", read=False)
        actions = AssignActions(
            pull_fleet=lambda done: self._intelflow_refresh_fleet(box, done),
            evaluate=lambda choice, done: self._intelflow_evaluate(box, choice, done),
            doctrines=self._intelflow_doctrines,
            doctrine_state=self._intelflow_doctrine_state,
            resolve_ids=self._intelflow_resolve_ids,
            send=send,
            mail_ready=self._intelflow_mail_ready,
            authorize_mail=self._intelflow_authorize_mail,
            sender_name=lambda: getattr(self._intelflow_mail_auth(), "character_name", "")
            or "",
            copy=self._ovscan_copy,
            share=share_cb)
        show_share = bool(is_own and callable(supports_share_fn) and supports_share_fn())
        win = AssignWindow(self.root, title=_title(ep),
                           hostiles=hostiles, roster=[],
                           fleet_note="Reading the latest fleet pull…",
                           actions=actions,
                           stamp=_captured(ep)[0] if hir.old_capture(ep.note, 0.0)
                           else ep.eve_stamp(),
                           old_note=lambda: _old_note(
                               self._intelflow_assign_episode(ep.id) or ep),
                           unknown=unknown, blue=blue, own_names=own_names,
                           own_ids=own_ids, fleet_names=fleet_names,
                           fleet_ids=fleet_ids, record=record,
                           doctrine_id=str(getattr(self._intelflow_doctrine(), "id", "") or ""),
                           show_share=show_share)
        win._share_is_own = bool(is_own)
        self._intelflow_assign[ep.id] = win
        if box.pull.members:
            win.evaluate()
        else:
            win.refresh_fleet()
