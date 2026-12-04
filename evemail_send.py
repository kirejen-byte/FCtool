"""Send EVE-mails through ESI (``POST /characters/{id}/mail/``), one at a time.

Used by the Assign window's SEND button. Runs on a daemon thread; the window
gets progress through a callback it marshals onto the Tk thread itself.

What is known about the limits (researched 2026-12-04; ESI's own spec site
was not reachable to re-verify, so the numbers below are what the code
ASSUMES, and every one of them fails safe):

* Scope ``esi-mail.send_mail.v1`` (``esi_auth.MAIL_SEND_SCOPE``), opt-in.
* Body max 10000 characters, recipients max 50 per mail: ``intel_assign``
  splits below both.
* Mail spam control: ESI answers HTTP 520 with an error naming
  ``MailStopSpamming`` (and a ``remainingTime``) when a character sends too
  much too fast. The rate is not published; :data:`SPACING_S` keeps sends
  apart, and a 520 waits :data:`SPAM_BACKOFF_S` and retries the same mail up
  to :data:`MAX_RETRIES` times before stopping the queue with the rest unsent.
* A 520 about CSPA ("ContactCostNotApproved") means a recipient charges for
  mail from strangers: never auto-approved, reported and skipped.
* Rate-limit group: ESI's token buckets apply per application + character;
  sends are sequential and spaced, so one press of SEND cannot exhaust it.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Sequence

log = logging.getLogger(__name__)

SPACING_S = 4.0
SPAM_BACKOFF_S = 60.0
MAX_RETRIES = 2
TIMEOUT_S = 15


@dataclass
class SendOutcome:
    ok: bool
    status: int | None
    detail: str = ""
    mail_id: int | None = None

    @property
    def spam_blocked(self) -> bool:
        return self.status == 520 and "spam" in self.detail.lower()

    @property
    def cspa(self) -> bool:
        return self.status == 520 and ("cost" in self.detail.lower()
                                       or "cspa" in self.detail.lower())


def _detail(resp) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict):
            return str(body.get("error") or json.dumps(body))[:300]
    except Exception:
        pass
    return str(getattr(resp, "text", "") or "").strip()[:300]


def send_one(auth, subject: str, body: str, recipients: Sequence[int],
             session=None) -> SendOutcome:
    """One mail from ``auth``'s character. Never raises."""
    try:
        from esi_constants import ESI_BASE, ESI_HEADERS
    except Exception:            # pragma: no cover - always present in the app
        ESI_BASE, ESI_HEADERS = "https://esi.evetech.net", {}
    cid = getattr(auth, "character_id", None)
    token = getattr(auth, "access_token", None)
    if not cid or not token:
        return SendOutcome(False, None, "not logged in")
    payload = {
        "approved_cost": 0,
        "subject": subject,
        "body": body,
        "recipients": [{"recipient_id": int(r), "recipient_type": "character"}
                       for r in recipients],
    }
    sess = session or getattr(auth, "_session", None)
    if sess is None:
        import requests
        sess = requests
    try:
        try:
            from rate_limiter import rate_limit
            rate_limit("esi")
        except Exception:
            pass
        resp = sess.post(f"{ESI_BASE}/characters/{int(cid)}/mail/",
                         headers={**ESI_HEADERS, "Authorization": f"Bearer {token}",
                                  "Content-Type": "application/json"},
                         data=json.dumps(payload), timeout=TIMEOUT_S)
    except Exception as exc:
        return SendOutcome(False, None, f"network error ({type(exc).__name__})")
    if resp.status_code in (200, 201):
        try:
            mail_id = int(resp.json())
        except Exception:
            mail_id = None
        return SendOutcome(True, resp.status_code, "", mail_id)
    detail = _detail(resp)
    log.warning("[evemail] send returned %s: %s", resp.status_code, detail[:120])
    return SendOutcome(False, resp.status_code, detail)


@dataclass
class QueuedMail:
    subject: str
    body: str
    recipients: list[int]
    label: str = ""


class MailQueue:
    """Send ``mails`` in order on a daemon thread.

    ``on_progress(index, total, outcome_or_None, message)`` is called from the
    worker thread (wrap it with the host's ``_post_ui``): ``outcome`` None
    means "about to send / waiting". ``on_done(sent, failed, stopped)`` last.
    :meth:`cancel` stops before the next mail."""

    def __init__(self, auth, mails: Sequence[QueuedMail],
                 on_progress: Callable, on_done: Callable,
                 send: Callable | None = None, sleep: Callable = time.sleep,
                 spacing_s: float | None = None, backoff_s: float | None = None):
        self.auth = auth
        self.mails = list(mails)
        self.on_progress = on_progress
        self.on_done = on_done
        # Module globals looked up NOW, not at import (tests patch them).
        self._send = send or send_one
        self._sleep = sleep
        self.spacing_s = SPACING_S if spacing_s is None else spacing_s
        self.backoff_s = SPAM_BACKOFF_S if backoff_s is None else backoff_s
        self._cancel = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self.run, daemon=True,
                                       name="evemail-send")
        self.thread.start()

    def cancel(self) -> None:
        self._cancel.set()

    def _wait(self, seconds: float) -> bool:
        """Sleep in short steps; False if cancelled meanwhile."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self._cancel.is_set():
                return False
            self._sleep(min(0.25, max(0.0, end - time.monotonic())))
        return not self._cancel.is_set()

    def run(self) -> None:
        sent, failed, stopped = 0, [], False
        total = len(self.mails)
        for i, mail in enumerate(self.mails, 1):
            if self._cancel.is_set():
                stopped = True
                break
            if i > 1 and not self._wait(self.spacing_s):
                stopped = True
                break
            tries = 0
            while True:
                self.on_progress(i, total, None, f"Sending {i}/{total}: {mail.subject}")
                out = self._send(self.auth, mail.subject, mail.body, mail.recipients)
                if out.spam_blocked and tries < MAX_RETRIES:
                    tries += 1
                    self.on_progress(i, total, None,
                                     f"EVE's mail spam limit hit; waiting "
                                     f"{int(self.backoff_s)} s, then retry {tries}/{MAX_RETRIES}")
                    if not self._wait(self.backoff_s):
                        stopped = True
                        break
                    continue
                break
            if stopped:
                break
            self.on_progress(i, total, out, "")
            if out.ok:
                sent += 1
            else:
                failed.append((mail, out))
                if out.spam_blocked or out.status in (401, 403):
                    stopped = True      # retrying the rest would fail the same way
                    break
        self.on_done(sent, failed, stopped)
