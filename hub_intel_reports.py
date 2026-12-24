"""Fleet intel reports store and Intelligence-tab panel (FCTool only).

Shows quick scout reports, paste summaries, and overview captures received from
FCPilot right at the top of the Intelligence tab without needing Intelligence
Fusion or the Intel tile enabled. Built with clean extension hooks
(``toolbar_frame``, ``detail_frame``, ``store``) so Step 4 intel reports can
extend the same block.

FCPilot must NEVER import this module.
"""
from __future__ import annotations

import math
import re
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from tkinter import ttk
from typing import Any, Callable

from ui_theme import (
    BG_DARK,
    BG_ENTRY,
    BG_PANEL,
    BORDER_COLOR,
    FG_ACCENT,
    FG_DIM,
    FG_GREEN,
    FG_TEXT,
    FG_WHITE,
)

MAX_REPORTS = 50
TTL_SECONDS = 1800.0
LIST_PREVIEW_MAX_LEN = 120
REFRESH_COALESCE_MS = 80
AGE_REFRESH_MS = 15_000

_CTRL_SINGLE_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+")
_CTRL_MULTI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+")
_WS_RE = re.compile(r"\s+")


def sanitize_single_line(raw: Any, max_len: int = LIST_PREVIEW_MAX_LEN) -> str:
    """Strip control/BiDi chars, collapse line breaks, and elide long text."""
    text = _CTRL_SINGLE_RE.sub(" ", str(raw or ""))
    text = _WS_RE.sub(" ", text).strip()
    if max_len > 1 and len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def sanitize_plain_text(raw: Any, max_len: int = 2000) -> str:
    """Plain text preserving newlines (for the detail view and Copy)."""
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _CTRL_MULTI_RE.sub("", text).strip()
    if max_len > 1 and len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def format_age(ts: float, now: float) -> str:
    """Human compact age like ``<1 m`` or ``4 m``."""
    age = max(0.0, float(now) - float(ts))
    if age < 60.0:
        return "<1 m"
    return f"{int(age // 60)} m"


def _parse_age_s(item: dict[str, Any]) -> float:
    """Return finite non-negative ``age_s`` (defaults to ``0.0`` when absent).

    NOTE: Never treat ``item["ts"]`` as wall-clock time — FCToolHub emits
    ``time.monotonic()`` there. Use ``ts`` strictly as an opaque dedup key.
    """
    raw_age = item.get("age_s")
    if raw_age is not None and not isinstance(raw_age, bool):
        try:
            val = float(raw_age)
            if math.isfinite(val) and val >= 0.0:
                return val
        except (TypeError, ValueError):
            pass
    return 0.0


def _raw_ts_key(item: dict[str, Any]) -> Any:
    raw_ts = item.get("ts")
    if raw_ts is not None and not isinstance(raw_ts, bool):
        try:
            val = float(raw_ts)
            if math.isfinite(val):
                return round(val, 3)
        except (TypeError, ValueError):
            pass
    return "no_ts"


@dataclass
class FleetIntelReport:
    key: tuple[Any, ...]
    ts: float
    scout: str
    system: str
    summary: str
    kind: str = "chat"
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def preview_text(self, max_len: int = LIST_PREVIEW_MAX_LEN) -> str:
        return sanitize_single_line(self.summary, max_len)

    def full_text(self) -> str:
        return self.detail if self.detail else self.summary


class FleetIntelReportStore:
    """Thread-safe bounded in-memory store (max 50, 30 min TTL, deduplicated)."""

    def __init__(self, *, max_reports: int = MAX_REPORTS, ttl_s: float = TTL_SECONDS) -> None:
        self._lock = threading.Lock()
        self._max_reports = max(1, int(max_reports))
        self._ttl_s = max(1.0, float(ttl_s))
        self._by_key: dict[tuple[Any, ...], FleetIntelReport] = {}
        self._seen_keys: set[tuple[Any, ...]] = set()
        self._room_id: str = ""

    def set_room_id(self, room_id: str) -> None:
        """Reset seen-key memory when switching to a different room."""
        rid = str(room_id or "").strip()
        with self._lock:
            if rid and rid != self._room_id:
                self._room_id = rid
                self._seen_keys.clear()
                self._by_key.clear()

    def _prune_locked(self, now: float) -> bool:
        cutoff = now - self._ttl_s
        stale = [k for k, r in self._by_key.items() if r.ts < cutoff]
        for k in stale:
            del self._by_key[k]
        return bool(stale)

    def _trim_locked(self) -> None:
        if len(self._by_key) <= self._max_reports:
            return
        ordered = sorted(self._by_key.values(), key=lambda r: r.ts, reverse=True)
        keep_keys = {r.key for r in ordered[: self._max_reports]}
        for k in list(self._by_key.keys()):
            if k not in keep_keys:
                del self._by_key[k]

    def add_scout_intel(
        self, item: dict[str, Any], *, now: float | None = None
    ) -> tuple[FleetIntelReport | None, bool]:
        if not isinstance(item, dict):
            return (None, False)
        now_ts = time.time() if now is None else float(now)
        age_s = _parse_age_s(item)
        if age_s > self._ttl_s:
            return (None, False)
        ts = now_ts - age_s
        scout = sanitize_single_line(item.get("scout") or "Scout", 80) or "Scout"
        system = sanitize_single_line(item.get("system") or "", 80)
        summary = sanitize_plain_text(item.get("summary") or "", 1000)
        kind = sanitize_single_line(item.get("kind") or "chat", 32) or "chat"
        if not system and not summary:
            return (None, False)
        # AH1/AH2: `item["ts"]` is hub monotonic seconds, so use it ONLY as a dedup key.
        key = ("intel", _raw_ts_key(item), scout.casefold(), system.casefold(), summary)
        rec = FleetIntelReport(
            key=key,
            ts=ts,
            scout=scout,
            system=system,
            summary=summary,
            kind=kind,
            detail=summary,
        )
        with self._lock:
            self._prune_locked(now_ts)
            if key in self._by_key:
                return (self._by_key[key], False)
            if key in self._seen_keys:
                # Already shown and expired/pruned in this room — never resurrect!
                return (None, False)
            self._seen_keys.add(key)
            self._by_key[key] = rec
            self._trim_locked()
            return (rec, True)

    def add_episode(
        self, ep: Any, *, now: float | None = None
    ) -> tuple[FleetIntelReport | None, bool]:
        if ep is None:
            return (None, False)
        now_ts = time.time() if now is None else float(now)
        raw_created = getattr(ep, "created", None)
        try:
            ts = float(raw_created) if raw_created is not None else now_ts
            if not math.isfinite(ts) or ts <= 0.0:
                ts = now_ts
        except (TypeError, ValueError):
            ts = now_ts
        if (now_ts - ts) > self._ttl_s:
            return (None, False)
        ep_id = sanitize_single_line(getattr(ep, "id", ""), 64)
        scout = sanitize_single_line(getattr(ep, "source", "") or "Scout", 80) or "Scout"
        system = sanitize_single_line(getattr(ep, "system", "") or "", 80)
        try:
            hostiles = list(ep.hostiles())
        except Exception:
            hostiles = list(getattr(ep, "pilots", ()) or ())
        headline = f"Capture, {len(hostiles)} hostile(s)"
        lines = [headline]
        for p in hostiles:
            pname = sanitize_single_line(getattr(p, "name", ""), 80)
            pship = sanitize_single_line(getattr(p, "ship", ""), 60)
            if pname:
                lines.append(f"{pname} - {pship}" if pship else pname)
        detail = sanitize_plain_text("\n".join(lines), 4000)
        key = ("episode", ep_id) if ep_id else ("episode_ts", round(ts, 3), scout.casefold())
        rec = FleetIntelReport(
            key=key,
            ts=ts,
            scout=scout,
            system=system,
            summary=headline,
            kind="episode",
            detail=detail,
            extra={"episode_id": ep_id, "hostile_count": len(hostiles)},
        )
        with self._lock:
            self._prune_locked(now_ts)
            if key in self._by_key:
                # Upgrade stub or existing episode in place without marking unread.
                self._by_key[key] = rec
                return (rec, False)
            if key in self._seen_keys:
                return (None, False)
            self._seen_keys.add(key)
            self._by_key[key] = rec
            self._trim_locked()
            return (rec, True)

    def add_recent_episode_stub(
        self, item: dict[str, Any], *, now: float | None = None
    ) -> tuple[FleetIntelReport | None, bool]:
        if not isinstance(item, dict):
            return (None, False)
        now_ts = time.time() if now is None else float(now)
        age_s = _parse_age_s(item)
        if age_s > self._ttl_s:
            return (None, False)
        ts = now_ts - age_s
        ep_id = sanitize_single_line(item.get("id") or "", 64)
        scout = sanitize_single_line(item.get("scout") or item.get("source") or "Scout", 80) or "Scout"
        system = sanitize_single_line(item.get("system") or "", 80)
        try:
            cnt = max(0, int(item.get("pilots") or 0))
        except (TypeError, ValueError):
            cnt = 0
        summary = f"Capture, {cnt} pilot(s)"
        key = ("episode", ep_id) if ep_id else ("episode_ts", _raw_ts_key(item), scout.casefold())
        with self._lock:
            self._prune_locked(now_ts)
            if key in self._by_key:
                return (self._by_key[key], False)
            if key in self._seen_keys:
                return (None, False)
            rec = FleetIntelReport(
                key=key,
                ts=ts,
                scout=scout,
                system=system,
                summary=summary,
                kind="episode",
                detail=summary,
                extra={"episode_id": ep_id, "stub": True},
            )
            self._seen_keys.add(key)
            self._by_key[key] = rec
            self._trim_locked()
            return (rec, True)

    def prune(self, now: float | None = None) -> bool:
        now_ts = time.time() if now is None else float(now)
        with self._lock:
            return self._prune_locked(now_ts)

    def list_reports(self, now: float | None = None) -> list[FleetIntelReport]:
        now_ts = time.time() if now is None else float(now)
        with self._lock:
            self._prune_locked(now_ts)
            return sorted(self._by_key.values(), key=lambda r: r.ts, reverse=True)

    def get(self, key: tuple[Any, ...]) -> FleetIntelReport | None:
        with self._lock:
            return self._by_key.get(key)

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_key)


class FleetIntelReportsPanel:
    """Compact auto-showing block at the top of FCTool's Intelligence tab."""

    def __init__(
        self,
        parent: tk.Misc,
        store: FleetIntelReportStore,
        *,
        copy_cb: Callable[[str], Any] | None = None,
        before: tk.Widget | None = None,
    ) -> None:
        self._parent = parent
        self.store = store
        self._copy_cb = copy_cb
        self._before = before
        self._has_room = False
        self._refresh_after: str | None = None
        self._age_after: str | None = None
        self._iid_to_key: dict[str, tuple[Any, ...]] = {}
        self._rendered_keys: list[tuple[Any, ...]] = []
        self._selected_key: tuple[Any, ...] | None = None
        self._detail_shown_key: tuple[Any, ...] | None = None
        self._detail_shown_text: str = ""
        self._destroyed = False

        self.frame = tk.LabelFrame(
            parent,
            text="Fleet intel reports",
            font=("Consolas", 10, "bold"),
            fg=FG_ACCENT,
            bg=BG_PANEL,
            bd=1,
            relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
        )

        # Extension toolbar (Step 4 can add controls here).
        self.toolbar_frame = tk.Frame(self.frame, bg=BG_PANEL)
        self.toolbar_frame.pack(fill=tk.X, padx=6, pady=(2, 2))
        self._lbl_count = tk.Label(
            self.toolbar_frame, text="No reports yet.", font=("Consolas", 8),
            fg=FG_DIM, bg=BG_PANEL, anchor="w",
        )
        self._lbl_count.pack(side=tk.LEFT)
        self._btn_copy = ttk.Button(
            self.toolbar_frame, text="Copy", style="Dark.TButton",
            state=tk.DISABLED, command=self._on_copy,
        )
        self._btn_copy.pack(side=tk.RIGHT)

        tree_wrap = tk.Frame(self.frame, bg=BG_PANEL)
        tree_wrap.pack(fill=tk.X, padx=6, pady=(0, 4))
        self._tree = ttk.Treeview(
            tree_wrap,
            columns=("age", "system", "report", "sender"),
            show="headings",
            height=5,
            style="Dark.Treeview",
            selectmode="browse",
        )
        self._tree.heading("age", text="Age")
        self._tree.heading("system", text="System")
        self._tree.heading("report", text="Report")
        self._tree.heading("sender", text="From")
        self._tree.column("age", width=56, minwidth=44, stretch=False, anchor="w")
        self._tree.column("system", width=110, minwidth=70, stretch=False, anchor="w")
        self._tree.column("report", width=420, minwidth=140, stretch=True, anchor="w")
        self._tree.column("sender", width=150, minwidth=90, stretch=False, anchor="w")
        sb = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self._tree.yview)
        self._tree.configure(yscrollcommand=sb.set)
        self._tree.pack(side=tk.LEFT, fill=tk.X, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self._tree.bind("<<TreeviewSelect>>", self._on_select)

        # Detail pane shown only when a report row is clicked.
        self.detail_frame = tk.Frame(self.frame, bg=BG_PANEL)
        self._detail_meta = tk.Label(
            self.detail_frame, text="", font=("Consolas", 8, "bold"),
            fg=FG_ACCENT, bg=BG_PANEL, anchor="w", justify=tk.LEFT,
        )
        self._detail_meta.pack(fill=tk.X, padx=6, pady=(0, 2))
        self._detail_text = tk.Text(
            self.detail_frame, height=4, font=("Consolas", 9),
            bg=BG_ENTRY, fg=FG_TEXT, relief=tk.RIDGE, bd=1,
            wrap=tk.WORD, state=tk.DISABLED,
        )
        self._detail_text.pack(fill=tk.X, padx=6, pady=(0, 4))

        self.frame.bind("<Destroy>", self._on_destroy, add="+")
        self.refresh()

    def exists(self) -> bool:
        if self._destroyed:
            return False
        try:
            return bool(self.frame.winfo_exists())
        except tk.TclError:
            return False

    def set_has_room(self, has_room: bool) -> None:
        self._has_room = bool(has_room)
        self._sync_visibility()

    def _sync_visibility(self) -> None:
        if not self.exists():
            return
        should_show = self._has_room or (len(self.store) > 0)
        try:
            shown = bool(self.frame.winfo_manager())
            if should_show and not shown:
                kw: dict[str, Any] = {"fill": tk.X, "padx": 10, "pady": (2, 5)}
                if self._before is not None and self._before.winfo_exists():
                    kw["before"] = self._before
                self.frame.pack(**kw)
            elif not should_show and shown:
                self.frame.pack_forget()
                try:
                    self._parent.configure(height=1)
                except tk.TclError:
                    pass
        except tk.TclError:
            pass

    def schedule_refresh(self) -> None:
        if not self.exists() or self._refresh_after is not None:
            return
        try:
            self._refresh_after = self.frame.after(REFRESH_COALESCE_MS, self._flush_refresh)
        except tk.TclError:
            self._refresh_after = None

    def _flush_refresh(self) -> None:
        self._refresh_after = None
        self.refresh()

    def refresh(self, now: float | None = None) -> None:
        if not self.exists():
            return
        now_ts = time.time() if now is None else float(now)
        reports = self.store.list_reports(now_ts)
        self._sync_visibility()
        new_keys = [r.key for r in reports]
        try:
            # AH7: If the report list order is unchanged, update ONLY ages in place
            # so a reading scroll position never jumps back to the top.
            if new_keys == self._rendered_keys and self._rendered_keys:
                for idx, r in enumerate(reports):
                    iid = f"fir:{idx}"
                    if self._tree.exists(iid):
                        self._tree.set(iid, "age", format_age(r.ts, now_ts))
                if self._selected_key is not None:
                    rep = self.store.get(self._selected_key)
                    if rep is not None:
                        self._show_detail(rep, now_ts)
            else:
                self._tree.delete(*self._tree.get_children(""))
                self._iid_to_key.clear()
                self._rendered_keys = list(new_keys)
                restore_iid = None
                for idx, r in enumerate(reports):
                    iid = f"fir:{idx}"
                    self._iid_to_key[iid] = r.key
                    vals = (
                        format_age(r.ts, now_ts),
                        sanitize_single_line(r.system, 40) or "-",
                        r.preview_text(LIST_PREVIEW_MAX_LEN),
                        sanitize_single_line(r.scout, 40),
                    )
                    self._tree.insert("", tk.END, iid=iid, values=vals)
                    if self._selected_key is not None and r.key == self._selected_key:
                        restore_iid = iid
                n = len(reports)
                if n == 0:
                    self._lbl_count.configure(text="No reports yet.", fg=FG_DIM)
                elif n == 1:
                    self._lbl_count.configure(text="1 report (last 30 min)", fg=FG_DIM)
                else:
                    self._lbl_count.configure(text=f"{n} reports (last 30 min)", fg=FG_DIM)
                if restore_iid is not None:
                    self._tree.selection_set(restore_iid)
                    self._show_detail(self.store.get(self._selected_key), now_ts)
                else:
                    self._selected_key = None
                    self._hide_detail()
        except tk.TclError:
            return
        if reports:
            self._schedule_age_tick()
        else:
            self._cancel_age_tick()

    def _on_select(self, _event: Any = None) -> None:
        try:
            sel = self._tree.selection()
        except tk.TclError:
            return
        if not sel:
            self._selected_key = None
            self._hide_detail()
            return
        key = self._iid_to_key.get(sel[0])
        self._selected_key = key
        rep = self.store.get(key) if key is not None else None
        if rep is None:
            self._hide_detail()
            return
        self._show_detail(rep, time.time())

    def _show_detail(self, rep: FleetIntelReport | None, now_ts: float) -> None:
        if rep is None or not self.exists():
            self._hide_detail()
            return
        try:
            sys_part = sanitize_single_line(rep.system, 60) or "Unknown system"
            meta = f"{sys_part} · {format_age(rep.ts, now_ts)} ago · from {sanitize_single_line(rep.scout, 60)}"
            self._detail_meta.configure(text=meta)
            full_txt = sanitize_plain_text(rep.full_text(), 4000)
            if rep.key != self._detail_shown_key or full_txt != self._detail_shown_text:
                self._detail_text.configure(state=tk.NORMAL)
                self._detail_text.delete("1.0", tk.END)
                self._detail_text.insert("1.0", full_txt)
                self._detail_text.configure(state=tk.DISABLED)
                self._detail_shown_key = rep.key
                self._detail_shown_text = full_txt
            self._btn_copy.configure(state=tk.NORMAL)
            if not self.detail_frame.winfo_manager():
                self.detail_frame.pack(fill=tk.X)
        except tk.TclError:
            pass

    def _hide_detail(self) -> None:
        self._detail_shown_key = None
        self._detail_shown_text = ""
        try:
            if self.detail_frame.winfo_manager():
                self.detail_frame.pack_forget()
            self._btn_copy.configure(state=tk.DISABLED)
        except tk.TclError:
            pass

    def _on_copy(self) -> None:
        if self._selected_key is None:
            return
        rep = self.store.get(self._selected_key)
        if rep is None:
            return
        header = " | ".join(
            p for p in (
                sanitize_single_line(rep.system, 60),
                sanitize_single_line(rep.scout, 60),
            ) if p
        )
        text = f"{header}: {rep.full_text()}" if header else rep.full_text()
        if callable(self._copy_cb):
            self._copy_cb(text)
            return
        try:
            self.frame.clipboard_clear()
            self.frame.clipboard_append(text)
        except tk.TclError:
            pass

    def _schedule_age_tick(self) -> None:
        if not self.exists() or self._age_after is not None:
            return
        try:
            self._age_after = self.frame.after(AGE_REFRESH_MS, self._on_age_tick)
        except tk.TclError:
            self._age_after = None

    def _cancel_age_tick(self) -> None:
        aid = self._age_after
        self._age_after = None
        if aid is not None:
            try:
                self.frame.after_cancel(aid)
            except tk.TclError:
                pass

    def _on_age_tick(self) -> None:
        self._age_after = None
        if not self.exists():
            return
        self.refresh()

    def _on_destroy(self, event: Any = None) -> None:
        if event is not None and event.widget is not self.frame:
            return
        self._destroyed = True
        if self._refresh_after is not None:
            try:
                self.frame.after_cancel(self._refresh_after)
            except tk.TclError:
                pass
            self._refresh_after = None
        self._cancel_age_tick()
