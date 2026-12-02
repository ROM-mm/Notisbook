"""Carga de registros JSONL num tópico Kafka local.

A entrada (arquivo, stdin ou amostra empacotada) é lida e validada por inteiro antes de qualquer publicação.
O produtor é o `kafka-console-producer.sh` do broker, via `docker exec -i`; o resultado é confirmado pela
diferença da soma dos offsets finais, pois o exit code do produtor não prova a entrega (medido: sai 0 mesmo
quando o tópico não existe).
"""

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from .catalog import Integration
from .docker_ops import DockerOps, IntegrationError
from .kafka_admin import TOPIC_DEFAULT_PARTITIONS, KafkaAdmin, TopicExistsError

MAX_INPUT_BYTES = 10 * 1024 * 1024
MAX_RECORDS = 100_000
MAX_RECORD_BYTES = 512 * 1024
SAMPLES_DIR = "samples"
PRODUCE_TIMEOUT_S = 600.0
_PRODUCER = "/opt/kafka/bin/kafka-console-producer.sh"
_SAMPLE_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_BOM = b"\xef\xbb\xbf"
# O console-producer separa chave e valor por TAB e registros por quebra de linha.
_KEY_FORBIDDEN = ("\t", "\r", "\n")


class ProduceInputError(IntegrationError):
    """Entrada inválida ou fora dos limites; nada foi publicado."""


@dataclass(frozen=True)
class ProduceResult:
    sent: int
    confirmed: int


def _human_limit(limit: int) -> str:
    return f"{limit // (1024 * 1024)} MiB" if limit >= 1024 * 1024 else f"{limit // 1024} KiB"


def read_input(integration: Integration, file: str | None, sample: str | None) -> bytes:
    """Bytes da origem (`--file PATH|-` ou `--sample NAME`), recusando mais de 10 MiB."""
    if sample is not None:
        if not _SAMPLE_RE.fullmatch(sample):
            raise ProduceInputError("nome de amostra inválido: use letras, dígitos, '_' e '-'")
        samples = integration.assets_dir / SAMPLES_DIR
        path = samples / f"{sample}.jsonl"
        if not path.is_file():
            available = ", ".join(sorted(p.stem for p in samples.glob("*.jsonl"))) or "nenhuma"
            raise ProduceInputError(f"amostra {sample} não encontrada; disponíveis: {available}")
        return _read_path(path)
    if file == "-":
        data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        _check_size(len(data))
        return data
    if not file:
        raise ProduceInputError("informe --file ou --sample")
    return _read_path(Path(file).expanduser())


def _check_size(size: int) -> None:
    if size > MAX_INPUT_BYTES:
        raise ProduceInputError(f"a entrada passa de {_human_limit(MAX_INPUT_BYTES)}; nada foi publicado")


def _read_path(path: Path) -> bytes:
    try:
        if not path.is_file():
            raise ProduceInputError(f"arquivo não encontrado: {path.name}")
        _check_size(path.stat().st_size)
        with path.open("rb") as handle:
            data = handle.read(MAX_INPUT_BYTES + 1)
    except OSError as exc:
        raise ProduceInputError(f"não foi possível ler {path.name} ({exc.strerror or exc})") from exc
    _check_size(len(data))
    return data


def _key_text(value: object, field: str, number: int) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ProduceInputError(f"linha {number}: o campo '{field}' deve ser texto ou inteiro para servir de chave")
    text = str(value)
    if not text or any(char in text for char in _KEY_FORBIDDEN):
        raise ProduceInputError(f"linha {number}: o campo '{field}' é vazio ou tem TAB/quebra de linha, inválido como chave")
    return text


def parse_jsonl(data: bytes, key_field: str | None = None) -> list[str]:
    """Valida o JSONL e devolve as linhas a enviar (`chave<TAB>json` com `key_field`, senão o JSON cru).

    Um objeto JSON por linha, UTF-8, até 512 KiB por registro e 100 000 registros; linhas em branco são
    ignoradas. `ProduceInputError` cita o número da linha do primeiro problema.
    """
    data = data.removeprefix(_BOM)
    lines: list[str] = []
    for number, raw in enumerate(data.split(b"\n"), start=1):
        raw = raw.removesuffix(b"\r")
        if not raw.strip():
            continue
        if len(raw) > MAX_RECORD_BYTES:
            raise ProduceInputError(f"linha {number}: registro maior que {_human_limit(MAX_RECORD_BYTES)}")
        if b"\r" in raw:
            raise ProduceInputError(f"linha {number}: retorno de carro no meio da linha")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ProduceInputError(f"linha {number}: não é UTF-8 válido") from None
        try:
            obj = json.loads(text)
        except ValueError:
            raise ProduceInputError(f"linha {number}: JSON inválido") from None
        if not isinstance(obj, dict):
            raise ProduceInputError(f"linha {number}: esperado um objeto JSON, veio {type(obj).__name__}")
        if key_field is not None:
            if key_field not in obj:
                raise ProduceInputError(f"linha {number}: campo '{key_field}' ausente")
            text = f"{_key_text(obj[key_field], key_field, number)}\t{text}"
        lines.append(text)
        if len(lines) > MAX_RECORDS:
            raise ProduceInputError(f"mais de {MAX_RECORDS} registros; nada foi publicado")
    if not lines:
        raise ProduceInputError("a entrada não tem nenhum registro")
    return lines


def _summed_end(admin: KafkaAdmin, topic: str) -> int:
    return sum(admin.end_offsets(topic).values())


def produce(
    ops: DockerOps,
    admin: KafkaAdmin,
    port: int,
    topic: str,
    lines: list[str],
    *,
    keyed: bool,
    create: bool = False,
    partitions: int = TOPIC_DEFAULT_PARTITIONS,
) -> ProduceResult:
    """Publica `lines` e confirma pela diferença dos offsets finais.

    Tópico ausente sem `create` é recusado antes de publicar. Falha ou confirmação parcial levanta
    `IntegrationError` com a contagem confirmada.
    """
    if not admin.topic_exists(topic):
        if not create:
            raise IntegrationError(f"o tópico {topic} não existe; crie-o com 'topic create' ou use --create")
        try:
            admin.create(topic, partitions)
        except TopicExistsError:
            pass
    before = _summed_end(admin, topic)
    command = [_PRODUCER, "--bootstrap-server", f"127.0.0.1:{port}", "--topic", topic]
    if keyed:
        command += ["--reader-property", "parse.key=true"]
    try:
        result = ops.exec_in_container(command, timeout=PRODUCE_TIMEOUT_S, input_text="\n".join(lines) + "\n")
    except IntegrationError as exc:
        # O produtor pode ter publicado parte antes de falhar; os offsets são a única fonte da contagem.
        try:
            partial = str(_summed_end(admin, topic) - before)
        except IntegrationError:
            partial = "desconhecida"
        raise IntegrationError(
            f"carga incompleta: {partial}/{len(lines)} confirmadas no tópico {topic} ({exc}); "
            "reexecutar pode duplicar registros"
        ) from exc
    confirmed = _summed_end(admin, topic) - before
    if result.returncode != 0 or confirmed != len(lines):
        raise IntegrationError(f"carga incompleta: {confirmed}/{len(lines)} confirmadas no tópico {topic}")
    return ProduceResult(sent=len(lines), confirmed=confirmed)
