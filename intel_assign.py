"""EWAR / tackle assignment and the EVE-mails that carry it (pure: no Tk, no ESI).

The Assign window (``intel_assign_ui``) feeds this module three things:

* the HOSTILES of one capture episode (``Hostile``: name, character id, hull);
* the FRIENDLIES from the latest fleet ESI pull (``Friendly``: name, character
  id, hull, and the EWAR / tackle module kinds their DOCTRINE fit carries);
* one or more PLANS ("lists"): EWAR or tackle, which module kind the list is
  for, and which hostile hulls were picked as targets.

and gets back assignments (one target per friendly per list), the EVE-mail(s)
for each list, and the projected cover.

Rules, as the owner specified them (2026-12-04)
------------------------------------------------
EWAR list:
  * Friendlies >= targets: every target gets one, then the spare friendlies
    DOUBLE UP. Doubling goes in target-priority order (logi, then recons /
    command, ...; ``overview_scan.DEFAULT_TIERS``) so the second jammer lands
    on the ship that matters most.
  * Friendlies < targets: targets are taken A-Z by CHARACTER name, one
    friendly each, until no friendly is left.
Tackle list (always, on top of the picked targets):
  * every hostile MONITOR gets 2 tacklers first, and a 3rd when there are
    friendlies to spare (never more than 3);
  * every COMMAND SHIP gets at least 1, unless command ships are more than
    half of the hostile fleet (then they are ordinary targets);
  * the remaining picked targets as in the EWAR rules (A-Z when short,
    priority-ordered doubling when long).

Each list makes its OWN mail(s): an EWAR list and a tackle list never share a
mail, even when they are sent together. A list's mail goes to exactly the
friendlies named in its body, as one multi-recipient mail; it is split when
the body would pass :data:`MAIL_BODY_LIMIT` characters or the recipients
:data:`MAIL_MAX_RECIPIENTS`.

Body line format (owner's spec): ``Friendly -> <hostile link> / SHIPTYPE``,
the hostile's name a ``showinfo:1377//<id>`` character link (right-click in
game gives the info / zKill menu; it is NOT an in-space link, ESI cannot see
other pilots' ships), the ship type plain text.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable, Mapping, Sequence

from overview_scan import DEFAULT_TIERS, tier_of

# ---------------------------------------------------------------------------
# Module kinds: what a doctrine fit can bring to a list
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Kind:
    key: str
    label: str
    words: tuple[str, ...]        # case-insensitive substrings of the module name
    groups: frozenset[int]        # dogma group ids (when the SDE table is loaded)
    modes: frozenset[str]         # "ewar" and/or "tackle"


def _k(key, label, words, groups, modes):
    return Kind(key, label, tuple(words), frozenset(groups), frozenset(modes))


#: Order = drop-down order. Group 52 holds BOTH disruptors and scramblers, so
#: those two are told apart by name ("Scrambler"); the HIC's focused point
#: (Warp Disruption Field Generator, group 899) is checked before either.
KINDS: tuple[Kind, ...] = (
    _k("ecm", "ECM", ("ECM",), (201,), ("ewar",)),
    _k("damp", "Sensor Dampener", ("Sensor Dampener",), (208,), ("ewar",)),
    _k("disrupt", "Weapon Disruptor",
       ("Tracking Disruptor", "Guidance Disruptor", "Weapon Disruptor"),
       (291,), ("ewar",)),
    _k("paint", "Target Painter", ("Target Painter",), (379,), ("ewar",)),
    _k("neut", "Energy Neutralizer", ("Energy Neutralizer",), (71,), ("ewar",)),
    _k("web", "Stasis Webifier", ("Stasis Webifier",), (65,), ("ewar", "tackle")),
    _k("grapple", "Stasis Grappler", ("Stasis Grappler",), (1672,), ("tackle",)),
    _k("hic", "HIC focused point", ("Warp Disruption Field Generator",),
       (899,), ("tackle",)),
    _k("scram", "Warp Scrambler", ("Warp Scrambler",), (), ("tackle",)),
    _k("point", "Warp Disruptor", ("Warp Disruptor",), (52,), ("tackle",)),
)
KIND_BY_KEY: dict[str, Kind] = {k.key: k for k in KINDS}

#: Pseudo-kinds offered first in each mode's drop-down.
ANY_EWAR = "any_ewar"
ANY_TACKLE = "any_tackle"        # point, scram or HIC point (not webs)
_ANY_TACKLE_KEYS = frozenset({"point", "scram", "hic"})
_ANY_EWAR_KEYS = frozenset(k.key for k in KINDS if "ewar" in k.modes)

MODES = ("ewar", "tackle")
MODE_LABEL = {"ewar": "EWAR", "tackle": "Tackle"}


#: Fuller names for the places with room for them (the "Module" drop-down, the
#: mail's first line): one kind covers two modules the game names differently.
_LONG_LABEL = {"disrupt": "Weapon Disruptor (tracking / guidance)"}


def kind_label(key: str, long: bool = False) -> str:
    """A kind's name. Short in tab titles, mail subjects (which may end in
    their own "(1/2)") and sentences; ``long`` where kinds are listed."""
    if key == ANY_EWAR:
        return "Any EWAR"
    if key == ANY_TACKLE:
        return "Any point / scram"
    if long and key in _LONG_LABEL:
        return _LONG_LABEL[key]
    k = KIND_BY_KEY.get(key)
    return k.label if k else key


def module_kind(name: str, group_id: int | None = None) -> str | None:
    """The :class:`Kind` key of one fitted module, or None.

    Name first (the fit text always has it, and it is the only way to tell a
    scrambler from a disruptor), then the dogma group when the SDE table could
    answer. ``"ECM"`` is matched as a WORD so "Shield Recharger" etc. never
    hit it."""
    text = str(name or "")
    low = text.casefold()
    for k in KINDS:
        for w in k.words:
            if w == "ECM":
                if re.search(r"(?<![A-Za-z])ECM(?![A-Za-z])", text):
                    return k.key
            elif w.casefold() in low:
                return k.key
    if group_id:
        for k in KINDS:
            if group_id in k.groups:
                return k.key
    return None


def fit_kinds(modules: Iterable, group_of: Callable[[int], int | None] | None = None
              ) -> frozenset[str]:
    """Kinds carried by a fit's modules (objects with ``type_id`` and
    ``name``, e.g. ``fit_models.ParsedModule``). Offline modules count: a
    doctrine fit lists what the pilot SHOULD have."""
    out = set()
    for m in modules or ():
        gid = None
        if group_of is not None:
            try:
                gid = group_of(int(getattr(m, "type_id", 0) or 0))
            except Exception:
                gid = None
        key = module_kind(getattr(m, "name", ""), gid)
        if key:
            out.add(key)
    return frozenset(out)


def kind_matches(choice: str, kinds: Iterable[str]) -> bool:
    kinds = set(kinds)
    if choice == ANY_EWAR:
        return bool(kinds & _ANY_EWAR_KEYS)
    if choice == ANY_TACKLE:
        return bool(kinds & _ANY_TACKLE_KEYS)
    return choice in kinds


# ---------------------------------------------------------------------------
# Hostile roles (the "by role" picker)
# ---------------------------------------------------------------------------

ROLE_OF_GROUP: dict[str, str] = {
    "Logistics": "Logistics", "Logistics Frigate": "Logistics",
    "Force Auxiliary": "Logistics",
    "Combat Recon Ship": "EWAR / Recon", "Force Recon Ship": "EWAR / Recon",
    "Electronic Attack Ship": "EWAR / Recon",
    "Command Ship": "Command / Links", "Command Destroyer": "Command / Links",
    "Flag Cruiser": "Command / Links",
    "Interceptor": "Tackle", "Interdictor": "Tackle",
    "Heavy Interdiction Cruiser": "Tackle",
    "Heavy Assault Cruiser": "DPS", "Strategic Cruiser": "DPS",
    "Tactical Destroyer": "DPS", "Assault Frigate": "DPS",
    "Battleship": "DPS", "Marauder": "DPS", "Black Ops": "DPS",
    "Combat Battlecruiser": "DPS", "Attack Battlecruiser": "DPS",
    "Cruiser": "DPS", "Destroyer": "DPS", "Frigate": "DPS",
    "Stealth Bomber": "DPS", "Covert Ops": "Support",
    "Dreadnought": "Capital", "Lancer Dreadnought": "Capital",
    "Carrier": "Capital", "Supercarrier": "Capital", "Titan": "Capital",
    "Command Carrier": "Capital",
    "Capsule": "Not a target", "Shuttle": "Not a target",
}
ROLE_ORDER = ("Logistics", "EWAR / Recon", "Command / Links", "Tackle", "DPS",
              "Capital", "Support", "Other", "Not a target")


def role_of(group: str) -> str:
    return ROLE_OF_GROUP.get(group or "", "Other")


MONITOR = "Monitor"
COMMAND_SHIP_GROUP = "Command Ship"

# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Hostile:
    name: str
    char_id: int = 0
    ship: str = ""
    ship_type_id: int = 0
    group: str = ""

    @property
    def key(self) -> str:
        return self.name.casefold()

    @property
    def role(self) -> str:
        return role_of(self.group)

    @property
    def is_monitor(self) -> bool:
        return self.ship.casefold() == MONITOR.casefold()

    @property
    def is_command_ship(self) -> bool:
        return self.group == COMMAND_SHIP_GROUP


@dataclass(frozen=True)
class Friendly:
    name: str
    char_id: int = 0
    ship: str = ""
    ship_type_id: int = 0
    kinds: frozenset[str] = frozenset()
    fit_name: str = ""
    manual: bool = False          # typed in by the FC, not from the fleet pull

    @property
    def key(self) -> str:
        return self.name.casefold()


@dataclass(frozen=True)
class Assignment:
    friendly: Friendly
    target: Hostile


def _az(people):
    return sorted(people, key=lambda p: (p.name.casefold(), p.name))


def _priority(h: Hostile, tiers):
    return (tier_of(h.group, tiers), h.name.casefold())


def eligible_friendlies(roster: Iterable[Friendly], kind: str) -> list[Friendly]:
    """Who can serve a list for ``kind``: a fleet member whose doctrine fit
    carries it, or a pilot the FC added by hand (trusted as given). A-Z,
    one entry per name."""
    out, seen = [], set()
    for f in roster:
        if f.key in seen:
            continue
        if f.manual or kind_matches(kind, f.kinds):
            seen.add(f.key)
            out.append(f)
    return _az(out)


def kind_counts(roster: Iterable[Friendly], mode: str) -> list[tuple[str, int]]:
    """``[(kind_key, pilots)]`` for one mode's drop-down: the "any" choice
    first, then every kind present in the fleet, most pilots first."""
    roster = [f for f in roster if not f.manual]
    keys = [k.key for k in KINDS if mode in k.modes]
    counts = [(k, sum(1 for f in roster if k in f.kinds)) for k in keys]
    counts = sorted((c for c in counts if c[1]), key=lambda kv: -kv[1])
    any_key = ANY_EWAR if mode == "ewar" else ANY_TACKLE
    any_n = sum(1 for f in roster if kind_matches(any_key, f.kinds))
    return [(any_key, any_n)] + counts


# ---------------------------------------------------------------------------
# Assignment
# ---------------------------------------------------------------------------


@dataclass
class Plan:
    """One list. ``selected`` = hostile SHIP TYPE names picked as targets
    (the picker turns a role or class tick into its type names)."""
    mode: str = "ewar"
    kind: str = ANY_EWAR
    selected: frozenset[str] = frozenset()
    extra_pilots: tuple[str, ...] = ()      # manual friendlies (names)

    @property
    def title(self) -> str:
        return f"{MODE_LABEL.get(self.mode, self.mode)}: {kind_label(self.kind)}"


@dataclass
class Result:
    plan: Plan
    assignments: list[Assignment]
    targets: list[Hostile]                 # every hostile this list must cover
    mandatory: list[Hostile] = field(default_factory=list)
    unassigned: list[Friendly] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    #: A fresh spread would cover more; now every pilot keeps his target.
    stuck: bool = False

    @property
    def covered(self) -> set[str]:
        return {a.target.key for a in self.assignments}

    @property
    def cover_pct(self) -> int:
        return cover_percent(self.covered, {t.key for t in self.targets})


def cover_percent(covered: set[str], targets: set[str]) -> int:
    if not targets:
        return 0
    return round(100 * len(covered & targets) / len(targets))


def _per_target(out: Iterable[Assignment]) -> dict[str, int]:
    count: dict[str, int] = {}
    for a in out:
        count[a.target.key] = count.get(a.target.key, 0) + 1
    return count


def _fill(pool: list[Friendly], targets: list[Hostile], out: list[Assignment],
          upto: int = 1):
    """One friendly for each target that has fewer than ``upto``, in
    ``targets`` order, while any remain."""
    count = _per_target(out)
    for t in targets:
        if not pool:
            return
        if count.get(t.key, 0) < upto:
            out.append(Assignment(pool.pop(0), t))


def _double_up(pool, targets, out, cap: Mapping[str, int] | None = None):
    """Each spare friendly to the target with the fewest, the first of them in
    ``targets`` (already in priority order). ``cap``: max friendlies per target
    key (Monitors: 3)."""
    count = _per_target(out)
    while pool:
        free = [t for t in targets
                if count.get(t.key, 0) < (cap or {}).get(t.key, len(out) + 1)]
        if not free:
            return
        t = min(free, key=lambda t: count.get(t.key, 0))
        out.append(Assignment(pool.pop(0), t))
        count[t.key] = count.get(t.key, 0) + 1


def _dedupe(hostiles: Iterable[Hostile]) -> list[Hostile]:
    out, seen = [], set()
    for h in hostiles:
        if h.key and h.key not in seen:
            seen.add(h.key)
            out.append(h)
    return out


def assign(plan: Plan, roster: Sequence[Friendly], hostiles: Sequence[Hostile],
           tiers: Mapping[str, int] | None = None,
           keep: Mapping[str, str] | None = None) -> Result:
    """Assign one list. ``hostiles`` = the episode's whole hostile fleet
    (deduplicated; friendlies already removed), ``roster`` = everybody the
    fleet pull + the FC's manual names offer.

    ``keep``: friendly key -> target key of an earlier spread. A pilot whose
    target is still one stays on it, and only the others are spread: his orders
    may be out already, and an evemail cannot be taken back."""
    tiers = dict(tiers or DEFAULT_TIERS)
    fleet = _dedupe(hostiles)
    picked = [h for h in fleet if h.ship in plan.selected]
    pool = eligible_friendlies(roster, plan.kind)
    out: list[Assignment] = []
    notes: list[str] = []
    mandatory: list[Hostile] = []

    if plan.mode == "tackle":
        monitors = _az(h for h in fleet if h.is_monitor)
        cmds = _az(h for h in fleet if h.is_command_ship)
        cmd_rule = bool(cmds) and len(cmds) * 2 <= len(fleet)
        if cmds and not cmd_rule:
            notes.append(f"Command ships are {len(cmds)} of {len(fleet)} hostiles "
                         "(over half): no guaranteed tackler each.")
        mandatory = monitors + (cmds if cmd_rule else [])
        targets = _dedupe(mandatory + picked)
        _keep(pool, targets, out, keep, cap={h.key: 3 for h in monitors})
        # Monitors: a first tackler each, then a second each (2 before 3).
        _fill(pool, monitors, out)
        _fill(pool, monitors, out, 2)
        if cmd_rule:
            _fill(pool, cmds, out)
        done = {h.key for h in mandatory}
        rest = _az(h for h in picked if h.key not in done)
        _fill(pool, rest, out)
        # Spare: a 3rd on each Monitor, then doubling over everything.
        _fill(pool, monitors, out, 3)
        everything = sorted(_dedupe(mandatory + picked),
                            key=lambda h: _priority(h, tiers))
        _double_up(pool, everything, out, cap={h.key: 3 for h in monitors})
        if monitors and len(pool) == 0:
            short = [m.name for m in monitors
                     if sum(1 for a in out if a.target.key == m.key) < 2]
            if short:
                notes.append("Not enough tacklers for 2 on every Monitor: "
                             + ", ".join(short))
    else:
        targets = list(picked)
        _keep(pool, targets, out, keep)
        _fill(pool, _az(picked), out)
        _double_up(pool, sorted(picked, key=lambda h: _priority(h, tiers)), out)
        open_ = len(picked) - len(_per_target(out))      # kept pilots can share a target
        if open_:
            notes.append(f"{open_} target(s) uncovered" + (
                f": only {len(out)} pilot(s) for {len(picked)} targets (A-Z)."
                if len(out) < len(picked) else "."))
    out.sort(key=lambda a: (a.friendly.name.casefold(), a.friendly.name))
    result = Result(plan, out, targets, mandatory, list(pool), notes)
    if keep and _missing(result):
        result.stuck = _missing(assign(plan, roster, hostiles, tiers)) < _missing(result)
        if result.stuck:
            notes.append("A new spread would cover more, but every pilot keeps his target.")
    return result


def _missing(result: Result) -> int:
    """How many pilots the targets still need: one each, two on a Monitor to
    tackle."""
    count = _per_target(result.assignments)
    monitors = {h.key for h in result.mandatory if h.is_monitor}
    return sum(max(0, (2 if t.key in monitors else 1) - count.get(t.key, 0))
               for t in result.targets)


def _keep(pool: list[Friendly], targets: list[Hostile], out: list[Assignment],
          keep: Mapping[str, str] | None, cap: Mapping[str, int] | None = None):
    """Move the pilots whose target is still one from ``pool`` to ``out``."""
    by_key = {t.key: t for t in targets}
    count: dict[str, int] = {}
    for f in list(pool):
        t = by_key.get((keep or {}).get(f.key, ""))
        n = count.get(t.key, 0) if t else 0
        if t and n < (cap or {}).get(t.key, n + 1):
            count[t.key] = n + 1
            pool.remove(f)
            out.append(Assignment(f, t))


def combined_cover(results: Sequence[Result]) -> int:
    """Projected cover across every list: distinct hostiles with at least one
    assignment / distinct hostiles any list asked to cover."""
    covered, wanted = set(), set()
    for r in results:
        covered |= r.covered
        wanted |= {t.key for t in r.targets}
    return cover_percent(covered, wanted)


# ---------------------------------------------------------------------------
# EVE-mail
# ---------------------------------------------------------------------------

#: ESI's documented maxLength for a mail body is 10000 characters; the body is
#: counted with its markup. A margin is kept for the header and any client
#: re-encoding.
MAIL_BODY_LIMIT = 8000
#: ESI's documented maxItems for ``recipients``.
MAIL_MAX_RECIPIENTS = 50
MAIL_SUBJECT_LIMIT = 150
CHARACTER_TYPE_ID = 1377       # the generic showinfo type for a character


@dataclass
class Mail:
    subject: str
    body: str                     # EVE markup (HTML subset)
    recipients: list[int]         # character ids
    lines: list[str]              # plain-text preview, one per assignment
    list_title: str
    part: int = 1
    parts: int = 1
    missing_ids: list[str] = field(default_factory=list)   # friendlies with no id
    assignments: list[Assignment] = field(default_factory=list)


def _esc(text: str) -> str:
    return html.escape(str(text or ""), quote=True)


def hostile_link(h: Hostile) -> str:
    if h.char_id:
        return f'<a href="showinfo:{CHARACTER_TYPE_ID}//{int(h.char_id)}">{_esc(h.name)}</a>'
    return _esc(h.name)


#: The most a character link adds to a line. Counted for every target, so a link
#: a later name check adds never moves a line into another mail.
_LINK_ROOM = len(f'<a href="showinfo:{CHARACTER_TYPE_ID}//{2 ** 31}"></a>')


def mail_line(a: Assignment) -> tuple[str, str]:
    """``(markup, plain)`` for one assignment."""
    ship = a.target.ship or "?"
    markup = f"{_esc(a.friendly.name)} -> {hostile_link(a.target)} / {_esc(ship)}"
    plain = f"{a.friendly.name} -> {a.target.name} / {ship}"
    return markup, plain


def mail_header(result: Result, sender: str = "", stamp: str = "") -> tuple[str, str]:
    """``(markup, plain)`` header block for one list's mail: just
    ``<MODE> ASSIGNMENTS - <kind>``. ``sender``/``stamp`` are accepted for
    caller compatibility but no longer shown."""
    plan = result.plan
    first = (f"{MODE_LABEL.get(plan.mode, plan.mode).upper()} ASSIGNMENTS - "
             f"{kind_label(plan.kind, long=True)}")
    return f"<b>{_esc(first)}</b><br><br>", first


def build_mails(result: Result, sender: str = "", stamp: str = "",
                body_limit: int = MAIL_BODY_LIMIT,
                max_recipients: int = MAIL_MAX_RECIPIENTS) -> list[Mail]:
    """One list's mails. Recipients = the friendlies named in that mail's body
    (those with a character id). Split on the body limit or the recipient cap;
    every part repeats the header so each mail stands alone."""
    if not result.assignments:
        return []
    head_markup, _ = mail_header(result, sender, stamp)
    chunks: list[list[Assignment]] = [[]]
    size = len(head_markup)
    rcpts: set[int] = set()
    for a in result.assignments:
        markup, _ = mail_line(replace(a, target=replace(a.target, char_id=0)))
        add = len(markup) + _LINK_ROOM + len("<br>")
        new_r = a.friendly.char_id and a.friendly.char_id not in rcpts
        if chunks[-1] and (size + add > body_limit
                           or (new_r and len(rcpts) >= max_recipients)):
            chunks.append([])
            size, rcpts = len(head_markup), set()
        chunks[-1].append(a)
        size += add
        if a.friendly.char_id:
            rcpts.add(a.friendly.char_id)
    mails = []
    n = len(chunks)
    base = result.plan.title
    for i, chunk in enumerate(chunks, 1):
        lines_m, lines_p = zip(*(mail_line(a) for a in chunk))
        recipients = list(dict.fromkeys(a.friendly.char_id for a in chunk
                                        if a.friendly.char_id))
        missing = [a.friendly.name for a in chunk if not a.friendly.char_id]
        subject = base + (f" ({i}/{n})" if n > 1 else "")
        mails.append(Mail(subject[:MAIL_SUBJECT_LIMIT],
                          head_markup + "<br>".join(lines_m),
                          recipients, list(lines_p), base, i, n, missing, chunk))
    return mails


NAMES_SHOWN = 5


def names_text(names: Iterable[str]) -> str:
    names = sorted(set(names), key=str.casefold)
    more = len(names) - NAMES_SHOWN
    return ", ".join(names[:NAMES_SHOWN]) + (f" +{more} more" if more > 0 else "")


@dataclass
class SendRecord:
    """What was mailed for ONE capture since the app started. Every Assign window
    of that capture shares it, so closing one forgets nothing."""
    sent: set = field(default_factory=set)              # keys of mails that arrived
    unknown: dict = field(default_factory=dict)         # key -> subject: no clear answer
    pilots: dict[int, bool] = field(default_factory=dict)   # recipient -> surely mailed?
    targets: dict[str, Hostile] = field(default_factory=dict)   # everyone mailed as target
    #: list title -> {pilot key: target key} as mailed: a new window starts from it
    pairs: dict[str, dict[str, str]] = field(default_factory=dict)
    typed: set[str] = field(default_factory=set)        # in the open window's "Also assign"
    busy: bool = False                                  # a queue is still running
    renamed: dict[str, Hostile] = field(default_factory=dict)   # key read first -> him now
    _seen: list[tuple[object, str]] = field(default_factory=list)   # (pilot, his name)

    def add(self, mail: Mail, *, certain: bool):
        for cid in mail.recipients:
            self.pilots[cid] = certain or self.pilots.get(cid, False)
        for a in getattr(mail, "assignments", ()):
            self.targets[a.target.key] = a.target
            self.pairs.setdefault(mail.list_title, {})[a.friendly.key] = a.target.key

    def follow(self, pilots: Iterable):
        """The capture's pilots now. Who got another name since the last call (a
        misread one was corrected, by EVE or by hand) is still the same target."""
        pilots = list(pilots)
        still = {p.name.casefold() for p in pilots}
        here = {id(p) for p in pilots}
        for p, old in self._seen:
            old = old.casefold()
            if id(p) in here and old not in still:
                him = Hostile(p.name, p.char_id)
                earlier = [key for key, h in self.renamed.items() if h.key == old]
                self.renamed.update(dict.fromkeys([*earlier, old], him))
        self._seen = [(p, p.name) for p in pilots]

    def key_now(self, key: str) -> str:
        return self.renamed[key].key if key in self.renamed else key

    def now_among(self, names: Iterable[str], ids: Iterable[int],
                  targets: Iterable[Hostile] | None = None) -> list[str]:
        """Which of ``targets`` (everyone mailed) are one of these pilots after
        all, under the names they have now."""
        now = _dedupe(self.renamed.get(t.key, t) for t in (
            self.targets.values() if targets is None else targets))
        others = {t.key for t in without_pilots(now, names, ids)}
        return [t.name for t in now if t.key not in others]

    def friends_text(self, blue_names, blue_ids, fleet_names, fleet_ids) -> str:
        """"Already mailed as target, now blue: X", or "". Who was only typed in
        as a pilot to assign is said to be just that."""
        blue = self.now_among(blue_names, blue_ids)
        mates = [n for n in self.now_among(fleet_names, fleet_ids) if n not in blue]
        typed = [n for n in self.now_among(self.typed, ()) if n not in blue + mates]
        return "\n".join(f"Already mailed as target, now {what}: {names_text(names)}"
                         for what, names in (("blue", blue), ("in your fleet", mates),
                                            ("in 'Also assign'", typed))
                         if names)


def second_mail_text(mails: Sequence[Mail], record: SendRecord) -> str:
    """The warning for pilots who get more than one mail for this capture, with
    how many and who; "" when nobody does."""
    names = {a.friendly.char_id: a.friendly.name for m in mails for a in m.assignments}
    count: dict[int, int] = {}
    for m in mails:
        for cid in set(m.recipients):
            count[cid] = count.get(cid, 0) + 1
    groups = (
        ([c for c in count if record.pilots.get(c)],
         "already got an evemail for this capture and will get another one"),
        ([c for c in count if record.pilots.get(c) is False],
         "may already have an evemail for this capture (its result is unknown) and can "
         "get another one"),
        ([c for c, n in count.items() if n > 1 and c not in record.pilots],
         "will get more than one evemail now, from different lists"))
    return "\n\n".join(
        f"WARNING: {len(ids)} pilot{'s' if len(ids) != 1 else ''} {what}: "
        f"{names_text(names.get(c) or str(c) for c in ids)}."
        for ids, what in groups if ids)


def mail_plain_text(mail: Mail, result: Result | None = None, sender: str = "",
                    stamp: str = "") -> str:
    """The mail as plain text (for the preview and Copy)."""
    head = ""
    if result is not None:
        head = mail_header(result, sender, stamp)[1] + "\n\n"
    return f"Subject: {mail.subject}\n\n{head}" + "\n".join(mail.lines)


@dataclass
class SendSummary:
    mails: int
    pilots: int
    cover_pct: int


def summarize(results: Sequence[Result], mails: Sequence[Mail]) -> SendSummary:
    pilots = {a.friendly.key for r in results for a in r.assignments}
    return SendSummary(len(mails), len(pilots), combined_cover(results))


def send_button_text(s: SendSummary) -> str:
    m = "evemail" if s.mails == 1 else "evemails"
    p = "pilot" if s.pilots == 1 else "pilots"
    return f"SEND {s.mails} {m} - {s.pilots} {p} - {s.cover_pct}% cover"


# ---------------------------------------------------------------------------
# Roster from a fleet pull
# ---------------------------------------------------------------------------


def roster_from_fleet(members: Iterable[Mapping], names: Mapping[int, str],
                      ship_names: Mapping[int, str],
                      fit_for_hull: Mapping[int, tuple[str, frozenset[str]]]
                      ) -> list[Friendly]:
    """Fleet members (ESI ``/fleets/{id}/members/`` dicts) -> ``Friendly``.

    ``fit_for_hull``: hull type id -> (fit name, kinds) from the doctrine. A
    member whose hull has no doctrine fit carries no kinds (it can still be
    added by hand). A member with no known name is skipped."""
    out, seen = [], set()
    for m in members or ():
        try:
            cid = int(m.get("character_id") or 0)
            ship_id = int(m.get("ship_type_id") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        name = names.get(cid)
        if not cid or not name or cid in seen:
            continue
        seen.add(cid)
        fit_name, kinds = fit_for_hull.get(ship_id, ("", frozenset()))
        out.append(Friendly(name, cid, ship_names.get(ship_id, ""), ship_id,
                            frozenset(kinds), fit_name))
    return _az(out)


@dataclass(frozen=True)
class FitCover:
    """What the doctrine behind a roster does and does not say about it."""
    doctrine_id: str = ""                       # "" = no doctrine
    doctrine: str = ""                          # its name
    uncovered: tuple[tuple[str, int], ...] = ()  # flown hulls with no fit, most first
    unflown_kinds: frozenset[str] = frozenset()  # kinds only on fits nobody flies
    reason: str = ""                            # why this doctrine: "from the Fleet tab"
    warning: str = ""                           # it does not fit the ships flown
    choices: tuple[tuple[str, str], ...] = ()   # (id, name) of doctrines that do
    member_ids: frozenset[int] = frozenset()    # everyone in the fleet pull, named or not
    nameless: int = 0                           # how many of them EVE gave no name for


# -- which doctrine the fleet flies ------------------------------------------
# ``crew`` = {hull type id: pilots on it}; ``hulls`` = the hulls a doctrine has
# a fit for.
#: Capsules, shuttles, corvettes: no pilot in one says anything about the doctrine.
NO_DOCTRINE_GROUPS = frozenset({29, 31, 237})
CHOICES_SHOWN = 3


def covered_pilots(crew: Mapping[int, int], hulls: Iterable[int]) -> int:
    hulls = set(hulls)
    return sum(n for hull, n in crew.items() if hull in hulls)


def _most_flown(crew: Mapping[int, int]) -> list[int]:
    best = max(crew.values(), default=0)
    return sorted(h for h, n in crew.items() if n == best)


def fits_fleet(crew: Mapping[int, int], hulls: Iterable[int]) -> bool:
    """The doctrine has a fit for the ship flown most (for all of them in a
    tie), or for more than half of the pilots."""
    hulls = set(hulls)
    return (hulls.issuperset(_most_flown(crew))
            or 2 * covered_pilots(crew, hulls) > sum(crew.values()))


def prefer_motd(crew: Mapping[int, int], fleet_tab: Iterable[int],
                motd: Iterable[int]) -> bool:
    """The MOTD's doctrine replaces the Fleet tab's only when it fits the fleet
    and has fits for at least TWICE as many pilots. Support ships both doctrines
    share therefore never keep the wrong one."""
    ours, theirs = covered_pilots(crew, fleet_tab), covered_pilots(crew, motd)
    return fits_fleet(crew, motd) and theirs > ours and theirs >= 2 * ours


def fitting_doctrines(crew: Mapping[int, int], hulls: Iterable[int],
                      doctrines: Iterable[tuple[str, str, Iterable[int]]]
                      ) -> tuple[tuple[str, str], ...]:
    """``((id, name), ...)``: the doctrines that fit the fleet and cover more
    pilots than ``hulls`` does, best first, at most ``CHOICES_SHOWN``."""
    now = covered_pilots(crew, hulls)
    better = []
    for did, name, theirs in doctrines:
        n = covered_pilots(crew, theirs)
        if n > now and fits_fleet(crew, theirs):
            better.append((-n, name.casefold(), did, name))
    return tuple((did, name) for _n, _k, did, name in sorted(better)[:CHOICES_SHOWN])


def misfit_text(crew: Mapping[int, int], hulls: Iterable[int], doctrine: str | None,
                ship_names: Mapping[int, str], *, choices: bool) -> str:
    """The warning over a doctrine that does not fit. ``doctrine`` None = none."""
    hulls = set(hulls)
    hull = next(h for h in _most_flown(crew) if h not in hulls)
    ship = ship_names.get(hull) or "a ship FCTool has no name for"
    text = (f"The fleet flies mostly {ship}; " if 2 * crew[hull] > sum(crew.values())
            else f"The ship flown most is {ship} ({crew[hull]} of {sum(crew.values())}); ")
    text += "no doctrine is picked." if doctrine is None else f"'{doctrine}' has none."
    return text if choices else text + " No other doctrine fits better."


def uncovered_hulls(roster: Iterable[Friendly], fit_for_hull: Mapping
                    ) -> tuple[tuple[str, int], ...]:
    """``((ship, pilots), ...)`` flown without a known fit, most flown first.
    Pods are left out: no doctrine fits them."""
    count: dict[str, int] = {}
    for f in roster:
        if f.manual or not f.ship_type_id or f.ship_type_id in fit_for_hull \
                or f.ship.casefold().startswith("capsule"):
            continue
        ship = f.ship or "unknown ship"
        count[ship] = count.get(ship, 0) + 1
    return tuple(sorted(count.items(), key=lambda sn: (-sn[1], sn[0].casefold())))


HULLS_SHOWN = 3
_A_MODULE = {ANY_EWAR: "an EWAR module", ANY_TACKLE: "a point or scram",
             "ecm": "an ECM module", "neut": "an Energy Neutralizer"}


def carry_notes(kind: str, cover: FitCover, *, has_fleet: bool, nobody: bool
                ) -> list[str]:
    """Why a list has too few pilots. ``nobody`` = no pilot at all can serve it;
    the hull warning also shows when only part of the fleet has no fit. The
    window's own doctrine warning, when it shows, says it already."""
    if cover.warning:
        return []
    if not has_fleet:
        return ["Nobody in the fleet carries this module (per the doctrine fits). "
                "Pick another, or add pilots above."] if nobody else []
    if not cover.doctrine_id:
        return ["No doctrine is picked, so FCTool cannot tell who carries what. "
                "Pick a doctrine above."] if nobody else []
    name = cover.doctrine or "(no name)"
    if cover.uncovered:
        hulls = ", ".join(f"{s} ({n})" for s, n in cover.uncovered[:HULLS_SHOWN])
        more = len(cover.uncovered) - HULLS_SHOWN
        if more > 0:
            hulls += f", +{more} more"
        return [f"Doctrine '{name}' has no fit for: {hulls}. "
                "Pick another doctrine above."]
    if not nobody:
        return []
    module = _A_MODULE.get(kind) or f"a {kind_label(kind)}"
    if kind_matches(kind, cover.unflown_kinds):
        why = f"Nobody flies a ship that has {module} in '{name}'."
    else:
        why = f"No fit in '{name}' has {module}."
    return [why + " Pick another module, or type pilots into 'Also assign'."]


def without_pilots(targets: Iterable[Hostile], names: Iterable[str],
                   ids: Iterable[int] = ()) -> list[Hostile]:
    """``targets`` minus the pilots named (any case) or identified here: fleet
    members and the user's own characters are never targets."""
    names = {" ".join(str(n or "").split()).casefold() for n in names}
    ids = {int(i) for i in ids if i}
    return [t for t in targets if t.key not in names and t.char_id not in ids]


def manual_friendlies(names: Iterable[str], kind: str,
                      ids: Mapping[str, int] | None = None) -> list[Friendly]:
    """Pilots the FC typed in. ``ids``: casefolded name -> character id."""
    ids = {k.casefold(): v for k, v in (ids or {}).items()}
    out = []
    for n in names:
        n = " ".join(str(n or "").split())
        if not n:
            continue
        out.append(Friendly(n, int(ids.get(n.casefold(), 0) or 0),
                            kinds=frozenset({kind}), manual=True))
    return out


def parse_name_lines(text: str) -> tuple[str, ...]:
    """One name per line, trimmed of edge ``,;`` separators and whitespace in
    any order, single-spaced, ``#`` lines skipped, case-insensitively unique."""
    out, seen = [], set()
    for raw in (text or "").splitlines():
        # Collapse first (every whitespace run -> one plain space), then strip
        # separators AND spaces together, so "Name ," cannot keep a trailing
        # space that escapes the dedupe.
        n = " ".join(raw.split()).strip(",; ")
        if n and not n.startswith("#") and n.casefold() not in seen:
            seen.add(n.casefold())
            out.append(n)
    return tuple(out)
