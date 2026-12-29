"""Hub tab container (``HubTabHost``) and non-grabbing ``HubSetupDialog``.

Leaf UI module for FCTool's Hub tab. Never imports ``fc_gui``.
Obeys the FCTool modal invariant: NEVER calls ``grab_set()`` so FCPreview
click-to-switch stays responsive while Setup or the pop-out window is open.
"""
from __future__ import annotations

import ctypes
import re
import time
import tkinter as tk
from tkinter import ttk
from typing import Any, Callable

import cofc_link
import ui_helpers
from hub_telemetry_panel import HubPanelCallbacks, HubTelemetryPanel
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
)

_ROOM_RESET_STATES = frozenset({
    "closed", "left", "not_found", "auth_error", "idle",
})

_FONT = ("Consolas", 9)
_FONT_BOLD = ("Consolas", 9, "bold")
_GEOM_RE = re.compile(r"^(\d+)x(\d+)(?:\+(-?\d+)|([-+]\d+))(?:\+(-?\d+)|([-+]\d+))$")
_STALE_SNAPSHOT_S = 30.0
_POPOUT_MIN_W = 760
_POPOUT_MIN_H = 560
_POPOUT_DEFAULT_W = 960
_POPOUT_DEFAULT_H = 700
_POPOUT_TITLE = "FCTool Hub - Live Fleet Telemetry"


def format_cofc_invite(room_id: str, secret: str) -> str:
    """Format a copyable one-string co-FC invite (``"<room_id> <secret>"``)."""
    rid = str(room_id or "").strip()
    sec = str(secret or "").strip()
    if not rid or not sec:
        return ""
    return f"{rid} {sec}"


def parse_cofc_invite(raw_room: str, raw_secret: str = "") -> tuple[str, str]:
    """Parse a pasted co-FC invite (space or ``:`` separated) or manual ID+secret."""
    room_in = str(raw_room or "").strip()
    sec_in = str(raw_secret or "").strip()
    if not room_in:
        return ("", sec_in)
    m = re.match(r"^([^\s:]+)(?:\s*:\s*|\s+)(\S.*)$", room_in)
    if m:
        return (m.group(1).strip(), m.group(2).strip())
    return (room_in, sec_in)


def _virtual_screen_rect(root: tk.Misc) -> tuple[int, int, int, int]:
    """Return ``(vx, vy, vw, vh)`` covering all monitors, with safe fallback."""
    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        vw = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
        vh = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
        if vw > 0 and vh > 0:
            return (vx, vy, vw, vh)
    except Exception:
        pass
    try:
        sw = int(root.winfo_screenwidth())
        sh = int(root.winfo_screenheight())
        if sw > 0 and sh > 0:
            return (0, 0, sw, sh)
    except Exception:
        pass
    return (0, 0, 1920, 1080)


def _parse_geometry(geom: str) -> tuple[int, int, int, int] | None:
    m = _GEOM_RE.match(str(geom or "").strip())
    if not m:
        return None
    try:
        w = int(m.group(1))
        h = int(m.group(2))
        x = int(m.group(3) if m.group(3) is not None else m.group(4))
        y = int(m.group(5) if m.group(5) is not None else m.group(6))
    except ValueError:
        return None
    if w <= 0 or h <= 0:
        return None
    return (w, h, x, y)


def _clamp_geometry(geom: str, root: tk.Misc) -> str | None:
    """Validate and clamp ``WxH+X+Y`` to visible virtual screen bounds."""
    parsed = _parse_geometry(geom)
    if parsed is None:
        return None
    w, h, x, y = parsed
    vx, vy, vw, vh = _virtual_screen_rect(root)
    w = max(_POPOUT_MIN_W, min(w, max(_POPOUT_MIN_W, vw)))
    h = max(_POPOUT_MIN_H, min(h, max(_POPOUT_MIN_H, vh)))
    # Clamp the whole window onto the visible virtual screen.
    max_x = max(vx, vx + vw - w)
    max_y = max(vy, vy + vh - h)
    x = max(vx, min(x, max_x))
    y = max(vy, min(y, max_y))
    return f"{w}x{h}+{x}+{y}"


class HubSetupDialog:
    """Non-grabbing setup/join dialog for FCToolHub connection settings."""

    def __init__(
        self,
        parent: tk.Misc,
        callbacks: HubPanelCallbacks,
        *,
        room_meta: dict[str, Any] | None = None,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self._cb = callbacks
        self._on_close_cb = on_close
        self._room_meta: dict[str, Any] = dict(room_meta or {})
        self._show_token = False
        self._show_cofc_secret = False
        self._parsing_invite = False
        self._join_room_trace_id: str | None = None
        self._me_probe_gen = 0
        self._fc_keys_me_info: dict[str, Any] | None = None
        self._fc_keys_visible = False

        win = tk.Toplevel(parent)
        self.win = win
        win.title("Hub Setup")
        win.resizable(False, False)
        win.configure(bg=BG_DARK)
        try:
            win.transient(parent)
        except tk.TclError:
            pass
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda _e: self.close())

        box = tk.Frame(
            win, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        box.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        row1 = tk.Frame(box, bg=BG_PANEL)
        row1.pack(fill=tk.X, padx=10, pady=(10, 4))
        tk.Label(row1, text="Hub URL:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL,
                 width=12, anchor="w").pack(side=tk.LEFT)
        self._url_var = tk.StringVar()
        tk.Entry(row1, textvariable=self._url_var, font=_FONT, bg=BG_ENTRY,
                 fg=FG_WHITE, insertbackground=FG_WHITE, width=38,
                 relief=tk.RIDGE, bd=1).pack(side=tk.LEFT, padx=(0, 12))

        tk.Label(row1, text="Prefix:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._prefix_var = tk.StringVar()
        tk.Entry(row1, textvariable=self._prefix_var, font=_FONT, bg=BG_ENTRY,
                 fg=FG_WHITE, insertbackground=FG_WHITE, width=6,
                 relief=tk.RIDGE, bd=1).pack(side=tk.LEFT, padx=(4, 12))

        tk.Label(row1, text="TiDi:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._tidi_var = tk.StringVar(value="1.0")
        tidi_cb = ttk.Combobox(
            row1, textvariable=self._tidi_var, state="readonly", width=5,
            values=("1.0", "0.9", "0.8", "0.7", "0.6", "0.5", "0.4", "0.3", "0.2", "0.1"),
        )
        tidi_cb.pack(side=tk.LEFT, padx=(4, 0))
        tidi_cb.bind("<<ComboboxSelected>>", self._on_tidi_change)

        row2 = tk.Frame(box, bg=BG_PANEL)
        row2.pack(fill=tk.X, padx=10, pady=4)
        tk.Label(row2, text="Org FC Key:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL,
                 width=12, anchor="w").pack(side=tk.LEFT)
        self._token_var = tk.StringVar()
        self._token_entry = tk.Entry(
            row2, textvariable=self._token_var, font=_FONT, bg=BG_ENTRY,
            fg=FG_WHITE, insertbackground=FG_WHITE, width=34, show="*",
            relief=tk.RIDGE, bd=1,
        )
        self._token_entry.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row2, text="Show", style="Dark.TButton",
                   command=self._toggle_token_vis).pack(side=tk.LEFT)

        row2b = tk.Frame(box, bg=BG_PANEL)
        row2b.pack(fill=tk.X, padx=10, pady=4)
        tk.Label(row2b, text="Join Room:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL,
                 width=12, anchor="w").pack(side=tk.LEFT)
        self._join_room_var = tk.StringVar()
        self._join_room_trace_id = self._join_room_var.trace_add(
            "write", self._on_join_room_changed
        )
        tk.Entry(row2b, textvariable=self._join_room_var, font=_FONT, bg=BG_ENTRY,
                 fg=FG_WHITE, insertbackground=FG_WHITE, width=16,
                 relief=tk.RIDGE, bd=1).pack(side=tk.LEFT, padx=(0, 12))

        tk.Label(row2b, text="Co-FC invite:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._cofc_secret_var = tk.StringVar()
        self._cofc_secret_entry = tk.Entry(
            row2b, textvariable=self._cofc_secret_var, font=_FONT, bg=BG_ENTRY,
            fg=FG_WHITE, insertbackground=FG_WHITE, width=20, show="*",
            relief=tk.RIDGE, bd=1,
        )
        self._cofc_secret_entry.pack(side=tk.LEFT, padx=(4, 6))
        ttk.Button(row2b, text="Show", style="Dark.TButton",
                   command=self._toggle_cofc_vis).pack(side=tk.LEFT, padx=(0, 6))
        tk.Label(row2b, text="(from the other FC)", font=_FONT, fg=FG_DIM,
                 bg=BG_PANEL).pack(side=tk.LEFT)

        row_rid = tk.Frame(box, bg=BG_PANEL)
        row_rid.pack(fill=tk.X, padx=10, pady=(0, 2))
        tk.Label(row_rid, text="", width=12, bg=BG_PANEL).pack(side=tk.LEFT)
        self._room_id_lbl = tk.Label(
            row_rid, text="Room ID: --", font=("Consolas", 8), fg=FG_DIM,
            bg=BG_PANEL, anchor="w",
        )
        self._room_id_lbl.pack(side=tk.LEFT)

        row3 = tk.Frame(box, bg=BG_PANEL)
        row3.pack(fill=tk.X, padx=10, pady=6)
        self._auto_room_var = tk.BooleanVar()
        self._auto_motd_var = tk.BooleanVar()
        self._cofc_auto_link_var = tk.BooleanVar(value=True)
        self._toasts_var = tk.BooleanVar()
        for txt, var in (
            ("Auto-create room on fleet", self._auto_room_var),
            ("Auto-embed code in MOTD", self._auto_motd_var),
        ):
            tk.Checkbutton(
                row3, text=txt, variable=var, command=self._save_settings,
                font=_FONT, fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                activebackground=BG_PANEL, activeforeground=FG_TEXT,
            ).pack(side=tk.LEFT, padx=(0, 12))

        row3b = tk.Frame(box, bg=BG_PANEL)
        row3b.pack(fill=tk.X, padx=10, pady=(0, 4))
        tk.Checkbutton(
            row3b, text="Link me as co-FC by itself",
            variable=self._cofc_auto_link_var, command=self._save_settings,
            font=_FONT, fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
            activebackground=BG_PANEL, activeforeground=FG_TEXT,
        ).pack(side=tk.LEFT, padx=(0, 10))
        tk.Label(
            row3b, text=cofc_link.PRIVACY_NOTE, font=("Consolas", 8),
            fg=FG_DIM, bg=BG_PANEL, anchor="w", justify="left", wraplength=440,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        row3c = tk.Frame(box, bg=BG_PANEL)
        row3c.pack(fill=tk.X, padx=10, pady=(0, 4))
        tk.Label(
            row3c, text="Co-FCs may control my fleet:", font=_FONT,
            fg=FG_TEXT, bg=BG_PANEL, anchor="w",
        ).pack(side=tk.LEFT, padx=(0, 6))
        self._fleet_ctrl_mode_labels = {
            "nobody": "Nobody",
            "keys": "FCs with their own key",
            "all": "All Co-FCs",
        }
        self._fleet_ctrl_label_to_mode = {v: k for k, v in self._fleet_ctrl_mode_labels.items()}
        self._fleet_ctrl_mode_var = tk.StringVar(value=self._fleet_ctrl_mode_labels["keys"])
        self._fleet_ctrl_paused = False
        self._fleet_ctrl_combo = ttk.Combobox(
            row3c,
            textvariable=self._fleet_ctrl_mode_var,
            state="readonly",
            width=24,
            values=tuple(self._fleet_ctrl_mode_labels[k] for k in ("nobody", "keys", "all")),
        )
        self._fleet_ctrl_combo.pack(side=tk.LEFT, padx=(0, 8))
        self._fleet_ctrl_combo.bind("<<ComboboxSelected>>", self._on_fleet_ctrl_mode_change)
        self._btn_fleet_ctrl_pause = ttk.Button(
            row3c,
            text="Pause",
            style="Dark.TButton",
            command=self._on_fleet_ctrl_pause_toggle,
            state=tk.DISABLED,
        )
        self._btn_fleet_ctrl_pause.pack(side=tk.LEFT)

        row4 = tk.Frame(box, bg=BG_PANEL)
        row4.pack(fill=tk.X, padx=10, pady=(4, 4))
        ttk.Button(row4, text="Save", style="Dark.TButton",
                   command=self._save_settings).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row4, text="Start / Join", style="Dark.TButton",
                   command=self._on_start_join).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row4, text="Copy co-FC invite", style="Dark.TButton",
                   command=self._on_copy_fc_code).pack(side=tk.LEFT, padx=(0, 6))
        self._btn_rotate_secret = ttk.Button(
            row4, text="New co-FC code", style="Dark.TButton",
            command=self._on_rotate_secret,
        )
        self._btn_rotate_secret.pack(side=tk.LEFT, padx=(0, 6))
        self._btn_fc_keys = ttk.Button(
            row4, text="FC keys...", style="Dark.TButton",
            command=self._on_open_fc_keys,
        )
        self._btn_close = ttk.Button(row4, text="Close", style="Dark.TButton",
                   command=self.close)
        self._btn_close.pack(side=tk.RIGHT)

        row5 = tk.Frame(box, bg=BG_PANEL)
        row5.pack(fill=tk.X, padx=10, pady=(2, 8))
        self._msg_lbl = tk.Label(
            row5, text="", font=_FONT, fg=FG_DIM, bg=BG_PANEL,
            anchor="w", justify="left", wraplength=640,
        )
        self._msg_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.refresh_from_cfg()
        self.update_room_meta(self._room_meta)
        ui_helpers.center_over(self.win, parent)

    def exists(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def bring_to_front(self) -> None:
        if not self.exists():
            return
        try:
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
        except tk.TclError:
            pass

    def close(self) -> None:
        tid = getattr(self, "_join_room_trace_id", None)
        if tid is not None:
            self._join_room_trace_id = None
            try:
                self._join_room_var.trace_remove("write", tid)
            except tk.TclError:
                pass
        try:
            if self.exists():
                self.win.destroy()
        except tk.TclError:
            pass
        if self._on_close_cb is not None:
            try:
                self._on_close_cb()
            except Exception:
                pass

    def _apply_cfg_vars(self, cfg: dict[str, Any]) -> None:
        self._url_var.set(str(cfg.get("url") or ""))
        self._token_var.set(str(cfg.get("fc_api_key") or ""))
        self._prefix_var.set(str(cfg.get("motd_prefix") or "MC"))
        self._auto_room_var.set(bool(cfg.get("auto_create_room", True)))
        self._auto_motd_var.set(bool(cfg.get("auto_embed_motd", True)))
        self._cofc_auto_link_var.set(bool(cfg.get("cofc_auto_link", True)))
        self._toasts_var.set(bool(cfg.get("toasts_enabled", False)))
        raw_fc = cfg.get("fleet_controls")
        mode = str(raw_fc.get("mode") if isinstance(raw_fc, dict) else "keys").strip().lower()
        if mode not in self._fleet_ctrl_mode_labels:
            mode = "keys"
        self._fleet_ctrl_mode_var.set(self._fleet_ctrl_mode_labels[mode])
        get_fc = getattr(self._cb, "get_fleet_controls", None)
        if callable(get_fc):
            try:
                cur_fc = get_fc() or {}
                self.update_fleet_controls(cur_fc)
            except Exception:
                pass

    def refresh_from_cfg(self) -> None:
        if not self.exists():
            return
        self._apply_cfg_vars(dict(self._cb.get_cfg() or {}))
        self._refresh_fc_keys_button()

    def _refresh_fc_keys_button(self) -> None:
        if not self.exists():
            return
        self._me_probe_gen += 1
        gen = self._me_probe_gen
        self._fc_keys_me_info = None
        if self._fc_keys_visible:
            try:
                self._btn_fc_keys.pack_forget()
            except tk.TclError:
                pass
            self._fc_keys_visible = False
        probe = getattr(self._cb, "probe_hub_me", None)
        if probe is None:
            return
        probe(lambda info, _g=gen: self._apply_fc_keys_me(_g, info))

    def _apply_fc_keys_me(self, gen: int, info: dict[str, Any] | None) -> None:
        if gen != self._me_probe_gen or not self.exists():
            return
        if not isinstance(info, dict):
            return
        role = str(info.get("role") or "").strip().lower()
        feats = info.get("features")
        has_keys = (role == "admin") and isinstance(feats, (list, tuple, set)) and ("fc_keys" in feats)
        has_list = isinstance(feats, (list, tuple, set)) and ("fc_list_store" in feats)
        if not has_keys and not has_list:
            return
        self._fc_keys_me_info = dict(info)
        try:
            self._btn_fc_keys.configure(text=("FC keys..." if has_keys else "FC list..."))
        except tk.TclError:
            pass
        if not self._fc_keys_visible:
            try:
                self._btn_fc_keys.pack(side=tk.LEFT, padx=(0, 6), before=self._btn_close)
                self._fc_keys_visible = True
            except tk.TclError:
                pass

    def _on_open_fc_keys(self) -> None:
        opener = getattr(self._cb, "open_fc_keys", None)
        info = self._fc_keys_me_info
        if opener is None or not isinstance(info, dict):
            return
        opener(self.win, dict(info))

    def set_tidi(self, value: float) -> None:
        if not self.exists():
            return
        try:
            self._tidi_var.set(f"{float(value):.1f}")
        except (TypeError, ValueError, tk.TclError):
            pass

    def update_room_meta(self, meta: dict[str, Any] | None) -> None:
        self._room_meta = dict(meta or {})
        if not self.exists():
            return
        rid = str(self._room_meta.get("room_id") or "").strip()
        try:
            self._room_id_lbl.configure(text=f"Room ID: {rid}" if rid else "Room ID: --")
        except tk.TclError:
            pass
        can_rotate = (
            bool(self._room_meta.get("room_id"))
            and bool(self._room_meta.get("is_owner"))
            and not bool(
                self._room_meta.get("is_cofc_secret")
                or self._room_meta.get("is_cofc_session")
            )
        )
        try:
            self._btn_rotate_secret.configure(
                state=(tk.NORMAL if can_rotate else tk.DISABLED)
            )
        except tk.TclError:
            pass
        try:
            self._btn_fleet_ctrl_pause.configure(
                state=(tk.NORMAL if can_rotate else tk.DISABLED)
            )
        except tk.TclError:
            pass

    def update_fleet_controls(self, controls: dict[str, Any] | None) -> None:
        if not self.exists() or not isinstance(controls, dict):
            return
        mode = str(controls.get("mode") or "keys").strip().lower()
        if mode in self._fleet_ctrl_mode_labels:
            try:
                self._fleet_ctrl_mode_var.set(self._fleet_ctrl_mode_labels[mode])
            except tk.TclError:
                pass
        self._fleet_ctrl_paused = bool(controls.get("paused", False))
        try:
            self._btn_fleet_ctrl_pause.configure(
                text=("Resume" if self._fleet_ctrl_paused else "Pause")
            )
        except tk.TclError:
            pass

    def _on_fleet_ctrl_mode_change(self, _event: Any = None) -> None:
        mode = self._fleet_ctrl_label_to_mode.get(self._fleet_ctrl_mode_var.get(), "keys")
        setter = getattr(self._cb, "set_fleet_controls", None)
        if callable(setter):
            setter(mode, None)
        else:
            self._save_settings()

    def _on_fleet_ctrl_pause_toggle(self) -> None:
        target = not bool(self._fleet_ctrl_paused)
        setter = getattr(self._cb, "set_fleet_controls", None)
        if callable(setter):
            setter(None, target)
            self._fleet_ctrl_paused = target
            try:
                self._btn_fleet_ctrl_pause.configure(
                    text=("Resume" if target else "Pause")
                )
            except tk.TclError:
                pass

    def set_message(self, text: str, color: str = FG_DIM) -> None:
        if not self.exists():
            return
        if color in (FG_RED, FG_ORANGE):
            self._msg_error_seen = True
        try:
            self._msg_lbl.configure(text=str(text or ""), fg=color)
        except tk.TclError:
            pass

    def _toggle_token_vis(self) -> None:
        self._show_token = not self._show_token
        self._token_entry.configure(show="" if self._show_token else "*")

    def _toggle_cofc_vis(self) -> None:
        self._show_cofc_secret = not self._show_cofc_secret
        self._cofc_secret_entry.configure(show="" if self._show_cofc_secret else "*")

    def _save_settings(self) -> None:
        raw_prefix = "".join(
            ch for ch in self._prefix_var.get().strip().upper() if ch.isalnum()
        )[:8]
        self._msg_error_seen = False
        self.set_message("", FG_DIM)
        self._cb.save_cfg({
            "url": self._url_var.get().strip(),
            "fc_api_key": self._token_var.get().strip(),
            "motd_prefix": (raw_prefix or "MC"),
            "auto_create_room": bool(self._auto_room_var.get()),
            "auto_embed_motd": bool(self._auto_motd_var.get()),
            "cofc_auto_link": bool(self._cofc_auto_link_var.get()),
            "toasts_enabled": bool(self._toasts_var.get()),
            "fleet_controls": {
                "mode": self._fleet_ctrl_label_to_mode.get(self._fleet_ctrl_mode_var.get(), "keys"),
                "paused": False,
            },
        })
        if self.exists() and not getattr(self, "_msg_error_seen", False) and not self._msg_lbl.cget("text"):
            self.set_message("Saved.", FG_GREEN)
        self._refresh_fc_keys_button()

    def _on_join_room_changed(self, *_args: Any) -> None:
        if self._parsing_invite:
            return
        raw = self._join_room_var.get()
        rid, sec = parse_cofc_invite(raw, "")
        if rid and sec and rid != raw.strip():
            self._parsing_invite = True
            try:
                self._join_room_var.set(rid)
                self._cofc_secret_var.set(sec)
            finally:
                self._parsing_invite = False

    def _on_start_join(self) -> None:
        self._save_settings()
        raw_rid = self._join_room_var.get()
        raw_sec = self._cofc_secret_var.get()
        rid, cofc_secret = parse_cofc_invite(raw_rid, raw_sec)
        if rid and cofc_secret and rid != raw_rid.strip():
            self._parsing_invite = True
            try:
                self._join_room_var.set(rid)
                self._cofc_secret_var.set(cofc_secret)
            finally:
                self._parsing_invite = False
        if not rid:
            cofc_secret = ""
        self._cb.start_room(rid, cofc_secret)

    def _on_tidi_change(self, _event: Any = None) -> None:
        try:
            self._cb.set_tidi(float(self._tidi_var.get()))
        except ValueError:
            pass

    def _on_copy_fc_code(self) -> None:
        rid = str(self._room_meta.get("room_id") or "").strip()
        code = str(self._room_meta.get("fc_code") or "").strip()
        invite = format_cofc_invite(rid, code)
        if invite:
            self._cb.copy_text(invite)
            self.set_message("Copied co-FC invite (room ID + secret).", FG_GREEN)
        elif self._room_meta.get("_fc_code_needs_rotate") or self._room_meta.get("is_owner"):
            self.set_message("Click New co-FC code.", FG_ORANGE)
        else:
            self.set_message("No co-FC invite (only shown to room creator).", FG_ORANGE)

    def _on_rotate_secret(self) -> None:
        if self._cb.rotate_secret is not None:
            self._cb.rotate_secret()


class HubTabHost:
    """Owns the Hub notebook tab, optional pop-out Toplevel, and Setup dialog.

    Guarantees at most ONE active ``HubTelemetryPanel`` instance exists at a
    time (embedded in ``self.tab_frame`` OR inside ``self._popout_win``).
    """

    def __init__(
        self,
        notebook: ttk.Notebook,
        root: tk.Misc,
        *,
        callbacks_factory: Callable[..., HubPanelCallbacks],
        get_cfg: Callable[[], dict[str, Any]],
        save_popout_cfg: Callable[[bool, str], None],
        is_enabled: Callable[[], bool],
        hydrate_panel: Callable[[HubTelemetryPanel], None] | None = None,
    ) -> None:
        self._notebook = notebook
        self._root = root
        self._callbacks_factory = callbacks_factory
        self._get_cfg = get_cfg
        self._save_popout_cfg = save_popout_cfg
        self._is_enabled = is_enabled
        self._hydrate_panel = hydrate_panel

        self.tab_frame = tk.Frame(notebook, bg=BG_DARK)
        notebook.add(self.tab_frame, text="  Hub  ")

        self._panel: HubTelemetryPanel | None = None
        self._popout_win: tk.Toplevel | None = None
        self._popout_geom_after: str | None = None
        self._placeholder_frame: tk.Frame | None = None
        self._setup_dlg: HubSetupDialog | None = None
        self._is_hidden = False
        self._tab_visible = False
        self._pending_snapshot: dict[str, Any] | None = None
        self._pending_snapshot_ts: float = 0.0
        self._pending_snapshot_dirty = False
        self._snapshot_draw_count = 0
        self._last_room_meta: dict[str, Any] = {}
        self._last_state = "idle"
        self._last_message: tuple[str, str] = ("", FG_DIM)
        self._last_own_fleet = False
        self._last_draft: dict[str, Any] = {}
        self._last_fit_compliance: dict[str, Any] | None = None
        self._last_fit_compliance_click: Callable[[], Any] | None = None

    # -- properties ---------------------------------------------------------

    @property
    def active_panel(self) -> HubTelemetryPanel | None:
        if self._panel is not None and self._panel.exists():
            return self._panel
        return None

    @property
    def is_popped_out(self) -> bool:
        win = self._popout_win
        if win is None:
            return False
        try:
            return bool(win.winfo_exists())
        except tk.TclError:
            return False

    @property
    def _msg_lbl(self) -> tk.Label | None:
        p = self.active_panel
        return getattr(p, "_msg_lbl", None) if p is not None else None

    @property
    def _lbl_beacons(self) -> tk.Label | None:
        p = self.active_panel
        return getattr(p, "_lbl_beacons", None) if p is not None else None

    def exists(self) -> bool:
        if self._is_hidden or not self._is_enabled():
            return False
        try:
            if not bool(self.tab_frame.winfo_exists()):
                return False
        except tk.TclError:
            return False
        return True

    # -- lifecycle ----------------------------------------------------------

    def initialize(self) -> None:
        """Apply initial enabled/hidden state and optional popped-out restore."""
        if not self._is_enabled():
            self._hide_tab_only()
            return
        cfg = dict(self._get_cfg() or {})
        if bool(cfg.get("popped_out", False)):
            self.pop_out(persist=False)
        else:
            self._build_embedded_panel()

    def _hide_tab_only(self) -> None:
        self._tab_visible = False
        if not self._is_hidden:
            try:
                self._notebook.hide(self.tab_frame)
            except tk.TclError:
                pass
            self._is_hidden = True

    def _show_tab_only(self) -> None:
        if self._is_hidden:
            try:
                self._notebook.add(self.tab_frame)
            except tk.TclError:
                pass
            self._is_hidden = False

    def _make_callbacks(self) -> HubPanelCallbacks:
        return self._callbacks_factory(on_close=lambda: None)

    def _clear_placeholder(self) -> None:
        pf = self._placeholder_frame
        self._placeholder_frame = None
        if pf is not None:
            try:
                if pf.winfo_exists():
                    pf.destroy()
            except tk.TclError:
                pass

    def _show_placeholder(self) -> None:
        self._clear_placeholder()
        pf = tk.Frame(self.tab_frame, bg=BG_DARK)
        pf.pack(fill=tk.BOTH, expand=True)
        inner = tk.Frame(pf, bg=BG_DARK)
        inner.place(relx=0.5, rely=0.5, anchor="center")
        tk.Label(
            inner,
            text="The hub is in its own window.",
            font=("Consolas", 11, "bold"),
            fg=FG_TEXT,
            bg=BG_DARK,
        ).pack(pady=(0, 10))
        ttk.Button(
            inner,
            text="Bring it back",
            style="Dark.TButton",
            command=self.bring_back,
        ).pack()
        self._placeholder_frame = pf

    def _destroy_panel(self) -> None:
        p = self._panel
        self._panel = None
        if p is not None:
            try:
                p.close()
            except Exception:
                pass

    def _can_apply_pending_snapshot(self) -> bool:
        if self._pending_snapshot is None:
            return False
        if self._last_state != "connected":
            return False
        if (time.monotonic() - self._pending_snapshot_ts) > _STALE_SNAPSHOT_S:
            return False
        return True

    def _hydrate_new_panel(self, panel: HubTelemetryPanel) -> None:
        if self._hydrate_panel is not None:
            self._hydrate_panel(panel)
            # Replay cached message ONLY if hydrate_panel left _msg_lbl blank,
            # so authoritative warnings (e.g. unreadable key) are never clobbered.
            cur_msg = ""
            try:
                cur_msg = str(panel._msg_lbl.cget("text") or "")
            except Exception:
                cur_msg = ""
            if not cur_msg and self._last_message[0]:
                panel.set_message(self._last_message[0], self._last_message[1])
        else:
            if self._last_room_meta:
                panel.update_room_meta(self._last_room_meta, self._last_state)
            if self._last_own_fleet:
                panel.set_own_fleet_banner(True)
            if self._pending_snapshot is not None:
                if self.is_popped_out or self._tab_visible:
                    self._pending_snapshot_dirty = False
                    if self._can_apply_pending_snapshot():
                        self._snapshot_draw_count += 1
                        panel.update_snapshot(self._pending_snapshot)
                else:
                    self._pending_snapshot_dirty = True
            if self._last_message[0]:
                panel.set_message(self._last_message[0], self._last_message[1])
        if self._last_draft:
            panel.restore_draft_state(self._last_draft)
        if self._last_fit_compliance is not None:
            panel.set_fit_compliance(
                self._last_fit_compliance,
                on_click=self._last_fit_compliance_click,
            )

    def _build_embedded_panel(self) -> HubTelemetryPanel:
        self._clear_placeholder()
        self._destroy_panel()
        panel = HubTelemetryPanel(
            self._root,
            self._make_callbacks(),
            container=self.tab_frame,
            mode="tab",
        )
        self._panel = panel
        self._hydrate_new_panel(panel)
        return panel

    def _current_popout_geometry(self) -> str:
        win = self._popout_win
        if win is None:
            return ""
        try:
            if not win.winfo_exists():
                return ""
            w = int(win.winfo_width())
            h = int(win.winfo_height())
            x = int(win.winfo_x())
            y = int(win.winfo_y())
            if w > 1 and h > 1:
                return f"{w}x{h}+{x}+{y}"
            return str(win.geometry() or "")
        except tk.TclError:
            return ""

    def _cancel_popout_geom_timer(self) -> None:
        aid = self._popout_geom_after
        self._popout_geom_after = None
        if aid is not None:
            try:
                self._root.after_cancel(aid)
            except tk.TclError:
                pass

    def _schedule_save_popout_geometry(self, event: Any = None) -> None:
        if event is not None and event.widget is not self._popout_win:
            return
        if not self.is_popped_out:
            return
        self._cancel_popout_geom_timer()
        try:
            self._popout_geom_after = self._root.after(
                300, self._flush_popout_geometry
            )
        except tk.TclError:
            self._popout_geom_after = None

    def _flush_popout_geometry(self) -> None:
        self._popout_geom_after = None
        if not self.is_popped_out:
            return
        geom = self._current_popout_geometry()
        if geom:
            try:
                self._save_popout_cfg(True, geom)
            except Exception:
                pass

    def pop_out(self, *, persist: bool = True) -> None:
        if not self._is_enabled():
            return
        if self.is_popped_out:
            try:
                assert self._popout_win is not None
                self._popout_win.deiconify()
                self._popout_win.lift()
                self._popout_win.focus_force()
            except tk.TclError:
                pass
            return
        if self._panel is not None and self._panel.exists():
            try:
                self._last_draft = self._panel.capture_draft_state()
            except Exception:
                pass
        self._destroy_panel()
        self._show_placeholder()

        win = tk.Toplevel(self._root)
        self._popout_win = win
        win.title(_POPOUT_TITLE)
        win.minsize(_POPOUT_MIN_W, _POPOUT_MIN_H)
        win.configure(bg=BG_DARK)
        win.protocol("WM_DELETE_WINDOW", self.bring_back)
        win.bind("<Escape>", lambda _e: self.bring_back())

        cfg = dict(self._get_cfg() or {})
        saved_geom = _clamp_geometry(str(cfg.get("popout_geometry") or ""), self._root)
        if saved_geom:
            try:
                win.geometry(saved_geom)
            except tk.TclError:
                win.geometry(f"{_POPOUT_DEFAULT_W}x{_POPOUT_DEFAULT_H}")
                ui_helpers.center_over(win, self._root)
        else:
            win.geometry(f"{_POPOUT_DEFAULT_W}x{_POPOUT_DEFAULT_H}")
            ui_helpers.center_over(win, self._root)

        panel = HubTelemetryPanel(
            win,
            self._make_callbacks(),
            container=win,
            mode="popout",
        )
        self._panel = panel
        self._hydrate_new_panel(panel)
        win.bind("<Configure>", self._schedule_save_popout_geometry)

        if persist:
            geom = self._current_popout_geometry() or saved_geom or ""
            try:
                self._save_popout_cfg(True, geom)
            except Exception:
                pass

    def bring_back(self, *, persist: bool = True) -> None:
        if not self.is_popped_out:
            return
        if self._panel is not None and self._panel.exists():
            try:
                self._last_draft = self._panel.capture_draft_state()
            except Exception:
                pass
        self._cancel_popout_geom_timer()
        geom = self._current_popout_geometry()
        self._destroy_panel()
        win = self._popout_win
        self._popout_win = None
        if win is not None:
            try:
                if win.winfo_exists():
                    win.destroy()
            except tk.TclError:
                pass
        if persist:
            try:
                self._save_popout_cfg(False, geom)
            except Exception:
                pass
        if self._is_enabled():
            self._build_embedded_panel()

    def _close_setup(self) -> None:
        dlg = self._setup_dlg
        self._setup_dlg = None
        if dlg is not None:
            try:
                dlg.close()
            except Exception:
                pass

    def open_setup(self) -> None:
        if not self._is_enabled():
            return
        dlg = self._setup_dlg
        if dlg is not None and dlg.exists():
            dlg.refresh_from_cfg()
            dlg.update_room_meta(self._last_room_meta)
            dlg.bring_to_front()
            return
        parent: tk.Misc = self._popout_win if self.is_popped_out and self._popout_win is not None else self._root
        self._setup_dlg = HubSetupDialog(
            parent,
            self._make_callbacks(),
            room_meta=self._last_room_meta,
            on_close=lambda: setattr(self, "_setup_dlg", None),
        )

    def bring_to_front(self) -> None:
        """Select the Hub tab (or lift pop-out). Never unhides a disabled tab."""
        if not self._is_enabled() or self._is_hidden:
            return
        if self.is_popped_out:
            try:
                assert self._popout_win is not None
                self._popout_win.deiconify()
                self._popout_win.lift()
                self._popout_win.focus_force()
            except tk.TclError:
                pass
            return
        if self._panel is None or not self._panel.exists():
            self._build_embedded_panel()
        try:
            self._notebook.select(self.tab_frame)
        except tk.TclError:
            pass
        self.on_tab_shown()

    def on_tab_shown(self) -> None:
        self._tab_visible = True
        p = self.active_panel
        if p is not None and not self.is_popped_out and self._pending_snapshot_dirty:
            snap = self._pending_snapshot
            self._pending_snapshot_dirty = False
            if self._can_apply_pending_snapshot():
                self._snapshot_draw_count += 1
                p.update_snapshot(snap)

    def on_tab_hidden(self) -> None:
        self._tab_visible = False

    def set_enabled(self, enabled: bool, *, prefer_embedded: bool = False) -> None:
        if enabled:
            self._show_tab_only()
            if prefer_embedded:
                if self.is_popped_out:
                    self.bring_back(persist=False)
                elif self._panel is None or not self._panel.exists():
                    self._build_embedded_panel()
            elif not self.is_popped_out and (self._panel is None or not self._panel.exists()):
                cfg = dict(self._get_cfg() or {})
                if bool(cfg.get("popped_out", False)):
                    self.pop_out(persist=False)
                else:
                    self._build_embedded_panel()
        else:
            # Preserve saved popped_out preference and geometry while closing UI.
            self._cancel_popout_geom_timer()
            if self.is_popped_out:
                geom = self._current_popout_geometry()
                if geom:
                    try:
                        self._save_popout_cfg(True, geom)
                    except Exception:
                        pass
            self._close_setup()
            if self._panel is not None and self._panel.exists():
                try:
                    self._last_draft = self._panel.capture_draft_state()
                except Exception:
                    pass
            self._destroy_panel()
            win = self._popout_win
            self._popout_win = None
            if win is not None:
                try:
                    if win.winfo_exists():
                        win.destroy()
                except tk.TclError:
                    pass
            self._clear_placeholder()
            self._hide_tab_only()

    def close(self) -> None:
        """Tear down transient Setup / pop-out UI without leaving the room."""
        self._close_setup()
        if self.is_popped_out:
            self.bring_back()

    def shutdown(self) -> None:
        """Clean app exit: save pop-out geometry without clearing popped_out."""
        self._cancel_popout_geom_timer()
        if self.is_popped_out:
            geom = self._current_popout_geometry()
            if geom:
                try:
                    self._save_popout_cfg(True, geom)
                except Exception:
                    pass
        self._close_setup()
        self._destroy_panel()
        win = self._popout_win
        self._popout_win = None
        if win is not None:
            try:
                if win.winfo_exists():
                    win.destroy()
            except tk.TclError:
                pass
        self._clear_placeholder()

    # -- HubTelemetryPanel proxy API ----------------------------------------

    def clear_snapshot(self) -> None:
        self._pending_snapshot = None
        self._pending_snapshot_ts = 0.0
        self._pending_snapshot_dirty = False

    def set_setup_message(self, text: str, color: str = FG_DIM) -> None:
        dlg = self._setup_dlg
        if dlg is not None and dlg.exists():
            dlg.set_message(text, color)

    def update_snapshot(self, snap: dict[str, Any] | None) -> None:
        self._pending_snapshot = snap
        self._pending_snapshot_ts = time.monotonic() if isinstance(snap, dict) else 0.0
        if isinstance(snap, dict):
            if "is_owner" in snap and isinstance(snap["is_owner"], bool):
                self._last_room_meta["is_owner"] = snap["is_owner"]
            if snap.get("tidi") is not None and self._setup_dlg is not None and self._setup_dlg.exists():
                self._setup_dlg.set_tidi(snap["tidi"])
            fv = snap.get("fleet_view")
            if isinstance(fv, dict) and isinstance(fv.get("controls"), dict):
                if self._setup_dlg is not None and self._setup_dlg.exists():
                    self._setup_dlg.update_fleet_controls(fv["controls"])
        p = self.active_panel
        if p is None:
            self._pending_snapshot_dirty = True
            return
        if self.is_popped_out or self._tab_visible:
            self._pending_snapshot_dirty = False
            self._snapshot_draw_count += 1
            p.update_snapshot(snap)
        else:
            self._pending_snapshot_dirty = True

    def update_room_meta(self, meta: dict[str, Any] | None, state: str = "") -> None:
        old_rid = self._last_room_meta.get("room_id")
        new_meta = dict(meta) if isinstance(meta, dict) else {}
        new_rid = new_meta.get("room_id")
        self._last_room_meta = new_meta
        if state:
            self._last_state = state
        room_reset = (
            state in _ROOM_RESET_STATES
            or (not new_meta and not state)
            or bool(old_rid and new_rid != old_rid)
        )
        if room_reset:
            self._pending_snapshot = None
            self._pending_snapshot_ts = 0.0
            self._pending_snapshot_dirty = False
            self._last_own_fleet = False
            self._last_draft = {}
            self._last_fit_compliance = None
        if self._setup_dlg is not None and self._setup_dlg.exists():
            self._setup_dlg.update_room_meta(self._last_room_meta)
        p = self.active_panel
        if p is not None:
            p.update_room_meta(meta, state)

    def set_message(self, text: str, color: str = FG_DIM) -> None:
        self._last_message = (str(text or ""), color)
        p = self.active_panel
        if p is not None:
            p.set_message(text, color)
        if str(text or ""):
            self.set_setup_message(text, color)

    def set_own_fleet_banner(self, visible: bool) -> None:
        self._last_own_fleet = bool(visible)
        p = self.active_panel
        if p is not None:
            p.set_own_fleet_banner(visible)

    def set_cyno_active(
        self,
        pilot: str,
        system: str = "",
        generator: str = "",
        age_s: float = 0.0,
        lit_mono: float | None = None,
    ) -> None:
        p = self.active_panel
        if p is not None:
            p.set_cyno_active(
                pilot,
                system=system,
                generator=generator,
                age_s=age_s,
                lit_mono=lit_mono,
            )

    def clear_cyno(self, pilot: str) -> None:
        p = self.active_panel
        if p is not None:
            p.clear_cyno(pilot)

    def clear_all_cynos(self) -> None:
        p = self.active_panel
        if p is not None:
            p.clear_all_cynos()

    def append_event_line(self, line: str) -> None:
        p = self.active_panel
        if p is not None:
            p.append_event_line(line)

    def set_message_send_result(
        self,
        text: str,
        *,
        is_error: bool = False,
        is_rate_limit: bool = False,
        waiting_count: int = 0,
    ) -> None:
        p = self.active_panel
        if p is not None:
            p.set_message_send_result(
                text,
                is_error=is_error,
                is_rate_limit=is_rate_limit,
                waiting_count=waiting_count,
            )

    def track_sent_fc_message(
        self,
        msg_id: int | None,
        shown: int,
        total: int,
        desc: str = "",
        *,
        waiting_count: int = 0,
    ) -> None:
        p = self.active_panel
        if p is not None:
            p.track_sent_fc_message(
                msg_id, shown, total, desc=desc, waiting_count=waiting_count
            )

    def set_calls_waiting(self, waiting: bool, queued: int = 0) -> None:
        p = self.active_panel
        if p is not None:
            p.set_calls_waiting(waiting, queued=queued)

    def begin_calls_send(self) -> None:
        p = self.active_panel
        if p is not None:
            p.begin_calls_send()

    def restore_failed_call(
        self,
        text: str,
        groups: list[str],
        hulls: list[str],
        *,
        targets: list[Any] | tuple[Any, ...] | None = None,
    ) -> bool:
        p = self.active_panel
        if p is not None:
            return bool(p.restore_failed_call(text, groups, hulls, targets=targets))
        return False

    def set_calls_last_status(self, text: str, color: str = FG_DIM) -> None:
        p = self.active_panel
        if p is not None:
            p.set_calls_last_status(text, color)

    def update_calls_config(
        self, quick_texts: list[str], saved_calls: list[dict[str, Any]]
    ) -> None:
        p = self.active_panel
        if p is not None:
            p.update_calls_config(quick_texts, saved_calls)

    def update_member_status(self, summary: dict[str, Any] | None) -> None:
        p = self.active_panel
        if p is not None and hasattr(p, "update_member_status"):
            p.update_member_status(summary)

    def clear_calls_after_send(self) -> None:
        p = self.active_panel
        if p is not None:
            p.clear_calls_after_send()

    def set_fit_compliance(
        self,
        agg: dict[str, Any] | None,
        *,
        on_click: Callable[[], Any] | None = None,
    ) -> None:
        self._last_fit_compliance = agg
        if on_click is not None:
            self._last_fit_compliance_click = on_click
        p = self.active_panel
        if p is not None:
            p.set_fit_compliance(agg, on_click=self._last_fit_compliance_click)

    def update_fleet_controls(self, controls: dict[str, Any] | None) -> None:
        dlg = self._setup_dlg
        if dlg is not None and dlg.exists():
            dlg.update_fleet_controls(controls)
