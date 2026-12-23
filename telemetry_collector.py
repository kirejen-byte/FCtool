"""Thread-safe local telemetry rollup collector for FCToolPilot.

Aggregates live ``GamelogMonitor`` combat/EWAR/cyno/decloak events and scout
intel submissions into bounded wire-protocol-v1 ``IngestPayload`` dicts.
Pure stdlib + ``hub_protocol``; zero Tk, zero network.
"""
from __future__ import annotations

import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any

import hub_protocol as hp


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _parse_peer_fallback(raw: str) -> tuple[str, str]:
    """Return ``(name, ship)`` from a raw attacker/target blob without importing
    heavy modules. Handles ``Name[TICKER](Ship)`` and bare names."""
    text = str(raw or "").strip()
    if not text:
        return "", ""
    if "[" in text and "(" in text and text.endswith(")"):
        name = text.split("[", 1)[0].strip()
        ship = text.rsplit("(", 1)[1][:-1].strip()
        return name, ship
    return text, ""


class TelemetryCollector:
    """Accumulates live pilot telemetry between BeaconClient flushes."""

    def __init__(
        self,
        *,
        send_combat: bool = True,
        send_ewar: bool = True,
        send_events: bool = True,
        max_episodes: int = 10,
    ) -> None:
        self._lock = threading.Lock()
        self.send_combat = bool(send_combat)
        self.send_ewar = bool(send_ewar)
        self.send_events = bool(send_events)
        self._seq = 0
        self._combat_out: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self._combat_in: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._ewar: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=hp.MAX_LIST_ITEMS)
        self._scout_intel: deque[dict[str, Any]] = deque(maxlen=20)
        self._scout_episodes: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_episodes)))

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
            if send_ewar is not None:
                self.send_ewar = bool(send_ewar)
                if not self.send_ewar:
                    self._ewar.clear()
            if send_events is not None:
                self.send_events = bool(send_events)
                if not self.send_events:
                    self._events.clear()

    # -- combat observers ---------------------------------------------------

    def observe_damage_out(self, ev: Any) -> None:
        """Record a ``CombatOutEvent``."""
        if ev is None:
            return
        with self._lock:
            if not self.send_combat:
                return
            target = _clip(getattr(ev, "target", ""), hp.MAX_NAME_LEN)
            if not target:
                return
            ship = _clip(getattr(ev, "ship", ""), hp.MAX_NAME_LEN)
            corp = _clip(getattr(ev, "corp", ""), 32)
            weapon = _clip(getattr(ev, "weapon", ""), hp.MAX_NAME_LEN)
            ammo = _clip(getattr(ev, "ammo", ""), hp.MAX_NAME_LEN)
            amount = max(0, int(getattr(ev, "amount", 0) or 0))
            quality = str(getattr(ev, "quality", "") or "").strip().lower()

            key = (target.casefold(), ship.casefold(), corp.casefold(),
                   weapon.casefold(), ammo.casefold())
            row = self._combat_out.get(key)
            if row is None:
                if len(self._combat_out) >= hp.MAX_LIST_ITEMS:
                    return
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
                self._combat_out[key] = row
            row["dmg"] += amount
            row["shots"] += 1
            if quality in row["q"]:
                row["q"][quality] += 1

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
        name, ship = _parse_peer_fallback(attacker_raw)
        name = _clip(name, hp.MAX_NAME_LEN)
        ship = _clip(ship, hp.MAX_NAME_LEN)
        amount = max(0, int(getattr(ev, "amount", 0) or 0))

        with self._lock:
            if not self.send_combat:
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
            row["dmg"] += amount
            row["shots"] += 1

    def observe_miss(self, ev: Any) -> None:
        """Record a ``CombatMissEvent`` (outgoing or player/unknown incoming)."""
        if ev is None:
            return
        direction = str(getattr(ev, "direction", "") or "").lower()
        peer = _clip(getattr(ev, "peer", ""), hp.MAX_NAME_LEN)
        ship = _clip(getattr(ev, "ship", ""), hp.MAX_NAME_LEN)
        weapon = _clip(getattr(ev, "weapon", ""), hp.MAX_NAME_LEN)

        with self._lock:
            if not self.send_combat:
                return
            if direction == "out":
                if not peer:
                    return
                key = (peer.casefold(), ship.casefold(), "", weapon.casefold(), "")
                row = self._combat_out.get(key)
                if row is None:
                    if len(self._combat_out) >= hp.MAX_LIST_ITEMS:
                        return
                    row = {
                        "target": peer,
                        "ship": ship,
                        "corp": "",
                        "weapon": weapon,
                        "ammo": "",
                        "dmg": 0,
                        "shots": 0,
                        "misses": 0,
                        "q": {k: 0 for k in hp.QUALITY_KEYS},
                    }
                    self._combat_out[key] = row
                row["shots"] += 1
                row["misses"] += 1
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
                row["shots"] += 1
                row["misses"] += 1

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
        amount = max(0, int(getattr(hit, "amount", 0) or 0))
        peer = _clip(getattr(hit, "attacker", "") or "Hostile", hp.MAX_NAME_LEN)
        with self._lock:
            if not self.send_ewar:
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
            row["amount"] += amount
            row["count"] += 1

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
        amount = max(0, int(getattr(hit, "amount", 0) or 0))
        with self._lock:
            if not self.send_ewar:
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
            row["amount"] += amount
            row["count"] += 1

    # -- discrete events ----------------------------------------------------

    def observe_cyno_active(self, ev: Any, system: str = "") -> None:
        if ev is None:
            return
        gen = _clip(getattr(ev, "generator_name", ""), hp.MAX_NAME_LEN)
        if not gen:
            return
        with self._lock:
            if not self.send_events:
                return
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
            if not self.send_events:
                return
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
    ) -> None:
        clean_summary = _clip(summary, hp.MAX_TEXT_LEN)
        clean_system = _clip(system, hp.MAX_NAME_LEN)
        if not clean_summary and not clean_system:
            return
        with self._lock:
            self._scout_intel.append({
                "kind": _clip(kind or "chat", 32),
                "system": clean_system,
                "summary": clean_summary,
                "rows": list(rows or ())[:hp.MAX_LIST_ITEMS],
            })

    def queue_scout_episode(self, episode_dict: dict[str, Any]) -> None:
        """Queue a serialized ``ScoutEpisodePayload`` dict (FIFO)."""
        if not isinstance(episode_dict, dict):
            return
        with self._lock:
            self._scout_episodes.append(dict(episode_dict))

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

    def pop_payload(
        self,
        code: str,
        pilot: str,
        client_ver: str = "",
        window_ms: int = 1500,
        *,
        force_heartbeat: bool = False,
    ) -> dict[str, Any] | None:
        """Atomically drain queued telemetry into an ``IngestPayload`` dict.

        Returns ``None`` when there is nothing to send and ``force_heartbeat``
        is False (silent while idle). At most one ``scout_episode`` is popped
        per packet to keep payloads well inside ``MAX_INGEST_BYTES``.
        """
        clean_pilot = _clip(pilot, hp.MAX_NAME_LEN)
        if not clean_pilot:
            return None
        with self._lock:
            active = bool(
                self._combat_out
                or self._combat_in
                or self._ewar
                or self._events
                or self._scout_intel
                or self._scout_episodes
            )
            if not active and not force_heartbeat:
                return None

            self._seq += 1
            seq = self._seq
            base: dict[str, Any] = {
                "v": hp.PROTO_VERSION,
                "code": hp.normalize_member_code(code),
                "seq": seq,
                "sent_utc": _utc_iso(),
                "pilot": clean_pilot,
                "client_ver": _clip(client_ver, 32),
                "window_ms": max(100, min(60_000, int(window_ms))),
                "heartbeat": not active,
            }
            if not active:
                return base

            base["combat_out"] = list(self._combat_out.values())[:hp.MAX_LIST_ITEMS]
            base["combat_in"] = list(self._combat_in.values())[:hp.MAX_LIST_ITEMS]
            base["ewar"] = list(self._ewar.values())[:hp.MAX_LIST_ITEMS]
            base["events"] = list(self._events)[:hp.MAX_LIST_ITEMS]
            base["scout_intel"] = list(self._scout_intel)[:20]
            self._combat_out.clear()
            self._combat_in.clear()
            self._ewar.clear()
            self._events.clear()
            self._scout_intel.clear()
            if self._scout_episodes:
                base["scout_episode"] = self._scout_episodes.popleft()
            return base
