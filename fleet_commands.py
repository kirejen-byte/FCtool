"""Pure, Tk-free fleet-command validator, MOTD override tracker, and executor (B1).

Executes co-FC fleet commands received through FCToolHub strictly one at a
time on the boss FC's PC, using injected EVE/session/callback adapters so all
tests run against a fake EVE with zero network calls and zero Tk imports.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
import math
import queue
import threading
import time
from typing import Any, Callable, Iterator

import fleet_esi
import hub_protocol
import kick_pods
import rate_limiter

MAX_DONE_CMDS = hub_protocol.MAX_FLEET_DONE_CMDS
REFRESH_MIN_INTERVAL_S = 6.0
POST_CHANGE_REFRESH_DELAY_S = 6.0

_WING_SQUAD_ACTIONS = frozenset(
    {
        "create_wing",
        "rename_wing",
        "delete_wing",
        "create_squad",
        "rename_squad",
        "delete_squad",
    }
)
_SORT_STRUCTURE_ACTIONS = frozenset({"move_member"}) | _WING_SQUAD_ACTIONS
_ESI_WRITE_ACTIONS = frozenset(
    {
        "refresh_fleet",
        "kick_member",
        "kick_pods",
        "move_member",
        "set_free_move",
        "set_motd",
    }
) | _WING_SQUAD_ACTIONS
_POST_CHANGE_REFRESH_ACTIONS = frozenset(
    {
        "kick_member",
        "kick_pods",
        "move_member",
        "set_free_move",
        "set_motd",
    }
) | _WING_SQUAD_ACTIONS

_active_may_act_tls = threading.local()


def current_may_act_fn() -> Callable[[], tuple[bool, str, int | None, dict[str, str]]] | None:
    """Return the active executor's ``_may_act`` callback bound on this thread."""
    return getattr(_active_may_act_tls, "fn", None)


@contextmanager
def _bind_may_act(
    fn: Callable[[], tuple[bool, str, int | None, dict[str, str]]],
) -> Iterator[None]:
    prev = getattr(_active_may_act_tls, "fn", None)
    _active_may_act_tls.fn = fn
    try:
        yield
    finally:
        _active_may_act_tls.fn = prev


class _CommandAbortedError(fleet_esi.FleetESIError):
    """Raised before an EVE request when ``_may_act`` denies continuing."""

    def __init__(
        self,
        reason: str,
        *,
        esi_status: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__("aborted", status=esi_status, detail=reason)
        self.headers = dict(headers or {})


class _KickPodsStopped(Exception):
    """Raised before a kick_pods EVE read/delete when ``_may_act`` denies continuing."""

    def __init__(
        self,
        reason: str,
        *,
        esi_status: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.esi_status = esi_status
        self.headers = dict(headers or {})


class _GuardedSession:
    """Thin session wrapper that enforces ``may_act_fn`` before every EVE request."""

    def __init__(
        self,
        inner: Any,
        may_act_fn: Callable[[], tuple[bool, str, int | None, dict[str, str]]],
    ) -> None:
        self._inner = inner
        self._may_act_fn = may_act_fn

    @property
    def last_headers(self) -> Any:
        return getattr(self._inner, "last_headers", {})

    def request(self, method: str, path: str, json: Any = None) -> Any:
        ok, msg, status, hdrs = self._may_act_fn()
        if not ok:
            raise _CommandAbortedError(msg, esi_status=status, headers=hdrs)
        return self._inner.request(method, path, json=json)


class _GuardedKickAuth:
    """Thin auth wrapper for ``kick_pods.kick_confirmed`` enforcing ``may_act_fn``."""

    def __init__(
        self,
        inner: Any,
        may_act_fn: Callable[[], tuple[bool, str, int | None, dict[str, str]]],
    ) -> None:
        self._inner = inner
        self._may_act_fn = may_act_fn
        self.kicked_count = 0

    def _check(self) -> None:
        ok, msg, status, hdrs = self._may_act_fn()
        if not ok:
            raise _KickPodsStopped(msg, esi_status=status, headers=hdrs)

    def get_fleet_members(self, fleet_id: Any = None) -> Any:
        self._check()
        return self._inner.get_fleet_members(fleet_id=fleet_id)

    def get_fleet_members_ex(self, fleet_id: Any = None) -> Any:
        self._check()
        return self._inner.get_fleet_members_ex(fleet_id=fleet_id)

    def esi_delete(self, path: str) -> bool:
        self._check()
        ok = bool(self._inner.esi_delete(path))
        if ok:
            self.kicked_count += 1
        return ok

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@dataclass
class CommandResult:
    ok: bool
    reason: str = ""
    esi_status: int | None = None
    headers: dict[str, str] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "reason": hub_protocol.sanitize_text(
                self.reason,
                hub_protocol.MAX_FLEET_CMD_REASON_LEN,
                allow_newline=False,
            ),
            "esi_status": (
                int(self.esi_status)
                if isinstance(self.esi_status, int) and not isinstance(self.esi_status, bool)
                else None
            ),
            "headers": hub_protocol.filter_fleet_cmd_headers(self.headers),
            "data": dict(self.data or {}),
        }


def extract_retry_headers(session: Any) -> dict[str, str]:
    """Extract allowlisted rate-limit/retry headers from ``session.last_headers``."""
    raw = getattr(session, "last_headers", None)
    return hub_protocol.filter_fleet_cmd_headers(raw)


def _is_pos_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= hub_protocol.MAX_INT64


def validate_command(cmd: Any) -> tuple[bool, str]:
    """Strictly validate an incoming fleet command payload (zero Pydantic)."""
    if not isinstance(cmd, dict):
        return False, "Command must be a mapping."
    cmd_id = cmd.get("cmd_id")
    if not isinstance(cmd_id, str) or not cmd_id.strip() or len(cmd_id.strip()) > hub_protocol.MAX_FLEET_CMD_ID_LEN:
        return False, "Invalid cmd_id."
    fleet_id = cmd.get("fleet_id")
    if not _is_pos_int(fleet_id):
        return False, "Invalid fleet_id."
    action = cmd.get("action")
    if action not in hub_protocol.FLEET_COMMAND_ACTIONS:
        return False, f"Unknown action: {action!r}"

    if action == "refresh_fleet":
        return True, ""
    if action == "kick_member":
        if not _is_pos_int(cmd.get("character_id")):
            return False, "kick_member requires positive integer character_id."
        return True, ""
    if action == "kick_pods":
        raw_ids = cmd.get("character_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            return False, "kick_pods requires non-empty character_ids."
        if len(raw_ids) > hub_protocol.MAX_KICK_PODS_IDS:
            return False, "Too many character_ids."
        if not all(_is_pos_int(x) for x in raw_ids):
            return False, "character_ids entries must be positive integers."
        return True, ""
    if action == "move_member":
        if not _is_pos_int(cmd.get("character_id")):
            return False, "move_member requires positive integer character_id."
        role = cmd.get("role")
        if role not in hub_protocol.FLEET_MEMBER_ROLES:
            return False, "Invalid role."
        if role in ("wing_commander", "squad_commander", "squad_member"):
            if not _is_pos_int(cmd.get("wing_id")):
                return False, f"move_member to {role} requires wing_id."
        if role in ("squad_commander", "squad_member"):
            if not _is_pos_int(cmd.get("squad_id")):
                return False, f"move_member to {role} requires squad_id."
        return True, ""
    if action == "set_free_move":
        if not isinstance(cmd.get("free_move"), bool):
            return False, "set_free_move requires boolean free_move."
        return True, ""
    if action == "set_motd":
        motd = cmd.get("motd")
        if not isinstance(motd, str):
            return False, "set_motd requires string motd."
        if len(motd) > hub_protocol.MAX_FLEET_MOTD_LEN:
            return False, "MOTD exceeds maximum length."
        return True, ""
    if action == "set_doctrine":
        did = cmd.get("doctrine_id")
        if not isinstance(did, str) or not did.strip() or len(did.strip()) > 64:
            return False, "set_doctrine requires non-empty doctrine_id."
        return True, ""
    if action == "create_wing":
        nm = cmd.get("name")
        if nm is not None and (not isinstance(nm, str) or len(nm) > hub_protocol.MAX_NAME_LEN):
            return False, "Invalid wing name."
        return True, ""
    if action == "rename_wing":
        if not _is_pos_int(cmd.get("wing_id")):
            return False, "rename_wing requires positive integer wing_id."
        nm = cmd.get("name")
        if not isinstance(nm, str) or not nm.strip() or len(nm) > hub_protocol.MAX_NAME_LEN:
            return False, "rename_wing requires non-empty name."
        return True, ""
    if action == "delete_wing":
        if not _is_pos_int(cmd.get("wing_id")):
            return False, "delete_wing requires positive integer wing_id."
        return True, ""
    if action == "create_squad":
        if not _is_pos_int(cmd.get("wing_id")):
            return False, "create_squad requires positive integer wing_id."
        nm = cmd.get("name")
        if nm is not None and (not isinstance(nm, str) or len(nm) > hub_protocol.MAX_NAME_LEN):
            return False, "Invalid squad name."
        return True, ""
    if action == "rename_squad":
        if not _is_pos_int(cmd.get("squad_id")):
            return False, "rename_squad requires positive integer squad_id."
        nm = cmd.get("name")
        if not isinstance(nm, str) or not nm.strip() or len(nm) > hub_protocol.MAX_NAME_LEN:
            return False, "rename_squad requires non-empty name."
        return True, ""
    if action == "delete_squad":
        if not _is_pos_int(cmd.get("squad_id")):
            return False, "delete_squad requires positive integer squad_id."
        return True, ""
    return False, f"Unknown action: {action!r}"


class MotdOverrideTracker:
    """Tracks a co-FC's MOTD override per spec section 5.

    Rules:
    - Waits for any in-flight MOTD write before changing the fleet MOTD.
    - Disarms Auto-update MOTD BEFORE writing the co-FC's text.
    - If EVE refuses the write, re-arms Auto-update ONLY if it was on before
      AND the FC has not touched the MOTD since.
    - Remembered ``last_pushed_text`` never calls ``_motd_record_manual_push``
      (so the FC's draft and doctrine targets remain untouched).
    - While active, ``refit`` and temporary-fit quiet pushes must skip and
      report ``"MOTD not pushed: set by <sender>"``.
    - Ends when the FC explicitly sets/clears/re-enables Auto-update/runs
      ``form``, or when the fleet ends.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._set_by: str = ""
        self._last_pushed_text: str = ""
        self._fc_gen: int = 0

    @property
    def set_by(self) -> str:
        with self._lock:
            return self._set_by

    @property
    def last_pushed_text(self) -> str:
        with self._lock:
            return self._last_pushed_text

    def should_skip_auto_motd(self) -> tuple[bool, str]:
        with self._lock:
            if not self._set_by:
                return False, ""
            return True, f"MOTD not pushed: set by {self._set_by}"

    def on_fc_touched_motd(self) -> None:
        """Called on FC Set MOTD, Clear, Auto-update on, or ``form`` command."""
        with self._lock:
            self._fc_gen += 1
            self._set_by = ""

    def on_fleet_ended(self) -> None:
        with self._lock:
            self._fc_gen += 1
            self._set_by = ""
            self._last_pushed_text = ""

    def apply_cofc_motd(
        self,
        *,
        sender: str,
        motd_text: str,
        wait_idle_fn: Callable[[], bool],
        is_auto_update_on_fn: Callable[[], bool],
        disarm_auto_update_fn: Callable[[], None],
        rearm_auto_update_fn: Callable[[], None],
        write_motd_fn: Callable[[str], tuple[bool, int | None, str, dict[str, str]]],
        ensure_code_and_check_fn: Callable[[str], tuple[bool, str, str]],
        may_act_fn: Callable[[], tuple[bool, str, int | None, dict[str, str]]] | None = None,
    ) -> CommandResult:
        check_may_act = may_act_fn if may_act_fn is not None else current_may_act_fn()

        def _check_abort() -> CommandResult | None:
            if check_may_act is None:
                return None
            ok_act, act_msg, act_status, act_hdrs = check_may_act()
            if ok_act:
                return None
            return CommandResult(False, act_msg, esi_status=act_status, headers=act_hdrs)

        ok_text, final_text, text_err = ensure_code_and_check_fn(motd_text)
        if not ok_text:
            return CommandResult(False, text_err or "MOTD is invalid or too long.")

        if not wait_idle_fn():
            aborted = _check_abort()
            if aborted is not None:
                return aborted
            return CommandResult(False, "Another MOTD update is still running. Try again.")

        aborted = _check_abort()
        if aborted is not None:
            return aborted

        with self._lock:
            gen_before = self._fc_gen
        was_auto_on = bool(is_auto_update_on_fn())
        if was_auto_on:
            disarm_auto_update_fn()
            # T10: wait once more after disarming so an own push that started
            # between the first wait and disarm lands first (or re-arm on timeout).
            if not wait_idle_fn():
                with self._lock:
                    fc_touched = self._fc_gen != gen_before
                if not fc_touched:
                    rearm_auto_update_fn()
                aborted = _check_abort()
                if aborted is not None:
                    return aborted
                return CommandResult(False, "Another MOTD update is still running. Try again.")

        # V1: final gate right before write_motd_fn; "no" handled like a refusal so Auto-update re-arms.
        aborted = _check_abort()
        if aborted is not None:
            if was_auto_on:
                with self._lock:
                    fc_touched = self._fc_gen != gen_before
                if not fc_touched:
                    rearm_auto_update_fn()
            return aborted

        try:
            ok_write, status, err_msg, headers = write_motd_fn(final_text)
        except Exception as exc:
            # T9: treat raising writer identically to a refusal so Auto-update re-arms.
            ok_write = False
            status = getattr(exc, "status", None)
            err_msg = getattr(exc, "detail", "") or str(exc) or "EVE refused the MOTD change."
            headers = {}
        if not ok_write:
            if was_auto_on:
                with self._lock:
                    fc_touched = self._fc_gen != gen_before
                if not fc_touched:
                    rearm_auto_update_fn()
            return CommandResult(
                False,
                err_msg or "EVE refused the MOTD change.",
                esi_status=status,
                headers=headers,
            )

        clean_sender = str(sender or "").strip() or "Co-FC"
        with self._lock:
            # T8: only start the override if FC did not touch MOTD or end fleet during write.
            if self._fc_gen == gen_before:
                self._set_by = clean_sender
                self._last_pushed_text = final_text
        msg = (
            f"{clean_sender} set the MOTD. Auto-update is off."
            if was_auto_on
            else f"{clean_sender} set the MOTD."
        )
        return CommandResult(True, msg, esi_status=status, headers=headers)


def _actor_may_control(actor_kind: str, controls: dict[str, Any], fc_name: str) -> tuple[bool, str]:
    if bool((controls or {}).get("paused", False)):
        who = str(fc_name or "").strip() or "The FC"
        return False, f"{who} paused Co-FC controls."
    mode = str((controls or {}).get("mode") or "nobody").strip().lower()
    if mode == "nobody":
        return False, "Co-FC controls are turned off by the FC."
    if mode == "keys":
        if actor_kind in ("org_key", "list_cofc"):
            return True, ""
        return False, "Needs your own FC key"
    if mode == "all":
        if actor_kind in ("org_key", "list_cofc", "room_secret"):
            return True, ""
    return False, "Co-FC controls are turned off by the FC."


class FleetCommandExecutor:
    """Single-threaded FIFO executor for hub-relayed co-FC fleet commands."""

    def __init__(
        self,
        *,
        claim_fn: Callable[[str], bool],
        report_result_fn: Callable[[str, CommandResult], None],
        get_controls_state: Callable[[], dict[str, Any]],
        get_active_fleet_id: Callable[[], int | None],
        is_boss: Callable[[], bool],
        is_local_busy: Callable[[], bool] = lambda: False,
        is_fc_sorting: Callable[[], bool] = lambda: False,
        get_own_char_ids: Callable[[], set[int]] = lambda: set(),
        get_fc_name: Callable[[], str] = lambda: "",
        get_session: Callable[[], Any] = lambda: None,
        get_auth: Callable[[], Any] = lambda: None,
        get_capsule_ids: Callable[[], set[int]] = lambda: set(),
        refresh_fleet_fn: Callable[[], tuple[bool, int | None, dict[str, str]]] | None = None,
        set_motd_fn: Callable[[str, str], CommandResult] | None = None,
        set_doctrine_fn: Callable[[str, str], CommandResult] | None = None,
        on_boss_lost_fn: Callable[[], None] | None = None,
        on_schedule_refresh_fn: Callable[[float], None] | None = None,
        on_activity_fn: Callable[[str], None] | None = None,
        on_activity_event_fn: Callable[[dict[str, Any]], None] | None = None,
        resolve_char_name_fn: Callable[[int], str] | None = None,
        get_backoff_remaining_fn: Callable[[], float] | None = None,
        move_coalesce_s: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
        refresh_min_interval_s: float = REFRESH_MIN_INTERVAL_S,
        post_change_refresh_delay_s: float = POST_CHANGE_REFRESH_DELAY_S,
        max_done_cmds: int = MAX_DONE_CMDS,
    ) -> None:
        self._claim_fn = claim_fn
        self._report_result_fn = report_result_fn
        self._get_controls_state = get_controls_state
        self._get_active_fleet_id = get_active_fleet_id
        self._is_boss = is_boss
        self._is_local_busy = is_local_busy
        self._is_fc_sorting = is_fc_sorting
        self._get_own_char_ids = get_own_char_ids
        self._get_fc_name = get_fc_name
        self._get_session = get_session
        self._get_auth = get_auth
        self._get_capsule_ids = get_capsule_ids
        self._refresh_fleet_fn = refresh_fleet_fn
        self._set_motd_fn = set_motd_fn
        self._set_doctrine_fn = set_doctrine_fn
        self._on_boss_lost_fn = on_boss_lost_fn
        self._on_schedule_refresh_fn = on_schedule_refresh_fn
        self._on_activity_fn = on_activity_fn
        self._on_activity_event_fn = on_activity_event_fn
        self._resolve_char_name_fn = resolve_char_name_fn
        self._get_backoff_remaining_fn = get_backoff_remaining_fn or (
            lambda: float(rate_limiter.backoff_remaining("esi", "fleets") or 0.0)
        )
        self._move_coalesce_s = max(0.0, float(move_coalesce_s))
        self._clock = clock
        self._refresh_min_interval_s = max(0.0, float(refresh_min_interval_s))
        self._post_change_refresh_delay_s = max(0.0, float(post_change_refresh_delay_s))
        self._max_done_cmds = max(1, int(max_done_cmds))

        self._lock = threading.Lock()
        self._done_cmds: OrderedDict[str, CommandResult] = OrderedDict()
        self._last_refresh_at: float = -1e9
        self._last_refresh_ok: bool = True
        self._last_write_at: float = -1e9
        self._refresh_pending = False
        self._move_counts: dict[str, int] = {}
        self._move_timer: threading.Timer | None = None

        self._q: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._stopped = False

    def start(self) -> None:
        with self._lock:
            if self._stopped or (self._worker is not None and self._worker.is_alive()):
                return
            t = threading.Thread(target=self._run_loop, daemon=True, name="fleet-cmd-exec")
            self._worker = t
            t.start()

    def stop(self, timeout: float = 1.5) -> None:
        with self._lock:
            self._stopped = True
            worker = self._worker
            timer = self._move_timer
            self._move_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        self._q.put(None)
        if worker is not None and worker.is_alive() and threading.current_thread() is not worker:
            worker.join(timeout=timeout)

    def submit(self, cmd: dict[str, Any]) -> None:
        with self._lock:
            if self._stopped:
                return
        self.start()
        self._q.put(dict(cmd))

    def _report(self, cmd_id: str, res: CommandResult) -> None:
        """T3: report stored result with up to 3 attempts; never crash worker or swap result."""
        if not cmd_id:
            return
        for attempt in range(3):
            try:
                ret = self._report_result_fn(cmd_id, res)
                if ret is False:
                    return
                return
            except Exception:
                if attempt < 2:
                    time.sleep(0.02)

    def _run_loop(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            # T2: stop immediately even if commands remain queued behind the sentinel.
            with self._lock:
                if self._stopped:
                    return
            try:
                self.execute_one(item)
            except Exception as exc:
                cmd_id = str(item.get("cmd_id") or "").strip() if isinstance(item, dict) else ""
                if cmd_id:
                    err_res = CommandResult(False, f"Internal error: {type(exc).__name__}")
                    self._store_done(cmd_id, err_res)
                    self._report(cmd_id, err_res)

    def _store_done(self, cmd_id: str, res: CommandResult) -> None:
        with self._lock:
            self._done_cmds[cmd_id] = res
            self._done_cmds.move_to_end(cmd_id)
            while len(self._done_cmds) > self._max_done_cmds:
                self._done_cmds.popitem(last=False)

    def _schedule_post_change_refresh(self) -> None:
        with self._lock:
            if self._refresh_pending:
                return
            self._refresh_pending = True
        if self._on_schedule_refresh_fn is not None:
            try:
                self._on_schedule_refresh_fn(self._post_change_refresh_delay_s)
            except Exception:
                pass

    def mark_refresh_completed(self) -> None:
        with self._lock:
            self._refresh_pending = False
            self._last_refresh_at = self._clock()
            self._last_refresh_ok = True

    def _emit_activity(self, text: str, *, event: dict[str, Any] | None = None) -> None:
        if self._on_activity_event_fn is not None and event is not None:
            try:
                self._on_activity_event_fn(dict(event))
            except Exception:
                pass
        if self._on_activity_fn is not None and text:
            try:
                self._on_activity_fn(text)
            except Exception:
                pass

    def _flush_move_activity(self) -> None:
        with self._lock:
            timer = self._move_timer
            self._move_timer = None
            if self._stopped:
                self._move_counts.clear()
                counts: dict[str, int] = {}
            else:
                counts = dict(self._move_counts)
                self._move_counts.clear()
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        for actor_name, count in counts.items():
            if count == 1:
                self._emit_activity(
                    f"{actor_name} moved 1 pilot",
                    event={"actor": actor_name, "action": "move_member", "character_id": None, "count": 1},
                )
            elif count > 1:
                self._emit_activity(
                    f"{actor_name} moved {count} pilots",
                    event={"actor": actor_name, "action": "move_member", "character_id": None, "count": count},
                )

    def _bump_move_activity(self, actor_name: str) -> None:
        old_timer: threading.Timer | None = None
        with self._lock:
            self._move_counts[actor_name] = self._move_counts.get(actor_name, 0) + 1
            if self._move_coalesce_s <= 0.0:
                should_flush_now = True
            else:
                should_flush_now = False
                old_timer = self._move_timer
                self._move_timer = None
                if not self._stopped:
                    t = threading.Timer(self._move_coalesce_s, self._flush_move_activity)
                    t.daemon = True
                    self._move_timer = t
                    t.start()
        if old_timer is not None:
            try:
                old_timer.cancel()
            except Exception:
                pass
        if should_flush_now:
            self._flush_move_activity()

    def _may_act(
        self,
        actor_kind: str,
        fleet_id: int,
        action: str,
        *,
        check_backoff: bool = True,
    ) -> tuple[bool, str, int | None, dict[str, str]]:
        with self._lock:
            if self._stopped:
                return False, "Command cancelled.", None, {}
        ok_auth, auth_msg = _actor_may_control(
            actor_kind,
            dict(self._get_controls_state() or {}),
            str(self._get_fc_name() or ""),
        )
        if not ok_auth:
            return False, auth_msg, None, {}
        active_fid = self._get_active_fleet_id()
        if active_fid is None or int(active_fid) != fleet_id:
            return False, "Fleet ID does not match the active fleet.", None, {}
        if not self._is_boss():
            return False, "The FC is no longer fleet boss.", 403, {}
        if self._is_local_busy():
            return False, "The FC is changing the fleet. Try again.", None, {}
        if action in _SORT_STRUCTURE_ACTIONS and self._is_fc_sorting():
            return False, "The FC is sorting the fleet.", None, {}
        if check_backoff and action in _ESI_WRITE_ACTIONS:
            try:
                rem = float(self._get_backoff_remaining_fn() or 0.0)
            except Exception:
                rem = 0.0
            if rem > 0.0:
                secs = max(1, int(math.ceil(rem)))
                return (
                    False,
                    f"EVE is limiting requests. Try again in {secs} s.",
                    429,
                    {"Retry-After": str(secs)},
                )
        return True, "", None, {}

    def execute_one(self, cmd: dict[str, Any]) -> CommandResult:
        """Validate, claim, execute, cache, and report a single fleet command."""
        cmd_id = str(cmd.get("cmd_id") or "").strip() if isinstance(cmd, dict) else ""
        if cmd_id:
            with self._lock:
                prev = self._done_cmds.get(cmd_id)
            if prev is not None:
                self._report(cmd_id, prev)
                return prev

        with self._lock:
            if self._stopped:
                return CommandResult(False, "Executor stopped.")

        valid, v_err = validate_command(cmd)
        if not valid:
            res = CommandResult(False, v_err)
            if cmd_id:
                self._store_done(cmd_id, res)
                self._report(cmd_id, res)
            return res

        actor_kind = str(cmd.get("actor_kind") or "").strip()
        actor_name = str(cmd.get("actor_name") or "").strip() or "Co-FC"
        action = str(cmd["action"])
        fleet_id = int(cmd["fleet_id"])

        ok_auth, auth_msg = _actor_may_control(
            actor_kind,
            dict(self._get_controls_state() or {}),
            str(self._get_fc_name() or ""),
        )
        if not ok_auth:
            res = CommandResult(False, auth_msg)
            self._store_done(cmd_id, res)
            self._report(cmd_id, res)
            return res

        active_fid = self._get_active_fleet_id()
        if active_fid is None or int(active_fid) != fleet_id:
            res = CommandResult(False, "Fleet ID does not match the active fleet.")
            self._store_done(cmd_id, res)
            self._report(cmd_id, res)
            return res

        if not self._is_boss():
            res = CommandResult(False, "The FC is no longer fleet boss.", esi_status=403)
            self._store_done(cmd_id, res)
            self._report(cmd_id, res)
            return res

        # T7: check busy, FC sorting, and own-character kick guard BEFORE claiming.
        if self._is_local_busy():
            res = CommandResult(False, "The FC is changing the fleet. Try again.")
            self._store_done(cmd_id, res)
            self._report(cmd_id, res)
            return res

        if action in _SORT_STRUCTURE_ACTIONS and self._is_fc_sorting():
            res = CommandResult(False, "The FC is sorting the fleet.")
            self._store_done(cmd_id, res)
            self._report(cmd_id, res)
            return res

        if action == "kick_member":
            cid_chk = int(cmd["character_id"])
            own_ids = {int(x) for x in (self._get_own_char_ids() or ())}
            if cid_chk in own_ids:
                res = CommandResult(False, "Cannot kick the fleet boss or FC's characters.")
                self._store_done(cmd_id, res)
                self._report(cmd_id, res)
                return res

        # T1: check EVE rate-limit/error-limit backoff BEFORE claiming so a claimed
        # command never sleeps inside rate_limiter.wait() and fires after Pause.
        if action in _ESI_WRITE_ACTIONS:
            try:
                rem = float(self._get_backoff_remaining_fn() or 0.0)
            except Exception:
                rem = 0.0
            if rem > 0.0:
                secs = max(1, int(math.ceil(rem)))
                res = CommandResult(
                    False,
                    f"EVE is limiting requests. Try again in {secs} s.",
                    esi_status=429,
                    headers={"Retry-After": str(secs)},
                )
                self._store_done(cmd_id, res)
                self._report(cmd_id, res)
                return res

        # Step 3: claim ONLY while the co-FC is still waiting.
        if not self._claim_fn(cmd_id):
            res = CommandResult(False, "Command expired before starting.")
            self._store_done(cmd_id, res)
            # T4a: also report so if hub granted claim and reply was lost, it never sticks "running".
            self._report(cmd_id, res)
            return res

        # V1: single gate right after claim (replaces separate stop/auth checks).
        def _may_act_now() -> tuple[bool, str, int | None, dict[str, str]]:
            return self._may_act(actor_kind, fleet_id, action)

        ok_act, act_msg, act_status, act_hdrs = _may_act_now()
        if not ok_act:
            res = CommandResult(False, act_msg, esi_status=act_status, headers=act_hdrs)
            self._store_done(cmd_id, res)
            self._report(cmd_id, res)
            return res

        if action != "move_member":
            self._flush_move_activity()

        res = self._run_action(action, fleet_id, cmd, actor_name, may_act_cb=_may_act_now)
        if res.esi_status == 403 and self._on_boss_lost_fn is not None:
            try:
                self._on_boss_lost_fn()
            except Exception:
                pass
        if res.ok and action in _POST_CHANGE_REFRESH_ACTIONS:
            with self._lock:
                self._last_write_at = self._clock()
            self._schedule_post_change_refresh()
        if res.ok and action == "move_member":
            self._bump_move_activity(actor_name)
        self._store_done(cmd_id, res)
        self._report(cmd_id, res)
        return res

    def _run_action(
        self,
        action: str,
        fleet_id: int,
        cmd: dict[str, Any],
        actor_name: str,
        *,
        may_act_cb: Callable[[], tuple[bool, str, int | None, dict[str, str]]] | None = None,
    ) -> CommandResult:
        check_cb = may_act_cb or (lambda: (True, "", None, {}))

        if action == "refresh_fleet":
            now = self._clock()
            with self._lock:
                within_window = (now - self._last_refresh_at) < self._refresh_min_interval_s
                if within_window:
                    if not self._last_refresh_ok:
                        return CommandResult(False, "Could not refresh fleet list.")
                    if self._last_write_at <= self._last_refresh_at:
                        return CommandResult(True, "Fleet list refreshed recently.")
            if self._refresh_fleet_fn is None:
                return CommandResult(False, "Fleet refresh unavailable.")
            ok, status, hdrs = self._refresh_fleet_fn()
            # V3: record EVERY attempt so failing refreshes also respect the 6s throttle.
            with self._lock:
                self._last_refresh_at = now
                self._last_refresh_ok = bool(ok)
                if ok:
                    self._refresh_pending = False
            if status == 403:
                return CommandResult(False, "The FC is no longer fleet boss.", esi_status=403, headers=hdrs)
            return CommandResult(
                bool(ok),
                "" if ok else "Could not refresh fleet list.",
                esi_status=status,
                headers=hdrs,
            )

        if action == "kick_member":
            cid = int(cmd["character_id"])
            own_ids = {int(x) for x in (self._get_own_char_ids() or ())}
            if cid in own_ids:
                return CommandResult(False, "Cannot kick the fleet boss or FC's characters.")
            session = self._get_session()
            if session is None:
                return CommandResult(False, "EVE session unavailable.")
            guarded = _GuardedSession(session, check_cb)
            try:
                resp = fleet_esi._call(
                    guarded,
                    "DELETE",
                    f"/fleets/{fleet_id}/members/{cid}/",
                    expect=(204,),
                )
            except _CommandAbortedError as exc:
                return CommandResult(
                    False,
                    exc.detail or "Command stopped.",
                    esi_status=exc.status,
                    headers=exc.headers,
                )
            except fleet_esi.FleetESIError as exc:
                if exc.reason == "boss_lost" or exc.status == 403:
                    return CommandResult(
                        False,
                        "The FC is no longer fleet boss.",
                        esi_status=403,
                        headers=extract_retry_headers(session),
                    )
                if exc.reason == "not_found" or exc.status == 404:
                    return CommandResult(
                        False,
                        "Pilot is no longer in the fleet.",
                        esi_status=404,
                        headers=extract_retry_headers(session),
                    )
                return CommandResult(
                    False,
                    exc.detail or "EVE refused the kick.",
                    esi_status=exc.status,
                    headers=extract_retry_headers(session),
                )
            kicked_label = f"pilot {cid}"
            if self._resolve_char_name_fn is not None:
                try:
                    nm = str(self._resolve_char_name_fn(cid) or "").strip()
                    if nm and nm != str(cid):
                        kicked_label = nm
                except Exception:
                    pass
            self._emit_activity(
                f"{actor_name} kicked {kicked_label}",
                event={"actor": actor_name, "action": "kick_member", "character_id": cid, "count": 1},
            )
            return CommandResult(
                True,
                "",
                esi_status=getattr(resp, "status_code", 204),
                headers=extract_retry_headers(session),
            )

        if action == "kick_pods":
            own_ids = {int(x) for x in (self._get_own_char_ids() or ())}
            raw_ids = [int(x) for x in cmd["character_ids"]]
            confirmed = [x for x in raw_ids if x not in own_ids]
            own_skipped = len(raw_ids) - len(confirmed)
            if not confirmed:
                return CommandResult(
                    True,
                    "No eligible pods to kick.",
                    data={"kicked": 0, "failed": 0, "skipped": own_skipped},
                )
            auth = self._get_auth()
            if auth is None:
                return CommandResult(False, "EVE login unavailable.")
            own_id = getattr(auth, "character_id", None)
            guarded_auth = _GuardedKickAuth(auth, check_cb)
            try:
                kicked, failed, skipped, reread_ok = kick_pods.kick_confirmed(
                    guarded_auth,
                    fleet_id,
                    confirmed,
                    capsule_ids=set(self._get_capsule_ids() or ()),
                    own_id=own_id,
                )
            except _KickPodsStopped as exc:
                k_done = guarded_auth.kicked_count
                if k_done > 0:
                    self._emit_activity(f"{actor_name} kicked {k_done} pod(s)")
                return CommandResult(
                    False,
                    f"Stopped. Kicked {k_done} of {len(confirmed)}.",
                    esi_status=exc.esi_status,
                    headers=exc.headers,
                    data={
                        "kicked": k_done,
                        "failed": 0,
                        "skipped": max(0, len(confirmed) - k_done),
                    },
                )
            if not reread_ok:
                # T12: inspect get_fleet_members_ex to surface 403 boss-lost clearly.
                gex = getattr(guarded_auth, "get_fleet_members_ex", None)
                if callable(gex):
                    try:
                        _m, st_re = gex(fleet_id=fleet_id)
                        if st_re == 403:
                            return CommandResult(
                                False,
                                "The FC is no longer fleet boss.",
                                esi_status=403,
                                headers=extract_retry_headers(auth),
                            )
                    except Exception:
                        pass
                return CommandResult(False, "Could not re-read the fleet list; nobody kicked.")
            total_skipped = skipped + own_skipped
            if kicked > 0:
                self._emit_activity(f"{actor_name} kicked {kicked} pod(s)")
            return CommandResult(
                failed == 0,
                f"Kicked {kicked}, skipped {total_skipped}, failed {failed}.",
                data={"kicked": kicked, "failed": failed, "skipped": total_skipped},
            )

        if action == "move_member":
            session = self._get_session()
            if session is None:
                return CommandResult(False, "EVE session unavailable.")
            cid = int(cmd["character_id"])
            role = str(cmd["role"])
            # "For B2" #10: strip wing/squad when role does not take them.
            if role == "fleet_commander":
                wing_id = None
                squad_id = None
            elif role == "wing_commander":
                wing_id = int(cmd["wing_id"]) if cmd.get("wing_id") is not None else None
                squad_id = None
            else:
                wing_id = int(cmd["wing_id"]) if cmd.get("wing_id") is not None else None
                squad_id = int(cmd["squad_id"]) if cmd.get("squad_id") is not None else None
            guarded = _GuardedSession(session, check_cb)
            try:
                fleet_esi.move_member(
                    guarded,
                    fleet_id,
                    cid,
                    wing_id=wing_id,
                    squad_id=squad_id,
                    role=role,
                )
            except _CommandAbortedError as exc:
                return CommandResult(
                    False,
                    exc.detail or "Command stopped.",
                    esi_status=exc.status,
                    headers=exc.headers,
                )
            except fleet_esi.FleetESIError as exc:
                if exc.reason == "boss_lost" or exc.status == 403:
                    return CommandResult(
                        False,
                        "The FC is no longer fleet boss.",
                        esi_status=403,
                        headers=extract_retry_headers(session),
                    )
                return CommandResult(
                    False,
                    exc.detail or "EVE refused the move.",
                    esi_status=exc.status,
                    headers=extract_retry_headers(session),
                )
            return CommandResult(True, "", esi_status=204, headers=extract_retry_headers(session))

        if action == "set_free_move":
            session = self._get_session()
            if session is None:
                return CommandResult(False, "EVE session unavailable.")
            val = bool(cmd["free_move"])
            guarded = _GuardedSession(session, check_cb)
            try:
                fleet_esi.set_free_move(guarded, fleet_id, val)
            except _CommandAbortedError as exc:
                return CommandResult(
                    False,
                    exc.detail or "Command stopped.",
                    esi_status=exc.status,
                    headers=exc.headers,
                )
            except fleet_esi.FleetESIError as exc:
                if exc.reason == "boss_lost" or exc.status == 403:
                    return CommandResult(
                        False,
                        "The FC is no longer fleet boss.",
                        esi_status=403,
                        headers=extract_retry_headers(session),
                    )
                return CommandResult(
                    False,
                    exc.detail or "EVE refused the free-move change.",
                    esi_status=exc.status,
                    headers=extract_retry_headers(session),
                )
            self._emit_activity(f"{actor_name} turned free move {'on' if val else 'off'}")
            return CommandResult(True, "", esi_status=204, headers=extract_retry_headers(session))

        if action == "set_motd":
            if self._set_motd_fn is None:
                return CommandResult(False, "MOTD changes are unavailable.")
            with _bind_may_act(check_cb):
                res = self._set_motd_fn(str(cmd["motd"]), actor_name)
            if res.ok and res.reason:
                self._emit_activity(res.reason)
            return res

        if action == "set_doctrine":
            if self._set_doctrine_fn is None:
                return CommandResult(False, "Doctrine changes are unavailable.")
            res = self._set_doctrine_fn(str(cmd["doctrine_id"]), actor_name)
            if res.ok:
                self._emit_activity(res.reason or f"{actor_name} changed the doctrine")
            return res

        if action in _WING_SQUAD_ACTIONS:
            return self._run_wing_squad_action(action, fleet_id, cmd, actor_name, may_act_cb=check_cb)

        return CommandResult(False, f"Unknown action: {action!r}")

    def _esi_error_result(
        self,
        exc: fleet_esi.FleetESIError,
        session: Any,
        default_msg: str,
    ) -> CommandResult:
        hdrs = extract_retry_headers(session)
        if exc.reason == "boss_lost" or exc.status == 403:
            return CommandResult(
                False,
                "The FC is no longer fleet boss.",
                esi_status=403,
                headers=hdrs,
            )
        if exc.reason == "not_found" or exc.status == 404:
            return CommandResult(
                False,
                exc.detail or "Fleet wing or squad not found.",
                esi_status=404,
                headers=hdrs,
            )
        return CommandResult(
            False,
            exc.detail or default_msg,
            esi_status=exc.status,
            headers=hdrs,
        )

    def _run_wing_squad_action(
        self,
        action: str,
        fleet_id: int,
        cmd: dict[str, Any],
        actor_name: str,
        *,
        may_act_cb: Callable[[], tuple[bool, str, int | None, dict[str, str]]] | None = None,
    ) -> CommandResult:
        session = self._get_session()
        if session is None:
            return CommandResult(False, "EVE session unavailable.")
        guarded = _GuardedSession(session, may_act_cb or (lambda: (True, "", None, {})))
        raw_name = cmd.get("name")
        clean_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
        try:
            if action == "create_wing":
                wid = fleet_esi.create_wing(guarded, fleet_id, name=clean_name)
                return CommandResult(
                    True,
                    "",
                    esi_status=201,
                    headers=extract_retry_headers(session),
                    data={"wing_id": int(wid)} if isinstance(wid, int) and not isinstance(wid, bool) else {},
                )
            if action == "rename_wing":
                fleet_esi.rename_wing(guarded, fleet_id, int(cmd["wing_id"]), str(cmd["name"]))
                return CommandResult(True, "", esi_status=204, headers=extract_retry_headers(session))
            if action == "delete_wing":
                fleet_esi.delete_wing(guarded, fleet_id, int(cmd["wing_id"]))
                return CommandResult(True, "", esi_status=204, headers=extract_retry_headers(session))
            if action == "create_squad":
                sid = fleet_esi.create_squad(guarded, fleet_id, int(cmd["wing_id"]), name=clean_name)
                return CommandResult(
                    True,
                    "",
                    esi_status=201,
                    headers=extract_retry_headers(session),
                    data={"squad_id": int(sid)} if isinstance(sid, int) and not isinstance(sid, bool) else {},
                )
            if action == "rename_squad":
                fleet_esi.rename_squad(guarded, fleet_id, int(cmd["squad_id"]), str(cmd["name"]))
                return CommandResult(True, "", esi_status=204, headers=extract_retry_headers(session))
            if action == "delete_squad":
                fleet_esi.delete_squad(guarded, fleet_id, int(cmd["squad_id"]))
                return CommandResult(True, "", esi_status=204, headers=extract_retry_headers(session))
        except _CommandAbortedError as exc:
            return CommandResult(
                False,
                exc.detail or "Command stopped.",
                esi_status=exc.status,
                headers=exc.headers,
            )
        except fleet_esi.FleetESIError as exc:
            return self._esi_error_result(exc, session, "EVE refused the fleet structure change.")
        return CommandResult(False, f"Unknown action: {action!r}")
