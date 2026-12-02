"""Código executado DENTRO do container do runtime (Python 3.13, só biblioteca padrão).

Enviado pelo stdin de `docker exec -i`; nunca importado pelo app. Modos (argv após o nome do script):
  run <tag> --glue-uri URI [--cwd DIR] [--s3a-closed JSON]
                         lê o connection file (JSON) do stdin, encerra o kernel anterior de <tag>,
                         vira líder de grupo, grava PID+starttime em /run/notisbook e faz exec do ipykernel
  kill <tag>             SIGKILL no grupo do kernel de <tag> (validando PID+starttime)
  sweep                  `kill` para todas as tags registradas
  packages               JSON com a versão do Python e as distribuições instaladas
  term-prepare <tag> <label>
                         grava o rc do shell do terminal em /run/notisbook/term-<tag>.rc e imprime o caminho; o rc
                         registra PID+starttime do shell em term-<tag>.pid e prefixa o prompt com (<label>)
  term-kill <tag>        SIGKILL na sessão inteira do terminal <tag> e remove seus arquivos em /run/notisbook
Saída 0 em sucesso; 2 uso inválido; 3 falha ao preparar o processo; 4 conn file inválido.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import signal
import sys
import time
from importlib import metadata
from typing import NoReturn

RUN_DIR = "/run/notisbook"
TAG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
CONN_PORTS = ("shell_port", "iopub_port", "stdin_port", "control_port", "hb_port")
KILL_WAIT_S = 5.0
RUN_OPTIONS = {"--cwd", "--s3a-closed", "--glue-uri"}
# Terminais usam as tags `term-<tag>`: o mesmo registro `.pid` dos kernels, então `sweep` e `kill_tag` os alcançam.
TERM_PREFIX = "term-"
TERM_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,40}")
# Raiz do bucket reservado; espelha `notislake.locations.MANAGED_ROOT` (o incontainer não importa `notisbook.*`). É o
# warehouse do `glue_catalog`, que cria `<banco>/<tabela>` abaixo dela (ou usa o LocationUri do banco, quando existe).
GLUE_ROOT_URI = "s3a://notisbook-managed"
# Warehouse do Spark SQL no runtime Glue: o Glue do app só aceita LocationUri `<raiz>/<banco>`, então fica na pasta do
# banco `default`, que o backend semeia com a mesma localização.
GLUE_WAREHOUSE_URI = f"{GLUE_ROOT_URI}/default"
# Id de catálogo fixo: com ele o cliente Hive do Glue não consulta o STS (que iria à AWS) para descobrir a conta.
GLUE_CATALOG_ID = "123456789012"
GLUE_HIVE_FACTORY = "com.amazonaws.glue.catalog.metastore.AWSGlueDataCatalogHiveClientFactory"
# Config fechada vinda do launch (`sparkconf.closed_options()`): chave global `fs.s3a.*` e valor simples. Chave por
# bucket é recusada: a fechada é global e uma por bucket venceria a global do hook (o launch só envia `closed_options`).
S3A_KEY_RE = re.compile(r"fs\.s3a\.(?!bucket(?:\.|$))[a-z][a-z0-9.]{0,80}")
S3A_VALUE_RE = re.compile(r"[A-Za-z0-9:./_-]{1,200}")
S3A_FORBIDDEN = ("secret", "access.key", "token")
GLUE_URI_RE = re.compile(r"http://[A-Za-z0-9.-]+:[0-9]{1,5}/glue")
# Endpoint global do SDK para o que não é o Glue do app: porta morta de loopback (igual a `sparkconf._DEAD_ENDPOINT`), nada vai à AWS real.
DEAD_ENDPOINT = "http://127.0.0.1:1"
GLUE_REGION = "us-east-1"
# Credenciais de ambiente que, se existissem, ganhariam do arquivo de credenciais do Glue na cadeia do SDK.
AMBIENT_AWS_CREDENTIALS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE")
SUBMIT_ARGS = (
    "--conf spark.sql.extensions=org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions,"
    "io.delta.sql.DeltaSparkSessionExtension,"
    "org.apache.spark.sql.hudi.HoodieSparkSessionExtension "
    "--conf spark.sql.catalog.spark_catalog=org.apache.spark.sql.delta.catalog.DeltaCatalog "
    # O Hudi exige Kryo; mesma ordem de extensões e registrator do runtime Spark local (`spark/bundles.py`).
    "--conf spark.serializer=org.apache.spark.serializer.KryoSerializer "
    "--conf spark.kryo.registrator=org.apache.spark.HoodieSparkKryoRegistrar "
    "pyspark-shell"
)
PYSPARK_SHELL = "pyspark-shell"
# Config de log do driver: só erros chegam à saída da célula, como no Spark local (`spark.bundles.render_log4j2`).
# Raiz e os loggers do limiar do shell em `error`: o Spark imprime "Setting default log level" quando diferem.
LOG4J2_PATH = os.path.join(RUN_DIR, "jvm-log4j2.properties")
LOG4J2_CONF = """\
rootLogger.level = error
rootLogger.appenderRef.stdout.ref = console

appender.console.type = Console
appender.console.name = console
appender.console.target = SYSTEM_ERR
appender.console.layout.type = PatternLayout
appender.console.layout.pattern = %d{yy/MM/dd HH:mm:ss} %p %c{1}: %m%n%ex

logger.repl.name = org.apache.spark.repl.Main
logger.repl.level = error
logger.pygateway.name = org.apache.spark.api.python.PythonGatewayServer
logger.pygateway.level = error
"""
# Glue 6.0 (Scala 2.13): `delta-spark_4.1_2.13-<versão>.jar`; `delta-spark.jar` é o symlink estável para ele.
DELTA_JAR_GLOBS = ("/usr/share/aws/delta/lib/delta-spark_*2.13-*.jar", "/usr/share/aws/delta/lib/delta-spark.jar")
# Conector Kafka (Structured Streaming) da imagem; `kafka-clients` e `commons-pool2` já estão em `/usr/lib/spark/jars`.
# O sufixo `_2.13-` exclui os aliases sem versão e o assembly de DStream, que está na mesma pasta.
KAFKA_JAR_GLOBS = (
    "/usr/lib/spark/connector/lib/spark-sql-kafka-0-10_2.13-*.jar",
    "/usr/lib/spark/connector/lib/spark-token-provider-kafka-0-10_2.13-*.jar",
)
SPARK_DEFAULTS_PATH = "/usr/lib/spark/conf/spark-defaults.conf"


def _parse_s3a_closed(raw: str) -> dict[str, str] | None:
    """Config fechada global do `--s3a-closed`; None se não for JSON de chaves/valores simples sem segredo."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or not data:
        return None
    for key, value in data.items():
        if not (isinstance(key, str) and isinstance(value, str)):
            return None
        if not (S3A_KEY_RE.fullmatch(key) and S3A_VALUE_RE.fullmatch(value)):
            return None
        if any(word in key for word in S3A_FORBIDDEN):
            return None
    return data


def _glue_confs(glue_uri: str) -> list[str]:
    """Catálogo do runtime Glue: Hive com a factory do Glue e o Iceberg nomeado `glue_catalog`, ambos no `/glue` do app.

    O `HadoopFileIO` (S3A, já fechado por bucket) substitui o `S3FileIO`, cujo cliente ignora essa config e iria ao
    endpoint global. O cliente Hive lê `AWS_ENDPOINT_URL_GLUE` do ambiente (`_glue_env`); o Iceberg recebe o endpoint.
    """
    prefix = "spark.sql.catalog.glue_catalog"
    return [
        "spark.sql.catalogImplementation=hive",
        f"spark.hadoop.hive.metastore.client.factory.class={GLUE_HIVE_FACTORY}",
        f"spark.hadoop.hive.metastore.glue.catalogid={GLUE_CATALOG_ID}",
        f"spark.sql.warehouse.dir={GLUE_WAREHOUSE_URI}",
        f"{prefix}=org.apache.iceberg.spark.SparkCatalog",
        f"{prefix}.catalog-impl=org.apache.iceberg.aws.glue.GlueCatalog",
        f"{prefix}.io-impl=org.apache.iceberg.hadoop.HadoopFileIO",
        f"{prefix}.warehouse={GLUE_ROOT_URI}",
        f"{prefix}.glue.endpoint={glue_uri}",
        f"{prefix}.glue.skip-archive=true",
    ]


def _kafka_jars() -> list[str]:
    """Os jars do conector Kafka da imagem, um por padrão de `KAFKA_JAR_GLOBS`; `[]` (com aviso) se faltar algum.

    Parcial não serve: o conector sem o token provider falha na leitura, então é tudo ou nada. Nunca bloqueia o kernel.
    """
    jars: list[str] = []
    for pattern in KAFKA_JAR_GLOBS:
        if not (found := sorted(glob.glob(pattern))):
            sys.stderr.write("notisbook-incontainer: jars do conector Kafka ausentes na imagem; kernel sem Kafka\n")
            return []
        jars.append(found[-1])
    return jars


_SPARK_JARS_LINE = re.compile(r"spark\.jars(?:\s*[=:]\s*|\s+)(.*)$")


def _defaults_spark_jars(path: str = SPARK_DEFAULTS_PATH) -> list[str]:
    """Entradas do `spark.jars` do `spark-defaults.conf` (a última ocorrência vale); `[]` se ausente ou ilegível."""
    value = ""
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if line.lstrip().startswith(("#", "!")):
                    continue
                if match := _SPARK_JARS_LINE.match(line.strip()):
                    value = match.group(1).strip()
    except OSError:
        return []
    return [entry.strip() for entry in value.split(",") if entry.strip()]


def _submit_args(glue_uri: str, s3a_closed: dict[str, str] | None = None) -> str:
    """SUBMIT_ARGS com o catálogo do Glue do app (`glue_uri`), a config S3A fechada e o conector Kafka.

    O PySpark separa a variável com shlex. Sem segredos: a credencial S3A e a do Glue entram depois (hook e tmpfs).
    O `--conf spark.jars` substitui o do `spark-defaults.conf` (e só vale no lançamento da JVM), então vai fundido a ele.
    """
    confs = [f"spark.hadoop.{key}={value}" for key, value in (s3a_closed or {}).items()]
    confs += _glue_confs(glue_uri)
    if kafka_jars := _kafka_jars():
        merged = list(dict.fromkeys([*_defaults_spark_jars(), *kafka_jars]))
        confs.append(f"spark.jars={','.join(merged)}")
    head = SUBMIT_ARGS[: -len(PYSPARK_SHELL)]
    return head + "".join(f"--conf {shlex.quote(conf)} " for conf in confs) + PYSPARK_SHELL


def _kernel_env() -> None:
    """Ajusta o ambiente do kernel: `delta.tables` e falha rápida do IMDS (o Glue do app entra em `_glue_env`).

    O módulo Python `delta` só existe dentro do jar do delta-spark da imagem (zipimport); resolvido por glob para não
    fixar a versão. Sem AWS, a cadeia de credenciais do SDK Java/botocore esperava o IMDS (50 tentativas na imagem).
    Levanta FileNotFoundError se nenhum jar do Delta for encontrado (imagem com outra versão de Scala/Spark).
    """
    for pattern in DELTA_JAR_GLOBS:
        if jars := sorted(glob.glob(pattern)):
            parts = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
            os.environ["PYTHONPATH"] = os.pathsep.join([*parts, jars[-1]])
            break
    else:
        raise FileNotFoundError(f"jar do delta-spark não encontrado em {', '.join(DELTA_JAR_GLOBS)}")
    os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
    os.environ.setdefault("AWS_METADATA_SERVICE_NUM_ATTEMPTS", "1")


def _credentials_path(tag: str) -> str:
    return os.path.join(RUN_DIR, f"{tag}.aws-credentials")


def _glue_env(tag: str, glue_uri: str) -> None:
    """Aponta o SDK Java e o boto3 do kernel para o Glue do app e fecha o resto do AWS.

    A credencial (id da sessão + token de runtime) não passa por aqui: o hook a grava, com modo 0600, no arquivo de
    `AWS_SHARED_CREDENTIALS_FILE`, trocado a cada kernel (restart). O endpoint não é segredo e vai no ambiente.
    """
    for name in AMBIENT_AWS_CREDENTIALS:
        os.environ.pop(name, None)
    os.environ["AWS_ENDPOINT_URL"] = DEAD_ENDPOINT
    os.environ["AWS_ENDPOINT_URL_GLUE"] = glue_uri
    os.environ["AWS_REGION"] = GLUE_REGION
    os.environ["AWS_DEFAULT_REGION"] = GLUE_REGION
    os.environ["AWS_SHARED_CREDENTIALS_FILE"] = _credentials_path(tag)


JVM_IPV4_OPTION = "-Djava.net.preferIPv4Stack=true"


def _jvm_ipv4() -> None:
    """Força a JVM do driver a IPv4 via `SPARK_SUBMIT_OPTS`, sem substituir o que a imagem já define.

    Com `--network host` no Docker Desktop o `connect()` IPv6 em loopback é recusado; a JVM dual-stack falha ao
    abrir o worker Python (`PythonWorkerFactory`). O mesmo valor é usado em `validate_runtime.py`.
    """
    current = os.environ.get("SPARK_SUBMIT_OPTS", "")
    if JVM_IPV4_OPTION in current.split():
        return
    os.environ["SPARK_SUBMIT_OPTS"] = f"{current} {JVM_IPV4_OPTION}" if current else JVM_IPV4_OPTION


def _jvm_logging() -> None:
    """Aponta o driver para a config log4j2 acima, via `SPARK_SUBMIT_OPTS`.

    Via env (e não `spark.driver.extraJavaOptions`) para não substituir as opções da imagem (truststore). O arquivo
    vai por este caminho, sem montagem nova, e é regravado a cada kernel; sem ele o log fica como o da imagem.
    """
    try:
        _write_atomic(LOG4J2_PATH, LOG4J2_CONF)
    except OSError:
        sys.stderr.write("notisbook-incontainer: config de log indisponível; usando a da imagem\n")
        return
    option = f"-Dlog4j2.configurationFile=file:{LOG4J2_PATH}"
    current = os.environ.get("SPARK_SUBMIT_OPTS", "")
    # Com `-D` repetida a JVM usa a última: a nossa vai depois para não ser anulada por um valor pré-existente.
    os.environ["SPARK_SUBMIT_OPTS"] = f"{current} {option}" if current else option


def _fail(code: int, message: str) -> NoReturn:
    sys.stderr.write(f"notisbook-incontainer: {message}\n")
    sys.exit(code)


def _pid_path(tag: str) -> str:
    return os.path.join(RUN_DIR, f"{tag}.pid")


def _conn_path(tag: str) -> str:
    return os.path.join(RUN_DIR, f"{tag}.json")


def _rc_path(tag: str) -> str:
    return os.path.join(RUN_DIR, f"{tag}.rc")


def _stat_fields(pid: int) -> list[str] | None:
    """Campos de /proc/<pid>/stat a partir do estado (campo 3); o nome do comando pode conter espaços e ')'."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as handle:
            data = handle.read()
    except OSError:
        return None
    return data[data.rfind(")") + 2 :].split()


def _start_time(pid: int) -> int | None:
    fields = _stat_fields(pid)
    if fields is None or len(fields) < 20 or fields[0] == "Z":
        return None
    return int(fields[19])  # campo 22 de /proc/<pid>/stat


def _session_members(leader: int) -> list[int]:
    """PIDs da sessão cujo líder é `leader` (inclui jobs em grupos próprios); vazio se `leader` não lidera uma sessão."""
    try:
        if os.getsid(leader) != leader:
            return []
        names = os.listdir("/proc")
    except OSError:
        return []
    members = []
    for name in names:
        if name.isdigit() and int(name) != leader:
            fields = _stat_fields(int(name))
            if fields is not None and len(fields) > 3 and fields[3] == str(leader):
                members.append(int(name))
    return members


def _read_record(tag: str) -> tuple[int, int] | None:
    try:
        with open(_pid_path(tag), encoding="utf-8") as handle:
            pid_text, start_text = handle.read().split()
        return int(pid_text), int(start_text)
    except (OSError, ValueError):
        return None


def _write_atomic(path: str, content: str) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def kill_tag(tag: str) -> bool:
    """Mata o grupo do kernel de `tag` se PID+starttime ainda conferem; devolve True se havia kernel vivo.

    Tag de terminal (`term-`) mata a sessão inteira: jobs de um shell interativo têm grupo de processos próprio.
    """
    record = _read_record(tag)
    killed = False
    if record is not None:
        pid, start = record
        if _start_time(pid) == start:
            members = _session_members(pid) if tag.startswith(TERM_PREFIX) else []
            try:
                target_is_leader = os.getpgid(pid) == pid
                if target_is_leader:
                    os.killpg(pid, signal.SIGKILL)
                else:  # nunca atingir um grupo que não é do kernel
                    os.kill(pid, signal.SIGKILL)
                killed = True
            except ProcessLookupError:
                pass
            for member in members:
                try:
                    os.kill(member, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            deadline = time.monotonic() + KILL_WAIT_S
            while _start_time(pid) == start and time.monotonic() < deadline:
                time.sleep(0.02)
            if _start_time(pid) == start:
                _fail(3, f"kernel {tag} não encerrou em {KILL_WAIT_S:g}s")
    _unlink(_pid_path(tag))
    _unlink(_conn_path(tag))
    _unlink(_credentials_path(tag))
    _unlink(_rc_path(tag))
    return killed


def _tags() -> list[str]:
    try:
        names = os.listdir(RUN_DIR)
    except FileNotFoundError:
        return []
    return sorted(
        n[:-4] for n in names if n.endswith(".pid") and TAG_RE.fullmatch(n[:-4])
    )


def _valid_tag(value: str) -> str:
    if not TAG_RE.fullmatch(value):
        _fail(2, "tag inválida")
    return value


def _read_connection() -> dict[str, object]:
    try:
        conn = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except ValueError:
        _fail(4, "connection file ausente ou não é JSON")
    if not isinstance(conn, dict) or not all(
        isinstance(conn.get(k), int) for k in CONN_PORTS
    ):
        _fail(4, "connection file sem as cinco portas")
    if not all(isinstance(conn.get(k), str) for k in ("ip", "transport", "key")):
        _fail(4, "connection file sem ip/transport/key")
    return conn


def cmd_run(tag: str, options: dict[str, str]) -> None:
    conn = _read_connection()
    kill_tag(tag)
    try:
        os.setsid()
    except PermissionError:
        pass  # `docker exec` já nasce líder de sessão/grupo (pid == pgid == sid)
    if os.getpgid(0) != os.getpid():
        _fail(3, "processo não é líder de grupo; não é possível registrar o kernel")
    start = _start_time(os.getpid())
    if start is None:
        _fail(3, "starttime do processo indisponível")
    os.makedirs(RUN_DIR, exist_ok=True)
    _write_atomic(_conn_path(tag), json.dumps(conn))
    _write_atomic(_pid_path(tag), f"{os.getpid()} {start}\n")
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    if cwd := options.get("--cwd"):
        try:
            os.chdir(cwd)
        except OSError:
            sys.stderr.write(
                "notisbook-incontainer: pasta do notebook indisponível no container; usando a padrão\n"
            )
    try:
        _kernel_env()
    except FileNotFoundError as exc:
        _unlink(_pid_path(tag))
        _unlink(_conn_path(tag))
        _fail(3, str(exc))
    _jvm_ipv4()
    _jvm_logging()
    glue_uri = options["--glue-uri"]
    _glue_env(tag, glue_uri)
    os.environ["PYSPARK_SUBMIT_ARGS"] = _submit_args(
        glue_uri,
        _parse_s3a_closed(options["--s3a-closed"]) if "--s3a-closed" in options else None,
    )
    try:
        os.execv(
            sys.executable,
            [sys.executable, "-m", "ipykernel_launcher", "-f", _conn_path(tag)],
        )
    except OSError as exc:
        _unlink(_pid_path(tag))
        _unlink(_conn_path(tag))
        _fail(3, f"exec do ipykernel falhou: {type(exc).__name__}")


def _term_rc(tag: str, label: str) -> str:
    """rc do `bash --rcfile` do terminal: registra PID+starttime do shell ANTES do rc do usuário, depois prefixa o prompt."""
    pid_file = _pid_path(tag)
    return f"""\
# Gerado pelo Notisbook (term-prepare): shell do terminal no runtime {label}.
__nb_stat=$(cat /proc/$$/stat)
__nb_stat=${{__nb_stat##*) }}
read -r -a __nb_fields <<< "$__nb_stat"
( umask 077; printf '%s %s\\n' "$$" "${{__nb_fields[19]}}" > {shlex.quote(pid_file + ".tmp")} ) && mv {shlex.quote(pid_file + ".tmp")} {shlex.quote(pid_file)}
unset __nb_stat __nb_fields
[ -r "$HOME/.bashrc" ] && . "$HOME/.bashrc"
PS1={shlex.quote(f"({label}) ")}"$PS1"
"""


def cmd_term_prepare(tag: str, label: str) -> None:
    term_tag = TERM_PREFIX + tag
    kill_tag(term_tag)  # reinício com o mesmo id: nada do shell anterior sobra
    os.makedirs(RUN_DIR, exist_ok=True)
    _write_atomic(_rc_path(term_tag), _term_rc(term_tag, label))
    sys.stdout.write(_rc_path(term_tag) + "\n")


def cmd_packages() -> None:
    packages = {}
    for dist in metadata.distributions():
        name = dist.metadata["Name"]
        if name:
            packages[name.lower()] = {"name": name, "version": dist.version}
    payload = {
        "python": sys.version.split()[0],
        "packages": [packages[key] for key in sorted(packages)],
    }
    sys.stdout.write(json.dumps(payload) + "\n")


def _run_options(rest: list[str]) -> dict[str, str] | None:
    """Pares `--opção valor` do `run` (sem repetição); None se algo fora disso ou valor inválido."""
    if len(rest) % 2:
        return None
    options = dict(zip(rest[::2], rest[1::2]))
    if len(options) * 2 != len(rest) or not set(options) <= RUN_OPTIONS:
        return None
    if "--s3a-closed" in options and _parse_s3a_closed(options["--s3a-closed"]) is None:
        return None
    if not GLUE_URI_RE.fullmatch(options.get("--glue-uri", "")):
        return None
    return options


def main(argv: list[str]) -> None:
    mode = argv[0] if argv else ""
    options = _run_options(argv[2:]) if mode == "run" and len(argv) >= 2 else None
    if options is not None:
        cmd_run(_valid_tag(argv[1]), options)
    elif mode == "kill" and len(argv) == 2:
        sys.stdout.write("killed\n" if kill_tag(_valid_tag(argv[1])) else "none\n")
    elif mode == "sweep" and len(argv) == 1:
        sys.stdout.write(f"{sum(kill_tag(tag) for tag in _tags())}\n")
    elif mode == "packages" and len(argv) == 1:
        cmd_packages()
    elif mode == "term-prepare" and len(argv) == 3 and TERM_LABEL_RE.fullmatch(argv[2]):
        cmd_term_prepare(_valid_tag(TERM_PREFIX + argv[1])[len(TERM_PREFIX) :], argv[2])
    elif mode == "term-kill" and len(argv) == 2:
        sys.stdout.write("killed\n" if kill_tag(_valid_tag(TERM_PREFIX + argv[1])) else "none\n")
    else:
        _fail(
            2,
            "uso: run <tag> --glue-uri URI [--cwd DIR] [--s3a-closed JSON]"
            " | kill <tag> | sweep | packages | term-prepare <tag> <label> | term-kill <tag>",
        )


if __name__ == "__main__":
    main(sys.argv[1:])
