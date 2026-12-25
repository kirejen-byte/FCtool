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
  mail from strangers. The charge ESI asks for (``totalCost``) is paid by
  re-sending that mail once with ``approved_cost`` set, but only within
  :data:`CSPA_MAX_PER_PILOT_ISK` per recipient and :data:`CSPA_MAX_TOTAL_ISK`
  across one queue run; over a cap (or an unreadable cost) the mail is
  reported failed with the reason and the queue goes on. The per-pilot limit
  is checked as ``totalCost <= 1M x recipients`` (ESI reports only the mail's
  total, and EVE itself caps one pilot's CSPA charge at 1M). A paid send whose
  outcome is unknown (network error, 5xx other than 520) still counts toward
  the run limit. Mails are never split and recipients never dropped.
* Rate-limit group: ESI's token buckets apply per application + character;
  sends are sequential and spaced, so one press of SEND cannot exhaust it.
* HTTP 420 (error limit) / 429 (rate limit): the same mail waits and retries,
  like a spam 520, instead of failing and burning the error budget on the
  rest. The wait is the server's own (``X-ESI-Error-Limit-Reset`` + 1 s for a
  420, ``Retry-After`` for a 429 - the headers ``infra_scan._governor`` and
  ``fleet_executor._retry_after`` read), else the queue's ``backoff_s``,
  clamped to [:data:`LIMIT_MIN_WAIT_S`, :data:`LIMIT_MAX_WAIT_S`]. Past
  :data:`MAX_RETRIES` the mail fails and the queue stops.
* ``on_done`` fires exactly once per run, even when a callback or the send
  raises (the in-flight mail then counts as failed and the queue stops).
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, Sequence

from app_log import exc_where

log = logging.getLogger(__name__)

SPACING_S = 4.0
SPAM_BACKOFF_S = 60.0
MAX_RETRIES = 2
# 420/429 wait bounds. ESI's error-limit window is 60 s, so twice the spam
# back-off covers any reset; a longer Retry-After is waited only this long
# (the retry then most likely fails and stops the queue, which is the point).
LIMIT_MIN_WAIT_S = 1.0          # cf. market_esi.RATE_LIMIT_MIN_WAIT
LIMIT_MAX_WAIT_S = 2 * SPAM_BACKOFF_S
LIMIT_STATUSES = (420, 429)
TIMEOUT_S = 15
CSPA_MAX_PER_PILOT_ISK = 1_000_000
CSPA_MAX_TOTAL_ISK = 10_000_000


@dataclass
class SendOutcome:
    ok: bool
    status: int | None
    detail: str = ""
    mail_id: int | None = None
    # Seconds the server asked to wait before a retry (420/429 only; None =
    # no usable header). Unclamped: MailQueue applies the bounds.
    retry_after: float | None = None
    # The totalCost (ISK) ESI asked for in a CSPA 520; None = not a CSPA
    # answer or unreadable.
    cspa_cost: int | None = None

    @property
    def spam_blocked(self) -> bool:
        return self.status == 520 and "spam" in self.detail.lower()

    @property
    def cspa(self) -> bool:
        return self.status == 520 and ("cost" in self.detail.lower()
                                       or "cspa" in self.detail.lower())


_COST_RE = re.compile(r'"totalCost"\s*:\s*(\d+)')


def parse_cspa_cost(text) -> int | None:
    """The ``totalCost`` in a CSPA error text / JSON body; None if absent or
    unreadable. Never raises."""
    try:
        text = text if isinstance(text, str) else json.dumps(text)
        m = _COST_RE.search(text)
        if m:
            return int(m.group(1))
        body = json.loads(text)
        if isinstance(body, dict) and "totalCost" in body:
            return int(body["totalCost"])
    except Exception:
        pass
    return None


def _detail(resp) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict):
            return str(body.get("error") or json.dumps(body))[:300]
    except Exception:
        pass
    return str(getattr(resp, "text", "") or "").strip()[:300]


# ``Type@file:line`` (base name only) of the innermost frame: logged instead
# of the message, which can carry pilot names. The same helper as
# overview_scan_wiring / intel_flow_wiring; it lives in app_log (stdlib-only)
# so this worker module does not import the Tk-side wiring.
_where = exc_where


def _header(resp, name: str):
    """Case-insensitive header read; None when absent (or no headers, or a
    headers object that cannot be read)."""
    headers = getattr(resp, "headers", None)
    if not headers:
        return None
    try:
        val = headers.get(name)
        if val is None:
            low = name.lower()
            for k, v in headers.items():
                if isinstance(k, str) and k.lower() == low:
                    return v
    except Exception:
        return None
    return val


def _seconds(raw) -> float | None:
    """A header as non-negative finite seconds; None otherwise (an HTTP date
    included)."""
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) and val >= 0 else None


def _limit_wait(resp) -> float | None:
    """The wait a 420/429 asks for: a 420's ``X-ESI-Error-Limit-Reset`` + 1 s
    (the margin ``infra_scan._governor`` adds), else ``Retry-After``."""
    if resp.status_code == 420:
        reset = _seconds(_header(resp, "X-ESI-Error-Limit-Reset"))
        if reset is not None:
            return reset + 1.0
    return _seconds(_header(resp, "Retry-After"))


def send_one(auth, subject: str, body: str, recipients: Sequence[int],
             session=None, approved_cost: int = 0) -> SendOutcome:
    """One mail from ``auth``'s character. Never raises."""
    try:
        from esi_constants import ESI_BASE, ESI_HEADERS
    except Exception:            # pragma: no cover - always present in the app
        ESI_BASE, ESI_HEADERS = "https://esi.evetech.net", {}
    cid = getattr(auth, "character_id", None)
    token = getattr(auth, "access_token", None)
    if not cid or not token:
        return SendOutcome(False, None, "not logged in")
    try:
        recips = [{"recipient_id": int(r), "recipient_type": "character"}
                  for r in recipients]
    except Exception:
        return SendOutcome(False, None, "bad recipient id")
    payload = {
        "approved_cost": int(approved_cost),
        "subject": subject,
        "body": body,
        "recipients": recips,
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
    wait = _limit_wait(resp) if resp.status_code in LIMIT_STATUSES else None
    if resp.status_code in LIMIT_STATUSES:
        try:
            from rate_limiter import note_esi_response
            note_esi_response(resp, route_group="mail")
        except Exception:
            pass
    out = SendOutcome(False, resp.status_code, detail, retry_after=wait)
    if out.cspa:
        out.cspa_cost = parse_cspa_cost(detail)
        if out.cspa_cost is None:
            try:
                out.cspa_cost = parse_cspa_cost(resp.json())
            except Exception:
                pass
    return out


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
    means "about to send / waiting". ``on_done(sent, failed, stopped)`` last,
    exactly once, even if a callback or the send raises. :meth:`cancel`
    stops before the next mail (and interrupts any wait)."""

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
        self.limit_min_s = LIMIT_MIN_WAIT_S
        self.limit_max_s = LIMIT_MAX_WAIT_S
        self.cspa_max_per_pilot = CSPA_MAX_PER_PILOT_ISK
        self.cspa_max_total = CSPA_MAX_TOTAL_ISK
        self.cspa_paid_isk = 0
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

    def _limit_wait_s(self, out: SendOutcome) -> float:
        """How long a 420/429 waits: the server's ask, else ``backoff_s``,
        clamped to [limit_min_s, limit_max_s] (header) / limit_max_s (backoff)."""
        if out.retry_after is None:
            return min(self.backoff_s, self.limit_max_s)
        return min(max(out.retry_after, self.limit_min_s), self.limit_max_s)

    @staticmethod
    def _ambiguous(out: SendOutcome) -> bool:
        """True when a failed send may still have been delivered (and paid)."""
        if out.ok:
            return False
        st = out.status
        return st is None or (isinstance(st, int) and 500 <= st < 600
                              and st != 520)

    def _cspa_decision(self, mail: QueuedMail, out: SendOutcome):
        """(cost, None) to pay, or (None, refusal detail)."""
        cost = out.cspa_cost
        if not isinstance(cost, int) or cost <= 0:
            return None, None            # unreadable: fail with ESI's own text
        per = self.cspa_max_per_pilot * max(1, len(mail.recipients))
        left = self.cspa_max_total - self.cspa_paid_isk
        if cost > per:
            return None, (f"CSPA charge {cost:,} ISK is over the "
                          f"{self.cspa_max_per_pilot:,} ISK per pilot limit")
        if cost > left:
            return None, (f"CSPA charge {cost:,} ISK is over the "
                          f"{self.cspa_max_total:,} ISK limit "
                          f"({max(0, left):,} ISK left)")
        return cost, None

    def run(self) -> None:
        sent, failed, stopped = 0, [], False
        total = len(self.mails)
        mail, in_flight = None, False
        try:
            for i, mail in enumerate(self.mails, 1):
                if self._cancel.is_set():
                    stopped = True
                    break
                if i > 1 and not self._wait(self.spacing_s):
                    stopped = True
                    break
                in_flight = True
                tries = 0
                approved, cspa_tried, counted = 0, False, False
                while True:
                    self.on_progress(i, total, None, f"Sending {i}/{total}: {mail.subject}")
                    if approved > 0:
                        out = self._send(self.auth, mail.subject, mail.body,
                                         mail.recipients, approved_cost=approved)
                    else:
                        out = self._send(self.auth, mail.subject, mail.body,
                                         mail.recipients)
                    if out.cspa and not cspa_tried:
                        cspa_tried = True
                        cost, why = self._cspa_decision(mail, out)
                        if cost is not None:
                            approved = cost
                            self.on_progress(i, total, None,
                                             f"Mail {i}/{total}: paying CSPA charge "
                                             f"of {cost:,} ISK")
                            continue
                        if why:
                            out = SendOutcome(False, out.status, why,
                                              cspa_cost=out.cspa_cost)
                    # A paid send that went out OR whose outcome is unknown
                    # (network error / 5xx other than 520) may have charged
                    # the ISK: count it, once per mail, so the run limit
                    # stays a true upper bound.
                    if (approved > 0 and not counted
                            and (out.ok or self._ambiguous(out))):
                        self.cspa_paid_isk += approved
                        counted = True
                    if tries >= MAX_RETRIES:
                        break
                    if out.spam_blocked:
                        wait = self.backoff_s
                        what = "EVE's mail spam limit"
                    elif out.status in LIMIT_STATUSES:
                        wait = self._limit_wait_s(out)
                        what = ("ESI error limit" if out.status == 420
                                else "ESI rate limit")
                    else:
                        break
                    tries += 1
                    self.on_progress(i, total, None,
                                     f"{what} hit; waiting {math.ceil(wait)} s, "
                                     f"then retry {tries}/{MAX_RETRIES}")
                    if not self._wait(wait):
                        stopped = True
                        break
                if stopped:
                    break           # cancelled mid-wait: dropped, not failed
                # Count BEFORE reporting: a raising report must not re-count
                # a mail that already went out.
                if out.ok:
                    sent += 1
                else:
                    failed.append((mail, out))
                in_flight = False
                self.on_progress(i, total, out, "")
                if not out.ok and (out.spam_blocked or out.status in (401, 403)
                                   or out.status in LIMIT_STATUSES):
                    stopped = True  # retrying the rest would fail the same way
                    break
        except Exception as exc:
            log.warning("[evemail] send queue failed: %s", _where(exc))
            if in_flight and mail is not None:
                failed.append((mail, SendOutcome(
                    False, None, f"unexpected error ({type(exc).__name__})")))
            stopped = True
        finally:
            try:
                self.on_done(sent, failed, stopped)
            except Exception as exc:
                log.warning("[evemail] on_done failed: %s", _where(exc))
