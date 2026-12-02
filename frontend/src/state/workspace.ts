/**
 * Workspace: notebooks abertos em abas, laterais e diálogos.
 *
 * Modelo multi-notebook: cada aba é um `NotebookEntry` com seu próprio store
 * de notebook (`createNotebookStore`) e sua própria sessão de kernel
 * (`createKernelStore`). As entradas vivem num mapa path → entry fora do
 * estado reativo; `tabs` (ordem das abas) é reativo. A aba ATIVA é a da rota
 * (`/notebooks/<path>`); abrir uma rota de notebook cria a aba se preciso.
 * Trocar de aba preserva tudo (células, saídas, rodapés, sessão, scroll);
 * fechar a aba encerra a sessão do kernel (`DELETE /api/sessions/{id}`) e os
 * terminais desta janela (`DELETE /api/terminals/{id}`; os `replaced`, em uso em
 * outra janela, continuam). Cada aba tem também
 * seu store de terminais (`createTerminalStore`), restaurado do backend ao abrir;
 * recarregar a página não encerra terminais (o `pagehide` só fecha kernels).
 */
import { create } from "zustand";
import { createEntry, listDir } from "../api/contents";
import { getRootGeneration, setRootGeneration } from "../api/http";
import { listKernelspecs } from "../api/kernels";
import { deleteTerminal } from "../api/terminals";
import { getNotebooksRoot, type NotebooksRoot } from "../api/notebooksRoot";
import { listSamples } from "../api/samples";
import type { Sample } from "../api/types";
import { joinPath, NOTEBOOK_EXT, uniqueName } from "../lib/paths";
import { createKernelStore, type KernelStore } from "./kernel";
import { createNotebookStore, type NotebookStore } from "./notebook";
import { useNotebookTree } from "./notebookTree";
import { useRecent } from "./recent";
import { openHome, openNotebook, useRouter } from "./router";
import { createTerminalStore, type TerminalStore } from "./terminal";

export interface NotebookEntry {
  path: string;
  notebook: NotebookStore;
  kernel: KernelStore;
  /** Terminais do notebook (dock inferior); o runtime segue o `kernelName` do `kernel`. */
  terminal: TerminalStore;
  /** Estado de view não reativo preservado entre trocas de aba. */
  view: { scrollTop: number };
}

export const UNSAVED_MESSAGE = "This notebook has unsaved changes. Close anyway?";

const entries = new Map<string, NotebookEntry>();

export function getEntry(path: string): NotebookEntry | undefined {
  return entries.get(path);
}

/** Algum dos `paths` (ou um notebook sob um diretório em `paths`) está aberto? */
export function isOpenUnder(path: string): boolean {
  for (const p of entries.keys()) if (p === path || p.startsWith(`${path}/`)) return true;
  return false;
}

/**
 * Relê `GET /api/kernelspecs` e atualiza a lista de TODAS as abas abertas
 * (após instalar/remover um ambiente Spark ou ao abrir o seletor de ambiente).
 */
export async function refreshKernelspecs(): Promise<void> {
  const specs = await listKernelspecs();
  for (const entry of entries.values()) entry.kernel.setState({ kernelspecs: specs });
}

/**
 * Única busca de exemplos por raiz (`GET /api/samples`): alimenta os cards da Home
 * (`samples`) e o filtro dos recentes (`samplePaths`) no mesmo instante, então
 * "Your notebooks" nunca aparece com um exemplo antes de o filtro chegar. Erro vira
 * lista vazia, para nunca derrubar o carregamento da raiz. Chamar depois do `setRoot`
 * (que zera os exemplos dos recentes); resposta de raiz que já mudou é descartada,
 * assim como resposta superada por uma busca mais nova (chegada fora de ordem).
 */
let samplesSeq = 0;

function loadSamples(rootPath: string, reset = true): void {
  const seq = ++samplesSeq;
  if (reset) useWorkspace.setState({ samples: null });
  void listSamples()
    .catch((): Sample[] => [])
    .then((list) => {
      if (seq !== samplesSeq) return;
      if (useRecent.getState().root !== rootPath) return;
      useRecent.getState().setSamplePaths(list.map((s) => s.path));
      useWorkspace.setState({ samples: list });
    });
}

/**
 * Rebusca os exemplos da raiz atual depois de apagar/renomear no FileBrowser, para a
 * Home não manter card de exemplo que já não existe. Mantém a lista atual até a
 * resposta chegar (sem piscar o estado de carregamento). No-op sem raiz.
 */
export function reloadSamples(): void {
  const rootPath = useRecent.getState().root;
  if (rootPath !== null) loadSamples(rootPath, false);
}

/** Carrega o notebook e, se carregou, abre a sessão do kernel. */
async function start(entry: NotebookEntry): Promise<void> {
  await entry.notebook.getState().load();
  if (entries.get(entry.path) !== entry) return;
  const { status, loadErrorStatus } = entry.notebook.getState();
  if (status === "error" && loadErrorStatus === 404) {
    // Notebook inexistente (ex.: recente apagado fora do app): sai dos recentes e a aba some.
    useRecent.getState().remove(entry.path);
    useWorkspace.getState().closeTab(entry.path);
    return;
  }
  if (status !== "ready") return;
  // Só notebooks que carregaram entram nos recentes (caminho inexistente não polui a lista).
  useRecent.getState().touch(entry.path);
  void entry.kernel.getState().open();
}

interface WorkspaceState {
  /** Paths dos notebooks abertos, na ordem das abas. */
  tabs: string[];
  /** Lateral esquerda (Catalog, Notislake) aberta; começa aberta. */
  leftOpen: boolean;
  /** Lateral direita (Notebooks) aberta; começa aberta. */
  rightOpen: boolean;
  /** "Browse notebooks…" da Home: mostra o AppShell sem notebook aberto. Só em memória. */
  browsing: boolean;
  /** Modo foco: oculta as duas laterais sem alterar `leftOpen`/`rightOpen`. */
  focusMode: boolean;
  /** Raiz dos notebooks (null até carregar; só carrega depois de `bootstrapAuth()`). */
  root: NotebooksRoot | null;
  /** Exemplos da raiz atual (`GET /api/samples`); `null` enquanto carregam, `[]` em erro. */
  samples: Sample[] | null;
  shortcutsOpen: boolean;
  aboutOpen: boolean;

  /** Garante a aba (cria stores, carrega, abre o kernel). Não navega. */
  ensureTab: (path: string) => NotebookEntry;
  /** Recarrega do disco e reabre a sessão. */
  reload: (path: string) => void;
  /** Fecha a aba (pede confirmação se houver alterações). Devolve `false` se cancelado. */
  closeTab: (path: string) => boolean;
  /** Abrir sai do modo foco; em modo foco, alternar sempre reexibe a lateral. */
  toggleLeft: () => void;
  setLeftOpen: (open: boolean) => void;
  toggleRight: () => void;
  setRightOpen: (open: boolean) => void;
  /** Fecha a lateral direita SEM encerrar a navegação (`browsing`); usado ao abrir o painel de info do Catalog/Table. */
  hideRight: () => void;
  /** Abre as duas laterais e sai do modo foco (entrada num notebook vinda da Home). */
  showPanels: () => void;
  /** Abre o AppShell com o painel Notebooks, sem notebook aberto; com `dir`, expande a árvore até ele. */
  startBrowsing: (dir?: string) => void;
  toggleFocusMode: () => void;
  /** Busca a raiz uma vez; semeia a geração só se ainda desconhecida (não mascara troca feita noutra janela). */
  loadRoot: () => Promise<void>;
  /** Adota a raiz devolvida pelo PUT. */
  applyRoot: (root: NotebooksRoot) => void;
  setShortcutsOpen: (open: boolean) => void;
  setAboutOpen: (open: boolean) => void;
}

export const useWorkspace = create<WorkspaceState>((set, get) => ({
  tabs: [],
  leftOpen: true,
  rightOpen: true,
  browsing: false,
  focusMode: false,
  root: null,
  samples: null,
  shortcutsOpen: false,
  aboutOpen: false,

  ensureTab: (path) => {
    const existing = entries.get(path);
    if (existing) {
      if (existing.notebook.getState().status === "ready") useRecent.getState().touch(path);
      return existing;
    }
    const notebook = createNotebookStore(path);
    const kernel = createKernelStore(notebook);
    const terminal = createTerminalStore(path, kernel);
    const entry: NotebookEntry = { path, notebook, kernel, terminal, view: { scrollTop: 0 } };
    entries.set(path, entry);
    // Reabrir (ou recarregar a página) reencontra os shells vivos deste notebook.
    void terminal.getState().restore();
    set((s) => ({ tabs: [...s.tabs, path], browsing: false }));
    void start(entry);
    return entry;
  },

  reload: (path) => {
    const entry = entries.get(path);
    if (!entry) return;
    entry.kernel.getState().close();
    entry.view.scrollTop = 0;
    void start(entry);
  },

  closeTab: (path) => {
    const entry = entries.get(path);
    if (!entry) return true;
    if (entry.notebook.getState().dirty && !window.confirm(UNSAVED_MESSAGE)) return false;
    const { tabs } = get();
    const i = tabs.indexOf(path);
    const rest = tabs.filter((p) => p !== path);
    // Fechando a aba ativa: ativa a vizinha (ou volta ao início).
    const { route } = useRouter.getState();
    if (route.view === "notebook" && route.path === path) {
      const next = rest[Math.min(i, rest.length - 1)];
      if (next) openNotebook(next, { replace: true });
      else openHome({ replace: true });
    }
    entries.delete(path);
    entry.kernel.getState().close();
    // Só as sessões desta janela: as `replaced` estão em uso em outra janela e continuam.
    const own = entry.terminal
      .getState()
      .sessions.filter((t) => t.status !== "replaced")
      .map((t) => t.id);
    entry.terminal.getState().dispose();
    // keepalive: o DELETE sobrevive mesmo se a página navegar logo em seguida; 404 (já encerrada) é ignorado.
    for (const id of own) void deleteTerminal(id, { keepalive: true }).catch(() => undefined);
    set({ tabs: rest });
    return true;
  },

  toggleLeft: () => set((s) => (s.focusMode || !s.leftOpen ? { leftOpen: true, focusMode: false } : { leftOpen: false })),
  setLeftOpen: (open) => set(open ? { leftOpen: true, focusMode: false } : { leftOpen: false }),
  // Fechar o painel direito por `toggleRight`/`setRightOpen(false)` encerra a navegação (`browsing`).
  // `hideRight` é a exceção intencional e preserva `browsing`: o painel de info do Catalog ocupa a direita sem encerrar o Browse.
  toggleRight: () =>
    set((s) =>
      s.focusMode || !s.rightOpen
        ? { rightOpen: true, focusMode: false }
        : { rightOpen: false, browsing: false },
    ),
  setRightOpen: (open) =>
    set(open ? { rightOpen: true, focusMode: false } : { rightOpen: false, browsing: false }),
  hideRight: () => set({ rightOpen: false }),
  showPanels: () => set({ leftOpen: true, rightOpen: true, focusMode: false }),
  startBrowsing: (dir) => {
    if (dir) useNotebookTree.getState().expandTo(dir);
    set({ browsing: true, leftOpen: true, rightOpen: true, focusMode: false });
  },
  // Ligar o foco encerra o Browse: sem abas, o centro ficaria vazio com as laterais ocultas.
  toggleFocusMode: () => set((s) => (s.focusMode ? { focusMode: false } : { focusMode: true, browsing: false })),
  loadRoot: async () => {
    if (get().root) return;
    const root = await getNotebooksRoot();
    if (getRootGeneration() === null) setRootGeneration(root.generation);
    useRecent.getState().setRoot(root.path);
    loadSamples(root.path);
    set({ root });
  },
  applyRoot: (root) => {
    useRecent.getState().setRoot(root.path);
    loadSamples(root.path);
    set({ root });
  },
  setShortcutsOpen: (open) => set({ shortcutsOpen: open }),
  setAboutOpen: (open) => set({ aboutOpen: open }),
}));

/**
 * Fecha todas as abas (kernels incluídos), as com alterações primeiro; cada uma pede
 * confirmação via `closeTab`. Devolve `false` se o usuário cancelar (abas restantes ficam abertas).
 */
export function closeAllTabs(): boolean {
  const { tabs, closeTab } = useWorkspace.getState();
  const dirty = (p: string) => entries.get(p)?.notebook.getState().dirty === true;
  const ordered = [...tabs].sort((a, b) => Number(dirty(b)) - Number(dirty(a)));
  for (const path of ordered) if (!closeTab(path)) return false;
  return true;
}

/** Cria "Sem título N.ipynb" em `dir` e abre em nova aba. */
export async function createUntitledNotebook(dir: string): Promise<string> {
  const existing = await listDir(dir);
  const name = uniqueName(
    existing.map((e) => e.name),
    "Untitled",
    NOTEBOOK_EXT,
  );
  const path = joinPath(dir, name);
  await createEntry(path, "notebook");
  // A raiz e listagens em voo não são revalidadas pelo expandTo e podem
  // não conter o novo notebook; as demais pastas o expandTo já revalida.
  const tree = useNotebookTree.getState();
  if (dir === "" || tree.dirs[dir]?.status === "loading") void tree.reload(dir);
  tree.expandTo(dir);
  useWorkspace.getState().showPanels();
  openNotebook(path);
  return path;
}

// Página: aviso de alterações não salvas e encerramento das sessões.
window.addEventListener("beforeunload", (e) => {
  for (const entry of entries.values()) {
    if (entry.notebook.getState().dirty) {
      e.preventDefault();
      e.returnValue = "";
      return;
    }
  }
});

window.addEventListener("pagehide", (e) => {
  if (e.persisted) return;
  for (const entry of entries.values()) entry.kernel.getState().close();
});
