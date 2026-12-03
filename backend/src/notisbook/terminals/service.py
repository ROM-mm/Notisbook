"""`TerminalService`: sessões de terminal por notebook ou da raiz (PTY, ring buffer, viewer único, TTL sem viewer).

Tudo roda no event loop. O conteúdo do terminal (entrada e saída) nunca é registrado em log.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import os
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ..runtimes.docker.engine import Engine, EngineResolver
from .docker import (
    DockerLaunch,
    TerminalDockerError,
    build_docker_launch,
    glue_preflight,
    terminal_kill,
    terminal_prepare,
)
from .environment import (
    LocalShell,
    TerminalEnvError,
    TerminalRuntime,
    prepare_local_shell,
    prepare_plain_shell,
    sdp_supported,
)
from .pty import (
    DEFAULT_COLS,
    DEFAULT_ROWS,
    MAX_DIMENSION,
    PtyClosedError,
    PtyError,
    PtyProcess,
    RingBuffer,
)

if TYPE_CHECKING:
    from ..kernels.service import KernelService
    from .sdp_launcher import SdpRuns

log = logging.getLogger(__name__)

MAX_TERMINALS_PER_NOTEBOOK = 8
# A raiz é um dono como um notebook: o limite por dono vale para ela.
MAX_TERMINALS_ROOT = MAX_TERMINALS_PER_NOTEBOOK
MAX_TERMINALS_TOTAL = 32
RING_BUFFER_BYTES = 262144
DETACHED_TTL_S = 1800
MAX_INPUT_FRAME = 65536
MAX_NOTEBOOK_LENGTH = 4096
# Saída acumulada para um viewer lento; acima disso ele é desconectado e o reattach refaz o replay do ring.
MAX_PENDING_BYTES = 4 * RING_BUFFER_BYTES
REPLAY_FRAME = 65536
SHUTDOWN_BUDGET_S = 20.0

WS_REPLACED = 4409
WS_NORMAL = 1000
WS_TRY_AGAIN = 1013

LIMIT_CODE = "terminal_limit"
SHUTTING_DOWN_CODE = "terminal_shutting_down"
UNAVAILABLE_CODE = "terminal_unavailable"
PATH_BUSY_CODE = "path_busy"
PATH_BUSY_MESSAGE = "Path is in use by a running session"

TerminalScope = Literal["notebook", "root"]


class TerminalNotFound(Exception):
    """Terminal inexistente (ou já encerrado)."""


class TerminalLimit(Exception):
    """Limite de terminais por notebook ou total atingido."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class TerminalUnavailable(Exception):
    """Não foi possível abrir o terminal (ambiente, PTY) ou o serviço está encerrando; `code` é estável para a API."""

    def __init__(self, code: str, status_code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.message = message


class TerminalViewer:
    """Fila ordenada do que o viewer atual deve receber: bytes, controle JSON e um único close final."""

    def __init__(self) -> None:
        self._queue: collections.deque[tuple[str, Any]] = collections.deque()
        self._ready = asyncio.Event()
        self._pending = 0
        self._closed = False

    def push_bytes(self, data: bytes) -> None:
        if self._closed:
            return
        self._pending += len(data)
        if self._pending > MAX_PENDING_BYTES:
            self._queue.clear()
            self._pending = 0
            self.push_close(WS_TRY_AGAIN)
            return
        self._put(("bin", data))

    def push_json(self, message: dict[str, Any]) -> None:
        if not self._closed:
            self._put(("json", message))

    def push_close(self, code: int) -> None:
        if not self._closed:
            self._closed = True
            self._put(("close", code))

    def _put(self, item: tuple[str, Any]) -> None:
        self._queue.append(item)
        self._ready.set()

    async def next(self) -> tuple[str, Any]:
        while not self._queue:
            self._ready.clear()
            await self._ready.wait()
        kind, payload = self._queue.popleft()
        if kind == "bin":
            self._pending -= len(payload)
        return kind, payload


@dataclass(eq=False)
class TerminalSession:
    """Sessão de terminal; na raiz (`scope="root"`) não há notebook nem runtime."""

    id: str
    notebook: str | None
    kernel_name: str | None
    cwd: Path
    runtime: TerminalRuntime | None
    scope: TerminalScope = "notebook"
    ring: RingBuffer = field(default_factory=lambda: RingBuffer(RING_BUFFER_BYTES))
    pty: PtyProcess | None = None
    viewer: TerminalViewer | None = None
    local: LocalShell | None = None
    docker: DockerLaunch | None = None
    engine: Engine | None = None
    rows: int = DEFAULT_ROWS
    cols: int = DEFAULT_COLS
    ready: bool = False
    closing: bool = False
    generation: int = 0
    ttl: asyncio.TimerHandle | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def info(self) -> dict[str, str | None]:
        info: dict[str, str | None] = {
            "id": self.id,
            "scope": self.scope,
            "notebook": self.notebook,
            "kernel_name": self.runtime.kernel_name if self.runtime is not None else None,
            "runtime": self.runtime.label if self.runtime is not None else None,
            "cwd": str(self.cwd),
        }
        if self.local is not None:
            info["shell"] = os.path.basename(self.local.shell)
        return info


class TerminalService:
    def __init__(
        self,
        kernels: KernelService,
        engines: EngineResolver,
        *,
        detached_ttl: float = DETACHED_TTL_S,
        session_parent: Path | None = None,
        base_env: dict[str, str] | None = None,
    ) -> None:
        self._kernels = kernels
        self._engines = engines
        self._detached_ttl = detached_ttl
        self._session_parent = session_parent
        self._base_env = base_env
        self._sessions: dict[str, TerminalSession] = {}
        # Criações e restarts em andamento (id -> (notebook, kernel_name, conta_nos_limites)): todos contam para
        # `has_any` e `has_session`; só as criações contam nos limites (o restart não abre sessão nova).
        self._reserved: dict[str, tuple[str, str, bool]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._shutting_down = False
        self._sdp: SdpRuns | None = None

    def bind_sdp(self, sdp: SdpRuns) -> None:
        """Liga o `spark-pipelines` do terminal: terminais Spark >= 4.1 ganham o shim e um token próprio."""
        self._sdp = sdp

    def has_any(self) -> bool:
        """True quando há terminal aberto ou abrindo (conta como sessão para as travas do app)."""
        return bool(self._sessions or self._reserved)

    def has_session(self, kernel_name: str) -> bool:
        """True quando um terminal usa o runtime `kernel_name` (já resolvido)."""
        return any(
            s.runtime is not None and s.runtime.kernel_name == kernel_name for s in self._sessions.values()
        ) or any(name == kernel_name for _, name, _ in self._reserved.values())

    def list_terminals(
        self, notebook: str | None = None, scope: TerminalScope | None = None
    ) -> list[dict[str, str | None]]:
        """Terminais prontos; `scope="root"` lista só o da raiz, `notebook` filtra por notebook."""
        return [
            s.info()
            for s in self._sessions.values()
            if s.ready
            and not s.closing
            and (scope is None or s.scope == scope)
            and (notebook is None or s.notebook == notebook)
        ]

    def reserved_where(self, matches: Callable[[str], bool]) -> bool:
        """True quando há criação ou restart em andamento para um notebook que satisfaz `matches`."""
        return any(matches(nb) for nb, _, _ in self._reserved.values())

    def rekey_notebooks(self, renamed: Callable[[str], str | None]) -> int:
        """Troca o `notebook` das sessões para o que `renamed` devolver (None mantém); devolve quantas mudaram.

        Sem await: roda sob a barreira de rename, em que nenhuma sessão nasce nem reinicia para esses caminhos.
        """
        changed = 0
        for session in self._sessions.values():
            new = renamed(session.notebook) if session.notebook is not None else None
            if new is not None and new != session.notebook:
                session.notebook = new
                changed += 1
        return changed

    def _live(self, terminal_id: str) -> TerminalSession:
        session = self._sessions.get(terminal_id)
        if session is None or not session.ready or session.closing:
            raise TerminalNotFound(terminal_id)
        return session

    async def create_root(
        self, cwd: Path, rows: int = DEFAULT_ROWS, cols: int = DEFAULT_COLS
    ) -> dict[str, str | None]:
        """Abre o shell da raiz em `cwd`: sem runtime, sem notebook. Levanta `TerminalLimit` ou `TerminalUnavailable`."""
        if self._shutting_down:
            raise TerminalUnavailable(SHUTTING_DOWN_CODE, 503, "O backend está encerrando")
        # Sem await entre o limite e o registro: não há runtime a resolver, então nem reserva é preciso.
        self._check_limits(None)
        session = TerminalSession(uuid.uuid4().hex, None, None, cwd, None, scope="root", rows=rows, cols=cols)
        self._sessions[session.id] = session
        return await self._start(session)

    async def create(
        self, notebook: str, kernel_name: str, cwd: Path, rows: int = DEFAULT_ROWS, cols: int = DEFAULT_COLS
    ) -> dict[str, str | None]:
        """Abre um terminal em `cwd` (raiz do FILES). Levanta `TerminalLimit`, `TerminalUnavailable`,
        `TerminalDockerError`, `DockerRuntimeError` e os erros de `KernelService.terminal_runtime`."""
        if self._shutting_down:
            raise TerminalUnavailable(SHUTTING_DOWN_CODE, 503, "O backend está encerrando")
        # Recusa durante um rename sob o caminho, sem await antes do registro da reserva.
        self._refuse_if_renaming(notebook)
        # Recusa Docker, limites e reserva sem await entre si (e o chamador faz as recusas de packages antes, também
        # sem await): `has_session` enxerga o runtime desde já, como `_starting` no `KernelService.create`.
        kernel_name = self._kernels.refuse_terminal_if_mutating(kernel_name)
        self._check_limits(notebook)
        reservation = uuid.uuid4().hex
        self._reserved[reservation] = (notebook, kernel_name, True)
        try:
            runtime = await self._kernels.terminal_runtime(kernel_name)
            session = TerminalSession(uuid.uuid4().hex, notebook, kernel_name, cwd, runtime, rows=rows, cols=cols)
            self._sessions[session.id] = session
        finally:
            # Sem await entre registrar a sessão e soltar a reserva; qualquer falha também a solta.
            self._reserved.pop(reservation, None)
        return await self._start(session)

    async def _start(self, session: TerminalSession) -> dict[str, str | None]:
        async with session.lock:
            try:
                await self._launch(session)
            except BaseException:
                session.closing = True
                await self._release(session)
                self._sessions.pop(session.id, None)
                raise
            session.ready = True
            self._arm_ttl(session)
        return session.info()

    def _refuse_if_renaming(self, notebook: str) -> None:
        if self._kernels.rename_in_progress(notebook):
            raise TerminalUnavailable(PATH_BUSY_CODE, 409, PATH_BUSY_MESSAGE)

    def _check_limits(self, notebook: str | None) -> None:
        """`notebook=None` é a raiz, que conta como um dono (`notebook` nunca é None numa sessão de notebook)."""
        opening = [nb for nb, _, counts in self._reserved.values() if counts]
        if len(self._sessions) + len(opening) >= MAX_TERMINALS_TOTAL:
            raise TerminalLimit(f"Limite de {MAX_TERMINALS_TOTAL} terminais abertos atingido")
        owned = sum(1 for s in self._sessions.values() if s.notebook == notebook)
        owned += sum(1 for nb in opening if nb == notebook)
        if notebook is None:
            if owned >= MAX_TERMINALS_ROOT:
                raise TerminalLimit(f"Limite de {MAX_TERMINALS_ROOT} terminais na raiz atingido")
        elif owned >= MAX_TERMINALS_PER_NOTEBOOK:
            raise TerminalLimit(f"Limite de {MAX_TERMINALS_PER_NOTEBOOK} terminais por notebook atingido")

    async def restart(self, notebook: str, kernel_name: str) -> tuple[list[dict[str, str | None]], list[dict[str, str]]]:
        """Reinicia os terminais de `notebook` no runtime `kernel_name`, mantendo os ids.

        Erros de runtime/Docker são levantados antes de tocar em qualquer sessão. Devolve `(reiniciados, falhas)`;
        uma sessão cujo relançamento falha é encerrada (o viewer recebe `exit`).
        """
        if self._shutting_down:
            raise TerminalUnavailable(SHUTTING_DOWN_CODE, 503, "O backend está encerrando")
        targets = [
            s for s in self._sessions.values() if s.scope == "notebook" and s.notebook == notebook and s.ready and not s.closing
        ]
        if not targets:
            return [], []
        self._refuse_if_renaming(notebook)
        # Como no `create`: recusa Docker e reserva sem await antes, para `has_session(<runtime novo>)` valer durante
        # toda a janela de awaits abaixo (o `session.runtime` só muda no `_relaunch`). Não conta nos limites.
        kernel_name = self._kernels.refuse_terminal_if_mutating(kernel_name)
        reservation = uuid.uuid4().hex
        self._reserved[reservation] = (notebook, kernel_name, False)
        try:
            return await self._restart_targets(targets, kernel_name)
        finally:
            self._reserved.pop(reservation, None)

    async def _restart_targets(
        self, targets: list[TerminalSession], kernel_name: str
    ) -> tuple[list[dict[str, str | None]], list[dict[str, str]]]:
        runtime = await self._kernels.terminal_runtime(kernel_name)
        if runtime.kind == "glue":
            await self._preflight_glue(runtime, targets[0].cwd)
        restarted: list[dict[str, str | None]] = []
        failed: list[dict[str, str]] = []
        for session in targets:
            async with session.lock:
                if session.closing:
                    continue
                try:
                    await self._relaunch(session, runtime)
                except (TerminalDockerError, TerminalUnavailable) as exc:
                    code = exc.code
                    failed.append({"id": session.id, "code": code})
                except Exception as exc:  # noqa: BLE001 - cada sessão falha isolada e é encerrada abaixo
                    log.warning("terminal restart failed (%s)", type(exc).__name__)
                    failed.append({"id": session.id, "code": UNAVAILABLE_CODE})
                else:
                    restarted.append(session.info())
                    continue
                session.closing = True
                self._cancel_ttl(session)
                await self._release(session)
                self._finish_viewer(session, None)
                self._sessions.pop(session.id, None)
        return restarted, failed

    async def _relaunch(self, session: TerminalSession, runtime: TerminalRuntime) -> None:
        session.generation += 1
        await self._release(session)
        session.runtime = runtime
        session.kernel_name = runtime.kernel_name
        session.ring.clear()
        await self._launch(session)
        if session.viewer is not None:
            session.viewer.push_json({"type": "restarted", "runtime": runtime.label})

    async def _launch(self, session: TerminalSession) -> None:
        generation = session.generation
        on_data = self._data_handler(session, generation)
        on_eof = self._eof_handler(session, generation)
        runtime = session.runtime
        if runtime is not None and runtime.kind == "glue":
            await self._launch_glue(session, on_data, on_eof)
            return
        try:
            if runtime is None:
                shell = await asyncio.to_thread(prepare_plain_shell, session.cwd, base_env=self._base_env)
            else:
                options: dict[str, Any] = {}
                if self._sdp is not None and sdp_supported(runtime):
                    options["extras"] = self._sdp.shell_extras(session.id, runtime)
                shell = await asyncio.to_thread(
                    prepare_local_shell,
                    runtime,
                    session.cwd,
                    base_env=self._base_env,
                    session_parent=self._session_parent,
                    **options,
                )
        except TerminalEnvError as exc:
            raise TerminalUnavailable(UNAVAILABLE_CODE, 500, "Não foi possível preparar o ambiente do terminal") from exc
        session.local = shell
        session.pty = await self._spawn(
            shell.argv, shell.cwd, shell.env, session, on_data, on_eof
        )

    async def _launch_glue(
        self, session: TerminalSession, on_data: Callable[[bytes], None], on_eof: Callable[[], None]
    ) -> None:
        runtime = session.runtime
        assert runtime is not None and runtime.docker is not None
        engine = await self._preflight_glue(runtime, session.cwd)
        session.engine = engine
        try:
            rc_path = await asyncio.to_thread(terminal_prepare, runtime.docker, engine, session.id)
            launch = build_docker_launch(runtime.docker, engine, self._engines, session.cwd, rc_path, self._base_env)
        except BaseException:
            await self._kill_in_container(session)
            raise
        session.docker = launch
        session.pty = await self._spawn(launch.argv, session.cwd, launch.env, session, on_data, on_eof)

    async def _preflight_glue(self, runtime: TerminalRuntime, cwd: Path) -> Engine:
        assert runtime.docker is not None
        await self._kernels.wait_docker_sweep()
        engine = await asyncio.to_thread(self._engines.resolve)
        await asyncio.to_thread(glue_preflight, runtime.docker, engine, cwd)
        assert engine is not None
        return engine

    @staticmethod
    async def _spawn(
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
        session: TerminalSession,
        on_data: Callable[[bytes], None],
        on_eof: Callable[[], None],
    ) -> PtyProcess:
        try:
            return await PtyProcess.spawn(
                argv, cwd=cwd, env=env, rows=session.rows, cols=session.cols, on_data=on_data, on_eof=on_eof
            )
        except (PtyError, ValueError) as exc:
            raise TerminalUnavailable(UNAVAILABLE_CODE, 500, "Não foi possível iniciar o terminal") from exc

    async def _kill_in_container(self, session: TerminalSession) -> None:
        runtime, engine = session.runtime.docker if session.runtime is not None else None, session.engine
        if runtime is None or engine is None:
            return
        try:
            await asyncio.to_thread(terminal_kill, runtime, engine, session.id)
        except TerminalDockerError as exc:
            log.warning("terminal kill in container failed (%s)", exc.code)

    async def _release(self, session: TerminalSession) -> None:
        """Encerra o processo e libera o que a sessão segura (diretório do shell, container, fixação da engine)."""
        pty, session.pty = session.pty, None
        local, session.local = session.local, None
        docker, session.docker = session.docker, None
        try:
            if pty is not None:
                await pty.terminate()
            if docker is not None:
                await self._kill_in_container(session)
        finally:
            if self._sdp is not None and self._sdp.owns(session.id):
                await asyncio.to_thread(self._sdp.release, session.id)
            if docker is not None:
                docker.release()
            if local is not None:
                await asyncio.to_thread(local.cleanup)

    def _data_handler(self, session: TerminalSession, generation: int) -> Callable[[bytes], None]:
        def on_data(chunk: bytes) -> None:
            if session.generation != generation:
                return
            session.ring.append(chunk)
            if session.viewer is not None:
                session.viewer.push_bytes(chunk)

        return on_data

    def _eof_handler(self, session: TerminalSession, generation: int) -> Callable[[], None]:
        def on_eof() -> None:
            if session.generation == generation and not session.closing:
                self._spawn_task(self._on_exit(session))

        return on_eof

    async def _on_exit(self, session: TerminalSession) -> None:
        """O shell terminou por conta própria: avisa o viewer com o código de saída e remove a sessão."""
        async with session.lock:
            if session.closing or session.pty is None:
                return
            session.closing = True
            self._cancel_ttl(session)
            pty = session.pty
            await self._release(session)
            self._finish_viewer(session, pty.returncode)
            self._sessions.pop(session.id, None)

    @staticmethod
    def _finish_viewer(session: TerminalSession, code: int | None) -> None:
        viewer, session.viewer = session.viewer, None
        if viewer is not None:
            viewer.push_json({"type": "exit", "code": code})
            viewer.push_close(WS_NORMAL)

    def attach(self, terminal_id: str) -> TerminalViewer:
        """Torna o chamador o viewer único: o anterior recebe close 4409; entrega `attached` e o replay do ring."""
        session = self._live(terminal_id)
        if session.viewer is not None:
            session.viewer.push_close(WS_REPLACED)
        self._cancel_ttl(session)
        viewer = TerminalViewer()
        session.viewer = viewer
        viewer.push_json({"type": "attached", **session.info()})
        snapshot = session.ring.snapshot()
        for start in range(0, len(snapshot), REPLAY_FRAME):
            viewer.push_bytes(snapshot[start : start + REPLAY_FRAME])
        return viewer

    def detach(self, terminal_id: str, viewer: TerminalViewer) -> None:
        session = self._sessions.get(terminal_id)
        if session is not None and session.viewer is viewer:
            session.viewer = None
            if not session.closing:
                self._arm_ttl(session)

    async def write(self, terminal_id: str, data: bytes) -> None:
        """Entrega a entrada ao PTY; `TerminalNotFound` se a sessão sumiu, `PtyClosedError` se o PTY fechou.

        Durante o relançamento (sem PTY e sem `closing`) a entrada é descartada e o canal segue aberto; uma escrita
        bloqueada que o relançamento interrompe também é descartada, pois a sessão segue viva.
        """
        session = self._live(terminal_id)
        pty = session.pty
        if pty is None:
            if session.closing:
                raise PtyClosedError("terminal encerrado")
            return
        try:
            await pty.write(data)
        except PtyClosedError:
            if session.closing or self._sessions.get(terminal_id) is not session:
                raise

    def resize(self, terminal_id: str, rows: int, cols: int) -> None:
        """Levanta `ValueError` fora de 1..1000, `TerminalNotFound` ou `PtyClosedError`.

        Durante o relançamento (sem PTY e sem `closing`) só guarda o tamanho, que o novo PTY usa ao nascer.
        """
        session = self._live(terminal_id)
        if session.pty is None:
            if session.closing:
                raise PtyClosedError("terminal encerrado")
            if not (1 <= rows <= MAX_DIMENSION and 1 <= cols <= MAX_DIMENSION):
                raise ValueError(f"dimensões do terminal fora de 1..{MAX_DIMENSION}")
            session.rows, session.cols = rows, cols
            return
        session.pty.resize(rows, cols)
        session.rows, session.cols = rows, cols

    def _arm_ttl(self, session: TerminalSession) -> None:
        self._cancel_ttl(session)
        session.ttl = asyncio.get_running_loop().call_later(self._detached_ttl, self._expired, session)

    @staticmethod
    def _cancel_ttl(session: TerminalSession) -> None:
        if session.ttl is not None:
            session.ttl.cancel()
            session.ttl = None

    def _expired(self, session: TerminalSession) -> None:
        session.ttl = None
        if session.viewer is None and not session.closing:
            log.info("terminal %s expired without viewer", session.id)
            self._spawn_task(self._remove(session))

    def _spawn_task(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _remove(self, session: TerminalSession, *, only_detached: bool = False) -> bool:
        """Encerra a sessão; `False` se não havia o que fazer (já em encerramento ou, com `only_detached`, com viewer)."""
        async with session.lock:
            if session.closing or (only_detached and session.viewer is not None):
                return False
            session.closing = True
            self._cancel_ttl(session)
            session.generation += 1
            try:
                await self._release(session)
            finally:
                self._finish_viewer(session, None)
                self._sessions.pop(session.id, None)
            return True

    async def delete(self, terminal_id: str) -> None:
        session = self._sessions.get(terminal_id)
        if session is None or session.closing:
            raise TerminalNotFound(terminal_id)
        await self._remove(session)

    async def delete_notebook(self, notebook: str) -> int:
        """Encerra todos os terminais de `notebook` (inclusive os ainda abrindo); devolve quantos."""
        targets = [s for s in self._sessions.values() if s.scope == "notebook" and s.notebook == notebook and not s.closing]
        await asyncio.gather(*(self._remove(s) for s in targets), return_exceptions=True)
        return len(targets)

    async def delete_root(self) -> int:
        """Encerra os terminais da raiz (inclusive os ainda abrindo); devolve quantos."""
        targets = [s for s in self._sessions.values() if s.scope == "root" and not s.closing]
        await asyncio.gather(*(self._remove(s) for s in targets), return_exceptions=True)
        return len(targets)

    async def close_detached(self, kernel_names: Collection[str] | None = None) -> int:
        """Encerra os terminais sem viewer (de `kernel_names`, ou todos) e devolve quantos foram encerrados.

        Com `kernel_names` o shell da raiz fica de fora: ele não usa runtime algum. Não toca em sessão ainda abrindo nem nas de um notebook em restart; as já em encerramento são aguardadas,
        para `has_session`/`has_any` não as enxergarem ao retornar. Terminal com viewer permanece.
        """
        restarting = {nb for nb, _, counts in self._reserved.values() if not counts}
        targets = [
            s
            for s in self._sessions.values()
            if s.viewer is None
            and s.ready
            and s.notebook not in restarting
            and (kernel_names is None or (s.runtime is not None and s.runtime.kernel_name in kernel_names))
        ]
        results = await asyncio.gather(*(self._remove(s, only_detached=True) for s in targets), return_exceptions=True)
        for session in targets:
            async with session.lock:
                pass
        # Falha no release ainda remove a sessão (o `finally` do `_remove`); só o `False` não encerrou nada.
        return sum(1 for result in results if result is not False)

    async def shutdown_all(self) -> None:
        """Encerra todos os terminais (processo, árvore e sessão no container); nada novo abre depois."""
        self._shutting_down = True
        targets = [s for s in self._sessions.values() if not s.closing]
        if not targets:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*(self._remove(s) for s in targets), return_exceptions=True), SHUTDOWN_BUDGET_S
            )
        except TimeoutError:
            log.warning("terminal shutdown budget exhausted")
        for task in list(self._tasks):
            task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*self._tasks, return_exceptions=True)


def valid_notebook(value: str) -> bool:
    return bool(value) and len(value) <= MAX_NOTEBOOK_LENGTH and "\x00" not in value
