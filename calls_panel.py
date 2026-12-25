"""Shared Message UI widgets (``CallsStrip``, ``CallsEditorDialog``, ``CallHotkeyPopup``).

Used in both the Hub tab's right-middle box and the HUD ``Message`` tile.
Never imports ``fc_gui``. Never calls ``grab_set()``.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import tkinter as tk
from tkinter import ttk
from typing import Any, Callable

import autocomplete
import fast_calls
import hotkey_service
import hub_protocol
import message_targets as mt
import ui_helpers
import window_activator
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

_SEARCH_PLACEHOLDER = "search ship, class, role..."
_MSG_PLACEHOLDER = "type a message..."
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


def _fmt_btn_count(linked: int, total: int) -> str:
    if total <= 0:
        return "0"
    if linked == total:
        return str(total)
    return f"{linked}/{total}"


def _targets_from_legacy_or_new(
    targets: list[Any] | tuple[Any, ...] | None,
    groups: list[str] | tuple[str, ...] | None,
    hulls: list[str] | tuple[str, ...] | None,
) -> list[tuple[str, str]]:
    if targets is not None:
        return mt.normalize_targets(targets)
    return mt.normalize_targets(mt.migrate_legacy_targets(groups or (), hulls or ()))


def _parse_value_key(raw: str) -> tuple[str, str] | None:
    text = str(raw or "").strip()
    if ":" not in text:
        return None
    kind, name = text.split(":", 1)
    return mt.normalize_target((kind, name))


class _FlowFrame(tk.Frame):
    """Lightweight wrapping row container for flat Tk buttons/chips."""

    def __init__(self, parent: tk.Misc, *, bg: str, gap_x: int = 2, gap_y: int = 2) -> None:
        super().__init__(parent, bg=bg, bd=0, highlightthickness=0)
        self._gap_x = gap_x
        self._gap_y = gap_y
        self._items: list[tk.Widget] = []
        self._layout_key: tuple[tuple[int, ...], int, tuple[int, ...]] | None = None
        self.bind("<Configure>", self._on_configure)

    def set_items(self, widgets: list[tk.Widget]) -> None:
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
        self._layout_key = None
        self.reflow()

    def _on_configure(self, event: Any = None) -> None:
        if event is not None and event.widget is not self:
            return
        self.reflow()

    def reflow(self) -> None:
        if not self._items:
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


class _TargetSelector(tk.Frame):
    """Reusable 14 fixed buttons (3 rows) + optional search box + scrollable Added chips.

    Used by ``CallsStrip`` (Hub tab: search ON; HUD tile: search OFF) and
    ``CallsEditorDialog`` (search ON).
    """

    def __init__(
        self,
        parent: tk.Misc,
        *,
        palette: dict[str, str],
        compact: bool = False,
        show_search: bool = True,
        on_change: Callable[[], None] | None = None,
        get_doctrine_context: Callable[[], tuple[str, dict[int, set[str]]]] | None = None,
        right_controls_factory: Callable[[tk.Frame], None] | None = None,
    ) -> None:
        self._pal = palette
        self._compact = bool(compact)
        self._show_search = bool(show_search) and not self._compact
        self._on_change = on_change
        self._get_doc_ctx = get_doctrine_context
        bg = palette["BG_PANEL"]
        super().__init__(parent, bg=bg, bd=0, highlightthickness=0)

        self._message_reach: dict[str, Any] = {}
        self._selected: list[tuple[str, str]] = []  # ordered unique (kind, name)
        self._fixed_btns: dict[tuple[str, str], tk.Button] = {}
        self._fixed_btn_order: list[tk.Button] = []
        self._added_chips: list[tk.Widget] = []
        self._group_rebuild_count: int = 1  # fixed 14 built once at init
        self._search_placeholder_active: bool = False
        self._search_entry: autocomplete.AutocompleteEntry | None = None
        self._added_max_h: int = 44 if self._compact else 52
        try:
            tk_scaling = float(self.tk.call("tk", "scaling"))
        except Exception:
            tk_scaling = 1.3333
        use_small_font = self._compact or (tk_scaling >= 1.5)
        self._btn_font = ("Consolas", 7) if use_small_font else _FONT
        self._btn_font_bold = ("Consolas", 7, "bold") if use_small_font else _FONT_BOLD

        # Compact tile keeps a thin header row (To: + [keep] [edit]).
        # Non-compact (Hub tab / Editor) saves a whole row by putting [keep] [edit]
        # on the right end of the search row and skipping the separate header row.
        self._row_btns1: tk.Frame | None = None
        if not self._show_search:
            self._row_btns1 = tk.Frame(self, bg=bg)
            self._row_btns1.pack(side=tk.TOP, fill=tk.X)
            if right_controls_factory is not None:
                rc = tk.Frame(self._row_btns1, bg=bg)
                rc.pack(side=tk.RIGHT, anchor="n", padx=(3, 0))
                right_controls_factory(rc)
            tk.Label(
                self._row_btns1, text="To:", font=self._btn_font_bold,
                fg=palette["FG_ACCENT"], bg=bg, bd=0, padx=0, pady=0,
            ).pack(side=tk.LEFT, anchor="n", padx=(0, 3), pady=(1, 0))

        # Three explicit fixed rows ([5, 4, 5]) for all modes so every button stays
        # in the exact same place across 250 / 99 / 9 / 0 pilots. Compact HUD tiles
        # wrap the rows in a canvas with auto-appearing scrollbars when resized small.
        self._row_btns2 = tk.Frame(self, bg=bg)
        self._row_btns2.pack(side=tk.TOP, fill=tk.X, pady=(1, 0))
        self._btn_grid_cols: int = 5
        self._btn_widths, self._btn_h = self._measure_fixed_button_sizes()
        self._btn_col_w: int = max(self._btn_widths)
        self._btns_canvas: tk.Canvas | None = None
        self._btns_hsb: ttk.Scrollbar | None = None
        self._btns_vsb: ttk.Scrollbar | None = None
        self._btns_inner: tk.Frame | None = None
        self._btns_req_w: int = 0
        self._btns_req_h: int = 0

        if self._compact:
            btns_canvas = tk.Canvas(
                self._row_btns2, bg=bg, bd=0, highlightthickness=0, height=self._btn_h * 3 + 2
            )
            btns_vsb = ttk.Scrollbar(
                self._row_btns2, orient=tk.VERTICAL, command=btns_canvas.yview
            )
            btns_hsb = ttk.Scrollbar(
                self._row_btns2, orient=tk.HORIZONTAL, command=btns_canvas.xview
            )
            btns_canvas.configure(yscrollcommand=btns_vsb.set, xscrollcommand=btns_hsb.set)
            btns_inner = tk.Frame(btns_canvas, bg=bg, bd=0, highlightthickness=0)
            btns_canvas.create_window((0, 0), window=btns_inner, anchor="nw")
            btns_canvas.pack(side=tk.TOP, fill=tk.X, expand=True)
            self._btns_canvas = btns_canvas
            self._btns_hsb = btns_hsb
            self._btns_vsb = btns_vsb
            self._btns_inner = btns_inner
            row_host = btns_inner
        else:
            row_host = self._row_btns2

        max_row_w = 0
        total_rows_h = 0
        btn_slots_by_idx: dict[int, tk.Button] = {}
        for r_idx, row_indices in enumerate(mt.FIXED_BUTTON_ROWS):
            row_frame = tk.Frame(row_host, bg=bg)
            row_frame.pack(side=tk.TOP, fill=tk.X, pady=(0 if r_idx == 0 else 1, 0))
            row_w = 0
            for c_idx, btn_idx in enumerate(row_indices):
                kind, name, label = mt.FIXED_BUTTONS[btn_idx]
                bw = self._btn_widths[btn_idx]
                pad_l = 0 if c_idx == 0 else 1
                row_w += bw + pad_l
                slot = tk.Frame(
                    row_frame, bg=bg, bd=0, highlightthickness=0,
                    width=bw, height=self._btn_h,
                )
                slot.pack_propagate(False)
                slot.pack(side=tk.LEFT, padx=(pad_l, 0))
                tk_key = mt.target_key(kind, name)
                btn = tk.Button(
                    slot,
                    text=f"{label} 0",
                    command=lambda _k=kind, _n=name: self.toggle_target(_k, _n),
                    **self._btn_opts(active=False, fg=palette["FG_DIM"]),
                )
                btn.pack(fill=tk.BOTH, expand=True)
                ui_helpers.attach_tooltip(
                    btn,
                    mt.tooltip_for_target((kind, name), {}, {}),
                    topmost=self._compact,
                )
                self._fixed_btns[tk_key] = btn
                btn_slots_by_idx[btn_idx] = btn
            max_row_w = max(max_row_w, row_w)
            total_rows_h += self._btn_h + (0 if r_idx == 0 else 1)
        self._fixed_btn_order = [btn_slots_by_idx[i] for i in range(len(mt.FIXED_BUTTONS))]
        self._btns_req_w = max(1, max_row_w)
        self._btns_req_h = max(1, total_rows_h)

        if self._compact and self._btns_canvas is not None:
            self._btns_canvas.configure(
                height=self._btns_req_h,
                scrollregion=(0, 0, self._btns_req_w, self._btns_req_h),
            )
            self._row_btns2.bind("<Configure>", self._sync_compact_btns_scroll)
            self._btns_canvas.bind("<MouseWheel>", self._on_btns_wheel)
            self._btns_canvas.bind("<Shift-MouseWheel>", self._on_btns_shift_wheel)
            if self._btns_inner is not None:
                self._btns_inner.bind("<MouseWheel>", self._on_btns_wheel)
                self._btns_inner.bind("<Shift-MouseWheel>", self._on_btns_shift_wheel)
            for b in self._fixed_btn_order:
                b.bind("<MouseWheel>", self._on_btns_wheel, add="+")
                b.bind("<Shift-MouseWheel>", self._on_btns_shift_wheel, add="+")

        # Row 3 (Hub tab / Editor only): Search autocomplete entry (+ [keep] [edit] on right)
        self._row_search: tk.Frame | None = None
        if self._show_search:
            self._row_search = tk.Frame(self, bg=bg)
            self._row_search.pack(side=tk.TOP, fill=tk.X, pady=(2, 0))
            if right_controls_factory is not None:
                rc = tk.Frame(self._row_search, bg=bg)
                rc.pack(side=tk.RIGHT, padx=(4, 0))
                right_controls_factory(rc)
            self._search_entry = autocomplete.AutocompleteEntry(
                self._row_search,
                completions=[],
                max_shown=12,
                on_select=self._on_search_select,
                matcher=self._match_search,
                font=_FONT_ENTRY,
                bg=palette["BG_ENTRY"],
                fg=palette["FG_WHITE"],
                insertbackground=palette["FG_WHITE"],
                relief=tk.RIDGE,
                bd=1,
            )
            self._search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
            self._search_entry.bind("<FocusIn>", self._on_search_focus_in, add="+")
            self._search_entry.bind("<FocusOut>", self._on_search_focus_out, add="+")
            self._search_entry.bind("<Return>", self._on_search_return, add="+")
            self._show_search_placeholder()

        # Row 4: Added: [chip x] [chip x] ... (hidden when empty, scrollable past ~2 lines)
        self._row_added = tk.Frame(self, bg=bg)
        tk.Label(
            self._row_added, text="Added:", font=_FONT,
            fg=palette["FG_DIM"], bg=bg, bd=0, padx=0, pady=0,
        ).pack(side=tk.LEFT, anchor="n", padx=(0, 3), pady=(2, 0))
        added_wrap = tk.Frame(self._row_added, bg=bg, bd=0, highlightthickness=0)
        self._added_wrap = added_wrap
        added_wrap.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._added_canvas = tk.Canvas(
            added_wrap, bg=bg, bd=0, highlightthickness=0, height=22
        )
        self._added_sb = ttk.Scrollbar(
            added_wrap, orient=tk.VERTICAL, command=self._added_canvas.yview
        )
        self._added_canvas.configure(yscrollcommand=self._added_sb.set)
        self._added_flow = _FlowFrame(self._added_canvas, bg=bg, gap_x=2, gap_y=1)
        self._added_canvas_win = self._added_canvas.create_window(
            (0, 0), window=self._added_flow, anchor="nw"
        )
        self._added_canvas.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._added_canvas.bind("<Configure>", self._on_added_canvas_configure)
        self._added_flow.bind("<Configure>", lambda _e: self._sync_added_scroll())
        self._added_canvas.bind("<MouseWheel>", self._on_added_wheel)
        self._added_flow.bind("<MouseWheel>", self._on_added_wheel)

        self.refresh_visuals()

    def _measure_fixed_button_sizes(self) -> tuple[list[int], int]:
        """Measure fixed pixel width for each button & common height once (independent of live counts).

        Everyone & DPS reserve ``250/250`` and the other 12 reserve ``99/99`` so all
        14 buttons in 3 rows ([5, 4, 5]) stay at identical X positions across counts.
        """
        widths: list[int] = []
        max_h = 16
        opts = self._btn_opts(active=True)
        for _k, _n, label in mt.FIXED_BUTTONS:
            if label in ("Everyone", "DPS"):
                sample = f"{label} 250/250"
            else:
                sample = f"{label} 99/99"
            probe = tk.Button(self._row_btns2, text=sample, **opts)
            try:
                widths.append(max(36, int(probe.winfo_reqwidth())))
                max_h = max(max_h, int(probe.winfo_reqheight()))
            finally:
                try:
                    probe.destroy()
                except tk.TclError:
                    pass
        return widths, max_h

    def _sync_compact_btns_scroll(self, _event: Any = None) -> None:
        canvas = self._btns_canvas
        hsb = self._btns_hsb
        vsb = self._btns_vsb
        if canvas is None or hsb is None or vsb is None:
            return
        try:
            avail_w = int(self._row_btns2.winfo_width())
            if avail_w <= 20:
                return
            need_h = avail_w < self._btns_req_w
            hsb_shown = bool(hsb.winfo_manager())
            if need_h and not hsb_shown:
                hsb.pack(side=tk.BOTTOM, fill=tk.X, after=canvas)
            elif not need_h and hsb_shown:
                hsb.pack_forget()
                canvas.xview_moveto(0.0)
            # Check vertical space from the enclosing strip if realized.
            avail_h = self._btns_req_h
            parent = self.master
            if parent is not None:
                try:
                    strip_h = int(parent.winfo_height())
                except (tk.TclError, ValueError):
                    strip_h = 0
                if strip_h > 40:
                    reserved = 10
                    for sib in parent.winfo_children():
                        if sib is self or not sib.winfo_manager():
                            continue
                        try:
                            sh = int(sib.winfo_height())
                            if sh <= 1:
                                sh = int(sib.winfo_reqheight())
                            reserved += sh + 2
                        except (tk.TclError, ValueError):
                            pass
                    if self._row_btns1 is not None and self._row_btns1.winfo_manager():
                        try:
                            reserved += max(int(self._row_btns1.winfo_height()), int(self._row_btns1.winfo_reqheight())) + 2
                        except (tk.TclError, ValueError):
                            pass
                    if hsb.winfo_manager():
                        reserved += max(12, int(hsb.winfo_reqheight()))
                    avail_h = max(self._btn_h + 2, strip_h - reserved)
            vis_h = min(self._btns_req_h, avail_h)
            need_v = self._btns_req_h > vis_h
            vsb_shown = bool(vsb.winfo_manager())
            if need_v and not vsb_shown:
                vsb.pack(side=tk.RIGHT, fill=tk.Y, before=canvas)
            elif not need_v and vsb_shown:
                vsb.pack_forget()
                canvas.yview_moveto(0.0)
            canvas.configure(
                height=vis_h,
                scrollregion=(0, 0, self._btns_req_w, self._btns_req_h),
            )
        except (tk.TclError, ValueError):
            pass

    def _on_btns_wheel(self, event: Any) -> None:
        if self._btns_canvas is None or self._btns_vsb is None:
            return
        if not self._btns_vsb.winfo_manager():
            return
        delta = getattr(event, "delta", 0)
        if delta:
            self._btns_canvas.yview_scroll(-1 if delta > 0 else 1, "units")

    def _on_btns_shift_wheel(self, event: Any) -> None:
        if self._btns_canvas is None or self._btns_hsb is None:
            return
        if not self._btns_hsb.winfo_manager():
            return
        delta = getattr(event, "delta", 0)
        if delta:
            self._btns_canvas.xview_scroll(-1 if delta > 0 else 1, "units")

    def _btn_opts(self, *, active: bool = False, fg: str | None = None) -> dict[str, Any]:
        pal = self._pal
        return {
            "font": self._btn_font_bold if active else self._btn_font,
            "bg": pal["FG_ACCENT"] if active else pal["BG_ENTRY"],
            "fg": pal["BG_DARK"] if active else (fg or pal["FG_TEXT"]),
            "activebackground": pal["FG_ACCENT"] if active else pal["BORDER_COLOR"],
            "activeforeground": pal["BG_DARK"] if active else pal["FG_WHITE"],
            "relief": tk.RIDGE,
            "bd": 1,
            "padx": 2 if self._compact else 1,
            "pady": 0,
            "highlightthickness": 0,
            "takefocus": 0,
            "cursor": "hand2",
        }

    def _doc_ctx(self) -> tuple[str, dict[int, set[str]]]:
        fn = self._get_doc_ctx
        if callable(fn):
            try:
                res = fn()
                if isinstance(res, tuple) and len(res) == 2:
                    return (str(res[0] or ""), dict(res[1] or {}))
            except Exception:
                pass
        return ("", {})

    def set_doctrine_context_fn(
        self, fn: Callable[[], tuple[str, dict[int, set[str]]]] | None
    ) -> None:
        self._get_doc_ctx = fn
        self.refresh_visuals()

    def _selected_keys(self) -> set[tuple[str, str]]:
        return {mt.target_key(k, n) for k, n in self._selected}

    def get_targets(self) -> list[tuple[str, str]]:
        return list(self._selected)

    def set_targets(self, targets: list[Any] | tuple[Any, ...] | None) -> None:
        self._selected = mt.normalize_targets(targets)
        self._render_added_chips()
        self.refresh_visuals()

    def clear_targets(self) -> None:
        self._selected.clear()
        self._render_added_chips()
        self.refresh_visuals()

    def toggle_target(self, kind: str, name: str) -> None:
        norm = mt.normalize_target((kind, name))
        if norm is None:
            return
        tk_key = mt.target_key(*norm)
        if tk_key in self._selected_keys():
            self._selected = [t for t in self._selected if mt.target_key(*t) != tk_key]
        else:
            self._selected.append(norm)
        self._render_added_chips()
        self.refresh_visuals()
        if callable(self._on_change):
            self._on_change()

    def add_target(self, kind: str, name: str) -> None:
        norm = mt.normalize_target((kind, name))
        if norm is None:
            return
        tk_key = mt.target_key(*norm)
        if tk_key not in self._selected_keys():
            self._selected.append(norm)
            self._render_added_chips()
            self.refresh_visuals()
            if callable(self._on_change):
                self._on_change()

    def remove_target(self, kind: str, name: str) -> None:
        tk_key = mt.target_key(kind, name)
        before = len(self._selected)
        self._selected = [t for t in self._selected if mt.target_key(*t) != tk_key]
        if len(self._selected) != before:
            self._render_added_chips()
            self.refresh_visuals()
            if callable(self._on_change):
                self._on_change()

    def has_leftover_search_text(self) -> bool:
        e = self._search_entry
        if e is None or self._search_placeholder_active:
            return False
        try:
            return bool(e.get().strip())
        except tk.TclError:
            return False

    def get_search_text(self) -> str:
        e = self._search_entry
        if e is None or self._search_placeholder_active:
            return ""
        try:
            return str(e.get() or "")
        except tk.TclError:
            return ""

    def set_search_text(self, text: str) -> None:
        e = self._search_entry
        if e is None:
            return
        raw = str(text or "")
        try:
            if raw:
                self._search_placeholder_active = False
                e.delete(0, tk.END)
                e.insert(0, raw)
                e.configure(fg=self._pal["FG_WHITE"])
            else:
                self.clear_search()
        except tk.TclError:
            pass

    def clear_search(self) -> None:
        e = self._search_entry
        if e is None:
            return
        try:
            e._close_dropdown()
            e.delete(0, tk.END)
            if e.focus_get() is not e:
                self._show_search_placeholder()
        except tk.TclError:
            pass

    def _show_search_placeholder(self) -> None:
        e = self._search_entry
        if e is None:
            return
        try:
            self._search_placeholder_active = True
            e.delete(0, tk.END)
            e.insert(0, _SEARCH_PLACEHOLDER)
            e.configure(fg=self._pal["FG_DIM"])
        except tk.TclError:
            pass

    def _on_search_focus_in(self, _e: Any = None) -> None:
        e = self._search_entry
        if e is None or not self._search_placeholder_active:
            return
        try:
            self._search_placeholder_active = False
            e.delete(0, tk.END)
            e.configure(fg=self._pal["FG_WHITE"])
        except tk.TclError:
            pass

    def _on_search_focus_out(self, _e: Any = None) -> None:
        e = self._search_entry
        if e is None or self._search_placeholder_active:
            return
        try:
            if not e.get():
                self._show_search_placeholder()
        except tk.TclError:
            pass

    def _match_search(self, text: str, max_shown: int) -> list[tuple[str, str]]:
        if self._search_placeholder_active:
            return []
        dname, tag_idx = self._doc_ctx()
        hits = mt.search_targets(
            text, self._message_reach, dname, tag_idx, max_results=max_shown
        )
        return [(h["value_key"], h["display_label"]) for h in hits]

    def _on_search_select(self) -> None:
        e = self._search_entry
        if e is None:
            return
        try:
            raw = e.get()
        except tk.TclError:
            return
        parsed = _parse_value_key(raw)
        if parsed is None:
            return
        kind, name = parsed
        # Fixed button items mark the existing button instead of adding an Added chip.
        if mt.fixed_button_index(kind, name) is not None:
            self.add_target(kind, name)
        else:
            self.add_target(kind, name)
        try:
            self._search_placeholder_active = False
            e.delete(0, tk.END)
            e.configure(fg=self._pal["FG_WHITE"])
            e.focus_set()
        except tk.TclError:
            pass

    def _on_search_return(self, _e: Any = None) -> str:
        # Prevent Enter from triggering a dialog default or leaving text stuck.
        return "break"

    def update_reach(self, message_reach: Any) -> None:
        self._message_reach = dict(message_reach) if isinstance(message_reach, dict) else {}
        self._render_added_chips(update_only=True)
        self.refresh_visuals()
        if self._search_entry is not None and not self._search_placeholder_active:
            self._search_entry.refresh_open_dropdown()

    def refresh_visuals(self) -> None:
        pal = self._pal
        _dname, tag_idx = self._doc_ctx()
        sel_keys = self._selected_keys()
        everyone_on = ("everyone", "everyone") in sel_keys

        for kind, name, label in mt.FIXED_BUTTONS:
            tk_key = mt.target_key(kind, name)
            btn = self._fixed_btns.get(tk_key)
            if btn is None:
                continue
            linked, total = mt.compute_targets_reach([(kind, name)], self._message_reach, tag_idx)
            btn_text = f"{label} {_fmt_btn_count(linked, total)}"
            active = tk_key in sel_keys
            is_dim_active = active and everyone_on and kind != "everyone"
            if is_dim_active:
                bg = pal["BORDER_COLOR"]
                fg = pal["FG_DIM"]
                font = self._btn_font_bold
            elif active:
                bg = pal["FG_ACCENT"]
                fg = pal["BG_DARK"]
                font = self._btn_font_bold
            else:
                bg = pal["BG_ENTRY"]
                fg = pal["FG_DIM"] if total <= 0 else pal["FG_TEXT"]
                font = self._btn_font
            try:
                btn.configure(
                    text=btn_text,
                    font=font,
                    bg=bg,
                    fg=fg,
                    activebackground=bg if active else pal["BORDER_COLOR"],
                    activeforeground=fg if active else pal["FG_WHITE"],
                )
            except tk.TclError:
                pass
            tip = mt.tooltip_for_target((kind, name), self._message_reach, tag_idx)
            ui_helpers.update_tooltip(btn, tip)

    def _added_targets(self) -> list[tuple[str, str]]:
        return [t for t in self._selected if mt.fixed_button_index(*t) is None]

    def _render_added_chips(self, *, update_only: bool = False) -> None:
        added = self._added_targets()
        _dname, tag_idx = self._doc_ctx()
        everyone_on = ("everyone", "everyone") in self._selected_keys()
        pal = self._pal

        if not added:
            if update_only and not self._added_chips:
                return
            for w in self._added_chips:
                try:
                    w.destroy()
                except tk.TclError:
                    pass
            self._added_chips.clear()
            self._added_flow.set_items([])
            if self._row_added.winfo_manager():
                self._row_added.pack_forget()
            return

        if not self._row_added.winfo_manager():
            anchor_w = self._row_search if (self._row_search is not None and self._row_search.winfo_manager()) else self._row_btns2
            self._row_added.pack(side=tk.TOP, fill=tk.X, pady=(2, 0), after=anchor_w)

        if update_only and len(self._added_chips) == len(added):
            for chip, (k, n) in zip(self._added_chips, added):
                linked, total = mt.compute_targets_reach([(k, n)], self._message_reach, tag_idx)
                lbl_txt = f"{n} {_fmt_btn_count(linked, total)} x"
                try:
                    chip.configure(
                        text=lbl_txt,
                        bg=pal["BORDER_COLOR"] if everyone_on else pal["FG_ACCENT"],
                        fg=pal["FG_DIM"] if everyone_on else pal["BG_DARK"],
                    )
                except tk.TclError:
                    pass
                ui_helpers.update_tooltip(
                    chip, mt.tooltip_for_target((k, n), self._message_reach, tag_idx)
                )
            self._added_flow.invalidate_and_reflow()
            self._sync_added_scroll()
            return

        for w in self._added_chips:
            try:
                w.destroy()
            except tk.TclError:
                pass
        self._added_chips.clear()
        for k, n in added:
            linked, total = mt.compute_targets_reach([(k, n)], self._message_reach, tag_idx)
            chip = tk.Button(
                self._added_flow,
                text=f"{n} {_fmt_btn_count(linked, total)} x",
                command=lambda _k=k, _n=n: self.remove_target(_k, _n),
                font=_FONT_BOLD,
                bg=pal["BORDER_COLOR"] if everyone_on else pal["FG_ACCENT"],
                fg=pal["FG_DIM"] if everyone_on else pal["BG_DARK"],
                activebackground=pal["FG_RED"],
                activeforeground=pal["FG_WHITE"],
                relief=tk.RIDGE,
                bd=1,
                padx=4,
                pady=0,
                highlightthickness=0,
                takefocus=0,
                cursor="hand2",
            )
            tip = mt.tooltip_for_target((k, n), self._message_reach, tag_idx)
            ui_helpers.attach_tooltip(chip, tip, topmost=self._compact)
            self._added_chips.append(chip)
        self._added_flow.set_items(list(self._added_chips))
        self._sync_added_scroll()

    def _on_added_canvas_configure(self, event: Any = None) -> None:
        try:
            wrap_w = int(self._added_wrap.winfo_width())
            sb_shown = bool(self._added_sb.winfo_manager())
            sb_w = int(self._added_sb.winfo_reqwidth()) if sb_shown else 0
            raw_w = int(event.width if event is not None else self._added_canvas.winfo_width())
            w = max(40, wrap_w - sb_w) if (wrap_w > 20 and sb_shown) else max(40, raw_w)
            if raw_w > 1 or wrap_w > 1:
                self._added_canvas.itemconfigure(self._added_canvas_win, width=w)
                self._added_flow.configure(width=w)
                self._added_flow.invalidate_and_reflow()
            self._sync_added_scroll()
        except tk.TclError:
            pass

    def _sync_added_scroll(self) -> None:
        try:
            req_h = max(18, int(self._added_flow.cget("height") or 18))
            need_sb = req_h > self._added_max_h
            sb_shown = bool(self._added_sb.winfo_manager())
            if need_sb and not sb_shown:
                self._added_sb.pack(side=tk.RIGHT, fill=tk.Y, before=self._added_canvas)
            elif not need_sb and sb_shown:
                self._added_sb.pack_forget()
                self._added_canvas.yview_moveto(0.0)
            vis_h = min(req_h, self._added_max_h)
            cw = max(1, int(self._added_canvas.winfo_width() or 1))
            self._added_canvas.configure(height=vis_h, scrollregion=(0, 0, cw, req_h))
        except (tk.TclError, ValueError):
            pass

    def _on_added_wheel(self, event: Any) -> None:
        delta = getattr(event, "delta", 0)
        if delta:
            self._added_canvas.yview_scroll(-1 if delta > 0 else 1, "units")


class CallsStrip(tk.Frame):
    """Shared Message selector & Send strip (zero Entry widgets on compact HUD tile).

    Safety invariants:
    - Clicking ANY target, text, or saved-message button NEVER sends. Only ``[ SEND ]`` sends.
    - Sending clears selected targets and text UNLESS ``[keep]`` is ON.
    - 14 fixed buttons stay in the exact same order & place at all fleet sizes.
    """

    def __init__(
        self,
        parent: tk.Misc,
        *,
        compact: bool = False,
        connected: bool = True,
        on_send: Callable[..., Any] | None = None,
        on_open_editor: Callable[[], None] | None = None,
        on_update_saved: Callable[[list[str], list[dict[str, Any]]], Any] | None = None,
        on_open_type_popup: Callable[..., Any] | None = None,
        get_doctrine_context: Callable[[], tuple[str, dict[int, set[str]]]] | None = None,
        quick_texts: list[str] | tuple[str, ...] | None = None,
        saved_calls: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
        palette: dict[str, str] | None = None,
    ) -> None:
        pal = dict(_DEFAULT_PALETTE)
        if isinstance(palette, dict):
            pal.update(palette)
        self._pal = pal
        self._compact = bool(compact)
        self._connected: bool = bool(connected)
        self._on_send_cb = on_send
        self._on_open_editor_cb = on_open_editor
        self._on_update_saved_cb = on_update_saved
        self._on_open_type_popup_cb = on_open_type_popup
        self._get_doc_ctx = get_doctrine_context

        bg = pal["BG_PANEL"]
        super().__init__(parent, bg=bg, bd=0, highlightthickness=0)

        self._message_reach: dict[str, Any] = {}
        self._selected_text: str = ""
        self._pinned: bool = False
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
        self._text_var: tk.StringVar | None = None
        self._text_trace_id: str | None = None
        self._text_entry: tk.Entry | None = None
        self._btn_save_text: tk.Button | None = None
        self._btn_save_last: tk.Button | None = None
        self._btn_type: tk.Button | None = None
        self._saved_canvas: tk.Canvas | None = None
        self._saved_scrollbar: ttk.Scrollbar | None = None
        self._saved_canvas_win: int | None = None
        self._saved_max_h: int = 52 if self._compact else 72
        self._last_strip_h: int = 0

        self._quick_texts: list[str] = fast_calls.sanitize_quick_texts(quick_texts)
        self._quick_btns: dict[str, tk.Button] = {}
        self._saved_calls: list[dict[str, Any]] = fast_calls.sanitize_saved_calls(saved_calls)
        self._saved_btns: list[tk.Button] = []
        self._saved_empty_lbl: tk.Label | None = None
        self._saved_menu: tk.Menu | None = None

        self._build_ui()
        self.bind("<Destroy>", self._on_destroy)
        self._render_saved_buttons()
        self._refresh_action_row()
        self._refresh_status_label()

    @property
    def _group_btns(self) -> dict[tuple[str, str], tk.Button]:
        return self._selector._fixed_btns

    @property
    def _group_rebuild_count(self) -> int:
        return self._selector._group_rebuild_count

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

        # Pack bottom rows FIRST so [ SEND ] & status stay visible at small sizes / 1.5x scaling.
        self._row_status = tk.Frame(self, bg=bg)
        self._row_status.pack(side=tk.BOTTOM, fill=tk.X, padx=pad_x, pady=(0, pad_y))
        self._btn_save_last = tk.Button(
            self._row_status,
            text="Save",
            command=self._on_save_last_click,
            **self._btn_opts(active=False, fg=pal["FG_TEXT"]),
        )
        self._lbl_status = tk.Label(
            self._row_status, text="", font=_FONT, fg=pal["FG_DIM"], bg=bg,
            anchor="w", justify="left", wraplength=220 if self._compact else 360,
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
                text="Tip: set a quick-message key in edit",
                font=("Consolas", 8),
                fg=pal["FG_DIM"],
                bg=bg,
            )
            self._lbl_hk_tip.pack(side=tk.RIGHT, padx=(4, 6))

        def _build_right_ctrls(rc: tk.Frame) -> None:
            self._btn_pin = tk.Button(
                rc, text="keep", command=self._toggle_pin,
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
                rc, text="edit", command=self._on_edit_click,
                **self._btn_opts(active=False, fg=pal["FG_DIM"]),
            )
            self._btn_edit.pack(side=tk.LEFT)

        self._selector = _TargetSelector(
            self,
            palette=pal,
            compact=self._compact,
            show_search=not self._compact,
            on_change=self._refresh_action_row,
            get_doctrine_context=self._get_doc_ctx,
            right_controls_factory=_build_right_ctrls,
        )
        self._selector.pack(side=tk.TOP, fill=tk.X, padx=pad_x, pady=(pad_y, 0))

        # Text entry (Hub tab only; compact HUD tile has zero Entry widgets).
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

        # Saved: row (scrollable)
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
        self._saved_flow.bind("<Configure>", lambda _e: self._sync_saved_scroll())
        self._saved_canvas.bind("<MouseWheel>", self._on_saved_wheel)
        self._saved_flow.bind("<MouseWheel>", self._on_saved_wheel)
        if self._compact:
            self.bind("<Configure>", self._on_strip_configure)
        self._saved_empty_lbl = tk.Label(
            self._saved_flow,
            text="Type a message and press Save to keep it here.",
            font=_FONT, fg=pal["FG_DIM"], bg=bg, anchor="w", justify="left",
            wraplength=200 if self._compact else 360,
        )

    def _on_destroy(self, event: Any = None) -> None:
        if event is not None and event.widget is self:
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

    def _doc_ctx(self) -> tuple[str, dict[int, set[str]]]:
        fn = self._get_doc_ctx
        if callable(fn):
            try:
                res = fn()
                if isinstance(res, tuple) and len(res) == 2:
                    return (str(res[0] or ""), dict(res[1] or {}))
            except Exception:
                pass
        return ("", {})

    # -- public API ---------------------------------------------------------

    def set_callbacks(
        self,
        *,
        on_send: Callable[..., Any] | None = None,
        on_open_editor: Callable[[], None] | None = None,
        on_update_saved: Callable[[list[str], list[dict[str, Any]]], Any] | None = None,
        on_open_type_popup: Callable[..., Any] | None = None,
        get_doctrine_context: Callable[[], tuple[str, dict[int, set[str]]]] | None = None,
    ) -> None:
        if on_send is not None:
            self._on_send_cb = on_send
        if on_open_editor is not None:
            self._on_open_editor_cb = on_open_editor
        if on_update_saved is not None:
            self._on_update_saved_cb = on_update_saved
        if on_open_type_popup is not None:
            self._on_open_type_popup_cb = on_open_type_popup
        if get_doctrine_context is not None:
            self._get_doc_ctx = get_doctrine_context
            self._selector.set_doctrine_context_fn(get_doctrine_context)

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
        self._selector.update_reach(self._message_reach)
        self._refresh_action_row()

    def set_connected(self, connected: bool) -> None:
        want = bool(connected)
        if want == self._connected:
            return
        self._connected = want
        self._refresh_action_row()
        self._refresh_status_label()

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
        targets: list[Any] | tuple[Any, ...] | None = None,
    ) -> None:
        valid_id = (
            msg_id
            if isinstance(msg_id, int) and not isinstance(msg_id, bool) and msg_id > 0
            else None
        )
        self._status_is_error = False
        clean_text = hub_protocol.sanitize_fc_message_text(text)
        if clean_text:
            resolved_t = _targets_from_legacy_or_new(targets, groups, hulls)
            self._last_sent_call = {
                "text": clean_text,
                "targets": mt.targets_to_dicts(resolved_t),
                "groups": [str(g).strip().lower() for g in (groups or ()) if str(g).strip()],
                "hulls": [str(h).strip() for h in (hulls or ()) if str(h).strip()],
            }
        elif self._pending_sent_call is not None:
            self._last_sent_call = dict(self._pending_sent_call)
        self._pending_sent_call = None
        shown_i = max(0, int(shown or 0))
        total_i = max(0, int(total or 0))
        col = self._pal["FG_GREEN"] if (total_i > 0 and shown_i >= total_i) else self._pal["FG_YELLOW"]
        if valid_id is None:
            self._last_sent_msg_id = None
            self._last_sent_total = 0
            self._last_call_desc = ""
            self.set_last_status(f"Last: shown to {shown_i} of {total_i}", col, is_error=False)
            self._refresh_save_last_btn()
            return
        self._last_sent_msg_id = valid_id
        self._last_sent_total = total_i
        if desc:
            self._last_call_desc = desc
        prefix = f"Last: {self._last_call_desc}, " if self._last_call_desc else "Last: "
        self.set_last_status(f"{prefix}shown to {shown_i} of {total_i}", col, is_error=False)
        self._refresh_save_last_btn()

    def update_status_from_snapshot(self, snap: dict[str, Any]) -> None:
        if not isinstance(snap, dict) or self._status_is_error:
            return
        target_id = self._last_sent_msg_id
        if target_id is None:
            return
        status_obj = snap.get("fc_messages_status")
        if status_obj is None:
            return
        matched_entry: dict[str, Any] | None = None
        if isinstance(status_obj, dict):
            cand = status_obj.get(str(target_id)) or status_obj.get(target_id)
            if isinstance(cand, dict):
                matched_entry = cand
        elif isinstance(status_obj, list):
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
        groups: list[str] | tuple[str, ...] = (),
        hulls: list[str] | tuple[str, ...] = (),
        *,
        targets: list[Any] | tuple[Any, ...] | None = None,
    ) -> bool:
        if self._selector.get_targets() or self._selected_text:
            return False
        clean_text = hub_protocol.sanitize_fc_message_text(text)
        restored = _targets_from_legacy_or_new(targets, groups, hulls)
        if not clean_text or not restored:
            return False
        self._selector.set_targets(restored)
        self._set_entry_text(clean_text)
        self._refresh_action_row()
        return True

    def clear_after_send(self) -> None:
        if self._pinned:
            return
        self._selector.clear_targets()
        self._set_entry_text("")
        self._refresh_action_row()

    def reset_room_state(self) -> None:
        self._connected = False
        self._last_sent_msg_id = None
        self._last_sent_total = 0
        self._last_call_desc = ""
        self._last_sent_call = None
        self._pending_sent_call = None
        self._waiting = False
        self._queued_count = 0
        self._status_is_error = False
        self._last_status_text = ""
        self._selector.clear_targets()
        self._selector.clear_search()
        self._set_entry_text("")
        self.update_reach({})
        self._refresh_status_label()
        self._refresh_action_row()

    def capture_draft_state(self) -> dict[str, Any]:
        return {
            "targets": mt.targets_to_dicts(self._selector.get_targets()),
            "groups": [],
            "hulls": [],
            "text": self._selected_text,
            "search_text": self._selector.get_search_text(),
            "pinned": bool(self._pinned),
            "waiting": bool(self._waiting),
            "queued_count": int(self._queued_count),
        }

    def restore_draft_state(self, state: dict[str, Any] | None) -> None:
        if not isinstance(state, dict):
            return
        restored = _targets_from_legacy_or_new(
            state.get("targets"), state.get("groups"), state.get("hulls")
        )
        self._selector.set_targets(restored)
        self._set_entry_text(hub_protocol.sanitize_fc_message_text(state.get("text")))
        if "search_text" in state:
            self._selector.set_search_text(str(state.get("search_text") or ""))
        self._pinned = bool(state.get("pinned", False))
        if "waiting" in state:
            self._waiting = bool(state.get("waiting", False))
            self._queued_count = max(0, int(state.get("queued_count", 0) or 0))
            self._refresh_status_label()
        self._apply_pin_visual()
        self._refresh_action_row()

    def set_calls_hotkey_hint(self, has_hotkey: bool) -> None:
        tip = getattr(self, "_lbl_hk_tip", None)
        if tip is None:
            return
        if has_hotkey:
            if tip.winfo_manager():
                tip.pack_forget()
        else:
            if not tip.winfo_manager():
                tip.pack(side=tk.RIGHT, padx=(4, 6))

    # -- message text entry helpers (Hub tab only) --------------------------

    def _show_placeholder(self) -> None:
        if self._text_entry is None or self._text_var is None:
            return
        self._syncing_entry = True
        try:
            self._placeholder_active = True
            self._text_var.set(_MSG_PLACEHOLDER)
            self._text_entry.configure(fg=self._pal["FG_DIM"])
        except tk.TclError:
            pass
        finally:
            self._syncing_entry = False

    def _hide_placeholder(self) -> None:
        if self._text_entry is None or self._text_var is None or not self._placeholder_active:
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
                    focused = self._text_entry.focus_get() is self._text_entry
                except tk.TclError:
                    focused = False
                if focused:
                    self._placeholder_active = False
                    self._text_var.set("")
                    self._text_entry.configure(fg=self._pal["FG_WHITE"])
                else:
                    self._placeholder_active = True
                    self._text_var.set(_MSG_PLACEHOLDER)
                    self._text_entry.configure(fg=self._pal["FG_DIM"])
        except tk.TclError:
            pass
        finally:
            self._syncing_entry = False

    def _on_entry_focus_in(self, _e: Any = None) -> None:
        self._hide_placeholder()

    def _on_entry_focus_out(self, _e: Any = None) -> None:
        if self._text_var is not None and not self._placeholder_active and not self._text_var.get():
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
        self._update_quick_highlights()
        self._refresh_action_row()

    def _on_entry_return(self, _e: Any = None) -> str:
        if self._connected and self._selector.get_targets() and self._selected_text:
            self._on_send_click()
        return "break"

    # -- saved messages rendering & persistence -----------------------------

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
            w = max(40, wrap_w - sb_w) if (wrap_w > 20 and sb_shown) else max(40, raw_w)
            if raw_w > 1 or wrap_w > 1:
                self._saved_canvas.itemconfigure(self._saved_canvas_win, width=w)
                self._saved_flow.configure(width=w)
                if self._saved_empty_lbl is not None:
                    self._saved_empty_lbl.configure(wraplength=max(120, w - 8))
                self._saved_flow.invalidate_and_reflow()
            self._sync_saved_scroll()
        except tk.TclError:
            pass

    def _on_strip_configure(self, event: Any = None) -> None:
        if not self._compact:
            return
        try:
            h = int(event.height if event is not None else self.winfo_height())
        except (tk.TclError, ValueError, TypeError):
            return
        if h > 1 and h != self._last_strip_h:
            self._last_strip_h = h
            self._selector._sync_compact_btns_scroll()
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
        used_h = 8
        for row in (self._row_status, self._row_action, self._selector):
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
            wrap_w = int(wrap.winfo_width()) if wrap is not None else 0
            canvas_w = int(canvas.winfo_width())
            sb_w = int(sb.winfo_reqwidth()) if sb_shown else 0
            inner_w = max(40, wrap_w - sb_w) if wrap_w > 20 else (max(40, canvas_w) if canvas_w > 20 else 0)
            if inner_w > 0 and self._saved_canvas_win is not None:
                canvas.itemconfigure(self._saved_canvas_win, width=inner_w)
                self._saved_flow.configure(width=inner_w)
                self._saved_flow.invalidate_and_reflow()
                req_h = max(20, int(self._saved_flow.cget("height") or 20))
            vis_h = min(req_h, max_h)
            canvas.configure(height=vis_h, scrollregion=(0, 0, max(1, inner_w or canvas_w), req_h))
        except (tk.TclError, ValueError):
            pass

    def _on_saved_wheel(self, event: Any) -> None:
        if self._saved_canvas is not None:
            delta = getattr(event, "delta", 0)
            if delta:
                self._saved_canvas.yview_scroll(-1 if delta > 0 else 1, "units")

    def _render_saved_buttons(self) -> None:
        for b in self._saved_btns:
            try:
                b.destroy()
            except tk.TclError:
                pass
        self._saved_btns.clear()
        self._quick_btns.clear()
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
                pack_kw: dict[str, Any] = {"side": tk.TOP, "fill": tk.X, "padx": 5, "pady": (2, 0)}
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
            else:
                pack_kw["after"] = self._selector
            self._row_saved.pack(**pack_kw)

        widgets: list[tk.Widget] = []
        for idx, entry in enumerate(self._saved_calls):
            lbl = str(entry.get("label") or entry.get("text") or "")
            hk = str(entry.get("hotkey") or "").strip()
            btn_text = f"{lbl} [{hk}]" if (hk and not self._compact) else lbl
            btn = tk.Button(
                self._saved_flow,
                text=btn_text,
                command=lambda _e=dict(entry): self._fill_saved_message(_e),
                **self._btn_opts(active=False, fg=self._pal["FG_YELLOW"]),
            )
            btn.bind("<Button-3>", lambda ev, _i=idx: self._open_saved_menu(ev, "ship", _i))
            if hk:
                ui_helpers.attach_tooltip(btn, f"Hotkey: {hk}", topmost=self._compact)
            self._saved_btns.append(btn)
            widgets.append(btn)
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
                self._pal["FG_ORANGE"], is_error=False,
            )
            return
        self._persist_saved_lists(list(self._quick_texts) + [clean], self._saved_calls)
        self.set_last_status("Saved.", self._pal["FG_GREEN"], is_error=False)

    def _save_with_targets(self, text: str, targets: list[tuple[str, str]]) -> None:
        clean = hub_protocol.sanitize_fc_message_text(text)
        norm_t = mt.normalize_targets(targets)
        if not clean or not norm_t:
            return
        if fast_calls.is_saved_call_saved(clean, (), (), self._saved_calls, targets=norm_t):
            self.set_last_status("Already saved.", self._pal["FG_DIM"], is_error=False)
            return
        if len(self._saved_calls) >= fast_calls.MAX_SAVED_CALLS:
            self.set_last_status(
                f"Saved messages full (max {fast_calls.MAX_SAVED_CALLS}).",
                self._pal["FG_ORANGE"], is_error=False,
            )
            return
        summary = mt.format_targets_summary(norm_t)
        label = hub_protocol.sanitize_text(
            f"{summary}: {clean}", fast_calls.MAX_SAVED_CALL_LABEL_LEN
        )
        new_entry = {
            "label": label,
            "text": clean,
            "targets": mt.targets_to_dicts(norm_t),
            "groups": [],
            "hulls": [],
            "hotkey": "",
        }
        self._persist_saved_lists(self._quick_texts, list(self._saved_calls) + [new_entry])
        self.set_last_status("Saved.", self._pal["FG_GREEN"], is_error=False)

    def _show_save_choice_menu(
        self, anchor: tk.Widget | None, text: str, targets: list[tuple[str, str]]
    ) -> None:
        summary = mt.format_targets_summary(targets)
        menu = tk.Menu(
            self, tearoff=0, bg=self._pal["BG_ENTRY"], fg=self._pal["FG_TEXT"],
            activebackground=self._pal["BORDER_COLOR"], activeforeground=self._pal["FG_WHITE"],
            font=_FONT,
        )
        menu.add_command(label="Text only", command=lambda _t=text: self._save_text_only(_t))
        menu.add_command(
            label=f"With {summary}",
            command=lambda _t=text, _tg=list(targets): self._save_with_targets(_t, _tg),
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
        targets = self._selector.get_targets()
        if targets:
            self._show_save_choice_menu(self._btn_save_text, text, targets)
        else:
            self._save_text_only(text)

    def _on_save_last_click(self) -> None:
        last = self._last_sent_call
        if not isinstance(last, dict):
            return
        text = hub_protocol.sanitize_fc_message_text(last.get("text"))
        if not text:
            return
        targets = _targets_from_legacy_or_new(
            last.get("targets"), last.get("groups"), last.get("hulls")
        )
        if targets:
            self._show_save_choice_menu(self._btn_save_last, text, targets)
        else:
            self._save_text_only(text)

    def _open_saved_menu(self, event: Any, kind: str, idx: int) -> None:
        menu = tk.Menu(
            self, tearoff=0, bg=self._pal["BG_ENTRY"], fg=self._pal["FG_TEXT"],
            activebackground=self._pal["BORDER_COLOR"], activeforeground=self._pal["FG_WHITE"],
            font=_FONT,
        )
        items = self._saved_calls if kind == "ship" else self._quick_texts
        menu.add_command(label="Edit", command=self._on_edit_click)
        menu.add_command(
            label="Move left", state=(tk.NORMAL if idx > 0 else tk.DISABLED),
            command=lambda: self._move_saved_item(kind, idx, -1),
        )
        menu.add_command(
            label="Move right", state=(tk.NORMAL if idx + 1 < len(items) else tk.DISABLED),
            command=lambda: self._move_saved_item(kind, idx, 1),
        )
        menu.add_separator()
        menu.add_command(label="Remove", command=lambda: self._remove_saved_item(kind, idx))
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
        if isinstance(last, dict) and not self._status_is_error and not self._waiting and last.get("text"):
            targets = _targets_from_legacy_or_new(
                last.get("targets"), last.get("groups"), last.get("hulls")
            )
            show = not fast_calls.is_call_saved(
                last.get("text", ""), (), (), self._quick_texts, self._saved_calls,
                targets=targets,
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

    def _update_quick_highlights(self) -> None:
        pal = self._pal
        for txt, btn in self._quick_btns.items():
            active = (txt == self._selected_text)
            try:
                btn.configure(
                    font=_FONT_BOLD if active else _FONT,
                    bg=pal["FG_ACCENT"] if active else pal["BG_ENTRY"],
                    fg=pal["BG_DARK"] if active else pal["FG_TEXT"],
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
            )
        except tk.TclError:
            pass

    def _refresh_action_row(self) -> None:
        pal = self._pal
        targets = self._selector.get_targets()
        _dname, tag_idx = self._doc_ctx()
        preview = mt.format_send_preview(
            targets,
            self._selected_text,
            self._message_reach,
            tag_idx,
            connected=self._connected,
        )
        can_send = bool(self._connected and targets and self._selected_text)
        try:
            self._lbl_preview.configure(
                text=preview,
                fg=pal["FG_TEXT"] if (targets and self._selected_text) else pal["FG_DIM"],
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
                self._lbl_status.configure(text=self._last_status_text, fg=self._last_status_color)
            elif self._waiting:
                msg = f"Waiting ({self._queued_count} queued)..." if self._queued_count >= 1 else "Waiting..."
                self._lbl_status.configure(text=msg, fg=pal["FG_ORANGE"])
            elif self._last_status_text:
                self._lbl_status.configure(text=self._last_status_text, fg=self._last_status_color)
            elif not self._connected:
                self._lbl_status.configure(text="Connects when your fleet starts", fg=pal["FG_DIM"])
            else:
                self._lbl_status.configure(text="", fg=pal["FG_DIM"])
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

    # -- interactions (ONLY _on_send_click sends!) --------------------------

    def _select_quick_text(self, text: str) -> None:
        self._set_entry_text(text)
        self._update_quick_highlights()
        self._refresh_action_row()

    def _fill_saved_message(self, entry: dict[str, Any]) -> None:
        targets = _targets_from_legacy_or_new(
            entry.get("targets"), entry.get("groups"), entry.get("hulls")
        )
        self._selector.set_targets(targets)
        self._set_entry_text(entry.get("text"))
        self._refresh_action_row()

    def _on_type_click(self) -> None:
        if self._on_open_type_popup_cb is None:
            return
        targets = mt.targets_to_dicts(self._selector.get_targets())
        self._on_open_type_popup_cb([], [], self._selected_text, targets=targets)

    def _toggle_pin(self) -> None:
        self._pinned = not self._pinned
        self._apply_pin_visual()

    def _on_edit_click(self) -> None:
        if self._on_open_editor_cb is not None:
            self._on_open_editor_cb()

    def _on_send_click(self) -> None:
        if not self._connected:
            return
        # Leftover text in search box blocks sending so FC never drops an intended target.
        if not self._compact and self._selector.has_leftover_search_text():
            self.set_last_status(
                "Pick one from the list or clear it",
                self._pal["FG_RED"],
                is_error=True,
            )
            return
        targets = self._selector.get_targets()
        text = hub_protocol.sanitize_fc_message_text(self._selected_text)
        if not targets or not text:
            return
        desc = f'{mt.format_targets_summary(targets)} "{text}"'
        self.begin_send()
        targets_dicts = mt.targets_to_dicts(targets)
        self._pending_sent_call = {
            "text": text,
            "targets": targets_dicts,
            "groups": [],
            "hulls": [],
        }
        accepted = True
        if self._on_send_cb is not None:
            res = self._on_send_cb(text, [], [], desc=desc, targets=targets_dicts)
            if res is False:
                accepted = False
        if accepted:
            self.clear_after_send()


class CallsEditorDialog:
    """Non-grabbing editor for saved messages (up to 8), text-only messages, and hotkeys."""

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
        get_doctrine_context: Callable[[], tuple[str, dict[int, set[str]]]] | None = None,
        get_reach: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._on_save = on_save
        self._on_close_cb = on_close
        self._get_doc_ctx = get_doctrine_context
        self._get_reach = get_reach
        self._saved_calls: list[dict[str, Any]] = [
            dict(c) for c in fast_calls.sanitize_saved_calls(saved_calls)
        ]
        self._capturing_target: str | None = None

        parent_iconic = False
        try:
            parent_iconic = str(parent.state() or "").lower() == "iconic"
        except Exception:
            parent_iconic = False

        win = tk.Toplevel(parent)
        self.win = win
        win.title("Edit saved messages")
        win.geometry("680x610")
        win.minsize(560, 500)
        win.configure(bg=BG_DARK)
        if not parent_iconic:
            try:
                win.transient(parent)
            except tk.TclError:
                pass
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", self._on_escape)

        sc_box = tk.LabelFrame(
            win, text="Saved messages for recipients (a click fills them in, you press Send)",
            font=_FONT_BOLD, fg=FG_ACCENT, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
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

        # Shared fixed-button + search target selector
        self._selector = _TargetSelector(
            sc_box,
            palette=dict(_DEFAULT_PALETTE),
            compact=False,
            show_search=True,
            get_doctrine_context=self._get_doc_ctx,
        )
        self._selector.pack(fill=tk.X, padx=6, pady=(4, 2))
        if callable(self._get_reach):
            try:
                self._selector.update_reach(self._get_reach())
            except Exception:
                pass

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

        tk.Label(form, text="Hotkey:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL).grid(row=1, column=0, sticky="w")
        self._sc_hk_var = tk.StringVar()
        hk_cell = tk.Frame(form, bg=BG_PANEL)
        hk_cell.grid(row=1, column=1, columnspan=3, sticky="ew", padx=4, pady=2)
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

        qt_box = tk.LabelFrame(
            win, text=f"Text only (one per line, max {fast_calls.MAX_QUICK_TEXTS})",
            font=_FONT_BOLD, fg=FG_ACCENT, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
        )
        qt_box.pack(fill=tk.X, padx=10, pady=4)
        self._qt_text = tk.Text(
            qt_box, font=_FONT_ENTRY, bg=BG_ENTRY, fg=FG_WHITE,
            insertbackground=FG_WHITE, height=4, relief=tk.RIDGE, bd=1,
        )
        self._qt_text.pack(fill=tk.X, padx=6, pady=6)
        self._qt_text.insert("1.0", "\n".join(fast_calls.sanitize_quick_texts(quick_texts)))

        hk_box = tk.LabelFrame(
            win, text="Global quick-message input hotkey (empty = disabled)",
            font=_FONT_BOLD, fg=FG_ACCENT, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
        )
        hk_box.pack(fill=tk.X, padx=10, pady=4)
        hk_row = tk.Frame(hk_box, bg=BG_PANEL)
        hk_row.pack(fill=tk.X, padx=6, pady=5)
        self._global_hk_var = tk.StringVar(value=fast_calls.sanitize_calls_hotkey(calls_hotkey))
        tk.Entry(
            hk_row, textvariable=self._global_hk_var, font=_FONT_ENTRY,
            bg=BG_ENTRY, fg=FG_WHITE, state="readonly",
            readonlybackground=BG_ENTRY, width=22,
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(hk_row, text="Capture...", style="Dark.TButton",
                   command=lambda: self._start_capture("global")).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(hk_row, text="Clear", style="Dark.TButton",
                   command=lambda: self._global_hk_var.set("")).pack(side=tk.LEFT)

        self._status_lbl = tk.Label(
            win, text="Pick buttons or search recipients above, enter text, then Add or Update.",
            font=_FONT, fg=FG_DIM, bg=BG_DARK, anchor="w",
        )
        self._status_lbl.pack(fill=tk.X, padx=10, pady=(2, 2))

        btns = tk.Frame(win, bg=BG_DARK)
        btns.pack(fill=tk.X, padx=10, pady=(2, 8))
        ttk.Button(btns, text="Save", style="Dark.TButton", command=self._save_all).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btns, text="Cancel", style="Dark.TButton", command=self.close).pack(side=tk.LEFT)

        self._refresh_saved_list()
        win.bind("<KeyPress>", self._on_capture_key)
        if not parent_iconic:
            ui_helpers.center_over(win, parent)

    def exists(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def bring_to_front(self) -> None:
        if self.exists():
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

    def _on_escape(self, _e: Any = None) -> str | None:
        if self._capturing_target is not None:
            self._capturing_target = None
            self._status_lbl.configure(text="Hotkey capture cancelled.", fg=FG_DIM)
            return "break"
        self.close()
        return "break"

    def _start_capture(self, target: str) -> None:
        self._capturing_target = target
        self._status_lbl.configure(text="Press a key combination (Escape to cancel)...", fg=FG_YELLOW)

    def _on_capture_key(self, event: Any) -> str | None:
        if self._capturing_target is None or event.keysym == "Escape":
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
            tgts = _targets_from_legacy_or_new(
                entry.get("targets"), entry.get("groups"), entry.get("hulls")
            )
            summary = mt.format_targets_summary(tgts)
            self._sc_listbox.insert(tk.END, f"{entry['label']} ({summary}){hk}")
        if select_idx is not None and 0 <= select_idx < len(self._saved_calls):
            self._sc_listbox.selection_set(select_idx)
        self._sync_update_btn_state()

    def _sync_update_btn_state(self) -> None:
        has_sel = self._selected_idx() is not None
        try:
            self._btn_update_saved.configure(state=(tk.NORMAL if has_sel else tk.DISABLED))
        except tk.TclError:
            pass

    def _selected_idx(self) -> int | None:
        sel = self._sc_listbox.curselection()
        return int(sel[0]) if sel else None

    def _on_select_saved(self, _e: Any = None) -> None:
        self._sync_update_btn_state()
        idx = self._selected_idx()
        if idx is None or idx >= len(self._saved_calls):
            return
        entry = self._saved_calls[idx]
        self._sc_label_var.set(entry.get("label", ""))
        self._sc_text_var.set(entry.get("text", ""))
        self._sc_hk_var.set(entry.get("hotkey", ""))
        tgts = _targets_from_legacy_or_new(
            entry.get("targets"), entry.get("groups"), entry.get("hulls")
        )
        self._selector.set_targets(tgts)

    def _build_validated_entry(self) -> dict[str, Any] | None:
        if self._selector.has_leftover_search_text():
            self._status_lbl.configure(text="Pick one from the list or clear it", fg=FG_RED)
            return None
        targets = self._selector.get_targets()
        text = self._sc_text_var.get().strip()
        label = self._sc_label_var.get().strip()
        hotkey = self._sc_hk_var.get().strip()
        sanitized = fast_calls.sanitize_saved_calls([{
            "label": label,
            "text": text,
            "targets": mt.targets_to_dicts(targets),
            "groups": [],
            "hulls": [],
            "hotkey": hotkey,
        }])
        if not sanitized:
            self._status_lbl.configure(
                text="Enter message text and select at least one recipient.", fg=FG_RED
            )
            return None
        return sanitized[0]

    def _add_saved(self) -> None:
        entry = self._build_validated_entry()
        if entry is None:
            return
        if len(self._saved_calls) >= fast_calls.MAX_SAVED_CALLS:
            self._status_lbl.configure(
                text=f"Maximum {fast_calls.MAX_SAVED_CALLS} saved messages reached.", fg=FG_ORANGE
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
        if 0 <= nxt < len(self._saved_calls):
            self._saved_calls[idx], self._saved_calls[nxt] = (
                self._saved_calls[nxt], self._saved_calls[idx]
            )
            self._refresh_saved_list(nxt)

    def _find_internal_hotkey_conflict(
        self, global_hk: str, saved_calls: list[dict[str, Any]]
    ) -> str:
        seen: dict[tuple[int, int], str] = {}
        if global_hk:
            try:
                spec = hotkey_service.parse_hotkey(global_hk)
                seen[spec] = "quick-message hotkey"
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
            seen[spec] = str(entry.get("label") or entry.get("text") or "saved message")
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
    """Compact keyboard-only quick-message popup opened by global hotkey."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        get_reach: Callable[[], dict[str, Any]],
        on_send: Callable[..., Any],
        prefill_call: dict[str, Any] | None = None,
        on_close: Callable[[], None] | None = None,
        on_focus_failed: Callable[[str], None] | None = None,
        get_doctrine_context: Callable[[], tuple[str, dict[int, set[str]]]] | None = None,
        get_foreground_hwnd: Callable[[], int] = _get_foreground_hwnd,
        set_foreground_hwnd: Callable[[int], bool] = _set_foreground_hwnd,
        fg_hwnd_fn: Callable[[], int] | None = None,
        root_hwnd_fn: Callable[[int], int] = _get_root_hwnd,
        popup_hwnd_fn: Callable[[tk.Misc], int] = _get_popup_hwnd,
        activate_fn: Callable[[int], Any] | None = None,
        focus_check_ms: int = 300,
        auto_close_ms: int = 3500,
        connected: bool = True,
    ) -> None:
        self._get_reach = get_reach
        self._on_send = on_send
        self._on_close_cb = on_close
        self._on_focus_failed = on_focus_failed
        self._get_doc_ctx = get_doctrine_context
        self._fg_hwnd_fn = fg_hwnd_fn if fg_hwnd_fn is not None else get_foreground_hwnd
        self._root_hwnd_fn = root_hwnd_fn
        self._set_fg = set_foreground_hwnd
        self._activate_fn = activate_fn if activate_fn is not None else window_activator.activate
        self._focus_check_ms = max(1, int(focus_check_ms))
        self._auto_close_ms = max(1, int(auto_close_ms))
        self._focus_check_after: str | None = None
        self._auto_close_after: str | None = None
        self._connected: bool = bool(connected)
        self._prev_hwnd: int = int(self._fg_hwnd_fn() or 0)
        self._popup_hwnd: int = 0
        self._closed = False
        self._prefill_call: dict[str, Any] | None = dict(prefill_call) if isinstance(prefill_call, dict) else None
        self._prefill_targets: list[tuple[str, str]] = []
        self._prefill_text: str = ""
        self._prefill_initial: str = ""
        self._prefill_prefix: str = ""
        self._suggest_items: list[dict[str, Any]] = []
        self._suggest_win: tk.Toplevel | None = None
        self._suggest_lb: tk.Listbox | None = None

        win = tk.Toplevel(parent)
        self.win = win
        win.title("Quick message")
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
            self._prefill_targets = _targets_from_legacy_or_new(
                self._prefill_call.get("targets"),
                self._prefill_call.get("groups"),
                self._prefill_call.get("hulls"),
            )
            self._prefill_text = hub_protocol.sanitize_fc_message_text(
                self._prefill_call.get("text")
            )
            summary = mt.format_targets_summary(self._prefill_targets)
            if self._prefill_targets:
                self._prefill_prefix = f"{summary}: "
            if self._prefill_text:
                self._prefill_initial = f"{summary}: {self._prefill_text}".strip()
            else:
                self._prefill_initial = self._prefill_prefix
            self._var.set(self._prefill_initial)

        self._entry = tk.Entry(
            frame, textvariable=self._var, font=("Consolas", 11),
            bg=BG_ENTRY, fg=FG_WHITE, insertbackground=FG_WHITE,
            relief=tk.RIDGE, bd=1, width=48,
        )
        self._entry.pack(fill=tk.X, padx=8, pady=(8, 4))
        self._entry.bind("<Return>", self._on_return)
        self._entry.bind("<Tab>", self._on_tab)
        self._entry.bind("<Down>", self._on_down)
        self._entry.bind("<Up>", self._on_up)
        self._entry.bind("<Escape>", self._on_escape)
        self._entry.bind("<KeyRelease>", self._on_key_release)

        self._preview_lbl = tk.Label(
            frame, text="Ships, then message. Example: logi align out  or  logi, dps: align out",
            font=_FONT_BOLD, fg=FG_DIM, bg=BG_PANEL, anchor="w", justify="left", wraplength=440,
        )
        self._preview_lbl.pack(fill=tk.X, padx=8, pady=(0, 8))

        self._update_preview()
        if not self._connected:
            try:
                self._entry.configure(state=tk.DISABLED)
            except tk.TclError:
                pass
        ui_helpers.center_over(win, parent)
        try:
            win.deiconify()
            win.lift()
            self._popup_hwnd = int(popup_hwnd_fn(win) or 0)
            if self._connected:
                if self._popup_hwnd:
                    try:
                        self._activate_fn(self._popup_hwnd)
                    except Exception:
                        pass
                self._entry.focus_set()
                self._entry.icursor(tk.END)
                self._focus_check_after = win.after(self._focus_check_ms, self._verify_focus)
            else:
                win.bind("<Return>", self._on_return)
                win.bind("<Escape>", self._on_escape)
                self._auto_close_after = win.after(self._auto_close_ms, self._auto_close)
        except tk.TclError:
            pass

    def _doc_ctx(self) -> tuple[str, dict[int, set[str]]]:
        fn = self._get_doc_ctx
        if callable(fn):
            try:
                res = fn()
                if isinstance(res, tuple) and len(res) == 2:
                    return (str(res[0] or ""), dict(res[1] or {}))
            except Exception:
                pass
        return ("", {})

    def _popup_has_focus(self) -> bool:
        try:
            fg = int(self._fg_hwnd_fn() or 0)
        except Exception:
            fg = 0
        fg_root = self._root_hwnd_fn(fg) if fg else 0
        pop_root = self._root_hwnd_fn(self._popup_hwnd) if self._popup_hwnd else 0
        return bool(self._popup_hwnd and fg and fg_root == pop_root)

    def _auto_close(self) -> None:
        self._auto_close_after = None
        if self._closed or not self.exists():
            return
        self._close_internal(restore_fg=self._popup_has_focus())

    def _verify_focus(self) -> None:
        self._focus_check_after = None
        if self._closed or not self.exists():
            return
        if not self._popup_has_focus():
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

    def _close_suggestions(self) -> None:
        if self._suggest_win is not None:
            try:
                self._suggest_win.destroy()
            except tk.TclError:
                pass
            self._suggest_win = None
            self._suggest_lb = None
        self._suggest_items = []

    def _refresh_suggestions(self) -> None:
        raw = self._var.get()
        if ":" in raw:
            self._close_suggestions()
            return
        _prefix, active_tok = mt.split_quick_recipient_prefix(raw)
        # Once user adds space after a full token (typing message body), stop popping list.
        if not active_tok or (" " in active_tok and len(active_tok.split()) > 2):
            self._close_suggestions()
            return
        reach = self._get_reach() if callable(self._get_reach) else {}
        dname, tag_idx = self._doc_ctx()
        hits = mt.search_targets(active_tok, reach, dname, tag_idx, max_results=10)
        if not hits:
            self._close_suggestions()
            return
        self._suggest_items = hits
        if self._suggest_win is None or not self._suggest_win.winfo_exists():
            sw = tk.Toplevel(self.win)
            sw.wm_overrideredirect(True)
            try:
                sw.attributes("-topmost", True)
            except tk.TclError:
                pass
            lb = tk.Listbox(
                sw, font=("Consolas", 9), bg=BG_ENTRY, fg=FG_TEXT,
                selectbackground=BG_SELECT, selectforeground=FG_WHITE,
                borderwidth=1, relief=tk.RIDGE, activestyle="none",
            )
            lb.pack(fill=tk.BOTH, expand=True)
            lb.bind("<ButtonRelease-1>", lambda _e: self._accept_suggestion())
            self._suggest_win = sw
            self._suggest_lb = lb
        lb = self._suggest_lb
        if lb is None:
            return
        lb.delete(0, tk.END)
        for h in hits:
            lb.insert(tk.END, h["display_label"])
        lb.selection_set(0)
        try:
            self.win.update_idletasks()
            x = self._entry.winfo_rootx()
            y = self._entry.winfo_rooty() + self._entry.winfo_height()
            w = max(self._entry.winfo_width(), 420)
            h_px = min(len(hits), 10) * 18 + 4
            self._suggest_win.geometry(f"{w}x{h_px}+{int(x)}+{int(y)}")
            self._suggest_win.deiconify()
        except tk.TclError:
            pass

    def _accept_suggestion(self) -> bool:
        lb = self._suggest_lb
        if lb is None or not self._suggest_items:
            return False
        sel = lb.curselection()
        if not sel:
            return False
        idx = int(sel[0])
        if idx >= len(self._suggest_items):
            return False
        picked = self._suggest_items[idx]
        prefix, _tok = mt.split_quick_recipient_prefix(self._var.get())
        chosen = mt.target_display_label(picked["kind"], picked["name"])
        new_text = f"{prefix}{chosen}: "
        self._var.set(new_text)
        try:
            self._entry.icursor(tk.END)
            self._entry.focus_set()
        except tk.TclError:
            pass
        self._close_suggestions()
        self._update_preview()
        return True

    def _on_down(self, _e: Any = None) -> str | None:
        if self._suggest_lb is not None and self._suggest_items:
            sel = self._suggest_lb.curselection()
            idx = (int(sel[0]) + 1) if sel else 0
            idx = min(idx, len(self._suggest_items) - 1)
            self._suggest_lb.selection_clear(0, tk.END)
            self._suggest_lb.selection_set(idx)
            self._suggest_lb.see(idx)
            return "break"
        return None

    def _on_up(self, _e: Any = None) -> str | None:
        if self._suggest_lb is not None and self._suggest_items:
            sel = self._suggest_lb.curselection()
            idx = (int(sel[0]) - 1) if sel else 0
            idx = max(0, idx)
            self._suggest_lb.selection_clear(0, tk.END)
            self._suggest_lb.selection_set(idx)
            self._suggest_lb.see(idx)
            return "break"
        return None

    def _on_tab(self, _e: Any = None) -> str:
        if self._accept_suggestion():
            return "break"
        return "break"

    def _on_key_release(self, event: Any = None) -> None:
        if event is not None and getattr(event, "keysym", "") in ("Return", "Escape", "Tab", "Up", "Down"):
            return
        self._update_preview()
        self._refresh_suggestions()

    def _resolve_current(self) -> dict[str, Any]:
        reach = self._get_reach() if callable(self._get_reach) else {}
        dname, tag_idx = self._doc_ctx()
        if (
            self._prefill_targets
            and self._prefill_text
            and self._var.get() == self._prefill_initial
        ):
            summary = mt.format_targets_summary(self._prefill_targets)
            return {
                "status": "ok",
                "targets": mt.targets_to_dicts(self._prefill_targets),
                "groups": [],
                "hulls": [],
                "text": self._prefill_text,
                "matches": [summary],
                "label": summary,
            }
        if (
            self._prefill_targets
            and self._prefill_prefix
            and self._var.get().startswith(self._prefill_prefix)
        ):
            summary = mt.format_targets_summary(self._prefill_targets)
            msg = hub_protocol.sanitize_fc_message_text(
                self._var.get()[len(self._prefill_prefix):]
            )
            if not msg:
                return {
                    "status": "no_text",
                    "targets": mt.targets_to_dicts(self._prefill_targets),
                    "groups": [],
                    "hulls": [],
                    "text": "",
                    "matches": [summary],
                    "label": summary,
                }
            return {
                "status": "ok",
                "targets": mt.targets_to_dicts(self._prefill_targets),
                "groups": [],
                "hulls": [],
                "text": msg,
                "matches": [summary],
                "label": summary,
            }
        return mt.parse_quick_message_input(self._var.get(), reach, dname, tag_idx)

    def _update_preview(self) -> dict[str, Any]:
        if not self._connected:
            self._preview_lbl.configure(
                text="Connects when your fleet starts", fg=FG_ORANGE
            )
            return {
                "status": "disconnected",
                "targets": [],
                "groups": [],
                "hulls": [],
                "text": "",
                "matches": [],
                "label": "",
            }
        reach = self._get_reach() if callable(self._get_reach) else {}
        _dname, tag_idx = self._doc_ctx()
        parsed = self._resolve_current()
        st = parsed["status"]
        if st == "ok":
            txt = mt.format_send_preview(parsed["targets"], parsed["text"], reach, tag_idx)
            self._preview_lbl.configure(text=txt, fg=FG_GREEN)
        elif st == "ambiguous":
            self._preview_lbl.configure(
                text="Ambiguous: " + ", ".join(parsed["matches"]), fg=FG_ORANGE
            )
        elif st == "no_match":
            self._preview_lbl.configure(text="No matching recipient found.", fg=FG_RED)
        elif st == "no_text":
            self._preview_lbl.configure(
                text=f"To {parsed['label']}: enter message text", fg=FG_YELLOW
            )
        else:
            self._preview_lbl.configure(
                text="Type: <recipients> <message>  or  logi, dps: align out", fg=FG_DIM
            )
        return parsed

    def _on_return(self, _e: Any = None) -> str:
        if not self._connected:
            self.cancel()
            return "break"
        # While the suggestion dropdown is open, Enter accepts the highlighted item (like Tab).
        if self._suggest_win is not None and self._suggest_lb is not None and self._suggest_items:
            if self._accept_suggestion():
                return "break"
        parsed = self._update_preview()
        if parsed["status"] != "ok":
            return "break"
        text = parsed["text"]
        targets = list(parsed["targets"])
        self._close_and_restore()
        if self._on_send is not None:
            self._on_send(text, [], [], targets=targets)
        return "break"

    def _on_escape(self, _e: Any = None) -> str:
        if self._suggest_win is not None:
            self._close_suggestions()
            return "break"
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
        self._close_suggestions()
        aid = self._focus_check_after
        self._focus_check_after = None
        if aid is not None:
            try:
                self.win.after_cancel(aid)
            except tk.TclError:
                pass
        caid = self._auto_close_after
        self._auto_close_after = None
        if caid is not None:
            try:
                self.win.after_cancel(caid)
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
