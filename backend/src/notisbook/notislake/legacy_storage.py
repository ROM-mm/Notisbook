"""Storage do layout anterior (v0.16.0): binário registrado, argv/env do servidor temporário e órfãos.

Junto de `legacy_storage.json`, é o único módulo do backend que conhece o fornecedor anterior; só a
migração o usa. O binário não é mais distribuído: o que está em `<home>/minio/bin/` precisa bater com o
sha256 registrado, senão a migração não o executa.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import psutil

from ..platform_support import is_apple_silicon

# Pasta do layout da v0.16.0 dentro do home; só a migração a lê e a move para `storage/backup`.
LEGACY_HOME_DIR = "minio"

MANIFEST_PATH = Path(__file__).with_name("legacy_storage.json")
_BINARY_PREFIX = "minio"
_ARCH = "darwin-arm64"
_CHUNK = 1024 * 1024
_ENV_PREFIXES = ("MINIO_", "MC_")


class LegacyBinaryError(Exception):
    """Binário legado ausente ou divergente do sha256 registrado; a mensagem traz a recuperação manual."""


@dataclass(frozen=True)
class LegacyBinary:
    path: Path
    tag: str


def _entry() -> tuple[dict, str]:
    try:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        return manifest["archs"][_ARCH], manifest["tag"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise LegacyBinaryError(f"the previous storage manifest {MANIFEST_PATH} could not be read ({type(exc).__name__})") from None


def _sha256(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(_CHUNK):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def locate_binary(legacy_root: Path) -> LegacyBinary:
    """Binário `<legacy_root>/bin/<nome>-<tag>` conferido pelo sha256 registrado.

    Levanta `LegacyBinaryError` se o host não é darwin-arm64, o arquivo falta ou o sha diverge.
    """
    if not is_apple_silicon():
        raise LegacyBinaryError("no legacy storage binary is registered for this platform")
    entry, tag = _entry()
    try:
        expected = entry["minio"]["sha256"]
    except (KeyError, TypeError):
        raise LegacyBinaryError(f"the previous storage manifest {MANIFEST_PATH} has no checksum for this platform") from None
    path = legacy_root / "bin" / f"{_BINARY_PREFIX}-{tag}"
    actual = _sha256(path)
    if actual == expected:
        return LegacyBinary(path=path, tag=tag)
    reason = "is missing" if actual is None else "does not match the registered checksum"
    raise LegacyBinaryError(
        f"the previous storage binary {path} {reason}. Your data in {legacy_root / 'data'} is untouched. "
        f"To recover, restore the binary {path.name} (sha256 {expected}) from the Notisbook v0.16.0 "
        f"release package into {path.parent}, then press Retry."
    )


def server_argv(binary: Path, data_dir: Path, api_port: int, console_port: int, host: str) -> list[str]:
    return [
        str(binary), "server", str(data_dir),
        "--address", f"{host}:{api_port}",
        "--console-address", f"{host}:{console_port}",
    ]  # fmt: skip


def server_env(user: str, password: str) -> dict[str, str]:
    """Ambiente do servidor temporário: sem variáveis do motor herdadas; a credencial existe só aqui."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(_ENV_PREFIXES)}
    env["MINIO_ROOT_USER"] = user
    env["MINIO_ROOT_PASSWORD"] = password
    return env


def find_orphans(data_dir: Path) -> Iterator[psutil.Process]:
    """Servidores legados vivos que usam `data_dir` (sobra de uma migração interrompida à força)."""
    target = str(data_dir)
    real = os.path.realpath(target)
    for proc in psutil.process_iter(["pid", "cmdline"]):
        cmd = proc.info.get("cmdline") or []
        if proc.pid == os.getpid() or "server" not in cmd or not os.path.basename(cmd[0]).startswith(_BINARY_PREFIX):
            continue
        if any(a == target or (a.startswith("/") and os.path.realpath(a) == real) for a in cmd[1:]):
            yield proc
