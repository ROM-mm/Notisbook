"""`spark-pipelines` no terminal Spark >= 4.1: o shim/launcher que o shell enxerga e o lado do backend que o atende.

O shell ganha um `spark-pipelines` à frente do PATH. Env sem o extra (`yaml`/`grpc`) recusa tudo com a mensagem pt-BR
de recriar o ambiente; com o extra, `init` e `--help` passam direto ao binário do env; `run` e
`dry-run` pedem ao backend (loopback, token por sessão) um `run_dir` efêmero com o `spark.properties` (sem segredo),
o JSON de credencial S3A (0600, separado) e o `sitecustomize.py` do hook de catálogo, e só então executam o binário.
`run_dir` e a credencial somem ao fim do run, também em falha, e com a sessão de terminal. Um run por vez: a porta
do Spark Connect é fixa (15002).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import socket
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..catalog.store import catalog_db_path
from ..kernels.catalog_hook import build_sdp_sitecustomize
from ..notislake import objectstore
from ..notislake.settings_store import ConfigInvalid
from ..notislake.sparkconf import s3a_options, s3a_scope
from ..sdp import spec as sdp_spec
from ..security import SdpTokens
from .environment import (
    SDP_REQUIRED_MODULES,
    ShellExtras,
    TerminalEnvError,
    TerminalRuntime,
    sdp_missing_modules,
)

log = logging.getLogger(__name__)

GRPC_PORT = 15002
LOOPBACK = "127.0.0.1"
PIPELINE_COMMANDS = ("run", "dry-run")
CONVENTIONAL_SPECS = ("spark-pipeline.yml", "spark-pipeline.yaml")
MAX_ARGS = 200
MAX_ARG_LENGTH = 4096
PREPARE_PATH = "/api/terminal-sdp/prepare"
FINISH_PATH = "/api/terminal-sdp/finish"
# Mesma mensagem do `prepare` e do launcher (`%s` = módulos ausentes), para `init`/`--help` não acabarem em ModuleNotFoundError.
OUTDATED_MESSAGE = (
    "o ambiente Spark deste terminal foi criado antes do suporte a pipelines e não tem %s; "
    "reinstale a versão do Spark no painel (recrie o ambiente) e abra um novo terminal"
)

# Opções do spark-submit que o Notisbook não deixa o usuário trocar: o run roda no Spark local do Notisbook.
_FORBIDDEN_OPTIONS = {
    "--properties-file": "o Notisbook monta o arquivo de propriedades do run (catálogo, storage e rede em loopback)",
    "--master": "o spark-pipelines roda no Spark local do Notisbook; apontar para outro master não é aceito",
    "--remote": "o spark-pipelines roda no Spark Connect local do Notisbook; apontar para outro servidor não é aceito",
}
_CONF_OPTIONS = ("--conf", "-c")
_SECRET_KEY = re.compile(r"secret|password|passwd|token|credential", re.IGNORECASE)
# O provider S3A é nome de classe, não segredo: o `spark-defaults.conf` do runtime depende dele.
_PROVIDER_KEY = "fs.s3a.aws.credentials.provider"
_PROPERTIES = "spark.properties"
_S3A_FILE = "s3a.json"
# Chaves de credencial do `s3a_options`: só o endpoint e os ajustes de rede entram no properties.
_CREDENTIAL_SUFFIXES = ("access.key", "secret.key", "aws.credentials.provider")

_LAUNCHER_TEMPLATE = r'''"""Launcher do spark-pipelines gerado pelo Notisbook para esta sessão de terminal (não edite)."""
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import urllib.error
import urllib.request

BASE_URL = __BASE_URL__
TOKEN_FILE = __TOKEN_FILE__
REAL = __REAL__
PREPARE_PATH = __PREPARE_PATH__
FINISH_PATH = __FINISH_PATH__
REQUIRED_MODULES = __REQUIRED_MODULES__
OUTDATED = __OUTDATED__
NOISE = b"Ignoring non-Spark config property: notisbook.deploy.target"
SUBCOMMANDS = ("run", "dry-run", "init")
PIPELINE = ("run", "dry-run")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def say(text):
    sys.stderr.write("Notisbook: %s\n" % text)
    sys.stderr.flush()


def refuse(text):
    say("recusado: %s" % text)
    return 1


def missing_modules():
    """Módulos do extra SDP ausentes do env; `find_spec` só procura, não importa (o `ModuleNotFoundError` vem do import)."""
    return [name for name in REQUIRED_MODULES if importlib.util.find_spec(name) is None]


def needs_backend(args):
    if any(a in ("-h", "--help") for a in args):
        return False
    for a in args:
        if a in SUBCOMMANDS:
            return a in PIPELINE
    return False


def call(path, token, payload, timeout):
    request = urllib.request.Request(
        BASE_URL + path,
        data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with OPENER.open(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read() or b"{}")
        except ValueError:
            body = {}
        return exc.code, body


def message_of(body):
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict) and isinstance(detail.get("message"), str):
        return detail["message"]
    return "o backend do Notisbook recusou o pedido"


def pump(stream, out):
    """Repassa o stream do filho linha a linha, sem o aviso cosmético da chave `notisbook.deploy.target` (sai no stdout)."""
    for line in iter(stream.readline, b""):
        if NOISE not in line:
            out.write(line)
            out.flush()


def finish(token, run_id, code):
    try:
        call(FINISH_PATH, token, {"run_id": run_id, "exit_code": code}, 10)
    except (urllib.error.URLError, OSError, ValueError):
        pass


def execute(token, run, args):
    holder = {"proc": None}

    def forward(signum, _frame):
        proc = holder["proc"]
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signum)
            except OSError:
                pass

    # O tty já entrega o Ctrl-C ao grupo inteiro (filho incluso); aqui ele só não derruba o launcher antes da limpeza.
    signal.signal(signal.SIGINT, lambda *_: None)
    signal.signal(signal.SIGTERM, forward)
    signal.signal(signal.SIGHUP, forward)
    env = dict(os.environ)
    env["PYTHONPATH"] = run["site_dir"] + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["NOTISBOOK_SDP_S3A_FILE"] = run["s3a_file"]
    env["PYTHONUNBUFFERED"] = "1"  # stdout vira pipe (filtro): sem isso o Python seguraria as linhas até o fim do run
    code = 1
    try:
        proc = subprocess.Popen(
            [REAL, "--properties-file", run["properties"]] + args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        holder["proc"] = proc
        pumps = [
            threading.Thread(target=pump, args=(proc.stdout, sys.stdout.buffer), daemon=True),
            threading.Thread(target=pump, args=(proc.stderr, sys.stderr.buffer), daemon=True),
        ]
        for thread in pumps:
            thread.start()
        code = proc.wait()
        for thread in pumps:
            thread.join(5)
    except OSError as exc:
        say("não foi possível iniciar o spark-pipelines do ambiente (%s)" % type(exc).__name__)
        code = 127
    finally:
        finish(token, run["run_id"], code)
        shutil.rmtree(run["run_dir"], ignore_errors=True)
    return 128 - code if code < 0 else code


def main(args):
    missing = missing_modules()
    if missing:
        return refuse(OUTDATED % ", ".join(missing))
    if not needs_backend(args):
        os.execv(REAL, [REAL] + args)
    if os.environ.get("SPARK_REMOTE"):
        return refuse("a variável SPARK_REMOTE está definida no terminal e desviaria o run do Spark local do Notisbook; execute 'unset SPARK_REMOTE'")
    try:
        with open(TOKEN_FILE, encoding="utf-8") as handle:
            token = handle.read().strip()
    except OSError:
        return refuse("esta sessão de terminal perdeu o token do spark-pipelines; abra um novo terminal")
    try:
        status, body = call(PREPARE_PATH, token, {"cwd": os.getcwd(), "argv": args, "pid": os.getpid()}, 60)
    except (urllib.error.URLError, OSError, ValueError):
        return refuse("o backend do Notisbook não respondeu; 'spark-pipelines init' continua disponível sem ele")
    if status != 200:
        return refuse(message_of(body))
    return execute(token, body, args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''


class SdpRefused(Exception):
    """Pedido recusado ao shim; `message` (pt-BR) cita a causa e é própria para o usuário."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def render_launcher(base_url: str, token_file: Path, real_binary: Path) -> str:
    """Texto do launcher: stdlib apenas (roda no Python do env), com as constantes da sessão embutidas."""
    values = {
        "__BASE_URL__": base_url,
        "__TOKEN_FILE__": str(token_file),
        "__REAL__": str(real_binary),
        "__PREPARE_PATH__": PREPARE_PATH,
        "__FINISH_PATH__": FINISH_PATH,
        "__REQUIRED_MODULES__": tuple(SDP_REQUIRED_MODULES),
        "__OUTDATED__": OUTDATED_MESSAGE,
    }
    text = _LAUNCHER_TEMPLATE
    for placeholder, value in values.items():
        text = text.replace(placeholder, repr(value))
    return text


def _write_file(path: Path, content: str, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _grpc_port_busy() -> bool:
    try:
        with socket.create_connection((LOOPBACK, GRPC_PORT), timeout=0.5):
            return True
    except OSError:
        return False


@dataclass
class _SessionInfo:
    session_dir: Path
    conf_dir: str | None
    env_dir: Path


@dataclass
class _Run:
    run_id: str
    session_id: str
    run_dir: Path
    pid: int


class SdpRuns:
    """Estado do `spark-pipelines` dos terminais: token e pasta por sessão e o run ativo (um por vez, por causa da 15002).

    `prepare`/`finish`/`release` são síncronos e bloqueiam em disco: quem chama do event loop usa `to_thread`.
    """

    def __init__(self, home: Path, port: int, supervisor: Any | None) -> None:
        self._home = home
        self._port = port
        self._supervisor = supervisor
        self.tokens = SdpTokens()
        self._sessions: dict[str, _SessionInfo] = {}
        self._active: _Run | None = None
        self._lock = threading.Lock()

    def owns(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._sessions or self.tokens.has(session_id)

    def shell_extras(self, session_id: str, runtime: TerminalRuntime) -> ShellExtras:
        """Emite o token da sessão e devolve o acréscimo ao shell: pasta `sdp-bin/` com o shim, à frente do PATH."""
        token = self.tokens.issue(session_id)
        env_dir = runtime.env_dir
        assert env_dir is not None
        conf_dir = runtime.kernel_env.get("SPARK_CONF_DIR")

        def install(session: Path) -> Path:
            try:
                bin_dir = session / "sdp-bin"
                bin_dir.mkdir(mode=0o700)
                token_file = session / "sdp-token"
                _write_file(token_file, token, 0o600)
                launcher = session / "sdp_launcher.py"
                base_url = f"http://{LOOPBACK}:{self._port}"
                _write_file(launcher, render_launcher(base_url, token_file, env_dir / "bin" / "spark-pipelines"), 0o600)
                python = env_dir / "bin" / "python"
                _write_file(bin_dir / "spark-pipelines", f"#!/bin/sh\nexec {shlex.quote(str(python))} -I {shlex.quote(str(launcher))} \"$@\"\n", 0o700)
            except OSError as exc:
                raise TerminalEnvError(f"não foi possível instalar o spark-pipelines no terminal ({type(exc).__name__})") from exc
            with self._lock:
                self._sessions[session_id] = _SessionInfo(session, conf_dir, env_dir)
            return bin_dir

        return ShellExtras(install)

    def release(self, session_id: str) -> None:
        """Revoga o token, esquece a sessão e solta o run dela; a pasta de sessão é apagada por quem a criou."""
        self.tokens.revoke(session_id)
        with self._lock:
            self._sessions.pop(session_id, None)
            run = self._active if self._active is not None and self._active.session_id == session_id else None
            if run is not None:
                self._active = None
        if run is not None:
            shutil.rmtree(run.run_dir, ignore_errors=True)

    def finish(self, session_id: str, run_id: str) -> None:
        """Encerra o run (idempotente): apaga o `run_dir`, com a credencial, e libera a vez do próximo."""
        with self._lock:
            run = self._active
            if run is None or run.run_id != run_id or run.session_id != session_id:
                return
            self._active = None
        shutil.rmtree(run.run_dir, ignore_errors=True)

    def prepare(self, session_id: str, cwd: str, argv: list[str], pid: int) -> dict[str, str]:
        """Valida o pedido e monta o `run_dir`; levanta `SdpRefused` (pt-BR) em qualquer recusa. Nada é executado aqui."""
        args = _checked_args(argv, cwd)
        spec_path = _spec_path(args, Path(cwd))
        if spec_path is not None:
            _refuse_managed_spec(spec_path)
        info = self._session_or_refuse(session_id)
        # Checagens de I/O (módulos no disco, conexão na porta) fora do lock: `owns()` roda no caminho do PTY.
        missing = sdp_missing_modules(info.env_dir)
        if missing:
            raise SdpRefused(409, "sdp_env_outdated", OUTDATED_MESSAGE % ", ".join(missing))
        with self._lock:
            self._refuse_if_active()
        if _grpc_port_busy():
            raise SdpRefused(409, "sdp_port_busy", f"a porta {GRPC_PORT} do Spark Connect está em uso por outro processo; finalize-o e rode de novo")
        with self._lock:
            info = self._session_or_refuse(session_id, locked=True)
            self._refuse_if_active()
            run_dir = self._make_run_dir(info)
            run = _Run(uuid.uuid4().hex, session_id, run_dir, pid)
            self._active = run
        try:
            return self._write_run(run, info)
        except BaseException:
            self.finish(session_id, run.run_id)
            raise

    def _session_or_refuse(self, session_id: str, locked: bool = False) -> _SessionInfo:
        if locked:
            info = self._sessions.get(session_id)
        else:
            with self._lock:
                info = self._sessions.get(session_id)
        if info is None:
            raise SdpRefused(409, "sdp_session_gone", "esta sessão de terminal não está mais ativa; abra um novo terminal")
        return info

    def _refuse_if_active(self) -> None:
        """Chamar com o lock: solta o run morto e recusa se ainda há um ativo."""
        self._reclaim_stale()
        if self._active is not None:
            raise SdpRefused(
                409,
                "sdp_run_in_progress",
                f"já há um spark-pipelines em execução (a porta {GRPC_PORT} do Spark Connect é única); aguarde terminar ou interrompa-o",
            )

    def _reclaim_stale(self) -> None:
        """Solta o run cujo launcher morreu sem avisar (kill -9): o pid some, a vez e a pasta ficariam presas."""
        run = self._active
        if run is not None and not _pid_alive(run.pid):
            self._active = None
            shutil.rmtree(run.run_dir, ignore_errors=True)

    @staticmethod
    def _make_run_dir(info: _SessionInfo) -> Path:
        try:
            run_dir = Path(tempfile.mkdtemp(prefix="sdp-run-", dir=info.session_dir))
            run_dir.chmod(0o700)
            (run_dir / "site").mkdir(mode=0o700)
        except OSError as exc:
            raise SdpRefused(500, "sdp_run_dir", f"não foi possível criar a pasta temporária do run ({type(exc).__name__})") from exc
        return run_dir

    def _write_run(self, run: _Run, info: _SessionInfo) -> dict[str, str]:
        defaults = _read_defaults(info.conf_dir)
        try:
            conn = objectstore.resolve_from_app(self._home, self._supervisor)
        except ConfigInvalid:
            raise SdpRefused(409, "config_invalid", "a configuração manual do notislake está inválida; corrija ou remova-a no painel NOTISLAKE") from None
        except objectstore.Unavailable:
            raise SdpRefused(503, "notislake_unavailable", "o storage local do Notisbook não está em execução; aguarde ele iniciar e rode de novo") from None
        automatic = conn.source == "automatic"
        options = s3a_options(conn, docker=False, automatic=automatic)
        properties = run.run_dir / _PROPERTIES
        credentials = run.run_dir / _S3A_FILE
        try:
            _write_file(properties, _render_properties(defaults, options), 0o600)
            _write_file(credentials, json.dumps({"s3a": dict(options.items())}), 0o600)
            hook = build_sdp_sitecustomize(str(catalog_db_path(self._home)), s3a_scope(automatic=automatic))
            _write_file(run.run_dir / "site" / "sitecustomize.py", hook, 0o600)
        except OSError as exc:
            raise SdpRefused(500, "sdp_run_dir", f"não foi possível gravar os arquivos do run ({type(exc).__name__})") from exc
        log.info("sdp run %s preparado", run.run_id)
        return {
            "run_id": run.run_id,
            "run_dir": str(run.run_dir),
            "properties": str(properties),
            "s3a_file": str(credentials),
            "site_dir": str(run.run_dir / "site"),
        }


def _checked_args(argv: object, cwd: object) -> list[str]:
    """Valida o formato do pedido e recusa as opções que o Notisbook não deixa trocar (`--properties-file`, `--master`...)."""
    if (
        not isinstance(argv, list)
        or len(argv) > MAX_ARGS
        or not all(isinstance(a, str) and len(a) <= MAX_ARG_LENGTH and "\x00" not in a for a in argv)
        or not isinstance(cwd, str)
        or not os.path.isabs(cwd)
        or "\x00" in cwd
    ):
        raise SdpRefused(422, "sdp_bad_request", "pedido inválido do spark-pipelines")
    args: list[str] = list(argv)
    for index, arg in enumerate(args):
        name = arg.split("=", 1)[0] if arg.startswith("--") else arg
        if name in _FORBIDDEN_OPTIONS:
            raise SdpRefused(422, "sdp_forbidden_option", f"{name} não é aceito: {_FORBIDDEN_OPTIONS[name]}")
        conf = _conf_pair(args, index)
        if conf is not None and sdp_spec.managed_keys({"configuration": {conf: ""}}):
            raise SdpRefused(422, "sdp_managed_conf", f"a configuração '{conf}' é gerenciada pelo Notisbook e não pode ser trocada no comando")
    return args


def _conf_pair(args: list[str], index: int) -> str | None:
    """Chave de `--conf chave=valor` / `-c chave=valor` / `--conf=chave=valor` na posição `index`; senão `None`."""
    arg = args[index]
    if arg in _CONF_OPTIONS and index + 1 < len(args):
        return args[index + 1].split("=", 1)[0]
    for option in _CONF_OPTIONS:
        if option.startswith("--") and arg.startswith(option + "="):
            return arg[len(option) + 1 :].split("=", 1)[0]
    return None


def _spec_path(args: list[str], cwd: Path) -> Path | None:
    """Spec que o CLI usaria: `--spec` ou, sem ele, o nome convencional na pasta atual ou acima (como o CLI)."""
    for index, arg in enumerate(args):
        if arg == "--spec" and index + 1 < len(args):
            return cwd / args[index + 1]
        if arg.startswith("--spec="):
            return cwd / arg[len("--spec=") :]
    for folder in (cwd, *cwd.parents):
        for name in CONVENTIONAL_SPECS:
            if (folder / name).is_file():
                return folder / name
    return None


def _refuse_managed_spec(path: Path) -> None:
    """Recusa o spec que define em `configuration:` chaves que o Notisbook gerencia porque o Spark as rejeita ou quebraria o catálogo; outro defeito fica com o CLI."""
    try:
        spec = sdp_spec.load_spec(path)
    except sdp_spec.SpecError:
        return
    keys = sdp_spec.managed_keys(spec)
    if keys:
        raise SdpRefused(
            422,
            "sdp_managed_conf",
            f"o spec '{path.name}' define em 'configuration' chaves que o Notisbook gerencia ({', '.join(keys)}); "
            "remova-as: o Notisbook define o warehouse, os catálogos, o S3A e a conexão do Spark",
        )


def _is_plain_key(key: str) -> bool:
    return key.removeprefix("spark.hadoop.") == _PROVIDER_KEY or not _SECRET_KEY.search(key)


def _read_defaults(conf_dir: str | None) -> dict[str, str]:
    """Pares `chave valor` do `spark-defaults.conf` do env (a conf do runtime); sem chave de segredo, por segurança."""
    problem = "o ambiente Spark deste terminal não tem o spark-defaults.conf do Notisbook; reinstale a versão do Spark no painel"
    if not conf_dir:
        raise SdpRefused(409, "sdp_env_outdated", problem)
    try:
        text = (Path(conf_dir) / "spark-defaults.conf").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise SdpRefused(409, "sdp_env_outdated", problem) from None
    pairs: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and not parts[0].startswith("#") and _is_plain_key(parts[0]):
            pairs[parts[0]] = parts[1].strip()
    if not pairs:
        raise SdpRefused(409, "sdp_env_outdated", problem)
    return pairs


def _render_properties(defaults: dict[str, str], options: dict[str, str]) -> str:
    """`spark.properties` autocontido e SEM segredo: defaults do env + endpoint S3A + Spark Connect só em loopback.

    A credencial S3A (chaves e provider) não entra aqui: o hook a aplica tarde, a partir do JSON 0600 separado.
    """
    merged = dict(defaults)
    for key, value in options.items():
        if not key.endswith(_CREDENTIAL_SUFFIXES) and "\n" not in value and "\r" not in value:
            merged[f"spark.hadoop.{key}"] = value
    merged.update(
        {
            "spark.driver.bindAddress": LOOPBACK,
            "spark.driver.host": LOOPBACK,
            "spark.connect.grpc.binding.address": LOOPBACK,
            "spark.connect.grpc.binding.port": str(GRPC_PORT),
            "spark.ui.enabled": "false",
        }
    )
    return "".join(f"{key} {value}\n" for key, value in merged.items())
