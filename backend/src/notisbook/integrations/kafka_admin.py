"""Administração de tópicos do Kafka local via `docker exec` das ferramentas do próprio broker.

O nome do tópico é validado antes de qualquer chamada Docker (vira argumento de um binário no container). O
`exec` só acontece no container nosso e em execução (`DockerOps.exec_in_container`). Funções bloqueantes.
"""

import re
from dataclasses import dataclass

from ..runtimes.docker import cli
from .docker_ops import DockerOps, IntegrationError

TOPIC_MAX_PARTITIONS = 8
TOPIC_DEFAULT_PARTITIONS = 1
TOOL_TIMEOUT_S = 60.0
_BIN = "/opt/kafka/bin"
_TOPICS = f"{_BIN}/kafka-topics.sh"
_OFFSETS = f"{_BIN}/kafka-get-offsets.sh"
_API_VERSIONS = f"{_BIN}/kafka-broker-api-versions.sh"
PROBE_TIMEOUT_S = 20.0
_TOPIC_RE = re.compile(r"[A-Za-z0-9._-]{1,249}")
_PARTITION_LINE_RE = re.compile(r"Partition:\s*(\d+)")
_OFFSET_TIME_EARLIEST = "-2"
_OFFSET_TIME_LATEST = "-1"


class InvalidTopicError(IntegrationError):
    """Nome de tópico ou número de partições fora da regra; nada foi enviado ao Docker."""


class TopicExistsError(IntegrationError):
    """O tópico já existe."""


class TopicNotFoundError(IntegrationError):
    """O tópico não existe."""


@dataclass(frozen=True)
class PartitionOffsets:
    partition: int
    start: int
    end: int


@dataclass(frozen=True)
class TopicInfo:
    name: str
    partitions: tuple[PartitionOffsets, ...]

    @property
    def messages(self) -> int:
        return sum(p.end - p.start for p in self.partitions)


def validate_topic_name(name: str) -> str:
    """Devolve `name` se válido: `[A-Za-z0-9._-]{1,249}`, sem `.`/`..`, sem `-` ou `__` iniciais."""
    if not _TOPIC_RE.fullmatch(name):
        raise InvalidTopicError("nome de tópico inválido: use 1 a 249 caracteres entre letras, dígitos, '.', '_' e '-'")
    if name in (".", ".."):
        raise InvalidTopicError("nome de tópico inválido: '.' e '..' são reservados")
    if name.startswith("-"):
        raise InvalidTopicError("nome de tópico inválido: não pode começar com '-'")
    if name.startswith("__"):
        raise InvalidTopicError("nome de tópico inválido: nomes iniciados por '__' são internos do Kafka")
    return name


def validate_partitions(partitions: int) -> int:
    if not 1 <= partitions <= TOPIC_MAX_PARTITIONS:
        raise InvalidTopicError(f"partições inválidas: use de 1 a {TOPIC_MAX_PARTITIONS} (máximo {TOPIC_MAX_PARTITIONS})")
    return partitions


def _reason(result: cli.CliResult) -> str:
    text = result.stderr.strip() or result.stdout.strip()
    first = next((line.strip() for line in text.splitlines() if line.strip()), "sem detalhe")
    return cli.redact_home(first)[:300]


class KafkaAdmin:
    def __init__(self, ops: DockerOps, port: int) -> None:
        self._ops = ops
        self._bootstrap = f"127.0.0.1:{port}"

    @property
    def bootstrap(self) -> str:
        """Endereço `host:porta` do broker usado nas chamadas."""
        return self._bootstrap

    def _run(self, script: str, args: list[str]) -> cli.CliResult:
        return self._ops.exec_in_container([script, "--bootstrap-server", self._bootstrap, *args], timeout=TOOL_TIMEOUT_S)

    def probe(self) -> None:
        """Sonda curta: o broker responde? `IntegrationError` se o container não está pronto ou não responde."""
        result = self._ops.exec_in_container(
            [_API_VERSIONS, "--bootstrap-server", self._bootstrap], timeout=PROBE_TIMEOUT_S
        )
        if result.returncode != 0:
            raise IntegrationError(f"O broker não respondeu ({_reason(result)}); espere o app terminar de iniciar o Kafka e tente de novo.")

    def list_topics(self) -> list[str]:
        """Tópicos do usuário, ordenados; os internos (`__consumer_offsets` etc.) ficam de fora."""
        result = self._run(_TOPICS, ["--list"])
        if result.returncode != 0:
            raise IntegrationError(f"Não foi possível listar os tópicos: {_reason(result)}")
        return sorted(line.strip() for line in result.stdout.splitlines() if line.strip() and not line.startswith("__"))

    def topic_exists(self, name: str) -> bool:
        return validate_topic_name(name) in self.list_topics()

    def create(self, name: str, partitions: int = TOPIC_DEFAULT_PARTITIONS) -> None:
        """Cria o tópico (fator de replicação 1, sem retenção própria). `TopicExistsError` se já existe."""
        validate_topic_name(name)
        validate_partitions(partitions)
        result = self._run(_TOPICS, ["--create", "--topic", name, "--partitions", str(partitions), "--replication-factor", "1"])
        if result.returncode == 0:
            return
        if "already exists" in (result.stderr + result.stdout).lower():
            raise TopicExistsError(f"o tópico {name} já existe")
        raise IntegrationError(f"Não foi possível criar o tópico {name}: {_reason(result)}")

    def delete(self, name: str) -> None:
        validate_topic_name(name)
        result = self._run(_TOPICS, ["--delete", "--topic", name])
        if result.returncode == 0:
            return
        if "does not exist" in (result.stderr + result.stdout).lower():
            raise TopicNotFoundError(f"o tópico {name} não existe")
        raise IntegrationError(f"Não foi possível apagar o tópico {name}: {_reason(result)}")

    def _offsets(self, name: str, time_arg: str) -> dict[int, int]:
        result = self._run(_OFFSETS, ["--topic", name, "--time", time_arg])
        if result.returncode != 0:
            if "does not exist" in (result.stderr + result.stdout).lower():
                raise TopicNotFoundError(f"o tópico {name} não existe")
            raise IntegrationError(f"Não foi possível ler os offsets de {name}: {_reason(result)}")
        offsets: dict[int, int] = {}
        for line in result.stdout.splitlines():
            parts = line.strip().rsplit(":", 2)
            if len(parts) == 3 and parts[1].isdigit() and parts[2].lstrip("-").isdigit():
                offsets[int(parts[1])] = int(parts[2])
        return offsets

    def end_offsets(self, name: str) -> dict[int, int]:
        """Offset final por partição; `TopicNotFoundError` se o tópico não existe."""
        validate_topic_name(name)
        offsets = self._offsets(name, _OFFSET_TIME_LATEST)
        if not offsets:
            raise TopicNotFoundError(f"o tópico {name} não existe")
        return offsets

    def describe(self, name: str) -> TopicInfo:
        """Partições com offset inicial e final; `TopicNotFoundError` se o tópico não existe."""
        validate_topic_name(name)
        result = self._run(_TOPICS, ["--describe", "--topic", name])
        if result.returncode != 0:
            if "does not exist" in (result.stderr + result.stdout).lower():
                raise TopicNotFoundError(f"o tópico {name} não existe")
            raise IntegrationError(f"Não foi possível descrever o tópico {name}: {_reason(result)}")
        ids = sorted({int(m.group(1)) for m in _PARTITION_LINE_RE.finditer(result.stdout)})
        start = self._offsets(name, _OFFSET_TIME_EARLIEST)
        end = self._offsets(name, _OFFSET_TIME_LATEST)
        return TopicInfo(name, tuple(PartitionOffsets(i, start.get(i, 0), end.get(i, 0)) for i in ids))
