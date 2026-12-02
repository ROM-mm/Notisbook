/**
 * Dock de terminal do notebook ativo, no pé da coluna central do `AppShell`
 * (abaixo do notebook, entre as laterais e acima do rodapé). Numa aba de documento de
 * texto, o `entry` recebido é o do último notebook ativo (`useWorkspace.lastNotebook`,
 * resolvido em `App.tsx`): o documento não tem terminal próprio. Sem notebook aberto,
 * `entry` é null e o dock não aparece (o toggle do Banner fica desabilitado).
 *
 * - Alça horizontal (`ResizeHandle`) ajusta a altura comum (`state/layout.ts`);
 *   duplo clique volta ao padrão. Maximizado, o dock ocupa a coluna inteira.
 * - Abas por sessão ("zsh N"; "bash N" no Glue, shell do container), "x" da aba
 *   encerra a sessão; "+" e "New terminal" abrem outra no runtime em evidência.
 * - Badge só com o diretório inicial (raiz do FILES): o ambiente é o do seletor do
 *   topo, sem segundo indicador.
 * - "Hide panel" (e o toggle `>_` / ⌃`) só esconde: as sessões seguem vivas.
 * - Só a sessão ativa é montada (`mount` do store); desmontar não fecha o canal.
 * - No modo foco o dock some junto com as laterais; abrir o dock sai do foco.
 */
import { useEffect, useRef } from "react";
import { useLayout } from "../../state/layout";
import {
  selectActiveSession,
  type TerminalSession,
  type TerminalSessionStatus,
  useTerminal,
} from "../../state/terminal";
import { type NotebookEntry, useWorkspace } from "../../state/workspace";
import { ChevronRightIcon, CloseIcon, FolderIcon, PlusIcon } from "../shell/icons";
import { ResizeHandle } from "../shell/ResizeHandle";
import styles from "./TerminalDock.module.css";

/**
 * Toggle `>_` e atalho ⌃`: no modo foco, abrir o dock sai do foco (como os
 * painéis laterais); fora dele, alterna a visibilidade do dock do notebook.
 */
export function toggleTerminalPanel(entry: NotebookEntry): void {
  const ws = useWorkspace.getState();
  const terminal = entry.terminal.getState();
  if (ws.focusMode) {
    ws.toggleFocusMode();
    terminal.show();
  } else {
    terminal.toggle();
  }
}

/** Rótulo da aba: shell do container no Glue (bash), shell de login local (zsh) nos demais. */
export function sessionLabel(session: TerminalSession): string {
  return `${session.runtime.startsWith("glue") ? "bash" : "zsh"} ${session.index}`;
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

export function TerminalDock({ entry }: { entry: NotebookEntry | null }) {
  if (!entry) return null;
  return <NotebookTerminalDock key={entry.path} entry={entry} />;
}

function NotebookTerminalDock({ entry }: { entry: NotebookEntry }) {
  const visible = useTerminal(entry.terminal, (s) => s.visible);
  const focusMode = useWorkspace((s) => s.focusMode);
  if (!visible || focusMode) return null;
  return <Dock entry={entry} />;
}

function Dock({ entry }: { entry: NotebookEntry }) {
  const store = entry.terminal;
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
          <div className={styles.tabs} role="tablist" aria-label="Terminals">
            {sessions.map((s) => {
              const label = sessionLabel(s);
              const on = s.id === activeId;
              return (
                <div key={s.id} className={styles.tab} data-active={on || undefined} data-testid="terminal-tab">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={on}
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
              aria-label="New terminal"
              title="New terminal"
              disabled={creating}
              onClick={() => void store.getState().newTerminal()}
            >
              <PlusIcon size={14} />
            </button>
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
          <div className={styles.screen}>
            <div ref={screenRef} className={styles.host} data-testid="terminal-screen" />
          </div>
        ) : (
          <p className={styles.empty}>{creating ? "Starting terminal…" : "No terminal open."}</p>
        )}
      </section>
    </>
  );
}
