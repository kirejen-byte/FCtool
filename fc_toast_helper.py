"""Shared FC message toast helper for FCPilot and FCTool member mode.

Formats the bold ``To:`` recipient line (never cutting a name in the middle,
at most two lines with ``+N more`` overflow), decides whether an incoming FC
message toast overlaps an existing toast for the same message (hub, room, id),
and either merges the new character name into that toast (resetting its timer
and restoring full opacity) or creates and stacks a new ``ClientToast``.
"""
from __future__ import annotations

import textwrap
from dataclasses import dataclass, field
from typing import Any

import client_toast
from ui_theme import FG_ACCENT

TO_LINE_MAX_CHARS = 54
TO_LINE_MAX_LINES = 2
TOAST_STACK_GAP_PX = 6


@dataclass
class FcToastEntry:
    """Metadata attached to an active FC message toast for overlap merging."""

    msg_key: tuple[str, str, Any]
    recipients: list[str] = field(default_factory=list)
    everyone: bool = False
    base_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    bounds_rect: tuple[int, int, int, int] | None = None
    target_key: Any = None


def make_message_key(hub_url: str, room_code: str, msg_id: Any) -> tuple[str, str, Any]:
    """Return a normalized ``(hub_url, room_code, msg_id)`` key for merging.

    Non-positive or non-int IDs receive a unique sentinel object so synthetic
    or malformed messages never merge with each other.
    """
    norm_url = str(hub_url or "").strip().rstrip("/").casefold()
    norm_code = str(room_code or "").strip().upper()
    if isinstance(msg_id, int) and not isinstance(msg_id, bool) and msg_id >= 1:
        norm_id: Any = msg_id
    else:
        norm_id = object()
    return (norm_url, norm_code, norm_id)


def _dedup_names(recipients: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    if isinstance(recipients, (str, bytes)):
        items: Any = (recipients,)
    else:
        items = recipients or ()
    for raw in items:
        name = str(raw or "").strip()
        if not name:
            continue
        cf = name.casefold()
        if cf in seen:
            continue
        seen.add(cf)
        out.append(name)
    return out


def _pack_to_lines(tokens: list[str], *, max_chars: int) -> list[str]:
    if not tokens:
        return ["To: Fleet"]
    lines: list[str] = []
    cur = "To: "
    for idx, tok in enumerate(tokens):
        piece = f"{tok}," if idx < len(tokens) - 1 else tok
        if cur == "To: ":
            cur = cur + piece
        elif len(cur) + 1 + len(piece) <= max_chars:
            cur = cur + " " + piece
        else:
            lines.append(cur)
            cur = piece
    if cur:
        lines.append(cur)
    return lines


def format_to_line(
    recipients: Any,
    *,
    everyone: bool = False,
    max_chars: int = TO_LINE_MAX_CHARS,
    max_lines: int = TO_LINE_MAX_LINES,
) -> str:
    """Format the ``To:`` recipient line for an FC message toast.

    Pure. Never cuts a character name in the middle. Uses at most ``max_lines``
    lines, appending ``+N more`` when names do not all fit.
    """
    if everyone:
        return "To: Everyone"
    names = _dedup_names(recipients)
    if not names:
        return "To: Fleet"
    try:
        limit_chars = max(12, int(max_chars))
    except (TypeError, ValueError):
        limit_chars = TO_LINE_MAX_CHARS
    try:
        limit_lines = max(1, int(max_lines))
    except (TypeError, ValueError):
        limit_lines = TO_LINE_MAX_LINES

    lines = _pack_to_lines(names, max_chars=limit_chars)
    if len(lines) <= limit_lines:
        return "\n".join(lines)

    total = len(names)
    for keep in range(total - 1, 0, -1):
        suffix = f"+{total - keep} more"
        cand = _pack_to_lines(names[:keep] + [suffix], max_chars=limit_chars)
        if len(cand) <= limit_lines:
            return "\n".join(cand)

    if total > 1:
        suffix = f"+{total - 1} more"
        if limit_lines == 1:
            return f"To: {names[0]}, {suffix}"
        return f"To: {names[0]},\n{suffix}"
    return f"To: {names[0]}"


def _valid_rect(rect: Any) -> tuple[int, int, int, int] | None:
    if not rect:
        return None
    try:
        left, top, right, bottom = (int(v) for v in rect)
    except (TypeError, ValueError):
        return None
    if right <= left or bottom <= top:
        return None
    return (left, top, right, bottom)


def rects_overlap(a: Any, b: Any) -> bool:
    """Return True when two ``(left, top, right, bottom)`` rects intersect."""
    ra = _valid_rect(a)
    rb = _valid_rect(b)
    if ra is None or rb is None:
        return False
    return ra[0] < rb[2] and rb[0] < ra[2] and ra[1] < rb[3] and rb[1] < ra[3]


def find_toast_target(
    pilot_name: str,
    root: Any,
) -> tuple[tuple[int, int, int, int] | None, bool, tuple[int, int] | None]:
    """Locate physical-px rect for *pilot_name*'s EVE client window.

    Returns ``(rect, is_fallback, fallback_xy)``. Minimized windows fall back
    to the foreground window, another non-iconic EVE client, or the screen.
    """
    target_key = (pilot_name or "").strip().casefold()
    try:
        import eve_client_tracker

        clients = eve_client_tracker.find_clients()
        if target_key:
            for c in clients:
                if (
                    not getattr(c, "is_login", False)
                    and not getattr(c, "is_iconic", False)
                    and str(getattr(c, "key", "") or "").strip().casefold() == target_key
                ):
                    r = _valid_rect(getattr(c, "rect", None))
                    if r is not None:
                        return r, False, None
        # Minimized or not found -> try active (foreground) window.
        try:
            w32 = eve_client_tracker._real_win32()
            fg = w32.get_foreground()
            if fg and not w32.is_iconic(fg):
                r = _valid_rect(w32.get_rect(fg))
                if r is not None and (r[2] - r[0]) >= 200 and (r[3] - r[1]) >= 100:
                    return r, True, None
        except Exception:
            pass
        for c in clients:
            if not getattr(c, "is_login", False) and not getattr(c, "is_iconic", False):
                r = _valid_rect(getattr(c, "rect", None))
                if r is not None and (r[2] - r[0]) >= 200 and (r[3] - r[1]) >= 100:
                    return r, True, None
    except Exception:
        pass
    fallback_xy = None
    if root is not None:
        try:
            sw = int(root.winfo_screenwidth())
            sh = int(root.winfo_screenheight())
            fallback_xy = (
                max(0, (sw - client_toast.DEFAULT_W) // 2),
                max(0, sh // 6),
            )
        except Exception:
            fallback_xy = None
    return None, True, fallback_xy


def compute_bounds_rect(
    client_rect: Any,
    fallback_xy: tuple[int, int] | None,
    root: Any,
) -> tuple[int, int, int, int] | None:
    """Return the clamping rect (client window, monitor work area, or screen)."""
    vr = _valid_rect(client_rect)
    if vr is not None:
        return vr
    if fallback_xy is not None:
        try:
            import ui_helpers

            mon = ui_helpers.monitor_work_rect(int(fallback_xy[0]), int(fallback_xy[1]))
            vm = _valid_rect(mon)
            if vm is not None:
                return vm
        except Exception:
            pass
    if root is not None:
        try:
            sw = int(root.winfo_screenwidth() or 1280)
            sh = int(root.winfo_screenheight() or 720)
            if sw > 0 and sh > 0:
                return (0, 0, sw, sh)
        except Exception:
            pass
    return None


def _toast_anchor_rect(
    rect: tuple[int, int, int, int] | None,
    fallback_xy: tuple[int, int] | None,
    w: int,
    h: int,
) -> tuple[int, int, int, int] | None:
    xy = client_toast.place_over(rect, w, h) if rect is not None else None
    if xy is None and fallback_xy is not None:
        try:
            xy = (int(fallback_xy[0]), int(fallback_xy[1]))
        except (TypeError, ValueError, IndexError):
            xy = None
    if xy is None:
        return None
    return (xy[0], xy[1], xy[0] + max(1, int(w)), xy[1] + max(1, int(h)))


def find_merge_target(
    active_toasts: list[Any],
    msg_key: tuple[str, str, Any],
    cand_rect: tuple[int, int, int, int] | None,
) -> Any | None:
    """Find a live active toast for *msg_key* that overlaps *cand_rect*."""
    if cand_rect is None:
        return None
    for toast in list(active_toasts):
        if not getattr(toast, "alive", False):
            continue
        entry = getattr(toast, "_fc_toast_entry", None)
        if not isinstance(entry, FcToastEntry):
            continue
        if entry.msg_key != msg_key:
            continue
        live_rect = getattr(toast, "rect", None)
        if live_rect is not None and rects_overlap(cand_rect, live_rect):
            return toast
        if rects_overlap(cand_rect, entry.base_rect):
            return toast
    return None


def merge_into_toast(toast: Any, pilot_name: str) -> bool:
    """Add *pilot_name* to *toast*'s ``To:`` line, reset its timer, and resize."""
    entry = getattr(toast, "_fc_toast_entry", None)
    if not isinstance(entry, FcToastEntry) or not getattr(toast, "alive", False):
        return False
    clean = str(pilot_name or "").strip()
    if not entry.everyone and clean:
        existing_cf = {n.casefold() for n in entry.recipients}
        if clean.casefold() not in existing_cf:
            entry.recipients.append(clean)
    subtitle = format_to_line(entry.recipients, everyone=entry.everyone)
    updater = getattr(toast, "update_text", None)
    if not callable(updater):
        return False
    ok = bool(updater(subtitle=subtitle, bounds_rect=entry.bounds_rect, reset_timer=True))
    try:
        sz = getattr(toast, "size", None)
        if sz and len(sz) >= 2 and int(sz[1]) > 0:
            toast._fc_h = int(sz[1])
    except (TypeError, ValueError, IndexError):
        pass
    return ok


def show_or_merge_fc_toast(
    root: Any,
    active_toasts: list[Any],
    *,
    msg_key: tuple[str, str, Any],
    sender: str,
    text: str,
    pilot_name: str,
    everyone: bool = False,
    rect: tuple[int, int, int, int] | None = None,
    fallback_xy: tuple[int, int] | None = None,
    seconds: float = 10.0,
    accent: str = FG_ACCENT,
    hint: str = "click to dismiss",
    toast_cls: Any = None,
) -> Any | None:
    """Show a new FC message toast or merge *pilot_name* into an overlapping one."""
    if root is None:
        return None
    if toast_cls is None:
        toast_cls = client_toast.ClientToast

    clean_pilot = str(pilot_name or "").strip()
    init_recipients = [] if everyone else ([clean_pilot] if clean_pilot else [])
    subtitle = format_to_line(init_recipients, everyone=everyone)
    wrapped_lines = textwrap.wrap(str(text), width=56) or [str(text)]
    wrapped_body = "\n".join(wrapped_lines)
    subtitle_lines = subtitle.count("\n") + 1
    toast_h = client_toast.height_for(len(wrapped_lines) + subtitle_lines)

    scale = client_toast.dpi_scale(root)
    est_w = max(1, int(round(client_toast.DEFAULT_W * scale)))
    est_h = max(1, int(round(toast_h * scale)))
    vr = _valid_rect(rect)
    cand_rect = _toast_anchor_rect(vr, fallback_xy, est_w, est_h)
    existing = find_merge_target(active_toasts, msg_key, cand_rect)
    if existing is not None:
        merge_into_toast(existing, clean_pilot)
        return existing

    toast_ref: list[Any] = []

    def _on_dismiss() -> None:
        if toast_ref and toast_ref[0] in active_toasts:
            try:
                active_toasts.remove(toast_ref[0])
            except ValueError:
                pass

    toast = toast_cls(
        root,
        sender,
        wrapped_body,
        subtitle=subtitle,
        subtitle_fg=accent,
        seconds=seconds,
        height=toast_h,
        accent=accent,
        hint=hint,
        on_dismiss=_on_dismiss,
    )
    try:
        sz = getattr(toast, "size", None)
        actual_w = int(sz[0]) if sz and len(sz) >= 2 and int(sz[0]) > 0 else est_w
        actual_h = int(sz[1]) if sz and len(sz) >= 2 and int(sz[1]) > 0 else est_h
    except (TypeError, ValueError, IndexError):
        actual_w = est_w
        actual_h = est_h

    base_rect = _toast_anchor_rect(vr, fallback_xy, actual_w, actual_h)
    # Re-check overlap with the exact measured box in case DPI/font growth
    # pushed the box into an existing toast for the same message.
    if base_rect is not None and base_rect != cand_rect:
        existing = find_merge_target(active_toasts, msg_key, base_rect)
        if existing is not None:
            try:
                toast.dismiss()
            except Exception:
                pass
            merge_into_toast(existing, clean_pilot)
            return existing

    bounds_rect = compute_bounds_rect(vr, fallback_xy, root)
    target_key = vr if vr is not None else fallback_xy

    # Stack vertically against other live FC toasts whose placement overlaps.
    occupied: list[tuple[int, int]] = []
    if base_rect is not None:
        for other in active_toasts:
            if not getattr(other, "alive", False):
                continue
            other_entry = getattr(other, "_fc_toast_entry", None)
            other_base = other_entry.base_rect if isinstance(other_entry, FcToastEntry) else None
            other_live = getattr(other, "rect", None)
            overlaps_other = (
                (other_base is not None and rects_overlap(base_rect, other_base))
                or (other_live is not None and rects_overlap(base_rect, other_live))
                or (other_entry is None and getattr(other, "_fc_target_key", None) == target_key)
            )
            if not overlaps_other:
                continue
            off = int(getattr(other, "_fc_y_offset", 0))
            oh = int(getattr(other, "_fc_h", actual_h))
            occupied.append((off, off + oh + TOAST_STACK_GAP_PX))
    occupied.sort()

    y_offset = 0
    need_end = y_offset + actual_h + TOAST_STACK_GAP_PX
    for occ_start, occ_end in occupied:
        if need_end <= occ_start:
            break
        if y_offset < occ_end:
            y_offset = occ_end
            need_end = y_offset + actual_h + TOAST_STACK_GAP_PX

    show_rect = vr
    show_fallback = fallback_xy
    if y_offset > 0:
        if vr is not None and base_rect is not None:
            sx = base_rect[0]
            sy = min(max(vr[1], base_rect[1] + y_offset), max(vr[1], vr[3] - actual_h))
            show_rect = (sx, sy, sx + actual_w, sy + actual_h)
            show_fallback = (sx, sy)
        elif fallback_xy is not None:
            max_y = None
            if bounds_rect is not None:
                max_y = max(bounds_rect[1], bounds_rect[3] - actual_h)
            else:
                try:
                    max_y = max(0, int(root.winfo_screenheight()) - actual_h)
                except Exception:
                    max_y = None
            sx = int(fallback_xy[0])
            sy = int(fallback_xy[1]) + y_offset
            if max_y is not None:
                sy = min(sy, max_y)
            show_fallback = (sx, sy)

    toast._fc_toast_entry = FcToastEntry(
        msg_key=msg_key,
        recipients=list(init_recipients),
        everyone=bool(everyone),
        base_rect=base_rect or (0, 0, actual_w, actual_h),
        bounds_rect=bounds_rect,
        target_key=target_key,
    )
    toast._fc_target_key = target_key
    toast._fc_y_offset = y_offset
    toast._fc_h = actual_h
    toast_ref.append(toast)
    active_toasts.append(toast)
    toast.show(show_rect, fallback_xy=show_fallback)
    return toast
