"""FCTool's "Fleet Intel" section at the top of the Intelligence tab (FCTool only).

One list for everything that comes in: hub reports, quick reports, scout
captures, and the FC's own captures and scans. One row per REPORT, newest
first; a capture's row opens to its pilots. A capture is listed once, however
it arrived (own capture, ``scout_episode``, inside an ``intel_report``) and
whether or not its report is still there.

Data: ``hub_intel_reports.FleetIntelReportStore`` (reports) and the two capture
lists (``_intelflow_all_episodes``). :func:`build_rows` turns them into rows
without Tk, :class:`FleetIntelList` shows them, and :class:`FleetIntelMixin` (a
base of ``IntelAssignMixin``) makes the shared capture code of
``intel_flow_wiring`` work on this list instead of its own drawer, which
FCPilot keeps. FCPilot must NEVER import this module.
"""
from __future__ import annotations

import logging
import math
import time
import tkinter as tk
from dataclasses import dataclass
from tkinter import ttk
from typing import Any, Callable, Iterable

import hub_intel_reports as hir
from app_log import exc_where
from intel_flow_wiring import _row_ep, _row_key, _visible_rows, is_open
from ui_theme import (BG_ENTRY, BG_PANEL, BORDER_COLOR, FG_ACCENT, FG_DIM, FG_GREEN,
                      FG_ORANGE, FG_RED, FG_TEXT, FG_YELLOW)

log = logging.getLogger(__name__)

TITLE = "Fleet Intel"
ROWS = 6                        # height of the list: the live feeds below need their room
DETAIL_MAX_LINES = 8
REFRESH_COALESCE_MS = 80
AGE_REFRESH_MS = 15_000
OWN = "You"


@dataclass
class IntelRow:
    iid: str                    # "ep:<capture id>", or "r:<report>" without a capture
    ts: float
    system: str
    scout: str                  # OWN for the FC's own
    kinds: tuple[str, ...]      # "Local" / "D-scan" / "Capture" / "Manual"
    summary: str
    tag: str
    ep_id: str = ""             # the capture this row stands for
    ep: Any = None              # ...when it is on this PC
    report: Any = None
    parts: dict[str, Any] | None = None     # hub_intel_reports.summarize_report
    keys: tuple = ()            # every stored report the row stands for
    pilots: tuple = ()          # (row id, text, values, tags) of the rows under it
    old: tuple[str, float] | None = None    # hub_intel_reports.old_capture: sent late

    @property
    def seen(self) -> float:
        """When what it says was seen; ``ts`` is when it came in."""
        return self.old[1] if self.old else self.ts


def age_text(ts: float, now: float) -> str:
    return f"{int((now - ts) // 86400)} d" if now - ts >= 172_800 else hir.format_age(ts, now)


def _n(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def capture_text(ep: Any, checking: bool = False) -> str:
    """One capture's Summary cell. ``checking``: EVE is being asked now."""
    if ep.status == "processing":
        return f"reading {_n(ep.captures, 'image')}…"
    if ep.status == "failed":
        return "could not be read" + (f": {ep.note}" if ep.note else "")
    if not ep.pilots:
        return f"{_n(len(ep.unnamed), 'ship')}, no names" if ep.unnamed else "no pilots read"
    if checking and not any(p.standing for p in ep.pilots):
        return f"{_n(len(ep.pilots), 'pilot')}, checking names…"
    return hir.episode_counts_text(ep) + (
        f", {len(ep.unnamed)} without a name" if ep.unnamed else "")


def _pilot_rows(ep: Any, blues: bool) -> tuple:
    """The rows under a capture. A row id numbers the pilot by its place in
    ``ep.pilots``, not in the filtered list (``_intelflow_row_pilot``)."""
    out = []
    for i, p in enumerate(ep.pilots):
        if not blues and p.standing == "friendly":
            continue
        tag = ("friendly" if p.standing == "friendly"
               else "unresolved" if p.uncertain else "pilot")
        out.append((f"p:{_row_ep(ep.id)}:{i}:{p.name}", p.name + ("?" if p.uncertain else ""),
                    (p.ship, p.group, hir.standing_word(p.standing), ""), (tag,)))
    for j, hull in enumerate(ep.unnamed):
        out.append((f"u:{_row_ep(ep.id)}:{j}", "(no readable name)", (hull, "", "?", ""),
                    ("unresolved",)))
    return tuple(out)


def _report_text(rep: Any, parts: dict[str, Any] | None) -> tuple[tuple[str, ...], list[str]]:
    """``(kinds, texts)`` of a report's parts, its capture left out."""
    if parts is None:                                       # quick report: typed or pasted
        return (("Local" if rep.kind == "paste" else "Manual",),
                [hir.sanitize_single_line(rep.summary, 240)])
    kinds, texts = [], []
    if parts["local"]:
        kinds.append("Local")
        texts.append(f"{_n(parts['local']['total'], 'pilot')}: "
                     + hir.format_local_short(parts["local"]))
    if parts["dscan"]:
        kinds.append("D-scan")
        total, short = parts["dscan"]["total_ships"], hir.format_dscan_short(parts["dscan"])
        texts.append(f"{_n(total, 'ship')}: {short}" if total
                     else "no ships" if short == "-" else short)
    return tuple(kinds), texts


def build_rows(store: Any, episodes: Iterable[Any], now: float, *, blues: bool,
               parts_of: Callable[[Any], dict[str, Any]],
               on_bad: Callable[[str, BaseException], None],
               checking: Iterable[str] = ()) -> list[IntelRow]:
    """Every report and capture as rows, newest first. ``parts_of(report)``:
    its Local / D-scan summary; ``checking``: the captures whose names are
    being looked up. One that cannot be shown is left out and
    reported to ``on_bad(row id, error)``: it must not take the list with it."""
    eps: dict[str, Any] = {}
    for ep in episodes:
        if ep.id in eps:
            on_bad(f"ep:{ep.id}", ValueError("duplicate id"))
        else:
            eps[ep.id] = ep
    rows: dict[str, IntelRow] = {}

    def lead(old):
        return f"{hir.captured_text(old, now)}: " if old else ""

    def add_capture(ep, scout, system):
        row = IntelRow(f"ep:{ep.id}", 0.0, system, scout, ("Capture",),
                       capture_text(ep, ep.id in checking),
                       ep.status if ep.status in ("processing", "failed") else "episode",
                       ep.id, ep, pilots=_pilot_rows(ep, blues))
        ts = float(ep.created or 0.0)
        row.ts = ts if math.isfinite(ts) else 0.0
        row.old = hir.old_capture(ep.note, row.ts) if ep.status == "ready" else None
        row.summary = lead(row.old) + row.summary
        return row

    # Structured reports first, newest first: a capture that also has a row of
    # its own, or came in an older report too, is shown by the newest one.
    for rep in sorted(store.list_reports(now), key=lambda r: (r.kind == "episode", -r.ts)):
        iid = f"r:{hir.dismiss_id(rep.key)}"
        try:
            structured, own = rep.kind == "intel_report", rep.kind == "episode"
            parts = parts_of(rep) if structured else None
            raw = rep.extra.get("capture") if structured else None
            raw = raw if hir._has_capture(raw) else None
            ep_id = hir._capture_id(raw) if raw else str(rep.extra.get("episode_id") or "")
            kinds, texts = ((), []) if own else _report_text(rep, parts)
            note = parts["note"] if parts else ""
            if raw and (raw.get("deleted") or (
                    ep_id in eps and not hir.same_scout(eps[ep_id], rep.scout))):
                # Deleted here: only the report is left (the scout may have sent
                # the capture again since: that one is new). Or another scout's
                # capture has this id: this one never came in on its own.
                ep_id = ""
                raw = None if raw.get("deleted") and (kinds or note) else raw
            shown = rows.get(f"ep:{ep_id}") if ep_id else None
            if shown is not None:
                if not kinds and not note:
                    shown.keys += (rep.key,)
                    continue
                raw, ep_id = None, ""
            ep = eps.get(ep_id)
            scout, system = rep.scout, rep.system
            tag, pilots, old = "report", (), None
            if ep is not None:
                cap = add_capture(ep, "", "")
                tag, pilots, old = cap.tag, cap.pilots, cap.old
                system = system or hir.split_source(ep.source)[2]
                texts.append(cap.summary)
            elif raw:
                old = hir.old_capture(raw.get("note"), rep.ts)
                texts.append(lead(old) + hir._capture_size(hir._summarize_capture(raw))
                             + ", names not checked")
                tag = "away"
            elif own:
                old = hir.old_capture(getattr(rep.extra.get("episode"), "note", ""), rep.ts)
                texts.append(lead(old) + rep.summary.removeprefix("Capture, "))
                tag = "away"
            old = None if kinds else old        # its Local or D-scan is as new as it says
            if raw or own:
                kinds += ("Capture",)
            if parts and parts["incomplete"]:
                texts.append("[partial]")
            if note:
                texts.append(note)
            iid = f"ep:{ep_id}" if ep_id else iid
            rows[iid] = IntelRow(iid, rep.ts, system, scout, kinds or ("Manual",),
                                 " · ".join(t for t in texts if t) or "no details", tag,
                                 ep_id, ep, rep, parts, (rep.key,), pilots, old)
            if raw and parts is not None:
                parts["capture"] = hir._summarize_capture(raw, ep)
        except Exception as exc:
            on_bad(iid, exc)
    for ep_id, ep in eps.items():
        iid = f"ep:{ep_id}"
        if iid not in rows:
            try:
                scout, _where, system = hir.split_source(ep.source)
                rows[iid] = add_capture(ep, scout or OWN, system)
            except Exception as exc:
                on_bad(iid, exc)
    return sorted(rows.values(), key=lambda r: -r.ts)


def detail_text(row: IntelRow, now: float) -> str:
    """The whole report in plain text."""
    ep = row.ep
    if ep is not None and ep.status != "ready":
        return row.summary
    parts = row.parts
    if parts is None and ep is not None:
        parts = {"capture": hir._summarize_capture({"id": ep.id}, ep)}
    if parts is None:
        return hir.sanitize_plain_text(row.report.full_text(), hir.DETAIL_MAX_LEN)
    text = hir.format_full_detail_text(parts, now=now, include_headline=False) or row.summary
    if ep is not None:
        where = hir.split_source(ep.source)[1]
        bits = [_n(ep.captures, "image")] if ep.captures else []
        bits += [hir.sanitize_single_line(b, 160) for b in (where, ep.note) if b]
        if bits:
            text += "\n\nCapture: " + ", ".join(bits)
    return text


class FleetIntelList:
    """The section's widgets. ``host`` is the app (:class:`FleetIntelMixin`)."""

    def __init__(self, parent: tk.Misc, host: Any) -> None:
        self.host = host
        self.store = host._hub_get_intel_reports_store()
        self.rows: dict[str, IntelRow] = {}
        self._drawn: dict[str, tuple] = {}      # row id -> what the tree shows of it
        self._parts: dict[tuple, tuple] = {}    # report key -> (report, signature, parts)
        self._ctx: dict[str, Any] | None = None     # sets frozen, names casefolded
        self._bad: set[str] = set()
        self._detail_for: tuple[str, str] = ("", "")
        self._said = ""                         # a status about the selected row
        self._sel = ""
        self._after: dict[str, str | None] = {"refresh": None, "age": None}
        self._build(parent)

    # -- widgets ---------------------------------------------------------------
    def _build(self, parent: tk.Misc) -> None:
        from screen_capture import FULLSCREEN_TIP
        from ui_helpers import attach_tooltip
        host = self.host
        self.frame = tk.Frame(parent, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
                              highlightbackground=BORDER_COLOR, highlightthickness=1)
        self.frame.pack(fill=tk.X, padx=10, pady=(0, 5))
        head = tk.Frame(self.frame, bg=BG_PANEL)
        head.pack(fill=tk.X, padx=10, pady=4)
        toggle = host._intelflow_toggle = tk.Label(
            head, text=f"▼ {TITLE}", font=("Consolas", 10, "bold"), fg=FG_ACCENT,
            bg=BG_PANEL, cursor="hand2")
        toggle.pack(side=tk.LEFT)
        toggle.bind("<Button-1>", lambda e: host._intelflow_toggle_body())
        ttk.Button(head, text="Advanced Capture", style="Dark.TButton",
                   command=host._ovscan_open).pack(side=tk.RIGHT)
        quick = ttk.Button(head, text="Quick Capture", style="Dark.TButton",
                           command=lambda: host._intelflow_open_popup())
        quick.pack(side=tk.RIGHT, padx=(0, 6))
        attach_tooltip(quick, FULLSCREEN_TIP)
        # Packed last with width=1: it takes only the room that is left and
        # never widens the row (_intelflow_fit_status cuts the text to it).
        lbl = host._intelflow_status_lbl = tk.Label(
            head, text="", width=1, font=("Consolas", 9), fg=FG_DIM, bg=BG_PANEL,
            anchor="w")
        lbl.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(12, 6))
        attach_tooltip(lbl, "")
        lbl.bind("<Configure>", lambda e: host._intelflow_fit_status(), add="+")

        body = host._intelflow_body = tk.Frame(self.frame, bg=BG_PANEL)
        body.pack(fill=tk.X, padx=10, pady=(0, 6))
        self._content = tk.Frame(body, bg=BG_PANEL)     # packed while there is a row
        wrap = tk.Frame(self._content, bg=BG_PANEL)
        wrap.pack(fill=tk.X)
        tree = self.tree = host._intelflow_tree = ttk.Treeview(
            wrap, columns=("system", "scout", "type", "summary"), height=ROWS,
            style="Dark.Treeview", selectmode="browse")
        for col, text, width, least, grow in (
                ("#0", "When / pilot", 150, 100, False),
                ("system", "System / ship", 104, 70, False),
                ("scout", "From / class", 120, 70, False),
                ("type", "Type / standing", 116, 70, False),
                ("summary", "Summary", 160, 120, True)):     # 650 in all: fits 780 px
            tree.heading(col, text=text, anchor="w")
            tree.column(col, width=width, minwidth=least, stretch=grow, anchor="w")
        bar = ttk.Scrollbar(wrap, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=bar.set)
        bar.pack(side=tk.RIGHT, fill=tk.Y)
        tree.pack(side=tk.LEFT, fill=tk.X, expand=True)
        for tag, color in (("episode", FG_ACCENT), ("report", FG_TEXT), ("away", FG_DIM),
                           ("failed", FG_RED), ("processing", FG_YELLOW),
                           ("unresolved", FG_YELLOW), ("friendly", FG_DIM)):
            tree.tag_configure(tag, foreground=color)
        tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())
        tree.bind("<Double-1>", host._intelflow_on_double)
        tree.bind("<Button-3>", host._intelflow_on_menu)
        tree.bind("<Delete>", lambda e: host._intelflow_delete())

        btns = self._btns_bar = tk.Frame(self._content, bg=BG_PANEL)
        btns.pack(fill=tk.X, pady=(4, 0))
        self.buttons: dict[str, ttk.Button] = {}
        self.share_btn: ttk.Button | None = None
        for text, style, cmd in (
                ("Assign EWAR / tackle…", "Green.TButton", self.assign),
                ("Check names again", "Dark.TButton", self.recheck),
                ("Show on map", "Dark.TButton", self.show_on_map),
                ("Copy", "Dark.TButton", self.copy),
                ("More ▾", "Dark.TButton", self._on_more)):
            btn = self.buttons[text] = ttk.Button(btns, text=text, style=style, command=cmd)
            btn.pack(side=tk.LEFT, padx=(0, 6))

        self.detail = tk.Frame(self._content, bg=BG_PANEL)      # packed for a selected row
        self._meta = tk.Label(self.detail, text="", font=("Consolas", 9, "bold"),
                              fg=FG_ACCENT, bg=BG_PANEL, anchor="w", justify=tk.LEFT)
        self._meta.pack(fill=tk.X, pady=(4, 2))
        self._meta.bind("<Configure>", lambda e: self._meta.configure(
            wraplength=max(260, e.width - 6)))
        box = tk.Frame(self.detail, bg=BG_PANEL)
        box.pack(fill=tk.X)
        self._text = tk.Text(box, height=2, width=1, font=("Consolas", 9), bg=BG_ENTRY,
                             fg=FG_TEXT, relief=tk.RIDGE, bd=1, wrap=tk.WORD,
                             state=tk.DISABLED)
        tbar = ttk.Scrollbar(box, orient=tk.VERTICAL, command=self._text.yview)
        self._text.configure(yscrollcommand=tbar.set)
        tbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._text.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.frame.bind("<Destroy>", self._on_destroy, add="+")

    # -- timers ----------------------------------------------------------------
    def _later(self, name: str, ms: int) -> None:
        def run():
            self._after[name] = None
            self.refresh()
        if self._after[name] is None:
            try:
                self._after[name] = self.frame.after(ms, run)
            except tk.TclError:
                pass

    def schedule_refresh(self) -> None:
        self._later("refresh", REFRESH_COALESCE_MS)

    def flush(self) -> None:
        """Draw now what waits for the next refresh: an action that takes the
        newest capture must know the one that just came in."""
        if self._after["refresh"] not in (None, "gone"):
            self.refresh()

    def _on_destroy(self, event: Any) -> None:
        if event.widget is self.frame:
            for aid in filter(None, self._after.values()):
                try:
                    self.frame.after_cancel(aid)
                except tk.TclError:
                    pass
            self._after = {"refresh": "gone", "age": "gone"}

    # -- rows ------------------------------------------------------------------
    def _parts_of(self, rep: Any) -> dict[str, Any]:
        rev, affs = self.store.affiliations()
        sig = hir.report_context_sig(rep, rev, self._ctx or {})
        was = self._parts.get(rep.key)
        if was is None or was[0] is not rep or was[1] != sig:
            was = self._parts[rep.key] = (rep, sig, hir.summarize_report(
                rep, affs, **(self._ctx or {})))
        return dict(was[2])

    def _on_bad(self, iid: str, exc: BaseException) -> None:
        if iid not in self._bad:
            self._bad.add(iid)
            log.warning("[intel] fleet intel row skipped: %s", exc_where(exc))

    def _read(self, now: float) -> list[IntelRow]:
        try:
            ctx = dict(self.host._hub_intel_merge_context())
            ctx["friendly_ids"] = frozenset(ctx.get("friendly_ids") or ())
            ctx["fleet_pilot_names"] = frozenset(
                str(n).strip().casefold() for n in ctx.get("fleet_pilot_names") or ())
        except Exception as exc:
            if self._ctx is None:
                log.warning("[intel] fleet intel standings not read: %s", exc_where(exc))
            ctx = {}
        self._ctx = ctx         # _parts_of counts again what a change in it touches
        rows = build_rows(self.store, self.host._intelflow_all_episodes(), now,
                          blues=self.host._intelflow_include_blues(),
                          parts_of=self._parts_of, on_bad=self._on_bad,
                          checking=getattr(self.host, "_intelflow_recheck_busy", ()))
        live = {k for r in rows for k in r.keys}
        self._parts = {k: v for k, v in self._parts.items() if k in live}
        return rows

    def _on_map(self, system: str) -> bool:
        return bool(system) and bool(self.host._hub_intel_system_info(system)[1])

    def refresh(self, select: str | None = None) -> None:
        """Bring the list up to date. Only what changed is touched, so the
        selection, the open captures and the scroll position stay. ``select``:
        open, select and show that capture."""
        tree, now = self.tree, time.time()
        try:
            rows = self._read(now)
            self._draw(rows, now, select)
        except Exception as exc:
            self._on_bad("", exc)
            return
        if rows:
            self._later("age", AGE_REFRESH_MS)
        if select and tree.exists(f"ep:{select}"):
            self.pick(f"ep:{select}", show_pilots=True)
        self._on_select()

    def _draw(self, rows: list[IntelRow], now: float, select: str | None) -> None:
        tree = self.tree
        before = [_row_key(i) for i in _visible_rows(tree)]
        top = round(tree.yview()[0] * len(before))
        selected = (tree.selection() or ("",))[0]
        old = self.rows.get(tree.parent(selected) or selected) if selected else None
        self.rows = {r.iid: r for r in rows}
        gone = [i for i in tree.get_children("") if i not in self.rows]
        if gone:
            tree.delete(*gone)
            for iid in gone:
                self._drawn.pop(iid, None)
        for at, row in enumerate(rows):
            system = hir.sanitize_single_line(row.system, 40)
            if system and not self._on_map(system):
                system += " *"
            cells = (age_text(row.ts, now),
                     (system or "-", hir.sanitize_single_line(row.scout, 40) or "-",
                      " + ".join(row.kinds), hir.sanitize_single_line(row.summary, 240)),
                     (row.tag,))
            was = self._drawn.get(row.iid)
            if was is None:
                tree.insert("", at, iid=row.iid, text=cells[0], values=cells[1], tags=cells[2])
            else:
                if tree.index(row.iid) != at:
                    tree.move(row.iid, "", at)
                if was[0] != cells:
                    tree.item(row.iid, text=cells[0], values=cells[1], tags=cells[2])
            if was is None or was[1] != row.pilots:
                tree.delete(*tree.get_children(row.iid))
                for iid, text, values, tags in row.pilots:
                    tree.insert(row.iid, "end", iid=iid, text=text, values=values, tags=tags)
            self._drawn[row.iid] = (cells, row.pilots)
        self._show_content()
        after = {_row_key(i): i for i in _visible_rows(tree)}
        if old is not None and not tree.selection():     # its pilots were drawn again
            if old.iid in self.rows:
                tree.selection_set(after.get(_row_key(selected), old.iid))
            elif old.ep_id and not select:      # it left by itself: _intelflow_selected says so
                self.host._intelflow_lost_sel = True
        # The row on top stays on top, or the next one still there. At the very
        # top the list stays there, so a new report is seen.
        keep = next((k for k in before[top:] if k in after), None) if top else None
        if keep is not None and list(after)[:top + 1] != before[:top + 1]:
            tree.update_idletasks()
            tree.yview_moveto(list(after).index(keep) / len(after))

    def _show_content(self) -> None:
        """No table and no buttons while there is nothing to list."""
        shown = bool(self._content.winfo_manager())
        if shown == bool(self.rows):
            return
        if shown:
            self._content.pack_forget()
            self.host._intelflow_body.configure(height=1)
        else:
            self._content.pack(fill=tk.X)
        self._resync()

    def _resync(self) -> None:
        resync = getattr(self.host, "_resync_scroll", None)
        if callable(resync):
            try:
                resync(getattr(self.host, "_sync_intel_scroll", None))
            except Exception:
                pass

    # -- selection -------------------------------------------------------------
    def selected(self) -> IntelRow | None:
        """The selected report; for a pilot, the one he is listed under."""
        try:
            iid = (self.tree.selection() or ("",))[0]
            return self.rows.get(self.tree.parent(iid) or iid) if iid else None
        except tk.TclError:
            return None

    def newest(self) -> IntelRow | None:
        """The capture used while nothing is selected."""
        for ep in self.host._intelflow_all_episodes():
            row = self.rows.get(f"ep:{ep.id}")
            if row is not None:
                return row
        return None

    def pick(self, iid: str, show_pilots: bool = False) -> None:
        if show_pilots:
            self.tree.item(iid, open=True)
        self.tree.selection_set(iid)
        self.tree.focus(iid)
        self.tree.see(iid)

    def select_system(self, name: str) -> bool:
        """A click on the map: show the newest report of that system."""
        want = str(name or "").strip().casefold()
        self.refresh()
        hits = [r for r in self.rows.values() if want and r.system.casefold() == want]
        # the newest first, a quick report last
        hits.sort(key=lambda r: (r.parts is None and not r.ep_id, -r.seen))
        if not hits:
            return False
        self.host._intelflow_toggle_body(expand=True)
        self.pick(hits[0].iid)
        self._on_select()
        return True

    def _on_select(self) -> None:
        row = self.selected()
        iid = row.iid if row else ""
        if iid != self._sel:
            self._sel = iid
            if iid:
                self.host._intelflow_lost_sel = False
            if self._said and self.host._intelflow_status_base[0] == self._said:
                self.host._intelflow_set_status("")     # it was about another row
            self._said = ""
        try:
            self._sync_buttons(row)
            self._show_detail(row)
        except tk.TclError:
            pass

    def say(self, text: str) -> None:
        self._said = text
        self.host._intelflow_set_status(text, FG_ORANGE)

    def can(self, row: IntelRow | None) -> dict[str, bool]:
        """Which actions apply to ``row`` (None = nothing selected)."""
        cap = row if row is not None else self.newest()
        ep = cap.ep if cap is not None else None
        ready = ep is not None and ep.status == "ready"
        return {
            "assign": cap is not None and bool(cap.ep_id),
            "recheck": ready and any(is_open(p) for p in ep.pilots),
            "map": row is not None and self._on_map(row.system),
            "copy": row is not None or ready,
            "export": ready,
            "mute": row is not None and self._mutable(row),
            "delete": row is not None,
        }

    def _mutable(self, row: IntelRow) -> bool:
        """The hub can mute the scouts in the room; not the FC, and not
        somebody whose chat link was read here."""
        rid = str(row.report.extra.get("report_id") or "") if row.report else ""
        return (bool(getattr(self.host, "_hub_room", None)) and row.scout not in ("", OWN)
                and not rid.startswith(("link-", "paste-", "fccap-", "fc-")))

    def _share_visible(self) -> bool:
        fn = getattr(self.host, "_hub_supports_fc_intel_share", None)
        if not callable(fn):
            return False
        try:
            return bool(fn())
        except Exception:
            return False

    def _shareable(self, row: IntelRow | None) -> bool:
        if row is None or row.scout != OWN or not self._share_visible():
            return False
        if row.ep is not None:
            own_store = getattr(self.host, "_intelflow_store", None)
            if own_store is None or own_store.get(row.ep_id) is None:
                return False
            return row.ep.status == "ready" and bool(row.ep.pilots or row.ep.unnamed)
        if row.report is not None and row.report.kind == "intel_report":
            extra = row.report.extra if isinstance(row.report.extra, dict) else {}
            return bool(extra.get("local_names")) or isinstance(extra.get("dscan"), dict)
        return False

    def sync_share_visibility(self) -> None:
        try:
            visible = self._share_visible()
            if visible:
                if self.share_btn is None:
                    self.share_btn = ttk.Button(
                        self._btns_bar, text="Share", style="Dark.TButton", command=self.share
                    )
                if not self.share_btn.winfo_manager():
                    self.share_btn.pack(side=tk.LEFT, padx=(0, 6), before=self.buttons["More ▾"])
                state = "normal" if self._shareable(self.selected()) else "disabled"
                if str(self.share_btn.cget("state")) != state:
                    self.share_btn.configure(state=state)
            elif self.share_btn is not None and self.share_btn.winfo_manager():
                self.share_btn.pack_forget()
        except tk.TclError:
            pass

    def _sync_buttons(self, row: IntelRow | None) -> None:
        can = self.can(row)
        for text, what in (("Assign EWAR / tackle…", "assign"),
                           ("Check names again", "recheck"), ("Show on map", "map"),
                           ("Copy", "copy")):
            state = "normal" if can[what] else "disabled"
            if str(self.buttons[text].cget("state")) != state:
                self.buttons[text].configure(state=state)
        self.sync_share_visibility()

    # -- detail ----------------------------------------------------------------
    def _merged(self, row: IntelRow) -> dict[str, Any]:
        """What only the per-system view knows: who else reported the system,
        and how its Local changed."""
        if (row.parts is None and not row.ep_id) or not row.system:
            return {}
        for m in self.store.merged_systems(**(self._ctx or {})):
            if str(m.get("system") or "").casefold() == row.system.casefold():
                return m
        return {}

    def _show_detail(self, row: IntelRow | None) -> None:
        if row is None:
            if self.detail.winfo_manager():
                self.detail.pack_forget()
                self._detail_for = ("", "")
                self._resync()
            return
        now = time.time()
        region, on_map = self.host._hub_intel_system_info(row.system) if row.system else ("", True)
        bits = [hir.sanitize_single_line(row.system, 60) or "Unknown system"]
        if region:
            bits.append(region)
        jumps = self.host._hub_intel_jumps(row.system) if row.system and on_map else None
        if not on_map:
            bits.append("not on map")
        elif jumps is not None:
            bits.append(_n(jumps, "jump"))
        bits += [("received " if row.old else "") + f"{age_text(row.ts, now)} ago",
                 "your own" if row.scout == OWN
                 else f"from {hir.sanitize_single_line(row.scout, 40)}"]
        merged = self._merged(row)
        others = [s for s in merged.get("confirmed_scouts") or ()
                  if s.casefold() != row.scout.casefold()]
        if others and abs(float(merged["ts"]) - row.seen) <= hir.CONFIRM_WINDOW_S:
            bits.append("also reported by " + ", ".join(
                hir.sanitize_single_line(s, 32) for s in others))
        if row.parts and row.parts["local"] and merged.get("local_ts") == row.ts:
            for key in ("prev_local_count", "prev_local_age_s"):
                row.parts[key] = merged.get(key)
        meta = " · ".join(bits)
        if self._meta.cget("text") != meta:
            self._meta.configure(text=meta)
        text = detail_text(row, now)
        if self._detail_for != (row.iid, text):         # else a reader keeps his place
            self._text.configure(state=tk.NORMAL)
            self._text.delete("1.0", tk.END)
            self._text.insert("1.0", text)
            self._text.configure(state=tk.DISABLED, height=min(
                DETAIL_MAX_LINES, max(2, text.count("\n") + 1)))
            self._detail_for = (row.iid, text)
        if not self.detail.winfo_manager():
            self.detail.pack(fill=tk.X)
            self._resync()

    # -- actions ---------------------------------------------------------------
    def _run(self, action: Callable[[], Any], done: str = "") -> None:
        """An action on a capture. With nothing selected it takes the newest
        one: then the status line names it, with ``done`` when the action
        itself says nothing."""
        host = self.host
        self.flush()
        row = None if self.selected() or getattr(host, "_intelflow_lost_sel", False) \
            else self.newest()
        if row is not None:
            where = f"{row.system}, " if row.system else ""
            host._fleet_intel_lead = (f"Newest capture ({where}{row.scout}, "
                                      f"{age_text(row.seen, time.time())}): ")
            host._fleet_intel_asked = (row.ep_id, host._fleet_intel_lead)
        else:
            host._fleet_intel_asked = ("", "")
        before = host._intelflow_status_base
        try:
            action()
            if row is not None and done and host._intelflow_status_base is before:
                host._intelflow_set_status(done)
        finally:
            host._fleet_intel_lead = ""

    def assign(self) -> None:
        self._run(self.host._intelflow_assign_open, "Assign is open.")

    def recheck(self) -> None:
        self._run(self.host._intelflow_recheck_selected)

    def export(self) -> None:
        self._run(self.host._intelflow_export)

    def copy(self) -> None:
        """A capture's pilots as a table; any other report as text."""
        row = self.selected()
        if row is None or row.ep is not None:
            self._run(self.host._intelflow_copy)
        else:
            self.copy_text()

    def copy_text(self) -> None:
        row = self.selected()
        if row is None:
            return
        head = " | ".join(p for p in (row.system, row.scout) if p)
        if self.host._ovscan_copy(f"{head}: {row.summary}\n{detail_text(row, time.time())}"):
            self.host._intelflow_set_status("Copied the report.", FG_GREEN)

    def show_on_map(self) -> None:
        row = self.selected()
        if row is not None and self._on_map(row.system):
            self.host._fleet_intel_show_on_map(row.system)

    def share(self) -> None:
        self.flush()
        row = self.selected()
        if not self._shareable(row):
            self.say("Select one of your own scans to share.")
            return
        fn = getattr(self.host, "_hub_share_intel_row", None)
        if not callable(fn):
            self.say("This hub does not support sharing FC intel scans.")
            return
        if self.share_btn is not None:
            try:
                self.share_btn.configure(state="disabled")
            except tk.TclError:
                pass
        self.host._intelflow_set_status("Sharing with room…")

        def _done(ok: bool, msg: str) -> None:
            self.sync_share_visibility()
            if not ok and msg:
                self.say(msg)

        fn(row=row, ep=row.ep, on_done=_done)

    def mute(self) -> None:
        row = self.selected()
        if row is not None and self._mutable(row):
            self.host._hub_toggle_mute(row.scout, True)
            self.host._intelflow_set_status(
                f"Muting {row.scout}. To undo it, use the Hub tab.")

    # -- menus -----------------------------------------------------------------
    def _more_items(self, menu: tk.Menu, can: dict[str, bool]) -> None:
        def add(label, cmd, on):
            menu.add_command(label=label, command=cmd, state="normal" if on else "disabled")
        host = self.host
        add("Export…", self.export, can["export"])
        add("Copy as text", self.copy_text, can["delete"])
        add("Mute sender", self.mute, can["mute"])
        menu.add_separator()
        menu.add_checkbutton(label="Include blues", variable=host._intelflow_blues,
                             command=host._intelflow_blues_changed)
        menu.add_checkbutton(label=f"'{host._fleet_intel_keyword()}' chat command (any channel)",
                             variable=host._intelflow_cmd_var,
                             command=host._intelflow_cmd_changed)
        menu.add_separator()
        add("Delete", host._intelflow_delete, can["delete"])

    def _menu(self) -> tk.Menu:
        old = getattr(self, "_menu_widget", None)
        if old is not None:
            old.destroy()
        self._menu_widget = tk.Menu(self.frame, tearoff=0, bg=BG_PANEL, fg=FG_TEXT,
                                    selectcolor=FG_TEXT, disabledforeground=FG_DIM)
        return self._menu_widget

    def more_menu(self) -> tk.Menu:
        menu = self._menu()
        self._more_items(menu, self.can(self.selected()))
        return menu

    def row_menu(self, iid: str) -> tk.Menu:
        """The menu of row ``iid`` ("" = below the rows), which gets selected."""
        if iid:
            self.tree.selection_set(iid)
            self._on_select()
        menu, can = self._menu(), self.can(self.selected())
        for label, cmd, what in (("Assign EWAR / tackle…", self.assign, "assign"),
                                 ("Check names again", self.recheck, "recheck"),
                                 ("Show on map", self.show_on_map, "map"),
                                 ("Copy", self.copy, "copy")):
            menu.add_command(label=label, command=cmd,
                             state="normal" if can[what] else "disabled")
        if self._share_visible():
            menu.add_command(label="Share", command=self.share,
                             state="normal" if self._shareable(self.selected()) else "disabled")
        if iid.startswith("p:"):
            menu.add_command(label="Fix this name…",
                             command=lambda: self.host._intelflow_rename(iid))
        menu.add_separator()
        self._more_items(menu, can)
        return menu

    @staticmethod
    def _popup(menu: tk.Menu, x: int, y: int) -> None:
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _on_more(self) -> None:
        btn = self.buttons["More ▾"]
        self._popup(self.more_menu(), btn.winfo_rootx(), btn.winfo_rooty() + btn.winfo_height())


class FleetIntelMixin:
    """The shared capture code (``intel_flow_wiring.IntelFlowMixin``) on the
    Fleet Intel list. Before the list is built everything goes to ``super()``."""

    _fleet_intel: FleetIntelList | None = None
    _fleet_intel_lead = ""          # "Newest capture (…): " while an action runs on it
    _fleet_intel_asked = ("", "")   # (capture id, lead) of the last such action

    def _fleet_intel_keyword(self) -> str:
        return str(self._ovscan_cfg().get("intel_keyword") or "intel").strip() or "intel"

    def _fleet_intel_build(self, parent) -> None:
        self._intelflow_ensure_state()
        cfg = self._ovscan_cfg()
        self._intelflow_cmd_var = tk.BooleanVar(value=bool(cfg.get("intel_command")))
        self._intelflow_blues = tk.BooleanVar(value=bool(cfg.get("episodes_include_friendly")))
        self._hub_get_intel_reports_store().episode_fn = self._intelflow_assign_episode
        self._fleet_intel = self._hub_intel_reports_panel = FleetIntelList(parent, self)
        self._fleet_intel.refresh()
        self._hub_push_intel_markers_to_map()
        # A save-blocked store always loads EMPTY, and only when a saved file
        # EXISTS: the hint must not say "No captures yet" then.
        blocked = self._intelflow_save_blocked()
        if blocked or not self._fleet_intel.newest():
            lead = "Saved captures not loaded." if blocked else "No captures yet."
            self._intelflow_set_status(
                f"{lead} Type {self._fleet_intel_keyword()!r} in any EVE chat channel (or "
                "press Quick Capture), pick the overview area once, Capture, Done.")

    def _fleet_intel_show_on_map(self, system: str) -> None:
        try:
            self._select_map_tab()
            self.map_tab.focus_system(system)
        except Exception as exc:
            log.warning("[intel] show on map failed: %s", exc_where(exc))

    # -- the shared panel's hooks ----------------------------------------------
    def _intelflow_render(self, select=None):
        if self._fleet_intel is None:
            return super()._intelflow_render(select)
        self._fleet_intel.refresh(select)

    def _intelflow_toggle_body(self, expand=None):
        super()._intelflow_toggle_body(expand)
        if self._fleet_intel is not None:
            try:
                mark = "▼" if self._intelflow_body.winfo_manager() else "▶"
            except tk.TclError:
                mark = "▶"
            self._intelflow_toggle.config(text=f"{mark} {TITLE}")

    def _intelflow_set_status(self, text, color=FG_DIM):
        super()._intelflow_set_status(self._fleet_intel_lead + str(text or ""), color)

    def _intelflow_all_episodes(self):
        """The newest first: one sent late counts from when it was taken."""
        def seen(ep):
            try:
                ts = float(ep.created or 0.0)
            except (TypeError, ValueError):     # its row is left out (build_rows)
                ts = 0.0
            ts = ts if math.isfinite(ts) else 0.0
            old = hir.old_capture(ep.note, ts)
            return old[1] if old else ts
        return sorted(super()._intelflow_all_episodes(), key=seen, reverse=True)

    def _intelflow_counts_text(self, ep):
        return hir.episode_counts_text(ep)

    def _intelflow_taken(self, ep):
        """One sent late shows its own time in an export, not when it came in."""
        old = hir.old_capture(ep.note, ep.created)
        if old is None:
            return ep.created
        # its note has the EVE clock time, and an age in whole hours or days; a PC
        # clock can be off: the nearest such time, while the age is in hours
        later = (int(old[0][:2]) * 3600 + int(old[0][3:]) * 60 - old[1]) % 86400
        off = 43_200 if ep.created - old[1] < 172_800 else 900
        return min(old[1] + later - (86400 if later > off else 0), ep.created)

    def _intelflow_source_text(self, ep):
        old = hir.old_capture(ep.note, ep.created)
        return hir.source_text(ep.source) + (f" (captured {old[0]} EVE time, sent later)"
                                             if old else "")

    def _intelflow_recheck_done(self, ep_id, asked, res, manual):
        if manual and ep_id == self._fleet_intel_asked[0]:
            self._fleet_intel_lead = self._fleet_intel_asked[1]
        try:
            super()._intelflow_recheck_done(ep_id, asked, res, manual)
        finally:
            self._fleet_intel_lead = ""

    def _intelflow_selected_episode_id(self):
        if self._fleet_intel is None:
            return super()._intelflow_selected_episode_id()
        row = self._fleet_intel.selected()
        return row.ep_id or None if row is not None else None

    def _intelflow_selected(self):
        """As the shared one; a selected report without a capture is never
        swapped for the newest capture."""
        if self._fleet_intel is not None:
            self._fleet_intel.flush()
        row = self._fleet_intel.selected() if self._fleet_intel is not None else None
        if row is not None and not row.ep_id:
            return None
        return super()._intelflow_selected()

    def _intelflow_ready(self, ep):
        row = self._fleet_intel.selected() if self._fleet_intel is not None else None
        if ep is not None or row is None or row.ep is not None:
            return super()._intelflow_ready(ep)
        if not row.ep_id:
            text = "This report has no capture. Select one that does."
        else:
            extra = row.report.extra if row.report is not None else {}
            who = hir.sanitize_single_line(row.scout, 40) or "the scout"
            if extra.get("episode") is not None or extra.get("capture"):
                text = f"This capture is not on this PC any more. Ask {who} to send a new one."
            else:       # the hub only listed it
                text = f"This capture has not arrived here. Ask {who} to send it again."
        self._fleet_intel.say(text)
        return False

    def _intelflow_delete(self):
        """Delete the selected report, and its capture with it, for good."""
        lst = self._fleet_intel
        if lst is None:
            return super()._intelflow_delete()
        row = lst.selected()
        if row is None:
            self._intelflow_set_status("Select a report to delete first.", FG_ORANGE)
            return
        store = self._hub_get_intel_reports_store()
        for key in row.keys:
            store.dismiss(key)
        if row.ep_id:
            own_ep = self._intelflow_store.get(row.ep_id)
            if own_ep is not None:
                self._intelflow_store.remove(row.ep_id)
                self._intelflow_save()
                forget_own = getattr(self, "_hub_forget_own_shared_episode", None)
                if callable(forget_own):
                    try:
                        forget_own(row.ep_id, own_ep)
                    except TypeError:
                        forget_own(row.ep_id)
            else:       # a scout's: the hub sends it again on each reconnect
                store.dismiss(("episode", row.ep_id))
                if not self._hub_delete_episode(row.ep_id):
                    self._hub_forget_report_capture(row.ep_id)
            self._intelflow_recheck_cancel(row.ep_id)
        store.schedule_save(self._hub_intel_state_path())
        lst.tree.selection_remove(*lst.tree.selection())    # deleted on purpose, not lost
        self._intelflow_lost_sel = False
        lst.refresh()
        self._hub_push_intel_markers_to_map()

    def _intelflow_on_menu(self, event):
        lst = self._fleet_intel
        if lst is None:
            return super()._intelflow_on_menu(event)
        lst._popup(lst.row_menu(lst.tree.identify_row(event.y)), event.x_root, event.y_root)

    def _intelflow_on_double(self, event):
        """A pilot: fix his name. A capture: Assign (its arrow still opens it)."""
        lst = self._fleet_intel
        if lst is None or super()._intelflow_on_double(event) == "break":
            return "break"
        iid = lst.tree.identify_row(event.y)
        row = lst.rows.get(iid)
        if row is None or not row.ep_id or "indicator" in str(
                lst.tree.identify_element(event.x, event.y)):
            return None
        lst.pick(iid)
        lst._on_select()
        lst.assign()
        return "break"
