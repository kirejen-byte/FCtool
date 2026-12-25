"""Pure dscan.info HTML parser and bounded sequential link fetcher (FCTool only).

Supports both D-scan pages (``<ul id="ships">``) and Local scan pages
(``<title>Local scan, ...`` + ``<textarea id="list">``) served at
``https://dscan.info/v/<id>``.

Security and bounds:
- Strict ``https`` scheme, exact host ``dscan.info`` (no userinfo, no port),
  path ``/v/<id>`` only.
- Redirects are followed manually (max 2) ONLY when the target still passes
  ``normalize_dscan_info_url``.
- Response body capped at 1 MB and 10 seconds total wall/monotonic time.
- Single background worker thread fetches strictly ONE link at a time.
- Session cache (each link fetched once) and 60-second failure cooldown.
- HTML parsed via ``html.parser`` (no regex HTML parsing) because dscan.info
  pages contain unescaped ``<b>``/``<br />`` inside ``title="..."`` attributes
  and duplicate ``id="corps"`` attributes.
"""
from __future__ import annotations

import html.parser
import queue
import re
import socket
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

MAX_RESPONSE_BYTES = 1_048_576  # 1 MB
FETCH_TIMEOUT_S = 10.0
FAIL_COOLDOWN_S = 60.0
MAX_REDIRECTS = 2
LINK_MAX_AGE_S = 1800.0
MAX_LOCAL_NAMES = 3000
MAX_DSCAN_TYPES = 60
_CHUNK_BYTES = 1024

_DSCAN_PATH_RE = re.compile(r"^/v/([A-Za-z0-9_-]{1,64})/?$")
_COUNT_RE = re.compile(r"^\d{1,9}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+")
_WS_RE = re.compile(r"\s+")
_LOCAL_TITLE_RE = re.compile(r"local\s+scan", re.IGNORECASE)
_NAME_RE = re.compile(r"^(?=.*[A-Za-z])[A-Za-z0-9][A-Za-z0-9' \-]{0,35}[A-Za-z0-9]$")


def _clean_text(raw: Any, max_len: int = 80) -> str:
    text = _CTRL_RE.sub(" ", str(raw or ""))
    text = _WS_RE.sub(" ", text).strip()
    if max_len > 1 and len(text) > max_len:
        return text[: max_len - 1].rstrip()
    return text


def normalize_dscan_info_url(url: str) -> str | None:
    """Return canonical ``https://dscan.info/v/<id>`` or ``None`` if disallowed."""
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw or len(raw) > 512:
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme.lower() != "https":
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if parts.port is not None:
        return None
    if (parts.hostname or "").lower() != "dscan.info":
        return None
    m = _DSCAN_PATH_RE.fullmatch(parts.path or "")
    if not m:
        return None
    return f"https://dscan.info/v/{m.group(1)}"


@dataclass
class ParsedScanPage:
    kind: str  # "dscan" | "local"
    url: str
    system: str = ""
    dscan: dict[str, Any] | None = None
    local_names: list[str] = field(default_factory=list)


class _DScanInfoHTMLParser(html.parser.HTMLParser):
    """Structured parser for dscan.info D-scan and Local scan HTML pages."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._title_parts: list[str] = []

        self.has_list_textarea = False
        self._in_list_textarea = False
        self._list_parts: list[str] = []

        # Track <ul> nesting so <ul id="shipclasses"> is strictly ignored.
        self._ul_stack: list[str] = []
        self._in_ships_li = False
        self._in_badge_span = False
        self._in_ship_b = False
        self._cur_count_parts: list[str] = []
        self._cur_ship_parts: list[str] = []
        self.ship_counts: list[tuple[str, int]] = []

        # Track "System: <b><a>NAME</a></b>" outside any list/textarea.
        self._saw_system_label = False
        self._in_system_b = False
        self._in_system_a = False
        self._system_parts: list[str] = []
        self.system_raw: str = ""

    def _in_ships_ul(self) -> bool:
        return bool(self._ul_stack and self._ul_stack[-1] == "ships")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "title":
            self._in_title = True
            return
        if t == "textarea":
            if attr_map.get("id", "").strip().lower() == "list":
                self.has_list_textarea = True
                self._in_list_textarea = True
            return
        if t == "ul":
            self._ul_stack.append(attr_map.get("id", "").strip().lower())
            return
        if self._in_ships_ul():
            if t == "li":
                self._in_ships_li = True
                self._in_badge_span = False
                self._in_ship_b = False
                self._cur_count_parts = []
                self._cur_ship_parts = []
                return
            if self._in_ships_li:
                if t == "span":
                    classes = attr_map.get("class", "").lower().split()
                    if "badge" in classes:
                        self._in_badge_span = True
                elif t == "b":
                    self._in_ship_b = True
                return
        if not self._ul_stack and not self._in_list_textarea:
            if t == "b" and self._saw_system_label and not self.system_raw:
                self._in_system_b = True
            elif t == "a" and self._in_system_b and not self.system_raw:
                self._in_system_a = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
            return
        if t == "textarea" and self._in_list_textarea:
            self._in_list_textarea = False
            return
        if t == "ul" and self._ul_stack:
            popped = self._ul_stack.pop()
            if popped == "ships":
                self._flush_ship_li()
            return
        if self._in_ships_ul():
            if t == "span" and self._in_badge_span:
                self._in_badge_span = False
                return
            if t == "b" and self._in_ship_b:
                self._in_ship_b = False
                return
            if t == "li" and self._in_ships_li:
                self._flush_ship_li()
                return
        if t == "a" and self._in_system_a:
            self._in_system_a = False
            raw = _clean_text("".join(self._system_parts), 64)
            if raw:
                self.system_raw = raw
            self._system_parts = []
            self._saw_system_label = False
        elif t == "b" and self._in_system_b:
            self._in_system_b = False
            if not self.system_raw:
                raw = _clean_text("".join(self._system_parts), 64)
                if raw:
                    self.system_raw = raw
            self._system_parts = []
            self._saw_system_label = False

    def _flush_ship_li(self) -> None:
        if not self._in_ships_li:
            return
        self._in_ships_li = False
        self._in_badge_span = False
        self._in_ship_b = False
        cnt_str = _clean_text("".join(self._cur_count_parts), 16)
        ship_name = _clean_text("".join(self._cur_ship_parts), 80)
        self._cur_count_parts = []
        self._cur_ship_parts = []
        if ship_name and _COUNT_RE.fullmatch(cnt_str):
            cnt = int(cnt_str)
            if cnt > 0:
                self.ship_counts.append((ship_name, cnt))

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._in_list_textarea:
            self._list_parts.append(data)
            return
        if self._in_ships_li:
            if self._in_badge_span:
                self._cur_count_parts.append(data)
            elif self._in_ship_b:
                self._cur_ship_parts.append(data)
            return
        if self._in_system_a or self._in_system_b:
            self._system_parts.append(data)
            return
        if not self._ul_stack and not self.system_raw:
            if "system:" in data.lower():
                self._saw_system_label = True

    @property
    def title(self) -> str:
        return _clean_text("".join(self._title_parts), 200)

    @property
    def list_text(self) -> str:
        return "".join(self._list_parts)


def _resolve_system_canonical(raw_sys: str, resolve_system_fn) -> str:
    clean = _clean_text(raw_sys, 64)
    if not clean or clean.casefold() == "unknown":
        return ""
    if callable(resolve_system_fn):
        try:
            res = resolve_system_fn(clean)
            if isinstance(res, str) and res.strip():
                return res.strip()
            if isinstance(res, int):
                return clean
            return ""
        except Exception:
            return ""
    try:
        from system_coords import resolve_name as _sc_resolve
        if _sc_resolve(clean) is not None:
            return clean
    except Exception:
        pass
    return ""


def _parse_local_names(raw_text: str, max_local_names: int = MAX_LOCAL_NAMES) -> list[str]:
    names: list[str] = []
    seen_cf: set[str] = set()
    limit = max(1, int(max_local_names))
    for raw_ln in str(raw_text or "").splitlines():
        ln = _clean_text(raw_ln, 80)
        if not ln:
            continue
        if len(ln) > 37 or len(ln.split()) > 3:
            continue
        if not _NAME_RE.match(ln):
            continue
        cf = ln.casefold()
        if cf in seen_cf:
            continue
        seen_cf.add(cf)
        names.append(ln)
        if len(names) >= limit:
            break
    return names


def parse_dscan_info_html(
    html_text: str,
    *,
    url: str = "",
    catalog: Any = None,
    resolve_system_fn=None,
    max_local_names: int = MAX_LOCAL_NAMES,
) -> ParsedScanPage | None:
    """Parse a dscan.info HTML page into a ``ParsedScanPage`` (D-scan or Local scan)."""
    if not isinstance(html_text, str) or not html_text.strip():
        return None
    parser = _DScanInfoHTMLParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        return None

    # Local scan pages have "<title>Local scan, ..."</title> and <textarea id="list">.
    is_local_page = parser.has_list_textarea and bool(_LOCAL_TITLE_RE.search(parser.title))
    if is_local_page:
        local_names = _parse_local_names(parser.list_text, max_local_names=max_local_names)
        if not local_names:
            return None
        return ParsedScanPage(kind="local", url=url, system="", local_names=local_names)

    if parser.ship_counts:
        merged_counts: Counter[tuple[str, int, bool]] = Counter()
        for ship_name, cnt in parser.ship_counts:
            tid = 0
            is_cap = ship_name.casefold() == "capsule"
            if catalog is not None and hasattr(catalog, "resolve_id"):
                try:
                    resolved_tid = catalog.resolve_id(ship_name)
                    if resolved_tid:
                        tid = int(resolved_tid)
                except Exception:
                    tid = 0
            if not is_cap and tid and catalog is not None and hasattr(catalog, "group_of"):
                try:
                    if catalog.group_of(tid, offline=True) == 29:
                        is_cap = True
                except Exception:
                    pass
            merged_counts[(ship_name, tid, is_cap)] += cnt
        ordered = sorted(merged_counts.items(), key=lambda kv: (-kv[1], kv[0][0].casefold()))
        ships_out: list[dict[str, Any]] = []
        omitted = 0
        for (ship_name, tid, is_cap), cnt in ordered:
            if len(ships_out) >= MAX_DSCAN_TYPES:
                omitted += cnt
                continue
            ships_out.append({
                "ship": ship_name,
                "count": int(cnt),
                "type_id": int(tid),
                "is_capsule": bool(is_cap),
            })
        sys_name = _resolve_system_canonical(parser.system_raw, resolve_system_fn)
        return ParsedScanPage(
            kind="dscan",
            url=url,
            system=sys_name,
            dscan={"ships": ships_out, "omitted": omitted},
        )

    # Fallback: page has <textarea id="list"> with pilot names even without matching title.
    if parser.has_list_textarea:
        local_names = _parse_local_names(parser.list_text, max_local_names=max_local_names)
        if local_names:
            return ParsedScanPage(kind="local", url=url, system="", local_names=local_names)

    return None


def fetch_dscan_info_html(
    url: str,
    *,
    session: Any = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
    timeout_s: float = FETCH_TIMEOUT_S,
) -> str | None:
    """Safely fetch a validated ``https://dscan.info/v/<id>`` page (<=1 MB, <=10 s, same host only)."""
    canon = normalize_dscan_info_url(url)
    if canon is None:
        return None
    own_session = session is None
    if own_session:
        import requests
        sess = requests.Session()
    else:
        sess = session

    deadline = time.monotonic() + float(timeout_s)
    current_url = canon
    try:
        for _hop in range(MAX_REDIRECTS + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            resp = sess.get(
                current_url,
                timeout=min(remaining, float(timeout_s)),
                stream=True,
                allow_redirects=False,
                headers={"User-Agent": "FCTool/dscan-summary"},
            )
            timed_out = threading.Event()
            timer_remaining = max(0.05, deadline - time.monotonic())

            def _abort(_r=resp) -> None:
                timed_out.set()
                raw = getattr(_r, "raw", None)
                try:
                    fp = getattr(raw, "_fp", None)
                    sock = getattr(getattr(getattr(fp, "fp", None), "raw", None), "_sock", None)
                    if sock is not None:
                        try:
                            sock.shutdown(socket.SHUT_RDWR)
                        except Exception:
                            pass
                        sock.close()
                except Exception:
                    pass
                try:
                    csock = getattr(getattr(raw, "_connection", None), "sock", None)
                    if csock is not None:
                        try:
                            csock.shutdown(socket.SHUT_RDWR)
                        except Exception:
                            pass
                        csock.close()
                except Exception:
                    pass
                rel = getattr(raw, "release_conn", None)
                if callable(rel):
                    try:
                        rel()
                    except Exception:
                        pass
                close_fn = getattr(_r, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

            timer = threading.Timer(timer_remaining, _abort)
            timer.daemon = True
            timer.start()
            try:
                status = int(getattr(resp, "status_code", 0) or 0)
                if status in (301, 302, 303, 307, 308):
                    loc = (resp.headers or {}).get("Location") or ""
                    if not loc:
                        return None
                    next_url = urljoin(current_url, str(loc))
                    next_canon = normalize_dscan_info_url(next_url)
                    if next_canon is None:
                        return None
                    current_url = next_canon
                    continue
                if status != 200:
                    return None
                raw_cl = (resp.headers or {}).get("Content-Length")
                if raw_cl is not None:
                    try:
                        if int(raw_cl) > int(max_bytes):
                            return None
                    except (TypeError, ValueError):
                        pass
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=_CHUNK_BYTES):
                    if timed_out.is_set() or time.monotonic() > deadline:
                        return None
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > int(max_bytes):
                        return None
                    chunks.append(chunk)
                if timed_out.is_set() or time.monotonic() > deadline or not chunks:
                    return None
                raw_bytes = b"".join(chunks)
                enc = getattr(resp, "encoding", None) or "utf-8"
                try:
                    return raw_bytes.decode(enc, errors="replace")
                except LookupError:
                    return raw_bytes.decode("utf-8", errors="replace")
            finally:
                timer.cancel()
                close_fn = getattr(resp, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
        return None
    except Exception:
        return None
    finally:
        if own_session:
            try:
                sess.close()
            except Exception:
                pass


class DScanLinkFetcher:
    """Single-worker sequential fetcher for ``https://dscan.info/v/<id>`` links.

    - Strictly one request in flight at a time.
    - Each successfully parsed link is cached for the session.
    - Failed links sit out for ``cooldown_s`` (default 60 s) without retrying.
    - Rejects any URL that fails ``normalize_dscan_info_url``.
    """

    def __init__(
        self,
        *,
        fetch_fn: Callable[[str], str | None] | None = None,
        catalog: Any = None,
        resolve_system_fn=None,
        cooldown_s: float = FAIL_COOLDOWN_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch_fn = fetch_fn or fetch_dscan_info_html
        self._catalog = catalog
        self._resolve_system_fn = resolve_system_fn
        self._cooldown_s = float(cooldown_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._cache: dict[str, ParsedScanPage] = {}
        self._failed_at: dict[str, float] = {}
        self._inflight: dict[str, list[Callable[[ParsedScanPage], None]]] = {}
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._stopped = False

    def request(self, url: str, callback: Callable[[ParsedScanPage], None]) -> bool:
        """Enqueue ``url`` for fetch; invoke ``callback(page)`` on success.

        Returns ``False`` when URL is disallowed, stopped, or in failure cooldown.
        """
        canon = normalize_dscan_info_url(url)
        if canon is None:
            return False
        now = self._clock()
        cached_page: ParsedScanPage | None = None
        with self._lock:
            if self._stopped:
                return False
            if canon in self._cache:
                cached_page = self._cache[canon]
            else:
                failed = self._failed_at.get(canon)
                if failed is not None and (now - failed) < self._cooldown_s:
                    return False
                if canon in self._inflight:
                    self._inflight[canon].append(callback)
                    return True
                self._inflight[canon] = [callback]
                self._queue.put(canon)
                self._ensure_worker_locked()
        if cached_page is not None:
            try:
                callback(cached_page)
            except Exception:
                pass
            return True
        return True

    def _ensure_worker_locked(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        t = threading.Thread(target=self._run, daemon=True, name="dscan-link-fetcher")
        self._worker = t
        t.start()

    def _run(self) -> None:
        while True:
            canon = self._queue.get()
            if canon is None:
                return
            page: ParsedScanPage | None = None
            try:
                html_text = self._fetch_fn(canon)
                if isinstance(html_text, str) and html_text:
                    page = parse_dscan_info_html(
                        html_text,
                        url=canon,
                        catalog=self._catalog,
                        resolve_system_fn=self._resolve_system_fn,
                    )
            except Exception:
                page = None
            with self._lock:
                callbacks = self._inflight.pop(canon, [])
                if page is not None:
                    self._cache[canon] = page
                    self._failed_at.pop(canon, None)
                else:
                    self._failed_at[canon] = self._clock()
            if page is not None:
                for cb in callbacks:
                    try:
                        cb(page)
                    except Exception:
                        pass

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            self._inflight.clear()
            w = self._worker
            self._worker = None
        if w is not None and w.is_alive():
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
