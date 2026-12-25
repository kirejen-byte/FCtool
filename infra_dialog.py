"""Infrastructure manager dialog (Task 6, plan §3.9).

A hidden Toplevel for editing the friendly-structure database: clipboard import
(two-phase preview with an NPC-include toggle), ESI region-scan controls, a
sortable/searchable structure list, per-region scan config, and manual add/edit.

Architecture rule (plan §2): this module imports **tkinter only**. The store,
scanner and the import/clipboard callables all arrive as constructor arguments
and are duck-typed — infra_dialog never imports a sibling ``infra_*`` module nor
``fc_gui``/``map_tab``. ``fc_gui`` (Task 7) is the sole composer that wires the
real InfraStore / InfraScanner / infra_parser together and passes them in.

All operations run synchronously on the Tk thread. The only async surface is the
scanner's progress/done callbacks, which the host marshals through ``_post_ui``
before calling ``push_scan_progress`` / ``push_scan_done`` / ``set_scan_status``
here — so this module makes no thread-safety assumptions of its own.
"""
import contextlib
import logging
import tkinter as tk
from tkinter import ttk, messagebox

log = logging.getLogger(__name__)

# Canonical category order — a frozen contract constant (plan §3.2). Re-declared
# locally rather than imported from infra_parser to honour the "tkinter only"
# isolation rule; must stay in lockstep with infra_parser.CATEGORIES.
CATEGORIES = ("citadel", "engineering", "refinery", "gate", "flex", "npc", "unknown")
# Manual add offers every real category except NPC stations (plan §3.9).
MANUAL_CATEGORIES = tuple(c for c in CATEGORIES if c != "npc")

# Always appended to any scan-results line (plan §6 UI-copy requirement / §3.5).
SCAN_CAVEAT = ("ESI scan can miss role-gated structures — "
               "paste from the structure browser for full coverage.")

# House dark palette — imports the shared ui_theme palette (a stdlib-only,
# containment-safe leaf; importing fc_gui here would be circular). This dialog
# previously carried a divergent gray palette; it now uses the canonical navy
# scheme like the rest of the app (OPTIMIZATION_REVIEW.md D1 reconciliation).
from ui_theme import (
    BG_DARK, BG_PANEL, BG_ENTRY,
    FG_TEXT, FG_DIM, FG_ACCENT, FG_GREEN, FG_YELLOW, FG_RED,
    BORDER_COLOR,
)
# Shared hover-tooltip helper (also a stdlib-only leaf) — replaces this dialog's
# former bespoke ``_Tooltip`` class (OPTIMIZATION_REVIEW.md D9 dedupe).
from ui_helpers import (
    attach_tooltip, begin_hidden, center_over, parent_work_area,
    post_throwaway_menu,
)

# Tree columns (order is the display order) and their header labels.
#
# Owner UX round: the "category" and "type" column KEYS keep their positions, but
# their SEMANTICS are swapped. The prominent "category" slot now shows the
# SPECIFIC structure type (header "Type", e.g. "Fortizar"/"Keepstar" — sortable
# via the existing header machinery); the narrower "type" slot now shows the
# coarse category (header "Category", e.g. "citadel"). Keys stay put so
# _sort_key (which zips COLUMNS with _row_values) needs no change.
COLUMNS = ("system", "name", "category", "type", "source", "last_seen", "status")
HEADINGS = {"system": "System", "name": "Name", "category": "Type",
            "type": "Category", "source": "Source", "last_seen": "Last seen",
            "status": "Status"}
# "status" is a FLOOR, not the width: the column is widened at build time to
# fit its longest label in the tree's real font (_status_column_width). The
# text is in points and grows with tk scaling, a column width is pixels:
# "other alliance" is 71 px at tk scaling 1.333, 81 at 1.51, 90 at 1.667 and
# 104 at 2.0 (Segoe UI 9, measured), so the 92 px that hold it up to 1.51 cut
# it above that.
_COL_WIDTH = {"system": 90, "name": 240, "category": 150, "type": 92,
              "source": 84, "last_seen": 128, "status": 92}

# Every Status text this dialog composes, in ONE place: _status_label writes
# them and _status_column_width measures them, so the column cannot be sized
# for a label the cell no longer shows. (A raw store status passes through
# _status_label unchanged -- "alive", "dead", and the scanner's "unresolved" --
# and is NOT in STATUS_LABELS. The column is sized for STATUS_LABELS, whose
# longest entry is longer than any raw status the store writes today.)
STATUS_DEAD = "dead"
STATUS_FOREIGN = "other alliance"
STATUS_REINFORCED = "reinforced"
STATUS_ALIVE = "alive"
STATUS_LABELS = (STATUS_DEAD, STATUS_FOREIGN, STATUS_REINFORCED, STATUS_ALIVE)
# ttk draws a cell's text 4 px in from each side of its column; 3 px of slack.
_STATUS_CELL_PAD = 4 + 4 + 3

# The dialog opens 560 px high and at least 980 px wide, wider when its content
# asks -- but never wider than the monitor it opens on, less this margin.
_OPEN_WIDTH, _OPEN_HEIGHT = 980, 560
_MONITOR_MARGIN = 40


def entry_key(entry: dict) -> str:
    """Canonical store key for an entry dict (plan §3.1): ``str(structure_id)``
    when present, else ``name::{system_name}::{name}``. The dialog derives keys
    from the entry dicts ``store.entries()`` hands back so it can address
    ``store.remove`` / ``set_status`` / ``set_notes`` without a lookup method."""
    sid = entry.get("structure_id")
    if sid is not None:
        return str(sid)
    return "name::{}::{}".format(entry.get("system_name", "") or "",
                                 entry.get("name", "") or "")


def _fmt_last_seen(iso) -> str:
    """Trim an aware-UTC ISO timestamp to 'YYYY-MM-DD HH:MM' for display."""
    if not iso:
        return ""
    return str(iso)[:16].replace("T", " ")


class InfraManagerDialog(tk.Toplevel):
    """Structure-database manager (plan §3.9).

    Constructor contract (byte-for-byte with the plan):

        InfraManagerDialog(parent, store, scanner, regions_catalog, system_names,
                           clipboard_get, import_clipboard, import_manual,
                           on_changed, initial_system_id=None)

    store            InfraStore-shaped (entries/remove/set_status/set_notes/
                     set_reinforced/get_regions/set_regions/scan_state/STALE_DAYS).
    scanner          InfraScanner-shaped, or None => scan controls are disabled
                     with a 'needs ESI login' tooltip.
    regions_catalog  list[(region_id, name)].
    system_names     sorted list[str] for the manual-add combobox.
    clipboard_get    zero-arg callable returning clipboard text.
    import_clipboard callable(text, include_npc=False, preview=False) -> dict
                     {"report": MergeReport|None, "links": int, "npc": int,
                      "unparsed": int, "by_category": {cat: n}}.  preview=True
                     parses without writing (report is None).
    import_manual    callable(entry_dict) -> None (source="manual" upsert).
    on_changed       zero-arg callable the host uses to re-push the overlay.
    initial_system_id  pre-filter the list to one system (or None for all).
    type_name_fn     optional callable(type_id, structure_id) -> str giving the
                     SPECIFIC type label for the prominent "Type" column
                     (fc_gui passes infra_parser.type_name). None (default) falls
                     back to the coarse category, honouring the tkinter-only
                     isolation rule (the dialog never imports infra_parser).
    autocomplete_cls optional widget CLASS for the region entry. When it exposes
                     ``update_completions`` (an AutocompleteEntry) it is used so
                     matches pop up AS YOU TYPE; otherwise (default) a plain
                     ttk.Combobox is built. Appended last / backwards compatible.
    ticker_fn        optional callable(owner_id) -> ticker|None giving the
                     structure owner's display ticker (fc_gui passes its resolved
                     session cache — alliance ticker preferred, corp fallback).
                     When it resolves, the Name column RENDERS "<name> [TICKER]",
                     the same format the map hover and the right-click Structures
                     cascade use. None (default) => plain names, so the dialog
                     still works standalone / in tests. Appended last / backwards
                     compatible.
    default_regions_fn optional ZERO-ARG callable returning the default scan
                     scope as a list of region IDs — fc_gui passes a closure over
                     ``system_coords.default_scan_regions`` + its staging system,
                     because this module may import neither. Drives the
                     "Default: staging + adjacent" button, which is DISABLED with
                     an explanatory tooltip when this is None (the host's way of
                     saying "no staging system is configured"). Called on PRESS
                     only, so the host's lookup stays lazy. Appended last /
                     backwards compatible.
    foreign_fn       optional callable(entry) -> bool: True for an Ansiblex gate
                     that belongs to ANOTHER alliance (only its owners can use
                     it, so the host keeps it off the map and out of routing).
                     The row stays listed -- this is the database editor -- and
                     its Status cell reads "other alliance" to say why it is not
                     on the map. fc_gui passes a closure over its gate_access
                     facade, read at call time; this module imports neither.
                     None (default) or a raising callable => never foreign.
                     Keyword-only in practice / backwards compatible.
    """

    def __init__(self, parent, store, scanner, regions_catalog, system_names,
                 clipboard_get, import_clipboard, import_manual,
                 on_changed, initial_system_id=None,
                 type_name_fn=None, autocomplete_cls=None, ticker_fn=None,
                 default_regions_fn=None, foreign_fn=None):
        super().__init__(parent)
        self.store = store
        self.scanner = scanner
        self._regions_catalog = list(regions_catalog or [])
        self._region_name = {int(rid): name for rid, name in self._regions_catalog}
        self._system_names = list(system_names or [])
        self._clipboard_get = clipboard_get
        self._import_clipboard = import_clipboard
        self._import_manual = import_manual
        self._on_changed = on_changed if callable(on_changed) else (lambda: None)
        self._system_filter = initial_system_id
        self._type_name_fn = type_name_fn if callable(type_name_fn) else None
        self._autocomplete_cls = autocomplete_cls
        self._ticker_fn = ticker_fn if callable(ticker_fn) else None
        self._default_regions_fn = (default_regions_fn
                                    if callable(default_regions_fn) else None)
        self._foreign_fn = foreign_fn if callable(foreign_fn) else None

        self._sort_col = None
        self._sort_reverse = False
        self._entries_by_key = {}          # key -> entry dict currently in tree

        # sub-window / form handles (created lazily; referenced by tests)
        self._preview_win = None
        self._manual_win = None
        self._edit_win = None
        self._edit_entry = None

        self._search_var = tk.StringVar(self, "")
        self._status_var = tk.StringVar(self, "")

        self.title("Infrastructure Manager")
        self.configure(bg=BG_DARK)
        try:
            self.geometry("%dx%d" % (_OPEN_WIDTH, _OPEN_HEIGHT))
            self.minsize(720, 400)
        except Exception:
            pass

        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self._build_toolbar()      # row 0
        self._build_body()         # row 1 (region panel + tree)
        self._build_statusbar()    # row 2

        # Size, then place, then show -- in that order and out of sight. The
        # dialog picks its width from its content, and measuring content is an
        # update_idletasks(): the call that MAPS a fresh Toplevel wherever the
        # window manager cascades it. Left to center_over alone the window was
        # already on screen by then, in a corner nowhere near the app, and was
        # only moved afterwards. So the hide starts HERE, before the
        # measurement; center_over is the last placement step and is told the
        # hide is not its own; and the reveal sits in a ``finally``, because a
        # dialog that could not be measured or placed must still be shown.
        restore = begin_hidden(self)
        try:
            self._fit_width(parent)
            center_over(self, parent, hide=restore is None)
        except Exception:
            log.warning("infra dialog: could not place the window",
                        exc_info=True)
        finally:
            if restore is not None:
                restore()

        self._search_var.trace_add("write", lambda *_a: self._apply_filter())
        self._reload_tree()
        self._refresh_regions()
        if self._system_filter is not None:
            self._set_status(
                "Showing one system — clear Search to see everything.")

    def _fit_width(self, parent):
        """Ask for the width the content wants, inside the parent's monitor.

        A Treeview CLIPS columns that do not fit, so at a fixed 980 px the last
        one ("Status") sat off-screen. The limit is the work area of the
        monitor the PARENT is on -- the one ``center_over`` places the dialog
        on -- and only when no monitor can be named the primary's width, which
        is all ``winfo_screenwidth()`` knows: too wide for a parent on a narrow
        portrait secondary, too narrow beside a small primary. Called with the
        window hidden (see ``__init__``). Any failure leaves the opening size.
        """
        try:
            self.update_idletasks()
            needed = int(self.winfo_reqwidth())
            area = parent_work_area(self, parent)
            room = (area[2] - area[0]) if area else int(self.winfo_screenwidth())
            self.geometry("%dx%d" % (
                min(room - _MONITOR_MARGIN, max(_OPEN_WIDTH, needed)),
                _OPEN_HEIGHT))
        except Exception:
            log.debug("infra dialog: could not fit the width", exc_info=True)

    # ── row 0: toolbar ───────────────────────────────────────────────────────
    def _build_toolbar(self):
        bar = tk.Frame(self, bg=BG_PANEL)
        bar.grid(row=0, column=0, sticky="ew")

        def mkbtn(text, cmd):
            b = ttk.Button(bar, text=text, style="Dark.TButton", command=cmd)
            b.pack(side=tk.LEFT, padx=3, pady=4)
            return b

        self._import_btn = mkbtn("Import clipboard", self._on_import_clipboard)
        self._scan_btn = mkbtn("Scan regions now", self._on_scan_now)
        self._add_btn = mkbtn("Add manual…", self._open_add_manual)
        self._reverify_btn = mkbtn("Re-verify selected", self._on_reverify)
        self._markdead_btn = mkbtn("Mark dead", self._on_mark_dead)
        self._markalive_btn = mkbtn("Mark alive", self._on_mark_alive)
        self._reinforced_btn = mkbtn("Toggle reinforced", self._on_toggle_reinforced)
        self._delete_btn = mkbtn("Delete", self._on_delete)

        # right-aligned live search
        self._search_entry = ttk.Entry(bar, textvariable=self._search_var, width=24)
        self._search_entry.pack(side=tk.RIGHT, padx=(3, 8), pady=4)
        tk.Label(bar, text="Search:", bg=BG_PANEL, fg=FG_DIM).pack(
            side=tk.RIGHT, pady=4)

        if self.scanner is None:
            self._scan_btn.config(state="disabled")
            self._reverify_btn.config(state="disabled")
            attach_tooltip(self._scan_btn, "needs ESI login")
            attach_tooltip(self._reverify_btn, "needs ESI login")

    # ── row 1: region panel + structure tree ─────────────────────────────────
    def _build_body(self):
        body = tk.Frame(self, bg=BG_DARK)
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        self._build_region_panel(body)
        self._build_tree(body)

    def _build_region_panel(self, parent):
        panel = tk.Frame(parent, bg=BG_PANEL, width=240)
        panel.grid(row=0, column=0, sticky="nsew", padx=(4, 2), pady=4)
        panel.grid_propagate(False)

        tk.Label(panel, text="Scan regions", bg=BG_PANEL, fg=FG_TEXT).pack(
            anchor="w", padx=6, pady=(6, 2))
        self._region_list = tk.Listbox(
            panel, height=8, exportselection=False, bg=BG_ENTRY, fg=FG_TEXT,
            selectbackground=FG_ACCENT, activestyle="none",
            highlightthickness=0, borderwidth=0)
        self._region_list.pack(fill=tk.BOTH, expand=True, padx=6)

        add_row = tk.Frame(panel, bg=BG_PANEL)
        add_row.pack(fill=tk.X, padx=6, pady=(4, 2))
        names = sorted(n for _rid, n in self._regions_catalog)
        entry_cls = self._autocomplete_cls or ttk.Combobox
        # Capability-gate on update_completions (the house pattern — mirrors
        # map_tab's search box). An injected AutocompleteEntry pops its suggestion
        # list AS YOU TYPE; the plain ttk.Combobox only opens on the arrow.
        if hasattr(entry_cls, "update_completions"):
            try:
                self._region_combo = entry_cls(
                    add_row, completions=names,
                    on_select=self._on_region_selected, width=16)
            except TypeError:
                self._region_combo = entry_cls(add_row, width=16)
            self._region_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
            # AutocompleteEntry self-binds <Return> to select the highlighted
            # suggestion; add="+" so BOTH fire — the widget inserts the name into
            # the field first, then our handler commits it like the Add button.
            # Without add="+" we'd clobber the widget's own selection handler.
            self._region_combo.bind("<Return>", self._on_add_region, add="+")
        else:
            self._region_combo = entry_cls(add_row, values=names, width=16)
            self._region_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
            self._region_combo.bind("<KeyRelease>", self._on_region_type)

        btns = tk.Frame(panel, bg=BG_PANEL)
        btns.pack(fill=tk.X, padx=6, pady=(0, 6))
        ttk.Button(btns, text="Add", style="Dark.TButton",
                   command=self._on_add_region).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(btns, text="Remove", style="Dark.TButton",
                   command=self._on_remove_region).pack(side=tk.LEFT)

        # One-press default scope. Kept on its own row: the label is long and
        # would squeeze Add/Remove out of the 240px panel.
        self._default_regions_btn = ttk.Button(
            panel, text="Default: staging + adjacent", style="Dark.TButton",
            command=self._on_default_regions)
        self._default_regions_btn.pack(fill=tk.X, padx=6, pady=(0, 6))
        if self._default_regions_fn is None:
            self._default_regions_btn.config(state="disabled")
            attach_tooltip(self._default_regions_btn,
                           "Set a staging system in Settings to use the "
                           "default scan scope (its region + adjacent).")
        else:
            attach_tooltip(self._default_regions_btn,
                           "Adds your staging system's region and every "
                           "gate-adjacent one. Existing regions are kept.")

        self._region_rows = []             # listbox index -> region_id

    def _build_tree(self, parent):
        wrap = tk.Frame(parent, bg=BG_DARK)
        wrap.grid(row=0, column=1, sticky="nsew", padx=(2, 4), pady=4)
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)

        self._tree = ttk.Treeview(wrap, columns=COLUMNS, show="headings",
                                  selectmode="extended", style="Dark.Treeview")
        widths = dict(_COL_WIDTH, status=self._status_column_width())
        for col in COLUMNS:
            self._tree.heading(col, text=HEADINGS[col],
                               command=lambda c=col: self._sort_by(c))
            self._tree.column(col, width=widths[col], anchor="w",
                              stretch=(col == "name"))
        vsb = ttk.Scrollbar(wrap, orient=tk.VERTICAL, command=self._tree.yview)
        self._tree.configure(yscrollcommand=vsb.set)
        self._tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")

        self._tree.tag_configure("dead", foreground=FG_RED)
        self._tree.tag_configure("reinforced", foreground=FG_YELLOW)
        self._tree.tag_configure("manual", foreground=FG_ACCENT)
        self._tree.bind("<Double-Button-1>", lambda _e: self._on_edit_selected())
        self._tree.bind("<Button-3>", self._on_tree_right_click)

    def _status_column_width(self):
        """Pixels the Status column needs for its longest label
        (:data:`STATUS_LABELS`) in the tree's own font, never under the
        ``_COL_WIDTH`` floor. Measured per build -- the font is in points, so
        the answer follows tk scaling -- with Tk's ``font measure``, which
        needs no font object. A font that cannot be read or measured costs
        only the widening: the floor is returned."""
        floor = _COL_WIDTH["status"]
        try:
            tree = self._tree
            font = (ttk.Style(tree).lookup(
                str(tree.cget("style") or "Treeview"), "font")
                or "TkDefaultFont")
            text = max(int(self.tk.call("font", "measure", font,
                                        "-displayof", tree, label))
                       for label in STATUS_LABELS)
            return max(floor, text + _STATUS_CELL_PAD)
        except Exception:
            return floor

    # ── row 2: status bar ────────────────────────────────────────────────────
    def _build_statusbar(self):
        bar = tk.Frame(self, bg=BG_PANEL)
        bar.grid(row=2, column=0, sticky="ew")
        tk.Label(bar, textvariable=self._status_var, bg=BG_PANEL, fg=FG_DIM,
                 anchor="w").pack(fill=tk.X, padx=8, pady=3)

    def _set_status(self, text):
        self._status_var.set(text or "")

    # ── tree population / filter / sort ──────────────────────────────────────
    def _visible_entries(self):
        try:
            entries = self.store.entries() or []
        except Exception as exc:
            log.warning("infra store.entries() failed: %s", exc)
            entries = []
        query = (self._search_var.get() or "").strip().casefold()
        sysf = self._system_filter
        out = []
        for e in entries:
            if sysf is not None and e.get("system_id") != sysf:
                continue
            if query:
                parts = [str(e.get(k, "") or "") for k in (
                    "system_name", "name", "category", "source", "status")]
                parts.append(self._entry_type_name(e))   # match the specific type name too
                parts.append(self._entry_display_name(e))  # …and the owner ticker
                parts.append(self._status_label(e))      # …and the shown status ("reinforced")
                hay = " ".join(parts).casefold()
                if query not in hay:
                    continue
            out.append(e)
        if self._sort_col:
            out.sort(key=self._sort_key, reverse=self._sort_reverse)
        return out

    def _sort_key(self, entry):
        val = dict(zip(COLUMNS, self._row_values(entry)))[self._sort_col]
        return str(val).casefold()

    def _entry_type_name(self, entry):
        """Specific type label for the prominent "Type" column. Uses the injected
        type_name_fn(type_id, structure_id) when present; without it (the
        backwards-compatible default) falls back to the coarse category — what
        this column displayed before the UX round."""
        fn = self._type_name_fn
        if fn is None:
            return entry.get("category") or ""
        try:
            return fn(entry.get("type_id"), entry.get("structure_id")) or ""
        except Exception:
            return entry.get("category") or ""

    def _entry_display_name(self, entry):
        """RENDER-ONLY Name cell: ``"<name> [TICKER]"`` when the injected
        ticker_fn resolves this entry's ``owner_id``, else the plain name. The
        format is byte-identical to the map hover / right-click cascade (one
        format app-wide). Silently plain when no ticker_fn is injected, when the
        owner is unresolved or has no ticker, when the row carries no owner_id
        (clipboard imports never do), or when the callable raises.

        CRITICAL — this must NEVER write back into ``entry``. ``entry_key()``
        keys a structure_id-less row as ``name::{system_name}::{name}``, so a
        suffix folded into the stored name would silently change the row's
        identity and break remove / set_status / set_notes / dedup — and would
        compound ("X [T] [T]") on every re-render."""
        name = entry.get("name") or ""
        fn = self._ticker_fn
        if fn is None:
            return name
        try:
            ticker = fn(entry.get("owner_id"))
        except Exception:
            return name
        return f"{name} [{ticker}]" if ticker else name

    def _status_label(self, entry):
        """Status cell text with precedence: dead -> "dead"; elif another
        alliance's gate -> "other alliance"; elif reinforced -> "reinforced";
        else the raw status (alive/...). A reinforced Ansiblex still
        exists in space (its row stays), so "reinforced" is a display distinct
        from "dead" and from the manual/offline suppression it drives on the map.
        "other alliance" outranks it because it is the stronger reason the gate
        is off the map: clearing the reinforced flag would not bring it back.
        The injected foreign_fn decides; missing or raising => not foreign."""
        if entry.get("status") == "dead":
            return STATUS_DEAD
        fn = getattr(self, "_foreign_fn", None)
        if fn is not None:
            try:
                if fn(entry):
                    return STATUS_FOREIGN
            except Exception:
                pass
        if entry.get("reinforced"):
            return STATUS_REINFORCED
        return entry.get("status") or STATUS_ALIVE

    def _row_values(self, entry):
        # "category" slot → SPECIFIC type (header "Type"); "type" slot → coarse
        # category (header "Category"). See the COLUMNS/HEADINGS note above.
        return (
            entry.get("system_name") or "—",
            self._entry_display_name(entry),
            self._entry_type_name(entry),
            entry.get("category") or "",
            entry.get("source") or "",
            _fmt_last_seen(entry.get("last_seen")),
            self._status_label(entry),
        )

    def _reload_tree(self):
        self._tree.delete(*self._tree.get_children())
        self._entries_by_key = {}
        for entry in self._visible_entries():
            key = entry_key(entry)
            self._entries_by_key[key] = entry
            if entry.get("status") == "dead":
                tags = ("dead",)
            elif entry.get("reinforced"):
                tags = ("reinforced",)
            elif entry.get("source") == "manual":
                tags = ("manual",)
            else:
                tags = ()
            self._tree.insert("", "end", iid=key, values=self._row_values(entry),
                              tags=tags)

    def _apply_filter(self):
        self._reload_tree()

    def _sort_by(self, col):
        if self._sort_col == col:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_col = col
            self._sort_reverse = False
        self._reload_tree()

    def _selected_keys(self):
        return list(self._tree.selection())

    # ── row actions ──────────────────────────────────────────────────────────
    def _on_delete(self):
        keys = self._selected_keys()
        if not keys:
            self._set_status("Select rows to delete.")
            return
        count = len(keys)
        if not messagebox.askyesno(
                "Delete structures",
                f"Delete {count} structure{'s' if count != 1 else ''} from "
                "the local database?", parent=self):
            return
        try:
            n = self.store.remove(keys)
        except Exception as exc:
            log.warning("infra store.remove failed: %s", exc)
            self._set_status("Delete failed.")
            return
        self._on_changed()
        self._reload_tree()
        count = n if isinstance(n, int) else len(keys)
        self._set_status(f"Deleted {count} entr{'y' if count == 1 else 'ies'}.")

    def _on_mark_dead(self):
        keys = self._selected_keys()
        if not keys:
            self._set_status("Select rows to mark dead.")
            return
        count = len(keys)
        if not messagebox.askyesno(
                "Mark dead",
                f"Mark {count} structure{'s' if count != 1 else ''} dead?",
                parent=self):
            return
        with self._store_batch():
            for k in keys:
                try:
                    self.store.set_status(k, "dead")
                except Exception as exc:
                    log.warning("infra store.set_status failed: %s", exc)
        self._on_changed()
        self._reload_tree()
        self._set_status(f"Marked {len(keys)} dead.")

    @contextlib.contextmanager
    def _store_batch(self):
        """One whole-file store write for a bulk action instead of one per row.
        Uses the store's ``deferred_save()`` when it has one (a duck-typed store
        without it keeps today's per-row saves). The batch's exit flush can
        raise: log it, so the Tk callback still refreshes the tree."""
        batch = getattr(self.store, "deferred_save", None)
        if batch is None:
            yield
            return
        try:
            with batch():
                yield
        except Exception as exc:
            log.warning("infra store batched save failed: %s", exc)

    def _on_mark_alive(self):
        """Undo a dead mark (the reaper's or the owner's). Reversible and
        non-destructive -> NO confirm, like the reinforced toggle."""
        keys = self._selected_keys()
        if not keys:
            self._set_status("Select rows to mark alive.")
            return
        with self._store_batch():
            for k in keys:
                try:
                    self.store.set_status(k, "alive")
                except Exception as exc:
                    log.warning("infra store.set_status failed: %s", exc)
        self._on_changed()
        self._reload_tree()
        self._set_status(f"Marked {len(keys)} alive.")

    def _on_toggle_reinforced(self):
        """Toggle the manual reinforced/offline flag on the selected rows.

        Reversible -> NO destructive confirm. If EVERY selected row is already
        reinforced the toggle CLEARS them all; otherwise it MARKS them all. A
        reinforced Ansiblex still exists (its row stays; the Status cell shows
        "reinforced"), but the map bridge layer and jump-range routing suppress
        its bridge line + hop -- the host re-pushes both via ``on_changed``."""
        keys = self._selected_keys()
        if not keys:
            self._set_status("Select rows to flag reinforced.")
            return
        target = not all(
            (self._entries_by_key.get(k) or {}).get("reinforced") for k in keys)
        with self._store_batch():
            for k in keys:
                try:
                    self.store.set_reinforced(k, target)
                except Exception as exc:
                    log.warning("infra store.set_reinforced failed: %s", exc)
        self._on_changed()
        self._reload_tree()
        self._set_status("{v} {n} structure{s} reinforced.".format(
            v="Marked" if target else "Cleared", n=len(keys),
            s="" if len(keys) == 1 else "s"))

    def _on_reverify(self):
        if self.scanner is None:
            return
        keys = self._selected_keys()
        regions = []
        for k in keys:
            entry = self._entries_by_key.get(k)
            rid = entry.get("region_id") if entry else None
            if rid is not None and rid not in regions:
                regions.append(rid)
        if not regions:
            self._set_status("Selected rows have no region to re-verify.")
            return
        started = self.scanner.scan_regions(regions)
        self._set_status("Re-verifying selected region(s)…" if started
                         else "Scanner busy or not authenticated.")

    def _on_scan_now(self):
        if self.scanner is None:
            return
        regions = list(self.store.get_regions())
        if not regions:
            self._set_status("No scan regions configured — add one on the left.")
            return
        started = self.scanner.scan_regions(regions)
        self._set_status("Scanning configured regions…" if started
                         else "Scanner busy or not authenticated.")

    # ── host-facing sinks (host calls these, already _post_ui-marshalled) ─────
    def reload(self):
        """Re-render the structure list from the store. The host calls this when
        data the rows RENDER (but do not own) changes underneath an open dialog —
        today: owner tickers resolving in the background, which arrive in batches
        long after the dialog was built. Cheap (the tree is rebuilt from the
        store) and safe to call at any time on the Tk thread."""
        self._reload_tree()

    def set_scan_status(self, text):
        """Direct status-line setter for the host's scanner callbacks."""
        self._set_status(text)

    def push_scan_progress(self, payload):
        """Format an InfraScanner on_progress payload (plan §3.5) into the
        status line: {"phase","done","total","system","found","errors"}."""
        try:
            p = payload or {}
            self._set_status(
                "Scan {phase}: {done}/{total}  {system}  "
                "found {found}, errors {errors}".format(
                    phase=p.get("phase", ""), done=p.get("done", 0),
                    total=p.get("total", 0), system=p.get("system", ""),
                    found=p.get("found", 0), errors=p.get("errors", 0)))
        except Exception as exc:
            log.warning("infra push_scan_progress failed: %s", exc)

    def push_scan_done(self, report):
        """Format an InfraScanner on_done payload (MergeReport + cancelled/
        resolve_aborted flags) and ALWAYS append the role-gated caveat (§6).

        A non-zero ``reaped`` count gets its OWN clause after the counters
        ("; N no longer found (hidden)") - it is records HIDDEN, not merged, so
        it is kept out of the counter list. The records are preserved and come
        back on the next sighting. Zero/absent/junk adds nothing."""
        r = report or {}
        parts = ", ".join(f"{k} {r.get(k, 0)}" for k in
                          ("added", "updated", "upgraded", "unchanged") if k in r)
        flags = []
        if r.get("cancelled"):
            flags.append("cancelled")
        if r.get("resolve_aborted"):
            flags.append("resolve aborted (403 streak)")
        line = "Scan complete" + (f": {parts}" if parts else "")
        try:
            reaped = int(r.get("reaped") or 0)
        except (TypeError, ValueError):
            reaped = 0
        if reaped > 0:
            line += f"; {reaped} no longer found (hidden)"
        if flags:
            line += " (" + ", ".join(flags) + ")"
        line += "  " + SCAN_CAVEAT
        self._set_status(line)
        self._reload_tree()

    # ── clipboard import (two-phase preview) ─────────────────────────────────
    def _on_import_clipboard(self):
        try:
            text = self._clipboard_get() or ""
        except Exception as exc:
            log.warning("infra clipboard_get failed: %s", exc)
            text = ""
        if not text.strip():
            self._set_status("Clipboard is empty.")
            return
        try:
            summary = self._import_clipboard(text, preview=True)
        except Exception as exc:
            log.warning("infra import preview failed: %s", exc)
            self._set_status("Could not parse clipboard contents.")
            return
        self._open_import_preview(text, summary or {})

    def _open_import_preview(self, text, summary):
        self._close_preview()
        win = tk.Toplevel(self)
        win.title("Import from clipboard")
        win.configure(bg=BG_DARK)
        win.transient(self)
        self._preview_win = win
        self._preview_text = text

        links = summary.get("links", 0)
        npc = summary.get("npc", 0)
        unparsed = summary.get("unparsed", 0)
        by_cat = summary.get("by_category", {}) or {}
        seg = ", ".join(f"{by_cat[c]} {c}" for c in CATEGORIES if by_cat.get(c))
        msg = f"{links} links"
        if seg:
            msg += f": {seg}"
        msg += (f" — {npc} NPC (excluded by default), "
                f"{unparsed} unparsed — Import?")
        tk.Label(win, text=msg, bg=BG_DARK, fg=FG_TEXT, wraplength=460,
                 justify="left").pack(padx=12, pady=(12, 6), anchor="w")

        self._preview_include_npc = tk.BooleanVar(win, False)
        ttk.Checkbutton(win, text="Include NPC stations",
                        variable=self._preview_include_npc).pack(
            anchor="w", padx=12)

        btns = tk.Frame(win, bg=BG_DARK)
        btns.pack(fill=tk.X, padx=12, pady=10)
        ttk.Button(btns, text="Import", style="Dark.TButton",
                   command=self._confirm_import).pack(side=tk.RIGHT, padx=(4, 0))
        ttk.Button(btns, text="Cancel", style="Dark.TButton",
                   command=self._close_preview).pack(side=tk.RIGHT)
        center_over(win, self)          # over the manager, not a screen corner

    def _confirm_import(self):
        text = getattr(self, "_preview_text", "")
        include = bool(self._preview_include_npc.get()) \
            if getattr(self, "_preview_include_npc", None) is not None else False
        try:
            result = self._import_clipboard(text, include_npc=include)
        except Exception as exc:
            log.warning("infra clipboard import failed: %s", exc)
            self._set_status("Import failed.")
            return
        report = (result or {}).get("report") or {}
        self._close_preview()
        self._on_changed()
        self._reload_tree()
        self._set_status(
            "Imported clipboard: +{a} added, {u} updated, {g} upgraded.".format(
                a=report.get("added", 0), u=report.get("updated", 0),
                g=report.get("upgraded", 0)))

    def _close_preview(self):
        win = getattr(self, "_preview_win", None)
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
        self._preview_win = None

    # ── manual add ───────────────────────────────────────────────────────────
    def _open_add_manual(self):
        win = tk.Toplevel(self)
        win.title("Add structure (manual)")
        win.configure(bg=BG_DARK)
        win.transient(self)
        self._manual_win = win
        self._manual_system_var = tk.StringVar(win, "")
        self._manual_name_var = tk.StringVar(win, "")
        self._manual_cat_var = tk.StringVar(win, MANUAL_CATEGORIES[0])

        form = tk.Frame(win, bg=BG_DARK)
        form.pack(padx=12, pady=12)
        tk.Label(form, text="System", bg=BG_DARK, fg=FG_TEXT).grid(
            row=0, column=0, sticky="w", pady=3)
        ttk.Combobox(form, textvariable=self._manual_system_var,
                     values=self._system_names, width=26).grid(
            row=0, column=1, pady=3, padx=(6, 0))
        tk.Label(form, text="Name", bg=BG_DARK, fg=FG_TEXT).grid(
            row=1, column=0, sticky="w", pady=3)
        ttk.Entry(form, textvariable=self._manual_name_var, width=28).grid(
            row=1, column=1, pady=3, padx=(6, 0))
        tk.Label(form, text="Category", bg=BG_DARK, fg=FG_TEXT).grid(
            row=2, column=0, sticky="w", pady=3)
        ttk.Combobox(form, textvariable=self._manual_cat_var,
                     values=list(MANUAL_CATEGORIES), width=26,
                     state="readonly").grid(row=2, column=1, pady=3, padx=(6, 0))

        btns = tk.Frame(win, bg=BG_DARK)
        btns.pack(fill=tk.X, padx=12, pady=(0, 10))
        ttk.Button(btns, text="Add", style="Dark.TButton",
                   command=self._submit_manual).pack(side=tk.RIGHT, padx=(4, 0))
        ttk.Button(btns, text="Cancel", style="Dark.TButton",
                   command=win.destroy).pack(side=tk.RIGHT)
        center_over(win, self)          # over the manager, not a screen corner

    def _submit_manual(self):
        name = (self._manual_name_var.get() or "").strip()
        system = (self._manual_system_var.get() or "").strip()
        category = (self._manual_cat_var.get() or "unknown").strip()
        if not name:
            self._set_status("Name is required for a manual entry.")
            return
        entry = {"name": name, "type_id": None, "structure_id": None,
                 "category": category, "system_name": system,
                 "gate_to_system_name": None}
        try:
            self._import_manual(entry)
        except Exception as exc:
            log.warning("infra manual add failed: %s", exc)
            self._set_status("Manual add failed.")
            return
        win = getattr(self, "_manual_win", None)
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
        self._manual_win = None
        self._on_changed()
        self._reload_tree()
        self._set_status(f"Added manual entry: {name}")

    # ── edit (name only for manual rows; notes for any row) ──────────────────
    def _on_edit_selected(self):
        keys = self._selected_keys()
        if not keys:
            return
        entry = self._entries_by_key.get(keys[0])
        if entry is not None:
            self._open_edit(entry)

    def _open_edit(self, entry):
        win = tk.Toplevel(self)
        win.title("Edit structure")
        win.configure(bg=BG_DARK)
        win.transient(self)
        self._edit_win = win
        self._edit_entry = entry
        is_manual = (entry.get("source") == "manual")

        form = tk.Frame(win, bg=BG_DARK)
        form.pack(padx=12, pady=12)
        tk.Label(form, text="Name", bg=BG_DARK, fg=FG_TEXT).grid(
            row=0, column=0, sticky="w", pady=3)
        self._edit_name_var = tk.StringVar(win, entry.get("name", "") or "")
        self._edit_name_entry = ttk.Entry(form, textvariable=self._edit_name_var,
                                          width=32)
        self._edit_name_entry.grid(row=0, column=1, pady=3, padx=(6, 0))
        if not is_manual:
            # Imported rows: name is authoritative from the source — notes only.
            self._edit_name_entry.config(state="disabled")

        tk.Label(form, text="Notes", bg=BG_DARK, fg=FG_TEXT).grid(
            row=1, column=0, sticky="w", pady=3)
        self._edit_notes_var = tk.StringVar(win, entry.get("notes", "") or "")
        ttk.Entry(form, textvariable=self._edit_notes_var, width=32).grid(
            row=1, column=1, pady=3, padx=(6, 0))
        if not is_manual:
            tk.Label(form, text="(imported row — notes only)",
                     bg=BG_DARK, fg=FG_DIM).grid(
                row=2, column=1, sticky="w", padx=(6, 0))

        btns = tk.Frame(win, bg=BG_DARK)
        btns.pack(fill=tk.X, padx=12, pady=(0, 10))
        ttk.Button(btns, text="Save", style="Dark.TButton",
                   command=self._save_edit).pack(side=tk.RIGHT, padx=(4, 0))
        ttk.Button(btns, text="Cancel", style="Dark.TButton",
                   command=win.destroy).pack(side=tk.RIGHT)
        center_over(win, self)          # over the manager, not a screen corner

    def _save_edit(self):
        entry = getattr(self, "_edit_entry", None)
        if entry is None:
            return
        old_key = entry_key(entry)
        notes = (self._edit_notes_var.get() or "").strip()
        is_manual = (entry.get("source") == "manual")
        new_name = (self._edit_name_var.get() or "").strip()
        try:
            if is_manual and new_name and new_name != (entry.get("name") or ""):
                # Rename a manual row: no store rename primitive exists, so drop
                # the old (name-keyed) record and re-add via import_manual with
                # the new name + notes.
                self.store.remove([old_key])
                self._import_manual({
                    "name": new_name, "type_id": None, "structure_id": None,
                    "category": entry.get("category", "unknown"),
                    "system_name": entry.get("system_name", "") or "",
                    "gate_to_system_name": entry.get("gate_to_system_name"),
                    "notes": notes})
            else:
                self.store.set_notes(old_key, notes)
        except Exception as exc:
            log.warning("infra edit save failed: %s", exc)
            self._set_status("Save failed.")
            return
        win = getattr(self, "_edit_win", None)
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
        self._edit_win = None
        self._on_changed()
        self._reload_tree()
        self._set_status("Saved.")

    # ── right-click menu (mirrors the row toolbar) ───────────────────────────
    def _on_tree_right_click(self, evt):
        row = self._tree.identify_row(evt.y)
        if row and row not in self._tree.selection():
            self._tree.selection_set(row)
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="Edit…", command=self._on_edit_selected)
        menu.add_command(label="Re-verify selected", command=self._on_reverify)
        menu.add_command(label="Mark dead", command=self._on_mark_dead)
        menu.add_command(label="Mark alive", command=self._on_mark_alive)
        menu.add_command(label="Toggle reinforced",
                         command=self._on_toggle_reinforced)
        menu.add_command(label="Delete", command=self._on_delete)
        post_throwaway_menu(menu, evt.x_root, evt.y_root)   # built per click

    # ── region config ────────────────────────────────────────────────────────
    def _on_region_type(self, _evt=None):
        typed = (self._region_combo.get() or "").casefold()
        matches = [n for _r, n in self._regions_catalog if typed in n.casefold()]
        self._region_combo.config(
            values=matches or [n for _r, n in self._regions_catalog])

    def _on_region_selected(self):
        """AutocompleteEntry on_select hook. The widget has already inserted the
        picked region name into the entry (feeding the Add button), exactly like
        choosing a value in the old combobox; reflect it in the status line. The
        user still commits with Add / Enter — a selection alone does not add."""
        name = (self._region_combo.get() or "").strip()
        if name:
            self._set_status(f"Region '{name}' selected — press Enter or click Add.")

    def _on_add_region(self, _evt=None):
        name = (self._region_combo.get() or "").strip()
        rid = next((r for r, n in self._regions_catalog if n == name), None)
        if rid is None:
            self._set_status(f"Unknown region: {name or '(blank)'}")
            return
        current = list(self.store.get_regions())
        if rid not in current:
            current.append(rid)
            self.store.set_regions(current)
        self._refresh_regions()
        self._set_status(f"Added scan region: {name}")

    def _on_default_regions(self):
        """Fill the scan-region list from the injected default-scope provider.

        ADDITIVE, deliberately: a user who curated regions presses this to top
        up their scope, not to have it replaced. That also makes the common case
        (an empty list) identical to a replace. Order is preserved — the
        provider puts the staging's OWN region first, and it stays first.
        """
        if self._default_regions_fn is None:
            self._set_status("No staging system set — configure one in Settings.")
            return
        try:
            defaults = list(self._default_regions_fn() or [])
        except Exception as exc:
            log.warning("infra default scan regions failed: %s", exc)
            self._set_status("Could not work out the default scan regions.")
            return
        if not defaults:
            self._set_status(
                "No staging system set (or it has no region) — "
                "configure one in Settings.")
            return
        current = list(self.store.get_regions())
        added = [rid for rid in defaults if rid not in current]
        if added:
            self.store.set_regions(current + added)
        self._refresh_regions()
        if added:
            names = ", ".join(self._region_name.get(int(rid), f"Region {rid}")
                              for rid in added)
            self._set_status(f"Added {len(added)} scan region(s): {names}")
        else:
            self._set_status("Scan regions already cover the staging default.")

    def _on_remove_region(self):
        sel = self._region_list.curselection()
        if not sel:
            self._set_status("Select a region to remove.")
            return
        rid = self._region_rows[sel[0]]
        self.store.set_regions([r for r in self.store.get_regions() if r != rid])
        self._refresh_regions()
        self._set_status(
            f"Removed scan region: {self._region_name.get(rid, rid)}")

    def _refresh_regions(self):
        self._region_list.delete(0, tk.END)
        self._region_rows = []
        try:
            reg_state = (self.store.scan_state() or {}).get("regions", {}) or {}
        except Exception as exc:
            log.warning("infra scan_state failed: %s", exc)
            reg_state = {}
        for rid in self.store.get_regions():
            name = self._region_name.get(int(rid), f"Region {rid}")
            iso = reg_state.get(rid) or reg_state.get(str(rid))
            when = _fmt_last_seen(iso) if iso else "never"
            self._region_list.insert(tk.END, f"{name}   last scan: {when}")
            self._region_rows.append(int(rid))
