"""CLI entry point: `notisbook [--port N] [--root DIR] [--no-browser]`, `notisbook update [--version X.Y.Z]`, `notisbook uninstall [--yes]`, `notisbook --install-default-runtimes`, `notisbook --runtimes-summary` and `notisbook --seed-samples [--if-missing]` (hidden: `--sync-integrations`), `notisbook integrations list` and `notisbook integrations kafka deploy|status|enable|disable|remove`."""

import argparse
import dataclasses
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn
from uvicorn.config import STARTUP_FAILURE

from . import __version__
from .api import lifecycle
from .app import create_app
from .catalog.store import ensure_catalog_db
from .config import (
    DEFAULT_PORT,
    HOST,
    Settings,
    default_home,
    ensure_home,
)
from .integrations import cli as integrations_cli
from .integrations import home as integrations_home
from .integrations.catalog import INTEGRATIONS
from .integrations.docker_ops import DockerOps, ForeignContainerError, IntegrationError
from .maintenance import (
    runtimes_bootstrap,
    runtimes_summary,
    samples_seed,
    uninstall,
    update,
)
from .notislake import binary
from .notislake.storage_engine import PROFILE
from .notislake.supervisor import NotislakeSupervisor, StartError
from .onboarding import run_onboarding, saved_or_default_root
from .runtimes.docker import catalog as docker_catalog
from .runtimes.docker import cli as docker_cli
from .runtimes.docker.engine import Engine, standalone_resolver, use_engine
from .runtimes.docker.service import inspect_container, mounted_from

# Prazo para a aba/WebSockets abertos soltarem o servidor: sem ele o 1º Ctrl+C espera sem limite e o 2º
# (saída forçada) pula o lifespan, onde os containers são parados.
GRACEFUL_SHUTDOWN_S = 5
# Prazo total do fallback que para os containers do app depois que o servidor sai.
FALLBACK_STOP_BUDGET_S = 20.0
FALLBACK_STOP_GRACE_S = 10
# Prazo do `--version` do binário na checagem do pacote.
CHECK_STORAGE_TIMEOUT_S = 30


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="notisbook")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--root", type=Path, default=None)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--check-storage",
        action="store_true",
        help="install the bundled storage into a temporary home, verify it and exit (starts no server)",
    )
    parser.add_argument(
        "--stop-running",
        action="store_true",
        help="stop the running Notisbook registered in the data folder, whatever its version, and exit (starts no server)",
    )
    parser.add_argument(
        "--install-default-runtimes",
        action="store_true",
        help="install the default Spark and DuckDB runtimes and exit (starts no server)",
    )
    parser.add_argument(
        "--runtimes-summary",
        action="store_true",
        help="list the managed Spark and DuckDB runtimes and exit (starts no server)",
    )
    parser.add_argument(
        "--seed-samples",
        action="store_true",
        help="copy the bundled sample notebooks missing from the active notebooks folder and exit (starts no server)",
    )
    parser.add_argument(
        "--sync-integrations",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--if-missing",
        action="store_true",
        help="with --seed-samples: do nothing if the notebooks folder already exists",
    )
    commands = parser.add_subparsers(dest="command")
    update_cmd = commands.add_parser("update", help="update Notisbook to the latest release (or --version)")
    update_cmd.add_argument("--version", dest="target_version", metavar="X.Y.Z", help="release to install (default: latest)")
    uninstall_cmd = commands.add_parser("uninstall", help="remove Notisbook and keep your data folder")
    uninstall_cmd.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    integrations_cli.register(commands)
    args = parser.parse_args(argv)
    actions = [
        flag
        for flag, active in (
            ("--check-storage", args.check_storage),
            ("--stop-running", args.stop_running),
            ("--install-default-runtimes", args.install_default_runtimes),
            ("--runtimes-summary", args.runtimes_summary),
            ("--seed-samples", args.seed_samples),
            ("--sync-integrations", args.sync_integrations),
        )
        if active
    ]
    if len(actions) > 1:
        parser.error(f"{' and '.join(actions[:2])} cannot be combined: each one is a separate action")
    if args.command and _server_flags_set(args):
        parser.error(f"server options cannot be combined with the '{args.command}' command")
    if args.install_default_runtimes and _serve_options_set(args):
        parser.error("--install-default-runtimes cannot be combined with server options")
    if args.runtimes_summary and _serve_options_set(args):
        parser.error("--runtimes-summary cannot be combined with server options")
    if args.seed_samples and _serve_options_set(args):
        parser.error("--seed-samples cannot be combined with server options")
    if args.sync_integrations and _serve_options_set(args):
        parser.error("--sync-integrations cannot be combined with server options")
    if args.if_missing and not args.seed_samples:
        parser.error("--if-missing requires --seed-samples")
    if args.port is None:
        args.port = DEFAULT_PORT
    return args


def _serve_options_set(args: argparse.Namespace) -> bool:
    """True se alguma opção que configura o servidor (--port, --root, --no-browser) foi passada."""
    return args.port is not None or args.root is not None or args.no_browser


def _server_flags_set(args: argparse.Namespace) -> bool:
    """True se alguma flag do modo servidor foi passada (argparse aceitaria `--port 1 update` em silêncio)."""
    return (
        _serve_options_set(args)
        or args.check_storage
        or args.stop_running
        or args.install_default_runtimes
        or args.runtimes_summary
        or args.seed_samples
        or args.sync_integrations
        or args.if_missing
    )


def _check_storage() -> int:
    """Instala o pacote de storage num home temporário, confere o sha e roda `--version`; 0 = válido.

    Nunca toca no home real nem sobe servidor. As mensagens saem em inglês (stderr em falha).
    """
    try:
        with tempfile.TemporaryDirectory(prefix="notisbook-check-") as tmp:
            installed = binary.install(Path(tmp))
            result = subprocess.run(
                [str(installed.binary), *PROFILE.version_args],
                capture_output=True,
                text=True,
                timeout=CHECK_STORAGE_TIMEOUT_S,
                check=False,
            )
    except binary.BinaryNotInstalledError as exc:
        print(f"Notisbook: storage check failed: {exc}.", file=sys.stderr)
        return 1
    except binary.BinaryIntegrityError:
        print("Notisbook: storage check failed: the package does not match the checksums in the manifest.", file=sys.stderr)
        return 1
    except binary.UnsupportedPlatformError:
        print("Notisbook: storage check failed: no storage build for this platform.", file=sys.stderr)
        return 1
    except binary.BinaryError as exc:
        print(f"Notisbook: storage check failed: could not install the package ({exc}).", file=sys.stderr)
        return 1
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Notisbook: storage check failed: could not run the storage binary ({exc}).", file=sys.stderr)
        return 1
    if result.returncode != 0:
        print(f"Notisbook: storage check failed: the storage binary exited with {result.returncode}.", file=sys.stderr)
        return 1
    first_line = (result.stdout.strip().splitlines() or ["(no output)"])[0]
    print(f"Notisbook: storage OK (version {installed.version}: {first_line})")
    return 0


def _stop_running() -> int:
    """Encerra a instância registrada no home de dados; 0 = parou ou não havia nada rodando, 1 = falhou."""
    try:
        lifecycle.stop_running_instance(default_home())
    except lifecycle.PreviousInstanceError as exc:
        print(f"Notisbook: {exc}", file=sys.stderr)
        return 1
    return 0


def _resolve_root(cli_root: Path | None, home: Path) -> tuple[Path, str, bool]:
    """Raiz inicial e sua origem: `--root` (trava a UI) > preferência salva > `default_root(home)`.

    A preferência salva nunca é criada aqui: se for inválida (mesma validação da API), cai no default com aviso.
    """
    if cli_root is not None:
        return cli_root.expanduser().resolve(), "cli", True
    root, source = saved_or_default_root(home)
    return root, source, False


def _stop_owned_containers() -> None:
    """Fallback síncrono pós-servidor: para (sem remover) containers do catálogo com label de dono e ainda rodando.

    Os containers das integrações deste home são a exceção: esses são apagados (stop + rm), em paralelo com a
    parada dos runtimes.

    Percorre toda engine alcançável (Docker Desktop e Colima) e pula as paradas com aviso (as não instaladas, sem
    aviso). Só toca o container desta pasta de dados (label `notisbook.home`). Idempotente: o
    lifespan normalmente já parou tudo. SIGINT é ignorado aqui (prazo total limitado) para um Ctrl+C a mais
    não abortar o `docker stop`.
    """
    deadline = time.monotonic() + FALLBACK_STOP_BUDGET_S
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        if docker_cli.docker_binary() is None:
            print("Notisbook: Docker indisponível; containers dos runtimes não foram verificados.", file=sys.stderr)
            return
        try:
            survey = standalone_resolver().survey(deadline)
        except (docker_cli.DockerError, OSError) as exc:
            print(f"Notisbook: containers dos runtimes não foram parados ({exc}).", file=sys.stderr)
            return
        for label, _ in survey.stopped:
            print(f"Notisbook: {label} não está em execução; containers dos runtimes nele não foram verificados.", file=sys.stderr)
        for label, _ in survey.unconfirmed:
            print(
                f"Notisbook: {label} respondeu, mas não foi confirmada como engine Docker; containers dos runtimes nele não foram verificados.",
                file=sys.stderr,
            )
        for engine in survey.reachable:
            # Em paralelo com a parada dos runtimes, para as duas paradas limpas caberem no mesmo prazo.
            integrations_thread = _start_integrations_removal(engine, default_home())
            with use_engine(engine):
                in_time = _stop_owned_in_engine(engine.label, deadline, default_home())
            integrations_thread.join(timeout=max(1.0, deadline - time.monotonic()))
            if integrations_thread.is_alive():
                print(f"Notisbook: prazo esgotado; verifique as integrações Docker ({engine.label}).", file=sys.stderr)
                return
            if not in_time:
                return
    finally:
        signal.signal(signal.SIGINT, previous)


def _start_integrations_removal(engine: Engine, home: Path) -> threading.Thread:
    """Thread (daemon) que apaga os containers das integrações deste home na engine; alheios e de outro home ficam."""
    thread = threading.Thread(target=_remove_integrations_in_engine, args=(engine, home), name="integrations-fallback", daemon=True)
    thread.start()
    return thread


def _remove_integrations_in_engine(engine: Engine, home: Path) -> None:
    for integration in INTEGRATIONS:
        try:
            if DockerOps(integration, home, engine).stop_and_remove():
                print(f"Notisbook: container {integration.container} ({engine.label}) removido.", file=sys.stderr, flush=True)
        except ForeignContainerError:
            continue
        except IntegrationError as exc:
            print(f"Notisbook: não foi possível remover o container {integration.container} ({engine.label}): {exc}.", file=sys.stderr)


def _stop_owned_in_engine(label: str, deadline: float, home: Path) -> bool:
    """Para os containers de dono e desta pasta de dados na engine do contexto; False se o prazo esgotou."""
    for runtime in docker_catalog.CATALOG:
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            print("Notisbook: prazo esgotado; verifique os containers dos runtimes Docker.", file=sys.stderr)
            return False
        try:
            info = inspect_container(runtime)
            if info is None or not info.running or not info.owned_by(runtime) or not mounted_from(info, home):
                continue
            print(f"Notisbook: parando container {runtime.container} ({label})…", file=sys.stderr, flush=True)
            result = docker_cli.run(
                ["stop", "-t", str(FALLBACK_STOP_GRACE_S), runtime.container],
                timeout=max(1.0, deadline - time.monotonic()),
            )
        except (docker_cli.DockerError, OSError) as exc:
            print(f"Notisbook: não foi possível verificar/parar o container {runtime.container} ({label}): {exc}.", file=sys.stderr)
            continue
        if result.returncode != 0:
            print(f"Notisbook: não foi possível parar o container {runtime.container} ({label}).", file=sys.stderr)
    return True


def _start_notislake(supervisor: NotislakeSupervisor, sock: socket.socket) -> None:
    """Sobe o storage ou sai: falha de subida (exit 1) e sinal/Ctrl+C na subida (128+sinal). A parada fica no `finally` do `main`."""
    print("Notisbook: iniciando o storage (notislake)…", file=sys.stderr, flush=True)
    try:
        supervisor.start()
    except StartError as exc:
        sock.close()
        if exc.code == "locked":
            print(
                f"Notisbook: another Notisbook is using the data folder {supervisor.home}. Close it and run notisbook again.",
                file=sys.stderr,
            )
        else:
            print(f"Notisbook: {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt as exc:
        sock.close()
        sys.exit(128 + exc.signum if isinstance(exc, TerminationSignal) else 130)


def _stop_notislake(supervisor: NotislakeSupervisor) -> None:
    """Para o storage; SIGINT é ignorado (como no fallback dos containers) para um Ctrl+C a mais não abortar a parada."""
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        supervisor.stop()
    finally:
        signal.signal(signal.SIGINT, previous)


class TerminationSignal(KeyboardInterrupt):
    """SIGTERM/SIGHUP recebido antes de o servidor existir; herda de KeyboardInterrupt para seguir o caminho do Ctrl+C."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class _ShutdownSignals:
    """SIGTERM/SIGHUP pelo caminho ordenado: antes do servidor interrompem a subida; com ele, pedem `should_exit`.

    Depois que o servidor sai (`close()`), os sinais são ignorados para não interromper a parada do storage.
    """

    SIGNALS = (signal.SIGTERM, signal.SIGHUP)

    def __init__(self) -> None:
        self.server: uvicorn.Server | None = None
        self._closed = False

    def install(self) -> None:
        for sig in self.SIGNALS:
            signal.signal(sig, self._handle)

    def request_exit(self) -> None:
        if self.server is not None:
            self.server.should_exit = True

    def close(self) -> None:
        self._closed = True

    def _handle(self, signum: int, _frame: object) -> None:
        if self._closed:
            return
        if self.server is None:
            raise TerminationSignal(signum)
        self.server.should_exit = True


def _bind_listener(port: int) -> socket.socket:
    """Abre o socket de escuta antes do uvicorn: porta ocupada falha aqui, sem lifespan, varredura ou parada de containers."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOST, port))
    except OSError as exc:
        sock.close()
        print(
            f"Notisbook: cannot open http://{HOST}:{port} ({exc.strerror or exc}). The port is in use, possibly by "
            "another Notisbook (for example an older version): close it and run notisbook again, or use --port <other>.",
            file=sys.stderr,
        )
        sys.exit(1)
    sock.set_inheritable(True)
    return sock


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    if args.command == "update":
        sys.exit(update.run(args.target_version))
    if args.command == "uninstall":
        sys.exit(uninstall.run(assume_yes=args.yes))
    if args.command == "integrations":
        sys.exit(integrations_cli.run(args))
    if args.check_storage:
        sys.exit(_check_storage())
    if args.stop_running:
        sys.exit(_stop_running())
    if args.install_default_runtimes:
        sys.exit(runtimes_bootstrap.run())
    if args.runtimes_summary:
        sys.exit(runtimes_summary.run())
    if args.seed_samples:
        sys.exit(samples_seed.run(if_missing=args.if_missing))
    if args.sync_integrations:
        sys.exit(integrations_home.run_sync())
    signals = _ShutdownSignals()
    signals.install()
    try:
        _serve(args, signals)
    except TerminationSignal as exc:
        sys.exit(128 + exc.signum)


def _serve(args: argparse.Namespace, signals: _ShutdownSignals) -> None:
    settings = Settings(port=args.port)
    try:
        ensure_home(settings)
    except OSError as exc:
        failed = exc.filename or settings.home
        print(f"Notisbook: cannot prepare data folder {failed}: {exc.strerror or exc}", file=sys.stderr)
        sys.exit(1)
    # Antes de qualquer kernel: o catálogo precisa existir (e estar migrado) quando o primeiro Spark subir.
    try:
        ensure_catalog_db(settings.home)
    except sqlite3.Error as exc:
        print(f"Notisbook: cannot prepare catalog database in {settings.home}: {exc}", file=sys.stderr)
        sys.exit(1)
    run_onboarding(settings.home, args.root)
    root, source, locked = _resolve_root(args.root, settings.home)
    settings = dataclasses.replace(settings, root=root, root_source=source, root_locked=locked)
    # Antes do bind e do supervisor: uma versão diferente ainda viva precisa soltar a porta e o storage.
    try:
        lifecycle.stop_previous_instance(settings.home, __version__)
    except lifecycle.PreviousInstanceError as exc:
        print(f"Notisbook: {exc}", file=sys.stderr)
        sys.exit(1)
    sock = _bind_listener(settings.port)
    supervisor = NotislakeSupervisor(settings.home)
    control = lifecycle.LifecycleControl()
    server: uvicorn.Server | None = None
    try:
        _start_notislake(supervisor, sock)
        try:
            lifecycle.write_record(
                settings.home,
                lifecycle.BackendRecord(pid=os.getpid(), port=settings.port, version=__version__, token=control.token),
            )
        except OSError as exc:
            print(f"Notisbook: cannot write {lifecycle.RUN_DIR}/{lifecycle.BACKEND_FILE} ({exc.strerror or exc}).", file=sys.stderr)
            sys.exit(1)
        url = f"http://{HOST}:{settings.port}/?token={settings.token}"
        print(f"Notisbook: {url}", flush=True)
        if not args.no_browser:
            threading.Timer(1.0, webbrowser.open, args=(url,)).start()
        # Access log desligado: o token da sessão viaja em `?token=` e iria inteiro para o stdout.
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(settings, supervisor, control),
                log_level="info",
                access_log=False,
                timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S,
            )
        )
        signals.server = server
        control.bind(signals.request_exit)
        try:
            server.run(sockets=[sock])
        except KeyboardInterrupt:
            # Como o `uvicorn.run`: o uvicorn re-emite o SIGINT capturado ao sair, e isso não é erro.
            pass
        finally:
            sock.close()
            # Só para containers se o servidor chegou a servir; senão o lifespan não rodou e o runtime não é nosso.
            if server.started:
                _stop_owned_containers()
    finally:
        # Depois dos containers e fora do lifespan: o duplo SIGINT do `uv run` pula o lifespan, o `finally` não.
        # Daqui em diante SIGTERM/SIGHUP não interrompem a parada do storage.
        signals.close()
        sock.close()
        _stop_notislake(supervisor)
        lifecycle.remove_record(settings.home, os.getpid())
    if server is None or not server.started:
        sys.exit(STARTUP_FAILURE)


if __name__ == "__main__":
    main()
