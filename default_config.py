"""Built-in default configuration.

Used when no ``config.json`` is present next to the app (e.g. a fresh source
clone, or a first run), so FCTool works out of the box: the public ESI Client
ID is baked in (PKCE sign-in, no secret) and the EVE chat-logs folder is
auto-detected at load. A real ``config.json`` beside the app fully overrides
these — see ``FCToolGUI._load_config``.

The Client ID is a public OAuth identifier (it rides in every login redirect),
not a secret, so it is safe to ship in source.
"""

DEFAULT_CONFIG = {
    "eve_logs_path": "",
    "poll_interval_seconds": 1.0,
    # Windows Start Menu Startup shortcut (FCToolGUI._set_autostart /
    # _autostart_is_active). A shipped default of True was never actually
    # honored in practice -- no shortcut exists until a Save, and the
    # save-time diff used to compare against this same config claim, making
    # that a permanent no-op -- so this changes NOTHING in practice; it only
    # stops a fresh-install config from claiming a Windows-startup hook it
    # does not have. Autostart stays strictly opt-in, the right default for a
    # setting that modifies Windows startup.
    "autostart": False,
    "tracked_character": "",
    "sound_on_ready": True,
    "ansiblex_connections": [],
    "fleet_default_seeded": False,
    "xup": {
        "trigger_word": "x",
        "fire_word": "FIRE",
        "threshold": 50,
        "channel_name": "Fleet",
        "case_sensitive": False,
        # Fleet tab "= DPS": x-up target follows the fleet's DPS-ship count.
        "tie_to_dps": False,
    },
    "zkillboard": {
        "enabled": True,
        "watch_regions": [],
        "watch_alliances": [],
        "watch_systems": [],
        "min_kill_value_millions": 0,
        "min_pilots_involved": 25,
        "alert_window_seconds": 300,
        "staging_system": "",
        # Sound played when a kill alert renders (and the intel mute is off).
        # Key into FCToolGUI._ALERT_SOUNDS — one of sonar | klaxon | blip |
        # horn | comms | bell; the clips ship in assets/alerts/. "bell" is the
        # pre-2026-07-28 behaviour (root.bell(), the generic Windows ding) kept
        # selectable, and is also the never-silent fallback when a clip or the
        # audio device is unavailable. An unknown/missing value reads as the
        # default below (config is never deep-merged, so an existing config.json
        # simply has no key). Mirror guard: tests/test_zkill_alert_sound.py.
        #
        # _ALERT_SOUNDS is now SHARED with the intel-stream ping, which keeps
        # its own separate key and default -- top-level "intel_alert_sound",
        # defaulting to "sonar" via FCToolGUI._INTEL_ALERT_SOUND_DEFAULT --
        # and is deliberately NOT represented in DEFAULT_CONFIG. Do not
        # "helpfully" add it here: the release packaging gates assert this
        # dict's top-level key set exactly.
        "alert_sound": "sonar",
    },
    "esi": {
        "client_id": "5373b3f588614a7eae20f409c5adbdc4",
        "client_secret": "",
        "callback_url": "http://localhost:8834/callback",
    },
    # Set destination scope (destination_scope.py, a key-for-key mirror of
    # destination_scope.DEFAULTS): "primary" = the primary character only,
    # "all" = every signed-in character (multibox). Shared by the Navigation
    # tab, the route waypoints row and the star map's right-click menu.
    "navigation": {
        "destination_scope": "primary",
    },
    "jump_range": {
        "origin_system": "",
        "ship_type": "Dreadnought",
        "jump_drive_calibration_level": 5,
        # Mirrors JumpRangeChecker.SHIP_RANGES (JDC-5 range = hull base × 2.0).
        # Passed as custom_ranges, so keep it in sync with the class dict to
        # avoid silently overriding a corrected default (e.g. Rorqual 10.0).
        "ranges_ly": {
            "Dreadnought": 7.0,
            "Lancer Dreadnought": 8.0,
            "Carrier": 7.0,
            "Command Carrier": 7.5,
            "Force Auxiliary": 7.0,
            "Supercarrier": 6.0,
            "Titan": 6.0,
            "Black Ops": 8.0,
            "Jump Freighter": 10.0,
            "Rorqual": 10.0,
        },
    },
    "map": {
        "bloom": True,
        # Eased zoom glide (Task 24, P3). False = instant snap (pre-Phase-F feel)
        # for owners who prefer it; toggled from the map empty-space right-click
        # menu ("Zoom animation") and persisted on hide.
        "zoom_animation": True,
        "layers": {"fleet": True, "staging": True, "threat": False, "range": False,
                   "bridges": True, "route": True,
                   # Kill-heat (Task 30): key stays for programmatic/config
                   # enablement, but the toolbar/menu control is removed (owner
                   # ask 2026-07-12) -- default OFF so a hidden layer doesn't
                   # silently draw or spend the ambient ESI call.
                   "heat": False, "intel": True,
                   # Kill pings (Task 36): discrete zkill-ALERT radar bursts on the
                   # map (distinct from the ambient kill-heat glow). ON by default --
                   # only fires when the user's zkill monitoring raises an alert.
                   "kill_pings": True,
                   # Sovereignty tint (Task 33): OFF by default -- the palette-noise
                   # call is the owner's. Enabling it lazily fetches ESI sov data.
                   "sov": False,
                   # Characters overlay (owner ask): magenta markers at each authed
                   # character's system. ON by default -- the 60 s poll runs ONLY
                   # while the Map tab is shown, so idle cost is nil.
                   "chars": True},
        # Kill-heat layer (Task 30): hourly ESI ambient kills feed a LOW heat band
        # under the live zkill decay-heat. Owner-approved 2026-07-12 to spend the
        # call ("Ok to make 2 calls per hour") WHILE the layer was on the toolbar;
        # now that the layer is hidden by default (owner ask 2026-07-12, same day),
        # default OFF so a hidden layer doesn't spend the hourly ESI call. Set True
        # to run the ambient fetch when heat is force-enabled by config.
        "kill_heat_esi": False,
        "threat_ship": "Titan Bridge",
        # Hostile-staging systems (by NAME) excluded from the threat halo via the
        # map's Threat drawer (Task 34). Empty = every staging contributes, so a
        # newly-added staging defaults to INCLUDED.
        "threat_staging_excluded": [],
        # Friendly-staging PROJECTION (owner ask): a SECOND, blue halo showing the
        # jump/bridge reach of your OWN stagings, opt-in from the map's Threat drawer.
        # Default OFF -- a new visual the owner enables. The by-NAME exclusion list
        # mirrors threat_staging_excluded above (empty = every friendly staging
        # contributes). The SAME threat_ship class drives both halos.
        "threat_friendly_enabled": False,
        "threat_friendly_excluded": [],
        "range_ship": "Dreadnought",
        # Keys match map_camera.Camera.to_dict(); None scale = fit universe.
        "camera": {"cx": None, "cy": None, "scale": None},
        "render_mode": "auto",
    },
    # Market Scanner (design 2026-07-06-market-scanner-design.md §6.1). All ids
    # default to 0 = "not set" → the scanner returns an empty snapshot with a
    # "configure staging market" status and touches no network. Phase B adds the
    # structure-picker UI that populates these; nothing reads this block yet.
    "market": {
        "staging_structure_id": 0,  # citadel market (0 = not set); authed pull, primary
        "staging_station_id": 0,    # NPC station id (0 = not set); filters the region pull
        "staging_region_id": 0,     # region for orders + contracts pull
        "staging_system_id": 0,     # resolved staging system (0 = unknown); contract filter
        # Picker display names, persisted alongside the ids so the Settings
        # pickers restore on rebuild without reverse lookups (0-id rows keep "").
        # Written instantly on each pick — see FCToolGUI._market_persist_keys.
        "staging_system_name": "",     # staging system name (autocomplete entry text)
        "staging_station_name": "",    # chosen NPC station display name
        "staging_structure_name": "",  # chosen structure name (no "(id)" suffix)
        "scan_contracts": True,     # allow the (expensive) contract scan
        # Naming convention for FUTURE boolean startup-scan-style keys: `<verb>_on_startup`
        # (as below). infra.auto_scan_on_start (below) predates this convention and is
        # grandfathered as-is -- renaming a persisted config key needs a migration, which
        # isn't worth it on its own (OPTIMIZATION_REVIEW.md F2).
        "scan_on_startup": True,    # background re-scan a few seconds after launch
        "include_alliance_contracts": True,  # also pull corp/alliance contracts (needs scope)
        "contracts_scope": "system",  # "system" (staging system only) | "region" (whole region)
        "seed_target": 20,          # FIXED target quantity of each fit for gap math
    },
    # Friendly-infrastructure scan (infra_* feature, plan 2026-07-11-infra-scan).
    # Simplification (plan §3.10): the configured scan-region list lives ONLY in
    # the store file (infrastructure.json) — config holds just the startup toggle.
    # OFF by default: a region scan spends the shared ESI error budget, so opting
    # in is the owner's call. The map's Infra chip layer defaults OFF via
    # map_tab._LAYERS_OFF_BY_DEFAULT (deliberately NOT a map.layers key here).
    "infra": {
        # Grandfathered spelling -- predates the `<verb>_on_startup` convention documented
        # at market.scan_on_startup above; not renamed since persisted-key renames need a
        # migration path (OPTIMIZATION_REVIEW.md F2).
        "auto_scan_on_start": False,
    },
    # Implant-removal reminder (spike 2026-07-25-implant-reminder). A small
    # transient toast over the docked client reminding a pilot carrying expensive
    # implants to pull them after docking back at staging following a fleet.
    #
    # DEFAULT ON (flipped 2026-07-26 by owner request, after the toast was
    # confirmed working over a live client). Defaulting on is safe rather than
    # merely convenient: it needs esi-clones.read_implants.v1, which every
    # pre-existing character token lacks until the owner re-consents in
    # Settings, so an upgrading install gets the feature "on" but genuinely
    # inert per character until that re-auth happens — no ESI call, no toast,
    # nothing logged. While `enabled` is explicitly False NO worker runs, NO
    # ESI implant call is made and the scope is never exercised — the poller
    # hook returns before touching anything.
    #
    # Trigger = docked at staging AND known to be carrying implants worth pulling.
    # "Staging" is whatever system sits under Settings > Staging System
    # (zkillboard.staging_system) — the SAME key that drives route-from-staging
    # on kill alerts and the MOTD leave-staging guard. Docked at ANY structure or
    # station in that system counts (owner correction, 2026-07-25): this is
    # deliberately NOT narrowed down to one exact citadel, and it deliberately
    # never reads the separate market/seeding-citadel config block, even when
    # that block happens to name a structure in the same system — see
    # implant_reminder.resolve_staging. The two override keys below win outright
    # over the normal resolution. With nothing set the feature stays inert
    # rather than firing on every dock anywhere — and says so once in the log,
    # so it can never be an undiagnosable no-op.
    "implant_reminder": {
        "enabled": True,            # MASTER GATE (default ON since 2026-07-26)
        "toast_seconds": 12,        # hold before the fade (clamped 3..60)
        # "valuable" (default) = the High-/Mid-/Low-grade SET implants, the +5
        # ("- Improved") attribute implants, and top-tier + named hardwirings;
        # never boosters and never the +4-and-below attribute implants pilots fly
        # permanently. "any" = every implant. "custom" = substring match against
        # match_names below (an EMPTY match_names falls back to "valuable" — a
        # mode that can never fire is a silent no-op, not a feature).
        "match_mode": "valuable",
        "match_names": [],          # only consulted when match_mode == "custom"
        "min_hardwiring_grade": 5,  # 1..6; the trailing digit of e.g. "SU-606"
        # "ladder" (default) = the override below if set, else the normal
        # Settings > Staging System resolution. "structure" = exact-dock only —
        # the ONLY source of an exact dock is now the staging_structure_id
        # override below, so this scope can never be satisfied any other way.
        # "system" = docked anywhere in the staging system (same as "ladder"
        # minus honoring an exact-structure override).
        "staging_scope": "ladder",
        # Explicit staging OVERRIDE — either one set wins outright over the
        # normal zkillboard.staging_system resolution. Use when this reminder's
        # staging should differ from Settings > Staging System (e.g. a second
        # staging, or testing). 0 / "" = unset (the normal case).
        "staging_structure_id": 0,  # exact citadel/structure id
        "staging_system": "",       # system NAME, e.g. "SVM-3K"
        # Show-oriented UX, disabled-oriented storage (mirrors
        # preview.disabled_chars): a brand-new character defaults to reminded.
        "disabled_chars": [],
    },
    # "Watch my ozone" (ozone_watch.py) — the implant reminder's sibling on the
    # Characters tab. Warns when a character undocks, logs in, or lights a cyno
    # in a hull with a cynosural field generator fitted and fewer than
    # `min_activations` lights of Liquid Ozone aboard. The cost is computed from
    # the fitted GENERATOR and the hull's own bonus (a covert cyno on a Force
    # Recon is 5 units, not 50), never guessed from the hull alone.
    #
    # DEFAULT ON, unlike the range check: it never reacts to anything a third
    # party can say, it costs no ESI at all while nothing undocks, and the
    # assets scope it needs is already granted on every existing token — so it
    # is live on upgrade rather than waiting on a re-auth.
    #
    # This block is a key-for-key mirror of ozone_watch.DEFAULTS (guarded by
    # tests/test_default_config.py); fc_gui never names a default value itself,
    # and an existing config.json (never deep-merged) simply has no block, which
    # ozone_watch.is_enabled reads as the default — ON.
    "ozone_watch": {
        "enabled": True,            # MASTER GATE
        "min_activations": 4,       # warn below this many lights (owner's ask)
        "toast_seconds": 12.0,      # hold before the fade (clamped 3..60)
        "asset_ttl_s": 600,         # per-ship assets cache (clamped 60..3600)
        # ESI skills are NOT authorised (the skills scope is unregistered on the
        # dev app), so Cynosural Field Theory is assumed at V. Disclosed in the
        # tick's ⓘ tooltip rather than hidden.
        "assumed_skill_level": 5,
        # Show-oriented UX, disabled-oriented storage (mirrors the implant
        # reminder's): a brand-new character defaults to watched.
        "disabled_chars": [],
        # The fuel half (2026-11-21, "Watch my ozone & fuel"): a jump capital
        # with less of its racial isotope aboard, or a siege / triage fit with
        # less strontium, warns on the same edges. 0 = off for that half.
        "min_isotopes": 40000,
        "min_strontium": 1000,
    },
    # Fleet-chat "range check" (range_check.py). Typing the keyword in Fleet
    # chat pops a short-lived window over the EVE client that posted it,
    # summarising who can reach that character's system (Titan / Capital /
    # CC / Blops, at JDC 5). Only the owner's OWN logged-in characters can
    # trigger it, so no fleet member can put a window on the owner's
    # screen.
    #
    # DEFAULT ON (2026-09): it reacts only to the owner's OWN logged-in
    # characters and draws over a live client, the same posture as
    # `refit_command`/`ozone_watch` (both ON) — the owner wants it working out
    # of the box rather than opted into. While `enabled` is False the chat hook
    # still returns after ONE predicate call — no engine is built, no window is
    # enumerated and no distance is computed.
    #
    # A BLANK keyword disables the feature rather than matching every line, so
    # clearing the Settings field is a second, equivalent off switch. This block
    # is a key-for-key mirror of range_check.DEFAULTS (guarded by
    # tests/test_default_config.py) — fc_gui never names a default value itself,
    # and an existing config.json (never deep-merged) simply has no block, which
    # range_check.is_enabled reads as "on". An install where the owner ever
    # pressed Save in Settings has an explicit `range_check.enabled: false`
    # PERSISTED (`_collect_range_check_settings` always writes the block) and
    # keeps reading OFF — that is correct behaviour, not a migration target.
    "range_check": {
        "enabled": True,            # MASTER GATE (on by default)
        "keyword": "range check",   # case-insensitive substring; BLANK = off
    },
    # Fleet-chat "refit" command (refit_command.py). Typing `refit <ship/role>
    # <number|name>` in Fleet chat swaps that doctrine slot's ACTIVE refit and
    # re-pushes the MOTD, so a mid-fight refit call reaches the fleet in-game
    # without the FC leaving the client.
    #
    # DEFAULT ON, unlike the range check above, and the difference is
    # deliberate: this one fires only for the owner's OWN logged-in characters
    # AND only for a line that STARTS with the keyword (a command carries
    # arguments, so substring matching would be wrong), which makes the blast
    # radius of leaving it armed a toast. Nothing a fleet member types can
    # reach it.
    #
    # A BLANK keyword disables it, exactly as it does for the range check.
    # Key-for-key mirror of refit_command.DEFAULTS (guarded by
    # tests/test_default_config.py) — fc_gui never names a default itself.
    "refit_command": {
        "enabled": True,            # MASTER GATE (opt-out)
        "keyword": "refit",         # must START the body; BLANK = off
    },
    # Fleet-chat "form" command (form_command.py). Typing `form <doctrine>` in
    # Fleet chat selects that doctrine in the MOTD composer, loads its top MOTD
    # template, resets its refits to their defaults and pushes the MOTD once,
    # so an FC can broadcast a doctrine without leaving the client.
    #
    # DEFAULT ON, the refit command's posture above: it fires only for the
    # owner's OWN logged-in characters AND only for a line that STARTS with
    # the keyword, so nothing a fleet member types can reach it.
    #
    # A BLANK keyword disables it. Key-for-key mirror of form_command.DEFAULTS
    # (guarded by tests/test_default_config.py) - fc_gui never names a default
    # itself.
    "form_command": {
        "enabled": True,            # MASTER GATE (opt-out)
        "keyword": "form",          # must START the body; BLANK = off
    },
    # Fleet-chat "help FCT" command (help_command.py). Typing `help FCT` (or
    # `help FCTool`) in Fleet chat from one of the owner's OWN characters pops
    # a toast over that client listing every fleet-chat command, marking the
    # switched-off ones. DEFAULT ON: own characters only, whole-line match,
    # and all it does is show a toast. A BLANK keyword disables it. Key-for-key
    # mirror of help_command.DEFAULTS (guarded by tests/test_default_config.py).
    "help_command": {
        "enabled": True,            # MASTER GATE (opt-out)
        "keyword": "help fct",      # whole line, spaces optional; BLANK = off
    },
    # Fleet-chat "fcmap" command (fcmap_command.py): opens a star-map popup over
    # the typing character's client. Key-for-key mirror of
    # fcmap_command.DEFAULTS (guarded by tests/test_default_config.py).
    "fcmap_command": {
        "enabled": True,            # MASTER GATE (opt-out)
        "keyword": "fcmap",         # whole line; BLANK = off
        "idle_close_s": 120,        # auto-close after idle seconds; 0 = never
    },
    # Fleet loss tracking source (spike 2026-07-25-zkill-loss-source). The
    # capsule-transition detector in loss_tracker.py is FAST (~20-35s) but blind
    # to podded pilots (measured 26-43% of PvP ship losses) and does not run at
    # all when the user is not fleet boss (ESI 403s the member list). zKillboard
    # is ground truth but ~2 min behind (median 120s, p90 267s), which is far too
    # late for the 10/25/50% threshold alerts.
    #   "esi"    — today's behaviour EXACTLY; the reconciler is never attached,
    #              so the zKill feed does no extra work at all.
    #   "zkill"  — killmail-derived losses drive the display (the non-boss case).
    #   "hybrid" — DEFAULT. ESI keeps driving the live threshold alerts
    #              UNCHANGED; zKill reconciles behind them for real ISK and the
    #              losses ESI structurally cannot see.
    # config.json is never deep-merged, so an upgraded install has no block at
    # all: every key is read with a fallback and an unknown "source" normalizes
    # to the default (loss_reconciler.from_config / .source_from_config).
    # NOTE: the audio toggle stays the bare top-level "loss_audio_enabled" key —
    # relocating it here would silently reset every existing user's preference.
    "loss_tracking": {
        "source": "hybrid",
        # Asymmetric reconcile window, in seconds: a killmail's time is the TRUE
        # death instant while the ESI inference fires 15-45s AFTER it, so an
        # inferred death may TRAIL the killmail by match_window_s and LEAD it by
        # match_lead_s (clock skew / an early poll).
        "match_window_s": 300,
        "match_lead_s": 30,
    },
    # FC HUD — always-on-top info tiles (battle ledger / fleet composition /
    # nearby intel) drawn over the EVE clients. Ships DARK twice over: the
    # master switch is off AND every tile is off, so a user who flips only the
    # master still sees nothing until he picks a tile (owner decision
    # 2026-07-30). This block is a key-for-key mirror of
    # info_tiles.default_info_tiles_config() — that function is the single
    # owner of the shape and fc_gui never names a default itself; the mirror is
    # guarded by tests/test_default_config.py. config.json is never
    # deep-merged, so an upgraded install simply has no block and every reader
    # falls back to these values.
    "info_tiles": {
        "enabled": False,           # MASTER GATE (opt-in)
        "lock_layout": False,
        "snap_enabled": True,
        "opacity": 0.92,
        # The Fleet tile's estimated DPS/volley row (doctrine fits, all-V
        # skills). DEFAULT ON (owner ask, 2026-09-08) -- a sub-setting of the
        # fleet tile, which itself stays off like every other tile below, so
        # this only pre-arms the row for whichever install turns the fleet
        # tile on. The master switch and every per-tile "enabled" stay False.
        "fleet_stats": True,
        "tiles": {
            "battle": {"enabled": False},
            "fleet": {"enabled": False},
            # reference_system blank = the automatic ladder (own location, then
            # the zkillboard staging system); a name here overrides it.
            "intel": {"enabled": False, "max_jumps": 5,
                      "reference_system": ""},
            # The fleet x-up counter as one line (count/threshold) — small by
            # default and, like every tile above, off until it is chosen.
            "xup": {"enabled": False},
            # FCToolHub live telemetry tiles (default OFF, gated on open room).
            "combat": {"enabled": False},
            "ewar": {"enabled": False},
            "calls": {"enabled": False},
        },
        # tile_key -> [x, y, w, h], written on every move/resize end. Absent
        # entries are placed on the default grid; garbage is floored at boot by
        # info_tiles.heal_info_tile_layouts.
        "layouts": {},
    },
    "overview": {
        # Hidden by default (feature in progress); set true to show the Overview tab.
        "tab_enabled": False,
        "overview_dir_override": "",
        "account_nicknames": {},
        "distribution_log": {},
        "dat_sync_enabled": False,
        "dat_sync_acceptance_passed": False,
    },
    "fittings": {
        # ── fit-stats simulator (fit_sim_panel / fleet_stats) ──────────────
        # The ONLY seeded "fittings" keys; everything else in this block is
        # created lazily by the MOTD composer (see the NOTE below). Seeded
        # because they are FEATURE dials rather than remembered state: a fresh
        # install must ship with the readout on, no links assumed, and the
        # discipline chosen from the fit — and every reader still goes through
        # `.get(key, <this default>)`, because an existing config.json that
        # already carries a "fittings" block never gains new keys (_load_config
        # does not deep-merge).
        #
        # Show the Stats block in the fittings detail pane. Passive and
        # off-thread (the dogma table is decoded on a worker, never at
        # startup), so it is ON by default.
        "sim_enabled": True,
        # Command-link tier the readout and the FC HUD aggregate assume — one
        # of fit_sim_links.TIERS ("none" | "basic" | "bonused" | "max").
        # "max" by default (owner rule 2026-09-08, verbatim: "Create an EHP
        # assumption by default of Level V skills for a mindlinked command
        # ship ... with a mindlink"): must equal fit_sim_links.TIER_DEFAULT
        # (mirror test).
        "sim_links_tier": "max",
        # Discipline MODE — one of fit_sim_links.DISCIPLINE_MODES ("auto" |
        # "shield" | "armor" | "both" | "none"). "auto" reads the fit's own
        # shield-vs-armor HP and boosts the tank the pilot actually built.
        "sim_links_disciplines": "auto",
        # Which ammunition the numbers assume — one of
        # fit_sim_stats.AMMO_MODES ("best_close" | "as_fitted").
        # "best_close" is the owner's default (spec §4.1.1): most saved fits
        # carry no inline charge at all, so "as_fitted" would report 0 DPS for
        # a perfectly good fit. It picks the highest-DPS close-range non-T2
        # charge FROM DATA, per weapon group, and the readout names what it
        # chose. "as_fitted" keeps whatever the fit text loaded.
        "sim_ammo": "best_close",
    },
    # NOTE: the REST of the "fittings" block is not seeded here — those keys are
    # created lazily (setdefault) by the Fittings/MOTD subsystem the first time
    # they are needed. For reference, the MOTD composer manages these "fittings"
    # sub-keys:
    #   * "saved_motds"        — list of named per-doctrine MOTD templates. v2
    #     entries are {name, doctrine, fc, doc: [runs…], version: 2} (a pill-canvas
    #     document; a v1 entry that pre-dates the composer redesign auto-migrates
    #     on load and is rewritten as v2 only when the user next saves it, keeping
    #     its old fit list as "legacy_fits" for the empty-tag_line fallback).
    #   * "motd_recent_tokens" — MRU list (cap 10) of recently-inserted token specs
    #     {kind, params, label} feeding the palette's Recent group + tray.
    #   * "motd_budget", "motd_link_interval_s", "motd_stop_leave_staging",
    #     "logi_channel" — the length ceiling, auto-update interval, leave-staging
    #     guard toggle, and remembered default logi channel.
    #   * "motd_link" — remembered state of the "Auto-update MOTD" checkbox
    #     (default False). Written ONLY by the user's explicit toggle; the
    #     automatic disarms (leave-staging / push failure) stop the live session
    #     without rewriting it.
}
