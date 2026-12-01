"""Seleção da engine Docker (Docker Desktop ou Colima) sem tocar no contexto global do operador.

Ordem: override `NOTISBOOK_DOCKER_ENGINE` > `DOCKER_HOST`/`DOCKER_CONTEXT` explícitos > Desktop > Colima.
O contexto ativo do operador não conta como escolha. A engine é propagada só por `DOCKER_HOST` no env
do subprocess (que vence `DOCKER_CONTEXT` e o config); `DOCKER_CONTEXT` é removido desse env.
Nova engine (ex.: Podman) entra como mais um `_Candidate` em `_AUTO_CANDIDATES`.
"""

import logging
import os
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from . import cli

logger = logging.getLogger(__name__)

OVERRIDE_VAR = "NOTISBOOK_DOCKER_ENGINE"
PROBE_TIMEOUT_S = 3.0
DEFAULT_TTL_S = 8.0
DESKTOP_OS_NAME = "Docker Desktop"
LIMA_ALIAS_HOST_GATEWAY = "host.lima.internal:host-gateway"
UNAVAILABLE_HOST = "unix:///var/empty/notisbook-no-docker-engine.sock"

EngineId = Literal["desktop", "colima", "other"]
EngineSource = Literal["auto", "env", "override"]
HostNetStatus = Literal["ok", "disabled", "unknown"]

HOST_NET_HINT = (
    "Docker Desktop sem rede host: ative Settings › Resources › Network › Enable host networking "
    "(Docker Desktop 4.34+), clique em Apply and restart e tente de novo."
)
HOST_NET_EXEC_TIMEOUT_S = 10.0
_PROBE_UNREACHABLE = 10
_PROBE_FOREIGN = 11
# Roda dentro do container: conecta em 127.0.0.1:<porta> (2 s) e confere o marcador `X-Notisbook` do backend.
_PROBE_CODE = (
    "import http.client as h,sys\n"
    "try:\n"
    " c=h.HTTPConnection('127.0.0.1',int(sys.argv[1]),timeout=2);c.request('GET','/api/health')\n"
    " ok=c.getresponse().getheader('X-Notisbook') is not None\n"
    "except OSError:\n"
    f" sys.exit({_PROBE_UNREACHABLE})\n"
    f"sys.exit(0 if ok else {_PROBE_FOREIGN})\n"
)


class EngineConfigError(ValueError):
    """Configuração inválida da seleção de engine (ex.: valor de NOTISBOOK_DOCKER_ENGINE)."""


@dataclass(frozen=True)
class Engine:
    id: EngineId
    label: str
    docker_host: str
    extra_hosts: tuple[str, ...]
    probe_host_net: bool
    source: EngineSource


@dataclass(frozen=True)
class _Candidate:
    id: Literal["desktop", "colima"]
    label: str
    socket: Callable[[Mapping[str, str]], Path]
    extra_hosts: tuple[str, ...]
    probe_host_net: bool
    # Confirma, pelo `.OperatingSystem` do `docker info`, que o socket é mesmo desta engine.
    confirms: Callable[[str], bool]


def _desktop_socket(_environ: Mapping[str, str]) -> Path:
    return Path.home() / ".docker" / "run" / "docker.sock"


def _colima_socket(environ: Mapping[str, str]) -> Path:
    base = environ.get("COLIMA_HOME") or str(Path.home() / ".colima")
    return Path(base) / "default" / "docker.sock"


_DESKTOP = _Candidate(
    "desktop", "Docker Desktop", _desktop_socket, (LIMA_ALIAS_HOST_GATEWAY,), True,
    lambda os_name: os_name == DESKTOP_OS_NAME,
)
_COLIMA = _Candidate("colima", "Colima", _colima_socket, (), False, lambda _os_name: True)
_AUTO_CANDIDATES = (_DESKTOP, _COLIMA)
_BY_ID = {c.id: c for c in _AUTO_CANDIDATES}


def env_for(engine: Engine | None, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Cópia do ambiente com `DOCKER_HOST` da engine e sem `DOCKER_CONTEXT`; sem engine, aponta para um socket inexistente."""
    env = dict(os.environ if base is None else base)
    env.pop("DOCKER_CONTEXT", None)
    env["DOCKER_HOST"] = engine.docker_host if engine is not None else UNAVAILABLE_HOST
    return env


@contextmanager
def use_engine(engine: Engine) -> Iterator[None]:
    """Dentro do bloco (e nas threads dele), todo `cli.run/stream` vai para `engine`, não para a resolvida."""
    with cli.env_override(env_for(engine)):
        yield


class HostNetProbe:
    """Sonda de `--network host` do Docker Desktop: o container alcança o 127.0.0.1 do Mac?

    Só o resultado positivo é cacheado, para uma engine por vez; o negativo é sempre refeito.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ok_host: str | None = None

    def cached_ok(self, engine: Engine) -> bool:
        with self._lock:
            return self._ok_host == engine.docker_host

    def invalidate(self) -> None:
        with self._lock:
            self._ok_host = None

    def check(self, engine: Engine, container: str, port: int, *, use_cache: bool = True) -> HostNetStatus:
        """Bloqueante. `unknown` quando a sonda não conclui (container parado, daemon fora): não é evidência de rede desligada."""
        if not engine.probe_host_net:
            return "unknown"
        if use_cache and self.cached_ok(engine):
            return "ok"
        try:
            result = cli.run(
                ["exec", container, "python3", "-c", _PROBE_CODE, str(port)],
                timeout=HOST_NET_EXEC_TIMEOUT_S,
                env=env_for(engine),
            )
        except cli.DockerError as exc:
            logger.info("Sonda de host networking não concluiu: %s", exc)
            return "unknown"
        if result.returncode == 0:
            with self._lock:
                self._ok_host = engine.docker_host
            return "ok"
        with self._lock:
            if self._ok_host == engine.docker_host:
                self._ok_host = None
        if result.returncode in (_PROBE_UNREACHABLE, _PROBE_FOREIGN):
            return "disabled"
        logger.info("Sonda de host networking sem resultado (código %s)", result.returncode)
        return "unknown"


def _probe_os(docker_host: str, base: Mapping[str, str]) -> str | None:
    """`.OperatingSystem` do daemon em `docker_host`, ou None se não responde no prazo."""
    env = env_for(Engine("other", "", docker_host, (), False, "auto"), base)
    try:
        result = cli.run(
            ["info", "--format", "{{.OperatingSystem}}"], timeout=PROBE_TIMEOUT_S, env=env
        )
    except cli.DockerError as exc:
        logger.info("Sonda da engine Docker falhou: %s", exc)
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _context_host(name: str, base: Mapping[str, str]) -> str | None:
    env = dict(base)
    env.pop("DOCKER_HOST", None)
    env.pop("DOCKER_CONTEXT", None)
    try:
        result = cli.run(
            ["context", "inspect", name, "--format", "{{.Endpoints.docker.Host}}"],
            timeout=PROBE_TIMEOUT_S,
            env=env,
        )
    except cli.DockerError as exc:
        logger.warning("Contexto Docker explícito não resolvido: %s", exc)
        return None
    host = result.stdout.strip()
    return host if result.returncode == 0 and host else None


class EngineResolver:
    """Resolve a engine com cache de TTL curto e fixação enquanto houver sessão/job usando-a."""

    def __init__(
        self,
        ttl_s: float = DEFAULT_TTL_S,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_s = ttl_s
        self._environ = environ
        self._clock = clock
        self._lock = threading.RLock()
        self._engine: Engine | None = None
        self._resolved_at: float | None = None
        self._pins = 0
        self._override_id()

    def _env(self) -> Mapping[str, str]:
        return os.environ if self._environ is None else self._environ

    def _override_id(self) -> str | None:
        raw = self._env().get(OVERRIDE_VAR, "").strip().lower()
        if not raw:
            return None
        if raw not in _BY_ID:
            raise EngineConfigError(
                f"{OVERRIDE_VAR}={raw!r} é inválido; use 'desktop' ou 'colima'"
            )
        return raw

    def current(self) -> Engine | None:
        """Última engine resolvida, sem sondar."""
        with self._lock:
            return self._engine

    def pin(self) -> None:
        with self._lock:
            self._pins += 1

    def unpin(self) -> None:
        with self._lock:
            self._pins = max(0, self._pins - 1)

    @contextmanager
    def pinned(self) -> Iterator[None]:
        self.pin()
        try:
            yield
        finally:
            self.unpin()

    def resolve(self, *, force: bool = False) -> Engine | None:
        """Engine atual (None = indisponível); re-sonda só com TTL vencido e nada fixado, ou se a fixada caiu."""
        with self._lock:
            fresh = (
                self._resolved_at is not None
                and self._clock() - self._resolved_at < self._ttl_s
            )
            if not force and fresh:
                return self._engine
            if not force and self._pins > 0 and self._engine is not None:
                if _probe_os(self._engine.docker_host, self._env()) is not None:
                    self._resolved_at = self._clock()
                    return self._engine
                logger.warning("Engine Docker fixada indisponível; re-resolvendo")
            self._engine = self._resolve_uncached()
            self._resolved_at = self._clock()
            return self._engine

    def survey(self) -> tuple[list[Engine], list[str]]:
        """Engines conhecidas que respondem agora e os rótulos das conhecidas que não respondem. Bloqueante.

        Ignora o override: serve a ações não destrutivas (parar) e ao inventário do uninstall, que olham todas.
        """
        reachable: list[Engine] = []
        down: list[str] = []
        for candidate in _AUTO_CANDIDATES:
            if (engine := self._from_candidate(candidate, "auto")) is not None:
                reachable.append(engine)
            else:
                down.append(candidate.label)
        selected = self.resolve()
        if selected is not None and selected.id != "other" and all(e.docker_host != selected.docker_host for e in reachable):
            reachable.append(selected)
            down = [label for label in down if label != selected.label]
        return reachable, down

    def reachable_engines(self) -> list[Engine]:
        return self.survey()[0]

    def _resolve_uncached(self) -> Engine | None:
        environ = self._env()
        override = self._override_id()
        if override is not None:
            return self._from_candidate(_BY_ID[override], "override")
        host = environ.get("DOCKER_HOST", "").strip()
        if not host and (context := environ.get("DOCKER_CONTEXT", "").strip()):
            host = _context_host(context, environ) or ""
            if not host:
                return None
        if host:
            return self._classify_explicit(host)
        for candidate in _AUTO_CANDIDATES:
            if (engine := self._from_candidate(candidate, "auto")) is not None:
                return engine
        return None

    def _from_candidate(self, candidate: _Candidate, source: EngineSource) -> Engine | None:
        sock = candidate.socket(self._env())
        if not sock.exists():
            return None
        host = f"unix://{sock}"
        os_name = _probe_os(host, self._env())
        if os_name is None or not candidate.confirms(os_name):
            return None
        return Engine(
            candidate.id, candidate.label, host, candidate.extra_hosts, candidate.probe_host_net, source
        )

    def _classify_explicit(self, host: str) -> Engine | None:
        environ = self._env()
        os_name = _probe_os(host, environ)
        if os_name is None:
            logger.warning("Endpoint Docker explícito não responde")
            return None
        if os_name == DESKTOP_OS_NAME:
            c = _DESKTOP
        elif host == f"unix://{_COLIMA.socket(environ)}":
            c = _COLIMA
        else:
            return Engine("other", "Outra engine Docker", host, (), False, "env")
        return Engine(c.id, c.label, host, c.extra_hosts, c.probe_host_net, "env")


def standalone_resolver() -> EngineResolver:
    """Resolver para processos sem o app (uninstall, fallback de shutdown); um override inválido não os impede."""
    environ = {k: v for k, v in os.environ.items() if k != OVERRIDE_VAR}
    return EngineResolver(environ=environ)
