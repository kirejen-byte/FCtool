"""Unidirectional HTTP beacon client for FCToolPilot.

Posts gzipped pre-aggregated ``IngestPayload`` dicts to ``POST /v1/ingest``
on FCToolHub. Silent while idle (periodic heartbeat only), honors
``X-FCT-Interval-Ms`` adaptive cadence, persists ``X-FCT-Beacon-Token``
per ``(hub_url, room_code, pilot_name)`` across unlink/toggle/MOTD/restart,
sends optional ``X-FCT-EVE-JWT``, enforces HTTPS (loopback HTTP only),
refuses redirects, applies random 0-5 s connect jitter on MOTD auto-link,
resends the identical failed packet with its original ``(session_id, seq)``,
holds data on conflict 403, hard-stops on 401/410, and records a bounded
Outbound Data Inspector ring buffer so pilots can verify every packet sent.

Zero Tk; communicates status via optional ``on_status(dict)`` callback.
"""
from __future__ import annotations

import json
import logging
import math
import os
import random
import secrets
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone
from typing import Any, Callable

import requests
import urllib3

import app_io
import hub_protocol as hp
from telemetry_collector import TelemetryCollector, scout_keys, without_scout

log = logging.getLogger(__name__)

_BACKOFF_STEPS_S = (2.0, 4.0, 8.0, 10.0)
_CONFLICT_BACKOFF_S = 5.0
_CONFLICT_MSG = "Another client is already sending for this pilot. Your FC can switch it."
_MAX_ERROR_BODY_BYTES = 65_536
_MAX_INGEST_REPLY_BYTES = 65_536
_MAX_SEEN_MSG_IDS = 256
_MAX_UNANSWERED = 100
_MAX_FC_MESSAGES_PER_RESP = 20
_IDLE_INTERVAL_MIN_MS = 5_000
_IDLE_INTERVAL_MAX_MS = 60_000
_JARGON_WORDS = (
    "token",
    "bearer",
    "jwt",
    "nonce",
    "hmac",
    "api key",
    "pydantic",
    "traceback",
    "invalid_grant",
    "schema",
    "sqlite",
)


_TOKEN_STORE_LOCKS_GUARD = threading.Lock()
_TOKEN_STORE_LOCKS: dict[str, threading.Lock] = {}


def _token_store_lock_for(path: str | None) -> threading.Lock:
    """Return a shared lock for canonicalized ``path`` so multiple BeaconClients never clobber writes."""
    if not path:
        return threading.Lock()
    key = os.path.normcase(os.path.abspath(str(path)))
    with _TOKEN_STORE_LOCKS_GUARD:
        lk = _TOKEN_STORE_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _TOKEN_STORE_LOCKS[key] = lk
        return lk


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S UTC")


def _is_valid_beacon_token(raw: Any) -> bool:
    return (
        isinstance(raw, str)
        and 1 <= len(raw) <= 64
        and all(33 <= ord(ch) <= 126 for ch in raw)
    )


def _is_valid_claim_nonce(raw: Any) -> bool:
    return (
        isinstance(raw, str)
        and 1 <= len(raw) <= 64
        and raw.isascii()
        and all(33 <= ord(ch) <= 126 for ch in raw)
    )


def _is_valid_eve_jwt(raw: Any) -> bool:
    return (
        isinstance(raw, str)
        and 1 <= len(raw) <= hp.MAX_EVE_JWT_LEN
        and raw.isascii()
        and all(33 <= ord(ch) <= 126 for ch in raw)
    )


def _reject_json_constant(val: str) -> None:
    raise ValueError(f"Non-finite JSON constant rejected: {val}")


def _clamp_idle_interval_ms(raw: Any) -> int | None:
    """Parse and clamp an idle poll interval header/value to [5000, 60000] ms."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return max(_IDLE_INTERVAL_MIN_MS, min(_IDLE_INTERVAL_MAX_MS, val))


def _parse_features_header(resp_headers: Any) -> frozenset[str]:
    """Parse comma-separated capability tokens from ``X-FCT-Features``."""
    if not resp_headers:
        return frozenset()
    target = hp.FEATURES_HEADER.lower()
    raw: Any = None
    try:
        raw = resp_headers.get(hp.FEATURES_HEADER)
    except Exception:
        raw = None
    if raw is None:
        try:
            for k, v in resp_headers.items():
                if str(k).lower() == target:
                    raw = v
                    break
        except Exception:
            return frozenset()
    if not isinstance(raw, str) or not raw.strip():
        return frozenset()
    return frozenset(tok.strip() for tok in raw.split(",") if tok.strip())


def _read_bounded_response_bytes(resp: Any, limit: int) -> tuple[bytes, bool]:
    """Read up to ``limit + 1`` bytes from *resp*. Returns ``(data, exceeded)``."""
    iter_content = getattr(resp, "iter_content", None)
    if callable(iter_content):
        chunks: list[bytes] = []
        total = 0
        for chunk in iter_content(chunk_size=2048):
            if not chunk:
                continue
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            total += len(chunk)
            if total > limit:
                return b"", True
            chunks.append(chunk)
        return b"".join(chunks), False
    raw = getattr(resp, "content", b"")
    if isinstance(raw, str):
        raw = raw.encode("utf-8", errors="replace")
    elif not isinstance(raw, (bytes, bytearray)):
        raw = b""
    if len(raw) > limit:
        return b"", True
    return bytes(raw), False


def _validate_fc_message(raw: Any) -> dict[str, Any] | None:
    """Defensively validate and sanitize a single incoming FC message dict."""
    if not isinstance(raw, dict):
        return None
    msg_id = raw.get("id")
    if not isinstance(msg_id, int) or isinstance(msg_id, bool) or msg_id < 1 or msg_id > hp.MAX_INT64:
        return None
    raw_sender = raw.get("sender")
    if not isinstance(raw_sender, str):
        return None
    sender = hp.sanitize_text(raw_sender, hp.MAX_NAME_LEN, allow_newline=False)
    if not sender:
        return None
    raw_text = raw.get("text")
    if not isinstance(raw_text, str):
        return None
    text = hp.sanitize_fc_message_text(raw_text)
    if not text:
        return None
    raw_everyone = raw.get("everyone", False)
    if not isinstance(raw_everyone, bool):
        return None
    raw_ts = raw.get("ts")
    raw_exp = raw.get("expires_at")
    if (
        not isinstance(raw_ts, (int, float))
        or isinstance(raw_ts, bool)
        or not isinstance(raw_exp, (int, float))
        or isinstance(raw_exp, bool)
    ):
        return None
    ts_val = float(raw_ts)
    exp_val = float(raw_exp)
    if not (math.isfinite(ts_val) and ts_val >= 0.0 and math.isfinite(exp_val) and exp_val >= 0.0):
        return None
    return {
        "id": int(msg_id),
        "sender": sender,
        "text": text,
        "everyone": raw_everyone,
        "ts": ts_val,
        "expires_at": exp_val,
    }


def _parse_fc_messages_body(resp: Any) -> tuple[list[dict[str, Any]], int | None]:
    """Parse and validate a 200 OK ingest response body safely.

    Never raises; returns ``([], None)`` on oversized or malformed bodies.
    """
    msgs, idle_ms, _role_state = _parse_ingest_json_body(resp)
    return msgs, idle_ms


def _parse_ingest_json_body(
    resp: Any,
) -> tuple[list[dict[str, Any]], int | None, dict[str, Any] | None]:
    """Parse a 200 OK ingest JSON reply containing messages, ``role_state``, and ``intel_acks``."""
    try:
        raw, exceeded = _read_bounded_response_bytes(resp, _MAX_INGEST_REPLY_BYTES)
        if exceeded:
            log.warning(
                "[beacon] ignored oversized ingest reply (> %d bytes)",
                _MAX_INGEST_REPLY_BYTES,
            )
            return [], None, None
        if not raw:
            return [], None, None
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        if not isinstance(data, dict):
            return [], None, None
        idle_ms = _clamp_idle_interval_ms(data.get("idle_interval_ms"))
        raw_msgs = data.get("messages")
        out: list[dict[str, Any]] = []
        if isinstance(raw_msgs, list):
            for item in raw_msgs[:_MAX_FC_MESSAGES_PER_RESP]:
                clean = _validate_fc_message(item)
                if clean is not None:
                    out.append(clean)
        raw_rs = data.get("role_state")
        role_state = raw_rs if isinstance(raw_rs, dict) else None
        raw_acks = data.get("intel_acks")
        if raw_acks and isinstance(resp, object):
            setattr(resp, "_parsed_intel_acks", hp.parse_intel_acks(raw_acks))
        if "links" in data and data["links"] is not None and isinstance(resp, object):
            setattr(resp, "_parsed_links", data["links"])
        return out, idle_ms, role_state
    except Exception:
        log.warning("[beacon] ignored malformed ingest reply body")
        return [], None, None


def _extract_error_detail(resp: Any) -> str:
    try:
        iter_content = getattr(resp, "iter_content", None)
        if callable(iter_content):
            chunks: list[bytes] = []
            total = 0
            for chunk in iter_content(chunk_size=4096):
                if not chunk:
                    continue
                chunks.append(chunk)
                total += len(chunk)
                if total > _MAX_ERROR_BODY_BYTES:
                    return ""
            body = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
        else:
            body = resp.json()
        if isinstance(body, dict):
            detail = body.get("detail")
            if isinstance(detail, str):
                return hp.sanitize_text(detail, 180, allow_newline=False)
    except Exception:
        pass
    return ""


def _token_key(hub_url: str, room_code: str, pilot_name: str) -> str:
    return f"{hub_url}|{room_code}|{(pilot_name or '').strip().casefold()}"


def _nonce_key(hub_url: str, room_code: str, pilot_name: str) -> tuple[str, str, str]:
    return (hub_url, room_code, (pilot_name or "").strip().casefold())


def _parse_age_s(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if math.isfinite(val) and val >= 0.0:
            return val
    return None


def _payload_has_scout(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    return bool(
        payload.get("scout_intel")
        or isinstance(payload.get("scout_episode"), dict)
        or isinstance(payload.get("intel_report"), dict)
    )


def _count_payload_scout(payload: dict[str, Any] | None) -> tuple[int, int]:
    if not isinstance(payload, dict):
        return (0, 0)
    raw_i = payload.get("scout_intel") or ()
    intel_n = sum(1 for it in raw_i if isinstance(it, dict)) if isinstance(raw_i, (list, tuple)) else 0
    if isinstance(payload.get("intel_report"), dict):
        intel_n += 1
    ep_n = 1 if isinstance(payload.get("scout_episode"), dict) else 0
    return (intel_n, ep_n)


def _extract_scout_only(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if not _payload_has_scout(payload):
        return None
    assert payload is not None
    out: dict[str, Any] = {}
    if payload.get("scout_intel"):
        out["scout_intel"] = list(payload["scout_intel"])
    if isinstance(payload.get("scout_episode"), dict):
        out["scout_episode"] = dict(payload["scout_episode"])
    if isinstance(payload.get("intel_report"), dict):
        out["intel_report"] = dict(payload["intel_report"])
    return out


def _advance_item_age(
    item: dict[str, Any],
    elapsed: float,
    max_age_s: float,
    fallback_age: float = 0.0,
) -> dict[str, Any] | None:
    raw = _parse_age_s(item.get("age_s"))
    base = raw if raw is not None else fallback_age
    new_age = round(max(0.0, base + elapsed), 3)
    if new_age > max_age_s:
        return None
    copy = dict(item)
    copy["age_s"] = new_age
    return copy


def _prepare_retry_payload(
    payload: dict[str, Any],
    created_mono: float,
    expired_out: list[int] | None = None,
) -> dict[str, Any] | None:
    """Return a copy of a held retry packet with monotonic ages added.

    Does not mutate ``payload`` or nested item dicts so repeated retries never
    double-count elapsed time. Advances per-item ``age_s`` on combat, events,
    scout_intel, scout_episode, and payload-level ``ewar_age_s``, dropping only
    expired items while keeping fresh ones. Returns ``None`` if nothing remains
    to send.
    """
    elapsed = max(0.0, time.monotonic() - created_mono) if created_mono > 0.0 else 0.0
    trimmed = dict(payload)

    fallback_ca = _parse_age_s(trimmed.get("combat_age_s")) or 0.0
    new_combat_out: list[dict[str, Any]] = []
    for item in trimmed.get("combat_out") or ():
        if isinstance(item, dict):
            adv = _advance_item_age(item, elapsed, hp.MAX_COMBAT_AGE_S, fallback_ca)
            if adv is not None:
                new_combat_out.append(adv)
    new_combat_in: list[dict[str, Any]] = []
    for item in trimmed.get("combat_in") or ():
        if isinstance(item, dict):
            adv = _advance_item_age(item, elapsed, hp.MAX_COMBAT_AGE_S, fallback_ca)
            if adv is not None:
                new_combat_in.append(adv)
    if "combat_out" in trimmed or new_combat_out:
        trimmed["combat_out"] = new_combat_out
    if "combat_in" in trimmed or new_combat_in:
        trimmed["combat_in"] = new_combat_in
    if new_combat_out or new_combat_in:
        trimmed["combat_age_s"] = round(
            max(it["age_s"] for it in new_combat_out + new_combat_in), 3
        )
    else:
        trimmed.pop("combat_age_s", None)

    fallback_ew = _parse_age_s(trimmed.get("ewar_age_s")) or 0.0
    new_ewar: list[dict[str, Any]] = []
    for item in trimmed.get("ewar") or ():
        if isinstance(item, dict):
            adv = _advance_item_age(item, elapsed, hp.MAX_EWAR_AGE_S, fallback_ew)
            if adv is not None:
                new_ewar.append(adv)
    if "ewar" in trimmed or new_ewar:
        trimmed["ewar"] = new_ewar
    if new_ewar:
        trimmed["ewar_age_s"] = round(max(it["age_s"] for it in new_ewar), 3)
    else:
        trimmed.pop("ewar_age_s", None)

    fallback_ea = _parse_age_s(trimmed.get("events_age_s")) or 0.0
    new_events: list[dict[str, Any]] = []
    for ev in trimmed.get("events") or ():
        if isinstance(ev, dict):
            adv = _advance_item_age(ev, elapsed, hp.MAX_EVENTS_AGE_S, fallback_ea)
            if adv is not None:
                new_events.append(adv)
    if "events" in trimmed or new_events:
        trimmed["events"] = new_events
    if new_events:
        trimmed["events_age_s"] = round(max(ev["age_s"] for ev in new_events), 3)
    else:
        trimmed.pop("events_age_s", None)

    expired_scout = 0
    if "scout_intel" in trimmed:
        new_intel: list[dict[str, Any]] = []
        for it in trimmed.get("scout_intel") or ():
            if isinstance(it, dict):
                adv = _advance_item_age(it, elapsed, hp.MAX_SCOUT_AGE_S, 0.0)
                if adv is not None:
                    new_intel.append(adv)
                else:
                    expired_scout += 1
        trimmed["scout_intel"] = new_intel

    if isinstance(trimmed.get("scout_episode"), dict):
        adv_ep = _advance_item_age(trimmed["scout_episode"], elapsed, hp.MAX_SCOUT_AGE_S, 0.0)
        if adv_ep is None:
            trimmed.pop("scout_episode", None)
            expired_scout += 1
        else:
            trimmed["scout_episode"] = adv_ep

    if isinstance(trimmed.get("intel_report"), dict):
        adv_ir = _advance_item_age(trimmed["intel_report"], elapsed, hp.MAX_SCOUT_AGE_S, 0.0)
        if adv_ir is None:
            trimmed.pop("intel_report", None)
            expired_scout += 1
        else:
            trimmed["intel_report"] = adv_ir

    if expired_out is not None and expired_scout > 0:
        expired_out.append(expired_scout)

    has_other = bool(
        trimmed.get("combat_out")
        or trimmed.get("combat_in")
        or trimmed.get("ewar")
        or trimmed.get("events")
        or trimmed.get("scout_intel")
        or trimmed.get("scout_episode")
        or trimmed.get("intel_report")
        or trimmed.get("fit_check")
        or trimmed.get("heartbeat")
    )
    return trimmed if has_other else None


class BeaconClient:
    """Daemon worker pushing telemetry rollups to FCToolHub ingest port."""

    def __init__(
        self,
        collector: TelemetryCollector,
        client_ver: str = "pilot-0.1.0",
        *,
        on_status: Callable[[dict[str, Any]], None] | None = None,
        on_room_closed: Callable[[str], None] | None = None,
        on_invalid_code: Callable[[str], None] | None = None,
        on_fc_message: Callable[[dict[str, Any]], None] | None = None,
        on_role_state: Callable[[dict[str, Any]], None] | None = None,
        on_role_ops_accepted: Callable[[list[tuple[str, int]]], None] | None = None,
        on_intel_acks: Callable[[list[dict[str, str]]], None] | None = None,
        on_scout_delivered: Callable[[dict[str, Any]], None] | None = None,
        on_doctrine_version: Callable[[int], None] | None = None,
        on_links: Callable[[dict[str, Any]], None] | None = None,
        accept_messages: bool = True,
        token_store_path: str | None = None,
        token_store_lock: threading.Lock | None = None,
        eve_jwt_provider: Callable[[], str] | None = None,
        heartbeat_interval_s: float = 15.0,
        jitter_range: tuple[float, float] = (0.0, 5.0),
        conflict_backoff_s: float = _CONFLICT_BACKOFF_S,
        inspector_size: int = 30,
        session: requests.Session | None = None,
    ) -> None:
        self.collector = collector
        self.client_ver = str(client_ver or "pilot-0.1.0")
        self._conflict_backoff_s = max(1.0, float(conflict_backoff_s))
        self._on_status = on_status
        self._on_room_closed = on_room_closed
        self._on_invalid_code = on_invalid_code
        self._on_fc_message = on_fc_message
        self._on_role_state = on_role_state
        self._on_role_ops_accepted = on_role_ops_accepted
        self._on_intel_acks = on_intel_acks
        self._on_scout_delivered = on_scout_delivered
        self._on_doctrine_version = on_doctrine_version
        self._on_links = on_links
        self._hub_doctrine_version: int = 0
        self._doctrine_fits_version: int = 0  # AP4: updated ONLY after HTTP 200 download succeeds!
        self._doctrine_retry_at: float = 0.0
        self._doctrine_retry_step: int = 0
        self._accept_messages = bool(accept_messages)
        self._token_store_path = str(token_store_path) if token_store_path else None
        self._token_store_lock = (
            token_store_lock
            if token_store_lock is not None
            else _token_store_lock_for(self._token_store_path)
        )
        self._eve_jwt_provider = eve_jwt_provider
        self.heartbeat_interval_s = max(5.0, float(heartbeat_interval_s))
        self._jitter_range = (max(0.0, float(jitter_range[0])),
                              max(0.0, float(jitter_range[1])))
        self._session = session or requests.Session()

        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self._hub_url: str = ""
        self._room_code: str = ""
        self._pilot_name: str = ""
        self._fleet_channel_id: str = ""
        self._last_closed_channel_id: str = ""
        # The packet being sent right now, and the reports in it that the host
        # took back meanwhile: if it fails, those are not kept for a retry.
        self._inflight_payload: dict[str, Any] | None = None
        self._withdrawn: set[tuple] = set()
        self._scout_dropped_seq: int = 0
        self._scout_dropped_reason: str = ""
        self._scout_expired_count: int = 0
        self._enabled: bool = True
        self._terminal_state: str = ""   # "closed" | "invalid_code" | "insecure_url" | ""
        self._next_send_at: float = 0.0
        self._last_send_at: float = 0.0
        self._backoff_idx: int = 0
        self._deleted_token_keys: set[str] = set()
        self._dirty_token_keys: set[str] = set()
        self._beacon_tokens: dict[str, dict[str, str]] = self._load_token_store()
        self._retry_payload: dict[str, Any] | None = None
        self._unanswered: dict[tuple, None] = {}     # see scout_may_have_arrived
        self._retry_created_mono: float = 0.0
        self._conflict: bool = False
        self._force_send_eve_jwt: bool = False
        self._in_fleet: bool | None = None
        self._seen_msg_ids: OrderedDict[int, float] = OrderedDict()
        self._pending_ack_ids: OrderedDict[int, float] = OrderedDict()
        self._idle_interval_override_s: float | None = None
        self._hub_features: frozenset[str] = frozenset()
        self._role_rev: int = 0
        self._role_op_seq: int = 0
        self._pending_role_ops: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._accepted_role_ops: dict[str, int] = {}
        self._role_state: dict[str, Any] | None = None
        self._want_links: bool = False
        self._links_tag: str = ""
        self._links_data: dict[str, Any] | None = None

        self.adaptive_interval_ms: int = 1500
        self.packets_sent: int = 0
        self.packets_failed: int = 0
        self.scout_delivered_seq: int = 0
        self.last_http_status: int | None = None
        self.last_error: str = ""
        self._inspector: deque[dict[str, Any]] = deque(maxlen=max(1, int(inspector_size)))

    # -- internal helpers ---------------------------------------------------

    def _load_token_store(self) -> dict[str, dict[str, str]]:
        if not self._token_store_path:
            return {}
        with self._token_store_lock:
            res = app_io.load_json_safe(self._token_store_path, require_dict=True)
            if res.status == "missing":
                return {}
            if res.status == "unreadable":
                log.warning("[beacon] failed to read saved client state (%s); starting fresh", res.error)
                return {}
            if res.status == "corrupt":
                log.warning(
                    "[beacon] saved client state is damaged (%s); backed up to %s and starting fresh",
                    res.error,
                    res.backup_path,
                )
                return {}
            raw = res.data
            if not isinstance(raw, dict):
                return {}
            out: dict[str, dict[str, str]] = {}
            for k, v in raw.items():
                if not isinstance(k, str) or not k:
                    continue
                if _is_valid_beacon_token(v):
                    # Legacy plain-string token format.
                    out[k] = {"token": v, "nonce": ""}
                elif isinstance(v, dict):
                    raw_tok = v.get("token", "")
                    raw_nonce = v.get("nonce", "")
                    tok_val = raw_tok if _is_valid_beacon_token(raw_tok) else ""
                    nonce_val = raw_nonce if _is_valid_claim_nonce(raw_nonce) else ""
                    if tok_val or nonce_val:
                        out[k] = {"token": tok_val, "nonce": nonce_val}
            return out

    def _save_token_store_locked(self) -> None:
        if not self._token_store_path:
            return
        with self._token_store_lock:
            try:
                parent = os.path.dirname(self._token_store_path)
                if parent and not os.path.isdir(parent):
                    os.makedirs(parent, exist_ok=True)
                merged: dict[str, Any] = {}
                res = app_io.load_json_safe(self._token_store_path, require_dict=True)
                if res.status == "ok" and isinstance(res.data, dict):
                    merged.update(res.data)
                elif res.status == "unreadable" or res.save_blocked:
                    log.warning(
                        "[beacon] failed to read existing client state (%s); aborting save to preserve peer tokens",
                        res.error,
                    )
                    return
                elif res.status == "corrupt":
                    log.warning(
                        "[beacon] damaged client state backed up to %s; replacing on save",
                        res.backup_path,
                    )
                dirty_keys = getattr(self, "_dirty_token_keys", None)
                if dirty_keys is not None:
                    for k in list(dirty_keys):
                        if k in self._beacon_tokens:
                            merged[k] = self._beacon_tokens[k]
                else:
                    for k, v in self._beacon_tokens.items():
                        merged[k] = v
                for dk in self._deleted_token_keys:
                    merged.pop(dk, None)
                app_io.atomic_write_json(self._token_store_path, merged, indent=2)
                self._deleted_token_keys.clear()
                if dirty_keys is not None:
                    dirty_keys.clear()
            except Exception:
                log.warning("[beacon] failed to persist client state", exc_info=True)

    def _is_ready_locked(self) -> bool:
        return bool(
            self._enabled
            and self._hub_url
            and self._room_code
            and self._pilot_name
            and not self._terminal_state
        )

    def _sync_collector_active(
        self,
        ready: bool,
        *,
        clear_now: bool = False,
        keep_scout: bool = False,
    ) -> None:
        if clear_now:
            self.collector.clear(keep_scout=keep_scout)
        self.collector.set_active(ready, keep_scout=keep_scout)

    def _clear_token_entry_locked(self, hub_url: str, room_code: str, pilot_name: str) -> None:
        key = _token_key(hub_url, room_code, pilot_name)
        if key in self._beacon_tokens:
            self._beacon_tokens.pop(key, None)
            self._dirty_token_keys.discard(key)
            self._deleted_token_keys.add(key)
            self._save_token_store_locked()

    def clear_room_token(self, code: str) -> None:
        """Explicitly forget saved client state (token and nonce) for a closed room code."""
        clean = hp.normalize_member_code(code)
        if not clean:
            return
        needle = f"|{clean}|"
        with self._lock:
            removed = [k for k in self._beacon_tokens if needle in k]
            if removed:
                for k in removed:
                    self._beacon_tokens.pop(k, None)
                    self._dirty_token_keys.discard(k)
                    self._deleted_token_keys.add(k)
                self._save_token_store_locked()

    def set_eve_jwt_provider(self, fn: Callable[[], str] | None) -> None:
        """Register an optional callback returning an EVE SSO access JWT."""
        with self._lock:
            self._eve_jwt_provider = fn

    def notify_eve_login(self) -> None:
        """Force sending X-FCT-EVE-JWT once on the next packet (e.g., login while linked)."""
        with self._lock:
            self._force_send_eve_jwt = True
            self._next_send_at = 0.0
        self._wake.set()

    def clear_eve_login_flag(self) -> None:
        """Clear pending one-shot X-FCT-EVE-JWT send flag (e.g., sign-out or pilot switch)."""
        with self._lock:
            self._force_send_eve_jwt = False

    @property
    def hub_features(self) -> frozenset[str]:
        """Feature flags advertised by the connected hub via ``X-FCT-Features``."""
        with self._lock:
            return self._hub_features

    @property
    def doctrine_fits_version(self) -> int:
        with self._lock:
            return self._doctrine_fits_version

    def fetch_doctrine_fits(self, *, timeout: float = 8.0) -> dict[str, Any] | None:
        """Download active doctrine fits from Hub ``GET /v1/doctrine-fits``."""
        with self._lock:
            url = self._hub_url
            code = self._room_code
            pilot = self._pilot_name
            token_key = _token_key(url, code, pilot)
            tok = (self._beacon_tokens.get(token_key) or {}).get("token", "")
        if not url or not code or not pilot:
            return None
        ok_url, _reason = hp.is_valid_hub_url(url)
        if not ok_url:
            return None
        headers = {
            "X-FCT-Code": code,
            "X-FCT-Pilot": pilot,
            "Accept": "application/json",
        }
        if tok:
            headers["X-FCT-Beacon-Token"] = tok
        try:
            resp = self._session.get(
                f"{url.rstrip('/')}/v1/doctrine-fits",
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            )
        except Exception:
            return None
        if resp.status_code != 200:
            return None
        try:
            raw, exceeded = _read_bounded_response_bytes(resp, hp.MAX_DOCTRINE_FITS_BYTES + 1024)
            if exceeded:
                return None
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                return None
            ver = int(data.get("version", 0) or 0)
            if ver > 0:
                with self._lock:
                    self._doctrine_fits_version = ver
                    self._doctrine_retry_at = 0.0
                    self._doctrine_retry_step = 0
            return data
        except Exception:
            return None

    @property
    def role_rev(self) -> int:
        with self._lock:
            return self._role_rev

    @property
    def role_state(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._role_state) if isinstance(self._role_state, dict) else None

    @property
    def pending_role_ops(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._pending_role_ops.items()}

    @property
    def accepted_role_ops(self) -> dict[str, int]:
        with self._lock:
            return dict(self._accepted_role_ops)

    def enqueue_role_signup(self, role_key: str, action: str) -> int:
        """Queue a ``join`` or ``leave`` role sign-up op for the next ingest POST.

        Returns the strictly monotonic ``op_id``.
        """
        rk = hp.sanitize_text(role_key, hp.MAX_ROLE_KEY_LEN)
        act = str(action or "").strip().lower()
        if not rk:
            raise ValueError("role_key must not be blank")
        if act not in ("join", "leave"):
            raise ValueError(f"invalid role action: {action!r}")
        with self._lock:
            now_ms = int(time.time() * 1000)
            op_id = max(self._role_op_seq + 1, now_ms)
            self._role_op_seq = op_id
            self._pending_role_ops[rk] = {
                "role_key": rk,
                "action": act,
                "op_id": op_id,
            }
            self._pending_role_ops.move_to_end(rk)
            self._next_send_at = 0.0
        self._wake.set()
        return op_id

    def _clear_role_state_locked(self) -> None:
        self._role_rev = 0
        self._pending_role_ops.clear()
        self._accepted_role_ops.clear()
        self._role_state = None

    def _clear_links_state_locked(self) -> None:
        """Drop cached links list and tag without invoking on_links."""
        self._links_tag = ""
        self._links_data = None

    @property
    def links_state(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._links_data) if isinstance(self._links_data, dict) else None

    def set_want_links(self, enabled: bool) -> None:
        """Enable or disable requesting the shared command-burst links list."""
        with self._lock:
            want = bool(enabled)
            changed = (want != self._want_links)
            self._want_links = want
        if changed:
            self._wake.set()

    def reset_links_tag(self) -> None:
        """Forget cached links tag so the next hub request reloads the FC's list."""
        with self._lock:
            self._links_tag = ""
            self._links_data = None
        self._wake.set()

    def _clear_doctrine_state_locked(self) -> bool:
        had = (self._hub_doctrine_version > 0 or self._doctrine_fits_version > 0)
        self._hub_doctrine_version = 0
        self._doctrine_fits_version = 0
        self._doctrine_retry_at = 0.0
        self._doctrine_retry_step = 0
        return had

    def _emit_doctrine_cleared(self) -> None:
        cb_dv = getattr(self, "_on_doctrine_version", None)
        if cb_dv is not None:
            try:
                cb_dv(0)
            except Exception:
                log.warning("[beacon] on_doctrine_version(0) callback raised", exc_info=True)

    def set_accept_messages(self, enabled: bool) -> None:
        """Enable or disable accepting FC messages on ingest responses."""
        with self._lock:
            want = bool(enabled)
            self._accept_messages = want
            if not want:
                self._pending_ack_ids.clear()
                self._seen_msg_ids.clear()
                self._idle_interval_override_s = None
        self._wake.set()

    def clear_invalid_code(self) -> None:
        """Clear terminal invalid_code state (e.g., FC removed bad code from MOTD)."""
        emit = False
        with self._lock:
            if self._terminal_state == "invalid_code":
                self._terminal_state = ""
                self.last_error = ""
                self.last_http_status = None
                emit = True
        if emit:
            self._emit_status()

    # -- configuration ------------------------------------------------------

    def configure(
        self,
        hub_url: str,
        pilot_name: str,
        enabled: bool = True,
    ) -> None:
        clean_url = (hub_url or "").strip().rstrip("/")
        clean_pilot = (pilot_name or "").strip()
        url_ok = True
        url_err = ""
        if clean_url:
            url_ok, url_err = hp.is_valid_hub_url(clean_url)

        clear_collector = False
        cleared_doctrine = False
        with self._lock:
            old_url = self._hub_url
            old_pilot = self._pilot_name
            old_enabled = self._enabled

            changed_identity = (
                (bool(old_url) and clean_url != old_url)
                or (bool(old_pilot) and clean_pilot.casefold() != old_pilot.casefold())
            )
            if changed_identity or (old_enabled and not bool(enabled)):
                clear_collector = True
                self._retry_payload = None
                self._retry_created_mono = 0.0
                self._conflict = False
                self._seen_msg_ids.clear()
                self._pending_ack_ids.clear()
                self._idle_interval_override_s = None
                if clean_url != old_url:
                    self._hub_features = frozenset()
                    self._clear_role_state_locked()
                    self._clear_links_state_locked()
                    if self._clear_doctrine_state_locked():
                        cleared_doctrine = True
                if changed_identity:
                    self._in_fleet = None
                    self._clear_role_state_locked()
                    self._clear_links_state_locked()
                    if self._clear_doctrine_state_locked():
                        cleared_doctrine = True

            changed = (
                clean_url != old_url
                or clean_pilot != old_pilot
                or bool(enabled) != old_enabled
            )
            self._hub_url = clean_url
            self._pilot_name = clean_pilot
            self._enabled = bool(enabled)

            if clean_url and not url_ok:
                self._terminal_state = "insecure_url"
                self.last_error = url_err
                clear_collector = True
                self._retry_payload = None
                self._retry_created_mono = 0.0
                self._conflict = False
                log.warning("[beacon] rejected hub url: %s", url_err)
            elif changed:
                self._backoff_idx = 0
                if clean_url:
                    self._terminal_state = ""
                    self.last_error = ""
            ready = self._is_ready_locked()

        self.collector.set_pilot_filter(clean_pilot)
        self._sync_collector_active(ready, clear_now=clear_collector)
        if cleared_doctrine:
            self._emit_doctrine_cleared()
        self._wake.set()
        self._emit_status()

    def link_code(self, code: str, *, from_motd: bool = False, fleet_channel_id: str = "") -> None:
        clean = hp.normalize_member_code(code)
        if not clean:
            self.unlink()
            return
        if not hp.is_valid_header_code(clean):
            log.warning("[beacon] rejected non-ASCII or malformed room code")
            with self._lock:
                self._room_code = ""
                self._fleet_channel_id = ""
                self._last_closed_channel_id = ""
                self._terminal_state = "invalid_code"
                self.last_error = "This fleet code format is not valid. Waiting for a valid Fleet MOTD."
                self._retry_payload = None
                self._retry_created_mono = 0.0
                self._conflict = False
                self._in_fleet = None
                self._hub_features = frozenset()
                self._clear_role_state_locked()
                self._clear_links_state_locked()
                cleared_doc_bad = self._clear_doctrine_state_locked()
            self._sync_collector_active(False, clear_now=True)
            if cleared_doc_bad:
                self._emit_doctrine_cleared()
            cb_invalid = self._on_invalid_code
            if cb_invalid is not None:
                try:
                    cb_invalid(clean)
                except Exception:
                    log.warning("[beacon] on_invalid_code callback raised", exc_info=True)
            self._wake.set()
            self._emit_status()
            return

        jitter = 0.0
        if from_motd and self._jitter_range[1] > self._jitter_range[0]:
            jitter = random.uniform(*self._jitter_range)

        ch_id = str(fleet_channel_id or "").strip()
        clear_collector = False
        keep_scout = False
        salvage_scout: dict[str, Any] | None = None
        had_retry_scout = False
        switching = False
        cleared_doc_sw = False
        with self._lock:
            old_code = self._room_code
            prev_closed = self._terminal_state == "closed"
            prev_ch = self._fleet_channel_id or self._last_closed_channel_id
            switching = (bool(old_code) and old_code != clean) or prev_closed
            if old_code == clean and not prev_closed:
                if ch_id:
                    self._fleet_channel_id = ch_id
            elif switching:
                clear_collector = True
                keep_scout = bool(ch_id) and bool(prev_ch) and ch_id == prev_ch and bool(self._enabled)
                if keep_scout:
                    if self._retry_payload is not None:
                        exp: list[int] = []
                        prepared = _prepare_retry_payload(
                            self._retry_payload,
                            self._retry_created_mono,
                            expired_out=exp,
                        )
                        if exp:
                            self._scout_expired_count += sum(exp)
                        salvage_scout = _extract_scout_only(prepared)
                else:
                    had_retry_scout = _payload_has_scout(self._retry_payload)
                self._retry_payload = None
                self._retry_created_mono = 0.0
                self._conflict = False
                self._in_fleet = None
                self._seen_msg_ids.clear()
                self._pending_ack_ids.clear()
                self._idle_interval_override_s = None
                self._hub_features = frozenset()
                self._clear_role_state_locked()
                self._clear_links_state_locked()
                cleared_doc_sw = self._clear_doctrine_state_locked()
                self._fleet_channel_id = ch_id
                self._last_closed_channel_id = ""
            else:
                cleared_doc_sw = False
                if ch_id:
                    self._fleet_channel_id = ch_id
                self._last_closed_channel_id = ""
            self._room_code = clean
            if self._terminal_state in ("closed", "invalid_code"):
                self._terminal_state = ""
                self.last_error = ""
            self._backoff_idx = 0
            self._last_send_at = 0.0
            self._next_send_at = time.monotonic() + jitter
            ready = self._is_ready_locked()

        had_col_scout = False
        if switching and not keep_scout:
            had_col_scout = self.collector.has_pending_intel_or_episodes()
        self._sync_collector_active(ready, clear_now=clear_collector, keep_scout=keep_scout)
        if cleared_doc_sw:
            self._emit_doctrine_cleared()
        if salvage_scout is not None:
            self.collector.requeue_payload(salvage_scout, force_scout=True)
        if switching and not keep_scout and (had_retry_scout or had_col_scout):
            with self._lock:
                self._scout_dropped_seq += 1
                self._scout_dropped_reason = "Unsent scout reports were cleared because you changed fleets."
        self._wake.set()
        self._emit_status()

    def unlink(self) -> None:
        with self._lock:
            self._room_code = ""
            self._fleet_channel_id = ""
            self._last_closed_channel_id = ""
            self._retry_payload = None
            self._retry_created_mono = 0.0
            self._conflict = False
            self._in_fleet = None
            self._seen_msg_ids.clear()
            self._pending_ack_ids.clear()
            self._idle_interval_override_s = None
            self._hub_features = frozenset()
            self._clear_role_state_locked()
            self._clear_links_state_locked()
            cleared_doc_ul = self._clear_doctrine_state_locked()
            if self._terminal_state in ("closed", "invalid_code"):
                self._terminal_state = ""
            self._backoff_idx = 0
            self.last_error = ""
            self.last_http_status = None
        self._sync_collector_active(False, clear_now=True)
        if cleared_doc_ul:
            self._emit_doctrine_cleared()
        self._wake.set()
        self._emit_status()

    def trigger_flush(self) -> None:
        """Wake worker immediately (e.g., scout pressed Send to FC)."""
        with self._lock:
            self._next_send_at = 0.0
        self._wake.set()

    def inspect_recent(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._inspector)

    def has_pending_scout(self) -> bool:
        """Return True if any scout intel or capture is queued, held, or in flight."""
        with self._lock:
            if _payload_has_scout(self._retry_payload) or _payload_has_scout(self._inflight_payload):
                return True
            return self.collector.has_pending_intel_or_episodes()

    def scout_state(self, key: tuple) -> str:
        """Where the report ``key`` (``telemetry_collector.scout_keys``) is:
        "in_flight" (in the packet being sent now), "queued" (still to go out)
        or "" (not here, or not any more)."""
        with self._lock:
            if key in scout_keys(self._inflight_payload) and key not in self._withdrawn:
                return "in_flight"
            if key in scout_keys(self._retry_payload) or self.collector.holds_scout(key):
                return "queued"
        return ""

    def withdraw_scout(self, key: tuple) -> None:
        """Take a report back. One in the packet being sent now may still
        arrive, but is not tried again."""
        with self._lock:
            if key in scout_keys(self._inflight_payload):
                self._withdrawn.add(key)
            self._withdraw_queued_locked(key)

    def take_back_scout(self, key: tuple, parts: int) -> bool:
        """Take a report back only if nothing of it has left: all its ``parts``
        are still queued and none is being sent now."""
        with self._lock:
            held = self.collector.holds_scout(key) + (key in scout_keys(self._retry_payload))
            if held < parts or key in scout_keys(self._inflight_payload):
                return False
            self._withdraw_queued_locked(key)
            return True

    def scout_may_have_arrived(self, key: tuple) -> bool:
        """Did a packet with the report ``key`` leave without an answer? Then the
        hub may have it, also when it is no longer tried (until it is confirmed)."""
        with self._lock:
            return key in self._unanswered

    def report_wait_s(self, key: tuple) -> float:
        """How long a queued Local or D-scan still waits for its turn."""
        return self.collector.report_wait_s(key)

    def _withdraw_queued_locked(self, key: tuple) -> None:
        self._retry_payload = without_scout(self._retry_payload, {key})
        self.collector.withdraw_scout(key)

    def _note_answer(self, payload: dict[str, Any], *, taken: bool, unsure: bool) -> None:
        """Remember the reports whose packet got no answer, or one that does not
        say whether the hub has them."""
        keys = scout_keys(payload)
        with self._lock:
            if taken:
                for key in keys:
                    self._unanswered.pop(key, None)
            elif unsure:
                self._unanswered.update(dict.fromkeys(keys))
                while len(self._unanswered) > _MAX_UNANSWERED:
                    del self._unanswered[next(iter(self._unanswered))]
        if taken and payload.get("intel_report"):
            self.collector.report_arrived()

    def _requeue_scout(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self.collector.requeue_payload(
                without_scout(payload, self._withdrawn) or {}, force_scout=True)

    def status_snapshot(self) -> dict[str, Any]:
        stats_fn = getattr(self.collector, "scout_queue_stats", None)
        if callable(stats_fn):
            col_stats = stats_fn()
        else:
            has_col = bool(self.collector.has_pending_intel_or_episodes())
            col_stats = {
                "intel_count": 1 if has_col else 0,
                "episode_count": 0,
                "intel_cap": 20,
                "episode_cap": 10,
                "intel_full": False,
                "episode_full": False,
                "expired_count": 0,
            }
        with self._lock:
            if not self._enabled:
                state = "disabled"
            elif self._terminal_state:
                state = self._terminal_state
            elif not self._hub_url:
                state = "no_url"
            elif not self._pilot_name:
                state = "no_pilot"
            elif not self._room_code:
                state = "waiting"
            elif self._conflict:
                state = "conflict"
            else:
                state = "linked"
            # (a held packet stays held while it is being sent again)
            held_i, held_e = _count_payload_scout(self._inflight_payload or self._retry_payload)
            pending_i = col_stats["intel_count"] + held_i
            pending_e = col_stats["episode_count"] + held_e
            pending_total = pending_i + pending_e
            snap = {
                "state": state,
                "hub_url": self._hub_url,
                "room_code": self._room_code,
                "pilot_name": self._pilot_name,
                "in_fleet": self._in_fleet,
                "conflict": self._conflict,
                "adaptive_interval_ms": self.adaptive_interval_ms,
                "packets_sent": self.packets_sent,
                "packets_failed": self.packets_failed,
                "scout_delivered_seq": self.scout_delivered_seq,
                "scout_dropped_seq": self._scout_dropped_seq,
                "scout_dropped_reason": self._scout_dropped_reason,
                "scout_expired_count": col_stats["expired_count"] + self._scout_expired_count,
                "scout_pending_intel": pending_i,
                "scout_pending_episodes": pending_e,
                "scout_pending_total": pending_total,
                "scout_intel_full": col_stats["intel_full"],
                "scout_episode_full": col_stats["episode_full"],
                "scout_intel_cap": col_stats["intel_cap"],
                "scout_episode_cap": col_stats["episode_cap"],
                "last_http_status": self.last_http_status,
                "last_error": self.last_error,
                "has_pending_scout": pending_total > 0,
            }
        return snap

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="pilot-beacon"
        )
        self._thread.start()

    def signal_stop(self) -> None:
        """PILOT-11: signal worker loop to stop without blocking."""
        self._stop.set()
        self._wake.set()

    def finish_stop(self, deadline: float) -> None:
        """PILOT-11: join worker until shared monotonic deadline and close session."""
        t = self._thread
        self._thread = None
        if t is not None and t.is_alive():
            rem = max(0.0, float(deadline) - time.monotonic())
            t.join(timeout=rem)
        if t is None or not t.is_alive():
            try:
                self._session.close()
            except Exception:
                pass

    def stop(self, timeout: float = 2.0) -> None:
        self.signal_stop()
        self.finish_stop(time.monotonic() + float(timeout))

    # -- worker -------------------------------------------------------------

    def _emit_status(self, *, state: str | None = None) -> None:
        cb = self._on_status
        if cb is None:
            return
        snap = self.status_snapshot()
        if state is not None:
            snap["state"] = state
        try:
            cb(snap)
        except Exception:
            log.warning("[beacon] on_status callback raised", exc_info=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._wake.clear()
                wait_s = self._step()
                if wait_s > 0.0:
                    self._wake.wait(timeout=wait_s)
            except Exception as exc:
                log.warning("[beacon] worker loop error: %s: %s",
                            type(exc).__name__, exc, exc_info=True)
                self._wake.wait(timeout=2.0)

    def send_once(self, *, force_heartbeat: bool = False) -> int | None:
        """Synchronously attempt one send (used by worker and tests)."""
        try:
            return self._send_once(force_heartbeat=force_heartbeat)
        finally:
            self._clear_inflight()

    def _clear_inflight(self) -> None:
        with self._lock:
            self._inflight_payload = None
            self._withdrawn.clear()

    def _send_once(self, *, force_heartbeat: bool) -> int | None:
        with self._lock:
            enabled = self._enabled
            hub_url = self._hub_url
            room_code = self._room_code
            pilot = self._pilot_name
            req_ch_id = self._fleet_channel_id
            terminal = self._terminal_state
            interval_ms = self.adaptive_interval_ms
            token_key = _token_key(hub_url, room_code, pilot)
            entry = self._beacon_tokens.get(token_key) or {}
            beacon_token = entry.get("token", "")
            claim_nonce = entry.get("nonce", "")
            is_conflict_state = self._conflict
            force_jwt = self._force_send_eve_jwt
            if (not beacon_token or is_conflict_state) and hub_url and room_code and pilot:
                if not claim_nonce:
                    claim_nonce = secrets.token_urlsafe(16)
                    self._beacon_tokens[token_key] = {
                        "token": beacon_token,
                        "nonce": claim_nonce,
                    }
                    self._deleted_token_keys.discard(token_key)
                    self._dirty_token_keys.add(token_key)
                    self._save_token_store_locked()
            jwt_provider = self._eve_jwt_provider
            held_payload = self._inflight_payload = self._retry_payload
            held_created_mono = self._retry_created_mono
            in_fleet_state = self._in_fleet
            accept_messages = self._accept_messages
            ack_ids_to_send = (
                list(self._pending_ack_ids.keys())[:hp.MAX_FC_MESSAGE_ACK_IDS]
                if accept_messages and self._pending_ack_ids
                else []
            )
            role_rev_to_send = self._role_rev
            want_links = bool(self._want_links)
            links_tag_to_send = (self._links_tag or "0") if want_links else ""
            role_ops_to_send = (
                [dict(v) for v in list(self._pending_role_ops.values())[:hp.MAX_ROLE_SIGNUP_OPS]]
                if beacon_token and self._pending_role_ops
                else []
            )
        if not (enabled and hub_url and room_code and pilot) or terminal:
            return None

        if not hp.is_valid_header_code(room_code):
            log.warning("[beacon] refusing to send invalid non-ASCII room code")
            with self._lock:
                self._room_code = ""
                self._terminal_state = "invalid_code"
                self.last_error = "This fleet code format is not valid. Waiting for a valid Fleet MOTD."
                self._retry_payload = None
                self._retry_created_mono = 0.0
                self._conflict = False
                self._in_fleet = None
                self._hub_features = frozenset()
                self._clear_role_state_locked()
                self._clear_links_state_locked()
                cleared_doc_bad = self._clear_doctrine_state_locked()
            self._sync_collector_active(False, clear_now=True)
            if cleared_doc_bad:
                self._emit_doctrine_cleared()
            self._emit_status()
            return 401

        base_payload: dict[str, Any] | None = None
        send_payload: dict[str, Any] | None = None
        attempt_created_mono = 0.0
        if held_payload is not None:
            if held_payload.get("code") == room_code:
                exp: list[int] = []
                prepared = _prepare_retry_payload(held_payload, held_created_mono, expired_out=exp)
                if exp:
                    with self._lock:
                        self._scout_expired_count += sum(exp)
                if prepared is not None:
                    base_payload = held_payload
                    send_payload = prepared
                    attempt_created_mono = held_created_mono
            if send_payload is None:
                with self._lock:
                    if self._retry_payload is held_payload:
                        self._retry_payload = None
                        self._retry_created_mono = 0.0

        if send_payload is None:
            with self._lock:        # a report is never out of sight in between
                if in_fleet_state is not True:
                    fresh = self.collector.pop_payload(
                        code=room_code,
                        pilot=pilot,
                        client_ver=self.client_ver,
                        window_ms=interval_ms,
                        force_heartbeat=force_heartbeat,
                        heartbeat_only=True,
                        discard_ephemeral=(in_fleet_state is False),
                        allow_scout_intel=False,
                    )
                else:
                    fresh = self.collector.pop_payload(
                        code=room_code,
                        pilot=pilot,
                        client_ver=self.client_ver,
                        window_ms=interval_ms,
                        force_heartbeat=force_heartbeat,
                        heartbeat_only=False,
                        allow_scout_intel=True,
                    )
                self._inflight_payload = fresh
            if fresh is None:
                return None
            base_payload = fresh
            send_payload = fresh
            attempt_created_mono = time.monotonic()

        wire_payload = send_payload
        if (accept_messages and ack_ids_to_send) or role_ops_to_send:
            wire_payload = dict(send_payload)
            if accept_messages and ack_ids_to_send:
                wire_payload["ack_msg_ids"] = ack_ids_to_send
            if role_ops_to_send:
                wire_payload["role_signups"] = role_ops_to_send

        body = hp.encode_ingest_gzip(wire_payload)
        if len(body) > hp.MAX_INGEST_BYTES:
            log.warning("[beacon] gzipped payload exceeded %d bytes (%d); dropping",
                        hp.MAX_INGEST_BYTES, len(body))
            with self._lock:
                self._retry_payload = None
                self._retry_created_mono = 0.0
                self.packets_failed += 1
                self.last_error = "Update packet was too large and was skipped."
                self.last_http_status = 413
            self._emit_status()
            return 413

        url = f"{hub_url}/v1/ingest"
        headers = {
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
            "X-FCT-Code": room_code,
        }
        if beacon_token:
            headers["X-FCT-Beacon-Token"] = beacon_token
        if accept_messages:
            headers[hp.ACCEPT_MESSAGES_HEADER] = "1"
        headers[hp.ACCEPT_ROLES_HEADER] = "1"
        headers[hp.ACCEPT_INTEL_ACKS_HEADER] = "1"
        headers[hp.ROLE_REV_HEADER] = str(role_rev_to_send)
        if want_links and beacon_token:
            headers[hp.LINKS_TAG_HEADER] = links_tag_to_send
        if (not beacon_token or is_conflict_state) and claim_nonce:
            headers["X-FCT-Claim-Nonce"] = claim_nonce
        if jwt_provider is not None and (not beacon_token or is_conflict_state or force_jwt):
            try:
                jwt_val = jwt_provider()
                if isinstance(jwt_val, str):
                    jwt_clean = jwt_val.strip()
                    if _is_valid_eve_jwt(jwt_clean):
                        headers["X-FCT-EVE-JWT"] = jwt_clean
            except Exception:
                log.warning("[beacon] optional EVE login check failed", exc_info=True)
        sent_eve_jwt = "X-FCT-EVE-JWT" in headers

        has_scout_in_flight = _payload_has_scout(send_payload)

        status: int | None = None
        err = ""
        retry_after_s = 0.0
        new_token = ""
        parsed_interval_ms: int | None = None
        parsed_idle_ms: int | None = None
        parsed_features: frozenset[str] = frozenset()
        received_messages: list[dict[str, Any]] = []
        received_role_state: dict[str, Any] | None = None
        received_intel_acks: list[dict[str, str]] = []
        received_links_raw: Any = None
        deliver_links: dict[str, Any] | None = None
        new_doctrine_ver: int | None = None
        cleared_doctrine_resp = False
        transient = False
        is_conflict = False
        in_fleet: bool | None = None
        should_emit = True
        is_success = False
        never_left = False
        try:
            resp = None
            try:
                resp = self._session.post(
                    url,
                    data=body,
                    headers=headers,
                    timeout=(4.0, 8.0),
                    allow_redirects=False,
                    stream=True,
                )
                status = resp.status_code
                resp_headers = resp.headers or {}
                ct_low = str(resp_headers.get("Content-Type") or "").strip().lower()
                has_proto = (
                    resp_headers.get("X-FCT-Proto") is not None
                    or any(str(k).lower() == "x-fct-proto" for k in resp_headers.keys())
                )
                is_valid_200 = (
                    status == 200
                    and ("application/json" in ct_low)
                    and has_proto
                )
                is_success = (status == 204) or is_valid_200
                if is_success:
                    parsed_features = _parse_features_header(resp_headers)
                    raw_interval = resp_headers.get("X-FCT-Interval-Ms")
                    if raw_interval:
                        try:
                            parsed_interval_ms = max(1000, min(10_000, int(raw_interval)))
                        except ValueError:
                            pass
                    raw_dver = resp_headers.get(hp.DOCTRINE_VERSION_HEADER)
                    if raw_dver is not None:
                        try:
                            dver_i = max(0, int(str(raw_dver).strip()))
                            now_dv = time.monotonic()
                            with self._lock:
                                prev_hub_v = self._hub_doctrine_version
                                self._hub_doctrine_version = dver_i
                                if dver_i == 0 and prev_hub_v > 0:
                                    # AP5: Hub restarted or doctrine cleared -> reset & notify.
                                    self._doctrine_fits_version = 0
                                    self._doctrine_retry_at = 0.0
                                    self._doctrine_retry_step = 0
                                    new_doctrine_ver = 0
                                elif dver_i > 0 and dver_i != self._doctrine_fits_version:
                                    # AP4: Retry failed downloads with 15 -> 30 -> 60 s backoff.
                                    if dver_i != prev_hub_v:
                                        self._doctrine_retry_at = 0.0
                                        self._doctrine_retry_step = 0
                                    if now_dv >= self._doctrine_retry_at:
                                        new_doctrine_ver = dver_i
                                        delays = (15.0, 30.0, 60.0)
                                        dly = delays[min(self._doctrine_retry_step, len(delays) - 1)]
                                        self._doctrine_retry_at = now_dv + dly
                                        self._doctrine_retry_step = min(self._doctrine_retry_step + 1, len(delays) - 1)
                        except ValueError:
                            pass
                    if accept_messages:
                        parsed_idle_ms = _clamp_idle_interval_ms(
                            resp_headers.get(hp.IDLE_INTERVAL_HEADER)
                        )
                    raw_in_fleet = resp_headers.get("X-FCT-In-Fleet")
                    if isinstance(raw_in_fleet, str) and raw_in_fleet.strip() == "0":
                        in_fleet = False
                    else:
                        in_fleet = True
                    raw_tok = resp_headers.get("X-FCT-Beacon-Token")
                    if raw_tok and isinstance(raw_tok, str):
                        cand = raw_tok.strip()
                        if _is_valid_beacon_token(cand):
                            new_token = cand
                        else:
                            log.warning("[beacon] ignored malformed client header from hub")
                    if status == 200:
                        received_messages, body_idle_ms, received_role_state = _parse_ingest_json_body(resp)
                        received_intel_acks = list(getattr(resp, "_parsed_intel_acks", ()) or ())
                        received_links_raw = getattr(resp, "_parsed_links", None)
                        if not accept_messages:
                            received_messages = []
                        if parsed_idle_ms is None and body_idle_ms is not None:
                            parsed_idle_ms = body_idle_ms
                elif status == 200:
                    transient = True
                    err = "Hub returned an unexpected response. Retrying shortly."
                    log.warning("[beacon] rejected HTTP 200 without application/json and X-FCT-Proto")
                elif 300 <= status < 400:
                    err = "Hub sent an unexpected redirect. Check the Hub URL in Settings."
                    log.warning("[beacon] hub returned redirect HTTP %d; refusing to follow", status)
                elif status == 403:
                    raw_conflict = str(resp.headers.get("X-FCT-Conflict", "") or "").strip().casefold()
                    detail = _extract_error_detail(resp)
                    detail_low = detail.casefold()
                    if raw_conflict in ("1", "true", "yes") or "conflict" in detail_low or "already sending" in detail_low or "already active" in detail_low:
                        is_conflict = True
                        err = _CONFLICT_MSG
                        log.warning("[beacon] HTTP 403 pilot conflict; holding packet for retry")
                    elif detail and not any(w in detail_low for w in _JARGON_WORDS):
                        err = f"Hub refused the update: {detail}"
                        log.warning("[beacon] HTTP 403 refused: %s", detail)
                    else:
                        err = "Hub refused the update for this pilot. Check Settings or ask your FC."
                        log.warning("[beacon] HTTP 403 refused")
                elif status == 429:
                    transient = True
                    ra = resp.headers.get("Retry-After")
                    if ra:
                        try:
                            retry_after_s = max(1.0, min(60.0, float(ra)))
                        except ValueError:
                            retry_after_s = 5.0
                    else:
                        retry_after_s = 5.0
                    retry_after_s += random.uniform(0.0, min(5.0, retry_after_s))
                    detail = _extract_error_detail(resp)
                    detail_low = detail.casefold()
                    if detail and not any(w in detail_low for w in _JARGON_WORDS):
                        err = f"Rate limited by hub: {detail}"
                    else:
                        err = "Rate limited by hub (e.g., too many new pilots from this IP); retrying shortly."
                    log.warning("[beacon] HTTP 429 rate limited; retry after %.1fs", retry_after_s)
                elif status == 410:
                    err = "This fleet room has closed. Waiting for a new Fleet MOTD."
                    log.warning("[beacon] HTTP 410 room closed")
                elif status == 401:
                    err = "This fleet code was not accepted. Waiting for a valid Fleet MOTD."
                    log.warning("[beacon] HTTP 401 invalid code")
                elif status == 408 or status >= 500:
                    transient = True
                    err = "Hub had a temporary problem. Retrying shortly."
                    log.warning("[beacon] HTTP %d server/timeout error; will retry", status)
                else:
                    detail = _extract_error_detail(resp)
                    detail_low = detail.casefold()
                    if detail and not any(w in detail_low for w in _JARGON_WORDS):
                        err = f"Hub could not accept this update: {detail}"
                    else:
                        err = "Hub could not accept this update. Check Settings or try again."
                    log.warning("[beacon] HTTP %d ingest error", status)
            except requests.RequestException as exc:
                transient = True
                reason = getattr(exc.args[0] if exc.args else None, "reason", None)
                never_left = isinstance(exc, requests.ConnectTimeout) or isinstance(
                    reason, urllib3.exceptions.NewConnectionError)     # no connection at all
                err = "Cannot reach the Hub right now. Retrying shortly."
                log.warning("[beacon] request failed: %s", type(exc).__name__)
            finally:
                if resp is not None:
                    close_fn = getattr(resp, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except Exception:
                            pass

            now = time.monotonic()
            if has_scout_in_flight:
                self._note_answer(send_payload, taken=is_success and in_fleet is True,
                                  unsure=not is_success and not never_left
                                  and status in (None, 200, 408) or (status or 0) >= 500)
            if is_success and any(a.get("status") == "rate_limited" for a in received_intel_acks):
                self.collector.reports_refused()
            closed_code = ""
            invalid_code = ""
            requeue_scout: dict[str, Any] | None = None
            requeue_off_target: dict[str, Any] | None = None
            off_target = False
            emit_off_target = False
            had_retry_scout_on_401 = False
            new_fc_messages: list[dict[str, Any]] = []
            accepted_role_ops: list[tuple[str, int]] = []
            with self._lock:
                self._inspector.append({
                    "utc": _utc_stamp(),
                    "ts": time.time(),
                    "status": status if status is not None else 0,
                    "bytes_gz": len(body),
                    "payload": wire_payload,
                })
                same_target = (
                    self._hub_url == hub_url
                    and self._room_code == room_code
                    and self._pilot_name == pilot
                )
                if not same_target:
                    off_target = True
                    # Target changed while POST was in flight; never clobber the new room.
                    if is_success and new_token:
                        prev_entry = self._beacon_tokens.get(token_key) or {}
                        self._beacon_tokens[token_key] = {
                            "token": new_token,
                            "nonce": prev_entry.get("nonce", claim_nonce),
                        }
                        self._deleted_token_keys.discard(token_key)
                        self._dirty_token_keys.add(token_key)
                        self._save_token_store_locked()
                    elif status == 410:
                        self._clear_token_entry_locked(hub_url, room_code, pilot)
                    if is_success and in_fleet is True:
                        # Old room accepted it -> do NOT requeue (prevents double delivery).
                        if has_scout_in_flight:
                            self.scout_delivered_seq += 1
                            emit_off_target = True
                    elif (
                        has_scout_in_flight
                        and self._enabled
                        and self._hub_url == hub_url
                        and self._pilot_name == pilot
                    ):
                        if bool(req_ch_id) and req_ch_id == self._fleet_channel_id:
                            requeue_off_target = _extract_scout_only(send_payload)
                        else:
                            self._scout_dropped_seq += 1
                            self._scout_dropped_reason = "Unsent scout reports were cleared because you changed fleets."
                            emit_off_target = True
                else:
                    self.last_http_status = status
                    self.last_error = err
                    if is_success:
                        self.packets_sent += 1
                        self._hub_features = parsed_features
                        if parsed_interval_ms is not None:
                            self.adaptive_interval_ms = parsed_interval_ms
                        if parsed_idle_ms is not None:
                            self._idle_interval_override_s = parsed_idle_ms / 1000.0
                        if role_ops_to_send and (in_fleet is True) and ("role_signup" in parsed_features):
                            for op in role_ops_to_send:
                                rk = op["role_key"]
                                op_id = int(op["op_id"])
                                cur_op = self._pending_role_ops.get(rk)
                                if cur_op is not None and int(cur_op.get("op_id") or 0) == op_id:
                                    self._pending_role_ops.pop(rk, None)
                                prev_acc = self._accepted_role_ops.get(rk, 0)
                                if op_id >= prev_acc:
                                    self._accepted_role_ops[rk] = op_id
                                accepted_role_ops.append((rk, op_id))
                        if isinstance(received_role_state, dict):
                            self._role_state = received_role_state
                            raw_rev = received_role_state.get("rev")
                            if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) and raw_rev >= 0:
                                self._role_rev = raw_rev
                            # SYS-11: seed role op counter from hub's highest known op_id.
                            hub_max_op = 0
                            try:
                                hub_max_op = max(hub_max_op, int(received_role_state.get("max_op_id", 0) or 0))
                            except (TypeError, ValueError):
                                pass
                            for r_item in received_role_state.get("my_roles") or ():
                                if isinstance(r_item, dict):
                                    try:
                                        hub_max_op = max(hub_max_op, int(r_item.get("op_id", 0) or 0))
                                    except (TypeError, ValueError):
                                        pass
                            if hub_max_op > self._role_op_seq:
                                self._role_op_seq = hub_max_op
                        if received_links_raw is not None:
                            clean_links_tag = (
                                str(received_links_raw.get("tag") or "").strip()[:hp.MAX_LINKS_TAG_LEN]
                                if isinstance(received_links_raw, dict)
                                and isinstance(received_links_raw.get("tag"), str)
                                else ""
                            )
                            if clean_links_tag:
                                # Keep tag even if payload is unreadable so the hub stops repeating it.
                                self._links_tag = clean_links_tag
                            canon_links = None
                            if isinstance(received_links_raw, dict):
                                try:
                                    import links_ledger as _ll
                                    canon_links = _ll.content_from_dict(received_links_raw)
                                except Exception:
                                    canon_links = None
                            if canon_links is not None and clean_links_tag:
                                self._links_data = {"tag": clean_links_tag, **canon_links}
                                deliver_links = dict(self._links_data)
                            else:
                                log.warning("[beacon] ignored malformed links payload from hub")
                        for ack_id in ack_ids_to_send:
                            self._pending_ack_ids.pop(ack_id, None)
                        if received_messages:
                            for msg in received_messages:
                                mid = int(msg["id"])
                                # Always queue ack even if already seen so hub stops repeating it.
                                self._pending_ack_ids[mid] = now
                                self._pending_ack_ids.move_to_end(mid)
                                while len(self._pending_ack_ids) > hp.MAX_FC_MESSAGE_ACK_IDS:
                                    self._pending_ack_ids.popitem(last=False)
                                if mid not in self._seen_msg_ids:
                                    self._seen_msg_ids[mid] = now
                                    while len(self._seen_msg_ids) > _MAX_SEEN_MSG_IDS:
                                        self._seen_msg_ids.popitem(last=False)
                                    new_fc_messages.append(msg)
                        self._backoff_idx = 0
                        self._last_send_at = now
                        self._next_send_at = now + (self.adaptive_interval_ms / 1000.0)
                        if new_fc_messages:
                            self._next_send_at = min(self._next_send_at, now + 0.1)
                        self._retry_payload = None
                        self._retry_created_mono = 0.0
                        self._conflict = False
                        if force_jwt:
                            self._force_send_eve_jwt = False
                        prev_in_fleet = self._in_fleet
                        self._in_fleet = in_fleet
                        if in_fleet is True and has_scout_in_flight:
                            self.scout_delivered_seq += 1
                        if in_fleet is False:
                            requeue_scout = _extract_scout_only(send_payload)
                        if (
                            prev_in_fleet is not True
                            and in_fleet is True
                            and self.collector.has_activity()
                        ):
                            self._next_send_at = now + 0.1
                        if new_token:
                            prev_entry = self._beacon_tokens.get(token_key) or {}
                            self._beacon_tokens[token_key] = {
                                "token": new_token,
                                "nonce": prev_entry.get("nonce", claim_nonce),
                            }
                            self._deleted_token_keys.discard(token_key)
                            self._dirty_token_keys.add(token_key)
                            self._save_token_store_locked()
                    elif status == 410:
                        self.packets_failed += 1
                        self._terminal_state = "closed"
                        closed_code = self._room_code
                        self._last_closed_channel_id = req_ch_id
                        self._fleet_channel_id = ""
                        self._room_code = ""
                        self._retry_payload = None
                        self._retry_created_mono = 0.0
                        self._conflict = False
                        self._in_fleet = None
                        self._seen_msg_ids.clear()
                        self._pending_ack_ids.clear()
                        self._idle_interval_override_s = None
                        self._hub_features = frozenset()
                        self._clear_role_state_locked()
                        self._clear_links_state_locked()
                        if self._clear_doctrine_state_locked():
                            cleared_doctrine_resp = True
                        self._clear_token_entry_locked(hub_url, room_code, pilot)
                        if has_scout_in_flight:
                            requeue_scout = _extract_scout_only(send_payload)
                    elif status == 401:
                        self.packets_failed += 1
                        self._terminal_state = "invalid_code"
                        invalid_code = self._room_code
                        had_retry_scout_on_401 = _payload_has_scout(self._retry_payload)
                        self._room_code = ""
                        self._retry_payload = None
                        self._retry_created_mono = 0.0
                        self._conflict = False
                        self._in_fleet = None
                        self._seen_msg_ids.clear()
                        self._pending_ack_ids.clear()
                        self._idle_interval_override_s = None
                        self._hub_features = frozenset()
                        self._clear_role_state_locked()
                        self._clear_links_state_locked()
                        if self._clear_doctrine_state_locked():
                            cleared_doctrine_resp = True
                    elif is_conflict:
                        was_conflict = self._conflict
                        sent_nonce = "X-FCT-Claim-Nonce" in headers
                        self.packets_failed += 1
                        self._conflict = True
                        if not (self._beacon_tokens.get(token_key) or {}).get("nonce"):
                            self._beacon_tokens[token_key] = {
                                "token": (self._beacon_tokens.get(token_key) or {}).get("token", beacon_token),
                                "nonce": claim_nonce or secrets.token_urlsafe(16),
                            }
                            self._deleted_token_keys.discard(token_key)
                            self._dirty_token_keys.add(token_key)
                            self._save_token_store_locked()
                        self._retry_payload = without_scout(base_payload, self._withdrawn)
                        self._retry_created_mono = attempt_created_mono
                        if not was_conflict and not sent_nonce:
                            self._next_send_at = now
                        else:
                            self._next_send_at = now + self._conflict_backoff_s
                    elif status == 429:
                        self.packets_failed += 1
                        self._retry_payload = without_scout(base_payload, self._withdrawn)
                        self._retry_created_mono = attempt_created_mono
                        self._next_send_at = now + retry_after_s
                    elif transient:
                        self.packets_failed += 1
                        self._retry_payload = without_scout(base_payload, self._withdrawn)
                        self._retry_created_mono = attempt_created_mono
                        delay = _BACKOFF_STEPS_S[min(self._backoff_idx, len(_BACKOFF_STEPS_S) - 1)]
                        self._backoff_idx = min(self._backoff_idx + 1, len(_BACKOFF_STEPS_S) - 1)
                        jittered = min(10.0, delay * random.uniform(0.85, 1.25))
                        self._next_send_at = now + jittered
                    else:
                        self.packets_failed += 1
                        if status is not None and _payload_has_scout(send_payload):
                            if 300 <= status < 400 or status == 404:
                                requeue_scout = _extract_scout_only(send_payload)
                            elif status in (400, 403, 422):
                                has_non_scout = bool(
                                    send_payload.get("combat_out")
                                    or send_payload.get("combat_in")
                                    or send_payload.get("ewar")
                                    or send_payload.get("events")
                                )
                                if has_non_scout:
                                    requeue_scout = _extract_scout_only(send_payload)
                                else:
                                    self._scout_dropped_seq += 1
                                    self._scout_dropped_reason = "A scout report could not be accepted by the Hub."
                        self._retry_payload = None
                        self._retry_created_mono = 0.0
                        delay = _BACKOFF_STEPS_S[min(self._backoff_idx, len(_BACKOFF_STEPS_S) - 1)]
                        self._backoff_idx = min(self._backoff_idx + 1, len(_BACKOFF_STEPS_S) - 1)
                        self._next_send_at = now + delay

            if off_target:
                if requeue_off_target is not None:
                    self._requeue_scout(requeue_off_target)
                should_emit = emit_off_target
            elif status == 410:
                self._sync_collector_active(False, clear_now=True, keep_scout=True)
                if requeue_scout is not None:
                    self._requeue_scout(requeue_scout)
                cb_closed = self._on_room_closed
                if cb_closed is not None:
                    try:
                        cb_closed(closed_code or room_code)
                    except Exception:
                        log.warning("[beacon] on_room_closed callback raised", exc_info=True)
            else:
                if requeue_scout is not None:
                    self._requeue_scout(requeue_scout)
                if status == 401:
                    had_col_scout = self.collector.has_pending_intel_or_episodes()
                    self._sync_collector_active(False, clear_now=True)
                    if has_scout_in_flight or had_retry_scout_on_401 or had_col_scout:
                        with self._lock:
                            self._scout_dropped_seq += 1
                            self._scout_dropped_reason = (
                                "Unsent scout reports were cleared because the fleet code was not accepted."
                            )
                    cb_invalid = self._on_invalid_code
                    if cb_invalid is not None:
                        try:
                            cb_invalid(invalid_code or room_code)
                        except Exception:
                            log.warning("[beacon] on_invalid_code callback raised", exc_info=True)
        finally:
            self._clear_inflight()

        # The hub took this packet from a pilot on the fleet list: tell the host
        # which reports it carried (also when the room changed meanwhile, as
        # they are not sent again). Before _emit_status, so a host that sees an
        # empty queue already knows what became of its reports.
        if has_scout_in_flight and is_success and in_fleet is True:
            cb_sd = self._on_scout_delivered
            if cb_sd is not None:
                try:
                    cb_sd(_extract_scout_only(send_payload) or {})
                except Exception:
                    log.warning("[beacon] on_scout_delivered callback raised", exc_info=True)

        if new_fc_messages:
            cb_msg = self._on_fc_message
            if cb_msg is not None:
                for msg in new_fc_messages:
                    try:
                        cb_msg(msg)
                    except Exception:
                        log.warning("[beacon] on_fc_message callback raised", exc_info=True)

        if accepted_role_ops and not off_target and is_success:
            cb_acc = self._on_role_ops_accepted
            if cb_acc is not None:
                try:
                    cb_acc(list(accepted_role_ops))
                except Exception:
                    log.warning("[beacon] on_role_ops_accepted callback raised", exc_info=True)

        if isinstance(received_role_state, dict) and not off_target and is_success:
            cb_rs = self._on_role_state
            if cb_rs is not None:
                try:
                    cb_rs(dict(received_role_state))
                except Exception:
                    log.warning("[beacon] on_role_state callback raised", exc_info=True)

        if deliver_links is not None and not off_target and is_success:
            cb_lk = getattr(self, "_on_links", None)
            if cb_lk is not None:
                try:
                    cb_lk(dict(deliver_links))
                except Exception:
                    log.warning("[beacon] on_links callback raised", exc_info=True)

        if received_intel_acks and is_success:      # (they name what was sent: also off target)
            cb_ia = getattr(self, "_on_intel_acks", None)
            if cb_ia is not None:
                try:
                    cb_ia(list(received_intel_acks))
                except Exception:
                    log.warning("[beacon] on_intel_acks callback raised", exc_info=True)

        if new_doctrine_ver is not None and not off_target and is_success:
            cb_dv = getattr(self, "_on_doctrine_version", None)
            if cb_dv is not None:
                try:
                    cb_dv(int(new_doctrine_ver))
                except Exception:
                    log.warning("[beacon] on_doctrine_version callback raised", exc_info=True)

        if cleared_doctrine_resp:
            self._emit_doctrine_cleared()

        if should_emit:
            self._emit_status()
        return status

    def _step(self) -> float:
        now = time.monotonic()
        with self._lock:
            ready = self._is_ready_locked()
            next_at = self._next_send_at
            last_at = self._last_send_at
            interval_s = self.adaptive_interval_ms / 1000.0
            has_retry = self._retry_payload is not None
            in_fleet_state = self._in_fleet
            force_jwt = self._force_send_eve_jwt
            has_pending_acks = bool(self._accept_messages and self._pending_ack_ids)
            has_pending_roles = bool(self._pending_role_ops)
            effective_heartbeat_s = (
                self._idle_interval_override_s
                if (self._accept_messages and self._idle_interval_override_s is not None)
                else self.heartbeat_interval_s
            )

        if not ready:
            return 1.0

        if now < next_at:
            return min(next_at - now, 1.0)

        # S34/S16: until confirmed on roster, do NOT treat held scout intel as
        # sendable activity (allow_scout_intel=False); only send periodic
        # heartbeats so X-FCT-In-Fleet: 1 can confirm and unlock fast-drain.
        if in_fleet_state is not True:
            has_activity = has_retry
        else:
            has_activity = has_retry or self.collector.has_activity()
        due_heartbeat = (
            force_jwt
            or has_pending_acks
            or has_pending_roles
            or (last_at <= 0.0)
            or ((now - last_at) >= effective_heartbeat_s)
        )
        if not has_activity and not due_heartbeat:
            return min(0.5, max(0.1, effective_heartbeat_s - (now - last_at)))

        status = self.send_once(force_heartbeat=not has_activity and due_heartbeat)
        # P6/S16: fast-drain queued intel/episodes once confirmed on roster.
        if (
            ((status == 204) or (self._accept_messages and status == 200))
            and self._in_fleet is True
            and self.collector.has_scout_due()
        ):
            with self._lock:
                self._next_send_at = time.monotonic() + 0.1
            return 0.1
        with self._lock:
            wait = max(0.0, self._next_send_at - time.monotonic())
        return min(wait if wait > 0.0 else interval_s, 1.0)
