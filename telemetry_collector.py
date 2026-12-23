"""Thread-safe local telemetry rollup collector for FCToolPilot.

Aggregates live ``GamelogMonitor`` combat/EWAR/cyno/decloak events and scout
intel submissions into bounded wire-protocol-v1 ``IngestPayload`` dicts.
Pure stdlib + ``hub_protocol`` + ``ewar_parse``; zero Tk, zero network.
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

import hub_protocol as hp
from ewar_parse import parse_peer_fields

_MAX_UNCOMPRESSED_BYTES = hp.MAX_INGEST_BYTES - 1024
_MAX_EWAR_AMOUNT = 10_000_000
_MAX_EWAR_COUNT = 1_000
MAX_COMBAT_AGE_S = hp.MAX_COMBAT_AGE_S
MAX_EVENTS_AGE_S = hp.MAX_EVENTS_AGE_S


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(value: Any, limit: int) -> str:
    return hp.sanitize_text(value, limit, allow_newline=False)


def _clamp_int(value: Any, hi: int, lo: int = 0) -> int:
    try:
        n = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return lo
    if n < lo:
        return lo
    if n > hi:
        return hi
    return n


def _json_len(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))


class TelemetryCollector:
    """Accumulates live pilot telemetry between BeaconClient flushes.

    Defaults to ``active=False`` (P3): nothing is buffered until explicitly
    activated when linked to a Hub room with a valid tracked pilot and enabled
    beacon.
    """

    def __init__(
        self,
        *,
        active: bool = False,
        pilot_filter: str = "",
        send_combat: bool = True,
        send_ewar: bool = True,
        send_events: bool = True,
        max_episodes: int = 10,
    ) -> None:
        self._lock = threading.Lock()
        self._active = bool(active)
        self._pilot_filter = (pilot_filter or "").strip().casefold()
        self.send_combat = bool(send_combat)
        self.send_ewar = bool(send_ewar)
        self.send_events = bool(send_events)
        self.session_id: str = hp.generate_session_id()
        self._seq = 0
        self._combat_first_mono: float | None = None
        self._event_first_mono: float | None = None
        self._combat_out: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self._combat_in: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._ewar: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=hp.MAX_LIST_ITEMS)
        self._scout_intel: deque[dict[str, Any]] = deque(maxlen=20)
        self._scout_episodes: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_episodes)))

    # -- lifecycle / filtering ---------------------------------------------

    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def set_active(self, active: bool) -> None:
        """Enable or disable buffering. Clears all buffers when set False."""
        with self._lock:
            want = bool(active)
            if not want:
                self._clear_locked()
            self._active = want

    def set_pilot_filter(self, name: str) -> None:
        """Restrict telemetry observers to ``name`` (case-insensitive).

        Clears buffered data if the filter changes so data from one pilot is
        never attributed to another (P4).
        """
        norm = (name or "").strip().casefold()
        with self._lock:
            if norm != self._pilot_filter:
                self._pilot_filter = norm
                self._clear_locked()

    def clear(self) -> None:
        """Drop all buffered telemetry immediately."""
        with self._lock:
            self._clear_locked()

    def _clear_locked(self) -> None:
        self._combat_out.clear()
        self._combat_in.clear()
        self._combat_first_mono = None
        self._ewar.clear()
        self._events.clear()
        self._event_first_mono = None
        self._scout_intel.clear()
        self._scout_episodes.clear()

    def _note_combat_mono_locked(self, age_s: float | None = None) -> None:
        now_mono = time.monotonic()
        cand = now_mono if age_s is None else (now_mono - max(0.0, float(age_s)))
        if self._combat_first_mono is None or cand < self._combat_first_mono:
            self._combat_first_mono = cand

    def _note_event_mono_locked(self, age_s: float | None = None) -> None:
        now_mono = time.monotonic()
        cand = now_mono if age_s is None else (now_mono - max(0.0, float(age_s)))
        if self._event_first_mono is None or cand < self._event_first_mono:
            self._event_first_mono = cand

    def _drop_stale_combat_locked(self, now_mono: float | None = None) -> bool:
        if self._combat_first_mono is None:
            return False
        cur = time.monotonic() if now_mono is None else float(now_mono)
        if (cur - self._combat_first_mono) > MAX_COMBAT_AGE_S:
            self._combat_out.clear()
            self._combat_in.clear()
            self._combat_first_mono = None
            return True
        return False

    def _drop_stale_events_locked(self, now_mono: float | None = None) -> bool:
        if self._event_first_mono is None:
            return False
        cur = time.monotonic() if now_mono is None else float(now_mono)
        if (cur - self._event_first_mono) > MAX_EVENTS_AGE_S:
            self._events.clear()
            self._event_first_mono = None
            return True
        return False

    def _get_or_create_combat_out_locked(
        self,
        target: str,
        ship: str,
        corp: str,
        weapon: str,
        ammo: str,
    ) -> dict[str, Any] | None:
        """Return matching outgoing combat row, merging hit & miss rows (P13).

        A miss (empty ``corp`` and ``ammo``) merges into an existing hit row
        for the same ``(target, ship, weapon)``. Conversely, a hit arriving
        after a miss-only row upgrades that row in place with ``corp``/``ammo``
        and re-keys it under the hit key so both produce a single row.
        """
        t_cf = target.casefold()
        s_cf = ship.casefold()
        c_cf = corp.casefold()
        w_cf = weapon.casefold()
        a_cf = ammo.casefold()
        exact_key = (t_cf, s_cf, c_cf, w_cf, a_cf)
        row = self._combat_out.get(exact_key)
        if row is not None:
            return row

        if not c_cf and not a_cf:
            for k, existing in self._combat_out.items():
                if k[0] == t_cf and k[1] == s_cf and k[3] == w_cf:
                    return existing
        else:
            miss_key = (t_cf, s_cf, "", w_cf, "")
            miss_row = self._combat_out.pop(miss_key, None)
            if miss_row is not None:
                if not miss_row["corp"]:
                    miss_row["corp"] = corp
                if not miss_row["ammo"]:
                    miss_row["ammo"] = ammo
                self._combat_out[exact_key] = miss_row
                return miss_row

        if len(self._combat_out) >= hp.MAX_LIST_ITEMS:
            return None
        row = {
            "target": target,
            "ship": ship,
            "corp": corp,
            "weapon": weapon,
            "ammo": ammo,
            "dmg": 0,
            "shots": 0,
            "misses": 0,
            "q": {k: 0 for k in hp.QUALITY_KEYS},
        }
        self._combat_out[exact_key] = row
        return row

    def _pilot_allowed_locked(self, ev: Any) -> bool:
        if not self._pilot_filter:
            return True
        char_name = str(getattr(ev, "character_name", "") or "").strip().casefold()
        return char_name == self._pilot_filter

    # -- privacy config -----------------------------------------------------

    def set_privacy(
        self,
        *,
        send_combat: bool | None = None,
        send_ewar: bool | None = None,
        send_events: bool | None = None,
    ) -> None:
        with self._lock:
            if send_combat is not None:
                self.send_combat = bool(send_combat)
                if not self.send_combat:
                    self._combat_out.clear()
                    self._combat_in.clear()
                    self._combat_first_mono = None
            if send_ewar is not None:
                self.send_ewar = bool(send_ewar)
                if not self.send_ewar:
                    self._ewar.clear()
            if send_events is not None:
                self.send_events = bool(send_events)
                if not self.send_events:
                    self._events.clear()
                    self._event_first_mono = None

    # -- combat observers ---------------------------------------------------

    def observe_damage_out(self, ev: Any) -> None:
        """Record a ``CombatOutEvent``."""
        if ev is None:
            return
        with self._lock:
            if not self._active or not self.send_combat or not self._pilot_allowed_locked(ev):
                return
            target = _clip(getattr(ev, "target", ""), hp.MAX_NAME_LEN)
            if not target:
                return
            ship = _clip(getattr(ev, "ship", ""), hp.MAX_NAME_LEN)
            corp = _clip(getattr(ev, "corp", ""), 32)
            weapon = _clip(getattr(ev, "weapon", ""), hp.MAX_NAME_LEN)
            ammo = _clip(getattr(ev, "ammo", ""), hp.MAX_NAME_LEN)
            amount = _clamp_int(getattr(ev, "amount", 0), hp.MAX_COMBAT_DMG)
            quality = str(getattr(ev, "quality", "") or "").strip().lower()

            row = self._get_or_create_combat_out_locked(target, ship, corp, weapon, ammo)
            if row is None:
                return
            self._note_combat_mono_locked()
            row["dmg"] = min(hp.MAX_COMBAT_DMG, row["dmg"] + amount)
            row["shots"] = min(hp.MAX_COMBAT_SHOTS, row["shots"] + 1)
            if quality in row["q"]:
                row["q"][quality] = min(hp.MAX_COMBAT_SHOTS, row["q"][quality] + 1)

    def observe_damage_in(self, ev: Any) -> None:
        """Record an incoming ``DamageEvent`` (NPC damage ignored)."""
        if ev is None:
            return
        source = str(getattr(ev, "source", "unknown") or "unknown").lower()
        if source == "npc":
            return
        if source not in ("player", "unknown"):
            source = "unknown"
        attacker_raw = str(getattr(ev, "attacker", "") or "")
        name, _corp, ship = parse_peer_fields(attacker_raw)
        name = _clip(name, hp.MAX_NAME_LEN)
        ship = _clip(ship, hp.MAX_NAME_LEN)
        amount = _clamp_int(getattr(ev, "amount", 0), hp.MAX_COMBAT_DMG)

        with self._lock:
            if not self._active or not self.send_combat or not self._pilot_allowed_locked(ev):
                return
            key = (name.casefold(), ship.casefold(), source)
            row = self._combat_in.get(key)
            if row is None:
                if len(self._combat_in) >= hp.MAX_LIST_ITEMS:
                    return
                row = {
                    "attacker": name,
                    "ship": ship,
                    "source": source,
                    "dmg": 0,
                    "shots": 0,
                    "misses": 0,
                }
                self._combat_in[key] = row
            self._note_combat_mono_locked()
            row["dmg"] = min(hp.MAX_COMBAT_DMG, row["dmg"] + amount)
            row["shots"] = min(hp.MAX_COMBAT_SHOTS, row["shots"] + 1)

    def observe_miss(self, ev: Any) -> None:
        """Record a ``CombatMissEvent`` (outgoing or player/unknown incoming)."""
        if ev is None:
            return
        direction = str(getattr(ev, "direction", "") or "").lower()
        peer = _clip(getattr(ev, "peer", ""), hp.MAX_NAME_LEN)
        ship = _clip(getattr(ev, "ship", ""), hp.MAX_NAME_LEN)
        weapon = _clip(getattr(ev, "weapon", ""), hp.MAX_NAME_LEN)

        with self._lock:
            if not self._active or not self.send_combat or not self._pilot_allowed_locked(ev):
                return
            if direction == "out":
                if not peer:
                    return
                row = self._get_or_create_combat_out_locked(peer, ship, "", weapon, "")
                if row is None:
                    return
                self._note_combat_mono_locked()
                row["shots"] = min(hp.MAX_COMBAT_SHOTS, row["shots"] + 1)
                row["misses"] = min(hp.MAX_COMBAT_MISSES, row["misses"] + 1)
            elif direction == "in":
                source = str(getattr(ev, "source", "unknown") or "unknown").lower()
                if source == "npc":
                    return
                if source not in ("player", "unknown"):
                    source = "unknown"
                key = (peer.casefold(), ship.casefold(), source)
                row = self._combat_in.get(key)
                if row is None:
                    if len(self._combat_in) >= hp.MAX_LIST_ITEMS:
                        return
                    row = {
                        "attacker": peer,
                        "ship": ship,
                        "source": source,
                        "dmg": 0,
                        "shots": 0,
                        "misses": 0,
                    }
                    self._combat_in[key] = row
                self._note_combat_mono_locked()
                row["shots"] = min(hp.MAX_COMBAT_SHOTS, row["shots"] + 1)
                row["misses"] = min(hp.MAX_COMBAT_MISSES, row["misses"] + 1)

    # -- EWAR observers -----------------------------------------------------

    def observe_ewar_in(self, ev: Any) -> None:
        """Record an incoming ``EwarEvent`` (NPC EWAR ignored)."""
        if ev is None:
            return
        hit = getattr(ev, "hit", None)
        if hit is None:
            return
        if str(getattr(hit, "source", "player") or "player").lower() == "npc":
            return
        effect = str(getattr(hit, "effect", "") or "").lower()
        if effect not in hp.EWAR_EFFECTS:
            return
        module = _clip(getattr(hit, "module", ""), hp.MAX_NAME_LEN)
        amount = _clamp_int(getattr(hit, "amount", 0), _MAX_EWAR_AMOUNT)
        peer = _clip(getattr(hit, "attacker", "") or "Hostile", hp.MAX_NAME_LEN)
        with self._lock:
            if not self._active or not self.send_ewar or not self._pilot_allowed_locked(ev):
                return
            key = ("in", effect, peer.casefold(), "", module.casefold())
            row = self._ewar.get(key)
            if row is None:
                if len(self._ewar) >= hp.MAX_LIST_ITEMS:
                    return
                row = {
                    "dir": "in",
                    "effect": effect,
                    "peer": peer,
                    "ship": "",
                    "module": module,
                    "amount": 0,
                    "count": 0,
                }
                self._ewar[key] = row
            row["amount"] = min(_MAX_EWAR_AMOUNT, row["amount"] + amount)
            row["count"] = min(_MAX_EWAR_COUNT, row["count"] + 1)

    def observe_ewar_out(self, ev: Any) -> None:
        """Record an outgoing ``EwarOutgoingEvent``."""
        if ev is None:
            return
        hit = getattr(ev, "hit", None)
        if hit is None:
            return
        effect = str(getattr(hit, "effect", "") or "").lower()
        if effect not in hp.EWAR_EFFECTS:
            return
        peer = _clip(getattr(hit, "target", "") or "Target", hp.MAX_NAME_LEN)
        ship = _clip(getattr(hit, "ship", ""), hp.MAX_NAME_LEN)
        module = _clip(getattr(hit, "module", ""), hp.MAX_NAME_LEN)
        amount = _clamp_int(getattr(hit, "amount", 0), _MAX_EWAR_AMOUNT)
        with self._lock:
            if not self._active or not self.send_ewar or not self._pilot_allowed_locked(ev):
                return
            key = ("out", effect, peer.casefold(), ship.casefold(), module.casefold())
            row = self._ewar.get(key)
            if row is None:
                if len(self._ewar) >= hp.MAX_LIST_ITEMS:
                    return
                row = {
                    "dir": "out",
                    "effect": effect,
                    "peer": peer,
                    "ship": ship,
                    "module": module,
                    "amount": 0,
                    "count": 0,
                }
                self._ewar[key] = row
            row["amount"] = min(_MAX_EWAR_AMOUNT, row["amount"] + amount)
            row["count"] = min(_MAX_EWAR_COUNT, row["count"] + 1)

    # -- discrete events ----------------------------------------------------

    def observe_cyno_active(self, ev: Any, system: str = "") -> None:
        if ev is None:
            return
        gen = _clip(getattr(ev, "generator_name", ""), hp.MAX_NAME_LEN)
        if not gen:
            return
        with self._lock:
            if not self._active or not self.send_events or not self._pilot_allowed_locked(ev):
                return
            self._note_event_mono_locked()
            self._events.append({
                "kind": "cyno_active",
                "generator": gen,
                "cause": "",
                "system": _clip(system, hp.MAX_NAME_LEN),
                "detail": "",
            })

    def observe_decloak(self, ev: Any, system: str = "") -> None:
        if ev is None:
            return
        cause = _clip(getattr(ev, "cause", ""), hp.MAX_TEXT_LEN)
        with self._lock:
            if not self._active or not self.send_events or not self._pilot_allowed_locked(ev):
                return
            self._note_event_mono_locked()
            self._events.append({
                "kind": "decloak",
                "generator": "",
                "cause": cause,
                "system": _clip(system, hp.MAX_NAME_LEN),
                "detail": "",
            })

    # -- scout intel / episodes --------------------------------------------

    def queue_scout_intel(
        self,
        system: str,
        summary: str,
        kind: str = "chat",
        rows: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Queue a scout intel item if active; return True if queued."""
        clean_summary = _clip(summary, hp.MAX_TEXT_LEN)
        clean_system = _clip(system, hp.MAX_NAME_LEN)
        if not clean_summary and not clean_system:
            return False
        clean_rows = hp.sanitize_intel_rows(rows)
        with self._lock:
            if not self._active:
                return False
            self._scout_intel.append({
                "kind": _clip(kind or "chat", 32),
                "system": clean_system,
                "summary": clean_summary,
                "rows": clean_rows,
            })
            return True

    def queue_scout_episode(self, episode_dict: dict[str, Any]) -> bool:
        """Queue a serialized ``ScoutEpisodePayload`` dict (FIFO) if active."""
        if not isinstance(episode_dict, dict):
            return False
        with self._lock:
            if not self._active:
                return False
            self._scout_episodes.append(dict(episode_dict))
            return True

    # -- transient failure requeue -----------------------------------------

    def requeue_payload(self, payload: dict[str, Any]) -> None:
        """Merge a transiently failed payload back into pending buffers (P9).

        Bounded to wire limits and skipped if the collector is now inactive
        (e.g., unlinked, disabled, or room closed while the POST was in flight).
        """
        if not isinstance(payload, dict):
            return
        with self._lock:
            if not self._active:
                return
            raw_combat_age = payload.get("combat_age_s")
            combat_age: float | None = None
            if isinstance(raw_combat_age, (int, float)) and not isinstance(raw_combat_age, bool):
                combat_age = max(0.0, float(raw_combat_age))
            combat_stale = combat_age is not None and combat_age > MAX_COMBAT_AGE_S

            raw_events_age = payload.get("events_age_s")
            events_age: float | None = None
            if isinstance(raw_events_age, (int, float)) and not isinstance(raw_events_age, bool):
                events_age = max(0.0, float(raw_events_age))
            events_stale = events_age is not None and events_age > MAX_EVENTS_AGE_S

            if self.send_combat and not combat_stale:
                requeued_combat = False
                for item in payload.get("combat_out") or ():
                    if not isinstance(item, dict):
                        continue
                    target = _clip(item.get("target", ""), hp.MAX_NAME_LEN)
                    if not target:
                        continue
                    ship = _clip(item.get("ship", ""), hp.MAX_NAME_LEN)
                    corp = _clip(item.get("corp", ""), 32)
                    weapon = _clip(item.get("weapon", ""), hp.MAX_NAME_LEN)
                    ammo = _clip(item.get("ammo", ""), hp.MAX_NAME_LEN)
                    row = self._get_or_create_combat_out_locked(target, ship, corp, weapon, ammo)
                    if row is None:
                        continue
                    requeued_combat = True
                    row["dmg"] = min(hp.MAX_COMBAT_DMG, row["dmg"] + _clamp_int(item.get("dmg", 0), hp.MAX_COMBAT_DMG))
                    row["shots"] = min(hp.MAX_COMBAT_SHOTS, row["shots"] + _clamp_int(item.get("shots", 0), hp.MAX_COMBAT_SHOTS))
                    row["misses"] = min(hp.MAX_COMBAT_MISSES, row["misses"] + _clamp_int(item.get("misses", 0), hp.MAX_COMBAT_MISSES))
                    q_in = item.get("q")
                    if isinstance(q_in, dict):
                        for k in hp.QUALITY_KEYS:
                            row["q"][k] = min(
                                hp.MAX_COMBAT_SHOTS,
                                row["q"][k] + _clamp_int(q_in.get(k, 0), hp.MAX_COMBAT_SHOTS),
                            )

                for item in payload.get("combat_in") or ():
                    if not isinstance(item, dict):
                        continue
                    attacker = _clip(item.get("attacker", ""), hp.MAX_NAME_LEN)
                    ship = _clip(item.get("ship", ""), hp.MAX_NAME_LEN)
                    source = str(item.get("source", "unknown") or "unknown").lower()
                    if source == "npc":
                        continue
                    if source not in ("player", "unknown"):
                        source = "unknown"
                    key = (attacker.casefold(), ship.casefold(), source)
                    row = self._combat_in.get(key)
                    if row is None:
                        if len(self._combat_in) >= hp.MAX_LIST_ITEMS:
                            continue
                        row = {
                            "attacker": attacker,
                            "ship": ship,
                            "source": source,
                            "dmg": 0,
                            "shots": 0,
                            "misses": 0,
                        }
                        self._combat_in[key] = row
                    requeued_combat = True
                    row["dmg"] = min(hp.MAX_COMBAT_DMG, row["dmg"] + _clamp_int(item.get("dmg", 0), hp.MAX_COMBAT_DMG))
                    row["shots"] = min(hp.MAX_COMBAT_SHOTS, row["shots"] + _clamp_int(item.get("shots", 0), hp.MAX_COMBAT_SHOTS))
                    row["misses"] = min(hp.MAX_COMBAT_MISSES, row["misses"] + _clamp_int(item.get("misses", 0), hp.MAX_COMBAT_MISSES))
                if requeued_combat:
                    self._note_combat_mono_locked(combat_age)

            if self.send_ewar:
                for item in payload.get("ewar") or ():
                    if not isinstance(item, dict):
                        continue
                    d = str(item.get("dir", "") or "").lower()
                    eff = str(item.get("effect", "") or "").lower()
                    if d not in ("in", "out") or eff not in hp.EWAR_EFFECTS:
                        continue
                    peer = _clip(item.get("peer", ""), hp.MAX_NAME_LEN)
                    ship = _clip(item.get("ship", ""), hp.MAX_NAME_LEN)
                    module = _clip(item.get("module", ""), hp.MAX_NAME_LEN)
                    key = (d, eff, peer.casefold(), ship.casefold(), module.casefold())
                    row = self._ewar.get(key)
                    if row is None:
                        if len(self._ewar) >= hp.MAX_LIST_ITEMS:
                            continue
                        row = {
                            "dir": d,
                            "effect": eff,
                            "peer": peer,
                            "ship": ship,
                            "module": module,
                            "amount": 0,
                            "count": 0,
                        }
                        self._ewar[key] = row
                    row["amount"] = min(_MAX_EWAR_AMOUNT, row["amount"] + _clamp_int(item.get("amount", 0), _MAX_EWAR_AMOUNT))
                    row["count"] = min(_MAX_EWAR_COUNT, row["count"] + _clamp_int(item.get("count", 0), _MAX_EWAR_COUNT))

            if self.send_events and not events_stale:
                old_events = [e for e in (payload.get("events") or ()) if isinstance(e, dict)]
                if old_events:
                    room = max(0, (self._events.maxlen or hp.MAX_LIST_ITEMS) - len(self._events))
                    for ev in reversed(old_events[-room:] if room else ()):
                        self._events.appendleft(dict(ev))
                    if room:
                        self._note_event_mono_locked(events_age)

            old_intel = [i for i in (payload.get("scout_intel") or ()) if isinstance(i, dict)]
            if old_intel:
                room = max(0, (self._scout_intel.maxlen or 20) - len(self._scout_intel))
                for item in reversed(old_intel[-room:] if room else ()):
                    self._scout_intel.appendleft(dict(item))

            ep = payload.get("scout_episode")
            if isinstance(ep, dict):
                maxlen = self._scout_episodes.maxlen or 10
                if len(self._scout_episodes) >= maxlen:
                    self._scout_episodes.pop()
                self._scout_episodes.appendleft(dict(ep))

    # -- payload drain ------------------------------------------------------

    def has_activity(self) -> bool:
        with self._lock:
            return bool(
                self._combat_out
                or self._combat_in
                or self._ewar
                or self._events
                or self._scout_intel
                or self._scout_episodes
            )

    def has_pending_episodes(self) -> bool:
        with self._lock:
            return bool(self._scout_episodes)

    def has_pending_intel_or_episodes(self) -> bool:
        with self._lock:
            return bool(self._scout_intel or self._scout_episodes)

    def pop_payload(
        self,
        code: str,
        pilot: str,
        client_ver: str = "",
        window_ms: int = 1500,
        *,
        force_heartbeat: bool = False,
        heartbeat_only: bool = False,
        allow_scout_intel: bool = True,
    ) -> dict[str, Any] | None:
        """Atomically drain queued telemetry into a bounded ``IngestPayload`` dict.

        Checks uncompressed UTF-8 JSON size against ``MAX_INGEST_BYTES - 1024``
        (P11) and splits excess items across subsequent packets instead of
        overflowing the Hub's 32 KB cap.
        """
        clean_pilot = _clip(pilot, hp.MAX_NAME_LEN)
        if not clean_pilot:
            return None
        with self._lock:
            if heartbeat_only:
                # Off-roster (S34/S16): discard ephemeral combat/EWAR/events while
                # keeping scout intel and episodes safely queued in memory.
                self._combat_out.clear()
                self._combat_in.clear()
                self._combat_first_mono = None
                self._ewar.clear()
                self._events.clear()
                self._event_first_mono = None
                if not force_heartbeat:
                    return None
                self._seq += 1
                return {
                    "v": hp.PROTO_VERSION,
                    "code": hp.normalize_member_code(code),
                    "session_id": self.session_id,
                    "seq": self._seq,
                    "sent_utc": _utc_iso(),
                    "pilot": clean_pilot,
                    "client_ver": _clip(client_ver, 32),
                    "window_ms": max(100, min(60_000, int(window_ms))),
                    "heartbeat": True,
                }

            now_mono = time.monotonic()
            self._drop_stale_combat_locked(now_mono)
            self._drop_stale_events_locked(now_mono)
            has_data = bool(
                self._combat_out
                or self._combat_in
                or self._ewar
                or self._events
                or (allow_scout_intel and (self._scout_intel or self._scout_episodes))
            )
            if not has_data and not force_heartbeat:
                return None

            captured_combat_mono = self._combat_first_mono
            captured_event_mono = self._event_first_mono
            self._seq += 1
            base: dict[str, Any] = {
                "v": hp.PROTO_VERSION,
                "code": hp.normalize_member_code(code),
                "session_id": self.session_id,
                "seq": self._seq,
                "sent_utc": _utc_iso(),
                "pilot": clean_pilot,
                "client_ver": _clip(client_ver, 32),
                "window_ms": max(100, min(60_000, int(window_ms))),
                "heartbeat": not has_data,
            }
            if not has_data:
                return base

            base["combat_out"] = []
            base["combat_in"] = []
            base["ewar"] = []
            base["events"] = []
            base["scout_intel"] = []

            # Helper to test adding an item while keeping uncompressed JSON bounded.
            added_any = False

            def _try_append(field: str, item: dict[str, Any]) -> bool:
                lst = base[field]
                lst.append(item)
                if _json_len(base) > _MAX_UNCOMPRESSED_BYTES:
                    lst.pop()
                    return False
                return True

            # Scout episodes are popped at most one per packet; if alone it exceeds
            # the budget, trim pilots/unnamed lists safely so it still fits.
            if allow_scout_intel and self._scout_episodes:
                ep = dict(self._scout_episodes[0])
                base["scout_episode"] = ep
                if _json_len(base) > _MAX_UNCOMPRESSED_BYTES:
                    pilots = list(ep.get("pilots") or ())
                    unnamed = list(ep.get("unnamed") or ())
                    while _json_len(base) > _MAX_UNCOMPRESSED_BYTES and (pilots or unnamed):
                        if unnamed:
                            unnamed.pop()
                            ep["unnamed"] = unnamed
                        elif pilots:
                            pilots.pop()
                            ep["pilots"] = pilots
                    if _json_len(base) > _MAX_UNCOMPRESSED_BYTES:
                        base.pop("scout_episode", None)
                        self._scout_episodes.popleft()
                if "scout_episode" in base:
                    self._scout_episodes.popleft()
                    added_any = True

            # Drain combat_out
            for key in list(self._combat_out.keys()):
                if len(base["combat_out"]) >= hp.MAX_LIST_ITEMS:
                    break
                row = self._combat_out[key]
                if not _try_append("combat_out", row):
                    break
                del self._combat_out[key]
                added_any = True

            # Drain combat_in
            for key in list(self._combat_in.keys()):
                if len(base["combat_in"]) >= hp.MAX_LIST_ITEMS:
                    break
                row = self._combat_in[key]
                if not _try_append("combat_in", row):
                    break
                del self._combat_in[key]
                added_any = True

            if base["combat_out"] or base["combat_in"]:
                base["combat_age_s"] = round(
                    max(0.0, now_mono - (captured_combat_mono if captured_combat_mono is not None else now_mono)),
                    3,
                )
            if not self._combat_out and not self._combat_in:
                self._combat_first_mono = None

            # Drain ewar
            for key in list(self._ewar.keys()):
                if len(base["ewar"]) >= hp.MAX_LIST_ITEMS:
                    break
                row = self._ewar[key]
                if not _try_append("ewar", row):
                    break
                del self._ewar[key]
                added_any = True

            # Drain events
            while self._events and len(base["events"]) < hp.MAX_LIST_ITEMS:
                ev = self._events[0]
                if not _try_append("events", ev):
                    break
                self._events.popleft()
                added_any = True

            if base["events"]:
                base["events_age_s"] = round(
                    max(0.0, now_mono - (captured_event_mono if captured_event_mono is not None else now_mono)),
                    3,
                )
            if not self._events:
                self._event_first_mono = None

            # Drain scout_intel
            while allow_scout_intel and self._scout_intel and len(base["scout_intel"]) < 20:
                item = self._scout_intel[0]
                if not _try_append("scout_intel", item):
                    break
                self._scout_intel.popleft()
                added_any = True

            if not added_any:
                if force_heartbeat:
                    base["heartbeat"] = True
                    return base
                return None
            return base
