"""Deploy de um projeto SDP para o storage local: valida, cria os buckets citados, envia o projeto e limpa as sobras.

`plan` roda antes do job (síncrono, só leitura) e levanta `DeployError` com a causa em pt-BR; `execute` é o corpo do job e
reporta as fases `buckets`, `upload` e `cleanup`. Substituição: o destino recebe tudo e só depois perde as sobras, então
nunca fica vazio; uma falha no meio deixa uma mistura que o próximo deploy corrige. Só o spec (nome original) e os
arquivos das `libraries` sobem; `__pycache__` e `pipeline-storage` ficam de fora.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from ..catalog import glue_repo, iceberg_jdbc
from ..jobs import Job
from ..notislake import objectstore
from ..notislake.bootstrap import PREFIXES
from ..notislake.locations import (
    MANAGED_BUCKET,
    InvalidLocation,
    Location,
    bucket_of,
    canonical,
    overlaps,
    parse_location,
)
from ..notislake.objectstore import Connection, ObjectStoreError
from . import spec as sdp_spec

logger = logging.getLogger(__name__)

PHASES = ("validate", "buckets", "upload", "cleanup")
NOT_A_PROJECT = "não é um projeto de pipelines SDP"
MAX_FILES = 2000
MAX_FILE_BYTES = 16 << 20
MAX_TOTAL_BYTES = 64 << 20
_EXCLUDED_DIRS = frozenset({"__pycache__", "pipeline-storage"})
_BAD_KEY_CHARS = re.compile(r"[\x00-\x1f\x7f\\]")
_ZONE_ROOTS = frozenset(prefix.rstrip("/") for prefix in PREFIXES)
# Progresso por fase (fração do job): a barra do frontend lê `progress` de cada evento.
_PROGRESS = {"validate": 0.05, "buckets": 0.15, "upload": 0.85, "cleanup": 0.98}
_LOCATION_PROBLEMS = {
    "not_s3": "use um endereço s3:// (ex.: s3://data-platform-artifacts/pipelines/meu-projeto)",
    "bad_bucket": "o nome do bucket não é válido",
    "too_shallow": "informe uma pasta dentro do bucket, não o bucket inteiro",
    "bad_segment": "o caminho tem um segmento vazio, '.' ou '..'",
}


class DeployError(Exception):
    """Deploy recusado; `status_code` e `code` são estáveis para a API e `message` (pt-BR) cita a causa."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


@dataclass(frozen=True)
class DeployFile:
    path: Path
    key: str
    size: int


@dataclass(frozen=True)
class DeployPlan:
    spec_name: str
    files: tuple[DeployFile, ...]
    buckets: tuple[str, ...]
    target_bucket: str
    target_prefix: str

    @property
    def target_uri(self) -> str:
        """Destino na forma que a UI usa (`s3://`)."""
        return f"s3://{self.target_bucket}/{self.target_prefix}"


_active: set[str] = set()
_active_lock = threading.Lock()


def acquire(plan: DeployPlan) -> None:
    """Reserva o destino contra outro deploy igual ou sobreposto em andamento (409 `deploy_in_progress`)."""
    uri = canonical(plan.target_uri)
    with _active_lock:
        if any(overlaps(uri, other) for other in _active):
            raise DeployError(409, "deploy_in_progress", "já existe um deploy em andamento para este destino; aguarde terminar")
        _active.add(uri)


def release(plan: DeployPlan) -> None:
    with _active_lock:
        _active.discard(canonical(plan.target_uri))


def registered_locations(home: Path) -> list[str]:
    """Locations s3 de toda tabela registrada (`nb_*`, Iceberg e `glue`); sem `catalog.db` não há tabela."""
    with glue_repo.reader(home) as conn:
        if conn is None:
            return []
        return [*iceberg_jdbc.known_table_locations(conn), *glue_repo.table_locations(conn)]


def plan(project: Path, home: Path) -> DeployPlan:
    """Valida a pasta `project` (só leitura) e devolve o que o deploy fará; levanta `DeployError`."""
    root = project.resolve()
    try:
        spec_path = sdp_spec.find_spec(root)
        spec = sdp_spec.load_spec(spec_path)
        libraries = sdp_spec.library_files(root, spec, require_match=True)
    except sdp_spec.SpecError as exc:
        raise DeployError(422, "not_sdp_project", f"{NOT_A_PROJECT}: {exc}") from None
    if not spec.get("libraries"):
        raise DeployError(422, "not_sdp_project", f"{NOT_A_PROJECT}: o spec '{spec_path.name}' não declara 'libraries'")
    try:
        target = sdp_spec.deploy_target(spec)
        buckets = sdp_spec.referenced_buckets(spec)
    except sdp_spec.SpecError as exc:
        raise DeployError(422, "invalid_spec", f"spec inválido: {exc}") from None
    if target is None:
        raise DeployError(
            422, "deploy_target_missing", f"o spec '{spec_path.name}' não define '{sdp_spec.DEPLOY_TARGET_KEY}' em 'configuration'"
        )
    location = _target_location(target)
    _check_target_safe(location, spec, home)
    files = _collect(root, spec_path, libraries)
    return DeployPlan(
        spec_name=spec_path.name,
        files=files,
        buckets=tuple(b for b in buckets if b != MANAGED_BUCKET),
        target_bucket=location.bucket,
        target_prefix=location.key,
    )


def _target_location(target: str) -> Location:
    try:
        return parse_location(target)
    except InvalidLocation as exc:
        raise DeployError(422, "invalid_deploy_target", f"'{sdp_spec.DEPLOY_TARGET_KEY}' inválido: {_LOCATION_PROBLEMS[exc.code]}") from None


def _check_target_safe(location: Location, spec: dict[str, object], home: Path) -> None:
    """O destino não pode ser o bucket reservado, uma área padrão do lake, o `storage` do pipeline nem tabela registrada."""
    if location.bucket == MANAGED_BUCKET:
        raise DeployError(422, "deploy_target_reserved", f"o destino não pode ficar no bucket reservado '{MANAGED_BUCKET}'")
    if len(location.segments) == 1 and location.segments[0].casefold() in _ZONE_ROOTS:
        raise DeployError(422, "deploy_target_reserved", f"o destino não pode ser a área '{location.segments[0]}' do lake: o deploy apaga o que sobrar na pasta")
    storage = spec.get("storage")
    if isinstance(storage, str) and bucket_of(storage.strip()) == location.bucket and _overlaps_storage(location, storage.strip()):
        raise DeployError(422, "deploy_target_overlaps_storage", "o destino se sobrepõe ao 'storage' do pipeline; use pastas separadas")
    try:
        registered = registered_locations(home)
    except sqlite3.Error:
        raise DeployError(503, "catalog_unavailable", "não foi possível consultar o catálogo; nada foi enviado") from None
    for other in registered:
        other = canonical(other)
        if bucket_of(other) == location.bucket and overlaps(location.uri, other):
            raise DeployError(422, "deploy_target_overlaps_table", "o destino se sobrepõe à pasta de uma tabela registrada; escolha outra pasta")


def _overlaps_storage(location: Location, storage: str) -> bool:
    try:
        return overlaps(location.uri, parse_location(storage).uri)
    except InvalidLocation as exc:
        return exc.code == "too_shallow"  # o storage é o bucket inteiro: contém qualquer destino nele


def _collect(root: Path, spec_path: Path, libraries: list[Path]) -> tuple[DeployFile, ...]:
    """Spec + arquivos das `libraries`, sem as pastas excluídas, com a chave relativa à raiz e o tamanho conferido."""
    files: list[DeployFile] = []
    total = 0
    for path in (spec_path, *libraries):
        relative = path.relative_to(root)
        if _EXCLUDED_DIRS.intersection(relative.parts):
            continue
        key = relative.as_posix()
        if _BAD_KEY_CHARS.search(key):
            raise DeployError(422, "invalid_file_name", "há arquivo com caractere de controle ou barra invertida no nome; renomeie-o")
        size = path.stat().st_size
        total += size
        if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES or len(files) >= MAX_FILES:
            raise DeployError(422, "project_too_large", "o projeto excede o limite do deploy (2000 arquivos, 16 MB por arquivo, 64 MB no total)")
        files.append(DeployFile(path, key, size))
    return tuple(files)


async def execute(job: Job, plan_: DeployPlan, connection: Connection) -> None:
    """Corpo do job: fases `validate` (já feita), `buckets`, `upload` e `cleanup`; termina o job com sucesso ou falha."""
    try:
        await job.start()
        await job.emit(
            "validate", f"Projeto validado: {plan_.spec_name} e {len(plan_.files) - 1} arquivo(s) de transformação", _PROGRESS["validate"]
        )
        await _create_buckets(job, plan_, connection)
        await _upload(job, plan_, connection)
        removed = await _cleanup(job, plan_, connection)
        await job.emit(
            "cleanup",
            f"Deploy concluído em {plan_.target_uri}: {len(plan_.files)} arquivo(s) enviado(s), {removed} sobra(s) removida(s)",
            _PROGRESS["cleanup"],
        )
        await job.finish("succeeded")
    except asyncio.CancelledError:
        await job.finish("failed", "cancelado")
        raise
    except ObjectStoreError as exc:
        await job.finish("failed", str(exc))
    except Exception:  # o job precisa terminar; o detalhe fica no log do servidor
        logger.exception("falha inesperada no deploy SDP")
        await job.finish("failed", "erro inesperado; veja o log do servidor")
    finally:
        release(plan_)


async def _create_buckets(job: Job, plan_: DeployPlan, connection: Connection) -> None:
    created = 0
    for bucket in plan_.buckets:
        try:
            await asyncio.to_thread(objectstore.create_bucket_with_folders, connection, bucket)
            created += 1
            await job.emit("buckets", f"Bucket {bucket} criado", _PROGRESS["buckets"])
        except ObjectStoreError as exc:
            if exc.code != objectstore.BUCKET_EXISTS:
                raise
    await job.emit("buckets", f"{len(plan_.buckets)} bucket(s) citado(s) no spec, {created} criado(s)", _PROGRESS["buckets"])


def _read(path: Path) -> bytes:
    return path.read_bytes()


async def _upload(job: Job, plan_: DeployPlan, connection: Connection) -> None:
    first, last = _PROGRESS["buckets"], _PROGRESS["upload"]
    for index, item in enumerate(plan_.files, start=1):
        body = await asyncio.to_thread(_read, item.path)
        await asyncio.to_thread(
            objectstore.put_object, connection, f"{plan_.target_prefix}/{item.key}", body, bucket=plan_.target_bucket
        )
        await job.emit("upload", f"Enviado {item.key} ({index}/{len(plan_.files)})", round(first + (last - first) * index / len(plan_.files), 3))


def _stale_keys(connection: Connection, plan_: DeployPlan) -> Iterator[list[str]]:
    keep = {f"{plan_.target_prefix}/{item.key}" for item in plan_.files}
    for page in objectstore.iter_key_pages(connection, plan_.target_bucket, f"{plan_.target_prefix}/"):
        stale = [key for key in page if key not in keep]
        if stale:
            yield stale


async def _cleanup(job: Job, plan_: DeployPlan, connection: Connection) -> int:
    """Apaga o que sobrou sob o prefixo e não faz parte do envio (arquivo removido do projeto, marcadores de pasta)."""
    await job.emit("cleanup", "Removendo sobras do destino", _PROGRESS["upload"])
    pages = _stale_keys(connection, plan_)
    removed = 0
    while True:
        stale = await asyncio.to_thread(next, pages, None)
        if stale is None:
            return removed
        removed += await asyncio.to_thread(objectstore.delete_keys, connection, plan_.target_bucket, stale)
