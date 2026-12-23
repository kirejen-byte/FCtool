"""Pure MOTD auto-link state machine for FCToolPilot.

Watches ``chat_monitor.MotdEvent`` payloads for a discreet member code
(e.g. ``MC7K4Q9P``) at the end of a Fleet channel MOTD, while giving an
explicitly entered manual code precedence. Zero Tk, zero I/O, zero network.
"""
from __future__ import annotations

import time
from typing import Any

import hub_protocol as hp


class MotdAutoLinker:
    """Tracks auto-detected and manually entered Hub member codes."""

    def __init__(
        self,
        prefix: str = hp.DEFAULT_MOTD_PREFIX,
        auto_enabled: bool = True,
    ) -> None:
        self.prefix = (prefix or hp.DEFAULT_MOTD_PREFIX).strip().upper() or hp.DEFAULT_MOTD_PREFIX
        self.auto_enabled = bool(auto_enabled)
        self.auto_code: str = ""
        self.manual_code: str = ""
        self._suppressed_auto_code: str = ""
        self.last_channel: str = ""
        self.last_motd_at: float = 0.0

    @property
    def effective_code(self) -> str:
        if self.manual_code:
            return self.manual_code
        if self.auto_enabled and self.auto_code:
            return self.auto_code
        return ""

    @property
    def source(self) -> str:
        if self.manual_code:
            return "manual"
        if self.auto_enabled and self.auto_code:
            return "motd"
        return "none"

    def set_prefix(self, prefix: str) -> None:
        clean = (prefix or hp.DEFAULT_MOTD_PREFIX).strip().upper()
        if clean and clean.isalnum():
            self.prefix = clean

    def set_auto_enabled(self, enabled: bool) -> tuple[str, str]:
        before = self.effective_code
        self.auto_enabled = bool(enabled)
        after = self.effective_code
        return self._transition(before, after), after

    def set_manual_code(self, raw: str) -> tuple[str, str]:
        before = self.effective_code
        norm = hp.normalize_member_code(raw)
        self.manual_code = norm
        if norm:
            self._suppressed_auto_code = ""
        after = self.effective_code
        return self._transition(before, after), after

    def unlink_current(self) -> tuple[str, str]:
        """Unlink both manual and current auto-detected code.

        Suppresses the current auto-detected code so subsequent re-reads of
        the same MOTD do not immediately re-link until a different code
        appears, 'Fleet is over' is seen, or the user manually links.
        """
        before = self.effective_code
        if self.auto_code:
            self._suppressed_auto_code = self.auto_code
        self.manual_code = ""
        self.auto_code = ""
        after = self.effective_code
        return self._transition(before, after), after

    def clear_auto(self) -> tuple[str, str]:
        before = self.effective_code
        self.auto_code = ""
        after = self.effective_code
        return self._transition(before, after), after

    def observe_motd(self, event: Any) -> tuple[str, str]:
        """Inspect a ``MotdEvent`` (or plain text str) and return ``(action, code)``.

        ``action`` is one of ``"linked" | "changed" | "unlinked" | "unchanged"``.
        """
        if isinstance(event, str):
            text = event
            channel = ""
        else:
            text = str(getattr(event, "text", "") or "")
            channel = str(getattr(event, "channel", "") or "")
        before = self.effective_code
        self.last_channel = channel
        self.last_motd_at = time.time()

        found = hp.extract_member_code(text, prefix=self.prefix)
        if found:
            if found == self._suppressed_auto_code:
                self.auto_code = ""
            else:
                self._suppressed_auto_code = ""
                self.auto_code = found
        elif "fleet is over" in text.casefold():
            self.auto_code = ""
            self._suppressed_auto_code = ""
        else:
            # A fresh MOTD with no code supersedes the prior auto-linked room.
            self.auto_code = ""

        after = self.effective_code
        return self._transition(before, after), after

    @staticmethod
    def _transition(before: str, after: str) -> str:
        if before == after:
            return "unchanged"
        if not before and after:
            return "linked"
        if before and not after:
            return "unlinked"
        return "changed"
