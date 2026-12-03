"""Primitivas de PTY sem fork no servidor: `PtyProcess` (spawn, I/O, resize, encerramento) e `RingBuffer`.

O filho nasce de `asyncio.create_subprocess_exec` rodando um helper mínimo do interpretador, que chama
`os.login_tty` (nova sessão, tty de controle e stdio no escravo) e faz `exec` do programa pedido. Todo o código
roda no event loop; nenhuma classe é thread-safe.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import errno
import fcntl
import os
import shutil
import signal
import struct
import subprocess
import sys
import termios
from collections.abc import Callable, Mapping, Sequence

DEFAULT_ROWS = 24
DEFAULT_COLS = 80
MAX_DIMENSION = 1000
READ_CHUNK = 65536
_EXIT_DRAIN_CHUNKS = 16
TERMINATE_GRACE_S = 2.0
_PS_TIMEOUT_S = 2.0

# `-I -S`: sem site, PYTHON* nem diretório do script. O stdin (fd 0) já é o escravo do PTY.
# argv[1] é o programa (caminho absoluto) e argv[1:] o argv dele; falha de exec vira 127.
_HELPER = (
    "import os, sys\n"
    "try:\n"
    "    os.login_tty(0)\n"
    "    os.execv(sys.argv[1], sys.argv[1:])\n"
    "except OSError:\n"
    "    os._exit(127)\n"
)


class PtyError(Exception):
    """Falha ao criar ou usar o PTY."""


class PtyClosedError(PtyError):
    """O PTY já foi encerrado ou o outro lado fechou."""


class RingBuffer:
    """Buffer circular de bytes com capacidade fixa: guarda sempre os últimos `capacity` bytes anexados."""

    def __init__(self, capacity: int) -> None:
        if capacity < 1:
            raise ValueError("capacity deve ser positiva")
        self._capacity = capacity
        self._chunks: collections.deque[bytes] = collections.deque()
        self._size = 0
        self._truncated = False

    @property
    def capacity(self) -> int:
        return self._capacity

    def __len__(self) -> int:
        return self._size

    def append(self, data: bytes) -> None:
        if not data:
            return
        if len(data) >= self._capacity:
            self._truncated = self._truncated or len(data) > self._capacity or self._size > 0
            self._chunks.clear()
            self._chunks.append(bytes(data[-self._capacity :]))
            self._size = self._capacity
            return
        self._chunks.append(bytes(data))
        self._size += len(data)
        excess = self._size - self._capacity
        if excess <= 0:
            return
        self._truncated = True
        while excess > 0:
            head = self._chunks[0]
            if len(head) <= excess:
                self._chunks.popleft()
                excess -= len(head)
                self._size -= len(head)
            else:
                self._chunks[0] = head[excess:]
                self._size -= excess
                excess = 0

    def snapshot(self) -> bytes:
        """Conteúdo atual. Após descarte, bytes de continuação UTF-8 órfãos no início são omitidos."""
        data = b"".join(self._chunks)
        if self._truncated:
            skip = 0
            while skip < 3 and skip < len(data) and data[skip] & 0xC0 == 0x80:
                skip += 1
            data = data[skip:]
        return data

    def clear(self) -> None:
        self._chunks.clear()
        self._size = 0
        self._truncated = False


def _validate_size(rows: int, cols: int) -> None:
    if not (1 <= rows <= MAX_DIMENSION and 1 <= cols <= MAX_DIMENSION):
        raise ValueError(f"dimensões do terminal fora de 1..{MAX_DIMENSION}")


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _process_table() -> dict[int, tuple[int, str]]:
    """`pid -> (ppid, início)` de todos os processos, via `ps`; vazio se a consulta falhar. Bloqueante."""
    try:
        out = subprocess.run(
            ["ps", "-Ao", "pid=,ppid=,lstart="], capture_output=True, text=True, timeout=_PS_TIMEOUT_S, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    table: dict[int, tuple[int, str]] = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2].strip())
    return table


def _descendants(root: int) -> dict[int, str]:
    """Descendentes de `root` (qualquer grupo) como `pid -> início`; o início identifica o processo contra PID reciclado."""
    table = _process_table()
    children: dict[int, list[int]] = {}
    for pid, (ppid, _start) in table.items():
        children.setdefault(ppid, []).append(pid)
    found: dict[int, str] = {}
    queue = collections.deque([root])
    while queue:
        for child in children.get(queue.popleft(), ()):
            if child not in found:
                found[child] = table[child][1]
                queue.append(child)
    return found


def _signal_group(pgid: int, sig: int) -> None:
    """Nunca atinge o grupo do próprio servidor nem pgid 0/1 (valores que o tty devolve quando o PTY já fechou)."""
    if pgid <= 1 or pgid == os.getpgrp():
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def _signal_pid(pid: int, sig: int) -> None:
    if pid <= 1 or pid == os.getpid():
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, sig)


class PtyProcess:
    """Processo ligado a um PTY. Criar com `PtyProcess.spawn`.

    O filho é líder de sessão e de grupo (`pid == pgid`). Leitura: `on_data(bytes)` por bloco lido e `on_eof()` uma
    vez quando o PTY fecha ou o filho termina (o que vier primeiro). Escrita: `write`. Sempre termine com `terminate()`, que também libera o descritor.
    """

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        master_fd: int,
        on_data: Callable[[bytes], None] | None,
        on_eof: Callable[[], None] | None,
    ) -> None:
        self._process = process
        self._fd = master_fd
        self._on_data = on_data
        self._on_eof = on_eof
        self._loop = asyncio.get_running_loop()
        self._closed = False
        self._terminating = False
        self._ended = False
        self._pending_write: asyncio.Future[None] | None = None
        # Um escritor por vez: com o viewer substituído (4409) o antigo ainda pode estar esperando espaço no PTY.
        self._write_lock = asyncio.Lock()
        self._loop.add_reader(master_fd, self._readable)
        self._exit_watch = self._loop.create_task(self._watch_exit())

    @classmethod
    async def spawn(
        cls,
        argv: Sequence[str],
        *,
        cwd: str | os.PathLike[str],
        env: Mapping[str, str],
        rows: int = DEFAULT_ROWS,
        cols: int = DEFAULT_COLS,
        on_data: Callable[[bytes], None] | None = None,
        on_eof: Callable[[], None] | None = None,
    ) -> PtyProcess:
        """Inicia `argv` num PTY novo com `env` exato (sem herdar o do servidor); levanta `PtyError`/`ValueError`."""
        if not argv:
            raise ValueError("argv vazio")
        _validate_size(rows, cols)
        program = argv[0] if os.path.isabs(argv[0]) else shutil.which(argv[0], path=env.get("PATH"))
        if program is None or not os.access(program, os.X_OK):
            raise PtyError("programa do terminal não encontrado")
        master, slave = os.openpty()
        try:
            _set_winsize(master, rows, cols)
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-S",
                "-c",
                _HELPER,
                program,
                *argv[1:],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=os.fspath(cwd),
                env=dict(env),
                close_fds=True,
            )
        except OSError as exc:
            os.close(master)
            raise PtyError(f"não foi possível iniciar o terminal ({type(exc).__name__})") from exc
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        os.set_blocking(master, False)
        return cls(process, master, on_data, on_eof)

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def returncode(self) -> int | None:
        return self._process.returncode

    @property
    def closed(self) -> bool:
        return self._closed

    async def wait(self) -> int:
        return await self._process.wait()

    def _readable(self) -> None:
        try:
            data = os.read(self._fd, READ_CHUNK)
        except BlockingIOError:
            return
        except OSError:  # EIO no Linux quando o último escravo fecha; EBADF após close
            data = b""
        if data:
            if self._on_data is not None:
                self._on_data(data)
            return
        self._fire_end()

    async def _watch_exit(self) -> None:
        """Um processo em background que segue segurando o tty impede o EOF; o fim do filho também encerra a sessão."""
        await self._process.wait()
        if self._closed:
            return
        # Entrega o que o filho escreveu antes de sair; limitado para um órfão que não para de escrever.
        for _ in range(_EXIT_DRAIN_CHUNKS):
            try:
                data = os.read(self._fd, READ_CHUNK)
            except OSError:
                break
            if not data:
                break
            if self._on_data is not None:
                self._on_data(data)
        self._fire_end()

    def _fire_end(self) -> None:
        """Sinaliza o fim uma única vez, seja por EOF ou pela saída do filho."""
        self._stop_reader()
        if self._ended:
            return
        self._ended = True
        if self._on_eof is not None:
            self._on_eof()

    def _stop_reader(self) -> None:
        if not self._closed:
            self._loop.remove_reader(self._fd)

    async def write(self, data: bytes) -> None:
        """Entrega `data` ao processo, esperando o PTY ter espaço; levanta `PtyClosedError` se já fechou."""
        view = memoryview(data)
        async with self._write_lock:
            while view:
                if self._closed:
                    raise PtyClosedError("terminal encerrado")
                try:
                    written = os.write(self._fd, view)
                except BlockingIOError:
                    await self._writable()
                    continue
                except OSError as exc:
                    raise PtyClosedError("terminal encerrado") from exc
                view = view[written:]

    async def _writable(self) -> None:
        future: asyncio.Future[None] = self._loop.create_future()
        self._pending_write = future

        def ready() -> None:
            if not future.done():
                future.set_result(None)

        self._loop.add_writer(self._fd, ready)
        try:
            await future
        finally:
            if self._pending_write is future:
                self._pending_write = None
                if not self._closed:
                    self._loop.remove_writer(self._fd)

    def resize(self, rows: int, cols: int) -> None:
        """Ajusta o tamanho (TIOCSWINSZ); o kernel avisa o grupo em primeiro plano com SIGWINCH."""
        _validate_size(rows, cols)
        if self._closed:
            raise PtyClosedError("terminal encerrado")
        try:
            _set_winsize(self._fd, rows, cols)
        except OSError as exc:
            raise PtyClosedError("terminal encerrado") from exc

    def _foreground_group(self) -> int | None:
        """Grupo em primeiro plano do tty, só se pertencer à sessão do filho; None caso contrário."""
        try:
            group = os.tcgetpgrp(self._fd)
            return group if group == self.pid or os.getsid(group) == self.pid else None
        except OSError:
            return None

    async def terminate(self, grace: float = TERMINATE_GRACE_S) -> int | None:
        """Encerra o processo e todos os descendentes e fecha o PTY; idempotente. Devolve o código de saída.

        Alcança o grupo do filho, o grupo em primeiro plano do tty (jobs de um shell interativo têm grupo próprio) e
        a árvore de descendentes lida antes do primeiro sinal. SIGHUP e SIGCONT primeiro; SIGKILL após `grace`,
        só nos descendentes que seguem com o mesmo início.
        Se o filho já saiu, só fecha o PTY (o grupo pode ter sido reaproveitado).
        """
        if self._terminating:
            # Mesmo teto da 1ª chamada: sem ele, uma 1ª que estourou o prazo deixaria esta presa (e o lock do chamador).
            try:
                return await asyncio.wait_for(self._process.wait(), timeout=grace + 5.0)
            except TimeoutError:
                return self._process.returncode
        self._terminating = True
        try:
            if self._process.returncode is None:
                await self._kill_tree(grace)
            return await asyncio.wait_for(self._process.wait(), timeout=grace + 5.0)
        except TimeoutError:
            return self._process.returncode
        finally:
            self.close()

    async def _kill_tree(self, grace: float) -> None:
        pid = self._process.pid
        groups = {pid}
        if (foreground := self._foreground_group()) is not None:
            groups.add(foreground)
        descendants = await asyncio.to_thread(_descendants, pid)
        for sig in (signal.SIGHUP, signal.SIGCONT):
            for group in groups:
                _signal_group(group, sig)
            for child in descendants:
                _signal_pid(child, sig)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._process.wait(), timeout=grace)
        for group in groups:
            # O PGID não é reaproveitado enquanto o grupo tem membros; com o grupo vazio, killpg dá ESRCH (ignorado).
            _signal_group(group, signal.SIGKILL)
        # Descendentes órfãos já não estão sob `pid`; o início do processo impede matar um PID reciclado.
        current = await asyncio.to_thread(_process_table)
        for child, started in descendants.items():
            if child in current and current[child][1] == started:
                _signal_pid(child, signal.SIGKILL)

    def close(self) -> None:
        """Remove os leitores e fecha o descritor mestre; idempotente."""
        if self._closed:
            return
        self._loop.remove_reader(self._fd)
        self._loop.remove_writer(self._fd)
        self._closed = True
        self._exit_watch.cancel()
        pending = self._pending_write
        if pending is not None and not pending.done():
            pending.set_exception(PtyClosedError("terminal encerrado"))
        try:
            os.close(self._fd)
        except OSError as exc:
            if exc.errno != errno.EBADF:
                raise
