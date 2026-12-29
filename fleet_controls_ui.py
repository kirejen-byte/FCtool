"""UI and orchestration helpers for Co-FC fleet controls (Part B2).

Keeps ``fc_gui.py`` and ``hub_wiring.py`` thin. Never imports ``fc_gui``.
Never included in ``PILOT_FILES``.
"""
from __future__ import annotations

import logging
import threading
import time
import tkinter as tk
from tkinter import messagebox
import uuid
from typing import Any, Callable

import fleet_view_wiring
import hub_protocol
import kick_pods
import ui_theme

log = logging.getLogger(__name__)

MODE_LABELS: dict[str, str] = {
    "nobody": "Nobody",
    "keys": "FCs with their own key",
    "all": "All Co-FCs",
}
LABEL_TO_MODE: dict[str, str] = {v: k for k, v in MODE_LABELS.items()}
MODE_LABEL_LIST: tuple[str, ...] = (
    MODE_LABELS["nobody"],
    MODE_LABELS["keys"],
    MODE_LABELS["all"],
)
DEFAULT_CONTROLS_MODE = "keys"
OWN_WINGS_CACHE_TTL_S = 30.0
ACTIVITY_AUTO_CLEAR_MS = 60_000


def _clean_mode(raw_mode: Any) -> str:
    mode = str(raw_mode or "").strip().lower()
    if mode in hub_protocol.FLEET_CONTROLS_MODES:
        return mode
    return DEFAULT_CONTROLS_MODE


def get_controls_state(host: Any) -> dict[str, Any]:
    """Return effective ``{"mode": ..., "paused": bool}`` for this FC host."""
    cfg = getattr(host, "config", None)
    hub_cfg = cfg.get("hub") if isinstance(cfg, dict) else None
    raw_fc = hub_cfg.get("fleet_controls") if isinstance(hub_cfg, dict) else None
    if isinstance(raw_fc, dict) and raw_fc.get("mode") in hub_protocol.FLEET_CONTROLS_MODES:
        mode = str(raw_fc["mode"])
    else:
        mode = DEFAULT_CONTROLS_MODE
    paused = bool(getattr(host, "_hub_fleet_controls_paused", False))
    return {"mode": mode, "paused": paused}


def _should_push_controls(host: Any) -> tuple[str, str, bool]:
    """Return ``(room_id, token_override, ok)`` if boss FC can push controls."""
    room = getattr(host, "_hub_room", None)
    if not isinstance(room, dict) or not room.get("room_id"):
        return ("", "", False)
    if room.get("is_cofc_secret") or room.get("is_cofc_session"):
        return ("", "", False)
    snap = getattr(host, "_hub_latest_snapshot", None)
    feats = snap.get("features") if isinstance(snap, dict) else None
    if not isinstance(feats, (list, tuple, set, frozenset)) or "fleet_commands" not in feats:
        return ("", "", False)
    is_owner = bool(room.get("is_owner") is True)
    has_boss = bool(fleet_view_wiring.has_own_boss_fleet(host))
    if not is_owner and not has_boss:
        return ("", "", False)
    return (
        str(room["room_id"]),
        str(getattr(host, "_hub_room_token_override", "") or ""),
        True,
    )


def push_controls_async(
    host: Any, *, paused: bool, mode: str | None = None
) -> None:
    """Push pause/mode change to the hub off the Tk thread."""
    rid, tok, ok = _should_push_controls(host)
    if not ok:
        return
    client = getattr(host, "_hub_client", None)
    if client is None or not callable(getattr(client, "update_fleet_controls", None)):
        return

    def _work() -> None:
        try:
            client.update_fleet_controls(rid, paused=bool(paused), mode=mode, token_override=tok)
        except Exception as exc:
            log.debug("[fleet-controls] update_fleet_controls failed: %s", exc)

    threading.Thread(target=_work, daemon=True, name="hub-fleet-controls").start()


def set_controls_mode(host: Any, mode: str) -> dict[str, Any]:
    """Persist ``mode`` in ``config['hub']['fleet_controls']`` and notify hub."""
    clean = _clean_mode(mode)
    cfg = getattr(host, "config", None)
    if isinstance(cfg, dict):
        hub_cfg = cfg.setdefault("hub", {})
        if isinstance(hub_cfg, dict):
            # Never persist paused=True across restarts / new fleets.
            hub_cfg["fleet_controls"] = {"mode": clean, "paused": False}
    save_fn = getattr(host, "_save_config", None)
    if callable(save_fn):
        try:
            save_fn()
        except Exception:
            log.debug("[fleet-controls] config save failed", exc_info=True)
    state = get_controls_state(host)
    push_controls_async(host, paused=state["paused"], mode=state["mode"])
    tab_host = getattr(host, "_hub_tab_host", None)
    upd = getattr(tab_host, "update_fleet_controls", None)
    if callable(upd):
        try:
            upd(state)
        except Exception:
            pass
    return state


def set_controls_paused(host: Any, paused: bool) -> dict[str, Any]:
    """Set per-fleet pause state in memory, update Setup UI, and notify hub."""
    val = bool(paused)
    host._hub_fleet_controls_paused = val
    state = get_controls_state(host)
    push_controls_async(host, paused=val, mode=state["mode"])
    tab_host = getattr(host, "_hub_tab_host", None)
    upd = getattr(tab_host, "update_fleet_controls", None)
    if callable(upd):
        try:
            upd(state)
        except Exception:
            pass
    if val:
        show_activity(host, "Co-FC controls paused for this fleet.", show_pause_link=False)
    else:
        show_activity(host, "", show_pause_link=False)
    return state


def show_activity(
    host: Any,
    text: str,
    *,
    show_pause_link: bool = False,
    auto_clear_ms: int = ACTIVITY_AUTO_CLEAR_MS,
) -> None:
    """Write a short status/activity line into ``_role_cofc_activity_lbl``."""
    fn = getattr(host, "_hub_set_role_cofc_activity", None)
    if not callable(fn):
        return
    try:
        fn(text, show_pause_link=show_pause_link, auto_clear_ms=auto_clear_ms)
    except TypeError:
        try:
            fn(text)
        except Exception:
            pass
    except Exception:
        log.debug("[fleet-controls] activity label update failed", exc_info=True)


def _mirror_controls(host: Any, snap: dict[str, Any], mv: Any) -> dict[str, Any]:
    fv = hub_protocol.sanitize_fleet_view_summary(snap.get("fleet_view"))
    if fv is not None:
        return fv["controls"]
    return hub_protocol.sanitize_fleet_controls(getattr(mv, "controls", None))


def _actor_kind_for_room(room: dict[str, Any]) -> str:
    if room.get("is_cofc_secret"):
        return "room_secret"
    if room.get("is_cofc_session"):
        return "list_cofc"
    return "org_key"


def may_control_fleet(host: Any) -> tuple[bool, str]:
    """Return ``(allowed, reason_if_denied)`` for the mirrored Co-FC fleet."""
    if getattr(host, "_fleet_view_source", "") != "mirror":
        return False, "Not viewing a mirrored fleet."
    if fleet_view_wiring.has_own_boss_fleet(host):
        return False, "You are boss of your own fleet."
    mv = getattr(host, "_fleet_view_mirrored", None)
    if mv is None or not getattr(mv, "eve_fleet_id", None):
        return False, "Waiting for fleet data."
    room = getattr(host, "_hub_room", None)
    if not isinstance(room, dict) or not room.get("room_id"):
        return False, "Not connected to a hub room."
    snap = getattr(host, "_hub_latest_snapshot", None)
    if not isinstance(snap, dict):
        return False, "Waiting for hub status."
    feats = snap.get("features")
    if not isinstance(feats, (list, tuple, set, frozenset)) or "fleet_commands" not in feats:
        return False, "The hub or FC does not support Co-FC fleet controls."
    if snap.get("fleet_ended") is True:
        return False, "The fleet has ended."

    age_s = fleet_view_wiring._current_mirror_age_s(host)
    if age_s is None:
        age_s = getattr(mv, "age_s", None)
    if age_s is None or age_s > hub_protocol.FLEET_CMD_DATA_MAX_AGE_S:
        return False, "The fleet data is too old."

    controls = _mirror_controls(host, snap, mv)
    fc_name = str(getattr(mv, "fc_character", "") or "").strip() or "The FC"
    if bool(controls.get("paused", False)):
        return False, f"{fc_name} paused Co-FC controls"

    mode = str(controls.get("mode") or "nobody").strip().lower()
    actor_kind = _actor_kind_for_room(room)
    if mode == "nobody":
        return False, "Co-FC controls are turned off by the FC."
    if mode == "keys" and actor_kind == "room_secret":
        return False, "Needs your own FC key"
    if mode in ("keys", "all") and actor_kind in ("org_key", "list_cofc", "room_secret"):
        return True, ""
    return False, "Co-FC controls are turned off by the FC."


def _pending_map(host: Any) -> dict[str, tuple[str, Callable[[bool, dict[str, Any]], None] | None]]:
    m = getattr(host, "_hub_pending_fleet_cmds", None)
    if not isinstance(m, dict):
        m = {}
        host._hub_pending_fleet_cmds = m
    return m


def _post_ui(host: Any, fn: Callable[..., Any], *args: Any) -> None:
    poster = getattr(host, "_post_ui", None)
    if callable(poster):
        poster(fn, *args)
    else:
        fn(*args)


def send_fleet_command_async(
    host: Any,
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    on_done: Callable[[bool, dict[str, Any]], None] | None = None,
    success_text: str = "",
    expected_room_id: str | None = None,
    expected_fleet_id: int | None = None,
) -> str | None:
    """Validate eligibility and send a Co-FC fleet command off the Tk thread."""
    allowed, why = may_control_fleet(host)
    if not allowed:
        show_activity(host, why)
        if on_done is not None:
            on_done(False, {"ok": False, "running": False, "reason": why})
        return None
    room = getattr(host, "_hub_room", None) or {}
    rid = str(room.get("room_id") or "").strip()
    mv = getattr(host, "_fleet_view_mirrored", None)
    fleet_id = getattr(mv, "eve_fleet_id", None)
    client = getattr(host, "_hub_client", None)
    if not rid or not fleet_id or client is None:
        msg = "Not connected to a hub room."
        show_activity(host, msg)
        if on_done is not None:
            on_done(False, {"ok": False, "running": False, "reason": msg})
        return None
    if (expected_room_id is not None and rid != str(expected_room_id)) or (
        expected_fleet_id is not None and int(fleet_id) != int(expected_fleet_id)
    ):
        msg = "The fleet has changed."
        show_activity(host, msg)
        if on_done is not None:
            on_done(False, {"ok": False, "running": False, "reason": msg})
        return None

    cmd_id = f"fc_{uuid.uuid4().hex[:16]}"
    body: dict[str, Any] = {
        "cmd_id": cmd_id,
        "fleet_id": int(fleet_id),
        "action": str(action),
    }
    if payload:
        body.update(payload)
    tok = str(getattr(host, "_hub_room_token_override", "") or "")
    pending = _pending_map(host)
    pending[cmd_id] = (action, on_done, success_text)  # type: ignore[assignment]

    def _finish(ok_http: bool, resp: dict[str, Any]) -> None:
        if resp.get("running") is True:
            if cmd_id in _pending_map(host):
                show_activity(host, "Running in the FC's FCTool...")
            return
        entry = _pending_map(host).pop(cmd_id, None)
        cb = entry[1] if isinstance(entry, tuple) and len(entry) >= 2 else on_done
        ok_msg = entry[2] if isinstance(entry, tuple) and len(entry) >= 3 else success_text
        ok = bool(ok_http and resp.get("ok"))
        reason = str(resp.get("reason") or resp.get("error") or "").strip()
        if ok:
            show_activity(host, ok_msg or reason)
        elif reason:
            show_activity(host, reason)
        if cb is not None:
            try:
                cb(ok, resp)
            except Exception:
                log.debug("[fleet-controls] command callback failed", exc_info=True)

    def _work() -> None:
        ok_http = False
        resp: dict[str, Any] = {}
        try:
            ok_http, resp = client.send_fleet_command(rid, body, token_override=tok)
        except Exception as exc:
            log.debug("[fleet-controls] send_fleet_command failed: %s", exc)
            resp = {"ok": False, "running": False, "reason": "The FC's FCTool did not answer."}
        _post_ui(host, _finish, ok_http, dict(resp or {}))

    threading.Thread(target=_work, daemon=True, name="hub-fleet-cmd-send").start()
    return cmd_id


def on_fleet_command_done(host: Any, ev: dict[str, Any]) -> None:
    """Resolve a previously ``running: True`` command from SSE ``fleet_command_done``."""
    if not isinstance(ev, dict):
        return
    cmd_id = str(ev.get("cmd_id") or "").strip()
    if not cmd_id:
        return
    _resolve_cmd_waiter(host, cmd_id, ev)
    entry = _pending_map(host).pop(cmd_id, None)
    ok = bool(ev.get("ok"))
    reason = str(ev.get("reason") or "").strip()
    if ok:
        ok_msg = entry[2] if isinstance(entry, tuple) and len(entry) >= 3 else ""
        show_activity(host, ok_msg or reason)
    elif reason:
        show_activity(host, reason)
    cb = entry[1] if isinstance(entry, tuple) and len(entry) >= 2 else None
    if cb is not None:
        try:
            cb(ok, ev)
        except Exception:
            log.debug("[fleet-controls] done callback failed", exc_info=True)


# ── Mirrored doctrine combobox ──────────────────────────────────────────────


def sync_mirrored_doctrine_combo(host: Any) -> None:
    """Show the FC's doctrine list and selection without touching local config."""
    if getattr(host, "_fleet_view_source", "") != "mirror":
        return
    mv = getattr(host, "_fleet_view_mirrored", None)
    combo = getattr(host, "_fleet_doctrine_combo", None)
    var = getattr(host, "_fleet_doctrine_var", None)
    if mv is None or combo is None or var is None:
        return
    names = [str(d.get("name") or "") for d in (getattr(mv, "doctrines", None) or ()) if isinstance(d, dict) and d.get("name")]
    active_doc = getattr(mv, "active_doctrine", None)
    active_name = str(active_doc.get("name") or "") if isinstance(active_doc, dict) else ""
    if active_name and active_name not in names:
        names.append(active_name)
    display_name = active_name
    pend = getattr(host, "_mirrored_pending_doctrine", None)
    if (
        isinstance(pend, tuple)
        and len(pend) >= 3
        and (pend[0], pend[1]) == (getattr(mv, "view_id", ""), getattr(mv, "rev", 0))
        and pend[2] in names
    ):
        if len(pend) >= 4 and (time.monotonic() - float(pend[3])) > 30.0:
            host._mirrored_pending_doctrine = None
        else:
            display_name = pend[2]
    allowed, _why = may_control_fleet(host)
    try:
        combo["values"] = [""] + names
        var.set(display_name)
        combo.config(state=("readonly" if allowed else "disabled"))
    except Exception:
        pass


def restore_own_doctrine_combo(host: Any) -> None:
    """Restore the user's own doctrine list and saved selection after leaving mirror."""
    combo = getattr(host, "_fleet_doctrine_combo", None)
    var = getattr(host, "_fleet_doctrine_var", None)
    if combo is not None:
        try:
            combo.config(state="readonly")
        except Exception:
            pass
    ref = getattr(host, "_refresh_fleet_doctrine_combo", None)
    if callable(ref):
        try:
            ref()
        except Exception:
            pass
    if var is not None:
        cfg = getattr(host, "config", None)
        saved = ""
        if isinstance(cfg, dict) and isinstance(cfg.get("fleet"), dict):
            saved = str(cfg["fleet"].get("active_doctrine") or "")
        try:
            var.set(saved)
        except Exception:
            pass


def on_mirrored_doctrine_selected(host: Any) -> None:
    """Send ``set_doctrine`` to the FC without saving local config."""
    mv = getattr(host, "_fleet_view_mirrored", None)
    var = getattr(host, "_fleet_doctrine_var", None)
    if mv is None or var is None:
        return
    active_doc = getattr(mv, "active_doctrine", None)
    prev_name = str(active_doc.get("name") or "") if isinstance(active_doc, dict) else ""
    chosen_name = str(var.get() or "")
    allowed, why = may_control_fleet(host)
    if not allowed:
        try:
            var.set(prev_name)
        except Exception:
            pass
        show_activity(host, why)
        return
    target_id = ""
    for d in getattr(mv, "doctrines", None) or ():
        if isinstance(d, dict) and str(d.get("name") or "") == chosen_name:
            target_id = str(d.get("id") or "").strip()
            break
    if not target_id:
        try:
            var.set(prev_name)
        except Exception:
            pass
        return

    exp_room = str((getattr(host, "_hub_room", None) or {}).get("room_id") or "").strip() or None
    exp_fleet = getattr(mv, "eve_fleet_id", None)
    cur_key = (getattr(mv, "view_id", ""), getattr(mv, "rev", 0))
    host._mirrored_pending_doctrine = (cur_key[0], cur_key[1], chosen_name, time.monotonic())

    def _done(ok: bool, _resp: dict[str, Any]) -> None:
        if not ok:
            host._mirrored_pending_doctrine = None
            if getattr(host, "_fleet_view_source", "") == "mirror":
                cur_mv = getattr(host, "_fleet_view_mirrored", None)
                cur_doc = getattr(cur_mv, "active_doctrine", None) if cur_mv is not None else None
                cur_name = str(cur_doc.get("name") or "") if isinstance(cur_doc, dict) else ""
                try:
                    var.set(cur_name)
                except Exception:
                    pass

    send_fleet_command_async(
        host,
        "set_doctrine",
        {"doctrine_id": target_id},
        on_done=_done,
        expected_room_id=exp_room,
        expected_fleet_id=exp_fleet,
    )


# ── Mirrored MOTD ───────────────────────────────────────────────────────────


def sync_motd_button(host: Any) -> None:
    """Keep Set as fleet MOTD clickable while mirrored so refusals explain why."""
    btn = getattr(host, "_motd_set_btn", None)
    if btn is None:
        return
    is_boss = bool(getattr(host, "_motd_is_boss", False))
    is_mirror = getattr(host, "_fleet_view_source", "") == "mirror"
    try:
        btn.config(state=(tk.NORMAL if (is_boss or is_mirror) else tk.DISABLED))
    except Exception:
        pass


def handle_mirrored_set_motd(
    host: Any, *, on_done: Callable[[bool], None] | None = None
) -> bool:
    """Confirm once and relay ``set_motd`` to the boss FC's fleet."""
    root = getattr(host, "root", None)
    status_lbl = getattr(host, "_motd_fleet_status", None)

    def _set_status(text: str, color: str) -> None:
        if status_lbl is not None:
            try:
                status_lbl.config(text=text, fg=color)
            except Exception:
                pass

    allowed, why = may_control_fleet(host)
    if not allowed:
        _set_status(why, ui_theme.FG_YELLOW)
        show_activity(host, why)
        return False

    mv = getattr(host, "_fleet_view_mirrored", None)
    exp_room = str((getattr(host, "_hub_room", None) or {}).get("room_id") or "").strip() or None
    exp_fleet = getattr(mv, "eve_fleet_id", None)
    fc_name = str(getattr(mv, "fc_character", "") or "").strip() or "the FC"
    markup, _compacted = host._motd_output_markup()
    import motd_builder

    length = motd_builder.estimate_length(markup)
    budget = host._motd_budget()
    if length >= budget:
        if not messagebox.askyesno(
            "Over budget",
            f"This MOTD is {length} chars (budget {budget}). The server may truncate it. Set it anyway?",
            parent=root,
        ):
            return False

    if not messagebox.askyesno(
        "Set as fleet MOTD",
        f"Set the MOTD of {fc_name}'s fleet?",
        parent=root,
    ):
        return False

    _set_status("Sending MOTD to FC...", ui_theme.FG_ACCENT)

    def _done(ok: bool, resp: dict[str, Any]) -> None:
        if ok:
            _set_status("MOTD sent to fleet.", ui_theme.FG_GREEN)
        else:
            why_fail = str(resp.get("reason") or resp.get("error") or "Failed to set MOTD.")
            _set_status(why_fail, ui_theme.FG_RED)
        if on_done is not None:
            try:
                on_done(bool(ok))
            except Exception:
                pass

    cmd_id = send_fleet_command_async(
        host,
        "set_motd",
        {"motd": markup},
        on_done=_done,
        success_text="MOTD updated.",
        expected_room_id=exp_room,
        expected_fleet_id=exp_fleet,
    )
    return cmd_id is not None


# ── Mirrored Kick Pods ──────────────────────────────────────────────────────


def handle_mirrored_kick_pods(host: Any) -> None:
    """Confirm and relay ``kick_pods`` using the mirrored roster's capsules."""
    allowed, why = may_control_fleet(host)
    if not allowed:
        show_activity(host, why)
        modal = getattr(host, "_themed_modal", None)
        if callable(modal):
            modal(
                "Kick Pods",
                why,
                buttons=[("OK", "Dark.TButton", None)],
                accent=ui_theme.FG_YELLOW,
            )
        return

    mv = getattr(host, "_fleet_view_mirrored", None)
    exp_room = str((getattr(host, "_hub_room", None) or {}).get("room_id") or "").strip() or None
    exp_fleet = getattr(mv, "eve_fleet_id", None)
    members = list(getattr(mv, "members", None) or ())
    import ship_classes
    from zkill_monitor import resolve_name

    pod_id_set = kick_pods.pod_ids(members, ship_classes.CAPSULE_TYPE_IDS, None)
    pods = [
        (int(m["character_id"]), resolve_name(int(m["character_id"]), "character") or str(m["character_id"]))
        for m in members
        if m.get("character_id") in pod_id_set
    ]
    modal = getattr(host, "_themed_modal", None)
    if not pods:
        if callable(modal):
            modal(
                "Kick Pods",
                "No one in the fleet is in a pod.",
                buttons=[("OK", "Dark.TButton", None)],
                accent=ui_theme.FG_ACCENT,
            )
        return
    if callable(modal):
        confirmed = modal(
            "Kick Pods",
            f"Kick {len(pods)} pilot(s) currently in a Capsule from the fleet?\n"
            "This cannot be undone.",
            detail_items=[n for _cid, n in pods],
            buttons=[(f"Kick {len(pods)} Pods", "Red.TButton", True), ("Cancel", "Dark.TButton", False)],
            accent=ui_theme.FG_RED,
        )
        if not confirmed:
            return

    def _done(ok: bool, resp: dict[str, Any]) -> None:
        if not callable(modal):
            return
        reason = str(resp.get("reason") or resp.get("error") or "").strip()
        if ok:
            modal(
                "Kick Pods",
                reason or "Kick pods completed.",
                buttons=[("OK", "Dark.TButton", None)],
                accent=ui_theme.FG_GREEN,
            )
        else:
            modal(
                "Kick Pods",
                reason or "Could not kick pods.",
                buttons=[("OK", "Dark.TButton", None)],
                accent=ui_theme.FG_YELLOW,
            )

    send_fleet_command_async(
        host,
        "kick_pods",
        {"character_ids": [cid for cid, _n in pods]},
        on_done=_done,
        expected_room_id=exp_room,
        expected_fleet_id=exp_fleet,
    )


# ── Unified pilot right-click menu (FC and Co-FC with control) ──────────────


def _own_char_ids(host: Any) -> set[int]:
    fn = getattr(host, "_hub_own_char_ids", None)
    if callable(fn):
        try:
            return {int(x) for x in (fn() or ()) if x}
        except Exception:
            pass
    ids: set[int] = set()
    for acct in getattr(host, "esi_accounts", None) or ():
        cid = getattr(acct, "character_id", None)
        if isinstance(cid, int) and not isinstance(cid, bool) and cid > 0:
            ids.add(cid)
    for attr in ("esi_auth", "_hub_boss_auth"):
        acct = getattr(host, attr, None)
        cid = getattr(acct, "character_id", None)
        if isinstance(cid, int) and not isinstance(cid, bool) and cid > 0:
            ids.add(cid)
    return ids


def _populate_move_submenu(
    move_menu: tk.Menu,
    wings: list[dict[str, Any]],
    on_pick: Callable[[int, int], None],
) -> None:
    added = 0
    for w in wings or ():
        if not isinstance(w, dict):
            continue
        wid = w.get("id")
        if not isinstance(wid, int) or wid <= 0:
            continue
        wname = str(w.get("name") or f"Wing {wid}")
        squads = [s for s in (w.get("squads") or ()) if isinstance(s, dict) and isinstance(s.get("id"), int) and s["id"] > 0]
        if not squads:
            continue
        wmenu = tk.Menu(
            move_menu,
            tearoff=0,
            bg=ui_theme.BG_PANEL,
            fg=ui_theme.FG_TEXT,
            activebackground=ui_theme.FG_ACCENT,
            activeforeground=ui_theme.BG_DARK,
        )
        for sq in squads:
            sid = int(sq["id"])
            sname = str(sq.get("name") or f"Squad {sid}")
            wmenu.add_command(
                label=sname,
                command=lambda _wid=wid, _sid=sid: on_pick(_wid, _sid),
            )
            added += 1
        move_menu.add_cascade(label=wname, menu=wmenu)
    if added == 0:
        move_menu.add_command(label="(no squads)", state=tk.DISABLED)


def _post_pilot_menu(
    host: Any,
    parent_widget: Any,
    x_root: int,
    y_root: int,
    wings: list[dict[str, Any]],
    *,
    on_move: Callable[[int, int], None],
    on_kick: Callable[[], None],
) -> tk.Menu:
    menu = tk.Menu(
        parent_widget,
        tearoff=0,
        bg=ui_theme.BG_PANEL,
        fg=ui_theme.FG_TEXT,
        activebackground=ui_theme.FG_ACCENT,
        activeforeground=ui_theme.BG_DARK,
    )
    move_menu = tk.Menu(
        menu,
        tearoff=0,
        bg=ui_theme.BG_PANEL,
        fg=ui_theme.FG_TEXT,
        activebackground=ui_theme.FG_ACCENT,
        activeforeground=ui_theme.BG_DARK,
    )
    _populate_move_submenu(move_menu, wings, on_move)
    menu.add_cascade(label="Move to squad", menu=move_menu)
    menu.add_command(label="Kick from fleet…", command=on_kick)
    poster = getattr(host, "_post_menu", None)
    if callable(poster):
        poster(menu, x_root, y_root)
    return menu


def _confirm_kick_pilot(host: Any, char_name: str) -> bool:
    modal = getattr(host, "_themed_modal", None)
    if not callable(modal):
        return False
    return bool(
        modal(
            "Kick from fleet",
            f"Kick {char_name} from the fleet?\nThis cannot be undone.",
            buttons=[("Kick", "Red.TButton", True), ("Cancel", "Dark.TButton", False)],
            accent=ui_theme.FG_RED,
        )
    )


def on_pilot_right_click(
    host: Any,
    event: Any,
    char_id: int | str | None,
    char_name: str,
) -> tk.Menu | None:
    """Open the unified pilot context menu for boss FC or Co-FC with control.

    Returns the created ``tk.Menu`` when posted synchronously, else ``None``.
    """
    try:
        cid = int(char_id or 0)
    except (TypeError, ValueError):
        return None
    if cid <= 0:
        return None
    label = str(char_name or "").strip() or str(cid)
    parent = getattr(host, "root", None) or getattr(event, "widget", None)
    x_root = int(getattr(event, "x_root", 0) or 0)
    y_root = int(getattr(event, "y_root", 0) or 0)

    # Case 1: Co-FC viewing mirrored fleet (do NOT open menu without control right).
    if getattr(host, "_fleet_view_source", "") == "mirror" and not fleet_view_wiring.has_own_boss_fleet(host):
        allowed, _why = may_control_fleet(host)
        if not allowed:
            return None
        mv = getattr(host, "_fleet_view_mirrored", None)
        exp_room = str((getattr(host, "_hub_room", None) or {}).get("room_id") or "").strip() or None
        exp_fleet = getattr(mv, "eve_fleet_id", None)
        wings = list(getattr(mv, "wings", None) or ())

        def _mirror_move(wid: int, sid: int) -> None:
            send_fleet_command_async(
                host,
                "move_member",
                {
                    "character_id": cid,
                    "role": "squad_member",
                    "wing_id": int(wid),
                    "squad_id": int(sid),
                },
                success_text=f"Moved {label}.",
                expected_room_id=exp_room,
                expected_fleet_id=exp_fleet,
            )

        def _mirror_kick() -> None:
            if not _confirm_kick_pilot(host, label):
                return
            send_fleet_command_async(
                host,
                "kick_member",
                {"character_id": cid},
                success_text=f"Kicked {label}.",
                expected_room_id=exp_room,
                expected_fleet_id=exp_fleet,
            )

        return _post_pilot_menu(
            host, parent, x_root, y_root, wings,
            on_move=_mirror_move, on_kick=_mirror_kick,
        )

    # Case 2: Own boss fleet (works identically even when Hub is OFF).
    fleet_id = getattr(host, "_last_polled_fleet_id", None)
    is_boss = bool(getattr(host, "_last_polled_fleet_is_boss", False))
    if not fleet_id or not is_boss:
        return None
    auth = getattr(host, "esi_auth", None)
    if auth is None or not getattr(auth, "is_authenticated", False):
        return None
    fid_int = int(fleet_id)

    def _own_move(wid: int, sid: int) -> None:
        def _work() -> None:
            import fleet_esi

            try:
                session = fleet_esi.AuthEsiSession(auth)
                fleet_esi.move_member(
                    session, fid_int, cid,
                    wing_id=int(wid), squad_id=int(sid), role="squad_member",
                )
            except Exception as exc:
                msg = getattr(exc, "detail", "") or str(exc) or "Could not move pilot."
                _post_ui(host, show_activity, host, f"Move failed: {msg}")

        threading.Thread(target=_work, daemon=True, name="fleet-own-move").start()

    def _own_kick() -> None:
        if cid in _own_char_ids(host):
            modal = getattr(host, "_themed_modal", None)
            if callable(modal):
                modal(
                    "Kick from fleet",
                    "Cannot kick the fleet boss or your own characters.",
                    buttons=[("OK", "Dark.TButton", None)],
                    accent=ui_theme.FG_YELLOW,
                )
            return
        if not _confirm_kick_pilot(host, label):
            return

        def _work() -> None:
            import fleet_esi

            try:
                session = fleet_esi.AuthEsiSession(auth)
                fleet_esi._call(
                    session, "DELETE", f"/fleets/{fid_int}/members/{cid}/", expect=(204,)
                )
            except Exception as exc:
                msg = getattr(exc, "detail", "") or str(exc) or "Could not kick pilot."
                _post_ui(host, show_activity, host, f"Kick failed: {msg}")

        threading.Thread(target=_work, daemon=True, name="fleet-own-kick").start()

    now = time.monotonic()
    cached = getattr(host, "_own_fleet_wings_cache", None)
    if isinstance(cached, tuple) and len(cached) == 3 and cached[0] == fid_int and (now - cached[1]) < OWN_WINGS_CACHE_TTL_S and isinstance(cached[2], list):
        return _post_pilot_menu(
            host, parent, x_root, y_root, cached[2],
            on_move=_own_move, on_kick=_own_kick,
        )

    def _fetch_wings() -> None:
        import fleet_esi

        wings_out: list[dict[str, Any]] = []
        try:
            session = fleet_esi.AuthEsiSession(auth)
            raw = fleet_esi.get_wings(session, fid_int)
            if isinstance(raw, list):
                wings_out = raw
                host._own_fleet_wings_cache = (fid_int, time.monotonic(), wings_out)
        except Exception as exc:
            log.debug("[fleet-controls] own wings fetch failed: %s", exc)
        _post_ui(
            host,
            lambda: _post_pilot_menu(
                host, parent, x_root, y_root, wings_out,
                on_move=_own_move, on_kick=_own_kick,
            ),
        )

    threading.Thread(target=_fetch_wings, daemon=True, name="fleet-own-wings").start()
    return None


# ── Co-FC Fleet Templates relay wiring (Part C) ─────────────────────────────


def _cmd_waiters(host: Any) -> dict[str, tuple[threading.Event, list[dict[str, Any]]]]:
    lock = getattr(host, "_hub_cmd_waiters_lock", None)
    if lock is None:
        lock = threading.Lock()
        host._hub_cmd_waiters_lock = lock
    with lock:
        m = getattr(host, "_hub_cmd_waiters", None)
        if not isinstance(m, dict):
            m = {}
            host._hub_cmd_waiters = m
        return m


def _register_cmd_waiter(host: Any, cmd_id: str) -> threading.Event:
    lock = getattr(host, "_hub_cmd_waiters_lock", None)
    if lock is None:
        lock = threading.Lock()
        host._hub_cmd_waiters_lock = lock
    waiters = _cmd_waiters(host)
    ev = threading.Event()
    with lock:
        waiters[cmd_id] = (ev, [])
    return ev


def _wait_cmd_done(host: Any, cmd_id: str, timeout_s: float) -> dict[str, Any] | None:
    lock = getattr(host, "_hub_cmd_waiters_lock", None)
    if lock is None:
        return None
    with lock:
        pair = getattr(host, "_hub_cmd_waiters", {}).get(cmd_id)
    if pair is None:
        return None
    ev, box = pair
    ev.wait(max(0.0, float(timeout_s)))
    with lock:
        getattr(host, "_hub_cmd_waiters", {}).pop(cmd_id, None)
    return box[0] if box else None


def _resolve_cmd_waiter(host: Any, cmd_id: str, payload: dict[str, Any]) -> None:
    lock = getattr(host, "_hub_cmd_waiters_lock", None)
    if lock is None:
        return
    with lock:
        pair = getattr(host, "_hub_cmd_waiters", {}).get(cmd_id)
        if pair is None:
            return
        ev, box = pair
        if not box:
            box.append(dict(payload))
        ev.set()


def get_fleet_templates_info(host: Any) -> dict[str, Any] | None:
    """Return ``FleetTemplateWindow`` fleet info for a mirrored Co-FC view."""
    mv = getattr(host, "_fleet_view_mirrored", None)
    if mv is None:
        return None
    allowed, why = may_control_fleet(host)
    fid = getattr(mv, "eve_fleet_id", None)
    fc_name = str(getattr(mv, "fc_character", "") or "").strip()
    return {
        "fleet_id": fid,
        "is_boss": False,
        "may_control": bool(allowed),
        "is_mirror": True,
        "fc_character": fc_name,
        "deny_reason": why,
    }


def _latest_mirror_for_fleet(host: Any, fleet_id: int) -> Any:
    cur = getattr(host, "_fleet_view_mirrored", None)
    rel = getattr(host, "_relay_latest_mirror_view", None)
    cur_ok = cur is not None and getattr(cur, "eve_fleet_id", None) == fleet_id
    rel_ok = rel is not None and getattr(rel, "eve_fleet_id", None) == fleet_id
    if cur_ok and rel_ok:
        cur_vid = str(getattr(cur, "view_id", "") or "")
        rel_vid = str(getattr(rel, "view_id", "") or "")
        if cur_vid != rel_vid:
            return cur
        cur_rev = getattr(cur, "rev", 0)
        rel_rev = getattr(rel, "rev", 0)
        cur_rev_i = int(cur_rev) if isinstance(cur_rev, int) and not isinstance(cur_rev, bool) else 0
        rel_rev_i = int(rel_rev) if isinstance(rel_rev, int) and not isinstance(rel_rev, bool) else 0
        return rel if rel_rev_i >= cur_rev_i else cur
    if cur_ok:
        return cur
    if rel_ok:
        return rel
    return None


def get_fleet_templates_session(host: Any) -> Any:
    """Return a cached ``RelayFleetSession`` for the active mirrored fleet."""
    allowed, _why = may_control_fleet(host)
    if not allowed:
        return None
    room = getattr(host, "_hub_room", None) or {}
    rid = str(room.get("room_id") or "").strip()
    mv = getattr(host, "_fleet_view_mirrored", None)
    fid = getattr(mv, "eve_fleet_id", None)
    client = getattr(host, "_hub_client", None)
    if not rid or not fid or client is None:
        return None
    fid_int = int(fid)
    key = (rid, fid_int)
    cached = getattr(host, "_relay_fleet_session", None)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == key:
        return cached[1]

    import fleet_relay_session

    def _send(body: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        cmd_id = str(body.get("cmd_id") or "").strip()
        if cmd_id:
            _register_cmd_waiter(host, cmd_id)
        tok = str(getattr(host, "_hub_room_token_override", "") or "")
        ok_http, resp = client.send_fleet_command(rid, body, token_override=tok)
        if isinstance(resp, dict) and resp.get("running") is not True and cmd_id:
            lock = getattr(host, "_hub_cmd_waiters_lock", None)
            if lock is not None:
                with lock:
                    getattr(host, "_hub_cmd_waiters", {}).pop(cmd_id, None)
        return ok_http, resp

    def _fetch_mirror() -> Any:
        tok = str(getattr(host, "_hub_room_token_override", "") or "")
        cat = getattr(host, "type_catalog", None)
        raw = client.get_fleet_view(rid, token_override=tok)
        view = fleet_view_wiring.prime_and_resolve_view_names_worker(raw, type_catalog=cat)
        if getattr(view, "eve_fleet_id", None) == fid_int:
            prev = getattr(host, "_fleet_view_mirrored", None)
            prev_key = (
                (str(getattr(prev, "view_id", "") or ""), int(getattr(prev, "rev", 0) or 0))
                if prev is not None and getattr(prev, "eve_fleet_id", None) == fid_int
                else None
            )
            new_key = (str(getattr(view, "view_id", "") or ""), int(getattr(view, "rev", 0) or 0))
            host._relay_latest_mirror_view = view
            if new_key != prev_key:
                _post_ui(host, fleet_view_wiring.apply_mirrored_view, host, view, rid)
        return view

    sess = fleet_relay_session.RelayFleetSession(
        fleet_id=fid_int,
        get_mirror_fn=lambda: _latest_mirror_for_fleet(host, fid_int),
        send_command_fn=_send,
        wait_done_fn=lambda cid, timeout_s: _wait_cmd_done(host, cid, timeout_s),
        fetch_mirror_fn=_fetch_mirror,
    )
    host._relay_fleet_session = (key, sess)
    return sess
