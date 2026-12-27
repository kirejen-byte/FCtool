"""Foldable Waiting panel rendered under Role Tracker presets in FCTool."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any, Callable

from ui_theme import (
    BG_DARK,
    BG_PANEL,
    BORDER_COLOR,
    FG_ACCENT,
    FG_DIM,
    FG_GREEN,
    FG_ORANGE,
    FG_TEXT,
    FG_YELLOW,
)

# Cap rendered waiting rows so huge fleets (e.g. 192 waiting) never freeze Tk (AE15).
_MAX_VISIBLE_WAITING_ROWS = 50


class RoleWaitingPanel(tk.Frame):
    """Foldable 'Waiting (N)' panel grouped by role key."""

    def __init__(
        self,
        parent: tk.Widget,
        *,
        on_place: Callable[[str, str], None] | None = None,
        on_move_up: Callable[[str, str], None] | None = None,
        on_remove: Callable[[str, str], None] | None = None,
        on_clear: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("bg", BG_PANEL)
        kwargs.setdefault("bd", 1)
        kwargs.setdefault("relief", tk.RIDGE)
        kwargs.setdefault("highlightbackground", BORDER_COLOR)
        kwargs.setdefault("highlightthickness", 1)
        super().__init__(parent, **kwargs)

        self._on_place = on_place
        self._on_move_up = on_move_up
        self._on_remove = on_remove
        self._on_clear = on_clear
        self._expanded = False
        self._read_only = False
        self._last_render_key: Any = None
        self._total_count = 0

        header = tk.Frame(self, bg=BG_PANEL)
        header.pack(fill=tk.X, padx=6, pady=2)

        self._arrow_lbl = tk.Label(
            header, text="\u25B6", font=("Consolas", 9),
            fg=FG_ACCENT, bg=BG_PANEL, cursor="hand2",
        )
        self._arrow_lbl.pack(side=tk.LEFT, padx=(0, 4))
        self._title_lbl = tk.Label(
            header, text="Waiting (0)", font=("Consolas", 9, "bold"),
            fg=FG_DIM, bg=BG_PANEL, cursor="hand2",
        )
        self._title_lbl.pack(side=tk.LEFT)

        self._ro_lbl = tk.Label(
            header, text="", font=("Consolas", 8),
            fg=FG_YELLOW, bg=BG_PANEL,
        )
        self._ro_lbl.pack(side=tk.LEFT, padx=(8, 0))

        self._clear_btn = ttk.Button(
            header, text="Clear waiting", style="Dark.TButton",
            command=self._handle_clear,
        )
        self._clear_btn.pack(side=tk.RIGHT)

        self._arrow_lbl.bind("<Button-1>", self._toggle)
        self._title_lbl.bind("<Button-1>", self._toggle)

        self._body = tk.Frame(self, bg=BG_DARK)
        # Collapsed by default until toggled or expanded explicitly.

    @property
    def expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        want = bool(expanded)
        if want == self._expanded:
            return
        self._expanded = want
        if want:
            self._arrow_lbl.config(text="\u25BC")
            self._body.pack(fill=tk.X, padx=6, pady=(0, 4))
        else:
            self._arrow_lbl.config(text="\u25B6")
            self._body.pack_forget()

    def _toggle(self, _event: Any = None) -> None:
        self.set_expanded(not self._expanded)

    def _handle_clear(self) -> None:
        if self._read_only or self._on_clear is None:
            return
        self._on_clear()

    def _handle_place(self, role_key: str, pilot: str) -> None:
        if self._read_only or self._on_place is None:
            return
        self._on_place(role_key, pilot)

    def _handle_move_up(self, role_key: str, pilot: str) -> None:
        if self._read_only or self._on_move_up is None:
            return
        self._on_move_up(role_key, pilot)

    def _handle_remove(self, role_key: str, pilot: str) -> None:
        if self._read_only or self._on_remove is None:
            return
        self._on_remove(role_key, pilot)

    def update_groups(
        self,
        groups: list[tuple[str, str, list[dict[str, Any]]]],
        *,
        read_only: bool = False,
        header_note: str | None = None,
        controls_disabled: bool = False,
    ) -> None:
        """Render ``[(role_key, display_title, rows), ...]`` cleanly.

        Only rebuilds row widgets when rendered data changes.
        """
        ro = bool(read_only)
        ctrl_off = bool(ro or controls_disabled)
        total = sum(len(rows) for _, _, rows in groups)
        self._total_count = total
        self._read_only = ro
        if header_note is None:
            note_txt = "(read-only co-FC)" if ro else ""
        else:
            note_txt = str(header_note)

        self._title_lbl.config(
            text=f"Waiting ({total})",
            fg=FG_ACCENT if total > 0 else FG_DIM,
        )
        self._ro_lbl.config(text=note_txt)
        self._clear_btn.config(
            state=(tk.DISABLED if (ctrl_off or total == 0) else tk.NORMAL)
        )

        # Structural cache key so 1 Hz ticks don't churn buttons under the cursor.
        # Only key the rows actually rendered (plus total count) so off-screen churn
        # beyond _MAX_VISIBLE_WAITING_ROWS does not rebuild widgets (AE15).
        visible_key_groups = []
        rem_for_key = _MAX_VISIBLE_WAITING_ROWS
        for rk, title, rows in groups:
            if not rows or rem_for_key <= 0:
                continue
            sliced = rows[:rem_for_key]
            rem_for_key -= len(sliced)
            visible_key_groups.append(
                (
                    rk,
                    title,
                    tuple(
                        (
                            int(r.get("pos", 0)),
                            str(r.get("pilot", "")),
                            str(r.get("ship", "")),
                            str(r.get("source", "")),
                            bool(r.get("left_fleet", False)),
                            bool(r.get("wrong_ship", False)),
                            str(r.get("placed_as", "")),
                        )
                        for r in sliced
                    ),
                )
            )
        render_key = (ro, note_txt, total, tuple(visible_key_groups))
        if render_key == self._last_render_key:
            # C9(b): Update button states in place without rebuilding rows.
            for btn, min_pos in getattr(self, "_action_btns", ()):
                try:
                    st = tk.DISABLED if (ctrl_off or min_pos) else tk.NORMAL
                    btn.config(state=st)
                except tk.TclError:
                    pass
            return
        self._last_render_key = render_key
        self._action_btns: list[tuple[ttk.Button, bool]] = []

        for child in list(self._body.winfo_children()):
            child.destroy()

        non_empty = [(rk, title, rows) for rk, title, rows in groups if rows]
        if not non_empty:
            tk.Label(
                self._body, text="No pilots waiting.",
                font=("Consolas", 8), fg=FG_DIM, bg=BG_DARK, anchor=tk.W,
            ).pack(fill=tk.X, padx=4, pady=3)
            return

        shown = 0
        for rk, title, rows in non_empty:
            remaining = _MAX_VISIBLE_WAITING_ROWS - shown
            if remaining <= 0:
                break
            grp = tk.Frame(self._body, bg=BG_DARK)
            grp.pack(fill=tk.X, pady=(2, 1))
            tk.Label(
                grp,
                text=f"{title} ({len(rows)})",
                font=("Consolas", 8, "bold"),
                fg=FG_ACCENT,
                bg=BG_DARK,
                anchor=tk.W,
            ).pack(fill=tk.X, padx=2)

            for row in rows[:remaining]:
                shown += 1
                pilot = str(row.get("pilot") or "")
                pos = int(row.get("pos") or 0)
                ship = str(row.get("ship") or "")
                source = str(row.get("source") or "chat")
                left_fleet = bool(row.get("left_fleet", False))
                wrong_ship = bool(row.get("wrong_ship", False))
                placed_as = str(row.get("placed_as") or "")

                rf = tk.Frame(grp, bg=BG_PANEL)
                rf.pack(fill=tk.X, padx=4, pady=1)

                name_fg = FG_DIM if left_fleet else FG_GREEN
                ship_fg = FG_DIM if left_fleet else (FG_ORANGE if wrong_ship else FG_TEXT)
                src_fg = FG_DIM

                tk.Label(
                    rf, text=f"{pos}.", font=("Consolas", 8),
                    fg=FG_DIM, bg=BG_PANEL, width=3, anchor=tk.E,
                ).pack(side=tk.LEFT, padx=(2, 2))
                tk.Label(
                    rf, text=pilot, font=("Consolas", 8, "bold"),
                    fg=name_fg, bg=BG_PANEL, width=20, anchor=tk.W,
                ).pack(side=tk.LEFT, padx=(0, 4))
                if ship:
                    ship_txt = f"{ship} !" if (wrong_ship and not left_fleet) else ship
                    tk.Label(
                        rf, text=ship_txt, font=("Consolas", 8),
                        fg=ship_fg, bg=BG_PANEL, width=18, anchor=tk.W,
                    ).pack(side=tk.LEFT, padx=(0, 4))
                tk.Label(
                    rf, text=source, font=("Consolas", 8),
                    fg=src_fg, bg=BG_PANEL, width=10, anchor=tk.W,
                ).pack(side=tk.LEFT, padx=(0, 4))
                if placed_as:
                    tk.Label(
                        rf, text=f"placed as {placed_as}",
                        font=("Consolas", 8), fg=FG_YELLOW, bg=BG_PANEL,
                        anchor=tk.W,
                    ).pack(side=tk.LEFT, padx=(0, 4))
                if left_fleet:
                    tk.Label(
                        rf, text="(left fleet)",
                        font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL,
                        anchor=tk.W,
                    ).pack(side=tk.LEFT, padx=(0, 4))

                if not ro:
                    b_rm = ttk.Button(
                        rf, text="\u00D7", style="Red.TButton", width=2,
                        state=(tk.DISABLED if ctrl_off else tk.NORMAL),
                        command=lambda _rk=rk, _p=pilot: self._handle_remove(_rk, _p),
                    )
                    b_rm.pack(side=tk.RIGHT, padx=1)
                    b_up = ttk.Button(
                        rf, text="\u2191", style="Dark.TButton", width=2,
                        state=(tk.DISABLED if (ctrl_off or pos <= 1) else tk.NORMAL),
                        command=lambda _rk=rk, _p=pilot: self._handle_move_up(_rk, _p),
                    )
                    b_up.pack(side=tk.RIGHT, padx=1)
                    b_pl = ttk.Button(
                        rf, text="+", style="Dark.TButton", width=2,
                        state=(tk.DISABLED if ctrl_off else tk.NORMAL),
                        command=lambda _rk=rk, _p=pilot: self._handle_place(_rk, _p),
                    )
                    b_pl.pack(side=tk.RIGHT, padx=1)
                    self._action_btns.append((b_rm, False))
                    self._action_btns.append((b_up, pos <= 1))
                    self._action_btns.append((b_pl, False))

        if total > shown:
            tk.Label(
                self._body,
                text=f"... and {total - shown} more waiting",
                font=("Consolas", 8), fg=FG_DIM, bg=BG_DARK, anchor=tk.W,
            ).pack(fill=tk.X, padx=6, pady=(2, 2))
