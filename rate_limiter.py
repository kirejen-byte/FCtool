"""
API Rate Limiter
Centralized rate limiting for all external API calls.
Ensures compliance with ESI, zKillboard, and EVE Scout rate limits.
"""

import time
import threading
from collections import defaultdict


class RateLimitedError(Exception):
    """Raised on the UI/main thread instead of sleeping through a 420/429 backoff."""

    def __init__(self, remaining_s: float, endpoint: str = "esi"):
        self.remaining_s = float(remaining_s)
        self.endpoint = endpoint
        super().__init__(f"Rate limit active for {endpoint} ({self.remaining_s:.1f}s remaining)")


def _is_tk_main_thread() -> bool:
    if threading.current_thread() is not threading.main_thread():
        return False
    try:
        import sys
        tk_mod = sys.modules.get("tkinter")
        return bool(tk_mod is not None and getattr(tk_mod, "_default_root", None) is not None)
    except Exception:
        return False


class RateLimiter:
    """
    Token-bucket rate limiter with shared 420 (global) and 429 (per-group) backoff.
    Sleeps outside the lock so multiple endpoints can proceed concurrently.
    Never sleeps through a backoff on the Tk main thread (raises RateLimitedError).
    """

    # Conservative limits (well under actual limits to be safe)
    LIMITS = {
        "esi": {"calls_per_second": 15, "burst": 30},       # ESI allows ~20/s, we use 15
        "zkill_api": {"calls_per_second": 1, "burst": 2},   # zKill REST is strict
        "evescout": {"calls_per_second": 1, "burst": 3},    # EVE Scout: be polite
    }

    def __init__(self):
        self._lock = threading.Lock()
        self._call_times: dict[str, list[float]] = defaultdict(list)
        self._global_wait_until: float = 0.0
        self._group_wait_until: dict[str, float] = {}

    def record_backoff(
        self,
        endpoint: str = "esi",
        *,
        status: int = 420,
        retry_after: float | str | None = None,
        route_group: str = "",
    ) -> float:
        """NET-8: record a shared HTTP 420 (global) or 429 (per route group) wait-until time."""
        default_s = 60.0 if int(status) == 420 else 5.0
        try:
            wait_s = float(retry_after) if retry_after is not None else default_s
        except (TypeError, ValueError):
            wait_s = default_s
        wait_s = max(1.0, min(300.0, wait_s))
        until = time.monotonic() + wait_s
        with self._lock:
            if int(status) == 420:
                if until > self._global_wait_until:
                    self._global_wait_until = until
                return self._global_wait_until
            gkey = str(route_group or endpoint or "esi")
            prev = self._group_wait_until.get(gkey, 0.0)
            if until > prev:
                self._group_wait_until[gkey] = until
            return self._group_wait_until[gkey]

    def backoff_remaining(self, endpoint: str = "esi", route_group: str = "") -> float:
        """Return seconds left in active 420/429 backoff (0.0 if clear)."""
        now = time.monotonic()
        with self._lock:
            wait_until = self._global_wait_until
            gkey = str(route_group or endpoint or "esi")
            grp_until = self._group_wait_until.get(gkey, 0.0)
            ep_until = self._group_wait_until.get(endpoint, 0.0)
            target = max(wait_until, grp_until, ep_until)
        return max(0.0, target - now)

    def reset_backoff(self) -> None:
        with self._lock:
            self._global_wait_until = 0.0
            self._group_wait_until.clear()

    def wait(self, endpoint: str = "esi", route_group: str = "", *, allow_sleep: bool | None = None):
        """Block until it's safe to make a call to the given endpoint.

        Never sleeps through a 420/429 backoff on the Tk main thread — raises
        ``RateLimitedError`` instead.
        """
        limits = self.LIMITS.get(endpoint, {"calls_per_second": 5, "burst": 10})
        max_per_sec = limits["calls_per_second"]
        window = 1.0

        while True:
            rem = self.backoff_remaining(endpoint, route_group)
            if rem > 0.0:
                can_sleep = (not _is_tk_main_thread()) if allow_sleep is None else bool(allow_sleep)
                if not can_sleep:
                    raise RateLimitedError(rem, endpoint=endpoint)
                time.sleep(min(rem, 300.0))
                continue

            with self._lock:
                now = time.monotonic()
                # Prune old entries
                self._call_times[endpoint] = [
                    t for t in self._call_times[endpoint] if now - t < window
                ]

                if len(self._call_times[endpoint]) < max_per_sec:
                    # Slot available — claim it and return
                    self._call_times[endpoint].append(now)
                    return

                # Calculate wait time, but sleep OUTSIDE the lock
                oldest = self._call_times[endpoint][0]
                wait_time = window - (now - oldest) + 0.01

            # Sleep outside the lock so other threads/endpoints aren't blocked
            time.sleep(max(0.01, wait_time))


# Global singleton
_limiter = RateLimiter()


def rate_limit(endpoint: str = "esi", route_group: str = "", *, allow_sleep: bool | None = None):
    """Call before any API request to enforce rate limits and shared 420/429 backoff."""
    _limiter.wait(endpoint, route_group=route_group, allow_sleep=allow_sleep)


def record_backoff(
    endpoint: str = "esi",
    *,
    status: int = 420,
    retry_after: float | str | None = None,
    route_group: str = "",
) -> float:
    return _limiter.record_backoff(endpoint, status=status, retry_after=retry_after, route_group=route_group)


def backoff_remaining(endpoint: str = "esi", route_group: str = "") -> float:
    return _limiter.backoff_remaining(endpoint, route_group=route_group)


def reset_backoff() -> None:
    _limiter.reset_backoff()


def note_esi_response(resp, route_group: str = "") -> None:
    """AX3/NET-8: record HTTP 420 (global) or 429 (per route group) from any ESI response."""
    status = getattr(resp, "status_code", None)
    if status not in (420, 429):
        return
    hdrs = getattr(resp, "headers", None) or {}
    if status == 420:
        raw_wait = hdrs.get("X-ESI-Error-Limit-Reset") or hdrs.get("x-esi-error-limit-reset")
        record_backoff("esi", status=420, retry_after=raw_wait)
    else:
        raw_wait = hdrs.get("Retry-After") or hdrs.get("retry-after")
        record_backoff("esi", status=429, retry_after=raw_wait, route_group=route_group)
