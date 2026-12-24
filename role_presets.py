"""Role Tracker preset helpers (pure: stdlib only, no Tk, no ``fc_gui``).

``BUILTIN_PRESETS``, ``LETTER_MAX``, ``preset_label``, ``parse_preset_fields`` and
``default_presets`` were moved verbatim out of ``fc_gui.py`` so that the
group-configuration items (``group_items_fleet``), which run in the boot hook
before any window exists, share the Fleet tab's own preset rules. ``fc_gui``
keeps its five private names (``_ROLE_BUILTIN_PRESETS``, ...) as aliases of
these same objects.

``CUSTOM_MAX``, ``clean_preset`` and ``label_key`` are what the items add: the
size of the custom row, one untrusted entry made clean (or dropped), and the
way two preset labels are compared.
"""

# The Role Tracker's BUILT-IN preset buttons (row 1), each
# ``(label, letter, title, cap)``. The owner can edit them in place (right-click
# a button); an edited set is persisted as ``config["default_role_presets"]``
# and ``default_presets`` decides at Fleet-tab build time which list wins.
# "Restore built-in" puts the matching tuple from HERE back.
BUILTIN_PRESETS = (
    ("C-Cyno", "c", "Cyno", None),
    ("D-Dictors", "d", "Dictors", None),
    ("F-Fax 3", "f", "FAX", 3),
    ("Z-Defenders-8", "z", "Defenders", 8),
    ("1-Dreads-10", "1", "Dreads", 10),
    ("BT-Bridge titan", "bt", "Bridge titan", None),
    ("CA-Conduit carrier", "ca", "Conduit carrier", None),
    ("CC-Conduit CC", "cc", "Conduit command carrier", None),
)

# Stable role keys matching BUILTIN_PRESETS in exact index order.
BUILTIN_ROLE_KEYS: tuple[str, ...] = (
    "cyno",
    "dictor",
    "fax",
    "defender",
    "dread",
    "bridge_titan",
    "conduit_carrier",
    "conduit_command_carrier",
)

# Pre-Part-6 built-in count kept so legacy 5-entry edited preset lists migrate
# cleanly by appending the 3 new built-ins instead of wiping the FC's edits.
_LEGACY_BUILTIN_COUNT = 5

ROLE_KEY_MAX = 48

_TITLE_TO_ROLE_KEY = {
    "cyno": "cyno",
    "dictor": "dictor",
    "dictors": "dictor",
    "interdictor": "dictor",
    "interdictors": "dictor",
    "fax": "fax",
    "force auxiliary": "fax",
    "dread": "dread",
    "dreads": "dread",
    "dreadnought": "dread",
    "dreadnoughts": "dread",
    "defender": "defender",
    "defenders": "defender",
    "bridge titan": "bridge_titan",
    "bridge_titan": "bridge_titan",
    "conduit carrier": "conduit_carrier",
    "conduit_carrier": "conduit_carrier",
    "conduit cc": "conduit_command_carrier",
    "conduit command carrier": "conduit_command_carrier",
    "conduit_command_carrier": "conduit_command_carrier",
}


def _clean_role_key(raw) -> str:
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s:
        return ""
    return s[:ROLE_KEY_MAX]


def preset_role_key(entry_or_title, *, index: int | None = None) -> str:
    """Return a stable role key for a built-in or custom preset.

    Accepts a preset dict (preserving explicit ``"key"`` when present), a
    4-tuple ``(label, letter, title, cap)``, or a title string. When ``index``
    identifies a built-in slot, the corresponding entry of
    ``BUILTIN_ROLE_KEYS`` is returned directly so edited letters/names keep
    their original identity.
    """
    if isinstance(entry_or_title, dict):
        explicit = _clean_role_key(entry_or_title.get("key"))
        if explicit:
            return explicit
        title = str(entry_or_title.get("title") or "").strip()
    elif isinstance(entry_or_title, (tuple, list)) and len(entry_or_title) >= 3:
        title = str(entry_or_title[2] or "").strip()
    else:
        title = str(entry_or_title or "").strip()

    if index is not None and 0 <= index < len(BUILTIN_ROLE_KEYS):
        return BUILTIN_ROLE_KEYS[index]

    # Strip trailing auto-number suffix like "FAX 2" -> "FAX".
    base = title.rstrip("0123456789 ").strip().lower()
    if base in _TITLE_TO_ROLE_KEY:
        return _TITLE_TO_ROLE_KEY[base]

    # Deterministic slug for custom presets.
    slug_chars = []
    prev_us = False
    for ch in base:
        if ch.isascii() and ch.isalnum():
            slug_chars.append(ch)
            prev_us = False
        elif not prev_us and slug_chars:
            slug_chars.append("_")
            prev_us = True
    slug = "".join(slug_chars).strip("_")
    if not slug:
        slug = "role"
    return f"custom_{slug}"[:ROLE_KEY_MAX]

# Mirrors the role slot's key Entry (``width=2``): a preset key is 1-2 chars.
LETTER_MAX = 2

# The custom preset row (row 2) holds at most this many presets - the Fleet
# tab's own limit (``_MAX_CUSTOM_PRESETS``).
CUSTOM_MAX = 8


def preset_label(letter, title, cap) -> str:
    """A role preset's button label, built exactly the way
    ``_save_role_as_preset`` builds it: ``LETTER-Title`` plus ``-cap`` when a
    cap is set."""
    label = f"{letter.upper()}-{title}"
    if cap is not None:
        label += f"-{cap}"
    return label


def parse_preset_fields(letter, title, cap_text):
    """Validate the role-preset edit dialog's three fields.

    Returns ``((letter, title, cap), None)`` on success or ``(None, message)``
    naming the first problem: the key must be 1-2 non-blank characters, the
    role name non-blank, the cap blank (no cap) or a positive whole number.
    Surrounding whitespace is stripped from every field."""
    letter = str(letter or "").strip()
    title = str(title or "").strip()
    cap_text = str(cap_text or "").strip()
    if not letter:
        return None, "The key cannot be blank."
    if len(letter) > LETTER_MAX:
        return None, (f"The key must be at most {LETTER_MAX} "
                      "characters.")
    if not title:
        return None, "The role name cannot be blank."
    cap = None
    if cap_text:
        # ``str.isdecimal``, not ``str.isdigit``: the latter is also true for
        # characters such as a superscript two, which ``int`` then refuses with
        # a ValueError. ``int`` reads every decimal digit, ASCII or not - up to
        # its parsing limit: a digit string longer than that (4,300 digits by
        # default) makes it raise as well, and is "not a number" like the rest.
        try:
            cap = int(cap_text) if cap_text.isdecimal() else 0
        except ValueError:
            cap = 0
        if cap <= 0:
            return None, "The cap must be blank or a positive whole number."
    return (letter, title, cap), None


def default_presets(config, builtin=BUILTIN_PRESETS) -> list:
    """The Role Tracker's built-in preset list at Fleet-tab build time.

    Uses ``config["default_role_presets"]`` (written only when the owner edits
    a built-in preset: a list of ``{label, letter, title, cap}`` dicts in the
    built-in order) when it is WELL-FORMED — a list of exactly ``len(builtin)``
    dicts, each with a non-blank string ``letter`` and ``title`` and a ``cap``
    that is None or a positive int.

    Legacy migration (Part 6): when ``len(builtin) == 8`` and the stored list
    is a valid 5-entry pre-Part-6 list, all 5 of the FC's edited entries are
    KEPT and the 3 new built-ins (``bt``, ``ca``, ``cc``) are appended.

    Anything else (missing key, non-list, wrong length, one bad entry) falls
    back to ``builtin`` WHOLESALE — never a half-merge. A blank/missing label
    is rebuilt from the other fields. Never raises: a damaged config must not
    stop the Fleet tab from building."""
    fallback = [tuple(p) for p in builtin]
    try:
        stored = config.get("default_role_presets") if isinstance(
            config, dict) else None
        if not isinstance(stored, list):
            return fallback
        is_legacy_5 = (
            len(stored) == _LEGACY_BUILTIN_COUNT
            and len(fallback) == len(BUILTIN_PRESETS)
        )
        if len(stored) != len(fallback) and not is_legacy_5:
            return fallback
        out = []
        for p in stored:
            if not isinstance(p, dict):
                return fallback
            letter, title, cap = p.get("letter"), p.get("title"), p.get("cap")
            if not isinstance(letter, str) or not letter.strip():
                return fallback
            if not isinstance(title, str) or not title.strip():
                return fallback
            if cap is not None and (isinstance(cap, bool)
                                    or not isinstance(cap, int) or cap <= 0):
                return fallback
            label = p.get("label")
            if not isinstance(label, str) or not label.strip():
                label = preset_label(letter, title, cap)
            out.append((label, letter, title, cap))
        if is_legacy_5:
            out.extend(fallback[_LEGACY_BUILTIN_COUNT:])
        return out
    except Exception:
        return fallback


def clean_preset(raw):
    """One untrusted preset entry as ``{label, letter, title, cap}``, or ``None``.

    ``raw`` must be a dict whose ``letter`` and ``title`` are text and whose
    ``letter`` / ``title`` / ``cap`` pass the edit dialog's own rule
    (``parse_preset_fields``, the cap handed over as the text the dialog would
    hold - so a missing or ``None`` cap is "no cap", and a bool, a float or
    anything else that is not a positive whole number is refused). The result
    is a NEW dict with those four keys (plus ``"key"`` when ``raw`` contains a
    valid non-empty string ``"key"``, stripped and clipped to 48 chars): the
    fields stripped, the cap ``None`` or a positive ``int``, and a blank,
    missing or non-text ``label`` rebuilt by ``preset_label``. Total: never
    raises, never edits ``raw``."""
    try:
        if not isinstance(raw, dict):
            return None
        letter, title, cap = raw.get("letter"), raw.get("title"), raw.get("cap")
        if not isinstance(letter, str) or not isinstance(title, str):
            return None
        parsed, _error = parse_preset_fields(
            letter, title, "" if cap is None else str(cap))
        if parsed is None:
            return None
        letter, title, cap = parsed
        label = raw.get("label")
        label = label.strip() if isinstance(label, str) else ""
        if not label:
            label = preset_label(letter, title, cap)
        out = {"label": label, "letter": letter, "title": title, "cap": cap}
        key = _clean_role_key(raw.get("key"))
        if key:
            out["key"] = key
        return out
    except Exception:
        return None


def label_key(label) -> str:
    """The key two preset labels are compared by: the label itself.

    Mirrors ``FCToolGUI._role_preset_label_taken`` (and the checks in
    ``_save_role_as_preset`` / ``_rename_custom_preset``), which compare labels
    with a plain ``==`` - exact, case-sensitive, not stripped. So ``C-Cyno``
    and ``c-cyno`` are two presets here exactly as they are on the Fleet tab.
    Anything that is not text has the key ``""``."""
    return label if isinstance(label, str) else ""
