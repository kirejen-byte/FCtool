"""Co-FC role slots view rendered inside the Role Tracker when not role owner.

FCTool-only module: never imported by pilot_gui.py or PILOT_FILES.
Non-modal only, never runs network I/O on the Tk thread, and never
writes into the host GUI's ``_role_slots``.
"""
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
    """Non-modal Add/Edit role slot dialog."""

    def __init__(
        self,
        parent: tk.Widget,
        *,
        heading: str,
        initial_title: str = "",
        initial_letter: str = "",
        initial_cap: int | None = None,
        on_submit: Callable[[str, str, int | None, bool], None],
    ) -> None:
        super().__init__(parent)
        self.title(heading)
        self.configure(bg=BG_PANEL)
        self.resizable(False, False)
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
            body, textvariable=self.title_var, width=26,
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
        self.title_entry.focus_set()

    def _submit(self) -> None:
        title = self.title_var.get().strip()[:40]
        letter = self.letter_var.get().strip()[:8]
        ok, cap_val, clear_cap = _norm_cap_text(self.cap_var.get())
        if not title:
            self.err_lbl.config(text="Enter a title.")
            return
        if not ok:
            self.err_lbl.config(text="Cap must be 1..500 or blank.")
            return
        self._on_submit(letter, title, cap_val, clear_cap)
        self.destroy()


class RoleCoFcView(tk.Frame):
    """Remote role-slot editor rendered for co-FCs in a hub room."""

    def __init__(
        self,
        parent: tk.Widget,
        *,
        on_add_slot: Callable[..., None] | None = None,
        on_edit_slot: Callable[[str, str, str, int | None, bool], None] | None = None,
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
        self._last_render_key: Any = None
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

        self._toolbar = tk.Frame(self, bg=BG_DARK)
        self._toolbar.pack(fill=tk.X, pady=(0, 4))

        self._add_btn = ttk.Button(
            self._toolbar,
            text="+ Add Role",
            style="Dark.TButton",
            command=self._open_add_prompt,
        )
        self._add_btn.pack(side=tk.LEFT, padx=(0, 6))

        self._preset_bar = tk.Frame(self._toolbar, bg=BG_DARK)
        self._preset_bar.pack(side=tk.LEFT, fill=tk.X, expand=True)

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

    def _open_add_prompt(self) -> None:
        if not self._controls_enabled() or self._on_add_slot is None:
            return

        def _submit(letter: str, title: str, cap_val: int | None, _clear_cap: bool) -> None:
            if self._on_add_slot is not None:
                self._on_add_slot(preset_key="", letter=letter, title=title, cap=cap_val)

        dlg = _RoleSlotPrompt(self, heading="Add Role Slot", on_submit=_submit)
        self._track_prompt(dlg)

    def _open_edit_prompt(self, slot: dict[str, Any]) -> None:
        slot_id = str(slot.get("slot_id") or "").strip()
        if not slot_id or not self._controls_enabled() or self._on_edit_slot is None:
            return

        def _submit(letter: str, title: str, cap_val: int | None, clear_cap: bool) -> None:
            if self._on_edit_slot is not None:
                self._on_edit_slot(slot_id, letter, title, cap_val, clear_cap)

        dlg = _RoleSlotPrompt(
            self,
            heading="Edit Role Slot",
            initial_title=str(slot.get("slot") or slot.get("title") or ""),
            initial_letter=str(slot.get("letter") or ""),
            initial_cap=slot.get("cap"),
            on_submit=_submit,
        )
        self._track_prompt(dlg)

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

        presets_key = tuple(
            (
                str(p.get("key") or ""),
                str(p.get("label") or ""),
                str(p.get("title") or ""),
                str(p.get("letter") or ""),
                p.get("cap"),
            )
            for p in presets
            if isinstance(p, dict)
        )
        slots_key = tuple(
            (
                str(s.get("slot_id") or ""),
                str(s.get("slot") or ""),
                str(s.get("letter") or ""),
                str(s.get("role_key") or ""),
                s.get("cap"),
                tuple(str(nm) for nm in (s.get("pilots") or ())),
            )
            for s in slots
            if isinstance(s, dict)
        )
        render_key = (enabled, banner_txt, presets_key, slots_key)
        if render_key == self._last_render_key:
            return
        self._last_render_key = render_key

        self._add_btn.config(state=(tk.NORMAL if enabled else tk.DISABLED))

        for child in list(self._preset_bar.winfo_children()):
            child.destroy()
        for p in presets:
            if not isinstance(p, dict):
                continue
            pkey = str(p.get("key") or "").strip()
            label = str(p.get("label") or p.get("title") or pkey).strip()
            if not pkey or not label:
                continue
            ttk.Button(
                self._preset_bar,
                text=label,
                style="Dark.TButton",
                state=(tk.NORMAL if enabled else tk.DISABLED),
                command=lambda _pk=pkey: (
                    self._on_add_slot(preset_key=_pk) if self._on_add_slot is not None else None
                ),
            ).pack(side=tk.LEFT, padx=2)

        for child in list(self._cards_frame.winfo_children()):
            child.destroy()
        clean_slots = [s for s in slots if isinstance(s, dict)]
        self._card_count = len(clean_slots)
        if not clean_slots:
            tk.Label(
                self._cards_frame,
                text="No open role slots.",
                font=("Consolas", 8),
                fg=FG_DIM,
                bg=BG_DARK,
                anchor=tk.W,
            ).grid(row=0, column=0, columnspan=2, sticky=tk.W, padx=4, pady=4)
            return

        two_col = len(clean_slots) > 1
        for idx, slot in enumerate(clean_slots):
            row_i = idx // 2 if two_col else idx
            col_i = idx % 2 if two_col else 0
            col_span = 1 if two_col else 2
            card = self._build_card(slot, enabled=enabled)
            card.grid(row=row_i, column=col_i, columnspan=col_span, sticky="nsew", padx=3, pady=3)

    def _build_card(self, slot: dict[str, Any], *, enabled: bool) -> tk.Frame:
        slot_id = str(slot.get("slot_id") or "").strip()
        title = str(slot.get("slot") or slot.get("title") or "").strip() or "Role"
        letter = str(slot.get("letter") or "").strip()
        cap = slot.get("cap")
        pilots = [str(p) for p in (slot.get("pilots") or ()) if str(p).strip()]
        can_edit_card = bool(enabled and slot_id)

        card = tk.Frame(
            self._cards_frame,
            bg=BG_PANEL,
            bd=1,
            relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )
        hdr = tk.Frame(card, bg=BG_PANEL)
        hdr.pack(fill=tk.X, padx=6, pady=(4, 2))

        title_parts = [title]
        if letter:
            title_parts.append(f"[{letter}]")
        if cap:
            title_parts.append(f"({len(pilots)}/{int(cap)})")
        else:
            title_parts.append(f"({len(pilots)})")

        tk.Label(
            hdr,
            text=" ".join(title_parts),
            font=("Consolas", 9, "bold"),
            fg=FG_ACCENT,
            bg=BG_PANEL,
            anchor=tk.W,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        ttk.Button(
            hdr,
            text="X",
            style="Red.TButton",
            width=2,
            state=(tk.NORMAL if can_edit_card else tk.DISABLED),
            command=lambda _sid=slot_id: (
                self._on_remove_slot(_sid) if (self._on_remove_slot and _sid) else None
            ),
        ).pack(side=tk.RIGHT, padx=(2, 0))
        ttk.Button(
            hdr,
            text="Clear",
            style="Dark.TButton",
            state=(tk.NORMAL if (can_edit_card and pilots) else tk.DISABLED),
            command=lambda _sid=slot_id: (
                self._on_clear_slot(_sid) if (self._on_clear_slot and _sid) else None
            ),
        ).pack(side=tk.RIGHT, padx=2)
        ttk.Button(
            hdr,
            text="Edit",
            style="Dark.TButton",
            state=(tk.NORMAL if can_edit_card else tk.DISABLED),
            command=lambda _s=dict(slot): self._open_edit_prompt(_s),
        ).pack(side=tk.RIGHT, padx=2)
        ttk.Button(
            hdr,
            text="Copy",
            style="Dark.TButton",
            command=lambda _s=dict(slot): (
                self._on_copy_slot(_s) if self._on_copy_slot is not None else None
            ),
        ).pack(side=tk.RIGHT, padx=2)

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
                ttk.Button(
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
                ).pack(side=tk.RIGHT, padx=1)

        return card
