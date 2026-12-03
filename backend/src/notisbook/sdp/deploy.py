"""Deploy de um projeto SDP para o storage local: valida, cria os buckets citados, envia o projeto e limpa as sobras.

`plan` roda antes do job (síncrono, só leitura do disco local) e levanta `DeployError` com a causa em pt-BR;
`inspect_target` lê o destino (manifesto e objetos) sem escrever e `fingerprint` resume o que a prévia mostrou;
`execute` é o corpo do job e reporta as fases `buckets`, `upload` e `cleanup`. O manifesto `.notisbook-deploy.json`
é gravado com anterior ∪ envio ANTES do upload e regravado só com o envio DEPOIS da limpeza: falha no upload ou na
limpeza deixa toda sobra rastreada e o próximo deploy a remove. Só chaves do manifesto são apagadas (objeto alheio
nunca) e o destino nunca fica vazio. Só o spec (nome original) e os arquivos das `libraries` sobem.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import threading
from dataclasses import dataclass
from pathlib import Path

try:
    import fcntl
except ImportError:  # sem fcntl (não POSIX) não há como perguntar o caminho do descritor
    fcntl = None  # type: ignore[assignment]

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
MANIFEST_NAME = ".notisbook-deploy.json"
MANIFEST_VERSION = 1
_MANIFEST_MAX_BYTES = 1 << 20
_FOREIGN_SAMPLE = 3
_DELETE_CHUNK = 100
_EXCLUDED_DIRS = frozenset({"__pycache__", "pipeline-storage"})
_BAD_KEY_CHARS = re.compile(r"[\x00-\x1f\x7f\\]")
_ZONE_ROOTS = frozenset(prefix.rstrip("/") for prefix in PREFIXES)
# Progresso por fase (fração do job): `progress` é o campo de cada evento do job; o contrato não define como o cliente o exibe.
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
    root: Path
    cited_uris: tuple[str, ...] = ()

    @property
    def keys(self) -> frozenset[str]:
        """Chaves (relativas ao destino) que o envio publica."""
        return frozenset(item.key for item in self.files)

    @property
    def manifest_key(self) -> str:
        return f"{self.target_prefix}/{MANIFEST_NAME}"

    @property
    def target_uri(self) -> str:
        """Destino na forma que a UI usa (`s3://`)."""
        return f"s3://{self.target_bucket}/{self.target_prefix}"


@dataclass(frozen=True)
class TargetState:
    """O que o destino já tem: as chaves do manifesto anterior (vazio no 1º deploy) e se este é o 1º deploy."""

    previous: frozenset[str]
    first_deploy: bool

    def to_delete(self, plan: DeployPlan) -> list[str]:
        """Sobras que o deploy apagaria: chaves do manifesto anterior que o envio atual não republica."""
        return sorted(self.previous - plan.keys)


def fingerprint(plan_: DeployPlan, state: TargetState) -> str:
    """Hash estável do que a prévia mostra (destino, arquivos e sobras): muda se o projeto ou o manifesto do destino mudar."""
    shown = {"target": plan_.target_uri, "files": [item.key for item in plan_.files], "to_delete": state.to_delete(plan_)}
    return hashlib.sha256(json.dumps(shown, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


_active: set[str] = set()
_active_lock = threading.Lock()
_BUSY = "já existe um deploy em andamento para este destino; aguarde terminar"


def acquire(plan: DeployPlan) -> None:
    """Reserva o destino contra outro deploy igual ou sobreposto em andamento (409 `deploy_in_progress`)."""
    uri = canonical(plan.target_uri)
    with _active_lock:
        if any(overlaps(uri, other) for other in _active):
            raise DeployError(409, "deploy_in_progress", _BUSY)
        _active.add(uri)


def ensure_free(plan: DeployPlan) -> None:
    """Como `acquire`, sem reservar: a prévia aplica a mesma recusa sem prender o destino."""
    uri = canonical(plan.target_uri)
    with _active_lock:
        if any(overlaps(uri, other) for other in _active):
            raise DeployError(409, "deploy_in_progress", _BUSY)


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
    except (sdp_spec.SpecError, ValueError, NotImplementedError, RecursionError) as exc:
        raise DeployError(422, "not_sdp_project", f"{NOT_A_PROJECT}: {_cause(exc)}") from None
    if not spec.get("libraries"):
        raise DeployError(422, "not_sdp_project", f"{NOT_A_PROJECT}: o spec '{spec_path.name}' não declara 'libraries'")
    try:
        target = sdp_spec.deploy_target(spec)
        buckets = sdp_spec.referenced_buckets(spec)
        cited = sdp_spec.referenced_uris(spec, include_target=False)
    except (sdp_spec.SpecError, ValueError, NotImplementedError, RecursionError) as exc:
        raise DeployError(422, "invalid_spec", f"spec inválido: {_cause(exc)}") from None
    if target is None:
        raise DeployError(
            422, "deploy_target_missing", f"o spec '{spec_path.name}' não define '{sdp_spec.DEPLOY_TARGET_KEY}' em 'configuration'"
        )
    location = _target_location(target)
    _check_target_safe(location, spec, cited, home)
    files = _collect(root, spec_path, libraries)
    return DeployPlan(
        spec_name=spec_path.name,
        files=files,
        buckets=tuple(b for b in buckets if b != MANAGED_BUCKET),
        target_bucket=location.bucket,
        target_prefix=location.key,
        root=root,
        cited_uris=tuple(cited),
    )


def _cause(exc: Exception) -> str:
    """Causa em pt-BR: o texto do `SpecError`; outro erro de leitura vira o tipo, sem repetir o conteúdo do spec."""
    return str(exc) if isinstance(exc, sdp_spec.SpecError) else f"o spec não pôde ser lido ({type(exc).__name__})"


def _target_location(target: str) -> Location:
    try:
        return parse_location(target)
    except InvalidLocation as exc:
        raise DeployError(422, "invalid_deploy_target", f"'{sdp_spec.DEPLOY_TARGET_KEY}' inválido: {_LOCATION_PROBLEMS[exc.code]}") from None


def _check_target_safe(location: Location, spec: dict[str, object], cited: list[str], home: Path) -> None:
    """O destino não pode ser o bucket reservado, uma área do lake, o `storage`, outra URI s3 do spec nem tabela registrada."""
    if location.bucket == MANAGED_BUCKET:
        raise DeployError(422, "deploy_target_reserved", f"o destino não pode ficar no bucket reservado '{MANAGED_BUCKET}'")
    if len(location.segments) == 1 and location.segments[0].casefold() in _ZONE_ROOTS:
        raise DeployError(422, "deploy_target_reserved", f"o destino não pode ser a área '{location.segments[0]}' do lake: o deploy apaga o que sobrar na pasta")
    storage = spec.get("storage")
    if isinstance(storage, str) and _overlaps_uri(location, storage.strip()):
        raise DeployError(422, "deploy_target_overlaps_storage", "o destino se sobrepõe ao 'storage' do pipeline; use pastas separadas")
    for uri in cited:
        if _overlaps_uri(location, uri):
            raise DeployError(
                422,
                "deploy_target_overlaps_spec_uri",
                f"o destino se sobrepõe a um endereço s3 citado no spec ({uri[:200]}); o deploy escreve nessa pasta, use pastas separadas",
            )
    try:
        registered = registered_locations(home)
    except sqlite3.Error:
        raise DeployError(503, "catalog_unavailable", "não foi possível consultar o catálogo; nada foi enviado") from None
    for other in registered:
        other = canonical(other)
        if bucket_of(other) == location.bucket and overlaps(location.uri, other):
            raise DeployError(422, "deploy_target_overlaps_table", "o destino se sobrepõe à pasta de uma tabela registrada; escolha outra pasta")


def _overlaps_uri(location: Location, uri: str) -> bool:
    """O destino é igual, pai ou filho de `uri` (s3/s3a/s3n); bucket inteiro contém qualquer destino nele."""
    if bucket_of(uri) != location.bucket:
        return False
    try:
        return overlaps(location.uri, parse_location(re.sub(r"^s3n://", "s3a://", uri, flags=re.IGNORECASE)).uri)
    except InvalidLocation as exc:
        return exc.code == "too_shallow"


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
        try:
            size = path.stat().st_size
        except OSError:
            raise DeployError(422, "file_unreadable", f"não foi possível ler o arquivo '{key}'; confira se ele ainda existe e se há permissão de leitura") from None
        total += size
        if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES or len(files) >= MAX_FILES:
            raise DeployError(422, "project_too_large", "o projeto excede o limite do deploy (2000 arquivos, 16 MB por arquivo, 64 MB no total)")
        files.append(DeployFile(path, key, size))
    return tuple(files)


def _valid_key(key: object) -> bool:
    """Chave relativa publicada: texto sem controle, sem '/' inicial, sem segmento vazio, '.' ou '..' e que não é o manifesto."""
    return (
        isinstance(key, str)
        and 0 < len(key) <= 1024
        and key != MANIFEST_NAME
        and not _BAD_KEY_CHARS.search(key)
        and all(part not in ("", ".", "..") for part in key.split("/"))
    )


def _manifest_invalid() -> DeployError:
    return DeployError(
        409,
        "deploy_manifest_invalid",
        f"o arquivo {MANIFEST_NAME} do destino está ilegível ou fora do formato; confira-o ou remova-o antes de publicar de novo",
    )


def _read_manifest(connection: Connection, plan_: DeployPlan) -> frozenset[str] | None:
    """Chaves do manifesto anterior; `None` se o destino não tem manifesto (ou o bucket ainda não existe)."""
    try:
        raw = objectstore.get_bounded(connection, plan_.manifest_key, max_bytes=_MANIFEST_MAX_BYTES, bucket=plan_.target_bucket)
    except ObjectStoreError as exc:
        if exc.code in (objectstore.OBJECT_MISSING, objectstore.BUCKET_MISSING):
            return None
        if exc.code == objectstore.TOO_LARGE:
            raise _manifest_invalid() from None
        raise
    try:
        data = json.loads(raw)
    except ValueError:
        raise _manifest_invalid() from None
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list) or data.get("version") != MANIFEST_VERSION or not all(_valid_key(key) for key in files):
        raise _manifest_invalid()
    return frozenset(files)


def _foreign_keys(connection: Connection, plan_: DeployPlan) -> list[str]:
    """Objetos sob o destino (fora marcadores de pasta) que o envio não sobrescreve; vazio se o bucket não existe."""
    prefix = f"{plan_.target_prefix}/"
    foreign: list[str] = []
    try:
        for page in objectstore.iter_key_pages(connection, plan_.target_bucket, prefix):
            foreign.extend(
                key[len(prefix) :] for key in page if not key.endswith("/") and key[len(prefix) :] not in plan_.keys
            )
            if len(foreign) >= _FOREIGN_SAMPLE:
                break
    except ObjectStoreError as exc:
        if exc.code != objectstore.BUCKET_MISSING:
            raise
    return foreign


def inspect_target(connection: Connection, plan_: DeployPlan) -> TargetState:
    """Lê o destino sem escrever: manifesto anterior e, sem ele, a recusa se houver objeto alheio ao projeto.

    Levanta `DeployError` (409 `deploy_target_not_empty`, 409 `deploy_manifest_invalid`, 503 se o storage falhar).
    """
    try:
        previous = _read_manifest(connection, plan_)
        if previous is not None:
            return TargetState(previous, first_deploy=False)
        foreign = _foreign_keys(connection, plan_)
    except ObjectStoreError as exc:
        raise DeployError(503, "storage_unavailable", f"{exc}; nada foi enviado") from None
    if foreign:
        raise DeployError(
            409,
            "deploy_target_not_empty",
            f"o destino já tem arquivos que não foram publicados por um deploy do Notisbook (ex.: {', '.join(foreign)}) "
            f"e nenhum {MANIFEST_NAME}; para não apagar dados alheios, escolha uma pasta vazia em '{sdp_spec.DEPLOY_TARGET_KEY}'",
        )
    return TargetState(frozenset(), first_deploy=True)


async def execute(job: Job, plan_: DeployPlan, connection: Connection, state: TargetState) -> None:
    """Corpo do job: fases `validate` (já feita), `buckets`, `upload` e `cleanup`; termina o job com sucesso ou falha."""
    try:
        await job.start()
        await job.emit(
            "validate", f"Projeto validado: {plan_.spec_name} e {len(plan_.files) - 1} arquivo(s) de transformação", _PROGRESS["validate"]
        )
        await _create_buckets(job, plan_, connection)
        await _write_manifest(
            job, plan_, connection, state.previous | plan_.keys, "upload", "Manifesto gravado com o envio e as sobras", _PROGRESS["buckets"]
        )
        await _upload(job, plan_, connection)
        removed = await _cleanup(job, plan_, connection, state)
        await _write_manifest(
            job, plan_, connection, plan_.keys, "cleanup", f"Manifesto {MANIFEST_NAME} atualizado", _PROGRESS["upload"]
        )
        await job.emit(
            "cleanup",
            f"Deploy concluído em {plan_.target_uri}: {len(plan_.files)} arquivo(s) enviado(s), {removed} sobra(s) removida(s)",
            _PROGRESS["cleanup"],
        )
        await job.finish("succeeded")
    except asyncio.CancelledError:
        await job.finish("failed", "cancelado")
        raise
    except DeployError as exc:
        await job.finish("failed", exc.message)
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


def _fd_path(fd: int) -> Path | None:
    """Caminho atual do arquivo aberto (Linux `/proc`, macOS `F_GETPATH`); `None` se o sistema não informa."""
    try:
        return Path(os.readlink(f"/proc/self/fd/{fd}"))
    except OSError:
        pass
    getpath = getattr(fcntl, "F_GETPATH", None)
    if getpath is None:
        return None
    try:
        raw = fcntl.fcntl(fd, getpath, b"\0" * 1024)
    except OSError:
        return None
    return Path(os.fsdecode(raw.split(b"\0", 1)[0]))


def _inside(path: Path, base: Path) -> bool:
    """`path` está sob `base`; a comparação por inode cobre diferença de caixa que o `resolve` não normaliza."""
    if path.is_relative_to(base):
        return True
    try:
        return any(os.path.samefile(parent, base) for parent in path.parents)
    except OSError:
        return False


def _outside() -> DeployError:
    return DeployError(422, "file_outside_project", "um arquivo do projeto mudou durante o envio e passou a apontar para fora da pasta; nada foi concluído")


def _read(root: Path, path: Path, limit: int) -> bytes:
    """Lê o arquivo do projeto revalidando no momento da leitura (o disco pode ter mudado desde o `plan`).

    Refaz a contenção na raiz, abre sem seguir symlink no último componente, confere pelo descritor aberto que o
    arquivo é regular, está dentro da raiz e cabe em `limit` (no máximo `MAX_FILE_BYTES`), e lê no máximo `limit + 1`.
    """
    base = root.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(base):
        raise _outside()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(resolved, flags)
    except OSError:
        raise DeployError(422, "file_unreadable", f"não foi possível abrir '{path.name}' para envio (mudou ou é um link)") from None
    try:
        info = os.fstat(fd)
        opened = _fd_path(fd)
        if not stat.S_ISREG(info.st_mode) or (opened is not None and not _inside(opened, base)):
            raise _outside()
        limit = min(limit, MAX_FILE_BYTES)
        if info.st_size > limit:
            raise _too_large()
        with os.fdopen(fd, "rb", closefd=False) as handle:
            body = handle.read(limit + 1)
    finally:
        os.close(fd)
    if len(body) > limit:
        raise _too_large()
    return body


def _too_large() -> DeployError:
    return DeployError(422, "project_too_large", "o projeto excede o limite do deploy (2000 arquivos, 16 MB por arquivo, 64 MB no total)")


async def _upload(job: Job, plan_: DeployPlan, connection: Connection) -> None:
    first, last = _PROGRESS["buckets"], _PROGRESS["upload"]
    total = 0
    for index, item in enumerate(plan_.files, start=1):
        body = await asyncio.to_thread(_read, plan_.root, item.path, MAX_TOTAL_BYTES - total)
        total += len(body)
        await asyncio.to_thread(
            objectstore.put_object, connection, f"{plan_.target_prefix}/{item.key}", body, bucket=plan_.target_bucket
        )
        await job.emit("upload", f"Enviado {item.key} ({index}/{len(plan_.files)})", round(first + (last - first) * index / len(plan_.files), 3))


async def _write_manifest(
    job: Job, plan_: DeployPlan, connection: Connection, keys: frozenset[str], phase: str, line: str, progress: float
) -> None:
    """Grava o manifesto com `keys`: antes do upload (anterior ∪ envio) e depois da limpeza (só o envio).

    `progress` (contrato do evento) é do chamador: não pode chegar ao fim do upload antes de os arquivos serem enviados.
    """
    manifest = json.dumps({"version": MANIFEST_VERSION, "files": sorted(keys)}).encode()
    await asyncio.to_thread(objectstore.put_object, connection, plan_.manifest_key, manifest, bucket=plan_.target_bucket)
    await job.emit(phase, line, progress)


async def _cleanup(job: Job, plan_: DeployPlan, connection: Connection, state: TargetState) -> int:
    """Apaga só as chaves do manifesto anterior que o envio atual não republicou; objeto alheio ao projeto não é tocado."""
    stale = [f"{plan_.target_prefix}/{key}" for key in state.to_delete(plan_)]
    await job.emit("cleanup", f"Removendo {len(stale)} sobra(s) do destino", _PROGRESS["upload"])
    for start in range(0, len(stale), _DELETE_CHUNK):
        await asyncio.to_thread(objectstore.delete_keys, connection, plan_.target_bucket, stale[start : start + _DELETE_CHUNK])
    return len(stale)
