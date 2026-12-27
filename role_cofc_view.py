"""Co-FC role slots view rendered inside the Role Tracker when not role owner.

FCTool-only module: never imported by pilot_gui.py or PILOT_FILES.
Non-modal only, never runs network I/O on the Tk thread, and never
writes into the host GUI's ``_role_slots``.
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any, Callable

import ui_helpers

from ui_theme import (
    BG_DARK,
    BG_PANEL,
    BORDER_COLOR,
    FG_ACCENT,
    FG_DIM,
    FG_GREEN,
    FG_TEXT,
    FG_YELLOW,
)


def _norm_cap_text(raw: str) -> tuple[bool, int | None, bool]:
    """Parse optional cap entry text -> ``(ok, cap, clear_cap)``."""
    txt = str(raw or "").strip()
    if not txt:
        return True, None, True
    try:
        val = int(txt)
    except ValueError:
        return False, None, False
    if val < 1 or val > 500:
        return False, None, False
    return True, val, False


class _RoleSlotPrompt(tk.Toplevel):
    """Non-modal Add/Edit role slot dialog (max 48-char title, delta edit)."""

    def __init__(
        self,
        parent: tk.Widget,
        *,
        heading: str,
        initial_title: str = "",
        initial_letter: str = "",
        initial_cap: int | None = None,
        is_edit: bool = False,
        get_block_reason: Callable[[], str] | None = None,
        on_submit: Callable[[str | None, str | None, int | None, bool], None],
    ) -> None:
        super().__init__(parent)
        self.title(heading)
        self.configure(bg=BG_PANEL)
        self.resizable(False, False)
        self._initial_title = str(initial_title or "").strip()[:48]
        self._initial_letter = str(initial_letter or "").strip()[:8]
        self._initial_cap = int(initial_cap) if initial_cap else None
        self._is_edit = bool(is_edit)
        self._get_block_reason = get_block_reason
        self._on_submit = on_submit
        try:
            self.transient(parent.winfo_toplevel())
        except tk.TclError:
            pass

        body = tk.Frame(self, bg=BG_PANEL, padx=12, pady=10)
        body.pack(fill=tk.BOTH, expand=True)

        tk.Label(body, text="Title:", bg=BG_PANEL, fg=FG_TEXT, font=("Consolas", 9)).grid(
            row=0, column=0, sticky=tk.W, pady=2
        )
        self.title_var = tk.StringVar(value=str(initial_title or ""))
        self.title_entry = tk.Entry(
            body, textvariable=self.title_var, width=28,
            bg=BG_DARK, fg=FG_TEXT, insertbackground=FG_TEXT,
            font=("Consolas", 9),
        )
        self.title_entry.grid(row=0, column=1, sticky=tk.W, padx=(6, 0), pady=2)

        tk.Label(body, text="Letter:", bg=BG_PANEL, fg=FG_TEXT, font=("Consolas", 9)).grid(
            row=1, column=0, sticky=tk.W, pady=2
        )
        self.letter_var = tk.StringVar(value=str(initial_letter or ""))
        self.letter_entry = tk.Entry(
            body, textvariable=self.letter_var, width=10,
            bg=BG_DARK, fg=FG_TEXT, insertbackground=FG_TEXT,
            font=("Consolas", 9),
        )
        self.letter_entry.grid(row=1, column=1, sticky=tk.W, padx=(6, 0), pady=2)

        tk.Label(body, text="Cap (optional):", bg=BG_PANEL, fg=FG_TEXT, font=("Consolas", 9)).grid(
            row=2, column=0, sticky=tk.W, pady=2
        )
        self.cap_var = tk.StringVar(value="" if not initial_cap else str(int(initial_cap)))
        self.cap_entry = tk.Entry(
            body, textvariable=self.cap_var, width=10,
            bg=BG_DARK, fg=FG_TEXT, insertbackground=FG_TEXT,
            font=("Consolas", 9),
        )
        self.cap_entry.grid(row=2, column=1, sticky=tk.W, padx=(6, 0), pady=2)

        self.err_lbl = tk.Label(body, text="", bg=BG_PANEL, fg=FG_YELLOW, font=("Consolas", 8))
        self.err_lbl.grid(row=3, column=0, columnspan=2, sticky=tk.W, pady=(4, 2))

        btns = tk.Frame(body, bg=BG_PANEL)
        btns.grid(row=4, column=0, columnspan=2, sticky=tk.E, pady=(6, 0))
        ttk.Button(btns, text="Cancel", style="Dark.TButton", command=self.destroy).pack(
            side=tk.RIGHT, padx=(6, 0)
        )
        ttk.Button(btns, text="OK", style="Green.TButton", command=self._submit).pack(
            side=tk.RIGHT
        )

        self.bind("<Return>", lambda _e: self._submit())
        self.bind("<Escape>", lambda _e: self.destroy())
        # E5 + F1: Center prompt over parent's toplevel window (not a nested Frame)
        # so it never opens near (0, 0) or on another monitor.
        ui_helpers.center_over(self, parent.winfo_toplevel())
        self.title_entry.focus_set()

    def _submit(self) -> None:
        # C9(a) + D5(c): Keep prompt open with the actual reason when blocked.
        if self._get_block_reason is not None:
            reason = str(self._get_block_reason() or "").strip()
            if reason:
                self.err_lbl.config(text=reason)
                return
        title = self.title_var.get().strip()[:48]
        letter = self.letter_var.get().strip()[:8]
        ok, cap_val, cap_cleared = _norm_cap_text(self.cap_var.get())
        if not title:
            self.err_lbl.config(text="Enter a title.")
            return
        if not ok:
            self.err_lbl.config(text="Cap must be 1..500 or blank.")
            return
        if self._is_edit:
            # C4: Send only fields that changed from the initial values.
            d_title: str | None = title if title != self._initial_title else None
            d_letter: str | None = letter if letter != self._initial_letter else None
            if cap_val != self._initial_cap:
                d_cap = cap_val
                d_clear_cap = bool(cap_cleared and self._initial_cap is not None)
            else:
                d_cap = None
                d_clear_cap = False
            if d_title is None and d_letter is None and d_cap is None and not d_clear_cap:
                self.destroy()
                return
            self._on_submit(d_letter, d_title, d_cap, d_clear_cap)
            self.destroy()
            return
        self._on_submit(letter, title, cap_val, cap_cleared)
        self.destroy()


class RoleCoFcView(tk.Frame):
    """Remote role-slot editor rendered for co-FCs in a hub room."""

    def __init__(
        self,
        parent: tk.Widget,
        *,
        on_add_slot: Callable[..., None] | None = None,
        on_edit_slot: Callable[[str, str | None, str | None, int | None, bool], None] | None = None,
        on_clear_slot: Callable[[str], None] | None = None,
        on_remove_slot: Callable[[str], None] | None = None,
        on_remove_pilot: Callable[[str, str], None] | None = None,
        on_copy_slot: Callable[[dict[str, Any]], None] | None = None,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("bg", BG_DARK)
        super().__init__(parent, **kwargs)

        self._on_add_slot = on_add_slot
        self._on_edit_slot = on_edit_slot
        self._on_clear_slot = on_clear_slot
        self._on_remove_slot = on_remove_slot
        self._on_remove_pilot = on_remove_pilot
        self._on_copy_slot = on_copy_slot
        self._presets_key: Any = None
        self._preset_items: list[dict[str, Any]] = []
        self._preset_btns: list[ttk.Button] = []
        self._preset_rows: list[tk.Frame] = []
        self._preset_wrap_width: int = 0
        # Incremental card cache (D5a): matched by slot_id (not position).
        self._cards_by_id: dict[str, dict[str, Any]] = {}
        self._empty_lbl: tk.Label | None = None
        self._last_enabled: bool | None = None
        self._last_banner: str | None = None
        self._open_prompts: list[tk.Toplevel] = []
        self._can_send = False
        self._supports_cofc_roles = True
        self._busy = False
        self._role_state: dict[str, Any] = {}

        self._banner_lbl = tk.Label(
            self,
            text="",
            font=("Consolas", 8, "bold"),
            fg=FG_YELLOW,
            bg=BG_PANEL,
            anchor=tk.W,
            padx=8,
            pady=4,
            relief=tk.RIDGE,
            bd=1,
        )

        # C7: Top toolbar has "+ Add Role" + flow-wrapped presets frame.
        self._toolbar = tk.Frame(self, bg=BG_DARK)
        self._toolbar.pack(fill=tk.X, pady=(0, 4))

        self._add_btn = ttk.Button(
            self._toolbar,
            text="+ Add Role",
            style="Dark.TButton",
            command=self._open_add_prompt,
        )
        self._add_btn.pack(side=tk.LEFT, anchor=tk.N, padx=(0, 6))

        self._preset_bar = tk.Frame(self._toolbar, bg=BG_DARK)
        self._preset_bar.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._preset_bar.bind("<Configure>", self._on_preset_bar_configure)

        self._cards_frame = tk.Frame(self, bg=BG_DARK)
        self._cards_frame.pack(fill=tk.BOTH, expand=True)
        self._cards_frame.columnconfigure(0, weight=1, uniform="cofc_role")
        self._cards_frame.columnconfigure(1, weight=1, uniform="cofc_role")

        self._card_count = 0

    def close_prompts(self) -> None:
        for dlg in list(self._open_prompts):
            try:
                if dlg.winfo_exists():
                    dlg.destroy()
            except tk.TclError:
                pass
        self._open_prompts.clear()

    def _track_prompt(self, dlg: tk.Toplevel) -> None:
        self._open_prompts = [d for d in self._open_prompts if self._is_alive(d)]
        self._open_prompts.append(dlg)

    @staticmethod
    def _is_alive(widget: tk.Misc) -> bool:
        try:
            return bool(widget.winfo_exists())
        except tk.TclError:
            return False

    def _controls_enabled(self) -> bool:
        return bool(self._supports_cofc_roles and self._can_send and not self._busy)

    def _prompt_block_reason(self) -> str:
        if not self._supports_cofc_roles:
            return "The hub must be updated to change roles."
        if not self._can_send:
            return "The FC's FCTool must be running and up to date to change roles."
        if self._busy:
            return "Still waiting for the previous change..."
        return ""

    def _open_add_prompt(self) -> None:
        if not self._controls_enabled() or self._on_add_slot is None:
            return

        def _submit(letter: str | None, title: str | None, cap_val: int | None, _clear_cap: bool) -> None:
            if self._on_add_slot is not None:
                self._on_add_slot(preset_key="", letter=letter or "", title=title or "", cap=cap_val)

        dlg = _RoleSlotPrompt(
            self,
            heading="Add Role Slot",
            is_edit=False,
            get_block_reason=self._prompt_block_reason,
            on_submit=_submit,
        )
        self._track_prompt(dlg)

    def _open_edit_prompt(self, slot: dict[str, Any]) -> None:
        slot_id = str(slot.get("slot_id") or "").strip()
        if not slot_id or not self._controls_enabled() or self._on_edit_slot is None:
            return

        def _submit(letter: str | None, title: str | None, cap_val: int | None, clear_cap: bool) -> None:
            if self._on_edit_slot is not None:
                self._on_edit_slot(slot_id, letter, title, cap_val, clear_cap)

        dlg = _RoleSlotPrompt(
            self,
            heading="Edit Role Slot",
            initial_title=str(slot.get("slot") or slot.get("title") or ""),
            initial_letter=str(slot.get("letter") or ""),
            initial_cap=slot.get("cap"),
            is_edit=True,
            get_block_reason=self._prompt_block_reason,
            on_submit=_submit,
        )
        self._track_prompt(dlg)

    def _on_preset_bar_configure(self, event: Any = None) -> None:
        width = int(getattr(event, "width", 0) or 0)
        if width <= 1:
            return
        if abs(width - self._preset_wrap_width) < 12:
            return
        self._preset_wrap_width = width
        self._rebuild_preset_rows(width)

    def _rebuild_preset_rows(self, avail_width: int = 0) -> None:
        # D5(b): One Frame per wrapped row so rows never share columns and buttons are never cut.
        for child in list(self._preset_bar.winfo_children()):
            child.destroy()
        self._preset_rows = []
        self._preset_btns = []
        if not self._preset_items:
            return
        if avail_width <= 1:
            try:
                avail_width = int(self._preset_bar.winfo_width() or 0)
            except tk.TclError:
                avail_width = 0
        if avail_width <= 1:
            avail_width = 560
        enabled = self._controls_enabled()
        cur_row: tk.Frame | None = None
        used_w = 0
        for p in self._preset_items:
            pkey = str(p.get("key") or "").strip()
            label = str(p.get("label") or p.get("title") or pkey).strip()
            if not pkey or not label:
                continue
            if cur_row is None:
                cur_row = tk.Frame(self._preset_bar, bg=BG_DARK)
                cur_row.pack(fill=tk.X, pady=(0, 2))
                self._preset_rows.append(cur_row)
                used_w = 0
            # E6(b): Measure the actual button winfo_reqwidth() instead of guessing width.
            b = ttk.Button(
                cur_row,
                text=label,
                style="Preset.TButton",
                state=(tk.NORMAL if enabled else tk.DISABLED),
                command=lambda _pk=pkey: (
                    self._on_add_slot(preset_key=_pk) if self._on_add_slot is not None else None
                ),
            )
            bw = max(36, int(b.winfo_reqwidth()) + 3)
            if used_w > 0 and used_w + bw > avail_width:
                b.destroy()
                cur_row = tk.Frame(self._preset_bar, bg=BG_DARK)
                cur_row.pack(fill=tk.X, pady=(0, 2))
                self._preset_rows.append(cur_row)
                used_w = 0
                b = ttk.Button(
                    cur_row,
                    text=label,
                    style="Preset.TButton",
                    state=(tk.NORMAL if enabled else tk.DISABLED),
                    command=lambda _pk=pkey: (
                        self._on_add_slot(preset_key=_pk) if self._on_add_slot is not None else None
                    ),
                )
            b.pack(side=tk.LEFT, padx=(0, 3))
            self._preset_btns.append(b)
            used_w += bw

    def _apply_enabled_in_place(self, enabled: bool) -> None:
        st = tk.NORMAL if enabled else tk.DISABLED
        try:
            self._add_btn.config(state=st)
        except tk.TclError:
            pass
        for btn in self._preset_btns:
            try:
                btn.config(state=st)
            except tk.TclError:
                pass
        for entry in self._cards_by_id.values():
            can_edit = bool(enabled and entry["has_slot_id"])
            for btn, requires_pilots in entry["btns"]:
                try:
                    btn_st = tk.NORMAL if (can_edit and (not requires_pilots or entry["has_pilots"])) else tk.DISABLED
                    btn.config(state=btn_st)
                except tk.TclError:
                    pass

    def update_state(
        self,
        role_state: dict[str, Any] | None,
        *,
        can_send: bool,
        supports_cofc_roles: bool,
        busy: bool = False,
    ) -> None:
        rs = role_state if isinstance(role_state, dict) else {}
        self._role_state = rs
        self._can_send = bool(can_send)
        self._supports_cofc_roles = bool(supports_cofc_roles)
        self._busy = bool(busy)
        enabled = self._controls_enabled()

        if not self._supports_cofc_roles:
            banner_txt = "The hub must be updated to change roles."
        elif not self._can_send:
            banner_txt = "The FC's FCTool must be running and up to date to change roles."
        else:
            banner_txt = ""

        if banner_txt != self._last_banner:
            self._last_banner = banner_txt
            if banner_txt:
                self._banner_lbl.config(text=banner_txt)
                if not self._banner_lbl.winfo_manager():
                    self._banner_lbl.pack(fill=tk.X, pady=(0, 4), before=self._toolbar)
            else:
                self._banner_lbl.config(text="")
                if self._banner_lbl.winfo_manager():
                    self._banner_lbl.pack_forget()

        presets = rs.get("presets") if isinstance(rs.get("presets"), list) else []
        slots = rs.get("slot_summary") if isinstance(rs.get("slot_summary"), list) else []
        clean_presets = [p for p in presets if isinstance(p, dict)]
        clean_slots = [s for s in slots if isinstance(s, dict)]

        presets_key = tuple(
            (
                str(p.get("key") or ""),
                str(p.get("label") or ""),
                str(p.get("title") or ""),
                str(p.get("letter") or ""),
                p.get("cap"),
            )
            for p in clean_presets
        )
        if presets_key != self._presets_key:
            self._presets_key = presets_key
            self._preset_items = clean_presets
            self._rebuild_preset_rows(self._preset_wrap_width)

        self._card_count = len(clean_slots)
        if not clean_slots:
            if self._cards_by_id:
                for entry in self._cards_by_id.values():
                    try:
                        entry["frame"].destroy()
                    except tk.TclError:
                        pass
                self._cards_by_id = {}
            if self._empty_lbl is None or not self._is_alive(self._empty_lbl):
                self._empty_lbl = tk.Label(
                    self._cards_frame,
                    text="No open role slots.",
                    font=("Consolas", 8),
                    fg=FG_DIM,
                    bg=BG_DARK,
                    anchor=tk.W,
                )
                self._empty_lbl.grid(row=0, column=0, columnspan=2, sticky=tk.W, padx=4, pady=4)
            if self._last_enabled != enabled:
                self._last_enabled = enabled
                self._apply_enabled_in_place(enabled)
            return

        if self._empty_lbl is not None:
            try:
                self._empty_lbl.destroy()
            except tk.TclError:
                pass
            self._empty_lbl = None

        two_col = len(clean_slots) > 1
        new_ids: list[str] = []
        new_keys: list[tuple[Any, ...]] = []
        for idx, s in enumerate(clean_slots):
            sid = str(s.get("slot_id") or "").strip() or f"__idx_{idx}"
            new_ids.append(sid)
            new_keys.append((
                str(s.get("slot_id") or ""),
                str(s.get("slot") or ""),
                str(s.get("letter") or ""),
                str(s.get("role_key") or ""),
                s.get("cap"),
                tuple(str(nm) for nm in (s.get("pilots") or ())),
            ))

        # Fast path (C6/D5a): if same slot IDs in same order with identical content,
        # update button states in place only.
        if (
            len(new_ids) == len(self._cards_by_id)
            and all(
                new_ids[i] in self._cards_by_id
                and self._cards_by_id[new_ids[i]]["key"] == new_keys[i]
                and self._cards_by_id[new_ids[i]]["order"] == i
                for i in range(len(new_ids))
            )
        ):
            if self._last_enabled != enabled:
                self._last_enabled = enabled
                self._apply_enabled_in_place(enabled)
            return

        # D5(a): Match cards by slot_id so removing/inserting a slot reuses all unchanged cards.
        old_by_id = self._cards_by_id
        next_by_id: dict[str, dict[str, Any]] = {}
        for idx, slot in enumerate(clean_slots):
            sid = new_ids[idx]
            s_key = new_keys[idx]
            row_i = idx // 2 if two_col else idx
            col_i = idx % 2 if two_col else 0
            col_span = 1 if two_col else 2
            grid_pos = (row_i, col_i, col_span)
            existing = old_by_id.pop(sid, None)
            if existing is not None and existing["key"] == s_key:
                if existing["grid"] != grid_pos:
                    existing["frame"].grid(row=row_i, column=col_i, columnspan=col_span, sticky="nsew", padx=3, pady=3)
                    existing["grid"] = grid_pos
                existing["order"] = idx
                next_by_id[sid] = existing
            else:
                if existing is not None:
                    try:
                        existing["frame"].destroy()
                    except tk.TclError:
                        pass
                card, btns_meta, has_sid, has_pilots = self._build_card(slot, enabled=enabled)
                card.grid(row=row_i, column=col_i, columnspan=col_span, sticky="nsew", padx=3, pady=3)
                next_by_id[sid] = {
                    "frame": card,
                    "key": s_key,
                    "grid": grid_pos,
                    "order": idx,
                    "btns": btns_meta,
                    "has_slot_id": has_sid,
                    "has_pilots": has_pilots,
                }
        for stale in old_by_id.values():
            try:
                stale["frame"].destroy()
            except tk.TclError:
                pass
        self._cards_by_id = next_by_id
        self._last_enabled = enabled
        self._apply_enabled_in_place(enabled)

    def _build_card(
        self, slot: dict[str, Any], *, enabled: bool
    ) -> tuple[tk.Frame, list[tuple[ttk.Button, bool]], bool, bool]:
        slot_id = str(slot.get("slot_id") or "").strip()
        title = str(slot.get("slot") or slot.get("title") or "").strip() or "Role"
        letter = str(slot.get("letter") or "").strip()
        cap = slot.get("cap")
        pilots = [str(p) for p in (slot.get("pilots") or ()) if str(p).strip()]
        can_edit_card = bool(enabled and slot_id)
        btns_meta: list[tuple[ttk.Button, bool]] = []

        card = tk.Frame(
            self._cards_frame,
            bg=BG_PANEL,
            bd=1,
            relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        # D4: Title, letter, and count sit on their own row ABOVE the action buttons
        # so cards never lose their title at narrow widths or 150% DPI.
        title_parts = [title]
        if letter:
            title_parts.append(f"[{letter}]")
        if cap:
            title_parts.append(f"({len(pilots)}/{int(cap)})")
        else:
            title_parts.append(f"({len(pilots)})")

        hdr_title = tk.Frame(card, bg=BG_PANEL)
        hdr_title.pack(fill=tk.X, padx=6, pady=(4, 1))
        tk.Label(
            hdr_title,
            text=" ".join(title_parts),
            font=("Consolas", 9, "bold"),
            fg=FG_ACCENT,
            bg=BG_PANEL,
            anchor=tk.W,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        hdr_btns = tk.Frame(card, bg=BG_PANEL)
        hdr_btns.pack(fill=tk.X, padx=6, pady=(0, 3))
        # E6(a): Pack X (RIGHT) FIRST so narrow windows at 150% DPI never clip it.
        b_rm = ttk.Button(
            hdr_btns,
            text="X",
            style="Red.TButton",
            width=2,
            state=(tk.NORMAL if can_edit_card else tk.DISABLED),
            command=lambda _sid=slot_id: (
                self._on_remove_slot(_sid) if (self._on_remove_slot and _sid) else None
            ),
        )
        b_rm.pack(side=tk.RIGHT)
        ttk.Button(
            hdr_btns,
            text="Copy",
            style="Dark.TButton",
            command=lambda _s=dict(slot): (
                self._on_copy_slot(_s) if self._on_copy_slot is not None else None
            ),
        ).pack(side=tk.LEFT, padx=(0, 3))
        b_edit = ttk.Button(
            hdr_btns,
            text="Edit",
            style="Dark.TButton",
            state=(tk.NORMAL if can_edit_card else tk.DISABLED),
            command=lambda _s=dict(slot): self._open_edit_prompt(_s),
        )
        b_edit.pack(side=tk.LEFT, padx=(0, 3))
        b_clr = ttk.Button(
            hdr_btns,
            text="Clear",
            style="Dark.TButton",
            state=(tk.NORMAL if (can_edit_card and pilots) else tk.DISABLED),
            command=lambda _sid=slot_id: (
                self._on_clear_slot(_sid) if (self._on_clear_slot and _sid) else None
            ),
        )
        b_clr.pack(side=tk.LEFT, padx=(0, 3))
        btns_meta.extend([(b_rm, False), (b_clr, True), (b_edit, False)])

        body = tk.Frame(card, bg=BG_DARK)
        body.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0, 5))
        if not pilots:
            tk.Label(
                body,
                text="Empty",
                font=("Consolas", 8),
                fg=FG_DIM,
                bg=BG_DARK,
                anchor=tk.W,
            ).pack(fill=tk.X, padx=4, pady=2)
        else:
            for num, nm in enumerate(pilots, start=1):
                rf = tk.Frame(body, bg=BG_PANEL)
                rf.pack(fill=tk.X, padx=2, pady=1)
                b_prm = ttk.Button(
                    rf,
                    text="X",
                    style="Red.TButton",
                    width=2,
                    state=(tk.NORMAL if can_edit_card else tk.DISABLED),
                    command=lambda _sid=slot_id, _p=nm: (
                        self._on_remove_pilot(_sid, _p)
                        if (self._on_remove_pilot and _sid)
                        else None
                    ),
                )
                b_prm.pack(side=tk.RIGHT, padx=1)
                btns_meta.append((b_prm, False))
                tk.Label(
                    rf,
                    text=f"{num}.",
                    font=("Consolas", 8),
                    fg=FG_DIM,
                    bg=BG_PANEL,
                    width=3,
                    anchor=tk.E,
                ).pack(side=tk.LEFT, padx=(2, 2))
                tk.Label(
                    rf,
                    text=nm,
                    font=("Consolas", 8, "bold"),
                    fg=FG_GREEN,
                    bg=BG_PANEL,
                    anchor=tk.W,
                ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        return card, btns_meta, bool(slot_id), bool(pilots)
