"""Migração automática do storage do layout anterior para `<home>/storage/` na primeira subida.

Roda em primeiro plano dentro do `_bring_up` do supervisor, com o flock do home retido: sobe o servidor
legado só em loopback (porta efêmera) e o storage novo, copia bucket a bucket conferindo o sha256 de cada
objeto e valida contagem e bytes contra a origem. O progresso fica em `<home>/storage/migration/state.json`
(retomável: o cursor é a última chave concluída e copiar de novo é idempotente). Com `done`, a pasta legada
inteira é movida para `<home>/storage/backup/`; ela nunca é apagada. Falhas levantam `MigrationError` com
a origem intacta. Usuários, políticas, lifecycle, tags e versões não migram: só aviso.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import psutil

from . import legacy_storage
from .bootstrap import READY_TIMEOUT_S, wait_ready
from .credentials import Credentials
from .paths import StoragePaths, legacy_root
from .ports import LOOPBACK, pick_free_ports
from .storage_engine import PROFILE

logger = logging.getLogger(__name__)

STATE_VERSION = 1
MARGIN_MIN_BYTES = 64 * 1024 * 1024
MARGIN_RATIO = 0.05
_LOW_SPACE_BYTES = 16 * 1024 * 1024
_PAGE_SIZE = 100
_WORKERS = 4
_LEGACY_READY_TIMEOUT_S = 60.0
_STOP_GRACE_S = 10.0
_KILL_WAIT_S = 5.0
_POLL_S = 0.5
_FILE_MODE = 0o600
_DIR_MODE = 0o700
_MULTIPART_BYTES = 64 * 1024 * 1024
_IGNORED_NAMES = frozenset({".DS_Store"})
_OBJECT_ARGS = ("ContentType", "CacheControl", "ContentDisposition", "ContentEncoding", "Metadata")
_NOT_MIGRATED = "users, policies, lifecycle rules, tags and object versions are not migrated; only objects and their content type/metadata are."


class MigrationError(Exception):
    """Falha de migração com a origem intacta; `code` é categórico e a mensagem nunca contém a senha."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(detail)


class MigrationStopped(Exception):
    """`should_stop()` ficou verdadeiro: a migração parou limpa e retoma na próxima subida."""


@dataclass(frozen=True)
class Outcome:
    """`populated`: o storage novo recebeu dados; `archive_pending`: a pasta legada ainda precisa ser movida."""

    populated: bool = False
    archive_pending: bool = False


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def _tree_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def _has_data(data: Path) -> bool:
    try:
        return any(entry.name not in _IGNORED_NAMES for entry in data.iterdir())
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise MigrationError("migration_failed", f"could not read {data} ({exc.strerror})") from None


def _read_state(paths: StoragePaths) -> dict:
    try:
        data = json.loads(paths.migration_state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(paths: StoragePaths, state: dict) -> None:
    """Grava `state.json` de forma atômica (temporário no mesmo diretório + `os.replace`)."""
    try:
        paths.migration.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
        state["updated_at"] = _now()
        fd, tmp = tempfile.mkstemp(dir=paths.migration, prefix=".state-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), _FILE_MODE)
            json.dump(state, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, paths.migration_state)
    except OSError as exc:
        raise MigrationError("migration_failed", f"could not write {paths.migration_state} ({exc.strerror})") from None


def _client(port: int, credentials: Credentials):
    import boto3
    from botocore.config import Config

    config = Config(
        s3={"addressing_style": "path"},
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
        proxies={},
        connect_timeout=5,
        read_timeout=60,
        max_pool_connections=_WORKERS * 4,
        retries={"max_attempts": 3, "mode": "standard"},
    )
    return boto3.session.Session().client(
        "s3",
        endpoint_url=f"http://{LOOPBACK}:{port}",
        aws_access_key_id=credentials.user,
        aws_secret_access_key=credentials.password,
        region_name="us-east-1",
        config=config,
    )


class _Server:
    """Processo de servidor em sessão própria, com log em arquivo; `stop()` espera a saída."""

    def __init__(self, argv: list[str], env: dict[str, str], log: Path) -> None:
        self._argv, self._env, self._log = argv, env, log
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        self._log.parent.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
        try:
            fd = os.open(self._log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, _FILE_MODE)
        except OSError as exc:
            raise MigrationError("migration_failed", f"could not open {self._log} ({exc.strerror})") from None
        try:
            self.proc = subprocess.Popen(
                self._argv, stdin=subprocess.DEVNULL, stdout=fd, stderr=fd, env=self._env, close_fds=True, start_new_session=True
            )
        except OSError as exc:
            raise MigrationError("migration_failed", f"could not run {self._argv[0]} ({exc.strerror})") from None
        finally:
            os.close(fd)

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(_STOP_GRACE_S)
        except ProcessLookupError:
            return
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(_KILL_WAIT_S)
            except subprocess.TimeoutExpired:
                pass


class _HashingReader:
    """Envolve o corpo do GET calculando sha256 e tamanho do que o upload consome."""

    def __init__(self, stream) -> None:
        self._stream = stream
        self.digest = hashlib.sha256()
        self.size = 0

    def read(self, amt: int | None = None) -> bytes:
        data = self._stream.read() if amt is None else self._stream.read(amt)
        self.digest.update(data)
        self.size += len(data)
        return data


def _object_args(head: dict) -> dict:
    return {name: head[name] for name in _OBJECT_ARGS if head.get(name)}


def _stream_sha256(client, bucket: str, key: str) -> tuple[str, int]:
    body = client.get_object(Bucket=bucket, Key=key)["Body"]
    digest, size = hashlib.sha256(), 0
    try:
        for chunk in body.iter_chunks(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    finally:
        body.close()
    return digest.hexdigest(), size


def _copy_object(src, dst, bucket: str, key: str, size: int) -> int:
    """Copia um objeto e confere o sha256 lido da origem contra o relido do destino; devolve os bytes."""
    from boto3.s3.transfer import TransferConfig

    extra = _object_args(src.head_object(Bucket=bucket, Key=key))
    if size == 0:
        dst.put_object(Bucket=bucket, Key=key, Body=b"", **extra)
        if dst.head_object(Bucket=bucket, Key=key)["ContentLength"] != 0:
            raise MigrationError("migration_failed", f"empty object {bucket}/{key} was not stored empty")
        return 0
    body = src.get_object(Bucket=bucket, Key=key)["Body"]
    reader = _HashingReader(body)
    try:
        dst.upload_fileobj(
            reader, bucket, key, ExtraArgs=extra, Config=TransferConfig(use_threads=False, multipart_threshold=_MULTIPART_BYTES)
        )
    finally:
        body.close()
    if reader.size != size:
        raise MigrationError("migration_failed", f"object {bucket}/{key} read {reader.size} bytes, expected {size}")
    copied_sha, copied_size = _stream_sha256(dst, bucket, key)
    if copied_sha != reader.digest.hexdigest() or copied_size != size:
        raise MigrationError("migration_failed", f"checksum mismatch after copying {bucket}/{key}")
    return size


def _listing(client, bucket: str, after: str = "") -> Iterator[tuple[str, int]]:
    kwargs: dict = {"Bucket": bucket, "PaginationConfig": {"PageSize": 1000}}
    if after:
        kwargs["StartAfter"] = after
    for page in client.get_paginator("list_objects_v2").paginate(**kwargs):
        for obj in page.get("Contents", []):
            yield obj["Key"], obj["Size"]


def _s3_errors() -> tuple[type[Exception], ...]:
    from botocore.exceptions import BotoCoreError, ClientError

    return (ClientError, BotoCoreError)


def _probe(call: Callable[[], object]) -> object | None:
    try:
        return call()
    except _s3_errors():
        return None


class _Run:
    """Uma execução da cópia: estado em disco, dois servidores temporários e a validação final."""

    def __init__(
        self,
        home: Path,
        credentials: Credentials,
        new_binary: Path,
        legacy: legacy_storage.LegacyBinary,
        should_stop: Callable[[], bool],
        say: Callable[[str], None],
    ) -> None:
        self._home = home
        self._paths = StoragePaths.for_home(home)
        self._credentials = credentials
        self._new_binary = new_binary
        self._legacy = legacy
        self._should_stop = should_stop
        self._say = say
        self._state = _read_state(self._paths)

    def execute(self) -> None:
        self._reap_legacy_orphans()
        state = self._state
        state.update(version=STATE_VERSION, status="in_progress", error=None)
        state.setdefault("started_at", _now())
        state.setdefault("completed_buckets", [])
        state["warnings"] = [_NOT_MIGRATED]
        _write_state(self._paths, state)
        self._say(f"migrando os dados do storage anterior para {self._paths.data} (pode levar alguns minutos).")
        self._say(f"aviso: {_NOT_MIGRATED}")
        try:
            summary = self._copy_and_validate()
        except MigrationError as exc:
            state.update(status="failed", error={"code": exc.code, "message": str(exc)})
            _write_state(self._paths, state)
            raise
        except MigrationStopped:
            raise
        except Exception as exc:  # noqa: BLE001 - qualquer falha inesperada vira `failed` com Retry
            error = MigrationError("migration_failed", f"unexpected failure during the migration ({type(exc).__name__})")
            state.update(status="failed", error={"code": error.code, "message": str(error)})
            _write_state(self._paths, state)
            raise error from None
        self._reap_legacy_orphans()
        state.update(status="done", finished_at=_now(), source=summary, error=None, cursor=None)
        _write_state(self._paths, state)
        self._say(f"migração concluída: {summary['objects']} objetos, {_human(summary['bytes'])}.")

    def _reap_legacy_orphans(self) -> None:
        orphans = list(legacy_storage.find_orphans(legacy_root(self._home) / "data"))
        for proc in orphans:
            self._say(f"encerrando servidor temporário órfão (pid {proc.pid}) de uma migração interrompida.")
            try:
                proc.terminate()
                _, alive = psutil.wait_procs([proc], timeout=_STOP_GRACE_S)
                for left in alive:
                    left.kill()
                    psutil.wait_procs([left], timeout=_KILL_WAIT_S)
            except psutil.Error:  # o processo pode ter saído entre a varredura e o sinal
                logger.debug("orphan legacy server (pid %s) could not be stopped", proc.pid, exc_info=True)

    def _copy_and_validate(self) -> dict:
        api_old, console_old, api_new, console_new = pick_free_ports(4)
        creds = self._credentials
        old = _Server(
            legacy_storage.server_argv(self._legacy.path, legacy_root(self._home) / "data", api_old, console_old, LOOPBACK),
            legacy_storage.server_env(creds.user, creds.password),
            self._paths.migration / "legacy-server.log",
        )
        new_env = {k: v for k, v in os.environ.items() if not k.upper().startswith(PROFILE.env_prefixes)}
        new_env.update(PROFILE.credential_env(creds.user, creds.password))
        new = _Server(
            PROFILE.server_argv(str(self._new_binary), str(self._paths.data), f"{LOOPBACK}:{api_new}", f"{LOOPBACK}:{console_new}"),
            new_env,
            self._paths.log,
        )
        try:
            old.start()
            new.start()
            src, dst = _client(api_old, creds), _client(api_new, creds)
            self._wait_new(new, api_new)
            self._wait_old(old, src)
            self._copy_all(src, dst)
            return self._validate(src, dst)
        finally:
            old.stop()
            new.stop()

    def _wait_new(self, server: _Server, port: int) -> None:
        alive = lambda: server.alive() and not self._should_stop()
        if not wait_ready(port, READY_TIMEOUT_S, is_alive=alive):
            self._raise_if_stopped()
            raise MigrationError("migration_failed", f"the new storage did not become ready; see {self._paths.log}")

    def _wait_old(self, server: _Server, client) -> None:
        deadline = time.monotonic() + _LEGACY_READY_TIMEOUT_S
        while server.alive() and time.monotonic() < deadline:
            self._raise_if_stopped()
            if _probe(client.list_buckets) is not None:
                return
            time.sleep(_POLL_S)
        self._raise_if_stopped()
        raise MigrationError(
            "migration_failed", f"the previous storage did not become ready; see {self._paths.migration / 'legacy-server.log'}"
        )

    def _raise_if_stopped(self) -> None:
        if self._should_stop():
            raise MigrationStopped

    def _copy_all(self, src, dst) -> None:
        state = self._state
        try:
            buckets = sorted(b["Name"] for b in src.list_buckets()["Buckets"])
        except _s3_errors() as exc:
            raise MigrationError("migration_failed", f"could not list the previous storage buckets ({type(exc).__name__})") from None
        cursor = state.get("cursor") or {}
        for bucket in buckets:
            if bucket in state["completed_buckets"]:
                continue
            self._ensure_bucket(dst, bucket)
            self._warn_bucket(src, bucket)
            after = cursor.get("after", "") if cursor.get("bucket") == bucket else ""
            self._copy_bucket(src, dst, bucket, after)
            state["completed_buckets"].append(bucket)
            state["cursor"] = None
            _write_state(self._paths, state)

    def _ensure_bucket(self, dst, bucket: str) -> None:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            dst.create_bucket(Bucket=bucket)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                raise MigrationError("migration_failed", f"could not create bucket {bucket} ({type(exc).__name__})") from None
        except BotoCoreError as exc:
            raise MigrationError("migration_failed", f"could not create bucket {bucket} ({type(exc).__name__})") from None

    def _warn_bucket(self, src, bucket: str) -> None:
        found = []
        versioning = _probe(lambda: src.get_bucket_versioning(Bucket=bucket))
        if isinstance(versioning, dict) and versioning.get("Status"):
            found.append("versioning enabled (only the latest version is copied)")
        if _probe(lambda: src.get_bucket_lifecycle_configuration(Bucket=bucket)) is not None:
            found.append("lifecycle rules (not migrated)")
        if _probe(lambda: src.get_bucket_policy(Bucket=bucket)) is not None:
            found.append("bucket policy (not migrated)")
        for item in found:
            message = f"bucket {bucket}: {item}"
            self._state["warnings"].append(message)
            self._say(f"aviso: {message}")

    def _copy_bucket(self, src, dst, bucket: str, after: str) -> None:
        pool = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="storage-migration")
        try:
            page: list[tuple[str, int]] = []
            for item in itertools.chain(_listing(src, bucket, after), [None]):
                if item is not None:
                    page.append(item)
                if page and (item is None or len(page) >= _PAGE_SIZE):
                    self._copy_page(pool, src, dst, bucket, page)
                    page = []
        except _s3_errors() as exc:
            raise MigrationError("migration_failed", f"could not list bucket {bucket} ({type(exc).__name__})") from None
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _copy_page(self, pool: ThreadPoolExecutor, src, dst, bucket: str, page: list[tuple[str, int]]) -> None:
        futures = [pool.submit(self._guarded_copy, src, dst, bucket, key, size) for key, size in page]
        pending: set[Future] = set(futures)
        while pending:
            done, pending = wait(pending, timeout=_POLL_S)
            for future in done:
                future.result()
            self._raise_if_stopped()
        self._state["cursor"] = {"bucket": bucket, "after": page[-1][0]}
        _write_state(self._paths, self._state)

    def _guarded_copy(self, src, dst, bucket: str, key: str, size: int) -> int:
        try:
            return _copy_object(src, dst, bucket, key, size)
        except (*_s3_errors(), OSError) as exc:
            if self._should_stop():
                raise MigrationStopped from None
            if shutil.disk_usage(self._paths.root).free < _LOW_SPACE_BYTES:
                raise MigrationError("migration_no_space", f"the disk filled up while copying {bucket}/{key}") from None
            raise MigrationError("migration_failed", f"could not copy {bucket}/{key} ({type(exc).__name__})") from None

    def _validate(self, src, dst) -> dict:
        """Compara chave e tamanho de todo objeto, bucket a bucket; devolve totais de objetos e bytes."""
        objects = size_total = 0
        try:
            buckets = sorted(b["Name"] for b in src.list_buckets()["Buckets"])
            for bucket in buckets:
                self._raise_if_stopped()
                for left, right in itertools.zip_longest(_listing(src, bucket), _listing(dst, bucket)):
                    if left != right:
                        key = (left or right)[0]
                        raise MigrationError("migration_failed", f"validation mismatch in bucket {bucket} at {key}")
                    objects += 1
                    size_total += left[1]
        except _s3_errors() as exc:
            raise MigrationError("migration_failed", f"validation could not list the buckets ({type(exc).__name__})") from None
        return {"buckets": len(buckets), "objects": objects, "bytes": size_total}


def _check_space(paths: StoragePaths, legacy_data: Path) -> None:
    source, existing = _tree_bytes(legacy_data), _tree_bytes(paths.data)
    required = max(source - existing, 0) + max(MARGIN_MIN_BYTES, int(source * MARGIN_RATIO))
    free = shutil.disk_usage(paths.root).free
    if free < required:
        raise MigrationError(
            "migration_no_space",
            f"not enough free disk space to migrate: {_human(required)} needed, {_human(free)} free. "
            f"Your data in {legacy_data} is untouched; free up space and press Retry.",
        )


def run(
    home: Path,
    credentials: Credentials,
    new_binary: Path,
    *,
    should_stop: Callable[[], bool],
    say: Callable[[str], None],
) -> Outcome:
    """Migra o layout anterior se houver dados e a migração não estiver concluída.

    Sem pasta legada devolve `Outcome()` sem tocar em nada. Levanta `MigrationError` (origem intacta)
    ou `MigrationStopped`. Não move a pasta legada: veja `archive_legacy`.
    """
    paths = StoragePaths.for_home(home)
    root = legacy_root(home)
    if not root.is_dir():
        return Outcome()
    state = _read_state(paths)
    if state.get("status") == "done":
        return Outcome(populated=bool(state.get("source", {}).get("buckets")), archive_pending=True)
    data = root / "data"
    if not _has_data(data):
        _write_state(paths, {"version": STATE_VERSION, "status": "done", "finished_at": _now(), "source": {"buckets": 0, "objects": 0, "bytes": 0}, "warnings": []})
        return Outcome(archive_pending=True)
    try:
        binary = legacy_storage.locate_binary(root)
    except legacy_storage.LegacyBinaryError as exc:
        raise MigrationError("migration_legacy_binary_missing", str(exc)) from None
    _check_space(paths, data)
    _Run(home, credentials, new_binary, binary, should_stop, say).execute()
    return Outcome(populated=True, archive_pending=True)


def archive_legacy(home: Path, say: Callable[[str], None]) -> bool:
    """Move a pasta legada inteira para `<home>/storage/backup/` (rename atômico; o flock legado já foi solto).

    Se `backup/` já existe, a pasta legada fica onde está (aviso): nunca se sobrescreve nem apaga backup.
    """
    paths = StoragePaths.for_home(home)
    root = legacy_root(home)
    if not os.path.lexists(root):
        return False
    if os.path.lexists(paths.backup):
        say(f"aviso: {paths.backup} já existe; a pasta {root} não foi movida.")
        return False
    try:
        os.rename(root, paths.backup)
    except OSError as exc:
        raise MigrationError(
            "migration_failed",
            f"the data was migrated but {root} could not be moved to {paths.backup} ({exc.strerror}); press Retry",
        ) from None
    say(f"a pasta do storage anterior foi movida para {paths.backup} (backup; não é apagado automaticamente).")
    return True
