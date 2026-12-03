"""Ambiente do shell do terminal para os runtimes locais (Spark/DuckDB) e o descritor `TerminalRuntime`.

O env do runtime em evidência precisa vencer o rc do usuário (pyenv, conda, brew, path_helper reescrevem
PATH). Por isso o shell sobe como shell de login do usuário e a ativação roda DEPOIS do rc: no zsh pelo
fim do `.zlogin` de um ZDOTDIR temporário; no bash pelo fim de um `--rcfile`. Valores vão fixos nos
scripts (nunca em variáveis que o rc possa alterar).
"""

from __future__ import annotations

import os
import pwd
import re
import shlex
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..maintenance.toolenv import find_uv
from ..runtimes.docker import catalog as docker_catalog

RuntimeKind = Literal["spark", "duckdb", "glue"]

# Variáveis do backend que, se herdadas, fariam o shell resolver outro Python/Spark que o do runtime.
SCRUBBED_ENV = (
    "SPARK_HOME",
    "SPARK_CONF_DIR",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONEXECUTABLE",
    "__PYVENV_LAUNCHER__",
    "PYSPARK_PYTHON",
    "PYSPARK_DRIVER_PYTHON",
    "PYSPARK_SUBMIT_ARGS",
    "VIRTUAL_ENV",
    "VIRTUAL_ENV_PROMPT",
    "NOTISBOOK_RUNTIME_PORT",
    "NOTISBOOK_ORIG_ZDOTDIR",
)
DEFAULT_TERM = "xterm-256color"
SESSION_DIR_PREFIX = "notisbook-term-"
_SUPPORTED_SHELLS = ("zsh", "bash")
_SAFE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,40}")
# O terminal define estas pelo próprio ativador; o kernel.json não as sobrescreve.
_RESERVED_ENV = frozenset({"PATH", "SPARK_HOME", "PYTHONHOME", "VIRTUAL_ENV"})
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ENV_DIR_VERSION = re.compile(r"(?:spark|duckdb)-(\d+(?:\.\d+)*)")
# `spark-pipelines` (SDP) só existe a partir do Spark 4.1, sem teto.
SDP_MIN_VERSION = (4, 1)
_NUMERIC_VERSION = re.compile(r"(\d+)\.(\d+)(?:\.\d+)*")
# Módulos que o extra `pyspark[pipelines]` traz e o CLI importa; env criado antes do extra não os tem.
SDP_REQUIRED_MODULES = ("yaml", "grpc")


class TerminalEnvError(RuntimeError):
    """Não foi possível montar o ambiente do terminal (sem shell suportado, diretório de sessão, etc.)."""


@dataclass(frozen=True)
class TerminalRuntime:
    """Runtime em evidência para o terminal: de onde vêm o env, a versão e o rótulo do prompt."""

    kind: RuntimeKind
    kernel_name: str
    version: str
    env_dir: Path | None = None
    kernel_env: Mapping[str, str] = field(default_factory=dict)
    docker: docker_catalog.DockerRuntime | None = None

    @property
    def label(self) -> str:
        """`spark-4.1.4`, `duckdb-2.0.1` ou `glue-6.0`: o prefixo do prompt, entre parênteses."""
        return f"{self.kind}-{self.version}"


def sdp_supported(runtime: TerminalRuntime) -> bool:
    """Runtime Spark local numa versão com `spark-pipelines` (>= 4.1, comparada numericamente: 4.2 e 5.x incluídos)."""
    if runtime.kind != "spark" or runtime.env_dir is None:
        return False
    match = _NUMERIC_VERSION.fullmatch(runtime.version)
    return match is not None and (int(match.group(1)), int(match.group(2))) >= SDP_MIN_VERSION


def sdp_missing_modules(env_dir: Path) -> list[str]:
    """Módulos de `SDP_REQUIRED_MODULES` ausentes do site-packages do env (só olha o disco; não importa nada)."""
    sites = [*(env_dir / "lib").glob("python3*/site-packages"), env_dir / "Lib" / "site-packages"]

    def present(module: str) -> bool:
        return any((site / module).is_dir() or (site / f"{module}.py").is_file() for site in sites)

    return [module for module in SDP_REQUIRED_MODULES if not present(module)]


@dataclass(frozen=True)
class ShellExtras:
    """Acréscimo ao shell do runtime: `install(session)` grava arquivos na pasta de sessão e devolve a pasta de `bin/`
    que passa à frente do PATH (o shim do `spark-pipelines`)."""

    install: Callable[[Path], Path]


def _safe_version(version: object) -> str:
    text = str(version or "")
    return text if _SAFE_LABEL.fullmatch(text) else "unknown"


def runtime_for_docker(runtime: docker_catalog.DockerRuntime) -> TerminalRuntime:
    """Runtime Docker (Glue): a versão é a tag da imagem (`notisbook/glue:6.0`)."""
    return TerminalRuntime(
        kind="glue",
        kernel_name=runtime.kernel_name,
        version=_safe_version(runtime.image.rpartition(":")[2]),
        docker=runtime,
    )


def runtime_from_kernelspec(
    kernel_name: str,
    kind: Literal["spark", "duckdb"],
    argv: list[str],
    env: Mapping[str, str] | None,
    metadata: Mapping[str, Any] | None,
) -> TerminalRuntime:
    """Runtime local a partir do kernel.json: `argv[0]` é `<env>/bin/python`; `env` é o `env` do kernelspec."""
    env_dir = Path(os.path.abspath(argv[0])).parent.parent
    meta = metadata or {}
    entry = meta.get("notisbook") if kind == "spark" else meta.get("notisbook_duckdb")
    version = entry.get("version") if isinstance(entry, Mapping) else None
    if not version and (match := _ENV_DIR_VERSION.match(env_dir.name)):
        version = match.group(1)
    clean_env = {
        k: v for k, v in (env or {}).items() if isinstance(v, str) and _ENV_NAME.fullmatch(k) and k not in _RESERVED_ENV
    }
    return TerminalRuntime(
        kind=kind,
        kernel_name=kernel_name,
        version=_safe_version(version),
        env_dir=env_dir,
        kernel_env=clean_env,
    )


def _backend_bins() -> set[str]:
    """`bin/` do venv do backend (vazio fora de um venv, onde o `bin/` do Python pode ser o do sistema)."""
    if sys.prefix == sys.base_prefix:
        return set()
    bin_dir = os.path.join(sys.prefix, "bin")
    return {os.path.normpath(bin_dir), os.path.realpath(bin_dir)}


def scrubbed_base_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Cópia do env sem `SCRUBBED_ENV` e com o PATH sem o `bin/` do venv do backend; fixa TERM e locale UTF-8."""
    source = os.environ if base_env is None else base_env
    env = {k: v for k, v in source.items() if k not in SCRUBBED_ENV}
    bins = _backend_bins()
    if bins and "PATH" in env:
        kept = [p for p in env["PATH"].split(os.pathsep) if p and os.path.normpath(p) not in bins and os.path.realpath(p) not in bins]
        env["PATH"] = os.pathsep.join(kept)
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    env["TERM"] = DEFAULT_TERM
    env.setdefault("COLORTERM", "truecolor")
    if not (env.get("LC_ALL") or env.get("LANG")):
        env["LANG"] = "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"
    return env


def _pick_shell(env: Mapping[str, str]) -> tuple[str, str]:
    """Caminho e nome (`zsh`/`bash`) do shell: `$SHELL`, o do passwd, depois zsh e bash; fish & cia. caem no padrão."""
    candidates = [env.get("SHELL", "")]
    try:
        candidates.append(pwd.getpwuid(os.getuid()).pw_shell)
    except KeyError:
        pass
    candidates += [shutil.which("zsh", path=env.get("PATH")) or "", "/bin/zsh", shutil.which("bash", path=env.get("PATH")) or "", "/bin/bash"]
    for path in candidates:
        name = os.path.basename(path)
        if name in _SUPPORTED_SHELLS and os.path.isabs(path) and os.access(path, os.X_OK):
            return path, name
    raise TerminalEnvError("nenhum shell suportado (zsh ou bash) encontrado")


def _activation_script(runtime: TerminalRuntime, uv: str | None, shim_dir: Path | None = None) -> str:
    """Script `sh` (serve a zsh e bash) que torna o env do runtime o vencedor; roda depois do rc do usuário.

    `shim_dir` (só com `spark-pipelines` dentro) fica à frente do `bin/` do env.
    """
    env_dir = runtime.env_dir
    if env_dir is None:
        raise TerminalEnvError("runtime sem ambiente local")
    q = shlex.quote
    path_front = [str(env_dir / "bin")]
    if shim_dir is not None:
        path_front.insert(0, str(shim_dir))
    if java_home := runtime.kernel_env.get("JAVA_HOME"):
        path_front.append(os.path.join(java_home, "bin"))
    lines = [
        "# Gerado pelo Notisbook: ativa o runtime depois do rc do usuário.",
        "unalias python python3 pip pip3 2>/dev/null",
        "unset SPARK_HOME PYTHONHOME",
        f"export VIRTUAL_ENV={q(str(env_dir))}",
    ]
    lines += [f"export {key}={q(value)}" for key, value in sorted(runtime.kernel_env.items())]
    lines += [
        f"PATH={q(os.pathsep.join(path_front))}:\"$PATH\"",
        "export PATH",
        "hash -r 2>/dev/null",
    ]
    if not (env_dir / "bin" / "pip").exists():
        # Envs criados com `uv venv` não trazem pip: o `pip` do PATH seria de outro Python.
        if uv is not None:
            lines.append(f'pip() {{ {q(uv)} pip "$@"; }}')
        else:
            lines.append("pip() { echo 'pip indisponível: o env não tem pip e o uv não foi encontrado' >&2; return 127; }")
        lines.append('pip3() { pip "$@"; }')
    return "\n".join(lines) + "\n"


def _zsh_forward(session: Path, name: str, before: str = "") -> str:
    """Cabeçalho de um arquivo ZDOTDIR: executa o `name` original e devolve o ZDOTDIR a esta pasta.

    `before` roda depois de apontar o ZDOTDIR ao do usuário e antes de carregar o arquivo dele.
    """
    q = shlex.quote
    return (
        "# Gerado pelo Notisbook: encaminha ao arquivo do usuário e mantém o ZDOTDIR aqui até o fim do .zlogin.\n"
        "__nb_orig=${NOTISBOOK_ORIG_ZDOTDIR:-$HOME}\n"
        "ZDOTDIR=$__nb_orig\n"
        f"{before}"
        f"[[ -r $__nb_orig/{name} ]] && source $__nb_orig/{name}\n"
        "NOTISBOOK_ORIG_ZDOTDIR=${ZDOTDIR:-$HOME}\n"
        f"ZDOTDIR={q(str(session))}\n"
    )


def _zsh_files(session: Path, runtime: TerminalRuntime) -> dict[str, str]:
    q = shlex.quote
    prefix = f"({runtime.label}) "
    # O /etc/zshrc do macOS fixa HISTFILE sob o ZDOTDIR corrente (esta pasta temporária): devolve ao do usuário.
    history = f"[[ $HISTFILE == {q(str(session))}/* ]] && HISTFILE=$__nb_orig/.zsh_history\n"
    zshrc = _zsh_forward(session, ".zshrc", before=history)
    zlogin = (
        _zsh_forward(session, ".zlogin")
        + f". {q(str(session / 'activate.sh'))}\n"
        + f"__nb_pfx={q(prefix)}\n"
        + 'PROMPT="$__nb_pfx$PROMPT"\n'
        # Temas que remontam o PROMPT a cada comando (p10k, starship) perderiam o prefixo.
        + '__nb_prompt() { [[ $PROMPT == "$__nb_pfx"* ]] || PROMPT="$__nb_pfx$PROMPT" }\n'
        + "precmd_functions+=(__nb_prompt)\n"
        + 'if [[ $NOTISBOOK_ORIG_ZDOTDIR != $HOME ]]; then export ZDOTDIR=$NOTISBOOK_ORIG_ZDOTDIR; else unset ZDOTDIR; fi\n'
        + "unset NOTISBOOK_ORIG_ZDOTDIR __nb_orig\n"
    )
    return {
        ".zshenv": _zsh_forward(session, ".zshenv"),
        ".zprofile": _zsh_forward(session, ".zprofile"),
        ".zshrc": zshrc,
        ".zlogin": zlogin,
    }


def _bash_rcfile(session: Path, runtime: TerminalRuntime) -> str:
    """rc do `bash --rcfile`: reproduz um shell de login (a opção ignora os arquivos padrão) e ativa por último."""
    q = shlex.quote
    return (
        "# Gerado pelo Notisbook: shell de login do usuário e, por último, o runtime.\n"
        "[ -r /etc/profile ] && . /etc/profile\n"
        "__nb_profile=\n"
        'for __nb_f in "$HOME/.bash_profile" "$HOME/.bash_login" "$HOME/.profile"; do\n'
        '  if [ -r "$__nb_f" ]; then __nb_profile=$__nb_f; . "$__nb_f"; break; fi\n'
        "done\n"
        # O profile típico já carrega o ~/.bashrc; só o carregamos aqui quando ele não o faz.
        'if [ -r "$HOME/.bashrc" ] && { [ -z "$__nb_profile" ] || ! grep -q bashrc "$__nb_profile" 2>/dev/null; }; then . "$HOME/.bashrc"; fi\n'
        f". {q(str(session / 'activate.sh'))}\n"
        f'PS1={q(f"({runtime.label}) ")}"$PS1"\n'
        "unset __nb_f __nb_profile\n"
    )


def _write_private(path: Path, content: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    path.chmod(0o600)


@dataclass
class LocalShell:
    """Shell local pronto para `PtyProcess.spawn(argv, cwd=cwd, env=env)`; `cleanup()` apaga o diretório de sessão."""

    argv: list[str]
    env: dict[str, str]
    cwd: Path
    session_dir: Path | None
    shell: str

    def cleanup(self) -> None:
        if self.session_dir is not None:
            shutil.rmtree(self.session_dir, ignore_errors=True)


def prepare_plain_shell(cwd: Path, *, base_env: Mapping[str, str] | None = None) -> LocalShell:
    """Shell de login do usuário em `cwd`, sem runtime: nada de venv do backend, `SPARK_HOME` ou prefixo no prompt.

    Não cria diretório de sessão nem arquivos de rc temporários; o rc do usuário roda como em qualquer terminal.
    Levanta `TerminalEnvError` se faltar shell suportado.
    """
    env = scrubbed_base_env(base_env)
    shell, _name = _pick_shell(env)
    env["SHELL"] = shell
    return LocalShell(argv=[shell, "-l", "-i"], env=env, cwd=cwd, session_dir=None, shell=shell)


def prepare_local_shell(
    runtime: TerminalRuntime,
    cwd: Path,
    *,
    base_env: Mapping[str, str] | None = None,
    session_parent: Path | None = None,
    extras: ShellExtras | None = None,
) -> LocalShell:
    """Monta o shell de login do usuário (zsh ou bash) com o env de `runtime` ativado depois do rc.

    Com `extras`, a pasta de `bin/` que ele instala fica à frente do PATH do env.
    Levanta `TerminalEnvError` se faltar shell suportado ou o diretório de sessão (modo 700, arquivos 600) não for criado.
    """
    if runtime.env_dir is None:
        raise TerminalEnvError("runtime sem ambiente local")
    source = os.environ if base_env is None else base_env
    env = scrubbed_base_env(source)
    shell, name = _pick_shell(env)
    env["SHELL"] = shell
    try:
        session = Path(tempfile.mkdtemp(prefix=SESSION_DIR_PREFIX, dir=session_parent))
    except OSError as exc:
        raise TerminalEnvError(f"diretório de sessão do terminal indisponível ({type(exc).__name__})") from exc
    try:
        session.chmod(0o700)
        shim_dir = extras.install(session) if extras is not None else None
        _write_private(session / "activate.sh", _activation_script(runtime, find_uv(), shim_dir))
        if name == "zsh":
            for filename, content in _zsh_files(session, runtime).items():
                _write_private(session / filename, content)
            env["ZDOTDIR"] = str(session)
            env["NOTISBOOK_ORIG_ZDOTDIR"] = source.get("ZDOTDIR", "")
            argv = [shell, "-l", "-i"]
        else:
            _write_private(session / "bashrc", _bash_rcfile(session, runtime))
            argv = [shell, "--rcfile", str(session / "bashrc"), "-i"]
    except BaseException:
        shutil.rmtree(session, ignore_errors=True)
        raise
    # Defesa em profundidade: o rc roda sobre um env que já é o do runtime.
    env["VIRTUAL_ENV"] = str(runtime.env_dir)
    env.update(runtime.kernel_env)
    front = [str(runtime.env_dir / "bin")]
    if shim_dir is not None:
        front.insert(0, str(shim_dir))
    if java_home := runtime.kernel_env.get("JAVA_HOME"):
        front.append(os.path.join(java_home, "bin"))
    env["PATH"] = os.pathsep.join([*front, env["PATH"]])
    return LocalShell(argv=argv, env=env, cwd=cwd, session_dir=session, shell=shell)
