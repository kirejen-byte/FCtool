"""Thread-safe local telemetry rollup collector for FCToolPilot.

Aggregates live ``GamelogMonitor`` combat/EWAR/cyno/decloak events and scout
intel submissions into bounded wire-protocol-v1 ``IngestPayload`` dicts.
Pure stdlib + ``hub_protocol`` + ``ewar_parse``; zero Tk, zero network.
"""
from __future__ import annotations

import json
import math
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

import hub_protocol as hp
import ozone_watch
from ewar_parse import parse_peer_fields
from weapon_class import classify_weapon

CYNO_DEDUPE_WINDOW_S = 600.0

_MAX_UNCOMPRESSED_BYTES = hp.MAX_INGEST_BYTES - 1024
_MAX_EWAR_AMOUNT = 10_000_000
_MAX_EWAR_COUNT = 1_000
MAX_COMBAT_AGE_S = hp.MAX_COMBAT_AGE_S
MAX_EVENTS_AGE_S = hp.MAX_EVENTS_AGE_S
MAX_SCOUT_AGE_S = hp.MAX_SCOUT_AGE_S
MAX_EWAR_AGE_S = hp.MAX_EWAR_AGE_S
#: One new Local or D-scan per this long, after the first few (the hub's limit
#: and a second to spare).
_REPORT_PACE_S = hp.INTEL_REPORT_RATE_WINDOW_S + 1.0
COMBAT_BUCKET_S = hp.COMBAT_BUCKET_S


def _parse_age_s(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if math.isfinite(val) and val >= 0.0:
            return val
    return None


def scout_keys(payload: dict[str, Any] | None) -> set[tuple]:
    """What tells each report in a packet apart. The same key names the report
    while it is queued, on its way and delivered; a capture's key holds its
    system, because the same capture can be sent again with another one."""
    keys: set[tuple] = set()
    if not isinstance(payload, dict):
        return keys
    ep = payload.get("scout_episode")
    if isinstance(ep, dict):
        keys.add(("episode", ep.get("id"), ep.get("system")))
    rep = payload.get("intel_report")
    if isinstance(rep, dict):
        keys.add(("report", rep.get("report_id")))
    for it in payload.get("scout_intel") or ():
        if isinstance(it, dict):
            keys.add(("intel", it.get("kind"), it.get("system"), it.get("summary")))
    return keys


def without_scout(payload: dict[str, Any] | None, keys: set[tuple]) -> dict[str, Any] | None:
    """``payload`` without the reports named by ``keys`` (a copy if any was in it)."""
    if not payload or not keys & scout_keys(payload):
        return payload
    out = dict(payload)
    for name in ("scout_episode", "intel_report"):
        if scout_keys({name: out.get(name)}) & keys:
            del out[name]
    if out.get("scout_intel"):
        out["scout_intel"] = [it for it in out["scout_intel"]
                              if not scout_keys({"scout_intel": [it]}) & keys]
    return out


def _strip_mono(entry: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in entry.items() if k != "_mono"}


def _compact_wire_combat_row(entry: dict[str, Any]) -> dict[str, Any]:
    out = _strip_mono(entry)
    raw_q = out.get("q")
    if isinstance(raw_q, dict):
        nz_q = {k: v for k, v in raw_q.items() if v}
        if nz_q:
            out["q"] = nz_q
        else:
            out.pop("q", None)
    if out.get("corp") == "":
        out.pop("corp", None)
    if out.get("wclass") is None:
        out.pop("wclass", None)
    return out


def _combat_bucket(mono: float) -> int:
    return int(mono // COMBAT_BUCKET_S)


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
        self._combat_out: dict[tuple[int, str, str, str, str, str], dict[str, Any]] = {}
        self._combat_in: dict[tuple[int, str, str, str, str], dict[str, Any]] = {}
        self._ewar: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=hp.MAX_LIST_ITEMS)
        self._max_scout_intel = 20
        self._max_scout_episodes = max(1, int(max_episodes))
        self._scout_requeue_overflow = 20
        self._scout_intel: deque[dict[str, Any]] = deque()
        self._scout_episodes: deque[dict[str, Any]] = deque()
        self._intel_report_parts: deque[dict[str, Any]] = deque()
        self._max_intel_report_parts = 30
        self._report_tokens = float(hp.INTEL_REPORT_RATE_BURST)   # see _report_pace_locked
        self._report_tokens_at = 0.0
        self._report_last_id = ""
        self._fit_check_pending: dict[str, Any] | None = None
        self._scout_expired_count = 0
        self._last_cyno_mono: float | None = None

    # -- lifecycle / filtering ---------------------------------------------

    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def set_active(self, active: bool, *, keep_scout: bool = False) -> None:
        """Enable or disable buffering. Clears buffers when set False."""
        with self._lock:
            want = bool(active)
            if not want:
                self._clear_locked(keep_scout=keep_scout)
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

    def clear(self, *, keep_scout: bool = False) -> None:
        """Drop buffered telemetry (optionally keeping queued scout reports)."""
        with self._lock:
            self._clear_locked(keep_scout=keep_scout)

    def _clear_locked(self, *, keep_scout: bool = False) -> None:
        self._combat_out.clear()
        self._combat_in.clear()
        self._ewar.clear()
        self._events.clear()
        self._last_cyno_mono = None
        self._fit_check_pending = None
        if not keep_scout:
            self._scout_intel.clear()
            self._scout_episodes.clear()
            self._intel_report_parts.clear()

    def _drop_stale_combat_locked(self, now_mono: float | None = None) -> bool:
        cur = time.monotonic() if now_mono is None else float(now_mono)
        dropped = False
        for k in [k for k, row in self._combat_out.items() if (cur - float(row.get("_mono", cur))) > MAX_COMBAT_AGE_S]:
            del self._combat_out[k]
            dropped = True
        for k in [k for k, row in self._combat_in.items() if (cur - float(row.get("_mono", cur))) > MAX_COMBAT_AGE_S]:
            del self._combat_in[k]
            dropped = True
        return dropped

    def _drop_stale_ewar_locked(self, now_mono: float | None = None) -> bool:
        cur = time.monotonic() if now_mono is None else float(now_mono)
        dropped = False
        for k in [k for k, row in self._ewar.items() if (cur - float(row.get("_mono", cur))) > MAX_EWAR_AGE_S]:
            del self._ewar[k]
            dropped = True
        return dropped

    def _drop_stale_events_locked(self, now_mono: float | None = None) -> bool:
        if not self._events:
            return False
        cur = time.monotonic() if now_mono is None else float(now_mono)
        kept = [ev for ev in self._events if (cur - float(ev.get("_mono", cur))) <= MAX_EVENTS_AGE_S]
        if len(kept) != len(self._events):
            self._events = deque(kept, maxlen=self._events.maxlen or hp.MAX_LIST_ITEMS)
            return True
        return False

    @staticmethod
    def _evict_oldest_combat_bucket_locked(buf: dict[Any, dict[str, Any]]) -> None:
        if not buf:
            return
        oldest_k = min(buf, key=lambda k: float(buf[k].get("_mono", 0.0)))
        del buf[oldest_k]

    def _drop_stale_scout_locked(self, now_mono: float | None = None) -> bool:
        cur = time.monotonic() if now_mono is None else float(now_mono)
        dropped = False
        if self._scout_intel:
            kept_i = [it for it in self._scout_intel if (cur - float(it.get("_mono", cur))) <= MAX_SCOUT_AGE_S]
            diff_i = len(self._scout_intel) - len(kept_i)
            if diff_i > 0:
                self._scout_intel = deque(kept_i)
                self._scout_expired_count += diff_i
                dropped = True
        if self._scout_episodes:
            kept_e = [ep for ep in self._scout_episodes if (cur - float(ep.get("_mono", cur))) <= MAX_SCOUT_AGE_S]
            diff_e = len(self._scout_episodes) - len(kept_e)
            if diff_e > 0:
                self._scout_episodes = deque(kept_e)
                self._scout_expired_count += diff_e
                dropped = True
        if self._intel_report_parts:
            kept_r = [rp for rp in self._intel_report_parts if (cur - float(rp.get("_mono", cur))) <= MAX_SCOUT_AGE_S]
            diff_r = len(self._intel_report_parts) - len(kept_r)
            if diff_r > 0:
                self._intel_report_parts = deque(kept_r)
                self._scout_expired_count += diff_r
                dropped = True
        return dropped

    def _get_or_create_combat_out_locked(
        self,
        target: str,
        ship: str,
        corp: str,
        weapon: str,
        ammo: str,
        *,
        wclass: str | None = None,
        row_mono: float | None = None,
    ) -> dict[str, Any] | None:
        """Return matching outgoing combat row inside its 5 s monotonic bucket (P13, T16).

        A miss (empty ``corp`` and ``ammo``) merges into an existing hit row
        for the same ``(bucket, target, ship, weapon)``, keeping the hit row's
        weapon/wclass. Conversely, a hit arriving after a miss-only row
        upgrades that row in place with ``corp``/``ammo``/``wclass`` and
        re-keys it under the hit key so both produce a single row.
        """
        eff_wclass = (
            wclass if wclass in hp.WEAPON_CLASSES else classify_weapon(weapon)
        )
        cur_mono = time.monotonic() if row_mono is None else float(row_mono)
        bucket = _combat_bucket(cur_mono)
        t_cf = target.casefold()
        s_cf = ship.casefold()
        c_cf = corp.casefold()
        w_cf = weapon.casefold()
        a_cf = ammo.casefold()
        exact_key = (bucket, t_cf, s_cf, c_cf, w_cf, a_cf)
        row = self._combat_out.get(exact_key)
        if row is not None:
            if cur_mono < float(row.get("_mono", cur_mono)):
                row["_mono"] = cur_mono
            if row.get("wclass") not in hp.WEAPON_CLASSES:
                row["wclass"] = eff_wclass
            return row

        if not c_cf and not a_cf:
            for k, existing in self._combat_out.items():
                if k[0] == bucket and k[1] == t_cf and k[2] == s_cf and k[4] == w_cf:
                    if cur_mono < float(existing.get("_mono", cur_mono)):
                        existing["_mono"] = cur_mono
                    if existing.get("wclass") not in hp.WEAPON_CLASSES:
                        existing["wclass"] = eff_wclass
                    return existing
        else:
            miss_key = (bucket, t_cf, s_cf, "", w_cf, "")
            miss_row = self._combat_out.pop(miss_key, None)
            if miss_row is not None:
                if not miss_row["corp"]:
                    miss_row["corp"] = corp
                if not miss_row["ammo"]:
                    miss_row["ammo"] = ammo
                if weapon or miss_row.get("wclass") not in hp.WEAPON_CLASSES:
                    miss_row["wclass"] = eff_wclass
                if cur_mono < float(miss_row.get("_mono", cur_mono)):
                    miss_row["_mono"] = cur_mono
                self._combat_out[exact_key] = miss_row
                return miss_row

        if len(self._combat_out) >= hp.MAX_LIST_ITEMS:
            self._drop_stale_combat_locked()
            while len(self._combat_out) >= hp.MAX_LIST_ITEMS:
                self._evict_oldest_combat_bucket_locked(self._combat_out)
        row = {
            "_mono": cur_mono,
            "target": target,
            "ship": ship,
            "corp": corp,
            "weapon": weapon,
            "ammo": ammo,
            "wclass": eff_wclass,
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

            wclass = classify_weapon(weapon)
            now_mono = time.monotonic()
            row = self._get_or_create_combat_out_locked(
                target, ship, corp, weapon, ammo, wclass=wclass, row_mono=now_mono
            )
            if row is None:
                return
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
        name, corp, ship = parse_peer_fields(attacker_raw)
        name = _clip(name, hp.MAX_NAME_LEN)
        corp = _clip(corp, 32)
        ship = _clip(ship, hp.MAX_NAME_LEN)
        weapon = _clip(getattr(ev, "weapon", ""), hp.MAX_NAME_LEN)
        wclass = classify_weapon(weapon)
        quality = str(getattr(ev, "quality", "") or "").strip().lower()
        amount = _clamp_int(getattr(ev, "amount", 0), hp.MAX_COMBAT_DMG)

        with self._lock:
            if not self._active or not self.send_combat or not self._pilot_allowed_locked(ev):
                return
            now_mono = time.monotonic()
            bucket = _combat_bucket(now_mono)
            key = (bucket, name.casefold(), ship.casefold(), source, wclass)
            row = self._combat_in.get(key)
            if row is None:
                if len(self._combat_in) >= hp.MAX_LIST_ITEMS:
                    self._drop_stale_combat_locked(now_mono)
                    while len(self._combat_in) >= hp.MAX_LIST_ITEMS:
                        self._evict_oldest_combat_bucket_locked(self._combat_in)
                row = {
                    "_mono": now_mono,
                    "attacker": name,
                    "corp": corp,
                    "ship": ship,
                    "wclass": wclass,
                    "source": source,
                    "dmg": 0,
                    "shots": 0,
                    "misses": 0,
                    "q": {k: 0 for k in hp.QUALITY_KEYS},
                }
                self._combat_in[key] = row
            else:
                if not row.get("corp") and corp:
                    row["corp"] = corp
                if now_mono < float(row.get("_mono", now_mono)):
                    row["_mono"] = now_mono
            row["dmg"] = min(hp.MAX_COMBAT_DMG, row["dmg"] + amount)
            row["shots"] = min(hp.MAX_COMBAT_SHOTS, row["shots"] + 1)
            if quality in row["q"]:
                row["q"][quality] = min(hp.MAX_COMBAT_SHOTS, row["q"][quality] + 1)

    def observe_miss(self, ev: Any) -> None:
        """Record a ``CombatMissEvent`` (outgoing or player/unknown/bare incoming)."""
        if ev is None:
            return
        direction = str(getattr(ev, "direction", "") or "").lower()
        peer = _clip(getattr(ev, "peer", ""), hp.MAX_NAME_LEN)
        ship = _clip(getattr(ev, "ship", ""), hp.MAX_NAME_LEN)
        weapon = _clip(getattr(ev, "weapon", ""), hp.MAX_NAME_LEN)

        with self._lock:
            if not self._active or not self.send_combat or not self._pilot_allowed_locked(ev):
                return
            now_mono = time.monotonic()
            if direction == "out":
                if not peer:
                    return
                wclass = classify_weapon(weapon)
                row = self._get_or_create_combat_out_locked(
                    peer, ship, "", weapon, "", wclass=wclass, row_mono=now_mono
                )
                if row is None:
                    return
                row["shots"] = min(hp.MAX_COMBAT_SHOTS, row["shots"] + 1)
                row["misses"] = min(hp.MAX_COMBAT_MISSES, row["misses"] + 1)
            elif direction == "in":
                if not peer:
                    return
                source = str(getattr(ev, "source", "unknown") or "unknown").lower()
                if source == "npc":
                    # EVE incoming miss lines omit weapon & ship, so a bare name
                    # may belong to a hostile player seen bracketed by another
                    # fleet member. Forward as "unknown" so the Hub filters
                    # NPC misses against its room-wide known_players set.
                    if ship:
                        return
                    source = "unknown"
                elif source != "player":
                    source = "unknown"
                wclass = "gun"
                bucket = _combat_bucket(now_mono)
                key = (bucket, peer.casefold(), ship.casefold(), source, wclass)
                row = self._combat_in.get(key)
                if row is None:
                    if len(self._combat_in) >= hp.MAX_LIST_ITEMS:
                        self._drop_stale_combat_locked(now_mono)
                        while len(self._combat_in) >= hp.MAX_LIST_ITEMS:
                            self._evict_oldest_combat_bucket_locked(self._combat_in)
                    row = {
                        "_mono": now_mono,
                        "attacker": peer,
                        "corp": "",
                        "ship": ship,
                        "wclass": wclass,
                        "source": source,
                        "dmg": 0,
                        "shots": 0,
                        "misses": 0,
                        "q": {k: 0 for k in hp.QUALITY_KEYS},
                    }
                    self._combat_in[key] = row
                elif now_mono < float(row.get("_mono", now_mono)):
                    row["_mono"] = now_mono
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
            now_mono = time.monotonic()
            key = ("in", effect, peer.casefold(), "", module.casefold())
            row = self._ewar.get(key)
            if row is None:
                if len(self._ewar) >= hp.MAX_LIST_ITEMS:
                    self._drop_stale_ewar_locked(now_mono)
                    if len(self._ewar) >= hp.MAX_LIST_ITEMS:
                        return
                row = {
                    "_mono": now_mono,
                    "dir": "in",
                    "effect": effect,
                    "peer": peer,
                    "ship": "",
                    "module": module,
                    "amount": 0,
                    "count": 0,
                }
                self._ewar[key] = row
            else:
                row["_mono"] = max(float(row.get("_mono", now_mono)), now_mono)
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
            now_mono = time.monotonic()
            key = ("out", effect, peer.casefold(), ship.casefold(), module.casefold())
            row = self._ewar.get(key)
            if row is None:
                if len(self._ewar) >= hp.MAX_LIST_ITEMS:
                    self._drop_stale_ewar_locked(now_mono)
                    if len(self._ewar) >= hp.MAX_LIST_ITEMS:
                        return
                row = {
                    "_mono": now_mono,
                    "dir": "out",
                    "effect": effect,
                    "peer": peer,
                    "ship": ship,
                    "module": module,
                    "amount": 0,
                    "count": 0,
                }
                self._ewar[key] = row
            else:
                row["_mono"] = max(float(row.get("_mono", now_mono)), now_mono)
            row["amount"] = min(_MAX_EWAR_AMOUNT, row["amount"] + amount)
            row["count"] = min(_MAX_EWAR_COUNT, row["count"] + 1)

    # -- discrete events ----------------------------------------------------

    def observe_cyno_active(self, ev: Any, system: str = "", *, now_mono: float | None = None) -> bool:
        """Record a cyno-active gamelog hint after filtering non-generator modules
        and coalescing repeated hints for ``CYNO_DEDUPE_WINDOW_S`` (10 min).

        Returns True when a new ``cyno_active`` event was queued, False otherwise.
        """
        if ev is None:
            return False
        gen = _clip(getattr(ev, "generator_name", ""), hp.MAX_NAME_LEN)
        if not gen or not ozone_watch.is_generator_name(gen):
            return False
        cur = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            if not self._active or not self.send_events or not self._pilot_allowed_locked(ev):
                return False
            if self._last_cyno_mono is not None and (cur - self._last_cyno_mono) < CYNO_DEDUPE_WINDOW_S:
                return False
            self._last_cyno_mono = cur
            self._events.append({
                "_mono": cur,
                "kind": "cyno_active",
                "generator": gen,
                "cause": "",
                "system": _clip(system, hp.MAX_NAME_LEN),
                "detail": "",
            })
            return True

    def observe_manual_cyno(
        self,
        up: bool,
        *,
        system: str = "",
        generator: str = "Cynosural Field Generator",
        now_mono: float | None = None,
    ) -> bool:
        """Record an explicit manual Cyno up / Cyno down toggle event."""
        cur = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            if not self._active or not self.send_events:
                return False
            if up:
                self._last_cyno_mono = cur
                self._events.append({
                    "_mono": cur,
                    "kind": "cyno_active",
                    "generator": _clip(generator or "Cynosural Field Generator", hp.MAX_NAME_LEN),
                    "cause": "",
                    "system": _clip(system, hp.MAX_NAME_LEN),
                    "detail": "manual",
                })
            else:
                self._last_cyno_mono = None
                self._events.append({
                    "_mono": cur,
                    "kind": "cyno_down",
                    "generator": _clip(generator or "Cynosural Field Generator", hp.MAX_NAME_LEN),
                    "cause": "",
                    "system": _clip(system, hp.MAX_NAME_LEN),
                    "detail": "manual",
                })
            return True

    def observe_decloak(self, ev: Any, system: str = "") -> None:
        if ev is None:
            return
        cause = _clip(getattr(ev, "cause", ""), hp.MAX_TEXT_LEN)
        with self._lock:
            if not self._active or not self.send_events or not self._pilot_allowed_locked(ev):
                return
            self._events.append({
                "_mono": time.monotonic(),
                "kind": "decloak",
                "generator": "",
                "cause": cause,
                "system": _clip(system, hp.MAX_NAME_LEN),
                "detail": "",
            })

    # -- scout intel / episodes --------------------------------------------

    def is_scout_intel_full(self) -> bool:
        """Return True when the pending scout intel queue is at capacity."""
        with self._lock:
            self._drop_stale_scout_locked()
            return len(self._scout_intel) >= self._max_scout_intel

    def is_scout_episode_full(self) -> bool:
        """Return True when the pending scout capture queue is at capacity."""
        with self._lock:
            self._drop_stale_scout_locked()
            return len(self._scout_episodes) >= self._max_scout_episodes

    def scout_queue_stats(self, now_mono: float | None = None) -> dict[str, Any]:
        """Return counts, caps, fullness, and expired counter for scout queues."""
        with self._lock:
            self._drop_stale_scout_locked(now_mono)
            intel_count = len(self._scout_intel)
            episode_count = len(self._scout_episodes)
            return {
                "intel_count": intel_count,
                "episode_count": episode_count,
                "intel_cap": self._max_scout_intel,
                "episode_cap": self._max_scout_episodes,
                "intel_full": intel_count >= self._max_scout_intel,
                "episode_full": episode_count >= self._max_scout_episodes,
                "expired_count": self._scout_expired_count,
            }

    def queue_scout_intel(
        self,
        system: str,
        summary: str,
        kind: str = "chat",
        rows: list[dict[str, Any]] | None = None,
        age_s: float = 0.0,
    ) -> bool:
        """Queue a scout intel item if active and not full; return True if queued.
        ``age_s``: how old it is already."""
        clean_summary = _clip(summary, hp.MAX_TEXT_LEN)
        clean_system = _clip(system, hp.MAX_NAME_LEN)
        if not clean_summary and not clean_system:
            return False
        clean_rows = hp.sanitize_intel_rows(rows)
        with self._lock:
            if not self._active:
                return False
            now_mono = time.monotonic()
            self._drop_stale_scout_locked(now_mono)
            if len(self._scout_intel) >= self._max_scout_intel:
                return False
            self._scout_intel.append({
                "_mono": now_mono - age_s,
                "kind": _clip(kind or "chat", 32),
                "system": clean_system,
                "summary": clean_summary,
                "rows": clean_rows,
            })
            return True

    def set_fit_check(self, result: dict[str, Any] | None) -> bool:
        """Queue the latest privacy-safe ``fit_check`` status for the next beacon send.

        PILOT-7/AW11: passing ``None`` clears any queued check; returns True if
        a valid result was queued while active, False if ignored or cleared."""
        if result is None:
            with self._lock:
                self._fit_check_pending = None
            return False
        clean = hp.sanitize_fit_check(result)
        if clean is None:
            return False
        with self._lock:
            if not self._active:
                return False
            self._fit_check_pending = clean
            return True

    def queue_intel_report_parts(self, parts: list[dict[str, Any]]) -> bool:
        """Queue sanitized multi-part ``intel_report`` dicts atomically if active.
        Their ``age_s`` is how old they are already."""
        clean_parts = [hp.sanitize_intel_report_part(p) for p in (parts or ())]
        valid = [p for p in clean_parts if p is not None]
        if not valid:
            return False
        with self._lock:
            if not self._active:
                return False
            now_mono = time.monotonic()
            self._drop_stale_scout_locked(now_mono)
            if len(self._intel_report_parts) + len(valid) > self._max_intel_report_parts:
                return False
            for part in valid:
                entry = dict(part)
                entry["_mono"] = now_mono - entry["age_s"]
                self._intel_report_parts.append(entry)
            return True

    # The hub refuses a pilot's new reports (Local, D-scan) beyond a few at a
    # time. This is its token bucket, a little slower: the rest wait here.

    def _report_pace_locked(self, now: float) -> float:
        """How many new reports may go out now."""
        return min(float(hp.INTEL_REPORT_RATE_BURST),
                   self._report_tokens + (now - self._report_tokens_at) / _REPORT_PACE_S)

    def _set_report_pace_locked(self, now: float, tokens: float) -> None:
        self._report_tokens, self._report_tokens_at = tokens, now

    def _report_wait_locked(self, now: float, key: tuple | None = None) -> float:
        """Seconds until the report ``key`` (the next one, if None) may go out."""
        new = 0
        last = self._report_last_id
        for part in self._intel_report_parts:
            rid = part.get("report_id")
            new += rid != last      # the other parts of a long Local are free
            last = rid
            if key is None or key == ("report", rid):
                break
        return max(0.0, (new - self._report_pace_locked(now)) * _REPORT_PACE_S)

    def report_wait_s(self, key: tuple) -> float:
        """How long the queued report ``key`` still waits for its turn."""
        with self._lock:
            return self._report_wait_locked(time.monotonic(), key)

    def report_arrived(self) -> None:
        """The hub has just taken a report. One that was held back by a bad
        link counts from now: the hub saw nothing of it before."""
        with self._lock:
            now = time.monotonic()
            self._set_report_pace_locked(
                now, min(self._report_pace_locked(now), hp.INTEL_REPORT_RATE_BURST - 1.0))

    def reports_refused(self) -> None:
        """The hub has just refused one for its limit (it counts also what
        FCPilot sent before a restart): the next one waits a full turn."""
        with self._lock:
            self._set_report_pace_locked(time.monotonic(), 0.0)
            self._report_last_id = ""

    def _report_due_locked(self, now: float) -> bool:
        return bool(self._intel_report_parts) and self._report_wait_locked(now) <= 0.0

    def _scout_queues(self) -> tuple[tuple[str, deque], ...]:
        return (("scout_intel", self._scout_intel),
                ("scout_episode", self._scout_episodes),
                ("intel_report", self._intel_report_parts))

    @staticmethod
    def _entry_keys(name: str, entry: dict[str, Any]) -> set[tuple]:
        return scout_keys({name: [entry] if name == "scout_intel" else entry})

    def holds_scout(self, key: tuple) -> int:
        """How many parts of the report ``key`` (see :func:`scout_keys`) are
        queued here."""
        with self._lock:
            self._drop_stale_scout_locked()
            return sum(key in self._entry_keys(name, e)
                       for name, q in self._scout_queues() for e in q)

    def withdraw_scout(self, key: tuple) -> None:
        """Take the report ``key`` (all its parts) off the queue."""
        with self._lock:
            for name, q in self._scout_queues():
                kept = [e for e in q if key not in self._entry_keys(name, e)]
                if len(kept) != len(q):
                    q.clear()
                    q.extend(kept)

    def queue_scout_episode(self, episode_dict: dict[str, Any]) -> bool:
        """Queue a serialized ``ScoutEpisodePayload`` dict (FIFO) if active and
        not full. Its ``age_s``, if any, is how old it is already."""
        if not isinstance(episode_dict, dict):
            return False
        with self._lock:
            if not self._active:
                return False
            now_mono = time.monotonic()
            self._drop_stale_scout_locked(now_mono)
            if len(self._scout_episodes) >= self._max_scout_episodes:
                return False
            entry = dict(episode_dict)
            entry["_mono"] = now_mono - (_parse_age_s(entry.pop("age_s", None)) or 0.0)
            self._scout_episodes.append(entry)
            return True

    # -- transient failure requeue -----------------------------------------

    def requeue_payload(self, payload: dict[str, Any], *, force_scout: bool = False) -> None:
        """Merge a transiently failed payload back into pending buffers (P9, T8, T15, T16).

        Bounded to wire limits and skipped if the collector is now inactive
        unless ``force_scout=True``, in which case only ``scout_intel`` and
        ``scout_episode`` are requeued.
        """
        if not isinstance(payload, dict):
            return
        with self._lock:
            if not self._active and not force_scout:
                return
            now_mono = time.monotonic()
            requeue_non_scout = self._active
            fallback_combat_age = _parse_age_s(payload.get("combat_age_s"))
            fallback_events_age = _parse_age_s(payload.get("events_age_s"))
            fallback_ewar_age = _parse_age_s(payload.get("ewar_age_s"))

            if requeue_non_scout and self.send_combat:
                for item in payload.get("combat_out") or ():
                    if not isinstance(item, dict):
                        continue
                    item_age = _parse_age_s(item.get("age_s"))
                    if item_age is None:
                        item_age = fallback_combat_age
                    if item_age is not None and item_age > MAX_COMBAT_AGE_S:
                        continue
                    target = _clip(item.get("target", ""), hp.MAX_NAME_LEN)
                    if not target:
                        continue
                    ship = _clip(item.get("ship", ""), hp.MAX_NAME_LEN)
                    corp = _clip(item.get("corp", ""), 32)
                    weapon = _clip(item.get("weapon", ""), hp.MAX_NAME_LEN)
                    ammo = _clip(item.get("ammo", ""), hp.MAX_NAME_LEN)
                    raw_wc = item.get("wclass")
                    wclass = raw_wc if raw_wc in hp.WEAPON_CLASSES else None
                    item_mono = now_mono - (item_age if item_age is not None else 0.0)
                    row = self._get_or_create_combat_out_locked(
                        target, ship, corp, weapon, ammo, wclass=wclass, row_mono=item_mono
                    )
                    if row is None:
                        continue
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
                    item_age = _parse_age_s(item.get("age_s"))
                    if item_age is None:
                        item_age = fallback_combat_age
                    if item_age is not None and item_age > MAX_COMBAT_AGE_S:
                        continue
                    attacker = _clip(item.get("attacker", ""), hp.MAX_NAME_LEN)
                    corp = _clip(item.get("corp", ""), 32)
                    ship = _clip(item.get("ship", ""), hp.MAX_NAME_LEN)
                    source = str(item.get("source", "unknown") or "unknown").lower()
                    if source == "npc":
                        continue
                    if source not in ("player", "unknown"):
                        source = "unknown"
                    raw_wc = item.get("wclass")
                    wclass = raw_wc if raw_wc in hp.WEAPON_CLASSES else ""
                    item_mono = now_mono - (item_age if item_age is not None else 0.0)
                    bucket = _combat_bucket(item_mono)
                    key = (bucket, attacker.casefold(), ship.casefold(), source, wclass)
                    row = self._combat_in.get(key)
                    if row is None:
                        if len(self._combat_in) >= hp.MAX_LIST_ITEMS:
                            self._drop_stale_combat_locked(now_mono)
                            while len(self._combat_in) >= hp.MAX_LIST_ITEMS:
                                self._evict_oldest_combat_bucket_locked(self._combat_in)
                        row = {
                            "_mono": item_mono,
                            "attacker": attacker,
                            "corp": corp,
                            "ship": ship,
                            "wclass": wclass or None,
                            "source": source,
                            "dmg": 0,
                            "shots": 0,
                            "misses": 0,
                            "q": {k: 0 for k in hp.QUALITY_KEYS},
                        }
                        self._combat_in[key] = row
                    else:
                        if not row.get("corp") and corp:
                            row["corp"] = corp
                        if item_mono < float(row.get("_mono", item_mono)):
                            row["_mono"] = item_mono
                    row["dmg"] = min(hp.MAX_COMBAT_DMG, row["dmg"] + _clamp_int(item.get("dmg", 0), hp.MAX_COMBAT_DMG))
                    row["shots"] = min(hp.MAX_COMBAT_SHOTS, row["shots"] + _clamp_int(item.get("shots", 0), hp.MAX_COMBAT_SHOTS))
                    row["misses"] = min(hp.MAX_COMBAT_MISSES, row["misses"] + _clamp_int(item.get("misses", 0), hp.MAX_COMBAT_MISSES))
                    q_in = item.get("q")
                    if isinstance(q_in, dict):
                        row.setdefault("q", {k: 0 for k in hp.QUALITY_KEYS})
                        for k in hp.QUALITY_KEYS:
                            row["q"][k] = min(
                                hp.MAX_COMBAT_SHOTS,
                                row["q"][k] + _clamp_int(q_in.get(k, 0), hp.MAX_COMBAT_SHOTS),
                            )

            if requeue_non_scout and self.send_ewar:
                for item in payload.get("ewar") or ():
                    if not isinstance(item, dict):
                        continue
                    item_age = _parse_age_s(item.get("age_s"))
                    if item_age is None:
                        item_age = fallback_ewar_age
                    if item_age is not None and item_age > MAX_EWAR_AGE_S:
                        continue
                    d = str(item.get("dir", "") or "").lower()
                    eff = str(item.get("effect", "") or "").lower()
                    if d not in ("in", "out") or eff not in hp.EWAR_EFFECTS:
                        continue
                    raw_count = item.get("count", 0)
                    if isinstance(raw_count, bool):
                        continue
                    try:
                        count_val = int(raw_count)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if count_val < 1:
                        continue
                    peer = _clip(item.get("peer", ""), hp.MAX_NAME_LEN)
                    ship = _clip(item.get("ship", ""), hp.MAX_NAME_LEN)
                    module = _clip(item.get("module", ""), hp.MAX_NAME_LEN)
                    item_mono = now_mono - (item_age if item_age is not None else 0.0)
                    key = (d, eff, peer.casefold(), ship.casefold(), module.casefold())
                    row = self._ewar.get(key)
                    if row is None:
                        if len(self._ewar) >= hp.MAX_LIST_ITEMS:
                            self._drop_stale_ewar_locked(now_mono)
                            if len(self._ewar) >= hp.MAX_LIST_ITEMS:
                                continue
                        row = {
                            "_mono": item_mono,
                            "dir": d,
                            "effect": eff,
                            "peer": peer,
                            "ship": ship,
                            "module": module,
                            "amount": 0,
                            "count": 0,
                        }
                        self._ewar[key] = row
                    elif item_mono < float(row.get("_mono", item_mono)):
                        row["_mono"] = item_mono
                    row["amount"] = min(_MAX_EWAR_AMOUNT, row["amount"] + _clamp_int(item.get("amount", 0), _MAX_EWAR_AMOUNT))
                    row["count"] = min(_MAX_EWAR_COUNT, row["count"] + _clamp_int(count_val, _MAX_EWAR_COUNT, lo=1))

            if requeue_non_scout and isinstance(payload.get("fit_check"), dict) and self._fit_check_pending is None:
                clean_fc = hp.sanitize_fit_check(payload["fit_check"])
                if clean_fc is not None:
                    self._fit_check_pending = clean_fc

            if requeue_non_scout and self.send_events:
                fresh_events: list[dict[str, Any]] = []
                for e in payload.get("events") or ():
                    if not isinstance(e, dict):
                        continue
                    ev_age = _parse_age_s(e.get("age_s"))
                    if ev_age is None:
                        ev_age = fallback_events_age
                    if ev_age is not None and ev_age > MAX_EVENTS_AGE_S:
                        continue
                    entry = _strip_mono(e)
                    entry.pop("age_s", None)
                    entry["_mono"] = now_mono - (ev_age if ev_age is not None else 0.0)
                    fresh_events.append(entry)
                if fresh_events:
                    room = max(0, (self._events.maxlen or hp.MAX_LIST_ITEMS) - len(self._events))
                    for ev in reversed(fresh_events[-room:] if room else ()):
                        self._events.appendleft(ev)

            self._drop_stale_scout_locked(now_mono)
            fresh_intel: list[dict[str, Any]] = []
            for i in payload.get("scout_intel") or ():
                if not isinstance(i, dict):
                    continue
                i_age = _parse_age_s(i.get("age_s"))
                if i_age is not None and i_age > MAX_SCOUT_AGE_S:
                    continue
                entry = _strip_mono(i)
                entry.pop("age_s", None)
                entry["_mono"] = now_mono - (i_age if i_age is not None else 0.0)
                fresh_intel.append(entry)
            if fresh_intel:
                requeue_cap = self._max_scout_intel + self._scout_requeue_overflow
                room = max(0, requeue_cap - len(self._scout_intel))
                for item in reversed(fresh_intel[-room:] if room else ()):
                    self._scout_intel.appendleft(item)

            ep = payload.get("scout_episode")
            if isinstance(ep, dict):
                ep_age = _parse_age_s(ep.get("age_s"))
                if ep_age is None or ep_age <= MAX_SCOUT_AGE_S:
                    ep_cap = self._max_scout_episodes + self._scout_requeue_overflow
                    if len(self._scout_episodes) < ep_cap:
                        entry = _strip_mono(ep)
                        entry.pop("age_s", None)
                        entry["_mono"] = now_mono - (ep_age if ep_age is not None else 0.0)
                        self._scout_episodes.appendleft(entry)

            ir = payload.get("intel_report")
            if isinstance(ir, dict):
                ir_age = _parse_age_s(ir.get("age_s"))
                if ir_age is None or ir_age <= MAX_SCOUT_AGE_S:
                    ir_cap = self._max_intel_report_parts + self._scout_requeue_overflow
                    if len(self._intel_report_parts) < ir_cap:
                        entry = _strip_mono(ir)
                        entry.pop("age_s", None)
                        entry["_mono"] = now_mono - (ir_age if ir_age is not None else 0.0)
                        self._intel_report_parts.appendleft(entry)

    # -- payload drain ------------------------------------------------------

    def has_activity(self) -> bool:
        with self._lock:
            now_mono = time.monotonic()
            self._drop_stale_combat_locked(now_mono)
            self._drop_stale_ewar_locked(now_mono)
            self._drop_stale_events_locked(now_mono)
            self._drop_stale_scout_locked(now_mono)
            return bool(
                self._combat_out
                or self._combat_in
                or self._ewar
                or self._events
                or self._scout_intel
                or self._scout_episodes
                or self._report_due_locked(now_mono)
            )

    def has_pending_episodes(self) -> bool:
        with self._lock:
            self._drop_stale_scout_locked()
            return bool(self._scout_episodes)

    def has_pending_intel_or_episodes(self) -> bool:
        with self._lock:
            self._drop_stale_scout_locked()
            return bool(self._scout_intel or self._scout_episodes or self._intel_report_parts)

    def has_scout_due(self) -> bool:
        """Is there intel that may go out now?"""
        with self._lock:
            self._drop_stale_scout_locked()
            return bool(self._scout_intel or self._scout_episodes
                        or self._report_due_locked(time.monotonic()))

    def pop_payload(
        self,
        code: str,
        pilot: str,
        client_ver: str = "",
        window_ms: int = 1500,
        *,
        force_heartbeat: bool = False,
        heartbeat_only: bool = False,
        discard_ephemeral: bool = True,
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
                if discard_ephemeral:
                    # Off-roster (S34/S16): discard ephemeral combat/EWAR/events while
                    # keeping scout intel and episodes safely queued in memory.
                    self._combat_out.clear()
                    self._combat_in.clear()
                    self._ewar.clear()
                    self._events.clear()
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
            self._drop_stale_ewar_locked(now_mono)
            self._drop_stale_events_locked(now_mono)
            self._drop_stale_scout_locked(now_mono)
            has_data = bool(
                self._combat_out
                or self._combat_in
                or self._ewar
                or self._events
                or self._fit_check_pending is not None
                or (allow_scout_intel and (
                    self._scout_intel or self._scout_episodes or self._report_due_locked(now_mono)))
            )
            if not has_data and not force_heartbeat:
                return None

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
                raw_ep = self._scout_episodes[0]
                ep_mono = float(raw_ep.get("_mono", now_mono))
                ep = _strip_mono(raw_ep)
                ep["age_s"] = round(max(0.0, now_mono - ep_mono), 3)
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

            if self._fit_check_pending is not None:
                base["fit_check"] = dict(self._fit_check_pending)
                if _json_len(base) <= _MAX_UNCOMPRESSED_BYTES:
                    self._fit_check_pending = None
                    added_any = True
                else:
                    base.pop("fit_check", None)

            # AM7: Drain at most one structured intel_report part FIRST so combat data
            # cannot crowd it out. Only drop it if it exceeds budget completely alone.
            if allow_scout_intel and self._report_due_locked(now_mono):
                raw_ir = self._intel_report_parts[0]
                ir_mono = float(raw_ir.get("_mono", now_mono))
                ir_wire = _strip_mono(raw_ir)
                ir_wire["age_s"] = round(max(0.0, now_mono - ir_mono), 3)
                base["intel_report"] = ir_wire
                if _json_len(base) <= _MAX_UNCOMPRESSED_BYTES:
                    if raw_ir.get("report_id") != self._report_last_id:
                        self._report_last_id = raw_ir.get("report_id")
                        self._set_report_pace_locked(
                            now_mono, self._report_pace_locked(now_mono) - 1.0)
                    self._intel_report_parts.popleft()
                    added_any = True
                elif not added_any:
                    # Exceeds budget even alone in an empty packet — drop to avoid wedging queue.
                    base.pop("intel_report", None)
                    self._intel_report_parts.popleft()
                else:
                    # Defer to the next packet so it sends alone instead of being dropped.
                    base.pop("intel_report", None)

            # Drain combat_out
            combat_ages: list[float] = []
            for key in list(self._combat_out.keys()):
                if len(base["combat_out"]) >= hp.MAX_LIST_ITEMS:
                    break
                raw_row = self._combat_out[key]
                row_age = round(max(0.0, now_mono - float(raw_row.get("_mono", now_mono))), 3)
                wire_row = _compact_wire_combat_row(raw_row)
                wire_row["age_s"] = row_age
                if not _try_append("combat_out", wire_row):
                    break
                combat_ages.append(row_age)
                del self._combat_out[key]
                added_any = True

            # Drain combat_in
            for key in list(self._combat_in.keys()):
                if len(base["combat_in"]) >= hp.MAX_LIST_ITEMS:
                    break
                raw_row = self._combat_in[key]
                row_age = round(max(0.0, now_mono - float(raw_row.get("_mono", now_mono))), 3)
                wire_row = _compact_wire_combat_row(raw_row)
                wire_row["age_s"] = row_age
                if not _try_append("combat_in", wire_row):
                    break
                combat_ages.append(row_age)
                del self._combat_in[key]
                added_any = True

            if combat_ages:
                base["combat_age_s"] = round(max(combat_ages), 3)

            # Drain ewar
            ewar_ages: list[float] = []
            for key in list(self._ewar.keys()):
                if len(base["ewar"]) >= hp.MAX_LIST_ITEMS:
                    break
                raw_row = self._ewar[key]
                row_age = round(max(0.0, now_mono - float(raw_row.get("_mono", now_mono))), 3)
                wire_row = _strip_mono(raw_row)
                wire_row["age_s"] = row_age
                if not _try_append("ewar", wire_row):
                    break
                ewar_ages.append(row_age)
                del self._ewar[key]
                added_any = True

            if ewar_ages:
                base["ewar_age_s"] = round(max(ewar_ages), 3)

            # Drain events
            event_ages: list[float] = []
            while self._events and len(base["events"]) < hp.MAX_LIST_ITEMS:
                raw_ev = self._events[0]
                ev_age = round(max(0.0, now_mono - float(raw_ev.get("_mono", now_mono))), 3)
                wire_ev = _strip_mono(raw_ev)
                wire_ev["age_s"] = ev_age
                if not _try_append("events", wire_ev):
                    break
                event_ages.append(ev_age)
                self._events.popleft()
                added_any = True

            if event_ages:
                base["events_age_s"] = round(max(event_ages), 3)

            # Drain scout_intel
            while allow_scout_intel and self._scout_intel and len(base["scout_intel"]) < 20:
                raw_item = self._scout_intel[0]
                item_age = round(max(0.0, now_mono - float(raw_item.get("_mono", now_mono))), 3)
                wire_item = _strip_mono(raw_item)
                wire_item["age_s"] = item_age
                if not _try_append("scout_intel", wire_item):
                    break
                self._scout_intel.popleft()
                added_any = True

            if not added_any:
                if force_heartbeat:
                    base["heartbeat"] = True
                    return base
                return None
            return base
