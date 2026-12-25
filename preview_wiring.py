"""FCTool / FCPilot shared FCPreview mixin (``PreviewWiringMixin``).

Pure code-move extraction from ``fc_gui.py`` (Part 6a of
``specs/2026-12-23-after-first-fleet-test.md``). Zero behavior change.
Never imports ``fc_gui``.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

import cycle_roles
import damage_flash
from esi_auth import IMPLANTS_SCOPE as _IMPLANTS_SCOPE
import eve_client_tracker
from eve_paths import gamelogs_dir_for, resolve_eve_logs_path
from eveo_tracker import preview_running, reset_process_cache
import ewar_state
import fit_models
import fleet_composer
import gamelog_monitor
import hotkey_service
import implant_reminder
import monitor_pin
import overlay_rules
import preview_band
import preview_layout
import preview_tile
from preview_tile import TileWindow
import tts_helper
from ui_helpers import (
    attach_tooltip,
    make_color_swatch,
    make_modal,
    normalize_hex_color,
    relift_topmost_tooltips,
)
from ui_theme import (
    BG_DARK,
    BG_ENTRY,
    BG_PANEL,
    BG_SELECT,
    FG_ACCENT,
    FG_DIM,
    FG_GREEN,
    FG_ORANGE,
    FG_RED,
    FG_TEXT,
    FG_WHITE,
)
import window_activator
import wine_detect
import x11_thumbs

log = logging.getLogger(__name__)


def _linux_status_text(backend, text: str) -> str:
    """Prefix `text` with the Linux/X11 helper state. No backend (every Windows
    run) returns `text` untouched. Total: a raising snapshot reads "unknown".
    ASCII prefix only."""
    if backend is None:
        return text
    try:
        snap = backend.supervisor.status_snapshot()
        state, last_error = snap.state, snap.last_error
    except Exception:
        state, last_error = "unknown", None
    text = "Linux/X11 previews (%s) - %s" % (state, text)
    if state == "failed" and last_error:
        text += " - " + str(last_error)[:80]
    return text


def _read_text_file_for_import(path: str) -> str:
    """Read a text file for one-time import (EVE-O config). Split out so tests
    can stub it without touching the real filesystem. EVE-O writes UTF-8."""
    with open(path, "r", encoding="utf-8-sig") as fh:
        return fh.read()


# FCPreview intel flash: how many GATE jumps out the flash reaches. 0 = the
# pilot's own system only (the pre-radius behaviour); the ceiling keeps the
# poller's BFS ball small and the alert meaningful.
_PREVIEW_INTEL_JUMPS_MAX = 7
_PREVIEW_INTEL_JUMPS_DEFAULT = 2


def _preview_intel_radius(cfg) -> int:
    """The intel-flash gate-jump radius from a preview config, clamped 0..7.

    ONE clamp for every consumer — the Tk-thread predicate, the poller's ball
    maintenance, and the settings write-back — because a Spinbox's from_/to
    bounds its ARROWS only (typed text reaches the var verbatim) and
    config.json is hand-editable. Anything unparseable falls back to the
    default rather than disabling the feature.

    OverflowError joins TypeError/ValueError in that same "unparseable ->
    default" bucket (2026-09-26 fix round): a hand-edited Infinity/-Infinity
    token survives json.load as a non-finite float, and int() of THAT raises
    OverflowError rather than ValueError -- previously uncaught, raising here
    at Settings-build time (this is also the intel-jumps Spinbox's seed) and
    on every subsequent poller/tick read. Deliberately NOT reusing
    damage_flash.finite_or here: finite_or would also catch a merely-HUGE but
    perfectly valid int (10**400) and divert it to the default (2) instead of
    the MAX (7) — but int() itself never raises on a big int (Python ints are
    arbitrary-precision), so that case already falls through to the clamp
    below unchanged, exactly like the existing 8->7 / 99->7 rows
    (test_intel_radius_helper_clamps_every_shape). Folding it into this
    except would make a hand-edited overflow and a merely-too-big value read
    identically, which they do not today."""
    try:
        radius = int(cfg.get("intel_flash_jumps", _PREVIEW_INTEL_JUMPS_DEFAULT))
    except (TypeError, ValueError, OverflowError):
        radius = _PREVIEW_INTEL_JUMPS_DEFAULT
    return max(0, min(_PREVIEW_INTEL_JUMPS_MAX, radius))


# Shown in the monitor-pinning dialog when the enumeration DEFERRED (Wine: the
# helper's X layout has not landed). ASCII only — this string reaches a Tk
# label and the log, and the console is cp1252.
PIN_LAYOUT_NOT_READY = "(Linux layout not ready - try again in a moment)"


def _preview_pin_monitors(win32, backend=None):
    """Enumerate monitors for ONE monitor-pin application.

    Windows: plain `monitor_pin.list_monitors` — `win32` is None and `backend`
    is None, so this is the old call with the old result.

    Under Wine `win32` is an `x11_thumbs.WineMonitorEnumerator`, which returns
    an EMPTY list with `last_reason` set when the X server's layout has not
    arrived yet (a pin onto a DPI-scaled rect resizes the client and corrupts
    its swapchain — a late pin is the cheap failure). Empty ⇒ every caller's
    existing "target monitor not present → no move, log only" invariant
    already declines to move; this adds the REASON to the log. The layout
    re-request is fire-and-forget and lands for the NEXT pin."""
    try:
        sup = getattr(backend, "supervisor", None)
        request = getattr(sup, "request_layout", None)
        if request is not None:
            request()
    except Exception:
        log.debug("[monitor-pin] layout re-request failed", exc_info=True)
    monitors = monitor_pin.list_monitors(win32)
    if not monitors:
        reason = getattr(win32, "last_reason", None)
        if reason:
            log.info("[monitor-pin] deferred: %s", reason)
    return monitors


# FCPreview major-implant icon: how often the ESI location poller re-asks
# /implants/ for ONE character. A pilot's head changes at a jump clone, not
# at poll cadence. 150s halves the old 300s latency to reflect a clone swap,
# sits just above ESI's ~2min server-side cache (so no wasted calls), and
# stays far under the per-character `char-detail` bucket (600 tokens / 15
# min) -- see _preview_implant_refresh, which stamps the ATTEMPT.
_PREVIEW_IMPLANT_REFRESH_S = 150.0
# A broken implants fetch breaks on every refresh for every character; one
# terse line at most this often while the fault persists (a healthy fetch
# re-arms the report). Same shape as _PREVIEW_FAST_DRAIN_LOG_EVERY_S.
_PREVIEW_IMPLANT_LOG_EVERY_S = 300.0

# Floor cadence of the Windows per-tick retop batch (uptime perf, 2026-09-17).
# `tile.retop()` is SetWindowPos(HWND_TOPMOST) and the batch used to run on
# EVERY 250 ms tick: six tiles = 24 desktop-compositor restacks per second for
# the whole session, which is the most plausible cause of the field report that
# the rest of the machine slowed down while FCTool was open. The batch now runs
# only when it can change anything (post-switch belt / foreground change / tile
# churn) plus this heartbeat, which keeps a worst-case burial self-healing
# within ~2 s instead of ~250 ms. The tooltip RELIFT stays unconditional — see
# _preview_native_tick_body.
_PREVIEW_RETOP_HEARTBEAT_S = 2.0


def _preview_alert_border(peak_hex, started, now, steady):
    """Pick this tick's damage/decloak border colour.

    Windows keeps the ~2 Hz pulse (`preview_tile.pulse_color`) unchanged.
    Under Wine (``steady`` True) the border holds at the flat PEAK colour
    instead: TileWindow.set_border() only skips its Tk `configure` call when
    the colour is UNCHANGED from the previous tick (its zero-write mirror),
    so a pulsing value forces a real write -- and therefore a repaint of the
    body frame -- every ~250 ms tick, which paints over the live X11 preview
    child for one frame each time (field-confirmed 4x/s black flash during
    damage/decloak alerts). A steady peak collapses those writes back down to
    one, the same as every other unchanged-value tick.
    """
    if steady:
        return peak_hex
    return preview_tile.pulse_color(peak_hex, now - started, 0.5)


class PreviewWiringMixin:
    """Shared FCPreview controller, layout, hotkey, monitor-pin, and settings UI mixin."""

    _OVERLAY_STALE_SECS = 300       # drop a CharState label after 5 min stale

    # ── Native preview hotkey responsiveness ───────────────────────────────
    # The native tick (250 ms with tiles, 2 s idle-probe) is far too coarse to
    # be a hotkey's only consumer: a press landed just after a drain waited a
    # whole period, so cycle latency was uniform [0, ~300 ms] (mean ~150 ms) and
    # a degenerate 2 s in the tiles-empty/clients-live case. A dedicated
    # lightweight drain loop runs at this cadence off the SAME published
    # `_preview_clients` snapshot (staleness bound: one tick — exactly what tile
    # clicks already tolerate). The tick-tail drain stays where it is.
    _PREVIEW_FAST_DRAIN_MS = 40
    # A drain that throws throws EVERY pass — at 40 ms that is ~22 tracebacks a
    # second, which buries the log it is trying to inform. First failure gets the
    # whole traceback; after that one terse line at most this often while the
    # fault persists. A healthy pass re-arms the full report.
    _PREVIEW_FAST_DRAIN_LOG_EVERY_S = 10.0
    # Same shape for the auto-fit pass: a permanently-broken tile (dead DWM
    # handle, destroyed Tk window) throws on EVERY pass, and the pass rides the
    # tick's %8 cadence — a full traceback every ~2 s, forever. First failure
    # gets the traceback; after that one terse line at most this often while the
    # fault persists. A fault-free pass re-arms the full report.
    _PREVIEW_FIT_LOG_EVERY_S = 30.0
    # How long a hotkey-driven switch stays "pending" (unconfirmed by the
    # foreground probe) and outranks that probe as the cycle anchor. Windows
    # applies SetForegroundWindow asynchronously — and outright denies it under
    # the foreground lock, where window_activator falls through to
    # SwitchToThisWindow — so GetForegroundWindow can keep naming the client we
    # just switched AWAY from. Anchoring on that stale reading re-targets the
    # same client and the press becomes a visible no-op. Long enough to cover a
    # denied/slow switch, short enough that a genuinely stuck one resolves back
    # to the shipped foreground-first behaviour within a beat.
    _PREVIEW_PENDING_SWITCH_S = 1.5
    # "_preview_switch_to was not handed a foreground sample" - distinct from
    # None, which is a sample that came back unknown.
    _PREVIEW_FG_NOT_SAMPLED = object()

    # ── Stranded-tile respawn ──────────────────────────────────────────────
    # A tile whose DWM attach raised (source window died between enumerate and
    # attach) is destroyed, and NOTHING used to bring it back: the client is
    # published into `_preview_clients` regardless, so `diff_clients` reports it
    # as `added` exactly once, ever. One transient failure therefore cost that
    # pilot their preview for the whole session — and if it hit every client the
    # controller sat on its 2 s idle-probe cadence with no tiles to speed it up.
    # The retry rides the existing tick (no second timer), spaced and bounded so
    # a genuinely dead window costs a handful of cheap attempts, not a spin.
    _PREVIEW_SPAWN_RETRY_EVERY = 4      # ticks between attempts (~1 s at 250 ms)
    _PREVIEW_SPAWN_RETRY_MAX = 3        # attempts before we give up on that hwnd

    # ── Character grouping (preview.char_accounts) ─────────────────────────
    # How many characters one account label may hold. Not a preference: an EVE
    # account holds exactly three characters, so a fourth member is a
    # mis-grouping — and the Characters pane refuses it rather than storing a
    # group that cannot exist in game. A hand-edited config with more is left
    # alone at load (house rule: never delete saved data; harmless anyway,
    # since only one character per account can be logged in at a time) — the
    # UI just will not grow it further.
    _PREVIEW_ACCOUNT_CAP = 3

    # Namespace for an ACCOUNT's saved geometry inside preview['layouts'] /
    # preview['sizes'], which are otherwise keyed by character. Two builders:
    # _preview_layout_key (every runtime read and drag write, and the slot the
    # heal fills) and _preview_seed_account_slots, which composes
    # "acct:<label>" keys itself when it seeds; keep the two in step. A
    # character key is a lowercased EVE name and can never contain a colon,
    # so every namespaced key ("acct:", "account:", "login:") is told apart
    # from a character by that colon alone (_preview_all_known_chars, the
    # slot heal).
    # "acct:<label>" = a slot keyed by a MANUAL account label (own or a
    # same-account sibling's), or, under the account_identity kill switch
    # only, by an observed account's display label (the legacy key).
    _PREVIEW_ACCOUNT_SLOT_PREFIX = "acct:"
    # "account:<id>" = the slot of an account known only by OBSERVATION (auto
    # slots). Keyed by the ground-truth account id, never by its display label:
    # that label (alias, else the last-active-character hint, else
    # "Account <id>") changes between sessions, and every change used to strand
    # the tile on a fresh empty slot. Cannot collide with "acct:" (different
    # text before the colon) or with a character (no colon in EVE names).
    _PREVIEW_ACCOUNT_ID_SLOT_PREFIX = "account:"

    # ── Native preview controller config ───────────────────────────────────
    _PREVIEW_DEFAULTS = {
        "mode": "off",              # "off" | "eveo_labels" | "native"
        "tile_w": 384, "tile_body_h": 216,
        "uniform_size": True,       # one resize applies to all tiles (EVE-O parity);
                                    # False → per-char cfg['sizes'] overrides apply
        # Auto-fit each tile's HEIGHT to its client's aspect ratio, so the video
        # exactly fills the body and the black letterbox bands above and below it
        # disappear (see preview_layout.fit_body_h).
        # DEFAULT ON (owner decision, 2026-09-13): fresh installs get no black
        # bars out of the box. REFINED same day: this default must reach only
        # setups that are NOT running native previews TODAY — an existing
        # user with native tiles up keeps their exact current behavior, and
        # everyone else (off/eveo_labels users, and brand-new installs) gets
        # the new default the moment they turn native previews on.
        # `_preview_migrate_fit_height_default()` (called once at startup,
        # before this default can ever materialize) does the actual
        # decision-preserving: for an existing config already in native mode
        # it pins whatever the box effectively read as before (True/False
        # left alone; absent -> False, the OLD default's value); for
        # off/eveo_labels/no-mode configs it writes True outright, because
        # any stored `false` there was `_preview_cfg()`'s OLD default being
        # persisted on every startup since v5.0.0 — never a choice made with
        # a native tile actually on screen. Gated on the `fit_height_migrated`
        # marker (same shape as `account_slots_migrated`) so it runs exactly
        # once; a config with no `preview` block at all (fresh install) is
        # left untouched and gets this default straight from `_preview_cfg()`
        # the first time anything reads it. Accepted edge: a user who
        # deliberately unticked Fit height in native mode and then switched
        # to off/eveo BEFORE upgrading gets True once on this migration and
        # can untick it again. The Settings "Fit height" CHECKBUTTON is the
        # toggle either way; ticking it fits everything NOW, after which
        # tiles that attach later fit themselves within ~2 s. Unticking it
        # stops the auto-fit and hands corner-dragged heights back (it was a
        # one-way door until then).
        "fit_height": True,
        "opacity_inactive": 0.85, "opacity_hover": 1.0,
        "layouts": {}, "sizes": {},
        "login_position": [5, 5],
        "lock_layout": False,
        "snap_enabled": False,      # snap previews to each other while dragging (feat/preview-snap)
        "snap": True, "grid": False, "grid_w": 100, "grid_h": 50,
        "hotkeys": {"focus": {},
                    "groups": [{"name": "All clients", "members": [],
                                "next": [], "prev": [], "order": []}],
                    "minimize_all": []},
        # Register the global hotkeys ONLY while an EVE client is the foreground
        # window (dynamic registration — see _preview_apply_hotkey_gate). OFF by
        # default and deliberately so: RegisterHotKey works from anywhere, and
        # some users press a focus key from the desktop precisely to jump INTO
        # EVE. Turning this on is a trade, not a free win.
        "hotkeys_eve_only": False,
        "hide_active": False, "hide_login": False,
        "hide_on_lost_focus": False, "hide_delay_ticks": 4,
        "disabled_chars": [],
        "minimize_inactive": False, "never_minimize": [],
        # Monitor pinning (monitor_pin.py): per-char {char_key: device|"none"} and
        # a global default device ("" = off). Empty → the feature is fully inert.
        "monitor_assignments": {}, "monitor_pin_default": "",
        # Character grouping: which EVE ACCOUNT each character belongs to, as
        # ONE flat {char_key: label} dict (char_key = the preview's normalized
        # lowercase name key). Labels are free text the user types in the
        # Characters pane ("Main account", "Alt 1"); blank/absent = ungrouped,
        # and a group exists exactly as long as some character names it.
        "char_accounts": {},
        # Major-implants icon on each tile's caption strip (tooltip: which sets
        # / mindlinks / hardwirings that pilot is flying with). Default ON: it
        # is informational, costs one gated ESI call per character per 300 s,
        # and is INERT for any character whose token predates the implants
        # scope — nothing appears until the owner re-authorises. Shares the
        # "Save my implants" DESIGNATION (config['implant_reminder']), not its
        # enabled flag: the icon works with the reminder switched off.
        "implant_icon": True,
        # Account slots: keep ONE preview position (and size) per ACCOUNT
        # instead of one per character, so logging an alt in on a window puts
        # its tile exactly where its main's was -- and a window sitting on the
        # character-select screen holds that spot. DEFAULT ON: a fresh user just
        # gets per-account positioning from the start. The flag changes what an
        # already-saved rect MEANS, so an existing config is NOT flipped
        # underneath the user -- a one-time startup migration
        # (_preview_migrate_default_slots) turns it on while ADOPTING the
        # current hand-placed grid into the account slots (via
        # _preview_seed_account_slots), so the grid never moves; the only
        # visible change is that login / character-select tiles now land on
        # their account's slot. _preview_layout_key is the one place it is read.
        "account_slots": True,
        # With account_slots on, ALSO route a character FCTool has only OBSERVED
        # onto an account (detected from the EVE client, never hand-labelled in
        # the Characters tab) into that account's slot -- through the read-time
        # effective view (_preview_effective_account_of) instead of the
        # manual-only map. DEFAULT ON: with the ground-truth account map an
        # observed grouping is reliable, so a detected alt shares its account's
        # slot without needing a hand label. The same one-time migration
        # (_preview_migrate_default_slots) flips this on for existing configs.
        # Inert unless account_slots is on -- _preview_layout_key reads it only
        # past that gate.
        "account_slots_auto": True,
        # ── Account identity (design §10) ───────────────────────────────────
        # Master switch for the ground-truth account<->character map
        # (eve_account.AccountMap): read each EVE client's OWN command line for
        # its account id, then label/position/cycle login tiles by account and
        # auto-fill the character grouping. DEFAULT ON (silent-on precedent:
        # intel radius, v4.7.0) — a fresh user just sees richer login captions.
        # It is ALSO the kill switch: OFF => no probing, no launcher-log reads,
        # every login identity stays "" (today's anonymous path) and the sidecar
        # is never touched — insurance against AV friction with the cross-process
        # command-line read (this box has AV history). This dict is the SINGLE
        # source of truth for the fallback; do not scatter the default elsewhere.
        "account_identity": True,
        # User-chosen display names per account, {"<account_id>": "<label>"}.
        # Values normalize like account labels (trim + collapse whitespace); an
        # account with no alias falls back to its last-active-char hint, then
        # "Account <id>". Empty by default.
        "account_aliases": {},
        "highlight_active": True, "highlight_color": "#00d4ff", "highlight_px": 3,
        "zoom_enabled": False, "zoom_factor": 2.0, "zoom_anchor": "nw",
        "captions": True, "labels_on_video": True, "show_location": True,
        # Where a tile draws its bottom text (label, location, decloak banner):
        # "caption" = strips below the video (every earlier build's layout),
        # "over_video" = a translucent band over the picture (preview_band;
        # Windows only). Read ONLY through _preview_text_band_wanted (rule in
        # preview_band): anything but the exact string "over_video" is
        # "caption", never written back. preview_band owns the colour default.
        "text_placement": "caption",
        "text_over_video_color": preview_band.TEXT_COLOR_DEFAULT,
        # 'Band background' (Text over video only): False = no band, the text
        # outlined on the video. Read ONLY through _preview_band_background_wanted:
        # only the exact False turns the band off.
        "text_band_background": True,
        "show_role_chip": True,
        "intel_flash": False, "intel_flash_color": "#ff3b30",
        "intel_flash_secs": 10, "intel_report_types": ["hostile"],
        # Gate-jump radius the intel flash reaches (direct stargates only —
        # never Ansiblexes). 0 = the pilot's own system, i.e. the original
        # behaviour; clamped 0.._PREVIEW_INTEL_JUMPS_MAX at every read.
        "intel_flash_jumps": _PREVIEW_INTEL_JUMPS_DEFAULT,
        "doctrine_tag_captions": True,       # caveat #4 (Task B1); UNREAD since the role label left the tile
        "damage_flash": True,                # caveat #3 / P1 (Task B6)
        # Since 2026-09-26 the mode gates NPC (orange) damage ONLY — player
        # damage always flashes red, in either mode. Default 'any' (log-only,
        # no HP/ESI gate): orange on ANY windowed NPC damage. 'threshold' keeps
        # the pct-of-reference behaviour for NPC damage but degrades to
        # any-damage when HP is unknown (never a silent no-flash).
        "damage_flash_mode": "any",
        "damage_flash_pct": 10, "damage_flash_window_s": 5,
        "damage_flash_cooldown_s": 3, "damage_flash_reference": "weakest",
        # Border colours: PLAYER damage (red) and NPC damage (orange; the
        # damage_flash_npc toggle gates it). damage_flash owns both hexes.
        "damage_flash_color": damage_flash.PLAYER_COLOR_DEFAULT,
        "damage_flash_npc": True,
        "damage_flash_npc_color": damage_flash.NPC_COLOR_DEFAULT,
        # EWAR icons (native only): a row of small static module icons over the
        # TOP-LEFT of each tile's video naming the INCOMING electronic- and
        # capacitor-warfare effects live on that character, read from that
        # char's OWN combat Gamelog. Ships ON -- it is an attention router, and
        # a tile showing nothing has to be trustable as nothing. A player-
        # sourced effect also reddens the border, gated by THIS key alone
        # (owner decision D8); NPC cap warfare never draws at all.
        # NO migration, and adding one would be wrong: _preview_cfg() fills an
        # absent key on its first read, so a brand-new default needs none (the
        # marker-gated dance is for CHANGING an existing default later).
        "ewar_icons": True,
        # ── Decloak alert (native only) ─────────────────────────────────────
        # When one of the user's own chars is decloaked (proximity or Mobile
        # Observatory), read from that char's OWN Gamelog, the tile flashes
        # yellow + shows a DECLOAKED hazard banner for decloak_flash_secs. The
        # spoken "Decloaked" cue is OFF by default (decloak_audio).
        "decloak_flash": True,               # visuals (yellow flash + banner)
        "decloak_audio": False,              # spoken "Decloaked" cue (off by default)
        "decloak_flash_secs": 10,            # how long the flash + banner hold
        "decloak_flash_color": "#ffcc00",    # hazard-yellow pulse peak
        # Gamelogs folder override (feat/gamelog-path): the Gamelogs directory the
        # damage-flash + decloak monitor reads. BLANK = auto-detect beside the
        # resolved Chatlogs folder (eve_paths.gamelogs_dir_for); a non-blank value
        # is an explicit user override that wins over auto-detection (for friends
        # whose Documents/OneDrive layout the auto-detect ladder misses).
        "gamelogs_path": "",
        # ── Linux (Proton/Wine) previews ────────────────────────────────────
        # Read ONLY when this process is running under Wine; on Windows all
        # three are inert. "auto" = start the native X11 helper when a Unix
        # python3 is reachable, "off" = never start it (stay on DWM and let the
        # tiles strand, which is today's Linux behaviour).
        "linux_backend": "auto",     # "auto" | "off"
        # Monitor-pin cross-check (Wine's monitor list vs the X server's own
        # geometry). "auto" = correct a DPI-scaled list and rebuild a
        # mismatched one; "off" = trust Wine's raw list (the escape hatch if
        # the correction itself ever misfires); "x11" = always rebuild from
        # the X outputs. Inert on Windows: the wrapper is only ever built
        # under Wine.
        "linux_monitor_check": "auto",   # "auto" | "off" | "x11"
        "linux_fps_cap": 30,         # per-thumbnail composite ceiling (damage-driven)
        "linux_heartbeat_ms": 500,   # unconditional recomposite; repairs Wine's
                                     # IncludeInferiors flushes over the child window
        # Keep-above kill switch. Wine upgrades a shown tile to a MANAGED X
        # window, and KWin/Mutter lift the ACTIVE fullscreen client above the
        # keep-above layer -- so the helper makes each tile a WM_TRANSIENT_FOR
        # child of the focused client, the one hint that crosses layers.
        # "auto" = on, "off" = spawn the helper with --no-transient. Inert on
        # Windows like the four above.
        "linux_transient_for": "auto",   # "auto" | "off"
        "linux_tile_nofocus": "auto",    # "auto" | "off" (no WM_TAKE_FOCUS on tiles)
    }

    def _preview_cfg(self):
        # Config is not deep-merged (house rule) — fill defaults per key.
        # NOTE: reference the defaults via the CLASS, not self — the unit tests bind
        # this method onto a bare SimpleNamespace host (house pattern; same reason
        # _overlay_poll_plan reads FCToolGUI._OVERLAY_LOCSHIP_EVERY at fc_gui.py:11152,
        # a class constant defined at :11141).
        cfg = self.config.setdefault("preview", {})
        migrated = "mode" in cfg
        # PV4: materialize a default ONLY on an actual miss. `setdefault(key,
        # json.loads(json.dumps(default)))` deep-copied all 52 defaults on EVERY
        # call because Python evaluates the argument eagerly — 272 µs/call vs
        # 5.5 µs, ~45 calls/s (this rides the 40 ms hotkey fast-drain pass), plus
        # ~2,300 objects/s straight to the GC. Which keys get filled, when, and
        # with what is UNCHANGED — including the per-key deep copy, so a caller
        # mutating a returned list/dict can never corrupt _PREVIEW_DEFAULTS.
        for key, default in PreviewWiringMixin._PREVIEW_DEFAULTS.items():
            if key not in cfg:
                cfg[key] = json.loads(json.dumps(default))
        if not migrated and self.config.get("overlay", {}).get("enabled"):
            cfg["mode"] = "eveo_labels"   # one-time legacy migration; sticky thereafter
        return cfg

    # ── Native preview controller (Task A8) ──────────────────────────────────
    def _preview_palette(self) -> dict:
        """Palette dict handed to each TileWindow (module color constants)."""
        return {
            "BG_PANEL": BG_PANEL, "BG_DARK": BG_DARK, "FG_TEXT": FG_TEXT,
            "FG_ACCENT": FG_ACCENT, "FG_DIM": FG_DIM,
        }

    def _preview_make_tile(self, char_key, x, y, w, body_h, src_hwnd=None):
        """Construct + place a real TileWindow. Injectable: the unit tests bind a
        recording factory over this name so no Tk/DWM window is ever created."""
        def _snap_others(h=src_hwnd):
            # OTHER preview tiles' current rects from the hwnd-keyed
            # _preview_tile_rects, self (this client's hwnd) excluded.
            rects = [r for k, r in self._preview_tile_rects.items() if k != h]
            # FC HUD tiles are snap neighbours too, and the registries stay
            # SEPARATE — they meet only here. tile_rects() reports FULL window
            # heights while preview's snap math re-adds its own STRIP_H to every
            # rect this provider returns, so the strip comes back off here.
            # Guarded on its own: a HUD fault costs the HUD's rects, never the
            # preview neighbours (provider isolation).
            try:
                rects.extend([(ix, iy, iw, ih - preview_tile.STRIP_H)
                              for (ix, iy, iw, ih)
                              in self._info_tiles.tile_rects()])
            except Exception:
                pass
            return rects

        tile = TileWindow(
            self.root, char_key, self._preview_palette(),
            # Thumbnail backend. None (Windows, and Wine with the helper off)
            # means dwm_thumbs' real DWM singleton -- the pre-feature path, byte
            # for byte. getattr, not a plain attribute read: several harness
            # hosts bind this method onto a SimpleNamespace that never ran
            # __init__.
            dwm=getattr(self, "_preview_thumb_backend", None),
            on_activate=lambda k, h=src_hwnd: self._preview_on_tile_activate(k, h),
            on_minimize=lambda k, h=src_hwnd: self._preview_on_tile_minimize(k, h),
            # Move/resize write-backs: pass the hwnd like activate/minimize/exclude
            # do (the by-hwnd invariant). Login windows all share char key "" so a
            # login tile's drag/resize is only addressable by hwnd; the handlers
            # resolve it to the client's IDENTITY (login:<id>) and persist its rect
            # under that per-account namespace. A logged-in char resolves to its
            # own key, so a real pilot's move/resize stays byte-identical.
            on_move_end=lambda k, x, y, h=src_hwnd: self._preview_on_tile_move_end(k, x, y, h),
            on_resize_end=lambda k, w, bh, h=src_hwnd: self._preview_on_tile_resize_end(k, w, bh, hwnd=h),
            # C4: Shift+Left. Pass the hwnd like activate/minimize do — login
            # windows all share char key "" so a login tile is only addressable
            # by hwnd (the by-hwnd invariant); _preview_on_tile_exclude resolves
            # it to the client's IDENTITY (login:<id>) so logins become excludable.
            on_exclude=lambda k, h=src_hwnd: self._preview_on_tile_exclude(k, h),
            on_switch_external=self._preview_on_tile_switch_external,  # C4: Ctrl+Shift+Left
            # Snap-to-neighbours provider (see _snap_others above):
            # _preview_tile_rects stores (x, y, w, body_h); the tile converts to
            # full window height before snapping.
            on_snap_others=_snap_others,
            # Snap-to-desktop-border provider: without it a neighbour parked at
            # the arrange origin (10 px in, inside the 12 px threshold) owns the
            # border's catch band and the screen edge is unreachable.
            on_snap_screens=self._preview_snap_screens,
            lock_layout=bool(self._preview_cfg().get("lock_layout", False)),
        )
        tile.place(x, y, w, body_h)
        return tile

    def _preview_snap_screens(self):
        """Desktop rects for edge-snapping as preview_layout (x, y, w, h) — the
        full bounds AND the work area (taskbar excluded) of every monitor, so a
        tile can flush against either. Read-only: enumeration only, no client
        window is touched.

        CACHED: a tile calls this on every drag-motion event, so the monitor
        enumeration must not run per mouse move. The TTL keeps a whole drag on
        one snapshot while still noticing a display hot-plug within a couple of
        seconds. Falls back to the single virtual-desktop rect when enumeration
        yields nothing (headless / non-Windows)."""
        ttl_s = 2.0
        now = time.time()
        cached = getattr(self, "_preview_snap_screens_cache", None)
        if cached is not None and 0 <= now - cached[0] < ttl_s:
            return cached[1]
        rects = []
        try:
            for mon in monitor_pin.list_monitors():
                for edges in (mon.rect, mon.work):
                    try:
                        left, top, right, bottom = edges
                        rect = (int(left), int(top),
                                int(right) - int(left), int(bottom) - int(top))
                    except (TypeError, ValueError):
                        continue
                    if rect[2] > 0 and rect[3] > 0 and rect not in rects:
                        rects.append(rect)
        except Exception:
            rects = []
        if not rects:
            rects = [self._preview_virtual_bounds_xywh()]
        self._preview_snap_screens_cache = (now, rects)
        return rects

    def _preview_virtual_bounds_xywh(self):
        """(bx, by, bw, bh) form of _virtual_screen_bounds(), for preview_layout's
        x/y/width/height rect convention (clamp_rect/clamp_visible/grid_arrange) —
        the win32-backed hook itself returns (x0, y0, x1, y1) edges. Mirrors the
        conversion _preview_arrange_ordered already does for the same reason."""
        try:
            x0, y0, x1, y1 = self._virtual_screen_bounds()
            bx, by = int(x0), int(y0)
            bw, bh = int(x1) - bx, int(y1) - by
        except Exception:
            bx, by, bw, bh = 0, 0, 1920, 1080
        return bx, by, bw, bh

    def _preview_clamp_saved_rect(self, rect):
        """Clamp a SAVED layout rect back into usability — onto the currently
        visible desktop so a restored tile never lands stranded on a
        disconnected/reconfigured monitor (preventive companion to the "Reset
        previews" button), AND up to the minimum tile size so a sub-minimum
        stored w/body_h never spawns a tile too small to see or grab. Shared by
        every consumer that resolves a persisted rect for placement —
        _preview_tile_rect's saved-layout branch (spawn) and
        _preview_rekey_tile (retitle).

        Returns (clamped_rect, changed); `changed` is True only when clamping
        actually altered the rect (position OR size), so callers gate a config
        write-back + save on a real correction, not on every placement —
        clamping is a rare recovery event, not a routine rewrite. The size is
        floored FIRST because clamp_visible's fallback pins by the rect's own
        w/h, so it must see the size the tile will really be."""
        x, y, w, h = rect
        cw, ch = preview_layout.clamp_size(w, h)
        cx, cy = preview_layout.clamp_visible(
            x, y, cw, ch, self._preview_virtual_bounds_xywh())
        return (cx, cy, cw, ch), (cx, cy, cw, ch) != (x, y, w, h)

    def _preview_tile_rect(self, client, cfg):
        """Resolve (x, y, w, body_h) for a NEW tile: saved layout for the char,
        else login-stack position for a login screen, else a default grid spawn.
        Never mutates saved layouts — EXCEPT to clamp one back onto the visible
        desktop when it has drifted off it entirely (see
        _preview_clamp_saved_rect); that rare recovery correction is the only
        case that persists a change here."""
        w, body_h = self._preview_resolve_size(cfg, client.key)
        layouts = cfg.get("layouts", {}) or {}
        # Position keys off IDENTITY, not key (design §9.1). A logged-in char
        # has identity == key, so this is byte-identical for real pilots; an
        # accounted login gets its own `login:<id>` saved-rect namespace, while
        # an unknown-account login has identity "" — the SAME argument the old
        # `client.key` ("" for every login) produced, so its saved-rect lookup
        # and the login-stack fallback below are unchanged bit-for-bit.
        lkey = self._preview_layout_key(client.identity)
        saved = layouts.get(lkey)
        if saved and len(saved) >= 4:
            # Saved rect carries its own w/body_h; under uniform_size the tick's
            # _preview_apply_tile_size re-places it at the global size next cycle.
            rect = (int(saved[0]), int(saved[1]), int(saved[2]), int(saved[3]))
            rect, moved = self._preview_clamp_saved_rect(rect)
            if moved:
                layouts[lkey] = [int(rect[0]), int(rect[1]),
                                 int(rect[2]), int(rect[3])]
                self._save_config()
            return rect
        if client.is_login:
            n = sum(1 for c in self._preview_clients.values() if c.is_login)
            base = tuple(cfg.get("login_position", [5, 5]))
            x, y = preview_layout.login_stack_pos(n, base)
            # The stack's base can itself be stranded (same disconnected-
            # monitor scenario) — clamp the computed position, but never
            # rewrite the saved login_position: it's a stack anchor/base for
            # every login tile, not a per-tile placement.
            x, y = preview_layout.clamp_visible(
                x, y, w, body_h, self._preview_virtual_bounds_xywh())
            return (x, y, w, body_h)
        # default spawn: cascade by current tile count so new clients don't stack
        idx = len(self._preview_tiles)
        return (10 + idx * 24, 10 + idx * 24, w, body_h)

    def _preview_style_tile(self, tile, ident, cfg, active=None):
        """Apply opacity + hover-zoom config and the active flag to one tile
        (Task C1). Guarded so recording fakes without these hooks stay no-ops.

        `ident` is the tile's IDENTITY (design §9.4), not its char key: for a
        logged-in char the two are equal so the exclusion-badge comparison below
        is byte-identical, while an accounted login tile (identity login:<id>)
        reflects its own cycle exclusion.

        `active` is the tick's hwnd-keyed answer to "is this the active client's
        tile?" (the foreground EVE client, else the last one activated through
        us, else `_preview_last_key`'s window). Passing it explicitly is what
        lets a LOGIN tile rest at hover opacity like any other active tile: a
        login identity is `login:<acct>` or "" and can never equal
        `_preview_last_key`, which is char-only by design. `active=None` (the
        default, used by the spawn path and by any host that has no tick answer
        yet) keeps the legacy identity-vs-`_preview_last_key` computation, so
        every other caller is unchanged."""
        conf_hover = getattr(tile, "configure_hover", None)
        if conf_hover is not None:
            # 2026-09-26 fix round: unlike tile_w/tile_body_h, opacity has no
            # boot-time heal anywhere (preview_layout.heal_preview_sizes only
            # touches size keys) -- a hand-edited opacity_inactive/opacity_hover
            # used to raise HERE every tick, inside the per-tile try, retiring
            # that one tile forever (the garbage is never written back). Same
            # policy as the Settings seed for this key (finite_or -> the
            # _PREVIEW_DEFAULTS value), so a garbage config now just renders at
            # the ordinary default instead of never rendering that tile at all.
            conf_hover(inactive=damage_flash.finite_or(
                           cfg.get("opacity_inactive", 0.85), 0.85),
                       hover=damage_flash.finite_or(
                           cfg.get("opacity_hover", 1.0), 1.0))
        conf_zoom = getattr(tile, "configure_zoom", None)
        if conf_zoom is not None:
            conf_zoom(enabled=bool(cfg.get("zoom_enabled", False)),
                      factor=float(cfg.get("zoom_factor", 2.0)),
                      anchor=str(cfg.get("zoom_anchor", "nw")))
        set_active = getattr(tile, "set_active", None)
        if set_active is not None:
            if active is None:
                active = bool(ident) and ident == self._preview_last_key
            set_active(bool(active))
        # caption-onvideo: push the on-video label style from config['overlay']
        # (color/font_size/anchor) so a freshly-spawned tile already matches the
        # saved settings; live edits go through _overlay_apply_style → all tiles.
        set_style = getattr(tile, "set_label_style", None)
        if set_style is not None:
            ocfg = self._overlay_cfg()
            # 2026-09-26 fix round: a hand-edited overlay.font_size now
            # SURVIVES the Settings build (see the seed fix a few thousand
            # lines below), which makes THIS read newly reachable with
            # garbage that used to be impossible to save in the first place
            # -- same per-tile-try failure mode as opacity_inactive above
            # (retires this one tile every tick, forever, since the garbage
            # is never written back). Same policy as the Settings seed:
            # finite_or -> the 11 default.
            set_style(color=ocfg.get("color", "#ffffff"),
                      size=int(damage_flash.finite_or(ocfg.get("font_size", 11), 11.0)),
                      anchor=ocfg.get("anchor", "top-left"))
        # 'Label text' switch: push the EFFECTIVE bottom-text layout (band or
        # strips). An unchanged call is one compare on the tile, and this runs
        # BEFORE the tick's compose pass, so the text moves in the same tick.
        # 'Band background' is pushed first (keep this order). It matters only
        # when BOTH keys change between two ticks on a tile that already shows
        # text: the band then comes up below already outlined - one sync, not a
        # dark-band sync then an outlined one. In the reverse case (both keys
        # change while LEAVING the band) the order costs one extra band sync
        # just before the band is destroyed - harmless. A spawned tile has no
        # text at its spawn-time style pass, so either order gives it one sync.
        set_bg = getattr(tile, "set_band_background", None)
        if set_bg is not None:
            set_bg(PreviewWiringMixin._preview_band_background_wanted(cfg))
        set_band = getattr(tile, "set_text_band", None)
        if set_band is not None:
            set_band(PreviewWiringMixin._preview_text_band_effective(
                cfg, getattr(self, "_preview_thumb_backend", None)))
        # EWAR icon row over the video. The tracker answers in ICON_ORDER, and
        # () is what CLEARS a row that is already drawn -- so the toggle going
        # off, a tracker-less host, and a LOGIN tile (no character, therefore
        # no gamelog) all push (), never "leave it alone". The tile's own
        # zero-write mirror makes the steady state free. `ident` is the char
        # key for a logged-in pilot and `login:<acct>` / "" otherwise, which is
        # the login test here: this method never receives a client object.
        # ONE clock reading: both reads prune what has expired by it, and two
        # could leave a drawn icon with no tooltip.
        set_ewar = getattr(tile, "set_ewar_icons", None)
        if set_ewar is not None:
            _ewar = getattr(self, "_preview_ewar", None)
            icons, tips = (), None
            if (_ewar is not None and ident and not ident.startswith("login:")
                    and PreviewWiringMixin._preview_ewar_on(cfg)):
                _now = time.monotonic()
                icons = _ewar.icons(ident, _now)
                tips = ewar_state.tip_texts(_ewar.icon_modules(ident, _now))
            set_ewar(icons, tips)
        # BUG B: keep the tile's lock_layout flag in lockstep with config so a
        # live toggle gates drag-moves without respawning the tile.
        set_lock = getattr(tile, "set_lock_layout", None)
        if set_lock is not None:
            set_lock(bool(cfg.get("lock_layout", False)))
        # Snap-to-neighbours: keep the tile's snap flag in lockstep with config
        # (same live-toggle-without-respawn contract as lock_layout).
        conf_snap = getattr(tile, "configure_snap", None)
        if conf_snap is not None:
            conf_snap(enabled=bool(cfg.get("snap_enabled", False)))
        # C4: keep the cycle-exclusion badge in sync (survives retire/respawn).
        set_excluded = getattr(tile, "set_excluded", None)
        if set_excluded is not None:
            set_excluded(bool(ident) and ident in self._preview_excluded)

    def _preview_spawn_tile(self, client):
        cfg = self._preview_cfg()
        x, y, w, body_h = self._preview_tile_rect(client, cfg)
        if client.hwnd in self._preview_tiles:
            # Precedence: saved layout, then the replaced tile's recorded rect
            # (the cascade counts tiles, which a replacement does not grow),
            # then cascade / login stack. Same saved test as _preview_tile_rect.
            saved = (cfg.get("layouts", {}) or {}).get(
                self._preview_layout_key(client.identity))
            prev = self._preview_tile_rects.get(client.hwnd)
            if prev is not None and not (saved and len(saved) >= 4):
                x, y, w, body_h = prev
        tile = self._preview_make_tile(client.key, x, y, w, body_h, client.hwnd)
        try:
            tile.attach_source(client.hwnd)
        except OSError:
            # Source vanished between enumerate and attach — drop the tile. The
            # tick will NOT bring it back on its own (the client is published
            # into _preview_clients either way, so it is never `added` again),
            # so book it for the bounded retry sweep instead.
            try:
                tile.destroy()
            except Exception:
                pass
            self._preview_note_stranded(client)
            return
        except BaseException:
            # Not stored, so nothing else could ever destroy it; the tick's
            # failure counting still sees the original error.
            try:
                tile.destroy()
            except Exception:
                pass
            raise
        # A tick that failed after spawning never published its clients, so
        # they are `added` again: retire the tile this slot already holds.
        # Only the window itself; the per-hwnd memory is the new tile's too.
        old = self._preview_tiles.get(client.hwnd)
        if old is not None and old is not tile:
            try:
                old.detach()
            except Exception:
                pass
            try:
                old.destroy()
            except Exception:
                pass
        self._preview_tiles[client.hwnd] = tile
        self._preview_tile_rects[client.hwnd] = (x, y, w, body_h)
        # Same evidence as the rekey path, and the one that actually fires for
        # the usual case: FCTool started while the clients were already logged
        # in never sees a login->character transition at all.
        self._preview_note_hwnd_account(client)
        # Seed the per-hwnd login-account tracker so the tick re-places this
        # login ONLY when its account later CHANGES (the AV-delayed resolve).
        # Seeding at spawn -- where the tile was just placed at this same
        # account's resolved rect -- keeps steady-state ticks zero-work.
        if getattr(client, "is_login", False):
            track = getattr(self, "_preview_login_acct", None)
            if track is not None:
                track[client.hwnd] = getattr(client, "account_id", None)
        retry = getattr(self, "_preview_spawn_retry", None)
        if retry:
            retry.pop(client.hwnd, None)               # attached → healthy again
        self._preview_style_tile(tile, client.identity, cfg)

    def _preview_note_stranded(self, client):
        """Book a client whose tile could not be created for a later attempt.

        The only path that BOOKS a client into `_preview_spawn_retry`; every
        other writer only removes (`_preview_spawn_tile` pops on a successful
        attach, `_preview_retry_stranded_tiles` drops entries whose client went
        away or healed, `_preview_teardown` empties the book). Counts the
        attempt, schedules the next one `_PREVIEW_SPAWN_RETRY_EVERY` ticks out,
        and drops the record with ONE log line once `_PREVIEW_SPAWN_RETRY_MAX`
        attempts are spent — a window that is genuinely gone must not be chased
        forever."""
        retry = getattr(self, "_preview_spawn_retry", None)
        if retry is None:
            retry = self._preview_spawn_retry = {}
        hwnd = getattr(client, "hwnd", None)
        if hwnd is None:
            return
        tries = retry.get(hwnd, (0, 0))[0] + 1
        limit = getattr(self, "_PREVIEW_SPAWN_RETRY_MAX",
                        PreviewWiringMixin._PREVIEW_SPAWN_RETRY_MAX)
        if tries >= limit:
            retry.pop(hwnd, None)
            log.warning("[preview] no tile for %s after %d attempts - giving up "
                        "until it relaunches",
                        getattr(client, "key", "") or "login window", tries)
            return
        every = getattr(self, "_PREVIEW_SPAWN_RETRY_EVERY",
                        PreviewWiringMixin._PREVIEW_SPAWN_RETRY_EVERY)
        retry[hwnd] = (tries, self._preview_tick_count + every)

    def _preview_retry_stranded_tiles(self, cur):
        """Re-attempt the spawn for clients booked by `_preview_note_stranded`.

        Rides the controller tick — no second timer. Entries for clients that
        went away, or that got a tile by some other route, are dropped; a
        successful spawn clears its own record."""
        retry = getattr(self, "_preview_spawn_retry", None)
        if not retry:
            return
        for hwnd in list(retry):
            client = cur.get(hwnd)
            if client is None or hwnd in self._preview_tiles:
                retry.pop(hwnd, None)                  # gone, or healed already
                continue
            _tries, due = retry[hwnd]
            if self._preview_tick_count < due:
                continue                               # backing off
            self._preview_spawn_tile(client)           # clears or re-books it

    def _preview_rekey_tile(self, old, new):
        """Same hwnd, changed title (login<->char or char rename). Re-key the tile
        and move it to the new key's saved layout if one exists (clamped onto
        the visible desktop — see _preview_clamp_saved_rect — so a retitle
        never restores a tile stranded on a disconnected monitor). Saved
        layouts of the OLD key are left untouched (foot-gun fix)."""
        # While the diff is STALE, _preview_clients is frozen at the snapshot
        # taken when EVE-O opened, so every title change of the whole session
        # arrives at once, possibly hours after the login. That is a hand-over
        # of already-logged-in clients, not an identity moment: never pin from
        # it (it would yank hand-placed windows). Unlike the one-shot resume
        # flag, this stays set until a tick PUBLISHES, so a resume tick that
        # raised before the publish cannot leak a late pin onto the next one.
        stale = getattr(self, "_preview_diff_stale", False)
        tile = self._preview_tiles.get(new.hwnd)
        if tile is None:
            self._preview_spawn_tile(new)
            # No tile to re-key (EVE-O open, the HWND-reuse guard, a per-tile
            # failure retire in the tick, a stranded spawn), but the
            # login->character retitle is still the identity moment the pin
            # keys on, and the pin moves the real client window, not the tile.
            # No-op for the login key, so char->login stays inert.
            if not stale:
                self._preview_maybe_pin_monitor(new)
            return
        # Learn the window's account BEFORE anything can fail below: this is
        # the login->character moment the whole char-select stickiness is
        # built on, and it costs nothing when the flag is off.
        self._preview_note_hwnd_account(new)
        try:
            tile.set_key(new.key)
            cfg = self._preview_cfg()
            if (not new.key
                    and cfg.get("account_slots", False)
                    and (getattr(self, "_preview_hwnd_account", None) or {})
                    .get(new.hwnd)):
                # Logged out to character select on a window whose account we
                # know: the tile HOLDS the account's spot rather than being
                # treated as a fresh login window. Returning here is the
                # guarantee -- no layout lookup, no re-place, and no future
                # login-stack step can reach past it. (_preview_maybe_pin_monitor
                # below is a no-op for the login key anyway.)
                return
            # Adopt the NEW identity's saved layout (design §9.1): login→char
            # keys off the char (identity == key, unchanged), while a
            # char→login logout the account-slots guard above did NOT hold now
            # keys off `login:<id>` for an accounted window, or "" for an
            # unknown one (identical to the old `new.key` for every login). The
            # login label itself is recomputed by the per-tick caption pass
            # (_preview_compose_captions), so no re-probe or re-caption here.
            lkey = self._preview_layout_key(new.identity)
            saved = (cfg.get("layouts", {}) or {}).get(lkey)
            if saved and len(saved) >= 4:
                r = (int(saved[0]), int(saved[1]), int(saved[2]), int(saved[3]))
                r, moved = self._preview_clamp_saved_rect(r)
                if moved:
                    cfg["layouts"][lkey] = [int(r[0]), int(r[1]),
                                            int(r[2]), int(r[3])]
                    self._save_config()
                tile.place(*r)
                self._preview_tile_rects[new.hwnd] = r
        except OSError:
            # Retire, book (so the bounded retry sweep brings the preview back
            # instead of it silently vanishing), then pin below.
            self._preview_retire_tile(new.hwnd)
            self._preview_note_stranded(new)
        # Monitor pinning: the login→character retitle is the exact moment the
        # pilot's identity becomes known, so resolve its monitor assignment and
        # move the real client window now. No-op for login windows (key "") and
        # for unassigned chars. Deliberately NOT done on plain spawn (a mid-session
        # FCTool restart must not yank windows the user hand-placed), nor on a
        # stale EVE-O resume diff (see `stale` above).
        if not stale:
            self._preview_maybe_pin_monitor(new)

    def _preview_retire_tile(self, hwnd):
        """Detach + destroy one tile. Saved layouts are NEVER cleared here."""
        self._preview_tile_rects.pop(hwnd, None)
        # The account memory is per-WINDOW and Windows recycles hwnds, so it
        # dies with the window it described -- a stale entry would hand the
        # next client to get this handle somebody else's slot.
        seen = getattr(self, "_preview_hwnd_account", None)
        if seen is not None:
            seen.pop(hwnd, None)
        # The login-account tracker is per-WINDOW too (same hwnd-recycle hazard):
        # forget it here so the next window to get this handle re-learns its own.
        la = getattr(self, "_preview_login_acct", None)
        if la is not None:
            la.pop(hwnd, None)
        # PV7: _preview_video_labels is hwnd-keyed like the two dicts around it
        # and was pruned only at teardown, so a retired client's composed label
        # lingered for the rest of the session (tests read this dict).
        self._preview_video_labels.pop(hwnd, None)
        tile = self._preview_tiles.pop(hwnd, None)
        if tile is None:
            return
        try:
            tile.detach()
        except Exception:
            pass
        try:
            tile.destroy()
        except Exception:
            pass

    def _preview_retire_all_tiles(self):
        for hwnd in list(self._preview_tiles):
            self._preview_retire_tile(hwnd)

    def _preview_switch_to(self, client, fg_before=_PREVIEW_FG_NOT_SAMPLED):
        """Foreground `client`, and (C3) minimize the PREVIOUS active client when
        `minimize_inactive` is on and that client isn't exempt. The single
        activation choke-point every switch path routes through (tile click,
        focus hotkey, cycle hotkey) so minimize-inactive is honored uniformly.

        The previous active client is the one at `_preview_last_key`; we minimize
        it only if it is a DIFFERENT, still-live client whose key is not in
        `never_minimize` (EVE-O PriorityClients parity). Activation itself is
        always via window_activator (the compliance choke-point) — focus APIs
        only. The FCTool process itself injects nothing into any EVE client; on
        Windows nothing is injected at all, and window_activator's module
        docstring covers the Wine helper's one pointer event (spec §4).

        Clears any pending hotkey-switch record: every switch arriving here
        SUPERSEDES it. A tile click is a mouse gesture the user watched land, so
        a keyboard record armed up to `_PREVIEW_PENDING_SWITCH_S` ago must not
        outrank it — that made the following cycle press a visible no-op (it
        re-targeted the client the keyboard had picked, ignoring the click).
        The hotkey path re-arms the record AFTER calling this, which is why the
        order in `_preview_hotkey_switch_to` is load-bearing.

        Issue 13: the active highlight follows the switch AT ONCE - this arms
        `_preview_fresh_switch` for the tick's resolver and repaints the active
        state itself instead of waiting up to a tick. `fg_before` lets a caller
        that already sampled the foreground (the hotkey path) hand its reading
        in, so no path reads it twice; None = "sampled, unknown"."""
        self._preview_pending_switch = None
        if fg_before is PreviewWiringMixin._PREVIEW_FG_NOT_SAMPLED:
            # One read-only GetForegroundWindow, taken before anything below
            # (minimize-inactive included) can move the foreground.
            fg_before = PreviewWiringMixin._preview_probe_foreground(self)
        cfg = self._preview_cfg()
        prev_key = self._preview_last_key
        prev_other = None
        if (cfg.get("minimize_inactive", False)
                and prev_key and prev_key != client.key
                and prev_key not in set(cfg.get("never_minimize", []))):
            pool = getattr(self, "_preview_all_clients", None) or self._preview_clients
            for other in pool.values():
                if other.key == prev_key:
                    prev_other = other
                    break
        if not client.is_login:
            self._preview_last_key = client.key
        # ...and the highlight anchor, which DOES follow a login: the user just
        # asked for that window, so its tile is the active one until something
        # else takes the foreground. Keyed by hwnd because a login has no char
        # key; it also means the highlight survives the login->character
        # retitle (same window, same hwnd).
        self._preview_active_hwnd = client.hwnd
        # The probe may keep naming the client we are leaving for a moment (or
        # for good, when Windows refuses the switch): the tick's resolver
        # trusts this record over an UNCHANGED reading. ACCEPTED LIMIT: a
        # refused switch that never lands shows the highlight on the requested
        # tile for at most _PREVIEW_PENDING_SWITCH_S, then it returns to the
        # real foreground. An unknown reading (None / 0) arms nothing.
        self._preview_fresh_switch = (
            (client.hwnd, fg_before, time.monotonic()) if fg_before else None)
        # PREV-4: bring new client to front FIRST, then async-minimize the old one.
        window_activator.activate(client.hwnd)
        if prev_other is not None:
            window_activator.minimize(prev_other.hwnd)
        # ...and move the highlight NOW rather than on the next tick. Guarded as
        # a whole: a paint failure must never cost the retop below.
        try:
            PreviewWiringMixin._preview_repaint_active(self, cfg, client.hwnd)
        except Exception:
            log.debug("[preview] immediate highlight repaint failed",
                      exc_info=True)
        # BUG A (occlusion): the just-activated EVE client jumps to the top of the
        # z-order. Without an immediate re-assert the tiles vanish behind it for up
        # to one tick (~250 ms). Re-top every tile (and the overlay) ONCE right now
        # so they ride above the activated client instantly. retop() is pure
        # z-order (HWND_TOPMOST, SWP_NOACTIVATE|NOMOVE|NOSIZE) — no focus change,
        # so it never steals focus back from the client we just activated.
        for tile in list(self._preview_tiles.values()):
            try:
                tile.retop()
            except Exception:
                pass
        overlay = getattr(self, "_overlay", None)
        if overlay is not None:
            try:
                overlay.retop()
            except Exception:
                pass
        # Under Wine the tick's own per-tile retop batch is gated off (see
        # _preview_native_tick_body — KWin already keeps the override-redirect
        # tiles above the client, and restacking them 4x/s repaints black over
        # the X11 preview child). But the helper's _NET_ACTIVE_WINDOW
        # activation can still win the race and raise the just-activated
        # client back above a tile within the next tick or two. Re-arm the
        # tick's batch for a short belt so it heals that instead of leaving a
        # tile buried until the user's next switch.
        if getattr(self, "_preview_thumb_backend", None) is not None:
            self._preview_retop_until = time.monotonic() + 0.75
        # A live topmost tooltip was just re-topped over by that batch — put it
        # back on top (see ui_helpers.relift_topmost_tooltips).
        try:
            relift_topmost_tooltips()
        except Exception:
            pass

    def _preview_repaint_active(self, cfg, active_hwnd):
        """Issue 13: make `active_hwnd`'s tile the active one RIGHT NOW (resting
        opacity + border) and take both off whichever tile held them, instead
        of waiting up to 250 ms for the tick.

        Every SHOWN tile goes through the tick's own two setters - `set_active`
        and `_preview_paint_border`, the single owner of the border chain - so
        a live alert border keeps its tile and `highlight_active` off paints
        nothing, exactly as on a tick. Both are zero-write when unchanged; no
        window enumeration, disk or ESI. Left to the tick: a tile the hide
        rules withdrew last tick, a tile whose client is not published, and a
        tile that raises (retiring is the tick's job). Under `hide_active` the
        target's tile is about to be withdrawn, so nobody is painted active."""
        if cfg.get("hide_active", False):
            active_hwnd = None
        hidden = getattr(self, "_preview_last_hidden", None) or ()
        clients = self._preview_clients
        for hwnd, tile in list(self._preview_tiles.items()):
            client = clients.get(hwnd)
            if client is None or hwnd in hidden:
                continue
            try:
                set_active = getattr(tile, "set_active", None)
                if set_active is not None:
                    set_active(hwnd == active_hwnd)
                PreviewWiringMixin._preview_paint_border(
                    self, tile, hwnd, client, cfg, active_hwnd)
            except Exception:
                log.debug("[preview] immediate highlight repaint skipped "
                          "tile %r", hwnd, exc_info=True)

    def _preview_on_tile_activate(self, key, hwnd=None):
        # hwnd-first: login screens (title exactly "EVE") all share key ""
        # (eve_client_tracker.ClientWindow.key), so resolving by key alone
        # would activate whichever key=="" client happens to be first in
        # _preview_clients (a {hwnd: ClientWindow} dict) — not the one the
        # user actually clicked. The tile's hwnd (threaded through the
        # on_activate closure at tile-creation) disambiguates; fall back to
        # the key loop only when no hwnd is given or it isn't a live client.
        c = self._preview_clients.get(hwnd) if hwnd is not None else None
        if c is not None:
            self._preview_switch_to(c)
            return
        for c in self._preview_clients.values():
            if c.key == key:
                self._preview_switch_to(c)
                return

    def _preview_on_tile_minimize(self, key, hwnd=None):
        # Same key=="" collision as activate (see above) — hwnd-first here too.
        c = self._preview_clients.get(hwnd) if hwnd is not None else None
        if c is not None:
            window_activator.minimize(c.hwnd)
            return
        for c in self._preview_clients.values():
            if c.key == key:
                window_activator.minimize(c.hwnd)
                return

    def _preview_on_tile_exclude(self, key, hwnd=None):
        """Shift+Left on a tile: toggle that client's session-only exclusion from
        hotkey cycling (C4). Excluded IDENTITIES are skipped by the cycle drain
        (it passes live - excluded). Purely in-memory: nothing is written to
        config, so it resets each session. Pushes the strip badge to the tile.

        Keyed by IDENTITY (design §9.4), resolved hwnd-first: login windows all
        share char key "" (the same collision activate/minimize handle by hwnd),
        so a login tile is excludable only via its hwnd -> identity login:<id>.
        A logged-in char's identity IS its key, so an existing char exclusion is
        byte-identical and the legacy key-only call (hwnd=None) still works."""
        client = self._preview_clients.get(hwnd) if hwnd is not None else None
        ident = client.identity if client is not None else key
        if not ident:
            return
        if ident in self._preview_excluded:
            self._preview_excluded.discard(ident)
        else:
            self._preview_excluded.add(ident)
        excluded = ident in self._preview_excluded
        # Badge push, hwnd-first (a login "" would never match by identity==key).
        tile = self._preview_tiles.get(hwnd) if hwnd is not None else None
        if tile is None:
            for c in self._preview_clients.values():
                if c.identity == ident:
                    tile = self._preview_tiles.get(c.hwnd)
                    break
        if tile is not None and hasattr(tile, "set_excluded"):
            tile.set_excluded(excluded)

    def _preview_on_tile_switch_external(self):
        """Ctrl+Shift+Left on a tile: focus the last non-EVE, non-ours window the
        tick observed in the foreground (captured in _preview_last_external_hwnd).
        A no-op when nothing has been captured yet. Activation goes through
        window_activator (the compliance choke-point) — focus APIs only (spec §4)."""
        hwnd = self._preview_last_external_hwnd
        if hwnd:
            window_activator.activate(hwnd)

    def _preview_on_tile_move_end(self, key, x, y, hwnd=None):
        # Resolve the tile's IDENTITY — the handle its geometry is stored under
        # (design §9.1) — hwnd-first. Login windows all share char key "" (the
        # by-hwnd invariant, the same collision activate/exclude handle), so the
        # tile's client hwnd → its live ClientWindow → identity is the only way
        # to tell one login from another: login:<id> for an accounted login, the
        # char key for a logged-in pilot, "" for an unknown-account login. Without
        # a hwnd (direct-wired unit hosts) fall back to the key scan, which
        # reproduces the pre-identity behaviour exactly — a char key is unique and
        # an empty key early-returns just below.
        client = self._preview_clients.get(hwnd) if hwnd is not None else None
        if client is not None:
            ident = client.identity
        else:
            ident = key
            for c in self._preview_clients.values():
                if c.key == key:
                    client = c
                    break
        if not ident:
            return          # unknown login ("") / empty char key: nothing per-account to persist
        cfg = self._preview_cfg()
        w = cfg.get("tile_w", 384)
        body_h = cfg.get("tile_body_h", 216)
        # The live tile (for its true size) and the rect-registry entry both key
        # off the CLIENT hwnd — _preview_tile_rects / _preview_tiles are hwnd-keyed,
        # never identity-keyed (two same-account windows are two distinct tiles).
        rect_hwnd = client.hwnd if client is not None else None
        tile = self._preview_tiles.get(rect_hwnd) if rect_hwnd is not None else None
        if tile is not None:
            w = getattr(tile, "_w", w) or w
            body_h = getattr(tile, "_body_h", body_h) or body_h
        # Floor the size this write-back records. The move itself never changes
        # the size, but the value here is sourced from a tile mirror OR the cfg
        # fallback above, so flooring keeps the saved rect legal without adding
        # a second write path (this remains the ONE move write-back).
        w, body_h = preview_layout.clamp_size(w, body_h)
        cfg.setdefault("layouts", {})[self._preview_layout_key(ident)] = [
            int(x), int(y), int(w), int(body_h)]
        if rect_hwnd is not None:
            self._preview_tile_rects[rect_hwnd] = (int(x), int(y), int(w), int(body_h))
        self._save_config()

    def _preview_apply_tile_size(self, hwnd, tile, key, cfg):
        """If the tile's resolved (w, body_h) differs from what it currently shows,
        re-place it at its saved top-left with the new size. Called each tick so a
        global (uniform) size change or a per-char override reaches every live
        tile. Skips a tile mid-corner-resize so the drag isn't fought."""
        if getattr(tile, "_corner_resizing", False):
            return
        w, body_h = self._preview_resolve_size(cfg, key)
        rect = self._preview_tile_rects.get(hwnd)
        if rect is not None and len(rect) >= 4:
            x, y, cur_w, cur_body = int(rect[0]), int(rect[1]), rect[2], rect[3]
        else:
            x, y, cur_w, cur_body = 10, 10, None, None
        if cur_w == w and cur_body == body_h:
            return                                   # already the target size
        try:
            tile.place(x, y, w, body_h)
        except Exception:
            return
        self._preview_tile_rects[hwnd] = (x, y, w, body_h)

    def _preview_reposition_resolved_login(self, hwnd, client, cfg):
        """Re-place a LOGIN tile whose ground-truth account resolved AFTER the
        tile was already spawned — the AV-delayed-probe heal (design §6).

        A client launched while FCTool is already running can miss its whole
        probe burst (this box's AV can block the cross-process command-line read
        for a client's first ~minute), so it SPAWNS with account_id None ->
        identity "" -> the corner login-stack. When the probe later succeeds,
        `diff_clients` never re-keys the window (a login's `.key` stays ""
        through the None->id change, so there is no retitle event and nothing
        else moves the tile) and it is stranded in the corner. This notices the
        per-hwnd account_id transition and re-places the tile at
        `_preview_tile_rect`, which now resolves the login's real layout key:
        `login:<id>` (its own drag namespace) or, with account_slots on, the
        account's `acct:<label>` slot via the login bridge in
        `_preview_layout_key`.

        Change-gated: no work on the ticks where the account is unchanged
        (seeded at spawn, so steady state is a single dict compare). Login-only
        (the caller invokes it just for login tiles). The tile is fetched fresh
        and the WITHDRAWN-tile guard is honoured -- never `place()` a hidden
        tile (`place()` deiconifies, popping a withdrawn tile over the game;
        the transition is re-checked and healed once the tile is shown again).
        Mirrors spawn/rekey placement, which are both lock_layout-agnostic:
        healing an automatic mis-placement is not the user's drag, so
        `lock_layout` does not gate it. Every placement path updates
        `_preview_tile_rects` (invariant); the latch is written only after a
        successful place, so a placement fault re-tries next tick."""
        track = getattr(self, "_preview_login_acct", None)
        if track is None:
            return
        acct = getattr(client, "account_id", None)
        if track.get(hwnd) == acct:
            return                              # account unchanged: nothing to do
        tile = self._preview_tiles.get(hwnd)
        if tile is None:
            track.pop(hwnd, None)               # tile gone; forget the stale window
            return
        if getattr(tile, "_hidden", False):
            return                              # withdrawn -> never place() (retry when shown)
        rect = self._preview_tile_rect(client, cfg)
        tile.place(*rect)
        self._preview_tile_rects[hwnd] = rect
        track[hwnd] = acct                      # latch only after a successful place

    def _preview_resolve_size(self, cfg, key):
        """Resolve (w, body_h) for a char's tile. When uniform_size is True (EVE-O
        parity) every tile uses the GLOBAL tile_w/tile_body_h; when False, a
        per-char cfg['sizes'][key] override wins if present, else the global size.
        Never mutates cfg.

        THE size choke-point: every consumer that turns config into a tile's
        (w, body_h) — _preview_apply_tile_size's per-tick re-place, the spawn
        path in _preview_tile_rect, the reset button's login re-stack — comes
        through here, so flooring the result via preview_layout.clamp_size
        (the ONE definition, shared with preview_tile's drag paths) is what
        makes a sub-minimum stored size unable to reach a window. Clamping is
        idempotent, so a value that is already legal is returned untouched.

        2026-09-26 fix round, CORRECTED 2026-09-27: the pre-existing
        `int(...)` pre-cast on tile_w/tile_body_h is gone (raw garbage now
        reaches `clamp_size` -> `_floor_int` directly, the SAME
        garbage-to-MIN_TILE_W/MIN_TILE_BODY_H policy `preview_layout.
        heal_preview_sizes` already applies to these exact keys elsewhere —
        not `finite_or`, whose 384/216 fallback would have silently
        disagreed with the heal's own floor for the identical key). This is
        DEFENCE IN DEPTH, not a fix for a live-reachable crash: the only
        gateway to the tick that reaches this method is
        `_preview_enable_native`, and it unconditionally calls
        `preview_layout.heal_preview_sizes(self._preview_cfg())` (and
        `_save_config()`s the result) BEFORE its own trailing
        `self._preview_tick()` — so by the time any tile is ever placed,
        tile_w/tile_body_h are already sane. The prior round's docstring
        overstated this as "every tile fails every tick forever"; that
        fate belongs to opacity_inactive/opacity_hover instead (see
        `_preview_style_tile`), which have no equivalent boot-time heal
        anywhere. The guard here protects a hypothetical future caller that
        reaches this choke point without going through that heal, not
        today's actual boot path."""
        gw = cfg.get("tile_w", 384)
        gh = cfg.get("tile_body_h", 216)
        if cfg.get("uniform_size", True):
            return preview_layout.clamp_size(gw, gh)
        override = (cfg.get("sizes", {}) or {}).get(
            self._preview_layout_key(key))
        if override and len(override) >= 2:
            return preview_layout.clamp_size(override[0], override[1])
        return preview_layout.clamp_size(gw, gh)

    def _preview_on_tile_resize_end(self, key, w, body_h, hwnd=None, *, save=True):
        """Persist a finished tile resize (corner-hover OR the legacy Ctrl/L+R
        drag — both land here). Branches on uniform_size:
          - True  (EVE-O parity): update the GLOBAL tile_w/tile_body_h so the next
            tick re-places every tile at the new size. Per-char 'sizes' overrides
            are LEFT INTACT (house rule: never delete saved data) — they simply
            don't apply while uniform_size is on.
          - False: write ONLY cfg['sizes'][key] = [w, body_h]; the global size and
            every other tile are untouched.
        The char's saved layout rect (x,y,w,body_h) is updated in both cases so a
        respawn restores at the resized dimensions.

        Under uniform_size this is the SECOND writer of cfg['tile_w'] — the
        Settings "Tile w" spinbox mirrors the same key — so it pushes the new width
        back into that mirror, which is what makes an on-screen resize show up in
        Settings in real time. Tk-thread only (the resize chain runs entirely on
        Tk), so no _post_ui marshalling is needed.

        `save=False` writes the config dict but skips `_save_config()`, for a
        CALLER THAT BATCHES. A human corner-drag is one call, so it keeps the
        default; the auto-fit pass calls this once per tile inside a single Tk
        tick and under `uniform_size` saves 2..N would re-serialize the whole
        config to disk to persist byte-identical global keys. It issues one
        save of its own at the end instead.

        `hwnd` is the tile's client hwnd, threaded from the on_resize_end closure
        (the by-hwnd invariant). It resolves the tile's IDENTITY — the key the
        layout/size is stored under — hwnd-first: login windows all share char
        key "" so a login tile's resize is only addressable by hwnd, and its rect
        persists under login:<id>. A logged-in char resolves to its own key
        (byte-identical). hwnd=None (the auto-fit pass, direct-wired hosts) falls
        back to the char key, which already IS the identity for a real pilot; an
        unknown-account login (identity "") early-returns, persisting nothing."""
        client = self._preview_clients.get(hwnd) if hwnd is not None else None
        ident = client.identity if client is not None else key
        if not ident:
            return          # unknown login ("") / empty char key: nothing per-account to persist
        cfg = self._preview_cfg()
        # Floor at the persistence boundary too. preview_tile's drag paths
        # already clamp through the same preview_layout.clamp_size, so this is
        # a no-op for a real gesture — but this method is the ONLY writer of
        # cfg['sizes'] and a co-writer of cfg['tile_w'], and neither may ever
        # receive a size a tile could not be seen at.
        w, body_h = preview_layout.clamp_size(w, body_h)
        if cfg.get("uniform_size", True):
            cfg["tile_w"] = w
            cfg["tile_body_h"] = body_h
            # Keep the Settings mirror + its apply-shadow on the live value. NOT
            # done when uniform_size is off: the resize went to a per-character
            # override there and the single global spinbox still represents the
            # global default. Guarded — pure test hosts have no Tk vars, and the
            # settings section may not be built yet.
            var = getattr(self, "_preview_tilew_var", None)
            if var is not None:
                try:
                    var.set(w)
                    shadow = getattr(self, "_preview_var_shadow", None)
                    if shadow is not None:
                        shadow["_preview_tilew_var"] = w
                except tk.TclError:
                    pass
            # …and the height box beside it. It DISPLAYS full height, so the
            # widget gets the converted number while the shadow keeps the STORED
            # body height — the unit _preview_apply_native_state diffs against
            # (via _preview_tileh_value). Mixing those two up is the whole reason
            # preview_layout.full_h exists.
            var_h = getattr(self, "_preview_tileh_var", None)
            if var_h is not None:
                try:
                    var_h.set(preview_layout.full_h(body_h, preview_tile.STRIP_H))
                    shadow = getattr(self, "_preview_var_shadow", None)
                    if shadow is not None:
                        shadow["_preview_tileh_var"] = body_h
                except tk.TclError:
                    pass
        else:
            cfg.setdefault("sizes", {})[self._preview_layout_key(ident)] = [
                w, body_h]
        # The POSITION this write-back preserves (a resize never moves a tile —
        # a corner grab that shifts the origin commits it through on_move_end
        # first, so the corrected origin is already visible here).
        #
        # Source it from `_preview_tile_rects`, the live registry every
        # tile-placement path updates, i.e. where the tile ACTUALLY is; fall back
        # to the saved layout rect, then to the spawn origin. cfg['layouts']
        # alone is NOT a sufficient source: a tile that has been spawned but
        # never MOVED has no entry there, so the bare (10, 10) fallback used to
        # persist a position the tile was never at. The live tile did not jump,
        # but the next FCTool start respawned it in the top-left corner and the
        # user's placement was silently gone. The (10, 10) fallback is kept for
        # the genuinely-unknown case — no registry entry either.
        layouts = cfg.setdefault("layouts", {})
        lkey = self._preview_layout_key(ident)
        # The live-tile hwnd whose on-screen rect this resize preserves. Only an
        # hwnd that still HAS a live tile may own a rect entry — a STALE entry is
        # an invisible snap magnet (and FC HUD merge candidate) parked at a dead
        # tile's position, the inverse face of the "every tile-placement path
        # updates _preview_tile_rects" invariant.
        if hwnd is not None:
            # Closure-supplied client hwnd (the by-hwnd path — a login's "" key
            # cannot disambiguate one login from another, so the key scan below
            # would pick the WRONG login). Honour it only while it still has a tile.
            rect_hwnd = hwnd if hwnd in self._preview_tiles else None
        else:
            # Legacy hwnd-None callers (the auto-fit pass, direct-wired hosts).
            # The fit pass calls this with `_preview_clients` one tick stale (it
            # is published at the END of the tick), so a client that restarted
            # this very tick still lists its RETIRED hwnd under the same char key
            # — and _preview_retire_tile has already popped that hwnd's rect.
            # Keep scanning past a dead hwnd so the live tile for the same key
            # still gets its rect (char keys are unique, so this stays correct).
            rect_hwnd = None
            for c in self._preview_clients.values():
                if c.key == key and c.hwnd in self._preview_tiles:
                    rect_hwnd = c.hwnd
                    break
        rect = self._preview_tile_rects.get(rect_hwnd) if rect_hwnd is not None else None
        if rect is not None and len(rect) >= 4:
            x, y = int(rect[0]), int(rect[1])
        else:
            prev = layouts.get(lkey) or [10, 10, w, body_h]
            x, y = int(prev[0]), int(prev[1])
        layouts[lkey] = [x, y, w, body_h]
        if rect_hwnd is not None:
            self._preview_tile_rects[rect_hwnd] = (x, y, w, body_h)
        if save:
            self._save_config()

    # 'Label text' switch readers: the pure rule lives in preview_band; only the
    # Wine probe stays here. Called class-qualified: no harness bind entry.
    @staticmethod
    def _preview_text_band_wanted(cfg):
        return preview_band.text_band_wanted(cfg)

    @staticmethod
    def _preview_text_band_supported():
        """False under Wine / Proton: the band is a Win32 layered window."""
        try:
            return not wine_detect.is_wine()
        except Exception:
            return False

    @staticmethod
    def _preview_text_band_effective(cfg, thumb_backend=None):
        # thumb_backend = the caller's _preview_thumb_backend (non-None = X11).
        return preview_band.text_band_effective(
            cfg, on_wine=not PreviewWiringMixin._preview_text_band_supported(),
            thumb_backend_is_none=thumb_backend is None)

    @staticmethod
    def _preview_band_background_wanted(cfg):
        """'Band background' - the ONE reader of preview.text_band_background:
        only the exact False means "no band" (text outlined on the video); any
        other value or type is today's band. Never raises, never writes."""
        try:
            return cfg.get("text_band_background") is not False
        except Exception:
            return True

    @staticmethod
    def _preview_expected_bottom_h(cfg, font_size, is_login=False,
                                   text_band=False):
        """The STEADY-STATE total height of a tile's bottom strips, derived from
        CONFIG — never sampled from a live tile.

        `text_band` is the EFFECTIVE 'Text over video' layout
        (_preview_text_band_effective): the text is drawn on a band over the
        picture then, no strip is carved out of the body, and the answer is 0.

        Sampling is the trap. `set_bottom_label("")` / `set_location_label("")`
        pack_forget their strip, so a tile's real `_bottom_h()` drops by ~20 px
        the moment a pilot docks (no ship, no system) and jumps back when they
        undock. A resizer that fitted against the live value would grow and
        shrink every tile on that churn and tear a butted grid apart. So the
        auto-fit asks "which strips does config say this pilot's tile SHOWS?"
        and sizes for that, whether or not they happen to be packed right now.

        The ship type (`labels_on_video`) and the system (`show_location`) share
        ONE line ('Jita · Onyx'), so EITHER flag - or both - contributes exactly
        one strip; neither contributes none. A LOGIN tile shows no line — the
        caption composer feeds login screens "" — so it expects 0 regardless of
        the flags. The strip's height comes from preview_tile's OWN formula
        (`strip_h_for`), never a re-typed 20, so a user who raised the overlay
        font size gets the taller strip accounted for.

        ACCEPTED IMPRECISION: preview_tile's `_fit_label_text` may auto-shrink
        the font on a narrow tile, and the setters additionally cap a strip at
        ~40% of the body — both make the real strip SMALLER. This estimate is
        therefore an UPPER bound, and such a tile keeps a few px of residual
        band. That is the deliberate trade: jitter-free beats pixel-exact."""
        if is_login or text_band:
            return 0
        # _PREVIEW_DEFAULTS is the SINGLE source of truth for what an absent key
        # means — read it rather than re-typing a literal. In production neither
        # fallback fires (_preview_cfg materializes both keys before anyone reads
        # them), but this subsystem has repeatedly shipped two readers of one key
        # disagreeing about its default, so the two strip-flag readers
        # (`_preview_compose_captions` is the other) now name the same source.
        # Referenced via the CLASS, not `self` — this is a staticmethod and the
        # unit tests call it unbound.
        _defaults = PreviewWiringMixin._PREVIEW_DEFAULTS
        if (cfg.get("labels_on_video", _defaults["labels_on_video"])
                or cfg.get("show_location", _defaults["show_location"])):
            return preview_tile.strip_h_for(font_size)
        return 0

    def _preview_fit_tile_heights(self, cfg, *, force=False, clients=None):
        """Resize live tiles to the height at which each client's video exactly
        fills the tile body — killing the black letterbox bands above and below
        it (the "black bars top and bottom" report). Returns True iff anything
        was actually changed.

        Per tile the target is `tile.fitted_body_h(bottom_h=<config-derived
        expectation>)`. A tile that answers **None** (no source attached, source
        size not queried yet, tile not placed yet) is SKIPPED — None means
        "leave it alone", never "shrink it to the floor".

        Under `uniform_size` every tile must share ONE height, so the targets
        are polled and the MOST COMMON wins; a tie goes to the LARGER value. A
        too-small uniform height pillarboxes everybody (black bars on the sides
        of every wider client); a too-large one costs a single tile one band.

        Persistence routes through `_preview_on_tile_resize_end`, the existing
        (and only) writer of cfg['sizes'] / co-writer of cfg['tile_w'] —
        so the global size, the per-char override, cfg['layouts'] and the
        Settings spinbox mirror all stay consistent with what the tiles show.
        Width is never touched.

        NO-OP CONTRACT: when every tile already resolves to its target this
        returns False having written nothing — no Tk call, no config key, no
        save. The subsystem's per-tick paths are zero-write on unchanged ticks
        and this one rides the tick, so it owes the same.

        `force` skips the `lock_layout` check: ticking the Settings checkbutton
        IS the user's explicit intent, while the automatic (per-tick) path must
        respect a locked layout like every other automatic mover. `clients`
        defaults to `self._preview_clients`; the tick passes the set it has just
        diffed, which is not published yet at the call site."""
        if not force and cfg.get("lock_layout", False):
            return False
        tiles = getattr(self, "_preview_tiles", None)
        if not tiles:
            return False
        live = self._preview_clients if clients is None else clients
        by_hwnd = {c.hwnd: c for c in live.values()}
        try:
            # OverflowError joins the tuple 2026-09-27: a hand-edited
            # Infinity/-Infinity now SURVIVES the Settings build (the seed
            # fix a few thousand lines below), which makes this cast
            # reachable with a non-finite float for the first time. THIS
            # try sits OUTSIDE the tick's per-tile try (it runs once, before
            # any tile is iterated) -- an uncaught raise here fails the
            # WHOLE tick, worse than one retired tile: after 5 consecutive
            # tick failures _preview_disable_session() turns native
            # previews off entirely. Keeping the existing fallback (11)
            # and the existing caught types; only widening what falls into
            # that same bucket.
            font_size = int(self._overlay_cfg().get("font_size", 11))
        except (TypeError, ValueError, AttributeError, OverflowError):
            font_size = 11
        # 'Text over video' carves no strip out of the body, so the fit expects
        # 0. Resolved once per pass, from CONFIG. A switch change forces no
        # pass: heights follow on this cadence, as with 'Show location'.
        text_band = PreviewWiringMixin._preview_text_band_effective(
            cfg, getattr(self, "_preview_thumb_backend", None))
        faults = [0]

        def _fault(exc, msg, hwnd):
            """Throttled per-tile fault report (the fast-drain guard's shape).

            A tile whose DWM handle died throws on every pass, and this pass runs
            every ~2 s for the rest of the session — unthrottled that is one full
            traceback per broken tile per 2 s, which buries the log it is trying
            to inform. First fault carries the traceback, then one terse line per
            _PREVIEW_FIT_LOG_EVERY_S while it persists."""
            faults[0] += 1
            now = time.monotonic()
            last = getattr(self, "_preview_fit_logged_at", None)
            every = getattr(self, "_PREVIEW_FIT_LOG_EVERY_S",
                            PreviewWiringMixin._PREVIEW_FIT_LOG_EVERY_S)
            if last is None:
                log.exception(msg, hwnd)
            elif (now - last) >= every:
                log.warning(msg + ": %s", hwnd, exc)
            else:
                return
            self._preview_fit_logged_at = now

        def _finish(result):
            """A pass that faulted nowhere re-arms the full traceback report."""
            if not faults[0]:
                self._preview_fit_logged_at = None
            return result

        # (hwnd, tile, key, w, target_body_h) for every tile that can answer.
        targets = []
        for hwnd, tile in list(tiles.items()):
            client = by_hwnd.get(hwnd)
            # `client.is_login` is redundant with `not client.key` TODAY (is_login
            # is char_name == "", key is the stripped-lowercased name, so the two
            # coincide) — deliberately kept: they are separate concepts that
            # merely agree, and stating both is the intent. Do not "simplify"
            # this into a coupling between them.
            if client is None or client.is_login or not client.key:
                continue                      # no client / login tile (key "")
            try:
                if getattr(tile, "_corner_resizing", False):
                    continue                  # never fight a live drag
                ask = getattr(tile, "fitted_body_h", None)
                if not callable(ask):
                    continue                  # a fake/legacy tile: nothing to ask
                # Per-tile truth: a band-faulted tile (text_band False) is back
                # on strips; a tile without the attribute follows the config.
                target = ask(bottom_h=self._preview_expected_bottom_h(
                    cfg, font_size, client.is_login,
                    text_band=text_band and getattr(tile, "text_band", True)))
                if target is None:
                    continue                  # undeterminable → leave it alone
                w, _cur = self._preview_resolve_size(cfg, client.key)
                targets.append((hwnd, tile, client.key, int(w), int(target)))
            except Exception as exc:
                # One bad tile must never abort the pass for the others.
                _fault(exc, "[preview] fit-height query failed for tile %r", hwnd)
        if not targets:
            return _finish(False)
        uniform = bool(cfg.get("uniform_size", True))
        if uniform:
            counts = collections.Counter(t[4] for t in targets)
            # most common wins; a tie goes to the LARGER height.
            best = max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
            targets = [(h, ti, k, w, best) for (h, ti, k, w, _t) in targets]
        pending = [t for t in targets
                   if self._preview_resolve_size(cfg, t[2])[1] != t[4]]
        if not pending:
            return _finish(False)             # already fitted → write nothing
        # `pending` IS the apply list in both modes. Under uniform_size every
        # entry in `targets` was just rewritten to the same `best`, and
        # _preview_resolve_size returns the one global height for every key —
        # so the filter above is the SAME predicate for every entry and `pending`
        # is all of `targets` or empty (empty returned on the line above). The
        # old `targets if uniform else pending` therefore never differed.
        changed = False
        for hwnd, tile, key, w, target in pending:
            # A WITHDRAWN tile must not be resized here: TileWindow.place()
            # deiconifies (clearing _hidden), so placing a hidden tile pops it
            # over whatever the user alt-tabbed to until the next tick re-hides
            # it — and under uniform_size one changed target re-places EVERY
            # tile, so it flashes all of them at once. The tick's own per-tile
            # loop already `continue`s for hidden tiles; this pass runs after it
            # and must honour the same rule. Skipping is safe: the tile keeps its
            # OLD _preview_tile_rects entry, so the first tick after it is shown
            # again sees the size mismatch and _preview_apply_tile_size re-places
            # it at the fitted size.
            if getattr(tile, "_hidden", False):
                continue
            try:
                # save=False: this pass calls the writer once per tile inside a
                # single Tk tick, and under uniform_size saves 2..N would each
                # re-serialize the WHOLE config (json.dumps + temp file +
                # os.replace under a lock, on the Tk thread, behind this box's
                # real-time AV filter) to persist byte-identical global keys —
                # only layouts[key] differs. ONE save at the end of the pass.
                self._preview_on_tile_resize_end(key, w, target, save=False)
                # Re-place NOW so the user sees the fit immediately instead of a
                # tick later. _preview_apply_tile_size cannot do this job here:
                # the resize write-back above has ALREADY put the target size in
                # _preview_tile_rects, so its "already the target size" guard
                # fires and it returns without placing anything. Hence the
                # explicit place — which, per the subsystem invariant, updates
                # _preview_tile_rects itself (EVERY tile-placement path must).
                rect = self._preview_tile_rects.get(hwnd)
                if rect is not None and len(rect) >= 4:
                    x, y = int(rect[0]), int(rect[1])
                else:
                    x, y = 10, 10
                tile.place(x, y, w, target)
                self._preview_tile_rects[hwnd] = (x, y, w, target)
                changed = True
            except Exception as exc:
                _fault(exc, "[preview] fit-height apply failed for tile %r", hwnd)
        if changed:
            # THE one whole-config write of this pass (see the save=False note
            # above). Gated on `changed`: a pass that placed nothing — every
            # pending tile hidden, or every apply thrown — wrote no cfg key
            # either, and the no-op contract owes it no save.
            self._save_config()
        return _finish(changed)

    def _preview_toggle_fit_height(self):
        """Settings "Fit height" CHECKBUTTON command: persist the flag through the
        standard native-row apply, and on an OFF→ON flip fit every live tile at
        once so ticking the box does something visible immediately.

        A Checkbutton and not the old one-shot Button because `fit_height` was a
        ONE-WAY DOOR: the only writer was `cfg["fit_height"] = True` and no UI
        path ever cleared it, so a user who pressed once could undo it only by
        hand-editing config.json — and while it was on, dragging a tile corner to
        change its HEIGHT silently reverted on the next auto-fit pass ~2 s later.
        Unticking now stops the auto-fit, and hand-dragged heights stick again.

        `force=True` on the ON flip: an explicit tick is the user's intent, so it
        works through `lock_layout` (which gates only the automatic per-tick
        path). The fit pass issues its own single save when it changes anything,
        and _preview_apply_native_state has already saved the flag itself."""
        cfg = self._preview_cfg()
        was = bool(cfg.get("fit_height", PreviewWiringMixin._PREVIEW_DEFAULTS["fit_height"]))
        self._preview_apply_native_state()   # writes fit_height + its shadow
        # Re-gate the Tile "h" Spinbox in BOTH directions: the fit pass owns tile
        # heights while the flag is on, so the box greys out; unticking hands it
        # back. One owner for that state (see _preview_sync_native_widgets).
        self._preview_sync_native_widgets()
        if bool(cfg.get("fit_height", PreviewWiringMixin._PREVIEW_DEFAULTS["fit_height"])) and not was:
            self._preview_fit_tile_heights(cfg, force=True)

    def _preview_toggle_account_slots(self):
        """Settings "Keep preview position per account" command: persist through
        the standard native apply (which ALSO seeds the slots on the OFF->ON
        edge), then re-gate the dependent "Auto-slot detected accounts" checkbox.

        Auto-slot does nothing while the master is off (`_preview_layout_key`
        returns before it reads the auto flag), so it greys out with the master
        and un-greys when the master comes back -- the same dependent-control
        shape as the Tile "h" Spinbox under "Fit height". One owner for that
        state lives in `_preview_sync_native_widgets`; this command is the hook
        that re-runs it live on the master's toggle (a plain
        `_preview_apply_native_state` command would persist the flag but leave
        the auto box stale until the next mode switch or rebuild)."""
        self._preview_apply_native_state()
        self._preview_sync_native_widgets()

    def _preview_probe_foreground(self):
        """The raw foreground hwnd via the injectable `_preview_foreground_hwnd`
        seam, or None when the hook is missing or the probe raises. Shared by the
        anchor and the pending-switch record so both read the SAME seam (a test
        host that fakes one automatically fakes the other)."""
        hook = getattr(self, "_preview_foreground_hwnd", None)
        if not callable(hook):
            return None
        try:
            return hook()
        except Exception:
            return None

    def _preview_anchor_key(self, by_key):
        """The char key a cycle press should start *from*.

        Prefer the REAL foreground window's client key when that hwnd is one of
        the tracked non-login clients in `by_key` — the user may have alt-tabbed
        between clients manually, moving focus out from under `_preview_last_key`
        (spec §3.3). Fall back to `_preview_last_key` when the foreground is
        unknown / 0 or is not a tracked client. A missing hook or a raising probe
        both resolve to the last-activated key, so pure test hosts and errored
        probes never crash the drain.

        DEBOUNCE (the "sometimes ignores a cycle" bug): the foreground probe is
        not a reliable answer immediately after WE asked for a switch. Windows
        applies SetForegroundWindow asynchronously, and under the foreground lock
        it denies it outright — window_activator then falls through to
        SwitchToThisWindow, which may land late or not at all. So a second cycle
        press arriving in the same drain batch (or the next tick) can still probe
        the client we switched AWAY from, re-anchor on it, and re-target the
        client we already picked: a press that visibly does nothing.

        So a hotkey-driven switch leaves a PENDING record — (key, the foreground
        hwnd as it read when we issued the switch, timestamp) — and that key
        outranks the probe while ALL of:
          * the record is younger than `_PREVIEW_PENDING_SWITCH_S`;
          * the probe answers at all, and still reads *exactly* what it read
            then (i.e. nothing has moved yet — neither our switch nor the user);
          * the switched-to client is still live.
        The moment the foreground reads ANYTHING else — our switch landing, or
        the user alt-tabbing somewhere of their own accord — the record is
        dropped and the shipped foreground-first behaviour resumes unchanged.
        That is the §3.3 guarantee: manual alt-tabs are never overridden, because
        an alt-tab necessarily moves the probe off the recorded value.

        An UNAVAILABLE probe (no win32 backend yet, or it raised) reads as
        "unknown", never as "unchanged" — hence the explicit `fg is not None`.
        Without it both reads are None, `None == None` is True, and the record
        would win the whole window on such a host even when the switch landed
        perfectly: a regression against the shipped last-key fallback rather
        than a fix for it."""
        fg = self._preview_probe_foreground()
        fg_key = None
        if fg:
            for key, client in by_key.items():
                if getattr(client, "hwnd", None) == fg:
                    fg_key = key
                    break
        pending = getattr(self, "_preview_pending_switch", None)
        if pending is not None:
            p_key, p_fg, p_ts = pending
            cap = getattr(self, "_PREVIEW_PENDING_SWITCH_S",
                          PreviewWiringMixin._PREVIEW_PENDING_SWITCH_S)
            # ACCEPTED LIMIT: `fg == p_fg` cannot tell "our denied switch never
            # landed" from "the user alt-tabbed away and back to the same window
            # inside the cap" — both read as unchanged. Bounded by the cap.
            if ((time.monotonic() - p_ts) <= cap
                    and fg is not None and fg == p_fg and p_key in by_key):
                return p_key            # our switch is still in flight — trust it
            # Confirmed, superseded by the user, expired, or its client died.
            self._preview_pending_switch = None
        if fg_key is not None:
            return fg_key
        return getattr(self, "_preview_last_key", "")

    def _preview_hotkey_switch_to(self, client):
        """`_preview_switch_to` for the HOTKEY paths only, plus the pending-switch
        record the cycle anchor debounces on (see _preview_anchor_key).

        The only path that ARMS `_preview_pending_switch` (every other switch
        CLEARS it — see _preview_switch_to). Deliberately NOT folded into
        `_preview_switch_to`: a tile click is a mouse gesture the user can see
        land, and the shipped foreground-first anchor stays authoritative for
        it — only a keyboard press can outrun the foreground probe.

        ORDER IS LOAD-BEARING: sample the foreground FIRST (the record must hold
        the value a subsequent stale read would return, i.e. the pre-switch one),
        then switch — which clears whatever record was there — and only then
        arm the new one. Arming before the switch would have the clear eat it.
        A login client (key "") gets no record, mirroring `_preview_switch_to`
        not clobbering the anchor."""
        key = getattr(client, "key", "")
        fg_before = self._preview_probe_foreground()
        # the sample is handed on so the switch does not read it a second time
        self._preview_switch_to(client, fg_before=fg_before)
        self._preview_pending_switch = (
            (key, fg_before, time.monotonic()) if key else None)

    def _preview_drain_hotkeys(self):
        """Drain the hotkey worker queue and act on each event. Focus APIs only —
        the compliance choke-point is window_activator; the FCTool process itself
        injects nothing into any EVE client, and on Windows nothing is injected
        at all (the Wine helper's one pointer event: see window_activator's
        module docstring; spec §4)."""
        svc = self._preview_hotkeys
        if svc is None:
            return
        # PV6: peek BEFORE building the per-key index. This runs ~25×/s off the
        # 40 ms fast drain and the overwhelmingly common outcome is "no events",
        # in which case the index (8 `key` property hits, each strip().lower(),
        # + 2 containers) is pure waste.
        #
        # This cannot add latency to a real keypress: Queue.empty() is a
        # non-blocking peek, and an event that lands just AFTER the check is
        # simply picked up by the next pass — exactly the same window as an event
        # landing just after today's drain loop breaks on queue.Empty. Tolerant
        # of a service whose events object has no empty() (never skips then).
        peek_empty = getattr(getattr(svc, "events", None), "empty", None)
        if peek_empty is not None and peek_empty():
            return
        live = list(self._preview_clients.values())
        by_key = {c.key: c for c in live if not c.is_login}
        # PREV-3: focus hotkeys resolve against ALL EVE clients (including unticked).
        all_live = list((getattr(self, "_preview_all_clients", None) or self._preview_clients).values())
        all_by_key = {c.key: c for c in all_live if not c.is_login}
        while True:
            try:
                hk_id = svc.events.get_nowait()
            except queue.Empty:
                break
            action = self._preview_hotkey_map.get(hk_id)
            if not action:
                continue
            kind = action[0]
            if kind == "focus":
                c = all_by_key.get(action[1])
                if c is not None:
                    # Hotkey path → records the pending switch so an immediately
                    # following cycle press anchors on where we are GOING, not on
                    # a foreground probe that has not caught up.
                    self._preview_hotkey_switch_to(c)   # C3: minimize-inactive aware
            elif kind == "cycle":
                _, group, direction = action
                cfg = self._preview_cfg()
                groups = cfg.get("hotkeys", {}).get("groups", [])
                if not (0 <= group < len(groups)):
                    continue                            # stale / out-of-range group → ignore
                g = groups[group]
                members = [str(m).strip().lower()
                           for m in g.get("members", []) if str(m).strip()]
                # Absent `mode` -> "chars": every group written before roles
                # existed keeps its exact shipped behaviour, zero migration.
                mode = str(g.get("mode") or "chars")
                if mode == "roles":
                    # ROLES ring (design §B3/§B6): computed AT PRESS TIME from
                    # the live clients' CURRENT hulls instead of read from a
                    # stored member list. Still the ONE resolution site — only
                    # the ring differs; the strict machinery below is shared
                    # verbatim, so exclusion/anchor/debounce behave identically.
                    #
                    # Cost is paid per press (N clients x criteria, N <~ 30) and
                    # never per tick.
                    members_snap, _unclassified = self._preview_role_members()
                    # tag_index comes from the CAPTION bundle (its memo, its
                    # invalidation key) so a Tag criterion and a doctrine-tag
                    # caption can never disagree about what a hull is. Guarded:
                    # a bundle fault costs the tags (Tag criteria then match
                    # nothing, the documented no-doctrine behaviour), never the
                    # press.
                    try:
                        tag_index = self._preview_caption_bundle()[1]
                    except Exception:
                        tag_index = {}
                    ring = cycle_roles.role_ring(
                        g.get("criteria"), members_snap, tag_index)
                    # A roles ring holds char keys only (a role needs a ship,
                    # and a login screen has none), but it resolves through the
                    # same identity map as the strict members path above — a
                    # char's identity IS its key, so this is that path with a
                    # computed order, and C4 exclusion still keys by identity.
                    by_identity = {c.identity: c for c in live if c.identity}
                    live_ids = set(by_identity) - self._preview_excluded
                    anchor = self._preview_anchor_key(by_identity)
                    nxt = preview_layout.cycle_next(
                        ring, anchor, live_ids, direction, strict=True)
                    c = by_identity.get(nxt)
                elif members:
                    # STRICT members-present path (design §9.4): resolve every
                    # member — a char key OR an acct:<id> token — against the LIVE
                    # IDENTITY map, so an accounted login screen (identity
                    # login:<id>) can be a member and a focused login anchors.
                    # acct:<id> -> the account's live char, else its login tile
                    # (char WINS); the resolver is pure and the engine unchanged.
                    # _account_map absent (synthetic tick-test host) or None
                    # (construction failed) -> char-only resolution, same path.
                    # C4 exclusion keys by IDENTITY here (char identity == key, so
                    # char exclusions are unaffected; this only ADDS login:<id>).
                    by_identity = {c.identity: c for c in live if c.identity}
                    live_ids = set(by_identity) - self._preview_excluded
                    amap = getattr(self, "_account_map", None)
                    char_for_account = (amap.char_for_account if amap is not None
                                        else (lambda _id: None))
                    resolved = preview_layout.resolve_cycle_members(
                        members, live_ids, char_for_account)
                    # Anchor as an IDENTITY: _preview_anchor_key is agnostic to
                    # what its map is keyed by (it matches the foreground hwnd and
                    # falls back to the char-key pending-switch record /
                    # _preview_last_key, both valid identities since a char's
                    # identity IS its key), so feeding it by_identity yields the
                    # foreground identity with the SAME debounce and NO second
                    # copy of that logic. The cycle-all branch below is untouched.
                    anchor = self._preview_anchor_key(by_identity)
                    nxt = preview_layout.cycle_next(
                        resolved, anchor, live_ids, direction, strict=True)
                    c = by_identity.get(nxt)
                else:
                    # Empty members → legacy cycle-all — UNCHANGED, byte-identical:
                    # char-only by_key, the same order/live_keys/key-anchor and
                    # by_key.get. Login screens never auto-join cycle-all; only an
                    # explicit acct:<id> member (above) brings one into a ring.
                    live_keys = set(by_key) - self._preview_excluded
                    anchor = self._preview_anchor_key(by_key)
                    order = g.get("order", [])
                    nxt = preview_layout.cycle_next(
                        order, anchor, live_keys, direction)
                    c = by_key.get(nxt)
                if c is not None:
                    self._preview_hotkey_switch_to(c)   # C3: minimize-inactive aware
            elif kind == "minall":
                cfg = self._preview_cfg()
                never = set(cfg.get("never_minimize", []))
                for c in by_key.values():
                    if c.key not in never:
                        window_activator.minimize(c.hwnd)

    def _preview_arm_fast_drain(self):
        """Arm the dedicated low-latency hotkey drain loop (idempotent).

        The tick-tail drain is NOT moved or removed — it must stay after the
        `self._preview_clients = cur` publish, because activation by key needs
        the just-diffed client set. This is a SECOND consumer of the same
        `HotkeyService.events` queue, which is exactly what a Queue is for: each
        event is handed to whichever consumer calls `get_nowait()` first, so a
        press is acted on once and once only, whoever gets there.

        Idempotent by construction (an already-armed loop returns immediately),
        so a re-enable or a repeated mode-set can never stack two loops."""
        if getattr(self, "_preview_fast_drain_after_id", None) is not None:
            return
        ms = getattr(self, "_PREVIEW_FAST_DRAIN_MS",
                     PreviewWiringMixin._PREVIEW_FAST_DRAIN_MS)
        try:
            self._preview_fast_drain_after_id = self.root.after(
                ms, self._preview_fast_drain_tick)
        except Exception:
            log.exception("[preview] could not arm the fast hotkey drain")
            self._preview_fast_drain_after_id = None

    def _preview_fast_drain_tick(self):
        """One pass of the fast drain loop: drain the hotkey queue, re-arm.

        Native mode only — `off` / `eveo_labels` (and a session disabled by
        repeated tick failures) return WITHOUT re-arming, so the loop dies with
        the mode even if a teardown ever failed to cancel it.

        Exception-guarded for BUG A parity: a drain that throws must cost one
        pass, never the loop. Losing the loop would silently strand every hotkey
        on the 250 ms/2 s tick cadence for the rest of the session.

        DELIBERATE: a queue-dependent fault absorbed here does NOT increment
        `_preview_tick_fails` (that counter belongs to the controller tick, whose
        own tail drain would see the same fault) — this loop logs instead, so a
        broken drain can never trip `_preview_disable_session` from here.
        Logging is throttled: the first failure carries the traceback, then one
        line per `_PREVIEW_FAST_DRAIN_LOG_EVERY_S` while it persists (~22 passes
        a second would otherwise flood the log); a healthy pass resets that."""
        self._preview_fast_drain_after_id = None
        if (self._preview_cfg().get("mode") != "native"
                or self._preview_disabled_session):
            return
        try:
            self._preview_drain_hotkeys()
        except Exception as exc:
            now = time.monotonic()
            last = getattr(self, "_preview_fast_drain_logged_at", None)
            every = getattr(self, "_PREVIEW_FAST_DRAIN_LOG_EVERY_S",
                            PreviewWiringMixin._PREVIEW_FAST_DRAIN_LOG_EVERY_S)
            if last is None:
                log.exception("[preview] fast hotkey drain pass failed")
                self._preview_fast_drain_logged_at = now
            elif (now - last) >= every:
                log.warning("[preview] fast hotkey drain still failing: %s", exc)
                self._preview_fast_drain_logged_at = now
        else:
            self._preview_fast_drain_logged_at = None   # healthy -> re-arm the report
        self._preview_arm_fast_drain()

    def _preview_cancel_fast_drain(self):
        """Stop the fast drain loop (teardown / mode switch). Safe to call when
        it was never armed."""
        after_id = getattr(self, "_preview_fast_drain_after_id", None)
        if after_id is not None:
            try:
                self.root.after_cancel(after_id)
            except Exception:
                pass
            self._preview_fast_drain_after_id = None

    @staticmethod
    def _preview_hotkey_bindings(hotkeys, live_keys):
        """Pure builder: turn the saved `hotkeys` config sub-dict into
        (bindings {id:(mods,vk)}, actions {id:action_tuple}, errors [str]).

        Each hotkey STRING (e.g. "F13", "Control+F9") is parsed via
        hotkey_service.parse_hotkey; a distinct sequential id (starting at 1,
        RegisterHotKey ids must be positive) is minted per binding. Invalid
        strings are collected into `errors` (never raised) and skipped, so one
        bad key never blocks the rest. `live_keys` is accepted for signature
        symmetry with the tick (focus rows are keyed by char, already lowercased
        in config); no filtering is done here — an unbound-but-saved focus key
        stays registered so it works the moment that client appears.

        Actions match the drain in _preview_drain_hotkeys:
          focus       -> ("focus", char_key)
          group next  -> ("cycle", group_index, +1)
          group prev  -> ("cycle", group_index, -1)
          minimize_all-> ("minall",)
        """
        hotkeys = hotkeys or {}
        bindings, actions, errors = {}, {}, []
        next_id = 1

        def _bind(text, action):
            nonlocal next_id
            if not text or not str(text).strip():
                errors.append("empty hotkey")
                return
            try:
                mv = hotkey_service.parse_hotkey(str(text))
            except ValueError as exc:
                errors.append(str(exc))
                return
            bindings[next_id] = mv
            actions[next_id] = action
            next_id += 1

        for char_key, text in (hotkeys.get("focus", {}) or {}).items():
            _bind(text, ("focus", char_key))
        for gi, group in enumerate(hotkeys.get("groups", []) or []):
            for text in (group.get("next", []) or []):
                _bind(text, ("cycle", gi, +1))
            for text in (group.get("prev", []) or []):
                _bind(text, ("cycle", gi, -1))
        for text in (hotkeys.get("minimize_all", []) or []):
            _bind(text, ("minall",))
        return bindings, actions, errors

    def _preview_restart_hotkeys(self):
        """(Re)register the global hotkeys from current config. Lazily creates
        the HotkeyService (native-only, one worker thread) and rebuilds the
        id->action map in lockstep with the (re)started bindings. Returns the
        service so the settings modal can read .failures for conflict display.

        Gate-aware: while `_preview_hotkeys_gated` is set (the "Hotkeys only
        while EVE is focused" gate is holding), the service is suspended FIRST,
        so the new set is remembered and nothing reaches the keyboard. That
        ordering is what stops a re-registration — a settings OK, a preset, a
        mid-session enable — from quietly handing the user's keys back to
        RegisterHotKey while they are typing in another application."""
        cfg = self._preview_cfg()
        live_keys = {c.key for c in self._preview_clients.values() if not c.is_login}
        bindings, actions, errors = self._preview_hotkey_bindings(
            cfg.get("hotkeys", {}), live_keys)
        self._preview_hotkey_map = actions
        gated = bool(getattr(self, "_preview_hotkeys_gated", False))
        svc = self._preview_hotkeys
        if svc is None:
            svc = self._preview_hotkey_factory()
            self._preview_hotkeys = svc
            # Armed BEFORE the very first start, so a session that BOOTS gated
            # never puts a single binding on the keyboard.
            if gated:
                svc.suspend()
            svc.start(bindings)
        else:
            if gated:
                svc.suspend()
            svc.restart(bindings)
        # Only ever resumes something the gate actually suspended (`suspended`
        # is False on a service that was never gated), so the ordinary path
        # registers exactly once, here, as it always did.
        if not gated and getattr(svc, "suspended", False):
            svc.resume()
        # Every registration path reports its own failures. This used to happen
        # only in the two settings dialogs' OK handlers, so the plain enable path
        # and the one-click preset threw `.failures` (and these parse errors)
        # away — a key that never registered stayed dead for the whole session
        # with nothing said in the log or the UI.
        self._preview_surface_hotkey_problems(svc, errors)
        return svc

    def _preview_apply_hotkey_gate(self, cfg, fg_info):
        """Suspend/resume every FCPreview hotkey per `hotkeys_eve_only`.

        THE PROBLEM: RegisterHotKey swallows a matched keystroke SYSTEM-WIDE.
        Bind Tab as a cycle key and Tab stops autocompleting in Discord — and
        declining to ACT on the WM_HOTKEY would not give the keystroke back,
        because the swallowing happens in the OS, before anything reaches us.
        The only real fix is dynamic registration: hand the keys back while EVE
        is not the foreground window, take them again when it is.

        The predicate rides the tick's OWN foreground sample — no second probe.
        `fg_info.active_hwnd` (see _preview_foreground_info) is set exactly when
        the foreground hwnd is one of THIS tick's tracked EVE clients, so the
        gate is one attribute read. Plain hwnd equality, no GA_ROOT walk: the
        same comparison already drives hide-active and the active-tile
        highlight, and EVE client hwnds arrive from EnumWindows already
        top-level (the reasoning is spelled out in _preview_is_client_focused).

        FAIL-SAFE DIRECTION: an unavailable, failed, or zero foreground probe
        reads as NOT-EVE, so the keys go back to whatever the user is really
        typing into. Consequence worth knowing: with this flag on and no working
        probe at all the hotkeys stay suspended — unticking the box is the way
        back, and that is the safe way round for a feature whose whole point is
        "stop swallowing my Tab".

        EDGE-TRIGGERED: a tick whose verdict matches the last one does nothing
        at all — no Tk call, no win32 call, no registration churn (the
        subsystem's zero-write rule). With the flag off the whole method is one
        dict lookup and one comparison, and a flag turned off WHILE suspended
        still resumes, so unticking the box can never strand dead keys.

        The resume goes through `_preview_restart_hotkeys` — the one
        registration choke point — so a key another application grabbed while we
        were suspended surfaces through `_preview_surface_hotkey_problems` just
        like the enable path's collisions. A suspend registers nothing, so it
        has nothing to surface."""
        eve_focused = getattr(fg_info, "active_hwnd", None) is not None
        want = bool(cfg.get("hotkeys_eve_only", False)) and not eve_focused
        # WINE DEBOUNCE (dead on Windows -- the backend is None there, so this is
        # one comparison). Wine's GetForegroundWindow reads 0 (or the previous
        # client) for a tick either side of every switch, so a single not-EVE
        # sample suspended and the next tick resumed EVERY hotkey on EVERY swap:
        # a real press then landed in the gap and did nothing. Under an X11
        # backend a SUSPEND therefore needs TWO consecutive not-EVE samples,
        # which costs at most one extra tick (<= 250 ms) before the keys go back
        # to the desktop. The RESUME stays single-sample, so the fail-safe
        # direction of this whole feature is unchanged, and the debounce is
        # skipped unless `want` is True -- unticking the box while suspended
        # still gives the keys back on the very next tick.
        if eve_focused:
            self._preview_gate_miss = 0
        elif want and getattr(self, "_preview_thumb_backend", None) is not None:
            # Clamped -- this is a "have we seen >=2 misses" latch, not a
            # counter anyone reads for its magnitude, and an unclamped miss
            # streak (e.g. hotkeys_eve_only left on for a whole idle session)
            # would otherwise grow without bound.
            self._preview_gate_miss = min(2, int(
                getattr(self, "_preview_gate_miss", 0)) + 1)
            if self._preview_gate_miss < 2:
                return
        if want == bool(getattr(self, "_preview_hotkeys_gated", False)):
            return
        # Recorded BEFORE the call: _preview_restart_hotkeys reads it to decide
        # whether to register, and a persistently failing service must cost one
        # log line per FLIP rather than one per tick forever.
        # ASYMMETRY, deliberate — do not "fix" it by moving the latch: a raising
        # RESUME self-heals (the flag already says un-gated, so the next
        # focus-loss/return round-trip re-registers, and unticking the checkbox
        # recovers immediately), while a raising SUSPEND leaves the keys
        # registered until the next round-trip. Latching after the call instead
        # would buy a per-tick retry at the price of a per-tick log flood, which
        # is the worse trade for a fault that has never been seen outside a
        # broken injected service.
        self._preview_hotkeys_gated = want
        try:
            if want:
                svc = self._preview_hotkeys
                if svc is not None:
                    svc.suspend()
            else:
                self._preview_restart_hotkeys()
        except Exception:
            log.exception("[preview] the EVE-focus hotkey gate could not %s",
                          "suspend" if want else "resume")

    def _preview_describe_hotkey_action(self, action):
        """One short ASCII label for a bound hotkey action.

        Feeds the log line and the settings status line, so it must stay plain
        ASCII (this box's console is cp1252 — a fancy dash in a log string prints
        a UnicodeEncodeError traceback). The two hotkey dialogs keep their own
        describers: they name groups out of their un-committed working copy,
        this one reads the persisted config."""
        if not action:
            return "hotkey"
        kind = action[0]
        if kind == "focus":
            return "focus %s" % (action[1],)
        if kind == "cycle":
            gi = action[1]
            groups = (self._preview_cfg().get("hotkeys", {}) or {}).get(
                "groups", []) or []
            name = None
            if 0 <= gi < len(groups):
                name = (groups[gi] or {}).get("name")
            return "cycle %s - %s" % ("next" if action[2] > 0 else "prev",
                                      name or "Group %d" % (gi + 1))
        if kind == "minall":
            return "minimize all"
        return "hotkey"

    def _preview_surface_hotkey_problems(self, svc, errors=()):
        """Log + show whatever went wrong registering the current bindings.

        Two sources, both previously silent outside the dialogs: `svc.failures`
        (RegisterHotKey said no — 1409 means another application already owns
        that combination) and the binding builder's rejected strings. Returns the
        message list so callers/tests need not re-derive it."""
        msgs = [str(e) for e in (errors or [])]
        failures = dict(getattr(svc, "failures", {}) or {})
        amap = getattr(self, "_preview_hotkey_map", {}) or {}
        for hk_id, code in failures.items():
            msgs.append("%s: %s" % (self._preview_describe_hotkey_action(
                amap.get(hk_id)), hotkey_service.format_error(code)))
        if msgs:
            log.warning("[preview] hotkey problems: %s", "; ".join(msgs))
        self._preview_set_hotkey_status(
            ("Hotkey problems - " + "  |  ".join(msgs)) if msgs else "")
        return msgs

    def _preview_set_hotkey_status(self, text):
        """Paint the hotkey diagnostic line under the hotkey buttons (same idiom
        as the Gamelogs source line). The text is retained on the instance so a
        problem found before the settings section exists still shows up when it
        is built; a no-op label is fine on hosts that never build the UI."""
        self._preview_hotkey_status = text or ""
        lbl = getattr(self, "_preview_hotkey_status_lbl", None)
        if lbl is None:
            return
        try:
            lbl.config(text=self._preview_hotkey_status,
                       fg=FG_ORANGE if self._preview_hotkey_status else FG_DIM)
        except tk.TclError:
            pass

    # ── Linux preview diagnostic (Wine only) ────────────────────────────────
    # Three thin seams around x11_thumbs' report builder: a Tk-thread starter,
    # a worker that does all the blocking work, and a Tk-thread presenter. The
    # split exists because the probe blocks for ~5 s inside the helper and the
    # readiness wait for up to 8 s more -- neither may ever run on the UI
    # thread. On Windows the button is never built, so none of this is reached.

    def _preview_linux_diag_start(self):
        """Button command: disable the button and run the diagnostic off-thread."""
        btn = getattr(self, "_preview_linux_diag_btn", None)
        if btn is not None:
            try:
                btn.config(state=tk.DISABLED)
            except tk.TclError:
                pass
        threading.Thread(target=self._preview_linux_diag_worker,
                         name="linux-preview-diag", daemon=True).start()

    def _preview_linux_diag_worker(self):
        """WORKER THREAD: collect facts, probe the helper, build the report.

        Touches NO Tk - it reads only `_preview_thumb_backend` and a snapshot of
        `_preview_clients` (both plain Python state) and hands the finished
        ASCII string back through the dispatcher. Registered in
        tests/test_no_worker_after.py::WORKER_METHODS. Total: any failure still
        posts a string, so the button is always re-enabled."""
        report = "Linux preview diagnostic failed - see fctool.log"
        try:
            facts = wine_detect.collect()
            be = getattr(self, "_preview_thumb_backend", None)
            clients = list(self._preview_clients.values())
            if be is not None:
                be.supervisor.wait_ready(8)
                probe = x11_thumbs.run_probe(be, clients, seconds=5)
                snap = be.supervisor.status_snapshot()
                rows = x11_thumbs.probe_clients(be, clients)
            else:
                probe, snap, rows = {}, None, None
            report = x11_thumbs.build_report(facts, snap, probe, clients=rows)
            log.info("[x11] diagnostic report:\n%s", report)
        except Exception:
            log.exception("[x11] diagnostic failed")
        self._post_ui(self._preview_linux_diag_show, report)

    def _preview_linux_diag_show(self, report):
        """Tk thread: clipboard + a read-only scrollable window, button back on.

        REFERENCE window, not a decision: `grab=False`, because ANY grab_set()
        deafens every FCPreview tile (map/preview.md)."""
        btn = getattr(self, "_preview_linux_diag_btn", None)
        if btn is not None:
            try:
                btn.config(state=tk.NORMAL)
            except tk.TclError:
                pass
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(report)
        except Exception:
            pass
        try:
            win = tk.Toplevel(self.root)
            win.title("Linux preview diagnostic")
            txt = scrolledtext.ScrolledText(
                win, width=92, height=30, font=("Consolas", 9),
                bg=BG_ENTRY, fg=FG_TEXT, insertbackground=FG_TEXT,
                wrap=tk.NONE)
            txt.pack(fill=tk.BOTH, expand=True, padx=8, pady=(8, 4))
            txt.insert("1.0", report)
            txt.config(state=tk.DISABLED)       # read-only; selection still works
            tk.Label(win, text="Copied to the clipboard - paste it into your reply.",
                     font=("Consolas", 9), fg=FG_DIM, bg=BG_DARK,
                     anchor=tk.W).pack(fill=tk.X, padx=8, pady=(0, 8))
            make_modal(win, self.root, grab=False)
        except Exception:
            pass

    def _preview_state_for(self, key):
        """Staleness-checked CharState for a client key (lowercased char name),
        or None. Native parallel of _overlay_state_for: the poller snapshot if
        present AND fresh (within _OVERLAY_STALE_SECS), else None so the caption
        falls back to a dim/unknown dot rather than showing stale info."""
        st = self._overlay_states.get(key)
        if st is not None:
            ts = self._overlay_state_ts.get(key)
            stale = getattr(self, "_OVERLAY_STALE_SECS",
                            PreviewWiringMixin._OVERLAY_STALE_SECS)
            if ts is not None and (time.monotonic() - ts) <= stale:
                return st
        return None

    def _preview_role_members(self):
        """`(member dicts, unclassified_count)` — the live snapshot a roles-mode
        cycle group is resolved against (design §B3).

        One member dict per live, keyed, CLASSIFIED client, shaped exactly as
        `cycle_roles.role_ring` (and `fleet_composer.pilot_matches` beneath it)
        expects. "Classified" = a fresh `CharState` with a truthy
        `ship_type_id`; anything else is counted in the second return value and
        dropped, because a pilot whose hull we cannot name has no role and must
        never be focused by "cycle Subcaps" (§10 row 7). Login screens are in
        NEITHER number — they were never candidates, so counting them as
        "without ship data" would be a false alarm in the dialog's match line.

        getattr-guarded end to end: the bare SimpleNamespace hosts the preview
        suites use may carry neither `_preview_clients` nor `_preview_state_for`,
        and both this and the cycle-groups dialog must still answer."""
        clients = getattr(self, "_preview_clients", None) or {}
        state_for = getattr(self, "_preview_state_for", None)
        if state_for is None:
            return [], 0
        members = []
        skipped = 0
        for client in list(clients.values()):
            if getattr(client, "is_login", False):
                continue
            key = getattr(client, "key", "") or ""
            if not key:
                continue
            try:
                state = state_for(key)
            except Exception:
                state = None
            if state is None or not getattr(state, "ship_type_id", 0):
                skipped += 1
                continue
            members.append({
                "name": key,
                "ship_type_name": getattr(state, "ship_type_name", "") or "",
                "ship_class": getattr(state, "ship_group", "") or "",
                "ship_type_id": getattr(state, "ship_type_id", 0) or 0,
                "is_capital": getattr(state, "is_capital", None),
            })
        return members, skipped

    def _preview_caption_parts(self, client, state, rules, overrides_norm,
                               role_chip, tag_index, doctrine_tag_captions):
        """Compose (name, dot_color, chip, tag_text) for one tile's caption.

        - Login clients render "login screen" with no status dot.
        - dot: green online, red offline, dim grey when unknown/stale (None state
          or None online).
        - name gains the ⚓ anchor glyph when the pilot is docked.
        - tag_text precedence (caveat #4): manual override > rule label >
          doctrine tag (first, sorted) > "". An empty-string override means
          "hide" and still wins.

        NOTE: the native compose pass (_preview_compose_captions) no longer draws
        the tag - it passes empty rules / overrides / tag index and
        doctrine_tag_captions=False, so the tag (4th member) is always "" there.
        The precedence below is kept (and tested) as a pure function.

        `overrides_norm` is the overlay overrides map with keys ALREADY stripped
        and lowercased. PV3: that normalization used to run here, i.e. once per
        tile per tick over the whole override map; it now rides the caption memo
        bundle in _preview_compose_captions (same invalidation key, so it is
        rebuilt exactly when the raw overrides can have changed).
        """
        if client.is_login:
            # Login tiles caption with the account LABEL when the client's
            # ground-truth account is known (design §9.1); otherwise the
            # anonymous "login screen", exactly as before. `account_id` rides
            # on the enriched client (Task 2, one tick seam); `_account_map`
            # may be absent on a synthetic tick-test host or None when its
            # construction failed — either degrades to "login screen"
            # (failure ladder §11). Tuple shape is unchanged.
            account_id = getattr(client, "account_id", None)
            amap = getattr(self, "_account_map", None)
            if account_id is not None and amap is not None:
                return (amap.label_for_account(account_id), None, "", "")
            return ("login screen", None, "", "")
        name = client.char_name
        if state is None or state.online is None:
            dot = FG_DIM
        elif state.online:
            dot = FG_GREEN
        else:
            dot = FG_RED
        if state is not None and state.docked:
            name = f"{name} ⚓"
        # tag precedence (caveat #4): manual override > rule label >
        # doctrine tag (first, sorted) > "". An empty-string override = "hide".
        key = client.key
        norm = overrides_norm or {}
        rule_label = overlay_rules.label_for(state, rules, {}) if state else ""
        hull_tags = (tag_index.get(state.ship_type_id)
                     if (state is not None and tag_index) else None)
        if key and key in norm:                       # 1: manual override wins
            tag = norm[key] or ""
        elif rule_label:                              # 2: rule label
            tag = rule_label
        elif doctrine_tag_captions and hull_tags:     # 3: doctrine tag (sorted)
            tag = sorted(hull_tags)[0]
        else:                                         # 4: nothing
            tag = ""
        return (name, dot, role_chip or "", tag)

    def _preview_caption_bundle(self):
        """`(doctrine, tag_index, rules, ocfg, overrides_norm)` — the caption
        pass's rarely-changing inputs, memoised on `_preview_caption_memo`.

        E3: the doctrine object, hull->tag index, overlay rules, overlay-config
        dict and overrides are "rarely-changing inputs" — rebuilding them every
        ~250 ms tick is waste. Memoise the bundle, keyed on a cheap O(1) signal:
          * the active-doctrine config value  -> catches doctrine switches;
          * self.fittings.revision()          -> catches ANY fit/doctrine edit
            (every mutator persists via FittingsStore.save(), which bumps it);
          * self._config_rev                  -> catches overlay rule/override
            edits (they persist via _save_config) and any other config change.
        Recompute only when that key changes, not per tick. A memo HIT returns
        the stored tuple itself, so a caller may compare identity.

        PV3: the bundle carries the overrides ALREADY NORMALIZED (keys stripped
        + lowercased) instead of raw. _preview_caption_parts used to rebuild
        that dict per tile per tick; it derives purely from the raw overrides,
        so it belongs to exactly this memo and inherits its (unchanged)
        invalidation key — no second memo, no new staleness class.

        SECOND CONSUMER (2026-08-29, design §B3): a roles-mode cycle group takes
        its `tag_index` from here. (It was once shared with the doctrine-tag
        caption, which no longer reaches a tile; the compose pass now reads only
        `ocfg` - the roles ring is the sole `tag_index` consumer.) That is the
        whole reason this block is a method — the memo attribute name, key and
        rebuild semantics are unchanged. Every edge is getattr-guarded (the `fittings` idiom this
        block already used) so a bare SimpleNamespace host answers with an empty
        bundle instead of raising."""
        store = getattr(self, "fittings", None)
        frev = store.revision() if store is not None else 0
        cfg_all = getattr(self, "config", None) or {}
        bundle_key = (cfg_all.get("fleet", {}).get("active_doctrine", ""),
                      frev, getattr(self, "_config_rev", 0))
        memo = getattr(self, "_preview_caption_memo", None)
        if memo is not None and memo[0] == bundle_key:
            return memo[1]
        doctrine_fn = getattr(self, "_active_doctrine_obj", None)
        doctrine = doctrine_fn() if callable(doctrine_fn) else None
        tag_index = fleet_composer.build_tag_index(doctrine, store)
        rules_fn = getattr(self, "_overlay_rules", None)
        rules = rules_fn() if callable(rules_fn) else []
        ocfg_fn = getattr(self, "_overlay_cfg", None)
        ocfg = ocfg_fn() if callable(ocfg_fn) else {}
        overrides_norm = {str(k).strip().lower(): v for k, v
                          in (ocfg.get("overrides", {}) or {}).items()}
        bundle = (doctrine, tag_index, rules, ocfg, overrides_norm)
        self._preview_caption_memo = (bundle_key, bundle)
        return bundle

    def _preview_compose_captions(self, cur):
        """Set each live tile's caption from its staleness-checked ESI state.
        Built once per tick: one caption bundle shared across all tiles.

        Two channels (caption-onvideo):
          - the STRIP (name + status dot + role chip) is gated by `captions`;
          - the ONE bottom line '<System> · <ShipType>' (e.g. 'Jita · Onyx'):
            the system is shown iff `show_location`, the ship type iff
            `labels_on_video`; an empty part is dropped, none hides the line.
            Joined by preview_tile.format_caption_line and pushed through
            set_bottom_label, which auto-fits the font to the tile width. The
            TILE decides where it is drawn: a strip below the video or, in the
            'Text over video' layout, its band over the picture - this pass
            calls the same setters either way and only picks the text colour.
            The role / activity label (rule, override, doctrine tag) is NOT
            drawn on the tile any more; the location setter is always fed ''
            so the second strip never shows."""
        cfg = self._preview_cfg()
        # Fallbacks come from _PREVIEW_DEFAULTS (the single owner), not literals:
        # `labels_on_video` used to fall back to False here while
        # _preview_expected_bottom_h fell back to True for the same key. Neither
        # is reachable in production (cfg came from _preview_cfg, which
        # materializes every key), but two readers disagreeing about one key's
        # default is the failure shape this subsystem keeps repeating.
        _defaults = PreviewWiringMixin._PREVIEW_DEFAULTS
        do_strip = bool(cfg.get("captions", _defaults["captions"]))
        do_video = bool(cfg.get("labels_on_video", _defaults["labels_on_video"]))
        do_location = bool(cfg.get("show_location", _defaults["show_location"]))
        # E3/PV3: the doctrine object, hull->tag index, overlay rules,
        # overlay-config dict and the NORMALIZED overrides are "rarely-changing
        # inputs" memoised on `_preview_caption_memo` — see
        # `_preview_caption_bundle` for the key and why the block is a method
        # (the roles-cycle ring shares its tag_index).
        # Only `ocfg` (the shared text style) is used here: the rule / override /
        # doctrine-tag label those other members feed is no longer drawn.
        (_doctrine, _tag_index, _rules, ocfg,
         _overrides_norm) = self._preview_caption_bundle()
        show_chip = bool(cfg.get("show_role_chip", True))
        # Bottom-text style (shared with the eveo overlay): config['overlay']
        # color + font_size. The tile draws the text on a strip BELOW its video
        # or ('Text over video') on its own band over the picture; no topmost
        # overlay is driven either way. On the band the text takes its OWN
        # colour key - resolved ONCE, outside the per-tile try, through
        # normalize_hex_color (never raises; garbage reads as the default) -
        # per tile, as in the fit pass: a band-faulted tile keeps the overlay's.
        overlay_color = ocfg.get("color", "#ffffff")
        band_color = None
        if PreviewWiringMixin._preview_text_band_effective(
                cfg, getattr(self, "_preview_thumb_backend", None)):
            band_color = normalize_hex_color(
                cfg.get("text_over_video_color"),
                preview_band.TEXT_COLOR_DEFAULT)
        try:
            # OverflowError joins the tuple 2026-09-27 (same reason as
            # _preview_fit_tile_heights's identical guard): a hand-edited
            # Infinity/-Infinity now survives the Settings build, and THIS
            # cast runs OUTSIDE the tick's per-tile try -- once, before any
            # tile is iterated -- so an uncaught raise here fails the WHOLE
            # tick, not one tile.
            bottom_size = int(ocfg.get("font_size", 11))
        except (TypeError, ValueError, OverflowError):
            bottom_size = 11
        # Decloak hazard banner: while a char's decloak window (edge-armed in
        # _preview_on_decloak) is live, its bottom line shows the DECLOAKED banner
        # INSTEAD of the normal '<System> · <ShipType>' text. Gated by decloak_flash.
        decloak_on = bool(cfg.get("decloak_flash", True))
        # Major-implants strip icon: the poller publishes the SUMMARISED verdict
        # per char key (_preview_implant_refresh); this pass only turns it into
        # tooltip copy. getattr-guarded for the bare SimpleNamespace hosts, and
        # a flag-off tick still pushes "" so a tile that already shows the icon
        # loses it the moment the user unticks the box.
        icon_on = bool(cfg.get("implant_icon", _defaults["implant_icon"]))
        implant_labels = getattr(self, "_preview_implant_labels", None) or {}
        now_mono = time.monotonic()
        for hwnd, client in cur.items():
            tile = self._preview_tiles.get(hwnd)
            if tile is None:
                continue
            state = None if client.is_login else self._preview_state_for(client.key)
            role_chip = self._preview_role_chip(client) if show_chip else ""
            # The 4th member (the role / doctrine-tag label) is never drawn:
            # empty rules / overrides / tag index and the tag toggle off make
            # it "" without the per-tile rule walk.
            name, dot, chip, _activity = self._preview_caption_parts(
                client, state, [], {}, role_chip, {}, False)
            try:
                bottom_color = (band_color if band_color is not None
                                and getattr(tile, "text_band", True)
                                else overlay_color)
                if do_strip:
                    tile.set_caption(name, dot, chip, "")
                # The ONE bottom line: '<System> · <ShipType>'. Each part is
                # gated by its own flag (show_location / labels_on_video); login
                # screens and pilots with no ESI state have neither → '' hides
                # the strip and the video reclaims the space. Pushed straight to
                # the tile's bottom strip (or band), which auto-fits the font; the
                # retired on-video path (DWM-occluded + laggy topmost overlay) is
                # no longer used.
                no_state = client.is_login or state is None
                ship_name = ("" if (no_state or not do_video)
                             else (state.ship_type_name or ""))
                system = ("" if (no_state or not do_location)
                          else (state.system_name or ""))
                text = preview_tile.format_caption_line(system, ship_name)
                self._preview_video_labels[hwnd] = text  # kept for tests/logging
                # The second (location) strip is retired: the system rides the
                # bottom line below. Pushing '' first means a strip left over
                # from the old two-strip layout is dropped before the bottom
                # line repaints, so it is never re-pinned under it.
                tile.set_location_label("")
                # DECLOAK banner overrides the bottom line while the window is
                # live (login screens never alert). Once it expires, the normal
                # branch below runs again and set_bottom_label repaints the panel
                # bg + label text (explicit restore in preview_tile) — no yellow
                # strip is left behind.
                dkey = client.key
                d_until = self._preview_decloak_until.get(dkey)
                decloak_live = (decloak_on and not client.is_login
                                and d_until is not None and now_mono < d_until)
                if decloak_live:
                    tile.set_bottom_alert(preview_tile.DECLOAK_BANNER_TEXT,
                                          bottom_size)
                elif do_video or do_location:
                    # (text may be '' - a pilot with no ship/system yet - which
                    # hides the strip; the style still rides along)
                    tile.set_bottom_label(text, bottom_color, bottom_size)
                else:
                    tile.set_bottom_label("")   # both flags off → hide the strip
                # Major-implants icon. A login screen has no character, so it
                # never carries one — and never reads a verdict published under
                # the shared login key "".
                labels = (() if (client.is_login or not icon_on)
                          else tuple(implant_labels.get(client.key) or ()))
                tile.set_implant_icon(
                    ("Major implants: " + " · ".join(labels)) if labels else "")
            except tk.TclError:
                pass

    def _preview_compose_video_labels(self, cur):
        """RETIRED (lag fix). The native activity label used to be drawn by a
        separate topmost, click-through OverlayWindow re-topped on every tick,
        which caused massive in-game FPS drops. The label now renders in each
        tile's BOTTOM STRIP (see _preview_compose_captions → tile.set_bottom_label),
        below the video - or, in the 'Text over video' layout, on that tile's
        own preview_band window, which is owned by the tile and never re-topped
        by us - so NO overlay is created or re-topped in native mode.

        This is a no-op kept so the native tick's call site never breaks. It must
        NEVER call _overlay_ensure_window() or overlay.set_labels() with native
        labels — the eveo_labels mode still owns the overlay legitimately, and any
        stale overlay from a prior eveo session is cleared by _preview_teardown /
        the mode switch (which pushes set_labels([]))."""
        return

    #: Fleet-role -> caption chip glyph. squad_member (and any unknown role)
    #: renders no chip so the common case stays clean.
    _PREVIEW_ROLE_CHIP = {
        "fleet_commander": "FC",
        "wing_commander": "WC",
        "squad_commander": "SC",
        "squad_member": "",
    }

    def _preview_role_chip(self, client):
        """Fleet-role chip text for a client: the pilot's LIVE fleet role from
        ESI, carried on the poller's CharState as `fleet_role` (set in
        _overlay_build_state from /characters/{id}/fleet/) and mapped to a short
        chip glyph.

        Deliberately NOT the saved fleet templates: a template slot says where a
        pilot is PLANNED to sit, not where they are, and the seeded "Default"
        template pins the primary character into a wing_commander slot — which
        showed that tile a permanent "WC" whether or not they were in a fleet.
        There is no template fallback for exactly that reason.

        Login screens, a missing or STALE state snapshot (_preview_state_for
        returns None past _OVERLAY_STALE_SECS), squad_member and any unknown
        role all render no chip. Fails soft — any lookup error yields no chip."""
        if client.is_login or not client.char_name:
            return ""
        state_for = getattr(self, "_preview_state_for", None)
        if state_for is None:
            return ""
        try:
            st = state_for(client.key)
        except Exception:
            log.exception("[preview] role-chip state lookup failed")
            return ""
        if st is None:
            return ""
        return self._PREVIEW_ROLE_CHIP.get(getattr(st, "fleet_role", "") or "", "")

    # ── B3: intel flash — own-log system index + tile-border alerts ──────────
    def _preview_intel_note(self, index, report, now):
        """Update the per-system intel index from one IntelReport (Task B3).

        `index` maps solar_system_id -> (monotonic_ts, report_type). A report
        whose type is in `intel_report_types` (default just "hostile") stamps
        its system with `now`; a "clear" report for that system deletes the
        entry so a tile stops flashing once the field is called clear. Reports
        for unselected types or without a resolved system_id are ignored.

        Pure (no Tk / no I/O): the intel pipeline already marshals to the Tk
        thread before this runs (called from _intel_stream_ingest), so this is a
        plain-dict write on the Tk thread — no second writer to a shared map.
        """
        sid = getattr(report, "system_id", None)
        if not sid:
            return
        rtype = getattr(report, "report_type", "") or ""
        if rtype == "clear":
            index.pop(sid, None)
            return
        cfg = self._preview_cfg()
        selected = cfg.get("intel_report_types") or ["hostile"]
        if rtype in selected:
            index[sid] = (now, rtype)

    def _preview_should_flash(self, index, state, cfg, now, reach=None):
        """True iff fresh intel sits within the pilot's calibrated gate radius.

        Fresh = the stamped note is at most `intel_flash_secs` old. Requires
        `cfg["intel_flash"]` and a non-None state with a known solar_system_id.
        The pilot's OWN system always flashes on a fresh note — exactly as it
        did before the radius existed.

        Beyond that, `cfg["intel_flash_jumps"]` (clamped 0..7) widens the alert
        to fresh notes in any system within that many STARGATE jumps. `reach` is
        the poller-computed ball for THIS character —
        ``(system_id, radius, frozenset(system_ids))``, handed in by the tick
        from `_preview_intel_reach`; keeping it an argument keeps this predicate
        pure. It is honoured only when it matches the state's CURRENT system and
        the CURRENT radius: an absent, stale, malformed or empty ball degrades
        to same-system-only, never to a flash for the wrong neighbourhood."""
        if not cfg.get("intel_flash", False):
            return False
        if state is None:
            return False
        sid = getattr(state, "solar_system_id", None)
        if not sid:
            return False
        secs = cfg.get("intel_flash_secs", 10)
        entry = index.get(sid)
        if entry:
            ts, _kind = entry
            if (now - ts) <= secs:
                return True                      # own system — unchanged path
        radius = _preview_intel_radius(cfg)
        if radius <= 0 or not reach:
            return False
        try:
            ball_sid, ball_radius, ball = reach
        except (TypeError, ValueError):
            return False                         # malformed tuple → fall back
        if ball_sid != sid or ball_radius != radius or not ball:
            return False                         # stale/mismatched → fall back
        # Scan the BALL, not the index: |ball| is bounded by the user's radius
        # (<= 7), while `index` is never pruned — only a "clear" report removes
        # an entry, so it grows toward the whole cluster over a long session and
        # this runs per tile per tick. Same reason the intel-log sweep is
        # bounded (v4.6.1). Indexing `entry[0]` rather than unpacking it also
        # keeps a malformed index value from raising mid-tick.
        for near_sid in ball:
            entry = index.get(near_sid)
            if entry and (now - entry[0]) <= secs:
                return True
        return False

    def _preview_on_damage(self, ev):
        """Tk-thread ingest of a GamelogMonitor DamageEvent (Task B6).

        The monitor polls on its own daemon thread and marshals here via
        root.after(0, ...), so this runs on the Tk thread — safe to touch the
        damage tracker (single Tk-thread writer). Keyed by lowercased char name,
        the same join key used for layouts/ESI states/tiles. The classifier's
        `source` (player | npc | unknown) rides along; the tracker treats
        anything but "npc" as player damage."""
        try:
            key = (getattr(ev, "character_name", "") or "").strip().lower()
            if not key:
                return
            self._preview_damage.add(key, getattr(ev, "amount", 0),
                                     time.monotonic(),
                                     source=getattr(ev, "source", "unknown"))
        except Exception:
            log.exception("[preview] damage ingest failed")

    def _preview_on_ewar(self, ev):
        """Tk-thread ingest of a GamelogMonitor EwarEvent (the tile icon row).

        Mirrors _preview_on_damage, including the key: everything downstream
        reads the tracker by `client.key`, the LOWERCASED char name, so an
        event's name is normalised the same way here or no tile would ever
        find its icons. The monitor's sink is attached UNCONDITIONALLY (see
        _preview_start_gamelog), so the feature toggle is read here -- that is
        what lets the checkbox take effect without a restart. Everything that
        arrives here is news: the tailer keeps this sink shut for any read of
        a file that was not already caught up (spec 10.3)."""
        try:
            if not self._preview_ewar_on(self._preview_cfg()):
                return
            key = (getattr(ev, "character_name", "") or "").strip().lower()
            if not key:
                return
            self._preview_ewar.add(key, getattr(ev, "hit", None),
                                   time.monotonic())
        except Exception:
            log.exception("[preview] EWAR ingest failed")

    # Global cooldown (s) so a burst of simultaneous decloaks / repeated pulses
    # never stacks the "Decloaked" audio cue.
    _PREVIEW_DECLOAK_AUDIO_COOLDOWN_S = 2.0

    def _preview_on_decloak(self, ev):
        """Tk-thread ingest of a GamelogMonitor DecloakEvent (decloak alert).

        Mirrors _preview_on_damage: the monitor marshals here via root.after(0,…)
        so this runs on the Tk thread. This is the EDGE trigger — it fires once
        per decloak line, NOT every tick the window is live:
          - suppression: if the decloaked character's OWN client is the
            currently-focused (foreground) window, the user is already looking
            at it — skip visuals AND audio entirely (no state writes at all).
            Fail-open: any errored/unavailable probe fires the alert anyway,
            since a redundant alert beats a missed one.
          - visuals (gated by cfg['decloak_flash']): (re)arm the yellow-flash /
            hazard-banner hold for cfg['decloak_flash_secs'] and seed a continuous
            pulse clock (don't reset it on a re-arm, matching the damage flash);
          - audio (gated additionally by cfg['decloak_audio']): speak "Decloaked"
            once, subject to a ~2 s global cooldown so multiple simultaneous
            decloaks don't stack the cue.
        Keyed by lowercased char name (same join key as layouts/ESI/tiles)."""
        try:
            key = (getattr(ev, "character_name", "") or "").strip().lower()
            if not key:
                return
            try:
                if self._preview_is_client_focused(key):
                    return                    # focused → fully suppress, no state writes
            except Exception:
                log.exception("[preview] decloak focus probe failed — firing anyway")
            cfg = self._preview_cfg()
            if not cfg.get("decloak_flash", True):
                # Visuals off → no flash/banner. Audio still allowed to fire so a
                # user can run an audio-only alert; it has its own gate below.
                pass
            now = time.monotonic()
            if cfg.get("decloak_flash", True):
                try:
                    secs = float(cfg.get("decloak_flash_secs", 10) or 10)
                except (TypeError, ValueError):
                    secs = 10.0
                self._preview_decloak_until[key] = now + secs
                # Keep a continuous pulse phase across rapid re-arms.
                self._preview_decloak_since.setdefault(key, now)
            # Audio cue: edge-triggered here (not per-tick), gated by decloak_audio,
            # rate-limited by the global cooldown.
            if cfg.get("decloak_audio", False):
                last = getattr(self, "_preview_decloak_audio_at", 0.0)
                # Reference the class constant via FCToolGUI (not self) — the unit
                # tests bind this method onto a bare SimpleNamespace host (same
                # reason _preview_cfg reads FCToolGUI._PREVIEW_DEFAULTS, see the
                # note at _preview_cfg).
                if (now - last) >= PreviewWiringMixin._PREVIEW_DECLOAK_AUDIO_COOLDOWN_S:
                    self._preview_decloak_audio_at = now
                    try:
                        if getattr(self, "_preview_decloak_audio_bundled_only", False):
                            tts_helper.speak_bundled_only("Decloaked")
                        else:
                            tts_helper.speak("Decloaked")
                    except Exception:
                        log.exception("[preview] decloak audio cue failed")
        except Exception:
            log.exception("[preview] decloak ingest failed")

    # ── C2: hide rules + per-character preview selection ────────────────────
    @staticmethod
    def _preview_shown_chars(all_known, disabled):
        """Set of char keys to show = every known char minus the disabled set.

        UX is show-oriented (a checked box = visible) but storage is
        `disabled_chars` (an unchecked box), so a brand-new character seen for
        the first time is shown by default. Both sides are lowercased so the
        subtraction is case-insensitive. Pure."""
        known = {str(k).strip().lower() for k in all_known if str(k).strip()}
        off = {str(k).strip().lower() for k in (disabled or []) if str(k).strip()}
        return known - off

    def _preview_all_known_chars(self):
        """Every character ever seen (lowercased): ESI account names ∪ live
        native client names ∪ any name with a saved layout. Drives the
        Previews… checklist and the GamelogMonitor tracked-set. Login screens
        contribute nothing (no char name). Fails soft to an empty set."""
        known = set()
        try:
            for a in getattr(self, "esi_accounts", []) or []:
                nm = (getattr(a, "character_name", "") or "").strip().lower()
                if nm:
                    known.add(nm)
            for c in self._preview_clients.values():
                if not c.is_login and c.char_name:
                    known.add(c.char_name.strip().lower())
            cfg = self._preview_cfg()
            for key in (cfg.get("layouts", {}) or {}):
                k = str(key).strip().lower()
                # An "acct:<label>" / "account:<id>" / "login:<id>" entry is an
                # account's or a login's rect, not a pilot: offering it here
                # would put a fake character in the Previews... checklist and
                # in the gamelog tracked-set. EVE names never contain ":", so
                # the colon alone tells every namespace apart.
                if k and ":" not in k:
                    known.add(k)
        except Exception:
            log.exception("[preview] known-char union failed")
        return known

    @staticmethod
    def _preview_visibility(cur, fg_info, cfg, tick_count, lost_since):
        """Pure hide-rule resolver. Returns (hidden_hwnds:set, new_lost_since).

        Rules (spec §7/P11), combined by union:
          - hide_active: the foreground EVE client's own tile is withdrawn
            (its window already fills the screen, so its tile is redundant).
          - hide_login: login-screen tiles are withdrawn.
          - hide_on_lost_focus: when focus leaves both every EVE client AND our
            own windows for `hide_delay_ticks` consecutive ticks, every tile is
            withdrawn; the countdown resets the instant focus returns.

        `fg_info.active_hwnd` is the foreground EVE client's hwnd (or None) and
        `fg_info.focused` is True when the foreground window is an EVE client or
        one of ours. `lost_since` is the tick_count at which focus was first
        lost (or None while focused). No Tk / no ctypes — fully unit-tested."""
        hidden = set()
        if cfg.get("hide_active", False):
            ah = getattr(fg_info, "active_hwnd", None)
            if ah is not None and ah in cur:
                hidden.add(ah)
        if cfg.get("hide_login", False):
            for hwnd, client in cur.items():
                if client.is_login:
                    hidden.add(hwnd)
        new_lost = lost_since
        if cfg.get("hide_on_lost_focus", False):
            if getattr(fg_info, "focused", True):
                new_lost = None                     # focus back → reset countdown
            else:
                if new_lost is None:
                    new_lost = tick_count           # seed the countdown
                delay = int(cfg.get("hide_delay_ticks", 4))
                if tick_count - new_lost >= delay:
                    hidden.update(cur)              # hide every tile
        else:
            new_lost = None
        return hidden, new_lost

    def _preview_foreground_hwnd(self):
        """Raw foreground hwnd right now, via the SAME backend the C2/C4 tick
        uses (`self._preview_win32.get_foreground()` — see _preview_foreground_info).
        Injectable seam (mirrors `_preview_find_clients`) so tests can fake it
        without touching win32. Returns None if the backend isn't resolved yet
        or the probe fails; callers must treat None as "unknown" and fail open
        (never suppress an alert on an errored/unavailable probe)."""
        w = getattr(self, "_preview_win32", None)
        if w is None:
            return None
        return w.get_foreground()

    def _preview_is_client_focused(self, key):
        """True only on a POSITIVE determination that the client whose key is
        `key` (lowercased char name) IS the current foreground window — the
        decloak-alert suppression check (see _preview_on_decloak).

        Uses the same hwnd-equality semantics as _preview_foreground_info's
        `fg in cur` check: no GA_ROOT/ancestor walk on THIS path — plain hwnd
        equality against the tracked client set (see
        eve_client_tracker._RealWin32.get_foreground). `window_activator` does
        resolve GA_ROOT (`_root_of`) when confirming its own activation, but
        that is its comparison, not this one; EVE client hwnds arrive from
        EnumWindows and are already top-level either way. Reads
        `self._preview_clients` (hwnd -> ClientWindow, populated by the last
        tick) rather than re-enumerating windows, since this fires off the
        GamelogMonitor edge, not the tick.

        Any ambiguity resolves to False (fail open, caller fires the alert):
        no matching client hwnd for `key`, foreground hwnd unknown/0, or the
        probe raising are all treated as "not (confirmed) focused"."""
        hwnds = [h for h, c in (self._preview_clients or {}).items()
                 if c.key == key]
        if not hwnds:
            return False
        fg = self._preview_foreground_hwnd()
        if not fg:
            return False
        return fg in hwnds

    def _preview_foreground_info(self, cur):
        """Snapshot the foreground window for the hide-on-lost-focus / hide-active
        rules AND the C4 active-highlight / switch-external features.
        `.active_hwnd` = the foreground hwnd when it is one of our tracked EVE
        clients (else None); `.focused` = True when the foreground window is an EVE
        client OR one of our own windows (tiles / the main FCTool window);
        `.external_hwnd` = the foreground hwnd when it is NEITHER an EVE client NOR
        one of ours (else None) — the Ctrl+Shift+Left "switch back" target (C4).
        `.fg_hwnd` = the RAW foreground hwnd this probe saw, whatever it belongs
        to (None when unknown: no backend, a raising probe, or 0) — the retop
        gate's change detector, which must fire for a foreground change to ANY
        window, not just to a tracked client. Same single probe as everything
        else here; one extra `get_pid` lookup only when the foreground is neither
        an EVE client nor a tile.
        Fails soft to focused=True (never hide on an errored probe)."""
        from types import SimpleNamespace
        info = SimpleNamespace(active_hwnd=None, focused=True, external_hwnd=None,
                               fg_hwnd=None)
        w = getattr(self, "_preview_win32", None)
        if w is None:
            return info
        try:
            fg = w.get_foreground()
        except Exception:
            return info
        if not fg:
            return info
        info.fg_hwnd = fg
        # PREV-3: unticked EVE clients still count as EVE-focused.
        all_cur = getattr(self, "_preview_all_clients", None) or cur
        if fg in all_cur:
            info.active_hwnd = fg if fg in cur else None
            info.focused = True
            return info
        our = set()
        for tile in self._preview_tiles.values():
            h = getattr(tile, "_hwnd", None)
            if h:
                our.add(h)
        try:
            root_hwnd = self.root.winfo_id()
            if root_hwnd:
                our.add(int(root_hwnd))
        except Exception:
            pass
        info.focused = fg in our
        if not info.focused:
            # ``winfo_id()`` is the inner TkChild, never the top-level the
            # foreground probe returns, so also accept any window of THIS
            # process (the main window, dialogs). Backends without ``get_pid``
            # keep the hwnd comparison above.
            get_pid = getattr(w, "get_pid", None)
            if callable(get_pid):
                try:
                    ours_by_pid = int(get_pid(fg) or 0) == os.getpid()
                except Exception:
                    ours_by_pid = False
                if ours_by_pid:
                    # Ours for the hide rules, but still the "switch back"
                    # target: the main window is where a tile click came from.
                    info.focused = True
                    info.external_hwnd = fg
                    return info
        if not info.focused:
            info.external_hwnd = fg      # neither an EVE client nor ours → switch target
        return info

    @staticmethod
    def _preview_ewar_on(cfg) -> bool:
        """Is the EWAR icon feature on? The ONE reader of `ewar_icons`, for
        both the icon row and the border's red: two readers of one key
        disagreeing about its default is a bug this subsystem has shipped
        before, so the fallback names _PREVIEW_DEFAULTS instead of a literal.
        `bool()` so a hand-edited "yes" / 1 / None coerces like every other
        preview bool rather than raising inside the tick."""
        return bool(cfg.get("ewar_icons",
                            PreviewWiringMixin._PREVIEW_DEFAULTS["ewar_icons"]))

    def _preview_paint_border(self, tile, hwnd, client, cfg, active_hwnd):
        """Decide and paint ONE tile's border. The single owner of the border
        precedence chain: the tick calls it per shown tile, and
        `_preview_repaint_active` calls it right after a switch (issue 13), so
        the two can never disagree about which source wins.

        Border precedence is fixed + deterministic (2026-10-30):
          PLAYER damage red == PLAYER EWAR red > DECLOAK yellow >
          NPC damage orange > intel flash > active highlight > none.
        A player's EWAR joins at the SAME rank as his damage (owner decision
        D5) and NPC EWAR does not enter the chain at all (D4/D9): NPC tackle
        draws its icon over whatever the damage tracker decided.
        A hostile player's hit is the most urgent signal; a decloak is urgent
        AND short-lived, so it outranks routine NPC damage (ratting orange must
        never mask a decloak). Each flash expires on its own and falls through
        to the next source; the steady active-client highlight (P12/C4) is the
        lowest. `active_hwnd` is the caller's answer to "which window is
        active" - this method never works that out for itself."""
        state = (None if client.is_login
                 else self._preview_state_for(client.key))
        # C4/P12: highlight the active client's tile (steady frame). HWND
        # equality, so the character-select/login screen gets the same frame as
        # a logged-in pilot (owner ask).
        highlight = (cfg.get("highlight_color", "#00d4ff")
                     if (cfg.get("highlight_active", True)
                         and hwnd == active_hwnd)
                     else None)
        # Damage flash: the tracker owns the per-class holds and ONE pulse
        # clock per character -- flash_state() -> (kind, since), kind
        # "player" | "npc" | None (see damage_flash). While a hold is live the
        # border PULSES (~2 Hz, pulse_color) stepped by now - since, so
        # orange -> red keeps the rhythm.
        now = time.monotonic()
        key = client.key
        dmg_kind = dmg_since = None
        if cfg.get("damage_flash", True) and not client.is_login:
            dmg_kind, dmg_since = self._preview_damage.flash_state(
                key, self._preview_layer_hp.get(key), cfg, now)
        # PLAYER EWAR red (D5): a player's jam / tackle / neut / nos reddens
        # the tile at the SAME rank as player damage, for the effect's own
        # window (ewar_state owns that). `red_live` answers for PLAYER-sourced
        # holds only, so NPC EWAR never reaches the chain (D4/D9/A7).
        #
        # This read sits DELIBERATELY OUTSIDE the damage_flash guard above and
        # is gated by `ewar_icons` ALONE: with damage flash OFF and EWAR ON, a
        # player neut must still redden the tile (owner decision D8). EWAR is
        # its own feature with its own switch, and that switch is the one that
        # governs it. A tidy-up that re-nests this branch inside the guard
        # above BREAKS D8 -- test_preview_tick.py pins the combination.
        #
        # WINE/X11: this red is LIVE on every platform, deliberately, and the
        # asymmetry with the icon row is not an oversight to be tidied into
        # inertness. The row needs an owned layered Win32 popup and is
        # therefore silently absent on the X11 thumbnail backend (spec C1) --
        # but the border is a plain Tk frame colour that works everywhere, and
        # knowing a hostile PLAYER is neuting or jamming an alt is worth
        # having on its own. Suppressing it here to match the row would cost a
        # supported platform real information for the sake of symmetry. The
        # settings checkbox stays enabled under Wine for the same reason, and
        # its tooltip states the split.
        _ewar = getattr(self, "_preview_ewar", None)
        ewar_red = (not client.is_login and _ewar is not None
                    and self._preview_ewar_on(cfg)
                    and _ewar.red_live(key, now))
        # ONE pulse clock per character across BOTH red sources, so a tile
        # already pulsing from damage does not restart its rhythm when a neut
        # lands (spec 10.1) -- the same reason that clock survives red<->orange
        # swaps today. The damage tracker owns a clock whenever it reports a
        # kind, so adopt it; with EWAR alone, seed one here the way the tracker
        # does (setdefault, so consecutive ticks read the SAME start) and drop
        # it once neither red source is live, so the next hold starts fresh.
        _since_map = getattr(self, "_preview_ewar_since", None)
        if _since_map is None:
            _since_map = {}                   # bare unit host: no cross-tick clock
        if dmg_since is not None:
            _since_map[key] = dmg_since
        elif not ewar_red:
            _since_map.pop(key, None)
        red_since = (dmg_since if dmg_since is not None
                     else (_since_map.setdefault(key, now) if ewar_red
                           else None))
        # DECLOAK flash: the window is edge-armed in _preview_on_decloak
        # (until = now + decloak_flash_secs, pulse start seeded then). Here we
        # only read the live window, expire it, and - while live - pulse the
        # border YELLOW (below player red, above NPC orange in the chain below).
        decloaking = False
        if cfg.get("decloak_flash", True) and not client.is_login:
            d_until = self._preview_decloak_until.get(key)
            if d_until is not None:
                if now < d_until:
                    decloaking = True
                else:
                    self._preview_decloak_until.pop(key, None)
                    self._preview_decloak_since.pop(key, None)
        # Intel flash reach: the poller keeps THIS char's gate-jump ball in
        # _preview_intel_reach, keyed by the same char key the state lookup
        # above used; the predicate stays pure by taking it as an argument.
        # getattr-guarded (the tick's unit hosts are bare SimpleNamespaces) - a
        # missing ball just means the flash falls back to same-system-only.
        _reach_map = getattr(self, "_preview_intel_reach", None)
        _reach = _reach_map.get(key) if _reach_map else None
        # Wine-only: hold the alert border at the steady peak colour instead of
        # pulsing it (see _preview_alert_border) -- a new colour every tick
        # forces a repaint of the body frame over the X11 preview child, which
        # is what the pulse's 2 Hz was flashing black. Windows (backend None)
        # is byte-identical.
        _wine_steady = (getattr(self, "_preview_thumb_backend", None)
                        is not None)
        # Damage colours are normalised to each kind's OWN default (a garbage
        # NPC colour must never read as player red).
        if dmg_kind == "player" or ewar_red:
            peak = normalize_hex_color(cfg.get("damage_flash_color"),
                                       damage_flash.PLAYER_COLOR_DEFAULT)
            tile.set_border(_preview_alert_border(
                peak, red_since, now, _wine_steady))
        elif decloaking:
            peak = cfg.get("decloak_flash_color", "#ffcc00")
            started = self._preview_decloak_since.get(key, now)
            tile.set_border(_preview_alert_border(
                peak, started, now, _wine_steady))
        elif dmg_kind == "npc":
            peak = normalize_hex_color(cfg.get("damage_flash_npc_color"),
                                       damage_flash.NPC_COLOR_DEFAULT)
            tile.set_border(_preview_alert_border(
                peak, dmg_since, now, _wine_steady))
        elif self._preview_should_flash(self._preview_intel, state, cfg,
                                        time.monotonic(), reach=_reach):
            tile.set_border(cfg.get("intel_flash_color", "#ff3b30"))
        else:
            tile.set_border(highlight)

    def _preview_app_name(self) -> str:
        return "FCTool"

    def _preview_acquire_owner_lock(self) -> tuple[bool, str]:
        lock = getattr(self, "_preview_owner_lock", None)
        if lock is False:
            return (True, "")
        if lock is None:
            import preview_lock
            lock = preview_lock.PreviewOwnerLock(self._preview_app_name())
            self._preview_owner_lock = lock
        return lock.try_acquire()

    def _preview_release_owner_lock(self) -> None:
        lock = getattr(self, "_preview_owner_lock", None)
        if lock is not None and lock is not False:
            try:
                lock.release()
            except Exception:
                pass

    def _preview_native_tick_body(self):
        cfg = self._preview_cfg()
        if getattr(self, "_preview_blocked_by", ""):
            ok, holder = self._preview_acquire_owner_lock()
            if not ok:
                self._preview_blocked_by = holder
                return (
                    f"○ Previews are currently shown by {holder} — "
                    "will start automatically when it stops"
                )
            self._preview_blocked_by = ""
            self._preview_enable_native()
            return "● native previews"
        # ONE desktop window sweep for the whole tick (uptime perf, 2026-09-17).
        # The EVE-O gate and the client lookup each used to run their own full
        # EnumWindows pass — a Python ctypes callback per top-level window,
        # twice, four times a second, for the whole session. `snapshot_windows`
        # takes (hwnd, raw title) for the visible top-levels once; both helpers
        # then read it and neither enumerates. The seam is absent on the
        # synthetic tick-test hosts, and a sweep that FAILS -- by raising, or by
        # returning an empty list, which is exactly what `snapshot_windows` does
        # when EnumWindows fails -- degrades to None; in every one of those cases
        # both helpers enumerate for themselves exactly as before this seam
        # existed. An EMPTY snapshot must never be handed on: `find_clients`
        # would find zero clients, `diff_clients` would report every client
        # removed, and the tick would retire every tile (flicker + a DWM
        # re-registration) for one tick. A legitimately empty sweep is
        # impossible anyway -- FCTool's own root is a visible top-level window.
        snap = None
        _snap_fn = getattr(self, "_preview_snapshot_windows", None)
        if _snap_fn is not None:
            try:
                snap = _snap_fn() or None
            except Exception:
                log.debug("[preview] window snapshot failed; falling back to "
                          "per-helper enumeration", exc_info=True)
                snap = None
        # Cheap by design: the window signals run per tick, but the ~12 ms
        # process snapshot behind them is time-cached inside eveo_tracker (PV1).
        # `snapshot=` only goes to a callable that advertises it takes one, so
        # the tick suite's no-arg `preview_running` fakes stay valid.
        _eveo_gate = preview_running
        _eveo_open = (_eveo_gate(snapshot=snap)
                      if snap is not None
                      and getattr(_eveo_gate, "_accepts_snapshot", False)
                      else _eveo_gate())
        if _eveo_open:                             # EVE-O still open → refuse to fight it
            self._preview_retire_all_tiles()
            # _preview_clients stays published (other readers use it), so once
            # EVE-O closes the diff reports nobody `added`: arm a ONE-SHOT
            # respawn for the first normal tick (consumed after the spawn loop).
            self._preview_eveo_resume = True
            self._preview_diff_stale = True        # cleared only by a publish
            return "○ EVE-O Preview detected — close it to enable native previews"
        # Linux/X11: while the helper is still coming up, do NOTHING this tick.
        # X11ThumbBackend.register raises OSError instantly while not ready, so
        # spawning now would strand every client against the bounded retry
        # budget before the first frame is even possible. _preview_clients is
        # deliberately NOT published here, so diff_clients still reports every
        # client as `added` on the first tick after the helper reports ready --
        # and _preview_tick_fails is untouched, because a starting helper is not
        # a failing tick. Any other state (failed / stopped / ready / unknown)
        # falls through to the normal body: failures must reach the user as
        # stranded tiles plus the status prefix, not as a permanent wait.
        _lin_be = getattr(self, "_preview_thumb_backend", None)
        if _lin_be is not None:
            try:
                _lin_starting = (not _lin_be.ready
                                 and _lin_be.supervisor.status_snapshot().state
                                 == "starting")
            except Exception:
                _lin_starting = False
            if _lin_starting:
                # Linux-only, self-healing: while "starting" (bounded, <= ~24s)
                # we return here BEFORE _preview_apply_hotkey_gate runs, so with
                # hotkeys_eve_only ON the cold start stays SUSPENDED until the
                # first fall-through tick re-evaluates the gate.
                return "Linux previews: starting helper..."
        try:
            disabled = set(cfg.get("disabled_chars", []))
            # Same compatibility rule as the EVE-O gate above: hand the shared
            # sweep only to a seam that advertises it accepts one (production's
            # eve_client_tracker.find_clients does; the tick suite's no-arg
            # fakes do not and are called exactly as before).
            _find = self._preview_find_clients
            clients = list(_find(snapshot=snap)
                           if snap is not None
                           and getattr(_find, "_accepts_snapshot", False)
                           else _find())
            # Ground-truth account identity (design §5): observe() probes new
            # PIDs and caches, then each client is re-stamped with its account
            # id. ONE seam, so account_id / identity reach every downstream
            # reader of `cur` -> `_preview_clients`. getattr keeps the synthetic
            # tick-test host (which never runs __init__) on the legacy path, and
            # a None map (construction failed) degrades to pre-feature behavior.
            account_map = getattr(self, "_account_map", None)
            # Kill switch (design §10): account_identity OFF => skip enrichment
            # ENTIRELY, so observe() never probes a command line or reads a
            # launcher log and every login identity stays "" (today's anonymous
            # behaviour; the feature is fully inert = current release). ON is the
            # default; `cfg` is this tick's preview config (fetched above).
            if account_map is not None and cfg.get("account_identity", True):
                clients = eve_client_tracker.enrich_clients(clients, account_map)
                # Opportunistic persistence (design §7/§14): save() is dirty-
                # gated, so it writes only on the tick a NEW mapping was observed
                # and is a cheap in-memory check otherwise. Self-guarded so a
                # write hiccup (e.g. an OneDrive lock) never counts as a tick
                # failure — that belongs to _on_close's shutdown save too.
                try:
                    account_map.save()
                except Exception:
                    log.debug("[account] opportunistic sidecar save skipped",
                              exc_info=True)
                # Fill any "account:<id>" slot the map just made reachable,
                # BEFORE the diff, so a tile spawned this tick reads its healed
                # slot. Revision-gated (one compare in steady state, no write);
                # getattr-guarded for the bare synthetic hosts.
                _heal = getattr(self, "_preview_maybe_heal_account_slots", None)
                if _heal is not None:
                    _heal(cfg, account_map)
            all_cur = {c.hwnd: c for c in clients}
            cur = {c.hwnd: c for c in clients if c.key not in disabled}
            added, retitled, removed = eve_client_tracker.diff_clients(
                self._preview_clients, cur)
            for old in removed:
                self._preview_retire_tile(old.hwnd)                 # layouts untouched
            # A client spawned in a failed (never published) tick and gone by
            # now is never reported `removed`; its tile would outlive it.
            for hw in [h for h in self._preview_tiles if h not in cur]:
                self._preview_retire_tile(hw)
            for old, new in retitled:
                self._preview_rekey_tile(old, new)                  # login→char and back
            for client in added:
                self._preview_spawn_tile(client)                    # saved | login stack | spawn
            # EVE-O just closed: its gate retired every tile but left the clients
            # published, so give each tile-less one a single spawn. A failure is
            # booked by the spawn itself and left to the bounded sweep below.
            if getattr(self, "_preview_eveo_resume", False):
                # `added` AND `retitled`: a retitle that found no tile already
                # spawned (and, on failure, booked) its hwnd this tick.
                _spawned = ({c.hwnd for c in added}
                            | {n.hwnd for _o, n in retitled})
                for hw, client in cur.items():
                    if hw not in self._preview_tiles and hw not in _spawned:
                        self._preview_spawn_tile(client)
                # cleared AFTER the loop: a raise leaves it armed for next tick
                self._preview_eveo_resume = False
            # `added` fires ONCE per client, so a client whose tile failed to
            # spawn (or was retired mid-tick) is invisible to the diff from then
            # on. The bounded sweep is the only thing that gives it another go.
            self._preview_retry_stranded_tiles(cur)
            # C2 hide rules: withdraw (never destroy) tiles the rules hide this
            # tick — hide-active / hide-login / hide-on-lost-focus. Layouts and
            # DWM registrations survive; the tile is just unmapped, so re-showing
            # is instant and no data is ever wiped.
            fg_info = self._preview_foreground_info(cur)
            # C4: remember the last non-EVE, non-ours foreground window so
            # Ctrl+Shift+Left on a tile can switch back to it. Only overwrite when
            # the probe actually saw an external window (never clobber to None).
            if getattr(fg_info, "external_hwnd", None):
                self._preview_last_external_hwnd = fg_info.external_hwnd
            # C4: which live EVE client counts as "active" for the highlight
            # border (and for the tile's resting hover opacity). HWND-keyed, not
            # key-keyed: every login/character-select window shares the char key
            # "", so a key comparison can only ever answer "no" for a login tile
            # — this is what kept the highlight character-only. Three sources,
            # in order: the polled foreground client this tick; else the last
            # window activated through us (`_preview_active_hwnd`, login
            # included) while it is still live; else the window belonging to
            # `_preview_last_key`, which preserves the pre-login-highlight
            # fallback exactly. getattr-guarded for the bare synthetic hosts.
            # Issue 13: a FRESH switch through _preview_switch_to outranks all
            # three while the raw foreground still reads what it read just
            # before it (without that, a tick landing there would paint the
            # highlight back onto the client we had left). The resolver owns
            # the decision and hands back the record to keep. That record is
            # SEPARATE from _preview_pending_switch, which the tick must never
            # clear or consume - it belongs to the cycle anchor.
            _fresh = getattr(self, "_preview_fresh_switch", None)
            if cfg.get("hide_active", False):
                # hide_active withdraws the active client's tile, so a switch
                # lights nobody: resolve on the polled foreground alone. The
                # record is DROPPED (None comes back), not parked - a parked one
                # would miss the landed / moved-on checks and could be applied
                # stale if the setting were switched off within the cap.
                _fresh = None
            active_hwnd, self._preview_fresh_switch = (
                preview_layout.resolve_active_hwnd(
                    cur, getattr(fg_info, "active_hwnd", None),
                    getattr(self, "_preview_active_hwnd", None),
                    getattr(self, "_preview_last_key", ""),
                    fg_raw=getattr(fg_info, "fg_hwnd", None),
                    switch=_fresh,
                    # the clock is read only while a record exists
                    now=time.monotonic() if _fresh is not None else 0.0,
                    cap=getattr(self, "_PREVIEW_PENDING_SWITCH_S",
                                PreviewWiringMixin._PREVIEW_PENDING_SWITCH_S)))
            hidden, self._preview_lost_focus_since = self._preview_visibility(
                cur, fg_info, cfg, self._preview_tick_count,
                self._preview_lost_focus_since)
            for hwnd, client in cur.items():
                tile = self._preview_tiles.get(hwnd)
                if not tile:
                    continue
                if not eve_client_tracker.still_same_client(client):
                    self._preview_retire_tile(hwnd)                 # HWND reuse guard
                    continue
                if hwnd in hidden:
                    try:
                        tile.hide()                                 # withdraw; keep layout+DWM
                    except Exception:
                        pass
                    continue                                        # no style/border/retop
                try:
                    tile.show()                                     # idempotent re-map
                    tile.set_badge("MINIMIZED" if client.is_iconic
                                   else ("login screen" if client.is_login else None))
                    # C1: keep opacity/zoom config + active flag current. The
                    # active tile (last-activated client) rests at hover opacity.
                    # Identity (not key) so a login tile reflects its own C4
                    # exclusion; identical for chars (identity == key). The
                    # active flag comes from the tick's hwnd answer above so a
                    # login tile can be active too.
                    self._preview_style_tile(tile, client.identity, cfg,
                                             active=(hwnd == active_hwnd))
                    # Heal a login tile whose ground-truth account resolved only
                    # AFTER it spawned (the AV-delayed probe): the diff never
                    # re-keys a login (its `.key` stays "" through the account
                    # None->id change), so nothing else moves it off the corner
                    # login-stack onto its freshly-resolved slot. Login-only +
                    # change-gated; the tile is SHOWN here (past the hidden guard
                    # above), so the placement inside honours the withdrawn guard.
                    if client.is_login:
                        self._preview_reposition_resolved_login(hwnd, client, cfg)
                    # Uniform/individual sizing: re-place the tile if its resolved
                    # target size drifted from what it currently shows (e.g. a
                    # uniform_size resize on another tile bumped the global size, or
                    # the tile-w spin changed it). Keep x,y; only w/body_h move.
                    self._preview_apply_tile_size(hwnd, tile, client.key, cfg)
                    if self._preview_tick_count % 8 == 0:
                        tile.refresh_source_size()                  # cheap re-letterbox
                    # Border: ONE owner for the fixed precedence chain, shared
                    # with the immediate repaint in _preview_switch_to (issue
                    # 13). Called through the class so the bare tick-test hosts
                    # need no extra binding.
                    PreviewWiringMixin._preview_paint_border(
                        self, tile, hwnd, client, cfg, active_hwnd)
                except Exception:
                    # Per-tile failure of ANY kind (DWM handle invalidated, a Tk
                    # op after a foreground change, a client that died mid-tick).
                    # Retire THIS tile ONLY and keep iterating the remaining
                    # clients — a single tile throwing must never nuke every tile
                    # or cancel the loop (BUG A). The client stays in `cur` and is
                    # published, which means the diff will NEVER call it `added`
                    # again — so book it for the bounded respawn sweep, which is
                    # what actually brings the tile back a few ticks from now.
                    log.exception("[preview] tile %r failed this tick; retiring it",
                                  hwnd)
                    self._preview_retire_tile(hwnd)
                    self._preview_note_stranded(client)
            # Auto-fit tile heights to each client's aspect ratio (opt-in via
            # `fit_height`; the Settings checkbutton owns it). Rides the SAME %8
            # cadence as the refresh_source_size() above, so a tile that just
            # attached has had its _src_size read this very pass — that is what
            # makes a new client self-fit within ~2 s. The pass is CROSS-TILE
            # under uniform_size (one height for everybody), so it runs ONCE per
            # cadence here, never inside the per-tile loop. The flag is tested
            # first so an off feature costs one dict lookup per tick and nothing
            # else, and the pass itself respects lock_layout (only ticking the
            # Settings checkbutton forces through it).
            if cfg.get("fit_height", PreviewWiringMixin._PREVIEW_DEFAULTS["fit_height"]) and self._preview_tick_count % 8 == 0:
                self._preview_fit_tile_heights(cfg, clients=cur)
            # The per-tick retop batch is WINDOWS-ONLY BY DEFAULT (backend
            # None). retop() is SetWindowPos(HWND_TOPMOST) per tile: it
            # re-stacks every tile to the head of the topmost band and
            # reverses their relative order, which is what keeps a DWM
            # thumbnail above a client that was just raised. Under Wine the
            # tiles are override-redirect X11 windows that KWin already keeps
            # above the clients, so a STEADY-STATE batch buys nothing there and
            # costs plenty -- N restacks 4x/s, the order flipped every pass,
            # and each restack repainting a body frame black over the X11
            # preview child (that repaint is what made a dragged tile go
            # black). This subsumes the in-gesture stand-down: a tile mid-drag
            # only ever suffered from the batch under Wine.
            # BUT: the helper's _NET_ACTIVE_WINDOW activation (window_activator
            # Wine ladder) can still win the race and raise the activated
            # client back above a tile a tick or two after a switch, and KWin
            # alone does not correct that. _preview_switch_to arms
            # `_preview_retop_until` for ~0.75s (~3 ticks) right after its own
            # burst, so the batch also runs there -- belt, not steady state --
            # to heal that specific window without paying the per-tick cost
            # the rest of the time. A drag still never stands the batch down on
            # Windows (gesture or no gesture) — `TileWindow.in_gesture` is read
            # by nobody here.
            #
            # ...AND, on Windows, only when the batch can change something
            # (uptime perf, 2026-09-17). SetWindowPos(HWND_TOPMOST) per tile per
            # tick is 4 desktop-compositor restacks per tile per second for the
            # whole session — six tiles = 24/s, felt by every other app. A
            # steady state where nothing moved cannot bury a tile, so the batch
            # now runs on a CHANGE or on a slow heartbeat:
            #   (a) the post-switch belt is armed (`_preview_retop_until`),
            #   (b) the raw foreground hwnd moved since the last tick (whatever
            #       was raised may now sit above a tile),
            #   (c) this tick churned tiles — added / re-keyed, or the hidden
            #       set moved (a show() re-enters the topmost band),
            #   (d) `_PREVIEW_RETOP_HEARTBEAT_S` since the last batch, so any
            #       burial we cannot observe still heals within ~2 s.
            # The Linux/Wine arm is unchanged: the batch is stood down there
            # except inside the belt (see the (e4) invariant in map/preview.md).
            _now_mono = time.monotonic()
            _fg_hwnd = getattr(fg_info, "fg_hwnd", None)
            _hidden_now = frozenset(hidden)
            _belt = _now_mono < getattr(self, "_preview_retop_until", 0.0)
            _churned = (bool(added) or bool(retitled)
                        or _hidden_now != getattr(self, "_preview_last_hidden",
                                                  frozenset()))
            _fg_moved = _fg_hwnd != getattr(self, "_preview_last_fg_hwnd", None)
            _heartbeat = (_now_mono - getattr(self, "_preview_last_retop_mono",
                                              0.0)) >= _PREVIEW_RETOP_HEARTBEAT_S
            _windows_arm = getattr(self, "_preview_thumb_backend", None) is None
            if _belt or (_windows_arm
                         and (_fg_moved or _churned or _heartbeat)):
                for hwnd, tile in self._preview_tiles.items():
                    if hwnd in hidden:
                        continue                                    # withdrawn — nothing to retop
                    tile.retop()
                self._preview_last_retop_mono = _now_mono
            self._preview_last_fg_hwnd = _fg_hwnd
            self._preview_last_hidden = _hidden_now
            # ...and put any live topmost tooltip back on top, UNCONDITIONALLY.
            # Not just after the retop loop: place()/show() and the fit-height
            # pass in the per-tile loop above re-assert HWND_TOPMOST too, so a
            # tick that skipped the batch can still have buried the tip (retop is
            # HWND_TOPMOST without SWP_NOZORDER — see
            # ui_helpers.relift_topmost_tooltips). The invariant is "every batch
            # ends with a relift", and the per-tile loop IS a batch.
            try:
                relift_topmost_tooltips()
            except Exception:
                pass
            # NOTE: native mode NEVER re-tops the OverlayWindow. The activity label
            # is drawn by each tile (its bottom strip, or its own band;
            # set_bottom_label); driving a topmost overlay per tick was the
            # in-game lag source and is retired.
            # A lingering overlay from a prior eveo session is already withdrawn by
            # _preview_teardown's set_labels([]) on the mode switch.
            # Publish the current client set BEFORE draining hotkeys / composing
            # captions: both resolve char keys against the live set (activation
            # by key needs the just-diffed `cur`, not the previous tick's set).
            self._preview_all_clients = all_cur
            self._preview_clients = cur
            self._preview_diff_stale = False       # the diff base is fresh again
            _summary_keys = frozenset(
                c.key for c in cur.values() if not getattr(c, "is_login", False)
            )
            if (added or retitled or removed
                    or _summary_keys != getattr(self, "_preview_summary_keys_last", None)):
                self._preview_summary_keys_last = _summary_keys
                self._preview_update_shown_summary()
            # "Hotkeys only while EVE is focused": suspend/resume the global
            # registrations on the FOREGROUND edge, reusing the fg_info sampled
            # above. Sitting here is LOCALITY, not a dependency — it reads no
            # part of `cur`, and `_preview_hotkey_bindings` deliberately does
            # NOT filter focus bindings by live key (see its docstring), so a
            # resume owes nothing to the publish above. The publish-before-drain
            # order below is the real invariant and is unchanged.
            self._preview_apply_hotkey_gate(cfg, fg_info)
            self._preview_drain_hotkeys()
            self._preview_compose_captions(cur)   # strip + bottom-strip activity label
            # C2: the shown (checked) character set drives damage scanning too, so
            # the GamelogMonitor tails only pilots the user chose to preview.
            self._preview_sync_gamelog_scope()
            self._preview_tick_count += 1
            # A fully-successful tick clears the consecutive-failure counter so a
            # transient blip never accumulates toward the disable threshold.
            self._preview_tick_fails = 0
            n = len(cur)
            return f"● {n} client{'s' if n != 1 else ''} · {len(self._preview_tiles)} tiles"
        except Exception:
            # BUG A: a single failed tick must NOT tear down the whole session.
            # Log, count the consecutive failure, and SKIP this tick (the caller
            # reschedules the after as normal). Only give up after >=5 ticks fail
            # back-to-back — a genuinely broken environment, not a transient throw.
            self._preview_tick_fails = getattr(self, "_preview_tick_fails", 0) + 1
            log.exception("[preview] native tick failed (%d in a row)",
                          self._preview_tick_fails)
            if self._preview_tick_fails >= 5:
                self._preview_disable_session()
                return "⚠ native previews disabled (repeated errors) — see log"
            return "⚠ native preview tick skipped (error) — see log"

    def _member_wants_gamelog(self) -> bool:
        ml = getattr(self, "_member_link", None)
        if ml is None:
            return False
        try:
            return bool(ml.wants_gamelog())
        except Exception:
            return False

    def _gamelog_dispatch(self, ev: Any, method_name: str) -> None:
        # 1. Existing preview/ozone paths (filtered to shown preview chars for J5a-8).
        preview_active = (
            getattr(self, "_preview_after_id", None) is not None
            or str(self._preview_cfg().get("mode", "off") or "off") == "native"
        )
        if method_name == "observe_cyno_active":
            self._post_ui(self._ozone_on_cyno_active, ev)
        elif preview_active and method_name in ("observe_damage_in", "observe_decloak", "observe_ewar_in"):
            ev_cf = str(getattr(ev, "character_name", "") or "").strip().casefold()
            shown_cf = getattr(self, "_preview_shown_cf_cache", None)
            if shown_cf is None:
                try:
                    shown_cf = frozenset(
                        str(c).strip().casefold()
                        for c in self._preview_shown_chars(
                            self._preview_all_known_chars(),
                            self._preview_cfg().get("disabled_chars", []),
                        )
                    )
                except Exception:
                    shown_cf = frozenset()
            if not ev_cf or ev_cf in shown_cf:
                if method_name == "observe_damage_in":
                    self._post_ui(self._preview_on_damage, ev)
                elif method_name == "observe_decloak":
                    self._post_ui(self._preview_on_decloak, ev)
                elif method_name == "observe_ewar_in":
                    self._post_ui(self._preview_on_ewar, ev)

        # 2. Fleet-member mode (strictly gated inside member_link: unticked chars
        #    and FCPilot-owned chars never reach a collector).
        ml = getattr(self, "_member_link", None)
        if ml is not None:
            sys_name = ""
            if method_name == "observe_cyno_active":
                try:
                    ev_name = str(getattr(ev, "character_name", "") or "").strip()
                    st = (getattr(self, "_overlay_states", None) or {}).get(ev_name.casefold())
                    if st is not None:
                        sys_name = str(getattr(st, "system_name", "") or "")
                except Exception:
                    sys_name = ""
            try:
                ml.observe_gamelog_event(ev, method_name, sys_name)
            except Exception:
                log.debug("[member] gamelog dispatch failed", exc_info=True)

    def _sync_shared_gamelog(self) -> None:
        """Own the single shared GamelogMonitor for previews and/or member mode."""
        if not hasattr(self, "_preview_gamelog"):
            return
        wants_preview = (
            str(self._preview_cfg().get("mode", "off") or "off") == "native"
            and not getattr(self, "_preview_disabled_session", False)
            and not getattr(self, "_preview_blocked_by", "")
        )
        wants_member = self._member_wants_gamelog()
        if not wants_preview and not wants_member:
            self._preview_stop_gamelog(force=True)
            return
        if self._preview_gamelog is None:
            self._preview_start_gamelog()
        else:
            self._preview_sync_gamelog_scope()

    def _preview_start_gamelog(self):
        """Lazily create + start the UTF-8 Gamelog monitor feeding damage flash
        (Task B6) and FCTool fleet-member mode (Job 5a). Resolves the Gamelogs dir
        beside the configured Chatlogs path (eve_paths.gamelogs_dir_for). Fail-soft."""
        try:
            if self._preview_gamelog is not None:
                return
            logs_dir, _src = self._preview_effective_gamelogs_dir()
            mon = self._preview_gamelog_factory(
                on_event=lambda ev: self._gamelog_dispatch(ev, "observe_damage_in"),
                on_decloak=lambda ev: self._gamelog_dispatch(ev, "observe_decloak"),
                on_cyno_active=lambda ev: self._gamelog_dispatch(ev, "observe_cyno_active"),
                on_ewar=lambda ev: self._gamelog_dispatch(ev, "observe_ewar_in"),
                on_damage_out=lambda ev: self._gamelog_dispatch(ev, "observe_damage_out"),
                on_miss=lambda ev: self._gamelog_dispatch(ev, "observe_miss"),
                on_ewar_out=lambda ev: self._gamelog_dispatch(ev, "observe_ewar_out"),
                logs_dir=logs_dir,
                live_only_all=True,
            )
            mon.start()
            self._preview_gamelog = mon
            self._preview_gamelog_scope_last = "__unset__"
            self._preview_sync_gamelog_scope()
        except Exception:
            log.exception("[preview] gamelog monitor failed to start")
            self._preview_gamelog = None
            self._preview_gamelog_scope_last = None

    def _preview_effective_gamelogs_dir(self):
        """Resolve the Gamelogs directory the monitor should watch, and how.

        Returns ``(dir, source)`` where ``source`` is ``"override"`` (an explicit
        ``config['preview']['gamelogs_path']``) or ``"auto"`` (derived beside the
        resolved Chatlogs folder via ``eve_paths.gamelogs_dir_for``). A non-blank
        override always wins over derivation — that is the whole point of the fix
        (a friend whose Documents/OneDrive layout the auto-detect ladder misses
        can point FCTool straight at their real Gamelogs folder). Blank override =
        today's auto-detect behaviour."""
        override = str(self._preview_cfg().get("gamelogs_path", "") or "").strip()
        if override:
            return override, "override"
        chat_path = resolve_eve_logs_path(self.config.get("eve_logs_path", ""))
        return gamelogs_dir_for(chat_path) or "", "auto"

    def _preview_repoint_gamelog(self):
        """Re-point the running Gamelog monitor at the current effective dir after
        an override change (Browse/Auto). Live — no restart needed: set_logs_dir
        clears the old dir's tail state and re-globs the new dir next poll. No-op
        when the monitor isn't running (the new dir is picked up on next start).
        Fails soft."""
        mon = getattr(self, "_preview_gamelog", None)
        if mon is None:
            return
        try:
            new_dir, _src = self._preview_effective_gamelogs_dir()
            mon.set_logs_dir(new_dir)
        except Exception:
            log.exception("[preview] gamelog re-point failed")

    def _preview_browse_gamelogs(self):
        """Settings 'Browse…' — pick an explicit Gamelogs folder override, persist
        it, re-point a live monitor, and refresh the diagnostic line/entry."""
        path = filedialog.askdirectory(title="Select EVE Gamelogs Folder", parent=getattr(self, "root", None))
        if not path:
            return
        self._preview_cfg()["gamelogs_path"] = path
        self._save_config()
        self._preview_repoint_gamelog()
        self._preview_update_gamelog_status(refresh_path=True)

    def _preview_clear_gamelogs(self):
        """Settings 'Auto' — clear the override back to auto-detect, persist,
        re-point a live monitor, and refresh the diagnostic line/entry."""
        self._preview_cfg()["gamelogs_path"] = ""
        self._save_config()
        self._preview_repoint_gamelog()
        self._preview_update_gamelog_status(refresh_path=True)

    def _preview_gamelog_status_snapshot(self):
        """Current Gamelog source snapshot for the settings line. Prefers the live
        monitor's cached snapshot (computed on ITS poll thread — zero Tk-thread
        IO); when the monitor isn't running, falls back to a one-time static probe
        (a single isdir on the effective dir, never a glob)."""
        mon = getattr(self, "_preview_gamelog", None)
        if mon is not None:
            try:
                return mon.status_snapshot()
            except Exception:
                log.exception("[preview] gamelog status snapshot failed")
        d, _src = self._preview_effective_gamelogs_dir()
        return gamelog_monitor.probe_status(d)

    def _preview_update_gamelog_status(self, refresh_path=False):
        """Refresh the Gamelogs diagnostic label (and, when ``refresh_path``, the
        effective-path entry). Called on section build, on override change, and on
        the native tick heartbeat. The tick path reads only the cached snapshot
        (no IO); ``refresh_path`` (build / override change) recomputes the
        effective dir once for the entry. Fails soft if the widgets are gone."""
        lbl = getattr(self, "_preview_gamelog_status_lbl", None)
        if lbl is None:
            return
        try:
            snap = self._preview_gamelog_status_snapshot()
            lbl.config(text=gamelog_monitor.gamelog_status_line(snap))
        except tk.TclError:
            return
        except Exception:
            log.exception("[preview] gamelog status update failed")
            return
        if refresh_path:
            var = getattr(self, "_preview_gamelogs_path_var", None)
            if var is not None:
                try:
                    d, _src = self._preview_effective_gamelogs_dir()
                    var.set(d)
                except tk.TclError:
                    pass

    def _preview_sync_gamelog_scope(self):
        """Restrict the GamelogMonitor to the shown (checked) character set so
        damage scanning follows the same pilots the user chose to preview
        (Task C2). No-op when the monitor isn't running. Fails soft.

        CHANGE-GATED (uptime perf, 2026-09-17): the tick calls this every 250 ms
        but the scope moves only when a client appears/disappears or the user
        ticks a box, so the monitor is handed a new set only when the computed
        scope actually differs from the last one pushed
        (`_preview_gamelog_scope_last`, a frozenset; None = never pushed). The
        memo is reset wherever the monitor is created or dropped, so a fresh
        monitor always gets an explicit first push."""
        mon = getattr(self, "_preview_gamelog", None)
        if mon is None:
            return
        try:
            # While fleet-member mode needs gamelogs, tail all live clients;
            # previews and member collectors each enforce their own filters.
            if self._member_wants_gamelog():
                if getattr(self, "_preview_gamelog_scope_last", "__unset__") is None:
                    return
                mon.set_tracked_characters(None)
                self._preview_gamelog_scope_last = None
                return
            shown = self._preview_shown_chars(
                self._preview_all_known_chars(),
                self._preview_cfg().get("disabled_chars", []))
            scope = frozenset(shown)
            if scope == getattr(self, "_preview_gamelog_scope_last", "__unset__"):
                return
            mon.set_tracked_characters(shown)
            self._preview_gamelog_scope_last = scope
        except Exception:
            log.exception("[preview] gamelog scope sync failed")

    def _preview_stop_gamelog(self, *, force: bool = False):
        if not force and self._member_wants_gamelog():
            self._preview_sync_gamelog_scope()
            return
        mon = self._preview_gamelog
        if mon is not None:
            try:
                mon.stop()
            except Exception:
                pass
            self._preview_gamelog = None
            # Next monitor starts with no scope pushed (see
            # _preview_sync_gamelog_scope).
            self._preview_gamelog_scope_last = None

    def _preview_enable_native(self):
        # Cross-app exclusivity: only one of FCTool / FCPilot shows previews at once.
        ok, holder = self._preview_acquire_owner_lock()
        if not ok:
            self._preview_blocked_by = holder
            self._preview_status = (
                f"○ Previews are currently shown by {holder} — "
                "will start automatically when it stops"
            )
            lbl = getattr(self, "_preview_status_label", None)
            if lbl is not None:
                try:
                    lbl.config(text=self._preview_status_text())
                except tk.TclError:
                    pass
            if getattr(self, "_preview_after_id", None) is None:
                self._preview_tick()
            return
        self._preview_blocked_by = ""
        # An explicit "enable native previews" click deserves a fresh probe,
        # not a stale ≤5 s cached answer — a user who just closed EVE-O
        # Preview and immediately re-enables would otherwise still get its
        # refusal for up to 5 s. The tick's cached cadence is fine everywhere
        # else; this is the one path where the user is watching and acted.
        reset_process_cache()
        self._preview_disabled_session = False
        # SELF-HEAL: rescue any already-stored sub-minimum tile size before a
        # single tile is spawned. Same shape as the clamp_visible write-back for
        # stranded POSITIONS — the pure helper reports whether it corrected
        # anything and we persist only then, so a healthy config is never
        # rewritten (and the helper is a fixpoint, so this can only fire once).
        # Boot, not tick: a user who cannot see or grab a tile also cannot fix
        # it, so the rescue has to happen without them doing anything.
        if preview_layout.heal_preview_sizes(self._preview_cfg()):
            log.info("[preview] healed sub-minimum saved tile size(s) to the "
                     "%dx%d floor", preview_layout.MIN_TILE_W,
                     preview_layout.MIN_TILE_BODY_H)
            self._save_config()
        # Native captions no longer consume overlay.rules (only the Eve-O label
        # overlay does); the seed is kept so a native-first user who later
        # switches to Eve-O mode finds the starter rules (same as _overlay_enable).
        self._overlay_seed_rules_if_empty()
        # C2: resolve the real foreground/win32 backend for the hide-on-lost-focus
        # and hide-active rules (lazy real singleton; tests inject their own fake
        # or leave it None to mean "no foreground info → always focused").
        if self._preview_win32 is None:
            try:
                self._preview_win32 = eve_client_tracker._real_win32()
            except Exception:
                self._preview_win32 = None
        # Linux/X11 thumbnail backend. Wine's DwmRegisterThumbnail is a
        # permanent E_NOTIMPL stub, so under Wine the tiles are handed the
        # native X11 helper instead of the DWM singleton. DEAD ON WINDOWS:
        # is_wine() is False there, the factory is never called, and
        # _preview_thumb_backend stays None (= today's behaviour, byte for
        # byte). make_backend returns IMMEDIATELY with the helper still
        # 'starting' -- the UI thread never pays a spawn budget -- so nothing
        # here blocks; the tick gates real work on backend.ready.
        _lin_cfg = self._preview_cfg()
        if (getattr(self, "_preview_thumb_backend", None) is None
                and _lin_cfg.get("linux_backend", "auto") != "off"
                and wine_detect.is_wine()):
            try:
                self._preview_thumb_backend = self._preview_backend_factory(
                    _lin_cfg, log)
            except Exception:
                log.exception("[x11] preview backend factory failed")
                self._preview_thumb_backend = None
            if self._preview_thumb_backend is not None:
                # INJECTION, not an import: window_activator stays the ONE
                # module allowed to touch a client window and must keep
                # importing clean on real Windows, so the X11 focus rung of
                # its Wine ladder is handed to it here and cleared again in
                # _preview_teardown. Kept OUTSIDE the factory's own try/except
                # (own try/except below) so a raising injection can never be
                # mistaken for a failed factory call and drop an otherwise-live
                # backend -- a failure here just leaves activation on the
                # default ladder instead of stranding the tiles.
                try:
                    window_activator.set_wine_activator(
                        x11_thumbs.wine_activator(self._preview_thumb_backend))
                except Exception:
                    log.exception("[x11] wine activator injection failed")
                # Same shape for monitor pinning: Wine's own enumeration has
                # been caught reporting a DPI-scaled rect (1280x720 for a
                # 1920x1080 panel), and plan_move's FILL branch would resize
                # the client to it. The wrapper cross-checks Wine's list
                # against the helper's X layout and defers the pin until it
                # can. Cleared in _preview_teardown. A failure here leaves the
                # plain (Wine) enumerator in place rather than stranding
                # anything.
                try:
                    base = getattr(self, "_preview_monitor_win32", None)
                    if not isinstance(base, x11_thumbs.WineMonitorEnumerator):
                        self._preview_monitor_win32 = \
                            x11_thumbs.WineMonitorEnumerator(
                                self._preview_thumb_backend,
                                base if base is not None
                                else monitor_pin._real_monitor_win32(),
                                mode=_lin_cfg.get("linux_monitor_check",
                                                  "auto"))
                except Exception:
                    log.exception("[x11] monitor enumerator injection failed")
            if self._preview_thumb_backend is None:
                # Fail VISIBLE: the always-packed hotkey-status line is the one
                # place a Linux user sees WHY every tile is about to strand.
                self._preview_set_hotkey_status(
                    "Linux previews: helper could not start - see fctool.log")
        # COLD START under "Hotkeys only while EVE is focused": begin SUSPENDED.
        # Nothing has sampled the foreground yet, and the fail-safe direction is
        # "the user's keys belong to whatever they are typing into" — so the
        # bindings are not registered at all until the first tick sees an EVE
        # client in the foreground and resumes them (≤250 ms with tiles up, ≤2 s
        # on the idle probe cadence). With the flag off this is a plain False and
        # registration is unchanged.
        self._preview_hotkeys_gated = bool(
            self._preview_cfg().get("hotkeys_eve_only", False))
        try:
            self._preview_restart_hotkeys()   # lazy service create + register
        except Exception:
            # Registration itself blew up, so _preview_surface_hotkey_problems
            # never ran — say so here or every hotkey is dead in silence.
            log.exception("[preview] hotkey registration failed on enable")
            self._preview_set_hotkey_status(
                "Global hotkeys could not be registered - see the log.")
        # Presses land in the service queue instantly; give them a consumer that
        # runs on their own timescale instead of the 250 ms/2 s controller tick.
        # Armed unconditionally (not gated on the service existing) so a hotkey
        # service created later — the settings dialog's re-register path — is
        # picked up without a mode bounce; the drain no-ops while there is none.
        self._preview_arm_fast_drain()
        self._preview_start_gamelog()         # B6: damage-flash source
        # ESI poller: the single writer of _overlay_states / _overlay_state_ts /
        # _preview_layer_hp. In native mode _preview_tracked_names routes it to
        # the live client tiles, feeding captions (rule labels + doctrine tags),
        # status dots and the damage-flash base-HP pool. Idempotent (no-op while
        # a poller is already alive).
        self._overlay_start_poller()
        if self._preview_after_id is None:
            self._preview_tick()

    def _preview_disable_native(self):
        self._preview_teardown()

    def _preview_disable_session(self):
        """A tracker/Win32 failure disables native previews for THIS session only
        (the config mode is untouched).

        LOUD on purpose. The teardown it runs also STOPS THE HOTKEY SERVICE, so
        every global cycle/focus key goes dead here — and the only trace used to
        be the per-tick exception traceback, which names the tick, not the
        consequence. Says so in the log AND on the hotkey status line so a user
        whose keys stopped working can find out why."""
        self._preview_disabled_session = True
        log.warning("[preview] native previews disabled for this session after "
                    "repeated tick failures - global hotkeys are off until "
                    "FCPreview is re-enabled")
        self._preview_teardown()
        self._preview_set_hotkey_status(
            "FCPreview stopped after repeated errors - global hotkeys are off "
            "until you switch it back on. See the log for what failed.")

    def _preview_teardown(self):
        self._preview_blocked_by = ""
        try:
            if self._preview_after_id is not None:
                try:
                    self.root.after_cancel(self._preview_after_id)
                except Exception:
                    pass
                self._preview_after_id = None
            self._preview_cancel_fast_drain()     # the second hotkey-queue consumer
            # A pending hotkey switch is session state, not config: a mode bounce must
            # not leave the next session's first cycle press anchored on a dead key.
            self._preview_pending_switch = None
            self._preview_fresh_switch = None     # hwnd-keyed: dies with the session
            # Same for the stranded-tile book: hwnds do not survive a mode bounce,
            # and the next enable spawns everything fresh anyway.
            self._preview_spawn_retry = {}
            self._preview_eveo_resume = False     # the EVE-O respawn edge is session state
            self._preview_diff_stale = False
            self._preview_retire_all_tiles()
            self._preview_all_clients = {}
            self._preview_clients = {}
            self._preview_summary_keys_last = None
            # The active-highlight anchor is an HWND, i.e. session state: hwnds do
            # not survive a mode bounce, and a stale one could only ever match a
            # recycled window. _preview_last_key deliberately survives (it is the
            # cycle anchor and a char key, not a window).
            self._preview_active_hwnd = None
            self._preview_stop_gamelog()          # B6: stop the damage-flash source
            # Stop the ESI poller and clear its outputs (symmetry with
            # _overlay_teardown; also covers _preview_disable_session). A mode
            # switch then leaves exactly ONE poller: the follow-up enable creates a
            # fresh stop Event + thread, and "off" leaves zero.
            self._overlay_stop_poller()
            self._overlay_states = {}
            self._overlay_state_ts = {}
            self._overlay_fleet_retry_at = {}     # 404 backoff is session state too
            self._preview_layer_hp = {}
            self._preview_intel_reach = {}        # poller-written balls die with it
            # Which window belonged to which account is session state by design:
            # hwnds do not survive a mode bounce, and the next enable re-learns
            # every one of them from the first tick's spawn.
            self._preview_hwnd_account = {}
            # The login-account tracker rides the same session-only lifecycle: a
            # re-enable re-seeds every login on its first spawn.
            self._preview_login_acct = {}
            # The implant verdicts go with them -- AND their fetch stamps, so a
            # re-enable re-asks on first sight instead of sitting icon-less behind
            # a stale 300 s gate. The SDE table survives: it is static bundle data,
            # not session state.
            self._preview_implant_labels = {}
            self._preview_implant_ts = {}
            self._preview_video_labels = {}
            # Clear any native on-video labels off the shared overlay so a mode switch
            # (native → off / eveo_labels) never leaves stale native labels lingering.
            # eveo_labels repaints its own labels on its next tick.
            if self._overlay is not None:
                try:
                    self._overlay.set_labels([])
                except Exception:
                    pass
            svc = self._preview_hotkeys
            if svc is not None:
                try:
                    svc.stop()      # a suspended service has no thread → plain no-op
                except Exception:
                    pass
                self._preview_hotkeys = None
            # The Linux/X11 helper dies with the mode, exactly like the hotkey
            # service above: close() is idempotent and bounded (<= ~2 s), and the
            # next enable builds a fresh backend + helper process. Cleared BEFORE
            # the close so a raising backend can never be closed twice.
            be = getattr(self, "_preview_thumb_backend", None)
            self._preview_thumb_backend = None
            # Un-register the X11 focus rung BEFORE the helper dies: window_activator
            # would otherwise keep calling into a closed backend (total by contract,
            # so it would only ever log a warning, but activation would silently stop
            # working until the next enable). No-op on Windows, where nothing was
            # ever registered.
            try:
                window_activator.set_wine_activator(None)
            except Exception:
                log.exception("[x11] clearing the Wine activator failed")
            # Same for the monitor enumerator: the Wine wrapper holds this
            # backend, so it must not outlive it. None = the lazy real singleton,
            # which is what Windows always had (nothing is cleared there because
            # nothing was ever installed).
            if isinstance(getattr(self, "_preview_monitor_win32", None),
                          x11_thumbs.WineMonitorEnumerator):
                self._preview_monitor_win32 = None
            # ...and its ONE bounded retry set: hwnds/keys are session state, and
            # a stale pending key surviving a mode bounce would silently block
            # that key's retry on the next enable (see _preview_pin_retry_later).
            self._preview_pin_retries = set()
            if be is not None:
                try:
                    be.close()
                except Exception:
                    log.exception("[x11] preview backend close failed")
            # The focus gate is edge state on a service that no longer exists. Reset
            # it so the next enable re-evaluates from scratch (and so a teardown that
            # happened mid-suspend cannot leave the next session refusing to
            # register against a service it never gated).
            self._preview_hotkeys_gated = False
            self._preview_gate_miss = 0     # ...and its Wine debounce counter
            fl = getattr(self, "_preview_flush_save_config", None)
            if callable(fl):
                fl()
        finally:
            self._preview_release_owner_lock()

    def _preview_tick(self):
        """Reschedule the native controller while native mode is active (mirrors
        _overlay_tick's cadence tail). 250 ms with tiles, 2 s slow probe idle."""
        if self._preview_cfg().get("mode") != "native" or self._preview_disabled_session:
            self._preview_after_id = None
            return
        status = self._preview_native_tick_body()
        self._preview_status = status       # bare: the prefix is label-only
        if getattr(self, "_preview_status_label", None) is not None:
            try:
                self._preview_status_label.config(text=_linux_status_text(
                    getattr(self, "_preview_thumb_backend", None), status))
            except tk.TclError:
                pass
        # Heartbeat the Gamelogs diagnostic from the monitor's cached snapshot
        # (no Tk-thread IO — the worker computed it). Guarded so tick hosts that
        # don't build the settings row are unaffected.
        _gl = getattr(self, "_preview_update_gamelog_status", None)
        if _gl is not None:
            _gl()
        if self._preview_disabled_session:
            self._preview_after_id = None
            return
        tick_ms = getattr(self, "_OVERLAY_TICK_MS", 250)
        probe_ms = getattr(self, "_OVERLAY_PROBE_MS", 2000)
        delay = tick_ms if self._preview_tiles else probe_ms
        self._preview_after_id = self.root.after(delay, self._preview_tick)

    def _preview_implant_refresh(self, auth, key):
        """Poller-thread hook: keep ONE character's major-implant verdict fresh.

        Publishes ``_preview_implant_labels[key] = tuple[str, ...]`` -- the
        summarised verdict ONLY, never the raw type ids: classification runs
        here, on the poller thread, so the Tk tick does nothing but read a
        tuple. Single-writer (this method) / single-reader (the tick), the
        _preview_intel_reach discipline; touches no Tk.

        Five early returns, in the order the code takes them:

        * the FEATURE GATE: no native FCPreview tiles to draw an icon on, or the
          "Implant icon" box unticked, and this costs nothing at all. It is the
          first thing checked because it is the only one that can spare the
          whole pass: without it the refresh spent one /implants/ call per
          scoped character per _PREVIEW_IMPLANT_REFRESH_S with previews switched
          off entirely (the "off feature must never pay" rule the intel-flash
          ball BFS follows for the same reason). A host with no _preview_cfg at
          all has no gate to read and simply falls through to the next return;
        * a blank key (a client sitting at character select) has nothing to
          publish under;
        * a host without the two poller-owned dicts is not a preview host at
          all (the bare unit hosts) -- nothing to write into;
        * a token without esi-clones.read_implants.v1 is NEVER fetched -- no
          call, no log, no icon. Every pre-2026-07-25 token lacks the scope
          until the owner re-authorises, and a 403 costs 5 of the 100/60s ESI
          error budget, so this is the same inert-on-upgrade behaviour the
          reminder has;
        * one fetch per character per _PREVIEW_IMPLANT_REFRESH_S. The stamp is
          written BEFORE the fetch and is therefore an ATTEMPT stamp, not a
          success stamp: a persistently failing fetch must re-ask on that
          cadence and not on every poll pass (/implants/ rides the per-character
          char-detail bucket, 600 tokens / 15 min). The accepted cost is that a
          fetch that faults on FIRST sight leaves the character icon-less for
          one refresh period.

        A fault (raise, or the adapter's None) degrades to "no change": the
        previous verdict stands, so the icon never flickers off on one bad poll.
        Never raises -- a broken icon must not take the poller down."""
        try:
            # getattr-guarded exactly like the two hooks that call this one
            # (the implant reminder and the intel-flash reach block above): a
            # bare SimpleNamespace host has no _preview_cfg, and reaching for
            # it unguarded would raise straight into this method's own outer
            # except -- one UNTHROTTLED log.exception per character per poll
            # pass, and the "not a preview host" early return below would never
            # be reached at all. No accessor => no gate to apply; the dict
            # check below is then what turns such a host away.
            cfg_fn = getattr(self, "_preview_cfg", None)
            if cfg_fn is not None:
                pcfg = cfg_fn()
                # The fallback comes from _PREVIEW_DEFAULTS, not a literal: it
                # is unreachable (_preview_cfg materialized the key) but two
                # readers disagreeing about ONE key's default is the failure
                # shape this subsystem keeps repeating -- the compose side
                # reads the same owner.
                if (pcfg.get("mode") != "native"
                        or not pcfg.get(
                            "implant_icon",
                            PreviewWiringMixin._PREVIEW_DEFAULTS["implant_icon"])):
                    return
            key = str(key or "").strip().lower()
            if not key:
                return
            labels = getattr(self, "_preview_implant_labels", None)
            stamps = getattr(self, "_preview_implant_ts", None)
            if labels is None or stamps is None:
                return
            if not auth.has_scope(_IMPLANTS_SCOPE):
                return
            now = time.monotonic()
            last = stamps.get(key)
            if last is not None and (now - last) < _PREVIEW_IMPLANT_REFRESH_S:
                return
            stamps[key] = now
            try:
                ids = auth.get_implants()
            except Exception:
                ids = None
            if ids is None:
                logged = getattr(self, "_preview_implant_logged_at", None)
                if (logged is None
                        or (now - logged) >= _PREVIEW_IMPLANT_LOG_EVERY_S):
                    self._preview_implant_logged_at = now
                    log.warning("[preview] implants fetch failed for %s - "
                                "keeping the last icon verdict", key)
                return
            self._preview_implant_logged_at = None
            table = getattr(self, "_preview_implant_table", None)
            if table is None:
                # Parsed at most once per session, off the Tk thread (the
                # module memoizes too; the instance attribute is what makes
                # "once" visible at this seam and injectable in tests).
                table = implant_reminder.load_implant_table()
                self._preview_implant_table = table
            cfg = implant_reminder.normalize_config(
                self.config.get("implant_reminder"))
            labels[key] = implant_reminder.summary_labels(
                implant_reminder.classify(ids, table, cfg))
        except Exception:
            log.exception("[preview] implant verdict refresh failed")

    def _preview_tracked_names(self):
        """Lowercased character names the ESI poller should refresh, routed by
        preview mode so the same poll loop serves both label modes:
          - eveo_labels: the currently-enumerated EVE-O thumbnails;
          - native: the live native-preview clients (login screens excluded).
        Both write into the single self._overlay_states dict — single-writer
        invariant preserved (only the poller thread writes it)."""
        if self._preview_cfg().get("mode") == "native":
            return [c.char_name.strip().lower()
                    for c in self._preview_clients.values() if not c.is_login]
        return [t.char_name.strip().lower() for t in self._overlay_thumbs_fn()]

    def _build_preview_section(self, parent):
        cfg = self._overlay_cfg()
        pcfg = self._preview_cfg()

        # DRY tooltip binder — reuses the app-wide tooltip helper
        # (_show_tooltip/_hide_tooltip) so every preview control gets one concise
        # plain-English hint on hover. `t=text` captures per-widget copy.
        def _tip(widget, text):
            widget.bind("<Enter>", lambda e, t=text: self._show_tooltip(e, t))
            widget.bind("<Leave>", lambda e: self._hide_tooltip())
            # Record the copy on the widget too. Harmless at runtime, and it lets
            # headless tests assert tooltip content without relying on synthetic
            # <Enter> delivery (unreliable for classic tk widgets when unmapped).
            try:
                widget._fctool_tooltip = text
            except Exception:
                pass

        # Native rows collected here so the mode radio can enable/disable them
        # as a group (native controls are inert unless mode == "native").
        self._preview_native_widgets = []

        # Row 1: three mode BUTTONS (Off / Eve-O Preview Enhancement / FCPreview)
        # + live status label. The active mode's button turns green with a leading
        # checkmark; the others keep the dark style. Toggling mode never touches
        # saved layouts/hotkeys. Internal mode keys are unchanged (off / eveo_labels
        # / native) so no config migration is needed.
        row1 = tk.Frame(parent, bg=BG_DARK)
        row1.pack(fill=tk.X, padx=20, pady=2)
        # _preview_mode_var is retained (StringVar mirror of the current mode) so
        # existing callers/tests that read it keep working; the buttons drive it.
        self._preview_mode_var = tk.StringVar(value=pcfg.get("mode", "off"))
        self._preview_mode_buttons = {}
        for value, text in self._PREVIEW_MODE_BUTTONS:
            btn = tk.Button(
                row1, text=text, font=("Consolas", 10),
                relief=tk.RIDGE, bd=1, padx=8, pady=1, cursor="hand2",
                command=lambda v=value: self._preview_set_mode(v))
            btn.pack(side=tk.LEFT, padx=(0, 6))
            self._preview_mode_buttons[value] = btn
        _tip(self._preview_mode_buttons["off"],
             "Off: no previews. 'Eve-O Preview Enhancement' labels your Eve-O "
             "thumbnails; 'FCPreview' shows native live previews inside FCTool.")
        _tip(self._preview_mode_buttons["eveo_labels"],
             "Eve-O Preview Enhancement: label the Eve-O Preview thumbnails you "
             "already run — FCTool draws captions on them, it doesn't make the "
             "thumbnails itself.")
        _tip(self._preview_mode_buttons["native"],
             "FCPreview: FCTool renders its own native live preview tiles of each "
             "EVE client inside the app (no Eve-O Preview needed).")
        self._preview_status_label = tk.Label(
            row1, text=self._preview_status_text(), font=("Consolas", 9),
            fg=FG_DIM, bg=BG_DARK, anchor=tk.W)
        self._preview_status_label.pack(side=tk.LEFT, padx=12)

        # Per-mode option panels. Only the active mode's panel is packed (below the
        # buttons row, above the fine print) so the settings window never shows
        # controls for a mode you aren't using. 'off' has no panel.
        self._preview_panel_off = None
        self._preview_panel_labels = tk.Frame(parent, bg=BG_DARK)
        self._preview_panel_native = tk.Frame(parent, bg=BG_DARK)

        # Shared overlay-label controls (size / color / anchor + Label rules…). The
        # same overlay cfg keys drive labels in BOTH Eve-O-Enhancement and FCPreview
        # (native captions reuse the same label rules), so this single frame is
        # re-homed into whichever active panel needs it (see _preview_show_mode_panel).
        self._preview_shared_overlay_frame = tk.Frame(parent, bg=BG_DARK)
        shared = self._preview_shared_overlay_frame

        # Row 2: size / color / anchor, grid-aligned, applied live
        row2 = tk.Frame(shared, bg=BG_DARK)
        row2.pack(fill=tk.X, pady=2)
        tk.Label(row2, text="Size", font=("Consolas", 10), fg=FG_TEXT,
                 bg=BG_DARK).grid(row=0, column=0, padx=(0, 4), sticky=tk.W)
        # Same class of startup-crash gap as the preview twins below, one
        # config namespace over (overlay.font_size, not preview.*): a
        # hand-edited value used to raise this int() at Settings-build time.
        # finite_or -> the existing 11 default, displayed only. UNLIKE the
        # preview panel's _PREVIEW_NATIVE_VARS, this row has no shadow/_put
        # skip-rule at all -- _overlay_apply_style unconditionally writes
        # `cfg["font_size"] = int(self._overlay_size_var.get())` on EVERY
        # call, including one triggered by the sibling color/anchor controls
        # on this same row. So the garbage survives only until the build
        # completes; touching ANYTHING on this row (not just Size) persists
        # the now-coerced 11, exactly as it would if the user had typed 11
        # themselves. That is pre-existing (this fix changes only what a
        # garbage value DISPLAYS as, not this row's write-back shape).
        self._overlay_size_var = tk.IntVar(
            value=int(damage_flash.finite_or(cfg.get("font_size", 11), 11.0)))
        size_spin = tk.Spinbox(
            row2, from_=8, to=24, width=4, textvariable=self._overlay_size_var,
            font=("Consolas", 10), bg=BG_ENTRY, fg=FG_WHITE,
            insertbackground=FG_WHITE, command=self._overlay_apply_style)
        # save-on-type + arrow (house rule)
        size_spin.bind("<KeyRelease>", lambda e: self._overlay_apply_style())
        size_spin.grid(row=0, column=1, padx=(0, 16))
        _tip(size_spin, "Font size of the on-video label text drawn over each "
                        "preview / thumbnail.")

        tk.Label(row2, text="Color", font=("Consolas", 10), fg=FG_TEXT,
                 bg=BG_DARK).grid(row=0, column=2, padx=(0, 4), sticky=tk.W)
        self._overlay_color_val = cfg.get("color", "#ffffff")
        self._overlay_color_btn = tk.Button(
            row2, text="●", font=("Consolas", 12), width=3,
            fg=self._overlay_color_val, bg=BG_ENTRY, activebackground=BG_ENTRY,
            relief=tk.RIDGE, command=self._overlay_cycle_color)
        self._overlay_color_btn.grid(row=0, column=3, padx=(0, 16))
        _tip(self._overlay_color_btn,
             "Click to cycle the label text colour (Eve-O labels, and "
             "FCPreview's Caption strips; 'Text over video' uses its own "
             "Text color).")

        self._overlay_anchor_label = tk.Label(
            row2, text="Position", font=("Consolas", 10), fg=FG_TEXT,
            bg=BG_DARK)
        self._overlay_anchor_label.grid(row=0, column=4, padx=(0, 4), sticky=tk.W)
        self._overlay_anchor_var = tk.StringVar(
            value=self._OVERLAY_CFG_TO_ANCHOR.get(cfg.get("anchor", "top-left"),
                                                  "Top-left"))
        self._overlay_anchor_combo = ttk.Combobox(
            row2, textvariable=self._overlay_anchor_var, values=self._OVERLAY_ANCHORS,
            state="readonly", width=12, font=("Consolas", 10))
        self._overlay_anchor_combo.grid(row=0, column=5)
        self._overlay_anchor_combo.bind("<<ComboboxSelected>>",
                                        lambda e: self._overlay_apply_style())
        _tip(self._overlay_anchor_combo,
             "Which corner the label sits in — applies to Eve-O Preview "
             "Enhancement mode only (FCPreview always draws it at the bottom "
             "of each tile).")
        # Anchor only affects EVE-O-Enhancement thumbnails; native tiles draw the
        # label/location at the bottom of the tile (strips, or the 'Text over
        # video' band). Grey it out when mode == native.
        self._preview_sync_anchor_enabled()

        # Row 3 (shared frame): Label rules… button (rules + manual tags modal).
        # Only the Eve-O overlay consumes these rules / overrides now (an FCPreview
        # tile no longer draws a role label), so _preview_show_mode_panel packs
        # this row in Eve-O Enhancement mode and hides it in FCPreview mode.
        row3 = tk.Frame(shared, bg=BG_DARK)
        row3.pack(fill=tk.X, pady=2)
        self._overlay_labels_row = row3
        labels_btn = ttk.Button(row3, text="Labels", style="Dark.TButton",
                                command=self._open_overlay_rules_dialog)
        labels_btn.pack(side=tk.LEFT)
        self._overlay_labels_button = labels_btn
        _labels_tip = (
            "Define how thumbnails are labelled from your own ESI data "
            "(ship group, type, system…). Overrides pin custom text per "
            "character. Eve-O Enhancement mode only.")
        _tip(labels_btn, _labels_tip)

        # ── FCPreview settings categories ────────────────────────────────────
        # ~30 controls in one always-visible wall is what this section grew
        # into. The cure is the reveal pattern the mode buttons above already
        # use: a row of category buttons, with exactly ONE category frame packed
        # beneath it at a time. Which category is showing is SESSION-only (no
        # config key): it is a view, not a setting. Nothing about any option
        # changes here — same vars, same commands, same config keys, same
        # tooltips; only which row each control sits on.
        self._preview_settings_category = "display"
        self._preview_cat_buttons = {}
        self._preview_cat_frames = {}
        cat_row = tk.Frame(self._preview_panel_native, bg=BG_DARK)
        cat_row.pack(fill=tk.X, pady=(0, 4))
        self._preview_cat_row = cat_row
        for value, text in self._PREVIEW_SETTINGS_CATEGORIES:
            cat_btn = tk.Button(
                cat_row, text=text, font=("Consolas", 10),
                relief=tk.RIDGE, bd=1, padx=8, pady=1, cursor="hand2",
                bg=BG_ENTRY, fg=FG_TEXT,
                command=lambda v=value: self._preview_set_settings_category(v))
            cat_btn.pack(side=tk.LEFT, padx=(0, 6))
            self._preview_cat_buttons[value] = cat_btn
            # Created UNPACKED: _preview_set_settings_category packs exactly one
            # of them, always before the always-visible hotkey-status row below.
            self._preview_cat_frames[value] = tk.Frame(
                self._preview_panel_native, bg=BG_DARK)
        # The category buttons stay OUT of _preview_native_widgets on purpose:
        # that list exists to grey the native controls in the other two modes,
        # and the whole native panel is unpacked then, so they are unreachable
        # anyway — registering them would buy nothing but churn.
        _tip(self._preview_cat_buttons["display"],
             "Display settings: tile size, opacity, the on-video label controls, "
             "captions, and the markers drawn on each tile.")
        _tip(self._preview_cat_buttons["alerts"],
             "Alert settings: intel flash, damage flash, decloak alert, and the "
             "Gamelogs source they read.")
        _tip(self._preview_cat_buttons["visibility"],
             "Visibility settings: which characters get a preview, and when "
             "previews hide themselves or minimize the client you just left.")
        _tip(self._preview_cat_buttons["layout"],
             "Layout settings: snapping, per-account positions, locking, the "
             "arrange buttons, EVE-O layout import, and the reset.")
        _tip(self._preview_cat_buttons["hotkeys"],
             "Hotkey settings: the focus/cycle hotkey editors and the "
             "only-while-EVE-is-focused gate.")
        cat_display = self._preview_cat_frames["display"]
        cat_alerts = self._preview_cat_frames["alerts"]
        cat_visibility = self._preview_cat_frames["visibility"]
        cat_layout = self._preview_cat_frames["layout"]
        cat_hotkeys = self._preview_cat_frames["hotkeys"]

        # ── Display ▸ row 1 (native): tile geometry + inactive opacity ───────
        rowN = tk.Frame(cat_display, bg=BG_DARK)
        rowN.pack(fill=tk.X, pady=2)
        # First Display row — the shared overlay-label row is packed *before* it
        # so the label controls sit at the top of the Display category.
        # `_preview_native_first_row` is the historical name for the same frame.
        self._preview_display_first_row = rowN
        self._preview_native_first_row = rowN
        w = self._preview_native_widgets

        # Tile size: ONE label owning TWO spinboxes, "Tile size [w] × [h]". A
        # second label+spinbox pair ("Tile w …  Tile h …") does not fit — this
        # was the widest row in the FCPreview panel before the categories split
        # it up, and the app's minsize is 1000 px (every category row is guarded
        # by test_every_preview_category_row_fits_the_app_minimum_window_width),
        # so replacing the old "Tile w" label is what pays for the extra box.
        tk.Label(rowN, text="Tile size", font=("Consolas", 10), fg=FG_TEXT,
                 bg=BG_DARK).grid(row=0, column=0, padx=(0, 4), sticky=tk.W)
        # A hand-edited tile_w can be non-numeric/overflowing/non-finite
        # (same class of gap as the damage-flash seeds below). 2026-09-27:
        # NOT finite_or (that was the first cut, and it disagreed with
        # itself) -- floor it through preview_layout.clamp_size, the SAME
        # public helper every tile placement/resize already floors through
        # (preview_layout.heal_preview_sizes uses the identical policy on
        # this exact key at boot). finite_or's 384 fallback would have
        # DISPLAYED 384 for garbage while every tile actually rendered at
        # the 120 floor the very next heal -- the row would disagree with
        # itself the moment the user touched anything, the neighbouring
        # height box already uses the floor rule (full_h), and
        # _preview_resolve_size's own docstring below rejects finite_or for
        # this key for the identical reason. The body_h argument is a
        # throwaway (clamp_size floors width and height independently) --
        # only [0] (the floored width) is used. The Spinbox's OWN from_=160
        # then clamps a sub-160 floor up again at widget-creation time
        # (measured Tk fact — from_/to bounds MORE than the arrows for the
        # INITIAL value), so a garbage tile_w now displays 160, matching
        # what heal_preview_sizes would floor it to give or take that one
        # widget-native clamp.
        self._preview_tilew_var = tk.IntVar(
            value=preview_layout.clamp_size(
                pcfg.get("tile_w", 384), preview_layout.MIN_TILE_BODY_H)[0])
        sw = tk.Spinbox(rowN, from_=160, to=960, increment=16, width=4,
                        textvariable=self._preview_tilew_var, font=("Consolas", 10),
                        bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
                        command=lambda: self._preview_apply_native_state(debounce_save=True))
        sw.bind("<KeyRelease>", lambda e: self._preview_apply_native_state(debounce_save=True))
        sw.grid(row=0, column=1, padx=(0, 2))
        w.append(sw)
        _tip(sw, "Width in pixels of each native preview tile. The box beside it "
                 "sets the height — greyed out while 'Fit height' is ticked.")

        tk.Label(rowN, text="×", font=("Consolas", 10), fg=FG_DIM,
                 bg=BG_DARK).grid(row=0, column=2, padx=(0, 2))

        # Tile HEIGHT. The box shows FULL height — body + caption strip, i.e. the
        # whole window the user sees — while `tile_body_h` stays the config unit;
        # preview_layout.full_h / body_h_from_full are the ONE conversion seam on
        # THIS path (the STRIP_H-trap family: three bugs from hand-rolled +20s;
        # the tile-geometry and FC HUD rect paths own their own). Which is
        # also why this var canNOT ride _PREVIEW_NATIVE_VARS — that map's cast is
        # a plain type, with nowhere to put a conversion — so it gets a dedicated
        # read at the apply seam instead (_preview_tileh_value).
        self._preview_tileh_var = tk.IntVar(
            value=preview_layout.full_h(pcfg.get("tile_body_h", 216),
                                        preview_tile.STRIP_H))
        sh = tk.Spinbox(rowN,
                        from_=preview_layout.full_h(preview_layout.MIN_TILE_BODY_H,
                                                    preview_tile.STRIP_H),
                        to=1600, increment=8, width=4,
                        textvariable=self._preview_tileh_var, font=("Consolas", 10),
                        bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
                        command=lambda: self._preview_apply_native_state(debounce_save=True))
        sh.bind("<KeyRelease>", lambda e: self._preview_apply_native_state(debounce_save=True))
        sh.grid(row=0, column=3, padx=(0, 10))
        w.append(sh)
        self._preview_tileh_spin = sh
        _tip(sh, "Total height in pixels of each native preview tile, caption "
                 "strip included. Greyed out while 'Fit height' is ticked: the "
                 "height is snapped to the EVE client's aspect ratio then, and "
                 "anything typed here would be overwritten within a couple of "
                 "seconds.")

        # Auto-fit height (fit_height). A CHECKBUTTON, not a button: this flag is
        # sticky, and a control that can only turn it on is a one-way door (see
        # _preview_toggle_fit_height). It sits immediately right of the size pair
        # it governs (its column moved 2 -> 4 when the h box was inserted). The
        # var rides _PREVIEW_NATIVE_VARS like every other native key, so the
        # apply/shadow machinery persists it.
        self._preview_fit_height_var = tk.BooleanVar(
            value=bool(pcfg.get("fit_height", PreviewWiringMixin._PREVIEW_DEFAULTS["fit_height"])))
        fitb = tk.Checkbutton(
            rowN, text="Fit height", variable=self._preview_fit_height_var,
            command=self._preview_toggle_fit_height, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        fitb.grid(row=0, column=4, padx=(0, 12))
        w.append(fitb)
        self._preview_fit_height_check = fitb
        _tip(fitb, "On: each preview's height is snapped to its EVE client's "
                   "aspect ratio, removing the black bands above and below the "
                   "video — now, and for previews that attach later. Off: heights "
                   "are yours, set by dragging a tile corner or typed into the "
                   "'Tile size' boxes beside this one.")

        tk.Label(rowN, text="Inactive opacity", font=("Consolas", 10), fg=FG_TEXT,
                 bg=BG_DARK).grid(row=0, column=5, padx=(0, 4), sticky=tk.W)
        # Same class of gap as tile_w above: a hand-edited opacity_inactive
        # can be non-numeric/overflowing/non-finite; finite_or already
        # returns a plain float, so this needs no int() floor.
        self._preview_opacity_var = tk.DoubleVar(
            value=damage_flash.finite_or(pcfg.get("opacity_inactive", 0.85), 0.85))
        so = tk.Spinbox(rowN, from_=0.2, to=1.0, increment=0.05, width=5,
                        textvariable=self._preview_opacity_var, font=("Consolas", 10),
                        bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
                        command=lambda: self._preview_apply_native_state(debounce_save=True))
        so.bind("<KeyRelease>", lambda e: self._preview_apply_native_state(debounce_save=True))
        so.grid(row=0, column=6, padx=(0, 16))
        w.append(so)
        _tip(so, "Opacity of preview tiles for clients that are NOT the active "
                 "one (1.0 = fully opaque).")

        # Uniform-vs-individual tile sizing (EVE-O parity default ON): one resize
        # updates the global tile_w/tile_body_h and re-sizes every tile; OFF stores
        # a per-character override. Lives beside the tile-size spin.
        self._preview_uniform_var = tk.BooleanVar(
            value=bool(pcfg.get("uniform_size", True)))
        cbu = tk.Checkbutton(
            rowN, text="Uniform tile size", variable=self._preview_uniform_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbu.grid(row=0, column=7, padx=(0, 8))
        w.append(cbu)
        _tip(cbu, "On: resizing one preview resizes them all; Off: each preview "
                  "keeps its own size.")

        # ── Display ▸ row 2 (native): what the caption/label text says ───────
        rowNCap = tk.Frame(cat_display, bg=BG_DARK)
        rowNCap.pack(fill=tk.X, pady=2)
        # Historical name for the second Display row (was the catch-all row for
        # new FCPreview controls before the categories existed).
        self._preview_native_second_row = rowNCap

        self._preview_captions_var = tk.BooleanVar(value=bool(pcfg.get("captions", True)))
        cbc = tk.Checkbutton(
            rowNCap, text="Captions", variable=self._preview_captions_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbc.grid(row=0, column=0, padx=(0, 8))
        w.append(cbc)
        _tip(cbc, "Show a text caption on each preview tile (the character "
                  "name, status dot and role chip).")

        # (The "Default caption = doctrine tag" checkbox is gone: the role /
        # doctrine-tag label is no longer drawn on a tile. Its config key
        # `doctrine_tag_captions` stays in _PREVIEW_DEFAULTS, unread.)
        self._preview_labels_on_video_var = tk.BooleanVar(
            value=bool(pcfg.get("labels_on_video", True)))
        cblv = tk.Checkbutton(
            rowNCap, text="Label bar (bottom)",
            variable=self._preview_labels_on_video_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cblv.grid(row=0, column=1, padx=(0, 8))
        w.append(cblv)
        _tip(cblv, "Show each pilot's ship type on the tile's single bottom "
                   "line. With Show location also on, the system comes first "
                   "and the ship second, on that same line. The font starts "
                   "at the size set above and shrinks to fit a long name. "
                   "The 'Label text' switch below chooses where it is drawn: "
                   "Caption = a strip below the video, in the colour set "
                   "above; Text over video = a band over the picture, in its "
                   "own 'Text color'.")

        self._preview_show_location_var = tk.BooleanVar(
            value=bool(pcfg.get("show_location", True)))
        cbloc = tk.Checkbutton(
            rowNCap, text="Show location",
            variable=self._preview_show_location_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbloc.grid(row=0, column=2, padx=(0, 8))
        w.append(cbloc)
        _tip(cbloc, "Puts each pilot's current system at the front of the same "
                    "bottom line as the ship type, separated by a dot. The "
                    "font shrinks to fit a long name.")

        # -- Display > row 3 (native): WHERE that bottom text is drawn --------
        # A two-segment switch on ONE StringVar (preview.text_placement) plus
        # the band's text colour and 'Band background'; all three vars ride
        # _PREVIEW_NATIVE_VARS.
        # SEED POLICY: 'Text over video' only where _preview_text_band_wanted
        # says so and the band exists (not under Wine); else 'Caption', NOT
        # written back - the apply's shadow is snapshotted from this var, so
        # an untouched switch never writes.
        # Runs inside __init__ before any heal: nothing here may raise.
        rowNText = tk.Frame(cat_display, bg=BG_DARK)
        rowNText.pack(fill=tk.X, pady=2)
        _band_ok = PreviewWiringMixin._preview_text_band_supported()
        self._preview_text_placement_var = tk.StringVar(
            value=("over_video" if _band_ok
                   and PreviewWiringMixin._preview_text_band_wanted(pcfg) else "caption"))
        _band_wine_tip = ("" if _band_ok else
                          " Text over video needs Windows - it is not "
                          "available under Wine / Proton, so previews keep "
                          "the Caption layout here.")
        _place_tip = (
            "Where each preview draws its bottom line and the DECLOAKED banner. "
            "Caption: in strips below the video, which take their height out "
            "of the picture. Text over video: on a translucent band over the "
            "bottom of the picture, so the text costs no picture height."
            + _band_wine_tip)
        lbl_place = tk.Label(rowNText, text="Label text:", font=("Consolas", 10),
                             fg=FG_TEXT, bg=BG_DARK)
        lbl_place.grid(row=0, column=0, padx=(0, 4), sticky=tk.W)
        _tip(lbl_place, _place_tip)
        self._preview_text_placement_buttons = {}
        for _col, (_value, _text) in enumerate(
                (("caption", "Caption"), ("over_video", "Text over video")), 1):
            # indicatoron=False draws a push button that stays SUNKEN (and
            # takes selectcolor) while its value is the var's; RIDGE when off,
            # like the category buttons above.
            seg = tk.Radiobutton(
                rowNText, text=_text, value=_value, indicatoron=False,
                variable=self._preview_text_placement_var,
                command=self._preview_apply_native_state, font=("Consolas", 10),
                fg=FG_TEXT, bg=BG_ENTRY, selectcolor=BG_SELECT,
                activebackground=BG_ENTRY, activeforeground=FG_TEXT,
                disabledforeground=FG_DIM,    # readable greyed under Wine
                offrelief=tk.RIDGE, bd=1, padx=8, pady=1, cursor="hand2")
            seg.grid(row=0, column=_col, padx=(0, 0 if _col == 1 else 16))
            w.append(seg)
            _tip(seg, _place_tip)
            self._preview_text_placement_buttons[_value] = seg
        # The band's text colour: the damage-flash swatch shape (seeded
        # normalised, untouched never writes, right-click resets, no trace).
        # Enabled in either layout - the colour may be picked first.
        _band_default = preview_band.TEXT_COLOR_DEFAULT
        _band_color_tip = (
            "Click to choose the color of the text drawn over the video (the "
            "'Text over video' layout; Caption keeps the label color set "
            f"above). Right-click to reset to {_band_default}." + _band_wine_tip)
        lbl_band_color = tk.Label(rowNText, text="Text color",
                                  font=("Consolas", 10), fg=FG_TEXT, bg=BG_DARK)
        lbl_band_color.grid(row=0, column=3, padx=(0, 4), sticky=tk.W)
        _tip(lbl_band_color, _band_color_tip)
        self._preview_text_over_video_color_var = tk.StringVar(
            value=normalize_hex_color(pcfg.get("text_over_video_color"),
                                      _band_default))
        sw_band = make_color_swatch(
            rowNText, self._preview_text_over_video_color_var, _band_default,
            title="Text over video color",
            on_change=self._preview_apply_native_state)
        sw_band.grid(row=0, column=4, padx=(0, 16))
        w.append(sw_band)
        _tip(sw_band, _band_color_tip)
        self._preview_text_over_video_color_swatch = sw_band
        # 'Band background', the last cell of this row (after the swatch).
        # Swatch-gated; the seed is display-only (only a stored False
        # unticks), so an untouched box never writes. No TRAILING pad:
        # nothing follows it on this row.
        self._preview_band_background_var = tk.BooleanVar(
            value=PreviewWiringMixin._preview_band_background_wanted(pcfg))
        cb_band_bg = tk.Checkbutton(
            rowNText, text="Band background",
            variable=self._preview_band_background_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT,
            disabledforeground=FG_DIM)    # readable greyed under Wine
        cb_band_bg.grid(row=0, column=5, padx=(0, 0), sticky=tk.W)
        w.append(cb_band_bg)
        _tip(cb_band_bg,
             "Ticked: the text sits on a translucent dark band. Unticked: no "
             "band - the text is drawn straight over the video with a thin "
             "black outline so it stays readable. The DECLOAKED banner always "
             "keeps its yellow background. Only used by 'Text over video'."
             + _band_wine_tip)
        self._preview_band_background_check = cb_band_bg
        # Second gate (Wine), applied by _preview_sync_native_widgets AFTER its
        # bulk loop - the Tile "h" Spinbox pattern.
        self._preview_text_band_widgets = (
            *self._preview_text_placement_buttons.values(), sw_band, cb_band_bg)

        # ── Display ▸ row 4 (native): markers drawn on the tile itself ───────
        rowNMark = tk.Frame(cat_display, bg=BG_DARK)
        rowNMark.pack(fill=tk.X, pady=2)
        self._preview_highlight_var = tk.BooleanVar(
            value=bool(pcfg.get("highlight_active", True)))
        cbh = tk.Checkbutton(
            rowNMark, text="Highlight active", variable=self._preview_highlight_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbh.grid(row=0, column=0, padx=(0, 16))
        w.append(cbh)
        _tip(cbh, "Draw a highlight border around the preview of the currently "
                  "active EVE client.")

        # Major-implants icon on the caption strip (default ON). Ordinary
        # native-checkbutton wiring: the var rides _PREVIEW_NATIVE_VARS, so
        # _preview_apply_native_state persists it like every other flag here.
        self._preview_implant_icon_var = tk.BooleanVar(
            value=bool(pcfg.get("implant_icon", True)))
        cbii = tk.Checkbutton(
            rowNMark, text="Implant icon", variable=self._preview_implant_icon_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        # No TRAILING pad: nothing follows it on this row, so the 8 px every
        # other control here spends on separation would buy nothing.
        cbii.grid(row=0, column=1, padx=(0, 0))
        w.append(cbii)
        self._preview_implant_icon_check = cbii
        _tip(cbii, "Mark previews whose pilot is flying with implants worth "
                   "losing — hover the icon to see which sets, mindlinks and "
                   "hardwirings. Uses the same designation as 'Save my "
                   "implants', and needs that character re-authorised for the "
                   "implants scope.")

        # ── Alerts ▸ row 1 (native): the three border-flash alerts ───────────
        rowAlert = tk.Frame(cat_alerts, bg=BG_DARK)
        rowAlert.pack(fill=tk.X, pady=2)

        # B3: intel flash — tile border flashes red while the pilot's system has
        # a fresh hostile intel note from your own chat logs. Default OFF.
        self._preview_intel_flash_var = tk.BooleanVar(
            value=bool(pcfg.get("intel_flash", False)))
        cbi = tk.Checkbutton(
            rowAlert, text="Intel flash", variable=self._preview_intel_flash_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbi.grid(row=0, column=0, padx=(0, 4))
        w.append(cbi)
        _intel_tip = (
            "Flash a preview's border red when fresh hostile intel is reported "
            "within N gate jumps of that pilot (direct stargates only — "
            "Ansiblexes are deliberately NOT counted). 0 = that pilot's own "
            "system only.")
        _tip(cbi, _intel_tip)

        # Gate-jump radius for the flash above. Direct stargates only (no
        # Ansiblex edges, by design). Clamped 0..7 where it is STORED and again
        # where it is read — a Spinbox's from_/to bounds its ARROWS only.
        self._preview_intel_jumps_var = tk.IntVar(
            value=_preview_intel_radius(pcfg))
        sij = tk.Spinbox(rowAlert, from_=0, to=_PREVIEW_INTEL_JUMPS_MAX, width=3,
                         textvariable=self._preview_intel_jumps_var,
                         font=("Consolas", 10), bg=BG_ENTRY, fg=FG_WHITE,
                         insertbackground=FG_WHITE,
                         command=self._preview_apply_native_state)
        sij.bind("<KeyRelease>", lambda e: self._preview_apply_native_state())
        sij.grid(row=0, column=1, padx=(0, 2))
        self._preview_intel_jumps_spin = sij
        w.append(sij)
        _tip(sij, _intel_tip)
        _lbl_ij = tk.Label(rowAlert, text="jumps", font=("Consolas", 10),
                           fg=FG_TEXT, bg=BG_DARK)
        _lbl_ij.grid(row=0, column=2, padx=(0, 16), sticky=tk.W)
        w.append(_lbl_ij)
        _tip(_lbl_ij, _intel_tip)

        # B6: damage flash — tile border pulses on incoming damage read from
        # your OWN combat Gamelogs: RED for player hits (always, in either
        # mode), ORANGE for NPC hits (gated by the "Flash on" mode and the
        # "NPC damage" toggle; 2026-09-26). Colours and toggle live in the row
        # below the tuning row. Default ON. Native-mode only (eveo_labels has
        # no tiles to flash).
        self._preview_damage_flash_var = tk.BooleanVar(
            value=bool(pcfg.get("damage_flash", True)))
        cbdf = tk.Checkbutton(
            rowAlert, text="Damage flash", variable=self._preview_damage_flash_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbdf.grid(row=0, column=3, padx=(0, 16))
        w.append(cbdf)
        _tip(cbdf, "Pulse a preview's border when that character takes incoming "
                   "damage in your own combat logs — red for players, orange for "
                   "NPCs (tune it in the rows below).")

        # Decloak alert — when one of YOUR chars is decloaked (proximity or a
        # Mobile Observatory), read from your own combat logs, its tile flashes
        # yellow + shows a DECLOAKED banner for 10s. Optional spoken cue (OFF by
        # default). Native-mode only. Mirrors the label-bar / show-location vars.
        self._preview_decloak_flash_var = tk.BooleanVar(
            value=bool(pcfg.get("decloak_flash", True)))
        cbdk = tk.Checkbutton(
            rowAlert, text="Decloak alert",
            variable=self._preview_decloak_flash_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbdk.grid(row=0, column=4, padx=(0, 16))
        w.append(cbdk)
        _tip(cbdk, "Flashes the tile yellow and shows a DECLOAKED banner for 10s "
                   "when that character is decloaked (proximity or Mobile "
                   "Observatory), read from your own combat logs. Suppressed "
                   "while that client is the focused window.")

        self._preview_decloak_audio_var = tk.BooleanVar(
            value=bool(pcfg.get("decloak_audio", False)))
        cbdka = tk.Checkbutton(
            rowAlert, text="Decloak audio cue",
            variable=self._preview_decloak_audio_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbdka.grid(row=0, column=5, padx=(0, 8))
        w.append(cbdka)
        _tip(cbdka, "Plays a spoken \"Decloaked\" alert when it happens. "
                    "Off by default.")

        # ── Alerts ▸ row 2 (native): damage-flash tuning ─────────────────────
        # Mode picks 'Any damage' (log-only default; no HP/ESI gate) or
        # 'Threshold' (pct-of-reference) — for NPC damage only since
        # 2026-09-26; player hits always pulse red. The pct + reference
        # controls are shown ONLY in threshold mode; window/cooldown apply to
        # both (window is also the pulse hold). All live-applied.
        rowN3 = tk.Frame(cat_alerts, bg=BG_DARK)
        rowN3.pack(fill=tk.X, pady=2)

        tk.Label(rowN3, text="Flash on", font=("Consolas", 10), fg=FG_TEXT,
                 bg=BG_DARK).grid(row=0, column=0, padx=(0, 4), sticky=tk.W)
        # Human labels ↔ stored mode values.
        self._preview_dmg_mode_labels = {"any": "Any damage",
                                         "threshold": "Threshold"}
        self._preview_dmg_mode_from_label = {
            v: k for k, v in self._preview_dmg_mode_labels.items()}
        _mode0 = str(pcfg.get("damage_flash_mode", "any"))
        self._preview_dmg_mode_var = tk.StringVar(
            value=self._preview_dmg_mode_labels.get(_mode0, "Any damage"))
        mode_combo = ttk.Combobox(
            rowN3, textvariable=self._preview_dmg_mode_var,
            values=["Any damage", "Threshold"],
            state="readonly", width=11, font=("Consolas", 10))
        mode_combo.grid(row=0, column=1, padx=(0, 12))
        mode_combo.bind("<<ComboboxSelected>>",
                        lambda e: (self._preview_apply_dmg_mode_visibility(),
                                   self._preview_apply_native_state()))
        w.append(mode_combo)
        _tip(mode_combo,
             "Which NPC hits pulse orange. Any damage: every NPC hit in your "
             "combat logs. Threshold: only once NPC damage passes a % of the "
             "ship's HP. Player hits always pulse red.")

        # pct label+spin (threshold-only; grid_remove'd in any mode below).
        self._preview_dmg_pct_lbl = tk.Label(rowN3, text="Flash %",
                                             font=("Consolas", 10), fg=FG_TEXT,
                                             bg=BG_DARK)
        self._preview_dmg_pct_lbl.grid(row=0, column=2, padx=(0, 4), sticky=tk.W)
        # int() of coerce_pct's return can never raise: the tracker's coercer
        # already resolved a hand-edited garbage/overflow/non-finite value to
        # a finite float (see damage_flash.coerce_pct / finite_or) — the
        # Settings seed reuses that exact policy so the BUILD can't crash on
        # the same config the tick already tolerates (known gap, closed
        # 2026-09-26).
        self._preview_dmg_pct_var = tk.IntVar(value=int(damage_flash.coerce_pct(pcfg)))
        spct = tk.Spinbox(rowN3, from_=1, to=100, width=4,
                          textvariable=self._preview_dmg_pct_var, font=("Consolas", 10),
                          bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
                          command=self._preview_apply_native_state)
        spct.bind("<KeyRelease>", lambda e: self._preview_apply_native_state())
        spct.grid(row=0, column=3, padx=(0, 12))
        self._preview_dmg_pct_spin = spct
        w.append(spct)
        _tip(spct, "Threshold mode only: how much NPC damage (as a % of the "
                   "reference HP) within the window triggers an orange pulse.")

        tk.Label(rowN3, text="Window s", font=("Consolas", 10), fg=FG_TEXT,
                 bg=BG_DARK).grid(row=0, column=4, padx=(0, 4), sticky=tk.W)
        # Same policy as the pct seed above (damage_flash.coerce_window_s).
        # coerce_window_s can return a sub-1 value (a hand-edited "0.5" is a
        # finite, positive float — not garbage), which int() would truncate
        # to 0. CORRECTION (2026-09-27, measured): a Spinbox's from_/to does
        # NOT "silently reject" an out-of-range INITIAL textvariable value —
        # it CLAMPS it up to from_ the instant the widget is built
        # (`tk.Spinbox(from_=8, to=24, textvariable=IntVar(value=5))` ->
        # var.get() == 8, verified standalone; the tile_w seed below leans on
        # this same fact instead of fighting it). So this Spinbox's own
        # from_=1 would already float a 0 up to 1 on its own. `max(1, ...)`
        # is kept anyway — explicit, self-documenting intent beats relying on
        # a widget-creation quirk a future reader has no reason to expect.
        self._preview_dmg_window_var = tk.IntVar(
            value=max(1, int(damage_flash.coerce_window_s(pcfg))))
        swin = tk.Spinbox(rowN3, from_=1, to=60, width=4,
                          textvariable=self._preview_dmg_window_var, font=("Consolas", 10),
                          bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
                          command=self._preview_apply_native_state)
        swin.bind("<KeyRelease>", lambda e: self._preview_apply_native_state())
        swin.grid(row=0, column=5, padx=(0, 12))
        w.append(swin)
        _tip(swin, "How many seconds of incoming damage are summed together, and "
                   "how long the pulse is held.")

        tk.Label(rowN3, text="Cooldown s", font=("Consolas", 10), fg=FG_TEXT,
                 bg=BG_DARK).grid(row=0, column=6, padx=(0, 4), sticky=tk.W)
        # Same policy (damage_flash.coerce_cooldown_s); 0 is a VALID cooldown
        # and the Spinbox's from_=0 accepts it, so no floor is needed here
        # (unlike the window seed above).
        self._preview_dmg_cooldown_var = tk.IntVar(
            value=int(damage_flash.coerce_cooldown_s(pcfg)))
        scd = tk.Spinbox(rowN3, from_=0, to=60, width=4,
                         textvariable=self._preview_dmg_cooldown_var, font=("Consolas", 10),
                         bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
                         command=self._preview_apply_native_state)
        scd.bind("<KeyRelease>", lambda e: self._preview_apply_native_state())
        scd.grid(row=0, column=7, padx=(0, 12))
        w.append(scd)
        _tip(scd, "Minimum seconds between pulses on the same preview, so a steady "
                  "beating doesn't strobe.")

        # reference label+combo (threshold-only).
        self._preview_dmg_ref_lbl = tk.Label(rowN3, text="Reference",
                                            font=("Consolas", 10), fg=FG_TEXT,
                                            bg=BG_DARK)
        self._preview_dmg_ref_lbl.grid(row=0, column=8, padx=(0, 4), sticky=tk.W)
        self._preview_dmg_ref_var = tk.StringVar(
            value=str(pcfg.get("damage_flash_reference", "weakest")))
        ref_combo = ttk.Combobox(
            rowN3, textvariable=self._preview_dmg_ref_var,
            values=["weakest", "shield", "armor", "hull", "total"],
            state="readonly", width=8, font=("Consolas", 10))
        ref_combo.grid(row=0, column=9)
        ref_combo.bind("<<ComboboxSelected>>",
                       lambda e: self._preview_apply_native_state())
        self._preview_dmg_ref_combo = ref_combo
        w.append(ref_combo)
        _tip(ref_combo,
             "Threshold mode only: which base-hull HP pool the Flash % is measured "
             "against (weakest layer, a specific layer, or total).")
        # Apply initial threshold-only visibility from the loaded mode.
        self._preview_apply_dmg_mode_visibility()

        # ── Alerts ▸ row 3 (native): NPC damage toggle + border colours ──────
        # All three ride _PREVIEW_NATIVE_VARS. The swatch (ui_helpers) writes
        # the NORMALISED hex into its var and live-applies; the tick normalises
        # again on read (hand-edited configs never pass through a swatch), so
        # the vars are SEEDED normalised too — never raising on garbage.
        rowDmgColor = tk.Frame(cat_alerts, bg=BG_DARK)
        rowDmgColor.pack(fill=tk.X, pady=2)
        self._preview_dmg_npc_var = tk.BooleanVar(
            value=bool(pcfg.get("damage_flash_npc", True)))
        cbnpc = tk.Checkbutton(
            rowDmgColor, text="NPC damage", variable=self._preview_dmg_npc_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbnpc.grid(row=0, column=0, padx=(0, 16))
        w.append(cbnpc)
        self._preview_dmg_npc_check = cbnpc
        _tip(cbnpc, "Also pulse the border ORANGE when NPCs (rats, sentries, "
                    "Triglavians…) hit that character. Red player-damage flashes "
                    "are unaffected. Only while 'Damage flash' is on.")

        def _dmg_swatch(col, text, key, default, who):
            """Label + swatch at `col`/`col + 1`; returns (StringVar, swatch)."""
            sw_tip = (f"Click to choose the {who} damage color. Right-click to "
                      f"reset to {default}.")
            lbl = tk.Label(rowDmgColor, text=text, font=("Consolas", 10),
                           fg=FG_TEXT, bg=BG_DARK)
            lbl.grid(row=0, column=col, padx=(0, 4), sticky=tk.W)
            _tip(lbl, sw_tip)
            var = tk.StringVar(value=normalize_hex_color(pcfg.get(key), default))
            sw = make_color_swatch(rowDmgColor, var, default,
                                   title=f"{who[:1].upper()}{who[1:]} damage color",
                                   on_change=self._preview_apply_native_state)
            sw.grid(row=0, column=col + 1, padx=(0, 16))
            w.append(sw)
            _tip(sw, sw_tip)
            return var, sw

        self._preview_dmg_color_var, self._preview_dmg_color_swatch = _dmg_swatch(
            1, "Player color", "damage_flash_color",
            damage_flash.PLAYER_COLOR_DEFAULT, "player")
        (self._preview_dmg_npc_color_var,
         self._preview_dmg_npc_color_swatch) = _dmg_swatch(
            3, "NPC color", "damage_flash_npc_color",
            damage_flash.NPC_COLOR_DEFAULT, "NPC")

        # EWAR icons -- the icon row over each tile's video, and (for a hostile
        # PLAYER's effect) the red border, which this box governs on its own:
        # it still reddens with "Damage flash" off (owner decision D8).
        # Built LAST on this row so keyboard traversal (creation order) follows
        # the grid: NPC damage, the two colour swatches, then this at column 5.
        # NOT greyed out under Wine, unlike the band's controls: the icon row
        # is inert on the X11 backend but the red border is NOT (see the border
        # read in _preview_paint_border), so the box still does something
        # there -- and the tooltip says which half a Linux reader gets.
        self._preview_ewar_icons_var = tk.BooleanVar(
            value=PreviewWiringMixin._preview_ewar_on(pcfg))
        cbew = tk.Checkbutton(
            rowDmgColor, text="EWAR icons",
            variable=self._preview_ewar_icons_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbew.grid(row=0, column=5, padx=(0, 8))
        w.append(cbew)
        _tip(cbew, "Pulse a preview's border red when a hostile PLAYER jams, "
                   "points, scrambles, neuts or nos'es that character, read "
                   "from your own combat logs -- on Windows and on Linux "
                   "alike, and even with 'Damage flash' off. On WINDOWS it "
                   "also draws small module icons over the preview naming "
                   "those effects; the icons need the Windows preview backend, "
                   "so on Linux you get the border only. NPC neuts and jams "
                   "are ignored (ratting would light every tile); NPC tackle "
                   "still shows. Tackle is logged once, so a scramble or "
                   "disruption icon clears after 30 s even if the point is "
                   "still on.")

        # ── Alerts ▸ row 4 (native): Gamelogs source ─────────────────────────
        # Damage flash AND decloak both read EVE's combat Gamelogs, so a
        # missing/empty/mis-detected folder kills BOTH silently (the friend-box
        # bug). Show the EFFECTIVE folder (an override, else auto-detected beside
        # Chatlogs) with a Browse override + Auto reset and a live diagnostic line
        # so the source is never a silent dead end. The status line stays HERE
        # rather than joining the always-visible hotkey line at the bottom: it
        # always has text, so hoisting it would re-add the noise the categories
        # just removed, and it only matters to the two alerts above it.
        _gl_tip = (
            "Damage flash and the decloak alert both read EVE's combat Gamelogs. "
            "FCTool auto-detects that folder beside your Chatlogs; if a friend "
            "sees no flashes it's almost always because the folder was moved, "
            "OneDrive-redirected, or empty. Requires EVE ▸ Settings ▸ 'Log game "
            "events to file' ON and the English client. Browse sets an override; "
            "Auto clears it back to auto-detect. Changes apply immediately.")
        rowGamelog = tk.Frame(cat_alerts, bg=BG_DARK)
        rowGamelog.pack(fill=tk.X, pady=2)
        tk.Label(rowGamelog, text="Gamelogs folder", font=("Consolas", 10),
                 fg=FG_TEXT, bg=BG_DARK).grid(row=0, column=0, padx=(0, 4),
                                              sticky=tk.W)
        self._preview_gamelogs_path_var = tk.StringVar(value="")
        gl_entry = tk.Entry(
            rowGamelog, textvariable=self._preview_gamelogs_path_var,
            font=("Consolas", 9), bg=BG_ENTRY, fg=FG_WHITE,
            readonlybackground=BG_ENTRY, disabledbackground=BG_ENTRY,
            insertbackground=FG_WHITE, width=52, state="readonly",
            borderwidth=1, relief=tk.RIDGE)
        gl_entry.grid(row=0, column=1, padx=(0, 6), sticky=tk.W)
        self._preview_gamelogs_entry = gl_entry
        _tip(gl_entry, _gl_tip)
        gl_browse = ttk.Button(rowGamelog, text="Browse…", style="Dark.TButton",
                               command=self._preview_browse_gamelogs)
        gl_browse.grid(row=0, column=2, padx=(0, 4))
        w.append(gl_browse)
        _tip(gl_browse, "Pick the EVE Gamelogs folder to read for damage flash and "
                        "decloak alerts. Use this if the auto-detected folder is "
                        "wrong (Documents moved, or OneDrive redirection).")
        gl_auto = ttk.Button(rowGamelog, text="Auto", style="Dark.TButton",
                             command=self._preview_clear_gamelogs)
        gl_auto.grid(row=0, column=3, padx=(0, 4))
        w.append(gl_auto)
        _tip(gl_auto, "Clear the override and auto-detect the Gamelogs folder "
                      "beside your Chatlogs folder (the default).")
        # Live diagnostic — updated on build, on override change, and on the native
        # tick heartbeat. States: watching N file(s) / folder not found / folder
        # empty (logging off?) / no recent log for <char>.
        self._preview_gamelog_status_lbl = tk.Label(
            rowGamelog, text="", font=("Consolas", 9), fg=FG_DIM, bg=BG_DARK,
            anchor=tk.W, justify=tk.LEFT)
        self._preview_gamelog_status_lbl.grid(row=1, column=0, columnspan=4,
                                              pady=(2, 0), sticky=tk.W)
        _tip(self._preview_gamelog_status_lbl, _gl_tip)

        # ── Visibility ▸ row 1 (native): hide rules + minimize-inactive ──────
        # Hiding a rule/character never wipes saved data.
        rowHide = tk.Frame(cat_visibility, bg=BG_DARK)
        rowHide.pack(fill=tk.X, pady=2)
        self._preview_hide_active_var = tk.BooleanVar(
            value=bool(pcfg.get("hide_active", False)))
        cbha = tk.Checkbutton(
            rowHide, text="Hide active", variable=self._preview_hide_active_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbha.grid(row=0, column=0, padx=(0, 8))
        w.append(cbha)
        _tip(cbha, "Hide the preview of whichever client is currently active "
                   "(you're already looking at that window).")

        self._preview_hide_login_var = tk.BooleanVar(
            value=bool(pcfg.get("hide_login", False)))
        cbhl = tk.Checkbutton(
            rowHide, text="Hide login", variable=self._preview_hide_login_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbhl.grid(row=0, column=1, padx=(0, 8))
        w.append(cbhl)
        _tip(cbhl, "Hide previews of clients still sitting on the character-select "
                   "/ login screen.")

        self._preview_hide_lost_focus_var = tk.BooleanVar(
            value=bool(pcfg.get("hide_on_lost_focus", False)))
        cbhf = tk.Checkbutton(
            rowHide, text="Hide all on lost focus",
            variable=self._preview_hide_lost_focus_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbhf.grid(row=0, column=2, padx=(0, 16))
        w.append(cbhf)
        _tip(cbhf, "Hide every preview whenever no EVE client has focus (e.g. "
                   "you've alt-tabbed away from the game).")

        # C3: minimize-inactive — on a switch, the previously-active client is
        # minimized (unless it's in the never-minimize list). EVE-O parity.
        self._preview_minimize_inactive_var = tk.BooleanVar(
            value=bool(pcfg.get("minimize_inactive", False)))
        cbmi = tk.Checkbutton(
            rowHide, text="Minimize inactive",
            variable=self._preview_minimize_inactive_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbmi.grid(row=0, column=3, padx=(0, 8))
        w.append(cbmi)
        _tip(cbmi, "When you switch clients, minimize the one you just left "
                   "(except characters on the never-minimize list).")

        bnm = ttk.Button(rowHide, text="Never minimize…", style="Dark.TButton",
                         command=self._open_preview_never_minimize_dialog)
        bnm.grid(row=0, column=4, padx=(0, 6))
        w.append(bnm)
        _tip(bnm, "Pick characters that should stay open and never be minimized "
                  "by 'Minimize inactive'.")

        # ── Visibility ▸ row 2 (native): which characters get a preview ──────
        rowShown = tk.Frame(cat_visibility, bg=BG_DARK)
        rowShown.pack(fill=tk.X, pady=2)
        bpv = ttk.Button(rowShown, text="Previews…", style="Dark.TButton",
                         command=self._open_preview_previews_dialog)
        bpv.grid(row=0, column=0, padx=(0, 6))
        w.append(bpv)
        _tip(bpv, "Choose which characters get a preview window.")
        self._preview_shown_summary_lbl = tk.Label(
            rowShown, text="", font=("Consolas", 9), fg=FG_DIM, bg=BG_DARK)
        self._preview_shown_summary_lbl.grid(row=0, column=1, padx=(4, 0),
                                             sticky=tk.W)
        self._preview_update_shown_summary()

        # ── Layout ▸ row 1 (native): placement comfort ───────────────────────
        # Snap previews to each other: while dragging a preview, its edges stick
        # to nearby previews' edges (butt together or align flush). Placement
        # comfort only — never touches saved data. Default OFF. Native-mode only.
        rowLayout = tk.Frame(cat_layout, bg=BG_DARK)
        rowLayout.pack(fill=tk.X, pady=2)
        self._preview_snap_var = tk.BooleanVar(
            value=bool(pcfg.get("snap_enabled", False)))
        cbsnap = tk.Checkbutton(
            rowLayout, text="Snap previews to each other",
            variable=self._preview_snap_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbsnap.grid(row=0, column=0, padx=(0, 16))
        w.append(cbsnap)
        _tip(cbsnap, "While dragging a preview, edges within ~12 px of another "
                     "preview's edges stick to them — butt together or align flush.")

        self._preview_lock_var = tk.BooleanVar(value=bool(pcfg.get("lock_layout", False)))
        cbl = tk.Checkbutton(
            rowLayout, text="Lock layout", variable=self._preview_lock_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbl.grid(row=0, column=1, padx=(0, 16))
        w.append(cbl)
        _tip(cbl, "Lock preview positions and sizes so they can't be dragged or "
                  "resized by accident.")

        # ── Layout ▸ row 2 (native): per-account slots ───────────────────────
        # Account slots: one saved position per EVE ACCOUNT instead of one per
        # character (grouping lives in the Characters pane). Its own row: this
        # label alone is ~259 px, and the dependent auto-slot box beside it is
        # ~230 px more, so the pair owns a row of its own.
        rowSnap = tk.Frame(cat_layout, bg=BG_DARK)
        rowSnap.pack(fill=tk.X, pady=2)
        self._preview_account_slots_var = tk.BooleanVar(
            value=bool(pcfg.get("account_slots", False)))
        cbacct = tk.Checkbutton(
            rowSnap, text="Keep preview position per account",
            variable=self._preview_account_slots_var,
            command=self._preview_toggle_account_slots, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbacct.grid(row=0, column=0, padx=(0, 8))
        w.append(cbacct)
        self._preview_account_slots_check = cbacct
        _tip(cbacct, "Characters on the same EVE account (set in the Characters "
                     "tab) share ONE preview position and size, so logging an "
                     "alt in on a window puts its preview exactly where the "
                     "last one was — and the window keeps that spot while it "
                     "sits on the character-select screen. Off: every character "
                     "remembers its own position.")

        # Auto-slot detected accounts: with the box above on, ALSO position a
        # character FCTool has only OBSERVED on an account (never hand-labelled in
        # the Characters tab) at that account's shared slot, the same as a
        # labelled one. Depends on the master above -- greyed while it is off (see
        # _preview_sync_native_widgets), which is why the master's command re-gates
        # through _preview_toggle_account_slots. Persists via the native var map.
        self._preview_account_slots_auto_var = tk.BooleanVar(
            value=bool(pcfg.get("account_slots_auto", False)))
        cbacctauto = tk.Checkbutton(
            rowSnap, text="Auto-slot detected accounts",
            variable=self._preview_account_slots_auto_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbacctauto.grid(row=0, column=1, padx=(0, 8))
        w.append(cbacctauto)
        self._preview_account_slots_auto_check = cbacctauto
        _tip(cbacctauto, "Position previews for characters FCTool detected on an "
                         "account — but you never labelled — at that account's "
                         "shared slot, just like labelled ones. Needs 'Keep "
                         "preview position per account' on. A detected grouping "
                         "is a best guess from the EVE client, so this is off by "
                         "default. Takes effect as each preview next appears.")

        # ── Layout ▸ row 3 (native): arrange / import / reset ────────────────
        rowN4 = tk.Frame(cat_layout, bg=BG_DARK)
        rowN4.pack(fill=tk.X, pady=2)
        bg = ttk.Button(rowN4, text="Arrange in grid", style="Dark.TButton",
                        command=self._preview_arrange_grid)
        bg.grid(row=0, column=0, padx=(0, 6))
        w.append(bg)
        _tip(bg, "Auto-place every preview tile into a tidy grid on your screen.")

        bgf = ttk.Button(rowN4, text="Arrange by fleet", style="Dark.TButton",
                         command=self._preview_arrange_by_fleet)
        bgf.grid(row=0, column=1, padx=(0, 6))
        w.append(bgf)
        _tip(bgf, "Arrange the preview tiles grouped by their fleet wing/squad "
                  "order.")

        bmp = ttk.Button(rowN4, text="Monitor pinning…", style="Dark.TButton",
                         command=self._open_preview_monitor_pin_dialog)
        bmp.grid(row=0, column=2, padx=(0, 6))
        w.append(bmp)
        _tip(bmp, "Assign each character's EVE client to a monitor — it moves there "
                  "on login (needs FCPreview mode). Apply moves them anytime.")

        bimp = ttk.Button(rowN4, text="Import EVE-O layout…", style="Dark.TButton",
                          command=self._preview_import_eveo)
        bimp.grid(row=0, column=3, padx=(0, 6))
        w.append(bimp)
        _tip(bimp, "Import tile positions/sizes from your existing Eve-O Preview "
                   "configuration.")

        # Deliberately red, not Dark.TButton — this is a danger/recovery action
        # (clears saved positions/sizes), so it must read as distinct from the
        # neutral arrange/import controls beside it. A plain tk.Button (not
        # ttk) is used so bg/activebackground are literal, testable colors.
        brst = tk.Button(rowN4, text="Reset previews",
                          font=("Consolas", 10, "bold"),
                          bg="#aa2222", fg=FG_WHITE,
                          activebackground="#cc3333", activeforeground=FG_WHITE,
                          borderwidth=1, relief=tk.RIDGE, cursor="hand2",
                          command=self._preview_reset_layout)
        brst.grid(row=0, column=4, padx=(0, 6))
        w.append(brst)
        self._preview_reset_btn = brst
        _tip(brst, "Bring all preview windows back on-screen and clear saved "
                   "positions and per-window size overrides. Use this if "
                   "previews were dragged off-screen or a monitor was "
                   "disconnected.")

        # ── Hotkeys ▸ row 1 (native): the two hotkey editors ─────────────────
        rowHKBtns = tk.Frame(cat_hotkeys, bg=BG_DARK)
        rowHKBtns.pack(fill=tk.X, pady=2)
        bhk = ttk.Button(rowHKBtns, text="Hotkeys…", style="Dark.TButton",
                         command=self._open_preview_hotkeys_dialog)
        bhk.grid(row=0, column=0, padx=(0, 6))
        w.append(bhk)
        _tip(bhk, "Set global hotkeys to switch/cycle EVE clients (focus only — no "
                  "input is ever sent to the game).")

        bcg = ttk.Button(rowHKBtns, text="Cycle groups…", style="Dark.TButton",
                         command=self._open_preview_cycle_groups_dialog)
        bcg.grid(row=0, column=1, padx=(0, 6))
        w.append(bcg)
        _tip(bcg, "Define groups of clients and cycle each with its own hotkey. "
                  "Cycle keys are swallowed system-wide while FCPreview runs.")

        # ── Hotkeys ▸ row 2 (native): the EVE-focus hotkey gate ──────────────
        # Its own row on purpose — this checkbox is 259 px wide and sits directly
        # under the two hotkey dialogs it qualifies, which is where a user
        # looking for it will be.
        rowHK = tk.Frame(cat_hotkeys, bg=BG_DARK)
        rowHK.pack(fill=tk.X, pady=2)
        self._preview_hotkeys_eve_only_var = tk.BooleanVar(
            value=bool(pcfg.get("hotkeys_eve_only", False)))
        cbhke = tk.Checkbutton(
            rowHK, text="Hotkeys only while EVE is focused",
            variable=self._preview_hotkeys_eve_only_var,
            command=self._preview_apply_native_state, font=("Consolas", 10),
            fg=FG_TEXT, bg=BG_DARK, selectcolor=BG_ENTRY, activebackground=BG_DARK,
            activeforeground=FG_TEXT)
        cbhke.grid(row=0, column=0, padx=(0, 16))
        w.append(cbhke)
        self._preview_hotkeys_eve_only_check = cbhke
        # Both halves of the trade, plainly. A hotkey is swallowed system-wide
        # while it is registered, so this is the only way to get a key like Tab
        # back in other applications — and the only way to lose the jump-in.
        _tip(cbhke,
             "Registers the FCPreview hotkeys only while an EVE client is the "
             "foreground window. A bound key is swallowed system-wide while it "
             "is registered, so this is what lets a key like Tab keep working "
             "in Discord and your browser. The trade: while EVE is not focused "
             "the keys reach those other apps instead, so you can no longer "
             "press a focus key from the desktop to jump into EVE.")

        # Hotkey diagnostics line (same idiom as the Gamelogs source line): a key
        # RegisterHotKey refused used to be reported only inside the two hotkey
        # dialogs, so a collision hit on the enable path left a dead key with
        # nothing said anywhere. Seeded from whatever the last registration found
        # — that may well have happened before this section existed.
        # DELIBERATELY OUTSIDE the category frames and always packed: it is empty
        # while everything is healthy (so it costs nothing), and burying a
        # dead-key warning behind a category button would recreate exactly the
        # silent-failure class it was built to kill.
        rowHKStatus = tk.Frame(self._preview_panel_native, bg=BG_DARK)
        rowHKStatus.pack(fill=tk.X, pady=2)
        self._preview_hotkey_status_row = rowHKStatus
        _hk_status = getattr(self, "_preview_hotkey_status", "") or ""
        self._preview_hotkey_status_lbl = tk.Label(
            rowHKStatus, text=_hk_status, font=("Consolas", 9),
            fg=FG_ORANGE if _hk_status else FG_DIM, bg=BG_DARK,
            anchor=tk.W, justify=tk.LEFT, wraplength=760)
        self._preview_hotkey_status_lbl.grid(row=0, column=0, sticky=tk.W)
        _tip(self._preview_hotkey_status_lbl,
             "Warnings about global hotkeys that could not be registered - "
             "usually another application already owns that key combination.")
        # Linux preview diagnostic (Wine ONLY). With no local Linux rig, the
        # external tester's clipboard report is the whole end-to-end evidence
        # channel for the X11 backend. Created only under Wine, so the Windows
        # panel keeps exactly the widgets it has today. Deliberately OUT of
        # _preview_native_widgets (like the status label beside it): its enabled
        # state is owned by the diagnostic run, not by the mode gate.
        self._preview_linux_diag_btn = None
        try:
            _on_wine = bool(wine_detect.is_wine())
        except Exception:
            _on_wine = False
        if _on_wine:
            btnDiag = tk.Button(
                rowHKStatus, text="Linux preview diagnostic...",
                command=self._preview_linux_diag_start, font=("Consolas", 9),
                fg=FG_TEXT, bg=BG_ENTRY, activebackground=BG_ENTRY,
                activeforeground=FG_TEXT, relief=tk.FLAT, padx=8)
            btnDiag.grid(row=0, column=1, sticky=tk.E, padx=(8, 0))
            self._preview_linux_diag_btn = btnDiag
            _tip(btnDiag,
                 "Collects everything the Linux preview helper knows - host "
                 "facts, helper state, every EVE window's X11 id and a 5 second "
                 "live probe - copies it to the clipboard and shows it here. "
                 "Paste it back to the developer; it contains no tokens.")

        # Reveal the starting category (and paint the buttons) now that every
        # frame exists and the always-visible status row is the pack anchor.
        self._preview_set_settings_category(self._preview_settings_category)

        # Fine print (updated disclaimer — spec §9). Damage-flash fine print
        # (Task B6): base-hull-HP approximation + English-client + own-logs-only.
        # Stored so the active mode's panel packs *before* it (see
        # _preview_show_mode_panel) and the disclaimer stays at the bottom.
        row4 = tk.Frame(parent, bg=BG_DARK)
        row4.pack(fill=tk.X, padx=20, pady=(2, 6))
        self._preview_fineprint_row = row4
        tk.Label(
            row4,
            text=("Labels come from your own ESI data and your text only; intel "
                  "flash reads only your own chat logs. Damage flash is based on "
                  "base hull HP — fitted ships have more; English client only; it "
                  "reads only your own combat logs. Previews are view-only — clicks "
                  "and hotkeys only change window focus; no input is ever sent to "
                  "EVE clients."),
            font=("Consolas", 9), fg=FG_DIM, bg=BG_DARK, justify=tk.LEFT,
            wraplength=760).pack(side=tk.LEFT)

        # Show the active mode's panel and paint the buttons for the first time.
        self._preview_show_mode_panel()
        self._preview_refresh_mode_buttons()
        self._preview_sync_native_widgets()
        self._preview_sync_anchor_enabled()
        # Baseline every native-row var so _preview_apply_native_state can tell a
        # control the user moved from one that merely mirrors config (see its
        # docstring — this is what stops a stale mirror stomping a live value).
        # Inlined rather than a bound method so the settings test harnesses do not
        # need a new entry in their _build_preview_section bind lists.
        PreviewWiringMixin._preview_snapshot_native_vars(self)
        # Seed the Gamelogs source line + effective-path entry (one-time probe).
        self._preview_update_gamelog_status(refresh_path=True)

    # Button layout: (internal mode key, exact label). Labels are user-facing and
    # must stay verbatim; keys are the persisted mode values (no migration).
    _PREVIEW_MODE_BUTTONS = (
        ("off", "Off"),
        ("eveo_labels", "Eve-O Preview Enhancement"),
        ("native", "FCPreview"),
    )

    # FCPreview settings categories: (internal key, button label). One category
    # frame is revealed at a time inside the native panel. Unlike the mode keys
    # above these are NOT persisted — the selection is session-only view state,
    # so there is no config key and no default_config mirror.
    _PREVIEW_SETTINGS_CATEGORIES = (
        ("display", "Display"),
        ("alerts", "Alerts"),
        ("visibility", "Visibility"),
        ("layout", "Layout"),
        ("hotkeys", "Hotkeys"),
    )

    def _preview_set_settings_category(self, value):
        """Reveal exactly ONE FCPreview settings category (session-only view).

        An unrecognised key falls back to "display" rather than leaving every
        category hidden — a settings panel with nothing in it is the one outcome
        this must never produce. The chosen frame is always packed BEFORE the
        hotkey-status row, which is deliberately outside the categories and
        always visible (an empty-when-healthy warning line must not be buried).

        Reads the categories table CLASS-QUALIFIED (FCToolGUI.…, the
        _preview_tileh_value pattern) so SimpleNamespace tick-test hosts that
        bind this method without also binding the constant do not raise."""
        valid = {k for k, _lbl in PreviewWiringMixin._PREVIEW_SETTINGS_CATEGORIES}
        if value not in valid:
            value = "display"
        self._preview_settings_category = value
        frames = getattr(self, "_preview_cat_frames", None) or {}
        for frame in frames.values():
            try:
                frame.pack_forget()
            except tk.TclError:
                pass
        frame = frames.get(value)
        if frame is not None:
            before = getattr(self, "_preview_hotkey_status_row", None)
            try:
                if before is not None:
                    frame.pack(fill=tk.X, before=before)
                else:
                    frame.pack(fill=tk.X)
            except tk.TclError:
                # A raising `before` anchor must degrade to wrong-order (the
                # frame still gets packed, just not ahead of the status row),
                # never to an empty panel -- retry without the anchor.
                try:
                    frame.pack(fill=tk.X)
                except tk.TclError:
                    pass
        self._preview_refresh_category_buttons()

    def _preview_refresh_category_buttons(self):
        """Paint the five category buttons: the revealed one is SUNKEN + accent,
        the rest keep the house dark style.

        Deliberately NOT the mode buttons' green ✓: green-with-a-checkmark means
        "this mode is ON" everywhere else in this section, and a view tab must
        never read as an on/off state.

        Reads the categories table CLASS-QUALIFIED for the same reason as
        _preview_set_settings_category above (SimpleNamespace tick-test hosts
        bind the method without the constant)."""
        btns = getattr(self, "_preview_cat_buttons", None)
        if not btns:
            return
        active = getattr(self, "_preview_settings_category", "display")
        for value, _label in PreviewWiringMixin._PREVIEW_SETTINGS_CATEGORIES:
            btn = btns.get(value)
            if btn is None:
                continue
            try:
                if value == active:
                    btn.configure(relief=tk.SUNKEN, bg=FG_ACCENT, fg=BG_DARK,
                                  activebackground=FG_ACCENT,
                                  activeforeground=BG_DARK)
                else:
                    btn.configure(relief=tk.RIDGE, bg=BG_ENTRY, fg=FG_TEXT,
                                  activebackground=BG_ENTRY,
                                  activeforeground=FG_TEXT)
            except tk.TclError:
                pass

    def _preview_refresh_mode_buttons(self):
        """Paint the three mode buttons: the active mode gets a leading checkmark
        + green bg / dark fg; the others keep the house dark-button style."""
        btns = getattr(self, "_preview_mode_buttons", None)
        if not btns:
            return
        active = self._preview_cfg().get("mode", "off")
        # keep the retained StringVar mirror in sync with the persisted mode
        try:
            if getattr(self, "_preview_mode_var", None) is not None:
                self._preview_mode_var.set(active)
        except tk.TclError:
            pass
        for mode, label in self._PREVIEW_MODE_BUTTONS:
            btn = btns.get(mode)
            if btn is None:
                continue
            try:
                if mode == active and mode == "off":
                    btn.configure(
                        text=label, bg=BG_SELECT, fg=FG_WHITE,
                        activebackground=BG_SELECT, activeforeground=FG_WHITE)
                elif mode == active:
                    btn.configure(
                        text=f"✓ {label}", bg=FG_GREEN, fg=BG_DARK,
                        activebackground=FG_GREEN, activeforeground=BG_DARK)
                else:
                    btn.configure(
                        text=label, bg=BG_ENTRY, fg=FG_TEXT,
                        activebackground=BG_ENTRY, activeforeground=FG_TEXT)
            except tk.TclError:
                pass

    def _preview_show_mode_panel(self):
        """Pack exactly the active mode's option panel (labels/native), re-homing
        the shared overlay-label controls into it, and hide the others. 'off' shows
        no panel — just the buttons row + status line + fine print."""
        active = self._preview_cfg().get("mode", "off")
        panels = {
            "off": getattr(self, "_preview_panel_off", None),
            "eveo_labels": getattr(self, "_preview_panel_labels", None),
            "native": getattr(self, "_preview_panel_native", None),
        }
        before = getattr(self, "_preview_fineprint_row", None)
        shared = getattr(self, "_preview_shared_overlay_frame", None)
        # First detach every panel + the shared row so re-homing is clean.
        for p in panels.values():
            if p is not None:
                try:
                    p.pack_forget()
                except tk.TclError:
                    pass
        if shared is not None:
            try:
                shared.pack_forget()
            except tk.TclError:
                pass
        # The Labels button row (rules + overrides) feeds the Eve-O overlay only:
        # shown in Eve-O Enhancement mode, hidden in FCPreview mode. It is the
        # LAST child of the shared frame, so re-packing it restores its place.
        labels_row = getattr(self, "_overlay_labels_row", None)
        if labels_row is not None:
            try:
                if active == "native":
                    labels_row.pack_forget()
                else:
                    labels_row.pack(fill=tk.X, pady=2)
            except tk.TclError:
                pass
        panel = panels.get(active)
        if panel is None:
            return
        # The labels + native panels both host the shared overlay-label row at
        # their top; re-home it into the active panel before packing. In NATIVE
        # mode its home is the Display CATEGORY frame (the label controls belong
        # to Display, and hiding with it is the point of the reveal), packed
        # before that category's first row so they stay on top. Everywhere else
        # it goes straight into the panel.
        if shared is not None and active in ("eveo_labels", "native"):
            cats = getattr(self, "_preview_cat_frames", None) or {}
            home = cats.get("display") if active == "native" else None
            first = (getattr(self, "_preview_display_first_row", None)
                     if home is not None else None)
            try:
                if home is not None and first is not None:
                    shared.pack(in_=home, fill=tk.X, pady=(0, 2), before=first)
                elif home is not None:
                    shared.pack(in_=home, fill=tk.X, pady=(0, 2))
                else:
                    shared.pack(in_=panel, fill=tk.X, pady=(0, 2))
            except tk.TclError:
                pass
        try:
            if before is not None:
                panel.pack(fill=tk.X, padx=20, pady=2, before=before)
            else:
                panel.pack(fill=tk.X, padx=20, pady=2)
        except tk.TclError:
            pass

    def _preview_sync_native_widgets(self):
        """Enable native-only controls iff mode == native (spec §9 row gating).

        ONE control is gated TWICE: the Tile "h" Spinbox is additionally greyed
        while `fit_height` is on, because the auto-fit pass owns tile heights then
        and a number typed here would be silently overwritten within ~2 s. The
        second gate is applied AFTER the bulk loop on purpose — the loop sets
        every native widget to "normal" in native mode, so a mode switch would
        otherwise hand the box back mid-fit. Every path that can move either gate
        (build, mode switch, the Fit-height tick) comes back through here, which
        is what keeps the two from disagreeing."""
        cfg = self._preview_cfg()
        state = "normal" if cfg.get("mode") == "native" else "disabled"
        for widget in getattr(self, "_preview_native_widgets", []):
            try:
                widget.configure(state=state)
            except tk.TclError:
                pass
        spin_h = getattr(self, "_preview_tileh_spin", None)
        if spin_h is not None:
            try:
                spin_h.configure(state=("normal" if state == "normal"
                                        and not cfg.get("fit_height")
                                        else "disabled"))
            except tk.TclError:
                pass
        # Second dependent gate, same shape as spin_h: "Auto-slot detected
        # accounts" only has an effect while "Keep preview position per account"
        # is on (_preview_layout_key returns before it reads the auto flag), so
        # grey it out with the master. Applied after the bulk loop, which sets
        # every native widget to "normal" in native mode.
        acct_auto = getattr(self, "_preview_account_slots_auto_check", None)
        if acct_auto is not None:
            try:
                acct_auto.configure(state=("normal" if state == "normal"
                                           and cfg.get("account_slots")
                                           else "disabled"))
            except tk.TclError:
                pass
        # Third dependent gate, same shape: under Wine the 'Label text' switch,
        # its swatch and the 'Band background' checkbox stay greyed in EVERY
        # mode (the band is Win32-only). Widget STATE only - the vars were
        # seeded at build and the stored values are never touched.
        if not PreviewWiringMixin._preview_text_band_supported():
            for widget in getattr(self, "_preview_text_band_widgets", ()):
                try:
                    widget.configure(state="disabled")
                except tk.TclError:
                    pass

    def _preview_sync_anchor_enabled(self):
        """Grey out the shared Position (anchor) control in native mode.

        The anchor corner only affects Eve-O Preview Enhancement mode (labels drawn
        on EVE-O's own thumbnails). Native FCPreview tiles render label + location
        at the bottom of the tile (strips, or the 'Text over video' band), so the
        anchor does nothing there - disable it to signal that. Size still applies
        to native, Color to its Caption layout; both stay enabled."""
        combo = getattr(self, "_overlay_anchor_combo", None)
        if combo is None:
            return
        native = (self._preview_mode_var.get() == "native")
        try:
            combo.configure(state=("disabled" if native else "readonly"))
            lbl = getattr(self, "_overlay_anchor_label", None)
            if lbl is not None:
                lbl.configure(fg=(FG_DIM if native else FG_TEXT))
        except tk.TclError:
            pass

    def _preview_status_text(self) -> str:
        """Live status for the settings label. `off`/`labels` are static; native
        surfaces the blocked-by-EVE-O notice or the controller's own tick status."""
        mode = self._preview_cfg().get("mode", "off")
        if mode == "off":
            return "⏸ off"
        if mode == "eveo_labels":
            return "◐ labelling EVE-O thumbnails"
        blocked_by = getattr(self, "_preview_blocked_by", "")
        if blocked_by:
            return (
                f"○ Previews are currently shown by {blocked_by} — "
                "will start automatically when it stops"
            )
        if preview_running():
            return "○ EVE-O Preview detected — close it to enable native tiles"
        text = getattr(self, "_preview_status", "") or "● native previews"
        # Linux/X11: name the backend and its helper state in FRONT of the
        # tick's own status, so "0 tiles" is never mute about why. No backend
        # (every Windows run) leaves the string untouched. ASCII only.
        return _linux_status_text(
            getattr(self, "_preview_thumb_backend", None), text)

    def _preview_set_mode(self, new_mode: str):
        """Switch preview mode: tear down the old mode, persist, boot the new one.
        NEVER clears saved layouts/hotkeys (the EVE-O config-wipe foot-gun we fix).
        The three modes are mutually exclusive controllers sharing one config dict."""
        cfg = self._preview_cfg()
        old = cfg.get("mode", "off")
        if old == new_mode:
            # Re-assert the requested mode's controller anyway (idempotent boot).
            pass
        # Tear down whatever is currently running.
        if old == "native":
            self._preview_disable_native()
        elif old == "eveo_labels":
            self._overlay_disable()
        cfg["mode"] = new_mode          # layouts/hotkeys untouched by design
        self._save_config()
        # Boot the newly-selected mode.
        if new_mode == "native":
            self._preview_disabled_session = False
            self._preview_enable_native()
        elif new_mode == "eveo_labels":
            self._overlay_enable()
        # keep the settings label + native-row gating in sync if the UI is built
        if getattr(self, "_preview_status_label", None) is not None:
            try:
                self._preview_status_label.config(text=self._preview_status_text())
            except tk.TclError:
                pass
        # refresh the Gamelogs source line on a mode change (live monitor started
        # by native → scanning; leaving native → static probe). Guarded so it is a
        # no-op before the settings row is built / on bare test hosts.
        _gl = getattr(self, "_preview_update_gamelog_status", None)
        if _gl is not None and getattr(self, "_preview_gamelog_status_lbl", None) is not None:
            _gl(refresh_path=True)
        # swap the visible option panel + repaint the mode buttons (no-ops before
        # the settings UI is built — both guard on their widgets existing).
        self._preview_show_mode_panel()
        self._preview_refresh_mode_buttons()
        self._preview_sync_native_widgets()
        self._preview_sync_anchor_enabled()

    # (var attribute, config key, cast) for every native-row control the settings
    # panel persists. Walked by BOTH _preview_apply_native_state and the build-time
    # shadow snapshot (_preview_snapshot_native_vars), so the two cannot drift.
    _PREVIEW_NATIVE_VARS = (
        ("_preview_tilew_var", "tile_w", int),
        ("_preview_uniform_var", "uniform_size", bool),
        # The "Fit height" Checkbutton's own var: this map is what persists it,
        # exactly as for every other native checkbutton. _preview_toggle_fit_height
        # adds only the OFF→ON "fit everything now" hook on top of the apply.
        ("_preview_fit_height_var", "fit_height", bool),
        # "Implant icon" (rowN2). Anchored here, immediately after fit_height,
        # deliberately: a concurrent branch adding its own native var appends at
        # the end of this table, so a fixed neighbour is what keeps the two
        # merges apart.
        ("_preview_implant_icon_var", "implant_icon", bool),
        ("_preview_opacity_var", "opacity_inactive", float),
        ("_preview_captions_var", "captions", bool),
        ("_preview_labels_on_video_var", "labels_on_video", bool),
        ("_preview_show_location_var", "show_location", bool),
        # The 'Label text' switch + the band's text colour (2026-10-13). Each
        # var holds what would be STORED and is seeded without writing, so an
        # untouched control over a hand-edited value never writes it back.
        ("_preview_text_placement_var", "text_placement", str),
        ("_preview_text_over_video_color_var", "text_over_video_color", str),
        ("_preview_band_background_var", "text_band_background", bool),
        ("_preview_highlight_var", "highlight_active", bool),
        ("_preview_lock_var", "lock_layout", bool),
        ("_preview_snap_var", "snap_enabled", bool),
        ("_preview_intel_flash_var", "intel_flash", bool),
        ("_preview_intel_jumps_var", "intel_flash_jumps", int),
        ("_preview_minimize_inactive_var", "minimize_inactive", bool),
        ("_preview_hide_active_var", "hide_active", bool),
        ("_preview_hide_login_var", "hide_login", bool),
        ("_preview_hide_lost_focus_var", "hide_on_lost_focus", bool),
        ("_preview_damage_flash_var", "damage_flash", bool),
        ("_preview_dmg_pct_var", "damage_flash_pct", int),
        ("_preview_dmg_window_var", "damage_flash_window_s", int),
        ("_preview_dmg_cooldown_var", "damage_flash_cooldown_s", int),
        ("_preview_dmg_ref_var", "damage_flash_reference", str),
        # The NPC-damage row (2026-09-26). The colour vars hold a NORMALISED
        # hex, so an untouched swatch over a hand-edited value never differs
        # from its snapshot and never writes (the tick normalises on read).
        ("_preview_dmg_npc_var", "damage_flash_npc", bool),
        ("_preview_dmg_color_var", "damage_flash_color", str),
        ("_preview_dmg_npc_color_var", "damage_flash_npc_color", str),
        ("_preview_decloak_flash_var", "decloak_flash", bool),
        ("_preview_decloak_audio_var", "decloak_audio", bool),
        ("_preview_account_slots_var", "account_slots", bool),
        ("_preview_account_slots_auto_var", "account_slots_auto", bool),
        ("_preview_hotkeys_eve_only_var", "hotkeys_eve_only", bool),
        # "EWAR icons" (Alerts row 3, 2026-10-30). APPENDED, per the anchoring
        # comment on implant_icon above: the end of this table is what keeps
        # two concurrent branches' native vars out of each other's way.
        ("_preview_ewar_icons_var", "ewar_icons", bool),
    )

    def _preview_snapshot_native_vars(self):
        """Record every native-row var's CURRENT value in `_preview_var_shadow`.

        The shadow is the baseline `_preview_apply_native_state` diffs against to
        tell "the user moved this control" from "this control has not been touched
        since it was seeded". Called once when the section is built, and refreshed
        per key by the apply itself and by any config->var push."""
        shadow = {}
        for attr, _key, cast in PreviewWiringMixin._PREVIEW_NATIVE_VARS:
            v = getattr(self, attr, None)
            if v is None:
                continue
            try:
                shadow[attr] = cast(v.get())
            except (tk.TclError, ValueError):
                continue
        # damage_flash_mode lives outside the map (its StringVar holds a human
        # label, not the stored value) — baseline the RESOLVED value so it gets
        # the same guard.
        mode = PreviewWiringMixin._preview_dmg_mode_value(self)
        if mode is not None:
            shadow["_preview_dmg_mode_var"] = mode
        # Same reason for the Tile "h" Spinbox: its IntVar holds FULL height, not
        # the stored body height, so it cannot ride the map either. Baseline the
        # RESOLVED (stored) value, exactly as the mode combo does, so the apply's
        # diff compares like with like.
        body_h = PreviewWiringMixin._preview_tileh_value(self)
        if body_h is not None:
            shadow["_preview_tileh_var"] = body_h
        self._preview_var_shadow = shadow

    def _preview_dmg_mode_value(self):
        """The stored damage_flash_mode ('any' | 'threshold') the mode combo is
        currently showing, or None when the combo does not exist / cannot be read.
        The StringVar holds a human label; unknown labels resolve to 'any'."""
        mode_var = getattr(self, "_preview_dmg_mode_var", None)
        if mode_var is None:
            return None
        try:
            label = mode_var.get()
        except tk.TclError:
            return None
        return getattr(self, "_preview_dmg_mode_from_label", {}).get(label, "any")

    def _preview_tileh_value(self):
        """The BODY height the Tile "h" Spinbox is currently showing, or None when
        the control does not exist / cannot be read.

        The widget displays FULL height — body + caption strip, the whole window
        the user sees — while `tile_body_h` stays the config unit every other
        FCPreview path speaks. This is the ONE place the widget's number is
        converted back (its forward twin is the seed in _build_preview_section),
        and both go through preview_layout.full_h / body_h_from_full so the
        SETTINGS path's STRIP_H arithmetic exists exactly once. Other paths
        legitimately do their own (preview_tile's strip/thumb geometry, the FC
        HUD rect conversion above) — they measure live widgets, not this box.

        Shaped like _preview_dmg_mode_value and for the same reason: a var whose
        DISPLAYED value is not its STORED value cannot ride the
        (attr, key, cast) map, so the bulk apply and the shadow snapshot share
        this reader rather than each rolling their own conversion. Called via the
        CLASS (FCToolGUI._preview_tileh_value(self)) so the SimpleNamespace test
        hosts need no new bind-list entry."""
        var = getattr(self, "_preview_tileh_var", None)
        if var is None:
            return None
        try:
            raw = var.get()
        except (tk.TclError, ValueError):
            return None                     # mid-typing garbage: leave cfg alone
        return preview_layout.body_h_from_full(raw, preview_tile.STRIP_H)

    def _preview_schedule_save_config(self, delay_ms: int = 500) -> None:
        """Debounce config saves for high-frequency preview slider/spinbox edits (PREV-7)."""
        root = getattr(self, "root", None)
        after = getattr(root, "after", None)
        if not callable(after):
            self._save_config()
            return
        prev_id = getattr(self, "_preview_save_after_id", None)
        if prev_id is not None:
            try:
                root.after_cancel(prev_id)
            except Exception:
                pass
        def _flush() -> None:
            self._preview_save_after_id = None
            self._save_config()
        self._preview_save_after_id = after(delay_ms, _flush)

    def _preview_flush_save_config(self) -> None:
        prev_id = getattr(self, "_preview_save_after_id", None)
        if prev_id is None:
            return
        self._preview_save_after_id = None
        root = getattr(self, "root", None)
        if root is not None:
            try:
                root.after_cancel(prev_id)
            except Exception:
                pass
        self._save_config()

    def _preview_apply_native_state(self, *, debounce_save: bool = False):
        """Persist the native-row control values live. No path clears saved data.

        A key is written only when its var has MOVED since the last snapshot (build
        time, or the previous apply/push). That skip is LOAD-BEARING, not an
        optimization: these vars are one-way mirrors of config, and a config key can
        have a SECOND writer outside this panel — cfg['tile_w'] is rewritten by
        every tile corner-resize (_preview_on_tile_resize_end). Without the skip,
        toggling ANY control here bulk-pushes all 24 stale mirrors, shoving the
        app-start width over the hand-dragged one, and the next tick's
        _preview_apply_tile_size physically re-places every tile at it. Diffing
        against the shadow makes a control the user never touched incapable of
        mutating its config key — for every key in the map, present and future."""
        cfg = self._preview_cfg()
        shadow = getattr(self, "_preview_var_shadow", None)
        # Sampled BEFORE the var loop writes it: the account-slot seeding below
        # fires on the OFF->ON edge only, and by then cfg already holds the new
        # value with nothing left to compare it against.
        was_slots = bool(cfg.get("account_slots", False))
        was_auto = bool(cfg.get("account_slots_auto", False))
        # Same reason, other direction: unticking "Hotkeys only while EVE is
        # focused" has to ACT, not just persist (see the ON->OFF block below).
        was_eve_only = bool(cfg.get("hotkeys_eve_only", False))

        def _put(attr, key, value):
            """Write cfg[key] unless `attr`'s control has not moved since the
            snapshot. ONE implementation of the skip rule, shared by every control
            this method persists — including the ones outside the var map."""
            if (shadow is not None and key in cfg
                    and attr in shadow and shadow[attr] == value):
                return                      # untouched control → hands off cfg[key]
            cfg[key] = value
            if shadow is not None:
                shadow[attr] = value

        for var, key, cast in PreviewWiringMixin._PREVIEW_NATIVE_VARS:
            v = getattr(self, var, None)
            if v is None:
                continue
            try:
                value = cast(v.get())
            except (tk.TclError, ValueError):
                continue
            _put(var, key, value)
        # damage_flash_mode: the StringVar holds a human label, so it cannot ride
        # the (attr, key, cast) map — resolve it to the stored value and apply the
        # same rule ('any' | 'threshold'; absent/unknown label → 'any').
        mode = PreviewWiringMixin._preview_dmg_mode_value(self)
        if mode is not None:
            _put("_preview_dmg_mode_var", "damage_flash_mode", mode)
        # The Tile "h" Spinbox is off the map for the same class of reason: it
        # DISPLAYS full height (body + caption strip) and the config unit is body
        # height, and the map's `cast` is a plain type with nowhere to put a
        # conversion. Resolve it through the one seam and apply the identical
        # skip rule — tile_body_h has a second writer too (every corner-resize),
        # so an untouched box must be incapable of stomping a dragged height.
        body_h = PreviewWiringMixin._preview_tileh_value(self)
        if body_h is not None:
            _put("_preview_tileh_var", "tile_body_h", body_h)
        # The "Tile w" Spinbox's from_=160 constrains its ARROWS only — Tk does
        # not validate typed text — so the user can type 2 (or 0) and every tile
        # is re-placed at that width on the next tick. Floor what actually gets
        # STORED, using the same helper the boot-time heal uses. The widget's own
        # text is deliberately left alone: this runs on <KeyRelease>, so
        # rewriting the entry would fight someone typing "200" one digit at a
        # time. The _put shadow keeps the raw var value, so nothing oscillates.
        preview_layout.heal_preview_sizes(cfg)
        # Same Tk fact for the intel jump-radius Spinbox: from_/to bounds the
        # ARROWS, so a typed 99 would otherwise be stored and hand the poller a
        # 99-jump BFS. Heal only on a REAL change (proven fixpoint) so an
        # untouched-control apply still writes nothing at all.
        _radius = _preview_intel_radius(cfg)
        if "intel_flash_jumps" in cfg and cfg["intel_flash_jumps"] != _radius:
            cfg["intel_flash_jumps"] = _radius
        # Ticking "Keep preview position per account" starts every account slot
        # EMPTY, which would silently orphan the grid the user hand-placed: at
        # the next restart each labelled window finds no rect under its slot key
        # and falls to the (10, 10) spawn cascade. Adopt the existing
        # per-character geometry into the new slots instead. Only on the actual
        # OFF->ON edge (`was_slots`) -- a re-apply must never re-seed.
        if not was_slots and cfg.get("account_slots", False):
            self._preview_seed_account_slots(cfg)
        # Same edge for "Auto-slot detected accounts" under an already-on
        # master: observed-only characters move onto their "account:<id>"
        # slots, so fill the absent ones from the saved geometry now (the
        # seeder above already ends with this heal on the master's own edge).
        elif not was_auto and cfg.get("account_slots_auto", False):
            PreviewWiringMixin._preview_heal_account_slots(self, cfg)
        # ── "Hotkeys only while EVE is focused" turned OFF: give the keys back
        # HERE, not on the next tick. Persisting the flag is NOT enough, and the
        # gap is not cosmetic:
        #   _preview_native_tick_body returns at the `preview_running()` refusal
        #   BEFORE it samples the foreground, so while EVE-O Preview is open the
        #   gate never runs at all. A session that cold-started gated (or that
        #   was gated when EVE-O appeared) would then sit with every hotkey
        #   unregistered and NO WAY OUT — the checkbox that turns the feature off
        #   would be the one control that could not undo it.
        # So the OFF edge clears the gate and re-registers through the one choke
        # point, which resumes a suspended service. This also removes the ≤2 s
        # untick latency on the ordinary path. The ON edge is deliberately NOT
        # mirrored: while EVE-O blocks the tick the keys stay RELEASED, the same
        # fail-safe direction as a blind foreground probe, and this untick is the
        # escape hatch out of it.
        if was_eve_only and not cfg.get("hotkeys_eve_only", False):
            self._preview_hotkeys_gated = False
            # ...and its Wine debounce counter (_preview_apply_hotkey_gate):
            # an untick-retick under Wine must need two fresh misses again,
            # not inherit a stale near-threshold count from before the untick.
            self._preview_gate_miss = 0
            if getattr(self, "_preview_hotkeys", None) is not None:
                self._preview_restart_hotkeys()
        if debounce_save:
            self._preview_schedule_save_config(500)
        else:
            self._save_config()

    def _preview_apply_dmg_mode_visibility(self):
        """Show the pct + reference controls only in 'threshold' mode; hide them in
        'any' mode. Window/cooldown apply to both modes and stay visible. Idempotent
        and Tk-safe (grid_remove keeps the grid slot so re-showing restores it)."""
        try:
            label = self._preview_dmg_mode_var.get()
        except (AttributeError, tk.TclError):
            return
        threshold = (getattr(self, "_preview_dmg_mode_from_label", {})
                     .get(label, "any") == "threshold")
        for attr in ("_preview_dmg_pct_lbl", "_preview_dmg_pct_spin",
                     "_preview_dmg_ref_lbl", "_preview_dmg_ref_combo"):
            wdg = getattr(self, attr, None)
            if wdg is None:
                continue
            try:
                wdg.grid() if threshold else wdg.grid_remove()
            except tk.TclError:
                pass

    def _preview_arrange_grid(self):
        """Lay out every live non-login tile in a row-major grid, persist each
        char's rect (keyed by char name), and re-place its tile. Login screens
        keep their stacked positions and are never persisted."""
        live = [c for c in self._preview_clients.values() if not c.is_login]
        live.sort(key=lambda c: c.key)
        self._preview_arrange_ordered(live)

    def _preview_fleet_order_key(self):
        """Map lowercased char name -> (wing_idx, squad_idx, slot_idx) position
        in the fleet-template store (B4). First occurrence wins. Characters with
        no named slot are absent; callers sort them to the end."""
        order: dict[str, tuple] = {}
        try:
            wi = 0
            for t in self.fleet_templates.templates:
                for w in t.wings:
                    for si, sq in enumerate(w.squads):
                        for li, slot in enumerate(sq.slots):
                            name = (slot.character or "").strip().lower()
                            if name and name not in order:
                                order[name] = (wi, si, li)
                    wi += 1
        except Exception:
            log.exception("[preview] fleet order build failed")
        return order

    def _preview_arrange_by_fleet(self):
        """Arrange live non-login tiles ordered by their fleet-template position
        (wing → squad → slot), then the same grid + persist as 'Arrange in grid'.
        Pilots not in any template fall to the end, sorted by name (B4)."""
        order = self._preview_fleet_order_key()
        live = [c for c in self._preview_clients.values() if not c.is_login]
        live.sort(key=lambda c: (order.get(c.key, (1 << 30, 0, 0)), c.key))
        self._preview_arrange_ordered(live)

    def _preview_arrange_ordered(self, ordered_live):
        """Flow an already-ordered list of live clients into rows, each tile
        spaced by its own resolved size (full window height); what is persisted
        (keyed by char name) and placed is still the GLOBAL size at that x/y.
        Shared by the grid and by-fleet arrange buttons. No-op on an empty
        list."""
        if not ordered_live:
            return
        cfg = self._preview_cfg()
        # What Arrange stores and places is the GLOBAL size (the spacing below
        # uses each tile's resolved size), so it needs its own floor - otherwise
        # a sub-minimum global would be stamped into every char's saved layout.
        tile_w, body_h = preview_layout.clamp_size(cfg.get("tile_w", 384),
                                                   cfg.get("tile_body_h", 216))
        # C5: arrange across the full virtual desktop (all monitors), not just
        # the primary screen. _virtual_screen_bounds() wraps the SM_*VIRTUALSCREEN
        # GetSystemMetrics (read-only) and falls back to Tk's primary screen.
        try:
            x0, y0, x1, y1 = self._virtual_screen_bounds()
            bx, by = int(x0), int(y0)
            bw, bh = int(x1) - bx, int(y1) - by
        except Exception:
            bx, by, bw, bh = 0, 0, 1920, 1080
        # Lay out in a bounds-local (0,0,bw,bh) space so per-row math is correct,
        # then shift every rect onto the virtual desktop by the origin (bx, by).
        # The grid is laid out in FULL window heights (body + caption strip) so
        # rows do not overlap; only x/y are used - stored/placed size stays body_h.
        # Tiles FLOW left to right, each taking only its own resolved size (a
        # per-char override with uniform_size off is re-applied by the next tick
        # at the tile's x/y); a row is as tall as its tallest tile. With equal
        # sizes this is the plain grid.
        sizes = []
        for client in ordered_live:
            try:
                rw, rb = self._preview_resolve_size(cfg, client.key)
            except Exception:
                rw, rb = tile_w, body_h
            sizes.append((rw, preview_layout.full_h(rb, preview_tile.STRIP_H)))
        rects = [(bx + gx, by + gy, gw, gh) for gx, gy, gw, gh
                 in preview_layout.flow_arrange(
                     sizes, (0, 0, bw, bh), origin=(10, 10), gap=8)]
        layouts = cfg.setdefault("layouts", {})
        for client, (x, y, _w, _h) in zip(ordered_live, rects):
            layouts[self._preview_layout_key(client.key)] = [
                int(x), int(y), tile_w, body_h]
            # Iterate hwnd->tile (not just .values()) so the newly-placed rect
            # can be mirrored into _preview_tile_rects. Without this, the next
            # tick's _preview_apply_tile_size (fc_gui.py:13460) reads the STALE
            # rect still on file, sees a size mismatch (e.g. reset just cleared
            # a per-char 'sizes' override), and re-places the tile using the
            # stale rect's (x, y) as the anchor — silently undoing the arrange.
            for hwnd, tile in self._preview_tiles.items():
                if getattr(tile, "key", None) == client.key:
                    try:
                        tile.place(int(x), int(y), tile_w, body_h)
                    except Exception:
                        pass
                    else:
                        self._preview_tile_rects[hwnd] = (
                            int(x), int(y), tile_w, body_h)
                    break
        self._save_config()

    def _preview_reset_layout(self, _test_confirm=None):
        """Recovery action for the red 'Reset previews' button.

        Real-world trigger: a tile got dragged off-screen, or a monitor was
        disconnected, and the user can no longer see/reach a preview window.
        This confirms, then wipes ONLY the persisted geometry keys — layouts,
        sizes, login_position — and immediately snaps every live tile back
        onto the screen by reusing the exact same handler the "Arrange in
        grid" button uses (DRY; _preview_arrange_grid already re-places every
        live non-login tile and persists its new rect, including
        _preview_tile_rects so the next tick doesn't fight the rescue). Login
        screens are filtered OUT of arrange by design (their geometry is a
        stacked position, not a saved per-char layout) — but a login window
        stranded off-screen is exactly what this button exists to rescue, and
        nothing else in the tick re-derives an EXISTING login tile's position
        from config, so a dedicated loop below re-stacks every live login tile
        at the freshly-reset login_position. Non-geometry settings
        (tile_w/tile_body_h/uniform_size/hotkeys/etc.) are never touched.

        ``_test_confirm`` mirrors the repo's ``_test_no_wait`` dialog-bypass
        idiom: None (default) shows the real confirmation dialog; True/False
        supplies the answer directly so tests never block on a real modal.
        """
        if _test_confirm is None:
            proceed = messagebox.askyesno(
                "Reset previews",
                "Move all preview windows back on-screen and clear saved "
                "positions and per-window size overrides?",
                parent=self.root)
        else:
            proceed = _test_confirm
        if not proceed:
            return
        cfg = self._preview_cfg()
        cfg["layouts"] = {}
        cfg["sizes"] = {}
        # Deep-copy idiom (matches _preview_cfg's own defaulting) — never
        # alias the shared class-level default list.
        cfg["login_position"] = json.loads(json.dumps(
            PreviewWiringMixin._PREVIEW_DEFAULTS["login_position"]))
        self._save_config()
        # Nothing live to re-place → skip the (harmless but pointless) call.
        if self._preview_tiles:
            self._preview_arrange_grid()
            # Re-stack every live login tile at the just-reset login_position,
            # the same way a fresh spawn would (_preview_tile_rect's login
            # branch) — arrange above never touches login tiles, and no other
            # tick step re-derives an existing login tile's position from
            # config, so a stranded login window would otherwise stay
            # off-screen forever. Ordered by hwnd for a deterministic stack.
            logins = sorted(
                (c for c in self._preview_clients.values() if c.is_login),
                key=lambda c: c.hwnd)
            if logins:
                base = tuple(cfg.get("login_position", [5, 5]))
                for idx, client in enumerate(logins):
                    tile = self._preview_tiles.get(client.hwnd)
                    if tile is None:
                        continue
                    w, body_h = self._preview_resolve_size(cfg, client.key)
                    x, y = preview_layout.login_stack_pos(idx, base)
                    try:
                        tile.place(x, y, w, body_h)
                    except Exception:
                        continue
                    self._preview_tile_rects[client.hwnd] = (x, y, w, body_h)

    @staticmethod
    def parse_eveo_config(json_text: str) -> dict:
        """Pure parser for an EVE-O-Preview.json (Proopai fork). Returns
        {"layouts": {char_key: (x, y)}, "focus_hotkeys": {char_key: str},
         "cycle_order": [char_key, ...],
         "hotkeys": {"groups": [{"name","members","next","prev","order"}, ...]},
         "errors": [str, ...]}.

        - FlatLayout: {title: "x, y"} — title prefix stripped to lowercased char
          key; bare "EVE" login windows and unparseable points are skipped.
        - ClientHotkey: {title: hotkey} — validated through parse_hotkey; invalid
          entries (Win modifier, unknown key, …) are skipped and reported.
        - CycleGroup1ClientsOrder: {title: int} — legacy flat cycle_order = keys
          sorted by value ascending.
        - CycleGroup{1..5}Forward/BackwardHotkeys + ClientsOrder → named member
          groups (see the group-building block below); trailing empties trimmed.
        Never raises: a bad JSON body returns empty maps + one error string."""
        errors: list = []
        try:
            data = json.loads(json_text)
            if not isinstance(data, dict):
                raise ValueError("top-level JSON is not an object")
        except Exception as e:
            return {"layouts": {}, "focus_hotkeys": {}, "cycle_order": [],
                    "errors": [f"could not parse EVE-O config: {e}"]}

        def _dict_or_empty(value):
            return value if isinstance(value, dict) else {}

        def _char_key(title: str):
            # Reuse the tracker's own title parser for exact prefix parity.
            char = eve_client_tracker._char_from_title(
                eve_client_tracker._normalize(str(title)))
            if char is None or char == "":   # non-EVE title or login screen
                return None
            return char.strip().lower()

        layouts: dict = {}
        for title, point in _dict_or_empty(data.get("FlatLayout")).items():
            key = _char_key(title)
            if key is None:
                continue
            try:
                sx, sy = str(point).split(",")
                layouts[key] = (int(sx.strip()), int(sy.strip()))
            except (ValueError, AttributeError):
                errors.append(f"bad layout point for {title!r}: {point!r}")

        focus_hotkeys: dict = {}
        for title, hk in _dict_or_empty(data.get("ClientHotkey")).items():
            key = _char_key(title)
            if key is None:
                continue
            text = str(hk).strip()
            if not text:
                continue
            try:
                hotkey_service.parse_hotkey(text)
            except ValueError as e:
                errors.append(f"invalid hotkey for {title!r}: {e}")
                continue
            focus_hotkeys[key] = text

        order_pairs = []
        for title, idx in _dict_or_empty(data.get("CycleGroup1ClientsOrder")).items():
            key = _char_key(title)
            if key is None:
                continue
            try:
                order_pairs.append((int(idx), key))
            except (ValueError, TypeError):
                continue
        cycle_order = [k for _, k in sorted(order_pairs, key=lambda p: p[0])]

        # ── CycleGroup{1..5} → named member groups (Proopai v8 schema) ────────
        # Each N yields group N-1: next/prev from its Forward/BackwardHotkeys
        # (kept only if parse_hotkey accepts — Win-modified etc. skipped), members
        # from its ClientsOrder (titles → keys, lowercased, ordered by the dict's
        # int values; login "EVE" and non-EVE titles dropped). Trailing all-empty
        # groups are trimmed so a config with only group 1 doesn't emit 4 empty
        # tails. `order` stays [] here — members are the modern cycle ring (the
        # flat `cycle_order` above remains for the legacy group-0 order merge).
        def _keep_hotkeys(seq, gnum, label):
            out = []
            if not isinstance(seq, (list, tuple)):
                return out
            for hk in seq:
                text = str(hk).strip()
                if not text:
                    continue
                try:
                    hotkey_service.parse_hotkey(text)
                except ValueError as e:
                    errors.append(
                        f"invalid CycleGroup{gnum} {label} hotkey {text!r}: {e}")
                    continue
                out.append(text)
            return out

        groups: list = []
        for n in range(1, 6):
            clients = data.get(f"CycleGroup{n}ClientsOrder")
            member_pairs = []
            if isinstance(clients, dict):
                for title, idx in clients.items():
                    key = _char_key(title)
                    if key is None:
                        continue
                    try:
                        member_pairs.append((int(idx), key))
                    except (ValueError, TypeError):
                        continue
            members = [k for _, k in sorted(member_pairs, key=lambda p: p[0])]
            groups.append({
                "name": f"EVE-O group {n}",
                "members": members,
                "next": _keep_hotkeys(
                    data.get(f"CycleGroup{n}ForwardHotkeys"), n, "forward"),
                "prev": _keep_hotkeys(
                    data.get(f"CycleGroup{n}BackwardHotkeys"), n, "backward"),
                "order": [],
            })
        while groups and not (groups[-1]["members"] or groups[-1]["next"]
                              or groups[-1]["prev"] or groups[-1]["order"]):
            groups.pop()

        return {"layouts": layouts, "focus_hotkeys": focus_hotkeys,
                "cycle_order": cycle_order,
                "hotkeys": {"groups": groups}, "errors": errors}

    def _preview_merge_eveo(self, parsed: dict) -> dict:
        """Fill-only merge of a parsed EVE-O config into the preview cfg. NEVER
        overwrites an existing FCTool layout/hotkey/cycle entry (the whole point
        of a one-time import). Returns a small {added_*: n} summary."""
        cfg = self._preview_cfg()
        # Imported EVE-O entries carry a position only; the size comes from the
        # global keys, so floor it (same reason as _preview_arrange_ordered).
        tile_w, body_h = preview_layout.clamp_size(cfg.get("tile_w", 384),
                                                   cfg.get("tile_body_h", 216))
        layouts = cfg.setdefault("layouts", {})
        added_layouts = 0
        for key, (x, y) in parsed["layouts"].items():
            # Routed like every other layouts writer. EVE-O has no account
            # concept, so with slots on the first imported member of an account
            # fills that account's ONE slot and its siblings are skipped by the
            # fill-only rule -- and are not counted, because a second position
            # for the same slot is a layout the user could never see.
            key = self._preview_layout_key(key)
            if key not in layouts:
                layouts[key] = [int(x), int(y), tile_w, body_h]
                added_layouts += 1

        hk = cfg.setdefault("hotkeys", {})
        focus = hk.setdefault("focus", {})
        added_hotkeys = 0
        for key, text in parsed["focus_hotkeys"].items():
            if key not in focus:
                focus[key] = text
                added_hotkeys += 1

        groups = hk.setdefault("groups", [])
        # Fill-only merge of the imported CycleGroup{1..5} groups. Index-aligned:
        # imported group i fills config group i only when that slot is absent or
        # completely empty (name alone never blocks); an occupied/user-edited slot
        # is never clobbered; imported groups past the current length append.
        added_groups = 0
        for i, gimp in enumerate(parsed.get("hotkeys", {}).get("groups", [])):
            gcopy = json.loads(json.dumps(gimp))
            if i >= len(groups):
                groups.append(gcopy)
                added_groups += 1
                continue
            cur = groups[i]
            if not (cur.get("members") or cur.get("next")
                    or cur.get("prev") or cur.get("order")):
                groups[i] = gcopy                    # empty slot → fill
                added_groups += 1
            # else: user-edited slot → keep as-is (fill-only contract)

        # Legacy group-0 order-append from CycleGroup1ClientsOrder. Members
        # supersede `order` at cycle time, so only append when group 0 has no
        # members (an old order-only config, or the fill above left it memberless).
        # A released config + the fill-only import test rely on this path; it is a
        # no-op once group 0 has members.
        if not groups:
            groups.append({"name": "All clients", "members": [],
                           "next": [], "prev": [], "order": []})
        added_order = 0
        if not groups[0].get("members"):
            order = groups[0].setdefault("order", [])
            for key in parsed["cycle_order"]:
                if key not in order:
                    order.append(key)
                    added_order += 1

        self._save_config()
        return {"added_layouts": added_layouts, "added_hotkeys": added_hotkeys,
                "added_order": added_order, "added_groups": added_groups}

    def _preview_import_eveo(self):
        """Settings button: pick an EVE-O-Preview.json, parse it, fill-only merge
        into the preview cfg, and show an import summary. One-time convenience;
        it only reads the file — EVE-O's own config is never modified."""
        path = filedialog.askopenfilename(
            title="Import EVE-O Preview layout",
            initialfile="EVE-O-Preview.json",
            filetypes=[("EVE-O Preview config", "*.json"), ("All files", "*.*")], parent=getattr(self, "root", None))
        if not path:
            return
        try:
            text = _read_text_file_for_import(path)
        except Exception as e:
            log.exception("[preview] EVE-O import read failed")
            messagebox.showerror("Import EVE-O layout",
                                 f"Could not read the file:\n{e}", parent=getattr(self, "root", None))
            return
        parsed = self.parse_eveo_config(text)
        summary = self._preview_merge_eveo(parsed)
        # The merge wrote cfg only; re-register the live hotkeys so the imported
        # focus/cycle keys work now, not after a restart.
        if getattr(self, "_preview_hotkeys", None) is not None:
            try:
                self._preview_restart_hotkeys()
            except Exception:
                log.exception("[preview] hotkey re-register after EVE-O import failed")
        lines = [
            f"Imported from:\n{path}\n",
            f"Layouts added: {summary['added_layouts']}",
            f"Focus hotkeys added: {summary['added_hotkeys']}",
            f"Cycle groups added: {summary.get('added_groups', 0)}",
            f"Cycle-order entries added: {summary['added_order']}",
            "\nExisting FCTool entries were kept (fill-only merge).",
        ]
        if parsed["errors"]:
            shown = parsed["errors"][:8]
            more = len(parsed["errors"]) - len(shown)
            lines.append("\nSkipped entries:")
            lines.extend(f"  • {e}" for e in shown)
            if more > 0:
                lines.append(f"  • …and {more} more")
        messagebox.showinfo("Import EVE-O layout", "\n".join(lines), parent=getattr(self, "root", None))

    def _preview_hotkey_preset(self):
        """One-click EVE-O parity: set cycle group 0 to next=F14 / prev=F13,
        WITHOUT touching per-character focus keys (parity with EVE-O's default
        cycle bindings). Persists + re-registers if native is live."""
        cfg = self._preview_cfg()
        hk = cfg.setdefault("hotkeys", {})
        groups = hk.setdefault("groups", [])
        if not groups:
            groups.append({"name": "All clients", "members": [],
                           "next": [], "prev": [], "order": []})
        # Seed name/members on a legacy/nameless group 0 (spec §2 in-place idiom)
        # so the preset never leaves an un-labelled group behind.
        groups[0].setdefault("name", "All clients")
        groups[0].setdefault("members", [])
        groups[0]["next"] = ["F14"]
        groups[0]["prev"] = ["F13"]
        self._save_config()
        if self._preview_hotkeys is not None:
            try:
                self._preview_restart_hotkeys()
            except Exception:
                log.exception("[preview] hotkey preset re-register failed")

    _preview_supports_cycle_roles = True

    def _open_preview_cycle_groups_dialog(self, _test_no_wait=False):
        """Modal CRUD manager for named cycle groups (spec §4). Left pane lists
        groups; right pane edits the selected group's name, next/prev cycle
        hotkeys (typed comma-lists or captured via the ⌨ buttons), and its
        ordered member list (roster picker + ↑/↓/remove). Empty members means
        "cycle ALL clients" (legacy Proopai convention). Edits happen on a DEEP
        COPY of the groups list and are written back only on OK, which then
        restarts the hotkey service and surfaces RegisterHotKey conflicts inline.

        Returns the Toplevel (tests pass _test_no_wait=True to skip wait_window).
        """
        cfg = self._preview_cfg()
        hk = cfg.setdefault("hotkeys", {})
        src_groups = hk.setdefault("groups", [])
        # Deep copy — edits touch only the copy until OK. Seed name/members/etc.
        # on every (possibly legacy/nameless) group so they render + edit safely
        # (spec §2 in-place seeding idiom).
        working = json.loads(json.dumps(src_groups))
        for i, g in enumerate(working):
            g.setdefault("name", "All clients" if i == 0 else f"Group {i + 1}")
            g.setdefault("members", [])
            g.setdefault("next", [])
            g.setdefault("prev", [])
            g.setdefault("order", [])
            # Roles mode (design §B2): absent == "chars" == today's behaviour,
            # so there is no migration — a legacy group just picks these up the
            # first time it is edited. members and criteria BOTH persist across
            # a mode flip; only `mode` decides which one cycle time reads.
            g.setdefault("mode", "chars")
            g.setdefault("criteria", [])
        # Which member keys are actually running right now → dim "(not running)"
        # suffix. Computed once at open (spec §4).
        live_keys = {c.key for c in self._preview_clients.values()
                     if not c.is_login and c.key}
        sel = [0 if working else None]        # selected group index (or None)

        # Account roster (design §9.5): a member may be an acct:<id> token, and
        # the dialog also edits per-account aliases. Guarded — absent/None map
        # (headless test host or a failed construction) hides both features.
        amap = getattr(self, "_account_map", None)
        acct_prefix = preview_layout.ACCT_MEMBER_PREFIX

        def _acct_label(account_id):
            try:
                return (amap.label_for_account(account_id) if amap is not None
                        else f"Account {account_id}")
            except Exception:
                return f"Account {account_id}"

        def _member_display(token):
            # Render a stored member token: an acct:<id> shows its label, a char
            # key shows verbatim (its running-state suffix is added by the caller).
            if token.startswith(acct_prefix):
                try:
                    aid = int(token[len(acct_prefix):])
                except (TypeError, ValueError):
                    return token
                return f"{_acct_label(aid)}  [account]"
            return token

        win = tk.Toplevel(self.root)
        win.title("Cycle groups")
        make_modal(win, self.root, base_bg=BG_DARK)

        def _tip(widget, text):
            # Shared hover tooltip (D9) — replaces this dialog's bespoke closure
            # that bound _show_tooltip/_hide_tooltip; text preserved verbatim.
            attach_tooltip(widget, text)

        tk.Label(win, text="Groups of clients, each cycled by its own hotkey. "
                 "No members = cycles ALL clients. Cycle keys are swallowed "
                 "system-wide while FCPreview runs.",
                 bg=BG_PANEL, fg=FG_DIM, font=("Consolas", 8),
                 justify=tk.LEFT, wraplength=520).pack(
                     anchor="w", padx=10, pady=(10, 6))

        body = tk.Frame(win, bg=BG_PANEL)
        body.pack(fill=tk.BOTH, expand=True, padx=10)

        # ── Left pane: group list + new/delete + preset ──────────────────────
        left = tk.Frame(body, bg=BG_PANEL)
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        tk.Label(left, text="Groups", bg=BG_PANEL, fg=FG_TEXT,
                 font=("Consolas", 9, "bold")).pack(anchor="w")
        groups_listbox = tk.Listbox(left, width=30, height=10, exportselection=0,
                                    bg=BG_ENTRY, fg=FG_TEXT, font=("Consolas", 9),
                                    selectbackground=FG_ACCENT,
                                    selectforeground=BG_DARK, activestyle="none")
        groups_listbox.pack(fill=tk.Y, expand=True)
        win._groups_listbox = groups_listbox
        lbtns = tk.Frame(left, bg=BG_PANEL)
        lbtns.pack(fill=tk.X, pady=(4, 0))
        win._btn_new_group = ttk.Button(lbtns, text="+ New group",
                                        style="Dark.TButton",
                                        command=lambda: _new_group())
        win._btn_new_group.pack(side=tk.LEFT, padx=(0, 4))
        win._btn_del_group = ttk.Button(lbtns, text="✕ Delete",
                                        style="Dark.TButton",
                                        command=lambda: _del_group())
        win._btn_del_group.pack(side=tk.LEFT)
        win._btn_preset = ttk.Button(left, text="EVE-O preset (F14 / F13)",
                                     style="Dark.TButton",
                                     command=lambda: _preset())
        win._btn_preset.pack(anchor="w", pady=(6, 0))
        _tip(win._btn_preset, "Set the first group's cycle keys to F14 (next) / "
             "F13 (prev), matching Eve-O Preview's defaults.")

        # ── Right pane: selected-group editor ────────────────────────────────
        right = tk.Frame(body, bg=BG_PANEL)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        namer = tk.Frame(right, bg=BG_PANEL)
        namer.pack(fill=tk.X)
        tk.Label(namer, text="Name", bg=BG_PANEL, fg=FG_TEXT, width=6,
                 anchor="w", font=("Consolas", 9)).grid(row=0, column=0, sticky="w")
        name_var = tk.StringVar()
        win._name_entry = tk.Entry(namer, textvariable=name_var,
                                   font=("Consolas", 9), bg=BG_ENTRY, fg=FG_WHITE,
                                   insertbackground=FG_WHITE, width=24)
        win._name_entry.grid(row=0, column=1, columnspan=2, sticky="w",
                             padx=2, pady=1)

        tk.Label(namer, text="Next", bg=BG_PANEL, fg=FG_TEXT, width=6,
                 anchor="w", font=("Consolas", 9)).grid(row=1, column=0, sticky="w")
        next_var = tk.StringVar()
        win._next_entry = tk.Entry(namer, textvariable=next_var,
                                   font=("Consolas", 9), bg=BG_ENTRY, fg=FG_WHITE,
                                   insertbackground=FG_WHITE, width=24)
        win._next_entry.grid(row=1, column=1, sticky="w", padx=2, pady=1)
        win._btn_capture_next = ttk.Button(namer, text="⌨", width=3,
                                           style="Dark.TButton",
                                           command=lambda: _arm_capture("next"))
        win._btn_capture_next.grid(row=1, column=2, padx=(2, 0))
        _tip(win._btn_capture_next, "Click, then press a key combo to capture it.")

        tk.Label(namer, text="Prev", bg=BG_PANEL, fg=FG_TEXT, width=6,
                 anchor="w", font=("Consolas", 9)).grid(row=2, column=0, sticky="w")
        prev_var = tk.StringVar()
        win._prev_entry = tk.Entry(namer, textvariable=prev_var,
                                   font=("Consolas", 9), bg=BG_ENTRY, fg=FG_WHITE,
                                   insertbackground=FG_WHITE, width=24)
        win._prev_entry.grid(row=2, column=1, sticky="w", padx=2, pady=1)
        win._btn_capture_prev = ttk.Button(namer, text="⌨", width=3,
                                           style="Dark.TButton",
                                           command=lambda: _arm_capture("prev"))
        win._btn_capture_prev.grid(row=2, column=2, padx=(2, 0))
        _tip(win._btn_capture_prev, "Click, then press a key combo to capture it.")

        # ── Cycle by: [Characters][Roles] (design §B5) ───────────────────────
        # A two-button segmented toggle in the app's button idiom (the owner's
        # "slider"; §10 row 6). Active = sunken + accent — the SAME style as the
        # settings category buttons and deliberately NOT the mode buttons' green
        # ✓, which everywhere else in this app means "this feature is ON".
        supports_roles = bool(getattr(self, "_preview_supports_cycle_roles", True))
        mode_row = tk.Frame(right, bg=BG_PANEL)
        if supports_roles:
            mode_row.pack(fill=tk.X, pady=(6, 0))
        tk.Label(mode_row, text="Cycle by:", bg=BG_PANEL, fg=FG_TEXT,
                 font=("Consolas", 9)).pack(side=tk.LEFT, padx=(0, 6))
        win._btn_mode_chars = tk.Button(
            mode_row, text="Characters", font=("Consolas", 9), relief=tk.RIDGE,
            bd=1, padx=8, pady=1, cursor="hand2", bg=BG_ENTRY, fg=FG_TEXT,
            command=lambda: _set_mode("chars"))
        win._btn_mode_roles = tk.Button(
            mode_row, text="Roles", font=("Consolas", 9), relief=tk.RIDGE,
            bd=1, padx=8, pady=1, cursor="hand2", bg=BG_ENTRY, fg=FG_TEXT,
            command=lambda: _set_mode("roles"))
        if supports_roles:
            win._btn_mode_chars.pack(side=tk.LEFT, padx=(0, 4))
            win._btn_mode_roles.pack(side=tk.LEFT)
        _tip(win._btn_mode_chars,
             "Cycle this group's hand-picked members, in your order. "
             "No members = cycles ALL clients.")
        _tip(win._btn_mode_roles,
             "Cycle whoever is FLYING the right ship right now, matched by the "
             "filters below. Pilots without ship data are never included.")

        # The whole members UI lives in one frame so the toggle swaps exactly
        # ONE widget with the roles panel. Every win._member_* attribute below
        # keeps its name and behaviour — Characters mode is byte-identical.
        win._members_frame = tk.Frame(right, bg=BG_PANEL)
        members_ui = win._members_frame
        tk.Label(members_ui, text="Members (cycle order, top → bottom):",
                 bg=BG_PANEL, fg=FG_TEXT,
                 font=("Consolas", 9)).pack(anchor="w", pady=(6, 0))
        win._member_listbox = tk.Listbox(members_ui, width=34, height=6,
                                         exportselection=0, bg=BG_ENTRY,
                                         fg=FG_TEXT, font=("Consolas", 9),
                                         selectbackground=FG_ACCENT,
                                         selectforeground=BG_DARK,
                                         activestyle="none")
        win._member_listbox.pack(fill=tk.X)
        mbtns = tk.Frame(members_ui, bg=BG_PANEL)
        mbtns.pack(fill=tk.X, pady=(2, 0))
        win._btn_member_up = ttk.Button(mbtns, text="↑ Up", style="Dark.TButton",
                                        command=lambda: _member_move(-1))
        win._btn_member_up.pack(side=tk.LEFT, padx=(0, 4))
        win._btn_member_down = ttk.Button(mbtns, text="↓ Down",
                                          style="Dark.TButton",
                                          command=lambda: _member_move(+1))
        win._btn_member_down.pack(side=tk.LEFT, padx=(0, 4))
        win._btn_member_remove = ttk.Button(mbtns, text="✕ Remove",
                                            style="Dark.TButton",
                                            command=lambda: _member_remove())
        win._btn_member_remove.pack(side=tk.LEFT)

        addrow = tk.Frame(members_ui, bg=BG_PANEL)
        addrow.pack(fill=tk.X, pady=(4, 0))
        tk.Label(addrow, text="Add member:", bg=BG_PANEL, fg=FG_TEXT,
                 font=("Consolas", 9)).pack(side=tk.LEFT)
        win._member_combo = ttk.Combobox(addrow, values=[], width=20,
                                         font=("Consolas", 9))
        win._member_combo.pack(side=tk.LEFT, padx=4)
        win._btn_member_add = ttk.Button(addrow, text="Add", style="Dark.TButton",
                                         command=lambda: _member_add())
        win._btn_member_add.pack(side=tk.LEFT)

        tk.Label(members_ui, text="(no members = cycles ALL clients)",
                 bg=BG_PANEL, fg=FG_DIM,
                 font=("Consolas", 8)).pack(anchor="w", pady=(2, 0))

        # ── Roles panel (cycle_roles.RoleCriteriaPanel) ──────────────────────
        # Its seams are closures over `working`/`sel`, so the panel edits the
        # SAME deep copy the members UI does — one working set, no second copy
        # to reconcile on OK. Every host read is getattr-guarded: this dialog is
        # also opened on the bare SimpleNamespace hosts the preview suites use,
        # which carry no type_catalog, no fittings and no doctrine.
        def _sel_group():
            i = sel[0]
            if i is None or not (0 <= i < len(working)):
                return None
            return working[i]

        def _roles_get_criteria():
            g = _sel_group()
            return [] if g is None else (g.get("criteria") or [])

        def _roles_set_criteria(criteria):
            g = _sel_group()
            if g is not None:
                g["criteria"] = list(criteria)

        def _catalog_names(method):
            catalog = getattr(self, "type_catalog", None)
            fn = getattr(catalog, method, None)
            if fn is None:
                return []
            try:
                return list(fn() or [])
            except Exception:
                return []

        def _roles_tag_names():
            # The live fit-tag vocabulary: the default set plus every tag any
            # stored doctrine actually uses, so a Tag filter offers exactly what
            # the captions can show.
            tags = set(fit_models.DEFAULT_TAGS)
            store = getattr(self, "fittings", None)
            if store is not None:
                try:
                    for doc in store.list_doctrines():
                        for member in getattr(doc, "members", []) or []:
                            tags.update(str(t) for t in
                                        (getattr(member, "tags", None) or []) if t)
                except Exception:
                    log.exception("[preview] roles tag vocabulary failed")
            return sorted(tags)

        def _roles_tag_index():
            # SAME source as the tile captions' doctrine tags, so a Tag filter
            # and a Tag caption can never disagree about what a hull is.
            doctrine_fn = getattr(self, "_active_doctrine_obj", None)
            try:
                doctrine = doctrine_fn() if doctrine_fn is not None else None
                return fleet_composer.build_tag_index(
                    doctrine, getattr(self, "fittings", None))
            except Exception:
                return {}

        def _roles_live_members():
            fn = getattr(self, "_preview_role_members", None)
            if fn is None:
                return [], 0
            try:
                return fn()
            except Exception:
                log.exception("[preview] roles live-member snapshot failed")
                return [], 0

        win._roles_panel = cycle_roles.RoleCriteriaPanel(
            right,
            get_criteria=_roles_get_criteria, set_criteria=_roles_set_criteria,
            ship_type_names=lambda: _catalog_names("ship_type_names"),
            ship_group_names=lambda: _catalog_names("ship_group_names"),
            tag_names=_roles_tag_names, live_members=_roles_live_members,
            tag_index=_roles_tag_index,
            on_change=lambda: _render_left(keep_sel=True))

        # ── Account aliases (design §9.5) ────────────────────────────────────
        # Per known account: a friendly name written to preview.account_aliases
        # on OK (empty deletes → auto label). Flushed in _ok alongside groups.
        win._account_alias_vars = {}
        if amap is not None:
            try:
                alias_accounts = amap.known_accounts()
            except Exception:
                alias_accounts = []
            if alias_accounts:
                cur_aliases = dict(cfg.get("account_aliases") or {})
                af = tk.LabelFrame(win, text="Account names", bg=BG_PANEL,
                                   fg=FG_TEXT, font=("Consolas", 9))
                af.pack(fill=tk.X, padx=10, pady=(6, 0))
                tk.Label(af, text="Blank = auto (last-active pilot, else "
                         "\"Account <id>\").", bg=BG_PANEL, fg=FG_DIM,
                         font=("Consolas", 8), justify=tk.LEFT).grid(
                             row=0, column=0, columnspan=3, sticky="w",
                             padx=4, pady=(2, 4))
                for r, aid in enumerate(alias_accounts, start=1):
                    tk.Label(af, text=str(aid), bg=BG_PANEL, fg=FG_DIM,
                             font=("Consolas", 9), width=12, anchor="w").grid(
                                 row=r, column=0, sticky="w", padx=4, pady=1)
                    avar = tk.StringVar(value=str(cur_aliases.get(str(aid), "")))
                    tk.Entry(af, textvariable=avar, font=("Consolas", 9),
                             bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
                             width=22).grid(row=r, column=1, sticky="w",
                                            padx=2, pady=1)
                    tk.Label(af, text=f"→ {_acct_label(aid)}", bg=BG_PANEL,
                             fg=FG_DIM, font=("Consolas", 8), anchor="w").grid(
                                 row=r, column=2, sticky="w", padx=4)
                    win._account_alias_vars[aid] = avar

        win._error_lbl = tk.Label(win, text="", bg=BG_PANEL, fg=FG_ORANGE,
                                  font=("Consolas", 9), justify=tk.LEFT,
                                  wraplength=520)
        win._error_lbl.pack(anchor="w", padx=10, pady=(4, 0))

        # ── helpers ──────────────────────────────────────────────────────────
        def _split(text):
            return [p.strip() for p in str(text).replace("\n", ",").split(",")
                    if p.strip()]

        def _group_mode(g):
            """A group's cycle mode, absent/garbage → "chars" (design §B2)."""
            if not supports_roles:
                return "chars"
            mode = str(g.get("mode") or "chars")
            return "roles" if mode == "roles" else "chars"

        def _fmt_group_row(g):
            name = (g.get("name") or "").strip() or "(unnamed)"
            nxt = g.get("next") or []
            if _group_mode(g) == "roles":
                # A roles ring is computed at press time, so a member COUNT
                # would be a lie here — say what it cycles by instead.
                return f"{name}   role · {nxt[0] if nxt else '—'}"
            members = g.get("members") or []
            if members:
                return f"{name}   {len(members)} · {nxt[0] if nxt else '—'}"
            return f"{name}   (all clients)"

        def _render_left(keep_sel=True):
            groups_listbox.delete(0, tk.END)
            for g in working:
                groups_listbox.insert(tk.END, _fmt_group_row(g))
            if keep_sel and sel[0] is not None and 0 <= sel[0] < len(working):
                groups_listbox.selection_clear(0, tk.END)
                groups_listbox.selection_set(sel[0])
                groups_listbox.activate(sel[0])

        def _render_members():
            win._member_listbox.delete(0, tk.END)
            i = sel[0]
            if i is None or not (0 <= i < len(working)):
                return
            for key in working[i].get("members", []):
                if key.startswith(acct_prefix):
                    # An account member has no single running state; label it.
                    win._member_listbox.insert(tk.END, _member_display(key))
                else:
                    suffix = "" if key in live_keys else "   (not running)"
                    win._member_listbox.insert(tk.END, f"{key}{suffix}")

        def _refresh_combo():
            i = sel[0]
            current = set(working[i].get("members", [])) if (
                i is not None and 0 <= i < len(working)) else set()
            try:
                known = self._preview_all_known_chars()
            except Exception:
                known = set()
            # display text -> stored token. Char entries: display == token ==
            # char key. Account entries (design §9.5): "<label>  [account]" ->
            # acct:<id>, so the picker offers whole accounts by their label.
            disp_to_token = {k: k for k in (known - current)}
            if amap is not None:
                try:
                    accounts = amap.known_accounts()
                except Exception:
                    accounts = []
                for aid in accounts:
                    token = f"{acct_prefix}{aid}"
                    if token in current:
                        continue
                    disp_to_token[f"{_acct_label(aid)}  [account]"] = token
            win._member_value_by_display = disp_to_token
            win._member_combo["values"] = sorted(disp_to_token)

        def _set_right_enabled(on):
            for wdg in (win._name_entry, win._next_entry, win._prev_entry,
                        win._btn_capture_next, win._btn_capture_prev,
                        win._btn_member_up, win._btn_member_down,
                        win._btn_member_remove, win._btn_member_add,
                        win._member_combo, win._member_listbox,
                        win._btn_mode_chars, win._btn_mode_roles):
                try:
                    wdg.configure(state=("normal" if on else "disabled"))
                except tk.TclError:
                    pass
            win._roles_panel.set_enabled(on)

        def _paint_mode_buttons(mode):
            # Active = sunken + accent (the settings category-button style);
            # inactive = the house dark entry colour.
            for btn, value in ((win._btn_mode_chars, "chars"),
                               (win._btn_mode_roles, "roles")):
                try:
                    if value == mode:
                        btn.configure(relief=tk.SUNKEN, bg=FG_ACCENT,
                                      fg=BG_DARK, activebackground=FG_ACCENT,
                                      activeforeground=BG_DARK)
                    else:
                        btn.configure(relief=tk.RIDGE, bg=BG_ENTRY, fg=FG_TEXT,
                                      activebackground=BG_ENTRY,
                                      activeforeground=FG_TEXT)
                except tk.TclError:
                    pass

        def _show_mode_panel(mode):
            # ONE of the two panels occupies the slot at the bottom of `right`.
            for panel in (win._members_frame, win._roles_panel):
                try:
                    panel.pack_forget()
                except tk.TclError:
                    pass
            if mode == "roles":
                win._roles_panel.pack(fill=tk.BOTH, expand=True)
            else:
                win._members_frame.pack(fill=tk.X)

        def _set_mode(mode):
            i = sel[0]
            if i is None or not (0 <= i < len(working)):
                return
            mode = "roles" if mode == "roles" else "chars"
            working[i]["mode"] = mode
            _paint_mode_buttons(mode)
            _show_mode_panel(mode)
            _render_left(keep_sel=True)   # the row form follows the mode

        def _load_right():
            i = sel[0]
            if i is None or not (0 <= i < len(working)):
                _set_right_enabled(False)
                name_var.set(""); next_var.set(""); prev_var.set("")
                win._member_listbox.delete(0, tk.END)
                win._member_combo["values"] = []
                # Nothing selected → show the (disabled) Characters pane, the
                # pre-roles look: a right pane with NEITHER panel in it would
                # be a new, emptier dialog for the zero-groups case.
                _paint_mode_buttons("chars")
                _show_mode_panel("chars")
                win._roles_panel.reload()      # drop the last group's filters
                return
            _set_right_enabled(True)
            g = working[i]
            name_var.set(g.get("name") or "")
            next_var.set(", ".join(g.get("next") or []))
            prev_var.set(", ".join(g.get("prev") or []))
            _render_members()
            _refresh_combo()
            mode = _group_mode(g)
            _paint_mode_buttons(mode)
            _show_mode_panel(mode)
            win._roles_panel.reload()

        def _flush_right():
            i = sel[0]
            if i is None or not (0 <= i < len(working)):
                return
            g = working[i]
            g["name"] = name_var.get().strip()
            g["next"] = _split(next_var.get())
            g["prev"] = _split(prev_var.get())

        # ── selection / group CRUD ───────────────────────────────────────────
        def _on_select(_evt=None):
            _flush_right()                    # persist edits of the OLD selection
            cur = groups_listbox.curselection()
            sel[0] = cur[0] if cur else None
            _load_right()

        groups_listbox.bind("<<ListboxSelect>>", _on_select)

        def _select_group(index):
            """Select group `index` (None = none) exactly as a click does.

            Test seam, in the spirit of `win._describe_action` below: a dialog
            transient to a withdrawn root is never mapped, and `event_generate`
            delivers nothing to an unmapped window's widgets (map/facts.md), so
            a headless suite cannot reach `<<ListboxSelect>>` any other way."""
            groups_listbox.selection_clear(0, tk.END)
            if index is not None and 0 <= index < len(working):
                groups_listbox.selection_set(index)
                groups_listbox.activate(index)
            _on_select()

        win._select_group = _select_group

        def _on_name_key(_evt=None):
            i = sel[0]
            if i is None or not (0 <= i < len(working)):
                return
            working[i]["name"] = name_var.get().strip()
            _render_left(keep_sel=True)       # live-update the left row

        win._name_entry.bind("<KeyRelease>", _on_name_key)

        def _new_group():
            _flush_right()
            working.append({"name": f"Group {len(working) + 1}", "members": [],
                            "next": [], "prev": [], "order": [],
                            "mode": "chars", "criteria": []})
            sel[0] = len(working) - 1
            _render_left(keep_sel=True)
            _load_right()

        def _del_group():
            i = sel[0]
            if i is None or not (0 <= i < len(working)):
                return
            del working[i]
            sel[0] = None if not working else min(i, len(working) - 1)
            _render_left(keep_sel=True)
            _load_right()

        # ── member CRUD ──────────────────────────────────────────────────────
        def _member_add():
            i = sel[0]
            if i is None or not (0 <= i < len(working)):
                return
            disp = win._member_combo.get().strip()
            if not disp:
                return
            # Map the picked display back to its token (an account label ->
            # acct:<id>); a typed value not in the map is taken as a char key.
            mapping = getattr(win, "_member_value_by_display", {})
            raw = mapping.get(disp) or disp.lower()
            members = working[i].setdefault("members", [])
            if raw not in members:            # duplicate-in-group → silent no-op
                members.append(raw)
            win._member_combo.set("")
            _render_members()
            _refresh_combo()
            _render_left(keep_sel=True)       # member count changed → left row

        def _member_remove():
            i = sel[0]
            if i is None or not (0 <= i < len(working)):
                return
            cur = win._member_listbox.curselection()
            if not cur:
                return
            members = working[i].get("members", [])
            if 0 <= cur[0] < len(members):
                del members[cur[0]]
            _render_members()
            _refresh_combo()
            _render_left(keep_sel=True)

        def _member_move(delta):
            i = sel[0]
            if i is None or not (0 <= i < len(working)):
                return
            cur = win._member_listbox.curselection()
            if not cur:
                return
            j = cur[0]
            members = working[i].get("members", [])
            k = j + delta
            if not (0 <= k < len(members)):
                return
            members[j], members[k] = members[k], members[j]
            _render_members()
            win._member_listbox.selection_clear(0, tk.END)
            win._member_listbox.selection_set(k)   # keep the moved item selected
            win._member_listbox.activate(k)

        # ── key capture ──────────────────────────────────────────────────────
        capturing = [None]      # "next" | "prev" | None

        def _disarm_capture():
            capturing[0] = None
            try:
                win.unbind("<KeyPress>")
            except tk.TclError:
                pass

        def _arm_capture(which):
            if sel[0] is None:
                return
            capturing[0] = which
            win._error_lbl.config(
                text=f"Press a key combo for '{which}'… (Esc cancels)", fg=FG_DIM)
            win.bind("<KeyPress>", _on_capture_key)

        def _on_capture_key(event):
            if capturing[0] is None:
                return
            if event.keysym == "Escape":
                _disarm_capture()
                win._error_lbl.config(text="")
                return "break"
            if event.keysym in hotkey_service._EVENT_MODIFIER_KEYSYMS:
                return "break"                # bare modifier → keep waiting
            keycode = getattr(event, "keycode", None)
            combo = hotkey_service.event_to_hotkey(event.keysym, event.state, keycode)
            if combo is None:
                win._error_lbl.config(
                    text=hotkey_service.capture_hint(event.keysym, event.state, keycode),
                    fg=FG_ORANGE)
                return "break"
            entry = win._next_entry if capturing[0] == "next" else win._prev_entry
            entry.delete(0, tk.END)
            entry.insert(0, combo)            # capture REPLACES the field
            win._error_lbl.config(text="")
            _disarm_capture()
            return "break"

        # ── EVE-O preset (immediate, EVE-O parity) ───────────────────────────
        def _preset():
            _flush_right()                    # persist right-pane edits first
            self._preview_hotkey_preset()     # persists cfg groups[0] = F14/F13
            if not working:
                working.append({"name": "All clients", "members": [],
                                "next": [], "prev": [], "order": [],
                                "mode": "chars", "criteria": []})
                sel[0] = 0
            working[0].setdefault("name", "All clients")
            working[0].setdefault("members", [])
            working[0].setdefault("mode", "chars")
            working[0].setdefault("criteria", [])
            working[0]["next"] = ["F14"]      # mirror into the working copy so OK
            working[0]["prev"] = ["F13"]      # never reverts the preset
            _render_left(keep_sel=True)
            if sel[0] == 0:
                _load_right()

        # ── describe / OK ────────────────────────────────────────────────────
        def _describe_action(act):
            if not act:
                return "hotkey"
            if act[0] == "cycle":
                gi = act[1]
                nm = working[gi].get("name") if 0 <= gi < len(working) else None
                nm = (nm or "").strip() or f"Group {gi + 1}"
                return f"cycle {'next' if act[2] > 0 else 'prev'} — {nm}"
            if act[0] == "focus":
                return f"focus {act[1]}"
            if act[0] == "minall":
                return "minimize all"
            return "hotkey"

        win._describe_action = _describe_action

        def _ok():
            _flush_right()
            # Validate names + every hotkey string BEFORE touching config.
            msgs = []
            for i, g in enumerate(working):
                nm = (g.get("name") or "").strip() or f"Group {i + 1}"
                g["name"] = nm
                for key in list(g.get("next") or []) + list(g.get("prev") or []):
                    try:
                        hotkey_service.parse_hotkey(key)
                    except ValueError as exc:
                        msgs.append(f"{nm}: {exc}")
                # Roles mode only (design §B5): a ship-type/class/tag filter
                # with no value would match nothing, so the group would cycle
                # nobody — block instead of shipping a silently dead hotkey.
                # The CORE deliberately never strips, so the strip is here.
                if _group_mode(g) == "roles":
                    for crit in cycle_roles.normalize_criteria(g.get("criteria")):
                        kind = crit["kind"]
                        if (kind in cycle_roles.VALUE_KINDS
                                and not crit["value"].strip()):
                            label = cycle_roles.KIND_LABELS[kind]
                            msgs.append(
                                f"{nm}: a {label} filter needs a value")
            if msgs:
                win._error_lbl.config(text="  •  ".join(msgs), fg=FG_ORANGE)
                return
            hk["groups"] = working
            # Account aliases (design §9.5): write user names, empty deletes so
            # the account falls back to its auto label. Normalized like labels.
            avars = getattr(win, "_account_alias_vars", {})
            if avars:
                aliases = cfg.setdefault("account_aliases", {})
                for aid, avar in avars.items():
                    norm = " ".join(str(avar.get()).split())
                    if norm:
                        aliases[str(aid)] = norm
                    else:
                        aliases.pop(str(aid), None)
                # An alias can change account_for_char answers (its hint step
                # walks known_accounts(), alias keys included) without a map
                # revision bump: fill any id slot that opened. Saved below.
                try:
                    PreviewWiringMixin._preview_heal_account_slots(self, cfg)
                except Exception:
                    log.exception("[preview] account slot heal failed")
            self._save_config()
            # Re-register + surface conflicts (only if a service already exists;
            # the enable path registers otherwise). Dialog stays open on failures.
            failures = {}
            if self._preview_hotkeys is not None:
                try:
                    svc = self._preview_restart_hotkeys()
                    failures = dict(getattr(svc, "failures", {}) or {})
                except Exception:
                    log.exception("[preview] cycle-groups re-register failed")
            if failures:
                amap = getattr(self, "_preview_hotkey_map", {}) or {}
                fmsgs = [f"{_describe_action(amap.get(hk_id))}: "
                         f"{hotkey_service.format_error(code)}"
                         for hk_id, code in failures.items()]
                win._error_lbl.config(text="  •  ".join(fmsgs), fg=FG_ORANGE)
                return
            try:
                win.destroy()
            except tk.TclError:
                pass

        btns = tk.Frame(win, bg=BG_PANEL)
        btns.pack(fill=tk.X, pady=8)
        win._btn_ok = ttk.Button(btns, text="OK", style="Dark.TButton",
                                 command=_ok)
        win._btn_ok.pack(side=tk.LEFT, padx=8)
        win._btn_cancel = ttk.Button(btns, text="Cancel", style="Dark.TButton",
                                     command=win.destroy)
        win._btn_cancel.pack(side=tk.LEFT, padx=2)

        _render_left(keep_sel=False)
        if working:
            groups_listbox.selection_set(0)
            groups_listbox.activate(0)
        _load_right()

        if not _test_no_wait:
            self.root.wait_window(win)
        return win

    def _open_preview_hotkeys_dialog(self, _test_no_wait=False):
        """Modal to edit native-preview hotkeys: per-known-character focus keys
        and minimize-all (cycle hotkeys moved to _open_preview_cycle_groups_dialog).
        Mirrors the overlay
        rules dialog conventions (themed Toplevel + transient + grab_set). On OK
        it rebuilds bindings, restarts the service, and surfaces any per-binding
        conflicts (RegisterHotKey error 1409) via hotkey_service.format_error.

        Returns the Toplevel (tests pass _test_no_wait=True to skip wait_window).
        """
        cfg = self._preview_cfg()
        hk = cfg.setdefault("hotkeys", {})
        hk.setdefault("focus", {})
        groups = hk.setdefault("groups", [])
        if not groups:
            groups.append({"name": "All clients", "members": [],
                           "next": [], "prev": [], "order": []})
        hk.setdefault("minimize_all", [])

        win = tk.Toplevel(self.root)
        win.title("Preview hotkeys")
        make_modal(win, self.root, base_bg=BG_DARK)

        tk.Label(win, text="Per-character focus keys "
                 "(e.g. Control+F9 — brings that client to the front):",
                 bg=BG_PANEL, fg=FG_TEXT, font=("Consolas", 10, "bold")).pack(
                     anchor="w", padx=10, pady=(10, 2))
        focus_frame = tk.Frame(win, bg=BG_PANEL)
        focus_frame.pack(fill=tk.X, padx=10)

        # Seed the char Combobox from ESI accounts + currently-live client names.
        known = []
        for a in getattr(self, "esi_accounts", []) or []:
            nm = getattr(a, "character_name", None)
            if nm:
                known.append(nm)
        for c in self._preview_clients.values():
            if not c.is_login and c.char_name and c.char_name not in known:
                known.append(c.char_name)

        focus_rows = []   # {name: StringVar, key: StringVar, status: Label}

        def _add_focus_row(name="", key=""):
            r = len(focus_rows)
            nv = tk.StringVar(value=name)
            kv = tk.StringVar(value=key)
            ttk.Combobox(focus_frame, textvariable=nv, values=known, width=20,
                         font=("Consolas", 9)).grid(row=r, column=0, padx=2, pady=1)
            tk.Entry(focus_frame, textvariable=kv, font=("Consolas", 9), bg=BG_ENTRY,
                     fg=FG_WHITE, insertbackground=FG_WHITE, width=18).grid(
                         row=r, column=1, padx=2)
            st = tk.Label(focus_frame, text="", bg=BG_PANEL, fg=FG_DIM,
                          font=("Consolas", 9), width=26, anchor="w")
            st.grid(row=r, column=2, padx=2)
            focus_rows.append({"name": nv, "key": kv, "status": st})

        for name, key in (hk.get("focus", {}) or {}).items():
            _add_focus_row(name, key)
        if not focus_rows:
            _add_focus_row()

        ttk.Button(win, text="+ Add character", style="Dark.TButton",
                   command=lambda: _add_focus_row()).pack(
                       anchor="w", padx=10, pady=(2, 8))

        # Cycle hotkeys are managed per-group in their own dialog now (Task 2);
        # this dialog keeps only per-character focus keys + minimize-all. The old
        # inline group-0 next/prev/order editor is replaced by a pointer button.
        tk.Label(win, text="Keys for cycling through clients:", bg=BG_PANEL,
                 fg=FG_TEXT, font=("Consolas", 10, "bold")).pack(
                     anchor="w", padx=10, pady=(4, 2))
        win._btn_open_cycle_groups = ttk.Button(
            win, text="Cycle groups…", style="Dark.TButton",
            command=self._open_preview_cycle_groups_dialog)
        win._btn_open_cycle_groups.pack(anchor="w", padx=10, pady=(0, 8))

        # Minimize-all.
        tk.Label(win, text="Minimize all clients:", bg=BG_PANEL, fg=FG_TEXT,
                 font=("Consolas", 10, "bold")).pack(anchor="w", padx=10, pady=(4, 2))
        minall_var = tk.StringVar(value=", ".join(hk.get("minimize_all", []) or []))
        tk.Entry(win, textvariable=minall_var, font=("Consolas", 9), bg=BG_ENTRY,
                 fg=FG_WHITE, insertbackground=FG_WHITE, width=18).pack(
                     anchor="w", padx=10, pady=(0, 4))

        status_lbl = tk.Label(win, text="", bg=BG_PANEL, fg=FG_DIM,
                              font=("Consolas", 9), justify=tk.LEFT, wraplength=420)
        status_lbl.pack(anchor="w", padx=10, pady=(2, 4))

        def _split(text):
            return [p.strip() for p in str(text).replace("\n", ",").split(",")
                    if p.strip()]

        def _ok():
            focus_out = {}
            for row in focus_rows:
                name = row["name"].get().strip().lower()
                key = row["key"].get().strip()
                if name and key:
                    focus_out[name] = key
            hk["focus"] = focus_out
            hk["minimize_all"] = _split(minall_var.get())
            self._save_config()
            # Re-register + surface conflicts. Restart even if native isn't live
            # yet only when a service already exists; otherwise enable path does it.
            failures = {}
            if self._preview_hotkeys is not None:
                try:
                    svc = self._preview_restart_hotkeys()
                    failures = dict(getattr(svc, "failures", {}) or {})
                except Exception:
                    log.exception("[preview] hotkey re-register failed")
            # Report any conflicts inline; the dialog stays open so the user can fix.
            _bindings, actions, errors = self._preview_hotkey_bindings(
                hk, {c.key for c in self._preview_clients.values()})
            msgs = list(errors)
            for hk_id, code in failures.items():
                act = actions.get(hk_id)
                label = _describe_action(act)
                msgs.append(f"{label}: {hotkey_service.format_error(code)}")
            if msgs:
                status_lbl.config(text="  •  ".join(msgs), fg="#ff9500")
            else:
                try:
                    win.destroy()
                except tk.TclError:
                    pass

        def _describe_action(act):
            if not act:
                return "hotkey"
            if act[0] == "focus":
                return f"focus {act[1]}"
            if act[0] == "cycle":
                gi = act[1]
                nm = groups[gi].get("name") if 0 <= gi < len(groups) else None
                nm = nm or f"Group {gi + 1}"
                return f"cycle {'next' if act[2] > 0 else 'prev'} — {nm}"
            if act[0] == "minall":
                return "minimize all"
            return "hotkey"

        btns = tk.Frame(win, bg=BG_PANEL)
        btns.pack(fill=tk.X, pady=8)
        ttk.Button(btns, text="OK", style="Dark.TButton",
                   command=_ok).pack(side=tk.LEFT, padx=8)
        ttk.Button(btns, text="Cancel", style="Dark.TButton",
                   command=win.destroy).pack(side=tk.LEFT, padx=2)
        if not _test_no_wait:
            self.root.wait_window(win)
        return win

    def _preview_update_shown_summary(self):
        """Refresh the '(N of M shown)' label next to the Previews… button."""
        lbl = getattr(self, "_preview_shown_summary_lbl", None)
        if lbl is None:
            return
        try:
            known = self._preview_all_known_chars()
            if not known:
                lbl.config(text="")
                return
            shown = self._preview_shown_chars(
                known, self._preview_cfg().get("disabled_chars", []))
            lbl.config(text=f"({len(shown)} of {len(known)} shown)")
        except tk.TclError:
            pass

    def _preview_apply_shown_chars(self):
        """Persist the Previews… checklist to `disabled_chars` (show-oriented:
        an UNchecked box disables that character). Never deletes a layout / size
        / hotkey — hiding a preview only stops it from being shown. Pushes the
        new shown set to the settings summary and the GamelogMonitor scope."""
        cfg = self._preview_cfg()
        disabled = []
        for key, var in getattr(self, "_preview_show_vars", {}).items():
            try:
                shown = bool(var.get())
            except tk.TclError:
                shown = True
            if not shown:
                disabled.append(key)
        cfg["disabled_chars"] = sorted(disabled)   # deterministic order
        self._save_config()
        self._preview_update_shown_summary()
        self._preview_sync_gamelog_scope()

    def _open_preview_previews_dialog(self, _test_no_wait=False):
        """First-class 'which previews to show' modal (Task C2). Lists every
        character ever seen (ESI accounts ∪ live clients ∪ saved layouts) with a
        checkbox = 'show this preview' (checked = visible). Unchecking hides +
        withdraws that tile on the next tick and NEVER deletes its layout / size /
        hotkey. Includes Show-all / Hide-all and a live '(N of M shown)' count.

        Returns the Toplevel (tests pass _test_no_wait=True to skip wait_window)."""
        known = sorted(self._preview_all_known_chars())
        disabled = {str(k).strip().lower()
                    for k in (self._preview_cfg().get("disabled_chars", []) or [])}

        win = tk.Toplevel(self.root)
        win.title("Which previews to show")
        make_modal(win, self.root, base_bg=BG_DARK)

        tk.Label(win, text="Check a character to show its live preview. "
                 "Unchecking only hides it — layouts and hotkeys are kept.",
                 bg=BG_PANEL, fg=FG_TEXT, font=("Consolas", 10),
                 justify=tk.LEFT, wraplength=420).pack(
                     anchor="w", padx=10, pady=(10, 6))

        count_lbl = tk.Label(win, text="", bg=BG_PANEL, fg=FG_DIM,
                             font=("Consolas", 9))
        count_lbl.pack(anchor="w", padx=10)

        self._preview_show_vars = {}

        def _refresh_count():
            shown = sum(1 for v in self._preview_show_vars.values()
                        if _safe_get(v))
            count_lbl.config(text=f"({shown} of {len(self._preview_show_vars)} shown)")

        def _safe_get(v):
            try:
                return bool(v.get())
            except tk.TclError:
                return True

        list_frame = tk.Frame(win, bg=BG_PANEL)
        list_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        if not known:
            tk.Label(list_frame, text="(no characters seen yet)", bg=BG_PANEL,
                     fg=FG_DIM, font=("Consolas", 9)).pack(anchor="w")
        for key in known:
            var = tk.BooleanVar(value=(key not in disabled))
            self._preview_show_vars[key] = var
            tk.Checkbutton(
                list_frame, text=key, variable=var,
                command=_refresh_count, font=("Consolas", 10),
                fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                activebackground=BG_PANEL, activeforeground=FG_TEXT,
                anchor="w").pack(anchor="w", fill=tk.X)
        _refresh_count()

        def _set_all(value):
            for v in self._preview_show_vars.values():
                try:
                    v.set(value)
                except tk.TclError:
                    pass
            _refresh_count()

        tools = tk.Frame(win, bg=BG_PANEL)
        tools.pack(fill=tk.X, padx=10, pady=(2, 4))
        ttk.Button(tools, text="Show all", style="Dark.TButton",
                   command=lambda: _set_all(True)).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(tools, text="Hide all", style="Dark.TButton",
                   command=lambda: _set_all(False)).pack(side=tk.LEFT)

        def _ok():
            self._preview_apply_shown_chars()
            try:
                win.destroy()
            except tk.TclError:
                pass

        btns = tk.Frame(win, bg=BG_PANEL)
        btns.pack(fill=tk.X, pady=8)
        ttk.Button(btns, text="OK", style="Dark.TButton",
                   command=_ok).pack(side=tk.LEFT, padx=8)
        ttk.Button(btns, text="Cancel", style="Dark.TButton",
                   command=win.destroy).pack(side=tk.LEFT, padx=2)
        if not _test_no_wait:
            self.root.wait_window(win)
        return win

    def _open_preview_never_minimize_dialog(self, _test_no_wait=False):
        """C3 'never minimize' modal (EVE-O PriorityClients parity). Lists every
        known character with a checkbox = 'exempt from minimize-inactive'. Checked
        keys are stored in `never_minimize` (exact lowercased-key match); they are
        never auto-minimized when you switch away. Editing this list never touches
        layouts, hotkeys, or the shown-characters set.

        Returns the Toplevel (tests pass _test_no_wait=True to skip wait_window)."""
        known = sorted(self._preview_all_known_chars())
        never = {str(k).strip().lower()
                 for k in (self._preview_cfg().get("never_minimize", []) or [])}

        win = tk.Toplevel(self.root)
        win.title("Never minimize")
        make_modal(win, self.root, base_bg=BG_DARK)

        tk.Label(win, text="Check a character to keep it OPEN when you switch "
                 "away (exempt from Minimize inactive).",
                 bg=BG_PANEL, fg=FG_TEXT, font=("Consolas", 10),
                 justify=tk.LEFT, wraplength=420).pack(
                     anchor="w", padx=10, pady=(10, 6))

        def _ok():
            self._preview_apply_never_minimize()
            try:
                win.destroy()
            except tk.TclError:
                pass

        # PREV-5: pack buttons FIRST at bottom so long character lists never clip OK/Cancel.
        btns = tk.Frame(win, bg=BG_PANEL)
        btns.pack(side=tk.BOTTOM, fill=tk.X, pady=8)
        ttk.Button(btns, text="OK", style="Dark.TButton",
                   command=_ok).pack(side=tk.LEFT, padx=8)
        ttk.Button(btns, text="Cancel", style="Dark.TButton",
                   command=win.destroy).pack(side=tk.LEFT, padx=2)

        self._preview_never_vars = {}
        scroll_wrap = tk.Frame(win, bg=BG_PANEL)
        scroll_wrap.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        canvas = tk.Canvas(scroll_wrap, bg=BG_PANEL, highlightthickness=0, bd=0, height=280)
        vsb = ttk.Scrollbar(scroll_wrap, orient=tk.VERTICAL, command=canvas.yview)
        list_frame = tk.Frame(canvas, bg=BG_PANEL)
        win_id = canvas.create_window((0, 0), window=list_frame, anchor="nw")
        list_frame.bind(
            "<Configure>",
            lambda _e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.bind(
            "<Configure>",
            lambda e: canvas.itemconfig(win_id, width=e.width),
        )
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        def _on_wheel(event):
            delta = getattr(event, "delta", 0)
            if delta:
                canvas.yview_scroll(-1 if delta > 0 else 1, "units")

        canvas.bind("<MouseWheel>", _on_wheel)
        list_frame.bind("<MouseWheel>", _on_wheel)

        if not known:
            tk.Label(list_frame, text="(no characters seen yet)", bg=BG_PANEL,
                     fg=FG_DIM, font=("Consolas", 9)).pack(anchor="w")
        for key in known:
            var = tk.BooleanVar(value=(key in never))
            self._preview_never_vars[key] = var
            cb = tk.Checkbutton(
                list_frame, text=key, variable=var, font=("Consolas", 10),
                fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                activebackground=BG_PANEL, activeforeground=FG_TEXT,
                anchor="w",
            )
            cb.pack(anchor="w", fill=tk.X)
            cb.bind("<MouseWheel>", _on_wheel)
        if not _test_no_wait:
            self.root.wait_window(win)
        return win

    def _preview_apply_never_minimize(self):
        """Persist the checked exemptions into `never_minimize`. Keys are the same
        lowercased char keys used everywhere in the preview subsystem; characters
        not shown in the dialog keep their existing membership untouched."""
        vars_ = getattr(self, "_preview_never_vars", None)
        if vars_ is None:
            return
        cfg = self._preview_cfg()
        existing = {str(k).strip().lower()
                    for k in (cfg.get("never_minimize", []) or [])}
        shown = set(vars_)
        checked = set()
        for key, v in vars_.items():
            try:
                if v.get():
                    checked.add(key)
            except tk.TclError:
                checked.add(key)          # widget gone → keep it exempt (fail safe)
        # Preserve keys not shown in this dialog; replace membership for shown keys.
        cfg["never_minimize"] = sorted((existing - shown) | checked)
        self._save_config()

    # ── Monitor pinning (monitor_pin.py) ────────────────────────────────────
    # Delay before the single re-assert move. With ~10 clients mass-launching,
    # EVE can re-apply its own saved window position ~1s after login and clobber
    # the first move; a second idempotent move to the same rect wins that race.
    _MONITOR_PIN_REASSERT_MS = 1800

    def _preview_maybe_pin_monitor(self, client, allow_retry=True):
        """Resolve `client`'s monitor assignment and move its real window onto the
        target monitor. Fires on the login→character rekey — the exact moment the
        pilot's identity becomes known. No-op for login windows (key ""),
        unassigned chars, or a target monitor that isn't currently present. Runs
        on the UI thread (the native tick); move_window touches no Tk, and the
        re-assert is scheduled via Tk `after`.

        `allow_retry` is False on the ONE bounded retry a Linux deferral
        schedules (see `_preview_pin_retry_later`), so a layout that never
        arrives costs two attempts, not a retry loop."""
        if client.is_login or not client.key:
            return
        cfg = self._preview_cfg()
        device = monitor_pin.resolve_assignment(
            client.key, cfg.get("monitor_assignments", {}),
            cfg.get("monitor_pin_default", ""))
        if not device:
            return
        win32 = getattr(self, "_preview_monitor_win32", None)
        monitors = _preview_pin_monitors(
            win32, getattr(self, "_preview_thumb_backend", None))
        if not monitors and getattr(win32, "last_reason", None):
            # Wine only: the helper's X layout has not landed yet, so the pin
            # was DEFERRED rather than refused. Dropping it here costs the
            # pilot their placement for the whole session; the layout normally
            # arrives milliseconds later, so try exactly once more. On Windows
            # there is no wrapper and no last_reason — this branch is dead.
            if allow_retry:
                self._preview_pin_retry_later(client)
            return
        plan = self._preview_pin_plan(client, monitors, device)
        if plan is None:
            log.info("[monitor-pin] target monitor %s not present for %s; skip",
                     device, client.key)
            return
        hwnd = client.hwnd
        try:
            window_activator.move_window(
                hwnd, *plan, win32=getattr(self, "_preview_move_win32", None))
        except Exception:
            log.exception("[monitor-pin] rekey move failed for %s", client.key)
            return
        # One delayed re-assert of the SAME rect (idempotent) — see the constant.
        try:
            self.root.after(
                self._MONITOR_PIN_REASSERT_MS,
                lambda h=hwnd, p=plan: self._preview_reassert_pin(h, p))
        except Exception:
            pass

    def _preview_pin_plan(self, client, monitors, device):
        """Plan ONE pin placement, applying the Wine SCALED safety valve.

        Returns an `(x, y, w, h)` placement or None (target device absent).

        The valve: `last_corrected` True means `x11_thumbs` handed us a
        DPI-shrunk Wine monitor list multiplied back up by a scale factor — a
        correction that rests on Wine scaling the monitor QUERY but not
        `SetWindowPos`. If that assumption is wrong the MOVE still lands
        roughly right, but plan_move's FILL branch would RESIZE the client to
        a rect that is out by the scale factor and corrupt its swapchain. So
        when the plan rests on that correction the client keeps its own
        width/height and only the position is applied — then clamped inside
        the union of `monitors`' (also corrected) rects, since the scaling
        that produced them is exactly the thing that might be wrong: keeping
        the client's own size can otherwise land it partly or wholly off
        every screen. Windows never wraps the enumerator, and a forced `x11`
        rebuild never sets `last_corrected` either (it discards Wine's rects
        for X's own, which need no valve) — the plan is returned untouched in
        both cases."""
        rect = tuple(client.rect)
        if bool(getattr(client, "is_iconic", False)):
            # PREV-2: minimized windows report a ~160x28 iconic rect; plan from
            # rcNormalPosition so restoring keeps the client's normal size.
            u = getattr(self, "_preview_win32", None)
            if u is None:
                try:
                    u = window_activator._real_user32()
                except Exception:
                    u = None
            get_placement = getattr(u, "get_window_placement", None) if u is not None else None
            if callable(get_placement):
                try:
                    _show_cmd, normal = get_placement(client.hwnd)
                    nl, nt, nr, nb = (int(v) for v in normal)
                    if nr > nl and nb > nt:
                        rect = (nl, nt, nr, nb)
                except Exception:
                    pass
        plan = monitor_pin.plan_move_for_client(rect, monitors, device)
        if plan is None:
            return None
        if not getattr(getattr(self, "_preview_monitor_win32", None),
                       "last_corrected", False):
            return plan
        l, t, r, b = rect
        w, h = max(0, r - l), max(0, b - t)
        if w and h and (w, h) != (plan[2], plan[3]):
            log.info("[monitor-pin] scaled Wine layout: moving %s to "
                     "(%d,%d) WITHOUT resizing - keeping %dx%d (planned "
                     "%dx%d)", client.key, plan[0], plan[1], w, h,
                     plan[2], plan[3])
            plan = (plan[0], plan[1], w, h)
        return self._preview_pin_clamp_to_monitors(plan, monitors)

    def _preview_pin_clamp_to_monitors(self, plan, monitors):
        """Clamp `plan`'s (x, y) inside the union of `monitors`' rects,
        keeping w/h untouched. Position-only fallback for the Wine SCALED
        valve above: the correction that produced `monitors` is itself the
        thing that might be off, so this is the last line of defense against
        a client landing off every screen."""
        if not monitors:
            return plan
        x, y, w, h = plan
        lefts = [m.rect[0] for m in monitors]
        tops = [m.rect[1] for m in monitors]
        rights = [m.rect[2] for m in monitors]
        bottoms = [m.rect[3] for m in monitors]
        ul, ut, ur, ub = min(lefts), min(tops), max(rights), max(bottoms)
        nx = monitor_pin._clamp(x, ul, ur - w)
        ny = monitor_pin._clamp(y, ut, ub - h)
        return (nx, ny, w, h)

    def _preview_pin_retry_later(self, client):
        """Schedule the ONE bounded retry of a pin the X layout deferred.

        At most one pending retry per character key (a mass login re-detects
        the same client on several ticks), and the retry itself never
        schedules another. A destroyed/absent root simply drops it — the pin
        is a convenience, never a reason to raise into the Tk after-loop."""
        key = client.key
        pending = getattr(self, "_preview_pin_retries", None)
        if pending is None:
            pending = self._preview_pin_retries = set()
        if key in pending:
            return
        root = getattr(self, "root", None)
        if root is None:
            return
        hwnd = client.hwnd
        try:
            root.after(self._MONITOR_PIN_REASSERT_MS,
                       lambda k=key, h=hwnd: self._preview_pin_retry(k, h))
        except Exception:
            return
        pending.add(key)
        log.info("[monitor-pin] pin for %s deferred; one retry in %d ms",
                 key, self._MONITOR_PIN_REASSERT_MS)

    def _preview_pin_retry(self, key, hwnd):
        """Re-run one deferred pin. Guarded: the client may have closed, been
        rekeyed or been replaced during the delay, and no exception may escape
        into the Tk after-loop."""
        try:
            pending = getattr(self, "_preview_pin_retries", None)
            if pending is not None:
                pending.discard(key)
        except Exception:
            pass
        client = (self._preview_clients or {}).get(hwnd)
        if client is None or client.is_login or client.key != key:
            return
        try:
            self._preview_maybe_pin_monitor(client, allow_retry=False)
        except Exception:
            log.exception("[monitor-pin] deferred retry failed for %s", key)

    def _preview_reassert_pin(self, hwnd, plan):
        """Re-apply the planned rect once, guarded: the client/tile may have closed
        during the delay (no exception may escape into the Tk after-loop)."""
        if hwnd not in self._preview_clients and hwnd not in self._preview_tiles:
            return
        try:
            window_activator.move_window(
                hwnd, *plan, win32=getattr(self, "_preview_move_win32", None))
        except Exception:
            log.exception("[monitor-pin] re-assert move failed")

    def _preview_pin_move_client(self, client, monitors, device):
        """Plan + issue one move for a live client onto `device`. Returns True on a
        move, False when the device isn't present or the move errored."""
        plan = self._preview_pin_plan(client, monitors, device)
        if plan is None:
            log.info("[monitor-pin] target monitor %s not present for %s; skip",
                     device, client.key)
            return False
        try:
            window_activator.move_window(
                client.hwnd, *plan,
                win32=getattr(self, "_preview_move_win32", None))
        except Exception:
            log.exception("[monitor-pin] move failed for %s", client.key)
            return False
        return True

    def _preview_pin_move_key(self, key):
        """Move the live client(s) for one char key onto its resolved monitor NOW.
        Fresh find_clients sweep so it works even when native preview mode is off."""
        cfg = self._preview_cfg()
        device = monitor_pin.resolve_assignment(
            key, cfg.get("monitor_assignments", {}),
            cfg.get("monitor_pin_default", ""))
        if not device:
            return
        try:
            clients = self._preview_find_clients()
        except Exception:
            log.exception("[monitor-pin] client sweep failed")
            return
        monitors = _preview_pin_monitors(
            getattr(self, "_preview_monitor_win32", None),
            getattr(self, "_preview_thumb_backend", None))
        for c in clients:
            if not c.is_login and c.key == key:
                self._preview_pin_move_client(c, monitors, device)

    def _preview_pin_set_default(self, device):
        """Persist the global-default device ("" = off). Does not move anyone — the
        default takes effect on the next login or via Apply (changing the default
        should never yank every live client mid-session)."""
        cfg = self._preview_cfg()
        cfg["monitor_pin_default"] = device or ""
        self._save_config()

    def _preview_pin_set_char(self, key, value):
        """Persist one char's assignment and apply it to that char's live client
        immediately (instant feedback). value: "" clears the explicit assignment
        (fall back to the default), "none" = never move, else a device string."""
        cfg = self._preview_cfg()
        assigns = cfg.setdefault("monitor_assignments", {})
        if value:
            assigns[key] = value
        else:
            assigns.pop(key, None)
        self._save_config()
        self._preview_pin_move_key(key)

    # ── Character grouping: preview.char_accounts ({char_key: label}) ───────
    # The Characters pane's Account column is the only writer; the readers are
    # the pane itself and (later) the per-account preview slot. Every one of
    # them goes through these accessors so "what account is this character on"
    # has ONE answer — config.json is hand-editable, so the normalization and
    # the cap cannot live in the widget.

    @staticmethod
    def _preview_normalize_account_label(value) -> str:
        """Canonical form of an account label: trimmed, inner whitespace runs
        collapsed. Anything that is not a real string is not a label ("")."""
        if not isinstance(value, str):
            return ""
        return " ".join(value.split())

    def _preview_char_accounts(self) -> dict:
        """Normalized {char_key: label} view of preview.char_accounts.

        A read-through copy, never the stored dict: entries whose key or label
        normalizes away are dropped so every reader sees the same shape. The
        stored block itself is left exactly as written — including a
        hand-edited group with more than _PREVIEW_ACCOUNT_CAP members."""
        raw = self._preview_cfg().get("char_accounts")
        if not isinstance(raw, dict):
            return {}
        out = {}
        for key, label in raw.items():
            key = str(key).strip().lower() if isinstance(key, str) else ""
            label = PreviewWiringMixin._preview_normalize_account_label(label)
            if key and label:
                out[key] = label
        return out

    def _preview_account_of(self, char_key) -> str:
        """The account label this character belongs to, or "" if ungrouped."""
        key = str(char_key).strip().lower() if isinstance(char_key, str) else ""
        if not key:
            return ""
        return self._preview_char_accounts().get(key, "")

    def _preview_effective_account_of(self, char_key) -> str:
        """The account this character is EFFECTIVELY on, three steps in order:
        (1) the character's own manual char_accounts label; (2) else a manual
        label carried by a DIFFERENT character on the same observed account
        (the sorted-first labelled sibling wins when they disagree), so an
        unlabelled alt shares its hand-labelled main's slot; (3) else the
        observed account's auto label from the ground-truth map; else "".

        The read-time overlay behind auto-grouping (spec §9.3). "Manual wins" is
        STRUCTURAL, not a merge: this NEVER writes an observed account back into
        preview.char_accounts. A character seen only through observation (never
        hand-labelled) reaches the display and the slot seeder through THIS
        accessor and is still absent from `_preview_char_accounts()` — the
        stored block stays 100 % user-authored.

        Guarded on the map itself: with `_account_map` None (construction
        failed, the kill switch, or a bare unit host) this degrades to
        manual-only — exactly today's behaviour. `account_for_char` /
        `label_for_account` are pure reads; a fault in either degrades to "".
        `_preview_account_of` is the single owner of the manual answer, so the
        two can never disagree about what "manual" means.

        Steps (1)-(2) and the account lookup live in
        `_preview_account_basis`, shared with `_preview_layout_key` (which
        keys step 3 by account ID instead of this display label)."""
        label, acct = PreviewWiringMixin._preview_account_basis(self, char_key)
        if label or acct is None:
            return label
        try:
            return self._account_map.label_for_account(acct)
        except Exception:
            return ""

    def _preview_account_basis(self, char_key):
        """`(manual_label, account_id)` behind both the display label and the
        slot key: the character's own manual label, else a same-account
        sibling's manual label (sorted-first labelled sibling) -- account_id is
        then None, or the observed id when the label is inherited -- else
        `("", <observed id or None>)`. One owner of "manual, then sibling", so
        `_preview_effective_account_of` (display) and `_preview_layout_key`
        (slot) can never disagree about which characters a manual label owns.

        Called as `FCToolGUI._preview_account_basis(self, ...)` so the bare
        SimpleNamespace test hosts need no extra binding. No map (or a fault in
        it) degrades to manual-only."""
        manual = self._preview_account_of(char_key)
        if manual:
            return manual, None
        amap = getattr(self, "_account_map", None)
        if amap is None:
            return "", None
        try:
            acct = amap.account_for_char(char_key)
        except Exception:
            return "", None
        if acct is None:
            return "", None
        # Same account, same slot: an unlabelled alt on an account that a
        # DIFFERENT character hand-labelled shares that label (sorted-first
        # labelled char wins when they disagree). Pure dict pass, no IO; any
        # fault falls through to "no inherited label".
        try:
            own = str(char_key).strip().lower()
            manual_all = self._preview_char_accounts()
            for other in sorted(manual_all):
                if other != own and amap.account_for_char(other) == acct:
                    return manual_all[other], acct
        except Exception:
            pass
        return "", acct

    def _preview_account_mismatches(self) -> dict:
        """{char_key: observed_account_id} for characters whose MANUAL grouping
        disagrees with observation — exactly `AccountMap.mismatches` over the
        stored (manual) grouping, which is why the manual view is passed
        explicitly (a no-arg `mismatches()` is inert and returns {}).

        A character is flagged when it shares a manual account label with
        another character the map observed on a DIFFERENT account. Consumed by
        the Characters-pane mismatch marker. A no-map host (or any fault)
        yields {} — no marks, today's behaviour."""
        amap = getattr(self, "_account_map", None)
        if amap is None:
            return {}
        try:
            return amap.mismatches(self._preview_char_accounts())
        except Exception:
            return {}

    def _preview_account_labels(self) -> list:
        """Every account label in use, sorted, one entry per account (a
        case-variant spelling is the same account — see _preview_set_char_account)."""
        seen: dict = {}
        for label in self._preview_char_accounts().values():
            seen.setdefault(label.casefold(), label)
        return sorted(seen.values(), key=str.casefold)

    def _preview_account_members(self, label) -> list:
        """The char keys on one account label, sorted. Case-insensitive."""
        want = PreviewWiringMixin._preview_normalize_account_label(label).casefold()
        if not want:
            return []
        return sorted(k for k, v in self._preview_char_accounts().items()
                      if v.casefold() == want)

    def _preview_account_full_note(self, label) -> str:
        """The pane's refusal wording — single source, so the cap and the
        sentence explaining it can never drift."""
        return (f"'{label}' already has {PreviewWiringMixin._PREVIEW_ACCOUNT_CAP} "
                f"characters")

    def _preview_set_char_account(self, char_key, label) -> bool:
        """Persist one character's account label. "" (or blank) removes it.

        Returns False and writes NOTHING when the cap refuses the assignment —
        the caller reverts its widget and surfaces _preview_account_full_note.
        Re-assigning a character that is ALREADY on the label is never a new
        member, so a full (or hand-edited oversized) account can still be
        re-picked; only growing it is refused.

        False ALSO means an unusable char_key (blank, or not a string): there
        is nothing to store it under. A caller that turns False into "that
        account is full" must rule this out first — the pane does, by building
        no control at all for a card with no character name."""
        key = str(char_key).strip().lower() if isinstance(char_key, str) else ""
        if not key:
            return False
        want = PreviewWiringMixin._preview_normalize_account_label(label)
        current = self._preview_char_accounts()
        if want:
            # A case variant of an existing label joins THAT account rather
            # than forking a lookalike one: a fork would dodge the cap and
            # (with account slots on) claim a layout rect of its own.
            for existing in current.values():
                if existing.casefold() == want.casefold():
                    want = existing
                    break
        if current.get(key, "") == want:
            return True                     # no-op: never a pointless save
        if want and len(self._preview_account_members(want)) >= \
                PreviewWiringMixin._PREVIEW_ACCOUNT_CAP:
            return False
        cfg = self._preview_cfg()
        # With account slots on (raw read, the _preview_layout_key discipline)
        # a label edit re-keys the character's geometry slot; note the slot
        # it leaves so the new one can start where the tile is.
        raw = self.config.get("preview")
        slots = isinstance(raw, dict) and raw.get("account_slots", False)
        try:
            old_slot = self._preview_layout_key(key) if slots else None
        except Exception:
            slots = False               # no old slot known: no carry, the save stands
            log.exception("[preview] slot key lookup failed")
        accounts = cfg.get("char_accounts")
        if not isinstance(accounts, dict):
            accounts = {}
            cfg["char_accounts"] = accounts
        # Drop every spelling of the key first — a hand-edited config may hold
        # " Kirejen " where the normalized view reads "kirejen", and writing
        # the normalized key beside it would give one character two accounts.
        for stored in [k for k in accounts
                       if isinstance(k, str) and k.strip().lower() == key]:
            accounts.pop(stored, None)
        if want:
            accounts[key] = want
        if slots:
            # The user only regrouped the character: seed an ABSENT new slot
            # from its live tile's rect, else the old slot (copy-only, sizes
            # under uniform OFF), so the next spawn/rekey does not jump to the
            # cascade or an older entry. Before the heal, which then skips it.
            live = None
            rects = getattr(self, "_preview_tile_rects", None) or {}
            tiles = getattr(self, "_preview_tiles", None) or {}
            try:
                for hwnd, client in (getattr(self, "_preview_clients", None)
                                     or {}).items():
                    if getattr(client, "identity", None) == key and \
                            hwnd in tiles and hwnd in rects:
                        live = rects[hwnd]
                        break
                preview_layout.carry_slot_on_rekey(
                    cfg, old_key=old_slot,
                    new_key=self._preview_layout_key(key), live_rect=live,
                    uniform_size=cfg.get("uniform_size", True))
            except Exception:
                log.exception("[preview] account slot carry failed")
        # A label edit moves characters between "acct:<label>" and
        # "account:<id>" slots (clearing an account's only manual label
        # lands them on an empty id slot) with no map revision bump, so fill
        # what opened now; the save below covers it.
        try:
            PreviewWiringMixin._preview_heal_account_slots(self, cfg)
        except Exception:
            log.exception("[preview] account slot heal failed")
        self._save_config()
        return True

    def _preview_layout_key(self, char_key):
        """The key this character's geometry is stored under in
        preview['layouts'] / preview['sizes'].

        THE indirection behind "Keep preview position per account": with
        `account_slots` on, every character carrying an account label shares
        one rect under "acct:<label>", so an alt logging in on a window lands
        exactly where the main was. With the flag off -- the default -- this
        returns `char_key` UNCHANGED, which is what makes the feature
        byte-identical to not existing: same keys read, same keys written.

        With `account_slots_auto` ALSO on, a character FCTool has only observed
        on an account -- never hand-labelled -- shares that account's slot too.
        Manual first (`_preview_account_basis`): the character's own label,
        then a same-account sibling's label, keeps "acct:<label>", so a
        hand-labelled character is byte-identical either way -- manual always
        wins. With no manual label on the account the slot is
        "account:<id>" (`_PREVIEW_ACCOUNT_ID_SLOT_PREFIX`), keyed by the
        ground-truth account id and NOT by the account's display label: that
        label (alias, else the last-active-character hint, else
        "Account <id>") changes between sessions, and keying by it stranded the
        tile on a new empty slot at every change. An absent id slot is filled
        from what is already saved by `_preview_heal_account_slots`.
        Auto off keeps the manual-only answer, byte-identical to before this
        option existed; so does the `account_identity` kill switch (the legacy
        label key). A tile re-routes to its slot on its next spawn/rekey/resize, so
        turning this on mid-session moves an already-drawn observed-only tile
        only when it is next touched -- accepted, not chased.

        Accounted LOGIN screens (identity `login:<id>`, no character of their
        own) bridge to a representative character of the same account before the
        label lookup, so a login shares its account's slot ("acct:<label>" or
        "account:<id>") -- both
        for READS (spawn/rekey position) and drag WRITES. Off (or with no
        representative character known yet, e.g. before the AV-delayed probe
        resolves) the login keeps its `login:<id>` drag namespace, byte-identical
        to login-drag persistence without this bridge.

        EVERY reader and writer of those two blocks asks this first. A site
        that skips it writes where nothing reads (or reads where nothing
        writes), and the symptom is a preview that teleports on the next start
        or refuses to remember a move at all -- the same two-owners-for-one-
        constraint failure shape as the tile-size floor.

        `_preview_tile_rects` is NOT affected: it is the live hwnd-keyed
        registry of where tiles actually are, and two same-account windows are
        two tiles. Monitor pinning, focus hotkeys, captions and per-character
        overrides all stay per-character too -- a slot shares geometry, nothing
        else.

        An unusable key is returned verbatim rather than coerced: callers hand
        the answer straight to layouts.get()/layouts[...], so normalizing here
        would silently relocate an existing entry.

        Both FLAG reads -- `account_slots` and `account_slots_auto`, and only
        the flag reads (plus `account_identity` on the auto path) -- go to the
        RAW block rather than through
        `_preview_cfg()`: that accessor materializes every absent default INTO
        the block, and this method is asked on the per-tick size path
        (`_preview_resolve_size`), where the auto-fit pass owes a
        write-nothing-on-unchanged contract a defaults fill silently breaks. An
        absent key reads as absent, which is exactly this feature's default --
        off -- so the OFF answer costs no write. `account_slots_auto` is read
        only PAST the `account_slots` gate, so an auto=on config can never drag
        the write-nothing OFF path into a fill. The LABEL lookup below is NOT
        raw: `_preview_account_of` (or, on the auto path,
        `_preview_effective_account_of`) reaches `_preview_cfg()` and will fill
        the block. That is deliberate and harmless -- reaching it means
        `account_slots` is already ON, which only happens once the panel has
        written the key, and every caller on the per-tick path is holding a
        `_preview_cfg()` dict of its own by then -- but do not read the
        paragraph above as covering it."""
        block = self.config.get("preview")
        if not (isinstance(block, dict) and block.get("account_slots", False)):
            return char_key                 # off: today's behaviour, exactly
        # Login bridge (design §9.1): an accounted login carries identity
        # `login:<id>` and has no character of its own, so on its own it lands in
        # its `login:<id>` drag namespace and never shares the account's slot.
        # With account_slots on, route it to a REPRESENTATIVE character of the
        # same account (the live logged-in char, else a sidecar member) and reuse
        # THAT character's slot -- so a login lands exactly where its account's
        # main sits, and a login-drag persists to the shared account slot too.
        # `rep` is always a char key (never a `login:`/`acct:` token), so the
        # single re-entry below resolves to `acct:<label>`, `account:<id>` (an
        # auto-only account) or the char's own key if ungrouped, and cannot
        # recurse into this branch again. Guarded on the
        # map (None under the kill switch / a bare unit host) and on a non-int id
        # -> fall through to `login:<id>`, keeping login-drag persistence and the
        # account_slots-off path byte-identical. The map read is the same
        # documented-harmless kind as the label lookup below -- the FLAG gate
        # above stayed RAW, so the per-tick no-write contract is intact.
        # Representative choice: a LIVE char wins; with none live, a member
        # carrying a MANUAL label (sorted-first, found via account_for_char ==
        # id, the same rule as the sibling inheritance) beats the plain
        # sorted-first sidecar member, so the login shares the hand-labelled
        # main's slot rather than an unlabelled alt's auto slot.
        if isinstance(char_key, str) and char_key.startswith("login:"):
            amap = getattr(self, "_account_map", None)
            if amap is not None:
                try:
                    acct_id = int(char_key[len("login:"):])
                except (ValueError, TypeError):
                    acct_id = None
                if acct_id is not None:
                    try:
                        rep = amap.any_char_for_account(acct_id)
                    except Exception:
                        rep = None
                    # No LIVE char on the account: prefer a member carrying a
                    # manual label (sorted-first among those) over the plain
                    # sorted-first sidecar member, so the login lands on the
                    # slot the hand-labelled main uses. Found by the SAME rule
                    # as the unlabelled-sibling inheritance in
                    # `_preview_effective_account_of`: account_for_char(k) == id.
                    try:
                        if not amap.char_for_account(acct_id):
                            labelled = sorted(
                                k for k in self._preview_char_accounts()
                                if amap.account_for_char(k) == acct_id)
                            if labelled:
                                rep = labelled[0]
                    except Exception:
                        pass
                    if rep:
                        return self._preview_layout_key(rep)
            return char_key                 # no representative yet -> login:<id>
        if block.get("account_slots_auto", False):
            # Auto-slot on: an observed-only character (detected on an account
            # but never hand-labelled) routes to that account's slot too. Manual
            # first -- own label, then a same-account sibling's -- so a
            # hand-labelled character is byte-identical to the manual branch
            # below. With no manual label anywhere on the account the slot is
            # keyed by the account ID, not by its display label (which changes
            # between sessions and used to strand the tile each time). Under
            # the account_identity kill switch (raw read, absent = on) the map
            # is never fed, so only the alias+hint corner of account_for_char
            # can answer; that keeps the legacy label key, byte-identical.
            label, acct = PreviewWiringMixin._preview_account_basis(self, char_key)
            if not label and acct is not None:
                if block.get("account_identity", True):
                    return (PreviewWiringMixin._PREVIEW_ACCOUNT_ID_SLOT_PREFIX
                            + str(acct))
                label = self._preview_effective_account_of(char_key)
        else:
            label = self._preview_account_of(char_key)
        if not label:
            return char_key                 # ungrouped stays per-character
        return PreviewWiringMixin._PREVIEW_ACCOUNT_SLOT_PREFIX + label

    def _preview_seed_account_slots(self, cfg):
        """Adopt the existing per-character geometry into the account slots, on
        the OFF->ON flip of `account_slots` and nowhere else.

        Without this the feature LOSES the user's layout the moment they opt in:
        the slot keys do not exist yet, so every labelled window resolves to no
        saved rect and the next FCTool start cascades them all to (10, 10). A
        multiboxer's hand-butted grid, gone for ticking a checkbox. Seeding
        makes the flip a re-interpretation of what is already there rather than
        a reset.

        Per account label, independently for `layouts` and for `sizes`: if the
        slot key is ABSENT, take the entry of the first member (by sorted
        char_key -- `_preview_account_members` is sorted, so two identical
        configs seed identically) that HAS one. Independently, because a
        character can own a saved rect without owning a size override and the
        two blocks must each pick the first member that can actually answer.

        The manual grouping is seeded first; a SECOND (observed) pass then
        adds each unlabelled character that has saved geometry and a
        ground-truth account to the group of the manual label it INHERITS from
        a same-account sibling (`_preview_account_basis`, sorted-first labelled
        sibling), so an unlabelled alt's hand-placed rect can answer for its
        main's "acct:<label>" slot. Because manual groups are seeded first, a
        hand-labelled main's own well-formed entry wins over an alt's for the
        shared slot. Finally `_preview_heal_account_slots` fills the
        "account:<id>" slots of accounts known ONLY by observation -- the key
        the runtime reads for them since 2026-10-24 -- so with identity on,
        this seeder no longer writes "acct:<auto label>" keys. Under the
        `account_identity` kill switch the runtime still reads exactly those
        keys, so there the observed pass groups every unlabelled character by
        `_preview_effective_account_of` and seeds "acct:<label>", as before
        id slots existed. Both observed steps read the ground-truth map only and never write
        preview.char_accounts (manual wins, structurally); they are inert when
        no map is present.

        - An EXISTING slot is never overwritten: the user has already placed
          that account's tile and this is not the moment to move it.
        - The per-character entries are never deleted (house rule: never delete
          saved data) -- they are what the user gets back if they untick, and
          leaving them is why unticking is lossless.
        - `sizes` is only seeded while `uniform_size` is OFF, the sole mode in
          which per-key overrides are read at all. Under uniform_size a seeded
          override would be invisible now and would surprise the user later.

        Copies the stored list rather than aliasing it: a shared list would make
        a later per-character edit silently move the whole account's tile.
        Malformed entries are skipped, not repaired (same rule as
        preview_layout.heal_preview_sizes) -- and skipped means the next member
        gets its turn."""
        prefix = PreviewWiringMixin._PREVIEW_ACCOUNT_SLOT_PREFIX
        blocks = [("layouts", 4)]
        if not cfg.get("uniform_size", True):
            blocks.append(("sizes", 2))
        # (slot key, sorted members) to seed. The MANUAL grouping first — its
        # slots seed from their own hand-labelled members, byte-identical to the
        # pre-overlay behaviour.
        groups = [(prefix + label, self._preview_account_members(label))
                  for label in self._preview_account_labels()]
        # Then unlabelled characters that INHERIT a manual label from a
        # same-account sibling (spec 9.3 read-time overlay): their saved
        # geometry may answer for that label's "acct:" slot, so an alt's
        # hand-placed rect survives opt-in when the labelled main has none.
        # Reads the account map directly and NEVER writes
        # preview.char_accounts -- "manual wins" stays structural (manually-
        # labelled keys are skipped, and an already-seeded slot is never
        # overwritten by the unified loop below). Inert without a map, which
        # is why the manual behaviour above is unchanged for every no-map host.
        # An account with NO manual label anywhere is not handled here: its
        # slot is "account:<id>", filled by the heal at the end -- except
        # under the account_identity kill switch (raw read, absent = on),
        # where the runtime still keys it "acct:<display label>": there the
        # pass groups by `_preview_effective_account_of`, exactly as before
        # id slots existed (the heal is inert then).
        amap = getattr(self, "_account_map", None)
        raw = self.config.get("preview")
        legacy = isinstance(raw, dict) and not raw.get("account_identity", True)
        if amap is not None:
            manual_keys = set(self._preview_char_accounts())
            candidates = set()
            for name, _width in blocks:
                block = cfg.get(name)
                if not isinstance(block, dict):
                    continue
                for k in block:
                    if not isinstance(k, str) or ":" in k:
                        continue            # a namespaced key is no character
                    nk = k.strip().lower()
                    if nk and nk not in manual_keys:
                        candidates.add(nk)  # manual wins; never observed-seeded
            observed: dict = {}
            for nk in candidates:
                try:
                    if legacy:
                        acct = amap.account_for_char(nk)
                        label = (self._preview_effective_account_of(nk)
                                 if acct is not None else "")
                    else:
                        label, acct = PreviewWiringMixin._preview_account_basis(self, nk)
                except Exception:
                    continue
                if label and acct is not None:
                    observed.setdefault(label, []).append(nk)
            for label, members in observed.items():
                groups.append((prefix + label, sorted(members)))
        for slot, members in groups:
            for name, width in blocks:
                block = cfg.get(name)
                if not isinstance(block, dict) or slot in block:
                    continue                # absent block, or already placed
                for member in members:
                    entry = block.get(member)
                    if isinstance(entry, (list, tuple)) and len(entry) >= width:
                        block[slot] = list(entry)
                        break               # first answerable member wins
        # Last, the id-keyed slots of accounts known only by observation.
        # Class-qualified so the bare seeder test hosts need no extra binding;
        # it is inert without a map or with either slot flag off.
        PreviewWiringMixin._preview_heal_account_slots(self, cfg)

    def _preview_heal_account_slots(self, cfg) -> bool:
        """Fill every ABSENT "account:<id>" slot from geometry already saved.

        The id slot (see `_preview_layout_key`) starts empty, and an empty slot
        means the tile cascades into the corner. The pure
        `preview_layout.fill_account_id_slots` adopts what the user already
        has, for every live / sidecar / saved character whose slot key is an
        id slot (sources in `account_slot_source` order; a manual group's label
        slot is never one). It never overwrites a slot, deletes a key or
        aliases an entry, and fills `sizes` only while `uniform_size` is OFF.

        Lazy and data-driven, so it also completes the v5.4.0 default-slots
        migration for configs it missed (a v5.2 config has no account map at
        boot; the map learns the accounts on the first tick). Called at boot,
        from the tick via `_preview_maybe_heal_account_slots` (only when the
        map's `revision` moves), at the end of `_preview_seed_account_slots`,
        and after a manual-label (`_preview_set_char_account`) or
        account-alias (cycle-groups dialog OK) write, neither of which moves
        the revision.

        Returns True iff anything was written; the caller saves. Inert --
        returns False and writes nothing -- without a map, with
        `account_slots` or `account_slots_auto` off (raw flag reads, the
        `_preview_layout_key` discipline), or when no `account:` key comes
        back."""
        raw = self.config.get("preview")
        if not (isinstance(raw, dict) and raw.get("account_slots", False)
                and raw.get("account_slots_auto", False)):
            return False
        amap = getattr(self, "_account_map", None)
        layout_key = getattr(self, "_preview_layout_key", None)
        if amap is None or not callable(layout_key) or not isinstance(cfg, dict):
            return False
        try:
            live = list(amap.live_chars())
            known = list(amap.known_chars())
        except Exception:
            return False
        try:
            manual = list(self._preview_char_accounts().values())
        except Exception:
            manual = []
        # The grouping and the fill live in the pure preview_layout function
        # (live characters first, never overwrite); this keeps the guards.
        # Lambdas, so a map missing either method fails per account (skipped)
        # rather than here.
        written = preview_layout.fill_account_id_slots(
            cfg, uniform_size=cfg.get("uniform_size", True),
            live_chars=live, known_chars=known, layout_key=layout_key,
            label_for_account=lambda a: amap.label_for_account(a),
            chars_for_account=lambda a: amap.chars_for_account(a),
            manual_labels=manual,
            id_prefix=PreviewWiringMixin._PREVIEW_ACCOUNT_ID_SLOT_PREFIX,
            label_prefix=PreviewWiringMixin._PREVIEW_ACCOUNT_SLOT_PREFIX)
        for name, slot, source in written:
            # %a: a source label may be a user alias with any glyph, and the
            # console handler is cp1252 (map/facts.md).
            log.info("[preview] %s slot %s seeded from %a", name, slot, source)
        return bool(written)

    def _preview_maybe_heal_account_slots(self, cfg, account_map):
        """Run the slot heal iff `account_map.revision` moved since the last run,
        and save config only if it wrote something. The tick calls this on
        every pass, so steady state costs one compare and writes nothing (the
        write-nothing-on-unchanged contract); __init__ calls it once at boot.
        A map without `revision` (the duck-typed test fakes) never heals. The
        revision is recorded BEFORE the heal, so a raising heal is not retried
        on every tick -- it waits for the next real change."""
        rev = getattr(account_map, "revision", None)
        if rev is None or rev == getattr(self, "_preview_account_heal_rev", None):
            return
        self._preview_account_heal_rev = rev
        try:
            if self._preview_heal_account_slots(cfg):
                self._save_config()
        except Exception:
            log.exception("[preview] account slot heal failed")

    def _preview_migrate_fit_height_default(self):
        """One-time migration (owner refinement, 2026-09-13, renamed from the
        first cut's `_preview_pin_fit_height_for_existing`): the `fit_height`
        default flip (False -> True, see `_PREVIEW_DEFAULTS`) must reach only
        users who are NOT running native previews TODAY — someone with native
        tiles already up keeps their exact current behavior; everyone else
        (off/eveo_labels users, and fresh installs) gets the new default the
        first time it matters to them.

        FIRST-CUT BUG this replaced: an absence-check ("pin False only if the
        key was never saved") looks right but isn't, because `_preview_cfg()`
        has materialized AND persisted every `_PREVIEW_DEFAULTS` key —
        including the OLD `fit_height: False` — into every saved config since
        v5.0.0. So an existing off/eveo_labels user's config already carries
        an explicit `"fit_height": false` that THEY never chose; an
        absence-check would leave it alone forever, and the day they finally
        turn native previews on they would silently get black bars, exactly
        the outcome the owner ON-by-default decision meant for them to avoid.
        A stored value is therefore not enough signal by itself — MODE is
        what actually distinguishes "a real choice with a tile on screen"
        from "the old default riding along for years unread."

        Reads the RAW `config["preview"]` dict WITHOUT going through
        `_preview_cfg()` — that call would materialize+persist the new
        default before this method could tell whether a native user's
        current value was a real choice or the old default's echo. Must
        therefore run BEFORE the FIRST `_preview_cfg()` call anywhere in
        `__init__` (see the call site's comment for exactly which call that
        is).

        Gated on the `fit_height_migrated` marker — the same shape as
        `account_slots_migrated` on `_preview_migrate_default_slots` below,
        deliberately NOT in `_PREVIEW_DEFAULTS` (a default would materialize
        it into every config and the gate, which fires on its ABSENCE, would
        never run) — so it runs EXACTLY ONCE per config, and a later
        deliberate untick (or re-tick) is never re-migrated.

        Decision table, run once:
          - No `preview` block at all (fresh install): untouched, no marker
            written — nothing to protect yet, and `_preview_cfg()` fills the
            new True default the first time anything reads the block.
          - `mode == "native"`: a tile already has a height on screen to
            disturb, so today's effective value is preserved EXACTLY —
            explicit True or False is left alone; an absent key is pinned to
            False (the old default's value, i.e. what the user has actually
            been living with).
          - Anything else (`off`, `eveo_labels`, or a block with no `mode`):
            no tile exists to disturb, so any stored value here — including
            an explicit `false` — is the OLD default's echo, never a real
            choice; this migration WRITES True outright, adopting the new
            default for them.
        Accepted edge (documented, not fixed): a user who deliberately
        unticked Fit height while in native mode and then switched to
        off/eveo_labels BEFORE upgrading to this build gets True once here
        (indistinguishable from the old-default-echo case) and can untick it
        again — a one-time, reversible nit, not a silent resize of a live
        tile."""
        pcfg = self.config.get("preview")
        if not isinstance(pcfg, dict):
            return
        if pcfg.get("fit_height_migrated"):
            return
        if pcfg.get("mode") == "native":
            if "fit_height" not in pcfg:
                pcfg["fit_height"] = False
        else:
            pcfg["fit_height"] = True
        pcfg["fit_height_migrated"] = True
        self._save_config()

    def _preview_migrate_default_slots(self):
        """One-time migration flipping `account_slots` / `account_slots_auto`
        from their old OFF default to the new ON default (owner request
        2026-08-25) WITHOUT moving a hand-placed grid.

        A config that predated the ON default has `False` stored for both keys
        (the per-tick layout-key read falls back to a hardcoded False, so a
        stored False is what an upgrading user actually has). This switches them
        on with the CURRENT layout preserved -- the existing per-character
        geometry is adopted into the account slots by `_preview_seed_account_slots`
        -- so the only visible change is that character-select / login tiles now
        land on their account's slot; the grid itself does not shift.

        Gated on the `account_slots_migrated` marker so it runs EXACTLY ONCE:
        after it, a later deliberate untick is never re-flipped (the marker is a
        migration artifact, deliberately NOT in `_PREVIEW_DEFAULTS` -- it is set
        only here and preserved as an unknown-but-kept key). Seeding is called
        unconditionally because `_preview_seed_account_slots` only fills ABSENT
        slot keys: a fresh config has no members to seed and an already-on
        config's slots are all present, so both are no-ops; only an existing OFF
        config with saved geometry actually adopts anything. Mirrors
        `_migrate_fittings_config`: idempotent, and saves once.

        Known gap, closed elsewhere: this runs at boot, when the account map
        holds only the sidecar. A config upgraded straight from a build older
        than the sidecar (v5.2) has none, so the observed-only accounts cannot
        be seeded here -- and the marker makes this final. Their slots
        ("account:<id>") are filled later by `_preview_heal_account_slots`,
        which runs at boot right after this and again on the tick whenever the
        map learns something (`_preview_maybe_heal_account_slots`)."""
        cfg = self._preview_cfg()
        if cfg.get("account_slots_migrated"):
            return
        cfg["account_slots"] = True
        cfg["account_slots_auto"] = True
        cfg["account_slots_migrated"] = True
        self._preview_seed_account_slots(cfg)
        self._save_config()

    def _preview_note_hwnd_account(self, client):
        """Remember which account owns this window, for as long as FCPreview
        runs. Called from both tile paths that learn a character's identity:
        `_preview_rekey_tile` (the login->character transition, the multibox
        relog) and `_preview_spawn_tile` (FCTool started with the clients
        already logged in -- the COMMON case, which never sees a rekey at all).

        Only a REAL, labelled character teaches us anything: a login window's
        key is "" and an ungrouped character has no slot to hold. Never
        forgets on its own -- that is _preview_retire_tile's and the
        teardown's job -- because forgetting is exactly what must NOT happen
        when the pilot logs out to character select.

        getattr-guarded on the map itself: the bare unit hosts build their own
        controller state, and a missing dict must not raise into the tick."""
        seen = getattr(self, "_preview_hwnd_account", None)
        if seen is None:
            return
        key = getattr(client, "key", "")
        if not key:
            return
        label = self._preview_account_of(key)
        if label:
            seen[client.hwnd] = label

    def _preview_pin_apply_all(self):
        """Apply-now: a fresh sweep moves every live charactered client whose char
        resolves to a present monitor. Skips login windows. Works with native
        preview mode off (own enumeration). Returns the count moved."""
        cfg = self._preview_cfg()
        assigns = cfg.get("monitor_assignments", {})
        default = cfg.get("monitor_pin_default", "")
        try:
            clients = self._preview_find_clients()
        except Exception:
            log.exception("[monitor-pin] apply sweep failed")
            return 0
        win32 = getattr(self, "_preview_monitor_win32", None)
        monitors = _preview_pin_monitors(
            win32, getattr(self, "_preview_thumb_backend", None))
        moved = 0
        for c in clients:
            if c.is_login or not c.key:
                continue
            device = monitor_pin.resolve_assignment(c.key, assigns, default)
            if not device:
                continue
            if self._preview_pin_move_client(c, monitors, device):
                moved += 1
        if not moved and not monitors:
            # FAIL VISIBLE: "Apply now" moved nobody because the enumeration
            # DEFERRED, not because nothing was assigned. Windows has no
            # wrapper and so no reason — this line is Wine-only.
            reason = getattr(win32, "last_reason", None)
            if reason:
                log.info("[monitor-pin] apply moved nothing: %s", reason)
        return moved

    def _preview_monitor_pin_chars(self):
        """Chars to show rows for: live client chars ∪ already-assigned chars,
        sorted. Anchored to characters you actually run or have already pinned,
        not the whole ESI roster."""
        cfg = self._preview_cfg()
        chars = {str(k).strip().lower()
                 for k in (cfg.get("monitor_assignments", {}) or {})}
        for c in self._preview_clients.values():
            if not c.is_login and c.key:
                chars.add(c.key)
        return sorted(chars)

    def _open_preview_monitor_pin_dialog(self, _test_no_wait=False):
        """Monitor-pinning modal: global default + per-character monitor pickers +
        Apply. The row/combobox assembly lives in
        monitor_pin.build_settings_section (containment); this shell gathers
        state, wires the persist/move callbacks, and owns the Toplevel. Returns
        the Toplevel (tests pass _test_no_wait=True to skip wait_window).

        The enumeration goes through `_preview_pin_monitors` — the SAME call
        the pin obeys — so the dialog can never offer a monitor the pin would
        refuse to use. Under Wine that can come back empty with a reason, and
        an empty picker with no explanation reads as "FCTool sees no
        monitors"; the reason is rendered instead."""
        win32 = getattr(self, "_preview_monitor_win32", None)
        monitors = _preview_pin_monitors(
            win32, getattr(self, "_preview_thumb_backend", None))
        pin_deferred = bool(not monitors and getattr(win32, "last_reason",
                                                     None))
        cfg = self._preview_cfg()
        assigns = dict(cfg.get("monitor_assignments", {}) or {})
        default = cfg.get("monitor_pin_default", "")
        chars = self._preview_monitor_pin_chars()

        win = tk.Toplevel(self.root)
        win.title("Monitor pinning")
        make_modal(win, self.root, base_bg=BG_DARK)
        # AY11/PREV-5: pack Close at the very bottom BEFORE build_settings_section.
        btns = tk.Frame(win, bg=BG_PANEL)
        btns.pack(side=tk.BOTTOM, fill=tk.X, pady=8)
        ttk.Button(btns, text="Close", style="Dark.TButton",
                   command=win.destroy).pack(side=tk.LEFT, padx=8)
        self._preview_monitor_pin_section = monitor_pin.build_settings_section(
            win, monitors=monitors, assignments=assigns, default_device=default,
            chars=chars, on_default_change=self._preview_pin_set_default,
            on_char_change=self._preview_pin_set_char,
            on_apply=self._preview_pin_apply_all)

        if pin_deferred:
            # ASCII (cp1252 trap) and one line: the picker is empty because
            # the Linux layout has not arrived, not because the desktop has no
            # monitors. Reopening the dialog re-enumerates.
            self._preview_pin_notice = tk.Label(
                win, text=PIN_LAYOUT_NOT_READY, bg=BG_PANEL, fg=FG_DIM,
                font=("Consolas", 9), justify=tk.LEFT, wraplength=460)
            self._preview_pin_notice.pack(anchor="w", padx=10, pady=(0, 4))

        if not _test_no_wait:
            self.root.wait_window(win)
        return win
