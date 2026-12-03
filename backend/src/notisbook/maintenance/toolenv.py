"""Detecção do ambiente de instalação: onde está o `uv` e se este processo roda num `uv tool`.

Fora de um `uv tool` (checkout de desenvolvimento, `uv run`) o app reporta versão `0+unknown` ou
a do checkout; por isso a decisão vem do caminho do interpretador, não da versão.
"""

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .. import __version__

TOOL_NAME = "notisbook"
UV_TIMEOUT_S = 15.0


@dataclass(frozen=True)
class ToolEnv:
    uv: str | None
    managed: bool
    # `uv` sumiu do PATH, mas este processo vive num ambiente de `uv tool` (há `uv-receipt.toml`).
    orphaned: bool
    version: str


def executable_file(path: Path) -> bool:
    """Arquivo regular com permissão de execução (único teste de executável do backend de ferramentas)."""
    return path.is_file() and os.access(path, os.X_OK)


def find_uv() -> str | None:
    """Caminho absoluto do `uv`: PATH, depois os destinos do instalador oficial.

    O servidor pode subir sem `~/.local/bin` no PATH (serviço, container, shell não-login), mas é
    onde o `install.sh` e o instalador do uv o colocam. `UV_INSTALL_DIR`, `XDG_BIN_HOME` e
    `XDG_DATA_HOME` (destino `$XDG_DATA_HOME/../bin` do instalador do uv) só valem se absolutos;
    um `uv` achado no PATH por caminho relativo (entrada vazia ou `.`) é descartado, para nunca
    executar algo do cwd do servidor.
    """
    on_path = shutil.which("uv")
    if on_path and Path(on_path).is_absolute():
        return on_path
    candidates: list[Path] = []
    install_dir = os.environ.get("UV_INSTALL_DIR")
    if install_dir and Path(install_dir).is_absolute():
        candidates.append(Path(install_dir) / "uv")
    xdg_bin = os.environ.get("XDG_BIN_HOME")
    if xdg_bin and Path(xdg_bin).is_absolute():
        candidates.append(Path(xdg_bin) / "uv")
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data and Path(xdg_data).is_absolute():
        candidates.append(Path(xdg_data) / ".." / "bin" / "uv")
    candidates.append(Path.home() / ".local" / "bin" / "uv")
    return next((str(c) for c in candidates if executable_file(c)), None)


def uv_tool_dir(uv: str) -> Path | None:
    """Pasta de ferramentas do uv (respeita `UV_TOOL_DIR`), ou None se o uv não responder."""
    try:
        result = subprocess.run(
            [uv, "tool", "dir"], capture_output=True, text=True, timeout=UV_TIMEOUT_S, stdin=subprocess.DEVNULL, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = result.stdout.strip()
    return Path(out) if result.returncode == 0 and out else None


def _in_tool_env(uv: str) -> bool:
    tool_dir = uv_tool_dir(uv)
    if tool_dir is None:
        return False
    # Só o ambiente desta ferramenta: `uv tool uninstall notisbook` não alcança outras.
    return Path(sys.prefix).resolve().is_relative_to((tool_dir / TOOL_NAME).resolve())


def detect() -> ToolEnv:
    uv = find_uv()
    orphaned = uv is None and (Path(sys.prefix) / "uv-receipt.toml").is_file()
    return ToolEnv(uv=uv, managed=uv is not None and _in_tool_env(uv), orphaned=orphaned, version=__version__)
