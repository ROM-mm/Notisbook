/**
 * Cartão FILES do Explorer (chave interna `notebooks`): título recolhível (corpo desmontado) e a árvore expansível
 * (`NotebookTree`, estado em `state/notebookTree`). Cria pasta na pasta alvo (`targetDir`), troca a pasta raiz (`+`).
 * Menu de contexto: em pasta e na área vazia, New folder / New file… / New notebook; em qualquer item, Rename
 * (inline) e Delete. "New file…" aceita só as extensões de texto (`newFileKind`); `.ipynb` cria notebook.
 * Clicar num notebook abre/foca a aba (`/notebooks/<path>`); num arquivo de texto, a aba do editor (`/edit/<path>`).
 * Trocar a raiz fecha todas as abas antes. Renomear um arquivo aberto em aba é bloqueado (a aba — e, no
 * notebook, a sessão do kernel — apontam para o caminho antigo): feche a aba antes; excluir segue a mesma regra.
 * A árvore se atualiza sozinha (`useTreeAutoRefresh`): ao focar a janela e, enquanto houver terminal aberto,
 * a cada `AUTO_REFRESH_MS` — arquivos criados no shell aparecem sem Reload.
 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  ApiError,
  type ContentEntry,
  createEntry,
  createTextFile,
  deleteEntry,
  errorMessage,
  NEW_FILE_HINT,
  newFileKind,
  renameEntry,
} from "../../api";
import { chooseDirectory } from "../../api/files";
import { putNotebooksRoot, validateNotebooksRoot } from "../../api/notebooksRoot";
import { dirname, joinPath, NOTEBOOK_EXT } from "../../lib/paths";
import { useLayout } from "../../state/layout";
import { selectTargetDir, useNotebookTree } from "../../state/notebookTree";
import { useRecent } from "../../state/recent";
import { openDocument, openNotebook } from "../../state/router";
import { selectHasLiveSessions, type TerminalStore } from "../../state/terminal";
import { closeAllTabs, createUntitledNotebook, getEntry, isOpenUnder, reloadSamples, useWorkspace } from "../../state/workspace";
import { FolderIcon, PlusIcon, RefreshIcon } from "../shell/icons";
import { CardTitle } from "../data/CardTitle";
import { DirectoryPicker } from "../data/DirectoryPicker";
import cardStyles from "../data/DataPanel.module.css";
import styles from "./FileBrowser.module.css";
import { type CreateEntryKind, type Draft, NotebookTree } from "./NotebookTree";

const SESSIONS_RETRIES = 6;
const SESSIONS_RETRY_MS = 500;
/** Espera após o último `resize` da janela antes de remedir a largura do painel. */
const RESIZE_DEBOUNCE_MS = 150;

/** Intervalo da recarga automática da árvore enquanto houver terminal aberto (o shell cria arquivos por fora). */
const AUTO_REFRESH_MS = 5000;

function withNotebookExt(name: string): string {
  return name.toLowerCase().endsWith(NOTEBOOK_EXT) ? name : `${name}${NOTEBOOK_EXT}`;
}

/**
 * Há terminal aberto? Alguma aba de notebook com sessão de shell viva (não `exited`) — o dock pode
 * estar escondido, mas o shell segue podendo criar arquivos. Só lê os stores de terminal (assina cada um).
 */
function useTerminalOpen(): boolean {
  const tabs = useWorkspace((s) => s.tabs);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const stores = tabs.map((p) => getEntry(p)?.terminal).filter((t): t is TerminalStore => t !== undefined);
    const update = () => setOpen(stores.some((t) => selectHasLiveSessions(t.getState())));
    update();
    const unsubscribe = stores.map((t) => t.subscribe(update));
    return () => unsubscribe.forEach((off) => off());
  }, [tabs]);
  return open;
}

/**
 * Recarga automática das pastas abertas: ao focar a janela e a cada `AUTO_REFRESH_MS` enquanto houver
 * terminal aberto. `refreshOpen` não sobrepõe recargas nem perde expansão/seleção; o intervalo para sem terminal
 * e pula voltas com a aba do navegador oculta.
 */
function useTreeAutoRefresh(): void {
  const terminalOpen = useTerminalOpen();
  useEffect(() => {
    const onFocus = () => void useNotebookTree.getState().refreshOpen();
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, []);
  useEffect(() => {
    if (!terminalOpen) return;
    const id = window.setInterval(() => {
      if (document.visibilityState === "visible") void useNotebookTree.getState().refreshOpen();
    }, AUTO_REFRESH_MS);
    return () => window.clearInterval(id);
  }, [terminalOpen]);
}

export function FileBrowser({ collapsed, onToggle, onExpand }: { collapsed: boolean; onToggle: () => void; onExpand: () => void }) {
  const root = useWorkspace((s) => s.root);
  const applyRoot = useWorkspace((s) => s.applyRoot);
  const rootStatus = useNotebookTree((s) => s.dirs[""]?.status);
  const rootError = useNotebookTree((s) => s.dirs[""]?.error);
  const targetDir = useNotebookTree(selectTargetDir);
  const hasSelection = useNotebookTree((s) => s.selected !== null);
  const [draft, setDraft] = useState<Draft>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [switching, setSwitching] = useState(false);
  const [manual, setManual] = useState(false);
  const sectionRef = useRef<HTMLElement>(null);
  const headerRef = useRef<HTMLDivElement>(null);
  const widthManual = useLayout((s) => s.rightPanelWidthManual);

  // Ajusta o painel à largura do conteúdo (encolhe e alarga) enquanto não houver arraste manual.
  // Necessário = maior entre o cabeçalho (título + ícones no gap de design) e a linha do nome mais longo
  // (texto sem truncar, medido por Range, mais a extensão quando houver), mais a folga fixa à direita de cada um. Recolhido não há linhas.
  const fitToContent = useCallback(() => {
    const layout = useLayout.getState();
    const section = sectionRef.current;
    const panel = section?.closest<HTMLElement>('[data-testid^="side-panel-"]');
    if (layout.rightPanelWidthManual || !section || !panel) return;
    const panelRect = panel.getBoundingClientRect();
    let needed = 0;
    // `contentRight`: borda direita do conteúdo intrínseco de `box`; a folga até a borda do painel não depende da largura.
    const consider = (box: Element, contentRight: number) => {
      needed = Math.max(needed, contentRight - panelRect.left + (panelRect.right - box.getBoundingClientRect().right));
    };
    const header = headerRef.current;
    if (header) {
      const cs = getComputedStyle(header);
      const kids = Array.from(header.children);
      const gaps = (parseFloat(cs.columnGap) || 0) * Math.max(0, kids.length - 1);
      const kidsWidth = kids.reduce((sum, k) => sum + k.getBoundingClientRect().width, 0);
      consider(header, header.getBoundingClientRect().left + parseFloat(cs.paddingLeft) + kidsWidth + gaps + parseFloat(cs.paddingRight));
    }
    const range = document.createRange();
    section.querySelectorAll<HTMLElement>(`.${styles.row}`).forEach((row) => {
      const name = row.querySelector<HTMLElement>(`.${styles.treeName}`);
      if (!name) return;
      range.selectNodeContents(name);
      const rowStyle = getComputedStyle(row);
      // Extensão à direita do nome (arquivos comuns): soma a largura dela e o gap da linha.
      const ext = row.querySelector<HTMLElement>("[data-tree-ext]");
      const extWidth = ext ? ext.getBoundingClientRect().width + (parseFloat(rowStyle.columnGap) || 0) : 0;
      consider(row, name.getBoundingClientRect().left + range.getBoundingClientRect().width + extWidth + parseFloat(rowStyle.paddingRight));
    });
    if (needed > 0) layout.fitRightPanelWidth(needed);
  }, []);
  // `collapsed` troca as linhas medidas; `widthManual` remede quando o duplo clique zera a flag.
  useLayoutEffect(() => {
    fitToContent();
  }, [collapsed, widthManual, fitToContent]);
  // Remede uma vez após a Roboto carregar: antes dela o texto sai medido com a fonte reserva.
  useEffect(() => {
    let active = true;
    void document.fonts.ready.then(() => {
      if (active) fitToContent();
    });
    return () => {
      active = false;
    };
  }, [fitToContent]);
  // O teto (metade da janela) só vale no momento da medição: remede ao redimensionar a janela, com debounce.
  // Largura manual segue intocada (`fitToContent` sai cedo com `rightPanelWidthManual`).
  useEffect(() => {
    let timer: number | undefined;
    const onResize = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(fitToContent, RESIZE_DEBOUNCE_MS);
    };
    window.addEventListener("resize", onResize);
    return () => {
      window.removeEventListener("resize", onResize);
      window.clearTimeout(timer);
    };
  }, [fitToContent]);

  useEffect(() => {
    useNotebookTree.getState().ensureRoot();
  }, []);

  useTreeAutoRefresh();

  // Com a seleção ativa e sem edição inline, o Esc a limpa, mas só com o foco na árvore
  // (Esc de menu/diálogo fora dela não pode apagar a pasta-alvo).
  useEffect(() => {
    if (!hasSelection || draft !== null) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (e.target instanceof Element && e.target.closest('[role="tree"]')) useNotebookTree.getState().select(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [hasSelection, draft]);

  // Feedback só existe no corpo, desmontado quando recolhido: expande antes de exibi-lo.
  function showNotice(message: string) {
    setNotice(message);
    onExpand();
  }

  function openManual() {
    setManual(true);
    onExpand();
  }

  function startCreate(dir: string, entry: CreateEntryKind) {
    onExpand();
    const tree = useNotebookTree.getState();
    setNotice(entry === "file" ? `Name the file with ${NEW_FILE_HINT}.` : null);
    tree.expandTo(dir);
    setDraft({ kind: "create", dir, entry });
  }

  /** Erros (extensão recusada, 409, 400…) sobem ao `NameInput`, que os mostra e mantém o campo aberto. */
  async function handleCreate(dir: string, entry: CreateEntryKind, name: string) {
    const path = joinPath(dir, name);
    const tree = useNotebookTree.getState();
    if (entry === "folder") {
      await createEntry(path, "directory");
      setDraft(null);
      await tree.reload(dir);
      showNotice(`Folder “${name}” created.`);
      return;
    }
    const kind = newFileKind(name);
    if (kind === null) throw new Error(`Use one of: ${NEW_FILE_HINT}.`);
    if (kind === "notebook") await createEntry(path, "notebook");
    else await createTextFile(path);
    setDraft(null);
    await tree.reload(dir);
    tree.select({ path, type: kind === "notebook" ? "notebook" : "file" });
    showNotice(`“${name}” created.`);
    if (kind === "notebook") openNotebook(path);
    else openDocument(path);
  }

  async function newNotebook(dir: string) {
    setDraft(null);
    try {
      await createUntitledNotebook(dir);
    } catch (err) {
      showNotice(errorMessage(err));
    }
  }

  /** PUT da raiz; após fechar abas, o DELETE das sessões pode ainda estar em voo → repete em `sessions_active`. */
  async function putRoot(path: string, retries: number) {
    for (let attempt = 0; ; attempt++) {
      try {
        return await putNotebooksRoot(path);
      } catch (err) {
        const busy = err instanceof ApiError && err.detail === "sessions_active";
        if (!busy || attempt >= retries) throw err;
        await new Promise((resolve) => setTimeout(resolve, SESSIONS_RETRY_MS));
      }
    }
  }

  async function changeRoot(path: string) {
    // Valida antes de fechar abas: uma pasta recusada não custa o trabalho aberto.
    try {
      await validateNotebooksRoot(path);
    } catch (err) {
      showNotice(errorMessage(err));
      return;
    }
    const open = useWorkspace.getState().tabs.length;
    if (open > 0) {
      if (!window.confirm(`Changing the notebooks folder closes ${open === 1 ? "the open tab" : `all ${open} open tabs`}. Continue?`)) return;
      if (!closeAllTabs()) return;
    }
    try {
      const next = await putRoot(path, open > 0 ? SESSIONS_RETRIES : 0);
      setManual(false);
      applyRoot(next);
      setDraft(null);
      const tree = useNotebookTree.getState();
      tree.reset();
      showNotice(`Notebooks folder set to “${next.name}”.`);
      await tree.reload("");
    } catch (err) {
      showNotice(errorMessage(err));
    }
  }

  async function chooseRoot() {
    onExpand();
    setSwitching(true);
    setNotice(null);
    try {
      const res = await chooseDirectory(root?.path, undefined, "notebooks");
      if (res.path) await changeRoot(res.path);
    } catch (err) {
      const status = err instanceof ApiError ? err.status : null;
      if (status === 409) showNotice("A folder picker is already open. Check Finder (it may be behind the browser).");
      else if (status === 504) showNotice("Timed out choosing the folder.");
      else {
        showNotice(status === 501 ? "Native picker unavailable on this system. Enter the path below." : `${errorMessage(err)} Enter the path below.`);
        openManual();
      }
    } finally {
      setSwitching(false);
    }
  }

  async function handleRename(entry: ContentEntry, rawName: string) {
    const name = entry.type === "notebook" ? withNotebookExt(rawName) : rawName;
    const parent = dirname(entry.path);
    const target = joinPath(parent, name);
    await renameEntry(entry.path, target);
    useRecent.getState().rename(entry.path, target);
    reloadSamples();
    const tree = useNotebookTree.getState();
    tree.forget(entry.path);
    setDraft(null);
    showNotice(`“${entry.name}” renamed to “${name}”.`);
    await tree.reload(parent);
    tree.select({ path: target, type: entry.type });
  }

  function startRename(entry: ContentEntry) {
    if (isOpenUnder(entry.path)) {
      showNotice(`Close the tab for “${entry.name}” (or for files inside it) before renaming.`);
      return;
    }
    setDraft({ kind: "rename", path: entry.path });
  }

  async function handleDelete(entry: ContentEntry) {
    if (isOpenUnder(entry.path)) {
      showNotice(`Close the tab for “${entry.name}” (or for files inside it) before deleting.`);
      return;
    }
    const suffix = entry.type === "dir" ? " and everything in it" : "";
    if (!window.confirm(`Delete “${entry.name}”${suffix}? This cannot be undone.`)) return;
    const tree = useNotebookTree.getState();
    try {
      await deleteEntry(entry.path);
      useRecent.getState().removeUnder(entry.path);
      reloadSamples();
      tree.forget(entry.path);
      showNotice(`“${entry.name}” deleted.`);
    } catch (err) {
      showNotice(errorMessage(err));
    }
    await tree.reload(dirname(entry.path));
  }

  return (
    <section
      className={`${cardStyles.section} ${collapsed ? cardStyles.sectionCollapsed : ""}`}
      data-testid="file-browser"
      ref={sectionRef}
      aria-labelledby="notebooks-title"
    >
      <div className={cardStyles.sectionHeader} ref={headerRef}>
        <CardTitle
          id="notebooks-title"
          label="Files"
          collapsed={collapsed}
          onToggle={onToggle}
          title={root?.name ?? undefined}
        />
        <div className={cardStyles.sectionActions}>
          <button type="button" className="btn btn-ghost" title="Reload" aria-label="Reload" onClick={() => useNotebookTree.getState().reloadAll()}>
            <RefreshIcon size={14} />
          </button>
          <button
            type="button"
            className="btn btn-ghost"
            title={targetDir ? `New folder in ${targetDir}` : "New folder"}
            aria-label="New folder"
            disabled={rootStatus !== "ready"}
            onClick={() => startCreate(targetDir, "folder")}
          >
            <FolderIcon size={14} />
          </button>
          <button
            type="button"
            className="btn btn-ghost"
            title={root?.locked ? "Notebooks folder fixed by --root" : switching ? "Opening Finder…" : "Change notebooks folder"}
            aria-label="Change notebooks folder"
            data-testid="files-change-root"
            disabled={root === null || root.locked || switching}
            onClick={() => void chooseRoot()}
          >
            <PlusIcon size={14} />
          </button>
        </div>
      </div>

      {collapsed ? null : (
        <>
          {notice ? (
            <p className={styles.notice} role="status">
              {notice}
            </p>
          ) : null}

          {manual ? (
            <DirectoryPicker initialPath={root?.path ?? null} onSelect={(p) => void changeRoot(p)} onCancel={() => setManual(false)} />
          ) : null}

          {rootStatus === "error" ? (
            <div className={styles.error} role="alert">
              <span>Could not list the notebooks folder: {rootError}</span>
              <button type="button" className="btn" onClick={() => void useNotebookTree.getState().reload("")}>
                Try again
              </button>
            </div>
          ) : null}

          <div className={cardStyles.tree}>
            <NotebookTree
              draft={draft}
              onContentChange={fitToContent}
              onCreate={handleCreate}
              onStartCreate={startCreate}
              onNewNotebook={(dir) => void newNotebook(dir)}
              onRename={handleRename}
              onCancelDraft={() => setDraft(null)}
              onStartRename={startRename}
              onDelete={(entry) => void handleDelete(entry)}
            />
          </div>
        </>
      )}
    </section>
  );
}
