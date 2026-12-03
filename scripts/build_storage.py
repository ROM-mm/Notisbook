"""Reempacota o binário oficial do storage em tarball reprodutível e grava o manifesto.

Uso: python3 scripts/build_storage.py --out <diretório> [--arch <plataforma>]
Lê o bloco `engine` e, por plataforma, o ZIP upstream fixado (`archs.<chave>.upstream_zip_*`) do
manifesto, confere o sha256 e gera `notisbook-storage-<versão>-<chave>.tar.gz` (mtime/ordem/owner
fixos, gzip sem timestamp). Sem `--arch`, processa todas as plataformas do manifesto.
Grava `backend/src/notisbook/notislake/storage_manifest.json` (bloco `engine` preservado); duas
execuções dão o mesmo manifesto. Com `--verify-manifest` não grava: confere os tarballs gerados
contra o manifesto versionado. Não compila nada e não usa contêineres.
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
SCHEMA = 4
TIMEOUT_S = 60
_CHUNK = 1024 * 1024
# Folga sobre os ~260 MB do binário; barra ZIP que declara tamanho absurdo.
_MAX_BINARY_BYTES = 1024 * 1024 * 1024


class BuildError(RuntimeError):
    """Falha numa etapa do build do pacote de storage."""


def load_profile() -> SimpleNamespace:
    """Lê versão, bloco `engine` (bruto em `.engine`) e ZIPs upstream por plataforma; não depende do pacote instalado."""
    try:
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        engine = manifest["engine"]
        upstream = {
            arch: {"url": entry["upstream_zip_url"], "sha256": entry["upstream_zip_sha256"]}
            for arch, entry in manifest["archs"].items()
        }
        return SimpleNamespace(version=manifest["version"], engine=engine, upstream=upstream, **engine)
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise BuildError(f"manifesto ilegível (engine/archs.*.upstream_zip_*): {exc!r}") from exc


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


def source_text(profile, arch: str) -> str:
    return (
        "Binário upstream oficial reempacotado sem modificação.\n"
        f"versão: {profile.version}\n"
        f"origem: {profile.upstream[arch]['url']}\n"
        f"zip sha256: {profile.upstream[arch]['sha256']}\n"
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


def package(profile, arch: str, out: Path, work: Path) -> tuple[dict, Path, Path]:
    """Gera o tarball da plataforma em `out/.<nome>.tmp`; devolve (entrada de `archs`, temporário, nome final).

    Quem chama promove o temporário.
    """
    zip_path = work / f"upstream-{arch}.zip"
    download(profile.upstream[arch]["url"], zip_path, profile.upstream[arch]["sha256"])
    binary = extract_binary(zip_path, profile.binary_name)
    zip_path.unlink(missing_ok=True)
    name = f"notisbook-storage-{profile.version}-{arch}.tar.gz"
    tmp = out / f".{name}.tmp"
    try:
        make_tarball(
            tmp,
            [
                (profile.binary_name, binary, 0o755),
                ("SOURCE.txt", source_text(profile, arch).encode(), 0o644),
            ],
            header_name=name,
        )
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return {
        "upstream_zip_url": profile.upstream[arch]["url"],
        "upstream_zip_sha256": profile.upstream[arch]["sha256"],
        "tarball": name,
        "sha256": sha256_of(tmp.read_bytes()),
        "binary": {"name": profile.binary_name, "sha256": sha256_of(binary)},
    }, tmp, out / name


def merge_manifest(entries: dict[str, dict]) -> dict:
    """Manifesto versionado com as entradas de `archs` regeneradas; `engine` e demais plataformas ficam como estão."""
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    manifest["schema"] = SCHEMA
    manifest["archs"].update(entries)
    return manifest


def write_manifest(manifest: dict) -> None:
    tmp = MANIFEST.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, MANIFEST)
    print(f"manifesto gravado em {MANIFEST}", flush=True)


def verify_manifest(entries: dict[str, dict]) -> None:
    """Confere os tarballs gerados contra o manifesto versionado; diverge → falha com o diagnóstico."""
    committed = json.loads(MANIFEST.read_text(encoding="utf-8"))
    failures = []
    for arch, got in entries.items():
        want = committed.get("archs", {}).get(arch, {})
        if got == want:
            print(f"{arch}: tarball confere com o manifesto versionado", flush=True)
            continue
        binary_ok = got["binary"]["sha256"] == want.get("binary", {}).get("sha256")
        failures.append(
            f"  [{arch}] sha256 do tarball esperado: {want.get('sha256')}\n"
            f"  [{arch}] sha256 do tarball obtido:   {got['sha256']}\n"
            f"  [{arch}] sha256 do binário {'confere' if binary_ok else 'também diverge'} com o manifesto"
        )
    if failures:
        raise BuildError(
            "tarball gerado diverge de storage_manifest.json; o manifesto não foi alterado.\n"
            + "\n".join(failures)
            + f"\n  zlib em uso: {zlib.ZLIB_RUNTIME_VERSION}\n"
            "  Causas possíveis: nome/mtime no cabeçalho gzip, parâmetros de compressão ou build da zlib.\n"
            "  Aponte NOTISBOOK_STORAGE_DIST para um tarball já validado."
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True, help="diretório dos tarballs")
    parser.add_argument("--arch", help="só esta plataforma (chave de `archs`); padrão: todas")
    parser.add_argument(
        "--verify-manifest",
        action="store_true",
        help="não grava o manifesto: falha se o tarball gerado divergir do versionado",
    )
    args = parser.parse_args(argv)
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    staged: dict[str, tuple[Path, Path]] = {}
    try:
        profile = load_profile()
        archs = [args.arch] if args.arch else list(profile.upstream)
        unknown = [a for a in archs if a not in profile.upstream]
        if unknown:
            raise BuildError(f"plataforma sem ZIP upstream no manifesto: {unknown[0]} (há: {', '.join(profile.upstream)})")
        entries: dict[str, dict] = {}
        with tempfile.TemporaryDirectory(prefix="notisbook-storage-build-") as tmp:
            for arch in archs:
                entries[arch], tmp_tarball, final = package(profile, arch, out, Path(tmp))
                staged[arch] = (tmp_tarball, final)
        if args.verify_manifest:
            verify_manifest(entries)
        for arch, (tmp_tarball, final) in list(staged.items()):
            os.replace(tmp_tarball, final)
            del staged[arch]
            print(f"gerado {final}", flush=True)
        if not args.verify_manifest:
            write_manifest(merge_manifest(entries))
    except (BuildError, OSError, ValueError) as exc:
        print(f"erro: {exc}", file=sys.stderr)
        return 1
    finally:
        for tmp_tarball, _ in staged.values():
            tmp_tarball.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
