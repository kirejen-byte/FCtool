"""Pure, Tk-free relay ESI session for Co-FC Fleet Templates (Part C).

Implements the same ``request(method, path, json=None)`` and ``last_headers``
interface as ``fleet_esi.AuthEsiSession``, translating strictly allowlisted
fleet-template reads and writes onto the mirrored fleet view and hub fleet
commands. Any other method, path, or payload raises ``FleetESIError``
locally and never touches the hub.

Never imports tkinter. Never included in ``PILOT_FILES``.
"""
from __future__ import annotations

from collections import deque
import copy
import re
import threading
import time
import uuid
from typing import Any, Callable

import fleet_esi
import hub_protocol

_RE_WINGS = re.compile(r"\A/fleets/([1-9][0-9]*)/wings/\Z")
_RE_WING = re.compile(r"\A/fleets/([1-9][0-9]*)/wings/([1-9][0-9]*)/\Z")
_RE_WING_SQUADS = re.compile(r"\A/fleets/([1-9][0-9]*)/wings/([1-9][0-9]*)/squads/\Z")
_RE_SQUAD = re.compile(r"\A/fleets/([1-9][0-9]*)/squads/([1-9][0-9]*)/\Z")
_RE_MEMBERS = re.compile(r"\A/fleets/([1-9][0-9]*)/members/\Z")
_RE_MEMBER = re.compile(r"\A/fleets/([1-9][0-9]*)/members/([1-9][0-9]*)/\Z")
_RE_FLEET = re.compile(r"\A/fleets/([1-9][0-9]*)/\Z")

_MOVE_ALLOWED_KEYS = frozenset({"role", "wing_id", "squad_id"})


def _is_pos_int(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= hub_protocol.MAX_INT64
    )


def _disallow(detail: str) -> None:
    raise fleet_esi.FleetESIError("disallowed_path", detail=detail)


class _RelayResponse:
    """Minimal requests-style response returned by ``RelayFleetSession.request``."""

    def __init__(
        self,
        status_code: int,
        data: Any = None,
        *,
        headers: dict[str, str] | None = None,
        text: str = "",
    ) -> None:
        self.status_code = int(status_code)
        self.ok = 200 <= self.status_code < 300
        self.headers = dict(headers or {})
        self.text = str(text or "")
        self._data = data

    def json(self) -> Any:
        return self._data


class RelayFleetSession:
    """Co-FC adapter matching ``fleet_esi.AuthEsiSession`` over FCToolHub."""

    def __init__(
        self,
        *,
        fleet_id: int,
        get_mirror_fn: Callable[[], Any],
        send_command_fn: Callable[[dict[str, Any]], tuple[bool, dict[str, Any]]],
        wait_done_fn: Callable[[str, float], dict[str, Any] | None] | None = None,
        fetch_mirror_fn: Callable[[], Any] | None = None,
        refresh_wait_s: float = 10.0,
        poll_step_s: float = 0.05,
        max_cmds_per_min: int = 110,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if not _is_pos_int(fleet_id):
            raise ValueError("fleet_id must be a positive integer")
        self.fleet_id = int(fleet_id)
        self._get_mirror_fn = get_mirror_fn
        self._send_command_fn = send_command_fn
        self._wait_done_fn = wait_done_fn
        self._fetch_mirror_fn = fetch_mirror_fn
        self._refresh_wait_s = max(0.0, float(refresh_wait_s))
        self._poll_step_s = max(0.005, float(poll_step_s))
        self._max_cmds_per_min = max(1, int(max_cmds_per_min))
        self._sleep_fn = sleep_fn
        self._clock_fn = clock_fn
        self.last_headers: dict[str, str] = {}
        self._lock = threading.Lock()
        self._cmd_times: deque[float] = deque()
        self._dirty = False
        self._dirty_view_id = ""
        self._dirty_rev = 0
        self._dirty_write_mono = 0.0
        self._last_write_mono = 0.0
        self._expected_wing_ids: dict[int, float] = {}
        self._deleted_wing_ids: dict[int, float] = {}
        self._expected_squad_ids: dict[int, float] = {}
        self._deleted_squad_ids: dict[int, float] = {}
        self._recent_created_wing_ids: dict[int, float] = {}
        self._recent_created_squad_ids: dict[int, float] = {}

    def force_refresh_next_read(self) -> None:
        """Mark the session dirty so the next read asks the FC for a fresh view."""
        mv = self._get_mirror_fn()
        vid = str(getattr(mv, "view_id", "") or "") if mv is not None else ""
        rev = self._mirror_rev()
        with self._lock:
            self._dirty = True
            self._dirty_view_id = vid
            self._dirty_rev = rev
            self._dirty_write_mono = self._clock_fn()

    def _pace_before_send(self) -> None:
        while True:
            wait_s = 0.0
            with self._lock:
                now = self._clock_fn()
                cutoff = now - 60.0
                while self._cmd_times and self._cmd_times[0] <= cutoff:
                    self._cmd_times.popleft()
                if len(self._cmd_times) < self._max_cmds_per_min:
                    self._cmd_times.append(now)
                    return
                wait_s = max(0.01, (self._cmd_times[0] + 60.05) - now)
            self._sleep_fn(wait_s)

    def _mirror_rev(self) -> int:
        mv = self._get_mirror_fn()
        if mv is None:
            return 0
        rev = getattr(mv, "rev", 0)
        return int(rev) if isinstance(rev, int) and not isinstance(rev, bool) else 0

    def _check_fleet_id(self, fid_str: str) -> None:
        if int(fid_str) != self.fleet_id:
            _disallow("The fleet has changed.")

    def _validate_optional_name_body(self, body: Any, path: str) -> str | None:
        if body is None:
            return None
        if not isinstance(body, dict) or not set(body.keys()).issubset({"name"}):
            _disallow(f"Disallowed payload for {path}")
        raw = body.get("name")
        if raw is None:
            return None
        if not isinstance(raw, str) or len(raw) > hub_protocol.MAX_NAME_LEN:
            _disallow(f"Invalid name payload for {path}")
        cleaned = raw.strip()
        return cleaned or None

    def _validate_required_name_body(self, body: Any, path: str) -> str:
        if not isinstance(body, dict) or set(body.keys()) != {"name"}:
            _disallow(f"Disallowed payload for {path}")
        raw = body.get("name")
        if not isinstance(raw, str) or not raw.strip() or len(raw) > hub_protocol.MAX_NAME_LEN:
            _disallow(f"Invalid name payload for {path}")
        return raw.strip()

    def _parse_and_validate(
        self, method: str, path: str, json_body: Any
    ) -> tuple[str, dict[str, Any], int]:
        """Return ``(kind_or_action, payload, default_ok_status)`` or raise."""
        if not isinstance(method, str) or not isinstance(path, str):
            _disallow("Method and path must be strings.")
        m = method.upper()
        if (
            "?" in path
            or "#" in path
            or ".." in path
            or "\n" in path
            or "\r" in path
            or "\x00" in path
        ):
            _disallow(f"Disallowed path: {path!r}")

        if m == "GET":
            if json_body is not None:
                _disallow(f"GET request must not carry a body: {path}")
            match = _RE_WINGS.fullmatch(path)
            if match:
                self._check_fleet_id(match.group(1))
                return ("read_wings", {}, 200)
            match = _RE_MEMBERS.fullmatch(path)
            if match:
                self._check_fleet_id(match.group(1))
                return ("read_members", {}, 200)
            _disallow(f"Disallowed GET path: {path}")

        if m == "PUT":
            match = _RE_FLEET.fullmatch(path)
            if match:
                self._check_fleet_id(match.group(1))
                if (
                    not isinstance(json_body, dict)
                    or set(json_body.keys()) != {"is_free_move"}
                    or not isinstance(json_body.get("is_free_move"), bool)
                ):
                    _disallow("Only is_free_move bool is allowed on PUT /fleets/{id}/")
                return ("set_free_move", {"free_move": bool(json_body["is_free_move"])}, 204)

            match = _RE_WING.fullmatch(path)
            if match:
                self._check_fleet_id(match.group(1))
                wid = int(match.group(2))
                name = self._validate_required_name_body(json_body, path)
                return ("rename_wing", {"wing_id": wid, "name": name}, 204)

            match = _RE_SQUAD.fullmatch(path)
            if match:
                self._check_fleet_id(match.group(1))
                sid = int(match.group(2))
                name = self._validate_required_name_body(json_body, path)
                return ("rename_squad", {"squad_id": sid, "name": name}, 204)

            match = _RE_MEMBER.fullmatch(path)
            if match:
                self._check_fleet_id(match.group(1))
                cid = int(match.group(2))
                if not isinstance(json_body, dict) or not set(json_body.keys()).issubset(
                    _MOVE_ALLOWED_KEYS
                ):
                    _disallow(f"Disallowed payload for {path}")
                role = json_body.get("role")
                if role not in hub_protocol.FLEET_MEMBER_ROLES:
                    _disallow(f"Invalid role for {path}")
                payload: dict[str, Any] = {"character_id": cid, "role": role}
                if role in ("wing_commander", "squad_commander", "squad_member"):
                    wid = json_body.get("wing_id")
                    if not _is_pos_int(wid):
                        _disallow(f"move_member to {role} requires wing_id")
                    payload["wing_id"] = int(wid)
                if role in ("squad_commander", "squad_member"):
                    sid = json_body.get("squad_id")
                    if not _is_pos_int(sid):
                        _disallow(f"move_member to {role} requires squad_id")
                    payload["squad_id"] = int(sid)
                return ("move_member", payload, 204)

            _disallow(f"Disallowed PUT path: {path}")

        if m == "POST":
            match = _RE_WINGS.fullmatch(path)
            if match:
                self._check_fleet_id(match.group(1))
                name = self._validate_optional_name_body(json_body, path)
                payload = {"name": name} if name is not None else {}
                return ("create_wing", payload, 201)

            match = _RE_WING_SQUADS.fullmatch(path)
            if match:
                self._check_fleet_id(match.group(1))
                wid = int(match.group(2))
                name = self._validate_optional_name_body(json_body, path)
                payload = {"wing_id": wid}
                if name is not None:
                    payload["name"] = name
                return ("create_squad", payload, 201)

            _disallow(f"Disallowed POST path: {path}")

        if m == "DELETE":
            if json_body is not None:
                _disallow(f"DELETE request must not carry a body: {path}")
            match = _RE_WING.fullmatch(path)
            if match:
                self._check_fleet_id(match.group(1))
                return ("delete_wing", {"wing_id": int(match.group(2))}, 204)

            match = _RE_SQUAD.fullmatch(path)
            if match:
                self._check_fleet_id(match.group(1))
                return ("delete_squad", {"squad_id": int(match.group(2))}, 204)

            match = _RE_MEMBER.fullmatch(path)
            if match:
                self._check_fleet_id(match.group(1))
                return ("kick_member", {"character_id": int(match.group(2))}, 204)

            _disallow(f"Disallowed DELETE path: {path}")

        _disallow(f"Disallowed method/path: {m} {path}")
        raise AssertionError("unreachable")

    def _send_and_await(
        self, action: str, fields: dict[str, Any]
    ) -> tuple[bool, dict[str, Any]]:
        self._pace_before_send()
        cmd_id = f"ft_{uuid.uuid4().hex[:16]}"
        body: dict[str, Any] = {
            "cmd_id": cmd_id,
            "fleet_id": self.fleet_id,
            "action": action,
        }
        body.update(fields)
        ok_http, resp = self._send_command_fn(body)
        resp_dict = dict(resp or {})
        if resp_dict.get("running") is True and self._wait_done_fn is not None:
            done = self._wait_done_fn(cmd_id, 20.0)
            if isinstance(done, dict):
                resp_dict = dict(done)
                ok_http = True
            else:
                resp_dict = {
                    "ok": False,
                    "running": False,
                    "reason": "Unknown if it was done. Check the fleet.",
                    "esi_status": None,
                    "headers": {},
                    "data": {},
                }
                ok_http = False
        hdrs = hub_protocol.filter_fleet_cmd_headers(resp_dict.get("headers"))
        if "Retry-After" not in hdrs and resp_dict.get("retry_after_s") is not None:
            try:
                import math

                ra = float(resp_dict["retry_after_s"])
                if math.isfinite(ra) and ra > 0:
                    hdrs["Retry-After"] = str(max(1, int(math.ceil(ra))))
            except (TypeError, ValueError):
                pass
        self.last_headers = hdrs
        resp_dict["headers"] = hdrs
        return bool(ok_http), resp_dict

    def _clear_dirty_locked(self) -> None:
        self._dirty = False
        self._expected_wing_ids.clear()
        self._deleted_wing_ids.clear()
        self._expected_squad_ids.clear()
        self._deleted_squad_ids.clear()

    def _view_matches_expectations(
        self,
        mv: Any,
        exp_w: set[int],
        del_w: set[int],
        exp_s: set[int],
        del_s: set[int],
    ) -> bool:
        if mv is None or getattr(mv, "eve_fleet_id", None) != self.fleet_id:
            return False
        if not (exp_w or del_w or exp_s or del_s):
            return True
        wings = list(getattr(mv, "wings", None) or ())
        w_ids = {int(w["id"]) for w in wings if isinstance(w, dict) and isinstance(w.get("id"), int)}
        s_ids = {
            int(s["id"])
            for w in wings
            if isinstance(w, dict)
            for s in (w.get("squads") or ())
            if isinstance(s, dict) and isinstance(s.get("id"), int)
        }
        if not exp_w.issubset(w_ids):
            return False
        if del_w & w_ids:
            return False
        if not exp_s.issubset(s_ids):
            return False
        if del_s & s_ids:
            return False
        return True

    def _is_view_fresh(
        self,
        mv: Any,
        base_view_id: str,
        base_rev: int,
        write_mono: float,
        exp_w: set[int],
        del_w: set[int],
        exp_s: set[int],
        del_s: set[int],
        *,
        after_refresh_ok: bool = False,
        fetched_mono: float | None = None,
    ) -> bool:
        if not self._view_matches_expectations(mv, exp_w, del_w, exp_s, del_s):
            return False
        vid = str(getattr(mv, "view_id", "") or "")
        rev = getattr(mv, "rev", 0)
        rev_i = int(rev) if isinstance(rev, int) and not isinstance(rev, bool) else 0
        if vid != base_view_id:
            return True
        if rev_i > base_rev:
            return True
        if after_refresh_ok and fetched_mono is not None:
            age_s = getattr(mv, "age_s", None)
            if isinstance(age_s, (int, float)) and not isinstance(age_s, bool):
                # Hub rounds age_s to 0.1 s; subtract 0.06 s so a view written
                # just before write_mono never looks fresh after rounding down.
                if (float(fetched_mono) - float(age_s) - 0.06) >= write_mono:
                    return True
        return False

    def _refresh_before_read(self) -> None:
        now_m = self._clock_fn()
        with self._lock:
            if not self._dirty:
                return
            self._expected_wing_ids = {
                k: ts for k, ts in self._expected_wing_ids.items()
                if (now_m - ts) < 30.0
            }
            self._deleted_wing_ids = {
                k: ts for k, ts in self._deleted_wing_ids.items()
                if (now_m - ts) < 30.0
            }
            self._expected_squad_ids = {
                k: ts for k, ts in self._expected_squad_ids.items()
                if (now_m - ts) < 30.0
            }
            self._deleted_squad_ids = {
                k: ts for k, ts in self._deleted_squad_ids.items()
                if (now_m - ts) < 30.0
            }
            self._recent_created_wing_ids = {
                wid: ts for wid, ts in self._recent_created_wing_ids.items()
                if (now_m - ts) < 30.0
            }
            self._recent_created_squad_ids = {
                sid: ts for sid, ts in self._recent_created_squad_ids.items()
                if (now_m - ts) < 30.0
            }
            base_view_id = self._dirty_view_id
            base_rev = self._dirty_rev
            write_mono = self._dirty_write_mono
            last_write_mono = self._last_write_mono
            exp_w = set(self._expected_wing_ids) | set(self._recent_created_wing_ids)
            del_w = set(self._deleted_wing_ids)
            exp_s = set(self._expected_squad_ids) | set(self._recent_created_squad_ids)
            del_s = set(self._deleted_squad_ids)
            has_struct = bool(exp_w or del_w or exp_s or del_s)

        if self._is_view_fresh(
            self._get_mirror_fn(), base_view_id, base_rev, write_mono, exp_w, del_w, exp_s, del_s
        ):
            with self._lock:
                self._clear_dirty_locked()
            return

        ok_http, resp = self._send_and_await("refresh_fleet", {})
        esi_status = resp.get("esi_status")
        if esi_status == 403:
            raise fleet_esi.FleetESIError(
                "boss_lost",
                status=403,
                detail=str(resp.get("reason") or "The FC is no longer fleet boss."),
            )
        refresh_ok = bool(ok_http and resp.get("ok"))
        if not refresh_ok:
            if self._is_view_fresh(
                self._get_mirror_fn(), base_view_id, base_rev, write_mono, exp_w, del_w, exp_s, del_s
            ):
                with self._lock:
                    self._clear_dirty_locked()
                return
            raise fleet_esi.FleetESIError(
                "http_error",
                status=esi_status if isinstance(esi_status, int) else None,
                detail=str(resp.get("reason") or "Could not refresh the fleet list. Try again."),
            )
        if "refreshed recently" in str(resp.get("reason") or "").casefold():
            write_mono = max(last_write_mono, write_mono - 6.0)
        start = self._clock_fn()
        deadline = start + self._refresh_wait_s
        last_fetch = start - 0.5
        fetched_after = False
        fetched_mono: float | None = None
        while True:
            if self._is_view_fresh(
                self._get_mirror_fn(),
                base_view_id,
                base_rev,
                write_mono,
                exp_w,
                del_w,
                exp_s,
                del_s,
                after_refresh_ok=fetched_after,
                fetched_mono=fetched_mono,
            ):
                with self._lock:
                    self._clear_dirty_locked()
                return
            now = self._clock_fn()
            if now >= deadline:
                break
            if self._fetch_mirror_fn is not None and (now - last_fetch) >= 0.5 and (
                (now - start) >= 0.1 or self._refresh_wait_s <= 0.1
            ):
                last_fetch = now
                try:
                    t_fetch = self._clock_fn()
                    self._fetch_mirror_fn()
                    fetched_after = True
                    fetched_mono = t_fetch
                except Exception:
                    pass
                if self._is_view_fresh(
                    self._get_mirror_fn(),
                    base_view_id,
                    base_rev,
                    write_mono,
                    exp_w,
                    del_w,
                    exp_s,
                    del_s,
                    after_refresh_ok=fetched_after,
                    fetched_mono=fetched_mono,
                ):
                    with self._lock:
                        self._clear_dirty_locked()
                    return
            rem = deadline - self._clock_fn()
            if rem <= 0.0:
                break
            self._sleep_fn(min(self._poll_step_s, rem))

        raise fleet_esi.FleetESIError(
            "timeout",
            detail=(
                "The new wings are not visible yet. Try again."
                if has_struct
                else "The updated fleet list is not visible yet. Try again."
            ),
        )

    def _handle_read(self, kind: str) -> _RelayResponse:
        self._refresh_before_read()
        mv = self._get_mirror_fn()
        if mv is None or getattr(mv, "eve_fleet_id", None) != self.fleet_id:
            raise fleet_esi.FleetESIError(
                "not_found", status=404, detail="No mirrored fleet data."
            )
        if kind == "read_wings":
            raw_wings = getattr(mv, "wings", None)
            if raw_wings is None:
                raise fleet_esi.FleetESIError(
                    "not_ready",
                    detail="The fleet's wings are not known yet. Try again in a few seconds.",
                )
            return _RelayResponse(200, copy.deepcopy(list(raw_wings)))
        return _RelayResponse(200, copy.deepcopy(list(getattr(mv, "members", None) or [])))

    def request(self, method: str, path: str, json: Any = None) -> _RelayResponse:
        action, fields, default_status = self._parse_and_validate(method, path, json)
        if action in ("read_wings", "read_members"):
            return self._handle_read(action)

        pre_mv = self._get_mirror_fn()
        pre_view_id = str(getattr(pre_mv, "view_id", "") or "") if pre_mv is not None else ""
        pre_rev = self._mirror_rev()
        ok_http, resp = self._send_and_await(action, fields)
        hdrs = dict(self.last_headers)
        if ok_http and resp.get("ok"):
            if action != "set_free_move":
                data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
                with self._lock:
                    self._dirty = True
                    self._dirty_view_id = pre_view_id
                    self._dirty_rev = pre_rev
                    self._dirty_write_mono = self._clock_fn()
                    self._last_write_mono = self._dirty_write_mono
                    if action == "create_wing" and _is_pos_int(data.get("wing_id")):
                        wid = int(data["wing_id"])
                        self._expected_wing_ids[wid] = self._dirty_write_mono
                        self._recent_created_wing_ids[wid] = self._dirty_write_mono
                        self._deleted_wing_ids.pop(wid, None)
                    elif action == "delete_wing" and _is_pos_int(fields.get("wing_id")):
                        wid = int(fields["wing_id"])
                        self._deleted_wing_ids[wid] = self._dirty_write_mono
                        self._expected_wing_ids.pop(wid, None)
                        self._recent_created_wing_ids.pop(wid, None)
                    elif action == "create_squad" and _is_pos_int(data.get("squad_id")):
                        sid = int(data["squad_id"])
                        self._expected_squad_ids[sid] = self._dirty_write_mono
                        self._recent_created_squad_ids[sid] = self._dirty_write_mono
                        self._deleted_squad_ids.pop(sid, None)
                    elif action == "delete_squad" and _is_pos_int(fields.get("squad_id")):
                        sid = int(fields["squad_id"])
                        self._deleted_squad_ids[sid] = self._dirty_write_mono
                        self._expected_squad_ids.pop(sid, None)
                        self._recent_created_squad_ids.pop(sid, None)
            raw_status = resp.get("esi_status")
            status = (
                int(raw_status)
                if isinstance(raw_status, int)
                and not isinstance(raw_status, bool)
                and 100 <= raw_status <= 599
                else default_status
            )
            return _RelayResponse(status, resp.get("data"), headers=hdrs)

        raw_esi_status = resp.get("esi_status")
        reason = str(resp.get("reason") or resp.get("error") or "").strip()
        if (
            isinstance(raw_esi_status, int)
            and not isinstance(raw_esi_status, bool)
            and 100 <= raw_esi_status <= 599
        ):
            return _RelayResponse(raw_esi_status, resp.get("data"), headers=hdrs, text=reason)

        http_status = resp.get("http_status")
        if http_status is None:
            http_status = resp.get("status")
        if http_status == 429:
            return _RelayResponse(429, headers=hdrs, text=reason or "Rate limited")

        raise fleet_esi.FleetESIError(
            reason or "relay_refused",
            status=int(http_status) if isinstance(http_status, int) and not isinstance(http_status, bool) else None,
            detail=reason or "Command refused.",
        )
