"""Localiza o pacote de storage distribuído, valida contra o manifesto e instala em `<home>/storage/bin/`.

O pacote vem de `$NOTISBOOK_STORAGE_DIST` (alias `$NOTISBOOK_MINIO_DIST`; tarball ou diretório); sem elas, do
diretório padrão `${XDG_DATA_HOME:-~/.local/share}/notisbook/notislake`, onde o `install.sh` o coloca. O sha256
esperado fica em `storage_manifest.json`; nada é instalado se algo divergir. A instalação é atômica por arquivo
(temporário no mesmo diretório + `os.replace`) e idempotente. Não sobe o storage.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from ..config import default_home
from ..platform_support import is_apple_silicon
from .paths import StoragePaths
from .storage_engine import PROFILE

logger = logging.getLogger(__name__)

DIST_ENV = "NOTISBOOK_STORAGE_DIST"
# Alias de compatibilidade (o nome da variável vem do layout anterior); DIST_ENV vence quando as duas existem.
DIST_ENV_ALIAS = "NOTISBOOK_MINIO_DIST"
DEFAULT_DIST_DIR = "~/.local/share/notisbook/notislake"
_XDG_DIST_SUFFIX = ("notisbook", "notislake")
MANIFEST_PATH = Path(__file__).with_name("storage_manifest.json")
_INSTALL_MODE = 0o755
_CHUNK = 1024 * 1024
# Folga sobre os ~260 MB do binário; barra tarball que declara tamanho absurdo.
_MAX_MEMBER_BYTES = 1024 * 1024 * 1024
_ARM64_ARCH = "darwin-arm64"


class BinaryError(Exception):
    """Base dos erros de localização/instalação do binário."""


class BinaryNotInstalledError(BinaryError):
    """Pacote não encontrado: `$NOTISBOOK_STORAGE_DIST` inexistente ou diretório padrão ausente."""


class BinaryIntegrityError(BinaryError):
    """sha256 divergente do manifesto, tarball inseguro/corrompido ou conteúdo incompleto."""


class UnsupportedPlatformError(BinaryError):
    """Sistema/arquitetura sem entrada no manifesto."""


@dataclass(frozen=True)
class InstalledStorage:
    version: str
    binary: Path


def _installed_name(name: str, version: str) -> str:
    return f"{name}-{version}"


def _sha256_stream(src: BinaryIO) -> str:
    digest = hashlib.sha256()
    while chunk := src.read(_CHUNK):
        digest.update(chunk)
    return digest.hexdigest()


def _sha256_file(path: Path) -> str | None:
    """sha256 do arquivo regular, ou None se ausente/ilegível/não regular."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as handle:
            return _sha256_stream(handle)
    except OSError:
        return None


def _invalid_manifest(detail: str) -> BinaryError:
    return BinaryError(f"manifesto inválido em {MANIFEST_PATH}: {detail}")


def _require_str(container: object, key: str, where: str) -> str:
    value = container.get(key) if isinstance(container, dict) else None
    if not isinstance(value, str) or not value:
        raise _invalid_manifest(f"'{where}{key}' ausente ou não é texto")
    return value


def _load_manifest() -> dict:
    try:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BinaryError(f"manifesto ilegível em {MANIFEST_PATH}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise _invalid_manifest("raiz não é um objeto")
    version = _require_str(manifest, "version", "")
    # A versão compõe o nome do arquivo instalado; separadores escapariam de <home>/storage/bin.
    if "/" in version or "\\" in version or version in (".", "..") or "\x00" in version:
        raise _invalid_manifest("'version' contém caracteres inválidos")
    if version != PROFILE.version:
        raise _invalid_manifest(f"'version' {version} difere da versão do perfil do motor ({PROFILE.version})")
    if not isinstance(manifest.get("archs"), dict):
        raise _invalid_manifest("'archs' ausente ou não é objeto")
    return manifest


def _host_arch() -> str | None:
    """Arquitetura do manifesto para este host; só Apple silicon (nativo ou sob Rosetta) é suportado."""
    return _ARM64_ARCH if is_apple_silicon() else None


def _arch_entry(manifest: dict) -> dict:
    arch = _host_arch()
    entry = manifest["archs"].get(arch) if arch else None
    if not isinstance(entry, dict):
        raise UnsupportedPlatformError(f"sem binário de storage para '{platform.system()}/{platform.machine()}'")
    where = f"archs.{arch}."
    _require_str(entry, "tarball", where)
    _require_str(entry, "sha256", where)
    binary_entry = entry.get("binary")
    if _require_str(binary_entry, "name", f"{where}binary.") != PROFILE.binary_name:
        raise _invalid_manifest(f"'{where}binary.name' difere do binário do perfil do motor")
    _require_str(binary_entry, "sha256", f"{where}binary.")
    return entry


def default_dist_dir() -> Path:
    """Diretório padrão do pacote: `$XDG_DATA_HOME/notisbook/notislake` ou `~/.local/share/notisbook/notislake`."""
    xdg = Path(os.environ.get("XDG_DATA_HOME", "").strip()).expanduser()
    # A spec XDG manda ignorar valor relativo (inclui o vazio, que vira ".").
    if xdg.is_absolute():
        return xdg.joinpath(*_XDG_DIST_SUFFIX)
    return Path(DEFAULT_DIST_DIR).expanduser()


def _resolve_dist() -> Path:
    var, raw = DIST_ENV, os.environ.get(DIST_ENV, "").strip()
    if not raw:
        var, raw = DIST_ENV_ALIAS, os.environ.get(DIST_ENV_ALIAS, "").strip()
    if not raw:
        dist = default_dist_dir()
        if not dist.exists():
            raise BinaryNotInstalledError(f"storage package not found: looked in {dist}; set {DIST_ENV} to the package directory or tarball")
        return dist
    dist = Path(raw).expanduser()
    if not dist.exists():
        raise BinaryNotInstalledError(f"binário não instalado: {var}={dist} não existe")
    return dist


def _expect(sha: str, expected: str, label: str) -> None:
    if sha != expected:
        raise BinaryIntegrityError(f"sha256 de {label} diverge do manifesto")


def _write_error(bin_dir: Path, exc: OSError) -> BinaryError:
    return BinaryError(f"não foi possível gravar em {bin_dir}: {exc}")


def _guard_write(bin_dir: Path, op, *args) -> None:
    try:
        op(*args)
    except OSError as exc:
        raise _write_error(bin_dir, exc) from exc


def _new_temp(bin_dir: Path, name: str) -> tuple[BinaryIO, Path]:
    try:
        fd, tmp_name = tempfile.mkstemp(dir=bin_dir, prefix=f".{name}-", suffix=".tmp")
    except OSError as exc:
        raise _write_error(bin_dir, exc) from exc
    return os.fdopen(fd, "wb"), Path(tmp_name)


def _stage_stream(src: BinaryIO, bin_dir: Path, name: str, expected: str) -> Path:
    """Copia `src` para um temporário calculando o sha256 do que foi gravado; devolve o temporário verificado.

    Erro de leitura de `src` sai como veio (OSError); erro de escrita no destino vira `BinaryError`.
    """
    out, tmp = _new_temp(bin_dir, name)
    try:
        digest = hashlib.sha256()
        with out:
            while chunk := src.read(_CHUNK):
                digest.update(chunk)
                _guard_write(bin_dir, out.write, chunk)
            _guard_write(bin_dir, out.flush)
            _guard_write(bin_dir, os.fsync, out.fileno())
        _expect(digest.hexdigest(), expected, name)
        _guard_write(bin_dir, os.chmod, tmp, _INSTALL_MODE)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def _safe_member_name(name: str) -> str | None:
    """Nome normalizado do membro, ou None se absoluto, com `..`, barra invertida ou NUL."""
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        return None
    parts = [p for p in PurePosixPath(name).parts if p != "."]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


def _stage_from_tarball(tarball: Path, bin_dir: Path, entry: dict, wanted: list[str]) -> dict[str, Path]:
    """Valida todos os membros e extrai só os `wanted` (arquivos regulares) para temporários verificados."""
    staged: dict[str, Path] = {}
    try:
        with tarfile.open(tarball, "r:gz") as tar:
            for member in tar:
                name = _safe_member_name(member.name)
                if name is None or not (member.isreg() or member.isdir()):
                    raise BinaryIntegrityError(f"tarball recusado: membro inseguro '{member.name}'")
                if name not in wanted or not member.isreg():
                    continue
                if name in staged or member.size > _MAX_MEMBER_BYTES:
                    raise BinaryIntegrityError(f"tarball recusado: membro '{name}' duplicado ou grande demais")
                src = tar.extractfile(member)
                if src is None:
                    raise BinaryIntegrityError(f"tarball recusado: '{name}' ilegível")
                with src:
                    staged[name] = _stage_stream(src, bin_dir, name, entry["binary"]["sha256"])
        missing = [n for n in wanted if n not in staged]
        if missing:
            raise BinaryIntegrityError(f"tarball sem os binários esperados: {', '.join(missing)}")
    except (tarfile.TarError, EOFError, OSError) as exc:
        _discard(staged)
        raise BinaryIntegrityError(f"tarball ilegível: {exc}") from exc
    except BaseException:
        _discard(staged)
        raise
    return staged


def _stage_from_directory(dist: Path, bin_dir: Path, entry: dict, wanted: list[str]) -> dict[str, Path]:
    staged: dict[str, Path] = {}
    try:
        for name in wanted:
            source = dist / name
            if source.is_symlink() or not source.is_file():
                raise BinaryIntegrityError(f"{name} ausente (ou não é arquivo regular) em {dist}")
            with source.open("rb") as src:
                staged[name] = _stage_stream(src, bin_dir, name, entry["binary"]["sha256"])
    except OSError as exc:
        # Escritas já viram BinaryError em _guard_write; um OSError aqui é leitura da origem.
        _discard(staged)
        raise BinaryIntegrityError(f"origem ilegível em {dist}: {exc}") from exc
    except BaseException:
        _discard(staged)
        raise
    return staged


def _discard(staged: dict[str, Path]) -> None:
    for tmp in staged.values():
        tmp.unlink(missing_ok=True)


def _find_tarball(dist: Path, entry: dict) -> Path | None:
    """Tarball a usar: o próprio `dist` (arquivo) ou o do manifesto dentro do diretório; None = binários soltos."""
    if dist.is_file():
        return dist
    candidate = dist / entry["tarball"]
    return candidate if candidate.is_file() else None


def _prune_other_versions(bin_dir: Path, keep: str) -> None:
    """Apaga `<binário>-*` de outras versões (só arquivos regulares do diretório); falha vira aviso."""
    try:
        entries = list(bin_dir.iterdir())
    except OSError as exc:
        logger.warning("storage: não foi possível listar %s para limpar versões antigas (%s)", bin_dir, exc)
        return
    for entry in entries:
        if entry.name == keep or not entry.name.startswith(f"{PROFILE.binary_name}-"):
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            entry.unlink()
        except OSError as exc:
            logger.warning("storage: não foi possível apagar o binário antigo %s (%s)", entry.name, exc)


def install(home: Path | None = None) -> InstalledStorage:
    """Instala o binário em `<home>/storage/bin/<nome>-<versão>` (0755) e devolve o caminho.

    Levanta `BinaryNotInstalledError` (pacote ausente), `BinaryIntegrityError` (divergência; nada é
    instalado), `UnsupportedPlatformError` ou `BinaryError` (manifesto inválido ou falha de escrita
    em `<home>/storage/bin`). Só reinstala se faltar ou divergir do manifesto.
    """
    manifest = _load_manifest()
    entry = _arch_entry(manifest)
    version = manifest["version"]
    name = PROFILE.binary_name
    bin_dir = StoragePaths.for_home(home if home is not None else default_home()).bin
    target = bin_dir / _installed_name(name, version)

    if _sha256_file(target) != entry["binary"]["sha256"]:
        print(f"Installing storage {version}...", file=sys.stderr, flush=True)
        dist = _resolve_dist()
        try:
            bin_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _write_error(bin_dir, exc) from exc
        tarball = _find_tarball(dist, entry)
        if tarball is not None:
            try:
                with tarball.open("rb") as handle:
                    digest = _sha256_stream(handle)
            except OSError as exc:
                raise BinaryIntegrityError(f"tarball ilegível: {exc}") from exc
            _expect(digest, entry["sha256"], f"tarball {tarball.name}")
            staged = _stage_from_tarball(tarball, bin_dir, entry, [name])
        else:
            if dist.is_dir() and not (dist / name).exists():
                raise BinaryNotInstalledError(
                    f"pacote do storage ausente: esperado {entry['tarball']} em {dist}"
                )
            staged = _stage_from_directory(dist, bin_dir, entry, [name])
        try:
            _guard_write(bin_dir, os.replace, staged[name], target)
        finally:
            _discard({n: t for n, t in staged.items() if t.exists()})
        logger.info("storage: instalado %s em %s", name, bin_dir)
        print("Storage ready", file=sys.stderr, flush=True)

    if (target.stat().st_mode & 0o777) != _INSTALL_MODE:
        _guard_write(bin_dir, os.chmod, target, _INSTALL_MODE)
    _prune_other_versions(bin_dir, target.name)
    return InstalledStorage(version=version, binary=target)
