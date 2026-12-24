"""FCToolPilot - Lightweight Fleet Member Client for FCToolHub.

Preserves:
- FCPreview (native DWM/X11 thumbnails, hotkeys, damage flash, EWAR icons)
- Role Tracking & Command-Burst Links Coverage (plus X-up counter)
- Optional Intelligence tab (default OFF; reuses local PP-OCRv6 overview_scan,
  intel_episodes, intel_paste, cyno_check + 1-click & auto Send to FC)
- Optional Navigation/Map tab (default OFF; strictly lazy-loaded so pygame is
  never imported when OFF)
- Optional EVE login in the top bar (identity-only, multi-character, zero ESI
  needed for previews, telemetry, or local OCR scout captures)
- Pilot Fleet Command Line (xup, range, help, fcmap, intel — excludes FC-only
  refit and form)
- Unidirectional Hub Beacon (POST /v1/ingest, silent while idle, adaptive
  cadence, automatic multi-line MOTD MC... code detection, manual code fallback,
  and live Outbound Data Inspector)
"""
from __future__ import annotations

import os
import re
import sys

# S28: set Pilot instance scope and log filename BEFORE importing app_log/app_path/single_instance.
if __name__ == "__main__":
    os.environ.setdefault("FCTOOL_INSTANCE_SCOPE", "pilot")
    os.environ.setdefault("FCTOOL_LOG_FILE", "pilot.log")

import json
import logging
import queue
import threading
import time
import tkinter as tk
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from tkinter import filedialog, ttk
from typing import Any

# Match FCTool's GIL switch interval before heavy imports.
sys.setswitchinterval(0.0005)

import app_io
import app_log
import app_path
import beacon_client
import burst_ui
import charge_tracker
import chat_monitor
import command_bursts
import eve_paths
import fcmap_command
import gamelog_monitor
import help_command
import hub_protocol
import intel_episodes as ie
import motd_autolink
import overview_scan_wiring
import range_check
import role_presets
import settings_fleet_cmdline
import single_instance
import telemetry_collector
import xup_counter
from ui_helpers import attach_tooltip
from ui_theme import (
    BG_DARK,
    BG_ENTRY,
    BG_PANEL,
    BORDER_COLOR,
    FG_ACCENT,
    FG_DIM,
    FG_GREEN,
    FG_ORANGE,
    FG_RED,
    FG_TEXT,
    FG_WHITE,
    FG_YELLOW,
)

PILOT_VERSION = "0.1.0"
PILOT_CONFIG_NAME = "pilot_config.json"
PILOT_EPISODES_NAME = "pilot_intel_episodes.json"
PILOT_CMD_STATE_NAME = "pilot_chat_state_cmd.json"
PILOT_BEACON_TOKENS_NAME = "pilot_beacon_tokens.json"
PILOT_EVE_SSO_NAME = "pilot_eve_sso.json"
_FLEET_LOG_MAX_IDLE_S = 2 * 3600
_OLD_LOG_AGE_S = 12.0 * 3600.0
_REFUSED_CODE_TTL_S = 600.0

log = logging.getLogger(__name__)

# Pilot-only Fleet Command Line categories (explicitly excludes FC-only refit & form).
PILOT_CMD_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("xup", "X-up"),
    ("help", "Help"),
    ("fcmap", "Map"),
    ("intel", "Intel"),
)


_LOCAL_SYSTEM_RE = re.compile(
    r"Channel changed to Local\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)


def _detect_pilot_system(logs_path: str, pilot_name: str | None) -> str:
    """Read the tail of ``pilot_name``'s newest Local chatlog for their system.

    Pure log read (no ESI, no memory/screen inspection). Returns ``""`` on any
    missing file or unreadable log.
    """
    if not logs_path or not os.path.isdir(logs_path):
        return ""
    target = (pilot_name or "").strip() or None
    try:
        fp = chat_monitor.find_current_session_file(
            logs_path,
            "Local",
            target,
            exact_channel="Local",
            require_listener=bool(target),
        )
    except Exception:
        return ""
    if not fp or not os.path.isfile(fp):
        return ""
    try:
        size = os.path.getsize(fp)
        with open(fp, "rb") as fh:
            for max_tail in (32_768, 262_144):
                read_len = min(size, max_tail)
                offset = max(0, size - read_len)
                if offset > 0:
                    # Keep UTF-16LE code units aligned on a 2-byte boundary.
                    offset &= ~1
                fh.seek(offset)
                raw = fh.read()
                enc = "utf-16" if offset == 0 else "utf-16-le"
                try:
                    text = raw.decode(enc, errors="ignore")
                except Exception:
                    text = raw.decode("utf-8", errors="ignore")
                for line in reversed(text.splitlines()):
                    m = _LOCAL_SYSTEM_RE.search(line)
                    if m:
                        return m.group(1).strip()
                if offset == 0:
                    break
    except Exception:
        return ""
    return ""


def _fleet_log_is_active(filepath: str, max_idle_s: float = _FLEET_LOG_MAX_IDLE_S) -> bool:
    """Return True if ``filepath`` exists and was written within ``max_idle_s`` (R8)."""
    if not filepath:
        return False
    try:
        mtime = os.path.getmtime(filepath)
    except OSError:
        return False
    return (time.time() - mtime) <= max_idle_s


def _make_pilot_eve_identity_auth(esi_cfg: dict[str, Any], token_path: str):
    """Lazily construct an identity-only PKCE EVE SSO helper (Owner Decision #4)."""
    import secrets
    import webbrowser
    from http.server import HTTPServer
    from urllib.parse import urlencode

    import dpapi_helper
    import esi_auth

    class _PilotEveIdentityAuth(esi_auth.ESIAuth):
        """PKCE EVE SSO login with EMPTY scope (identity verification only)."""

        @property
        def is_authenticated(self) -> bool:
            if self._refresh_token:
                return True
            if self._access_token and self._expires_at is not None:
                return datetime.now(timezone.utc) < self._expires_at
            return False

        def _migrate_to_per_character_path(self):
            # Keep strictly in pilot_eve_sso.json; never touch FCTool's esi_tokens_*.json.
            return

        def logout(self):
            """Clear in-memory credentials without deleting the shared multi-account SSO file."""
            with getattr(self, "_refresh_lock", threading.Lock()):
                self._access_token = None
                self._refresh_token = None
                self._expires_at = None
                self._character_id = None
                self._character_name = None
                self._code_verifier = None
                if hasattr(self, "_clear_refresh_backoff"):
                    self._clear_refresh_backoff()

        def _exchange_code(self, code: str) -> bool:
            """Exchange PKCE auth code; accept missing refresh_token for empty scope (S18)."""
            headers = {"Content-Type": "application/x-www-form-urlencoded"}
            data = {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.client_id,
                "code_verifier": self._code_verifier or "",
            }
            try:
                resp = self._session.post(
                    esi_auth.SSO_TOKEN_URL,
                    headers=headers,
                    data=data,
                    timeout=15,
                )
                if not resp.ok:
                    log.warning("[pilot] EVE login exchange failed: HTTP %d", resp.status_code)
                    return False
                body = resp.json()
                access_tok = body.get("access_token")
                if not access_tok or not isinstance(access_tok, str):
                    log.warning("[pilot] EVE login response missing access credential")
                    return False
                self._access_token = access_tok
                rt = body.get("refresh_token")
                self._refresh_token = rt if isinstance(rt, str) and rt else None
                self._expires_at = datetime.now(timezone.utc) + timedelta(
                    seconds=int(body.get("expires_in", 1199) or 1199)
                )
                self._clear_refresh_backoff()
                self._code_verifier = None
                self._decode_character_info()
                return True
            except Exception as exc:
                log.warning("[pilot] EVE login exchange error: %s", type(exc).__name__)
                return False

        def _save_tokens(self):
            """Encrypt EVE login credentials at rest via DPAPI (S29)."""
            data = {
                "refresh_token": dpapi_helper.protect_secret(self._refresh_token) if self._refresh_token else None,
                "access_token": dpapi_helper.protect_secret(self._access_token) if self._access_token else None,
                "expires_at": self._expires_at.isoformat() if self._expires_at is not None else None,
                "character_id": self._character_id,
                "character_name": self._character_name,
            }
            parent = os.path.dirname(self.token_file)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            app_io.atomic_write_json(self.token_file, data, indent=2)

        def _load_tokens(self):
            """Load DPAPI-encrypted EVE credentials (migrating legacy plaintext) (S29)."""
            if not os.path.exists(self.token_file):
                return
            try:
                with open(self.token_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    return
                raw_rt = data.get("refresh_token")
                raw_at = data.get("access_token")
                needs_resave = False
                decrypt_failed = False
                if isinstance(raw_rt, str) and raw_rt:
                    if not raw_rt.startswith("dpapi:"):
                        needs_resave = True
                    dec_rt, ok_rt = dpapi_helper.unprotect_secret_checked(raw_rt)
                    if not ok_rt:
                        decrypt_failed = True
                        log.warning("[pilot] could not decrypt saved EVE login credential; leaving file unchanged")
                    self._refresh_token = dec_rt or None
                else:
                    self._refresh_token = None
                if isinstance(raw_at, str) and raw_at:
                    if not raw_at.startswith("dpapi:"):
                        needs_resave = True
                    dec_at, ok_at = dpapi_helper.unprotect_secret_checked(raw_at)
                    if not ok_at:
                        decrypt_failed = True
                        log.warning("[pilot] could not decrypt saved EVE login credential; leaving file unchanged")
                    self._access_token = dec_at or None
                else:
                    self._access_token = None
                raw_exp = data.get("expires_at")
                if isinstance(raw_exp, str) and raw_exp:
                    try:
                        dt = datetime.fromisoformat(raw_exp)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        self._expires_at = dt
                    except ValueError:
                        self._expires_at = None
                else:
                    self._expires_at = None
                self._character_id = data.get("character_id")
                self._character_name = data.get("character_name")

                if needs_resave and not decrypt_failed and (self._refresh_token or self._access_token):
                    self._save_tokens()

                if self._refresh_token:
                    if self._do_refresh():
                        self._decode_character_info()
                        log.info("[pilot] restored EVE login session")
                elif self._access_token and self._expires_at and datetime.now(timezone.utc) < self._expires_at:
                    if not self._character_name:
                        self._decode_character_info()
            except Exception as exc:
                log.warning("[pilot] failed to load saved EVE login: %s", type(exc).__name__)

        def _login_flow_inner(self, on_complete=None):
            state = secrets.token_urlsafe(32)
            self._code_verifier = self._generate_code_verifier()
            code_challenge = self._code_challenge_for(self._code_verifier)

            esi_auth._CallbackHandler.auth_code = None
            esi_auth._CallbackHandler.auth_state = None
            esi_auth._CallbackHandler.error = None

            try:
                server = HTTPServer(("127.0.0.1", self.callback_port), esi_auth._CallbackHandler)
            except OSError:
                if on_complete:
                    on_complete(False, f"Port {self.callback_port} is already in use.")
                return

            params = {
                "response_type": "code",
                "redirect_uri": self.callback_url,
                "client_id": self.client_id,
                "scope": "",
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
            webbrowser.open(f"{esi_auth.SSO_AUTH_URL}?{urlencode(params)}")

            server.timeout = 120
            server.handle_request()
            server.server_close()

            if esi_auth._CallbackHandler.error:
                if on_complete:
                    on_complete(False, f"EVE login failed: {esi_auth._CallbackHandler.error}")
                return
            if not esi_auth._CallbackHandler.auth_code:
                if on_complete:
                    on_complete(False, "Timed out waiting for EVE login.")
                return
            if esi_auth._CallbackHandler.auth_state != state:
                if on_complete:
                    on_complete(False, "Login check failed. Please try again.")
                return

            success = self._exchange_code(esi_auth._CallbackHandler.auth_code)
            if success:
                self._save_tokens()
            if on_complete:
                on_complete(
                    success,
                    self._character_name if success else "Could not complete EVE login.",
                )

    return _PilotEveIdentityAuth(
        client_id=str(esi_cfg.get("client_id") or "5373b3f588614a7eae20f409c5adbdc4"),
        client_secret="",
        callback_url=str(esi_cfg.get("callback_url") or "http://localhost:8834/callback"),
        token_file=token_path,
    )


def _is_real_fleet_motd(motd: Any) -> bool:
    """Accept only authentic Fleet channel MOTDs with a fleet_ channel ID (P8)."""
    channel = str(getattr(motd, "channel", "") or "").strip()
    if channel != "Fleet":
        return False
    channel_id = str(getattr(motd, "channel_id", "") or "").strip()
    if not channel_id or not channel_id.startswith("fleet_"):
        return False
    return True


def pilot_optional_modules_default() -> dict[str, bool]:
    """Default optional tab states (all OFF by default for fast light boot)."""
    return {
        "intel": False,
        "map": False,
        "characters": False,
    }


def default_pilot_config() -> dict[str, Any]:
    """Fresh default config for FCToolPilot (zero ESI required)."""
    return {
        "eve_logs_path": "",
        "gamelogs_path": "",
        "tracked_character": "",
        "poll_interval_seconds": 1.0,
        "xup": {
            "trigger_word": "x",
            "fire_word": "FIRE",
            "threshold": 30,
            "channel_name": "Fleet",
            "case_sensitive": False,
        },
        "range_check": dict(range_check.DEFAULTS),
        "help_command": dict(help_command.DEFAULTS),
        "fcmap_command": dict(fcmap_command.DEFAULTS),
        "optional_modules": pilot_optional_modules_default(),
        "hub": {
            "enabled": True,
            "url": "",
            "motd_prefix": hub_protocol.DEFAULT_MOTD_PREFIX,
            "auto_link_motd": True,
            "auto_send_episodes": False,
            "send_combat": True,
            "send_ewar": True,
            "send_events": True,
        },
        "preview": {
            "enabled": False,
            "tile_w": 320,
            "tile_body_h": 180,
            "opacity": 0.92,
            "damage_flash": True,
            "ewar_icons": True,
        },
        "overview_scan": {
            "region": None,
            "hotkey": "",
            "hide_friendly": True,
            "resolve_esi": False,  # Zero ESI by default on pilot client
            "intel_command": True,
            "intel_keyword": "intel",
            "episodes_include_friendly": False,
            "save_captures": False,
        },
        "esi": {
            "client_id": "5373b3f588614a7eae20f409c5adbdc4",
            "client_secret": "",
            "callback_url": "http://localhost:8834/callback",
        },
    }


def _merge_defaults(base: dict[str, Any], loaded: dict[str, Any]) -> dict[str, Any]:
    out = deepcopy(base)
    for k, v in (loaded or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_defaults(out[k], v)
        else:
            out[k] = v
    return out


class FCToolPilotGUI(overview_scan_wiring.OverviewScanMixin):
    """Lightweight standalone Tk client for fleet members and scouts."""

    def __init__(self, *, start_monitors: bool = True, config_path: str | None = None) -> None:
        self._config_path = config_path or os.path.join(app_path.app_dir(), PILOT_CONFIG_NAME)
        self.config: dict[str, Any] = self._load_config()
        self._config_lock = threading.Lock()
        self._ui_q: queue.Queue = queue.Queue()
        self._running = True

        # Optional identity login state (always accessible from top bar, multi-character)
        self.esi_auth = None
        self._eve_identity_auth = None
        self._eve_identity_accounts: dict[str, Any] = {}
        self._eve_sso_unreadable_entries: dict[str, dict[str, Any]] = {}
        self._eve_auth_lock = threading.Lock()
        self._eve_store_lock = threading.Lock()
        self._eve_sso_path = os.path.join(app_path.app_dir(), PILOT_EVE_SSO_NAME)
        self._eve_login_status_text: str = ""
        self._eve_login_status_color: str = FG_DIM
        self.esi_accounts: list = []
        self._standings_cache = None
        self.type_catalog = None

        # Role / links / xup trackers
        self._xup_counter = xup_counter.XUpCounter(
            trigger_word=self.config["xup"].get("trigger_word", "x"),
            fire_word=self.config["xup"].get("fire_word", "FIRE"),
            threshold=int(self.config["xup"].get("threshold", 30) or 30),
            case_sensitive=bool(self.config["xup"].get("case_sensitive", False)),
            on_update=lambda st: self._post_ui(self._refresh_xup_ui, st),
        )
        self._charge_tracker = charge_tracker.ChargeTracker()
        self._role_slots: list[dict[str, Any]] = []

        # Telemetry & MOTD auto-link (default inactive until linked & valid pilot set - P3/P4)
        hub_cfg = self.config.get("hub", {})
        self.collector = telemetry_collector.TelemetryCollector(
            active=False,
            pilot_filter=str(self.config.get("tracked_character") or ""),
            send_combat=bool(hub_cfg.get("send_combat", True)),
            send_ewar=bool(hub_cfg.get("send_ewar", True)),
            send_events=bool(hub_cfg.get("send_events", True)),
        )
        self.motd_linker = motd_autolink.MotdAutoLinker(
            prefix=str(hub_cfg.get("motd_prefix") or "MC"),
            auto_enabled=bool(hub_cfg.get("auto_link_motd", True)),
        )
        self.beacon = beacon_client.BeaconClient(
            self.collector,
            client_ver=f"pilot-{PILOT_VERSION}",
            on_status=lambda st: self._post_ui(self._apply_beacon_status, st),
            on_room_closed=lambda code: self._post_ui(self._on_beacon_room_closed, code),
            on_invalid_code=lambda code: self._post_ui(self._on_beacon_invalid_code, code),
            token_store_path=os.path.join(app_path.app_dir(), PILOT_BEACON_TOKENS_NAME),
        )
        self.beacon.set_eve_jwt_provider(self._get_eve_sso_jwt)
        self.beacon.configure(
            hub_url=str(hub_cfg.get("url") or ""),
            pilot_name=str(self.config.get("tracked_character") or ""),
            enabled=bool(hub_cfg.get("enabled", True)),
        )

        # Monitors
        self.chat_monitor: chat_monitor.ChatMonitor | None = None
        self.gamelog_monitor: gamelog_monitor.GamelogMonitor | None = None
        self._chat_stop: threading.Event | None = None
        self._chat_thread: threading.Thread | None = None
        self._linked_fleet_file: str = ""
        self._current_fleet_channel_id: str = ""
        self._preview_ctrl = None
        self._inspector_win = None
        self._map_tab_obj = None
        self._current_system_name = ""
        self._role_seen_keys: dict[tuple[str, str], str] = {}
        self._monitors_started = False
        self._monitor_gen = 0
        self._stopping_threads: list[threading.Thread] = []
        self._closed_motd_codes: set[str] = set()
        self._refused_motd_codes: OrderedDict[str, float] = OrderedDict()
        self._last_linked_from_old_log: bool = False
        self._last_scout_delivered_seq: int = 0
        self._last_scout_dropped_seq: int = 0
        self._last_scout_expired_count: int = 0
        self._cyno_is_up: bool = False
        self._cyno_reset_after: str | None = None

        # Overview scan mixin init (reuses v7.9.0 local PP-OCRv6 pipeline)
        self._ovscan_init()

        # Root window
        self.root = tk.Tk()
        app_log.install_tk_exception_hook(self.root)
        self.root.title(f"FCToolPilot v{PILOT_VERSION}")
        self.root.geometry("980x700")
        self.root.minsize(780, 560)
        self.root.configure(bg=BG_DARK)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._configure_ttk_style()

        self._tooltip = None
        self._burst_icons, self._burst_icons_small = burst_ui.load_burst_icons(master=self.root)
        self._links_coverage_tips: dict[str, str] = {}
        self._links_row_tips: dict[str, list[str]] = {}

        self._build_header()
        self._build_notebook()
        self._sync_optional_tabs()

        self._drain_after = self.root.after(50, self._drain_ui_q)
        self._clock_after = self.root.after(1000, self._tick_ui)

        if os.path.exists(self._eve_sso_path):
            threading.Thread(
                target=self._init_eve_sso_async,
                daemon=True,
                name="pilot-eve-sso-init",
            ).start()

        if start_monitors:
            self._monitors_started = True
            self.beacon.start()
            self._start_monitors()
            # P16: start Intel command tail / hotkey ONLY when Intel tab is ON.
            if self.config.get("optional_modules", {}).get("intel", False):
                self._ovscan_start()

    # -- config & UI dispatch -----------------------------------------------

    def _load_config(self) -> dict[str, Any]:
        base = default_pilot_config()
        try:
            with open(self._config_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                return _merge_defaults(base, loaded)
        except (OSError, ValueError):
            pass
        # Auto-detect EVE Chatlogs path on first run (no ESI needed).
        try:
            detected = eve_paths.resolve_eve_logs_path("")
            if detected:
                base["eve_logs_path"] = detected
        except Exception:
            pass
        return base

    def _save_config(self) -> None:
        with self._config_lock:
            try:
                app_io.atomic_write_json(self._config_path, self.config, indent=2)
            except Exception:
                log.warning("[pilot] failed to save config", exc_info=True)

    def _post_ui(self, fn, *args, **kwargs) -> None:
        self._ui_q.put((fn, args, kwargs))

    def _drain_ui_q(self) -> None:
        if not self._running:
            return
        for _ in range(100):
            try:
                fn, args, kwargs = self._ui_q.get_nowait()
            except queue.Empty:
                break
            try:
                fn(*args, **kwargs)
            except Exception:
                log.warning("[pilot] ui callback failed", exc_info=True)
        if self._running:
            self._drain_after = self.root.after(50, self._drain_ui_q)

    def _tick_ui(self) -> None:
        if not self._running:
            return
        try:
            now_utc = time.strftime("EVE %H:%M:%S", time.gmtime())
            self._lbl_clock.configure(text=now_utc)
            self._apply_beacon_status(self.beacon.status_snapshot())
            self._refresh_eve_login_button()
        except Exception:
            pass
        if self._running:
            self._clock_after = self.root.after(1000, self._tick_ui)

    def _configure_ttk_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TNotebook", background=BG_DARK, borderwidth=0)
        style.configure("TNotebook.Tab", background=BG_PANEL, foreground=FG_TEXT, padding=(10, 4))
        style.map("TNotebook.Tab", background=[("selected", BG_ENTRY)],
                  foreground=[("selected", FG_ACCENT)])
        style.configure("Dark.TButton", background=BG_ENTRY, foreground=FG_TEXT, padding=(8, 3))
        style.configure("Dark.Treeview", background=BG_ENTRY, foreground=FG_TEXT,
                        fieldbackground=BG_ENTRY, rowheight=22)
        style.configure("Dark.Treeview.Heading", background=BG_PANEL, foreground=FG_ACCENT)

    # -- OverviewScanMixin / IntelFlowMixin host hooks (P7, P14) ------------

    def _intelflow_init(self):
        super()._intelflow_init()
        self._intelflow_store = ie.EpisodeStore(
            os.path.join(app_path.app_dir(), PILOT_EPISODES_NAME)
        )

    def _intelcmd_loop(self, stop: threading.Event):
        """Pilot-scoped command tail using pilot_chat_state_cmd.json (P14)."""
        built_for = None
        while not stop.is_set():
            try:
                logs = self.config.get("eve_logs_path", "") or ""
                if not self._intelcmd_keyword() or not logs or not os.path.isdir(logs):
                    self._intelcmd_monitor, built_for = None, None
                elif built_for != logs:
                    mon = chat_monitor.ChatMonitor(
                        logs_path=logs,
                        poll_interval=1.0,
                        listener_filter=None,
                        state_path=os.path.join(app_path.app_dir(), PILOT_CMD_STATE_NAME),
                        pin_max_idle_s=12 * 3600,
                    )
                    mon.on_message(self._intelcmd_observe)
                    self._intelcmd_monitor, built_for = mon, logs
                mon = self._intelcmd_monitor
                if mon is not None:
                    mon.poll()
            except Exception as exc:
                log.warning("[pilot] intel command tail pass failed: %s", type(exc).__name__)
            stop.wait(1.0)
        mon = self._intelcmd_monitor
        if mon is not None:
            try:
                mon.flush_state()
            except Exception:
                pass

    def _intelcmd_own(self, sender: str):
        """Count configured tracked_character as own character (zero ESI - P7)."""
        key = " ".join(str(sender or "").split()).casefold()
        tracked = " ".join(str(self.config.get("tracked_character", "") or "").split()).casefold()
        if key and tracked and key == tracked:
            return True, None
        return super()._intelcmd_own(sender)

    def _active_auth_for_intel(self):
        return self.esi_auth

    def _own_character_ids(self) -> set[int]:
        ids: set[int] = set()
        if self.esi_auth is not None and getattr(self.esi_auth, "character_id", None):
            ids.add(int(self.esi_auth.character_id))
        for acct in self.esi_accounts:
            cid = getattr(acct, "character_id", None)
            if cid:
                ids.add(int(cid))
        return ids

    def _ensure_type_catalog(self):
        if self.type_catalog is None:
            from type_catalog import TypeCatalog
            self.type_catalog = TypeCatalog()
        return self.type_catalog

    def _ovscan_ship_index(self):
        if self._ovscan_ships is None:
            self._ovscan_ships = overview_scan_wiring.ship_index_from_catalog(
                self._ensure_type_catalog()
            )
        return self._ovscan_ships

    def _intelflow_finished(self, ep_id, pilots, unnamed, note, seconds):
        super()._intelflow_finished(ep_id, pilots, unnamed, note, seconds)
        if not self.config.get("hub", {}).get("auto_send_episodes", False):
            return
        ep = self._intelflow_store.get(ep_id) if getattr(self, "_intelflow_store", None) else None
        if ep is not None and ep.status == "ready" and pilots is not None:
            self._send_episode_to_fc(ep)

    # -- layout -------------------------------------------------------------

    def _build_header(self) -> None:
        bar = tk.Frame(self.root, bg=BG_DARK, pady=6)
        bar.pack(fill=tk.X, padx=12)
        tk.Label(bar, text="FCToolPilot", font=("Consolas", 14, "bold"),
                 fg=FG_ACCENT, bg=BG_DARK).pack(side=tk.LEFT)
        self._lbl_pilot_hdr = tk.Label(
            bar, text=self.config.get("tracked_character") or "(no character set)",
            font=("Consolas", 9), fg=FG_DIM, bg=BG_DARK,
        )
        self._lbl_pilot_hdr.pack(side=tk.LEFT, padx=(10, 8))

        # Right side packed first so clock, HUB badge, and EVE login stay readable at 780x560.
        self._lbl_clock = tk.Label(bar, text="EVE --:--:--", font=("Consolas", 10, "bold"),
                                   fg=FG_ACCENT, bg=BG_DARK)
        self._lbl_clock.pack(side=tk.RIGHT)
        self._lbl_hub_badge = tk.Label(bar, text="HUB: WAIT", font=("Consolas", 9, "bold"),
                                       fg=FG_DIM, bg=BG_DARK)
        self._lbl_hub_badge.pack(side=tk.RIGHT, padx=(8, 12))
        self._btn_eve_login = ttk.Button(
            bar,
            text="Log in with EVE",
            style="Dark.TButton",
            command=self._on_eve_login_button_clicked,
        )
        self._btn_eve_login.pack(side=tk.RIGHT, padx=(6, 4))
        self._lbl_eve_login_status = tk.Label(
            bar, text="", font=("Consolas", 8), fg=FG_DIM, bg=BG_DARK,
            wraplength=200, justify="right",
        )
        self._refresh_eve_login_button()

    def _build_notebook(self) -> None:
        self._nb = ttk.Notebook(self.root)
        self._nb.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
        self._nb.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        self._tab_fleet = tk.Frame(self._nb, bg=BG_DARK)
        self._nb.add(self._tab_fleet, text="Fleet")
        self._build_fleet_tab(self._tab_fleet)

        self._tab_intel: tk.Frame | None = None
        self._tab_map: tk.Frame | None = None

        self._tab_settings = tk.Frame(self._nb, bg=BG_DARK)
        self._nb.add(self._tab_settings, text="Settings")
        self._build_settings_tab(self._tab_settings)

    def _build_fleet_tab(self, parent: tk.Frame) -> None:
        # 1. Hub Beacon Strip
        hub_box = tk.Frame(parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
                           highlightbackground=BORDER_COLOR, highlightthickness=1)
        hub_box.pack(fill=tk.X, padx=10, pady=(10, 6))

        r1 = tk.Frame(hub_box, bg=BG_PANEL)
        r1.pack(fill=tk.X, padx=8, pady=(6, 3))
        tk.Label(r1, text="Hub Telemetry", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._lbl_beacon_status = tk.Label(
            r1, text="Waiting for Fleet MOTD", font=("Consolas", 9, "bold"),
            fg=FG_YELLOW, bg=BG_PANEL,
        )
        self._lbl_beacon_status.pack(side=tk.LEFT, padx=(12, 0))
        self._lbl_beacon_stats = tk.Label(
            r1, text="Sent: 0 | Cadence: 1500 ms", font=("Consolas", 9),
            fg=FG_DIM, bg=BG_PANEL,
        )
        self._lbl_beacon_stats.pack(side=tk.RIGHT)

        r2 = tk.Frame(hub_box, bg=BG_PANEL)
        r2.pack(fill=tk.X, padx=8, pady=(2, 6))
        tk.Label(r2, text="Manual code:", font=("Consolas", 9),
                 fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._manual_code_var = tk.StringVar()
        tk.Entry(r2, textvariable=self._manual_code_var, font=("Consolas", 9),
                 bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE, width=14,
                 relief=tk.RIDGE, bd=1).pack(side=tk.LEFT, padx=(4, 6))
        ttk.Button(r2, text="Link", style="Dark.TButton",
                   command=self._on_manual_link).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(r2, text="Unlink", style="Dark.TButton",
                   command=self._on_manual_unlink).pack(side=tk.LEFT, padx=(0, 10))
        self._btn_cyno = ttk.Button(r2, text="Cyno up", style="Dark.TButton",
                                    command=self._on_cyno_toggle)
        self._btn_cyno.pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(r2, text="Inspect Outbound Data...", style="Dark.TButton",
                   command=self._open_inspector).pack(side=tk.RIGHT)

        # 2. X-up + Links Coverage
        mid = tk.Frame(parent, bg=BG_DARK)
        mid.pack(fill=tk.X, padx=10, pady=4)

        xup_box = tk.Frame(mid, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        xup_box.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 5))
        tk.Label(xup_box, text="X-up Counter", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(anchor="w", padx=8, pady=(6, 2))
        self._lbl_xup = tk.Label(xup_box, text="0 / 30", font=("Consolas", 18, "bold"),
                                 fg=FG_TEXT, bg=BG_PANEL)
        self._lbl_xup.pack(padx=14, pady=4)
        ttk.Button(xup_box, text="Reset X-ups", style="Dark.TButton",
                   command=self._reset_xup).pack(pady=(0, 6))

        links_box = tk.Frame(mid, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        links_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(5, 0))
        lk_head = tk.Frame(links_box, bg=BG_PANEL)
        lk_head.pack(fill=tk.X, padx=8, pady=(6, 2))
        tk.Label(lk_head, text="Command-Burst Links", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(side=tk.LEFT)
        ttk.Button(lk_head, text="Clear", style="Dark.TButton",
                   command=self._clear_links).pack(side=tk.RIGHT)
        self._booster_strip = tk.Frame(links_box, bg=BG_PANEL)
        self._booster_strip.pack(fill=tk.X, padx=8, pady=(4, 2))
        self._links_pilots_frame = tk.Frame(links_box, bg=BG_PANEL)
        self._links_pilots_frame.pack(fill=tk.X, padx=8, pady=(2, 6))
        self._refresh_links_ui()

        # 3. Role Tracking summary
        role_box = tk.Frame(parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        role_box.pack(fill=tk.BOTH, expand=True, padx=10, pady=(6, 10))
        rh = tk.Frame(role_box, bg=BG_PANEL)
        rh.pack(fill=tk.X, padx=8, pady=(6, 2))
        tk.Label(rh, text="Role Tracker", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(side=tk.LEFT)
        ttk.Button(rh, text="Clear", style="Dark.TButton",
                   command=self._clear_roles).pack(side=tk.RIGHT)
        self._role_tree = ttk.Treeview(
            role_box, columns=("role", "pilot", "note"), show="headings",
            height=8, style="Dark.Treeview",
        )
        for cid, label, width in (("role", "Role", 140), ("pilot", "Pilot", 220),
                                  ("note", "Message", 400)):
            self._role_tree.heading(cid, text=label)
            self._role_tree.column(cid, width=width, anchor="w")
        self._role_tree.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))

    def _build_intel_tab(self, parent: tk.Frame) -> None:
        # Overview Scan (reuses v7.9.0 IntelFlowMixin panel!)
        self._intelflow_build_panel(parent)

        send_bar = tk.Frame(parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        send_bar.pack(fill=tk.X, padx=10, pady=(0, 6))
        ttk.Button(send_bar, text="Send Selected Capture to FC", style="Dark.TButton",
                   command=self._send_selected_episode).pack(side=tk.LEFT, padx=8, pady=6)
        self._auto_send_ep_var = tk.BooleanVar(
            value=bool(self.config.get("hub", {}).get("auto_send_episodes", False))
        )
        tk.Checkbutton(
            send_bar, text="Auto-send finished captures to FC",
            variable=self._auto_send_ep_var,
            command=self._on_privacy_toggle,
            font=("Consolas", 9), fg=FG_DIM, bg=BG_PANEL, selectcolor=BG_ENTRY,
            activebackground=BG_PANEL, activeforeground=FG_TEXT,
        ).pack(side=tk.LEFT, padx=8)
        self._lbl_intel_send = tk.Label(send_bar, text="", font=("Consolas", 9),
                                        fg=FG_DIM, bg=BG_PANEL)
        self._lbl_intel_send.pack(side=tk.RIGHT, padx=8)

        # Quick scout intel reporter
        qbox = tk.Frame(parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        qbox.pack(fill=tk.X, padx=10, pady=(0, 6))
        tk.Label(qbox, text="Quick Scout Report to FC", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(anchor="w", padx=8, pady=(6, 2))
        qr = tk.Frame(qbox, bg=BG_PANEL)
        qr.pack(fill=tk.X, padx=8, pady=(0, 6))
        tk.Label(qr, text="System:", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._scout_sys_var = tk.StringVar()
        tk.Entry(qr, textvariable=self._scout_sys_var, font=("Consolas", 9),
                 bg=BG_ENTRY, fg=FG_WHITE, width=16, relief=tk.RIDGE, bd=1).pack(side=tk.LEFT, padx=(4, 10))
        tk.Label(qr, text="Intel:", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._scout_msg_var = tk.StringVar()
        tk.Entry(qr, textvariable=self._scout_msg_var, font=("Consolas", 9),
                 bg=BG_ENTRY, fg=FG_WHITE, width=42, relief=tk.RIDGE, bd=1).pack(side=tk.LEFT, padx=(4, 8), fill=tk.X, expand=True)
        ttk.Button(qr, text="Send Intel to FC", style="Dark.TButton",
                   command=self._send_quick_intel).pack(side=tk.RIGHT)

        # Local Paste Intel summary (uses intel_paste)
        pbox = tk.Frame(parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        pbox.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
        tk.Label(pbox, text="Local Paste / D-Scan Note", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(anchor="w", padx=8, pady=(6, 2))
        self._txt_paste = tk.Text(pbox, height=6, bg=BG_ENTRY, fg=FG_TEXT,
                                  font=("Consolas", 9), relief=tk.RIDGE, bd=1)
        self._txt_paste.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 4))
        pb = tk.Frame(pbox, bg=BG_PANEL)
        pb.pack(fill=tk.X, padx=8, pady=(0, 6))
        ttk.Button(pb, text="Send Paste Summary to FC", style="Dark.TButton",
                   command=self._send_paste_intel).pack(side=tk.LEFT)

    def _build_map_tab(self, parent: tk.Frame) -> None:
        """Strictly lazy-loaded: ``pygame`` and ``map_tab`` import ONLY here."""
        try:
            import map_tab as _map_tab_mod
            self._map_tab_obj = _map_tab_mod.MapTab(
                parent,
                cfg=self.config.setdefault("map", {}),
                save_cfg=lambda d: self._save_config(),
                callbacks={},
                theme={
                    "bg": BG_DARK,
                    "panel": BG_PANEL,
                    "entry_bg": BG_ENTRY,
                    "fg": FG_TEXT,
                    "accent": FG_ACCENT,
                    "border": BORDER_COLOR,
                },
            )
            self._map_tab_obj.frame.pack(fill="both", expand=True)
        except Exception as exc:
            log.warning("[pilot] Star Map failed to load: %s: %s", type(exc).__name__, exc)
            tk.Label(
                parent,
                text=f"Star Map unavailable: {type(exc).__name__}: {exc}",
                font=("Consolas", 10), fg=FG_ORANGE, bg=BG_DARK,
            ).pack(padx=20, pady=20)

    def _on_tab_changed(self, _event=None) -> None:
        if self._map_tab_obj is None or self._tab_map is None:
            return
        try:
            if self._nb.select() == str(self._tab_map):
                self._map_tab_obj.on_shown()
            else:
                self._map_tab_obj.on_hidden()
        except Exception as exc:
            log.warning("[pilot] map tab visibility hook failed: %s", type(exc).__name__)

    def _save_eve_sso_store(self) -> None:
        """Persist all signed-in identity sessions encrypted via DPAPI (v2 multi-account)."""
        import dpapi_helper
        store_lock = getattr(self, "_eve_store_lock", None)
        if store_lock is None:
            store_lock = threading.Lock()
            self._eve_store_lock = store_lock
        with store_lock:
            with self._eve_auth_lock:
                entries: dict[str, dict[str, Any]] = {
                    k: dict(v)
                    for k, v in getattr(self, "_eve_sso_unreadable_entries", {}).items()
                    if isinstance(v, dict)
                }
                for key, auth in list(self._eve_identity_accounts.items()):
                    if not getattr(auth, "is_authenticated", False):
                        continue
                    rt = getattr(auth, "_refresh_token", None)
                    at = getattr(auth, "_access_token", None)
                    exp = getattr(auth, "_expires_at", None)
                    cid = getattr(auth, "_character_id", None)
                    cname = str(getattr(auth, "_character_name", "") or "").strip()
                    if not cname:
                        continue
                    entries[key] = {
                        "refresh_token": dpapi_helper.protect_secret(rt) if rt else None,
                        "access_token": dpapi_helper.protect_secret(at) if at else None,
                        "expires_at": exp.isoformat() if exp is not None else None,
                        "character_id": cid,
                        "character_name": cname,
                    }
            parent = os.path.dirname(self._eve_sso_path)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            app_io.atomic_write_json(self._eve_sso_path, {"version": 2, "accounts": entries}, indent=2)

    def _hydrate_eve_auth_from_record(self, rec: dict[str, Any]) -> tuple[Any, bool]:
        import dpapi_helper
        auth = _make_pilot_eve_identity_auth(self.config.get("esi", {}), self._eve_sso_path)
        auth._save_tokens = lambda: self._save_eve_sso_store()
        decrypt_failed = False
        raw_rt = rec.get("refresh_token")
        raw_at = rec.get("access_token")
        if isinstance(raw_rt, str) and raw_rt:
            dec_rt, ok_rt = dpapi_helper.unprotect_secret_checked(raw_rt)
            if not ok_rt:
                decrypt_failed = True
                log.warning("[pilot] could not decrypt saved EVE login credential")
            auth._refresh_token = dec_rt or None
        if isinstance(raw_at, str) and raw_at:
            dec_at, ok_at = dpapi_helper.unprotect_secret_checked(raw_at)
            if not ok_at:
                decrypt_failed = True
                log.warning("[pilot] could not decrypt saved EVE login credential")
            auth._access_token = dec_at or None
        raw_exp = rec.get("expires_at")
        if isinstance(raw_exp, str) and raw_exp:
            try:
                dt = datetime.fromisoformat(raw_exp)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                auth._expires_at = dt
            except ValueError:
                auth._expires_at = None
        auth._character_id = rec.get("character_id")
        auth._character_name = rec.get("character_name")
        return auth, decrypt_failed

    def _load_eve_sso_store(self) -> None:
        """Load multi-account v2 or legacy single-account pilot_eve_sso.json."""
        if not os.path.exists(self._eve_sso_path):
            return
        try:
            with open(self._eve_sso_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as exc:
            log.warning("[pilot] failed to read saved EVE login store: %s", type(exc).__name__)
            return
        if not isinstance(data, dict):
            return
        raw_accounts = data.get("accounts")
        items: list[tuple[str, dict[str, Any]]] = []
        legacy = False
        if isinstance(raw_accounts, dict):
            items = [(str(k), v) for k, v in raw_accounts.items() if isinstance(v, dict)]
        elif data.get("refresh_token") or data.get("access_token"):
            cname_hint = str(data.get("character_name") or "legacy").strip().casefold() or "legacy"
            items = [(cname_hint, data)]
            legacy = True

        loaded: dict[str, Any] = {}
        unreadable: dict[str, dict[str, Any]] = {}
        refreshed_any = False
        for raw_key, rec in items:
            try:
                auth, decrypt_failed = self._hydrate_eve_auth_from_record(rec)
                if decrypt_failed:
                    unreadable[raw_key] = dict(rec)
                    continue
                # Defer disk writes until all accounts are hydrated so refreshing
                # one entry never overwrites the other entries in the store.
                auth._save_tokens = lambda: None
                if auth._refresh_token:
                    if auth._do_refresh():
                        auth._decode_character_info()
                        refreshed_any = True
                elif auth._access_token and auth._expires_at and datetime.now(timezone.utc) < auth._expires_at:
                    if not auth._character_name:
                        auth._decode_character_info()
                auth._save_tokens = self._save_eve_sso_store
                if getattr(auth, "is_authenticated", False):
                    cname = str(getattr(auth, "character_name", "") or "").strip()
                    if cname:
                        loaded[cname.casefold()] = auth
            except Exception as exc:
                log.warning("[pilot] failed to restore EVE login entry: %s", type(exc).__name__)
        if unreadable or loaded:
            with self._eve_auth_lock:
                if unreadable:
                    store_unr = getattr(self, "_eve_sso_unreadable_entries", None)
                    if not isinstance(store_unr, dict):
                        store_unr = {}
                        self._eve_sso_unreadable_entries = store_unr
                    store_unr.update(unreadable)
                if loaded:
                    self._eve_identity_accounts.update(loaded)
                    self._eve_identity_auth = next(iter(self._eve_identity_accounts.values()), None)
            if loaded and (legacy or refreshed_any):
                self._save_eve_sso_store()

    def _init_eve_sso_async(self) -> None:
        self._load_eve_sso_store()
        self._post_ui(self._refresh_eve_login_button)

    def _ensure_eve_identity_auth(self):
        try:
            built = _make_pilot_eve_identity_auth(
                self.config.get("esi", {}),
                self._eve_sso_path,
            )
            built._save_tokens = lambda: None
            return built
        except Exception:
            log.warning("[pilot] optional EVE login helper unavailable", exc_info=True)
            return None

    def _signed_in_eve_names(self) -> list[str]:
        with self._eve_auth_lock:
            names = [
                str(getattr(a, "character_name", "") or "").strip()
                for a in self._eve_identity_accounts.values()
                if getattr(a, "is_authenticated", False)
            ]
            if not names:
                single = self._eve_identity_auth
                if single is not None and getattr(single, "is_authenticated", False):
                    nm = str(getattr(single, "character_name", "") or "").strip()
                    if nm:
                        names.append(nm)
        return sorted({n for n in names if n}, key=str.casefold)

    def _get_eve_sso_jwt(self, pilot_name: str | None = None) -> str:
        target = str(
            pilot_name if pilot_name is not None else (self.config.get("tracked_character", "") or "")
        ).strip()
        if not target:
            return ""
        target_cf = target.casefold()
        with self._eve_auth_lock:
            auth = self._eve_identity_accounts.get(target_cf)
            if auth is None:
                single = self._eve_identity_auth
                if single is not None and getattr(single, "is_authenticated", False):
                    sname = str(getattr(single, "character_name", "") or "").strip()
                    if sname.casefold() == target_cf:
                        auth = single
        if auth is None or not getattr(auth, "is_authenticated", False):
            return ""
        char_name = str(getattr(auth, "character_name", "") or "").strip()
        if not char_name or char_name.casefold() != target_cf:
            return ""
        tok = getattr(auth, "access_token", None)
        return tok if isinstance(tok, str) else ""

    def _set_eve_login_status(self, text: str, color: str = FG_DIM) -> None:
        self._eve_login_status_text = text
        self._eve_login_status_color = color
        lbl = getattr(self, "_lbl_eve_login_status", None)
        if lbl is None:
            return
        try:
            if text:
                lbl.configure(text=text, fg=color)
                if not lbl.winfo_manager():
                    btn = getattr(self, "_btn_eve_login", None)
                    if btn is not None and btn.winfo_manager() == "pack":
                        lbl.pack(side=tk.RIGHT, padx=(4, 2), after=btn)
                    else:
                        lbl.pack(side=tk.RIGHT, padx=(4, 2))
            else:
                if lbl.winfo_manager():
                    lbl.pack_forget()
        except Exception:
            pass

    def _refresh_eve_login_button(self) -> None:
        btn = getattr(self, "_btn_eve_login", None)
        if btn is None:
            return
        names = self._signed_in_eve_names()
        if not names:
            label = "Log in with EVE"
        elif len(names) == 1:
            label = names[0]
        else:
            label = f"{names[0]} +{len(names) - 1}"
        try:
            btn.configure(text=label)
        except Exception:
            pass

    def _on_eve_login_button_clicked(self) -> None:
        names = self._signed_in_eve_names()
        if not names:
            self._on_eve_login_clicked()
            return
        btn = getattr(self, "_btn_eve_login", None)
        menu = tk.Menu(self.root, tearoff=0, bg=BG_PANEL, fg=FG_TEXT,
                       activebackground=BG_ENTRY, activeforeground=FG_WHITE)
        menu.add_command(label="Add another character...", command=self._on_eve_login_clicked)
        menu.add_separator()
        for nm in names:
            menu.add_command(
                label=f"Sign out: {nm}",
                command=lambda n=nm: self._on_eve_logout_clicked(n),
            )
        try:
            if btn is not None and btn.winfo_exists():
                x = btn.winfo_rootx()
                y = btn.winfo_rooty() + btn.winfo_height()
                menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _on_eve_login_clicked(self) -> None:
        auth = self._ensure_eve_identity_auth()
        if auth is None:
            self._set_eve_login_status("EVE login unavailable", FG_ORANGE)
            return
        self._set_eve_login_status("Opening browser...", FG_YELLOW)
        auth.login(
            on_complete=lambda ok, msg, _a=auth: self._post_ui(self._on_eve_login_done, ok, msg, _a)
        )

    def _on_eve_login_done(self, ok: bool, msg: str, auth_obj: Any = None) -> None:
        if ok:
            target_auth = auth_obj if auth_obj is not None else self._eve_identity_auth
            cname = str(getattr(target_auth, "character_name", "") or "").strip()
            if target_auth is None or not cname:
                self._set_eve_login_status("EVE login failed (no character name)", FG_ORANGE)
                self._refresh_eve_login_button()
                return
            target_auth._save_tokens = self._save_eve_sso_store
            with self._eve_auth_lock:
                self._eve_identity_accounts[cname.casefold()] = target_auth
                self._eve_identity_auth = target_auth
                unr = getattr(self, "_eve_sso_unreadable_entries", None)
                if isinstance(unr, dict):
                    unr.pop(cname.casefold(), None)
            try:
                self._save_eve_sso_store()
            except Exception:
                log.warning("[pilot] failed to save EVE login store", exc_info=True)
            notify_fn = getattr(getattr(self, "beacon", None), "notify_eve_login", None)
            if callable(notify_fn):
                notify_fn()
            self._set_eve_login_status("", FG_DIM)
        else:
            short_msg = str(msg or "EVE login failed").strip()
            if len(short_msg) > 48:
                short_msg = short_msg[:45] + "..."
            self._set_eve_login_status(short_msg, FG_ORANGE)
        self._refresh_eve_login_button()

    def _on_eve_logout_clicked(self, char_name: str | None = None) -> None:
        tracked_cf = str(getattr(self, "config", {}).get("tracked_character", "") or "").strip().casefold()
        target_cf = char_name.strip().casefold() if char_name else ""
        if not target_cf or (tracked_cf and target_cf == tracked_cf):
            clear_fn = getattr(getattr(self, "beacon", None), "clear_eve_login_flag", None)
            if callable(clear_fn):
                clear_fn()
        with self._eve_auth_lock:
            if target_cf:
                target_auth = self._eve_identity_accounts.pop(target_cf, None)
                if self._eve_identity_auth is target_auth:
                    self._eve_identity_auth = next(iter(self._eve_identity_accounts.values()), None)
                to_logout = [target_auth] if target_auth is not None else []
            else:
                to_logout = list(self._eve_identity_accounts.values())
                if self._eve_identity_auth is not None and self._eve_identity_auth not in to_logout:
                    to_logout.append(self._eve_identity_auth)
                self._eve_identity_accounts.clear()
                self._eve_identity_auth = None
        self._refresh_eve_login_button()
        self._set_eve_login_status("", FG_DIM)

        def _do_logout() -> None:
            for a in to_logout:
                try:
                    a.logout()
                except Exception:
                    log.warning("[pilot] EVE sign-out failed", exc_info=True)
            try:
                self._save_eve_sso_store()
            except Exception:
                log.warning("[pilot] failed to update EVE login store", exc_info=True)
            self._post_ui(self._refresh_eve_login_button)

        threading.Thread(
            target=_do_logout, daemon=True, name="pilot-eve-logout"
        ).start()

    def _refresh_chars_status(self, extra_msg: str = "") -> None:
        """Backward-compatible seam redirecting to the top-bar EVE login button."""
        if extra_msg:
            self._set_eve_login_status(extra_msg, FG_ORANGE)
        self._refresh_eve_login_button()

    def _build_settings_tab(self, parent: tk.Frame) -> None:
        # 1. Paths & Character
        pbox = tk.Frame(parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        pbox.pack(fill=tk.X, padx=10, pady=(10, 6))
        tk.Label(pbox, text="EVE Logs & Character", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).grid(row=0, column=0, columnspan=3, sticky="w", padx=8, pady=(6, 4))

        self._set_char_var = tk.StringVar(value=self.config.get("tracked_character", ""))
        self._set_chat_var = tk.StringVar(value=self.config.get("eve_logs_path", ""))
        self._set_game_var = tk.StringVar(value=self.config.get("gamelogs_path", ""))
        for r, (label, var, browse) in enumerate((
            ("Tracked pilot:", self._set_char_var, None),
            ("Chatlogs folder:", self._set_chat_var, lambda: self._browse_dir(self._set_chat_var)),
            ("Gamelogs folder:", self._set_game_var, lambda: self._browse_dir(self._set_game_var)),
        ), start=1):
            tk.Label(pbox, text=label, font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL,
                     width=18, anchor="w").grid(row=r, column=0, sticky="w", padx=8, pady=2)
            tk.Entry(pbox, textvariable=var, font=("Consolas", 9), bg=BG_ENTRY,
                     fg=FG_WHITE, width=48, relief=tk.RIDGE, bd=1).grid(row=r, column=1, sticky="ew", padx=4, pady=2)
            if browse:
                ttk.Button(pbox, text="Browse", style="Dark.TButton", command=browse).grid(row=r, column=2, padx=6, pady=2)
        pbox.columnconfigure(1, weight=1)
        tk.Label(
            pbox,
            text="Note: English EVE client required for gamelog telemetry.",
            font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL, anchor="w",
        ).grid(row=4, column=0, columnspan=3, sticky="w", padx=8, pady=(2, 6))

        # 2. Optional Modules
        mbox = tk.Frame(parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        mbox.pack(fill=tk.X, padx=10, pady=6)
        tk.Label(mbox, text="Optional Tabs", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(anchor="w", padx=8, pady=(6, 2))
        opt = self.config.get("optional_modules", {})
        self._opt_intel_var = tk.BooleanVar(value=bool(opt.get("intel", False)))
        self._opt_map_var = tk.BooleanVar(value=bool(opt.get("map", False)))
        row_opt = tk.Frame(mbox, bg=BG_PANEL)
        row_opt.pack(fill=tk.X, padx=8, pady=(0, 6))
        for txt, var in (
            ("Intelligence tab (OCR + Scout)", self._opt_intel_var),
            ("Navigation & Star Map (lazy pygame)", self._opt_map_var),
        ):
            tk.Checkbutton(
                row_opt, text=txt, variable=var, command=self._on_optional_toggle,
                font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                activebackground=BG_PANEL, activeforeground=FG_TEXT,
            ).pack(side=tk.LEFT, padx=(0, 14))

        # 3. Hub Connection & Privacy
        hbox = tk.Frame(parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        hbox.pack(fill=tk.X, padx=10, pady=6)
        tk.Label(hbox, text="Hub Connection & Privacy", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(anchor="w", padx=8, pady=(6, 2))
        hcfg = self.config.get("hub", {})
        hr1 = tk.Frame(hbox, bg=BG_PANEL)
        hr1.pack(fill=tk.X, padx=8, pady=2)
        tk.Label(hr1, text="Hub URL:", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._hub_url_var = tk.StringVar(value=str(hcfg.get("url", "")))
        tk.Entry(hr1, textvariable=self._hub_url_var, font=("Consolas", 9),
                 bg=BG_ENTRY, fg=FG_WHITE, width=42, relief=tk.RIDGE, bd=1).pack(side=tk.LEFT, padx=(6, 12))
        tk.Label(hr1, text="Prefix:", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._hub_prefix_var = tk.StringVar(value=str(hcfg.get("motd_prefix", "MC")))
        tk.Entry(hr1, textvariable=self._hub_prefix_var, font=("Consolas", 9),
                 bg=BG_ENTRY, fg=FG_WHITE, width=6, relief=tk.RIDGE, bd=1).pack(side=tk.LEFT, padx=4)

        hr2 = tk.Frame(hbox, bg=BG_PANEL)
        hr2.pack(fill=tk.X, padx=8, pady=(2, 6))
        self._hub_enabled_var = tk.BooleanVar(value=bool(hcfg.get("enabled", True)))
        self._hub_autolink_var = tk.BooleanVar(value=bool(hcfg.get("auto_link_motd", True)))
        self._priv_combat_var = tk.BooleanVar(value=bool(hcfg.get("send_combat", True)))
        self._priv_ewar_var = tk.BooleanVar(value=bool(hcfg.get("send_ewar", True)))
        self._priv_events_var = tk.BooleanVar(value=bool(hcfg.get("send_events", True)))
        for txt, var in (
            ("Beacon ON", self._hub_enabled_var),
            ("Auto-link Fleet MOTD", self._hub_autolink_var),
            ("Combat/Tracking", self._priv_combat_var),
            ("EWAR", self._priv_ewar_var),
            ("Cyno/Decloak", self._priv_events_var),
        ):
            tk.Checkbutton(
                hr2, text=txt, variable=var, command=self._on_privacy_toggle,
                font=("Consolas", 9), fg=FG_DIM, bg=BG_PANEL, selectcolor=BG_ENTRY,
                activebackground=BG_PANEL, activeforeground=FG_TEXT,
            ).pack(side=tk.LEFT, padx=(0, 10))

        # 4. Pilot Fleet Command Line (excludes FC-only refit & form)
        cbox = tk.Frame(parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        cbox.pack(fill=tk.X, padx=10, pady=6)
        tk.Label(cbox, text="Fleet Command Line (Pilot Commands)", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(anchor="w", padx=8, pady=(6, 2))
        self._pilot_cmd_pills = settings_fleet_cmdline.CategoryPills(
            cbox, PILOT_CMD_CATEGORIES, padx=8
        )
        for key, desc in (
            ("xup", "Type your trigger word (default 'x') in fleet chat to increment x-ups."),
            ("help", "Type 'help FCT' in fleet chat to list active pilot commands."),
            ("fcmap", "Type 'fcmap' in fleet chat (requires Navigation & Map tab enabled)."),
            ("intel", "Type 'intel' in any chat channel to open OCR capture popup (Intelligence tab ON)."),
        ):
            tk.Label(
                self._pilot_cmd_pills.panels[key], text=desc,
                font=("Consolas", 9), fg=FG_DIM, bg=BG_DARK, anchor="w",
            ).pack(fill=tk.X, padx=8, pady=6)

        ttk.Button(parent, text="Save & Apply Settings", style="Dark.TButton",
                   command=self._save_and_apply_settings).pack(anchor="w", padx=12, pady=8)

    def _browse_dir(self, var: tk.StringVar) -> None:
        chosen = filedialog.askdirectory(parent=self.root)
        if chosen:
            var.set(chosen)

    # -- optional tabs sync -------------------------------------------------

    def _sync_optional_tabs(self) -> None:
        opt = self.config.get("optional_modules", {})
        want_intel = bool(opt.get("intel", False))
        want_map = bool(opt.get("map", False))
        idx_settings = self._nb.index(self._tab_settings)

        if want_intel and self._tab_intel is None:
            self._tab_intel = tk.Frame(self._nb, bg=BG_DARK)
            self._build_intel_tab(self._tab_intel)
            self._nb.insert(idx_settings, self._tab_intel, text="Intelligence")
            idx_settings = self._nb.index(self._tab_settings)
            if self._monitors_started:
                self._ovscan_start()
        elif not want_intel and self._tab_intel is not None:
            if self._monitors_started:
                try:
                    self._ovscan_shutdown()
                except Exception:
                    log.warning("[pilot] ovscan shutdown failed", exc_info=True)
            self._nb.forget(self._tab_intel)
            self._tab_intel.destroy()
            self._tab_intel = None

        if want_map and self._tab_map is None:
            self._tab_map = tk.Frame(self._nb, bg=BG_DARK)
            self._build_map_tab(self._tab_map)
            self._nb.insert(idx_settings, self._tab_map, text="Navigation & Map")
        elif not want_map and self._tab_map is not None:
            old_map = self._map_tab_obj
            self._map_tab_obj = None
            if old_map is not None:
                for _method in (
                    "save_state",
                    "_hover_cancel",
                    "_hide_sov_legend",
                    "_cancel_loop_timers",
                    "_cancel_overlay_redraw",
                ):
                    _fn = getattr(old_map, _method, None)
                    if callable(_fn):
                        try:
                            _fn()
                        except Exception:
                            log.warning("[pilot] map tab %s failed", _method, exc_info=True)
                try:
                    old_map._visible = False
                except Exception:
                    log.warning("[pilot] map tab _visible clear failed", exc_info=True)
            self._nb.forget(self._tab_map)
            self._tab_map.destroy()
            self._tab_map = None
            if old_map is not None:
                def _cleanup_map(tab=old_map) -> None:
                    for _method in (
                        "shutdown_worker",
                        "shutdown_ambient_loop",
                        "shutdown_chars_loop",
                    ):
                        _fn = getattr(tab, _method, None)
                        if callable(_fn):
                            try:
                                _fn()
                            except Exception:
                                log.warning("[pilot] map tab %s failed", _method, exc_info=True)
                threading.Thread(
                    target=_cleanup_map, daemon=True, name="pilot-map-cleanup"
                ).start()

    def _on_optional_toggle(self) -> None:
        self.config["optional_modules"] = {
            "intel": bool(self._opt_intel_var.get()),
            "map": bool(self._opt_map_var.get()),
            "characters": False,
        }
        self._sync_optional_tabs()
        self._save_config()

    def _on_privacy_toggle(self) -> None:
        hcfg = self.config.setdefault("hub", {})
        hcfg["enabled"] = bool(self._hub_enabled_var.get())
        hcfg["auto_link_motd"] = bool(self._hub_autolink_var.get())
        hcfg["send_combat"] = bool(self._priv_combat_var.get())
        hcfg["send_ewar"] = bool(self._priv_ewar_var.get())
        hcfg["send_events"] = bool(self._priv_events_var.get())
        if hasattr(self, "_auto_send_ep_var"):
            hcfg["auto_send_episodes"] = bool(self._auto_send_ep_var.get())
        self.collector.set_privacy(
            send_combat=hcfg["send_combat"],
            send_ewar=hcfg["send_ewar"],
            send_events=hcfg["send_events"],
        )
        action, code = self.motd_linker.set_auto_enabled(hcfg["auto_link_motd"])
        if action in ("linked", "changed"):
            self.beacon.link_code(code, from_motd=False)
        elif action == "unlinked":
            self.beacon.unlink()
        self.beacon.configure(
            hub_url=str(hcfg.get("url") or ""),
            pilot_name=str(self.config.get("tracked_character") or ""),
            enabled=hcfg["enabled"],
        )
        self._save_config()

    def _save_and_apply_settings(self) -> None:
        old_tracked = str(self.config.get("tracked_character") or "").strip()
        new_tracked = self._set_char_var.get().strip()
        self.config["tracked_character"] = new_tracked
        self.config["eve_logs_path"] = self._set_chat_var.get().strip()
        self.config["gamelogs_path"] = self._set_game_var.get().strip()
        hcfg = self.config.setdefault("hub", {})
        old_url = str(hcfg.get("url") or "").strip().rstrip("/")
        new_url = self._hub_url_var.get().strip()
        hcfg["url"] = new_url
        if new_url.rstrip("/") != old_url:
            refused_set = getattr(self, "_refused_motd_codes", None)
            if refused_set is not None:
                refused_set.clear()
        hcfg["motd_prefix"] = (self._hub_prefix_var.get().strip().upper() or "MC")
        self.motd_linker.set_prefix(hcfg["motd_prefix"])
        hcfg["motd_prefix"] = self.motd_linker.prefix
        _set_prefix_var = getattr(self._hub_prefix_var, "set", None)
        if callable(_set_prefix_var):
            _set_prefix_var(self.motd_linker.prefix)
        self._lbl_pilot_hdr.configure(
            text=new_tracked or "(no character set)"
        )
        # R15: changing tracked pilot clears the old fleet link so the new pilot
        # never appears in the previous pilot's room.
        gen = getattr(self, "_monitor_gen", 0) + 1
        self._monitor_gen = gen
        if new_tracked.casefold() != old_tracked.casefold():
            self.motd_linker.reset()
            clear_jwt_fn = getattr(getattr(self, "beacon", None), "clear_eve_login_flag", None)
            if callable(clear_jwt_fn):
                clear_jwt_fn()
            _manual_var = getattr(self, "_manual_code_var", None)
            if _manual_var is not None:
                _manual_var.set("")
            self._linked_fleet_file = ""
            self._current_fleet_channel_id = ""
            self.beacon.unlink()
            refresh_chars = getattr(self, "_refresh_chars_status", None)
            if callable(refresh_chars):
                refresh_chars()
        self._on_privacy_toggle()
        self._save_config()

        def _start_if_current() -> None:
            if getattr(self, "_running", True) and getattr(self, "_monitor_gen", 0) == gen:
                self._start_monitors()

        self._detach_and_stop_monitors_async(on_done=_start_if_current)

    # -- Hub manual controls & inspector ------------------------------------

    def _on_manual_link(self) -> None:
        norm = hub_protocol.normalize_member_code(self._manual_code_var.get())
        if norm and not hub_protocol.is_valid_header_code(norm):
            self._lbl_beacon_status.configure(
                text="That code doesn't look right. Check it and try again.",
                fg=FG_ORANGE,
            )
            return
        if norm:
            closed_set = getattr(self, "_closed_motd_codes", None)
            if closed_set is not None:
                closed_set.discard(norm)
            refused_set = getattr(self, "_refused_motd_codes", None)
            if refused_set is not None:
                if isinstance(refused_set, dict):
                    refused_set.pop(norm, None)
                else:
                    refused_set.discard(norm)
        action, code = self.motd_linker.set_manual_code(norm)
        if code:
            self._last_linked_from_old_log = False
            self.beacon.link_code(code, from_motd=False, fleet_channel_id="")
            self._lbl_beacon_status.configure(text=f"Connecting ({code})...", fg=FG_YELLOW)
        elif action == "unlinked":
            self._last_linked_from_old_log = False
            self.beacon.unlink()

    def _on_manual_unlink(self) -> None:
        self._manual_code_var.set("")
        self.motd_linker.unlink_current()
        self._linked_fleet_file = ""
        self._current_fleet_channel_id = ""
        self._last_linked_from_old_log = False
        self.beacon.unlink()
        snap_fn = getattr(self.beacon, "status_snapshot", None)
        st = snap_fn() if callable(snap_fn) else {}
        FCToolPilotGUI._refresh_scout_send_status(self, st)
        lbl = getattr(self, "_lbl_intel_send", None)
        if lbl is not None and not st.get("scout_pending_total") and not st.get("has_pending_scout"):
            self._last_scout_delivered_seq = int(st.get("scout_delivered_seq", 0) or 0)
            lbl.configure(text="", fg=FG_DIM)

    def _prune_expired_refused_codes(self, now: float | None = None) -> bool:
        """Prune expired entries from ``_refused_motd_codes``; return True if any expired."""
        refused = getattr(self, "_refused_motd_codes", None)
        if not isinstance(refused, dict) or not refused:
            return False
        cur = time.monotonic() if now is None else float(now)
        expired = [
            k for k, ts in refused.items()
            if not isinstance(ts, (int, float)) or (cur - float(ts)) >= _REFUSED_CODE_TTL_S
        ]
        for k in expired:
            refused.pop(k, None)
        return bool(expired)

    def _is_refused_motd_code(self, code: str, now: float | None = None) -> bool:
        """Return True if ``code`` was refused within ``_REFUSED_CODE_TTL_S``."""
        norm = hub_protocol.normalize_member_code(code)
        if not norm:
            return False
        refused = getattr(self, "_refused_motd_codes", None)
        if not refused:
            return False
        cur = time.monotonic() if now is None else float(now)
        if isinstance(refused, dict):
            expired = [
                k for k, ts in refused.items()
                if not isinstance(ts, (int, float)) or (cur - float(ts)) >= _REFUSED_CODE_TTL_S
            ]
            for k in expired:
                refused.pop(k, None)
            return norm in refused
        return norm in refused

    def _on_beacon_room_closed(self, closed_code: str) -> None:
        """Clear manual/auto code for a room closed with HTTP 410 (P15, S17)."""
        closed = hub_protocol.normalize_member_code(closed_code)
        if closed:
            closed_set = getattr(self, "_closed_motd_codes", None)
            if closed_set is None:
                closed_set = set()
                self._closed_motd_codes = closed_set
            if len(closed_set) >= 32:
                closed_set.clear()
            closed_set.add(closed)
        cleared_manual = False
        if self.motd_linker.manual_code and (not closed or self.motd_linker.manual_code == closed):
            self._manual_code_var.set("")
            self.motd_linker.set_manual_code("")
            cleared_manual = True
        if self.motd_linker.auto_code and (not closed or self.motd_linker.auto_code == closed):
            self.motd_linker.clear_auto()
        self._linked_fleet_file = ""
        self._last_linked_from_old_log = False
        if cleared_manual:
            fallback = self.motd_linker.effective_code
            if fallback and fallback != closed:
                self.beacon.link_code(fallback, from_motd=False, fleet_channel_id="")

    def _on_beacon_invalid_code(self, bad_code: str) -> None:
        """Remember refused code with TTL, drop manual code, soften >12h old log (R14, T2, U7)."""
        bad = hub_protocol.normalize_member_code(bad_code)
        if bad:
            refused_set = getattr(self, "_refused_motd_codes", None)
            if refused_set is None:
                refused_set = OrderedDict()
                self._refused_motd_codes = refused_set
            now_m = time.monotonic()
            if isinstance(refused_set, OrderedDict):
                expired = [
                    k for k, ts in refused_set.items()
                    if not isinstance(ts, (int, float)) or (now_m - float(ts)) >= _REFUSED_CODE_TTL_S
                ]
                for k in expired:
                    refused_set.pop(k, None)
                if bad in refused_set:
                    refused_set[bad] = now_m
                    refused_set.move_to_end(bad)
                else:
                    while len(refused_set) >= 32:
                        refused_set.popitem(last=False)
                    refused_set[bad] = now_m
            else:
                if bad not in refused_set and len(refused_set) >= 32:
                    refused_set.discard(next(iter(refused_set)))
                refused_set.add(bad)
        if self.motd_linker.manual_code and (not bad or self.motd_linker.manual_code == bad):
            self._manual_code_var.set("")
            _action, fallback = self.motd_linker.drop_manual_code(bad)
            if fallback and fallback != bad:
                self._last_linked_from_old_log = False
                self.beacon.link_code(fallback, from_motd=False, fleet_channel_id="")
        elif self.motd_linker.auto_code and (not bad or self.motd_linker.auto_code == bad):
            self.motd_linker.clear_auto()
        badge = getattr(self, "_lbl_hub_badge", None)
        status_lbl = getattr(self, "_lbl_beacon_status", None)
        if getattr(self, "_last_linked_from_old_log", False):
            if badge is not None:
                badge.configure(text="HUB: WAIT", fg=FG_YELLOW)
            if status_lbl is not None:
                status_lbl.configure(text="Waiting for Fleet MOTD", fg=FG_YELLOW)
        else:
            if badge is not None:
                badge.configure(text="HUB: BAD CODE", fg=FG_RED)
            if status_lbl is not None:
                status_lbl.configure(
                    text="This hub does not know the fleet's code. Check the Hub URL, or ask your FC.",
                    fg=FG_RED,
                )

    def _refresh_scout_send_status(self, st: dict[str, Any] | None = None) -> None:
        """Derive Send-adjacent status strictly from live queue & beacon state (U13)."""
        lbl = getattr(self, "_lbl_intel_send", None)
        if lbl is None:
            return
        if st is None:
            snap_fn = getattr(getattr(self, "beacon", None), "status_snapshot", None)
            st = snap_fn() if callable(snap_fn) else {}
        state = str(st.get("state") or "")
        in_fleet = st.get("in_fleet")
        last_http = st.get("last_http_status")
        last_err = str(st.get("last_error") or "")

        pending_total = int(st.get("scout_pending_total", 0) or 0)
        if pending_total <= 0 and st.get("has_pending_scout"):
            pending_total = 1
        intel_full = bool(st.get("scout_intel_full", False))
        episode_full = bool(st.get("scout_episode_full", False))
        delivered_seq = int(st.get("scout_delivered_seq", 0) or 0)
        dropped_seq = int(st.get("scout_dropped_seq", 0) or 0)
        dropped_reason = str(
            st.get("scout_dropped_reason")
            or "Unsent scout reports were cleared because you changed fleets."
        )
        expired_count = int(st.get("scout_expired_count", 0) or 0)

        last_delivered = int(getattr(self, "_last_scout_delivered_seq", 0) or 0)
        last_dropped = int(getattr(self, "_last_scout_dropped_seq", 0) or 0)
        last_expired = int(getattr(self, "_last_scout_expired_count", 0) or 0)

        if pending_total > 0:
            if intel_full or episode_full:
                if state == "conflict":
                    reason = "Conflict - waiting for your FC."
                elif state == "closed":
                    reason = "Room closed - waiting for new room."
                elif last_http not in (None, 204) or last_err:
                    reason = "Hub unreachable - retrying."
                elif in_fleet is not True:
                    reason = "Waiting for fleet list."
                else:
                    reason = "Sending now..."
                lbl.configure(
                    text=f"Scout queue is full ({pending_total} waiting). {reason}",
                    fg=FG_ORANGE,
                )
            elif state == "closed":
                lbl.configure(
                    text=f"Room closed - {pending_total} scout report(s) waiting for new room.",
                    fg=FG_ORANGE,
                )
            elif state == "conflict":
                lbl.configure(
                    text=f"Conflict - {pending_total} scout report(s) waiting for FC.",
                    fg=FG_ORANGE,
                )
            elif in_fleet is not True:
                lbl.configure(
                    text=f"Will send once you are on the fleet list ({pending_total} waiting).",
                    fg=FG_ORANGE,
                )
            elif last_http not in (None, 204) or last_err:
                lbl.configure(
                    text=f"Retrying {pending_total} scout report(s)...",
                    fg=FG_ORANGE,
                )
            else:
                lbl.configure(
                    text=f"Sending {pending_total} scout report(s)...",
                    fg=FG_YELLOW,
                )
            return

        if dropped_seq > last_dropped:
            self._last_scout_dropped_seq = dropped_seq
            self._last_scout_expired_count = expired_count
            self._last_scout_delivered_seq = delivered_seq
            lbl.configure(text=dropped_reason, fg=FG_ORANGE)
        elif expired_count > last_expired:
            self._last_scout_expired_count = expired_count
            self._last_scout_delivered_seq = delivered_seq
            lbl.configure(text="Queued scout report(s) expired after 30 min.", fg=FG_ORANGE)
        elif delivered_seq > last_delivered:
            self._last_scout_delivered_seq = delivered_seq
            lbl.configure(text="Sent to FC.", fg=FG_GREEN)
        else:
            try:
                cur_text = str(lbl.cget("text") or "")
            except Exception:
                cur_text = ""
            if cur_text and (
                (state == "linked" and "Not linked" in cur_text)
                or any(marker in cur_text for marker in (
                    "Retrying",
                    "Sending",
                    "Will send",
                    "Room closed",
                    "Conflict",
                    "Scout queue is full",
                    "waiting)",
                ))
            ):
                lbl.configure(text="", fg=FG_DIM)

    def _apply_beacon_status(self, st: dict[str, Any]) -> None:
        state = str(st.get("state") or "idle")
        code = str(st.get("room_code") or "")
        last_err = str(st.get("last_error") or "")
        last_status = st.get("last_http_status")
        src = self.motd_linker.source
        if state == "conflict":
            self._lbl_hub_badge.configure(text="HUB: HOLD", fg=FG_ORANGE)
            self._lbl_beacon_status.configure(
                text=last_err or "Another client is already sending for this pilot. Your FC can switch it.",
                fg=FG_ORANGE,
            )
        elif state == "linked" and code:
            if last_err or (last_status is not None and last_status != 204):
                detail = last_err or f"Temporary issue ({last_status})"
                self._lbl_hub_badge.configure(text="HUB: ERR", fg=FG_ORANGE)
                self._lbl_beacon_status.configure(
                    text=f"Linked ({src}): {code} - {detail}",
                    fg=FG_ORANGE if (last_status in (429, 403) or last_status is None or last_status >= 500) else FG_RED,
                )
            elif st.get("in_fleet") is None:
                self._lbl_hub_badge.configure(text="HUB: ...", fg=FG_YELLOW)
                self._lbl_beacon_status.configure(
                    text="Connecting...",
                    fg=FG_YELLOW,
                )
            elif st.get("in_fleet") is False:
                self._lbl_hub_badge.configure(text="HUB: WAIT", fg=FG_ORANGE)
                self._lbl_beacon_status.configure(
                    text="Not on fleet roster - waiting",
                    fg=FG_ORANGE,
                )
            else:
                self._lbl_hub_badge.configure(text=f"HUB: {code}", fg=FG_GREEN)
                self._lbl_beacon_status.configure(text=f"Linked ({src}): {code}", fg=FG_GREEN)
        elif state == "insecure_url":
            self._lbl_hub_badge.configure(text="HUB: INSECURE", fg=FG_RED)
            self._lbl_beacon_status.configure(
                text=last_err or "Hub URL must use https://", fg=FG_RED
            )
        elif state == "closed":
            self._lbl_hub_badge.configure(text="HUB: CLOSED", fg=FG_ORANGE)
            self._lbl_beacon_status.configure(
                text="Room closed - waiting for a new Fleet MOTD", fg=FG_ORANGE
            )
        elif state == "invalid_code":
            if getattr(self, "_last_linked_from_old_log", False):
                self._lbl_hub_badge.configure(text="HUB: WAIT", fg=FG_YELLOW)
                self._lbl_beacon_status.configure(
                    text="Waiting for Fleet MOTD", fg=FG_YELLOW
                )
            else:
                self._lbl_hub_badge.configure(text="HUB: BAD CODE", fg=FG_RED)
                self._lbl_beacon_status.configure(
                    text="This hub does not know the fleet's code. Check the Hub URL, or ask your FC.",
                    fg=FG_RED,
                )
        elif state == "disabled":
            self._lbl_hub_badge.configure(text="HUB: OFF", fg=FG_DIM)
            self._lbl_beacon_status.configure(text="Beacon disabled", fg=FG_DIM)
        elif state == "no_url":
            self._lbl_hub_badge.configure(text="HUB: NO URL", fg=FG_ORANGE)
            self._lbl_beacon_status.configure(text="Set Hub URL in Settings", fg=FG_ORANGE)
        elif state == "no_pilot":
            self._lbl_hub_badge.configure(text="HUB: NO PILOT", fg=FG_ORANGE)
            self._lbl_beacon_status.configure(text="Set tracked pilot in Settings", fg=FG_ORANGE)
        else:
            self._lbl_hub_badge.configure(text="HUB: WAIT", fg=FG_YELLOW)
            self._lbl_beacon_status.configure(text="Waiting for Fleet MOTD", fg=FG_YELLOW)
        self._lbl_beacon_stats.configure(
            text=f"Sent: {st.get('packets_sent', 0)} | "
                 f"Fail: {st.get('packets_failed', 0)} | "
                 f"Cadence: {st.get('adaptive_interval_ms', 1500)} ms"
        )
        FCToolPilotGUI._refresh_scout_send_status(self, st)

    def _open_inspector(self) -> None:
        if self._inspector_win is not None:
            try:
                if self._inspector_win.winfo_exists():
                    self._inspector_win.deiconify()
                    self._inspector_win.lift()
                    return
            except tk.TclError:
                pass
        win = tk.Toplevel(self.root)
        win.title("Outbound Data Inspector (Read-Only)")
        win.geometry("760x500")
        win.configure(bg=BG_DARK)
        self._inspector_win = win
        txt = tk.Text(win, bg=BG_ENTRY, fg=FG_TEXT, font=("Consolas", 9), relief=tk.RIDGE, bd=1)
        txt.pack(fill=tk.BOTH, expand=True, padx=10, pady=(10, 6))

        def _refresh():
            items = list(reversed(self.beacon.inspect_recent()))
            txt.configure(state=tk.NORMAL)
            txt.delete("1.0", tk.END)
            if not items:
                txt.insert("1.0", "No packets sent yet (beacon is silent while idle).\n")
            for item in items:
                header = f"=== {item['utc']} | HTTP {item['status']} | {item['bytes_gz']} bytes gz ===\n"
                txt.insert(tk.END, header + json.dumps(item["payload"], indent=2) + "\n\n")
            txt.configure(state=tk.DISABLED)

        ttk.Button(win, text="Refresh", style="Dark.TButton", command=_refresh).pack(pady=(0, 8))
        win.bind("<Escape>", lambda e: win.destroy())
        _refresh()

    # -- scout send actions -------------------------------------------------

    def _send_episode_to_fc(self, ep: ie.Episode) -> None:
        include_friendly = bool(
            self.config.get("overview_scan", {}).get("episodes_include_friendly", False)
        )
        ep_to_send = ep
        hostiles = ep.hostiles()
        if not include_friendly:
            ep_to_send = ie.Episode(
                id=ep.id,
                created=ep.created,
                source=ep.source,
                captures=ep.captures,
                pilots=list(hostiles),
                unnamed=list(ep.unnamed),
                status=ep.status,
                note=ep.note,
            )
        payload = hub_protocol.serialize_episode(ep_to_send, system="")
        lbl = getattr(self, "_lbl_intel_send", None)
        if not self.collector.queue_scout_episode(payload):
            if lbl is not None:
                is_full = getattr(self.collector, "is_scout_episode_full", None)
                if callable(is_full) and is_full():
                    FCToolPilotGUI._refresh_scout_send_status(self)
                else:
                    lbl.configure(text="Not linked to a Hub room", fg=FG_ORANGE)
            return
        self.beacon.trigger_flush()
        FCToolPilotGUI._refresh_scout_send_status(self)

    def _send_selected_episode(self) -> None:
        tree = getattr(self, "_intelflow_tree", None)
        store = getattr(self, "_intelflow_store", None)
        if tree is None or store is None:
            return
        sel = tree.selection()
        if not sel:
            return
        item_id = str(sel[0])
        ep_id = item_id[3:] if item_id.startswith("ep:") else item_id
        ep = store.get(ep_id)
        if ep is None:
            parent_id = str(tree.parent(item_id) or "")
            if parent_id:
                parent_ep_id = parent_id[3:] if parent_id.startswith("ep:") else parent_id
                ep = store.get(parent_ep_id)
        if ep is not None:
            self._send_episode_to_fc(ep)

    def _send_quick_intel(self) -> None:
        sys_name = self._scout_sys_var.get().strip()
        summary = self._scout_msg_var.get().strip()
        if not sys_name and not summary:
            return
        lbl = getattr(self, "_lbl_intel_send", None)
        if not self.collector.queue_scout_intel(sys_name, summary, kind="chat"):
            if lbl is not None:
                is_full = getattr(self.collector, "is_scout_intel_full", None)
                if callable(is_full) and is_full():
                    FCToolPilotGUI._refresh_scout_send_status(self)
                else:
                    lbl.configure(text="Not linked to a Hub room", fg=FG_ORANGE)
            return
        self.beacon.trigger_flush()
        self._scout_msg_var.set("")
        FCToolPilotGUI._refresh_scout_send_status(self)

    def _send_paste_intel(self) -> None:
        raw = self._txt_paste.get("1.0", tk.END).strip()
        if not raw:
            return
        sys_name = self._scout_sys_var.get().strip()
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        summary = f"Paste intel ({len(lines)} lines): " + "; ".join(lines[:4])
        lbl = getattr(self, "_lbl_intel_send", None)
        if not self.collector.queue_scout_intel(sys_name, summary[:480], kind="paste"):
            if lbl is not None:
                is_full = getattr(self.collector, "is_scout_intel_full", None)
                if callable(is_full) and is_full():
                    FCToolPilotGUI._refresh_scout_send_status(self)
                else:
                    lbl.configure(text="Not linked to a Hub room", fg=FG_ORANGE)
            return
        self.beacon.trigger_flush()
        FCToolPilotGUI._refresh_scout_send_status(self)

    # -- monitors & event handlers ------------------------------------------

    def _start_monitors(self) -> None:
        logs_path = self.config.get("eve_logs_path", "") or ""
        gamelogs_path = self.config.get("gamelogs_path", "") or ""
        if not gamelogs_path and logs_path:
            try:
                gamelogs_path = eve_paths.gamelogs_dir_for(logs_path) or ""
            except Exception:
                gamelogs_path = ""
        tracked = (self.config.get("tracked_character", "") or "").strip() or None
        channel = str(self.config.get("xup", {}).get("channel_name", "Fleet") or "Fleet")
        self.collector.set_pilot_filter(tracked or "")

        # 1. Shared GamelogMonitor feeding TelemetryCollector (P4: NEVER start when
        # tracked_character is blank so alts can never be attributed; P12: live_only_all=True).
        if not tracked:
            log.info("[pilot] tracked_character is blank; gamelog monitor not started")
        elif gamelogs_path and os.path.isdir(gamelogs_path):
            mon = gamelog_monitor.GamelogMonitor(
                on_event=self.collector.observe_damage_in,
                logs_dir=gamelogs_path,
                state_path=os.path.join(app_path.app_dir(), "pilot_gamelog_state.json"),
                on_decloak=lambda ev: self.collector.observe_decloak(ev, ""),
                on_cyno_active=lambda ev, _lp=logs_path, _tr=tracked: self.collector.observe_cyno_active(
                    ev,
                    _detect_pilot_system(_lp, getattr(ev, "character_name", "") or _tr),
                ),
                on_ewar=self.collector.observe_ewar_in,
                on_damage_out=self.collector.observe_damage_out,
                on_miss=self.collector.observe_miss,
                on_ewar_out=self.collector.observe_ewar_out,
                live_only_all=True,
            )
            mon.set_tracked_characters([tracked])
            mon.start()
            self.gamelog_monitor = mon

        # 2. Shared Fleet ChatMonitor (xup, links, roles, MOTD auto-link)
        if logs_path and os.path.isdir(logs_path):
            cm = chat_monitor.ChatMonitor(
                logs_path=logs_path,
                poll_interval=float(self.config.get("poll_interval_seconds", 1.0) or 1.0),
                channel_filter=channel,
                listener_filter=tracked,
                state_path=os.path.join(app_path.app_dir(), "pilot_chat_state.json"),
            )
            gen = getattr(self, "_monitor_gen", 0)
            cm.on_message(self._on_fleet_chat)
            cm.on_motd(lambda m, _g=gen: self._on_fleet_motd(m, gen=_g))
            self.chat_monitor = cm
            # Startup backfill for links + latest MOTD code
            threading.Thread(
                target=self._startup_chat_backfill,
                args=(logs_path, channel, tracked, gen),
                daemon=True, name="pilot-chat-backfill",
            ).start()
            chat_stop = threading.Event()
            self._chat_stop = chat_stop
            self._chat_thread = threading.Thread(
                target=self._chat_loop, args=(chat_stop, cm, channel, tracked, gen),
                daemon=True, name="pilot-chat-poll",
            )
            self._chat_thread.start()

    def _startup_chat_backfill(
        self,
        logs_path: str,
        channel: str,
        tracked: str | None,
        gen: int | None = None,
    ) -> None:
        def _stale() -> bool:
            return (
                not getattr(self, "_running", True)
                or (gen is not None and gen != getattr(self, "_monitor_gen", gen))
            )

        if _stale():
            return
        try:
            fp = chat_monitor.find_current_session_file(
                logs_path,
                channel,
                tracked,
                exact_channel="Fleet",
                channel_id_prefix="fleet_",
                require_listener=bool(tracked),
            )
            if _stale():
                return
            if fp:
                self._linked_fleet_file = fp
                motd = chat_monitor.read_latest_motd(fp)
                if _stale():
                    return
                if motd is not None:
                    self._current_fleet_channel_id = str(getattr(motd, "channel_id", "") or "").strip()
                    try:
                        is_old = (time.time() - os.path.getmtime(fp)) > _OLD_LOG_AGE_S
                    except OSError:
                        is_old = False
                    if _stale():
                        return
                    if gen is None:
                        self._on_fleet_motd(motd, filepath=fp, from_old_log=is_old)
                    else:
                        self._on_fleet_motd(motd, filepath=fp, from_old_log=is_old, gen=gen)
        except Exception:
            log.warning("[pilot] MOTD backfill failed", exc_info=True)
        if _stale():
            return
        try:
            chat_monitor.backfill_current_session(
                logs_path, channel, tracked,
                lambda msg: None if _stale() else self._charge_tracker.record(msg.sender, msg.message),
                exact_channel="Fleet",
                channel_id_prefix="fleet_",
                require_listener=bool(tracked),
            )
            if _stale():
                return
            self._post_ui(self._refresh_links_ui)
        except Exception:
            log.warning("[pilot] links backfill failed", exc_info=True)

    def _chat_loop(
        self,
        stop: threading.Event,
        cm: chat_monitor.ChatMonitor,
        channel: str = "Fleet",
        tracked: str | None = None,
        gen: int | None = None,
    ) -> None:
        if gen is not None and gen != getattr(self, "_monitor_gen", gen):
            return
        prev_fp = str(self._linked_fleet_file or "")
        prev_size = -1
        last_motd_probe_at = 0.0
        if prev_fp:
            try:
                prev_size = os.path.getsize(prev_fp)
            except OSError:
                prev_size = -1
        while not stop.is_set():
            if gen is not None and gen != getattr(self, "_monitor_gen", gen):
                return
            try:
                cm.poll()
                if gen is not None and gen != getattr(self, "_monitor_gen", gen):
                    return
                # P5/S17: detect rollover or resumed chat growth on a quiet Fleet session file.
                pinned = cm.pinned_session_file(channel, tracked)
                if pinned is not None:
                    fp, ch_id = pinned
                    cur_size = -1
                    if fp:
                        try:
                            cur_size = os.path.getsize(fp)
                        except OSError:
                            cur_size = -1
                    if fp and fp != self._linked_fleet_file:
                        old_fp = self._linked_fleet_file
                        self._linked_fleet_file = fp
                        prev_fp = fp
                        prev_size = cur_size
                        last_motd_probe_at = 0.0
                        self._current_fleet_channel_id = str(ch_id or "").strip()
                        if ch_id and ch_id.startswith("fleet_"):
                            latest = chat_monitor.read_latest_motd(fp)
                            if latest is not None:
                                if gen is None:
                                    self._on_fleet_motd(latest, filepath=fp, from_old_log=False)
                                else:
                                    self._on_fleet_motd(latest, filepath=fp, from_old_log=False, gen=gen)
                            elif old_fp and self.motd_linker.source == "motd":
                                log.info("[pilot] new Fleet session without code; auto-unlinking")
                                self.motd_linker.clear_auto()
                                self.beacon.unlink()
                    elif fp and ch_id and ch_id.startswith("fleet_"):
                        if prev_fp != fp:
                            prev_fp = fp
                            prev_size = cur_size
                            last_motd_probe_at = 0.0
                        elif prev_size >= 0 and cur_size > prev_size:
                            prev_size = cur_size
                            now_m = time.monotonic()
                            if not self.motd_linker.effective_code and (now_m - last_motd_probe_at) >= 15.0:
                                last_motd_probe_at = now_m
                                latest = chat_monitor.read_latest_motd(fp)
                                if latest is not None:
                                    if gen is None:
                                        self._on_fleet_motd(latest, filepath=fp)
                                    else:
                                        self._on_fleet_motd(latest, filepath=fp, gen=gen)
                        elif prev_size < 0 and cur_size >= 0:
                            prev_size = cur_size
                        if (
                            not self.motd_linker.effective_code
                            and FCToolPilotGUI._prune_expired_refused_codes(self)
                        ):
                            last_motd_probe_at = time.monotonic()
                            latest = chat_monitor.read_latest_motd(fp)
                            if latest is not None:
                                if gen is None:
                                    self._on_fleet_motd(latest, filepath=fp)
                                else:
                                    self._on_fleet_motd(latest, filepath=fp, gen=gen)
            except Exception:
                log.warning("[pilot] chat poll failed", exc_info=True)
            stop.wait(1.0)

    def _on_fleet_motd(
        self,
        motd: chat_monitor.MotdEvent,
        filepath: str | None = None,
        *,
        from_old_log: bool = False,
        gen: int | None = None,
    ) -> None:
        if gen is not None and gen != getattr(self, "_monitor_gen", gen):
            return
        # P8: reject non-Fleet or non-fleet_* player channels.
        if not _is_real_fleet_motd(motd):
            log.warning("[pilot] ignoring non-Fleet MOTD channel=%r id=%r",
                        getattr(motd, "channel", ""), getattr(motd, "channel_id", ""))
            return
        # S17: do NOT reject quiet fleet logs by mtime; let Hub 410 / X-FCT-In-Fleet decide.
        # Still fail closed if an event without filepath conflicts with the pinned fleet channel.
        fp = filepath or str(getattr(motd, "filepath", "") or "")
        motd_ch_id = str(getattr(motd, "channel_id", "") or "").strip()
        if not fp and self.chat_monitor is not None:
            try:
                cfg = getattr(self, "config", None) or {}
                ch = str(cfg.get("xup", {}).get("channel_name", "Fleet") or "Fleet")
                tr = (cfg.get("tracked_character", "") or "").strip() or None
                pinned = self.chat_monitor.pinned_session_file(ch, tr)
                if pinned:
                    _pin_fp, pin_ch_id = pinned
                    if motd_ch_id and str(pin_ch_id or "").strip() != motd_ch_id:
                        log.info(
                            "[pilot] ignoring Fleet MOTD without filepath (channel_id=%r != pinned %r)",
                            motd_ch_id, pin_ch_id,
                        )
                        return
            except Exception:
                pass
        closed_set = getattr(self, "_closed_motd_codes", None)
        extracted = hub_protocol.extract_member_code(
            str(getattr(motd, "text", "") or ""),
            prefix=self.motd_linker.prefix,
        )
        if not extracted:
            snap_fn = getattr(getattr(self, "beacon", None), "status_snapshot", None)
            if callable(snap_fn) and str(snap_fn().get("state") or "") == "invalid_code":
                clear_fn = getattr(self.beacon, "clear_invalid_code", None)
                if callable(clear_fn):
                    clear_fn()
        if extracted and closed_set and extracted in closed_set:
            log.info("[pilot] ignoring closed Fleet MOTD code %s", extracted)
            return
        if extracted and FCToolPilotGUI._is_refused_motd_code(self, extracted):
            log.info("[pilot] ignoring refused Fleet MOTD code %s", extracted)
            return
        action, code = self.motd_linker.observe_motd(motd)
        if action in ("linked", "changed"):
            self._last_linked_from_old_log = bool(from_old_log)
            self._current_fleet_channel_id = motd_ch_id
            log.info("[pilot] MOTD auto-link %s -> %s", action, code)
            self.beacon.link_code(code, from_motd=True, fleet_channel_id=motd_ch_id)
        elif action == "unlinked":
            self._last_linked_from_old_log = False
            log.info("[pilot] MOTD auto-unlink")
            self.beacon.unlink()

    def _on_fleet_chat(self, msg: chat_monitor.ChatMessage) -> None:
        if msg.sender.strip().lower() == "eve system":
            return
        self._xup_counter.process_message(msg)
        if self._charge_tracker.record(msg.sender, msg.message):
            self._post_ui(self._refresh_links_ui)
        self._match_role_callout(msg)

    def _match_role_callout(self, msg: chat_monitor.ChatMessage) -> None:
        text = str(msg.message or "").strip()
        if not text or "?" in text:
            return
        low = text.casefold()
        tokens = low.split()
        first = tokens[0] if tokens else ""
        matched_role = ""
        for _label, letter, title, _cap in role_presets.default_presets(self.config):
            lt = str(letter or "").strip().casefold()
            tt = str(title or "").strip().casefold()
            if lt and (first == lt or (first.startswith(lt) and len(first) <= len(lt) + 1 and first[len(lt):].isascii() and first[len(lt):].isdigit())):
                matched_role = str(title)
                break
            if tt and (first == tt or low.startswith(tt + " ")):
                matched_role = str(title)
                break
        if matched_role:
            pilot = str(msg.sender or "").strip()
            if pilot:
                self._post_ui(self._upsert_role_row, matched_role, pilot, text[:160])

    def _upsert_role_row(self, role: str, pilot: str, note: str) -> None:
        tree = getattr(self, "_role_tree", None)
        if tree is None:
            return
        key = (role.casefold(), pilot.casefold())
        iid = self._role_seen_keys.get(key)
        if iid and tree.exists(iid):
            tree.item(iid, values=(role, pilot, note))
            return
        if len(self._role_seen_keys) >= 200:
            oldest_key = next(iter(self._role_seen_keys))
            old_iid = self._role_seen_keys.pop(oldest_key)
            if tree.exists(old_iid):
                tree.delete(old_iid)
        iid = tree.insert("", 0, values=(role, pilot, note))
        self._role_seen_keys[key] = iid

    def _clear_roles(self) -> None:
        tree = getattr(self, "_role_tree", None)
        if tree is not None:
            for iid in tree.get_children():
                tree.delete(iid)
        self._role_seen_keys.clear()

    def _refresh_xup_ui(self, state) -> None:
        cnt = getattr(state, "count", 0)
        thr = self._xup_counter.threshold
        color = FG_GREEN if getattr(state, "ready", False) else FG_TEXT
        self._lbl_xup.configure(text=f"{cnt} / {thr}", fg=color)

    def _preview_cfg(self) -> dict[str, Any]:
        return self.config.setdefault("preview", {})

    def _on_cyno_toggle(self) -> None:
        if getattr(self, "_cyno_is_up", False):
            self._set_cyno_state(False)
        else:
            self._set_cyno_state(True)

    def _set_cyno_state(self, up: bool, *, emit_event: bool = True) -> None:
        after_id = getattr(self, "_cyno_reset_after", None)
        root = getattr(self, "root", None)
        if after_id is not None and root is not None:
            try:
                root.after_cancel(after_id)
            except Exception:
                pass
            self._cyno_reset_after = None

        self._cyno_is_up = bool(up)
        btn = getattr(self, "_btn_cyno", None)
        if btn is not None:
            try:
                btn.configure(text="Cyno down" if self._cyno_is_up else "Cyno up")
            except Exception:
                pass

        if emit_event:
            col = getattr(self, "collector", None)
            if col is not None and not col.is_active():
                self._cyno_is_up = False
                if btn is not None:
                    try:
                        btn.configure(text="Cyno up")
                    except Exception:
                        pass
                return
            logs_path = str(self.config.get("eve_logs_path", "") or "")
            pilot_name = str(self.config.get("tracked_character", "") or "").strip()
            fallback_sys = str(getattr(self, "_current_system_name", "") or "")
            want_up = self._cyno_is_up

            def _emit_cyno() -> None:
                sys_name = _detect_pilot_system(logs_path, pilot_name) or fallback_sys
                queued = False
                if col is not None and hasattr(col, "observe_manual_cyno"):
                    queued = bool(col.observe_manual_cyno(want_up, system=sys_name))
                if queued:
                    wake = getattr(getattr(self, "beacon", None), "trigger_flush", None)
                    if callable(wake):
                        wake()
                elif want_up:
                    self._post_ui(self._revert_cyno_button)

            if root is not None:
                threading.Thread(
                    target=_emit_cyno, daemon=True, name="pilot-cyno-toggle"
                ).start()
            else:
                _emit_cyno()

        if self._cyno_is_up and root is not None:
            self._cyno_reset_after = root.after(
                int(telemetry_collector.CYNO_DEDUPE_WINDOW_S * 1000),
                lambda: self._set_cyno_state(False, emit_event=True),
            )

    def _revert_cyno_button(self) -> None:
        after_id = getattr(self, "_cyno_reset_after", None)
        root = getattr(self, "root", None)
        if after_id is not None and root is not None:
            try:
                root.after_cancel(after_id)
            except Exception:
                pass
            self._cyno_reset_after = None
        self._cyno_is_up = False
        btn = getattr(self, "_btn_cyno", None)
        if btn is not None:
            try:
                btn.configure(text="Cyno up")
            except Exception:
                pass

    def _reset_xup(self) -> None:
        self._xup_counter.reset()
        self._refresh_xup_ui(self._xup_counter.state)

    def _show_tooltip(self, event, text: str) -> None:
        self._hide_tooltip()
        root = getattr(self, "root", None)
        if root is None or not text:
            return
        tip = tk.Toplevel(root)
        self._tooltip = tip
        tip.wm_overrideredirect(True)
        lbl = tk.Label(
            tip, text=text, font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL,
            borderwidth=1, relief=tk.SOLID, padx=4, pady=2,
            wraplength=420, justify=tk.LEFT,
        )
        lbl.pack()
        tip.update_idletasks()
        tw, th = tip.winfo_reqwidth(), tip.winfo_reqheight()
        sw, sh = tip.winfo_screenwidth(), tip.winfo_screenheight()
        x = min(max(0, getattr(event, "x_root", 0) + 12), max(0, sw - tw - 4))
        y = min(max(0, getattr(event, "y_root", 0) + 16), max(0, sh - th - 4))
        tip.wm_geometry(f"+{x}+{y}")

    def _hide_tooltip(self) -> None:
        tip = getattr(self, "_tooltip", None)
        if tip is not None:
            try:
                tip.destroy()
            except Exception:
                pass
            self._tooltip = None

    def _clear_links(self) -> None:
        self._charge_tracker.clear()
        self._refresh_links_ui()

    def _refresh_links_ui(self) -> None:
        strip = getattr(self, "_booster_strip", None)
        pilots_frame = getattr(self, "_links_pilots_frame", None)
        if strip is None or pilots_frame is None:
            return
        snap = self._charge_tracker.snapshot()
        cov = self._charge_tracker.coverage()
        breakdown = burst_ui.build_pilot_breakdown(snap)
        icons_small = getattr(self, "_burst_icons_small", {}) or {}

        self._links_coverage_tips = burst_ui.render_coverage_strip(
            strip,
            cov,
            icons_small,
            show_tooltip=self._show_tooltip,
            hide_tooltip=self._hide_tooltip,
            bg=BG_PANEL,
            fg_text=FG_TEXT,
            fg_green=FG_GREEN,
            fg_red=FG_RED,
            fg_accent=FG_ACCENT,
            fg_dim=FG_DIM,
            pilot_breakdown=breakdown,
            empty_text="No links posted yet",
        )

        for w in pilots_frame.winfo_children():
            w.destroy()
        self._links_row_tips = {}
        if not snap:
            return
        rows = command_bursts.build_pilot_rows(snap, {}, lambda _tid: None)
        for prow in rows:
            rf = tk.Frame(pilots_frame, bg=BG_PANEL)
            rf.pack(anchor=tk.W, fill=tk.X, pady=(1, 0))
            tk.Label(
                rf, text=prow.name, font=("Consolas", 8),
                fg=FG_GREEN, bg=BG_PANEL, anchor=tk.W,
            ).pack(side=tk.LEFT)
            self._links_row_tips[prow.name] = burst_ui.render_pilot_burst_cells(
                rf,
                prow,
                icons_small,
                show_tooltip=self._show_tooltip,
                hide_tooltip=self._hide_tooltip,
                bg=BG_PANEL,
                fg_text=FG_TEXT,
                fg_yellow=FG_YELLOW,
                show_verdict=False,
            )

    @staticmethod
    def _stop_monitor_bundle(stop_ev, thread, chat_mon, game_mon) -> None:
        if stop_ev is not None:
            stop_ev.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        if chat_mon is not None:
            try:
                chat_mon.stop()
            except Exception:
                pass
        if game_mon is not None:
            try:
                game_mon.stop()
            except Exception:
                pass

    def _detach_and_stop_monitors_async(self, on_done=None) -> None:
        """Detach current monitors on Tk thread and stop them in background (R24, S27)."""
        stop_ev = self._chat_stop
        thread = self._chat_thread
        chat_mon = self.chat_monitor
        game_mon = self.gamelog_monitor
        self._chat_stop = None
        self._chat_thread = None
        self.chat_monitor = None
        self.gamelog_monitor = None

        stopping = getattr(self, "_stopping_threads", None)
        if stopping is None:
            stopping = []
            self._stopping_threads = stopping
        stopping[:] = [t for t in stopping if t.is_alive()]
        prev_stops = list(stopping)

        if not prev_stops and not any(x is not None for x in (stop_ev, thread, chat_mon, game_mon)):
            if on_done is not None:
                on_done()
            return

        def _stop_and_notify() -> None:
            for prev in prev_stops:
                if prev.is_alive():
                    prev.join(timeout=5.0)
            self._stop_monitor_bundle(stop_ev, thread, chat_mon, game_mon)
            if on_done is not None:
                self._post_ui(on_done)

        t = threading.Thread(
            target=_stop_and_notify,
            daemon=True,
            name="pilot-monitors-stop",
        )
        stopping.append(t)
        t.start()

    def _stop_monitors(self) -> None:
        stop_ev = self._chat_stop
        thread = self._chat_thread
        chat_mon = self.chat_monitor
        game_mon = self.gamelog_monitor
        self._chat_stop = None
        self._chat_thread = None
        self.chat_monitor = None
        self.gamelog_monitor = None
        self._stop_monitor_bundle(stop_ev, thread, chat_mon, game_mon)

    # -- shutdown -----------------------------------------------------------

    def shutdown(self) -> None:
        self._running = False
        try:
            self._ovscan_shutdown()
        except Exception:
            pass
        self._stop_monitors()
        try:
            self.beacon.stop()
        except Exception:
            pass
        if self._map_tab_obj is not None:
            try:
                self._map_tab_obj.save_state()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass

    @single_instance.guard_close
    def _on_close(self) -> None:
        after_id = getattr(self, "_cyno_reset_after", None)
        if after_id is not None and getattr(self, "root", None) is not None:
            try:
                self.root.after_cancel(after_id)
            except Exception:
                pass
            self._cyno_reset_after = None
        self.shutdown()

    def run(self) -> None:
        self.root.mainloop()


def main() -> int:
    # P14: isolate FCToolPilot single-instance lock from FCTool so both run side-by-side.
    os.environ.setdefault(single_instance.SCOPE_ENV, "pilot")
    os.environ.setdefault("FCTOOL_LOG_FILE", "pilot.log")
    global log
    log = app_log.get_logger("pilot", filename="pilot.log")
    app_log.install_exception_hooks()
    if not single_instance.claim():
        return 0
    try:
        app = FCToolPilotGUI()
        single_instance.publish_window(getattr(app, "root", None))
        app.run()
        return 0
    finally:
        single_instance.release()


if __name__ == "__main__":
    raise SystemExit(main())
