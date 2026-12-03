"""Host prerequisites for Spark environments: uv and the JDK each Spark line needs."""

import asyncio
import os
import re
import shutil
from asyncio.subprocess import DEVNULL, PIPE, STDOUT
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..maintenance.toolenv import executable_file, find_uv
from ..platform_support import host_platform

MIN_JAVA = 17
JAVA_HOME_TOOL = Path("/usr/libexec/java_home")
# Test seam: path of an executable that replaces java_home (e.g. one that finds no JDK).
JAVA_HOME_TOOL_ENV = "NOTISBOOK_JAVA_HOME_TOOL"
JVM_ROOT = Path("/usr/lib/jvm")
# Test seam: directory scanned for JDKs on Linux instead of /usr/lib/jvm.
JVM_ROOT_ENV = "NOTISBOOK_JVM_ROOT"
PROBE_TIMEOUT = 15.0
_JAVA_VERSION = re.compile(r'version "([^"]+)"')
_MAJOR = re.compile(r"(\d+)(?:\.(\d+))?")
# `    17.0.21 (arm64) "Vendor" - "OpenJDK 17.0.21" /path/to/Home`
_JDK_LINE = re.compile(r'^\s+(\S+)\s+\([^)]*\)\s.*"\s(/.*)$')


@dataclass(frozen=True)
class Prereqs:
    uv_found: bool
    uv_version: str | None
    java_version: str | None
    java_ok: bool
    java_home: str | None
    jdks: tuple[tuple[str, str], ...] = ()
    spark3_ok: bool = False
    spark4_ok: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "uv": {"found": self.uv_found, "version": self.uv_version},
            "java": {
                "version": self.java_version,
                "ok": self.java_ok,
                "jdks": [{"version": v, "home": h} for v, h in self.jdks],
                "spark3_ok": self.spark3_ok,
                "spark4_ok": self.spark4_ok,
            },
            "java_home": self.java_home,
        }


async def _capture(args: list[str], *, merge_stderr: bool) -> tuple[int, str] | None:
    """Run a short probe; None when it cannot start or exceeds the timeout."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=DEVNULL, stdout=PIPE, stderr=STDOUT if merge_stderr else DEVNULL
        )
    except OSError:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), PROBE_TIMEOUT)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    return proc.returncode or 0, out.decode(errors="replace")


def java_major(version: str) -> int | None:
    """`17.0.2` -> 17, `1.8.0_292` -> 8, `21-ea` -> 21."""
    match = _MAJOR.match(version)
    if match is None:
        return None
    if match.group(1) == "1" and match.group(2):
        return int(match.group(2))
    return int(match.group(1))


async def resolve_java_home() -> str | None:
    """`$JAVA_HOME` wins; otherwise macOS `java_home` or, on Linux, the newest discovered JDK 17+."""
    configured = os.environ.get("JAVA_HOME")
    if _is_linux():
        if configured and executable_file(Path(configured) / "bin" / "java"):
            return configured
        return next((home for version, home in _linux_jdks() if (java_major(version) or 0) >= MIN_JAVA), None)
    if configured:
        return configured
    tool = _java_home_tool()
    if executable_file(tool):
        result = await _capture([str(tool), "-v", f"{MIN_JAVA}+"], merge_stderr=False)
        if result is not None and result[0] == 0 and result[1].strip():
            return result[1].strip()
    return None


def _java_home_tool() -> Path:
    override = os.environ.get(JAVA_HOME_TOOL_ENV)
    return Path(override) if override else JAVA_HOME_TOOL


def _is_linux() -> bool:
    return (host_platform() or "").startswith("linux")


def _jvm_root() -> Path:
    override = os.environ.get(JVM_ROOT_ENV)
    return Path(override) if override else JVM_ROOT


def _release_version(home: Path | str) -> str | None:
    """`JAVA_VERSION` from the JDK's `release` file; None when absent or unreadable."""
    try:
        text = (Path(home) / "release").read_text(errors="replace")
    except OSError:
        return None
    match = re.search(r'^JAVA_VERSION="([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else None


def _version_tuple(version: str) -> tuple[int, ...]:
    """Componentes numéricos da versão (`17.0.9` < `17.0.12`), para desempatar JDKs do mesmo major."""
    return tuple(int(part) for part in re.findall(r"\d+", version))


def _linux_jdks() -> list[tuple[str, str]]:
    """JDKs on Linux as `(version, home)`, newest first: `<jvm root>/*` plus the `java` on PATH.

    Aliases (`default-java`, `java-17`) collapse by realpath; dirs without an executable `bin/java`
    or a readable `release` are skipped.
    """
    homes: list[Path] = []
    try:
        homes.extend(sorted(_jvm_root().iterdir()))
    except OSError:
        pass
    on_path = shutil.which("java")
    if on_path:
        java = Path(on_path).resolve()
        if java.name == "java" and java.parent.name == "bin":
            homes.append(java.parent.parent)
    found: dict[Path, str] = {}
    for candidate in homes:
        try:
            home = candidate.resolve()
            if home in found or not executable_file(home / "bin" / "java"):
                continue
        except (OSError, RuntimeError):  # RuntimeError: loop de symlink no resolve() não estrito (3.12)
            continue
        version = _release_version(home)
        if version is not None and java_major(version) is not None:
            found[home] = version
    ordered = sorted(found.items(), key=lambda item: (java_major(item[1]) or 0, _version_tuple(item[1])), reverse=True)
    return [(version, str(home)) for home, version in ordered]


async def list_jdks() -> list[tuple[str, str]]:
    """JDKs as `(version, home)`: from the filesystem on Linux, else `java_home -V` (listing on stderr)."""
    if _is_linux():
        return _linux_jdks()
    tool = _java_home_tool()
    if not executable_file(tool):
        return []
    try:
        proc = await asyncio.create_subprocess_exec(str(tool), "-V", stdin=DEVNULL, stdout=DEVNULL, stderr=PIPE)
        _, err = await asyncio.wait_for(proc.communicate(), PROBE_TIMEOUT)
    except OSError:
        return []
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return []
    matches = (_JDK_LINE.match(line) for line in err.decode(errors="replace").splitlines())
    return [(m.group(1), m.group(2)) for m in matches if m is not None]


async def jdk_home(major: int) -> str | None:
    """Home of the JDK of exactly this major (Linux: discovered; macOS: `java_home -v`), or None."""
    if _is_linux():
        return next((home for version, home in _linux_jdks() if java_major(version) == major), None)
    tool = _java_home_tool()
    if not executable_file(tool):
        return None
    result = await _capture([str(tool), "-v", str(major)], merge_stderr=False)
    if result is None or result[0] != 0:
        return None
    home = result[1].strip()
    return home if home and executable_file(Path(home) / "bin" / "java") else None


def spark_major(version: str) -> int | None:
    match = re.match(r"(\d+)", version)
    return int(match.group(1)) if match else None


def jdk_candidates(version: str) -> tuple[int, ...]:
    """JDK majors by preference: Spark 3.x -> 17; any other line follows the 4.x rule, 21 then 17."""
    return (17,) if spark_major(version) == 3 else (21, 17)


async def _home_major(home: str) -> int | None:
    """Major of the JDK at `home`, from its `release` file, else `bin/java -version`; None if unusable."""
    java = Path(home) / "bin" / "java"
    if not executable_file(java):
        return None
    version = _release_version(home)
    if version is None:
        result = await _capture([str(java), "-version"], merge_stderr=True)
        match = _JAVA_VERSION.search(result[1]) if result is not None else None
        version = match.group(1) if match else None
    return java_major(version) if version else None


_brew_prefix_cache: tuple[Path | None] | None = None
_KNOWN_BREW_PREFIXES = (Path("/opt/homebrew"), Path("/usr/local"))


async def _brew_prefix() -> Path | None:
    """Homebrew prefix, resolved once per process: `$HOMEBREW_PREFIX`, known dirs, `brew --prefix` last."""
    global _brew_prefix_cache
    if _brew_prefix_cache is None:
        _brew_prefix_cache = (await _resolve_brew_prefix(),)
    return _brew_prefix_cache[0]


async def _resolve_brew_prefix() -> Path | None:
    configured = os.environ.get("HOMEBREW_PREFIX")
    if configured:
        return Path(configured)
    for known in _KNOWN_BREW_PREFIXES:
        if executable_file(known / "bin" / "brew"):
            return known
    brew = shutil.which("brew")
    if brew is None:
        return None
    result = await _capture([brew, "--prefix"], merge_stderr=False)
    if result is None or result[0] != 0 or not result[1].strip():
        return None
    return Path(result[1].strip())


async def brew_jdk_home(major: int) -> str | None:
    """Home of Homebrew's keg-only `openjdk@<major>`, which `java_home` cannot see; None if absent."""
    prefix = await _brew_prefix()
    if prefix is None:
        return None
    home = prefix / "opt" / f"openjdk@{major}" / "libexec" / "openjdk.jdk" / "Contents" / "Home"
    return str(home) if executable_file(home / "bin" / "java") else None


async def jdk_for_spark(version: str) -> str | None:
    """JAVA_HOME for a Spark version, or None when no compatible JDK is installed.

    Order: `$JAVA_HOME` if it points to an accepted major, then per major the discovered JDK
    (`java_home -v` on macOS, `<jvm root>` on Linux), then the Homebrew keg (macOS only).
    """
    candidates = jdk_candidates(version)
    configured = os.environ.get("JAVA_HOME")
    if configured and await _home_major(configured) in candidates:
        return configured
    for major in candidates:
        home = await jdk_home(major) or (None if _is_linux() else await brew_jdk_home(major))
        if home is not None:
            return home
    return None


async def _uv_version(uv: str) -> str | None:
    result = await _capture([uv, "--version"], merge_stderr=True)
    if result is None or result[0] != 0:
        return None
    parts = result[1].split()
    return parts[1] if len(parts) > 1 else None


async def _java_version(java_home: str | None) -> str | None:
    """Version of the JVM Spark will actually use: `$JAVA_HOME/bin/java`, else the one on PATH."""
    candidate = Path(java_home) / "bin" / "java" if java_home else None
    java = str(candidate) if candidate and executable_file(candidate) else shutil.which("java")
    if java is None:
        return None
    result = await _capture([java, "-version"], merge_stderr=True)
    if result is None or result[0] != 0:
        return None
    match = _JAVA_VERSION.search(result[1])
    return match.group(1) if match else None


async def check_prereqs() -> Prereqs:
    uv = find_uv()
    uv_version = await _uv_version(uv) if uv else None
    java_home = await resolve_java_home()
    java_version = await _java_version(java_home)
    jdks = await list_jdks()
    major = java_major(java_version) if java_version else None
    return Prereqs(
        uv_found=uv is not None,
        uv_version=uv_version,
        java_version=java_version,
        java_ok=major is not None and major >= MIN_JAVA,
        java_home=java_home,
        jdks=tuple(jdks),
        spark3_ok=await jdk_for_spark("3") is not None,
        spark4_ok=await jdk_for_spark("4") is not None,
    )
