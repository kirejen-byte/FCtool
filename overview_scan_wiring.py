"""Overview scan - the app's side: capture, OCR worker, ESI checks, hotkey.

``FCToolGUI`` inherits :class:`OverviewScanMixin`. This module never imports
the main module. The pure table logic lives in ``overview_scan``, the OCR in
``overview_ocr``, the pixels in ``screen_capture`` and the window in
``overview_scan_ui``.

What it needs from its host
---------------------------
``root``                     the main Tk window (parent, clipboard, ``after``)
``config``                   the app's config dict. Always read through
                             ``self.config`` at call time, never kept (Save
                             Settings REPLACES the dict)
``_save_config()``           write the config now
``_post_ui(fn, *a)``         run ``fn`` on the Tk thread (the worker's only
                             way back)
``type_catalog``             ``TypeCatalog``: the ship names and groups
``_standings_cache``         ``StandingsCache``: ``friendly_ids``
``_active_auth_for_intel()`` the ESIAuth to resolve names with, or None
``_own_character_ids()``     the owner's character ids (never hostile)
``_role_slots``              the Role Tracker's groups (optional; read-only)

State it creates (``_ovscan_init``, called from ``__init__``)
--------------------------------------------------------------
``_ovscan_session``, ``_ovscan_window``, ``_ovscan_hotkeys``,
``_ovscan_busy``, ``_ovscan_ships``, ``_ovscan_poll_after``.

Threading. Capture happens on the Tk thread: one ``BitBlt`` takes a few
milliseconds, and it must run after the results window is withdrawn so the
window is not in its own capture. OCR and ESI run on a daemon worker that
touches no ``self.*`` state: everything it needs is snapshotted first, and
the result comes back through ``_post_ui``. The session is mutated only on
the Tk thread. One capture at a time (``_ovscan_busy``): a hotkey pressed
mid-read is reported rather than queued, so a held key cannot stack up OCR
passes.

Config (``config["overview_scan"]``; :data:`DEFAULTS` is the one definition,
healed per key by :meth:`_ovscan_cfg`). It is deliberately NOT in
``default_config.DEFAULT_CONFIG``: the release gates pin that dict's top-level
key set, and a missing key here self-heals anyway.
"""
from __future__ import annotations

import logging
import sys
import threading
import time

import overview_scan as ovs
from app_log import exc_where
from intel_flow_wiring import IntelFlowMixin

log = logging.getLogger(__name__)

CONFIG_KEY = "overview_scan"
DEFAULTS: dict = {
    "region": None,          # [x, y, w, h] in screen pixels, or None
    "hotkey": "",            # e.g. "Control+Shift+O"; empty = none
    "hide_friendly": True,
    "resolve_esi": True,
    "assign_mode": "one_each",
    "ewar_pilots": "",
    "chat_budget": ovs.DEFAULT_CHAT_BUDGET,
    # "Intel" typed in any chat channel by one of the owner's characters opens
    # the capture popup (intel_flow_wiring). Whole-line match; blank = off.
    "intel_command": True,
    "intel_keyword": "intel",
    # The owner pressed "Authorize EVE-mail" once: request the opt-in mail
    # scope on every SSO login (esi_auth.enable_optional_scope).
    "mail_scope": False,
    "episodes_include_friendly": False,
    # Debug only (no UI): keep each Intel episode's raw captures + OCR lines
    # under ``<app_dir>/ocr_debug/<episode id>/`` (newest 10 episodes kept).
    # Local-only pilot data: a release zip must never carry ``ocr_debug/``.
    "save_captures": False,
}
_HOTKEY_ID = 1
_HOTKEY_POLL_MS = 100


# ``Type@file:line`` (base name only) of the innermost frame: logged instead
# of the message, which can carry pilot names. The feature's one helper.
_where = exc_where


# Catalogue categories whose types show in an overview's Type column but are
# never a pilot's ship. Deployables (22) carry an owner-given Name; drones
# (18) and fighters (87) show their type as their Name (ShipIndex self_named).
NON_SHIP_CATEGORIES = frozenset({22})
SELF_NAMED_CATEGORIES = frozenset({18, 87})


def ship_index_from_catalog(catalog) -> ovs.ShipIndex:
    """Every category-6 type in the bundled catalogue, with its group name.
    Deployable, drone and fighter names join the index's non-ship
    vocabulary, so an OCR'd "Hornet I" is never fuzzed into a hull. A
    catalogue that cannot list them costs only that vocabulary."""
    from type_catalog import SHIP_GROUP_NAMES
    ships = []
    for name in catalog.ship_type_names(limit=100000):
        tid = catalog.resolve_id(name)
        if not tid:
            continue
        gid = catalog.group_of(tid, offline=True)
        ships.append(ovs.Ship(int(tid), name, SHIP_GROUP_NAMES.get(gid, "")))
    try:
        not_ships = catalog.type_names_in_categories(NON_SHIP_CATEGORIES)
        self_named = catalog.type_names_in_categories(SELF_NAMED_CATEGORIES)
    except Exception as exc:
        log.warning("[ovscan] non-ship vocabulary unavailable: %s", _where(exc))
        not_ships = self_named = ()
    return ovs.ShipIndex(ships, not_ships=not_ships, self_named=self_named)


def resolve_buckets(names, auth, friendly_ids, own_ids, is_friendly):
    """:func:`resolve_names` without the character ids, the suspect set or
    the affiliations: for a name the user typed, which is trusted as typed
    (D4)."""
    buckets, canonical, _ids, _suspect, _affs = resolve_names(
        names, auth, friendly_ids, own_ids, is_friendly, second_try=True)
    return buckets, canonical


#: NPC corporation ids (starter / faction corps): ``range(1_000_000, 2_000_000)``.
NPC_CORP_IDS = range(1_000_000, 2_000_000)

#: Seconds before :func:`resolve_names`' one second try.
RETRY_PAUSE_S = 2.0
_sleep = time.sleep          # the pause itself (tests replace it)


def _esi_hold_s() -> float:
    """Seconds left of a rate-limit hold (HTTP 420 / 429) on the two routes
    :func:`resolve_names` posts to; 0.0 when there is none."""
    from rate_limiter import backoff_remaining
    return max(backoff_remaining("esi", route_group="universe"),
               backoff_remaining("esi", route_group="characters"))


def _second_try_ok() -> bool:
    """Wait the short pause; False while EVE has us on hold (the name stays
    "unknown" and the later re-check picks it up)."""
    if _esi_hold_s() > 0.0:
        return False
    _sleep(RETRY_PAUSE_S)
    return _esi_hold_s() <= 0.0


def _ask_ids(auth, names) -> tuple[dict, list]:
    """``({ESI's spelling: id}, [names EVE did not answer for])``. An auth
    without the ``_ex`` method cannot tell, so nothing counts as failed."""
    if hasattr(auth, "resolve_names_to_ids_ex"):
        found, failed, _err = auth.resolve_names_to_ids_ex(names)
        return dict(found or {}), list(failed or ())
    return dict(auth.resolve_names_to_ids(names) or {}), []


def _ask_affiliations(auth, ids) -> tuple[list, list]:
    """``([affiliation dicts], [ids EVE did not answer for])``."""
    if not ids:
        return [], []
    if hasattr(auth, "get_affiliations_ex"):
        rows, failed, _err = auth.get_affiliations_ex(ids)
        return list(rows or ()), list(failed or ())
    return list(auth.get_affiliations(ids) or ()), []


def resolve_names(names, auth, friendly_ids, own_ids, is_friendly, *,
                  second_try=False):
    """ESI: ``({name: "friendly"|"enemies"|"unresolved"}, {name: canonical},
    {name: character_id}, suspect, {character_id: affiliation})``.

    Two public POSTs (``/universe/ids/``, ``/characters/affiliation/``) for the
    whole batch, the same pair the Local-scan analysis uses. A name ESI does
    not know is "unresolved": almost always an OCR misread, which the window
    flags for a manual fix. ``suspect`` (a set of the asked names): a
    one-word name whose match sits in an NPC corp -- most likely the first
    word of a longer name that happens to be some idle character (D4). The
    affiliations (ESI's dicts: ``character_id``, ``corporation_id``,
    ``alliance_id``?) are the ones fetched for the buckets, suspects
    included: the Intel name rescue reuses them instead of asking ESI again.

    What EVE did not answer for is "unknown". With ``second_try`` ONLY those
    names and affiliations are asked once more first, after a short pause
    (never during a rate-limit hold). That can double the wait, so a caller
    whose result is not on screen yet leaves it out and asks again later.
    WORKER THREADS ONLY: every caller is one, and the pause sleeps."""
    names = [n for n in dict.fromkeys(names) if 3 <= len(n) <= 37]
    if not names:
        return {}, {}, {}, set(), {}
    found, failed_names = _ask_ids(auth, names)
    affs, failed_ids = _ask_affiliations(auth, list(found.values()))
    if second_try and (failed_names or failed_ids) and _second_try_ok():
        try:
            if failed_names:
                more, failed_names = _ask_ids(auth, failed_names)
                found.update(more)
                failed_ids = [*failed_ids, *more.values()]
            affs += _ask_affiliations(auth, list(dict.fromkeys(failed_ids)))[0]
        except Exception as exc:     # the first answer must survive this
            log.warning("[ovscan] second name check failed: %s", _where(exc))
    failed_cf = {n.casefold() for n in failed_names}
    by_fold = {k.casefold(): (k, v) for k, v in found.items()}
    aff = {a.get("character_id"): a for a in affs if isinstance(a, dict)}
    buckets, canonical, ids, suspect = {}, {}, {}, set()
    for n in names:
        hit = by_fold.get(n.casefold())
        if hit is None:
            buckets[n] = "unknown" if n.casefold() in failed_cf else "unresolved"
            continue
        canon, cid = hit
        canonical[n] = canon
        ids[n] = cid
        a = aff.get(cid)
        if a is None:
            buckets[n] = (
                "friendly"
                if is_friendly(cid, None, None, friendly_ids, own_ids)
                else "unknown"
            )
            continue
        friendly = is_friendly(cid, a.get("corporation_id"),
                               a.get("alliance_id"), friendly_ids, own_ids)
        buckets[n] = "friendly" if friendly else "enemies"
        corp = a.get("corporation_id")
        # type(...) is int: "x in range" scans the whole range for a non-int
        if " " not in n.strip() and type(corp) is int and corp in NPC_CORP_IDS:
            suspect.add(n)
    return buckets, canonical, ids, suspect, aff


class RescueEsiError(RuntimeError):
    """A batch the name rescue cannot judge from: failed or incomplete. The
    message carries the endpoint and HTTP status only, never a name."""


def _pos_id(v) -> int | None:
    return v if type(v) is int and v > 0 else None


class EsiRescueAdapter:
    """``intel_name_rescue.RescueEsi`` over an ``ESIAuth`` (the Intel episode
    worker's; never the Tk thread).

    ONE request per chunk, never a split-and-retry: ``ESIAuth``'s
    ``resolve_names_to_ids`` / ``get_affiliations`` halve a failing batch
    down to single items -- for 500 spelling variants about 1000 requests,
    which can 420 the whole app. :meth:`exact_ids`, :meth:`search_ids` and
    :meth:`names` RAISE (:class:`RescueEsiError`) on a failed or incomplete
    answer: the rescue must never pick from half a candidate list.
    :meth:`affiliations`, :meth:`tickers` and :meth:`org_ids` return what they
    got -- an unknown affiliation / ticker / org leaves the rescue unsure."""

    #: /universe/ids/ takes at most 500 names per POST; /universe/names/ and
    #: /characters/affiliation/ 1000 ids.
    IDS_CHUNK = 500
    NAMES_CHUNK = 1000

    def __init__(self, auth):
        self._auth = auth

    def _post(self, path: str, body: list):
        return self._auth.esi_post_public_ex(path, body)

    @staticmethod
    def _name_list(names) -> list[str]:
        """3-37 characters (no EVE name is outside), deduplicated
        case-insensitively (ESI matches that way), first spelling kept."""
        out: dict[str, str] = {}
        for n in names or ():
            if isinstance(n, str) and 3 <= len(n) <= 37:
                out.setdefault(n.casefold(), n)
        return list(out.values())

    def _universe_ids(self, names, *, strict: bool) -> list[dict]:
        """``/universe/ids/`` answers, chunk by chunk. ``strict``: a failed
        chunk raises; otherwise it is skipped."""
        names = self._name_list(names)
        out = []
        for i in range(0, len(names), self.IDS_CHUNK):
            data, status = self._post("/universe/ids/", names[i:i + self.IDS_CHUNK])
            if isinstance(data, dict):
                out.append(data)
            elif strict:
                raise RescueEsiError(f"/universe/ids/ failed (HTTP {status})")
        return out

    @staticmethod
    def _entries(answers: list[dict], *categories: str) -> dict[str, int]:
        out: dict[str, int] = {}
        for data in answers:
            for cat in categories:
                for e in data.get(cat) or ():
                    if isinstance(e, dict) and isinstance(e.get("name"), str) \
                            and _pos_id(e.get("id")):
                        out[e["name"]] = e["id"]
        return out

    def exact_ids(self, names: list[str]) -> dict[str, int]:
        """Character name (ESI's spelling) -> id, exact, case-insensitive."""
        return self._entries(self._universe_ids(names, strict=True), "characters")

    def search_ids(self, query: str) -> list:
        """ESI's RAW hit list (duplicates and odd entries kept): its length
        is ESI's own count, so the rescue can see the 500-hit cap."""
        hits = self._auth.search_character_hits(query)
        if not isinstance(hits, list):
            raise RescueEsiError("character search: no list")
        return hits

    def names(self, ids: list[int]) -> dict[int, str]:
        """Id -> name for EVERY id asked (else :class:`RescueEsiError`)."""
        want = list(dict.fromkeys(i for i in ids or () if _pos_id(i)))
        out: dict[int, str] = {}
        for i in range(0, len(want), self.NAMES_CHUNK):
            chunk = want[i:i + self.NAMES_CHUNK]
            data, status = self._post("/universe/names/", chunk)
            if not isinstance(data, list):
                raise RescueEsiError(f"/universe/names/ failed (HTTP {status})")
            got = {e["id"]: e["name"] for e in data
                   if isinstance(e, dict) and _pos_id(e.get("id"))
                   and isinstance(e.get("name"), str) and e["name"]}
            if any(c not in got for c in chunk):
                raise RescueEsiError("/universe/names/ answer incomplete")
            out.update((c, got[c]) for c in chunk)
        return out

    def affiliations(self, ids: list[int]) -> list[dict]:
        """ESI affiliation dicts; a failed chunk is skipped (unknown)."""
        want = list(dict.fromkeys(i for i in ids or () if _pos_id(i)))
        out: list[dict] = []
        for i in range(0, len(want), self.NAMES_CHUNK):
            data, _status = self._post("/characters/affiliation/",
                                       want[i:i + self.NAMES_CHUNK])
            if isinstance(data, list):
                out.extend(a for a in data if isinstance(a, dict))
        return out

    def tickers(self, corp_ids: list[int], alliance_ids: list[int]) -> dict[int, str]:
        """``ESIAuth.get_org_tickers``: cached, capped, may be partial."""
        return self._auth.get_org_tickers(list(corp_ids), list(alliance_ids)) or {}

    def org_ids(self, names: list[str]) -> dict[str, int]:
        """Corporation / alliance name (ESI's spelling) -> id; a failed chunk
        is skipped (an unknown org name stays neutral)."""
        return self._entries(self._universe_ids(names, strict=False),
                             "corporations", "alliances")


class OverviewScanMixin(IntelFlowMixin):
    """Overview scan, attached to ``FCToolGUI`` (see module docstring). Also
    carries the "Intel" capture flow (``intel_flow_wiring.IntelFlowMixin``),
    whose lifecycle hooks it calls from its own."""

    # -- state / config ----------------------------------------------------
    def _ovscan_init(self):
        self._ovscan_session = ovs.ScanSession()
        self._ovscan_window = None
        self._ovscan_hotkeys = None
        self._ovscan_busy = False
        self._ovscan_ships = None
        self._ovscan_poll_after = None
        self._intelflow_init()

    def _ovscan_cfg(self) -> dict:
        cfg = self.config.setdefault(CONFIG_KEY, {})
        if not isinstance(cfg, dict):
            cfg = self.config[CONFIG_KEY] = {}
        for key, val in DEFAULTS.items():
            cfg.setdefault(key, val)
        if cfg.get("assign_mode") not in ("one_each", "spread"):
            cfg["assign_mode"] = "one_each"
        try:
            cfg["chat_budget"] = max(120, min(1000, int(cfg["chat_budget"])))
        except (TypeError, ValueError):
            cfg["chat_budget"] = ovs.DEFAULT_CHAT_BUDGET
        return cfg

    def _ovscan_ship_index(self) -> ovs.ShipIndex:
        if self._ovscan_ships is None:
            self._ovscan_ships = ship_index_from_catalog(self.type_catalog)
        return self._ovscan_ships

    # -- window ----------------------------------------------------------------
    def _ovscan_get_window(self):
        from overview_scan_ui import OverviewScanWindow, ScanActions
        win = self._ovscan_window
        if win is not None and win.exists():
            return win
        actions = ScanActions(
            pick_region=lambda: self._ovscan_pick_region(capture_after=True),
            capture=self._ovscan_capture,
            clear=self._ovscan_clear,
            remove=self._ovscan_remove,
            rename=self._ovscan_rename,
            copy=self._ovscan_copy,
            set_hotkey=self._ovscan_set_hotkey,
            role_groups=self._ovscan_role_groups,
            settings_changed=self._save_config,
            get_cfg=self._ovscan_cfg,
            open_image=self._ovscan_open_image,
            paste=self._ovscan_paste,
            import_table=self._ovscan_import_table,
            save_table=self._ovscan_save_table,
        )
        self._ovscan_window = OverviewScanWindow(self.root, actions)
        self._ovscan_window.render(self._ovscan_session)
        self._ovscan_hint()
        return self._ovscan_window

    def _ovscan_open(self):
        """The Intel tab's "Overview Scan" button."""
        self._ovscan_get_window().show()

    def _ovscan_status(self, text, color=None):
        win = self._ovscan_window
        if win is not None and win.exists():
            if color:
                win.set_status(text, color)
            else:
                win.set_status(text)

    def _ovscan_hint(self):
        cfg = self._ovscan_cfg()
        if not cfg.get("region"):
            self._ovscan_status("Start with 'Pick region…': drag a box over your "
                                "overview, header row included.")
        else:
            key = cfg.get("hotkey") or "no hotkey set"
            self._ovscan_status(f"Ready. Capture with the button or {key}.")

    # -- region + capture ------------------------------------------------------
    def _ovscan_pick_region(self, capture_after: bool = False):
        from overview_scan_ui import RegionPicker
        from screen_capture import virtual_screen
        win = self._ovscan_window
        was_shown = bool(win and win.is_shown())
        if was_shown:
            win.win.withdraw()

        def done(box):
            if was_shown:
                win.show()
            if box is None:
                self._ovscan_status("Region pick cancelled.")
                cancel_cb = getattr(self, "_on_ovscan_capture_cancelled", None)
                if callable(cancel_cb):
                    cancel_cb()
                return
            self._ovscan_cfg()["region"] = list(box)
            self._save_config()
            self._ovscan_status(f"Region saved: {box[2]}x{box[3]} at "
                                f"({box[0]}, {box[1]}).")
            if capture_after:
                self.root.after(150, self._ovscan_capture)

        # Let the withdraw paint away before the overlay grabs the screen.
        self.root.after(120 if was_shown else 0,
                        lambda: RegionPicker(self.root, virtual_screen(), done))

    def _ovscan_capture(self, from_hotkey: bool = False):
        from screen_capture import clamp_region, virtual_screen
        if self._ovscan_busy:
            self._ovscan_status("Still reading the previous capture…")
            return
        region = clamp_region(self._ovscan_cfg().get("region"), virtual_screen())
        if region is None:
            self._ovscan_get_window().show()
            self._ovscan_pick_region(capture_after=True)
            return
        win = self._ovscan_window
        hide = bool(win and win.is_shown() and _overlaps(win.geometry_rect(), region))
        self._ovscan_busy = True
        if hide:
            win.win.withdraw()
            self.root.after(120, lambda: self._ovscan_grab(region, True, from_hotkey))
        else:
            self._ovscan_grab(region, False, from_hotkey)

    def _ovscan_grab(self, region, reshow, from_hotkey):
        from screen_capture import CaptureError, grab
        try:
            w, h, pixels = grab(*region)
        except CaptureError as exc:
            self._ovscan_busy = False
            cancel_cb = getattr(self, "_on_ovscan_capture_cancelled", None)
            if callable(cancel_cb):
                cancel_cb()
            self._ovscan_after_capture(reshow, from_hotkey)
            self._ovscan_status(str(exc), "#ff4444")
            return
        except Exception as exc:   # ctypes/OS surprises: never kill the Tk loop
            self._ovscan_busy = False
            cancel_cb = getattr(self, "_on_ovscan_capture_cancelled", None)
            if callable(cancel_cb):
                cancel_cb()
            log.warning("[ovscan] capture failed: %s", _where(exc))
            self._ovscan_after_capture(reshow, from_hotkey)
            self._ovscan_status("Screen capture failed (see fctool.log).", "#ff4444")
            return
        self._ovscan_after_capture(reshow, from_hotkey)
        self._ovscan_start_job("pixels", (w, h, pixels), "Reading the overview…")

    def _ovscan_after_capture(self, reshow, from_hotkey):
        win = self._ovscan_get_window()
        if reshow or from_hotkey or not win.is_shown():
            win.show()

    # -- screenshots and shared tables -----------------------------------------
    # A screenshot no bigger than this is taken to be just the overview (a
    # snip) and scanned as-is. Anything larger asks for the overview's box
    # first, because OCR on a whole 1440p screen spends its pixel budget on
    # the wrong things and the overview's small font gets lost.
    _OVSCAN_DIRECT_MAX = (1000, 1000)

    def _ovscan_busy_check(self) -> bool:
        if self._ovscan_busy:
            self._ovscan_status("Still reading the previous capture…")
            return True
        return False

    def _ovscan_open_image(self):
        from tkinter import filedialog
        from image_source import IMAGE_TYPES, ImageSourceError, load_image_file
        if self._ovscan_busy_check():
            return
        win = self._ovscan_get_window()
        path = filedialog.askopenfilename(parent=win.win, title="Open screenshot",
                                          filetypes=IMAGE_TYPES)
        if not path:
            return
        try:
            rgb = load_image_file(path)
        except ImageSourceError as exc:
            self._ovscan_status(str(exc), "#ff4444")
            return
        self._ovscan_use_image(rgb)

    def _ovscan_paste(self):
        """Ctrl+V / Paste: an image is scanned, text is imported as a table."""
        from image_source import ImageSourceError, clipboard_image
        if self._ovscan_busy_check():
            return
        image_error = ""
        try:
            rgb = clipboard_image()
        except ImageSourceError as exc:
            rgb, image_error = None, str(exc)
        if rgb is not None:
            self._ovscan_use_image(rgb)
            return
        try:
            text = self.root.clipboard_get()
        except Exception:
            text = ""
        if text and text.strip():
            self._ovscan_import_text(text, "the clipboard")
            return
        self._ovscan_status(image_error or "The clipboard holds no screenshot "
                            "and no table text.", "#ff8c00")

    def _ovscan_use_image(self, rgb):
        from overview_scan_ui import ImageCropDialog
        h, w = rgb.shape[:2]
        if w <= self._OVSCAN_DIRECT_MAX[0] and h <= self._OVSCAN_DIRECT_MAX[1]:
            self._ovscan_start_job("rgb", rgb, "Reading the screenshot…")
            return

        def done(crop):
            if crop is None:
                self._ovscan_status("Screenshot scan cancelled.")
                return
            self._ovscan_start_job("rgb", crop, "Reading the screenshot…")

        ImageCropDialog(self._ovscan_get_window().win, rgb, done)

    def _ovscan_import_table(self):
        from tkinter import filedialog
        if self._ovscan_busy_check():
            return
        win = self._ovscan_get_window()
        path = filedialog.askopenfilename(
            parent=win.win, title="Import a shared table",
            filetypes=(("Tables", "*.csv *.tsv *.txt"), ("All files", "*.*")))
        if not path:
            return
        try:
            with open(path, encoding="utf-8-sig", errors="replace") as f:
                text = f.read(2_000_000)
        except OSError as exc:
            self._ovscan_status(f"Could not read that file ({type(exc).__name__}).",
                                "#ff4444")
            return
        self._ovscan_import_text(text, "the file")

    def _ovscan_import_text(self, text, where):
        self._ovscan_get_window().show()
        self._ovscan_start_job("text", text, f"Importing the table from {where}…")

    def _ovscan_save_table(self):
        from datetime import datetime
        from tkinter import filedialog
        s = self._ovscan_session
        if not s.pilots and not s.unnamed:
            self._ovscan_status("Nothing to save yet: scan or import first.",
                                "#ff8c00")
            return
        win = self._ovscan_get_window()
        path = filedialog.asksaveasfilename(
            parent=win.win, title="Save the hostile table",
            initialfile=datetime.now().strftime("overview_scan_%Y%m%d_%H%M.csv"),
            defaultextension=".csv",
            filetypes=(("CSV (spreadsheets)", "*.csv"), ("Tab-separated", "*.tsv"),
                       ("Text (Discord block)", "*.txt")))
        if not path:
            return
        self._ovscan_write_table(path)

    def _ovscan_write_table(self, path):
        import os
        s = self._ovscan_session
        inc = not self._ovscan_cfg().get("hide_friendly", True)
        ext = os.path.splitext(path)[1].lower()
        if ext == ".tsv":
            text = ovs.table_tsv(s, inc) + "\n"
        elif ext == ".txt":
            text = ovs.table_discord(s, inc) + "\n"
        else:
            text = ovs.table_csv(s, inc)
        try:
            # newline="" keeps the CSV's own CRLF; utf-8-sig lets Excel read
            # accented names correctly.
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                f.write(text)
        except OSError as exc:
            self._ovscan_status(f"Could not save ({type(exc).__name__}).", "#ff4444")
            return False
        self._ovscan_status(f"Saved {len(s.table(inc))} pilots to "
                            f"{os.path.basename(path)}.", "#00ff88")
        return True

    # -- the job: pixels / image / text -> parsed rows -> ESI -> session --------
    def _ovscan_start_job(self, kind, payload, status):
        cfg = self._ovscan_cfg()
        self._ovscan_busy = True
        self._ovscan_status(status)
        try:
            auth = self._active_auth_for_intel() if cfg.get("resolve_esi") else None
            snapshot = dict(
                ships=self._ovscan_ship_index(),
                auth=auth,
                friendly_ids=set(getattr(self._standings_cache, "friendly_ids", ())
                                 or ()),
                own_ids=set(self._own_character_ids() or ()),
                want_esi=bool(cfg.get("resolve_esi")),
            )
        except Exception as exc:   # never leave every later capture "busy"
            log.warning("[ovscan] %s job setup failed: %s", kind, _where(exc))
            self._ovscan_failed("Reading that failed (see fctool.log).")
            return
        threading.Thread(target=self._ovscan_worker, args=(kind, payload, snapshot),
                         daemon=True, name="overview-scan").start()

    def _ovscan_worker(self, kind, payload, snap):
        """Daemon thread: OCR (or table parse) + ESI. Touches no ``self``
        state except ``_post_ui``."""
        from standings_cache import is_friendly
        t0 = time.monotonic()
        try:
            if kind == "text":
                parsed = ovs.parse_shared_table(payload, snap["ships"])
            else:
                import overview_ocr
                from screen_capture import looks_blank, to_rgb
                rgb = to_rgb(*payload) if kind == "pixels" else payload
                if looks_blank(rgb):
                    self._post_ui(self._ovscan_failed,
                                  "The image is blank. Is EVE in exclusive "
                                  "fullscreen, minimised, or moved? Use windowed "
                                  "/ fixed-window mode, or pick the region again.")
                    return
                lines = overview_ocr.shared_engine().read(rgb)
                parsed = ovs.parse_overview(lines, snap["ships"])
        except Exception as exc:
            from overview_ocr import OcrUnavailable
            if isinstance(exc, OcrUnavailable):
                self._post_ui(self._ovscan_failed, str(exc))
            else:
                log.warning("[ovscan] %s failed: %s", kind, _where(exc))
                self._post_ui(self._ovscan_failed,
                              "Reading that failed (see fctool.log).")
            return
        t_ocr = time.monotonic() - t0
        buckets, canonical, suspect, esi_note = {}, {}, set(), ""
        names = [r.name for r in parsed.rows if r.name and not r.name_truncated]
        if snap["want_esi"] and names:
            if snap["auth"] is None:
                esi_note = "no SSO character, names not checked"
            else:
                try:
                    buckets, canonical, _ids, suspect, _affs = resolve_names(
                        names, snap["auth"], snap["friendly_ids"],
                        snap["own_ids"], is_friendly)
                except Exception as exc:
                    log.warning("[ovscan] ESI check failed: %s", _where(exc))
                    esi_note = "ESI check failed"
        self._post_ui(self._ovscan_finish, parsed, buckets, canonical,
                      t_ocr, esi_note, suspect)
        # That result waits for nothing more: ask again what EVE did not answer.
        failed = [n for n, b in buckets.items() if b == "unknown"]
        if not failed or not _second_try_ok():
            return
        try:
            buckets, canonical, _ids, suspect, _affs = resolve_names(
                failed, snap["auth"], snap["friendly_ids"], snap["own_ids"],
                is_friendly)
        except Exception as exc:
            log.warning("[ovscan] second name check failed: %s", _where(exc))
            return
        # a suspect match (D4) stays unknown: this path cannot flag it
        got = {n: b for n, b in buckets.items() if b != "unknown" and n not in suspect}
        if got:
            self._post_ui(self._ovscan_more_answers, got, canonical)

    def _ovscan_failed(self, message):
        self._ovscan_busy = False
        self._ovscan_status(message, "#ff8c00")

    def _ovscan_finish(self, parsed, buckets, canonical, t_ocr, esi_note,
                       suspect=frozenset()):
        self._ovscan_busy = False
        s = self._ovscan_session
        stats = s.add(parsed)
        if buckets:   # clips ESI resolved are whole; the rest get "..."
            # a suspect match (D4) proves nothing: its clip stays cut off
            s.resolve_clipped(set(canonical) - set(suspect), checked=buckets)
            s.apply_standings(buckets, canonical, suspect)
        win = self._ovscan_get_window()
        win.render(s)
        if not parsed.rows:
            seen = (f" ({len(parsed.ignored)} non-pilot row(s) seen)"
                    if parsed.ignored else "")
            msg = (f"No pilot/ship rows found in that table.{seen}"
                   if parsed.mode == "import"
                   else f"No ships read{seen}. Is the region still over the overview? "
                        "'Pick region…' to redo it.")
            self._ovscan_status(msg, "#ff8c00")
            return
        what = "Import" if parsed.mode == "import" else "Capture"
        bits = [f"{what} {s.scans}: {stats['new']} new",
                f"{stats['updated']} already listed"]
        if stats["unnamed"]:
            bits.append(f"{stats['unnamed']} without a readable name")
        if stats["ignored"]:
            bits.append(f"{stats['ignored']} non-pilot row(s) skipped")
        unresolved = sum(1 for v in buckets.values() if v == "unresolved")
        if unresolved:
            bits.append(f"{unresolved} name(s) unknown to ESI (yellow)")
        aff_unknown = sum(1 for v in buckets.values() if v == "unknown")
        if aff_unknown:
            bits.append(
                f"ESI did not answer for {aff_unknown} pilot{'s' if aff_unknown != 1 else ''}"
            )
        doubtful = sum(1 for p in s.pilots     # friendlies are never yellow
                       if p.esi_suspect and p.last_scan == s.scans
                       and p.standing != "friendly")
        if doubtful:      # D4: a one-word match in an NPC corp
            bits.append(f"{doubtful} doubtful match(es) (yellow)")
        if esi_note:
            bits.append(esi_note)
        if parsed.mode != "import":
            bits.append(f"{t_ocr:.1f}s")
        text = ", ".join(bits) + "."
        if parsed.mode == "content":
            text += (" No header row in the capture, so the columns were "
                     "guessed. Include the header for exact reads.")
        self._ovscan_status(
            text, "#ff8c00" if (parsed.mode == "content" or aff_unknown) else "#00ff88"
        )

    # -- table edits -----------------------------------------------------------
    def _ovscan_clear(self):
        self._ovscan_session.clear()
        if self._ovscan_window is not None:
            self._ovscan_window.render(self._ovscan_session)
        self._ovscan_status("Cleared. The next capture starts a new list at #1.")

    def _ovscan_remove(self, numbers):
        self._ovscan_session.remove(numbers)
        self._ovscan_window.render(self._ovscan_session)
        self._ovscan_status(f"Removed {len(numbers)} row(s).")

    def _ovscan_rename(self, number, name):
        p = self._ovscan_session.rename(number, name)
        self._ovscan_window.render(self._ovscan_session)
        if p is None:
            return
        self._ovscan_status(f"#{p.number} renamed to {p.name}.")
        cfg = self._ovscan_cfg()
        auth = self._active_auth_for_intel() if cfg.get("resolve_esi") else None
        if auth is None:
            return
        friendly = set(getattr(self._standings_cache, "friendly_ids", ()) or ())
        own = set(self._own_character_ids() or ())
        typed = p.name

        def work():
            from standings_cache import is_friendly
            try:
                res = resolve_buckets([typed], auth, friendly, own, is_friendly)
            except Exception as exc:
                log.warning("[ovscan] ESI re-check failed: %s", _where(exc))
                return
            self._post_ui(self._ovscan_apply_recheck, *res)

        threading.Thread(target=work, daemon=True, name="overview-scan-esi").start()

    def _ovscan_more_answers(self, buckets, canonical):
        """EVE's answer to the second try."""
        self._ovscan_apply_recheck(buckets, canonical)
        if not self._ovscan_busy:       # else "Reading…" of the next capture
            n = len(buckets)
            self._ovscan_status(
                f"EVE answered for {n} more pilot{'s' if n != 1 else ''}.", "#00ff88")

    def _ovscan_apply_recheck(self, buckets, canonical):
        self._ovscan_session.apply_standings(buckets, canonical)
        if self._ovscan_window is not None:
            self._ovscan_window.render(self._ovscan_session)

    # -- clipboard / role tracker ---------------------------------------------
    def _ovscan_copy(self, text: str) -> bool:
        """The feature's one clipboard routine. ``update()`` makes the clipboard
        outlive a following focus switch to EVE on Windows (as Role Tracker's
        copy does)."""
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update()
            return True
        except Exception as exc:
            log.warning("[ovscan] clipboard failed: %s", _where(exc))
            return False

    def _ovscan_role_groups(self):
        out = []
        for slot in getattr(self, "_role_slots", None) or []:
            try:
                title = (slot["title_var"].get() or slot["letter_var"].get()
                         or "Role").strip()
                people = list(slot.get("people") or {})
            except Exception:
                continue
            if people:
                out.append((title, people))
        return out

    # -- global hotkey ----------------------------------------------------------
    def _ovscan_set_hotkey(self, combo: str):
        """Validate + store + (re)register. Returns an error sentence or None."""
        from hotkey_service import parse_hotkey
        combo = (combo or "").strip()
        if combo:
            try:
                parse_hotkey(combo)
            except ValueError as exc:
                return str(exc)
        cfg = self._ovscan_cfg()
        cfg["hotkey"] = combo
        self._save_config()
        return self._ovscan_restart_hotkey()

    def _ovscan_restart_hotkey(self):
        """(Re)start the global hotkey from config. Returns an error sentence
        or None. Its own ``HotkeyService``, separate from the preview one, so
        it works whether or not native previews are on."""
        from hotkey_service import HotkeyService, format_error, parse_hotkey
        self._ovscan_stop_hotkey()
        combo = self._ovscan_cfg().get("hotkey") or ""
        if not combo or sys.platform != "win32":
            return None if not combo else "global hotkeys need Windows"
        try:
            binding = parse_hotkey(combo)
        except ValueError as exc:
            return str(exc)
        svc = HotkeyService()
        svc.start({_HOTKEY_ID: binding})
        failures = getattr(svc, "failures", {}) or {}
        if _HOTKEY_ID in failures:
            svc.stop()
            return format_error(failures[_HOTKEY_ID])
        self._ovscan_hotkeys = svc
        self._ovscan_poll_after = self.root.after(_HOTKEY_POLL_MS,
                                                  self._ovscan_poll_hotkey)
        return None

    def _ovscan_poll_hotkey(self):
        svc = self._ovscan_hotkeys
        self._ovscan_poll_after = None
        if svc is None:
            return
        fired = False
        while True:
            try:
                svc.events.get_nowait()
            except Exception:
                break
            fired = True
        if fired:
            self._ovscan_capture(from_hotkey=True)
        self._ovscan_poll_after = self.root.after(_HOTKEY_POLL_MS,
                                                  self._ovscan_poll_hotkey)

    def _ovscan_stop_hotkey(self):
        if self._ovscan_poll_after is not None:
            try:
                self.root.after_cancel(self._ovscan_poll_after)
            except Exception:
                pass
            self._ovscan_poll_after = None
        svc, self._ovscan_hotkeys = self._ovscan_hotkeys, None
        if svc is not None:
            try:
                svc.stop()
            except Exception:
                pass

    def _ovscan_start(self):
        """Called once the UI exists: arm the saved hotkey, if any."""
        err = self._ovscan_restart_hotkey()
        if err:
            log.info("[ovscan] hotkey not registered: %s", err)
        self._intelflow_start()

    def _ovscan_shutdown(self):
        self._ovscan_stop_hotkey()
        self._intelflow_shutdown()


def _overlaps(a, b) -> bool:
    if not a or not b:
        return False
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah
