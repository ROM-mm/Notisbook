"""Operações Docker de uma integração, sempre na engine passada ao construtor (a informada pelo app aberto).

Todo `docker` roda com o ambiente da engine (`env_for`), nunca com o `DOCKER_HOST`/contexto do terminal. Só se
toca container com as labels de dono (`notisbook.integration` + `notisbook.home` deste home); um container de mesmo
nome sem elas é alheio e é recusado sem alteração. Funções bloqueantes.
"""

import asyncio
import base64
import json
import re
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..runtimes.docker import cli
from ..runtimes.docker.engine import Engine, env_for
from .catalog import (
    KAFKA_CONTROLLER_PORT,
    LABEL_DOCKERFILE_SHA256,
    LABEL_HOME,
    LABEL_INTEGRATION,
    Integration,
)
from .home import IntegrationConfig, file_sha256, paths, validate_data_mount

DATA_TARGET = "/var/lib/kafka/data"
META_FILE = "meta.properties"
# Parada limpa medida em < 1 s; deve caber em `FALLBACK_STOP_BUDGET_S - 2` (`__main__.py`).
KAFKA_STOP_GRACE_S = 10
INSPECT_TIMEOUT_S = 10.0
RUN_TIMEOUT_S = 120.0
BUILD_TIMEOUT_S = 900.0
READY_TIMEOUT_S = 120.0
_PROBE_ATTEMPT_TIMEOUT_S = 30.0
_PROBE_POLL_S = 1.0
_BROKER_API_VERSIONS = "/opt/kafka/bin/kafka-broker-api-versions.sh"
_BIND_MISSING = "bind source path does not exist"
_CLUSTER_ID_RE = re.compile(r"[A-Za-z0-9_-]{22}")
_LOG_TAIL_LINES = 15


class IntegrationError(Exception):
    """Falha de uma operação Docker; a mensagem é para o usuário."""


class ForeignContainerError(IntegrationError):
    """Existe um container com o nome da integração que não é deste Notisbook/home; não foi tocado."""


@dataclass(frozen=True)
class ContainerState:
    running: bool
    status: str
    owned: bool


def _same_path(label: str | None, expected: Path) -> bool:
    if not label:
        return False
    try:
        return Path(label).resolve() == expected.resolve()
    except (OSError, RuntimeError):
        return False


def _tail(text: str) -> str:
    lines = text.strip().splitlines()
    return cli.redact_home(lines[-1])[:300] if lines else ""


def read_cluster_id(data: Path) -> str | None:
    """`cluster.id` de `data/meta.properties`, ou None se o arquivo ou a chave não existem."""
    try:
        text = (data / META_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise IntegrationError(f"não foi possível ler {META_FILE} em data/ ({getattr(exc, 'strerror', None) or exc})") from exc
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "cluster.id":
            return value.strip() or None
    return None


def resolve_cluster_id(data: Path) -> str:
    """CLUSTER_ID de `data/` (fonte de verdade); gera um novo só se `data/` ainda não tem."""
    existing = read_cluster_id(data)
    if existing is not None:
        if not _CLUSTER_ID_RE.fullmatch(existing):
            raise IntegrationError(f"cluster.id inválido em data/{META_FILE}; corrija ou apague data/ (remove --delete-data)")
        return existing
    # Mesmo formato do Kafka (UUID de 16 bytes em base64 url-safe); o prefixo `-` quebra a CLI do broker.
    while True:
        generated = base64.urlsafe_b64encode(uuid.uuid4().bytes).rstrip(b"=").decode("ascii")
        if not generated.startswith("-"):
            return generated


class DockerOps:
    def __init__(self, integration: Integration, home: Path, engine: Engine) -> None:
        self._integration = integration
        self._home = home
        self._engine = engine
        self._env = env_for(engine)

    def _run(self, args: list[str], timeout: float) -> cli.CliResult:
        try:
            return cli.run(args, timeout=timeout, env=self._env)
        except cli.DockerError as exc:
            raise IntegrationError(str(exc)) from exc

    def require_available(self) -> None:
        if not cli.is_available(env=self._env):
            raise IntegrationError("Docker indisponível: inicie o Docker Desktop ou o Colima e tente de novo")

    def inspect_container(self) -> ContainerState | None:
        """None se o container não existe; `owned` só com as duas labels de dono (integração e home)."""
        result = self._run(["container", "inspect", self._integration.container], INSPECT_TIMEOUT_S)
        if result.returncode != 0:
            if "no such" in result.stderr.lower():
                return None
            raise IntegrationError(f"docker container inspect falhou: {_tail(result.stderr)}")
        try:
            raw = json.loads(result.stdout)[0]
            labels = (raw.get("Config") or {}).get("Labels") or {}
            state = raw.get("State") or {}
            running = bool(state.get("Running"))
            status = str(state.get("Status") or "")
        except (ValueError, IndexError, TypeError, AttributeError) as exc:
            raise IntegrationError("docker container inspect: resposta inválida") from exc
        owned = labels.get(LABEL_INTEGRATION) == self._integration.key and _same_path(labels.get(LABEL_HOME), self._home)
        return ContainerState(running=running, status=status, owned=owned)

    def _require_owned(self, state: ContainerState) -> None:
        if not state.owned:
            raise ForeignContainerError(
                f"Já existe um container chamado {self._integration.container} que não é deste Notisbook; "
                "ele não foi alterado. Renomeie ou remova esse container e tente de novo."
            )

    def require_owned(self) -> None:
        """`ForeignContainerError` se há container com o nome da integração que não é nosso; sem container, nada."""
        state = self.inspect_container()
        if state is not None:
            self._require_owned(state)

    def exec_in_container(self, command: list[str], *, timeout: float, input_text: str | None = None) -> cli.CliResult:
        """`docker exec` no container, só se for o nosso e estiver em execução (nunca em container alheio).

        Com `input_text` abre o stdin (`-i`) e o envia. `IntegrationError`/`ForeignContainerError` sem executar nada.
        """
        state = self.inspect_container()
        if state is None:
            raise IntegrationError(f"O container {self._integration.container} não existe; abra o Notisbook com a integração habilitada.")
        self._require_owned(state)
        if not state.running:
            raise IntegrationError(f"O container {self._integration.container} não está em execução ({state.status or 'parado'}).")
        flags = ["-i"] if input_text is not None else []
        try:
            return cli.run(["exec", *flags, self._integration.container, *command], timeout=timeout, input_text=input_text, env=self._env)
        except cli.DockerError as exc:
            raise IntegrationError(str(exc)) from exc

    def image_dockerfile_hash(self) -> str | None:
        """Label `notisbook.dockerfile.sha256` da imagem; None se a imagem não existe ou não tem a label."""
        result = self._run(
            ["image", "inspect", self._integration.image, "--format", f'{{{{index .Config.Labels "{LABEL_DOCKERFILE_SHA256}"}}}}'],
            INSPECT_TIMEOUT_S,
        )
        if result.returncode != 0:
            if "no such" in result.stderr.lower():
                return None
            raise IntegrationError(f"docker image inspect falhou: {_tail(result.stderr)}")
        value = result.stdout.strip()
        return None if not value or value == "<no value>" else value

    def image_exists(self) -> bool:
        result = self._run(["image", "inspect", self._integration.image, "--format", "{{.Id}}"], INSPECT_TIMEOUT_S)
        if result.returncode == 0:
            return True
        if "no such" in result.stderr.lower():
            return False
        raise IntegrationError(f"docker image inspect falhou: {_tail(result.stderr)}")

    def build_image(self, emit: Callable[[str], None]) -> None:
        """Build com as labels de integração e o sha256 do Dockerfile; contexto vazio, para não enviar `data/`."""
        dockerfile = paths(self._integration, self._home).dockerfile
        if not dockerfile.is_file():
            raise IntegrationError("Dockerfile da integração ausente; rode deploy para sincronizar")
        digest = file_sha256(dockerfile)

        async def forward(line: str) -> None:
            emit(line)

        with tempfile.TemporaryDirectory(prefix="notisbook-build-") as context:
            args = [
                "build", "--progress=plain",
                "--label", f"{LABEL_INTEGRATION}={self._integration.key}",
                "--label", f"{LABEL_DOCKERFILE_SHA256}={digest}",
                "-t", self._integration.image,
                "-f", str(dockerfile),
                context,
            ]  # fmt: skip
            try:
                code = asyncio.run(cli.stream(args, forward, timeout=BUILD_TIMEOUT_S, env=self._env))
            except cli.DockerError as exc:
                raise IntegrationError(str(exc)) from exc
        if code != 0:
            raise IntegrationError(f"O build da imagem falhou (código {code})")

    def _run_args(self, config: IntegrationConfig, data: Path, cluster_id: str) -> list[str]:
        port = config.port
        env = {
            "KAFKA_NODE_ID": "1",
            "KAFKA_PROCESS_ROLES": "broker,controller",
            "KAFKA_LISTENERS": f"PLAINTEXT://:{port},CONTROLLER://:{KAFKA_CONTROLLER_PORT}",
            "KAFKA_ADVERTISED_LISTENERS": f"PLAINTEXT://127.0.0.1:{port}",
            "KAFKA_LISTENER_SECURITY_PROTOCOL_MAP": "CONTROLLER:PLAINTEXT,PLAINTEXT:PLAINTEXT",
            "KAFKA_CONTROLLER_LISTENER_NAMES": "CONTROLLER",
            "KAFKA_CONTROLLER_QUORUM_VOTERS": f"1@localhost:{KAFKA_CONTROLLER_PORT}",
            "KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR": "1",
            "KAFKA_TRANSACTION_STATE_LOG_REPLICATION_FACTOR": "1",
            "KAFKA_TRANSACTION_STATE_LOG_MIN_ISR": "1",
            "KAFKA_SHARE_COORDINATOR_STATE_TOPIC_REPLICATION_FACTOR": "1",
            "KAFKA_SHARE_COORDINATOR_STATE_TOPIC_MIN_ISR": "1",
            "KAFKA_LOG_DIRS": DATA_TARGET,
            "KAFKA_METADATA_LOG_DIR": DATA_TARGET,
            # Tópico só nasce por criação explícita (CLI): um erro de digitação não cria tópico vazio.
            "KAFKA_AUTO_CREATE_TOPICS_ENABLE": "false",
            "KAFKA_LOG_RETENTION_BYTES": "1073741824",
            "KAFKA_LOG_RETENTION_MS": "-1",
            "KAFKA_LOG_SEGMENT_BYTES": "268435456",
            "CLUSTER_ID": cluster_id,
        }
        args = [
            "run", "-d",
            "--name", self._integration.container,
            "--label", f"{LABEL_INTEGRATION}={self._integration.key}",
            "--label", f"{LABEL_HOME}={self._home.resolve()}",
            "-p", f"127.0.0.1:{port}:{port}",
            "--mount", f"type=bind,source={data},target={DATA_TARGET}",
        ]  # fmt: skip
        for key, value in env.items():
            args += ["-e", f"{key}={value}"]
        return [*args, self._integration.image]

    def start_container(self, config: IntegrationConfig) -> None:
        """Recria o container (remove o nosso, se houver) e o inicia; não espera a prontidão.

        Levanta `MountRejected` (data/ inválida), `ForeignContainerError` e `IntegrationError`.
        """
        existing = self.inspect_container()
        if existing is not None:
            self._require_owned(existing)
            self._stop_and_remove()
        data = validate_data_mount(self._integration, self._home)
        args = self._run_args(config, data, resolve_cluster_id(data))
        result = self._run(args, RUN_TIMEOUT_S)
        if result.returncode != 0 and _BIND_MISSING in result.stderr.lower():
            # O Docker Desktop guarda em cache a pasta pai apagada e recriada; montá-la uma vez renova o cache.
            self._mount_parent_once(data.parent)
            self._remove_leftover()
            result = self._run(args, RUN_TIMEOUT_S)
            if result.returncode != 0 and _BIND_MISSING in result.stderr.lower():
                raise IntegrationError(
                    f"O Docker não enxerga a pasta {cli.redact_home(str(data.parent))}. Reinicie o Docker Desktop "
                    "ou abra essa pasta em Settings > Resources > File sharing e rode o comando de novo."
                )
        if result.returncode != 0:
            self._remove_leftover()
            raise IntegrationError(f"Não foi possível criar o container: {_tail(result.stderr)}")

    def _mount_parent_once(self, parent: Path) -> None:
        self._run(
            [
                "run", "--rm", "--entrypoint", "/bin/true",
                "--mount", f"type=bind,source={parent},target=/mnt/parent",
                self._integration.image,
            ],
            RUN_TIMEOUT_S,
        )  # fmt: skip

    def _remove_leftover(self) -> None:
        """Remove o que um `run` falho possa ter deixado, só se for nosso."""
        state = self.inspect_container()
        if state is not None and state.owned:
            self._run(["container", "rm", "-fv", self._integration.container], KAFKA_STOP_GRACE_S + 20.0)

    def wait_ready(self, config: IntegrationConfig, timeout_s: float = READY_TIMEOUT_S) -> None:
        """Sonda de prontidão: `kafka-broker-api-versions.sh` no container até exit 0; `IntegrationError` no prazo ou se ele cair."""
        deadline = time.monotonic() + timeout_s
        bootstrap = f"127.0.0.1:{config.port}"
        while True:
            state = self.inspect_container()
            if state is None or not state.running:
                raise IntegrationError(f"O container terminou antes de o broker ficar pronto. {self.logs_tail()}".strip())
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise IntegrationError(f"O broker não respondeu em {int(timeout_s)} s. {self.logs_tail()}".strip())
            try:
                result = cli.run(
                    ["exec", self._integration.container, _BROKER_API_VERSIONS, "--bootstrap-server", bootstrap],
                    timeout=min(_PROBE_ATTEMPT_TIMEOUT_S, remaining),
                    env=self._env,
                )
                if result.returncode == 0:
                    return
            except cli.DockerError:
                pass
            time.sleep(_PROBE_POLL_S)

    def logs_tail(self) -> str:
        try:
            result = cli.run(["logs", "--tail", str(_LOG_TAIL_LINES), self._integration.container], timeout=INSPECT_TIMEOUT_S, env=self._env)
        except cli.DockerError:
            return ""
        text = cli.redact_home((result.stdout + result.stderr).strip())
        return f"Últimas linhas do log:\n{text}" if text else ""

    def _stop_and_remove(self) -> None:
        # `-v`: a imagem declara VOLUMEs, que viram volumes anônimos a cada `run`; sem ele se acumulam.
        self._run(["stop", "-t", str(KAFKA_STOP_GRACE_S), self._integration.container], KAFKA_STOP_GRACE_S + 20.0)
        result = self._run(["container", "rm", "-fv", self._integration.container], KAFKA_STOP_GRACE_S + 20.0)
        if result.returncode != 0 and "no such" not in result.stderr.lower():
            raise IntegrationError(f"Não foi possível remover o container: {_tail(result.stderr)}")

    def stop_and_remove(self) -> bool:
        """Para (`stop -t`) e apaga o container nosso; False se não existia. `ForeignContainerError` se for alheio."""
        state = self.inspect_container()
        if state is None:
            return False
        self._require_owned(state)
        self._stop_and_remove()
        return True

    def remove_image(self) -> bool:
        """Apaga a imagem; False se não existia."""
        result = self._run(["image", "rm", self._integration.image], KAFKA_STOP_GRACE_S + 50.0)
        if result.returncode == 0:
            return True
        if "no such" in result.stderr.lower():
            return False
        raise IntegrationError(f"Não foi possível remover a imagem: {_tail(result.stderr)}")
