"""Reempacota o binário oficial do storage em tarball reprodutível e grava o manifesto.

Uso: python3 scripts/build_storage.py --out <diretório>
Lê os dados do motor do bloco `engine` do manifesto (preservado na gravação), baixa o ZIP upstream
fixado, confere o sha256 e gera
`notisbook-storage-<versão>-darwin-arm64.tar.gz` (mtime/ordem/owner fixos, gzip sem timestamp).
Grava `backend/src/notisbook/notislake/storage_manifest.json`; duas execuções dão o mesmo manifesto.
Com `--verify-manifest` não grava: confere o tarball gerado contra o manifesto versionado.
Não compila nada e não usa contêineres.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
NOTISLAKE = ROOT / "backend" / "src" / "notisbook" / "notislake"
MANIFEST = NOTISLAKE / "storage_manifest.json"
ARCH = "darwin-arm64"
SCHEMA = 3
TIMEOUT_S = 60
_CHUNK = 1024 * 1024
# Folga sobre os ~260 MB do binário; barra ZIP que declara tamanho absurdo.
_MAX_BINARY_BYTES = 1024 * 1024 * 1024


class BuildError(RuntimeError):
    """Falha numa etapa do build do pacote de storage."""


def load_profile() -> SimpleNamespace:
    """Lê versão e dados do motor do manifesto (bloco bruto em `.engine`); não depende do pacote instalado."""
    try:
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        engine = manifest["engine"]
        return SimpleNamespace(version=manifest["version"], engine=engine, **engine)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise BuildError(f"bloco 'engine' do manifesto ilegível: {exc!r}") from exc


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def download(url: str, dest: Path, expected_sha: str) -> None:
    """Baixa para `dest` e só aceita se o sha256 bater com o fixado."""
    print(f"baixando {url}", flush=True)
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_S) as resp, dest.open("wb") as out:
            while chunk := resp.read(_CHUNK):
                digest.update(chunk)
                out.write(chunk)
    except OSError as exc:
        raise BuildError(f"download falhou: {exc}") from exc
    if digest.hexdigest() != expected_sha:
        raise BuildError(f"sha256 do ZIP diverge do fixado ({digest.hexdigest()} != {expected_sha})")


def extract_binary(zip_path: Path, name: str) -> bytes:
    try:
        with zipfile.ZipFile(zip_path) as zf:
            info = zf.getinfo(name)
            if info.file_size > _MAX_BINARY_BYTES:
                raise BuildError(f"'{name}' grande demais no ZIP")
            return zf.read(info)
    except (KeyError, zipfile.BadZipFile) as exc:
        raise BuildError(f"ZIP sem o binário '{name}' ou inválido: {exc}") from exc


def source_text(profile) -> str:
    return (
        "Binário upstream oficial reempacotado sem modificação.\n"
        f"versão: {profile.version}\n"
        f"origem: {profile.upstream_zip_url}\n"
        f"zip sha256: {profile.upstream_zip_sha256}\n"
        f"fonte: {profile.upstream_source_url}\n"
    )


def make_tarball(dest: Path, members: list[tuple[str, bytes, int]], header_name: str) -> None:
    """Escreve o tar.gz de forma determinística (mtime/uid/gid/owner fixos, ordem fixa).

    `header_name` é o nome final do pacote e vai no campo FNAME do cabeçalho gzip (sem `.gz`);
    ele entra no sha256, então não pode derivar do caminho temporário de `dest`.
    """
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, data, mode in members:
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), mode, 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(data))
    with dest.open("wb") as fh, gzip.GzipFile(
        filename=header_name, fileobj=fh, mode="wb", mtime=0, compresslevel=9
    ) as gz:
        gz.write(raw.getvalue())


def package(profile, engine: dict, out: Path, work: Path) -> tuple[dict, Path, Path]:
    """Gera o tarball em `out/.<nome>.tmp`; devolve (manifesto, temporário, nome final). Quem chama o promove."""
    zip_path = work / "upstream.zip"
    download(profile.upstream_zip_url, zip_path, profile.upstream_zip_sha256)
    binary = extract_binary(zip_path, profile.binary_name)
    name = f"notisbook-storage-{profile.version}-{ARCH}.tar.gz"
    tmp = out / f".{name}.tmp"
    try:
        make_tarball(
            tmp,
            [
                (profile.binary_name, binary, 0o755),
                ("SOURCE.txt", source_text(profile).encode(), 0o644),
            ],
            header_name=name,
        )
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return {
        "schema": SCHEMA,
        "engine": engine,
        "version": profile.version,
        "archs": {
            ARCH: {
                "tarball": name,
                "sha256": sha256_of(tmp.read_bytes()),
                "binary": {"name": profile.binary_name, "sha256": sha256_of(binary)},
            }
        },
    }, tmp, out / name


def write_manifest(manifest: dict) -> None:
    tmp = MANIFEST.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, MANIFEST)
    print(f"manifesto gravado em {MANIFEST}", flush=True)


def verify_manifest(manifest: dict) -> None:
    """Confere o tarball gerado contra o manifesto versionado; diverge → falha com o diagnóstico."""
    committed = json.loads(MANIFEST.read_text())
    if manifest == committed:
        print("tarball confere com o manifesto versionado", flush=True)
        return
    got = manifest["archs"][ARCH]
    want = committed.get("archs", {}).get(ARCH, {})
    binary_ok = got["binary"]["sha256"] == want.get("binary", {}).get("sha256")
    raise BuildError(
        "tarball gerado diverge de storage_manifest.json; o manifesto não foi alterado.\n"
        f"  sha256 do tarball esperado: {want.get('sha256')}\n"
        f"  sha256 do tarball obtido:   {got['sha256']}\n"
        f"  sha256 do binário {'confere' if binary_ok else 'também diverge'} com o manifesto\n"
        f"  zlib em uso: {zlib.ZLIB_RUNTIME_VERSION}\n"
        "  Causas possíveis: nome/mtime no cabeçalho gzip, parâmetros de compressão ou build da zlib.\n"
        "  Aponte NOTISBOOK_STORAGE_DIST para um tarball já validado."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True, help="diretório do tarball")
    parser.add_argument(
        "--verify-manifest",
        action="store_true",
        help="não grava o manifesto: falha se o tarball gerado divergir do versionado",
    )
    args = parser.parse_args(argv)
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    staged: Path | None = None
    try:
        profile = load_profile()
        with tempfile.TemporaryDirectory(prefix="notisbook-storage-build-") as tmp:
            manifest, staged, final = package(profile, profile.engine, out, Path(tmp))
        if args.verify_manifest:
            verify_manifest(manifest)
        os.replace(staged, final)
        staged = None
        print(f"gerado {final}", flush=True)
        if not args.verify_manifest:
            write_manifest(manifest)
    except (BuildError, OSError, ValueError) as exc:
        print(f"erro: {exc}", file=sys.stderr)
        return 1
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
