/**
 * Layout raiz em coluna: barra superior única (marca, menus no hover, abas abertas e controles do kernel)
 * em largura total; abaixo, a lateral esquerda (⌘B), a coluna central (conteúdo e, abaixo, o dock de
 * terminal, ⌃`) e a lateral direita (⌥⌘B); no rodapé, a barra de atalhos (só exibição; os atalhos vivem
 * nos listeners) seguida do uso da máquina (RAM/CPU/Disk).
 *
 * Pontos de extensão:
 * - `entry`: aba de notebook ativa (ou null), repassada à barra superior (seletor em `KernelSelector.tsx`).
 * - `terminal`: store do dock, do toggle `>_` e do ⌃` (`dockTerminal` em `state/workspace.ts`); sempre
 *   existe, então o terminal está disponível mesmo sem notebook aberto.
 * - Table info / Catalog info (`components/data/`): um painel por vez (`info.kind`), entre o conteúdo e a
 *   lateral direita, visível só com a lateral esquerda aberta.
 * - Laterais: `Explorer` empilha os cartões; composição e ordem em `state/layout.ts` (LEFT_CARDS/RIGHT_CARDS).
 */
import { useEffect, useRef, type ReactNode } from "react";
import { DEFAULT_SIDE_PANEL_WIDTH, useLayout } from "../../state/layout";
import { isSettingsOpen } from "../../state/router";
import type { TerminalStore } from "../../state/terminal";
import { type NotebookEntry, useWorkspace } from "../../state/workspace";
import { useCatalog } from "../../state/catalog";
import { CatalogInfoPanel } from "../data/CatalogInfoPanel";
import { TableInfoPanel } from "../data/TableInfoPanel";
import { TerminalDock, toggleTerminalPanel } from "../terminal/TerminalDock";
import styles from "./AppShell.module.css";
import { Banner } from "./Banner";
import { Explorer } from "./Explorer";
import { ResizeHandle } from "./ResizeHandle";
import { AboutDialog } from "./AboutDialog";
import { isMac } from "./platform";
import { ShortcutsDialog } from "./ShortcutsDialog";
import { SHORTCUTS } from "./shortcuts";
import { SidePanel } from "./SidePanel";
import { SystemResources } from "./SystemResources";

const IS_MAC = isMac();

// Atalhos do rodapé: seleção declarada (pelo texto de tecla) dentro de SHORTCUTS.
const FOOTER_KEYS = ["Shift+Enter", "⌘Enter / Ctrl+Enter", "⌘S / Ctrl+S", "Esc", "⌘. / Ctrl+."];
const FOOTER_SHORTCUTS = FOOTER_KEYS.map((k) => {
  const found = SHORTCUTS.find(([keys]) => keys === k);
  if (!found && import.meta.env.DEV) console.warn(`Atalho do rodapé ausente em SHORTCUTS: ${k}`);
  return found;
}).filter((s): s is (typeof SHORTCUTS)[number] => s !== undefined);

// Teclas no formato "variante Mac / variante demais": exibe só a da plataforma atual.
function platformKeys(keys: string): string {
  const [mac = keys, other] = keys.split(" / ");
  return other !== undefined && mac.includes("⌘") ? (IS_MAC ? mac : other) : keys;
}

export function AppShell({
  entry,
  terminal,
  children,
}: {
  entry: NotebookEntry | null;
  terminal: TerminalStore;
  children: ReactNode;
}) {
  const leftOpen = useWorkspace((s) => s.leftOpen);
  const rightOpen = useWorkspace((s) => s.rightOpen);
  const focusMode = useWorkspace((s) => s.focusMode);
  const leftWidth = useLayout((s) => s.sidePanelWidth);
  const rightWidth = useLayout((s) => s.rightPanelWidth);
  const setLeftWidth = useLayout((s) => s.setSidePanelWidth);
  const setRightWidth = useLayout((s) => s.setRightPanelWidth);
  const resetRightWidth = useLayout((s) => s.resetRightPanelWidth);
  const infoKind = useCatalog((s) => s.info?.kind ?? null);
  const baseWidth = useRef(0);
  // Terminal em evidência lido pelo listener global (registrado uma vez).
  const terminalRef = useRef(terminal);
  terminalRef.current = terminal;
  // O dock passou a mostrar outro dono: um foco pedido ao anterior (ex.: ⌃` com o POST em voo)
  // não pode chegar ao teclado quando ele voltar à tela sem ação do usuário.
  const shownTerminal = useRef(terminal);
  useEffect(() => {
    const previous = shownTerminal.current;
    if (previous === terminal) return;
    previous.getState().cancelFocusRequest();
    shownTerminal.current = terminal;
  }, [terminal]);
  // O modo foco desmonta o dock: o foco pendente não pode chegar ao teclado quando ele sair do modo foco.
  useEffect(() => {
    if (focusMode) terminal.getState().cancelFocusRequest();
  }, [focusMode, terminal]);
  const showLeft = !focusMode && leftOpen;
  const showRight = !focusMode && rightOpen;

  // Listener global (também no editor/inputs): Cmd/Ctrl+. (modo foco), Cmd/Ctrl+B e Alt+Cmd/Ctrl+B (laterais; fora do
  // macOS cedem ao xterm) e Ctrl+` (dock; tecla física, vale sempre). Com a janela Settings aberta, só são engolidos:
  // não agem no app por baixo dela, e o evento segue (sem stopPropagation) até a janela.
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey && e.code === "Backquote") {
        e.preventDefault();
        if (isSettingsOpen()) return;
        e.stopPropagation();
        if (!e.repeat) toggleTerminalPanel(terminalRef.current);
        return;
      }
      const mod = IS_MAC ? e.metaKey && !e.ctrlKey : e.ctrlKey && !e.metaKey;
      if (!mod || e.shiftKey) return;
      if (!IS_MAC && (e.target as Element | null)?.closest?.('[data-testid="terminal-screen"]')) return;
      // Com Alt, e.key de "B" pode vir como "∫" no macOS: nesse caso vale a tecla física.
      const isB = e.key.toLowerCase() === "b" || (e.altKey && e.code === "KeyB");
      const isDot = e.key === ".";
      if (e.altKey ? !isB : !isB && !isDot) return;
      e.preventDefault();
      if (e.repeat || isSettingsOpen()) return;
      const ws = useWorkspace.getState();
      if (isB) (e.altKey ? ws.toggleRight : ws.toggleLeft)();
      else ws.toggleFocusMode();
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, []);
  return (
    <div className={styles.shell}>
      <Banner entry={entry} terminal={terminal} />
      <div className={styles.body}>
        {showLeft ? (
          <>
            <SidePanel side="left" label="Left panel" width={leftWidth}>
              <Explorer side="left" />
            </SidePanel>
            <ResizeHandle
              orientation="vertical"
              label="Resize left panel"
              onDragStart={() => {
                baseWidth.current = useLayout.getState().sidePanelWidth;
              }}
              onDrag={(d) => setLeftWidth(Math.min(baseWidth.current + d, window.innerWidth / 2))}
              onReset={() => setLeftWidth(DEFAULT_SIDE_PANEL_WIDTH)}
            />
          </>
        ) : null}
        <div className={styles.center}>
          <main className={styles.content}>{children}</main>
          <TerminalDock terminal={terminal} />
        </div>
        {showLeft && infoKind === "table" ? <TableInfoPanel /> : null}
        {showLeft && infoKind === "catalog" ? <CatalogInfoPanel /> : null}
        {showRight ? (
          <>
            <ResizeHandle
              orientation="vertical"
              label="Resize right panel"
              onDragStart={() => {
                baseWidth.current = useLayout.getState().rightPanelWidth;
              }}
              onDrag={(d) => setRightWidth(Math.min(baseWidth.current - d, window.innerWidth / 2))}
              onReset={resetRightWidth}
            />
            <SidePanel side="right" label="Right panel" width={rightWidth}>
              <Explorer side="right" />
            </SidePanel>
          </>
        ) : null}
      </div>
      <footer className={styles.shortcutBar} aria-label="Keyboard shortcuts" data-testid="shortcut-bar">
        {FOOTER_SHORTCUTS.map(([keys, what]) => (
          <span key={keys}>
            <kbd>{platformKeys(keys)}</kbd>
            {what}
          </span>
        ))}
        <SystemResources />
      </footer>
      <ShortcutsDialog />
      <AboutDialog />
    </div>
  );
}
