/**
 * Deploy de projeto SDP (Spark Declarative Pipelines) para o storage local: `POST /api/sdp/deploy`.
 * O progresso é o job comum (`GET /api/jobs/{id}` e WS `/api/jobs/{id}/events`), com as fases de `phases`.
 * Erros síncronos chegam como `detail = {code, message}` com `message` pronta para exibir (`ApiError.message`).
 */
import { request } from "./http";

/** Fases do job de deploy, na ordem em que rodam. */
export type SdpDeployPhase = "validate" | "buckets" | "upload" | "cleanup";

export interface SdpDeployAccepted {
  job_id: string;
  /** Destino do deploy (`s3://bucket/prefixo`). */
  target: string;
  /** Nome original do spec do pipeline. */
  spec: string;
  /** Total de arquivos enviados (spec + transformações). */
  files: number;
  phases: SdpDeployPhase[];
}

/**
 * Publica o projeto SDP da pasta `path` (relativa à raiz do FILES; `""` = a raiz). 202 com o job;
 * 422 projeto inválido/destino recusado, 400/403/404 caminho, 409 deploy em andamento/raiz trocada, 503 storage/catálogo.
 */
export function deploySdpProject(path: string): Promise<SdpDeployAccepted> {
  return request<SdpDeployAccepted>("/api/sdp/deploy", { method: "POST", body: { path } });
}
