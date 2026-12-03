"""Terminal no container Glue: verificação prévia (sem iniciar o container), rc/kill por tag e argv do `docker exec -it`.

O container `notisbook-glue` pertence ao runtime Docker e este módulo nunca o liga: parado vira
`TerminalDockerError("glue_container_stopped")`. As funções bloqueantes (`glue_preflight`, `terminal_prepare`,
`terminal_kill`) devem rodar em thread; todas fixam a engine da sessão com `use_engine`.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from ..runtimes.docker import catalog, launch
from ..runtimes.docker import cli as docker_cli
from ..runtimes.docker.engine import Engine, EngineResolver, env_for, use_engine
from ..runtimes.docker.service import ContainerInfo, inspect_container
from .environment import runtime_for_docker, scrubbed_base_env

GLUE_CONTAINER_STOPPED = "glue_container_stopped"
GLUE_CONTAINER_MISSING = "glue_container_missing"
GLUE_CONTAINER_FOREIGN = "glue_container_foreign"
GLUE_ROOT_UNMOUNTED = "glue_root_unmounted"
DOCKER_UNAVAILABLE = "docker_unavailable"


class TerminalDockerError(Exception):
    """O terminal Glue não pode abrir agora; `code` é estável para a API e `status_code` o HTTP correspondente."""

    def __init__(self, code: str, status_code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.message = message


def _mounted(root: Path, mounts: tuple[str, ...]) -> bool:
    resolved = root.resolve()
    for mount in mounts:
        base = Path(mount).resolve()
        if resolved == base or resolved.is_relative_to(base):
            return True
    return False


def glue_preflight(runtime: catalog.DockerRuntime, engine: Engine | None, root: Path) -> ContainerInfo:
    """Confirma que o container do runtime existe, é do Notisbook, está rodando e monta `root`. Bloqueante.

    Nunca liga o container: parado → `glue_container_stopped` (409). Outras recusas: `docker_unavailable` (503),
    `glue_container_missing`, `glue_container_foreign` e `glue_root_unmounted` (409).
    """
    if engine is None or not docker_cli.is_available(env=env_for(engine)):
        raise TerminalDockerError(DOCKER_UNAVAILABLE, 503, "O Docker não está disponível. Inicie a engine e tente de novo")
    with use_engine(engine):
        try:
            info = inspect_container(runtime)
        except docker_cli.DockerError as exc:
            raise TerminalDockerError(DOCKER_UNAVAILABLE, 503, "Não foi possível consultar o container do runtime Glue") from exc
    if info is None:
        raise TerminalDockerError(GLUE_CONTAINER_MISSING, 409, f"O container {runtime.container} não existe. Instale o runtime Glue")
    if not info.owned_by(runtime):
        raise TerminalDockerError(GLUE_CONTAINER_FOREIGN, 409, f"O container {runtime.container} não pertence ao Notisbook")
    if not info.running:
        raise TerminalDockerError(
            GLUE_CONTAINER_STOPPED, 409, "O container do runtime Glue está parado. Abra um notebook Glue ou inicie o runtime para usar o terminal"
        )
    if not _mounted(root, info.mounts):
        raise TerminalDockerError(GLUE_ROOT_UNMOUNTED, 409, "A pasta do FILES não está montada no container do runtime Glue")
    return info


def _call(engine: Engine, action: Callable[[], object], failure: str) -> object:
    try:
        with use_engine(engine):
            return action()
    except (launch.LaunchError, docker_cli.DockerError, OSError) as exc:
        raise TerminalDockerError(DOCKER_UNAVAILABLE, 503, failure) from exc


def terminal_prepare(runtime: catalog.DockerRuntime, engine: Engine, tag: str) -> str:
    """Grava o rc do shell no container (`/run/notisbook/term-<tag>.rc`, prompt `(glue-<versão>)`) e devolve o caminho. Bloqueante."""
    label = runtime_for_docker(runtime).label
    path = _call(engine, lambda: launch.prepare_terminal(runtime, tag, label), "Não foi possível preparar o terminal no container")
    assert isinstance(path, str)
    return path


def terminal_kill(runtime: catalog.DockerRuntime, engine: Engine, tag: str) -> bool:
    """Mata a sessão do terminal `tag` no container e apaga seus arquivos em `/run/notisbook`; True se estava vivo. Bloqueante."""
    killed = _call(engine, lambda: launch.kill_terminal(runtime, tag), "Não foi possível encerrar o terminal no container")
    return killed is True


@dataclass
class DockerLaunch:
    """Comando local do terminal Glue (`docker exec -it`); `release()` solta a fixação da engine e é idempotente."""

    argv: list[str]
    env: dict[str, str]
    _unpin: Callable[[], None]
    _lock: threading.Lock
    _released: bool = False

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        self._unpin()


def build_docker_launch(
    runtime: catalog.DockerRuntime,
    engine: Engine,
    resolver: EngineResolver,
    root: Path,
    rc_path: str,
    base_env: Mapping[str, str] | None = None,
) -> DockerLaunch:
    """Argv e env do `docker exec -it -w <root> ... bash --rcfile <rc_path>`, com a engine da sessão fixada.

    O env leva `DOCKER_HOST` da engine (sem `DOCKER_CONTEXT`). A engine fica fixada em `resolver` até
    `release()`, que o chamador deve invocar uma vez ao encerrar a sessão (inclusive se o spawn falhar).
    """
    try:
        argv = launch.terminal_argv(runtime, str(root), rc_path)
    except launch.LaunchError as exc:
        raise TerminalDockerError(DOCKER_UNAVAILABLE, 503, "Não foi possível montar o comando do terminal no container") from exc
    env = env_for(engine, scrubbed_base_env(base_env))
    resolver.pin()
    return DockerLaunch(argv, env, resolver.unpin, threading.Lock())
