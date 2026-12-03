"""CLI das integrações: `notisbook integrations list` e `notisbook integrations <key> deploy|status|enable|disable|remove`
e `notisbook integrations kafka topic list|create|describe|delete|produce`.

`list` e `status` funcionam com o app fechado e não alteram nada. Os demais exigem o app aberto (que informa a
engine Docker), checam a plataforma antes de qualquer Docker e seguram o lock da integração sem esperar
(em `topic`, só `create`, `delete` e `produce` seguram o lock).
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
from . import home as integrations_home
from .catalog import INTEGRATIONS, Integration, get, integrations_supported
from .docker_ops import DockerOps, IntegrationError
from .home import ConfigError, MountRejected
from .kafka_admin import (
    TOPIC_DEFAULT_PARTITIONS,
    TOPIC_MAX_PARTITIONS,
    KafkaAdmin,
    TopicExistsError,
    TopicNotFoundError,
    validate_partitions,
    validate_topic_name,
)
from .kafka_produce import parse_jsonl, produce, read_input
from .lock import LockBusyError, integration_lock

_ACTIONS = ("deploy", "status", "enable", "disable", "remove")
_TOPIC_ACTIONS = ("list", "create", "describe", "delete", "produce")
_UNSUPPORTED = "As integrações só são suportadas no macOS Apple silicon nesta versão."
_ENGINE_UNSUPPORTED = "Engine Docker não suportada: use o Docker Desktop ou o Colima."
_APP_CLOSED = "O Notisbook não está aberto; abra o Notisbook primeiro e rode o comando de novo."


class CliError(Exception):
    """Recusa ou falha esperada; a mensagem vai ao usuário (stderr) e o exit é 1."""


class AppClosedError(CliError):
    """Não há Notisbook aberto neste home."""


def register(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """Registra `integrations` no parser de comandos do `notisbook`."""
    root = commands.add_parser("integrations", help="manage local Docker integrations (Kafka)")
    keys = ",".join(integration.key for integration in INTEGRATIONS)
    targets = root.add_subparsers(dest="integrations_target", metavar="{list," + keys + "}", required=True)
    targets.add_parser("list", help="list the integrations").set_defaults(integration_key=None, action="list")
    for integration in INTEGRATIONS:
        node = targets.add_parser(integration.key, help=f"manage {integration.label}")
        names = (*_ACTIONS, "topic") if integration.key == "kafka" else _ACTIONS
        actions = node.add_subparsers(dest="integration_action", metavar="{" + ",".join(names) + "}", required=True)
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
        if integration.key == "kafka":
            _register_topic(actions, integration)


def _register_topic(actions: "argparse._SubParsersAction[argparse.ArgumentParser]", integration: Integration) -> None:
    topic = actions.add_parser("topic", help="manage topics and load data (needs Notisbook open)")
    topic.set_defaults(integration_key=integration.key, action="topic")
    sub = topic.add_subparsers(dest="topic_action", metavar="{" + ",".join(_TOPIC_ACTIONS) + "}", required=True)
    sub.add_parser("list", help="list the topics")
    create = sub.add_parser("create", help="create a topic")
    create.add_argument("name", help="topic name")
    create.add_argument("--partitions", type=int, default=TOPIC_DEFAULT_PARTITIONS, help=f"1 to {TOPIC_MAX_PARTITIONS} (default {TOPIC_DEFAULT_PARTITIONS})")
    create.add_argument("--if-not-exists", action="store_true", help="succeed if the topic already exists")
    describe = sub.add_parser("describe", help="show partitions and offsets")
    describe.add_argument("name", help="topic name")
    delete = sub.add_parser("delete", help="delete a topic and its messages")
    delete.add_argument("name", help="topic name")
    delete.add_argument("--yes", action="store_true", help="skip the confirmation")
    produce = sub.add_parser("produce", help="load JSONL records (one JSON object per line) into a topic")
    produce.add_argument("name", help="topic name")
    source = produce.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", metavar="PATH|-", help="JSONL file, or - for stdin")
    source.add_argument("--sample", metavar="NAME", help="bundled sample (e.g. orders)")
    produce.add_argument("--key-field", metavar="FIELD", help="use this top-level field of each record as the message key")
    produce.add_argument("--create", action="store_true", help="create the topic first if it does not exist")
    produce.add_argument("--partitions", type=int, default=None, metavar="N", help=f"partitions when creating, 1 to {TOPIC_MAX_PARTITIONS} (needs --create)")


def run(args: argparse.Namespace) -> int:
    """Executa o comando já parseado; devolve o exit code."""
    home = default_home()
    try:
        if args.action == "list":
            return _list(home)
        integration = _integration(args.integration_key)
        if args.action == "status":
            return _status(integration, home)
        if args.action == "topic":
            return _topic(integration, home, args)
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


def _require_platform() -> None:
    if not integrations_supported():
        raise CliError(_UNSUPPORTED)


def _fetch_engine(home: Path) -> Engine:
    """Engine do app aberto; também é a prova de "app aberto"."""
    try:
        engine = lifecycle.fetch_docker_engine(home)
    except lifecycle.AppNotOpenError:
        raise AppClosedError(_APP_CLOSED) from None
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
    except AppClosedError:
        print("  app: fechado (o container só existe com o app aberto)")
        return 0
    except lifecycle.PreviousInstanceError:
        print("  app: aberto; não responde")
        return 0
    except CliError as exc:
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
    if not ops.image_exists():
        print("  imagem: ausente (rode deploy)")
        return
    print("  imagem: presente")
    if target.dockerfile.is_file() and ops.image_dockerfile_hash() != integrations_home.file_sha256(target.dockerfile):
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
        ops.require_owned()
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
    # A confirmação fica fora do lock: um prompt parado não pode segurar o lock da integração.
    if args.delete_data:
        data = integrations_home.validate_data_mount(integration, home)
        if not args.yes and not _confirm(f"Isto apaga todos os dados de {integration.label} em {data}. Continuar?"):
            print("Notisbook: cancelado; nada foi removido.", file=sys.stderr)
            return 1
    with _locked_ops(integration, home) as ops:
        ops.require_owned()
        # Revalidada sob o lock: a pasta pode ter mudado durante o prompt.
        data = integrations_home.validate_data_mount(integration, home) if args.delete_data else None
        integrations_home.write_enabled(integration, False, home)
        container_removed = ops.stop_and_remove()
        image_removed = ops.remove_image()
        if data is not None:
            _empty_dir(data)
    parts = [
        "container removido" if container_removed else "container ausente",
        "imagem removida" if image_removed else "imagem ausente",
        "dados apagados" if args.delete_data else "dados mantidos",
    ]
    print(f"{integration.label}: " + "; ".join(parts) + ".")
    return 0


def _topic(integration: Integration, home: Path, args: argparse.Namespace) -> int:
    """Valida os argumentos (sem Docker), checa a plataforma e despacha o subcomando de `topic`."""
    if args.topic_action != "list":
        validate_topic_name(args.name)
    if args.topic_action in ("create", "produce") and args.partitions is not None:
        validate_partitions(args.partitions)
    if args.topic_action == "produce" and args.partitions is not None and not args.create:
        raise CliError("--partitions só vale junto com --create")
    _require_platform()
    handler = {
        "list": _topic_list,
        "create": _topic_create,
        "describe": _topic_describe,
        "delete": _topic_delete,
        "produce": _topic_produce,
    }[args.topic_action]
    return handler(integration, home, args)


@contextmanager
def _open_admin(integration: Integration, home: Path, ops: DockerOps | None = None) -> Iterator[KafkaAdmin]:
    """Admin com a sonda curta feita; sem `ops` não segura lock (leituras)."""
    if ops is None:
        ops = DockerOps(integration, home, _fetch_engine(home))
        ops.require_available()
    admin = KafkaAdmin(ops, integrations_home.load_config(integration, home).port)
    admin.probe()
    yield admin


def _topic_list(integration: Integration, home: Path, _args: argparse.Namespace) -> int:
    with _open_admin(integration, home) as admin:
        for name in admin.list_topics():
            print(name)
    return 0


def _topic_describe(integration: Integration, home: Path, args: argparse.Namespace) -> int:
    with _open_admin(integration, home) as admin:
        info = admin.describe(args.name)
    print(f"Tópico {info.name}")
    print(f"  partições: {len(info.partitions)}")
    print(f"  mensagens: {info.messages}")
    for part in info.partitions:
        print(f"  partição {part.partition}: offset inicial {part.start}, offset final {part.end}")
    return 0


def _topic_create(integration: Integration, home: Path, args: argparse.Namespace) -> int:
    with _locked_ops(integration, home) as ops, _open_admin(integration, home, ops) as admin:
        try:
            admin.create(args.name, args.partitions)
        except TopicExistsError:
            if not args.if_not_exists:
                raise
            print(f"Tópico {args.name} já existe; nada a fazer.")
            return 0
    print(f"Tópico {args.name} criado com {args.partitions} partição(ões).")
    return 0


def _topic_delete(integration: Integration, home: Path, args: argparse.Namespace) -> int:
    with _locked_ops(integration, home) as ops, _open_admin(integration, home, ops) as admin:
        if not admin.topic_exists(args.name):
            raise TopicNotFoundError(f"o tópico {args.name} não existe")
        if not args.yes and not _confirm(f"Isto apaga o tópico {args.name} e todas as suas mensagens. Continuar?"):
            print("Notisbook: cancelado; o tópico foi mantido.", file=sys.stderr)
            return 1
        admin.delete(args.name)
    print(f"Tópico {args.name} apagado.")
    return 0


def _topic_produce(integration: Integration, home: Path, args: argparse.Namespace) -> int:
    lines = parse_jsonl(read_input(integration, args.file, args.sample), args.key_field)
    partitions = args.partitions if args.partitions is not None else TOPIC_DEFAULT_PARTITIONS
    with _locked_ops(integration, home) as ops, _open_admin(integration, home, ops) as admin:
        result = produce(
            ops, admin, args.name, lines,
            keyed=args.key_field is not None, create=args.create, partitions=partitions,
        )  # fmt: skip
    print(f"{result.confirmed}/{result.sent} confirmadas no tópico {args.name}.")
    return 0
