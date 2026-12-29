"""Co-FC auto-linking orchestrator for FCTool (F2).

Pure stdlib + ``hub_identity`` / ``hub_protocol`` / ``app_log`` (zero Tk, zero
``fc_gui`` imports). Decides when signed-in characters with a running EVE
client should exchange an online-only JWT for an ``fcts_...`` session token,
poll ``GET /fc/v1/cofc/rooms``, auto-join using either the session token or an
org FC key of the same group, monitor key-joined rooms for 2-minute absence,
and seamlessly recover or quietly detach when a session ends.
"""
from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Any, Callable

from app_log import get_logger
import hub_identity
import hub_protocol

log = get_logger(__name__)

PRIVACY_NOTE = (
    "To link you as co-FC, FCTool sends the hub a short-lived sign-in token "
    "that can only read your online status. Your full EVE login never leaves "
    "this PC."
)
LINKED_MESSAGE = "Linked as co-FC"
MISSING_ONLINE_SCOPE_MSG = "Sign this character in again to link as co-FC"

HEALTH_CACHE_TTL_S = 60.0
HEALTH_NO_CACHE_TTL_S = 3600.0
NOT_LISTED_BACKOFF_S = 600.0
ROOMS_POLL_INTERVAL_S = 20.0
KEY_ROOM_MISSING_GRACE_S = 120.0
LOGIN_RETRY_BACKOFF_S = 60.0
RECOVER_COOLDOWN_S = 60.0


def format_cofcs_line(entries: Any, own_names: set[str] | frozenset[str] = frozenset()) -> str:
    """Format snapshot ``cofcs`` into the boss Hub-tab status line, or ``""``.

    Filters out the user's own characters (case-insensitive) and deduplicates
    repeated names, preferring ``linked=True`` over ``False`` over ``None``.
    """
    if not isinstance(entries, (list, tuple)):
        return ""
    own_cf = {str(n or "").strip().casefold() for n in (own_names or ()) if str(n or "").strip()}
    # Preserve first-seen order while upgrading state if duplicates appear.
    ordered_keys: list[str] = []
    by_key: dict[str, tuple[str, bool | None]] = {}
    rank = {None: 0, False: 1, True: 2}
    for item in entries:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        key = name.casefold()
        if key in own_cf:
            continue
        raw_linked = item.get("linked")
        linked: bool | None = raw_linked if isinstance(raw_linked, bool) else None
        if key not in by_key:
            ordered_keys.append(key)
            by_key[key] = (name, linked)
        else:
            prev_name, prev_linked = by_key[key]
            if rank[linked] > rank[prev_linked]:
                by_key[key] = (prev_name, linked)
    if not ordered_keys:
        return ""
    parts: list[str] = []
    for key in ordered_keys:
        name, linked = by_key[key]
        if linked is True:
            parts.append(f"{name} (linked)")
        elif linked is False:
            parts.append(f"{name} (in fleet, not linked)")
        else:
            parts.append(name)
    return "Co-FCs: " + ", ".join(parts)


@dataclass
class _CharLinkState:
    char_id: int
    char_name: str = ""
    session_token: str = ""
    session_expires_at: float = 0.0
    not_listed_until: float = 0.0
    login_retry_after: float = 0.0
    last_rooms_poll_at: float = -1e9
    missing_online_warned: bool = False


class CofcAutoLinker:
    """Thread-safe state machine driving automatic co-FC room linking."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        # Separate from hub_wiring._hub_left_fleet_ids because
        # _hub_on_fleet_non_boss clears that set on every non-boss poll.
        self._left_fleet_ids: set[int] = set()
        self._member_fleets: dict[int, tuple[int, str]] = {}
        self._states: dict[int, _CharLinkState] = {}
        self._health_cache_url: str = ""
        self._health_cache_at: float = -1e9
        self._health_supports_fc_list: bool | None = None
        self._key_room_id: str = ""
        self._key_room_char_id: int = 0
        self._key_room_missing_since: float | None = None
        self._key_room_last_poll_at: float = -1e9
        self._active_session_char_id: int = 0
        self._fleet_mismatch_room_id: str = ""
        self._fleet_mismatch_since: float | None = None
        self._recover_last_at: dict[str, float] = {}
        self._org_id_cache_url: str = ""
        self._org_id_cache_val: str = ""
        self._org_id_cache_at: float = -1e9

    # -- fleet & manual-leave tracking --------------------------------------

    def report_member_fleet(self, char_id: int, char_name: str, fleet_id: int) -> None:
        """Record that a signed-in character is currently in *fleet_id*."""
        try:
            cid = int(char_id)
            fid = int(fleet_id)
        except (TypeError, ValueError):
            return
        if cid <= 0 or fid <= 0:
            return
        cname = str(char_name or "").strip()
        with self._lock:
            self._member_fleets[cid] = (fid, cname)
            st = self._states.get(cid)
            if st is None:
                self._states[cid] = _CharLinkState(char_id=cid, char_name=cname)
            elif cname:
                st.char_name = cname

    def report_no_fleet(self, char_id: int) -> None:
        """Record that *char_id* is no longer in any fleet."""
        try:
            cid = int(char_id)
        except (TypeError, ValueError):
            return
        with self._lock:
            self._member_fleets.pop(cid, None)

    def tracked_char_ids(self) -> set[int]:
        """Return character IDs currently recorded in a non-boss/member fleet."""
        with self._lock:
            return set(self._member_fleets.keys())

    def has_tracked_fleets(self) -> bool:
        with self._lock:
            return bool(self._member_fleets)

    def note_manual_leave(self, fleet_id: int | None) -> None:
        """Prevent auto-linking back into *fleet_id* until Start / Join."""
        if fleet_id is None:
            return
        try:
            fid = int(fleet_id)
        except (TypeError, ValueError):
            return
        if fid > 0:
            with self._lock:
                self._left_fleet_ids.add(fid)

    def clear_left_fleets(self) -> None:
        """Clear manual Leave blocks (called only on manual Start / Join)."""
        with self._lock:
            self._left_fleet_ids.clear()

    def is_fleet_left(self, fleet_id: int | None) -> bool:
        if fleet_id is None:
            return False
        try:
            fid = int(fleet_id)
        except (TypeError, ValueError):
            return False
        with self._lock:
            return fid in self._left_fleet_ids

    def reset_health_cache(self) -> None:
        with self._lock:
            self._health_cache_url = ""
            self._health_cache_at = -1e9
            self._health_supports_fc_list = None
            self._org_id_cache_url = ""
            self._org_id_cache_val = ""
            self._org_id_cache_at = -1e9
            # S8: clear old hub's sessions, not-listed backoffs, and recovery cooldowns.
            self._states.clear()
            self._recover_last_at.clear()
            self._fleet_mismatch_room_id = ""
            self._fleet_mismatch_since = None

    def reset_room_tracking(self) -> None:
        with self._lock:
            self._key_room_id = ""
            self._key_room_char_id = 0
            self._key_room_missing_since = None
            self._key_room_last_poll_at = -1e9
            self._active_session_char_id = 0
            self._fleet_mismatch_room_id = ""
            self._fleet_mismatch_since = None

    def set_active_session_char(self, char_id: int) -> None:
        with self._lock:
            self._active_session_char_id = int(char_id or 0)
            self._key_room_id = ""
            self._key_room_char_id = 0
            self._key_room_missing_since = None

    def set_active_key_room(self, room_id: str, char_id: int) -> None:
        now = self._clock()
        with self._lock:
            self._key_room_id = str(room_id or "").strip()
            self._key_room_char_id = int(char_id or 0)
            self._key_room_missing_since = None
            self._key_room_last_poll_at = now
            self._active_session_char_id = 0

    def get_active_session_char(self) -> int:
        with self._lock:
            return self._active_session_char_id

    def get_cached_session_token(self, char_id: int) -> str:
        with self._lock:
            st = self._states.get(int(char_id or 0))
            return st.session_token if st is not None else ""

    def clear_char_session(self, char_id: int) -> None:
        with self._lock:
            st = self._states.get(int(char_id or 0))
            if st is not None:
                st.session_token = ""
                st.session_expires_at = 0.0

    # -- hub capability & session helpers -----------------------------------

    def check_fc_list_supported(self, client: Any, hub_url: str) -> bool:
        """Public cached probe for ``fc_list`` capability (used before alt ESI polls)."""
        return self._check_fc_list_supported(client, hub_url, self._clock())

    def _check_fc_list_supported(self, client: Any, hub_url: str, now: float) -> bool:
        norm_url = str(hub_url or "").strip().rstrip("/")
        with self._lock:
            if (
                self._health_cache_url == norm_url
                and self._health_supports_fc_list is not None
            ):
                ttl = HEALTH_CACHE_TTL_S if self._health_supports_fc_list else HEALTH_NO_CACHE_TTL_S
                if (now - self._health_cache_at) < ttl:
                    return self._health_supports_fc_list
        try:
            data = client.health()
        except Exception as exc:
            status = int(getattr(exc, "status", 0) or 0)
            if status == 404:
                # Public pilot port or old hub without /fc/v1/health (cache 1 hour).
                with self._lock:
                    self._health_cache_url = norm_url
                    self._health_cache_at = now
                    self._health_supports_fc_list = False
                return False
            # Transient unreachable / 5xx: do not cache permanently; skip this tick.
            log.debug("[cofc-link] health probe failed (status=%s)", status)
            return False
        feats = data.get("features") if isinstance(data, dict) else None
        supported = isinstance(feats, (list, tuple, set, frozenset)) and ("fc_list" in feats)
        with self._lock:
            self._health_cache_url = norm_url
            self._health_cache_at = now
            self._health_supports_fc_list = supported
        return supported

    def _resolve_org_id(
        self,
        hub_url: str,
        get_my_org_id: Callable[[], str] | None,
        now: float,
    ) -> str:
        if get_my_org_id is None:
            return ""
        norm_url = str(hub_url or "").strip().rstrip("/")
        with self._lock:
            if (
                self._org_id_cache_url == norm_url
                and self._org_id_cache_val
                and (now - self._org_id_cache_at) < HEALTH_CACHE_TTL_S
            ):
                return self._org_id_cache_val
        try:
            val = str(get_my_org_id() or "").strip()
        except Exception:
            val = ""
        if val:
            with self._lock:
                self._org_id_cache_url = norm_url
                self._org_id_cache_val = val
                self._org_id_cache_at = now
        return val

    def _ensure_session(
        self,
        char_id: int,
        auth: Any,
        client: Any,
        now: float,
        *,
        force_login: bool = False,
        on_warn_missing_scope: Callable[[str], None] | None = None,
    ) -> str:
        with self._lock:
            st = self._states.get(char_id)
            if st is None:
                cname = str(getattr(auth, "character_name", "") or "").strip()
                st = _CharLinkState(char_id=char_id, char_name=cname)
                self._states[char_id] = st
            if not force_login:
                if st.session_token and now < (st.session_expires_at - 30.0):
                    return st.session_token
                if now < st.not_listed_until:
                    return ""
                if now < st.login_retry_after:
                    return ""
            char_name = st.char_name or str(getattr(auth, "character_name", "") or "")
            already_warned = st.missing_online_warned

        if hub_identity.is_small_token_disabled() or not hub_identity.is_default_eve_app(auth):
            return ""

        has_online = hub_identity.auth_has_online_scope(auth)
        if has_online is False:
            if not already_warned:
                with self._lock:
                    st.missing_online_warned = True
                if on_warn_missing_scope is not None:
                    try:
                        on_warn_missing_scope(char_name)
                    except Exception:
                        log.debug("[cofc-link] missing-scope callback raised", exc_info=True)
            return ""

        eve_jwt = hub_identity.request_hub_identity_jwt(auth, force_refresh=False)
        if not eve_jwt:
            with self._lock:
                st.login_retry_after = now + LOGIN_RETRY_BACKOFF_S
            return ""
        # Defense in depth (HubClient.cofc_login enforces the same guard).
        if not hub_identity.is_allowed_hub_identity_jwt(eve_jwt):
            with self._lock:
                st.login_retry_after = now + LOGIN_RETRY_BACKOFF_S
            return ""

        resp: Any = None
        for attempt in range(2):
            try:
                resp = client.cofc_login(eve_jwt)
                break
            except Exception as exc:
                status = int(getattr(exc, "status", 0) or 0)
                code = str(getattr(exc, "code", "") or "").strip().lower()
                detail = str(getattr(exc, "detail", "") or "").strip().lower()
                if status == 401 and attempt == 0:
                    # Hub rejected the cached small token; refresh from EVE once.
                    eve_jwt = hub_identity.request_hub_identity_jwt(auth, force_refresh=True)
                    if eve_jwt and hub_identity.is_allowed_hub_identity_jwt(eve_jwt):
                        continue
                with self._lock:
                    st.session_token = ""
                    st.session_expires_at = 0.0
                    if status == 403 and (code == "not_listed" or detail == "not listed"):
                        st.not_listed_until = now + NOT_LISTED_BACKOFF_S
                    else:
                        # Includes Q1 503 (keys unavailable): keep cached small token untouched and retry later quietly.
                        st.login_retry_after = now + LOGIN_RETRY_BACKOFF_S
                return ""

        raw_tok = str((resp or {}).get("token") or "").strip() if isinstance(resp, dict) else ""
        if not raw_tok:
            with self._lock:
                st.login_retry_after = now + LOGIN_RETRY_BACKOFF_S
            return ""
        try:
            expires_in = float(
                (resp or {}).get("expires_in", hub_protocol.COFC_SESSION_TTL_S)
                or hub_protocol.COFC_SESSION_TTL_S
            )
        except (TypeError, ValueError):
            expires_in = float(hub_protocol.COFC_SESSION_TTL_S)
        with self._lock:
            st.session_token = raw_tok
            st.session_expires_at = now + max(60.0, expires_in)
            st.not_listed_until = 0.0
            st.login_retry_after = 0.0
        return raw_tok

    @staticmethod
    def _pick_room(rooms: list[dict[str, Any]], fleet_id: int) -> dict[str, Any] | None:
        if not isinstance(rooms, list) or not rooms:
            return None
        matching: list[dict[str, Any]] = []
        unbound: list[dict[str, Any]] = []
        for r in rooms:
            if not isinstance(r, dict) or not str(r.get("room_id") or "").strip():
                continue
            # Q2: new_link=False means roster is older than 15 min (keep for
            # key-room 2-min monitoring, never start a new link there). Missing defaults True.
            if r.get("new_link") is False:
                continue
            rfid = r.get("eve_fleet_id")
            if rfid is None:
                unbound.append(r)
                continue
            try:
                if int(rfid) == int(fleet_id):
                    matching.append(r)
            except (TypeError, ValueError):
                continue
        # S6: never auto-link a room bound to a different fleet ID.
        if matching:
            return matching[0]
        return unbound[0] if unbound else None

    def _poll_rooms_with_relogin(
        self,
        char_id: int,
        auth: Any,
        client: Any,
        now: float,
        *,
        on_warn_missing_scope: Callable[[str], None] | None = None,
    ) -> tuple[str, list[dict[str, Any]] | None]:
        """Return ``(status, rooms)`` where status is ``'ok'``, ``'not_listed'``, or ``'error'``."""
        tok = self._ensure_session(
            char_id, auth, client, now, on_warn_missing_scope=on_warn_missing_scope
        )
        if not tok:
            with self._lock:
                st = self._states.get(char_id)
                not_listed = bool(st is not None and now < st.not_listed_until)
            return ("not_listed" if not_listed else "error"), None
        try:
            return "ok", client.cofc_rooms(tok)
        except Exception as exc:
            status = int(getattr(exc, "status", 0) or 0)
            if status in (401, 403):
                self.clear_char_session(char_id)
                new_tok = self._ensure_session(
                    char_id,
                    auth,
                    client,
                    now,
                    force_login=True,
                    on_warn_missing_scope=on_warn_missing_scope,
                )
                if not new_tok:
                    with self._lock:
                        st = self._states.get(char_id)
                        not_listed = bool(st is not None and now < st.not_listed_until)
                    return ("not_listed" if not_listed else "error"), None
                try:
                    return "ok", client.cofc_rooms(new_tok)
                except Exception:
                    return "error", None
            return "error", None

    # -- main worker tick ---------------------------------------------------

    def tick(
        self,
        *,
        enabled: bool,
        hub_url: str,
        client: Any,
        current_room: dict[str, Any] | None,
        has_org_key: bool,
        get_my_org_id: Callable[[], str] | None = None,
        get_auth_for_char: Callable[[int], Any],
        get_open_char_keys: Callable[[], set[str]] | None = None,
        on_join_session: Callable[[dict[str, Any], str, int, str], None],
        on_join_org_key: Callable[[dict[str, Any], int, str], None],
        on_quiet_detach: Callable[[str], None],
        on_warn_missing_scope: Callable[[str], None] | None = None,
        boss_first_char_id: int = 0,
    ) -> str:
        """Run one off-UI auto-link check. Returns a short status string."""
        if not enabled or not str(hub_url or "").strip():
            return "disabled"
        now = self._clock()

        # Monitor an open room that FCTool auto-joined (session OR org FC key).
        if isinstance(current_room, dict) and current_room.get("room_id"):
            is_auto = bool(
                current_room.get("_auto_linked")
                or current_room.get("_auto_linked_with_key")
                or current_room.get("is_cofc_session")
            )
            if not is_auto:
                return "room_open"
            rid = str(current_room.get("room_id") or "").strip()
            # S1: if the linked character's own poll shows a different fleet ID
            # for >= KEY_ROOM_MISSING_GRACE_S (2 min), detach quietly so search finds the new room.
            room_fid_raw = current_room.get("eve_fleet_id")
            try:
                room_fid = int(room_fid_raw) if room_fid_raw is not None else None
            except (TypeError, ValueError):
                room_fid = None
            linked_cid_raw = current_room.get("_auto_linked_char_id")
            with self._lock:
                linked_cid = int(linked_cid_raw or 0) or self._key_room_char_id or self._active_session_char_id
                cur_entry = self._member_fleets.get(linked_cid) if linked_cid else None
                cur_fid = cur_entry[0] if cur_entry is not None else None
                mismatch = bool(room_fid is not None and cur_fid is not None and cur_fid != room_fid)
                if mismatch:
                    if self._fleet_mismatch_room_id != rid or self._fleet_mismatch_since is None:
                        self._fleet_mismatch_room_id = rid
                        self._fleet_mismatch_since = now
                        detach_mismatch = False
                    else:
                        detach_mismatch = (now - self._fleet_mismatch_since) >= KEY_ROOM_MISSING_GRACE_S
                else:
                    if self._fleet_mismatch_room_id == rid:
                        self._fleet_mismatch_room_id = ""
                        self._fleet_mismatch_since = None
                    detach_mismatch = False
            if detach_mismatch:
                self.reset_room_tracking()
                on_quiet_detach(rid)
                return "detached_fleet_changed"
            if not current_room.get("_auto_linked_with_key"):
                return "monitoring_session_room"
            with self._lock:
                if self._key_room_id != rid:
                    self._key_room_id = rid
                    self._key_room_missing_since = None
                    self._key_room_last_poll_at = now
                    return "monitoring_key_room"
                if (now - self._key_room_last_poll_at) < ROOMS_POLL_INTERVAL_S:
                    return "monitoring_key_room"
                self._key_room_last_poll_at = now
                char_id = self._key_room_char_id
            auth = get_auth_for_char(char_id) if char_id else None
            if auth is None:
                return "monitoring_key_room"
            if not self._check_fc_list_supported(client, hub_url, now):
                return "unsupported"
            poll_status, rooms = self._poll_rooms_with_relogin(
                char_id, auth, client, now, on_warn_missing_scope=on_warn_missing_scope
            )
            if poll_status == "error":
                # No answer from the hub is NOT "missing".
                return "monitoring_key_room"
            if poll_status == "not_listed":
                self.reset_room_tracking()
                on_quiet_detach(rid)
                return "detached_not_listed"
            present = any(
                isinstance(r, dict) and str(r.get("room_id") or "").strip() == rid
                for r in (rooms or ())
            )
            if present:
                with self._lock:
                    self._key_room_missing_since = None
                return "monitoring_key_room"
            detach_now = False
            with self._lock:
                if self._key_room_missing_since is None:
                    self._key_room_missing_since = now
                elif (now - self._key_room_missing_since) >= KEY_ROOM_MISSING_GRACE_S:
                    detach_now = True
            if detach_now:
                self.reset_room_tracking()
                on_quiet_detach(rid)
                return "detached_missing"
            return "key_room_grace"

        if not self._check_fc_list_supported(client, hub_url, now):
            return "unsupported"

        open_keys: set[str] | None = None
        if get_open_char_keys is not None:
            try:
                raw_keys = get_open_char_keys()
                open_keys = {str(k or "").strip().casefold() for k in (raw_keys or ()) if str(k or "").strip()}
            except Exception:
                open_keys = None

        with self._lock:
            candidates = list(self._member_fleets.items())
            left_ids = set(self._left_fleet_ids)
        if not candidates:
            return "idle"

        # Put own fleet boss first when requested.
        if boss_first_char_id:
            candidates.sort(key=lambda item: (0 if item[0] == boss_first_char_id else 1, item[0]))
        else:
            candidates.sort(key=lambda item: item[0])

        for char_id, (fleet_id, char_name) in candidates:
            if fleet_id in left_ids:
                continue
            if open_keys is not None and char_name.casefold() not in open_keys:
                continue
            auth = get_auth_for_char(char_id)
            if auth is None or not hub_identity.is_default_eve_app(auth):
                continue
            with self._lock:
                st = self._states.get(char_id)
                if st is None:
                    st = _CharLinkState(char_id=char_id, char_name=char_name)
                    self._states[char_id] = st
                poll_due = (now - st.last_rooms_poll_at) >= ROOMS_POLL_INTERVAL_S
            tok = self._ensure_session(
                char_id,
                auth,
                client,
                now,
                on_warn_missing_scope=on_warn_missing_scope,
            )
            if not tok:
                continue
            if not poll_due:
                continue
            with self._lock:
                st.last_rooms_poll_at = now
            try:
                rooms = client.cofc_rooms(tok)
            except Exception as exc:
                status = int(getattr(exc, "status", 0) or 0)
                if status in (401, 403):
                    self.clear_char_session(char_id)
                    tok = self._ensure_session(
                        char_id,
                        auth,
                        client,
                        now,
                        force_login=True,
                        on_warn_missing_scope=on_warn_missing_scope,
                    )
                    if not tok:
                        continue
                    try:
                        rooms = client.cofc_rooms(tok)
                    except Exception:
                        continue
                else:
                    continue
            chosen = self._pick_room(rooms, fleet_id)
            if chosen is None:
                continue
            chosen_fid = chosen.get("eve_fleet_id")
            try:
                if chosen_fid is not None and int(chosen_fid) in left_ids:
                    continue
            except (TypeError, ValueError):
                pass
            if has_org_key:
                my_org_id = self._resolve_org_id(hub_url, get_my_org_id, now)
                room_org_id = str(chosen.get("org_id") or "").strip()
                if my_org_id and room_org_id and room_org_id == my_org_id:
                    on_join_org_key(chosen, char_id, char_name)
                    return "joined_key"
            on_join_session(chosen, tok, char_id, char_name)
            return "joined_session"
        return "idle"

    def recover_session_auth_lost(
        self,
        room_id: str,
        char_id: int,
        *,
        hub_url: str,
        client: Any,
        get_auth_for_char: Callable[[int], Any],
        on_replace_token: Callable[[str, str], None],
        on_quiet_detach: Callable[[str], None],
        on_warn_missing_scope: Callable[[str], None] | None = None,
    ) -> bool:
        """Attempt one silent re-login after 401/403/revoked on a session room."""
        rid = str(room_id or "").strip()
        cid = int(char_id or 0)
        now = self._clock()
        self.clear_char_session(cid)
        # S2: enforce at most one recovery attempt per room per RECOVER_COOLDOWN_S (60 s).
        if rid:
            with self._lock:
                last_at = self._recover_last_at.get(rid, -1e9)
                if (now - last_at) < RECOVER_COOLDOWN_S:
                    too_soon = True
                else:
                    self._recover_last_at[rid] = now
                    too_soon = False
            if too_soon:
                self.reset_room_tracking()
                on_quiet_detach(rid)
                return False
        auth = get_auth_for_char(cid) if cid else None
        if (
            not rid
            or auth is None
            or not self._check_fc_list_supported(client, hub_url, now)
        ):
            self.reset_room_tracking()
            on_quiet_detach(rid)
            return False
        new_tok = self._ensure_session(
            cid,
            auth,
            client,
            now,
            force_login=True,
            on_warn_missing_scope=on_warn_missing_scope,
        )
        if not new_tok:
            self.reset_room_tracking()
            on_quiet_detach(rid)
            return False
        try:
            rooms = client.cofc_rooms(new_tok)
        except Exception:
            self.reset_room_tracking()
            on_quiet_detach(rid)
            return False
        # S2: new_link=False means roster is older than 15 min -> cannot start new link stream.
        still_allowed = any(
            isinstance(r, dict)
            and str(r.get("room_id") or "").strip() == rid
            and r.get("new_link") is not False
            for r in (rooms or ())
        )
        if not still_allowed:
            self.reset_room_tracking()
            on_quiet_detach(rid)
            return False
        on_replace_token(rid, new_tok)
        return True
