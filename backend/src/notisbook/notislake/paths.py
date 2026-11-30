"""Layout do storage local em `NOTISBOOK_HOME`: `<home>/storage/{bin,data,logs,run,migration,backup,credentials.json}`."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .legacy_storage import LEGACY_HOME_DIR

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

    @property
    def migration(self) -> Path:
        return self.root / "migration"

    @property
    def migration_state(self) -> Path:
        return self.migration / "state.json"

    @property
    def backup(self) -> Path:
        """Destino da pasta do layout anterior após a migração; nunca é apagado automaticamente."""
        return self.root / "backup"


def legacy_root(home: Path) -> Path:
    """Pasta do layout anterior; só migração e lock de compatibilidade a usam."""
    return home / LEGACY_HOME_DIR


def legacy_lock(home: Path) -> Path:
    """Flock do app anterior: um app antigo aberto no mesmo home ainda precisa excluir o novo."""
    return legacy_root(home) / "run" / LOCK_NAME


def legacy_credentials(home: Path) -> Path:
    return legacy_root(home) / "credentials.json"
