"""Text files API: read (with `readonly`), overwrite and create `.txt .sql .yaml .yml .json .py` under the root."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ..notebooks.store import NotebookStore, StoreError
from ..notebooks.text_store import TextFileStore
from ..security import require_token
from .notebooks_root import require_root_generation


def get_text_store(request: Request) -> TextFileStore:
    # A raiz pode ser trocada em runtime (`app.state.store` é substituído), então o wrapper é por requisição.
    store: NotebookStore = request.app.state.store
    return TextFileStore(store)


TextStore = Annotated[TextFileStore, Depends(get_text_store)]


def _http(exc: StoreError) -> HTTPException:
    return HTTPException(exc.status_code, str(exc) or type(exc).__name__)


class WriteBody(BaseModel):
    content: str


router = APIRouter(prefix="/api/text-files", dependencies=[Depends(require_token)])
Guard = [Depends(require_root_generation)]


@router.get("/{path:path}")
def read_text_file(path: str, store: TextStore) -> dict[str, Any]:
    try:
        return store.read(path).to_dict()
    except StoreError as exc:
        raise _http(exc) from exc


@router.put("/{path:path}", dependencies=Guard)
def write_text_file(path: str, body: WriteBody, store: TextStore) -> dict[str, Any]:
    try:
        return store.write(path, body.content).to_dict()
    except StoreError as exc:
        raise _http(exc) from exc


@router.post("/{path:path}", status_code=201, dependencies=Guard)
def create_text_file(path: str, store: TextStore) -> dict[str, Any]:
    try:
        return store.create(path).to_dict()
    except StoreError as exc:
        raise _http(exc) from exc
