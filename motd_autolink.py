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
        tracked_character: str = "",
    ) -> None:
        clean = (prefix or hp.DEFAULT_MOTD_PREFIX).strip().upper()
        self.prefix = (
            clean
            if (clean and clean.isascii() and clean.isalnum())
            else hp.DEFAULT_MOTD_PREFIX
        )
        self.auto_enabled = bool(auto_enabled)
        self.tracked_character: str = str(tracked_character or "").strip()
        self.auto_code: str = ""
        self.manual_code: str = ""
        self._suppressed_auto_code: str = ""
        self.last_channel: str = ""
        self.last_channel_id: str = ""
        self._manual_channel_id: str = ""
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
        self.prefix = (
            clean
            if (clean and clean.isascii() and clean.isalnum())
            else hp.DEFAULT_MOTD_PREFIX
        )

    def set_auto_enabled(self, enabled: bool) -> tuple[str, str]:
        before = self.effective_code
        self.auto_enabled = bool(enabled)
        after = self.effective_code
        return self._transition(before, after), after

    def set_manual_code(self, raw: str, *, channel_id: str | None = None) -> tuple[str, str]:
        before = self.effective_code
        norm = hp.normalize_member_code(raw)
        self.manual_code = norm
        if norm:
            self._suppressed_auto_code = ""
            self._manual_channel_id = (
                str(channel_id).strip() if channel_id is not None else self.last_channel_id
            )
        else:
            self._manual_channel_id = ""
        after = self.effective_code
        return self._transition(before, after), after

    def drop_manual_code(self, bad_code: str = "") -> tuple[str, str]:
        """Clear a rejected manual code without suppressing auto-linked MOTD code."""
        before = self.effective_code
        bad = hp.normalize_member_code(bad_code)
        if self.manual_code and (not bad or self.manual_code == bad):
            self.manual_code = ""
            self._manual_channel_id = ""
        after = self.effective_code
        return self._transition(before, after), after

    def unlink_current(self) -> tuple[str, str]:
        """Unlink the currently linked code.

        Suppresses ONLY the effective code when linked from MOTD so re-reads
        of that same MOTD do not immediately re-link. When unlinking a manual
        code, any different MOTD code is never suppressed so it can auto-link
        cleanly on the next read.
        """
        before = self.effective_code
        src = self.source
        if src == "motd" and before:
            self._suppressed_auto_code = before
        elif src == "manual":
            self._suppressed_auto_code = ""
        self.manual_code = ""
        self._manual_channel_id = ""
        self.auto_code = ""
        after = self.effective_code
        return self._transition(before, after), after

    def reset(self) -> None:
        """Clear all linked/suppressed codes without suppressing any code."""
        self.auto_code = ""
        self.manual_code = ""
        self._manual_channel_id = ""
        self._suppressed_auto_code = ""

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
            channel_id = ""
        else:
            if self.tracked_character:
                listener = str(getattr(event, "listener", "") or "").strip()
                if listener and listener.casefold() != self.tracked_character.casefold():
                    return "unchanged", self.effective_code
            text = str(getattr(event, "text", "") or "")
            channel = str(getattr(event, "channel", "") or "")
            channel_id = str(getattr(event, "channel_id", "") or "").strip()
        before = self.effective_code
        self.last_channel = channel
        if channel_id:
            self.last_channel_id = channel_id
        self.last_motd_at = time.time()

        found = hp.extract_member_code(text, prefix=self.prefix)
        # PILOT-5 / AW10: bind a pre-MOTD manual code to the first channel seen;
        # drop it only when a different code arrives from a genuinely new channel.
        if self.manual_code and channel_id:
            if not self._manual_channel_id:
                self._manual_channel_id = channel_id
            elif found and found != self.manual_code and channel_id != self._manual_channel_id:
                self.manual_code = ""
                self._manual_channel_id = ""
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
