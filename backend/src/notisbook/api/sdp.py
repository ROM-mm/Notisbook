"""Deploy de projetos SDP (`spark-pipelines`) pelo FILES: `POST /api/sdp/deploy` valida e abre um job com fases.

Contrato com o frontend: 202 `{job_id, target, spec, files, phases}`; o progresso vem de `GET /api/jobs/{job_id}` e do
WebSocket `/api/jobs/{job_id}/events` (eventos `{phase, line, progress}`, `phase` em `phases` e, no fim, `done`).
Com `dry_run: true` a rota só simula: 200 `{dry_run, target, spec, files, to_delete, first_deploy, manifest}` com as
mesmas recusas, sem criar bucket, enviar, apagar nem reservar o destino, e `fingerprint` (hash do que a prévia mostra).
O POST real aceita `fingerprint` opcional: se vier e não bater com o recalculado (projeto ou manifesto do destino
mudou) → 409 `deploy_preview_stale`; sem ele, o deploy segue como antes. `fingerprint` malformado (não é um hash
hexadecimal de 64 caracteres) → 422 de validação do FastAPI, antes de qualquer checagem do projeto. Recusas são `detail = {code, message}` com a
mensagem em pt-BR (422 de projeto/destino, 409 de estado ou destino com dados alheios, 503 de storage).
"""

import asyncio
import hmac
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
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
    dry_run: bool = False
    fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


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


@router.post("/deploy", status_code=202, responses={200: {"description": "Prévia (`dry_run`): nada foi enviado."}})
async def deploy_project(
    body: DeployBody,
    request: Request,
    response: Response,
    x_notisbook_root_generation: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    """Valida o projeto e o destino (422/409 se recusar) e inicia o job; com `dry_run` devolve só a prévia (200)."""
    check_root_generation(request, x_notisbook_root_generation)
    state = request.app.state
    project = _project_dir(state.store, body.path)
    connection = _connection(request)
    registry: JobRegistry = state.jobs
    try:
        plan = await asyncio.to_thread(deploy.plan, project, state.settings.home)
        if body.dry_run:
            deploy.ensure_free(plan)
            target = await asyncio.to_thread(deploy.inspect_target, connection, plan)
            response.status_code = 200
            return {
                "dry_run": True,
                "target": plan.target_uri,
                "spec": plan.spec_name,
                "files": [item.key for item in plan.files],
                "to_delete": target.to_delete(plan),
                "first_deploy": target.first_deploy,
                "manifest": deploy.MANIFEST_NAME,
                "fingerprint": deploy.fingerprint(plan, target),
            }
        deploy.acquire(plan)
    except deploy.DeployError as exc:
        raise _error(exc.status_code, exc.code, exc.message) from None
    try:
        target = await asyncio.to_thread(deploy.inspect_target, connection, plan)
        if body.fingerprint is not None and not hmac.compare_digest(body.fingerprint, deploy.fingerprint(plan, target)):
            raise _error(
                409,
                "deploy_preview_stale",
                "o projeto ou o destino mudou depois da prévia; revise a prévia de novo antes de publicar",
            )
        job = registry.create("sdp-deploy", project.name)
    except deploy.DeployError as exc:
        deploy.release(plan)
        raise _error(exc.status_code, exc.code, exc.message) from None
    except BaseException:
        deploy.release(plan)
        raise
    task = asyncio.ensure_future(deploy.execute(job, plan, connection, target))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {
        "job_id": job.id,
        "target": plan.target_uri,
        "spec": plan.spec_name,
        "files": len(plan.files),
        "phases": list(deploy.PHASES),
    }
