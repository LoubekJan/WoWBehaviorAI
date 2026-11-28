"""Bounded, reloadable metadata for the complete local client wardrobe."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from threading import RLock

from .models import strict_json

MAX_CATALOG_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class CatalogSnapshot:
    data: dict
    equipment_keys: frozenset


class CatalogStore:
    def __init__(self, path: Path):
        self.path = path
        self._signature = None
        self._snapshot = None
        self._lock = RLock()

    @staticmethod
    def signature(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def load(self) -> CatalogSnapshot:
        # Stat on every request: a removed/replaced catalog must never retain
        # stale equipment authorization, even when a draft is already open.
        with self._lock:
            info = self.path.stat()
            signature = self.signature(info)
            if info.st_size > MAX_CATALOG_BYTES:
                raise ValueError("catalog size")
            if signature == self._signature:
                return self._snapshot
            with self.path.open('rb') as stream:
                raw = stream.read(MAX_CATALOG_BYTES + 1)
                read_signature = self.signature(os.fstat(stream.fileno()))
            # Windows stat/fstat can disagree on ctime (creation/change time).
            # Compare descriptor identity/size/mtime; use the consistent path
            # ctime before/after reading and for cache invalidation.
            if (len(raw) > MAX_CATALOG_BYTES or read_signature[:4] != signature[:4]
                    or self.signature(self.path.stat()) != signature):
                raise ValueError("catalog changed during read")
            catalog = strict_json(raw)
            if (not isinstance(catalog, dict) or catalog.get("schema_version") != 1
                    or not catalog.get("races") or not isinstance(catalog.get("equipment"), list)
                    or len(catalog["equipment"]) > 100000):
                raise ValueError("catalog schema")
            keys = frozenset((row.get("slot"), row.get("item_id"), row.get("display_id"))
                             for row in catalog["equipment"])
            snapshot = CatalogSnapshot(catalog, keys)
            self._signature, self._snapshot = signature, snapshot
            return snapshot
