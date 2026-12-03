/**
 * Dock de terminal no pé da coluna central do `AppShell` (abaixo do conteúdo, entre as
 * laterais e acima do rodapé). O `terminal` recebido vem de `dockTerminal` (`App.tsx`): o do
 * notebook ativo; numa aba de documento, o do último notebook ativo; sem notebook aberto, o
 * shell da raiz do FILES (sem env). Assim o terminal está sempre disponível.
 *
 * - Alça horizontal (`ResizeHandle`) ajusta a altura comum (`state/layout.ts`);
 *   duplo clique volta ao padrão. Maximizado, o dock ocupa a coluna inteira.
 * - Abas por sessão (rótulo = shell lançado, "zsh N"/"bash N"; "bash N" no Glue, shell do
 *   container), "x" da aba encerra a sessão; o "+" ao lado das abas abre outra no runtime
 *   em evidência (na raiz, sem env).
 * - Badge só com o diretório inicial (raiz do FILES): o ambiente é o do seletor do
 *   topo, sem segundo indicador.
 * - "Hide panel" (e o toggle `>_` / ⌃`) só esconde: as sessões seguem vivas.
 * - Só a sessão ativa é montada (`mount` do store); desmontar não fecha o canal.
 * - No modo foco o dock some junto com as laterais; abrir o dock sai do foco.
 */
import { useEffect, useId, useRef } from "react";
import { useLayout } from "../../state/layout";
import {
  selectActiveSession,
  type TerminalSession,
  type TerminalSessionStatus,
  type TerminalStore,
  useTerminal,
} from "../../state/terminal";
import { useWorkspace } from "../../state/workspace";
import { ChevronRightIcon, CloseIcon, FolderIcon, PlusIcon } from "../shell/icons";
import { ResizeHandle } from "../shell/ResizeHandle";
import styles from "./TerminalDock.module.css";

/**
 * Toggle `>_` e atalho ⌃`: no modo foco, abrir o dock sai do foco (como os
 * painéis laterais); fora dele, alterna a visibilidade do dock do dono em evidência.
 */
export function toggleTerminalPanel(store: TerminalStore): void {
  const ws = useWorkspace.getState();
  const terminal = store.getState();
  if (ws.focusMode) {
    ws.toggleFocusMode();
    terminal.show();
  } else {
    terminal.toggle();
  }
}

/**
 * Rótulo da aba: o shell que o backend lançou; sem essa informação (Glue, shell do container),
 * bash no Glue e zsh nos demais.
 */
export function sessionLabel(session: TerminalSession): string {
  const shell = session.shell ?? (session.runtime?.startsWith("glue") ? "bash" : "zsh");
  return `${shell} ${session.index}`;
}

/** `/Users/<u>/…` e `/home/<u>/…` exibidos como `~/…` (o caminho completo fica no title). */
function displayPath(path: string): string {
  return path.replace(/^\/(?:Users|home)\/[^/]+(?=\/|$)/, "~");
}

const STATUS_TEXT: Partial<Record<TerminalSessionStatus, string>> = {
  detached: "Not connected",
  connecting: "Connecting…",
  reconnecting: "Reconnecting…",
  exited: "Exited",
  replaced: "Open in another window",
  error: "Disconnected",
};

const TrashIcon = ({ size = 14 }: { size?: number }) => (
  <svg
    width={size}
    height={size}
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth={2.25}
    strokeLinecap="square"
    strokeLinejoin="miter"
    aria-hidden="true"
    focusable="false"
  >
    <path d="M4 7l16 0" />
    <path d="M10 11l0 6" />
    <path d="M14 11l0 6" />
    <path d="M5 7l1 12a2 2 0 0 0 2 2h8a2 2 0 0 0 2 -2l1 -12" />
    <path d="M9 7v-3a1 1 0 0 1 1 -1h4a1 1 0 0 1 1 1v3" />
  </svg>
);

/**
 * Chave do dock por store (um por aba de notebook, mais o da raiz): trocar de dono remonta o dock em
 * vez de reaproveitar o do anterior. Não usa o caminho do notebook, que muda no rename e remontaria o
 * dock (e o xterm) de um terminal que continua o mesmo.
 */
const dockKeys = new WeakMap<TerminalStore, string>();
let dockKeySeq = 0;

function dockKey(store: TerminalStore): string {
  let key = dockKeys.get(store);
  if (key === undefined) {
    key = `dock-${++dockKeySeq}`;
    dockKeys.set(store, key);
  }
  return key;
}

export function TerminalDock({ terminal }: { terminal: TerminalStore }) {
  const visible = useTerminal(terminal, (s) => s.visible);
  const focusMode = useWorkspace((s) => s.focusMode);
  if (!visible || focusMode) return null;
  return <Dock key={dockKey(terminal)} store={terminal} />;
}

function Dock({ store }: { store: TerminalStore }) {
  const sessions = useTerminal(store, (s) => s.sessions);
  const activeId = useTerminal(store, (s) => s.activeId);
  const active = useTerminal(store, selectActiveSession);
  const creating = useTerminal(store, (s) => s.creating);
  const restarting = useTerminal(store, (s) => s.restarting);
  const error = useTerminal(store, (s) => s.error);
  const height = useLayout((s) => s.terminalDockHeight);
  const maximized = useLayout((s) => s.terminalDockMaximized);
  const setHeight = useLayout((s) => s.setTerminalDockHeight);
  const resetHeight = useLayout((s) => s.resetTerminalDockHeight);
  const toggleMaximized = useLayout((s) => s.toggleTerminalDockMaximized);
  const screenRef = useRef<HTMLDivElement>(null);
  const baseHeight = useRef(0);
  const ariaId = useId();
  const panelId = `${ariaId}-panel`;
  const tabId = (id: string) => `${ariaId}-tab-${id}`;

  // Só a sessão ativa fica montada; o retorno de `mount` tira o xterm do DOM sem fechar o canal.
  useEffect(() => {
    const el = screenRef.current;
    if (!activeId || !el) return;
    return store.getState().mount(activeId, el);
  }, [store, activeId]);

  // Maximizar/restaurar muda a altura útil: reajusta linhas/colunas no próximo quadro.
  useEffect(() => {
    const frame = requestAnimationFrame(() => store.getState().fit());
    return () => cancelAnimationFrame(frame);
  }, [store, maximized]);

  const kill = async (id?: string) => {
    await store.getState().kill(id);
    // Sem sessão restante, o dock vazio não tem uso: esconde (o toggle abre outra).
    // Com falha no DELETE, fica aberto para o banner de erro aparecer.
    const st = store.getState();
    if (st.sessions.length === 0 && !st.creating && !st.error) st.hide();
  };

  const activate = (id: string) => {
    store.getState().setActive(id);
    requestAnimationFrame(() => store.getState().focus(id));
  };

  const recoverable = active && (active.status === "replaced" || active.status === "error");
  const statusText = active ? STATUS_TEXT[active.status] : undefined;

  return (
    <>
      {maximized ? null : (
        <ResizeHandle
          orientation="horizontal"
          label="Resize terminal panel"
          onDragStart={() => {
            baseHeight.current = useLayout.getState().terminalDockHeight;
          }}
          onDrag={(d) => setHeight(baseHeight.current - d)}
          onReset={resetHeight}
        />
      )}
      <section
        className={styles.dock}
        style={maximized ? undefined : { height }}
        data-maximized={maximized || undefined}
        aria-label="Terminal panel"
        data-testid="terminal-dock"
      >
        <div className={styles.head}>
          <div className={styles.tabs}>
            {/* O "+" fica fora do tablist, que só deve conter as abas. */}
            <div className={styles.tabList} role="tablist" aria-label="Terminals">
              {sessions.map((s) => {
                const label = sessionLabel(s);
                const on = s.id === activeId;
                return (
                  <div key={s.id} className={styles.tab} data-active={on || undefined} data-testid="terminal-tab">
                    <button
                      type="button"
                      role="tab"
                      id={tabId(s.id)}
                      aria-selected={on}
                      // Um painel só, o da sessão ativa, controlado por todas as abas.
                      aria-controls={active ? panelId : undefined}
                      className={styles.tabMain}
                      title={STATUS_TEXT[s.status] ? `${label} · ${STATUS_TEXT[s.status]}` : label}
                      onClick={() => activate(s.id)}
                    >
                      <span className={styles.mark} data-status={s.status} aria-hidden="true" />
                      {label}
                    </button>
                    <button
                      type="button"
                      className={styles.tabClose}
                      aria-label={`Close ${label}`}
                      title="Kill terminal"
                      onClick={() => void kill(s.id)}
                    >
                      <CloseIcon size={11} />
                    </button>
                  </div>
                );
              })}
            </div>
            <button
              type="button"
              className={styles.tabAdd}
              aria-label="Add terminal"
              title="New terminal"
              disabled={creating}
              onClick={() => void store.getState().newTerminal()}
            >
              <PlusIcon size={12} />
            </button>
          </div>
          {active ? (
            <span
              className={styles.badge}
              title={`Working directory: FILES root\n${active.cwd}`}
              data-testid="terminal-cwd-badge"
            >
              <FolderIcon size={13} className={styles.badgeIcon} />
              <span className={styles.badgeText}>{displayPath(active.cwd)}</span>
            </span>
          ) : null}
          {statusText || restarting ? (
            <span className={styles.status} role="status">
              {restarting ? "Restarting in the new runtime…" : statusText}
            </span>
          ) : null}
          <div className={styles.actions}>
            <button
              type="button"
              className={styles.action}
              aria-label="Kill process"
              title="Kill process"
              disabled={!active}
              onClick={() => void kill()}
            >
              <TrashIcon size={14} />
            </button>
            <button
              type="button"
              className={styles.action}
              aria-label="Maximize panel"
              aria-pressed={maximized}
              title={maximized ? "Restore panel size" : "Maximize panel"}
              onClick={toggleMaximized}
            >
              <ChevronRightIcon size={14} className={maximized ? styles.chevronDown : styles.chevronUp} />
            </button>
            <button
              type="button"
              className={styles.action}
              aria-label="Hide panel"
              title="Hide panel"
              onClick={() => store.getState().hide()}
            >
              <CloseIcon size={14} />
            </button>
          </div>
        </div>
        {error ? (
          <div className={styles.error} role="alert" data-testid="terminal-error">
            <span className={styles.message}>{error.message}</span>
            <button
              type="button"
              className={styles.action}
              aria-label="Dismiss"
              title="Dismiss"
              onClick={() => store.getState().dismissError()}
            >
              <CloseIcon size={12} />
            </button>
          </div>
        ) : null}
        {active?.notice ? (
          <div className={styles.notice} role="status" data-testid="terminal-notice">
            <span className={styles.message}>{active.notice}</span>
            {recoverable ? (
              <button type="button" className={styles.textBtn} onClick={() => store.getState().reconnect(active.id)}>
                Reconnect
              </button>
            ) : null}
          </div>
        ) : null}
        {active ? (
          <div className={styles.screen} role="tabpanel" id={panelId} aria-labelledby={tabId(active.id)}>
            <div ref={screenRef} className={styles.host} data-testid="terminal-screen" />
          </div>
        ) : (
          <p className={styles.empty}>{creating ? "Starting terminal…" : "No terminal open."}</p>
        )}
      </section>
    </>
  );
}
