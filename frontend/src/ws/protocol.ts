/** Protocolo WS v1 do canal de sessão (`/api/sessions/{id}/channel`), do stream de jobs e do canal de terminal. */
import type { Output } from "../api/nbformat";
import type { JobLogLine, KernelState } from "../api/types";
import type { CellLanguage } from "../state/notebook";

export const PROTOCOL_VERSION = 1;

// Cliente → servidor
export type ClientFrame =
  | { v: 1; type: "execute"; cell_id: string; code: string; language?: CellLanguage }
  | { v: 1; type: "interrupt" }
  | { v: 1; type: "restart" };

// Servidor → cliente
export interface StatusFrame {
  v: 1;
  type: "status";
  state: KernelState;
}
export interface ExecuteInputFrame {
  v: 1;
  type: "execute_input";
  cell_id: string;
  execution_count: number;
}
export interface OutputFrame {
  v: 1;
  type: "output";
  cell_id: string;
  output: Output;
}
export interface ClearOutputFrame {
  v: 1;
  type: "clear_output";
  cell_id: string;
  wait: boolean;
}
export interface ExecuteReplyFrame {
  v: 1;
  type: "execute_reply";
  cell_id: string;
  status: "ok" | "error" | "aborted";
  execution_count: number | null;
}
export interface ErrorFrame {
  v: 1;
  type: "error";
  code: string;
  message: string;
}

export type ServerFrame =
  | StatusFrame
  | ExecuteInputFrame
  | OutputFrame
  | ClearOutputFrame
  | ExecuteReplyFrame
  | ErrorFrame;

const SERVER_TYPES: ReadonlySet<string> = new Set([
  "status",
  "execute_input",
  "output",
  "clear_output",
  "execute_reply",
  "error",
]);

/** Valida o envelope `{v:1, type}`; frames desconhecidos viram `null`. */
export function parseServerFrame(raw: unknown): ServerFrame | null {
  if (!raw || typeof raw !== "object") return null;
  const f = raw as { v?: unknown; type?: unknown };
  if (f.v !== PROTOCOL_VERSION || typeof f.type !== "string" || !SERVER_TYPES.has(f.type)) return null;
  return raw as ServerFrame;
}

/** Evento do stream de jobs; o último tem `phase: "done"`. */
export type JobEvent = JobLogLine;

export function parseJobEvent(raw: unknown): JobEvent | null {
  if (!raw || typeof raw !== "object") return null;
  const e = raw as { phase?: unknown; line?: unknown };
  if (typeof e.phase !== "string" || typeof e.line !== "string") return null;
  return raw as JobEvent;
}

/** Códigos de fechamento relevantes. */
export const CloseCode = {
  Normal: 1000,
  TryAgain: 1013, // terminal: viewer lento demais; reconectar refaz o replay
  NotFound: 4404, // sessão/job/terminal inexistente
  Replaced: 4409, // outra conexão assumiu a sessão
} as const;

/*
 * Canal de terminal (`/api/terminals/{id}/channel`): frames BINÁRIOS são dados
 * (saída do PTY / entrada do teclado, entrada ≤ `TERMINAL_MAX_INPUT_FRAME` bytes);
 * frames TEXTO são o controle JSON abaixo (sem envelope `v`).
 */

/** Limite do backend para um frame de entrada (binário ou controle). */
export const TERMINAL_MAX_INPUT_FRAME = 65536;

/** Cliente → servidor: só `resize`, enviado depois do `attached`. */
export interface TerminalResizeFrame {
  type: "resize";
  rows: number;
  cols: number;
}
export type TerminalClientFrame = TerminalResizeFrame;

/**
 * Primeiro frame de toda conexão; em seguida vem o replay binário do ring buffer. O shell da raiz
 * do FILES não pertence a notebook nem ativa runtime: nele `notebook`, `kernel_name` e `runtime`
 * chegam `null`.
 */
export interface TerminalAttachedFrame {
  type: "attached";
  id: string;
  notebook: string | null;
  kernel_name: string | null;
  /** Rótulo do runtime, ex.: `spark-4.1.4`; `null` no shell da raiz. */
  runtime: string | null;
  cwd: string;
  /** Shell local lançado (`zsh`, `bash`); ausente quando o backend não sabe (Glue: shell do container). */
  shell?: string;
}
/** O shell foi relançado no runtime novo (mesmo id); o ring foi zerado. */
export interface TerminalRestartedFrame {
  type: "restarted";
  runtime: string;
}
/** O shell terminou (`code` null quando encerrado pelo servidor); segue close 1000. */
export interface TerminalExitFrame {
  type: "exit";
  code: number | null;
}
export type TerminalErrorCode = "frame_too_large" | "bad_message";
export interface TerminalErrorFrame {
  type: "error";
  code: TerminalErrorCode | (string & {});
}

export type TerminalServerFrame = TerminalAttachedFrame | TerminalRestartedFrame | TerminalExitFrame | TerminalErrorFrame;

/** Valida o controle JSON do canal de terminal; formatos desconhecidos viram `null`. */
export function parseTerminalFrame(raw: unknown): TerminalServerFrame | null {
  if (!raw || typeof raw !== "object") return null;
  const f = raw as Record<string, unknown>;
  switch (f.type) {
    case "attached":
      // `runtime` nulo é o shell da raiz: descartá-lo deixaria a sessão em "Connecting…" e sem resize.
      return typeof f.id === "string" &&
        (f.runtime === null || typeof f.runtime === "string") &&
        typeof f.cwd === "string"
        ? (raw as TerminalAttachedFrame)
        : null;
    case "restarted":
      return typeof f.runtime === "string" ? (raw as TerminalRestartedFrame) : null;
    case "exit":
      return f.code === null || typeof f.code === "number" ? (raw as TerminalExitFrame) : null;
    case "error":
      return typeof f.code === "string" ? (raw as TerminalErrorFrame) : null;
    default:
      return null;
  }
}
