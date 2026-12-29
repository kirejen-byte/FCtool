"""Non-grabbing reference window for FCToolHub FC controls and live telemetry.

Obeys the FCTool modal invariant: NEVER calls ``grab_set()`` so FCPreview
click-to-switch stays responsive while this window is open.
"""
from __future__ import annotations

import math
import time
import tkinter as tk
from dataclasses import dataclass
from tkinter import messagebox, ttk
from typing import Any, Callable

import cofc_link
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


def _state_banner(
    state: str,
    is_cofc: bool = False,
    *,
    is_cofc_session: bool = False,
) -> str:
    if state == "auth_error" and is_cofc_session:
        return "Reconnecting to Hub..."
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


_DEFAULT_QUICK_TEXTS: tuple[str, ...] = ()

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


_TWO_COL_BREAKPOINT = 860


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
    open_setup: Callable[[], None] | None = None
    toggle_popout: Callable[[], None] | None = None
    is_popped_out: Callable[[], bool] | None = None
    on_toggle_calls: Callable[[], None] | None = None
    get_saved_calls: Callable[[], list[dict[str, Any]]] | None = None
    save_calls_lists: Callable[[list[str], list[dict[str, Any]]], Any] | None = None
    open_calls_editor: Callable[[], None] | None = None
    get_doctrine_context: Callable[[], tuple[str, dict[int, set[str]]]] | None = None
    toggle_member_enabled: Callable[[bool], None] | None = None
    open_member_choose: Callable[[], None] | None = None
    open_member_roles: Callable[[], None] | None = None
    get_member_status: Callable[[], dict[str, Any]] | None = None
    probe_hub_me: Callable[[Callable[[dict[str, Any] | None], None]], None] | None = None
    open_fc_keys: Callable[[tk.Misc, dict[str, Any]], None] | None = None
    get_own_char_names: Callable[[], set[str]] | None = None
    get_fleet_controls: Callable[[], dict[str, Any]] | None = None
    set_fleet_controls: Callable[[str | None, bool | None], None] | None = None


_MAX_CONFLICT_ROWS = 1


def _fmt_dps(value: Any) -> str:
    try:
        v = float(value or 0.0)
    except (TypeError, ValueError):
        return "0"
    if not math.isfinite(v) or v <= 0:
        return "0"
    if v >= 1000.0:
        return f"{v / 1000.0:.1f}k"
    return f"{v:.0f}"


def _format_pilots_label(active: Any, total: Any) -> str:
    try:
        a = max(0, int(active or 0))
    except (TypeError, ValueError):
        a = 0
    try:
        t = max(0, int(total or 0))
    except (TypeError, ValueError):
        t = 0
    if t > 0:
        return f"{a} of {t} pilots"
    return f"{a} pilots"


_APP_TOOLTIP_DISCLAIMER = (
    "Measures whether guns land (tracking & range), "
    "not target resistances or tank."
)
_MIT_TOOLTIP_DISCLAIMER = (
    "How well hostile guns hit us. Large slow ships often show red. "
    "Does not show resistances or whether we hold."
)
_DPS_LAG_NOTE = (
    "Live DPS trails steady fire by ~6-14% while the newest packets are in flight."
)
_LIGHT_COLORS: dict[str, tuple[str, str]] = {
    "green": ("GREEN", FG_GREEN),
    "yellow": ("YELLOW", FG_YELLOW),
    "red": ("RED", FG_RED),
    "grey": ("GREY", FG_DIM),
}
_FOCUS_COLORS: dict[str, str] = {
    "FOCUSED": FG_GREEN,
    "SPLIT": FG_ORANGE,
    "AREA": FG_ACCENT,
}


def _safe_readout_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        f = float(value)
        if not math.isfinite(f):
            return default
        return max(0, int(round(f)))
    except (TypeError, ValueError, OverflowError):
        return default


def _format_cadence_ms(ms: Any) -> str:
    """Format an update cadence in milliseconds as friendly seconds."""
    if ms is None or isinstance(ms, bool):
        return "Updates every --"
    try:
        v = float(ms)
        if not math.isfinite(v) or v <= 0:
            return "Updates every --"
        secs = v / 1000.0
        txt = f"{secs:.0f}" if abs(secs - round(secs)) < 1e-6 else f"{secs:g}"
        return f"Updates every {txt} s"
    except (TypeError, ValueError, OverflowError):
        return "Updates every --"


def _format_role_display(role: Any) -> str:
    """Format wire role strings like ``squad_member`` for display only."""
    raw = str(role or "").strip()
    if not raw:
        return ""
    return raw.replace("_", " ").capitalize()


def _format_light_label(data: Any) -> tuple[str, str, str]:
    """Return ``(light_key, display_text, fg_color)`` for application/mitigation."""
    if not isinstance(data, dict):
        return "grey", "no data yet", FG_DIM
    light = str(data.get("light") or "grey").strip().lower()
    if light not in _LIGHT_COLORS:
        light = "grey"
    _word, color = _LIGHT_COLORS[light]
    score = data.get("score_pct")
    if light == "grey" or score is None or isinstance(score, bool):
        return "grey", "no data yet", FG_DIM
    try:
        pct = max(0, int(round(float(score))))
    except (TypeError, ValueError, OverflowError):
        return "grey", "no data yet", FG_DIM
    return light, f"{pct}%", color


def _format_readout_tooltip(kind: str, data: Any) -> str:
    """Build hover tooltip text for Application or Mitigation lights."""
    disclaimer = _APP_TOOLTIP_DISCLAIMER if kind == "app" else _MIT_TOOLTIP_DISCLAIMER
    title = "Application" if kind == "app" else "Mitigation"
    if not isinstance(data, dict):
        return f"{title}: no data yet\n{_DPS_LAG_NOTE}\n{disclaimer}"
    light, text, _color = _format_light_label(data)
    word = _LIGHT_COLORS.get(light, ("GREY", FG_DIM))[0]
    tip_val = f"{word} {text}" if light != "grey" else "GREY --"
    shots = _safe_readout_int(data.get("shots"))
    pilots = _safe_readout_int(data.get("pilots"))
    misses = _safe_readout_int(data.get("misses"))
    q = data.get("quality") if isinstance(data.get("quality"), dict) else {}
    lines = [
        f"{title}: {tip_val} ({shots} shots, {pilots} pilots)",
        (
            f"Graze {_safe_readout_int(q.get('graze'))} · "
            f"Glance {_safe_readout_int(q.get('glance'))} · "
            f"Hit {_safe_readout_int(q.get('hit'))} · "
            f"Pen {_safe_readout_int(q.get('pen'))} · "
            f"Smash {_safe_readout_int(q.get('smash'))} · "
            f"Wreck {_safe_readout_int(q.get('wreck'))} · "
            f"Miss {misses}"
        ),
    ]
    note = str(data.get("note") or "").strip()
    if note:
        lines.append(f"Note: {note}")
    if light == "grey" and not note:
        lines.append("Not enough gun shots for a verdict.")
    lines.append(_DPS_LAG_NOTE)
    lines.append(disclaimer)
    return "\n".join(lines)


def _format_measured_line(snap: dict[str, Any], combat: dict[str, Any]) -> str:
    measured = _safe_readout_int(combat.get("measured_pilots", snap.get("active_beacons", 0)))
    fleet = _safe_readout_int(combat.get("fleet_pilots")) if "fleet_pilots" in combat else _safe_readout_int(snap.get("total_beacons", 0))
    base = f"based on {measured} of {fleet} pilots" if fleet > 0 else f"based on {measured} pilots"
    notes: list[str] = []
    for key in ("application", "mitigation"):
        sub = combat.get(key)
        if isinstance(sub, dict):
            n = str(sub.get("note") or "").strip()
            if n and n not in notes:
                notes.append(n)
    if notes:
        return f"{base} · {'; '.join(notes)}"
    return base


class HubTelemetryPanel:
    """Compact live telemetry panel for the Hub tab, pop-out, or standalone window."""

    def __init__(
        self,
        parent: tk.Misc,
        callbacks: HubPanelCallbacks,
        *,
        container: tk.Misc | None = None,
        mode: str = "standalone",
    ) -> None:
        self._cb = callbacks
        self._mode = mode if mode in ("standalone", "tab", "popout") else "standalone"
        self._owns_window = container is None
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
        self._msg_status_is_error: bool = False
        self._quick_texts: list[str] = []
        self._quick_edit_win: tk.Toplevel | None = None
        self._setup_dlg: Any = None
        self._middle_two_col: bool | None = None
        self._middle_resize_after: str | None = None
        self._btn_popout: ttk.Button | None = None
        self._btn_calls: ttk.Button | None = None
        self._using_fast_calls: bool = True
        self._legacy_msg_frame: tk.Frame | None = None
        self._calls_strip: Any = None
        self._fleet_ended: bool = False
        self._last_conn_state: str = ""
        self._pilot_count: int = 0

        if container is None:
            win = tk.Toplevel(parent)
            self.win: tk.Misc = win
            win.title("FCTool Hub - Live Fleet Telemetry")
            win.geometry("1000x700")
            win.minsize(760, 560)
            win.configure(bg=BG_DARK)
            win.protocol("WM_DELETE_WINDOW", self.close)
            win.bind("<Escape>", lambda e: self.close())
        else:
            self.win = container

        self._root_frame = tk.Frame(self.win, bg=BG_DARK)
        self._root_frame.pack(fill=tk.BOTH, expand=True)

        self._ensure_compact_styles()
        self._build_top_bar()
        self._build_member_bar()
        self._build_message_status_row()
        self._build_own_fleet_bar()
        self._build_conflict_bar()
        self._build_middle_section()
        self._build_tabs()
        self._apply_room_action_buttons(self._room_meta)
        self._apply_middle_layout(two_col=False)
        self._root_frame.bind("<Configure>", self._on_root_configure)

        if self._owns_window:
            ui_helpers.center_over(self.win, parent)  # type: ignore[arg-type]

    def exists(self) -> bool:
        try:
            if self._owns_window:
                return bool(self.win.winfo_exists())
            return bool(self._root_frame.winfo_exists())
        except tk.TclError:
            return False

    def bring_to_front(self) -> None:
        if not self.exists():
            return
        try:
            if self._owns_window or self._mode == "popout":
                self.win.deiconify()  # type: ignore[attr-defined]
                self.win.lift()       # type: ignore[attr-defined]
                self.win.focus_force()
        except tk.TclError:
            pass

    def close(self) -> None:
        tid = getattr(self, "_msg_text_trace_id", None)
        if tid is not None:
            self._msg_text_trace_id = None
            try:
                self._msg_text_var.trace_remove("write", tid)
            except tk.TclError:
                pass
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
        if self._middle_resize_after is not None:
            try:
                self.win.after_cancel(self._middle_resize_after)
            except tk.TclError:
                pass
            self._middle_resize_after = None
        if self._quick_edit_win is not None:
            try:
                if self._quick_edit_win.winfo_exists():
                    self._quick_edit_win.destroy()
            except tk.TclError:
                pass
            self._quick_edit_win = None
        if self._setup_dlg is not None:
            try:
                self._setup_dlg.close()
            except Exception:
                pass
            self._setup_dlg = None
        if self._owns_window:
            try:
                if self.win.winfo_exists():
                    self.win.destroy()
            except tk.TclError:
                pass
            try:
                self._cb.on_close()
            except Exception:
                pass
        else:
            try:
                if self._root_frame.winfo_exists():
                    self._root_frame.destroy()
            except tk.TclError:
                pass

    def capture_draft_state(self) -> dict[str, Any]:
        """Snapshot unsent message drafts, selections, collapse flag, and subtab."""
        groups, hulls = self._selected_msg_targets()
        try:
            subtab = int(self._notebook.index(self._notebook.select()))
        except Exception:
            subtab = 0
        try:
            msg_text = str(self._msg_text_var.get() or "")
        except Exception:
            msg_text = ""
        return {
            "msg_text": msg_text,
            "msg_groups": list(groups),
            "msg_hulls": list(hulls),
            "msg_collapsed": bool(self._msg_collapsed),
            "calls_draft": (
                self._calls_strip.capture_draft_state()
                if self._calls_strip is not None else {}
            ),
            "using_fast_calls": bool(self._using_fast_calls),
            "calls_connected": bool(getattr(self._calls_strip, "_connected", False)),
            "active_subtab": subtab,
        }

    def restore_draft_state(self, state: dict[str, Any] | None) -> None:
        """Restore draft state captured before a tab <-> pop-out rebuild."""
        if not isinstance(state, dict) or not self.exists():
            return
        groups = set(str(g) for g in (state.get("msg_groups") or ()))
        for gkey, var in self._msg_group_vars.items():
            try:
                var.set(gkey in groups)
            except tk.TclError:
                pass
        saved_hulls = [str(h) for h in (state.get("msg_hulls") or ()) if str(h).strip()]
        if saved_hulls:
            self._msg_selected_hulls.update(saved_hulls)
            for hull in saved_hulls:
                var = self._msg_hull_vars.get(hull)
                if var is not None:
                    try:
                        var.set(True)
                    except tk.TclError:
                        pass
            self._update_msg_hull_summary()
        self._update_msg_reach_label()
        if "msg_text" in state:
            try:
                self._msg_text_var.set(str(state.get("msg_text") or ""))
            except tk.TclError:
                pass
        if "msg_collapsed" in state:
            self._toggle_message_bar(bool(state.get("msg_collapsed")))
        if "using_fast_calls" in state:
            self._set_fast_calls_mode(bool(state["using_fast_calls"]))
        if self._calls_strip is not None:
            if isinstance(state.get("calls_draft"), dict):
                self._calls_strip.restore_draft_state(state.get("calls_draft"))
            if "calls_connected" in state:
                self._calls_strip.set_connected(bool(state["calls_connected"]))
        if "active_subtab" in state:
            try:
                idx = int(state["active_subtab"])
                tabs = self._notebook.tabs()
                if 0 <= idx < len(tabs):
                    self._notebook.select(idx)
            except Exception:
                pass

    # -- UI construction ----------------------------------------------------

    def _ensure_compact_styles(self) -> None:
        try:
            style = ttk.Style(self.win)
            style.configure(
                "HubCompact.TButton",
                background=BG_ENTRY,
                foreground=FG_TEXT,
                font=("Consolas", 8),
                borderwidth=1,
                padding=(3, 1),
            )
            style.map(
                "HubCompact.TButton",
                background=[("active", BORDER_COLOR)],
                foreground=[("active", FG_WHITE)],
            )
        except tk.TclError:
            pass

    def _build_top_bar(self) -> None:
        bar = tk.Frame(
            self._root_frame, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        self._top_bar = bar
        bar.pack(fill=tk.X, padx=6, pady=(4, 1))

        # Right-aligned controls packed first so they NEVER clip at 760px / high DPI.
        right = tk.Frame(bar, bg=BG_PANEL)
        right.pack(side=tk.RIGHT, padx=(6, 6), pady=2)
        self._top_right = right

        if self._mode == "tab":
            self._btn_popout = ttk.Button(
                right, text="Pop out", style="HubCompact.TButton",
                command=self._on_toggle_popout,
            )
            self._btn_popout.pack(side=tk.RIGHT, padx=(4, 0))
        elif self._mode == "popout":
            self._btn_popout = ttk.Button(
                right, text="Bring back", style="HubCompact.TButton",
                command=self._on_toggle_popout,
            )
            self._btn_popout.pack(side=tk.RIGHT, padx=(4, 0))

        self._btn_setup = ttk.Button(
            right, text="Setup", style="HubCompact.TButton",
            command=self._on_open_setup,
        )
        self._btn_setup.pack(side=tk.RIGHT, padx=(4, 0))

        self._btn_calls = ttk.Button(
            right, text="Message", style="HubCompact.TButton",
            command=self._on_toggle_calls,
        )
        if self._cb.on_toggle_calls is not None:
            self._btn_calls.pack(side=tk.RIGHT, padx=(4, 0))

        self._btn_start_join = ttk.Button(
            right, text="Start / Join", style="HubCompact.TButton",
            command=self._on_quick_start_join,
        )
        self._btn_close_leave = ttk.Button(
            right, text="Leave", style="HubCompact.TButton",
            command=self._on_close_or_leave,
        )

        # Left-aligned status / code / pilots summary.
        left = tk.Frame(bar, bg=BG_PANEL)
        left.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 4), pady=2)

        self._lbl_state_dot = tk.Label(
            left, text="\u25cf", font=("Consolas", 10, "bold"),
            fg=FG_DIM, bg=BG_PANEL,
        )
        self._lbl_state_dot.pack(side=tk.LEFT, padx=(0, 3))
        self._lbl_state = tk.Label(
            left, text="Idle", font=_FONT_BOLD, fg=FG_DIM, bg=BG_PANEL,
        )
        self._lbl_state.pack(side=tk.LEFT, padx=(0, 10))

        self._lbl_code = tk.Label(
            left, text="No room", font=_FONT_TITLE, fg=FG_ACCENT, bg=BG_PANEL,
        )
        self._lbl_code.pack(side=tk.LEFT, padx=(0, 5))
        self._btn_copy_code = ttk.Button(
            left, text="Copy", style="HubCompact.TButton", width=5,
            command=self._on_copy_member,
        )
        self._btn_copy_code.pack(side=tk.LEFT, padx=(0, 10))

        self._lbl_beacons = tk.Label(
            left, text="0 pilots", font=_FONT, fg=FG_DIM, bg=BG_PANEL,
        )
        self._lbl_beacons.pack(side=tk.LEFT, padx=(0, 4))

    def _build_member_bar(self) -> None:
        bar = tk.Frame(
            self._root_frame, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        self._member_bar = bar
        # Hidden until a hub URL is configured (packed right under _top_bar).
        self._member_enabled_var = tk.BooleanVar(value=True)
        tk.Label(
            bar, text="My ships:", font=_FONT_BOLD, fg=FG_ACCENT, bg=BG_PANEL,
        ).pack(side=tk.LEFT, padx=(8, 6), pady=2)
        self._lbl_member_status = tk.Label(
            bar, text="waiting for a code in the MOTD", font=_FONT, fg=FG_DIM,
            bg=BG_PANEL, anchor="w",
        )
        self._lbl_member_status.pack(side=tk.LEFT, fill=tk.X, expand=True, pady=2)
        ui_helpers.attach_tooltip(self._lbl_member_status, "")
        self._btn_member_choose = ttk.Button(
            bar, text="choose...", style="HubCompact.TButton",
            command=self._on_open_member_choose,
        )
        self._btn_member_choose.pack(side=tk.RIGHT, padx=(4, 6), pady=1)
        self._btn_member_roles = ttk.Button(
            bar, text="My roles", style="HubCompact.TButton",
            command=self._on_open_member_roles,
        )
        self._btn_member_roles.pack(side=tk.RIGHT, padx=(4, 2), pady=1)
        self._chk_member_send = tk.Checkbutton(
            bar, text="send my ships", variable=self._member_enabled_var,
            command=self._on_toggle_member_enabled,
            font=_FONT, fg=FG_TEXT, bg=BG_PANEL,
            activebackground=BG_PANEL, activeforeground=FG_WHITE,
            selectcolor=BG_ENTRY, bd=0, highlightthickness=0,
        )
        self._chk_member_send.pack(side=tk.RIGHT, padx=(4, 2), pady=1)
        # Pack fit label LAST so a long fit line can never hide the checkbox (J9-2).
        self._lbl_member_fit = tk.Label(
            bar, text="", font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL, anchor="e",
        )
        self._lbl_member_fit.pack(side=tk.RIGHT, padx=(4, 6), pady=2)
        ui_helpers.attach_tooltip(self._lbl_member_fit, "")
        if callable(self._cb.get_member_status):
            try:
                self.update_member_status(self._cb.get_member_status())
            except Exception:
                pass

    def _on_toggle_member_enabled(self) -> None:
        if callable(self._cb.toggle_member_enabled):
            self._cb.toggle_member_enabled(bool(self._member_enabled_var.get()))

    def _on_open_member_choose(self) -> None:
        if callable(self._cb.open_member_choose):
            self._cb.open_member_choose()

    def _on_open_member_roles(self) -> None:
        if callable(self._cb.open_member_roles):
            self._cb.open_member_roles()

    def update_member_status(self, summary: dict[str, Any] | None) -> None:
        if not self.exists():
            return
        bar = getattr(self, "_member_bar", None)
        if bar is None:
            return
        info = summary if isinstance(summary, dict) else {}
        has_url = bool(info.get("has_url"))
        try:
            if not has_url:
                if bar.winfo_manager():
                    bar.pack_forget()
                return
            if not bar.winfo_manager():
                bar.pack(fill=tk.X, padx=6, pady=(0, 1), after=self._top_bar)
            en = bool(info.get("enabled", True))
            if bool(self._member_enabled_var.get()) != en:
                self._member_enabled_var.set(en)
            line = str(info.get("line") or "")
            linked = int(info.get("linked") or 0)
            fg = FG_GREEN if (en and linked > 0) else (FG_DIM if not en else FG_TEXT)
            self._lbl_member_status.configure(text=line, fg=fg)
            ui_helpers.update_tooltip(self._lbl_member_status, str(info.get("tooltip") or ""))
            fit_lbl = getattr(self, "_lbl_member_fit", None)
            if fit_lbl is not None:
                fit_txt = str(info.get("fit_line") or "") if en else ""
                fit_st = str(info.get("fit_status") or "")
                fit_fg = FG_GREEN if fit_st == "match" else (FG_ORANGE if fit_st == "no_match" else FG_DIM)
                fit_lbl.configure(text=fit_txt, fg=fit_fg)
                ui_helpers.update_tooltip(fit_lbl, str(info.get("fit_tooltip") or ""))
        except tk.TclError:
            pass

    def _build_message_status_row(self) -> None:
        row = tk.Frame(self._root_frame, bg=BG_DARK)
        self._msg_status_row = row
        row.pack(fill=tk.X, padx=8, pady=(0, 1))
        self._msg_lbl = tk.Label(
            row, text="", font=("Consolas", 8), fg=FG_DIM, bg=BG_DARK,
            anchor="w", justify="left", wraplength=920,
        )
        self._msg_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._msg_lbl.bind("<Button-1>", self._on_msg_lbl_click)

    def _build_own_fleet_bar(self) -> None:
        self._own_fleet_bar = tk.Frame(
            self._root_frame, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=FG_ACCENT, highlightthickness=1,
        )
        tk.Label(
            self._own_fleet_bar,
            text="You have your own fleet now",
            font=_FONT_BOLD, fg=FG_ACCENT, bg=BG_PANEL, anchor="w",
        ).pack(side=tk.LEFT, padx=(8, 12), pady=3)
        ttk.Button(
            self._own_fleet_bar,
            text="Start room",
            style="Dark.TButton",
            command=self._on_start_own_fleet,
        ).pack(side=tk.RIGHT, padx=(0, 8), pady=2)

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
                        else self._middle_frame
                    )
                    self._own_fleet_bar.pack(
                        fill=tk.X, padx=8, pady=(0, 3), before=target
                    )
            else:
                if self._own_fleet_bar.winfo_manager():
                    self._own_fleet_bar.pack_forget()
        except tk.TclError:
            pass

    def _build_conflict_bar(self) -> None:
        self._conflict_bar = tk.Frame(
            self._root_frame, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=FG_ORANGE, highlightthickness=1,
        )
        self._conflict_bar.bind("<Enter>", lambda _e: None)
        self._conflict_bar.bind("<Leave>", self._on_conflict_bar_leave)

    def _build_middle_section(self) -> None:
        mid = tk.Frame(self._root_frame, bg=BG_DARK)
        self._middle_frame = mid
        mid.pack(fill=tk.X, padx=6, pady=(0, 3))

        self._summary_box = tk.Frame(
            mid, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        self._build_summary_card(self._summary_box)

        self._msg_bar = tk.Frame(
            mid, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        self._build_message_bar_contents(self._msg_bar)

    def _build_summary_card(self, box: tk.Frame) -> None:
        dps_row = tk.Frame(box, bg=BG_PANEL)
        dps_row.pack(fill=tk.X, padx=6, pady=(3, 1))
        self._lbl_out_dps = tk.Label(
            dps_row, text="OUT  --", font=("Consolas", 10, "bold"),
            fg=FG_GREEN, bg=BG_PANEL, anchor="w",
        )
        self._lbl_out_dps.pack(side=tk.LEFT, padx=(0, 8))
        self._lbl_focus_pct = tk.Label(
            dps_row, text="Focus --", font=_FONT_BOLD,
            fg=FG_TEXT, bg=BG_PANEL, anchor="w",
        )
        self._lbl_focus_pct.pack(side=tk.LEFT, padx=(0, 10))
        self._lbl_in_dps = tk.Label(
            dps_row, text="IN  --", font=("Consolas", 10, "bold"),
            fg=FG_ORANGE, bg=BG_PANEL, anchor="w",
        )
        self._lbl_in_dps.pack(side=tk.LEFT)

        self._lbl_combat_head = tk.Label(
            box, text="Waiting for the first data from your pilots...", font=("Consolas", 8),
            fg=FG_DIM, bg=BG_PANEL, anchor="w", justify="left", wraplength=340,
        )
        self._lbl_combat_head.pack(fill=tk.X, padx=6, pady=(0, 1))

        # Step 1b status lights slot (packed before meta_row only when fc_readouts is advertised).
        # Stack Application and Mitigation vertically so col0 stays within 343 px
        # even at 1000x700 with tk scaling 1.5 / 2.0 (Windows 150% DPI).
        self._summary_lights_slot = tk.Frame(box, bg=BG_PANEL)
        lights_row = tk.Frame(self._summary_lights_slot, bg=BG_PANEL)
        lights_row.pack(fill=tk.X, pady=(0, 1))

        self._app_frame = tk.Frame(lights_row, bg=BG_PANEL)
        self._app_frame.pack(side=tk.TOP, anchor="w")
        self._lbl_app_title = tk.Label(
            self._app_frame, text="Application ", font=("Consolas", 8),
            fg=FG_TEXT, bg=BG_PANEL, bd=0, padx=0, pady=0,
        )
        self._lbl_app_title.pack(side=tk.LEFT)
        self._lbl_app_dot = tk.Label(
            self._app_frame, text="\u25cf", font=("Consolas", 9, "bold"),
            fg=FG_DIM, bg=BG_PANEL, bd=0, padx=0, pady=0,
        )
        self._lbl_app_dot.pack(side=tk.LEFT, padx=(0, 2))
        self._lbl_app_val = tk.Label(
            self._app_frame, text="no data yet", font=("Consolas", 8, "bold"),
            fg=FG_DIM, bg=BG_PANEL, bd=0, padx=0, pady=0,
        )
        self._lbl_app_val.pack(side=tk.LEFT)

        self._mit_frame = tk.Frame(lights_row, bg=BG_PANEL)
        self._mit_frame.pack(side=tk.TOP, anchor="w")
        self._lbl_mit_title = tk.Label(
            self._mit_frame, text="Mitigation ", font=("Consolas", 8),
            fg=FG_TEXT, bg=BG_PANEL, bd=0, padx=0, pady=0,
        )
        self._lbl_mit_title.pack(side=tk.LEFT)
        self._lbl_mit_dot = tk.Label(
            self._mit_frame, text="\u25cf", font=("Consolas", 9, "bold"),
            fg=FG_DIM, bg=BG_PANEL, bd=0, padx=0, pady=0,
        )
        self._lbl_mit_dot.pack(side=tk.LEFT, padx=(0, 2))
        self._lbl_mit_val = tk.Label(
            self._mit_frame, text="no data yet", font=("Consolas", 8, "bold"),
            fg=FG_DIM, bg=BG_PANEL, bd=0, padx=0, pady=0,
        )
        self._lbl_mit_val.pack(side=tk.LEFT)

        self._lbl_measured_pilots = tk.Label(
            self._summary_lights_slot, text="", font=("Consolas", 8),
            fg=FG_DIM, bg=BG_PANEL, anchor="w", justify="left", wraplength=330,
        )
        self._lbl_measured_pilots.pack(fill=tk.X, pady=(0, 1))

        # Step 5 / AS2: compact clickable FITS compliance row (hidden until hub advertises fit_check).
        self._fits_slot = tk.Frame(box, bg=BG_PANEL)
        self._lbl_fits = tk.Label(
            self._fits_slot, text="", font=("Consolas", 8, "bold"),
            fg=FG_DIM, bg=BG_PANEL, anchor="w", justify="left", wraplength=280, cursor="hand2",
        )
        self._lbl_fits.pack(fill=tk.X, pady=(0, 1))
        def _on_fits_slot_configure(event: Any) -> None:
            if event.widget is not self._fits_slot:
                return
            w = int(getattr(event, "width", 0) or 0)
            if w > 1:
                try:
                    self._lbl_fits.configure(wraplength=max(120, w - 8))
                except tk.TclError:
                    pass
        self._fits_slot.bind("<Configure>", _on_fits_slot_configure, add="+")
        self._on_fits_click: Callable[[], Any] | None = None
        self._lbl_fits.bind("<Button-1>", lambda _e: self._handle_fits_click())

        self._app_tip_widgets = (self._lbl_app_title, self._lbl_app_dot, self._lbl_app_val)
        self._mit_tip_widgets = (self._lbl_mit_title, self._lbl_mit_dot, self._lbl_mit_val)
        app_default_tip = _format_readout_tooltip("app", None)
        mit_default_tip = _format_readout_tooltip("mit", None)
        for w in self._app_tip_widgets:
            ui_helpers.attach_tooltip(w, app_default_tip)
        for w in self._mit_tip_widgets:
            ui_helpers.attach_tooltip(w, mit_default_tip)

        meta_row = tk.Frame(box, bg=BG_PANEL)
        self._summary_meta_row = meta_row
        meta_row.pack(fill=tk.X, padx=6, pady=(0, 2))
        self._lbl_fcs = tk.Label(
            meta_row, text="FCs: 0", font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL,
        )
        self._lbl_fcs.pack(side=tk.LEFT, padx=(0, 10))
        self._lbl_interval = tk.Label(
            meta_row, text="Updates every --", font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL,
        )
        self._lbl_interval.pack(side=tk.LEFT)
        self._lbl_cofcs = tk.Label(
            box, text="", font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL,
            anchor="w", justify="left", wraplength=740,
        )

    def _build_message_bar_contents(self, box: tk.Frame) -> None:
        from calls_panel import CallsStrip

        legacy = tk.Frame(box, bg=BG_PANEL)
        self._legacy_msg_frame = legacy

        initial_qt = (
            self._cb.get_quick_texts()
            if self._cb.get_quick_texts is not None
            else list(_DEFAULT_QUICK_TEXTS)
        )
        initial_sc = (
            self._cb.get_saved_calls()
            if self._cb.get_saved_calls is not None
            else []
        )
        self._calls_strip = CallsStrip(
            box,
            compact=False,
            connected=False,
            on_send=self._on_calls_strip_send,
            on_open_editor=self._on_open_calls_editor,
            on_update_saved=self._on_calls_update_saved,
            get_doctrine_context=self._cb.get_doctrine_context,
            quick_texts=initial_qt,
            saved_calls=initial_sc,
        )
        self._calls_strip.pack(fill=tk.BOTH, expand=True)

        # Collapsible header row
        hdr = tk.Frame(legacy, bg=BG_PANEL)
        hdr.pack(fill=tk.X, padx=5, pady=(2, 0))
        tk.Label(
            hdr, text="Message pilots", font=_FONT_BOLD,
            fg=FG_ACCENT, bg=BG_PANEL, anchor="w",
        ).pack(side=tk.LEFT)
        self._btn_msg_toggle = ttk.Button(
            hdr, text="Hide", style="HubCompact.TButton",
            command=self._toggle_message_bar,
        )
        self._btn_msg_toggle.pack(side=tk.RIGHT)

        body = tk.Frame(legacy, bg=BG_PANEL)
        self._msg_body = body
        body.pack(fill=tk.X)

        # Group checkboxes (two compact rows)
        g_row1 = tk.Frame(body, bg=BG_PANEL)
        g_row1.pack(fill=tk.X, padx=5, pady=(0, 0))
        g_row2 = tk.Frame(body, bg=BG_PANEL)
        g_row2.pack(fill=tk.X, padx=5, pady=(0, 0))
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
                activeforeground=FG_TEXT, pady=0, padx=2,
            ).pack(side=tk.LEFT, padx=(0, 3))

        # Dynamic hulls row (dropdown menu with checkbuttons + selected summary)
        h_row = tk.Frame(body, bg=BG_PANEL)
        h_row.pack(fill=tk.X, padx=5, pady=(0, 1))
        self._msg_hull_mb = tk.Menubutton(
            h_row, text="Hulls (0)", font=("Consolas", 8),
            fg=FG_TEXT, bg=BG_ENTRY, activebackground=BG_PANEL,
            activeforeground=FG_ACCENT, relief=tk.RIDGE, bd=1,
            indicatoron=True, pady=0,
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
        self._lbl_msg_hulls.pack(side=tk.LEFT, padx=(5, 0), fill=tk.X, expand=True)

        # Quick texts row (wraps onto multiple lines so buttons never clip at 760px / high DPI)
        self._msg_quick_row = tk.Frame(body, bg=BG_PANEL)
        self._msg_quick_row.pack(fill=tk.X, padx=5, pady=(0, 1))
        self._msg_quick_row.bind("<Configure>", self._on_quick_row_configure)
        initial_qt = (
            self._cb.get_quick_texts()
            if self._cb.get_quick_texts is not None
            else list(_DEFAULT_QUICK_TEXTS)
        )
        self._render_quick_texts(initial_qt)

        # Message input + Send button
        in_row = tk.Frame(body, bg=BG_PANEL)
        in_row.pack(fill=tk.X, padx=5, pady=(0, 1))
        self._msg_text_var = tk.StringVar()
        self._msg_text_trace_id: str | None = self._msg_text_var.trace_add(
            "write", self._clamp_msg_text_len
        )
        self._msg_entry = tk.Entry(
            in_row, textvariable=self._msg_text_var, font=_FONT,
            bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
            relief=tk.RIDGE, bd=1,
        )
        self._msg_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))
        self._msg_entry.bind("<Return>", lambda _e: self._on_send_fc_message())
        self._btn_msg_send = ttk.Button(
            in_row, text="Send", style="HubCompact.TButton",
            command=self._on_send_fc_message,
        )
        self._btn_msg_send.pack(side=tk.RIGHT)
        self._btn_msg_save = ttk.Button(
            in_row, text="Save", style="HubCompact.TButton",
            command=self._on_save_legacy_quick_text,
        )
        self._btn_msg_save.pack(side=tk.RIGHT, padx=(0, 3))

        # Pre-send reach + post-send delivery status row
        st_row = tk.Frame(body, bg=BG_PANEL)
        st_row.pack(fill=tk.X, padx=5, pady=(0, 2))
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

    def _on_root_configure(self, event: Any = None) -> None:
        if event is not None and event.widget is not self._root_frame:
            return
        if self._middle_resize_after is not None:
            return
        try:
            self._middle_resize_after = self.win.after_idle(self._sync_middle_layout)
        except tk.TclError:
            self._middle_resize_after = None

    def _sync_middle_layout(self) -> None:
        self._middle_resize_after = None
        if not self.exists():
            return
        try:
            w = int(self._root_frame.winfo_width())
        except tk.TclError:
            return
        if w <= 1:
            return
        self._apply_middle_layout(two_col=(w >= _TWO_COL_BREAKPOINT))
        try:
            self._msg_lbl.configure(wraplength=max(280, w - 24))
        except tk.TclError:
            pass

    def _apply_middle_layout(self, *, two_col: bool) -> None:
        if self._middle_two_col is two_col:
            return
        self._middle_two_col = two_col
        try:
            self._summary_box.grid_forget()
            self._msg_bar.grid_forget()
            if two_col:
                self._middle_frame.columnconfigure(0, weight=6, uniform="hubmid")
                self._middle_frame.columnconfigure(1, weight=14, uniform="hubmid")
                self._summary_box.grid(row=0, column=0, sticky="nsew", padx=(0, 4), pady=0)
                self._msg_bar.grid(row=0, column=1, sticky="nsew", padx=(4, 0), pady=0)
                self._lbl_combat_head.configure(wraplength=310)
                self._lbl_measured_pilots.configure(wraplength=330)
            else:
                self._middle_frame.columnconfigure(0, weight=1, uniform="")
                self._middle_frame.columnconfigure(1, weight=0, uniform="")
                self._summary_box.grid(row=0, column=0, sticky="ew", padx=0, pady=(0, 4))
                self._msg_bar.grid(row=1, column=0, sticky="ew", padx=0, pady=0)
                self._lbl_combat_head.configure(wraplength=700)
                self._lbl_measured_pilots.configure(wraplength=700)
        except tk.TclError:
            pass
        self._reflow_quick_texts()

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
        for idx, btn in enumerate(btns):
            try:
                bw = int(btn.winfo_reqwidth()) + 2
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
                btn.grid(row=r_idx, column=c_idx, padx=(0, 2), pady=(0, 1), sticky="w")

    def _render_quick_texts(self, texts: list[str]) -> None:
        clean_list = []
        for t in texts or ():
            c = hub_protocol.sanitize_fc_message_text(t)
            if c:
                clean_list.append(c)
        self._quick_texts = clean_list
        for w in self._msg_quick_row.winfo_children():
            w.destroy()
        self._msg_quick_label = tk.Label(
            self._msg_quick_row, text="Saved:", font=("Consolas", 8),
            fg=FG_DIM, bg=BG_PANEL,
        )
        self._msg_quick_label.pack(side=tk.LEFT, anchor="n", padx=(0, 4), pady=(2, 0))
        # Pack Edit... before quick-text buttons so it never clips at minsize 760.
        self._msg_quick_edit_btn = ttk.Button(
            self._msg_quick_row, text="Edit...", style="HubCompact.TButton",
            command=self._open_quick_text_editor,
        )
        self._msg_quick_edit_btn.pack(side=tk.RIGHT, anchor="n", padx=(4, 0))
        btns_frame = tk.Frame(self._msg_quick_row, bg=BG_PANEL)
        btns_frame.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._msg_quick_btns_frame = btns_frame
        self._msg_quick_buttons = []
        self._msg_quick_layout_key = ()
        if not self._quick_texts:
            tk.Label(
                btns_frame, text="Type a message and press Save to keep it here.",
                font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL, anchor="w",
            ).grid(row=0, column=0, sticky="w")
            return
        for txt in self._quick_texts:
            btn = ttk.Button(
                btns_frame, text=txt, style="HubCompact.TButton",
                command=lambda _t=txt: self._fill_quick_text(_t),
            )
            self._msg_quick_buttons.append(btn)
        self._reflow_quick_texts()

    def _on_save_legacy_quick_text(self) -> None:
        import fast_calls
        clean = hub_protocol.sanitize_fc_message_text(self._msg_text_var.get())
        if not clean:
            return
        if fast_calls.is_quick_text_saved(clean, self._quick_texts):
            self._lbl_msg_delivery.configure(text="Already saved.", fg=FG_DIM)
            return
        if len(self._quick_texts) >= fast_calls.MAX_QUICK_TEXTS:
            self._lbl_msg_delivery.configure(
                text=f"Text-only saved messages full (max {fast_calls.MAX_QUICK_TEXTS}).",
                fg=FG_ORANGE,
            )
            return
        updated = list(self._quick_texts) + [clean]
        if self._cb.save_quick_texts is not None:
            saved = self._cb.save_quick_texts(updated)
            if isinstance(saved, list):
                updated = saved
        self._render_quick_texts(updated)
        self._lbl_msg_delivery.configure(text="Saved.", fg=FG_GREEN)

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
        self._last_sent_msg_id = None
        self._last_sent_msg_total = 0
        self._msg_status_is_error = False
        self._lbl_msg_delivery.configure(text="Sending...", fg=FG_YELLOW)
        if self._cb.send_fc_message is not None:
            self._cb.send_fc_message(text, groups, hulls)

    def _on_toggle_calls(self) -> None:
        if self._cb.on_toggle_calls is not None:
            self._cb.on_toggle_calls()

    def _on_calls_strip_send(
        self,
        text: str,
        groups: list[str],
        hulls: list[str],
        desc: str = "",
        *,
        targets: list[Any] | tuple[Any, ...] | None = None,
    ) -> bool | None:
        self._last_sent_msg_id = None
        self._last_sent_msg_total = 0
        self._msg_status_is_error = False
        if self._cb.send_fc_message is not None:
            return self._cb.send_fc_message(
                text, groups, hulls, desc=desc, targets=targets  # type: ignore[call-arg]
            )
        return None

    def _on_open_calls_editor(self) -> None:
        if self._cb.open_calls_editor is not None:
            self._cb.open_calls_editor()
        else:
            self._open_quick_text_editor()

    def _on_calls_update_saved(
        self, quick_texts: list[str], saved_calls: list[dict[str, Any]]
    ) -> None:
        if self._cb.save_calls_lists is not None:
            self._cb.save_calls_lists(quick_texts, saved_calls)
        elif self._cb.save_quick_texts is not None:
            self._cb.save_quick_texts(quick_texts)
        self._render_quick_texts(quick_texts)

    def _set_fast_calls_mode(self, enabled: bool) -> None:
        want = bool(enabled)
        btn_calls = self._btn_calls
        if btn_calls is not None:
            try:
                if want and self._cb.on_toggle_calls is not None:
                    if not btn_calls.winfo_manager():
                        btn_calls.pack(side=tk.RIGHT, padx=(4, 0), after=self._btn_setup)
                else:
                    if btn_calls.winfo_manager():
                        btn_calls.pack_forget()
            except tk.TclError:
                pass
        if want == self._using_fast_calls:
            return
        self._using_fast_calls = want
        legacy = self._legacy_msg_frame
        strip = self._calls_strip
        if legacy is None or strip is None:
            return
        try:
            if want:
                if legacy.winfo_manager():
                    legacy.pack_forget()
                if not strip.winfo_manager():
                    strip.pack(fill=tk.BOTH, expand=True)
            else:
                if strip.winfo_manager():
                    strip.pack_forget()
                if not legacy.winfo_manager():
                    legacy.pack(fill=tk.X)
        except tk.TclError:
            pass

    def set_calls_waiting(self, waiting: bool, queued: int = 0) -> None:
        if not self.exists() or self._calls_strip is None:
            return
        self._calls_strip.set_waiting(waiting, queued=queued)

    def begin_calls_send(self) -> None:
        self._last_sent_msg_id = None
        self._last_sent_msg_total = 0
        self._msg_status_is_error = False
        if self.exists():
            try:
                self._lbl_msg_delivery.configure(text="", fg=FG_DIM)
            except tk.TclError:
                pass
            if self._calls_strip is not None:
                self._calls_strip.begin_send()

    def restore_failed_call(
        self,
        text: str,
        groups: list[str],
        hulls: list[str],
        *,
        targets: list[Any] | tuple[Any, ...] | None = None,
    ) -> bool:
        if not self.exists() or self._calls_strip is None:
            return False
        return bool(self._calls_strip.restore_failed_call(text, groups, hulls, targets=targets))

    def set_calls_last_status(self, text: str, color: str = FG_DIM) -> None:
        if not self.exists() or self._calls_strip is None:
            return
        self._calls_strip.set_last_status(text, color)

    def update_calls_config(
        self, quick_texts: list[str], saved_calls: list[dict[str, Any]]
    ) -> None:
        if not self.exists():
            return
        self._render_quick_texts(quick_texts)
        if self._calls_strip is not None:
            self._calls_strip.update_config(quick_texts, saved_calls)

    def set_calls_hotkey_hint(self, has_hotkey: bool) -> None:
        if self._calls_strip is not None:
            self._calls_strip.set_calls_hotkey_hint(bool(has_hotkey))

    def clear_calls_after_send(self) -> None:
        if not self.exists() or self._calls_strip is None:
            return
        self._calls_strip.clear_after_send()

    def set_message_send_result(
        self,
        text: str,
        *,
        is_error: bool = False,
        is_rate_limit: bool = False,
        waiting_count: int = 0,
    ) -> None:
        if not self.exists():
            return
        color = FG_ORANGE if is_rate_limit else (FG_RED if is_error else FG_GREEN)
        self._msg_status_is_error = bool(is_error and not is_rate_limit)
        self._lbl_msg_delivery.configure(text=str(text or ""), fg=color)
        if self._calls_strip is not None:
            if is_rate_limit:
                self._calls_strip.set_waiting(True, queued=max(0, int(waiting_count or 0)))
            elif waiting_count > 0:
                self._calls_strip.set_waiting(True, queued=int(waiting_count))
                self._calls_strip.set_last_status(
                    str(text or ""), color, is_error=self._msg_status_is_error
                )
            else:
                self._calls_strip.set_waiting(False, queued=0)
                self._calls_strip.set_last_status(
                    str(text or ""), color, is_error=self._msg_status_is_error
                )

    def track_sent_fc_message(
        self,
        msg_id: int | None,
        shown: int,
        total: int,
        desc: str = "",
        *,
        waiting_count: int = 0,
        text: str = "",
        groups: list[str] | tuple[str, ...] = (),
        hulls: list[str] | tuple[str, ...] = (),
    ) -> None:
        if not self.exists():
            return
        valid_id = (
            msg_id
            if isinstance(msg_id, int) and not isinstance(msg_id, bool) and msg_id > 0
            else None
        )
        self._msg_status_is_error = False
        if valid_id is None:
            self._last_sent_msg_id = None
            self._last_sent_msg_total = 0
        else:
            self._last_sent_msg_id = valid_id
            self._last_sent_msg_total = max(0, int(total or 0))
        color = FG_GREEN if shown >= total and total > 0 else FG_YELLOW
        self._lbl_msg_delivery.configure(
            text=f"Shown to {max(0, int(shown or 0))} of {max(0, int(total or 0))}",
            fg=color,
        )
        if self._calls_strip is not None:
            if waiting_count > 0:
                self._calls_strip.set_waiting(True, queued=int(waiting_count))
            else:
                self._calls_strip.set_waiting(False, queued=0)
            try:
                self._calls_strip.track_sent_message(
                    valid_id, shown, total, desc=desc if valid_id is not None else "",
                    text=text, groups=groups, hulls=hulls,
                )
            except TypeError:
                self._calls_strip.track_sent_message(
                    valid_id, shown, total, desc=desc if valid_id is not None else ""
                )

    def _refresh_message_delivery_from_snapshot(self, snap: dict[str, Any]) -> None:
        # AD1: Never overwrite an active error status until the next send click.
        if self._msg_status_is_error:
            return
        # AD1: Never grab another call's or another FC's status when we have no msg_id.
        target_id = self._last_sent_msg_id
        if target_id is None:
            return
        status_obj = snap.get("fc_messages_status")
        if status_obj is None:
            return
        matched_entry: dict[str, Any] | None = None
        if isinstance(status_obj, dict):
            cand = status_obj.get(str(target_id))
            if cand is None:
                cand = status_obj.get(target_id)
            if isinstance(cand, dict):
                matched_entry = cand
        elif isinstance(status_obj, list) and status_obj:
            for item in status_obj:
                if isinstance(item, dict) and (
                    item.get("id") == target_id
                    or item.get("msg_id") == target_id
                    or item.get("message_id") == target_id
                ):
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
        # AF4: Create cyno banner above the inner notebook so it shows on EVERY tab.
        self._cyno_frame = tk.Frame(
            self._root_frame, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=FG_ORANGE, highlightthickness=1,
        )
        nb = ttk.Notebook(self._root_frame, style="Dark.TNotebook")
        self._notebook = nb
        nb.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0, 4))

        # 1. Combat — balanced 2-row grid so neither table collapses to h=1.
        t_combat = tk.Frame(nb, bg=BG_DARK)
        nb.add(t_combat, text="Combat")
        t_combat.columnconfigure(0, weight=1)
        t_combat.rowconfigure(1, weight=1, uniform="combat_tbl")
        t_combat.rowconfigure(3, weight=1, uniform="combat_tbl")
        tk.Label(t_combat, text="Our targets (our DPS)", font=("Consolas", 8, "bold"),
                 fg=FG_ACCENT, bg=BG_DARK, anchor="w").grid(row=0, column=0, sticky="ew", padx=6, pady=(2, 0))
        self._tree_targets = self._make_tree(
            t_combat,
            (("target", "Target", 180), ("ship", "Ship", 120),
             ("dps10", "DPS 10s", 80), ("dps30", "DPS 30s", 80),
             ("share", "Focus %", 70), ("miss", "Miss %", 70),
             ("qual", "G / H / W", 130)),
            height=4,
            grid_row=1,
        )
        self._tree_targets.tag_configure("app_green", foreground=FG_GREEN)
        self._tree_targets.tag_configure("app_yellow", foreground=FG_YELLOW)
        self._tree_targets.tag_configure("app_red", foreground=FG_RED)
        self._tree_targets.tag_configure("app_grey", foreground=FG_TEXT)
        tk.Label(t_combat, text="Our pilots under fire", font=("Consolas", 8, "bold"),
                 fg=FG_ORANGE, bg=BG_DARK, anchor="w").grid(row=2, column=0, sticky="ew", padx=6, pady=(2, 0))
        self._tree_incoming = self._make_tree(
            t_combat,
            (("pilot", "Pilot", 180), ("ship", "Ship", 120), ("role", "Role", 100),
             ("dps10", "DPS 10s", 80), ("dps30", "DPS 30s", 80),
             ("att", "Attackers", 80)),
            height=4,
            grid_row=3,
        )

        # 2. EWAR — balanced 2-row grid so neither table collapses to h=1.
        t_ewar = tk.Frame(nb, bg=BG_DARK)
        nb.add(t_ewar, text="EWAR")
        t_ewar.columnconfigure(0, weight=1)
        t_ewar.rowconfigure(1, weight=1, uniform="ewar_tbl")
        t_ewar.rowconfigure(3, weight=1, uniform="ewar_tbl")
        tk.Label(t_ewar, text="Outgoing EWAR by Hostile Target", font=("Consolas", 8, "bold"),
                 fg=FG_ACCENT, bg=BG_DARK, anchor="w").grid(row=0, column=0, sticky="ew", padx=6, pady=(2, 0))
        self._tree_ewar_out = self._make_tree(
            t_ewar,
            (("target", "Target", 180), ("ship", "Ship", 110),
             ("jam", "Jam", 55), ("scram", "Scram", 55), ("dis", "Point", 55),
             ("neut", "Neut", 55), ("nos", "Nos", 55), ("gjs", "GJ/s", 70),
             ("pilots", "Pilots", 60)),
            height=4,
            grid_row=1,
        )
        tk.Label(t_ewar, text="Incoming EWAR on Friendlies", font=("Consolas", 8, "bold"),
                 fg=FG_RED, bg=BG_DARK, anchor="w").grid(row=2, column=0, sticky="ew", padx=6, pady=(2, 0))
        self._tree_ewar_in = self._make_tree(
            t_ewar,
            (("pilot", "Pilot", 180), ("ship", "Ship", 110), ("role", "Role", 90),
             ("jam", "Jam", 55), ("scram", "Scram", 55), ("dis", "Point", 55),
             ("neut", "Neut", 55), ("nos", "Nos", 55), ("gjs", "GJ/s", 70)),
            height=4,
            grid_row=3,
        )
        self._lbl_ewar_note = tk.Label(
            t_ewar,
            text="EVE does not log webs, painters, damps or disruptors, so they are not shown.",
            font=("Consolas", 8), fg=FG_DIM, bg=BG_DARK, anchor="w",
        )
        self._lbl_ewar_note.grid(row=4, column=0, sticky="ew", padx=6, pady=(1, 2))

        # 3. Pilots (SYS-15: dead "Wrong weapon or ammo" section removed).
        t_beacons = tk.Frame(nb, bg=BG_DARK)
        nb.add(t_beacons, text="Pilots")
        t_beacons.columnconfigure(0, weight=1)
        t_beacons.rowconfigure(1, weight=1)
        b_head = tk.Frame(t_beacons, bg=BG_DARK)
        b_head.grid(row=0, column=0, sticky="ew", padx=6, pady=(2, 0))
        tk.Label(b_head, text="Connected pilots", font=("Consolas", 8, "bold"),
                 fg=FG_ACCENT, bg=BG_DARK).pack(side=tk.LEFT)
        ttk.Button(b_head, text="Mute / unmute pilot", style="HubCompact.TButton",
                   command=self._on_toggle_mute).pack(side=tk.RIGHT)
        self._tree_beacons = self._make_tree(
            t_beacons,
            (("pilot", "Pilot", 180), ("ship", "Ship", 120), ("role", "Role", 100),
             ("fleet", "In Fleet", 70), ("state", "State", 90),
             ("age", "Age s", 70), ("pkts", "Packets", 70)),
            height=8,
            grid_row=1,
        )

        # 4. Events
        t_events = tk.Frame(nb, bg=BG_DARK)
        nb.add(t_events, text="Events")
        self._txt_events = tk.Text(
            t_events, bg=BG_ENTRY, fg=FG_TEXT, font=_FONT, wrap=tk.WORD,
            state=tk.DISABLED, relief=tk.RIDGE, bd=1,
        )
        self._txt_events.pack(fill=tk.BOTH, expand=True, padx=6, pady=4)

    def _make_tree(
        self,
        parent: tk.Misc,
        cols: tuple[tuple[str, str, int], ...],
        *,
        height: int,
        grid_row: int | None = None,
    ) -> ttk.Treeview:
        wrap = tk.Frame(parent, bg=BG_DARK)
        if grid_row is not None:
            wrap.grid(row=grid_row, column=0, sticky="nsew", padx=6, pady=1)
        else:
            wrap.pack(fill=tk.BOTH, expand=True, padx=6, pady=1)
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

    def _on_toggle_popout(self) -> None:
        if self._cb.toggle_popout is not None:
            self._cb.toggle_popout()

    def _on_open_setup(self) -> None:
        if self._cb.open_setup is not None:
            self._cb.open_setup()
            return
        # Standalone fallback: open a singleton HubSetupDialog directly.
        from hub_tab import HubSetupDialog
        dlg = self._setup_dlg
        if dlg is not None and dlg.exists():
            dlg.refresh_from_cfg()
            dlg.update_room_meta(self._room_meta)
            dlg.bring_to_front()
            return
        self._setup_dlg = HubSetupDialog(
            self.win,
            self._cb,
            room_meta=self._room_meta,
            on_close=lambda: setattr(self, "_setup_dlg", None),
        )

    def _on_quick_start_join(self) -> None:
        cfg = dict(self._cb.get_cfg() or {})
        if not str(cfg.get("url") or "").strip():
            self._on_open_setup()
            return
        self._cb.start_room("", "")

    def _on_copy_member(self) -> None:
        code = str(self._room_meta.get("member_code") or "")
        if code:
            self._cb.copy_text(code)
            self.set_message(f"Copied member code {code}.", FG_GREEN)
        else:
            self.set_message("No active room code.", FG_ORANGE)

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
            n = max(0, int(getattr(self, "_pilot_count", 0) or 0))
            parent = None
            win_obj = getattr(self, "win", None) or getattr(self, "frame", None)
            if win_obj is not None:
                try:
                    parent = win_obj.winfo_toplevel()
                except Exception:
                    parent = win_obj
            if n == 0:
                prompt = "Close the hub room?"
            else:
                noun = "pilot" if n == 1 else "pilots"
                prompt = (
                    f"Close the hub room for all {n} {noun}? "
                    "They stop sending until you open a new one."
                )
            if not messagebox.askyesno("Close hub room", prompt, parent=parent):
                return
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
        has_room = bool(meta.get("room_id"))
        if has_room:
            if bool(meta.get("is_owner")):
                self._btn_close_leave.configure(text="Close for everyone")
            else:
                self._btn_close_leave.configure(text="Leave")
            if self._btn_start_join.winfo_manager():
                self._btn_start_join.pack_forget()
            if not self._btn_close_leave.winfo_manager():
                self._btn_close_leave.pack(side=tk.RIGHT, padx=(4, 0))
        else:
            if self._btn_close_leave.winfo_manager():
                self._btn_close_leave.pack_forget()
            if not self._btn_start_join.winfo_manager():
                self._btn_start_join.pack(side=tk.RIGHT, padx=(4, 0))
        if self._setup_dlg is not None and self._setup_dlg.exists():
            self._setup_dlg.update_room_meta(meta)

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
                        row, text="Use the other one", style="HubCompact.TButton",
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
                    fill=tk.X, padx=8, pady=(0, 3), before=self._middle_frame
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
            self._tree_beacons,
        ):
            tree.delete(*tree.get_children())
        self._lbl_out_dps.configure(text="OUT  --", fg=FG_GREEN)
        self._lbl_in_dps.configure(text="IN  --", fg=FG_ORANGE)
        self._lbl_focus_pct.configure(text="Focus --", fg=FG_TEXT)
        self._reset_readout_lights()
        self._tree_targets.heading("qual", text="G / H / W")
        self._lbl_combat_head.configure(text=banner)
        if banner:
            try:
                if not self._lbl_combat_head.winfo_manager():
                    self._lbl_combat_head.pack(
                        fill=tk.X, padx=6, pady=(0, 1), before=self._summary_meta_row
                    )
            except tk.TclError:
                pass
        elif self._lbl_combat_head.winfo_manager():
            try:
                self._lbl_combat_head.pack_forget()
            except tk.TclError:
                pass
        self._lbl_beacons.configure(text="0 pilots")
        self._pilot_count = 0
        self._lbl_fcs.configure(text="FCs: 0")
        self._lbl_interval.configure(text="Updates every --")
        self._update_cofcs_line(None)
        self._fleet_ended = False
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
        self._msg_status_is_error = False
        self._lbl_msg_delivery.configure(text="", fg=FG_DIM)
        self._refresh_message_reach({})
        if self._calls_strip is not None:
            self._calls_strip.reset_room_state()
        self._set_fast_calls_mode(True)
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
            self._cyno_frame.pack(fill=tk.X, padx=6, pady=(0, 3), before=self._notebook)
        if self._cyno_tick_after is None:
            self._cyno_tick_after = self.win.after(1000, self._on_cyno_tick)

    def _on_cyno_tick(self) -> None:
        self._cyno_tick_after = None
        if not self.exists():
            return
        self._refresh_cyno_banner()

    # -- updates ------------------------------------------------------------

    def _handle_fits_click(self) -> None:
        cb = getattr(self, "_on_fits_click", None)
        if callable(cb):
            cb()

    def set_fit_compliance(
        self,
        agg: dict[str, Any] | None,
        *,
        on_click: Callable[[], Any] | None = None,
    ) -> None:
        """Show/update the Step 5 FITS compliance readout row on the Hub summary card."""
        if on_click is not None:
            self._on_fits_click = on_click
        slot = getattr(self, "_fits_slot", None)
        lbl = getattr(self, "_lbl_fits", None)
        if slot is None or lbl is None or not self.exists():
            return
        try:
            if not agg:
                if slot.winfo_manager():
                    slot.pack_forget()
                return
            light = str(agg.get("light") or "grey")
            col = {
                "green": FG_GREEN,
                "yellow": FG_YELLOW,
                "red": FG_RED,
            }.get(light, FG_DIM)
            lbl.configure(text=str(agg.get("summary") or ""), fg=col)
            if not slot.winfo_manager():
                meta = getattr(self, "_summary_meta_row", None)
                if meta is not None and meta.winfo_exists():
                    slot.pack(fill=tk.X, padx=6, pady=(0, 1), before=meta)
                else:
                    slot.pack(fill=tk.X, padx=6, pady=(0, 1))
        except tk.TclError:
            pass

    def _on_msg_lbl_click(self, _event: Any = None) -> None:
        try:
            txt = str(self._msg_lbl.cget("text") or "")
        except Exception:
            return
        if "Hub > Setup" in txt or "Set Hub URL" in txt:
            self._on_open_setup()

    def set_message(self, text: str, color: str = FG_DIM) -> None:
        if not self.exists():
            return
        s = str(text or "")
        clickable = ("Hub > Setup" in s or "Set Hub URL" in s)
        self._msg_lbl.configure(
            text=s, fg=color, cursor=("hand2" if clickable else "")
        )

    def update_room_meta(self, meta: dict[str, Any] | None, state: str = "") -> None:
        if not self.exists():
            return
        old_rid = self._room_meta.get("room_id")
        self._room_meta = dict(meta or {})
        new_rid = self._room_meta.get("room_id")
        code = str(self._room_meta.get("member_code") or "").strip()
        self._lbl_code.configure(text=(f"Code {code}" if code else ("In room" if new_rid else "No room")))
        self._apply_room_action_buttons(self._room_meta)
        room_changed = bool(old_rid and new_rid != old_rid)
        if state:
            self._last_conn_state = state
            if state == "connected" and self._fleet_ended:
                self._lbl_state_dot.configure(fg=FG_ORANGE)
                self._lbl_state.configure(text="Fleet ended", fg=FG_ORANGE)
            else:
                color = FG_GREEN if state == "connected" else (
                    FG_RED if state in ("auth_error", "error") else (
                        FG_DIM if state == "idle" else FG_YELLOW
                    )
                )
                self._lbl_state_dot.configure(fg=color)
                self._lbl_state.configure(text=state.capitalize(), fg=color)
            if room_changed:
                self._fleet_ended = False
                self._clear_telemetry_rows(
                    _state_banner(
                        state,
                        is_cofc=bool(self._room_meta.get("is_cofc_secret")),
                        is_cofc_session=bool(self._room_meta.get("is_cofc_session")),
                    )
                    if state in _CLEAR_STATES else "Connecting to room...",
                    clear_room_state=True,
                )
            elif state in _CLEAR_STATES:
                self._clear_telemetry_rows(
                    _state_banner(
                        state,
                        is_cofc=bool(self._room_meta.get("is_cofc_secret")),
                        is_cofc_session=bool(self._room_meta.get("is_cofc_session")),
                    ),
                    clear_room_state=(state in _ROOM_RESET_STATES),
                )
            if self._calls_strip is not None and (not new_rid or state in _ROOM_RESET_STATES):
                self._calls_strip.set_connected(False)
        elif room_changed:
            self._fleet_ended = False
            self._clear_telemetry_rows("Connecting to room...", clear_room_state=True)
        elif not new_rid and self._calls_strip is not None:
            self._calls_strip.set_connected(False)

    def append_event_line(self, line: str) -> None:
        if not self.exists():
            return
        self._txt_events.configure(state=tk.NORMAL)
        self._txt_events.insert("1.0", f"{line}\n")
        if int(self._txt_events.index("end-1c").split(".")[0]) > 200:
            self._txt_events.delete("201.0", tk.END)
        self._txt_events.configure(state=tk.DISABLED)

    def _reset_readout_lights(self) -> None:
        self._lbl_app_dot.configure(fg=FG_DIM)
        self._lbl_app_val.configure(text="no data yet", fg=FG_DIM)
        self._lbl_mit_dot.configure(fg=FG_DIM)
        self._lbl_mit_val.configure(text="no data yet", fg=FG_DIM)
        self._lbl_measured_pilots.configure(text="")
        app_tip = _format_readout_tooltip("app", None)
        mit_tip = _format_readout_tooltip("mit", None)
        for w in self._app_tip_widgets:
            ui_helpers.update_tooltip(w, app_tip)
        for w in self._mit_tip_widgets:
            ui_helpers.update_tooltip(w, mit_tip)
        try:
            if self._summary_lights_slot.winfo_manager():
                self._summary_lights_slot.pack_forget()
        except tk.TclError:
            pass

    def _apply_readout_lights(self, snap: dict[str, Any], combat: dict[str, Any]) -> None:
        app_data = combat.get("application")
        mit_data = combat.get("mitigation")
        _al, app_txt, app_col = _format_light_label(app_data)
        _ml, mit_txt, mit_col = _format_light_label(mit_data)
        self._lbl_app_dot.configure(fg=app_col)
        self._lbl_app_val.configure(text=app_txt, fg=app_col)
        self._lbl_mit_dot.configure(fg=mit_col)
        self._lbl_mit_val.configure(text=mit_txt, fg=mit_col)
        self._lbl_measured_pilots.configure(text=_format_measured_line(snap, combat))
        app_tip = _format_readout_tooltip("app", app_data)
        mit_tip = _format_readout_tooltip("mit", mit_data)
        for w in self._app_tip_widgets:
            ui_helpers.update_tooltip(w, app_tip)
        for w in self._mit_tip_widgets:
            ui_helpers.update_tooltip(w, mit_tip)
        try:
            if not self._summary_lights_slot.winfo_manager():
                self._summary_lights_slot.pack(
                    fill=tk.X, padx=6, pady=(0, 1), before=self._summary_meta_row
                )
        except tk.TclError:
            pass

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

    def _update_cofcs_line(self, entries: Any) -> None:
        lbl = getattr(self, "_lbl_cofcs", None)
        if lbl is None:
            return
        own_names: set[str] = set()
        cb_own = getattr(self._cb, "get_own_char_names", None)
        if callable(cb_own):
            try:
                own_names = set(cb_own() or ())
            except Exception:
                own_names = set()
        line = cofc_link.format_cofcs_line(entries, own_names)
        try:
            lbl.configure(text=line)
            if line:
                if not lbl.winfo_manager():
                    lbl.pack(fill=tk.X, padx=6, pady=(0, 2), after=self._summary_meta_row)
            elif lbl.winfo_manager():
                lbl.pack_forget()
        except tk.TclError:
            pass

    def update_snapshot(self, snap: dict[str, Any] | None) -> None:
        if not self.exists():
            return
        self._latest_snap = snap
        if not isinstance(snap, dict):
            self._clear_telemetry_rows("Waiting for Hub data...", clear_room_state=False)
            return

        if "is_owner" in snap and isinstance(snap["is_owner"], bool):
            self._room_meta["is_owner"] = snap["is_owner"]
        self._apply_room_action_buttons(self._room_meta)
        self._update_conflict_bar(snap.get("conflicts"))
        if "message_reach" in snap:
            self._refresh_message_reach(snap.get("message_reach"))
        self._refresh_message_delivery_from_snapshot(snap)

        code = str(snap.get("member_code") or "").strip()
        if code:
            self._lbl_code.configure(text=f"Code {code}")
        elif snap.get("room_id"):
            self._lbl_code.configure(text="In room")
        try:
            self._pilot_count = max(0, int(snap.get("active_beacons", 0) or 0))
        except (TypeError, ValueError):
            self._pilot_count = 0
        self._lbl_beacons.configure(
            text=_format_pilots_label(snap.get("active_beacons", 0), snap.get("total_beacons", 0))
        )
        self._lbl_fcs.configure(text=f"FCs: {snap.get('connected_fcs', 0)}")
        self._update_cofcs_line(snap.get("cofcs"))
        fleet_ended = bool(snap.get("fleet_ended") is True)
        prev_ended = bool(self._fleet_ended)
        self._fleet_ended = fleet_ended
        if fleet_ended:
            self._lbl_state_dot.configure(fg=FG_ORANGE)
            self._lbl_state.configure(text="Fleet ended", fg=FG_ORANGE)
        elif prev_ended and self._last_conn_state:
            st = self._last_conn_state
            color = FG_GREEN if st == "connected" else (
                FG_RED if st in ("auth_error", "error") else (
                    FG_DIM if st == "idle" else FG_YELLOW
                )
            )
            self._lbl_state_dot.configure(fg=color)
            self._lbl_state.configure(text=st.capitalize(), fg=color)

        self._lbl_interval.configure(text=_format_cadence_ms(snap.get("adaptive_interval_ms")))
        if snap.get("tidi") is not None and self._setup_dlg is not None and self._setup_dlg.exists():
            self._setup_dlg.set_tidi(snap["tidi"])

        raw_combat = snap.get("combat")
        combat = raw_combat if isinstance(raw_combat, dict) else {}
        raw_features = snap.get("features")
        has_readouts = (
            isinstance(raw_features, (list, tuple, set, frozenset))
            and "fc_readouts" in raw_features
        )
        if isinstance(raw_features, (list, tuple, set, frozenset)):
            has_fast_calls = "fast_calls" in raw_features
            self._set_fast_calls_mode(has_fast_calls)
        elif (
            (self._last_conn_state == "connected" or snap.get("status") == "open")
            and self._last_conn_state not in ("connecting", "reconnecting", "disconnected", "error")
        ):
            # Connected legacy hub that does not send features at all.
            has_fast_calls = False
            self._set_fast_calls_mode(False)
        else:
            # Missing features while connecting or unknown: keep current bar.
            has_fast_calls = self._using_fast_calls
        if has_fast_calls and self._calls_strip is not None:
            if snap.get("status", "open") == "open" and self._last_conn_state not in _ROOM_RESET_STATES:
                self._calls_strip.set_connected(True)
            if "message_reach" in snap:
                self._calls_strip.update_reach(snap.get("message_reach"))
            self._calls_strip.update_status_from_snapshot(snap)
        self._lbl_out_dps.configure(
            text=f"OUT  {_fmt_dps(combat.get('applied_dps_10s', 0))}", fg=FG_GREEN
        )
        self._lbl_in_dps.configure(
            text=f"IN  {_fmt_dps(combat.get('incoming_dps_10s', 0))}", fg=FG_ORANGE
        )
        if has_readouts:
            fstate = str(combat.get("focus_state") or "").strip().upper()
            self._lbl_focus_pct.configure(
                text=fstate,
                fg=_FOCUS_COLORS.get(fstate, FG_DIM),
            )
            self._apply_readout_lights(snap, combat)
        else:
            self._lbl_focus_pct.configure(
                text=f"Focus {combat.get('primary_focus_pct', 0):.0f}%",
                fg=FG_TEXT,
            )
            self._reset_readout_lights()
        # Hide the redundant grey summary line during live snapshots to give
        # more vertical room to the Combat/EWAR/Pilots tables.
        self._lbl_combat_head.configure(text="")
        if self._lbl_combat_head.winfo_manager():
            try:
                self._lbl_combat_head.pack_forget()
            except tk.TclError:
                pass
        if has_readouts:
            self._tree_targets.heading("qual", text="Application")
            self._tree_targets.delete(*self._tree_targets.get_children())
            for t in combat.get("top_targets") or ():
                if not isinstance(t, dict):
                    continue
                app_light = str(t.get("application_light") or "grey").strip().lower()
                if app_light not in _LIGHT_COLORS:
                    app_light = "grey"
                app_score = t.get("application_score_pct")
                if app_light != "grey" and app_score is not None and not isinstance(app_score, bool):
                    try:
                        app_txt = f"{max(0, int(round(float(app_score))))}%"
                    except (TypeError, ValueError, OverflowError):
                        app_txt = "--"
                        app_light = "grey"
                else:
                    app_txt = "--"
                    app_light = "grey"
                vals = (
                    t.get("target", ""), t.get("ship", ""),
                    f"{t.get('dps_10s', 0):.0f}", f"{t.get('dps_30s', 0):.0f}",
                    f"{t.get('share_pct', 0):.0f}%", f"{t.get('miss_pct', 0):.0f}%",
                    app_txt,
                )
                self._tree_targets.insert("", tk.END, values=vals, tags=(f"app_{app_light}",))
        else:
            self._tree_targets.heading("qual", text="G / H / W")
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
            (v.get("pilot", ""), v.get("ship", ""), _format_role_display(v.get("role", "")),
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
                r.get("pilot", ""), r.get("ship", ""), _format_role_display(r.get("role", "")),
                ef.get("jam", 0), ef.get("scramble", 0), ef.get("disruption", 0),
                ef.get("neut", 0), ef.get("nos", 0),
                f"{r.get('neut_gjs', 0):.0f}",
            ))
        self._replace_rows(self._tree_ewar_in, ei_rows)

        beacon_rows: list[tuple[str, tuple[Any, ...]]] = []
        for idx, b in enumerate(snap.get("beacons") or ()):
            pilot = str(b.get("pilot", ""))
            iid = pilot.casefold() or f"__anon_{idx}"
            state_str = "muted" if b.get("muted") else ("active" if b.get("active") else "idle")
            age = b.get("last_seen_age_s")
            beacon_rows.append((
                iid,
                (
                    pilot, b.get("ship", ""), _format_role_display(b.get("role", "")),
                    "yes" if b.get("in_fleet") else "quarantine",
                    state_str, f"{age:.0f}" if age is not None else "--",
                    b.get("packets", 0),
                ),
            ))
        self._sync_beacon_rows(self._tree_beacons, beacon_rows)
