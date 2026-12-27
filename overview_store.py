"""Named overview-pack repository. Pattern: fittings_store.py (schema-versioned
atomic JSON in app_dir; a file from a newer FCTool is left untouched on disk
with saves blocked, while only a corrupt file is backed up aside as .corrupt
and the store degrades to empty rather than raising out of the constructor)."""
from __future__ import annotations

import os
import shutil
import time
import uuid
from dataclasses import dataclass

from app_io import atomic_write_json, load_json_safe
from app_log import get_logger
from app_path import app_dir
import overview_schema as osch

log = get_logger(__name__)

SCHEMA_VERSION = 1
DEFAULT_FILENAME = "overview_packs.json"


@dataclass
class PackRecord:
    pack_id: str
    name: str
    pack: osch.OverviewPack
    source: str = "editor"        # "editor" | "imported:<file>" | "dat:<account>"
    notes: str = ""
    created: float = 0.0
    modified: float = 0.0
    fingerprint: str = ""


class OverviewStore:
    def __init__(self, path=None):
        self.path = path or os.path.join(app_dir(), DEFAULT_FILENAME)
        self._packs = {}          # pack_id -> raw dict
        self.save_blocked: bool = False
        self.load_status: str = "missing"
        self.backup_path: str | None = None
        self._load()

    # -- persistence --------------------------------------------------------
    def _load(self):
        self._packs = {}
        res = load_json_safe(
            self.path,
            max_version=SCHEMA_VERSION,
            version_key="schema",
            require_dict=True,
        )
        self.save_blocked = bool(res.save_blocked)
        self.load_status = res.status
        self.backup_path = res.backup_path
        if res.status != "ok" or not isinstance(res.data, dict):
            if res.status == "corrupt":
                log.warning(
                    "overview pack store %s is corrupt (%s); backed up to %s and starting empty",
                    self.path, res.error, res.backup_path,
                )
            elif res.status == "unreadable":
                log.warning(
                    "overview pack store %s could not be read (%s); starting empty and blocking saves",
                    self.path, res.error,
                )
            elif res.status == "newer_version":
                log.warning(
                    "overview pack store %s (%s) is newer than this FCTool supports (%s); "
                    "leaving file untouched and blocking saves",
                    self.path, res.error, SCHEMA_VERSION,
                )
            return
        self._packs = dict(res.data.get("packs", {}))

    def _save(self):
        if getattr(self, "save_blocked", False):
            log.warning(
                "overview pack store save skipped for %s (load status: %s)",
                self.path,
                getattr(self, "load_status", "blocked"),
            )
            return
        atomic_write_json(self.path, {
            "schema": SCHEMA_VERSION,
            "packs": self._packs,
        }, indent=2, ensure_ascii=False)

    # -- record mapping -------------------------------------------------------
    def _to_record(self, pack_id, raw):
        return PackRecord(
            pack_id=pack_id,
            name=raw.get("name", ""),
            pack=osch.from_wire(raw.get("wire", {})),
            source=raw.get("source", "editor"),
            notes=raw.get("notes", ""),
            created=raw.get("created", 0.0),
            modified=raw.get("modified", 0.0),
            fingerprint=raw.get("fingerprint", ""),
        )

    # -- API ------------------------------------------------------------------
    def list_packs(self):
        recs = [self._to_record(pid, raw) for pid, raw in self._packs.items()]
        return sorted(recs, key=lambda r: r.name.casefold())

    def get_pack(self, pack_id):
        raw = self._packs.get(pack_id)
        return self._to_record(pack_id, raw) if raw else None

    def add_pack(self, name, pack, source="editor", notes=""):
        pack_id = uuid.uuid4().hex[:12]
        now = time.time()
        self._packs[pack_id] = {
            "name": name,
            "wire": osch.to_wire(pack),
            "source": source,
            "notes": notes,
            "created": now,
            "modified": now,
            "fingerprint": osch.fingerprint(pack),
        }
        self._save()
        return self.get_pack(pack_id)

    def update_pack(self, pack_id, pack=None, name=None, notes=None):
        raw = self._packs[pack_id]
        if pack is not None:
            raw["wire"] = osch.to_wire(pack)
            raw["fingerprint"] = osch.fingerprint(pack)
        if name is not None:
            raw["name"] = name
        if notes is not None:
            raw["notes"] = notes
        raw["modified"] = time.time()
        self._save()
        return self.get_pack(pack_id)

    def duplicate_pack(self, pack_id):
        src = self.get_pack(pack_id)
        return self.add_pack(src.name + " (copy)", src.pack,
                             source=src.source, notes=src.notes)

    def delete_pack(self, pack_id):
        self._packs.pop(pack_id, None)
        self._save()
