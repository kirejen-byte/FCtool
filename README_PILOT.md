# FCToolPilot

Lightweight desktop companion app for fleet members and scouts using **FCToolHub**.

## What it does

- **Fleet link & beacon:** automatically detects your fleet room code from the Fleet chat MOTD (or accepts a manual code). Sends minimal telemetry for your tracked pilots only. It also shows short messages from your FC.
- **Inspect Outbound Data:** click **Inspect Outbound Data...** on the **Fleet** tab at any time to see exactly what would be sent for each tracked pilot.
- **Role sign-ups:** click a role button to sign up; active sign-ups appear under **Your sign-ups** with a **Cancel** button.
- **Command burst icons:** live command burst coverage icons with hover details.
- **Quick scout & paste intel:** send quick reports or pasted intel to your FC. System name fields autocomplete K-space systems (free text such as wormholes stays unchanged).
- **Optional Intelligence tab (default OFF):** local PP-OCRv6 overview scan with 1-click or auto send to your FC. FC-only **Assign...** and evemail sending are not included in FCToolPilot.
- **Optional Navigation & Map tab (default OFF):** star map with system autocomplete (lazy-loaded).

## Tracked pilots

Use the pilot picker in the top bar (or **Settings**) to select one or more characters to track for the fleet hub. Autocomplete suggests signed-in and recently discovered characters; you can also type a name and press Enter. Previews work even with **zero** pilots tracked.

## Optional EVE login

The **Log in with EVE** button in the top bar supports multiple characters using read-only scopes for local-only **Save my implants** and **Watch my ozone & fuel** alerts (on the always-visible **Characters** tab), plus an online-status proof of identity for the hub. No EVE login is required for previews, hub telemetry, or local OCR scout captures.

## Client Previews tab

- **Off by default:** when previews are OFF, no preview tiles, hotkeys, or extra background work run.
- **Live thumbnails:** DWM thumbnails on Windows (X11 helper under Wine/Proton). Click a tile to bring that client window to the front. Move, resize, snap to edges, arrange in a grid, reset layout, adjust opacity, show/hide character names and active border, hide active/login/lost-focus windows, minimize inactive clients, and pick **Characters to show...**.
- **Damage flash & EWAR icons:** flash preview borders on incoming player/NPC damage, show EWAR icons (scramble, disruption, jam, neut, nos), and show a decloak alert.
- **Hotkeys & cycle groups:** configure per-character focus keys, minimize-all keys, named cycle groups, and **Hotkeys only while EVE is focused** (releases global hotkeys when another app is active). If a hotkey is already used by another application or by Overview scan, the warning appears on the **Previews** tab while the remaining hotkeys keep working.
- **View-only:** previews never send keys, clicks, or other input to EVE.
- **Privacy:** Flash and icons stay on this PC. While linked, FCToolPilot sends telemetry for your tracked pilots, pass/fail fit-check and skill-check results (without raw assets, implants, or skill lists), any scout intel reports you choose to send, and an online-status-only proof of identity to your group's hub. See **Settings > Inspect Outbound Data...** to inspect exact packets.
- **One app at a time:** only one of **FCTool** or **FCToolPilot** shows previews and holds global hotkeys at a time. The second app waits with its switch left as set, displays who currently holds previews, and takes over automatically a few seconds after the other app closes or turns previews off.
