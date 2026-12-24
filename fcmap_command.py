"""Fleet-chat ``fcmap`` command: the pure engine (no Tk, no fc_gui).

Typing ``fcmap`` in Fleet chat from one of the owner's OWN characters opens a
star-map popup over that character's EVE client. This module owns only the
config gate and the whole-line matcher; fc_gui owns the thin seams.

Matching deliberately reuses ``help_command.matches`` so the two commands can
never drift apart on what counts as "the whole line".

Source stays pure ASCII.
"""
from __future__ import annotations

import copy

import help_command

#: House per-key defaulting, mirrored key-for-key in
#: ``default_config.DEFAULT_CONFIG['fcmap_command']``.
DEFAULTS = {
    "enabled": True,
    "keyword": "fcmap",      # whole-line match; BLANK = off
    "idle_close_s": 120,     # popup auto-close after this many idle seconds; 0 = never
}

#: Per-sender double-send guard.
COOLDOWN_SECONDS = 3.0
#: Upper clamp for ``idle_close_s`` (one hour).
IDLE_CLOSE_MAX_S = 3600


def _idle(raw) -> int:
    if isinstance(raw, bool):
        return DEFAULTS["idle_close_s"]
    if isinstance(raw, int):             # before float(): 10**400 overflows it
        if raw < 0:
            return DEFAULTS["idle_close_s"]
        return min(raw, IDLE_CLOSE_MAX_S)
    try:
        num = float(raw)
    except (TypeError, ValueError, OverflowError):
        return DEFAULTS["idle_close_s"]
    if num != num or num < 0:            # NaN or negative -> default
        return DEFAULTS["idle_close_s"]
    if num >= IDLE_CLOSE_MAX_S:          # includes inf
        return IDLE_CLOSE_MAX_S
    if num == 0:
        return 0
    return max(1, int(num))              # 0.5 must not become "never"


def normalize_config(cfg) -> dict:
    """Coerce ``config['fcmap_command']`` into a fully-populated, sane dict.

    Never raises, never mutates the caller's dict. An ABSENT keyword inherits
    the default; an explicitly BLANK one stays blank (and disables)."""
    src = cfg if isinstance(cfg, dict) else {}
    out = dict(DEFAULTS)
    out["enabled"] = bool(src.get("enabled", DEFAULTS["enabled"]))
    out["keyword"] = str(src.get("keyword", DEFAULTS["keyword"]) or "").strip()
    out["idle_close_s"] = _idle(src.get("idle_close_s",
                                        DEFAULTS["idle_close_s"]))
    return out


def is_enabled(cfg) -> bool:
    """The single master gate. A blank keyword counts as off. Never raises."""
    norm = normalize_config(cfg)
    return bool(norm["enabled"] and norm["keyword"])


def matches(text, keyword) -> bool:
    """Is ``text`` (one whole chat line) the fcmap command for ``keyword``?
    Same rules as ``help_command.matches``; a blank keyword matches nothing."""
    return help_command.matches(text, keyword)


# -- popup policy (pure halves of fc_gui's _fcmap_show) ------------------------

#: Separator in the popup's title bar ("Map . <Region> . <Char>", middle dot).
TITLE_SEP = " " + chr(0xB7) + " "
#: Status line when the character's system is known but not on the K-space
#: map (J-space, Pochven, Zarzakh ...): the popup keeps the universe view.
STATUS_NOT_ON_MAP = "location not on the map"
#: Status line when no location could be read at all.
STATUS_UNKNOWN = "location unknown"
#: Map layers that fetch on their own (owner decision D5): off in the popup.
#: Chars sweeps every account's ESI every 60 s; Sov is a lazy ESI pull.
_POPUP_LAYERS_OFF = ("chars", "sov")


def popup_map_cfg(map_cfg) -> dict:
    """The popup MapTab's cfg: a DEEP copy of ``config['map']`` (the popup
    never writes the owner's map settings) without ``camera`` (the popup
    frames a region instead), with the self-fetching layers off and the ESI
    kill-heat ambient loop disabled. Never raises; junk -> a minimal dict."""
    out = {}
    if isinstance(map_cfg, dict):
        try:
            out = copy.deepcopy(map_cfg)
        except Exception:
            out = {}
    out.pop("camera", None)
    layers = out.get("layers")
    layers = dict(layers) if isinstance(layers, dict) else {}
    for key in _POPUP_LAYERS_OFF:
        layers[key] = False
    out["layers"] = layers
    out["kill_heat_esi"] = False
    return out


#: The Map tab callbacks the popup's MapTab may keep: an ALLOW-list, so a
#: callback added to the Map tab later stays out of the popup until someone
#: decides it is safe there. Kept = read-only, clipboard-only, or an explicit
#: in-game action whose result reaches both maps through map_fanout:
#:   set_destination        -- the in-game waypoint (the reason for a map over
#:                             the client); its route push fans out to both;
#:   destination_scope_var  -- the "Set destination for" cascade's shared var
#:                             (the same one app setting the Map tab edits);
#:   copy                   -- system name to the clipboard;
#:   get_bridges            -- read-only bridge pairs at show;
#:   get_system_structures  -- read-only hover list of structures.
#: Dropped (everything else), because from a popup over a live game client:
#:   get_infrastructure     -- ADOPTS the popup's filter dict as the app's and
#:                             re-pushes to BOTH maps (the Map tab's chips
#:                             vanished while its Infra box read ON);
#:   open_infra_manager     -- opens the manager window behind the client;
#:   open_dotlan            -- opens a browser window (may land behind it);
#:   navigate_wh / titan_bridge -- switch the MAIN window's
#:                             notebook tab (behind the client) and fill it;
#:   add_/remove_*_staging  -- rewrite the saved staging lists (config);
#:   get_char_filter_roles / apply_char_filter / recompute_char_filter --
#:                             Chars is off in the popup (D5), and the apply
#:                             writes the MAP TAB's filter, not the popup's.
POPUP_CALLBACKS = ("set_destination", "destination_scope_var", "copy",
                   "get_bridges", "get_system_structures", "on_intel_click")


def popup_callbacks(main_callbacks) -> dict:
    """The popup MapTab's callbacks: a NEW dict holding only the
    ``POPUP_CALLBACKS`` entries of ``main_callbacks`` that are present and
    callable. Never raises; junk -> ``{}``."""
    if not isinstance(main_callbacks, dict):
        return {}
    return {k: main_callbacks[k] for k in POPUP_CALLBACKS
            if callable(main_callbacks.get(k))}


def popup_action(open_owner_key, key) -> str:
    """Owner decision D1, one popup at a time: ``"open"`` when none is open,
    ``"close"`` when the SAME character asks again (toggle), ``"move"`` when
    another character asks (re-target over that client)."""
    if open_owner_key is None:
        return "open"
    return "close" if open_owner_key == key else "move"


def popup_title(region_name, char_name) -> str:
    """Title-bar text ``Map . <Region> . <Char>``; empty parts are dropped."""
    parts = ["Map"] + [str(p) for p in (region_name, char_name) if p]
    return TITLE_SEP.join(parts)


def popup_status(system_id, region_id) -> str:
    """The popup's status line: blank when framed on a region, else why not."""
    if region_id:
        return ""
    return STATUS_NOT_ON_MAP if system_id else STATUS_UNKNOWN
