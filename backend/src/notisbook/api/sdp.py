"""Deploy de projetos SDP (`spark-pipelines`) pelo FILES: `POST /api/sdp/deploy` valida e abre um job com fases.

Contrato com o frontend: 202 `{job_id, target, spec, files, phases}`; o progresso vem de `GET /api/jobs/{job_id}` e do
WebSocket `/api/jobs/{job_id}/events` (eventos `{phase, line, progress}`, `phase` em `phases` e, no fim, `done`).
Recusas são `detail = {code, message}` com a mensagem em pt-BR (422 de projeto/destino, 409 de estado, 503 de storage).
"""

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from ..jobs import JobRegistry
from ..notebooks.store import NotebookStore, StoreError
from ..notislake import objectstore
from ..notislake.objectstore import Connection
from ..notislake.settings_store import ConfigInvalid
from ..sdp import deploy
from ..security import require_token, require_trusted_host
from .notebooks_root import check_root_generation

router = APIRouter(prefix="/api/sdp", dependencies=[Depends(require_token), Depends(require_trusted_host)])

# Referência às tarefas em andamento: o loop só guarda referência fraca e o job sumiria no meio do envio.
_tasks: set[asyncio.Task[None]] = set()


class DeployBody(BaseModel):
    """`path` é a pasta do projeto, relativa à raiz do FILES (como nas demais rotas de arquivos)."""

    path: str = Field(max_length=4096)


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code, detail={"code": code, "message": message})


def _project_dir(store: NotebookStore, path: str) -> Any:
    """Pasta do projeto dentro da raiz; recusa caminho fora dela, oculto, inexistente ou que não é pasta."""
    try:
        rel = store.clean(path)
        if store.is_hidden(rel.split("/")):
            raise _error(422, "invalid_path", "o caminho do projeto não pode ter pasta oculta")
        target = store.resolve(rel)
    except StoreError as exc:
        raise _error(exc.status_code, "invalid_path", "o caminho do projeto é inválido ou está fora da raiz") from None
    if not target.exists():
        raise _error(404, "project_not_found", "a pasta do projeto não existe")
    if not target.is_dir():
        raise _error(422, "not_a_directory", "o caminho do projeto não é uma pasta")
    return target


def _connection(request: Request) -> Connection:
    """Conexão do storage local; o deploy cria buckets e apaga sobras, o que o S3 externo (modo manual) não permite."""
    state = request.app.state
    try:
        connection = objectstore.resolve_from_app(state.settings.home, state.notislake)
    except ConfigInvalid:
        raise _error(409, "config_invalid", "a configuração manual do notislake está inválida; corrija ou remova-a") from None
    except objectstore.Unavailable:
        raise _error(503, "notislake_unavailable", "o storage local não está em execução") from None
    if connection.source == "manual":
        raise _error(409, "manual_mode_unsupported", "o deploy só é possível no storage local do Notisbook")
    return connection


@router.post("/deploy", status_code=202)
async def deploy_project(
    body: DeployBody,
    request: Request,
    x_notisbook_root_generation: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    """Valida o projeto e o destino (422 se recusar) e inicia o job; o envio acontece em segundo plano."""
    check_root_generation(request, x_notisbook_root_generation)
    state = request.app.state
    project = _project_dir(state.store, body.path)
    connection = _connection(request)
    try:
        plan = await asyncio.to_thread(deploy.plan, project, state.settings.home)
        deploy.acquire(plan)
    except deploy.DeployError as exc:
        raise _error(exc.status_code, exc.code, exc.message) from None
    registry: JobRegistry = state.jobs
    job = registry.create("sdp-deploy", project.name)
    task = asyncio.ensure_future(deploy.execute(job, plan, connection))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {
        "job_id": job.id,
        "target": plan.target_uri,
        "spec": plan.spec_name,
        "files": len(plan.files),
        "phases": list(deploy.PHASES),
    }
