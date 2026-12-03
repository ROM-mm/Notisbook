/**
 * Deploy de projeto SDP (Spark Declarative Pipelines) para o storage local: `POST /api/sdp/deploy`.
 * Com `dry_run: true` é só a prévia (200, sem efeito, com as mesmas recusas do deploy real); sem ele, o deploy (202 com o job).
 * O deploy real leva o `fingerprint` da prévia confirmada: se o projeto ou o destino mudou depois dela, o backend
 * recusa com 409 `deploy_preview_stale` e não envia nada, para nunca publicar algo diferente do que o usuário viu.
 * O andamento é o job comum (`GET /api/jobs/{id}` e WS `/api/jobs/{id}/events`).
 * Erros síncronos chegam como `detail = {code, message}` com `message` pronta para exibir (`ApiError.message`).
 * Os tipos trazem só os campos que a UI usa; o backend devolve mais (arquivos, sobras, manifesto).
 */
import { request } from "./http";

/** Prévia do deploy (`dry_run: true`), sem efeito nenhum. */
export interface SdpDeployPreview {
  dry_run: true;
  /** Destino do deploy (`s3://bucket/prefixo`). */
  target: string;
  /** Impressão da prévia (destino + arquivos + sobras); devolvida no deploy real para amarrá-lo ao que foi confirmado. */
  fingerprint: string;
}

/** `detail.code` do 409 do deploy real quando o `fingerprint` não bate mais com o projeto/destino atual. */
export const SDP_DEPLOY_PREVIEW_STALE = "deploy_preview_stale";

export interface SdpDeployAccepted {
  job_id: string;
  /** Destino do deploy (`s3://bucket/prefixo`). */
  target: string;
}

/**
 * Prévia do deploy do projeto SDP da pasta `path` (relativa à raiz do FILES; `""` = a raiz). 200 sem efeito;
 * aplica todas as recusas do deploy real (422 projeto inválido/destino recusado, 409 destino com objetos alheios ou
 * manifesto inválido, 400/403/404 caminho, 503 storage/catálogo).
 */
export function previewSdpDeploy(path: string): Promise<SdpDeployPreview> {
  return request<SdpDeployPreview>("/api/sdp/deploy", { method: "POST", body: { path, dry_run: true } });
}

/**
 * Publica o projeto SDP da pasta `path` (relativa à raiz do FILES; `""` = a raiz) com o `fingerprint` da prévia
 * confirmada. 202 com o job; 422 projeto inválido/destino recusado, 400/403/404 caminho, 409 deploy em andamento/raiz
 * trocada/destino recusado/prévia vencida (`deploy_preview_stale`), 503 storage/catálogo.
 */
export function deploySdpProject(path: string, fingerprint: string): Promise<SdpDeployAccepted> {
  return request<SdpDeployAccepted>("/api/sdp/deploy", { method: "POST", body: { path, dry_run: false, fingerprint } });
}
