"""Calcula os sha256 das extensões DuckDB publicadas e grava/confere `extensions.json`.

Uso: python3 scripts/build_duckdb_extensions.py [--check]
Para cada versão e extensão do manifesto e cada plataforma suportada, baixa
`<base_url>/v<versão>/<plataforma>/<extensão>.duckdb_extension.gz`, calcula `sha256_gz` (arquivo
baixado) e `sha256_ext` (conteúdo descompactado, como o installer confere) e regrava o manifesto.
Com `--check` não grava: sai com 1 se o manifesto divergir dos downloads. Só stdlib.
"""

from __future__ import annotations

import argparse
import ast
import gzip
import hashlib
import json
import os
import sys
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "backend" / "src" / "notisbook" / "runtimes" / "duckdb" / "extensions.json"
BACKEND_PLATFORMS_SOURCE = ROOT / "backend" / "src" / "notisbook" / "runtimes" / "duckdb" / "manifest.py"
# Mesmos nomes de plataforma do DuckDB que `runtimes/duckdb/manifest.py` devolve em `platform_key()`.
PLATFORMS = ("osx_arm64", "linux_amd64", "linux_arm64")
TIMEOUT_S = 60
# extensions.duckdb.org responde 403 ao User-Agent padrão do urllib.
USER_AGENT = "notisbook-build-duckdb-extensions"
WORKERS = 6
_CHUNK = 1024 * 1024


class BuildError(RuntimeError):
    """Falha ao baixar ou ao calcular os hashes de uma extensão."""


def backend_platforms() -> set[str]:
    """Nomes de plataforma de `_DUCKDB_PLATFORMS`, lidos do fonte do backend sem importar `notisbook`."""
    tree = ast.parse(BACKEND_PLATFORMS_SOURCE.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_DUCKDB_PLATFORMS" for t in node.targets):
            return set(ast.literal_eval(node.value).values())
    raise BuildError(f"_DUCKDB_PLATFORMS não encontrado em {BACKEND_PLATFORMS_SOURCE}")


def check_platforms() -> None:
    """Falha se `PLATFORMS` divergir das plataformas que o backend resolve em `platform_key()`."""
    backend = backend_platforms()
    if set(PLATFORMS) != backend:
        raise BuildError(f"PLATFORMS {sorted(PLATFORMS)} diverge de _DUCKDB_PLATFORMS {sorted(backend)}")


def url_for(base_url: str, version: str, platform: str, name: str) -> str:
    # Mesmo padrão de `Manifest.url` em runtimes/duckdb/manifest.py.
    return f"{base_url}/v{version}/{platform}/{name}.duckdb_extension.gz"


def digests_of(url: str, work: Path) -> dict[str, str]:
    """Baixa `url` para `work` e devolve `sha256_gz` (do .gz) e `sha256_ext` (do conteúdo descompactado)."""
    gz_path = work / "ext.gz"
    gz_hash = hashlib.sha256()
    ext_hash = hashlib.sha256()
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as resp, gz_path.open("wb") as out:
            while chunk := resp.read(_CHUNK):
                gz_hash.update(chunk)
                out.write(chunk)
        with gzip.open(gz_path, "rb") as source:
            while chunk := source.read(_CHUNK):
                ext_hash.update(chunk)
    except (OSError, EOFError) as exc:
        raise BuildError(f"{url}: {exc}") from exc
    return {"sha256_gz": gz_hash.hexdigest(), "sha256_ext": ext_hash.hexdigest()}


def _compute(job: tuple[str, str, str, str]) -> tuple[tuple[str, str, str], dict[str, str]]:
    base_url, version, name, platform = job
    url = url_for(base_url, version, platform, name)
    print(f"baixando {url}", flush=True)
    with tempfile.TemporaryDirectory(prefix="notisbook-duckdb-ext-") as tmp:
        return (version, name, platform), digests_of(url, Path(tmp))


def compute_all(manifest: dict) -> dict[tuple[str, str, str], dict[str, str]]:
    jobs = [
        (manifest["base_url"].rstrip("/"), version, name, platform)
        for version, entry in manifest["versions"].items()
        for name in entry["extensions"]
        for platform in PLATFORMS
    ]
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        return dict(pool.map(_compute, jobs))


def _reject_unknown_keys(manifest: dict) -> None:
    """O layout é fechado: chave fora dele seria descartada em silêncio ao regravar o manifesto."""
    unknown = [k for k in manifest if k not in ("base_url", "versions")]
    for version, entry in manifest["versions"].items():
        unknown += [f"{version}.{k}" for k in entry if k != "extensions"]
        for name, plats in entry["extensions"].items():
            unknown += [f"{version}.{name}.{k}" for k in plats if k not in PLATFORMS]
    if unknown:
        raise BuildError(f"extensions.json tem chaves fora do layout suportado: {', '.join(unknown)}")


def render(manifest: dict, computed: dict[tuple[str, str, str], dict[str, str]]) -> str:
    """JSON no layout versionado: uma linha por extensão, plataformas na ordem de `PLATFORMS`."""
    _reject_unknown_keys(manifest)
    lines = ["{", f'  "base_url": {json.dumps(manifest["base_url"])},', '  "versions": {']
    versions = list(manifest["versions"])
    for vi, version in enumerate(versions):
        names = list(manifest["versions"][version]["extensions"])
        lines += [f'    "{version}": {{', '      "extensions": {']
        for ni, name in enumerate(names):
            plats = {p: computed[(version, name, p)] for p in PLATFORMS}
            comma = "," if ni < len(names) - 1 else ""
            lines.append(f"        {json.dumps(name)}: {json.dumps(plats)}{comma}")
        lines += ["      }", "    }" + ("," if vi < len(versions) - 1 else "")]
    lines += ["  }", "}"]
    return "\n".join(lines) + "\n"


def diff_against(manifest: dict, computed: dict[tuple[str, str, str], dict[str, str]]) -> list[str]:
    problems = []
    for (version, name, platform), got in computed.items():
        want = manifest["versions"][version]["extensions"][name].get(platform)
        if want != got:
            problems.append(f"{version} {name} {platform}: manifesto {want} != download {got}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="não grava: falha se o manifesto divergir dos downloads")
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        if args.check:
            check_platforms()
        computed = compute_all(manifest)
        if args.check:
            problems = diff_against(manifest, computed)
            if problems:
                raise BuildError("extensions.json diverge dos downloads:\n  " + "\n  ".join(problems))
            print(f"extensions.json confere com os downloads ({len(computed)} pares)", flush=True)
            return 0
        tmp = MANIFEST.with_suffix(".json.tmp")
        tmp.write_text(render(manifest, computed), encoding="utf-8")
        os.replace(tmp, MANIFEST)
        print(f"manifesto gravado em {MANIFEST} ({len(computed)} pares)", flush=True)
    except (BuildError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"erro: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
