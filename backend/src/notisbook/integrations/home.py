"""Layout das integrações no home: `<NOTISBOOK_HOME>/integrations/<key>/{Dockerfile,config.env,state.json,data/}`.

`sync` copia os ativos empacotados: o Dockerfile é do app (trocado só se o sha256 difere), o `config.env` é do
usuário (só criado se faltar) e `data/` só é criado, nunca tocado. `config.env` segue uma allowlist de chaves.
`state.json` guarda `enabled` com gravação atômica. Exit de `run_sync`: 0 ok, 1 falha de cópia, 2 home impossível, 130 interrompido.
"""

import hashlib
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ..config import default_home
from .catalog import INTEGRATIONS, KAFKA_CONTROLLER_PORT, Integration

INTEGRATIONS_DIR = "integrations"
DOCKERFILE = "Dockerfile"
CONFIG_ENV = "config.env"
STATE_FILE = "state.json"
DATA_DIR = "data"

DEFAULT_PORT = 9092
MIN_PORT = 1024
MAX_PORT = 65535

_ALLOWED_KEYS = ("PORT",)
_FORBIDDEN_CHARS = re.compile(r"[,\"\x00-\x1f\x7f]")
_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ConfigError(ValueError):
    """`config.env` inválido; `key` é a chave citada na mensagem (ou None para erro de leitura/sintaxe)."""

    def __init__(self, message: str, key: str | None = None) -> None:
        super().__init__(message)
        self.key = key


class MountRejected(ValueError):
    """A pasta `data/` não pode ser montada no container."""


@dataclass(frozen=True)
class IntegrationConfig:
    port: int = DEFAULT_PORT


@dataclass(frozen=True)
class IntegrationPaths:
    root: Path

    @property
    def dockerfile(self) -> Path:
        return self.root / DOCKERFILE

    @property
    def config_env(self) -> Path:
        return self.root / CONFIG_ENV

    @property
    def state(self) -> Path:
        return self.root / STATE_FILE

    @property
    def data(self) -> Path:
        return self.root / DATA_DIR


def paths(integration: Integration, home: Path | None = None) -> IntegrationPaths:
    """Caminhos da integração a partir do home (`default_home()` se omitido)."""
    base = default_home() if home is None else home
    return IntegrationPaths(base / INTEGRATIONS_DIR / integration.key)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _atomic_write(target: Path, content: bytes) -> None:
    """Grava via arquivo temporário na mesma pasta + `os.replace`; nunca deixa o destino pela metade."""
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def sync(home: Path | None = None) -> None:
    """Sincroniza todas as integrações do catálogo no home; idempotente. Levanta OSError em falha de I/O."""
    for integration in INTEGRATIONS:
        _sync_one(integration, home)


def _sync_one(integration: Integration, home: Path | None) -> None:
    target = paths(integration, home)
    target.root.mkdir(parents=True, exist_ok=True)
    packaged = (integration.assets_dir / DOCKERFILE).read_bytes()
    current = target.dockerfile
    if not current.is_file() or file_sha256(current) != hashlib.sha256(packaged).hexdigest():
        _atomic_write(current, packaged)
    if not os.path.lexists(target.config_env):
        try:
            with open(target.config_env, "xb") as handle:
                handle.write((integration.assets_dir / CONFIG_ENV).read_bytes())
        except FileExistsError:
            pass
    target.data.mkdir(exist_ok=True)


def parse_config(text: str) -> IntegrationConfig:
    """Interpreta o `config.env`: só `KEY=VALUE`, `#` e linhas vazias; só `PORT` (1024–65535). Levanta `ConfigError`."""
    values: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not _KEY_RE.fullmatch(key):
            raise ConfigError(f"{CONFIG_ENV}, linha {number}: esperado CHAVE=VALOR", None)
        if key not in _ALLOWED_KEYS:
            raise ConfigError(f"{CONFIG_ENV}: chave desconhecida '{key}' (aceitas: {', '.join(_ALLOWED_KEYS)})", key)
        if key in values:
            raise ConfigError(f"{CONFIG_ENV}: chave '{key}' repetida", key)
        values[key] = value.strip()
    return IntegrationConfig(port=_parse_port(values["PORT"]) if "PORT" in values else DEFAULT_PORT)


def _parse_port(value: str) -> int:
    if not (value.isascii() and value.isdigit()):
        raise ConfigError(f"{CONFIG_ENV}: PORT deve ser um inteiro entre {MIN_PORT} e {MAX_PORT} (recebido '{value}')", "PORT")
    port = int(value)
    if not MIN_PORT <= port <= MAX_PORT:
        raise ConfigError(f"{CONFIG_ENV}: PORT deve estar entre {MIN_PORT} e {MAX_PORT} (recebido {port})", "PORT")
    if port == KAFKA_CONTROLLER_PORT:
        raise ConfigError(f"{CONFIG_ENV}: PORT {port} é reservada ao listener CONTROLLER do Kafka; use outra porta", "PORT")
    return port


def load_config(integration: Integration, home: Path | None = None) -> IntegrationConfig:
    """Lê e valida o `config.env` da integração; arquivo ausente vale o padrão."""
    path = paths(integration, home).config_env
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return IntegrationConfig()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"não foi possível ler {path} ({getattr(exc, 'strerror', None) or exc})") from exc
    return parse_config(text)


def read_enabled(integration: Integration, home: Path | None = None) -> bool:
    """`enabled` do `state.json`; ausente ou ilegível vale False."""
    try:
        data = json.loads(paths(integration, home).state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("enabled") is True


def write_enabled(integration: Integration, enabled: bool, home: Path | None = None) -> None:
    """Grava `enabled` no `state.json` de forma atômica (o chamador segura o lock da integração)."""
    target = paths(integration, home)
    target.root.mkdir(parents=True, exist_ok=True)
    _atomic_write(target.state, (json.dumps({"enabled": enabled}, indent=2) + "\n").encode("utf-8"))


def _within(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def validate_data_mount(integration: Integration, home: Path | None = None) -> Path:
    """Caminho resolvido de `data/` se for exatamente `<home>/integrations/<key>/data`; levanta `MountRejected`.

    Recusa symlink, pasta fora do `$HOME` e vírgula/aspas/controle (o `--mount` é CSV). Não usa `check_mount`,
    que recusa o home de dados por desenho (proteção do runtime Glue). I/O bloqueante.
    """
    data = paths(integration, home).data
    if _FORBIDDEN_CHARS.search(str(data)):
        raise MountRejected("O caminho não pode conter vírgula, aspas ou caracteres de controle")
    if data.is_symlink():
        raise MountRejected(f"{data} não pode ser um link simbólico")
    try:
        resolved = data.resolve(strict=True)
    except FileNotFoundError as exc:
        raise MountRejected(f"Pasta não encontrada: {data}") from exc
    except (OSError, RuntimeError) as exc:
        raise MountRejected(f"Caminho inválido: {data}") from exc
    if not resolved.is_dir():
        raise MountRejected(f"{data} não é uma pasta")
    base = default_home() if home is None else home
    expected = base.resolve() / INTEGRATIONS_DIR / integration.key / DATA_DIR
    if resolved != expected:
        raise MountRejected(f"{data} deve ser exatamente {expected} (sem links simbólicos no caminho)")
    if _FORBIDDEN_CHARS.search(str(resolved)):
        raise MountRejected("O caminho não pode conter vírgula, aspas ou caracteres de controle")
    if not _within(resolved, Path.home().resolve()):
        raise MountRejected("Deve ficar dentro da pasta pessoal (o Docker só compartilha o $HOME)")
    return resolved


def run_sync() -> int:
    """`notisbook --sync-integrations`: sincroniza e termina; devolve o exit code (ver o docstring do módulo)."""
    home = default_home()
    try:
        home.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Notisbook: cannot prepare the data folder {home} ({exc.strerror or exc}).", file=sys.stderr)
        return 2
    try:
        sync(home)
    except OSError as exc:
        print(f"Notisbook: could not sync the integrations in {home} ({exc.strerror or exc}).", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Notisbook: interrupted; the integrations folder may be incomplete.", file=sys.stderr)
        return 130
    return 0
