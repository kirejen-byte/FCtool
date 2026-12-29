"""
EVE SSO OAuth2 Authentication Module
Handles login flow, token storage, and refresh for ESI API access.
"""

import base64
import hashlib
import json
import math
import os
import secrets
import sys
import threading
import time
import webbrowser
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlencode, urlparse, parse_qs
from datetime import datetime, timezone, timedelta

import requests

import app_io
from app_path import app_dir
from app_io import atomic_write_json
from app_log import exc_where, get_logger
from esi_constants import ESI_BASE, ESI_HEADERS as HEADERS
from rate_limiter import rate_limit

log = get_logger(__name__)


# ── Org ticker cache (intel name rescue) ─────────────────────────────────────
# Corp/alliance tickers change rarely; one shared on-disk cache serves every
# ESIAuth instance. Shape: {"corporation": {"<id>": ["TICK", ts]},
# "alliance": {...}} with ts in epoch seconds (``_now()``).
ORG_TICKERS_CACHE_NAME = "org_tickers_cache.json"
ORG_TICKERS_TTL_S = 7 * 24 * 3600.0         # fresh: served, never re-fetched
ORG_TICKERS_MAX_STALE_S = 30 * 24 * 3600.0  # expired: served while a re-fetch fails; pruned past this
ORG_TICKERS_FETCH_CAP = 60          # ids fetched per get_org_tickers call
ORG_TICKERS_RETRY_FAILED_AFTER_S = 600.0   # an id's own failure (404, OK without ticker) sits out
ORG_TICKERS_RETRY_TRANSIENT_AFTER_S = 60.0  # an outage-flavoured failure sits out
# A failure record is kept (its id queues behind never-failed ids once its
# sit-out has passed) until a success -- never dropped for age, so a released
# dead id does not jump back to the front of the queue at any call cadence
# while fewer than _MAX ids are failing. At most _MAX records, the least
# recently failed dropped.
ORG_TICKERS_FAILURE_MEMORY_MAX = 2000
ORG_TICKERS_MAX_CONSECUTIVE_FAILURES = 3   # outage-flavoured failures that end a pass
ORG_TICKERS_FUTURE_SKEW_S = 300.0          # a cached stamp later than now + this is bad
# 420/429 (and error-floor) hold: Retry-After (a 420 / the floor without one:
# X-ESI-Error-Limit-Reset + 1 s), else the default; bounded like MailQueue's waits.
ORG_TICKERS_HOLD_DEFAULT_S = 60.0
ORG_TICKERS_HOLD_MIN_S = 1.0
ORG_TICKERS_HOLD_MAX_S = 120.0
ORG_TICKERS_MIN_ERROR_REMAIN = 10   # X-ESI-Error-Limit-Remain at or below this ends a pass
_ORG_TICKERS_STOP_STATUSES = frozenset((420, 429))   # ESI error-limited / rate-limited
# Fetch order: alliances first -- few ids, each covering many pilots, and the
# rescue's tab-kind inference needs them.
_ORG_KINDS = (("alliance", "/alliances/{}/"), ("corporation", "/corporations/{}/"))
_org_tickers_lock = threading.Lock()
# {(kind, id): (_mono() of the failure, sit-out seconds)} -- in-session memory
# only, never written to disk; read and written under _org_tickers_lock.
_org_tickers_failed_at: dict[tuple[str, int], tuple[float, float]] = {}
# _mono() before which get_org_tickers makes no request (a 420/429 hold);
# read and written under _org_tickers_lock.
_org_tickers_hold_until = 0.0


def _now() -> float:
    """Wall clock for the on-disk ticker-cache stamps (a seam: tests inject a clock)."""
    return time.time()


def _mono() -> float:
    """Monotonic clock for the in-session failure memory and the 420/429 hold
    (a seam: tests inject a clock). A wall-clock jump never moves either."""
    return time.monotonic()


# Near-copy of evemail_send's _header / _seconds / _limit_wait: a future shared-helper candidate.
def _org_header(headers, name: str):
    """Case-insensitive header read from a mapping; None when absent or
    unreadable. Never raises."""
    try:
        if not headers:
            return None
        val = headers.get(name)
        if val is None:
            low = name.lower()
            for k, v in headers.items():
                if isinstance(k, str) and k.lower() == low:
                    return v
        return val
    except Exception:
        return None


def _header_seconds(headers, name: str) -> float | None:
    """A header as non-negative finite seconds; None otherwise (an HTTP date
    included). Never raises."""
    try:
        val = float(str(_org_header(headers, name)).strip())
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) and val >= 0 else None


def _org_tickers_hold_seconds(status, headers) -> float:
    """How long a 420/429 (the error floor passes 420) holds the ticker
    fetches: ``Retry-After``; for a 420 without one, ``X-ESI-Error-Limit-Reset`` + 1 s; else
    ``ORG_TICKERS_HOLD_DEFAULT_S``. Bounded to ``ORG_TICKERS_HOLD_MIN_S`` ..
    ``ORG_TICKERS_HOLD_MAX_S``. Never raises."""
    wait = _header_seconds(headers, "Retry-After")
    if wait is None and status == 420:
        reset = _header_seconds(headers, "X-ESI-Error-Limit-Reset")
        if reset is not None:
            wait = reset + 1.0
    if wait is None:
        wait = ORG_TICKERS_HOLD_DEFAULT_S
    return min(max(wait, ORG_TICKERS_HOLD_MIN_S), ORG_TICKERS_HOLD_MAX_S)


def _error_limit_low(headers) -> bool:
    """``X-ESI-Error-Limit-Remain`` is present and at or below
    ``ORG_TICKERS_MIN_ERROR_REMAIN``. Never raises."""
    remain = _header_seconds(headers, "X-ESI-Error-Limit-Remain")
    return remain is not None and remain <= ORG_TICKERS_MIN_ERROR_REMAIN


def _sitting_out(rec, mono: float) -> bool:
    """A failure-memory record ``(failed_at, sit_out)`` still applies at
    ``mono``. A malformed record does not. Never raises."""
    try:
        failed_at, sit_out = rec
        return mono - failed_at < sit_out
    except Exception:
        return False


def _failed_at(rec) -> float | None:
    """A failure-memory record's ``_mono()`` failure time; None for a
    malformed record. Never raises."""
    try:
        val = float(rec[0])
    except Exception:
        return None
    return val if math.isfinite(val) else None


def _org_tickers_cache_path() -> str:
    return os.path.join(app_dir(), ORG_TICKERS_CACHE_NAME)


def _new_session():
    """One ``requests.Session`` for a ticker pass, or None when it cannot be
    built (each GET then opens its own connection). Never raises."""
    try:
        return requests.Session()
    except Exception as e:
        log.warning("org ticker session unavailable: %s", exc_where(e))
        return None


def _read_org_tickers_cache(retry: bool = False) -> tuple[dict, bool]:
    """``(cache, overwritable)``: the on-disk ticker cache normalised to
    ``{kind: {id: (ticker, ts)}}``, and whether a rewrite may replace the file.

    ``retry``: read through ``app_io.read_bytes_retrying`` (a refused open is
    retried a few times, sub-second) -- the FIRST read of a call, so a brief
    AV / OneDrive lock does not make it run cold. A missing file is checked
    first and never retried (no cache yet must not cost a wait per call).
    The write path's re-read under the lock is a single open.

    Read side: a missing file reads as empty and IS overwritable; an
    ``OSError`` (a lock that outlasted the retries: ``PermissionError``, ...)
    reads as empty and is NOT -- rewriting then would drop a week of entries
    for only this call's fetches; so is any other failure before the bytes
    are in hand (nothing was parsed, nothing proves the file bad). Parse side:
    ANY failure (bad UTF-8 / JSON, ``RecursionError`` from deep nesting, ...)
    means corrupt -- empty and overwritable. Malformed entries, a non-finite
    stamp and a stamp more than ``ORG_TICKERS_FUTURE_SKEW_S`` ahead of
    ``_now()`` are dropped. Never raises."""
    try:
        path = _org_tickers_cache_path()
        if retry:
            if not os.path.exists(path):    # read_bytes_retrying would retry this too
                return _empty_org_tickers(), True
            data = app_io.read_bytes_retrying(path)
        else:
            with open(path, "rb") as f:
                data = f.read()
    except FileNotFoundError:
        return _empty_org_tickers(), True
    except Exception as e:
        log.warning("org ticker cache unreadable (%s); treating as empty", exc_where(e))
        return _empty_org_tickers(), False
    try:
        return _normalise_org_tickers(json.loads(data.decode("utf-8"))), True
    except Exception as e:
        log.warning("org ticker cache corrupt (%s); treating as empty", exc_where(e))
        return _empty_org_tickers(), True


def _empty_org_tickers() -> dict:
    return {kind: {} for kind, _ in _ORG_KINDS}


def _normalise_org_tickers(raw) -> dict:
    """Parsed cache JSON -> ``{kind: {id: (ticker, ts)}}``; see
    ``_read_org_tickers_cache``. May raise on input it cannot walk (the
    caller then treats the file as corrupt)."""
    out = _empty_org_tickers()
    if not isinstance(raw, dict):
        return out
    latest = _now() + ORG_TICKERS_FUTURE_SKEW_S
    for kind, _ in _ORG_KINDS:
        bucket = raw.get(kind)
        if not isinstance(bucket, dict):
            continue
        for key, val in bucket.items():
            try:
                oid = int(key)
            except (TypeError, ValueError):
                continue
            if not (isinstance(val, list) and len(val) == 2
                    and isinstance(val[0], str) and val[0]
                    and isinstance(val[1], (int, float))
                    and not isinstance(val[1], bool)):
                continue
            try:
                ts = float(val[1])          # a 400-digit int overflows
            except (OverflowError, ValueError):
                continue
            if math.isfinite(ts) and ts <= latest:
                out[kind][oid] = (val[0], ts)
    return out


def _clean_ids(ids) -> list[int]:
    """Positive ints only (bools excluded), de-duplicated, order kept."""
    seen: set[int] = set()
    out: list[int] = []
    for i in ids or ():
        if isinstance(i, int) and not isinstance(i, bool) and i > 0 and i not in seen:
            seen.add(i)
            out.append(i)
    return out


def describe_write_failure(status, detail="") -> str:
    """Plain-English meaning of a failed ESI fleet write (status None = no
    HTTP answer), with ESI's own detail text appended when present."""
    if status is None:
        msg = "No answer from ESI (network error, or this character has no valid login)."
    elif status == 403:
        msg = ("ESI says this character is not the fleet boss, or its login "
               "lacks the fleet-write permission (re-authorize it).")
    elif status == 404:
        msg = ("ESI can't find that fleet for this character: the fleet was "
               "re-formed or closed, or this character is no longer in it or "
               "no longer its boss. Click 'Refresh fleet' and try again.")
    elif status == 401:
        msg = ("This character's login has expired or was revoked "
               "(re-authorize the character).")
    elif status in (400, 422):
        msg = "ESI rejected the MOTD text itself."
    elif status in (420, 429):
        msg = "ESI is rate-limiting requests. Wait a minute and try again."
    elif status >= 500:
        msg = "ESI / EVE server error. Try again shortly."
    else:
        msg = "ESI rejected the request."
    head = f"ESI {status}: " if status is not None else ""
    return head + msg + (f"\n\nESI said: {detail}" if detail else "")

SSO_AUTH_URL = "https://login.eveonline.com/v2/oauth/authorize"
SSO_TOKEN_URL = "https://login.eveonline.com/v2/oauth/token"

TOKEN_FILE = os.path.join(app_dir(), "esi_tokens.json")  # Legacy single-char file
TOKEN_DIR = app_dir()  # Directory for per-character token files

SCOPES = [
    "publicData",
    "esi-location.read_location.v1",
    "esi-location.read_ship_type.v1",
    "esi-search.search_structures.v1",
    "esi-universe.read_structures.v1",
    "esi-fleets.read_fleet.v1",
    "esi-fleets.write_fleet.v1",
    "esi-ui.open_window.v1",
    "esi-ui.write_waypoint.v1",
    "esi-location.read_online.v1",
    "esi-characters.read_contacts.v1",
    "esi-characters.write_contacts.v1",
    "esi-corporations.read_contacts.v1",
    "esi-alliances.read_contacts.v1",
    "esi-characters.read_loyalty.v1",
    "esi-characters.read_chat_channels.v1",
    "esi-characters.read_medals.v1",
    "esi-characters.read_standings.v1",
    "esi-characters.read_agents_research.v1",
    "esi-characters.read_blueprints.v1",
    "esi-characters.read_corporation_roles.v1",
    "esi-characters.read_fatigue.v1",
    "esi-characters.read_notifications.v1",
    "esi-characters.read_titles.v1",
    "esi-characters.read_fw_stats.v1",
    "esi-characters.read_freelance_jobs.v1",
    "esi-structures.read_corporation.v1",
    "esi-structures.read_character.v1",
    "esi-assets.read_assets.v1",
    "esi-fittings.read_fittings.v1",
    "esi-fittings.write_fittings.v1",
    # Market Scanner (design 2026-07-06-market-scanner-design.md §6.3). Adding
    # these forces a RE-AUTH: SSO grants scopes only at login, so every existing
    # character token was minted without them and must be re-consented per
    # character before the citadel-market / corp-contract pulls work. The
    # existing ⚠ missing-scope indicator communicates this (has_scope gating);
    # public region orders + public contracts need NO scope, so the degraded
    # mode works without re-auth.
    "esi-markets.structure_markets.v1",  # citadel market pull
    "esi-contracts.read_character_contracts.v1",  # personal/alliance contract visibility
    "esi-contracts.read_corporation_contracts.v1",  # corp/alliance contracts
    # Implant-removal reminder (spike 2026-07-25-implant-reminder). Registered on
    # the EVE developer application by the owner 2026-07-25 BEFORE this line was
    # added — SSO rejects unregistered scopes at login, so that ordering is the
    # project rule. Adding it makes missing_scopes() report it for every EXISTING
    # token (scopes are granted only at login), so every character shows the ⚠ /
    # Re-authorize state until re-consented; that is why the reminder itself
    # defaults OFF. read_implants = the ACTIVE clone. Deliberately NOT
    # esi-clones.read_clones.v1, which returns JUMP-clone implants (the ones
    # explicitly NOT plugged in) and answers the wrong question.
    "esi-clones.read_implants.v1",  # active-clone implants (removal reminder)
]

#: EVE-mail sending (Intel tab -> Assign -> SEND). OPT-IN, deliberately NOT in
#: SCOPES: adding it there would flag every existing character for re-auth, and
#: SSO rejects a scope the developer application has not registered, which
#: would break EVERY login until the app is updated. It is requested only after
#: the owner presses "Authorize EVE-mail" (enable_optional_scope), and the
#: scope must first be ticked on the application at developers.eveonline.com.
MAIL_SEND_SCOPE = "esi-mail.send_mail.v1"
_OPTIONAL_SCOPES: list[str] = []


def enable_optional_scope(scope: str) -> None:
    """Request ``scope`` on every SSO login from now on (process-wide)."""
    if scope and scope not in _OPTIONAL_SCOPES and scope not in SCOPES:
        _OPTIONAL_SCOPES.append(scope)


def requested_scopes() -> list[str]:
    """What a login asks for: SCOPES plus the opted-in extras."""
    return list(SCOPES) + [s for s in _OPTIONAL_SCOPES if s not in SCOPES]


#: Scope backing the implant-removal reminder. Module constant so the GUI and
#: the reminder engine gate on the same string (mirrors MARKET_STRUCTURE_SCOPE).
IMPLANTS_SCOPE = "esi-clones.read_implants.v1"

# Market Scanner scope groups, for has_scope gating helpers (design §6.3). Kept
# as module constants so the GUI and any worker gate features on the same names.
MARKET_STRUCTURE_SCOPE = "esi-markets.structure_markets.v1"
MARKET_CONTRACT_SCOPES = (
    "esi-contracts.read_character_contracts.v1",
    "esi-contracts.read_corporation_contracts.v1",
)

# Static-SDE memo backing ESIAuth._get_region_name(): constellation->region
# and region->name are immutable game data, never re-derived once seen, so
# they are cached permanently at module scope (shared across every ESIAuth
# instance/character for the process lifetime — see B1 in
# OPTIMIZATION_REVIEW.md, ~5,000 wasted calls/hr for a 10-man fleet before
# this). Thread-safety: plain dict get/set with no lock — concurrent racing
# writers can only ever write the SAME value for a given key (idempotent
# lookups), so the benign race needs no synchronization.
_CONSTELLATION_REGION_MEMO: dict[int, int] = {}
_REGION_NAME_MEMO: dict[int, str] = {}


_CALLBACK_SERVERS_LOCK = threading.Lock()
_ACTIVE_CALLBACK_SERVERS: dict[int, HTTPServer] = {}


def cancel_active_callback_server(port: int) -> None:
    """NET-4: cancel and close any login callback server currently waiting on *port*."""
    with _CALLBACK_SERVERS_LOCK:
        old = _ACTIVE_CALLBACK_SERVERS.pop(int(port), None)
    if old is None:
        return
    old._cancelled = True
    try:
        old.socket.close()
    except Exception:
        pass
    try:
        old.server_close()
    except Exception:
        pass


def _record_esi_backoff(resp, route_group: str = "") -> None:
    """NET-8/AX3: propagate HTTP 420 / 429 wait-until into shared rate_limiter."""
    try:
        from rate_limiter import note_esi_response
        note_esi_response(resp, route_group=route_group)
    except Exception:
        pass


class _CallbackHandler(BaseHTTPRequestHandler):
    """HTTP handler that captures the OAuth callback onto its own server instance (NET-4)."""

    auth_code = None
    auth_state = None
    error = None

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        result = getattr(self.server, "_auth_result", None)
        if not isinstance(result, dict):
            result = {"code": None, "state": None, "error": None}
            self.server._auth_result = result

        if "code" in params:
            result["code"] = params["code"][0]
            result["state"] = params.get("state", [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b"<html><body style='background:#1a1a2e;color:#00d4ff;"
                b"font-family:monospace;text-align:center;padding-top:100px'>"
                b"<h1>Authentication Successful</h1>"
                b"<p>You can close this window and return to FCTool.</p>"
                b"</body></html>"
            )
        else:
            result["error"] = params.get("error", ["unknown"])[0]
            self.send_response(400)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b"<html><body style='background:#1a1a2e;color:#ff4444;"
                b"font-family:monospace;text-align:center;padding-top:100px'>"
                b"<h1>Authentication Failed</h1>"
                b"<p>Please try again from FCTool.</p>"
                b"</body></html>"
            )

    def log_message(self, format, *args):
        pass  # Suppress HTTP log output


class ESIAuth:
    """Manages EVE SSO authentication and token lifecycle."""

    def __init__(self, client_id: str, client_secret: str = "",
                 callback_url: str = "http://localhost:8834/callback",
                 token_file: str = TOKEN_FILE,
                 defer_refresh: bool = False):
        self.client_id = client_id
        # client_secret is optional. A non-empty secret selects the
        # confidential flow (HTTP Basic on token/refresh); a missing or
        # blank secret selects the PKCE public/native flow (no secret).
        self.client_secret = client_secret or ""
        self.callback_url = callback_url
        self.callback_port = int(urlparse(callback_url).port or 8834)
        self.token_file = token_file

        # Dual-mode detection point: PKCE iff no usable client_secret.
        self._use_pkce = not self.client_secret.strip()

        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._expires_at: datetime | None = None
        self._character_id: int | None = None
        self._character_name: str | None = None
        # Per-login PKCE code_verifier (set in _login_flow_inner when using
        # the PKCE flow, consumed by _exchange_code, then cleared).
        self._code_verifier: str | None = None

        # Re-entrant lock guarding all token state mutation and refresh RPCs.
        # Re-entrant because _do_refresh() (which acquires) may be called from
        # within the access_token property (which also acquires).
        self._refresh_lock = threading.RLock()

        # SSO refresh backoff (ESI-3): a failed _do_refresh stamps the
        # monotonic time and a growing delay; the access_token property does
        # not POST again until the delay has passed. Cleared by a success.
        self._refresh_failed_at: float | None = None
        self._refresh_backoff: float = 0.0
        # The `scp` set of the last decoded access token (ESI-3 / SETTINGS-2),
        # so granted_scopes() can answer while the token is gone after a
        # failed refresh. None = never decoded.
        self._last_scopes: frozenset | None = None

        # Cache for the sibling ESIAuth delegate resolved by
        # _any_authenticated_auth() when *this* instance is unauthenticated.
        # Constructing a sibling ESIAuth fires a live SSO refresh that rotates
        # that character's refresh token, so we must not rebuild one per call
        # (search_entities is driven by debounced type-ahead keystrokes on
        # worker threads). Guarded by _refresh_lock. _delegate_last_fail_ts is a
        # monotonic timestamp used to throttle re-resolution when no sibling
        # authenticated, so a keystroke burst can't trigger a glob+construct
        # storm; a later attempt (after the cooldown) can still pick up a
        # character the user logs in.
        self._delegate_auth: "ESIAuth | None" = None
        self._delegate_last_fail_ts: float = 0.0

        # Short-TTL per-instance memo for get_location()/get_ship_type() (B3
        # in OPTIMIZATION_REVIEW.md). Three independent pollers (preview
        # overlay ~10s, map-chars ~60s, char tab) hit the same character's
        # location/ship on overlapping cadences; ESI's own server-side cache
        # is ~5s, so a short client-side memo collapses duplicate calls
        # inside that window. Each is (monotonic_ts_of_fetch, value); only a
        # successful (non-None) result is ever stored, so a transient error
        # is retried on the very next call instead of being cached.
        self._loc_memo: "tuple[float, dict] | None" = None
        self._ship_memo: "tuple[float, dict] | None" = None
        # Same shape for get_implants(), but on its OWN (much longer) TTL: the
        # /implants/ endpoint's server-side cache is 120 s, so a shorter memo
        # would just re-ask for a body ESI will not have changed.
        self._implants_memo: "tuple[float, list] | None" = None

        # Per-instance ETag cache for esi_get_ex (B2): key (path + folded params)
        # -> (etag, parsed_body). On a repeat GET we send If-None-Match; a 304
        # replays the cached body, so the hot location/ship/online/fleet pollers
        # pay ~1 rate-token instead of a full 200's 2 when data is unchanged.
        # Bounded by _ETAG_CACHE_MAX; sits BELOW the get_location/get_ship_type
        # TTL memos. Lock-free by design (GIL-atomic dict ops + idempotent
        # eviction), mirroring fleet_esi/market_esi's ETag caches.
        self._etag_cache: "dict[str, tuple]" = {}
        self.last_esi_error: str = ""

        self._session = requests.Session()
        self._session.headers.update(HEADERS)

        self._load_tokens(defer_refresh=defer_refresh)

    # ── Properties ────────────────────────────────────────────────────────────

    @property
    def is_authenticated(self) -> bool:
        return self._refresh_token is not None

    @property
    def character_id(self) -> int | None:
        return self._character_id

    @property
    def character_name(self) -> str | None:
        return self._character_name

    @property
    def access_token(self) -> str | None:
        # Double-checked locking: fast path first (no lock contention for
        # the common case of a still-valid token), then re-check under lock
        # before actually refreshing.
        margin = timedelta(seconds=5)
        now = datetime.now(timezone.utc)
        if self._access_token and self._expires_at and now + margin < self._expires_at:
            return self._access_token
        # Expired or near-expiry: take the lock and re-check.
        with self._refresh_lock:
            now = datetime.now(timezone.utc)
            if self._access_token and self._expires_at and now + margin < self._expires_at:
                # Another thread refreshed while we waited.
                return self._access_token
            if self._refresh_token:
                if self._in_refresh_backoff():
                    # A recent refresh failed: no SSO POST until the
                    # backoff window has passed (ESI-3).
                    return None
                self._do_refresh()
                return self._access_token
            return None

    # SSO refresh backoff: first delay, doubling per failure, capped.
    _REFRESH_BACKOFF_FIRST = 60.0
    _REFRESH_BACKOFF_MAX = 300.0

    def _in_refresh_backoff(self) -> bool:
        """True while a failed refresh's backoff window is still open."""
        failed_at = getattr(self, "_refresh_failed_at", None)
        if failed_at is None:
            return False
        delay = getattr(self, "_refresh_backoff", 0.0) or 0.0
        return time.monotonic() - failed_at < delay

    def _note_refresh_failure(self) -> None:
        """Stamp a failed refresh: 60 s, then doubling, capped at 300 s."""
        prev = getattr(self, "_refresh_backoff", 0.0) or 0.0
        if prev <= 0:
            delay = self._REFRESH_BACKOFF_FIRST
        else:
            delay = min(prev * 2, self._REFRESH_BACKOFF_MAX)
        self._refresh_backoff = delay
        self._refresh_failed_at = time.monotonic()

    def _clear_refresh_backoff(self) -> None:
        self._refresh_failed_at = None
        self._refresh_backoff = 0.0

    def adopt_tokens(self, other: "ESIAuth") -> None:
        """Take over a fresh login's tokens (re-authorizing a character that is
        already in the account list). Runs under this account's refresh lock,
        so an in-flight refresh of the OLD token finishes first and cannot
        wipe the fresh one afterwards; the refresh backoff is cleared."""
        with self._refresh_lock:
            self._refresh_token = other._refresh_token
            self._access_token = other._access_token
            self._expires_at = other._expires_at
            self._last_scopes = getattr(other, "_last_scopes", None)
            self._reauth_required = False
            self._clear_refresh_backoff()

    # ── PKCE Helpers ──────────────────────────────────────────────────────────

    @staticmethod
    def _generate_code_verifier() -> str:
        """Generate a PKCE code_verifier: base64url of 32 random bytes with
        trailing '=' padding stripped (RFC 7636 / CCP native SSO)."""
        return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")

    @staticmethod
    def _code_challenge_for(verifier: str) -> str:
        """Derive the S256 PKCE code_challenge: base64url of the SHA-256 of
        the verifier, padding stripped. The hash is taken over the ASCII
        bytes of the verifier string per RFC 7636."""
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    # ── Login Flow ────────────────────────────────────────────────────────────

    def login(self, on_complete: callable = None):
        """Start the SSO login flow in a background thread."""
        thread = threading.Thread(
            target=self._login_flow, args=(on_complete,), daemon=True
        )
        thread.start()

    def _login_flow(self, on_complete: callable = None):
        """Run the full OAuth2 authorization code flow."""
        try:
            self._login_flow_inner(on_complete)
        except Exception as e:
            print(f"[ESI Auth] Login flow crashed: {e}")
            # Log to file for debugging frozen builds
            try:
                log_path = os.path.join(app_dir(), "esi_auth_error.log")
                with open(log_path, "a") as f:
                    import traceback
                    f.write(f"{datetime.now()} Login flow error:\n")
                    traceback.print_exc(file=f)
                    f.write("\n")
            except Exception:
                pass
            if on_complete:
                on_complete(False, f"Login error: {e}")

    def _login_flow_inner(self, on_complete: callable = None):
        """Run the full OAuth2 authorization code flow (inner)."""
        state = secrets.token_urlsafe(32)

        # PKCE: generate a fresh verifier/challenge for this login attempt.
        # Stored on the instance so _exchange_code can present the verifier.
        # In confidential mode these stay None and no PKCE params are sent.
        self._code_verifier = None
        code_challenge = None
        if self._use_pkce:
            self._code_verifier = self._generate_code_verifier()
            code_challenge = self._code_challenge_for(self._code_verifier)

        # NET-4: cancel any waiting login callback on this port and keep result per server.
        cancel_active_callback_server(self.callback_port)
        try:
            server = HTTPServer(("127.0.0.1", self.callback_port), _CallbackHandler)
        except OSError as e:
            print(f"[ESI Auth] Could not start callback server: {e}")
            if on_complete:
                on_complete(False, f"Port {self.callback_port} in use")
            return
        server._auth_result = {"code": None, "state": None, "error": None}
        server._cancelled = False
        with _CALLBACK_SERVERS_LOCK:
            _ACTIVE_CALLBACK_SERVERS[self.callback_port] = server

        # Build auth URL and open browser
        params = {
            "response_type": "code",
            "redirect_uri": self.callback_url,
            "client_id": self.client_id,
            "scope": " ".join(requested_scopes()),
            "state": state,
        }
        if self._use_pkce:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        auth_url = f"{SSO_AUTH_URL}?{urlencode(params)}"
        webbrowser.open(auth_url)
        print("[ESI Auth] Opened browser for EVE login...")

        # Wait for callback (timeout after 120s)
        server.timeout = 120
        try:
            server.handle_request()
        except Exception:
            pass
        finally:
            with _CALLBACK_SERVERS_LOCK:
                if _ACTIVE_CALLBACK_SERVERS.get(self.callback_port) is server:
                    _ACTIVE_CALLBACK_SERVERS.pop(self.callback_port, None)
            try:
                server.server_close()
            except Exception:
                pass

        if getattr(server, "_cancelled", False):
            return

        result = getattr(server, "_auth_result", {}) or {}
        if result.get("error"):
            print(f"[ESI Auth] Error: {result['error']}")
            if on_complete:
                on_complete(False, result["error"])
            return

        if not result.get("code"):
            print("[ESI Auth] No auth code received (timeout?)")
            if on_complete:
                on_complete(False, "Timed out waiting for login")
            return

        if result.get("state") != state:
            print("[ESI Auth] State mismatch — possible CSRF attack")
            if on_complete:
                on_complete(False, "State mismatch")
            return

        # Exchange code for tokens
        success = self._exchange_code(result["code"])
        if success:
            # character_id is known now; move token_file from the temp/legacy
            # path to the per-character canonical path once, then save.
            try:
                self._migrate_to_per_character_path()
                self._save_tokens()
            except Exception as e:
                log.warning("[ESI Auth] Could not save new login tokens: %s", exc_where(e))
                print(f"[ESI Auth] Warning: login succeeded but tokens could not be saved: {e}")
            print(f"[ESI Auth] Logged in as {self._character_name} "
                  f"(ID: {self._character_id})")

        if on_complete:
            on_complete(success, self._character_name if success else "Token exchange failed")

    def _exchange_code(self, code: str) -> bool:
        """Exchange authorization code for access + refresh tokens.

        PKCE (public) flow: form body carries grant_type, code, client_id and
        the code_verifier — no Authorization header, no client_secret.
        Confidential flow: HTTP Basic client_id:client_secret, body carries
        only grant_type and code (unchanged legacy behavior)."""
        if self._use_pkce:
            headers = {"Content-Type": "application/x-www-form-urlencoded"}
            data = {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.client_id,
                "code_verifier": self._code_verifier or "",
            }
        else:
            auth_header = base64.b64encode(
                f"{self.client_id}:{self.client_secret}".encode()
            ).decode()
            headers = {
                "Authorization": f"Basic {auth_header}",
                "Content-Type": "application/x-www-form-urlencoded",
            }
            data = {
                "grant_type": "authorization_code",
                "code": code,
            }

        try:
            resp = self._session.post(
                SSO_TOKEN_URL,
                headers=headers,
                data=data,
                timeout=15,
            )
            if not resp.ok:
                print(f"[ESI Auth] Token exchange failed: {resp.status_code} {resp.text}")
                return False

            data = resp.json()
            self._access_token = data["access_token"]
            self._refresh_token = data["refresh_token"]
            self._expires_at = datetime.now(timezone.utc) + timedelta(
                seconds=data.get("expires_in", 1199)
            )
            # A fresh login is a fresh credential: no refresh backoff left.
            self._clear_refresh_backoff()

            # Verifier is single-use; drop it once the code is redeemed.
            self._code_verifier = None

            # Decode JWT to get character info
            self._decode_character_info()
            return True

        except Exception as e:
            print(f"[ESI Auth] Token exchange error: {e}")
            return False

    def _do_refresh(self) -> bool:
        """Refresh the access token using the refresh token.

        Returns True on success. Returns False on transient failure
        (network error, timeout, 5xx) — the caller may retry later with
        the existing refresh token still intact. On terminal failure
        (HTTP 400 invalid_grant — EVE SSO revoked the refresh token),
        clears all token state and persists an empty token file so the
        class cannot linger in a zombie-authenticated state.

        Every failure stamps the refresh backoff (_note_refresh_failure) and a
        success clears it. Only the access_token property honours the window;
        a direct call here always POSTs.

        RLock guards the body so concurrent callers (access_token property,
        _load_tokens) don't race on the refresh-token rotation that SSO
        performs on every successful refresh.

        PKCE (public) flow sends grant_type, refresh_token and client_id form
        fields with no Authorization header / no client_secret. Confidential
        flow keeps HTTP Basic client_id:client_secret (unchanged). A 400
        invalid_grant (e.g. tokens minted under the old confidential app) is
        treated as terminal for both flows: state is cleared and an empty
        token file persisted so the user is dropped to the re-auth path
        instead of crashing.
        """
        with self._refresh_lock:
            if self._use_pkce:
                headers = {"Content-Type": "application/x-www-form-urlencoded"}
                data = {
                    "grant_type": "refresh_token",
                    "refresh_token": self._refresh_token,
                    "client_id": self.client_id,
                }
            else:
                auth_header = base64.b64encode(
                    f"{self.client_id}:{self.client_secret}".encode()
                ).decode()
                headers = {
                    "Authorization": f"Basic {auth_header}",
                    "Content-Type": "application/x-www-form-urlencoded",
                }
                data = {
                    "grant_type": "refresh_token",
                    "refresh_token": self._refresh_token,
                }

            try:
                resp = self._session.post(
                    SSO_TOKEN_URL,
                    headers=headers,
                    data=data,
                    timeout=15,
                )
            except (requests.Timeout, requests.ConnectionError) as e:
                # Transient: network didn't reach SSO. Keep refresh token.
                print(f"[ESI Auth] Token refresh transient network error: {e}")
                self._access_token = None
                self._note_refresh_failure()
                return False
            except Exception as e:
                print(f"[ESI Auth] Refresh error: {e}")
                self._access_token = None
                self._note_refresh_failure()
                return False

            if not resp.ok:
                # Distinguish terminal (invalid_grant = SSO revoked) from
                # transient (5xx, rate-limit, etc). 400 with invalid_grant
                # means the refresh token is dead — no point keeping it.
                terminal = False
                if resp.status_code == 400:
                    try:
                        err = resp.json().get("error", "")
                    except Exception:
                        err = ""
                    if err == "invalid_grant":
                        terminal = True
                if terminal:
                    print(
                        f"[ESI Auth] Refresh token revoked by SSO "
                        f"(invalid_grant) for {self._character_name}; "
                        f"clearing local credentials"
                    )
                    self._access_token = None
                    self._refresh_token = None
                    self._expires_at = None
                    self._note_refresh_failure()
                    # Persist an empty token file so on next start we don't
                    # silently "restore" a dead session.
                    try:
                        self._save_tokens()
                    except Exception as e:
                        print(f"[ESI Auth] Could not persist empty tokens: {e}")
                        log.exception(
                            "[ESI Auth] Could not persist empty tokens after "
                            "invalid_grant for %s", self._character_name
                        )
                    return False
                # Transient server-side failure — preserve refresh_token so
                # we can retry on the next expiry tick.
                print(
                    f"[ESI Auth] Token refresh transient failure: "
                    f"{resp.status_code}"
                )
                self._access_token = None
                self._note_refresh_failure()
                return False

            try:
                data = resp.json()
                old_access_token = self._access_token
                import hub_identity
                hub_identity.capture_baseline_scopes(self, old_access_token)
                self._access_token = data["access_token"]
                self._refresh_token = data["refresh_token"]
                self._expires_at = datetime.now(timezone.utc) + timedelta(
                    seconds=data.get("expires_in", 1199)
                )
                self._clear_refresh_backoff()
                hub_identity.check_normal_refresh_scopes(self, self._access_token)
            except Exception as e:
                print(f"[ESI Auth] Refresh response parse error: {e}")
                self._access_token = None
                self._note_refresh_failure()
                return False
            # NET-5: Keep the working access/refresh token in memory even if saving fails.
            try:
                self._save_tokens()
            except Exception as e:
                log.warning("[ESI Auth] Could not persist refreshed tokens: %s", exc_where(e))
                print(f"[ESI Auth] Warning: tokens refreshed in memory but could not be saved: {e}")
            return True

    @staticmethod
    def _decode_jwt_payload(token: str) -> dict:
        """Decode the (unverified) payload segment of a JWT into a dict.

        Returns {} on any malformed/empty input. The token signature is NOT
        verified — we only read claims SSO already issued to us (sub, name,
        scp), so this is purely a local decode, not a trust boundary."""
        try:
            payload_b64 = token.split(".")[1]
            padding = 4 - len(payload_b64) % 4
            if padding != 4:
                payload_b64 += "=" * padding
            return json.loads(base64.urlsafe_b64decode(payload_b64))
        except Exception:
            return {}

    def _decode_character_info(self):
        """Extract character ID and name from the JWT access token."""
        try:
            payload = self._decode_jwt_payload(self._access_token or "")
            if not payload:
                # Undecodable/absent token — leave any previously-loaded
                # character_id/name intact (matches prior behavior where a
                # decode failure was swallowed without overwriting state).
                return
            self._last_scopes = frozenset(self._scopes_from_payload(payload))

            # Subject format: "CHARACTER:EVE:1234567890"
            sub = payload.get("sub", "")
            parts = sub.split(":")
            if len(parts) == 3:
                self._character_id = int(parts[2])

            self._character_name = payload.get("name", "Unknown")

        except Exception as e:
            print(f"[ESI Auth] Error decoding JWT: {e}")

    def granted_scopes(self) -> set[str]:
        """Return the set of ESI scopes this character's token was granted.

        Reads the `scp` claim from the access-token JWT (SSO grants scopes
        only at login, so a token minted before a new scope was added will
        not carry it). The claim may be a list of scope strings or a single
        space-separated string — both are handled. Triggers a refresh via the
        access_token property if no decoded token is in memory yet. Returns an
        empty set on any error (missing/expired token, malformed JWT), so
        callers can treat 'unknown' as 'not granted' and route to re-auth.

        With no token in memory (a failed refresh dropped it) an account that
        still holds its refresh token answers from the set cached at the last
        decode, so this does no network I/O then; only with no cached set does
        it fall back to the lazy access_token read. That read is skipped
        entirely once a refresh has failed (until a success clears the stamp),
        even past the backoff window: scope checks run on the Tk thread and
        must not wait on a 15 s SSO POST."""
        token = getattr(self, "_access_token", None)
        if not token:
            cached = getattr(self, "_last_scopes", None)
            if cached is not None and getattr(self, "_refresh_token", None):
                return set(cached)
            if getattr(self, "_refresh_failed_at", None) is not None:
                return set()
            # Lazily obtain a valid access token (may refresh) so a freshly
            # loaded account still reports its scopes. Never raises.
            try:
                token = self.access_token
            except Exception:
                token = None
        if not token:
            return set()
        payload = self._decode_jwt_payload(token)
        scopes = self._scopes_from_payload(payload)
        if payload:
            self._last_scopes = frozenset(scopes)
        return scopes

    @staticmethod
    def _scopes_from_payload(payload: dict) -> set[str]:
        """The `scp` claim of a decoded JWT payload as a set (list or
        space-separated string); empty when absent or malformed."""
        scp = payload.get("scp") if isinstance(payload, dict) else None
        if isinstance(scp, str):
            return {s for s in scp.split(" ") if s}
        if isinstance(scp, (list, tuple)):
            return {s for s in scp if isinstance(s, str) and s}
        return set()

    def has_scope(self, scope: str) -> bool:
        """True iff this character's token was granted `scope`. Defensive:
        returns False on any decode error or missing token."""
        return scope in self.granted_scopes()

    def missing_scopes(self) -> set[str]:
        """The scopes in the current ``SCOPES`` list this token was NOT granted.

        Empty set = fully scoped for every feature. A token minted before scopes
        were added (e.g. the Market Scanner's structure-market + contract scopes,
        or the fittings scopes) reports those as missing so the UI can flag ⚠ +
        offer Re-authorize for ANY missing scope — not just fittings. Defensive:
        an unreadable/expired token (no granted scopes) reports every scope
        missing, routing the user to re-auth rather than silently degrading.

        Unknown is not missing: an account that holds its refresh token but has
        neither an access token nor a cached scope set (its refresh failed and
        nothing was ever decoded) reports an EMPTY set rather than every scope."""
        granted = self.granted_scopes()
        if (not granted
                and getattr(self, "_refresh_token", None)
                and not getattr(self, "_access_token", None)
                and getattr(self, "_last_scopes", None) is None):
            return set()
        return {s for s in SCOPES if s not in granted}

    def has_market_structure_scope(self) -> bool:
        """True iff this token can pull a citadel/structure market (design §6.3).

        Gates the authed structure-market path. When False the Market Scanner
        falls back to public region orders / public contracts (degraded mode) and
        the UI shows the existing ⚠ re-auth indicator for this character."""
        return self.has_scope(MARKET_STRUCTURE_SCOPE)

    def has_market_contract_scope(self) -> bool:
        """True iff this token can read corp/alliance contracts (design §6.3).

        Gates the corp-contract path only; public region contracts need no scope,
        so the contract scan still runs (public-only) when this is False."""
        return any(self.has_scope(s) for s in MARKET_CONTRACT_SCOPES)

    def logout(self):
        """Clear stored tokens."""
        with self._refresh_lock:
            self._access_token = None
            self._refresh_token = None
            self._expires_at = None
            self._character_id = None
            self._character_name = None
            if os.path.exists(self.token_file):
                os.remove(self.token_file)
        print("[ESI Auth] Logged out")

    # ── Token Persistence ────────────────────────────────────────────────────

    def _resolve_token_path(self) -> str:
        """Return the canonical per-character token path if character_id
        is known, else the currently configured token_file. Pure function
        — does NOT mutate state or touch the filesystem."""
        if self._character_id:
            return os.path.join(
                TOKEN_DIR, f"esi_tokens_{self._character_id}.json"
            )
        return self.token_file

    def _migrate_to_per_character_path(self):
        """One-shot transition: after first successful login, move the
        token file from a temp/legacy path to the per-character canonical
        path. Idempotent. Called only when character_id just became known
        (i.e. right after _exchange_code succeeds), not on every save."""
        if not self._character_id:
            return
        target = self._resolve_token_path()
        if self.token_file == target:
            return
        old_path = self.token_file
        self.token_file = target
        if old_path and os.path.exists(old_path):
            try:
                os.remove(old_path)
            except OSError:
                pass

    def _save_tokens(self):
        """Atomically write tokens to self.token_file. No path resolution,
        no rename side effects. Delegates to app_io.atomic_write_json, which
        writes to {path}.tmp then os.replace()s into place so a crash
        mid-write cannot corrupt the token file (and cleans up the .tmp on
        failure before re-raising)."""
        data = {
            "refresh_token": self._refresh_token,
            "character_id": self._character_id,
            "character_name": self._character_name,
        }
        final_path = self.token_file
        # Ensure parent exists (tests use tmp_path which already does).
        parent = os.path.dirname(final_path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        atomic_write_json(final_path, data, indent=2)

    def _load_tokens(self, *, defer_refresh: bool = False):
        """Load tokens from disk and refresh if available (unless deferred, NET-9)."""
        if not os.path.exists(self.token_file):
            return
        try:
            raw = app_io.read_bytes_retrying(
                self.token_file,
                attempts=app_io.SETTINGS_READ_ATTEMPTS,
                delay=app_io.SETTINGS_READ_DELAY_S,
            )
            data = json.loads(app_io.decode_bom_text(raw))
            if not isinstance(data, dict):
                log.warning("[ESI Auth] Token file %s is not a JSON object; leaving it untouched", self.token_file)
                return
            self._refresh_token = data.get("refresh_token")
            self._character_id = data.get("character_id")
            self._character_name = data.get("character_name")

            if self._refresh_token and not defer_refresh:
                # Refresh to get a valid access token
                if self._do_refresh():
                    self._decode_character_info()
                    print(f"[ESI Auth] Restored session: {self._character_name}")
                elif self._refresh_token:
                    # Transient failure (network, 5xx, 429): keep the account
                    # and its refresh token; the backoff window paces the
                    # retry (ESI-3). Only invalid_grant clears the token, in
                    # _do_refresh.
                    print("[ESI Auth] Token refresh failed at start-up; "
                          "keeping the account, will retry")
                else:
                    print("[ESI Auth] Stored token expired, re-login needed")
        except Exception as e:
            print(f"[ESI Auth] Error loading tokens: {e}")

    # ── ESI API Helpers ──────────────────────────────────────────────────────

    # Upper bound on the per-instance ETag cache (B2). The hot pollers touch a
    # small fixed set of paths; a long multi-region infra scan adds one entry per
    # resolved structure, so cap growth and evict oldest-first when full.
    _ETAG_CACHE_MAX = 512

    @staticmethod
    def _etag_key(path: str, params: "dict | None") -> str:
        """Key for the ETag cache: the path with any query params folded in
        deterministically, so two GETs to the same path with DIFFERENT params
        (e.g. per-system structure searches) never collide on one ETag entry.
        Param-less calls (the location/ship/online/fleet pollers) key on the bare
        path. Mirrors market_esi's per-(region, type) cache_key folding."""
        if not params:
            return path
        return f"{path}?{urlencode(sorted(params.items()))}"

    def _etag_store(self, key: str, etag: str, body) -> None:
        """Record ``(etag, body)`` under ``key``, bounding the cache to
        ``_ETAG_CACHE_MAX`` by evicting the oldest inserted entry (dicts preserve
        insertion order). Eviction is best-effort/idempotent — safe lock-free."""
        cache = self._etag_cache
        if key not in cache and len(cache) >= self._ETAG_CACHE_MAX:
            cache.pop(next(iter(cache)), None)
        cache[key] = (etag, body)

    def esi_get_ex(self, path: str, params: dict = None) -> tuple[object | None, int, dict]:
        """Authenticated GET returning (parsed_json_or_None, http_status, headers).

        Same auth/refresh/rate-limit/logging behaviour as ``esi_get`` but also
        surfaces the HTTP status and response headers, so bulk callers (the infra
        region scanner) can read the ``X-ESI-Error-Limit-Remain``/``-Reset``
        budget headers that ``esi_get`` discards. ``esi_get`` delegates here and
        returns element ``[0]``, so every existing caller is untouched.

        Returns ``(None, 0, {})`` on the no-token and exception paths (keeping the
        delegation None-returning) and ``(None, status, headers)`` on a non-OK
        response — with the SAME quiet-error suppression as before. Token refresh
        happens in the ``access_token`` property before the request, so there is
        no post-401 retry to preserve.

        ETag/conditional GET (B2): a per-instance cache (see ``_etag_cache`` in
        ``__init__``) maps the path(+params) key to the last ``(ETag, body)``.
        When an ETag is known it is replayed as ``If-None-Match``; a **304** then
        returns the cached body AS A 200 — transparent to every caller (``esi_get``
        still gets the body; the infra scanner still sees a success + the real
        budget headers off the 304). Only true 200s that carry an ``ETag`` header
        are cached; error/304 bodies are never stored. This layer sits BELOW the
        get_location/get_ship_type TTL memos (they memoize whatever body this
        returns), so nothing goes stale."""
        token = self.access_token
        if not token:
            return None, 0, {}
        key = self._etag_key(path, params)
        cached = self._etag_cache.get(key)
        req_headers = {"Authorization": f"Bearer {token}"}
        if cached is not None:
            req_headers["If-None-Match"] = cached[0]
        try:
            rgroup = path.split("/", 2)[1] if path.startswith("/") else ""
            rate_limit('esi', route_group=rgroup)
            resp = self._session.get(
                f"{ESI_BASE}{path}",
                headers=req_headers,
                params=params,
                timeout=10,
            )
            raw = getattr(resp, "headers", {}) or {}
            headers = dict(raw)
            if resp.status_code == 304:
                # A 304 only comes back because we sent If-None-Match from the
                # cache: replay the stored body AS a 200 so esi_get and the infra
                # scanner see an ordinary success (the real budget headers off the
                # 304 are still surfaced). Never call .json() on a 304 (empty body).
                if cached is not None:
                    return cached[1], 200, headers
                return None, 304, headers
            if resp.ok:
                body = resp.json()
                if resp.status_code == 200:
                    etag = raw.get("ETag")
                    if etag:
                        self._etag_store(key, etag, body)
                return body, resp.status_code, headers
            _record_esi_backoff(resp, route_group=path.split("/", 2)[1] if path.startswith("/") else "")
            # Suppress noisy expected errors
            if resp.status_code == 404 and "/fleet/" in path:
                pass  # Not in fleet
            elif resp.status_code == 403 and "/structures/" in path:
                pass  # No access to structure (different corp/alliance)
            else:
                print(f"[ESI] {path} returned {resp.status_code}")
            return None, resp.status_code, headers
        except Exception as e:
            if type(e).__name__ == "RateLimitedError":
                return None, 429, {}
            print(f"[ESI] Error: {e}")
        return None, 0, {}

    def esi_get(self, path: str, params: dict = None) -> dict | list | None:
        """Make an authenticated GET request to ESI."""
        return self.esi_get_ex(path, params)[0]

    def esi_post_ex(self, path: str, json_data: dict = None) -> tuple[dict | list | bool | None, int | None]:
        """Status-aware authenticated POST -> ``(body, status)`` (NET-2/NET-8)."""
        token = self.access_token
        if not token:
            return None, 401
        status = None
        try:
            rate_limit('esi', route_group=path.split("/", 2)[1] if path.startswith("/") else "")
            resp = self._session.post(
                f"{ESI_BASE}{path}",
                headers={"Authorization": f"Bearer {token}"},
                json=json_data,
                timeout=10,
            )
            status = resp.status_code
            if resp.ok:
                return (resp.json() if resp.text else True), status
            _record_esi_backoff(resp, route_group=path.split("/", 2)[1] if path.startswith("/") else "")
            print(f"[ESI] POST {path} returned {resp.status_code}")
        except Exception as e:
            if type(e).__name__ == "RateLimitedError":
                return None, 429
            print(f"[ESI] Error: {e}")
        return None, status

    def esi_post(self, path: str, json_data: dict = None) -> dict | list | None:
        """Make an authenticated POST request to ESI."""
        body, _status = self.esi_post_ex(path, json_data)
        return body

    def esi_put(self, path: str, json_data: dict = None) -> bool:
        """Make an authenticated PUT request to ESI.

        Returns True when ESI accepts the write (any 2xx, e.g. the 204 that
        PUT /fleets/{id}/ returns); returns False and logs on a non-2xx
        status, a missing token, or a network error — mirroring the
        non-raising error convention of esi_post so failures don't surface
        into the GUI as exceptions."""
        return self.esi_put_ex(path, json_data)[0]

    def esi_put_ex(self, path: str, json_data: dict = None) -> tuple:
        """esi_put with a diagnosis: returns (ok, status_code_or_None, detail).

        detail is ESI's JSON "error" text when the body has one, else a short
        snippet of the response text, the exception text for a network error,
        or "no access token". Failures are logged (never the token or body)."""
        token = self.access_token
        if not token:
            log.warning("ESI PUT %s skipped: no access token", path)
            return False, None, "no access token"
        try:
            rgroup = path.split("/", 2)[1] if path.startswith("/") else ""
            rate_limit('esi', route_group=rgroup)
            resp = self._session.put(
                f"{ESI_BASE}{path}",
                headers={"Authorization": f"Bearer {token}"},
                json=json_data,
                timeout=10,
            )
            if resp.ok:
                return True, resp.status_code, ""
            _record_esi_backoff(resp, route_group=rgroup)
            detail = ""
            try:
                body = resp.json()
                if isinstance(body, dict) and body.get("error"):
                    detail = str(body["error"])
            except Exception:
                pass
            if not detail:
                detail = str(getattr(resp, "text", "") or "").strip()
            detail = detail[:200]
            log.warning("ESI PUT %s returned %s: %s", path, resp.status_code, detail)
            return False, resp.status_code, detail
        except Exception as e:
            log.warning("ESI PUT %s failed: %s", path, e)
            return False, None, str(e)[:200]

    def esi_delete(self, path: str) -> bool:
        """Make an authenticated DELETE request to ESI.

        Returns True when ESI accepts the delete (any 2xx, e.g. the 204 that
        DELETE /characters/{id}/fittings/{fid}/ returns); returns False and
        logs on a non-2xx status, a missing token, or a network error
        (same non-raising convention as esi_post/esi_put)."""
        token = self.access_token
        if not token:
            return False
        try:
            rgroup = path.split("/", 2)[1] if path.startswith("/") else ""
            rate_limit('esi', route_group=rgroup)
            resp = self._session.delete(
                f"{ESI_BASE}{path}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=10,
            )
            if resp.ok:
                return True
            _record_esi_backoff(resp, route_group=rgroup)
            print(f"[ESI] DELETE {path} returned {resp.status_code}")
        except Exception as e:
            print(f"[ESI] Error: {e}")
        return False

    @staticmethod
    def esi_post_public(path: str, body) -> dict | list | None:
        """Public ESI POST — no auth, no token. For endpoints that don't require scopes
        (e.g. /universe/ids/, /characters/affiliation/). Returns None on failure."""
        data, _status = ESIAuth.esi_post_public_ex(path, body)
        return data

    @staticmethod
    def esi_get_public_ex(path: str, session=None
                          ) -> tuple[dict | list | None, int | None, dict]:
        """Public ESI GET (no auth, e.g. /corporations/{id}/) -> ``(body,
        status, headers)``, the shape of the authenticated ``esi_get_ex``.

        Shared ``rate_limit('esi')`` bucket, house headers, 10 s timeout.
        ``session`` is an optional ``requests.Session`` so a batch reuses one
        connection; omitted, the module-level ``requests.get`` is used.
        ``body`` is the parsed JSON for an OK response, else ``None`` (an
        error body is not parsed; bad JSON on an OK response gives ``None``).
        ``status`` is the HTTP status, ``None`` when no response was received.
        ``headers`` is a plain dict copy (keys as ESI sent them; read them
        case-insensitively), ``{}`` when there was no response or it carried
        none. Never raises."""
        status = None
        headers: dict = {}
        try:
            rgroup = path.split("/", 2)[1] if path.startswith("/") else ""
            rate_limit('esi', route_group=rgroup)
            getter = session.get if session is not None else requests.get
            resp = getter(ESI_BASE + path, headers=HEADERS, timeout=10)
            status = resp.status_code
            try:
                headers = dict(getattr(resp, "headers", None) or {})
            except Exception as e:          # an odd headers object: the body still counts
                log.warning("[ESI] public GET headers unreadable: %s", exc_where(e))
                headers = {}
            if resp.ok:
                return resp.json(), status, headers
            _record_esi_backoff(resp, route_group=rgroup)
        except Exception as e:
            if type(e).__name__ == "RateLimitedError":
                return None, 429, {}
            log.warning("[ESI] public GET failed: %s", exc_where(e))
        return None, status, headers

    @staticmethod
    def esi_post_public_ex(path: str, body) -> tuple[dict | list | None, int | None]:
        """Status-aware sibling of ``esi_post_public`` -> ``(body, status)``.

        Same URL, headers, timeout and rate limiting. ``body`` is the parsed
        JSON for an OK response and ``None`` otherwise (a non-OK error body is
        not parsed). ``status`` is the HTTP status, or ``None`` when no
        response was received (network error / exception)."""
        url = ESI_BASE + path
        headers = {**HEADERS, "Content-Type": "application/json"}
        status = None
        try:
            rate_limit('esi', route_group=path.split("/", 2)[1] if path.startswith("/") else "")
            resp = requests.post(url, json=body, headers=headers, timeout=10)
            status = resp.status_code
            if resp.ok:
                return resp.json(), status
            _record_esi_backoff(resp, route_group=path.split("/", 2)[1] if path.startswith("/") else "")
        except Exception as e:
            if type(e).__name__ == "RateLimitedError":
                return None, 429
            log.exception("[ESI] public POST %s failed", path)
        return None, status

    # ── Character Info ───────────────────────────────────────────────────────

    # TTL for the get_location()/get_ship_type() per-instance memo (B3). ESI's
    # own server-side cache on these endpoints is ~5s; 4s keeps us just under
    # that so a memoized read is never staler than a fresh one would be.
    _POLL_MEMO_TTL_S = 4.0

    def get_location(self) -> dict | None:
        """Get the authenticated character's current location.

        Memoized for _POLL_MEMO_TTL_S seconds — see _loc_memo in __init__."""
        if not self._character_id:
            return None
        now = time.monotonic()
        if self._loc_memo is not None:
            ts, value = self._loc_memo
            if now - ts < self._POLL_MEMO_TTL_S:
                return value
        value = self.esi_get(f"/characters/{self._character_id}/location/")
        if value is not None:
            self._loc_memo = (now, value)
        return value

    def get_ship_type(self) -> dict | None:
        """Get the authenticated character's current ship.

        Memoized for _POLL_MEMO_TTL_S seconds — see _ship_memo in __init__."""
        if not self._character_id:
            return None
        now = time.monotonic()
        if self._ship_memo is not None:
            ts, value = self._ship_memo
            if now - ts < self._POLL_MEMO_TTL_S:
                return value
        value = self.esi_get(f"/characters/{self._character_id}/ship/")
        if value is not None:
            self._ship_memo = (now, value)
        return value

    # ESI's own server-side cache on /implants/ is 120 s; matching it means a
    # memo hit is never staler than a fresh call would have been, and CCP's best
    # practices are blunt that circumventing the cache can get an app banned.
    _IMPLANT_MEMO_TTL_S = 120.0

    def get_implants(self) -> list | None:
        """Implant type ids plugged into the character's ACTIVE clone.

        ``GET /characters/{id}/location`` tells you where a pilot is;
        ``/implants/`` tells you what is in their head right now. Returns a list
        of type ids (possibly empty — a clean clone), or ``None`` when the call
        fails or the token lacks ``esi-clones.read_implants.v1``.

        Memoized for ``_IMPLANT_MEMO_TTL_S`` (see ``_implants_memo``); the
        ETag/conditional-GET layer in ``esi_get_ex`` sits underneath. Rate-limit
        group ``char-detail`` (600 tokens / 15 min, keyed PER CHARACTER) — a
        bucket no other FCTool call touches today.

        An empty list is cached like any other success: "nothing plugged in" is
        a real answer, and re-asking every poll would waste the budget."""
        if not self._character_id:
            return None
        now = time.monotonic()
        if self._implants_memo is not None:
            ts, value = self._implants_memo
            if now - ts < self._IMPLANT_MEMO_TTL_S:
                return value
        value = self.esi_get(f"/characters/{self._character_id}/implants/")
        if isinstance(value, list):
            out = [int(v) for v in value if isinstance(v, (int, float))]
            self._implants_memo = (now, out)
            return out
        return None

    def set_waypoint(self, destination_id: int, clear_other: bool = False,
                     add_to_beginning: bool = False) -> bool:
        """Set an in-game waypoint."""
        token = self.access_token
        if not token:
            return False
        try:
            rate_limit('esi')
            resp = self._session.post(
                f"{ESI_BASE}/ui/autopilot/waypoint/",
                headers={"Authorization": f"Bearer {token}"},
                params={
                    "destination_id": destination_id,
                    "clear_other_waypoints": str(clear_other).lower(),
                    "add_to_beginning": str(add_to_beginning).lower(),
                },
                timeout=10,
            )
            return resp.status_code == 204
        except Exception as e:
            print(f"[ESI] Waypoint error: {e}")
            return False

    # ── Assets ───────────────────────────────────────────────────────────────

    def get_assets(self, *, with_status: bool = False):
        """Get all character assets (auto-paginated).

        Returns a flat list of asset items with type_id, location_id, etc.

        **Every failure mode here returns a SHORT list, not an exception.** A
        403, a missing token, a non-ok page and a raised request all leave the
        loop with whatever pages already landed — so the returned list can be
        empty, complete, or silently TRUNCATED mid-pagination, and the caller
        cannot tell those apart. That is fine for a reader asking "does this
        character own a dreadnought?" (a false negative costs a missing row) and
        actively dangerous for one asking "how much is in this ship's hold?" —
        a truncated pull reads as an EMPTY hold, which is a confident wrong
        answer rather than a missing one.

        ``with_status=True`` is the honest shape for the second kind of caller:
        it returns ``(assets, complete)`` where ``complete`` is False if ANY
        page was refused, errored or raised, and True only when pagination ran
        to ``x-pages``. The default call shape is unchanged, so every existing
        caller keeps today's behaviour.
        """
        if not self._character_id:
            return ([], False) if with_status else []
        all_assets = []
        complete = False
        self.last_assets_headers: dict[str, str] = {}
        page = 1
        while True:
            token = self.access_token
            if not token:
                break
            try:
                rate_limit('esi')
                resp = self._session.get(
                    f"{ESI_BASE}/characters/{self._character_id}/assets/",
                    headers={"Authorization": f"Bearer {token}"},
                    params={"page": page},
                    timeout=15,
                )
                if resp.status_code == 403:
                    # Scope not granted — silently return empty
                    print(f"[ESI] Assets scope not granted for {self._character_name}")
                    return ([], False) if with_status else []
                if not resp.ok:
                    break
                if page == 1:
                    self.last_assets_headers = {
                        "last_modified": str(resp.headers.get("Last-Modified") or resp.headers.get("last-modified") or ""),
                        "expires": str(resp.headers.get("Expires") or resp.headers.get("expires") or ""),
                    }
                items = resp.json()
                all_assets.extend(items)
                total_pages = int(resp.headers.get("x-pages", 1))
                if page >= total_pages:
                    # The ONLY exit that saw every page ESI said there were.
                    complete = True
                    break
                page += 1
            except Exception as e:
                print(f"[ESI] Assets page {page} error: {e}")
                break
        return (all_assets, complete) if with_status else all_assets

    # ── Fleet ────────────────────────────────────────────────────────────────

    def get_fleet_info(self) -> dict | None:
        """Return the authed character's current fleet info as
        {'fleet_id', 'fleet_boss_id', 'role'}, or None if not in a fleet."""
        if not self._character_id:
            return None
        data = self.esi_get(f"/characters/{self._character_id}/fleet/")
        if isinstance(data, dict) and "fleet_id" in data:
            return {
                "fleet_id": data["fleet_id"],
                "fleet_boss_id": data.get("fleet_boss_id"),
                "role": data.get("role"),
            }
        return None

    def get_fleet_info_ex(self) -> tuple:
        """Like get_fleet_info but tells "not in a fleet" from "could not ask".

        Returns (info, 200) on a fleet body (same dict shape as get_fleet_info),
        (None, 404) when ESI says the character is not in a fleet, and
        (None, status) otherwise (status 0 = no token / no character / the
        request raised)."""
        if not self._character_id:
            return None, 0
        data, status, _hdrs = self.esi_get_ex(
            f"/characters/{self._character_id}/fleet/")
        if status == 200 and isinstance(data, dict) and "fleet_id" in data:
            return {
                "fleet_id": data["fleet_id"],
                "fleet_boss_id": data.get("fleet_boss_id"),
                "role": data.get("role"),
            }, 200
        return None, (status if status != 200 else 0)

    @staticmethod
    def is_boss(info, character_id) -> bool:
        """True iff `info` (from get_fleet_info) shows `character_id` is the fleet
        boss — the only member allowed to read /fleets/{id}/members/."""
        return bool(info and info.get("fleet_boss_id") == character_id)

    def get_fleet_id(self) -> int | None:
        """The authed character's current fleet_id, or None if not in a fleet."""
        info = self.get_fleet_info()
        return info["fleet_id"] if info else None

    def get_fleet_members(self, fleet_id=None) -> list[dict] | None:
        """Fleet member roster. Pass a known fleet_id to avoid a redundant
        /characters/{id}/fleet/ lookup. ESI returns 403 unless the authed char
        is the fleet boss.
        Returns list of dicts with character_id, solar_system_id, ship_type_id, etc.
        """
        if fleet_id is None:
            fleet_id = self.get_fleet_id()
        if not fleet_id:
            return None
        return self.esi_get(f"/fleets/{fleet_id}/members/")

    def get_fleet_members_ex(self, fleet_id=None) -> tuple:
        """Like get_fleet_members but tells a definite answer from "could not
        ask".

        Returns (members, 200) on a roster list, (None, 403) when ESI refuses
        (not the fleet boss), (None, 404) when the fleet is gone, and
        (None, status) otherwise (status 0 = no token / no fleet id / the
        request raised / a 200 whose body was not a list). With no fleet_id
        the id is resolved through get_fleet_info_ex first, and its status is
        returned when that fails."""
        if fleet_id is None:
            info, status = self.get_fleet_info_ex()
            if info is None:
                return None, status
            fleet_id = info["fleet_id"]
        if not fleet_id:
            return None, 0
        data, status, _hdrs = self.esi_get_ex(f"/fleets/{fleet_id}/members/")
        if status == 200 and isinstance(data, list):
            return data, 200
        return None, (status if status != 200 else 0)

    def get_fleet_member_locations(self, members=None) -> dict[str, tuple[str, str, str]]:
        """Get a map of character_name -> (system_name, region_name, ship_name).
        Accepts optional pre-fetched members list to avoid duplicate ESI calls."""
        if members is None:
            members = self.get_fleet_members()
        if not members:
            return {}

        from jump_range import get_system_info
        from zkill_monitor import resolve_name

        self._prime_character_names(members)
        result = {}
        for m in members:
            char_id = m.get("character_id")
            sys_id = m.get("solar_system_id")
            ship_type_id = m.get("ship_type_id")
            if char_id and sys_id:
                char_name = resolve_name(char_id, "character")
                sys_info = get_system_info(sys_id)
                sys_name = sys_info.get("name", "???") if sys_info else "???"
                region_name = self._get_region_name(sys_info) if sys_info else ""
                ship_name = resolve_name(ship_type_id, "type") if ship_type_id else ""
                result[char_name] = (sys_name, region_name, ship_name)
        return result

    @staticmethod
    def _prime_character_names(members) -> None:
        """Bulk-resolve the not-yet-cached fleet character names (up to 1,000 ids
        per ``POST /universe/names/``) so ``resolve_name`` finds them cached
        instead of doing one serial GET per pilot. A failed or odd bulk answer
        is silently skipped: the per-member path then resolves as before."""
        try:
            from zkill_monitor import is_name_known, prime_names
            ids = sorted({m["character_id"] for m in members
                          if m.get("character_id") and m.get("solar_system_id")
                          and not is_name_known(m["character_id"], "character")})
            for i in range(0, len(ids), 1000):
                data = ESIAuth.esi_post_public("/universe/names/", ids[i:i + 1000])
                if isinstance(data, list):
                    prime_names((row["category"], row["id"], row["name"])
                                for row in data
                                if isinstance(row, dict)
                                and row.get("category") == "character"
                                and row.get("id") and row.get("name"))
        except Exception:
            log.exception("[ESI] fleet name prime failed")

    def _get_region_name(self, sys_info: dict) -> str:
        """Resolve system info -> constellation -> region name.

        Both hops are memoized in module-level dicts (_CONSTELLATION_REGION_MEMO,
        _REGION_NAME_MEMO) since constellation->region and region->name are
        static SDE data that never changes — a permanent memo is correct. Only
        successful lookups are cached; a failed/empty response is retried on
        the next call instead of being pinned as a permanent miss."""
        try:
            constellation_id = sys_info.get("constellation_id")
            if not constellation_id:
                return ""

            region_id = _CONSTELLATION_REGION_MEMO.get(constellation_id)
            if region_id is None:
                const_info = self.esi_get(f"/universe/constellations/{constellation_id}/")
                if not const_info:
                    return ""
                region_id = const_info.get("region_id")
                if not region_id:
                    return ""
                _CONSTELLATION_REGION_MEMO[constellation_id] = region_id

            region_name = _REGION_NAME_MEMO.get(region_id)
            if region_name is None:
                region_info = self.esi_get(f"/universe/regions/{region_id}/")
                if not region_info:
                    return ""
                region_name = region_info.get("name", "")
                if not region_name:
                    return ""
                _REGION_NAME_MEMO[region_id] = region_name
            return region_name
        except Exception:
            pass
        return ""

    def get_fleet(self, fleet_id: int) -> dict | None:
        """Read a fleet's settings, including its current MOTD.

        GET /fleets/{fleet_id}/ -> {motd, is_free_move, is_registered}.
        Boss-only on ESI's side; returns None on any error (esi_get convention).
        """
        return self.esi_get(f"/fleets/{fleet_id}/")

    def set_fleet_motd(self, fleet_id: int, motd: str) -> bool:
        """Write a fleet's MOTD via PUT /fleets/{fleet_id}/ (204 on success).

        Sends a motd-only body. Boss-only — ESI returns 403 for non-boss
        callers; the GUI gates on fleet_boss_id before calling. Returns True
        on success, False otherwise (esi_put convention)."""
        return self.esi_put(f"/fleets/{fleet_id}/", {"motd": motd})

    def set_fleet_motd_ex(self, fleet_id: int, motd: str) -> tuple:
        """set_fleet_motd with the esi_put_ex diagnosis (ok, status, detail)."""
        return self.esi_put_ex(f"/fleets/{fleet_id}/", {"motd": motd})

    # ── Character Fittings ───────────────────────────────────────────────────

    # Per-fitting field limits enforced before POST (ESI rejects out-of-range).
    _FITTING_NAME_MAX = 50
    _FITTING_DESC_MAX = 500
    _FITTING_ITEMS_MIN = 1
    _FITTING_ITEMS_MAX = 512

    def get_fittings(self, character_id: int) -> list[dict]:
        """List a character's in-game saved fittings.

        GET /characters/{character_id}/fittings/ -> array of
        {fitting_id, name, description, ship_type_id, items[]}. Each item is
        {type_id, flag(string), quantity}. Returns [] on any error."""
        data = self.esi_get(f"/characters/{character_id}/fittings/")
        return data if isinstance(data, list) else []

    def create_fitting_ex(self, character_id: int, body: dict) -> tuple[int | None, int | None, str]:
        """Status-aware sibling of :meth:`create_fitting`.

        Returns ``(fitting_id, status_code, error_text)``. Never raises.
        """
        body = self._sanitize_fitting_body(body)
        if body is None:
            return None, None, "Invalid fitting body"
        token = self.access_token
        if not token:
            return None, None, "No access token"
        path = f"/characters/{character_id}/fittings/"
        try:
            rate_limit('esi', route_group="characters")
            resp = self._session.post(
                f"{ESI_BASE}{path}",
                headers={"Authorization": f"Bearer {token}"},
                json=body,
                timeout=10,
            )
            if resp.ok:
                data = resp.json() if resp.text else {}
                fid = data.get("fitting_id") if isinstance(data, dict) else None
                return fid, resp.status_code, ""
            _record_esi_backoff(resp, route_group="characters")
            err_txt = ""
            try:
                err_body = resp.json()
                if isinstance(err_body, dict):
                    err_txt = str(err_body.get("error") or err_body.get("detail") or "")
            except Exception:
                err_txt = str(getattr(resp, "text", "") or "")[:200]
            print(f"[ESI] POST {path} returned {resp.status_code}")
            return None, resp.status_code, err_txt
        except Exception as e:
            if type(e).__name__ == "RateLimitedError":
                return None, 429, str(e)
            print(f"[ESI] Error: {e}")
            return None, None, str(e)

    def create_fitting(self, character_id: int, body: dict) -> int | None:
        """Save a fitting to a character's in-game Fittings.

        POST /characters/{character_id}/fittings/ -> {fitting_id}. Applies the
        client-side guards ESI enforces (name <= 50, description <= 500,
        1..512 items, drop any Invalid-flagged items) so a borderline fit is
        trimmed rather than rejected. Returns the new fitting_id, or None on
        failure / a rejected body."""
        return self.create_fitting_ex(character_id, body)[0]

    def delete_fitting(self, character_id: int, fitting_id: int) -> bool:
        """Delete one of a character's in-game saved fittings.

        DELETE /characters/{character_id}/fittings/{fitting_id}/ (204). There
        is no ESI update endpoint, so editing is delete + recreate. Returns
        True on success, False otherwise."""
        return self.esi_delete(
            f"/characters/{character_id}/fittings/{fitting_id}/"
        )

    def _sanitize_fitting_body(self, body: dict) -> dict | None:
        """Clamp/validate a fitting body to ESI's limits before POST.

        Truncates name/description, drops Invalid-flagged items, and rejects
        (returns None) a body whose item count falls outside 1..512 after
        filtering — the only case ESI cannot satisfy. The input dict is not
        mutated; a shallow copy with a filtered items list is returned."""
        if not isinstance(body, dict):
            return None
        clean = dict(body)
        name = clean.get("name") or ""
        clean["name"] = name[: self._FITTING_NAME_MAX]
        desc = clean.get("description") or ""
        clean["description"] = desc[: self._FITTING_DESC_MAX]
        items = [
            it for it in (clean.get("items") or [])
            if it.get("flag") != "Invalid"
        ]
        if not (self._FITTING_ITEMS_MIN <= len(items) <= self._FITTING_ITEMS_MAX):
            return None
        clean["items"] = items
        return clean

    # ── Names / Affiliations / Contacts ──────────────────────────────────────

    def resolve_names_to_ids_ex(self, names: list[str]) -> tuple[dict[str, int], list[str], str]:
        """AX1/NET-2: status-aware name resolution -> ``(resolved, failed_names, error)``.

        Names whose batch failed with 420/429/5xx/offline appear in ``failed_names``
        (distinct from genuinely unresolved names that EVE answered without a match).
        Thread-safe: returns failure info with the result instead of shared state."""
        out: dict[str, int] = {}
        failed: list[str] = []
        errs: list[str] = []
        if not names:
            return out, failed, ""
        seen: set[str] = set()
        cleaned: list[str] = []
        for n in names:
            if n in seen:
                continue
            seen.add(n)
            if 3 <= len(n) <= 37:
                cleaned.append(n)
        self._resolve_chunk_recursive(cleaned, out, failed, errs)
        return out, failed, (errs[0] if errs else "")

    def resolve_names_to_ids(self, names: list[str]) -> dict[str, int]:
        """Resolve a list of EVE names to character IDs."""
        out, _failed, err = self.resolve_names_to_ids_ex(names)
        self.last_esi_error = err
        return out

    def _resolve_chunk_recursive(
        self,
        chunk: list[str],
        out: dict[str, int],
        failed: list[str] | None = None,
        errs: list[str] | None = None,
    ) -> None:
        """Resolve a chunk, splitting in half ONLY on 400/404."""
        if not chunk:
            return
        INITIAL_CHUNK = 500
        if len(chunk) > INITIAL_CHUNK:
            for i in range(0, len(chunk), INITIAL_CHUNK):
                self._resolve_chunk_recursive(chunk[i:i + INITIAL_CHUNK], out, failed, errs)
            return

        data, status = ESIAuth.esi_post_public_ex("/universe/ids/", chunk)
        if not isinstance(data, dict) and data is not True and status in (401, 403):
            data, status = self.esi_post_ex("/universe/ids/", chunk)

        if data is True:
            return

        if isinstance(data, dict):
            for entry in data.get("characters", []) or []:
                n = entry.get("name")
                cid = entry.get("id")
                if n and cid:
                    out[n] = cid
            return

        # NET-2/AX1: split ONLY on 400/404; record failed chunk on 420/429/5xx/offline.
        if status not in (400, 404):
            self.last_esi_error = "EVE is not answering"
            if failed is not None:
                failed.extend(chunk)
            if errs is not None and not errs:
                errs.append("EVE is not answering")
            return

        # Failure — split chunk in half and retry
        if len(chunk) <= 1:
            print("[esi_auth] /universe/ids/ rejected a single name (dropped)",
                  file=sys.stderr)
            return
        mid = len(chunk) // 2
        self._resolve_chunk_recursive(chunk[:mid], out, failed, errs)
        self._resolve_chunk_recursive(chunk[mid:], out, failed, errs)

    # ── Categorized ID resolution (/universe/ids/) ───────────────────────────

    # Categories returned by POST /universe/ids/ that this tool cares about.
    _ID_CATEGORIES = (
        "alliances",
        "corporations",
        "regions",
        "systems",
        "characters",
    )

    def resolve_ids(self, names: list[str]) -> dict[str, list[dict]]:
        """Resolve a list of EVE names to categorized {id, name} entries.

        Built on the public POST /universe/ids/ endpoint (exact, case-insensitive
        name match) with the same split-on-failure robustness used by
        resolve_names_to_ids — one bad name in a batch does not sink the rest.

        Returns a dict with exactly these keys, each a list of {"id", "name"}:
            {"alliances": [...], "corporations": [...], "regions": [...],
             "systems": [...], "characters": [...]}
        Unknown names simply don't appear. Returns all-empty lists for empty
        input. Resilient to network failure (empty lists, never raises)."""
        out: dict[str, list[dict]] = {cat: [] for cat in self._ID_CATEGORIES}
        self.last_esi_error = ""
        if not names:
            return out

        # Deduplicate (preserve insertion order) and length-filter. The 3-37
        # bound matches resolve_names_to_ids; it is permissive enough for
        # alliance/corp/region/system names too (all >= 3 chars in EVE).
        seen: set[str] = set()
        cleaned: list[str] = []
        for n in names:
            if not isinstance(n, str):
                continue
            if n in seen:
                continue
            seen.add(n)
            if 3 <= len(n) <= 37:
                cleaned.append(n)

        self._resolve_ids_chunk_recursive(cleaned, out)
        return out

    def _resolve_ids_chunk_recursive(
        self, chunk: list[str], out: dict[str, list[dict]]
    ) -> None:
        """Resolve a chunk into categorized buckets, splitting in half on
        failure until each chunk is size 1 (mirrors _resolve_chunk_recursive)."""
        if not chunk:
            return
        INITIAL_CHUNK = 500
        if len(chunk) > INITIAL_CHUNK:
            for i in range(0, len(chunk), INITIAL_CHUNK):
                self._resolve_ids_chunk_recursive(chunk[i:i + INITIAL_CHUNK], out)
            return

        data, status = ESIAuth.esi_post_public_ex("/universe/ids/", chunk)
        if not isinstance(data, dict) and data is not True and status in (401, 403):
            data, status = self.esi_post_ex("/universe/ids/", chunk)

        if data is True:
            return

        if isinstance(data, dict):
            for cat in self._ID_CATEGORIES:
                for entry in data.get(cat, []) or []:
                    cid = entry.get("id")
                    name = entry.get("name")
                    if cid and name:
                        out[cat].append({"id": cid, "name": name})
            return

        # NET-2: split ONLY on 400/404; stop immediately on 420/429/5xx/offline.
        if status not in (400, 404):
            self.last_esi_error = "EVE is not answering"
            return

        # Failure — split chunk in half and retry.
        if len(chunk) <= 1:
            print("[esi_auth] /universe/ids/ rejected a single name (dropped)",
                  file=sys.stderr)
            return
        mid = len(chunk) // 2
        self._resolve_ids_chunk_recursive(chunk[:mid], out)
        self._resolve_ids_chunk_recursive(chunk[mid:], out)

    @staticmethod
    def _first_exact(entries: list[dict], name: str) -> dict | None:
        """Return the first {id, name} whose name matches `name`
        case-insensitively, else None. /universe/ids/ already does an exact
        (case-insensitive) match, but a single query can in principle return
        multiple categories/entries — this pins the intended one."""
        target = name.strip().casefold()
        for entry in entries:
            eid = entry.get("id")
            ename = entry.get("name")
            if eid and isinstance(ename, str) and ename.casefold() == target:
                return {"id": eid, "name": ename}
        # Fall back to the first well-formed entry (ESI matched something).
        for entry in entries:
            eid = entry.get("id")
            ename = entry.get("name")
            if eid and isinstance(ename, str):
                return {"id": eid, "name": ename}
        return None

    def resolve_alliance(self, name: str) -> dict | None:
        """Resolve a single alliance name -> {"id", "name"} (exact,
        case-insensitive; first match) or None if not found."""
        if not name or not name.strip():
            return None
        res = self.resolve_ids([name])
        return self._first_exact(res.get("alliances", []), name)

    def resolve_corporation(self, name: str) -> dict | None:
        """Resolve a single corporation name -> {"id", "name"} (exact,
        case-insensitive; first match) or None if not found."""
        if not name or not name.strip():
            return None
        res = self.resolve_ids([name])
        return self._first_exact(res.get("corporations", []), name)

    def resolve_region(self, name: str) -> dict | None:
        """Resolve a single region name -> {"id", "name"} (exact,
        case-insensitive; first match) or None if not found."""
        if not name or not name.strip():
            return None
        res = self.resolve_ids([name])
        return self._first_exact(res.get("regions", []), name)

    # ── Live type-ahead search (/characters/{id}/search/) ────────────────────

    # Minimum seconds between failed sibling-delegate resolutions. A resolution
    # that finds no authenticated sibling globs the token dir and constructs an
    # ESIAuth per file (each a live SSO refresh), so we throttle retries to keep
    # a keystroke burst from re-running that scan; the cooldown is short enough
    # that a character logged in mid-session is picked up on the next attempt.
    _DELEGATE_FAIL_COOLDOWN = 7.0

    def _any_authenticated_auth(self) -> "ESIAuth | None":
        """Return an authenticated ESIAuth usable for endpoints that require a
        character context (e.g. /search/). Prefers self; otherwise loads any
        other stored per-character token file and caches it on the instance so
        subsequent calls reuse it instead of reconstructing (which would fire a
        live SSO refresh and rotate that sibling's token every keystroke).
        Returns None if none authenticate.

        We reuse self.client_id/secret/callback so no extra credentials are
        needed. Errors loading sibling tokens are swallowed (best-effort)."""
        # Fast path: this instance is authenticated -> always prefer self, and
        # drop any stale sibling delegate so it can't shadow us. No lock needed
        # (is_authenticated/access_token are internally synchronized).
        if self.is_authenticated and self.access_token:
            if self._delegate_auth is not None:
                self._delegate_auth = None
            return self

        # Fast path: reuse a still-authenticated cached delegate without taking
        # the lock (mirrors the access_token double-checked-locking idiom).
        cached = self._delegate_auth
        if cached is not None and cached.is_authenticated and cached.access_token:
            return cached

        # Slow path: (re)resolve under the lock so two concurrent worker-thread
        # callers can't each glob + construct the same sibling (double SSO
        # refresh -> possible invalid_grant race).
        with self._refresh_lock:
            # Re-check self: another thread may have authenticated us.
            if self.is_authenticated and self.access_token:
                self._delegate_auth = None
                return self
            # Re-check the cache: another thread may have resolved it while we
            # waited on the lock.
            cached = self._delegate_auth
            if cached is not None and cached.is_authenticated and cached.access_token:
                return cached
            # Stale (or never set): clear before re-resolving.
            self._delegate_auth = None

            # Throttle repeated failed resolutions so a keystroke burst doesn't
            # re-glob + reconstruct siblings every call. A prior failure within
            # the cooldown short-circuits; the window is short enough that a
            # newly logged-in character is still picked up soon after.
            now = time.monotonic()
            if (self._delegate_last_fail_ts
                    and now - self._delegate_last_fail_ts < self._DELEGATE_FAIL_COOLDOWN):
                return None

            import glob
            pattern = os.path.join(TOKEN_DIR, "esi_tokens_*.json")
            for token_file in glob.glob(pattern):
                try:
                    other = ESIAuth(
                        client_id=self.client_id,
                        client_secret=self.client_secret,
                        callback_url=self.callback_url,
                        token_file=token_file,
                    )
                    if other.is_authenticated and other.access_token:
                        self._delegate_auth = other
                        self._delegate_last_fail_ts = 0.0
                        return other
                except Exception:
                    continue
            # No sibling authenticated: record the failure time for the cooldown.
            self._delegate_last_fail_ts = now
            return None

    def search_entities(
        self, query: str,
        categories: list[str] = ("alliance", "corporation"),
    ) -> list[dict]:
        """Live type-ahead search via the authenticated
        GET /characters/{character_id}/search/ endpoint (non-strict, so it
        matches substrings/prefixes), then resolve the returned IDs to names
        via the public POST /universe/names/.

        Returns up to ~20 results as a list of
            {"id": int, "name": str, "category": str}
        ordered by category (in the requested order) then by ESI's id order.

        Returns [] gracefully when: query is empty, no authenticated character
        is available, the esi-search scope is missing, or any network error
        occurs. Never raises."""
        MAX_RESULTS = 20
        if not query or not query.strip():
            return []
        cats = [c for c in (categories or ()) if c]
        if not cats:
            return []

        auth = self._any_authenticated_auth()
        if auth is None or not auth.character_id:
            return []

        try:
            results = auth.esi_get(
                f"/characters/{auth.character_id}/search/",
                params={
                    "categories": ",".join(cats),
                    "search": query.strip(),
                    "strict": "false",
                },
            )
        except Exception:
            return []
        if not isinstance(results, dict):
            return []

        # Collect (id, category) preserving requested-category order, capped.
        # The /search/ response keys its id arrays by the SAME category names
        # we requested (alliance, corporation, region, ...), so we read each
        # bucket by the requested category key directly.
        id_to_category: dict[int, str] = {}
        ordered_ids: list[int] = []
        for cat in cats:
            ids = results.get(cat) or []
            if not isinstance(ids, list):
                continue
            for cid in ids:
                if not isinstance(cid, int):
                    continue
                if cid not in id_to_category:
                    id_to_category[cid] = cat
                    ordered_ids.append(cid)
                if len(ordered_ids) >= MAX_RESULTS:
                    break
            if len(ordered_ids) >= MAX_RESULTS:
                break

        if not ordered_ids:
            return []

        # Resolve ids -> names via public /universe/names/ (auth fallback).
        names_data = ESIAuth.esi_post_public("/universe/names/", ordered_ids)
        if not isinstance(names_data, list):
            names_data = auth.esi_post("/universe/names/", ordered_ids)
        if not isinstance(names_data, list):
            return []

        name_by_id: dict[int, str] = {}
        for entry in names_data:
            if not isinstance(entry, dict):
                continue
            eid = entry.get("id")
            ename = entry.get("name")
            if isinstance(eid, int) and isinstance(ename, str):
                name_by_id[eid] = ename

        out: list[dict] = []
        for cid in ordered_ids:
            name = name_by_id.get(cid)
            if not name:
                continue
            out.append({
                "id": cid,
                "name": name,
                "category": id_to_category.get(cid, ""),
            })
        return out

    def search_character_ids(self, query: str, limit: int = 500) -> list[int]:
        """Character ids matching ``query`` via the authenticated NON-strict
        GET /characters/{id}/search/?categories=character (substring/prefix
        match; ESI itself caps a search at 500 hits). Uses the same
        ``_any_authenticated_auth()`` delegate as ``search_entities`` and the
        ``esi-search.search_structures.v1`` scope already in SCOPES.

        Returns at most ``limit`` unique ids in ESI's order -- unlike
        ``search_entities`` there is no 20 cap and no name resolution. Returns
        [] for a query under 3 characters (after strip), a non-positive limit,
        no authenticated character, or any failure. Never raises."""
        try:
            q = query.strip() if isinstance(query, str) else ""
            if len(q) < 3 or not isinstance(limit, int) or limit <= 0:
                return []
            auth = self._any_authenticated_auth()
            if auth is None or not auth.character_id:
                return []
            results = auth.esi_get(
                f"/characters/{auth.character_id}/search/",
                params={"categories": "character", "search": q, "strict": "false"},
            )
            if not isinstance(results, dict):
                return []
            ids = results.get("character")
            if not isinstance(ids, list):
                return []
            return _clean_ids(ids)[:limit]
        except Exception as e:
            log.warning("search_character_ids failed: %s", exc_where(e))
            return []

    def search_character_hits(self, query: str) -> list:
        """ESI's RAW answer to the non-strict character search of
        :meth:`search_character_ids` (same endpoint, delegate and scope): the
        ``character`` list exactly as sent -- no dedup, no id cleaning, no
        limit -- so its length is ESI's own hit count (500 = ESI cut the
        list at its cap). For a caller that must tell "no hits" from "no
        answer" (the Intel name rescue). ``[]`` for a query under 3
        characters (after strip) or no hits.

        RAISES ``RuntimeError`` (endpoint and HTTP status only, never the
        query) when no authenticated character is available, ESI does not
        answer OK, or the body is malformed."""
        q = query.strip() if isinstance(query, str) else ""
        if len(q) < 3:
            return []
        auth = self._any_authenticated_auth()
        if auth is None or not auth.character_id:
            raise RuntimeError("character search: no authenticated character")
        body, status, _headers = auth.esi_get_ex(
            f"/characters/{auth.character_id}/search/",
            params={"categories": "character", "search": q, "strict": "false"},
        )
        if not isinstance(body, dict):
            raise RuntimeError(f"character search failed (HTTP {status})")
        hits = body.get("character", [])
        if not isinstance(hits, list):
            raise RuntimeError("character search: malformed answer")
        return list(hits)

    def get_org_tickers(self, corp_ids: list[int],
                        alliance_ids: list[int]) -> dict[int, str]:
        """``{id: ticker}`` for the given corporation and alliance ids (EVE's
        corp and alliance id ranges are disjoint, so one dict holds both).

        Served from the shared on-disk cache
        (``app_dir()/org_tickers_cache.json``). A FRESH entry (under
        ``ORG_TICKERS_TTL_S``, 7 days) is never re-fetched. Uncached and
        EXPIRED ids are fetched from the public GET /alliances/{id}/ and
        /corporations/{id}/ over ONE ``requests.Session`` per call, at most
        ``ORG_TICKERS_FETCH_CAP`` (60) per call: uncached before expired (an
        expired one is served anyway), ALLIANCES first within each (few ids,
        each covering many pilots) -- the rest come on a later call.
        Stale-while-revalidate: an expired entry younger than
        ``ORG_TICKERS_MAX_STALE_S`` (30 days) is still returned when its
        re-fetch fails, is not reached (cap, stopped pass) or is held off.

        A failed fetch is not cached. It is remembered for this session only
        (never on disk, ``_mono()`` clock) and sits out without taking a cap
        slot: an id's OWN failure (404, or an OK body without a ticker)
        ``ORG_TICKERS_RETRY_FAILED_AFTER_S`` (600 s); an outage-flavoured
        failure (no response, or a status >= 400 other than 404)
        ``ORG_TICKERS_RETRY_TRANSIENT_AFTER_S`` (60 s). Once its sit-out
        has passed, a failed id queues BEHIND the never-failed ones, least
        recently failed first (across kinds), so dead ids -- re-stamped each
        time they fail again -- cannot starve live ones at any call cadence
        while fewer than ``ORG_TICKERS_FAILURE_MEMORY_MAX`` (2000) ids are
        failing. The record is forgotten on a success, never for age; at
        most ``ORG_TICKERS_FAILURE_MEMORY_MAX`` records are kept (the least
        recently failed dropped).
        ``ORG_TICKERS_MAX_CONSECUTIVE_FAILURES`` (3) outage-flavoured failures
        in a row (404s between them neither count nor break the run; a
        success does) STOP the pass.

        A 420 / 429 stops the pass (that id is not remembered) and HOLDS the
        fetches for ``Retry-After`` (a 420 without it: the error-limit reset
        + 1 s; default 60 s; bounded 1-120 s): while held, a call serves the
        cache (fresh and stale) and makes no request. A response whose
        ``X-ESI-Error-Limit-Remain`` is at or below
        ``ORG_TICKERS_MIN_ERROR_REMAIN`` (10) ends the pass after it is
        counted and holds the same way a 420 does. What was fetched so far
        is kept.

        The cache is written atomically, entries older than 30 days pruned; a
        corrupt cache reads as empty. The first read retries a brief file
        lock. Safe from worker threads: the read-modify-write, the failure
        memory and the hold are merged under a module lock (fetches run
        outside it). Never raises."""
        out: dict[int, str] = {}
        try:
            wanted = {"corporation": _clean_ids(corp_ids),
                      "alliance": _clean_ids(alliance_ids)}
            if not wanted["corporation"] and not wanted["alliance"]:
                return out
            now = _now()
            mono = _mono()
            with _org_tickers_lock:
                cache = _read_org_tickers_cache(retry=True)[0]
                failed_at = dict(_org_tickers_failed_at)
                held = mono < _org_tickers_hold_until
            missing: list[tuple[str, str, int]] = []
            expired: list[tuple[str, str, int]] = []
            retried: list[tuple[str, str, int]] = []
            for kind, path_fmt in _ORG_KINDS:        # alliances first
                bucket = cache[kind]
                for oid in wanted[kind]:
                    queue = missing
                    hit = bucket.get(oid)
                    if hit is not None:
                        age = now - hit[1]
                        if age < ORG_TICKERS_TTL_S:
                            out[oid] = hit[0]
                            continue
                        if age < ORG_TICKERS_MAX_STALE_S:
                            out[oid] = hit[0]        # stale: a successful re-fetch replaces it
                            queue = expired
                    rec = failed_at.get((kind, oid))
                    if _sitting_out(rec, mono):
                        continue                     # sits out; takes no cap slot
                    (retried if rec is not None else queue).append((kind, path_fmt, oid))
            # least recently failed first, across kinds (a stable sort)
            retried.sort(key=lambda e: _failed_at(failed_at[(e[0], e[2])]) or 0.0)
            todo = (missing + expired + retried)[:ORG_TICKERS_FETCH_CAP]
            if held or not todo:
                return out
            fetched, failures, hold_s = self._fetch_org_tickers(todo, out)
            cleared = [(kind, oid) for kind, oid, _ in fetched if (kind, oid) in failed_at]
            if failures or hold_s is not None or cleared:
                self._remember_org_ticker_failures(failures, _mono(), hold_s, cleared)
            if fetched:
                self._store_org_tickers(fetched, _now())
        except Exception as e:
            log.warning("get_org_tickers failed: %s", exc_where(e))
        return out

    @staticmethod
    def _fetch_org_tickers(todo: list[tuple[str, str, int]], out: dict[int, str]
                           ) -> tuple[list[tuple[str, int, str]],
                                      list[tuple[str, int, float]], float | None]:
        """One fetch pass over ``todo`` on one session (see ``get_org_tickers``
        for the breaker, the sit-outs and the hold). Fills ``out``; returns
        ``(fetched, failures, hold_s)``: ``fetched`` = ``[(kind, id, ticker)]``,
        ``failures`` = ``[(kind, id, sit_out_s)]`` to remember (a 420/429 id
        excluded), ``hold_s`` the 420/429 / error-floor hold or None. Never
        raises; the session is always closed."""
        fetched: list[tuple[str, int, str]] = []
        failures: list[tuple[str, int, float]] = []
        streak = 0                           # outage-flavoured failures since a success
        hold_s = None
        session = None
        try:
            session = _new_session()
            for kind, path_fmt, oid in todo:
                try:
                    body, status, headers = ESIAuth.esi_get_public_ex(
                        path_fmt.format(oid), session=session)
                except Exception as e:
                    log.warning("org ticker fetch failed: %s", exc_where(e))
                    body, status, headers = None, None, {}
                if status in _ORG_TICKERS_STOP_STATUSES:
                    hold_s = _org_tickers_hold_seconds(status, headers)
                    log.warning("org ticker pass stopped: ESI status %s, holding %.0f s",
                                status, hold_s)
                    break
                ticker = body.get("ticker") if isinstance(body, dict) else None
                if isinstance(ticker, str) and ticker:
                    out[oid] = ticker
                    fetched.append((kind, oid, ticker))
                    streak = 0
                elif isinstance(status, int) and (status < 400 or status == 404):
                    failures.append((kind, oid, ORG_TICKERS_RETRY_FAILED_AFTER_S))
                else:
                    failures.append((kind, oid, ORG_TICKERS_RETRY_TRANSIENT_AFTER_S))
                    streak += 1
                if _error_limit_low(headers):        # before the breaker: it always holds
                    hold_s = _org_tickers_hold_seconds(420, headers)
                    log.warning("org ticker pass stopped: ESI error budget low, "
                                "holding %.0f s", hold_s)
                    break
                if streak >= ORG_TICKERS_MAX_CONSECUTIVE_FAILURES:
                    log.warning("org ticker pass stopped after %d consecutive "
                                "failures", streak)
                    break
        except Exception as e:
            log.warning("org ticker pass failed: %s", exc_where(e))
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception as e:
                    log.warning("org ticker session close failed: %s", exc_where(e))
        return fetched, failures, hold_s

    @staticmethod
    def _remember_org_ticker_failures(failures: list[tuple[str, int, float]], now: float,
                                      hold_s: float | None = None,
                                      cleared: list[tuple[str, int]] = ()) -> None:
        """Update the in-session failure memory at ``now`` (``_mono()``):
        forget ``cleared`` (``(kind, id)`` fetched successfully) and malformed
        records (never one for its age: a still-failing id must keep its
        place behind the never-failed ones), record ``failures`` (``(kind,
        id, sit_out_s)``), then keep at most ``ORG_TICKERS_FAILURE_MEMORY_MAX``
        records (least recently failed dropped). Extend the 420/429 hold to
        ``now + hold_s`` (a hold is never shortened). All under the
        lock; never written to disk. Never raises."""
        global _org_tickers_hold_until
        try:
            with _org_tickers_lock:
                mem = _org_tickers_failed_at
                for key in cleared:
                    mem.pop(key, None)
                for key in [k for k, rec in mem.items() if _failed_at(rec) is None]:
                    del mem[key]
                for kind, oid, sit_out in failures:
                    mem[(kind, oid)] = (now, sit_out)
                excess = len(mem) - ORG_TICKERS_FAILURE_MEMORY_MAX
                if excess > 0:
                    for key in sorted(mem, key=lambda k: _failed_at(mem[k]))[:excess]:
                        del mem[key]
                if hold_s is not None:
                    _org_tickers_hold_until = max(_org_tickers_hold_until, now + hold_s)
        except Exception as e:
            log.warning("org ticker failure memory update failed: %s", exc_where(e))

    @staticmethod
    def _store_org_tickers(fetched: list[tuple[str, int, str]], now: float) -> None:
        """Merge ``fetched`` into the on-disk cache (re-read under the lock so
        a concurrent caller's entries survive), prune entries older than
        ``ORG_TICKERS_MAX_STALE_S`` (expired-but-younger ones stay: they are
        served stale), write atomically. If the re-read failed for any reason
        other than a missing file or a corrupt file (e.g. a transient AV /
        OneDrive lock), the write is SKIPPED -- overwriting would drop the
        entries on disk. A write failure is logged, never raised."""
        try:
            with _org_tickers_lock:
                cache, overwritable = _read_org_tickers_cache()
                if not overwritable:
                    log.warning("org ticker cache write skipped: re-read failed")
                    return
                for kind, oid, ticker in fetched:
                    cache[kind][oid] = (ticker, now)
                data = {
                    kind: {str(oid): [t, ts] for oid, (t, ts) in cache[kind].items()
                           if now - ts < ORG_TICKERS_MAX_STALE_S}
                    for kind, _ in _ORG_KINDS
                }
                atomic_write_json(_org_tickers_cache_path(), data, indent=None, fsync=False)
        except Exception as e:
            log.warning("org ticker cache write failed: %s", exc_where(e))

    def search_structures(self, term: str) -> list[dict]:
        """Live structure search via the authenticated
        GET /characters/{id}/search/?categories=structure endpoint (non-strict,
        so it matches substrings/prefixes), resolving each hit's name +
        solar_system_id via the authenticated GET /universe/structures/{sid}/.

        Returns up to ~20 results as a list of
            {"id": int, "name": str, "solar_system_id": int|None,
             "type_id": int|None}
        in ESI's id order. Uses the ``esi-search.search_structures`` scope — the
        SAME scope Ansiblex discovery already relies on, so no new grant is
        needed.

        NOTE: /search/ and /universe/structures/ only see structures the
        character has docking access to; inaccessible citadels simply don't
        appear (and their name GET 403s, which is skipped). Returns [] gracefully
        when: term is empty, no authenticated character is available, the search
        scope is missing, or any network error occurs. Never raises."""
        MAX_RESULTS = 20
        if not term or not term.strip():
            return []

        auth = self._any_authenticated_auth()
        if auth is None or not auth.character_id:
            return []

        try:
            results = auth.esi_get(
                f"/characters/{auth.character_id}/search/",
                params={
                    "categories": "structure",
                    "search": term.strip(),
                    "strict": "false",
                },
            )
        except Exception:
            return []
        if not isinstance(results, dict):
            return []

        ids = results.get("structure")
        if not isinstance(ids, list):
            return []

        out: list[dict] = []
        for sid in ids[:MAX_RESULTS]:
            if not isinstance(sid, int):
                continue
            try:
                info = auth.esi_get(f"/universe/structures/{sid}/")
            except Exception:
                info = None
            if not isinstance(info, dict):
                continue
            name = info.get("name")
            if not isinstance(name, str) or not name:
                continue
            out.append({
                "id": sid,
                "name": name,
                "solar_system_id": info.get("solar_system_id"),
                "type_id": info.get("type_id"),
            })
        return out

    def get_affiliations_ex(self, char_ids: list[int]) -> tuple[list[dict], list[int], str]:
        """AX1/NET-2: status-aware affiliations -> ``(rows, failed_ids, error)``."""
        out: list[dict] = []
        failed: list[int] = []
        errs: list[str] = []
        if not char_ids:
            return out, failed, ""
        seen: set[int] = set()
        cleaned: list[int] = []
        for cid in char_ids:
            if cid not in seen:
                seen.add(cid)
                cleaned.append(cid)
        self._affiliations_chunk_recursive(cleaned, out, failed, errs)
        return out, failed, (errs[0] if errs else "")

    def get_affiliations(self, char_ids: list[int]) -> list[dict]:
        """Resolve characters to corp/alliance affiliations. Public endpoint with
        auth fallback; chunks of 1000 with split-on-400/404 recovery."""
        out, _failed, err = self.get_affiliations_ex(char_ids)
        self.last_esi_error = err
        return out

    def _affiliations_chunk_recursive(
        self,
        chunk: list[int],
        out: list[dict],
        failed: list[int] | None = None,
        errs: list[str] | None = None,
    ) -> None:
        if not chunk:
            return
        if len(chunk) > 1000:
            for i in range(0, len(chunk), 1000):
                self._affiliations_chunk_recursive(chunk[i:i + 1000], out, failed, errs)
            return

        data, status = ESIAuth.esi_post_public_ex("/characters/affiliation/", chunk)
        if not isinstance(data, list) and data is not True and status in (401, 403):
            data, status = self.esi_post_ex("/characters/affiliation/", chunk)

        if data is True:
            return

        if isinstance(data, list):
            out.extend(data)
            return

        # NET-2/AX1: split ONLY on 400/404; record failed chunk on 420/429/5xx/offline.
        if status not in (400, 404):
            self.last_esi_error = "EVE is not answering"
            if failed is not None:
                failed.extend(chunk)
            if errs is not None and not errs:
                errs.append("EVE is not answering")
            return

        if len(chunk) <= 1:
            print(f"[esi_auth] /characters/affiliation/ rejected id: {chunk[0] if chunk else '<empty>'}",
                  file=sys.stderr)
            return
        mid = len(chunk) // 2
        self._affiliations_chunk_recursive(chunk[:mid], out, failed, errs)
        self._affiliations_chunk_recursive(chunk[mid:], out, failed, errs)

    def get_personal_contacts(self) -> list[dict]:
        """Get the authenticated character's personal contacts."""
        if not self._character_id:
            return []
        data = self.esi_get(f"/characters/{self._character_id}/contacts/")
        return data if isinstance(data, list) else []

    def get_corp_contacts(self, corp_id: int | None = None) -> list[dict]:
        """Get the authenticated character's corporation contacts.

        When ``corp_id`` is supplied, the internal ``/characters/{id}/`` lookup
        used to rediscover the corp id is skipped -- callers that already know
        the id (e.g. StandingsCache.refresh) can pass it to avoid a redundant
        GET. When ``corp_id`` is None the behaviour is unchanged: the corp id is
        self-resolved from the character sheet.
        """
        if not self._character_id:
            return []
        if corp_id is None:
            info = self.esi_get(f"/characters/{self._character_id}/")
            if not isinstance(info, dict):
                return []
            corp_id = info.get("corporation_id")
        if not corp_id:
            return []
        data = self.esi_get(f"/corporations/{corp_id}/contacts/")
        return data if isinstance(data, list) else []

    def get_alliance_contacts(self, alliance_id: int | None = None) -> list[dict]:
        """Get the authenticated character's alliance contacts.

        When ``alliance_id`` is supplied, the internal ``/characters/{id}/``
        lookup used to rediscover the alliance id is skipped -- callers that
        already know the id (e.g. StandingsCache.refresh) can pass it to avoid a
        redundant GET. When ``alliance_id`` is None the behaviour is unchanged:
        the alliance id is self-resolved from the character sheet, and a
        character with no alliance yields an empty list.
        """
        if not self._character_id:
            return []
        if alliance_id is None:
            info = self.esi_get(f"/characters/{self._character_id}/")
            if not isinstance(info, dict):
                return []
            alliance_id = info.get("alliance_id")
        if not alliance_id:
            return []
        data = self.esi_get(f"/alliances/{alliance_id}/contacts/")
        return data if isinstance(data, list) else []

    # Status-aware twins of the three contact getters above, for the one caller
    # that must tell "the list is empty" from "ESI did not answer"
    # (StandingsCache.refresh). Each returns (rows, 200) for a list body and
    # (None, status) otherwise; a malformed 200 body, a missing character and
    # the no-token / request-raised path all report status 0 ("could not ask").
    # The ids are required: the caller already knows them.

    def _contacts_ex(self, path: str) -> tuple:
        if not self._character_id:
            return None, 0
        data, status, _hdrs = self.esi_get_ex(path)
        if status == 200:
            return (data, 200) if isinstance(data, list) else (None, 0)
        return None, status

    def get_personal_contacts_ex(self) -> tuple:
        """Like get_personal_contacts, but returns (rows_or_None, status)."""
        return self._contacts_ex(f"/characters/{self._character_id}/contacts/")

    def get_corp_contacts_ex(self, corp_id: int) -> tuple:
        """Like get_corp_contacts(corp_id), but returns (rows_or_None, status)."""
        return self._contacts_ex(f"/corporations/{corp_id}/contacts/")

    def get_alliance_contacts_ex(self, alliance_id: int) -> tuple:
        """Like get_alliance_contacts(alliance_id), but returns
        (rows_or_None, status)."""
        return self._contacts_ex(f"/alliances/{alliance_id}/contacts/")

    def is_fleet_boss(self) -> bool:
        """True iff the authed character is the fleet boss (can read members)."""
        return self.is_boss(self.get_fleet_info(), self._character_id)

    # ── Ansiblex Discovery ───────────────────────────────────────────────────

    def _get_character_corp_id(self) -> int | None:
        """Get the character's corporation ID."""
        if not self._character_id:
            return None
        info = self.esi_get(f"/characters/{self._character_id}/")
        if info:
            return info.get("corporation_id")
        return None

    def _parse_gate_name(self, name: str) -> list[str] | None:
        """
        Parse a gate name into [sys_a, sys_b].
        Common formats:
          "SystemA » SystemB"
          "SystemA » SystemB - Some Description"
        """
        if "»" not in name:
            return None
        parts = name.split("»")
        if len(parts) != 2:
            return None
        sys_a = parts[0].strip()
        sys_b = parts[1].strip()
        # The second part often has " - Description" suffix, strip it
        # System names are the first token before " - "
        if " - " in sys_b:
            sys_b = sys_b.split(" - ")[0].strip()
        if sys_a and sys_b:
            return [sys_a, sys_b]
        return None

    def discover_ansiblex_gates(self) -> list[list[str]]:
        """
        Discover Ansiblex jump gates accessible to the character.
        Returns list of [system_a, system_b] pairs parsed from gate names.

        Tries multiple approaches:
        1. ESI structure search with "»" character
        2. Corporation structures endpoint (if scope available)
        """
        if not self._character_id:
            print("[ESI Auth] No character ID — cannot discover gates")
            return []

        print("[ESI Auth] Discovering Ansiblex gates...")
        structure_ids = set()

        # Approach 1: Character search for structures containing "»"
        # ESI search requires minimum 3 characters, so we use " » " with spaces
        # (the bare "»" is a guaranteed 400 — one char, below the 3-char floor —
        # and every 4xx eats the shared error budget).
        for search_term in [" » "]:
            results = self.esi_get(
                f"/characters/{self._character_id}/search/",
                params={
                    "categories": "structure",
                    "search": search_term,
                    "strict": "false",
                },
            )
            if results and "structure" in results:
                found = results["structure"]
                print(f"[ESI Auth] Search '{search_term}' found {len(found)} structures")
                structure_ids.update(found)
                break
            else:
                print(f"[ESI Auth] Search '{search_term}' returned no results")

        # Approach 2: Corporation structures endpoint
        if not structure_ids:
            corp_id = self._get_character_corp_id()
            if corp_id:
                print(f"[ESI Auth] Trying corporation {corp_id} structures...")
                # X-Pages-driven pagination (mirrors get_assets): a page-size
                # heuristic like `len(page) < 250` ends discovery early
                # whenever a full page happens to come back under 250 items
                # while more pages remain. Bypasses esi_get/esi_get_ex (whose
                # header dict loses the original casing) for the same reason
                # get_assets does — resp.headers on the raw Session response
                # is case-insensitive.
                page = 1
                while True:
                    token = self.access_token
                    if not token:
                        break
                    try:
                        rate_limit('esi')
                        resp = self._session.get(
                            f"{ESI_BASE}/corporations/{corp_id}/structures/",
                            headers={"Authorization": f"Bearer {token}"},
                            params={"page": page},
                            timeout=10,
                        )
                        if resp.status_code == 403:
                            # No access (scope not granted / wrong corp)
                            break
                        if not resp.ok:
                            break
                        corp_structs = resp.json()
                        if not corp_structs:
                            break
                        for s in corp_structs:
                            # Ansiblex Jump Gate type_id = 35841
                            if s.get("type_id") == 35841:
                                structure_ids.add(s["structure_id"])
                        total_pages = int(resp.headers.get("x-pages", 1))
                        if page >= total_pages:
                            break
                        page += 1
                    except Exception as e:
                        print(f"[ESI Auth] Corp structures page {page} error: {e}")
                        break
                if structure_ids:
                    print(f"[ESI Auth] Found {len(structure_ids)} Ansiblex gates from corp structures")

        if not structure_ids:
            print("[ESI Auth] No Ansiblex structures found via any method")
            return []

        print(f"[ESI Auth] Resolving {len(structure_ids)} structure names...")

        # Resolve structure names and parse gate pairs
        gates = []
        seen = set()  # Avoid duplicate pairs
        for sid in structure_ids:
            info = self.esi_get(f"/universe/structures/{sid}/")
            if not info:
                print(f"[ESI Auth] Could not resolve structure {sid} (no access?)")
                continue

            name = info.get("name", "")
            type_id = info.get("type_id", 0)

            # Only process Ansiblex gates (type_id 35841) or names with »
            if type_id != 35841 and "»" not in name:
                continue

            pair = self._parse_gate_name(name)
            if pair:
                # Deduplicate (A->B is same as B->A)
                key = tuple(sorted(pair))
                if key not in seen:
                    seen.add(key)
                    gates.append(pair)
                    print(f"[ESI Auth] Gate: {pair[0]} <-> {pair[1]}")

        print(f"[ESI Auth] Discovered {len(gates)} unique Ansiblex gate(s)")
        return gates


# ── Multi-character helpers ──────────────────────────────────────────────────

def _migrate_legacy_tokens():
    """Migrate old single esi_tokens.json to per-character format."""
    legacy = os.path.join(TOKEN_DIR, "esi_tokens.json")
    if not os.path.exists(legacy):
        return
    try:
        raw = app_io.read_bytes_retrying(
            legacy,
            attempts=app_io.SETTINGS_READ_ATTEMPTS,
            delay=app_io.SETTINGS_READ_DELAY_S,
        )
        data = json.loads(app_io.decode_bom_text(raw))
        if not isinstance(data, dict):
            return
        char_id = data.get("character_id")
        if char_id:
            new_path = os.path.join(TOKEN_DIR, f"esi_tokens_{char_id}.json")
            if not os.path.exists(new_path):
                atomic_write_json(new_path, data, indent=2)
                print(f"[ESI Auth] Migrated legacy tokens to {new_path}")
            os.remove(legacy)
            print("[ESI Auth] Removed legacy esi_tokens.json")
    except Exception as e:
        print(f"[ESI Auth] Legacy migration error: {e}")


def load_all_tokens(client_id: str, client_secret: str = "",
                    callback_url: str = "http://localhost:8834/callback") -> list[ESIAuth]:
    """Load all per-character ESI token files and return authenticated ESIAuth instances.

    client_secret is optional: pass an empty string (the distribution default)
    to use the PKCE public-client flow, or a real secret to use the legacy
    confidential flow. The mode is auto-detected per ESIAuth instance."""
    _migrate_legacy_tokens()
    accounts = []
    import glob
    pattern = os.path.join(TOKEN_DIR, "esi_tokens_*.json")
    for token_file in glob.glob(pattern):
        try:
            auth = ESIAuth(
                client_id=client_id,
                client_secret=client_secret,
                callback_url=callback_url,
                token_file=token_file,
                defer_refresh=True,
            )
            if auth.is_authenticated:
                accounts.append(auth)
                print(f"[ESI Auth] Loaded: {auth.character_name} (ID: {auth.character_id})")
            else:
                print(f"[ESI Auth] Token expired for {token_file}")
        except Exception as e:
            print(f"[ESI Auth] Error loading {token_file}: {e}")
    return accounts
