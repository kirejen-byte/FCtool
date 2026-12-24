"""Generate ``variation_parents.json`` from CCP's official SDE JSONL zip.

Maps module/subsystem ``typeID`` (category 7 / 32) -> ``variationParentTypeID``
so ``fit_compliance.py`` treats Tech I / Tech II / Compact / Enduring /
Restrained / Scoped / Faction / Deadspace / Officer variants of the same module
as matching without fragile name regexes.

Usage:
    python tools/gen_variation_parents.py --download
    python tools/gen_variation_parents.py --sde-zip tools/_cache/sde.zip
"""
from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "tools" / "_cache"
OUT_PATH = ROOT / "variation_parents.json"
SDE_ZIP_URL = "https://developers.eveonline.com/static-data/eve-online-static-data-latest-jsonl.zip"
TARGET_CATEGORIES = frozenset({7, 32})  # Module, Subsystem


def _download_sde(dest: Path) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".zip.tmp")
    with requests.get(SDE_ZIP_URL, stream=True, timeout=120) as resp:
        resp.raise_for_status()
        with open(tmp, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    fh.write(chunk)
    tmp.replace(dest)
    return dest


def generate(zpath: Path, out_path: Path = OUT_PATH) -> dict:
    build = 0
    group_cat: dict[int, int] = {}
    parents: dict[int, int] = {}
    name_to_id: dict[str, int] = {}
    abyssals: list[tuple[int, int, str]] = []
    with zipfile.ZipFile(zpath, "r") as zf:
        if "_sde.jsonl" in zf.namelist():
            with zf.open("_sde.jsonl") as fh:
                for line in fh:
                    if line.strip():
                        obj = json.loads(line.decode("utf-8"))
                        build = int(obj.get("buildNumber", 0) or 0)
                        break
        with zf.open("groups.jsonl") as fh:
            for line in fh:
                if not line.strip():
                    continue
                g = json.loads(line.decode("utf-8"))
                gid = g.get("_key") or g.get("groupID")
                cid = g.get("categoryID")
                if gid is not None and cid is not None:
                    group_cat[int(gid)] = int(cid)
        with zf.open("types.jsonl") as fh:
            for line in fh:
                if not line.strip():
                    continue
                t = json.loads(line.decode("utf-8"))
                tid = t.get("_key") or t.get("typeID")
                gid = t.get("groupID")
                if tid is None or gid is None:
                    continue
                cat_id = group_cat.get(int(gid))
                if cat_id not in TARGET_CATEGORIES:
                    continue
                tid_i = int(tid)
                en = (t.get("name") or {}).get("en") if isinstance(t.get("name"), dict) else None
                if isinstance(en, str) and en:
                    name_to_id[en.lower()] = tid_i
                vp = t.get("variationParentTypeID")
                if vp is not None:
                    parents[tid_i] = int(vp)
                elif cat_id == 7 and isinstance(en, str) and "abyssal" in en.lower() and not en.lower().endswith(("mutaplasmid", "blueprint")):
                    abyssals.append((tid_i, int(gid), en))

    # Map unambiguous Abyssal modules (which have no variationParentTypeID in the SDE)
    # to their exact T1/T2 base variation parent by replacing "Abyssal " -> "" (+ " I"/" II").
    # Ambiguous armor plate sizes (e.g. "Large Abyssal Armor Plates" covers 800mm & 1600mm)
    # stay unmapped so fit_compliance reports "unknown" instead of guessing wrong.
    abyssal_mapped = 0
    for tid_i, _gid, en in abyssals:
        if tid_i in parents or "armor plates" in en.lower():
            continue
        base = " ".join(en.replace("Abyssal", "").replace("abyssal", "").split())
        cand_tid = (
            name_to_id.get(f"{base.lower()} i")
            or name_to_id.get(base.lower())
            or name_to_id.get(f"{base.lower()} ii")
        )
        if cand_tid is not None:
            parents[tid_i] = parents.get(cand_tid, cand_tid)
            abyssal_mapped += 1
    if abyssal_mapped:
        print(f"Mapped {abyssal_mapped} unambiguous abyssal modules via SDE base names.")

    data = {
        "v": build,
        "parents": {str(k): int(parents[k]) for k in sorted(parents)},
    }
    out_path.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8")
    return data


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sde-zip", type=Path, default=CACHE_DIR / "sde.zip")
    ap.add_argument("--download", action="store_true")
    args = ap.parse_args()
    zpath = args.sde_zip
    if args.download or not zpath.is_file():
        print(f"Downloading SDE to {zpath} ...")
        _download_sde(zpath)
    data = generate(zpath)
    print(f"Wrote {OUT_PATH.name}: build={data['v']}, mappings={len(data['parents'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
