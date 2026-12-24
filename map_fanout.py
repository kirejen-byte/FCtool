"""Star-map push fan-out: every live map view gets the same overlay pushes.

fc_gui pushes live data (fleet, staging, bridges, infrastructure, wormholes,
travel route, kill heat / pings, intel pulses) into the Map tab. Since the
fleet-chat ``fcmap`` popup hosts a SECOND MapTab, each of those pushes goes to
``views(host)`` instead: the Map tab plus the popup's map while it is open
(owner decision D4: the popup is live, not a snapshot).

Deliberately NOT fanned out (they stay on ``host.map_tab`` only):

* ``set_own_location`` -- the popup's own-location ring is the TYPING
  character's system (set by ``frame_region(..., mark_system_id=)``), not the
  tracked character's;
* ``set_chars_filter`` -- the popup runs with the Chars layer off (D5);
* ``focus_kill`` -- an Intelligence-tab jump to the Map tab;
* the notebook lifecycle (``on_shown`` / ``on_hidden`` / ``save_state``) --
  never for the popup, whose teardown is ``shutdown_nowait`` + ``dispose``.

The STATE pushes (``REPLAY_METHODS``) are remembered per host so a popup opened
later starts with the current overlays (``replay``); event pushes (kill heat,
kill ping, intel pulse) are not replayed. The two ROUTE pushes are replayed
only while the Map tab still holds that route (the Map tab clears routes on
its own, without telling the host).

Tk-thread only (every MapTab setter touches the canvas); ``views`` reads the
popup's ``is_open``, which asks Tk. Works on any host object, including the
bare ``SimpleNamespace`` hosts the wiring tests use. Source stays pure ASCII.
"""
from __future__ import annotations

#: Pushes whose LAST value is the current state of an overlay, in replay
#: order. Each is a plain MapTab setter that is safe before the first show.
REPLAY_METHODS = (
    "set_staging",
    "set_bridges",
    "set_infrastructure",
    "set_wh_endpoints",
    "set_wh_route",
    "update_fleet",
    "set_route_destination",
    "set_intel_markers",
)

_LAST_ATTR = "_map_push_last"


def popup_map(host):
    """The fcmap popup's MapTab while the popup is open, else None."""
    popup = getattr(host, "_fcmap_popup", None)
    if popup is None:
        return None
    try:
        if not popup.is_open:
            return None
        return getattr(popup, "map", None)
    except Exception:
        return None


def views(host) -> list:
    """``[host.map_tab]`` plus the open popup's map (each only if present)."""
    out = []
    tab = getattr(host, "map_tab", None)
    if tab is not None:
        out.append(tab)
    extra = popup_map(host)
    if extra is not None and extra is not tab:
        out.append(extra)
    return out


def _remember(host, method, args, kwargs) -> None:
    last = getattr(host, _LAST_ATTR, None)
    if not isinstance(last, dict):
        last = {}
        try:
            setattr(host, _LAST_ATTR, last)
        except Exception:
            return
    last[method] = (tuple(args), dict(kwargs))


def push(host, method, *args, **kwargs) -> None:
    """Call ``MapTab.<method>(*args, **kwargs)`` on every view. Each view is
    guarded on its own (one failing view never starves the other) and nothing
    raises into the caller -- a push is decoration for its producer."""
    if method in REPLAY_METHODS:
        _remember(host, method, args, kwargs)
    for view in views(host):
        try:
            getattr(view, method)(*args, **kwargs)
        except Exception as exc:
            print(f"[MAP] {method} push failed: {exc}")


#: Route pushes the Map tab can CLEAR on its own without telling the host
#: ("Clear route", arrival at the destination): the remembered push is only
#: replayed while the Map tab's state still holds that same route. Maps the
#: push to ``(MapTabState attribute, how the setter stores the argument)``.
_ROUTE_STATE = {
    "set_route_destination": ("route_dest", lambda arg: arg),
    "set_wh_route": ("wh_route",
                     lambda arg: dict(arg) if isinstance(arg, dict) else None),
}
_MISSING = object()


def _route_still_live(host, method, args, kwargs) -> bool:
    """For a ``_ROUTE_STATE`` push: is that route still on the Map tab? True
    when the host has no Map tab state to ask (nothing could have cleared
    it); False when the remembered value is a clear (None) or the Map tab
    now holds something else (nothing, or another route)."""
    attr, stored = _ROUTE_STATE[method]
    state = getattr(getattr(host, "map_tab", None), "state", None)
    if state is None:
        return True
    current = getattr(state, attr, _MISSING)
    if current is _MISSING:
        return True
    if len(args) != 1 or kwargs:
        return False
    want = stored(args[0])
    return want is not None and current == want


def replay(host, view) -> None:
    """Hand ``view`` (a freshly built map) the last value of every state push,
    once, in ``REPLAY_METHODS`` order. A route push is skipped once the Map
    tab no longer holds that route (``_route_still_live``): its "Clear route"
    and clear-on-arrival never reach the host, so the remembered push alone
    would redraw a route the owner cleared. Never raises."""
    last = getattr(host, _LAST_ATTR, None)
    if not isinstance(last, dict):
        return
    for method in REPLAY_METHODS:
        entry = last.get(method)
        if entry is None:
            continue
        args, kwargs = entry
        try:
            if method in _ROUTE_STATE and not _route_still_live(
                    host, method, args, kwargs):
                continue
        except Exception as exc:
            print(f"[MAP] {method} replay check failed: {exc}")
            continue
        try:
            getattr(view, method)(*args, **kwargs)
        except Exception as exc:
            print(f"[MAP] {method} replay failed: {exc}")
