"""Intel capture flow - the app's side: "Intel" chat command -> capture popup
-> OCR episode in the Intel tab.

``FCToolGUI`` inherits :class:`IntelFlowMixin` (through
``overview_scan_wiring.OverviewScanMixin``, which calls the three lifecycle
hooks ``_intelflow_init`` / ``_intelflow_start`` / ``_intelflow_shutdown``).
FCTool adds its "Assign…" window and EVE-mail wiring via
``intel_assign_wiring.IntelAssignMixin``; FCPilot inherits only this module
and does not ship Assign or mail code.
This module never imports the main module.

Flow
----
1. INPUT. One of the owner's characters types ``intel`` (whole line,
   case-insensitive; ``config["overview_scan"]["intel_keyword"]``) in ANY
   open chat channel: Local, Fleet, Corp, a private channel. A dedicated
   chat tail (its own ``ChatMonitor`` over every channel, its own thread)
   sees the line; the popup (``intel_capture_popup``) opens next to the
   overview area. Pick area (once) / Capture (once per overview page) /
   Done.
2. PROCESSING. Done hands the screenshots to a worker: OCR each, merge the
   pilots across captures (``overview_scan.ScanSession``), check the names
   with ESI (hostile / blue / unknown, and the character ids the mail links
   need), then rescue misread / cut-off names whose corp or alliance ticker
   confirms one real character (``intel_name_rescue``, :func:`rescue_names`).
   The result is an EPISODE in the Intel tab's capture list
   (``intel_episodes``), newest first, kept across restarts.

Compliance: nothing is read from the screen unless a person typed the
command and pressed Capture. The popup's preview only displays the area.

What it needs from its host (beyond ``overview_scan_wiring``'s list)
---------------------------------------------------------------------
``esi_accounts`` / ``esi_auth``  the SSO characters (own-character gate)
``_range_check_clients(key)``    optional: live EVE client windows (the gate's
                                 second source, and where to put the popup)
"""
from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from collections import Counter
from dataclasses import replace

import intel_episodes as ie
import intel_name_rescue as inr
import overview_scan as ovs
from app_log import exc_where
from ui_theme import FG_ORANGE, FG_RED

log = logging.getLogger(__name__)

#: Seconds between two popups for the same character (a double-sent line).
COOLDOWN_S = 3.0
CMD_POLL_S = 1.0
_PIN_MAX_IDLE_S = 12 * 3600
#: The drawer header's lead while the capture list is save-blocked
#: (``EpisodeStore.save_blocked``): shown ahead of every status this session.
#: SHORT on purpose -- at the 1000x700 minimum the header has ~317 px, and a
#: long lead left every capture result readable only in the tooltip (even
#: "Not saving (see log)" cut "12 hostile(s) read in 0.8s." by ~33 px there).
SAVE_BLOCKED_STATUS = "Not saving"
#: The lead's explanation: always the first line of the header's tooltip while
#: blocked (the block can come from an unreadable file, a failed backup or a
#: file made by a newer FCTool -- the log names which).
SAVE_BLOCKED_TIP = ("Captures won't be saved this session. Your saved capture "
                    "list couldn't be loaded safely and has been left "
                    "untouched — see fctool.log.")
SAVE_BLOCKED_FG = FG_ORANGE        # the warning colour; an error keeps FG_RED


# ``Type@file:line`` (base name only): logged instead of the message, which
# can carry pilot names. The feature's one helper (also overview_scan_wiring's).
_where = exc_where


def elide(text: str, avail: int, measure) -> str:
    """``text`` cut to fit ``avail`` px with a trailing "…" (``measure(s)`` ->
    px). Unchanged when it fits or when ``avail`` is not known yet (<= 1)."""
    text = str(text or "")
    if avail <= 1 or measure(text) <= avail:
        return text
    lo, hi = 0, len(text)          # largest n whose prefix + "…" fits
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if measure(text[:mid].rstrip() + "…") <= avail:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "…"


#: Seconds after a capture is listed at which its open names (EVE did not
#: answer) are checked again on their own; after the last one only the button.
RECHECK_AT_S = (15, 60, 180)
_NO_ANSWER_NOTE = re.compile(r"(ESI|EVE) did not answer for \d+ pilots?")
#: ``Episode.note`` parts of a first pass that checked no name at all.
CHECK_FAILED_NOTE = "ESI check failed"
NO_SSO_NOTE = "no SSO character: names not checked"


def is_open(pilot: ie.EpisodePilot) -> bool:
    """No answer from EVE yet: "unknown" (asked, no answer) or "" (never
    checked). A row without a name has nothing to check."""
    return bool(pilot.name) and pilot.standing in ("unknown", "")


def lookup_note(note: str, pilots) -> str:
    """``Episode.note`` with the part about the name check made true for
    ``pilots`` as they are now: "did not answer for N pilots" counts the
    "unknown" ones and is gone at 0; a "nothing was checked" part stays while
    never-checked names are left, then becomes that count. The other parts
    stay; none is added."""
    unknown = sum(1 for p in pilots if p.standing == "unknown")
    unchecked = any(is_open(p) and p.standing == "" for p in pilots)
    parts, counted = [], False
    for part in str(note or "").split(", "):
        m = _NO_ANSWER_NOTE.fullmatch(part.strip())
        if m or (part in (CHECK_FAILED_NOTE, NO_SSO_NOTE) and not unchecked):
            if not unknown or counted:
                continue
            counted = True
            part = (f"{m[1] if m else 'EVE'} did not answer for {unknown} "
                    f"pilot{'s' if unknown != 1 else ''}")
        parts.append(part)
    return ", ".join(parts)


def _lookup_name(pilot: ie.EpisodePilot, in_hub: bool) -> str | None:
    """The name to ask EVE for. A hub capture's names are asked as they came.
    In a local capture an "unknown" "Name..." was read at the cell's edge and
    the first pass asked for it without the dots, so this does too. A never
    checked "Name..." was cut off in the overview itself: the first pass does
    not ask for those (the piece can be another pilot's whole name), so None,
    which :func:`apply_lookup` takes as "unresolved"."""
    name = pilot.name
    if in_hub or not name.endswith(("...", "…")):
        return name
    if pilot.standing == "":
        return None
    return re.sub(r"(\.\.\.|…)$", "", name)


def apply_lookup(ep: ie.Episode, asked, res, in_hub: bool) -> bool:
    """Put a re-check's result on the pilots that are STILL open
    (:func:`is_open`); True when any of them changed. ``asked``: ``[(pilot,
    his name then, the name asked)]``; ``res``: ``resolve_names``' tuple. A
    pilot fixed or resolved meanwhile, or no longer in the episode, is left
    alone.

    Results map as in the first pass. A suspect one-word match (D4) keeps the
    read name and no character id in a local capture; a hub capture takes both
    (its first pass ignores the flag) but stays marked uncertain. A name the
    user typed is trusted either way."""
    buckets, canonical, ids, suspect = res[:4]
    live = {id(p) for p in ep.pilots}
    changed = False
    for p, was, name in asked:
        if id(p) not in live or not is_open(p) or p.name != was:
            continue
        before = (p.name, p.char_id, p.standing, p.uncertain)
        bucket = buckets.get(name, "unresolved")
        doubted = name in suspect and not getattr(p, "user_named", False)
        if bucket != "unresolved" and not (doubted and not in_hub):
            p.name = canonical.get(name, p.name)
            p.char_id = int(ids.get(name, 0) or 0) or p.char_id
        if bucket in ("unknown", "unresolved"):
            p.standing, p.uncertain = bucket, True
        else:
            p.standing = "friendly" if bucket in ovs.FRIENDLY_BUCKETS else "hostile"
            # two rows of one name in one capture: one of them is a misread
            twin = not in_hub and any(
                q is not p and q.name.casefold() == p.name.casefold() for q in ep.pilots)
            p.uncertain = doubted or twin
        changed |= before != (p.name, p.char_id, p.standing, p.uncertain)
    return changed


def _visible_rows(tree) -> list[str]:
    """The tree's displayed row ids, top to bottom (closed captures: only
    their own row)."""
    out = []
    for iid in tree.get_children(""):
        out.append(iid)
        if tree.item(iid, "open"):
            out.extend(tree.get_children(iid))
    return out


def _row_ep(ep_id: str) -> str:
    """A capture id inside a ``p:`` / ``u:`` row id, whose parts ":" divides:
    a hub capture's id is whatever its sender chose."""
    return ep_id.replace("%", "%25").replace(":", "%3A")


def _ep_of_row(part: str) -> str:
    return part.replace("%3A", ":").replace("%25", "%")


def _row_key(iid: str) -> str:
    """A row id without the pilot's name, which a re-check can respell."""
    return ":".join(iid.split(":", 3)[:3]) if iid.startswith("p:") else iid


#: ``config["overview_scan"]["save_captures"]``: the debug-save folder under
#: ``app_dir()`` and how many episode folders it keeps (newest by mtime).
DEBUG_DIR = "ocr_debug"
DEBUG_KEEP = 10


def save_debug_captures(root: str, ep_id: str, captures: list, reads: list) -> None:
    """Write each capture as ``<root>/ocr_debug/<ep_id>/<n>.png`` (1-based)
    with its OCR lines as ``<n>.json`` (``[{"box": [x0, y0, x1, y1], "text",
    "conf"}, ...]``; ``null`` for a capture never read -- ``reads`` shorter
    than ``captures``, or a ``None`` entry -- after a failed read), then keep
    only the :data:`DEBUG_KEEP` newest episode folders (this one always among
    them). ``ep_id`` must be 1-64 of ``[0-9A-Za-z_-]`` (``ValueError``
    otherwise, before anything is written). Worker thread; raises on failure
    (the caller logs). Local-only pilot data, opt-in, no UI."""
    import json
    import shutil

    import numpy as np
    from PIL import Image

    ep_id = str(ep_id)
    if not re.fullmatch(r"[0-9A-Za-z_-]{1,64}", ep_id):
        raise ValueError("bad episode id")
    base = os.path.join(root, DEBUG_DIR)
    folder = os.path.join(base, ep_id)
    os.makedirs(folder, exist_ok=True)
    for n, rgb in enumerate(captures, 1):
        lines = reads[n - 1] if n <= len(reads) else None
        Image.fromarray(np.ascontiguousarray(rgb, dtype=np.uint8)).save(
            os.path.join(folder, f"{n}.png"), compress_level=1)   # speed > size
        rows = None if lines is None else [
            {"box": [float(ln.x0), float(ln.y0), float(ln.x1), float(ln.y1)],
             "text": str(ln.text), "conf": float(ln.conf)} for ln in lines]
        with open(os.path.join(folder, f"{n}.json"), "w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False, indent=1)
    others = []
    with os.scandir(base) as it:
        for entry in it:
            if entry.name != ep_id and entry.is_dir(follow_symlinks=False):
                others.append((entry.stat(follow_symlinks=False).st_mtime, entry.path))
    others.sort(reverse=True)                     # newest first
    for _mtime, path in others[DEBUG_KEEP - 1:]:
        shutil.rmtree(path, ignore_errors=True)


def _debug_save(ep_id: str, captures: list, reads: list) -> None:
    """The worker's opt-in debug save, run AFTER the episode result is posted
    (success or failure) so it never delays it. Never raises: logs
    ``[intel] debug save failed: <where>`` (no message -- it can name paths)."""
    try:
        from app_path import app_dir
        save_debug_captures(app_dir(), ep_id, captures, reads)
    except Exception as exc:
        log.warning("[intel] debug save failed: %s", _where(exc))


def episode_pilots(session: ovs.ScanSession, ids: dict) -> list[ie.EpisodePilot]:
    """The worker's merged session -> stored pilots (priority order). A pilot
    the name rescue renamed carries his OWN id (``Pilot.char_id``; 0 for a D5
    guess), never one looked up by name: a same-named row in another hull (an
    unfolded D2 duplicate read) must not pick it up."""
    folded = {k.casefold(): v for k, v in (ids or {}).items()}
    out = []
    for p in session.table(include_friendly=True):
        char_id = p.char_id if p.rescued else folded.get(p.name.casefold(), 0)
        out.append(ie.EpisodePilot(
            name=p.display_name if p.name_truncated else p.name,
            ship=p.ship.name, ship_type_id=p.ship.type_id, group=p.ship.group,
            char_id=int(char_id or 0),
            standing=p.standing, distance=p.distance, uncertain=p.uncertain,
            previous_ships=list(p.previous_ships)))
    return out


#: The episode rescue's ESI search budget (``intel_name_rescue.rescue``).
RESCUE_MAX_SEARCHES = 25


def context_alliances(session: ovs.ScanSession, ids_full: dict,
                      affs: dict) -> Counter:
    """D5's vouchers: alliance id -> resolved, NON-suspect, HOSTILE pilots
    in it. A friendly (or the FC's own) alliance never counts: D5 could
    otherwise rename a hostile onto a friendly variant and hide him."""
    folded = {str(k).casefold(): v for k, v in (ids_full or {}).items()}
    out: Counter = Counter()
    for p in session.pilots:
        if p.standing != "hostile" or p.esi_suspect:
            continue
        cid = folded.get((p.name or "").casefold())
        aff = (affs or {}).get(cid) if cid else None
        alliance_id = aff.get("alliance_id") if isinstance(aff, dict) else None
        if type(alliance_id) is int and alliance_id > 0:
            out[alliance_id] += 1
    return out


def rescue_names(session: ovs.ScanSession, snap: dict, ids_full: dict,
                 affs: dict, status) -> int:
    """The episode worker's ticker rescue (``intel_name_rescue``), run after
    the ESI check SUCCEEDED (its D4 flags are known). ``ids_full``: canonical
    name -> char_id of every name ESI resolved, suspects INCLUDED; ``affs``:
    char_id -> affiliation for those. ``status(text)`` posts the drawer's
    status line. Applies the rescues to ``session`` (each rescued pilot
    carries his own ``Pilot.char_id`` into ``episode_pilots``; 0 for a D5
    guess) and returns how many applied. Never raises: a failure logs ONE
    warning (``Type@file:line``, never a name) and rescues nothing."""
    try:
        if not inr.worth_rescuing(session.pilots):
            return 0
        from standings_cache import is_friendly
        from overview_scan_wiring import EsiRescueAdapter
        n = sum(1 for p in session.pilots if inr.worth_rescuing([p]))
        status(f"Checking {n} name(s) by ticker…")
        rescues = inr.rescue(session.pilots, EsiRescueAdapter(snap["auth"]),
                             affs, context_alliances(session, ids_full, affs),
                             max_searches=RESCUE_MAX_SEARCHES, resolved_ids=ids_full)
        buckets = {r.new_name: "friendly" if is_friendly(
            r.char_id, r.corp_id or None, r.alliance_id, snap["friendly_ids"],
            snap["own_ids"]) else "enemies" for r in rescues}
        return session.apply_rescues(rescues, buckets) if rescues else 0
    except Exception as exc:
        log.warning("[intel] name rescue failed: %s", _where(exc))
        return 0


class IntelFlowMixin:
    """See the module docstring."""

    #: The capture list's heading, and whether its header carries the two
    #: capture buttons. FCPilot hosts the list as a drawer inside its own
    #: capture section, which has the buttons.
    _INTELFLOW_TITLE = "Overview Scan"
    _INTELFLOW_HEAD_BUTTONS = True

    def _intelflow_can_recheck(self) -> bool:
        """Whether the row menu offers "Check names again" (FCPilot: only
        while its name check is switched on)."""
        return True

    # -- lifecycle ------------------------------------------------------------
    def _intelflow_init(self):
        from app_path import app_dir
        self._intelflow_store = ie.EpisodeStore(os.path.join(app_dir(), ie.FILE_NAME))
        self._intelflow_popup = None
        self._intelflow_tree = None
        self._intelflow_status_lbl = None
        self._intelflow_status_text = ""
        self._intelflow_status_base = ("", "#888899")
        self._intelflow_status_blocked = False
        self._intelflow_bad_eps = set()       # episode ids whose row failed (logged once)
        self._intelflow_jobs = 0
        self._intelflow_recheck_busy = set()    # episode ids being looked up
        self._intelflow_recheck_after = {}      # episode id -> its pending after-id
        self._intelflow_first_checks = set()    # ids whose first lookup waits or runs
        self._intelflow_first_done = set()      # ids that had one this session
        self._intelflow_quiet = set()           # ids whose answers are not announced
        self._intelflow_closed = False
        self._intelflow_lost_sel = False        # the selected row went away by itself
        self._intelflow_sel_gone = False
        self._intelcmd_stop = threading.Event()
        self._intelcmd_thread = None
        self._intelcmd_monitor = None
        self._intelcmd_last = {}
        self._intelcmd_stale_warned = False

    def _intelflow_ensure_state(self):
        """Idempotent: run ``_intelflow_init`` unless it already ran. The tab
        builder calls it, so the panel never depends on ``__init__`` order (a
        host built without the full ``__init__`` sequence still gets a store)."""
        if getattr(self, "_intelflow_store", None) is None:
            self._intelflow_init()

    def _intelflow_start(self):
        """Once the UI exists (and the config is loaded: ``_intelflow_init``
        runs before it is): start the all-channel chat tail."""
        self._intelflow_closed = False
        if self._intelcmd_thread is not None and self._intelcmd_thread.is_alive():
            return
        self._intelcmd_stop.clear()
        self._intelcmd_thread = threading.Thread(
            target=self._intelcmd_loop, args=(self._intelcmd_stop,),
            daemon=True, name="intel-command-tail")
        self._intelcmd_thread.start()

    def _intelflow_shutdown(self):
        self._intelflow_closed = True       # a lookup still running is dropped
        for ep_id in list(self._intelflow_recheck_after):
            self._intelflow_recheck_cancel(ep_id)
        self._intelcmd_stop.set()
        mon = self._intelcmd_monitor
        if mon is not None:
            try:
                mon.flush_state()
            except Exception:
                pass

    # -- 1. the chat command ----------------------------------------------------
    def _intelcmd_keyword(self) -> str:
        cfg = self._ovscan_cfg()
        if not cfg.get("intel_command"):
            return ""
        return str(cfg.get("intel_keyword") or "").strip()

    def _intelcmd_loop(self, stop: threading.Event):
        """Daemon thread: poll the all-channel tail. Rebuilt when the logs
        folder setting changes; dropped while the command is switched off (so
        re-enabling does not replay the lines in between: the tail restarts at
        the end of each log, and stale lines are refused anyway)."""
        from chat_monitor import ChatMonitor
        from app_path import app_dir
        built_for = None
        while not stop.is_set():
            try:
                logs = self.config.get("eve_logs_path", "") or ""
                if not self._intelcmd_keyword() or not logs or not os.path.isdir(logs):
                    self._intelcmd_monitor, built_for = None, None
                elif built_for != logs:
                    mon = ChatMonitor(
                        logs_path=logs, poll_interval=CMD_POLL_S,
                        listener_filter=None,
                        state_path=os.path.join(app_dir(), "chat_monitor_state_cmd.json"),
                        pin_max_idle_s=_PIN_MAX_IDLE_S)
                    mon.on_message(self._intelcmd_observe)
                    self._intelcmd_monitor, built_for = mon, logs
                mon = self._intelcmd_monitor
                if mon is not None:
                    mon.poll()
            except Exception as exc:
                log.warning("[intel] command tail pass failed: %s", _where(exc))
            stop.wait(CMD_POLL_S)
        mon = self._intelcmd_monitor
        if mon is not None:
            try:
                mon.flush_state()
            except Exception:
                pass

    def _intelcmd_own(self, sender: str):
        """``(is_own, client_rect_or_None)``. Own = one of the SSO characters,
        or a live EVE client window of that name."""
        key = " ".join(str(sender or "").split()).casefold()
        if not key:
            return False, None
        rect, own = None, False
        clients = getattr(self, "_range_check_clients", None)
        if callable(clients):
            try:
                for c in clients(key) or ():
                    if str(getattr(c, "key", "")).casefold() == key:
                        own = True
                        r = tuple(getattr(c, "rect", ()) or ())
                        if not getattr(c, "is_iconic", False) and len(r) == 4:
                            # ClientWindow.rect is (left, top, right, bottom).
                            rect = (r[0], r[1], r[2] - r[0], r[3] - r[1])
                        break
            except Exception:
                pass
        if not own:
            accounts = list(getattr(self, "esi_accounts", None) or [])
            primary = getattr(self, "esi_auth", None)
            if primary is not None:
                accounts.append(primary)
            for acct in accounts:
                name = getattr(acct, "character_name", None)
                if name and " ".join(str(name).split()).casefold() == key:
                    own = True
                    break
        return own, rect

    def _intelcmd_observe(self, msg):
        """Chat-tail hook (tail thread, no Tk). Gates, cheapest first: enabled
        + whole-line keyword -> fresh line -> own character -> cooldown."""
        try:
            keyword = self._intelcmd_keyword()
            if not keyword:
                return
            import help_command
            if not help_command.matches(getattr(msg, "message", "") or "", keyword):
                return
            import form_command
            ts = getattr(msg, "timestamp", None)
            if not form_command.is_fresh(ts):
                if not self._intelcmd_stale_warned:
                    self._intelcmd_stale_warned = True
                    log.warning("[intel] %s", form_command.stale_note(
                        form_command.message_age_s(ts)))
                return
            sender = getattr(msg, "sender", "") or ""
            own, rect = self._intelcmd_own(sender)
            if not own:
                return
            now = time.monotonic()
            key = sender.casefold()
            if now - self._intelcmd_last.get(key, -1e9) < COOLDOWN_S:
                return
            self._intelcmd_last[key] = now
            channel = getattr(msg, "channel", "") or ""
            self._post_ui(self._intelflow_open_popup, sender, rect, channel)
        except Exception as exc:
            log.warning("[intel] command hook failed: %s", _where(exc))

    # -- the capture popup --------------------------------------------------------
    def _intelflow_region(self):
        from screen_capture import clamp_region, virtual_screen
        return clamp_region(self._ovscan_cfg().get("region"), virtual_screen())

    def _intelflow_pick(self, done):
        from overview_scan_ui import RegionPicker
        from screen_capture import virtual_screen

        def picked(box):
            if box is not None:
                self._ovscan_cfg()["region"] = list(box)
                self._save_config()
            done(box)

        RegionPicker(self.root, virtual_screen(), picked)

    @staticmethod
    def _intelflow_grab(region):
        from screen_capture import CaptureError, grab, to_rgb
        try:
            return to_rgb(*grab(*region))
        except CaptureError:
            raise
        except Exception as exc:
            log.warning("[intel] capture failed: %s", _where(exc))
            raise RuntimeError("Screen capture failed (see fctool.log).") from exc

    def _intelflow_work_area(self, sender="", rect=None):
        """Work-area EDGES of the monitor the popup should open on: the one
        holding the sender's client; else the one that character is pinned to
        (monitor pinning); else the one FCTool's own window is on; else None
        (the popup then centres on the virtual screen)."""
        from ui_helpers import _monitor_work_rect
        try:
            if rect and rect[2] > 0 and rect[3] > 0:
                work = _monitor_work_rect(rect[0] + rect[2] // 2,
                                          rect[1] + rect[3] // 2)
                if work:
                    return work
            key = " ".join(str(sender or "").split()).casefold()
            if key:
                import monitor_pin
                cfg = self._preview_cfg()
                device = monitor_pin.resolve_assignment(
                    key, cfg.get("monitor_assignments", {}),
                    cfg.get("monitor_pin_default", ""))
                if device:
                    for mon in monitor_pin.list_monitors():
                        if mon.device == device:
                            return tuple(mon.work)
            root = self.root
            return _monitor_work_rect(root.winfo_rootx() + root.winfo_width() // 2,
                                      root.winfo_rooty() + root.winfo_height() // 2)
        except Exception as exc:
            log.warning("[intel] work-area lookup failed: %s", _where(exc))
            return None

    def _intelflow_open_popup(self, sender="", rect=None, channel=""):
        """Tk thread. One popup at a time: a repeat "Intel" lifts it."""
        from intel_capture_popup import IntelCapturePopup
        from screen_capture import virtual_screen
        popup = self._intelflow_popup
        if popup is not None and popup.exists():
            popup.bring_to_front(rect)
            return
        where = " in ".join(x for x in (sender, channel) if x)
        title = "Quick Capture" + (f" - {sender}" if sender else "")

        def closed():
            self._intelflow_popup = None

        try:
            self._intelflow_popup = IntelCapturePopup(
                self.root, title=title, get_region=self._intelflow_region,
                pick_region=self._intelflow_pick, grab=self._intelflow_grab,
                on_done=lambda caps: self._intelflow_process(caps, where or "manual"),
                on_close=closed, screen=virtual_screen(), anchor=rect,
                work_area=self._intelflow_work_area(sender, rect))
        except Exception as exc:
            log.warning("[intel] popup failed: %s", _where(exc))

    # -- 2. processing ------------------------------------------------------------
    def _intelflow_process(self, captures, source):
        """Done pressed: an episode row now, OCR + ESI on a worker."""
        ep = self._intelflow_store.add(ie.new_episode(source, len(captures)))
        self._intelflow_toggle_body(expand=True)
        self._intelflow_render(select=ep.id)
        self._intelflow_jobs += 1
        try:
            cfg = self._ovscan_cfg()
            auth = self._active_auth_for_intel() if cfg.get("resolve_esi") else None
            snap = dict(
                ships=self._ovscan_ship_index(), auth=auth,
                friendly_ids=set(getattr(self._standings_cache, "friendly_ids", ())
                                 or ()),
                own_ids=set(self._own_character_ids() or ()),
                want_esi=bool(cfg.get("resolve_esi")),
                save_captures=bool(cfg.get("save_captures")))
        except Exception as exc:   # never leave the episode "reading..." forever
            log.warning("[intel] capture setup failed: %s", _where(exc))
            self._intelflow_finished(ep.id, None, [], "reading failed", 0.0)
            return
        self._intelflow_set_status(f"Reading {len(captures)} capture(s)…")
        threading.Thread(target=self._intelflow_worker, args=(ep.id, captures, snap),
                         daemon=True, name="intel-episode").start()

    def _intelflow_worker(self, ep_id, captures, snap):
        """Daemon thread. Touches no ``self`` state except ``_post_ui``."""
        from standings_cache import is_friendly
        from overview_scan_wiring import resolve_names
        t0 = time.monotonic()
        session = ovs.ScanSession()
        notes = []
        reads = []                  # each capture's OCR lines ([] = blank)
        try:
            import overview_ocr
            from screen_capture import looks_blank
            engine = overview_ocr.shared_engine()
            blank = 0
            for rgb in captures:
                if looks_blank(rgb):
                    blank += 1
                    reads.append([])
                    continue
                lines = engine.read(rgb)
                reads.append(list(lines))   # a copy: the parser can't change it
                session.add(ovs.parse_overview(lines, snap["ships"]))
            if blank:
                notes.append(f"{blank} blank capture(s) skipped")
            empty = session.mode_counts.get("empty", 0)   # not blank, no text
            if empty:
                notes.append(f"{empty} unreadable capture(s)")
            if session.ignored_total:       # disclosed, never dropped quietly
                notes.append(f"{session.ignored_total} non-pilot row(s) skipped")
            guessed = session.mode_counts.get("content", 0)
            read = session.scans - empty    # captures that had rows to judge
            if guessed:      # every capture counts, not just the last one
                notes.append("the capture had no header: columns guessed"
                             if read == 1 else
                             f"{guessed} of {read} captures had no header: "
                             "columns guessed")
        except Exception as exc:
            from overview_ocr import OcrUnavailable
            msg = str(exc) if isinstance(exc, OcrUnavailable) else "reading failed"
            if not isinstance(exc, OcrUnavailable):
                log.warning("[intel] OCR failed: %s", _where(exc))
            self._post_ui(self._intelflow_finished, ep_id, None, [], msg, 0.0)
            if snap.get("save_captures"):   # keep the capture that broke the read
                _debug_save(ep_id, captures, reads)
            return
        try:      # one bad pilot must never leave the episode "reading..."
            ids = {}
            checked = None      # (ids_full, affs) once the ESI check succeeded
            # Geometry-clipped names go too (D3): ESI decides complete or cut.
            names = [p.name for p in session.pilots
                     if p.name and not p.name_truncated]
            if snap["want_esi"] and names:
                if snap["auth"] is None:
                    notes.append(NO_SSO_NOTE)
                else:
                    try:
                        buckets, canonical, ids, suspect, affs = resolve_names(
                            names, snap["auth"], snap["friendly_ids"],
                            snap["own_ids"], is_friendly)
                        # = resolved; a suspect match (D4) proves nothing, so
                        # its clip is taken as cut off
                        session.resolve_clipped(set(canonical) - suspect)
                        session.apply_standings(buckets, canonical, suspect)
                        aff_unknown = sum(1 for v in buckets.values() if v == "unknown")
                        if aff_unknown:
                            notes.append(
                                f"ESI did not answer for {aff_unknown} pilot{'s' if aff_unknown != 1 else ''}"
                            )
                        # every resolved id, suspects included: the rescue's
                        # held ids and capture-kind evidence...
                        ids_full = {canonical.get(n, n): cid for n, cid in ids.items()}
                        # ...but a suspect's char_id never reaches the
                        # episode: probably the wrong character
                        ids = {canonical.get(n, n): cid for n, cid in ids.items()
                               if n not in suspect}
                        checked = (ids_full, affs or {})
                    except Exception as exc:
                        log.warning("[intel] ESI check failed: %s", _where(exc))
                        notes.append(CHECK_FAILED_NOTE)
            elif snap["want_esi"] and snap["auth"] is not None:
                checked = ({}, {})     # only cut-off reads: nothing to check
            if checked is not None:    # the rescue never runs on a failed check
                rescue_names(
                    session, snap, *checked,
                    lambda text: self._post_ui(self._intelflow_set_status, text))
                fixed = sum(1 for p in session.pilots
                            if p.rescued in ("ticker", "org-name"))
                guessed = sum(1 for p in session.pilots if p.rescued == "context")
                if fixed:
                    notes.append(f"{fixed} name(s) fixed by ticker")
                if guessed:
                    notes.append(f"{guessed} name(s) guessed from alliance")
            pilots = episode_pilots(session, ids)
            unnamed = sorted(hull for hull, n in session.unnamed_by_hull.items()
                             for _ in range(n))
        except Exception as exc:
            log.warning("[intel] episode build failed: %s", _where(exc))
            self._post_ui(self._intelflow_finished, ep_id, None, [],
                          "reading failed", 0.0)
        else:
            self._post_ui(self._intelflow_finished, ep_id, pilots, unnamed,
                          ", ".join(notes), time.monotonic() - t0)
        if snap.get("save_captures"):   # opt-in, after the result: never delays it
            _debug_save(ep_id, captures, reads)

    def _intelflow_finished(self, ep_id, pilots, unnamed, note, seconds):
        self._intelflow_jobs = max(0, self._intelflow_jobs - 1)
        ep = self._intelflow_store.get(ep_id)
        if ep is None:
            return
        if pilots is None:
            ep.status, ep.note = "failed", note
            self._intelflow_set_status(f"Capture failed: {note}", "#ff4444")
        else:
            ep.pilots, ep.unnamed = pilots, unnamed
            ep.status, ep.note = "ready", note
            if not pilots:
                self._intelflow_set_status(
                    "No pilots read" + (f" ({note})" if note else "")
                    + ". Is the area still over the overview? "
                    "Type Intel again and use 'Pick area'.", "#ff8c00")
            else:
                n_unk = sum(1 for p in ep.pilots if p.standing == "unknown")
                self._intelflow_set_status(
                    f"{self._intelflow_counts_text(ep)} read in {seconds:.1f}s"
                    + (f" ({note})" if note else "") + ".",
                    "#ff8c00" if n_unk else "#00ff88")
        self._intelflow_save()
        # the user may be on another capture by now: leave him there
        mine = self._intelflow_selected_episode_id() == ep_id
        self._intelflow_render(select=ep_id if mine else None)
        self._intelflow_recheck_schedule(ep_id)

    def _intelflow_counts_text(self, ep):
        """The pilots of a capture in words, for the status line. FCTool's
        ``FleetIntelMixin`` has its own, the one all its texts use."""
        unknown = sum(1 for p in ep.pilots if p.standing == "unknown")
        return f"{len(ep.hostiles())} hostile(s)" + (f", {unknown} unknown" if unknown else "")

    def _intelflow_taken(self, ep):
        """When the capture was taken, for an export."""
        return ep.created

    def _intelflow_source_text(self, ep):
        """Where a capture came from, for an exported file. FCTool's
        ``FleetIntelMixin`` has its own, for a scout's captures."""
        return ep.source

    # -- names EVE did not answer for: check again ----------------------------------
    def _intelflow_find(self, ep_id):
        """``(episode, is it a hub capture)``; ``(None, False)`` when gone."""
        ep = self._intelflow_store.get(ep_id) if ep_id else None
        if ep is not None:
            return ep, False
        hub_get = getattr(self, "_hub_get_episode", None)
        ep = hub_get(ep_id) if ep_id and callable(hub_get) else None
        return ep, ep is not None

    def _intelflow_first_check(self, ep_id, *, quiet=False) -> bool:
        """Tk thread. The first lookup of an episode that is listed already
        (a scout's capture); :data:`RECHECK_AT_S` starts when its answer is
        in. False when it did not start: then the series does. ``quiet``: the
        capture is not news, so the status line says nothing of the answers."""
        (self._intelflow_quiet.add if quiet else self._intelflow_quiet.discard)(ep_id)
        self._intelflow_first_checks.add(ep_id)
        self._intelflow_recheck_episode(ep_id)
        if ep_id in self._intelflow_recheck_busy:
            self._intelflow_first_done.add(ep_id)
            return True
        self._intelflow_first_checks.discard(ep_id)
        self._intelflow_recheck_schedule(ep_id)
        return False

    def _intelflow_recheck_schedule(self, ep_id):
        """Tk thread, once per NEWLY listed episode, its first pass over:
        re-check its open names at :data:`RECHECK_AT_S`. Never-checked ones
        start it only when that pass failed: in a local capture they are
        otherwise cut-off names, or the user switched the check off (a hub
        capture is always checked, so there they do mean it failed). Nothing
        without an SSO character."""
        if (getattr(self, "_intelflow_store", None) is None or self._intelflow_closed
                or ep_id in self._intelflow_recheck_after
                or ep_id in self._intelflow_first_checks):
            return
        ep, in_hub = self._intelflow_find(ep_id)
        if ep is None or ep.status != "ready":
            return
        failed = in_hub or CHECK_FAILED_NOTE in ep.note.split(", ")
        if (not any(is_open(p) and (failed or p.standing == "unknown") for p in ep.pilots)
                or self._active_auth_for_intel() is None):
            return
        self._intelflow_recheck_arm(ep_id, 0)

    def _intelflow_recheck_arm(self, ep_id, step):
        if step >= len(RECHECK_AT_S):
            return
        wait_s = RECHECK_AT_S[step] - (RECHECK_AT_S[step - 1] if step else 0)
        try:
            self._intelflow_recheck_after[ep_id] = self.root.after(
                int(wait_s * 1000), self._intelflow_recheck_tick, ep_id, step)
        except Exception as exc:
            log.warning("[intel] name re-check not scheduled: %s", _where(exc))

    def _intelflow_recheck_cancel(self, ep_id):
        after_id = self._intelflow_recheck_after.pop(ep_id, None)
        if after_id is not None:
            try:
                self.root.after_cancel(after_id)
            except Exception:
                pass

    def _intelflow_recheck_tick(self, ep_id, step):
        self._intelflow_recheck_after.pop(ep_id, None)
        self._intelflow_recheck_arm(ep_id, step + 1)    # dropped when all are known
        # One already running (the button) stands in for this step.
        if (ep_id not in self._intelflow_recheck_busy
                and not self._intelflow_recheck_episode(ep_id)):
            ep = self._intelflow_find(ep_id)[0]     # nothing to ask, or no room now?
            if (ep is None or self._active_auth_for_intel() is None
                    or not any(is_open(p) for p in ep.pilots)):
                self._intelflow_recheck_cancel(ep_id)

    def _intelflow_recheck_selected(self):
        """The "Check names again" button and menu entry."""
        ep = self._intelflow_selected()
        if self._intelflow_ready(ep):
            self._intelflow_recheck_episode(ep.id, manual=True)

    def _intelflow_recheck_episode(self, ep_id: str, *, manual: bool = False) -> bool:
        """Tk thread. Ask EVE again for the episode's open names
        (:func:`is_open`), on a worker; True when a lookup was started.
        ``manual``: the user asked, so the status line says what happens (or
        why nothing does). Only then what fails is tried twice: the series is
        the second try of an automatic one. An episode whose lookup runs, or
        that is still being read, is refused. A scout's captures are looked up
        one after the other, the newest first (``_hub_queue_lookup``)."""
        def refuse(text):
            if manual:
                self._intelflow_set_status(text, "#ff8c00")
            return False

        if getattr(self, "_intelflow_store", None) is None or self._intelflow_closed:
            return False
        ep, in_hub = self._intelflow_find(ep_id)
        if ep is None:
            return refuse("That capture is gone. Select another one.")
        if ep.status != "ready":
            return refuse("That capture is still being read, or failed.")
        if ep_id in self._intelflow_recheck_busy:
            return refuse("The names in this capture are already being checked.")
        asked = [(p, p.name, _lookup_name(p, in_hub))
                 for p in ep.pilots if is_open(p)]
        if not asked:
            if manual:
                self._intelflow_set_status("All names in this capture are checked.",
                                           "#00ff88")
            return False
        auth = self._active_auth_for_intel()
        if auth is None:
            return refuse("Log in an EVE character first, then check the names again.")
        names = [name for _p, _was, name in asked if name]
        again = {"second_try": True} if manual else {}

        def work():
            # a lookup that raises is EVE not answering: asked, so "unknown"
            res = {n: "unknown" for n in names}, {}, {}, set(), {}
            try:
                from standings_cache import is_friendly
                from overview_scan_wiring import resolve_names
                # read now: it may have waited behind other captures
                friendly = set(getattr(self._standings_cache, "friendly_ids", ()) or ())
                own = set(self._own_character_ids() or ())
                res = resolve_names(names, auth, friendly, own, is_friendly, **again)
            except Exception as exc:
                log.warning("[intel] name re-check failed: %s", _where(exc))
            self._post_ui(self._intelflow_recheck_done, ep_id, asked, res, manual)

        self._intelflow_recheck_busy.add(ep_id)
        if manual:
            self._intelflow_set_status(f"Checking {len(asked)} name(s) again…")
        queue_it = getattr(self, "_hub_queue_lookup", None)
        try:
            if in_hub and not manual and callable(queue_it):
                if not queue_it(work, ep.created):
                    self._intelflow_recheck_busy.discard(ep_id)
                    return False
            else:
                threading.Thread(target=work, daemon=True, name="intel-recheck").start()
        except Exception as exc:
            self._intelflow_recheck_busy.discard(ep_id)
            log.warning("[intel] name re-check not started: %s", _where(exc))
            return refuse("The names could not be checked (see fctool.log).")
        return True

    def _intelflow_recheck_done(self, ep_id, asked, res, manual):
        self._intelflow_recheck_busy.discard(ep_id)
        first = ep_id in self._intelflow_first_checks
        self._intelflow_first_checks.discard(ep_id)
        if self._intelflow_closed:
            return
        ep, in_hub = self._intelflow_find(ep_id)
        if ep is None:
            self._intelflow_recheck_cancel(ep_id)
            if manual:
                self._intelflow_set_status("That capture is gone. Select another one.",
                                           "#ff8c00")
            return
        if first and not {id(p) for p in ep.pilots} & {id(a[0]) for a in asked}:
            self._intelflow_first_check(ep_id)      # deleted and sent again meanwhile
            return
        changed = apply_lookup(ep, asked, res, in_hub)
        unknown = sum(1 for p in ep.pilots if p.standing == "unknown")
        if not any(is_open(p) for p in ep.pilots):
            self._intelflow_recheck_cancel(ep_id)
        if changed:
            self._intelflow_pilots_changed(ep_id, ep, in_hub)
        # an automatic one never covers "Reading N capture(s)…"
        if manual or (changed and not self._intelflow_jobs
                      and ep_id not in self._intelflow_quiet):
            self._intelflow_set_status(
                ("Scout capture received: " if first else "")
                + f"{self._intelflow_counts_text(ep)}.",
                "#ff8c00" if unknown else "#00ff88")
        if first:
            self._intelflow_recheck_schedule(ep_id)

    def _intelflow_pilots_changed(self, ep_id, ep, in_hub):
        """An episode's pilots changed by a re-check or a name fix: correct
        its note, save its store, redraw, tell the Assign window."""
        ep.note = lookup_note(ep.note, ep.pilots)
        if in_hub:
            for hook, args in (("_hub_rename_episode", (ep_id, ep.note)),    # saves
                               ("_hub_refresh_episode_row", (ep_id,))):
                fn = getattr(self, hook, None)
                if callable(fn):
                    fn(*args)
        else:
            self._intelflow_save()
        self._intelflow_render()
        updated = getattr(self, "_intelflow_episode_updated", None)
        if callable(updated):
            try:
                updated(ep_id)
            except Exception as exc:
                log.warning("[intel] capture update hook failed: %s", _where(exc))

    # -- the Intel tab panel --------------------------------------------------------
    def _intelflow_build_panel(self, tab):
        """The Intel tab's Overview Scan block: a header row and the
        expandable, scrolling list of capture episodes."""
        import tkinter as tk
        from tkinter import ttk
        from ui_theme import BG_PANEL, BORDER_COLOR, FG_ACCENT, FG_DIM
        self._intelflow_ensure_state()
        frame = tk.Frame(tab, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
                         highlightbackground=BORDER_COLOR, highlightthickness=1)
        frame.pack(fill=tk.X, padx=10, pady=(0, 5))
        row = tk.Frame(frame, bg=BG_PANEL)
        row.pack(fill=tk.X, padx=10, pady=4)
        # Starts COLLAPSED like the tab's other drawers (Paste Intel, Cyno
        # Check): expanded, its 9-row list squeezes the live feeds and pushes
        # the tab into its scrolling regime at the default window size.
        # A new capture expands it (_intelflow_process).
        self._intelflow_toggle = tk.Label(row, text=f"▶ {self._INTELFLOW_TITLE}",
                                          font=("Consolas", 10, "bold"),
                                          fg=FG_ACCENT, bg=BG_PANEL, cursor="hand2")
        self._intelflow_toggle.pack(side=tk.LEFT)
        self._intelflow_toggle.bind("<Button-1>", lambda e: self._intelflow_toggle_body())
        cfg = self._ovscan_cfg()
        kw = str(cfg.get("intel_keyword") or "intel").strip() or "intel"
        self._intelflow_cmd_var = tk.BooleanVar(value=bool(cfg.get("intel_command")))
        tk.Checkbutton(row, text=f"'{kw}' chat command (any channel)",
                       variable=self._intelflow_cmd_var,
                       command=self._intelflow_cmd_changed, font=("Consolas", 9),
                       fg=FG_DIM, bg=BG_PANEL, selectcolor="#0f3460",
                       activebackground=BG_PANEL, activeforeground="#e0e0e0"
                       ).pack(side=tk.LEFT, padx=(12, 0))
        from screen_capture import FULLSCREEN_TIP
        from ui_helpers import attach_tooltip
        if self._INTELFLOW_HEAD_BUTTONS:
            ttk.Button(row, text="Advanced Capture", style="Dark.TButton",
                       command=self._ovscan_open).pack(side=tk.RIGHT)
            new_btn = ttk.Button(row, text="Quick Capture", style="Dark.TButton",
                                 command=lambda: self._intelflow_open_popup())
            new_btn.pack(side=tk.RIGHT, padx=(0, 6))
            attach_tooltip(new_btn, FULLSCREEN_TIP)
        # Status on the HEADER, so it shows while the drawer is collapsed (the
        # first-run hint, "Reading N capture(s)…"). Packed LAST with width=1:
        # it takes only the room left between the checkbox and the buttons and
        # never widens the row; the text is elided to that room and the full
        # copy is the tooltip.
        lbl = self._intelflow_status_lbl = tk.Label(
            row, text="", width=1, font=("Consolas", 9), fg=FG_DIM, bg=BG_PANEL,
            anchor="w")
        lbl.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(12, 6))
        attach_tooltip(lbl, "")
        lbl.bind("<Configure>", lambda e: self._intelflow_fit_status(), add="+")

        body = self._intelflow_body = tk.Frame(frame, bg=BG_PANEL)   # packed by the toggle
        tf = tk.Frame(body, bg=BG_PANEL)
        tf.pack(fill=tk.X)
        tree = ttk.Treeview(tf, columns=("ship", "group", "standing"), height=9,
                            style="Dark.Treeview", selectmode="browse")
        tree.heading("#0", text="Capture / pilot")
        tree.heading("ship", text="Ship")
        tree.heading("group", text="Class")
        tree.heading("standing", text="Standing")
        tree.column("#0", width=500, stretch=True)
        tree.column("ship", width=140, stretch=False)
        tree.column("group", width=160, stretch=False)
        tree.column("standing", width=84, stretch=False)
        sb = ttk.Scrollbar(tf, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side=tk.LEFT, fill=tk.X, expand=True)
        sb.pack(side=tk.LEFT, fill=tk.Y)
        tree.tag_configure("episode", foreground="#00d4ff")
        tree.tag_configure("failed", foreground="#ff4444")
        tree.tag_configure("processing", foreground="#ffdd00")
        tree.tag_configure("unresolved", foreground="#ffdd00")
        tree.tag_configure("friendly", foreground="#888899")
        tree.bind("<Double-1>", self._intelflow_on_double)
        tree.bind("<Button-3>", self._intelflow_on_menu)
        tree.bind("<Delete>", lambda e: self._intelflow_delete())
        self._intelflow_tree = tree

        btns = tk.Frame(body, bg=BG_PANEL)
        btns.pack(fill=tk.X, pady=(4, 0))
        actions = (
            ("Copy", self._intelflow_copy),
            ("Export…", self._intelflow_export),
            ("Check names again", self._intelflow_recheck_selected),
            *self._intelflow_extra_actions(),
            ("Delete", self._intelflow_delete),
        )
        for text, cmd in actions:
            btn = ttk.Button(btns, text=text, style="Dark.TButton", command=cmd)
            btn.pack(side=tk.LEFT, padx=(0, 6))
            if text == "Check names again":
                self._intelflow_recheck_btn = btn
        self._intelflow_blues = tk.BooleanVar(
            value=bool(self._ovscan_cfg().get("episodes_include_friendly")))
        tk.Checkbutton(btns, text="Include blues", variable=self._intelflow_blues,
                       command=self._intelflow_blues_changed, font=("Consolas", 9),
                       fg="#e0e0e0", bg=BG_PANEL, selectcolor="#0f3460",
                       activebackground=BG_PANEL, activeforeground="#e0e0e0"
                       ).pack(side=tk.LEFT, padx=(6, 0))
        self._intelflow_render()
        # A save-blocked store always loads EMPTY (every blocking path in
        # EpisodeStore.load leaves no episodes), so the first-run hint below
        # is what carries the "Not saving" lead at build. A store is only
        # blocked when a saved file EXISTS, so that hint must not say "No
        # captures yet".
        if not self._intelflow_store.episodes:
            lead = ("Saved captures not loaded."
                    if self._intelflow_save_blocked() else "No captures yet.")
            self._intelflow_set_status(
                f"{lead} Type {kw!r} in any EVE chat channel (or press "
                "Quick Capture), pick the overview area once, Capture, Done.")

    def _intelflow_cmd_changed(self):
        self._ovscan_cfg()["intel_command"] = bool(self._intelflow_cmd_var.get())
        self._save_config()

    def _intelflow_toggle_body(self, expand=None):
        """Flip the drawer, or force it open/closed with ``expand`` (a no-op
        when already in that state). The state is read from ``winfo_manager``,
        which reports the packed state itself, independent of whether the Intel
        tab is visible or the body is mapped. A destroyed body is a no-op."""
        body = getattr(self, "_intelflow_body", None)
        if body is None:
            return
        try:
            shown = bool(body.winfo_manager())
        except Exception:
            return
        if expand is not None and bool(expand) == shown:
            return
        if shown:
            body.pack_forget()
            self._intelflow_toggle.config(text=f"▶ {self._INTELFLOW_TITLE}")
        else:
            body.pack(fill="x", padx=10, pady=(0, 6))
            self._intelflow_toggle.config(text=f"▼ {self._INTELFLOW_TITLE}")
        resync = getattr(self, "_resync_scroll", None)
        if callable(resync):
            try:
                resync(getattr(self, "_sync_intel_scroll", None))
            except Exception:
                pass

    def _intelflow_save_blocked(self) -> bool:
        store = getattr(self, "_intelflow_store", None)
        return bool(getattr(store, "save_blocked", False))

    def _intelflow_save(self):
        """Save the capture list. If the store became save-blocked after the
        header's status was set (today it only blocks at load; this guards a
        store that learns it later), the status is re-shown with the lead.
        Tk thread."""
        self._intelflow_store.save()
        if (self._intelflow_save_blocked()
                and not getattr(self, "_intelflow_status_blocked", False)):
            self._intelflow_set_status(*getattr(
                self, "_intelflow_status_base", ("", "#888899")))

    def _intelflow_set_status(self, text, color="#888899"):
        """Show ``text`` on the drawer's header (elided to fit; the full copy
        is the label's tooltip). While the capture list is save-blocked, the
        short :data:`SAVE_BLOCKED_STATUS` lead lands ahead of every status, in
        the warning colour (an error keeps its red), so no later status can
        hide it; the tooltip then opens with :data:`SAVE_BLOCKED_TIP`."""
        text = str(text or "")
        self._intelflow_status_base = (text, color)
        blocked = self._intelflow_status_blocked = self._intelflow_save_blocked()
        if blocked:
            text = f"{SAVE_BLOCKED_STATUS} · {text}" if text else SAVE_BLOCKED_STATUS
            color = color if color == FG_RED else SAVE_BLOCKED_FG
        self._intelflow_status_text = text
        lbl = self._intelflow_status_lbl
        if lbl is not None:
            try:
                lbl.config(fg=color)
            except Exception:
                return
            self._intelflow_fit_status()

    def _intelflow_fit_status(self):
        lbl = self._intelflow_status_lbl
        if lbl is None:
            return
        full = getattr(self, "_intelflow_status_text", "") or ""
        try:
            font = lbl.cget("font")
            avail = lbl.winfo_width() - 2 * (int(lbl.cget("padx"))
                                             + int(lbl.cget("bd")))
            shown = elide(full, avail, lambda s: int(lbl.tk.call(
                "font", "measure", font, "-displayof", lbl, s)))
            lbl.config(text=shown)
        except Exception:
            return
        tip = full if shown != full else ""
        if getattr(self, "_intelflow_status_blocked", False):
            base = (getattr(self, "_intelflow_status_base", ("",)) or ("",))[0]
            tip = SAVE_BLOCKED_TIP + (f"\n{base}" if base else "")
        from ui_helpers import update_tooltip
        update_tooltip(lbl, tip)

    def _intelflow_blues_changed(self):
        self._ovscan_cfg()["episodes_include_friendly"] = bool(self._intelflow_blues.get())
        self._save_config()
        self._intelflow_render()

    def _intelflow_include_blues(self) -> bool:
        var = getattr(self, "_intelflow_blues", None)
        try:
            return bool(var.get()) if var is not None else False
        except Exception:
            return False

    def _intelflow_all_episodes(self) -> list:
        """The list's captures, own and hub, newest first."""
        def _ep_sort_key(ep) -> float:
            try:
                val = float(getattr(ep, "created", 0.0) or 0.0)
            except (TypeError, ValueError):
                return 0.0
            return -val if math.isfinite(val) else 0.0

        return sorted(
            list(self._intelflow_store.episodes) + list(
                getattr(self, "_hub_extra_episodes", lambda: ())()
            ),
            key=_ep_sort_key,
        )

    def _intelflow_render(self, select=None):
        """Redraw the list. ``select``: open, select and show that episode;
        without it the selected row, the open captures and the scroll position
        stay as they are."""
        tree = self._intelflow_tree
        if tree is None:
            return
        try:
            opened = {i for i in tree.get_children("") if tree.item(i, "open")}
            current = select or self._intelflow_selected_episode_id()
            sel_key = _row_key((tree.selection() or ("",))[0])
            rows = [_row_key(i) for i in _visible_rows(tree)]
            top = round(tree.yview()[0] * len(rows))
            tree.delete(*tree.get_children(""))
        except Exception as exc:
            if not getattr(self, "_intelflow_render_logged", False):
                self._intelflow_render_logged = True
                log.warning("[intel] capture list render failed: %s", _where(exc))
            return
        blues = self._intelflow_include_blues()
        for ep in self._intelflow_all_episodes():
            # One bad episode (a timestamp localtime() rejects, a malformed
            # pilot) must not take the list -- or the Intel tab build, and with
            # it FCTool's start -- down with it: skip its row, log it once.
            iid = f"ep:{getattr(ep, 'id', '')}"
            ours = False             # never delete a row another episode owns
            try:
                ours = not tree.exists(iid)
                self._intelflow_render_episode(tree, ep, iid, blues, select, opened)
            except Exception as exc:
                try:
                    if ours and tree.exists(iid):
                        tree.delete(iid)
                except Exception:
                    pass
                bad = getattr(self, "_intelflow_bad_eps", None)
                if bad is None:
                    bad = self._intelflow_bad_eps = set()
                if iid not in bad:
                    bad.add(iid)
                    log.warning("[intel] capture list row skipped: %s", _where(exc))
        found = bool(current) and tree.exists(f"ep:{current}")
        if select:
            self._intelflow_lost_sel = False
            if found:
                tree.selection_set(f"ep:{current}")
                tree.see(f"ep:{current}")
            return
        now = {_row_key(i): i for i in _visible_rows(tree)}
        if found:
            iid = now.get(sel_key, f"ep:{current}")
            tree.selection_set(iid)
            tree.focus(iid)
        elif current:       # it left the list by itself: _intelflow_selected says so
            self._intelflow_lost_sel = True
        # The row that was on top stays on top, or the next one still there.
        # At the very top the list stays there, so a new capture is seen.
        keep = next((k for k in rows[top:] if k in now), None) if top else None
        if keep is not None:
            tree.update_idletasks()     # the scroll range must know the new rows
            tree.yview_moveto(list(now).index(keep) / len(now))

    @staticmethod
    def _intelflow_render_episode(tree, ep, iid, blues, select, opened):
        """One episode's row and its pilot rows (``_intelflow_render``)."""
        tag = ("processing" if ep.status == "processing"
               else "failed" if ep.status == "failed" else "episode")
        tree.insert("", "end", iid=iid, text=ep.summary(), tags=(tag,),
                    open=(ep.id == select or iid in opened))
        # A row id numbers the pilot by its place in ep.pilots, NOT in the
        # filtered list: an id held by an open menu stays valid when the
        # blues filter or a standing changes (_intelflow_row_pilot).
        for i, p in enumerate(ep.pilots):
            if not blues and p.standing == "friendly":     # = ep.hostiles()
                continue
            ptag = ("friendly" if p.standing == "friendly"
                    else "unresolved" if p.uncertain else "")
            tree.insert(iid, "end", iid=f"p:{_row_ep(ep.id)}:{i}:{p.name}",
                        text=p.name + ("?" if p.uncertain else ""),
                        values=(p.ship, p.group, p.standing or "?"),
                        tags=(ptag,) if ptag else ())
        for j, hull in enumerate(ep.unnamed):
            tree.insert(iid, "end", iid=f"u:{_row_ep(ep.id)}:{j}", text="(no readable name)",
                        values=(hull, "", "?"), tags=("unresolved",))

    def _intelflow_selected_episode_id(self):
        tree = self._intelflow_tree
        if tree is None:
            return None
        sel = tree.selection()
        if not sel:
            return None
        iid = sel[0]
        if iid.startswith("ep:"):
            return iid[3:]
        parts = iid.split(":")
        return _ep_of_row(parts[1]) if len(parts) > 1 else None

    def _intelflow_selected(self):
        """The capture an action works on: the selected one, or with nothing
        selected the newest in the list, hub captures included. None when the
        selected one is gone (never another in its place) or there is none;
        :meth:`_intelflow_ready` says which."""
        ep_id = self._intelflow_selected_episode_id()
        lost = getattr(self, "_intelflow_lost_sel", False)
        self._intelflow_lost_sel = False        # said once, then the newest again
        if ep_id:
            ep = self._intelflow_find(ep_id)[0]
            self._intelflow_sel_gone = ep is None
            return ep
        self._intelflow_sel_gone = lost
        if lost:
            return None
        tree = self._intelflow_tree
        for ep in self._intelflow_all_episodes():
            if tree is None or tree.exists(f"ep:{ep.id}"):
                return ep
        return None

    def _intelflow_ready(self, ep):
        if ep is None:
            self._intelflow_set_status(
                "That capture is gone. Select another one."
                if getattr(self, "_intelflow_sel_gone", False)
                else "No capture to use yet.", "#ff8c00")
            return False
        if ep.status != "ready":
            self._intelflow_set_status("That capture is still being read, or failed.",
                                       "#ff8c00")
            return False
        return True

    def _intelflow_copy(self):
        ep = self._intelflow_selected()
        if not self._intelflow_ready(ep):
            return
        if self._ovscan_copy(ie.to_tsv(ep, self._intelflow_include_blues())):
            self._intelflow_set_status(
                f"Copied {len(ep.non_friendly())} pilot(s) (tab-separated: pastes into "
                "a spreadsheet, Discord, or another FCTool's Import).", "#00ff88")

    def _intelflow_export(self):
        from tkinter import filedialog
        ep = self._intelflow_selected()
        if not self._intelflow_ready(ep):
            return
        default = time.strftime("hostiles_%Y%m%d_%H%M", time.localtime(self._intelflow_taken(ep)))
        path = filedialog.asksaveasfilename(
            parent=self.root, title="Export hostile list", initialfile=default,
            defaultextension=".md",
            filetypes=(("Markdown table (Discord / readable)", "*.md"),
                       ("Text, tab-separated", "*.txt"),
                       ("CSV (spreadsheets)", "*.csv")))
        if not path:
            return
        self._intelflow_write(ep, path)

    def _intelflow_write(self, ep, path) -> bool:
        text = ie.export_text(replace(ep, source=self._intelflow_source_text(ep),
                                      created=self._intelflow_taken(ep)),
                              path, self._intelflow_include_blues())
        enc = "utf-8-sig" if path.lower().endswith(".csv") else "utf-8"
        try:
            with open(path, "w", encoding=enc, newline="") as f:
                f.write(text)
        except OSError as exc:
            self._intelflow_set_status(f"Could not write the file: {exc.strerror}",
                                       "#ff4444")
            return False
        self._intelflow_set_status(f"Exported to {os.path.basename(path)}.", "#00ff88")
        return True

    def _intelflow_delete(self):
        ep_id = self._intelflow_selected_episode_id()
        if not ep_id:
            return
        if self._intelflow_store.get(ep_id) is not None:
            self._intelflow_store.remove(ep_id)
            self._intelflow_save()
        else:
            hub_del = getattr(self, "_hub_delete_episode", None)
            if callable(hub_del):
                hub_del(ep_id)
        self._intelflow_recheck_cancel(ep_id)
        tree = self._intelflow_tree
        tree.selection_remove(*tree.selection())     # deleted on purpose, not lost
        self._intelflow_lost_sel = False
        self._intelflow_render()

    def _intelflow_extra_actions(self):
        """Extra ``(label, callback)`` actions placed before Delete.

        None today: FCTool's own list has ``Assign…`` among its buttons."""
        return ()

    def _intelflow_on_menu(self, event):
        import tkinter as tk
        tree = self._intelflow_tree
        iid = tree.identify_row(event.y)
        if iid:
            tree.selection_set(iid)
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Copy", command=self._intelflow_copy)
        menu.add_command(label="Export…", command=self._intelflow_export)
        if self._intelflow_can_recheck():
            menu.add_command(label="Check names again",
                             command=self._intelflow_recheck_selected)
        for label, cmd in self._intelflow_extra_actions():
            menu.add_command(label=label, command=cmd)
        if iid.startswith("p:"):
            menu.add_command(label="Fix this name…", command=lambda: self._intelflow_rename(iid))
        menu.add_separator()
        menu.add_command(label="Delete capture", command=self._intelflow_delete)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _intelflow_on_double(self, event):
        tree = self._intelflow_tree
        iid = tree.identify_row(event.y)
        if iid.startswith("p:"):
            self._intelflow_rename(iid)
            return "break"
        return None

    def _intelflow_rename(self, iid):
        """Fix an OCR misread: the typed name replaces the read one and is
        re-checked with ESI (standing + character id for the mail link)."""
        from tkinter import simpledialog
        _, part, idx, old = iid.split(":", 3)
        ep_id = _ep_of_row(part)
        ep, in_hub = self._intelflow_find(ep_id)
        if ep is None:
            return
        pilot = self._intelflow_row_pilot(ep, idx, old)
        if pilot is None:
            return
        typed = simpledialog.askstring("Fix name", f"Correct name for {old}:",
                                       initialvalue=old, parent=self.root)
        name, _ = ovs.clean_pilot_name(typed or "")
        if not name:
            return
        # An unchanged "?" name is the user confirming the read (a D4 suspect
        # match is often a real pilot): re-checked, then trusted. Never a
        # cut-off one ("Solo..." confirms nothing).
        same = name == old or (typed or "").strip() == old
        if same and (not pilot.uncertain or old.endswith(("...", "…"))):
            return
        # A confirm leaves the pilot as it is (without an SSO character, then,
        # nothing at all happens): only the re-check's result applies.
        confirm = name == old
        auth = self._active_auth_for_intel()
        if not confirm:
            pilot.name, pilot.char_id, pilot.standing, pilot.uncertain = (
                name, 0, "", True)
            pilot.user_named = True     # this session: a re-check trusts it too
            self._intelflow_pilots_changed(ep_id, ep, in_hub)
        if auth is None:
            return
        friendly = set(getattr(self._standings_cache, "friendly_ids", ()) or ())
        own = set(self._own_character_ids() or ())

        def work():
            from standings_cache import is_friendly
            from overview_scan_wiring import resolve_names
            try:
                res = resolve_names([name], auth, friendly, own, is_friendly,
                                    second_try=True)
            except Exception as exc:
                log.warning("[intel] recheck failed: %s", _where(exc))
                return
            self._post_ui(self._intelflow_apply_recheck, ep_id, name, res, pilot)

        threading.Thread(target=work, daemon=True, name="intel-recheck").start()

    def _intelflow_row_pilot(self, ep, idx, name):
        """The pilot a drawer row ``p:<ep>:<idx>:<name>`` shows: by its index
        in ``ep.pilots`` (two D2 duplicate reads share a name), else -- a
        stale row id (an open menu, the list changed since) or a bad index --
        the first pilot of that name."""
        try:
            p = ep.pilots[int(idx)]
        except (ValueError, IndexError):
            p = None
        if p is not None and p.name == name:
            return p
        return next((p for p in ep.pilots if p.name == name), None)

    def _intelflow_apply_recheck(self, ep_id, name, res, pilot=None):
        # the user typed this name: a suspect match (D4) is still taken
        # (``res`` = resolve_names' result; its suspect set and affiliations
        # are not needed here)
        buckets, canonical, ids = res[:3]
        ep, in_hub = self._intelflow_find(ep_id)
        if ep is None:
            return
        if pilot is None or not any(p is pilot for p in ep.pilots):
            pilot = next((p for p in ep.pilots if p.name == name), None)
        if pilot is None or pilot.name != name:
            return
        bucket = buckets.get(name)
        if bucket == "unresolved" or bucket is None:
            pilot.standing, pilot.uncertain = "unresolved", True
        elif bucket == "unknown":
            pilot.name = canonical.get(name, name)
            pilot.char_id = int(ids.get(name, 0) or 0)
            pilot.standing, pilot.uncertain = "unknown", True
            pilot.user_named = True     # also a name confirmed unchanged
        else:
            pilot.name = canonical.get(name, name)
            pilot.char_id = int(ids.get(name, 0) or 0)
            pilot.standing = ("friendly" if bucket in ovs.FRIENDLY_BUCKETS
                              else "hostile")
            pilot.uncertain = False
        self._intelflow_pilots_changed(ep_id, ep, in_hub)
