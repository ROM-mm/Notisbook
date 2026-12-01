"""Lock de arquivo por integração (`<home>/run/integration-<key>.lock`) que serializa o CLI e o app.

Usa `flock`: o SO libera o lock quando o processo morre, então não há lock órfão. O CLI não espera
(`wait_s=0`: falha na hora com `LockBusyError`); o app espera até `APP_WAIT_S`.
"""

import fcntl
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..api.lifecycle import RUN_DIR
from .catalog import Integration

APP_WAIT_S = 30.0
_POLL_S = 0.2


class LockBusyError(Exception):
    """Outro processo (CLI ou app) está operando a integração."""


def lock_path(integration: Integration, home: Path) -> Path:
    return home / RUN_DIR / f"integration-{integration.key}.lock"


@contextmanager
def integration_lock(integration: Integration, home: Path, *, wait_s: float = 0.0) -> Iterator[None]:
    """Segura o lock exclusivo da integração no bloco; `LockBusyError` se não obtido em `wait_s` segundos."""
    path = lock_path(integration, home)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockBusyError(f"operação em andamento para a integração {integration.key}") from None
                time.sleep(_POLL_S)
        yield
    finally:
        # Fechar o descritor solta o flock.
        os.close(fd)
