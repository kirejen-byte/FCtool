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
import ozone_watch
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

PILOT_PRIVACY_NOTE = (
    "EVE login can read: location, ship, online status, active implants, and "
    "assets (for local alerts and doctrine fit checks). Your fitted modules are "
    "compared locally on this PC — the Hub never receives your assets, implants, "
    "raw skills, or location token. While linked, FCToolPilot sends telemetry, "
    "pass/fail fit-check and skill-check results (missing doctrine module names "
    "or counts), any scout intel reports you send, and a separate "
    "online-status-only proof of identity."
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
    ) -> None:
        self._config_provider = config_provider
        self._get_accounts = get_accounts
        self._post_ui = post_ui
        self._on_implant_toast = on_implant_toast
        self._on_ozone_toast = on_ozone_toast
        self._on_status_change = on_status_change
        self._on_fit_check = on_fit_check
        self._poll_interval_s = max(0.5, float(poll_interval_s))
        self._clock = clock
        self._get_open_char_keys = get_open_char_keys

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

    def clear_status(self, key: str) -> None:
        """Drop cached status for *key* so re-authorize updates UI immediately."""
        k = str(key or "").strip().casefold()
        if not k:
            return
        with self._status_lock:
            self._status.pop(k, None)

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

        accounts = self._snapshot_accounts()
        live_keys = {key for key, _name, _auth in accounts}

        with self._implant_lock:
            rem = self._implant_reminder
        if rem is not None:
            rem.prune(live_keys)
        self._ozone_prune(live_keys)
        self._prune_online_cache(live_keys)

        open_keys = (
            self._read_open_char_keys()
            if (accounts and (implant_on or ozone_on or fit_on))
            else set()
        )

        new_status: dict[str, dict[str, Any]] = {}
        for key, name, auth in accounts:
            granted = read_pilot_scopes(auth)
            if granted is None and (implant_on or ozone_on or fit_on):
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
            system_name = ""
            ship_name = ""

            need_implant = implant_on and has_implants
            need_ozone = ozone_on and has_assets
            need_fit = fit_on and has_assets and has_ship
            if need_implant or need_ozone or need_fit:
                is_open = key in open_keys
                last_check, cached_online = self._get_online_cache(key)
                fresh_online = False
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
                    loc = self._read_location(auth) if has_loc else None
                    with self._fit_check_lock:
                        doc_for_key, _ = self._doctrine_for_pilot_locked(key)
                    need_fit = self._fit_check_is_enabled() and doc_for_key is not None and has_assets
                    ship = self._read_ship(auth) if (has_ship and (need_ozone or need_fit)) else None

                    if loc:
                        docked = bool(loc.get("station_id") or loc.get("structure_id"))
                        sid = loc.get("solar_system_id")
                        if sid:
                            try:
                                system_name = system_coords.get_name(int(sid)) or ""
                            except (TypeError, ValueError):
                                system_name = ""

                    if ship and ship.get("ship_type_id"):
                        catalog = self._ensure_catalog()
                        if catalog is not None:
                            try:
                                ship_name = catalog.resolve_name(int(ship["ship_type_id"])) or ""
                            except (TypeError, ValueError):
                                ship_name = ""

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

                    if need_fit and ship is not None:
                        self._fit_check_observe(key, name, ship, auth, ts)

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
            if new_status != self._status:
                self._status = new_status
                changed = True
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
