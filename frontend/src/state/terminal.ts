/**
 * Terminais de UM dono (zustand vanilla): um notebook ou a raiz do FILES. Uma instância por aba de
 * notebook, criada em `state/workspace.ts` (`entry.terminal`) ao lado dos stores de notebook e
 * kernel, e uma única para a raiz (`rootTerminal`), cujo shell não ativa env algum e vive enquanto
 * a raiz não muda, mesmo com um notebook em evidência no dock.
 *
 * Reativo: sessões (abas do dock), aba ativa, visibilidade do dock, erro do
 * último pedido. Não reativo (por sessão): o `Terminal` do xterm, o FitAddon, o
 * elemento hospedeiro e o socket do canal `/api/terminals/{id}/channel`.
 *
 * Ciclo de vida:
 * - `restore()` (ao criar a aba; na raiz, depois de carregá-la): lista as sessões vivas do dono
 *   no backend (recarregar a página reencontra os shells); nada conecta até o dock montar.
 * - `mount(id, el)` (dock visível): carrega o xterm sob demanda (import dinâmico),
 *   abre o terminal num hospedeiro persistente e conecta o canal. O servidor
 *   manda `attached` e o replay do ring buffer; em reconexão (queda, 1013) o
 *   terminal é limpo antes do replay. Desmontar só tira o hospedeiro do DOM:
 *   o socket segue conectado e o scrollback fica intacto.
 * - Esconder o dock (`hide`/`toggle`) só esconde. A visibilidade é de cada store: o dock mostra
 *   o do dono em evidência e, quando ele volta, reaparece como estava.
 * - Abrir o dock, criar um terminal ou fechar a sessão ativa com o dock aberto leva o
 *   teclado para o xterm quando ele montar; remontagens sem ação do usuário não focam, nem
 *   `reveal` (o dock que aparece sozinho não tira o teclado de onde o usuário está).
 * - Notebook: o runtime em evidência (`kernelName` do store do kernel) define o env:
 *   quando muda, `POST /api/terminals/restart` relança as sessões no env novo
 *   (mesmos ids; o canal recebe `restarted` e o terminal é limpo). A raiz não tem runtime.
 * - Rename do notebook (ou de uma pasta acima): o backend mantém os mesmos ids sob o caminho novo;
 *   `setPath` troca o dono, e nada reconecta.
 * - `dispose()` (fechar a aba): fecha sockets e descarta os xterm; o DELETE das
 *   sessões no backend fica com o workspace (`deleteTerminal` por id, keepalive,
 *   só as sessões não `replaced`: as em uso em outra janela continuam).
 * - O `pagehide` da página NÃO encerra terminais: o socket cai, o backend
 *   desanexa o viewer e a sessão sobrevive (TTL de 30 min sem viewer).
 */
import type { ITheme, Terminal } from "@xterm/xterm";
import type { FitAddon } from "@xterm/addon-fit";
import { useStore } from "zustand";
import { createStore, type StoreApi } from "zustand/vanilla";
import { ApiError, encodePath, errorMessage } from "../api/http";
import {
  createTerminal,
  deleteOwnerTerminals,
  deleteTerminal,
  listTerminals,
  restartNotebookTerminals,
  type CreateTerminalParams,
  type TerminalInfo,
  type TerminalOwner,
} from "../api/terminals";
import {
  CloseCode,
  parseTerminalFrame,
  TERMINAL_MAX_INPUT_FRAME,
  type TerminalClientFrame,
  type TerminalServerFrame,
} from "../ws/protocol";
import { type CloseInfo, type ConnectionState, JsonSocket } from "../ws/socket";
import type { KernelStore } from "./kernel";

export type { TerminalOwner } from "../api/terminals";

/**
 * - `detached`: sessão viva no backend, canal ainda não conectado (dock nunca montou após reload).
 * - `connecting` / `reconnecting` / `open`: estado do canal.
 * - `exited`: o shell terminou ou a sessão sumiu do backend (4404); a aba fica até ser fechada.
 * - `replaced`: outro viewer (outra janela) assumiu a sessão (4409); `reconnect(id)` retoma.
 * - `error`: o canal desistiu (servidor fora do ar, handshake recusado); `reconnect(id)` tenta de novo.
 */
export type TerminalSessionStatus = "detached" | "connecting" | "reconnecting" | "open" | "exited" | "replaced" | "error";

export interface TerminalSession {
  id: string;
  /** Número estável da aba no notebook (1, 2, …), para rótulos como "zsh 1". */
  index: number;
  /** Rótulo do runtime ativado no shell, ex.: `spark-4.1.4`, `glue-6.0`; `null` no shell da raiz. */
  runtime: string | null;
  kernelName: string | null;
  /** Diretório inicial (raiz do FILES). */
  cwd: string;
  /** Shell local lançado (`zsh`, `bash`); `null` quando o backend não informa (Glue: shell do container). */
  shell: string | null;
  status: TerminalSessionStatus;
  /** Código de saída do shell (`null` = encerrado pelo servidor ou ainda vivo). */
  exitCode: number | null;
  /** Aviso da sessão para a UI (substituída, encerrada, frame recusado…). */
  notice: string | null;
}

export interface TerminalError {
  /** `detail.code` do backend (ex.: `glue_container_stopped`) ou `null`. */
  code: string | null;
  message: string;
}

export interface TerminalState {
  /** Dono das sessões; o `notebook` muda no rename (`setPath`). */
  owner: TerminalOwner;
  sessions: TerminalSession[];
  activeId: string | null;
  /** Dock visível para este dono (só em memória; recarregar começa escondido). */
  visible: boolean;
  /** `POST /api/terminals` em andamento. */
  creating: boolean;
  /** `POST /api/terminals/restart` em andamento. */
  restarting: boolean;
  /** Último erro de criar/reiniciar/encerrar (banner do dock). */
  error: TerminalError | null;

  /** Lista as sessões vivas do dono no backend (reload da página). */
  restore: () => Promise<void>;
  /** Mostra o dock; sem sessões, abre a primeira no runtime em evidência. */
  show: () => void;
  /**
   * Mostra o dock sem pedir o teclado e, sem sessão viva, abre uma. Para o dock que aparece
   * sem ação direta no terminal (o último notebook fechou com o dock aberto).
   */
  reveal: () => void;
  /** Esconde o dock (as sessões continuam vivas e conectadas). */
  hide: () => void;
  toggle: () => void;
  /** Abre outra sessão no runtime em evidência (na raiz, sem env) e a ativa. */
  newTerminal: () => Promise<void>;
  /** Desiste do foco pendente: o dock passou a mostrar outro dono e este não pode roubá-lo depois. */
  cancelFocusRequest: () => void;
  /**
   * Congela a abertura de sessões (`reveal`/`newTerminal`/`show` não criam) enquanto a raiz
   * troca: o shell aberto no meio da troca nasceria na raiz antiga. Guarda se o dock deve
   * voltar visível em `resume`.
   */
  suspend: () => void;
  /** Libera o que `suspend` bloqueou; com o dock visível (ou pedido durante a suspensão), abre um shell sem pedir foco. */
  resume: () => void;
  /** Encerra todas as sessões do dono no backend e descarta as locais; o store segue utilizável. */
  shutdown: () => Promise<void>;
  setActive: (id: string) => void;
  /** Encerra a sessão (aba "x" / Kill process): fecha o canal, descarta o xterm e faz DELETE. */
  kill: (id?: string) => Promise<void>;
  /** Reconecta uma sessão `replaced`/`error` (assume o viewer de volta). */
  reconnect: (id: string) => void;
  /**
   * Monta o xterm da sessão em `el` (carrega o xterm sob demanda e conecta o canal).
   * Devolve a função de desmontagem: só tira o terminal do DOM (socket e scrollback ficam).
   */
  mount: (id: string, el: HTMLElement) => () => void;
  /** Reajusta linhas/colunas ao tamanho do elemento (o `mount` já observa o elemento). */
  fit: (id?: string) => void;
  focus: (id?: string) => void;
  dismissError: () => void;
  /** Fecha sockets e descarta os xterm, sem DELETE (o workspace encerra no backend); o store não é mais usado. */
  dispose: () => void;
  /** Caminho novo do notebook dono após o rename (sessões e sockets seguem os mesmos); no-op na raiz. */
  setPath: (notebook: string) => void;
}

export type TerminalStore = StoreApi<TerminalState>;

/** Lê o store de terminal de uma aba num componente (os toggles ficam fora do `NotebookProvider`). */
export function useTerminal<T>(store: TerminalStore, selector: (s: TerminalState) => T): T {
  return useStore(store, selector);
}

/** Há sessão viva (para o indicador no toggle com o dock fechado). */
export const selectHasLiveSessions = (s: TerminalState): boolean => s.sessions.some((t) => t.status !== "exited");

export const selectActiveSession = (s: TerminalState): TerminalSession | null =>
  s.sessions.find((t) => t.id === s.activeId) ?? null;

export const TERMINAL_ERROR_MESSAGES: Record<string, string> = {
  glue_container_stopped:
    "The AWS Glue runtime container is stopped. Open a Glue notebook or start the runtime to use the terminal.",
  glue_container_missing: "The AWS Glue runtime container does not exist. Install the Glue runtime in Settings › Runtimes.",
  glue_container_foreign: "The notisbook-glue container was not created by Notisbook; the terminal cannot use it.",
  glue_root_unmounted: "The FILES folder is not mounted in the AWS Glue container. Restart the Glue runtime and try again.",
  docker_unavailable: "Docker is not available. Start the Docker engine and try again.",
  runtime_not_installed: "The runtime of this notebook is not installed. Install it in Settings › Runtimes.",
  terminal_limit: "Too many terminals are open. Close one and try again.",
  terminal_shutting_down: "The server is shutting down.",
  terminal_unavailable: "Could not start the terminal.",
  terminal_not_found: "The terminal no longer exists on the server.",
  invalid_notebook: "This notebook cannot have a terminal.",
  path_busy: "This file is being renamed. Try again in a moment.",
  root_changed: "The notebooks folder changed in another window. Reload the page.",
  no_runtime: "No runtime selected for this notebook. Pick one in the runtime selector.",
};

/** Traduz um erro de `api/terminals` para `{code, message}` exibível. */
export function terminalError(err: unknown): TerminalError {
  if (err instanceof ApiError) {
    const code = err.code;
    if (code && TERMINAL_ERROR_MESSAGES[code]) return { code, message: TERMINAL_ERROR_MESSAGES[code] };
    if (err.status === 404) return { code: "kernel_not_found", message: `Runtime not found. ${err.message}` };
    return { code, message: err.message };
  }
  return { code: null, message: errorMessage(err) };
}

const NOTICE_REPLACED = "This terminal was opened in another window. Reconnect to use it here.";
const NOTICE_GONE = "The terminal session no longer exists on the server.";
const NOTICE_GAVE_UP = "Lost the connection to the terminal.";
const NOTICE_CONNECT_FAILED =
  "Could not connect to the terminal: server is down or the connection was refused (token/origin). Reload the page using the link with the token.";
const NOTICE_FRAME: Record<string, string> = {
  frame_too_large: "Input too large; it was not sent to the terminal.",
  bad_message: "The terminal rejected a control message.",
};

interface XtermModules {
  Terminal: typeof import("@xterm/xterm").Terminal;
  FitAddon: typeof import("@xterm/addon-fit").FitAddon;
}

let xtermLoading: Promise<XtermModules> | null = null;

/** Carrega `@xterm/xterm`, o FitAddon e o CSS do xterm uma única vez (chunk separado). */
export function loadXterm(): Promise<XtermModules> {
  xtermLoading ??= Promise.all([import("@xterm/xterm"), import("@xterm/addon-fit"), import("@xterm/xterm/css/xterm.css")])
    .then(([xterm, fit]) => {
      watchTheme();
      return { Terminal: xterm.Terminal, FitAddon: fit.FitAddon };
    })
    .catch((err: unknown) => {
      xtermLoading = null;
      throw err;
    });
  return xtermLoading;
}

/** Todos os xterm vivos (de todas as abas), para reaplicar o tema. */
const liveTerminals = new Set<Terminal>();

function cssVar(style: CSSStyleDeclaration, name: string, fallback: string): string {
  const v = style.getPropertyValue(name).trim();
  return v || fallback;
}

/** Tema do xterm a partir dos tokens do app (claro/escuro seguem `data-theme`/`prefers-color-scheme`). */
function xtermTheme(): ITheme {
  const style = getComputedStyle(document.documentElement);
  const fg = cssVar(style, "--sx-code-text", cssVar(style, "--color-text", "#000000"));
  return {
    background: cssVar(style, "--color-bg", "#ffffff"),
    foreground: fg,
    cursor: cssVar(style, "--color-text", fg),
    cursorAccent: cssVar(style, "--color-bg", "#ffffff"),
    selectionBackground: cssVar(style, "--color-selection", "#e9eaed"),
  };
}

function xtermFont(): string {
  const style = getComputedStyle(document.documentElement);
  return cssVar(style, "--font-code", "ui-monospace, Menlo, monospace");
}

let themeWatched = false;

function watchTheme(): void {
  if (themeWatched) return;
  themeWatched = true;
  const apply = () => {
    if (liveTerminals.size === 0) return;
    const theme = xtermTheme();
    const fontFamily = xtermFont();
    for (const term of liveTerminals) {
      term.options.theme = theme;
      term.options.fontFamily = fontFamily;
    }
  };
  new MutationObserver(apply).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "data-icons", "style", "class"] });
  window.matchMedia?.("(prefers-color-scheme: dark)").addEventListener?.("change", apply);
}

/** Estado não reativo de uma sessão. */
interface SessionRuntime {
  /** Hospedeiro persistente do xterm (movido entre montagens). */
  host: HTMLDivElement;
  term: Terminal | null;
  fit: FitAddon | null;
  socket: JsonSocket | null;
  /** `attached` recebido nesta conexão: resize liberado. */
  attached: boolean;
  /** Já houve um `attached` antes: o próximo replay limpa o terminal primeiro. */
  attachedBefore: boolean;
  /** Saída recebida antes de o xterm existir. */
  pending: Uint8Array[];
  disposed: boolean;
}

const encoder = new TextEncoder();

function sameRuntime(a: string | null, b: string | null): boolean {
  if (a === null || b === null) return a === b;
  // Alias `duckdb` (sem versão) é resolvido pelo backend para o `duckdb-*` gerenciado.
  return a === b || (a === "duckdb" && b.startsWith("duckdb")) || (b === "duckdb" && a.startsWith("duckdb"));
}

/**
 * Notebook: as sessões seguem o runtime do `kernel`. Raiz: sem kernel, sem env e sem restart;
 * `newTerminal` cria na hora.
 */
export function createTerminalStore(owner: { scope: "notebook"; notebook: string }, kernel: KernelStore): TerminalStore;
export function createTerminalStore(owner: { scope: "root" }, kernel: null): TerminalStore;
export function createTerminalStore(owner: TerminalOwner, kernel: KernelStore | null): TerminalStore {
  return createStore<TerminalState>((set, get) => {
    const runtimes = new Map<string, SessionRuntime>();
    /** Notebook dono, atualizado no rename; `null` no shell da raiz (nada de runtime a seguir). */
    let notebook = owner.scope === "notebook" ? owner.notebook : null;
    let nextIndex = 1;
    let disposed = false;
    /**
     * Sobe a cada `shutdown`: POST/GET que voltam depois dele são de sessões já descartadas
     * (ex.: da raiz anterior) e não podem reaparecer no dock.
     */
    let generation = 0;
    /** Runtime (nome do kernel no front) em que as sessões deste notebook estão. */
    let appliedKernel: string | null = null;
    /** Alvo cujo `restartNotebookTerminals` falhou: não é retentado enquanto o `kernelName` não mudar. */
    let failedTarget: string | null = null;
    /**
     * Pedido de sessão sem runtime conhecido: abre quando o kernel definir o nome. `focus` diz se
     * o pedido veio de uma ação no terminal (que leva o teclado) ou de um `reveal` (que não leva).
     */
    let createWhenKernelKnown: { focus: boolean } | null = null;
    let syncing = false;
    /** Abertura de sessões congelada (`suspend`) enquanto a raiz troca. */
    let suspended = false;
    /** O dock deve voltar visível no `resume` (estava visível, ou foi pedido durante a suspensão). */
    let resumeVisible = false;
    /**
     * O usuário abriu o dock, criou um terminal ou fechou a sessão ativa com o dock aberto:
     * o teclado deve ir para o xterm da sessão ativa assim que ele estiver no DOM. Fica fora
     * do estado reativo e só é atendido por um `mount` depois de pedido, porque o dock também
     * remonta sem ação do usuário (troca de aba, saída do modo foco), e aí não deve roubar o
     * foco. Sobrevive ao POST de `newTerminal` e à espera pelo kernel (`createWhenKernelKnown`).
     */
    let focusRequested = false;
    /** Erro do último `kill` (DELETE falhou): fica no banner até o Dismiss ou outro erro. */
    let killError: TerminalError | null = null;
    /** Limpa o erro exibido, exceto o de um `kill` (o dock pode ter estado escondido). */
    const clearedError = (s: TerminalState): TerminalError | null => (s.error !== null && s.error === killError ? s.error : null);

    const currentKernel = (): string | null => kernel?.getState().kernelName ?? null;

    const patchSession = (id: string, patch: Partial<TerminalSession>) =>
      set((s) => {
        if (!s.sessions.some((t) => t.id === id)) return s;
        return { sessions: s.sessions.map((t) => (t.id === id ? { ...t, ...patch } : t)) };
      });

    const fromInfo = (info: TerminalInfo, status: TerminalSessionStatus): TerminalSession => ({
      id: info.id,
      index: nextIndex++,
      runtime: info.runtime,
      kernelName: info.kernel_name,
      cwd: info.cwd,
      shell: info.shell ?? null,
      status,
      exitCode: null,
      notice: null,
    });

    const runtimeOf = (id: string): SessionRuntime => {
      let rt = runtimes.get(id);
      if (!rt) {
        const host = document.createElement("div");
        host.style.width = "100%";
        host.style.height = "100%";
        rt = { host, term: null, fit: null, socket: null, attached: false, attachedBefore: false, pending: [], disposed: false };
        runtimes.set(id, rt);
      }
      return rt;
    };

    /** Fecha socket e descarta o xterm da sessão (sem DELETE). */
    const dropRuntime = (id: string) => {
      const rt = runtimes.get(id);
      if (!rt) return;
      rt.disposed = true;
      rt.socket?.close();
      rt.socket = null;
      if (rt.term) {
        liveTerminals.delete(rt.term);
        rt.term.dispose();
      }
      rt.term = null;
      rt.fit = null;
      rt.host.remove();
      runtimes.delete(id);
    };

    const removeSession = (id: string) => {
      dropRuntime(id);
      set((s) => {
        const i = s.sessions.findIndex((t) => t.id === id);
        if (i < 0) return s;
        const sessions = s.sessions.filter((t) => t.id !== id);
        const activeId =
          s.activeId === id ? (sessions[Math.min(i, sessions.length - 1)]?.id ?? null) : s.activeId;
        return { sessions, activeId };
      });
    };

    const writeNote = (rt: SessionRuntime, text: string) => {
      // Texto discreto (ANSI dim) no fluxo do terminal, sem afetar o shell.
      rt.term?.write(`\r\n\x1b[2m${text}\x1b[0m\r\n`);
    };

    /** `resize` só depois do `attached` desta conexão (antes dele o servidor ainda não tem o viewer). */
    const sendResize = (rt: SessionRuntime) => {
      if (!rt.attached || !rt.term || !rt.socket) return;
      const frame: TerminalClientFrame = { type: "resize", rows: rt.term.rows, cols: rt.term.cols };
      rt.socket.send(frame);
    };

    const onControl = (id: string, rt: SessionRuntime, frame: TerminalServerFrame) => {
      switch (frame.type) {
        case "attached":
          // Reconexão: o servidor reenvia o ring inteiro; limpa antes para não duplicar.
          if (rt.attachedBefore) {
            rt.term?.reset();
            rt.pending = [];
          }
          rt.attachedBefore = true;
          rt.attached = true;
          patchSession(id, {
            runtime: frame.runtime,
            kernelName: frame.kernel_name,
            cwd: frame.cwd,
            shell: frame.shell ?? null,
            status: "open",
            notice: null,
          });
          sendResize(rt);
          break;
        case "restarted":
          // Shell relançado no env novo com o ring zerado.
          rt.term?.reset();
          rt.pending = [];
          patchSession(id, { runtime: frame.runtime, status: "open", exitCode: null, notice: null });
          sendResize(rt);
          break;
        case "exit":
          patchSession(id, { status: "exited", exitCode: frame.code });
          writeNote(rt, frame.code === null ? "[Terminal closed]" : `[Process exited with code ${frame.code}]`);
          break;
        case "error":
          patchSession(id, { notice: NOTICE_FRAME[frame.code] ?? `Terminal error: ${frame.code}` });
          break;
      }
    };

    const onClosed = (id: string, rt: SessionRuntime, info: CloseInfo) => {
      rt.attached = false;
      if (!info.terminal) return; // 1013 (viewer lento) e quedas: o JsonSocket reconecta e o replay refaz a tela.
      rt.socket = null;
      const session = get().sessions.find((t) => t.id === id);
      if (!session) return;
      switch (info.code) {
        case CloseCode.Replaced:
          patchSession(id, { status: "replaced", notice: NOTICE_REPLACED });
          break;
        case CloseCode.NotFound:
          patchSession(id, { status: "exited", notice: session.status === "exited" ? session.notice : NOTICE_GONE });
          break;
        case CloseCode.Normal:
          // Normalmente depois de `exit`; sem ele, o servidor encerrou a sessão.
          if (session.status !== "exited") patchSession(id, { status: "exited", notice: NOTICE_GONE });
          break;
        default:
          patchSession(id, { status: "error", notice: info.opened ? NOTICE_GAVE_UP : NOTICE_CONNECT_FAILED });
      }
    };

    const connect = (id: string) => {
      const rt = runtimeOf(id);
      if (rt.socket || rt.disposed) return;
      rt.attached = false;
      const socket: JsonSocket = new JsonSocket(`/api/terminals/${encodePath(id)}/channel`, {
        onState: (state: ConnectionState) => {
          if (rt.socket !== socket || state === "closed") return;
          if (state === "reconnecting") rt.attached = false;
          if (state !== "open") patchSession(id, { status: state });
        },
        onMessage: (raw) => {
          if (rt.socket !== socket) return;
          const frame = parseTerminalFrame(raw);
          if (frame) onControl(id, rt, frame);
        },
        onBinary: (data) => {
          if (rt.socket !== socket) return;
          const bytes = new Uint8Array(data);
          if (rt.term) rt.term.write(bytes);
          else rt.pending.push(bytes);
        },
        onClose: (info) => {
          if (rt.socket === socket) onClosed(id, rt, info);
        },
      });
      rt.socket = socket;
      patchSession(id, { status: "connecting" });
    };

    /** Entrada do teclado/colagem → frames binários de no máximo 64 KiB. */
    const sendInput = (rt: SessionRuntime, bytes: Uint8Array<ArrayBuffer>) => {
      const socket = rt.socket;
      if (!socket) return;
      for (let start = 0; start < bytes.length; start += TERMINAL_MAX_INPUT_FRAME) {
        if (!socket.sendBinary(bytes.subarray(start, start + TERMINAL_MAX_INPUT_FRAME))) return;
      }
    };

    /** Cria o xterm da sessão (uma vez) dentro do hospedeiro, já no DOM. */
    const ensureTerm = async (id: string): Promise<SessionRuntime | null> => {
      const mods = await loadXterm();
      const rt = runtimes.get(id);
      if (!rt || rt.disposed) return null;
      if (rt.term) return rt;
      const term = new mods.Terminal({
        fontFamily: xtermFont(),
        fontSize: 13,
        lineHeight: 1.2,
        cursorBlink: true,
        scrollback: 5000,
        theme: xtermTheme(),
      });
      const fit = new mods.FitAddon();
      term.loadAddon(fit);
      term.open(rt.host);
      term.onData((data) => sendInput(rt, encoder.encode(data)));
      // Relatórios de mouse fora de UTF-8: cada caractere é um byte.
      term.onBinary((data) => sendInput(rt, Uint8Array.from(data, (c) => c.charCodeAt(0) & 0xff)));
      term.onResize(() => sendResize(rt));
      rt.term = term;
      rt.fit = fit;
      liveTerminals.add(term);
      for (const chunk of rt.pending) term.write(chunk);
      rt.pending = [];
      return rt;
    };

    const fitRuntime = (rt: SessionRuntime | undefined) => {
      if (!rt?.fit || !rt.host.isConnected || rt.host.clientWidth === 0 || rt.host.clientHeight === 0) return;
      try {
        rt.fit.fit();
      } catch {
        /* elemento sem dimensões (dock escondido) */
      }
    };

    /**
     * Leva as sessões para o runtime em evidência (`restartNotebookTerminals`).
     * Serializado: trocas rápidas convergem para o último `kernelName`.
     */
    const syncRuntime = async () => {
      if (syncing || disposed || notebook === null) return;
      syncing = true;
      try {
        for (;;) {
          const target = currentKernel();
          if (disposed || target === null) return;
          if (sameRuntime(target, appliedKernel)) {
            failedTarget = null;
            return;
          }
          if (sameRuntime(target, failedTarget)) return;
          failedTarget = null;
          const live = get().sessions.filter((t) => t.status !== "exited");
          if (live.length === 0) {
            appliedKernel = target;
            return;
          }
          set({ restarting: true });
          try {
            const result = await restartNotebookTerminals(notebook, target);
            if (disposed) return;
            appliedKernel = target;
            for (const info of result.restarted) {
              patchSession(info.id, {
                runtime: info.runtime,
                kernelName: info.kernel_name,
                cwd: info.cwd,
                shell: info.shell ?? null,
                exitCode: null,
              });
            }
            for (const failure of result.failed) {
              patchSession(failure.id, {
                status: "exited",
                notice: TERMINAL_ERROR_MESSAGES[failure.code] ?? `Could not restart the terminal (${failure.code}).`,
              });
            }
            set((s) => ({ error: clearedError(s) }));
          } catch (err) {
            if (disposed) return;
            // Nada foi tocado no backend (erros de runtime/Docker vêm antes): as sessões seguem no env anterior.
            set({ error: terminalError(err) });
            failedTarget = target; // não insiste em loop; a próxima troca tenta de novo
            return;
          } finally {
            if (!disposed) set({ restarting: false });
          }
        }
      } finally {
        syncing = false;
      }
    };

    /**
     * Abre uma sessão e a ativa. `focus`: veio de uma ação no terminal (botões "+", `show` e a
     * espera pelo kernel armada por uma delas) e a sessão criada recebe o teclado ao montar; com o
     * dock escondido (espera pelo kernel disparada depois de `hide`) ou vindo de `reveal`, o foco
     * fica onde o usuário está digitando.
     */
    const createSession = async (focus: boolean) => {
      if (disposed || suspended || get().creating) return;
      if (focus && get().visible) focusRequested = true;
      const active = runtimes.get(get().activeId ?? "");
      const dims = active?.term ? { rows: active.term.rows, cols: active.term.cols } : {};
      let params: CreateTerminalParams;
      let kernelName: string | null = null;
      if (notebook === null) {
        params = { scope: "root", ...dims };
      } else {
        kernelName = currentKernel();
        if (kernelName === null) {
          // Kernel ainda abrindo: cria assim que o seletor tiver um runtime.
          createWhenKernelKnown = { focus };
          return;
        }
        params = { scope: "notebook", notebook, kernelName, ...dims };
      }
      const startedIn = generation;
      set((s) => ({ creating: true, error: clearedError(s) }));
      try {
        const info = await createTerminal(params);
        if (disposed || startedIn !== generation) {
          void deleteTerminal(info.id, { keepalive: true }).catch(() => undefined);
          return;
        }
        if (kernelName !== null && get().sessions.every((t) => t.status === "exited")) appliedKernel = kernelName;
        const session = fromInfo(info, "detached");
        set((s) => ({ sessions: [...s.sessions, session], activeId: session.id, visible: true }));
        // Runtime trocado durante o POST: alinha a sessão nova também.
        void syncRuntime();
      } catch (err) {
        // Nenhuma sessão nova para focar; sem limpar, uma remontagem futura focaria a antiga.
        focusRequested = false;
        if (!disposed && startedIn === generation) set({ error: terminalError(err) });
      } finally {
        if (!disposed && startedIn === generation) set({ creating: false });
      }
    };

    const unsubscribeKernel = kernel
      ? kernel.subscribe((s, prev) => {
          if (disposed || s.kernelName === prev.kernelName || s.kernelName === null) return;
          if (createWhenKernelKnown) {
            // Cria no runtime novo e já alinha as sessões existentes (`syncRuntime`).
            const { focus } = createWhenKernelKnown;
            createWhenKernelKnown = null;
            void createSession(focus);
            return;
          }
          void syncRuntime();
        })
      : () => undefined;

    return {
      owner,
      sessions: [],
      activeId: null,
      visible: false,
      creating: false,
      restarting: false,
      error: null,

      restore: async () => {
        const startedIn = generation;
        try {
          const infos = await listTerminals(get().owner);
          if (disposed || startedIn !== generation) return;
          const known = new Set(get().sessions.map((t) => t.id));
          const restored = infos.filter((i) => !known.has(i.id)).map((i) => fromInfo(i, "detached"));
          if (restored.length === 0) return;
          appliedKernel = restored[0]?.kernelName ?? appliedKernel;
          set((s) => ({ sessions: [...s.sessions, ...restored], activeId: s.activeId ?? restored[0]?.id ?? null }));
          // O runtime pode ter mudado enquanto a página estava fora (outra janela, reload no meio da troca).
          void syncRuntime();
        } catch {
          /* sem terminais restaurados: o dock abre uma sessão nova quando pedido */
        }
      },

      show: () => {
        focusRequested = true;
        set({ visible: true });
        if (get().sessions.length === 0 && !get().creating) void get().newTerminal();
      },

      reveal: () => {
        if (disposed) return;
        if (suspended) {
          resumeVisible = true;
          return;
        }
        set({ visible: true });
        if (!get().creating && !get().sessions.some((t) => t.status !== "exited")) void createSession(false);
      },

      hide: () => {
        // Quem esconde o dock desistiu do terminal: o pedido não pode reaparecer numa remontagem futura.
        focusRequested = false;
        resumeVisible = false;
        set({ visible: false });
      },

      toggle: () => (get().visible ? get().hide() : get().show()),

      newTerminal: () => createSession(true),

      cancelFocusRequest: () => {
        focusRequested = false;
      },

      suspend: () => {
        if (suspended) return;
        suspended = true;
        resumeVisible = get().visible;
        createWhenKernelKnown = null;
      },

      resume: () => {
        if (!suspended) return;
        const reopen = resumeVisible || get().visible;
        suspended = false;
        resumeVisible = false;
        if (reopen) get().reveal();
      },

      shutdown: async () => {
        if (disposed) return;
        generation++;
        nextIndex = 1;
        focusRequested = false;
        createWhenKernelKnown = null;
        killError = null;
        // Sockets fechados antes do DELETE: o backend já não vê viewer e a tela não pisca "Exited".
        for (const id of [...runtimes.keys()]) dropRuntime(id);
        set({ sessions: [], activeId: null, creating: false, restarting: false, error: null });
        try {
          await deleteOwnerTerminals(get().owner);
        } catch {
          // Sem viewer, a sessão que sobrar expira pelo TTL ou é encerrada pela troca de raiz.
        }
      },

      setActive: (id) => {
        if (get().sessions.some((t) => t.id === id)) set({ activeId: id });
      },

      kill: async (id) => {
        const target = id ?? get().activeId;
        if (!target) return;
        const session = get().sessions.find((t) => t.id === target);
        const wasActive = get().activeId === target;
        removeSession(target);
        // A sessão que assume o lugar da ativa, com o dock aberto, continua de onde o usuário
        // estava digitando. Fechar uma aba que não era a ativa não troca o foco.
        if (wasActive && get().visible && get().activeId !== null) focusRequested = true;
        if (!session || session.status === "exited") return;
        try {
          await deleteTerminal(target);
        } catch (err) {
          if (err instanceof ApiError && err.code === "terminal_not_found") return;
          if (disposed) return;
          killError = terminalError(err);
          set({ error: killError });
        }
      },

      reconnect: (id) => {
        const rt = runtimes.get(id);
        const session = get().sessions.find((t) => t.id === id);
        if (!rt || !session || session.status === "exited") return;
        rt.socket?.close();
        rt.socket = null;
        patchSession(id, { notice: null });
        connect(id);
      },

      mount: (id, el) => {
        const rt = runtimeOf(id);
        el.appendChild(rt.host);
        let active = true;
        let frame = 0;
        // Separado do `frame` do refit: o ResizeObserver dispara logo após observar e cancelaria o foco.
        let focusFrame = 0;
        const refit = () => {
          cancelAnimationFrame(frame);
          frame = requestAnimationFrame(() => {
            if (active) fitRuntime(runtimes.get(id));
          });
        };
        const observer = new ResizeObserver(refit);
        observer.observe(el);
        void ensureTerm(id)
          .then((ready) => {
            if (!ready || !active) return;
            fitRuntime(ready);
            const status = get().sessions.find((t) => t.id === id)?.status;
            if (status !== "exited" && status !== "replaced" && status !== "error") connect(id);
            // Atende o pedido do usuário qualquer que seja o status do canal. Com um POST em
            // andamento o pedido é da sessão que ainda vai nascer, não desta. O xterm pode já
            // existir (dock reaberto): o foco vai no próximo quadro, com o dock já visível e
            // ajustado; só então o pedido é consumido, e uma desmontagem antes disso o preserva.
            if (focusRequested && !get().creating && get().activeId === id) {
              focusFrame = requestAnimationFrame(() => {
                if (!active || !focusRequested) return;
                focusRequested = false;
                ready.term?.focus();
              });
            }
          })
          .catch((err: unknown) => {
            if (!active) return;
            focusRequested = false;
            set({ error: { code: null, message: `Could not load the terminal: ${errorMessage(err)}` } });
          });
        return () => {
          active = false;
          cancelAnimationFrame(frame);
          cancelAnimationFrame(focusFrame);
          observer.disconnect();
          if (rt.host.parentElement === el) el.removeChild(rt.host);
        };
      },

      fit: (id) => fitRuntime(runtimes.get(id ?? get().activeId ?? "")),

      focus: (id) => runtimes.get(id ?? get().activeId ?? "")?.term?.focus(),

      dismissError: () => set({ error: null }),

      dispose: () => {
        if (disposed) return;
        disposed = true;
        createWhenKernelKnown = null;
        focusRequested = false;
        unsubscribeKernel();
        for (const id of [...runtimes.keys()]) dropRuntime(id);
        set({ sessions: [], activeId: null, visible: false, creating: false, restarting: false });
      },

      setPath: (next) => {
        if (notebook === null || notebook === next) return;
        notebook = next;
        set({ owner: { scope: "notebook", notebook: next } });
      },
    };
  });
}
