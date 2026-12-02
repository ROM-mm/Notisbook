/**
 * Terminais por notebook (`/api/terminals`). Erros de domínio chegam como
 * `ApiError` com `code` (`detail: {code, message}`): `runtime_not_installed`,
 * `terminal_limit`, `glue_container_*`, `glue_root_unmounted`, `invalid_notebook`,
 * `terminal_shutting_down`, `docker_unavailable`, `terminal_unavailable`,
 * `terminal_not_found`, `root_changed`. "Kernel not found" (404) vem como string.
 * O cabeçalho `X-Notisbook-Root-Generation` sai em todo request (`api/http.ts`).
 */
import { encodePath, request } from "./http";

/** Sessão de terminal viva no backend. */
export interface TerminalInfo {
  id: string;
  /** Caminho do notebook dono (relativo à raiz do FILES). */
  notebook: string;
  kernel_name: string;
  /** Rótulo do runtime do env ativado no shell, ex.: `spark-4.1.4`. */
  runtime: string;
  /** Diretório inicial (raiz do FILES; no Glue, o mesmo caminho dentro do container). */
  cwd: string;
}

export interface CreateTerminalParams {
  notebook: string;
  kernelName: string;
  rows?: number;
  cols?: number;
}

export interface RestartTerminalsResult {
  /** Reiniciados no runtime novo; os ids são os mesmos. */
  restarted: TerminalInfo[];
  /** Encerrados porque o relançamento falhou. */
  failed: { id: string; code: string }[];
}

export function listTerminals(notebook?: string, signal?: AbortSignal): Promise<TerminalInfo[]> {
  return request<TerminalInfo[]>("/api/terminals", { query: { notebook }, signal });
}

export function createTerminal(params: CreateTerminalParams): Promise<TerminalInfo> {
  const { notebook, kernelName, rows, cols } = params;
  return request<TerminalInfo>("/api/terminals", {
    method: "POST",
    body: { notebook, kernel_name: kernelName, ...(rows ? { rows } : {}), ...(cols ? { cols } : {}) },
  });
}

/** Reinicia todos os terminais do notebook no runtime `kernelName` (ids mantidos). */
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

/** Encerra todos os terminais do notebook; idempotente (204 também sem terminais). */
export function deleteNotebookTerminals(notebook: string, opts: { keepalive?: boolean } = {}): Promise<void> {
  return request<void>("/api/terminals", { method: "DELETE", query: { notebook }, keepalive: opts.keepalive });
}
