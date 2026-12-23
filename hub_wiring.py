"""FCTool FC-side Hub integration mixin (``HubWiringMixin``).

Inherited by ``FCToolGUI`` as its 6th base class. Never imports ``fc_gui``.
Follows ``overview_scan_wiring.py``'s config rule: ``config["hub"]`` is NOT
seeded into ``default_config.DEFAULT_CONFIG`` (whose top-level key set is
pinned by release gates); it is read through ``self.config`` per call and
normalized per key here.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any

import hub_client
import hub_toasts
import intel_episodes as ie
import intel_stream
from ui_theme import FG_ACCENT, FG_DIM, FG_GREEN, FG_ORANGE, FG_RED, FG_YELLOW

log = logging.getLogger(__name__)

CONFIG_KEY = "hub"
MAX_HUB_EPISODES = 15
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
            standing=str(p.get("standing") or ""),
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
            return out
        for k, v in DEFAULTS.items():
            cfg.setdefault(k, v)
        return cfg

    def _hub_save_cfg(self, values: dict[str, Any]) -> None:
        cfg = self._hub_cfg(create=True)
        for k in DEFAULTS:
            if k in values:
                cfg[k] = values[k]
        prefix = "".join(
            ch for ch in str(cfg.get("motd_prefix") or "MC").strip().upper() if ch.isalnum()
        )[:8]
        cfg["motd_prefix"] = prefix or "MC"
        self._hub_toasts.set_enabled(bool(cfg.get("toasts_enabled", False)))
        self._hub_client.configure(str(cfg.get("url") or ""), str(cfg.get("fc_api_key") or ""))
        try:
            self._save_config()
        except Exception:
            log.warning("[hub] config save failed", exc_info=True)
        if self._hub_room:
            code = str(self._hub_room.get("member_code") or "")
            self._hub_set_badge(f"HUB: {code}" if code else "HUB: ON", FG_GREEN)
        else:
            self._hub_set_badge("HUB: --", FG_DIM)
        self._hub_refresh_motd_preview()

    def _hub_motd_code(self) -> str:
        """Discreet member code to append to MOTD, or ``""``."""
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
            ),
            close_room=self._hub_close_room,
            set_tidi=self._hub_set_tidi,
            toggle_mute=self._hub_toggle_mute,
            copy_text=_copy,
            on_close=lambda: setattr(self, "_hub_panel", None),
            get_toast_rule_count=lambda: len(self._hub_toasts.list_rules()),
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
    ) -> None:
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
                        "is_cofc_secret": using_room_secret,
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
                        "is_cofc_secret": False,
                    }
                    self._post_ui(self._hub_room_ready, meta, None, tok)
            except Exception as exc:
                self._post_ui(self._hub_room_error, str(exc))

        threading.Thread(target=_work, daemon=True, name="hub-room-open").start()

    def _hub_room_ready(
        self, meta: dict[str, Any], initial_snap: dict[str, Any] | None, token: str
    ) -> None:
        self._hub_auto_inflight = False
        self._hub_auto_retry_after = 0.0
        self._hub_room = meta
        self._hub_room_token_override = token if meta.get("is_cofc_secret") else ""
        self._hub_auto_fleet_id = meta.get("eve_fleet_id")
        if initial_snap is not None:
            self._hub_latest_snapshot = initial_snap
            self._hub_snapshot_at = time.monotonic()
        rid = str(meta["room_id"])
        code = meta.get("member_code") or ""
        self._hub_set_badge(f"HUB: {code}" if code else "HUB: ON", FG_GREEN)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(meta, "connecting")
            self._hub_panel.set_message(f"Room ready ({code}).", FG_GREEN)
            if initial_snap is not None:
                self._hub_panel.update_snapshot(initial_snap)
        self._hub_refresh_motd_preview()
        self._hub_client.start_stream(
            rid,
            token_override=token,
            on_snapshot=lambda s, _rid=rid: self._post_ui(self._hub_apply_snapshot, s, _rid),
            on_scout_intel=lambda i, _rid=rid: self._post_ui(self._hub_on_scout_intel, i, _rid),
            on_scout_episode=lambda e, _rid=rid: self._hub_on_scout_episode(e, _rid),
            on_discrete_event=lambda ev, _rid=rid: self._post_ui(self._hub_on_discrete_event, ev, _rid),
            on_room_closed=lambda c, _rid=rid: self._post_ui(self._hub_on_room_closed, c, _rid),
            on_state=lambda st, _rid=rid: self._post_ui(self._hub_on_stream_state, st, _rid),
        )

    def _hub_room_error(self, message: str) -> None:
        self._hub_auto_inflight = False
        self._hub_auto_retry_after = time.monotonic() + 30.0
        log.warning("[hub] room operation failed: %s", message)
        self._hub_set_badge("HUB: ERR", FG_RED)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.set_message(message, FG_RED)

    def _hub_detach_room(self) -> None:
        """Stop local streaming and clear local room state without closing the room remotely."""
        self._hub_client.stop_stream()
        self._hub_auto_fleet_id = None
        self._hub_clear_room_state()

    def _hub_close_room(self) -> None:
        room = self._hub_room
        tok_override = self._hub_room_token_override
        self._hub_client.stop_stream()
        if not room:
            self._hub_clear_room_state()
            return
        rid = str(room["room_id"])

        def _work() -> None:
            try:
                self._hub_client.close_room(rid, token_override=tok_override)
            except Exception as exc:
                log.warning("[hub] close_room failed: %s", exc)
            finally:
                self._post_ui(self._hub_clear_room_state, rid)

        threading.Thread(target=_work, daemon=True, name="hub-room-close").start()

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
            self._hub_set_badge(f"HUB: {code}" if code else "HUB: ON", FG_GREEN)
        elif state in ("auth_error", "not_found", "error"):
            self._hub_set_badge("HUB: ERR", FG_RED)
        elif state == "closed":
            self._hub_auto_fleet_id = None
            self._hub_clear_room_state(expected_room_id)
            return
        elif state in ("connecting", "reconnecting"):
            self._hub_set_badge("HUB: ...", FG_YELLOW)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(room, state)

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

    def _hub_on_fleet_roster(self, fleet_id: int | None, enriched_members: list[dict[str, Any]]) -> None:
        cfg = self._hub_cfg()
        if (
            not self._hub_room
            and not self._hub_auto_inflight
            and time.monotonic() >= self._hub_auto_retry_after
            and cfg.get("auto_create_room", True)
            and str(cfg.get("url") or "").strip()
            and str(cfg.get("fc_api_key") or "").strip()
            and fleet_id
            and fleet_id != self._hub_auto_fleet_id
        ):
            self._hub_auto_inflight = True
            self._hub_start_or_join_room(eve_fleet_id=fleet_id)
            return

        room = self._hub_room
        if not room or self._hub_roster_inflight:
            return
        if room.get("is_cofc_secret", False):
            return
        room_fleet_id = room.get("eve_fleet_id")
        if room_fleet_id is None or fleet_id is None:
            return
        try:
            if int(room_fleet_id) != int(fleet_id):
                return
        except (TypeError, ValueError):
            return
        rid = str(room["room_id"])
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
            try:
                self._hub_client.sync_roster(
                    rid, members_payload, doctrine_name=doctrine_name
                )
            except Exception as exc:
                log.warning("[hub] roster sync failed: %s", exc)
            finally:
                self._hub_roster_inflight = False

        threading.Thread(target=_sync, daemon=True, name="hub-roster-sync").start()

    def _hub_on_fleet_ended(self) -> None:
        self._hub_detach_room()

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
            self._hub_auto_fleet_id = None
            self._hub_close_room()
        else:
            log.info("[hub] disband incomplete; keeping room open")

    # -- scout intel / episode ingest ---------------------------------------

    def _hub_on_scout_episode(
        self, ep_data: dict[str, Any], expected_room_id: str | None = None
    ) -> None:
        """Called on SSE worker thread. Offloads FC-side ESI standings
        resolution to a daemon thread so the SSE reader never stalls."""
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
        needs_resolve = any(not p.standing or p.char_id <= 0 for p in ep.pilots if p.name)
        auth_fn = getattr(self, "_active_auth_for_intel", None)
        auth = auth_fn() if (needs_resolve and callable(auth_fn)) else None
        if needs_resolve and auth is not None:
            def _enrich() -> None:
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

            threading.Thread(target=_enrich, daemon=True, name="hub-ep-enrich").start()
            return

        self._post_ui(self._hub_commit_scout_episode, ep, expected_room_id)

    def _hub_commit_scout_episode(
        self, ep: ie.Episode, expected_room_id: str | None = None
    ) -> None:
        if not self._hub_matches_room(expected_room_id):
            return
        store = getattr(self, "_intelflow_store", None)
        if store is None:
            ensure = getattr(self, "_intelflow_ensure_state", None)
            if callable(ensure):
                ensure()
                store = getattr(self, "_intelflow_store", None)
        added = False
        if store is not None:
            hub_eps = [
                e for e in store.episodes
                if str(getattr(e, "source", "")).startswith("[HUB]")
            ]
            local_count = len(store.episodes) - len(hub_eps)
            limit = int(getattr(store, "limit", MAX_HUB_EPISODES) or MAX_HUB_EPISODES)
            if local_count >= limit:
                log.warning(
                    "[hub] dropping scout episode %s; local captures fill store limit (%d)",
                    ep.id, limit,
                )
            else:
                while len(hub_eps) >= MAX_HUB_EPISODES or (local_count + len(hub_eps)) >= limit:
                    if not hub_eps:
                        break
                    oldest = min(hub_eps, key=lambda e: float(getattr(e, "created", 0.0)))
                    store.remove(oldest.id)
                    hub_eps.remove(oldest)
                store.add(ep)
                added = True
                save_fn = getattr(self, "_intelflow_save", None)
                if callable(save_fn):
                    save_fn()
                render_fn = getattr(self, "_intelflow_render", None)
                if callable(render_fn):
                    render_fn()
                set_st = getattr(self, "_intelflow_set_status", None)
                if callable(set_st):
                    set_st(f"Scout capture received: {len(ep.hostiles())} hostile(s).", FG_ACCENT)
        if added and self._hub_panel and self._hub_panel.exists():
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
