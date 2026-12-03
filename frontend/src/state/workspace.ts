/**
 * Workspace: abas abertas (notebooks e documentos de texto), laterais e diálogos.
 *
 * Cada aba é um `TabEntry`, união por `kind` com chave = path: `NotebookEntry` (notebook, sessão
 * de kernel e terminais) ou `DocumentEntry` (só o store do documento; abrir não cria kernel nem
 * terminal). O path muda quando o arquivo ou uma pasta acima é renomeado (`rebaseTabs`); o `id`
 * da aba não muda, e é ele que a interface usa como identidade (rename não remonta nada). Fora das abas há um único `rootTerminal`, o shell da raiz do FILES sem env, para o
 * terminal existir mesmo sem notebook aberto; `dockTerminal` escolhe qual store o dock mostra. As entradas vivem num mapa path → entry fora do estado reativo; `tabs` (ordem das
 * abas, por path) é reativo. A aba ATIVA é a da rota (`/notebooks/<path>` ou `/edit/<path>`);
 * abrir a rota cria a aba se preciso. Trocar de aba preserva tudo (células, saídas, sessão,
 * scroll, edição do documento). Fechar, trocar a raiz e sair da página com alteração não salva
 * pedem confirmação, para os dois tipos; excluir o arquivo (`discardTabs`) já confirma antes e
 * fecha sem perguntar de novo.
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
import { createDocumentStore, type DocumentStore } from "./document";
import { createKernelStore, type KernelStore } from "./kernel";
import { createNotebookStore, newCellId, type NotebookStore } from "./notebook";
import { useNotebookTree } from "./notebookTree";
import { useRecent } from "./recent";
import { activeTabPath, openDocument, openHome, openNotebook, type Route, useRouter } from "./router";
import { createTerminalStore, type TerminalStore } from "./terminal";

/**
 * Aba de notebook: store do notebook, sessão de kernel e terminais (restaurados do backend ao
 * abrir). Fechar encerra a sessão do kernel (`DELETE /api/sessions/{id}`) e os terminais desta
 * janela (`DELETE /api/terminals/{id}`; os `replaced`, em uso em outra janela, continuam).
 */
export interface NotebookEntry {
  kind: "notebook";
  /** Identidade estável da aba (chave de componentes); sobrevive ao rename. */
  id: string;
  /** Caminho atual; `rebaseTabs` o troca no rename. */
  path: string;
  notebook: NotebookStore;
  kernel: KernelStore;
  /** Terminais do notebook (dock inferior); o runtime segue o `kernelName` do `kernel`. */
  terminal: TerminalStore;
  /** Estado de view não reativo preservado entre trocas de aba. */
  view: { scrollTop: number };
}

/**
 * Aba de documento de texto: sem kernel e sem terminal próprios; nela o dock de terminal é o do
 * último notebook ativo (`lastNotebook`) ou, sem notebook aberto, o da raiz (`rootTerminal`).
 */
export interface DocumentEntry {
  kind: "document";
  /** Identidade estável da aba (chave de componentes); sobrevive ao rename. */
  id: string;
  /** Caminho atual; `rebaseTabs` o troca no rename. */
  path: string;
  document: DocumentStore;
  /** Estado de view não reativo preservado entre trocas de aba. */
  view: { scrollTop: number };
}

export type TabEntry = NotebookEntry | DocumentEntry;
export type TabKind = TabEntry["kind"];

export const UNSAVED_MESSAGE = "This notebook has unsaved changes. Close anyway?";
export const UNSAVED_DOCUMENT_MESSAGE = "This file has unsaved changes. Close anyway?";

const entries = new Map<string, TabEntry>();

/**
 * Shell da raiz do FILES (sem runtime e sem notebook), um só por janela. Segue vivo enquanto um
 * notebook está em evidência no dock e reaparece quando o dock volta a ser dele; a troca de raiz
 * o encerra e abre outro na raiz nova (`FileBrowser`).
 */
export const rootTerminal: TerminalStore = createTerminalStore({ scope: "root" }, null);

/**
 * Notebooks abertos, do ativado mais recentemente ao mais antigo; a cabeça é o
 * `lastNotebook` (terminal exibido nas abas de documento).
 */
const notebookMru: string[] = [];

/**
 * Terminal que o dock e o toggle `>_` mostram na rota: aba de notebook → o do notebook; aba de
 * documento, sem abas, Settings ou Appearance → o do último notebook ativo e, sem notebook aberto,
 * o da raiz. Lê o estado atual; quem renderiza deve assinar `tabs` e `lastNotebook`.
 */
export function dockTerminal(route: Route): TerminalStore {
  if (route.view === "notebook") {
    const own = getEntry(route.path);
    if (own) return own.terminal;
  }
  const last = useWorkspace.getState().lastNotebook;
  return (last ? getEntry(last)?.terminal : undefined) ?? rootTerminal;
}

/** Aba de notebook em `path` (abas de documento ficam de fora). */
export function getEntry(path: string): NotebookEntry | undefined {
  const entry = entries.get(path);
  return entry?.kind === "notebook" ? entry : undefined;
}

/** Aba de documento em `path` (abas de notebook ficam de fora). */
export function getDocumentEntry(path: string): DocumentEntry | undefined {
  const entry = entries.get(path);
  return entry?.kind === "document" ? entry : undefined;
}

/** Aba em `path`, de qualquer tipo. */
export function getTab(path: string): TabEntry | undefined {
  return entries.get(path);
}

/** A aba tem alteração não salva (notebook ou documento)? */
export function isTabDirty(entry: TabEntry): boolean {
  return entry.kind === "notebook" ? entry.notebook.getState().dirty : entry.document.getState().dirty;
}

/** Navega para a aba aberta em `path` pela rota do seu tipo (notebook por padrão). */
export function openTab(path: string, opts?: { replace?: boolean }): void {
  if (entries.get(path)?.kind === "document") openDocument(path, opts);
  else openNotebook(path, opts);
}

/** `p` é `path` ou está sob o diretório `path`? Regra única de "sob o caminho" das abas. */
function isSameOrUnder(p: string, path: string): boolean {
  return p === path || p.startsWith(`${path}/`);
}

/** Paths das abas abertas (notebook ou documento) que são `path` ou estão sob o diretório `path`, na ordem das abas. */
export function openTabsUnder(path: string): string[] {
  return useWorkspace.getState().tabs.filter((p) => isSameOrUnder(p, path));
}

/** Algum arquivo aberto em aba (notebook ou documento) é `path` ou está sob o diretório `path`? */
export function isOpenUnder(path: string): boolean {
  for (const p of entries.keys()) if (isSameOrUnder(p, path)) return true;
  return false;
}

/**
 * Marca, por aba do navegador, de que a Home já apareceu ou foi deixada: recarregar a página
 * não a mostra de novo (as abas não são restauradas, então o meio volta vazio com os painéis).
 * `sessionStorage` morre com a aba do navegador, então uma aba nova recomeça pela Home.
 */
const HOME_SEEN_KEY = "notisbook.homeSeen";

function readHomeSeen(): boolean {
  try {
    return window.sessionStorage.getItem(HOME_SEEN_KEY) === "1";
  } catch {
    // Armazenamento bloqueado: comporta-se como primeira abertura.
    return false;
  }
}

/** Grava a marca da Home vista nesta aba do navegador; não altera `homeDismissed` (a Home atual continua). */
export function markHomeSeen(): void {
  try {
    window.sessionStorage.setItem(HOME_SEEN_KEY, "1");
  } catch {
    // Sem armazenamento, o reload volta a mostrar a Home; nada a fazer.
  }
}

/**
 * Relê `GET /api/kernelspecs` e atualiza a lista de TODAS as abas abertas
 * (após instalar/remover um ambiente Spark ou ao abrir o seletor de ambiente).
 */
export async function refreshKernelspecs(): Promise<void> {
  const specs = await listKernelspecs();
  for (const entry of entries.values()) if (entry.kind === "notebook") entry.kernel.setState({ kernelspecs: specs });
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

/** Põe o notebook `path` na cabeça do MRU (ativado agora). */
function touchNotebookMru(path: string): void {
  const i = notebookMru.indexOf(path);
  if (i === 0) return;
  if (i > 0) notebookMru.splice(i, 1);
  notebookMru.unshift(path);
}

interface WorkspaceState {
  /** Paths das abas abertas (notebooks e documentos), na ordem das abas. */
  tabs: string[];
  /**
   * Último notebook ativo ainda aberto (ou null). Nas abas de documento, o dock e o
   * toggle de terminal usam o terminal dele; sem notebook aberto, o da raiz (`rootTerminal`).
   */
  lastNotebook: string | null;
  /** Lateral esquerda (Catalog, Notislake) aberta; começa aberta. */
  leftOpen: boolean;
  /** Lateral direita (Notebooks) aberta; começa aberta. */
  rightOpen: boolean;
  /**
   * A Home (tela inicial sem chrome) já foi deixada: vira `true` ao abrir a primeira aba ou
   * ao usar "Browse notebooks…" e nunca volta a `false`. Começa `true` quando a Home já foi
   * vista nesta aba do navegador (`markHomeSeen`), então recarregar a página não a repete.
   * Com `true`, a rota `/` mostra o AppShell com o meio vazio. Independe das laterais e do
   * modo foco: nenhum toggle traz a Home de volta.
   */
  homeDismissed: boolean;
  /** Modo foco: oculta as duas laterais sem alterar `leftOpen`/`rightOpen`. */
  focusMode: boolean;
  /** Raiz dos notebooks (null até carregar; só carrega depois de `bootstrapAuth()`). */
  root: NotebooksRoot | null;
  /** Exemplos da raiz atual (`GET /api/samples`); `null` enquanto carregam, `[]` em erro. */
  samples: Sample[] | null;
  shortcutsOpen: boolean;
  aboutOpen: boolean;

  /**
   * Garante a aba de notebook (cria stores, carrega, abre o kernel) e a marca como último
   * notebook ativo; chamado quando a rota ativa o notebook. Não navega. `null` se `path`
   * já está aberto como documento.
   */
  ensureTab: (path: string) => NotebookEntry | null;
  /**
   * Garante a aba de documento (cria o store e carrega o texto). Não abre kernel nem
   * terminal e não navega. `null` se `path` já está aberto como notebook.
   */
  ensureDocumentTab: (path: string) => DocumentEntry | null;
  /** Recarrega do disco (notebook: reabre a sessão; documento: descarta a edição). */
  reload: (path: string) => void;
  /** Fecha a aba (pede confirmação se houver alterações). Devolve `false` se cancelado. */
  closeTab: (path: string) => boolean;
  /** Abrir sai do modo foco; em modo foco, alternar sempre reexibe a lateral. */
  toggleLeft: () => void;
  setLeftOpen: (open: boolean) => void;
  toggleRight: () => void;
  setRightOpen: (open: boolean) => void;
  /** Fecha a lateral direita; usado ao abrir o painel de info do Catalog/Table. */
  hideRight: () => void;
  /** Abre as duas laterais e sai do modo foco (entrada num notebook vinda da Home). */
  showPanels: () => void;
  /** Deixa a Home e abre o AppShell com as laterais, sem notebook aberto; com `dir`, expande a árvore até ele. */
  startBrowsing: (dir?: string) => void;
  toggleFocusMode: () => void;
  /**
   * Busca a raiz uma vez; semeia a geração só se ainda desconhecida (não mascara troca feita noutra
   * janela) e então reencontra o shell da raiz vivo (recarregar a página não o perde).
   */
  loadRoot: () => Promise<void>;
  /** Adota a raiz devolvida pelo PUT. */
  applyRoot: (root: NotebooksRoot) => void;
  setShortcutsOpen: (open: boolean) => void;
  setAboutOpen: (open: boolean) => void;
}

export const useWorkspace = create<WorkspaceState>((set, get) => ({
  tabs: [],
  lastNotebook: null,
  leftOpen: true,
  rightOpen: true,
  homeDismissed: readHomeSeen(),
  focusMode: false,
  root: null,
  samples: null,
  shortcutsOpen: false,
  aboutOpen: false,

  ensureTab: (path) => {
    const existing = entries.get(path);
    if (existing) {
      if (existing.kind !== "notebook") return null;
      if (existing.notebook.getState().status === "ready") useRecent.getState().touch(path);
      touchNotebookMru(path);
      if (get().lastNotebook !== path) set({ lastNotebook: path });
      return existing;
    }
    const notebook = createNotebookStore(path);
    const kernel = createKernelStore(notebook);
    const terminal = createTerminalStore({ scope: "notebook", notebook: path }, kernel);
    const entry: NotebookEntry = { kind: "notebook", id: newCellId(), path, notebook, kernel, terminal, view: { scrollTop: 0 } };
    entries.set(path, entry);
    touchNotebookMru(path);
    // Reabrir (ou recarregar a página) reencontra os shells vivos deste notebook.
    void terminal.getState().restore();
    set((s) => ({ tabs: [...s.tabs, path], homeDismissed: true, lastNotebook: path }));
    void start(entry);
    return entry;
  },

  ensureDocumentTab: (path) => {
    const existing = entries.get(path);
    if (existing) return existing.kind === "document" ? existing : null;
    const entry: DocumentEntry = {
      kind: "document",
      id: newCellId(),
      path,
      document: createDocumentStore(path),
      view: { scrollTop: 0 },
    };
    entries.set(path, entry);
    set((s) => ({ tabs: [...s.tabs, path], homeDismissed: true }));
    // Erro de carregamento (inclusive 404) fica na própria aba, para o usuário ver o motivo.
    void entry.document.getState().load();
    return entry;
  },

  reload: (path) => {
    const entry = entries.get(path);
    if (!entry) return;
    if (entry.kind === "document") {
      entry.view.scrollTop = 0;
      void entry.document.getState().load();
      return;
    }
    entry.kernel.getState().close();
    entry.view.scrollTop = 0;
    void start(entry);
  },

  closeTab: (path) => {
    const entry = entries.get(path);
    if (!entry) return true;
    const message = entry.kind === "notebook" ? UNSAVED_MESSAGE : UNSAVED_DOCUMENT_MESSAGE;
    if (isTabDirty(entry) && !window.confirm(message)) return false;
    void dropTab(path);
    return true;
  },

  toggleLeft: () => set((s) => (s.focusMode || !s.leftOpen ? { leftOpen: true, focusMode: false } : { leftOpen: false })),
  setLeftOpen: (open) => set(open ? { leftOpen: true, focusMode: false } : { leftOpen: false }),
  toggleRight: () => set((s) => (s.focusMode || !s.rightOpen ? { rightOpen: true, focusMode: false } : { rightOpen: false })),
  setRightOpen: (open) => set(open ? { rightOpen: true, focusMode: false } : { rightOpen: false }),
  hideRight: () => set({ rightOpen: false }),
  showPanels: () => set({ leftOpen: true, rightOpen: true, focusMode: false }),
  startBrowsing: (dir) => {
    if (dir) useNotebookTree.getState().expandTo(dir);
    set({ homeDismissed: true, leftOpen: true, rightOpen: true, focusMode: false });
  },
  toggleFocusMode: () => set((s) => ({ focusMode: !s.focusMode })),
  loadRoot: async () => {
    if (get().root) return;
    const root = await getNotebooksRoot();
    if (getRootGeneration() === null) setRootGeneration(root.generation);
    useRecent.getState().setRoot(root.path);
    loadSamples(root.path);
    set({ root });
    void rootTerminal.getState().restore();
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
 * Fecha a aba sem perguntar nada (alteração não salva é descartada). Notebook: encerra a sessão
 * do kernel e os terminais desta janela; se era o último notebook aberto e o dock dele estava
 * visível, o dock passa ao shell da raiz, sem tirar o teclado de onde o usuário está. A aba ativa passa para a vizinha fora de `closing` (as
 * demais abas que estão sendo fechadas junto), ou para o meio vazio. Resolve quando os DELETEs
 * dos terminais terminam; o do kernel parte de `kernel.close()` e não é aguardável daqui.
 */
function dropTab(path: string, closing: ReadonlySet<string> = new Set()): Promise<void> {
  const entry = entries.get(path);
  if (!entry) return Promise.resolve();
  const { tabs } = useWorkspace.getState();
  const rest = tabs.filter((p) => p !== path);
  // Fechando a aba ativa: ativa a vizinha (ou o meio vazio, sem Home: ela é só da entrada).
  if (activeTabPath(useRouter.getState().route) === path) {
    const pool = rest.filter((p) => !closing.has(p));
    const next = pool[Math.min(tabs.indexOf(path), pool.length - 1)];
    if (next) openTab(next, { replace: true });
    else openHome({ replace: true });
  }
  entries.delete(path);
  if (entry.kind === "document") {
    useWorkspace.setState({ tabs: rest });
    return Promise.resolve();
  }
  const mru = notebookMru.indexOf(path);
  if (mru >= 0) notebookMru.splice(mru, 1);
  const dockWasOpen = entry.terminal.getState().visible;
  entry.kernel.getState().close();
  // Só as sessões desta janela: as `replaced` estão em uso em outra janela e continuam.
  const own = entry.terminal
    .getState()
    .sessions.filter((t) => t.status !== "replaced")
    .map((t) => t.id);
  entry.terminal.getState().dispose();
  useWorkspace.setState({ tabs: rest, lastNotebook: notebookMru[0] ?? null });
  // Quem estava usando o terminal continua com um; o shell do notebook que fechou não volta.
  if (notebookMru.length === 0 && dockWasOpen) rootTerminal.getState().reveal();
  // keepalive: o DELETE sobrevive mesmo se a página navegar logo em seguida; 404 (já encerrada) é ignorado.
  return Promise.all(own.map((id) => deleteTerminal(id, { keepalive: true }).catch(() => undefined))).then(() => undefined);
}

/**
 * Fecha as abas `paths` sem confirmação (quem chama já confirmou, ex.: exclusão do arquivo) e
 * aguarda o encerramento dos terminais. A sessão do kernel é encerrada em segundo plano: quem vai
 * mexer no arquivo em seguida deve tolerar um "em uso" passageiro.
 */
export async function discardTabs(paths: string[]): Promise<void> {
  const closing = new Set(paths);
  await Promise.all(paths.map((p) => dropTab(p, closing)));
}

/** Caminho de `path` depois de renomear `from` para `to`, ou `null` se `path` não está sob `from`. */
function movedPath(path: string, from: string, to: string): string | null {
  if (path === from) return to;
  return path.startsWith(`${from}/`) ? `${to}${path.slice(from.length)}` : null;
}

/** Saves das abas seguradas por `beginRename`, liberados por `endRename`. */
export interface RenameHold {
  resume: (() => void)[];
}

/**
 * Antes do PATCH de rename de `path`: segura os saves das abas sob ele e espera os PUTs em voo
 * terminarem. Um PUT no caminho antigo que chegasse depois do rename recriaria o arquivo lá.
 */
export async function beginRename(path: string): Promise<RenameHold> {
  const stores = openTabsUnder(path)
    .map((p) => entries.get(p))
    .filter((e): e is TabEntry => e !== undefined)
    .map((e) => (e.kind === "notebook" ? e.notebook.getState() : e.document.getState()));
  const hold: RenameHold = { resume: stores.map((s) => s.resumeSaves) };
  await Promise.all(stores.map((s) => s.pauseSaves()));
  return hold;
}

/** Libera os saves segurados; os que esperavam gravam no caminho que valer agora (novo, se o rename passou). */
export function endRename(hold: RenameHold): void {
  for (const resume of hold.resume) resume();
}

/**
 * Leva as abas sob `from` para `to` depois de um rename bem-sucedido, sem fechar nem remontar nada:
 * re-chaveia as entradas, atualiza `tabs`, o MRU e `lastNotebook`, e passa o caminho novo aos
 * stores (notebook, kernel, terminal, documento). O backend já re-chaveou kernel e terminais, então
 * nenhuma sessão é reaberta e a alteração não salva continua no buffer. Por último, se a aba ativa
 * mudou de caminho, a rota é substituída pela do caminho novo.
 */
export function rebaseTabs(from: string, to: string): void {
  const { tabs, lastNotebook } = useWorkspace.getState();
  const renamed = new Map<string, string>();
  for (const p of tabs) {
    const next = movedPath(p, from, to);
    if (next !== null) renamed.set(p, next);
  }
  // Já existe aba no destino (ex.: aba antiga de um arquivo apagado por fora): sobrescrever a entrada
  // deixaria os stores dela sem dono (kernel e terminais sem encerrar) e o caminho duplicado em `tabs`.
  // Quem renomeia recusa antes; aqui a aba em conflito só não é movida.
  for (const [old, next] of renamed) {
    if (entries.has(next) || tabs.includes(next)) {
      console.warn(`rebaseTabs: a tab is already open at "${next}"; keeping "${old}" where it is.`);
      renamed.delete(old);
    }
  }
  if (renamed.size === 0) return;
  for (const [old, next] of renamed) {
    const entry = entries.get(old);
    if (!entry) continue;
    entries.delete(old);
    entry.path = next;
    entries.set(next, entry);
    if (entry.kind === "notebook") {
      entry.notebook.getState().setPath(next);
      entry.kernel.getState().setPath(next);
      entry.terminal.getState().setPath(next);
    } else {
      entry.document.getState().setPath(next);
    }
  }
  notebookMru.forEach((p, i) => {
    const next = renamed.get(p);
    if (next !== undefined) notebookMru[i] = next;
  });
  useWorkspace.setState({
    tabs: tabs.map((p) => renamed.get(p) ?? p),
    lastNotebook: lastNotebook === null ? null : (renamed.get(lastNotebook) ?? lastNotebook),
  });
  // Depois do mapa e de `tabs`: a rota nova já encontra a aba (sem criar outra nem fechar a atual).
  const active = activeTabPath(useRouter.getState().route);
  const next = active === null ? undefined : renamed.get(active);
  if (next !== undefined) openTab(next, { replace: true });
}

/**
 * Fecha todas as abas (notebooks com seus kernels e documentos), as com alterações primeiro;
 * cada uma pede confirmação via `closeTab`. Devolve `false` se o usuário cancelar (abas
 * restantes ficam abertas). Usado ao trocar a raiz.
 */
export function closeAllTabs(): boolean {
  const { tabs, closeTab } = useWorkspace.getState();
  const dirty = (p: string) => {
    const entry = entries.get(p);
    return entry !== undefined && isTabDirty(entry);
  };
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

// Deixar a Home (abrir aba, Browse) também vale como "vista" para os próximos reloads desta aba do navegador.
useWorkspace.subscribe((s, prev) => {
  if (s.homeDismissed && !prev.homeDismissed) markHomeSeen();
});

// Página: aviso de alterações não salvas (notebooks e documentos) e encerramento das sessões.
window.addEventListener("beforeunload", (e) => {
  for (const entry of entries.values()) {
    if (isTabDirty(entry)) {
      e.preventDefault();
      e.returnValue = "";
      return;
    }
  }
});

// Recarregar a página fecha só os kernels: os terminais continuam e são restaurados ao reabrir.
window.addEventListener("pagehide", (e) => {
  if (e.persisted) return;
  for (const entry of entries.values()) if (entry.kind === "notebook") entry.kernel.getState().close();
});
