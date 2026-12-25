"""Pure helpers for Step 2 (Part 5: Fast Calls).

Tk-free, no network, stdlib + local ``hub_protocol`` / ``hotkey_service`` only.
All config values live under ``config["hub"]`` (never top-level keys in
``DEFAULT_CONFIG``).
"""
from __future__ import annotations

import math
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import hotkey_service
import hub_protocol

DEFAULT_QUICK_TEXTS: tuple[str, ...] = ()
LEGACY_DEFAULT_QUICK_TEXTS: tuple[str, ...] = (
    "Cap up",
    "Siege green",
    "Siege red",
    "Align out",
    "Jump on contact",
)
DEFAULT_SAVED_CALLS: tuple[dict[str, Any], ...] = ()
MAX_SAVED_CALLS = 8
MAX_SAVED_CALL_LABEL_LEN = 40
MAX_QUICK_TEXTS = 12
MAX_PENDING_CALLS = 5
FC_MESSAGE_RATE_LIMIT_S = float(hub_protocol.FC_MESSAGE_RATE_LIMIT_S)


@dataclass(frozen=True)
class PendingCall:
    """One queued message waiting on cooldown or HTTP 429 retry."""

    text: str
    groups: tuple[str, ...]
    hulls: tuple[str, ...]
    room_id: str = ""
    desc: str = ""
    client_msg_id: str = ""
    targets: tuple[tuple[str, str], ...] = ()

_GROUP_REACH_NOUNS: dict[str, str] = {
    "everyone": "pilots",
    "dreads": "dreads",
    "carriers_supers": "carriers & supers",
    "titans": "titans",
    "fax": "FAX",
    "blops": "Black Ops",
    "logi": "logi",
    "links": "links",
    "dictors_hics": "dictors & HICs",
    "webs": "webs",
    "cyno": "cyno ships",
}

_GROUP_PREFIX_ALIASES: dict[str, tuple[str, ...]] = {
    "everyone": ("everyone", "all", "fleet"),
    "dreads": ("dread", "dreads", "dreadnought", "dreadnoughts"),
    "carriers_supers": ("carrier", "carriers", "super", "supers", "carriers_supers", "carriers & supers"),
    "titans": ("titan", "titans"),
    "fax": ("fax",),
    "blops": ("blops", "blackops", "black ops"),
    "logi": ("logi", "logistics"),
    "links": ("link", "links"),
    "dictors_hics": ("dictor", "dictors", "hic", "hics", "interdictor", "interdictors", "dictors_hics", "dictors & hics"),
    "webs": ("web", "webs"),
    "cyno": ("cyno", "cynos", "cyno ships"),
}

_VALID_GROUPS: frozenset[str] = frozenset(hub_protocol.SHIP_MESSAGE_GROUPS)


def _safe_nonneg_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        if isinstance(value, float) and not math.isfinite(value):
            return 0
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return n if n > 0 else 0


def _extract_reach_pair(entry: Any) -> tuple[int, int] | None:
    if isinstance(entry, Mapping):
        total = entry.get("total", entry.get("fleet", entry.get("count", 0)))
        linked = entry.get(
            "with_pilot",
            entry.get(
                "linked",
                entry.get("with_beacon", entry.get("beacons", entry.get("reachable", 0))),
            ),
        )
        return (_safe_nonneg_int(linked), _safe_nonneg_int(total))
    if isinstance(entry, (list, tuple)) and len(entry) >= 2:
        return (_safe_nonneg_int(entry[0]), _safe_nonneg_int(entry[1]))
    return None


def sanitize_calls_hotkey(raw: Any) -> str:
    """Validate a global hotkey string; return ``""`` if empty or invalid."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        hotkey_service.parse_hotkey(text)
    except ValueError:
        return ""
    return text


def sanitize_quick_texts(raw: Any) -> list[str]:
    """Return bounded, deduplicated, sanitized quick texts (never falls back to defaults)."""
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        clean = hub_protocol.sanitize_fc_message_text(item)
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
        if len(out) >= MAX_QUICK_TEXTS:
            break
    return out


def migrate_legacy_quick_texts(hub_cfg: dict[str, Any]) -> bool:
    """One-time migration: clear ``quick_texts`` if it matches the old 5 defaults exactly.

    Sets ``quick_texts_defaults_cleared = True`` once so an FC who later types
    the same five messages keeps them. Returns True if *hub_cfg* was modified.
    """
    if not isinstance(hub_cfg, dict):
        return False
    if hub_cfg.get("quick_texts_defaults_cleared"):
        return False
    raw_qt = hub_cfg.get("quick_texts")
    if (
        isinstance(raw_qt, (list, tuple))
        and [str(x) for x in raw_qt] == list(LEGACY_DEFAULT_QUICK_TEXTS)
    ):
        hub_cfg["quick_texts"] = []
    hub_cfg["quick_texts_defaults_cleared"] = True
    return True


def is_quick_text_saved(text: str, quick_texts: Iterable[str]) -> bool:
    """Return True if sanitized *text* is already in *quick_texts*."""
    clean = hub_protocol.sanitize_fc_message_text(text)
    if not clean:
        return False
    return any(hub_protocol.sanitize_fc_message_text(t) == clean for t in (quick_texts or ()))


def is_saved_call_saved(
    text: str,
    groups: Iterable[str],
    hulls: Iterable[str],
    saved_calls: Iterable[Mapping[str, Any]],
    *,
    targets: Iterable[Any] | None = None,
) -> bool:
    """Return True if the exact (text, targets) message is already in *saved_calls*."""
    import message_targets as mt

    clean_text = hub_protocol.sanitize_fc_message_text(text)
    if not clean_text:
        return False
    if targets is not None:
        want_t = mt.canonical_targets_tuple(targets)
    else:
        want_t = mt.canonical_targets_tuple(mt.migrate_legacy_targets(groups, hulls))
    for entry in (saved_calls or ()):
        if not isinstance(entry, Mapping):
            continue
        et = hub_protocol.sanitize_fc_message_text(entry.get("text"))
        if et != clean_text:
            continue
        raw_t = entry.get("targets")
        if isinstance(raw_t, (list, tuple)) and raw_t:
            ent_t = mt.canonical_targets_tuple(raw_t)
        else:
            ent_t = mt.canonical_targets_tuple(
                mt.migrate_legacy_targets(entry.get("groups") or (), entry.get("hulls") or ())
            )
        if ent_t == want_t:
            return True
    return False


def is_call_saved(
    text: str,
    groups: Iterable[str],
    hulls: Iterable[str],
    quick_texts: Iterable[str],
    saved_calls: Iterable[Mapping[str, Any]],
    *,
    targets: Iterable[Any] | None = None,
) -> bool:
    """Return True when a sent message is already saved (with ships or text-only)."""
    has_targets = bool(targets) if targets is not None else (
        any(str(g or "").strip() for g in (groups or ()))
        or any(str(h or "").strip() for h in (hulls or ()))
    )
    if has_targets:
        return is_saved_call_saved(text, groups, hulls, saved_calls, targets=targets)
    return is_quick_text_saved(text, quick_texts)


def format_target_summary(
    groups: Iterable[str],
    hulls: Iterable[str],
) -> str:
    """Human summary of selected target groups and hulls."""
    labels: list[str] = []
    seen: set[str] = set()
    for g in groups or ():
        key = str(g or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        labels.append(hub_protocol.SHIP_MESSAGE_GROUP_LABELS.get(key, key))
    for h in hulls or ():
        name = str(h or "").strip()
        if not name:
            continue
        low = f"hull:{name.casefold()}"
        if low in seen:
            continue
        seen.add(low)
        labels.append(name)
    return ", ".join(labels)


def sanitize_saved_calls(raw: Any) -> list[dict[str, Any]]:
    """Sanitize and bound saved messages stored inside ``config["hub"]``.

    Migrates legacy ``groups``/``hulls`` entries to canonical ``targets`` dicts
    (preserving FC choice rather than freezing a ship list).
    """
    import message_targets as mt

    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if len(out) >= MAX_SAVED_CALLS:
            break
        if not isinstance(item, Mapping):
            continue
        text = hub_protocol.sanitize_fc_message_text(item.get("text"))
        if not text:
            continue
        raw_targets = item.get("targets")
        if isinstance(raw_targets, (list, tuple)) and raw_targets:
            targets_dicts = mt.targets_to_dicts(raw_targets)
            groups: list[str] = []
            hulls: list[str] = []
        else:
            groups = []
            seen_g: set[str] = set()
            raw_groups = item.get("groups")
            if isinstance(raw_groups, (list, tuple)):
                for g in raw_groups:
                    gk = str(g or "").strip().lower()
                    if gk in _VALID_GROUPS and gk not in seen_g:
                        seen_g.add(gk)
                        groups.append(gk)
            hulls = []
            seen_h: set[str] = set()
            raw_hulls = item.get("hulls")
            if isinstance(raw_hulls, (list, tuple)):
                for h in raw_hulls:
                    hc = hub_protocol.sanitize_text(h, hub_protocol.MAX_NAME_LEN)
                    if not hc:
                        continue
                    hk = hc.casefold()
                    if hk in seen_h:
                        continue
                    seen_h.add(hk)
                    hulls.append(hc)
                    if len(hulls) >= hub_protocol.MAX_LIST_ITEMS:
                        break
            targets_dicts = mt.migrate_legacy_targets(groups, hulls)
        if not targets_dicts:
            continue
        raw_label = hub_protocol.sanitize_text(
            item.get("label"), MAX_SAVED_CALL_LABEL_LEN
        )
        if not raw_label:
            summary = mt.format_targets_summary(targets_dicts)
            raw_label = hub_protocol.sanitize_text(
                f"{summary}: {text}", MAX_SAVED_CALL_LABEL_LEN
            )
        hotkey = sanitize_calls_hotkey(item.get("hotkey"))
        out.append({
            "label": raw_label,
            "text": text,
            "targets": targets_dicts,
            "groups": groups,
            "hulls": hulls,
            "hotkey": hotkey,
        })
    return out


def build_call_targets(
    message_reach: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(group_items, hull_items)`` for active fleet classes and hulls.

    Only entries with ``total > 0`` are included. Sorted biggest-first
    (``total`` descending, then ``label`` casefold ascending). ``"everyone"``
    is included in ``group_items`` whenever ``total > 0``.
    """
    if not isinstance(message_reach, Mapping):
        return ([], [])
    by_group = message_reach.get("by_group")
    by_hull = message_reach.get("by_hull")

    group_items: list[dict[str, Any]] = []
    if isinstance(by_group, Mapping):
        for gkey, entry in by_group.items():
            gk = str(gkey or "").strip().lower()
            if not gk:
                continue
            pair = _extract_reach_pair(entry)
            if pair is None or pair[1] <= 0:
                continue
            linked, total = pair
            label = hub_protocol.SHIP_MESSAGE_GROUP_LABELS.get(gk, str(gkey))
            group_items.append({
                "key": gk,
                "kind": "group",
                "label": label,
                "with_pilot": linked,
                "total": total,
            })

    hull_items: list[dict[str, Any]] = []
    if isinstance(by_hull, Mapping):
        for hkey, entry in by_hull.items():
            hn = str(hkey or "").strip()
            if not hn:
                continue
            pair = _extract_reach_pair(entry)
            if pair is None or pair[1] <= 0:
                continue
            linked, total = pair
            hull_items.append({
                "key": hn,
                "kind": "hull",
                "label": hn,
                "with_pilot": linked,
                "total": total,
            })

    group_items.sort(key=lambda it: (-it["total"], it["label"].casefold()))
    hull_items.sort(key=lambda it: (-it["total"], it["label"].casefold()))
    return (group_items, hull_items)


def canonicalize_hulls(
    hulls: Iterable[str],
    message_reach: Any,
) -> list[str]:
    """Map hull names case-insensitively to canonical fleet hull spelling."""
    by_hull = message_reach.get("by_hull") if isinstance(message_reach, Mapping) else None
    canon_map: dict[str, str] = {}
    if isinstance(by_hull, Mapping):
        for k in by_hull.keys():
            ks = str(k or "").strip()
            if ks:
                canon_map.setdefault(ks.casefold(), ks)
    out: list[str] = []
    seen: set[str] = set()
    for h in hulls or ():
        hs = str(h or "").strip()
        if not hs:
            continue
        hk = hs.casefold()
        if hk in seen:
            continue
        seen.add(hk)
        out.append(canon_map.get(hk, hs))
    return out


def resolve_group_token(raw_token: str) -> str | None:
    """Resolve a group key, display label, or alias to its canonical group key."""
    tok = str(raw_token or "").strip().casefold()
    if not tok:
        return None
    if tok in _VALID_GROUPS:
        return tok
    for gk, label in hub_protocol.SHIP_MESSAGE_GROUP_LABELS.items():
        if str(label or "").strip().casefold() == tok:
            return gk
    for gk, aliases in _GROUP_PREFIX_ALIASES.items():
        if any(str(a or "").strip().casefold() == tok for a in aliases):
            return gk
    return None


def _lookup_hull_entry(by_hull: Mapping[str, Any], hull_name: str) -> Any:
    if hull_name in by_hull:
        return by_hull[hull_name]
    want = hull_name.casefold()
    for k, v in by_hull.items():
        if str(k or "").strip().casefold() == want:
            return v
    return None


def compute_selected_reach(
    message_reach: Any,
    selected_groups: Iterable[str],
    selected_hulls: Iterable[str],
) -> tuple[int, int]:
    """Compute exact deduplicated ``(with_pilot, total)`` across targets.

    Uses set union over ``pilot_ids`` and ``total_ids`` when available so no
    pilot is ever counted twice (e.g., selecting Dreads + Revelation, or
    Everyone + Logi). Falls back safely for legacy dicts without ``*_ids``.
    """
    norm_groups: list[str] = []
    seen_g: set[str] = set()
    for g in selected_groups or ():
        gk = str(g or "").strip().lower()
        if gk and gk not in seen_g:
            seen_g.add(gk)
            norm_groups.append(gk)
    norm_hulls: list[str] = []
    seen_h: set[str] = set()
    for h in selected_hulls or ():
        hn = str(h or "").strip()
        hk = hn.casefold()
        if hn and hk not in seen_h:
            seen_h.add(hk)
            norm_hulls.append(hn)

    if not norm_groups and not norm_hulls:
        return (0, 0)
    if not isinstance(message_reach, Mapping):
        return (0, 0)

    by_group = message_reach.get("by_group")
    by_hull = message_reach.get("by_hull")
    by_group = by_group if isinstance(by_group, Mapping) else {}
    by_hull = by_hull if isinstance(by_hull, Mapping) else {}

    entries: list[Any] = []
    for gk in norm_groups:
        ent = by_group.get(gk)
        if ent is not None:
            entries.append(ent)
    for hn in norm_hulls:
        ent = _lookup_hull_entry(by_hull, hn)
        if ent is not None:
            entries.append(ent)

    if not entries:
        return (0, 0)

    union_total: set[str] | None = set()
    union_pilot: set[str] | None = set()
    for ent in entries:
        if not isinstance(ent, Mapping):
            union_total = None
            union_pilot = None
            break
        raw_t = ent.get("total_ids")
        raw_p = ent.get("pilot_ids")
        if (
            isinstance(raw_t, (list, tuple, set, frozenset))
            and isinstance(raw_p, (list, tuple, set, frozenset))
        ):
            assert union_total is not None and union_pilot is not None
            union_total.update(str(pid).casefold() for pid in raw_t)
            union_pilot.update(str(pid).casefold() for pid in raw_p)
            continue
        # Legacy dict key compatibility (hub_telemetry_panel.py fallback).
        raw_pilots = ent.get("pilots")
        raw_linked = ent.get("linked_pilots")
        if (
            isinstance(raw_pilots, (list, tuple, set, frozenset))
            and isinstance(raw_linked, (list, tuple, set, frozenset))
        ):
            assert union_total is not None and union_pilot is not None
            union_total.update(str(pid).casefold() for pid in raw_pilots)
            union_pilot.update(str(pid).casefold() for pid in raw_linked)
            continue
        union_total = None
        union_pilot = None
        break

    if union_total is not None and union_pilot is not None:
        return (len(union_pilot), len(union_total))

    # Fallback when ID lists are absent.
    if "everyone" in seen_g:
        pair = _extract_reach_pair(by_group.get("everyone")) or _extract_reach_pair(message_reach)
        return pair if pair is not None else (0, 0)
    if len(entries) == 1:
        pair = _extract_reach_pair(entries[0])
        return pair if pair is not None else (0, 0)
    linked_sum = 0
    total_sum = 0
    for ent in entries:
        pair = _extract_reach_pair(ent)
        if pair is not None:
            linked_sum += pair[0]
            total_sum += pair[1]
    ev_pair = _extract_reach_pair(by_group.get("everyone")) or _extract_reach_pair(message_reach)
    if ev_pair is not None and ev_pair[1] > 0:
        return (min(linked_sum, ev_pair[0]), min(total_sum, ev_pair[1]))
    return (linked_sum, total_sum)


def stabilize_order(
    prev_keys: Iterable[str],
    items: list[dict[str, Any]],
    *,
    hovered: bool,
    prev_items: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Keep target button order stable while the pointer hovers the strip.

    When ``hovered=True``, existing keys remain in their previous order with
    counts updated in place, disappeared keys stay in place at ``0/0`` so
    nothing shifts under the cursor, and brand-new keys are appended at the
    end. When ``hovered=False``, returns ``items`` as sorted.
    """
    if not hovered:
        return list(items)
    by_key = {str(it["key"]): it for it in items}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_k in prev_keys or ():
        k = str(raw_k)
        if k in seen:
            continue
        seen.add(k)
        if k in by_key:
            out.append(by_key[k])
        else:
            old = prev_items.get(k) if isinstance(prev_items, Mapping) else None
            kind = str(old.get("kind") or ("group" if k in _VALID_GROUPS else "hull")) if old else ("group" if k in _VALID_GROUPS else "hull")
            label = str(old.get("label") or hub_protocol.SHIP_MESSAGE_GROUP_LABELS.get(k, k)) if old else hub_protocol.SHIP_MESSAGE_GROUP_LABELS.get(k, k)
            out.append({
                "key": k,
                "kind": kind,
                "label": label,
                "with_pilot": 0,
                "total": 0,
            })
    for it in items:
        k = str(it["key"])
        if k not in seen:
            seen.add(k)
            out.append(it)
    return out


class CallSendQueue:
    """Pure 2.0 s cooldown + bounded 429 retry-hold FIFO queue (up to 5 calls)."""

    def __init__(
        self,
        cooldown_s: float = FC_MESSAGE_RATE_LIMIT_S,
        max_retries: int = 3,
        max_pending: int = MAX_PENDING_CALLS,
    ) -> None:
        self._cooldown_s = max(0.0, float(cooldown_s))
        self._max_retries = max(0, int(max_retries))
        self._max_pending = max(1, int(max_pending))
        self._last_sent_at: float | None = None
        self._hold_until: float = 0.0
        self._pending: deque[PendingCall] = deque()
        self._retry_count: int = 0
        self._last_dropped_count: int = 0
        self._last_dropped_calls: tuple[PendingCall, ...] = ()

    @property
    def retry_count(self) -> int:
        return self._retry_count

    @property
    def last_dropped_count(self) -> int:
        return self._last_dropped_count

    @property
    def last_dropped_calls(self) -> tuple[PendingCall, ...]:
        return self._last_dropped_calls

    def reset_retries(self) -> None:
        self._retry_count = 0

    def in_backoff(self, now: float) -> bool:
        return self._retry_count > 0 or float(now) < self._hold_until

    def ready_at(self, now: float) -> float:
        t_sent = (
            (self._last_sent_at + self._cooldown_s)
            if self._last_sent_at is not None
            else 0.0
        )
        return max(t_sent, self._hold_until)

    def can_send(self, now: float) -> bool:
        return float(now) >= self.ready_at(now)

    def record_sent(self, now: float) -> None:
        t = float(now)
        self._last_sent_at = t
        if self._hold_until <= t:
            self._hold_until = 0.0

    def record_rate_limited(
        self, now: float, retry_after_s: float | None = None
    ) -> float | None:
        """Record an HTTP 429 and hold retries.

        Returns the monotonic ready timestamp if retries remain, or ``None``
        once ``max_retries`` consecutive 429 responses have been hit (clearing
        pending calls so retries cannot spin indefinitely).
        """
        t = float(now)
        self._last_dropped_count = 0
        self._last_dropped_calls = ()
        if retry_after_s is None:
            wait = self._cooldown_s
        else:
            try:
                val = float(retry_after_s)
                wait = max(0.1, min(15.0, val)) if math.isfinite(val) else self._cooldown_s
            except (TypeError, ValueError):
                wait = self._cooldown_s
        self._hold_until = max(self._hold_until, t + wait)
        self._retry_count += 1
        if self._retry_count > self._max_retries:
            self._last_dropped_calls = tuple(self._pending)
            self._last_dropped_count = len(self._pending)
            self._pending.clear()
            return None
        return self._hold_until

    @staticmethod
    def _build_pending_call(
        text: str,
        groups: Iterable[str],
        hulls: Iterable[str],
        *,
        room_id: str = "",
        desc: str = "",
        client_msg_id: str = "",
        targets: Iterable[Any] | None = None,
    ) -> PendingCall | None:
        import message_targets as mt

        clean_text = hub_protocol.sanitize_fc_message_text(text)
        clean_groups = tuple(
            str(g or "").strip().lower() for g in (groups or ()) if str(g or "").strip()
        )
        clean_hulls = tuple(
            str(h or "").strip() for h in (hulls or ()) if str(h or "").strip()
        )
        if targets is not None:
            clean_targets = tuple(mt.normalize_targets(targets))
        else:
            clean_targets = tuple(
                mt.normalize_targets(mt.migrate_legacy_targets(clean_groups, clean_hulls))
            )
        if not clean_text or (not clean_targets and not clean_groups and not clean_hulls):
            return None
        clean_desc = str(desc or "").strip()
        if not clean_desc:
            summary = (
                mt.format_targets_summary(clean_targets)
                if clean_targets
                else format_target_summary(clean_groups, clean_hulls)
            )
            clean_desc = f'{summary} "{clean_text}"'
        return PendingCall(
            text=clean_text,
            groups=clean_groups,
            hulls=clean_hulls,
            room_id=str(room_id or ""),
            desc=clean_desc,
            client_msg_id=str(client_msg_id or ""),
            targets=clean_targets,
        )

    def enqueue(
        self,
        text: str,
        groups: Iterable[str],
        hulls: Iterable[str],
        now: float,
        *,
        room_id: str = "",
        desc: str = "",
        client_msg_id: str = "",
        targets: Iterable[Any] | None = None,
    ) -> bool:
        """Append a message to the FIFO queue. Returns ``False`` when invalid or full."""
        _ = now
        if len(self._pending) >= self._max_pending:
            return False
        item = self._build_pending_call(
            text, groups, hulls,
            room_id=room_id, desc=desc, client_msg_id=client_msg_id, targets=targets,
        )
        if item is None:
            return False
        self._pending.append(item)
        return True

    def requeue_front(
        self,
        text: str,
        groups: Iterable[str],
        hulls: Iterable[str],
        *,
        room_id: str = "",
        desc: str = "",
        client_msg_id: str = "",
        targets: Iterable[Any] | None = None,
    ) -> bool:
        """Re-insert a rate-limited message at the front of the FIFO queue."""
        item = self._build_pending_call(
            text, groups, hulls,
            room_id=room_id, desc=desc, client_msg_id=client_msg_id, targets=targets,
        )
        if item is None:
            return False
        if self._pending:
            head = self._pending[0]
            if (
                head.text == item.text
                and head.targets == item.targets
                and head.groups == item.groups
                and head.hulls == item.hulls
                and head.room_id == item.room_id
                and head.client_msg_id == item.client_msg_id
            ):
                return True
        if len(self._pending) >= self._max_pending:
            return False
        self._pending.appendleft(item)
        return True

    def pop_if_ready(self, now: float) -> PendingCall | None:
        if not self._pending or not self.can_send(now):
            return None
        return self._pending.popleft()

    def drop_other_rooms(self, room_id: str) -> int:
        """Drop every queued call whose ``room_id`` differs from *room_id*."""
        want = str(room_id or "")
        before = len(self._pending)
        if before == 0:
            return 0
        self._pending = deque(c for c in self._pending if c.room_id == want)
        return before - len(self._pending)

    def pending_count(self) -> int:
        return len(self._pending)

    def has_pending(self) -> bool:
        return bool(self._pending)

    def is_waiting(self, now: float) -> bool:
        return bool(self._pending) and not self.can_send(now)

    def remaining_ms(self, now: float) -> int:
        rem = self.ready_at(now) - float(now)
        if rem <= 0.0:
            return 0
        return int(math.ceil(rem * 1000.0))

    def clear(self) -> None:
        self._pending.clear()
        self._last_sent_at = None
        self._hold_until = 0.0
        self._retry_count = 0
        self._last_dropped_count = 0
        self._last_dropped_calls = ()


def parse_quick_call_input(raw_text: str, message_reach: Any) -> dict[str, Any]:
    """Parse ``"<target_prefix> <message>"`` against active fleet targets.

    Checks all active fleet hull names and class labels/aliases sorted
    longest-first for a case-insensitive full-name prefix followed by
    whitespace or end-of-string before falling back to first-word prefix match.

    Returns dict with keys: ``status``, ``groups``, ``hulls``, ``text``,
    ``matches``, ``label``. Status is one of ``"ok"``, ``"ambiguous"``,
    ``"no_match"``, ``"no_text"``, ``"empty"``.
    """
    raw = str(raw_text or "").strip()
    if not raw:
        return {
            "status": "empty",
            "groups": [],
            "hulls": [],
            "text": "",
            "matches": [],
            "label": "",
        }
    raw_cf = raw.casefold()

    group_items, hull_items = build_call_targets(message_reach)
    candidates: list[tuple[dict[str, Any], tuple[str, ...]]] = []
    for it in group_items:
        gk = it["key"]
        aliases = set(_GROUP_PREFIX_ALIASES.get(gk, ()))
        aliases.add(gk.casefold())
        aliases.add(it["label"].casefold())
        candidates.append((it, tuple(sorted(a.casefold() for a in aliases if a))))
    for it in hull_items:
        aliases_h = tuple(sorted({it["label"].casefold(), it["key"].casefold()}))
        candidates.append((it, aliases_h))

    # Step 1: Longest full multi-word target name prefix followed by whitespace or EOS.
    alias_pairs: list[tuple[str, dict[str, Any]]] = []
    for it, aliases in candidates:
        for a in aliases:
            if a:
                alias_pairs.append((a, it))
    alias_pairs.sort(key=lambda pair: len(pair[0]), reverse=True)

    best_len = 0
    full_matched: list[dict[str, Any]] = []
    full_seen: set[tuple[str, str]] = set()
    for alias, it in alias_pairs:
        alen = len(alias)
        if best_len and alen < best_len:
            break
        if raw_cf == alias or (raw_cf.startswith(alias) and raw[alen].isspace()):
            best_len = alen
            ident = (it["kind"], it["key"])
            if ident not in full_seen:
                full_seen.add(ident)
                full_matched.append(it)

    if full_matched:
        msg_text = hub_protocol.sanitize_fc_message_text(raw[best_len:])
        matched = full_matched
    else:
        # Step 2: Fall back to first-word exact or prefix match.
        parts = raw.split(None, 1)
        token = parts[0].strip().casefold()
        msg_text = hub_protocol.sanitize_fc_message_text(parts[1]) if len(parts) > 1 else ""
        exact_matches = [
            it for it, aliases in candidates
            if any(token == a for a in aliases)
        ]
        if exact_matches:
            matched = exact_matches
        else:
            matched = [
                it for it, aliases in candidates
                if any(a.startswith(token) for a in aliases)
            ]

    if not matched:
        return {
            "status": "no_match",
            "groups": [],
            "hulls": [],
            "text": msg_text,
            "matches": [],
            "label": "",
        }
    if len(matched) > 1:
        names = [it["label"] for it in matched]
        return {
            "status": "ambiguous",
            "groups": [],
            "hulls": [],
            "text": msg_text,
            "matches": names,
            "label": "",
        }
    winner = matched[0]
    groups = [winner["key"]] if winner["kind"] == "group" else []
    hulls = [winner["key"]] if winner["kind"] == "hull" else []
    if not msg_text:
        return {
            "status": "no_text",
            "groups": groups,
            "hulls": hulls,
            "text": "",
            "matches": [winner["label"]],
            "label": winner["label"],
        }
    return {
        "status": "ok",
        "groups": groups,
        "hulls": hulls,
        "text": msg_text,
        "matches": [winner["label"]],
        "label": winner["label"],
    }


def format_send_preview(
    groups: Iterable[str],
    hulls: Iterable[str],
    text: str,
    message_reach: Any,
) -> str:
    """Format the preview line next to ``[ SEND ]``."""
    summary = format_target_summary(groups, hulls)
    clean_text = hub_protocol.sanitize_fc_message_text(text)
    if not summary and not clean_text:
        return "Select target & message"
    if not summary:
        return f'Select target for: "{clean_text}"'
    linked, total = compute_selected_reach(message_reach, groups, hulls)
    if not clean_text:
        return f"To {summary} ({linked}/{total}): pick message"
    return f'To {summary} ({linked}/{total}): "{clean_text}"'


def extract_msg_status_pair(entry: Any) -> tuple[int, int] | None:
    """Extract ``(shown, total)`` from an ``fc_messages_status`` entry."""
    if not isinstance(entry, Mapping):
        return None
    shown = entry.get(
        "acked",
        entry.get("shown", entry.get("delivered", entry.get("acked_count", 0))),
    )
    total = entry.get(
        "targeted",
        entry.get("total", entry.get("recipient_count", entry.get("sent_to", entry.get("targets", 0)))),
    )
    return (_safe_nonneg_int(shown), _safe_nonneg_int(total))
