/**
 * Raiz da aplicação: autentica (cookie via `?token=`) e monta o layout
 * (`AppShell`: header, abas, painel lateral, conteúdo).
 *
 * Conteúdo por tela (`route` em `state/router.ts`):
 * - "files"      → Home limpa (marca, Get started sem runtime, Examples, ações, Your notebooks),
 *                  SEM `AppShell`, só na primeira abertura da aba do navegador (o reload não a
 *                  repete); depois, `AppShell` com o meio vazio
 * - "notebook"   → aba do notebook (abre se preciso) com components/kernel/NotebookPage
 * - "document"   → aba do documento de texto (abre se preciso) com components/editor/DocumentPage;
 *                  sem kernel nem terminal próprios: o dock mostra o do último notebook ativo
 *                  ou, sem notebook aberto, o shell da raiz do FILES (`dockTerminal`)
 *
 * Rotas de Settings (`/settings`, `/settings/appearance`, `/spark`) abrem a janela Settings (SettingsDialog)
 * por cima da tela, que segue montada; ⌘, abre de qualquer tela. Ao fechá-la, a Home relê os runtimes
 * (`onSettingsClose`); o seletor de kernel das abas os relê ao instalar/remover e ao abrir.
 */
import { lazy, Suspense, useEffect, useState } from "react";
import { bootstrapAuth, errorMessage, type Kernelspec, listKernelspecs, type Sample } from "./api";
import { isMac } from "./components/shell/platform";
import { AppShell } from "./components/shell/AppShell";
import shellStyles from "./components/shell/AppShell.module.css";
import { HomeBrandMark } from "./components/shell/icons";
import { Placeholder, StatusScreen } from "./components/shell/StatusScreen";
import { SettingsDialog } from "./components/settings/SettingsDialog";
import { basename, joinPath, NOTEBOOK_EXT, notebookTitle } from "./lib/paths";
import { useRecent } from "./state/recent";
import { useFiles } from "./state/files";
import { useNotebookTree } from "./state/notebookTree";
import { openNotebook, openSettings, type ScreenRoute, useRouter } from "./state/router";
import { onSettingsClose, openSettingsWindow } from "./state/settings";
import { useSystemResources } from "./state/systemResources";
import {
  createUntitledNotebook,
  dockTerminal,
  getDocumentEntry,
  getEntry,
  markHomeSeen,
  useWorkspace,
} from "./state/workspace";

/** Editor (CodeMirror + markdown + saídas/kernel) em chunk separado: só carrega ao abrir um notebook. */
const NotebookPage = lazy(() =>
  import("./components/kernel/NotebookPage").then((m) => ({ default: m.NotebookPage })),
);

/** Editor de arquivo de texto (CodeMirror + YAML/JSON/SQL/Python) em chunk separado: só carrega ao abrir um documento. */
const DocumentPage = lazy(() =>
  import("./components/editor/DocumentPage").then((m) => ({ default: m.DocumentPage })),
);

type Boot = { status: "loading" } | { status: "ready" } | { status: "unauthorized" } | { status: "error"; message: string };

export function App() {
  const [boot, setBoot] = useState<Boot>({ status: "loading" });
  const route = useRouter((s) => s.route);

  useEffect(() => {
    let cancelled = false;
    bootstrapAuth()
      .then(async (r) => {
        if (cancelled) return;
        if (r === "ok") {
          useFiles.getState().loadRoot();
          useSystemResources.getState().start();
          // Raiz e geração entram antes de liberar a UI: o primeiro request já envia a geração.
          await useWorkspace.getState().loadRoot();
          if (cancelled) return;
        }
        setBoot(r === "ok" ? { status: "ready" } : { status: "unauthorized" });
      })
      .catch((err: unknown) => !cancelled && setBoot({ status: "error", message: errorMessage(err) }));
    return () => {
      cancelled = true;
      useSystemResources.getState().stop();
    };
  }, []);

  // ⌘, (Ctrl+, fora do Mac) abre a janela Settings de qualquer tela (inclusive o início, sem AppShell).
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const mod = isMac() ? e.metaKey && !e.ctrlKey : e.ctrlKey && !e.metaKey;
      if (e.key !== "," || !mod || e.altKey || e.shiftKey) return;
      e.preventDefault();
      if (!e.repeat) openSettingsWindow();
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, []);

  switch (boot.status) {
    case "loading":
      return <StatusScreen title="Notisbook">Connecting to server…</StatusScreen>;
    case "unauthorized":
      return (
        <StatusScreen title="Unauthorized access">
          Open the address printed by the server in the terminal (with <code>?token=…</code>) to sign in.
        </StatusScreen>
      );
    case "error":
      return <StatusScreen title="Server unavailable">{boot.message}</StatusScreen>;
    case "ready":
      // A janela Settings fica ao lado da tela: abrir e fechar não a remonta.
      return (
        <>
          <Workspace route={route} />
          <SettingsDialog />
        </>
      );
  }
}

/**
 * Chave da página do documento: a aba (`id`, estável no rename) e a extensão. Renomear sem trocar a
 * extensão mantém o editor montado, com o desfazer; trocar a extensão (`.yaml` → `.json`) remonta
 * com a linguagem nova, e o texto em edição passa pelo store (`bindEditor`) sem se perder.
 */
function documentKey(id: string, path: string): string {
  const name = basename(path).toLowerCase();
  const dot = name.lastIndexOf(".");
  return `${id}:${dot > 0 ? name.slice(dot) : ""}`;
}

/** `null` enquanto carrega; falha de rede vira `[]` (a seção some, a home segue de pé). */
type Loaded<T> = T[] | null;

/** Rótulo do motor do exemplo (cabeçalho do card). */
function engineLabel(sample: Sample): string {
  if (sample.runtime_kind === "duckdb") return "DuckDB";
  if (sample.runtime_kind === "local") return "Spark";
  return /glue/i.test(`${sample.kernel_name} ${sample.display_name}`) ? "AWS Glue" : "Docker";
}

/** Quantas vezes a janela Settings fechou desde a montagem (dependência de efeito para reler os runtimes). */
function useSettingsCloses(): number {
  const [closes, setCloses] = useState(0);
  useEffect(() => onSettingsClose(() => setCloses((n) => n + 1)), []);
  return closes;
}

/**
 * Kernelspecs instalados, buscados na montagem da Home e a cada fechamento da janela Settings (não dependem
 * da raiz). Falha liga `specsFailed` (status dos runtimes desconhecido).
 */
function useKernelspecs(): { specs: Loaded<Kernelspec>; specsFailed: boolean } {
  const [specs, setSpecs] = useState<Loaded<Kernelspec>>(null);
  const [specsFailed, setSpecsFailed] = useState(false);
  const settingsCloses = useSettingsCloses();
  useEffect(() => {
    const ctrl = new AbortController();
    listKernelspecs(ctrl.signal)
      .then((list) => {
        setSpecsFailed(false);
        setSpecs(list);
      })
      .catch(() => {
        if (ctrl.signal.aborted) return;
        setSpecsFailed(true);
        setSpecs([]);
      });
    return () => ctrl.abort();
  }, [settingsCloses]);
  return { specs, specsFailed };
}

function Home({ dir }: { dir: string }) {
  const recent = useRecent((s) => s.paths);
  const recentRoot = useRecent((s) => s.root);
  const samplePaths = useRecent((s) => s.samplePaths);
  const [error, setError] = useState<string | null>(null);
  // Exemplos vêm do workspace, a mesma busca que preenche `samplePaths` (sem corrida com o filtro).
  const samples = useWorkspace((s) => s.samples);
  const { specs, specsFailed } = useKernelspecs();

  // A Home é só da primeira abertura nesta aba do navegador: vista uma vez, o reload já não a repete.
  useEffect(() => {
    markHomeSeen();
  }, []);

  // Só decide o layout com as duas respostas em mãos (sem piscar o "Get started").
  const ready = samples !== null && specs !== null;
  const installed = new Set((specs ?? []).map((k) => k.name));
  // Sem kernelspecs (erro), não mostra o setup: as ações seguem acessíveis.
  const needsSetup = ready && !specsFailed && installed.size === 0;
  const mine = recent.filter((p) => !samplePaths.has(p));

  const newNotebook = () => {
    setError(null);
    void createUntitledNotebook(dir).catch((err: unknown) => setError(errorMessage(err)));
  };
  const openSample = (sample: Sample) => {
    setError(null);
    // Status desconhecido (erro nos kernelspecs): abre; o kernel reporta o que faltar.
    if (specsFailed || installed.has(sample.kernel_name)) {
      useWorkspace.getState().showPanels();
      openNotebook(sample.path);
    } else openSettings(sample.runtime_kind);
  };

  return (
    <main className={shellStyles.home}>
      <div className={shellStyles.homeBrand}>
        <HomeBrandMark size={112} />
        <div className={shellStyles.homeBrandText}>
          <h2 className={shellStyles.homeName}>notisbook</h2>
          <p className={shellStyles.homeTagline}>Process anything. Locally.</p>
        </div>
      </div>

      {needsSetup ? (
        <section className={shellStyles.homeSection} aria-labelledby="home-setup-h">
          <div className={shellStyles.homeSectionHead}>
            <h3 id="home-setup-h">Get started</h3>
            <span>2 steps</span>
          </div>
          <div className={shellStyles.homeSetup}>
            <div className={shellStyles.homeStep}>
              <span className={shellStyles.homeStepNumber} aria-hidden="true">
                1
              </span>
              <div>
                <h4>Install a runtime</h4>
                <p>Pick an engine — Spark, AWS Glue or DuckDB — and install it once.</p>
                <button type="button" className={`btn btn-primary ${shellStyles.homeBtnSm}`} onClick={() => openSettings()}>
                  Open Runtimes
                </button>
              </div>
            </div>
            <div className={shellStyles.homeStep}>
              <span className={shellStyles.homeStepNumber} aria-hidden="true">
                2
              </span>
              <div>
                <h4>Open a notebook</h4>
                <p>Start from one of the examples below or create a blank notebook.</p>
                <button type="button" className={`btn ${shellStyles.homeBtnSm}`} onClick={newNotebook}>
                  New notebook
                </button>
              </div>
            </div>
          </div>
        </section>
      ) : null}

      {ready && samples.length > 0 ? (
        <section className={shellStyles.homeSection} aria-labelledby="home-examples-h">
          <div className={shellStyles.homeSectionHead}>
            <h3 id="home-examples-h">Examples</h3>
            <span>open a ready-made notebook</span>
          </div>
          <div className={shellStyles.homeExamples}>
            {samples.map((sample) => {
              const ok = specsFailed || installed.has(sample.kernel_name);
              const runtimeLabel = sample.display_name || sample.kernel_name;
              const fullPath = recentRoot ? joinPath(recentRoot, sample.path) : sample.path;
              return (
                <button
                  key={sample.path}
                  type="button"
                  className={shellStyles.homeExample}
                  title={ok ? fullPath : `Needs ${runtimeLabel} — opens Runtimes`}
                  onClick={() => openSample(sample)}
                >
                  <span className={shellStyles.homeExampleEngine}>{engineLabel(sample)}</span>
                  <span className={shellStyles.homeExampleName}>{sample.name}</span>
                  <span className={shellStyles.homeExampleNeed}>
                    <i
                      role="img"
                      className={
                        specsFailed
                          ? shellStyles.homeDot
                          : `${shellStyles.homeDot} ${installed.has(sample.kernel_name) ? shellStyles.homeDotOk : shellStyles.homeDotOff}`
                      }
                      aria-label={
                        specsFailed
                          ? "Runtime status unknown"
                          : installed.has(sample.kernel_name)
                            ? "Runtime installed"
                            : "Runtime not installed"
                      }
                    />
                    {runtimeLabel}
                  </span>
                  <span className={shellStyles.homeExampleGo}>{ok ? "Open →" : "Install runtime →"}</span>
                </button>
              );
            })}
          </div>
        </section>
      ) : null}

      {ready && !needsSetup ? (
        <div className={shellStyles.homeActions}>
          <button type="button" className="btn btn-primary" onClick={newNotebook}>
            New notebook
          </button>
          <button type="button" className="btn" onClick={() => openSettings()}>
            Runtimes
            {specsFailed ? null : <span className={shellStyles.homeRuntimeChip}>· {installed.size} installed</span>}
          </button>
        </div>
      ) : null}

      {ready ? (
        <section className={shellStyles.homeSection} aria-labelledby="home-mine-h">
          <div className={shellStyles.homeSectionHead}>
            <h3 id="home-mine-h">Your notebooks</h3>
            <span>most recent first</span>
          </div>
          {mine.length > 0 ? (
            <ul className={shellStyles.homeRecent} aria-label="Recent notebooks">
              {mine.map((path) => {
                const fullPath = recentRoot ? joinPath(recentRoot, path) : path;
                return (
                  <li key={path}>
                    <button
                      type="button"
                      className={shellStyles.homeRecentItem}
                      title={fullPath}
                      onClick={() => {
                        setError(null);
                        useWorkspace.getState().showPanels();
                        openNotebook(path);
                      }}
                    >
                      <span className={shellStyles.homeRecentName}>{notebookTitle(path)}</span>
                      <span className={shellStyles.homeRecentPath}>
                        <bdi>{fullPath}</bdi>
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          ) : (
            <p className={shellStyles.homeEmpty}>No notebooks yet. Examples don't show up here — only notebooks you create.</p>
          )}
        </section>
      ) : null}

      <button type="button" className={shellStyles.homeBrowse} onClick={() => useWorkspace.getState().startBrowsing(dir)}>
        Browse notebooks…
      </button>
      {error ? <p role="alert">{error}</p> : null}
    </main>
  );
}

function Workspace({ route }: { route: ScreenRoute }) {
  const ensureTab = useWorkspace((s) => s.ensureTab);
  const ensureDocumentTab = useWorkspace((s) => s.ensureDocumentTab);
  const tabs = useWorkspace((s) => s.tabs);
  const homeDismissed = useWorkspace((s) => s.homeDismissed);
  // Assinado para recalcular o dono do dock quando o último notebook ativo muda.
  useWorkspace((s) => s.lastNotebook);

  // A rota define a aba ativa (abre a aba se preciso). `.ipynb` nunca abre como texto.
  useEffect(() => {
    if (route.view === "notebook") ensureTab(route.path);
    else if (route.view === "document") {
      if (route.path.toLowerCase().endsWith(NOTEBOOK_EXT)) openNotebook(route.path, { replace: true });
      else ensureDocumentTab(route.path);
    }
  }, [route, ensureTab, ensureDocumentTab]);

  // Abertura direta em `/tree/<dir>`: deixa a árvore expandida até `<dir>` (só no carregamento).
  useEffect(() => {
    const initial = useRouter.getState().route;
    if (initial.view === "files" && initial.dir) useNotebookTree.getState().expandTo(initial.dir);
  }, []);

  // Home (sem AppShell) só na primeira abertura da aba do navegador, em `/` ou `/tree/<dir>`; abrir uma
  // aba, usar Browse ou recarregar a página a dispensa (`homeDismissed`) e ela não volta: daí em diante
  // `/` é o AppShell com o meio vazio.
  if (route.view === "files" && !homeDismissed) return <Home dir={route.dir} />;

  const entry = route.view === "notebook" && tabs.includes(route.path) ? (getEntry(route.path) ?? null) : null;
  const doc = route.view === "document" && tabs.includes(route.path) ? (getDocumentEntry(route.path) ?? null) : null;
  // Dock e toggle de terminal: notebook ativo → último notebook ativo → shell da raiz.
  const terminal = dockTerminal(route);

  let content;
  if (route.view === "files") {
    content = null;
  } else if (route.view === "document") {
    content = doc ? (
      <Suspense fallback={<Placeholder title="Notisbook">Opening editor…</Placeholder>}>
        <DocumentPage key={documentKey(doc.id, doc.path)} entry={doc} />
      </Suspense>
    ) : null;
  } else {
    content = entry ? (
      <Suspense fallback={<Placeholder title="Notisbook">Opening editor…</Placeholder>}>
        <NotebookPage key={entry.id} entry={entry} />
      </Suspense>
    ) : null;
  }

  return (
    <AppShell entry={entry} terminal={terminal}>
      {content}
    </AppShell>
  );
}
