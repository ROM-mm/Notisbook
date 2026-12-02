/**
 * Barra superior única do shell: marca N + "notisbook" (botão que alterna os menus),
 * menus File/Edit/View/Run/Help/About revelados no hover/foco da marca ou do próprio
 * menu, por clique/Enter/Espaço na marca ou com um menu aberto; Esc ou clique fora
 * fecham. Logo depois da marca, à esquerda: abas abertas (notebooks e documentos de
 * texto) lado a lado (quadradinho verde no ativo = rota, cinza nos demais; não salvo em
 * itálico; × no hover, clique do meio fecha, com confirmação se houver alteração; "+" no
 * fim cria notebook) — a menubar revelada pela marca se sobrepõe a essa lista enquanto
 * visível. No canto direito: estado de salvamento (do notebook ou do documento ativo),
 * controles do kernel do notebook ativo (seletor com estado, ▶, ■, ↻, ⋮) e os
 * toggles das laterais esquerda (⌘B) e direita (⌥⌘B), do dock de terminal (⌃`) e do
 * modo foco (⌘.).
 *
 * `entry` (do `AppShell`): notebook da aba ativa ou, numa aba de documento, o último
 * notebook ativo — este último só alimenta o toggle de terminal; kernel, Save e menus
 * olham a rota e o ignoram.
 */
import { type FocusEvent, type KeyboardEvent, useEffect, useId, useRef, useState } from "react";
import { useStore } from "zustand";
import { basename } from "../../lib/paths";
import { NotebookProvider, useNotebook } from "../../state/notebookContext";
import { activeDocumentPath, activeTabPath, useRouter } from "../../state/router";
import { selectHasLiveSessions, useTerminal } from "../../state/terminal";
import {
  type DocumentEntry,
  getDocumentEntry,
  getTab,
  type NotebookEntry,
  openTab,
  type TabKind,
  useWorkspace,
} from "../../state/workspace";
import { KernelToolbar } from "../kernel/KernelToolbar";
import { toggleTerminalPanel } from "../terminal/TerminalDock";
import dockStyles from "../terminal/TerminalDock.module.css";
import styles from "./Banner.module.css";
import { CloseIcon, FocusIcon, HomeBrandMark, PanelLeftIcon, PanelRightIcon, PlusIcon, TerminalIcon } from "./icons";
import { MenuBar, newNotebook } from "./MenuBar";

function SaveState() {
  const saving = useNotebook((s) => s.saving);
  const saveError = useNotebook((s) => s.saveError);
  const dirty = useNotebook((s) => s.dirty);
  const ready = useNotebook((s) => s.status === "ready");
  if (!ready) return null;
  if (!saving && !saveError && dirty) return null;
  const text = saving ? "Saving…" : saveError ? "Save failed" : "Saved";
  return (
    <span className={saveError ? `${styles.saveText} ${styles.saveError}` : styles.saveText} title={saveError ?? undefined} data-testid="save-state">
      {text}
    </span>
  );
}

function DocumentSaveState({ entry }: { entry: DocumentEntry }) {
  const status = useStore(entry.document, (s) => s.status);
  const saving = useStore(entry.document, (s) => s.saving);
  const saveError = useStore(entry.document, (s) => s.saveError);
  const dirty = useStore(entry.document, (s) => s.dirty);
  const readonly = useStore(entry.document, (s) => s.readonly);
  if (status !== "ready") return null;
  if (!saving && !saveError && dirty) return null;
  const text = saving ? "Saving…" : saveError ? "Save failed" : readonly ? "Read-only" : "Saved";
  return (
    <span className={saveError ? `${styles.saveText} ${styles.saveError}` : styles.saveText} title={saveError ?? undefined} data-testid="save-state">
      {text}
    </span>
  );
}

function PanelToggle({ side }: { side: "left" | "right" }) {
  const open = useWorkspace((s) => (side === "left" ? s.leftOpen : s.rightOpen) && !s.focusMode);
  const toggle = useWorkspace((s) => (side === "left" ? s.toggleLeft : s.toggleRight));
  const left = side === "left";
  return (
    <button
      type="button"
      className={styles.toggle}
      data-testid={`toggle-${side}-panel`}
      title={left ? "Left panel (⌘B)" : "Right panel (⌥⌘B)"}
      aria-label={left ? "Left panel" : "Right panel"}
      aria-pressed={open}
      onClick={toggle}
    >
      {left ? <PanelLeftIcon size={15} /> : <PanelRightIcon size={15} />}
    </button>
  );
}

/**
 * Toggle `>_` do dock de terminal (painel inferior) do notebook ativo — numa aba de
 * documento, do último notebook ativo. Ligado com o dock visível; desligado com sessão
 * viva, mostra um ponto verde. Sem notebook (nenhum aberto, ou fora de aba) fica
 * desabilitado (o terminal é por notebook).
 */
function TerminalToggle({ entry }: { entry: NotebookEntry | null }) {
  return entry ? <LiveTerminalButton key={entry.path} entry={entry} /> : <TerminalPanelButton entry={null} open={false} live={false} />;
}

function LiveTerminalButton({ entry }: { entry: NotebookEntry }) {
  const focusMode = useWorkspace((s) => s.focusMode);
  const visible = useTerminal(entry.terminal, (s) => s.visible);
  const live = useTerminal(entry.terminal, selectHasLiveSessions);
  return <TerminalPanelButton entry={entry} open={visible && !focusMode} live={live} />;
}

function TerminalPanelButton({ entry, open, live }: { entry: NotebookEntry | null; open: boolean; live: boolean }) {
  return (
    <button
      type="button"
      className={`${styles.toggle} ${dockStyles.toggleHost}`}
      data-testid="toggle-terminal-panel"
      title="Toggle terminal panel (⌃`)"
      aria-label="Terminal panel"
      aria-pressed={open}
      disabled={!entry}
      onClick={() => entry && toggleTerminalPanel(entry)}
    >
      <TerminalIcon size={15} />
      {live && !open ? <span className={dockStyles.liveDot} title="Terminal session running" data-testid="terminal-live-dot" /> : null}
    </button>
  );
}

function FocusToggle() {
  const on = useWorkspace((s) => s.focusMode);
  const toggle = useWorkspace((s) => s.toggleFocusMode);
  return (
    <button
      type="button"
      className={styles.toggle}
      data-testid="toggle-focus"
      title="Focus mode (⌘.)"
      aria-label="Focus mode"
      aria-pressed={on}
      onClick={toggle}
    >
      <FocusIcon size={15} />
    </button>
  );
}

function OpenTab({ path, active }: { path: string; active: boolean }) {
  const entry = getTab(path);
  if (!entry) return null;
  return entry.kind === "notebook" ? (
    <NotebookTab path={path} active={active} entry={entry} />
  ) : (
    <DocumentTab path={path} active={active} entry={entry} />
  );
}

function NotebookTab({ path, active, entry }: { path: string; active: boolean; entry: NotebookEntry }) {
  const dirty = useStore(entry.notebook, (s) => s.dirty);
  return <TabItem path={path} kind="notebook" active={active} dirty={dirty} />;
}

function DocumentTab({ path, active, entry }: { path: string; active: boolean; entry: DocumentEntry }) {
  const dirty = useStore(entry.document, (s) => s.dirty);
  return <TabItem path={path} kind="document" active={active} dirty={dirty} />;
}

function TabItem({ path, kind, active, dirty }: { path: string; kind: TabKind; active: boolean; dirty: boolean }) {
  const closeTab = useWorkspace((s) => s.closeTab);
  const name = basename(path);
  return (
    <div
      className={styles.nb}
      data-active={active || undefined}
      data-dirty={dirty || undefined}
      data-testid="notebook-tab"
      data-kind={kind}
      data-path={path}
      title={dirty ? `${path} · Unsaved changes` : path}
    >
      <button
        type="button"
        role="tab"
        aria-selected={active}
        className={styles.nbMain}
        onClick={() => openTab(path)}
        onAuxClick={(e) => e.button === 1 && closeTab(path)}
      >
        <span className={styles.nbMark} aria-hidden="true" />
        <span className={styles.nbLabel}>{name}</span>
        {dirty ? <span className={styles.srOnly}> (unsaved changes)</span> : null}
      </button>
      <button
        type="button"
        className={styles.nbClose}
        aria-label={`Close ${name}`}
        title="Close"
        data-testid="notebook-tab-close"
        onClick={() => closeTab(path)}
      >
        <CloseIcon size={10} />
      </button>
    </div>
  );
}

/** Abas abertas (notebooks e documentos) à esquerda da barra, logo após a marca; o "+" cria um notebook. */
function OpenTabs({ entry }: { entry: NotebookEntry | null }) {
  const tabs = useWorkspace((s) => s.tabs);
  const active = useRouter((s) => activeTabPath(s.route));
  if (tabs.length === 0) return null;
  return (
    <div className={styles.nbBar}>
      <div className={styles.nbList} role="tablist" aria-label="Open tabs">
        {tabs.map((p) => (
          <OpenTab key={p} path={p} active={p === active} />
        ))}
      </div>
      <button
        type="button"
        className={styles.nbAdd}
        aria-label="New notebook"
        title="New notebook"
        data-testid="tab-new"
        onClick={() => newNotebook(entry)}
      >
        <PlusIcon size={13} />
      </button>
    </div>
  );
}

/**
 * Estado da área da marca: "auto" = menus aparecem só por hover/foco de teclado (CSS);
 * "open" = fixados por clique/teclado na marca; "closed" = dispensados (clique na
 * marca, Esc ou clique fora) mesmo com ponteiro/foco ainda na área — volta a "auto"
 * quando o ponteiro ou o foco entram de novo.
 */
type BrandMenuState = "auto" | "open" | "closed";

function BrandMenu({ entry, doc }: { entry: NotebookEntry | null; doc: DocumentEntry | null }) {
  const [state, setState] = useState<BrandMenuState>("auto");
  const areaRef = useRef<HTMLDivElement>(null);
  const brandRef = useRef<HTMLButtonElement>(null);
  const menubarId = useId();

  useEffect(() => {
    if (state !== "open") return;
    const onDown = (e: MouseEvent) => {
      if (areaRef.current && !areaRef.current.contains(e.target as Node)) setState("closed");
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [state]);

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    // Um dropdown aberto consome o próprio Esc (stopPropagation) e só se fecha; o Esc
    // com o dropdown fechado (foco na marca ou num gatilho File/Edit/…) chega aqui.
    if (e.key !== "Escape") return;
    e.preventDefault();
    setState("closed");
    if (e.target !== brandRef.current) brandRef.current?.focus();
  };

  const onFocus = (e: FocusEvent<HTMLDivElement>) => {
    const fromOutside = !areaRef.current?.contains(e.relatedTarget as Node | null);
    if (state === "closed" && (fromOutside || (e.target as Node) !== brandRef.current)) setState("auto");
  };

  return (
    <div
      ref={areaRef}
      className={styles.brandArea}
      data-state={state}
      onKeyDown={onKeyDown}
      onFocus={onFocus}
      onMouseEnter={() => setState((s) => (s === "closed" ? "auto" : s))}
    >
      <button
        ref={brandRef}
        type="button"
        className={styles.brand}
        aria-label="Notisbook menus"
        aria-expanded={state === "open"}
        aria-controls={menubarId}
        data-testid="brand-menu-toggle"
        onClick={() => setState((s) => (s === "open" ? "closed" : "open"))}
      >
        <HomeBrandMark size={18} />
        <span className={styles.wordmark}>notisbook</span>
      </button>
      <MenuBar entry={entry} doc={doc} id={menubarId} />
    </div>
  );
}

export function Banner({ entry }: { entry: NotebookEntry | null }) {
  const docPath = useRouter((s) => activeDocumentPath(s.route));
  // Re-render quando a aba do documento é criada/fechada (o mapa de entradas não é reativo).
  useWorkspace((s) => s.tabs);
  const doc = docPath ? (getDocumentEntry(docPath) ?? null) : null;
  // Na aba de documento, `entry` é só o dono do terminal: kernel, Save e menus não o usam.
  const notebook = docPath ? null : entry;
  return (
    <header className={styles.banner} aria-label="Notisbook">
      <BrandMenu entry={notebook} doc={doc} />
      <OpenTabs entry={notebook} />
      <div className={styles.actions}>
        {notebook ? (
          <NotebookProvider entry={notebook}>
            <SaveState />
            <KernelToolbar />
          </NotebookProvider>
        ) : null}
        {doc ? <DocumentSaveState key={doc.path} entry={doc} /> : null}
        <span className={styles.toggles}>
          <PanelToggle side="left" />
          <PanelToggle side="right" />
          <TerminalToggle entry={entry} />
          <FocusToggle />
        </span>
      </div>
    </header>
  );
}
