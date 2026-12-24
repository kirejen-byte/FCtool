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
_ROOM_RESET_STATES = frozenset({
    "closed", "left", "not_found", "auth_error", "idle",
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


_DEFAULT_QUICK_TEXTS: tuple[str, ...] = (
    "Cap up",
    "Siege green",
    "Siege red",
    "Align out",
    "Jump on contact",
)

_GROUP_REACH_NOUNS: dict[str, str] = {
    "everyone": "pilots",
    "dreads": "dreads",
    "carriers_supers": "carriers & supers",
    "titans": "titans",
    "fax": "FAX",
    "blops": "Black Ops",
    "logi": "logi",
    "links": "links",
    "dictors_hics": "dictors & HICs",
    "webs": "webs",
    "cyno": "cyno ships",
}


def _extract_reach_pair(entry: Any) -> tuple[int, int] | None:
    """Extract ``(with_pilot, total)`` from a ``message_reach`` entry."""
    if isinstance(entry, dict):
        total = entry.get("total", entry.get("fleet", entry.get("count", 0)))
        linked = entry.get(
            "with_pilot",
            entry.get(
                "linked",
                entry.get("with_beacon", entry.get("beacons", entry.get("reachable", 0))),
            ),
        )
        try:
            return (max(0, int(linked or 0)), max(0, int(total or 0)))
        except (TypeError, ValueError):
            return None
    if isinstance(entry, (list, tuple)) and len(entry) >= 2:
        try:
            return (max(0, int(entry[0] or 0)), max(0, int(entry[1] or 0)))
        except (TypeError, ValueError):
            return None
    return None


def _extract_msg_status_pair(entry: Any) -> tuple[int, int] | None:
    """Extract ``(shown, total)`` from an ``fc_messages_status`` entry."""
    if not isinstance(entry, dict):
        return None
    shown = entry.get("acked", entry.get("shown", entry.get("delivered", entry.get("acked_count", 0))))
    total = entry.get(
        "targeted",
        entry.get("total", entry.get("recipient_count", entry.get("sent_to", entry.get("targets", 0)))),
    )
    try:
        return (max(0, int(shown or 0)), max(0, int(total or 0)))
    except (TypeError, ValueError):
        return None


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
    send_fc_message: Callable[[str, list[str], list[str]], None] | None = None
    get_quick_texts: Callable[[], list[str]] | None = None
    save_quick_texts: Callable[[list[str]], None] | None = None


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
        self._msg_group_vars: dict[str, tk.BooleanVar] = {}
        self._msg_hull_vars: dict[str, tk.BooleanVar] = {}
        self._msg_hull_keys: tuple[str, ...] = ()
        self._msg_hull_rebuild_count: int = 0
        self._msg_selected_hulls: set[str] = set()
        self._msg_reach: dict[str, Any] = {}
        self._msg_collapsed: bool = False
        self._msg_quick_buttons: list[ttk.Button] = []
        self._msg_quick_layout_key: tuple[int, ...] = ()
        self._last_sent_msg_id: int | None = None
        self._last_sent_msg_total: int = 0
        self._quick_texts: list[str] = []
        self._quick_edit_win: tk.Toplevel | None = None

        win = tk.Toplevel(parent)
        self.win = win
        win.title("FCTool Hub - Live Fleet Telemetry")
        win.geometry("920x740")
        win.minsize(760, 560)
        win.configure(bg=BG_DARK)
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda e: self.close())

        cfg = callbacks.get_cfg()
        self._build_header(cfg)
        self._build_status_strip()
        self._build_own_fleet_bar()
        self._build_conflict_bar()
        self._build_message_bar()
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
        if self._quick_edit_win is not None:
            try:
                if self._quick_edit_win.winfo_exists():
                    self._quick_edit_win.destroy()
            except tk.TclError:
                pass
            self._quick_edit_win = None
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
                        else self._msg_bar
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

    def _build_message_bar(self) -> None:
        box = tk.Frame(
            self.win, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        self._msg_bar = box
        box.pack(fill=tk.X, padx=10, pady=(0, 6))

        # Collapsible header row
        hdr = tk.Frame(box, bg=BG_PANEL)
        hdr.pack(fill=tk.X, padx=6, pady=(3, 2))
        tk.Label(
            hdr, text="Message pilots", font=_FONT_BOLD,
            fg=FG_ACCENT, bg=BG_PANEL, anchor="w",
        ).pack(side=tk.LEFT)
        self._btn_msg_toggle = ttk.Button(
            hdr, text="Hide", style="Dark.TButton",
            command=self._toggle_message_bar,
        )
        self._btn_msg_toggle.pack(side=tk.RIGHT)

        body = tk.Frame(box, bg=BG_PANEL)
        self._msg_body = body
        body.pack(fill=tk.X)

        # Group checkboxes (two compact rows)
        g_row1 = tk.Frame(body, bg=BG_PANEL)
        g_row1.pack(fill=tk.X, padx=6, pady=(2, 0))
        g_row2 = tk.Frame(body, bg=BG_PANEL)
        g_row2.pack(fill=tk.X, padx=6, pady=(0, 2))
        groups = hub_protocol.SHIP_MESSAGE_GROUPS
        split = (len(groups) + 1) // 2
        for idx, gkey in enumerate(groups):
            var = tk.BooleanVar(value=False)
            self._msg_group_vars[gkey] = var
            parent_row = g_row1 if idx < split else g_row2
            label = hub_protocol.SHIP_MESSAGE_GROUP_LABELS.get(gkey, gkey)
            tk.Checkbutton(
                parent_row, text=label, variable=var,
                command=self._on_msg_target_changed,
                font=("Consolas", 8), fg=FG_TEXT, bg=BG_PANEL,
                selectcolor=BG_ENTRY, activebackground=BG_PANEL,
                activeforeground=FG_TEXT,
            ).pack(side=tk.LEFT, padx=(0, 8))

        # Dynamic hulls row (dropdown menu with checkbuttons + selected summary)
        h_row = tk.Frame(body, bg=BG_PANEL)
        h_row.pack(fill=tk.X, padx=6, pady=(0, 3))
        self._msg_hull_mb = tk.Menubutton(
            h_row, text="Hulls (0)", font=("Consolas", 8),
            fg=FG_TEXT, bg=BG_ENTRY, activebackground=BG_PANEL,
            activeforeground=FG_ACCENT, relief=tk.RIDGE, bd=1,
            indicatoron=True,
        )
        self._msg_hull_menu = tk.Menu(
            self._msg_hull_mb, tearoff=False, bg=BG_ENTRY, fg=FG_TEXT,
            activebackground=BG_PANEL, activeforeground=FG_ACCENT,
            selectcolor=FG_ACCENT, font=("Consolas", 8),
        )
        self._msg_hull_mb.configure(menu=self._msg_hull_menu)
        self._msg_hull_mb.pack(side=tk.LEFT)
        self._lbl_msg_hulls = tk.Label(
            h_row, text="No hulls in fleet yet", font=("Consolas", 8),
            fg=FG_DIM, bg=BG_PANEL, anchor="w",
        )
        self._lbl_msg_hulls.pack(side=tk.LEFT, padx=(8, 0), fill=tk.X, expand=True)

        # Quick texts row (wraps onto multiple lines so buttons never clip at 760px / high DPI)
        self._msg_quick_row = tk.Frame(body, bg=BG_PANEL)
        self._msg_quick_row.pack(fill=tk.X, padx=6, pady=(0, 3))
        self._msg_quick_row.bind("<Configure>", self._on_quick_row_configure)
        initial_qt = (
            self._cb.get_quick_texts()
            if self._cb.get_quick_texts is not None
            else list(_DEFAULT_QUICK_TEXTS)
        )
        self._render_quick_texts(initial_qt)

        # Message input + Send button
        in_row = tk.Frame(body, bg=BG_PANEL)
        in_row.pack(fill=tk.X, padx=6, pady=(0, 3))
        self._msg_text_var = tk.StringVar()
        self._msg_text_var.trace_add("write", self._clamp_msg_text_len)
        self._msg_entry = tk.Entry(
            in_row, textvariable=self._msg_text_var, font=_FONT,
            bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
            relief=tk.RIDGE, bd=1,
        )
        self._msg_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self._msg_entry.bind("<Return>", lambda _e: self._on_send_fc_message())
        self._btn_msg_send = ttk.Button(
            in_row, text="Send", style="Dark.TButton",
            command=self._on_send_fc_message,
        )
        self._btn_msg_send.pack(side=tk.RIGHT)

        # Pre-send reach + post-send delivery status row
        st_row = tk.Frame(body, bg=BG_PANEL)
        st_row.pack(fill=tk.X, padx=6, pady=(0, 4))
        self._lbl_msg_reach = tk.Label(
            st_row, text="Select recipients above", font=("Consolas", 8),
            fg=FG_DIM, bg=BG_PANEL, anchor="w",
        )
        self._lbl_msg_reach.pack(side=tk.LEFT)
        self._lbl_msg_delivery = tk.Label(
            st_row, text="", font=("Consolas", 8, "bold"),
            fg=FG_DIM, bg=BG_PANEL, anchor="e",
        )
        self._lbl_msg_delivery.pack(side=tk.RIGHT)

    def _toggle_message_bar(self, collapsed: bool | None = None) -> None:
        if collapsed is None:
            new_state = not self._msg_collapsed
        else:
            new_state = bool(collapsed)
        self._msg_collapsed = new_state
        if new_state:
            self._msg_body.pack_forget()
            self._btn_msg_toggle.configure(text="Show")
        else:
            self._msg_body.pack(fill=tk.X)
            self._btn_msg_toggle.configure(text="Hide")
            self._reflow_quick_texts()

    def _clamp_msg_text_len(self, *_args: Any) -> None:
        val = self._msg_text_var.get()
        if len(val) > hub_protocol.MAX_FC_MESSAGE_LEN:
            self._msg_text_var.set(val[: hub_protocol.MAX_FC_MESSAGE_LEN])

    def _on_quick_row_configure(self, _event: Any = None) -> None:
        self._reflow_quick_texts()

    def _reflow_quick_texts(self) -> None:
        container = getattr(self, "_msg_quick_btns_frame", None)
        if container is None or not container.winfo_exists():
            return
        btns = getattr(self, "_msg_quick_buttons", None) or []
        if not btns:
            return
        try:
            avail_w = int(self._msg_quick_row.winfo_width())
            label_w = int(self._msg_quick_label.winfo_reqwidth()) + 4
            edit_w = int(self._msg_quick_edit_btn.winfo_reqwidth()) + 8
        except tk.TclError:
            return
        inner_w = avail_w - label_w - edit_w
        if inner_w <= 40:
            inner_w = 560
        rows: list[list[ttk.Button]] = [[]]
        cur_w = 0
        for btn in btns:
            try:
                bw = int(btn.winfo_reqwidth()) + 3
            except tk.TclError:
                bw = 80
            if rows[-1] and (cur_w + bw) > inner_w:
                rows.append([btn])
                cur_w = bw
            else:
                rows[-1].append(btn)
                cur_w += bw
        layout_key = tuple(len(r) for r in rows)
        if layout_key == self._msg_quick_layout_key:
            return
        self._msg_quick_layout_key = layout_key
        for child in container.winfo_children():
            child.grid_forget()
        for r_idx, row_btns in enumerate(rows):
            for c_idx, btn in enumerate(row_btns):
                btn.grid(row=r_idx, column=c_idx, padx=(0, 3), pady=(0, 2), sticky="w")

    def _render_quick_texts(self, texts: list[str]) -> None:
        clean_list = []
        for t in texts or ():
            c = hub_protocol.sanitize_fc_message_text(t)
            if c:
                clean_list.append(c)
        self._quick_texts = clean_list or list(_DEFAULT_QUICK_TEXTS)
        for w in self._msg_quick_row.winfo_children():
            w.destroy()
        self._msg_quick_label = tk.Label(
            self._msg_quick_row, text="Quick:", font=("Consolas", 8),
            fg=FG_DIM, bg=BG_PANEL,
        )
        self._msg_quick_label.pack(side=tk.LEFT, anchor="n", padx=(0, 4), pady=(2, 0))
        # Pack Edit... before quick-text buttons so it never clips at minsize 760.
        self._msg_quick_edit_btn = ttk.Button(
            self._msg_quick_row, text="Edit...", style="Dark.TButton",
            command=self._open_quick_text_editor,
        )
        self._msg_quick_edit_btn.pack(side=tk.RIGHT, anchor="n", padx=(4, 0))
        btns_frame = tk.Frame(self._msg_quick_row, bg=BG_PANEL)
        btns_frame.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._msg_quick_btns_frame = btns_frame
        self._msg_quick_buttons = []
        self._msg_quick_layout_key = ()
        for txt in self._quick_texts:
            btn = ttk.Button(
                btns_frame, text=txt, style="Dark.TButton",
                command=lambda _t=txt: self._fill_quick_text(_t),
            )
            self._msg_quick_buttons.append(btn)
        self._reflow_quick_texts()

    def _fill_quick_text(self, text: str) -> None:
        clean = hub_protocol.sanitize_fc_message_text(text)
        self._msg_text_var.set(clean)
        try:
            self._msg_entry.focus_set()
            self._msg_entry.icursor(tk.END)
        except tk.TclError:
            pass

    def _open_quick_text_editor(self) -> None:
        if self._quick_edit_win is not None:
            try:
                if self._quick_edit_win.winfo_exists():
                    self._quick_edit_win.lift()
                    self._quick_edit_win.focus_force()
                    return
            except tk.TclError:
                pass
        dlg = tk.Toplevel(self.win)
        self._quick_edit_win = dlg
        dlg.title("Edit Quick Texts")
        dlg.geometry("360x260")
        dlg.configure(bg=BG_DARK)
        dlg.transient(self.win)
        tk.Label(
            dlg, text="One quick text per line (max 120 chars each):",
            font=_FONT, fg=FG_TEXT, bg=BG_DARK, anchor="w",
        ).pack(fill=tk.X, padx=10, pady=(10, 4))
        tw = tk.Text(
            dlg, font=_FONT, bg=BG_ENTRY, fg=FG_WHITE,
            insertbackground=FG_WHITE, relief=tk.RIDGE, bd=1, height=8,
        )
        tw.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 8))
        tw.insert("1.0", "\n".join(self._quick_texts))

        btn_row = tk.Frame(dlg, bg=BG_DARK)
        btn_row.pack(fill=tk.X, padx=10, pady=(0, 10))

        def _save_qt() -> None:
            lines = tw.get("1.0", tk.END).splitlines()
            cleaned = [
                c for line in lines
                if (c := hub_protocol.sanitize_fc_message_text(line))
            ]
            if self._cb.save_quick_texts is not None:
                saved = self._cb.save_quick_texts(cleaned)
                if isinstance(saved, list):
                    cleaned = saved
            self._render_quick_texts(cleaned)
            dlg.destroy()
            self._quick_edit_win = None

        def _cancel_qt() -> None:
            dlg.destroy()
            self._quick_edit_win = None

        dlg.protocol("WM_DELETE_WINDOW", _cancel_qt)
        ttk.Button(btn_row, text="Save", style="Dark.TButton", command=_save_qt).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btn_row, text="Cancel", style="Dark.TButton", command=_cancel_qt).pack(side=tk.LEFT)
        ui_helpers.center_over(dlg, self.win)

    def _selected_msg_targets(self) -> tuple[list[str], list[str]]:
        groups = [
            g for g in hub_protocol.SHIP_MESSAGE_GROUPS
            if self._msg_group_vars.get(g) is not None and self._msg_group_vars[g].get()
        ]
        hulls = sorted(self._msg_selected_hulls, key=str.casefold)
        return groups, hulls

    def _on_msg_target_changed(self) -> None:
        self._update_msg_reach_label()

    def _on_msg_hull_toggled(self, hull: str) -> None:
        var = self._msg_hull_vars.get(hull)
        if var is not None and var.get():
            self._msg_selected_hulls.add(hull)
        else:
            self._msg_selected_hulls.discard(hull)
        self._update_msg_hull_summary()
        self._update_msg_reach_label()

    def _update_msg_hull_summary(self) -> None:
        sel = sorted(self._msg_selected_hulls, key=str.casefold)
        self._msg_hull_mb.configure(text=f"Hulls ({len(sel)})")
        if sel:
            self._lbl_msg_hulls.configure(text="Selected: " + ", ".join(sel), fg=FG_TEXT)
        elif self._msg_hull_vars:
            self._lbl_msg_hulls.configure(
                text=f"{len(self._msg_hull_vars)} hull(s) available", fg=FG_DIM
            )
        else:
            self._lbl_msg_hulls.configure(text="No hulls in fleet yet", fg=FG_DIM)

    def _refresh_message_reach(self, reach: Any) -> None:
        self._msg_reach = dict(reach) if isinstance(reach, dict) else {}
        by_hull = self._msg_reach.get("by_hull")
        hull_names: list[str] = []
        if isinstance(by_hull, dict):
            hull_names = sorted(
                (str(h).strip() for h in by_hull.keys() if str(h).strip()),
                key=str.casefold,
            )
        # Prune disappeared hulls from selection so stale hulls aren't sent.
        hull_set = set(hull_names)
        hull_keys = tuple(hull_names)
        self._msg_selected_hulls.intersection_update(hull_set)
        # Rebuild the Hulls menu ONLY when the hull key set changes (Y23).
        if hull_keys != self._msg_hull_keys:
            self._msg_hull_keys = hull_keys
            self._msg_hull_rebuild_count += 1
            new_vars: dict[str, tk.BooleanVar] = {}
            self._msg_hull_menu.delete(0, tk.END)
            for hull in hull_names:
                old_var = self._msg_hull_vars.get(hull)
                checked = bool(old_var.get()) if old_var is not None else (hull in self._msg_selected_hulls)
                var = old_var if old_var is not None else tk.BooleanVar(value=checked)
                if var.get() != checked:
                    var.set(checked)
                new_vars[hull] = var
                self._msg_hull_menu.add_checkbutton(
                    label=hull, variable=var,
                    command=lambda _h=hull: self._on_msg_hull_toggled(_h),
                )
            self._msg_hull_vars = new_vars
        self._update_msg_hull_summary()
        self._update_msg_reach_label()

    def _update_msg_reach_label(self) -> None:
        groups, hulls = self._selected_msg_targets()
        if not groups and not hulls:
            self._lbl_msg_reach.configure(text="Select recipients above", fg=FG_DIM)
            return
        reach = self._msg_reach if isinstance(self._msg_reach, dict) else {}
        by_group = reach.get("by_group") if isinstance(reach.get("by_group"), dict) else {}
        by_hull = reach.get("by_hull") if isinstance(reach.get("by_hull"), dict) else {}

        if "everyone" in groups:
            pair = _extract_reach_pair(by_group.get("everyone")) or _extract_reach_pair(reach)
            if pair is not None:
                linked, total = pair
                self._lbl_msg_reach.configure(
                    text=f"{linked} of {total} pilots have FCPilot",
                    fg=FG_TEXT if total > 0 else FG_DIM,
                )
            else:
                self._lbl_msg_reach.configure(text="Reach: waiting for fleet list", fg=FG_DIM)
            return

        if len(groups) == 1 and not hulls:
            g = groups[0]
            pair = _extract_reach_pair(by_group.get(g))
            if pair is not None:
                linked, total = pair
                noun = _GROUP_REACH_NOUNS.get(g, g)
                self._lbl_msg_reach.configure(
                    text=f"{linked} of {total} {noun} have FCPilot",
                    fg=FG_TEXT if total > 0 else FG_DIM,
                )
            else:
                self._lbl_msg_reach.configure(text="0 of 0 have FCPilot", fg=FG_DIM)
            return

        if not groups and len(hulls) == 1:
            h = hulls[0]
            pair = _extract_reach_pair(by_hull.get(h))
            if pair is not None:
                linked, total = pair
                self._lbl_msg_reach.configure(
                    text=f"{linked} of {total} {h} have FCPilot",
                    fg=FG_TEXT if total > 0 else FG_DIM,
                )
            else:
                self._lbl_msg_reach.configure(text=f"0 of 0 {h} have FCPilot", fg=FG_DIM)
            return

        # Multiple selections: compute exact union when total_ids/pilot_ids (or pilots/linked_pilots) are present.
        linked_sum = 0
        total_sum = 0
        found_any = False
        union_all: set[str] | None = set()
        union_linked: set[str] | None = set()
        for entry in [by_group.get(g) for g in groups] + [by_hull.get(h) for h in hulls]:
            if isinstance(entry, dict) and union_all is not None:
                raw_total_ids = entry.get("total_ids")
                raw_pilot_ids = entry.get("pilot_ids")
                if isinstance(raw_total_ids, (list, tuple, set)) and isinstance(raw_pilot_ids, (list, tuple, set)):
                    union_all.update(str(p).casefold() for p in raw_total_ids)
                    if union_linked is not None:
                        union_linked.update(str(p).casefold() for p in raw_pilot_ids)
                    found_any = True
                    continue
                if isinstance(entry.get("pilots"), (list, tuple, set)):
                    union_all.update(str(p).casefold() for p in entry["pilots"])
                    if isinstance(entry.get("linked_pilots"), (list, tuple, set)) and union_linked is not None:
                        union_linked.update(str(p).casefold() for p in entry["linked_pilots"])
                    else:
                        union_linked = None
                    found_any = True
                    continue
            union_all = None
            union_linked = None
            pair = _extract_reach_pair(entry)
            if pair is not None:
                linked_sum += pair[0]
                total_sum += pair[1]
                found_any = True
        if not found_any:
            self._lbl_msg_reach.configure(text="0 of 0 selected have FCPilot", fg=FG_DIM)
            return
        if union_all is not None and union_linked is not None:
            linked_val, total_val = len(union_linked), len(union_all)
        else:
            ev_pair = _extract_reach_pair(by_group.get("everyone")) or _extract_reach_pair(reach)
            if ev_pair is not None and ev_pair[1] > 0:
                linked_val = min(linked_sum, ev_pair[0])
                total_val = min(total_sum, ev_pair[1])
            else:
                linked_val, total_val = linked_sum, total_sum
        self._lbl_msg_reach.configure(
            text=f"{linked_val} of {total_val} selected have FCPilot",
            fg=FG_TEXT if total_val > 0 else FG_DIM,
        )

    def _on_send_fc_message(self) -> None:
        text = hub_protocol.sanitize_fc_message_text(self._msg_text_var.get())
        groups, hulls = self._selected_msg_targets()
        if not groups and not hulls:
            self.set_message_send_result("Select at least one group or hull.", is_error=True)
            return
        if not text:
            self.set_message_send_result("Enter a message first.", is_error=True)
            return
        self._lbl_msg_delivery.configure(text="Sending...", fg=FG_YELLOW)
        if self._cb.send_fc_message is not None:
            self._cb.send_fc_message(text, groups, hulls)

    def set_message_send_result(
        self, text: str, *, is_error: bool = False, is_rate_limit: bool = False
    ) -> None:
        if not self.exists():
            return
        color = FG_ORANGE if is_rate_limit else (FG_RED if is_error else FG_GREEN)
        self._lbl_msg_delivery.configure(text=str(text or ""), fg=color)

    def track_sent_fc_message(
        self, msg_id: int | None, shown: int, total: int
    ) -> None:
        if not self.exists():
            return
        self._last_sent_msg_id = msg_id
        self._last_sent_msg_total = max(0, int(total or 0))
        color = FG_GREEN if shown >= total and total > 0 else FG_YELLOW
        self._lbl_msg_delivery.configure(
            text=f"Shown to {max(0, int(shown or 0))} of {max(0, int(total or 0))}",
            fg=color,
        )

    def _refresh_message_delivery_from_snapshot(self, snap: dict[str, Any]) -> None:
        status_obj = snap.get("fc_messages_status")
        if status_obj is None:
            return
        target_id = self._last_sent_msg_id
        matched_entry: dict[str, Any] | None = None
        if isinstance(status_obj, dict):
            if target_id is not None:
                cand = status_obj.get(str(target_id))
                if cand is None:
                    cand = status_obj.get(target_id)
                if isinstance(cand, dict):
                    matched_entry = cand
            elif any(k in status_obj for k in ("acked", "shown", "delivered", "targeted", "total")):
                matched_entry = status_obj
            else:
                # Dict keyed by msg_id -> pick newest positive int key if none tracked yet
                best_id = -1
                for k, v in status_obj.items():
                    if not isinstance(v, dict):
                        continue
                    try:
                        kid = int(k)
                    except (TypeError, ValueError):
                        kid = 0
                    if kid >= best_id:
                        best_id = kid
                        matched_entry = v
        elif isinstance(status_obj, list) and status_obj:
            if target_id is not None:
                for item in status_obj:
                    if not isinstance(item, dict):
                        continue
                    if item.get("id") == target_id or item.get("msg_id") == target_id:
                        matched_entry = item
                        break
            else:
                # Use the last dict entry if none explicitly tracked
                for item in reversed(status_obj):
                    if isinstance(item, dict):
                        matched_entry = item
                        break
        if matched_entry is None:
            return
        pair = _extract_msg_status_pair(matched_entry)
        if pair is None:
            return
        shown, total = pair
        if total == 0 and self._last_sent_msg_total > 0:
            total = self._last_sent_msg_total
        color = FG_GREEN if (total > 0 and shown >= total) else FG_YELLOW
        self._lbl_msg_delivery.configure(text=f"Shown to {shown} of {total}", fg=color)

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
                    fill=tk.X, padx=10, pady=(0, 6), before=self._msg_bar
                )
        except tk.TclError:
            pass

    def _clear_telemetry_rows(self, banner: str, *, clear_room_state: bool = True) -> None:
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
        if not clear_room_state:
            return
        for var in self._msg_group_vars.values():
            try:
                var.set(False)
            except tk.TclError:
                pass
        self._msg_selected_hulls.clear()
        self._last_sent_msg_id = None
        self._last_sent_msg_total = 0
        self._lbl_msg_delivery.configure(text="", fg=FG_DIM)
        self._refresh_message_reach({})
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
        room_changed = bool(old_rid and new_rid != old_rid)
        if state:
            color = FG_GREEN if state == "connected" else (
                FG_RED if state in ("auth_error", "error") else FG_YELLOW
            )
            self._lbl_state.configure(text=state, fg=color)
            if room_changed:
                self._clear_telemetry_rows(
                    _state_banner(state, is_cofc=bool(self._room_meta.get("is_cofc_secret")))
                    if state in _CLEAR_STATES else "Connecting to room...",
                    clear_room_state=True,
                )
            elif state in _CLEAR_STATES:
                self._clear_telemetry_rows(
                    _state_banner(state, is_cofc=bool(self._room_meta.get("is_cofc_secret"))),
                    clear_room_state=(state in _ROOM_RESET_STATES),
                )
        elif room_changed:
            self._clear_telemetry_rows("Connecting to room...", clear_room_state=True)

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
        if "message_reach" in snap:
            self._refresh_message_reach(snap.get("message_reach"))
        self._refresh_message_delivery_from_snapshot(snap)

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
