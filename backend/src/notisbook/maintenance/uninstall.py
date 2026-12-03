"""`notisbook uninstall`: remove o software e preserva os dados do usuário.

Remove: container e kernelspecs desta pasta de dados (`kernels/` dela e os legados da pasta global do Jupyter), `envs/`, `jars/` (cache compartilhado), `run/`, `storage/{bin,logs,run}`, o pacote do storage e, por último, o próprio
`uv tool`. Mantém `storage/{data,credentials.json}`, `catalog.db`, warehouses, preferências e notebooks; o que não está na lista
de remoção explícita não é tocado. Cada passo é idempotente (ausente = ok); a remoção do tool é um `execv`
final porque o Python não sobrevive ao ambiente que o hospeda. As mensagens saem em inglês.
"""

import os
import shutil
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from ..api import lifecycle
from ..config import default_home
from ..integrations.catalog import INTEGRATIONS, Integration
from ..integrations.docker_ops import DockerOps, IntegrationError
from ..notislake import binary
from ..notislake.paths import StoragePaths
from ..notislake.supervisor import (
    HomeLock,
    LockBusyError,
    acquire_home_lock,
)
from ..runtimes.docker import catalog as docker_catalog
from ..runtimes.docker import cli as docker_cli
from ..runtimes.docker import kernelspec as docker_kernelspec
from ..runtimes.docker.engine import Engine, standalone_resolver, use_engine
from ..runtimes.docker.service import (
    LEGACY_WAREHOUSE_DIR,
    inspect_container,
    mounted_from,
)
from ..runtimes.duckdb import kernelspec as duckdb_kernelspec
from ..spark import kernelspec as spark_kernelspec
from ..spark.bundles import SAFETY_WAREHOUSE_DIR
from ..spark.jar_cache import JARS_DIR
from . import toolenv

DOCKER_STOP_GRACE_S = 10
DOCKER_TIMEOUT_S = 60.0
LEGACY_ENV_GLOB = f"{spark_kernelspec.LEGACY_PREFIX}*"
# Presença de qualquer um prova que a pasta é uma home do Notisbook (pastas como `envs/` e `run/` são genéricas).
_REL = StoragePaths.for_home(Path())
HOME_MARKERS = (
    "catalog.db",
    "preferences.json",
    _REL.credentials.as_posix(),
    "notislake-connection.json",
)
# Dados que nunca são tocados (relativos à pasta de dados), só listados para o operador.
KEEP_NAMES = (
    _REL.data.as_posix(),
    _REL.credentials.as_posix(),
    "catalog.db",
    "catalog.db-wal",
    "catalog.db-shm",
    LEGACY_WAREHOUSE_DIR,
    SAFETY_WAREHOUSE_DIR,
    "preferences.json",
    "notebooks",
    "notislake-connection.json",
    "integrations",
)


@dataclass(frozen=True)
class _Item:
    label: str
    size: int | None = None


def _path_size(path: Path) -> int:
    """Soma dos bytes sob `path` sem seguir links simbólicos."""
    try:
        if path.is_symlink() or path.is_file():
            return path.lstat().st_size
    except OSError:
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _home_skip_reason(home: Path) -> str | None:
    """Por que as pastas de software de `home` não podem ser removidas; None = é uma home do Notisbook."""
    try:
        resolved, user_home = home.resolve(), Path.home().resolve()
    except (OSError, RuntimeError):
        return "cannot resolve the data folder"
    if resolved == user_home or resolved in user_home.parents:
        return "it is your home folder or one of its parents"
    if not any((home / marker).exists() for marker in HOME_MARKERS):
        return "it does not look like a Notisbook data folder"
    return None


def _lock_dirs(home: Path) -> list[Path]:
    """Pasta do flock do backend; só some depois de o lock ser solto."""
    return [StoragePaths.for_home(home).lock.parent]


def _remove_paths(home: Path) -> list[Path]:
    """Pastas de software desta home que existem agora (a ordem é a da remoção); vazio se `home` não for validada."""
    if _home_skip_reason(home) is not None:
        return []
    storage = StoragePaths.for_home(home)
    candidates = [home / spark_kernelspec.ENVS_DIR, spark_kernelspec.kernels_dir(home), home / JARS_DIR, *sorted(home.glob(LEGACY_ENV_GLOB)), storage.bin, storage.logs]
    candidates += [home / lifecycle.RUN_DIR, *_lock_dirs(home)]
    return [p for p in candidates if p.exists() or p.is_symlink()]


def _dist_dir() -> Path | None:
    """Pacote do storage padrão; nunca o pacote apontado por `NOTISBOOK_STORAGE_DIST`, que é do operador."""
    dist = binary.default_dist_dir()
    if dist.name != "notislake" or dist.parent.name != "notisbook":
        return None
    return dist if dist.exists() or dist.is_symlink() else None


def _rm(path: Path) -> None:
    """Remove arquivo, link ou pasta; ausente é ok. Nunca segue links."""
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


@dataclass(frozen=True)
class _EngineContainer:
    """Estado do container numa engine; `engine` é None quando a engine não foi verificada (parada/sem confirmação).

    `host` é o `DOCKER_HOST` da engine, para as dicas de limpeza manual.
    """

    label: str
    state: str
    engine: Engine | None = None
    error: str | None = None
    host: str | None = None


def _assess_in(engine: Engine, home: Path) -> str:
    """`ours` | `absent` | `foreign` | `other_home` | `unreachable` na engine dada; só leitura."""
    runtime = docker_catalog.CATALOG[0]
    try:
        with use_engine(engine):
            info = inspect_container(runtime)
    except docker_cli.DockerError:
        return "unreachable"
    if info is None:
        return "absent"
    if not info.owned_by(runtime):
        return "foreign"
    return "ours" if mounted_from(info, home) else "other_home"


def _assess_containers(home: Path) -> list[_EngineContainer]:
    """Avalia o container em cada engine alcançável e lista as paradas e as sem confirmação como não verificadas."""
    survey = standalone_resolver().survey()
    found = [
        _EngineContainer(engine.label, _assess_in(engine, home), engine, host=engine.docker_host)
        for engine in survey.reachable
    ]
    found += [_EngineContainer(lb, "unavailable", host=h) for lb, h in zip(survey.stopped, survey.stopped_hosts)]
    found += [_EngineContainer(lb, "unconfirmed", host=h) for lb, h in zip(survey.unconfirmed, survey.unconfirmed_hosts)]
    return found


def _remove_containers(home: Path) -> list[_EngineContainer]:
    """Para e remove o container desta pasta em cada engine onde é nosso.

    Uma falha numa engine fica em `error` do item e não impede as demais; quem chama decide o que fazer com ela.
    """
    name = docker_catalog.CATALOG[0].container
    results = _assess_containers(home)
    for index, item in enumerate(results):
        if item.state != "ours" or item.engine is None:
            continue
        try:
            with use_engine(item.engine):
                docker_cli.run(["stop", "-t", str(DOCKER_STOP_GRACE_S), name], timeout=DOCKER_TIMEOUT_S)
                result = docker_cli.run(["rm", "-f", name], timeout=DOCKER_TIMEOUT_S)
            error = None if result.returncode == 0 else f"docker rm: could not remove the container ({item.label})"
        except docker_cli.DockerError as exc:
            error = str(exc)
        if error is not None:
            results[index] = replace(item, error=error)
    return results


@dataclass(frozen=True)
class _IntegrationContainer:
    """Container de uma integração numa engine: `state` é ours | absent | not_ours | unavailable."""

    integration: Integration
    label: str
    state: str
    engine: Engine | None = None
    error: str | None = None
    host: str | None = None


def _assess_integration_containers(home: Path) -> list[_IntegrationContainer]:
    """Avalia o container de cada integração em cada engine alcançável; só leitura."""
    survey = standalone_resolver().survey()
    found: list[_IntegrationContainer] = []
    for integration in INTEGRATIONS:
        for engine in survey.reachable:
            try:
                container = DockerOps(integration, home, engine).inspect_container()
            except IntegrationError:
                found.append(_IntegrationContainer(integration, engine.label, "unavailable", engine, host=engine.docker_host))
                continue
            state = "absent" if container is None else "ours" if container.owned else "not_ours"
            found.append(_IntegrationContainer(integration, engine.label, state, engine, host=engine.docker_host))
        found += [_IntegrationContainer(integration, lb, "unavailable", host=h) for lb, h in zip(survey.stopped, survey.stopped_hosts)]
        found += [_IntegrationContainer(integration, lb, "unconfirmed", host=h) for lb, h in zip(survey.unconfirmed, survey.unconfirmed_hosts)]
    return found


def _remove_integration_containers(home: Path) -> list[_IntegrationContainer]:
    """Para (`stop -t`) e apaga, com remoção forçada dos volumes anônimos, o container de cada integração que é nosso e deste home.

    Uma falha numa engine fica em `error` do item e não impede as demais. A imagem não é removida, como a do Glue.
    """
    results = _assess_integration_containers(home)
    for index, item in enumerate(results):
        if item.state != "ours" or item.engine is None:
            continue
        try:
            DockerOps(item.integration, home, item.engine).stop_and_remove()
        except IntegrationError as exc:
            results[index] = replace(item, error=f"{item.integration.container} ({item.label}): {exc}")
    return results


def _integration_line(item: _IntegrationContainer) -> str:
    prefix = f"Docker container {item.integration.container} on {item.label}"
    return {
        "ours": f"{prefix} (stop and remove)",
        "absent": f"{prefix} (not present)",
        "not_ours": f"{prefix} (not created by this data folder; left alone)",
        "unavailable": f"{prefix} (engine is not running or not reachable; not checked)",
        "unconfirmed": f"{prefix} (engine answered but was not confirmed; not checked)",
    }[item.state]


# Por que a engine não foi verificada (usado nas mensagens de limpeza).
_NOT_CHECKED = {
    "unavailable": "is not running",
    "unreachable": "did not respond",
    "unconfirmed": "answered but was not confirmed as this engine",
}


_NO_ENGINE_WARNING = "Notisbook: no Docker engine found; the Docker runtime and integration containers were not checked."


def _rm_hint(host: str | None, name: str, *, volumes: bool = False) -> str:
    """Comando manual de remoção apontado para a engine certa (`DOCKER_HOST`), não para a ativa do operador."""
    flags = "-fv" if volumes else "-f"
    return f"DOCKER_HOST={host} docker rm {flags} {name}" if host else f"docker rm {flags} {name}"


def _clean_integration_containers(home: Path, failures: list[str]) -> None:
    try:
        results = _remove_integration_containers(home)
    except docker_cli.DockerError as exc:
        failures.append(str(exc))
        return
    for item in results:
        name = item.integration.container
        if item.error is not None:
            failures.append(item.error)
        elif item.state == "ours":
            print(f"Removed container {name} ({item.label}).")
        elif item.state in _NOT_CHECKED and item.engine is None:
            print(
                f"Notisbook: {item.label} {_NOT_CHECKED[item.state]}; container {name} was not checked there. If it "
                f"exists and is yours, remove it later with: {_rm_hint(item.host, name, volumes=True)}",
                file=sys.stderr,
            )
        elif item.state == "unavailable":
            failures.append(
                f"{name} ({item.label}): could not inspect the container; if it exists and is yours, "
                f"remove it with: {_rm_hint(item.host, name, volumes=True)}"
            )


def _docker_spec_is_ours(spec_dir: Path) -> bool:
    """O kernelspec Docker em `spec_dir` aponta para o Python deste ambiente (que está prestes a sumir)."""
    return docker_kernelspec.is_ours_at(spec_dir, docker_catalog.CATALOG[0])


def _owned_spec_dirs(home: Path, root: Path) -> list[Path]:
    """Pastas dos specs Spark e DuckDB de `root` que apontam para este home, instalados ou órfãos."""
    dirs = [spec_dir for spec_dir, _entry, _installed in spark_kernelspec.owned_specs(home, root)]
    dirs.extend(spec_dir for spec_dir, _entry, _installed in duckdb_kernelspec.owned_specs(home, root))
    return dirs


def _kernel_names(home: Path) -> list[str]:
    names = [spec_dir.name for spec_dir in _owned_spec_dirs(home, spark_kernelspec.kernels_dir(home))]
    names.extend(f"{spec_dir.name}, legacy global folder" for spec_dir in _owned_spec_dirs(home, spark_kernelspec.legacy_kernels_dir()))
    return names


def _container_line(item: _EngineContainer) -> str:
    name = docker_catalog.CATALOG[0].container
    prefix = f"Docker container {name} on {item.label}"
    return {
        "ours": f"{prefix} (stop and remove)",
        "absent": f"{prefix} (not present)",
        "foreign": f"{prefix} (not created by Notisbook; left alone)",
        "other_home": f"{prefix} (belongs to another data folder; left alone)",
        "unavailable": f"{prefix} (engine is not running; not checked)",
        "unreachable": f"{prefix} (engine did not respond; not checked)",
        "unconfirmed": f"{prefix} (engine answered but was not confirmed; not checked)",
    }[item.state]


def _print_inventory(
    home: Path, env: toolenv.ToolEnv, containers: list[_EngineContainer], integration_containers: list[_IntegrationContainer]
) -> None:
    remove = [_Item(f"uv tool 'notisbook' {env.version}" if env.managed else "uv tool 'notisbook' (not installed as a uv tool; skipped)")]
    dist = _dist_dir()
    if dist is not None:
        remove.append(_Item(f"Storage package {dist}", _path_size(dist)))
    remove += [_Item(str(p), _path_size(p)) for p in _remove_paths(home)]
    remove += [_Item(f"Jupyter kernel '{name}'") for name in _kernel_names(home)]
    remove += [_Item(_container_line(item)) for item in containers]
    remove += [_Item(_integration_line(item)) for item in integration_containers]
    if not containers:
        print(_NO_ENGINE_WARNING, file=sys.stderr)
    print("Notisbook will REMOVE:")
    for item in remove:
        print(f"  - {item.label}" + (f" ({_human(item.size)})" if item.size is not None else ""))
    print(f"\nNotisbook will KEEP (data folder {home}):")
    kept = [(name, home / name) for name in KEEP_NAMES if (home / name).exists()]
    for name, path in kept or [("(nothing found)", home)]:
        print(f"  - {name}" + (f" ({_human(_path_size(path))})" if kept else ""))
    print("  - Docker images and any .ipynb outside the data folder\n")


def _confirmed(assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        print("Notisbook: refusing to uninstall without confirmation; stdin is not a terminal (use --yes).", file=sys.stderr)
        return False
    try:
        answer = input("Proceed with the uninstall? [y/N]: ")
    except EOFError:
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        print("Notisbook: aborted; nothing was removed.", file=sys.stderr)
        return False
    return True


def _clean_container(home: Path, failures: list[str]) -> None:
    runtime = docker_catalog.CATALOG[0]
    try:
        results = _remove_containers(home)
    except docker_cli.DockerError as exc:
        failures.append(str(exc))
        return
    if not results:
        print(_NO_ENGINE_WARNING, file=sys.stderr)
    failures.extend(item.error for item in results if item.error is not None)
    for item in results:
        if item.error is not None:
            continue
        if item.state in _NOT_CHECKED:
            print(
                f"Notisbook: {item.label} {_NOT_CHECKED[item.state]}; container {runtime.container} was not checked "
                f"there. If it exists and is yours, remove it later with: {_rm_hint(item.host, runtime.container)}",
                file=sys.stderr,
            )
        elif item.state == "ours":
            print(f"Removed container {runtime.container} ({item.label}).")
    checked = [item.state for item in results if item.engine is not None]
    # Sem engine alcançável nada foi verificado; com alguma, valem só as verificadas (as paradas já foram avisadas).
    if not checked or any(state not in ("ours", "absent") for state in checked) or any(i.error for i in results):
        return
    state = "ours" if "ours" in checked else "absent"
    # Sem container nosso por perto, só o kernelspec que aponta para este ambiente é do app.
    home_spec = docker_kernelspec.kernelspec_dir(home, runtime)
    legacy_spec = spark_kernelspec.legacy_kernels_dir() / runtime.kernel_name
    for spec_dir in (home_spec, legacy_spec):
        # Na pasta global só se apaga o que está registrado como Docker do Notisbook.
        if spec_dir == legacy_spec and docker_kernelspec.read_registration_at(spec_dir, runtime) is None:
            continue
        if state == "ours" or _docker_spec_is_ours(spec_dir):
            try:
                _rm(spec_dir)
            except OSError as exc:
                failures.append(f"{spec_dir}: {exc.strerror}")


def _clean_kernels(home: Path, failures: list[str]) -> None:
    # Leitor "pertencente" (inclui órfãos), nunca `discover`: ele esconde specs cujo env já sumiu.
    for root in (spark_kernelspec.kernels_dir(home), spark_kernelspec.legacy_kernels_dir()):
        for spec_dir in _owned_spec_dirs(home, root):
            try:
                _rm(spec_dir)
            except OSError as exc:
                failures.append(f"Jupyter kernels: {exc.strerror}")


def _clean_paths(paths: list[Path], failures: list[str]) -> None:
    for path in paths:
        try:
            _rm(path)
        except OSError as exc:
            failures.append(f"{path}: {exc.strerror}")


def _clean_dist(failures: list[str]) -> None:
    dist = _dist_dir()
    if dist is None:
        return
    try:
        _rm(dist)
        try:
            dist.parent.rmdir()  # só some se ficou vazio
        except OSError:
            pass
    except OSError as exc:
        failures.append(f"{dist}: {exc.strerror}")


def _clean_home(home: Path) -> list[str]:
    failures: list[str] = []
    _clean_container(home, failures)
    _clean_integration_containers(home, failures)
    _clean_kernels(home, failures)
    reason = _home_skip_reason(home)
    if reason is not None:
        print(f"Notisbook: skipped removing folders inside {home}: {reason}.", file=sys.stderr)
    lock_dirs = _lock_dirs(home)
    _clean_paths([p for p in _remove_paths(home) if p not in lock_dirs], failures)
    _clean_dist(failures)
    return failures


def _take_lock(home: Path) -> HomeLock | None:
    """Toma o flock do home sem bloquear; None se não há pasta de lock a travar."""
    try:
        return acquire_home_lock(home)
    except FileNotFoundError:
        return None


def run(*, assume_yes: bool) -> int:
    """Executa o uninstall; devolve o exit code (em sucesso com o tool, o `execv` substitui o processo)."""
    home = default_home()
    env = toolenv.detect()
    if env.orphaned:
        print("Notisbook: `uv` was not found in PATH, so the tool cannot be removed. Install or expose uv and retry.", file=sys.stderr)
        return 1
    _print_inventory(home, env, _assess_containers(home), _assess_integration_containers(home))
    if not _confirmed(assume_yes):
        return 1
    try:
        lifecycle.stop_running_instance(home)
    except lifecycle.PreviousInstanceError as exc:
        print(f"Notisbook: {exc}", file=sys.stderr)
        return 1
    try:
        lock = _take_lock(home)
    except LockBusyError:
        print(f"Notisbook: another Notisbook is using the data folder {home}; close it and retry.", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Notisbook: cannot check the lock in {home} ({exc.strerror}).", file=sys.stderr)
        return 1
    failures = _clean_home(home)
    if lock is not None:
        lock.release()
    _clean_paths([p for p in _remove_paths(home) if p in _lock_dirs(home)], failures)
    if failures:
        print("Notisbook: some items could not be removed; the tool was kept so you can retry:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    return _finish(env)


def _finish(env: toolenv.ToolEnv) -> int:
    if not env.managed or env.uv is None:
        print("Notisbook: not running from a uv tool install, so the tool itself was not removed. Data was kept.")
        return 0
    print("Removing the notisbook tool with uv; your data was kept.")
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execv(env.uv, ["uv", "tool", "uninstall", toolenv.TOOL_NAME])
    except OSError as exc:
        print(f"Notisbook: could not run uv ({exc.strerror}); run: uv tool uninstall {toolenv.TOOL_NAME}", file=sys.stderr)
        return 1
    return 0
