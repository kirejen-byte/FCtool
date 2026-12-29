"""FCToolPilot - Lightweight Fleet Member Client for FCToolHub.

Preserves:
- FCPreview (native DWM/X11 thumbnails, hotkeys, damage flash, EWAR icons)
- Role Tracking & Command-Burst Links Coverage (plus X-up counter)
- Optional Intelligence tab (default OFF; reuses local PP-OCRv6 overview_scan,
  intel_episodes, intel_paste, cyno_check + 1-click & auto Send to FC)
- Optional Navigation/Map tab (default OFF; strictly lazy-loaded so pygame is
  never imported when OFF)
- Optional EVE login in the top bar (multi-character, 5 minimal read-only
  scopes: location, ship type, online, implants, assets for local alerts only;
  the Hub only ever receives a separate online-status-only proof of identity;
  zero ESI needed for previews, telemetry, or local OCR scout captures)
- Always-visible Characters tab ("Save my implants" + "Watch my ozone & fuel"
  with staging system override and per-character scope status)
- Pilot Fleet Command Line (xup, range, help, fcmap, intel — excludes FC-only
  refit and form)
- Hub Beacon (POST /v1/ingest, silent while idle, adaptive
  cadence, automatic multi-line MOTD MC... code detection, manual code fallback,
  and live Outbound Data Inspector). It also shows short messages from your FC.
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
import math
import queue
import secrets
import textwrap
import threading
import time
import tkinter as tk
import zlib
from collections import OrderedDict, deque
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from tkinter import filedialog, font as tkfont, ttk
from typing import Any

# Match FCTool's GIL switch interval before heavy imports.
sys.setswitchinterval(0.0005)

import app_io
import app_log
import app_path
import autocomplete
import beacon_client
import burst_ui
import charge_tracker
import links_ledger
import chat_monitor
import client_toast
import command_bursts
import damage_flash
import eve_account
import eve_client_tracker
import eve_paths
import ewar_state
import fc_toast_helper
import fcmap_command
import gamelog_monitor
import help_command
import hotkey_service
import hub_protocol
import implant_reminder
import intel_episodes as ie
import intel_flow_wiring
import intel_report_builder
import member_link
import motd_autolink
import overview_scan_wiring
import ozone_watch
import pilot_char_checks
import preview_band
import preview_layout
import preview_tile
import preview_wiring
import range_check
import role_presets
import role_signup
import self_update
import settings_fleet_cmdline
import single_instance
import ui_helpers
import update_check
import x11_thumbs
import system_coords
import telemetry_collector
import xup_counter
from update_dialog import UpdateDialog
from ui_helpers import (
    attach_tooltip,
    make_color_swatch,
    normalize_hex_color,
    update_tooltip,
)
from ui_theme import (
    BG_DARK,
    BG_ENTRY,
    BG_PANEL,
    BG_SELECT,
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

PILOT_VERSION = "0.3.0"
SHOW_CYNO_BUTTON = False
PILOT_CONFIG_NAME = "pilot_config.json"
PILOT_EPISODES_NAME = "pilot_intel_episodes.json"
PILOT_CMD_STATE_NAME = "pilot_chat_state_cmd.json"
PILOT_BEACON_TOKENS_NAME = "pilot_beacon_tokens.json"
PILOT_EVE_SSO_NAME = "pilot_eve_sso.json"
_FLEET_LOG_MAX_IDLE_S = 2 * 3600
_OLD_LOG_AGE_S = member_link.OLD_FLEET_LOG_AGE_S
_QUIET_FLEET_LOG_S = 1800.0
_UNSET = object()


def _place_tooltip_xy(
    mx: int,
    my: int,
    tw: int,
    th: int,
    bounds: tuple[int, int, int, int],
    *,
    dx: int = 12,
    dy: int = 16,
    pad: int = 4,
) -> tuple[int, int]:
    """Place a tooltip of size ``(tw, th)`` inside ``bounds`` near ``(mx, my)``.

    Prefers right/below the cursor; flips left/above when there is no room so
    the popup never covers the cursor (which causes flicker) and supports
    monitors with negative coordinates.
    """
    l, t, r, b = (int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3]))
    lo_x = l + pad
    hi_x = r - pad - tw
    x_right = max(lo_x, mx + dx)
    if x_right + tw <= r - pad:
        x = x_right
    else:
        x_left = min(hi_x, mx - dx - tw)
        if x_left >= lo_x:
            x = x_left
        else:
            x = ui_helpers._clamp_into(mx + dx, lo_x, hi_x)

    lo_y = t + pad
    hi_y = b - pad - th
    y_below = max(lo_y, my + dy)
    if y_below + th <= b - pad:
        y = y_below
    else:
        y_above = min(hi_y, my - dy - th)
        if y_above >= lo_y:
            y = y_above
        else:
            y = ui_helpers._clamp_into(my + dy, lo_y, hi_y)
    return (int(x), int(y))


def _is_old_fleet_log(fp: str | None) -> bool:
    return member_link.is_old_fleet_log(fp, _OLD_LOG_AGE_S)
_MOTD_MISSING_HELP_AFTER_S = 30.0
_MOTD_MISSING_HELP_TEXT = (
    "EVE hasn't logged the MOTD yet. Type the code below, or ask your FC to set the MOTD again."
)
_MOTD_NO_CODE_TEXT = "This fleet has no hub code. Nothing to do, or ask your FC."
_MAX_SEEN_EVERYONE_MSG_IDS = 256
_MAX_FC_MESSAGE_HISTORY = 10
_FC_MESSAGE_TOAST_SECONDS = 10.0


_PEER_MOTD_EMPTY_CACHE: dict[str, tuple[int, float]] = {}
_PEER_MOTD_MAX_OPENS = 16


def _read_fleet_channel_id_header(filepath: str) -> str:
    """Read the ``Channel ID:`` header line via ``chat_monitor._header_meta``."""
    try:
        meta = chat_monitor._header_meta(filepath)
        if isinstance(meta, (tuple, list)) and len(meta) >= 3:
            ch_id = str(meta[2] or "").strip()
            if ch_id:
                return ch_id
    except Exception:
        pass
    try:
        with open(filepath, "rb") as fh:
            raw = fh.read(4096)
    except OSError:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="ignore")
    elif b"\x00" in raw[:64]:
        text = raw.decode("utf-16-le", errors="ignore")
    else:
        text = raw.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        if line.strip().lower().startswith("channel id:"):
            return line.split(":", 1)[1].strip()
    return ""


def _find_peer_fleet_motd(
    logs_path: str,
    channel_id: str,
    *,
    exclude_file: str = "",
    max_idle_s: float = _FLEET_LOG_MAX_IDLE_S,
):
    """Look for a MOTD in another current Fleet log with the EXACT same ``channel_id``.

    Returns the newest ``MotdEvent`` found, or ``None``. Never reads a log with
    a different Channel ID, skips cloud placeholders, and caps opened files.
    """
    want_ch = str(channel_id or "").strip()
    if not logs_path or not os.path.isdir(logs_path) or not want_ch.lower().startswith("fleet_"):
        return None
    want_cf = want_ch.casefold()
    excl = os.path.normcase(os.path.abspath(exclude_file)) if exclude_file else ""
    cutoff = time.time() - float(max_idle_s)
    cloud_mask = int(getattr(chat_monitor, "_CLOUD_PLACEHOLDER_ATTRS", 0) or 0)
    candidates: list[tuple[float, int, str]] = []
    try:
        with os.scandir(logs_path) as it:
            for entry in it:
                try:
                    nm = entry.name
                    if not nm.lower().startswith("fleet") or not nm.lower().endswith(".txt"):
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    full = entry.path
                    if excl and os.path.normcase(os.path.abspath(full)) == excl:
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if cloud_mask and (getattr(st, "st_file_attributes", 0) & cloud_mask):
                        continue
                    if st.st_mtime >= cutoff:
                        candidates.append((st.st_mtime, st.st_size, full))
                except OSError:
                    continue
    except OSError:
        return None
    candidates.sort(key=lambda tup: tup[0], reverse=True)
    opened = 0
    for mt, sz, full in candidates:
        if opened >= _PEER_MOTD_MAX_OPENS:
            break
        cached = _PEER_MOTD_EMPTY_CACHE.get(full)
        if cached == (sz, mt):
            continue
        opened += 1
        if _read_fleet_channel_id_header(full).casefold() != want_cf:
            continue
        motd = chat_monitor.read_latest_motd(full)
        if motd is not None:
            _PEER_MOTD_EMPTY_CACHE.pop(full, None)
            return motd
        _PEER_MOTD_EMPTY_CACHE[full] = (sz, mt)
    return None


def _retag_motd_for_listener(motd, listener: str, channel_id: str):
    """Return a MotdEvent attributed to ``listener`` with ``channel_id``."""
    return chat_monitor.MotdEvent(
        timestamp=getattr(motd, "timestamp", datetime.now()),
        channel=getattr(motd, "channel", "Fleet") or "Fleet",
        text=str(getattr(motd, "text", "") or ""),
        raw_lines=list(getattr(motd, "raw_lines", ()) or ()),
        channel_id=str(channel_id or getattr(motd, "channel_id", "") or ""),
        listener=str(listener or ""),
    )
_REFUSED_CODE_TTL_S = 600.0
_GAMELOG_DISCOVERY_MAX_FILES = 200
_GAMELOG_DISCOVERY_MAX_AGE_DAYS = 30
_CHATLOG_DISCOVERY_MAX_AGE_DAYS = 7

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


def format_paste_intel_summary(
    raw: str, max_len: int = hub_protocol.MAX_TEXT_LEN
) -> tuple[str, int, int]:
    """Pack as many paste lines as fit within *max_len*.

    Returns ``(summary, lines_sent, total_lines)``. When lines do not all fit,
    ends with ``" (+M more)"`` so both sides see how many are missing.
    """
    lines: list[str] = []
    for ln in str(raw or "").splitlines():
        clean = " ".join(ln.replace("\r", " ").replace("\t", " ").split())
        if clean:
            lines.append(clean)
    total = len(lines)
    if total == 0:
        return ("", 0, 0)
    header = f"Paste, {total} line: " if total == 1 else f"Paste, {total} lines: "
    best_summary = ""
    best_sent = 0
    for k in range(1, total + 1):
        body = "; ".join(lines[:k])
        suffix = f" (+{total - k} more)" if k < total else ""
        cand = f"{header}{body}{suffix}"
        if len(cand) <= max_len:
            best_summary = cand
            best_sent = k
        else:
            break
    if best_sent == 0:
        suffix = f" (+{total - 1} more)" if total > 1 else ""
        room = max(0, max_len - len(header) - len(suffix))
        if room > 1:
            part = lines[0][: room - 1].rstrip() + "…"
        else:
            part = lines[0][:room]
        best_summary = (header + part + suffix)[:max_len]
        best_sent = 1
    return (best_summary, best_sent, total)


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
            max_age_s=86400.0,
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
        """PKCE EVE SSO login with the 5 minimal read-only pilot scopes.

        The login can read location, ship, online status, active implants, and
        assets for local alerts only. The full token stays inside FCToolPilot;
        the Hub never receives assets, implants, or location access — only a
        separate downscoped ``esi-location.read_online.v1`` proof of identity.
        """

        def __init__(self, *args, **kwargs):
            self._hub_access_token: str | None = None
            self._hub_expires_at: datetime | None = None
            self._hub_refresh_failed_at: float | None = None
            self._hub_refresh_backoff: float = 0.0
            super().__init__(*args, **kwargs)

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
                self._hub_access_token = None
                self._hub_expires_at = None
                self._hub_refresh_failed_at = None
                self._hub_refresh_backoff = 0.0
                self._character_id = None
                self._character_name = None
                self._code_verifier = None
                if hasattr(self, "_clear_refresh_backoff"):
                    self._clear_refresh_backoff()

        def _in_hub_refresh_backoff(self) -> bool:
            failed_at = getattr(self, "_hub_refresh_failed_at", None)
            if failed_at is None:
                return False
            delay = getattr(self, "_hub_refresh_backoff", 0.0) or 0.0
            return time.monotonic() - failed_at < delay

        def _note_hub_refresh_failure(self) -> None:
            prev = getattr(self, "_hub_refresh_backoff", 0.0) or 0.0
            delay = (
                self._REFRESH_BACKOFF_FIRST
                if prev <= 0
                else min(prev * 2, self._REFRESH_BACKOFF_MAX)
            )
            self._hub_refresh_backoff = delay
            self._hub_refresh_failed_at = time.monotonic()

        def _clear_hub_refresh_backoff(self) -> None:
            self._hub_refresh_failed_at = None
            self._hub_refresh_backoff = 0.0

        def get_hub_identity_jwt(self) -> str:
            """Return a cached downscoped Hub JWT (``esi-location.read_online.v1`` only).

            Requests a separate access token from EVE SSO with
            ``scope=esi-location.read_online.v1`` without ever overwriting the
            full 5-scope ``_access_token`` / ``_expires_at``. Persists any
            rotated ``refresh_token``. Degrades cleanly to ``""`` on failure,
            backoff, or if the returned JWT contains any extra scope or cannot
            be decoded. Must NOT be called on the Tk main thread.
            """
            margin = timedelta(seconds=5)
            now = datetime.now(timezone.utc)
            hub_tok = getattr(self, "_hub_access_token", None)
            hub_exp = getattr(self, "_hub_expires_at", None)
            if hub_tok and hub_exp and now + margin < hub_exp:
                return (
                    hub_tok
                    if pilot_char_checks.is_allowed_hub_identity_jwt(hub_tok)
                    else ""
                )
            full_tok = getattr(self, "_access_token", None)
            full_exp = getattr(self, "_expires_at", None)
            if (
                isinstance(full_tok, str)
                and full_tok
                and full_exp
                and now + margin < full_exp
                and pilot_char_checks.is_allowed_hub_identity_jwt(full_tok)
            ):
                return full_tok.strip()

            with self._refresh_lock:
                now = datetime.now(timezone.utc)
                hub_tok = getattr(self, "_hub_access_token", None)
                hub_exp = getattr(self, "_hub_expires_at", None)
                if hub_tok and hub_exp and now + margin < hub_exp:
                    return (
                        hub_tok
                        if pilot_char_checks.is_allowed_hub_identity_jwt(hub_tok)
                        else ""
                    )
                full_tok = getattr(self, "_access_token", None)
                full_exp = getattr(self, "_expires_at", None)
                if (
                    isinstance(full_tok, str)
                    and full_tok
                    and full_exp
                    and now + margin < full_exp
                    and pilot_char_checks.is_allowed_hub_identity_jwt(full_tok)
                ):
                    return full_tok.strip()
                if not self._refresh_token:
                    return ""
                if self._in_hub_refresh_backoff():
                    return ""

                headers = {"Content-Type": "application/x-www-form-urlencoded"}
                data = {
                    "grant_type": "refresh_token",
                    "refresh_token": self._refresh_token,
                    "client_id": self.client_id,
                    "scope": pilot_char_checks.HUB_IDENTITY_SCOPE,
                }
                try:
                    resp = self._session.post(
                        esi_auth.SSO_TOKEN_URL,
                        headers=headers,
                        data=data,
                        timeout=15,
                    )
                except Exception as exc:
                    log.warning(
                        "[pilot] downscoped Hub JWT refresh failed: %s",
                        type(exc).__name__,
                    )
                    self._hub_access_token = None
                    self._hub_expires_at = None
                    self._note_hub_refresh_failure()
                    return ""

                if not resp.ok:
                    log.warning(
                        "[pilot] downscoped Hub JWT refresh returned HTTP %d",
                        resp.status_code,
                    )
                    self._hub_access_token = None
                    self._hub_expires_at = None
                    self._note_hub_refresh_failure()
                    return ""

                try:
                    body = resp.json()
                except Exception as exc:
                    log.warning(
                        "[pilot] downscoped Hub JWT response parse error: %s",
                        type(exc).__name__,
                    )
                    self._hub_access_token = None
                    self._hub_expires_at = None
                    self._note_hub_refresh_failure()
                    return ""

                # Persist rotated refresh_token immediately so the full login
                # remains valid even if the access token fails the scope guard.
                new_rt = body.get("refresh_token") if isinstance(body, dict) else None
                if isinstance(new_rt, str) and new_rt and new_rt != self._refresh_token:
                    self._refresh_token = new_rt
                    try:
                        self._save_tokens()
                    except Exception:
                        log.warning(
                            "[pilot] failed to persist rotated refresh token",
                            exc_info=True,
                        )

                candidate = body.get("access_token") if isinstance(body, dict) else None
                if not isinstance(candidate, str) or not pilot_char_checks.is_allowed_hub_identity_jwt(candidate):
                    log.warning(
                        "[pilot] rejecting Hub identity JWT (extra or undecodable scopes)"
                    )
                    self._hub_access_token = None
                    self._hub_expires_at = None
                    self._note_hub_refresh_failure()
                    return ""

                clean = candidate.strip()
                expires_in = int((body.get("expires_in", 1199) if isinstance(body, dict) else 1199) or 1199)
                self._hub_access_token = clean
                self._hub_expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
                self._clear_hub_refresh_backoff()
                return clean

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

        def _load_tokens(self, *, defer_refresh: bool = False):
            """Load DPAPI-encrypted EVE credentials (migrating legacy plaintext) (S29)."""
            del defer_refresh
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

            # NET-4: cancel any waiting login callback on this port and keep result per server.
            esi_auth.cancel_active_callback_server(self.callback_port)
            try:
                server = HTTPServer(("127.0.0.1", self.callback_port), esi_auth._CallbackHandler)
            except OSError:
                if on_complete:
                    on_complete(False, f"Port {self.callback_port} is already in use.")
                return
            server._auth_result = {"code": None, "state": None, "error": None}
            server._cancelled = False
            with esi_auth._CALLBACK_SERVERS_LOCK:
                esi_auth._ACTIVE_CALLBACK_SERVERS[self.callback_port] = server

            params = {
                "response_type": "code",
                "redirect_uri": self.callback_url,
                "client_id": self.client_id,
                "scope": " ".join(pilot_char_checks.PILOT_EVE_SCOPES),
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
            webbrowser.open(f"{esi_auth.SSO_AUTH_URL}?{urlencode(params)}")

            server.timeout = 120
            try:
                server.handle_request()
            except Exception:
                pass
            finally:
                with esi_auth._CALLBACK_SERVERS_LOCK:
                    if esi_auth._ACTIVE_CALLBACK_SERVERS.get(self.callback_port) is server:
                        esi_auth._ACTIVE_CALLBACK_SERVERS.pop(self.callback_port, None)
                try:
                    server.server_close()
                except Exception:
                    pass

            if getattr(server, "_cancelled", False):
                return

            result = getattr(server, "_auth_result", {}) or {}
            if result.get("error"):
                if on_complete:
                    on_complete(False, f"EVE login failed: {result['error']}")
                return
            if not result.get("code"):
                if on_complete:
                    on_complete(False, "Timed out waiting for EVE login.")
                return
            if result.get("state") != state:
                if on_complete:
                    on_complete(False, "Login check failed. Please try again.")
                return

            success = self._exchange_code(result["code"])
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
    return member_link.is_real_fleet_motd(motd)


def pilot_optional_modules_default() -> dict[str, bool]:
    """Default optional tab states (all OFF by default for fast light boot)."""
    return {
        "intel": False,
        "map": False,
        "characters": False,
    }


def _normalize_pilot_list(raw: Any) -> list[str]:
    """Return stripped, case-insensitively deduped pilot names preserving order."""
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        name = str(item or "").strip()
        if not name:
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


def _is_allowed_hub_url(url: str) -> bool:
    """AY11/UX-3: allow https:// always; allow http:// ONLY for localhost."""
    from urllib.parse import urlparse
    clean = str(url or "").strip()
    if not clean:
        return True
    parsed = urlparse(clean)
    scheme = (parsed.scheme or "").lower()
    if scheme == "https":
        return bool(parsed.hostname)
    if scheme == "http":
        host = (parsed.hostname or "").lower()
        return host in ("localhost", "127.0.0.1", "::1")
    return False


def _format_pilot_header_text(names: list[str]) -> str:
    """Header label text: 'Choose your pilot...', 'Name', or 'Name +N'."""
    if not names:
        return "Choose your pilot..."
    if len(names) == 1:
        return names[0]
    return f"{names[0]} +{len(names) - 1}"


def _read_gamelog_listener_header(filepath: str) -> str:
    """Read the ``Listener:`` header from a UTF-8 gamelog file (first 2 KB)."""
    try:
        with open(filepath, "rb") as fh:
            head = fh.read(2048)
        text = head.decode("utf-8", errors="replace")
    except OSError:
        return ""
    if "Gamelog" not in text:
        return ""
    for line in text.splitlines():
        m = gamelog_monitor.HEADER_LISTENER_PATTERN.search(line)
        if m:
            return m.group(1).strip()
    return ""


def discover_pilot_suggestions(
    eve_names: list[str] | tuple[str, ...] | None,
    chatlogs_path: str,
    gamelogs_path: str,
    *,
    channel_filter: str = "Fleet",
    chat_max_age_days: int = _CHATLOG_DISCOVERY_MAX_AGE_DAYS,
    gamelog_max_age_days: int = _GAMELOG_DISCOVERY_MAX_AGE_DAYS,
    max_gamelog_files: int = _GAMELOG_DISCOVERY_MAX_FILES,
) -> list[str]:
    """Return ordered, case-insensitively deduped pilot name suggestions:

    1. EVE-authed character names (sorted case-insensitively).
    2. Recent fleet chat listeners via ``ChatMonitor.get_available_listeners``.
    3. Recent gamelog ``Listener:`` headers (newest-first, capped at
       ``max_gamelog_files`` so 15,000+ file archives are never fully scanned).
    """
    out: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        name = str(raw or "").strip()
        if not name:
            return
        key = name.casefold()
        if key not in seen:
            seen.add(key)
            out.append(name)

    sorted_eve = sorted(
        (str(n or "").strip() for n in (eve_names or ()) if str(n or "").strip()),
        key=str.casefold,
    )
    for nm in sorted_eve:
        _add(nm)

    chat_dir = str(chatlogs_path or "").strip()
    if chat_dir and os.path.isdir(chat_dir):
        prefix_cf = (channel_filter or "Fleet").lower()
        chat_cutoff = time.time() - (float(chat_max_age_days) * 86400.0)
        chat_candidates: list[tuple[float, str]] = []
        try:
            with os.scandir(chat_dir) as it:
                for entry in it:
                    try:
                        ename = entry.name
                        if not ename.lower().endswith(".txt") or ename.startswith("."):
                            continue
                        if prefix_cf and not ename.lower().startswith(prefix_cf):
                            continue
                        if not entry.is_file():
                            continue
                        mtime = entry.stat().st_mtime
                        if mtime >= chat_cutoff:
                            chat_candidates.append((mtime, entry.path))
                    except OSError:
                        continue
        except OSError:
            chat_candidates = []
        chat_candidates.sort(key=lambda pair: pair[0], reverse=True)
        for _mtime, path in chat_candidates:
            try:
                with open(path, "rb") as fh:
                    header_bytes = fh.read(4096)
                header = header_bytes.decode("utf-16-le", errors="replace")
                for line in header.split("\n"):
                    m = chat_monitor.HEADER_LISTENER_PATTERN.search(line)
                    if m:
                        _add(m.group(1).strip())
                        break
            except OSError:
                continue

    game_dir = str(gamelogs_path or "").strip()
    if game_dir and os.path.isdir(game_dir):
        cutoff = time.time() - (float(gamelog_max_age_days) * 86400.0)
        candidates: list[tuple[float, str]] = []
        try:
            with os.scandir(game_dir) as it:
                for entry in it:
                    try:
                        ename = entry.name
                        if not ename.lower().endswith(".txt") or ename.startswith("."):
                            continue
                        if not entry.is_file():
                            continue
                        mtime = entry.stat().st_mtime
                        if mtime >= cutoff:
                            candidates.append((mtime, entry.path))
                    except OSError:
                        continue
        except OSError:
            candidates = []
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        limit = max(0, int(max_gamelog_files))
        for _mtime, path in candidates[:limit]:
            nm = _read_gamelog_listener_header(path)
            if nm:
                _add(nm)
    return out


@dataclass
class _PilotSlot:
    name: str
    key: str
    collector: telemetry_collector.TelemetryCollector
    motd_linker: motd_autolink.MotdAutoLinker
    beacon: beacon_client.BeaconClient
    linked_fleet_file: str = ""
    current_fleet_channel_id: str = ""
    last_linked_from_old_log: bool = False
    fleet_seen_mono: float | None = None
    motd_state: str = "none"
    fleet_log_is_old: bool = False
    last_chat_mono: float = 0.0


#: J-space codes, Thera: real systems the autocomplete list (k-space) lacks.
_WORMHOLE_SYSTEM_RE = re.compile(r"(J\d{6}|Thera)", re.IGNORECASE)
#: A queued report that left the queue without the hub confirming it is given up
#: after this long (the confirmation and the empty queue can arrive apart).
_SCOUT_LOST_S = 3.0
#: The Intel tab's three sections -> their System text variable / status label.
_SECTION_SYS_VARS = {
    "capture": "_cap_sys_var", "manual": "_scout_sys_var", "local": "_intel_rep_sys_var",
}
_SECTION_STATUS_LABELS = {
    "capture": "_lbl_intel_send",
    "manual": "_lbl_manual_status",
    "local": "_lbl_intel_report_status",
}
_LD_NAMES = {"local": "Local", "dscan": "D-scan"}
#: A capture that could not auto-send without a link still goes by itself when
#: the link is back within this time.
_AUTO_RETRY_S = 300.0
#: ``Episode.source`` of an Advanced Capture list that holds a screenshot file
#: or a shared table: not (only) what the pilot sees now.
_NOT_LIVE_SOURCE = "Screenshot or table"
#: A second click this soon after a Send (or its "Sent") is a double click.
_DOUBLE_CLICK_S = 2.0
#: Lines of sent reports shown under a section, and how long "Sent" stays there.
_MAX_LINES = 4
_SENT_SHOWN_S = 5.0
#: How long the hub's answer to a report may take after it left.
_ANSWER_S = 15.0


def _plural(n: int, one: str) -> str:
    return f"{n} {one}" + ("" if n == 1 else "s")


def _too_long(what: str, text: str, limit: int) -> str:
    """Why ``text`` cannot go out whole, "" if it can. (Counted as it is sent.)"""
    over = len(hub_protocol.sanitize_text(text, len(text))) - limit
    return f"Not sent: the {what} is {_plural(over, 'character')} too long." if over > 0 else ""


@dataclass(eq=False)
class _SentLine:
    """A manual line, a Local or a D-scan after its Send: out of the form, as it
    was then, with a line of its own under the section (Tk thread only)."""
    section: str                    # "manual" | "local"
    kind: str                       # "chat" | "paste" (old hub) | "local" | "dscan"
    what: str                       # "Local, 5 names"
    content: Any                    # the text, or an IntelReportDraft with this kind only
    system: str
    typed: bool = False             # the user typed that system
    note: str = ""
    made: float = field(default_factory=lambda: time.monotonic())   # it is as old as this
    rid: str = field(default_factory=lambda: secrets.token_hex(8))      # the hub's id for it
    parts: int = 1                  # packets it needs (a Local over 500 names)
    item: dict[str, Any] = field(default_factory=dict)      # how to find it (_scout_item)
    state: str = "waiting"          # "waiting" | "sent" | "failed"
    at: float = 0.0                 # when it was queued, then when it was sent
    taken: set[int] = field(default_factory=set)            # the parts that have left
    first: float = 0.0              # when the first and the last of them left
    last: float = 0.0
    answer: str = ""                # the hub's: "hub" (has it) | "fc" (its tool, too) | "refused"
    why: str = ""                   # the text of a failed one
    partly: bool = False            # the FC may have a part: goes again as a new report


@dataclass
class _IntelTabState:
    """What the Intel tab's three sections remember (Tk thread only)."""
    # System fields, by section
    sys_auto: dict[str, str] = field(default_factory=dict)     # text FCPilot put there
    sys_warned: dict[str, tuple] = field(default_factory=dict)  # doubts already told
    sys_before: dict[str, str] = field(default_factory=dict)  # typed before, lookup running
    sys_changed: dict[str, float] = field(default_factory=dict)  # when such a one was replaced
    said: str = ""             # what the 1 s refresh said of the captures
    log_systems: set[str] = field(default_factory=set)         # names read from EVE's logs
    # "From a capture"
    cap_ready: str = ""        # the capture the summary names and Send sends
    cap_fresh: str = ""        # the newest capture, until it is sent
    cap_looking: dict[str, object] = field(default_factory=dict)  # their running system lookup
    cap_wait: str = ""         # the capture Send holds back for that lookup
    cap_wait_after: str | None = None
    cap_systems: dict[str, str] = field(default_factory=dict)  # capture id -> system
    cap_typed: set[str] = field(default_factory=set)           # ids whose system was typed
    cap_sent: set[str] = field(default_factory=set)  # ids queued or sent, unchanged since
    cap_sent_at: float | None = None                 # when the shown one was last confirmed
    cap_retry: dict[str, float] = field(default_factory=dict)  # auto-send had no link: id, when
    #: Those whose Send came to nothing: id -> "not sent" or "not confirmed",
    #: until they go out or are deleted.
    cap_lost: dict[str, str] = field(default_factory=dict)
    adv_ep: str = ""           # the Advanced Capture window's list, as a capture
    adv_sent: bool = False     # that list was sent: the next scan starts a new one
    adv_live: bool = True      # the scan being read is a grab of the screen
    adv_foreign: bool = False  # the list holds a screenshot file or a table
    tracked: list[dict[str, Any]] = field(default_factory=list)  # captures not confirmed yet
    # Manual lines, Locals and D-scans after their Send, oldest first
    lines: list[_SentLine] = field(default_factory=list)
    lines_shown: dict[str, list] = field(default_factory=dict)   # what the sections show
    legacy: bool = False       # an old hub: plain text instead of reports
    legacy_looked: bool = False


class _PilotChipPicker(tk.Frame):
    """Multi-select autocomplete chip picker for tracked pilots (immediate apply)."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        get_selected,
        get_suggestions,
        on_change,
        on_open_refresh=None,
        bg: str = BG_PANEL,
    ) -> None:
        super().__init__(master, bg=bg)
        self._get_selected = get_selected
        self._get_suggestions = get_suggestions
        self._on_change = on_change
        self._on_open_refresh = on_open_refresh
        self._bg = bg

        self._chips_text = tk.Text(
            self, height=2, wrap=tk.WORD, bg=bg, fg=FG_DIM,
            borderwidth=0, relief=tk.FLAT, highlightthickness=0,
            font=("Consolas", 8), cursor="arrow",
        )
        self._chips_text.pack(fill=tk.X, pady=(0, 3))
        self._chips_text.configure(state=tk.DISABLED)
        self._chips_frame = self._chips_text  # keep attribute alias for callers/tests
        self._chips_last_width = 0
        self._chips_text.bind("<Configure>", self._on_chips_configure)

        entry_row = tk.Frame(self, bg=bg)
        entry_row.pack(fill=tk.X)
        self.var = tk.StringVar()
        self.entry = tk.Entry(
            entry_row, textvariable=self.var, font=("Consolas", 9),
            bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
            relief=tk.RIDGE, bd=1,
        )
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(
            entry_row, text="Add", style="Dark.TButton",
            command=self._add_current_entry,
        ).pack(side=tk.LEFT, padx=(4, 0))

        self.listbox = tk.Listbox(
            self, height=5, bg=BG_ENTRY, fg=FG_TEXT,
            selectbackground=BG_PANEL, selectforeground=FG_ACCENT,
            activestyle="none", font=("Consolas", 9), relief=tk.RIDGE, bd=1,
        )
        self.listbox.pack(fill=tk.X, pady=(2, 0))

        self.entry.bind("<FocusIn>", self._on_focus)
        self.entry.bind("<Return>", self._on_return)
        self.entry.bind("<Down>", self._on_down)
        self.var.trace_add("write", lambda *_a: self._refresh_suggestions())
        self.listbox.bind("<ButtonRelease-1>", self._on_listbox_click)
        self.listbox.bind("<Return>", self._on_listbox_click)
        self.refresh()

    def _on_focus(self, _event=None) -> None:
        cb = self._on_open_refresh
        if callable(cb):
            cb()
        self._refresh_suggestions()

    def _on_down(self, _event=None):
        if self.listbox.size() > 0:
            self.listbox.focus_set()
            self.listbox.selection_clear(0, tk.END)
            self.listbox.selection_set(0)
            self.listbox.activate(0)
            return "break"
        return None

    def _add_pilot_name(self, raw_name: str) -> None:
        name = str(raw_name or "").strip()
        if not name:
            return
        current = _normalize_pilot_list(self._get_selected())
        updated = _normalize_pilot_list(current + [name])
        self.var.set("")
        if len(updated) != len(current):
            self._on_change(updated)
        self.refresh()

    def _add_current_entry(self) -> None:
        typed = self.var.get().strip()
        if typed:
            self._add_pilot_name(typed)
            return
        sel = self.listbox.curselection()
        if sel:
            self._add_pilot_name(self.listbox.get(sel[0]))

    def _on_return(self, _event=None):
        typed = self.var.get().strip()
        if typed:
            self._add_pilot_name(typed)
            return "break"
        sel = self.listbox.curselection()
        if sel:
            self._add_pilot_name(self.listbox.get(sel[0]))
            return "break"
        return None

    def _on_listbox_click(self, _event=None) -> None:
        sel = self.listbox.curselection()
        if sel:
            self._add_pilot_name(self.listbox.get(sel[0]))

    def _remove_pilot_key(self, key: str) -> None:
        current = _normalize_pilot_list(self._get_selected())
        updated = [nm for nm in current if nm.casefold() != key]
        self._on_change(updated)
        self.refresh()

    def _on_chips_configure(self, event=None) -> None:
        w = int(getattr(event, "width", 0) or 0)
        if w > 1 and abs(w - int(getattr(self, "_chips_last_width", 0) or 0)) >= 2:
            self._chips_last_width = w
            self._update_chips_height()

    def _update_chips_height(self) -> None:
        tw = self._chips_text
        chips = [c for c in tw.winfo_children() if isinstance(c, tk.Frame)]
        if not chips:
            tw.configure(height=1)
            return
        try:
            fnt = tkfont.Font(root=tw, font=tw.cget("font"))
            line_h = max(1, int(fnt.metrics("linespace")))
            space_w = max(2, int(fnt.measure(" ")))
            tw.update_idletasks()
            tw_w = int(tw.winfo_width() or 0)
            if tw_w <= 1:
                tw_w = int(self.winfo_width() or 0)
            if tw_w <= 1:
                tw_w = 480
            usable_w = max(40, tw_w - 6)
            rows = 1
            cur_x = 0
            row_h = 0
            total_px = 0
            for c in chips:
                cw = max(1, int(c.winfo_reqwidth()) + 4)
                ch = max(line_h, int(c.winfo_reqheight()) + 2)
                if cur_x > 0 and (cur_x + cw) > usable_w:
                    total_px += row_h
                    rows += 1
                    cur_x = cw + space_w
                    row_h = ch
                else:
                    cur_x += cw + space_w
                    row_h = max(row_h, ch)
            total_px += row_h
            # Add small vertical cushion so wrapped rows never clip bottom borders.
            want_lines = max(2, int(math.ceil((total_px + 2) / line_h)))
        except Exception:
            want_lines = max(2, len(chips) * 2)
        tw.configure(height=min(8, want_lines))

    def _refresh_chips(self) -> None:
        tw = self._chips_text
        tw.configure(state=tk.NORMAL)
        for child in list(tw.winfo_children()):
            child.destroy()
        tw.delete("1.0", tk.END)
        selected = _normalize_pilot_list(self._get_selected())
        if not selected:
            tw.insert("1.0", "No pilots selected")
            tw.configure(height=1, state=tk.DISABLED)
            return
        for nm in selected:
            key = nm.casefold()
            chip = tk.Frame(
                tw, bg=BG_ENTRY, bd=1, relief=tk.RIDGE,
                highlightbackground=BORDER_COLOR, highlightthickness=1,
            )
            tk.Label(
                chip, text=nm, font=("Consolas", 8), fg=FG_TEXT, bg=BG_ENTRY,
            ).pack(side=tk.LEFT, padx=(5, 2), pady=1)
            rm = tk.Label(
                chip, text="×", font=("Consolas", 9, "bold"),
                fg=FG_ORANGE, bg=BG_ENTRY, cursor="hand2",
            )
            rm.pack(side=tk.LEFT, padx=(0, 4), pady=1)
            rm.bind("<Button-1>", lambda _e, _k=key: self._remove_pilot_key(_k))
            tw.window_create(tk.END, window=chip, padx=2, pady=1)
            tw.insert(tk.END, " ")
        # AF6: Measure actual wrapped chip rows against widget width so chips
        # are never sliced at minsize(780, 560) for scaling 1.0 or 1.5.
        self._update_chips_height()
        tw.configure(state=tk.DISABLED)

    def _refresh_suggestions(self) -> None:
        query = self.var.get().strip().casefold()
        selected_keys = {nm.casefold() for nm in _normalize_pilot_list(self._get_selected())}
        suggestions = _normalize_pilot_list(self._get_suggestions())
        filtered = [
            nm for nm in suggestions
            if nm.casefold() not in selected_keys
            and (not query or query in nm.casefold())
        ]
        self.listbox.delete(0, tk.END)
        for nm in filtered[:30]:
            self.listbox.insert(tk.END, nm)

    def refresh(self) -> None:
        self._refresh_chips()
        self._refresh_suggestions()


def default_pilot_config() -> dict[str, Any]:
    """Fresh default config for FCToolPilot (zero ESI required)."""
    return {
        "eve_logs_path": "",
        "gamelogs_path": "",
        "tracked_character": "",
        "tracked_characters": [],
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
        "implant_reminder": implant_reminder.normalize_config(None),
        "ozone_watch": ozone_watch.normalize_config(None),
        "char_checks": {"fit_check_enabled": True},
        "hub": {
            "enabled": True,
            "url": "",
            "motd_prefix": hub_protocol.DEFAULT_MOTD_PREFIX,
            "auto_link_motd": True,
            "auto_send_episodes": False,
            "send_combat": True,
            "send_ewar": True,
            "send_events": True,
            "show_fc_messages": True,
        },
        "preview": {
            "mode": "off",
            "tile_w": 320,
            "tile_body_h": 180,
            "opacity_inactive": 0.92,
            "captions": True,
            "highlight_active": True,
            "snap_enabled": True,
            "lock_layout": False,
            "uniform_size": True,
            "fit_height": True,
            "intel_flash": False,
            "show_role_chip": False,
            "labels_on_video": True,
            "show_location": True,
            "implant_icon": True,
            "tile_info_migrated": True,
            "text_placement": "caption",
            "text_over_video_color": preview_band.TEXT_COLOR_DEFAULT,
            "text_band_background": True,
            "damage_flash": True,
            "decloak_audio": False,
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
        "map": {
            "friendly_stagings": [],
            "hostile_stagings": [],
        },
        "update_check_enabled": True,
    }


def migrate_pilot_preview_config(cfg: dict[str, Any]) -> bool:
    """Migrate legacy FCPilot ``preview.enabled`` / ``preview.opacity`` keys.

    Ensures only ONE canonical key name exists per setting (``mode``,
    ``opacity_inactive``), matching ``PreviewWiringMixin``. Returns True if
    anything changed.
    """
    if not isinstance(cfg, dict):
        return False
    prev = cfg.get("preview")
    if not isinstance(prev, dict):
        return False
    changed = False
    if "enabled" in prev:
        legacy_en = bool(prev.pop("enabled"))
        if "mode" not in prev:
            prev["mode"] = "native" if legacy_en else "off"
        changed = True
    if "opacity" in prev:
        raw_op = prev.pop("opacity")
        if "opacity_inactive" not in prev:
            try:
                val = float(raw_op)
                if math.isfinite(val):
                    prev["opacity_inactive"] = max(0.2, min(1.0, val))
            except (TypeError, ValueError):
                pass
        changed = True
    return changed


def migrate_pilot_tile_info_config(
    cfg: dict[str, Any], raw_prev: dict[str, Any] | None
) -> bool:
    """One-time migration turning on tile ship/location/implant switches for
    configs saved before FCPilot exposed those toggles.

    Gated on ``raw_prev.get("tile_info_migrated")`` BEFORE defaults are merged
    so a member's later "off" choice stays off across restarts.
    """
    if not isinstance(cfg, dict) or not isinstance(raw_prev, dict):
        return False
    prev = cfg.get("preview")
    if not isinstance(prev, dict):
        return False
    if raw_prev.get("tile_info_migrated"):
        return False
    prev["labels_on_video"] = True
    prev["show_location"] = True
    prev["implant_icon"] = True
    prev["tile_info_migrated"] = True
    return True


def _merge_defaults(base: dict[str, Any], loaded: dict[str, Any]) -> dict[str, Any]:
    out = deepcopy(base)
    loaded_dict = loaded or {}
    # Capture legacy preview keys before deep-merging defaults so a legacy
    # enabled=True / opacity=0.75 wins over default mode="off" / 0.92.
    raw_prev = loaded_dict.get("preview") if isinstance(loaded_dict.get("preview"), dict) else None
    for k, v in loaded_dict.items():
        if isinstance(out.get(k), dict):
            if isinstance(v, dict):
                out[k] = _merge_defaults(out[k], v)
            # PILOT-8: keep default dict when loaded value is null / wrong type.
        else:
            out[k] = v
    if raw_prev is not None and isinstance(out.get("preview"), dict):
        if "enabled" in raw_prev and "mode" not in raw_prev:
            out["preview"].pop("mode", None)
        if "opacity" in raw_prev and "opacity_inactive" not in raw_prev:
            out["preview"].pop("opacity_inactive", None)
    migrate_pilot_preview_config(out)
    migrate_pilot_tile_info_config(out, raw_prev)
    raw_list = _normalize_pilot_list(loaded_dict.get("tracked_characters"))
    if not raw_list:
        legacy = str(loaded_dict.get("tracked_character") or "").strip()
        if legacy:
            raw_list = [legacy]
    out["tracked_characters"] = raw_list
    out["tracked_character"] = raw_list[0] if raw_list else ""
    return out


_GAMELOG_SCOPE_UNSET = object()


class FCToolPilotGUI(overview_scan_wiring.OverviewScanMixin, preview_wiring.PreviewWiringMixin):
    """Lightweight standalone Tk client for fleet members and scouts."""

    _preview_supports_cycle_roles = False
    _preview_decloak_audio_bundled_only = True

    def __init__(self, *, start_monitors: bool = True, config_path: str | None = None) -> None:
        self._config_path = config_path or os.path.join(app_path.app_dir(), PILOT_CONFIG_NAME)
        self._config_save_blocked: bool = False
        self._config_load_status: str = "ok"
        self._config_save_failed_warned: bool = False
        self._config_banner_lbl: tk.Label | None = None
        self._config_needs_migration_save: bool = False
        self.config: dict[str, Any] = self._load_config()
        self._config_lock = threading.Lock()
        if self._config_needs_migration_save and not self._config_save_blocked:
            self._save_config()
        self._ui_q: queue.Queue = queue.Queue()
        self._running = True

        # Optional identity login state (always accessible from top bar, multi-character)
        self.esi_auth = None
        self._eve_identity_auth = None
        self._eve_identity_accounts: dict[str, Any] = {}
        self._eve_sso_unreadable_entries: dict[str, dict[str, Any]] = {}
        self._eve_sso_load_failed: bool = False
        self._eve_sso_removed_keys: set[str] = set()
        self._eve_auth_lock = threading.Lock()
        self._eve_store_lock = threading.Lock()
        self._eve_sso_path = os.path.join(app_path.app_dir(), PILOT_EVE_SSO_NAME)
        self._eve_login_status_text: str = ""
        self._eve_login_status_color: str = FG_DIM
        self.esi_accounts: list = []
        self._standings_cache = None
        self.type_catalog = None
        self._implant_toasts: dict[str, Any] = {}
        self._ozone_toasts: dict[str, Any] = {}
        self._char_row_cache: dict[str, dict[str, Any]] = {}
        self._char_row_order: list[str] = []
        self._char_checks = pilot_char_checks.PilotCharChecks(
            config_provider=lambda: self.config,
            get_accounts=self._snapshot_eve_accounts,
            post_ui=self._post_ui,
            on_implant_toast=self._show_implant_toast,
            on_ozone_toast=self._show_ozone_toast,
            on_status_change=self._refresh_chars_tab_rows,
            on_fit_check=lambda pk, res: self._post_ui(self._on_pilot_fit_check, pk, res),
            is_tiles_active=self._preview_is_tiles_active,
            overlay_states=lambda: self._overlay_states,
            overlay_state_ts=lambda: self._overlay_state_ts,
            on_tile_implants=self._preview_implant_refresh,
            on_tile_clear=self._preview_clear_char_tile_data,
        )

        # Role / links / xup trackers
        xup_cfg = self.config.get("xup") if isinstance(self.config.get("xup"), dict) else {}
        try:
            xup_thresh = int(xup_cfg.get("threshold", 30) or 30)
        except (TypeError, ValueError):
            xup_thresh = 30
        self._xup_counter = xup_counter.XUpCounter(
            trigger_word=xup_cfg.get("trigger_word", "x"),
            fire_word=xup_cfg.get("fire_word", "FIRE"),
            threshold=xup_thresh,
            case_sensitive=bool(xup_cfg.get("case_sensitive", False)),
            on_update=lambda st: self._post_ui(self._refresh_xup_ui, st),
        )
        self._charge_tracker = links_ledger.LinksLedger(state_path=None)
        self._hub_links_payload: dict[str, Any] | None = None
        self._links_using_hub: bool = False
        self._links_requester_key: str = ""
        self._btn_clear_links: Any = None
        self._role_slots: list[dict[str, Any]] = []

        # Telemetry & MOTD auto-link (multi-pilot slots; default inactive until linked - P3/P4)
        hub_cfg = self.config.get("hub", {})
        self._token_store_path = os.path.join(app_path.app_dir(), PILOT_BEACON_TOKENS_NAME)
        self._token_store_lock = beacon_client._token_store_lock_for(self._token_store_path)
        self._sender_marks = member_link.PilotSenderMark()
        self._pilot_slots: OrderedDict[str, _PilotSlot] = OrderedDict()
        self._manual_code_active: str = ""
        self._active_chat_channel_id: str = ""
        self._active_chat_listener: str = ""
        self._active_chat_from_backfill: bool = False
        self._chat_data_channel_id: str = ""
        self._links_from_backfill_only_ch: str = ""
        self._links_from_backfill_only_code: str = ""
        self._pilot_suggestions: list[str] = []
        self._discovery_running: bool = False
        self._settings_picker: _PilotChipPicker | None = None
        self._popup_picker: _PilotChipPicker | None = None
        self._pilot_picker_win: tk.Toplevel | None = None
        self._cyno_up_by_pilot: dict[str, str] = {}
        self._cyno_reset_afters: dict[str, str] = {}
        self._seen_everyone_msg_ids: OrderedDict[tuple[str, str, int], float] = OrderedDict()
        self._fc_messages_history: deque[dict[str, Any]] = deque(maxlen=_MAX_FC_MESSAGE_HISTORY)
        self._active_fc_msg_toasts: list[Any] = []

        # Idle fallback objects so single-pilot references stay valid with 0 tracked pilots.
        self._idle_collector = telemetry_collector.TelemetryCollector(
            active=False,
            pilot_filter="",
            send_combat=bool(hub_cfg.get("send_combat", True)),
            send_ewar=bool(hub_cfg.get("send_ewar", True)),
            send_events=bool(hub_cfg.get("send_events", True)),
        )
        self._idle_motd_linker = motd_autolink.MotdAutoLinker(
            prefix=str(hub_cfg.get("motd_prefix") or "MC"),
            auto_enabled=bool(hub_cfg.get("auto_link_motd", True)),
        )
        self._idle_beacon = beacon_client.BeaconClient(
            self._idle_collector,
            client_ver=f"pilot-{PILOT_VERSION}",
            on_status=lambda st: self._post_ui(self._apply_beacon_status, st),
            on_room_closed=lambda code: self._post_ui(self._on_beacon_room_closed, code),
            on_invalid_code=lambda code: self._post_ui(self._on_beacon_invalid_code, code),
            token_store_path=self._token_store_path,
            token_store_lock=self._token_store_lock,
        )
        self._idle_beacon.configure(
            hub_url=str(hub_cfg.get("url") or ""),
            pilot_name="",
            enabled=bool(hub_cfg.get("enabled", True)),
        )
        self.collector = self._idle_collector
        self.motd_linker = self._idle_motd_linker
        self.beacon = self._idle_beacon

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
        self._logged_closed_motd: set[tuple[str, str]] = set()
        self._logged_refused_motd: set[tuple[str, str]] = set()
        self._last_linked_from_old_log: bool = False
        self._cyno_is_up: bool = False
        self._cyno_reset_after: str | None = None
        # Round H (SYS-5/NET-12): self-update state (reuses update_check/self_update/update_dialog).
        self._update_install_state: str = "idle"
        self._update_install_reason: str = ""
        self._update_cancel: threading.Event | None = None
        self._update_dialog: UpdateDialog | None = None
        self._update_housekeeping_busy: bool = False
        self._relaunch_after_close: bool = False
        self._last_update_info = None
        self._update_installed_info = None
        self._update_link_text: str = ""
        self._update_link_url: str = ""
        self._update_check_after: str | None = None
        self._update_boot_after: str | None = None
        self._update_hk_after: str | None = None

        # Instantiate slots for initially configured pilots (beacons started below if start_monitors).
        initial_pilots = self._configured_pilots()
        for nm in initial_pilots:
            slot = self._create_pilot_slot(nm, start_beacon=False)
            self._pilot_slots[slot.key] = slot
        self._sync_primary_refs()

        # Overview scan mixin init (reuses v7.9.0 local PP-OCRv6 pipeline)
        self._ovscan_init()
        # Shared FCPreview mixin state (Part 1: OFF by default -> zero tiles/timers/lock)
        self._preview_init_pilot_state()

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
        if getattr(self, "_config_load_status", "") == "newer_version":
            self._show_config_banner(
                "Settings file needs a newer FCToolPilot version. Nothing was changed; changes are not saved."
            )
        elif self._config_save_blocked:
            self._show_config_banner(app_io.SETTINGS_UNREADABLE_MSG)
        elif getattr(self, "_config_load_status", "") == "corrupt":
            self._show_config_banner(
                "Settings file was damaged. A copy was kept, defaults are used."
            )
        self._sync_optional_tabs()
        self._refresh_hub_status_ui()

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
            if str(self._preview_cfg().get("mode") or "off") == "native":
                self.root.after(200, lambda: self._preview_set_mode("native"))
            for slot in list(self._pilot_slots.values()):
                slot.beacon.start()
            self._start_monitors()
            self._char_checks.start()
            self._refresh_pilot_suggestions_async()
            # P16: start Intel command tail / hotkey ONLY when Intel tab is ON.
            if self.config.get("optional_modules", {}).get("intel", False):
                self._ovscan_start()
            self._update_boot_after = self.root.after(3000, self._mark_update_booted)
            self._update_check_after = self.root.after(10000, self._start_update_check)
            self._update_hk_after = self.root.after(20000, self._start_update_housekeeping)

    # -- config & UI dispatch -----------------------------------------------

    def _load_config(self) -> dict[str, Any]:
        base = default_pilot_config()
        res = app_io.load_json_safe(self._config_path, require_dict=True)
        self._config_save_blocked = bool(res.save_blocked)
        self._config_load_status = res.status
        self._config_save_failed_warned = False
        if res.status == "ok" and isinstance(res.data, dict):
            raw_prev = res.data.get("preview")
            if isinstance(raw_prev, dict) and not raw_prev.get("tile_info_migrated"):
                self._config_needs_migration_save = True
            return _merge_defaults(base, res.data)
        if res.status == "corrupt":
            log.warning(
                "[pilot] pilot_config.json is corrupt (%s); backed up to %s and using defaults",
                res.error,
                res.backup_path,
            )
        elif res.status == "unreadable":
            log.warning(
                "[pilot] pilot_config.json could not be read (%s); using defaults and blocking saves",
                res.error,
            )
        elif res.status == "newer_version":
            log.warning(
                "[pilot] pilot_config.json is from a newer version (%s); blocking saves",
                res.error,
            )
        # Auto-detect EVE Chatlogs path on first run (no ESI needed).
        try:
            detected = eve_paths.resolve_eve_logs_path("")
            if detected:
                base["eve_logs_path"] = detected
        except Exception:
            pass
        return base

    def _show_config_banner(self, message: str) -> None:
        root = getattr(self, "root", None)
        if root is None:
            return
        try:
            lbl = getattr(self, "_config_banner_lbl", None)
            if lbl is None or not lbl.winfo_exists():
                lbl = tk.Label(
                    root,
                    text=message,
                    font=("Consolas", 9),
                    fg=FG_ORANGE,
                    bg=BG_PANEL,
                    anchor="w",
                    padx=10,
                    pady=3,
                )
                self._config_banner_lbl = lbl
            else:
                lbl.configure(text=message)
            if not lbl.winfo_manager():
                nb = getattr(self, "_nb", None)
                if nb is not None and nb.winfo_manager():
                    lbl.pack(fill=tk.X, padx=10, pady=(0, 4), before=nb)
                else:
                    lbl.pack(fill=tk.X, padx=10, pady=(0, 4))
        except Exception:
            pass

    def _save_config(self) -> bool:
        self._config_rev = int(getattr(self, "_config_rev", 0)) + 1
        if getattr(self, "_config_save_blocked", False):
            return False
        with self._config_lock:
            try:
                app_io.atomic_write_json(self._config_path, self.config, indent=2)
                return True
            except Exception:
                log.warning("[pilot] failed to save config", exc_info=True)
                if not getattr(self, "_config_save_failed_warned", False):
                    self._config_save_failed_warned = True
                    post = getattr(self, "_post_ui", None)
                    if callable(post):
                        post(self._show_config_banner, app_io.SETTINGS_SAVE_FAILED_MSG)
                return False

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

    def _configured_pilots(self) -> list[str]:
        raw = self.config.get("tracked_characters")
        names = _normalize_pilot_list(raw)
        if not names:
            legacy = str(self.config.get("tracked_character") or "").strip()
            if legacy:
                names = [legacy]
        return names

    def _sync_primary_refs(self) -> None:
        slots = getattr(self, "_pilot_slots", None)
        first = next(iter(slots.values()), None) if slots else None
        if first is not None:
            self.collector = first.collector
            self.motd_linker = first.motd_linker
            self.beacon = first.beacon
        else:
            if hasattr(self, "_idle_collector"):
                self.collector = self._idle_collector
            if hasattr(self, "_idle_motd_linker"):
                self.motd_linker = self._idle_motd_linker
            if hasattr(self, "_idle_beacon"):
                self.beacon = self._idle_beacon

    def _create_pilot_slot(self, name: str, *, start_beacon: bool = True) -> _PilotSlot:
        hub_cfg = self.config.get("hub", {})
        clean = str(name or "").strip()
        key = clean.casefold()
        collector = telemetry_collector.TelemetryCollector(
            active=False,
            pilot_filter=clean,
            send_combat=bool(hub_cfg.get("send_combat", True)),
            send_ewar=bool(hub_cfg.get("send_ewar", True)),
            send_events=bool(hub_cfg.get("send_events", True)),
        )
        motd_linker = motd_autolink.MotdAutoLinker(
            prefix=str(hub_cfg.get("motd_prefix") or "MC"),
            auto_enabled=bool(hub_cfg.get("auto_link_motd", True)),
            tracked_character=clean,
        )
        beacon = beacon_client.BeaconClient(
            collector,
            client_ver=f"pilot-{PILOT_VERSION}",
            on_status=lambda st, _k=key: self._post_ui(self._on_slot_beacon_status, _k, st),
            on_room_closed=lambda code, _k=key: self._post_ui(self._on_beacon_room_closed, code, _k),
            on_invalid_code=lambda code, _k=key: self._post_ui(self._on_beacon_invalid_code, code, _k),
            on_fc_message=lambda msg, _k=key, _n=clean: self._post_ui(self._on_fc_message_received, _k, _n, msg),
            on_role_state=lambda rs, _k=key, _n=clean: self._post_ui(self._on_role_state_received, _k, _n, rs),
            on_role_ops_accepted=lambda ops, _k=key: self._post_ui(self._on_role_ops_accepted, _k, ops),
            on_intel_acks=lambda acks, _k=key: self._post_ui(self._on_intel_acks_received, _k, acks),
            on_scout_delivered=lambda sent: self._post_ui(self._on_scout_delivered, sent),
            on_doctrine_version=lambda ver, _k=key: self._on_doctrine_version_changed(_k, ver),
            on_links=lambda p, _k=key: self._post_ui(self._on_links_received, _k, p),
            accept_messages=bool(hub_cfg.get("show_fc_messages", True)),
            token_store_path=self._token_store_path,
            token_store_lock=self._token_store_lock,
            eve_jwt_provider=lambda _n=clean: self._get_eve_sso_jwt(_n),
        )
        beacon.configure(
            hub_url=str(hub_cfg.get("url") or ""),
            pilot_name=clean,
            enabled=bool(hub_cfg.get("enabled", True)) and not member_link.is_fctool_sending(clean),
        )
        manual_code = str(getattr(self, "_manual_code_active", "") or "")
        if manual_code:
            motd_linker.set_manual_code(manual_code)
            beacon.link_code(manual_code, from_motd=False, fleet_channel_id="")
        if start_beacon:
            beacon.start()
        return _PilotSlot(
            name=clean,
            key=key,
            collector=collector,
            motd_linker=motd_linker,
            beacon=beacon,
        )

    def _slot_for_event(self, ev: Any) -> _PilotSlot | None:
        slots = getattr(self, "_pilot_slots", None)
        if not slots:
            return None
        cname = str(getattr(ev, "character_name", "") or "").strip().casefold()
        if not cname:
            return None
        return slots.get(cname)

    def _primary_scout_slot(self) -> _PilotSlot | None:
        slots = getattr(self, "_pilot_slots", None)
        if not slots:
            return None
        first_linked: _PilotSlot | None = None
        for slot in slots.values():
            try:
                st = slot.beacon.status_snapshot()
            except Exception:
                continue
            if str(st.get("state") or "") == "linked":
                if st.get("in_fleet") is True:
                    return slot
                if first_linked is None:
                    first_linked = slot
        return first_linked or next(iter(slots.values()), None)

    def _pilot_suggestions_cached(self) -> list[str]:
        eve = self._signed_in_eve_names() if hasattr(self, "_eve_auth_lock") else []
        cached = list(getattr(self, "_pilot_suggestions", ()) or ())
        return _normalize_pilot_list(list(eve) + cached)

    def _refresh_pilot_pickers(self) -> None:
        for attr in ("_settings_picker", "_popup_picker"):
            picker = getattr(self, attr, None)
            if picker is None:
                continue
            try:
                if picker.winfo_exists():
                    picker.refresh()
            except Exception:
                pass

    def _refresh_pilot_suggestions_async(self) -> None:
        if getattr(self, "_discovery_running", False):
            return
        self._discovery_running = True
        eve_names = self._signed_in_eve_names() if hasattr(self, "_eve_auth_lock") else []
        chat_path = str(self.config.get("eve_logs_path", "") or "")
        game_path = str(self.config.get("gamelogs_path", "") or "")
        if not game_path and chat_path:
            try:
                game_path = eve_paths.gamelogs_dir_for(chat_path) or ""
            except Exception:
                game_path = ""
        channel = str(self.config.get("xup", {}).get("channel_name", "Fleet") or "Fleet")

        def _worker() -> None:
            found: list[str] = []
            try:
                found = discover_pilot_suggestions(
                    eve_names,
                    chat_path,
                    game_path,
                    channel_filter=channel,
                )
            except Exception:
                log.debug("[pilot] pilot suggestion discovery failed", exc_info=True)
            finally:
                self._post_ui(self._on_pilot_suggestions_ready, found)

        threading.Thread(
            target=_worker, daemon=True, name="pilot-discover"
        ).start()

    def _on_pilot_suggestions_ready(self, found: list[str]) -> None:
        self._discovery_running = False
        self._pilot_suggestions = _normalize_pilot_list(found)
        self._refresh_pilot_pickers()
        if not self._configured_pilots():
            self._refresh_hub_status_ui()

    def _open_pilot_picker(self) -> None:
        win = getattr(self, "_pilot_picker_win", None)
        if win is not None:
            try:
                if win.winfo_exists():
                    win.deiconify()
                    win.lift()
                    win.focus_force()
                    self._refresh_pilot_suggestions_async()
                    return
            except tk.TclError:
                pass
        root = getattr(self, "root", None)
        if root is None:
            return
        win = tk.Toplevel(root)
        win.title("Tracked Pilots")
        win.geometry("420x260")
        win.minsize(340, 220)
        win.configure(bg=BG_PANEL)
        self._pilot_picker_win = win
        tk.Label(
            win,
            text="Select tracked pilots (changes apply immediately):",
            font=("Consolas", 9, "bold"), fg=FG_ACCENT, bg=BG_PANEL,
        ).pack(side=tk.TOP, anchor="w", padx=10, pady=(10, 4))

        def _close_picker() -> None:
            self._popup_picker = None
            self._pilot_picker_win = None
            try:
                win.destroy()
            except Exception:
                pass

        # AG2: Pack bottom controls before expanding picker so Done is never squeezed.
        ttk.Button(win, text="Done", style="Dark.TButton", command=_close_picker).pack(
            side=tk.BOTTOM, pady=(0, 8)
        )
        tk.Label(
            win,
            text="Logged-in characters come first. You can also type a name and press Enter.",
            font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL, wraplength=320, justify=tk.LEFT,
        ).pack(side=tk.BOTTOM, anchor="w", padx=10, pady=(0, 4))
        picker = _PilotChipPicker(
            win,
            get_selected=self._configured_pilots,
            get_suggestions=self._pilot_suggestions_cached,
            on_change=self._apply_tracked_pilots,
            on_open_refresh=self._refresh_pilot_suggestions_async,
            bg=BG_PANEL,
        )
        picker.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 6))
        self._popup_picker = picker
        win.bind("<Escape>", lambda _e: _close_picker())
        win.protocol("WM_DELETE_WINDOW", _close_picker)
        picker.entry.focus_set()
        self._refresh_pilot_suggestions_async()
        ui_helpers.center_over(win, root)

    def _apply_tracked_pilots(self, names: list[str], *, save: bool = True) -> None:
        new_names = _normalize_pilot_list(names)
        self.config["tracked_characters"] = list(new_names)
        self.config["tracked_character"] = new_names[0] if new_names else ""
        set_char_var = getattr(self, "_set_char_var", None)
        if set_char_var is not None:
            try:
                set_char_var.set(self.config["tracked_character"])
            except Exception:
                pass
        hdr = getattr(self, "_lbl_pilot_hdr", None)
        if hdr is not None:
            try:
                hdr.configure(
                    text=_format_pilot_header_text(new_names),
                    fg=(FG_ACCENT if not new_names else FG_DIM),
                )
            except Exception:
                pass
            self._fit_header_bar()

        slots = getattr(self, "_pilot_slots", None)
        if slots is None:
            if save:
                self._save_config()
            return

        new_keys = {nm.casefold() for nm in new_names}
        removed_slots: list[_PilotSlot] = []
        for k in list(slots.keys()):
            if k not in new_keys:
                removed_slots.append(slots.pop(k))
                cyno_map = getattr(self, "_cyno_up_by_pilot", None)
                if isinstance(cyno_map, dict):
                    cyno_map.pop(k, None)
                self._cancel_cyno_timer(k)
                if str(getattr(self, "_active_chat_listener", "") or "").casefold() == k:
                    self._active_chat_listener = ""
                    self._active_chat_channel_id = ""
                    self._active_chat_from_backfill = False

        added_slots: list[_PilotSlot] = []
        reordered: OrderedDict[str, _PilotSlot] = OrderedDict()
        mon_started = bool(getattr(self, "_monitors_started", False))
        for nm in new_names:
            k = nm.casefold()
            if k in slots:
                reordered[k] = slots[k]
            else:
                slot = self._create_pilot_slot(nm, start_beacon=mon_started)
                reordered[k] = slot
                added_slots.append(slot)
        self._pilot_slots = reordered
        self._sync_primary_refs()

        if removed_slots:
            for rem in removed_slots:
                try:
                    rem.motd_linker.reset()
                except Exception:
                    pass
                try:
                    rem.beacon.unlink()
                except Exception:
                    pass
                sync_lk = getattr(self, "_sync_links_requester", None)
                if callable(sync_lk):
                    sync_lk()

            def _stop_removed(to_stop=removed_slots) -> None:
                for rem in to_stop:
                    try:
                        rem.beacon.stop()
                    except Exception:
                        pass

            threading.Thread(
                target=_stop_removed, daemon=True, name="pilot-slot-stop"
            ).start()

        # Sync shared monitors without disturbing remaining pilot slots.
        if mon_started:
            logs_path = str(self.config.get("eve_logs_path", "") or "")
            gamelogs_path = str(self.config.get("gamelogs_path", "") or "")
            if not gamelogs_path and logs_path:
                try:
                    gamelogs_path = eve_paths.gamelogs_dir_for(logs_path) or ""
                except Exception:
                    gamelogs_path = ""
            channel = str(self.config.get("xup", {}).get("channel_name", "Fleet") or "Fleet")
            if not new_names:
                self._active_chat_channel_id = ""
                self._active_chat_listener = ""
                self._active_chat_from_backfill = False
                self._detach_and_stop_monitors_async(
                    keep_gamelog=bool(getattr(self, "_preview_wants_gamelog", False))
                )
                self._sync_gamelog_monitor()
            else:
                self._sync_gamelog_monitor()

                if self.chat_monitor is None and logs_path and os.path.isdir(logs_path):
                    self._start_chat_monitor(logs_path, channel)
                else:
                    if self.chat_monitor is not None and hasattr(self.chat_monitor, "set_listener_filter"):
                        self.chat_monitor.set_listener_filter(set(new_names))
                    if added_slots and logs_path and os.path.isdir(logs_path):
                        gen = getattr(self, "_monitor_gen", 0)
                        added_names = [slot.name for slot in added_slots]
                        threading.Thread(
                            target=self._startup_chat_backfill_all,
                            args=(logs_path, channel, added_names, gen),
                            daemon=True,
                            name="pilot-chat-backfill-add",
                        ).start()

        if save:
            self._save_config()
        self._refresh_pilot_pickers()
        self._refresh_hub_status_ui()
        self._refresh_cyno_button_label()

    def _tick_ui(self) -> None:
        if not self._running:
            return
        try:
            now_utc = time.strftime("EVE %H:%M:%S", time.gmtime())
            self._lbl_clock.configure(text=now_utc)
            FCToolPilotGUI._refresh_hub_status_ui(self)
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
        style.configure(
            "Dark.TButton", background=BG_ENTRY, foreground=FG_TEXT,
            font=("Consolas", 9), padding=(8, 3),
        )
        style.map(
            "Dark.TButton",
            background=[("active", BG_PANEL), ("disabled", BG_DARK)],
            foreground=[("active", FG_WHITE), ("disabled", FG_DIM)],
        )
        style.configure(
            "Green.TButton", background="#006644", foreground=FG_WHITE,
            font=("Consolas", 9, "bold"), padding=(8, 3),
        )
        style.map(
            "Green.TButton",
            background=[("active", "#008855"), ("disabled", BG_DARK)],
            foreground=[("disabled", FG_DIM)],
        )
        style.configure(
            "Red.TButton", background="#660022", foreground=FG_WHITE,
            font=("Consolas", 9, "bold"), padding=(8, 3),
        )
        style.map(
            "Red.TButton",
            background=[("active", "#882233"), ("disabled", BG_DARK)],
            foreground=[("disabled", FG_DIM)],
        )
        style.configure("TButton", font=("Consolas", 9))
        style.map(
            "TButton",
            background=[("disabled", BG_DARK)],
            foreground=[("disabled", FG_DIM)],
        )
        for _sb in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
            style.configure(
                _sb,
                troughcolor=BG_DARK, background=BG_ENTRY, arrowcolor=FG_TEXT,
                bordercolor=BORDER_COLOR, darkcolor=BG_ENTRY, lightcolor=BG_ENTRY,
                troughrelief="flat", relief="flat", borderwidth=0,
            )
            style.map(
                _sb,
                background=[("active", BG_PANEL), ("disabled", BG_DARK)],
                arrowcolor=[("active", FG_WHITE), ("disabled", FG_DIM)],
            )
        style.configure(
            "RoleSignup.TButton",
            background=BG_ENTRY,
            foreground=FG_TEXT,
            font=("Consolas", 8),
            padding=(4, 0),
        )
        style.map(
            "RoleSignup.TButton",
            background=[("active", BG_PANEL), ("disabled", BG_DARK)],
            foreground=[("disabled", FG_DIM)],
        )
        style.configure("Dark.Treeview", background=BG_ENTRY, foreground=FG_TEXT,
                        fieldbackground=BG_ENTRY, rowheight=22)
        style.configure("Dark.Treeview.Heading", background=BG_PANEL, foreground=FG_ACCENT)

    # -- OverviewScanMixin / IntelFlowMixin host hooks (P7, P14) ------------

    # The capture list is a drawer of the "From a capture" section.
    _INTELFLOW_TITLE = "Past captures"
    _INTELFLOW_HEAD_BUTTONS = False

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
        """Count any configured tracked pilot as own character (zero ESI - P7)."""
        key = " ".join(str(sender or "").split()).casefold()
        if key:
            raw_list = _normalize_pilot_list(self.config.get("tracked_characters"))
            if not raw_list:
                legacy = str(self.config.get("tracked_character", "") or "").strip()
                if legacy:
                    raw_list = [legacy]
            for nm in raw_list:
                if " ".join(nm.split()).casefold() == key:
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

    def _its(self) -> _IntelTabState:
        """The Intel tab's state, made on first use."""
        state = self.__dict__.get("_intel_tab_state")
        if state is None:
            state = self.__dict__["_intel_tab_state"] = _IntelTabState()
        return state

    def _intelflow_can_recheck(self) -> bool:
        """Names are normally checked by the FC's tool, not here."""
        return bool(self._ovscan_cfg().get("resolve_esi"))

    def _intelflow_toggle_body(self, expand=None):
        """The drawer stays as the user left it when a capture comes in: the
        section's summary line shows that one."""
        if expand is not True:
            super()._intelflow_toggle_body(expand)

    def _intelflow_render(self, select=None):
        """Also "Past captures (3 not sent)"."""
        lost = self._its().cap_lost
        for ep_id in set(lost) - {ep.id for ep in self._intelflow_store.episodes}:
            del lost[ep_id]
        states = list(lost.values())
        count = ", ".join(f"{states.count(word)} {word}" for word in ("not sent", "not confirmed")
                          if word in states)
        self._INTELFLOW_TITLE = f"Past captures ({count})" if count else "Past captures"
        toggle = getattr(self, "_intelflow_toggle", None)
        try:
            if toggle is not None:
                toggle.config(text=str(toggle.cget("text"))[:2] + self._INTELFLOW_TITLE)
        except tk.TclError:         # the tab is switched off
            pass
        super()._intelflow_render(select)

    def _intelflow_render_episode(self, tree, ep, iid, blues, select, opened):
        """With the name check off, a capture's row counts pilots (not
        "hostiles") and unchecked names are plain, not doubtful."""
        super()._intelflow_render_episode(tree, ep, iid, blues, select, opened)
        if ep.status == "ready" and not self._intelflow_can_recheck():
            self._plain_episode_row(tree, ep, iid)
        lost = self._its().cap_lost.get(ep.id)
        if lost:
            tree.item(iid, text=f"{tree.item(iid, 'text')} · {lost}")

    @staticmethod
    def _plain_episode_row(tree, ep, iid):
        if not any(p.standing for p in ep.pilots):
            tree.item(iid, text=" · ".join(x for x in (
                ep.stamp(), ep.source, _plural(len(ep.pilots), "pilot"),
                _plural(ep.captures, "image")) if x))
        for child in tree.get_children(iid):
            if tree.set(child, "standing") == "?":
                tree.set(child, "standing", "")
        for i, p in enumerate(ep.pilots):
            row = f"p:{ep.id}:{i}:{p.name}"
            if getattr(p, "user_named", False) and not p.standing and tree.exists(row):
                tree.item(row, text=p.name, tags=())    # the user typed it: no "?"

    def _intelflow_process(self, captures, source):
        known = {ep.id for ep in self._intelflow_store.episodes}
        super()._intelflow_process(captures, source)
        ep = next((e for e in self._intelflow_store.episodes if e.id not in known), None)
        if ep is not None:
            self._cap_new(ep.id, source)

    def _intelflow_finished(self, ep_id, pilots, unnamed, note, seconds):
        super()._intelflow_finished(ep_id, pilots, unnamed, note, seconds)
        ep = self._intelflow_store.get(ep_id)
        if ep is None:
            return
        if pilots and not self._intelflow_can_recheck():
            self._intelflow_set_status(
                f"{_plural(len(pilots), 'pilot')} read in {seconds:.1f}s"
                + (f" ({note})" if note else "") + ".", FG_GREEN)
        if self._its().cap_ready in ("", ep_id):    # else he picked another meanwhile
            self._cap_show(ep_id, fresh=True)
        self._cap_auto_send(ep)

    def _intelflow_episode_updated(self, ep_id):
        """A capture's names changed (a re-check, a fixed name)."""
        if ep_id == self._its().cap_ready:
            self._cap_refresh_summary()

    def _intelflow_blues_changed(self):
        super()._intelflow_blues_changed()
        self._cap_refresh_summary()

    def _intelflow_delete(self):
        super()._intelflow_delete()
        self._cap_refresh_summary()

    # The Advanced Capture window merges its scans into one list. That list is
    # kept as ONE capture (updated by every scan and edit), so it is sent and
    # listed like any other. The first scan after it was sent starts a new one.

    def _ovscan_get_window(self):
        win = super()._ovscan_get_window()
        win.on_hide = self._adv_window_closed
        win.a.settings_changed = self._on_capture_settings_changed
        return win

    def _ovscan_start_job(self, kind, payload, status):
        self._its().adv_live = kind == "pixels"     # else a file or the clipboard
        super()._ovscan_start_job(kind, payload, status)

    def _ovscan_finish(self, parsed, *args, **kwargs):
        its = self._its()
        if parsed.rows:
            if its.adv_sent:
                self._ovscan_clear()
            its.adv_foreign = its.adv_foreign or not its.adv_live
        super()._ovscan_finish(parsed, *args, **kwargs)
        if parsed.rows:
            self._adv_sync(scanned=True)

    def _ovscan_clear(self):
        super()._ovscan_clear()
        its = self._its()
        its.adv_ep, its.adv_sent, its.adv_foreign = "", False, False

    def _ovscan_remove(self, numbers):
        super()._ovscan_remove(numbers)
        self._adv_sync()

    def _ovscan_rename(self, number, name):
        super()._ovscan_rename(number, name)
        self._adv_sync()

    def _ovscan_apply_recheck(self, buckets, canonical):
        super()._ovscan_apply_recheck(buckets, canonical)
        its = self._its()
        if its.adv_ep and its.adv_ep not in its.cap_sent:
            self._adv_sync()

    def _adv_sync(self, *, scanned: bool = False) -> None:
        """Bring the capture of the Advanced Capture window up to date."""
        its = self._its()
        session = self._ovscan_session
        ep = self._intelflow_store.get(its.adv_ep) if its.adv_ep else None
        made = ep is None
        if made:
            if not session.pilots and not session.unnamed_by_hull:
                return
            ep = ie.new_episode("Advanced Capture", session.scans)
            its.adv_ep = ep.id
        was = self._cap_wire_id(ep)
        ep.captures = session.scans
        ep.pilots = intel_flow_wiring.episode_pilots(session, {})
        ep.unnamed = sorted(
            hull for hull, n in session.unnamed_by_hull.items() for _ in range(n)
        )
        ep.status = "ready"
        if its.adv_foreign:
            ep.source = _NOT_LIVE_SOURCE
        if scanned:
            ep.created = time.time()
        if made:
            self._intelflow_store.add(ep)
        self._intelflow_save()
        self._intelflow_render()
        if scanned:
            self._cap_new(ep.id)
            win = self._ovscan_window
            if win is None or not win.is_shown():   # closed while this was read
                self._cap_auto_send(ep)
        elif made or (ep.id in its.cap_sent and self._cap_wire_id(ep) != was):
            its.cap_sent.discard(ep.id)             # corrected after it was sent
            self._cap_show(ep.id, fresh=True)
        else:
            self._cap_refresh_summary()

    def _adv_window_closed(self) -> None:
        its = self._its()
        ep = self._intelflow_store.get(its.adv_ep) if its.adv_ep else None
        if ep is not None and ep.id not in its.cap_sent:
            self._cap_auto_send(ep)

    def _on_capture_settings_changed(self) -> None:
        self._save_config()
        self._sync_name_check_ui()

    def _sync_name_check_ui(self) -> None:
        """Show "Check names again" while the name check is on, and the line
        saying who checks the names while it is off."""
        on = self._intelflow_can_recheck()
        btn = getattr(self, "_intelflow_recheck_btn", None)
        line = getattr(self, "_lbl_cap_names", None)
        try:
            if btn is not None and on != bool(btn.winfo_manager()):
                if on:
                    kids = btn.master.winfo_children()
                    btn.pack(side=tk.LEFT, padx=(0, 6), before=kids[kids.index(btn) + 1])
                else:
                    btn.pack_forget()
            if line is not None and on == bool(line.winfo_manager()):
                if on:
                    line.pack_forget()
                else:
                    line.pack(fill=tk.X, padx=8, after=self._lbl_cap_hint)
        except tk.TclError:
            return
        self._intelflow_render()

    # -- layout -------------------------------------------------------------

    def _fit_header_bar(self, _event=None) -> None:
        """BA4: omit the pilot name label first when the header bar narrows so
        HUB badge, EVE clock, and Log in with EVE stay whole at 780x560 / 150% DPI."""
        if getattr(self, "_header_fitting", False):
            return
        bar = getattr(self, "_header_bar", None)
        title = getattr(self, "_lbl_title", None)
        pilot_hdr = getattr(self, "_lbl_pilot_hdr", None)
        clock = getattr(self, "_lbl_clock", None)
        hub = getattr(self, "_lbl_hub_badge", None)
        btn = getattr(self, "_btn_eve_login", None)
        if None in (bar, title, pilot_hdr, clock, hub, btn):
            return
        self._header_fitting = True
        try:
            bar_w = bar.winfo_width()
            if bar_w <= 100:
                return
            needed = (
                title.winfo_reqwidth()
                + pilot_hdr.winfo_reqwidth()
                + clock.winfo_reqwidth()
                + hub.winfo_reqwidth()
                + btn.winfo_reqwidth()
                + 64
            )
            if bar_w < needed:
                if pilot_hdr.winfo_manager() == "pack":
                    pilot_hdr.pack_forget()
            else:
                if not pilot_hdr.winfo_manager():
                    pilot_hdr.pack(side=tk.LEFT, padx=(10, 8), after=title)
        except tk.TclError:
            pass
        finally:
            self._header_fitting = False

    def _build_header(self) -> None:
        bar = tk.Frame(self.root, bg=BG_DARK, pady=6)
        bar.pack(fill=tk.X, padx=12)
        self._header_bar = bar
        self._header_fitting = False
        self._lbl_title = tk.Label(bar, text="FCToolPilot", font=("Consolas", 14, "bold"),
                                   fg=FG_ACCENT, bg=BG_DARK)
        self._lbl_title.pack(side=tk.LEFT)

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
        _init_pilots = self._configured_pilots()
        self._lbl_pilot_hdr = tk.Label(
            bar, text=_format_pilot_header_text(_init_pilots),
            font=("Consolas", 9), fg=(FG_ACCENT if not _init_pilots else FG_DIM),
            bg=BG_DARK, cursor="hand2",
        )
        self._lbl_pilot_hdr.pack(side=tk.LEFT, padx=(10, 8), after=self._lbl_title)
        self._lbl_pilot_hdr.bind("<Button-1>", lambda _e: self._open_pilot_picker())
        bar.bind("<Configure>", self._fit_header_bar, add="+")
        self._fit_header_bar()
        # Quiet update strip directly under header bar: hidden (0 px) when no update,
        # never clips clock/HUB badge/EVE login at 780x560 or 150% DPI scaling.
        self._update_strip = tk.Frame(self.root, bg=BG_DARK)
        self._update_link = tk.Label(
            self._update_strip, text="", font=("Consolas", 9, "bold"),
            fg=FG_GREEN, bg=BG_DARK, cursor="hand2", anchor="e",
        )
        self._update_link.pack(side=tk.RIGHT, padx=12, pady=(0, 3))
        self._update_link.bind("<Button-1>", self._on_update_link_click)
        attach_tooltip(self._update_link, "")
        self._refresh_eve_login_button()

    def _build_notebook(self) -> None:
        self._nb = ttk.Notebook(self.root)
        self._nb.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
        self._nb.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        self._tab_fleet = tk.Frame(self._nb, bg=BG_DARK)
        self._nb.add(self._tab_fleet, text="Fleet")
        self._build_fleet_tab(self._tab_fleet)

        self._tab_chars = tk.Frame(self._nb, bg=BG_DARK)
        self._nb.add(self._tab_chars, text="Characters")
        self._build_characters_tab(self._tab_chars)

        self._tab_previews = tk.Frame(self._nb, bg=BG_DARK)
        self._nb.add(self._tab_previews, text="Previews")
        self._build_previews_tab(self._tab_previews)

        self._tab_intel: tk.Frame | None = None
        self._tab_map: tk.Frame | None = None

        self._tab_settings = tk.Frame(self._nb, bg=BG_DARK)
        self._nb.add(self._tab_settings, text="Settings")
        self._build_settings_tab(self._tab_settings)

    # -- Previews tab & PreviewWiringMixin host hooks (Step 6b Part 1) ------

    def _preview_app_name(self) -> str:
        return "FCPilot"

    def _preview_is_tiles_active(self) -> bool:
        """True iff FCPilot itself is currently showing native tiles (not blocked by FCTool)."""
        pcfg = self.config.get("preview") if isinstance(getattr(self, "config", None), dict) else None
        mode = str((pcfg or {}).get("mode") or "off")
        return mode == "native" and not bool(getattr(self, "_preview_blocked_by", ""))

    def _preview_clear_char_tile_data(self, key: str) -> None:
        """Drop all local tile state and cached implant verdict for *key* immediately."""
        k = str(key or "").strip().casefold()
        if not k:
            return
        for attr in (
            "_overlay_states",
            "_overlay_state_ts",
            "_preview_implant_labels",
            "_preview_implant_ts",
        ):
            d = getattr(self, attr, None)
            if isinstance(d, dict):
                d.pop(k, None)

    def _preview_all_known_chars(self):
        known = super()._preview_all_known_chars()
        try:
            for k in self._snapshot_eve_accounts():
                kk = str(k or "").strip().lower()
                if kk:
                    known.add(kk)
        except Exception:
            pass
        return known

    def _preview_init_pilot_state(self) -> None:
        self._config_rev = 0
        self._overlay = None
        self._overlay_states = {}
        self._overlay_state_ts = {}
        self._overlay_fleet_retry_at = {}
        self._overlay_thumbs_fn = lambda: []
        self._info_tiles = None
        self.fleet_templates = None
        self._account_map = None
        self._account_hint_cache = None
        self._preview_owner_lock = None
        self._preview_blocked_by = ""
        self._preview_excluded = set()
        self._preview_last_external_hwnd = None
        self._preview_tiles = {}
        self._preview_video_labels = {}
        self._preview_tile_rects = {}
        self._preview_hwnd_account = {}
        self._preview_login_acct = {}
        self._preview_clients = {}
        self._preview_hotkeys = None
        self._preview_hotkey_map = {}
        self._preview_hotkey_status = ""
        self._preview_hotkey_status_lbl = None
        self._preview_hotkeys_gated = False
        self._preview_gate_miss = 0
        self._preview_retop_until = 0.0
        self._preview_last_retop_mono = 0.0
        self._preview_last_fg_hwnd = None
        self._preview_last_hidden = frozenset()
        self._preview_after_id = None
        self._preview_fast_drain_after_id = None
        self._preview_pending_switch = None
        self._preview_fresh_switch = None
        self._preview_fast_drain_logged_at = None
        self._preview_spawn_retry = {}
        self._preview_eveo_resume = False
        self._preview_diff_stale = False
        self._preview_intel = {}
        self._preview_intel_reach = {}
        self._preview_implant_labels = {}
        self._preview_implant_ts = {}
        self._preview_implant_table = None
        self._preview_implant_logged_at = None
        self._preview_disabled_session = False
        self._preview_tick_count = 0
        self._preview_tick_fails = 0
        self._preview_last_key = ""
        self._preview_active_hwnd = None
        self._preview_caption_memo = None
        self._preview_find_clients = eve_client_tracker.find_clients
        self._preview_snapshot_windows = eve_client_tracker.snapshot_windows
        self._preview_hotkey_factory = hotkey_service.HotkeyService
        self._preview_damage = damage_flash.DamageFlashTracker()
        self._preview_ewar = ewar_state.EwarTracker()
        self._preview_ewar_since = {}
        self._preview_gamelog = None
        self._preview_gamelog_scope_last = None
        self._preview_wants_gamelog = False
        self._gamelog_scope_last = _GAMELOG_SCOPE_UNSET
        self._gamelog_dir_active = ""
        self._preview_layer_hp = {}
        self._preview_decloak_until = {}
        self._preview_decloak_since = {}
        self._preview_decloak_audio_at = 0.0
        self._preview_gamelog_factory = gamelog_monitor.GamelogMonitor
        self._preview_lost_focus_since = None
        self._preview_win32 = None
        self._preview_thumb_backend = None
        self._preview_backend_factory = x11_thumbs.make_backend
        self._preview_monitor_win32 = None
        self._preview_move_win32 = None
        self._preview_pin_retries = set()
        self._preview_account_heal_rev = None
        self._preview_status = ""
        self._preview_status_label = None
        self._preview_shown_summary_lbl = None
        self._preview_summary_keys_last = None
        self._btn_preview_toggle = None
        self._preview_var_shadow = {}
        # Job 7 (Part 3): same startup order as fc_gui.py — fit-height migration,
        # AccountMap creation & load, default-slot migration (gated on
        # account_slots_migrated), then fill-only slot heal.
        self._preview_migrate_fit_height_default()
        cfg_dir = os.path.dirname(os.path.abspath(self._config_path)) if getattr(self, "_config_path", "") else app_path.app_dir()
        sidecar_path = os.path.join(cfg_dir, "account_char_map.json")
        try:
            self._account_map = eve_account.AccountMap(
                win32=eve_account.real_win32(),
                log_reader=eve_account.read_launcher_log_records,
                store=eve_account.FileStore(sidecar_path),
                clock=time.time,
                aliases=lambda: self._preview_cfg().get("account_aliases", {}),
                hint=lambda _acct_id: None,
            )
        except Exception:
            log.warning("[account] AccountMap init failed; using per-character positions")
            self._account_map = None
        if self._account_map is not None and self._preview_cfg().get("account_identity", True):
            try:
                self._account_map.load()
            except eve_account.CorruptSidecar as _cs:
                try:
                    if _cs.raw is not None:
                        with open(sidecar_path + ".corrupt", "w", encoding="utf-8", newline="") as _cf:
                            _cf.write(_cs.raw)
                    log.warning("[account] sidecar corrupt; preserved copy, starting empty")
                except Exception:
                    log.warning("[account] could not preserve corrupt sidecar")
            except Exception:
                log.warning("[account] sidecar load failed; starting empty")
        self._preview_migrate_default_slots()
        self._preview_account_heal_rev = None
        self._preview_maybe_heal_account_slots(self._preview_cfg(), self._account_map)

    def _virtual_screen_bounds(self) -> tuple[int, int, int, int]:
        """Return (x0, y0, x1, y1) of the virtual desktop across all monitors."""
        if sys.platform == "win32":
            try:
                import ctypes
                u = ctypes.windll.user32
                x0 = int(u.GetSystemMetrics(76))   # SM_XVIRTUALSCREEN
                y0 = int(u.GetSystemMetrics(77))   # SM_YVIRTUALSCREEN
                w = int(u.GetSystemMetrics(78))    # SM_CXVIRTUALSCREEN
                h = int(u.GetSystemMetrics(79))    # SM_CYVIRTUALSCREEN
                if w > 0 and h > 0:
                    return (x0, y0, x0 + w, y0 + h)
            except Exception:
                pass
        root = getattr(self, "root", None)
        if root is not None:
            try:
                return (0, 0, int(root.winfo_screenwidth()), int(root.winfo_screenheight()))
            except Exception:
                pass
        return (0, 0, 1920, 1080)

    def _overlay_cfg(self) -> dict[str, Any]:
        return {}

    def _overlay_seed_rules_if_empty(self) -> None:
        return None

    def _overlay_start_poller(self) -> None:
        return None

    def _overlay_stop_poller(self) -> None:
        return None

    def _overlay_enable(self) -> None:
        return None

    def _overlay_disable(self) -> None:
        return None

    def _open_overlay_rules_dialog(self, *_a, **_kw) -> None:
        return None

    def _ozone_on_cyno_active(self, *_a, **_kw) -> None:
        return None

    # Step 6b: single shared GamelogMonitor (Part 2) + hotkeys & cycle groups (Part 3).
    # _preview_arm_fast_drain / _preview_cancel_fast_drain are inherited from PreviewWiringMixin.
    def _preview_start_gamelog(self) -> None:
        self._preview_wants_gamelog = True
        self._sync_gamelog_monitor()

    def _preview_stop_gamelog(self) -> None:
        self._preview_wants_gamelog = False
        self._sync_gamelog_monitor()

    def _preview_sync_gamelog_scope(self) -> None:
        self._sync_gamelog_monitor()

    def _preview_restart_hotkeys(self):
        cfg = self._preview_cfg()
        live_keys = {c.key for c in self._preview_clients.values() if not c.is_login}
        bindings, actions, errors = self._preview_hotkey_bindings(
            cfg.get("hotkeys", {}), live_keys
        )
        # Avoid stealing FCPilot's Intel/Overview scan hotkey when the Intel tab is ON.
        if bool((self.config.get("optional_modules") or {}).get("intel", False)):
            ov_combo = str((self.config.get("overview_scan") or {}).get("hotkey") or "").strip()
            if ov_combo:
                try:
                    ov_mv = hotkey_service.parse_hotkey(ov_combo)
                except ValueError:
                    ov_mv = None
                if ov_mv is not None:
                    for hk_id, mv in list(bindings.items()):
                        if mv == ov_mv:
                            act = actions.pop(hk_id, None)
                            bindings.pop(hk_id, None)
                            desc = self._preview_describe_hotkey_action(act)
                            errors.append(f"{desc}: already used by Advanced Capture ({ov_combo})")
        self._preview_hotkey_map = actions
        gated = bool(getattr(self, "_preview_hotkeys_gated", False))
        svc = self._preview_hotkeys
        if svc is None:
            svc = self._preview_hotkey_factory()
            self._preview_hotkeys = svc
            if gated:
                svc.suspend()
            svc.start(bindings)
        else:
            if gated:
                svc.suspend()
            svc.restart(bindings)
        if not gated and getattr(svc, "suspended", False):
            svc.resume()
        self._preview_surface_hotkey_problems(svc, errors)
        return svc

    def _ovscan_restart_hotkey(self):
        # AL1: Release Overview scan's old binding first, then let previews release
        # any key matching the new Overview scan hotkey (and reclaim any old freed
        # key) BEFORE Overview scan claims its new binding.
        self._ovscan_stop_hotkey()
        if getattr(self, "_preview_hotkeys", None) is not None:
            try:
                self._preview_restart_hotkeys()
            except Exception:
                log.exception("[preview] hotkey refresh before overview scan restart failed")
        return super()._ovscan_restart_hotkey()

    def _preview_sync_native_widgets(self) -> None:
        spin_h = getattr(self, "_preview_tileh_spin", None)
        if spin_h is not None:
            try:
                fit_on = bool(self._preview_cfg().get("fit_height", True))
                spin_h.configure(state="disabled" if fit_on else "normal")
            except tk.TclError:
                pass
        if not preview_wiring.PreviewWiringMixin._preview_text_band_supported():
            for widget in getattr(self, "_preview_text_band_widgets", ()):
                try:
                    widget.configure(state="disabled")
                except tk.TclError:
                    pass

    def _preview_set_mode(self, new_mode: str):
        super()._preview_set_mode(new_mode)
        if new_mode == "off":
            self._preview_set_hotkey_status("")
        self._refresh_preview_toggle_button()

    def _refresh_preview_toggle_button(self) -> None:
        btn = getattr(self, "_btn_preview_toggle", None)
        if btn is not None:
            is_on = str(self._preview_cfg().get("mode") or "off") == "native"
            try:
                btn.configure(
                    text="Previews: ON  (click to turn off)" if is_on else "Previews: OFF  (click to turn on)",
                    bg=FG_GREEN if is_on else BG_ENTRY,
                    fg=BG_DARK if is_on else FG_TEXT,
                )
            except tk.TclError:
                pass
        lbl = getattr(self, "_preview_status_label", None)
        if lbl is not None:
            try:
                lbl.configure(text=self._preview_status_text())
            except tk.TclError:
                pass

    def _on_preview_toggle_click(self) -> None:
        cur = str(self._preview_cfg().get("mode") or "off")
        self._preview_set_mode("off" if cur == "native" else "native")

    def _build_previews_tab(self, parent: tk.Frame) -> None:
        """Always-visible Previews tab (Step 6b Part 1: tiles, layout, display, chars)."""
        cfg = self._preview_cfg()
        wrap = tk.Frame(parent, bg=BG_DARK)
        wrap.pack(fill=tk.BOTH, expand=True)
        canvas = tk.Canvas(wrap, bg=BG_DARK, highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(wrap, orient=tk.VERTICAL, command=canvas.yview)
        body = tk.Frame(canvas, bg=BG_DARK)
        cw = canvas.create_window((0, 0), window=body, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        def _sync_scroll(_e=None):
            try:
                self._fit_scroll_region(canvas)
                if body.winfo_reqheight() > max(1, canvas.winfo_height()):
                    if not sb.winfo_manager():
                        sb.pack(side=tk.RIGHT, fill=tk.Y, before=canvas)
                else:
                    if sb.winfo_manager():
                        sb.pack_forget()
            except tk.TclError:
                pass

        body.bind("<Configure>", _sync_scroll)
        canvas.bind("<Configure>", lambda e: (canvas.itemconfigure(cw, width=e.width), _sync_scroll()))
        self._register_scroll_canvas(canvas)

        # Top control bar: single clear On/Off button + live status
        top = tk.Frame(body, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
                       highlightbackground=BORDER_COLOR, highlightthickness=1)
        top.pack(fill=tk.X, padx=10, pady=(10, 6))
        tr = tk.Frame(top, bg=BG_PANEL)
        tr.pack(fill=tk.X, padx=10, pady=8)
        self._btn_preview_toggle = tk.Button(
            tr,
            text="Previews: OFF  (click to turn on)",
            font=("Consolas", 10, "bold"),
            relief=tk.RIDGE, bd=1, padx=12, pady=4,
            cursor="hand2",
            command=self._on_preview_toggle_click,
        )
        self._btn_preview_toggle.pack(side=tk.LEFT)
        self._preview_status_label = tk.Label(
            tr, text=self._preview_status_text(),
            font=("Consolas", 9), fg=FG_DIM, bg=BG_PANEL, anchor="w", justify=tk.LEFT, wraplength=380,
        )
        self._preview_status_label.pack(side=tk.LEFT, padx=(12, 0), fill=tk.X, expand=True)
        self._preview_status_label.bind(
            "<Configure>",
            lambda e, _lbl=self._preview_status_label: _lbl.configure(wraplength=max(140, e.width - 8)),
        )
        self._refresh_preview_toggle_button()

        # Size & Opacity
        sz = tk.LabelFrame(body, text="Tile size & opacity", font=("Consolas", 9, "bold"),
                           fg=FG_ACCENT, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        sz.pack(fill=tk.X, padx=10, pady=(0, 6))
        sr1 = tk.Frame(sz, bg=BG_PANEL)
        sr1.pack(fill=tk.X, padx=8, pady=(6, 4))
        self._preview_tilew_var = tk.IntVar(
            value=preview_layout.clamp_size(
                cfg.get("tile_w", 384), preview_layout.MIN_TILE_BODY_H
            )[0]
        )
        self._preview_tileh_var = tk.IntVar(
            value=preview_layout.full_h(
                cfg.get("tile_body_h", 216), preview_tile.STRIP_H
            )
        )
        self._preview_uniform_var = tk.BooleanVar(value=bool(cfg.get("uniform_size", True)))
        self._preview_fit_height_var = tk.BooleanVar(value=bool(cfg.get("fit_height", True)))
        self._preview_opacity_var = tk.DoubleVar(value=float(cfg.get("opacity_inactive", 0.92)))

        tk.Label(sr1, text="Width:", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._preview_tilew_spin = tk.Spinbox(
            sr1, from_=160, to=960, increment=16, width=5,
            textvariable=self._preview_tilew_var, font=("Consolas", 9),
            bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
            command=lambda: self._preview_apply_native_state(debounce_save=True),
        )
        self._preview_tilew_spin.bind("<KeyRelease>", lambda _e: self._preview_apply_native_state(debounce_save=True))
        self._preview_tilew_spin.pack(side=tk.LEFT, padx=(4, 12))
        tk.Label(sr1, text="Height:", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._preview_tileh_spin = tk.Spinbox(
            sr1,
            from_=preview_layout.full_h(preview_layout.MIN_TILE_BODY_H, preview_tile.STRIP_H),
            to=1600, increment=8, width=5,
            textvariable=self._preview_tileh_var, font=("Consolas", 9),
            bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
            command=lambda: self._preview_apply_native_state(debounce_save=True),
        )
        self._preview_tileh_spin.bind("<KeyRelease>", lambda _e: self._preview_apply_native_state(debounce_save=True))
        self._preview_tileh_spin.configure(
            state="disabled" if self._preview_fit_height_var.get() else "normal"
        )
        self._preview_tileh_spin.pack(side=tk.LEFT, padx=(4, 12))
        tk.Checkbutton(sr1, text="Same size for all", variable=self._preview_uniform_var,
                       command=self._preview_apply_native_state, font=("Consolas", 9),
                       fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                       activebackground=BG_PANEL, activeforeground=FG_TEXT).pack(side=tk.LEFT, padx=(0, 8))
        tk.Checkbutton(sr1, text="Fit height", variable=self._preview_fit_height_var,
                       command=self._preview_toggle_fit_height, font=("Consolas", 9),
                       fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                       activebackground=BG_PANEL, activeforeground=FG_TEXT).pack(side=tk.LEFT)

        sr2 = tk.Frame(sz, bg=BG_PANEL)
        sr2.pack(fill=tk.X, padx=8, pady=(0, 6))
        tk.Label(sr2, text="Opacity:", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        tk.Scale(sr2, from_=0.20, to=1.00, resolution=0.05, orient=tk.HORIZONTAL,
                 variable=self._preview_opacity_var, length=200,
                 bg=BG_PANEL, fg=FG_TEXT, highlightthickness=0, troughcolor=BG_ENTRY,
                 command=lambda _v: self._preview_apply_native_state(debounce_save=True)).pack(side=tk.LEFT, padx=(6, 0))

        # Layout
        lay = tk.LabelFrame(body, text="Layout", font=("Consolas", 9, "bold"),
                            fg=FG_ACCENT, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        lay.pack(fill=tk.X, padx=10, pady=(0, 6))
        lr = tk.Frame(lay, bg=BG_PANEL)
        lr.pack(fill=tk.X, padx=8, pady=6)
        self._preview_lock_var = tk.BooleanVar(value=bool(cfg.get("lock_layout", False)))
        self._preview_snap_var = tk.BooleanVar(value=bool(cfg.get("snap_enabled", True)))
        tk.Checkbutton(lr, text="Lock layout", variable=self._preview_lock_var,
                       command=self._preview_apply_native_state, font=("Consolas", 9),
                       fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                       activebackground=BG_PANEL, activeforeground=FG_TEXT).pack(side=tk.LEFT, padx=(0, 10))
        tk.Checkbutton(lr, text="Snap to edges", variable=self._preview_snap_var,
                       command=self._preview_apply_native_state, font=("Consolas", 9),
                       fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                       activebackground=BG_PANEL, activeforeground=FG_TEXT).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Button(lr, text="Arrange grid", style="Dark.TButton",
                   command=self._preview_arrange_grid).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(lr, text="Reset layout", style="Dark.TButton",
                   command=self._preview_reset_layout).pack(side=tk.LEFT, padx=(0, 6))
        bmp = ttk.Button(lr, text="Monitor pinning…", style="Dark.TButton",
                         command=self._open_preview_monitor_pin_dialog)
        bmp.pack(side=tk.LEFT)
        attach_tooltip(
            bmp,
            "Assign each character's EVE client to a monitor -- it moves there "
            "on login (needs previews ON). Apply moves them anytime.",
        )
        lr2 = tk.Frame(lay, bg=BG_PANEL)
        lr2.pack(fill=tk.X, padx=8, pady=(0, 6))
        self._preview_account_slots_var = tk.BooleanVar(
            value=bool(cfg.get("account_slots", True))
        )
        cb_acct = tk.Checkbutton(
            lr2, text="Keep preview position per account",
            variable=self._preview_account_slots_var,
            command=self._preview_toggle_account_slots, font=("Consolas", 9),
            fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
            activebackground=BG_PANEL, activeforeground=FG_TEXT,
        )
        cb_acct.pack(side=tk.LEFT)
        attach_tooltip(
            cb_acct,
            "Keep one tile position per EVE account so an alt shares the same spot "
            "as your main and the login screen keeps it. Stays strictly on this PC. "
            "If an account cannot be read, positions work per character.",
        )

        # Display & borders
        disp = tk.LabelFrame(body, text="Display & borders", font=("Consolas", 9, "bold"),
                             fg=FG_ACCENT, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        disp.pack(fill=tk.X, padx=10, pady=(0, 6))
        dr1 = tk.Frame(disp, bg=BG_PANEL)
        dr1.pack(fill=tk.X, padx=8, pady=(6, 2))
        dr2 = tk.Frame(disp, bg=BG_PANEL)
        dr2.pack(fill=tk.X, padx=8, pady=(0, 2))
        dr2b = tk.Frame(disp, bg=BG_PANEL)
        dr2b.pack(fill=tk.X, padx=8, pady=(0, 2))
        dr3 = tk.Frame(disp, bg=BG_PANEL)
        dr3.pack(fill=tk.X, padx=8, pady=(0, 2))
        self._preview_captions_var = tk.BooleanVar(value=bool(cfg.get("captions", True)))
        self._preview_highlight_var = tk.BooleanVar(value=bool(cfg.get("highlight_active", True)))
        self._preview_hide_active_var = tk.BooleanVar(value=bool(cfg.get("hide_active", False)))
        self._preview_hide_login_var = tk.BooleanVar(value=bool(cfg.get("hide_login", False)))
        self._preview_hide_lost_focus_var = tk.BooleanVar(value=bool(cfg.get("hide_on_lost_focus", False)))
        self._preview_minimize_inactive_var = tk.BooleanVar(value=bool(cfg.get("minimize_inactive", False)))
        self._preview_labels_on_video_var = tk.BooleanVar(value=bool(cfg.get("labels_on_video", True)))
        self._preview_show_location_var = tk.BooleanVar(value=bool(cfg.get("show_location", True)))
        self._preview_implant_icon_var = tk.BooleanVar(value=bool(cfg.get("implant_icon", True)))
        for row_f, label, var, tip in (
            (dr1, "Show character names", self._preview_captions_var, ""),
            (dr1, "Highlight active border", self._preview_highlight_var, ""),
            (dr1, "Hide active tile", self._preview_hide_active_var, ""),
            (dr2, "Hide login windows", self._preview_hide_login_var, ""),
            (dr2, "Hide when EVE loses focus", self._preview_hide_lost_focus_var, ""),
            (dr2b, "Minimize inactive clients", self._preview_minimize_inactive_var, ""),
            (
                dr3,
                "Ship name",
                self._preview_labels_on_video_var,
                "Show each pilot's ship type on the tile's single bottom line. "
                "With Show location also on, the system comes first and the ship "
                "second, on that same line. The font shrinks to fit a long name.",
            ),
            (
                dr3,
                "Show location",
                self._preview_show_location_var,
                "Puts each pilot's current system at the front of the same "
                "bottom line as the ship type, separated by a dot. The font "
                "shrinks to fit a long name.",
            ),
            (
                dr3,
                "Implant icon",
                self._preview_implant_icon_var,
                "Mark previews whose pilot is flying with implants worth losing "
                "-- hover the icon to see which sets, mindlinks and hardwirings. "
                "Uses the same designation as 'Save my implants', and needs that "
                "character signed in with the implants scope.",
            ),
        ):
            cb = tk.Checkbutton(
                row_f, text=label, variable=var,
                command=self._preview_apply_native_state, font=("Consolas", 9),
                fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                activebackground=BG_PANEL, activeforeground=FG_TEXT,
            )
            cb.pack(side=tk.LEFT, padx=(0, 10))
            if tip:
                attach_tooltip(cb, tip)
        bnm = ttk.Button(dr2b, text="Never minimize…", style="Dark.TButton",
                         command=self._open_preview_never_minimize_dialog)
        bnm.pack(side=tk.LEFT, padx=(0, 6))
        attach_tooltip(
            bnm,
            "Pick characters that should stay open and never be minimized "
            "by 'Minimize inactive clients'.",
        )
        # Label placement row (Windows only for 'Text over video').
        dr_text = tk.Frame(disp, bg=BG_PANEL)
        dr_text.pack(fill=tk.X, padx=8, pady=(0, 4))
        _band_ok = preview_wiring.PreviewWiringMixin._preview_text_band_supported()
        self._preview_text_placement_var = tk.StringVar(
            value=("over_video" if _band_ok
                   and preview_wiring.PreviewWiringMixin._preview_text_band_wanted(cfg)
                   else "caption"))
        _band_wine_tip = ("" if _band_ok else
                          " Text over video needs Windows -- it is not available "
                          "under Wine / Proton, so previews keep the Caption layout here.")
        _place_tip = (
            "Where each preview draws its bottom line and the DECLOAKED banner. "
            "Caption: in strips below the video, which take their height out of "
            "the picture. Text over video: on a translucent band over the bottom "
            "of the picture, so the text costs no picture height."
            + _band_wine_tip
        )
        lbl_place = tk.Label(dr_text, text="Label text:", font=("Consolas", 9),
                             fg=FG_TEXT, bg=BG_PANEL)
        lbl_place.pack(side=tk.LEFT, padx=(0, 4))
        attach_tooltip(lbl_place, _place_tip)
        self._preview_text_placement_buttons = {}
        for _value, _text in (("caption", "Caption"), ("over_video", "Text over video")):
            seg = tk.Radiobutton(
                dr_text, text=_text, value=_value, indicatoron=False,
                variable=self._preview_text_placement_var,
                command=self._preview_apply_native_state, font=("Consolas", 9),
                fg=FG_TEXT, bg=BG_ENTRY, selectcolor=BG_SELECT,
                activebackground=BG_ENTRY, activeforeground=FG_TEXT,
                disabledforeground=FG_DIM,
                offrelief=tk.RIDGE, bd=1, padx=8, pady=1, cursor="hand2",
            )
            seg.pack(side=tk.LEFT, padx=(0, 4 if _value == "caption" else 12))
            attach_tooltip(seg, _place_tip)
            self._preview_text_placement_buttons[_value] = seg
        _band_default = preview_band.TEXT_COLOR_DEFAULT
        _band_color_tip = (
            "Click to choose the color of the text drawn over the video (the "
            "'Text over video' layout; Caption keeps the default label color). "
            f"Right-click to reset to {_band_default}." + _band_wine_tip
        )
        lbl_band_color = tk.Label(dr_text, text="Text color:", font=("Consolas", 9),
                                  fg=FG_TEXT, bg=BG_PANEL)
        lbl_band_color.pack(side=tk.LEFT, padx=(0, 4))
        attach_tooltip(lbl_band_color, _band_color_tip)
        self._preview_text_over_video_color_var = tk.StringVar(
            value=normalize_hex_color(cfg.get("text_over_video_color"), _band_default)
        )
        sw_band = make_color_swatch(
            dr_text, self._preview_text_over_video_color_var, _band_default,
            title="Text over video color",
            on_change=self._preview_apply_native_state,
        )
        sw_band.pack(side=tk.LEFT, padx=(0, 12))
        attach_tooltip(sw_band, _band_color_tip)
        self._preview_text_over_video_color_swatch = sw_band
        self._preview_band_background_var = tk.BooleanVar(
            value=preview_wiring.PreviewWiringMixin._preview_band_background_wanted(cfg)
        )
        cb_band_bg = tk.Checkbutton(
            dr_text, text="Band background",
            variable=self._preview_band_background_var,
            command=self._preview_apply_native_state, font=("Consolas", 9),
            fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
            activebackground=BG_PANEL, activeforeground=FG_TEXT,
            disabledforeground=FG_DIM,
        )
        cb_band_bg.pack(side=tk.LEFT)
        attach_tooltip(
            cb_band_bg,
            "Ticked: the text sits on a translucent dark band. Unticked: no band "
            "-- the text is drawn straight over the video with a thin black "
            "outline so it stays readable. The DECLOAKED banner always keeps its "
            "yellow background. Only used by 'Text over video'." + _band_wine_tip,
        )
        self._preview_band_background_check = cb_band_bg
        self._preview_text_band_widgets = (
            *self._preview_text_placement_buttons.values(), sw_band, cb_band_bg
        )
        self._preview_login_hint_lbl = tk.Label(
            disp,
            text="Ship, system and implants need an EVE login (Characters tab).",
            font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL, anchor="w", justify=tk.LEFT,
        )
        self._preview_login_hint_lbl.pack(fill=tk.X, padx=10, pady=(0, 6))

        # Alerts (damage flash & EWAR icons — Step 6b Part 2)
        alerts = tk.LabelFrame(body, text="Alerts (damage flash & EWAR icons)",
                               font=("Consolas", 9, "bold"),
                               fg=FG_ACCENT, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        alerts.pack(fill=tk.X, padx=10, pady=(0, 6))
        ar1 = tk.Frame(alerts, bg=BG_PANEL)
        ar1.pack(fill=tk.X, padx=8, pady=(6, 2))
        ar2 = tk.Frame(alerts, bg=BG_PANEL)
        ar2.pack(fill=tk.X, padx=8, pady=(0, 6))

        self._preview_damage_flash_var = tk.BooleanVar(
            value=bool(cfg.get("damage_flash", True)))
        self._preview_dmg_npc_var = tk.BooleanVar(
            value=bool(cfg.get("damage_flash_npc", True)))
        self._preview_ewar_icons_var = tk.BooleanVar(
            value=preview_wiring.PreviewWiringMixin._preview_ewar_on(cfg))
        self._preview_decloak_flash_var = tk.BooleanVar(
            value=bool(cfg.get("decloak_flash", True)))
        self._preview_decloak_audio_var = tk.BooleanVar(
            value=bool(cfg.get("decloak_audio", False)))
        for label, var, tip in (
            ("Damage flash", self._preview_damage_flash_var, ""),
            ("NPC damage", self._preview_dmg_npc_var, ""),
            ("EWAR icons", self._preview_ewar_icons_var, ""),
            ("Decloak alert", self._preview_decloak_flash_var, ""),
            (
                "Decloak audio cue",
                self._preview_decloak_audio_var,
                'Plays a spoken "Decloaked" alert when it happens. Off by default.',
            ),
        ):
            cb = tk.Checkbutton(
                ar1, text=label, variable=var,
                command=self._preview_apply_native_state, font=("Consolas", 9),
                fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                activebackground=BG_PANEL, activeforeground=FG_TEXT,
            )
            cb.pack(side=tk.LEFT, padx=(0, 10))
            if tip:
                attach_tooltip(cb, tip)

        self._preview_dmg_color_var = tk.StringVar(
            value=normalize_hex_color(cfg.get("damage_flash_color"),
                                      damage_flash.PLAYER_COLOR_DEFAULT))
        self._preview_dmg_npc_color_var = tk.StringVar(
            value=normalize_hex_color(cfg.get("damage_flash_npc_color"),
                                      damage_flash.NPC_COLOR_DEFAULT))
        self._preview_dmg_window_var = tk.IntVar(
            value=max(1, int(damage_flash.coerce_window_s(cfg))))
        self._preview_dmg_cooldown_var = tk.IntVar(
            value=int(damage_flash.coerce_cooldown_s(cfg)))

        tk.Label(ar2, text="Player color:", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        sw_p = make_color_swatch(ar2, self._preview_dmg_color_var,
                                 damage_flash.PLAYER_COLOR_DEFAULT,
                                 title="Player damage color",
                                 on_change=self._preview_apply_native_state)
        sw_p.pack(side=tk.LEFT, padx=(4, 12))
        attach_tooltip(sw_p, "Click to pick player damage color. Right-click to reset.")

        tk.Label(ar2, text="NPC color:", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        sw_n = make_color_swatch(ar2, self._preview_dmg_npc_color_var,
                                 damage_flash.NPC_COLOR_DEFAULT,
                                 title="NPC damage color",
                                 on_change=self._preview_apply_native_state)
        sw_n.pack(side=tk.LEFT, padx=(4, 12))
        attach_tooltip(sw_n, "Click to pick NPC damage color. Right-click to reset.")

        tk.Label(ar2, text="Window (s):", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        sp_win = tk.Spinbox(ar2, from_=1, to=60, width=4,
                            textvariable=self._preview_dmg_window_var, font=("Consolas", 9),
                            bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
                            command=self._preview_apply_native_state)
        sp_win.bind("<KeyRelease>", lambda _e: self._preview_apply_native_state())
        sp_win.pack(side=tk.LEFT, padx=(4, 12))

        tk.Label(ar2, text="Cooldown (s):", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        sp_cd = tk.Spinbox(ar2, from_=0, to=60, width=4,
                           textvariable=self._preview_dmg_cooldown_var, font=("Consolas", 9),
                           bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
                           command=self._preview_apply_native_state)
        sp_cd.bind("<KeyRelease>", lambda _e: self._preview_apply_native_state())
        sp_cd.pack(side=tk.LEFT, padx=(4, 0))

        # Hotkeys & cycle groups (Step 6b Part 3)
        hk_box = tk.LabelFrame(body, text="Hotkeys & cycle groups",
                               font=("Consolas", 9, "bold"),
                               fg=FG_ACCENT, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        hk_box.pack(fill=tk.X, padx=10, pady=(0, 6))
        hr1 = tk.Frame(hk_box, bg=BG_PANEL)
        hr1.pack(fill=tk.X, padx=8, pady=(6, 4))
        ttk.Button(hr1, text="Hotkeys...", style="Dark.TButton",
                   command=self._open_preview_hotkeys_dialog).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(hr1, text="Cycle groups...", style="Dark.TButton",
                   command=self._open_preview_cycle_groups_dialog).pack(side=tk.LEFT, padx=(0, 12))
        self._preview_hotkeys_eve_only_var = tk.BooleanVar(
            value=bool(cfg.get("hotkeys_eve_only", False)))
        cbhke = tk.Checkbutton(
            hr1, text="Hotkeys only while EVE is focused",
            variable=self._preview_hotkeys_eve_only_var,
            command=self._preview_apply_native_state, font=("Consolas", 9),
            fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
            activebackground=BG_PANEL, activeforeground=FG_TEXT,
        )
        cbhke.pack(side=tk.LEFT)
        attach_tooltip(
            cbhke,
            "Registers preview hotkeys only while an EVE client is focused, "
            "so keys like Tab keep working in other apps.",
        )

        hr2 = tk.Frame(hk_box, bg=BG_PANEL)
        hr2.pack(fill=tk.X, padx=8, pady=(0, 6))
        _hk_status = getattr(self, "_preview_hotkey_status", "") or ""
        self._preview_hotkey_status_lbl = tk.Label(
            hr2, text=_hk_status, font=("Consolas", 9),
            fg=FG_ORANGE if _hk_status else FG_DIM, bg=BG_PANEL,
            anchor="w", justify=tk.LEFT, wraplength=660,
        )
        self._preview_hotkey_status_lbl.pack(fill=tk.X)
        self._preview_hotkey_status_lbl.bind(
            "<Configure>",
            lambda e, _lbl=self._preview_hotkey_status_lbl: _lbl.configure(wraplength=max(200, e.width - 8)),
        )
        attach_tooltip(
            self._preview_hotkey_status_lbl,
            "Warnings about global hotkeys that could not be registered "
            "(another app or Advanced Capture already uses that key).",
        )

        # Characters to show
        ch = tk.LabelFrame(body, text="Characters", font=("Consolas", 9, "bold"),
                           fg=FG_ACCENT, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        ch.pack(fill=tk.X, padx=10, pady=(0, 6))
        cr = tk.Frame(ch, bg=BG_PANEL)
        cr.pack(fill=tk.X, padx=8, pady=6)
        ttk.Button(cr, text="Characters to show...", style="Dark.TButton",
                   command=self._open_preview_previews_dialog).pack(side=tk.LEFT, padx=(0, 10))
        self._preview_shown_summary_lbl = tk.Label(
            cr, text="", font=("Consolas", 9),
            fg=FG_DIM, bg=BG_PANEL, anchor="w",
        )
        self._preview_shown_summary_lbl.pack(side=tk.LEFT)
        self._preview_update_shown_summary()

        # Note about privacy & EVE login
        preview_note_lbl = tk.Label(
            body,
            text="Without an EVE login, tiles show character names, active border, "
                 "damage flash, EWAR icons, and decloak alerts. With an EVE login "
                 "(Characters tab), tiles also show ship type, system, docked anchor, "
                 "online dot, and major-implant icon. Per-account tile positions and "
                 "all of this stay on this PC and never go to the fleet hub. Only one "
                 "of FCTool / FCPilot shows previews at a time.",
            font=("Consolas", 8), fg=FG_DIM, bg=BG_DARK, anchor="w", justify=tk.LEFT,
            wraplength=680,
        )
        preview_note_lbl.pack(fill=tk.X, padx=12, pady=(2, 10))
        preview_note_lbl.bind(
            "<Configure>",
            lambda e, _lbl=preview_note_lbl: _lbl.configure(wraplength=max(200, e.width - 8)),
        )

        self._preview_snapshot_native_vars()
        self._preview_sync_native_widgets()
        self._refresh_preview_login_hint()

    def _refresh_preview_login_hint(self) -> None:
        lbl = getattr(self, "_preview_login_hint_lbl", None)
        if lbl is None:
            return
        try:
            has_login = bool(self._signed_in_eve_names())
            if has_login:
                if lbl.winfo_manager():
                    lbl.pack_forget()
            else:
                if not lbl.winfo_manager():
                    lbl.pack(fill=tk.X, padx=10, pady=(0, 6))
        except tk.TclError:
            pass

    def _build_characters_tab(self, parent: tk.Frame) -> None:
        """Build the always-visible Characters tab (implants, ozone/fuel, signed-in chars)."""
        implant_frame = tk.Frame(
            parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        implant_frame.pack(fill=tk.X, padx=10, pady=(10, 6))

        # Row 1: master toggles + tooltips
        r1 = tk.Frame(implant_frame, bg=BG_PANEL)
        r1.pack(fill=tk.X, padx=8, pady=(6, 2))

        self._implant_enabled_var = tk.BooleanVar(
            value=implant_reminder.is_enabled(self.config.get("implant_reminder"))
        )
        tk.Checkbutton(
            r1, text="Save my implants",
            variable=self._implant_enabled_var,
            font=("Consolas", 10, "bold"), fg=FG_TEXT, bg=BG_PANEL,
            selectcolor=BG_ENTRY, activebackground=BG_PANEL,
            activeforeground=FG_YELLOW,
            command=self._on_implant_reminder_toggle,
        ).pack(side=tk.LEFT, padx=(2, 2))

        self._implant_help_icon = tk.Label(
            r1, text="ⓘ", font=("Consolas", 9, "bold"),
            fg=FG_DIM, bg=BG_PANEL, cursor="question_arrow",
        )
        self._implant_help_icon.pack(side=tk.LEFT, padx=(0, 14))
        attach_tooltip(self._implant_help_icon, pilot_char_checks.IMPLANT_TOOLTIP_BASE)

        self._ozone_enabled_var = tk.BooleanVar(
            value=ozone_watch.is_enabled(self.config.get("ozone_watch"))
        )
        tk.Checkbutton(
            r1, text="Watch my ozone & fuel",
            variable=self._ozone_enabled_var,
            font=("Consolas", 10, "bold"), fg=FG_TEXT, bg=BG_PANEL,
            selectcolor=BG_ENTRY, activebackground=BG_PANEL,
            activeforeground=FG_YELLOW,
            command=self._on_ozone_watch_toggle,
        ).pack(side=tk.LEFT, padx=(4, 2))

        self._ozone_help_icon = tk.Label(
            r1, text="ⓘ", font=("Consolas", 9, "bold"),
            fg=FG_DIM, bg=BG_PANEL, cursor="question_arrow",
        )
        self._ozone_help_icon.pack(side=tk.LEFT, padx=(0, 8))
        attach_tooltip(self._ozone_help_icon, self._ozone_tooltip_text())

        # Row 2: compact staging system override + live staging status
        r2 = tk.Frame(implant_frame, bg=BG_PANEL)
        r2.pack(fill=tk.X, padx=8, pady=(2, 6))

        raw_imp = self.config.get("implant_reminder")
        cur_staging = str(raw_imp.get("staging_system") or "").strip() if isinstance(raw_imp, dict) else ""
        tk.Label(
            r2, text="Staging:", font=("Consolas", 9),
            fg=FG_TEXT, bg=BG_PANEL,
        ).pack(side=tk.LEFT, padx=(4, 4))
        self._implant_staging_var = tk.StringVar(value=cur_staging)
        sys_names, _sys_canon = self._pilot_system_names()
        self._implant_staging_entry = autocomplete.AutocompleteEntry(
            r2,
            completions=sys_names,
            on_select=self._on_implant_staging_apply,
            textvariable=self._implant_staging_var,
            font=("Consolas", 9), bg=BG_ENTRY, fg=FG_WHITE,
            insertbackground=FG_WHITE, width=18, relief=tk.RIDGE, bd=1,
        )
        self._implant_staging_entry.pack(side=tk.LEFT, padx=(0, 4))
        self._implant_staging_entry.bind("<Return>", self._on_implant_staging_apply, add="+")
        self._implant_staging_entry.bind("<FocusOut>", self._on_implant_staging_apply, add="+")
        ttk.Button(
            r2, text="Set", style="Dark.TButton",
            command=self._on_implant_staging_apply,
        ).pack(side=tk.LEFT, padx=(0, 12))

        self._implant_staging_label = tk.Label(
            r2, text="", font=("Consolas", 9), fg=FG_DIM,
            bg=BG_PANEL, anchor=tk.W,
        )
        self._implant_staging_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._refresh_implant_staging_label()

        # Signed-in Characters section
        chars_box = tk.Frame(
            parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        chars_box.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        hdr = tk.Frame(chars_box, bg=BG_PANEL)
        hdr.pack(fill=tk.X, padx=8, pady=(6, 4))
        tk.Label(
            hdr, text="Signed-in Characters", font=("Consolas", 10, "bold"),
            fg=FG_ACCENT, bg=BG_PANEL,
        ).pack(side=tk.LEFT)
        ttk.Button(
            hdr, text="Add character...", style="Dark.TButton",
            command=self._on_eve_login_clicked,
        ).pack(side=tk.RIGHT)

        privacy_lbl = tk.Label(
            chars_box,
            text=pilot_char_checks.PILOT_PRIVACY_NOTE,
            font=("Consolas", 8),
            fg=FG_DIM,
            bg=BG_PANEL,
            justify=tk.LEFT,
            anchor="w",
            wraplength=700,
        )
        privacy_lbl.pack(fill=tk.X, padx=8, pady=(0, 4))
        privacy_lbl.bind(
            "<Configure>",
            lambda e, _lbl=privacy_lbl: _lbl.configure(wraplength=max(200, e.width - 8)),
        )

        # Step 5: opt-out toggle for local doctrine fit checking + self status line.
        cc_cfg = self.config.get("char_checks") if isinstance(self.config.get("char_checks"), dict) else {}
        self._fit_check_enabled_var = tk.BooleanVar(value=bool(cc_cfg.get("fit_check_enabled", True)))
        fit_row = tk.Frame(chars_box, bg=BG_PANEL)
        fit_row.pack(fill=tk.X, padx=8, pady=(0, 4))
        tk.Checkbutton(
            fit_row,
            text="Check my fitted ship against fleet doctrine",
            variable=self._fit_check_enabled_var,
            font=("Consolas", 9),
            fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
            activebackground=BG_PANEL, activeforeground=FG_WHITE,
            command=self._on_fit_check_toggle,
        ).pack(side=tk.LEFT)
        # P2: Full-width wrapping status line below fit_row; packed only when non-empty.
        self._lbl_my_fit_status = tk.Label(
            chars_box, text="", font=("Consolas", 8, "bold"),
            fg=FG_DIM, bg=BG_PANEL, anchor="w", justify=tk.LEFT, wraplength=700,
        )
        self._lbl_my_fit_status.bind(
            "<Configure>",
            lambda e, _lbl=self._lbl_my_fit_status: _lbl.configure(wraplength=max(200, e.width - 16)),
        )

        # Scrollable character list so controls stay visible and all rows stay
        # accessible at 780x560 and elevated tk scaling (e.g. 1.51) (Y15).
        list_wrap = tk.Frame(chars_box, bg=BG_PANEL)
        self._chars_list_wrap = list_wrap
        list_wrap.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
        chars_canvas = tk.Canvas(list_wrap, bg=BG_PANEL, highlightthickness=0, bd=0)
        chars_vbar = ttk.Scrollbar(list_wrap, orient=tk.VERTICAL, command=chars_canvas.yview)
        chars_canvas.configure(yscrollcommand=chars_vbar.set)
        chars_vbar.pack(side=tk.RIGHT, fill=tk.Y)
        chars_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._chars_rows_frame = tk.Frame(chars_canvas, bg=BG_PANEL)
        chars_win_id = chars_canvas.create_window((0, 0), window=self._chars_rows_frame, anchor="nw")
        self._bind_scroll_region(chars_canvas, self._chars_rows_frame, chars_win_id)
        self._chars_canvas = chars_canvas
        self._register_scroll_canvas(chars_canvas)
        self._char_row_cache = {}
        self._char_row_order = []
        self._refresh_chars_tab_rows()

    def _snapshot_eve_accounts(self) -> dict[str, Any]:
        lock = getattr(self, "_eve_auth_lock", None)
        accts = getattr(self, "_eve_identity_accounts", None)
        if not isinstance(accts, dict):
            return {}
        if lock is not None:
            with lock:
                return {
                    k: a for k, a in accts.items()
                    if getattr(a, "is_authenticated", False)
                }
        return {
            k: a for k, a in accts.items()
            if getattr(a, "is_authenticated", False)
        }

    def _implant_staging_status(self) -> tuple[str, str, str]:
        try:
            cfg = implant_reminder.normalize_config(self.config.get("implant_reminder"))
            target = implant_reminder.resolve_staging(
                self.config,
                system_coords.resolve_name,
                cfg.get("staging_scope", "ladder"),
            )
        except Exception:
            log.exception("[implant] staging resolution failed")
            target = implant_reminder.StagingTarget()
        if not target.configured:
            return (
                "No staging system set",
                FG_ORANGE,
                "No staging system set -- set Staging above.",
            )
        where = target.label or f"structure {target.value}"
        return (
            f"Fires at login, and when you dock in {where}",
            FG_DIM,
            f"Staging resolved from {target.rung}.",
        )

    def _refresh_implant_staging_label(self) -> None:
        label = getattr(self, "_implant_staging_label", None)
        if label is None:
            return
        text, colour, detail = self._implant_staging_status()
        try:
            label.configure(text=text, fg=colour)
        except tk.TclError:
            pass
        icon = getattr(self, "_implant_help_icon", None)
        if icon is not None:
            update_tooltip(icon, f"{pilot_char_checks.IMPLANT_TOOLTIP_BASE} {detail}")

    def _on_implant_reminder_toggle(self) -> None:
        block = self.config.get("implant_reminder")
        if not isinstance(block, dict):
            block = implant_reminder.normalize_config(None)
            self.config["implant_reminder"] = block
        enabled = bool(self._implant_enabled_var.get())
        block["enabled"] = enabled
        if enabled:
            cc = getattr(self, "_char_checks", None)
            if cc is not None:
                cc.reset_implant_logins()
        self._save_config()
        self._refresh_implant_staging_label()

    def _on_implant_staging_apply(self, _event=None) -> None:
        var = getattr(self, "_implant_staging_var", None)
        if var is None:
            return
        text = str(var.get() or "").strip()
        block = self.config.get("implant_reminder")
        if not isinstance(block, dict):
            block = implant_reminder.normalize_config(None)
            self.config["implant_reminder"] = block
        if block.get("staging_system") != text:
            block["staging_system"] = text
            self._save_config()
        self._refresh_implant_staging_label()

    def _ozone_tooltip_text(self) -> str:
        try:
            cfg = ozone_watch.normalize_config(self.config.get("ozone_watch"))
        except Exception:
            cfg = ozone_watch.normalize_config(None)
        need = cfg["min_activations"]
        level = cfg["assumed_skill_level"]
        rank = {0: "0", 1: "I", 2: "II", 3: "III", 4: "IV", 5: "V"}.get(level, str(level))
        fuel = []
        if cfg["min_isotopes"] > 0:
            fuel.append(
                f"A jump capital (not Black Ops) also warns below {cfg['min_isotopes']:,} "
                f"of its racial isotope."
            )
        if cfg["min_strontium"] > 0:
            fuel.append(
                f"A siege or triage module fitted warns below {cfg['min_strontium']:,} Strontium."
            )
        fuel_text = (" " + " ".join(fuel)) if fuel else ""
        return (
            f"Warns when a character undocks, logs in, or lights a cyno with fewer than "
            f"{need} lights of Liquid Ozone aboard. Skills are assumed at Cynosural Field "
            f"Theory {rank} (ESI skills scope is not requested).{fuel_text}"
        )

    def _refresh_ozone_tooltip(self) -> None:
        icon = getattr(self, "_ozone_help_icon", None)
        if icon is not None:
            update_tooltip(icon, self._ozone_tooltip_text())

    def _on_ozone_watch_toggle(self) -> None:
        block = self.config.get("ozone_watch")
        if not isinstance(block, dict):
            block = ozone_watch.normalize_config(None)
            self.config["ozone_watch"] = block
        enabled = bool(self._ozone_enabled_var.get())
        block["enabled"] = enabled
        if enabled:
            cc = getattr(self, "_char_checks", None)
            if cc is not None:
                cc.reset_ozone_state()
        self._save_config()
        self._refresh_ozone_tooltip()

    def _refresh_chars_tab_rows(self) -> None:
        frame = getattr(self, "_chars_rows_frame", None)
        if frame is None:
            return
        try:
            if not frame.winfo_exists():
                return
        except Exception:
            return

        accts = self._snapshot_eve_accounts()
        ordered: list[tuple[str, str, Any]] = []
        for key, auth in accts.items():
            cname = str(getattr(auth, "character_name", "") or "").strip()
            if cname:
                ordered.append((key, cname, auth))
        ordered.sort(key=lambda t: t[1].casefold())

        row_cache = getattr(self, "_char_row_cache", None)
        if row_cache is None:
            row_cache = {}
            self._char_row_cache = row_cache
        row_order = getattr(self, "_char_row_order", None)
        if row_order is None:
            row_order = []
            self._char_row_order = row_order

        if not ordered:
            if row_order != ["__empty__"]:
                for child in frame.winfo_children():
                    child.destroy()
                row_cache.clear()
                self._char_row_order = ["__empty__"]
                tk.Label(
                    frame,
                    text='No characters signed in. Click "Add character..." or "Log in with EVE" in the top bar.',
                    font=("Consolas", 9), fg=FG_DIM, bg=BG_PANEL, anchor="w",
                ).pack(anchor="w", pady=12)
            return

        want_order = [k for k, _n, _a in ordered]
        if row_order != want_order:
            for child in frame.winfo_children():
                child.destroy()
            row_cache.clear()
            self._char_row_order = want_order
            for key, cname, _auth in ordered:
                row = tk.Frame(
                    frame, bg=BG_ENTRY, bd=1, relief=tk.RIDGE,
                    highlightbackground=BORDER_COLOR, highlightthickness=1,
                )
                row.pack(fill=tk.X, pady=3)
                lbl_name = tk.Label(
                    row, text=cname, font=("Consolas", 9, "bold"),
                    fg=FG_WHITE, bg=BG_ENTRY, width=22, anchor="w",
                )
                lbl_name.pack(side=tk.LEFT, padx=(8, 6), pady=5)
                lbl_scope = tk.Label(
                    row, text="", font=("Consolas", 9),
                    fg=FG_DIM, bg=BG_ENTRY, anchor="w",
                )
                lbl_scope.pack(side=tk.LEFT, padx=(0, 8), pady=5)
                btn_reauth = ttk.Button(
                    row, text="Re-authorize", style="Dark.TButton",
                    command=self._on_eve_login_clicked,
                )
                lbl_live = tk.Label(
                    row, text="", font=("Consolas", 8),
                    fg=FG_DIM, bg=BG_ENTRY, anchor="w",
                )
                lbl_live.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 8), pady=5)
                btn_out = ttk.Button(
                    row, text="Sign out", style="Dark.TButton",
                    command=lambda _n=cname: self._on_eve_logout_clicked(_n),
                )
                btn_out.pack(side=tk.RIGHT, padx=(4, 8), pady=3)
                row_cache[key] = {
                    "row": row,
                    "lbl_name": lbl_name,
                    "lbl_scope": lbl_scope,
                    "btn_reauth": btn_reauth,
                    "lbl_live": lbl_live,
                    "btn_out": btn_out,
                }

        cc = getattr(self, "_char_checks", None)
        snap = cc.status_snapshot() if cc is not None else {}
        for key, cname, auth in ordered:
            widgets = row_cache.get(key)
            if not widgets:
                continue
            info = snap.get(key) or {}
            if "missing_scopes" in info:
                missing = info["missing_scopes"]
            else:
                missing = pilot_char_checks.missing_pilot_scopes(auth)
            widgets["lbl_name"].configure(text=cname)
            btn_reauth = widgets["btn_reauth"]
            if missing is None:
                widgets["lbl_scope"].configure(text="Offline (will retry)", fg=FG_DIM)
                if btn_reauth.winfo_manager():
                    btn_reauth.pack_forget()
            elif missing:
                widgets["lbl_scope"].configure(text="⚠ Missing scopes", fg=FG_ORANGE)
                if not btn_reauth.winfo_manager():
                    btn_reauth.pack(side=tk.LEFT, padx=(0, 8), pady=3, after=widgets["lbl_scope"])
            else:
                widgets["lbl_scope"].configure(text="Ready", fg=FG_GREEN)
                if btn_reauth.winfo_manager():
                    btn_reauth.pack_forget()
            parts: list[str] = []
            ship_name = str(info.get("ship_name") or "").strip()
            sys_name = str(info.get("system_name") or "").strip()
            if ship_name:
                parts.append(ship_name)
            if sys_name:
                parts.append(sys_name)
            if info.get("online") is False:
                parts.append("Offline")
            widgets["lbl_live"].configure(text=" · ".join(parts))

    def _find_eve_window_rect(self, char_name: str) -> tuple[int, int, int, int] | None:
        """Physical-px rect ``(l, t, r, b)`` of *char_name*'s on-screen EVE client, or None."""
        target_key = (char_name or "").strip().casefold()
        if not target_key:
            return None
        try:
            import eve_client_tracker

            for c in eve_client_tracker.find_clients():
                if c.key == target_key and not c.is_iconic:
                    r = tuple(int(v) for v in c.rect)
                    if len(r) == 4 and r[2] > r[0] and r[3] > r[1]:
                        return r
        except Exception:
            log.debug("[pilot-checks] client window lookup failed", exc_info=True)
        return None

    def _show_implant_toast(self, key: str, char_name: str, names, login: bool = False) -> None:
        """Tk-thread: show implant reminder toast over *char_name*'s active client."""
        try:
            toasts = getattr(self, "_implant_toasts", None)
            if toasts is None:
                toasts = {}
                self._implant_toasts = toasts
            prev = toasts.pop(key, None)
            if prev is not None:
                prev.dismiss()
            rect = self._find_eve_window_rect(char_name)
            if rect is None:
                log.warning("[implant] no on-screen EVE client for %s - toast skipped", key)
                return
            root = getattr(self, "root", None)
            if root is None:
                return
            cfg = implant_reminder.normalize_config(self.config.get("implant_reminder"))
            raw_body = (
                implant_reminder.login_toast_body(char_name, names)
                if login
                else implant_reminder.toast_body(char_name, names)
            )
            lines = textwrap.wrap(raw_body, width=58) or [raw_body]
            body = "\n".join(lines)
            cc = getattr(self, "_char_checks", None)
            toast_ref: list[Any] = []

            def _free_slot() -> None:
                if toast_ref and toasts.get(key) is toast_ref[0]:
                    toasts.pop(key, None)

            toast = client_toast.ClientToast(
                root,
                implant_reminder.TOAST_TITLE,
                body,
                seconds=cfg.get("toast_seconds", 12.0),
                height=client_toast.height_for(len(lines)),
                on_dismiss=_free_slot,
                on_snooze=(lambda: cc.snooze_implant(key)) if cc is not None else None,
            )
            toast_ref.append(toast)
            toasts[key] = toast
            toast.show(rect)
        except Exception:
            log.exception("[implant] toast failed for %s", key)

    def _show_ozone_toast(self, key: str, char_name: str, body: str, title: str | None = None) -> None:
        """Tk-thread: show ozone/fuel warning toast over *char_name*'s active client."""
        try:
            toasts = getattr(self, "_ozone_toasts", None)
            if toasts is None:
                toasts = {}
                self._ozone_toasts = toasts
            prev = toasts.pop(key, None)
            if prev is not None:
                prev.dismiss()
            rect = self._find_eve_window_rect(char_name)
            if rect is None:
                log.warning(
                    "[ozone] no on-screen EVE client for %s - toast skipped: %s",
                    char_name or key,
                    str(body).replace("\n", " | "),
                )
                return
            root = getattr(self, "root", None)
            if root is None:
                return
            cfg = ozone_watch.normalize_config(self.config.get("ozone_watch"))
            wrapped_lines: list[str] = []
            for raw_line in str(body or "").splitlines() or [""]:
                wrapped_lines.extend(textwrap.wrap(raw_line, width=58) or [raw_line])
            wrapped_body = "\n".join(wrapped_lines)
            toast_ref: list[Any] = []

            def _free_slot() -> None:
                if toast_ref and toasts.get(key) is toast_ref[0]:
                    toasts.pop(key, None)

            toast = client_toast.ClientToast(
                root,
                title or ozone_watch.toast_title(char_name),
                wrapped_body,
                seconds=cfg["toast_seconds"],
                height=client_toast.height_for(len(wrapped_lines)),
                hint="click to dismiss",
                on_dismiss=_free_slot,
            )
            toast_ref.append(toast)
            toasts[key] = toast
            toast.show(rect)
        except Exception:
            log.exception("[ozone] toast failed for %s", key)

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
        attach_tooltip(self._lbl_beacon_status, "Sent: 0 | Fail: 0")
        self._lbl_beacon_stats = tk.Label(
            r1, text="Updates every 1.5 s", font=("Consolas", 9),
            fg=FG_DIM, bg=BG_PANEL,
        )
        self._lbl_beacon_stats.pack(side=tk.RIGHT)

        r2 = tk.Frame(hub_box, bg=BG_PANEL)
        r2.pack(fill=tk.X, padx=8, pady=(2, 6))
        self._manual_code_wrap = tk.Frame(r2, bg=BG_PANEL)
        self._manual_code_wrap.pack(side=tk.LEFT)
        tk.Label(self._manual_code_wrap, text="Fleet code:", font=("Consolas", 9),
                 fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._manual_code_var = tk.StringVar()
        tk.Entry(self._manual_code_wrap, textvariable=self._manual_code_var, font=("Consolas", 9),
                 bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE, width=14,
                 relief=tk.RIDGE, bd=1).pack(side=tk.LEFT, padx=(4, 6))
        ttk.Button(self._manual_code_wrap, text="Link", style="Dark.TButton",
                   command=self._on_manual_link).pack(side=tk.LEFT, padx=(0, 6))
        self._btn_unlink = ttk.Button(r2, text="Unlink", style="Dark.TButton",
                                      command=self._on_manual_unlink)
        self._btn_unlink.pack(side=tk.LEFT, padx=(0, 10))
        if SHOW_CYNO_BUTTON:
            self._btn_cyno = ttk.Button(r2, text="Cyno up", style="Dark.TButton",
                                        command=self._on_cyno_toggle)
            self._btn_cyno.pack(side=tk.LEFT, padx=(0, 6))
            self._lbl_cyno_hint = tk.Label(r2, text="", font=("Consolas", 8),
                                           fg=FG_ORANGE, bg=BG_PANEL)
            self._lbl_cyno_hint.pack(side=tk.LEFT, padx=(0, 6))
        else:
            self._btn_cyno = None
            self._lbl_cyno_hint = None

        self._pilot_status_frame = tk.Frame(hub_box, bg=BG_PANEL)
        self._pilot_status_frame.pack(fill=tk.X, padx=8, pady=(0, 6))

        # 2. X-up + Links Coverage
        mid = tk.Frame(parent, bg=BG_DARK)
        mid.pack(fill=tk.X, padx=10, pady=4)

        xup_box = tk.Frame(mid, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        xup_box.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 5))
        tk.Label(xup_box, text="X-up Counter", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(anchor="w", padx=8, pady=(6, 2))
        self._lbl_xup = tk.Label(xup_box, text="X-ups: 0", font=("Consolas", 16, "bold"),
                                 fg=FG_TEXT, bg=BG_PANEL)
        self._lbl_xup.pack(padx=14, pady=4)
        _btn_reset_xup = ttk.Button(xup_box, text="Reset X-ups", style="Dark.TButton",
                                    command=self._reset_xup)
        _btn_reset_xup.pack(pady=(0, 6))
        attach_tooltip(_btn_reset_xup, "Only on this PC")

        links_box = tk.Frame(mid, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        links_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(5, 0))
        lk_head = tk.Frame(links_box, bg=BG_PANEL)
        lk_head.pack(fill=tk.X, padx=8, pady=(6, 2))
        tk.Label(lk_head, text="Command-Burst Links", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._lbl_links_from_fc = tk.Label(
            lk_head,
            text="from your FC",
            font=("Consolas", 8),
            fg=FG_DIM,
            bg=BG_PANEL,
        )
        attach_tooltip(self._lbl_links_from_fc, "")
        _btn_clear_links = ttk.Button(lk_head, text="Clear", style="Dark.TButton",
                                      command=self._clear_links)
        _btn_clear_links.pack(side=tk.RIGHT)
        attach_tooltip(_btn_clear_links, "Only on this PC")
        self._btn_clear_links = _btn_clear_links
        self._booster_strip = tk.Frame(links_box, bg=BG_PANEL)
        self._booster_strip.pack(fill=tk.X, padx=8, pady=(4, 2))
        self._links_pilots_frame = tk.Frame(links_box, bg=BG_PANEL)
        self._links_pilots_frame.pack(fill=tk.X, padx=8, pady=(2, 6))
        self._refresh_links_ui()

        # UX-13: FC Messages placed ABOVE Role Tracker with 10pt font so
        # messages from the FC are immediately prominent and readable.
        msg_box = tk.LabelFrame(
            parent, text="FC Messages", font=("Consolas", 10, "bold"),
            fg=FG_ACCENT, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        msg_box.pack(fill=tk.X, padx=10, pady=(4, 4))
        msg_wrap = tk.Frame(msg_box, bg=BG_PANEL)
        msg_wrap.pack(fill=tk.X, padx=6, pady=4)
        self._fc_messages_list = tk.Listbox(
            msg_wrap, height=4, bg=BG_ENTRY, fg=FG_TEXT,
            font=("Consolas", 10), relief=tk.FLAT, bd=0,
            activestyle="none", highlightthickness=0,
        )
        msg_sb = ttk.Scrollbar(msg_wrap, orient=tk.VERTICAL, command=self._fc_messages_list.yview)
        self._fc_messages_list.configure(yscrollcommand=msg_sb.set)
        self._fc_messages_list.pack(side=tk.LEFT, fill=tk.X, expand=True)
        msg_sb.pack(side=tk.RIGHT, fill=tk.Y)
        self._refresh_fc_messages_ui()

        # 3. Role Tracking summary + Sign up for a role side-by-side (AF1)
        role_box = tk.Frame(parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        role_box.pack(fill=tk.BOTH, expand=True, padx=10, pady=(6, 6))
        rh = tk.Frame(role_box, bg=BG_PANEL)
        rh.pack(fill=tk.X, padx=8, pady=(6, 2))
        tk.Label(rh, text="Role Tracker", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(side=tk.LEFT)
        ttk.Button(rh, text="Clear", style="Dark.TButton",
                   command=self._clear_roles).pack(side=tk.RIGHT)

        role_body = tk.Frame(role_box, bg=BG_PANEL)
        role_body.pack(fill=tk.BOTH, expand=True, padx=8, pady=(2, 8))
        role_body.columnconfigure(0, weight=62)
        role_body.columnconfigure(1, weight=38, minsize=240)
        role_body.rowconfigure(0, weight=1)

        signup_box = tk.LabelFrame(
            role_body, text="Sign up for a role", font=("Consolas", 8, "bold"),
            fg=FG_ACCENT, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        signup_box.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        self._lbl_role_signup_hint = tk.Label(
            signup_box, text="Join a fleet with a code first",
            font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL, anchor="w",
        )
        self._lbl_role_signup_hint.pack(fill=tk.X, padx=6, pady=(2, 0))
        # AF1/AE9: Scrollable sign-up area alongside _role_tree so the role table
        # gets full vertical height even at 1000x700 scaling 1.5.
        signup_scroll_wrap = tk.Frame(signup_box, bg=BG_PANEL)
        signup_scroll_wrap.pack(fill=tk.BOTH, expand=True, padx=6, pady=(2, 4))
        self._role_signup_max_height = 160
        self._role_signup_canvas = tk.Canvas(
            signup_scroll_wrap,
            bg=BG_PANEL,
            highlightthickness=0,
            bd=0,
            height=40,
        )
        self._role_signup_scrollbar = ttk.Scrollbar(
            signup_scroll_wrap,
            orient=tk.VERTICAL,
            command=self._role_signup_canvas.yview,
        )
        self._role_signup_rows_frame = tk.Frame(self._role_signup_canvas, bg=BG_PANEL)
        self._role_signup_canvas_window = self._role_signup_canvas.create_window(
            (0, 0), window=self._role_signup_rows_frame, anchor=tk.NW
        )
        self._role_signup_canvas.configure(yscrollcommand=self._role_signup_scrollbar.set)

        def _sync_signup_scroll(_event: Any = None) -> None:
            try:
                canvas_w = int(self._role_signup_canvas.winfo_width() or 0)
                target_wrap = max(120, canvas_w - 190) if canvas_w > 1 else 280
                labels = getattr(self, "_role_status_labels", None)
                if isinstance(labels, list):
                    alive = []
                    for lbl in labels:
                        try:
                            if not lbl.winfo_exists():
                                continue
                            alive.append(lbl)
                            if int(lbl.cget("wraplength") or 0) != target_wrap:
                                lbl.configure(wraplength=target_wrap)
                        except Exception:
                            continue
                    self._role_status_labels = alive
                req_h = max(24, int(self._role_signup_rows_frame.winfo_reqheight()))
                vis_h = int(self._role_signup_canvas.winfo_height() or 0)
                if vis_h <= 1:
                    vis_h = int(getattr(self, "_role_signup_max_height", 160))
                self._role_signup_canvas.configure(
                    scrollregion=self._role_signup_canvas.bbox("all"),
                )
                if req_h > vis_h:
                    if not self._role_signup_scrollbar.winfo_manager():
                        self._role_signup_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
                else:
                    if self._role_signup_scrollbar.winfo_manager():
                        self._role_signup_scrollbar.pack_forget()
            except Exception:
                pass

        self._role_signup_rows_frame.bind("<Configure>", _sync_signup_scroll)
        self._role_signup_canvas.bind(
            "<Configure>",
            lambda e: (
                self._role_signup_canvas.itemconfig(
                    self._role_signup_canvas_window, width=e.width
                ),
                _sync_signup_scroll(),
            ),
        )
        self._role_signup_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        def _on_signup_wheel(event: Any) -> None:
            delta = getattr(event, "delta", 0)
            if delta:
                step = -1 if delta > 0 else 1
                self._role_signup_canvas.yview_scroll(step, "units")

        self._role_signup_canvas.bind("<MouseWheel>", _on_signup_wheel)
        self._role_signup_rows_frame.bind("<MouseWheel>", _on_signup_wheel)
        self._sync_role_signup_scroll = _sync_signup_scroll
        self._refresh_role_signup_ui()

        role_tree_wrap = tk.Frame(role_body, bg=BG_PANEL)
        role_tree_wrap.grid(row=0, column=1, sticky="nsew")
        self._role_tree = ttk.Treeview(
            role_tree_wrap, columns=("role", "pilot", "note"), show="headings",
            height=8, style="Dark.Treeview",
        )
        for cid, label, width in (("role", "Role", 85), ("pilot", "Pilot", 110),
                                  ("note", "Message", 110)):
            self._role_tree.heading(cid, text=label)
            self._role_tree.column(cid, width=width, minwidth=40, anchor="w")
        role_sb = ttk.Scrollbar(role_tree_wrap, orient=tk.VERTICAL, command=self._role_tree.yview)
        self._role_tree.configure(yscrollcommand=role_sb.set)
        self._role_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        role_sb.pack(side=tk.RIGHT, fill=tk.Y)

    def _build_intel_tab(self, parent: tk.Frame) -> None:
        """Three ways to send intel, each with its own System field, status
        line and Send button: none reads or clears another's fields."""
        from screen_capture import FULLSCREEN_TIP
        old = self.__dict__.pop("_intel_tab_state", None)
        if old is not None:             # the tab was switched off and on again
            for keep in ("tracked", "lines", "cap_sent", "cap_retry", "cap_lost", "cap_systems",
                         "adv_ep", "adv_sent", "adv_foreign"):
                setattr(self._its(), keep, getattr(old, keep))
        self._cap_sys_var = tk.StringVar()
        self._scout_sys_var = tk.StringVar()
        self._scout_msg_var = tk.StringVar()
        self._intel_rep_sys_var = tk.StringVar()
        self._intel_rep_note_var = tk.StringVar()
        self._intel_draft = intel_report_builder.IntelReportDraft()
        self._intel_sys_detect_done = None      # a lookup for the old draft
        self._intel_send_when_sys_ready = False

        # Scrolls, so every Send button stays reachable in a small window or
        # with the "Past captures" drawer open.
        canvas = tk.Canvas(parent, bg=BG_DARK, highlightthickness=0, bd=0)
        vbar = ttk.Scrollbar(parent, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=vbar.set)
        vbar.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        body = tk.Frame(canvas, bg=BG_DARK)
        win_id = canvas.create_window((0, 0), window=body, anchor="nw")
        self._bind_scroll_region(canvas, body, win_id)
        self._intel_scroll_canvas = canvas
        self._register_scroll_canvas(canvas)

        # 1. From a capture
        box, self._lbl_cap_hint = self._intel_section(
            body, "From a capture",
            "Photograph EVE's overview; FCPilot reads the pilots and ships.")
        self._lbl_cap_names = tk.Label(
            box, text="Your FC's tool checks the names.", font=("Consolas", 8),
            fg=FG_DIM, bg=BG_PANEL, anchor="w")
        row = self._intel_row(box)
        quick = ttk.Button(row, text="Quick Capture", style="Dark.TButton",
                           command=lambda: self._intelflow_open_popup())
        quick.pack(side=tk.LEFT, padx=(0, 6))
        attach_tooltip(quick, FULLSCREEN_TIP)
        adv = ttk.Button(row, text="Advanced Capture", style="Dark.TButton",
                         command=self._ovscan_open)
        adv.pack(side=tk.LEFT, padx=(0, 12))
        attach_tooltip(adv, "A bigger window: check and correct the list, open a "
                            "screenshot, set a hotkey.")
        self._auto_send_ep_var = tk.BooleanVar(
            value=bool(self.config.get("hub", {}).get("auto_send_episodes", False))
        )
        auto = tk.Checkbutton(
            row, text="Auto-send finished captures",
            variable=self._auto_send_ep_var,
            command=self._on_privacy_toggle,
            font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
            activebackground=BG_PANEL, activeforeground=FG_TEXT,
        )
        auto.pack(side=tk.LEFT)
        attach_tooltip(auto, "Sends a Quick Capture as soon as it is read, and an "
                             "Advanced Capture when you close its window. A list with a "
                             "screenshot file or a pasted table is never sent by itself.")
        row = self._intel_row(box)
        self._cap_sys_entry, self._lbl_cap_sys_src = self._intel_system_field(
            row, self._cap_sys_var, self._on_cap_sys_edited)
        self._lbl_cap_summary = tk.Label(
            row, text="", font=("Consolas", 9, "bold"), fg=FG_GREEN, bg=BG_PANEL,
            anchor="w", justify=tk.LEFT)
        self._wrap_to_width(self._lbl_cap_summary)
        self._lbl_cap_summary.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(12, 0))
        self._lbl_intel_send, self._btn_send_capture = self._intel_send_row(
            box, self._send_capture)
        self._intelflow_build_panel(box)
        self._embed_capture_list()

        # 2. Manual Intel
        box, _hint = self._intel_section(body, "Manual Intel", "Type what you see.")
        row = self._intel_row(box)
        self._scout_sys_entry, _src = self._intel_system_field(
            row, self._scout_sys_var, self._on_scout_sys_selected)
        tk.Label(row, text="Intel:", font=("Consolas", 9), fg=FG_TEXT,
                 bg=BG_PANEL).pack(side=tk.LEFT, padx=(8, 0))
        self._scout_msg_entry = self._intel_text_entry(row, self._scout_msg_var)
        self._scout_msg_entry.bind("<Return>", self._on_scout_msg_return)
        self._lbl_manual_status, self._btn_send_manual = self._intel_send_row(
            box, self._send_quick_intel)
        self._manual_lines = tk.Frame(box, bg=BG_PANEL)

        # 3. Send Local/Dscan
        box, _hint = self._intel_section(
            body, "Send Local/Dscan",
            "Copy Local or a D-scan in EVE, then paste it here.")
        row = self._intel_row(box)
        ttk.Button(row, text="Paste from clipboard", style="Dark.TButton",
                   command=self._on_intel_paste_clipboard).pack(side=tk.LEFT)
        tk.Label(row, text="The whole Local list goes to your FC, including friends.",
                 font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL).pack(side=tk.LEFT, padx=(12, 0))
        self._intel_draft_rows = tk.Frame(box, bg=BG_PANEL)
        self._intel_draft_rows.pack(fill=tk.X, padx=8, pady=(0, 2))
        # An old hub without intel reports takes plain text only.
        self._legacy_paste_box = tk.Frame(box, bg=BG_PANEL)
        self._txt_paste = tk.Text(self._legacy_paste_box, height=4, bg=BG_ENTRY, fg=FG_TEXT,
                                  insertbackground=FG_WHITE, font=("Consolas", 9),
                                  relief=tk.RIDGE, bd=1)
        self._txt_paste.pack(fill=tk.X, padx=8, pady=(0, 4))
        row = self._intel_ld_row = self._intel_row(box)
        self._intel_rep_sys_entry, self._lbl_intel_sys_src = self._intel_system_field(
            row, self._intel_rep_sys_var, self._on_intel_sys_edited)
        self._intel_note_row = tk.Frame(row, bg=BG_PANEL)
        self._intel_note_row.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(self._intel_note_row, text="Note:", font=("Consolas", 9), fg=FG_TEXT,
                 bg=BG_PANEL).pack(side=tk.LEFT, padx=(8, 0))
        self._intel_text_entry(self._intel_note_row, self._intel_rep_note_var)
        self._lbl_ld_two = tk.Label(
            box, text="Local and D-scan go to the FC as 2 separate reports.",
            font=("Consolas", 9), fg=FG_YELLOW, bg=BG_PANEL, anchor="w")
        self._lbl_intel_report_status, self._btn_send_local = self._intel_send_row(
            box, self._send_local_dscan)
        self._local_lines = tk.Frame(box, bg=BG_PANEL)
        self._show_lines()
        self._refresh_intel_draft_ui()
        self._refresh_intel_send_box_visibility()
        self._sync_name_check_ui()

    @staticmethod
    def _intel_section(parent, title: str, hint: str) -> tuple[tk.LabelFrame, tk.Label]:
        """One section's frame and the dim line saying what it is for."""
        box = tk.LabelFrame(parent, text=title, font=("Consolas", 10, "bold"),
                            fg=FG_ACCENT, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        box.pack(fill=tk.X, padx=10, pady=(6, 0))
        line = tk.Label(box, text=hint, font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL,
                        anchor="w")
        line.pack(fill=tk.X, padx=8)
        return box, line

    @staticmethod
    def _intel_row(box) -> tk.Frame:
        row = tk.Frame(box, bg=BG_PANEL)
        row.pack(fill=tk.X, padx=8, pady=(3, 1))
        return row

    @staticmethod
    def _wrap_to_width(label: tk.Label) -> None:
        """Wrap ``label`` at the width it is given instead of cutting it off."""
        label.configure(width=1)
        label.bind("<Configure>", lambda e: label.configure(wraplength=max(1, e.width - 4)),
                   add="+")

    @staticmethod
    def _intel_text_entry(row, var: tk.StringVar) -> tk.Entry:
        entry = tk.Entry(row, textvariable=var, font=("Consolas", 9), bg=BG_ENTRY,
                         fg=FG_WHITE, insertbackground=FG_WHITE, relief=tk.RIDGE, bd=1)
        entry.pack(side=tk.LEFT, padx=(4, 0), fill=tk.X, expand=True)
        return entry

    def _intel_system_field(self, row, var: tk.StringVar, on_select):
        """A section's "System:" field and the dim label saying where FCPilot
        got the name from."""
        tk.Label(row, text="System:", font=("Consolas", 9), fg=FG_TEXT,
                 bg=BG_PANEL).pack(side=tk.LEFT)
        entry = autocomplete.AutocompleteEntry(
            row, completions=self._pilot_system_names()[0], on_select=on_select,
            textvariable=var, font=("Consolas", 9), bg=BG_ENTRY, fg=FG_WHITE,
            insertbackground=FG_WHITE, width=16, relief=tk.RIDGE, bd=1,
        )
        if on_select != self._on_scout_sys_selected:    # that one moves the focus
            entry.bind("<KeyRelease>", lambda _e: on_select(), add="+")
        entry.pack(side=tk.LEFT, padx=(4, 4))
        src = tk.Label(row, text="", font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL)
        src.pack(side=tk.LEFT)
        return entry, src

    def _intel_send_row(self, box, command) -> tuple[tk.Label, ttk.Button]:
        """A section's status line and, always at the right end, its button."""
        row = self._intel_row(box)
        row.pack_configure(pady=(1, 5))
        btn = ttk.Button(row, text="Send to FC", style="Dark.TButton", command=command)
        btn.pack(side=tk.RIGHT, padx=(8, 0))
        status = tk.Label(row, text="", font=("Consolas", 9), fg=FG_DIM, bg=BG_PANEL,
                          anchor="w", justify=tk.LEFT)
        self._wrap_to_width(status)
        status.pack(side=tk.LEFT, fill=tk.X, expand=True)
        return status, btn

    def _embed_capture_list(self) -> None:
        """Make the shared capture list a plain drawer of its section, and let
        a click on a capture choose it for Send."""
        tree = getattr(self, "_intelflow_tree", None)
        toggle = getattr(self, "_intelflow_toggle", None)
        if tree is None or toggle is None:
            return
        frame = toggle.master.master
        frame.configure(bd=0, highlightthickness=0)
        frame.pack_configure(padx=0, pady=0)
        toggle.master.pack_configure(padx=8, pady=(0, 3))
        for seq in ("<ButtonRelease-1>", "<KeyRelease-Up>", "<KeyRelease-Down>"):
            tree.bind(seq, self._cap_on_pick, add="+")

    def _push_staging_to_map(self) -> None:
        tab = getattr(self, "_map_tab_obj", None)
        if tab is None:
            return
        try:
            import map_overlays as mo

            mcfg = self.config.get("map", {}) if isinstance(self.config, dict) else {}
            fr = mo.resolve_staging(mcfg.get("friendly_stagings", []))
            ho = mo.resolve_staging(mcfg.get("hostile_stagings", []))
            tab.set_staging(set(fr), set(ho))
        except Exception as exc:
            log.warning("[pilot] map staging push failed: %s", exc)

    def _mutate_map_staging(self, name: str, target: str, action: str) -> None:
        clean = (name or "").strip()
        if not clean:
            return
        import staging_lists

        mcfg = self.config.setdefault("map", {})
        cur_friendly = list(mcfg.get("friendly_stagings", []) or [])
        cur_hostile = list(mcfg.get("hostile_stagings", []) or [])
        new_friendly, new_hostile = staging_lists.mutate_staging_lists(
            cur_friendly, cur_hostile, action, clean, target,
        )
        mcfg["friendly_stagings"] = new_friendly
        mcfg["hostile_stagings"] = new_hostile
        tab = getattr(self, "_map_tab_obj", None)
        if tab is not None and isinstance(getattr(tab, "cfg", None), dict) and tab.cfg is not mcfg:
            tab.cfg["friendly_stagings"] = list(new_friendly)
            tab.cfg["hostile_stagings"] = list(new_hostile)
        self._save_config()
        self._push_staging_to_map()

    def _open_map_dotlan(self, name: str) -> None:
        import webbrowser

        clean = (name or "").strip()
        if not clean:
            return
        webbrowser.open(f"https://evemaps.dotlan.net/system/{clean.replace(' ', '_')}")

    def _copy_map_system_name(self, name: str) -> None:
        root = getattr(self, "root", None)
        if root is None:
            return
        root.clipboard_clear()
        root.clipboard_append(name)

    def _build_map_tab(self, parent: tk.Frame) -> None:
        """Strictly lazy-loaded: ``pygame`` and ``map_tab`` import ONLY here."""
        try:
            import map_tab as _map_tab_mod

            mcfg = self.config.setdefault("map", {})
            mcfg.setdefault("friendly_stagings", [])
            mcfg.setdefault("hostile_stagings", [])

            def _save_map_cfg(updated: dict) -> None:
                if isinstance(updated, dict):
                    self.config["map"] = updated
                self._save_config()

            callbacks = {
                "open_dotlan": self._open_map_dotlan,
                "copy": self._copy_map_system_name,
                "add_friendly_staging": lambda name: self._mutate_map_staging(
                    name, "friendly", "add"
                ),
                "add_hostile_staging": lambda name: self._mutate_map_staging(
                    name, "hostile", "add"
                ),
                "remove_friendly_staging": lambda name: self._mutate_map_staging(
                    name, "friendly", "remove"
                ),
                "remove_hostile_staging": lambda name: self._mutate_map_staging(
                    name, "hostile", "remove"
                ),
            }
            self._map_tab_obj = _map_tab_mod.MapTab(
                parent,
                cfg=mcfg,
                save_cfg=_save_map_cfg,
                callbacks=callbacks,
                available_overlays={"sov", "staging", "threat", "range", "heat"},
                autocomplete_cls=autocomplete.AutocompleteEntry,
                theme={
                    "bg": BG_DARK,
                    "panel": BG_PANEL,
                    "entry_bg": BG_ENTRY,
                    "fg": FG_TEXT,
                    "accent": FG_ACCENT,
                    "border": BORDER_COLOR,
                },
            )
            try:
                sys_names, _sys_canon = self._pilot_system_names()
                uc = getattr(getattr(self._map_tab_obj, "search_entry", None), "update_completions", None)
                if callable(uc) and sys_names:
                    uc(sys_names)
            except Exception:
                pass
            self._map_tab_obj.frame.pack(fill="both", expand=True)
            self._push_staging_to_map()
        except Exception as exc:
            log.warning("[pilot] Star Map failed to load: %s: %s", type(exc).__name__, exc)
            tk.Label(
                parent,
                text=f"Star Map unavailable: {type(exc).__name__}: {exc}",
                font=("Consolas", 10), fg=FG_ORANGE, bg=BG_DARK,
            ).pack(padx=20, pady=20)

    def _pilot_system_names(self) -> tuple[list[str], dict[str, str]]:
        """Load and cache sorted K-space system names once for all 3 autocomplete fields."""
        cached = getattr(self, "_pilot_kspace_cache", None)
        if isinstance(cached, tuple) and len(cached) == 2:
            return cached
        names: list[str] = []
        canon: dict[str, str] = {}
        try:
            import system_coords
            name_map = system_coords.get_kspace_name_to_id() or {}
            names = sorted(str(n) for n in name_map.keys() if str(n).strip())
            canon = {n.casefold(): n for n in names}
        except Exception as exc:
            log.warning("[pilot] failed to load system names: %s", exc)
        res = (names, canon)
        self._pilot_kspace_cache = res
        return res

    def _canonicalize_system_name(self, raw: str) -> str:
        """Return canonical K-space spelling if known; otherwise keep free text unchanged."""
        clean = str(raw or "").strip()
        if not clean:
            return ""
        _names, canon = self._pilot_system_names()
        return canon.get(clean.casefold(), clean)

    def _on_scout_sys_selected(self) -> None:
        """After picking a system suggestion, move focus to Intel: (never send)."""
        msg_entry = getattr(self, "_scout_msg_entry", None)
        if msg_entry is not None:
            try:
                msg_entry.focus_set()
                msg_entry.icursor(tk.END)
            except tk.TclError:
                pass

    def _on_scout_msg_return(self, _event=None) -> str:
        self._send_quick_intel()
        return "break"

    def _close_autocomplete_dropdowns(self) -> None:
        map_tab = getattr(self, "_map_tab_obj", None)
        map_entry = getattr(map_tab, "search_entry", None) if map_tab is not None else None
        for entry in (
            getattr(self, "_implant_staging_entry", None),
            getattr(self, "_cap_sys_entry", None),
            getattr(self, "_scout_sys_entry", None),
            getattr(self, "_intel_rep_sys_entry", None),
            map_entry,
        ):
            if entry is None:
                continue
            closer = getattr(entry, "_close_dropdown", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass

    def _on_tab_changed(self, _event=None) -> None:
        self._close_autocomplete_dropdowns()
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
        """Persist all signed-in identity sessions encrypted via DPAPI (v2 multi-account).

        NET-6: Re-reads and merges any existing disk entries before writing so a
        transient read failure at startup can never erase previously saved accounts.
        If the store file exists but still cannot be read, aborts the write and keeps
        the active logins in memory (NET-5)."""
        import dpapi_helper
        store_lock = getattr(self, "_eve_store_lock", None)
        if store_lock is None:
            store_lock = threading.Lock()
            self._eve_store_lock = store_lock
        with store_lock:
            disk_entries: dict[str, dict[str, Any]] = {}
            if os.path.exists(self._eve_sso_path):
                try:
                    raw = app_io.read_bytes_retrying(
                        self._eve_sso_path,
                        attempts=app_io.SETTINGS_READ_ATTEMPTS,
                        delay=app_io.SETTINGS_READ_DELAY_S,
                    )
                    disk_data = json.loads(app_io.decode_bom_text(raw))
                    if isinstance(disk_data, dict):
                        if isinstance(disk_data.get("accounts"), dict):
                            for k, v in disk_data["accounts"].items():
                                if isinstance(v, dict):
                                    disk_entries[str(k)] = dict(v)
                        elif disk_data.get("refresh_token") or disk_data.get("access_token"):
                            cname_hint = str(disk_data.get("character_name") or "legacy").strip().casefold() or "legacy"
                            disk_entries[cname_hint] = dict(disk_data)
                except OSError:
                    if getattr(self, "_eve_sso_load_failed", False):
                        log.warning(
                            "[pilot] saved EVE login store is still unreadable; aborting save to preserve existing logins"
                        )
                        return
                except ValueError:
                    log.warning("[pilot] saved EVE login store on disk is corrupt; preserving unreadable entries")

            with self._eve_auth_lock:
                removed = set(getattr(self, "_eve_sso_removed_keys", ()) or ())
                entries: dict[str, dict[str, Any]] = {
                    k: dict(v)
                    for k, v in disk_entries.items()
                    if k not in removed
                }
                for k, v in getattr(self, "_eve_sso_unreadable_entries", {}).items():
                    if isinstance(v, dict) and k not in removed:
                        entries[k] = dict(v)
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
                    removed.discard(key)
            parent = os.path.dirname(self._eve_sso_path)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            app_io.atomic_write_json(self._eve_sso_path, {"version": 2, "accounts": entries}, indent=2)
            with self._eve_auth_lock:
                self._eve_sso_load_failed = False
                rem_set = getattr(self, "_eve_sso_removed_keys", None)
                if isinstance(rem_set, set):
                    rem_set.clear()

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
        res = app_io.load_json_safe(self._eve_sso_path, require_dict=True)
        if res.status == "missing":
            self._eve_sso_load_failed = False
            return
        if res.status == "unreadable":
            self._eve_sso_load_failed = True
            log.warning("[pilot] failed to read saved EVE login store (%s); leaving it untouched", res.error)
            return
        if res.status != "ok" or not isinstance(res.data, dict):
            self._eve_sso_load_failed = False
            log.warning("[pilot] saved EVE login store could not be parsed (%s); backed up to %s", res.error, res.backup_path)
            return
        self._eve_sso_load_failed = False
        data = res.data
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
        self._post_ui(self._refresh_chars_tab_rows)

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
        hub_jwt_fn = getattr(auth, "get_hub_identity_jwt", None)
        if callable(hub_jwt_fn):
            tok = hub_jwt_fn()
        else:
            # Non-ESIAuth test doubles lacking get_hub_identity_jwt still go
            # through the hard pre-send scope guard below.
            tok = getattr(auth, "access_token", None)
        if not isinstance(tok, str):
            return ""
        clean = tok.strip()
        if not pilot_char_checks.is_allowed_hub_identity_jwt(clean):
            return ""
        return clean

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
        if btn is not None:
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
        self._refresh_preview_login_hint()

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
            # Part 5: auto-add EVE-authed character to tracked pilots without disturbing existing slots.
            slots = getattr(self, "_pilot_slots", None)
            if slots is not None:
                cur_names = self._configured_pilots()
                if cname.casefold() not in {n.casefold() for n in cur_names}:
                    self._apply_tracked_pilots(cur_names + [cname])
                target_slot = self._pilot_slots.get(cname.casefold())
                if target_slot is not None:
                    notify_fn = getattr(target_slot.beacon, "notify_eve_login", None)
                    if callable(notify_fn):
                        notify_fn()
            else:
                notify_fn = getattr(getattr(self, "beacon", None), "notify_eve_login", None)
                if callable(notify_fn):
                    notify_fn()
            self._set_eve_login_status("", FG_DIM)
            FCToolPilotGUI._refresh_pilot_pickers(self)
            cc = getattr(self, "_char_checks", None)
            if cc is not None and hasattr(cc, "clear_status"):
                cc.clear_status(cname)
        else:
            short_msg = str(msg or "EVE login failed").strip()
            if len(short_msg) > 48:
                short_msg = short_msg[:45] + "..."
            self._set_eve_login_status(short_msg, FG_ORANGE)
        self._refresh_eve_login_button()
        if hasattr(self, "_refresh_chars_tab_rows"):
            self._refresh_chars_tab_rows()

    def _on_eve_logout_clicked(self, char_name: str | None = None) -> None:
        tracked_cf = str(getattr(self, "config", {}).get("tracked_character", "") or "").strip().casefold()
        target_cf = char_name.strip().casefold() if char_name else ""
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None:
            targets = list(slots.values()) if not target_cf else ([slots[target_cf]] if target_cf in slots else [])
            for slot in targets:
                clear_fn = getattr(slot.beacon, "clear_eve_login_flag", None)
                if callable(clear_fn):
                    clear_fn()
        elif not target_cf or (tracked_cf and target_cf == tracked_cf):
            clear_fn = getattr(getattr(self, "beacon", None), "clear_eve_login_flag", None)
            if callable(clear_fn):
                clear_fn()
        with self._eve_auth_lock:
            rem_set = getattr(self, "_eve_sso_removed_keys", None)
            if not isinstance(rem_set, set):
                rem_set = set()
                self._eve_sso_removed_keys = rem_set
            if target_cf:
                dropped_keys = [target_cf]
                rem_set.add(target_cf)
                target_auth = self._eve_identity_accounts.pop(target_cf, None)
                if self._eve_identity_auth is target_auth:
                    self._eve_identity_auth = next(iter(self._eve_identity_accounts.values()), None)
                to_logout = [target_auth] if target_auth is not None else []
            else:
                dropped_keys = list(self._eve_identity_accounts.keys())
                rem_set.update(self._eve_identity_accounts.keys())
                to_logout = list(self._eve_identity_accounts.values())
                if self._eve_identity_auth is not None and self._eve_identity_auth not in to_logout:
                    to_logout.append(self._eve_identity_auth)
                self._eve_identity_accounts.clear()
                self._eve_identity_auth = None
        cc = getattr(self, "_char_checks", None)
        if target_cf:
            for k in dropped_keys:
                self._preview_clear_char_tile_data(k)
                if cc is not None and hasattr(cc, "forget_character"):
                    cc.forget_character(k)
        else:
            for k in dropped_keys:
                self._preview_clear_char_tile_data(k)
            if cc is not None and hasattr(cc, "forget_all_characters"):
                cc.forget_all_characters()
        self._refresh_eve_login_button()
        self._set_eve_login_status("", FG_DIM)
        for store_attr in ("_implant_toasts", "_ozone_toasts"):
            store = getattr(self, store_attr, None)
            if not isinstance(store, dict):
                continue
            drop_keys = [target_cf] if target_cf else list(store.keys())
            for k in drop_keys:
                toast = store.pop(k, None)
                if toast is not None:
                    try:
                        toast.dismiss()
                    except Exception:
                        pass
        if hasattr(self, "_refresh_chars_tab_rows"):
            self._refresh_chars_tab_rows()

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
            self._post_ui(self._refresh_chars_tab_rows)

        threading.Thread(
            target=_do_logout, daemon=True, name="pilot-eve-logout"
        ).start()

    def _refresh_chars_status(self, extra_msg: str = "") -> None:
        """Backward-compatible seam redirecting to the top-bar EVE login button."""
        if extra_msg:
            self._set_eve_login_status(extra_msg, FG_ORANGE)
        self._refresh_eve_login_button()

    @staticmethod
    def _fit_scroll_region(canvas: tk.Canvas) -> None:
        """All of the content, and at least the canvas: Tk lets a shorter
        region slide down when the wheel turns."""
        box = canvas.bbox("all") or (0, 0, 0, 0)
        canvas.configure(scrollregion=(0, 0, box[2], max(box[3], canvas.winfo_height())))

    @staticmethod
    def _bind_scroll_region(canvas: tk.Canvas, body: tk.Widget, win_id: int) -> None:
        def _on_canvas(e) -> None:
            canvas.itemconfigure(win_id, width=e.width)
            FCToolPilotGUI._fit_scroll_region(canvas)
        body.bind("<Configure>", lambda _e: FCToolPilotGUI._fit_scroll_region(canvas))
        canvas.bind("<Configure>", _on_canvas)

    def _register_scroll_canvas(self, canvas: tk.Canvas) -> None:
        canvases = getattr(self, "_scroll_canvases", None)
        if canvases is None:
            canvases = []
            self._scroll_canvases = canvases
        if canvas not in canvases:
            canvases.append(canvas)
        self._bind_scroll_wheel()

    def _bind_scroll_wheel(self) -> None:
        if getattr(self, "_scroll_wheel_bound", False):
            return
        root = getattr(self, "root", None)
        if root is None:
            return
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            root.bind_all(seq, self._on_global_mousewheel, add="+")
        self._scroll_wheel_bound = True

    def _on_global_mousewheel(self, event) -> None:
        canvases = getattr(self, "_scroll_canvases", None)
        if not canvases:
            return
        root = getattr(self, "root", None)
        if root is None:
            return
        try:
            widget = root.winfo_containing(event.x_root, event.y_root)
        except Exception:
            widget = getattr(event, "widget", None)
        if widget is None:
            return
        cur = widget
        target = None
        ignored_classes = {"Listbox", "Text", "Treeview", "TCombobox"}
        while cur is not None:
            try:
                if cur.winfo_class() in ignored_classes:
                    return
            except Exception:
                pass
            if cur in canvases:
                target = cur
                break
            cur = getattr(cur, "master", None)
        if target is None:
            return
        try:
            if not target.winfo_exists() or not target.winfo_viewable():
                return
        except Exception:
            return
        num = getattr(event, "num", None)
        if num == 4:
            units = -1
        elif num == 5:
            units = 1
        else:
            delta = int(getattr(event, "delta", 0) or 0)
            if delta == 0:
                return
            units = -int(delta / 120)
            if units == 0:
                units = -1 if delta > 0 else 1
        target.yview_scroll(units, "units")

    def _build_settings_tab(self, parent: tk.Frame) -> None:
        # Bottom action bar packed FIRST with side=BOTTOM so "Save & Apply Settings"
        # stays visible at 780x560 and at elevated tk scaling (e.g. 1.51).
        btn_bar = tk.Frame(parent, bg=BG_DARK)
        btn_bar.pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=(4, 8))
        ttk.Button(btn_bar, text="Save & Apply Settings", style="Dark.TButton",
                   command=self._save_and_apply_settings).pack(side=tk.LEFT, padx=(2, 8))
        self._settings_save_status = tk.Label(
            btn_bar, text="", font=("Consolas", 9), fg=FG_DIM, bg=BG_DARK, anchor="w",
        )
        self._settings_save_status.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Scrollable body so all settings remain reachable at small sizes / high DPI.
        scroll_wrap = tk.Frame(parent, bg=BG_DARK)
        scroll_wrap.pack(fill=tk.BOTH, expand=True)
        canvas = tk.Canvas(scroll_wrap, bg=BG_DARK, highlightthickness=0, bd=0)
        vbar = ttk.Scrollbar(scroll_wrap, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=vbar.set)
        vbar.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        body = tk.Frame(canvas, bg=BG_DARK)
        win_id = canvas.create_window((0, 0), window=body, anchor="nw")
        self._bind_scroll_region(canvas, body, win_id)
        self._register_scroll_canvas(canvas)

        # 1. Paths & Character
        pbox = tk.Frame(body, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        pbox.pack(fill=tk.X, padx=10, pady=(10, 6))
        tk.Label(pbox, text="EVE Logs & Character", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).grid(row=0, column=0, columnspan=3, sticky="w", padx=8, pady=(6, 4))

        self._set_char_var = tk.StringVar(value=self.config.get("tracked_character", ""))
        self._set_chat_var = tk.StringVar(value=self.config.get("eve_logs_path", ""))
        self._set_game_var = tk.StringVar(value=self.config.get("gamelogs_path", ""))
        tk.Label(
            pbox, text="Tracked pilots:", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL,
            width=18, anchor="nw",
        ).grid(row=1, column=0, sticky="nw", padx=8, pady=4)
        self._settings_picker = _PilotChipPicker(
            pbox,
            get_selected=self._configured_pilots,
            get_suggestions=self._pilot_suggestions_cached,
            on_change=self._apply_tracked_pilots,
            on_open_refresh=self._refresh_pilot_suggestions_async,
            bg=BG_PANEL,
        )
        self._settings_picker.grid(row=1, column=1, columnspan=2, sticky="ew", padx=4, pady=2)
        for r, (label, var, browse) in enumerate((
            ("Chatlogs folder:", self._set_chat_var, lambda: self._browse_dir(self._set_chat_var)),
            ("Gamelogs folder:", self._set_game_var, lambda: self._browse_dir(self._set_game_var)),
        ), start=2):
            tk.Label(pbox, text=label, font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL,
                     width=18, anchor="w").grid(row=r, column=0, sticky="w", padx=8, pady=2)
            tk.Entry(pbox, textvariable=var, font=("Consolas", 9), bg=BG_ENTRY,
                     fg=FG_WHITE, width=48, relief=tk.RIDGE, bd=1).grid(row=r, column=1, sticky="ew", padx=4, pady=2)
            if browse:
                ttk.Button(pbox, text="Browse", style="Dark.TButton", command=browse).grid(row=r, column=2, padx=6, pady=2)
        pbox.columnconfigure(1, weight=1)
        tk.Label(
            pbox,
            text="Damage and EWAR data need the EVE client in English. Pilot selection applies immediately.",
            font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL, anchor="w",
        ).grid(row=4, column=0, columnspan=3, sticky="w", padx=8, pady=(2, 6))

        # 2. Optional Modules
        mbox = tk.Frame(body, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        mbox.pack(fill=tk.X, padx=10, pady=6)
        tk.Label(mbox, text="Optional Tabs", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(anchor="w", padx=8, pady=(6, 2))
        opt = self.config.get("optional_modules", {})
        self._opt_intel_var = tk.BooleanVar(value=bool(opt.get("intel", False)))
        self._opt_map_var = tk.BooleanVar(value=bool(opt.get("map", False)))
        row_opt = tk.Frame(mbox, bg=BG_PANEL)
        row_opt.pack(fill=tk.X, padx=8, pady=(0, 6))
        for txt, var in (
            ("Intel: send scout reports to the FC", self._opt_intel_var),
            ("Navigation & star map", self._opt_map_var),
        ):
            tk.Checkbutton(
                row_opt, text=txt, variable=var, command=self._on_optional_toggle,
                font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                activebackground=BG_PANEL, activeforeground=FG_TEXT,
            ).pack(side=tk.LEFT, padx=(0, 14))

        # 3. Hub Connection & Privacy
        hbox = tk.Frame(body, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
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
            ("Send fleet data", self._hub_enabled_var),
            ("Auto-link Fleet MOTD", self._hub_autolink_var),
            ("Combat/Tracking", self._priv_combat_var),
            ("EWAR", self._priv_ewar_var),
            ("Cyno/Decloak", self._priv_events_var),
        ):
            tk.Checkbutton(
                hr2, text=txt, variable=var, command=self._on_privacy_toggle,
                font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                activebackground=BG_PANEL, activeforeground=FG_TEXT,
            ).pack(side=tk.LEFT, padx=(0, 10))

        hr3 = tk.Frame(hbox, bg=BG_PANEL)
        hr3.pack(fill=tk.X, padx=8, pady=(0, 6))
        self._show_fc_messages_var = tk.BooleanVar(
            value=bool(hcfg.get("show_fc_messages", True))
        )
        tk.Checkbutton(
            hr3, text="Show messages from the FC",
            variable=self._show_fc_messages_var, command=self._on_privacy_toggle,
            font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
            activebackground=BG_PANEL, activeforeground=FG_TEXT,
        ).pack(side=tk.LEFT)
        ttk.Button(
            hr3, text="Inspect Outbound Data...", style="Dark.TButton",
            command=self._open_inspector,
        ).pack(side=tk.RIGHT)

        # 4. Pilot Fleet Command Line (excludes FC-only refit & form)
        cbox = tk.Frame(body, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        cbox.pack(fill=tk.X, padx=10, pady=6)
        tk.Label(cbox, text="Fleet Command Line (Pilot Commands)", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(anchor="w", padx=8, pady=(6, 2))
        self._pilot_cmd_pills = settings_fleet_cmdline.CategoryPills(
            cbox, PILOT_CMD_CATEGORIES, padx=8
        )
        for key, desc in (
            ("xup", "Type x in fleet chat to be counted."),
            ("help", "Type 'help FCT' in fleet chat to list active pilot commands."),
            ("fcmap", "Type 'fcmap' in fleet chat (requires Navigation & Map tab enabled)."),
            ("intel", "Type 'intel' in any chat channel to open the capture popup (needs the Intel tab on)."),
        ):
            tk.Label(
                self._pilot_cmd_pills.panels[key], text=desc,
                font=("Consolas", 9), fg=FG_DIM, bg=BG_DARK, anchor="w",
            ).pack(fill=tk.X, padx=8, pady=6)
        self._build_intel_enable_offer(self._pilot_cmd_pills.panels["intel"])

        # 5. Updates (Round H: FCPilot self-updates)
        ubox = tk.Frame(body, bg=BG_PANEL, bd=1, relief=tk.RIDGE)
        ubox.pack(fill=tk.X, padx=10, pady=6)
        tk.Label(ubox, text="Updates", font=("Consolas", 10, "bold"),
                 fg=FG_ACCENT, bg=BG_PANEL).pack(anchor="w", padx=8, pady=(6, 2))
        self._update_check_var = tk.BooleanVar(
            value=bool(self.config.get("update_check_enabled", True))
        )
        update_cb = tk.Checkbutton(
            ubox, text="Check GitHub for updates",
            variable=self._update_check_var,
            command=self._on_update_check_toggle,
            font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL,
            selectcolor=BG_ENTRY, activebackground=BG_PANEL,
            activeforeground=FG_TEXT,
        )
        update_cb.pack(anchor="w", padx=8)
        attach_tooltip(
            update_cb,
            "Twice a day, ask GitHub whether a newer FCToolPilot release "
            "exists. When one does, a quiet link appears in the header. "
            "Nothing is downloaded or installed until you click Install.",
        )
        urow = tk.Frame(ubox, bg=BG_PANEL)
        urow.pack(fill=tk.X, padx=8, pady=(4, 4))
        ttk.Button(
            urow, text="Check for updates now",
            style="Dark.TButton",
            command=self._check_updates_now,
        ).pack(side=tk.LEFT)
        self._update_status_label = tk.Label(
            ubox, text="", font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL,
            anchor="w", justify="left", wraplength=360,
        )
        self._update_status_label.pack(fill=tk.X, padx=8, pady=(0, 8))
        ubox.bind(
            "<Configure>",
            lambda e, lbl=self._update_status_label: lbl.configure(
                wraplength=max(180, e.width - 24)
            ),
            add="+",
        )

    def _offer_enable_intel_tab(self) -> None:
        """UX-15: turn on the Intel optional tab when requested from Intel command."""
        if hasattr(self, "_opt_intel_var"):
            self._opt_intel_var.set(True)
        opt = self.config.setdefault("optional_modules", {})
        opt["intel"] = True
        self._save_config()
        if callable(getattr(self, "_sync_optional_tabs", None)):
            self._sync_optional_tabs()
        lbl = getattr(self, "_lbl_intel_enable_offer", None)
        if lbl is not None:
            try:
                lbl.pack_forget()
            except Exception:
                pass
        btn = getattr(self, "_btn_intel_enable_offer", None)
        if btn is not None:
            try:
                btn.pack_forget()
            except Exception:
                pass

    def _build_intel_enable_offer(self, panel: tk.Frame) -> None:
        if bool((self.config.get("optional_modules") or {}).get("intel", False)):
            return
        row = tk.Frame(panel, bg=BG_DARK)
        row.pack(fill=tk.X, padx=8, pady=(0, 6))
        self._lbl_intel_enable_offer = tk.Label(
            row, text="The Intel tab is currently off.",
            font=("Consolas", 9), fg=FG_ORANGE, bg=BG_DARK,
        )
        self._lbl_intel_enable_offer.pack(side=tk.LEFT, padx=(0, 8))
        self._btn_intel_enable_offer = ttk.Button(
            row, text="Turn on Intel tab", style="Dark.TButton",
            command=self._offer_enable_intel_tab,
        )
        self._btn_intel_enable_offer.pack(side=tk.LEFT)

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
            if getattr(self, "_preview_hotkeys", None) is not None:
                try:
                    self._preview_restart_hotkeys()
                except Exception:
                    log.exception("[preview] hotkey refresh after intel disable failed")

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
        if hasattr(self, "_show_fc_messages_var"):
            hcfg["show_fc_messages"] = bool(self._show_fc_messages_var.get())
        if hasattr(self, "_auto_send_ep_var"):
            hcfg["auto_send_episodes"] = bool(self._auto_send_ep_var.get())
        hub_url = str(hcfg.get("url") or "")
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None:
            for slot in list(slots.values()):
                slot.collector.set_privacy(
                    send_combat=hcfg["send_combat"],
                    send_ewar=hcfg["send_ewar"],
                    send_events=hcfg["send_events"],
                )
                action, code = slot.motd_linker.set_auto_enabled(hcfg["auto_link_motd"])
                if action in ("linked", "changed"):
                    slot.beacon.link_code(code, from_motd=False)
                elif action == "unlinked":
                    slot.beacon.unlink()
                slot.beacon.configure(
                    hub_url=hub_url,
                    pilot_name=slot.name,
                    enabled=hcfg["enabled"],
                )
                set_acc = getattr(slot.beacon, "set_accept_messages", None)
                if callable(set_acc):
                    set_acc(bool(hcfg.get("show_fc_messages", True)))
            if hasattr(self, "_idle_beacon"):
                self._idle_beacon.configure(hub_url=hub_url, pilot_name="", enabled=hcfg["enabled"])
                set_acc = getattr(self._idle_beacon, "set_accept_messages", None)
                if callable(set_acc):
                    set_acc(bool(hcfg.get("show_fc_messages", True)))
        else:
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
                hub_url=hub_url,
                pilot_name=str(self.config.get("tracked_character") or ""),
                enabled=hcfg["enabled"],
            )
        if hasattr(self, "_update_check_var"):
            self.config["update_check_enabled"] = bool(self._update_check_var.get())
        self._save_config()

    def _set_settings_save_feedback(self, text: str, color: str = FG_GREEN) -> None:
        lbl = getattr(self, "_settings_save_status", None)
        if lbl is not None:
            try:
                lbl.configure(text=text, fg=color)
            except Exception:
                pass

    def _refresh_settings_save_hub_state(self) -> None:
        lbl = getattr(self, "_settings_save_status", None)
        if lbl is None:
            return
        try:
            if not str(lbl.cget("text") or "").startswith("Saved. Hub:"):
                return
        except Exception:
            return
        badge = getattr(self, "_lbl_hub_badge", None)
        b_txt = ""
        b_fg = FG_GREEN
        if badge is not None:
            try:
                b_txt = str(badge.cget("text") or "").strip()
                b_fg = str(badge.cget("fg") or FG_GREEN)
            except Exception:
                pass
        if not b_txt:
            return
        state_lbl = getattr(self, "_lbl_beacon_status", None)
        detail = ""
        if state_lbl is not None:
            try:
                detail = str(state_lbl.cget("text") or "").strip()
            except Exception:
                pass
        if detail and len(detail) <= 50:
            self._set_settings_save_feedback(f"Saved. Hub: {detail}", b_fg)
        else:
            self._set_settings_save_feedback(f"Saved. {b_txt}", b_fg)

    def _save_and_apply_settings(self) -> None:
        self.config["eve_logs_path"] = self._set_chat_var.get().strip()
        self.config["gamelogs_path"] = self._set_game_var.get().strip()
        hcfg = self.config.setdefault("hub", {})
        old_url = str(hcfg.get("url") or "").strip().rstrip("/")
        new_url = self._hub_url_var.get().strip()
        if new_url and not _is_allowed_hub_url(new_url):
            self._set_settings_save_feedback(
                "Hub address must start with https:// (http:// only for localhost).", FG_ORANGE
            )
            return
        hcfg["url"] = new_url
        if new_url.rstrip("/") != old_url:
            refused_set = getattr(self, "_refused_motd_codes", None)
            if refused_set is not None:
                refused_set.clear()
        want_prefix = (self._hub_prefix_var.get().strip().upper() or "MC")
        hub_on = bool(
            self._hub_enabled_var.get()
            if hasattr(self, "_hub_enabled_var")
            else hcfg.get("enabled", True)
        )
        if not new_url:
            self._set_settings_save_feedback("Saved. No hub address set.", FG_ORANGE)
        elif not hub_on:
            self._set_settings_save_feedback("Saved. Hub sending is off.", FG_DIM)
        else:
            self._set_settings_save_feedback("Saved. Hub: connecting...", FG_ACCENT)
            root = getattr(self, "root", None)
            if root is not None:
                prev = getattr(self, "_save_status_after_id", None)
                if prev is not None:
                    try:
                        root.after_cancel(prev)
                    except Exception:
                        pass
                try:
                    self._save_status_after_id = root.after(
                        1500, self._refresh_settings_save_hub_state
                    )
                except Exception:
                    pass
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None:
            self._idle_motd_linker.set_prefix(want_prefix)
            norm_prefix = self._idle_motd_linker.prefix
            for slot in list(slots.values()):
                slot.motd_linker.set_prefix(want_prefix)
                norm_prefix = slot.motd_linker.prefix
            hcfg["motd_prefix"] = norm_prefix
            _set_prefix_var = getattr(self._hub_prefix_var, "set", None)
            if callable(_set_prefix_var):
                _set_prefix_var(norm_prefix)
            # Keep tracked pilots unchanged (picker applies pilot changes immediately without
            # disturbing remaining slots).
            self._lbl_pilot_hdr.configure(
                text=_format_pilot_header_text(self._configured_pilots())
            )
            self._fit_header_bar()
            gen = getattr(self, "_monitor_gen", 0) + 1
            self._monitor_gen = gen
            self._active_chat_channel_id = ""
            self._active_chat_listener = ""
            self._active_chat_from_backfill = False
            self._on_privacy_toggle()
            self._save_config()
            self._refresh_pilot_suggestions_async()

            def _start_if_current() -> None:
                if getattr(self, "_running", True) and getattr(self, "_monitor_gen", 0) == gen:
                    self._start_monitors()

            self._detach_and_stop_monitors_async(on_done=_start_if_current)
            return

        # Legacy single-pilot path (used by minimal test stubs without _pilot_slots).
        old_tracked = str(self.config.get("tracked_character") or "").strip()
        new_tracked = self._set_char_var.get().strip()
        self.config["tracked_character"] = new_tracked
        hcfg["motd_prefix"] = want_prefix
        self.motd_linker.set_prefix(hcfg["motd_prefix"])
        hcfg["motd_prefix"] = self.motd_linker.prefix
        _set_prefix_var = getattr(self._hub_prefix_var, "set", None)
        if callable(_set_prefix_var):
            _set_prefix_var(self.motd_linker.prefix)
        self._lbl_pilot_hdr.configure(
            text=new_tracked or "Choose your pilot...",
            fg=(FG_ACCENT if not new_tracked else FG_DIM),
        )
        self._fit_header_bar()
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
            for attr in ("_logged_closed_motd", "_logged_refused_motd"):
                logged = getattr(self, attr, None)
                if isinstance(logged, set):
                    for k in [k for k in logged if k[0] == norm]:
                        logged.discard(k)
        self._manual_code_active = norm
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None:
            if not slots:
                self._lbl_beacon_status.configure(
                    text="Add at least one tracked pilot first.",
                    fg=FG_ORANGE,
                )
                return
            for slot in list(slots.values()):
                action, code = slot.motd_linker.set_manual_code(norm)
                if code:
                    slot.last_linked_from_old_log = False
                    slot.beacon.link_code(code, from_motd=False, fleet_channel_id="")
                elif action == "unlinked":
                    slot.last_linked_from_old_log = False
                    slot.beacon.unlink()
            if norm:
                self._last_linked_from_old_log = False
                self._lbl_beacon_status.configure(text=f"Connecting ({norm})...", fg=FG_YELLOW)
            FCToolPilotGUI._refresh_hub_status_ui(self)
            return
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
        self._manual_code_active = ""
        self._linked_fleet_file = ""
        self._current_fleet_channel_id = ""
        self._active_chat_channel_id = ""
        self._active_chat_listener = ""
        self._active_chat_from_backfill = False
        self._last_linked_from_old_log = False
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None:
            for slot in list(slots.values()):
                slot.motd_linker.unlink_current()
                slot.linked_fleet_file = ""
                slot.current_fleet_channel_id = ""
                slot.last_linked_from_old_log = False
                slot.beacon.unlink()
                self._clear_pilot_role_state(slot.key)
            FCToolPilotGUI._sync_links_requester(self)
            FCToolPilotGUI._refresh_hub_status_ui(self)
        else:
            self.motd_linker.unlink_current()
            self.beacon.unlink()
        FCToolPilotGUI._refresh_scout_send_status(self)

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
        logged_ref = getattr(self, "_logged_refused_motd", None)
        if expired and isinstance(logged_ref, set):
            exp_set = set(expired)
            for key in [key for key in logged_ref if key[0] in exp_set]:
                logged_ref.discard(key)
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
            logged_ref = getattr(self, "_logged_refused_motd", None)
            if expired and isinstance(logged_ref, set):
                exp_set = set(expired)
                for key in [key for key in logged_ref if key[0] in exp_set]:
                    logged_ref.discard(key)
            return norm in refused
        return norm in refused

    def _log_ignored_motd_once(self, kind: str, code: str, pilot_key: str, pilot_name: str) -> None:
        attr = "_logged_closed_motd" if kind == "closed" else "_logged_refused_motd"
        seen = getattr(self, attr, None)
        if not isinstance(seen, set):
            seen = set()
            setattr(self, attr, seen)
        key = (code, pilot_key)
        if key in seen:
            return
        if len(seen) >= 128:
            seen.clear()
        seen.add(key)
        if pilot_name:
            log.info("[pilot] ignoring %s Fleet MOTD code %s for %s", kind, code, pilot_name)
        else:
            log.info("[pilot] ignoring %s Fleet MOTD code %s", kind, code)

    def _clear_backfill_only_links_on_closed(self, closed_code: str, slot_ch: str) -> None:
        if getattr(self, "_links_using_hub", False):
            return
        bf_ch = str(getattr(self, "_links_from_backfill_only_ch", "") or "").strip()
        bf_code = str(getattr(self, "_links_from_backfill_only_code", "") or "").strip()
        if not bf_ch:
            return
        code_match = bool(closed_code and bf_code and closed_code == bf_code)
        ch_match = bool(slot_ch and slot_ch == bf_ch)
        if not (code_match or ch_match):
            return
        ct = getattr(self, "_charge_tracker", None)
        if ct is not None:
            if isinstance(ct, links_ledger.LinksLedger):
                ct.viewer_reset(bf_ch)
            else:
                ct.clear()
        self._links_from_backfill_only_ch = ""
        self._links_from_backfill_only_code = ""
        if str(getattr(self, "_chat_data_channel_id", "") or "").strip() == bf_ch:
            self._chat_data_channel_id = ""
        if (
            str(getattr(self, "_active_chat_channel_id", "") or "").strip() == bf_ch
            and bool(getattr(self, "_active_chat_from_backfill", False))
        ):
            self._active_chat_channel_id = ""
            self._active_chat_listener = ""
            self._active_chat_from_backfill = False
        self._post_ui(self._refresh_links_ui)

    def _on_beacon_room_closed(self, closed_code: str, pilot_key: str | None = None) -> None:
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
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None and pilot_key is not None:
            slot = slots.get(pilot_key)
            if slot is None:
                return
            slot_ch = str(getattr(slot, "current_fleet_channel_id", "") or "").strip()
            FCToolPilotGUI._clear_backfill_only_links_on_closed(self, closed, slot_ch)
            cleared_manual = False
            if slot.motd_linker.manual_code and (not closed or slot.motd_linker.manual_code == closed):
                slot.motd_linker.set_manual_code("")
                cleared_manual = True
                if getattr(self, "_manual_code_active", "") == closed:
                    self._manual_code_active = ""
                    if hasattr(self, "_manual_code_var"):
                        self._manual_code_var.set("")
            if slot.motd_linker.auto_code and (not closed or slot.motd_linker.auto_code == closed):
                slot.motd_linker.clear_auto()
            slot.linked_fleet_file = ""
            slot.last_linked_from_old_log = False
            self._clear_pilot_role_state(pilot_key)
            if cleared_manual:
                fallback = slot.motd_linker.effective_code
                if fallback and fallback != closed:
                    slot.beacon.link_code(fallback, from_motd=False, fleet_channel_id="")
            FCToolPilotGUI._sync_links_requester(self)
            FCToolPilotGUI._refresh_hub_status_ui(self)
            return
        cur_ch = str(getattr(self, "_current_fleet_channel_id", "") or "").strip()
        FCToolPilotGUI._clear_backfill_only_links_on_closed(self, closed, cur_ch)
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

    def _on_beacon_invalid_code(self, bad_code: str, pilot_key: str | None = None) -> None:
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
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None and pilot_key is not None:
            slot = slots.get(pilot_key)
            if slot is None:
                return
            if slot.motd_linker.manual_code and (not bad or slot.motd_linker.manual_code == bad):
                _action, fallback = slot.motd_linker.drop_manual_code(bad)
                if getattr(self, "_manual_code_active", "") == bad:
                    self._manual_code_active = ""
                    if hasattr(self, "_manual_code_var"):
                        self._manual_code_var.set("")
                if fallback and fallback != bad:
                    slot.last_linked_from_old_log = False
                    slot.beacon.link_code(fallback, from_motd=False, fleet_channel_id="")
            elif slot.motd_linker.auto_code and (not bad or slot.motd_linker.auto_code == bad):
                slot.motd_linker.clear_auto()
            self._clear_pilot_role_state(pilot_key)
            FCToolPilotGUI._sync_links_requester(self)
            FCToolPilotGUI._refresh_hub_status_ui(self)
            return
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

    def _set_section_status(self, section: str, text: str, color: str = FG_DIM) -> None:
        lbl = getattr(self, _SECTION_STATUS_LABELS[section], None)
        if lbl is not None:
            try:
                lbl.configure(text=text, fg=color)
            except tk.TclError:
                pass

    @staticmethod
    def _beacon_snapshot(bcn: Any) -> dict[str, Any]:
        snap_fn = getattr(bcn, "status_snapshot", None)
        snap = snap_fn() if callable(snap_fn) else None
        return snap if isinstance(snap, dict) else {}

    @staticmethod
    def _scout_waiting_text(st: dict[str, Any], count: int) -> tuple[str, str]:
        """Why a queued report has not reached the hub yet."""
        state = str(st.get("state") or "")
        if state == "closed":
            text = "Room closed. It goes out only if this fleet gets a new room."
        elif state == "conflict":
            text = "Another client already sends for this pilot. Waiting for your FC."
        elif st.get("last_http_status") not in (None, 204, 200) or st.get("last_error"):
            text = "Cannot reach the Hub. Trying again…"
        elif st.get("in_fleet") is not True:
            text = "Will send once you are on the fleet list."
        else:
            return ("Sending…" if count < 2 else f"Sending {count}…", FG_YELLOW)
        return (text + (f" ({count} waiting)" if count > 1 else ""), FG_ORANGE)

    # Every report queued is followed by one dict: "key" names it for the beacon
    # (telemetry_collector.scout_keys).

    @staticmethod
    def _scout_state(item: dict[str, Any]) -> str:
        """"queued", "in_flight", or "" when it is gone (sent or lost)."""
        fn = getattr(item["beacon"], "scout_state", None)
        return str(fn(item["key"])) if callable(fn) else ""

    @staticmethod
    def _scout_on_its_way(item: dict[str, Any], key: tuple, slot: _PilotSlot | None) -> bool:
        """Is exactly this on its way already, with the same pilot's packets?
        If not, the older copy is taken back: the caller queues the new one."""
        if item["key"] == key and item["slot"] is slot:
            return True
        fn = getattr(item["beacon"], "withdraw_scout", None)
        if callable(fn):
            fn(item["key"])
        return False

    def _scout_item(self, key: tuple, slot: _PilotSlot | None, **extra) -> dict[str, Any]:
        bcn = slot.beacon if slot is not None else getattr(self, "beacon", None)
        st = FCToolPilotGUI._beacon_snapshot(bcn)
        return {
            "key": key, "slot": slot, "beacon": bcn,
            "dropped": int(st.get("scout_dropped_seq", 0) or 0),
            "expired": int(st.get("scout_expired_count", 0) or 0),
            "gone_at": None, **extra,
        }

    def _scout_lost_reason(self, item: dict[str, Any], st: dict[str, Any]) -> str:
        """Why a report that is no longer queued was not sent; "" while it is
        still queued or the hub's answer may be on its way."""
        slots = getattr(self, "_pilot_slots", None)
        slot = item["slot"]
        untracked = (slot is not None and isinstance(slots, dict)
                     and slot not in slots.values())
        state = FCToolPilotGUI._scout_state(item)
        if state == "in_flight" or state and not untracked:
            item["gone_at"] = None
            return ""
        now = time.monotonic()
        if item["gone_at"] is None:
            item["gone_at"] = now
        if now - item["gone_at"] < _SCOUT_LOST_S and not state:
            return ""
        if untracked:
            return "that pilot is no longer tracked."
        if int(st.get("scout_dropped_seq", 0) or 0) > item["dropped"]:
            if "accepted by the Hub" in str(st.get("scout_dropped_reason") or ""):
                return "the Hub did not accept it."
            return "you left that fleet room."
        if int(st.get("scout_expired_count", 0) or 0) > item["expired"]:
            return "it is more than 30 minutes old."
        if str(st.get("state") or "") != "linked":
            return "not linked to a Hub room."
        return "the Hub did not confirm it."

    @staticmethod
    def _scout_may_be_there(item: dict[str, Any]) -> bool:
        """Did it leave, without an answer that says whether it arrived?"""
        fn = getattr(item["beacon"], "scout_may_have_arrived", None)
        return callable(fn) and bool(fn(item["key"]))

    def _refresh_scout_send_status(self, st: dict[str, Any] | None = None, *, slot: _PilotSlot | None = None) -> None:
        """What became of the reports sent (U13); runs after a Send and every
        second. The capture section's status line speaks of its captures; the
        other two sections have a line for each report.

        ``st``: the main pilot's snapshot, used for the "Not linked" text only."""
        its = FCToolPilotGUI._its(self)
        waiting: list[dict[str, Any]] = []
        lost: list[str] = []
        for item in list(its.tracked):
            snap = FCToolPilotGUI._beacon_snapshot(item["beacon"])
            reason = FCToolPilotGUI._scout_lost_reason(self, item, snap)
            if reason:
                its.tracked.remove(item)
                lost.append(self._cap_lost(item["ep"], reason,
                                           FCToolPilotGUI._scout_may_be_there(item)))
            else:
                waiting.append({**item, "snap": snap})
        if waiting:
            last = next((i for i in waiting if i["ep"].id == its.cap_ready), waiting[-1])
            text, color = FCToolPilotGUI._scout_waiting_text(last["snap"], len(waiting))
            if last["ep"].id != its.cap_ready:
                text = f"The {self._cap_other(last['ep'])}: {text[0].lower()}{text[1:]}"
            # never over a text that says something else ("Not sent: ...")
            if FCToolPilotGUI._section_text(self, "capture") in ("", its.said):
                its.said = text
                FCToolPilotGUI._set_section_status(self, "capture", text, color)
        if lost:
            self._set_section_status("capture", " ".join(lost), FG_ORANGE)
        if its.lines:
            self._follow_lines()
        if its.cap_retry:
            self._cap_retry_auto()
        if isinstance(st, dict) and st.get("state") == "linked":
            for section in _SECTION_STATUS_LABELS:
                if FCToolPilotGUI._section_text(self, section) == "Not linked to a Hub room":
                    FCToolPilotGUI._set_section_status(self, section, "")

    def _section_text(self, section: str) -> str:
        lbl = getattr(self, _SECTION_STATUS_LABELS[section], None)
        try:
            return str(lbl.cget("text")) if lbl is not None else ""
        except tk.TclError:
            return ""

    def _cap_other(self, ep: ie.Episode) -> str:
        """Words for a capture that is not the one the summary names."""
        shown = self._intelflow_store.get(self._its().cap_ready)
        word = "newer" if shown is not None and ep.created > shown.created else "earlier"
        return f"{word} capture ({_plural(len(self._cap_wire_episode(ep).pilots), 'pilot')})"

    def _cap_mark(self, ep: ie.Episode, lost: str) -> None:
        """Keep in the list that this capture was not sent ("" = it is on its
        way): the status line soon says something else."""
        marks = FCToolPilotGUI._its(self).cap_lost
        if marks.get(ep.id, "") == lost:
            return
        marks.pop(ep.id, None)
        if lost:
            marks[ep.id] = lost
        self._intelflow_render()

    def _cap_lost(self, ep: ie.Episode, reason: str, maybe: bool = False) -> str:
        """A capture was not sent (``maybe``: it left, and nobody knows)."""
        its = self._its()
        its.cap_sent.discard(ep.id)
        self._cap_mark(ep, "not confirmed" if maybe else "not sent")
        if ep.id == its.adv_ep:
            its.adv_sent = False
        if ep.id != its.cap_ready:
            what = "may have arrived, not confirmed:" if maybe else "was not sent:"
            return (f"The {self._cap_other(ep)} {what} {reason} Pick it under "
                    "Past captures to send it again.")
        what = "Not confirmed, your FC may have it already:" if maybe else "Not sent:"
        return f"{what} {reason} Press Send again."

    def _on_scout_delivered(self, sent: dict[str, Any]) -> None:
        """The hub took a packet: ``sent`` is the intel it carried."""
        keys = telemetry_collector.scout_keys(sent)
        its = self._its()
        for line in its.lines:
            if line.item["key"] in keys and line.state != "sent":
                line.last = time.monotonic()
                line.first = line.first or line.last
                line.taken.add(int((sent.get("intel_report") or {}).get("local_part") or 1)
                               if line.kind in _LD_NAMES else 1)
                if line.answer != "refused":
                    line.state = "waiting"      # also one already given up
        self._follow_lines()
        for item in [i for i in its.tracked if i["key"] in keys]:
            its.tracked.remove(item)
            self._cap_sent(item)

    # A report of "Manual Intel" or "Send Local/Dscan" leaves the form when it
    # is sent. From then on it has a line of its own, which follows only it.

    def _send_line(self, line: _SentLine) -> str:
        """Queue ``line`` (again) and show it. Returns why not, "" if queued."""
        its = self._its()
        slot = FCToolPilotGUI._primary_scout_slot(self)
        col = slot.collector if slot is not None else self.collector
        bcn = slot.beacon if slot is not None else self.beacon
        age = time.monotonic() - line.made
        if age > hub_protocol.MAX_SCOUT_AGE_S:
            return "Not sent: it is more than 30 minutes old."
        if line.kind in _LD_NAMES:
            # AM4/AN1: BeaconClient.hub_features is a property returning frozenset[str].
            feats = getattr(bcn, "hub_features", frozenset()) or frozenset()
            if "intel_reports" not in feats:
                return ("Hub does not support intel reports yet" if feats
                        else "Waiting for the Hub connection. Try again in a moment."
                        if self._beacon_snapshot(bcn).get("state") == "linked"
                        else "Not linked to a Hub room")
            # AN3: again under the same id, so that a late arrival is no second
            # report. But the hub keeps an id for the pilot it came from, and
            # takes no missing parts later.
            # And one refused for the hub's limit is not stored: it goes as new.
            if (line.partly or line.answer == "refused"
                    or line.item and line.item["slot"] is not slot):
                line.rid = secrets.token_hex(8)
            parts = line.content.build_wire_parts(report_id=line.rid)
            for part in parts:
                part["age_s"] = age
            line.parts = len(parts)
            key: tuple = ("report", line.rid)
            queued, is_full = col.queue_intel_report_parts(parts), getattr(col, "is_active", None)
        else:
            text = line.content if line.kind == "chat" else self._paste_summary(line.content)[0]
            clean = hub_protocol.sanitize_text
            key = ("intel", line.kind, clean(line.system, hub_protocol.MAX_NAME_LEN),
                   clean(text, hub_protocol.MAX_TEXT_LEN))
            if any(o is not line and o.state == "waiting" and o.item["key"] == key
                   for o in its.lines):
                return "Exactly this is on its way already."
            old = {"age_s": age} if line.item else {}
            queued = col.queue_scout_intel(line.system, text, kind=line.kind, **old)
            is_full = getattr(col, "is_scout_intel_full", None)
        if not queued:
            return FCToolPilotGUI._why_not_queued(is_full)
        line.item = self._scout_item(key, slot)
        line.state, line.at = "waiting", time.monotonic()
        line.taken, line.first, line.last, line.answer = set(), 0.0, 0.0, ""
        line.partly = False
        its.lines = [ln for ln in its.lines if ln is not line] + [line]     # sent last
        bcn.trigger_flush()
        self._follow_lines()
        self._scroll_to_lines(line.section)
        return ""

    def _just_sent(self, section: str) -> bool:
        """Is a click with nothing in the form the second of a double click?
        Not if a system was typed meanwhile."""
        now = time.monotonic()
        system = self._canonicalize_system_name(self._section_system(section))
        return any(ln.section == section and now - ln.at < _DOUBLE_CLICK_S
                   and system == (ln.system if section == "manual" else "")
                   for ln in self._its().lines)

    def _follow_lines(self) -> None:
        its = self._its()
        now = time.monotonic()
        for line in its.lines:
            if line.state == "waiting":
                self._follow_line(line, now)
        its.lines = [ln for ln in its.lines
                     if ln.state != "sent" or now - ln.at < _SENT_SHOWN_S]
        self._show_lines()

    def _follow_line(self, line: _SentLine, now: float) -> None:
        """Has it arrived, or is it lost? A Local in several parts has arrived
        when all of them left within the time the hub waits for them."""
        one = line.parts == 1
        if len(line.taken) < line.parts and not (one and line.answer):
            why = self._scout_lost_reason(line.item, self._beacon_snapshot(line.item["beacon"]))
            if why:
                self._line_failed(line, why)
        elif not one and line.last - line.first >= hub_protocol.INTEL_REPORT_PART_TIMEOUT_S - 2:
            self._line_failed(line, "the link was gone for too long.")
        elif line.answer or line.kind not in _LD_NAMES:
            line.state, line.at = "sent", now
        elif now - line.last > _ANSWER_S:
            line.state, line.why = "failed", (
                "The Hub did not confirm it, so your FC may not have it.")

    @staticmethod
    def _line_failed(line: _SentLine, why: str) -> None:
        maybe = FCToolPilotGUI._scout_may_be_there(line.item)
        line.state = "failed"
        line.partly = (line.parts > 1 and line.answer != "refused"
                       and (maybe or bool(line.taken)))
        line.why = (f"Only a part of it may have arrived: {why}" if line.partly
                    else f"Not confirmed, your FC may have it already: {why}" if maybe
                    else f"Not sent: {why}")

    @staticmethod
    def _line_turn_text(line: _SentLine) -> str:
        """For one that waits because the hub takes only a few at a time."""
        fn = getattr(line.item["beacon"], "report_wait_s", None)
        wait = (fn(line.item["key"]) if callable(fn)
                and FCToolPilotGUI._scout_state(line.item) == "queued" else 0.0)
        if wait < 1.0:
            return ""
        when = ("a few seconds" if wait <= 15.0 else
                f"about {math.ceil(wait / 10.0) * 10} seconds")
        return f"waiting for its turn. It goes out by itself in {when}."

    def _line_text(self, line: _SentLine) -> tuple[str, str]:
        note = f' "{textwrap.shorten(line.note, 40, placeholder="…")}"' if line.note else ""
        head = f"{line.what}, {line.system or 'no system'}{note}"
        if line.state == "failed":
            return f"{head}. {line.why}", FG_ORANGE
        if line.state == "sent":
            return (f"{head}: Sent" if line.answer != "fc" else f"{head}: The FC has it"), FG_GREEN
        left = len(line.taken)
        if left >= line.parts:
            return f"{head}: waiting for the Hub's answer…", FG_YELLOW
        text, color = self._scout_waiting_text(self._beacon_snapshot(line.item["beacon"]), 1)
        if text == "Sending…":
            text = self._line_turn_text(line) or text
        slots = getattr(self, "_pilot_slots", None)
        if isinstance(slots, dict) and len(slots) > 1:      # it stays with this one
            text = text.replace("you are", f"{getattr(line.item['slot'], 'name', '')} is")
        text = f"{text[0].lower()}{text[1:]}"
        return (f"{head}: {f'{left} of {line.parts} parts have left, ' if left else ''}{text}",
                color)

    def _show_lines(self) -> None:
        """Draw the sections' lines, if they changed."""
        its = self._its()
        now = time.monotonic()
        rank = {"failed": 0, "waiting": 1, "sent": 2}
        for section, attr in (("manual", "_manual_lines"), ("local", "_local_lines")):
            box = getattr(self, attr, None)
            if box is None or not box.winfo_exists():       # the tab is switched off
                continue
            lines = [ln for ln in its.lines if ln.section == section]
            top = sorted(reversed(lines),       # the newest first, also in one clock tick
                         key=lambda ln: (rank[ln.state], -ln.at))[:_MAX_LINES]
            if lines and lines[-1] not in top:      # what he has just sent is always seen
                top[-1] = lines[-1]
            rows = []
            for line in top:
                buttons = []
                if line.state == "failed":
                    if now - line.made <= hub_protocol.MAX_SCOUT_AGE_S:
                        buttons.append(("Send again", self._line_send_again))
                    buttons.append(("x", self._line_drop))
                elif line.state == "waiting" and not line.taken and now - line.at >= 1.0:
                    # (not under the second click of a double click on Send)
                    buttons.append(("Take back", self._line_take_back))
                rows.append((line, *self._line_text(line), tuple(buttons)))
            rest = [ln.state for ln in lines if ln not in top]
            more = [f"+{rest.count(state)} more {word}" for state, word in
                    (("failed", "not sent"), ("waiting", "waiting")) if state in rest]
            if more:
                rows.append((None, ", ".join(more), FG_DIM, ()))
            if rows == its.lines_shown.get(section, []):
                continue
            its.lines_shown[section] = rows
            for child in box.winfo_children():
                child.destroy()
            for line, text, color, buttons in rows:
                row = tk.Frame(box, bg=BG_PANEL)
                row.pack(fill=tk.X, pady=1)
                for label, command in reversed(buttons):
                    tk.Button(
                        row, text=label, font=("Consolas", 8), bg=BG_ENTRY, fg=FG_TEXT,
                        relief=tk.RIDGE, bd=1, padx=4, pady=0,
                        command=lambda _c=command, _l=line: _c(_l),
                    ).pack(side=tk.RIGHT, padx=(4, 0))
                lbl = tk.Label(row, text=text, font=("Consolas", 9), fg=color, bg=BG_PANEL,
                               anchor="w", justify=tk.LEFT)
                self._wrap_to_width(lbl)
                lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
            if not rows:
                box.pack_forget()
            elif not box.winfo_manager():
                box.pack(fill=tk.X, padx=8, pady=(0, 4))

    def _scroll_to_lines(self, section: str) -> None:
        """In a small window the new line may lie below the edge."""
        canvas = getattr(self, "_intel_scroll_canvas", None)
        box = getattr(self, f"_{section}_lines", None)
        try:
            if canvas is None or box is None or not canvas.winfo_ismapped():
                return
            self.root.update_idletasks()
            self._fit_scroll_region(canvas)
            below = (box.winfo_rooty() + box.winfo_height()
                     - canvas.winfo_rooty() - canvas.winfo_height())
            if 0 < below and box.winfo_height() < canvas.winfo_height():
                total = float(str(canvas.cget("scrollregion")).split()[3])
                canvas.yview_moveto((canvas.canvasy(0) + below + 4) / total)
        except tk.TclError:
            pass

    def _line_send_again(self, line: _SentLine) -> None:
        why = self._send_line(line)
        self._set_section_status(line.section, why, FG_ORANGE)

    def _line_drop(self, line: _SentLine) -> None:
        its = self._its()
        its.lines = [ln for ln in its.lines if ln is not line]
        self._show_lines()

    def _line_take_back(self, line: _SentLine) -> None:
        """Into the form again, with its system and note, if it is still here."""
        its = self._its()
        draft = self._intel_draft
        why = ""
        if line.kind == "chat":
            if self._scout_msg_var.get().strip():
                why = "The Intel field is in use. Send or clear it first."
        elif (line.kind == "paste") != its.legacy:
            why = "This Hub takes it in another form."
        elif line.kind == "paste":
            if self._txt_paste.get("1.0", tk.END).strip():
                why = "The text box is in use. Send or clear it first."
        elif not draft.has_content() and self._ld_note() not in ("", line.note):
            why = "The Note field is in use. Clear it first."
        elif self._ld_content(line.kind) is not None:
            why = f"Another {_LD_NAMES[line.kind]} is attached. Send or remove it first."
        elif draft.has_content() and (line.system, line.note) != (
                self._canonicalize_system_name(self._section_system("local")), self._ld_note()):
            other = _LD_NAMES["dscan" if line.kind == "local" else "local"]
            why = f"The {other} attached has another system or note. Send or remove it first."
        if not why and not line.item["beacon"].take_back_scout(line.item["key"], line.parts):
            why = "It is being sent just now."
        if why:
            self._set_section_status(line.section, f"Not taken back. {why}", FG_ORANGE)
            return
        if line.kind == "chat":
            self._scout_msg_var.set(line.content)
            self._scout_sys_var.set(line.system)
        else:
            if not draft.has_content():     # a removed paste's lookup may still run
                self._intel_sys_detect_done = None
            self._fill_section_system("local", line.system)
            if line.typed:
                its.sys_auto["local"] = ""
            if line.kind == "paste":
                self._txt_paste.insert("1.0", line.content)
                its.legacy_looked = True
            else:
                draft.put_back(line.kind, line.content, line.made)
                self._intel_rep_note_var.set(line.note)
                self._refresh_intel_draft_ui()
        if self._scout_may_be_there(line.item):
            self._set_section_status(
                line.section, "Taken back, but your FC may have it already.", FG_ORANGE)
        else:
            self._set_section_status(line.section, "Taken back. It is not sent.")
        self._line_drop(line)

    def _confirm_open_room_for_backfill_links(self, st: dict[str, Any], slot: _PilotSlot | None = None) -> None:
        bf_ch = str(getattr(self, "_links_from_backfill_only_ch", "") or "").strip()
        if not bf_ch:
            return
        if not (
            FCToolPilotGUI._slot_is_linked(st)
            and st.get("last_http_status") in (200, 204)
        ):
            return
        bf_code = str(getattr(self, "_links_from_backfill_only_code", "") or "").strip()
        slot_ch = str(
            (getattr(slot, "current_fleet_channel_id", "") if slot is not None else getattr(self, "_current_fleet_channel_id", ""))
            or ""
        ).strip()
        room_code = hub_protocol.normalize_member_code(str(st.get("room_code") or ""))
        if (bf_code and room_code and room_code == bf_code) or (slot_ch and slot_ch == bf_ch):
            self._links_from_backfill_only_ch = ""
            self._links_from_backfill_only_code = ""

    def _on_slot_beacon_status(self, pilot_key: str, _st: dict[str, Any]) -> None:
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None and pilot_key not in slots:
            return
        slot = slots.get(pilot_key) if isinstance(slots, dict) else None
        if isinstance(_st, dict):
            FCToolPilotGUI._confirm_open_room_for_backfill_links(self, _st, slot=slot)
        sync_lk = getattr(self, "_sync_links_requester", None)
        if callable(sync_lk):
            sync_lk()
        self._refresh_hub_status_ui()
        self._refresh_role_signup_ui()
        self._refresh_intel_send_box_visibility()

    @staticmethod
    def _slot_is_linked(st: dict[str, Any]) -> bool:
        return (
            str(st.get("state") or "") == "linked"
            and bool(st.get("room_code"))
            and st.get("in_fleet") is True
            and not st.get("last_error")
            and st.get("last_http_status") in (None, 204, 200)
        )

    @staticmethod
    def _slot_status_summary(slot: _PilotSlot, st: dict[str, Any]) -> tuple[str, str]:
        state = str(st.get("state") or "waiting")
        code = str(st.get("room_code") or "")
        last_err = str(st.get("last_error") or "")
        last_status = st.get("last_http_status")
        if state == "conflict":
            return ("conflict (another client sending)", FG_ORANGE)
        if getattr(slot, "fctool_takeover_until", 0.0) > time.monotonic():
            return ("taking over from FCTool", FG_YELLOW)
        if state == "linked" and code:
            if last_status == 429:
                msg = last_err or "Rate limited by hub; retrying shortly."
                return (f"{code} - {msg}", FG_ORANGE)
            if last_err or (last_status is not None and last_status not in (204, 200)):
                return (f"error ({last_status or 'net'}): {last_err or 'retrying'}", FG_ORANGE)
            if st.get("in_fleet") is None:
                return (f"connecting ({code})", FG_YELLOW)
            if st.get("in_fleet") is False:
                return (f"not on fleet list ({code})", FG_ORANGE)
            return (f"linked ({code})", FG_GREEN)
        if state == "insecure_url":
            return ("insecure hub URL", FG_RED)
        if state == "closed":
            return ("room closed", FG_ORANGE)
        if state == "invalid_code":
            if slot.last_linked_from_old_log:
                return ("waiting for Fleet MOTD", FG_YELLOW)
            return ("bad code", FG_RED)
        if state == "disabled":
            return ("disabled", FG_DIM)
        if state == "no_url":
            return ("no hub URL", FG_ORANGE)
        if state == "no_pilot":
            return ("no pilot", FG_ORANGE)
        if slot.motd_state == "no_code":
            return (_MOTD_NO_CODE_TEXT, FG_YELLOW)
        if slot.fleet_seen_mono is not None and (time.monotonic() - slot.fleet_seen_mono) >= _MOTD_MISSING_HELP_AFTER_S:
            return (_MOTD_MISSING_HELP_TEXT, FG_YELLOW)
        return ("waiting for Fleet MOTD", FG_YELLOW)

    def _onboarding_connect_hub(self, url_var: tk.StringVar, err_lbl: tk.Label | None = None) -> None:
        raw = str(url_var.get() or "").strip()
        if not raw:
            if err_lbl is not None:
                err_lbl.configure(text="Paste the hub address from your FC.", fg=FG_ORANGE)
            return
        if not _is_allowed_hub_url(raw):
            if err_lbl is not None:
                err_lbl.configure(
                    text="Hub address must start with https:// (http:// only for localhost).",
                    fg=FG_ORANGE,
                )
            return
        hcfg = self.config.setdefault("hub", {})
        hcfg["url"] = raw
        if hasattr(self, "_hub_url_var"):
            self._hub_url_var.set(raw)
        # AY5: propagate the new URL to already-running pilot slots & idle beacon.
        hub_enabled = bool(hcfg.get("enabled", True))
        slots = self._pilot_slots
        for slot in list(slots.values()):
            slot.beacon.configure(hub_url=raw, pilot_name=slot.name, enabled=hub_enabled)
        self._idle_beacon.configure(hub_url=raw, pilot_name="", enabled=hub_enabled)
        self._save_config()
        self._pilot_status_rows.clear()
        self._refresh_hub_status_ui()
        gen = getattr(self, "_monitor_gen", 0) + 1
        self._monitor_gen = gen

        def _start_if_current() -> None:
            if getattr(self, "_running", True) and getattr(self, "_monitor_gen", 0) == gen:
                self._start_monitors()

        self._detach_and_stop_monitors_async(on_done=_start_if_current)

    def _build_onboarding_steps(self, frame: tk.Frame, *, need_pilot: bool, need_url: bool) -> None:
        if need_pilot:
            sugs = self._pilot_suggestions_cached()
            found = sugs[0] if sugs else ""
            r1 = tk.Frame(frame, bg=BG_PANEL)
            r1.pack(fill=tk.X, pady=1)
            if found:
                tk.Label(
                    r1, text=f"1. Your pilot: {found}",
                    font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL, anchor="w",
                ).pack(side=tk.LEFT, padx=(0, 6))
                ttk.Button(
                    r1, text="Use this pilot", style="Dark.TButton",
                    command=lambda _nm=found: self._apply_tracked_pilots([_nm]),
                ).pack(side=tk.LEFT, padx=(0, 4))
                ttk.Button(
                    r1, text="Other...", style="Dark.TButton",
                    command=self._open_pilot_picker,
                ).pack(side=tk.LEFT)
            else:
                tk.Label(
                    r1, text="1. Your pilot:",
                    font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL, anchor="w",
                ).pack(side=tk.LEFT, padx=(0, 6))
                ttk.Button(
                    r1, text="Choose your pilot...", style="Dark.TButton",
                    command=self._open_pilot_picker,
                ).pack(side=tk.LEFT)
                if not getattr(self, "_discovery_running", False):
                    try:
                        self._refresh_pilot_suggestions_async()
                    except Exception:
                        pass
        if need_url:
            r2 = tk.Frame(frame, bg=BG_PANEL)
            r2.pack(fill=tk.X, pady=2)
            tk.Label(
                r2, text="2. Hub address: ask your FC, paste it here",
                font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL, anchor="w",
            ).pack(side=tk.LEFT, padx=(0, 6))
            url_var = tk.StringVar(value=str(self.config.get("hub", {}).get("url", "") or ""))
            err_lbl = tk.Label(frame, text="", font=("Consolas", 9), fg=FG_ORANGE, bg=BG_PANEL, anchor="w")
            entry = tk.Entry(
                r2, textvariable=url_var, font=("Consolas", 9),
                bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
                width=26, relief=tk.RIDGE, bd=1,
            )
            entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))
            entry.bind("<Return>", lambda _e: self._onboarding_connect_hub(url_var, err_lbl))
            ttk.Button(
                r2, text="Connect", style="Dark.TButton",
                command=lambda: self._onboarding_connect_hub(url_var, err_lbl),
            ).pack(side=tk.LEFT)
            err_lbl.pack(fill=tk.X)
        r3 = tk.Frame(frame, bg=BG_PANEL)
        r3.pack(fill=tk.X, pady=1)
        tk.Label(
            r3, text="3. Join the fleet. The rest happens by itself.",
            font=("Consolas", 9), fg=FG_DIM, bg=BG_PANEL, anchor="w",
        ).pack(side=tk.LEFT)

    def _sync_sender_marks(self) -> None:
        """Hold PilotSenderMark ONLY for pilots FCPilot is really sending for,
        and wait 62s when taking over from FCTool's MemberSenderMark (J5a-5)."""
        marks = getattr(self, "_sender_marks", None)
        if marks is None:
            return
        active_names: list[str] = []
        now_m = time.monotonic()
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None:
            for slot in list(slots.values()):
                try:
                    st = slot.beacon.status_snapshot()
                except Exception:
                    continue
                fc_running = member_link.is_fctool_sending(slot.name)
                was_waiting = getattr(slot, "fctool_takeover_until", 0.0)
                hub_url = str(st.get("hub_url") or "")
                code = slot.motd_linker.effective_code
                if not (hub_url and code and bool(self.config.get("hub", {}).get("enabled", True))):
                    slot.fctool_takeover_until = 0.0
                    continue
                if fc_running:
                    active_names.append(slot.name)
                    slot.fctool_takeover_until = now_m + member_link.TAKEOVER_WAIT_S
                    if st.get("state") != "disabled" and hub_url:
                        slot.beacon.configure(hub_url, slot.name, enabled=False)
                    continue
                if was_waiting > now_m:
                    active_names.append(slot.name)
                    if st.get("state") != "disabled" and hub_url:
                        slot.beacon.configure(hub_url, slot.name, enabled=False)
                    continue
                if was_waiting:
                    slot.fctool_takeover_until = 0.0
                    if hub_url and code:
                        slot.beacon.configure(hub_url, slot.name, enabled=True)
                        slot.beacon.link_code(code, from_motd=True, fleet_channel_id=slot.current_fleet_channel_id)
                        st = slot.beacon.status_snapshot()
                if (
                    bool(st.get("hub_url"))
                    and bool(st.get("room_code"))
                    and str(st.get("state") or "")
                    not in ("disabled", "closed", "invalid_code", "insecure_url", "no_url", "no_pilot", "waiting", "conflict")
                ):
                    active_names.append(slot.name)
        marks.sync_active(active_names)

    def _refresh_hub_status_ui(self) -> None:
        self._sync_sender_marks()
        slots = getattr(self, "_pilot_slots", None)
        if slots is None:
            snap_fn = getattr(getattr(self, "beacon", None), "status_snapshot", None)
            if callable(snap_fn):
                self._apply_beacon_status(snap_fn())
            return

        slot_list = list(slots.values())
        frame = getattr(self, "_pilot_status_frame", None)
        row_cache: dict[str, tuple[tk.Frame, tk.Label, tk.Label, tk.Label]] | None = getattr(self, "_pilot_status_rows", None)
        if row_cache is None:
            row_cache = {}
            self._pilot_status_rows = row_cache

        hub_url_empty = not str(self.config.get("hub", {}).get("url", "") or "").strip()
        if not slot_list:
            if frame is not None:
                found_name = (self._pilot_suggestions_cached() or [""])[0]
                key = f"__onboard__{int(hub_url_empty)}__{found_name}"
                if list(row_cache.keys()) != [key]:
                    for child in frame.winfo_children():
                        child.destroy()
                    row_cache.clear()
                    box = tk.Frame(frame, bg=BG_PANEL)
                    box.pack(fill=tk.X, pady=2)
                    self._build_onboarding_steps(box, need_pilot=True, need_url=hub_url_empty)
                    dummy = tk.Label(box, bg=BG_PANEL)
                    row_cache[key] = (box, dummy, dummy, dummy)
            self._apply_beacon_status(self._idle_beacon.status_snapshot())
            return

        snaps = [(slot, slot.beacon.status_snapshot()) for slot in slot_list]
        cc_now = getattr(self, "_char_checks", None)
        if cc_now is not None:
            for slot, st in snaps:
                if (
                    getattr(slot, "fit_check_needs_resend", False)
                    and self._slot_is_linked(st)
                    and slot.collector.active
                ):
                    if cc_now.resend_last_fit_check(slot.key):
                        slot.fit_check_needs_resend = False
        if frame is not None:
            want_keys = [slot.key for slot, _st in snaps]
            if hub_url_empty:
                want_keys.append("__onboard_url__")
            if list(row_cache.keys()) != want_keys:
                for child in frame.winfo_children():
                    child.destroy()
                row_cache.clear()
                for slot, _st in snaps:
                    row = tk.Frame(frame, bg=BG_PANEL)
                    row.pack(fill=tk.X, pady=1)
                    lbl_name = tk.Label(
                        row, text=slot.name, font=("Consolas", 8, "bold"),
                        fg=FG_TEXT, bg=BG_PANEL, width=22, anchor="w",
                    )
                    lbl_name.pack(side=tk.LEFT)
                    lbl_state = tk.Label(
                        row, text="", font=("Consolas", 8),
                        fg=FG_DIM, bg=BG_PANEL, anchor="w",
                    )
                    lbl_state.pack(side=tk.LEFT, fill=tk.X, expand=True)
                    attach_tooltip(lbl_state, "")
                    lbl_counts = tk.Label(
                        row, text="", font=("Consolas", 8),
                        fg=FG_DIM, bg=BG_PANEL, anchor="e",
                    )
                    lbl_counts.pack(side=tk.RIGHT)
                    row_cache[slot.key] = (row, lbl_name, lbl_state, lbl_counts)
                if hub_url_empty:
                    # AY5: keep step 2 (hub address) visible even after pilot is chosen.
                    obox = tk.Frame(frame, bg=BG_PANEL)
                    obox.pack(fill=tk.X, pady=(4, 2))
                    self._build_onboarding_steps(obox, need_pilot=False, need_url=True)
                    dummy = tk.Label(obox, bg=BG_PANEL)
                    row_cache["__onboard_url__"] = (obox, dummy, dummy, dummy)
            for slot, st in snaps:
                label_txt, color = self._slot_status_summary(slot, st)
                _row, lbl_name, lbl_state, lbl_counts = row_cache[slot.key]
                lbl_name.configure(text=slot.name)
                lbl_state.configure(text=label_txt, fg=color)
                # AY11/UX-27: keep sent/fail out of row text; show as tooltip instead.
                lbl_counts.configure(text="")
                row_tip = f"Sent: {st.get('packets_sent', 0)} | Fail: {st.get('packets_failed', 0)}"
                update_tooltip(lbl_state, row_tip)
            # AY11/UX-27: keep manual fleet code field visible while ANY pilot is unlinked.
            mwrap = getattr(self, "_manual_code_wrap", None)
            if mwrap is not None:
                all_linked = bool(snaps) and all(self._slot_is_linked(st) for _s, st in snaps)
                if all_linked and mwrap.winfo_manager():
                    mwrap.pack_forget()
                elif not all_linked and not mwrap.winfo_manager():
                    anchor = getattr(self, "_btn_unlink", None)
                    if anchor is not None and anchor.winfo_manager():
                        mwrap.pack(side=tk.LEFT, before=anchor)
                    else:
                        mwrap.pack(side=tk.LEFT)

        if len(snaps) == 1:
            slot0, st0 = snaps[0]
            self._last_linked_from_old_log = bool(slot0.last_linked_from_old_log)
            self._apply_beacon_status(st0)
            return

        # Multi-pilot header badge and summary strip.
        total = len(snaps)
        linked_n = sum(1 for _slot, st in snaps if self._slot_is_linked(st))
        total_sent = sum(int(st.get("packets_sent", 0) or 0) for _slot, st in snaps)
        total_fail = sum(int(st.get("packets_failed", 0) or 0) for _slot, st in snaps)
        any_err = any(
            str(st.get("state") or "") in ("conflict", "insecure_url", "invalid_code")
            or bool(st.get("last_error"))
            or (st.get("last_http_status") not in (None, 204, 200))
            for _slot, st in snaps
        )
        badge_color = FG_GREEN if linked_n >= 1 else (FG_ORANGE if any_err else FG_YELLOW)
        badge = getattr(self, "_lbl_hub_badge", None)
        if badge is not None:
            badge.configure(text=f"HUB: {linked_n}/{total}", fg=badge_color)
        status_lbl = getattr(self, "_lbl_beacon_status", None)
        if status_lbl is not None:
            if linked_n >= 1:
                status_lbl.configure(text=f"{linked_n} of {total} pilots linked", fg=FG_GREEN)
            elif any_err:
                status_lbl.configure(text=f"0 of {total} pilots linked (check status below)", fg=FG_ORANGE)
            else:
                status_lbl.configure(text=f"Waiting for Fleet MOTD ({total} pilots)", fg=FG_YELLOW)
        stats_lbl = getattr(self, "_lbl_beacon_stats", None)
        if stats_lbl is not None:
            stats_lbl.configure(text=f"Pilots: {total}")
        if status_lbl is not None:
            update_tooltip(status_lbl, f"Sent: {total_sent} | Fail: {total_fail}")
        scout_slot = FCToolPilotGUI._primary_scout_slot(self)
        if scout_slot is not None:
            FCToolPilotGUI._refresh_scout_send_status(self, scout_slot.beacon.status_snapshot(), slot=scout_slot)

    def _apply_beacon_status(self, st: dict[str, Any]) -> None:
        if isinstance(st, dict):
            FCToolPilotGUI._confirm_open_room_for_backfill_links(self, st, slot=None)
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
            if last_err or (last_status is not None and last_status not in (204, 200)):
                detail = last_err or f"Temporary issue ({last_status})"
                link_lbl = "Linked" if src == "motd" else f"Linked ({src})"
                self._lbl_hub_badge.configure(text="HUB: offline", fg=FG_ORANGE)
                self._lbl_beacon_status.configure(
                    text=f"{link_lbl}: {code} - {detail}",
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
                link_lbl = "Linked" if src == "motd" else f"Linked ({src})"
                self._lbl_hub_badge.configure(text=f"HUB: {code}", fg=FG_GREEN)
                self._lbl_beacon_status.configure(text=f"{link_lbl}: {code}", fg=FG_GREEN)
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
            self._lbl_beacon_status.configure(text="Sending is off (Settings > Send fleet data).", fg=FG_DIM)
        elif state == "no_url":
            self._lbl_hub_badge.configure(text="HUB: no address", fg=FG_ORANGE)
            self._lbl_beacon_status.configure(text="No hub address yet. Ask your FC, then enter it in Settings.", fg=FG_ORANGE)
        elif state == "no_pilot":
            self._lbl_hub_badge.configure(text="HUB: NO PILOT", fg=FG_ORANGE)
            self._lbl_beacon_status.configure(text="Choose your pilot.", fg=FG_ORANGE)
        else:
            self._lbl_hub_badge.configure(text="HUB: WAIT", fg=FG_YELLOW)
            self._lbl_beacon_status.configure(text="Waiting for Fleet MOTD", fg=FG_YELLOW)
        iv_ms = st.get("adaptive_interval_ms", 1500)
        try:
            iv_s = float(iv_ms) / 1000.0
            iv_txt = f"{iv_s:.0f}" if abs(iv_s - round(iv_s)) < 1e-6 else f"{iv_s:g}"
            cad_txt = f"Updates every {iv_txt} s"
        except (TypeError, ValueError):
            cad_txt = "Updates every --"
        # AY11/UX-27: _refresh_hub_status_ui manages _manual_code_wrap for multi-pilot;
        # keep single-pilot fallback consistent when _pilot_slots is absent.
        if getattr(self, "_pilot_slots", None) is None:
            mwrap = getattr(self, "_manual_code_wrap", None)
            if mwrap is not None:
                is_linked = (state == "linked")
                if is_linked and mwrap.winfo_manager():
                    mwrap.pack_forget()
                elif not is_linked and not mwrap.winfo_manager():
                    anchor = getattr(self, "_btn_unlink", None)
                    if anchor is not None and anchor.winfo_manager():
                        mwrap.pack(side=tk.LEFT, before=anchor)
                    else:
                        mwrap.pack(side=tk.LEFT)
        tip_txt = f"Sent: {st.get('packets_sent', 0)} | Fail: {st.get('packets_failed', 0)}"
        try:
            update_tooltip(self._lbl_beacon_status, tip_txt)
        except Exception:
            pass
        self._lbl_beacon_stats.configure(text=cad_txt)
        FCToolPilotGUI._refresh_scout_send_status(self, st)

    @staticmethod
    def _summarize_outbound_packet(pilot_nm: str, payload: Any) -> str:
        """UX-28: plain-English summary built from an outbound telemetry packet."""
        if not isinstance(payload, dict):
            return f"Sent for {pilot_nm or 'pilot'}: telemetry update."
        parts: list[str] = []
        if payload.get("ship") or payload.get("ship_type_id") or payload.get("ship_name"):
            parts.append("ship")
        dmg_out = bool(payload.get("dps_out") or payload.get("damage_out") or payload.get("combat_out"))
        dmg_in = bool(payload.get("dps_in") or payload.get("damage_in") or payload.get("combat_in"))
        if dmg_out and dmg_in:
            parts.append("damage out/in")
        elif dmg_out:
            parts.append("damage out")
        elif dmg_in:
            parts.append("damage in")
        elif payload.get("combat"):
            parts.append("damage out/in")
        if payload.get("ewar") or payload.get("ewar_active"):
            parts.append("EWAR")
        if payload.get("cyno_up") or payload.get("events"):
            parts.append("events")
        if payload.get("fit_check") is not None:
            parts.append("fit check")
        who = pilot_nm or str(payload.get("pilot_name") or payload.get("character_name") or "pilot")
        detail = ", ".join(parts) if parts else "status heartbeat"
        return f"Sent for {who}: {detail}."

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
        summary_lbl = tk.Label(
            win, text="No packets sent yet.", font=("Consolas", 9, "bold"),
            fg=FG_ACCENT, bg=BG_PANEL, anchor="w", justify=tk.LEFT, wraplength=720,
            padx=8, pady=4,
        )
        summary_lbl.pack(fill=tk.X, padx=10, pady=(10, 2))
        also_lbl = tk.Label(
            win,
            text=(
                "Also sent while linked: fit check results (hull, matching fit, and missing module names, "
                "when checked) and any scout intel reports you send. "
                "With an EVE login, a short-lived sign-in token that can only read your online status "
                "is sent to the hub to prove who the pilot is; your full EVE login, implants, and assets "
                "stay on this PC."
            ),
            font=("Consolas", 9), fg=FG_DIM, bg=BG_DARK,
            anchor="w", justify=tk.LEFT, wraplength=720,
        )
        also_lbl.pack(fill=tk.X, padx=10, pady=(0, 4))
        txt = tk.Text(win, bg=BG_ENTRY, fg=FG_TEXT, font=("Consolas", 9), relief=tk.RIDGE, bd=1)

        def _refresh():
            slots = getattr(self, "_pilot_slots", None)
            tagged: list[tuple[str, dict[str, Any]]] = []
            if slots:
                for slot in list(slots.values()):
                    for item in slot.beacon.inspect_recent():
                        tagged.append((slot.name, item))
                tagged.sort(
                    key=lambda pair: (float(pair[1].get("ts") or 0.0), str(pair[1].get("utc") or "")),
                    reverse=True,
                )
            else:
                pilot_nm = str(self.config.get("tracked_character") or "")
                for item in reversed(self.beacon.inspect_recent()):
                    tagged.append((pilot_nm, item))
            if tagged:
                p0, item0 = tagged[0]
                summary_lbl.configure(
                    text=self._summarize_outbound_packet(p0, item0.get("payload"))
                )
            else:
                summary_lbl.configure(text="No packets sent yet (beacon is silent while idle).")
            txt.configure(state=tk.NORMAL)
            txt.delete("1.0", tk.END)
            if not tagged:
                txt.insert("1.0", "No packets sent yet (beacon is silent while idle).\n")
            for pilot_nm, item in tagged:
                prefix = f"[{pilot_nm}] " if pilot_nm else ""
                header = f"=== {prefix}{item['utc']} | HTTP {item['status']} | {item['bytes_gz']} bytes gz ===\n"
                txt.insert(tk.END, header + json.dumps(item["payload"], indent=2) + "\n\n")
            txt.configure(state=tk.DISABLED)

        ttk.Button(win, text="Refresh", style="Dark.TButton", command=_refresh).pack(
            side=tk.BOTTOM, pady=(0, 8)
        )
        txt.pack(fill=tk.BOTH, expand=True, padx=10, pady=(2, 6))
        win.bind("<Escape>", lambda e: win.destroy())
        _refresh()
        ui_helpers.center_over(win, self.root)

    # -- scout send actions -------------------------------------------------

    # The System fields: each section has its own.

    def _section_system(self, section: str) -> str:
        var = getattr(self, _SECTION_SYS_VARS[section], None)
        return str(var.get() or "").strip() if var is not None else ""

    def _sys_is_typed(self, section: str) -> bool:
        """The field holds the user's own text, not what FCPilot put there."""
        text = self._section_system(section)
        return bool(text) and text != self._its().sys_auto.get(section, "")

    def _fill_section_system(self, section: str, name: str, src: str = "") -> None:
        var = getattr(self, _SECTION_SYS_VARS[section], None)
        if var is None:         # the Intelligence tab is switched off
            return
        self._its().sys_auto[section] = name
        var.set(name)
        self._show_system_source(section, src)

    def _show_system_source(self, section: str, src: str) -> None:
        lbl = getattr(self, {"capture": "_lbl_cap_sys_src",
                             "local": "_lbl_intel_sys_src"}[section], None)
        if lbl is not None:
            try:
                lbl.configure(text=src)
            except tk.TclError:
                pass

    def _sys_doubted(self, section: str) -> bool:
        """The field shows what the user typed before the paste or the capture,
        and the lookup for that has not ended."""
        before = self._its().sys_before.get(section, "")
        return bool(before) and self._section_system(section) == before

    def _sys_found(self, section: str, name: str, src: str) -> str:
        """The lookup ended. Its system stands, unless it found nothing or the
        user typed one since. Returns the text to show if a name he had typed
        before was replaced, else ""."""
        doubted = self._sys_doubted(section)
        before = self._its().sys_before.pop(section, "")
        if not name or (self._section_system(section) and not doubted):
            return ""
        self._fill_section_system(section, name, src)
        before = self._canonicalize_system_name(before) if doubted else ""
        if before.casefold() in ("", name.casefold()):
            return ""
        self._its().sys_changed[section] = time.monotonic()
        return f"The System is now {name}, not {before}, which you typed."

    def _sys_just_changed(self, section: str) -> bool:
        """Too soon after that text for a click on Send to mean the new system."""
        at = self._its().sys_changed.get(section)
        return at is not None and time.monotonic() - at < 1.0

    def _is_known_system(self, name: str) -> bool:
        _names, canon = self._pilot_system_names()
        return (not canon or name.casefold() in canon
                or name.casefold() in self._its().log_systems
                or bool(_WORMHOLE_SYSTEM_RE.fullmatch(name)))

    def _system_to_send(self, section: str, old: str = "") -> str | None:
        """The section's system in EVE's spelling ("" = none given). None: an
        unknown name, or an ``old`` capture (the text saying so): it goes out
        only when Send is pressed again."""
        name = self._canonicalize_system_name(self._section_system(section))
        warned = self._its().sys_warned
        unknown = bool(name) and not self._is_known_system(name)
        doubt = (name if unknown else "", bool(old))
        if doubt == ("", False):
            warned.pop(section, None)
            return name
        if warned.get(section) == doubt:
            return name
        warned[section] = doubt
        texts = ([f"Unknown system '{name}'"] if unknown else []) + ([old] if old else [])
        self._set_section_status(
            section, f"{'. '.join(texts)}. Press Send again to send it anyway.",
            FG_ORANGE)
        return None

    def _find_system_async(self, found, prefer: str = "") -> None:
        """Read the current system from EVE's Local logs on a worker (they can
        be large), then ``found(name, source)`` on the Tk thread. ``prefer``:
        the pilot to ask first, else the one whose client had the focus last."""
        logs_p = str(self.config.get("eve_logs_path", "") or "")
        pilots = list(self._configured_pilots())
        first = prefer or str(getattr(self, "_preview_last_key", "") or "")
        first = next((n for n in pilots if n.casefold() == first.casefold()), first)

        def _work() -> None:
            name = src = ""
            try:
                name, src = intel_report_builder.detect_best_system(
                    logs_p, pilots, _detect_pilot_system, last_focused_char=first
                )
            except Exception as exc:
                log.warning("[pilot] system lookup failed: %s", type(exc).__name__)
            self._post_ui(_done, name, src)

        def _done(name: str, src: str) -> None:
            if name:
                self._its().log_systems.add(name.casefold())
            found(name, src)

        threading.Thread(target=_work, daemon=True, name="pilot-find-system").start()

    # 1. From a capture

    def _on_cap_sys_edited(self) -> None:
        if self._sys_is_typed("capture"):
            self._show_system_source("capture", "")

    def _cap_wire_episode(self, ep: ie.Episode) -> ie.Episode:
        """``ep`` as it is sent: without the blues, unless they are included."""
        if self.config.get("overview_scan", {}).get("episodes_include_friendly", False):
            return ep
        return ie.Episode(
            id=ep.id,
            created=ep.created,
            source=ep.source,
            captures=ep.captures,
            pilots=list(ep.non_friendly()),
            unnamed=list(ep.unnamed),
            status=ep.status,
            note=ep.note,
        )

    def _cap_payload(self, ep: ie.Episode, system: str = "") -> dict[str, Any]:
        """The capture as it goes out now.

        Its id also stands for its pilots and unnamed ships: the FC's tool
        knows a capture by its id and only corrects the system of one it has,
        so a changed list has to be a new capture there."""
        payload = hub_protocol.serialize_episode(
            FCToolPilotGUI._cap_wire_episode(self, ep), system=system)
        seen = json.dumps([sorted([p["name"], p["ship"]] for p in payload["pilots"]),
                           sorted(payload["unnamed"])])
        payload["id"] = f"{payload['id'][:55]}-{zlib.crc32(seen.encode()):08x}"
        old = FCToolPilotGUI._cap_age_text(ep)
        if old:         # the hub drops older ones: it goes as new, saying so
            payload["note"] = ", ".join(x for x in (old, payload["note"]) if x)[:500]
        else:
            payload["age_s"] = round(max(0.0, time.time() - ep.created), 1)
        return payload

    def _cap_wire_id(self, ep: ie.Episode) -> str:
        return self._cap_payload(ep)["id"]

    @staticmethod
    def _cap_age_text(ep: ie.Episode) -> str:
        """"Captured 12:07 EVE time, 2 h ago" for one older than the hub takes,
        else "". The FC may live in another time zone."""
        age = time.time() - ep.created
        if age <= hub_protocol.MAX_SCOUT_AGE_S:
            return ""
        ago = (f"{int(age // 86400)} d" if age >= 172_800 else
               f"{int(age // 3600)} h" if age >= 7_200 else f"{int(age // 60)} min")
        when = datetime.fromtimestamp(ep.created, tz=timezone.utc)
        return f"Captured {when:%H:%M} EVE time, {ago} ago"

    def _cap_describe(self, ep: ie.Episode, fresh: bool) -> tuple[str, str, bool]:
        """``(summary, colour, can it be sent)``."""
        images = _plural(ep.captures, "image")
        if ep.status == "processing":
            return f"Reading {images}…", FG_YELLOW, False
        if ep.status != "ready":
            return ("That capture could not be read"
                    + (f" ({ep.note})" if ep.note else "") + ". Nothing to send.",
                    FG_ORANGE, False)
        wire = self._cap_wire_episode(ep)
        blues = len(ep.pilots) - len(wire.pilots)
        if not wire.pilots and not wire.unnamed:
            return (f"Only blues in this capture ({blues} left out). Nothing to send."
                    if blues else "No pilots read. Nothing to send.", FG_ORANGE, False)
        cap = hub_protocol.MAX_LIST_ITEMS
        pilots = (f"the first {cap} of {len(wire.pilots)} pilots" if len(wire.pilots) > cap
                  else _plural(len(wire.pilots), "pilot"))
        bits = [self._cap_age_text(ep)
                or (f"Ready to send: {images}" if fresh else f"Past capture {ep.stamp()}"),
                pilots]
        if wire.unnamed:
            bits.append(f"{_plural(min(cap, len(wire.unnamed)), 'ship')} without a readable name")
        if blues:
            bits.append(f"+{_plural(blues, 'blue')} left out")
        return ", ".join(bits), FG_GREEN, True

    def _cap_refresh_summary(self) -> None:
        its = self._its()
        store = getattr(self, "_intelflow_store", None)
        ep = store.get(its.cap_ready) if store is not None and its.cap_ready else None
        text, color = "", FG_DIM
        if ep is None:
            if its.cap_ready:           # it was deleted: its system goes with it
                self._fill_section_system("capture", "")
            its.cap_ready = ""
        else:
            text, color, _ok = self._cap_describe(ep, ep.id == its.cap_fresh)
        lbl = getattr(self, "_lbl_cap_summary", None)
        if lbl is not None:
            try:
                lbl.configure(text=text, fg=color)
            except tk.TclError:
                pass

    def _cap_show(self, ep_id: str, *, fresh: bool) -> None:
        """Make this the capture the summary names and Send sends."""
        its = self._its()
        was = its.cap_ready
        if was != ep_id:
            typed = self._section_system("capture") if self._sys_is_typed("capture") else ""
            if was:     # (a name typed for that one is not for this one)
                its.cap_systems[was] = self._section_system("capture")
                (its.cap_typed.add if typed else its.cap_typed.discard)(was)
                typed = ""
            its.sys_before["capture"] = typed
            said = ""
            if not typed:
                self._fill_section_system("capture", its.cap_systems.get(ep_id, ""))
            else:                       # typed for no capture yet: for this one
                said = self._sys_found("capture", its.cap_systems.get(ep_id, ""), "")
            if ep_id in its.cap_typed:
                its.sys_auto["capture"] = ""
            its.cap_ready = ep_id
            its.sys_warned.pop("capture", None)
            self._set_section_status("capture", said, FG_ORANGE)
        if fresh:
            its.cap_fresh = ep_id
        self._cap_refresh_summary()

    def _cap_new(self, ep_id: str, source: str = "") -> None:
        """A new capture, or a new scan of the Advanced Capture list: show it
        and look up its system."""
        its = self._its()
        ep = self._intelflow_store.get(ep_id)
        foreign = ep is not None and ep.source == _NOT_LIVE_SOURCE
        before = "" if its.cap_ready else self._section_system("capture")
        self._cap_show(ep_id, fresh=True)
        if not self._sys_is_typed("capture"):
            its.cap_systems.pop(ep_id, None)
            self._fill_section_system("capture", "")
        elif before and not foreign:
            its.sys_before["capture"] = before
        if foreign:
            its.cap_looking.pop(ep_id, None)
            return                      # nobody can tell where that was
        look = its.cap_looking[ep_id] = object()
        who = next((n for n in self._configured_pilots()
                    if source.casefold().startswith(f"{n.casefold()} in ")), "")
        self._find_system_async(
            lambda name, src: self._cap_system_found(ep_id, look, name, src), who)

    def _cap_system_found(self, ep_id: str, look: object, name: str, src: str) -> None:
        its = self._its()
        if its.cap_looking.get(ep_id) is not look:
            return                      # a later scan's lookup is running
        del its.cap_looking[ep_id]
        if name and not its.cap_systems.get(ep_id):
            its.cap_systems[ep_id] = name
        said = self._sys_found("capture", name, src) if ep_id == its.cap_ready else ""
        if said and its.cap_wait == ep_id:      # not under a name he did not see
            self._cap_unhold()
            ep = self._intelflow_store.get(ep_id)
            if ep is not None:
                self._cap_mark(ep, "not sent")
            said += " Press Send to send it."
        if said:
            self._set_section_status("capture", said, FG_ORANGE)
        if its.cap_wait == ep_id:
            self._cap_send_waiting()

    def _cap_on_pick(self, event=None) -> None:
        """The user clicked a capture in the list (or moved to it)."""
        tree = self._intelflow_tree
        ep_id = self._intelflow_selected_episode_id() or ""
        if event is not None and str(getattr(event, "type", "")) == str(tk.EventType.ButtonRelease):
            row = tree.identify_row(event.y)
            if not row or row not in tree.selection():
                return
        its = self._its()
        if ep_id and ep_id != its.cap_ready and self._intelflow_store.get(ep_id) is not None:
            self._cap_show(ep_id, fresh=ep_id == its.cap_fresh)

    def _send_capture(self) -> None:
        """The section's Send button: the capture the summary names, no other."""
        its = self._its()
        if self._sys_just_changed("capture"):
            return
        self._cap_refresh_summary()
        ep = self._intelflow_store.get(its.cap_ready) if its.cap_ready else None
        if ep is None:
            sent_at = its.cap_sent_at
            if (sent_at is not None and time.monotonic() - sent_at < _DOUBLE_CLICK_S
                    and not self._section_system("capture")):
                return                  # a second click on what just went out
            self._set_section_status(
                "capture", "Nothing to send yet. Press Quick Capture, or pick one under "
                           "Past captures." if sent_at is None else
                           "Nothing new to send. To correct the last capture, pick it under "
                           "Past captures.", FG_ORANGE)
        elif ep.status == "processing":
            self._set_section_status(
                "capture", "Still reading the images. Wait a moment.", FG_ORANGE)
        elif not self._cap_describe(ep, True)[2]:
            self._set_section_status("capture", "Nothing to send in this capture.", FG_ORANGE)
        else:
            self._cap_send(ep)

    def _cap_auto_send(self, ep: ie.Episode) -> None:
        if (not self.config.get("hub", {}).get("auto_send_episodes", False)
                or not self._cap_describe(ep, True)[2]):
            return
        if ep.source == _NOT_LIVE_SOURCE:
            self._set_section_status(
                "capture", "Not sent by itself: the list holds a screenshot or a table. "
                           "Fill in its System, then press Send.", FG_ORANGE)
            self._cap_mark(ep, "not sent")
            return
        # Not a click: an unknown name is told every time, never sent.
        self._its().sys_warned.pop("capture", None)
        self._cap_send(ep)

    def _cap_retry_auto(self) -> None:
        """Auto-send had no link: send those captures once the link is back."""
        its = self._its()
        slot = FCToolPilotGUI._primary_scout_slot(self)
        bcn = slot.beacon if slot is not None else self.beacon
        linked = self._beacon_snapshot(bcn).get("state") == "linked"
        auto = self.config.get("hub", {}).get("auto_send_episodes", False)
        given_up = []
        pending, its.cap_retry = its.cap_retry, {}
        for ep_id, since in pending.items():
            ep = self._intelflow_store.get(ep_id)
            late = time.monotonic() - since > _AUTO_RETRY_S
            if ep is None or late or not auto:
                if ep is not None:
                    why = "there was no link to a Hub room." if late else "auto-send is off."
                    given_up.append(self._cap_lost(ep, why))
            elif not linked:
                its.cap_retry[ep_id] = since
            else:
                its.sys_warned.pop("capture", None)     # not a click: see _cap_auto_send
                self._cap_send(ep, waited=True)
                if ep_id in its.cap_retry:              # still not taken
                    its.cap_retry[ep_id] = since
        if given_up:
            self._set_section_status("capture", " ".join(given_up), FG_ORANGE)

    def _cap_send(self, ep: ie.Episode, *, waited: bool = False) -> None:
        its = self._its()
        shown = ep.id == its.cap_ready
        if (not waited and ep.id in its.cap_looking
                and not (shown and self._section_system("capture")
                         and not self._sys_doubted("capture"))):
            # The system is still being looked up: hold the send for 1 s at most.
            if its.cap_wait != ep.id:
                self._cap_send_waiting()        # an earlier one still held back
            its.cap_wait = ep.id
            if shown:
                self._set_section_status("capture", "Sending…")
            if its.cap_wait_after is None:
                its.cap_wait_after = self.root.after(1000, self._cap_send_waiting)
            return
        if shown:
            system = self._system_to_send("capture", self._cap_age_text(ep))
            if system is None:
                if ep.id not in its.cap_sent:       # (else a copy of it went or goes out)
                    self._cap_mark(ep, "not sent")
                return
        else:       # another one is on the screen meanwhile
            system = self._canonicalize_system_name(its.cap_systems.get(ep.id, ""))
            if system and not self._is_known_system(system):
                self._set_section_status(
                    "capture", self._cap_lost(ep, f"unknown system '{system}'."), FG_ORANGE)
                return
        self._send_episode_to_fc(ep, system)

    def _cap_send_waiting(self) -> None:
        ep_id = self._cap_unhold()
        ep = self._intelflow_store.get(ep_id) if ep_id else None
        if ep is not None:
            self._cap_send(ep, waited=True)

    def _cap_unhold(self) -> str:
        """End the hold of :meth:`_cap_send`. Returns the capture held."""
        its = self._its()
        after_id, its.cap_wait_after = its.cap_wait_after, None
        if after_id is not None:
            try:
                self.root.after_cancel(after_id)
            except Exception:
                pass
        ep_id, its.cap_wait = its.cap_wait, ""
        return ep_id

    def _send_episode_to_fc(self, ep: ie.Episode, system: str = "") -> None:
        """Queue a capture as it is shown; an older copy still waiting is
        replaced. See :meth:`_cap_payload` for sending one again."""
        its = FCToolPilotGUI._its(self)
        payload = FCToolPilotGUI._cap_payload(self, ep, system)
        key = ("episode", payload["id"], payload["system"])
        slot = FCToolPilotGUI._primary_scout_slot(self)
        col = slot.collector if slot is not None else self.collector
        bcn = slot.beacon if slot is not None else self.beacon
        its.cap_retry.pop(ep.id, None)
        FCToolPilotGUI._set_section_status(self, "capture", "")
        old = next((i for i in its.tracked if i["ep"].id == ep.id), None)
        if old is None or not FCToolPilotGUI._scout_on_its_way(old, key, slot):
            if old is not None:
                its.tracked.remove(old)
            if not col.queue_scout_episode(payload):
                its.cap_sent.discard(ep.id)
                text = FCToolPilotGUI._why_not_queued(
                    getattr(col, "is_scout_episode_full", None))
                if (text == "Not linked to a Hub room"
                        and self.config.get("hub", {}).get("auto_send_episodes", False)):
                    its.cap_retry[ep.id] = time.monotonic()
                    n = len(its.cap_retry)
                    text += (". It goes out by itself if the link is back soon." if n == 1 else
                             f". {n} captures go out by themselves if the link is back soon.")
                FCToolPilotGUI._set_section_status(self, "capture", text, FG_ORANGE)
                FCToolPilotGUI._cap_mark(self, ep, "" if ep.id in its.cap_retry else "not sent")
                return
            its.cap_sent.add(ep.id)
            FCToolPilotGUI._cap_mark(self, ep, "")
            its.adv_sent = its.adv_sent or ep.id == its.adv_ep
            its.cap_systems[ep.id] = payload["system"]
            its.tracked.append(FCToolPilotGUI._scout_item(self, key, slot, ep=ep))
            bcn.trigger_flush()
        FCToolPilotGUI._refresh_scout_send_status(self, slot=slot)

    @staticmethod
    def _why_not_queued(is_full) -> str:
        if callable(is_full) and is_full():
            return "Not sent: too many are waiting already. Try again once some have gone."
        return "Not linked to a Hub room"

    def _cap_sent(self, item: dict[str, Any]) -> None:
        """The hub has this capture: its summary goes, unless the user changed
        it or the system meanwhile and still has to send that."""
        its = self._its()
        ep, key = item["ep"], item["key"]
        no_system = "" if key[2] else " without a system"
        if ep.id != its.cap_ready:
            if ep.id == its.cap_fresh:
                its.cap_fresh = ""
            unsent = its.cap_ready and its.cap_ready not in its.cap_sent
            its.said = (f"Sent the {self._cap_other(ep)}{no_system}."
                        + (" This one is not sent yet." if unsent else ""))
            # (as "said", so that a waiting capture's text may replace it)
            self._set_section_status("capture", its.said, FG_ORANGE if unsent else FG_GREEN)
            return
        system = self._canonicalize_system_name(self._section_system("capture"))
        same_list = self._cap_wire_id(ep) == key[1]
        if same_list and system in ("", key[2]):
            its.cap_ready = ""
            its.cap_sent_at = time.monotonic()
            if ep.id == its.cap_fresh:
                its.cap_fresh = ""
            self._fill_section_system("capture", "")
            self._set_section_status("capture", f"Sent{no_system}", FG_GREEN)
            if its.tracked:     # so that the text of one still waiting replaces it
                its.said = f"Sent{no_system}"
        else:
            its.cap_sent.discard(ep.id)
            self._set_section_status(
                "capture",
                f"Sent{no_system or f' with {key[2]}'}. Press Send again to change it to "
                f"{system}." if same_list else
                "Sent, but not your later changes. Press Send for those.", FG_ORANGE)
        self._cap_refresh_summary()

    # 2. Manual Intel

    def _send_quick_intel(self) -> None:
        summary = self._scout_msg_var.get().strip()
        if not summary:
            if not self._just_sent("manual"):
                self._set_section_status(
                    "manual", "Type what you see first. A system alone is not enough."
                    if self._section_system("manual") else "Type what you see first.", FG_ORANGE)
            return
        why = _too_long("text", summary, hub_protocol.MAX_TEXT_LEN)
        if why:
            self._set_section_status("manual", why, FG_ORANGE)
            return
        system = self._system_to_send("manual")
        if system is None:
            return
        why = self._send_line(_SentLine(
            "manual", "chat", f'"{textwrap.shorten(summary, 60, placeholder="…")}"',
            summary, system))
        self._set_section_status("manual", why, FG_ORANGE)
        if not why:
            self._scout_msg_var.set("")

    # 3. Send Local/Dscan: structured reports, one per kind (Step 4)

    def _refresh_intel_draft_ui(self) -> None:
        container = getattr(self, "_intel_draft_rows", None)
        if container is None or not container.winfo_exists():   # the tab is switched off
            return
        for child in list(container.winfo_children()):
            try:
                child.destroy()
            except tk.TclError:
                pass
        draft = getattr(self, "_intel_draft", None)
        if draft is None:
            return

        def _add_row(label: str, detail: str, kind: str) -> None:
            row = tk.Frame(container, bg=BG_PANEL)
            row.pack(fill=tk.X, pady=1)
            tk.Label(row, text=label, font=("Consolas", 9, "bold"),
                     fg=FG_ACCENT, bg=BG_PANEL, width=8, anchor="w").pack(side=tk.LEFT)
            tk.Button(
                row, text="x", font=("Consolas", 8, "bold"),
                bg=BG_ENTRY, fg=FG_DIM, relief=tk.RIDGE, bd=1, padx=4, pady=0,
                command=lambda _k=kind: self._ld_remove(_k),
            ).pack(side=tk.RIGHT)
            other = str(draft.dscan_detected_system or "").strip() if kind == "dscan" else ""
            if other and other.casefold() != self._section_system("local").casefold():
                tk.Button(
                    row, text=f"Looks like {other}. Use it", font=("Consolas", 8),
                    bg=BG_ENTRY, fg=FG_ACCENT, relief=tk.RIDGE, bd=1, padx=4, pady=0,
                    command=self._use_dscan_detected_system,
                ).pack(side=tk.RIGHT, padx=(6, 6))
            tk.Label(row, text=detail, font=("Consolas", 9),
                     fg=FG_TEXT, bg=BG_PANEL, anchor="w").pack(side=tk.LEFT, fill=tk.X, expand=True)

        if draft.local_names:
            _add_row("Local", _plural(len(draft.local_names), "name"), "local")
        if draft.dscan is not None:
            _add_row("D-scan", intel_report_builder.format_dscan_preview(draft.dscan), "dscan")
        if not draft.local_names and draft.dscan is None:
            tk.Label(
                container, text="Nothing attached yet.",
                font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL, anchor="w", justify=tk.LEFT,
            ).pack(fill=tk.X, pady=1)

        two = getattr(self, "_lbl_ld_two", None)
        if two is not None:
            if draft.local_names and draft.dscan is not None and not self._its().legacy:
                if not two.winfo_manager():
                    two.pack(fill=tk.X, padx=8, after=self._intel_ld_row)
            elif two.winfo_manager():
                two.pack_forget()

    def _use_dscan_detected_system(self) -> None:
        draft = getattr(self, "_intel_draft", None)
        if draft is None or not draft.dscan_detected_system:
            return
        self._fill_section_system("local", draft.dscan_detected_system, "from D-scan")
        draft.system = draft.dscan_detected_system
        draft.system_from = "dscan"
        self._refresh_intel_draft_ui()

    def _refresh_intel_send_box_visibility(self) -> None:
        """AM12/AN1: a plain text box instead of the attached rows and the note,
        only while connected to an old hub lacking intel_reports."""
        pbox = getattr(self, "_legacy_paste_box", None)
        if pbox is None:
            return
        slot = FCToolPilotGUI._primary_scout_slot(self)
        bcn = slot.beacon if slot is not None else getattr(self, "beacon", None)
        feats = getattr(bcn, "hub_features", frozenset()) or frozenset()
        show_legacy = bool(feats) and ("intel_reports" not in feats)
        try:
            if show_legacy == bool(pbox.winfo_manager()):
                return
            self._its().legacy = show_legacy
            if show_legacy:
                self._intel_draft_rows.pack_forget()
                self._intel_note_row.pack_forget()
                self._lbl_ld_two.pack_forget()
                pbox.pack(fill=tk.X, before=self._intel_ld_row)
            else:
                pbox.pack_forget()
                self._intel_draft_rows.pack(fill=tk.X, padx=8, pady=(0, 2),
                                            before=self._intel_ld_row)
                self._intel_note_row.pack(side=tk.LEFT, fill=tk.X, expand=True)
                self._refresh_intel_draft_ui()
        except tk.TclError:
            pass

    def _on_intel_paste_clipboard(self) -> None:
        try:
            text = self.root.clipboard_get()
        except Exception:
            text = ""
        if not self._its().legacy:
            self._ingest_intel_paste_text(text)
        elif text.strip():
            self._txt_paste.delete("1.0", tk.END)
            self._txt_paste.insert("1.0", text)
            self._set_section_status("local", "")
            self._ld_find_system()

    def _on_intel_sys_edited(self) -> None:
        if not self._sys_is_typed("local"):
            return
        self._show_system_source("local", "")
        draft = getattr(self, "_intel_draft", None)
        if draft is not None:
            draft.system_from = "typed"

    def _ld_find_system(self, before: str = "") -> None:
        """AM3/PILOT-4: a new report: look its system up, unless it is typed.
        ``before``: typed before there was anything to send."""
        its = self._its()
        its.legacy_looked = True
        its.sys_before["local"] = before
        if self._sys_is_typed("local") and not before:
            return
        was = ""
        if not before:
            was = self._section_system("local")
            self._fill_section_system("local", "")
        done = threading.Event()        # set on the Tk thread, once the field is filled
        self._intel_sys_detect_done = done

        def _found(name: str, src: str) -> None:
            if done is not self._intel_sys_detect_done:
                return                  # an older report's lookup
            done.set()
            said = ""
            if name and (not self._section_system("local") or self._sys_doubted("local")):
                said = self._sys_found("local", name, src)
                draft = self._intel_draft
                draft.system, draft.system_from = name, "log"
                self._refresh_intel_draft_ui()
                if was and was != name and draft.local_names and draft.dscan is not None:
                    said = (f"The system is now {name} for both, not {was}. Remove "
                            f"what is not from {name}.")
            its.sys_before["local"] = ""
            held = getattr(self, "_intel_send_when_sys_ready", False)
            if held and said and before:        # not under a name he did not see
                self._ld_unhold()
                said += " Press Send to send it."
                held = False
            if said:
                self._set_section_status("local", said, FG_ORANGE)
            if held:
                self._flush_pending_intel_send()

        self._find_system_async(_found)

    def _ingest_intel_paste_text(self, text: str) -> bool:
        _names, canon = self._pilot_system_names()
        catalog = None
        try:
            import type_catalog
            catalog = getattr(self, "_type_catalog", None) or type_catalog.TypeCatalog(esi=None)
            self._type_catalog = catalog
        except Exception:
            catalog = None
        parsed = intel_report_builder.split_clipboard_intel(
            text, catalog=catalog, kspace_canon=canon
        )
        if not parsed[0].ok:
            self._set_section_status("local", parsed[0].error, FG_ORANGE)
            return False
        draft = getattr(self, "_intel_draft", None)
        if draft is None:
            draft = intel_report_builder.IntelReportDraft()
            self._intel_draft = draft
        before = (self._section_system("local") if self._sys_is_typed("local")
                  and (not draft.has_content() or self._sys_doubted("local")) else "")
        said: dict[str, list[str]] = {"Added": [], "Replaced": []}
        for part in parsed:
            had = draft.local_names if part.kind == "local" else draft.dscan
            said["Replaced" if had else "Added"].append(_LD_NAMES[part.kind])
            draft.apply_paste(part)
        self._ld_find_system(before)    # a jump may lie between two pastes
        left_out = parsed[0].left_out
        self._set_section_status("local", ". ".join(
            f"{verb} {' and '.join(kinds)}" for verb, kinds in said.items() if kinds
        ) + (f". {_plural(left_out, 'other line')} left out" if left_out else ""))
        self._refresh_intel_draft_ui()
        return True

    def _send_local_dscan(self) -> None:
        """The section's Send button."""
        if self._sys_just_changed("local"):
            return
        if self._its().legacy:
            self._send_paste_intel()
        else:
            self._send_intel_report()

    def _hold_ld_send(self) -> None:
        """AY2: never block the Tk thread on the system lookup: its result, or
        1 s, resumes the send."""
        self._intel_send_when_sys_ready = True
        self._set_section_status("local", "Sending...", FG_ACCENT)
        if getattr(self, "_intel_sys_wait_after", None) is None and getattr(self, "root", None) is not None:
            self._intel_sys_wait_after = self.root.after(1000, self._flush_pending_intel_send)

    def _flush_pending_intel_send(self) -> None:
        """AY2: resume a deferred intel send once system search finishes (or 1s elapsed)."""
        if not getattr(self, "_intel_send_when_sys_ready", False):
            return
        self._ld_unhold()
        if self._its().legacy:
            self._send_paste_intel(_skip_sys_wait=True)
        else:
            self._send_intel_report(_skip_sys_wait=True)

    def _ld_unhold(self) -> None:
        self._intel_send_when_sys_ready = False
        after_id = getattr(self, "_intel_sys_wait_after", None)
        self._intel_sys_wait_after = None
        if after_id is not None and getattr(self, "root", None) is not None:
            try:
                self.root.after_cancel(after_id)
            except Exception:
                pass

    def _ld_lookup_running(self) -> bool:
        done = getattr(self, "_intel_sys_detect_done", None)
        return (isinstance(done, threading.Event) and not done.is_set()
                and (not self._section_system("local") or self._sys_doubted("local")))

    @staticmethod
    def _paste_summary(text: str) -> tuple[str, int, int]:
        """An old hub's text box as one line, and how much of it fits."""
        return format_paste_intel_summary(text, hub_protocol.MAX_TEXT_LEN)

    def _send_paste_intel(self, *, _skip_sys_wait: bool = False) -> None:
        """An old hub: the pasted text goes out as one line."""
        text = self._txt_paste.get("1.0", tk.END).strip()
        summary, sent_n, total_n = self._paste_summary(text)
        if not summary:
            if not self._just_sent("local"):
                self._set_section_status("local", "Paste a Local or D-scan first", FG_ORANGE)
            return
        if not _skip_sys_wait:
            if not self._its().legacy_looked:       # typed or Ctrl+V in the box
                self._ld_find_system()
            if self._ld_lookup_running():
                self._hold_ld_send()
                return
        system = self._system_to_send("local")
        if system is None:
            return
        size = f"the first {sent_n} of {total_n}" if sent_n < total_n else str(total_n)
        why = self._send_line(_SentLine(
            "local", "paste", f"Pasted text, {size} line{'' if total_n == 1 else 's'}",
            text, system, self._sys_is_typed("local")))
        self._set_section_status("local", why, FG_ORANGE)
        if not why:
            self._txt_paste.delete("1.0", tk.END)
            self._fill_section_system("local", "")
            self._its().legacy_looked = False

    def _ld_content(self, kind: str) -> Any:
        draft = getattr(self, "_intel_draft", None)
        if draft is None:
            return None
        return (list(draft.local_names) or None) if kind == "local" else draft.dscan

    def _ld_note(self) -> str:
        return str(self._intel_rep_note_var.get() or "").strip()

    def _ld_remove(self, kind: str) -> None:
        """The "x" of an attached row."""
        self._intel_draft.clear_part(kind)
        self._refresh_intel_draft_ui()

    def _send_intel_report(self, *, _skip_sys_wait: bool = False) -> None:
        """Move what is attached out of the form: Local and D-scan each as a
        report of its own, with the section's system and note. What could not
        be queued stays."""
        draft = getattr(self, "_intel_draft", None)
        if draft is None or not draft.has_content():
            if not self._just_sent("local"):
                hint = (". To change a waiting one, take it back."
                        if any(ln.section == "local" and ln.state == "waiting"
                               for ln in self._its().lines) else "")
                self._set_section_status("local", f"Paste a Local or D-scan first{hint}",
                                         FG_ORANGE)
            return
        if not _skip_sys_wait and self._ld_lookup_running():
            self._hold_ld_send()
            return
        why = _too_long("note", self._ld_note(), hub_protocol.MAX_INTEL_REPORT_NOTE_LEN)
        if why:
            self._set_section_status("local", why, FG_ORANGE)
            return
        system = self._system_to_send("local")
        if system is None:
            return
        if system != draft.system:
            draft.system = system
            draft.system_from = "typed" if system else ""
        draft.note = self._ld_note()
        why = ""
        for kind in _LD_NAMES:
            content = self._ld_content(kind)
            if content is None:
                continue
            size = (_plural(len(content), "name") if kind == "local" else
                    intel_report_builder.format_dscan_preview(content).split("  ")[0])
            line = _SentLine("local", kind, f"{_LD_NAMES[kind]}, {size}", draft.only(kind),
                             system, self._sys_is_typed("local"), draft.note)
            line.made = draft.made.get(kind, line.made)
            not_queued = self._send_line(line)
            why = not_queued or why
            if not not_queued:
                draft.clear_part(kind)
        self._set_section_status("local", why, FG_ORANGE)
        if not draft.has_content():         # AM3: the next paste looks up its own system
            draft.system = draft.system_from = draft.note = ""
            self._intel_rep_note_var.set("")
            self._fill_section_system("local", "")
        self._refresh_intel_draft_ui()

    def _set_my_fit_status(self, text: str, color: str = FG_DIM) -> None:
        lbl = getattr(self, "_lbl_my_fit_status", None)
        if lbl is None:
            return
        try:
            lbl.configure(text=text, fg=color)
            if text:
                if callable(getattr(lbl, "winfo_manager", None)) and not lbl.winfo_manager():
                    lw = getattr(self, "_chars_list_wrap", None)
                    if lw is not None and lw.winfo_exists():
                        lbl.pack(fill=tk.X, padx=8, pady=(0, 4), before=lw)
                    else:
                        lbl.pack(fill=tk.X, padx=8, pady=(0, 4))
            else:
                if callable(getattr(lbl, "winfo_manager", None)) and lbl.winfo_manager():
                    lbl.pack_forget()
        except tk.TclError:
            pass

    def _on_fit_check_toggle(self) -> None:
        enabled = bool(self._fit_check_enabled_var.get())
        self.config.setdefault("char_checks", {})["fit_check_enabled"] = enabled
        self._save_config()
        cc = getattr(self, "_char_checks", None)
        if cc is not None:
            cc.set_fit_check_enabled(enabled)
        if not enabled:
            slots = getattr(self, "_pilot_slots", None)
            if isinstance(slots, dict):
                for slot in slots.values():
                    slot.fit_check_needs_resend = False
                    try:
                        slot.collector.set_fit_check(None)
                    except Exception:
                        pass
            self._set_my_fit_status("")

    def _on_doctrine_version_changed(self, pilot_key: str, ver: int) -> None:
        cc = getattr(self, "_char_checks", None)
        slots = getattr(self, "_pilot_slots", None)
        slot = slots.get(pilot_key) if isinstance(slots, dict) else None
        if ver == 0:
            if slot is not None:
                slot.fit_check_needs_resend = False
            if cc is not None:
                cc.set_doctrine_fits(None, pilot_key=pilot_key)
            self._post_ui(self._set_my_fit_status, "")
            return
        if slot is None:
            return
        bcn = slot.beacon

        def _fetch() -> None:
            data = bcn.fetch_doctrine_fits()
            if isinstance(data, dict):
                cc_now = getattr(self, "_char_checks", None)
                if cc_now is not None:
                    cc_now.set_doctrine_fits(data, pilot_key=pilot_key)

        threading.Thread(target=_fetch, daemon=True, name="pilot-doc-fits").start()

    def _on_pilot_fit_check(self, pilot_key: str, result: dict[str, Any]) -> None:
        # AP3: Strict privacy gate — if pilot_key has NO tracked slot, send NOTHING!
        # Never fall back to self.collector (which belongs to the first tracked pilot).
        slots = getattr(self, "_pilot_slots", None)
        pk_cf = str(pilot_key or "").strip().casefold()
        slot = slots.get(pk_cf) if isinstance(slots, dict) else None
        if slot is None:
            return
        queued = slot.collector.set_fit_check(result)
        slot.fit_check_needs_resend = not queued
        if queued:
            slot.beacon.trigger_flush()
        import fit_compliance
        txt = fit_compliance.format_pilot_self_status(result)
        disp_name = str(getattr(slot, "name", "") or pilot_key)
        full_txt = f"{disp_name} — {txt}" if txt else ""
        st = str(result.get("status") or "")
        color = FG_GREEN if st == "match" else (FG_ORANGE if st == "no_match" else FG_DIM)
        self._set_my_fit_status(full_txt, color)

    def _on_intel_acks_received(self, _pilot_key: str, acks: list[dict[str, str]]) -> None:
        its = self._its()
        for ack in acks or ():
            rid = str(ack.get("report_id") or "")
            st = str(ack.get("status") or "")
            line = next((ln for ln in its.lines
                         if rid and ln.rid == rid and ln.kind in _LD_NAMES), None)
            if line is None:
                continue
            if st in ("hub", "fc"):
                if line.answer != "fc":
                    line.answer = st
                if line.state == "failed" and line.parts == 1:
                    line.state = "waiting"          # AN3: a late answer
                elif line.state == "sent":
                    line.at = time.monotonic()      # leave it time to be read
            elif st == "rate_limited" and line.state == "waiting":
                # The rest of a long Local would arrive as a fragment.
                line.item["beacon"].withdraw_scout(line.item["key"])
                line.answer = "refused"
                self._line_failed(line, "the Hub takes only a few reports at a time. "
                                        "Press Send again.")
        self._follow_lines()

    # -- monitors & event handlers ------------------------------------------

    def _resolve_gamelogs_path(self) -> tuple[str, str]:
        logs_path = str(self.config.get("eve_logs_path", "") or "")
        gamelogs_path = str(self.config.get("gamelogs_path", "") or "")
        if not gamelogs_path and logs_path:
            try:
                gamelogs_path = eve_paths.gamelogs_dir_for(logs_path) or ""
            except Exception:
                gamelogs_path = ""
        return gamelogs_path, logs_path

    def _stop_gamelog_async(self, mon: Any) -> None:
        if mon is None:
            return
        stopping = getattr(self, "_stopping_threads", None)
        if stopping is None:
            stopping = []
            self._stopping_threads = stopping
        stopping[:] = [t for t in stopping if t.is_alive()]

        def _worker(target=mon) -> None:
            try:
                target.stop()
            except Exception:
                log.debug("[pilot] async gamelog stop failed", exc_info=True)

        t = threading.Thread(target=_worker, daemon=True, name="pilot-gamelog-stop")
        stopping.append(t)
        t.start()

    def _sync_gamelog_monitor(self) -> None:
        """Own the single shared GamelogMonitor for previews and tracked hub telemetry.

        When previews are ON, tails ALL live characters on this PC (scope=None) so
        damage flash & EWAR icons work for every client even with zero tracked pilots.
        When previews are OFF, narrows strictly to tracked_characters (and stops the
        monitor completely when no pilots are tracked).
        """
        wants_preview = bool(getattr(self, "_preview_wants_gamelog", False))
        tracked_names = self._configured_pilots() if getattr(self, "_monitors_started", False) else []
        gamelogs_path, logs_path = self._resolve_gamelogs_path()

        if (not tracked_names and not wants_preview) or not gamelogs_path or not os.path.isdir(gamelogs_path):
            old = self.gamelog_monitor
            self.gamelog_monitor = None
            self._preview_gamelog = None
            self._gamelog_dir_active = ""
            self._gamelog_scope_last = _GAMELOG_SCOPE_UNSET
            if old is not None:
                self._stop_gamelog_async(old)
            return

        desired_scope: list[str] | None = None if wants_preview else list(tracked_names)
        scope_key = None if desired_scope is None else frozenset(n.casefold() for n in desired_scope)

        cur_mon = self.gamelog_monitor
        if cur_mon is not None and getattr(self, "_gamelog_dir_active", "") != gamelogs_path:
            self.gamelog_monitor = None
            self._preview_gamelog = None
            self._gamelog_dir_active = ""
            self._gamelog_scope_last = _GAMELOG_SCOPE_UNSET
            self._stop_gamelog_async(cur_mon)
            cur_mon = None

        if cur_mon is None:
            factory = getattr(self, "_preview_gamelog_factory", gamelog_monitor.GamelogMonitor)
            mon = factory(
                on_event=lambda ev: self._dispatch_gamelog_event(ev, "observe_damage_in"),
                logs_dir=gamelogs_path,
                state_path=os.path.join(app_path.app_dir(), "pilot_gamelog_state.json"),
                on_decloak=lambda ev: self._dispatch_gamelog_event(ev, "observe_decloak"),
                on_cyno_active=lambda ev, _lp=logs_path: self._dispatch_gamelog_event(ev, "observe_cyno_active", _lp),
                on_ewar=lambda ev: self._dispatch_gamelog_event(ev, "observe_ewar_in"),
                on_damage_out=lambda ev: self._dispatch_gamelog_event(ev, "observe_damage_out"),
                on_miss=lambda ev: self._dispatch_gamelog_event(ev, "observe_miss"),
                on_ewar_out=lambda ev: self._dispatch_gamelog_event(ev, "observe_ewar_out"),
                live_only_all=True,
            )
            mon.set_tracked_characters(desired_scope)
            mon.start()
            self.gamelog_monitor = mon
            self._preview_gamelog = mon
            self._gamelog_dir_active = gamelogs_path
            self._gamelog_scope_last = scope_key
        else:
            if scope_key != getattr(self, "_gamelog_scope_last", _GAMELOG_SCOPE_UNSET):
                cur_mon.set_tracked_characters(desired_scope)
                self._gamelog_scope_last = scope_key
            self._preview_gamelog = cur_mon

    def _dispatch_gamelog_event(self, ev: Any, method_name: str, logs_path: str = "") -> None:
        # 1. Local-only preview alerts (damage flash, EWAR icons, decloak) run for
        #    ALL EVE clients on this PC when previews are ON, never touching any
        #    TelemetryCollector, beacon, or hub payload.
        if getattr(self, "_preview_wants_gamelog", False):
            if method_name == "observe_damage_in":
                self._post_ui(self._preview_on_damage, ev)
            elif method_name == "observe_ewar_in":
                self._post_ui(self._preview_on_ewar, ev)
            elif method_name == "observe_decloak":
                self._post_ui(self._preview_on_decloak, ev)

        # 2. Strict privacy gate: ONLY explicitly tracked pilots may reach hub
        #    telemetry collectors or ozone cyno-lit notices.
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None:
            slot = self._slot_for_event(ev)
            if slot is None:
                return
            col = slot.collector
            pilot_name = slot.name
        else:
            tracked = str(self.config.get("tracked_character", "") or "").strip()
            ev_name = str(getattr(ev, "character_name", "") or "").strip()
            if not tracked or not ev_name or ev_name.casefold() != tracked.casefold():
                return
            col = self.collector
            pilot_name = tracked

        if method_name == "observe_cyno_active":
            cc = getattr(self, "_char_checks", None)
            if cc is not None:
                cc.observe_cyno_active(ev)
            if col.observe_cyno_active(ev, _detect_pilot_system(logs_path, pilot_name)):
                if slots is not None:
                    self._post_ui(self._mark_cyno_up_from_gamelog, slot.key)
                else:
                    self._post_ui(self._mark_cyno_up_single_from_gamelog)
        elif method_name == "observe_decloak":
            col.observe_decloak(ev, "")
        else:
            getattr(col, method_name)(ev)

    def _start_gamelog_monitor(self, gamelogs_path: str, logs_path: str, tracked_names: list[str]) -> None:
        if not tracked_names and not getattr(self, "_preview_wants_gamelog", False):
            log.info("[pilot] tracked_characters is blank; gamelog monitor not started")
            return
        self._sync_gamelog_monitor()

    def _start_chat_monitor(self, logs_path: str, channel: str) -> None:
        if not logs_path or not os.path.isdir(logs_path):
            return
        tracked_names = self._configured_pilots()
        cm = chat_monitor.ChatMonitor(
            logs_path=logs_path,
            poll_interval=float(self.config.get("poll_interval_seconds", 1.0) or 1.0),
            channel_filter=channel,
            listener_filter=set(tracked_names),
            state_path=os.path.join(app_path.app_dir(), "pilot_chat_state.json"),
        )
        gen = getattr(self, "_monitor_gen", 0)
        cm.on_message(self._on_fleet_chat)
        cm.on_duplicate(self._on_fleet_chat_duplicate)
        cm.on_motd(lambda m, _g=gen: self._on_fleet_motd(m, gen=_g))
        self.chat_monitor = cm
        threading.Thread(
            target=self._startup_chat_backfill_all,
            args=(logs_path, channel, tracked_names, gen),
            daemon=True, name="pilot-chat-backfill",
        ).start()
        chat_stop = threading.Event()
        self._chat_stop = chat_stop
        self._chat_thread = threading.Thread(
            target=self._chat_loop, args=(chat_stop, cm, channel, None, gen),
            daemon=True, name="pilot-chat-poll",
        )
        self._chat_thread.start()

    def _start_monitors(self) -> None:
        _gamelogs_path, logs_path = self._resolve_gamelogs_path()
        tracked_names = self._configured_pilots()
        channel = str(self.config.get("xup", {}).get("channel_name", "Fleet") or "Fleet")

        # 1. Shared GamelogMonitor feeding previews (when ON) + per-pilot TelemetryCollectors
        #    (P4: NEVER start when both tracked_characters is blank and previews are OFF;
        #    P12: live_only_all=True).
        self._sync_gamelog_monitor()
        if not tracked_names:
            log.info("[pilot] tracked_characters is blank; chat monitor not started")
            return
        # 2. Shared Fleet ChatMonitor scoped to tracked_characters.
        self._start_chat_monitor(logs_path, channel)

    def _detect_logged_in_pilots(self) -> set[str] | None:
        """Return casefolded names of currently running EVE character windows.

        Returns ``None`` when this cannot be determined (e.g. Linux or Win32
        enumeration error), so callers skip the not-logged-in rule.
        """
        finder = getattr(self, "_logged_in_pilots_fn", None)
        if callable(finder):
            try:
                raw = finder()
            except Exception:
                return None
            if raw is None:
                return None
            return {str(n or "").strip().casefold() for n in raw if str(n or "").strip()}
        if sys.platform != "win32":
            return None
        try:
            clients = eve_client_tracker.find_clients()
        except Exception:
            return None
        return {
            c.char_name.strip().casefold()
            for c in clients
            if str(getattr(c, "char_name", "") or "").strip()
        }

    @staticmethod
    def _scan_newest_fleet_logs_for_pilots(
        logs_path: str,
        channel: str,
        tracked_names: list[str],
        *,
        max_age_s: float = 14.0 * 86400.0,
        max_opens: int = 400,
        local_stamps_out: dict[str, Any] | None = None,
    ) -> dict[str, tuple[str, str]]:
        """Single shared ``os.scandir`` pass matching newest ``Fleet*.txt`` per pilot (Y17)."""
        return member_link.scan_newest_fleet_logs(
            logs_path,
            channel=channel,
            wanted=tracked_names,
            max_age_s=max_age_s,
            max_opens=max_opens,
            local_stamps_out=local_stamps_out,
        )

    def _startup_chat_backfill_all(
        self,
        logs_path: str,
        channel: str,
        tracked_names: list[str],
        gen: int | None = None,
    ) -> None:
        if not getattr(self, "_running", True) or (
            gen is not None and gen != getattr(self, "_monitor_gen", gen)
        ):
            return
        local_index: dict[str, Any] = {}
        matched = self._scan_newest_fleet_logs_for_pilots(
            logs_path, channel, tracked_names, local_stamps_out=local_index
        )
        logged_in_pilots = self._detect_logged_in_pilots()
        for nm in tracked_names:
            if not getattr(self, "_running", True) or (
                gen is not None and gen != getattr(self, "_monitor_gen", gen)
            ):
                return
            key = str(nm or "").strip().casefold()
            hit = matched.get(key)
            fp, ch_id = hit if hit is not None else (None, None)
            self._startup_chat_backfill(
                logs_path,
                channel,
                nm,
                gen,
                prefetched_fp=fp,
                prefetched_ch_id=ch_id,
                use_prefetched=True,
                prefetched_peer_map=matched,
                prefetched_local_index=local_index,
                prefetched_logged_in=logged_in_pilots,
            )

    def _startup_chat_backfill(
        self,
        logs_path: str,
        channel: str,
        tracked: str | None,
        gen: int | None = None,
        *,
        prefetched_fp: str | None = None,
        prefetched_ch_id: str | None = None,
        use_prefetched: bool = False,
        prefetched_peer_map: dict[str, tuple[str, str]] | None = None,
        prefetched_local_index: dict[str, Any] | None = None,
        prefetched_logged_in: Any = _UNSET,
    ) -> None:
        def _stale() -> bool:
            return (
                not getattr(self, "_running", True)
                or (gen is not None and gen != getattr(self, "_monitor_gen", gen))
            )

        if _stale():
            return
        if not str(tracked or "").strip():
            return
        tracked_cf = str(tracked or "").strip().casefold()
        slots = getattr(self, "_pilot_slots", None)
        slot = slots.get(tracked_cf) if (slots and tracked) else None
        fp_is_old = False
        fleet_log_is_over = True
        fp: str | None = None
        fp_ch_id = ""
        motd_code = ""
        try:
            if use_prefetched:
                fp = prefetched_fp
            else:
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
                fp_is_old = _is_old_fleet_log(fp)
                local_index = prefetched_local_index
                if local_index is None and not use_prefetched:
                    local_index = member_link.scan_local_login_index(logs_path)
                has_later_login = member_link.has_later_local_login(fp, tracked, local_index)
                logged_in = (
                    FCToolPilotGUI._detect_logged_in_pilots(self)
                    if prefetched_logged_in is _UNSET
                    else prefetched_logged_in
                )
                not_logged_in = logged_in is not None and tracked_cf not in logged_in
                fleet_log_is_over = bool(fp_is_old or has_later_login or not_logged_in)
                if slot is not None:
                    slot.linked_fleet_file = fp
                    slot.fleet_log_is_old = bool(fleet_log_is_over)
                    if not fleet_log_is_over and slot.fleet_seen_mono is None:
                        slot.fleet_seen_mono = time.monotonic()
                else:
                    self._linked_fleet_file = fp
                fp_ch_id = (
                    str(prefetched_ch_id or "").strip()
                    if use_prefetched and prefetched_ch_id
                    else _read_fleet_channel_id_header(fp)
                )
                if fp_ch_id.lower().startswith("fleet_") and slot is not None and not slot.current_fleet_channel_id:
                    slot.current_fleet_channel_id = fp_ch_id
                motd = chat_monitor.read_latest_motd(fp)
                if motd is None and fp_ch_id.lower().startswith("fleet_"):
                    peer_motd = None
                    if prefetched_peer_map:
                        want_cf = fp_ch_id.casefold()
                        for _pk, (p_fp, p_cid) in prefetched_peer_map.items():
                            if p_fp == fp or p_cid.casefold() != want_cf:
                                continue
                            peer_motd = chat_monitor.read_latest_motd(p_fp)
                            if peer_motd is not None:
                                break
                    if peer_motd is None:
                        peer_motd = _find_peer_fleet_motd(logs_path, fp_ch_id, exclude_file=fp)
                    if peer_motd is not None:
                        motd = _retag_motd_for_listener(peer_motd, tracked or "", fp_ch_id)
                if _stale():
                    return
                if motd is not None:
                    prefix = (
                        slot.motd_linker.prefix
                        if slot is not None
                        else getattr(getattr(self, "motd_linker", None), "prefix", hub_protocol.DEFAULT_MOTD_PREFIX)
                    )
                    motd_code = hub_protocol.extract_member_code(
                        str(getattr(motd, "text", "") or ""),
                        prefix=prefix,
                    )
                    closed_set = getattr(self, "_closed_motd_codes", None)
                    if motd_code and closed_set and motd_code in closed_set:
                        fleet_log_is_over = True
                        if slot is not None:
                            slot.fleet_log_is_old = True
                    ch_id = str(getattr(motd, "channel_id", "") or fp_ch_id or "").strip()
                    if slot is not None:
                        slot.current_fleet_channel_id = ch_id
                    else:
                        self._current_fleet_channel_id = ch_id
                    if _stale():
                        return
                    if gen is None:
                        self._on_fleet_motd(motd, filepath=fp, from_old_log=fp_is_old)
                    else:
                        self._on_fleet_motd(motd, filepath=fp, from_old_log=fp_is_old, gen=gen)
        except Exception:
            log.warning("[pilot] MOTD backfill failed", exc_info=True)
        if _stale():
            return
        try:
            if (
                fp
                and slot is not None
                and str(slot.current_fleet_channel_id or "").lower().startswith("fleet_")
                and not fleet_log_is_over
            ):
                self._sync_active_chat_channel(trigger_slot=slot, from_backfill=True)
            active_ch = str(getattr(self, "_active_chat_channel_id", "") or "").strip()
            active_ln = str(getattr(self, "_active_chat_listener", "") or "").strip().casefold()
            should_backfill_links = not fleet_log_is_over
            if should_backfill_links and active_ch:
                if motd_ch_id_seen := (
                    slot.current_fleet_channel_id if slot is not None else self._current_fleet_channel_id
                ):
                    if motd_ch_id_seen != active_ch:
                        should_backfill_links = False
                elif active_ln and tracked_cf and tracked_cf != active_ln:
                    should_backfill_links = False
            if should_backfill_links and fp:
                backfill_ch_id = str(
                    (slot.current_fleet_channel_id if slot is not None else self._current_fleet_channel_id)
                    or fp_ch_id
                    or ""
                ).strip()
                if backfill_ch_id.lower().startswith("fleet_") and not str(getattr(self, "_chat_data_channel_id", "") or "").strip():
                    self._chat_data_channel_id = backfill_ch_id
                if backfill_ch_id:
                    self._links_from_backfill_only_ch = backfill_ch_id
                    if motd_code:
                        self._links_from_backfill_only_code = motd_code
                if backfill_ch_id and hasattr(self._charge_tracker, "set_pinned_fleet"):
                    self._charge_tracker.set_pinned_fleet(backfill_ch_id)
                if use_prefetched:
                    try:
                        session_msgs = chat_monitor.read_full_session(fp)
                    except OSError:
                        log.warning("[pilot] links backfill skipped unreadable log %s", fp, exc_info=True)
                        return
                    for msg in session_msgs:
                        if _stale():
                            return
                        if isinstance(self._charge_tracker, links_ledger.LinksLedger):
                            self._charge_tracker.record(
                                msg.sender,
                                msg.message,
                                timestamp=getattr(msg, "timestamp", None),
                                channel_id=(getattr(msg, "channel_id", None) or backfill_ch_id or None),
                                live=False,
                                is_writer=False,
                            )
                        else:
                            self._charge_tracker.record(msg.sender, msg.message)
                else:
                    chat_monitor.backfill_current_session(
                        logs_path, channel, tracked,
                        lambda msg: None if _stale() else (
                            self._charge_tracker.record(
                                msg.sender,
                                msg.message,
                                timestamp=getattr(msg, "timestamp", None),
                                channel_id=(getattr(msg, "channel_id", None) or backfill_ch_id or None),
                                live=False,
                                is_writer=False,
                            )
                            if isinstance(self._charge_tracker, links_ledger.LinksLedger)
                            else self._charge_tracker.record(msg.sender, msg.message)
                        ),
                        exact_channel="Fleet",
                        channel_id_prefix="fleet_",
                        require_listener=bool(tracked),
                    )
                if _stale():
                    return
                if backfill_ch_id and hasattr(self._charge_tracker, "unhide"):
                    self._charge_tracker.unhide(backfill_ch_id)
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
        prev_by_slot: dict[str, tuple[str, int, float]] = {}
        while not stop.is_set():
            if gen is not None and gen != getattr(self, "_monitor_gen", gen):
                return
            try:
                cm.poll()
                if gen is not None and gen != getattr(self, "_monitor_gen", gen):
                    return
                slots = getattr(self, "_pilot_slots", None)
                if slots is not None and tracked is None:
                    refused_expired = FCToolPilotGUI._prune_expired_refused_codes(self)
                    for slot in list(slots.values()):
                        pinned = cm.pinned_session_file(channel, slot.name)
                        if pinned is None:
                            continue
                        fp, ch_id = pinned
                        cur_size = -1
                        if fp:
                            try:
                                cur_size = os.path.getsize(fp)
                            except OSError:
                                cur_size = -1
                        s_prev_fp, s_prev_size, s_last_probe = prev_by_slot.get(slot.key, (slot.linked_fleet_file, -1, 0.0))
                        if fp and fp != slot.linked_fleet_file:
                            old_fp = slot.linked_fleet_file
                            old_ch = str(slot.current_fleet_channel_id or "").strip()
                            slot.linked_fleet_file = fp
                            new_ch = str(ch_id or "").strip()
                            slot.current_fleet_channel_id = new_ch
                            fp_is_old = _is_old_fleet_log(fp)
                            slot.fleet_log_is_old = fp_is_old
                            slot.last_chat_mono = 0.0
                            if new_ch.lower().startswith("fleet_") and not fp_is_old:
                                self._maybe_clear_on_fleet_rollover(
                                    slot, old_ch, new_ch, is_old_log=fp_is_old
                                )
                                self._sync_active_chat_channel(trigger_slot=slot, from_backfill=False)
                            if not fp_is_old:
                                slot.fleet_seen_mono = time.monotonic()
                            slot.motd_state = "none"
                            prev_by_slot[slot.key] = (fp, cur_size, 0.0)
                            if ch_id and ch_id.startswith("fleet_"):
                                latest = chat_monitor.read_latest_motd(fp)
                                if latest is None:
                                    peer_motd = _find_peer_fleet_motd(cm.logs_path, ch_id, exclude_file=fp)
                                    if peer_motd is not None:
                                        latest = _retag_motd_for_listener(peer_motd, slot.name, ch_id)
                                if latest is not None:
                                    if gen is None:
                                        self._on_fleet_motd(latest, filepath=fp, from_old_log=fp_is_old)
                                    else:
                                        self._on_fleet_motd(latest, filepath=fp, from_old_log=fp_is_old, gen=gen)
                                elif old_fp and slot.motd_linker.source == "motd":
                                    log.info("[pilot] new Fleet session without code (%s); auto-unlinking", slot.name)
                                    slot.motd_linker.clear_auto()
                                    slot.beacon.unlink()
                                    self._post_ui(self._refresh_hub_status_ui)
                        elif fp and ch_id and ch_id.startswith("fleet_"):
                            if slot.fleet_seen_mono is None:
                                slot.fleet_seen_mono = time.monotonic()
                            if not slot.motd_linker.effective_code and slot.motd_state == "none":
                                now_m_peer = time.monotonic()
                                if (now_m_peer - s_last_probe) >= 5.0:
                                    s_last_probe = now_m_peer
                                    peer_motd = _find_peer_fleet_motd(cm.logs_path, ch_id, exclude_file=fp)
                                    if peer_motd is not None:
                                        tagged = _retag_motd_for_listener(peer_motd, slot.name, ch_id)
                                        peer_is_old = _is_old_fleet_log(fp)
                                        if gen is None:
                                            self._on_fleet_motd(tagged, filepath=fp, from_old_log=peer_is_old)
                                        else:
                                            self._on_fleet_motd(tagged, filepath=fp, from_old_log=peer_is_old, gen=gen)
                                    prev_by_slot[slot.key] = (fp, cur_size, s_last_probe)
                            if s_prev_fp != fp:
                                prev_by_slot[slot.key] = (fp, cur_size, 0.0)
                            elif s_prev_size >= 0 and cur_size > s_prev_size:
                                now_m = time.monotonic()
                                if not slot.motd_linker.effective_code and (now_m - s_last_probe) >= 15.0:
                                    s_last_probe = now_m
                                    latest = chat_monitor.read_latest_motd(fp)
                                    if latest is not None:
                                        if gen is None:
                                            self._on_fleet_motd(latest, filepath=fp)
                                        else:
                                            self._on_fleet_motd(latest, filepath=fp, gen=gen)
                                prev_by_slot[slot.key] = (fp, cur_size, s_last_probe)
                            elif s_prev_size < 0 and cur_size >= 0:
                                prev_by_slot[slot.key] = (fp, cur_size, s_last_probe)
                            if not slot.motd_linker.effective_code and refused_expired:
                                latest = chat_monitor.read_latest_motd(fp)
                                if latest is not None:
                                    refused_is_old = _is_old_fleet_log(fp)
                                    if gen is None:
                                        self._on_fleet_motd(latest, filepath=fp, from_old_log=refused_is_old)
                                    else:
                                        self._on_fleet_motd(latest, filepath=fp, from_old_log=refused_is_old, gen=gen)
                                prev_by_slot[slot.key] = (fp, cur_size, time.monotonic())
                    stop.wait(1.0)
                    continue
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
                        old_ch = str(self._current_fleet_channel_id or "").strip()
                        self._linked_fleet_file = fp
                        prev_fp = fp
                        prev_size = cur_size
                        last_motd_probe_at = 0.0
                        new_ch = str(ch_id or "").strip()
                        self._current_fleet_channel_id = new_ch
                        fp_is_old = _is_old_fleet_log(fp)
                        self._note_fleet_channel_transition(old_ch, new_ch, is_old_log=fp_is_old)
                        if ch_id and ch_id.startswith("fleet_"):
                            latest = chat_monitor.read_latest_motd(fp)
                            if latest is not None:
                                if gen is None:
                                    self._on_fleet_motd(latest, filepath=fp, from_old_log=fp_is_old)
                                else:
                                    self._on_fleet_motd(latest, filepath=fp, from_old_log=fp_is_old, gen=gen)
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
                                refused_is_old = _is_old_fleet_log(fp)
                                if gen is None:
                                    self._on_fleet_motd(latest, filepath=fp, from_old_log=refused_is_old)
                                else:
                                    self._on_fleet_motd(latest, filepath=fp, from_old_log=refused_is_old, gen=gen)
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
        motd_listener = str(getattr(motd, "listener", "") or "").strip()
        motd_ch_id = str(getattr(motd, "channel_id", "") or "").strip()
        fp = filepath or str(getattr(motd, "filepath", "") or "")
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None:
            if motd_listener:
                target_slot = slots.get(motd_listener.casefold())
                if target_slot is None:
                    return
                target_slots = [target_slot]
            elif len(slots) == 1:
                target_slots = [next(iter(slots.values()))]
            else:
                # Ambiguous blank-listener MOTD when >1 pilots tracked.
                return
        else:
            target_slots = None

        # S17: do NOT reject quiet fleet logs by mtime; let Hub 410 / X-FCT-In-Fleet decide.
        # Still fail closed if an event without filepath conflicts with the pinned fleet channel.
        if not fp and self.chat_monitor is not None:
            try:
                cfg = getattr(self, "config", None) or {}
                ch = str(cfg.get("xup", {}).get("channel_name", "Fleet") or "Fleet")
                ln = motd_listener or ((cfg.get("tracked_character", "") or "").strip() or None)
                pinned = self.chat_monitor.pinned_session_file(ch, ln)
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

        if target_slots is not None:
            changed_any = False
            for slot in target_slots:
                extracted = hub_protocol.extract_member_code(
                    str(getattr(motd, "text", "") or ""),
                    prefix=slot.motd_linker.prefix,
                )
                if extracted:
                    slot.motd_state = "has_code"
                elif not from_old_log:
                    slot.motd_state = "no_code"
                if not extracted:
                    changed_any = not from_old_log
                    snap_fn = getattr(slot.beacon, "status_snapshot", None)
                    if callable(snap_fn) and str(snap_fn().get("state") or "") == "invalid_code":
                        clear_fn = getattr(slot.beacon, "clear_invalid_code", None)
                        if callable(clear_fn):
                            clear_fn()
                if extracted and closed_set and extracted in closed_set:
                    slot.motd_state = "none"
                    FCToolPilotGUI._log_ignored_motd_once(self, "closed", extracted, slot.key, slot.name)
                    continue
                if extracted and FCToolPilotGUI._is_refused_motd_code(self, extracted):
                    slot.motd_state = "none"
                    FCToolPilotGUI._log_ignored_motd_once(self, "refused", extracted, slot.key, slot.name)
                    continue
                action, code = slot.motd_linker.observe_motd(motd)
                prev_slot_ch = slot.current_fleet_channel_id
                if motd_ch_id and prev_slot_ch and motd_ch_id != prev_slot_ch:
                    self._maybe_clear_on_fleet_rollover(
                        slot, prev_slot_ch, motd_ch_id, is_old_log=bool(from_old_log)
                    )
                    active_ch = str(getattr(self, "_active_chat_channel_id", "") or "").strip()
                    others_on_prev = any(
                        s is not slot
                        and str(getattr(s, "current_fleet_channel_id", "") or "").strip() == prev_slot_ch
                        for s in slots.values()
                    )
                    if (
                        active_ch
                        and active_ch == prev_slot_ch
                        and not others_on_prev
                    ):
                        self._active_chat_channel_id = ""
                        self._active_chat_listener = ""
                        self._active_chat_from_backfill = False
                if action in ("linked", "changed"):
                    slot.last_linked_from_old_log = bool(from_old_log)
                    slot.current_fleet_channel_id = motd_ch_id
                    if fp:
                        slot.linked_fleet_file = fp
                    log.info("[pilot] MOTD auto-link %s (%s) -> %s", action, slot.name, code)
                    slot.beacon.link_code(code, from_motd=True, fleet_channel_id=motd_ch_id)
                    changed_any = True
                elif action == "unlinked":
                    slot.last_linked_from_old_log = False
                    if str(getattr(self, "_active_chat_listener", "") or "").casefold() == slot.key:
                        self._active_chat_channel_id = ""
                        self._active_chat_listener = ""
                        self._active_chat_from_backfill = False
                    log.info("[pilot] MOTD auto-unlink (%s)", slot.name)
                    slot.beacon.unlink()
                    changed_any = True
            if changed_any:
                self._post_ui(self._refresh_hub_status_ui)
            return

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
            FCToolPilotGUI._log_ignored_motd_once(self, "closed", extracted, "", "")
            return
        if extracted and FCToolPilotGUI._is_refused_motd_code(self, extracted):
            FCToolPilotGUI._log_ignored_motd_once(self, "refused", extracted, "", "")
            return
        action, code = self.motd_linker.observe_motd(motd)
        prev_ch = str(getattr(self, "_current_fleet_channel_id", "") or "").strip()
        if motd_ch_id and prev_ch and motd_ch_id != prev_ch:
            self._note_fleet_channel_transition(prev_ch, motd_ch_id, is_old_log=bool(from_old_log))
        if action in ("linked", "changed"):
            self._last_linked_from_old_log = bool(from_old_log)
            self._current_fleet_channel_id = motd_ch_id
            log.info("[pilot] MOTD auto-link %s -> %s", action, code)
            self.beacon.link_code(code, from_motd=True, fleet_channel_id=motd_ch_id)
        elif action == "unlinked":
            self._last_linked_from_old_log = False
            log.info("[pilot] MOTD auto-unlink")
            self.beacon.unlink()

    def _reset_fleet_chat_state(self, old_ch: str = "", new_ch: str = "") -> None:
        """AF7: Clear X-ups, boosters, and roles when a new fleet log starts."""
        self._chat_data_channel_id = ""
        self._links_from_backfill_only_ch = ""
        self._links_from_backfill_only_code = ""
        new_fid = links_ledger.parse_fleet_channel_id(new_ch) if new_ch else None
        payload = getattr(self, "_hub_links_payload", None)
        keep_new = bool(
            new_fid is not None
            and isinstance(payload, dict)
            and links_ledger.parse_fleet_channel_id(payload.get("fleet")) == new_fid
        )
        if not keep_new:
            self._hub_links_payload = None
            self._links_using_hub = False
        xup = getattr(self, "_xup_counter", None)
        if xup is not None:
            xup.reset()
            self._post_ui(self._refresh_xup_ui, xup.state)
        ct = getattr(self, "_charge_tracker", None)
        if ct is not None:
            if keep_new:
                if isinstance(ct, links_ledger.LinksLedger) and old_ch:
                    ct.viewer_reset(old_ch)
            else:
                if hasattr(ct, "set_room_fleet"):
                    ct.set_room_fleet(None, is_writer=False)
                if isinstance(ct, links_ledger.LinksLedger):
                    ct.viewer_reset(old_ch or None)
                else:
                    ct.clear()
            self._post_ui(self._refresh_links_ui)
        self._post_ui(self._clear_roles)

    def _maybe_clear_on_fleet_rollover(
        self,
        slot: _PilotSlot,
        old_ch: str,
        new_ch: str,
        *,
        is_old_log: bool = False,
    ) -> bool:
        """Clear shown fleet chat data once the LAST tracked pilot leaves that fleet.

        Tracks ``_chat_data_channel_id`` (the fleet whose x-ups/links/roles are on
        screen) so two pilots moving from fleet A to fleet B clear A when the second
        pilot leaves, instead of skipping the clear because pilot 1 already moved
        ``_active_chat_channel_id`` to B (J1-2).
        """
        if is_old_log:
            return False
        old_c = str(old_ch or "").strip()
        new_c = str(new_ch or "").strip()
        if not new_c.lower().startswith("fleet_"):
            return False
        slots = getattr(self, "_pilot_slots", None)
        data_ch = str(getattr(self, "_chat_data_channel_id", "") or "").strip()
        active_ch = str(getattr(self, "_active_chat_channel_id", "") or "").strip()
        target_ch = (
            data_ch
            or active_ch
            or (old_c if (slots is not None and len(slots) <= 1) else "")
        )
        if not target_ch.lower().startswith("fleet_"):
            return False
        if old_c != target_ch or new_c == target_ch:
            return False
        others_on_target = any(
            s is not slot
            and str(getattr(s, "current_fleet_channel_id", "") or "").strip() == target_ch
            for s in (slots.values() if isinstance(slots, dict) else ())
        )
        if others_on_target:
            return False
        if self._note_fleet_channel_transition(target_ch, new_c, is_old_log=is_old_log):
            self._chat_data_channel_id = new_c
            return True
        return False

    def _note_fleet_channel_transition(
        self, old_ch: str, new_ch: str, *, is_old_log: bool = False
    ) -> bool:
        """Clear previous fleet's X-ups, boosters, and roles only on a NEW fleet channel."""
        if is_old_log:
            return False
        old_c = str(old_ch or "").strip()
        new_c = str(new_ch or "").strip()
        if not old_c.lower().startswith("fleet_") or not new_c.lower().startswith("fleet_"):
            return False
        if old_c == new_c:
            return False
        if str(getattr(self, "_last_fleet_reset_ch", "") or "") == new_c:
            return False
        self._last_fleet_reset_ch = new_c
        self._reset_fleet_chat_state(old_ch=old_c, new_ch=new_c)
        return True

    def _slot_fleet_is_quiet(self, slot: _PilotSlot, now_mono: float | None = None) -> bool:
        ch = str(getattr(slot, "current_fleet_channel_id", "") or "").strip()
        if not ch or not ch.lower().startswith("fleet_"):
            return True
        if bool(getattr(slot, "fleet_log_is_old", False)):
            return True
        now = time.monotonic() if now_mono is None else now_mono
        last_chat = float(getattr(slot, "last_chat_mono", 0.0) or 0.0)
        fp = getattr(slot, "linked_fleet_file", "")
        if last_chat <= 0.0:
            if fp:
                try:
                    return (time.time() - os.path.getmtime(fp)) > _QUIET_FLEET_LOG_S
                except OSError:
                    pass
            fleet_seen = float(getattr(slot, "fleet_seen_mono", 0.0) or 0.0)
            if fleet_seen > 0.0 and (now - fleet_seen) > _QUIET_FLEET_LOG_S:
                return True
            return False
        if (now - last_chat) > _QUIET_FLEET_LOG_S:
            if fp:
                try:
                    return (time.time() - os.path.getmtime(fp)) > _QUIET_FLEET_LOG_S
                except OSError:
                    return True
            return True
        return False

    def _sync_active_chat_channel(
        self,
        trigger_slot: _PilotSlot | None = None,
        *,
        from_backfill: bool = False,
    ) -> str:
        slots = getattr(self, "_pilot_slots", None)
        if not isinstance(slots, dict) or not slots:
            return str(getattr(self, "_active_chat_channel_id", "") or "")
        if from_backfill:
            cur_ch = str(getattr(self, "_active_chat_channel_id", "") or "").strip()
            cur_from_backfill = bool(getattr(self, "_active_chat_from_backfill", False))
            if cur_ch and not cur_from_backfill:
                return cur_ch
        for name in self._configured_pilots():
            slot = slots.get(name.strip().casefold())
            if slot is None:
                continue
            slot_ch = str(getattr(slot, "current_fleet_channel_id", "") or "").strip()
            if slot_ch.lower().startswith("fleet_") and not self._slot_fleet_is_quiet(slot):
                cur_ch = str(getattr(self, "_active_chat_channel_id", "") or "").strip()
                if slot_ch != cur_ch:
                    self._active_chat_from_backfill = bool(from_backfill)
                elif not from_backfill:
                    self._active_chat_from_backfill = False
                self._active_chat_channel_id = slot_ch
                self._active_chat_listener = slot.key
                if slot_ch != cur_ch:
                    self._apply_hub_links_if_matching(post_ui=True)
                sync_lk = getattr(self, "_sync_links_requester", None)
                if callable(sync_lk):
                    sync_lk()
                return self._active_chat_channel_id
        if trigger_slot is not None:
            trig_ch = str(getattr(trigger_slot, "current_fleet_channel_id", "") or "").strip()
            if trig_ch.lower().startswith("fleet_"):
                prev_ch = str(getattr(self, "_active_chat_channel_id", "") or "").strip()
                self._active_chat_channel_id = trig_ch
                self._active_chat_listener = trigger_slot.key
                self._active_chat_from_backfill = bool(from_backfill)
                if trig_ch != prev_ch:
                    self._apply_hub_links_if_matching(post_ui=True)
                sync_lk = getattr(self, "_sync_links_requester", None)
                if callable(sync_lk):
                    sync_lk()
                return self._active_chat_channel_id
        return str(getattr(self, "_active_chat_channel_id", "") or "")

    def _on_fleet_chat_duplicate(self, msg: chat_monitor.ChatMessage) -> None:
        """Refresh per-slot liveness for duplicate copies seen on other tracked pilots.

        Does NOT feed X-ups, charge tracker, or role call-outs so a line shared by
        two tracked pilots in one fleet is still counted once.
        """
        if msg.sender.strip().lower() == "eve system":
            return
        ch_name = str(getattr(msg, "channel", "") or "").strip().casefold()
        ch_id = str(getattr(msg, "channel_id", "") or "").strip()
        if ch_name and ch_name != "fleet":
            return
        if ch_id and not ch_id.lower().startswith("fleet_"):
            return
        slots = getattr(self, "_pilot_slots", None)
        if slots is None:
            return
        listener_cf = str(getattr(msg, "listener", "") or "").strip().casefold()
        src_slot = slots.get(listener_cf) if listener_cf else None
        if src_slot is not None:
            src_slot.last_chat_mono = time.monotonic()
            src_slot.fleet_log_is_old = False
            if ch_id and not str(getattr(src_slot, "current_fleet_channel_id", "") or "").strip():
                src_slot.current_fleet_channel_id = ch_id
        bf_ch = str(getattr(self, "_links_from_backfill_only_ch", "") or "").strip()
        if bf_ch and (not ch_id or ch_id == bf_ch):
            self._links_from_backfill_only_ch = ""
            self._links_from_backfill_only_code = ""

    def _on_fleet_chat(self, msg: chat_monitor.ChatMessage) -> None:
        if msg.sender.strip().lower() == "eve system":
            return
        ch_name = str(getattr(msg, "channel", "") or "").strip().casefold()
        ch_id = str(getattr(msg, "channel_id", "") or "").strip()
        if ch_name and ch_name != "fleet":
            return
        if ch_id and not ch_id.lower().startswith("fleet_"):
            return
        slots = getattr(self, "_pilot_slots", None)
        listener_cf = str(getattr(msg, "listener", "") or "").strip().casefold()
        if slots is not None and listener_cf and listener_cf not in slots:
            return
        prev_active_ch = str(getattr(self, "_active_chat_channel_id", "") or "").strip()
        prev_active_lst = str(getattr(self, "_active_chat_listener", "") or "").strip()
        if slots is not None:
            src_slot = slots.get(listener_cf)
            if src_slot is not None:
                src_slot.last_chat_mono = time.monotonic()
                src_slot.fleet_log_is_old = False
                if ch_id and not str(getattr(src_slot, "current_fleet_channel_id", "") or "").strip():
                    src_slot.current_fleet_channel_id = ch_id
            configured = self._configured_pilots()
            p1_handled = False
            if configured:
                p1_slot = slots.get(configured[0].strip().casefold())
                if p1_slot is not None:
                    p1_ch = str(getattr(p1_slot, "current_fleet_channel_id", "") or "").strip()
                    if p1_ch.lower().startswith("fleet_") and not self._slot_fleet_is_quiet(p1_slot):
                        if ch_id and ch_id != p1_ch:
                            self._active_chat_channel_id = p1_ch
                            self._active_chat_listener = p1_slot.key
                            self._active_chat_from_backfill = False
                            if p1_ch != prev_active_ch:
                                self._apply_hub_links_if_matching(post_ui=True)
                            if p1_ch != prev_active_ch or p1_slot.key != prev_active_lst:
                                sync_lk = getattr(self, "_sync_links_requester", None)
                                if callable(sync_lk):
                                    sync_lk()
                            return
                        if ch_id == p1_ch:
                            self._active_chat_channel_id = p1_ch
                            self._active_chat_listener = p1_slot.key
                            self._active_chat_from_backfill = False
                            if p1_ch != prev_active_ch:
                                self._apply_hub_links_if_matching(post_ui=True)
                            if p1_ch != prev_active_ch or p1_slot.key != prev_active_lst:
                                sync_lk = getattr(self, "_sync_links_requester", None)
                                if callable(sync_lk):
                                    sync_lk()
                            p1_handled = True
            if ch_id and not p1_handled:
                target_ch = self._sync_active_chat_channel(
                    trigger_slot=src_slot,
                    from_backfill=False,
                )
                if target_ch and ch_id != target_ch:
                    return
        elif ch_id:
            active_ch = str(getattr(self, "_active_chat_channel_id", "") or "")
            from_backfill = bool(getattr(self, "_active_chat_from_backfill", False))
            if not active_ch or from_backfill:
                self._active_chat_channel_id = ch_id
                self._active_chat_listener = listener_cf
                self._active_chat_from_backfill = False
                if ch_id != prev_active_ch:
                    self._apply_hub_links_if_matching(post_ui=True)
                if ch_id != prev_active_ch or listener_cf != prev_active_lst:
                    sync_lk = getattr(self, "_sync_links_requester", None)
                    if callable(sync_lk):
                        sync_lk()
            elif ch_id != active_ch:
                return
        if ch_id and ch_id.lower().startswith("fleet_") and not str(getattr(self, "_chat_data_channel_id", "") or "").strip():
            self._chat_data_channel_id = ch_id
        bf_ch = str(getattr(self, "_links_from_backfill_only_ch", "") or "").strip()
        if bf_ch and (not ch_id or ch_id == bf_ch):
            self._links_from_backfill_only_ch = ""
            self._links_from_backfill_only_code = ""
        self._xup_counter.process_message(msg)
        pin_changed = False
        if isinstance(self._charge_tracker, links_ledger.LinksLedger):
            eff_ch = ch_id or str(getattr(self, "_active_chat_channel_id", "") or "").strip()
            if eff_ch:
                pin_changed = bool(self._charge_tracker.set_pinned_fleet(eff_ch))
            recorded = self._charge_tracker.record(
                msg.sender,
                msg.message,
                timestamp=getattr(msg, "timestamp", None),
                channel_id=(eff_ch or None),
                live=True,
                is_writer=False,
            )
        else:
            recorded = self._charge_tracker.record(msg.sender, msg.message)
        if recorded or pin_changed:
            self._post_ui(self._refresh_links_ui)
        self._match_role_callout(msg)

    def _match_role_callout(self, msg: chat_monitor.ChatMessage) -> None:
        # When linked to a hub advertising role_signup, FCTool's slot_summary is
        # authoritative — never populate _role_tree with local chat guesses.
        slots = getattr(self, "_pilot_slots", None)
        if isinstance(slots, dict):
            for s in slots.values():
                st = s.beacon.status_snapshot()
                if (
                    str(st.get("state") or "") == "linked"
                    and bool(st.get("room_code"))
                    and "role_signup" in getattr(s.beacon, "hub_features", frozenset())
                ):
                    return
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

    # ── Part 6: Role sign-up (authoritative state from FCTool via Hub) ──────

    def _clear_pilot_role_state(self, pilot_key: str) -> None:
        pstates = getattr(self, "_role_statuses_by_pilot", None)
        if isinstance(pstates, dict):
            pstates.pop(pilot_key, None)
        pending = getattr(self, "_role_pending_clicks", None)
        if isinstance(pending, dict):
            for k in [k for k in pending if k[0] == pilot_key]:
                pending.pop(k, None)
        prev = getattr(self, "_prev_pilot_role_states", None)
        if isinstance(prev, dict):
            for k in [k for k in prev if k[0] == pilot_key]:
                prev.pop(k, None)
        seeded = getattr(self, "_role_state_seeded", None)
        if isinstance(seeded, set):
            seeded.discard(pilot_key)
        if not pstates:
            self._role_auth_presets = None
            self._role_slot_summary = None
            self._role_state_room_code = ""
            # AE12: Clear old pilot rows from _role_tree when room closes.
            tree = getattr(self, "_role_tree", None)
            if tree is not None:
                try:
                    for iid in tree.get_children():
                        tree.delete(iid)
                except Exception:
                    pass
            seen = getattr(self, "_role_seen_keys", None)
            if isinstance(seen, dict):
                seen.clear()
        self._refresh_role_signup_ui()

    def _role_signup_presets(self) -> list[dict[str, Any]]:
        auth = getattr(self, "_role_auth_presets", None)
        if isinstance(auth, list) and auth:
            return auth
        out: list[dict[str, Any]] = []
        for idx, (label, letter, title, cap) in enumerate(
            role_presets.default_presets(getattr(self, "config", None))
        ):
            out.append({
                "key": role_presets.preset_role_key(title, index=idx),
                "label": label,
                "letter": letter,
                "title": title,
                "cap": cap,
            })
        return out

    def _on_role_signup_click(self, pilot_key: str, role_key: str) -> None:
        slots = getattr(self, "_pilot_slots", None)
        if not isinstance(slots, dict):
            return
        slot = slots.get(pilot_key)
        if slot is None:
            return
        st = slot.beacon.status_snapshot()
        linked = (
            str(st.get("state") or "") == "linked"
            and bool(st.get("room_code"))
        )
        if not linked:
            return
        feats = getattr(slot.beacon, "hub_features", frozenset())
        if "role_signup" not in feats:
            return
        role_key = str(role_key or "").strip().casefold()
        pstates = (getattr(self, "_role_statuses_by_pilot", None) or {}).get(pilot_key) or {}
        pending = getattr(self, "_role_pending_clicks", None)
        if pending is None:
            pending = {}
            self._role_pending_clicks = pending
        cur = pstates.get(role_key)
        cur_state = str(cur.get("state") or "") if isinstance(cur, dict) else ""
        pend_info = pending.get((pilot_key, role_key))
        # Role button signs up ONLY; leaving is done via the Cancel button.
        if pend_info and pend_info.get("action") == "join":
            return
        if pend_info and pend_info.get("action") == "leave" and not pend_info.get("hub_accepted"):
            return
        if cur_state in ("waiting", "placed") and not (pend_info and pend_info.get("action") == "leave"):
            return
        op_id = slot.beacon.enqueue_role_signup(role_key, "join")
        pending[(pilot_key, role_key)] = {
            "action": "join",
            "op_id": op_id,
            "hub_accepted": False,
        }
        self._refresh_role_signup_ui()

    def _on_role_cancel_click(self, pilot_key: str, role_key: str) -> None:
        slots = getattr(self, "_pilot_slots", None)
        if not isinstance(slots, dict):
            return
        slot = slots.get(pilot_key)
        if slot is None:
            return
        st = slot.beacon.status_snapshot()
        linked = (
            str(st.get("state") or "") == "linked"
            and bool(st.get("room_code"))
        )
        if not linked:
            return
        feats = getattr(slot.beacon, "hub_features", frozenset())
        if "role_signup" not in feats:
            return
        role_key = str(role_key or "").strip().casefold()
        pstates = (getattr(self, "_role_statuses_by_pilot", None) or {}).get(pilot_key) or {}
        pending = getattr(self, "_role_pending_clicks", None)
        if pending is None:
            pending = {}
            self._role_pending_clicks = pending
        cur = pstates.get(role_key)
        cur_state = str(cur.get("state") or "") if isinstance(cur, dict) else ""
        pend_info = pending.get((pilot_key, role_key))
        # Already cancelling
        if pend_info and pend_info.get("action") == "leave":
            return
        # Nothing active to cancel
        if not (pend_info and pend_info.get("action") == "join") and cur_state not in ("waiting", "placed"):
            return
        op_id = slot.beacon.enqueue_role_signup(role_key, "leave")
        pending[(pilot_key, role_key)] = {
            "action": "leave",
            "op_id": op_id,
            "hub_accepted": False,
        }
        self._refresh_role_signup_ui()

    def _on_role_ops_accepted(
        self, pilot_key: str, ops: list[tuple[str, int]]
    ) -> None:
        """AE11/AF3: Mark accepted joins as 'Sent, waiting for the FC', and finish accepted leaves when absent."""
        pending = getattr(self, "_role_pending_clicks", None)
        if not isinstance(pending, dict) or not ops:
            return
        all_states = getattr(self, "_role_statuses_by_pilot", None) or {}
        p_map = all_states.get(pilot_key) or {}
        changed = False
        for raw_rk, raw_op_id in ops:
            rk = str(raw_rk or "").strip().casefold()
            if not rk:
                continue
            pinfo = pending.get((pilot_key, rk))
            if not pinfo:
                continue
            try:
                acc_op = int(raw_op_id or 0)
                pend_op = int(pinfo.get("op_id") or 0)
            except (TypeError, ValueError):
                continue
            if acc_op >= pend_op:
                cur = p_map.get(rk)
                cur_state = str(cur.get("state") or "") if isinstance(cur, dict) else ""
                if pinfo.get("action") == "leave" and cur_state not in ("waiting", "placed"):
                    pending.pop((pilot_key, rk), None)
                    changed = True
                elif not pinfo.get("hub_accepted"):
                    pinfo["hub_accepted"] = True
                    changed = True
        if changed:
            self._refresh_role_signup_ui()

    def _on_role_state_received(
        self, pilot_key: str, pilot_name: str, role_state: dict[str, Any]
    ) -> None:
        if not isinstance(role_state, dict):
            return
        # Scope shared presets / slot_summary to the active room code so stale
        # callbacks from a previous room cannot overwrite current room state.
        slots = getattr(self, "_pilot_slots", None)
        slot_obj = slots.get(pilot_key) if isinstance(slots, dict) else None
        cur_room_code = ""
        if slot_obj is not None:
            try:
                cur_room_code = str(slot_obj.beacon.status_snapshot().get("room_code") or "").strip().upper()
            except Exception:
                cur_room_code = ""
        active_code = str(getattr(self, "_role_state_room_code", "") or "")
        by_room = getattr(self, "_role_state_by_room", None)
        if not isinstance(by_room, dict):
            by_room = {}
            self._role_state_by_room = by_room
        room_key = cur_room_code or active_code or "__default__"
        room_bucket = by_room.setdefault(
            room_key,
            {"presets": None, "slot_summary": None, "seeded": set(), "prev_states": {}},
        )
        # AW3/PILOT-10: follow pilots when no tracked pilot remains in active_code.
        active_still_present = False
        if active_code and isinstance(slots, dict):
            for s in slots.values():
                try:
                    sc = str(s.beacon.status_snapshot().get("room_code") or "").strip().upper()
                except Exception:
                    sc = ""
                if sc == active_code:
                    active_still_present = True
                    break
        if cur_room_code and (not active_code or not active_still_present):
            self._role_state_room_code = cur_room_code
            active_code = cur_room_code
        is_active_room = (not active_code or not cur_room_code or cur_room_code == active_code)

        raw_presets = role_state.get("presets")
        if isinstance(raw_presets, list) and raw_presets:
            clean_presets: list[dict[str, Any]] = []
            for p in raw_presets:
                if not isinstance(p, dict):
                    continue
                k = str(p.get("key") or "").strip().casefold()
                t = str(p.get("title") or "").strip()
                if not k or not t:
                    continue
                clean_presets.append({
                    "key": k,
                    "label": str(p.get("label") or t).strip(),
                    "title": t,
                    "letter": str(p.get("letter") or "").strip(),
                    "cap": p.get("cap"),
                })
            if clean_presets:
                room_bucket["presets"] = clean_presets
                if is_active_room:
                    self._role_auth_presets = clean_presets

        raw_summary = role_state.get("slot_summary")
        if isinstance(raw_summary, list):
            room_bucket["slot_summary"] = list(raw_summary)
            if is_active_room:
                self._role_slot_summary = list(raw_summary)
                self._render_authoritative_role_slots(self._role_slot_summary)

        # H1: Real Hub key is "my_roles" (keep fallbacks for compatibility).
        statuses_raw = role_state.get("my_roles")
        if statuses_raw is None and isinstance(role_state.get("statuses"), list):
            statuses_raw = role_state.get("statuses")
        if statuses_raw is None and isinstance(role_state.get("my_statuses"), list):
            statuses_raw = role_state.get("my_statuses")
        if not isinstance(statuses_raw, list):
            statuses_raw = []

        new_map: dict[str, dict[str, Any]] = {}
        for item in statuses_raw:
            if not isinstance(item, dict):
                continue
            rk = str(item.get("role_key") or "").strip().casefold()
            st_val = str(item.get("state") or "").strip()
            if not rk or st_val not in ("waiting", "placed", "removed"):
                continue
            new_map[rk] = dict(item)

        all_states = getattr(self, "_role_statuses_by_pilot", None)
        if all_states is None:
            all_states = {}
            self._role_statuses_by_pilot = all_states
        all_states[pilot_key] = new_map

        pending = getattr(self, "_role_pending_clicks", None)
        if pending is None:
            pending = {}
            self._role_pending_clicks = pending
        for rk in list(k[1] for k in pending if k[0] == pilot_key):
            pinfo = pending.get((pilot_key, rk))
            if not pinfo:
                continue
            cur = new_map.get(rk)
            if pinfo["action"] == "join":
                if cur is not None:
                    cur_state = str(cur.get("state") or "")
                    cur_op = int(cur.get("op_id") or 0)
                    # L2: clear only when snapshot confirms placed, same/newer op, or chat-merged op 0.
                    if cur_state == "placed" or cur_op >= int(pinfo["op_id"]) or cur_op == 0:
                        pending.pop((pilot_key, rk), None)
            elif pinfo["action"] == "leave":
                if cur is None or str(cur.get("state") or "") not in ("waiting", "placed"):
                    pending.pop((pilot_key, rk), None)

        prev_states = room_bucket["prev_states"]
        seeded = room_bucket["seeded"]
        is_first_snapshot = pilot_key not in seeded
        seeded.add(pilot_key)

        for rk, item in new_map.items():
            prev_st = prev_states.get((pilot_key, rk), "")
            cur_st = str(item.get("state") or "")
            prev_states[(pilot_key, rk)] = cur_st
            # M4: suppress "You are up" toast on first snapshot after restart/join.
            if not is_first_snapshot and cur_st == "placed" and prev_st != "placed":
                self._show_role_placed_toast(pilot_name, item)
        for k in [k for k in prev_states if k[0] == pilot_key and k[1] not in new_map]:
            prev_states.pop(k, None)

        self._refresh_role_signup_ui()

    def _show_role_placed_toast(self, pilot_name: str, status_item: dict[str, Any]) -> None:
        root = getattr(self, "root", None)
        if root is None:
            return
        slot_name = str(status_item.get("slot") or status_item.get("role_key") or "Role").strip()
        try:
            num = int(status_item.get("number") or 0)
        except (TypeError, ValueError):
            num = 0
        body = (
            f"You are up: {slot_name}, number {num}"
            if num > 0
            else f"You are up: {slot_name}"
        )
        rect, _is_fb, fallback_xy = self._find_fc_toast_rect(pilot_name)
        title = f"Role tracker ({pilot_name})" if pilot_name else "Role tracker"
        try:
            toast = client_toast.ClientToast(
                root,
                title,
                body,
                seconds=10.0,
                accent=FG_GREEN,
                hint="click to dismiss",
            )
            toast.show(rect, fallback_xy=fallback_xy or (40, 40))
        except Exception:
            pass

    def _render_authoritative_role_slots(self, slot_summary: list[dict[str, Any]]) -> None:
        tree = getattr(self, "_role_tree", None)
        if tree is None:
            return
        for iid in tree.get_children():
            tree.delete(iid)
        self._role_seen_keys.clear()
        for entry in slot_summary:
            if not isinstance(entry, dict):
                continue
            slot_name = str(entry.get("slot") or entry.get("role_key") or "").strip()
            pilots = entry.get("pilots") or []
            if not isinstance(pilots, list):
                continue
            cap = entry.get("cap")
            for num, p_name in enumerate(pilots, start=1):
                clean_p = str(p_name or "").strip()
                if not clean_p:
                    continue
                note = f"#{num}/{cap}" if isinstance(cap, int) and cap > 0 else f"#{num}"
                tree.insert("", tk.END, values=(slot_name, clean_p, note))

    def _refresh_role_signup_ui(self) -> None:
        frame = getattr(self, "_role_signup_rows_frame", None)
        hint_lbl = getattr(self, "_lbl_role_signup_hint", None)
        if frame is None:
            return
        slots_dict = getattr(self, "_pilot_slots", None)
        slot_list = list(slots_dict.values()) if isinstance(slots_dict, dict) else []
        presets = self._role_signup_presets()
        title_by_key = {p["key"]: p["title"] for p in presets}
        all_states = getattr(self, "_role_statuses_by_pilot", None) or {}
        pending = getattr(self, "_role_pending_clicks", None) or {}

        any_linked = False
        any_supports = False
        per_pilot_state: list[tuple[str, str, bool, bool]] = []
        for s in slot_list:
            st = s.beacon.status_snapshot()
            linked = str(st.get("state") or "") == "linked" and bool(st.get("room_code"))
            supports = linked and ("role_signup" in getattr(s.beacon, "hub_features", frozenset()))
            if linked:
                any_linked = True
            if supports:
                any_supports = True
            per_pilot_state.append((s.key, s.name, linked, supports))

        if hint_lbl is not None:
            if not any_linked:
                hint_lbl.config(text="Join a fleet with a code first", fg=FG_DIM)
            elif not any_supports:
                hint_lbl.config(text="Hub does not support role sign-up yet", fg=FG_YELLOW)
            else:
                hint_lbl.config(text="Click a role to sign up.", fg=FG_DIM)

        # Build structural render key so 1 Hz polls don't churn buttons needlessly.
        render_key = (
            tuple((p["key"], p["title"]) for p in presets),
            tuple(
                (
                    pk,
                    pname,
                    linked,
                    supports,
                    tuple(
                        sorted(
                            (rk, str(v.get("state")), int(v.get("pos") or 0), int(v.get("total") or 0), str(v.get("slot") or ""), int(v.get("number") or 0))
                            for rk, v in (all_states.get(pk) or {}).items()
                        )
                    ),
                    tuple(
                        sorted(
                            (rk, info["action"], bool(info.get("hub_accepted")))
                            for (p2, rk), info in pending.items()
                            if p2 == pk
                        )
                    ),
                )
                for pk, pname, linked, supports in per_pilot_state
            ),
        )
        if render_key == getattr(self, "_role_signup_render_key", None):
            return
        self._role_signup_render_key = render_key

        for child in list(frame.winfo_children()):
            child.destroy()
        self._role_status_labels = []

        if not per_pilot_state:
            tk.Label(
                frame, text="No tracked pilot configured.",
                font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL, anchor="w",
            ).pack(fill=tk.X)
            return

        canvas_widget = getattr(self, "_role_signup_canvas", None)
        canvas_w = 0
        if canvas_widget is not None:
            try:
                canvas_w = int(canvas_widget.winfo_width() or 0)
            except Exception:
                canvas_w = 0
        initial_wrap = max(120, canvas_w - 190) if canvas_w > 1 else 280

        for pk, pname, linked, supports in per_pilot_state:
            p_block = tk.Frame(frame, bg=BG_PANEL)
            p_block.pack(fill=tk.X, pady=(1, 3))
            header_row = tk.Frame(p_block, bg=BG_PANEL)
            header_row.pack(fill=tk.X, pady=(0, 1))
            tk.Label(
                header_row, text=pname, font=("Consolas", 8, "bold"),
                fg=FG_TEXT, bg=BG_PANEL, anchor="w",
            ).pack(side=tk.LEFT)

            p_map = all_states.get(pk) or {}

            # AH4: Build "Your sign-ups" ABOVE the role buttons so Cancel is visible
            # without scrolling at 780x560, and keep role buttons compact ("Dictors ✓").
            ordered_rks: list[str] = [p["key"] for p in presets]
            extra_rks = sorted(
                {rk for rk in p_map if rk not in title_by_key}
                | {rk for (p2, rk) in pending if p2 == pk and rk not in title_by_key}
            )
            ordered_rks.extend(extra_rks)

            signup_rows: list[tuple[bool, str, str, str, bool, str]] = []
            for rk in ordered_rks:
                label_txt = title_by_key.get(rk, rk)
                disp_role = (
                    "Conduit CC"
                    if label_txt.strip().casefold() == "conduit command carrier"
                    else label_txt
                )
                pinfo = pending.get((pk, rk))
                if pinfo:
                    if pinfo.get("action") == "leave":
                        if pinfo.get("hub_accepted"):
                            continue  # Hub accepted the leave; hide immediately.
                        signup_rows.append((False, rk, disp_role, "Cancelling...", False, FG_DIM))
                        continue
                    if pinfo.get("action") == "join":
                        st_txt = (
                            "Sent, waiting for the FC"
                            if pinfo.get("hub_accepted")
                            else "Sending..."
                        )
                        signup_rows.append((False, rk, disp_role, st_txt, True, FG_ACCENT))
                        continue
                item = p_map.get(rk)
                if not isinstance(item, dict):
                    continue
                st_val = str(item.get("state") or "")
                full_txt = role_signup.format_pilot_role_status(item, label_txt)
                prefix = f"{label_txt}: "
                state_txt = full_txt[len(prefix):] if full_txt.startswith(prefix) else full_txt
                is_placed = (st_val == "placed")
                show_cancel = st_val in ("waiting", "placed")
                fg = FG_GREEN if is_placed else (FG_ORANGE if st_val == "removed" else FG_ACCENT)
                signup_rows.append((is_placed, rk, disp_role, state_txt, show_cancel, fg))

            enabled = bool(linked and supports)
            if signup_rows:
                # Stable sort: placed ("you are up") rows first, preserving preset order.
                signup_rows.sort(key=lambda r: (0 if r[0] else 1))
                list_frame = tk.Frame(p_block, bg=BG_PANEL)
                list_frame.pack(fill=tk.X, pady=(1, 3))
                tk.Label(
                    list_frame,
                    text="Your sign-ups",
                    font=("Consolas", 8, "bold"),
                    fg=FG_DIM,
                    bg=BG_PANEL,
                    anchor="w",
                ).pack(fill=tk.X, pady=(0, 1))
                for is_placed, rk, disp_role, state_txt, show_cancel, fg in signup_rows:
                    row_f = tk.Frame(list_frame, bg=BG_PANEL)
                    row_f.pack(fill=tk.X, pady=(0, 1))
                    if show_cancel:
                        cancel_btn = ttk.Button(
                            row_f,
                            text="Cancel",
                            style="RoleSignup.TButton",
                            state=(tk.NORMAL if enabled else tk.DISABLED),
                            command=lambda _pk=pk, _rk=rk: self._on_role_cancel_click(_pk, _rk),
                        )
                        cancel_btn.pack(side=tk.RIGHT, padx=(4, 0))
                    tk.Label(
                        row_f,
                        text=disp_role,
                        font=("Consolas", 8, "bold"),
                        fg=FG_GREEN if is_placed else FG_TEXT,
                        bg=BG_PANEL,
                        width=14,
                        anchor="w",
                    ).pack(side=tk.LEFT, padx=(6, 4))
                    st_lbl = tk.Label(
                        row_f,
                        text=state_txt,
                        font=("Consolas", 8),
                        fg=fg,
                        bg=BG_PANEL,
                        anchor="w",
                        justify=tk.LEFT,
                        wraplength=initial_wrap,
                    )
                    st_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
                    self._role_status_labels.append(st_lbl)

            btn_grid = tk.Frame(p_block, bg=BG_PANEL)
            btn_grid.pack(fill=tk.X)

            cur_row: tk.Frame | None = None
            for p_idx, p in enumerate(presets):
                if p_idx % 4 == 0:
                    cur_row = tk.Frame(btn_grid, bg=BG_PANEL)
                    cur_row.pack(fill=tk.X, pady=(0, 1))
                rk = p["key"]
                title = p["title"]
                disp_title = (
                    "Conduit CC"
                    if title.strip().casefold() == "conduit command carrier"
                    else title
                )
                st_item = p_map.get(rk)
                st_val = str(st_item.get("state") or "") if isinstance(st_item, dict) else ""
                pinfo = pending.get((pk, rk))
                is_signed_up = False
                if pinfo:
                    if pinfo.get("action") == "join":
                        is_signed_up = True
                    elif pinfo.get("action") == "leave" and not pinfo.get("hub_accepted"):
                        is_signed_up = True
                elif st_val in ("waiting", "placed"):
                    is_signed_up = True

                btn_text = f"{disp_title} \u2713" if is_signed_up else disp_title
                btn_enabled = enabled and not is_signed_up
                b = ttk.Button(
                    cur_row,
                    text=btn_text,
                    style="RoleSignup.TButton",
                    state=(tk.NORMAL if btn_enabled else tk.DISABLED),
                    command=lambda _pk=pk, _rk=rk: self._on_role_signup_click(_pk, _rk),
                )
                b.pack(side=tk.LEFT, padx=1)
        sync_scroll = getattr(self, "_sync_role_signup_scroll", None)
        if callable(sync_scroll):
            try:
                frame.update_idletasks()
            except Exception:
                pass
            sync_scroll()

    def _refresh_xup_ui(self, state) -> None:
        cnt = getattr(state, "count", 0)
        color = FG_GREEN if getattr(state, "ready", False) else FG_TEXT
        self._lbl_xup.configure(text=f"X-ups: {cnt}", fg=color)

    def _cancel_cyno_timer(self, pilot_key: str) -> None:
        timers = getattr(self, "_cyno_reset_afters", None)
        root = getattr(self, "root", None)
        if isinstance(timers, dict):
            after_id = timers.pop(pilot_key, None)
            if after_id is not None and root is not None:
                try:
                    root.after_cancel(after_id)
                except Exception:
                    pass

    def _refresh_cyno_button_label(self) -> None:
        btn = getattr(self, "_btn_cyno", None)
        if btn is None:
            return
        slots = getattr(self, "_pilot_slots", None)
        cyno_map = getattr(self, "_cyno_up_by_pilot", None)
        if slots is not None and isinstance(cyno_map, dict):
            up_names = [slots[k].name for k in cyno_map if k in slots]
            if not up_names:
                txt = "Cyno up"
            elif len(slots) <= 1 or len(up_names) == 1:
                txt = "Cyno down" if len(slots) <= 1 else f"Cyno down ({up_names[0]})"
            else:
                txt = f"Cyno down ({len(up_names)})"
        else:
            txt = "Cyno down" if getattr(self, "_cyno_is_up", False) else "Cyno up"
        try:
            btn.configure(text=txt)
        except Exception:
            pass

    def _show_cyno_hint(self, text: str) -> None:
        lbl = getattr(self, "_lbl_cyno_hint", None)
        root = getattr(self, "root", None)
        old_aid = getattr(self, "_cyno_hint_after", None)
        if old_aid is not None and root is not None:
            try:
                root.after_cancel(old_aid)
            except Exception:
                pass
            self._cyno_hint_after = None
        if lbl is not None:
            try:
                lbl.configure(text=str(text or ""), fg=FG_ORANGE)
            except Exception:
                pass
        if text and root is not None and callable(getattr(root, "after", None)):
            try:
                self._cyno_hint_after = root.after(5000, lambda: self._show_cyno_hint(""))
            except Exception:
                self._cyno_hint_after = None

    def _mark_cyno_up_from_gamelog(self, pilot_key: str) -> None:
        self._set_cyno_state_for_pilot(pilot_key, True, emit_event=False)

    def _mark_cyno_up_single_from_gamelog(self) -> None:
        self._set_cyno_state(True, emit_event=False)

    def _on_cyno_toggle(self) -> None:
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None and len(slots) > 1:
            cyno_map = getattr(self, "_cyno_up_by_pilot", None) or {}
            # Candidates: pilots currently active (in-fleet or linked) or already have a cyno up.
            candidates: list[_PilotSlot] = []
            for slot in slots.values():
                if slot.key in cyno_map or slot.collector.is_active():
                    try:
                        st = slot.beacon.status_snapshot()
                    except Exception:
                        st = {}
                    if slot.key in cyno_map or st.get("in_fleet") is not False:
                        candidates.append(slot)
            if not candidates:
                self._show_cyno_hint("Link to a fleet room first to report a cyno.")
                return
            if len(candidates) == 1:
                only = candidates[0]
                self._set_cyno_state_for_pilot(only.key, only.key not in cyno_map)
                return
            old_menu = getattr(self, "_cyno_menu", None)
            if old_menu is not None:
                try:
                    old_menu.destroy()
                except Exception:
                    pass
                self._cyno_menu = None
            btn = getattr(self, "_btn_cyno", None)
            menu = tk.Menu(
                self.root, tearoff=0, bg=BG_PANEL, fg=FG_TEXT,
                activebackground=BG_ENTRY, activeforeground=FG_WHITE,
            )
            self._cyno_menu = menu
            for slot in candidates:
                is_up = slot.key in cyno_map
                label = f"Cyno down: {slot.name}" if is_up else f"Cyno up: {slot.name}"
                menu.add_command(
                    label=label,
                    command=lambda _k=slot.key, _up=(not is_up): self._set_cyno_state_for_pilot(_k, _up),
                )
            try:
                if btn is not None and btn.winfo_exists():
                    menu.tk_popup(btn.winfo_rootx(), btn.winfo_rooty() + btn.winfo_height())
            finally:
                menu.grab_release()
            return
        if slots is not None and len(slots) == 1:
            only = next(iter(slots.values()))
            cyno_map = getattr(self, "_cyno_up_by_pilot", None) or {}
            self._set_cyno_state_for_pilot(only.key, only.key not in cyno_map)
            return
        if getattr(self, "_cyno_is_up", False):
            self._set_cyno_state(False)
        else:
            self._set_cyno_state(True)

    def _set_cyno_state_for_pilot(self, pilot_key: str, up: bool, *, emit_event: bool = True) -> None:
        slots = getattr(self, "_pilot_slots", None)
        if not slots or pilot_key not in slots:
            return
        slot = slots[pilot_key]
        cyno_map = getattr(self, "_cyno_up_by_pilot", None)
        if not isinstance(cyno_map, dict):
            cyno_map = {}
            self._cyno_up_by_pilot = cyno_map
        timers = getattr(self, "_cyno_reset_afters", None)
        if not isinstance(timers, dict):
            timers = {}
            self._cyno_reset_afters = timers
        self._cancel_cyno_timer(pilot_key)
        root = getattr(self, "root", None)
        if up:
            cyno_map[pilot_key] = "up"
        else:
            cyno_map.pop(pilot_key, None)
        self._cyno_is_up = bool(cyno_map)
        self._refresh_cyno_button_label()

        if emit_event:
            col = slot.collector
            if not col.is_active():
                cyno_map.pop(pilot_key, None)
                self._cyno_is_up = bool(cyno_map)
                self._refresh_cyno_button_label()
                self._show_cyno_hint("Link to a fleet room first to report a cyno.")
                return
            logs_path = str(self.config.get("eve_logs_path", "") or "")
            pilot_name = slot.name
            fallback_sys = str(getattr(self, "_current_system_name", "") or "")
            want_up = bool(up)

            def _emit_cyno() -> None:
                sys_name = _detect_pilot_system(logs_path, pilot_name) or fallback_sys
                queued = bool(col.observe_manual_cyno(want_up, system=sys_name))
                if queued:
                    slot.beacon.trigger_flush()
                elif want_up:
                    self._post_ui(self._revert_cyno_for_pilot, pilot_key)

            if root is not None:
                threading.Thread(
                    target=_emit_cyno, daemon=True, name="pilot-cyno-toggle"
                ).start()
            else:
                _emit_cyno()

        if up and root is not None:
            timers[pilot_key] = root.after(
                int(telemetry_collector.CYNO_DEDUPE_WINDOW_S * 1000),
                lambda _k=pilot_key: self._set_cyno_state_for_pilot(_k, False, emit_event=True),
            )

    def _revert_cyno_for_pilot(self, pilot_key: str) -> None:
        self._cancel_cyno_timer(pilot_key)
        cyno_map = getattr(self, "_cyno_up_by_pilot", None)
        if isinstance(cyno_map, dict):
            cyno_map.pop(pilot_key, None)
            self._cyno_is_up = bool(cyno_map)
        self._refresh_cyno_button_label()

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
                self._show_cyno_hint("Link to a fleet room first to report a cyno.")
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
        tip.wm_withdraw()
        tip.wm_overrideredirect(True)
        lbl = tk.Label(
            tip, text=text, font=("Consolas", 9), fg=FG_TEXT, bg=BG_PANEL,
            borderwidth=1, relief=tk.SOLID, padx=4, pady=2,
            wraplength=420, justify=tk.LEFT,
        )
        lbl.pack()
        tip.update_idletasks()
        tw, th = tip.winfo_reqwidth(), tip.winfo_reqheight()
        mx = int(getattr(event, "x_root", 0))
        my = int(getattr(event, "y_root", 0))
        bounds = ui_helpers.monitor_work_rect(mx, my)
        if bounds is None:
            bounds = ui_helpers.virtual_bounds(tip)
        if bounds is None:
            bounds = (0, 0, int(tip.winfo_screenwidth()), int(tip.winfo_screenheight()))
        x, y = _place_tooltip_xy(mx, my, tw, th, bounds)
        tip.wm_geometry(f"+{x}+{y}")
        tip.wm_deiconify()

    def _refresh_fc_messages_ui(self) -> None:
        lb = getattr(self, "_fc_messages_list", None)
        if lb is None:
            return
        try:
            lb.delete(0, tk.END)
            history = getattr(self, "_fc_messages_history", None) or ()
            if not history:
                lb.insert(tk.END, "No FC messages yet.")
                return
            for entry in history:
                stamp = str(entry.get("stamp") or "--:--:--")
                sender = str(entry.get("sender") or "FC")
                pilot = str(entry.get("pilot") or "")
                text = str(entry.get("text") or "")
                who = f"{sender} -> {pilot}" if pilot else sender
                lb.insert(tk.END, f"[{stamp}] {who}: {text}")
            lb.see(tk.END)
        except Exception:
            pass

    def _find_fc_toast_rect(
        self, pilot_name: str
    ) -> tuple[tuple[int, int, int, int] | None, bool, tuple[int, int] | None]:
        """Locate physical-px rect for *pilot_name*'s EVE client window.

        Returns ``(rect, is_fallback, fallback_xy)``.
        """
        return fc_toast_helper.find_toast_target(pilot_name, getattr(self, "root", None))

    def _on_fc_message_received(
        self, pilot_key: str, pilot_name: str, msg: dict[str, Any]
    ) -> None:
        """Tk-thread handler for validated FC messages pushed over BeaconClient."""
        if not isinstance(msg, dict):
            return
        hub_cfg = self.config.get("hub", {}) if isinstance(getattr(self, "config", None), dict) else {}
        if not bool(hub_cfg.get("show_fc_messages", True)):
            return
        msg_id = msg.get("id")
        if not isinstance(msg_id, int) or isinstance(msg_id, bool) or msg_id < 1:
            return
        sender = hub_protocol.sanitize_text(msg.get("sender"), hub_protocol.MAX_NAME_LEN, allow_newline=False) or "FC"
        text = hub_protocol.sanitize_fc_message_text(msg.get("text"))
        if not text:
            return
        slot_url = ""
        slot_code = ""
        slots = getattr(self, "_pilot_slots", None)
        slot_obj = slots.get(pilot_key) if isinstance(slots, dict) else None
        if slot_obj is not None:
            try:
                snap = slot_obj.beacon.status_snapshot()
                slot_url = str(snap.get("hub_url") or "")
                slot_code = str(snap.get("room_code") or "")
            except Exception:
                pass
        is_everyone = bool(msg.get("everyone", False))
        if is_everyone:
            seen = getattr(self, "_seen_everyone_msg_ids", None)
            if seen is None:
                seen = OrderedDict()
                self._seen_everyone_msg_ids = seen
            seen_key = (slot_url.strip().rstrip("/"), slot_code.strip().upper(), msg_id)
            if seen_key in seen:
                return
            seen[seen_key] = time.monotonic()
            while len(seen) > _MAX_SEEN_EVERYONE_MSG_IDS:
                seen.popitem(last=False)

        raw_ts = msg.get("ts")
        try:
            stamp = datetime.fromtimestamp(float(raw_ts), tz=timezone.utc).strftime("%H:%M:%S")
        except (TypeError, ValueError, OSError, OverflowError):
            stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")

        history = getattr(self, "_fc_messages_history", None)
        if history is None:
            history = deque(maxlen=_MAX_FC_MESSAGE_HISTORY)
            self._fc_messages_history = history
        show_pilot = (not is_everyone) and bool(pilot_name)
        history.append({
            "id": msg_id,
            "stamp": stamp,
            "sender": sender,
            "pilot": pilot_name if show_pilot else "",
            "text": text,
            "everyone": is_everyone,
        })
        self._refresh_fc_messages_ui()

        root = getattr(self, "root", None)
        if root is None:
            return
        rect, _is_fallback, fallback_xy = self._find_fc_toast_rect(pilot_name)
        toasts = getattr(self, "_active_fc_msg_toasts", None)
        if toasts is None:
            toasts = []
            self._active_fc_msg_toasts = toasts
        msg_key = fc_toast_helper.make_message_key(slot_url, slot_code, msg_id)
        try:
            fc_toast_helper.show_or_merge_fc_toast(
                root,
                toasts,
                msg_key=msg_key,
                sender=sender,
                text=text,
                pilot_name=pilot_name,
                everyone=is_everyone,
                rect=rect,
                fallback_xy=fallback_xy,
                seconds=_FC_MESSAGE_TOAST_SECONDS,
                accent=FG_ACCENT,
                hint="click to dismiss",
                toast_cls=client_toast.ClientToast,
            )
        except Exception:
            log.warning("[pilot] failed to display FC message toast", exc_info=True)

    def _hide_tooltip(self) -> None:
        tip = getattr(self, "_tooltip", None)
        if tip is not None:
            try:
                tip.destroy()
            except Exception:
                pass
            self._tooltip = None

    def _sync_links_requester(self) -> str:
        """Select at most one linked pilot per PC to request shared links (spec section 8)."""
        slots = getattr(self, "_pilot_slots", None)
        idle = getattr(self, "_idle_beacon", None)
        if idle is not None and hasattr(idle, "set_want_links"):
            idle.set_want_links(False)
        if not isinstance(slots, dict) or not slots:
            self._links_requester_key = ""
            return ""
        eligible: list[tuple[str, _PilotSlot, str]] = []
        cfg_fn = getattr(self, "_configured_pilots", None)
        ordered_keys = [str(n).strip().casefold() for n in (cfg_fn() if callable(cfg_fn) else ())]
        seen_k: set[str] = set()
        for k in ordered_keys + sorted(slots.keys()):
            if k in seen_k or k not in slots:
                continue
            seen_k.add(k)
            slot = slots[k]
            st = slot.beacon.status_snapshot()
            if not self._slot_is_linked(st):
                continue
            ch_canon = links_ledger.canonical_fleet_key(
                getattr(slot, "current_fleet_channel_id", "") or ""
            ) or ""
            eligible.append((k, slot, ch_canon))

        screen_canon = links_ledger.canonical_fleet_key(
            getattr(self, "_active_chat_channel_id", "") or ""
        )
        pref_listener = str(getattr(self, "_active_chat_listener", "") or "").strip().casefold()
        chosen = ""
        if screen_canon:
            in_screen = [k for k, _s, ch in eligible if ch == screen_canon]
            if pref_listener and pref_listener in in_screen:
                chosen = pref_listener
            elif in_screen:
                chosen = in_screen[0]
        else:
            in_any_fleet = [k for k, _s, ch in eligible if ch]
            if in_any_fleet:
                chosen = in_any_fleet[0]
            elif eligible:
                chosen = eligible[0][0]

        for k, slot in slots.items():
            setter = getattr(slot.beacon, "set_want_links", None)
            if callable(setter):
                setter(k == chosen)
        self._links_requester_key = chosen
        if chosen and chosen in slots:
            slot_links = getattr(slots[chosen].beacon, "links_state", None)
            if isinstance(slot_links, dict):
                tag = str(slot_links.get("tag") or "").strip()
                canon = links_ledger.content_from_dict(slot_links)
                if tag and canon is not None:
                    screen_fid = links_ledger.parse_fleet_channel_id(
                        getattr(self, "_active_chat_channel_id", "") or ""
                    )
                    held = getattr(self, "_hub_links_payload", None)
                    held_fid = held.get("fleet") if isinstance(held, dict) else None
                    if held_fid != canon["fleet"] and (screen_fid is None or canon["fleet"] == screen_fid):
                        self._hub_links_payload = {"tag": tag, **canon}
        apply_fn = getattr(self, "_apply_hub_links_if_matching", None)
        if callable(apply_fn):
            apply_fn(post_ui=True)
        return chosen

    def _apply_hub_links_if_matching(self, *, post_ui: bool = False) -> bool:
        """Show cached FC links only when fleet matches screen fleet or no fleet chat exists."""
        payload = getattr(self, "_hub_links_payload", None)
        ct = getattr(self, "_charge_tracker", None)
        if ct is None:
            return False
        if not isinstance(payload, dict):
            was = bool(getattr(self, "_links_using_hub", False))
            self._links_using_hub = False
            if hasattr(ct, "set_room_fleet"):
                ct.set_room_fleet(None, is_writer=False)
            if was:
                self._post_ui(self._refresh_links_ui) if post_ui else self._refresh_links_ui()
            return False
        payload_fid = links_ledger.parse_fleet_channel_id(payload.get("fleet"))
        screen_fid = links_ledger.parse_fleet_channel_id(
            getattr(self, "_active_chat_channel_id", "") or ""
        )
        if payload_fid is None or (screen_fid is not None and payload_fid != screen_fid):
            was = bool(getattr(self, "_links_using_hub", False))
            self._links_using_hub = False
            if hasattr(ct, "set_room_fleet"):
                ct.set_room_fleet(None, is_writer=False)
            if was:
                self._post_ui(self._refresh_links_ui) if post_ui else self._refresh_links_ui()
            return False
        if hasattr(ct, "set_pinned_fleet"):
            ct.set_pinned_fleet(payload_fid)
        if hasattr(ct, "set_room_fleet"):
            ct.set_room_fleet(payload_fid, is_writer=False)
        changed = False
        if hasattr(ct, "take_over_hub_list"):
            changed = ct.take_over_hub_list(
                payload_fid,
                room_id="beacon",
                tag=str(payload.get("tag") or ""),
                since=int(payload["since"]),
                upto=int(payload["upto"]),
                pilots=list(payload["pilots"]),
                is_writer=False,
            )
        was = bool(getattr(self, "_links_using_hub", False))
        self._links_using_hub = True
        if changed or not was:
            self._post_ui(self._refresh_links_ui) if post_ui else self._refresh_links_ui()
        return True

    def _on_links_received(self, _pilot_key: str, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        tag = str(payload.get("tag") or "").strip()
        canon = links_ledger.content_from_dict(payload)
        if not tag or canon is None:
            return
        self._hub_links_payload = {"tag": tag, **canon}
        self._apply_hub_links_if_matching(post_ui=False)

    def _clear_links(self) -> None:
        self._links_from_backfill_only_ch = ""
        self._links_from_backfill_only_code = ""
        self._hub_links_payload = None
        self._links_using_hub = False
        if hasattr(self._charge_tracker, "set_room_fleet"):
            self._charge_tracker.set_room_fleet(None, is_writer=False)
        if isinstance(self._charge_tracker, links_ledger.LinksLedger):
            self._charge_tracker.viewer_reset()
        else:
            self._charge_tracker.clear()
        self._refresh_links_ui()

    def _refresh_links_ui(self) -> None:
        using_hub = bool(getattr(self, "_links_using_hub", False))
        lbl_fc = getattr(self, "_lbl_links_from_fc", None)
        if lbl_fc is not None:
            try:
                if using_hub:
                    payload = getattr(self, "_hub_links_payload", None)
                    upto = int(payload.get("upto") or 0) if isinstance(payload, dict) else 0
                    if upto > 0:
                        tip_text = (
                            f"Last change "
                            f"{datetime.fromtimestamp(upto, tz=timezone.utc).strftime('%H:%M')} EVE time"
                        )
                    else:
                        tip_text = "Managed by your FC"
                    update_tooltip(lbl_fc, tip_text)
                    if not lbl_fc.winfo_manager():
                        lbl_fc.pack(side=tk.LEFT, padx=(6, 0))
                else:
                    if lbl_fc.winfo_manager():
                        lbl_fc.pack_forget()
            except tk.TclError:
                pass
        btn_clear = getattr(self, "_btn_clear_links", None)
        if btn_clear is not None:
            try:
                if using_hub:
                    if btn_clear.winfo_manager():
                        btn_clear.pack_forget()
                else:
                    if not btn_clear.winfo_manager():
                        btn_clear.pack(side=tk.RIGHT)
            except tk.TclError:
                pass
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

    def _detach_and_stop_monitors_async(self, on_done=None, *, keep_gamelog: bool = False) -> None:
        """Detach current monitors on Tk thread and stop them in background (R24, S27)."""
        stop_ev = self._chat_stop
        thread = self._chat_thread
        chat_mon = self.chat_monitor
        self._chat_stop = None
        self._chat_thread = None
        self.chat_monitor = None
        if keep_gamelog:
            game_mon = None
        else:
            game_mon = self.gamelog_monitor
            self.gamelog_monitor = None
            self._preview_gamelog = None
            self._gamelog_dir_active = ""
            self._gamelog_scope_last = _GAMELOG_SCOPE_UNSET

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
        self._preview_gamelog = None
        self._gamelog_dir_active = ""
        self._gamelog_scope_last = _GAMELOG_SCOPE_UNSET
        self._stop_monitor_bundle(stop_ev, thread, chat_mon, game_mon)

    # -- Self-update (Round H: SYS-5 / NET-12) -------------------------------

    UPDATE_CHECK_INTERVAL_MS = 12 * 60 * 60 * 1000

    def _update_check_enabled(self) -> bool:
        return bool(self.config.get("update_check_enabled", True))

    def _on_update_check_toggle(self) -> None:
        self.config["update_check_enabled"] = bool(self._update_check_var.get())
        self._save_config()

    def _start_update_check(self, user_initiated: bool = False) -> None:
        if not user_initiated:
            try:
                self._update_check_after = self.root.after(
                    self.UPDATE_CHECK_INTERVAL_MS, self._start_update_check
                )
            except (tk.TclError, RuntimeError):
                return
            if not self._update_check_enabled():
                return
        try:
            threading.Thread(
                target=self._update_check_worker,
                args=(user_initiated,),
                daemon=True,
                name="pilot-update-check",
            ).start()
        except Exception:
            if user_initiated:
                self._set_update_status(
                    "Could not start the check — try again in a moment."
                )

    def _update_check_worker(self, user_initiated: bool = False) -> None:
        try:
            info = update_check.check(
                PILOT_VERSION, product=update_check.FCPILOT_PRODUCT
            )
        except Exception:
            if user_initiated:
                self._post_ui(
                    self._set_update_status,
                    "Could not reach GitHub — try again later.",
                )
            return
        self._post_ui(self._apply_update_info, info)
        if user_initiated:
            self._post_ui(self._apply_update_status, info)

    def _advertised_update_info(self, info):
        if getattr(self, "_update_install_state", "idle") != "ready":
            return info
        return getattr(self, "_update_installed_info", None) or info

    def _apply_update_info(self, info) -> None:
        info = self._advertised_update_info(info)
        link = getattr(self, "_update_link", None)
        strip = getattr(self, "_update_strip", None)
        self._last_update_info = info
        if link is None:
            return
        if info is None:
            self._update_link_url = ""
            if not self._update_link_text:
                return
            if strip is not None:
                try:
                    strip.pack_forget()
                except tk.TclError:
                    return
            self._update_link_text = ""
            return
        self._update_link_url = info.url
        installed = getattr(self, "_update_install_state", "idle") == "ready"
        dtag = update_check.display_tag(info.tag, update_check.FCPILOT_PRODUCT)
        text = (
            f"↑ {dtag} installed — restart"
            if installed
            else f"↑ {dtag} available"
        )
        if text == self._update_link_text:
            return
        try:
            link.configure(text=text)
            update_tooltip(
                link,
                f"FCToolPilot {dtag} is installed — click to restart into it."
                if installed
                else f"FCToolPilot {dtag} is available (you are running "
                     f"{PILOT_VERSION}) — click for release notes and install.",
            )
            if strip is not None and not strip.winfo_manager():
                nb = getattr(self, "_nb", None)
                if nb is not None:
                    strip.pack(fill=tk.X, before=nb)
                else:
                    strip.pack(fill=tk.X)
        except tk.TclError:
            return
        self._update_link_text = text

    def _on_update_link_click(self, _event=None) -> None:
        info = self._advertised_update_info(
            getattr(self, "_last_update_info", None)
        )
        try:
            if info is not None:
                self._open_update_dialog(info)
            else:
                self._open_release_page(getattr(self, "_update_link_url", ""))
        except Exception:
            pass

    def _open_release_page(self, url: str) -> None:
        if not url:
            return
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass

    def _update_staging_dir(self) -> str:
        if not getattr(sys, "frozen", False):
            return ""
        try:
            return os.path.join(
                os.path.dirname(sys.executable),
                update_check.FCPILOT_PRODUCT.staging_dir_name,
            )
        except Exception:
            return ""

    def _update_install_plan(self, info):
        if not getattr(sys, "frozen", False):
            return None, "Running from source — pull the repo instead."
        if getattr(info, "asset", None) is None:
            return None, (
                "This release has no installable zip attached — use the "
                "release page."
            )
        plan = self_update.make_plan(
            getattr(info, "tag", ""),
            info.asset,
            sys.executable,
            product=update_check.FCPILOT_PRODUCT,
        )
        if plan is None:
            return None, "FCToolPilot could not work out how to install this release."
        reason = self_update.preflight(plan)
        return (None, reason) if reason else (plan, "")

    def _update_block_reason(self, info) -> str:
        return self._update_install_plan(info)[1]

    def _open_update_dialog(self, info) -> None:
        dialog = getattr(self, "_update_dialog", None)
        try:
            if dialog is not None and dialog.winfo_exists():
                dialog.lift()
                dialog.focus_force()
                return
        except Exception:
            pass
        self._update_dialog = None
        idle = getattr(self, "_update_install_state", "idle") == "idle"
        info = self._advertised_update_info(info)
        try:
            self._update_dialog = UpdateDialog(
                self,
                info,
                block_reason=self._update_block_reason(info) if idle else "",
                product_name=update_check.FCPILOT_PRODUCT.name,
                current_version=PILOT_VERSION,
                product=update_check.FCPILOT_PRODUCT,
            )
        except Exception:
            self._update_dialog = None

    def _start_update_install(self, info, progress_cb, done_cb) -> bool:
        state = getattr(self, "_update_install_state", "idle")
        self._update_install_reason = ""
        if state != "idle":
            self._update_install_reason = (
                "An update is already in progress."
                if state == "installing"
                else "An update is installed — restart FCToolPilot to run it."
            )
            return False
        if getattr(self, "_update_housekeeping_busy", False):
            self._update_install_reason = (
                "Startup housekeeping is still running — try again in a moment."
            )
            return False
        plan, self._update_install_reason = self._update_install_plan(info)
        if plan is None:
            return False
        self._update_install_state = "installing"
        self._update_cancel = threading.Event()
        try:
            threading.Thread(
                target=self._update_install_worker,
                daemon=True,
                args=(plan, progress_cb, done_cb, info),
                name="pilot-update-install",
            ).start()
        except Exception:
            self._update_install_state = "idle"
            self._update_cancel = None
            self._update_install_reason = (
                "FCToolPilot could not start the download — try again in a moment."
            )
            return False
        return True

    def _update_install_worker(self, plan, progress_cb, done_cb, info=None) -> None:
        def relay(done, total):
            try:
                self._post_ui(progress_cb, done, total)
            except Exception:
                pass

        try:
            result = self_update.run_install(
                plan,
                relay,
                getattr(self, "_update_cancel", None),
                previous_version=PILOT_VERSION,
            )
        except Exception:
            result = self_update.InstallResult(
                False,
                "error",
                "The update stopped unexpectedly. Nothing was changed.",
            )
        self._post_ui(self._finish_update_install, result, done_cb, info)

    def _finish_update_install(self, result, done_cb, info=None) -> None:
        ok = bool(getattr(result, "ok", False))
        self._update_install_state = "ready" if ok else "idle"
        self._update_cancel = None
        if ok:
            self._update_installed_info = info or getattr(
                self, "_last_update_info", None
            )
            if self._update_installed_info is not None:
                try:
                    self._apply_update_info(self._update_installed_info)
                except Exception:
                    pass
        try:
            if callable(done_cb):
                done_cb(result)
        except Exception:
            pass

    def _cancel_update_install(self) -> None:
        event = getattr(self, "_update_cancel", None)
        if event is None:
            return
        try:
            event.set()
        except Exception:
            pass

    def _request_restart(self) -> None:
        self._relaunch_after_close = True
        self._on_close()

    def _set_update_status(self, text: str) -> None:
        label = getattr(self, "_update_status_label", None)
        if label is None:
            return
        try:
            label.configure(text=text)
        except tk.TclError:
            pass

    def _check_updates_now(self) -> None:
        self._set_update_status("Checking…")
        self._start_update_check(user_initiated=True)

    def _apply_update_status(self, info) -> None:
        if getattr(self, "_update_install_state", "idle") == "ready":
            installed = self._advertised_update_info(info)
            dtag = update_check.display_tag(
                getattr(installed, "tag", ""), update_check.FCPILOT_PRODUCT
            )
            self._set_update_status(
                f"{dtag} installed — restart FCToolPilot to finish."
            )
        elif info is None:
            self._set_update_status(
                f"Up to date ({PILOT_VERSION}), or GitHub unreachable."
            )
        else:
            dtag = update_check.display_tag(
                getattr(info, "tag", ""), update_check.FCPILOT_PRODUCT
            )
            self._set_update_status(
                f"{dtag} available — click the link in the header."
            )

    def _mark_update_booted(self) -> None:
        staging = self._update_staging_dir()
        if not staging:
            return
        try:
            self_update.mark_booted(
                staging, PILOT_VERSION, product=update_check.FCPILOT_PRODUCT
            )
        except Exception:
            pass

    def _start_update_housekeeping(self) -> None:
        if getattr(self, "_update_install_state", "idle") != "idle":
            return
        staging = self._update_staging_dir()
        if not staging:
            return
        self._update_housekeeping_busy = True
        try:
            threading.Thread(
                target=self._update_housekeeping_worker,
                args=(staging,),
                daemon=True,
                name="pilot-update-hk",
            ).start()
        except Exception:
            self._update_housekeeping_busy = False

    def _update_housekeeping_worker(self, staging_dir: str) -> None:
        notice = None
        try:
            notice = self_update.startup_housekeeping(
                sys.executable,
                staging_dir,
                PILOT_VERSION,
                product=update_check.FCPILOT_PRODUCT,
            )
        except Exception:
            pass
        self._post_ui(self._finish_update_housekeeping, notice)

    def _finish_update_housekeeping(self, notice) -> None:
        self._update_housekeeping_busy = False
        if notice is not None:
            self._apply_update_notice(notice)

    def _apply_update_notice(self, notice) -> None:
        text = getattr(notice, "text", "")
        if not isinstance(text, str) or not text.strip():
            return
        self._set_update_status(text)
        link = getattr(self, "_update_link", None)
        strip = getattr(self, "_update_strip", None)
        if link is None or getattr(self, "_update_link_text", ""):
            return
        short = text if len(text) <= 48 else text[:47] + "…"
        try:
            link.configure(text=short)
            update_tooltip(link, text)
            if strip is not None and not strip.winfo_manager():
                nb = getattr(self, "_nb", None)
                if nb is not None:
                    strip.pack(fill=tk.X, before=nb)
                else:
                    strip.pack(fill=tk.X)
        except tk.TclError:
            return
        self._update_link_url = update_check.RELEASES_LIST_PAGE
        self._update_link_text = short

    # -- shutdown -----------------------------------------------------------

    def shutdown(self) -> None:
        self._running = False
        for attr in ("_update_check_after", "_update_boot_after", "_update_hk_after"):
            aid = getattr(self, attr, None)
            if aid is not None and getattr(self, "root", None) is not None:
                try:
                    self.root.after_cancel(aid)
                except Exception:
                    pass
                setattr(self, attr, None)
        try:
            self._preview_flush_save_config()
        except Exception:
            pass
        try:
            amap = getattr(self, "_account_map", None)
            if amap is not None:
                amap.save()
        except Exception:
            pass
        self._close_autocomplete_dropdowns()
        cc = getattr(self, "_char_checks", None)
        if cc is not None:
            try:
                cc.stop()
            except Exception:
                pass
        for store_attr in ("_implant_toasts", "_ozone_toasts"):
            store = getattr(self, store_attr, None)
            if isinstance(store, dict):
                for toast in list(store.values()):
                    try:
                        toast.dismiss()
                    except Exception:
                        pass
                store.clear()
        for toast in list(getattr(self, "_active_fc_msg_toasts", ()) or ()):
            try:
                toast.dismiss()
            except Exception:
                pass
        if hasattr(self, "_active_fc_msg_toasts"):
            self._active_fc_msg_toasts.clear()
        timers = getattr(self, "_cyno_reset_afters", None)
        if isinstance(timers, dict):
            for k in list(timers.keys()):
                self._cancel_cyno_timer(k)
        try:
            self._ovscan_shutdown()
        except Exception:
            pass
        try:
            self._preview_teardown()
        except Exception:
            pass
        self._stop_monitors()
        # PILOT-11: signal all beacons first, then wait once with a shared 2s deadline.
        beacons: list[Any] = []
        slots = getattr(self, "_pilot_slots", None)
        if slots is not None:
            for slot in list(slots.values()):
                beacons.append(slot.beacon)
        if hasattr(self, "_idle_beacon"):
            beacons.append(self._idle_beacon)
        elif hasattr(self, "beacon"):
            beacons.append(self.beacon)
        for b in beacons:
            try:
                if callable(getattr(b, "signal_stop", None)):
                    b.signal_stop()
                else:
                    b.stop()
            except Exception:
                pass
        deadline = time.monotonic() + 2.0
        for b in beacons:
            try:
                if callable(getattr(b, "finish_stop", None)):
                    b.finish_stop(deadline)
            except Exception:
                pass
        marks = getattr(self, "_sender_marks", None)
        if marks is not None:
            try:
                marks.close_all()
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
    if getattr(sys, "frozen", False):
        try:
            if self_update.reexec_if_inherited(product=update_check.FCPILOT_PRODUCT):
                return 0
        except Exception:
            pass
    global log
    log = app_log.get_logger("pilot", filename="pilot.log")
    app_log.install_exception_hooks()
    if not single_instance.claim():
        return 0
    app = None
    try:
        app = FCToolPilotGUI()
        single_instance.publish_window(getattr(app, "root", None))
        app.run()
        return 0
    finally:
        single_instance.release()
        if (
            app is not None
            and getattr(app, "_relaunch_after_close", False)
            and getattr(sys, "frozen", False)
        ):
            try:
                import logging
                logging.shutdown()
            except Exception:
                pass
            try:
                self_update.relaunch_and_watch(
                    sys.executable, app._update_staging_dir()
                )
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
