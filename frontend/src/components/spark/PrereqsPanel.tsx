/** Prerequisites da instalação: uv, Java/JDKs e compatibilidade por linha do Spark. */
import type { ReactNode } from "react";
import type { Prereqs } from "../../api/types";
import type { Loadable } from "./useSparkData";
import styles from "./Spark.module.css";

function Badge({ ok, label, testId }: { ok: boolean; label: string; testId: string }) {
  return (
    <span className={`${styles.badge} ${ok ? styles.badgeOk : styles.badgeBad}`} data-testid={testId} data-ok={ok}>
      <span aria-hidden="true">{ok ? "✓" : "✗"}</span> {label}
    </span>
  );
}

type Family = NonNullable<Prereqs["family"]>;

/** Dicas de instalação de uma família de SO (o que mostrar quando o pré-requisito falta). */
interface Hints {
  uv: ReactNode;
  spark3: ReactNode;
  spark4: ReactNode;
  /** Linha extra abaixo das dicas de JDK (só no Linux com comando de pacote). */
  javaHome: ReactNode | null;
}

const cmd = (text: string) => <code className={styles.code}>{text}</code>;

const LINUX_UV = (
  <>
    not found — add {cmd("~/.local/bin")} to PATH (installed by install.sh) or see https://docs.astral.sh/uv/
  </>
);

const LINUX_JAVA_HOME = (
  <>Notisbook finds JDKs in {cmd("/usr/lib/jvm")} automatically; set JAVA_HOME only to force a specific one</>
);

/**
 * No Linux o backend descobre JDKs em /usr/lib/jvm (e o `java` do PATH); JAVA_HOME é opcional e, se válido,
 * tem prioridade. As duas linhas sugerem o 17: atende Spark 3.x e 4.x e existe no Debian 12 (sem openjdk-21-jdk).
 */
function linuxHints(jdk17: string): Hints {
  return { uv: LINUX_UV, spark3: cmd(jdk17), spark4: cmd(jdk17), javaHome: LINUX_JAVA_HOME };
}

/** Mapeamento central família → dicas; família ausente (backend antigo) cai em macOS. */
const HINTS: Record<Family, Hints> = {
  macos: {
    uv: <>not found — install with {cmd("brew install uv")}</>,
    spark3: cmd("brew install --cask temurin@17"),
    spark4: cmd("brew install --cask temurin@21"),
    javaHome: null,
  },
  debian: linuxHints("sudo apt-get install -y openjdk-17-jdk"),
  fedora: linuxHints("sudo dnf install -y java-17-openjdk-devel"),
  generic: {
    uv: LINUX_UV,
    spark3: <>install JDK 17 with your package manager</>,
    spark4: <>install JDK 17 (or 21) with your package manager</>,
    javaHome: null,
  },
};

function hintsFor(family: Prereqs["family"]): Hints {
  return HINTS[family ?? "macos"] ?? HINTS.macos;
}

/** Rótulo do sistema do SERVIDOR (vem do backend, nunca do navegador). */
const FAMILY_LABEL: Record<Family, string> = {
  macos: "macOS",
  debian: "Debian/Ubuntu",
  fedora: "Fedora/RHEL",
  generic: "Linux",
};

/** "Debian/Ubuntu · linux-arm64"; `null` sem `family` (backend antigo) → linha Host oculta. */
function hostLabel(p: Prereqs): string | null {
  const name = p.family ? FAMILY_LABEL[p.family] : undefined;
  if (!name) return null;
  return p.platform ? `${name} · ${p.platform}` : name;
}

export function PrereqsPanel({ state, onReload }: { state: Loadable<Prereqs>; onReload: () => void }) {
  const p = state.data;
  const hints = hintsFor(p?.family);
  const host = p ? hostLabel(p) : null;
  return (
    <div className={styles.block} data-testid="spark-prereqs">
      <div className={styles.blockHead}>
        <h3 className={styles.blockTitle}>Prerequisites</h3>
        <button type="button" className="btn btn-ghost" onClick={onReload} disabled={state.loading}>
          {state.loading ? "Checking…" : "Check again"}
        </button>
      </div>
      {state.error ? <p className={styles.error}>Could not check: {state.error}</p> : null}
      {p ? (
        <>
          <dl className={styles.facts}>
            {host ? (
              <>
                <dt>Host</dt>
                <dd>
                  <span className={styles.mono} data-testid="prereq-host">{host}</span>
                </dd>
              </>
            ) : null}
            <dt>uv</dt>
            <dd>
              {p.uv.found ? (
                <span className={styles.mono}>{p.uv.version ?? "encontrado"}</span>
              ) : (
                <span className={styles.bad}>{hints.uv}</span>
              )}
            </dd>
            <dt>Java</dt>
            <dd>
              {p.java.version ? <span className={styles.mono}>{p.java.version}</span> : <span className={styles.bad}>not found</span>}
              {p.java_home ? <span className={`${styles.mono} ${styles.subtle}`}> · {p.java_home}</span> : null}
            </dd>
            <dt>JDKs</dt>
            <dd>
              {p.java.jdks.length === 0 ? (
                <span className={styles.bad}>no JDK installed</span>
              ) : (
                <ul className={styles.jdks}>
                  {p.java.jdks.map((j) => (
                    <li key={j.home}>
                      <span className={styles.jdkVersion}>{j.version}</span>
                      <span className={`${styles.mono} ${styles.subtle}`}>{j.home}</span>
                    </li>
                  ))}
                </ul>
              )}
            </dd>
          </dl>
          <div className={styles.badges}>
            <Badge ok={p.java.spark3_ok} label="Spark 3.x: JDK 17" testId="prereq-spark3" />
            <Badge ok={p.java.spark4_ok} label="Spark 4.x: JDK 21/17" testId="prereq-spark4" />
          </div>
          {!p.java.spark3_ok ? (
            <p className={styles.hint}>
              Spark 3.x needs JDK 17: {hints.spark3}
            </p>
          ) : null}
          {!p.java.spark4_ok ? (
            <p className={styles.hint}>
              Spark 4.x uses JDK 21 (or 17): {hints.spark4}
            </p>
          ) : null}
          {hints.javaHome && (!p.java.spark3_ok || !p.java.spark4_ok) ? <p className={styles.hint}>{hints.javaHome}</p> : null}
        </>
      ) : null}
    </div>
  );
}
