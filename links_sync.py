"""Hub synchronization controller for the shared command-burst links list (L2).

Pure Python (no Tk): drives ``GET/POST /fc/v1/rooms/{id}/links`` on background
workers (or synchronously via an injected runner in tests) following section 7
of the shared links ledger spec.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable

import hub_client
import hub_protocol
import links_ledger

log = logging.getLogger(__name__)

SEND_DEBOUNCE_S = 1.5
FETCH_MIN_INTERVAL_S = 2.0
ERROR_BACKOFF_S = 5.0


def _trim_pilots_to_limit(
    fleet: int,
    since: int,
    upto: int,
    pilots: list[list[Any]],
    base_tag: str,
) -> tuple[list[list[Any]], bool]:
    """Ensure pilots <= MAX_LINKS_PILOTS and wire JSON <= MAX_LINKS_BODY_BYTES."""
    rows = sorted(
        [[str(n).strip(), int(m)] for n, m in pilots],
        key=lambda r: (r[0].casefold(), r[0]),
    )
    trimmed = False
    if len(rows) > hub_protocol.MAX_LINKS_PILOTS:
        rows = rows[: hub_protocol.MAX_LINKS_PILOTS]
        trimmed = True
    while rows:
        payload = {
            "base_tag": base_tag,
            "fleet": int(fleet),
            "since": int(since),
            "upto": int(upto),
            "pilots": rows,
        }
        # Match requests' default json.dumps(body) wire bytes (spaces + ASCII escapes).
        size = len(
            json.dumps(
                payload,
                ensure_ascii=True,
                allow_nan=False,
            ).encode("utf-8")
        )
        # Also leave headroom for the hub-added {"tag":"12hexchars",...} envelope.
        envelope_size = len(
            json.dumps(
                {
                    "tag": "0" * 12,
                    "fleet": int(fleet),
                    "since": int(since),
                    "upto": int(upto),
                    "pilots": rows,
                },
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        spaced_envelope_size = len(
            json.dumps(
                {
                    "tag": "0" * 12,
                    "fleet": int(fleet),
                    "since": int(since),
                    "upto": int(upto),
                    "pilots": rows,
                },
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
        )
        if max(size, envelope_size, spaced_envelope_size) <= hub_protocol.MAX_LINKS_BODY_BYTES:
            break
        rows.pop()
        trimmed = True
    return rows, trimmed


_content_from_dict = links_ledger.content_from_dict


class LinksSyncController:
    """Thread-safe Section-7 sync state machine for one FCTool instance."""

    def __init__(
        self,
        ledger: links_ledger.LinksLedger,
        client: Any,
        *,
        on_changed: Callable[[], None] | None = None,
        clock_mono: Callable[[], float] = time.monotonic,
        async_dispatch: bool = True,
        send_debounce_s: float = SEND_DEBOUNCE_S,
        fetch_min_interval_s: float = FETCH_MIN_INTERVAL_S,
        error_backoff_s: float = ERROR_BACKOFF_S,
    ) -> None:
        self._ledger = ledger
        self._client = client
        self._on_changed = on_changed
        self._clock_mono = clock_mono
        self._async_dispatch = bool(async_dispatch)
        self._send_debounce_s = max(0.0, float(send_debounce_s))
        self._fetch_min_interval_s = max(0.0, float(fetch_min_interval_s))
        self._error_backoff_s = max(0.0, float(error_backoff_s))

        self._lock = threading.Lock()
        self._room_id: str = ""
        self._fleet_id: int | None = None
        self._is_writer: bool = False
        self._supports_links: bool = False
        self._token_override: str = ""
        self._last_snapshot_tag: str = ""

        # In-memory hub mirror state (NOT persisted).
        self._hub_content: dict[str, Any] | None = None
        self._last_sent_content: dict[str, Any] | None = None
        self._last_sent_open_removals: dict[str, int] = {}
        self._need_fetch_before_send: bool = False
        self._pending_send_at: float | None = None
        self._send_timer: threading.Timer | None = None
        self._last_fetch_at: float = -1e9
        self._next_retry_at: float = 0.0
        self._inflight_fetch: bool = False
        self._inflight_send: bool = False
        self._stopped_for_room_rights: bool = False
        self._wait_for_next_change: bool = False
        self._logged_4xx: bool = False
        self._logged_trim: bool = False
        self._mismatch_fleets: set[int] = set()
        self._logged_mismatch_pairs: set[tuple[int, int]] = set()
        self._generation: int = 0
        self._closed: bool = False

    # ── Helpers ────────────────────────────────────────────────────────────

    def _cancel_timer_locked(self) -> None:
        timer = self._send_timer
        self._send_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _reset_room_runtime_locked(self) -> None:
        self._cancel_timer_locked()
        self._generation += 1
        self._hub_content = None
        self._last_sent_content = None
        self._last_sent_open_removals = {}
        self._need_fetch_before_send = False
        self._pending_send_at = None
        self._last_fetch_at = -1e9
        self._next_retry_at = 0.0
        self._inflight_fetch = False
        self._inflight_send = False
        self._stopped_for_room_rights = False
        self._wait_for_next_change = False
        self._logged_4xx = False
        self._logged_trim = False
        self._last_snapshot_tag = ""

    def _notify_changed(self) -> None:
        cb = self._on_changed
        if callable(cb):
            try:
                cb()
            except Exception:
                log.debug("[LinksSync] on_changed callback failed", exc_info=True)

    # ── Fleet channel ID mismatch guard ────────────────────────────────────

    def note_fleet_channel_check(
        self,
        esi_fleet_id: int | str | None,
        chat_channel_id: str | int | None,
        *,
        same_character: bool = True,
    ) -> bool:
        """Compare ESI fleet ID with the chat channel number.

        When they differ for the same character, disables hub links sync and room
        display for that fleet (own chat lines stay untouched) and logs once.
        Returns True if the fleet is currently mismatched.
        """
        esi_id = links_ledger.parse_fleet_channel_id(esi_fleet_id)
        chan_id = links_ledger.parse_fleet_channel_id(chat_channel_id)
        if esi_id is None or chan_id is None:
            return False
        if esi_id == chan_id:
            with self._lock:
                was_bad = esi_id in self._mismatch_fleets
                self._mismatch_fleets.discard(esi_id)
            if was_bad:
                self._ledger.set_room_fleet_blocked(esi_id, False)
            return False
        if not same_character:
            return False
        should_log = False
        with self._lock:
            self._mismatch_fleets.add(esi_id)
            pair = (esi_id, chan_id)
            if pair not in self._logged_mismatch_pairs:
                self._logged_mismatch_pairs.add(pair)
                should_log = True
            if self._fleet_id == esi_id:
                self._cancel_timer_locked()
                self._pending_send_at = None
        if should_log:
            log.warning(
                "[LinksSync] Hub links disabled for fleet %s: chat channel %s differs from ESI fleet ID",
                esi_id,
                chan_id,
            )
        if self._ledger.set_room_fleet_blocked(esi_id, True):
            self._notify_changed()
        return True

    def is_fleet_mismatched(self, fleet_id: int | str | None) -> bool:
        fid = links_ledger.parse_fleet_channel_id(fleet_id)
        if fid is None:
            return False
        with self._lock:
            return fid in self._mismatch_fleets

    # ── Lifecycle & snapshot entry points ──────────────────────────────────

    def update_token_override(self, token_override: str) -> None:
        """Update cached bearer token for an open room (no-op if no room is set)."""
        with self._lock:
            if not self._room_id:
                return
            self._token_override = str(token_override or "")

    def clear_room(self) -> None:
        with self._lock:
            self._room_id = ""
            self._fleet_id = None
            self._is_writer = False
            self._supports_links = False
            self._token_override = ""
            self._reset_room_runtime_locked()
        if self._ledger.set_room_fleet(None, is_writer=False):
            self._notify_changed()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._reset_room_runtime_locked()

    def on_local_change(self) -> None:
        """Called after local record/remove/reset/leaver change."""
        with self._lock:
            if (
                self._closed
                or not self._room_id
                or not self._fleet_id
                or not self._supports_links
                or not self._is_writer
                or self._stopped_for_room_rights
                or self._fleet_id in self._mismatch_fleets
            ):
                return
            self._wait_for_next_change = False
            self._schedule_send_locked(float(self._clock_mono()))

    def on_viewer_reset(self) -> None:
        """Viewer reset (↻): clear own lines and re-fetch FC's list."""
        with self._lock:
            rid = self._room_id
            fid = self._fleet_id
            tok = self._token_override
            supports = self._supports_links
            gen = self._generation
            blocked = bool(fid is not None and fid in self._mismatch_fleets)
        if self._ledger.viewer_reset(fid):
            self._notify_changed()
        if not rid or not fid or not supports or blocked:
            return
        with self._lock:
            self._hub_content = None
            self._last_fetch_at = float(self._clock_mono())
            if self._inflight_fetch:
                return
            self._inflight_fetch = True
        self._dispatch_fetch(gen, rid, fid, tok, force_recheck=False)

    def on_snapshot(
        self,
        *,
        room_id: str,
        fleet_id: int | str | None,
        links_tag: str | None,
        is_writer: bool,
        supports_links: bool,
        token_override: str = "",
    ) -> None:
        """Evaluate Section-7 'On every snapshot' rule."""
        rid = str(room_id or "").strip()
        fid = links_ledger.parse_fleet_channel_id(fleet_id)
        snap_tag = str(links_tag or "").strip()
        now = float(self._clock_mono())

        if not rid or not supports_links or fid is None:
            with self._lock:
                had_room = bool(self._room_id)
                if had_room:
                    self._room_id = ""
                    self._fleet_id = None
                    self._is_writer = False
                    self._supports_links = False
                    self._token_override = ""
                    self._reset_room_runtime_locked()
            if had_room and self._ledger.set_room_fleet(None, is_writer=False):
                self._notify_changed()
            return

        lost_writer_fid: int | None = None
        gained_writer = False
        room_changed = False
        fetch_args: tuple[int, str, int, str, bool] | None = None

        with self._lock:
            if self._closed:
                return
            if rid != self._room_id or fid != self._fleet_id or not self._supports_links:
                room_changed = True
                self._reset_room_runtime_locked()
                self._room_id = rid
                self._fleet_id = fid
                self._supports_links = True
                self._is_writer = bool(is_writer)
                self._token_override = str(token_override or "")
            else:
                self._token_override = str(token_override or "")
                prev_writer = self._is_writer
                self._is_writer = bool(is_writer)
                if prev_writer and not is_writer:
                    lost_writer_fid = fid
                    self._cancel_timer_locked()
                    self._pending_send_at = None
                    self._hub_content = None
                    self._last_sent_content = None
                    self._last_sent_open_removals = {}
                    self._need_fetch_before_send = False
                    self._stopped_for_room_rights = False
                    self._wait_for_next_change = False
                elif not prev_writer and is_writer:
                    gained_writer = True
                    self._stopped_for_room_rights = False
                    self._wait_for_next_change = False

            self._last_snapshot_tag = snap_tag
            if fid in self._mismatch_fleets:
                return

        if lost_writer_fid is not None:
            if self._ledger.on_lost_writer(lost_writer_fid):
                self._notify_changed()
        if self._ledger.set_room_fleet(fid, is_writer=bool(is_writer)):
            self._notify_changed()

        state = self._ledger.get_sync_state(fid, rid)
        synced_tag = str(state["synced_tag"] or "")
        confirmed_vis = False
        if (
            snap_tag
            and snap_tag == synced_tag
            and not state["has_hub_list"]
            and lost_writer_fid is None
        ):
            confirmed_vis = self._ledger.confirm_hub_list(fid, room_id=rid, tag=snap_tag)
            if confirmed_vis:
                state = self._ledger.get_sync_state(fid, rid)
        if confirmed_vis:
            self._notify_changed()

        with self._lock:
            if self._closed or self._room_id != rid or self._fleet_id != fid:
                return
            gen = self._generation
            tok = self._token_override

            # Force fetch if tag differs, we lost writer (must reload FC list),
            # or a previous send had no answer (status == 0).
            must_fetch = (
                snap_tag != synced_tag
                or self._need_fetch_before_send
                or lost_writer_fid is not None
            )
            if must_fetch:
                if (
                    not self._inflight_fetch
                    and now >= self._next_retry_at
                    and (now - self._last_fetch_at) >= self._fetch_min_interval_s
                ):
                    self._inflight_fetch = True
                    self._last_fetch_at = now
                    fetch_args = (gen, rid, fid, tok, False)
            else:
                if self._should_send_locked(state, is_writer=bool(is_writer)):
                    self._schedule_send_locked(now)
                elif gained_writer and self._pending_send_at is None:
                    if self._should_send_locked(state, is_writer=True):
                        self._schedule_send_locked(now)

        if fetch_args is not None:
            self._dispatch_fetch(
                fetch_args[0],
                fetch_args[1],
                fetch_args[2],
                fetch_args[3],
                force_recheck=fetch_args[4],
            )
        elif not self._async_dispatch:
            self.poll_due()

    def poll_due(self) -> None:
        """Run a scheduled send immediately if its debounce deadline elapsed (tests/sync mode)."""
        send_args: tuple[int, str, int, str] | None = None
        now = float(self._clock_mono())
        with self._lock:
            if (
                self._closed
                or not self._room_id
                or not self._fleet_id
                or not self._supports_links
                or not self._is_writer
                or self._stopped_for_room_rights
                or self._wait_for_next_change
                or self._need_fetch_before_send
                or self._inflight_send
                or self._inflight_fetch
                or self._fleet_id in self._mismatch_fleets
            ):
                return
            if self._pending_send_at is None or now < self._pending_send_at:
                return
            if now < self._next_retry_at:
                return
            self._pending_send_at = None
            self._cancel_timer_locked()
            self._inflight_send = True
            send_args = (self._generation, self._room_id, self._fleet_id, self._token_override)
        if send_args is not None:
            self._run_send(*send_args)

    # ── Internal decision helpers ──────────────────────────────────────────

    def _should_send_locked(self, state: dict[str, Any], *, is_writer: bool) -> bool:
        if (
            not is_writer
            or self._stopped_for_room_rights
            or self._wait_for_next_change
            or self._need_fetch_before_send
        ):
            return False
        if not (state["has_chat_read"] or state["has_hub_list"]):
            return False
        if state["log_read_pending"]:
            return False
        synced_tag = str(state["synced_tag"] or "")
        pilots = state["combined_pilots"]
        open_rems = state["open_removals"]
        if not pilots and not open_rems and synced_tag == "":
            return False
        if open_rems:
            return True
        if self._hub_content is None:
            return True
        hub_pilots = self._hub_content.get("pilots")
        if pilots == hub_pilots:
            return False
        if self._fleet_id is not None:
            cut_pilots, _ = _trim_pilots_to_limit(
                self._fleet_id,
                int(state["since"]),
                int(state["upto"]),
                pilots,
                synced_tag,
            )
            return cut_pilots != hub_pilots
        return True

    def _schedule_send_locked(self, now: float) -> None:
        if self._inflight_send or self._wait_for_next_change or self._stopped_for_room_rights:
            return
        deadline = max(now + self._send_debounce_s, self._next_retry_at)
        if self._pending_send_at is not None:
            return
        self._pending_send_at = deadline
        if self._async_dispatch:
            delay = max(0.0, deadline - now)
            gen = self._generation
            rid = self._room_id
            fid = self._fleet_id
            tok = self._token_override

            def _fire() -> None:
                with self._lock:
                    if (
                        self._closed
                        or gen != self._generation
                        or self._room_id != rid
                        or self._fleet_id != fid
                        or not self._is_writer
                        or self._stopped_for_room_rights
                        or self._wait_for_next_change
                        or self._need_fetch_before_send
                        or self._inflight_send
                        or self._inflight_fetch
                        or fid is None
                        or fid in self._mismatch_fleets
                    ):
                        self._pending_send_at = None
                        self._send_timer = None
                        return
                    self._pending_send_at = None
                    self._send_timer = None
                    self._inflight_send = True
                self._run_send(gen, rid, fid, tok)

            timer = threading.Timer(delay, _fire)
            timer.daemon = True
            self._send_timer = timer
            timer.start()

    def _dispatch_fetch(
        self,
        gen: int,
        rid: str,
        fid: int,
        tok: str,
        *,
        force_recheck: bool,
    ) -> None:
        if self._async_dispatch:
            threading.Thread(
                target=self._run_fetch,
                args=(gen, rid, fid, tok, force_recheck),
                daemon=True,
                name="hub-links-fetch",
            ).start()
        else:
            self._run_fetch(gen, rid, fid, tok, force_recheck)

    # ── Network workers ────────────────────────────────────────────────────

    def _run_fetch(
        self,
        gen: int,
        rid: str,
        fid: int,
        tok: str,
        force_recheck: bool,
    ) -> None:
        err: hub_client.HubClientError | None = None
        data: dict[str, Any] | None = None
        try:
            res = self._client.get_links(rid, token_override=tok)
            data = res if isinstance(res, dict) else None
        except hub_client.HubClientError as exc:
            err = exc
        except Exception as exc:
            err = hub_client.HubClientError(0, str(exc))

        now = float(self._clock_mono())
        notify = False
        retry_send_args: tuple[int, str, int, str] | None = None

        with self._lock:
            if gen != self._generation:
                return
            self._inflight_fetch = False
            if self._closed or self._room_id != rid or self._fleet_id != fid:
                return
            if err is not None:
                if err.status in (403, 404):
                    self._stopped_for_room_rights = True
                else:
                    backoff = err.retry_after_s or self._error_backoff_s
                    self._next_retry_at = max(self._next_retry_at, now + max(self._error_backoff_s, backoff))
                return
            is_writer = self._is_writer
            last_sent = self._last_sent_content
            last_sent_rems = dict(self._last_sent_open_removals)
            self._need_fetch_before_send = False

        if data is None:
            return
        fetched_tag = str(data.get("tag") or "").strip()
        state = self._ledger.get_sync_state(fid, rid)
        synced_tag = str(state["synced_tag"] or "")

        if fetched_tag == synced_tag and synced_tag != "":
            # Snapshot was stale; nothing changed.
            with self._lock:
                if gen == self._generation and self._hub_content is None:
                    content = _content_from_dict(data)
                    if content is not None:
                        self._hub_content = content
        elif fetched_tag == "":
            # Hub has no list for this room.
            self._ledger.clear_hub_list_empty(fid, room_id=rid)
            with self._lock:
                if gen != self._generation:
                    return
                self._hub_content = {
                    "fleet": fid,
                    "since": 0,
                    "upto": 0,
                    "pilots": [],
                }
                self._last_sent_content = None
                self._last_sent_open_removals = {}
                state_after = self._ledger.get_sync_state(fid, rid)
                if self._should_send_locked(state_after, is_writer=is_writer):
                    if force_recheck and not self._inflight_send:
                        self._inflight_send = True
                        retry_send_args = (gen, rid, fid, tok)
                    else:
                        self._schedule_send_locked(now)
        else:
            fetched_content = _content_from_dict(data)
            if fetched_content is None:
                return
            if last_sent is not None and fetched_content == last_sent:
                # Our POST arrived; only the reply was lost.
                self._ledger.mark_sent(
                    fid,
                    room_id=rid,
                    tag=fetched_tag,
                    sent_open_removals=last_sent_rems,
                )
                with self._lock:
                    if gen != self._generation:
                        return
                    self._hub_content = fetched_content
                    self._last_sent_content = None
                    self._last_sent_open_removals = {}
                    state_after = self._ledger.get_sync_state(fid, rid)
                    if self._should_send_locked(state_after, is_writer=is_writer):
                        self._schedule_send_locked(now)
            else:
                # Another writer's list: take over while keeping own lines & open removals.
                notify = self._ledger.take_over_hub_list(
                    fid,
                    room_id=rid,
                    tag=fetched_tag,
                    since=fetched_content["since"],
                    upto=fetched_content["upto"],
                    pilots=fetched_content["pilots"],
                    is_writer=is_writer,
                )
                with self._lock:
                    if gen != self._generation:
                        return
                    self._hub_content = fetched_content
                    self._last_sent_content = None
                    self._last_sent_open_removals = {}
                    state_after = self._ledger.get_sync_state(fid, rid)
                    if self._should_send_locked(state_after, is_writer=is_writer):
                        if force_recheck and not self._inflight_send:
                            self._inflight_send = True
                            retry_send_args = (gen, rid, fid, tok)
                        else:
                            self._schedule_send_locked(now)

        if notify:
            self._notify_changed()
        if retry_send_args is not None:
            self._run_send(*retry_send_args)

    def _run_send(self, gen: int, rid: str, fid: int, tok: str) -> None:
        state = self._ledger.get_sync_state(fid, rid)
        with self._lock:
            if (
                gen != self._generation
                or self._closed
                or self._room_id != rid
                or self._fleet_id != fid
                or not self._is_writer
                or self._stopped_for_room_rights
                or fid in self._mismatch_fleets
            ):
                self._inflight_send = False
                return
            if not self._should_send_locked(state, is_writer=True):
                self._inflight_send = False
                return
        state = self._ledger.prepare_send_state(fid, rid)
        with self._lock:
            if (
                gen != self._generation
                or self._closed
                or self._room_id != rid
                or self._fleet_id != fid
                or not self._is_writer
                or self._stopped_for_room_rights
                or fid in self._mismatch_fleets
            ):
                self._inflight_send = False
                return
            base_tag = str(state["synced_tag"] or "")
            pilots_raw = state["combined_pilots"]
            since = int(state["since"])
            upto = int(state["upto"])
            sent_rems = dict(state["open_removals"])

        pilots, trimmed = _trim_pilots_to_limit(fid, since, upto, pilots_raw, base_tag)
        if trimmed:
            should_log_trim = False
            with self._lock:
                if not self._logged_trim:
                    self._logged_trim = True
                    should_log_trim = True
            if should_log_trim:
                log.warning("[LinksSync] Trimmed links list to hub size/pilot limit")

        content = hub_protocol.canonical_links_content(fid, since, upto, pilots)
        payload = {"base_tag": base_tag, **content}
        with self._lock:
            if gen != self._generation:
                self._inflight_send = False
                return
            self._last_sent_content = content
            self._last_sent_open_removals = dict(sent_rems)

        err: hub_client.HubClientError | None = None
        resp: dict[str, Any] | None = None
        try:
            out = self._client.post_links(rid, payload, token_override=tok)
            resp = out if isinstance(out, dict) else {}
        except hub_client.HubClientError as exc:
            err = exc
        except Exception as exc:
            err = hub_client.HubClientError(0, str(exc))

        now = float(self._clock_mono())
        trigger_conflict_fetch = False

        with self._lock:
            if gen != self._generation:
                return
            self._inflight_send = False
            if self._closed or self._room_id != rid or self._fleet_id != fid:
                return
            if err is None:
                new_tag = str((resp or {}).get("tag") or "").strip()
                self._hub_content = content
                self._last_sent_content = None
                self._last_sent_open_removals = {}
                self._logged_4xx = False
                self._wait_for_next_change = False
                self._need_fetch_before_send = False
            else:
                sc = int(err.status)
                code = str(err.code or "")
                if sc == 409 and code == "links_conflict":
                    self._last_sent_content = None
                    self._last_sent_open_removals = {}
                    if not self._inflight_fetch:
                        self._inflight_fetch = True
                        self._last_fetch_at = now
                        trigger_conflict_fetch = True
                elif (sc == 409 and code == "links_fleet_mismatch") or sc in (403, 404):
                    self._stopped_for_room_rights = True
                    self._last_sent_content = None
                    self._last_sent_open_removals = {}
                elif sc in (413, 422):
                    self._wait_for_next_change = True
                    self._last_sent_content = None
                    self._last_sent_open_removals = {}
                    if not self._logged_4xx:
                        self._logged_4xx = True
                        log.warning("[LinksSync] Hub rejected links update (%s): %s", sc, err.detail)
                elif sc == 0:
                    self._need_fetch_before_send = True
                    self._next_retry_at = max(self._next_retry_at, now + self._error_backoff_s)
                else:
                    # 429 or 5xx
                    backoff = err.retry_after_s or self._error_backoff_s
                    self._next_retry_at = max(self._next_retry_at, now + max(self._error_backoff_s, backoff))
                    self._last_sent_content = None
                    self._last_sent_open_removals = {}
                new_tag = ""

        if err is None and new_tag:
            self._ledger.mark_sent(
                fid,
                room_id=rid,
                tag=new_tag,
                sent_open_removals=sent_rems,
            )
            # Re-check in case another local change arrived while this POST was in flight.
            state_after = self._ledger.get_sync_state(fid, rid)
            with self._lock:
                if gen == self._generation and self._should_send_locked(state_after, is_writer=self._is_writer):
                    self._schedule_send_locked(now)
        elif trigger_conflict_fetch:
            self._dispatch_fetch(gen, rid, fid, tok, force_recheck=True)
