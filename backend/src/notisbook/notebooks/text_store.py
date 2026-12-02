"""Leitura, gravação e criação de arquivos de texto sob a raiz, separada do store de `.ipynb`.

Reaproveita a resolução de caminho e a gravação atômica do `NotebookStore`; `.ipynb` nunca
passa por aqui. Erros são `StoreError` com o status HTTP que a API deve devolver.
"""

import posixpath
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .store import Conflict, InvalidPath, NotebookStore, NotFound, StoreError

ALLOWED_SUFFIXES = frozenset({".txt", ".sql", ".yaml", ".yml", ".json", ".py"})
EDITABLE_LIMIT = 2 * 1024 * 1024  # acima disso (ou fora de UTF-8) o arquivo abre só leitura
HARD_LIMIT = 20 * 1024 * 1024  # acima disso nem a leitura é servida

PIPELINE_NAMES = frozenset({"spark-pipeline.yml", "spark-pipeline.yaml"})
PIPELINE_TEMPLATE = """\
# Spark Declarative Pipeline (SDP)
name: my_pipeline
libraries:
  - glob:
      include: transformations/**
storage: file:///tmp/my_pipeline/storage
"""
TEMPLATES = {
    ".sql": "-- Escreva a consulta aqui\n",
    ".py": '"""Descreva o módulo aqui."""\n',
    ".json": "{}\n",
    ".yaml": "# Descreva a configuração aqui\n",
    ".yml": "# Descreva a configuração aqui\n",
    ".txt": "",
}


class UnsupportedFile(StoreError):
    status_code = 415


class TooLarge(StoreError):
    status_code = 413


class ReadOnlyFile(StoreError):
    status_code = 422


@dataclass(frozen=True)
class TextFile:
    path: str
    content: str
    readonly: bool
    size: int
    mtime: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TextFileStore:
    def __init__(self, store: NotebookStore) -> None:
        self._store = store

    def _target(self, rel: str) -> Path:
        """Resolve dentro da raiz e aceita só segmentos visíveis e extensões permitidas."""
        norm = self._store._clean(rel)  # noqa: SLF001 - reaproveita a checagem de caminho do store
        if norm == "." or any(part.startswith(".") for part in norm.split("/")):
            raise InvalidPath("Hidden or empty paths are not allowed")
        target = self._store.resolve(norm)
        if posixpath.splitext(norm)[1].lower() not in ALLOWED_SUFFIXES:
            raise UnsupportedFile("File type is not supported")
        return target

    def _existing(self, rel: str) -> Path:
        target = self._target(rel)
        if not target.exists():
            raise NotFound(rel)
        if not target.is_file():
            raise InvalidPath("Not a file")
        return target

    def _describe(self, target: Path, content: str, readonly: bool) -> TextFile:
        st = target.stat()
        return TextFile(self._store._relpath(target), content, readonly, st.st_size, st.st_mtime)  # noqa: SLF001

    def read(self, rel: str) -> TextFile:
        target = self._existing(rel)
        size = target.stat().st_size
        if size > HARD_LIMIT:
            raise TooLarge("File is too large to open")
        raw = target.read_bytes()
        try:
            text, readonly = raw.decode("utf-8"), size > EDITABLE_LIMIT
        except UnicodeDecodeError:
            text, readonly = raw.decode("utf-8", errors="replace"), True
        return self._describe(target, text, readonly)

    def write(self, rel: str, content: str) -> TextFile:
        """Grava por cima (última escrita vence), de forma atômica; recusa arquivo só leitura."""
        target = self._existing(rel)
        try:
            data = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ReadOnlyFile("Content is not valid text") from exc
        if len(data) > EDITABLE_LIMIT:
            raise TooLarge("Content exceeds the editable size limit")
        if target.stat().st_size > EDITABLE_LIMIT:
            raise ReadOnlyFile("File is read-only (too large)")
        try:
            target.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ReadOnlyFile("File is read-only (not UTF-8)") from exc
        self._store._atomic_write(target, content)  # noqa: SLF001
        return self._describe(target, content, False)

    def create(self, rel: str) -> TextFile:
        target = self._target(rel)
        if target.exists():
            raise Conflict("Already exists")
        if not target.parent.is_dir():
            raise NotFound("Parent directory does not exist")
        suffix = target.suffix.lower()
        content = PIPELINE_TEMPLATE if target.name.lower() in PIPELINE_NAMES else TEMPLATES[suffix]
        self._store._atomic_write(target, content)  # noqa: SLF001
        return self._describe(target, content, False)
