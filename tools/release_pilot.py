"""Option D1 allowlist exporter for standalone FCTool-Pilot releases.

Usage:
    python tools/release_pilot.py --dry-run
    python tools/release_pilot.py --out C:\\path\\to\\FCTool-Pilot
"""
from __future__ import annotations

import argparse
import ast
import shutil
import sys
from pathlib import Path

PILOT_FILES: tuple[str, ...] = (
    # Entry point + packaging
    ".gitignore",
    "README_PILOT.md",
    "pilot_gui.py",
    "FCToolPilot.spec",
    "FCToolPilot.bat",
    "fctool.manifest",
    "requirements.txt",
    # Hub telemetry & MOTD auto-link
    "hub_identity.py",
    "hub_protocol.py",
    "weapon_class.py",
    "telemetry_collector.py",
    "motd_autolink.py",
    "member_link.py",
    "beacon_client.py",
    # Core runtime / IO / UI helpers
    "app_io.py",
    "app_log.py",
    "app_path.py",
    "app_version.py",
    "autocomplete.py",
    "cycle_roles.py",
    "damage_flash.py",
    "dpapi_helper.py",
    "eveo_tracker.py",
    "ewar_state.py",
    "fleet_composer.py",
    "fleet_template_store.py",
    "single_instance.py",
    "self_update.py",
    "tts_helper.py",
    "update_check.py",
    "update_dialog.py",
    "window_activator.py",
    "wine_detect.py",
    "x11_thumbs.py",
    "x11_thumbs_proto.py",
    "ui_theme.py",
    "ui_helpers.py",
    "eve_account.py",
    "eve_paths.py",
    "log_dir_index.py",
    # Chat / Gamelog / Fleet tracking
    "chat_monitor.py",
    "gamelog_monitor.py",
    "ewar_parse.py",
    "ewar_cycles.py",
    "xup_counter.py",
    "charge_tracker.py",
    "links_ledger.py",
    "command_bursts.py",
    "burst_ui.py",
    "role_presets.py",
    "role_signup.py",
    "spec_roles.py",
    "settings_fleet_cmdline.py",
    "range_check.py",
    "help_command.py",
    "form_command.py",
    "refit_command.py",
    "fcmap_command.py",
    # Optional Intel (v7.9.0 local PP-OCRv6)
    "overlay_rules.py",
    "overview_ocr.py",
    "overview_scan.py",
    "overview_scan_ui.py",
    "overview_scan_wiring.py",
    "preview_lock.py",
    "preview_wiring.py",
    "intel_episodes.py",
    "intel_report_builder.py",
    "fit_compliance.py",
    "variation_parents.json",
    "intel_capture_popup.py",
    "intel_flow_wiring.py",
    "intel_name_rescue.py",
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
    # Transitive local module dependencies
    "client_toast.py",
    "fc_toast_helper.py",
    "destination_scope.py",
    "dogma_data.py",
    "dscan_links.py",
    "dwm_thumbs.py",
    "esi_constants.py",
    "eve_client_tracker.py",
    "ewar_icons.py",
    "fit_models.py",
    "fit_sim.py",
    "fit_sim_links.py",
    "implant_reminder.py",
    "intel_stream.py",
    "map_data.py",
    "map_overlays.py",
    "monitor_pin.py",
    "ozone_watch.py",
    "pilot_char_checks.py",
    "preview_band.py",
    "preview_ewar_band.py",
    "preview_layout.py",
    "preview_tile.py",
    "rate_limiter.py",
    "ship_classes.py",
    "staging_lists.py",
    "zkill_monitor.py",
    # Static data & assets
    "stargate_jumps.json",
    "system_coords.json",
    "map_layout.json",
    "fit_types.json",
    "fit_dogma.json.gz",
    "inv_groups.json",
    "inv_categories.json",
    "fire_alert.mp3",
    "assets/tts/decloaked.mp3",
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


def check_transitive_imports(repo_root: Path, listed_files: tuple[str, ...]) -> list[str]:
    """Return sorted repo-root local modules imported transitively by listed .py
    files that are missing from ``listed_files``."""
    local_mods = {p.stem for p in repo_root.glob("*.py")}
    listed_mods = {
        Path(rel).stem for rel in listed_files
        if rel.endswith(".py") and "/" not in rel and "\\" not in rel
    }
    cache: dict[str, set[str]] = {}

    def _direct_local_imports(mod_name: str) -> set[str]:
        if mod_name in cache:
            return cache[mod_name]
        deps: set[str] = set()
        py_path = repo_root / f"{mod_name}.py"
        if py_path.is_file():
            tree = ast.parse(py_path.read_text(encoding="utf-8", errors="replace"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        deps.add(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    deps.add(node.module.split(".")[0])
        deps &= local_mods
        cache[mod_name] = deps
        return deps

    visited: set[str] = set()
    stack = sorted(listed_mods)
    while stack:
        mod = stack.pop()
        if mod in visited:
            continue
        visited.add(mod)
        for dep in _direct_local_imports(mod):
            if dep not in visited:
                stack.append(dep)

    return sorted(f"{m}.py" for m in (visited - listed_mods))


def check_pilot_entry_attrs(repo_root: Path) -> list[str]:
    """Verify ``pilot_gui.main()`` references only real attributes of
    ``app_log`` and ``single_instance`` (prevents P1 launch-crash regressions)."""
    import importlib

    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    errors: list[str] = []
    pilot_path = repo_root / "pilot_gui.py"
    if not pilot_path.is_file():
        return ["pilot_gui.py not found"]

    tree = ast.parse(pilot_path.read_text(encoding="utf-8", errors="replace"), filename=str(pilot_path))
    main_fn = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "main":
            main_fn = node
            break
    if main_fn is None:
        return ["pilot_gui.main() not found"]

    modules: dict[str, object] = {}
    for mod_name in ("app_log", "single_instance"):
        try:
            modules[mod_name] = importlib.import_module(mod_name)
        except Exception as exc:
            errors.append(f"cannot import {mod_name}: {type(exc).__name__}: {exc}")

    for node in ast.walk(main_fn):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            mod_name = node.value.id
            if mod_name in modules and not hasattr(modules[mod_name], node.attr):
                errors.append(f"pilot_gui.main references missing attribute {mod_name}.{node.attr}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Export FCToolPilot allowlist.")
    parser.add_argument("--out", default="", help="Destination directory")
    parser.add_argument("--dry-run", action="store_true", help="Validate only")
    parser.add_argument("--check-imports", action="store_true",
                        help="Verify pilot_gui.main() attribute refs against app_log/single_instance")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    entry_errors = check_pilot_entry_attrs(repo_root)
    if entry_errors:
        print(f"ENTRY CHECK FAILED ({len(entry_errors)}):", file=sys.stderr)
        for err in entry_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    if args.check_imports:
        print("OK: pilot_gui.main() attribute checks passed.")
        if not args.dry_run and not args.out:
            return 0

    missing = [rel for rel in PILOT_FILES if not (repo_root / rel).is_file()]
    if missing:
        print(f"MISSING {len(missing)} file(s):", file=sys.stderr)
        for m in missing:
            print(f"  - {m}", file=sys.stderr)
        return 1

    missing_imports = check_transitive_imports(repo_root, PILOT_FILES)
    if missing_imports:
        print(f"MISSING {len(missing_imports)} transitive local import(s):", file=sys.stderr)
        for m in missing_imports:
            print(f"  - {m}", file=sys.stderr)
        return 1

    print(f"Validated {len(PILOT_FILES)} FCToolPilot files (0 missing, 0 missing transitive imports).")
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
