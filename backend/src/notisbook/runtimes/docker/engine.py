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
from dataclasses import dataclass, field, replace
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


def _colima_base(environ: Mapping[str, str]) -> Path:
    return Path(environ.get("COLIMA_HOME") or Path.home() / ".colima")


def _colima_socket(environ: Mapping[str, str]) -> Path:
    return _colima_base(environ) / "default" / "docker.sock"


def is_colima_socket(host: str, environ: Mapping[str, str] | None = None) -> bool:
    """`unix://<COLIMA_HOME ou ~/.colima>/<qualquer perfil>/docker.sock`; perfis nomeados só chegam por DOCKER_HOST/DOCKER_CONTEXT."""
    prefix = "unix://"
    if not host.startswith(prefix):
        return False
    path = Path(host[len(prefix):])
    base = _colima_base(os.environ if environ is None else environ)
    return path.name == "docker.sock" and path.parent.parent == base


_DESKTOP = _Candidate(
    "desktop", "Docker Desktop", _desktop_socket, (LIMA_ALIAS_HOST_GATEWAY,), True,
    lambda os_name: os_name == DESKTOP_OS_NAME,
)
_COLIMA = _Candidate("colima", "Colima", _colima_socket, (), False, lambda _os_name: True)
_AUTO_CANDIDATES = (_DESKTOP, _COLIMA)
_BY_ID = {c.id: c for c in _AUTO_CANDIDATES}


def engine_label(engine_id: str) -> str:
    """Nome de exibição da engine (ex.: `desktop` -> "Docker Desktop"); id desconhecido volta como veio."""
    candidate = _BY_ID.get(engine_id)
    return candidate.label if candidate is not None else engine_id


def _socket_key(host: str) -> str:
    """Chave de comparação de endpoints: socket unix pelo caminho resolvido (links apontam para o mesmo daemon)."""
    prefix = "unix://"
    if not host.startswith(prefix):
        return host
    return prefix + str(Path(host[len(prefix):]).resolve())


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


def _probe_os(docker_host: str, base: Mapping[str, str], timeout: float = PROBE_TIMEOUT_S) -> str | None:
    """`.OperatingSystem` do daemon em `docker_host`, ou None se não responde no prazo."""
    env = env_for(Engine("other", "", docker_host, (), False, "auto"), base)
    try:
        result = cli.run(["info", "--format", "{{.OperatingSystem}}"], timeout=timeout, env=env)
    except cli.DockerError as exc:
        logger.info("Sonda da engine Docker falhou: %s", exc)
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _context_host(name: str, base: Mapping[str, str], timeout: float = PROBE_TIMEOUT_S) -> str | None:
    env = dict(base)
    env.pop("DOCKER_HOST", None)
    env.pop("DOCKER_CONTEXT", None)
    try:
        result = cli.run(
            ["context", "inspect", name, "--format", "{{.Endpoints.docker.Host}}"],
            timeout=timeout,
            env=env,
        )
    except cli.DockerError as exc:
        logger.warning("Contexto Docker explícito não resolvido: %s", exc)
        return None
    host = result.stdout.strip()
    return host if result.returncode == 0 and host else None


@dataclass(frozen=True)
class EngineSurvey:
    """Engines que respondem, as presentes sem resposta (`stopped`), as que respondem sem confirmar a engine
    (`unconfirmed`) e as sem socket (`absent`, não instaladas). `*_hosts` têm a mesma ordem das listas de rótulos."""

    reachable: list[Engine] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)
    absent: list[str] = field(default_factory=list)
    unconfirmed: list[str] = field(default_factory=list)
    stopped_hosts: list[str] = field(default_factory=list)
    unconfirmed_hosts: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        reachable = ", ".join(f"{e.label} ({e.id})" for e in self.reachable) or "-"
        return (
            f"reachable: {reachable}; stopped: {', '.join(self.stopped) or '-'}; "
            f"unconfirmed: {', '.join(self.unconfirmed) or '-'}; absent: {', '.join(self.absent) or '-'}"
        )


def _probe_budget(deadline: float | None) -> float | None:
    """Timeout da próxima sonda dentro do prazo; None quando o prazo já esgotou."""
    if deadline is None:
        return PROBE_TIMEOUT_S
    remaining = deadline - time.monotonic()
    return min(PROBE_TIMEOUT_S, remaining) if remaining > 0.2 else None


class EngineResolver:
    """Resolve a engine com cache de TTL curto e fixação enquanto houver sessão/job usando-a."""

    def __init__(
        self,
        ttl_s: float = DEFAULT_TTL_S,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        config_error: str | None = None,
    ) -> None:
        """`config_error` (mensagem de um `EngineConfigError` já capturado) desativa a seleção: `resolve()` dá None."""
        self._ttl_s = ttl_s
        self.config_error = config_error
        self._environ = environ
        self._clock = clock
        # `_lock` guarda o cache (só seções curtas, nunca sonda); `_pins_lock` guarda `_pins`.
        # Ordem de aquisição: `_lock` -> `_pins_lock`; pin/unpin só pegam `_pins_lock`, então não esperam por I/O.
        self._lock = threading.Lock()
        self._pins_lock = threading.Lock()
        self._engine: Engine | None = None
        self._resolved_at: float | None = None
        self._pins = 0
        if config_error is None:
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
        with self._pins_lock:
            self._pins += 1

    def unpin(self) -> None:
        with self._pins_lock:
            self._pins = max(0, self._pins - 1)

    def _pin_count(self) -> int:
        with self._pins_lock:
            return self._pins

    @contextmanager
    def pinned(self) -> Iterator[None]:
        self.pin()
        try:
            yield
        finally:
            self.unpin()

    def resolve(self, *, force: bool = False) -> Engine | None:
        """Engine atual (None = indisponível); re-sonda só com TTL vencido e nada fixado, ou se a fixada caiu.

        As sondas rodam fora de `_lock`; resolves concorrentes seguem "última escrita vence", exceto que um
        pin tomado durante a sondagem mantém a engine que estava em cache.
        """
        with self._lock:
            fresh = (
                self._resolved_at is not None
                and self._clock() - self._resolved_at < self._ttl_s
            )
            if not force and fresh:
                return self._engine
            seen = self._engine
            pinned_at_start = self._pin_count() > 0
        if not force and pinned_at_start and seen is not None:
            if _probe_os(seen.docker_host, self._env()) is not None:
                with self._lock:
                    self._resolved_at = self._clock()
                return seen
            logger.warning("Engine Docker fixada indisponível; re-resolvendo")
        resolved = self._resolve_uncached()
        with self._lock:
            if (
                not pinned_at_start
                and self._engine is seen
                and seen is not None
                and self._pin_count() > 0
            ):
                self._resolved_at = self._clock()
                return seen
            self._engine = resolved
            self._resolved_at = self._clock()
            return resolved

    def survey(self, deadline: float | None = None) -> EngineSurvey:
        """Classifica as engines conhecidas e sonda cada uma uma só vez. Bloqueante.

        `deadline` é um instante de `time.monotonic()`; sem prazo restante a engine com socket vira `stopped`.
        Ignora o override: serve a ações não destrutivas (parar) e ao inventário do uninstall, que olham todas.
        """
        survey = EngineSurvey()
        probed: dict[str, Engine | None] = {}
        # (label, host) de cada candidata: a engine selecionada é removida por endpoint (socket resolvido), não por
        # label, pois perfis do Colima compartilham o label e um perfil nomeado não deve apagar o `default` parado.
        stopped_hosts: list[tuple[str, str]] = []
        unconfirmed_hosts: list[tuple[str, str]] = []
        absent_hosts: list[tuple[str, str]] = []
        for candidate in _AUTO_CANDIDATES:
            sock = candidate.socket(self._env())
            host = f"unix://{sock}"
            if not sock.exists():
                absent_hosts.append((candidate.label, host))
                continue
            engine, answered = self._probe_candidate(candidate, "auto", deadline)
            probed[candidate.id] = engine
            if engine is None:
                (unconfirmed_hosts if answered else stopped_hosts).append((candidate.label, host))
            elif all(_socket_key(e.docker_host) != _socket_key(host) for e in survey.reachable):
                survey.reachable.append(engine)
        selected = self._resolve_uncached(probed, deadline)
        if selected is not None and selected.id != "other":
            key = _socket_key(selected.docker_host)
            if all(_socket_key(e.docker_host) != key for e in survey.reachable):
                survey.reachable.append(selected)
        # Endpoint já alcançável (mesmo socket resolvido) não aparece também como parado/sem resposta/ausente.
        reachable_keys = {_socket_key(e.docker_host) for e in survey.reachable}
        stopped_hosts = [(lb, h) for lb, h in stopped_hosts if _socket_key(h) not in reachable_keys]
        unconfirmed_hosts = [(lb, h) for lb, h in unconfirmed_hosts if _socket_key(h) not in reachable_keys]
        absent_hosts = [(lb, h) for lb, h in absent_hosts if _socket_key(h) not in reachable_keys]
        if selected is None:
            self._add_unanswered_explicit(stopped_hosts, absent_hosts, unconfirmed_hosts)
        survey.stopped.extend(lb for lb, _ in stopped_hosts)
        survey.stopped_hosts.extend(h for _, h in stopped_hosts)
        survey.unconfirmed.extend(lb for lb, _ in unconfirmed_hosts)
        survey.unconfirmed_hosts.extend(h for _, h in unconfirmed_hosts)
        survey.absent.extend(lb for lb, _ in absent_hosts)
        return survey

    def _add_unanswered_explicit(
        self,
        stopped_hosts: list[tuple[str, str]],
        absent_hosts: list[tuple[str, str]],
        unconfirmed_hosts: list[tuple[str, str]],
    ) -> None:
        """Endpoint explícito (`DOCKER_HOST`) sem resposta entra em stopped/absent, salvo se já listado por endpoint."""
        if self.config_error is not None or self._override_id() is not None:
            return
        host = self._env().get("DOCKER_HOST", "").strip()
        known = (*stopped_hosts, *absent_hosts, *unconfirmed_hosts)
        if not host or any(_socket_key(host) == _socket_key(h) for _, h in known):
            return
        label = _COLIMA.label if is_colima_socket(host, self._env()) else "Docker engine (DOCKER_HOST)"
        socket_missing = host.startswith("unix://") and not Path(host[len("unix://"):]).exists()
        (absent_hosts if socket_missing else stopped_hosts).append((label, host))

    def reachable_engines(self, deadline: float | None = None) -> list[Engine]:
        return self.survey(deadline).reachable

    def _resolve_uncached(
        self, probed: Mapping[str, Engine | None] | None = None, deadline: float | None = None
    ) -> Engine | None:
        """`probed` são resultados `auto` já sondados (por id de candidata), reaproveitados em vez de re-sondar."""
        if self.config_error is not None:
            return None
        environ = self._env()
        override = self._override_id()
        if override is not None:
            if probed is not None and override in probed:
                found = probed[override]
                return replace(found, source="override") if found is not None else None
            return self._from_candidate(_BY_ID[override], "override", deadline)
        host = environ.get("DOCKER_HOST", "").strip()
        if not host and (context := environ.get("DOCKER_CONTEXT", "").strip()):
            timeout = _probe_budget(deadline)
            host = (_context_host(context, environ, timeout) if timeout is not None else None) or ""
            if not host:
                return None
        if host:
            return self._classify_explicit(host, deadline, probed)
        for candidate in _AUTO_CANDIDATES:
            if probed is None:
                engine = self._from_candidate(candidate, "auto", deadline)
            else:
                engine = probed.get(candidate.id)
            if engine is not None:
                return engine
        return None

    def _from_candidate(
        self, candidate: _Candidate, source: EngineSource, deadline: float | None = None
    ) -> Engine | None:
        return self._probe_candidate(candidate, source, deadline)[0]

    def _probe_candidate(
        self, candidate: _Candidate, source: EngineSource, deadline: float | None = None
    ) -> tuple[Engine | None, bool]:
        """`(engine, answered)`: `answered` é True quando o socket respondeu mas não confirmou ser esta engine."""
        sock = candidate.socket(self._env())
        if not sock.exists():
            return None, False
        host = f"unix://{sock}"
        timeout = _probe_budget(deadline)
        if timeout is None:
            return None, False
        os_name = _probe_os(host, self._env(), timeout)
        if os_name is None:
            return None, False
        if not candidate.confirms(os_name):
            return None, True
        engine = Engine(
            candidate.id, candidate.label, host, candidate.extra_hosts, candidate.probe_host_net, source
        )
        return engine, False

    def _already_probed(self, host: str, probed: Mapping[str, Engine | None] | None) -> Engine | None:
        """Engine de candidata já confirmada no mesmo socket de `host`; evita sondar de novo o mesmo daemon."""
        for found in (probed or {}).values():
            if found is None or _socket_key(found.docker_host) != _socket_key(host):
                continue
            if found.id == "desktop" or (found.id == "colima" and is_colima_socket(host, self._env())):
                return found
        return None

    def _classify_explicit(
        self, host: str, deadline: float | None = None, probed: Mapping[str, Engine | None] | None = None
    ) -> Engine | None:
        environ = self._env()
        if (known := self._already_probed(host, probed)) is not None:
            return replace(known, source="env")
        timeout = _probe_budget(deadline)
        os_name = None if timeout is None else _probe_os(host, environ, timeout)
        if os_name is None:
            logger.warning("Endpoint Docker explícito não responde")
            return None
        if os_name == DESKTOP_OS_NAME:
            c = _DESKTOP
        elif is_colima_socket(host, environ):
            c = _COLIMA
        else:
            return Engine("other", "Outra engine Docker", host, (), False, "env")
        return Engine(c.id, c.label, host, c.extra_hosts, c.probe_host_net, "env")


def standalone_resolver() -> EngineResolver:
    """Resolver para processos sem o app (uninstall, fallback de shutdown); um override inválido não os impede."""
    environ = {k: v for k, v in os.environ.items() if k != OVERRIDE_VAR}
    return EngineResolver(environ=environ)
