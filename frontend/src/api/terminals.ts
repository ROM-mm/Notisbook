/**
 * Terminais (`/api/terminals`): os de cada notebook (no env do runtime dele) e o shell da raiz do
 * FILES (`scope: "root"`, sem runtime nem notebook). Erros de domínio chegam como `ApiError` com
 * `code` (`detail: {code, message}`): `runtime_not_installed`, `terminal_limit`, `glue_container_*`,
 * `glue_root_unmounted`, `invalid_notebook`, `invalid_scope`, `terminal_shutting_down`,
 * `docker_unavailable`, `terminal_unavailable`, `terminal_not_found`, `root_changed`, `path_busy`.
 * "Kernel not found" (404) vem como string. O cabeçalho `X-Notisbook-Root-Generation` sai em todo
 * request (`api/http.ts`).
 */
import { encodePath, request } from "./http";

/** A quem pertencem as sessões: um notebook ou a raiz do FILES (um dono só, sem runtime). */
export type TerminalOwner = { scope: "notebook"; notebook: string } | { scope: "root" };

/** Sessão de terminal viva no backend. */
export interface TerminalInfo {
  id: string;
  scope: TerminalOwner["scope"];
  /** Caminho do notebook dono (relativo à raiz do FILES); `null` no shell da raiz. */
  notebook: string | null;
  kernel_name: string | null;
  /** Rótulo do runtime do env ativado no shell, ex.: `spark-4.1.4`; `null` no shell da raiz. */
  runtime: string | null;
  /** Diretório inicial (raiz do FILES; no Glue, o mesmo caminho dentro do container). */
  cwd: string;
  /** Shell local lançado (`zsh`, `bash`); ausente no Glue, cujo shell roda no container. */
  shell?: string;
}

export interface TerminalSize {
  rows?: number;
  cols?: number;
}

export type CreateTerminalParams = ({ scope: "root" } | { scope: "notebook"; notebook: string; kernelName: string }) & TerminalSize;

/** Filtro das rotas de listagem/encerramento em lote pelo dono. */
function ownerQuery(owner: TerminalOwner): Record<string, string> {
  return owner.scope === "root" ? { scope: "root" } : { notebook: owner.notebook };
}

export interface RestartTerminalsResult {
  /** Reiniciados no runtime novo; os ids são os mesmos. */
  restarted: TerminalInfo[];
  /** Encerrados porque o relançamento falhou. */
  failed: { id: string; code: string }[];
}

/** Sessões vivas do dono (sem dono, todas). */
export function listTerminals(owner?: TerminalOwner, signal?: AbortSignal): Promise<TerminalInfo[]> {
  return request<TerminalInfo[]>("/api/terminals", { query: owner ? ownerQuery(owner) : undefined, signal });
}

export function createTerminal(params: CreateTerminalParams): Promise<TerminalInfo> {
  const { rows, cols } = params;
  const size = { ...(rows ? { rows } : {}), ...(cols ? { cols } : {}) };
  // O shell da raiz não leva notebook nem kernel_name: o backend recusa a mistura (422).
  const body =
    params.scope === "root"
      ? { scope: "root", ...size }
      : { notebook: params.notebook, kernel_name: params.kernelName, ...size };
  return request<TerminalInfo>("/api/terminals", { method: "POST", body });
}

/** Reinicia todos os terminais do notebook no runtime `kernelName` (ids mantidos); o shell da raiz não reinicia. */
export function restartNotebookTerminals(notebook: string, kernelName: string): Promise<RestartTerminalsResult> {
  return request<RestartTerminalsResult>("/api/terminals/restart", {
    method: "POST",
    body: { notebook, kernel_name: kernelName },
  });
}

/** Encerra um terminal; 404 `terminal_not_found` se já não existir. */
export function deleteTerminal(id: string, opts: { keepalive?: boolean } = {}): Promise<void> {
  return request<void>(`/api/terminals/${encodePath(id)}`, { method: "DELETE", keepalive: opts.keepalive });
}

/** Encerra todos os terminais do dono (notebook ou raiz); idempotente (204 também sem terminais). */
export function deleteOwnerTerminals(owner: TerminalOwner, opts: { keepalive?: boolean } = {}): Promise<void> {
  return request<void>("/api/terminals", { method: "DELETE", query: ownerQuery(owner), keepalive: opts.keepalive });
}
