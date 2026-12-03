"""Terminais por notebook e da raiz do FILES: REST (criar, listar, reiniciar, encerrar) e o canal WebSocket de cada sessão.

Canal: frames BINÁRIOS são dados do terminal (entrada e saída); frames TEXTO são controle JSON.
"""

import asyncio
import contextlib
import json
import logging
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel, Field, model_validator

from ..kernels.service import (
    RUNTIME_NOT_INSTALLED_CODE,
    RUNTIME_NOT_INSTALLED_MESSAGE,
    DockerRuntimeError,
    KernelNotFound,
    RuntimeNotInstalled,
)
from ..notebooks.store import StoreError
from ..security import guard_websocket, require_token, require_trusted_host
from ..terminals.docker import TerminalDockerError
from ..terminals.pty import DEFAULT_COLS, DEFAULT_ROWS, MAX_DIMENSION, PtyClosedError
from ..terminals.service import (
    LIMIT_CODE,
    MAX_INPUT_FRAME,
    TerminalLimit,
    TerminalNotFound,
    TerminalScope,
    TerminalService,
    TerminalUnavailable,
    TerminalViewer,
    valid_notebook,
)
from .notebooks_root import check_root_generation

log = logging.getLogger(__name__)

WS_UNKNOWN_TERMINAL = 4404


class CreateTerminalBody(BaseModel):
    """`scope="notebook"` (padrão) exige `notebook` e `kernel_name`; `scope="root"` aceita só `rows`/`cols`."""

    scope: TerminalScope = "notebook"
    notebook: str | None = None
    kernel_name: str | None = None
    rows: int = Field(DEFAULT_ROWS, ge=1, le=MAX_DIMENSION)
    cols: int = Field(DEFAULT_COLS, ge=1, le=MAX_DIMENSION)

    @model_validator(mode="after")
    def _check_scope(self) -> "CreateTerminalBody":
        given = self.notebook is not None and self.kernel_name is not None
        if self.scope == "notebook" and not given:
            raise ValueError("notebook e kernel_name são obrigatórios no escopo notebook")
        if self.scope == "root" and (self.notebook is not None or self.kernel_name is not None):
            raise ValueError("o escopo root não aceita notebook nem kernel_name")
        return self


class RestartTerminalsBody(BaseModel):
    scope: TerminalScope = "notebook"
    notebook: str | None = None
    kernel_name: str | None = None


router = APIRouter(prefix="/api", dependencies=[Depends(require_token), Depends(require_trusted_host)])
ws_router = APIRouter(prefix="/api")


def get_terminals(request: Request) -> TerminalService:
    return request.app.state.terminals


Terminals = Annotated[TerminalService, Depends(get_terminals)]


def _detail(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def _check_notebook(value: str) -> None:
    if not valid_notebook(value):
        raise HTTPException(422, _detail("invalid_notebook", "Notebook inválido"))


def _notebook_key(request: Request, value: str) -> str:
    """Chave do notebook como o rename a usa (caminho limpo); valores que não são caminho ficam como vieram."""
    try:
        return request.app.state.store.clean(value)
    except StoreError:
        return value


def _refuse_mutating(request: Request, kernel_name: str) -> None:
    """Mesma recusa de `POST /api/sessions`: runtime com bibliotecas/instalação em andamento."""
    state = request.app.state
    resolved = state.kernels.resolve_kernel_name(kernel_name)
    if state.installer.is_mutating(resolved, "packages"):
        raise HTTPException(409, "Libraries of this Spark version are being changed; try again when the job ends")
    if state.duckdb.is_kernel_busy(resolved):
        raise HTTPException(409, "This DuckDB version is being installed or its libraries are being changed; try again when the job ends")


def _http_error(exc: Exception) -> HTTPException:
    """Traduz as recusas do serviço para HTTP: `detail = {code, message}` (404 de kernel como em /api/sessions)."""
    if isinstance(exc, KernelNotFound):
        return HTTPException(404, f"Kernel not found: {exc}")
    if isinstance(exc, RuntimeNotInstalled):
        return HTTPException(409, _detail(RUNTIME_NOT_INSTALLED_CODE, RUNTIME_NOT_INSTALLED_MESSAGE))
    if isinstance(exc, TerminalLimit):
        return HTTPException(409, _detail(LIMIT_CODE, exc.message))
    if isinstance(exc, DockerRuntimeError):
        return HTTPException(exc.status_code, exc.message)
    if isinstance(exc, (TerminalDockerError, TerminalUnavailable)):
        return HTTPException(exc.status_code, _detail(exc.code, exc.message))
    raise exc


_SERVICE_ERRORS = (
    KernelNotFound,
    RuntimeNotInstalled,
    DockerRuntimeError,
    TerminalLimit,
    TerminalDockerError,
    TerminalUnavailable,
)


@router.get("/terminals")
async def list_terminals(
    request: Request, terminals: Terminals, notebook: str | None = None, scope: TerminalScope | None = None
) -> list[dict[str, str | None]]:
    """Sem filtro lista todos; `?scope=root` só o shell da raiz; `?notebook=` só os do notebook."""
    if scope == "root" and notebook is not None:
        raise HTTPException(422, _detail("invalid_scope", "O escopo root não aceita notebook"))
    return terminals.list_terminals(None if notebook is None else _notebook_key(request, notebook), scope)


@router.post("/terminals", status_code=201)
async def create_terminal(
    body: CreateTerminalBody,
    request: Request,
    terminals: Terminals,
    x_notisbook_root_generation: Annotated[str | None, Header()] = None,
) -> dict[str, str | None]:
    check_root_generation(request, x_notisbook_root_generation)
    root = request.app.state.store.root
    if body.scope == "root":
        # O shell da raiz não tem runtime: não há pacotes a proteger.
        try:
            return await terminals.create_root(root, body.rows, body.cols)
        except _SERVICE_ERRORS as exc:
            raise _http_error(exc) from exc
    assert body.notebook is not None and body.kernel_name is not None  # garantido pelo validador do corpo
    _check_notebook(body.notebook)
    # Sem await entre esta recusa e a reserva que `create` faz em seguida: nenhuma troca de pacotes passa no intervalo.
    _refuse_mutating(request, body.kernel_name)
    try:
        return await terminals.create(_notebook_key(request, body.notebook), body.kernel_name, root, body.rows, body.cols)
    except _SERVICE_ERRORS as exc:
        raise _http_error(exc) from exc


@router.post("/terminals/restart")
async def restart_terminals(body: RestartTerminalsBody, request: Request, terminals: Terminals) -> dict[str, Any]:
    """Reinicia os terminais do notebook no runtime `kernel_name`; os ids permanecem. O shell da raiz não reinicia."""
    if body.scope == "root":
        raise HTTPException(422, _detail("invalid_scope", "O shell da raiz não tem runtime para reiniciar"))
    if body.notebook is None or body.kernel_name is None:
        raise HTTPException(422, _detail("invalid_notebook", "notebook e kernel_name são obrigatórios"))
    _check_notebook(body.notebook)
    _refuse_mutating(request, body.kernel_name)
    try:
        restarted, failed = await terminals.restart(_notebook_key(request, body.notebook), body.kernel_name)
    except _SERVICE_ERRORS as exc:
        raise _http_error(exc) from exc
    return {"restarted": restarted, "failed": failed}


@router.delete("/terminals/{terminal_id}", status_code=204)
async def delete_terminal(terminal_id: str, terminals: Terminals) -> None:
    try:
        await terminals.delete(terminal_id)
    except TerminalNotFound as exc:
        raise HTTPException(404, _detail("terminal_not_found", "Terminal not found")) from exc


@router.delete("/terminals", status_code=204)
async def delete_notebook_terminals(
    request: Request,
    terminals: Terminals,
    notebook: Annotated[str | None, Query(min_length=1)] = None,
    scope: TerminalScope | None = None,
) -> None:
    """Encerra todos os terminais do notebook (`?notebook=`) ou do shell da raiz (`?scope=root`); idempotente."""
    if scope == "root" and notebook is None:
        await terminals.delete_root()
    elif notebook is not None and scope != "root":
        await terminals.delete_notebook(_notebook_key(request, notebook))
    else:
        raise HTTPException(422, _detail("invalid_scope", "Informe notebook ou scope=root"))


_PUMP_DRAIN_S = 0.5


@ws_router.websocket("/terminals/{terminal_id}/channel")
async def terminal_channel(websocket: WebSocket, terminal_id: str) -> None:
    if not await guard_websocket(websocket):
        return
    terminals: TerminalService = websocket.app.state.terminals
    try:
        viewer = terminals.attach(terminal_id)
    except TerminalNotFound:
        # Accept first: closing before the handshake completes surfaces as HTTP 403.
        await websocket.accept()
        await websocket.close(code=WS_UNKNOWN_TERMINAL)
        return
    pump: asyncio.Task[None] | None = None
    client_left = True
    try:
        await websocket.accept()
        pump = asyncio.create_task(_pump(websocket, viewer))
        receiver = asyncio.create_task(_receive(websocket, terminals, terminal_id, viewer))
        await asyncio.wait({pump, receiver}, return_when=asyncio.FIRST_COMPLETED)
        if receiver.done() and not receiver.cancelled() and receiver.exception() is None:
            client_left = receiver.result()
        receiver.cancel()
        await asyncio.gather(receiver, return_exceptions=True)
    finally:
        terminals.detach(terminal_id, viewer)
        if pump is not None:
            if not client_left:
                # Sessão encerrada: o receptor pode terminar antes do `exit`; dá ao pump um instante para entregá-lo.
                await asyncio.wait({pump}, timeout=_PUMP_DRAIN_S)
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
        with contextlib.suppress(Exception):
            await websocket.close()


async def _pump(websocket: WebSocket, viewer: TerminalViewer) -> None:
    """Entrega, em ordem, saída (binário), controle (JSON texto) e o close final ao cliente."""
    try:
        while True:
            kind, payload = await viewer.next()
            if kind == "bin":
                await websocket.send_bytes(payload)
            elif kind == "json":
                await websocket.send_text(json.dumps(payload))
            else:
                await websocket.close(code=payload)
                return
    except (WebSocketDisconnect, RuntimeError):
        return


async def _receive(websocket: WebSocket, terminals: TerminalService, terminal_id: str, viewer: TerminalViewer) -> bool:
    """Lê o cliente até o fim do canal; True se o cliente desconectou, False se a sessão terminou."""
    try:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return True
            raw_bytes, raw_text = message.get("bytes"), message.get("text")
            if raw_bytes is not None:
                if len(raw_bytes) > MAX_INPUT_FRAME:
                    viewer.push_json({"type": "error", "code": "frame_too_large"})
                    continue
                await terminals.write(terminal_id, raw_bytes)
            elif raw_text is not None:
                _control(terminals, terminal_id, viewer, raw_text)
    except WebSocketDisconnect:
        return True
    except (RuntimeError, TerminalNotFound, PtyClosedError):
        return False


def _control(terminals: TerminalService, terminal_id: str, viewer: TerminalViewer, raw: str) -> None:
    """Mensagem de controle do cliente; só `resize` existe. Entrada inválida vira `error`, sem derrubar o canal."""
    if len(raw) > MAX_INPUT_FRAME:
        viewer.push_json({"type": "error", "code": "frame_too_large"})
        return
    try:
        message = json.loads(raw)
        if message["type"] != "resize":
            raise ValueError
        rows, cols = message["rows"], message["cols"]
        if not (isinstance(rows, int) and isinstance(cols, int)) or isinstance(rows, bool) or isinstance(cols, bool):
            raise TypeError
        terminals.resize(terminal_id, rows, cols)
    except (ValueError, KeyError, TypeError):
        viewer.push_json({"type": "error", "code": "bad_message"})
