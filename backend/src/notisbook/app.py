"""FastAPI application factory."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response

from .api import appearance, catalog, contents, docker, duckdb_runtime, export, files, glue_rest, iceberg_rest, jobs, lifecycle, notebooks_root, notislake as notislake_api, runtime_catalog, samples, sdp as sdp_api, sessions, spark, system, terminal_sdp, terminals as terminals_api, text_files
from .config import Settings
from .integrations.service import IntegrationsService
from .jobs import JobRegistry
from .kernels.service import KernelService
from .notebooks.store import NotebookStore
from .notislake.supervisor import NotislakeSupervisor
from .preferences import protected_paths
from .runtimes.docker import cli as docker_cli
from .runtimes.docker.engine import EngineConfigError, EngineResolver, env_for
from .runtimes.docker.service import DockerRuntimes
from .runtimes.duckdb.installer import DuckDBInstaller
from .spark.catalog import CatalogService
from .spark.installer import SparkInstaller
from .static import mount_frontend
from .terminals.sdp_launcher import SdpRuns
from .terminals.service import TerminalService

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    kernels: KernelService = app.state.kernels
    terminals: TerminalService = app.state.terminals
    kernels.cleanup_orphans()
    await asyncio.to_thread(kernels.reconcile_kernelspecs)
    kernels.start_docker_sweep()
    installer: SparkInstaller = app.state.installer
    docker: DockerRuntimes = app.state.docker
    docker.start_prune_stale()
    integrations: IntegrationsService = app.state.integrations
    integrations.start()
    await asyncio.to_thread(installer.sweep_trash)
    duckdb_installer: DuckDBInstaller = app.state.duckdb
    await asyncio.to_thread(duckdb_installer.sweep_trash)
    try:
        yield
    finally:
        # Antes de parar os runtimes Docker: o terminal Glue mata a sessão dentro do container.
        try:
            await terminals.shutdown_all()
        except Exception as exc:  # noqa: BLE001 - o resto do shutdown não pode depender dos terminais
            logger.warning("terminal shutdown failed (%s)", type(exc).__name__)
        await installer.shutdown()
        await duckdb_installer.shutdown()
        await docker.shutdown()
        await kernels.shutdown_all()
        # Em paralelo: parada limpa do broker (`stop -t`) + parada dos runtimes caberiam mal em série.
        await asyncio.gather(kernels.stop_docker_runtimes(), integrations.shutdown())


def create_app(
    settings: Settings,
    notislake: NotislakeSupervisor | None = None,
    control: lifecycle.LifecycleControl | None = None,
) -> FastAPI:
    app = FastAPI(title="Notisbook", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.store = NotebookStore(settings.root, protected_paths(settings.home))
    app.state.root_source = settings.root_source
    app.state.root_generation = 0
    app.state.kernels = KernelService(settings.port, home=settings.home)
    app.state.notislake = notislake
    app.state.lifecycle = control
    app.state.channels = {}
    app.state.jobs = JobRegistry()
    kernels = app.state.kernels
    app.state.installer = SparkInstaller(
        settings.home,
        app.state.jobs,
        kernels.has_session,
        settings.pypi_url,
    )
    app.state.duckdb = DuckDBInstaller(settings.home, app.state.jobs, kernels.has_session, pypi_url=settings.pypi_url)
    app.state.catalog = CatalogService(settings.pypi_url)
    try:
        resolver = EngineResolver()
    except EngineConfigError as exc:
        logger.warning("Engine Docker desativada (o resto do app sobe): %s", exc)
        resolver = EngineResolver(config_error=str(exc))
    app.state.docker_engine = resolver
    docker_cli.set_env_provider(lambda: env_for(resolver.resolve()))
    engine = resolver.resolve()
    if engine is None:
        logger.info("Engine Docker: nenhuma disponível")
    else:
        logger.info("Engine Docker: %s (%s, origem %s)", engine.label, engine.id, engine.source)
    app.state.docker = DockerRuntimes(
        settings.home,
        app.state.jobs,
        lambda: app.state.store.root,
        kernels.has_session,
        engines=resolver,
    )
    app.state.integrations = IntegrationsService(settings.home, resolver)
    kernels.bind_docker(app.state.docker)
    app.state.terminals = TerminalService(kernels, resolver)
    kernels.bind_terminals(app.state.terminals)
    app.state.terminal_sdp = SdpRuns(settings.home, settings.port, notislake)
    app.state.terminals.bind_sdp(app.state.terminal_sdp)
    kernels.bind_notislake(notislake)
    app.include_router(system.router)
    app.include_router(appearance.router)
    app.include_router(contents.router)
    app.include_router(text_files.router)
    app.include_router(export.router)
    app.include_router(files.router)
    app.include_router(notebooks_root.router)
    app.include_router(samples.router)
    app.include_router(sessions.router)
    app.include_router(catalog.router)
    app.include_router(runtime_catalog.router)
    app.include_router(glue_rest.router)
    app.include_router(iceberg_rest.router)
    app.add_exception_handler(iceberg_rest.IcebergError, iceberg_rest.handle_error)
    app.include_router(sessions.ws_router)
    app.include_router(terminals_api.router)
    app.include_router(terminals_api.ws_router)
    app.include_router(terminal_sdp.router)
    app.include_router(spark.router)
    app.include_router(docker.router)
    app.include_router(duckdb_runtime.router)
    app.include_router(jobs.router)
    app.include_router(jobs.ws_router)
    app.include_router(notislake_api.router)
    app.include_router(sdp_api.router)
    app.include_router(lifecycle.router)
    mount_frontend(app, settings.frontend_dist)

    @app.middleware("http")
    async def identify(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        # Unauthenticated marker: start.sh uses it to tell a Notisbook on the port from another process
        # (the latter is an error; for a Notisbook, the backend decides replace/refuse).
        response = await call_next(request)
        response.headers["X-Notisbook"] = "1"
        return response

    return app
