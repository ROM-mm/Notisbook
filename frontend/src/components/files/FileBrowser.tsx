/**
 * Cartão FILES do Explorer (chave interna `notebooks`): título recolhível e a árvore expansível (`NotebookTree`,
 * estado em `state/notebookTree`). Cria pasta na pasta alvo (`targetDir`) e troca a pasta raiz (`+`), fechando
 * antes todas as abas e trocando o shell da raiz. Menu de contexto: New folder / New file… / New notebook (em pasta
 * e na área vazia), Rename inline e Delete; "New file…" aceita só extensões de texto (`newFileKind`). Clicar abre
 * a aba do notebook (`/notebooks/<path>`) ou do editor (`/edit/<path>`). Renomear vale com o item aberto: o backend
 * re-chaveia kernel e terminais e as abas passam ao caminho novo. Excluir pede uma confirmação que lista as abas
 * que fecham (edição não salva, kernel e terminais) e só depois pede o DELETE.
 * "SDP deploy" (menu de pasta): a prévia (`dry_run`) abre um diálogo com o destino, e só confirmar faz o POST real
 * com o `fingerprint` dela; 409 `deploy_preview_stale` refaz a prévia. O fim vem do WS do job, com recurso ao
 * `GET /api/jobs/{id}`; o sucesso é silencioso e a falha mostra o erro do backend como veio.
 * A árvore se atualiza sozinha (`useTreeAutoRefresh`): ao focar a janela e, com terminal aberto, a cada
 * `AUTO_REFRESH_MS`.
 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  ApiError,
  type ContentEntry,
  createEntry,
  createTextFile,
  deleteEntry,
  errorMessage,
  getJob,
  isTextFilePath,
  type Job,
  NEW_FILE_HINT,
  newFileKind,
  renameEntry,
  TEXT_FILE_EXTENSIONS,
} from "../../api";
import { chooseDirectory } from "../../api/files";
import { putNotebooksRoot, validateNotebooksRoot } from "../../api/notebooksRoot";
import { deploySdpProject, previewSdpDeploy, SDP_DEPLOY_PREVIEW_STALE, type SdpDeployPreview } from "../../api/sdp";
import { basename, dirname, joinPath, NOTEBOOK_EXT } from "../../lib/paths";
import { useLayout } from "../../state/layout";
import { selectTargetDir, useNotebookTree } from "../../state/notebookTree";
import { useRecent } from "../../state/recent";
import { openDocument, openNotebook } from "../../state/router";
import { selectHasLiveSessions, type TerminalStore } from "../../state/terminal";
import {
  beginRename,
  closeAllTabs,
  createUntitledNotebook,
  discardTabs,
  endRename,
  getDocumentEntry,
  getEntry,
  getTab,
  isTabDirty,
  openTabsUnder,
  rebaseTabs,
  reloadSamples,
  rootTerminal,
  useWorkspace,
} from "../../state/workspace";
import dlg from "../../styles/dialog.module.css";
import { JobStream } from "../../ws/jobs";
import { ConfirmDialog } from "../shell/ConfirmDialog";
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

/**
 * Recusa do backend com sessão ocupada sob o caminho. No DELETE: fechar a aba encerra a sessão em segundo
 * plano, então o DELETE logo em seguida pode encontrá-la ainda registrada. No rename (PATCH): kernel ainda
 * iniciando ou reiniciando, terminal sendo criado ou reiniciado. Nos dois casos é passageiro: repete por um tempo curto.
 */
const IN_USE_DETAIL = "Path is in use by a running session";
const IN_USE_RETRIES = 10;
const IN_USE_RETRY_MS = 500;
const DELETE_DIALOG_TEST_ID = "files-delete-dialog";

/** Intervalo da consulta ao job de deploy SDP quando o stream de eventos cai. */
const SDP_POLL_MS = 1000;

/**
 * Etapa do deploy SDP: prévia em voo (`preview`), diálogo de confirmação aberto (`confirm`), POST real ou job em
 * andamento (`running`) e a falha (`failed`, com `message`); o sucesso não tem etapa, o deploy some. Só
 * `confirm` → `running` (botão Deploy do diálogo) faz o POST real.
 */
type SdpDeployStage = "preview" | "confirm" | "running" | "failed";

/** Fim de um deploy SDP: o sucesso não deixa rastro; a falha leva o texto do backend como veio. */
type SdpDeployOutcome = { ok: true } | { ok: false; message: string };

/** Deploy SDP de uma pasta, da prévia até o fim. */
interface SdpDeploy {
  /** Token do deploy (`sdpRun`): confirmar só vale se ainda for o corrente. */
  run: number;
  /** Nome da pasta do projeto (exibição). */
  name: string;
  /** Caminho da pasta relativo à raiz do FILES (corpo dos POSTs). */
  path: string;
  stage: SdpDeployStage;
  /** Prévia aceita (`dry_run`): o destino mostrado no diálogo e o `fingerprint` do POST real. */
  preview: SdpDeployPreview | null;
  /** Aviso do backend quando a prévia confirmada venceu: o diálogo reabre com a prévia nova e mostra o porquê. */
  notice: string | null;
  /** Na falha, o texto do backend como veio. */
  message: string | null;
}

function isSdpDeployRunning(deploy: SdpDeploy | null): boolean {
  return deploy !== null && deploy.stage !== "failed";
}

/** Fim do job lido por `GET /api/jobs/{id}`, ou `null` se ainda roda. */
function sdpJobOutcome(job: Job): SdpDeployOutcome | null {
  if (job.state === "succeeded") return { ok: true };
  if (job.state === "failed") return { ok: false, message: job.error ?? "failed" };
  return null;
}

/** Erro do deploy SDP no corpo do cartão: sem ele, uma falha passaria despercebida. */
function SdpDeployError({ deploy, onDismiss }: { deploy: SdpDeploy; onDismiss: () => void }) {
  return (
    <div className={styles.error} role="alert" data-testid="files-sdp-deploy-error">
      <strong>
        SDP deploy · <code>{deploy.name || "/"}</code>
      </strong>
      <span data-testid="files-sdp-deploy-error-text">{deploy.message}</span>
      <button type="button" className="btn" onClick={onDismiss}>
        Close
      </button>
    </div>
  );
}

/** Exclusão pendente de confirmação e o que ela fecha (abas sob o caminho, com o que se perde em cada uma). */
interface PendingDelete {
  entry: ContentEntry;
  /** Abas abertas sob o caminho (o próprio item ou arquivos dentro da pasta). */
  tabs: string[];
  /** Dessas, as com alteração não salva (descartada ao fechar). */
  dirty: string[];
  /** Notebooks com kernel ou terminal ativo (encerrados ao fechar). */
  running: string[];
}

function describeDelete(entry: ContentEntry): PendingDelete {
  const tabs = openTabsUnder(entry.path);
  const dirty = tabs.filter((p) => {
    const tab = getTab(p);
    return tab !== undefined && isTabDirty(tab);
  });
  const running = tabs.filter((p) => {
    const nb = getEntry(p);
    return nb !== undefined && (nb.kernel.getState().phase !== "none" || selectHasLiveSessions(nb.terminal.getState()));
  });
  return { entry, tabs, dirty, running };
}

/** Store de aba (notebook ou documento) no que o save precisa: o estado e a assinatura. */
interface SavingStore {
  getState(): { saving: boolean; saveError: string | null; save: () => Promise<boolean> };
  subscribe(listener: (state: { saving: boolean }) => void): () => void;
}

/** Resolve quando o store não tem save em andamento (na hora, se já não tiver). */
function saveSettled(store: SavingStore): Promise<void> {
  if (!store.getState().saving) return Promise.resolve();
  return new Promise((resolve) => {
    const unsubscribe = store.subscribe((s) => {
      if (s.saving) return;
      unsubscribe();
      resolve();
    });
  });
}

/** Tentativas de save por aba: cobre um save em voo e uma edição feita durante o PUT. */
const SAVE_ATTEMPTS = 3;

/**
 * Salva, pelo save normal de cada aba, as que têm alteração (notebook ou documento) dentre `paths`; um save
 * já em andamento é aguardado antes de conferir a alteração. A primeira que seguir com alteração interrompe
 * com o erro do save (ou um texto genérico) e diz que nada foi excluído e como seguir.
 */
async function saveDirtyTabs(paths: string[]): Promise<void> {
  for (const p of paths) {
    const tab = getTab(p);
    if (tab === undefined) continue;
    const store: SavingStore = tab.kind === "notebook" ? tab.notebook : tab.document;
    for (let attempt = 0; attempt < SAVE_ATTEMPTS; attempt++) {
      await saveSettled(store);
      if (!isTabDirty(tab)) break;
      const saved = await store.getState().save();
      // Falso sem save em andamento é falha que repetir não resolve (erro do PUT ou store não pronto).
      if (!saved && !store.getState().saving) break;
    }
    if (!isTabDirty(tab)) continue;
    const reason = store.getState().saveError ?? `Could not save ${basename(p)}.`;
    const sentence = /[.!?]$/.test(reason) ? reason : `${reason}.`;
    throw new Error(
      `${sentence} Nothing was deleted. Close ${basename(p)} discarding its changes, or fix it, and try again.`,
    );
  }
}

/** Lista de nomes para o texto do diálogo ("a.sql", "a.sql and b.py", "a.sql, b.py and c.yaml"). */
function NameList({ paths }: { paths: string[] }) {
  return (
    <>
      {paths.map((p, i) => (
        <span key={p}>
          {i === 0 ? "" : i === paths.length - 1 ? " and " : ", "}
          <code>{basename(p)}</code>
        </span>
      ))}
    </>
  );
}

function withNotebookExt(name: string): string {
  return name.toLowerCase().endsWith(NOTEBOOK_EXT) ? name : `${name}${NOTEBOOK_EXT}`;
}

/**
 * Há terminal aberto? Alguma aba de notebook ou o shell da raiz com sessão viva (não `exited`) — o dock
 * pode estar escondido, mas o shell segue podendo criar arquivos. Só lê os stores de terminal (assina cada um).
 */
function useTerminalOpen(): boolean {
  const tabs = useWorkspace((s) => s.tabs);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const notebooks = tabs.map((p) => getEntry(p)?.terminal).filter((t): t is TerminalStore => t !== undefined);
    const stores = [rootTerminal, ...notebooks];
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
  const [deleting, setDeleting] = useState<PendingDelete | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [sdpDeploy, setSdpDeploy] = useState<SdpDeploy | null>(null);
  /** Identifica o deploy corrente: respostas de um deploy dispensado ou substituído são ignoradas. */
  const sdpRun = useRef(0);
  const sdpStream = useRef<JobStream | null>(null);
  const sdpPoll = useRef<number | undefined>(undefined);
  const sectionRef = useRef<HTMLElement>(null);
  const headerRef = useRef<HTMLDivElement>(null);
  const widthManual = useLayout((s) => s.rightPanelWidthManual);

  // Ajusta o painel à largura do conteúdo (encolhe e alarga) enquanto não houver arraste manual.
  // Necessário = maior entre o cabeçalho (título + ícones no gap de design) e a linha do nome mais longo
  // (texto sem truncar, medido por Range), mais a folga fixa à direita de cada um. Recolhido não há linhas.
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
      consider(row, name.getBoundingClientRect().left + range.getBoundingClientRect().width + parseFloat(getComputedStyle(row).paddingRight));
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

  // Desmontar o cartão encerra o acompanhamento do deploy (o job segue no backend).
  useEffect(
    () => () => {
      sdpRun.current += 1;
      sdpStream.current?.close();
      window.clearTimeout(sdpPoll.current);
    },
    [],
  );

  // Diálogo de exclusão: o `showModal` (efeito do filho, roda antes) foca o primeiro botão (✕); leva o foco
  // ao Cancel, para Enter/Espaço por engano nunca excluírem.
  const deletingPath = deleting?.entry.path ?? null;
  useEffect(() => {
    const foot = dlg.foot;
    if (deletingPath === null || !foot) return;
    // Primeiro botão do rodapé do `ConfirmDialog` = Cancel.
    document.querySelector<HTMLButtonElement>(`[data-testid="${DELETE_DIALOG_TEST_ID}"] .${CSS.escape(foot)} button`)?.focus();
  }, [deletingPath]);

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

  // Avisos e erros só existem no corpo, desmontado quando recolhido: expande antes de exibi-los.
  // Sucesso não gera mensagem (o resultado aparece na árvore); só limpa o aviso anterior.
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
      setNotice(null);
      await tree.reload(dir);
      return;
    }
    const kind = newFileKind(name);
    if (kind === null) throw new Error(`Use one of: ${NEW_FILE_HINT}.`);
    if (kind === "notebook") await createEntry(path, "notebook");
    else await createTextFile(path);
    setDraft(null);
    setNotice(null);
    await tree.reload(dir);
    tree.select({ path, type: kind === "notebook" ? "notebook" : "file" });
    if (kind === "notebook") openNotebook(path);
    else openDocument(path);
  }

  async function newNotebook(dir: string) {
    setDraft(null);
    try {
      await createUntitledNotebook(dir);
      setNotice(null);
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

  /**
   * Troca a raiz. O shell da raiz tem a raiz antiga como diretório e conta como sessão ativa no backend
   * (com viewer, o PUT recusaria): fica suspenso durante a troca, para nenhum shell nascer na raiz antiga
   * quando o último notebook fecha, e é encerrado antes do PUT. No fim, com o dock da raiz visível, um
   * shell novo abre na raiz que valer (a nova, ou a atual se a troca falhar).
   */
  async function changeRoot(path: string) {
    // Valida antes de fechar abas: uma pasta recusada não custa o trabalho aberto.
    try {
      await validateNotebooksRoot(path);
    } catch (err) {
      showNotice(errorMessage(err));
      return;
    }
    const shell = rootTerminal.getState();
    shell.suspend();
    try {
      const open = useWorkspace.getState().tabs.length;
      if (open > 0) {
        if (!window.confirm(`Changing the notebooks folder closes ${open === 1 ? "the open tab" : `all ${open} open tabs`}. Continue?`)) return;
        if (!closeAllTabs()) return;
      }
      const hadShell = selectHasLiveSessions(rootTerminal.getState());
      await shell.shutdown();
      try {
        // Sessões recém-encerradas (abas, shell da raiz) podem ainda constar como ativas por um instante.
        const next = await putRoot(path, open > 0 || hadShell ? SESSIONS_RETRIES : 0);
        setManual(false);
        applyRoot(next);
        setDraft(null);
        const tree = useNotebookTree.getState();
        tree.reset();
        setNotice(null);
        await tree.reload("");
      } catch (err) {
        showNotice(errorMessage(err));
      }
    } finally {
      rootTerminal.getState().resume();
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

  /** PATCH do rename; sessão ocupada no momento (kernel iniciando, restart em curso) → repete no 409 "in use". */
  async function renameWhenFree(path: string, target: string) {
    for (let attempt = 0; ; attempt++) {
      try {
        return await renameEntry(path, target);
      } catch (err) {
        const inUse = err instanceof ApiError && err.status === 409 && err.detail === IN_USE_DETAIL;
        if (!inUse || attempt >= IN_USE_RETRIES) throw err;
        await new Promise((resolve) => setTimeout(resolve, IN_USE_RETRY_MS));
      }
    }
  }

  /**
   * Renomeia, inclusive com o item (ou algo dentro da pasta) aberto em aba. Os saves das abas afetadas
   * esperam o PATCH (o PUT em voo termina antes; um PUT no caminho antigo depois recriaria o arquivo),
   * e as abas passam ao caminho novo sem fechar: alteração não salva continua marcada e o próximo
   * Save grava no caminho novo. Erros sobem ao `NameInput`, que os mostra com o campo aberto.
   */
  async function handleRename(entry: ContentEntry, rawName: string) {
    const name = entry.type === "notebook" ? withNotebookExt(rawName) : rawName;
    const parent = dirname(entry.path);
    const target = joinPath(parent, name);
    // A aba do editor só abre texto: virar `.csv`, `.ipynb` etc. a deixaria num formato que ela não mostra.
    if (getDocumentEntry(entry.path) && !isTextFilePath(name)) {
      throw new Error(
        `“${entry.name}” is open in the editor, which only edits ${TEXT_FILE_EXTENSIONS.join(", ")} files. Keep one of these extensions or close the tab first.`,
      );
    }
    // Aba ainda aberta no destino (ex.: de um arquivo apagado por fora): o rename a sobreporia com a
    // aba movida, deixando dois editores para um caminho e o kernel/terminais da antiga sem encerrar.
    const blocking = target === entry.path ? [] : openTabsUnder(target);
    if (blocking.length > 0) {
      throw new Error(
        blocking.includes(target)
          ? `Close the tab for “${name}” first — it is still open.`
          : `Close the tabs inside “${name}” first — they are still open.`,
      );
    }
    const hold = await beginRename(entry.path);
    try {
      await renameWhenFree(entry.path, target);
      rebaseTabs(entry.path, target);
    } finally {
      endRename(hold);
    }
    useRecent.getState().rename(entry.path, target);
    reloadSamples();
    const tree = useNotebookTree.getState();
    tree.forget(entry.path);
    setDraft(null);
    setNotice(null);
    await tree.reload(parent);
    tree.select({ path: target, type: entry.type });
  }

  /** Cancelar a criação leva junto a dica de extensão que `startCreate` pôs no aviso. */
  function cancelDraft() {
    if (draft?.kind === "create") setNotice(null);
    setDraft(null);
  }

  function startRename(entry: ContentEntry) {
    setDraft({ kind: "rename", path: entry.path });
  }

  function startDelete(entry: ContentEntry) {
    setDeleteError(null);
    setDeleteBusy(false);
    setDeleting(describeDelete(entry));
  }

  function cancelDelete() {
    setDeleting(null);
    setDeleteError(null);
  }

  /**
   * DELETE; com notebook recém-fechado, a sessão do kernel pode ainda constar como viva → repete no 409
   * "in use". Esgotadas as tentativas, a mensagem diz o que esperar em vez do texto cru do backend.
   */
  async function deleteWhenFree(path: string, retries: number) {
    for (let attempt = 0; ; attempt++) {
      try {
        return await deleteEntry(path);
      } catch (err) {
        const inUse = err instanceof ApiError && err.status === 409 && err.detail === IN_USE_DETAIL;
        if (!inUse) throw err;
        if (attempt >= retries) {
          throw retries > 0 ? new Error("The kernel is still shutting down. Try deleting again in a moment.") : err;
        }
        await new Promise((resolve) => setTimeout(resolve, IN_USE_RETRY_MS));
      }
    }
  }

  /**
   * Confirmado no diálogo: fecha as abas sob o caminho sem perguntar de novo. Com notebook, fecha antes (o
   * kernel segura o caminho); sem notebook, exclui antes, com os saves segurados como no rename, e só então
   * fecha: DELETE que falha não perde a edição. Erro da API fica no diálogo, que segue aberto.
   */
  async function confirmDelete() {
    if (!deleting || deleteBusy) return;
    const { entry } = deleting;
    const tree = useNotebookTree.getState();
    setDeleteBusy(true);
    setDeleteError(null);
    // Relido agora: é o estado das abas no momento da exclusão.
    const tabs = openTabsUnder(entry.path);
    const hadNotebook = tabs.some((p) => getEntry(p) !== undefined);
    try {
      if (hadNotebook) {
        // O kernel segura o caminho, então as abas fecham antes do DELETE; salvar antes evita perder edição se o DELETE falhar.
        await saveDirtyTabs(tabs);
        await discardTabs(tabs);
        await deleteWhenFree(entry.path, IN_USE_RETRIES);
      } else {
        // Um PUT concorrente ao DELETE poderia recriar o arquivo; os saves só voltam com as abas já fechadas.
        const hold = await beginRename(entry.path);
        try {
          await deleteWhenFree(entry.path, 0);
          await discardTabs(tabs);
        } finally {
          endRename(hold);
        }
      }
    } catch (err) {
      // As abas podem já ter fechado: o diálogo passa a descrever o estado atual.
      setDeleting(describeDelete(entry));
      setDeleteError(errorMessage(err));
      setDeleteBusy(false);
      await tree.reload(dirname(entry.path));
      return;
    }
    useRecent.getState().removeUnder(entry.path);
    reloadSamples();
    tree.forget(entry.path);
    setDeleting(null);
    setDeleteBusy(false);
    setNotice(null);
    await tree.reload(dirname(entry.path));
  }

  function stopSdpTracking() {
    sdpStream.current?.close();
    sdpStream.current = null;
    window.clearTimeout(sdpPoll.current);
    sdpPoll.current = undefined;
  }

  /**
   * Fim do deploy corrente (respostas de um deploy antigo são ignoradas): no sucesso o deploy some e o item do
   * menu volta a valer; na falha fica o erro do backend.
   */
  function finishSdpDeploy(run: number, outcome: SdpDeployOutcome) {
    if (run !== sdpRun.current) return;
    if (outcome.ok) setSdpDeploy(null);
    else setSdpDeploy((d) => d && { ...d, stage: "failed", message: outcome.message });
  }

  /** Recurso quando o stream cai sem `done`: consulta o job até ele terminar. */
  function pollSdpJob(run: number, jobId: string, reason: string) {
    getJob(jobId)
      .then((job) => {
        if (run !== sdpRun.current) return;
        const outcome = sdpJobOutcome(job);
        if (outcome) finishSdpDeploy(run, outcome);
        else sdpPoll.current = window.setTimeout(() => pollSdpJob(run, jobId, reason), SDP_POLL_MS);
      })
      // Stream e GET falharam: o app perdeu o acompanhamento, não necessariamente o deploy, que pode seguir no servidor.
      .catch((err: unknown) =>
        finishSdpDeploy(run, {
          ok: false,
          message: `Lost track of the deploy (${reason}: ${errorMessage(err)}); it may still be running on the server.`,
        }),
      );
  }

  /** Falha do job: `job.error` traz o texto pronto; sem ele, fica a linha final do stream ("failed: <causa>"). */
  function finishSdpFailure(run: number, jobId: string) {
    getJob(jobId)
      .then((job) => {
        if (job.error) finishSdpDeploy(run, { ok: false, message: job.error });
      })
      .catch(() => undefined);
  }

  /** Clique em "SDP deploy": só pede a prévia (`dry_run`, sem efeito); aceita, abre o diálogo de confirmação. */
  async function startSdpDeploy(entry: ContentEntry) {
    if (isSdpDeployRunning(sdpDeploy)) return;
    stopSdpTracking();
    const run = ++sdpRun.current;
    onExpand();
    setSdpDeploy({ run, name: entry.name, path: entry.path, stage: "preview", preview: null, notice: null, message: null });
    await loadSdpPreview(run, entry.path);
  }

  /** Pede a prévia (`dry_run`) da etapa `preview` e, aceita, abre o diálogo de confirmação com ela. */
  async function loadSdpPreview(run: number, path: string) {
    let preview: SdpDeployPreview;
    try {
      preview = await previewSdpDeploy(path);
    } catch (err) {
      // Recusa da prévia (mesmas do deploy real): `ApiError.message` é o `detail.message` do backend, como veio.
      finishSdpDeploy(run, { ok: false, message: errorMessage(err) });
      return;
    }
    if (run !== sdpRun.current) return;
    setSdpDeploy((d) => d && { ...d, stage: "confirm", preview });
  }

  /** Cancelar o diálogo (Cancel, ✕ ou Esc): nada é enviado e o deploy some. */
  function cancelSdpDeploy() {
    if (sdpDeploy?.stage !== "confirm" || sdpDeploy.run !== sdpRun.current) return;
    sdpRun.current += 1;
    setSdpDeploy(null);
  }

  /**
   * Botão Deploy do diálogo: o único caminho até o POST real; um novo token barra um segundo clique. Leva o
   * `fingerprint` da prévia mostrada, para o backend recusar se o que seria publicado já não é o que o usuário viu.
   */
  async function confirmSdpDeploy() {
    if (sdpDeploy?.stage !== "confirm" || sdpDeploy.run !== sdpRun.current || !sdpDeploy.preview) return;
    const run = ++sdpRun.current;
    const { path } = sdpDeploy;
    const { fingerprint } = sdpDeploy.preview;
    setSdpDeploy((d) => d && { ...d, run, stage: "running", notice: null });
    let jobId: string;
    try {
      jobId = (await deploySdpProject(path, fingerprint)).job_id;
    } catch (err) {
      if (err instanceof ApiError && err.status === 409 && err.code === SDP_DEPLOY_PREVIEW_STALE) {
        // Nada foi enviado: a confirmação antiga não vale para o estado novo, então só uma nova confirmação publica.
        if (run !== sdpRun.current) return;
        setSdpDeploy((d) => d && { ...d, stage: "preview", preview: null, notice: err.message });
        await loadSdpPreview(run, path);
        return;
      }
      // `ApiError.message` já é o `detail.message` do backend, exibido como veio.
      finishSdpDeploy(run, { ok: false, message: errorMessage(err) });
      return;
    }
    if (run !== sdpRun.current) return;
    // Só o fim importa: o stream diz se falhou (o sucesso é silencioso).
    sdpStream.current = new JobStream(jobId, {
      onDone: (succeeded, line) => {
        sdpStream.current = null;
        finishSdpDeploy(run, succeeded ? { ok: true } : { ok: false, message: line });
        if (!succeeded) finishSdpFailure(run, jobId);
      },
      onAbort: (_info, reason) => {
        sdpStream.current = null;
        pollSdpJob(run, jobId, reason);
      },
    });
  }

  function dismissSdpDeploy() {
    sdpRun.current += 1;
    stopSdpTracking();
    setSdpDeploy(null);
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

          {sdpDeploy?.stage === "failed" ? <SdpDeployError deploy={sdpDeploy} onDismiss={dismissSdpDeploy} /> : null}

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
              onCancelDraft={cancelDraft}
              onStartRename={startRename}
              onDelete={startDelete}
              onSdpDeploy={(entry) => void startSdpDeploy(entry)}
              sdpDeployBusy={isSdpDeployRunning(sdpDeploy)}
            />
          </div>
        </>
      )}

      {deleting ? (
        <ConfirmDialog
          title={deleting.entry.type === "dir" ? "Delete folder" : "Delete file"}
          confirmLabel="Delete"
          busyLabel="Deleting…"
          danger
          busy={deleteBusy}
          error={deleteError}
          onConfirm={() => void confirmDelete()}
          onCancel={cancelDelete}
          testId={DELETE_DIALOG_TEST_ID}
        >
          <p>
            Delete <code>{deleting.entry.name}</code>
            {deleting.entry.type === "dir" ? " and everything in it" : ""}? This cannot be undone.
          </p>
          {deleting.tabs.length > 0 ? (
            <p>
              {deleting.tabs.length === 1 ? "The open tab " : `The ${deleting.tabs.length} open tabs `}
              <NameList paths={deleting.tabs} /> will be closed.
            </p>
          ) : null}
          {deleting.dirty.length > 0 ? (
            <p className={styles.dialogWarning}>
              Unsaved changes in <NameList paths={deleting.dirty} /> will be lost.
            </p>
          ) : null}
          {deleting.running.length > 0 ? (
            <p>
              The kernel and terminals of <NameList paths={deleting.running} /> will be shut down.
            </p>
          ) : null}
        </ConfirmDialog>
      ) : null}

      {sdpDeploy?.stage === "confirm" && sdpDeploy.preview ? (
        <ConfirmDialog
          title="SDP deploy"
          confirmLabel="Deploy"
          danger
          onConfirm={() => void confirmSdpDeploy()}
          onCancel={cancelSdpDeploy}
          testId="files-sdp-confirm-dialog"
        >
          {sdpDeploy.notice !== null ? (
            <p className={styles.dialogWarning} role="alert" data-testid="files-sdp-confirm-stale">
              {sdpDeploy.notice}
            </p>
          ) : null}
          <p>
            Deploy <code>{sdpDeploy.name || "/"}</code> to <code data-testid="files-sdp-confirm-target">{sdpDeploy.preview.target}</code>?
          </p>
          <p className={styles.dialogWarning} data-testid="files-sdp-confirm-replace">
            The content currently published at this target will be replaced.
          </p>
        </ConfirmDialog>
      ) : null}
    </section>
  );
}
