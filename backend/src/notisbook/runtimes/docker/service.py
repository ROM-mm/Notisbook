"""Instalação, recriação e controle dos runtimes Docker (container persistente compartilhado).

O app é o único dono do container: ele é marcado com labels de dono e qualquer container de mesmo
nome sem essas labels é tratado como alheio e nunca é alterado. O container só enxerga as pastas
montadas no mesmo caminho do Mac (raiz dos notebooks e, se informada, Connections); nada
de `~/.aws` nem de `catalog.db`. Chamadas ao CLI usam argv fixo (ver `cli`) e o log do job nunca
contém o `$HOME` do operador.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import sys
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...config import default_root
from ...jobs import Job, JobRegistry
from ...platform_support import host_platform
from ...spark.kernelspec import kernels_dir, legacy_kernels_dir
from . import catalog, cli, kernelspec, launch
from .engine import (
    HOST_NET_HINT,
    Engine,
    EngineResolver,
    HostNetProbe,
    env_for,
    use_engine,
)

log = logging.getLogger(__name__)

GLUE_UNSUPPORTED_MESSAGE = "Glue runtime is only supported on macOS in this version"
DOCKER_DOWN_MESSAGE = "Docker indisponível: inicie o Docker Desktop ou o Colima e tente de novo"
ENGINE_UNSUPPORTED_MESSAGE = (
    "A engine Docker detectada não é o Docker Desktop nem o Colima e não é suportada pelo runtime Glue"
)
PHASES = ("docker", "image", "container", "validate", "kernelspec")
OWNER_LABEL = "notisbook.owner"
OWNER_VALUE = "notisbook"
RUNTIME_LABEL = "notisbook.runtime"
# Pasta de dados que criou o container: a raiz dos notebooks pode ficar fora dela, então a montagem não a identifica.
HOME_LABEL = "notisbook.home"
# Montagem de containers criados antes de o runtime deixar de usá-la; tolerada, nunca exigida nem criada.
LEGACY_WAREHOUSE_DIR = "warehouse"
VALIDATE_SCRIPT = "validate_runtime.py"
# Imagem Glue: ~5 GiB de conteúdo e ~12 GiB em disco; o disco da VM do Docker é um arquivo no disco do Mac.
MIN_BUILD_FREE_BYTES = 15 * 1024**3
BUILD_TIMEOUT_S = 3600.0
VALIDATE_TIMEOUT_S = 900.0
INSPECT_TIMEOUT_S = 10.0
STOP_TIMEOUT_S = 60.0
_DOCKERFILE_PREVIEW_BYTES = 64 * 1024
_SENSITIVE_HOME_DIRS = (".aws", ".ssh", ".gnupg", ".kube", ".docker")
_FORBIDDEN_CHARS = re.compile(r"[,\"\x00-\x1f\x7f]")
_FROM = re.compile(r"^\s*FROM\s+(\S+)", re.IGNORECASE | re.MULTILINE)
_IMAGE_NAMESPACE = "notisbook/"
_KERNEL_PREFIX = "notisbook-docker-"


class InstallError(Exception):
    """Falha esperada do job de instalação; a mensagem vai ao operador."""


class InstallInProgress(Exception):
    """Já há job ou operação em andamento para o runtime."""


class SessionsActive(Exception):
    """Há sessão de kernel usando o runtime."""


def glue_supported() -> bool:
    """O runtime Glue roda em Docker Desktop ou Colima; só o macOS arm64 o suporta."""
    return host_platform() == "darwin-arm64"


def _engine_status(resolver: EngineResolver) -> tuple[Engine | None, bool]:
    """Engine resolvida e se o Glue pode usá-la agora; fora do macOS nem consulta o daemon. Bloqueante.

    Engine `other` volta como (engine, False): é detectada mas não suportada.
    """
    if not glue_supported():
        return None, False
    engine = resolver.resolve()
    if engine is None or engine.id == "other":
        return engine, False
    return engine, cli.is_available(env=env_for(engine))


def _engine_state(engine: Engine | None) -> dict[str, str] | None:
    """Engine para a UI; `host_networking` fica `unknown` onde a sonda ainda não rodou e `n/a` onde não se aplica."""
    if engine is None:
        return None
    return {
        "id": engine.id,
        "label": engine.label,
        "source": engine.source,
        "host_networking": "unknown" if engine.probe_host_net else "n/a",
    }


class DockerUnavailable(Exception):
    """O daemon Docker não responde."""


class EngineUnsupported(Exception):
    """A engine detectada não é Docker Desktop nem Colima."""


class ContainerMissing(Exception):
    """O container do runtime não existe."""


class ContainerForeign(Exception):
    """Existe um container com o nome do runtime que não pertence ao Notisbook."""


class MountRejected(ValueError):
    """Pasta recusada para montagem; `field` é o campo do corpo da requisição."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


@dataclass(frozen=True)
class MountPlan:
    notebooks: Path
    connections: Path | None = None

    @property
    def paths(self) -> list[Path]:
        ordered = [self.notebooks, *([self.connections] if self.connections else [])]
        return list(dict.fromkeys(ordered))


@dataclass(frozen=True)
class ContainerInfo:
    status: str
    running: bool
    labels: dict[str, str]
    mounts: tuple[str, ...]
    extra_hosts: tuple[str, ...] = ()

    def owned_by(self, runtime: catalog.DockerRuntime) -> bool:
        return self.labels.get(OWNER_LABEL) == OWNER_VALUE and self.labels.get(RUNTIME_LABEL) == runtime.key


def _same_path(a: str, b: Path) -> bool:
    try:
        left, right = Path(a).resolve(), b.resolve()
        if left.exists() and right.exists():
            return os.path.samefile(left, right)
        return left == right
    except OSError:
        return False


def mounted_from(info: ContainerInfo, home: Path) -> bool:
    """O container foi criado a partir desta pasta de dados.

    Vale a label `notisbook.home` (containers novos, mesmo com a raiz dos notebooks fora da pasta de dados) ou, nos
    criados antes dela, a montagem exata do `<home>/warehouse` legado.
    """
    labeled = info.labels.get(HOME_LABEL)
    if labeled is not None:
        return _same_path(labeled, home)
    legacy = home / LEGACY_WAREHOUSE_DIR
    return any(_same_path(mount, legacy) for mount in info.mounts)


def missing_hosts(info: ContainerInfo, engine: Engine) -> list[str]:
    """Aliases `--add-host` que a engine exige e o container não tem (criado antes do alias ou em outra engine)."""
    return [entry for entry in engine.extra_hosts if entry not in info.extra_hosts]


def hosts_drift_message(engine: Engine, missing: list[str]) -> str:
    return (
        f"O container foi criado sem o alias de host ({', '.join(missing)}) que o {engine.label} exige; "
        "use Recriar para aplicá-lo"
    )


def _parts(path: Path) -> tuple[str, ...]:
    # O APFS do Mac ignora caixa por padrão; comparar sem caixa só recusa mais.
    return tuple(part.casefold() for part in path.parts)


def _within(child: Path, parent: Path) -> bool:
    """True se `child` é `parent` ou está dentro dele."""
    base = _parts(parent)
    return _parts(child)[: len(base)] == base


def check_mount(raw: str, field: str, data_home: Path) -> Path:
    """Caminho resolvido de uma pasta montável; levanta `MountRejected`. I/O bloqueante.

    O Docker só compartilha o `$HOME` com a VM e o container usa rede host: recusa o próprio `$HOME`, seus
    ancestrais, pastas fora dele, diretórios sensíveis do home, a pasta de dados do Notisbook (que
    guarda o `catalog.db`) e qualquer pasta que a contenha. Dentro da pasta de dados só valem
    `notebooks/`. Vírgula e aspas ficam fora porque o `--mount` é CSV.
    """
    if not isinstance(raw, str) or not raw.startswith("/"):
        raise MountRejected(field, "O caminho deve ser absoluto")
    if _FORBIDDEN_CHARS.search(raw):
        raise MountRejected(field, "O caminho não pode conter vírgula, aspas ou caracteres de controle")
    try:
        resolved = Path(raw).resolve(strict=True)
    except FileNotFoundError as exc:
        raise MountRejected(field, "Pasta não encontrada") from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise MountRejected(field, "Caminho inválido") from exc
    if _FORBIDDEN_CHARS.search(str(resolved)):
        raise MountRejected(field, "O caminho não pode conter vírgula, aspas ou caracteres de controle")
    if not resolved.is_dir():
        raise MountRejected(field, "Não é uma pasta")
    home = Path.home().resolve()
    data = data_home.resolve()
    if _within(home, resolved):
        raise MountRejected(field, "Não pode ser a pasta pessoal nem um ancestral dela")
    if not _within(resolved, home):
        raise MountRejected(field, "Deve ficar dentro da pasta pessoal (o Docker só compartilha o $HOME)")
    if any(_within(resolved, home / name) for name in _SENSITIVE_HOME_DIRS):
        raise MountRejected(field, "Pasta sensível do usuário não pode ser montada no container")
    if _within(data, resolved):
        raise MountRejected(field, "Não pode ser a pasta de dados do Notisbook nem conter ela")
    if _within(resolved, data) and not _within(resolved, default_root(data)):
        raise MountRejected(field, "Dentro da pasta de dados do Notisbook só são aceitos os notebooks")
    return resolved


def _parse_container(raw: dict[str, Any]) -> ContainerInfo:
    state = raw.get("State") or {}
    labels = (raw.get("Config") or {}).get("Labels") or {}
    mounts = tuple(
        str(m.get("Source"))
        for m in raw.get("Mounts") or []
        if m.get("Type") == "bind" and m.get("Source") == m.get("Destination")
    )
    return ContainerInfo(
        status=str(state.get("Status") or "unknown"),
        running=bool(state.get("Running")),
        labels={str(k): str(v) for k, v in labels.items()},
        mounts=mounts,
        extra_hosts=tuple(str(h) for h in (raw.get("HostConfig") or {}).get("ExtraHosts") or []),
    )


def inspect_container(runtime: catalog.DockerRuntime, timeout: float = INSPECT_TIMEOUT_S) -> ContainerInfo | None:
    """None se o container não existe; `DockerError` se o daemon falhar. Bloqueante."""
    result = cli.run(["container", "inspect", runtime.container], timeout=timeout)
    if result.returncode != 0:
        if "no such" in result.stderr.lower():
            return None
        raise cli.DockerError("docker container inspect: falha ao consultar o container")
    try:
        return _parse_container(json.loads(result.stdout)[0])
    except (ValueError, IndexError, TypeError, AttributeError) as exc:
        raise cli.DockerError("docker container inspect: resposta inválida") from exc


def image_size(runtime: catalog.DockerRuntime) -> int | None:
    """Tamanho da imagem em bytes, ou None se ausente. Bloqueante."""
    result = cli.run(["image", "inspect", "--format", "{{.Size}}", runtime.image], timeout=INSPECT_TIMEOUT_S)
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip())
    except ValueError:
        return 0


def _dockerfile_info(runtime: catalog.DockerRuntime) -> dict[str, Any]:
    path = runtime.dockerfile_path
    try:
        with path.open("rb") as handle:
            text = handle.read(_DOCKERFILE_PREVIEW_BYTES).decode("utf-8", errors="replace")
    except OSError:
        text = ""
    match = _FROM.search(text)
    base, _, digest = (match.group(1) if match else "").partition("@")
    return {
        "path": path.relative_to(catalog.RUNTIMES_DIR.parent).as_posix(),
        "text": text,
        "base_image": base or None,
        "base_digest": digest or None,
    }


def _versions(checks: dict[str, Any]) -> dict[str, str]:
    """Versões relatadas pelas checagens do `validate_runtime` (python, spark, java, ...)."""
    found: dict[str, str] = {}
    for name, result in checks.items():
        if isinstance(result, dict) and isinstance(result.get("version"), str):
            found[name] = result["version"]
    return found


def _stale_kernelspecs(root: Path, require_ours: bool) -> list[Path]:
    """Pastas `notisbook-docker-*` de `root` cujo runtime não está mais no catálogo.

    Só conta quem tem `metadata.notisbook_docker.key` válido. Com `require_ours` (pasta global legada,
    compartilhada com terceiros) o `argv[0]` também precisa estar sob o `sys.prefix` deste ambiente.
    """
    keys = {runtime.key for runtime in catalog.CATALOG}
    names = {runtime.kernel_name for runtime in catalog.CATALOG}
    found: list[Path] = []
    try:
        entries = sorted(root.glob(f"{_KERNEL_PREFIX}*"))
    except OSError:
        return found
    for spec_dir in entries:
        if spec_dir.is_symlink() or not spec_dir.is_dir() or spec_dir.name in names:
            continue
        try:
            spec = json.loads((spec_dir / "kernel.json").read_text(encoding="utf-8"))
            key = spec["metadata"][kernelspec.METADATA_KEY]["key"]
            python = Path(os.path.abspath(spec["argv"][0]))
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            continue
        if not isinstance(key, str) or key in keys:
            continue
        if require_ours and not python.is_relative_to(Path(sys.prefix).absolute()):
            continue
        found.append(spec_dir)
    return found


def _prune_stale_kernelspecs(home: Path) -> None:
    """Apaga os kernelspecs de runtimes removidos do catálogo, no home e na pasta global legada; falhas viram warning."""
    for root, require_ours in ((kernels_dir(home), False), (legacy_kernels_dir(), True)):
        for spec_dir in _stale_kernelspecs(root, require_ours):
            try:
                shutil.rmtree(spec_dir)
                log.info("removed stale docker kernelspec %s", spec_dir.name)
            except OSError as exc:
                log.warning("cannot remove stale docker kernelspec %s: %s", spec_dir.name, type(exc).__name__)


def _docker_json(args: list[str]) -> list[dict[str, Any]]:
    """Saída JSON (lista) de `docker <args>`; vazia se o comando falha. Bloqueante."""
    result = cli.run(args, timeout=INSPECT_TIMEOUT_S)
    if result.returncode != 0:
        return []
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _prune_stale_containers() -> set[str]:
    """Remove containers com o rótulo de dono cujo runtime saiu do catálogo; devolve as imagens deles.

    O filtro é re-checado no inspect: sem `notisbook.owner=notisbook` e `notisbook.runtime` fora do catálogo,
    o container não é tocado.
    """
    keys = {runtime.key for runtime in catalog.CATALOG}
    listed = cli.run(
        ["container", "ls", "-a", "-q", "--filter", f"label={OWNER_LABEL}={OWNER_VALUE}"], timeout=INSPECT_TIMEOUT_S
    )
    ids = listed.stdout.split() if listed.returncode == 0 else []
    images: set[str] = set()
    for container_id in ids:
        # Inspect one at a time: a container that vanished must not hide the others, and a failure only skips that item.
        try:
            inspected = _docker_json(["container", "inspect", container_id])
            if not inspected:
                continue
            raw = inspected[0]
            labels = (raw.get("Config") or {}).get("Labels") or {}
            runtime_key = labels.get(RUNTIME_LABEL)
            if labels.get(OWNER_LABEL) != OWNER_VALUE or not runtime_key or runtime_key in keys:
                continue
            name = str(raw.get("Name") or raw.get("Id") or "")[:80].lstrip("/")
            result = cli.run(["container", "rm", "-f", str(raw["Id"])], timeout=STOP_TIMEOUT_S)
        except cli.DockerError as exc:
            log.warning("cannot prune container %s: %s", container_id[:12], exc)
            continue
        if result.returncode != 0:
            log.warning("cannot remove stale container %s", name)
            continue
        log.info("removed stale container %s", name)
        images.add(str((raw.get("Config") or {}).get("Image") or ""))
    return images


def _prune_stale_images(candidates: set[str]) -> None:
    """Remove as imagens `notisbook/*` que o catálogo não usa mais.

    Candidatas: a imagem de cada container removido e as imagens construídas pelo app (rótulo de dono).
    Sem `-f`: o Docker recusa a remoção de imagem em uso e as camadas da base, que não têm rótulo, ficam.
    """
    current = {runtime.image for runtime in catalog.CATALOG}
    listed = cli.run(
        ["image", "ls", "--filter", f"label={OWNER_LABEL}={OWNER_VALUE}", "--format", "{{.Repository}}:{{.Tag}}"],
        timeout=INSPECT_TIMEOUT_S,
    )
    if listed.returncode == 0:
        candidates |= set(listed.stdout.split())
    for image in sorted(candidates):
        if image in current or not image.startswith(_IMAGE_NAMESPACE) or image.endswith(":<none>"):
            continue
        result = cli.run(["image", "rm", image], timeout=STOP_TIMEOUT_S)
        if result.returncode == 0:
            log.info("removed stale image %s", image)
        else:
            log.warning("cannot remove stale image %s", image)


class DockerRuntimes:
    def __init__(
        self,
        home: Path,
        jobs: JobRegistry,
        notebooks_root: Callable[[], Path],
        has_active_session: Callable[[str], bool] | None = None,
        engines: EngineResolver | None = None,
    ) -> None:
        self._engines = engines or EngineResolver()
        self._home = home
        self._jobs = jobs
        self._notebooks_root = notebooks_root
        self._has_active_session = has_active_session or (lambda _name: False)
        # kernel name -> (job id, kind); stop/restart/remove não têm job (id vazio).
        self._active: dict[str, tuple[str, str]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._host_net = HostNetProbe()
        self._port: int | None = None

    def bind_port(self, port: int) -> None:
        """Porta do backend, alvo da sonda de host networking."""
        self._port = port

    def host_net_status(
        self, runtime: catalog.DockerRuntime, engine: Engine, *, use_cache: bool = True
    ) -> str:
        """`ok`, `disabled` ou `unknown` (sem porta, engine sem sonda ou sonda inconclusiva). Bloqueante."""
        if self._port is None:
            return "unknown"
        return self._host_net.check(engine, runtime.container, self._port, use_cache=use_cache)

    def forget_host_net(self) -> None:
        self._host_net.invalidate()

    @property
    def engines(self) -> EngineResolver:
        return self._engines

    @property
    def engine_error(self) -> str | None:
        """Mensagem de `NOTISBOOK_DOCKER_ENGINE` inválido; None com configuração válida."""
        return self._engines.config_error

    def try_acquire(self, name: str, job_id: str, kind: str) -> bool:
        """Lock por runtime, compartilhado por instalação, recriação, stop, restart e remoção."""
        if name in self._active:
            return False
        self._active[name] = (job_id, kind)
        return True

    def release(self, name: str) -> None:
        self._active.pop(name, None)

    def is_mutating(self, name: str, kind: str | None = None) -> bool:
        """True enquanto o lock do kernel `name` está tomado (por operação de `kind`, se dado)."""
        held = self._active.get(name)
        return held is not None and (kind is None or held[1] == kind)

    def active_job(self, name: str) -> tuple[str, str] | None:
        held = self._active.get(name)
        return held if held is not None and held[0] else None

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def start_prune_stale(self) -> None:
        """Em segundo plano, apaga os restos de runtimes que saíram do catálogo (kernelspec, container, imagem)."""
        self._spawn(self._prune_stale())

    async def _prune_stale(self) -> None:
        """Nunca levanta: falha vira warning e o próximo boot tenta de novo. Só toca no que tem rótulo/registro do app."""
        try:
            await asyncio.to_thread(_prune_stale_kernelspecs, self._home)
            engine, available = await asyncio.to_thread(_engine_status, self._engines)
            if engine is None or not available:
                return
            with use_engine(engine):
                images = await asyncio.to_thread(_prune_stale_containers)
                await asyncio.to_thread(_prune_stale_images, images)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - o startup não pode cair por causa da limpeza
            log.warning("stale docker runtime cleanup failed: %s", type(exc).__name__)

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # --- montagens ---

    def plan_mounts(self, connections_dir: str | None) -> MountPlan:
        """Valida as pastas a montar (levanta `MountRejected`). I/O bloqueante: use `to_thread`."""
        return MountPlan(
            notebooks=check_mount(str(self._notebooks_root()), "notebooks_root", self._home),
            connections=check_mount(connections_dir, "connections_dir", self._home) if connections_dir else None,
        )

    def _mount_drift(self, registered: tuple[str, ...], plan: MountPlan, check_connections: bool) -> dict[str, list[str]]:
        """Montagens que faltam e as que sobram no container em relação às atuais (o `warehouse/` legado não conta)."""
        expected = {str(p) for p in (plan.paths if check_connections else [plan.notebooks])}
        legacy = {str(self._home / LEGACY_WAREHOUSE_DIR), str((self._home / LEGACY_WAREHOUSE_DIR).resolve())}
        have = set(registered)
        return {
            "missing": sorted(expected - have),
            "extra": sorted(have - expected - legacy) if check_connections else [],
        }

    # --- estado ---

    async def describe(self, runtime: catalog.DockerRuntime, connections_dir: str | None = None) -> dict[str, Any]:
        """Estado do runtime para a UI; sem Docker, só o que o disco informa (nunca levanta por isso)."""
        engine, available = await asyncio.to_thread(_engine_status, self._engines)
        registration = await asyncio.to_thread(kernelspec.read_registration, self._home, runtime)
        saved = await asyncio.to_thread(kernelspec.read_packages, self._home, runtime) or {}
        held = self.active_job(runtime.kernel_name)
        state: dict[str, Any] = {
            "key": runtime.key,
            "label": runtime.label,
            "kernel_name": runtime.kernel_name,
            "formats": list(runtime.formats),
            "image": runtime.image,
            "container_name": runtime.container,
            "dockerfile": await asyncio.to_thread(_dockerfile_info, runtime),
            "available": available,
            "engine": _engine_state(engine),
            "engine_error": self._engines.config_error,
            "installed_engine": kernelspec.installed_engine(registration),
            "installed": registration is not None,
            "busy": self.is_mutating(runtime.kernel_name),
            "job": {"id": held[0], "kind": held[1]} if held else None,
            "image_present": None,
            "image_size": None,
            "container": None,
            "mounts": None,
            "versions": saved.get("versions") or {},
        }
        if engine is None or not available:
            self._host_net.invalidate()
            return state
        with use_engine(engine):
            try:
                size = await asyncio.to_thread(image_size, runtime)
            except cli.DockerError as exc:
                log.warning("falha ao inspecionar a imagem: %s", exc)
            else:
                state["image_present"] = size is not None
                state["image_size"] = size
            try:
                info = await asyncio.to_thread(inspect_container, runtime)
            except cli.DockerError as exc:
                log.warning("falha ao inspecionar o container: %s", exc)
                info = None
        state["container"] = (
            None
            if info is None
            else {"status": info.status, "running": info.running, "owned": info.owned_by(runtime)}
        )
        state["mounts"] = await self._mounts_state(info, connections_dir, engine)
        if (
            engine.probe_host_net
            and info is not None
            and info.running
            and info.owned_by(runtime)
            and mounted_from(info, self._home)
            and state["engine"] is not None
        ):
            # Só container nosso e rodando (a sonda executa código nele); com cache positivo não executa nada, o negativo sonda a cada GET (teto de HOST_NET_EXEC_TIMEOUT_S, 10 s).
            status = await asyncio.to_thread(self.host_net_status, runtime, engine)
            state["engine"]["host_networking"] = status
        return state

    async def _mounts_state(
        self, info: ContainerInfo | None, connections_dir: str | None, engine: Engine
    ) -> dict[str, Any]:
        """Pastas e aliases de host do container frente às atuais; qualquer diferença marca `stale` (Recriar)."""
        registered = list(info.mounts) if info is not None else []
        hosts = missing_hosts(info, engine) if info is not None else []
        body: dict[str, Any] = {
            "registered": registered, "current": None, "stale": bool(hosts), "missing": [], "extra": [],
            "missing_hosts": hosts, "error": None,
        }  # fmt: skip
        try:
            plan = await asyncio.to_thread(self.plan_mounts, connections_dir)
        except MountRejected as exc:
            body["error"] = f"{exc.field}: {exc.message}"
            return body
        except OSError:
            body["error"] = "não foi possível preparar as pastas do runtime"
            return body
        body["current"] = [str(p) for p in plan.paths]
        if info is not None:
            drift = self._mount_drift(info.mounts, plan, check_connections=connections_dir is not None)
            body.update(drift, stale=bool(drift["missing"] or drift["extra"] or hosts))
        return body

    async def details(self, runtime: catalog.DockerRuntime, connections_dir: str | None = None) -> dict[str, Any]:
        """`describe` mais python e pacotes gravados na instalação (somente leitura)."""
        state = await self.describe(runtime, connections_dir)
        saved = await asyncio.to_thread(kernelspec.read_packages, self._home, runtime) or {}
        state["python"] = saved.get("python")
        state["packages"] = saved.get("packages") or []
        return state

    # --- instalação ---

    def start_install(self, runtime: catalog.DockerRuntime, plan: MountPlan, recreate: bool) -> Job:
        """Registra o job e o executa em segundo plano.

        Síncrono de propósito: a checagem de sessões e o lock não têm `await` entre si.
        """
        name = runtime.kernel_name
        if recreate and self._has_active_session(name):
            raise SessionsActive(runtime.key)
        if self.is_mutating(name):
            raise InstallInProgress(runtime.key)
        job = self._jobs.create("docker-recreate" if recreate else "docker-install", runtime.key)
        self.try_acquire(name, job.id, "recreate" if recreate else "install")
        self._spawn(self._run(job, runtime, plan, recreate))
        return job

    async def _run(self, job: Job, runtime: catalog.DockerRuntime, plan: MountPlan, recreate: bool) -> None:
        try:
            await job.start()
            engine = await self._phase_docker(job)
            # Fixa a engine do job: o resolver não a troca no meio da instalação.
            with self._engines.pinned(), use_engine(engine):
                await self._phase_image(job, runtime)
                await self._phase_container(job, runtime, plan, recreate, engine)
                checks = await self._phase_validate(job, runtime, engine)
                await self._phase_kernelspec(job, runtime, checks, engine)
            await job.finish("succeeded")
        except asyncio.CancelledError:
            await job.finish("failed", "cancelado")
            raise
        except InstallError as exc:
            await job.finish("failed", cli.redact_home(str(exc)))
        except (cli.DockerError, launch.LaunchError, OSError) as exc:
            log.warning("instalação do runtime %s falhou: %s", runtime.key, type(exc).__name__)
            await job.finish("failed", cli.redact_home(str(exc)) or type(exc).__name__)
        except Exception:
            log.exception("falha inesperada instalando o runtime %s", runtime.key)
            await job.finish("failed", "erro inesperado; veja o log do servidor")
        finally:
            self.release(runtime.kernel_name)

    @staticmethod
    async def _emit(job: Job, phase: str, line: str) -> None:
        await job.emit(phase, cli.redact_home(line), PHASES.index(phase) / len(PHASES))

    async def _phase_docker(self, job: Job) -> Engine:
        if not glue_supported():
            raise InstallError(GLUE_UNSUPPORTED_MESSAGE)
        await self._emit(job, "docker", "Verificando o Docker")
        engine = await asyncio.to_thread(self._engines.resolve)
        if engine is None:
            raise InstallError(self._engines.config_error or DOCKER_DOWN_MESSAGE)
        if engine.id == "other":
            raise InstallError(ENGINE_UNSUPPORTED_MESSAGE)
        result = await asyncio.to_thread(self._server_version, engine)
        if result is None:
            raise InstallError(DOCKER_DOWN_MESSAGE)
        await self._emit(job, "docker", f"{engine.label} disponível (servidor {result})")
        return engine

    @staticmethod
    def _server_version(engine: Engine) -> str | None:
        try:
            out = cli.run(
                ["info", "--format", "{{.ServerVersion}}"], timeout=cli.AVAILABILITY_TIMEOUT_S, env=env_for(engine)
            )
        except cli.DockerError:
            return None
        return out.stdout.strip() or "?" if out.returncode == 0 else None

    async def _phase_image(self, job: Job, runtime: catalog.DockerRuntime) -> None:
        await self._emit(job, "image", f"Verificando a imagem {runtime.image}")
        if await asyncio.to_thread(image_size, runtime) is not None:
            await self._emit(job, "image", f"Imagem {runtime.image} já existe; build pulado")
            return
        if not runtime.dockerfile_path.is_file():
            raise InstallError("Dockerfile do runtime não encontrado no pacote")
        free = await asyncio.to_thread(lambda: shutil.disk_usage(Path.home()).free)
        if free < MIN_BUILD_FREE_BYTES:
            raise InstallError(
                f"Espaço livre insuficiente para o build: {free / 1024**3:.1f} GiB livres, "
                f"são necessários cerca de {MIN_BUILD_FREE_BYTES // 1024**3} GiB"
            )
        await self._emit(job, "image", f"Imagem ausente; construindo {runtime.image} (pode levar vários minutos)")

        async def forward(line: str) -> None:
            await job.emit("image", line, PHASES.index("image") / len(PHASES))

        code = await cli.stream(
            ["build", "--progress=plain", "--label", f"{OWNER_LABEL}={OWNER_VALUE}", "-t", runtime.image, "-f", str(runtime.dockerfile_path), str(runtime.context_dir)],
            forward,
            timeout=BUILD_TIMEOUT_S,
        )
        if code != 0:
            raise InstallError(f"O build da imagem falhou (código {code})")
        await self._emit(job, "image", f"Imagem {runtime.image} construída")

    async def _phase_container(
        self, job: Job, runtime: catalog.DockerRuntime, plan: MountPlan, recreate: bool, engine: Engine
    ) -> None:
        name = runtime.container
        await self._emit(job, "container", f"Verificando o container {name}")
        info = await asyncio.to_thread(inspect_container, runtime)
        if info is not None and not info.owned_by(runtime):
            raise InstallError(
                f"Já existe um container chamado {name} que não pertence ao Notisbook; "
                "ele não foi alterado. Remova ou renomeie esse container e tente de novo"
            )
        if info is not None and recreate:
            await self._emit(job, "container", "Removendo o container anterior para recriá-lo")
            await self._docker_ok(["rm", "-f", name], "remover o container anterior")
            info = None
        if info is None:
            await self._emit(job, "container", "Criando o container com as pastas montadas:")
            for path in plan.paths:
                await self._emit(job, "container", f"  {path}")
            await self._docker_ok(self._run_args(runtime, plan, self._home, engine), "criar o container", timeout=120.0)
            await self._emit(job, "container", f"Container {name} criado e iniciado")
            return
        drift = self._mount_drift(info.mounts, plan, check_connections=plan.connections is not None)
        if drift["missing"] or drift["extra"]:
            raise InstallError("As pastas montadas no container estão defasadas; use Recriar para aplicar as atuais")
        if hosts := missing_hosts(info, engine):
            raise InstallError(hosts_drift_message(engine, hosts))
        if not info.running:
            await self._docker_ok(["start", name], "iniciar o container", timeout=launch.START_TIMEOUT_S)
        await self._emit(job, "container", f"Container {name} já existe com as pastas atuais; reaproveitado")

    @staticmethod
    def _run_args(runtime: catalog.DockerRuntime, plan: MountPlan, home: Path, engine: Engine) -> list[str]:
        args = [
            "run", "-d",
            "--name", runtime.container,
            "--label", f"{OWNER_LABEL}={OWNER_VALUE}",
            "--label", f"{RUNTIME_LABEL}={runtime.key}",
            "--label", f"{HOME_LABEL}={home.resolve()}",
            "--init",
            "--network", "host",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--tmpfs", "/run/notisbook:mode=1777",
            "--restart", "no",
            "--user", "hadoop",
        ]  # fmt: skip
        for entry in engine.extra_hosts:
            args += ["--add-host", entry]
        for path in plan.paths:
            args += ["--mount", f"type=bind,source={path},target={path}"]
        return [*args, runtime.image]

    @staticmethod
    async def _docker_ok(args: list[str], action: str, timeout: float = 60.0) -> None:
        result = await asyncio.to_thread(lambda: cli.run(args, timeout=timeout))
        if result.returncode != 0:
            tail = cli.redact_home((result.stderr.strip().splitlines() or [""])[-1])[:300]
            raise InstallError(f"Não foi possível {action}" + (f": {tail}" if tail else ""))

    async def _phase_validate(self, job: Job, runtime: catalog.DockerRuntime, engine: Engine) -> dict[str, Any]:
        await self._emit(job, "validate", "Validando o runtime dentro do container (Spark, Glue e kernel)")
        if engine.probe_host_net:
            # Sem cache: a instalação confirma a rede host de agora, antes de gravar o kernelspec.
            status = await asyncio.to_thread(self.host_net_status, runtime, engine, use_cache=False)
            if status == "disabled":
                raise InstallError(HOST_NET_HINT)
        script = (runtime.context_dir / VALIDATE_SCRIPT).read_text(encoding="utf-8")
        result = await asyncio.to_thread(
            lambda: cli.run(["exec", "-i", runtime.container, "python3", "-"], input_text=script, timeout=VALIDATE_TIMEOUT_S)
        )
        try:
            checks = json.loads(result.stdout)
        except ValueError:
            tail = cli.redact_home((result.stderr.strip().splitlines() or [""])[-1])[:300]
            raise InstallError("A validação não produziu resultado" + (f": {tail}" if tail else "")) from None
        if not isinstance(checks, dict):
            raise InstallError("A validação produziu um resultado inválido")
        failed: list[str] = []
        for check, outcome in checks.items():
            ok = isinstance(outcome, dict) and outcome.get("ok") is True
            detail = "" if ok else f" ({outcome.get('error', 'sem detalhe')})" if isinstance(outcome, dict) else ""
            await self._emit(job, "validate", f"{check}: {'ok' if ok else 'FALHOU'}{detail}")
            if not ok:
                failed.append(check)
        if failed or result.returncode != 0:
            raise InstallError("A validação do runtime falhou: " + (", ".join(failed) or f"código {result.returncode}"))
        return checks

    async def _phase_kernelspec(
        self, job: Job, runtime: catalog.DockerRuntime, checks: dict[str, Any], engine: Engine
    ) -> None:
        await self._emit(job, "kernelspec", f"Gravando o kernelspec {runtime.kernel_name}")
        data = await asyncio.to_thread(launch.packages, runtime)
        data["versions"] = _versions(checks)
        await asyncio.to_thread(
            kernelspec.write_kernelspec, self._home, runtime, packages=data, engine=engine.id
        )

    # --- stop / restart / remove ---

    async def _control(
        self,
        runtime: catalog.DockerRuntime,
        kind: str,
        action: Callable[[ContainerInfo | None], None],
        engine: Engine | None = None,
        home_only: bool = False,
    ) -> None:
        """Roda `action` (bloqueante, em thread) sob o lock do runtime; exige Docker e container do app.

        Sem `engine`, age na engine selecionada; o encerramento do app passa cada engine alcançável.
        Com `home_only`, container de outra pasta de dados é tratado como alheio (`ContainerForeign`).
        """
        name = runtime.kernel_name
        if self._has_active_session(name):
            raise SessionsActive(runtime.key)
        if not self.try_acquire(name, "", kind):
            raise InstallInProgress(runtime.key)
        try:
            if engine is None:
                target, available = await asyncio.to_thread(_engine_status, self._engines)
            else:
                target, available = engine, await asyncio.to_thread(cli.is_available, env=env_for(engine))
            if target is not None and target.id == "other":
                raise EngineUnsupported
            if target is None or not available:
                raise DockerUnavailable
            with self._engines.pinned(), use_engine(target):
                info = await asyncio.to_thread(inspect_container, runtime)
                if info is not None and not info.owned_by(runtime):
                    raise ContainerForeign(runtime.container)
                if home_only and info is not None and not mounted_from(info, self._home):
                    raise ContainerForeign(runtime.container)
                await asyncio.to_thread(action, info)
        finally:
            self.release(name)

    async def stop(
        self, runtime: catalog.DockerRuntime, engine: Engine | None = None, *, home_only: bool = False
    ) -> None:
        def act(info: ContainerInfo | None) -> None:
            if info is None:
                raise ContainerMissing(runtime.container)
            self._docker_must(["stop", "-t", "10", runtime.container], STOP_TIMEOUT_S, "parar")

        await self._control(runtime, "stop", act, engine, home_only)

    async def restart(self, runtime: catalog.DockerRuntime) -> None:
        def act(info: ContainerInfo | None) -> None:
            if info is None:
                raise ContainerMissing(runtime.container)
            self._docker_must(["restart", "-t", "10", runtime.container], STOP_TIMEOUT_S, "reiniciar")

        await self._control(runtime, "restart", act)

    async def remove(self, runtime: catalog.DockerRuntime) -> None:
        """Apaga o container e o kernelspec; a imagem é mantida."""

        def act(info: ContainerInfo | None) -> None:
            registered = kernelspec.read_registration(self._home, runtime) is not None
            if info is None and not registered:
                raise ContainerMissing(runtime.container)
            if info is not None:
                self._docker_must(["rm", "-f", runtime.container], STOP_TIMEOUT_S, "remover")
            kernelspec.remove_kernelspec(self._home, runtime)

        await self._control(runtime, "remove", act)

    @staticmethod
    def _docker_must(args: list[str], timeout: float, verb: str) -> None:
        result = cli.run(args, timeout=timeout)
        if result.returncode != 0:
            raise cli.DockerError(f"docker: não foi possível {verb} o container")
