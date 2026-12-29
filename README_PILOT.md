# FCToolPilot

Lightweight desktop companion app for fleet members and scouts using **FCToolHub**.

## Install

1. Unzip the download into its own writable folder (do **not** put it in `Program Files` and do **not** put it inside FCTool's folder).
2. Start `FCToolPilot.exe`.
3. Windows Defender SmartScreen may show **"Windows protected your PC"** because the app is not code-signed. Click **More info**, then **Run anyway**.

## First start (3 steps)

1. Pick your character(s) with the pilot picker in the top bar (or on the **Settings** tab).
2. On the first-start card on the **Fleet** tab, paste your FC's fleet hub address into the hub address box and click **Connect** (you can also change it later in **Settings**, and verify your **EVE Chat Logs** folder path there if auto-detection did not find it).
3. Join fleet in EVE — your room code in the Fleet chat MOTD links automatically (or enter a code manually on the **Fleet** tab).

Optional: click **Log in with EVE** in the top bar for local alerts, doctrine fit checks, extra preview tile info, and an online-status-only proof of identity for the hub.

## Updating

FCToolPilot checks for updates automatically 10 seconds after startup and every 12 hours (you can turn this off in **Settings**). When a newer version is shown in the top bar, click it for one-click install. You can also update manually by closing `FCToolPilot.exe` and replacing it with the new executable while keeping your `.json` files.

## Files created next to `FCToolPilot.exe`

**NEVER SHARE these files** (they hold EVE logins or hub credentials):
- `pilot_eve_sso.json` (and `.corrupt*` backups) — saved EVE logins (encrypted with Windows DPAPI on this PC).
- `pilot_beacon_tokens.json` (and `.corrupt*` backups) — saved fleet hub link credentials.

Local settings, state, and logs:
- `pilot_config.json` (and `.corrupt*` backups) — your settings and tracked pilots.
- `pilot_chat_state.json`, `pilot_chat_state_cmd.json`, `pilot_gamelog_state.json` — log reader positions.
- `pilot_intel_episodes.json` (and `.corrupt*` backups) — saved local scout captures.
- `account_char_map.json` (and `.corrupt*` backups) — character-to-account grouping for previews.
- `pilot.log` (and rotated `pilot.log.*`) — diagnostic log.

Caches, updates, and optional debug files:
- `routes_cache.json`, `esi_cache.json`, `stargate_jumps.json` — optional Navigation & Map tab caches (routes, system metadata, and fallback EVE SDE stargate graph if the bundled copy is missing).
- `pilot_updates\` and `FCToolPilot.exe.old` — temporary staging folder and previous executable created during one-click self-updates.
- `esi_auth_error.log` — created only if an EVE SSO login error occurs.
- `ocr_debug\` — created only if overview-scan capture saving is enabled.

## What it does

- **Fleet link & beacon:** automatically detects your fleet room code from the Fleet chat MOTD (or accepts a manual code). Sends minimal telemetry for your tracked pilots only. It also shows short messages from your FC.
- **Inspect Outbound Data:** click **Inspect Outbound Data...** in **Settings** at any time to see exactly what would be sent for each tracked pilot.
- **Role sign-ups:** click a role button to sign up; active sign-ups appear under **Your sign-ups** with a **Cancel** button.
- **Command burst icons:** live command burst coverage icons with hover details.
- **Optional Intelligence tab (default OFF, turn it on in Settings):** three sections, each with its own **System** field and **Send to FC** button. System names autocomplete; free text such as wormholes stays unchanged.
  - **From a capture:** **Quick Capture** reads pilots and ships from a picture of EVE's overview, on your PC. **Advanced Capture** opens a bigger window where you can correct the list. **Auto-send finished captures** sends them by itself.
  - **Manual Intel:** type what you see.
  - **Send Local/Dscan:** paste a copied Local list or D-scan. They go out as two separate reports, and a Local list goes out whole, friends included.
  - Each report you send gets a line that says whether it was sent. A report that is still waiting can be taken back.
  - FC-only **Assign** and evemail sending are not included in FCToolPilot.
- **Optional Navigation & Map tab (default OFF):** star map with system autocomplete (lazy-loaded).

## Tracked pilots

Use the pilot picker in the top bar (or **Settings**) to select one or more characters to track for the fleet hub. Autocomplete suggests signed-in and recently discovered characters; you can also type a name and press Enter. Previews work even with **zero** pilots tracked.

## Optional EVE login

The **Log in with EVE** button in the top bar supports multiple characters using read-only scopes for local-only **Save my implants**, **Watch my ozone & fuel**, doctrine fit checks, and preview tile ship/system/docked/online/implant info (on the always-visible **Characters** and **Previews** tabs). When linked to a hub, a separate short-lived sign-in token that can only read your online status goes to the hub as proof of who the pilot is. No EVE login is required for previews (character names, borders, flash, EWAR icons, decloak alert), hub telemetry, or local OCR scout captures.

## Client Previews tab

- **Off by default:** when previews are OFF, no preview tiles, hotkeys, or extra background work run.
- **Live thumbnails:** DWM thumbnails on Windows (X11 helper under Wine/Proton). Click a tile to bring that client window to the front. Move, resize, snap to edges, arrange in a grid, reset layout, adjust opacity, show/hide character names and active border, hide active/login/lost-focus windows, minimize inactive clients (with **Never minimize…**), pin characters to monitors (**Monitor pinning…**), place the bottom label line in a **Caption** strip or **Text over video** (Windows only, with color and background toggles), and pick **Characters to show...**.
- **Ship, system, docked, online & implants:** with an EVE login (**Characters** tab), tiles also show ship type (**Ship name**), current system (**Show location**), a docked anchor, an online status dot, and a major-implant icon (**Implant icon**) with tooltip. Without an EVE login, tiles still show character names, active border, damage flash, EWAR icons, and decloak alerts.
- **Damage flash & EWAR icons:** flash preview borders on incoming player/NPC damage, show EWAR icons (scramble, disruption, jam, neut, nos), and show a decloak alert (with an optional offline-only **Decloak audio cue**, off by default).
- **Hotkeys & cycle groups:** configure per-character focus keys, minimize-all keys, named cycle groups, and **Hotkeys only while EVE is focused** (releases global hotkeys when another app is active). If a hotkey is already used by another application or by Overview scan, the warning appears on the **Previews** tab while the remaining hotkeys keep working.
- **View-only:** previews never send keys, clicks, or other input to EVE.
- **Privacy:** Flash, EWAR icons, per-account tile positions, and tile ship/system/docked/online/implant info stay strictly on this PC and never go to the fleet hub. While linked, FCToolPilot sends telemetry for your tracked pilots, fit check results (hull, matching fit, and missing module names, when checked), and any scout intel reports you choose to send. With an EVE login, a short-lived sign-in token that can only read your online status is sent to the hub to prove who the pilot is; your full EVE login, raw skills, implants, and assets stay on this PC. See **Settings > Inspect Outbound Data...** to inspect exact packets.
- **One app at a time:** only one of **FCTool** or **FCToolPilot** shows previews and holds global hotkeys at a time. The second app waits with its switch left as set, displays who currently holds previews, and takes over automatically a few seconds after the other app closes or turns previews off.
