"""Toast notification plumbing for Hub telemetry (ZERO pre-built rules).

Per owner directive, this module provides ONLY the rule registry, per-rule
cooldown, global burst limiter, master on/off switch (default False), and
optional ``show_toast`` sink. NO toast triggers are registered by default.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class ToastRule:
    """One caller-registered Hub toast rule."""
    rule_id: str
    evaluator: Callable[[dict, dict | None], tuple[str, str, str] | None]
    cooldown_s: float = 15.0


class HubToastEngine:
    """Rate-limited toast dispatcher with an empty default rule registry."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        burst_limit: int = 3,
        burst_window_s: float = 10.0,
        show_toast: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.burst_limit = max(1, int(burst_limit))
        self.burst_window_s = max(1.0, float(burst_window_s))
        self._show_toast = show_toast
        # Explicitly EMPTY by design: zero pre-built triggers.
        self._rules: dict[str, ToastRule] = {}
        self._last_fired: dict[str, float] = {}
        self._burst_times: deque[float] = deque()

    def set_enabled(self, flag: bool) -> None:
        self.enabled = bool(flag)

    def set_sink(self, show_toast: Callable[[str, str, str], None] | None) -> None:
        self._show_toast = show_toast

    def register_rule(self, rule: ToastRule) -> None:
        if not rule.rule_id or not callable(rule.evaluator):
            raise ValueError("ToastRule requires rule_id and callable evaluator")
        self._rules[rule.rule_id] = rule

    def unregister_rule(self, rule_id: str) -> None:
        self._rules.pop(rule_id, None)
        self._last_fired.pop(rule_id, None)

    def clear_rules(self) -> None:
        self._rules.clear()
        self._last_fired.clear()

    def list_rules(self) -> list[str]:
        return list(self._rules)

    def evaluate(
        self,
        snapshot: dict | None,
        event: dict | None = None,
        *,
        now: float | None = None,
    ) -> list[tuple[str, str, str]]:
        """Evaluate registered rules against a snapshot and/or event.

        Returns the list of ``(title, body, accent)`` tuples that actually
        passed cooldown and burst caps (and were handed to ``show_toast``).
        """
        if not self.enabled or not self._rules:
            return []
        ts = time.monotonic() if now is None else float(now)
        cutoff = ts - self.burst_window_s
        while self._burst_times and self._burst_times[0] < cutoff:
            self._burst_times.popleft()

        fired: list[tuple[str, str, str]] = []
        snap = snapshot if isinstance(snapshot, dict) else {}
        for rule_id, rule in list(self._rules.items()):
            if len(self._burst_times) >= self.burst_limit:
                break
            last = self._last_fired.get(rule_id)
            if last is not None and (ts - last) < max(0.0, float(rule.cooldown_s)):
                continue
            try:
                res = rule.evaluator(snap, event)
            except Exception:
                continue
            if not res or len(res) != 3:
                continue
            title, body, accent = str(res[0]), str(res[1]), str(res[2])
            self._last_fired[rule_id] = ts
            self._burst_times.append(ts)
            fired.append((title, body, accent))
            if callable(self._show_toast):
                try:
                    self._show_toast(title, body, accent)
                except Exception:
                    pass
        return fired
