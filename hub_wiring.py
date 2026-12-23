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
from datetime import datetime
from typing import Any

import hub_client
import hub_toasts
import intel_episodes as ie
import intel_stream
from ui_theme import FG_ACCENT, FG_DIM, FG_GREEN, FG_ORANGE, FG_RED, FG_YELLOW

log = logging.getLogger(__name__)

CONFIG_KEY = "hub"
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
        self._hub_latest_snapshot: dict[str, Any] | None = None
        self._hub_panel = None
        self._hub_state: str = "idle"
        self._hub_auto_fleet_id: int | None = None
        self._hub_roster_inflight = False
        self._hub_seen_episode_ids: set[str] = set()

    def _hub_cfg(self) -> dict[str, Any]:
        cfg = self.config.setdefault(CONFIG_KEY, {})
        if not isinstance(cfg, dict):
            cfg = self.config[CONFIG_KEY] = {}
        for k, v in DEFAULTS.items():
            cfg.setdefault(k, v)
        return cfg

    def _hub_save_cfg(self, values: dict[str, Any]) -> None:
        cfg = self._hub_cfg()
        for k in DEFAULTS:
            if k in values:
                cfg[k] = values[k]
        prefix = str(cfg.get("motd_prefix") or "MC").strip().upper()
        cfg["motd_prefix"] = prefix if prefix.isalnum() else "MC"
        self._hub_toasts.set_enabled(bool(cfg.get("toasts_enabled", False)))
        self._hub_client.configure(str(cfg.get("url") or ""), str(cfg.get("fc_api_key") or ""))
        try:
            self._save_config()
        except Exception:
            log.debug("[hub] config save failed", exc_info=True)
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
        return getattr(self, "_hub_latest_snapshot", None)

    def _hub_set_badge(self, text: str, color: str = FG_DIM) -> None:
        lbl = getattr(self, "_hub_status", None)
        if lbl is None:
            return
        try:
            lbl.configure(text=text, fg=color)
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
        tok = (token_override or str(cfg.get("fc_api_key") or "")).strip()
        if not url or not tok:
            self._hub_set_badge("HUB: NO CFG", FG_ORANGE)
            if self._hub_panel and self._hub_panel.exists():
                self._hub_panel.set_message("Set Hub URL and FC token first.", FG_ORANGE)
            return
        self._hub_client.configure(url, tok)
        self._hub_toasts.set_enabled(bool(cfg.get("toasts_enabled", False)))
        fc_char = ""
        auth = getattr(self, "esi_auth", None)
        if auth is not None:
            fc_char = str(getattr(auth, "character_name", "") or "")
        prefix = str(cfg.get("motd_prefix") or "MC")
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
                    }
                    self._post_ui(self._hub_room_ready, meta, None, tok)
            except Exception as exc:
                self._post_ui(self._hub_room_error, str(exc))

        threading.Thread(target=_work, daemon=True, name="hub-room-open").start()

    def _hub_room_ready(
        self, meta: dict[str, Any], initial_snap: dict[str, Any] | None, token: str
    ) -> None:
        self._hub_room = meta
        self._hub_auto_fleet_id = meta.get("eve_fleet_id")
        if initial_snap is not None:
            self._hub_latest_snapshot = initial_snap
        code = meta.get("member_code") or ""
        self._hub_set_badge(f"HUB: {code}" if code else "HUB: ON", FG_GREEN)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(meta, "connecting")
            self._hub_panel.set_message(f"Room ready ({code}).", FG_GREEN)
            if initial_snap is not None:
                self._hub_panel.update_snapshot(initial_snap)
        self._hub_refresh_motd_preview()
        self._hub_client.start_stream(
            meta["room_id"],
            token_override=token,
            on_snapshot=lambda s: self._post_ui(self._hub_apply_snapshot, s),
            on_scout_intel=lambda i: self._post_ui(self._hub_on_scout_intel, i),
            on_scout_episode=lambda e: self._hub_on_scout_episode(e),
            on_discrete_event=lambda ev: self._post_ui(self._hub_on_discrete_event, ev),
            on_room_closed=lambda c: self._post_ui(self._hub_on_room_closed, c),
            on_state=lambda st: self._post_ui(self._hub_on_stream_state, st),
        )

    def _hub_room_error(self, message: str) -> None:
        log.warning("[hub] room operation failed: %s", message)
        self._hub_set_badge("HUB: ERR", FG_RED)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.set_message(message, FG_RED)

    def _hub_close_room(self) -> None:
        room = self._hub_room
        self._hub_client.stop_stream()
        if not room:
            self._hub_clear_room_state()
            return
        rid = str(room["room_id"])

        def _work() -> None:
            try:
                self._hub_client.close_room(rid)
            except Exception as exc:
                log.debug("[hub] close_room failed: %s", exc)
            finally:
                self._post_ui(self._hub_clear_room_state)

        threading.Thread(target=_work, daemon=True, name="hub-room-close").start()

    def _hub_clear_room_state(self) -> None:
        self._hub_room = None
        self._hub_latest_snapshot = None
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
        threading.Thread(
            target=lambda: self._safe_rest(self._hub_client.set_tidi, rid, tidi),
            daemon=True, name="hub-tidi",
        ).start()

    def _hub_toggle_mute(self, pilot: str, muted: bool) -> None:
        room = self._hub_room
        if not room or not pilot:
            return
        rid = str(room["room_id"])
        threading.Thread(
            target=lambda: self._safe_rest(self._hub_client.set_muted, rid, pilot, muted),
            daemon=True, name="hub-mute",
        ).start()

    @staticmethod
    def _safe_rest(fn, *args, **kwargs) -> None:
        try:
            fn(*args, **kwargs)
        except Exception as exc:
            log.debug("[hub] REST call failed: %s", exc)

    # -- SSE handlers -------------------------------------------------------

    def _hub_on_stream_state(self, state: str) -> None:
        self._hub_state = state
        room = self._hub_room or {}
        code = room.get("member_code") or ""
        if state == "connected":
            self._hub_set_badge(f"HUB: {code}" if code else "HUB: ON", FG_GREEN)
        elif state in ("auth_error", "not_found"):
            self._hub_set_badge("HUB: ERR", FG_RED)
        elif state == "closed":
            self._hub_clear_room_state()
            return
        elif state in ("connecting", "reconnecting"):
            self._hub_set_badge("HUB: ...", FG_YELLOW)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_room_meta(room, state)

    def _hub_apply_snapshot(self, snap: dict[str, Any]) -> None:
        self._hub_latest_snapshot = snap
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.update_snapshot(snap)
        # Toast plumbing ONLY (empty rule registry by default).
        self._hub_toasts.evaluate(snap)

    def _hub_on_discrete_event(self, ev: dict[str, Any]) -> None:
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

    def _hub_on_room_closed(self, payload: dict[str, Any]) -> None:
        aar = payload.get("aar") or {}
        log.info("[hub] room closed (packets=%s peak=%s)",
                 aar.get("total_packets", 0), aar.get("peak_beacons", 0))
        self._hub_clear_room_state()

    # -- fleet lifecycle hooks ----------------------------------------------

    def _hub_on_fleet_roster(self, fleet_id: int | None, enriched_members: list[dict[str, Any]]) -> None:
        cfg = self._hub_cfg()
        if (
            not self._hub_room
            and cfg.get("auto_create_room", True)
            and str(cfg.get("url") or "").strip()
            and str(cfg.get("fc_api_key") or "").strip()
            and fleet_id
            and fleet_id != self._hub_auto_fleet_id
        ):
            self._hub_auto_fleet_id = fleet_id
            self._hub_start_or_join_room(eve_fleet_id=fleet_id)
            return

        room = self._hub_room
        if not room or self._hub_roster_inflight:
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
                doctrine_name = str(getattr(doc_obj, "name", doc_obj) or "")
            except Exception:
                doctrine_name = ""
        self._hub_roster_inflight = True

        def _sync() -> None:
            try:
                self._hub_client.sync_roster(
                    rid, members_payload, doctrine_name=doctrine_name
                )
            except Exception as exc:
                log.debug("[hub] roster sync failed: %s", exc)
            finally:
                self._hub_roster_inflight = False

        threading.Thread(target=_sync, daemon=True, name="hub-roster-sync").start()

    def _hub_on_fleet_ended(self) -> None:
        self._hub_auto_fleet_id = None
        if self._hub_room:
            self._hub_close_room()

    # -- scout intel / episode ingest ---------------------------------------

    def _hub_on_scout_episode(self, ep_data: dict[str, Any]) -> None:
        """Called on SSE worker thread. Enriches zero-ESI scout episodes with
        the FC's own standings cache when available, then posts into
        ``EpisodeStore`` on the Tk thread."""
        if not isinstance(ep_data, dict):
            return
        ep_id = str(ep_data.get("id") or "")
        if ep_id and ep_id in self._hub_seen_episode_ids:
            return
        if ep_id:
            self._hub_seen_episode_ids.add(ep_id)
            if len(self._hub_seen_episode_ids) > 200:
                self._hub_seen_episode_ids.clear()
                self._hub_seen_episode_ids.add(ep_id)

        ep = _hub_episode_from_wire(ep_data)
        # Enrich with FC's own standings if scout had no ESI.
        needs_resolve = any(not p.standing or p.char_id <= 0 for p in ep.pilots if p.name)
        if needs_resolve:
            auth_fn = getattr(self, "_active_auth_for_intel", None)
            auth = auth_fn() if callable(auth_fn) else None
            if auth is not None:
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
                        if p.name in canonical:
                            p.name = canonical[p.name]
                        if not p.standing and p.name in buckets:
                            b = buckets[p.name]
                            p.standing = "friendly" if b == "friendly" else (
                                "hostile" if b == "enemies" else "unresolved"
                            )
                        if p.char_id <= 0 and p.name in ids:
                            p.char_id = int(ids[p.name])
                except Exception as exc:
                    log.debug("[hub] FC-side episode enrichment skipped: %s", exc)

        self._post_ui(self._hub_commit_scout_episode, ep)

    def _hub_commit_scout_episode(self, ep: ie.Episode) -> None:
        store = getattr(self, "_intelflow_store", None)
        if store is None:
            ensure = getattr(self, "_intelflow_ensure_state", None)
            if callable(ensure):
                ensure()
                store = getattr(self, "_intelflow_store", None)
        if store is not None:
            store.add(ep)
            save_fn = getattr(self, "_intelflow_save", None)
            if callable(save_fn):
                save_fn()
            render_fn = getattr(self, "_intelflow_render", None)
            if callable(render_fn):
                render_fn(select=ep.id)
            set_st = getattr(self, "_intelflow_set_status", None)
            if callable(set_st):
                set_st(f"Scout capture received: {len(ep.hostiles())} hostile(s).", FG_ACCENT)
        if self._hub_panel and self._hub_panel.exists():
            self._hub_panel.append_event_line(
                f"[scout_episode] {ep.source} -> {len(ep.hostiles())} hostile(s)"
            )

    def _hub_on_scout_intel(self, item: dict[str, Any]) -> None:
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
                system_names = getattr(self, "_system_names", None) or ()
                resolve_sys = getattr(self, "_resolve_system_id", None)
                spans = intel_stream.annotate(text, system_names, resolve_sys)
            except Exception:
                spans = ()
            try:
                import intel_monitor
                parser = getattr(self, "_intel_monitor", None)
                if parser is not None and hasattr(parser, "parse_message"):
                    report = parser.parse_message(msg)
                elif hasattr(intel_monitor, "parse_intel_message"):
                    report = intel_monitor.parse_intel_message(text)
            except Exception:
                report = None
            ingest(msg, spans, report, priority)
        except Exception as exc:
            log.debug("[hub] scout intel ingest failed: %s", exc)

    # -- shutdown -----------------------------------------------------------

    def _hub_shutdown(self) -> None:
        try:
            self._hub_client.close()
        except Exception:
            pass
