"""Detecção do host suportado: Mac Apple silicon (nativo ou sob Rosetta) e Linux glibc arm64/x86_64."""

from __future__ import annotations

import functools
import platform
import subprocess
from pathlib import Path

_SYSCTL = "/usr/sbin/sysctl"


@functools.cache
def _is_rosetta() -> bool:
    """True quando o processo x86_64 roda traduzido pelo Rosetta num Mac Apple silicon."""
    try:
        out = subprocess.run([_SYSCTL, "-n", "sysctl.proc_translated"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.stdout.strip() == "1"


SUPPORTED_PLATFORMS = ("darwin-arm64", "linux-arm64", "linux-x86_64")
_ARCH_ALIASES = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x86_64", "amd64": "x86_64"}


def host_platform() -> str | None:
    """Chave de plataforma do host (`SUPPORTED_PLATFORMS`) ou None se não suportado.

    Darwin: só Apple silicon, e x86_64 traduzido pelo Rosetta conta como arm64. Linux: só glibc
    (musl/desconhecido → None). Regra única; manifestos e instaladores derivam desta chave.
    """
    system = platform.system()
    arch = _ARCH_ALIASES.get(platform.machine().lower())
    if arch is None:
        return None
    if system == "Darwin":
        return "darwin-arm64" if arch == "arm64" or _is_rosetta() else None
    if system == "Linux" and platform.libc_ver()[0] == "glibc":
        return f"linux-{arch}"
    return None


_OS_RELEASE = "/etc/os-release"
_DEBIAN_IDS = frozenset({"debian", "ubuntu", "linuxmint", "pop", "raspbian"})
_FEDORA_IDS = frozenset({"fedora", "rhel", "centos", "rocky", "almalinux"})


def _os_release_ids() -> list[str]:
    """Tokens de `ID` e `ID_LIKE` do os-release; arquivo ausente/ilegível → lista vazia."""
    try:
        text = Path(_OS_RELEASE).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return f"{values.get('ID', '')} {values.get('ID_LIKE', '')}".split()


def host_family() -> str:
    """Família do host: `macos | debian | fedora | generic`; mesmo mapeamento do `install.sh`.

    Darwin → `macos` sem ler arquivo. No Linux, `ID`/`ID_LIKE` de `/etc/os-release` decidem, com
    debian testado antes de fedora; sem arquivo ou sem correspondência → `generic`.
    """
    if platform.system() == "Darwin":
        return "macos"
    ids = _os_release_ids()
    if any(i in _DEBIAN_IDS for i in ids):
        return "debian"
    if any(i in _FEDORA_IDS for i in ids):
        return "fedora"
    return "generic"
