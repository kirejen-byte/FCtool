"""Fleet-chat ``fcmap`` command: the pure engine (no Tk, no fc_gui).

Typing ``fcmap`` in Fleet chat from one of the owner's OWN characters opens a
star-map popup over that character's EVE client. This module owns only the
config gate and the whole-line matcher; fc_gui owns the thin seams.

Matching deliberately reuses ``help_command.matches`` so the two commands can
never drift apart on what counts as "the whole line".

Source stays pure ASCII.
"""
from __future__ import annotations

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
