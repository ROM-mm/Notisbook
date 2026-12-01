"""Detecção do host suportado: Mac Apple silicon (nativo ou sob Rosetta) e Linux glibc arm64/x86_64."""

from __future__ import annotations

import functools
import platform
import subprocess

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


def is_apple_silicon() -> bool:
    """True em Darwin arm64/aarch64 ou x86_64 traduzido pelo Rosetta."""
    return host_platform() == "darwin-arm64"
