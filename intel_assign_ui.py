"""The Assign window: hostile targets x fleet EWAR / tackle -> EVE-mails.

Opened from an episode in the Intel tab's capture list ("Assign…"). One
window per episode. Layout, top to bottom:

* the episode and the FLEET it will assign from (the latest fleet ESI pull,
  with the doctrine fit behind each member's hull), the DOCTRINE those fits
  come from and why (this window's own choice), "Refresh fleet", and, when that
  doctrine does not fit the ships flown, a warning with doctrines that do;
* when the capture has pilots not identified yet: a tick box (on) that puts
  them among the targets;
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
from typing import Callable, Iterable, Sequence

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


_LINK_RE = re.compile(r"<a href=[^>]*>|</a>")


def _mail_key(mail) -> tuple[str, str, tuple[int, ...]]:
    """What makes two mails the same orders. Character links and the case of
    names do not count: a later name check adds those to a mail already sent,
    which must not make it look unsent."""
    subj = _PART_SUFFIX_RE.sub("", str(getattr(mail, "subject", "") or "")).strip()
    recips = tuple(sorted({int(r) for r in (getattr(mail, "recipients", ()) or ())}))
    return (subj, _LINK_RE.sub("", str(getattr(mail, "body", "") or "")).casefold(), recips)


def _wrap_to_width(label):
    """Keep a label's text wrapped to the width it really has."""
    label.bind("<Configure>", lambda e: label.config(wraplength=max(200, e.width - 6)))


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


NO_DOCTRINE = "(none)"
DOCTRINE_POLL_MS = 1000           # how often an open window looks for a doctrine change
CHOICE_CHARS = 28                 # three doctrine buttons fit the smallest window


def _short(name: str) -> str:
    """Cut in the middle: doctrines often differ only in their last word."""
    half = (CHOICE_CHARS - 1) // 2
    return name if len(name) <= CHOICE_CHARS else f"{name[:half]}…{name[-half:]}"


@dataclass
class AssignActions:
    pull_fleet: Callable[[Callable], None]            # cb(error text, "" = pulled)
    # (choice, cb(roster, note, FitCover)): the last pull under one doctrine;
    # choice = doctrine id, "" = none, None = the automatic one
    evaluate: Callable[[object, Callable], None]
    doctrines: Callable[[], list]                     # () -> [(id, name)]
    resolve_ids: Callable[[list, Callable], None]     # cb({name: id})
    send: Callable                                    # (mails, on_progress, on_done) -> queue|None
    mail_ready: Callable[[], tuple]                   # () -> (ok, reason)
    authorize_mail: Callable[[], None]
    sender_name: Callable[[], str]
    copy: Callable[[str], None]
    # () -> a value that changes when the automatic doctrine may have changed
    doctrine_state: Callable[[], object] | None = None
    # (on_done(ok, msg)) -> None, set only for own captures when hub supports fc_intel_share
    share: Callable[[Callable[[bool, str], None]], None] | None = None


class _PlanTab:
    """One list: target picker, module choice, extra pilots, results."""

    def __init__(self, owner: "AssignWindow", mode: str):
        self.owner = owner
        self.mode = mode
        self.selected: set[str] = set()
        self._seen: set[str] = set(owner.type_counts)   # ship types ever offered here
        self.kind_keys: list[str] = []
        self._kind_chosen = ""           # the kind the FC picked: kept on refresh
        self.result: ia.Result | None = None
        self.pairs: dict[str, str] = {}  # pilot -> target: kept while the target is one
        self.respread = False            # the FC changed this list: spread it anew
        self._title = ""                 # the module the pairs are for
        self._rows: list[tuple[str, str, str]] = []     # as shown in ``results``
        nb = owner.notebook
        self.frame = tk.Frame(nb, bg=BG_DARK)
        self._build()
        self.selected |= self._default_types()
        self.fill_targets()
        self.fill_kinds()

    def _default_types(self) -> set[str]:
        out = set()
        for role in DEFAULT_ROLES.get(self.mode, ()):
            out |= self.owner.types_in("role", role)
        return out

    # -- widgets ----------------------------------------------------------
    def _build(self):
        f = self.frame
        hint = ("Tick targets by role, class or ship type. Lists A-Z when pilots "
                "run short; extra pilots double up on the highest priority.")
        if self.mode == "tackle":
            hint = ("Monitors always get 2-3 tacklers and command ships 1 each "
                    "(unless they are over half the hostiles), on top of the "
                    "ticked targets.")
        self.hint = tk.Label(f, text=hint, font=FONT, fg=FG_DIM, bg=BG_DARK,
                             anchor="w", justify=tk.LEFT, wraplength=820)
        _wrap_to_width(self.hint)
        body = self.body = tk.Frame(f, bg=BG_DARK)
        body.pack(fill=tk.BOTH, expand=True, padx=6, pady=4)

        left = tk.Frame(body, bg=BG_DARK)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tk.Label(left, text="Targets", font=FONT_B, fg=FG_ACCENT, bg=BG_DARK,
                 anchor="w").pack(fill=tk.X)
        btns = tk.Frame(left, bg=BG_DARK)
        btns.pack(side=tk.BOTTOM, fill=tk.X, pady=(3, 0))
        tf = tk.Frame(left, bg=BG_DARK)
        tf.pack(fill=tk.BOTH, expand=True)
        self.tree = ttk.Treeview(tf, columns=("n",), height=12, style="Dark.Treeview",
                                 selectmode="none")
        self.tree.heading("#0", text="Role / class / ship")
        self.tree.heading("n", text="Hostiles")
        self.tree.column("#0", width=230, stretch=True)
        self.tree.column("n", width=64, anchor="e", stretch=False)
        sb = ttk.Scrollbar(tf, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.LEFT, fill=tk.Y)
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<space>", self._on_tree_space)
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
        self.kind_box.pack(side=tk.LEFT, padx=(6, 0), fill=tk.X, expand=True)
        self.kind_box.bind("<<ComboboxSelected>>", self._on_kind_selected)
        tk.Label(right, text="Also assign (one pilot per line, not in the fleet pull):",
                 font=FONT, fg=FG_DIM, bg=BG_DARK, anchor="w").pack(fill=tk.X, pady=(6, 0))
        self.extra = tk.Text(right, height=3, width=40, font=FONT, bg=BG_ENTRY,
                             fg=FG_TEXT, insertbackground=FG_TEXT, relief=tk.FLAT)
        self.extra.pack(fill=tk.X)
        self.extra.bind("<<Modified>>", self._on_extra_modified)
        # Bottom first: in a small window the results shrink, never the notes.
        self.notes = tk.Label(right, text="", font=FONT, fg=FG_ORANGE, bg=BG_DARK,
                              anchor="w", justify=tk.LEFT, wraplength=400)
        self.notes.pack(side=tk.BOTTOM, fill=tk.X)
        _wrap_to_width(self.notes)
        arow = tk.Frame(right, bg=BG_DARK)
        arow.pack(fill=tk.X, pady=(6, 0))
        tk.Label(arow, text="Assignments", font=FONT_B, fg=FG_ACCENT, bg=BG_DARK,
                 anchor="w").pack(side=tk.LEFT)
        # Only while pilots who keep their targets leave others uncovered.
        self.spread_btn = tk.Button(arow, text="Spread again", font=FONT, fg=FG_TEXT,
                                    bg=BG_ENTRY, activebackground=BG_PANEL,
                                    activeforeground=FG_TEXT, relief=tk.FLAT, bd=0,
                                    padx=8, pady=0, cursor="hand2",
                                    command=self._changed_by_fc)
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

        self.set_compact(self.owner.compact)

    def set_compact(self, on: bool):
        """In a short window the hint and a line of "Also assign" make room for
        the assignments."""
        self.extra.config(height=2 if on else 3)
        if on:
            self.hint.pack_forget()
        else:
            self.hint.pack(fill=tk.X, padx=6, pady=(4, 2), before=self.body)

    # -- target picker ------------------------------------------------------
    def targets_changed(self):
        """The window's hostiles changed: the ticks stay, and ship types this
        list never offered before are ticked when its default roles have them."""
        fresh = set(self.owner.type_counts) - self._seen
        self._seen |= fresh
        self.selected |= fresh & self._default_types()
        self.fill_targets()

    def fill_targets(self):
        t = self.tree
        items = list(self._all_items())
        open_ids = {i for i in items if t.item(i, "open")}
        closed = set(items) - open_ids
        top = t.yview()[0]
        t.delete(*t.get_children())
        for role, groups in self.owner.picker_tree():
            rid = t.insert("", tk.END, iid=f"role\x1f{role}", text=role,
                           open=f"role\x1f{role}" not in closed)
            for group, ships in groups:
                gid = t.insert(rid, tk.END, iid=f"group\x1f{group}", text=group,
                               open=f"group\x1f{group}" in open_ids)
                for ship, n in ships:
                    t.insert(gid, tk.END, iid=f"type\x1f{ship}", text=ship, values=(n,))
        self.refresh_checks()
        t.yview_moveto(top)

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

    def _changed_by_fc(self):
        """His own change (ticks, module) spreads the list anew. What EVE answers
        later moves only the pilots who lost their target, and a pilot he types
        in moves nobody: he gets the best open target."""
        self.respread = True
        self.owner.recompute()

    def _toggle(self, iid):
        types = self._types_under(iid)
        if types and types <= self.selected:
            self.selected -= types
        else:
            self.selected |= types
        self.refresh_checks()
        self._changed_by_fc()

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
        self._changed_by_fc()

    # -- module choice ------------------------------------------------------
    def fill_kinds(self):
        counts = ia.kind_counts(self.owner.roster, self.mode)
        chosen = self._kind_chosen
        if chosen and chosen not in {k for k, _ in counts}:
            counts.append((chosen, 0))      # nobody carries it now: say so, keep it
        self.kind_keys = [k for k, _ in counts]
        labels = [f"{ia.kind_label(k, long=True)} ({n})" for k, n in counts]
        self.kind_box.configure(values=labels)
        # Default: the module most of the fleet carries (counts[1]); the
        # "any" entry when the fleet carries none of this mode's modules.
        if chosen:
            idx = self.kind_keys.index(chosen)
        else:
            idx = 1 if len(counts) > 1 else 0
        if labels:
            self.kind_box.current(idx)

    def _on_kind_selected(self, _e=None):
        self._kind_chosen = self.kind_key()
        self._changed_by_fc()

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

    def assign(self, roster, hostiles, record: ia.SendRecord) -> ia.Result:
        """This list now. A new window starts from what was mailed already."""
        plan = self.plan()
        roster = roster + ia.manual_friendlies(plan.extra_pilots, plan.kind, self.owner.ids)
        mailed = record.pairs.get(plan.title) or {}
        # Under another title (the fleet is read now) what was mailed comes first.
        earlier = ({**mailed, **self.pairs} if plan.title == self._title
                   else {**self.pairs, **mailed})
        self._title = plan.title
        keep = {} if self.respread else {f: record.key_now(t) for f, t in earlier.items()}
        result = ia.assign(plan, roster, hostiles, keep=keep)
        if roster:                       # else nobody yet, or EVE gave no names
            self.respread = False
            self.pairs = {**keep, **{a.friendly.key: a.target.key
                                     for a in result.assignments}}
        return result

    def show_result(self, result: ia.Result):
        self.result = result
        if not result.stuck:
            self.spread_btn.pack_forget()
        elif not self.spread_btn.winfo_manager():
            self.spread_btn.pack(side=tk.RIGHT)
        r = self.results
        rows = [(a.friendly.name, a.target.name, a.target.ship) for a in result.assignments]
        if rows != self._rows:           # else keep the FC's place in the list
            self._rows = rows
            r.delete(*r.get_children())
            for row in rows:
                r.insert("", tk.END, values=row)
        notes = list(result.notes)
        if result.unassigned:
            notes.append(f"{len(result.unassigned)} pilot(s) left over: no targets.")
        owner = self.owner
        if not owner.hostiles:
            notes.append("No targets: tick the box above to include the pilots not "
                         "identified yet." if owner.unknown_left else
                         "Nobody left to assign: everyone in this capture is friendly "
                         "or in your fleet.")
        elif not result.targets:
            notes.append("No targets: tick some on the left.")
        notes += ia.carry_notes(result.plan.kind, owner.cover,
                                has_fleet=bool(owner.roster),
                                nobody=bool(result.targets) and not result.assignments)
        self.notes.config(text="\n".join(notes))

    def tab_text(self, index: int) -> str:
        r = self.result
        pct = f" {r.cover_pct}%" if r and r.targets else ""
        return f"{index}. {ia.MODE_LABEL[self.mode]}: {ia.kind_label(self.kind_key())}{pct}"


class AssignWindow:
    def __init__(self, parent: tk.Misc, *, title: str,
                 hostiles: Sequence[ia.Hostile], roster: Sequence[ia.Friendly],
                 fleet_note: str, actions: AssignActions, stamp: str = "",
                 unknown: Sequence[ia.Hostile] = (), own_names: Iterable[str] = (),
                 own_ids: Iterable[int] = (), doctrine_id: str = "",
                 blue: Sequence[ia.Hostile] = (), fleet_names: Iterable[str] = (),
                 fleet_ids: Iterable[int] = (), record: ia.SendRecord | None = None,
                 old_note: Callable[[], str] = str,
                 show_share: bool | None = None):
        self.actions = actions
        self.confirmed = list(hostiles)
        self.unknown = list(unknown)             # pilots not identified yet
        self.own_names = set(own_names)
        self.own_ids = set(own_ids)
        self.roster = list(roster)
        self.blue = list(blue)
        # Who is in the fleet, as far as known; a pull that EVE gave no names for
        # adds its ids and forgets no name.
        self._fleet_names = set(fleet_names) | {f.name for f in self.roster}
        self._fleet_ids = set(fleet_ids) | {f.char_id for f in self.roster}
        self.cover = ia.FitCover(doctrine_id=str(doctrine_id or ""))
        #: The FC's own pick in this window: a doctrine id or "" for none;
        #: None = nothing picked, follow the app's doctrine (the automatic one).
        self.doctrine_choice: str | None = None
        self._doctrine_ids: list[str] = []
        self._eval_seq = 0
        self._doctrine_due = False               # it changed during a running send
        self._old_note = old_note                # "" or the warning that it is old
        self.compact = False                     # a short window: see _on_resize
        self.stamp = stamp or time.strftime("%H:%M EVE", time.gmtime())
        self.hostiles: list[ia.Hostile] = []     # the targets now: see _build_targets
        self.unknown_left: list[ia.Hostile] = []
        self.type_counts: dict[str, int] = {}
        self._type_group: dict[str, str] = {}
        self._row_order: dict[tuple[str, str], int] = {}    # picker rows as first shown
        self.ids: dict[str, int] = {}
        self.tabs: list[_PlanTab] = []
        self.mails: list[ia.Mail] = []
        self.results: list[ia.Result] = []
        self.mail_results: list[tuple] = []      # (mail, its list's Result)
        self._queue = None
        self._recompute_after = None
        self._names_after = None
        #: What was mailed for this capture: shared with its earlier windows.
        self.record = record if record is not None else ia.SendRecord()
        self.record.typed = set()
        self._sent_mail_keys: set[tuple[str, str, tuple[int, ...]]] = self.record.sent
        self._unknown_mail_keys: dict[tuple[str, str, tuple[int, ...]], str] = \
            self.record.unknown
        self._in_flight_mails: list[ia.Mail] = []
        self._run_recorded_progress: bool = False
        self._begun = 0                          # mails the running queue has begun
        self._stop_for = ""                      # why FCTool stopped it
        self._spread_due = False                 # a picked doctrine: spread anew with it

        win = self.win = tk.Toplevel(parent)
        self.include_unknown = tk.BooleanVar(win, value=True)
        self._build_targets()
        win.title(title)
        win.configure(bg=BG_DARK)
        win.geometry("900x820")
        win.minsize(760, 600)
        win.protocol("WM_DELETE_WINDOW", self.close)
        # Back from the browser login: re-check the mail permission.
        win.bind("<FocusIn>", lambda e: self._render_send() if e.widget is win else None)
        win.bind("<Configure>", self._on_resize)
        self._show_share_init = show_share
        self._build(title, fleet_note)
        self._sync_unknown_box()
        self._sync_old()
        self._sync_doctrines()
        self.add_list("ewar")
        self.recompute_now()
        # Built and sized: open over the main window, not in Windows' cascade
        # corner. No grab -- a grab would deafen the FCPreview tiles.
        center_over(win, parent)
        self._watch_after = None
        if actions.doctrine_state is not None:
            self._doctrine_state = actions.doctrine_state()
            self._watch_after = win.after(DOCTRINE_POLL_MS, self._watch_doctrine)

    # -- who the targets are --------------------------------------------------
    def _friends(self) -> tuple[set[str], set[int]]:
        """``(names, character ids)`` nobody is ever sent against: the fleet,
        the user's characters, the blues and who is typed into "Also assign",
        whatever EVE says about them (most fleet mates are "neutral" to it)."""
        return (self.own_names | self._fleet_names | {b.name for b in self.blue}
                | self.record.typed,
                self.own_ids | self._fleet_ids | {b.char_id for b in self.blue})

    def _build_targets(self):
        """Confirmed hostiles, plus the unidentified pilots when ticked, without
        the FC's friends (:meth:`_friends`)."""
        names, ids = self._friends()
        confirmed = ia.without_pilots(self.confirmed, names, ids)
        self.unknown_left = ia.without_pilots(
            ia._dedupe(self.unknown), names | {h.name for h in confirmed}, ids)
        self.hostiles = confirmed + (
            self.unknown_left if self.include_unknown.get() else [])
        self.type_counts, self._type_group = {}, {}
        for h in self.hostiles:
            self.type_counts[h.ship] = self.type_counts.get(h.ship, 0) + 1
            self._type_group.setdefault(h.ship, h.group)

    def _on_include_unknown(self):
        for tab in self.tabs:
            tab.respread = True
        self._targets_changed()

    def _targets_changed(self):
        before = (self.type_counts, self._type_group)
        self._build_targets()
        self._stop_for_friends()
        self._sync_unknown_box()
        if (self.type_counts, self._type_group) != before:
            for tab in self.tabs:
                tab.targets_changed()
        self.recompute()

    def _sync_unknown_box(self):
        n = len(self.unknown_left)
        if not n:
            self.unknown_box.pack_forget()
            return
        self.unknown_box.config(text=(
            f"Include {n} pilots not identified yet (blues could be among them)"
            if n != 1 else "Include 1 pilot not identified yet (could be a blue)"))
        if not self.unknown_box.winfo_manager():
            self.unknown_box.pack(fill=tk.X, padx=4, pady=(0, 3))

    def set_hostiles(self, confirmed, unknown=(), *, title="", blue=()):
        """The capture's pilots changed (a name check finished). Ticks, module,
        extra pilots, doctrine and the tick box stay; so do a running send and
        the record of what was sent (``_mail_key``)."""
        if not self.exists():
            return
        self.confirmed, self.unknown, self.blue = list(confirmed), list(unknown), list(blue)
        if title:
            self.win.title(title)
            self.title_label.config(text="■ " + title)
        self._sync_old()
        self._targets_changed()

    # -- hostile picker data ------------------------------------------------
    def picker_tree(self):
        """``[(role, [(group, [(ship, n)])])]``: roles in role order, groups A-Z,
        most flown ships first. That is the order when the window opened: a row
        keeps its place whatever the counts do (it must not move under the
        mouse), and a new one goes to the end."""
        roles: dict[str, dict[str, list]] = {}
        for ship, n in self.type_counts.items():
            group = self._type_group.get(ship) or "Other"
            role = ia.role_of(group)
            roles.setdefault(role, {}).setdefault(group, []).append((ship, n))
        order = {r: i for i, r in enumerate(ia.ROLE_ORDER)}

        def placed(level, names):
            for name in names:
                self._row_order.setdefault((level, name), len(self._row_order))
            return sorted(names, key=lambda name: self._row_order[level, name])

        out = []
        for role in placed("role", sorted(roles, key=lambda r: (order.get(r, 99), r))):
            groups = []
            for group in placed("group", sorted(roles[role])):
                count = dict(roles[role][group])
                ships = placed("type", sorted(count, key=lambda s: (-count[s], s)))
                groups.append((group, [(s, count[s]) for s in ships]))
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
        self.title_label = tk.Label(head, text="■ " + title, font=FONT_B, fg=FG_ACCENT,
                                    bg=BG_PANEL, anchor="w")
        self.title_label.pack(fill=tk.X, padx=8, pady=(4, 0))
        self.old_label = tk.Label(head, text="", font=FONT_B, fg=FG_ORANGE, bg=BG_PANEL,
                                  anchor="w", justify=tk.LEFT)       # see _sync_old
        _wrap_to_width(self.old_label)
        self.fleet_label = tk.Label(head, text=fleet_note, font=FONT, fg=FG_TEXT,
                                    bg=BG_PANEL, anchor="w", justify=tk.LEFT,
                                    wraplength=700)
        self.fleet_label.pack(fill=tk.X, padx=8)
        _wrap_to_width(self.fleet_label)
        row = self.doctrine_row = tk.Frame(head, bg=BG_PANEL)
        row.pack(fill=tk.X, padx=8, pady=(1, 4))
        tk.Label(row, text="Doctrine:", font=FONT_B, fg=FG_ACCENT,
                 bg=BG_PANEL).pack(side=tk.LEFT)
        self.doctrine_box = ttk.Combobox(row, state="readonly", width=38, font=FONT,
                                         postcommand=self._sync_doctrines)
        self.doctrine_box.pack(side=tk.LEFT, padx=6)
        self.doctrine_box.bind("<<ComboboxSelected>>", self._on_doctrine_selected)
        self.refresh_btn = ttk.Button(row, text="Refresh fleet", style="Dark.TButton",
                                      command=self.refresh_fleet)
        self.refresh_btn.pack(side=tk.RIGHT)
        self.reason_label = tk.Label(row, text="", font=FONT, fg=FG_DIM, bg=BG_PANEL,
                                     anchor="w", justify=tk.LEFT)
        self.reason_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        _wrap_to_width(self.reason_label)
        self.warning_box = tk.Frame(head, bg=BG_PANEL)      # see _sync_warning
        self.warning_label = tk.Label(self.warning_box, text="", font=FONT, fg=FG_ORANGE,
                                      bg=BG_PANEL, anchor="w", justify=tk.LEFT)
        self.warning_label.pack(fill=tk.X)
        _wrap_to_width(self.warning_label)
        self.choice_row = tk.Frame(self.warning_box, bg=BG_PANEL)
        self.choice_btns: list[ttk.Button] = []
        self.unknown_box = tk.Checkbutton(
            head, variable=self.include_unknown, command=self._on_include_unknown,
            font=FONT, fg=FG_ORANGE, bg=BG_PANEL, activebackground=BG_PANEL,
            activeforeground=FG_ORANGE, selectcolor=BG_ENTRY, anchor="w", bd=0,
            highlightthickness=0)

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
        _wrap_to_width(self.status)
        brow = self._brow = tk.Frame(bottom, bg=BG_DARK)
        brow.pack(side=tk.BOTTOM, fill=tk.X)
        self.send_btn = tk.Button(brow, text="SEND", font=("Consolas", 11, "bold"),
                                  bg=SEND_BG, fg=FG_WHITE, activebackground=SEND_BG_ACTIVE,
                                  activeforeground=FG_WHITE, disabledforeground="#c8a0a0",
                                  relief=tk.FLAT, padx=14, pady=6, cursor="hand2",
                                  command=self.send)
        self.send_btn.pack(side=tk.RIGHT)
        self.cancel_btn = ttk.Button(brow, text="Stop sending", style="Dark.TButton",
                                     command=self.cancel_send)
        self._copy_btn = ttk.Button(brow, text="Copy mail text", style="Dark.TButton",
                                    command=self.copy_mails)
        self._copy_btn.pack(side=tk.LEFT)
        self.share_btn: ttk.Button | None = None
        self.auth_btn = ttk.Button(brow, text="Authorize EVE-mail…", style="Dark.TButton",
                                   command=self.authorize)
        self.auth_btn.pack(side=tk.LEFT, padx=6)
        self.sender_label = tk.Label(brow, text="", font=FONT, fg=FG_DIM, bg=BG_DARK)
        self.sender_label.pack(side=tk.LEFT, padx=6)
        self.set_share_visible(
            callable(self.actions.share)
            if self._show_share_init is None
            else bool(self._show_share_init)
        )
        # Someone already mailed as target who is a friend after all.
        self.mailed_label = tk.Label(bottom, text="", font=FONT_B, fg=FG_RED, bg=BG_DARK,
                                     anchor="w", justify=tk.LEFT)
        _wrap_to_width(self.mailed_label)
        pv = self.preview_box = tk.Frame(bottom, bg=BG_DARK)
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

    def _on_resize(self, e):
        """A short window gives the lists the room the mail preview can spare."""
        if e.widget is self.win and self.compact != (e.height < 760):
            self.compact = not self.compact
            self._size_preview()
            for tab in self.tabs:
                tab.set_compact(self.compact)

    def _size_preview(self):
        """The doctrine warning takes two rows: a short window gives them up here."""
        self.preview.config(height=9 if not self.compact else 2 if self.cover.warning else 4)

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
        self.names_changed()

    # -- fleet / names --------------------------------------------------------
    def refresh_fleet(self):
        self.refresh_btn.state(["disabled"])
        self.fleet_label.config(text="Pulling the fleet from ESI…", fg=FG_DIM)
        self.actions.pull_fleet(self._on_pulled)

    def _on_pulled(self, error=""):
        if not self.exists():
            return
        self.refresh_btn.state(["!disabled"])
        if error:
            self.fleet_label.config(text=error, fg=FG_ORANGE)
        else:
            self.evaluate()

    def evaluate(self, *, following=False):
        """The last fleet pull under this window's doctrine. Only the newest
        evaluation counts: an earlier one that ends later is dropped.
        ``following``: nobody asked in this window, the app's doctrine changed;
        that waits for the end of a running send."""
        self._eval_seq += 1
        seq = self._eval_seq

        def done(roster, note, cover=None):
            if seq != self._eval_seq:
                return
            if following and self._queue is not None:
                self._doctrine_due = True
                return
            self.set_roster(roster, note, cover)

        self.actions.evaluate(self.doctrine_choice, done)

    def set_roster(self, roster, note, cover=None):
        if not self.exists():
            return
        self.roster = list(roster or ())
        members = {f.char_id for f in self.roster} | set(cover.member_ids if cover else ())
        if self.roster:
            self._fleet_names, self._fleet_ids = {f.name for f in self.roster}, members
        else:                # EVE gave no names: the fleet is still the fleet
            self._fleet_ids |= members
        if cover is not None:
            self.cover = cover
            if self.doctrine_choice not in (None, cover.doctrine_id):
                self.doctrine_choice = None
                note = "That doctrine was deleted; using the active one. " + note
            if self._spread_due:
                self._spread_due = False
                for tab in self.tabs:
                    tab.respread = True
        self._sync_doctrines()
        self._sync_warning()
        self.fleet_label.config(
            text=note, fg=FG_TEXT if roster and not self.cover.nameless else FG_ORANGE)
        for tab in self.tabs:
            tab.fill_kinds()
        self._targets_changed()          # fleet members are never targets

    # -- doctrine (this window's own; the app's active one is never changed) --
    def _sync_doctrines(self):
        """Fill the drop-down and show the doctrine in use."""
        docs = [("", NO_DOCTRINE)] + list(self.actions.doctrines() or ())
        self._doctrine_ids = [d for d, _ in docs]
        self.doctrine_box.configure(values=[name or "(no name)" for _, name in docs])
        used = (self.cover.doctrine_id if self.doctrine_choice is None
                else self.doctrine_choice)
        if used in self._doctrine_ids:
            self.doctrine_box.current(self._doctrine_ids.index(used))
        else:
            self.doctrine_box.set(self.cover.doctrine or NO_DOCTRINE)

    def _on_doctrine_selected(self, _e=None):
        i = self.doctrine_box.current()
        self.doctrine_box.selection_clear()
        if 0 <= i < len(self._doctrine_ids):
            self.pick_doctrine(self._doctrine_ids[i])

    def pick_doctrine(self, doctrine_id: str):
        """The FC's pick, for this window only (drop-down or warning button)."""
        self.doctrine_choice = doctrine_id
        self._spread_due = True
        self._sync_doctrines()
        self.reason_label.config(text="(your pick)")
        self.evaluate()

    def _sync_warning(self):
        """Why this doctrine, and the warning when it does not fit the fleet."""
        cover = self.cover
        self.reason_label.config(text=f"({cover.reason})" if cover.reason else "")
        for btn in self.choice_btns:
            btn.destroy()
        self.choice_btns = []
        self._size_preview()
        if not cover.warning:
            self.warning_box.pack_forget()
            return
        self.warning_label.config(text=cover.warning + (" Use:" if cover.choices else ""))
        for doctrine_id, name in cover.choices:
            btn = ttk.Button(self.choice_row, text=_short(name or "(no name)"),
                             style="Dark.TButton",
                             command=lambda d=doctrine_id: self.pick_doctrine(d))
            btn.pack(side=tk.LEFT, padx=(0, 4))
            self.choice_btns.append(btn)
        if cover.choices:
            self.choice_row.pack(fill=tk.X, pady=(1, 0))
        else:
            self.choice_row.pack_forget()
        self.warning_box.pack(fill=tk.X, padx=8, pady=(0, 4), after=self.doctrine_row)

    def _sync_old(self):
        """The line that says the capture is old; its age grows while the window
        is open."""
        text = self._old_note()
        if text != self.old_label.cget("text"):
            self.old_label.config(text=text)
        if not text:
            self.old_label.pack_forget()
        elif not self.old_label.winfo_manager():
            self.old_label.pack(fill=tk.X, padx=8, after=self.title_label)

    def _watch_doctrine(self):
        """Every ``DOCTRINE_POLL_MS`` while the window is open. Looking at the
        state catches every way a doctrine can change (Fleet tab, composer,
        push, chat command, library edit) without a hook in each of them."""
        self._watch_after = self.win.after(DOCTRINE_POLL_MS, self._watch_doctrine)
        self._sync_old()
        state = self.actions.doctrine_state()
        if state == self._doctrine_state:
            return
        self._doctrine_state = state
        if self._queue is not None:
            self._doctrine_due = True            # applied by _on_done
        else:
            self.evaluate(following=True)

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
        self.record.typed = {n for t in self.tabs for n in t.extra_names()}
        self._targets_changed()          # a pilot to assign is never a target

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
            res = tab.assign(self.roster, self.hostiles, self.record)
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
        # AT2: Never clear _sent_mail_keys / _unknown_mail_keys: they outlive the window.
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
        if body == self.preview.get("1.0", "end-1c"):
            return           # name checks come in all the time: keep the reading place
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
        text = self.record.friends_text(
            {b.name for b in self.blue}, {b.char_id for b in self.blue},
            self.own_names | self._fleet_names, self.own_ids | self._fleet_ids)
        self.mailed_label.config(text=text)
        if not text:
            self.mailed_label.pack_forget()
        elif not self.mailed_label.winfo_manager():
            self.mailed_label.pack(side=tk.BOTTOM, fill=tk.X, before=self.preview_box)

    # -- actions --------------------------------------------------------------
    def set_status(self, text, color=FG_DIM):
        try:
            self.status.config(text=text, fg=color)
        except tk.TclError:
            pass

    def set_share_visible(self, visible: bool) -> None:
        if not self.exists():
            return
        try:
            if visible and callable(self.actions.share):
                if self.share_btn is None:
                    self.share_btn = ttk.Button(
                        self._brow, text="Share", style="Dark.TButton",
                        command=self.share_capture,
                    )
                if not self.share_btn.winfo_manager():
                    self.share_btn.pack(side=tk.LEFT, padx=(6, 0), after=self._copy_btn)
                self.share_btn.state(["!disabled"])
            elif self.share_btn is not None and self.share_btn.winfo_manager():
                self.share_btn.pack_forget()
        except tk.TclError:
            pass

    def share_capture(self) -> None:
        if not callable(self.actions.share):
            return
        if self.share_btn is not None:
            try:
                self.share_btn.state(["disabled"])
            except tk.TclError:
                pass
        self.set_status("Sharing with room…", FG_DIM)

        def _done(ok: bool, msg: str) -> None:
            if not self.exists():
                return
            if self.share_btn is not None and self.share_btn.winfo_manager():
                try:
                    self.share_btn.state(["!disabled"])
                except tk.TclError:
                    pass
            self.set_status(msg, FG_GREEN if ok else FG_ORANGE)

        self.actions.share(_done)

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
        if self.record.busy:
            self.set_status("The window you closed is still finishing an evemail for this "
                            "capture. Try again in a moment.", FG_ORANGE)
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
        open_keys = {h.key for h in self.unknown_left}
        targets = {a.target.key for m in to_send for a in m.assignments}
        if targets & open_keys:
            msg += (f"\n\nWARNING: {len(targets & open_keys)} of {len(targets)} targets are "
                    "not identified yet: blues could be among them.")
        again = ia.second_mail_text(to_send, self.record)
        if again:
            msg += "\n\n" + again
        if self.cover.nameless:
            msg += (f"\n\nEVE gave no name for {self.cover.nameless} of your fleet: they "
                    "could be among the targets.")
        missing = sorted({n for m in to_send for n in m.missing_ids})
        if missing:
            msg += f"\n\nNot reachable (no character id): {', '.join(missing)}"
        if not messagebox.askyesno("Send evemails", msg, parent=self.win):
            return
        self.recompute_now()     # with what came in while the question was open
        now = {_mail_key(m) for m in self.mails}
        if any(_mail_key(m) not in now for m in to_send):
            # a name check finished while the question was open
            self.set_status("The doctrine or the targets changed just now. Check the "
                            "lists, then press SEND again.", FG_ORANGE)
            return
        self._in_flight_mails = [m for m in to_send if getattr(m, "recipients", None)]
        self._run_recorded_progress = False
        self._begun, self._stop_for = 0, ""
        self.record.busy = True
        q = self.actions.send(list(to_send), self._on_progress, self._on_done)
        if q is None:
            self.record.busy = False
            self._in_flight_mails = []
            return
        self._queue = q
        self.cancel_btn.pack(side=tk.RIGHT, padx=6)
        self._render_send()

    def cancel_send(self):
        if self._queue is not None:
            self._queue.cancel()
            self.set_status("Stopping after the current mail…", FG_ORANGE)

    def _stop_for_friends(self):
        """Stop the running queue before its next mail when one that has not gone
        out names a friend as target. What to do with the rest is up to the FC."""
        if self._queue is None or self._stop_for:
            return
        waiting = [a.target for m in self._in_flight_mails[self._begun:]
                   for a in m.assignments]
        friends = self.record.now_among(*self._friends(), waiting)
        if friends:
            how = ("blue, in your fleet or in 'Also assign'"
                   if self.record.now_among(self.record.typed, (), waiting)
                   else "blue or in your fleet")
            self._stop_for = f"{ia.names_text(friends)} turned out {how}"
            self._queue.cancel()
            self.set_status(f"Stopping: {self._stop_for}.", FG_RED)

    def _on_progress(self, index, total, outcome, message):
        # A mail that waits for a retry has not gone out: a stop still holds it.
        self._begun = index if outcome is not None or str(message).startswith(
            "Sending ") else index - 1
        if outcome is not None and 1 <= index <= len(self._in_flight_mails):
            self._run_recorded_progress = True
            m = self._in_flight_mails[index - 1]
            k = _mail_key(m)
            if outcome.ok:
                self._sent_mail_keys.add(k)
                self._unknown_mail_keys.pop(k, None)
                self.record.add(m, certain=True)
            elif _is_ambiguous_outcome(outcome):
                self._unknown_mail_keys[k] = str(m.subject)
                self.record.add(m, certain=False)
            else:
                self._unknown_mail_keys.pop(k, None)
        if not self.exists():
            return
        if self._stop_for:
            return               # the reason stays until the final report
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
        ours = {_mail_key(m): m for m in self._in_flight_mails}    # the queue has copies
        for m, o in (failed or ()):
            k = _mail_key(m)
            failed_keys.add(k)
            if _is_ambiguous_outcome(o):
                self._unknown_mail_keys[k] = str(getattr(m, "subject", "") or "")
                self.record.add(ours.get(k, m), certain=False)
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
                    self.record.add(m, certain=True)
                    marked += 1
        total = len(self._in_flight_mails)
        self._in_flight_mails = []
        self._queue = None
        self.record.busy = False
        halted, self._stop_for = self._stop_for if stopped else "", ""
        if not self.exists():
            return
        self.cancel_btn.pack_forget()
        self._render_send()
        bits = [f"{sent} evemail(s) sent"]
        if halted:
            bits = [f"Stopped, {halted}: {sent} of {total} evemail(s) went out. Check the "
                    "lists before you press SEND again"]
        if failed:
            bits.append(f"{len(failed)} failed (" + "; ".join(
                f"{m.subject}: {o.status} {o.detail}"[:120] for m, o in failed[:3]) + ")")
        if self._unknown_mail_keys:
            unk_names = ", ".join(self._unknown_mail_keys.values())
            bits.append(f"unknown result (not retried automatically): {unk_names}")
        if stopped and not halted:
            bits.append("stopped before the rest")
        if isinstance(paid, int) and paid > 0:
            bits.append(f"{paid:,} ISK CSPA paid")
        self.set_status(". ".join(bits) + ".", FG_RED if halted else
                        FG_GREEN if not failed and not stopped else FG_ORANGE)
        if self._doctrine_due:
            self._doctrine_due = False
            self.evaluate(following=True)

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
        self.record.typed = set()
        try:
            for timer in (self._watch_after, self._names_after, self._recompute_after):
                if timer is not None:
                    self.win.after_cancel(timer)
            self.win.destroy()
        except tk.TclError:
            pass
