"""Set-destination scope: the PRIMARY character only, or EVERY signed-in
character (multiboxing).

One persisted setting, ``config["navigation"]["destination_scope"]`` in
``SCOPES`` (default ``"primary"``), drives every in-app "Set destination":
they all funnel through ``FCToolGUI._set_destination_or_copy``, which reads
the scope here, picks its ``targets`` and runs ``run`` on a worker thread.

Layout of this module:

* PURE part (no Tk): constants, ``normalize`` / ``from_config``, ``targets``,
  ``set_destination`` / ``run`` (the worker half - ESI calls only, never Tk),
  ``Result`` + ``summary`` / ``should_push_route`` and the label/hint text.
* Tk part (below the ``Tk shell`` marker): the ONE shared ``tk.StringVar`` per
  host (``ensure_var``) that every switch binds to, so all switches agree;
  the compact arrow dropdown, the "Set Destination" split button, the
  context-menu cascade, and the Navigation-tab handlers.

Route-overlay rule (``should_push_route``): the star map draws the route
from the tracked (primary) character's location, so it is pushed when the
primary's waypoint call succeeded. When the primary was NOT a target (not
signed in, "all" mode) any success pushes it, so the map still shows where
the fleet is headed. A primary that was asked and FAILED never pushes: its
client has no such destination and the line would lie.

Last request wins: fc_gui bumps a generation on EVERY request (one with no
target too) and serialises the workers with one lock; ``run`` /
``set_destination`` take an ``is_current()`` predicate and stop before the
next character once a later request exists. A stale result never pushes the
map route; it still reaches its caller's ``on_done`` marked ``superseded``
(``show_status`` then only clears its own "Setting destination..." text).
"""
from __future__ import annotations

import tkinter as tk
from dataclasses import dataclass, field
from tkinter import ttk

import ui_helpers
import ui_theme

PRIMARY = "primary"
ALL = "all"
SCOPES = (PRIMARY, ALL)
DEFAULT = PRIMARY

CONFIG_SECTION = "navigation"
CONFIG_KEY = "destination_scope"
# Mirrored key-for-key by default_config.DEFAULT_CONFIG["navigation"].
DEFAULTS = {CONFIG_KEY: DEFAULT}

LABELS = {
    PRIMARY: "Primary character only",
    ALL: "All characters (multibox)",
}
CASCADE_LABEL = "Set destination for"
ARROW_TOOLTIP = ("Set destination on: the primary character only, "
                 "or every signed-in character (multibox)")
BUTTON_TEXT = "Set Destination"

# Result.error values
NO_CHARACTER = "no_character"
PRIMARY_SIGNED_OUT = "primary_signed_out"   # "primary" scope, only alts signed in
UNKNOWN_SYSTEM = "unknown_system"

_FAILED_NAMES_SHOWN = 3


def normalize(value) -> str:
    """A scope string, anything unknown -> ``DEFAULT``."""
    if isinstance(value, str):
        v = value.strip().lower()
        if v in SCOPES:
            return v
    return DEFAULT


def from_config(config) -> str:
    """The persisted scope, tolerant of a missing / corrupt block."""
    section = config.get(CONFIG_SECTION) if isinstance(config, dict) else None
    if not isinstance(section, dict):
        return DEFAULT
    return normalize(section.get(CONFIG_KEY))


def _authed(acct) -> bool:
    if acct is None:
        return False
    try:
        return bool(acct.is_authenticated)
    except Exception:
        return False


def _char_key(acct):
    cid = getattr(acct, "character_id", None)
    return ("id", cid) if cid is not None else ("obj", id(acct))


def _same_char(a, b) -> bool:
    if a is None or b is None:
        return False
    return a is b or _char_key(a) == _char_key(b)


def _name(acct) -> str:
    name = getattr(acct, "character_name", None)
    if name:
        return str(name)
    cid = getattr(acct, "character_id", None)
    return f"#{cid}" if cid is not None else "?"


def targets(primary, accounts, scope) -> list:
    """Who gets the waypoint.

    ``"primary"`` -> ``[primary]`` when it is authenticated, else ``[]``.
    ``"all"`` -> every authenticated account, the primary first, one entry per
    character_id (the primary also sits in ``accounts``).
    """
    if normalize(scope) == PRIMARY:
        return [primary] if _authed(primary) else []
    out, seen = [], set()
    for acct in [primary, *(accounts or ())]:
        if not _authed(acct):
            continue
        key = _char_key(acct)
        if key in seen:
            continue
        seen.add(key)
        out.append(acct)
    return out


def no_target_error(primary, accounts, scope) -> str:
    """Why ``targets`` came back empty: ``PRIMARY_SIGNED_OUT`` when the scope
    is "primary" and only other characters are signed in, else
    ``NO_CHARACTER``."""
    if normalize(scope) == PRIMARY and targets(primary, accounts, ALL):
        return PRIMARY_SIGNED_OUT
    return NO_CHARACTER


@dataclass
class Result:
    """What one set-destination request did (built on the worker)."""
    system_name: str
    scope: str = DEFAULT
    system_id: int | None = None
    succeeded: list = field(default_factory=list)   # character names
    failed: list = field(default_factory=list)      # character names
    primary_ok: bool = False
    primary_targeted: bool = False
    error: str = ""     # "" / NO_CHARACTER / PRIMARY_SIGNED_OUT / UNKNOWN_SYSTEM
    superseded: bool = False    # a later request stopped this one part-way

    @property
    def attempted(self) -> int:
        return len(self.succeeded) + len(self.failed)


def _still_current(is_current) -> bool:
    return is_current is None or bool(is_current())


def set_destination(targets, system_id, *, primary=None, system_name="",
                    scope=DEFAULT, is_current=None) -> Result:
    """``set_waypoint(system_id, clear_other=True)`` on every target.

    WORKER-THREAD code: ESI only, never Tk. One target's failure or
    exception never stops the others. ``is_current()``, optional, is asked
    before EVERY target: once it answers False a later request has
    superseded this one, so the loop stops (``Result.superseded``) and the
    later request owns the remaining characters.
    """
    res = Result(system_name=system_name, scope=normalize(scope),
                 system_id=system_id)
    for acct in targets or ():
        if not _still_current(is_current):
            res.superseded = True
            break
        is_primary = _same_char(acct, primary)
        if is_primary:
            res.primary_targeted = True
        try:
            ok = bool(acct.set_waypoint(system_id, clear_other=True))
        except Exception as exc:
            print(f"[Nav] waypoint failed for {_name(acct)}: {exc}")
            ok = False
        (res.succeeded if ok else res.failed).append(_name(acct))
        if ok and is_primary:
            res.primary_ok = True
    return res


def run(system_name, targets, lookup, *, primary=None, scope=DEFAULT,
        is_current=None) -> Result:
    """Resolve ``system_name`` with ``lookup`` (``jump_range.search_system``,
    which may hit ESI) and set it on every target. WORKER-THREAD code.
    ``is_current`` as in ``set_destination``; also asked before the lookup."""
    scope = normalize(scope)
    if not targets:
        return Result(system_name=system_name, scope=scope, error=NO_CHARACTER)
    if not _still_current(is_current):
        return Result(system_name=system_name, scope=scope, superseded=True)
    try:
        sid = lookup(system_name)
    except Exception as exc:
        print(f"[Nav] system lookup failed for {system_name}: {exc}")
        sid = None
    if not sid:
        return Result(system_name=system_name, scope=scope, error=UNKNOWN_SYSTEM)
    return set_destination(targets, sid, primary=primary,
                           system_name=system_name, scope=scope,
                           is_current=is_current)


def summary(result: Result) -> str:
    """One status line, e.g. "Destination Jita set on 4/5 characters -
    failed: Some Pilot"."""
    name = result.system_name
    if result.error == NO_CHARACTER:
        return f"Copied {name} - no signed-in character"
    if result.error == PRIMARY_SIGNED_OUT:
        return f"Copied {name} - the primary character is not signed in"
    if result.error == UNKNOWN_SYSTEM:
        return f"{name}: system not found - copied to clipboard"
    failed = list(result.failed)
    tail = ""
    if failed:
        shown = ", ".join(failed[:_FAILED_NAMES_SHOWN])
        more = len(failed) - _FAILED_NAMES_SHOWN
        tail = f" - failed: {shown}" + (f" +{more} more" if more > 0 else "")
    ok = len(result.succeeded)
    n = result.attempted
    if ok == 0:
        return f"Destination {name} NOT set{tail}"
    if n == 1:
        return f"Destination {name} set on {result.succeeded[0]}"
    return f"Destination {name} set on {ok}/{n} characters{tail}"


def should_push_route(result: Result) -> bool:
    """Draw the star-map route? See the module docstring for the rule."""
    if not result.system_id:
        return False
    if result.primary_ok:
        return True
    return (not result.primary_targeted) and bool(result.succeeded)


def hint_text(scope, has_targets) -> str:
    """The waypoint row's hint after the system buttons."""
    if not has_targets:
        return "  (click to copy)"
    if normalize(scope) == ALL:
        return "  (click to set destination on all characters)"
    return "  (click to set destination)"


def item_label(scope) -> str:
    """The context-menu item's label for the current scope."""
    if normalize(scope) == ALL:
        return "Set destination (all characters)"
    return "Set destination"


def resolve_system_name(text, names):
    """The canonical spelling of ``text`` in ``names`` (case-insensitive), or
    None for an empty / unknown name. While the name list has not loaded yet
    the text is accepted as typed: the worker's lookup validates it (the same
    rule as the staging-list add)."""
    text = (text or "").strip()
    if not text:
        return None
    names = list(names or ())
    if not names:
        return text
    if text in names:
        return text
    low = text.casefold()
    for known in names:
        if known.casefold() == low:
            return known
    return None


# -- Host helpers (no Tk of their own) ---------------------------------------

def current(host) -> str:
    """The live scope: the shared var when it exists, else the config."""
    var = getattr(host, "_destination_scope_var", None)
    if var is not None:
        try:
            return normalize(var.get())
        except Exception:
            pass
    return from_config(getattr(host, "config", None))


def current_targets(host, scope=None) -> list:
    return targets(getattr(host, "esi_auth", None),
                   getattr(host, "esi_accounts", None) or [],
                   current(host) if scope is None else scope)


def no_target_result(host, system_name, scope) -> Result:
    """The Result of a request with no target (clipboard copy only)."""
    scope = normalize(scope)
    error = no_target_error(getattr(host, "esi_auth", None),
                            getattr(host, "esi_accounts", None) or [], scope)
    return Result(system_name, scope=scope, error=error)


def persist(host, scope) -> None:
    """Write the scope through the host's LIVE config (read at call time:
    ``_save_settings`` replaces ``host.config``) and save it."""
    cfg = getattr(host, "config", None)
    if not isinstance(cfg, dict):
        return
    scope = normalize(scope)
    section = cfg.get(CONFIG_SECTION)
    if not isinstance(section, dict):
        section = {}
        cfg[CONFIG_SECTION] = section
    if section.get(CONFIG_KEY) == scope:
        return
    section[CONFIG_KEY] = scope
    save = getattr(host, "_save_config", None)
    if save is not None:
        save()


def notify(callback, result) -> None:
    """Call an optional completion callback; its failure is logged only."""
    if callback is None:
        return
    try:
        callback(result)
    except Exception as exc:
        print(f"[Nav] destination callback failed: {exc}")


# == Tk shell =================================================================
# Everything below touches Tk and runs on the Tk thread only.

def ensure_var(host) -> tk.StringVar:
    """The ONE shared scope var of ``host`` (created on first use, seeded
    from the config). Writing it persists the setting and refreshes the
    waypoint hint; every switch in the UI binds to it."""
    var = getattr(host, "_destination_scope_var", None)
    if var is not None:
        return var
    var = tk.StringVar(master=getattr(host, "root", None),
                       value=from_config(getattr(host, "config", None)))
    host._destination_scope_var = var
    var.trace_add("write", lambda *_a: _on_var_write(host))
    return var


def _on_var_write(host) -> None:
    var = host._destination_scope_var
    raw = var.get()
    scope = normalize(raw)
    if raw != scope:
        var.set(scope)    # Tcl does not re-fire a trace from inside itself
    persist(host, scope)
    refresh_hint(host)


def bind_hint(host, label) -> None:
    """Make ``label`` the waypoint hint that follows the scope."""
    host._destination_scope_hint = label
    refresh_hint(host)


def refresh_hint(host) -> None:
    label = getattr(host, "_destination_scope_hint", None)
    if label is None:
        return
    try:
        if not label.winfo_exists():
            return
        label.config(text=hint_text(current(host), bool(current_targets(host))))
    except tk.TclError:
        pass


def _menu_kw() -> dict:
    # Read ui_theme at CALL time: palette.install rewrites it at boot.
    return dict(tearoff=0, bg=ui_theme.BG_PANEL, fg=ui_theme.FG_TEXT,
                activebackground=ui_theme.BG_ENTRY,
                activeforeground=ui_theme.FG_TEXT,
                selectcolor=ui_theme.FG_ACCENT,
                borderwidth=0, activeborderwidth=0, relief="flat")


def add_scope_items(menu, var) -> None:
    """The two radio items, bound to the shared var."""
    for scope in SCOPES:
        menu.add_radiobutton(label=LABELS[scope], value=scope, variable=var)


def make_scope_menu(parent, var) -> tk.Menu:
    menu = tk.Menu(parent, **_menu_kw())
    add_scope_items(menu, var)
    return menu


def post_menu(widget, menu) -> None:
    """Drop ``menu`` down under ``widget``."""
    x = widget.winfo_rootx()
    y = widget.winfo_rooty() + widget.winfo_height()
    try:
        menu.tk_popup(x, y)
    finally:
        try:
            menu.grab_release()
        except tk.TclError:
            pass


def make_scope_arrow(parent, var, *, style="Dark.TButton",
                     tooltip=ARROW_TOOLTIP) -> ttk.Button:
    """A compact arrow button that drops the scope menu down."""
    btn = ttk.Button(parent, text=ui_helpers.ARROW_GLYPH, style=style, width=2)
    btn.scope_menu = make_scope_menu(btn, var)
    btn.configure(command=lambda: post_menu(btn, btn.scope_menu))
    if tooltip:
        ui_helpers.attach_tooltip(btn, tooltip)
    return btn


def make_set_destination_button(parent, var, *, command,
                                style="Dark.TButton", bg=None):
    """The "Set Destination" button fused to the scope arrow
    (``ui_helpers.make_split_button``)."""
    holder = {}

    def _drop():
        post_menu(holder["frame"].arrow, holder["frame"].scope_menu)

    frame = ui_helpers.make_split_button(
        parent, BUTTON_TEXT, style=style, command=command,
        arrow_command=_drop, arrow_tooltip=ARROW_TOOLTIP, bg=bg)
    holder["frame"] = frame
    frame.scope_menu = make_scope_menu(frame, var)
    return frame


def add_scope_cascade(menu, var, *, make_menu=None, label=CASCADE_LABEL):
    """Add "Set destination for" -> the two radio items to a context menu.
    ``make_menu(parent)`` builds the (themed) submenu when given."""
    sub = make_menu(menu) if make_menu is not None else tk.Menu(menu, **_menu_kw())
    add_scope_items(sub, var)
    menu.add_cascade(label=label, menu=sub)
    return sub


# -- Navigation-tab handlers ------------------------------------------------

def _status(host, text, fg) -> None:
    label = getattr(host, "_wh_status_label", None)
    if label is None:
        return
    try:
        label.config(text=text, fg=fg)
    except tk.TclError:
        pass


def pending_text(name) -> str:
    """The interim status a Navigation-tab click shows until its result."""
    return f"Setting destination {name}..."


def _status_text(host):
    label = getattr(host, "_wh_status_label", None)
    try:
        return str(label.cget("text"))
    except Exception:
        return None


def show_status(host, result: Result) -> None:
    """Completion callback for Navigation-tab callers: the summary goes to
    the tab's status label, coloured by outcome. A SUPERSEDED result only
    replaces its own interim text (the label may already belong to the newer
    request, whose result can arrive in any order): a newer request with no
    status of its own (map / intel menu) must not leave it stuck."""
    if result.superseded:
        if _status_text(host) == pending_text(result.system_name):
            _status(host, f"Destination {result.system_name} replaced by a "
                          "newer request", ui_theme.FG_DIM)
        return
    if result.error in (NO_CHARACTER, PRIMARY_SIGNED_OUT):
        fg = ui_theme.FG_ORANGE                 # copied only
    elif result.error or not result.succeeded:
        fg = ui_theme.FG_RED
    elif result.failed:
        fg = ui_theme.FG_ORANGE
    else:
        fg = ui_theme.FG_GREEN
    _status(host, summary(result), fg)


def set_with_status(host, name) -> None:
    """A Navigation-tab click (the "Set Destination" button, a waypoint
    button): "Setting destination X..." at once, the summary when the worker
    lands (``show_status``)."""
    _status(host, pending_text(name), ui_theme.FG_DIM)
    host._set_destination_or_copy(name, on_done=lambda r: show_status(host, r))


def nav_set_destination(host) -> None:
    """The Navigation tab's "Set Destination" button: the Destination box,
    resolved to its canonical name; empty / unknown -> a status, no ESI."""
    typed = host._wh_dest.get()
    name = resolve_system_name(typed, getattr(host, "_system_names", None))
    if name is None:
        if (typed or "").strip():
            _status(host, f"Unknown system: {typed.strip()}", ui_theme.FG_RED)
        else:
            _status(host, "Enter a destination system", ui_theme.FG_ORANGE)
        return
    set_with_status(host, name)
