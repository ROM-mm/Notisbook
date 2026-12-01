/** Tipos dos contratos REST do backend Notisbook. */

export type CellLanguage = "python" | "sql" | "duckdb";

export type ContentType = "dir" | "notebook" | "file";

export interface ContentEntry {
  name: string;
  /** Caminho relativo à raiz servida pelo backend. */
  path: string;
  type: ContentType;
  /** Epoch em segundos (float). */
  mtime: number;
  size: number | null;
}

export type CreateKind = "notebook" | "directory";

/** Tipo de runtime de um kernel: Spark local, DuckDB ou container Docker (Glue). */
export type KernelRuntimeKind = "local" | "docker" | "duckdb";

export interface Kernelspec {
  name: string;
  display_name: string;
  language: string;
  /** Linguagens de célula que o kernel executa, em ordem canônica; ausente em backends antigos. */
  cell_languages?: CellLanguage[];
  /** Tipo de runtime do kernel; ausente em backends antigos. */
  runtime_kind?: KernelRuntimeKind;
}

export type KernelState = "starting" | "idle" | "busy" | "restarting" | "dead";

export interface SessionInfo {
  session_id: string;
  path: string;
  kernel_name: string;
  state: KernelState;
}

export interface CreatedSession {
  session_id: string;
}

export interface JdkInfo {
  version: string;
  home: string;
}

export interface Prereqs {
  uv: { found: boolean; version: string | null };
  java: {
    version: string | null;
    ok: boolean;
    jdks: JdkInfo[];
    spark3_ok: boolean;
    spark4_ok: boolean;
  };
  java_home: string | null;
  /** Plataforma do backend (`"darwin-arm64"`, `"linux-x86_64"`…); ausente ⇒ tratar como macOS. */
  platform?: string | null;
  /** Família do SO do backend para as dicas de instalação; ausente ⇒ `"macos"`. */
  family?: "macos" | "debian" | "fedora" | "generic";
}

export interface CatalogVersion {
  version: string;
  released_at: string | null;
  installed: boolean;
  /** Linha de bundle curada (`"3.5"`, `"4.1"`); ausente fora de `GET /api/spark/catalog`. */
  line?: string;
  /** Formatos de tabela do bundle da versão (`delta`, `iceberg`, `hudi`); `null` sem bundle. */
  formats?: string[] | null;
}

export interface SparkCatalog {
  source: "pypi" | "fallback";
  fallback: boolean;
  versions: CatalogVersion[];
}

export interface InstalledSpark {
  version: string;
  kernel_name: string;
  display_name: string;
  legacy: boolean;
  env_dir: string | null;
  /** Formatos de tabela gravados no kernelspec (`delta`, `iceberg`, `hudi`); `null` sem bundle/legado. */
  formats?: string[] | null;
  /** `installed`, `outdated` (env anterior à matriz atual), `missing` ou `unsupported`. */
  bundle_status?: string;
  /** Jars S3A do env frente aos da versão atual (independe dos formatos); `outdated` impede abrir o kernel. */
  s3a_status?: "installed" | "outdated" | "unsupported";
}

export interface InstallingSpark {
  kernel_name: string;
  job_id: string;
  /** "install" (instalação da versão) ou "packages" (mudança de libs do ambiente). */
  kind: "install" | "packages";
}

export interface SparkVersions {
  installed: InstalledSpark[];
  catalog: CatalogVersion[];
  installing: InstallingSpark[];
}

export interface InstalledDuckDB {
  version: string;
  kernel_name: string;
  display_name: string;
  env_dir: string;
  extension_directory: string;
  extensions: string[];
}

/** Versão do DuckDB no catálogo curado (manifesto por versão). */
export interface DuckDBCatalogItem {
  version: string;
  installed: boolean;
  /** Extensões do manifesto da versão. */
  extensions: string[];
}

export interface InstallingDuckDB {
  kernel_name: string;
  job_id: string;
  /** "duckdb-install" (instalação da versão) ou "duckdb-packages" (mudança de libs do ambiente). */
  kind: "duckdb-install" | "duckdb-packages";
}

export interface DuckDBStatus {
  supported: boolean;
  /** Versões instaláveis, mais nova primeiro; vazio se os manifestos não carregaram. */
  catalog: DuckDBCatalogItem[];
  installed: InstalledDuckDB[];
  installing: InstallingDuckDB[];
}

export interface DuckDBExtension {
  name: string;
  installed: boolean;
}

export interface DuckDBExtensions {
  version: string;
  extensions: DuckDBExtension[];
}

export interface PackageItem {
  name: string;
  version: string;
}

export interface PackageList {
  version: string;
  kernel_name: string;
  env_dir: string;
  /** Job de instalação/libs em andamento neste ambiente. */
  job_id: string | null;
  /** Ação do job de libs em andamento; null se não há job de libs. */
  job_action: "add" | "upgrade" | "uninstall" | null;
  packages: PackageItem[];
}

export interface RequirementRow {
  name: string;
  /** Especificador PEP 440 (`>=2.0,<3`); vazio = última versão. */
  spec: string;
}

export interface JobAccepted {
  job_id: string;
}

export type JobState = "queued" | "running" | "succeeded" | "failed";

export interface JobLogLine {
  phase: string;
  line: string;
  progress?: number;
}

export interface Job {
  id: string;
  kind: string;
  version: string;
  state: JobState;
  error: string | null;
  log: JobLogLine[];
}

/** Prefixo do `kernel_name` dos runtimes Docker em `/api/kernelspecs` e `/api/sessions`. */
export const DOCKER_KERNEL_PREFIX = "notisbook-docker-";

export interface DockerfileInfo {
  /** Caminho relativo ao repositório do Notisbook. */
  path: string;
  text: string;
  base_image: string | null;
  base_digest: string | null;
}

export interface DockerMounts {
  registered: string[];
  /** Pastas que uma recriação montaria agora; null se não foi possível planejar. */
  current: string[] | null;
  /** O container montado difere das pastas atuais (ex.: Connections trocada). */
  stale: boolean;
  missing: string[];
  extra: string[];
  /** Aliases `--add-host` que a engine exige e o container não tem (também marca `stale`: pede Recriar). */
  missing_hosts?: string[];
  error: string | null;
}

/** Engine Docker resolvida pelo backend; `other` é detectada mas não suportada pelo Glue. */
export type DockerEngineId = "desktop" | "colima" | "other";

export interface DockerEngine {
  id: DockerEngineId;
  /** Nome para a UI (ex.: "Docker Desktop", "Colima"). */
  label: string;
  /** auto = detecção; env = DOCKER_HOST/DOCKER_CONTEXT explícitos; override = NOTISBOOK_DOCKER_ENGINE. */
  source: "auto" | "env" | "override";
  /** Rede host do Docker Desktop: `unknown` sem sonda concluída; `n/a` onde não se aplica (Colima). */
  host_networking: "ok" | "disabled" | "unknown" | "n/a";
}

export interface DockerContainer {
  status: string;
  running: boolean;
  owned: boolean;
}

/** Versões lidas na validação da instalação (chaves ausentes quando não relatadas). */
export type DockerVersions = Partial<Record<"python" | "spark" | "pyspark" | "java" | "sqlite3" | "spark_session", string>>;

export interface DockerRuntime {
  key: string;
  label: string;
  kernel_name: string;
  formats: string[];
  image: string;
  container_name: string;
  dockerfile: DockerfileInfo;
  available: boolean;
  /** Engine atual; null sem engine Docker disponível (ausente em backends antigos). */
  engine?: DockerEngine | null;
  /** `NOTISBOOK_DOCKER_ENGINE` inválido (com `engine` null e `available` false); null com configuração válida. Ausente em backends antigos. */
  engine_error?: string | null;
  /** Engine onde o runtime foi instalado; `unknown` em kernelspec antigo; null se não instalado. */
  installed_engine?: DockerEngineId | "unknown" | null;
  installed: boolean;
  busy: boolean;
  job: { id: string; kind: "install" | "recreate" } | null;
  image_present: boolean | null;
  image_size: number | null;
  container: DockerContainer | null;
  mounts: DockerMounts | null;
  versions: DockerVersions;
}

export interface DockerRuntimes {
  available: boolean;
  /** Mesmo `engine_error` dos runtimes, no topo da resposta (preferido). Ausente em backends antigos. */
  engine_error?: string | null;
  runtimes: DockerRuntime[];
}

/** Details de um runtime; herda `engine_error` (no topo do objeto) de `DockerRuntime`. */
export interface DockerRuntimeDetails extends DockerRuntime {
  python: string | null;
  packages: PackageItem[];
}

/** Exemplo empacotado presente na raiz atual (`GET /api/samples`). */
export interface Sample {
  /**
   * Nome do arquivo sem extensão (ex.: `delta`). Não é único entre runtimes:
   * `delta` existe em `spark/` e em `glue/`. Use `path` como identificador.
   */
  name: string;
  /** Caminho relativo à raiz atual, com a subpasta do runtime (ex.: `spark/delta.ipynb`). */
  path: string;
  /** Kernel que o notebook abre (`metadata.kernelspec.name`). */
  kernel_name: string;
  runtime_kind: "local" | "docker" | "duckdb";
  display_name: string;
}
