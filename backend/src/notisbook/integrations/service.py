"""Ciclo de vida das integrações dentro do app: recria o container ao abrir e o apaga ao fechar.

Ao abrir recria em segundo plano, sem atrasar a URL: só se a integração está habilitada (`state.json`) e a imagem
existe; em qualquer outro caso apaga a sobra de um crash do mesmo home. Ao fechar, para (`stop -t`) e apaga o
container em até `STOP_WAIT_S`, pensado para correr em paralelo com `stop_docker_runtimes`. Usa a engine
que o app resolveu e o lock de cada integração; falhas viram log e nunca travam a abertura nem o fechamento.
"""

import asyncio
import logging
import threading
from pathlib import Path

from ..runtimes.docker.engine import Engine, EngineResolver
from .catalog import INTEGRATIONS, Integration, integrations_supported
from .docker_ops import DockerOps, ForeignContainerError, IntegrationError
from .home import ConfigError, MountRejected, load_config, read_enabled
from .lock import APP_WAIT_S, LockBusyError, integration_lock

log = logging.getLogger(__name__)

# Cabe no orçamento do lifespan (`DOCKER_STOP_WAIT`, 25 s), com o qual corre em paralelo.
STOP_WAIT_S = 20.0
# Quanto o fechamento espera uma recriação em curso antes de seguir para a remoção.
_RECREATE_JOIN_S = 5.0
# No fechamento o lock é disputado por pouco tempo: o invariante "nada roda com o app fechado" vale mais.
_SHUTDOWN_LOCK_WAIT_S = 5.0


class IntegrationsService:
    def __init__(self, home: Path, engines: EngineResolver, integrations: tuple[Integration, ...] = INTEGRATIONS) -> None:
        self._home = home
        self._engines = engines
        self._integrations = integrations
        self._task: asyncio.Task[None] | None = None
        self._closing = threading.Event()
        self._engine: Engine | None = None

    def start(self) -> None:
        """Agenda a recriação em segundo plano e volta na hora."""
        self._task = asyncio.create_task(self._recreate_all(), name="integrations-recreate")

    async def shutdown(self) -> None:
        """Apaga os containers das integrações deste home; nunca levanta e respeita `STOP_WAIT_S`."""
        self._closing.set()
        try:
            await asyncio.wait_for(self._shutdown(), STOP_WAIT_S)
        except TimeoutError:
            log.warning("integrations shutdown budget exhausted; a container may have been left behind")
        except Exception:
            log.exception("integrations shutdown failed")

    async def _shutdown(self) -> None:
        task = self._task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), _RECREATE_JOIN_S)
            except TimeoutError:
                log.info("integrations recreate still running at shutdown; removing the container afterwards")
        await asyncio.to_thread(self._remove_all)

    async def _recreate_all(self) -> None:
        try:
            await asyncio.to_thread(self._recreate_blocking)
        except Exception:
            log.exception("integrations recreate failed")

    def _usable_engine(self) -> Engine | None:
        """Engine do app se a plataforma suporta integrações e a engine não é `other`; bloqueante."""
        if not integrations_supported():
            return None
        engine = self._engines.resolve()
        return None if engine is None or engine.id == "other" else engine

    def _recreate_blocking(self) -> None:
        engine = self._usable_engine()
        if engine is None:
            return
        self._engine = engine
        for integration in self._integrations:
            if self._closing.is_set():
                return
            try:
                self._recreate_one(integration, engine)
            except LockBusyError:
                log.warning("integration %s: another operation is in progress; not recreated", integration.key)
            except (IntegrationError, ConfigError, MountRejected, OSError) as exc:
                log.warning("integration %s was not recreated: %s", integration.key, exc)

    def _recreate_one(self, integration: Integration, engine: Engine) -> None:
        with integration_lock(integration, self._home, wait_s=APP_WAIT_S):
            ops = DockerOps(integration, self._home, engine)
            ops.require_available()
            config = None
            enabled = read_enabled(integration, self._home)
            image_exists = ops.image_exists()
            if enabled and not image_exists:
                log.warning("integration %s is enabled but its image is missing; run deploy", integration.key)
            if enabled and image_exists:
                try:
                    config = load_config(integration, self._home)
                except ConfigError as exc:
                    log.warning("integration %s: %s; not recreated", integration.key, exc)
            if config is None:
                self._remove_owned(ops, integration)
                return
            if self._closing.is_set():
                return
            ops.start_container(config)
            log.info("integration %s recreated (%s)", integration.key, engine.id)

    def _remove_all(self) -> None:
        engines: list[Engine] = []
        for candidate in (self._engine, self._usable_engine()):
            if candidate is not None and all(candidate.docker_host != known.docker_host for known in engines):
                engines.append(candidate)
        for integration in self._integrations:
            for engine in engines:
                self._remove_one(integration, engine)

    def _remove_one(self, integration: Integration, engine: Engine) -> None:
        ops = DockerOps(integration, self._home, engine)
        try:
            with integration_lock(integration, self._home, wait_s=_SHUTDOWN_LOCK_WAIT_S):
                self._remove_owned(ops, integration)
        except LockBusyError:
            log.warning("integration %s: lock busy at shutdown; removing without it", integration.key)
            self._remove_owned(ops, integration)
        except OSError as exc:
            log.warning("integration %s: lock unavailable at shutdown (%s)", integration.key, exc.strerror or exc)

    @staticmethod
    def _remove_owned(ops: DockerOps, integration: Integration) -> None:
        try:
            if ops.stop_and_remove():
                log.info("integration %s container removed", integration.key)
        except ForeignContainerError:
            log.info("integration %s: container with the same name is not ours; left alone", integration.key)
        except IntegrationError as exc:
            log.warning("integration %s container was not removed: %s", integration.key, exc)
