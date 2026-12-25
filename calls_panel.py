"""Shared Fast Calls UI widgets (``CallsStrip``, ``CallsEditorDialog``, ``CallHotkeyPopup``).

Used in both the Hub tab's right-middle box and the HUD ``Calls`` tile.
Never imports ``fc_gui``. Never calls ``grab_set()``.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import tkinter as tk
from tkinter import ttk
from typing import Any, Callable

import fast_calls
import hotkey_service
import hub_protocol
import ui_helpers
import window_activator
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

_FONT = ("Consolas", 8)
_FONT_BOLD = ("Consolas", 8, "bold")
_FONT_ENTRY = ("Consolas", 9)

_DEFAULT_PALETTE: dict[str, str] = {
    "BG_DARK": BG_DARK,
    "BG_PANEL": BG_PANEL,
    "BG_ENTRY": BG_ENTRY,
    "BORDER_COLOR": BORDER_COLOR,
    "FG_ACCENT": FG_ACCENT,
    "FG_DIM": FG_DIM,
    "FG_GREEN": FG_GREEN,
    "FG_ORANGE": FG_ORANGE,
    "FG_RED": FG_RED,
    "FG_TEXT": FG_TEXT,
    "FG_WHITE": FG_WHITE,
    "FG_YELLOW": FG_YELLOW,
}


_USER32 = None


def _get_user32():
    """Return a Win64-safe user32 handle with explicit HWND argtypes/restype."""
    global _USER32
    if _USER32 is None:
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.GetForegroundWindow.argtypes = []
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetAncestor.restype = wintypes.HWND
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.SetForegroundWindow.restype = wintypes.BOOL
        _USER32 = u
    return _USER32


def _get_foreground_hwnd() -> int:
    try:
        return int(_get_user32().GetForegroundWindow() or 0)
    except Exception:
        return 0


def _get_root_hwnd(hwnd: int) -> int:
    if not hwnd:
        return 0
    try:
        root = int(_get_user32().GetAncestor(int(hwnd), window_activator.GA_ROOT) or 0)
        return root or int(hwnd)
    except Exception:
        return int(hwnd)


def _get_popup_hwnd(win: tk.Misc) -> int:
    try:
        win.update_idletasks()
        raw = int(win.winfo_id())
        return _get_root_hwnd(raw) or raw
    except Exception:
        return 0


def _set_foreground_hwnd(hwnd: int) -> bool:
    if not hwnd:
        return False
    try:
        return bool(_get_user32().SetForegroundWindow(int(hwnd)))
    except Exception:
        return False


def _load_valid_ship_hulls(active_hulls: Any = None) -> dict[str, str]:
    """Return ``{hull.casefold(): canonical_hull}`` offline via TypeCatalog(esi=None)."""
    out: dict[str, str] = {}
    for h in (active_hulls or ()):
        hs = str(h or "").strip()
        if hs:
            out.setdefault(hs.casefold(), hs)
    try:
        from type_catalog import TypeCatalog

        cat = TypeCatalog(esi=None)
        for name in cat.ship_type_names(limit=10000):
            ns = str(name or "").strip()
            if ns:
                out.setdefault(ns.casefold(), ns)
    except Exception:
        pass
    return out


class _FlowFrame(tk.Frame):
    """Lightweight wrapping row container for flat Tk buttons."""

    def __init__(self, parent: tk.Misc, *, bg: str, gap_x: int = 2, gap_y: int = 2) -> None:
        super().__init__(parent, bg=bg, bd=0, highlightthickness=0)
        self._gap_x = gap_x
        self._gap_y = gap_y
        self._items: list[tk.Widget] = []
        self._layout_key: tuple[tuple[int, ...], int, tuple[int, ...]] | None = None
        self._frozen: bool = False
        self._frozen_rects: dict[tk.Widget, tuple[int, int, int, int]] = {}
        self.bind("<Configure>", self._on_configure)

    def set_frozen(self, frozen: bool) -> None:
        want = bool(frozen)
        if want == self._frozen:
            return
        self._frozen = want
        if want:
            rects: dict[tk.Widget, tuple[int, int, int, int]] = {}
            for w in self._items:
                try:
                    if not w.winfo_exists():
                        continue
                    bx = int(w.winfo_x())
                    by = int(w.winfo_y())
                    bw = max(int(w.winfo_width()), int(w.winfo_reqwidth()))
                    bh = max(int(w.winfo_height()), int(w.winfo_reqheight()))
                    rects[w] = (bx, by, bw, bh)
                    w.place(x=bx, y=by, width=bw, height=bh)
                except tk.TclError:
                    continue
            self._frozen_rects = rects
        else:
            for w, (bx, by, _bw, _bh) in self._frozen_rects.items():
                try:
                    if w.winfo_exists():
                        w.place(x=bx, y=by, width="", height="")
                except tk.TclError:
                    pass
            self._frozen_rects.clear()
            self._layout_key = None
            self.reflow()

    def set_items(self, widgets: list[tk.Widget]) -> None:
        if self._frozen:
            return
        old = set(self._items)
        new_set = set(widgets)
        for gone in old - new_set:
            try:
                gone.place_forget()
            except tk.TclError:
                pass
        self._items = list(widgets)
        self._layout_key = None
        if not self._items:
            try:
                self.configure(height=1)
            except tk.TclError:
                pass
            return
        self.reflow()

    def invalidate_and_reflow(self) -> None:
        if self._frozen:
            return
        self._layout_key = None
        self.reflow()

    def _on_configure(self, event: Any = None) -> None:
        if event is not None and event.widget is not self:
            return
        if self._frozen:
            return
        self.reflow()

    def reflow(self) -> None:
        if self._frozen or not self._items:
            return
        try:
            raw_w = int(self.winfo_width())
        except tk.TclError:
            return
        is_measured = raw_w > 20
        avail_w = raw_w if is_measured else 360
        rows: list[list[tuple[tk.Widget, int, int]]] = [[]]
        widths: list[int] = []
        heights: list[int] = []
        cur_w = 0
        for w in self._items:
            try:
                if not w.winfo_exists():
                    continue
                bw = int(w.winfo_reqwidth())
                bh = int(w.winfo_reqheight())
            except tk.TclError:
                continue
            step = bw + self._gap_x
            widths.append(bw)
            heights.append(bh)
            if rows[-1] and (cur_w + bw) > avail_w:
                rows.append([(w, bw, bh)])
                cur_w = step
            else:
                rows[-1].append((w, bw, bh))
                cur_w += step
        if is_measured:
            key = (tuple(len(r) for r in rows), avail_w, tuple(widths), tuple(heights))
            if key == self._layout_key:
                return
            self._layout_key = key
        else:
            # Never cache an unmeasured fallback width as a real layout key.
            self._layout_key = None
        y = 0
        for r_idx, row_ws in enumerate(rows):
            if not row_ws:
                continue
            x = 0
            row_h = max(bh for _w, _bw, bh in row_ws)
            for w, bw, bh in row_ws:
                try:
                    w.place(x=x, y=y + max(0, (row_h - bh) // 2))
                except tk.TclError:
                    pass
                x += bw + self._gap_x
            y += row_h + (self._gap_y if r_idx + 1 < len(rows) else 0)
        total_h = max(1, y)
        try:
            if int(self.cget("height")) != total_h:
                self.configure(height=total_h)
        except (tk.TclError, ValueError):
            pass


class CallsStrip(tk.Frame):
    """Shared fast-call selector & Send strip (zero Entry widgets, zero focus steal).

    Safety invariants:
    - Clicking ANY target, text, or saved-call button NEVER sends. Only ``[ SEND ]`` sends.
    - Sending clears selected groups, hulls, and text UNLESS ``[pin]`` is ON.
    - Pointer hover freezes target button order via ``fast_calls.stabilize_order``.
    - Target buttons update in place when the key list is unchanged.
    """

    def __init__(
        self,
        parent: tk.Misc,
        *,
        compact: bool = False,
        on_send: Callable[[str, list[str], list[str]], None] | None = None,
        on_open_editor: Callable[[], None] | None = None,
        on_update_saved: Callable[[list[str], list[dict[str, Any]]], Any] | None = None,
        on_open_type_popup: Callable[[list[str], list[str], str], Any] | None = None,
        quick_texts: list[str] | tuple[str, ...] | None = None,
        saved_calls: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
        palette: dict[str, str] | None = None,
    ) -> None:
        pal = dict(_DEFAULT_PALETTE)
        if isinstance(palette, dict):
            pal.update(palette)
        self._pal = pal
        self._compact = bool(compact)
        self._on_send_cb = on_send
        self._on_open_editor_cb = on_open_editor
        self._on_update_saved_cb = on_update_saved
        self._on_open_type_popup_cb = on_open_type_popup

        bg = pal["BG_PANEL"]
        super().__init__(parent, bg=bg, bd=0, highlightthickness=0)

        self._message_reach: dict[str, Any] = {}
        self._selected_groups: set[str] = set()
        self._selected_hulls: set[str] = set()
        self._selected_text: str = ""
        self._pinned: bool = False
        self._show_all_hulls: bool = False
        self._hovered: bool = False
        self._hover_poll_id: str | None = None
        self._waiting: bool = False
        self._queued_count: int = 0
        self._status_is_error: bool = False
        self._last_status_text: str = ""
        self._last_status_color: str = pal["FG_DIM"]
        self._last_sent_msg_id: int | None = None
        self._last_sent_total: int = 0
        self._last_call_desc: str = ""
        self._last_sent_call: dict[str, Any] | None = None
        self._pending_sent_call: dict[str, Any] | None = None
        self._placeholder_active: bool = False
        self._syncing_entry: bool = False
        self._PLACEHOLDER_TEXT = "type a message..."
        self._text_var: tk.StringVar | None = None
        self._text_trace_id: str | None = None
        self._text_entry: tk.Entry | None = None
        self._btn_save_text: tk.Button | None = None
        self._btn_save_last: tk.Button | None = None
        self._btn_type: tk.Button | None = None
        self._saved_canvas: tk.Canvas | None = None
        self._saved_scrollbar: ttk.Scrollbar | None = None
        self._saved_canvas_win: int | None = None
        self._saved_max_h: int = 56 if self._compact else 84
        self._last_strip_h: int = 0

        self._group_keys: list[str] = []
        self._group_btns: dict[str, tk.Button] = {}
        self._group_items_cache: dict[str, dict[str, Any]] = {}
        self._group_rebuild_count: int = 0

        self._hull_keys: list[str] = []
        self._hull_btns: dict[str, tk.Button] = {}
        self._hull_items_cache: dict[str, dict[str, Any]] = {}
        self._hull_rebuild_count: int = 0

        self._quick_texts: list[str] = fast_calls.sanitize_quick_texts(quick_texts)
        self._quick_btns: dict[str, tk.Button] = {}
        self._quick_keys: list[str] = []

        self._saved_calls: list[dict[str, Any]] = fast_calls.sanitize_saved_calls(saved_calls)
        self._saved_btns: list[tk.Button] = []
        self._saved_empty_lbl: tk.Label | None = None
        self._saved_menu: tk.Menu | None = None

        self._build_ui()
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Destroy>", self._on_destroy)
        self._render_saved_buttons()
        self._refresh_action_row()
        self._refresh_status_label()

    # -- UI construction ----------------------------------------------------

    def _btn_opts(self, *, active: bool = False, fg: str | None = None) -> dict[str, Any]:
        pal = self._pal
        bg_sel = pal["FG_ACCENT"]
        bg_idle = pal["BG_ENTRY"]
        return {
            "font": _FONT_BOLD if active else _FONT,
            "bg": bg_sel if active else bg_idle,
            "fg": pal["BG_DARK"] if active else (fg or pal["FG_TEXT"]),
            "activebackground": bg_sel if active else pal["BORDER_COLOR"],
            "activeforeground": pal["BG_DARK"] if active else pal["FG_WHITE"],
            "relief": tk.RIDGE,
            "bd": 1,
            "padx": 3 if self._compact else 5,
            "pady": 0 if self._compact else 1,
            "highlightthickness": 0,
            "takefocus": 0,
            "cursor": "hand2",
        }

    def _build_ui(self) -> None:
        pal = self._pal
        bg = pal["BG_PANEL"]
        pad_x = 3 if self._compact else 5
        pad_y = 1 if self._compact else 2

        # Pack status & action rows FIRST with side=BOTTOM so [ SEND ] and status
        # are ALWAYS visible even at compact min_size and high DPI scaling (2.0).
        self._row_status = tk.Frame(self, bg=bg)
        self._row_status.pack(side=tk.BOTTOM, fill=tk.X, padx=pad_x, pady=(0, pad_y))
        self._btn_save_last = tk.Button(
            self._row_status,
            text="Save",
            command=self._on_save_last_click,
            **self._btn_opts(active=False, fg=pal["FG_TEXT"]),
        )
        self._lbl_status = tk.Label(
            self._row_status,
            text="",
            font=_FONT,
            fg=pal["FG_DIM"],
            bg=bg,
            anchor="w",
            justify="left",
            wraplength=220 if self._compact else 360,
        )
        self._lbl_status.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._row_status.bind("<Configure>", self._on_status_configure)

        self._row_action = tk.Frame(self, bg=bg)
        self._row_action.pack(side=tk.BOTTOM, fill=tk.X, padx=pad_x, pady=(pad_y, 0))

        self._btn_send = tk.Button(
            self._row_action,
            text=" SEND ",
            font=_FONT_BOLD,
            bg=pal["BG_ENTRY"],
            fg=pal["FG_DIM"],
            activebackground=pal["FG_GREEN"],
            activeforeground=pal["BG_DARK"],
            disabledforeground=pal["FG_DIM"],
            relief=tk.RIDGE,
            bd=1,
            padx=6 if self._compact else 10,
            pady=1,
            highlightthickness=0,
            takefocus=0,
            state=tk.DISABLED,
            command=self._on_send_click,
        )
        self._btn_send.pack(side=tk.RIGHT, padx=(4, 0))

        if self._compact:
            self._btn_type = tk.Button(
                self._row_action,
                text="type...",
                command=self._on_type_click,
                **self._btn_opts(active=False, fg=pal["FG_TEXT"]),
            )
            self._btn_type.pack(side=tk.RIGHT, padx=(4, 0))

        self._lbl_preview = tk.Label(
            self._row_action,
            text="Select target & message",
            font=_FONT_BOLD,
            fg=pal["FG_DIM"],
            bg=bg,
            anchor="w",
            justify="left",
            wraplength=160 if self._compact else 340,
        )
        self._lbl_preview.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._row_action.bind("<Configure>", self._on_action_configure)
        if not self._compact:
            self._lbl_hk_tip = tk.Label(
                self._row_action,
                text="Tip: set a quick-call key in edit",
                font=("Consolas", 8),
                fg=pal["FG_DIM"],
                bg=bg,
            )
            self._lbl_hk_tip.pack(side=tk.RIGHT, padx=(4, 6))

        # Row 1: To: [groups...]   [keep] [edit]
        self._row_groups = tk.Frame(self, bg=bg)
        self._row_groups.pack(side=tk.TOP, fill=tk.X, padx=pad_x, pady=(pad_y, 0))

        right_ctrl = tk.Frame(self._row_groups, bg=bg)
        right_ctrl.pack(side=tk.RIGHT, anchor="n", padx=(3, 0))

        self._btn_pin = tk.Button(
            right_ctrl, text="keep", command=self._toggle_pin,
            **self._btn_opts(active=False, fg=pal["FG_DIM"]),
        )
        self._btn_keep = self._btn_pin
        self._btn_pin.pack(side=tk.LEFT, padx=(0, 2))
        ui_helpers.attach_tooltip(
            self._btn_pin,
            "Keep selected targets and text after sending.",
            topmost=self._compact,
        )

        self._btn_edit = tk.Button(
            right_ctrl, text="edit", command=self._on_edit_click,
            **self._btn_opts(active=False, fg=pal["FG_DIM"]),
        )
        self._btn_edit.pack(side=tk.LEFT)

        tk.Label(
            self._row_groups, text="To:", font=_FONT_BOLD,
            fg=pal["FG_ACCENT"], bg=bg, bd=0, padx=0, pady=0,
        ).pack(side=tk.LEFT, anchor="n", padx=(0, 3), pady=(1, 0))

        self._groups_flow = _FlowFrame(self._row_groups, bg=bg, gap_x=2, gap_y=1)
        self._groups_flow.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._lbl_no_targets = tk.Label(
            self._groups_flow, text="Waiting for fleet list",
            font=_FONT, fg=pal["FG_DIM"], bg=bg, anchor="w",
        )
        self._lbl_no_targets.grid(row=0, column=0, sticky="w")

        # Row 2: Hulls + more...
        self._row_hulls = tk.Frame(self, bg=bg)
        self._row_hulls.pack(side=tk.TOP, fill=tk.X, padx=pad_x, pady=(1, 0))
        self._btn_more_hulls = tk.Button(
            self._row_hulls, text="more...", command=self._toggle_more_hulls,
            **self._btn_opts(active=False, fg=pal["FG_DIM"]),
        )
        self._hulls_flow = _FlowFrame(self._row_hulls, bg=bg, gap_x=2, gap_y=1)
        self._hulls_flow.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._row_hulls.pack_forget()

        # Row 3 (Hub tab only): Text: [entry] [Save]
        # Calls tile (compact=True) MUST have zero Entry widgets so it never steals focus.
        self._row_quick = tk.Frame(self, bg=bg)
        self._quick_flow = _FlowFrame(self._row_quick, bg=bg, gap_x=2, gap_y=1)
        self._row_text: tk.Frame | None = None
        if not self._compact:
            self._row_text = tk.Frame(self, bg=bg)
            self._row_text.pack(side=tk.TOP, fill=tk.X, padx=pad_x, pady=(pad_y, 0))
            tk.Label(
                self._row_text, text="Text:", font=_FONT_BOLD,
                fg=pal["FG_ACCENT"], bg=bg, bd=0, padx=0, pady=0,
            ).pack(side=tk.LEFT, padx=(0, 3))
            self._btn_save_text = tk.Button(
                self._row_text,
                text="Save",
                command=self._on_save_text_click,
                **self._btn_opts(active=False, fg=pal["FG_TEXT"]),
            )
            self._btn_save_text.pack(side=tk.RIGHT, padx=(4, 0))
            self._text_var = tk.StringVar()
            self._text_trace_id = self._text_var.trace_add("write", self._on_text_var_changed)
            self._text_entry = tk.Entry(
                self._row_text,
                textvariable=self._text_var,
                font=_FONT_ENTRY,
                bg=pal["BG_ENTRY"],
                fg=pal["FG_WHITE"],
                insertbackground=pal["FG_WHITE"],
                relief=tk.RIDGE,
                bd=1,
            )
            self._text_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
            self._text_entry.bind("<FocusIn>", self._on_entry_focus_in)
            self._text_entry.bind("<FocusOut>", self._on_entry_focus_out)
            self._text_entry.bind("<Return>", self._on_entry_return)
            self._show_placeholder()

        # Row 4: Unified Saved: row (with-ships first, then text-only), scrollable
        # in both Hub tab (AH5) and Calls tile (AH6).
        self._row_saved = tk.Frame(self, bg=bg)
        tk.Label(
            self._row_saved, text="Saved:", font=_FONT,
            fg=pal["FG_DIM"], bg=bg, bd=0, padx=0, pady=0,
        ).pack(side=tk.LEFT, anchor="n", padx=(0, 3), pady=(1, 0))
        saved_wrap = tk.Frame(self._row_saved, bg=bg, bd=0, highlightthickness=0)
        self._saved_wrap = saved_wrap
        saved_wrap.pack(side=tk.LEFT, fill=tk.BOTH if self._compact else tk.X, expand=True)
        self._saved_canvas = tk.Canvas(
            saved_wrap, bg=bg, bd=0, highlightthickness=0, height=22
        )
        self._saved_scrollbar = ttk.Scrollbar(
            saved_wrap, orient=tk.VERTICAL, command=self._saved_canvas.yview
        )
        self._saved_canvas.configure(yscrollcommand=self._saved_scrollbar.set)
        self._saved_flow = _FlowFrame(self._saved_canvas, bg=bg, gap_x=2, gap_y=1 if self._compact else 2)
        self._saved_canvas_win = self._saved_canvas.create_window(
            (0, 0), window=self._saved_flow, anchor="nw"
        )
        self._saved_canvas.pack(side=tk.LEFT, fill=tk.BOTH if self._compact else tk.X, expand=True)
        self._saved_canvas.bind("<Configure>", self._on_saved_canvas_configure)
        self._saved_flow.bind("<Configure>", self._on_saved_flow_configure)
        self._saved_canvas.bind("<MouseWheel>", self._on_saved_wheel)
        self._saved_flow.bind("<MouseWheel>", self._on_saved_wheel)
        if self._compact:
            self.bind("<Configure>", self._on_strip_configure)
        self._saved_empty_lbl = tk.Label(
            self._saved_flow,
            text="Type a message and press Save to keep it here.",
            font=_FONT,
            fg=pal["FG_DIM"],
            bg=bg,
            anchor="w",
            justify="left",
            wraplength=200 if self._compact else 360,
        )

    # -- public API ---------------------------------------------------------

    def set_callbacks(
        self,
        *,
        on_send: Callable[[str, list[str], list[str]], None] | None = None,
        on_open_editor: Callable[[], None] | None = None,
        on_update_saved: Callable[[list[str], list[dict[str, Any]]], Any] | None = None,
        on_open_type_popup: Callable[[list[str], list[str], str], Any] | None = None,
    ) -> None:
        if on_send is not None:
            self._on_send_cb = on_send
        if on_open_editor is not None:
            self._on_open_editor_cb = on_open_editor
        if on_update_saved is not None:
            self._on_update_saved_cb = on_update_saved
        if on_open_type_popup is not None:
            self._on_open_type_popup_cb = on_open_type_popup

    def update_config(
        self,
        quick_texts: list[str] | tuple[str, ...] | None,
        saved_calls: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    ) -> None:
        new_qt = fast_calls.sanitize_quick_texts(quick_texts)
        new_sc = fast_calls.sanitize_saved_calls(saved_calls)
        changed = (new_qt != self._quick_texts) or (new_sc != self._saved_calls)
        self._quick_texts = new_qt
        self._saved_calls = new_sc
        if changed:
            self._render_saved_buttons()
        self._refresh_action_row()
        self._refresh_save_last_btn()

    def update_reach(self, message_reach: Any) -> None:
        self._message_reach = dict(message_reach) if isinstance(message_reach, dict) else {}
        group_items, hull_items = fast_calls.build_call_targets(self._message_reach)

        ordered_groups = fast_calls.stabilize_order(
            self._group_keys,
            group_items,
            hovered=self._hovered,
            prev_items=self._group_items_cache,
        )
        ordered_hulls = fast_calls.stabilize_order(
            self._hull_keys,
            hull_items,
            hovered=self._hovered,
            prev_items=self._hull_items_cache,
        )

        if not self._hovered:
            active_g = {it["key"] for it in group_items}
            active_h_map = {it["key"].casefold(): it["key"] for it in hull_items}
            self._selected_groups.intersection_update(active_g)
            self._selected_hulls = {
                active_h_map[h.casefold()]
                for h in self._selected_hulls
                if h.casefold() in active_h_map
            }

        self._sync_group_buttons(ordered_groups)
        self._sync_hull_buttons(ordered_hulls)
        self._refresh_action_row()

    def set_last_status(
        self, text: str, color: str | None = None, *, is_error: bool | None = None
    ) -> None:
        self._last_status_text = str(text or "")
        self._last_status_color = color if color is not None else self._pal["FG_DIM"]
        if is_error is not None:
            self._status_is_error = bool(is_error)
        elif color == self._pal["FG_RED"]:
            self._status_is_error = True
        self._refresh_status_label()

    def set_waiting(self, waiting: bool, queued: int = 0) -> None:
        self._waiting = bool(waiting)
        self._queued_count = max(0, int(queued or 0))
        self._refresh_status_label()

    def begin_send(self) -> None:
        """Clear prior message tracking when starting a new send."""
        self._last_sent_msg_id = None
        self._last_sent_total = 0
        self._last_call_desc = ""
        self._status_is_error = False
        self._last_status_text = ""
        self._last_status_color = self._pal["FG_DIM"]
        self._refresh_status_label()

    def track_sent_message(
        self,
        msg_id: int | None,
        shown: int,
        total: int,
        desc: str = "",
        *,
        text: str = "",
        groups: list[str] | tuple[str, ...] = (),
        hulls: list[str] | tuple[str, ...] = (),
    ) -> None:
        valid_id = (
            msg_id
            if isinstance(msg_id, int) and not isinstance(msg_id, bool) and msg_id > 0
            else None
        )
        self._status_is_error = False
        clean_text = hub_protocol.sanitize_fc_message_text(text)
        if clean_text:
            self._last_sent_call = {
                "text": clean_text,
                "groups": [str(g).strip().lower() for g in (groups or ()) if str(g).strip()],
                "hulls": [str(h).strip() for h in (hulls or ()) if str(h).strip()],
            }
        elif self._pending_sent_call is not None:
            self._last_sent_call = dict(self._pending_sent_call)
        self._pending_sent_call = None
        if valid_id is None:
            self._last_sent_msg_id = None
            self._last_sent_total = 0
            self._last_call_desc = ""
            shown_i = max(0, int(shown or 0))
            total_i = max(0, int(total or 0))
            col = self._pal["FG_GREEN"] if (total_i > 0 and shown_i >= total_i) else self._pal["FG_YELLOW"]
            self.set_last_status(f"Last: shown to {shown_i} of {total_i}", col, is_error=False)
            self._refresh_save_last_btn()
            return
        self._last_sent_msg_id = valid_id
        self._last_sent_total = max(0, int(total or 0))
        if desc:
            self._last_call_desc = desc
        shown_i = max(0, int(shown or 0))
        total_i = max(0, int(total or 0))
        prefix = f"Last: {self._last_call_desc}, " if self._last_call_desc else "Last: "
        col = self._pal["FG_GREEN"] if (total_i > 0 and shown_i >= total_i) else self._pal["FG_YELLOW"]
        self.set_last_status(f"{prefix}shown to {shown_i} of {total_i}", col, is_error=False)
        self._refresh_save_last_btn()

    def update_status_from_snapshot(self, snap: dict[str, Any]) -> None:
        if not isinstance(snap, dict):
            return
        # Never overwrite an active error status until the next send click.
        if self._status_is_error:
            return
        # Never display another call's or another FC's status when we have no msg_id.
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
        pair = fast_calls.extract_msg_status_pair(matched_entry)
        if pair is None:
            return
        shown, total = pair
        if total == 0 and self._last_sent_total > 0:
            total = self._last_sent_total
        prefix = f"Last: {self._last_call_desc}, " if self._last_call_desc else "Last: "
        col = self._pal["FG_GREEN"] if (total > 0 and shown >= total) else self._pal["FG_YELLOW"]
        self.set_last_status(f"{prefix}shown to {shown} of {total}", col, is_error=False)

    def restore_failed_call(
        self,
        text: str,
        groups: list[str] | tuple[str, ...],
        hulls: list[str] | tuple[str, ...],
    ) -> bool:
        """Restore a failed call's targets & text if nothing new is selected."""
        if self._selected_groups or self._selected_hulls or self._selected_text:
            return False
        clean_text = hub_protocol.sanitize_fc_message_text(text)
        clean_groups = {
            str(g).strip().lower() for g in (groups or ()) if str(g).strip()
        }
        clean_hulls = set(fast_calls.canonicalize_hulls(hulls or (), self._message_reach))
        if not clean_text or (not clean_groups and not clean_hulls):
            return False
        self._selected_groups = clean_groups
        self._selected_hulls = clean_hulls
        self._set_entry_text(clean_text)
        if not self._hovered:
            self._sync_hull_buttons(
                fast_calls.stabilize_order(
                    self._hull_keys,
                    fast_calls.build_call_targets(self._message_reach)[1],
                    hovered=False,
                )
            )
        self._update_button_highlights()
        self._refresh_action_row()
        return True

    def clear_after_send(self) -> None:
        if self._pinned:
            return
        self._selected_groups.clear()
        self._selected_hulls.clear()
        self._set_entry_text("")
        self._update_button_highlights()
        self._refresh_action_row()

    def reset_room_state(self) -> None:
        self._last_sent_msg_id = None
        self._last_sent_total = 0
        self._last_call_desc = ""
        self._last_sent_call = None
        self._pending_sent_call = None
        self._waiting = False
        self._queued_count = 0
        self._status_is_error = False
        self._last_status_text = ""
        self._selected_groups.clear()
        self._selected_hulls.clear()
        self._set_entry_text("")
        self.update_reach({})
        self._update_button_highlights()
        self._refresh_status_label()
        self._refresh_action_row()

    def capture_draft_state(self) -> dict[str, Any]:
        return {
            "groups": sorted(self._selected_groups),
            "hulls": sorted(self._selected_hulls, key=str.casefold),
            "text": self._selected_text,
            "pinned": bool(self._pinned),
            "show_all_hulls": bool(self._show_all_hulls),
        }

    def restore_draft_state(self, state: dict[str, Any] | None) -> None:
        if not isinstance(state, dict):
            return
        self._selected_groups = {
            str(g).strip().lower()
            for g in (state.get("groups") or ())
            if str(g).strip()
        }
        self._selected_hulls = set(
            fast_calls.canonicalize_hulls(state.get("hulls") or (), self._message_reach)
        )
        self._set_entry_text(hub_protocol.sanitize_fc_message_text(state.get("text")))
        self._pinned = bool(state.get("pinned", False))
        self._show_all_hulls = bool(state.get("show_all_hulls", False))
        self._apply_pin_visual()
        self._sync_hull_buttons(
            fast_calls.stabilize_order(
                self._hull_keys,
                fast_calls.build_call_targets(self._message_reach)[1],
                hovered=False,
            )
        )
        self._update_button_highlights()
        self._refresh_action_row()

    # -- hover freeze -------------------------------------------------------

    def _pointer_inside(self) -> bool:
        try:
            if not self.winfo_exists() or not self.winfo_ismapped():
                return False
            px, py = self.winfo_pointerxy()
            rx = self.winfo_rootx()
            ry = self.winfo_rooty()
            rw = self.winfo_width()
            rh = self.winfo_height()
            return rx <= px < (rx + rw) and ry <= py < (ry + rh)
        except tk.TclError:
            return False

    def _on_enter(self, _event: Any = None) -> None:
        self._hovered = True
        self._groups_flow.set_frozen(True)
        self._hulls_flow.set_frozen(True)
        self._saved_flow.set_frozen(True)
        self._schedule_hover_poll()

    def _on_leave(self, _event: Any = None) -> None:
        if not self._pointer_inside():
            self._hovered = False
            self._groups_flow.set_frozen(False)
            self._hulls_flow.set_frozen(False)
            self._saved_flow.set_frozen(False)
            self._cancel_hover_poll()
            self.update_reach(self._message_reach)

    def _schedule_hover_poll(self) -> None:
        if self._hover_poll_id is not None:
            return
        try:
            self._hover_poll_id = self.after(180, self._poll_hover)
        except tk.TclError:
            self._hover_poll_id = None

    def _cancel_hover_poll(self) -> None:
        aid = self._hover_poll_id
        self._hover_poll_id = None
        if aid is not None:
            try:
                self.after_cancel(aid)
            except tk.TclError:
                pass

    def _poll_hover(self) -> None:
        self._hover_poll_id = None
        if not self._hovered:
            return
        if self._pointer_inside():
            self._schedule_hover_poll()
        else:
            self._hovered = False
            self._groups_flow.set_frozen(False)
            self._hulls_flow.set_frozen(False)
            self._saved_flow.set_frozen(False)
            self.update_reach(self._message_reach)

    def _on_destroy(self, event: Any = None) -> None:
        if event is not None and event.widget is self:
            self._cancel_hover_poll()
            if self._text_var is not None and self._text_trace_id is not None:
                try:
                    self._text_var.trace_remove("write", self._text_trace_id)
                except tk.TclError:
                    pass
                self._text_trace_id = None
            self._on_send_cb = None
            self._on_open_editor_cb = None
            self._on_update_saved_cb = None
            self._on_open_type_popup_cb = None

    # -- button syncing (in-place when key list matches!) -------------------

    def _sync_group_buttons(self, items: list[dict[str, Any]]) -> None:
        new_keys = [str(it["key"]) for it in items]
        self._group_items_cache = {str(it["key"]): dict(it) for it in items}

        if self._hovered:
            # AD8: While hovered, NEVER add/remove/resize buttons or call reflow().
            self._groups_flow.set_frozen(True)
            for it in items:
                k = str(it["key"])
                btn = self._group_btns.get(k)
                if btn is not None:
                    self._apply_target_btn_visual(btn, it, k in self._selected_groups)
            return

        if not items:
            if self._group_keys:
                for b in self._group_btns.values():
                    try:
                        b.destroy()
                    except tk.TclError:
                        pass
                self._group_btns.clear()
                self._group_keys = []
                self._group_rebuild_count += 1
            self._groups_flow.set_items([self._lbl_no_targets])
            return

        if new_keys != self._group_keys:
            try:
                self._lbl_no_targets.grid_forget()
            except tk.TclError:
                pass
            for b in self._group_btns.values():
                try:
                    b.destroy()
                except tk.TclError:
                    pass
            self._group_btns.clear()
            self._group_keys = list(new_keys)
            self._group_rebuild_count += 1
            widgets: list[tk.Widget] = []
            for it in items:
                k = str(it["key"])
                btn = tk.Button(
                    self._groups_flow,
                    text=self._fmt_target_btn_text(it),
                    command=lambda _k=k: self._toggle_group(_k),
                    **self._btn_opts(active=(k in self._selected_groups)),
                )
                self._group_btns[k] = btn
                widgets.append(btn)
            self._groups_flow.set_items(widgets)
        else:
            # Update text & highlight IN PLACE — zero widget recreation!
            text_changed = False
            for it in items:
                k = str(it["key"])
                btn = self._group_btns.get(k)
                if btn is not None:
                    if self._apply_target_btn_visual(btn, it, k in self._selected_groups):
                        text_changed = True
            if text_changed:
                self._groups_flow.invalidate_and_reflow()

    def _visible_hull_cap(self) -> int:
        return 4 if self._compact else 6

    def _sync_hull_buttons(
        self, items: list[dict[str, Any]], *, force: bool = False
    ) -> None:
        self._hull_items_cache = {str(it["key"]): dict(it) for it in items}
        refreeze = False
        if self._hovered and not force:
            # AD8: While hovered, NEVER add/remove/resize buttons, pack/unpack rows, or reflow().
            self._hulls_flow.set_frozen(True)
            for it in items:
                k = str(it["key"])
                btn = self._hull_btns.get(k)
                if btn is not None:
                    self._apply_target_btn_visual(btn, it, self._is_hull_selected(k))
            return
        if self._hovered and force:
            # Explicit user click (e.g. more.../less): unfreeze, rebuild, re-freeze.
            self._hulls_flow.set_frozen(False)
            refreeze = True
        if not items:
            if self._hull_keys:
                for b in self._hull_btns.values():
                    try:
                        b.destroy()
                    except tk.TclError:
                        pass
                self._hull_btns.clear()
                self._hull_keys = []
                self._hull_rebuild_count += 1
            if self._row_hulls.winfo_manager():
                self._row_hulls.pack_forget()
            return

        if not self._row_hulls.winfo_manager():
            pack_kw: dict[str, Any] = {
                "side": tk.TOP, "fill": tk.X,
                "padx": 3 if self._compact else 5, "pady": (1, 0),
            }
            if self._row_text is not None and self._row_text.winfo_manager():
                pack_kw["before"] = self._row_text
            elif self._row_saved.winfo_manager():
                pack_kw["before"] = self._row_saved
            else:
                pack_kw["after"] = self._row_groups
            self._row_hulls.pack(**pack_kw)

        cap = self._visible_hull_cap()
        if self._show_all_hulls or len(items) <= cap:
            shown_items = items
        else:
            shown_items = list(items[:cap])
            # Always keep any currently selected hull visible so FC can unmark it.
            shown_keys = {str(it["key"]) for it in shown_items}
            for it in items[cap:]:
                if self._is_hull_selected(str(it["key"])) and str(it["key"]) not in shown_keys:
                    shown_items.append(it)
                    shown_keys.add(str(it["key"]))

        has_overflow = len(items) > cap
        if has_overflow:
            self._btn_more_hulls.configure(text="less" if self._show_all_hulls else "more...")
            if not self._btn_more_hulls.winfo_manager():
                self._btn_more_hulls.pack(side=tk.RIGHT, anchor="n", padx=(2, 0))
        else:
            if self._btn_more_hulls.winfo_manager():
                self._btn_more_hulls.pack_forget()

        new_keys = [str(it["key"]) for it in shown_items]
        if new_keys != self._hull_keys:
            for b in self._hull_btns.values():
                try:
                    b.destroy()
                except tk.TclError:
                    pass
            self._hull_btns.clear()
            self._hull_keys = list(new_keys)
            self._hull_rebuild_count += 1
            widgets: list[tk.Widget] = []
            for it in shown_items:
                k = str(it["key"])
                btn = tk.Button(
                    self._hulls_flow,
                    text=self._fmt_target_btn_text(it),
                    command=lambda _k=k: self._toggle_hull(_k),
                    **self._btn_opts(active=self._is_hull_selected(k)),
                )
                self._hull_btns[k] = btn
                widgets.append(btn)
            self._hulls_flow.set_items(widgets)
        else:
            text_changed = False
            for it in shown_items:
                k = str(it["key"])
                btn = self._hull_btns.get(k)
                if btn is not None:
                    if self._apply_target_btn_visual(btn, it, self._is_hull_selected(k)):
                        text_changed = True
            if text_changed:
                self._hulls_flow.invalidate_and_reflow()
        if refreeze and self._hovered:
            try:
                self._hulls_flow.update_idletasks()
            except tk.TclError:
                pass
            self._hulls_flow.set_frozen(True)

    def _is_hull_selected(self, key: str) -> bool:
        want = str(key or "").strip().casefold()
        return any(str(h).strip().casefold() == want for h in self._selected_hulls)

    @staticmethod
    def _fmt_target_btn_text(it: dict[str, Any]) -> str:
        label = str(it.get("label") or it.get("key") or "")
        linked = int(it.get("with_pilot") or 0)
        total = int(it.get("total") or 0)
        if total <= 0:
            return f"{label} 0"
        if linked == total:
            return f"{label} {total}"
        return f"{label} {linked}/{total}"

    def _apply_target_btn_visual(
        self, btn: tk.Button, it: dict[str, Any], active: bool
    ) -> bool:
        pal = self._pal
        total = int(it.get("total") or 0)
        fg = pal["FG_DIM"] if total <= 0 else pal["FG_TEXT"]
        new_text = self._fmt_target_btn_text(it)
        changed = False
        try:
            old_text = str(btn.cget("text") or "")
            changed = (new_text != old_text)
            btn.configure(
                text=new_text,
                font=_FONT_BOLD if active else _FONT,
                bg=pal["FG_ACCENT"] if active else pal["BG_ENTRY"],
                fg=pal["BG_DARK"] if active else fg,
                activebackground=pal["FG_ACCENT"] if active else pal["BORDER_COLOR"],
                activeforeground=pal["BG_DARK"] if active else pal["FG_WHITE"],
            )
        except tk.TclError:
            pass
        return changed

    # -- text field & placeholder (Hub tab only) ----------------------------

    def _show_placeholder(self) -> None:
        if self._text_entry is None or self._text_var is None:
            return
        self._syncing_entry = True
        try:
            self._placeholder_active = True
            self._text_var.set(self._PLACEHOLDER_TEXT)
            self._text_entry.configure(fg=self._pal["FG_DIM"])
        except tk.TclError:
            pass
        finally:
            self._syncing_entry = False

    def _hide_placeholder(self) -> None:
        if self._text_entry is None or self._text_var is None:
            return
        if not self._placeholder_active:
            return
        self._syncing_entry = True
        try:
            self._placeholder_active = False
            self._text_var.set("")
            self._text_entry.configure(fg=self._pal["FG_WHITE"])
        except tk.TclError:
            pass
        finally:
            self._syncing_entry = False

    def _set_entry_text(self, text: str) -> None:
        clean = hub_protocol.sanitize_fc_message_text(text)
        self._selected_text = clean
        if self._text_entry is None or self._text_var is None:
            return
        self._syncing_entry = True
        try:
            if clean:
                self._placeholder_active = False
                self._text_var.set(clean)
                self._text_entry.configure(fg=self._pal["FG_WHITE"])
                try:
                    self._text_entry.icursor(tk.END)
                except tk.TclError:
                    pass
            else:
                focused = False
                try:
                    focused = (self._text_entry.focus_get() is self._text_entry)
                except tk.TclError:
                    focused = False
                if focused:
                    self._placeholder_active = False
                    self._text_var.set("")
                    self._text_entry.configure(fg=self._pal["FG_WHITE"])
                else:
                    self._placeholder_active = True
                    self._text_var.set(self._PLACEHOLDER_TEXT)
                    self._text_entry.configure(fg=self._pal["FG_DIM"])
        except tk.TclError:
            pass
        finally:
            self._syncing_entry = False

    def _on_entry_focus_in(self, _event: Any = None) -> None:
        self._hide_placeholder()

    def _on_entry_focus_out(self, _event: Any = None) -> None:
        if self._text_var is None:
            return
        if not self._placeholder_active and not self._text_var.get():
            self._show_placeholder()

    def _on_text_var_changed(self, *_args: Any) -> None:
        if self._syncing_entry or self._placeholder_active or self._text_var is None:
            return
        val = self._text_var.get()
        if len(val) > hub_protocol.MAX_FC_MESSAGE_LEN:
            self._syncing_entry = True
            try:
                val = val[: hub_protocol.MAX_FC_MESSAGE_LEN]
                self._text_var.set(val)
            finally:
                self._syncing_entry = False
        self._selected_text = hub_protocol.sanitize_fc_message_text(val)
        self._update_button_highlights()
        self._refresh_action_row()

    def set_calls_hotkey_hint(self, has_hotkey: bool) -> None:
        """AY11/UX-16: hide the quick-call tip once a global hotkey is configured."""
        tip = getattr(self, "_lbl_hk_tip", None)
        if tip is None:
            return
        if has_hotkey:
            if tip.winfo_manager():
                tip.pack_forget()
        else:
            if not tip.winfo_manager():
                tip.pack(side=tk.RIGHT, padx=(4, 6))

    def _blink_preview_hint(self) -> None:
        """UX-16: briefly highlight 'Select target & message' when Enter cannot send."""
        lbl = getattr(self, "_lbl_preview", None)
        if lbl is None:
            return
        try:
            orig_fg = str(lbl.cget("fg") or self._pal["FG_DIM"])
            lbl.configure(fg=self._pal["FG_ORANGE"])
            lbl.after(600, lambda: self._restore_preview_fg(orig_fg))
        except Exception:
            pass

    def _restore_preview_fg(self, fg: str) -> None:
        lbl = getattr(self, "_lbl_preview", None)
        if lbl is not None:
            try:
                lbl.configure(fg=fg)
            except Exception:
                pass

    def _on_entry_return(self, _event: Any = None) -> str:
        # Enter sends only when ships are chosen and text is non-empty.
        if (self._selected_groups or self._selected_hulls) and self._selected_text:
            self._on_send_click()
        else:
            self._blink_preview_hint()
        return "break"

    # -- saved messages scroll & unified rendering --------------------------

    def _on_saved_canvas_configure(self, event: Any = None) -> None:
        if self._saved_canvas is None or self._saved_canvas_win is None:
            return
        try:
            wrap = getattr(self, "_saved_wrap", None)
            sb = self._saved_scrollbar
            sb_shown = bool(sb is not None and sb.winfo_manager())
            sb_w = int(sb.winfo_reqwidth()) if (sb is not None and sb_shown) else 0
            wrap_w = int(wrap.winfo_width()) if wrap is not None else 0
            raw_w = int(event.width if event is not None else self._saved_canvas.winfo_width())
            if wrap_w > 20 and sb_shown:
                w = max(40, wrap_w - sb_w)
            else:
                w = max(40, raw_w)
            if raw_w > 1 or wrap_w > 1:
                self._saved_canvas.itemconfigure(self._saved_canvas_win, width=w)
                self._saved_flow.configure(width=w)
                if self._saved_empty_lbl is not None:
                    self._saved_empty_lbl.configure(wraplength=max(120, w - 8))
                self._saved_flow.invalidate_and_reflow()
            self._sync_saved_scroll()
        except tk.TclError:
            pass

    def _on_saved_flow_configure(self, _event: Any = None) -> None:
        self._sync_saved_scroll()

    def _on_strip_configure(self, event: Any = None) -> None:
        if not self._compact:
            return
        try:
            h = int(event.height if event is not None else self.winfo_height())
        except (tk.TclError, ValueError, TypeError):
            return
        if h > 1 and h != self._last_strip_h:
            self._last_strip_h = h
            self._sync_saved_scroll()

    def _saved_available_max_h(self) -> int:
        if not self._compact:
            return self._saved_max_h
        try:
            strip_h = int(self.winfo_height())
        except (tk.TclError, ValueError):
            return self._saved_max_h
        if strip_h <= 40:
            return self._saved_max_h
        used_h = 6
        for row in (self._row_status, self._row_action, self._row_groups, self._row_hulls):
            if row is not None and row.winfo_manager():
                try:
                    rh = int(row.winfo_height())
                    if rh <= 1:
                        rh = int(row.winfo_reqheight())
                    used_h += rh + 2
                except (tk.TclError, ValueError):
                    pass
        return max(24, strip_h - used_h)

    def _sync_saved_scroll(self) -> None:
        canvas = self._saved_canvas
        sb = self._saved_scrollbar
        wrap = getattr(self, "_saved_wrap", None)
        if canvas is None or sb is None:
            return
        try:
            max_h = self._saved_available_max_h()
            req_h = max(20, int(self._saved_flow.cget("height") or 20))
            need_sb = req_h > max_h
            sb_shown = bool(sb.winfo_manager())
            if need_sb and not sb_shown:
                sb.pack(side=tk.RIGHT, fill=tk.Y, before=canvas)
                sb_shown = True
            elif not need_sb and sb_shown:
                sb.pack_forget()
                sb_shown = False
                canvas.yview_moveto(0.0)
            # AH5: Reflow with the exact width available EXCLUDING the scrollbar.
            wrap_w = int(wrap.winfo_width()) if wrap is not None else 0
            canvas_w = int(canvas.winfo_width())
            sb_w = int(sb.winfo_reqwidth()) if sb_shown else 0
            if wrap_w > 20:
                inner_w = max(40, wrap_w - sb_w)
            elif canvas_w > 20:
                inner_w = max(40, canvas_w)
            else:
                inner_w = 0
            if inner_w > 0 and self._saved_canvas_win is not None:
                cur_flow_w = int(self._saved_flow.winfo_width())
                if abs(cur_flow_w - inner_w) > 1 or int(self._saved_canvas.itemcget(self._saved_canvas_win, "width") or 0) != inner_w:
                    canvas.itemconfigure(self._saved_canvas_win, width=inner_w)
                    self._saved_flow.configure(width=inner_w)
                    self._saved_flow.invalidate_and_reflow()
                    req_h = max(20, int(self._saved_flow.cget("height") or 20))
            vis_h = min(req_h, max_h)
            canvas.configure(
                height=vis_h,
                scrollregion=(0, 0, max(1, inner_w or canvas_w), req_h),
            )
        except (tk.TclError, ValueError):
            pass

    def _on_saved_wheel(self, event: Any) -> None:
        canvas = self._saved_canvas
        if canvas is None or not canvas.winfo_exists():
            return
        delta = getattr(event, "delta", 0)
        if delta:
            canvas.yview_scroll(-1 if delta > 0 else 1, "units")

    def _render_quick_buttons(self) -> None:
        self._render_saved_buttons()

    def _render_saved_buttons(self) -> None:
        for b in self._saved_btns:
            try:
                b.destroy()
            except tk.TclError:
                pass
        self._saved_btns.clear()
        self._quick_btns.clear()
        self._quick_keys = list(self._quick_texts)
        if self._saved_empty_lbl is not None:
            try:
                self._saved_empty_lbl.place_forget()
            except tk.TclError:
                pass

        has_any = bool(self._saved_calls or self._quick_texts)
        if not has_any:
            if self._compact:
                if self._row_saved.winfo_manager():
                    self._row_saved.pack_forget()
                return
            if not self._row_saved.winfo_manager():
                pack_kw: dict[str, Any] = {
                    "side": tk.TOP, "fill": tk.X,
                    "padx": 5, "pady": (2, 0),
                }
                if self._row_text is not None and self._row_text.winfo_manager():
                    pack_kw["after"] = self._row_text
                self._row_saved.pack(**pack_kw)
            if self._saved_empty_lbl is not None:
                self._saved_flow.set_items([self._saved_empty_lbl])
            self._sync_saved_scroll()
            return

        if not self._row_saved.winfo_manager():
            pack_kw = {
                "side": tk.TOP,
                "fill": tk.BOTH if self._compact else tk.X,
                "expand": self._compact,
                "padx": 3 if self._compact else 5,
                "pady": (1 if self._compact else 2, 0),
            }
            if self._row_text is not None and self._row_text.winfo_manager():
                pack_kw["after"] = self._row_text
            elif self._row_hulls.winfo_manager():
                pack_kw["after"] = self._row_hulls
            else:
                pack_kw["after"] = self._row_groups
            self._row_saved.pack(**pack_kw)

        widgets: list[tk.Widget] = []
        # With-ships saved calls first
        for idx, entry in enumerate(self._saved_calls):
            lbl = str(entry.get("label") or entry.get("text") or "")
            hk = str(entry.get("hotkey") or "").strip()
            btn_text = f"{lbl} [{hk}]" if (hk and not self._compact) else lbl
            btn = tk.Button(
                self._saved_flow,
                text=btn_text,
                command=lambda _e=dict(entry): self._fill_saved_call(_e),
                **self._btn_opts(active=False, fg=self._pal["FG_YELLOW"]),
            )
            btn.bind("<Button-3>", lambda ev, _i=idx: self._open_saved_menu(ev, "ship", _i))
            if hk:
                ui_helpers.attach_tooltip(btn, f"Hotkey: {hk}", topmost=self._compact)
            self._saved_btns.append(btn)
            widgets.append(btn)
        # Text-only saved messages second
        for idx, txt in enumerate(self._quick_texts):
            active = (txt == self._selected_text)
            btn = tk.Button(
                self._saved_flow,
                text=txt,
                command=lambda _t=txt: self._select_quick_text(_t),
                **self._btn_opts(active=active),
            )
            btn.bind("<Button-3>", lambda ev, _i=idx: self._open_saved_menu(ev, "text", _i))
            self._saved_btns.append(btn)
            self._quick_btns[txt] = btn
            widgets.append(btn)
        self._saved_flow.set_items(widgets)
        self._sync_saved_scroll()

    def _persist_saved_lists(
        self, quick_texts: list[str], saved_calls: list[dict[str, Any]]
    ) -> None:
        clean_qt = fast_calls.sanitize_quick_texts(quick_texts)
        clean_sc = fast_calls.sanitize_saved_calls(saved_calls)
        self._quick_texts = clean_qt
        self._saved_calls = clean_sc
        self._render_saved_buttons()
        self._refresh_save_last_btn()
        if self._on_update_saved_cb is not None:
            try:
                self._on_update_saved_cb(list(clean_qt), [dict(c) for c in clean_sc])
            except Exception:
                pass

    def _save_text_only(self, text: str) -> None:
        clean = hub_protocol.sanitize_fc_message_text(text)
        if not clean:
            return
        if fast_calls.is_quick_text_saved(clean, self._quick_texts):
            self.set_last_status("Already saved.", self._pal["FG_DIM"], is_error=False)
            return
        if len(self._quick_texts) >= fast_calls.MAX_QUICK_TEXTS:
            self.set_last_status(
                f"Text-only saved messages full (max {fast_calls.MAX_QUICK_TEXTS}).",
                self._pal["FG_ORANGE"],
                is_error=False,
            )
            return
        self._persist_saved_lists(list(self._quick_texts) + [clean], self._saved_calls)
        self.set_last_status("Saved.", self._pal["FG_GREEN"], is_error=False)

    def _save_with_ships(
        self, text: str, groups: list[str], hulls: list[str]
    ) -> None:
        clean = hub_protocol.sanitize_fc_message_text(text)
        if not clean or (not groups and not hulls):
            return
        if fast_calls.is_saved_call_saved(clean, groups, hulls, self._saved_calls):
            self.set_last_status("Already saved.", self._pal["FG_DIM"], is_error=False)
            return
        if len(self._saved_calls) >= fast_calls.MAX_SAVED_CALLS:
            self.set_last_status(
                f"Saved messages with ships full (max {fast_calls.MAX_SAVED_CALLS}).",
                self._pal["FG_ORANGE"],
                is_error=False,
            )
            return
        summary = fast_calls.format_target_summary(groups, hulls)
        label = hub_protocol.sanitize_text(
            f"{summary}: {clean}", fast_calls.MAX_SAVED_CALL_LABEL_LEN
        )
        new_entry = {
            "label": label,
            "text": clean,
            "groups": list(groups),
            "hulls": list(hulls),
            "hotkey": "",
        }
        self._persist_saved_lists(self._quick_texts, list(self._saved_calls) + [new_entry])
        self.set_last_status("Saved.", self._pal["FG_GREEN"], is_error=False)

    def _show_save_choice_menu(
        self, anchor: tk.Widget | None, text: str, groups: list[str], hulls: list[str]
    ) -> None:
        summary = fast_calls.format_target_summary(groups, hulls)
        menu = tk.Menu(
            self,
            tearoff=0,
            bg=self._pal["BG_ENTRY"],
            fg=self._pal["FG_TEXT"],
            activebackground=self._pal["BORDER_COLOR"],
            activeforeground=self._pal["FG_WHITE"],
            font=_FONT,
        )
        menu.add_command(
            label="Text only",
            command=lambda _t=text: self._save_text_only(_t),
        )
        menu.add_command(
            label=f"With {summary}",
            command=lambda _t=text, _g=list(groups), _h=list(hulls): self._save_with_ships(_t, _g, _h),
        )
        self._saved_menu = menu
        try:
            x = anchor.winfo_rootx() if anchor is not None else self.winfo_pointerx()
            y = (anchor.winfo_rooty() + anchor.winfo_height()) if anchor is not None else self.winfo_pointery()
            menu.tk_popup(x, y)
        finally:
            try:
                menu.grab_release()
            except tk.TclError:
                pass

    def _on_save_text_click(self) -> None:
        text = hub_protocol.sanitize_fc_message_text(self._selected_text)
        if not text:
            return
        groups = sorted(self._selected_groups)
        hulls = sorted(self._selected_hulls, key=str.casefold)
        if groups or hulls:
            self._show_save_choice_menu(self._btn_save_text, text, groups, hulls)
        else:
            self._save_text_only(text)

    def _on_save_last_click(self) -> None:
        last = self._last_sent_call
        if not isinstance(last, dict):
            return
        text = hub_protocol.sanitize_fc_message_text(last.get("text"))
        if not text:
            return
        groups = [str(g).strip().lower() for g in (last.get("groups") or ()) if str(g).strip()]
        hulls = [str(h).strip() for h in (last.get("hulls") or ()) if str(h).strip()]
        if groups or hulls:
            self._show_save_choice_menu(self._btn_save_last, text, groups, hulls)
        else:
            self._save_text_only(text)

    def _open_saved_menu(self, event: Any, kind: str, idx: int) -> None:
        menu = tk.Menu(
            self,
            tearoff=0,
            bg=self._pal["BG_ENTRY"],
            fg=self._pal["FG_TEXT"],
            activebackground=self._pal["BORDER_COLOR"],
            activeforeground=self._pal["FG_WHITE"],
            font=_FONT,
        )
        items = self._saved_calls if kind == "ship" else self._quick_texts
        menu.add_command(label="Edit", command=self._on_edit_click)
        menu.add_command(
            label="Move left",
            state=(tk.NORMAL if idx > 0 else tk.DISABLED),
            command=lambda: self._move_saved_item(kind, idx, -1),
        )
        menu.add_command(
            label="Move right",
            state=(tk.NORMAL if idx + 1 < len(items) else tk.DISABLED),
            command=lambda: self._move_saved_item(kind, idx, 1),
        )
        menu.add_separator()
        menu.add_command(
            label="Remove",
            command=lambda: self._remove_saved_item(kind, idx),
        )
        self._saved_menu = menu
        try:
            menu.tk_popup(int(event.x_root), int(event.y_root))
        finally:
            try:
                menu.grab_release()
            except tk.TclError:
                pass

    def _move_saved_item(self, kind: str, idx: int, delta: int) -> None:
        if kind == "ship":
            sc = list(self._saved_calls)
            nxt = idx + delta
            if 0 <= idx < len(sc) and 0 <= nxt < len(sc):
                sc[idx], sc[nxt] = sc[nxt], sc[idx]
                self._persist_saved_lists(self._quick_texts, sc)
        else:
            qt = list(self._quick_texts)
            nxt = idx + delta
            if 0 <= idx < len(qt) and 0 <= nxt < len(qt):
                qt[idx], qt[nxt] = qt[nxt], qt[idx]
                self._persist_saved_lists(qt, self._saved_calls)

    def _remove_saved_item(self, kind: str, idx: int) -> None:
        if kind == "ship":
            sc = list(self._saved_calls)
            if 0 <= idx < len(sc):
                del sc[idx]
                self._persist_saved_lists(self._quick_texts, sc)
        else:
            qt = list(self._quick_texts)
            if 0 <= idx < len(qt):
                del qt[idx]
                self._persist_saved_lists(qt, self._saved_calls)

    def _refresh_save_last_btn(self) -> None:
        btn = self._btn_save_last
        if btn is None:
            return
        show = False
        last = self._last_sent_call
        if (
            isinstance(last, dict)
            and not self._status_is_error
            and not self._waiting
            and last.get("text")
        ):
            show = not fast_calls.is_call_saved(
                last.get("text", ""),
                last.get("groups", ()),
                last.get("hulls", ()),
                self._quick_texts,
                self._saved_calls,
            )
        try:
            if show:
                if not btn.winfo_manager():
                    btn.pack(side=tk.RIGHT, padx=(4, 0), before=self._lbl_status)
            else:
                if btn.winfo_manager():
                    btn.pack_forget()
        except tk.TclError:
            pass
        self._on_status_configure()

    def _update_button_highlights(self) -> None:
        pal = self._pal
        for k, btn in self._group_btns.items():
            it = self._group_items_cache.get(k, {"key": k, "label": k, "with_pilot": 0, "total": 0})
            self._apply_target_btn_visual(btn, it, k in self._selected_groups)
        for k, btn in self._hull_btns.items():
            it = self._hull_items_cache.get(k, {"key": k, "label": k, "with_pilot": 0, "total": 0})
            self._apply_target_btn_visual(btn, it, self._is_hull_selected(k))
        for txt, btn in self._quick_btns.items():
            active = (txt == self._selected_text)
            try:
                btn.configure(
                    font=_FONT_BOLD if active else _FONT,
                    bg=pal["FG_ACCENT"] if active else pal["BG_ENTRY"],
                    fg=pal["BG_DARK"] if active else pal["FG_TEXT"],
                    activebackground=pal["FG_ACCENT"] if active else pal["BORDER_COLOR"],
                    activeforeground=pal["BG_DARK"] if active else pal["FG_WHITE"],
                )
            except tk.TclError:
                pass

    def _apply_pin_visual(self) -> None:
        pal = self._pal
        try:
            self._btn_pin.configure(
                font=_FONT_BOLD if self._pinned else _FONT,
                bg=pal["FG_YELLOW"] if self._pinned else pal["BG_ENTRY"],
                fg=pal["BG_DARK"] if self._pinned else pal["FG_DIM"],
                activebackground=pal["FG_YELLOW"] if self._pinned else pal["BORDER_COLOR"],
                activeforeground=pal["BG_DARK"] if self._pinned else pal["FG_WHITE"],
            )
        except tk.TclError:
            pass

    def _refresh_action_row(self) -> None:
        pal = self._pal
        groups = sorted(self._selected_groups)
        hulls = sorted(self._selected_hulls, key=str.casefold)
        preview = fast_calls.format_send_preview(
            groups, hulls, self._selected_text, self._message_reach
        )
        can_send = bool((groups or hulls) and self._selected_text)
        try:
            self._lbl_preview.configure(
                text=preview,
                fg=pal["FG_TEXT"] if can_send else pal["FG_DIM"],
            )
            self._btn_send.configure(
                state=(tk.NORMAL if can_send else tk.DISABLED),
                bg=pal["FG_GREEN"] if can_send else pal["BG_ENTRY"],
                fg=pal["BG_DARK"] if can_send else pal["FG_DIM"],
            )
        except tk.TclError:
            pass

    def _refresh_status_label(self) -> None:
        pal = self._pal
        try:
            if self._status_is_error and self._last_status_text:
                self._lbl_status.configure(
                    text=self._last_status_text, fg=self._last_status_color
                )
            elif self._waiting:
                msg = (
                    f"Waiting ({self._queued_count} queued)..."
                    if self._queued_count >= 1
                    else "Waiting..."
                )
                self._lbl_status.configure(text=msg, fg=pal["FG_ORANGE"])
            else:
                self._lbl_status.configure(
                    text=self._last_status_text, fg=pal["FG_DIM"] if not self._last_status_text else self._last_status_color
                )
        except tk.TclError:
            pass
        self._refresh_save_last_btn()

    def _on_action_configure(self, event: Any = None) -> None:
        if event is not None and event.widget is not self._row_action:
            return
        try:
            rw = int(self._row_action.winfo_width())
            bw = int(self._btn_send.winfo_reqwidth()) + 10
            self._lbl_preview.configure(wraplength=max(80, rw - bw))
        except tk.TclError:
            pass

    def _on_status_configure(self, event: Any = None) -> None:
        if event is not None and event.widget is not self._row_status:
            return
        try:
            rw = int(self._row_status.winfo_width())
            if rw <= 1:
                return
            btn = self._btn_save_last
            btn_w = (int(btn.winfo_reqwidth()) + 8) if (btn is not None and btn.winfo_manager()) else 0
            self._lbl_status.configure(wraplength=max(80, rw - btn_w - 4))
        except tk.TclError:
            pass

    # -- interactions (NEVER send except _on_send_click!) -------------------

    def _toggle_group(self, key: str) -> None:
        if key in self._selected_groups:
            self._selected_groups.discard(key)
        else:
            self._selected_groups.add(key)
        self._update_button_highlights()
        self._refresh_action_row()

    def _toggle_hull(self, key: str) -> None:
        want = str(key or "").strip().casefold()
        existing = [h for h in self._selected_hulls if h.casefold() == want]
        if existing:
            for h in existing:
                self._selected_hulls.discard(h)
        else:
            canon = fast_calls.canonicalize_hulls([key], self._message_reach)
            self._selected_hulls.add(canon[0] if canon else key)
        self._update_button_highlights()
        self._refresh_action_row()

    def _select_quick_text(self, text: str) -> None:
        self._set_entry_text(text)
        self._update_button_highlights()
        self._refresh_action_row()

    def _fill_saved_call(self, entry: dict[str, Any]) -> None:
        # Filling a saved call NEVER sends! FC clicks [ SEND ] to confirm.
        self._selected_groups = {
            str(g).strip().lower()
            for g in (entry.get("groups") or ())
            if str(g).strip()
        }
        self._selected_hulls = set(
            fast_calls.canonicalize_hulls(entry.get("hulls") or (), self._message_reach)
        )
        self._set_entry_text(entry.get("text"))
        self._sync_hull_buttons(
            fast_calls.stabilize_order(
                self._hull_keys,
                fast_calls.build_call_targets(self._message_reach)[1],
                hovered=self._hovered,
                prev_items=self._hull_items_cache,
            )
        )
        self._update_button_highlights()
        self._refresh_action_row()

    def _on_type_click(self) -> None:
        if self._on_open_type_popup_cb is None:
            return
        groups = sorted(self._selected_groups)
        hulls = sorted(self._selected_hulls, key=str.casefold)
        self._on_open_type_popup_cb(groups, hulls, self._selected_text)

    def _toggle_pin(self) -> None:
        self._pinned = not self._pinned
        self._apply_pin_visual()

    def _toggle_more_hulls(self) -> None:
        self._show_all_hulls = not self._show_all_hulls
        _, hull_items = fast_calls.build_call_targets(self._message_reach)
        ordered = fast_calls.stabilize_order(
            self._hull_keys,
            hull_items,
            hovered=self._hovered,
            prev_items=self._hull_items_cache,
        )
        self._sync_hull_buttons(ordered, force=True)

    def _on_edit_click(self) -> None:
        if self._on_open_editor_cb is not None:
            self._on_open_editor_cb()

    def _on_send_click(self) -> None:
        groups = sorted(self._selected_groups)
        hulls = sorted(self._selected_hulls, key=str.casefold)
        text = hub_protocol.sanitize_fc_message_text(self._selected_text)
        if (not groups and not hulls) or not text:
            return
        desc = f'{fast_calls.format_target_summary(groups, hulls)} "{text}"'
        # AD1: Clear prior delivery tracking on click; do NOT set _last_call_desc yet.
        self.begin_send()
        self._pending_sent_call = {
            "text": text,
            "groups": list(groups),
            "hulls": list(hulls),
        }
        accepted = True
        if self._on_send_cb is not None:
            try:
                res = self._on_send_cb(text, groups, hulls, desc=desc)  # type: ignore[call-arg]
            except TypeError:
                res = self._on_send_cb(text, groups, hulls)
            if res is False:
                accepted = False
        if accepted:
            self.clear_after_send()


class CallsEditorDialog:
    """Non-grabbing editor for quick texts, saved calls (up to 8), and hotkeys."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        quick_texts: list[str],
        saved_calls: list[dict[str, Any]],
        calls_hotkey: str,
        on_save: Callable[[list[str], list[dict[str, Any]], str], Any],
        on_close: Callable[[], None] | None = None,
        active_hulls: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self._on_save = on_save
        self._on_close_cb = on_close
        self._valid_hulls: dict[str, str] = _load_valid_ship_hulls(active_hulls)
        self._saved_calls: list[dict[str, Any]] = [
            dict(c) for c in fast_calls.sanitize_saved_calls(saved_calls)
        ]
        self._capturing_target: str | None = None  # "global" or "saved"

        parent_iconic = False
        try:
            parent_iconic = str(parent.state() or "").lower() == "iconic"
        except Exception:
            parent_iconic = False

        win = tk.Toplevel(parent)
        self.win = win
        win.title("Edit Fast Calls")
        win.geometry("620x520")
        win.minsize(520, 440)
        win.configure(bg=BG_DARK)
        # AD12: Never attach transient(parent) when parent is minimized (Windows hides it).
        if not parent_iconic:
            try:
                win.transient(parent)
            except tk.TclError:
                pass
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", self._on_escape)

        # Two groups matching spec: "With ships" on top, "Text only" below.
        # Saved calls (With ships) section
        sc_box = tk.LabelFrame(
            win, text="Messages for certain ships (a click fills them in, you press Send)",
            font=_FONT_BOLD, fg=FG_ACCENT, bg=BG_PANEL,
            bd=1, relief=tk.RIDGE,
        )
        sc_box.pack(fill=tk.BOTH, expand=True, padx=10, pady=(8, 4))

        list_row = tk.Frame(sc_box, bg=BG_PANEL)
        list_row.pack(fill=tk.BOTH, expand=True, padx=6, pady=(4, 2))
        self._sc_listbox = tk.Listbox(
            list_row, font=_FONT_ENTRY, bg=BG_ENTRY, fg=FG_WHITE,
            selectbackground=FG_ACCENT, selectforeground=BG_DARK,
            height=5, exportselection=False,
        )
        self._sc_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._sc_listbox.bind("<<ListboxSelect>>", self._on_select_saved)

        ord_col = tk.Frame(list_row, bg=BG_PANEL)
        ord_col.pack(side=tk.LEFT, padx=(6, 0), fill=tk.Y)
        ttk.Button(ord_col, text="Up", style="Dark.TButton", width=7,
                   command=lambda: self._move_saved(-1)).pack(pady=(0, 2))
        ttk.Button(ord_col, text="Down", style="Dark.TButton", width=7,
                   command=lambda: self._move_saved(1)).pack(pady=(0, 2))
        ttk.Button(ord_col, text="Remove", style="Dark.TButton", width=7,
                   command=self._remove_saved).pack(pady=(6, 0))

        form = tk.Frame(sc_box, bg=BG_PANEL)
        form.pack(fill=tk.X, padx=6, pady=4)

        tk.Label(form, text="Label:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL).grid(row=0, column=0, sticky="w")
        self._sc_label_var = tk.StringVar()
        tk.Entry(form, textvariable=self._sc_label_var, font=_FONT_ENTRY,
                 bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE, width=22).grid(row=0, column=1, sticky="ew", padx=4, pady=1)

        tk.Label(form, text="Text:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL).grid(row=0, column=2, sticky="w")
        self._sc_text_var = tk.StringVar()
        tk.Entry(form, textvariable=self._sc_text_var, font=_FONT_ENTRY,
                 bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE, width=22).grid(row=0, column=3, sticky="ew", padx=4, pady=1)

        tk.Label(form, text="Groups:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL).grid(row=1, column=0, sticky="w")
        self._sc_groups_var = tk.StringVar()
        tk.Entry(form, textvariable=self._sc_groups_var, font=_FONT_ENTRY,
                 bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE).grid(row=1, column=1, sticky="ew", padx=4, pady=1)

        tk.Label(form, text="Hulls:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL).grid(row=1, column=2, sticky="w")
        self._sc_hulls_var = tk.StringVar()
        tk.Entry(form, textvariable=self._sc_hulls_var, font=_FONT_ENTRY,
                 bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE).grid(row=1, column=3, sticky="ew", padx=4, pady=1)

        tk.Label(form, text="Hotkey:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL).grid(row=2, column=0, sticky="w")
        self._sc_hk_var = tk.StringVar()
        hk_cell = tk.Frame(form, bg=BG_PANEL)
        hk_cell.grid(row=2, column=1, columnspan=3, sticky="ew", padx=4, pady=2)
        self._btn_update_saved = ttk.Button(
            hk_cell, text="Update", style="Dark.TButton", width=-8,
            state=tk.DISABLED, command=self._update_saved,
        )
        self._btn_update_saved.pack(side=tk.RIGHT, padx=(4, 0))
        self._btn_add_saved = ttk.Button(
            hk_cell, text="Add", style="Dark.TButton", width=-5,
            command=self._add_saved,
        )
        self._btn_add_saved.pack(side=tk.RIGHT, padx=(8, 0))
        hk_left = tk.Frame(hk_cell, bg=BG_PANEL)
        hk_left.pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Entry(hk_left, textvariable=self._sc_hk_var, font=_FONT_ENTRY,
                 bg=BG_ENTRY, fg=FG_WHITE, state="readonly",
                 readonlybackground=BG_ENTRY, width=12).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))
        ttk.Button(hk_left, text="Capture...", style="Dark.TButton", width=-10,
                   command=lambda: self._start_capture("saved")).pack(side=tk.LEFT, padx=(0, 3))
        ttk.Button(hk_left, text="Clear", style="Dark.TButton", width=-6,
                   command=lambda: self._sc_hk_var.set("")).pack(side=tk.LEFT)

        form.columnconfigure(1, weight=1)
        form.columnconfigure(3, weight=1)

        # Text only section
        qt_box = tk.LabelFrame(
            win, text=f"Text only (one per line, max {fast_calls.MAX_QUICK_TEXTS})",
            font=_FONT_BOLD, fg=FG_ACCENT, bg=BG_PANEL,
            bd=1, relief=tk.RIDGE,
        )
        qt_box.pack(fill=tk.X, padx=10, pady=4)
        self._qt_text = tk.Text(
            qt_box, font=_FONT_ENTRY, bg=BG_ENTRY, fg=FG_WHITE,
            insertbackground=FG_WHITE, height=4, relief=tk.RIDGE, bd=1,
        )
        self._qt_text.pack(fill=tk.X, padx=6, pady=6)
        self._qt_text.insert("1.0", "\n".join(fast_calls.sanitize_quick_texts(quick_texts)))

        # Global quick-call input hotkey
        hk_box = tk.LabelFrame(
            win, text="Global quick-call input hotkey (empty = disabled)",
            font=_FONT_BOLD, fg=FG_ACCENT, bg=BG_PANEL,
            bd=1, relief=tk.RIDGE,
        )
        hk_box.pack(fill=tk.X, padx=10, pady=4)
        hk_row = tk.Frame(hk_box, bg=BG_PANEL)
        hk_row.pack(fill=tk.X, padx=6, pady=5)
        self._global_hk_var = tk.StringVar(value=fast_calls.sanitize_calls_hotkey(calls_hotkey))
        self._global_hk_entry = tk.Entry(
            hk_row, textvariable=self._global_hk_var, font=_FONT_ENTRY,
            bg=BG_ENTRY, fg=FG_WHITE, state="readonly",
            readonlybackground=BG_ENTRY, width=22,
        )
        self._global_hk_entry.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            hk_row, text="Capture...", style="Dark.TButton",
            command=lambda: self._start_capture("global"),
        ).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(
            hk_row, text="Clear", style="Dark.TButton",
            command=lambda: self._global_hk_var.set(""),
        ).pack(side=tk.LEFT)

        self._status_lbl = tk.Label(
            win, text="Groups: comma-separated keys (e.g. dreads, logi, everyone).",
            font=_FONT, fg=FG_DIM, bg=BG_DARK, anchor="w",
        )
        self._status_lbl.pack(fill=tk.X, padx=10, pady=(2, 2))

        btns = tk.Frame(win, bg=BG_DARK)
        btns.pack(fill=tk.X, padx=10, pady=(2, 8))
        ttk.Button(btns, text="Save", style="Dark.TButton", command=self._save_all).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btns, text="Cancel", style="Dark.TButton", command=self.close).pack(side=tk.LEFT)

        self._refresh_saved_list()
        win.bind("<KeyPress>", self._on_capture_key)
        if parent_iconic:
            try:
                win.update_idletasks()
                sw = int(win.winfo_screenwidth())
                sh = int(win.winfo_screenheight())
                ww = max(520, int(win.winfo_width() or 620))
                wh = max(440, int(win.winfo_height() or 520))
                win.geometry(f"{ww}x{wh}+{max(0, (sw - ww) // 2)}+{max(0, (sh - wh) // 2)}")
                win.deiconify()
                win.lift()
            except tk.TclError:
                pass
        else:
            ui_helpers.center_over(win, parent)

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
            self.win.focus_set()
        except tk.TclError:
            pass

    def close(self) -> None:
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

    def _on_escape(self, _event: Any = None) -> str | None:
        if self._capturing_target is not None:
            self._capturing_target = None
            self._status_lbl.configure(text="Hotkey capture cancelled.", fg=FG_DIM)
            return "break"
        self.close()
        return "break"

    def _start_capture(self, target: str) -> None:
        self._capturing_target = target
        self._status_lbl.configure(
            text="Press a key combination (Escape to cancel)...", fg=FG_YELLOW
        )

    def _on_capture_key(self, event: Any) -> str | None:
        if self._capturing_target is None:
            return None
        if event.keysym == "Escape":
            return None
        hk = hotkey_service.event_to_hotkey(
            event.keysym, int(getattr(event, "state", 0) or 0), getattr(event, "keycode", None)
        )
        if hk is None:
            hint = hotkey_service.capture_hint(
                event.keysym, int(getattr(event, "state", 0) or 0), getattr(event, "keycode", None)
            )
            self._status_lbl.configure(text=hint, fg=FG_ORANGE)
            return "break"
        if self._capturing_target == "global":
            self._global_hk_var.set(hk)
        else:
            self._sc_hk_var.set(hk)
        self._capturing_target = None
        self._status_lbl.configure(text=f"Captured hotkey: {hk}", fg=FG_GREEN)
        return "break"

    def _refresh_saved_list(self, select_idx: int | None = None) -> None:
        self._sc_listbox.delete(0, tk.END)
        for entry in self._saved_calls:
            hk = f"  [{entry['hotkey']}]" if entry.get("hotkey") else ""
            target = fast_calls.format_target_summary(entry.get("groups", ()), entry.get("hulls", ()))
            self._sc_listbox.insert(tk.END, f"{entry['label']} ({target}){hk}")
        if select_idx is not None and 0 <= select_idx < len(self._saved_calls):
            self._sc_listbox.selection_set(select_idx)
        self._sync_update_btn_state()

    def _sync_update_btn_state(self) -> None:
        has_sel = self._selected_idx() is not None
        try:
            self._btn_update_saved.configure(
                state=(tk.NORMAL if has_sel else tk.DISABLED)
            )
        except tk.TclError:
            pass

    def _selected_idx(self) -> int | None:
        sel = self._sc_listbox.curselection()
        return int(sel[0]) if sel else None

    def _on_select_saved(self, _event: Any = None) -> None:
        self._sync_update_btn_state()
        idx = self._selected_idx()
        if idx is None or idx >= len(self._saved_calls):
            return
        entry = self._saved_calls[idx]
        self._sc_label_var.set(entry.get("label", ""))
        self._sc_text_var.set(entry.get("text", ""))
        self._sc_groups_var.set(", ".join(entry.get("groups", ())))
        self._sc_hulls_var.set(", ".join(entry.get("hulls", ())))
        self._sc_hk_var.set(entry.get("hotkey", ""))

    def _build_validated_entry(self) -> dict[str, Any] | None:
        raw_groups = [g.strip() for g in self._sc_groups_var.get().split(",") if g.strip()]
        raw_hulls = [h.strip() for h in self._sc_hulls_var.get().split(",") if h.strip()]
        groups: list[str] = []
        seen_g: set[str] = set()
        for tok in raw_groups:
            resolved = fast_calls.resolve_group_token(tok)
            if resolved is None:
                self._status_lbl.configure(text=f"Unknown target: {tok}", fg=FG_RED)
                return None
            if resolved not in seen_g:
                seen_g.add(resolved)
                groups.append(resolved)
        hulls: list[str] = []
        seen_h: set[str] = set()
        for tok in raw_hulls:
            canon = self._valid_hulls.get(tok.casefold())
            if canon is None:
                self._status_lbl.configure(text=f"Unknown target: {tok}", fg=FG_RED)
                return None
            ck = canon.casefold()
            if ck not in seen_h:
                seen_h.add(ck)
                hulls.append(canon)
        text = self._sc_text_var.get().strip()
        label = self._sc_label_var.get().strip()
        hotkey = self._sc_hk_var.get().strip()
        sanitized = fast_calls.sanitize_saved_calls([{
            "label": label,
            "text": text,
            "groups": groups,
            "hulls": hulls,
            "hotkey": hotkey,
        }])
        if not sanitized:
            self._status_lbl.configure(
                text="Enter message text and at least one valid group or hull.", fg=FG_RED
            )
            return None
        return sanitized[0]

    def _add_saved(self) -> None:
        entry = self._build_validated_entry()
        if entry is None:
            return
        if len(self._saved_calls) >= fast_calls.MAX_SAVED_CALLS:
            self._status_lbl.configure(
                text=f"Maximum {fast_calls.MAX_SAVED_CALLS} saved calls reached.", fg=FG_ORANGE
            )
            return
        self._saved_calls.append(entry)
        self._refresh_saved_list(len(self._saved_calls) - 1)
        self._status_lbl.configure(text="Added. Press Save to keep it.", fg=FG_GREEN)

    def _update_saved(self) -> None:
        idx = self._selected_idx()
        if idx is None or idx >= len(self._saved_calls):
            self._sync_update_btn_state()
            return
        entry = self._build_validated_entry()
        if entry is None:
            return
        self._saved_calls[idx] = entry
        self._refresh_saved_list(idx)
        self._status_lbl.configure(text="Updated. Press Save to keep it.", fg=FG_GREEN)

    def _add_or_update_saved(self) -> None:
        # Back-compat helper for direct callers/tests.
        idx = self._selected_idx()
        if idx is not None and idx < len(self._saved_calls):
            self._update_saved()
        else:
            self._add_saved()

    def _remove_saved(self) -> None:
        idx = self._selected_idx()
        if idx is None or idx >= len(self._saved_calls):
            return
        del self._saved_calls[idx]
        self._refresh_saved_list()

    def _move_saved(self, delta: int) -> None:
        idx = self._selected_idx()
        if idx is None:
            return
        nxt = idx + delta
        if not (0 <= nxt < len(self._saved_calls)):
            return
        self._saved_calls[idx], self._saved_calls[nxt] = (
            self._saved_calls[nxt],
            self._saved_calls[idx],
        )
        self._refresh_saved_list(nxt)

    def _find_internal_hotkey_conflict(
        self, global_hk: str, saved_calls: list[dict[str, Any]]
    ) -> str:
        seen: dict[tuple[int, int], str] = {}
        if global_hk:
            try:
                spec = hotkey_service.parse_hotkey(global_hk)
                seen[spec] = "quick-call hotkey"
            except ValueError:
                return f"Invalid hotkey: {global_hk}"
        for entry in saved_calls:
            hk = str(entry.get("hotkey") or "").strip()
            if not hk:
                continue
            try:
                spec = hotkey_service.parse_hotkey(hk)
            except ValueError:
                return f"Invalid hotkey: {hk}"
            if spec in seen:
                return f"Hotkey conflict: {hk} is already used by {seen[spec]}."
            seen[spec] = str(entry.get("label") or entry.get("text") or "saved call")
        return ""

    def _save_all(self) -> None:
        lines = self._qt_text.get("1.0", tk.END).splitlines()
        qt = fast_calls.sanitize_quick_texts(lines)
        sc = fast_calls.sanitize_saved_calls(self._saved_calls)
        hk = fast_calls.sanitize_calls_hotkey(self._global_hk_var.get())
        conflict = self._find_internal_hotkey_conflict(hk, sc)
        if conflict:
            self._status_lbl.configure(text=conflict, fg=FG_RED)
            return
        res = self._on_save(qt, sc, hk)
        if isinstance(res, str) and res:
            self._status_lbl.configure(text=res, fg=FG_RED)
            return
        if res is False:
            return
        self.close()


class CallHotkeyPopup:
    """Compact keyboard-only quick-call input popup opened by global hotkey.

    Captures the foreground HWND before displaying and restores it on both
    ``<Return>`` (after sending when unambiguous) and ``<Escape>``.
    Uses ``window_activator.activate`` and verifies foreground focus after
    300 ms so typing can never leak into EVE.
    """

    def __init__(
        self,
        parent: tk.Misc,
        *,
        get_reach: Callable[[], dict[str, Any]],
        on_send: Callable[[str, list[str], list[str]], None],
        prefill_call: dict[str, Any] | None = None,
        on_close: Callable[[], None] | None = None,
        on_focus_failed: Callable[[str], None] | None = None,
        get_foreground_hwnd: Callable[[], int] = _get_foreground_hwnd,
        set_foreground_hwnd: Callable[[int], bool] = _set_foreground_hwnd,
        fg_hwnd_fn: Callable[[], int] | None = None,
        root_hwnd_fn: Callable[[int], int] = _get_root_hwnd,
        popup_hwnd_fn: Callable[[tk.Misc], int] = _get_popup_hwnd,
        activate_fn: Callable[[int], Any] | None = None,
        focus_check_ms: int = 300,
    ) -> None:
        self._get_reach = get_reach
        self._on_send = on_send
        self._on_close_cb = on_close
        self._on_focus_failed = on_focus_failed
        self._fg_hwnd_fn = fg_hwnd_fn if fg_hwnd_fn is not None else get_foreground_hwnd
        self._root_hwnd_fn = root_hwnd_fn
        self._set_fg = set_foreground_hwnd
        self._activate_fn = activate_fn if activate_fn is not None else window_activator.activate
        self._focus_check_ms = max(1, int(focus_check_ms))
        self._focus_check_after: str | None = None
        self._prev_hwnd: int = int(self._fg_hwnd_fn() or 0)
        self._popup_hwnd: int = 0
        self._closed = False
        self._prefill_call: dict[str, Any] | None = dict(prefill_call) if isinstance(prefill_call, dict) else None
        self._prefill_groups: list[str] = []
        self._prefill_hulls: list[str] = []
        self._prefill_text: str = ""
        self._prefill_initial: str = ""
        self._prefill_prefix: str = ""

        win = tk.Toplevel(parent)
        self.win = win
        win.title("Quick Call")
        win.resizable(False, False)
        win.configure(bg=BG_DARK)
        try:
            win.attributes("-topmost", True)
        except tk.TclError:
            pass
        win.protocol("WM_DELETE_WINDOW", self.cancel)

        frame = tk.Frame(
            win, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=FG_ACCENT, highlightthickness=1,
        )
        frame.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)

        self._var = tk.StringVar()
        if self._prefill_call is not None:
            self._prefill_groups = [
                str(g).strip().lower()
                for g in (self._prefill_call.get("groups") or ())
                if str(g).strip()
            ]
            self._prefill_hulls = [
                str(h).strip()
                for h in (self._prefill_call.get("hulls") or ())
                if str(h).strip()
            ]
            self._prefill_text = hub_protocol.sanitize_fc_message_text(
                self._prefill_call.get("text")
            )
            summary = fast_calls.format_target_summary(
                self._prefill_groups, self._prefill_hulls
            )
            if self._prefill_groups or self._prefill_hulls:
                self._prefill_prefix = f"{summary} "
            if self._prefill_text:
                self._prefill_initial = f"{summary} {self._prefill_text}".strip()
            else:
                self._prefill_initial = self._prefill_prefix
            self._var.set(self._prefill_initial)

        self._entry = tk.Entry(
            frame, textvariable=self._var, font=("Consolas", 11),
            bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
            relief=tk.RIDGE, bd=1, width=44,
        )
        self._entry.pack(fill=tk.X, padx=8, pady=(8, 4))
        self._entry.bind("<Return>", self._on_return)
        self._entry.bind("<Escape>", self._on_escape)
        self._entry.bind("<KeyRelease>", self._on_key_release)

        self._preview_lbl = tk.Label(
            frame, text="Ships, then message. Example: logi align out",
            font=_FONT_BOLD, fg=FG_DIM, bg=BG_PANEL, anchor="w", justify="left", wraplength=400,
        )
        self._preview_lbl.pack(fill=tk.X, padx=8, pady=(0, 8))

        self._update_preview()
        ui_helpers.center_over(win, parent)
        try:
            win.deiconify()
            win.lift()
            self._popup_hwnd = int(popup_hwnd_fn(win) or 0)
            if self._popup_hwnd:
                try:
                    self._activate_fn(self._popup_hwnd)
                except Exception:
                    pass
            self._entry.focus_set()
            self._entry.icursor(tk.END)
            self._focus_check_after = win.after(self._focus_check_ms, self._verify_focus)
        except tk.TclError:
            pass

    def _verify_focus(self) -> None:
        self._focus_check_after = None
        if self._closed or not self.exists():
            return
        try:
            fg = int(self._fg_hwnd_fn() or 0)
        except Exception:
            fg = 0
        fg_root = self._root_hwnd_fn(fg) if fg else 0
        pop_root = self._root_hwnd_fn(self._popup_hwnd) if self._popup_hwnd else 0
        if not self._popup_hwnd or not fg or fg_root != pop_root:
            # AD4: Focus denied — close cleanly WITHOUT stealing focus later.
            self._close_internal(restore_fg=False)
            if self._on_focus_failed is not None:
                try:
                    self._on_focus_failed("Could not take keyboard focus.")
                except Exception:
                    pass

    def exists(self) -> bool:
        if self._closed:
            return False
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def _on_key_release(self, event: Any = None) -> None:
        if event is not None and getattr(event, "keysym", "") in ("Return", "Escape"):
            return
        self._update_preview()

    def _resolve_current(self) -> dict[str, Any]:
        reach = self._get_reach() if callable(self._get_reach) else {}
        if (
            (self._prefill_groups or self._prefill_hulls)
            and self._prefill_text
            and self._var.get() == self._prefill_initial
        ):
            summary = fast_calls.format_target_summary(
                self._prefill_groups, self._prefill_hulls
            )
            return {
                "status": "ok",
                "groups": list(self._prefill_groups),
                "hulls": list(self._prefill_hulls),
                "text": self._prefill_text,
                "matches": [summary],
                "label": summary,
            }
        if (
            (self._prefill_groups or self._prefill_hulls)
            and self._prefill_prefix
            and self._var.get().startswith(self._prefill_prefix)
        ):
            summary = fast_calls.format_target_summary(
                self._prefill_groups, self._prefill_hulls
            )
            msg = hub_protocol.sanitize_fc_message_text(
                self._var.get()[len(self._prefill_prefix):]
            )
            if not msg:
                return {
                    "status": "no_text",
                    "groups": list(self._prefill_groups),
                    "hulls": list(self._prefill_hulls),
                    "text": "",
                    "matches": [summary],
                    "label": summary,
                }
            return {
                "status": "ok",
                "groups": list(self._prefill_groups),
                "hulls": list(self._prefill_hulls),
                "text": msg,
                "matches": [summary],
                "label": summary,
            }
        return fast_calls.parse_quick_call_input(self._var.get(), reach)

    def _update_preview(self) -> dict[str, Any]:
        reach = self._get_reach() if callable(self._get_reach) else {}
        parsed = self._resolve_current()
        st = parsed["status"]
        if st == "ok":
            txt = fast_calls.format_send_preview(
                parsed["groups"], parsed["hulls"], parsed["text"], reach
            )
            self._preview_lbl.configure(text=txt, fg=FG_GREEN)
        elif st == "ambiguous":
            self._preview_lbl.configure(
                text="Ambiguous: " + ", ".join(parsed["matches"]), fg=FG_ORANGE
            )
        elif st == "no_match":
            self._preview_lbl.configure(text="No matching class or hull in fleet.", fg=FG_RED)
        elif st == "no_text":
            self._preview_lbl.configure(
                text=f"To {parsed['label']}: enter message text", fg=FG_YELLOW
            )
        else:
            self._preview_lbl.configure(
                text="Type: <class/hull> <message>  (Enter=send, Esc=cancel)", fg=FG_DIM
            )
        return parsed

    def _on_return(self, _event: Any = None) -> str:
        parsed = self._update_preview()
        if parsed["status"] != "ok":
            return "break"
        text = parsed["text"]
        groups = list(parsed["groups"])
        hulls = list(parsed["hulls"])
        self._close_and_restore()
        if self._on_send is not None:
            self._on_send(text, groups, hulls)
        return "break"

    def _on_escape(self, _event: Any = None) -> str:
        self.cancel()
        return "break"

    def cancel(self) -> None:
        self._close_and_restore()

    def _close_and_restore(self) -> None:
        self._close_internal(restore_fg=True)

    def _close_internal(self, *, restore_fg: bool) -> None:
        if self._closed:
            return
        self._closed = True
        aid = self._focus_check_after
        self._focus_check_after = None
        if aid is not None:
            try:
                self.win.after_cancel(aid)
            except tk.TclError:
                pass
        try:
            if self.win.winfo_exists():
                self.win.destroy()
        except tk.TclError:
            pass
        if restore_fg and self._prev_hwnd:
            try:
                self._set_fg(self._prev_hwnd)
            except Exception:
                pass
        if self._on_close_cb is not None:
            try:
                self._on_close_cb()
            except Exception:
                pass
