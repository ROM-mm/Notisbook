/**
 * Details de um runtime Docker (somente leitura): Dockerfile, imagem, container, montagens,
 * versões e pacotes gravados na instalação. Stop/Restart são as únicas ações; libs mudam
 * pelo Dockerfile + reinstalação, para o container nunca divergir da imagem.
 * Modal nativo (`showModal`).
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { getDockerDetails } from "../../api/docker";
import { ApiError, errorMessage } from "../../api/http";
import type { DockerEngine, DockerEngineId, DockerRuntime, DockerRuntimeDetails, DockerRuntimes, SessionInfo } from "../../api/types";
import { basename } from "../../lib/paths";
import dlg from "../../styles/dialog.module.css";
import styles from "./Spark.module.css";

export function formatBytes(bytes: number | null): string | null {
  if (bytes === null || !Number.isFinite(bytes)) return null;
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
  return `${Math.max(1, Math.round(bytes / 1024 ** 2))} MB`;
}

const ENGINE_LABEL: Record<DockerEngineId, string> = { desktop: "Docker Desktop", colima: "Colima", other: "unsupported engine" };

export const ENGINE_UNSUPPORTED = "Detected Docker engine is not supported (Docker Desktop or Colima required).";
export const HOST_NET_DISABLED =
  "Docker Desktop host networking is off. Enable Settings › Resources › Network › Enable host networking (Docker Desktop 4.34+), then Apply and restart.";

/** Engine atual (a mesma para todos os runtimes da resposta); null sem engine ou em backend antigo. */
export function currentEngine(data: DockerRuntimes | null): DockerEngine | null {
  return data?.runtimes.find((r) => r.engine)?.engine ?? null;
}

/** Nome da engine a partir do id gravado no kernelspec; o `?? id` cobre id novo vindo do backend. */
export function engineLabel(id: DockerEngineId): string {
  return ENGINE_LABEL[id] ?? id;
}

/** Nome da engine atual; `other` usa o nome da UI (o `label` do backend não é exibível). */
export function engineName(engine: DockerEngine): string {
  return engine.id === "other" ? engineLabel("other") : engine.label;
}

/** Engine atual com a origem quando não foi a detecção automática. */
export function engineText(engine: DockerEngine): string {
  if (engine.source === "override") return `${engineName(engine)} (forced by NOTISBOOK_DOCKER_ENGINE)`;
  if (engine.source === "env") return `${engineName(engine)} (from DOCKER_HOST / DOCKER_CONTEXT)`;
  return engineName(engine);
}

/** Engine de instalação quando difere da atual; `unknown` (kernelspec antigo) conta como igual. */
function otherInstallEngine(rt: DockerRuntime): DockerEngineId | null {
  const installed = rt.installed_engine;
  if (!installed || installed === "unknown" || !rt.engine || installed === rt.engine.id) return null;
  return installed;
}

/** Instalado em outra engine que a atual; `unknown` (kernelspec antigo) não gera aviso. */
export function engineMismatch(rt: DockerRuntime): string | null {
  const installed = otherInstallEngine(rt);
  if (!installed || !rt.engine) return null;
  return `Installed on ${engineLabel(installed)}; the current engine is ${engineName(rt.engine)}. Install or recreate it here to use it.`;
}

/** Remove/Recriar só alcançam a engine atual: avisa que o container da engine de instalação fica lá. */
export function otherEngineContainerNote(rt: DockerRuntime): string | null {
  const installed = otherInstallEngine(rt);
  if (!installed) return null;
  return `The container "${rt.container_name}" on ${engineLabel(installed)} is not removed; remove it there if you no longer need it.`;
}

/** Plural único de "N open notebooks" para os textos de bloqueio por sessão aberta. */
export const inUse = (using: SessionInfo[]) => (using.length === 1 ? "1 open notebook" : `${using.length} open notebooks`);

/**
 * Motivo do bloqueio por sessão aberta, visível (o `title` dos botões desabilitados só aparece no hover): nomes de
 * arquivo dos notebooks que usam o runtime, um por notebook, com os caminhos completos no `title`. `unblocks` diz o
 * que fechar as abas libera; o padrão (e a classe `inUse`) é o da linha da lista Installed.
 */
export function InUseNote({
  using,
  testId,
  unblocks = "to change or remove this runtime",
  className = styles.inUse,
}: {
  using: SessionInfo[];
  testId: string;
  unblocks?: string;
  className?: string;
}) {
  const paths = [...new Set(using.map((s) => s.path))];
  if (paths.length === 0) return null;
  return (
    <p className={className} data-testid={testId} title={paths.join("\n")}>
      In use by {paths.map(basename).join(", ")}. Close {paths.length === 1 ? "its tab" : "their tabs"} {unblocks}.
    </p>
  );
}

/** Por que Recriar (e Remover) está bloqueado: job rodando, notebook aberto ou Docker fora; null se liberado. */
export function recreateBlockReason(rt: DockerRuntime, using: SessionInfo[]): string | null {
  if (rt.busy) return "A job is running for this runtime.";
  if (using.length > 0)
    return `In use by ${inUse(using)}: ${using.map((s) => s.path).join(", ")}. Close the tab first.`;
  if (!rt.available) return "Docker is not available.";
  return null;
}

/** `NOTISBOOK_DOCKER_ENGINE` inválido: prefere o `engine_error` do topo da resposta e cai para o de algum runtime. */
export function dockerEngineError(data: DockerRuntimes | null, rt?: DockerRuntime | null): string | null {
  return data?.engine_error || rt?.engine_error || data?.runtimes.find((r) => r.engine_error)?.engine_error || null;
}

/** Docker indisponível, coerente com a engine detectada; `engineError` (seleção inválida) tem precedência sobre "nenhuma engine". */
export function dockerUnavailableText(engine: DockerEngine | null | undefined, platform?: string | null, engineError?: string | null): string {
  if (platform && !platform.startsWith("darwin")) return "Glue runtime is only supported on macOS in this version.";
  if (engineError) return `Docker engine selection is invalid: ${engineError}`;
  if (engine?.id === "other") return ENGINE_UNSUPPORTED;
  if (engine) return `${engine.label} is not responding. Start it and try again.`;
  return "No Docker engine is running. Start Docker Desktop or Colima and try again.";
}

/** Causa da defasagem do container (quem chama diz como Recriar); alias de host faltando tem precedência sobre as pastas. */
export function staleText(rt: DockerRuntime): string | null {
  const hosts = rt.mounts?.missing_hosts ?? [];
  if (hosts.length > 0)
    return `The container was created without the host alias ${hosts.join(", ")} that ${rt.engine ? engineName(rt.engine) : "the current engine"} requires.`;
  return rt.mounts?.stale ? "The mounted folders differ from the current ones." : null;
}

/** Avisos da engine: não suportada (erro) e rede host do Docker Desktop desligada. */
export function DockerEngineNotices({ engine }: { engine: DockerEngine | null | undefined }) {
  if (!engine) return null;
  if (engine.id === "other")
    return (
      <p className={styles.error} data-testid="docker-engine-unsupported">
        {ENGINE_UNSUPPORTED}
      </p>
    );
  if (engine.host_networking === "disabled")
    return (
      <p className={styles.notice} data-testid="docker-host-net-disabled">
        {HOST_NET_DISABLED}
      </p>
    );
  return null;
}

/** Estado do container para a UI; "Docker unavailable" quando o daemon não responde. */
export function containerState(rt: DockerRuntime): string {
  if (rt.engine?.id === "other") return "engine not supported";
  if (!rt.available && rt.engine_error) return "engine selection invalid";
  if (!rt.available) return "Docker unavailable";
  if (!rt.container) return "container missing";
  return rt.container.running ? "running" : rt.container.status;
}

/** `detail` do backend já vem em texto pronto; 422 é a lista `{loc, msg}` (campo em `loc`). */
export function dockerError(err: unknown): string {
  if (err instanceof ApiError && err.status === 422 && Array.isArray(err.detail)) {
    return (err.detail as { loc?: unknown[]; msg?: unknown }[])
      .map((d) => {
        const field = Array.isArray(d.loc) ? String(d.loc[d.loc.length - 1] ?? "") : "";
        return field && field !== "body" ? `${field}: ${String(d.msg)}` : String(d.msg);
      })
      .join("; ");
  }
  if (err instanceof ApiError && err.status === 404) return "This Docker runtime no longer exists.";
  return errorMessage(err);
}

/** Imagem base com o digest abreviado (`public.ecr…:5 (@sha256:a54b…)`). */
export function baseImage(rt: DockerRuntime): string {
  const { base_image: base, base_digest: digest } = rt.dockerfile;
  if (!base) return "—";
  return digest ? `${base} (@${digest.slice(0, 19)}…)` : base;
}

interface Props {
  runtime: DockerRuntime;
  connectionsDir: string | null;
  /** Sessões abertas deste runtime: bloqueiam Stop/Restart (o backend também responde 409). */
  sessions: SessionInfo[];
  /** Stop/Restart; recarrega a lista do pai. */
  onAction: (key: string, action: "stop" | "restart") => Promise<void>;
  onClose: () => void;
}

export function DockerDetailsDialog({ runtime, connectionsDir, sessions, onAction, onClose }: Props) {
  const ref = useRef<HTMLDialogElement>(null);
  const [details, setDetails] = useState<DockerRuntimeDetails | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [acting, setActing] = useState<"stop" | "restart" | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [filter, setFilter] = useState("");
  const key = runtime.key;

  useEffect(() => {
    const d = ref.current;
    if (d && !d.open) d.showModal();
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setDetails(await getDockerDetails(key, connectionsDir));
      setError(null);
    } catch (err) {
      setError(dockerError(err));
    } finally {
      setLoading(false);
    }
  }, [key, connectionsDir]);

  useEffect(() => {
    void load();
  }, [load]);

  const rt = details ?? runtime;
  const running = !!rt.container?.running;
  const blockReason = sessions.length > 0 ? `In use by ${inUse(sessions)}. Close the tab first.` : rt.busy ? "A job is running for this runtime." : null;
  const packages = useMemo(() => {
    const q = filter.trim().toLowerCase();
    const all = details?.packages ?? [];
    return q ? all.filter((p) => p.name.toLowerCase().includes(q)) : all;
  }, [details, filter]);
  const v = rt.versions;
  const size = formatBytes(rt.image_size);
  const mismatch = engineMismatch(rt);
  const stale = staleText(rt);

  const act = async (action: "stop" | "restart") => {
    setActing(action);
    setActionError(null);
    try {
      await onAction(key, action);
      await load();
    } catch (err) {
      setActionError(dockerError(err));
    } finally {
      setActing(null);
    }
  };

  return (
    <dialog
      ref={ref}
      className={`${dlg.dialog} ${styles.pkgDialog}`}
      aria-labelledby="docker-details-title"
      data-testid="docker-details-dialog"
      onClose={(e) => e.target === e.currentTarget && onClose()}
      onClick={(e) => e.target === e.currentTarget && ref.current?.close()}
    >
      <div className={dlg.head}>
        <h2 id="docker-details-title" className={dlg.title}>
          {rt.label} · {rt.container_name}
        </h2>
        <button type="button" className="btn btn-ghost" aria-label="Close dialog" onClick={() => ref.current?.close()}>
          ✕
        </button>
      </div>

      <dl className={`${styles.facts} ${styles.dockerFacts}`}>
        <dt>Engine</dt>
        <dd data-testid="docker-details-engine">{rt.engine ? engineText(rt.engine) : rt.engine_error ? "invalid selection (NOTISBOOK_DOCKER_ENGINE)" : "none detected"}</dd>
        <dt>Installed on</dt>
        <dd data-testid="docker-details-installed-engine">
          {!rt.installed_engine ? "—" : rt.installed_engine === "unknown" ? "unknown (installed before engine tracking)" : engineLabel(rt.installed_engine)}
        </dd>
        <dt>Dockerfile</dt>
        <dd className={styles.mono}>{rt.dockerfile.path}</dd>
        <dt>Base image</dt>
        <dd className={styles.mono}>{baseImage(rt)}</dd>
        <dt>Image</dt>
        <dd>
          <span className={styles.mono}>{rt.image}</span>
          {rt.image_present === null ? null : <span className={styles.subtle}> · {rt.image_present ? `present${size ? ` (${size})` : ""}` : "not built"}</span>}
        </dd>
        <dt>State</dt>
        <dd className={styles.dockerState}>
          <span data-testid="docker-details-state">
            <span className={running ? styles.stateDotRunning : styles.stateDot} data-state={containerState(rt)} aria-hidden="true">
              ●
            </span>{" "}
            {containerState(rt)}
          </span>
          <span title={blockReason ?? "Stop the container"}>
            <button type="button" className="btn" data-testid="docker-details-stop" disabled={!running || !!blockReason || acting !== null} onClick={() => void act("stop")}>
              {acting === "stop" ? "Stopping…" : "Stop"}
            </button>
          </span>
          <span title={blockReason ?? "Restart the container"}>
            <button type="button" className="btn" data-testid="docker-details-restart" disabled={!rt.container || !!blockReason || acting !== null} onClick={() => void act("restart")}>
              {acting === "restart" ? "Restarting…" : "Restart"}
            </button>
          </span>
        </dd>
        <dt>Mounts</dt>
        <dd className={styles.mono}>{rt.mounts?.registered.length ? rt.mounts.registered.join(" · ") : "—"}</dd>
        <dt>Versions</dt>
        <dd>
          {[v.spark && `Spark ${v.spark}`, v.pyspark && `PySpark ${v.pyspark}`, (details?.python ?? v.python) && `Python ${details?.python ?? v.python}`, v.java && `Java ${v.java}`]
            .filter(Boolean)
            .join(" · ") || "—"}
        </dd>
        <dt>Formats</dt>
        <dd>{rt.formats.join(" · ") || "—"}</dd>
      </dl>

      {actionError ? <p className={styles.error}>{actionError}</p> : null}
      <InUseNote using={sessions} testId="docker-details-in-use" unblocks="to stop or restart the container" className={styles.notice} />
      {rt.engine_error ? (
        <p className={styles.error} data-testid="docker-details-engine-error">
          {dockerUnavailableText(rt.engine, null, rt.engine_error)}
        </p>
      ) : null}
      <DockerEngineNotices engine={rt.engine} />
      {mismatch ? (
        <p className={styles.notice} data-testid="docker-details-engine-mismatch">
          {mismatch}
        </p>
      ) : null}
      {stale ? (
        <p className={styles.notice} data-testid="docker-details-stale">
          {stale} Recreate the runtime from the Installed list to fix it.
        </p>
      ) : null}

      <div className={styles.pkgToolbar}>
        <h3 className={styles.blockTitle}>Python libraries</h3>
        <span className={styles.footNote}>read-only — they come from the image</span>
        <input
          className={`${styles.input} ${styles.pkgFilter}`}
          type="search"
          placeholder="Filter libraries…"
          aria-label="Filter libraries"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
        />
      </div>

      <div className={styles.pkgScroll}>
        {loading && !details ? <p className={styles.text}>Loading…</p> : null}
        {error ? <p className={styles.error}>Could not load the details: {error}</p> : null}
        {details ? (
          <table className={styles.pkgTable}>
            <thead>
              <tr>
                <th>Library</th>
                <th>Version</th>
              </tr>
            </thead>
            <tbody>
              {packages.map((p) => (
                <tr key={p.name} data-testid="docker-package-row">
                  <td className={styles.mono}>{p.name}</td>
                  <td>{p.version}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : null}
        {details && packages.length === 0 ? <p className={styles.text}>No libraries match.</p> : null}
      </div>

      <p className={styles.notice}>To change the libraries of a Docker runtime, edit the Dockerfile and reinstall. This keeps the container identical to the image.</p>

      <div className={dlg.foot}>
        <span className={styles.footNote}>{details ? `${details.packages.length} libraries` : ""}</span>
        <button type="button" className="btn" onClick={() => ref.current?.close()}>
          Close
        </button>
      </div>
    </dialog>
  );
}
