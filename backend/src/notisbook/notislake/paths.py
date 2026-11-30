"""Layout do storage local em `NOTISBOOK_HOME`: `<home>/storage/{bin,data,logs,run,credentials.json}`."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

STORAGE_DIR = "storage"
LOCK_NAME = "notislake.lock"


@dataclass(frozen=True)
class StoragePaths:
    root: Path

    @classmethod
    def for_home(cls, home: Path) -> StoragePaths:
        return cls(home / STORAGE_DIR)

    @property
    def bin(self) -> Path:
        return self.root / "bin"

    @property
    def run(self) -> Path:
        return self.root / "run"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def lock(self) -> Path:
        return self.run / LOCK_NAME

    @property
    def pidfile(self) -> Path:
        return self.run / "storage.pid"

    @property
    def log(self) -> Path:
        return self.logs / "storage.log"

    @property
    def layout_marker(self) -> Path:
        return self.run / "layout.state"

    @property
    def credentials(self) -> Path:
        return self.root / "credentials.json"
