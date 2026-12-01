"""CLI das integrações: `notisbook integrations list` e `notisbook integrations <key> deploy|status|enable|disable|remove`.

`list` e `status` funcionam com o app fechado e não alteram nada. Os demais exigem o app aberto (que informa a
engine Docker), checam a plataforma antes de qualquer Docker e seguram o lock da integração sem esperar.
Exit: 0 ok, 1 falha ou recusa, 130 interrompido.
"""

import argparse
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..api import lifecycle
from ..config import default_home
from ..runtimes.docker.engine import Engine
from ..runtimes.docker.service import glue_supported
from . import home as integrations_home
from .catalog import INTEGRATIONS, Integration, get
from .docker_ops import DockerOps, IntegrationError
from .home import ConfigError, MountRejected
from .lock import LockBusyError, integration_lock

_ACTIONS = ("deploy", "status", "enable", "disable", "remove")
_UNSUPPORTED = "As integrações só são suportadas no macOS Apple silicon nesta versão."
_ENGINE_UNSUPPORTED = "Engine Docker não suportada: use o Docker Desktop ou o Colima."
_APP_CLOSED = "O Notisbook não está aberto; abra o Notisbook primeiro e rode o comando de novo."


class CliError(Exception):
    """Recusa ou falha esperada; a mensagem vai ao usuário (stderr) e o exit é 1."""


def register(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """Registra `integrations` no parser de comandos do `notisbook`."""
    root = commands.add_parser("integrations", help="manage local Docker integrations (Kafka)")
    targets = root.add_subparsers(dest="integrations_target", metavar="{list,kafka}", required=True)
    targets.add_parser("list", help="list the integrations").set_defaults(integration_key=None, action="list")
    for integration in INTEGRATIONS:
        node = targets.add_parser(integration.key, help=f"manage {integration.label}")
        actions = node.add_subparsers(dest="integration_action", metavar="{" + ",".join(_ACTIONS) + "}", required=True)
        helps = {
            "deploy": "build the image and start the container (needs Notisbook open)",
            "status": "show the state (works with Notisbook closed)",
            "enable": "start now and start at every Notisbook launch",
            "disable": "remove the container now and stop starting it",
            "remove": "remove container and image; keeps the files and data",
        }
        for action in _ACTIONS:
            parser = actions.add_parser(action, help=helps[action])
            parser.set_defaults(integration_key=integration.key, action=action)
            if action == "remove":
                parser.add_argument("--delete-data", action="store_true", help="also empty the data folder (asks for confirmation)")
                parser.add_argument("--yes", action="store_true", help="skip the --delete-data confirmation")


def run(args: argparse.Namespace) -> int:
    """Executa o comando já parseado; devolve o exit code."""
    home = default_home()
    try:
        if args.action == "list":
            return _list(home)
        integration = _integration(args.integration_key)
        if args.action == "status":
            return _status(integration, home)
        _require_platform()
        handler = {"deploy": _deploy, "enable": _enable, "disable": _disable, "remove": _remove}[args.action]
        return handler(integration, home, args)
    except (CliError, IntegrationError, ConfigError, MountRejected, LockBusyError) as exc:
        print(f"Notisbook: {exc}", file=sys.stderr)
        return 1
    except lifecycle.PreviousInstanceError as exc:
        print(f"Notisbook: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Notisbook: falha de E/S ({exc.strerror or exc}).", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Notisbook: interrompido.", file=sys.stderr)
        return 130


def _integration(key: str) -> Integration:
    integration = get(key)
    if integration is None:
        raise CliError(f"integração desconhecida: {key}")
    return integration


def integrations_supported() -> bool:
    """Mesma regra do runtime Glue: só macOS Apple silicon."""
    return glue_supported()


def _require_platform() -> None:
    if not integrations_supported():
        raise CliError(_UNSUPPORTED)


def _fetch_engine(home: Path) -> Engine:
    """Engine do app aberto; também é a prova de "app aberto"."""
    try:
        engine = lifecycle.fetch_docker_engine(home)
    except lifecycle.AppNotOpenError:
        raise CliError(_APP_CLOSED) from None
    except lifecycle.EngineQueryError as exc:
        raise CliError(str(exc)) from None
    if engine.id == "other":
        raise CliError(_ENGINE_UNSUPPORTED)
    return engine


@contextmanager
def _locked_ops(integration: Integration, home: Path) -> Iterator[DockerOps]:
    """App aberto → lock sem espera → engine consultada de novo sob o lock → `DockerOps` pronto."""
    _fetch_engine(home)
    with integration_lock(integration, home):
        ops = DockerOps(integration, home, _fetch_engine(home))
        ops.require_available()
        yield ops


def _list(home: Path) -> int:
    for integration in INTEGRATIONS:
        state = "habilitada" if integrations_home.read_enabled(integration, home) else "desabilitada"
        print(f"{integration.key}\t{integration.label}\t{state}")
    return 0


def _status(integration: Integration, home: Path) -> int:
    config = integrations_home.load_config(integration, home)
    target = integrations_home.paths(integration, home)
    enabled = integrations_home.read_enabled(integration, home)
    print(f"{integration.label} ({integration.key})")
    print(f"  habilitada: {'sim' if enabled else 'não'}")
    print(f"  porta: {config.port}")
    print(f"  dados: {target.data}")
    if not integrations_supported():
        print(f"  {_UNSUPPORTED}")
        return 0
    try:
        engine = _fetch_engine(home)
    except CliError as exc:
        if str(exc) == _APP_CLOSED:
            print("  app: fechado (o container só existe com o app aberto)")
        else:
            print(f"  app: aberto; engine indisponível: {exc}")
        return 0
    print(f"  app: aberto ({engine.label})")
    ops = DockerOps(integration, home, engine)
    try:
        _print_docker_state(ops, integration, target)
    except IntegrationError as exc:
        print(f"  docker: {exc}")
    return 0


def _print_docker_state(ops: DockerOps, integration: Integration, target: integrations_home.IntegrationPaths) -> None:
    container = ops.inspect_container()
    if container is None:
        print("  container: ausente")
    elif not container.owned:
        print(f"  container: alheio com o nome {integration.container} (não gerenciado)")
    else:
        print(f"  container: {'em execução' if container.running else container.status or 'parado'}")
    image_hash = ops.image_dockerfile_hash()
    if not ops.image_exists():
        print("  imagem: ausente (rode deploy)")
        return
    print("  imagem: presente")
    if target.dockerfile.is_file() and image_hash != integrations_home.file_sha256(target.dockerfile):
        print("  Dockerfile atualizado, rode deploy")


def _start_and_wait(ops: DockerOps, integration: Integration, home: Path) -> None:
    config = integrations_home.load_config(integration, home)
    # O deploy segura o lock durante o build; se o app fechou nesse intervalo, o fechamento já desistiu do lock e
    # removeu o que havia. Criar o container agora o deixaria rodando com o app fechado.
    _fetch_engine(home)
    print(f"Iniciando o container {integration.container}…", flush=True)
    ops.start_container(config)
    print("Aguardando o broker responder…", flush=True)
    try:
        ops.wait_ready(config)
    except IntegrationError:
        # Sem prontidão não deixa container sobrando: quem gerencia é o app.
        try:
            ops.stop_and_remove()
        except IntegrationError:
            pass
        raise
    integrations_home.write_enabled(integration, True, home)
    print(f"{integration.label} pronto em 127.0.0.1:{config.port}.")


def _deploy(integration: Integration, home: Path, _args: argparse.Namespace) -> int:
    with _locked_ops(integration, home) as ops:
        integrations_home.sync(home)
        integrations_home.load_config(integration, home)
        existing = ops.inspect_container()
        if existing is not None and not existing.owned:
            ops.stop_and_remove()  # levanta ForeignContainerError sem tocar no container
        print("Construindo a imagem…", flush=True)
        ops.build_image(lambda line: print(f"  {line}", flush=True))
        _start_and_wait(ops, integration, home)
    return 0


def _enable(integration: Integration, home: Path, _args: argparse.Namespace) -> int:
    with _locked_ops(integration, home) as ops:
        if not ops.image_exists():
            raise CliError(f"A imagem de {integration.label} não existe; rode deploy primeiro.")
        _start_and_wait(ops, integration, home)
    return 0


def _disable(integration: Integration, home: Path, _args: argparse.Namespace) -> int:
    with _locked_ops(integration, home) as ops:
        integrations_home.write_enabled(integration, False, home)
        removed = ops.stop_and_remove()
    print(f"{integration.label} desabilitada" + ("; container removido." if removed else "."))
    return 0


def _confirm(question: str) -> bool:
    try:
        answer = input(f"{question} [s/N]: ")
    except EOFError:
        return False
    return answer.strip().lower() in ("s", "sim", "y", "yes")


def _empty_dir(data: Path) -> None:
    """Apaga o conteúdo de `data/` (links são removidos sem seguir) e mantém a pasta."""
    for child in data.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def _remove(integration: Integration, home: Path, args: argparse.Namespace) -> int:
    with _locked_ops(integration, home) as ops:
        existing = ops.inspect_container()
        if existing is not None and not existing.owned:
            ops.stop_and_remove()  # levanta ForeignContainerError sem tocar no container
        data: Path | None = None
        if args.delete_data:
            data = integrations_home.validate_data_mount(integration, home)
            if not args.yes and not _confirm(f"Isto apaga todos os dados de {integration.label} em {data}. Continuar?"):
                print("Notisbook: cancelado; nada foi removido.", file=sys.stderr)
                return 1
        integrations_home.write_enabled(integration, False, home)
        ops.stop_and_remove()
        ops.remove_image()
        if data is not None:
            _empty_dir(data)
    print(f"{integration.label}: container e imagem removidos" + ("; dados apagados." if args.delete_data else "; dados mantidos."))
    return 0
