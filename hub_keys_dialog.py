"""Non-grabbing FC keys and groups management dialog for FCTool.

FCTool-only module (never imported by ``pilot_gui.py``).
Obeys the FCTool modal invariant: NEVER calls ``grab_set()``.
Zero network calls on the Tk thread. Keys live only in the open
one-time key dialog and are copied to the clipboard only by a button click.
"""
from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, ttk
from typing import Any, Callable

import ui_helpers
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
)

log = logging.getLogger(__name__)

_FONT = ("Consolas", 9)
_FONT_BOLD = ("Consolas", 9, "bold")
_TREE_STYLE = "HubKeys.Treeview"

# Centralized setup-message texts (easy for the hub owner to edit).
FCTOOL_DOWNLOAD_URL = "https://github.com/kirejen-byte/FCtool/releases/latest"
TAILSCALE_DOWNLOAD_URL = "https://tailscale.com/download"
TAILSCALE_INVITE_PLACEHOLDER = "<Tailscale invite from the hub owner>"
SETUP_MESSAGE_TEMPLATE = (
    "FCTool Hub setup{group_line}\n"
    "1. Download FCTool: {download_url}\n"
    "2. Install Tailscale: {tailscale_url}\n"
    "3. Join the tailnet: {tailscale_invite}\n"
    "4. Open FCTool: Settings > Fleet hub: tick \"Use a fleet hub\", then click \"Open hub setup\"\n"
    "5. Hub URL: {hub_url}\n"
    "6. Org FC Key: {api_key}\n"
    "7. Click Save\n"
    "Keep the key private."
)
KEY_ONCE_WARNING = "This key is shown only once. If it gets lost, use New key."
KEY_SAVE_FAILED_WARNING = (
    "Could not save your new key to your settings file.\n"
    "Copy and save it now — it is shown only once, and your old key stops working "
    "as soon as FCTool uses the new one."
)


def _configure_tree_style(win: tk.Misc) -> int:
    """Configure a dark Treeview style whose row height tracks DPI font metrics."""
    style = ttk.Style(win)
    linespace = tkfont.Font(root=win, font=_FONT).metrics("linespace")
    rowheight = max(20, int(linespace) + 6)
    style.configure(
        _TREE_STYLE,
        background=BG_ENTRY,
        fieldbackground=BG_ENTRY,
        foreground=FG_TEXT,
        bordercolor=BORDER_COLOR,
        borderwidth=0,
        font=_FONT,
        rowheight=rowheight,
    )
    style.map(
        _TREE_STYLE,
        background=[("selected", BG_SELECT)],
        foreground=[("selected", FG_WHITE)],
    )
    style.configure(
        f"{_TREE_STYLE}.Heading",
        background=BG_PANEL,
        foreground=FG_ACCENT,
        font=_FONT_BOLD,
        relief="flat",
    )
    style.map(
        f"{_TREE_STYLE}.Heading",
        background=[("active", BG_ENTRY)],
    )
    return rowheight


def format_setup_message(
    hub_url: str,
    api_key: str,
    *,
    callsign: str = "",
    group_name: str = "",
) -> str:
    """Build a ready-to-paste setup message for a co-FC."""
    g = str(group_name or "").strip()
    c = str(callsign or "").strip()
    if g and c:
        group_line = f" ({g} — {c})"
    elif g:
        group_line = f" ({g})"
    elif c:
        group_line = f" ({c})"
    else:
        group_line = ""
    return SETUP_MESSAGE_TEMPLATE.format(
        group_line=group_line,
        download_url=FCTOOL_DOWNLOAD_URL,
        tailscale_url=TAILSCALE_DOWNLOAD_URL,
        tailscale_invite=TAILSCALE_INVITE_PLACEHOLDER,
        hub_url=str(hub_url or "").strip(),
        api_key=str(api_key or "").strip(),
    )


def parse_fc_list_text(text: str) -> list[str]:
    """Parse plain-text FC list (one name per line).

    Skips empty lines, lines starting with ``#``, and case-insensitive duplicates,
    preserving first-seen order.
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        cf = line.casefold()
        if cf in seen:
            continue
        seen.add(cf)
        out.append(line)
    return out


def format_fc_list_text(entries: list[dict[str, Any]]) -> str:
    """Format FC list entries as plain text (one name per line)."""
    names = [str(e.get("name") or "").strip() for e in (entries or ()) if isinstance(e, dict)]
    return "\n".join(nm for nm in names if nm)


def plan_fc_list_paste(
    names: list[str],
    resolved_map: dict[str, tuple[int, str]] | dict[str, int],
    existing_ids: set[int],
    *,
    max_entries: int | None = None,
) -> dict[str, Any]:
    """Compute preview counts and additions for pasting names into the FC list.

    Never removes existing entries. Counts duplicates once.
    """
    import hub_protocol

    cap = int(max_entries if max_entries is not None else hub_protocol.MAX_FC_LIST_ENTRIES)
    norm_res: dict[str, tuple[int, str]] = {}
    for k, v in (resolved_map or {}).items():
        cf = str(k or "").strip().casefold()
        if not cf:
            continue
        if isinstance(v, tuple) and len(v) == 2:
            cid, disp = int(v[0]), str(v[1]).strip()
        elif isinstance(v, int) and not isinstance(v, bool):
            cid, disp = int(v), str(k).strip()
        else:
            continue
        if cid >= 1 and disp:
            norm_res[cf] = (cid, disp)

    to_add: list[dict[str, Any]] = []
    seen_new_ids: set[int] = set()
    already_count = 0
    not_found: list[str] = []
    for nm in parse_fc_list_text("\n".join(names or ())):
        match = norm_res.get(nm.casefold())
        if match is None:
            not_found.append(nm)
            continue
        cid, disp = match
        if cid in existing_ids or cid in seen_new_ids:
            already_count += 1
            continue
        seen_new_ids.add(cid)
        to_add.append({"character_id": cid, "name": disp})

    total = len(to_add) + already_count + len(not_found)
    over_limit = (len(existing_ids) + len(to_add)) > cap
    # D10(e): Keep summary label concise; full not-found list goes in a scrolling box.
    summary = (
        f"{total} names: {len(to_add)} new, "
        f"{already_count} already on the list, "
        f"{len(not_found)} not found"
    )
    if over_limit:
        summary = (
            f"Too many entries: {len(existing_ids)} on list + {len(to_add)} new "
            f"exceeds the {cap} limit. " + summary
        )
    return {
        "to_add": to_add,
        "already_count": already_count,
        "not_found": not_found,
        "over_limit": over_limit,
        "summary": summary,
    }


def resolve_character_names_public(
    names: list[str],
) -> tuple[dict[str, tuple[int, str]], list[str], str]:
    """Resolve exact EVE character names via PUBLIC ``/universe/ids/`` (zero tokens).

    Returns ``(resolved_map, failed_names, error_msg)`` where ``resolved_map``
    maps ``name.casefold() -> (character_id, canonical_name)``.
    """
    from esi_auth import ESIAuth

    cleaned = parse_fc_list_text("\n".join(names or ()))
    out: dict[str, tuple[int, str]] = {}
    failed: list[str] = []
    err_msg = ""

    def _run_chunk(chunk: list[str]) -> None:
        nonlocal err_msg
        if not chunk:
            return
        if len(chunk) > 500:
            for i in range(0, len(chunk), 500):
                _run_chunk(chunk[i : i + 500])
            return
        data, status = ESIAuth.esi_post_public_ex("/universe/ids/", chunk)
        if isinstance(data, dict):
            want = {n.casefold() for n in chunk}
            for entry in data.get("characters") or ():
                if not isinstance(entry, dict):
                    continue
                cid = entry.get("id")
                nm = str(entry.get("name") or "").strip()
                if isinstance(cid, int) and not isinstance(cid, bool) and cid >= 1 and nm:
                    if nm.casefold() in want:
                        out[nm.casefold()] = (cid, nm)
            return
        if data is True:
            return
        if status in (400, 404):
            if len(chunk) == 1:
                return
            mid = len(chunk) // 2
            _run_chunk(chunk[:mid])
            _run_chunk(chunk[mid:])
            return
        failed.extend(chunk)
        if not err_msg:
            err_msg = "Could not reach EVE to look up names."

    _run_chunk(cleaned)
    return out, failed, err_msg


class _FcListPasteDialog:
    """Non-modal paste preview dialog for adding names to the FC list."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        existing_ids: set[int],
        get_existing_ids: Callable[[], set[int]] | None = None,
        resolve_names: Callable[[list[str]], tuple[dict[str, tuple[int, str]], list[str], str]],
        on_add: Callable[..., None],
        post_ui: Callable[..., Any],
        subtitle: str = "",
    ) -> None:
        self._existing_ids = set(existing_ids)
        self._get_existing_ids = get_existing_ids
        self._resolve_names = resolve_names
        self._on_add = on_add
        self._post_ui = post_ui
        self._to_add: list[dict[str, Any]] = []
        self._checked_text: str | None = None
        self._last_seen_text: str = ""
        self._text_gen = 0
        self._closed = False
        self._checking = False
        self._saving = False

        win = tk.Toplevel(parent)
        self.win = win
        win.title("Paste FC list")
        win.configure(bg=BG_DARK)
        try:
            win.transient(parent)
        except tk.TclError:
            pass
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda _e: self.close())

        box = tk.Frame(
            win, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        box.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        if subtitle:
            tk.Label(box, text=subtitle, font=_FONT, fg=FG_DIM, bg=BG_PANEL, anchor="w").pack(
                fill=tk.X, padx=10, pady=(8, 0)
            )
        tk.Label(
            box,
            text="Paste one character name per line (lines starting with # are skipped):",
            font=_FONT, fg=FG_TEXT, bg=BG_PANEL, anchor="w",
        ).pack(fill=tk.X, padx=10, pady=(8, 4))

        self._txt = tk.Text(
            box, width=48, height=10, bg=BG_ENTRY, fg=FG_TEXT,
            insertbackground=FG_WHITE, font=_FONT,
        )
        self._txt.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 6))
        self._txt.bind("<<Modified>>", self._on_text_modified)

        self._summary_lbl = tk.Label(
            box, text="", font=_FONT, fg=FG_DIM, bg=BG_PANEL,
            anchor="w", justify=tk.LEFT, wraplength=420,
        )
        self._summary_lbl.pack(fill=tk.X, padx=10, pady=(0, 4))

        # D10(e): Scrolling read-only box for ALL not-found names so buttons never clip.
        self._nf_wrap = tk.Frame(box, bg=BG_PANEL)
        self._nf_lbl = tk.Label(
            self._nf_wrap, text="Not found:", font=_FONT, fg=FG_ORANGE, bg=BG_PANEL, anchor="w"
        )
        self._nf_lbl.pack(fill=tk.X)
        nf_inner = tk.Frame(self._nf_wrap, bg=BG_PANEL)
        nf_inner.pack(fill=tk.X)
        self._nf_txt = tk.Text(
            nf_inner, width=48, height=4, wrap=tk.WORD,
            bg=BG_ENTRY, fg=FG_ORANGE, font=_FONT, state=tk.DISABLED,
        )
        nf_vsb = ttk.Scrollbar(nf_inner, orient=tk.VERTICAL, command=self._nf_txt.yview)
        self._nf_txt.configure(yscrollcommand=nf_vsb.set)
        self._nf_txt.pack(side=tk.LEFT, fill=tk.X, expand=True)
        nf_vsb.pack(side=tk.RIGHT, fill=tk.Y)

        btns = tk.Frame(box, bg=BG_PANEL)
        btns.pack(fill=tk.X, padx=10, pady=(4, 8))
        self._btn_check = ttk.Button(
            btns, text="Check names", style="Dark.TButton", command=self._on_check
        )
        self._btn_check.pack(side=tk.LEFT, padx=(0, 6))
        self._btn_add = ttk.Button(
            btns, text="Add 0", style="Green.TButton", state=tk.DISABLED, command=self._on_commit
        )
        self._btn_add.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btns, text="Cancel", style="Dark.TButton", command=self.close).pack(side=tk.RIGHT)

        ui_helpers.center_over(win, parent)
        try:
            self._txt.focus_set()
        except tk.TclError:
            pass

    def _set_not_found(self, not_found: list[str]) -> None:
        if not_found:
            self._nf_txt.configure(state=tk.NORMAL)
            self._nf_txt.delete("1.0", tk.END)
            self._nf_txt.insert("1.0", "\n".join(not_found))
            self._nf_txt.configure(state=tk.DISABLED)
            if not self._nf_wrap.winfo_manager():
                self._nf_wrap.pack(fill=tk.X, padx=10, pady=(0, 4), after=self._summary_lbl)
        else:
            self._nf_txt.configure(state=tk.NORMAL)
            self._nf_txt.delete("1.0", tk.END)
            self._nf_txt.configure(state=tk.DISABLED)
            if self._nf_wrap.winfo_manager():
                self._nf_wrap.pack_forget()

    def _on_text_modified(self, _event: Any = None) -> None:
        if self._closed:
            return
        try:
            if not self._txt.edit_modified():
                return
            self._txt.edit_modified(False)
            cur = self._txt.get("1.0", "end-1c")
        except tk.TclError:
            return
        if cur == self._last_seen_text:
            return
        self._last_seen_text = cur
        # D8: Any change to the text invalidates the previous check and disables Add.
        self._text_gen += 1
        self._to_add = []
        self._checked_text = None
        self._set_not_found([])
        try:
            self._btn_add.configure(text="Add 0", state=tk.DISABLED)
            self._summary_lbl.configure(text="", fg=FG_DIM)
        except tk.TclError:
            pass

    def _on_check(self) -> None:
        if self._checking or self._saving:
            return
        try:
            self._txt.edit_modified(False)
        except tk.TclError:
            pass
        raw_text = self._txt.get("1.0", "end-1c")
        self._last_seen_text = raw_text
        names = parse_fc_list_text(raw_text)
        self._text_gen += 1
        gen = self._text_gen
        self._checked_text = None
        self._set_not_found([])
        if not names:
            self._to_add = []
            self._btn_add.configure(text="Add 0", state=tk.DISABLED)
            self._summary_lbl.configure(text="No names found.", fg=FG_ORANGE)
            return
        self._checking = True
        self._btn_check.configure(state=tk.DISABLED)
        self._btn_add.configure(text="Add 0", state=tk.DISABLED)
        self._summary_lbl.configure(text=f"Checking {len(names)} names with EVE...", fg=FG_DIM)

        def _work() -> None:
            try:
                resolved, failed, err = self._resolve_names(names)
            except Exception:
                resolved, failed, err = {}, list(names), "Could not reach EVE to look up names."
            self._post_ui(self._on_check_done, gen, raw_text, names, resolved, failed, err)

        threading.Thread(target=_work, daemon=True, name="fc-list-resolve").start()

    def _on_check_done(
        self,
        gen: int,
        raw_text: str,
        names: list[str],
        resolved: dict[str, tuple[int, str]],
        failed: list[str],
        err: str,
    ) -> None:
        if self._closed:
            return
        self._checking = False
        self._btn_check.configure(state=tk.NORMAL)
        # D8: Drop any answer for an older text.
        cur_text = self._txt.get("1.0", "end-1c")
        if gen != self._text_gen or raw_text != cur_text:
            return
        if failed or err:
            self._to_add = []
            self._checked_text = None
            self._set_not_found([])
            self._btn_add.configure(text="Add 0", state=tk.DISABLED)
            self._summary_lbl.configure(
                text=err or "Could not reach EVE to look up names.", fg=FG_RED
            )
            return
        # D10(a): Count against the live FC list as it stands right now.
        live_ids = (
            set(self._get_existing_ids())
            if self._get_existing_ids is not None
            else self._existing_ids
        )
        plan = plan_fc_list_paste(names, resolved, live_ids)
        self._to_add = list(plan["to_add"])
        self._checked_text = raw_text
        self._set_not_found(list(plan["not_found"]))
        n_add = len(self._to_add)
        over_limit = bool(plan.get("over_limit"))
        self._btn_add.configure(
            text=f"Add {n_add}",
            state=(tk.NORMAL if (n_add > 0 and not over_limit) else tk.DISABLED),
        )
        self._summary_lbl.configure(
            text=plan["summary"],
            fg=(FG_RED if over_limit else (FG_GREEN if n_add > 0 else FG_ORANGE)),
        )

    def _on_commit(self) -> None:
        if self._saving or self._checking or not self._to_add:
            return
        # D8: Refuse to add if text changed after check.
        if self._checked_text is None or self._txt.get("1.0", "end-1c") != self._checked_text:
            self._to_add = []
            self._btn_add.configure(text="Add 0", state=tk.DISABLED)
            return
        batch = list(self._to_add)
        self._saving = True
        self._btn_check.configure(state=tk.DISABLED)
        self._btn_add.configure(state=tk.DISABLED)
        self._summary_lbl.configure(text="Saving...", fg=FG_DIM)

        def _done(ok: bool, err: str = "") -> None:
            if self._closed:
                return
            self._saving = False
            if ok:
                # D7: Close paste window ONLY after the save has worked.
                self.close()
                return
            self._btn_check.configure(state=tk.NORMAL)
            still_match = (
                self._checked_text is not None
                and self._txt.get("1.0", "end-1c") == self._checked_text
                and bool(self._to_add)
            )
            self._btn_add.configure(state=(tk.NORMAL if still_match else tk.DISABLED))
            self._summary_lbl.configure(text=err or "Could not save FC list.", fg=FG_RED)

        try:
            self._on_add(batch, _done)
        except TypeError:
            self._on_add(batch)
            _done(True, "")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.win.winfo_exists():
                self.win.destroy()
        except tk.TclError:
            pass


def _format_since(raw: Any) -> str:
    s = str(raw or "").strip()
    return s[:10] if len(s) >= 10 else s


def _role_display(role: Any) -> str:
    return "admin" if str(role or "").strip().lower() == "admin" else "FC"


def _copy_to_clipboard(widget: tk.Misc, text: str) -> None:
    try:
        widget.clipboard_clear()
        widget.clipboard_append(str(text))
        widget.update_idletasks()
    except tk.TclError:
        pass


class KeyOnceDialog:
    """Non-grabbing one-time key display dialog."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        callsign: str,
        api_key: str,
        hub_url: str,
        group_name: str = "",
        save_failed: bool = False,
        copy_text: Callable[[str], None] | None = None,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self._callsign = str(callsign or "").strip()
        self._group_name = str(group_name or "").strip()
        self._hub_url = str(hub_url or "").strip()
        self._api_key = str(api_key or "").strip()
        self._copy_text_cb = copy_text
        self._on_close_cb = on_close

        win = tk.Toplevel(parent)
        self.win = win
        win.title("New FC key")
        win.resizable(False, False)
        win.configure(bg=BG_DARK)
        try:
            win.transient(parent)
        except tk.TclError:
            pass
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda _e: self.close())

        box = tk.Frame(
            win, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        box.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        header = f"FC: {self._callsign}" if self._callsign else "New FC key"
        if self._group_name:
            header = f"{header}  ({self._group_name})"
        tk.Label(
            box, text=header, font=_FONT_BOLD, fg=FG_WHITE, bg=BG_PANEL, anchor="w"
        ).pack(fill=tk.X, padx=10, pady=(10, 4))

        warn_text = KEY_SAVE_FAILED_WARNING if save_failed else KEY_ONCE_WARNING
        warn_color = FG_RED if save_failed else FG_ORANGE
        tk.Label(
            box, text=warn_text, font=_FONT, fg=warn_color, bg=BG_PANEL,
            anchor="w", justify=tk.LEFT, wraplength=480,
        ).pack(fill=tk.X, padx=10, pady=(0, 8))

        self._key_var = tk.StringVar(value=self._api_key)
        self._key_entry = tk.Entry(
            box, textvariable=self._key_var, font=_FONT, bg=BG_ENTRY,
            fg=FG_WHITE, readonlybackground=BG_ENTRY, state="readonly",
            width=54, relief=tk.RIDGE, bd=1,
        )
        self._key_entry.pack(fill=tk.X, padx=10, pady=(0, 8))

        btn_row = tk.Frame(box, bg=BG_PANEL)
        btn_row.pack(fill=tk.X, padx=10, pady=(0, 6))
        self._btn_copy_msg = ttk.Button(
            btn_row, text="Copy setup message", style="Dark.TButton",
            command=self._on_copy_message,
        )
        self._btn_copy_msg.pack(side=tk.LEFT, padx=(0, 6))
        self._btn_copy_key = ttk.Button(
            btn_row, text="Copy key only", style="Dark.TButton",
            command=self._on_copy_key,
        )
        self._btn_copy_key.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            btn_row, text="Close", style="Dark.TButton", command=self.close
        ).pack(side=tk.RIGHT)

        self._status_lbl = tk.Label(
            box, text="", font=_FONT, fg=FG_GREEN, bg=BG_PANEL, anchor="w"
        )
        self._status_lbl.pack(fill=tk.X, padx=10, pady=(0, 8))

        ui_helpers.center_over(self.win, parent)

    def exists(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def _do_copy(self, text: str) -> None:
        if self._copy_text_cb is not None:
            self._copy_text_cb(text)
        else:
            _copy_to_clipboard(self.win, text)

    def _on_copy_message(self) -> None:
        if not self._api_key:
            return
        msg = format_setup_message(
            self._hub_url,
            self._api_key,
            callsign=self._callsign,
            group_name=self._group_name,
        )
        self._do_copy(msg)
        try:
            self._status_lbl.configure(text="Copied setup message.", fg=FG_GREEN)
        except tk.TclError:
            pass

    def _on_copy_key(self) -> None:
        if not self._api_key:
            return
        self._do_copy(self._api_key)
        try:
            self._status_lbl.configure(text="Copied key.", fg=FG_GREEN)
        except tk.TclError:
            pass

    def close(self) -> None:
        # Drop the plaintext key from memory and widget on close.
        self._api_key = ""
        try:
            self._key_var.set("")
        except tk.TclError:
            pass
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


class _SmallPromptDialog:
    """Non-grabbing single- or two-field prompt dialog."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        title: str,
        fields: list[tuple[str, str]],
        ok_text: str,
        on_submit: Callable[[list[str]], None],
        subtitle: str = "",
    ) -> None:
        self._on_submit = on_submit
        self._vars: list[tk.StringVar] = []
        self._subtitle = str(subtitle or "").strip()

        win = tk.Toplevel(parent)
        self.win = win
        win.title(title)
        win.resizable(False, False)
        win.configure(bg=BG_DARK)
        try:
            win.transient(parent)
        except tk.TclError:
            pass
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda _e: self.close())

        box = tk.Frame(
            win, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        box.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        if self._subtitle:
            tk.Label(
                box, text=self._subtitle, font=_FONT, fg=FG_DIM, bg=BG_PANEL,
                anchor="w",
            ).pack(fill=tk.X, padx=10, pady=(8, 0))

        first_entry: tk.Entry | None = None
        for label_text, initial in fields:
            row = tk.Frame(box, bg=BG_PANEL)
            row.pack(fill=tk.X, padx=10, pady=(8, 2))
            tk.Label(
                row, text=label_text, font=_FONT, fg=FG_TEXT, bg=BG_PANEL,
                width=14, anchor="w",
            ).pack(side=tk.LEFT)
            var = tk.StringVar(value=initial)
            entry = tk.Entry(
                row, textvariable=var, font=_FONT, bg=BG_ENTRY,
                fg=FG_WHITE, insertbackground=FG_WHITE, width=30,
                relief=tk.RIDGE, bd=1,
            )
            entry.pack(side=tk.LEFT, padx=(4, 0))
            entry.bind("<Return>", lambda _e: self._submit())
            if first_entry is None:
                first_entry = entry
            self._vars.append(var)

        self._err_lbl = tk.Label(
            box, text="", font=_FONT, fg=FG_RED, bg=BG_PANEL, anchor="w"
        )
        self._err_lbl.pack(fill=tk.X, padx=10, pady=(4, 2))

        btns = tk.Frame(box, bg=BG_PANEL)
        btns.pack(fill=tk.X, padx=10, pady=(4, 8))
        ttk.Button(
            btns, text=ok_text, style="Dark.TButton", command=self._submit
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            btns, text="Cancel", style="Dark.TButton", command=self.close
        ).pack(side=tk.RIGHT)

        ui_helpers.center_over(self.win, parent)
        if first_entry is not None:
            try:
                first_entry.focus_set()
            except tk.TclError:
                pass

    def _submit(self) -> None:
        vals = [v.get().strip() for v in self._vars]
        if any(not v for v in vals):
            try:
                self._err_lbl.configure(text="Please fill in all fields.")
            except tk.TclError:
                pass
            return
        cb = self._on_submit
        self.close()
        cb(vals)

    def close(self) -> None:
        try:
            if self.win.winfo_exists():
                self.win.destroy()
        except tk.TclError:
            pass


class HubKeysDialog:
    """Non-grabbing dialog for managing FC keys (and groups for hub admins)."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        client: Any,
        me_info: dict[str, Any],
        hub_url: str,
        copy_text: Callable[[str], None] | None = None,
        on_own_key_replaced: Callable[..., Any] | None = None,
        on_own_key_replace_failed: Callable[..., Any] | None = None,
        on_self_demoted: Callable[[], None] | None = None,
        on_close: Callable[[], None] | None = None,
        post_ui: Callable[..., Any] | None = None,
        app_post_ui: Callable[..., Any] | None = None,
        begin_own_replace: Callable[[], bool] | None = None,
        end_own_replace: Callable[[], None] | None = None,
        is_own_replace_inflight: Callable[[], bool] | None = None,
        get_hub_creds: Callable[[], tuple[str, str]] | None = None,
        resolve_names: Callable[[list[str]], tuple[dict[str, tuple[int, str]], list[str], str]] | None = None,
    ) -> None:
        self._client = client
        self._me_info = dict(me_info or {})
        self._hub_url = str(hub_url or "").strip()
        self._copy_text_cb = copy_text
        self._on_own_key_replaced = on_own_key_replaced
        self._on_own_key_replace_failed = on_own_key_replace_failed
        self._on_self_demoted = on_self_demoted
        self._on_close_cb = on_close
        self._ext_post_ui = post_ui
        self._app_post_ui = app_post_ui if app_post_ui is not None else post_ui
        self._begin_own_replace = begin_own_replace
        self._end_own_replace = end_own_replace
        self._is_own_replace_inflight = is_own_replace_inflight
        self._get_hub_creds = get_hub_creds
        self._resolve_names = resolve_names or resolve_character_names_public
        self._ui_queue: queue.Queue[tuple[Callable[..., Any], tuple[Any, ...]]] = queue.Queue()
        self._ui_poll_after: str | None = None

        self._my_fc_id = str(self._me_info.get("fc_id") or "").strip()
        self._my_org_id = str(self._me_info.get("org_id") or "").strip()
        self._my_role = str(self._me_info.get("role") or "fc").strip().lower()
        self._is_admin = (self._my_role == "admin")
        self._hub_admin = bool(self._me_info.get("hub_admin", False))
        feats = self._me_info.get("features")
        feat_set = set(feats) if isinstance(feats, (list, tuple, set, frozenset)) else set()
        self._has_fc_keys = self._is_admin and ("fc_keys" in feat_set or not feat_set)
        self._has_fc_list_store = ("fc_list_store" in feat_set)

        self._groups: list[dict[str, Any]] = []
        self._selected_org_id: str = self._my_org_id
        self._selected_org_name: str = str(self._me_info.get("org_name") or self._my_org_id)
        self._keys: list[dict[str, Any]] = []
        self._keys_by_id: dict[str, dict[str, Any]] = {}
        self._fc_list_entries: list[dict[str, Any]] = []
        self._fc_list_by_id: dict[int, dict[str, Any]] = {}
        self._load_gen = 0
        self._fc_list_gen = 0
        self._keys_load_failed = False
        self._fc_list_load_failed = False
        self._busy = False
        self._child_dlgs: list[Any] = []
        self._closed = False

        win = tk.Toplevel(parent)
        self.win = win
        win.title("FC keys" if self._has_fc_keys else "FC list")
        win.configure(bg=BG_DARK)
        _configure_tree_style(win)
        try:
            win.transient(parent)
        except tk.TclError:
            pass
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda _e: self.close())

        box = tk.Frame(
            win, bg=BG_PANEL, bd=1, relief=tk.RIDGE,
            highlightbackground=BORDER_COLOR, highlightthickness=1,
        )
        box.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        # Group row is shown ONLY to hub admins.
        self._group_var = tk.StringVar()
        self._group_cb: ttk.Combobox | None = None
        self._group_counts_lbl: tk.Label | None = None
        self._group_menu: tk.Menu | None = None
        self._btn_group_more: ttk.Menubutton | None = None
        if self._hub_admin:
            grow = tk.Frame(box, bg=BG_PANEL)
            grow.pack(fill=tk.X, padx=10, pady=(10, 4))
            tk.Label(
                grow, text="Group:", font=_FONT, fg=FG_TEXT, bg=BG_PANEL
            ).pack(side=tk.LEFT)
            self._group_cb = ttk.Combobox(
                grow, textvariable=self._group_var, state="readonly", width=26
            )
            self._group_cb.pack(side=tk.LEFT, padx=(6, 8))
            self._group_cb.bind("<<ComboboxSelected>>", self._on_group_selected)
            ttk.Button(
                grow, text="New group...", style="Dark.TButton",
                command=self._prompt_new_group,
            ).pack(side=tk.LEFT, padx=(0, 6))
            self._btn_group_more = ttk.Menubutton(
                grow, text="...", style="Dark.TButton"
            )
            self._group_menu = tk.Menu(
                self._btn_group_more, tearoff=0,
                bg=BG_PANEL, fg=FG_TEXT, activebackground=BG_ENTRY,
                activeforeground=FG_WHITE,
            )
            self._group_menu.add_command(label="Rename...", command=self._prompt_rename_group)
            self._group_menu.add_command(label="Remove access...", command=self._confirm_remove_access)
            self._btn_group_more.configure(menu=self._group_menu)
            self._btn_group_more.pack(side=tk.LEFT)

            self._group_counts_lbl = tk.Label(
                grow, text="", font=("Consolas", 8), fg=FG_DIM, bg=BG_PANEL
            )
            self._group_counts_lbl.pack(side=tk.RIGHT)

        self._notebook: ttk.Notebook | None = None
        if self._has_fc_list_store:
            nb = ttk.Notebook(box, style="Dark.TNotebook")
            nb.pack(fill=tk.BOTH, expand=True, padx=10, pady=(6, 4))
            self._notebook = nb
            if self._has_fc_keys:
                keys_parent: tk.Misc = tk.Frame(nb, bg=BG_PANEL)
                nb.add(keys_parent, text="FC keys")
            else:
                keys_parent = tk.Frame(box, bg=BG_PANEL)
            list_parent: tk.Misc = tk.Frame(nb, bg=BG_PANEL)
            nb.add(list_parent, text="FC list")
        else:
            keys_parent = box
            list_parent = None

        # Active keys table (never displays key values or revoked rows).
        tree_wrap = tk.Frame(keys_parent, bg=BG_PANEL)
        tree_wrap.pack(fill=tk.BOTH, expand=True, padx=(10 if keys_parent is box else 6), pady=(8, 6))
        cols = ("name", "role", "since", "you")
        self._tree = ttk.Treeview(
            tree_wrap,
            columns=cols,
            show="headings",
            selectmode="browse",
            height=9,
            style=_TREE_STYLE,
        )
        self._tree.heading("name", text="Name", anchor="w")
        self._tree.heading("role", text="Role", anchor="w")
        self._tree.heading("since", text="Since", anchor="w")
        self._tree.heading("you", text="", anchor="w")
        self._tree.column("name", width=250, anchor="w")
        self._tree.column("role", width=80, anchor="w")
        self._tree.column("since", width=110, anchor="w")
        self._tree.column("you", width=60, anchor="w")
        vsb = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self._tree.yview)
        self._tree.configure(yscrollcommand=vsb.set)
        self._tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self._tree.bind("<<TreeviewSelect>>", lambda _e: self._sync_buttons())

        # Action buttons.
        btns = tk.Frame(keys_parent, bg=BG_PANEL)
        btns.pack(fill=tk.X, padx=(10 if keys_parent is box else 6), pady=(2, 4))
        self._btn_add = ttk.Button(
            btns, text="Add FC...", style="Dark.TButton", command=self._prompt_add_fc
        )
        self._btn_add.pack(side=tk.LEFT, padx=(0, 6))
        self._btn_new_key = ttk.Button(
            btns, text="New key", style="Dark.TButton", command=self._confirm_replace_key
        )
        self._btn_new_key.pack(side=tk.LEFT, padx=(0, 6))
        self._btn_role = ttk.Button(
            btns, text="Make admin", style="Dark.TButton", command=self._on_toggle_role
        )
        self._btn_role.pack(side=tk.LEFT, padx=(0, 6))
        self._btn_remove = ttk.Button(
            btns, text="Remove", style="Dark.TButton", command=self._confirm_remove_fc
        )
        self._btn_remove.pack(side=tk.LEFT, padx=(0, 6))
        if keys_parent is box:
            ttk.Button(
                btns, text="Close", style="Dark.TButton", command=self.close
            ).pack(side=tk.RIGHT)

        # B1: FC list tab (read-only for regular fc keys; full edit for admins).
        self._list_tree: ttk.Treeview | None = None
        self._btn_list_add: ttk.Button | None = None
        self._btn_list_remove: ttk.Button | None = None
        self._btn_list_paste: ttk.Button | None = None
        self._btn_list_copy: ttk.Button | None = None
        if list_parent is not None:
            lt_wrap = tk.Frame(list_parent, bg=BG_PANEL)
            lt_wrap.pack(fill=tk.BOTH, expand=True, padx=6, pady=(8, 6))
            lcols = ("name", "added", "by")
            self._list_tree = ttk.Treeview(
                lt_wrap,
                columns=lcols,
                show="headings",
                selectmode="browse",
                height=9,
                style=_TREE_STYLE,
            )
            self._list_tree.heading("name", text="Character", anchor="w")
            self._list_tree.heading("added", text="Added", anchor="w")
            self._list_tree.heading("by", text="By", anchor="w")
            self._list_tree.column("name", width=360, minwidth=220, stretch=True, anchor="w")
            self._list_tree.column("added", width=110, minwidth=90, stretch=False, anchor="w")
            self._list_tree.column("by", width=160, minwidth=110, stretch=False, anchor="w")
            lvsb = ttk.Scrollbar(lt_wrap, orient=tk.VERTICAL, command=self._list_tree.yview)
            self._list_tree.configure(yscrollcommand=lvsb.set)
            self._list_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            lvsb.pack(side=tk.RIGHT, fill=tk.Y)
            self._list_tree.bind("<<TreeviewSelect>>", lambda _e: self._sync_list_buttons())

            lbtns = tk.Frame(list_parent, bg=BG_PANEL)
            lbtns.pack(fill=tk.X, padx=6, pady=(2, 4))
            if self._is_admin:
                self._btn_list_add = ttk.Button(
                    lbtns, text="Add...", style="Dark.TButton", command=self._prompt_add_fc_list_one
                )
                self._btn_list_add.pack(side=tk.LEFT, padx=(0, 6))
                self._btn_list_remove = ttk.Button(
                    lbtns, text="Remove", style="Dark.TButton", command=self._on_remove_fc_list_selected
                )
                self._btn_list_remove.pack(side=tk.LEFT, padx=(0, 6))
                self._btn_list_paste = ttk.Button(
                    lbtns, text="Paste list...", style="Dark.TButton", command=self._prompt_paste_fc_list
                )
                self._btn_list_paste.pack(side=tk.LEFT, padx=(0, 6))
            self._btn_list_copy = ttk.Button(
                lbtns, text="Copy list", style="Dark.TButton", command=self._on_copy_fc_list
            )
            self._btn_list_copy.pack(side=tk.LEFT, padx=(0, 6))

            footer = tk.Frame(box, bg=BG_PANEL)
            footer.pack(fill=tk.X, padx=10, pady=(0, 2))
            ttk.Button(footer, text="Close", style="Dark.TButton", command=self.close).pack(side=tk.RIGHT)

        self._status_lbl = tk.Label(
            box, text="", font=_FONT, fg=FG_DIM, bg=BG_PANEL,
            anchor="w", justify=tk.LEFT, wraplength=540,
        )
        self._status_lbl.pack(fill=tk.X, padx=10, pady=(2, 8))

        self._sync_buttons()
        self._sync_list_buttons()
        try:
            self.win.update_idletasks()
            self.win.minsize(self.win.winfo_reqwidth(), self.win.winfo_reqheight())
        except tk.TclError:
            pass
        ui_helpers.center_over(self.win, parent)
        if self._ext_post_ui is None:
            self._schedule_ui_poll()
        if self._hub_admin:
            self._load_groups(select_org_id=self._my_org_id)
        else:
            if self._has_fc_keys:
                self._load_keys()
            if self._has_fc_list_store:
                self._load_fc_list(preserve_status=self._has_fc_keys)

    # -- lifecycle ----------------------------------------------------------

    def exists(self) -> bool:
        if self._closed:
            return False
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def bring_to_front(self) -> None:
        if not self.exists():
            return
        try:
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
        except tk.TclError:
            pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        aid = self._ui_poll_after
        self._ui_poll_after = None
        if aid is not None:
            try:
                self.win.after_cancel(aid)
            except tk.TclError:
                pass
        for dlg in list(self._child_dlgs):
            try:
                dlg.close()
            except Exception:
                pass
        self._child_dlgs.clear()
        try:
            if self.win.winfo_exists():
                self.win.destroy()
        except tk.TclError:
            pass
        if self._on_close_cb is not None:
            try:
                self._on_close_cb()
            except Exception:
                pass

    def _schedule_ui_poll(self) -> None:
        if self._closed:
            return
        try:
            self._ui_poll_after = self.win.after(20, self._drain_ui_queue)
        except tk.TclError:
            self._ui_poll_after = None

    def _drain_ui_queue(self) -> None:
        self._ui_poll_after = None
        if self._closed or not self.exists():
            return
        while True:
            try:
                fn, args = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if self._closed or not self.exists():
                return
            fn(*args)
        self._schedule_ui_poll()

    def _post_ui(self, fn: Callable[..., Any], *args: Any) -> None:
        if self._closed:
            return
        if self._ext_post_ui is not None:
            self._ext_post_ui(self._run_ui, fn, *args)
            return
        self._ui_queue.put((fn, args))

    def _run_ui(self, fn: Callable[..., Any], *args: Any) -> None:
        if self._closed or not self.exists():
            return
        fn(*args)

    def _set_status(self, text: str, color: str = FG_DIM) -> None:
        if not self.exists():
            return
        try:
            self._status_lbl.configure(text=str(text or ""), fg=color)
        except tk.TclError:
            pass

    def _org_kwarg(self) -> str:
        if self._hub_admin and self._selected_org_id and self._selected_org_id != self._my_org_id:
            return self._selected_org_id
        return ""

    # -- group helpers ------------------------------------------------------

    def _load_groups(self, *, select_org_id: str = "", preserve_status: bool = False) -> None:
        if not self._hub_admin:
            if self._has_fc_keys:
                self._load_keys(preserve_status=preserve_status)
            if self._has_fc_list_store:
                self._load_fc_list(
                    preserve_status=(preserve_status if not self._has_fc_keys else True)
                )
            return
        if not preserve_status:
            self._set_status("Loading groups...", FG_DIM)

        def _work() -> None:
            try:
                groups = self._client.list_groups()
            except Exception as exc:
                self._post_ui(self._set_status, f"Could not load groups: {exc}", FG_RED)
                return
            self._post_ui(self._apply_groups, groups, select_org_id, preserve_status)

        threading.Thread(target=_work, daemon=True, name="hub-keys-groups").start()

    def _apply_groups(
        self,
        groups: list[dict[str, Any]],
        select_org_id: str = "",
        preserve_status: bool = False,
    ) -> None:
        self._groups = [g for g in (groups or []) if isinstance(g, dict)]
        cb = self._group_cb
        if cb is not None:
            labels = [self._group_label(g) for g in self._groups]
            cb.configure(values=labels)
        target_id = select_org_id or self._selected_org_id or self._my_org_id
        chosen_idx = 0
        for idx, g in enumerate(self._groups):
            if str(g.get("org_id") or "") == target_id:
                chosen_idx = idx
                break
        prev_org = self._selected_org_id
        if self._groups:
            chosen = self._groups[chosen_idx]
            self._selected_org_id = str(chosen.get("org_id") or "")
            self._selected_org_name = str(chosen.get("name") or self._selected_org_id)
            if cb is not None:
                cb.current(chosen_idx)
            self._update_group_counts(chosen)
            self._sync_group_menu()
        if self._has_fc_list_store and self._selected_org_id != prev_org:
            self._keys_load_failed = False
            self._fc_list_load_failed = False
            self._clear_fc_list_table()
        self._load_keys(preserve_status=preserve_status)
        if self._has_fc_list_store:
            self._load_fc_list(preserve_status=True)

    @staticmethod
    def _group_label(group: dict[str, Any]) -> str:
        name = str(group.get("name") or group.get("org_id") or "")
        oid = str(group.get("org_id") or "")
        if oid == "default":
            return f"{name} (default)"
        return name

    def _update_group_counts(self, group: dict[str, Any]) -> None:
        lbl = self._group_counts_lbl
        if lbl is None:
            return
        try:
            keys_n = int(group.get("active_keys") or 0)
            rooms_n = int(group.get("open_rooms") or 0)
            k_word = "key" if keys_n == 1 else "keys"
            r_word = "room" if rooms_n == 1 else "rooms"
            lbl.configure(text=f"{keys_n} active {k_word}, {rooms_n} open {r_word}")
            self.win.update_idletasks()
            self.win.minsize(
                max(self.win.minsize()[0], self.win.winfo_reqwidth()),
                max(self.win.minsize()[1], self.win.winfo_reqheight()),
            )
        except (TypeError, ValueError, tk.TclError):
            pass

    def _sync_group_menu(self) -> None:
        menu = self._group_menu
        if menu is None:
            return
        is_default = (self._selected_org_id == "default")
        try:
            menu.entryconfigure("Remove access...", state=(tk.DISABLED if is_default else tk.NORMAL))
        except tk.TclError:
            pass

    def _clear_keys_table(self) -> None:
        self._keys = []
        self._keys_by_id = {}
        try:
            for iid in self._tree.get_children():
                self._tree.delete(iid)
        except tk.TclError:
            pass
        self._sync_buttons()

    def _on_group_selected(self, _event: Any = None) -> None:
        cb = self._group_cb
        if cb is None or not self._groups:
            return
        idx = cb.current()
        if idx < 0 or idx >= len(self._groups):
            return
        chosen = self._groups[idx]
        self._selected_org_id = str(chosen.get("org_id") or "")
        self._selected_org_name = str(chosen.get("name") or self._selected_org_id)
        self._update_group_counts(chosen)
        self._sync_group_menu()
        # E9(a): Reset load error flags when switching groups.
        self._keys_load_failed = False
        self._fc_list_load_failed = False
        self._clear_keys_table()
        self._load_keys()
        if self._has_fc_list_store:
            self._clear_fc_list_table()
            self._load_fc_list(preserve_status=True)

    # -- keys table ---------------------------------------------------------

    def _load_keys(self, *, preserve_status: bool = False) -> None:
        if not self._has_fc_keys:
            return
        self._load_gen += 1
        gen = self._load_gen
        org_arg = self._org_kwarg()
        if not preserve_status:
            self._set_status("Loading keys...", FG_DIM)

        def _work() -> None:
            try:
                rows = self._client.list_org_keys(org_id=org_arg)
            except Exception as exc:
                self._post_ui(self._on_keys_load_error, gen, str(exc))
                return
            self._post_ui(self._apply_keys, gen, rows, preserve_status)

        threading.Thread(target=_work, daemon=True, name="hub-keys-list").start()

    def _on_keys_load_error(self, gen: int, message: str) -> None:
        if gen != self._load_gen:
            return
        self._keys_load_failed = True
        self._set_status(f"Could not load keys: {message}", FG_RED)

    def _apply_keys(
        self, gen: int, rows: list[dict[str, Any]], preserve_status: bool = False
    ) -> None:
        if gen != self._load_gen:
            return
        self._keys_load_failed = False
        prev_sel = self._selected_fc_id()
        active = [
            r for r in (rows or [])
            if isinstance(r, dict) and not r.get("revoked_at")
        ]
        self._keys = active
        self._keys_by_id = {str(r.get("fc_id") or ""): r for r in active if r.get("fc_id")}
        for iid in self._tree.get_children():
            self._tree.delete(iid)
        for r in active:
            fid = str(r.get("fc_id") or "")
            if not fid:
                continue
            you = "(you)" if fid == self._my_fc_id else ""
            self._tree.insert(
                "",
                tk.END,
                iid=fid,
                values=(
                    str(r.get("callsign") or ""),
                    _role_display(r.get("role")),
                    _format_since(r.get("created_at")),
                    you,
                ),
            )
        if prev_sel and prev_sel in self._keys_by_id:
            try:
                self._tree.selection_set(prev_sel)
            except tk.TclError:
                pass
        if not preserve_status and not self._fc_list_load_failed:
            self._set_status("", FG_DIM)
        self._sync_buttons()

    def _selected_fc_id(self) -> str:
        sel = self._tree.selection()
        return str(sel[0]) if sel else ""

    def _selected_row(self) -> dict[str, Any] | None:
        fid = self._selected_fc_id()
        return self._keys_by_id.get(fid) if fid else None

    def _sync_buttons(self) -> None:
        if not self.exists():
            return
        row = self._selected_row()
        has_sel = row is not None
        is_self = bool(row is not None and str(row.get("fc_id") or "") == self._my_fc_id)
        is_admin = bool(row is not None and str(row.get("role") or "").lower() == "admin")
        act_state = tk.DISABLED if self._busy else tk.NORMAL
        sel_state = tk.NORMAL if (has_sel and not self._busy) else tk.DISABLED
        rem_state = tk.NORMAL if (has_sel and not is_self and not self._busy) else tk.DISABLED
        try:
            self._btn_add.configure(state=act_state)
            self._btn_new_key.configure(state=sel_state)
            self._btn_role.configure(
                text=("Make FC" if is_admin else "Make admin"),
                state=sel_state,
            )
            self._btn_remove.configure(state=rem_state)
            if self._btn_group_more is not None:
                self._btn_group_more.configure(state=act_state)
        except tk.TclError:
            pass

    def _set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self._sync_buttons()
        self._sync_list_buttons()

    # -- key once helper ----------------------------------------------------

    def _show_key_once(
        self,
        *,
        callsign: str,
        api_key: str,
        group_name: str = "",
        save_failed: bool = False,
    ) -> KeyOnceDialog:
        dlg = KeyOnceDialog(
            self.win,
            callsign=callsign,
            api_key=api_key,
            hub_url=self._hub_url,
            group_name=group_name,
            save_failed=save_failed,
            copy_text=self._copy_text_cb,
        )
        self._child_dlgs.append(dlg)
        return dlg

    # -- actions ------------------------------------------------------------

    def _org_kwarg_for(self, org_id: str) -> str:
        if self._hub_admin and org_id and org_id != self._my_org_id:
            return org_id
        return ""

    def _prompt_add_fc(self) -> None:
        if self._busy:
            return
        target_org_id = self._selected_org_id
        target_org_name = self._selected_org_name
        subtitle = f"Group: {target_org_name}" if self._hub_admin else ""
        dlg = _SmallPromptDialog(
            self.win,
            title="Add FC",
            fields=[("Name:", "")],
            ok_text="Add",
            subtitle=subtitle,
            on_submit=lambda vals, oid=target_org_id, oname=target_org_name: self._do_add_fc(
                vals[0], oid, oname
            ),
        )
        self._child_dlgs.append(dlg)

    def _do_add_fc(
        self, callsign: str, target_org_id: str = "", target_org_name: str = ""
    ) -> None:
        org_id = target_org_id or self._selected_org_id
        group_name = target_org_name or self._selected_org_name
        org_arg = self._org_kwarg_for(org_id)
        self._set_busy(True)
        self._set_status("Adding FC...", FG_DIM)

        def _work() -> None:
            try:
                res = self._client.create_org_key(callsign, role="fc", org_id=org_arg)
            except Exception as exc:
                self._post_ui(self._on_action_err, f"Could not add FC: {exc}")
                return
            ident = res.get("identity") if isinstance(res, dict) else {}
            raw_key = str(res.get("api_key") or "") if isinstance(res, dict) else ""
            name = str((ident or {}).get("callsign") or callsign)
            self._post_ui(self._on_add_fc_done, name, raw_key, group_name)

        threading.Thread(target=_work, daemon=True, name="hub-keys-add").start()

    def _on_add_fc_done(self, name: str, raw_key: str, group_name: str) -> None:
        self._set_busy(False)
        self._set_status(f"Added {name}.", FG_GREEN)
        if self._hub_admin:
            self._load_groups(select_org_id=self._selected_org_id, preserve_status=True)
        else:
            self._load_keys(preserve_status=True)
        if raw_key:
            self._show_key_once(callsign=name, api_key=raw_key, group_name=group_name)

    def _confirm_replace_key(self) -> None:
        row = self._selected_row()
        if row is None or self._busy:
            return
        fid = str(row.get("fc_id") or "")
        name = str(row.get("callsign") or fid)
        is_self = (fid == self._my_fc_id)
        if is_self and self._is_own_replace_inflight is not None and self._is_own_replace_inflight():
            self._set_status("Still waiting for the hub.", FG_ORANGE)
            return
        if is_self:
            prompt = (
                "Replace your own key?\n\n"
                "The old key stops working as soon as FCTool uses the new one.\n"
                "Your Hub Setup will be updated with the new key."
            )
        else:
            prompt = f"Replace the key for {name}?\n\nThe old key stops working at once."
        if not messagebox.askyesno("New key", prompt, parent=self.win):
            return
        # N1: Acquire app-wide lock so closing and reopening FC keys cannot start
        # a second own-key replace while the first is still waiting for the hub.
        if is_self and self._begin_own_replace is not None and not self._begin_own_replace():
            self._set_status("Still waiting for the hub.", FG_ORANGE)
            return
        # N3(b): Capture hub URL and current key at request start.
        req_url = self._hub_url
        req_old_key = ""
        if is_self and self._get_hub_creds is not None:
            try:
                u, k = self._get_hub_creds()
                req_url = str(u or self._hub_url).strip()
                req_old_key = str(k or "").strip()
            except Exception:
                pass
        org_arg = self._org_kwarg()
        group_name = self._selected_org_name
        self._set_busy(True)
        self._set_status(f"Replacing key for {name}...", FG_DIM)

        def _release_lock() -> None:
            if is_self and self._end_own_replace is not None:
                try:
                    self._end_own_replace()
                except Exception:
                    pass

        def _work() -> None:
            try:
                res = self._client.replace_org_key(fid, org_id=org_arg)
            except Exception as exc:
                if is_self and self._app_post_ui is not None:
                    self._app_post_ui(_release_lock)
                else:
                    _release_lock()
                if is_self and int(getattr(exc, "status", 0) or 0) == 0:
                    msg = "No answer. Your old key still works, try again."
                else:
                    msg = f"Could not replace key: {exc}"
                if is_self and self._on_own_key_replace_failed is not None and self._app_post_ui is not None:
                    self._app_post_ui(self._on_own_key_replace_failed, msg, self, req_url)
                else:
                    self._post_ui(self._on_action_err, msg)
                return
            raw_key = str(res.get("api_key") or "") if isinstance(res, dict) else ""
            if is_self and raw_key and self._on_own_key_replaced is not None:
                # K1: Always deliver own replacement key via app-level _post_ui so
                # closing this window, Setup, or turning the hub off never drops it.
                if self._app_post_ui is not None:
                    self._app_post_ui(
                        self._deliver_own_key_app,
                        raw_key,
                        name,
                        group_name,
                        req_url,
                        req_old_key,
                    )
                    return
            if is_self:
                _release_lock()
            self._post_ui(self._on_replace_done, fid, name, raw_key, group_name, is_self)

        threading.Thread(target=_work, daemon=True, name="hub-keys-replace").start()

    def _deliver_own_key_app(
        self,
        raw_key: str,
        name: str,
        group_name: str,
        expected_url: str = "",
        expected_old_key: str = "",
    ) -> None:
        if self._end_own_replace is not None:
            try:
                self._end_own_replace()
            except Exception:
                pass
        cb = self._on_own_key_replaced
        if self.exists():
            self._set_busy(False)
        if cb is not None:
            try:
                cb(
                    raw_key,
                    dialog=self,
                    callsign=name,
                    group_name=group_name,
                    expected_url=expected_url,
                    expected_old_key=expected_old_key,
                )
            except TypeError:
                saved_ok = bool(cb(raw_key))
                if self.exists():
                    if saved_ok:
                        self._set_status("New key saved to your Hub Setup.", FG_GREEN)
                    else:
                        self._set_status(
                            "New key could not be saved. Copy it from the window.", FG_RED
                        )
                        self._show_key_once(
                            callsign=name,
                            api_key=raw_key,
                            group_name=group_name,
                            save_failed=True,
                        )
                    self._load_keys(preserve_status=True)

    def _on_replace_done(
        self, fid: str, name: str, raw_key: str, group_name: str, is_self: bool
    ) -> None:
        self._set_busy(False)
        if is_self and raw_key and self._on_own_key_replaced is not None:
            saved_ok = False
            try:
                saved_ok = bool(self._on_own_key_replaced(raw_key))
            except Exception:
                log.warning("[hub] failed saving replaced own key", exc_info=True)
                saved_ok = False
            if saved_ok:
                raw_key = ""
                self._set_status("New key saved to your Hub Setup.", FG_GREEN)
            else:
                self._set_status(
                    "New key could not be saved. Copy it from the window.", FG_RED
                )
                self._show_key_once(
                    callsign=name,
                    api_key=raw_key,
                    group_name=group_name,
                    save_failed=True,
                )
            self._load_keys(preserve_status=True)
            return
        self._set_status(f"Replaced key for {name}.", FG_GREEN)
        self._load_keys(preserve_status=True)
        if raw_key:
            self._show_key_once(callsign=name, api_key=raw_key, group_name=group_name)

    def _on_toggle_role(self) -> None:
        row = self._selected_row()
        if row is None or self._busy:
            return
        fid = str(row.get("fc_id") or "")
        name = str(row.get("callsign") or fid)
        cur_role = str(row.get("role") or "fc").lower()
        new_role = "fc" if cur_role == "admin" else "admin"
        if new_role == "admin" and self._selected_org_id == "default":
            if not messagebox.askyesno(
                "Make hub admin?",
                f"Make {name} an admin of the default group?\n\n"
                "An admin key in the default group is a full hub admin: "
                "it can add groups and manage keys of every group.\n"
                "Only the hub owner should have one.",
                parent=self.win,
            ):
                return
        org_arg = self._org_kwarg()
        self._set_busy(True)
        self._set_status("Updating role...", FG_DIM)

        def _work() -> None:
            try:
                self._client.update_org_key_role(fid, new_role, org_id=org_arg)
            except Exception as exc:
                self._post_ui(self._on_action_err, f"Could not change role: {exc}")
                return
            self._post_ui(self._on_role_done, fid, name, new_role)

        threading.Thread(target=_work, daemon=True, name="hub-keys-role").start()

    def _on_role_done(self, fid: str, name: str, new_role: str) -> None:
        self._set_busy(False)
        if fid == self._my_fc_id and new_role != "admin":
            cb = self._on_self_demoted
            self.close()
            if cb is not None:
                cb()
            return
        label = "admin" if new_role == "admin" else "FC"
        self._set_status(f"{name} is now {label}.", FG_GREEN)
        self._load_keys(preserve_status=True)

    def _confirm_remove_fc(self) -> None:
        row = self._selected_row()
        if row is None or self._busy:
            return
        fid = str(row.get("fc_id") or "")
        if fid == self._my_fc_id:
            return
        name = str(row.get("callsign") or fid)
        if not messagebox.askyesno(
            "Remove FC",
            f"Remove {name}?\n\nThe old key stops working at once.",
            parent=self.win,
        ):
            return
        org_arg = self._org_kwarg()
        self._set_busy(True)
        self._set_status(f"Removing {name}...", FG_DIM)

        def _work() -> None:
            try:
                self._client.revoke_org_key(fid, org_id=org_arg)
            except Exception as exc:
                self._post_ui(self._on_action_err, f"Could not remove {name}: {exc}")
                return
            self._post_ui(self._on_remove_done, name)

        threading.Thread(target=_work, daemon=True, name="hub-keys-remove").start()

    def _on_remove_done(self, name: str) -> None:
        self._set_busy(False)
        self._set_status(f"Removed {name}.", FG_GREEN)
        if self._hub_admin:
            self._load_groups(select_org_id=self._selected_org_id, preserve_status=True)
        else:
            self._load_keys(preserve_status=True)

    def _prompt_new_group(self) -> None:
        if not self._hub_admin or self._busy:
            return
        dlg = _SmallPromptDialog(
            self.win,
            title="New group",
            fields=[("Group name:", ""), ("First FC name:", "")],
            ok_text="Create",
            on_submit=lambda vals: self._do_new_group(vals[0], vals[1]),
        )
        self._child_dlgs.append(dlg)

    def _do_new_group(self, group_name: str, callsign: str) -> None:
        self._set_busy(True)
        self._set_status("Creating group...", FG_DIM)

        def _work() -> None:
            try:
                res = self._client.create_group(group_name, callsign)
            except Exception as exc:
                self._post_ui(self._on_action_err, f"Could not create group: {exc}")
                return
            grp = res.get("group") if isinstance(res, dict) else {}
            ident = res.get("identity") if isinstance(res, dict) else {}
            raw_key = str(res.get("api_key") or "") if isinstance(res, dict) else ""
            oid = str((grp or {}).get("org_id") or "")
            gname = str((grp or {}).get("name") or group_name)
            fc_name = str((ident or {}).get("callsign") or callsign)
            self._post_ui(self._on_new_group_done, oid, gname, fc_name, raw_key)

        threading.Thread(target=_work, daemon=True, name="hub-keys-new-group").start()

    def _on_new_group_done(
        self, org_id: str, group_name: str, callsign: str, raw_key: str
    ) -> None:
        self._set_busy(False)
        self._set_status(f"Created group {group_name}.", FG_GREEN)
        self._load_groups(select_org_id=org_id, preserve_status=True)
        if raw_key:
            self._show_key_once(callsign=callsign, api_key=raw_key, group_name=group_name)

    def _prompt_rename_group(self) -> None:
        if not self._hub_admin or self._busy or not self._selected_org_id:
            return
        target_org_id = self._selected_org_id
        target_org_name = self._selected_org_name
        dlg = _SmallPromptDialog(
            self.win,
            title="Rename group",
            fields=[("Group name:", target_org_name)],
            ok_text="Rename",
            subtitle=f"Group: {target_org_name}",
            on_submit=lambda vals, oid=target_org_id: self._do_rename_group(vals[0], oid),
        )
        self._child_dlgs.append(dlg)

    def _do_rename_group(self, new_name: str, target_org_id: str = "") -> None:
        oid = target_org_id or self._selected_org_id
        self._set_busy(True)
        self._set_status("Renaming group...", FG_DIM)

        def _work() -> None:
            try:
                self._client.rename_group(oid, new_name)
            except Exception as exc:
                self._post_ui(self._on_action_err, f"Could not rename group: {exc}")
                return
            self._post_ui(self._on_rename_group_done, oid, new_name)

        threading.Thread(target=_work, daemon=True, name="hub-keys-rename-group").start()

    def _on_rename_group_done(self, org_id: str, new_name: str) -> None:
        self._set_busy(False)
        self._set_status(f"Renamed to {new_name}.", FG_GREEN)
        self._load_groups(select_org_id=org_id, preserve_status=True)

    def _confirm_remove_access(self) -> None:
        if not self._hub_admin or self._busy:
            return
        oid = self._selected_org_id
        gname = self._selected_org_name
        if not oid or oid == "default":
            return
        if not messagebox.askyesno(
            "Remove group access",
            f"Remove access for {gname}?\n\n"
            "All keys of this group stop working at once and all its open rooms close.\n"
            "No data is deleted — you can add a new key later to give access again.",
            parent=self.win,
        ):
            return
        self._set_busy(True)
        self._set_status(f"Removing access for {gname}...", FG_DIM)

        def _work() -> None:
            try:
                res = self._client.remove_group_access(oid)
            except Exception as exc:
                self._post_ui(self._on_action_err, f"Could not remove access: {exc}")
                return
            self._post_ui(self._on_remove_access_done, oid, gname, res)

        threading.Thread(target=_work, daemon=True, name="hub-keys-remove-access").start()

    def _on_remove_access_done(
        self, org_id: str, group_name: str, res: dict[str, Any]
    ) -> None:
        self._set_busy(False)
        rk = int((res or {}).get("revoked_keys") or 0)
        cr = int((res or {}).get("closed_rooms") or 0)
        self._set_status(
            f"Removed access for {group_name} ({rk} keys revoked, {cr} rooms closed).",
            FG_GREEN,
        )
        self._load_groups(select_org_id=org_id, preserve_status=True)

    def _on_action_err(self, message: str) -> None:
        self._set_busy(False)
        self._set_status(message, FG_RED)

    # -- B1: FC list tab ----------------------------------------------------

    def _clear_fc_list_table(self) -> None:
        self._fc_list_entries = []
        self._fc_list_by_id = {}
        lt = self._list_tree
        if lt is not None:
            try:
                for iid in lt.get_children():
                    lt.delete(iid)
            except tk.TclError:
                pass
        self._sync_list_buttons()

    def _selected_fc_list_entry(self) -> dict[str, Any] | None:
        lt = self._list_tree
        if lt is None:
            return None
        try:
            sel = lt.selection()
            if not sel:
                return None
            return self._fc_list_by_id.get(int(sel[0]))
        except (ValueError, tk.TclError):
            return None

    def _sync_list_buttons(self) -> None:
        if not self._has_fc_list_store:
            return
        sel = self._selected_fc_list_entry()
        if self._btn_list_add is not None:
            self._btn_list_add.configure(state=(tk.DISABLED if self._busy else tk.NORMAL))
        if self._btn_list_paste is not None:
            self._btn_list_paste.configure(state=(tk.DISABLED if self._busy else tk.NORMAL))
        if self._btn_list_remove is not None:
            self._btn_list_remove.configure(
                state=(tk.DISABLED if (self._busy or sel is None) else tk.NORMAL)
            )
        if self._btn_list_copy is not None:
            self._btn_list_copy.configure(
                state=(tk.NORMAL if self._fc_list_entries else tk.DISABLED)
            )

    def _load_fc_list(self, *, preserve_status: bool = False) -> None:
        if not self._has_fc_list_store:
            return
        self._fc_list_gen += 1
        gen = self._fc_list_gen
        org_arg = self._org_kwarg()
        if not preserve_status:
            self._set_status("Loading FC list...", FG_DIM)

        def _work() -> None:
            try:
                rows = self._client.get_fc_list(org_id=org_arg)
            except Exception as exc:
                self._post_ui(self._on_fc_list_err, gen, str(exc))
                return
            self._post_ui(self._apply_fc_list, gen, rows, preserve_status)

        threading.Thread(target=_work, daemon=True, name="hub-fc-list-load").start()

    def _on_fc_list_err(self, gen: int, message: str) -> None:
        if gen != self._fc_list_gen or not self.exists():
            return
        self._fc_list_load_failed = True
        self._set_status(f"Could not load FC list: {message}", FG_RED)

    def _apply_fc_list(
        self, gen: int, rows: list[dict[str, Any]], preserve_status: bool = False
    ) -> None:
        if gen != self._fc_list_gen or not self.exists():
            return
        self._fc_list_load_failed = False
        self._fc_list_entries = [r for r in (rows or []) if isinstance(r, dict)]
        self._fc_list_by_id = {}
        lt = self._list_tree
        if lt is not None:
            try:
                for iid in lt.get_children():
                    lt.delete(iid)
                for r in self._fc_list_entries:
                    cid = int(r.get("character_id") or 0)
                    if cid < 1:
                        continue
                    self._fc_list_by_id[cid] = r
                    nm = str(r.get("name") or "")
                    added = str(r.get("added_at") or "")[:10]
                    by = str(r.get("added_by") or "")
                    lt.insert("", tk.END, iid=str(cid), values=(nm, added, by))
            except tk.TclError:
                pass
        self._sync_list_buttons()
        if not self._keys_load_failed:
            if not preserve_status:
                self._set_status(f"{len(self._fc_list_entries)} character(s) on FC list.", FG_DIM)
            else:
                # E9(a): Clear stale "Loading..." / "Could not load FC list" once the list arrives.
                try:
                    cur_msg = str(self._status_lbl.cget("text") or "")
                except tk.TclError:
                    cur_msg = ""
                if cur_msg.startswith("Loading ") or cur_msg.startswith("Could not load FC list"):
                    self._set_status("", FG_DIM)

    def _on_copy_fc_list(self) -> None:
        text = format_fc_list_text(self._fc_list_entries)
        if not text:
            return
        if self._copy_text_cb is not None:
            self._copy_text_cb(text)
        else:
            try:
                self.win.clipboard_clear()
                self.win.clipboard_append(text)
                self.win.update_idletasks()
            except tk.TclError:
                pass
        self._set_status(f"Copied {len(self._fc_list_entries)} name(s).", FG_GREEN)

    def _prompt_add_fc_list_one(self) -> None:
        if not self._is_admin or self._busy:
            return
        target_org_id = self._selected_org_id
        target_org_name = self._selected_org_name
        dlg = _SmallPromptDialog(
            self.win,
            title="Add to FC list",
            fields=[("Character name:", "")],
            ok_text="Add",
            subtitle=f"Group: {target_org_name}",
            on_submit=lambda vals, oid=target_org_id: self._do_add_fc_list_names([vals[0]], oid),
        )
        self._child_dlgs.append(dlg)

    def _prompt_paste_fc_list(self) -> None:
        if not self._is_admin or self._busy:
            return
        target_org_id = self._selected_org_id
        target_org_name = self._selected_org_name
        existing_ids = set(self._fc_list_by_id.keys())
        dlg = _FcListPasteDialog(
            self.win,
            existing_ids=existing_ids,
            # E9(c): When another group is shown, count against the IDs captured at open time.
            get_existing_ids=lambda oid=target_org_id, orig=set(existing_ids): (
                set(self._fc_list_by_id.keys()) if oid == self._selected_org_id else set(orig)
            ),
            resolve_names=self._resolve_names,
            on_add=lambda items, done_cb, oid=target_org_id: self._do_update_fc_list(
                add=items, target_org_id=oid, on_done=done_cb
            ),
            post_ui=self._post_ui,
            subtitle=f"Group: {target_org_name}",
        )
        self._child_dlgs.append(dlg)

    def _do_add_fc_list_names(self, names: list[str], target_org_id: str) -> None:
        clean = parse_fc_list_text("\n".join(names or ()))
        if not clean:
            return
        self._set_busy(True)
        self._sync_list_buttons()
        self._set_status("Looking up character with EVE...", FG_DIM)

        def _work() -> None:
            try:
                resolved, failed, err = self._resolve_names(clean)
            except Exception:
                resolved, failed, err = {}, list(clean), "Could not reach EVE to look up names."
            self._post_ui(self._on_add_names_resolved, clean, resolved, failed, err, target_org_id)

        threading.Thread(target=_work, daemon=True, name="hub-fc-list-lookup").start()

    def _on_add_names_resolved(
        self,
        names: list[str],
        resolved: dict[str, tuple[int, str]],
        failed: list[str],
        err: str,
        target_org_id: str,
    ) -> None:
        if failed or err:
            self._set_busy(False)
            self._sync_list_buttons()
            self._set_status(err or "Could not reach EVE to look up names.", FG_RED)
            return
        existing_ids = set(self._fc_list_by_id.keys()) if target_org_id == self._selected_org_id else set()
        plan = plan_fc_list_paste(names, resolved, existing_ids)
        if not plan["to_add"]:
            self._set_busy(False)
            self._sync_list_buttons()
            # E9(d): Clear single-name messages for Add...
            if len(names) == 1 and plan["not_found"]:
                msg = f"Not found: {plan['not_found'][0]}"
            elif len(names) == 1 and plan["already_count"]:
                msg = f"Already on the list: {names[0]}"
            else:
                msg = plan["summary"]
            self._set_status(msg, FG_ORANGE)
            return
        self._do_update_fc_list(add=plan["to_add"], target_org_id=target_org_id)

    def _on_remove_fc_list_selected(self) -> None:
        if not self._is_admin or self._busy:
            return
        entry = self._selected_fc_list_entry()
        if entry is None:
            return
        cid = int(entry.get("character_id") or 0)
        if cid < 1:
            return
        self._do_update_fc_list(remove=[cid], target_org_id=self._selected_org_id)

    def _do_update_fc_list(
        self,
        *,
        add: list[dict[str, Any]] = (),
        remove: list[int] = (),
        target_org_id: str = "",
        on_done: Callable[[bool, str], None] | None = None,
    ) -> None:
        eff_org_id = target_org_id or self._selected_org_id
        org_arg = self._org_kwarg_for(eff_org_id)
        # E9(b): Do NOT bump _fc_list_gen on save start; bump only in _on_fc_list_saved
        # for the group currently shown so a failed save never blanks/freezes the list.
        self._set_busy(True)
        self._sync_list_buttons()
        self._set_status("Saving FC list...", FG_DIM)

        def _work() -> None:
            try:
                res = self._client.update_fc_list(add=add, remove=remove, org_id=org_arg)
            except Exception as exc:
                self._post_ui(self._on_fc_list_save_err, f"Could not update FC list: {exc}", on_done)
                return
            self._post_ui(self._on_fc_list_saved, res, eff_org_id, on_done)

        threading.Thread(target=_work, daemon=True, name="hub-fc-list-save").start()

    def _on_fc_list_save_err(
        self, message: str, on_done: Callable[[bool, str], None] | None = None
    ) -> None:
        self._set_busy(False)
        self._sync_list_buttons()
        self._set_status(message, FG_RED)
        if on_done is not None:
            try:
                on_done(False, message)
            except Exception:
                pass

    def _on_fc_list_saved(
        self,
        res: dict[str, Any],
        eff_org_id: str = "",
        on_done: Callable[[bool, str], None] | None = None,
    ) -> None:
        self._set_busy(False)
        entries = res.get("entries") if isinstance(res, dict) else []
        added_n = int((res or {}).get("added") or 0)
        removed_n = int((res or {}).get("removed") or 0)
        if not eff_org_id or eff_org_id == self._selected_org_id:
            self._fc_list_gen += 1
            self._apply_fc_list(self._fc_list_gen, entries, preserve_status=True)
        if added_n and removed_n:
            msg = f"Updated FC list (+{added_n}, -{removed_n})."
        elif added_n:
            msg = f"Added {added_n} to FC list."
        elif removed_n:
            msg = f"Removed {removed_n} from FC list."
        else:
            msg = "FC list unchanged."
        self._set_status(msg, FG_GREEN)
        if on_done is not None:
            try:
                on_done(True, "")
            except Exception:
                pass
