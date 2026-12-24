"""Non-grabbing reference window for FCToolHub FC controls and live telemetry.

Obeys the FCTool modal invariant: NEVER calls ``grab_set()`` so FCPreview
click-to-switch stays responsive while this window is open.
"""
from __future__ import annotations

import math
import time
import tkinter as tk
from dataclasses import dataclass
from tkinter import ttk
from typing import Any, Callable

import hub_protocol
import ui_helpers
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

_FONT = ("Consolas", 9)
_FONT_BOLD = ("Consolas", 9, "bold")
_FONT_TITLE = ("Consolas", 11, "bold")


_CLEAR_STATES = frozenset({
    "disconnected", "reconnecting", "auth_error", "not_found", "error", "closed", "left", "idle",
})


def _fmt_age(age_s: Any) -> str:
    """Format an age in seconds as a compact human label (e.g. ``10 s``, ``42 min``)."""
    if age_s is None or isinstance(age_s, bool):
        return ""
    try:
        secs = float(age_s)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(secs) or secs < 0:
        return ""
    secs_i = int(round(secs))
    if secs_i < 60:
        return f"{secs_i} s"
    mins = secs_i // 60
    if mins < 60:
        return f"{mins} min"
    hrs = mins // 60
    rem_min = mins % 60
    return f"{hrs} h {rem_min} min" if rem_min else f"{hrs} h"


def _format_conflict_text(
    pilot: str,
    ev_wait: bool,
    holder_age: str = "",
    waiter_age: str = "",
) -> str:
    parts: list[str] = []
    if holder_age:
        parts.append(f"current: {holder_age}")
    if waiter_age:
        parts.append(f"new: {waiter_age}")
    age_part = f" ({', '.join(parts)})" if parts else ""
    if ev_wait:
        return (
            f"{pilot}: another EVE-verified client is trying to send"
            f"{age_part}. Click to switch."
        )
    return (
        f"{pilot}: another client is trying to send"
        f"{age_part}. (Optional EVE login stops this.)"
    )


def _state_banner(state: str, is_cofc: bool = False) -> str:
    if state == "auth_error" and is_cofc:
        return "Ask your FC for the new code."
    return {
        "auth_error": "Your hub key was refused. Check Settings.",
        "not_found": "Room not found on the hub. Reconnecting...",
        "reconnecting": "Reconnecting to Hub...",
        "disconnected": "Disconnected from Hub. Waiting for Hub data...",
        "error": "Hub connection error. Check Settings or network.",
        "closed": "Room closed.",
        "left": "Left room.",
        "idle": "Waiting for Hub data...",
    }.get(state, "Waiting for Hub data...")


@dataclass
class HubPanelCallbacks:
    get_cfg: Callable[[], dict[str, Any]]
    save_cfg: Callable[[dict[str, Any]], None]
    start_room: Callable[[str, str], None]      # (room_id_optional, token_override)
    close_room: Callable[[], None]
    set_tidi: Callable[[float], None]
    toggle_mute: Callable[[str, bool], None]     # (pilot_name, muted)
    copy_text: Callable[[str], None]
    on_close: Callable[[], None]
    get_toast_rule_count: Callable[[], int]
    release_conflicts: Callable[[list[str]], None] | None = None
    release_single_pilot: Callable[[str], None] | None = None
    rotate_secret: Callable[[], None] | None = None
    leave_room: Callable[[], None] | None = None
    start_own_fleet: Callable[[], None] | None = None


_MAX_CONFLICT_ROWS = 8


class HubTelemetryPanel:
    """Singleton non-grabbing Toplevel displaying Hub controls + live feeds."""

    def __init__(self, parent: tk.Misc, callbacks: HubPanelCallbacks) -> None:
        self._cb = callbacks
        self._show_token = False
        self._show_cofc_secret = False
        self._room_meta: dict[str, Any] = {}
        self._latest_snap: dict[str, Any] | None = None
        self._conflict_pilots: list[str] = []
        self._conflict_rows: list[tuple[str, tk.Frame, tk.Label, ttk.Button]] = []
        self._conflict_row_pool: list[tuple[tk.Frame, tk.Label, ttk.Button, list[str]]] = []
        self._conflict_overflow_lbl: tk.Label | None = None
        self._conflict_rendered_key: tuple[tuple[str, bool, str, str], ...] = ()
        self._conflict_frozen: bool = False
        self._conflict_render_gen: int = 0
        self._pressed_conflict_state: tuple[int, str] | None = None
        self._deferred_conflicts: Any = None
        self._conflict_hover_override: bool | None = None
        self._conflict_hover_after: str | None = None
        self._active_cynos: dict[str, dict[str, Any]] = {}
        self._cyno_tick_after: str | None = None

        win = tk.Toplevel(parent)
        self.win = win
        win.title("FCTool Hub - Live Fleet Telemetry")
        win.geometry("920x660")
        win.minsize(760, 500)
        win.configure(bg=BG_DARK)
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda e: self.close())

        cfg = callbacks.get_cfg()
        self._build_header(cfg)
        self._build_status_strip()
        self._build_own_fleet_bar()
        self._build_conflict_bar()
        self._build_tabs()
        self._apply_cfg_vars(cfg)
        self._apply_room_action_buttons(self._room_meta)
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
        if self._cyno_tick_after is not None:
            try:
                self.win.after_cancel(self._cyno_tick_after)
            except tk.TclError:
                pass
            self._cyno_tick_after = None
        if self._conflict_hover_after is not None:
            try:
                self.win.after_cancel(self._conflict_hover_after)
            except tk.TclError:
                pass
            self._conflict_hover_after = None
        try:
            if self.exists():
                self.win.destroy()
        except tk.TclError:
            pass
        try:
            self._cb.on_close()
        except Exception:
            pass

    # -- UI construction ----------------------------------------------------

    def _build_header(self, cfg: dict[str, Any]) -> None:
        box = tk.Frame(self.win, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
                       highlightbackground=BORDER_COLOR, highlightthickness=1)
        box.pack(fill=tk.X, padx=10, pady=(10, 6))

        row1 = tk.Frame(box, bg=BG_PANEL)
        row1.pack(fill=tk.X, padx=8, pady=(6, 3))
        tk.Label(row1, text="Hub URL:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL,
                 width=10, anchor="w").pack(side=tk.LEFT)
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
        row2.pack(fill=tk.X, padx=8, pady=3)
        tk.Label(row2, text="Org FC Key:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL,
                 width=12, anchor="w").pack(side=tk.LEFT)
        self._token_var = tk.StringVar()
        self._token_entry = tk.Entry(
            row2, textvariable=self._token_var, font=_FONT, bg=BG_ENTRY,
            fg=FG_WHITE, insertbackground=FG_WHITE, width=32, show="*",
            relief=tk.RIDGE, bd=1,
        )
        self._token_entry.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row2, text="Show", style="Dark.TButton",
                   command=self._toggle_token_vis).pack(side=tk.LEFT, padx=(0, 12))

        row2b = tk.Frame(box, bg=BG_PANEL)
        row2b.pack(fill=tk.X, padx=8, pady=3)
        tk.Label(row2b, text="Join Room:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL,
                 width=12, anchor="w").pack(side=tk.LEFT)
        self._join_room_var = tk.StringVar()
        tk.Entry(row2b, textvariable=self._join_room_var, font=_FONT, bg=BG_ENTRY,
                 fg=FG_WHITE, insertbackground=FG_WHITE, width=16,
                 relief=tk.RIDGE, bd=1).pack(side=tk.LEFT, padx=(0, 12))

        tk.Label(row2b, text="Co-FC Secret:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL).pack(side=tk.LEFT)
        self._cofc_secret_var = tk.StringVar()
        self._cofc_secret_entry = tk.Entry(
            row2b, textvariable=self._cofc_secret_var, font=_FONT, bg=BG_ENTRY,
            fg=FG_WHITE, insertbackground=FG_WHITE, width=22, show="*",
            relief=tk.RIDGE, bd=1,
        )
        self._cofc_secret_entry.pack(side=tk.LEFT, padx=(4, 6))
        ttk.Button(row2b, text="Show", style="Dark.TButton",
                   command=self._toggle_cofc_vis).pack(side=tk.LEFT, padx=(0, 6))
        tk.Label(row2b, text="(unsaved, join only)", font=_FONT, fg=FG_DIM,
                 bg=BG_PANEL).pack(side=tk.LEFT)

        row3 = tk.Frame(box, bg=BG_PANEL)
        row3.pack(fill=tk.X, padx=8, pady=3)
        self._auto_room_var = tk.BooleanVar()
        self._auto_motd_var = tk.BooleanVar()
        self._toasts_var = tk.BooleanVar()
        for txt, var in (
            ("Auto-create room on fleet", self._auto_room_var),
            ("Auto-embed code in MOTD", self._auto_motd_var),
            (f"Toast plumbing ({self._cb.get_toast_rule_count()} rules)", self._toasts_var),
        ):
            tk.Checkbutton(
                row3, text=txt, variable=var, command=self._save_settings,
                font=_FONT, fg=FG_DIM, bg=BG_PANEL, selectcolor=BG_ENTRY,
                activebackground=BG_PANEL, activeforeground=FG_TEXT,
            ).pack(side=tk.LEFT, padx=(0, 12))

        row4 = tk.Frame(box, bg=BG_PANEL)
        row4.pack(fill=tk.X, padx=8, pady=(3, 2))
        ttk.Button(row4, text="Save", style="Dark.TButton",
                   command=self._save_settings).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row4, text="Start / Join Room", style="Dark.TButton",
                   command=self._on_start_join).pack(side=tk.LEFT, padx=(0, 6))
        self._btn_close_leave = ttk.Button(
            row4, text="Leave", style="Dark.TButton",
            command=self._on_close_or_leave,
        )
        self._btn_close_leave.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row4, text="Copy Member Code", style="Dark.TButton",
                   command=self._on_copy_member).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row4, text="Copy FC Secret", style="Dark.TButton",
                   command=self._on_copy_fc_code).pack(side=tk.LEFT, padx=(0, 6))
        self._btn_rotate_secret = ttk.Button(
            row4, text="New co-FC code", style="Dark.TButton",
            command=self._on_rotate_secret,
        )
        self._btn_rotate_secret.pack(side=tk.LEFT, padx=(0, 6))

        row5 = tk.Frame(box, bg=BG_PANEL)
        row5.pack(fill=tk.X, padx=8, pady=(0, 6))
        self._msg_lbl = tk.Label(
            row5, text="", font=_FONT, fg=FG_DIM, bg=BG_PANEL,
            anchor="w", justify="left", wraplength=860,
        )
        self._msg_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

    def _build_status_strip(self) -> None:
        strip = tk.Frame(self.win, bg=BG_DARK)
        strip.pack(fill=tk.X, padx=12, pady=(0, 6))
        self._lbl_room = tk.Label(strip, text="Room: --", font=_FONT_BOLD, fg=FG_TEXT, bg=BG_DARK)
        self._lbl_room.pack(side=tk.LEFT, padx=(0, 16))
        self._lbl_code = tk.Label(strip, text="Code: --", font=_FONT_TITLE, fg=FG_ACCENT, bg=BG_DARK)
        self._lbl_code.pack(side=tk.LEFT, padx=(0, 16))
        self._lbl_beacons = tk.Label(strip, text="Beacons: 0/0", font=_FONT, fg=FG_DIM, bg=BG_DARK)
        self._lbl_beacons.pack(side=tk.LEFT, padx=(0, 14))
        self._lbl_fcs = tk.Label(strip, text="FCs: 0", font=_FONT, fg=FG_DIM, bg=BG_DARK)
        self._lbl_fcs.pack(side=tk.LEFT, padx=(0, 14))
        self._lbl_interval = tk.Label(strip, text="Cadence: --", font=_FONT, fg=FG_DIM, bg=BG_DARK)
        self._lbl_interval.pack(side=tk.LEFT, padx=(0, 14))
        self._lbl_state = tk.Label(strip, text="Idle", font=_FONT_BOLD, fg=FG_DIM, bg=BG_DARK)
        self._lbl_state.pack(side=tk.RIGHT)

    def _build_own_fleet_bar(self) -> None:
        self._own_fleet_bar = tk.Frame(
            self.win, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=FG_ACCENT, highlightthickness=1,
        )
        tk.Label(
            self._own_fleet_bar,
            text="You have your own fleet now",
            font=_FONT_BOLD, fg=FG_ACCENT, bg=BG_PANEL, anchor="w",
        ).pack(side=tk.LEFT, padx=(8, 12), pady=4)
        ttk.Button(
            self._own_fleet_bar,
            text="Start room",
            style="Dark.TButton",
            command=self._on_start_own_fleet,
        ).pack(side=tk.RIGHT, padx=(0, 8), pady=3)

    def _on_start_own_fleet(self) -> None:
        if self._cb.start_own_fleet is not None:
            self._cb.start_own_fleet()

    def set_own_fleet_banner(self, visible: bool) -> None:
        if not self.exists():
            return
        try:
            if visible:
                if not self._own_fleet_bar.winfo_manager():
                    target = (
                        self._conflict_bar
                        if self._conflict_bar.winfo_manager()
                        else self._notebook
                    )
                    self._own_fleet_bar.pack(
                        fill=tk.X, padx=10, pady=(0, 6), before=target
                    )
            else:
                if self._own_fleet_bar.winfo_manager():
                    self._own_fleet_bar.pack_forget()
        except tk.TclError:
            pass

    def _build_conflict_bar(self) -> None:
        self._conflict_bar = tk.Frame(
            self.win, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=FG_ORANGE, highlightthickness=1,
        )
        self._conflict_bar.bind("<Enter>", lambda _e: None)
        self._conflict_bar.bind("<Leave>", self._on_conflict_bar_leave)

    def _build_tabs(self) -> None:
        nb = ttk.Notebook(self.win)
        self._notebook = nb
        nb.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        # 1. Combat & Tracking
        t_combat = tk.Frame(nb, bg=BG_DARK)
        nb.add(t_combat, text="Combat & Tracking")
        self._lbl_combat_head = tk.Label(
            t_combat, text="Waiting for room snapshot...", font=_FONT_BOLD,
            fg=FG_TEXT, bg=BG_DARK, anchor="w", justify="left",
        )
        self._lbl_combat_head.pack(fill=tk.X, padx=8, pady=(6, 4))
        tk.Label(t_combat, text="Top Friendly Targets (Applied DPS)", font=_FONT,
                 fg=FG_ACCENT, bg=BG_DARK, anchor="w").pack(fill=tk.X, padx=8)
        self._tree_targets = self._make_tree(
            t_combat,
            (("target", "Target", 180), ("ship", "Ship", 120),
             ("dps10", "DPS 10s", 80), ("dps30", "DPS 30s", 80),
             ("share", "Focus %", 70), ("miss", "Miss %", 70),
             ("qual", "G / H / W", 130)),
            height=7,
        )
        tk.Label(t_combat, text="Top Friendly Incoming Damage", font=_FONT,
                 fg=FG_ORANGE, bg=BG_DARK, anchor="w").pack(fill=tk.X, padx=8, pady=(8, 0))
        self._tree_incoming = self._make_tree(
            t_combat,
            (("pilot", "Pilot", 180), ("ship", "Ship", 120), ("role", "Role", 100),
             ("dps10", "DPS 10s", 80), ("dps30", "DPS 30s", 80),
             ("att", "Attackers", 80)),
            height=6,
        )

        # 2. EWAR Spread
        t_ewar = tk.Frame(nb, bg=BG_DARK)
        nb.add(t_ewar, text="EWAR Spread")
        tk.Label(t_ewar, text="Outgoing EWAR by Hostile Target", font=_FONT,
                 fg=FG_ACCENT, bg=BG_DARK, anchor="w").pack(fill=tk.X, padx=8, pady=(6, 0))
        self._tree_ewar_out = self._make_tree(
            t_ewar,
            (("target", "Target", 180), ("ship", "Ship", 110),
             ("jam", "Jam", 55), ("scram", "Scram", 55), ("dis", "Point", 55),
             ("neut", "Neut", 55), ("nos", "Nos", 55), ("gjs", "GJ/s", 70),
             ("pilots", "Pilots", 60)),
            height=7,
        )
        tk.Label(t_ewar, text="Incoming EWAR on Friendlies", font=_FONT,
                 fg=FG_RED, bg=BG_DARK, anchor="w").pack(fill=tk.X, padx=8, pady=(8, 0))
        self._tree_ewar_in = self._make_tree(
            t_ewar,
            (("pilot", "Pilot", 180), ("ship", "Ship", 110), ("role", "Role", 90),
             ("jam", "Jam", 55), ("scram", "Scram", 55), ("dis", "Point", 55),
             ("neut", "Neut", 55), ("nos", "Nos", 55), ("gjs", "GJ/s", 70)),
            height=7,
        )
        self._lbl_ewar_note = tk.Label(
            t_ewar,
            text="EVE does not log webs, painters, damps or disruptors, so they are not shown.",
            font=_FONT, fg=FG_DIM, bg=BG_DARK, anchor="w",
        )
        self._lbl_ewar_note.pack(fill=tk.X, padx=8, pady=(4, 6))

        # 3. Beacons & Conformity
        t_beacons = tk.Frame(nb, bg=BG_DARK)
        nb.add(t_beacons, text="Beacons & Conformity")
        tk.Label(t_beacons, text="Weapon / Ammo Conformity Flags", font=_FONT,
                 fg=FG_YELLOW, bg=BG_DARK, anchor="w").pack(fill=tk.X, padx=8, pady=(6, 0))
        self._tree_conf = self._make_tree(
            t_beacons,
            (("pilot", "Pilot", 200), ("ship", "Ship", 140), ("issue", "Mismatch", 340)),
            height=4,
        )
        b_head = tk.Frame(t_beacons, bg=BG_DARK)
        b_head.pack(fill=tk.X, padx=8, pady=(8, 0))
        tk.Label(b_head, text="Connected Pilot Beacons", font=_FONT,
                 fg=FG_ACCENT, bg=BG_DARK).pack(side=tk.LEFT)
        ttk.Button(b_head, text="Toggle Mute Selected", style="Dark.TButton",
                   command=self._on_toggle_mute).pack(side=tk.RIGHT)
        self._tree_beacons = self._make_tree(
            t_beacons,
            (("pilot", "Pilot", 180), ("ship", "Ship", 120), ("role", "Role", 100),
             ("fleet", "In Fleet", 70), ("state", "State", 90),
             ("age", "Age s", 70), ("pkts", "Packets", 70)),
            height=8,
        )

        # 4. Scout & Events
        t_events = tk.Frame(nb, bg=BG_DARK)
        nb.add(t_events, text="Scout & Events")
        self._cyno_frame = tk.Frame(
            t_events, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=FG_ORANGE, highlightthickness=1,
        )
        self._txt_events = tk.Text(
            t_events, bg=BG_ENTRY, fg=FG_TEXT, font=_FONT, wrap=tk.WORD,
            state=tk.DISABLED, relief=tk.RIDGE, bd=1,
        )
        self._txt_events.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

    def _make_tree(
        self, parent: tk.Misc, cols: tuple[tuple[str, str, int], ...], *, height: int
    ) -> ttk.Treeview:
        wrap = tk.Frame(parent, bg=BG_DARK)
        wrap.pack(fill=tk.BOTH, expand=True, padx=8, pady=2)
        tree = ttk.Treeview(
            wrap, columns=[c[0] for c in cols], show="headings",
            height=height, style="Dark.Treeview", selectmode="browse",
        )
        for cid, label, width in cols:
            tree.heading(cid, text=label)
            tree.column(cid, width=width, anchor="w")
        sb = ttk.Scrollbar(wrap, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.LEFT, fill=tk.Y)
        return tree

    # -- actions ------------------------------------------------------------

    def _apply_cfg_vars(self, cfg: dict[str, Any]) -> None:
        self._url_var.set(str(cfg.get("url") or ""))
        self._token_var.set(str(cfg.get("fc_api_key") or ""))
        self._prefix_var.set(str(cfg.get("motd_prefix") or "MC"))
        self._auto_room_var.set(bool(cfg.get("auto_create_room", True)))
        self._auto_motd_var.set(bool(cfg.get("auto_embed_motd", True)))
        self._toasts_var.set(bool(cfg.get("toasts_enabled", False)))

    def _toggle_token_vis(self) -> None:
        self._show_token = not self._show_token
        self._token_entry.configure(show="" if self._show_token else "*")

    def _toggle_cofc_vis(self) -> None:
        self._show_cofc_secret = not self._show_cofc_secret
        self._cofc_secret_entry.configure(show="" if self._show_cofc_secret else "*")

    def _save_settings(self) -> None:
        raw_prefix = "".join(ch for ch in self._prefix_var.get().strip().upper() if ch.isalnum())[:8]
        self.set_message("", FG_DIM)
        self._cb.save_cfg({
            "url": self._url_var.get().strip(),
            "fc_api_key": self._token_var.get().strip(),
            "motd_prefix": (raw_prefix or "MC"),
            "auto_create_room": bool(self._auto_room_var.get()),
            "auto_embed_motd": bool(self._auto_motd_var.get()),
            "toasts_enabled": bool(self._toasts_var.get()),
        })
        if not self._msg_lbl.cget("text"):
            self.set_message("Saved.", FG_GREEN)

    def _on_start_join(self) -> None:
        self._save_settings()
        rid = self._join_room_var.get().strip()
        cofc_secret = self._cofc_secret_var.get().strip() if rid else ""
        self._cb.start_room(rid, cofc_secret)

    def _on_tidi_change(self, _event: Any = None) -> None:
        try:
            self._cb.set_tidi(float(self._tidi_var.get()))
        except ValueError:
            pass

    def _on_copy_member(self) -> None:
        code = str(self._room_meta.get("member_code") or "")
        if code:
            self._cb.copy_text(code)
            self.set_message(f"Copied member code {code}.", FG_GREEN)
        else:
            self.set_message("No active room code.", FG_ORANGE)

    def _on_copy_fc_code(self) -> None:
        code = str(self._room_meta.get("fc_code") or "")
        if code:
            self._cb.copy_text(code)
            self.set_message("Copied per-room Co-FC secret.", FG_GREEN)
        else:
            self.set_message("No Co-FC secret (only shown to room creator).", FG_ORANGE)

    def _on_toggle_mute(self) -> None:
        sel = self._tree_beacons.selection()
        if not sel:
            return
        vals = self._tree_beacons.item(sel[0], "values")
        if not vals:
            return
        pilot = str(vals[0])
        is_muted = "muted" in str(vals[4]).lower()
        self._cb.toggle_mute(pilot, not is_muted)

    def _on_close_or_leave(self) -> None:
        if bool(self._room_meta.get("is_owner")):
            self._cb.close_room()
        elif self._cb.leave_room is not None:
            self._cb.leave_room()
        else:
            self._cb.close_room()

    def _on_rotate_secret(self) -> None:
        if self._cb.rotate_secret is not None:
            self._cb.rotate_secret()

    def _on_release_single(self, pilot: str) -> None:
        name = str(pilot or "").strip()
        if not name:
            return
        if self._cb.release_single_pilot is not None:
            self._cb.release_single_pilot(name)
        elif self._cb.release_conflicts is not None:
            self._cb.release_conflicts([name])

    def _apply_room_action_buttons(self, meta: dict[str, Any]) -> None:
        if bool(meta.get("is_owner")):
            self._btn_close_leave.configure(text="Close for everyone")
        else:
            self._btn_close_leave.configure(text="Leave")
        can_rotate = (
            bool(meta.get("room_id"))
            and bool(meta.get("is_owner"))
            and not bool(meta.get("is_cofc_secret"))
        )
        self._btn_rotate_secret.configure(state=(tk.NORMAL if can_rotate else tk.DISABLED))

    def _is_pointer_over_conflict_bar(self) -> bool:
        if self._conflict_hover_override is not None:
            return bool(self._conflict_hover_override)
        try:
            if not self._conflict_bar.winfo_exists() or not self._conflict_bar.winfo_ismapped():
                return False
            px, py = self._conflict_bar.winfo_pointerxy()
            rx = self._conflict_bar.winfo_rootx()
            ry = self._conflict_bar.winfo_rooty()
            rw = self._conflict_bar.winfo_width()
            rh = self._conflict_bar.winfo_height()
            return rx <= px < rx + rw and ry <= py < ry + rh
        except tk.TclError:
            return False

    def _on_conflict_bar_leave(self, _event: Any = None) -> None:
        if self._deferred_conflicts is not None and not self._is_pointer_over_conflict_bar():
            self._flush_deferred_conflicts()

    def _schedule_conflict_hover_poll(self) -> None:
        if self._conflict_hover_after is not None:
            return
        try:
            if self.exists():
                self._conflict_hover_after = self.win.after(
                    150, self._poll_conflict_hover_unfreeze
                )
        except tk.TclError:
            self._conflict_hover_after = None

    def _poll_conflict_hover_unfreeze(self) -> None:
        self._conflict_hover_after = None
        if not self.exists() or self._deferred_conflicts is None:
            return
        if self._is_pointer_over_conflict_bar():
            self._schedule_conflict_hover_poll()
        else:
            self._flush_deferred_conflicts()

    def _flush_deferred_conflicts(self) -> None:
        if self._conflict_hover_after is not None:
            try:
                self.win.after_cancel(self._conflict_hover_after)
            except tk.TclError:
                pass
            self._conflict_hover_after = None
        pending = self._deferred_conflicts
        self._deferred_conflicts = None
        if pending is not None and not self._is_pointer_over_conflict_bar():
            self._update_conflict_bar(pending)

    def _on_conflict_press(self, slot_idx: int, ref: list[str], _event: Any = None) -> None:
        self._pressed_conflict_state = (self._conflict_render_gen, str(ref[0] or ""))

    def _on_conflict_btn_leave(self, _event: Any = None) -> None:
        self._pressed_conflict_state = None

    def _on_conflict_invoke(self, ref: list[str]) -> None:
        pressed = self._pressed_conflict_state
        self._pressed_conflict_state = None
        current = str(ref[0] or "")
        if not current:
            return
        if pressed is not None:
            gen, pilot = pressed
            if gen != self._conflict_render_gen or pilot != current:
                return
        self._on_release_single(current)

    def _update_conflict_bar(self, conflicts: Any) -> None:
        entries: list[tuple[str, bool, str, str]] = []
        seen: set[str] = set()
        if isinstance(conflicts, (list, tuple)):
            for item in conflicts:
                if isinstance(item, dict):
                    p = hub_protocol.sanitize_text(item.get("pilot"), 80)
                    ev_wait = bool(item.get("eve_verified_waiting"))
                    h_age_raw = item.get("holder_age_s")
                    w_age_raw = item.get("waiter_age_s")
                elif isinstance(item, str):
                    p = hub_protocol.sanitize_text(item, 80)
                    ev_wait = False
                    h_age_raw = None
                    w_age_raw = None
                else:
                    p = ""
                    ev_wait = False
                    h_age_raw = None
                    w_age_raw = None
                if p and p.casefold() not in seen:
                    seen.add(p.casefold())
                    entries.append((p, ev_wait, _fmt_age(h_age_raw), _fmt_age(w_age_raw)))
        if self._conflict_rows and self._is_pointer_over_conflict_bar():
            self._deferred_conflicts = conflicts
            self._conflict_frozen = True
            by_pilot = {p.casefold(): (ev_wait, h_age, w_age) for p, ev_wait, h_age, w_age in entries}
            try:
                for displayed_pilot, _row, lbl, btn in self._conflict_rows:
                    found = by_pilot.get(displayed_pilot.casefold())
                    if found is not None:
                        ev_wait, h_age, w_age = found
                        lbl.configure(
                            text=_format_conflict_text(displayed_pilot, ev_wait, h_age, w_age)
                        )
                        btn.configure(state=tk.NORMAL)
                    else:
                        btn.configure(state=tk.DISABLED)
            except tk.TclError:
                pass
            self._schedule_conflict_hover_poll()
            return
        self._deferred_conflicts = None
        if not entries:
            self._conflict_pilots = []
            self._conflict_rendered_key = ()
            self._conflict_rows = []
            self._conflict_frozen = False
            self._conflict_render_gen += 1
            try:
                for row, _lbl, btn, ref in self._conflict_row_pool:
                    ref[0] = ""
                    btn.configure(state=tk.NORMAL)
                    if row.winfo_manager():
                        row.pack_forget()
                if self._conflict_overflow_lbl is not None and self._conflict_overflow_lbl.winfo_manager():
                    self._conflict_overflow_lbl.pack_forget()
                if self._conflict_bar.winfo_manager():
                    self._conflict_bar.pack_forget()
            except tk.TclError:
                pass
            return
        self._conflict_pilots = [p for p, _, _, _ in entries]
        visible = entries[:_MAX_CONFLICT_ROWS]
        extra = max(0, len(entries) - _MAX_CONFLICT_ROWS)
        key = tuple(entries)
        if key != self._conflict_rendered_key or self._conflict_frozen:
            self._conflict_rendered_key = key
            self._conflict_frozen = False
            try:
                while len(self._conflict_row_pool) < len(visible):
                    slot_idx = len(self._conflict_row_pool)
                    row = tk.Frame(self._conflict_bar, bg=BG_PANEL)
                    lbl = tk.Label(
                        row, text="", font=_FONT_BOLD, fg=FG_ORANGE,
                        bg=BG_PANEL, anchor="w", justify="left", wraplength=460,
                    )
                    lbl.pack(side=tk.LEFT, padx=(0, 12), fill=tk.X, expand=True)
                    ref = [""]
                    btn = ttk.Button(
                        row, text="Use the other one", style="Dark.TButton",
                        command=lambda r=ref: self._on_conflict_invoke(r),
                    )
                    btn.bind(
                        "<ButtonPress-1>",
                        lambda e, i=slot_idx, r=ref: self._on_conflict_press(i, r, e),
                    )
                    btn.bind("<Leave>", self._on_conflict_btn_leave)
                    btn.pack(side=tk.RIGHT)
                    self._conflict_row_pool.append((row, lbl, btn, ref))

                active_rows: list[tuple[str, tk.Frame, tk.Label, ttk.Button]] = []
                for idx, (pilot, ev_wait, h_age, w_age) in enumerate(visible):
                    row, lbl, btn, ref = self._conflict_row_pool[idx]
                    ref[0] = pilot
                    row_text = _format_conflict_text(pilot, ev_wait, h_age, w_age)
                    lbl.configure(text=row_text)
                    btn.configure(
                        state=tk.NORMAL,
                        command=lambda r=ref: self._on_conflict_invoke(r),
                    )
                    if not row.winfo_manager():
                        if self._conflict_overflow_lbl is not None and self._conflict_overflow_lbl.winfo_manager():
                            row.pack(fill=tk.X, padx=8, pady=2, before=self._conflict_overflow_lbl)
                        else:
                            row.pack(fill=tk.X, padx=8, pady=2)
                    active_rows.append((pilot, row, lbl, btn))

                for idx in range(len(visible), len(self._conflict_row_pool)):
                    row, _lbl, btn, ref = self._conflict_row_pool[idx]
                    ref[0] = ""
                    btn.configure(state=tk.NORMAL)
                    if row.winfo_manager():
                        row.pack_forget()

                self._conflict_rows = active_rows
                if extra > 0:
                    if self._conflict_overflow_lbl is None:
                        self._conflict_overflow_lbl = tk.Label(
                            self._conflict_bar,
                            text=f"+{extra} more",
                            font=_FONT, fg=FG_DIM, bg=BG_PANEL, anchor="w",
                        )
                    else:
                        self._conflict_overflow_lbl.configure(text=f"+{extra} more")
                    if not self._conflict_overflow_lbl.winfo_manager():
                        self._conflict_overflow_lbl.pack(fill=tk.X, padx=8, pady=(0, 3))
                elif self._conflict_overflow_lbl is not None and self._conflict_overflow_lbl.winfo_manager():
                    self._conflict_overflow_lbl.pack_forget()
            except tk.TclError:
                pass
        try:
            if not self._conflict_bar.winfo_manager():
                self._conflict_bar.pack(
                    fill=tk.X, padx=10, pady=(0, 6), before=self._notebook
                )
        except tk.TclError:
            pass

    def _clear_telemetry_rows(self, banner: str) -> None:
        self._latest_snap = None
        for tree in (
            self._tree_targets,
            self._tree_incoming,
            self._tree_ewar_out,
            self._tree_ewar_in,
            self._tree_conf,
            self._tree_beacons,
        ):
            tree.delete(*tree.get_children())
        self._lbl_combat_head.configure(text=banner)
        self._lbl_beacons.configure(text="Beacons: 0/0")
        self._lbl_fcs.configure(text="FCs: 0")
        self._lbl_interval.configure(text="Cadence: --")
        self._update_conflict_bar([])
        self.clear_all_cynos()

    # -- lit cynos pinned at top of Scout & Events --------------------------

    @staticmethod
    def _format_cyno_age(age_s: float) -> str:
        secs = max(0, int(age_s))
        if secs < 60:
            return f"{secs}s ago"
        mins, rem = divmod(secs, 60)
        return f"{mins}m {rem:02d}s ago"

    def set_cyno_active(
        self,
        pilot: str,
        system: str = "",
        generator: str = "",
        age_s: float = 0.0,
        lit_mono: float | None = None,
    ) -> None:
        key = (pilot or "").strip().casefold()
        if not key or not self.exists():
            return
        start_mono = float(lit_mono) if lit_mono is not None else (time.monotonic() - max(0.0, float(age_s or 0.0)))
        self._active_cynos[key] = {
            "pilot": (pilot or "").strip(),
            "system": (system or "").strip(),
            "generator": (generator or "").strip(),
            "lit_mono": start_mono,
        }
        self._refresh_cyno_banner()

    def clear_cyno(self, pilot: str) -> None:
        key = (pilot or "").strip().casefold()
        if key in self._active_cynos:
            del self._active_cynos[key]
            self._refresh_cyno_banner()

    def clear_all_cynos(self) -> None:
        self._active_cynos.clear()
        self._refresh_cyno_banner()

    def _refresh_cyno_banner(self) -> None:
        if not self.exists():
            return
        now = time.monotonic()
        expired = [k for k, v in self._active_cynos.items() if (now - float(v["lit_mono"])) >= 600.0]
        for k in expired:
            del self._active_cynos[k]
        for w in self._cyno_frame.winfo_children():
            w.destroy()
        if not self._active_cynos:
            if self._cyno_frame.winfo_manager():
                self._cyno_frame.pack_forget()
            if self._cyno_tick_after is not None:
                try:
                    self.win.after_cancel(self._cyno_tick_after)
                except tk.TclError:
                    pass
                self._cyno_tick_after = None
            return
        entries = sorted(self._active_cynos.values(), key=lambda v: float(v["lit_mono"]), reverse=True)
        for item in entries:
            age_txt = self._format_cyno_age(now - float(item["lit_mono"]))
            sys_part = f" — {item['system']}" if item["system"] else ""
            tk.Label(
                self._cyno_frame,
                text=f"CYNO LIT: {item['pilot']}{sys_part} ({age_txt})",
                font=_FONT_BOLD, fg=FG_ORANGE, bg=BG_PANEL, anchor="w",
            ).pack(fill=tk.X, padx=8, pady=2)
        if not self._cyno_frame.winfo_manager():
            self._cyno_frame.pack(fill=tk.X, padx=8, pady=(8, 0), before=self._txt_events)
        if self._cyno_tick_after is None:
            self._cyno_tick_after = self.win.after(1000, self._on_cyno_tick)

    def _on_cyno_tick(self) -> None:
        self._cyno_tick_after = None
        if not self.exists():
            return
        self._refresh_cyno_banner()

    # -- updates ------------------------------------------------------------

    def set_message(self, text: str, color: str = FG_DIM) -> None:
        if not self.exists():
            return
        self._msg_lbl.configure(text=str(text or ""), fg=color)

    def update_room_meta(self, meta: dict[str, Any] | None, state: str = "") -> None:
        if not self.exists():
            return
        old_rid = self._room_meta.get("room_id")
        self._room_meta = dict(meta or {})
        new_rid = self._room_meta.get("room_id")
        rid = new_rid or "--"
        code = self._room_meta.get("member_code") or "--"
        self._lbl_room.configure(text=f"Room: {rid}")
        self._lbl_code.configure(text=f"Code: {code}")
        self._apply_room_action_buttons(self._room_meta)
        if state:
            color = FG_GREEN if state == "connected" else (
                FG_RED if state in ("auth_error", "error") else FG_YELLOW
            )
            self._lbl_state.configure(text=state, fg=color)
            if state in _CLEAR_STATES:
                self._clear_telemetry_rows(
                    _state_banner(state, is_cofc=bool(self._room_meta.get("is_cofc_secret")))
                )
            elif old_rid and new_rid != old_rid:
                self._clear_telemetry_rows("Connecting to room...")
        elif old_rid and new_rid != old_rid:
            self._clear_telemetry_rows("Connecting to room...")

    def append_event_line(self, line: str) -> None:
        if not self.exists():
            return
        self._txt_events.configure(state=tk.NORMAL)
        self._txt_events.insert("1.0", f"{line}\n")
        if int(self._txt_events.index("end-1c").split(".")[0]) > 200:
            self._txt_events.delete("201.0", tk.END)
        self._txt_events.configure(state=tk.DISABLED)

    @staticmethod
    def _replace_rows(tree: ttk.Treeview, rows: list[tuple[Any, ...]]) -> None:
        tree.delete(*tree.get_children())
        for r in rows:
            tree.insert("", tk.END, values=r)

    @staticmethod
    def _sync_beacon_rows(tree: ttk.Treeview, rows: list[tuple[str, tuple[Any, ...]]]) -> None:
        """Update beacon rows in place by stable ``iid`` to preserve selection & scroll."""
        existing = set(tree.get_children())
        keep: set[str] = set()
        for idx, (iid, vals) in enumerate(rows):
            if iid in keep:
                n = 2
                while f"{iid}#{n}" in keep:
                    n += 1
                iid = f"{iid}#{n}"
            keep.add(iid)
            if iid in existing:
                tree.item(iid, values=vals)
                tree.move(iid, "", idx)
            else:
                tree.insert("", idx, iid=iid, values=vals)
        for stale in existing - keep:
            tree.delete(stale)

    def update_snapshot(self, snap: dict[str, Any] | None) -> None:
        if not self.exists():
            return
        self._latest_snap = snap
        if not isinstance(snap, dict):
            self._clear_telemetry_rows("Waiting for Hub data...")
            return

        if "is_owner" in snap and isinstance(snap["is_owner"], bool):
            self._room_meta["is_owner"] = snap["is_owner"]
        self._apply_room_action_buttons(self._room_meta)
        self._update_conflict_bar(snap.get("conflicts"))

        self._lbl_room.configure(text=f"Room: {snap.get('room_id', '--')}")
        self._lbl_code.configure(text=f"Code: {snap.get('member_code', '--')}")
        self._lbl_beacons.configure(
            text=f"Beacons: {snap.get('active_beacons', 0)}/{snap.get('total_beacons', 0)}"
        )
        self._lbl_fcs.configure(text=f"FCs: {snap.get('connected_fcs', 0)}")
        self._lbl_interval.configure(text=f"Cadence: {snap.get('adaptive_interval_ms', '--')} ms")
        if snap.get("tidi") is not None:
            self._tidi_var.set(f"{float(snap['tidi']):.1f}")

        combat = snap.get("combat") or {}
        track = combat.get("fleet_tracking") or {}
        self._lbl_combat_head.configure(
            text=(
                f"Applied DPS: {combat.get('applied_dps_10s', 0):.0f} (10s) / "
                f"{combat.get('applied_dps_30s', 0):.0f} (30s)   |   "
                f"Incoming DPS: {combat.get('incoming_dps_10s', 0):.0f} (10s)   |   "
                f"Primary Focus: {combat.get('primary_focus_pct', 0):.0f}%   |   "
                f"Miss: {track.get('miss_pct', 0):.0f}%  "
                f"Graze: {track.get('graze_glance_pct', 0):.0f}%  "
                f"Hit/Pen: {track.get('hit_pen_pct', 0):.0f}%  "
                f"Smash/Wreck: {track.get('smash_wreck_pct', 0):.0f}%"
            )
        )
        target_rows = []
        for t in combat.get("top_targets") or ():
            q = t.get("quality") or {}
            g = q.get("graze", 0) + q.get("glance", 0)
            h = q.get("hit", 0) + q.get("pen", 0)
            w = q.get("smash", 0) + q.get("wreck", 0)
            target_rows.append((
                t.get("target", ""), t.get("ship", ""),
                f"{t.get('dps_10s', 0):.0f}", f"{t.get('dps_30s', 0):.0f}",
                f"{t.get('share_pct', 0):.0f}%", f"{t.get('miss_pct', 0):.0f}%",
                f"{g}/{h}/{w}",
            ))
        self._replace_rows(self._tree_targets, target_rows)

        inc_rows = [
            (v.get("pilot", ""), v.get("ship", ""), v.get("role", ""),
             f"{v.get('dps_10s', 0):.0f}", f"{v.get('dps_30s', 0):.0f}",
             v.get("attackers", 0))
            for v in (combat.get("top_incoming") or ())
        ]
        self._replace_rows(self._tree_incoming, inc_rows)

        ewar = snap.get("ewar") or {}
        eo_rows = []
        for r in ewar.get("outgoing_by_target") or ():
            ef = r.get("effects") or {}
            eo_rows.append((
                r.get("target", ""), r.get("ship", ""),
                ef.get("jam", 0), ef.get("scramble", 0), ef.get("disruption", 0),
                ef.get("neut", 0), ef.get("nos", 0),
                f"{r.get('neut_gjs', 0):.0f}", r.get("pilots", 0),
            ))
        self._replace_rows(self._tree_ewar_out, eo_rows)

        ei_rows = []
        for r in ewar.get("incoming_by_friendly") or ():
            ef = r.get("effects") or {}
            ei_rows.append((
                r.get("pilot", ""), r.get("ship", ""), r.get("role", ""),
                ef.get("jam", 0), ef.get("scramble", 0), ef.get("disruption", 0),
                ef.get("neut", 0), ef.get("nos", 0),
                f"{r.get('neut_gjs', 0):.0f}",
            ))
        self._replace_rows(self._tree_ewar_in, ei_rows)

        conf_rows = [
            (c.get("pilot", ""), c.get("ship", ""), c.get("issue", ""))
            for c in (combat.get("conformity_flags") or ())
        ]
        self._replace_rows(self._tree_conf, conf_rows)

        beacon_rows: list[tuple[str, tuple[Any, ...]]] = []
        for idx, b in enumerate(snap.get("beacons") or ()):
            pilot = str(b.get("pilot", ""))
            iid = pilot.casefold() or f"__anon_{idx}"
            state_str = "muted" if b.get("muted") else ("active" if b.get("active") else "idle")
            age = b.get("last_seen_age_s")
            beacon_rows.append((
                iid,
                (
                    pilot, b.get("ship", ""), b.get("role", ""),
                    "yes" if b.get("in_fleet") else "quarantine",
                    state_str, f"{age:.0f}" if age is not None else "--",
                    b.get("packets", 0),
                ),
            ))
        self._sync_beacon_rows(self._tree_beacons, beacon_rows)
