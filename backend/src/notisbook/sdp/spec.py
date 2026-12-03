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
MAX_DEPTH = 32
MAX_NODES = 20_000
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
# `spark.connect.*` e `spark.ui.*` mudariam a porta e o endereço de escuta (o servidor é só loopback, na 15002).
MANAGED_CONF_PREFIXES = (
    "spark.sql.catalog.",
    "spark.hadoop.fs.s3a.",
    "spark.hadoop.fs.s3.",
    "spark.hadoop.fs.s3n.",
    "spark.connect.",
    "spark.ui.",
)


class SpecError(Exception):
    """Projeto SDP inválido; a mensagem (pt-BR) cita a causa e é própria para o usuário."""


def _read_mapping(path: Path) -> dict[str, Any] | None:
    """Conteúdo YAML do arquivo como dicionário; `None` se não for legível, YAML válido ou mapeamento."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_SPEC_BYTES:
            return None
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError, yaml.YAMLError):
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
    """Conteúdo do spec já achado; `SpecError` se o arquivo deixou de ser um spec ou tem `configuration` que não é mapa."""
    data = _read_mapping(path)
    if data is None or not _is_spec(data):
        raise SpecError(f"'{path.name}' não é um spec de pipeline válido")
    _configuration(data)
    return data


def _configuration(spec: Mapping[str, Any]) -> Mapping[str, Any]:
    """`configuration` do spec (vazio se ausente); `SpecError` se não for um mapa chave/valor."""
    configuration = spec.get("configuration")
    if configuration is None:
        return {}
    if not isinstance(configuration, Mapping):
        raise SpecError("'configuration' precisa ser um mapa de chaves e valores")
    return configuration


def _glob_pattern(entry: object) -> str:
    """Padrão `libraries[].glob.include` normalizado como o CLI: arquivo literal ou pasta terminada em `/**`."""
    glob = entry.get("glob") if isinstance(entry, dict) else None
    include = glob.get("include") if isinstance(glob, dict) else None
    if not isinstance(include, str) or not include:
        raise SpecError("cada item de 'libraries' precisa ter 'glob.include' com um texto")
    # O glob roda no disco do usuário: caminho absoluto ou com '..' sairia da pasta do projeto.
    if include.startswith(("/", "\\")) or ".." in include.replace("\\", "/").split("/") or "\x00" in include:
        raise SpecError(f"glob de 'libraries' fora da pasta do projeto: '{include}' (use um caminho relativo, sem '..')")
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
        try:
            matches = sorted(p for p in base.glob(pattern) if p.is_file() and "__pycache__" not in p.parts)
        except (ValueError, NotImplementedError, RecursionError, OSError) as exc:
            raise SpecError(f"glob de 'libraries' inválido: '{entry['glob']['include']}' ({type(exc).__name__})") from None
        if require_match and not matches:
            raise SpecError(f"o glob de 'libraries' '{entry['glob']['include']}' não encontrou nenhum arquivo")
        for match in matches:
            if not match.resolve().is_relative_to(base):
                raise SpecError(f"o glob de 'libraries' '{entry['glob']['include']}' alcança arquivo fora da pasta do projeto")
            files[match] = None
    return list(files)


def _strings(value: object) -> list[str]:
    """Todos os textos do spec; `SpecError` para alias YAML recursivo, aninhamento acima de `MAX_DEPTH` ou excesso de nós."""
    found: list[str] = []
    visiting: set[int] = set()
    budget = [MAX_NODES]

    def walk(node: object, depth: int) -> None:
        budget[0] -= 1
        if budget[0] < 0:
            raise SpecError("o spec é complexo demais (valores demais ou aliases YAML que se expandem)")
        if isinstance(node, str):
            found.append(node)
            return
        if not isinstance(node, Mapping | list):
            return
        if depth >= MAX_DEPTH:
            raise SpecError(f"o spec tem valores aninhados em mais de {MAX_DEPTH} níveis")
        if id(node) in visiting:
            raise SpecError("o spec tem uma referência circular (alias YAML recursivo)")
        visiting.add(id(node))
        for item in node.values() if isinstance(node, Mapping) else node:
            walk(item, depth + 1)
        visiting.discard(id(node))

    walk(value, 0)
    return found


def referenced_uris(spec: Mapping[str, Any], *, include_target: bool = True) -> list[str]:
    """URIs `s3`/`s3a`/`s3n` citadas em qualquer valor do spec (sem espaços nas pontas), na ordem e sem repetir.

    Sem `include_target`, o valor de `notisbook.deploy.target` fica de fora (é o destino, não uma dependência).
    """
    data = dict(spec)
    if not include_target:
        data["configuration"] = {k: v for k, v in _configuration(spec).items() if k != DEPLOY_TARGET_KEY}
    uris: dict[str, None] = {}
    for text in _strings(data):
        if bucket_of(text.strip()) is not None:
            uris[text.strip()] = None
    return list(uris)


def referenced_buckets(spec: Mapping[str, Any]) -> list[str]:
    """Buckets citados por URIs `s3`/`s3a`/`s3n` em qualquer valor do spec, na ordem de aparição e sem repetir.

    Levanta `SpecError` se algum nome não for um bucket S3 válido.
    """
    buckets: dict[str, None] = {}
    for uri in referenced_uris(spec):
        bucket = bucket_of(uri)
        if bucket is None or not valid_bucket_name(bucket):
            raise SpecError(f"nome de bucket inválido no spec: '{bucket}'")
        buckets[bucket] = None
    return list(buckets)


def deploy_target(spec: Mapping[str, Any]) -> str | None:
    """Destino do deploy (`configuration: notisbook.deploy.target`); `None` se ausente, `SpecError` se não for texto."""
    configuration = _configuration(spec)
    if DEPLOY_TARGET_KEY not in configuration:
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
