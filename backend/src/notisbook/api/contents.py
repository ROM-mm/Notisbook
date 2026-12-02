"""Contents API: list, read, save, create notebooks; rename and delete any visible file or folder under the root."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from ..kernels.service import KernelService, PathInUse
from ..notebooks.store import NotebookStore, StoreError
from ..security import require_token
from .errors import http_error
from .notebooks_root import require_root_generation


def get_store(request: Request) -> NotebookStore:
    return request.app.state.store


Store = Annotated[NotebookStore, Depends(get_store)]

OPEN_KERNEL_MESSAGE = "Path is in use by a running session"


def get_kernels(request: Request) -> KernelService:
    return request.app.state.kernels


Kernels = Annotated[KernelService, Depends(get_kernels)]


class CreateBody(BaseModel):
    type: Literal["notebook", "directory"] = "notebook"


class RenameBody(BaseModel):
    new_path: str


router = APIRouter(prefix="/api/contents", dependencies=[Depends(require_token)])
Guard = [Depends(require_root_generation)]


@router.get("")
def list_contents(store: Store, path: str = "") -> list[dict[str, Any]]:
    try:
        return [e.to_dict() for e in store.list_dir(path)]
    except StoreError as exc:
        raise http_error(exc) from exc


@router.get("/{path:path}")
def read_notebook(path: str, store: Store) -> Any:
    try:
        return store.read_notebook(path)
    except StoreError as exc:
        raise http_error(exc) from exc


@router.put("/{path:path}", dependencies=Guard)
def save_notebook(path: str, store: Store, notebook: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    try:
        return store.write_notebook(path, notebook, must_exist=True).to_dict()
    except StoreError as exc:
        raise http_error(exc) from exc


@router.post("/{path:path}", status_code=201, dependencies=Guard)
def create_item(path: str, store: Store, body: CreateBody | None = None) -> dict[str, Any]:
    try:
        return store.create(path, (body or CreateBody()).type).to_dict()
    except StoreError as exc:
        raise http_error(exc) from exc


@router.patch("/{path:path}", dependencies=Guard)
async def rename_item(path: str, body: RenameBody, store: Store, kernels: Kernels) -> dict[str, Any]:
    """Renomeia e re-chaveia kernels e terminais do caminho (a sessão segue viva com o caminho novo).

    409 com a mensagem de sempre quando algo sob o caminho não pode ser re-chaveado agora; é passageiro.
    """
    # Checagens e barreira no event loop (onde `_sessions` muda); só o I/O vai para a threadpool.
    try:
        old = store.clean(path)
        new = store.clean(body.new_path)
        targets = store.blocking_paths(path)
    except StoreError as exc:
        raise http_error(exc) from exc
    try:
        with kernels.rename_barrier(old, targets):
            try:
                entry = await run_in_threadpool(store.rename, path, body.new_path)
            except StoreError as exc:
                raise http_error(exc) from exc
            # Sem await entre o rename e o re-chaveamento: ninguém vê o caminho novo com a sessão no antigo.
            kernels.rekey_paths(old, new, store.resolve, store.root)
    except PathInUse as exc:
        raise HTTPException(409, OPEN_KERNEL_MESSAGE) from exc
    return entry.to_dict()


@router.delete("/{path:path}", status_code=204, dependencies=Guard)
async def delete_item(path: str, store: Store, kernels: Kernels) -> Response:
    try:
        blocked = kernels.has_session_under(store.blocking_paths(path))
    except StoreError as exc:
        raise http_error(exc) from exc
    if blocked:
        raise HTTPException(409, OPEN_KERNEL_MESSAGE)
    try:
        await run_in_threadpool(store.delete, path)
    except StoreError as exc:
        raise http_error(exc) from exc
    return Response(status_code=204)
