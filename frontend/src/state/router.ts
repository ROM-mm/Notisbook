/**
 * Roteamento mínimo por History API (sem biblioteca). A URL define a tela do app e se a janela
 * Settings está aberta por cima dela:
 *   /                      → nenhuma aba ativa (Home só na primeira abertura; ver `App.tsx`)
 *   /tree/<dir>            → idem; a árvore de Notebooks é expandida até <dir> (abertura direta e Browse)
 *   /notebooks/<path>      → aba do notebook <path> ativa (abre a aba se preciso)
 *   /edit/<path>           → aba do documento de texto <path> ativa (abre a aba se preciso; sem kernel)
 *   /settings/appearance   → janela Settings na aba Appearance (fontes)
 *   /settings              → janela Settings na aba Runtimes; `/spark` é alias legado
 *   /settings?runtime=<k>  → idem, rolando/destacando a seção do runtime <k> (local|docker|duckdb)
 * `route` é sempre a tela do app (abas, painéis, dock), também sob a janela; `settings` é a aba da janela (null:
 * fechada). A entrada da janela guarda a URL da tela (`history.state`): recarregar reabre a janela sobre ela, e
 * trocar de aba ou de tela com a janela aberta só reescreve essa entrada, então Voltar fecha a janela passando
 * pela guarda (`setSettingsCloseGuard`). Sem entrada do app antes dela, a janela a ganha na 1ª interação
 * (`onUserActivation`). Em produção o FastAPI devolve index.html para essas rotas (fallback SPA).
 */
import { create } from "zustand";

/** Runtime alvo da tela Runtimes (vocabulário do backend). */
export type RuntimeKind = "local" | "docker" | "duckdb";

const RUNTIME_KINDS: readonly RuntimeKind[] = ["local", "docker", "duckdb"];

export function isRuntimeKind(value: unknown): value is RuntimeKind {
  return typeof value === "string" && (RUNTIME_KINDS as readonly string[]).includes(value);
}

export type Route =
  | { view: "files"; dir: string }
  | { view: "notebook"; path: string }
  | { view: "document"; path: string }
  | { view: "settings"; runtime?: RuntimeKind }
  | { view: "appearance" };

/** Rota da janela Settings: `settings` é a aba Runtimes, `appearance` a aba Appearance. */
export type SettingsRoute = Extract<Route, { view: "settings" | "appearance" }>;

/** Rota de uma tela do app (a que fica sob a janela Settings). */
export type ScreenRoute = Exclude<Route, SettingsRoute>;

export function isSettingsRoute(route: Route): route is SettingsRoute {
  return route.view === "settings" || route.view === "appearance";
}

const HOME_SCREEN: ScreenRoute = { view: "files", dir: "" };

function decodeRest(pathname: string, prefix: string): string {
  return pathname
    .slice(prefix.length)
    .split("/")
    .filter(Boolean)
    .map((s) => {
      try {
        return decodeURIComponent(s);
      } catch {
        return s;
      }
    })
    .join("/");
}

function encodeRest(path: string): string {
  return path.split("/").filter(Boolean).map(encodeURIComponent).join("/");
}

function isUnder(pathname: string, base: string): boolean {
  return pathname === base || pathname.startsWith(`${base}/`);
}

/** Lê `?runtime=` da query; valor ausente ou desconhecido vira `undefined`. */
function parseRuntime(search: string): RuntimeKind | undefined {
  const value = new URLSearchParams(search).get("runtime");
  return isRuntimeKind(value) ? value : undefined;
}

export function parseRoute(pathname: string, search = ""): Route {
  if (pathname.startsWith("/notebooks/")) return { view: "notebook", path: decodeRest(pathname, "/notebooks/") };
  if (pathname.startsWith("/edit/")) return { view: "document", path: decodeRest(pathname, "/edit/") };
  if (isUnder(pathname, "/settings/appearance")) return { view: "appearance" };
  if (isUnder(pathname, "/settings") || isUnder(pathname, "/spark")) {
    const runtime = parseRuntime(search);
    return runtime ? { view: "settings", runtime } : { view: "settings" };
  }
  if (pathname.startsWith("/tree/")) return { view: "files", dir: decodeRest(pathname, "/tree/") };
  return { view: "files", dir: "" };
}

export function routeToUrl(route: Route): string {
  switch (route.view) {
    case "notebook":
      return `/notebooks/${encodeRest(route.path)}`;
    case "document":
      return `/edit/${encodeRest(route.path)}`;
    case "settings":
      return route.runtime ? `/settings?runtime=${encodeURIComponent(route.runtime)}` : "/settings";
    case "appearance":
      return "/settings/appearance";
    case "files":
      return route.dir ? `/tree/${encodeRest(route.dir)}` : "/";
  }
}

/** `history.state` da entrada da janela Settings. */
interface SettingsEntryState {
  /** A entrada anterior é deste documento (a janela foi aberta por cima dela): `history.back()` é seguro. */
  notisbookFromApp?: true;
  /** URL da tela sob a janela. */
  notisbookScreen?: string;
}

/** Tela guardada na entrada atual do histórico (ou null: carga direta da URL, estado de outra origem). */
function screenFromHistory(): ScreenRoute | null {
  const state: unknown = window.history.state;
  if (typeof state !== "object" || state === null || !("notisbookScreen" in state)) return null;
  const url = state.notisbookScreen;
  if (typeof url !== "string") return null;
  let parsed: URL;
  try {
    parsed = new URL(url, window.location.origin);
  } catch {
    return null;
  }
  const route = parseRoute(parsed.pathname, parsed.search);
  return isSettingsRoute(route) ? null : route;
}

interface Routes {
  /** Tela do app: a da URL ou, com a janela Settings aberta, a que segue montada por baixo dela. */
  route: ScreenRoute;
  /** Aba da janela Settings que a URL mostra (null: janela fechada). */
  settings: SettingsRoute | null;
}

/** Rotas da URL atual; sem tela guardada no histórico, a janela fica sobre `fallback`. */
function routesFromLocation(fallback: ScreenRoute): Routes {
  const route = parseRoute(window.location.pathname, window.location.search);
  return isSettingsRoute(route) ? { route: screenFromHistory() ?? fallback, settings: route } : { route, settings: null };
}

interface RouterState extends Routes {
  /**
   * Vai para `route` (`replace`: sem entrada nova no histórico). Rota de tela com a janela Settings aberta troca a
   * tela por baixo dela, sem fechá-la (o pendente fica; só a guarda de fechamento decide) nem empilhar entrada: a
   * entrada da janela passa a guardar a tela nova e perde a marca `notisbookFromApp`, então fechar a substitui pela
   * tela nova em vez de voltar à antiga. Durante o `history.back()` de `closeSettings`, espera o `popstate` dele.
   */
  navigate: (route: Route, opts?: { replace?: boolean }) => void;
}

/** `history.back()` pedido por `closeSettings` ainda sem `popstate`: um 2º pedido voltaria duas entradas. */
let leavingSettings = false;

/** Navegação de tela pedida durante o `history.back()` de `closeSettings`; feita no `popstate` dele. */
let deferredScreen: { route: ScreenRoute; replace: boolean } | null = null;

/** Decide se Voltar/Avançar pode fechar a janela Settings (registrada por `state/settings.ts`). */
let settingsCloseGuard: (() => boolean) | null = null;

/** Mostra a tela `next` com a janela fechada: empilha a entrada dela ou, com `replace`, substitui a atual. */
function showScreen(next: ScreenRoute, replace: boolean): void {
  const url = routeToUrl(next);
  if (replace) window.history.replaceState(null, "", url);
  else if (url !== window.location.pathname + window.location.search) window.history.pushState(null, "", url);
  useRouter.setState({ route: next, settings: null });
}

export const useRouter = create<RouterState>((set, get) => ({
  ...routesFromLocation(HOME_SCREEN),
  navigate: (next, opts) => {
    const url = routeToUrl(next);
    const { route, settings } = get();
    const replace = opts?.replace === true;
    if (!isSettingsRoute(next)) {
      if (!settings) showScreen(next, replace);
      else if (leavingSettings) deferredScreen = { route: next, replace };
      else {
        if (url !== routeToUrl(route)) {
          const state: SettingsEntryState = { notisbookScreen: url };
          window.history.replaceState(state, "");
        }
        set({ route: next });
      }
      return;
    }
    leavingSettings = false;
    if (settings) {
      // Janela já aberta (troca de aba): mesma entrada e mesmo estado, então Voltar fecha a janela.
      window.history.replaceState(window.history.state, "", url);
    } else if (replace) {
      const state: SettingsEntryState = { notisbookScreen: routeToUrl(route) };
      window.history.replaceState(state, "", url);
    } else {
      const state: SettingsEntryState = { notisbookScreen: routeToUrl(route), notisbookFromApp: true };
      window.history.pushState(state, "", url);
    }
    set({ settings: next });
  },
}));

/** URL de uma rota da janela, ou null (fechada); compara abas sem depender da identidade do objeto. */
const settingsUrl = (settings: SettingsRoute | null): string | null => (settings ? routeToUrl(settings) : null);

window.addEventListener("popstate", () => {
  leavingSettings = false;
  const { route, settings } = useRouter.getState();
  const next = routesFromLocation(route);
  if (settings && !next.settings && settingsCloseGuard && !settingsCloseGuard()) {
    // Voltar saiu da entrada da janela, que segue aberta enquanto a guarda pergunta: o histórico avança de volta até
    // ela, um passo por `popstate`. Avançar, e não `pushState`: uma entrada criada aqui sem ativação do usuário faria
    // o Chrome pular a do app no próximo Voltar. A janela é sempre a última entrada do documento (`navigate`).
    window.history.go(1);
    return;
  }
  const sameScreen = routeToUrl(next.route) === routeToUrl(route);
  // Mesma tela (a janela abriu, fechou ou voltou da guarda por cima dela): o objeto fica, e quem depende da tela
  // não é reavisado; mesma aba também, nada muda.
  if (!sameScreen) useRouter.setState(next);
  else if (settingsUrl(next.settings) !== settingsUrl(settings)) useRouter.setState({ settings: next.settings });
  const deferred = deferredScreen;
  deferredScreen = null;
  if (deferred) useRouter.getState().navigate(deferred.route, { replace: deferred.replace });
});

/**
 * Registra a guarda de Voltar/Avançar: chamada quando a navegação do histórico fecharia a janela Settings;
 * devolve false para mantê-la aberta (quem guarda pergunta ao usuário e depois chama `closeSettings`).
 */
export function setSettingsCloseGuard(guard: (() => boolean) | null): void {
  settingsCloseGuard = guard;
}

/** True com a janela Settings aberta; para listeners fora do React (atalhos do app por baixo dela). */
export function isSettingsOpen(): boolean {
  return useRouter.getState().settings !== null;
}

/** Atalhos de navegação usados pelos componentes. */
export const openHome = (opts?: { replace?: boolean }) => useRouter.getState().navigate({ view: "files", dir: "" }, opts);
export const openNotebook = (path: string, opts?: { replace?: boolean }) =>
  useRouter.getState().navigate({ view: "notebook", path }, opts);
/** Abre o documento de texto `path` numa aba (cria a aba se preciso; não abre kernel nem terminal). */
export const openDocument = (path: string, opts?: { replace?: boolean }) =>
  useRouter.getState().navigate({ view: "document", path }, opts);
/** Abre a janela Settings na aba Runtimes; com `runtime`, a aba rola até a seção desse runtime e a destaca. */
export const openSettings = (runtime?: RuntimeKind) =>
  // Valida em runtime: quem chama pode repassar um valor do backend que não é RuntimeKind.
  useRouter.getState().navigate(isRuntimeKind(runtime) ? { view: "settings", runtime } : { view: "settings" });
/** Abre a janela Settings na aba Appearance. */
export const openAppearance = () => useRouter.getState().navigate({ view: "appearance" });

/** True se a entrada anterior do histórico é do app neste documento (a atual foi aberta por cima dela). */
function previousEntryIsApp(): boolean {
  const state: unknown = window.history.state;
  return typeof state === "object" && state !== null && "notisbookFromApp" in state;
}

/**
 * Fecha a janela Settings voltando à tela de baixo, sem guarda (quem fecha já resolveu o pendente; ver
 * `requestCloseSettings` em `state/settings.ts`): aberta pelo app, volta uma entrada no histórico (Avançar
 * reabre); sem essa marca (carga direta, recarga, tela trocada por baixo dela) e ainda sem interação, a entrada
 * da janela é substituída pela da tela.
 */
export function closeSettings(): void {
  const { route, settings } = useRouter.getState();
  if (!settings || leavingSettings) return;
  if (previousEntryIsApp()) {
    leavingSettings = true;
    window.history.back();
  } else showScreen(route, true);
}

// Entrada do app sob a janela, criada na primeira interação do usuário (ver `onUserActivation`).

const ACTIVATION_EVENTS = ["keydown", "pointerdown", "pointerup"] as const;

let waitingActivation = false;

function needsAppEntry(): boolean {
  return useRouter.getState().settings !== null && !previousEntryIsApp();
}

function syncActivationListeners(): void {
  const need = needsAppEntry();
  if (need === waitingActivation) return;
  waitingActivation = need;
  for (const type of ACTIVATION_EVENTS) {
    if (need) window.addEventListener(type, onUserActivation, true);
    else window.removeEventListener(type, onUserActivation, true);
  }
}

/**
 * Janela aberta sem entrada do app antes dela (carga direta da URL, recarga, `navigate` com `replace` ou troca da
 * tela por baixo dela): Voltar não chegaria à tela de baixo; sairia do documento sem `popstate`, sem a guarda, ou
 * voltaria a uma tela anterior. Na primeira interação do usuário, a entrada vira a da tela e a da janela é empilhada
 * por cima, como se o app a tivesse aberto. Só com ativação: o Chrome pula no Voltar a entrada de onde se empilhou
 * sem ela. Antes disso, fechar substitui a entrada da janela pela da tela (`closeSettings`); pendente sem a entrada
 * só vem de antes de uma troca de tela, e aí a entrada anterior é deste documento e Voltar passa pela guarda.
 */
function onUserActivation(): void {
  // Esc e os atalhos reservados pelo navegador não ativam: espera o próximo evento. Com o `history.go(1)` da guarda
  // em voo, a entrada atual ainda não é a da janela (a URL não é de Settings): espera também.
  const here = parseRoute(window.location.pathname, window.location.search);
  if (!isSettingsRoute(here) || !(navigator.userActivation?.isActive ?? true)) return;
  if (needsAppEntry()) {
    const url = window.location.href;
    const screen = routeToUrl(useRouter.getState().route);
    window.history.replaceState(null, "", screen);
    const state: SettingsEntryState = { notisbookScreen: screen, notisbookFromApp: true };
    window.history.pushState(state, "", url);
  }
  syncActivationListeners();
}

useRouter.subscribe(syncActivationListeners);

if (useRouter.getState().settings) {
  // Documento novo: nenhuma entrada anterior é dele, então a marca de janela aberta pelo app trazida de antes da
  // recarga já não vale (`history.back()` em `closeSettings` recarregaria a página em vez de fechar a janela).
  const state: SettingsEntryState = { notisbookScreen: routeToUrl(useRouter.getState().route) };
  window.history.replaceState(state, "");
}
syncActivationListeners();

/** Path do notebook ativo segundo a rota (ou null). */
export function activeNotebookPath(route: Route): string | null {
  return route.view === "notebook" ? route.path : null;
}

/** Path do documento de texto ativo segundo a rota (ou null). */
export function activeDocumentPath(route: Route): string | null {
  return route.view === "document" ? route.path : null;
}

/** Path da aba ativa (notebook ou documento) segundo a rota (ou null). */
export function activeTabPath(route: Route): string | null {
  return route.view === "notebook" || route.view === "document" ? route.path : null;
}
