"""Option D1 allowlist exporter for standalone FCTool-Pilot releases.

Usage:
    python tools/release_pilot.py --dry-run
    python tools/release_pilot.py --out C:\\path\\to\\FCTool-Pilot
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

PILOT_FILES: tuple[str, ...] = (
    # Entry point + packaging
    "pilot_gui.py",
    "FCToolPilot.spec",
    "FCToolPilot.bat",
    "fctool.manifest",
    "requirements.txt",
    # Hub telemetry & MOTD auto-link
    "hub_protocol.py",
    "telemetry_collector.py",
    "motd_autolink.py",
    "beacon_client.py",
    # Core runtime / IO / UI helpers
    "app_io.py",
    "app_log.py",
    "app_path.py",
    "single_instance.py",
    "ui_theme.py",
    "ui_helpers.py",
    "eve_paths.py",
    "log_dir_index.py",
    # Chat / Gamelog / Fleet tracking
    "chat_monitor.py",
    "gamelog_monitor.py",
    "ewar_parse.py",
    "ewar_cycles.py",
    "xup_counter.py",
    "charge_tracker.py",
    "command_bursts.py",
    "role_presets.py",
    "spec_roles.py",
    "settings_fleet_cmdline.py",
    "range_check.py",
    "help_command.py",
    "form_command.py",
    "refit_command.py",
    "fcmap_command.py",
    # Optional Intel (v7.9.0 local PP-OCRv6)
    "overview_ocr.py",
    "overview_scan.py",
    "overview_scan_ui.py",
    "overview_scan_wiring.py",
    "intel_episodes.py",
    "intel_capture_popup.py",
    "intel_flow_wiring.py",
    "intel_name_rescue.py",
    "intel_assign.py",
    "intel_assign_ui.py",
    "intel_paste.py",
    "intel_analyzer.py",
    "intel_monitor.py",
    "cyno_check.py",
    "screen_capture.py",
    "image_source.py",
    "hotkey_service.py",
    "standings_cache.py",
    "type_catalog.py",
    # Optional Map & ESI
    "map_tab.py",
    "map_render.py",
    "map_camera.py",
    "map_popup.py",
    "jump_range.py",
    "system_coords.py",
    "esi_auth.py",
    # Static data & assets
    "stargate_jumps.json",
    "system_coords.json",
    "map_layout.json",
    "fit_types.json",
    "inv_groups.json",
    "inv_categories.json",
    "fire_alert.mp3",
    "assets/bursts/shield.png",
    "assets/bursts/armor.png",
    "assets/bursts/skirmish.png",
    "assets/bursts/info.png",
    "assets/bursts/shield_21.png",
    "assets/bursts/armor_21.png",
    "assets/bursts/skirmish_21.png",
    "assets/bursts/info_21.png",
    "assets/ewar/ewar_icons.png",
    "assets/ewar/NOTICE.txt",
    "vendor/x11helper.zip",
    "assets/ocr/det.onnx",
    "assets/ocr/rec.onnx",
    "assets/ocr/dict.txt",
    "assets/ocr/NOTICE.txt",
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Export FCToolPilot allowlist.")
    parser.add_argument("--out", default="", help="Destination directory")
    parser.add_argument("--dry-run", action="store_true", help="Validate only")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    missing = [rel for rel in PILOT_FILES if not (repo_root / rel).is_file()]
    if missing:
        print(f"MISSING {len(missing)} file(s):", file=sys.stderr)
        for m in missing:
            print(f"  - {m}", file=sys.stderr)
        return 1

    print(f"Validated {len(PILOT_FILES)} FCToolPilot files (0 missing).")
    if args.dry_run:
        return 0
    if not args.out:
        print("Error: --out is required unless --dry-run is set.", file=sys.stderr)
        return 2

    out_dir = Path(args.out).resolve()
    for rel in PILOT_FILES:
        src = repo_root / rel
        dst = out_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    print(f"Exported {len(PILOT_FILES)} files to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
