"""FCToolPilot character checks: Save my implants + Watch my ozone & fuel.

Pure stdlib + local domain modules (NO ``fc_gui``, ``info_tiles``, ``pygame``,
or ``tkinter`` imports). Runs a single stoppable daemon poller over
EVE-authenticated pilot accounts using the 5 minimal read-only ESI scopes.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from typing import Any

import implant_reminder
import overlay_rules
import ozone_watch
import ship_classes
import system_coords
from app_log import get_logger

log = get_logger(__name__)

# Minimal read-only ESI scopes for FCToolPilot (A1 single-tier decision).
# NO fleet, mail, contacts, structures, fittings, skills, or write scopes.
SCOPE_LOCATION = "esi-location.read_location.v1"
SCOPE_SHIP = "esi-location.read_ship_type.v1"
SCOPE_ONLINE = "esi-location.read_online.v1"
SCOPE_IMPLANTS = "esi-clones.read_implants.v1"
SCOPE_ASSETS = "esi-assets.read_assets.v1"

PILOT_EVE_SCOPES: tuple[str, ...] = (
    SCOPE_LOCATION,
    SCOPE_SHIP,
    SCOPE_ONLINE,
    SCOPE_IMPLANTS,
    SCOPE_ASSETS,
)

# Downscoped identity-only scope sent to the Hub (Y7).
HUB_IDENTITY_SCOPE = SCOPE_ONLINE
HUB_ALLOWED_SCOPES: frozenset[str] = frozenset({HUB_IDENTITY_SCOPE})

# Offline characters with no open EVE client window are probed for /online/
# at most once per minute (Y30).
_OFFLINE_ONLINE_POLL_S = 60.0

# Tile-data ESI cadences (match FCTool's _OVERLAY_* intervals).
_TILE_LOC_EVERY_S = 10.0
_TILE_SHIP_EVERY_S = 30.0
_TILE_ONLINE_EVERY_S = 60.0
_STATUS_STALE_S = 300.0

PILOT_PRIVACY_NOTE = (
    "EVE login can read: location, ship, online status, active implants, and "
    "assets (for local alerts and doctrine fit checks). Your fitted modules are "
    "compared locally on this PC. While linked, FCToolPilot sends telemetry, "
    "fit check results (hull, matching fit, and missing module names, when "
    "checked), and any scout intel reports you send. With an EVE login, a "
    "short-lived sign-in token that can only read your online status is sent "
    "to the hub to prove who the pilot is; your full EVE login, raw skills, "
    "implants, and assets stay on this PC."
)


def is_allowed_hub_identity_jwt(token: Any) -> bool:
    """Hard pre-send guard for any EVE JWT leaving FCToolPilot to a Hub.

    Decodes the JWT payload locally and allows ONLY ``scp`` claims whose
    scopes are a subset of ``HUB_ALLOWED_SCOPES`` (empty or solely
    ``esi-location.read_online.v1``). Returns False if any extra scope is
    present or if the JWT cannot be decoded to confirm its scopes.
    """
    if not isinstance(token, str):
        return False
    parts = token.strip().split(".")
    if len(parts) != 3 or not all(parts):
        return False
    try:
        payload_b64 = parts[1]
        padding = (-len(payload_b64)) % 4
        if padding:
            payload_b64 += "=" * padding
        raw = base64.urlsafe_b64decode(payload_b64.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(payload, dict):
        return False
    scp = payload.get("scp")
    if scp is None:
        scopes: set[str] = set()
    elif isinstance(scp, str):
        scopes = {s for s in scp.split() if s}
    elif isinstance(scp, (list, tuple)):
        if not all(isinstance(s, str) for s in scp):
            return False
        scopes = {s for s in scp if s}
    else:
        return False
    return scopes <= HUB_ALLOWED_SCOPES


def _default_open_char_keys() -> set[str]:
    """Return casefolded names of characters with an open EVE client window."""
    try:
        import eve_client_tracker

        return {
            c.key.casefold()
            for c in eve_client_tracker.find_clients()
            if not c.is_login and c.key
        }
    except Exception:
        log.debug("[pilot-checks] open EVE client lookup failed", exc_info=True)
        return set()

IMPLANT_TOOLTIP_BASE = (
    "Pops up a brief message over the EVE client reminding you to "
    "remove your implants when you dock at your staging system -- and "
    "when a character logs in wearing implants worth pulling, wherever "
    "it is."
)

_OZONE_LOGIN_GRACE_S = 120.0


_MISSING = object()


def read_pilot_scopes(auth: Any) -> set[str] | None:
    """Non-blocking read of granted scopes for *auth*.

    Checks in-memory ``_access_token`` (decoded via ``_decode_jwt_payload`` /
    ``_scopes_from_payload``) and cached ``_last_scopes`` without ever reading
    ``auth.access_token`` (zero SSO POSTs on the Tk thread or while both toggles
    are OFF). Returns ``None`` when unknown/offline (``_refresh_token`` present
    but no token or cached scope set in memory). Falls back to ``has_scope``
    only for simple test doubles lacking ``ESIAuth`` token attributes.
    """
    if auth is None:
        return set()
    raw_at = getattr(auth, "_access_token", _MISSING)
    raw_rt = getattr(auth, "_refresh_token", _MISSING)
    raw_last = getattr(auth, "_last_scopes", _MISSING)
    if (raw_at is not _MISSING) or (raw_rt is not _MISSING) or (raw_last is not _MISSING):
        token = None if raw_at is _MISSING else raw_at
        if isinstance(token, str) and token:
            decoder = getattr(auth, "_decode_jwt_payload", None)
            extractor = getattr(auth, "_scopes_from_payload", None)
            if callable(decoder) and callable(extractor):
                try:
                    payload = decoder(token)
                    scopes = extractor(payload)
                    if payload and isinstance(scopes, (set, frozenset)):
                        try:
                            auth._last_scopes = frozenset(scopes)
                        except Exception:
                            pass
                    return set(scopes) if scopes is not None else set()
                except Exception:
                    pass
        cached = None if raw_last is _MISSING else raw_last
        if cached is not None:
            try:
                return set(cached)
            except TypeError:
                pass
        rt = None if raw_rt is _MISSING else raw_rt
        if rt:
            return None
        return set()
    checker = getattr(auth, "has_scope", None)
    if not callable(checker):
        return set()
    out: set[str] = set()
    for scope in PILOT_EVE_SCOPES:
        try:
            if checker(scope):
                out.add(scope)
        except Exception:
            continue
    return out


def _has_scope(auth: Any, scope: str) -> bool:
    granted = read_pilot_scopes(auth)
    if granted is None:
        return False
    return scope in granted


def missing_pilot_scopes(auth: Any, *, scopes: Any = _MISSING) -> list[str] | None:
    """Return any of ``PILOT_EVE_SCOPES`` missing from ``auth``, or ``None`` if unknown."""
    granted = read_pilot_scopes(auth) if scopes is _MISSING else scopes
    if granted is None:
        return None
    return [scope for scope in PILOT_EVE_SCOPES if scope not in granted]


def _char_name_of(key_hint: str, auth: Any) -> str:
    name = str(getattr(auth, "character_name", "") or "").strip()
    if name:
        return name
    return str(key_hint or "").strip()


class PilotCharChecks:
    """Background poller bridging authenticated pilot accounts to
    ``implant_reminder.ImplantReminder`` and ``ozone_watch.WatchState``.

    All UI callbacks are invoked via ``post_ui(fn, *args)`` using positional
    arguments only (no ``**kwargs``).
    """

    def __init__(
        self,
        config_provider,
        get_accounts,
        post_ui,
        on_implant_toast,
        on_ozone_toast,
        on_status_change=None,
        *,
        poll_interval_s: float = 10.0,
        clock=time.monotonic,
        get_open_char_keys=None,
        on_fit_check=None,
        is_tiles_active=None,
        overlay_states=None,
        overlay_state_ts=None,
        on_tile_implants=None,
        on_tile_clear=None,
    ) -> None:
        self._config_provider = config_provider
        self._get_accounts = get_accounts
        self._post_ui = post_ui
        self._on_implant_toast = on_implant_toast
        self._on_ozone_toast = on_ozone_toast
        self._on_status_change = on_status_change
        self._on_fit_check = on_fit_check
        self._is_tiles_active = is_tiles_active
        self._overlay_states_ref = overlay_states
        self._overlay_state_ts_ref = overlay_state_ts
        self._on_tile_implants = on_tile_implants
        self._on_tile_clear = on_tile_clear
        self._poll_interval_s = max(0.5, float(poll_interval_s))
        self._clock = clock
        self._get_open_char_keys = get_open_char_keys

        # Tile-info polling state (strictly local, never leaves this PC).
        self._tile_lock = threading.Lock()
        self._tile_gen: dict[str, int] = {}
        self._tile_last_loc_ts: dict[str, float] = {}
        self._tile_last_ship_ts: dict[str, float] = {}
        self._tile_last_online_ts: dict[str, float] = {}

        # Step 5: fit compliance state (1h ESI assets cache + Last-Modified/Expires; zero ESI when disabled)
        self._fit_check_lock = threading.Lock()
        self._doctrine_fits: dict[str, Any] | None = None
        self._doctrine_gen: int = 0
        # PILOT-2: keep doctrine fits and generation per pilot_key.
        self._doctrine_fits_by_pilot: dict[str, dict[str, Any] | None] = {}
        self._doctrine_gen_by_pilot: dict[str, int] = {}
        self._fit_check_enabled: bool = True
        self._fit_check_last_key: dict[str, tuple[int, int, int]] = {}  # char_key -> (doc_gen, doc_ver, ship_item_id)
        self._fit_check_last_ts: dict[str, float] = {}
        self._fit_check_err_until: dict[str, float] = {}
        self._fit_check_results: dict[str, dict[str, Any]] = {}
        self._fit_assets_cache: dict[str, tuple[list[dict[str, Any]], float | None, float, float]] = {}  # key -> (assets, last_mod_ts, expires_ts, fetched_wall_ts)

        self._stop_ev: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()

        # Lazy ImplantReminder
        self._implant_reminder: implant_reminder.ImplantReminder | None = None
        self._implant_lock = threading.Lock()

        # Lazy lock-guarded ozone watch state
        self._ozone_lock = threading.RLock()
        self._ozone_state: ozone_watch.WatchState | None = None
        self._ozone_prev: dict[str, tuple[bool | None, bool | None]] = {}
        self._ozone_ship: dict[str, tuple[int | None, int]] = {}
        self._ozone_asset_cache: dict[tuple[str, int], tuple[float, ozone_watch.ShipCargo]] = {}
        self._ozone_started_at: float | None = None
        self._ozone_scope_logged: set[str] = set()

        # Lazy offline TypeCatalog (bundled fit_types.json only, zero ESI)
        self._catalog = None
        self._catalog_lock = threading.Lock()

        # Per-character UI status snapshot keyed by casefold()
        self._status_lock = threading.Lock()
        self._status: dict[str, dict[str, Any]] = {}
        self._status_field_ts: dict[str, dict[str, float]] = {}

        # Per-character /online/ throttle cache for offline windows (Y30)
        self._online_cache_lock = threading.Lock()
        self._last_online_check: dict[str, float] = {}
        self._last_online_value: dict[str, bool | None] = {}

    # -- lazy helpers -------------------------------------------------------

    def _safe_config(self) -> dict[str, Any]:
        try:
            cfg = self._config_provider()
            return cfg if isinstance(cfg, dict) else {}
        except Exception:
            return {}

    def _ensure_implant_reminder(self) -> implant_reminder.ImplantReminder:
        with self._implant_lock:
            if self._implant_reminder is None:
                self._implant_reminder = implant_reminder.ImplantReminder(
                    config_provider=self._safe_config,
                    implants_provider=lambda a: a.get_implants(),
                    on_remind=lambda k, n, names: self._post_ui(
                        self._on_implant_toast, k, n, names, False
                    ),
                    on_login_remind=lambda k, n, names: self._post_ui(
                        self._on_implant_toast, k, n, names, True
                    ),
                    resolve_system_name=system_coords.resolve_name,
                    clock=self._clock,
                )
            return self._implant_reminder

    def _ensure_catalog(self):
        with self._catalog_lock:
            if self._catalog is None:
                try:
                    from type_catalog import TypeCatalog

                    self._catalog = TypeCatalog(esi=None)
                except Exception:
                    log.warning("[pilot-checks] offline TypeCatalog unavailable", exc_info=True)
                    return None
            return self._catalog

    def _ozone_watch_state(self, cfg: dict[str, Any]) -> ozone_watch.WatchState:
        with self._ozone_lock:
            if self._ozone_state is None:
                self._ozone_state = ozone_watch.WatchState(
                    min_activations=int(cfg["min_activations"]),
                )
            else:
                self._ozone_state.min_activations = int(cfg["min_activations"])
            return self._ozone_state

    def _snapshot_accounts(self) -> list[tuple[str, str, Any]]:
        try:
            raw = self._get_accounts()
        except Exception:
            log.warning("[pilot-checks] get_accounts failed", exc_info=True)
            return []
        entries: list[tuple[str, str, Any]] = []
        seen: set[str] = set()
        if isinstance(raw, dict):
            items = list(raw.items())
        elif raw is None:
            items = []
        else:
            items = [("", acct) for acct in raw]
        for key_hint, auth in items:
            if auth is None or not getattr(auth, "is_authenticated", False):
                continue
            name = _char_name_of(str(key_hint), auth)
            if not name:
                continue
            key = name.casefold()
            if key in seen:
                continue
            seen.add(key)
            entries.append((key, name, auth))
        return entries

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            stop_ev = threading.Event()
            self._stop_ev = stop_ev
            t = threading.Thread(
                target=self._run_loop,
                args=(stop_ev,),
                daemon=True,
                name="pilot-char-checks",
            )
            self._thread = t
            t.start()

    def stop(self, timeout: float = 2.0) -> None:
        with self._lifecycle_lock:
            stop_ev = self._stop_ev
            t = self._thread
            self._stop_ev = None
            self._thread = None
        if stop_ev is not None:
            stop_ev.set()
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

    def _run_loop(self, stop_ev: threading.Event) -> None:
        while not stop_ev.is_set():
            try:
                self.poll_once()
            except Exception:
                log.exception("[pilot-checks] poll_once failed")
            stop_ev.wait(self._poll_interval_s)

    # -- pruning / resets / snooze / status ---------------------------------

    def _ozone_prune(self, live_keys: set[str]) -> None:
        with self._ozone_lock:
            gone = [k for k in self._ozone_prev if k not in live_keys]
            state = self._ozone_state
            for key in gone:
                self._ozone_prev.pop(key, None)
                self._ozone_ship.pop(key, None)
                self._ozone_scope_logged.discard(key)
                if state is not None:
                    state.forget(key)
            # Also drop any ship/cache entries for departed keys even if not in _ozone_prev.
            stale_ships = [k for k in self._ozone_ship if k not in live_keys]
            for key in stale_ships:
                self._ozone_ship.pop(key, None)
            stale_cache = [ck for ck in self._ozone_asset_cache if ck[0] not in live_keys]
            for ck in stale_cache:
                self._ozone_asset_cache.pop(ck, None)

    def reset_implant_logins(self) -> None:
        with self._implant_lock:
            rem = self._implant_reminder
        if rem is not None:
            rem.reset_logins()

    def reset_ozone_state(self) -> None:
        with self._ozone_lock:
            self._ozone_prev.clear()
            self._ozone_asset_cache.clear()
            self._ozone_state = None
            self._ozone_started_at = None

    def _resolve_overlay_dicts(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        st_ref = self._overlay_states_ref
        ts_ref = self._overlay_state_ts_ref
        ov_states = st_ref() if callable(st_ref) else st_ref
        ov_ts = ts_ref() if callable(ts_ref) else ts_ref
        return (
            ov_states if isinstance(ov_states, dict) else None,
            ov_ts if isinstance(ov_ts, dict) else None,
        )

    def _safe_tile_clear(self, key: str) -> None:
        cb = self._on_tile_clear
        if callable(cb):
            try:
                cb(key)
            except Exception:
                log.debug("[pilot-checks] on_tile_clear failed for %s", key, exc_info=True)

    def forget_character(self, key: str) -> None:
        """Immediately drop tile/status/online state for *key* and invalidate in-flight replies."""
        k = str(key or "").strip().casefold()
        if not k:
            return
        ov_states, ov_ts = self._resolve_overlay_dicts()
        with self._tile_lock:
            self._tile_gen[k] = self._tile_gen.get(k, 0) + 1
            self._tile_last_loc_ts.pop(k, None)
            self._tile_last_ship_ts.pop(k, None)
            self._tile_last_online_ts.pop(k, None)
            if ov_states is not None:
                ov_states.pop(k, None)
            if ov_ts is not None:
                ov_ts.pop(k, None)
        self._safe_tile_clear(k)
        self.clear_status(k)
        with self._online_cache_lock:
            self._last_online_check.pop(k, None)
            self._last_online_value.pop(k, None)

    def forget_all_characters(self) -> None:
        ov_states, ov_ts = self._resolve_overlay_dicts()
        keys: set[str] = set()
        with self._tile_lock:
            keys.update(self._tile_last_loc_ts.keys())
            keys.update(self._tile_last_ship_ts.keys())
            keys.update(self._tile_last_online_ts.keys())
            keys.update(self._tile_gen.keys())
            if ov_states is not None:
                keys.update(ov_states.keys())
            if ov_ts is not None:
                keys.update(ov_ts.keys())
        for k in list(keys):
            self.forget_character(k)

    def _tile_prune(self, live_keys: set[str]) -> None:
        ov_states, ov_ts = self._resolve_overlay_dicts()
        dropped: set[str] = set()
        with self._tile_lock:
            for d in (self._tile_last_loc_ts, self._tile_last_ship_ts, self._tile_last_online_ts):
                for k in [k for k in d if k not in live_keys]:
                    d.pop(k, None)
                    dropped.add(k)
            if ov_states is not None:
                for k in [k for k in list(ov_states.keys()) if k not in live_keys]:
                    ov_states.pop(k, None)
                    dropped.add(k)
            if ov_ts is not None:
                for k in [k for k in list(ov_ts.keys()) if k not in live_keys]:
                    ov_ts.pop(k, None)
                    dropped.add(k)
            for k in dropped:
                self._tile_gen[k] = self._tile_gen.get(k, 0) + 1
        for k in dropped:
            self._safe_tile_clear(k)

    def clear_status(self, key: str) -> None:
        """Drop cached status for *key* so re-authorize updates UI immediately."""
        k = str(key or "").strip().casefold()
        if not k:
            return
        with self._status_lock:
            self._status.pop(k, None)
            self._status_field_ts.pop(k, None)

    def snooze_implant(self, key: str) -> None:
        with self._implant_lock:
            rem = self._implant_reminder
        if rem is not None:
            rem.snooze(key)

    def status_snapshot(self) -> dict[str, dict[str, Any]]:
        with self._status_lock:
            return {
                k: {
                    **v,
                    "missing_scopes": (
                        None
                        if v.get("missing_scopes") is None
                        else list(v["missing_scopes"])
                    ),
                }
                for k, v in self._status.items()
            }

    # -- polling ------------------------------------------------------------

    def set_doctrine_fits(
        self,
        payload: dict[str, Any] | None,
        *,
        pilot_key: str | None = None,
    ) -> None:
        """Update the downloaded active-doctrine fits payload for local comparison.

        AP5: Always bumps generation when payload or version changes so pilots
        re-compare from cached assets and re-send after a hub restart.
        PILOT-2: When ``pilot_key`` is given, update only that pilot's doctrine.
        """
        with self._fit_check_lock:
            new_p = dict(payload) if isinstance(payload, dict) else None
            if pilot_key is not None:
                pk = str(pilot_key or "").strip().casefold()
                prev = self._doctrine_fits_by_pilot.get(pk)
                self._doctrine_fits_by_pilot[pk] = new_p
                if new_p != prev or new_p is not None:
                    self._doctrine_gen_by_pilot[pk] = self._doctrine_gen_by_pilot.get(pk, 0) + 1
                return
            if new_p != self._doctrine_fits:
                self._doctrine_fits = new_p
                self._doctrine_gen += 1
            elif new_p is not None:
                # Re-received after hub restart -> force re-send on next poll.
                self._doctrine_gen += 1

    def _doctrine_for_pilot_locked(self, key: str) -> tuple[dict[str, Any] | None, int]:
        pk = str(key or "").strip().casefold()
        if pk in self._doctrine_fits_by_pilot:
            return self._doctrine_fits_by_pilot[pk], self._doctrine_gen_by_pilot.get(pk, 0)
        return self._doctrine_fits, self._doctrine_gen

    def set_fit_check_enabled(self, enabled: bool) -> None:
        with self._fit_check_lock:
            self._fit_check_enabled = bool(enabled)

    def resend_last_fit_check(self, pilot_key: str) -> bool:
        """AW11/PILOT-7: re-emit the last stored fit_check result if enabled and
        it still matches the pilot's current doctrine version."""
        if not self._fit_check_is_enabled():
            return False
        pk = str(pilot_key or "").strip().casefold()
        if not pk:
            return False
        with self._fit_check_lock:
            doc_payload, _doc_gen = self._doctrine_for_pilot_locked(pk)
            if not isinstance(doc_payload, dict):
                return False
            doc_ver = int(doc_payload.get("version", 0) or 0)
            res = self._fit_check_results.get(pk)
            if not isinstance(res, dict):
                return False
            if int(res.get("doctrine_version", -1) or -1) != doc_ver:
                return False
            payload = dict(res)
        cb = getattr(self, "_on_fit_check", None)
        if callable(cb):
            cb(pk, payload)
            return True
        return False

    def _fit_check_is_enabled(self) -> bool:
        cfg = self._safe_config()
        cc = cfg.get("char_checks")
        if isinstance(cc, dict) and "fit_check_enabled" in cc:
            return bool(cc.get("fit_check_enabled"))
        with self._fit_check_lock:
            return self._fit_check_enabled

    @staticmethod
    def _parse_http_date(raw: Any) -> float | None:
        if not raw or not isinstance(raw, str):
            return None
        try:
            import email.utils
            dt = email.utils.parsedate_to_datetime(raw.strip())
            if dt is None:
                return None
            return float(dt.timestamp())
        except Exception:
            return None

    def _fit_check_observe(
        self,
        key: str,
        name: str,
        ship: dict[str, Any] | None,
        auth: Any,
        now: float,
        *,
        wall_now: float | None = None,
    ) -> None:
        """Compare fitted ship modules locally against active doctrine.

        AP2: Uses real ``Last-Modified``/``Expires`` headers from ESI assets so
        ``data_age_s`` is honest and re-checks run when EVE's cache expires.
        AP8: Caches the asset list until ``Expires`` so doctrine changes never
        trigger duplicate full hangar downloads.
        """
        if not self._fit_check_is_enabled():
            return
        w_now = time.time() if wall_now is None else float(wall_now)
        with self._fit_check_lock:
            doc_payload, doc_gen = self._doctrine_for_pilot_locked(key)
            err_until = self._fit_check_err_until.get(key, 0.0)
        if not isinstance(doc_payload, dict) or now < err_until:
            return
        doc_ver = int(doc_payload.get("version", 0) or 0)
        if not isinstance(ship, dict):
            return
        try:
            hull_tid = int(ship.get("ship_type_id") or 0)
            ship_item_id = int(ship.get("ship_item_id") or 0)
        except (TypeError, ValueError):
            return
        if hull_tid <= 0 or ship_item_id <= 0:
            return

        cur_sig = (doc_gen, doc_ver, ship_item_id)
        with self._fit_check_lock:
            cached_assets = self._fit_assets_cache.get(key)
            prev_sig = self._fit_check_last_key.get(key)
            prev_res = self._fit_check_results.get(key)
        cache_valid = cached_assets is not None and w_now < float(cached_assets[2])
        # Already compared this exact doctrine+ship against currently valid ESI data?
        if prev_sig == cur_sig and cache_valid and prev_res is not None:
            return

        if cache_valid and cached_assets is not None:
            assets, last_mod_ts, expires_ts, fetched_wall_ts = cached_assets
        else:
            try:
                assets, complete = auth.get_assets(with_status=True)
            except Exception:
                with self._fit_check_lock:
                    self._fit_check_err_until[key] = now + 300.0
                return
            if not complete or not isinstance(assets, list):
                with self._fit_check_lock:
                    self._fit_check_err_until[key] = now + 300.0
                return
            hdrs = getattr(auth, "last_assets_headers", None) or {}
            last_mod_ts = self._parse_http_date(hdrs.get("last_modified"))
            expires_ts = self._parse_http_date(hdrs.get("expires"))
            if expires_ts is None or expires_ts <= w_now:
                expires_ts = w_now + 3600.0
            fetched_wall_ts = w_now
            with self._fit_check_lock:
                self._fit_assets_cache[key] = (assets, last_mod_ts, expires_ts, fetched_wall_ts)

        ref_ts = last_mod_ts if last_mod_ts is not None else fetched_wall_ts
        data_age_s = max(0.0, w_now - ref_ts)
        import fit_compliance
        cat = self._ensure_catalog()
        fitted = fit_compliance.extract_fitted_modules_from_assets(assets, ship_item_id, catalog=cat)
        hull_name = ""
        if cat is not None:
            try:
                hull_name = str(cat.resolve_name(hull_tid, offline=True) or "")
            except Exception:
                hull_name = ""
        res = fit_compliance.compare_ship_to_doctrine(
            hull_tid, hull_name, fitted, doc_payload, catalog=cat, data_age_s=data_age_s,
        )
        with self._fit_check_lock:
            self._fit_check_last_key[key] = cur_sig
            self._fit_check_last_ts[key] = now
            self._fit_check_results[key] = res
        cb = getattr(self, "_on_fit_check", None)
        if callable(cb):
            try:
                cb(key, dict(res))
            except Exception:
                pass

    @staticmethod
    def _read_online(auth: Any) -> bool | None:
        cid = getattr(auth, "character_id", None)
        if not cid:
            return None
        try:
            resp = auth.esi_get(f"/characters/{cid}/online/")
        except Exception:
            return None
        if isinstance(resp, dict) and "online" in resp:
            return bool(resp.get("online"))
        return None

    @staticmethod
    def _read_location(auth: Any) -> dict | None:
        try:
            loc = auth.get_location()
        except Exception:
            return None
        return loc if isinstance(loc, dict) else None

    @staticmethod
    def _read_ship(auth: Any) -> dict | None:
        try:
            ship = auth.get_ship_type()
        except Exception:
            return None
        return ship if isinstance(ship, dict) else None

    def _ozone_observe(
        self,
        key: str,
        name: str,
        loc: dict | None,
        online: bool | None,
        ship: dict | None,
        auth: Any,
        now: float,
        raw_cfg: Any,
    ) -> None:
        """Mirror ``fc_gui.py._ozone_observe`` for one authenticated pilot."""
        try:
            if not ozone_watch.is_enabled(raw_cfg):
                return
            if not key:
                return
            with self._ozone_lock:
                if self._ozone_started_at is None:
                    self._ozone_started_at = now
                first_sighting = key not in self._ozone_prev
                prev_docked, prev_online = self._ozone_prev.get(key, (None, None))

                if isinstance(ship, dict) and ship.get("ship_type_id"):
                    self._ozone_ship[key] = (
                        ship.get("ship_type_id"),
                        int(ship.get("ship_item_id") or 0),
                    )

                docked = prev_docked
                if loc:
                    docked = bool(loc.get("station_id") or loc.get("structure_id"))
                self._ozone_prev[key] = (
                    docked,
                    prev_online if online is None else bool(online),
                )

                undocked = prev_docked is True and docked is False
                logged_in = (
                    (prev_online is False and online is True)
                    or (
                        first_sighting
                        and online is not False
                        and (now - self._ozone_started_at) > _OZONE_LOGIN_GRACE_S
                    )
                )
            if not (undocked or logged_in):
                return
            edge_kind = "undock" if undocked else "login"

            if not _has_scope(auth, SCOPE_ASSETS):
                with self._ozone_lock:
                    if key not in self._ozone_scope_logged:
                        self._ozone_scope_logged.add(key)
                        log.warning(
                            "[ozone] %s has no %s - ozone watch skipped",
                            key, SCOPE_ASSETS,
                        )
                return

            # Re-read hull on edge if this pass did not fetch it.
            if not (isinstance(ship, dict) and ship.get("ship_type_id")):
                if _has_scope(auth, SCOPE_SHIP):
                    fresh = self._read_ship(auth)
                    if isinstance(fresh, dict) and fresh.get("ship_type_id"):
                        with self._ozone_lock:
                            self._ozone_ship[key] = (
                                fresh.get("ship_type_id"),
                                int(fresh.get("ship_item_id") or 0),
                            )

            with self._ozone_lock:
                ship_type_id, ship_item_id = self._ozone_ship.get(key, (None, 0))

            if not ship_type_id:
                log.info("[ozone] %s %s edge: no ship known - skipped", key, edge_kind)
                return

            catalog = self._ensure_catalog()
            group = catalog.group_of(ship_type_id, offline=True) if catalog is not None else None
            if not ozone_watch.is_watched_hull(group, ship_type_id):
                hull = catalog.resolve_name(ship_type_id) if catalog is not None else None
                log.info(
                    "[ozone] %s %s edge: hull %s (type %s, group %s) not watched - skipped",
                    key, edge_kind, hull or "?", ship_type_id, group,
                )
                return

            fuel_type = ozone_watch.jump_fuel_type(ship_type_id, group)
            if not ship_item_id:
                log.info("[ozone] %s %s edge: no ship_item_id - skipped", key, edge_kind)
                return

            cfg = ozone_watch.normalize_config(raw_cfg)
            cache_key = (key, ship_item_id)
            with self._ozone_lock:
                entry = self._ozone_asset_cache.get(cache_key)
                if entry is not None and (now - entry[0]) < cfg["asset_ttl_s"]:
                    cargo = entry[1]
                else:
                    cargo = None

            if cargo is None:
                try:
                    assets, complete = auth.get_assets(with_status=True)
                except Exception:
                    assets, complete = None, False
                if not assets or not complete:
                    log.info(
                        "[ozone] %s %s edge: assets pull incomplete/empty - no sample",
                        key, edge_kind,
                    )
                    return
                cargo = ozone_watch.scan_ship_assets(
                    assets, ship_item_id, fuel_type_id=fuel_type
                )
                with self._ozone_lock:
                    self._ozone_asset_cache[cache_key] = (now, cargo)

            cost = ozone_watch.effective_ozone_cost(
                cargo.generator_type_id,
                ship_type_id,
                cfg["assumed_skill_level"],
            )
            fuel_short = ozone_watch.fuel_lines(cargo, fuel_type, cfg)
            verb = self._ozone_watch_state(cfg).observe_edge(
                key,
                ship_item_id,
                cargo,
                cost,
                now,
                disabled=key.lower() in cfg["disabled_chars"],
                fuel_short=fuel_short,
            )
            hull = catalog.resolve_name(ship_type_id) or "" if catalog is not None else ""
            log.info("[ozone] %s %s edge: %s (%s)", key, edge_kind, hull or "?", verb)
            if verb != ozone_watch.FIRE:
                return
            title, body = ozone_watch.edge_toast(
                name, cargo, cost, fuel_short, cfg["min_activations"]
            )
            self._post_ui(self._on_ozone_toast, key, name, body, title)
        except Exception:
            log.exception("[ozone] pilot watch hook failed for %s", key)

    def _read_open_char_keys(self) -> set[str]:
        fn = self._get_open_char_keys
        if fn is None:
            return _default_open_char_keys()
        try:
            raw = fn()
            return {str(k).strip().casefold() for k in (raw or ()) if str(k).strip()}
        except Exception:
            log.debug("[pilot-checks] get_open_char_keys failed", exc_info=True)
            return set()

    def _get_online_cache(self, key: str) -> tuple[float | None, bool | None]:
        with self._online_cache_lock:
            return self._last_online_check.get(key), self._last_online_value.get(key)

    def _set_online_cache(self, key: str, ts: float, online: bool | None) -> None:
        with self._online_cache_lock:
            self._last_online_check[key] = ts
            self._last_online_value[key] = online

    def _prune_online_cache(self, live_keys: set[str]) -> None:
        with self._online_cache_lock:
            for k in [k for k in self._last_online_check if k not in live_keys]:
                self._last_online_check.pop(k, None)
            for k in [k for k in self._last_online_value if k not in live_keys]:
                self._last_online_value.pop(k, None)

    def poll_once(self, now: float | None = None) -> None:
        ts = self._clock() if now is None else float(now)
        cfg = self._safe_config()
        raw_implant = cfg.get("implant_reminder")
        raw_ozone = cfg.get("ozone_watch")
        implant_on = implant_reminder.is_enabled(raw_implant)
        ozone_on = ozone_watch.is_enabled(raw_ozone)
        # AP9: fit check runs on its own condition even when implant & ozone are both off!
        with self._fit_check_lock:
            has_doc_fits = (
                self._doctrine_fits is not None
                or any(v is not None for v in self._doctrine_fits_by_pilot.values())
            )
        fit_on = self._fit_check_is_enabled() and has_doc_fits

        pcfg = cfg.get("preview") if isinstance(cfg.get("preview"), dict) else {}
        tiles_active = False
        if callable(self._is_tiles_active):
            try:
                tiles_active = bool(self._is_tiles_active())
            except Exception:
                tiles_active = False
        tile_want_ship = bool(pcfg.get("labels_on_video", True))
        tile_want_loc = bool(pcfg.get("show_location", True))
        tile_want_implants = bool(pcfg.get("implant_icon", True))
        tile_want_state = tile_want_ship or tile_want_loc
        tiles_on = bool(tiles_active and (tile_want_state or tile_want_implants))
        ov_states, ov_ts = self._resolve_overlay_dicts()

        accounts = self._snapshot_accounts()
        live_keys = {key for key, _name, _auth in accounts}

        with self._implant_lock:
            rem = self._implant_reminder
        if rem is not None:
            rem.prune(live_keys)
        self._ozone_prune(live_keys)
        self._prune_online_cache(live_keys)
        self._tile_prune(live_keys)

        open_keys = (
            self._read_open_char_keys()
            if (accounts and (implant_on or ozone_on or fit_on or tiles_on))
            else set()
        )

        with self._status_lock:
            for k in [k for k in self._status if k not in live_keys]:
                self._status.pop(k, None)
            for k in [k for k in self._status_field_ts if k not in live_keys]:
                self._status_field_ts.pop(k, None)
            prev_status_snap = {k: dict(v) for k, v in self._status.items()}
            prev_field_ts_snap = {k: dict(v) for k, v in self._status_field_ts.items()}

        new_status: dict[str, dict[str, Any]] = {}
        new_field_ts: dict[str, dict[str, float]] = {}
        for key, name, auth in accounts:
            is_open = key in open_keys
            granted = read_pilot_scopes(auth)
            if granted is None and (implant_on or ozone_on or fit_on or (tiles_on and is_open)):
                try:
                    _ = auth.access_token
                except Exception:
                    pass
                granted = read_pilot_scopes(auth)
            missing = missing_pilot_scopes(auth, scopes=granted)
            if granted is None:
                has_loc = has_online = has_ship = has_implants = has_assets = False
            else:
                has_loc = SCOPE_LOCATION in granted
                has_online = SCOPE_ONLINE in granted
                has_ship = SCOPE_SHIP in granted
                has_implants = SCOPE_IMPLANTS in granted
                has_assets = SCOPE_ASSETS in granted

            online: bool | None = None
            docked: bool | None = None
            loc: dict | None = None
            system_name = ""
            ship_name = ""

            need_implant = implant_on and has_implants
            need_ozone = ozone_on and has_assets
            need_fit = fit_on and has_assets and has_ship
            other_need = need_implant or need_ozone or need_fit
            tile_char_on = bool(tiles_on and is_open)
            with self._tile_lock:
                tile_gen_start = self._tile_gen.get(key, 0)

            if other_need or tile_char_on:
                last_check, cached_online = self._get_online_cache(key)
                fresh_online = False
                if other_need:
                    if is_open or cached_online is True:
                        if has_online:
                            online = self._read_online(auth)
                            fresh_online = True
                        else:
                            online = None
                        self._set_online_cache(key, ts, online)
                    elif has_online and (
                        last_check is None or (ts - last_check) >= _OFFLINE_ONLINE_POLL_S
                    ):
                        online = self._read_online(auth)
                        fresh_online = True
                        self._set_online_cache(key, ts, online)
                    else:
                        online = cached_online
                    if fresh_online and tile_char_on:
                        with self._tile_lock:
                            self._tile_last_online_ts[key] = ts
                elif tile_char_on and tile_want_state and has_online:
                    with self._tile_lock:
                        last_on = self._tile_last_online_ts.get(key)
                    if last_on is None or (ts - last_on) >= _TILE_ONLINE_EVERY_S:
                        online = self._read_online(auth)
                        fresh_online = True
                        self._set_online_cache(key, ts, online)
                        with self._tile_lock:
                            self._tile_last_online_ts[key] = ts

                if not is_open and online is not True:
                    # Offline character with no open EVE window: skip /location/,
                    # /ship/, /implants/, and /assets/ completely. Update edge
                    # detectors on every fresh "offline" answer without issuing
                    # any additional ESI requests.
                    if online is False and fresh_online:
                        if need_implant:
                            self._ensure_implant_reminder().observe(
                                key, name, None, auth, online=False, now=ts
                            )
                        if need_ozone:
                            self._ozone_observe(
                                key, name, None, False, None, auth, ts, raw_ozone
                            )
                else:
                    prior = ov_states.get(key) if (ov_states is not None) else None
                    with self._tile_lock:
                        last_loc_ts = self._tile_last_loc_ts.get(key)
                    tile_loc_due = bool(
                        tile_char_on
                        and tile_want_state
                        and has_loc
                        and (last_loc_ts is None or (ts - last_loc_ts) >= _TILE_LOC_EVERY_S)
                    )
                    need_loc_now = bool(has_loc and (other_need or tile_loc_due))
                    if need_loc_now:
                        loc = self._read_location(auth)
                        if tile_char_on and tile_want_state:
                            with self._tile_lock:
                                self._tile_last_loc_ts[key] = ts

                    new_sys_id = loc.get("solar_system_id") if isinstance(loc, dict) else None
                    prior_sys_id = prior.solar_system_id if prior is not None else None
                    sys_changed = False
                    if new_sys_id is not None and prior_sys_id is not None:
                        try:
                            sys_changed = int(new_sys_id) != int(prior_sys_id)
                        except (TypeError, ValueError):
                            sys_changed = False

                    with self._fit_check_lock:
                        doc_for_key, _ = self._doctrine_for_pilot_locked(key)
                    need_fit_for_key = (
                        self._fit_check_is_enabled()
                        and doc_for_key is not None
                        and has_assets
                    )
                    with self._tile_lock:
                        last_ship_ts = self._tile_last_ship_ts.get(key)
                    tile_ship_due = bool(
                        tile_char_on
                        and tile_want_ship
                        and has_ship
                        and (
                            prior is None
                            or last_ship_ts is None
                            or sys_changed
                            or (ts - last_ship_ts) >= _TILE_SHIP_EVERY_S
                        )
                    )
                    need_ship_now = bool(has_ship and (need_ozone or need_fit_for_key or tile_ship_due))
                    ship: dict | None = None
                    if need_ship_now:
                        ship = self._read_ship(auth)
                        if tile_char_on and tile_want_ship:
                            with self._tile_lock:
                                self._tile_last_ship_ts[key] = ts

                    if loc:
                        docked = bool(loc.get("station_id") or loc.get("structure_id"))
                        sid = loc.get("solar_system_id")
                        if sid:
                            try:
                                system_name = system_coords.get_name(int(sid)) or ""
                            except (TypeError, ValueError):
                                system_name = ""

                    ship_type_id_fresh: int | None = None
                    ship_group_fresh = ""
                    is_cap_fresh: bool | None = None
                    if ship and ship.get("ship_type_id"):
                        try:
                            ship_type_id_fresh = int(ship["ship_type_id"])
                        except (TypeError, ValueError):
                            ship_type_id_fresh = None
                        if ship_type_id_fresh:
                            catalog = self._ensure_catalog()
                            if catalog is not None:
                                try:
                                    ship_name = catalog.resolve_name(ship_type_id_fresh, offline=True) or ""
                                except Exception:
                                    ship_name = ""
                            try:
                                ship_group_fresh = ship_classes.get_group_name(ship_type_id_fresh) or ""
                            except Exception:
                                ship_group_fresh = ""
                            try:
                                is_cap_fresh = bool(ship_classes.is_capital(ship_type_id_fresh))
                            except Exception:
                                is_cap_fresh = None

                    # Publish tile CharState (and implants) with removal/sign-out race guard.
                    still_signed_in = True
                    if tile_char_on:
                        still_signed_in = any(k == key for k, _n, _a in self._snapshot_accounts())
                    if tile_char_on and tile_want_state and ov_states is not None and ov_ts is not None:
                        st_cid = int(
                            getattr(auth, "character_id", 0)
                            or (prior.character_id if prior is not None else 0)
                            or 0
                        )
                        st_sys_id = prior.solar_system_id if prior is not None else None
                        st_sys_name = prior.system_name if prior is not None else ""
                        st_docked = prior.docked if prior is not None else False
                        st_station_id = prior.station_id if prior is not None else 0
                        st_structure_id = prior.structure_id if prior is not None else 0
                        st_ship_tid = prior.ship_type_id if prior is not None else None
                        st_ship_name = prior.ship_type_name if prior is not None else ""
                        st_ship_group = prior.ship_group if prior is not None else ""
                        st_is_cap = prior.is_capital if prior is not None else None
                        st_online = prior.online if prior is not None else None

                        loc_ok = bool(isinstance(loc, dict) and loc)
                        ship_ok = bool(isinstance(ship, dict) and ship_type_id_fresh)
                        online_ok = online is not None
                        any_ok = loc_ok or ship_ok or online_ok
                        stamp_fresh = (loc_ok or key not in ov_ts) if need_loc_now else any_ok

                        if loc_ok and loc is not None:
                            st_station_id = int(loc.get("station_id") or 0)
                            st_structure_id = int(loc.get("structure_id") or 0)
                            st_docked = bool(st_station_id or st_structure_id)
                            raw_sid = loc.get("solar_system_id")
                            if raw_sid:
                                try:
                                    st_sys_id = int(raw_sid)
                                except (TypeError, ValueError):
                                    pass
                            if system_name:
                                st_sys_name = system_name

                        if ship_ok and ship_type_id_fresh:
                            st_ship_tid = ship_type_id_fresh
                            if ship_name:
                                st_ship_name = ship_name
                            st_ship_group = ship_group_fresh
                            st_is_cap = is_cap_fresh

                        if online_ok:
                            st_online = bool(online)

                        dropped = False
                        with self._tile_lock:
                            if self._tile_gen.get(key, 0) != tile_gen_start or not still_signed_in:
                                ov_states.pop(key, None)
                                ov_ts.pop(key, None)
                                dropped = True
                            elif prior is not None or any_ok:
                                ov_states[key] = overlay_rules.CharState(
                                    character_id=st_cid,
                                    name=name,
                                    online=st_online,
                                    ship_type_id=st_ship_tid,
                                    ship_type_name=st_ship_name,
                                    ship_group=st_ship_group,
                                    is_capital=st_is_cap,
                                    solar_system_id=st_sys_id,
                                    system_name=st_sys_name,
                                    docked=st_docked,
                                    station_id=st_station_id,
                                    structure_id=st_structure_id,
                                )
                                if stamp_fresh:
                                    ov_ts[key] = ts
                        if dropped:
                            self._safe_tile_clear(key)

                    if tile_char_on and tile_want_implants and callable(self._on_tile_implants):
                        with self._tile_lock:
                            ok_to_fetch = (
                                self._tile_gen.get(key, 0) == tile_gen_start
                                and still_signed_in
                            )
                        if ok_to_fetch:
                            try:
                                self._on_tile_implants(auth, key)
                            except Exception:
                                log.debug("[pilot-checks] on_tile_implants failed for %s", key, exc_info=True)
                            still_after = any(k == key for k, _n, _a in self._snapshot_accounts())
                            clear_after = False
                            with self._tile_lock:
                                if self._tile_gen.get(key, 0) != tile_gen_start or not still_after:
                                    if ov_states is not None:
                                        ov_states.pop(key, None)
                                    if ov_ts is not None:
                                        ov_ts.pop(key, None)
                                    clear_after = True
                            if clear_after:
                                self._safe_tile_clear(key)

                    if need_implant:
                        self._ensure_implant_reminder().observe(
                            key, name, loc, auth, online=online, now=ts
                        )

                    if need_ozone:
                        self._ozone_observe(
                            key, name, loc, online, ship, auth, ts, raw_ozone
                        )
                        if not ship_name:
                            with self._ozone_lock:
                                tid, _iid = self._ozone_ship.get(key, (None, 0))
                            if tid:
                                catalog = self._ensure_catalog()
                                if catalog is not None:
                                    try:
                                        ship_name = catalog.resolve_name(int(tid)) or ""
                                    except (TypeError, ValueError):
                                        ship_name = ""

                    if need_fit_for_key and ship is not None:
                        self._fit_check_observe(key, name, ship, auth, ts)

            prev_row = prev_status_snap.get(key) or {}
            prev_fts = prev_field_ts_snap.get(key) or {}
            cur_fts: dict[str, float] = {}

            if online is not None:
                cur_fts["online"] = ts
            elif (ts - prev_fts.get("online", -1e9)) <= _STATUS_STALE_S:
                online = prev_row.get("online")
                if online is not None:
                    cur_fts["online"] = prev_fts["online"]

            if loc:
                cur_fts["docked"] = ts
                if system_name:
                    cur_fts["system_name"] = ts
            else:
                if (ts - prev_fts.get("docked", -1e9)) <= _STATUS_STALE_S and prev_row.get("docked") is not None:
                    docked = prev_row.get("docked")
                    cur_fts["docked"] = prev_fts["docked"]
                if (ts - prev_fts.get("system_name", -1e9)) <= _STATUS_STALE_S and prev_row.get("system_name"):
                    system_name = str(prev_row.get("system_name") or "")
                    cur_fts["system_name"] = prev_fts["system_name"]

            if ship_name:
                cur_fts["ship_name"] = ts
            elif (ts - prev_fts.get("ship_name", -1e9)) <= _STATUS_STALE_S and prev_row.get("ship_name"):
                ship_name = str(prev_row.get("ship_name") or "")
                cur_fts["ship_name"] = prev_fts["ship_name"]

            with self._tile_lock:
                still_same_gen = (self._tile_gen.get(key, 0) == tile_gen_start)
            if still_same_gen:
                new_field_ts[key] = cur_fts
                new_status[key] = {
                    "name": name,
                    "key": key,
                    "missing_scopes": missing,
                    "online": online,
                    "docked": docked,
                    "system_name": system_name,
                    "ship_name": ship_name,
                }

        changed = False
        with self._status_lock:
            # Never resurrect a character cleared/signed out while poll_once ran.
            live_now = {k for k in new_status if k in live_keys}
            for k in list(new_status.keys()):
                if k not in live_now:
                    new_status.pop(k, None)
                    new_field_ts.pop(k, None)
            if new_status != self._status:
                self._status = new_status
                changed = True
            self._status_field_ts = new_field_ts
        if changed and callable(self._on_status_change):
            self._post_ui(self._on_status_change)

    # -- gamelog cyno-lit hint ----------------------------------------------

    def observe_cyno_active(self, ev: Any) -> None:
        """Accept a ``GamelogMonitor`` cyno-active event and decrement last known ozone.

        Note: gamelog cyno-lit hints fire for characters currently tailed in
        ``tracked_characters``.
        """
        try:
            cfg_root = self._safe_config()
            raw_ozone = cfg_root.get("ozone_watch")
            if not ozone_watch.is_enabled(raw_ozone):
                return
            if not ozone_watch.is_generator_name(getattr(ev, "generator_name", "")):
                return
            name = str(getattr(ev, "character_name", "") or "").strip()
            key = name.casefold()
            if not key:
                return
            cfg = ozone_watch.normalize_config(raw_ozone)
            state = self._ozone_watch_state(cfg)
            verb = state.observe_cyno_lit(
                key,
                self._clock(),
                disabled=key.lower() in cfg["disabled_chars"],
            )
            log.info("[ozone] %s cyno-lit accepted: %s", key, verb)
            last = state.last(key)
            if verb != ozone_watch.HOLD and last is not None and last.cargo is not None and last.ship_item_id:
                with self._ozone_lock:
                    cache_key = (key, last.ship_item_id)
                    entry = self._ozone_asset_cache.get(cache_key)
                    if entry is not None:
                        self._ozone_asset_cache[cache_key] = (entry[0], last.cargo)
            if verb != ozone_watch.FIRE:
                return
            if last is None or last.cargo is None:
                return
            with self._ozone_lock:
                ship_type_id, _item = self._ozone_ship.get(key, (None, 0))
            hull = ""
            if ship_type_id:
                catalog = self._ensure_catalog()
                if catalog is not None:
                    hull = catalog.resolve_name(ship_type_id) or ""
            body = ozone_watch.toast_body(
                hull, last.cargo, last.cost, cfg["min_activations"]
            )
            self._post_ui(self._on_ozone_toast, key, name, body, None)
        except Exception:
            log.exception("[ozone] pilot cyno-lit hook failed")
