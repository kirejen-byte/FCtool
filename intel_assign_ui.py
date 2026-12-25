"""The Assign window: hostile targets x fleet EWAR / tackle -> EVE-mails.

Opened from an episode in the Intel tab's capture list ("Assign…"). One
window per episode. Layout, top to bottom:

* the episode and the FLEET it will assign from (the latest fleet ESI pull,
  with the doctrine fit behind each member's hull), with "Refresh fleet";
* one tab per LIST. "+ EWAR list" / "+ Tackle list" stack more lists; each
  list sends its own mail(s). In a list:
    - the target picker: the episode's hostiles as Role > Class > Ship type,
      each with a tick box. Ticking a role or a class ticks every ship type
      under it, so targets can be picked by role, by class or by hull;
    - "Module": which EWAR / tackle module this list is for, from what the
      fleet's doctrine fits carry ("Sensor Dampener (6)");
    - "Also assign": extra pilot names, one per line (anyone not in the fleet
      pull, e.g. when you are not fleet boss);
    - the resulting assignments;
* the mail preview, "Copy mail text", and the red SEND button:
  ``SEND 3 evemails - 24 pilots - 87% cover``.

Pure Tk over ``intel_assign``; every ESI touch is a callable in
:class:`AssignActions`, so the window is testable under Xvfb with fakes.
"""
from __future__ import annotations

import re
import time
import tkinter as tk
from dataclasses import dataclass
from tkinter import messagebox, ttk
from typing import Callable, Sequence

import intel_assign as ia
from ui_helpers import center_over
from ui_theme import (BG_DARK, BG_ENTRY, BG_PANEL, BORDER_COLOR, FG_ACCENT,
                      FG_DIM, FG_GREEN, FG_ORANGE, FG_RED, FG_TEXT, FG_WHITE)

FONT = ("Consolas", 9)
FONT_B = ("Consolas", 10, "bold")
SEND_BG = "#c0161b"
SEND_BG_ACTIVE = "#e0262b"
SEND_BG_OFF = "#5a2a2e"

CHECK = {True: "[x] ", False: "[ ] ", None: "[-] "}


_PART_SUFFIX_RE = re.compile(r"\s*\(\d+/\d+\)\s*$")


def _mail_key(mail) -> tuple[str, str, tuple[int, ...]]:
    subj = _PART_SUFFIX_RE.sub("", str(getattr(mail, "subject", "") or "")).strip()
    recips = tuple(sorted({int(r) for r in (getattr(mail, "recipients", ()) or ())}))
    return (subj, str(getattr(mail, "body", "") or ""), recips)


def _is_ambiguous_outcome(outcome) -> bool:
    if getattr(outcome, "ok", False):
        return False
    st = getattr(outcome, "status", None)
    if st is None:
        detail = str(getattr(outcome, "detail", "") or "").lower()
        if "not logged in" in detail or "bad recipient" in detail:
            return False
        return True
    return isinstance(st, int) and 500 <= st < 600 and st != 520

#: Roles ticked by default in a new list.
DEFAULT_ROLES = {"ewar": ("Logistics", "EWAR / Recon"),
                 "tackle": ("Logistics", "Command / Links")}


@dataclass
class AssignActions:
    refresh_fleet: Callable[[Callable], None]         # cb(roster, note)
    resolve_ids: Callable[[list, Callable], None]     # cb({name: id})
    send: Callable                                    # (mails, on_progress, on_done) -> queue|None
    mail_ready: Callable[[], tuple]                   # () -> (ok, reason)
    authorize_mail: Callable[[], None]
    sender_name: Callable[[], str]
    copy: Callable[[str], None]


class _PlanTab:
    """One list: target picker, module choice, extra pilots, results."""

    def __init__(self, owner: "AssignWindow", mode: str):
        self.owner = owner
        self.mode = mode
        self.selected: set[str] = set()
        self.kind_keys: list[str] = []
        self._kind_chosen = False        # the FC picked one: keep it on refresh
        self.result: ia.Result | None = None
        nb = owner.notebook
        self.frame = tk.Frame(nb, bg=BG_DARK)
        self._build()
        for role in DEFAULT_ROLES.get(mode, ()):
            self.selected |= owner.types_in("role", role)
        self.fill_targets()
        self.fill_kinds()

    # -- widgets ----------------------------------------------------------
    def _build(self):
        f = self.frame
        hint = ("Tick targets by role, class or ship type. Lists A-Z when pilots "
                "run short; extra pilots double up on the highest priority.")
        if self.mode == "tackle":
            hint = ("Monitors always get 2-3 tacklers and command ships 1 each "
                    "(unless they are over half the hostiles), on top of the "
                    "ticked targets.")
        tk.Label(f, text=hint, font=FONT, fg=FG_DIM, bg=BG_DARK, anchor="w",
                 justify=tk.LEFT, wraplength=820).pack(fill=tk.X, padx=6, pady=(6, 2))
        body = tk.Frame(f, bg=BG_DARK)
        body.pack(fill=tk.BOTH, expand=True, padx=6, pady=4)

        left = tk.Frame(body, bg=BG_DARK)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tk.Label(left, text="Targets", font=FONT_B, fg=FG_ACCENT, bg=BG_DARK,
                 anchor="w").pack(fill=tk.X)
        tf = tk.Frame(left, bg=BG_DARK)
        tf.pack(fill=tk.BOTH, expand=True)
        self.tree = ttk.Treeview(tf, columns=("n",), height=12, style="Dark.Treeview",
                                 selectmode="none")
        self.tree.heading("#0", text="Role / class / ship")
        self.tree.heading("n", text="Hostiles")
        self.tree.column("#0", width=270, stretch=True)
        self.tree.column("n", width=64, anchor="e", stretch=False)
        sb = ttk.Scrollbar(tf, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.LEFT, fill=tk.Y)
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<space>", self._on_tree_space)
        btns = tk.Frame(left, bg=BG_DARK)
        btns.pack(fill=tk.X, pady=(3, 0))
        ttk.Button(btns, text="All", style="Dark.TButton",
                   command=lambda: self._set_all(True)).pack(side=tk.LEFT)
        ttk.Button(btns, text="None", style="Dark.TButton",
                   command=lambda: self._set_all(False)).pack(side=tk.LEFT, padx=4)

        right = tk.Frame(body, bg=BG_DARK)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(10, 0))
        row = tk.Frame(right, bg=BG_DARK)
        row.pack(fill=tk.X)
        tk.Label(row, text="Module:", font=FONT_B, fg=FG_ACCENT,
                 bg=BG_DARK).pack(side=tk.LEFT)
        self.kind_var = tk.StringVar()
        self.kind_box = ttk.Combobox(row, textvariable=self.kind_var, state="readonly",
                                     width=34, font=FONT)
        self.kind_box.pack(side=tk.LEFT, padx=6)
        self.kind_box.bind("<<ComboboxSelected>>", self._on_kind_selected)
        tk.Label(right, text="Also assign (one pilot per line, not in the fleet pull):",
                 font=FONT, fg=FG_DIM, bg=BG_DARK, anchor="w").pack(fill=tk.X, pady=(6, 0))
        self.extra = tk.Text(right, height=3, width=40, font=FONT, bg=BG_ENTRY,
                             fg=FG_TEXT, insertbackground=FG_TEXT, relief=tk.FLAT)
        self.extra.pack(fill=tk.X)
        self.extra.bind("<<Modified>>", self._on_extra_modified)
        tk.Label(right, text="Assignments", font=FONT_B, fg=FG_ACCENT, bg=BG_DARK,
                 anchor="w").pack(fill=tk.X, pady=(6, 0))
        rf = tk.Frame(right, bg=BG_DARK)
        rf.pack(fill=tk.BOTH, expand=True)
        self.results = ttk.Treeview(rf, columns=("friendly", "target", "ship"),
                                    show="headings", height=8, style="Dark.Treeview")
        for col, text, w in (("friendly", "Pilot", 150), ("target", "Target", 150),
                             ("ship", "Ship", 120)):
            self.results.heading(col, text=text)
            self.results.column(col, width=w, stretch=True)
        rsb = ttk.Scrollbar(rf, orient=tk.VERTICAL, command=self.results.yview)
        self.results.configure(yscrollcommand=rsb.set)
        self.results.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        rsb.pack(side=tk.LEFT, fill=tk.Y)
        self.notes = tk.Label(right, text="", font=FONT, fg=FG_ORANGE, bg=BG_DARK,
                              anchor="w", justify=tk.LEFT, wraplength=400)
        self.notes.pack(fill=tk.X)

    # -- target picker ------------------------------------------------------
    def fill_targets(self):
        t = self.tree
        open_ids = {i for i in self._all_items() if t.item(i, "open")}
        t.delete(*t.get_children())
        for role, groups in self.owner.picker_tree():
            rid = t.insert("", tk.END, iid=f"role\x1f{role}", text=role, open=True)
            for group, ships in groups:
                gid = t.insert(rid, tk.END, iid=f"group\x1f{group}", text=group,
                               open=f"group\x1f{group}" in open_ids)
                for ship, n in ships:
                    t.insert(gid, tk.END, iid=f"type\x1f{ship}", text=ship, values=(n,))
        self.refresh_checks()

    def _all_items(self, parent=""):
        for i in self.tree.get_children(parent):
            yield i
            yield from self._all_items(i)

    def _types_under(self, iid) -> set[str]:
        kind, _, name = iid.partition("\x1f")
        if kind == "type":
            return {name}
        out = set()
        for child in self.tree.get_children(iid):
            out |= self._types_under(child)
        return out

    def refresh_checks(self):
        for iid in self._all_items():
            types = self._types_under(iid)
            hit = types & self.selected
            state = True if types and hit == types else (None if hit else False)
            name = iid.partition("\x1f")[2]
            if not iid.startswith("type"):
                n = sum(self.owner.type_counts.get(x, 0) for x in types)
                self.tree.item(iid, values=(n,))
            self.tree.item(iid, text=CHECK[state] + name)

    def _toggle(self, iid):
        types = self._types_under(iid)
        if types and types <= self.selected:
            self.selected -= types
        else:
            self.selected |= types
        self.refresh_checks()
        self.owner.recompute()

    def _on_tree_click(self, e):
        iid = self.tree.identify_row(e.y)
        if not iid:
            return None
        elem = self.tree.identify_element(e.x, e.y)
        if "indicator" in str(elem):
            return None          # the expand arrow: let Tk open/close it
        self._toggle(iid)
        return "break"

    def _on_tree_space(self, e):
        iid = self.tree.focus()
        if iid:
            self._toggle(iid)
        return "break"

    def _set_all(self, on: bool):
        self.selected = set(self.owner.type_counts) if on else set()
        self.refresh_checks()
        self.owner.recompute()

    # -- module choice ------------------------------------------------------
    def fill_kinds(self):
        counts = ia.kind_counts(self.owner.roster, self.mode)
        prev = self.kind_key()
        self.kind_keys = [k for k, _ in counts]
        labels = [f"{ia.kind_label(k)} ({n})" for k, n in counts]
        self.kind_box.configure(values=labels)
        # Default: the module most of the fleet carries (counts[1]); the
        # "any" entry when the fleet carries none of this mode's modules.
        if self._kind_chosen and prev in self.kind_keys:
            idx = self.kind_keys.index(prev)
        else:
            idx = 1 if len(counts) > 1 else 0
        if labels:
            self.kind_box.current(idx)

    def _on_kind_selected(self, _e=None):
        self._kind_chosen = True
        self.owner.recompute()

    def kind_key(self) -> str:
        try:
            i = self.kind_box.current()
        except tk.TclError:
            i = -1
        if 0 <= i < len(self.kind_keys):
            return self.kind_keys[i]
        return ia.ANY_EWAR if self.mode == "ewar" else ia.ANY_TACKLE

    def extra_names(self) -> tuple[str, ...]:
        return ia.parse_name_lines(self.extra.get("1.0", tk.END))

    def _on_extra_modified(self, _e=None):
        if not self.extra.edit_modified():
            return
        self.extra.edit_modified(False)
        self.owner.names_changed()

    # -- results ------------------------------------------------------------
    def plan(self) -> ia.Plan:
        return ia.Plan(self.mode, self.kind_key(), frozenset(self.selected),
                       self.extra_names())

    def show_result(self, result: ia.Result):
        self.result = result
        r = self.results
        r.delete(*r.get_children())
        for a in result.assignments:
            r.insert("", tk.END, values=(a.friendly.name, a.target.name,
                                         a.target.ship))
        notes = list(result.notes)
        if result.unassigned:
            notes.append(f"{len(result.unassigned)} pilot(s) left over: no targets.")
        if not result.targets:
            notes.append("No targets: tick some on the left.")
        elif not result.assignments:
            notes.append("Nobody in the fleet carries this module (per the "
                         "doctrine fits). Pick another, or add pilots above.")
        self.notes.config(text="\n".join(notes))

    def tab_text(self, index: int) -> str:
        r = self.result
        pct = f" {r.cover_pct}%" if r and r.targets else ""
        return f"{index}. {ia.MODE_LABEL[self.mode]}: {ia.kind_label(self.kind_key())}{pct}"


class AssignWindow:
    def __init__(self, parent: tk.Misc, *, title: str,
                 hostiles: Sequence[ia.Hostile], roster: Sequence[ia.Friendly],
                 fleet_note: str, actions: AssignActions, stamp: str = "",
                 unknown_count: int = 0):
        self.actions = actions
        self.hostiles = list(hostiles)
        self.roster = list(roster)
        self.unknown_count = max(0, int(unknown_count or 0))
        self.stamp = stamp or time.strftime("%H:%M EVE", time.gmtime())
        self.type_counts: dict[str, int] = {}
        self._type_group: dict[str, str] = {}
        for h in self.hostiles:
            self.type_counts[h.ship] = self.type_counts.get(h.ship, 0) + 1
            self._type_group.setdefault(h.ship, h.group)
        self.ids: dict[str, int] = {}
        self.tabs: list[_PlanTab] = []
        self.mails: list[ia.Mail] = []
        self.results: list[ia.Result] = []
        self.mail_results: list[tuple] = []      # (mail, its list's Result)
        self._queue = None
        self._recompute_after = None
        self._names_after = None
        self._plan_sig: tuple[tuple[str, str, tuple[int, ...]], ...] = ()
        self._sent_mail_keys: set[tuple[str, str, tuple[int, ...]]] = set()
        self._unknown_mail_keys: dict[tuple[str, str, tuple[int, ...]], str] = {}
        self._in_flight_mails: list[ia.Mail] = []
        self._run_recorded_progress: bool = False

        win = self.win = tk.Toplevel(parent)
        win.title(title)
        win.configure(bg=BG_DARK)
        win.geometry("900x820")
        win.minsize(760, 600)
        win.protocol("WM_DELETE_WINDOW", self.close)
        # Back from the browser login: re-check the mail permission.
        win.bind("<FocusIn>", lambda e: self._render_send() if e.widget is win else None)
        self._build(title, fleet_note)
        self.add_list("ewar")
        self.recompute_now()
        # Built and sized: open over the main window, not in Windows' cascade
        # corner. No grab -- a grab would deafen the FCPreview tiles.
        center_over(win, parent)

    # -- hostile picker data ------------------------------------------------
    def picker_tree(self):
        """``[(role, [(group, [(ship, n)])])]`` in role order."""
        roles: dict[str, dict[str, list]] = {}
        for ship, n in self.type_counts.items():
            group = self._type_group.get(ship) or "Other"
            role = ia.role_of(group)
            roles.setdefault(role, {}).setdefault(group, []).append((ship, n))
        order = {r: i for i, r in enumerate(ia.ROLE_ORDER)}
        out = []
        for role in sorted(roles, key=lambda r: (order.get(r, 99), r)):
            groups = [(g, sorted(s, key=lambda sn: (-sn[1], sn[0])))
                      for g, s in sorted(roles[role].items())]
            out.append((role, groups))
        return out

    def types_in(self, level: str, name: str) -> set[str]:
        out = set()
        for ship in self.type_counts:
            group = self._type_group.get(ship) or "Other"
            if (level == "role" and ia.role_of(group) == name) or \
                    (level == "group" and group == name):
                out.add(ship)
        return out

    # -- layout ---------------------------------------------------------------
    def _build(self, title, fleet_note):
        win = self.win
        head = tk.Frame(win, bg=BG_PANEL, highlightbackground=BORDER_COLOR,
                        highlightthickness=1)
        head.pack(fill=tk.X, padx=8, pady=(8, 4))
        tk.Label(head, text="■ " + title, font=FONT_B, fg=FG_ACCENT, bg=BG_PANEL,
                 anchor="w").pack(fill=tk.X, padx=8, pady=(4, 0))
        row = tk.Frame(head, bg=BG_PANEL)
        row.pack(fill=tk.X, padx=8, pady=(0, 4))
        self.fleet_label = tk.Label(row, text=fleet_note, font=FONT, fg=FG_TEXT,
                                    bg=BG_PANEL, anchor="w", justify=tk.LEFT,
                                    wraplength=700)
        self.fleet_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.refresh_btn = ttk.Button(row, text="Refresh fleet", style="Dark.TButton",
                                      command=self.refresh_fleet)
        self.refresh_btn.pack(side=tk.RIGHT)
        if self.unknown_count > 0:
            verb = "is" if self.unknown_count == 1 else "s are"
            tk.Label(
                head,
                text=f"{self.unknown_count} pilot{verb} not in this list: EVE did not say who they are.",
                font=FONT, fg=FG_ORANGE, bg=BG_PANEL, anchor="w",
            ).pack(fill=tk.X, padx=8, pady=(0, 4))

        lists = tk.Frame(win, bg=BG_DARK)
        lists.pack(fill=tk.X, padx=8)
        ttk.Button(lists, text="+ EWAR list", style="Dark.TButton",
                   command=lambda: self.add_list("ewar")).pack(side=tk.LEFT)
        ttk.Button(lists, text="+ Tackle list", style="Dark.TButton",
                   command=lambda: self.add_list("tackle")).pack(side=tk.LEFT, padx=4)
        ttk.Button(lists, text="Remove this list", style="Dark.TButton",
                   command=self.remove_list).pack(side=tk.LEFT)
        tk.Label(lists, text="  each list sends its own evemail(s)", font=FONT,
                 fg=FG_DIM, bg=BG_DARK).pack(side=tk.LEFT)

        # Bottom first (packed side=BOTTOM) so the notebook gets what is left.
        bottom = tk.Frame(win, bg=BG_DARK)
        bottom.pack(side=tk.BOTTOM, fill=tk.X, padx=8, pady=(4, 8))
        self.status = tk.Label(bottom, text="", font=FONT, fg=FG_DIM, bg=BG_DARK,
                               anchor="w", justify=tk.LEFT, wraplength=860)
        self.status.pack(side=tk.BOTTOM, fill=tk.X, pady=(4, 0))
        brow = tk.Frame(bottom, bg=BG_DARK)
        brow.pack(side=tk.BOTTOM, fill=tk.X)
        self.send_btn = tk.Button(brow, text="SEND", font=("Consolas", 11, "bold"),
                                  bg=SEND_BG, fg=FG_WHITE, activebackground=SEND_BG_ACTIVE,
                                  activeforeground=FG_WHITE, disabledforeground="#c8a0a0",
                                  relief=tk.FLAT, padx=14, pady=6, cursor="hand2",
                                  command=self.send)
        self.send_btn.pack(side=tk.RIGHT)
        self.cancel_btn = ttk.Button(brow, text="Stop sending", style="Dark.TButton",
                                     command=self.cancel_send)
        ttk.Button(brow, text="Copy mail text", style="Dark.TButton",
                   command=self.copy_mails).pack(side=tk.LEFT)
        self.auth_btn = ttk.Button(brow, text="Authorize EVE-mail…", style="Dark.TButton",
                                   command=self.authorize)
        self.auth_btn.pack(side=tk.LEFT, padx=6)
        self.sender_label = tk.Label(brow, text="", font=FONT, fg=FG_DIM, bg=BG_DARK)
        self.sender_label.pack(side=tk.LEFT, padx=6)
        pv = tk.Frame(bottom, bg=BG_DARK)
        pv.pack(side=tk.BOTTOM, fill=tk.X, pady=(4, 4))
        tk.Label(pv, text="Mail preview", font=FONT_B, fg=FG_ACCENT, bg=BG_DARK,
                 anchor="w").pack(fill=tk.X)
        self.preview = tk.Text(pv, height=9, font=FONT, bg=BG_ENTRY, fg=FG_TEXT,
                               relief=tk.FLAT, wrap=tk.NONE, state=tk.DISABLED)
        psb = ttk.Scrollbar(pv, orient=tk.VERTICAL, command=self.preview.yview)
        self.preview.configure(yscrollcommand=psb.set)
        self.preview.pack(side=tk.LEFT, fill=tk.X, expand=True)
        psb.pack(side=tk.LEFT, fill=tk.Y)

        self.notebook = ttk.Notebook(win, style="Dark.TNotebook")
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)
        self.notebook.bind("<<NotebookTabChanged>>", lambda e: None)

    # -- lists --------------------------------------------------------------
    def add_list(self, mode: str):
        tab = _PlanTab(self, mode)
        self.tabs.append(tab)
        self.notebook.add(tab.frame, text=tab.tab_text(len(self.tabs)))
        self.notebook.select(tab.frame)
        self.recompute()

    def remove_list(self):
        if len(self.tabs) <= 1:
            self.set_status("Keep at least one list.", FG_ORANGE)
            return
        try:
            current = self.notebook.select()
        except tk.TclError:
            return
        tab = next((t for t in self.tabs if str(t.frame) == current), None)
        if tab is None:
            return
        self.notebook.forget(tab.frame)
        tab.frame.destroy()
        self.tabs.remove(tab)
        self.recompute()

    # -- fleet / names --------------------------------------------------------
    def refresh_fleet(self):
        self.refresh_btn.state(["disabled"])
        self.fleet_label.config(text="Pulling the fleet from ESI…", fg=FG_DIM)
        self.actions.refresh_fleet(self.set_roster)

    def set_roster(self, roster, note):
        if not self.exists():
            return
        try:
            self.refresh_btn.state(["!disabled"])
        except tk.TclError:
            pass
        if roster is not None:
            self.roster = list(roster)
        self.fleet_label.config(text=note, fg=FG_TEXT if roster else FG_ORANGE)
        for tab in self.tabs:
            tab.fill_kinds()
        self.recompute()

    def names_changed(self):
        if self._names_after is not None:
            self.win.after_cancel(self._names_after)
        self._names_after = self.win.after(700, self._resolve_names)
        self.recompute()

    def _resolve_names(self):
        self._names_after = None
        want = sorted({n for t in self.tabs for n in t.extra_names()
                       if n.casefold() not in {k.casefold() for k in self.ids}})
        if want:
            self.actions.resolve_ids(want, self.add_ids)

    def add_ids(self, ids):
        if not self.exists():
            return
        for k, v in (ids or {}).items():
            if v:
                self.ids[k] = int(v)
        self.recompute()

    # -- compute ------------------------------------------------------------
    def recompute(self):
        if self._recompute_after is None:
            self._recompute_after = self.win.after_idle(self.recompute_now)

    def recompute_now(self):
        self._recompute_after = None
        if not self.exists():
            return
        sender = self.actions.sender_name() or ""
        results, mails, pairs = [], [], []
        for i, tab in enumerate(self.tabs, 1):
            plan = tab.plan()
            roster = self.roster + ia.manual_friendlies(plan.extra_pilots, plan.kind,
                                                        self.ids)
            res = ia.assign(plan, roster, self.hostiles)
            tab.show_result(res)
            results.append(res)
            built = ia.build_mails(res, sender, self.stamp)
            mails.extend(built)
            pairs.extend((m, res) for m in built)
            try:
                self.notebook.tab(tab.frame, text=tab.tab_text(i))
            except tk.TclError:
                pass
        self.results, self.mails, self.mail_results = results, mails, pairs
        # AT2: Never clear _sent_mail_keys / _unknown_mail_keys while window is open.
        self._render_preview(sender)
        self._render_send()

    def _remaining_mails(self) -> list[ia.Mail]:
        return [
            m for m in self.mails
            if getattr(m, "recipients", None)
            and _mail_key(m) not in self._sent_mail_keys
            and _mail_key(m) not in self._unknown_mail_keys
        ]

    def _unknown_mails(self) -> list[ia.Mail]:
        return [
            m for m in self.mails
            if getattr(m, "recipients", None)
            and _mail_key(m) in self._unknown_mail_keys
            and _mail_key(m) not in self._sent_mail_keys
        ]

    def _render_preview(self, sender):
        parts = []
        for m, r in self.mail_results:
            names = ", ".join(sorted({ln.split(" -> ")[0] for ln in m.lines}))
            text = ia.mail_plain_text(m, r, sender, self.stamp)
            extra = f"\n(to {len(m.recipients)}: {names})"
            if m.missing_ids:
                extra += (f"\n! no character id for {', '.join(m.missing_ids)}: "
                          "they are listed but will not receive it")
            parts.append(text + extra)
        body = ("\n\n" + "=" * 60 + "\n\n").join(parts) or \
            "(No mails: tick targets, pick a module the fleet carries.)"
        self.preview.config(state=tk.NORMAL)
        self.preview.delete("1.0", tk.END)
        self.preview.insert("1.0", body)
        self.preview.config(state=tk.DISABLED)

    def _render_send(self):
        summary = ia.summarize(self.results, self.mails)
        sendable = [m for m in self.mails if getattr(m, "recipients", None)]
        rem = self._remaining_mails()
        unk = self._unknown_mails()
        sent_n = sum(1 for m in sendable if _mail_key(m) in self._sent_mail_keys)
        sending = self._queue is not None
        if not sendable:
            btn_text = ia.send_button_text(summary)
            enabled = False
        elif sent_n == 0 and not unk:
            btn_text = ia.send_button_text(summary)
            enabled = not sending
        elif rem:
            btn_text = f"SEND remaining {len(rem)}"
            enabled = not sending
        elif unk:
            btn_text = f"SEND {len(unk)} unknown"
            enabled = not sending
        else:
            btn_text = "All evemails sent"
            enabled = False
        self.send_btn.config(text=btn_text)
        self.send_btn.config(state=tk.NORMAL if enabled else tk.DISABLED,
                             bg=SEND_BG if enabled else SEND_BG_OFF)
        ok, reason = self.actions.mail_ready()
        sender = self.actions.sender_name() or "no SSO character"
        self.sender_label.config(text=f"from {sender}" + ("" if ok else " (mail not authorized)"),
                                 fg=FG_DIM if ok else FG_ORANGE)
        if ok:
            self.auth_btn.pack_forget()
        elif not self.auth_btn.winfo_ismapped():
            self.auth_btn.pack(side=tk.LEFT, padx=6, before=self.sender_label)

    # -- actions --------------------------------------------------------------
    def set_status(self, text, color=FG_DIM):
        try:
            self.status.config(text=text, fg=color)
        except tk.TclError:
            pass

    def copy_mails(self):
        sender = self.actions.sender_name() or ""
        text = ("\n\n" + "-" * 40 + "\n\n").join(
            ia.mail_plain_text(m, r, sender, self.stamp)
            for m, r in self.mail_results)
        if not text:
            self.set_status("Nothing to copy yet.", FG_ORANGE)
            return
        self.actions.copy(text)
        self.set_status(f"Copied {len(self.mails)} mail(s) as plain text.", FG_GREEN)

    def authorize(self):
        if messagebox.askokcancel(
                "Authorize EVE-mail",
                "Sending mail needs one more ESI permission (esi-mail.send_mail.v1).\n\n"
                "Your browser opens the EVE login: log in with the character the "
                "mails should come FROM (normally the FC).\n\n"
                "If the login page says the scope is invalid, the FCTool "
                "application on developers.eveonline.com must have that scope "
                "ticked first.", parent=self.win):
            self.actions.authorize_mail()
            self.set_status("Waiting for the EVE login in your browser…")

    def send(self):
        rem = self._remaining_mails()
        unk = self._unknown_mails()
        retrying_unknown = not rem and bool(unk)
        to_send = rem if rem else unk
        if not to_send or self._queue is not None:
            return
        ok, reason = self.actions.mail_ready()
        if not ok:
            if messagebox.askyesno("Can't send yet", f"{reason}\n\nAuthorize now?",
                                   parent=self.win):
                self.authorize()
            return
        summary = ia.summarize(self.results, self.mails)
        sendable = [m for m in self.mails if getattr(m, "recipients", None)]
        sent_n = sum(1 for m in sendable if _mail_key(m) in self._sent_mail_keys)
        unk_subjects = [str(m.subject) for m in unk]
        sender = self.actions.sender_name()
        if retrying_unknown:
            msg = f"Resend {len(to_send)} evemail(s) with an unknown result from {sender}?"
            msg += (
                "\n\n" + ", ".join(unk_subjects)
                + "\nThese may already have arrived. Check your sent mail in EVE first."
            )
        elif sent_n == 0 and not unk_subjects:
            msg = (f"Send {summary.mails} evemail(s) from {sender} "
                   f"to {summary.pilots} pilot(s)? Projected cover {summary.cover_pct}%.")
        else:
            already = f" ({sent_n} already sent)" if sent_n else ""
            msg = f"Send remaining {len(to_send)} evemail(s) from {sender}?{already}"
            if unk_subjects:
                msg += (
                    "\n\nUnknown result (not sent again automatically): "
                    + ", ".join(unk_subjects)
                    + "\nThese may already have arrived. Check your sent mail in EVE first."
                )
        missing = sorted({n for m in to_send for n in m.missing_ids})
        if missing:
            msg += f"\n\nNot reachable (no character id): {', '.join(missing)}"
        if not messagebox.askyesno("Send evemails", msg, parent=self.win):
            return
        self._in_flight_mails = [m for m in to_send if getattr(m, "recipients", None)]
        self._run_recorded_progress = False
        q = self.actions.send(list(to_send), self._on_progress, self._on_done)
        if q is None:
            self._in_flight_mails = []
            return
        self._queue = q
        self.cancel_btn.pack(side=tk.RIGHT, padx=6)
        self._render_send()

    def cancel_send(self):
        if self._queue is not None:
            self._queue.cancel()
            self.set_status("Stopping after the current mail…", FG_ORANGE)

    def _on_progress(self, index, total, outcome, message):
        if outcome is not None and 1 <= index <= len(self._in_flight_mails):
            self._run_recorded_progress = True
            m = self._in_flight_mails[index - 1]
            k = _mail_key(m)
            if outcome.ok:
                self._sent_mail_keys.add(k)
                self._unknown_mail_keys.pop(k, None)
            elif _is_ambiguous_outcome(outcome):
                self._unknown_mail_keys[k] = str(m.subject)
            else:
                self._unknown_mail_keys.pop(k, None)
        if not self.exists():
            return
        if outcome is None:
            self.set_status(message, FG_DIM)
        elif outcome.ok:
            self.set_status(f"Sent {index}/{total}.", FG_GREEN)
        else:
            self.set_status(f"Mail {index}/{total} failed: {outcome.status} "
                            f"{outcome.detail}", FG_RED)

    def _on_done(self, sent, failed, stopped):
        paid = getattr(self._queue, "cspa_paid_isk", 0)
        failed_keys = set()
        for m, o in (failed or ()):
            k = _mail_key(m)
            failed_keys.add(k)
            if _is_ambiguous_outcome(o):
                self._unknown_mail_keys[k] = str(getattr(m, "subject", "") or "")
            else:
                self._unknown_mail_keys.pop(k, None)
        if sent > 0 and not self._run_recorded_progress:
            marked = 0
            for m in self._in_flight_mails:
                if marked >= sent:
                    break
                k = _mail_key(m)
                if k not in failed_keys:
                    self._sent_mail_keys.add(k)
                    marked += 1
        self._in_flight_mails = []
        self._queue = None
        if not self.exists():
            return
        self.cancel_btn.pack_forget()
        self._render_send()
        bits = [f"{sent} evemail(s) sent"]
        if failed:
            bits.append(f"{len(failed)} failed (" + "; ".join(
                f"{m.subject}: {o.status} {o.detail}"[:120] for m, o in failed[:3]) + ")")
        if self._unknown_mail_keys:
            unk_names = ", ".join(self._unknown_mail_keys.values())
            bits.append(f"unknown result (not retried automatically): {unk_names}")
        if stopped:
            bits.append("stopped before the rest")
        if isinstance(paid, int) and paid > 0:
            bits.append(f"{paid:,} ISK CSPA paid")
        self.set_status(". ".join(bits) + ".",
                        FG_GREEN if not failed and not stopped else FG_ORANGE)

    # -- lifecycle ----------------------------------------------------------
    def exists(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def show(self):
        try:
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
        except tk.TclError:
            pass

    def close(self):
        if self._queue is not None:
            if not messagebox.askyesno("Still sending",
                                       "Mails are still being sent. Stop and close?",
                                       parent=self.win):
                return
            self._queue.cancel()
        try:
            self.win.destroy()
        except tk.TclError:
            pass
