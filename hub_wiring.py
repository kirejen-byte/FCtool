"""FCTool FC-side Hub integration mixin (``HubWiringMixin``).

Inherited by ``FCToolGUI`` as its 6th base class. Never imports ``fc_gui``.
Follows ``overview_scan_wiring.py``'s config rule: ``config["hub"]`` is NOT
seeded into ``default_config.DEFAULT_CONFIG`` (whose top-level key set is
pinned by release gates); it is read through ``self.config`` per call and
normalized per key here.
"""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any

import app_path
import dpapi_helper
import hub_client
import hub_toasts
import intel_episodes as ie
import intel_stream
from ui_theme import FG_ACCENT, FG_DIM, FG_GREEN, FG_ORANGE, FG_RED, FG_YELLOW

log = logging.getLogger(__name__)

CONFIG_KEY = "hub"
HUB_EPISODES_FILE = "hub_episodes.json"
MAX_HUB_EPISODES = 15
_MAX_SAVED_FC_CODES = 25
DEFAULTS: dict[str, Any] = {
    "url": "",
    "fc_api_key": "",
    "motd_prefix": "MC",
    "auto_create_room": True,
    "auto_embed_motd": True,
    "toasts_enabled": False,
}


def _hub_episode_from_wire(ep_data: dict[str, Any]) -> ie.Episode:
    """Convert a wire ``scout_episode`` dict into an ``intel_episodes.Episode``."""
    scout = str(ep_data.get("scout") or "Scout").strip()
    orig_source = str(ep_data.get("source") or "").strip()
    source_parts = [f"[HUB] {scout}"]
    if orig_source:
        source_parts.append(orig_source)
    if ep_data.get("system"):
        source_parts.append(str(ep_data["system"]))
    ep_id = str(ep_data.get("id") or f"hub_{int(time.time() * 1000)}")[:64]
    created = float(ep_data.get("created") or time.time())
    pilots: list[ie.EpisodePilot] = []
    for p in ep_data.get("pilots") or ():
        if not isinstance(p, dict):
            continue
        pilots.append(ie.EpisodePilot(
            name=str(p.get("name") or ""),
            ship=str(p.get("ship") or ""),
            ship_type_id=int(p.get("ship_type_id") or 0),
            group=str(p.get("group") or ""),
            char_id=int(p.get("char_id") or 0),
            # R12: Never trust a scout-claimed standing from the wire.
            standing="",
            distance=str(p.get("distance") or ""),
            uncertain=bool(p.get("uncertain", False)),
        ))
    unnamed = [str(u) for u in (ep_data.get("unnamed") or ()) if u]
    return ie.Episode(
        id=ep_id,
        created=created,
        source=" - ".join(source_parts),
        captures=int(ep_data.get("captures") or 0),
        pilots=pilots,
        unnamed=unnamed,
        status="ready",
        note=str(ep_data.get("note") or ""),
    )


class HubWiringMixin:
    """FC-side FCToolHub integration attached to ``FCToolGUI``."""

    def _hub_init(self) -> None:
        self._hub_client = hub_client.HubClient()
        self._hub_toasts = hub_toasts.HubToastEngine(enabled=False)
        self._hub_room: dict[str, Any] | None = None
        self._hub_room_token_override: str = ""
        self._hub_latest_snapshot: dict[str, Any] | None = None
        self._hub_snapshot_at: float | None = None
        self._hub_panel = None
        self._hub_state: str = "idle"
        self._hub_auto_fleet_id: int | None = None
        self._hub_auto_retry_after: float = 0.0
        self._hub_auto_inflight: bool = False
        self._hub_roster_inflight = False
        self._hub_seen_episode_ids: OrderedDict[str, None] = OrderedDict()
        self._hub_my_fc_id: str = ""
        self._hub_closed_fleet_ids: set[int] = set()
        self._hub_last_roster_fleet_id: int | None = None
        self._hub_last_enriched_members: list[dict[str, Any]] = []
        self._hub_enrich_q: queue.Queue = queue.Queue(maxsize=32)
        self._hub_enrich_worker_started = False
        self._hub_enrich_lock = threading.Lock()
        self._hub_recreate_after: float = 0.0
        self._hub_auth_failed: bool = False
        self._hub_episode_store: ie.EpisodeStore | None = None
        self._hub_saved_fc_codes: dict[str, str] = {}
        self._hub_roster_synced_once: bool = False
        self._hub_roster_sync_pending_motd: bool = False
        self._hub_pending_bind_fleet_id: int | None = None

    def _hub_cfg(self, create: bool = False) -> dict[str, Any]:
        if not create and CONFIG_KEY not in self.config:
            return dict(DEFAULTS)
        cfg = self.config.get(CONFIG_KEY)
        if not isinstance(cfg, dict):
            if not create:
                return dict(DEFAULTS)
            cfg = self.config[CONFIG_KEY] = {}
        if not create:
            out = dict(DEFAULTS)
            out.update(cfg)
            out.pop("fc_codes", None)
            out["fc_api_key"] = dpapi_helper.unprotect_secret(
                str(out.get("fc_api_key") or "")
            )
            return out
        for k, v in DEFAULTS.items():
            cfg.setdefault(k, v)
        return cfg

    def _hub_save_cfg(self, values: dict[str, Any]) -> None:
        cfg = self._hub_cfg(create=True)
        old_url = str(cfg.get("url") or "").strip()
        old_key = dpapi_helper.unprotect_secret(str(cfg.get("fc_api_key") or "")).strip()
        for k in DEFAULTS:
            if k == "fc_api_key":
                continue
            if k in values:
                cfg[k] = values[k]
        if "fc_api_key" in values:
            raw_key = str(values["fc_api_key"] or "").strip()
        else:
            raw_key = old_key
        new_url = str(cfg.get("url") or "").strip()
        cfg["fc_api_key"] = dpapi_helper.protect_secret(raw_key)
        prefix = "".join(
            ch for ch in str(cfg.get("motd_prefix") or "MC").strip().upper() if ch.isalnum()
        )[:8]
        cfg["motd_prefix"] = prefix or "MC"
        if new_url != old_url or raw_key != old_key:
            self._hub_auth_failed = False
        self._hub_toasts.set_enabled(bool(cfg.get("toasts_enabled", False)))
        self._hub_client.configure(new_url, raw_key)
        try:
            self._save_config()
        except Exception:
            log.warning("[hub] config save failed", exc_info=True)
        if self._hub_auth_failed:
            self._hub_set_badge("HUB: KEY", FG_RED)
        elif self._hub_room:
            code = str(self._hub_room.get("member_code") or "")
            self._hub_set_badge(f"HUB: {code}" if code else "HUB: ON", FG_GREEN)
        else:
            self._hub_set_badge("HUB: --", FG_DIM)
        self._hub_refresh_motd_preview()

    def _hub_save_fc_code(self, room_id: str, code: str) -> None:
        rid = str(room_id or "").strip()
        secret = str(code or "").strip()
        if not rid or not secret:
            return
        self._hub_saved_fc_codes[rid] = secret
        cfg = self._hub_cfg(create=True)
        codes = cfg.get("fc_codes")
        if not isinstance(codes, dict):
            codes = cfg["fc_codes"] = {}
        codes[rid] = dpapi_helper.protect_secret(secret)
        while len(codes) > _MAX_SAVED_FC_CODES:
            oldest = next(iter(codes))
            codes.pop(oldest, None)
        try:
            self._save_config()
        except Exception:
            log.warning("[hub] failed to persist encrypted fc_code", exc_info=True)

    def _hub_get_saved_fc_code(self, room_id: str) -> str:
        rid = str(room_id or "").strip()
        if not rid:
            return ""
        cached = self._hub_saved_fc_codes.get(rid)
        if cached:
            return cached
        cfg = self.config.get(CONFIG_KEY)
        if not isinstance(cfg, dict):
            return ""
        codes = cfg.get("fc_codes")
        if not isinstance(codes, dict):
            return ""
        stored = codes.get(rid)
        if not stored:
            return ""
        plain = dpapi_helper.unprotect_secret(str(stored))
        if plain:
            self._hub_saved_fc_codes[rid] = plain
        return plain

    def _hub_motd_code(self) -> str:
        """Discreet member code to append to MOTD, or ``""``."""
        if getattr(self, "_hub_auth_failed", False):
            return ""
        if getattr(self, "_hub_state", "") == "not_found":
            return ""
        if getattr(self, "_hub_roster_sync_pending_motd", False):
            return ""
        room = getattr(self, "_hub_room", None)
        if not room:
            return ""
        if not self._hub_cfg().get("auto_embed_motd", True):
            return ""
        return str(room.get("member_code") or "").strip().upper()

    def _hub_snapshot(self) -> dict[str, Any] | None:
        """Read-only seam for ``info_tiles.HudHost.hub_snapshot``."""
        snap = getattr(self, "_hub_latest_snapshot", None)
        if not isinstance(snap, dict):
            return None
        snap_at = getattr(self, "_hub_snapshot_at", None)
        age_s = 999.0 if snap_at is None else round(max(0.0, time.monotonic() - snap_at), 1)
        out = dict(snap)
        out["_stream_state"] = getattr(self, "_hub_state", "idle")
        out["_age_s"] = age_s
        return out

    def _hub_set_badge(self, text: str, color: str = FG_DIM) -> None:
        lbl = getattr(self, "_hub_status", None)
        if lbl is None:
            return
        try:
            cfg = self._hub_cfg(create=False)
            should_show = bool(self._hub_room) or bool(str(cfg.get("url") or "").strip())
            if should_show:
                lbl.configure(text=text, fg=color)
                if not lbl.winfo_manager():
                    import tkinter as tk
                    lbl.pack(side=tk.LEFT, padx=8)
            else:
                if lbl.winfo_manager():
                    lbl.pack_forget()
        except Exception:
            pass

    def _hub_refresh_motd_preview(self) -> None:
        fn = getattr(self, "_rebuild_motd_preview", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _hub_open_panel(self) -> None:
        from hub_telemetry_panel import HubPanelCallbacks, HubTelemetryPanel
        panel = getattr(self, "_hub_panel", None)
        if panel is not None and panel.exists():
            panel.bring_to_front()
            return

        def _copy(text: str) -> None:
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(text)
                self.root.update()
            except Exception:
                pass

        cbs = HubPanelCallbacks(
            get_cfg=lambda: dict(self._hub_cfg()),
            save_cfg=self._hub_save_cfg,
            start_room=lambda rid, tok: self._hub_start_or_join_room(
                eve_fleet_id=getattr(self, "_last_polled_fleet_id", None),
                room_id=rid,
                token_override=tok,
                _auto_created=False,
            ),
            close_room=self._hub_close_room,
            set_tidi=self._hub_set_tidi,
            toggle_mute=self._hub_toggle_mute,
            copy_text=_copy,
            on_close=lambda: setattr(self, "_hub_panel", None),
            get_toast_rule_count=lambda: len(self._hub_toasts.list_rules()),
            release_conflicts=self._hub_release_conflicts,
            rotate_secret=self._hub_rotate_secret,
            leave_room=self._hub_leave_room,
        )
        self._hub_panel = HubTelemetryPanel(self.root, cbs)
        if self._hub_room:
            self._hub_panel.update_room_meta(self._hub_room, self._hub_state)
        if self._hub_latest_snapshot:
            self._hub_panel.update_snapshot(self._hub_latest_snapshot)

    # -- room lifecycle -----------------------------------------------------

    def _hub_start_or_join_room(
        self,
        eve_fleet_id: int | None = None,
        room_id: str = "",
        token_override: str = "",
        _auto_created: bool = False,
    ) -> None:
        if not _auto_created and eve_fleet_id is not None:
            try:
                self._hub_closed_fleet_ids.discard(int(eve_fleet_id))
            except (TypeError, ValueError):
                pass
        cfg = self._hub_cfg()
        url = str(cfg.get("url") or "").strip()
        saved_tok = str(cfg.get("fc_api_key") or "").strip()
        using_room_secret = bool(room_id and str(token_override or "").strip())
        tok = str(token_override).strip() if using_room_secret else saved_tok
        if not url or not tok:
            self._hub_auto_inflight = False
            self._hub_set_badge("HUB: NO CFG", FG_ORANGE)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message("Set Hub URL and Org FC Key first.", FG_ORANGE)
            return
        if not hub_client.is_https_or_loopback(url):
            self._hub_room_error("Hub URL must use https:// (http:// allowed only for localhost)")
            return
        self._hub_client.configure(url, saved_tok)
        self._hub_toasts.set_enabled(bool(cfg.get("toasts_enabled", False)))
        fc_char = ""
        auth = getattr(self, "esi_auth", None)
        if auth is not None:
            fc_char = str(getattr(auth, "character_name", "") or "")
        prefix = "".join(
            ch for ch in str(cfg.get("motd_prefix") or "MC").strip().upper() if ch.isalnum()
        )[:8] or "MC"
        self._hub_set_badge("HUB: ...", FG_YELLOW)

        def _work() -> None:
            try:
                if room_id:
                    snap = self._hub_client.get_snapshot(room_id, token_override=tok)
                    meta = {
                        "room_id": snap.get("room_id", room_id),
                        "member_code": snap.get("member_code", ""),
                        "fc_code": None,
                        "eve_fleet_id": snap.get("eve_fleet_id"),
                        "owner_fc_id": str(snap.get("owner_fc_id") or ""),
                        "is_owner": snap.get("is_owner") if isinstance(snap.get("is_owner"), bool) else None,
                        "is_cofc_secret": using_room_secret,
                        "_auto_created": _auto_created,
                        "_created": False,
                    }
                    self._post_ui(self._hub_room_ready, meta, snap, tok)
                else:
                    res = self._hub_client.create_or_join_room(
                        eve_fleet_id=eve_fleet_id,
                        fc_character=fc_char,
                        motd_prefix=prefix,
                    )
                    meta = {
                        "room_id": res["room_id"],
                        "member_code": res.get("member_code", ""),
                        "fc_code": res.get("fc_code"),
                        "eve_fleet_id": res.get("eve_fleet_id"),
                        "owner_fc_id": str(res.get("owner_fc_id") or ""),
                        "is_owner": res.get("is_owner") if isinstance(res.get("is_owner"), bool) else None,
                        "is_cofc_secret": False,
                        "_auto_created": _auto_created,
                        "_created": bool(res.get("created")),
                    }
                    self._post_ui(self._hub_room_ready, meta, None, tok)
            except Exception as exc:
                self._post_ui(self._hub_room_error, str(exc), getattr(exc, "status", 0))

        threading.Thread(target=_work, daemon=True, name="hub-room-open").start()

    def _hub_room_ready(
        self, meta: dict[str, Any], initial_snap: dict[str, Any] | None, token: str
    ) -> None:
        self._hub_auto_inflight = False
        self._hub_auto_retry_after = 0.0

        # R6: If an auto-created room returns after the fleet changed or ended,
        # detach cleanly instead of attaching the stale room.
        if meta.get("_auto_created") and meta.get("eve_fleet_id") is not None:
            if hasattr(self, "_last_polled_fleet_id"):
                cur_fleet = getattr(self, "_last_polled_fleet_id")
            else:
                cur_fleet = getattr(self, "_hub_last_roster_fleet_id", None)
            try:
                stale = cur_fleet is None or int(cur_fleet) != int(meta["eve_fleet_id"])
            except (TypeError, ValueError):
                stale = True
            if stale:
                log.info(
                    "[hub] discarding stale auto-created room %s for fleet %s (current=%s)",
                    meta.get("room_id"), meta.get("eve_fleet_id"), cur_fleet,
                )
                self._hub_detach_room(mark_ended=False)
                cfg = self._hub_cfg()
                if (
                    cur_fleet is not None
                    and cfg.get("auto_create_room", True)
                    and int(cur_fleet) not in self._hub_closed_fleet_ids
                ):
                    self._hub_auto_inflight = True
                    self._hub_start_or_join_room(eve_fleet_id=int(cur_fleet), _auto_created=True)
                return

        rid = str(meta["room_id"])
        is_cofc = bool(meta.get("is_cofc_secret"))

        # R11: Persist new co-FC secret encrypted via DPAPI, or restore on rejoin.
        if meta.get("fc_code"):
            self._hub_save_fc_code(rid, str(meta["fc_code"]))
        elif not is_cofc:
            restored = self._hub_get_saved_fc_code(rid)
            if restored:
                meta["fc_code"] = restored

        # R26: Record our FC identity when known and compute is_owner.
        owner_id = str(meta.get("owner_fc_id") or "")
        if owner_id and (meta.get("_created") or meta.get("is_owner") is True) and not is_cofc:
            self._hub_my_fc_id = owner_id
        if is_cofc:
            meta["is_owner"] = False
        elif isinstance(meta.get("is_owner"), bool):
            pass
        elif owner_id and self._hub_my_fc_id:
            meta["is_owner"] = (self._hub_my_fc_id == owner_id)
        else:
            meta["is_owner"] = False

        self._hub_auth_failed = False
        self._hub_room = meta
        self._hub_room_token_override = token if is_cofc else ""
        self._hub_auto_fleet_id = meta.get("eve_fleet_id")
        self._hub_pending_bind_fleet_id = None
        if initial_snap is not None:
            self._hub_latest_snapshot = initial_snap
            self._hub_snapshot_at = time.monotonic()

        code = meta.get("member_code") or ""
        self._hub_set_badge(f"HUB: {code}" if code else "HUB: ON", FG_GREEN)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(meta, "connecting")
            self._hub_panel.set_message(f"Room ready ({code}).", FG_GREEN)
            if initial_snap is not None:
                self._hub_panel.update_snapshot(initial_snap)

        # R26: Resolve our fc_id via /fc/v1/me when joining an existing room.
        if not is_cofc and not self._hub_my_fc_id:
            def _fetch_me() -> None:
                try:
                    info = self._hub_client.me()
                except Exception as exc:
                    log.debug("[hub] /fc/v1/me skipped: %s", exc)
                    return
                if isinstance(info, dict):
                    self._post_ui(self._hub_apply_me, rid, info)

            threading.Thread(target=_fetch_me, daemon=True, name="hub-me").start()

        # H3: If we already have the fleet roster for this room, push it BEFORE
        # embedding the member code in the fleet MOTD.
        room_fid = meta.get("eve_fleet_id")
        roster_fid = self._hub_last_roster_fleet_id
        has_matching_roster = False
        if not is_cofc and room_fid is not None and roster_fid is not None and self._hub_last_enriched_members:
            try:
                has_matching_roster = int(room_fid) == int(roster_fid)
            except (TypeError, ValueError):
                has_matching_roster = False
        if has_matching_roster:
            self._hub_roster_synced_once = False
            self._hub_roster_sync_pending_motd = True
            self._hub_push_roster_async(
                rid, list(self._hub_last_enriched_members), is_initial_motd_gate=True
            )
        else:
            self._hub_roster_sync_pending_motd = False
            self._hub_refresh_motd_preview()

        self._hub_client.start_stream(
            rid,
            token_override=token,
            on_snapshot=lambda s, _rid=rid: self._post_ui(self._hub_apply_snapshot, s, _rid),
            on_scout_intel=lambda i, _rid=rid: self._post_ui(self._hub_on_scout_intel, i, _rid),
            on_scout_episode=lambda e, _rid=rid: self._hub_on_scout_episode(e, _rid),
            on_discrete_event=lambda ev, _rid=rid: self._post_ui(self._hub_on_discrete_event, ev, _rid),
            on_room_closed=lambda c, _rid=rid: self._post_ui(self._hub_on_room_closed, c, _rid),
            on_secret_rotated=lambda d, _rid=rid: self._post_ui(self._hub_on_secret_rotated, d, _rid),
            on_state=lambda st, _rid=rid: self._post_ui(self._hub_on_stream_state, st, _rid),
        )

    def _hub_apply_me(self, expected_room_id: str, info: dict[str, Any]) -> None:
        fc_id = str(info.get("fc_id") or "").strip()
        if not fc_id:
            return
        self._hub_my_fc_id = fc_id
        if not self._hub_matches_room(expected_room_id):
            return
        room = self._hub_room
        if not room or room.get("is_cofc_secret"):
            return
        owner_id = str(room.get("owner_fc_id") or "")
        if owner_id:
            room["is_owner"] = (self._hub_my_fc_id == owner_id)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.update_room_meta(room, self._hub_state)

    def _hub_room_error(self, message: str, status: int = 0) -> None:
        self._hub_auto_inflight = False
        self._hub_auto_retry_after = time.monotonic() + 30.0
        low = str(message or "").lower()
        is_auth = int(status or 0) in (401, 403) or "refused" in low or "401" in low or "403" in low
        if is_auth:
            self._hub_set_badge("HUB: KEY", FG_RED)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message("Your hub key was refused. Check Settings.", FG_RED)
            self._hub_auth_failed = True
            self._hub_refresh_motd_preview()
            log.warning("[hub] room auth failed (%s): %s", status, message)
            return
        log.warning("[hub] room operation failed: %s", message)
        self._hub_set_badge("HUB: ERR", FG_RED)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.set_message(message, FG_RED)

    def _hub_detach_room(self, mark_ended: bool = False) -> None:
        """Stop local streaming and clear local room state without closing the room remotely."""
        room = self._hub_room
        tok_override = self._hub_room_token_override
        if mark_ended and room:
            rid = str(room["room_id"])
            threading.Thread(
                target=lambda: self._safe_rest(
                    self._hub_client.mark_fleet_ended, rid, token_override=tok_override
                ),
                daemon=True, name="hub-fleet-ended",
            ).start()
        self._hub_client.stop_stream()
        self._hub_auto_fleet_id = None
        self._hub_roster_synced_once = False
        self._hub_roster_sync_pending_motd = False
        self._hub_pending_bind_fleet_id = None
        self._hub_clear_room_state()

    def _hub_leave_room(self) -> None:
        """Non-owner leave: detach locally without closing the room for everyone."""
        self._hub_detach_room(mark_ended=False)

    def _hub_close_room(self) -> None:
        room = self._hub_room
        tok_override = self._hub_room_token_override
        if not room:
            self._hub_client.stop_stream()
            self._hub_clear_room_state()
            return
        rid = str(room["room_id"])
        fleet_id = room.get("eve_fleet_id")

        def _work() -> None:
            try:
                self._hub_client.close_room(rid, token_override=tok_override)
            except hub_client.HubClientError as exc:
                if exc.status == 404:
                    self._post_ui(self._hub_close_succeeded, rid, fleet_id)
                elif exc.status == 403:
                    log.warning("[hub] close_room refused (403) for %s", rid)
                    self._post_ui(
                        self._hub_close_failed,
                        rid,
                        "Only the FC who opened this room can close it. Use Leave instead.",
                    )
                else:
                    log.warning("[hub] close_room failed (%s): %s", exc.status, exc)
                    self._post_ui(self._hub_close_failed, rid, f"Could not close room: {exc}")
                return
            except Exception as exc:
                log.warning("[hub] close_room failed: %s", exc)
                self._post_ui(self._hub_close_failed, rid, f"Could not close room: {exc}")
                return
            self._post_ui(self._hub_close_succeeded, rid, fleet_id)

        threading.Thread(target=_work, daemon=True, name="hub-room-close").start()

    def _hub_close_succeeded(self, rid: str, fleet_id: Any) -> None:
        if fleet_id is not None:
            try:
                self._hub_closed_fleet_ids.add(int(fleet_id))
            except (TypeError, ValueError):
                pass
        self._hub_client.stop_stream()
        self._hub_auto_fleet_id = None
        self._hub_clear_room_state(rid)

    def _hub_close_failed(self, rid: str, message: str) -> None:
        if not self._hub_matches_room(rid):
            return
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.set_message(message, FG_ORANGE)

    def _hub_rotate_secret(self) -> None:
        room = self._hub_room
        if not room or room.get("is_cofc_secret"):
            return
        rid = str(room["room_id"])

        def _work() -> None:
            try:
                res = self._hub_client.rotate_secret(rid)
            except Exception as exc:
                log.warning("[hub] rotate_secret failed: %s", exc)
                self._post_ui(
                    self._hub_panel_msg_if_room,
                    rid,
                    f"Could not create a new co-FC code: {exc}",
                    FG_RED,
                )
                return
            new_code = str(res.get("fc_code") or "").strip() if isinstance(res, dict) else ""
            if new_code:
                self._post_ui(self._hub_secret_rotated_manual, rid, new_code)

        threading.Thread(target=_work, daemon=True, name="hub-rotate-secret").start()

    def _hub_panel_msg_if_room(self, rid: str, message: str, color: str) -> None:
        if not self._hub_matches_room(rid):
            return
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.set_message(message, color)

    def _hub_secret_rotated_manual(self, rid: str, new_code: str) -> None:
        if not self._hub_matches_room(rid) or not self._hub_room:
            return
        self._hub_save_fc_code(rid, new_code)
        self._hub_room["fc_code"] = new_code
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(self._hub_room, self._hub_state)
            self._hub_panel.set_message("New co-FC code ready.", FG_GREEN)

    def _hub_release_conflicts(self, pilots: list[str]) -> None:
        room = self._hub_room
        if not room:
            return
        names = [str(p or "").strip() for p in (pilots or ()) if str(p or "").strip()]
        if not names:
            return
        rid = str(room["room_id"])
        tok_override = self._hub_room_token_override

        def _work() -> None:
            ok_count = 0
            last_err = ""
            for pilot in names:
                try:
                    self._hub_client.release_pilot(rid, pilot, token_override=tok_override)
                    ok_count += 1
                except Exception as exc:
                    last_err = str(exc)
                    log.warning("[hub] release_pilot failed: %s", exc)
            if ok_count:
                self._post_ui(
                    self._hub_panel_msg_if_room,
                    rid,
                    f"Switched client for {ok_count} pilot(s).",
                    FG_GREEN,
                )
            elif last_err:
                self._post_ui(
                    self._hub_panel_msg_if_room,
                    rid,
                    f"Could not switch pilot client: {last_err}",
                    FG_RED,
                )

        threading.Thread(target=_work, daemon=True, name="hub-release-conflicts").start()

    def _hub_clear_room_state(self, expected_room_id: str | None = None) -> None:
        if expected_room_id is not None:
            cur = self._hub_room
            if cur is not None and str(cur.get("room_id") or "") != str(expected_room_id):
                return
        self._hub_room = None
        self._hub_room_token_override = ""
        self._hub_latest_snapshot = None
        self._hub_snapshot_at = None
        self._hub_state = "idle"
        self._hub_set_badge("HUB: --", FG_DIM)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta({}, "closed")
            self._hub_panel.update_snapshot(None)
        self._hub_refresh_motd_preview()

    def _hub_set_tidi(self, tidi: float) -> None:
        room = self._hub_room
        if not room:
            return
        rid = str(room["room_id"])
        tok_override = self._hub_room_token_override
        threading.Thread(
            target=lambda: self._safe_rest(
                self._hub_client.set_tidi, rid, tidi, token_override=tok_override
            ),
            daemon=True, name="hub-tidi",
        ).start()

    def _hub_toggle_mute(self, pilot: str, muted: bool) -> None:
        room = self._hub_room
        if not room or not pilot:
            return
        rid = str(room["room_id"])
        tok_override = self._hub_room_token_override
        threading.Thread(
            target=lambda: self._safe_rest(
                self._hub_client.set_muted, rid, pilot, muted, token_override=tok_override
            ),
            daemon=True, name="hub-mute",
        ).start()

    @staticmethod
    def _safe_rest(fn, *args, **kwargs) -> None:
        try:
            fn(*args, **kwargs)
        except Exception as exc:
            log.warning("[hub] REST call failed: %s", exc)

    def _hub_matches_room(self, expected_room_id: str | None) -> bool:
        if expected_room_id is None:
            return True
        cur = getattr(self, "_hub_room", None)
        return cur is not None and str(cur.get("room_id") or "") == str(expected_room_id)

    # -- SSE handlers -------------------------------------------------------

    def _hub_on_stream_state(self, state: str, expected_room_id: str | None = None) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        self._hub_state = state
        room = self._hub_room or {}
        code = room.get("member_code") or ""
        if state == "connected":
            self._hub_auth_failed = False
            self._hub_set_badge(f"HUB: {code}" if code else "HUB: ON", FG_GREEN)
        elif state == "auth_error":
            self._hub_auth_failed = True
            self._hub_refresh_motd_preview()
            self._hub_set_badge("HUB: KEY", FG_RED)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message("Your hub key was refused. Check Settings.", FG_RED)
        elif state == "not_found":
            self._hub_set_badge("HUB: ...", FG_YELLOW)
            if time.monotonic() >= self._hub_recreate_after:
                self._hub_recreate_after = time.monotonic() + 30.0
                fid = room.get("eve_fleet_id")
                if fid is None:
                    fid = self._hub_last_roster_fleet_id
                is_cofc = bool(room.get("is_cofc_secret"))
                self._hub_detach_room(mark_ended=False)
                if not is_cofc and (fid is None or int(fid) not in self._hub_closed_fleet_ids):
                    self._hub_auto_inflight = True
                    self._hub_start_or_join_room(eve_fleet_id=fid, _auto_created=True)
                return
            self._hub_set_badge("HUB: ERR", FG_RED)
        elif state == "error":
            self._hub_set_badge("HUB: ERR", FG_RED)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message("Hub connection error. Check Settings or network.", FG_RED)
        elif state == "closed":
            self._hub_auto_fleet_id = None
            self._hub_clear_room_state(expected_room_id)
            return
        elif state in ("connecting", "reconnecting"):
            self._hub_set_badge("HUB: ...", FG_YELLOW)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(room, state)

    def _hub_on_secret_rotated(
        self, payload: dict[str, Any], expected_room_id: str | None = None
    ) -> None:
        if not self._hub_matches_room(expected_room_id) or not self._hub_room:
            return
        new_code = str((payload or {}).get("fc_code") or "").strip() if isinstance(payload, dict) else ""
        if not new_code:
            return
        rid = str(self._hub_room["room_id"])
        self._hub_save_fc_code(rid, new_code)
        self._hub_room["fc_code"] = new_code
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(self._hub_room, self._hub_state)
            self._hub_panel.set_message("Co-FC code rotated automatically.", FG_YELLOW)

    def _hub_apply_snapshot(self, snap: dict[str, Any], expected_room_id: str | None = None) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        self._hub_latest_snapshot = snap
        self._hub_snapshot_at = time.monotonic()
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_snapshot(snap)
        # Toast plumbing ONLY (empty rule registry by default).
        self._hub_toasts.evaluate(snap)

    def _hub_on_discrete_event(self, ev: dict[str, Any], expected_room_id: str | None = None) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        if self._hub_panel and self._hub_panel.exists():
            pilot = str(ev.get("pilot") or "?")
            kind = str(ev.get("kind") or "event")
            detail = str(ev.get("generator") or ev.get("cause") or ev.get("detail") or "")
            sys_name = str(ev.get("system") or "")
            line = f"[{kind}] {pilot}"
            if sys_name:
                line += f" ({sys_name})"
            if detail:
                line += f" - {detail}"
            self._hub_panel.append_event_line(line)
        self._hub_toasts.evaluate(self._hub_latest_snapshot, ev)

    def _hub_on_room_closed(self, payload: dict[str, Any], expected_room_id: str | None = None) -> None:
        closed_rid = payload.get("room_id") if isinstance(payload, dict) else None
        target_rid = expected_room_id or (str(closed_rid) if closed_rid else None)
        if not self._hub_matches_room(target_rid):
            return
        aar = payload.get("aar") or {}
        log.info("[hub] room closed (packets=%s peak=%s)",
                 aar.get("total_packets", 0), aar.get("peak_beacons", 0))
        self._hub_auto_fleet_id = None
        self._hub_clear_room_state(target_rid)

    # -- fleet lifecycle hooks ----------------------------------------------

    def _hub_push_roster_async(
        self,
        rid: str,
        enriched_members: list[dict[str, Any]],
        *,
        is_initial_motd_gate: bool = False,
    ) -> None:
        members_payload = [
            {
                "character_id": int(m.get("character_id") or 0),
                "name": str(m.get("character_name") or m.get("name") or ""),
                "ship_type_id": int(m.get("ship_type_id") or 0),
                "ship_name": str(m.get("ship_name") or ""),
                "role": str(m.get("role") or "squad_member"),
            }
            for m in (enriched_members or ())
            if (m.get("character_name") or m.get("name"))
        ]
        doctrine_name = ""
        doc_getter = getattr(self, "_active_fleet_doctrine", None)
        if callable(doc_getter):
            try:
                doc_obj = doc_getter()
                doctrine_name = str(getattr(doc_obj, "name", doc_obj) or "")[:80]
            except Exception:
                doctrine_name = ""
        self._hub_roster_inflight = True

        def _sync() -> None:
            ok = False
            try:
                self._hub_client.sync_roster(
                    rid, members_payload, doctrine_name=doctrine_name
                )
                ok = True
            except Exception as exc:
                log.warning("[hub] roster sync failed: %s", exc)
            finally:
                self._hub_roster_inflight = False
                if is_initial_motd_gate or (
                    not getattr(self, "_hub_roster_synced_once", False)
                    and getattr(self, "_hub_roster_sync_pending_motd", False)
                ):
                    self._post_ui(self._hub_finish_initial_roster_sync, rid, ok)

        threading.Thread(target=_sync, daemon=True, name="hub-roster-sync").start()

    def _hub_finish_initial_roster_sync(self, expected_room_id: str, ok: bool = True) -> None:
        if not self._hub_matches_room(expected_room_id):
            self._hub_roster_sync_pending_motd = False
            return
        if ok:
            self._hub_roster_synced_once = True
            self._hub_roster_sync_pending_motd = False
            self._hub_refresh_motd_preview()
        else:
            log.warning("[hub] initial roster sync failed; keeping MOTD code withheld until retry succeeds")

    def _hub_on_fleet_roster(self, fleet_id: int | None, enriched_members: list[dict[str, Any]]) -> None:
        self._hub_last_roster_fleet_id = fleet_id
        self._hub_last_enriched_members = list(enriched_members or ())

        # R6: If the polled fleet ID differs from the attached room's fleet ID,
        # detach immediately and auto-create/join a room for the new fleet.
        room = self._hub_room
        if room is not None and room.get("eve_fleet_id") is not None and fleet_id is not None:
            try:
                if int(room["eve_fleet_id"]) != int(fleet_id):
                    log.info(
                        "[hub] fleet changed %s -> %s; switching room immediately",
                        room["eve_fleet_id"], fleet_id,
                    )
                    self._hub_detach_room(mark_ended=False)
                    room = None
            except (TypeError, ValueError):
                pass

        cfg = self._hub_cfg()
        try:
            fleet_closed = fleet_id is not None and int(fleet_id) in self._hub_closed_fleet_ids
        except (TypeError, ValueError):
            fleet_closed = False

        if (
            not self._hub_room
            and not self._hub_auto_inflight
            and time.monotonic() >= self._hub_auto_retry_after
            and cfg.get("auto_create_room", True)
            and str(cfg.get("url") or "").strip()
            and str(cfg.get("fc_api_key") or "").strip()
            and fleet_id
            and fleet_id != self._hub_auto_fleet_id
            and not fleet_closed
        ):
            self._hub_auto_inflight = True
            self._hub_start_or_join_room(eve_fleet_id=fleet_id, _auto_created=True)
            return

        room = self._hub_room
        if not room:
            return
        if room.get("is_cofc_secret", False):
            return
        room_fleet_id = room.get("eve_fleet_id")

        # R10: Room started before first fleet poll -> bind fleet ID on arrival.
        if room_fleet_id is None and fleet_id is not None:
            fid_int = int(fleet_id)
            if self._hub_pending_bind_fleet_id != fid_int:
                self._hub_pending_bind_fleet_id = fid_int
                rid = str(room["room_id"])

                def _bind() -> None:
                    try:
                        self._hub_client.bind_fleet(rid, fid_int)
                    except Exception as exc:
                        log.warning("[hub] bind_fleet failed: %s", exc)
                        self._post_ui(self._hub_bind_failed, rid, fid_int)
                        return
                    self._post_ui(self._hub_bind_succeeded, rid, fid_int)

                threading.Thread(target=_bind, daemon=True, name="hub-bind-fleet").start()
            return

        if self._hub_roster_inflight:
            return
        if room_fleet_id is None or fleet_id is None:
            return
        try:
            if int(room_fleet_id) != int(fleet_id):
                return
        except (TypeError, ValueError):
            return
        rid = str(room["room_id"])
        self._hub_push_roster_async(rid, list(enriched_members or ()))

    def _hub_bind_succeeded(self, rid: str, fleet_id: int) -> None:
        self._hub_pending_bind_fleet_id = None
        if not self._hub_matches_room(rid) or not self._hub_room:
            return
        self._hub_room["eve_fleet_id"] = int(fleet_id)
        self._hub_auto_fleet_id = int(fleet_id)
        if self._hub_last_enriched_members and not self._hub_roster_inflight:
            self._hub_push_roster_async(rid, list(self._hub_last_enriched_members))

    def _hub_bind_failed(self, rid: str, fleet_id: int) -> None:
        if self._hub_pending_bind_fleet_id == fleet_id:
            self._hub_pending_bind_fleet_id = None

    def _hub_on_fleet_ended(self) -> None:
        self._hub_detach_room(mark_ended=True)

    def _hub_on_fleet_disbanded(self, res: Any) -> None:
        """Close the Hub room remotely only after a confirmed successful disband."""
        if not self._hub_room:
            return
        ok = (
            res is not None
            and bool(getattr(res, "reread_ok", False))
            and int(getattr(res, "failed", 1)) == 0
            and int(getattr(res, "skipped", 1)) == 0
            and (
                int(getattr(res, "kicked", 0)) > 0
                or int(getattr(res, "left", 0)) > 0
                or bool(getattr(res, "motd_ok", False))
            )
        )
        if ok:
            fid = self._hub_room.get("eve_fleet_id")
            if fid is not None:
                try:
                    self._hub_closed_fleet_ids.add(int(fid))
                except (TypeError, ValueError):
                    pass
            self._hub_auto_fleet_id = None
            self._hub_close_room()
        else:
            log.info("[hub] disband incomplete; keeping room open")

    # -- scout intel / episode ingest ---------------------------------------

    def _hub_get_episode_store(self) -> ie.EpisodeStore:
        store = getattr(self, "_hub_episode_store", None)
        if store is None:
            store = ie.EpisodeStore(
                os.path.join(app_path.app_dir(), HUB_EPISODES_FILE),
                limit=MAX_HUB_EPISODES,
            )
            self._hub_episode_store = store
        return store

    def _hub_extra_episodes(self) -> list[ie.Episode]:
        store = self._hub_get_episode_store()
        return list(store.episodes)

    def _hub_get_episode(self, ep_id: str) -> ie.Episode | None:
        return self._hub_get_episode_store().get(ep_id)

    def _hub_delete_episode(self, ep_id: str) -> bool:
        store = self._hub_get_episode_store()
        if store.get(ep_id) is None:
            return False
        store.remove(ep_id)
        store.save()
        return True

    def _hub_rename_episode(self, ep_id: str, note: str) -> bool:
        store = self._hub_get_episode_store()
        ep = store.get(ep_id)
        if ep is None:
            return False
        ep.note = str(note or "")
        store.save()
        return True

    def _hub_ensure_enrich_worker(self) -> None:
        with self._hub_enrich_lock:
            if self._hub_enrich_worker_started:
                return
            self._hub_enrich_worker_started = True
        threading.Thread(
            target=self._hub_enrich_worker_loop,
            daemon=True,
            name="hub-ep-enrich-worker",
        ).start()

    def _hub_enrich_worker_loop(self) -> None:
        while True:
            item = self._hub_enrich_q.get()
            if item is None:
                return
            ep, expected_room_id, auth = item
            try:
                from overview_scan_wiring import resolve_names
                from standings_cache import is_friendly
                friendly_ids = set(getattr(getattr(self, "_standings_cache", None),
                                           "friendly_ids", ()) or ())
                own_fn = getattr(self, "_own_character_ids", None)
                own_ids = set(own_fn() or ()) if callable(own_fn) else set()
                names = [p.name for p in ep.pilots if p.name]
                buckets, canonical, ids, _suspect, _affs = resolve_names(
                    names, auth, friendly_ids, own_ids, is_friendly
                )
                for p in ep.pilots:
                    if not p.name:
                        continue
                    orig_name = p.name
                    if orig_name in canonical:
                        p.name = canonical[orig_name]
                    if not p.standing and orig_name in buckets:
                        b = buckets[orig_name]
                        p.standing = "friendly" if b == "friendly" else (
                            "hostile" if b == "enemies" else "unresolved"
                        )
                    if p.char_id <= 0 and orig_name in ids:
                        p.char_id = int(ids[orig_name])
            except Exception as exc:
                log.warning("[hub] FC-side episode enrichment skipped: %s", exc)
            finally:
                self._post_ui(self._hub_commit_scout_episode, ep, expected_room_id)

    def _hub_on_scout_episode(
        self, ep_data: dict[str, Any], expected_room_id: str | None = None
    ) -> None:
        """Called on SSE worker thread. Offloads FC-side ESI standings
        resolution to a single bounded daemon worker queue (R30)."""
        if not self._hub_matches_room(expected_room_id):
            return
        if not isinstance(ep_data, dict):
            return
        ep_id = str(ep_data.get("id") or "")
        if ep_id:
            if ep_id in self._hub_seen_episode_ids:
                return
            self._hub_seen_episode_ids[ep_id] = None
            while len(self._hub_seen_episode_ids) > 200:
                self._hub_seen_episode_ids.popitem(last=False)

        ep = _hub_episode_from_wire(ep_data)
        # R12: Always clear scout-supplied standing before FC-side enrichment.
        for p in ep.pilots:
            p.standing = ""

        needs_resolve = any(p.name for p in ep.pilots)
        auth_fn = getattr(self, "_active_auth_for_intel", None)
        auth = auth_fn() if (needs_resolve and callable(auth_fn)) else None
        if needs_resolve and auth is not None:
            self._hub_ensure_enrich_worker()
            try:
                self._hub_enrich_q.put_nowait((ep, expected_room_id, auth))
            except queue.Full:
                log.warning("[hub] enrichment queue full; committing episode without ESI lookup")
                self._post_ui(self._hub_commit_scout_episode, ep, expected_room_id)
            return

        self._post_ui(self._hub_commit_scout_episode, ep, expected_room_id)

    def _hub_commit_scout_episode(
        self, ep: ie.Episode, expected_room_id: str | None = None
    ) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        store = self._hub_get_episode_store()
        store.add(ep)
        store.save()
        render_fn = getattr(self, "_intelflow_render", None)
        if callable(render_fn):
            render_fn()
        set_st = getattr(self, "_intelflow_set_status", None)
        if callable(set_st):
            set_st(f"Scout capture received: {len(ep.hostiles())} hostile(s).", FG_ACCENT)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.append_event_line(
                f"[scout_episode] {ep.source} -> {len(ep.hostiles())} hostile(s)"
            )

    def _hub_on_scout_intel(
        self, item: dict[str, Any], expected_room_id: str | None = None
    ) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        if not isinstance(item, dict):
            return
        scout = str(item.get("scout") or "Scout").strip()
        system = str(item.get("system") or "").strip()
        summary = str(item.get("summary") or "").strip()
        text = f"{system} {summary}".strip()
        if not text:
            return
        channel = f"HUB - {scout}"
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.append_event_line(f"[scout_intel] {scout}: {text}")
        ingest = getattr(self, "_intel_stream_ingest", None)
        if not callable(ingest):
            return
        try:
            from chat_monitor import ChatMessage
            msg = ChatMessage(
                timestamp=datetime.now(),
                sender=scout,
                message=text,
                channel=channel,
                raw_line=text,
            )
            spans = ()
            report = None
            priority = False
            try:
                spans = intel_stream.annotate(text)
            except Exception as exc:
                log.warning("[hub] scout intel annotate failed: %s", exc)
                spans = ()
            try:
                import intel_monitor
                import system_coords
                report = intel_monitor.parse_intel_message(msg, system_coords.resolve_name)
            except Exception as exc:
                log.warning("[hub] scout intel parse failed: %s", exc)
                report = None
            ingest(msg, spans, report, priority)
        except Exception as exc:
            log.warning("[hub] scout intel ingest failed: %s", exc)

    # -- shutdown -----------------------------------------------------------

    def _hub_shutdown(self) -> None:
        try:
            self._hub_client.close()
        except Exception:
            pass
