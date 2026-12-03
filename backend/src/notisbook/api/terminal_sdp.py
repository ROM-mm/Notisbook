"""Rotas loopback do shim `spark-pipelines` dos terminais: `prepare` monta o run e `finish` o encerra.

Não são rotas da UI: aceitam só o token por sessão de terminal (`require_sdp_token`), vindo do loopback. As recusas
saem como `detail = {code, message}` com a mensagem em pt-BR, que o shim imprime no terminal.
"""

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..security import (
    SdpGrant,
    require_loopback_client,
    require_sdp_token,
    require_trusted_host,
)
from ..terminals.sdp_launcher import MAX_ARGS, SdpRefused, SdpRuns

router = APIRouter(
    prefix="/api/terminal-sdp",
    dependencies=[Depends(require_sdp_token), Depends(require_trusted_host), Depends(require_loopback_client)],
)


class PrepareBody(BaseModel):
    cwd: str = Field(max_length=4096)
    argv: list[str] = Field(max_length=MAX_ARGS)
    pid: int = Field(gt=0)


class FinishBody(BaseModel):
    run_id: str = Field(max_length=64)
    exit_code: int | None = None


def get_sdp(request: Request) -> SdpRuns:
    return request.app.state.terminal_sdp


Sdp = Annotated[SdpRuns, Depends(get_sdp)]
Grant = Annotated[SdpGrant, Depends(require_sdp_token)]


@router.post("/prepare")
async def prepare(body: PrepareBody, sdp: Sdp, grant: Grant) -> dict[str, str]:
    """Valida o pedido do shim e devolve `run_id`, `run_dir`, `properties`, `s3a_file` e `site_dir` do run."""
    try:
        return await asyncio.to_thread(sdp.prepare, grant.session_id, body.cwd, body.argv, body.pid)
    except SdpRefused as exc:
        raise HTTPException(exc.status_code, {"code": exc.code, "message": exc.message}) from exc


@router.post("/finish")
async def finish(body: FinishBody, sdp: Sdp, grant: Grant) -> dict[str, Any]:
    """Encerra o run: apaga o `run_dir` (e a credencial) e libera a vez do próximo; idempotente."""
    await asyncio.to_thread(sdp.finish, grant.session_id, body.run_id)
    return {"ok": True}
