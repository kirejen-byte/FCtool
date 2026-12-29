"""Overview scan - the Tk shell: the region picker and the results window.

Imports no ``fc_gui``. Every seam to the app arrives through
:class:`ScanActions` (callables the host supplies), and the window renders an
``overview_scan.ScanSession`` it is handed but never mutates itself. The
host owns the session, the capture, the OCR worker and the ESI lookups
(``overview_scan_wiring``).

Two pieces:

* :class:`RegionPicker` - a translucent full-desktop overlay; drag a box
  around the overview (include its header row) and the box is reported in
  SCREEN pixels. Esc or a right-click cancels. The box is saved, so later
  captures (button or global hotkey) need no dragging until the overview
  moves.
* :class:`OverviewScanWindow` - the table and what an FC does with it:
  delete rows that are wrong, fix a misread name (double-click), list the
  fleet's EWAR pilots (typed, or pulled from a Role Tracker group), and copy
  the summary, target list, EWAR assignments, a spreadsheet TSV or a Discord
  block.

Fleet-chat copies can be longer than one chat line, so each copy button walks
through its parts: the first click copies part 1/3, the next 2/3, and so on.
The status line always says which part is on the clipboard, and the
counter resets whenever the text changes (a new capture, an edit).
"""
from __future__ import annotations

import tkinter as tk
from dataclasses import dataclass
from tkinter import ttk
from typing import Callable

import overview_scan as ovs
from hotkey_service import capture_hint, event_to_hotkey
from screen_capture import FULLSCREEN_TIP
from ui_helpers import attach_tooltip, center_over
from ui_theme import (BG_DARK, BG_ENTRY, BG_PANEL, BG_SELECT, BORDER_COLOR,
                      FG_ACCENT, FG_DIM, FG_GREEN, FG_ORANGE, FG_RED, FG_TEXT,
                      FG_YELLOW)

FONT = ("Consolas", 9)
FONT_B = ("Consolas", 10, "bold")


@dataclass
class ScanActions:
    """What the window needs from its host. All are called on the Tk thread."""
    pick_region: Callable[[], None]
    capture: Callable[[], None]
    clear: Callable[[], None]
    remove: Callable[[list[int]], None]
    rename: Callable[[int, str], None]
    copy: Callable[[str], bool]                       # True = on the clipboard
    set_hotkey: Callable[[str], str | None]           # error sentence or None
    role_groups: Callable[[], list[tuple[str, list[str]]]]
    settings_changed: Callable[[], None]              # cfg was edited in place
    get_cfg: Callable[[], dict]
    open_image: Callable[[], None]                    # scan a screenshot file
    paste: Callable[[], None]                         # clipboard image or table text
    import_table: Callable[[], None]                  # a scout's saved table
    save_table: Callable[[], None]                    # CSV / TSV / text file


# ---------------------------------------------------------------------------
# Region picker
# ---------------------------------------------------------------------------

class RegionPicker:
    """Full-desktop drag-to-select overlay. ``on_done((x, y, w, h))`` or
    ``on_done(None)`` on cancel; exactly once."""

    MIN_W, MIN_H = 40, 16

    def __init__(self, parent: tk.Misc, screen: tuple[int, int, int, int],
                 on_done: Callable, hint: str = ""):
        self._on_done = on_done
        self._done = False
        x, y, w, h = screen
        if w <= 0 or h <= 0:
            x, y = 0, 0
            w, h = parent.winfo_screenwidth(), parent.winfo_screenheight()
        self._origin = (x, y)
        win = self.win = tk.Toplevel(parent)
        win.overrideredirect(True)
        win.geometry(f"{w}x{h}+{x}+{y}")
        win.attributes("-topmost", True)
        try:
            win.attributes("-alpha", 0.30)
        except tk.TclError:
            pass
        win.configure(bg="black", cursor="crosshair")
        self.canvas = tk.Canvas(win, bg="black", highlightthickness=0,
                                cursor="crosshair")
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.create_text(
            w // 2 if x >= 0 else -x + 400, 40 - min(y, 0), fill="white",
            font=("Consolas", 16, "bold"),
            text=hint or "Drag a box around the overview (include the header "
                         "row: Name / Type / Distance). Esc cancels.")
        self._start = None
        self._rect = None
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<ButtonPress-3>", lambda e: self._finish(None))
        win.bind("<Escape>", lambda e: self._finish(None))
        win.after(30, self._focus)

    def _focus(self):
        try:
            self.win.focus_force()
            # Deliberate, short-lived grab (reviewed 2026-12-04): released by _finish on Esc /
            # right-click / completed drag. While up, FCPreview tiles stay visible above the
            # dimmed overlay but take no clicks (a drag started on a tile is ignored).
            self.win.grab_set()
        except tk.TclError:
            pass

    def _press(self, e):
        self._start = (e.x_root, e.y_root)
        if self._rect:
            self.canvas.delete(self._rect)
        cx, cy = e.x, e.y
        self._rect = self.canvas.create_rectangle(
            cx, cy, cx, cy, outline="#00d4ff", width=2, fill="white")

    def _drag(self, e):
        if self._start and self._rect:
            sx = self._start[0] - self.win.winfo_rootx()
            sy = self._start[1] - self.win.winfo_rooty()
            self.canvas.coords(self._rect, sx, sy, e.x, e.y)

    def _release(self, e):
        if not self._start:
            return
        x0, y0 = self._start
        x1, y1 = e.x_root, e.y_root
        box = (min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        if box[2] < self.MIN_W or box[3] < self.MIN_H:
            self._start = None   # a click, not a drag: keep waiting
            return
        self._finish(box)

    def _finish(self, box):
        if self._done:
            return
        self._done = True
        try:
            self.win.grab_release()
            self.win.destroy()
        except tk.TclError:
            pass
        self._on_done(box)


# ---------------------------------------------------------------------------
# Results window
# ---------------------------------------------------------------------------

class _PartCopier:
    """Copy a multi-message text one part per click (see module docstring)."""

    def __init__(self):
        self._parts: list[str] = []
        self._next = 0

    def next_part(self, parts: list[str]) -> tuple[str, int, int] | None:
        if parts != self._parts:
            self._parts, self._next = list(parts), 0
        if not self._parts:
            return None
        i = self._next
        self._next = (i + 1) % len(self._parts)
        return self._parts[i], i + 1, len(self._parts)


COLUMNS = (("num", "#", 40, "e"), ("pilot", "Pilot", 190, "w"),
           ("ship", "Ship", 150, "w"), ("group", "Class", 150, "w"),
           ("dist", "Distance", 80, "e"), ("standing", "Standing", 80, "w"))


def rename_wanted(text: str, shown: str, enter: bool) -> bool:
    """The in-place name edit's commit rule. ``shown``: the Pilot cell as
    rendered (``" ?"`` = uncertain). A changed name is renamed; an UNCHANGED
    one only when it is uncertain, whole (no "...") and submitted with Enter
    -- the user confirming the read (a D4 suspect match is often a real
    pilot), never a mere focus-out."""
    current = shown.rstrip(" ?")
    if not text:
        return False
    if text != current:
        return True
    return enter and shown.endswith("?") and not current.endswith(("...", "…"))


class OverviewScanWindow:
    """The results window. Create once, :meth:`show` to raise, :meth:`render`
    after every session change."""

    def __init__(self, parent: tk.Misc, actions: ScanActions):
        self.a = actions
        self._session: ovs.ScanSession | None = None
        self._copiers: dict[str, _PartCopier] = {}
        self._capturing_hotkey = False
        self.on_hide: Callable[[], None] | None = None    # the user closed it
        win = self.win = tk.Toplevel(parent)
        win.title("Advanced Capture")
        win.configure(bg=BG_DARK)
        win.minsize(760, 520)
        win.protocol("WM_DELETE_WINDOW", self.hide)
        self._build()
        win.bind("<Control-v>", self._on_paste_key)
        win.bind("<Control-V>", self._on_paste_key)
        self._load_settings()
        # Built: open over the main window. Created once and only hidden /
        # shown afterwards, so a position the user moves it to is kept.
        center_over(win, parent)

    # -- life cycle ------------------------------------------------------
    def exists(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def show(self):
        self.win.deiconify()
        self.win.lift()

    def hide(self):
        self._flush_ewar_text()
        self.win.withdraw()
        if self.on_hide is not None:
            self.on_hide()

    def is_shown(self) -> bool:
        return self.exists() and self.win.state() != "withdrawn"

    def geometry_rect(self) -> tuple[int, int, int, int] | None:
        if not self.is_shown():
            return None
        return (self.win.winfo_rootx(), self.win.winfo_rooty(),
                self.win.winfo_width(), self.win.winfo_height())

    # -- build -----------------------------------------------------------
    def _btn(self, parent, text, cmd, tip=None):
        b = ttk.Button(parent, text=text, style="Dark.TButton", command=cmd)
        b.pack(side=tk.LEFT, padx=(0, 6))
        if tip:
            attach_tooltip(b, tip)
        return b

    def _build(self):
        win = self.win
        top = tk.Frame(win, bg=BG_PANEL, highlightbackground=BORDER_COLOR,
                       highlightthickness=1)
        top.pack(fill=tk.X, padx=8, pady=(8, 4))
        row = tk.Frame(top, bg=BG_PANEL)
        row.pack(fill=tk.X, padx=8, pady=6)
        self._btn(row, "Capture", self.a.capture,
                  "Read the overview inside the saved region and merge the "
                  "pilots into the table (duplicates are folded together). "
                  + FULLSCREEN_TIP)
        self._btn(row, "Pick region…", self.a.pick_region,
                  "Drag a box around the overview. Include the header row "
                  "(Name / Type / Distance) so the columns are read exactly. "
                  + FULLSCREEN_TIP)
        self._btn(row, "Open screenshot…", self.a.open_image,
                  "Scan a saved screenshot (PNG / JPG / WebP), e.g. one a "
                  "scout posted. Large images let you box the overview first.")
        self._btn(row, "Paste", self.a.paste,
                  "Ctrl+V: a snipped screenshot (Win+Shift+S) is scanned; "
                  "a table copied from another FCTool or Discord is imported.")
        self._btn(row, "Clear", self.a.clear,
                  "Forget every pilot and start a new scan session.")
        tk.Label(row, text="   Hotkey:", font=FONT, fg=FG_TEXT,
                 bg=BG_PANEL).pack(side=tk.LEFT)
        self._hotkey_var = tk.StringVar()
        self._hotkey_entry = tk.Entry(
            row, textvariable=self._hotkey_var, width=18, font=FONT,
            bg=BG_ENTRY, fg=FG_TEXT, insertbackground=FG_TEXT,
            readonlybackground=BG_ENTRY, state="readonly", relief=tk.FLAT)
        self._hotkey_entry.pack(side=tk.LEFT, padx=(4, 4))
        self._hotkey_entry.bind("<KeyPress>", self._on_hotkey_key)
        self._btn(row, "Set…", self._arm_hotkey,
                  "Press the key combination to use. Global: it works while "
                  "EVE has focus, and Windows gives that key to FCTool only.")
        self._btn(row, "×", lambda: self._apply_hotkey(""), "Remove the hotkey.")

        opts = tk.Frame(top, bg=BG_PANEL)
        opts.pack(fill=tk.X, padx=8, pady=(0, 6))
        self._hide_friendly_var = tk.BooleanVar()
        self._esi_var = tk.BooleanVar()
        for text, var, tip in (
                ("Hide friendlies", self._hide_friendly_var,
                 "Drop pilots your standings mark blue (needs ESI lookups)."),
                ("Check names with ESI", self._esi_var,
                 "Resolve each pilot's name with ESI: confirms the OCR read it "
                 "right (unknown names are flagged ?) and finds blues.")):
            cb = tk.Checkbutton(opts, text=text, variable=var, font=FONT,
                                fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                                activebackground=BG_PANEL,
                                activeforeground=FG_TEXT,
                                command=self._on_option_changed)
            cb.pack(side=tk.LEFT, padx=(0, 12))
            attach_tooltip(cb, tip)
        self._status = tk.Label(top, text="", font=FONT, fg=FG_DIM,
                                bg=BG_PANEL, anchor="w", justify=tk.LEFT)
        self._status.pack(fill=tk.X, padx=8, pady=(0, 6))

        # -- share + copy rows (packed BOTTOM first, so a short window shrinks
        #    the table rather than hiding the buttons) ----------------------
        share = tk.Frame(win, bg=BG_DARK)
        share.pack(side=tk.BOTTOM, fill=tk.X, padx=8, pady=(0, 8))
        tk.Label(share, text="Share with an FC:  ", font=FONT, fg=FG_TEXT,
                 bg=BG_DARK).pack(side=tk.LEFT, padx=(0, 6))
        self._btn(share, "Save table…", self.a.save_table,
                  "Write the table to a file (CSV for spreadsheets, TSV, or "
                  "the Discord text block) to hand to an FC.")
        self._btn(share, "Import table…", self.a.import_table,
                  "Merge a table a scout saved (CSV / TSV / text). Pasting "
                  "the copied text (Ctrl+V) works too.")

        bottom = tk.Frame(win, bg=BG_DARK)
        bottom.pack(side=tk.BOTTOM, fill=tk.X, padx=8, pady=(4, 4))
        tk.Label(bottom, text="Copy for fleet chat:", font=FONT, fg=FG_TEXT,
                 bg=BG_DARK).pack(side=tk.LEFT, padx=(0, 6))
        self._btn(bottom, "Summary", lambda: self._copy_chat("summary"),
                  "'Hostiles 23 (Logi 4 HAC 12 ...): 4x Guardian, ...'")
        self._btn(bottom, "Targets", lambda: self._copy_chat("targets"),
                  "Numbered target list in priority order (logi first).")
        self._btn(bottom, "EWAR", lambda: self._copy_chat("ewar"),
                  "Who jams / damps whom: 'Kira Vos (ECM) > #1 Guardian ...'")
        tk.Label(bottom, text="   Other:", font=FONT, fg=FG_TEXT,
                 bg=BG_DARK).pack(side=tk.LEFT, padx=(0, 6))
        self._btn(bottom, "Table (TSV)", lambda: self._copy_plain("tsv"),
                  "Tab-separated table: pastes into a spreadsheet.")
        self._btn(bottom, "Discord", lambda: self._copy_plain("discord"),
                  "Fixed-width block grouped by hull, for Discord.")

        # -- table -------------------------------------------------------
        mid = tk.PanedWindow(win, orient=tk.HORIZONTAL, bg=BG_DARK,
                             sashwidth=5, bd=0)
        mid.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)
        left = tk.Frame(mid, bg=BG_DARK)
        mid.add(left, stretch="always", minsize=420)
        self._summary = tk.Label(left, text="No capture yet.", font=FONT_B,
                                 fg=FG_ACCENT, bg=BG_DARK, anchor="w",
                                 justify=tk.LEFT, wraplength=560)
        self._summary.pack(fill=tk.X, pady=(0, 4))
        wrap = tk.Frame(left, bg=BG_DARK)
        wrap.pack(fill=tk.BOTH, expand=True)
        self.tree = ttk.Treeview(wrap, columns=[c[0] for c in COLUMNS],
                                 show="headings", selectmode="extended",
                                 style="Dark.Treeview", height=10)
        for cid, title, width, anchor in COLUMNS:
            self.tree.heading(cid, text=title)
            self.tree.column(cid, width=width, anchor=anchor,
                             stretch=cid in ("pilot", "ship", "group"))
        sb = ttk.Scrollbar(wrap, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.tag_configure("uncertain", foreground=FG_YELLOW)
        self.tree.tag_configure("friendly", foreground=FG_DIM)
        self.tree.tag_configure("unnamed", foreground=FG_ORANGE)
        self.tree.bind("<Delete>", lambda e: self._remove_selected())
        self.tree.bind("<Double-1>", self._edit_name)
        tk.Label(left, text="Yellow ? = name may be misread: double-click to "
                            "fix. Del removes rows. Numbers stay fixed "
                            "between captures.",
                 font=FONT, fg=FG_DIM, bg=BG_DARK, anchor="w", justify=tk.LEFT,
                 wraplength=640).pack(fill=tk.X)

        # -- EWAR panel --------------------------------------------------
        right = tk.Frame(mid, bg=BG_PANEL, highlightbackground=BORDER_COLOR,
                         highlightthickness=1)
        mid.add(right, minsize=240)
        tk.Label(right, text="EWAR pilots", font=FONT_B, fg=FG_ACCENT,
                 bg=BG_PANEL, anchor="w").pack(fill=tk.X, padx=8, pady=(6, 0))
        tk.Label(right, text="One per line, optional label after a colon "
                             "(Kira Vos: ECM).",
                 font=FONT, fg=FG_DIM, bg=BG_PANEL, anchor="w",
                 justify=tk.LEFT, wraplength=250).pack(fill=tk.X, padx=8)
        self._ewar_text = tk.Text(right, height=8, width=30, font=FONT,
                                  bg=BG_ENTRY, fg=FG_TEXT, relief=tk.FLAT,
                                  insertbackground=FG_TEXT, undo=True)
        self._ewar_text.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)
        self._ewar_text.bind("<<Modified>>", self._on_ewar_modified)
        r2 = tk.Frame(right, bg=BG_PANEL)
        r2.pack(fill=tk.X, padx=8)
        self._roles_btn = ttk.Menubutton(r2, text="From Role Tracker ▾",
                                         style="Dark.TButton")
        self._roles_menu = tk.Menu(self._roles_btn, tearoff=0, bg=BG_PANEL,
                                   fg=FG_TEXT, activebackground=BG_SELECT,
                                   postcommand=self._fill_roles_menu)
        self._roles_btn["menu"] = self._roles_menu
        self._roles_btn.pack(side=tk.LEFT)
        mode_row = tk.Frame(right, bg=BG_PANEL)
        mode_row.pack(fill=tk.X, padx=8, pady=(6, 0))
        self._mode_var = tk.StringVar(value="one_each")
        for text, val, tip in (
                ("One target each", "one_each",
                 "Each EWAR pilot takes the next target down the priority "
                 "list. Spare pilots double up on the top targets."),
                ("Cover all targets", "spread",
                 "Every target gets a pilot: round-robin over the EWAR list.")):
            rb = tk.Radiobutton(mode_row, text=text, value=val,
                                variable=self._mode_var, font=FONT,
                                fg=FG_TEXT, bg=BG_PANEL, selectcolor=BG_ENTRY,
                                activebackground=BG_PANEL,
                                activeforeground=FG_TEXT,
                                command=self._on_option_changed)
            rb.pack(anchor="w")
            attach_tooltip(rb, tip)
        tk.Label(right, text="Assignments", font=FONT_B, fg=FG_ACCENT,
                 bg=BG_PANEL, anchor="w").pack(fill=tk.X, padx=8, pady=(6, 0))
        self._assign_text = tk.Text(right, height=9, width=30, font=FONT,
                                    bg=BG_DARK, fg=FG_TEXT, relief=tk.FLAT,
                                    state=tk.DISABLED, wrap=tk.NONE)
        self._assign_text.pack(fill=tk.BOTH, expand=True, padx=8, pady=(2, 8))

    def _on_paste_key(self, e):
        # Typing fields keep their own Ctrl+V.
        if isinstance(e.widget, (tk.Entry, tk.Text, ttk.Entry)):
            return None
        self.a.paste()
        return "break"

    # -- settings ----------------------------------------------------------
    def _load_settings(self):
        cfg = self.a.get_cfg()
        self._hotkey_var.set(cfg.get("hotkey", "") or "")
        self._hide_friendly_var.set(bool(cfg.get("hide_friendly", True)))
        self._esi_var.set(bool(cfg.get("resolve_esi", True)))
        self._mode_var.set(cfg.get("assign_mode", "one_each"))
        self._ewar_text.delete("1.0", tk.END)
        self._ewar_text.insert("1.0", cfg.get("ewar_pilots", "") or "")
        self._ewar_text.edit_modified(False)

    def _on_option_changed(self):
        cfg = self.a.get_cfg()
        cfg["hide_friendly"] = bool(self._hide_friendly_var.get())
        cfg["resolve_esi"] = bool(self._esi_var.get())
        cfg["assign_mode"] = self._mode_var.get()
        self.a.settings_changed()
        self.render(self._session)

    def _flush_ewar_text(self):
        cfg = self.a.get_cfg()
        text = self._ewar_text.get("1.0", "end-1c")
        if cfg.get("ewar_pilots", "") != text:
            cfg["ewar_pilots"] = text
            self.a.settings_changed()

    def _on_ewar_modified(self, _e=None):
        if not self._ewar_text.edit_modified():
            return
        self._ewar_text.edit_modified(False)
        if getattr(self, "_ewar_after", None):
            self.win.after_cancel(self._ewar_after)
        self._ewar_after = self.win.after(400, self._ewar_settled)

    def _ewar_settled(self):
        self._ewar_after = None
        self._flush_ewar_text()
        self._render_assignments()

    def _fill_roles_menu(self):
        m = self._roles_menu
        m.delete(0, tk.END)
        groups = self.a.role_groups()
        if not groups:
            m.add_command(label="(Role Tracker has no pilots)", state=tk.DISABLED)
            return
        for title, names in groups:
            m.add_command(label=f"{title}  ({len(names)})",
                          command=lambda t=title, n=names: self._add_ewar(t, n))

    def _add_ewar(self, title: str, names: list[str]):
        current = self._ewar_text.get("1.0", "end-1c")
        have = {n.casefold() for n, _ in ovs.parse_ewar_pilots(current)}
        add = [f"{n}: {title}" for n in names if n.casefold() not in have]
        if not add:
            self.set_status(f"Everyone in '{title}' is already listed.", FG_DIM)
            return
        if current and not current.endswith("\n"):
            current += "\n"
        self._ewar_text.delete("1.0", tk.END)
        self._ewar_text.insert("1.0", current + "\n".join(add) + "\n")
        self._ewar_settled()

    # -- hotkey capture ----------------------------------------------------
    def _arm_hotkey(self):
        self._capturing_hotkey = True
        self._hotkey_var.set("press keys…")
        self._hotkey_entry.focus_set()

    def _on_hotkey_key(self, e):
        if not self._capturing_hotkey:
            return "break"
        combo = event_to_hotkey(e.keysym, e.state, getattr(e, "keycode", None))
        if combo is None:
            if e.keysym not in ("Shift_L", "Shift_R", "Control_L", "Control_R",
                                "Alt_L", "Alt_R"):
                self.set_status(capture_hint(e.keysym, e.state,
                                             getattr(e, "keycode", None)),
                                FG_ORANGE)
            return "break"
        self._apply_hotkey(combo)
        return "break"

    def _apply_hotkey(self, combo: str):
        self._capturing_hotkey = False
        err = self.a.set_hotkey(combo)
        self._hotkey_var.set(self.a.get_cfg().get("hotkey", "") or "")
        if err:
            self.set_status(f"Hotkey {combo}: {err}", FG_RED)
        elif combo:
            self.set_status(f"Hotkey set: {combo} captures the overview.",
                            FG_GREEN)
        else:
            self.set_status("Hotkey removed.", FG_DIM)

    # -- table actions -----------------------------------------------------
    def _selected_numbers(self) -> list[int]:
        out = []
        for iid in self.tree.selection():
            if iid.startswith("p"):
                out.append(int(iid[1:]))
        return out

    def _remove_selected(self):
        nums = self._selected_numbers()
        if nums:
            self.a.remove(nums)

    def _edit_name(self, e):
        iid = self.tree.identify_row(e.y)
        if not iid or not iid.startswith("p"):
            return
        bbox = self.tree.bbox(iid, "pilot")
        if not bbox:
            return
        x, y, w, h = bbox
        shown = self.tree.set(iid, "pilot")
        current = shown.rstrip(" ?")
        ent = tk.Entry(self.tree, font=FONT, bg=BG_ENTRY, fg=FG_TEXT,
                       insertbackground=FG_TEXT, relief=tk.FLAT)
        ent.insert(0, current)
        ent.select_range(0, tk.END)
        ent.place(x=x, y=y, width=w, height=h)
        ent.focus_set()
        done = [False]

        def commit(_e=None, keep=True, enter=False):
            if done[0]:
                return
            done[0] = True
            text = ent.get().strip()
            ent.destroy()
            if keep and rename_wanted(text, shown, enter):
                self.a.rename(int(iid[1:]), text)

        ent.bind("<Return>", lambda _e: commit(enter=True))
        ent.bind("<KP_Enter>", lambda _e: commit(enter=True))
        ent.bind("<Escape>", lambda _e: commit(keep=False))
        ent.bind("<FocusOut>", commit)

    # -- copy ----------------------------------------------------------------
    def _include_friendly(self) -> bool:
        return not self._hide_friendly_var.get()

    def assignments(self):
        s = self._session
        if s is None:
            return [], []
        pilots = ovs.parse_ewar_pilots(self._ewar_text.get("1.0", "end-1c"))
        targets = [p for p in s.table(self._include_friendly())
                   if p.standing != "unknown"]
        return ovs.assign(pilots, targets,
                          self._mode_var.get(), s.tiers)

    def _chat_parts(self, kind: str) -> list[str]:
        s = self._session
        if s is None:
            return []
        budget = int(self.a.get_cfg().get("chat_budget", ovs.DEFAULT_CHAT_BUDGET))
        inc = self._include_friendly()
        if kind == "summary":
            return ovs.chat_summary(s, inc, budget)
        if kind == "targets":
            return ovs.chat_targets(s, inc, budget)
        return ovs.chat_assignments(self.assignments()[0], budget)

    def _copy_chat(self, kind: str):
        parts = self._chat_parts(kind)
        step = self._copiers.setdefault(kind, _PartCopier()).next_part(parts)
        if step is None:
            what = ("EWAR pilots and targets" if kind == "ewar"
                    else "a capture")
            self.set_status(f"Nothing to copy yet: needs {what}.", FG_ORANGE)
            return
        text, i, n = step
        if not self.a.copy(text):
            self.set_status("Clipboard unavailable: copy failed.", FG_RED)
            return
        more = (f" Click again for part {i % n + 1}/{n}." if n > 1 else "")
        self.set_status(f"Copied {kind} part {i}/{n} ({len(text)} chars): "
                        f"paste into fleet chat.{more}", FG_GREEN)

    def _copy_plain(self, kind: str):
        s = self._session
        if s is None or not s.pilots:
            self.set_status("Nothing to copy yet: capture the overview first.",
                            FG_ORANGE)
            return
        inc = self._include_friendly()
        text = ovs.table_tsv(s, inc) if kind == "tsv" else ovs.table_discord(s, inc)
        if self.a.copy(text):
            self.set_status(f"Copied the table ({kind.upper() if kind == 'tsv' else 'Discord'}).",
                            FG_GREEN)
        else:
            self.set_status("Clipboard unavailable: copy failed.", FG_RED)

    # -- rendering -------------------------------------------------------------
    def set_status(self, text: str, color: str = FG_DIM):
        if self.exists():
            self._status.config(text=text, fg=color)

    def render(self, session: ovs.ScanSession | None):
        self._session = session
        if not self.exists():
            return
        tree = self.tree
        selected = set(tree.selection())
        tree.delete(*tree.get_children())
        if session is None or (not session.pilots and not session.unnamed):
            self._summary.config(text="No capture yet." if session is None
                                 or not session.scans
                                 else "The last capture found no pilots.")
            self._render_assignments()
            return
        inc = self._include_friendly()
        for p in session.table(include_friendly=True):
            if p.standing == "friendly" and not inc:
                continue
            tag = ("friendly" if p.standing == "friendly"
                   else "uncertain" if p.uncertain else "")
            name = p.display_name + (" ?" if p.uncertain else "")
            iid = f"p{p.number}"
            tree.insert("", tk.END, iid=iid, tags=(tag,) if tag else (),
                        values=(p.number, name, p.ship.name, p.ship.group,
                                p.distance, p.standing or "-"))
            if iid in selected:
                tree.selection_add(iid)
        for k, r in enumerate(session.unnamed):
            tree.insert("", tk.END, iid=f"u{k}", tags=("unnamed",),
                        values=("", "(name not read)", r.ship.name,
                                r.ship.group, r.distance, ""))
        counts = session.ship_counts(inc)
        total = sum(n for _, n in counts)
        classes = "  ".join(f"{k} {v}" for k, v in session.group_counts(inc))
        unk = sum(1 for p in session.pilots if p.standing == "unknown")
        if not inc and unk:
            host_only = max(0, total - unk)
            self._summary.config(text=f"Hostiles {host_only} · {unk} unknown:  {classes}")
        else:
            self._summary.config(text=f"Hostiles {total}:  {classes}")
        self._render_assignments()

    def _render_assignments(self):
        out, unassigned = self.assignments()
        lines = []
        for a in out:
            who = f"{a.ewar_pilot} ({a.label})" if a.label else a.ewar_pilot
            lines.append(f"{who} > {ovs.target_label(a.target)}")
        if unassigned and out:
            lines.append("")
            lines.append(f"Unassigned: {len(unassigned)} "
                         f"(#{', #'.join(str(p.number) for p in unassigned[:12])}"
                         f"{' …' if len(unassigned) > 12 else ''})")
        s = self._session
        if s is not None:
            unk = sum(1 for p in s.pilots if p.standing == "unknown")
            if unk:
                verb = "is" if unk == 1 else "s are"
                lines.append("")
                lines.append(f"{unk} pilot{verb} not in this list: EVE did not say who they are.")
        t = self._assign_text
        t.config(state=tk.NORMAL)
        t.delete("1.0", tk.END)
        t.insert("1.0", "\n".join(lines) if lines else
                 "List EWAR pilots above, then capture.")
        t.config(state=tk.DISABLED)


# ---------------------------------------------------------------------------
# Crop dialog for large screenshots
# ---------------------------------------------------------------------------

class ImageCropDialog:
    """Show a (shrunk) screenshot and let the user box the overview.

    ``on_done(rgb_crop)`` with the FULL-resolution crop (OCR needs every
    pixel of the overview's small font), the whole image for "Use whole
    image", or ``None`` on cancel. Exactly once."""

    def __init__(self, parent, rgb, on_done, title="Box the overview"):
        from image_source import photo_for
        self._rgb = rgb
        self._on_done = on_done
        self._done = False
        win = self.win = tk.Toplevel(parent)
        win.title(title)
        win.configure(bg=BG_DARK)
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        self._photo, self._scale = photo_for(rgb, int(sw * 0.8), int(sh * 0.75))
        tk.Label(win, text="Drag a box around the overview (header row "
                           "included), or use the whole image.",
                 font=FONT, fg=FG_TEXT, bg=BG_DARK).pack(fill=tk.X, padx=8,
                                                         pady=(8, 4))
        self.canvas = tk.Canvas(win, width=self._photo.width(),
                                height=self._photo.height(),
                                highlightthickness=0, cursor="crosshair",
                                bg=BG_DARK)
        self.canvas.pack(padx=8)
        self.canvas.create_image(0, 0, image=self._photo, anchor="nw")
        row = tk.Frame(win, bg=BG_DARK)
        row.pack(fill=tk.X, padx=8, pady=8)
        self._scan_btn = ttk.Button(row, text="Scan box", style="Dark.TButton",
                                    command=self._scan_box, state=tk.DISABLED)
        self._scan_btn.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(row, text="Use whole image", style="Dark.TButton",
                   command=lambda: self._finish(self._rgb)).pack(side=tk.LEFT,
                                                                padx=(0, 6))
        ttk.Button(row, text="Cancel", style="Dark.TButton",
                   command=lambda: self._finish(None)).pack(side=tk.LEFT)
        self._box = None
        self._start = None
        self._rect = None
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        win.bind("<Escape>", lambda e: self._finish(None))
        win.bind("<Return>", lambda e: self._scan_box() if self._box else None)
        win.protocol("WM_DELETE_WINDOW", lambda: self._finish(None))
        win.transient(parent)
        # Over the Advanced Capture window that opened it (clamped on-screen).
        center_over(win, parent)
        win.lift()
        win.focus_force()

    def _press(self, e):
        self._start = (e.x, e.y)
        if self._rect:
            self.canvas.delete(self._rect)
        self._rect = self.canvas.create_rectangle(e.x, e.y, e.x, e.y,
                                                  outline=FG_ACCENT, width=2)

    def _drag(self, e):
        if self._start:
            self.canvas.coords(self._rect, *self._start, e.x, e.y)

    def _release(self, e):
        if not self._start:
            return
        x0, y0 = self._start
        box = (min(x0, e.x), min(y0, e.y), max(x0, e.x), max(y0, e.y))
        if box[2] - box[0] < 10 or box[3] - box[1] < 6:
            return
        self._box = box
        self._scan_btn.config(state=tk.NORMAL)

    def _scan_box(self):
        if not self._box:
            return
        h, w = self._rgb.shape[:2]
        x0, y0, x1, y1 = (int(round(v * self._scale)) for v in self._box)
        x0, x1 = max(0, x0), min(w, x1)
        y0, y1 = max(0, y0), min(h, y1)
        if x1 - x0 < 20 or y1 - y0 < 10:
            return
        self._finish(self._rgb[y0:y1, x0:x1].copy())

    def _finish(self, result):
        if self._done:
            return
        self._done = True
        try:
            self.win.destroy()
        except tk.TclError:
            pass
        self._on_done(result)
