"""Leitura do spec de um projeto SDP (`spark-pipelines`): achar, validar e extrair o que o Notisbook usa.

Espelha as regras do `pyspark.pipelines.cli` 4.1 (chaves de topo permitidas, globs de `libraries`), mas
o spec é achado pelo CONTEÚDO, só na raiz da pasta, e pode ter qualquer nome `.yml`/`.yaml`. Só leitura:
nenhuma função aqui escreve em disco ou abre rede. Erros de projeto viram `SpecError` com a causa em pt-BR.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from ..notislake.locations import bucket_of, valid_bucket_name

ALLOWED_KEYS = frozenset({"name", "storage", "catalog", "database", "schema", "configuration", "libraries"})
IDENTIFYING_KEYS = ("name", "storage")
SPEC_SUFFIXES = (".yml", ".yaml")
DEPLOY_TARGET_KEY = "notisbook.deploy.target"
MAX_SPEC_BYTES = 1 << 20
_GLOB_MAGIC = "*?["

# Configs que o Notisbook define; o Spark rejeita as estáticas em `configuration:` e as demais quebrariam o catálogo.
MANAGED_CONF_KEYS = frozenset(
    {
        "spark.sql.warehouse.dir",
        "spark.sql.catalogImplementation",
        "spark.driver.bindAddress",
        "spark.driver.host",
        "spark.remote",
        "spark.master",
    }
)
MANAGED_CONF_PREFIXES = ("spark.sql.catalog.", "spark.hadoop.fs.s3a.", "spark.hadoop.fs.s3.", "spark.hadoop.fs.s3n.")


class SpecError(Exception):
    """Projeto SDP inválido; a mensagem (pt-BR) cita a causa e é própria para o usuário."""


def _read_mapping(path: Path) -> dict[str, Any] | None:
    """Conteúdo YAML do arquivo como dicionário; `None` se não for legível, YAML válido ou mapeamento."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_SPEC_BYTES:
            return None
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _is_spec(data: Mapping[str, Any]) -> bool:
    return all(key in data for key in IDENTIFYING_KEYS) and all(
        isinstance(key, str) and key in ALLOWED_KEYS for key in data
    )


def find_spec(root: Path) -> Path:
    """Spec do projeto: o único `.yml`/`.yaml` na raiz de `root` com `name`, `storage` e só chaves de topo permitidas.

    Não sobe para pastas pais nem desce para subpastas. Levanta `SpecError` com 0 ou 2+ candidatos.
    """
    try:
        entries = sorted(p for p in root.iterdir() if p.suffix.lower() in SPEC_SUFFIXES)
    except OSError as exc:
        raise SpecError(f"não foi possível listar a pasta do projeto ({type(exc).__name__})") from exc
    found = [p for p in entries if (data := _read_mapping(p)) is not None and _is_spec(data)]
    if not found:
        raise SpecError(
            "nenhum spec de pipeline na raiz da pasta: é preciso um arquivo .yml/.yaml com 'name' e 'storage' "
            f"e apenas as chaves {', '.join(sorted(ALLOWED_KEYS))}"
        )
    if len(found) > 1:
        raise SpecError(f"mais de um spec de pipeline na raiz da pasta: {', '.join(p.name for p in found)}")
    return found[0]


def load_spec(path: Path) -> dict[str, Any]:
    """Conteúdo do spec já achado; `SpecError` se o arquivo deixou de ser um spec."""
    data = _read_mapping(path)
    if data is None or not _is_spec(data):
        raise SpecError(f"'{path.name}' não é um spec de pipeline válido")
    return data


def _glob_pattern(entry: object) -> str:
    """Padrão `libraries[].glob.include` normalizado como o CLI: arquivo literal ou pasta terminada em `/**`."""
    include = entry.get("glob", {}).get("include") if isinstance(entry, dict) and isinstance(entry.get("glob"), dict) else None
    if not isinstance(include, str) or not include:
        raise SpecError("cada item de 'libraries' precisa ter 'glob.include' com um texto")
    if not any(ch in include for ch in _GLOB_MAGIC):
        return include
    if include.endswith("/**") and not any(ch in include[:-3] for ch in _GLOB_MAGIC):
        return f"{include}/*"
    raise SpecError(f"glob de 'libraries' não suportado pelo SDP: '{include}' (use um arquivo ou uma pasta terminada em /**)")


def library_files(root: Path, spec: Mapping[str, Any], *, require_match: bool = False) -> list[Path]:
    """Arquivos das `libraries` do spec, pelos globs nativos do SDP, sem `__pycache__` e sem duplicatas.

    Devolve caminhos dentro de `root` (um glob que escapa dela, por `..` ou symlink, levanta `SpecError`).
    Com `require_match`, um glob sem arquivo também levanta `SpecError`.
    """
    libraries = spec.get("libraries") or []
    if not isinstance(libraries, list):
        raise SpecError("'libraries' precisa ser uma lista")
    base = root.resolve()
    files: dict[Path, None] = {}
    for entry in libraries:
        pattern = _glob_pattern(entry)
        matches = sorted(p for p in base.glob(pattern) if p.is_file() and "__pycache__" not in p.parts)
        if require_match and not matches:
            raise SpecError(f"o glob de 'libraries' '{entry['glob']['include']}' não encontrou nenhum arquivo")
        for match in matches:
            if not match.resolve().is_relative_to(base):
                raise SpecError(f"o glob de 'libraries' '{entry['glob']['include']}' alcança arquivo fora da pasta do projeto")
            files[match] = None
    return list(files)


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [s for item in value.values() for s in _strings(item)]
    if isinstance(value, list):
        return [s for item in value for s in _strings(item)]
    return []


def referenced_buckets(spec: Mapping[str, Any]) -> list[str]:
    """Buckets citados por URIs `s3`/`s3a`/`s3n` em qualquer valor do spec, na ordem de aparição e sem repetir.

    Levanta `SpecError` se algum nome não for um bucket S3 válido.
    """
    buckets: dict[str, None] = {}
    for text in _strings(dict(spec)):
        bucket = bucket_of(text.strip())
        if bucket is None:
            continue
        if not valid_bucket_name(bucket):
            raise SpecError(f"nome de bucket inválido no spec: '{bucket}'")
        buckets[bucket] = None
    return list(buckets)


def deploy_target(spec: Mapping[str, Any]) -> str | None:
    """Destino do deploy (`configuration: notisbook.deploy.target`); `None` se ausente, `SpecError` se não for texto."""
    configuration = spec.get("configuration")
    if configuration is None or DEPLOY_TARGET_KEY not in configuration:
        return None
    target = configuration[DEPLOY_TARGET_KEY]
    if not isinstance(target, str) or not target.strip():
        raise SpecError(f"'{DEPLOY_TARGET_KEY}' em 'configuration' precisa ser um texto não vazio")
    return target.strip()


def managed_keys(spec: Mapping[str, Any]) -> list[str]:
    """Chaves de `configuration` que o Notisbook define (warehouse, catálogos, S3A, master/remote), em ordem."""
    configuration = spec.get("configuration")
    if not isinstance(configuration, Mapping):
        return []
    return [
        key
        for key in configuration
        if isinstance(key, str) and (key in MANAGED_CONF_KEYS or key.startswith(MANAGED_CONF_PREFIXES))
    ]
