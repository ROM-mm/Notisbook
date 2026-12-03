"""Hidden kernel module `_notisbook_catalog`: keeps the SparkSession in sync with `catalog.db`.

Installed by the same silent execute as the renderer. A `sys.meta_path` finder patches `getOrCreate`, `stop`,
`SparkSession.sql`, `DataFrameWriter(V2)` and `Catalog.createTable`. After a cell (`post_run_cell`) it reconciles
Delta/Parquet/Hudi tables of `spark_catalog` with the `nb_*` registry; before one it picks up other kernels' writes.
Managed tables and schemas live in the reserved bucket `s3a://notisbook-managed/<schema>[/<table>]`; external ones
(explicit LOCATION/path) in any other bucket. `CREATE SCHEMA` without LOCATION is rewritten to the reserved bucket and
rechecked with `parsePlan`; no schema is ever created implicitly. Before a write the destination rules run in Python
and raise `Refused` (pt-BR text, nothing written); a parser or registry failure lets the call go on and the post-write
validation (`location_problem`, `apply_plan`) stays the second net. DROP of a managed table queues its folder in
`nb_pending_deletions`; only this kernel deletes it (`drain_deletions`), rechecking use. `s3://` is a synonym of `s3a://`.
Manual S3: buckets outside `LOCATIONS.KNOWN_BUCKETS` are refused (`check_bucket`). With `transport: "http"` (Docker)
the registry goes through the backend API; the Glue runtime keeps its catalog in the backend's `/glue`.
Config reaches the kernel as JSON literals; hook errors never reach the cell (kept in `STATE["errors"]`).
"""

import hashlib
import inspect
import json
from collections.abc import Mapping

from ..catalog.registry import (
    MAX_DELETE_ATTEMPTS,
    apply_plan,
    enqueue_deletion,
    finish_deletions,
    folder_in_use,
    folder_key,
    folder_overlaps,
    has_pending_table,
    iceberg_folder,
    pending_deletions,
    pending_rows,
    purge_reused_deletions,
    read_snapshot,
    used_folders,
)
from ..notislake import locations as notislake_locations
from ..notislake.sparkconf import closed_options, scheme_options
from .sql_cell import MODULE_NAME as DISPLAY_MODULE_NAME

MODULE_NAME = "_notisbook_catalog"

# Plain string (not an f-string); `_render` substitutes __CONFIG__, __REGISTRY_HELPERS__, __LOCATIONS_SOURCE__ and __DISPLAY_MODULE__.
_KERNEL_TEMPLATE = r'''
import functools, importlib.abc, importlib.util, inspect, json, os, re, select, sqlite3, sys, threading, time, types
import urllib.error, urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

CONFIG = json.loads(__CONFIG__)
TRANSPORT = CONFIG.get("transport", "sqlite")
DB_PATH = CONFIG.get("db_path")
BASE_URL = CONFIG.get("base_url")
TOKEN = CONFIG.get("token")
# Folders shared with the runtime (http only): the backend rejects, item by item, a location outside them.
ROOTS = tuple(CONFIG.get("roots") or ())
# Docker Glue runtime only: `{"access_key": <session id>}` (the secret is TOKEN); None elsewhere, which turns the glue support off.
GLUE = CONFIG.get("glue") if TRANSPORT == "http" else None
WATCHED = ("pyspark.context", "pyspark.sql.session", "pyspark.sql.classic.session", "pyspark.sql.readwriter", "pyspark.sql.classic.readwriter",
           "pyspark.sql.catalog", "pyspark.sql.classic.catalog", "awsglue.context", "awsglue.data_sink", "awsglue.dynamicframe")
SUPPORTED = ("delta", "parquet", "hudi")
# Tipo esperado do catálogo `iceberg`: o Docker fala REST com o backend; o local, JDBC direto no `catalog.db`.
ICEBERG_TYPE = "rest" if TRANSPORT == "http" else "jdbc"
S3A = CONFIG.get("s3a") or {}
S3A_BUCKET_PREFIX = "fs.s3a.bucket."  # per-bucket keys: Hadoop lets them win over the global ones
S3A_BUCKET_PROBE = "fs.s3a.bucket.probe"  # a global key that merely shares the prefix
# `any` (automatic storage): global real options, every bucket reaches the local storage; `notislake` (manual): per-bucket options of that bucket only.
S3A_SCOPE = CONFIG.get("s3a_scope") or "notislake"
S3_SCHEME = CONFIG.get("s3_scheme") or {}  # `sparkconf.scheme_options()`: maps `s3://` to S3A (PySpark local has no mapping)
S3A_CLOSED = CONFIG["s3a_closed"]  # `sparkconf.closed_options()`, the single source of the closed bucket config
S3A_SCHEME = "s3a://"
S3A_PROBE_TIMEOUT = 5.0  # one JVM call; with the storage down only the first probe waits (the breaker then opens), so the hooks stay under 15 s
S3A_DELETE_BUDGET = 15.0  # ONE bound for every folder delete of a cell (not per table): N dropped tables never add N waits
S3A_PAUSE = 30.0  # circuit breaker: s3a probes stay suspended this long after a failure
HTTP_TIMEOUT = 8.0
HTTP_PAUSE = 30.0
HTTP_MAX_BYTES = 32 * 1024 * 1024
HTTP_DETAIL_BYTES = 4096
GLUE_CREDENTIALS_DIR = "/run/notisbook/"  # the container tmpfs; `incontainer` points AWS_SHARED_CREDENTIALS_FILE inside it
GLUE_SECRET_RE = re.compile(r"[A-Za-z0-9_-]{8,128}")
BUCKET_RE = re.compile(r"\bs3[an]?://[^/\s'\"`)]*", re.I)
REJECTED = {
    "location_outside_mounts": "a location está fora das pastas compartilhadas com o runtime",
    "location_not_local": "a location não é uma pasta local",
    "managed_location_rejected": "a location gerenciada não tem a forma s3://notisbook-managed/<schema>/<tabela>",
    "location_not_s3": "a location s3 não é s3://<bucket>/<pasta>",
    "not_s3": "a location não é s3://<bucket>/<pasta> (s3n:// não é aceito)",
    "bad_bucket": "o nome do bucket da location não segue as regras de nome de bucket do S3",
    "too_shallow": "a location precisa ter ao menos uma pasta dentro do bucket",
    "bad_segment": "a location, o schema ou o nome da tabela tem um segmento inválido ('.', '..', vazio ou com barra)",
    "reserved_bucket": "o bucket notisbook-managed é reservado ao Notisbook; tabela externa vai em outro bucket e a gerenciada não leva location",
    "overlaps_table": "a location sobrepõe a pasta de outra tabela",
    "managed_rename": "tabela gerenciada não pode ser renomeada: a pasta fica em notisbook-managed/<schema>/<tabela>; crie a nova e copie os dados",
    "pending_cleanup": "a pasta da tabela anterior ainda aguarda exclusão por um kernel Spark/Glue; rode uma célula nele e tente de novo",
    "schema_location_not_managed": "a location do schema precisa ser s3://notisbook-managed/<schema>",
    "catalog_unreadable": "não foi possível ler o registro de tabelas para confirmar que a pasta do schema está livre; tente de novo",
    "schema_folder_in_use": "ainda há tabela de algum catálogo na pasta do schema; remova as tabelas antes",
    "namespace_case_collision": "já existe um schema que difere do nome só pela caixa de letras; o armazenamento não as distingue",
    "namespace_missing": "o schema não existe; crie-o antes com CREATE SCHEMA",
    "default_unplaced": "o schema default não pôde ser movido para o bucket reservado nesta versão do Spark; crie um schema e use-o",
    "schema_location_missing": "o schema do catálogo glue não tem location; crie-o com CREATE NAMESPACE sem LOCATION (o Notisbook completa) ou informe LOCATION 's3://notisbook-managed/<schema>'",
    "ambiguous_schema_statement": "não foi possível completar o CREATE SCHEMA com a location gerenciada; informe LOCATION 's3://notisbook-managed/<schema>' explicitamente",
    "name_in_other_catalog": "já existe uma tabela com o mesmo schema e nome no catálogo Iceberg",
    "item_limits": "o nome, o schema ou a descrição excedem os limites permitidos",
    "name_in_spark_catalog": "já existe uma tabela com o mesmo schema e nome no catálogo do Spark (spark_catalog)",
    "name_in_glue_catalog": "já existe uma tabela com o mesmo schema e nome no catálogo glue",
    "name_in_non_glue_catalog": "já existe uma tabela com o mesmo schema e nome no catálogo do Spark (spark_catalog) ou no Iceberg",
    "glue_runtime": "o runtime Glue só registra tabelas no catálogo Glue",
}
# Escrita por path (sem tabela): o texto fala em caminho, não em schema da tabela.
REJECTED_PATH = {
    "too_shallow": "o caminho precisa ter ao menos uma pasta; a raiz do bucket não recebe gravação",
    "reserved_bucket": "o bucket notisbook-managed é reservado ao Notisbook e só recebe a gravação das tabelas gerenciadas",
    "overlaps_table": "o caminho está dentro de, ou por cima de, outra tabela do catálogo",
}
ICEBERG_CATALOG = "iceberg"
GLUE_CATALOG = "glue_catalog"  # the Iceberg catalog of the Glue runtime, next to `spark_catalog` (Hive on `/glue`)
FORMAT_NAMES = ("delta", "parquet", "orc", "json", "csv", "hudi", "text", "avro", "iceberg")  # `delta.`<path>`` addresses a folder
SOURCE_PLACEHOLDER = "__notisbook_src__"
STATEMENT_RE = re.compile(r"\b(?:CREATE|REPLACE|INSERT|DROP|ALTER)\b", re.I)  # statements worth a parsePlan
TABLE_NODES = ("CreateTable", "CreateTableAsSelect", "ReplaceTable", "ReplaceTableAsSelect")
DEFAULT_DB = "default"
CATALOG = "spark_catalog"
# Cells that may change a table's schema/location without a new Delta commit (DDL words, never `.drop(`).
DEEP_RE = re.compile(
    r"\b(?:DROP\s+TABLE|ALTER\s+TABLE|REPLACE\s+TABLE|RENAME\s+TO|RECOVER\s+PARTITIONS|SET\s+LOCATION"
    r"|saveAsTable|insertInto)\b", re.I)
RENAME_RE = re.compile(r"\bRENAME\b", re.I)
# A table name in WRITE-TARGET position: after the DDL/DML keywords or inside `saveAsTable(`/`insertInto(`/`writeTo(`.
WRITE_TARGET_RE = re.compile(
    r"(?:\b(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:EXTERNAL\s+)?TABLE(?:\s+IF\s+NOT\s+EXISTS)?|REPLACE\s+TABLE"
    r"|INSERT\s+(?:INTO|OVERWRITE)(?:\s+TABLE)?|MERGE\s+INTO|DROP\s+TABLE(?:\s+IF\s+EXISTS)?|ALTER\s+TABLE|TRUNCATE\s+TABLE)\s+"
    r"|\b(?:saveAsTable|insertInto|writeTo)\s*\(\s*[\"']?)", re.I)
SHOW_CREATE_RE = re.compile(r"\bSHOW\s+CREATE\s+TABLE\b", re.I)
# A path ending in `/<table>` inside a batch write chain (`.write` + builder calls + save/parquet/...); `%s` is the escaped table name.
# Not matched, so the refusal stays (safe side): streaming (`writeStream`/`start`/`toTable`: the write happens after the cell returns, so its source proves nothing);
# builder arguments with parentheses (`.option("k", f(x))`); a path that is not the first string literal of the save call (`.save(path="...")`, `.option("path", "...").save()`).
WRITE_PATH_FMT = (r"\.write\b(?:[\s\\]*\.\s*\w+\s*\([^()]*\))*[\s\\]*\.\s*(?:save|parquet|orc|json|csv|text)\s*\("
                  r"\s*[\"'][^\"']*/%s/?[\"']")
# warn() categories that `release_written` re-arms when a cell rewrites the table. `view` (`describe_new`) and `leaving` (`LEAVE`, which
# warns as `rejected`) also fill `ignored`; `view` is not listed, so a rewrite does not repeat its warning.
REFUSAL_WARNINGS = ("format", "rejected", "conflict")
LOG_RE = re.compile(r"^(\d{20})\.json$")
HUDI_INSTANT_RE = re.compile(r"^(\d+)_(\d+)\.(?:commit|deltacommit|replacecommit)$")
HUDI_V1_INSTANT_RE = re.compile(r"^(\d+)\.(?:commit|deltacommit|replacecommit)$")
OUTDATED = "This runtime predates the persistent catalog; reinstall Spark %s from Settings › Runtimes."
MAX_ERRORS = 50
STATE = {}
BUSY = set()


def _load_locations():
    # Same source as `notislake/locations.py` (one rule set). `@dataclass` looks its module up in `sys.modules`, so it is there only while the source runs.
    module = types.ModuleType("_notisbook_locations")
    sys.modules[module.__name__] = module
    try:
        exec(__LOCATIONS_SOURCE__, module.__dict__)
    finally:
        sys.modules.pop(module.__name__, None)
    return module


LOCATIONS = _load_locations()
# Manual scope: per-bucket options of the known buckets only.
S3A_PREFIXES = tuple("fs.s3a.bucket.%s." % bucket for bucket in LOCATIONS.KNOWN_BUCKETS)
# A failed setup may leave the real credential behind.
S3A_CLEARED = ("fs.s3a.access.key", "fs.s3a.secret.key", *(prefix + name for prefix in S3A_PREFIXES for name in ("access.key", "secret.key")))


def warn(key, message):
    seen = STATE.setdefault("warned", set())
    if key in seen:
        return
    seen.add(key)
    try:
        print("Notisbook: " + message, file=sys.stderr)
    except Exception:
        pass


def short(exc):
    lines = str(exc).strip().splitlines()
    return (lines[0] if lines else type(exc).__name__)[:120]


def note_error(where, exc):
    errors = STATE.setdefault("errors", [])
    errors.append("%s: %s: %s" % (where, type(exc).__name__, exc))
    del errors[:-MAX_ERRORS]
    warn(("error", where), "catalog sync failed (%s): %s" % (where, short(exc)))


BYPASS = threading.local()
PENDING = threading.local()  # `stack`: one list of pending effects per active wrapped call of this thread


class Bypass:
    """While active, the hook's own Spark calls skip the pre-write checks (the hook never refuses itself)."""

    def __enter__(self):
        BYPASS.depth = getattr(BYPASS, "depth", 0) + 1

    def __exit__(self, *exc):
        BYPASS.depth -= 1


def guarded(where, fn, *args):
    # A hook failure must never surface in the user's cell.
    try:
        with Bypass():
            return fn(*args)
    except S3AUnavailable:
        return None  # already warned once by the breaker; the next cell retries
    except Exception as exc:
        note_error(where, exc)
        return None


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def local_path(location):
    if not location:
        return None
    if location.startswith("file:"):
        return unquote(urlparse(location).path)
    if "://" in location:
        return None
    return location if os.path.isabs(location) else None


def is_s3a(location):
    return isinstance(location, str) and LOCATIONS.canonical(location).startswith(S3A_SCHEME)


def s3_uri(location):
    """Canonical `s3a://<bucket>/<a>[/...]` of a valid location, else None."""
    try:
        return LOCATIONS.parse_location(location).uri
    except LOCATIONS.InvalidLocation:
        return None


def norm_loc(location):
    # Same form the backend's Iceberg reader returns (`Path.as_uri()`): one location format in the API.
    location = LOCATIONS.canonical(location)  # `s3://...` is registered in its internal `s3a://` form
    if is_s3a(location):
        return s3_uri(location) or location
    path = local_path(location)
    return Path(path).as_uri() if path else location


def location_problem(key, location):
    """Code of `REJECTED` when the table `key` cannot live at `location`, else None.

    Only what is decidable here: shape, reserved bucket and (http) shared folders. Overlap with other tables
    and the name repeated in Iceberg are decided by the registry (`apply_plan`, which sees both catalogs).
    """
    if is_s3a(location):
        try:
            LOCATIONS.table_destination(key[0], key[1], location, ())
        except LOCATIONS.InvalidLocation as exc:
            return exc.code
        return None
    if LOCATIONS.bucket_of(location) is not None:
        return "not_s3"
    if not ROOTS:
        return None
    path = local_path(location)
    inside = bool(path) and any(is_under(path, r) and path.rstrip("/") != r.rstrip("/") for r in ROOTS)
    return None if inside else "location_outside_mounts"


def reject_text(key, code):
    return "a tabela %s.%s não foi salva no catálogo persistente: %s." % (*key, REJECTED.get(code, code))


def is_under(location, root, fold=False):
    """True when `location` is `root` or inside it (compared with a trailing separator: `a/iceberg` is not `a/iceberg_raw`).

    `fold` ignores case (APFS); use it only to refuse more, never to allow.
    """
    loc, base = location.rstrip("/") + "/", root.rstrip("/") + "/"
    if fold:
        loc, base = loc.casefold(), base.casefold()
    return loc.startswith(base)


class S3AUnavailable(Exception):
    """s3a probes are suspended (circuit breaker open) or the call failed/timed out; callers keep the last known state."""


def s3a_trip(session):
    STATE["s3a_open_until"] = time.monotonic() + S3A_PAUSE
    # Fixed text: Hadoop messages may echo the endpoint or the key.
    warn(("s3a-down", session_key(session)), "s3:// did not answer; its tables are not checked for %d s." % S3A_PAUSE)


def s3a_call(session, fn, timeout=S3A_PROBE_TIMEOUT, bulk=False):
    """Run `fn(fs_for)` (JVM calls on the session's Hadoop FileSystem) bounded by `timeout`; raises S3AUnavailable.

    A Hadoop call to a dead endpoint retries for minutes and py4j cannot interrupt it, so it runs in a daemon
    thread that is abandoned on timeout; while that thread lives no other call of its kind starts (they would pile up).
    A probe failure opens the breaker (no probe for `S3A_PAUSE`, one warning). A `bulk` call (deleting folders) has
    its own thread slot and never opens it: a slow delete says nothing about the endpoint, and its still-running
    thread must not make the next probe look like a pile-up.
    A missing path is not a failure: `fn` reports it by its return value (`exists` is False, not an exception).
    Without a working S3A setup in the session nothing is probed: the bucket would resolve to the public AWS endpoint.
    """
    status = s3a_status(session)
    if status != "ok":
        if status != "failed":  # a failed setup already warned
            warn(("s3a-unset", session_key(session)), "S3 is not configured in this session; s3:// tables are not checked.")
        raise S3AUnavailable()
    if time.monotonic() < STATE.get("s3a_open_until", 0.0):
        raise S3AUnavailable()
    slot = "s3a_bulk" if bulk else "s3a_probe"

    def fail():
        if not bulk:
            s3a_trip(session)
        raise S3AUnavailable()

    previous = STATE.get(slot)
    if previous is not None and previous.is_alive():
        fail()
    sc = session.sparkContext
    box = {}

    def run():
        try:
            jvm, conf = sc._jvm, sc._jsc.hadoopConfiguration()

            def open_path(uri):
                path = jvm.org.apache.hadoop.fs.Path(uri)
                return path, path.getFileSystem(conf)
            box["value"] = fn(open_path)
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=run, name="notisbook-s3a-bulk" if bulk else "notisbook-s3a-probe", daemon=True)
    STATE[slot] = thread
    thread.start()
    thread.join(timeout)
    if thread.is_alive() or "error" in box:
        fail()
    STATE["s3a_open_until"] = 0.0
    return box["value"]


def retry_when_reachable(session):
    """Ask for another registry pass once the breaker reopens; pointless without a working S3A setup."""
    if s3a_status(session) == "ok":
        STATE["resync"] = True


def s3a_names(session, location, sub=""):
    """Entry names of `<location>/<sub>` in the bucket; None when the folder does not exist."""
    base = s3_uri(location) if session is not None else None
    if base is None:
        raise S3AUnavailable()
    target = base + "/" + sub if sub else base

    def listing(open_path):
        path, fs = open_path(target)
        if not fs.exists(path):
            return None
        return [status.getPath().getName() for status in fs.listStatus(path)]
    return s3a_call(session, listing)


def s3a_exists(session, location, sub=""):
    base = s3_uri(location) if session is not None else None
    if base is None:
        raise S3AUnavailable()
    target = base + "/" + sub if sub else base

    def check(open_path):
        path, fs = open_path(target)
        return bool(fs.exists(path))
    return s3a_call(session, check)


def delta_versions(location, session=None):
    if is_s3a(location):
        return [int(m.group(1)) for m in map(LOG_RE.match, s3a_names(session, location, "_delta_log") or []) if m]
    base = local_path(location)
    if not base:
        return []
    try:
        names = os.listdir(os.path.join(base, "_delta_log"))
    except OSError:
        return []
    return [int(m.group(1)) for m in map(LOG_RE.match, names) if m]


def delta_version(location, session=None):
    versions = delta_versions(location, session)
    return max(versions) if versions else None


def delta_advanced(location, version, session=None):
    if is_s3a(location):
        if version is None:
            return delta_version(location, session) is not None
        return s3a_exists(session, location, "_delta_log/%020d.json" % (version + 1))
    base = local_path(location)
    if not base:
        return False
    if version is None:
        return delta_version(location) is not None
    return os.path.exists(os.path.join(base, "_delta_log", "%020d.json" % (version + 1)))


def latest_hudi_instant(timeline, hoodie):
    """Latest completed instant from the names of `.hoodie/timeline` (None when the folder is missing) and `.hoodie`."""
    if timeline is None:
        legacy = [m.group(1) for m in map(HUDI_V1_INSTANT_RE.match, hoodie() or []) if m]
        return max(legacy, key=int) if legacy else None
    done = [m.groups() for m in map(HUDI_INSTANT_RE.match, timeline) if m]
    if not done:
        return None
    req, comp = max(done, key=lambda g: (int(g[1]), int(g[0])))
    return "%s_%s" % (req, comp)


def hudi_instant(location, session=None):
    """Marker of the latest completed Hudi instant, or None (`.requested`/`.inflight` and dotfiles never match).

    Layout v2 (`.hoodie/timeline/<req>_<comp>.<action>`): ordered by completion time, so a commit that finishes
    out of order still moves the marker; returns `<req>_<comp>`. Layout v1 (no `timeline/` folder, Hudi 0.x):
    `.hoodie/<ts>.<action>`, returns `<ts>`.
    """
    if is_s3a(location):
        return latest_hudi_instant(s3a_names(session, location, ".hoodie/timeline"),
                                   lambda: s3a_names(session, location, ".hoodie"))
    base = local_path(location)
    if not base:
        return None
    hoodie = os.path.join(base, ".hoodie")
    try:
        timeline = os.listdir(os.path.join(hoodie, "timeline"))
    except FileNotFoundError:
        timeline = None
    except OSError:
        return None

    def legacy_names():
        try:
            return os.listdir(hoodie)
        except OSError:
            return None
    return latest_hudi_instant(timeline, legacy_names)


__REGISTRY_HELPERS__


def delete_managed_s3a(session, items):
    """Delete the bucket folders of queued MANAGED tables under ONE time budget; returns `{id: error text or None}`.

    `items` is `[(id, location)]`, each a queue row the registry just rechecked (`pending_deletions`: no table uses the
    folder); here it must also have the `managed_table` shape, so never the bucket, a schema folder or a prefix of it.
    One thread deletes them in order within `S3A_DELETE_BUDGET`. When the budget runs out the thread is cancelled
    before its next folder (a table recreated with the same name must not lose its new files); only the delete already
    running can still land. Folders without a result are reported as kept; if a previous delete is still running nothing is reported (no attempt counted). Texts are fixed: Hadoop messages may echo the endpoint.
    """
    previous = STATE.get("s3a_bulk")
    if previous is not None and previous.is_alive():
        # An earlier delete is still running: nothing starts, no result is reported, so no attempt is counted.
        STATE["drain_again"] = True
        return {}
    outcome, todo, done = {}, [], {}
    for row_id, location in items:
        uri = s3_uri(location)
        if session is None or uri is None or not LOCATIONS.managed_table(uri):
            outcome[row_id] = "location is not a managed table folder"
        else:
            todo.append((row_id, uri))
    if not todo:
        return outcome

    cancelled = threading.Event()

    def remove_all(open_path):
        deadline = time.monotonic() + S3A_DELETE_BUDGET
        for row_id, uri in todo:
            if cancelled.is_set() or time.monotonic() >= deadline:
                return
            try:
                path, fs = open_path(uri)
                if fs.exists(path):
                    fs.delete(path, True)
                done[row_id] = None if not fs.exists(path) else "the bucket still lists the folder"
            except Exception:
                done[row_id] = "the delete failed; the files may remain"
    try:
        s3a_call(session, remove_all, S3A_DELETE_BUDGET, bulk=True)
    except S3AUnavailable:
        cancelled.set()
    finished = dict(done)
    for row_id, _uri in todo:
        outcome[row_id] = finished[row_id] if row_id in finished else "s3:// did not finish in time or is not configured; the files may remain"
    return outcome


def connect():
    # mode=rw: the backend creates catalog.db; a missing file must not become an empty database.
    conn = sqlite3.connect("file:%s?mode=rw" % quote(DB_PATH), uri=True, isolation_level=None, timeout=10.0)
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def read_generation(conn):
    row = conn.execute("SELECT value FROM nb_meta WHERE key = 'generation'").fetchone()
    return int(row[0]) if row else 0


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the Authorization header must never follow a redirect


# No proxy from the environment either: the token goes only to the backend.
HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)


def http_pause(seconds):
    STATE["http_pause"] = time.monotonic() + seconds


def http_detail(exc):
    """Short `detail` of a 4xx answer (text of the first validation error), cut and without the token; '' if unreadable."""
    try:
        detail = json.loads(exc.read(HTTP_DETAIL_BYTES))["detail"]
        if isinstance(detail, list):
            detail = "%s: %s" % (".".join(map(str, detail[0]["loc"])), detail[0]["msg"])
        return str(detail).replace(TOKEN, "")[:120]
    except Exception:
        return ""


def http_call(method, path, payload=None):
    """JSON call to the backend catalog API; errors carry a short generic text (never the URL or the token)."""
    if time.monotonic() < STATE.get("http_pause", 0.0):
        raise RuntimeError("catalog API unreachable (retrying shortly)")
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Authorization": "Bearer " + TOKEN, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(BASE_URL + path, data=data, method=method, headers=headers)
    try:
        with HTTP_OPENER.open(request, timeout=HTTP_TIMEOUT) as response:
            body = response.read(HTTP_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        code = exc.code
        detail = http_detail(exc) if code == 422 else ""
        exc.close()
        if code in (401, 403) or code >= 500:
            http_pause(HTTP_PAUSE if code < 500 else 5.0)
        raise RuntimeError("catalog API answered HTTP %d%s" % (code, " (%s)" % detail if detail else "")) from None
    except (urllib.error.URLError, OSError):
        http_pause(HTTP_PAUSE)
        raise RuntimeError("catalog API unreachable") from None
    if len(body) > HTTP_MAX_BYTES:
        raise RuntimeError("catalog API answer too large")
    return json.loads(body)


def current_generation():
    if TRANSPORT == "http":
        return int(http_call("GET", "/generation")["generation"])
    conn = connect()
    try:
        return read_generation(conn)
    finally:
        conn.close()


def read_registry():
    if TRANSPORT == "http":
        data = http_call("GET", "/registry")
        rows = {(t["db"], t["name"]): {k: t[k] for k in ("fmt", "loc", "type", "cols", "parts", "dv", "hi")}
                for t in data["tables"] if t["fmt"] in SUPPORTED}
        located = data.get("namespace_locations") or {}
        return int(data["generation"]), rows, {ns: located.get(ns) for ns in data["namespaces"]}
    conn = connect()
    try:
        return read_snapshot(conn)
    finally:
        conn.close()


def write_txn(fn):
    """Run `fn(conn)` in one short BEGIN IMMEDIATE; a truthy result bumps `generation`.

    No JVM call may happen inside `fn`: the writer lock is held for the transaction only.
    """
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            before = read_generation(conn)
            changed = fn(conn)
            after = before + 1 if changed else before
            if changed:
                conn.execute("UPDATE nb_meta SET value = ? WHERE key = 'generation'", (str(after),))
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()
    if changed and before == STATE.get("gen"):
        STATE["gen"] = after  # our own write, nothing of others' unseen
    return changed


def fetch_pending():
    """`[(id, location)]` of the queued folders that may still be deleted (the registry already rechecked their use)."""
    if TRANSPORT == "http":
        items = http_call("GET", "/pending-deletions").get("items") or []
        return [(int(i["id"]), str(i["loc"])) for i in items if isinstance(i, dict) and "id" in i and "loc" in i]
    out = []

    def fn(conn):
        purge_reused_deletions(conn)
        out.extend((row_id, loc) for row_id, _key, loc in pending_deletions(conn))
        return False
    write_txn(fn)
    return out


def report_deletions(outcome):
    """Tell the registry which queued folders are gone (`error` None) and which failed (one more attempt)."""
    done = [row_id for row_id, error in outcome.items() if not error]
    failed = {row_id: error for row_id, error in outcome.items() if error}
    if TRANSPORT == "http":
        http_call("POST", "/pending-deletions/result",
                  {"done": done, "failed": [{"id": row_id, "error": error} for row_id, error in failed.items()]})
        return
    # `and False` is defensive: `finish_deletions` returns None today, but a truthy result would bump `generation`,
    # and the queue is not part of the snapshot sessions reconcile.
    write_txn(lambda conn: finish_deletions(conn, done, failed) and False)


def drain_deletions(session):
    """Delete the bucket folders queued by DROPs of managed tables, then report each result.

    Idempotent: a folder already gone counts as done; a failure (storage down, timeout) keeps the row for the next cell,
    one more attempt counted. The registry drops from the queue any folder a table uses again, so a recreated table never
    loses files. Only this kernel deletes files.
    """
    items = fetch_pending()
    if not items:
        STATE["drain_again"] = False
        return
    outcome = delete_managed_s3a(session, items)
    if not outcome:
        return  # an earlier delete is still running; the rows stay as they are for the next cell
    report_deletions(outcome)
    STATE["drain_again"] = any(outcome.values())
    for row_id, error in outcome.items():
        if error:
            warn(("delete", session_key(session), row_id), "kept the files of a dropped managed table (%s); the delete is retried." % error)


def quote_ident(part):
    return "`" + part.replace("`", "``") + "`"


def ns_ident(db):
    # Always qualified: the session's current catalog may not be `spark_catalog` (`USE iceberg`).
    return CATALOG + "." + quote_ident(db)


def ident(db, name):
    return ns_ident(db) + "." + quote_ident(name)


def conf_get(session, key):
    try:
        return session.conf.get(key, None)
    except Exception:
        return None


def session_key(session):
    sc = session.sparkContext
    return "%s:%s" % (sc.applicationId, sc.startTime)


def session_alive(session):
    try:
        return session.sparkContext._jsc is not None
    except Exception:
        return False


def current_session():
    module = sys.modules.get("pyspark.sql.session")
    cls = getattr(module, "SparkSession", None)
    if cls is None:
        return None
    session = None
    try:
        session = cls.getActiveSession()
    except Exception:
        pass
    if session is None:
        session = getattr(cls, "_instantiatedSession", None)
    # Spark Connect sessions have no JVM handle and are out of scope.
    if session is None or getattr(session, "_jsparkSession", None) is None or not session_alive(session):
        return None
    return session


def list_catalog(session):
    """(databases, {(db, table): Table}, databases whose listing failed) of `spark_catalog`; temp views are skipped.

    Raises when the listing cannot be vouched for as coming from `spark_catalog`, so that no caller
    reads a missing table as a dropped one.
    """
    dbs = [row[0] for row in session.sql("SHOW NAMESPACES IN " + CATALOG).collect()]
    if DEFAULT_DB not in dbs:
        raise RuntimeError("the namespace listing does not look like the one of " + CATALOG)
    tables, failed = {}, set()
    for db in dbs:
        try:
            listed = session.catalog.listTables(ns_ident(db))
        except Exception:
            failed.add(db)
            continue
        for t in listed:
            if t.isTemporary:
                continue
            if getattr(t, "catalog", None) not in (None, CATALOG):
                raise RuntimeError("table %s.%s was listed from catalog %s" % (db, t.name, t.catalog))
            tables[(db, t.name)] = t
    return dbs, tables, failed


def read_columns(session, db, name):
    return [
        {"name": c.name, "data_type": c.dataType, "nullable": bool(c.nullable),
         "is_partition": bool(c.isPartition), "description": c.description}
        for c in session.catalog.listColumns(ident(db, name))
    ]


def table_columns(session, key, parts):
    # The table schema (latest snapshot/commit), not the catalog copy, which can lag behind other kernels' commits.
    fields = session.table(ident(*key)).schema.fields
    return [
        {"name": f.name, "data_type": f.dataType.simpleString(), "nullable": bool(f.nullable),
         "is_partition": f.name in parts, "description": (f.metadata or {}).get("comment")}
        for f in fields
    ]


def read_info(session, db, name):
    detail, seen = {}, False
    for row in session.sql("DESCRIBE TABLE EXTENDED " + ident(db, name)).collect():
        label = row[0] or ""
        if label.startswith("# Detailed Table Information"):
            seen = True
        elif seen and label:
            detail[label] = row[1]
    return {"provider": (detail.get("Provider") or "").lower(), "location": detail.get("Location"),
            "columns": read_columns(session, db, name)}


def describe_new(session, key, table):
    """Registry record for a table that appeared in the session; None (with a warning) when unsupported."""
    skey = session_key(session)
    label = "%s.%s" % key
    if table.tableType == "VIEW":
        warn(("view", skey, key), "persistent view %s is not saved in the persistent catalog." % label)
        return None
    info = read_info(session, *key)
    if info["provider"] not in SUPPORTED:
        warn(("format", skey, key), "table %s uses format '%s'; it is not saved in the persistent catalog." % (label, info["provider"]))
        return None
    loc = norm_loc(info["location"])
    problem = location_problem(key, loc)
    if problem:
        warn(("rejected", skey, key), reject_text(key, problem))
        return None
    fmt = info["provider"]
    parts = [c["name"] for c in info["columns"] if c["is_partition"]]
    # MANAGED only in the table's own folder of the reserved bucket; Spark calls EXTERNAL-by-path tables MANAGED
    # or not depending on who registered them, so the session type is kept apart (`spark_managed`, never sent).
    if is_s3a(loc):
        typ = "MANAGED" if own_managed(key, loc) else "EXTERNAL"
    else:
        typ = "EXTERNAL" if table.tableType == "MANAGED" else table.tableType
    return {"fmt": fmt, "loc": loc, "type": typ, "spark_managed": table.tableType == "MANAGED",
            "cols": info["columns"], "parts": parts,
            "dv": delta_version(loc, session) if fmt == "delta" else None,
            "hi": hudi_instant(loc, session) if fmt == "hudi" else None, "description": table.description}


def s3a_reachable(session, location):
    """True when the bucket answers; the Spark reads that follow (schema, `DESCRIBE`) have no timeout of their own."""
    try:
        s3a_exists(session, location)
    except S3AUnavailable:
        return False
    return True


def with_table_schemas(namespaces, rows):
    """`{schema: location}` of the registered schemas plus those only known through a table (location None)."""
    merged = dict(namespaces)
    for key in rows:
        merged.setdefault(key[0], None)
    return merged


def schema_sql_location(ns, recorded):
    """The `LOCATION` a registry schema is created with: the recorded one when it is the managed form, else the managed form."""
    if recorded and LOCATIONS.schema_location_matches(ns, recorded):
        return LOCATIONS.canonical(recorded).rstrip("/")
    return LOCATIONS.schema_location(ns)


def make_schema_folders(session, wanted):
    """Create the bucket folders of `wanted` (`[(ns, uri)]`) in one bounded s3a call; False when the bucket is unreachable.

    `CREATE DATABASE` makes its folder with an unbounded Hadoop call, so the bounded one runs first.
    """
    def make(open_path):
        for _ns, uri in wanted:
            path, fs = open_path(uri)
            fs.mkdirs(path)
    try:
        s3a_call(session, make)
    except S3AUnavailable:
        retry_when_reachable(session)
        return False
    return True


def hydrate(session, skey, rows, namespaces, listing=None):
    """Create in the session the registry schemas and tables it lacks; returns the registry keys it skipped.

    `namespaces` is `{schema: recorded location or None}`; a schema is created with its LOCATION in the reserved bucket.
    """
    known = STATE.setdefault("known", {}).setdefault(skey, {})
    known_dbs = STATE.setdefault("known_dbs", {}).setdefault(skey, set())
    dbs, current, _ = listing or list_catalog(session)
    for ns in sorted(set(namespaces) - {DEFAULT_DB}):
        if ns not in dbs:
            try:
                uri = schema_sql_location(ns, namespaces[ns])
                if not make_schema_folders(session, [(ns, uri)]):
                    continue
                session.sql("CREATE DATABASE IF NOT EXISTS %s LOCATION '%s'" % (ns_ident(ns), uri))
            except Exception:
                continue
        known_dbs.add(ns)
    skipped, refresh = [], []
    for key, row in sorted(rows.items()):
        if key in known or key in current:
            continue
        path = local_path(row["loc"])
        if path is not None and not os.path.exists(path):
            skipped.append(key)
            continue
        if is_s3a(row["loc"]):
            try:
                present = s3a_exists(session, row["loc"])
            except S3AUnavailable:
                retry_when_reachable(session)  # not a final verdict (and no second warning)
                continue
            if not present:
                skipped.append(key)
                continue
        try:
            session.catalog.createTable(ident(*key), path=path or row["loc"], source=row["fmt"])
            if row["parts"] and row["fmt"] == "parquet":
                session.sql("ALTER TABLE %s RECOVER PARTITIONS" % ident(*key))
        except Exception:
            skipped.append(key)
            continue
        known[key] = {**row, "sess_managed": False}
        refresh.append(key)
    if skipped:
        names = ", ".join("%s.%s" % k for k in skipped[:3]) + (", ..." if len(skipped) > 3 else "")
        warn(("skipped", skey, tuple(skipped)), "could not load %d catalog table(s) (missing path or unavailable format): %s" % (len(skipped), names))
    return refresh


def refresh_hydrated(session, skey, keys):
    """Update registry schemas that drifted from the real table (Delta by log version, Hudi by instant, Parquet by schema)."""
    known = STATE["known"][skey]
    changes, leaving = [], []
    for key in keys:
        change = refresh_table(session, key, known[key], deep=known[key]["fmt"] == "parquet")
        if change == LEAVE:
            leaving.append(key)
        elif change:
            changes.append((key, change))
    if changes or leaving:
        STATE.setdefault("ignored", {}).setdefault(skey, set()).update(leaving)
        apply_changes(skey, [], changes, [], leaving, set(), set(), keep_files=set(leaving))


def set_iceberg_token(session):
    """Put the runtime token of the `iceberg` (REST) catalog in the session conf, not in the spark-submit argv (visible in `ps`).

    Spark only reads `spark.sql.catalog.iceberg.*` when it loads the catalog, on first use.
    """
    if TRANSPORT == "http" and TOKEN:
        guarded("iceberg-token", session.conf.set, "spark.sql.catalog.iceberg.token", TOKEN)


def s3a_status(session=None):
    """`off` without `s3a` in the config, else `pending`, `ok` or `failed` for the session's SparkContext."""
    if not S3A:
        return "off"
    session = session or current_session()
    if session is None:
        return "pending"
    return STATE.get("s3a_status", {}).get(session_key(session), "pending")


def clear_bucket_options(hadoop_conf):
    """Unset every `fs.s3a.bucket.<name>.*` key of the Hadoop conf (the global `fs.s3a.bucket.probe` stays).

    A per-bucket key beats the global one, so a leftover (spark-defaults, a failed setup) would divert its bucket.
    """
    entries = hadoop_conf.iterator()
    stale = []
    while entries.hasNext():
        key = str(entries.next().getKey())
        if key.startswith(S3A_BUCKET_PREFIX) and key != S3A_BUCKET_PROBE:
            stale.append(key)
    for key in stale:
        hadoop_conf.unset(key)


def close_s3a_bucket(session):
    """Point every bucket at a dead loopback endpoint without credentials.

    A session without a working S3A setup would otherwise resolve a bucket to the public AWS endpoint
    with the default credential chain; here it fails closed (connection refused). Per-bucket keys are
    unset first: they would win over the closed global ones.
    """
    hadoop_conf = session.sparkContext._jsc.hadoopConfiguration()
    clear_bucket_options(hadoop_conf)
    for key, value in S3A_CLOSED.items():
        hadoop_conf.set(key, value)
    for key in S3A_CLEARED:
        hadoop_conf.set(key, "")
    renew_s3a_fs(session, hadoop_conf)


def bucket_roots(buckets):
    return [scheme + bucket + "/" for bucket in buckets for scheme in (S3A_SCHEME, "s3://")]


def renew_s3a_fs(session, hadoop_conf):
    """Replace the cached FileSystems of every known bucket (`s3a` and `s3`) by ones built from `hadoop_conf` and keep a reference to them.

    `FileSystem.get` returns one cached instance per scheme+authority+user whatever the conf of the caller, so the
    first one created wins: the old one (made before the credential) is closed, the new one is created now and held
    in STATE, and a later clone of the SparkSession without the credential finds it in the cache instead of filling it.
    Hadoop has no public listing of its cache: the buckets are the known ones plus those `check_bucket` prepared.
    """
    jvm = session.sparkContext._jvm
    skey = session_key(session)
    for key, value in S3_SCHEME.items():
        hadoop_conf.set(key, value)
    buckets = [*LOCATIONS.KNOWN_BUCKETS, *sorted(STATE.get("s3a_buckets", {}).get(skey, ()))]
    held = []
    for root in bucket_roots(buckets):  # Hadoop caches `s3` and `s3a` apart: both need the new credentials
        uri = jvm.java.net.URI.create(root)
        jvm.org.apache.hadoop.fs.FileSystem.get(uri, hadoop_conf).close()
        held.append(jvm.org.apache.hadoop.fs.FileSystem.get(uri, hadoop_conf))
    STATE.setdefault("s3a_fs", {})[skey] = held


def prepare_bucket_fs(session, bucket):
    """`any` scope: build the FileSystems of `bucket` from the real Hadoop conf before Spark creates them from a session conf.

    Once per session and bucket, only after a working setup. `bucket.probe=0` keeps it local (no request to the storage), so a
    missing bucket fails later with the storage's own error. A failure here is not the user's: the access goes on and reports it.
    """
    skey = session_key(session)
    seen = STATE.setdefault("s3a_buckets", {}).setdefault(skey, set())
    if bucket in seen or bucket in LOCATIONS.KNOWN_BUCKETS or s3a_status(session) != "ok":
        return
    seen.add(bucket)
    try:
        jvm = session.sparkContext._jvm
        hadoop_conf = session.sparkContext._jsc.hadoopConfiguration()
        held = STATE.setdefault("s3a_fs", {}).setdefault(skey, [])
        for root in bucket_roots([bucket]):
            held.append(jvm.org.apache.hadoop.fs.FileSystem.get(jvm.java.net.URI.create(root), hadoop_conf))
    except Exception:
        warn(("s3a-prepare", skey, bucket), "S3 access to a bucket could not be prepared; the access will report the error.")


def set_s3a(session):
    """Write the S3A options in the Hadoop conf, once per SparkContext.

    Scope `notislake`: `fs.s3a.bucket.<known bucket>.*` only. Scope `any`: global `fs.s3a.*` (plus `fs.s3a.bucket.probe`),
    after unsetting every per-bucket key. Runs after the original `getOrCreate`: through the builder `.config()` the secret
    would become a `--conf` of the spark-submit argv (visible in `ps`). The cached FileSystems are renewed
    and kept (`renew_s3a_fs`) so the new credentials apply. The warning is fixed text: Hadoop messages may echo the key.
    Without `s3a` in the config, or when the setup fails, the buckets are closed (`close_s3a_bucket`).
    """
    skey = session_key(session)
    done = STATE.setdefault("s3a_done", set())
    if skey in done:
        return
    done.add(skey)
    if not S3A:
        close_s3a_bucket(session)
        return
    status = "ok"
    try:
        if not all(s3a_key_allowed(key) for key in S3A):
            raise ValueError("unexpected S3A key")
        sc = session.sparkContext
        hadoop_conf = sc._jsc.hadoopConfiguration()
        if S3A_SCOPE == "any":
            clear_bucket_options(hadoop_conf)
        for key, value in S3A.items():
            hadoop_conf.set(key, str(value))
        renew_s3a_fs(session, hadoop_conf)
    except Exception as exc:
        status = "failed"
        STATE.setdefault("errors", []).append("s3a: %s" % type(exc).__name__)
        del STATE["errors"][:-MAX_ERRORS]
        warn(("s3a", skey), "S3 setup failed; S3 access may be unavailable in this session.")
        try:
            close_s3a_bucket(session)
        except Exception:  # the status already blocks every probe of the hook
            pass
    STATE.setdefault("s3a_status", {})[skey] = status


def s3a_key_allowed(key):
    """`any`: global `fs.s3a.*` (never a per-bucket key, but `fs.s3a.bucket.probe`); `notislake`: only the known buckets' keys."""
    if S3A_SCOPE == "any":
        return key == S3A_BUCKET_PROBE or (key.startswith("fs.s3a.") and not key.startswith(S3A_BUCKET_PREFIX))
    return key.startswith(S3A_PREFIXES)


def namespace_location(session, ns):
    rows = session.sql("DESCRIBE NAMESPACE EXTENDED " + ns_ident(ns)).collect()
    return next((r[1] for r in rows if str(r[0]).lower() == "location"), None)


def ensure_default_location(session, skey):
    """Point the built-in `default` schema of `spark_catalog` at `s3a://notisbook-managed/default`, every session.

    The session catalog is in memory, so the location is reapplied with `ALTER NAMESPACE ... SET LOCATION` at each
    attach. It is only metadata (no bucket call). Where Spark refuses it (v1 catalog without support) the outcome is
    recorded and `check_table` refuses a managed table in `default` with a pointer to `CREATE SCHEMA`.
    """
    target = LOCATIONS.schema_location(DEFAULT_DB)
    placed = STATE.setdefault("default_placed", {})
    if LOCATIONS.schema_location_matches(DEFAULT_DB, namespace_location(session, DEFAULT_DB) or ""):
        placed[skey] = True
        return
    try:
        session.sql("ALTER NAMESPACE %s SET LOCATION '%s'" % (ns_ident(DEFAULT_DB), target))
    except Exception as exc:
        note_error("default-location", exc)
    ok = LOCATIONS.schema_location_matches(DEFAULT_DB, namespace_location(session, DEFAULT_DB) or "")
    placed[skey] = ok
    if not ok:
        warn(("default", skey), "o schema default não pôde ser movido para s3://notisbook-managed/default; tabelas gerenciadas em default serão recusadas.")


def quiet_spark_logs(session):
    """Set the SparkContext log level to ERROR once per context (applicationId:startTime), so a later user `sc.setLogLevel` sticks."""
    skey = session_key(session)
    done = STATE.setdefault("log_level_done", set())
    if skey in done:
        return
    done.add(skey)  # before the call: a failing setLogLevel is not retried on every getOrCreate
    session.sparkContext.setLogLevel("ERROR")


def write_glue_credentials():
    """Write the Glue endpoint credential (access key = session id, secret = runtime token) to the 0600 file that
    `incontainer` named in AWS_SHARED_CREDENTIALS_FILE, inside the container tmpfs.

    The JVM and boto3 read it when they build their Glue client, so the secret never reaches `ps` or the spark-submit
    argv. Every kernel start runs this with its own token, which replaces the previous file.
    """
    path = os.environ.get("AWS_SHARED_CREDENTIALS_FILE", "")
    if not (GLUE and TOKEN and path.startswith(GLUE_CREDENTIALS_DIR) and ".." not in path):
        raise ValueError("glue credentials file not configured")
    access_key = str(GLUE.get("access_key"))
    if not (GLUE_SECRET_RE.fullmatch(access_key) and GLUE_SECRET_RE.fullmatch(TOKEN)):
        raise ValueError("glue credential has an unexpected format")
    tmp = "%s.%d.tmp" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("[default]\naws_access_key_id = %s\naws_secret_access_key = %s\n" % (access_key, TOKEN))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def attach(session):
    if getattr(session, "_jsparkSession", None) is None:
        return
    guarded("log_level", quiet_spark_logs, session)
    # Sessions made by `SparkSession(sc)` or `newSession()` never pass through getOrCreate.
    # Credential first: the FileSystem that Spark builds later must already find the bucket configured.
    guarded("s3a", set_s3a, session)
    hive = conf_get(session, "spark.sql.catalogImplementation") == "hive"
    glue = bool(GLUE) and hive
    if not glue:
        set_iceberg_token(session)
    skey = session_key(session)
    if skey in STATE.setdefault("attached", set()) or skey in STATE.setdefault("off", set()):
        return
    if glue:
        # The Glue runtime's catalog is the backend's `/glue` through the Hive client: the hook only guards buckets and destinations.
        STATE.setdefault("glue_mode", set()).add(skey)
        STATE["attached"].add(skey)
        return
    if hive:
        STATE["off"].add(skey)
        warn(("hive", skey), "Hive support is active; the persistent catalog is off for this session.")
        return
    if conf_get(session, "spark.sql.catalog.iceberg") and conf_get(session, "spark.sql.catalog.iceberg.type") != ICEBERG_TYPE:
        warn(("outdated", skey), OUTDATED % session.version)
    guarded("default-location", ensure_default_location, session, skey)
    gen, rows, namespaces = read_registry()
    refresh = hydrate(session, skey, rows, with_table_schemas(namespaces, rows))
    STATE["gen"] = None if STATE.pop("resync", False) else gen
    STATE["attached"].add(skey)
    guarded("refresh", refresh_hydrated, session, skey, refresh)


def db_folder_is_empty(session, ns):
    """True when the session's folder for the database is missing or empty; any doubt (non-local, error) is False."""
    try:
        rows = session.sql("DESCRIBE NAMESPACE EXTENDED " + ns_ident(ns)).collect()
    except Exception:
        return False
    loc = next((r[1] for r in rows if str(r[0]).lower() == "location"), None)
    path = local_path(loc)
    if not path:
        return False
    if not os.path.isdir(path):
        return not os.path.lexists(path)
    try:
        return not os.listdir(path)
    except OSError:
        return False


def drop_removed_db(session, ns, session_dbs, known_dbs, tombstones):
    """Apply, in the session, a namespace removed from the registry without ever deleting files.

    The Spark DROP DATABASE removes the folder recursively (EXTERNAL data included), so it only runs on an
    empty folder; otherwise the namespace is tombstoned: the session keeps it and the sync stops reconsidering it.
    """
    if ns not in session_dbs:
        known_dbs.discard(ns)
        return
    if not db_folder_is_empty(session, ns):
        tombstones.add(ns)
        return
    try:
        session.sql("DROP DATABASE IF EXISTS " + ns_ident(ns))
    except Exception:
        # Without a tombstone the sync would repeat the DROP (and its failure) on every cell.
        tombstones.add(ns)
        return
    known_dbs.discard(ns)


def files_exist(session, location):
    """True when the table's files exist (local folder, or s3a objects); an unreachable bucket counts as existing, so nothing is dropped blindly."""
    if is_s3a(location):
        try:
            return s3a_exists(session, location)
        except S3AUnavailable:
            retry_when_reachable(session)
            return True
    path = local_path(location)
    return bool(path and os.path.exists(path))


def sync_registry(session, skey):
    """Before a cell: bring in what other kernels registered or dropped since the last look."""
    if current_generation() == STATE.get("gen"):
        return
    gen, rows, namespaces = read_registry()
    # Without a reliable spark_catalog listing nothing is dropped or hydrated in this cell.
    listing = list_catalog(session)
    known = STATE["known"].setdefault(skey, {})
    for key, rec in list(known.items()):
        if key in rows:
            continue
        # A table this session created as MANAGED would take its files with it on DROP: keep it while they exist.
        if not (rec.get("sess_managed") and files_exist(session, rec["loc"])):
            try:
                session.sql("DROP TABLE IF EXISTS " + ident(*key))
            except Exception:
                pass
            known.pop(key)
    all_ns = with_table_schemas(namespaces, rows)
    known_dbs = STATE.setdefault("known_dbs", {}).setdefault(skey, set())
    tombstones = STATE.setdefault("tombstones", {}).setdefault(skey, set())
    tombstones &= known_dbs - set(all_ns)
    for ns in sorted(known_dbs - set(all_ns) - tombstones):
        drop_removed_db(session, ns, listing[0], known_dbs, tombstones)
    refresh = hydrate(session, skey, rows, all_ns, listing)
    STATE["gen"] = None if STATE.pop("resync", False) else gen
    guarded("refresh", refresh_hydrated, session, skey, refresh)


LEAVE = "leave"


def refresh_table(session, key, rec, deep):
    """Changed fields of a known table, None, or LEAVE. `deep` rereads location/format/schema from Spark.

    LEAVE: the location moved to a place `location_problem` refuses; the caller
    unregisters the table (warned once) so no session rehydrates the old path. While s3a probes are
    suspended the table keeps its last known state (None).
    """
    try:
        if deep and is_s3a(rec["loc"]) and not s3a_reachable(session, rec["loc"]):
            return None
        return probe_table(session, key, rec, deep)
    except S3AUnavailable:
        return None


def probe_table(session, key, rec, deep):
    fmt, loc, cols, parts, dv = rec["fmt"], rec["loc"], rec["cols"], rec["parts"], rec["dv"]
    hi = rec.get("hi")  # absent in records carried over from a hook version that predates Hudi
    if deep:
        info = read_info(session, *key)
        if info["provider"] in SUPPORTED:
            fmt, loc, cols = info["provider"], norm_loc(info["location"]), info["columns"]
            parts = [c["name"] for c in cols if c["is_partition"]]
    if fmt == "delta" and (deep or delta_advanced(loc, dv, session)):
        cols = table_columns(session, key, parts)
        dv = delta_version(loc, session)
    cur = hudi_instant(loc, session) if fmt == "hudi" else None  # read before the schema: a commit in between is seen next time
    if fmt == "hudi" and (deep or cur != hi):
        cols = table_columns(session, key, parts)
        hi = cur
    new = {"fmt": fmt, "loc": loc, "cols": cols, "parts": parts, "dv": dv, "hi": hi}
    if loc != rec["loc"]:
        problem = location_problem(key, loc)
        if problem:
            warn(("rejected", session_key(session), key), reject_text(key, problem))
            return LEAVE
    return None if all(new[f] == rec.get(f) for f in new) else new


def match_renames(vanished, appeared, known, raw_cell):
    """Triples (old, new, info): same location, or a unique same-format/schema pair (managed folder moved by RENAME).

    The format/schema fallback applies only when the cell has a `RENAME`: `DROP a` + `CREATE b` is not a rename.
    """
    pairs = []
    renamed_cell = bool(raw_cell and RENAME_RE.search(raw_cell))
    for old in list(vanished):
        rec = known[old]
        cands = [n for n, info in appeared.items() if info["loc"] == rec["loc"]]
        if not cands and renamed_cell:
            same = [n for n, info in appeared.items() if (info["fmt"], info["cols"]) == (rec["fmt"], rec["cols"])]
            peers = [o for o in vanished if (known[o]["fmt"], known[o]["cols"]) == (rec["fmt"], rec["cols"])]
            cands = same if len(same) == 1 and len(peers) == 1 else []
        if len(cands) == 1:
            pairs.append((old, cands[0], appeared.pop(cands[0])))
            vanished.remove(old)
    return pairs


def wire_info(info):
    return {k: info[k] for k in ("fmt", "loc", "cols", "parts", "dv", "hi")}


def wire_deletions(raw):
    """Keep only the `(key, loc)` removals the backend authorized with a well-formed key and a MANAGED-shaped s3a `loc`."""
    out = []
    for item in raw if isinstance(raw, list) else ():
        if not isinstance(item, dict):
            continue
        key, loc = item.get("key"), item.get("loc")
        if (isinstance(key, (list, tuple)) and len(key) == 2 and all(isinstance(p, str) for p in key)
                and isinstance(loc, str) and LOCATIONS.managed_table(loc)):
            out.append((tuple(key), loc))
    return out


def commit_http(plan):
    """POST the plan; the backend decides types and deletes MANAGED files, and answers in the shape `apply_plan` returns."""
    body = {
        "created": [{"db": k[0], "name": k[1], "type": i["type"], "description": i.get("description"), **wire_info(i)}
                    for k, i in plan["created"]],
        "updated": [{"db": k[0], "name": k[1], "expected_loc": loc, **wire_info(c)} for k, loc, _t, c in plan["updated"]],
        "renamed": [{"old_db": o[0], "old_name": o[1], "new_db": n[0], "new_name": n[1], "expected_loc": loc,
                     **wire_info(i)} for o, n, loc, i in plan["renamed"]],
        "dropped": [{"db": k[0], "name": k[1], "expected_loc": loc} for k, loc in plan["dropped"]],
        "unregistered": [{"db": k[0], "name": k[1], "expected_loc": loc} for k, loc in plan.get("unregistered", ())],
        "new_dbs": sorted(plan["new_dbs"]),
        "gone_dbs": sorted(plan["gone_dbs"]),
    }
    reply = http_call("POST", "/plan", body)
    changes = {k: c for k, _l, _t, c in plan["updated"]}
    infos = {(o, n): i for o, n, _l, i in plan["renamed"]}
    out = {"changed": bool(reply["changed"]), "deletions": wire_deletions(reply.get("deletions", [])),
           "adopted": [tuple(k) for k in reply["adopted"]],
           "conflicts": [tuple(k) for k in reply["conflicts"]],
           "dropped_ok": [tuple(k) for k in reply["dropped_ok"]],
           "files_kept": [tuple(k) for k in reply.get("files_kept", [])],
           "rejected": [(tuple(r["key"]), str(r["reason"])) for r in reply.get("rejected", [])],
           "updated_ok": [(tuple(u["key"]), {**changes[tuple(u["key"])], "type": u["type"]})
                          for u in reply["updated_ok"] if tuple(u["key"]) in changes],
           "renamed_ok": [(tuple(r["old"]), tuple(r["new"]), infos[(tuple(r["old"]), tuple(r["new"]))])
                          for r in reply["renamed_ok"] if (tuple(r["old"]), tuple(r["new"])) in infos]}
    if out["changed"] and reply["generation_before"] == STATE.get("gen"):
        STATE["gen"] = reply["generation"]  # our own write, nothing of others' unseen
    return out


def commit_plan(plan, stamp):
    if TRANSPORT == "http":
        return commit_http(plan)
    result = {}

    def fn(conn):
        result.update(apply_plan(conn, plan, stamp, own_managed, destination=LOCATIONS.table_destination,
                                 schema_location=lambda ns: LOCATIONS.schema_location(ns, "s3")))
        return result["changed"]

    write_txn(fn)
    return result


def apply_changes(skey, created, updated, renamed, dropped, new_dbs, gone_dbs, keep_files=frozenset()):
    """Write the plan in one transaction, then update `known`, delete files and warn.

    `keep_files`: dropped keys that only leave the registry (the table still exists); sent as `unregistered`, so no transport deletes their files.
    The folders of dropped MANAGED tables are queued by the registry (`apply_plan`); `drain_deletions` removes them.
    """
    known = STATE["known"][skey]
    known_dbs = STATE.setdefault("known_dbs", {}).setdefault(skey, set())
    ignored = STATE.setdefault("ignored", {}).setdefault(skey, set())
    plan = {
        "created": created,
        "updated": [(key, known[key]["loc"], known[key]["type"], change) for key, change in updated],
        "renamed": [(old, new, known[old]["loc"], info) for old, new, info in renamed],
        "dropped": [(key, known[key]["loc"]) for key in dropped if key not in keep_files],
        "unregistered": [(key, known[key]["loc"]) for key in dropped if key in keep_files],
        "new_dbs": new_dbs,
        "gone_dbs": gone_dbs,
    }
    result = commit_plan(plan, now())
    for key, info in created:
        if key in result["adopted"]:
            # `spark_managed`: Spark's own view, since only a session-created MANAGED table loses files on DROP.
            known[key] = {**info, "sess_managed": info.get("spark_managed", info["type"] == "MANAGED")}
    for key, reason in result.get("rejected", ()):
        ignored.add(key)
        warn(("rejected", skey, key), reject_text(key, reason))
    for key in result["conflicts"]:
        ignored.add(key)
        warn(("conflict", skey, key), "table %s.%s already exists in the persistent catalog with a different location; it was not saved." % key)
    for key, change in result["updated_ok"]:
        known[key].update(change)
    for old, new, info in result["renamed_ok"]:
        rec = known.pop(old)
        known[new] = {**rec, **{f: info[f] for f in ("fmt", "loc", "cols", "parts", "dv", "hi")}}
        if LOCATIONS.bucket_of(info["loc"]) is not None:  # same condition as `derived_type` in `apply_plan`
            known[new]["type"] = "MANAGED" if own_managed(new, info["loc"]) else "EXTERNAL"
        elif rec["type"] == "MANAGED" and info["loc"] != rec["loc"]:
            known[new]["type"] = "EXTERNAL"
    for key in result["dropped_ok"]:
        known.pop(key, None)
    known_dbs |= set(new_dbs)
    known_dbs -= set(gone_dbs)
    if result["deletions"]:
        STATE["drain_again"] = True  # the folders are queued; `drain_deletions` removes them after this cell
    for key in result.get("files_kept", ()):
        warn(("delete", skey, key), "kept the files of dropped table %s.%s (another table (spark, iceberg or glue) uses that folder, or it is not the table's own managed folder)." % key)


def own_managed(key, location):
    """`location` is the reserved-bucket folder of table `key`; no local path is.

    `is_own_managed` canonicalizes `s3://` to `s3a://` like the backend, so both sides decide the same.
    """
    return LOCATIONS.is_own_managed(key[0], key[1], location)


def deep_keys(raw_cell, known):
    """Tables to reread from Spark after a DDL cell: those it names, or all of them when it names none."""
    if not raw_cell or not DEEP_RE.search(raw_cell):
        return set()
    return cited_keys(raw_cell, known) or set(known)


def cited_keys(raw_cell, keys):
    """Keys whose table name appears as a whole word in the cell source (case-insensitive)."""
    if not raw_cell:
        return set()
    return {key for key in keys if re.search(r"\b%s\b" % re.escape(key[1]), raw_cell, re.I)}


def written_keys(raw_cell, keys):
    """Keys a cell writes to: the table name sits in target position (`INSERT INTO db.t`, `saveAsTable("t")`) or ends a path written with `.write...save("<path>/t")`; sources do not count."""
    raw_cell = SHOW_CREATE_RE.sub("", raw_cell or "")  # `SHOW CREATE TABLE t` only reads
    written = set()
    for key in keys:
        db, table = (re.escape(part) for part in key)
        name = r"(?:(?:`?\w+`?\.)?`?%s`?\.)?`?%s`?(?![\w`])" % (db, table)
        if re.search(WRITE_TARGET_RE.pattern + name, raw_cell, re.I) or re.search(
                WRITE_PATH_FMT % table, raw_cell, re.I):
            written.add(key)
    return written


def release_written(skey, ignored, raw_cell):
    """Forget the refusal of the ignored tables a cell writes to, so they are judged again and a persisting refusal warns again.

    A cell that only reads a refused table (including as the source of a write to another) keeps the refusal:
    no new check, no repeated warning, no plan resent.
    """
    if not raw_cell or not ignored:
        return
    written = written_keys(raw_cell, ignored)
    warned = STATE.setdefault("warned", set())
    for key in written:
        for category in REFUSAL_WARNINGS:
            warned.discard((category, skey, key))
    ignored -= written


def confirm_vanished(session, skey, candidates):
    """Keys of `candidates` that Spark itself reports as nonexistent; a failed check keeps the table."""
    confirmed = []
    for key in candidates:
        try:
            if not session.catalog.tableExists(ident(*key)):
                confirmed.append(key)
            else:
                warn(("listing", skey, key), "table %s.%s is missing from the listing but still exists; it was kept." % key)
        except Exception as exc:
            warn(("unconfirmed", skey, key), "kept dropped-looking table %s.%s (could not confirm: %s)." % (*key, short(exc)))
    return confirmed


def reconcile(session, raw_cell):
    skey = session_key(session)
    known = STATE.get("known", {}).get(skey)
    if known is None or not session_alive(session):
        return
    ignored = STATE.setdefault("ignored", {}).setdefault(skey, set())
    known_dbs = STATE.setdefault("known_dbs", {}).setdefault(skey, set())
    dbs, current, failed = list_catalog(session)
    ignored &= set(current)
    release_written(skey, ignored, raw_cell)  # a rewritten table may now be acceptable
    deep = deep_keys(raw_cell, known)
    created, updated, leaving = {}, [], []
    for key, table in current.items():
        if key in known:
            if key in ignored:  # the backend rejected its last change; do not resend it every cell
                continue
            change = refresh_table(session, key, known[key], key in deep)
            if change == LEAVE:
                leaving.append(key)
            elif change:
                updated.append((key, change))
        elif key not in ignored:
            try:
                info = describe_new(session, key, table)
            except S3AUnavailable:
                continue  # undecided, not rejected: seen again in the next cell
            if info is None:
                ignored.add(key)
            else:
                created[key] = info
    # Tables of a database whose listing failed are unknown, never dropped.
    vanished = confirm_vanished(session, skey, [k for k in known if k not in current and k[0] not in failed])
    ignored.update(leaving)
    renamed = match_renames(vanished, created, known, raw_cell)
    tombstones = STATE.setdefault("tombstones", {}).setdefault(skey, set())
    tombstones &= set(dbs)
    new_dbs = {d for d in dbs if d != DEFAULT_DB and d not in known_dbs and d not in tombstones}
    gone_dbs = {d for d in known_dbs if d not in dbs and d not in failed}
    plan = (list(created.items()), updated, renamed, vanished + leaving, new_dbs, gone_dbs)
    if any(plan):
        apply_changes(skey, *plan, keep_files=set(leaving))


class Refused(ValueError):
    """Destination refused before anything was written; `str(exc)` is the pt-BR text the user sees."""


def refuse_text(what, code, path=False):
    reason = (REJECTED_PATH.get(code) if path else None) or REJECTED.get(code, code)
    return "Notisbook recusou %s antes de qualquer escrita (nada foi alterado): %s." % (what[:120], reason)


def check_bucket(location):
    """Refuse a bucket before anything is read or written; nothing was touched yet.

    Scope `notislake` (manual): an s3/s3a/s3n bucket outside `LOCATIONS.KNOWN_BUCKETS`. Scope `any`: only a name that
    breaks `LOCATIONS.valid_bucket_name`; a valid one gets its FileSystem prepared and a missing one fails in the storage.
    """
    if S3A_SCOPE != "any":
        bucket = LOCATIONS.unknown_bucket(location)
        if bucket is not None:
            raise Refused("Notisbook recusou o acesso ao bucket '%s' antes de qualquer leitura ou gravação (nada foi alterado): "
                          "só os buckets %s estão disponíveis neste runtime." % (bucket[:63], ", ".join(LOCATIONS.known_buckets())))
        return
    bucket = LOCATIONS.bucket_of(location)
    if bucket is None:
        return
    if not LOCATIONS.valid_bucket_name(bucket):
        raise Refused("Notisbook recusou o acesso ao bucket '%s' antes de qualquer leitura ou gravação (nada foi alterado): "
                      "o nome não segue as regras de nome de bucket do S3." % bucket[:63])
    session = current_session()
    if session is not None:
        prepare_bucket_fs(session, bucket)


def check_buckets(*values):
    """`check_bucket` over each string among `values` and inside the lists/tuples among them (a path argument is either)."""
    for value in values:
        for item in value if isinstance(value, (list, tuple)) else (value,):
            check_bucket(item)


def split_name(text):
    """Parts of a dotted identifier (backticks quote a part); None when `text` is not one."""
    if not isinstance(text, str):
        return None
    text, parts, cur, quoted, i = text.strip(), [], [], False, 0
    while i < len(text):
        ch = text[i]
        if quoted and ch == "`" and text[i + 1:i + 2] == "`":
            cur.append(ch)
            i += 1
        elif ch == "`":
            quoted = not quoted
        elif ch == "." and not quoted:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    parts.append("".join(cur).strip())
    return None if quoted or not all(parts) else parts


def glue_mode(session):
    """True for a session attached in glue mode (Hive catalog on the backend's `/glue`)."""
    try:
        return session_key(session) in STATE.get("glue_mode", ())
    except Exception:
        return False


def catalog_registered(session, name):
    return name.lower() == CATALOG or bool(conf_get(session, "spark.sql.catalog." + name.lower()))


def current_catalog(session):
    try:
        return session.catalog.currentCatalog().lower()
    except Exception:
        return None


def path_of_ident(parts):
    """The folder of a path identifier such as delta.`s3a://...`, else None."""
    if len(parts) == 2 and parts[0].lower() in FORMAT_NAMES and "/" in parts[1]:
        return parts[1]
    return None


def named_catalog(session, first):
    """True when the first part of a name is a catalog (`iceberg` counts even before its conf is read)."""
    return first.lower() == ICEBERG_CATALOG or catalog_registered(session, first)


def resolve_table(session, parts):
    """(catalog, schema, table) of a table name as Spark resolves it; None for paths, other catalogs or any doubt.

    In `iceberg` the namespace may be nested: the schema is then the dotted join (`foo.bar`), which no layer
    matches, so the destination rules refuse it. `spark_catalog` has no nested namespace.
    """
    parts = list(parts)
    if not parts or path_of_ident(parts):
        return None
    if len(parts) == 1:
        catalog = current_catalog(session)
        schema, table = session.catalog.currentDatabase(), parts[0]
    elif len(parts) == 2 and catalog_registered(session, parts[0]):
        return None  # catalog.table, no namespace to decide on
    elif len(parts) >= 3 and named_catalog(session, parts[0]):
        catalog, schema, table = parts[0].lower(), ".".join(parts[1:-1]), parts[-1]
    else:
        catalog, schema, table = current_catalog(session), ".".join(parts[:-1]), parts[-1]
    if catalog == CATALOG or (catalog == GLUE_CATALOG and glue_mode(session)):
        # spark_catalog folds case and Glue stores lowercase names; the destination rules compare exact case
        return None if "." in schema else (catalog, schema.lower(), table.lower())
    return (catalog, schema, table) if catalog == ICEBERG_CATALOG else None


def resolve_namespace(session, parts):
    """(catalog, namespace) of a namespace in `spark_catalog` or the Glue runtime's `glue_catalog` (one level), or `iceberg` (nested as a dotted join), else None."""
    parts = list(parts)
    if len(parts) >= 2 and catalog_registered(session, parts[0]):
        catalog, ns = parts[0].lower(), ".".join(parts[1:])
    elif parts:
        catalog, ns = current_catalog(session), ".".join(parts)
    else:
        return None
    if catalog == CATALOG or (catalog == GLUE_CATALOG and glue_mode(session)):
        return None if "." in ns else (catalog, ns.lower())  # same folding as resolve_table
    return (catalog, ns) if catalog == ICEBERG_CATALOG else None


def has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def iceberg_rows(conn):
    """[((namespace, table), folder or None)] of the JDBC catalog `iceberg` (folder = parent of `metadata/`)."""
    if not has_table(conn, "iceberg_tables"):
        return []
    out = []
    for ns, name, meta in conn.execute(
            "SELECT table_namespace, table_name, metadata_location FROM iceberg_tables WHERE catalog_name = 'iceberg'"):
        out.append(((ns, name), (iceberg_folder(meta) if meta else None) or None))
    return out


def iceberg_namespaces(conn):
    """Namespaces of `iceberg`: the ones with properties plus those only known through a table."""
    names = set()
    if has_table(conn, "iceberg_namespace_properties"):
        names |= {r[0] for r in conn.execute("SELECT namespace FROM iceberg_namespace_properties WHERE catalog_name = 'iceberg'")}
    if has_table(conn, "iceberg_tables"):
        names |= {r[0] for r in conn.execute("SELECT table_namespace FROM iceberg_tables WHERE catalog_name = 'iceberg'")}
    return names


def glue_rows(conn):
    """[((database, table), canonical s3a location or None)] of the `glue` catalog; empty before the backend created its tables."""
    if not has_table(conn, "glue_tables"):
        return []
    return [((db, name), loc or None) for db, name, loc in conn.execute("SELECT database_name, name, location FROM glue_tables")]


def read_known():
    """Tables of the three catalogs, schemas and queued folders.

    `{"spark": {(db, t): loc}, "iceberg": {(ns, t): loc or None}, "glue": {(db, t): loc or None}, "ns": {catalog: {schema}},
    "pending": [folder]}`; table keys in lower case, schemas as stored.
    """
    if TRANSPORT == "http":
        data = http_call("GET", "/registry")
        spark = [((t["db"], t["name"]), t.get("loc")) for t in data["tables"]]
        lake = [((t["db"], t["name"]), t.get("loc")) for t in data.get("iceberg") or ()]
        glue = [((t["db"], t["name"]), t.get("loc")) for t in data.get("glue") or ()]
        names = {"spark": set(data["namespaces"]), "iceberg": set(data.get("iceberg_namespaces") or ()),
                 "glue": set(data.get("glue_namespaces") or ())}
        pending = list(data.get("pending") or ())
    else:
        conn = connect()
        try:
            spark = [(key, row["loc"]) for key, row in read_snapshot(conn)[1].items()]
            lake = iceberg_rows(conn)
            glue = glue_rows(conn)
            names = {"spark": set(read_snapshot(conn)[2]), "iceberg": iceberg_namespaces(conn),
                     "glue": {r[0] for r in conn.execute("SELECT name FROM glue_databases")} if has_table(conn, "glue_databases") else set()}
            pending = ([r[0] for r in conn.execute("SELECT location FROM nb_pending_deletions")]
                       if has_table(conn, "nb_pending_deletions") else [])
        finally:
            conn.close()
    view = {name: {(k[0].lower(), k[1].lower()): loc for k, loc in items}
            for name, items in (("spark", spark), ("iceberg", lake), ("glue", glue))}
    view["ns"] = {**names, "spark": names["spark"] | {k[0] for k, _loc in spark}}
    view["pending"] = pending
    return view


def known_view(session):
    """`read_known` minus the tables this cell dropped plus what it already created; None when the registry is unreadable."""
    try:
        view = read_known()
    except Exception:
        warn(("known", session_key(session)), "não foi possível ler o catálogo persistente; sobreposição entre tabelas e nome repetido só serão checados depois da gravação.")
        return None
    skey = session_key(session)
    for catalog, key in list(STATE.get("dropped", {}).get(skey, ())):
        view[{CATALOG: "spark", GLUE_CATALOG: "glue"}.get(catalog, "iceberg")].pop(key, None)  # o registro só muda no post_run_cell
    for (catalog, key), loc in list(STATE.get("intent", {}).get(skey, {}).items()):
        view[{CATALOG: "spark", GLUE_CATALOG: "glue"}.get(catalog, "iceberg")][key] = loc
    return view


def lake_locations(view, skip=None):
    """Folders of every known table of the catalogs, except the one named `skip` = (catalog, key)."""
    if view is None:
        return []
    return [loc for name in ("spark", "iceberg", "glue") for key, loc in view[name].items()
            if loc and skip != ({"spark": CATALOG, "glue": GLUE_CATALOG}.get(name, ICEBERG_CATALOG), key)]


def pending_locations(view):
    """Folders still queued for deletion; a table cannot be created over them."""
    return [] if view is None else list(view["pending"])


def add_pending(entry):
    """Queue an effect on the innermost wrapped call of this thread; outside one there is nothing to commit."""
    stack = getattr(PENDING, "stack", None)
    if stack:
        stack[-1].append(entry)


def check_table(session, catalog, schema, table, location):
    """Raise Refused when creating `schema.table` (location None: the managed folder) breaks the destination rules.

    The same name in the other catalog is refused for any location. An explicit location never points into the
    reserved bucket, may not overlap another table and may not sit on a folder with a pending deletion; a managed
    table lands in `s3a://notisbook-managed/<schema>/<table>`. `iceberg` never gets an implicit namespace (the JdbcCatalog
    would create one). Local paths are left to Spark. A table already registered keeps its own folder.
    """
    key, label = (schema.lower(), table.lower()), "criar a tabela %s.%s" % (schema, table)
    check_bucket(location)
    if glue_mode(session):
        return check_glue_table(session, schema, table, location, label, catalog=catalog)
    location = LOCATIONS.canonical(location)
    if location is not None and LOCATIONS.targets_managed(location):
        raise Refused(refuse_text(label, "reserved_bucket"))
    view = known_view(session)
    mine, other = ("spark", "iceberg") if catalog == CATALOG else ("iceberg", "spark")
    if view is not None and key not in view[mine] and key in view[other]:
        raise Refused(refuse_text(label, "name_in_other_catalog" if catalog == CATALOG else "name_in_spark_catalog"))
    if view is not None and key in view["glue"]:
        raise Refused(refuse_text(label, "name_in_glue_catalog"))
    if catalog == ICEBERG_CATALOG and view is not None and not iceberg_namespace_known(view, schema):
        raise Refused(refuse_text(label, "namespace_missing"))
    if catalog == CATALOG and location is None and schema.lower() == DEFAULT_DB and STATE.get("default_placed", {}).get(session_key(session)) is False:
        raise Refused(refuse_text(label, "default_unplaced"))
    if location is not None and LOCATIONS.bucket_of(location) is None:
        return
    if location is None and view is not None and key in view[mine]:
        return  # a write to a registered table (append, IF NOT EXISTS, replace) keeps its folder: no destination to compute nor to record
    try:
        effective = LOCATIONS.table_destination(schema, table, location, lake_locations(view, (catalog, key)), None, pending_locations(view))
    except LOCATIONS.InvalidLocation as exc:
        raise Refused(refuse_text(label, exc.code)) from None
    add_pending((session_key(session), "intent", catalog, key, effective))


def iceberg_namespace_known(view, schema):
    """`schema` (exact case) is an `iceberg` namespace or the parent of one."""
    names = view["ns"]["iceberg"]
    return schema in names or any(name.startswith(schema + ".") for name in names)


def note_drop(session, parts):
    """DROP TABLE: once it succeeds, the table leaves this cell's view of the destinations and, if managed, is queued for deletion.

    The Docker `iceberg` REST catalog queues in the backend. The local JDBC catalog is queued here from the registry
    folder; `glue_catalog` from the Location Spark reports BEFORE the drop (the table is gone afterwards).
    """
    target = resolve_table(session, parts)
    if target is None:
        return
    catalog, schema, table = target
    skey = session_key(session)
    add_pending((skey, "drop", catalog, (schema, table), None))
    folder = None
    if catalog == ICEBERG_CATALOG and TRANSPORT != "http":
        view = known_view(session)
        folder = None if view is None else view["iceberg"].get((schema.lower(), table.lower()))
    elif catalog == GLUE_CATALOG and glue_mode(session):
        folder = glue_table_location(session, schema, table)
    if folder and LOCATIONS.managed_table(folder) and s3_uri(folder) == LOCATIONS.managed_location(schema, table):
        add_pending((skey, "enqueue", catalog, (schema, table), s3_uri(folder)))


def glue_table_location(session, schema, table):
    """Location of a `glue_catalog` table as `s3a://` (Spark may report `s3://`), or None; the hook's own query, so it skips the checks."""
    try:
        with Bypass():
            rows = session.sql("DESCRIBE TABLE EXTENDED %s.%s.%s" % (GLUE_CATALOG, quote_ident(schema), quote_ident(table))).collect()
    except Exception:
        return None
    value = next((r[1] for r in rows if str(r[0]).lower() == "location"), None)
    return s3_uri(value) if value else None


def commit_pending(pending):
    """Make the effects of a statement that returned without error visible to the next checks of the cell."""
    for skey, kind, catalog, key, loc in pending:
        intent = STATE.setdefault("intent", {}).setdefault(skey, {})
        if kind == "drop":
            STATE.setdefault("dropped", {}).setdefault(skey, set()).add((catalog, key))
            intent.pop((catalog, key), None)
        elif kind == "enqueue":
            guarded("enqueue", enqueue_managed_drop, catalog, key, loc)
        else:
            intent[(catalog, key)] = loc


def enqueue_managed_drop(catalog, key, loc):
    """Queue the folder of a managed table whose DROP just succeeded (local JDBC and `glue_catalog`); the drain checks the use again."""
    if TRANSPORT == "http":
        http_call("POST", "/pending-deletions", {"catalog": catalog, "db": key[0], "name": key[1], "loc": loc})
    else:
        # `and False`: same as in `report_deletions`; `enqueue_deletion` returns True when it enqueues, which would bump `generation`.
        write_txn(lambda conn: enqueue_deletion(conn, catalog, key, loc, now()) and False)
    STATE["drain_again"] = True


def check_path(session, path):
    """Raise Refused for a path write that the path rules forbid: the reserved bucket and what overlaps a table (the own folder of a Spark table is allowed; an Iceberg folder is only an overlap, `metadata/` lives in it).

    In glue mode the folder of a `glue` table is a table's own folder too; elsewhere a glue folder is only an overlap.
    """
    if not isinstance(path, str):
        return
    check_bucket(path)
    path = LOCATIONS.canonical(path)
    if LOCATIONS.bucket_of(path) is None:
        return
    view = known_view(session)
    own = None
    if view is not None:
        wanted = s3_uri(path)
        owned = [*view["spark"].values(), *(view["glue"].values() if glue_mode(session) else ())]
        own = next((loc for loc in owned if wanted and s3_uri(loc or "") == wanted), None)
    try:
        LOCATIONS.check_path_write(path, lake_locations(view), own)
    except LOCATIONS.InvalidLocation as exc:
        raise Refused(refuse_text("gravar em %s" % path, exc.code, path=True)) from None


def glue_session():
    """The attached session when the glue write checks apply (Docker Glue runtime, not the hook's own calls), else None."""
    session = current_session() if GLUE else None
    return session if checks_on(session) else None


def glue_namespace_has_location(session, schema):
    """False only when `glue_catalog.<schema>` was read and reports no location; None when it could not be read (hook's own query)."""
    try:
        with Bypass():
            rows = session.sql("DESCRIBE NAMESPACE EXTENDED %s.%s" % (GLUE_CATALOG, quote_ident(schema))).collect()
    except Exception:
        return None
    return any(str(r[0]).lower() == "location" and r[1] for r in rows)


def check_glue_table(session, schema, table, location, label, missing_ok=False, catalog=None):
    """Raise Refused before `schema.table` is written in the glue catalog when its name or destination is invalid.

    Spark writes the files before `CreateTable` reaches the endpoint, so a name used by another catalog or a destination
    the endpoint would refuse (reserved bucket, folder of another table, pending deletion) is refused here, with nothing written. A table already in `glue` keeps its own folder. `missing_ok` leaves a
    missing table to Glue, which fails the write itself. A new managed `glue_catalog` table in a database without
    LocationUri is refused too: Iceberg would write under `<warehouse>/<schema>.db`, which the endpoint refuses afterwards.
    One registry read, no call to the glue endpoint.
    """
    view = known_view(session)
    if view is None:
        return
    key = (schema.lower(), table.lower())
    if key in view["spark"] or key in view["iceberg"]:
        raise Refused(refuse_text(label, "name_in_non_glue_catalog"))
    if location is None and (key in view["glue"] or missing_ok):
        return
    if location is None and catalog == GLUE_CATALOG and glue_namespace_has_location(session, schema) is False:
        raise Refused(refuse_text(label, "schema_location_missing"))
    try:
        LOCATIONS.table_destination(schema, table, LOCATIONS.canonical(location), lake_locations(view), view["glue"].get(key), pending_locations(view))
    except LOCATIONS.InvalidLocation as exc:
        raise Refused(refuse_text(label, exc.code)) from None


def check_glue_write(session, database, table, location):
    """A Glue job write to `database.table`; `location` None means the table's own folder."""
    check_glue_table(session, database, table, location if isinstance(location, str) else None,
                     "gravar na tabela %s.%s do catálogo glue" % (database, table), missing_ok=True)


def before_glue_catalog_write(context, args, kwargs):
    """`write_dynamic_frame_from_catalog` / `write_data_frame_from_catalog`: the table is named by the call."""
    session = glue_session()
    if session is None:
        return
    database = arg_of(args, kwargs, 1, "database")
    database = kwargs.get("name_space") if database is None else database
    table = arg_of(args, kwargs, 2, "table_name")
    if isinstance(database, str) and isinstance(table, str):
        check_glue_write(session, database, table, None)


def before_glue_sink_write(sink, args, kwargs):
    """`DataSink.writeFrame` / `writeDataFrame` of a sink made by `getSink`: its `path`, and its table when `setCatalogInfo` named one.

    Sinks of the catalog methods carry no record: their context method was already checked.
    """
    session = glue_session()
    record = sink.__dict__.get("_notisbook")
    if session is None or not record or not record.get("glue_sink"):
        return
    path = record["opts"].get("path")
    path = path if isinstance(path, str) else None
    check_bucket(path)
    if record.get("catalog"):
        check_glue_write(session, *record["catalog"], path)
    elif path is not None:
        check_path(session, path)


def record_sink(sink, args, kwargs):
    record = record_of(sink)
    record["glue_sink"] = True
    record["opts"].update({str(k).lower(): v for k, v in kwargs.items()})


def record_catalog_info(sink, args, kwargs):
    database, table = arg_of(args, kwargs, 0, "catalogDatabase"), arg_of(args, kwargs, 1, "catalogTableName")
    if isinstance(database, str) and isinstance(table, str):
        record_of(sink)["catalog"] = (database, table)


def check_namespace(kind, session, parts, location=None):
    """Schema rules: its LOCATION is always `s3a://notisbook-managed/<schema>`; a schema whose folder holds tables is not dropped.

    Creating a schema that differs from another one only by case is refused (the bucket folder would be shared).
    Dropping a `spark_catalog` schema deletes its folder, so it is refused while any catalog has a table in it.
    """
    check_bucket(location)
    target = resolve_namespace(session, parts)
    if target is None:
        return
    catalog, ns = target
    label = {"drop": "remover o schema", "create": "criar o schema", "set": "mudar a location do schema"}[kind] + " " + ns[:60]
    if kind == "drop":
        if catalog == CATALOG:
            check_schema_folder_free(session, ns, label)
        return
    if location is not None and not LOCATIONS.schema_location_matches(ns, location):
        raise Refused(refuse_text(label, "schema_location_not_managed"))
    if kind == "create":
        check_case_collision(session, catalog, ns, label)


def check_schema_folder_free(session, ns, label):
    """Refuse the drop while a table sits in the schema folder; fail closed, since Spark deletes that folder recursively."""
    view = known_view(session)
    if view is None:
        raise Refused(refuse_text(label, "catalog_unreadable"))
    try:
        folder = LOCATIONS.schema_location(ns)
    except LOCATIONS.InvalidLocation:
        return
    if any(LOCATIONS.within(loc, folder) for loc in lake_locations(view)):
        raise Refused(refuse_text(label, "schema_folder_in_use"))


def check_case_collision(session, catalog, ns, label):
    """Refuse a schema that matches an existing one of any catalog only by case (`Foo` next to `foo`)."""
    view = known_view(session)
    if view is None:
        return
    name = ns  # already folded by resolve_namespace for spark_catalog/glue_catalog; iceberg keeps exact case
    for names in view["ns"].values():
        if any(other != name and other.casefold() == name.casefold() for other in names):
            raise Refused(refuse_text(label, "namespace_case_collision"))


def rewrite_create_namespace(session, args, kwargs, plan):
    """For a `CREATE SCHEMA/NAMESPACE` of `spark_catalog` (or `glue_catalog` in the Glue runtime) without LOCATION: the call arguments completed with the managed one, else None.

    The clause goes at the end of the raw statement (the grammar takes the clauses in any order) and the result is
    parsed again: it must be the same `CreateNamespace` with exactly the managed LOCATION, otherwise the statement is
    refused as ambiguous (a trailing comment, say) instead of being guessed at.
    """
    items = [plan.productElement(i) for i in range(plan.productArity())]
    named = {}
    for item in items:
        named.setdefault(jtype(item), item)
    target = resolve_namespace(session, jseq(named["UnresolvedNamespace"].multipartIdentifier()))
    if target is None or target[0] not in (CATALOG, GLUE_CATALOG) or jopt(items[2].get("location")) is not None:
        return None
    ns = target[1].lower()
    label = "criar o schema " + ns[:60]
    try:
        wanted = LOCATIONS.schema_location(ns)
    except LOCATIONS.InvalidLocation as exc:
        raise Refused(refuse_text(label, exc.code)) from None
    raw = args[0] if args else kwargs.get("sqlQuery")
    text = raw.rstrip().rstrip(";").rstrip() + " LOCATION '%s'" % wanted
    new_args, new_kwargs = ((text, *args[1:]), kwargs) if args else (args, {**kwargs, "sqlQuery": text})
    try:
        again = session._jsparkSession.sessionState().sqlParser().parsePlan(sql_text(new_args, new_kwargs))
        found = [again.productElement(i) for i in range(again.productArity())]
        done = jtype(again) == "CreateNamespace" and jopt(found[2].get("location")) == wanted
    except Exception:
        done = False
    if not done:
        raise Refused(refuse_text(label, "ambiguous_schema_statement"))
    return new_args, new_kwargs


def check_table_location(session, parts, location):
    """ALTER TABLE ... SET LOCATION: an explicit destination must pass the same rules as a new table."""
    check_bucket(location)
    location = LOCATIONS.canonical(location)
    target = resolve_table(session, parts)
    if target is None or LOCATIONS.bucket_of(location) is None:
        return
    catalog, schema, table = target
    label = "mudar a location de %s.%s" % (schema, table)
    if LOCATIONS.targets_managed(location):
        raise Refused(refuse_text(label, "reserved_bucket"))
    view = known_view(session)
    try:
        LOCATIONS.table_destination(schema, table, location, lake_locations(view, (catalog, (schema.lower(), table.lower()))), None, pending_locations(view))
    except LOCATIONS.InvalidLocation as exc:
        raise Refused(refuse_text(label, exc.code)) from None


def check_rename(session, parts, new_name):
    """ALTER TABLE ... RENAME TO on `iceberg`: a managed table is refused; for an external one the folder stays, so the new name must be free elsewhere.

    Local `iceberg` (JDBC) writes `catalog.db` directly, with no REST in between. A `spark_catalog` rename is left
    to `apply_plan` (the session catalog does not move a table across schemas).
    """
    target = resolve_table(session, parts)
    if target is None or target[0] != ICEBERG_CATALOG or not new_name:
        return
    view = known_view(session)
    old_key = (target[1].lower(), target[2].lower())
    if view is None or old_key not in view["iceberg"]:
        return
    new_schema, new_table = ".".join(new_name[:-1]) or target[1], new_name[-1]  # a bare name stays in the table's namespace
    label = "renomear a tabela %s.%s" % (target[1], target[2])
    current = view["iceberg"][old_key]
    if current and LOCATIONS.targets_managed(current):  # a pasta `<schema>/<tabela>` não acompanha o nome: ficaria órfã
        raise Refused(refuse_text(label, "managed_rename"))
    if (new_schema.lower(), new_table.lower()) in view["spark"]:
        raise Refused(refuse_text(label, "name_in_spark_catalog"))
    if (new_schema.lower(), new_table.lower()) in view["glue"]:
        raise Refused(refuse_text(label, "name_in_glue_catalog"))
    if current and not LOCATIONS.targets_managed(current) and LOCATIONS.bucket_of(current) is not None:
        try:
            LOCATIONS.table_destination(new_schema, new_table, current, lake_locations(view, (ICEBERG_CATALOG, old_key)))
        except LOCATIONS.InvalidLocation as exc:
            raise Refused(refuse_text(label, exc.code)) from None


def table_statement(session, parts, location):
    path = path_of_ident(parts)
    if path:
        check_path(session, path)
        return
    target = resolve_table(session, parts)
    if target is not None:
        check_table(session, *target, location)


def jtype(obj):
    getter = getattr(obj, "getClass", None)  # py4j objects only; str/bool/None have no such attribute
    return getter().getSimpleName() if callable(getter) else type(obj).__name__


def jseq(seq):
    return [seq.apply(i) for i in range(seq.size())]


def jopt(opt):
    return opt.get() if opt.isDefined() else None


def identifier_parts(tid):
    """Parts of a catalyst TableIdentifier (catalog, database, table), skipping the absent ones."""
    return [str(v) for v in (jopt(tid.catalog()), jopt(tid.database()), tid.table()) if v is not None]


def check_plan(session, plan, args=(), kwargs=None):
    """Run the destination rules on the parsed statement (node shapes verified on Spark 3.5.4 and 3.5.9).

    Returns the call arguments `(args, kwargs)` rewritten by `rewrite_create_namespace`, else None.
    """
    kind = jtype(plan)
    items = [plan.productElement(i) for i in range(plan.productArity())]
    named = {}
    for item in items:
        named.setdefault(jtype(item), item)
    if kind in TABLE_NODES:
        ident, spec = named.get("UnresolvedIdentifier"), named.get("UnresolvedTableSpec")
        if ident is not None and spec is not None:
            table_statement(session, jseq(ident.nameParts()), jopt(spec.location()))
    elif kind == "CreateTableLikeCommand":
        storage = named.get("CatalogStorageFormat")
        location = jopt(storage.locationUri()) if storage is not None else None
        table_statement(session, identifier_parts(items[0]), None if location is None else str(location))
    elif kind == "InsertIntoStatement":
        relation = named.get("UnresolvedRelation")
        path = path_of_ident(jseq(relation.multipartIdentifier())) if relation is not None else None
        if path:
            check_path(session, path)
    elif kind == "InsertIntoDir":
        location = jopt(named["CatalogStorageFormat"].locationUri())
        if location is not None:
            check_path(session, str(location))
    elif kind == "CreateNamespace":
        parts = jseq(named["UnresolvedNamespace"].multipartIdentifier())
        try:
            rewritten = rewrite_create_namespace(session, args, kwargs or {}, plan)
            check_namespace("create", session, parts, None if rewritten else jopt(items[2].get("location")))
        except Refused:
            raise
        except Exception:
            # `precheck` lets unexpected errors through; without the rewrite the schema would be born in the local warehouse.
            raise Refused(refuse_text("criar o schema", "ambiguous_schema_statement")) from None
        return rewritten
    elif glue_mode(session) and kind != "DropTable":
        return None  # drops of schemas, renames and locations of existing tables are the endpoint's to refuse
    elif kind == "RenameTable" and items[2] is False and "UnresolvedTableOrView" in named:
        check_rename(session, jseq(named["UnresolvedTableOrView"].multipartIdentifier()), jseq(items[1]))
    elif kind == "DropTable" and "UnresolvedIdentifier" in named:
        note_drop(session, jseq(named["UnresolvedIdentifier"].nameParts()))
    elif kind == "DropNamespace":
        try:
            check_namespace("drop", session, jseq(named["UnresolvedNamespace"].multipartIdentifier()))
        except Refused:
            raise
        except Exception:
            # `precheck` lets unexpected errors through; a schema drop must not, because Spark deletes the folder.
            raise Refused(refuse_text("remover o schema", "catalog_unreadable")) from None
    elif kind == "SetNamespaceLocation":
        check_namespace("set", session, jseq(named["UnresolvedNamespace"].multipartIdentifier()), items[1])
    elif kind == "SetTableLocation":
        check_table_location(session, jseq(named["UnresolvedTable"].multipartIdentifier()), next(i for i in items if isinstance(i, str)))
    return None


def checks_on(session):
    """The checks apply to an attached session, never to the hook's own calls."""
    if session is None or getattr(BYPASS, "depth", 0):
        return False
    try:
        skey = session_key(session)
    except Exception:
        return False
    return skey in STATE.get("attached", ()) and skey not in STATE.get("off", ())


def precheck(fn, *args):
    """Run a check; only `Refused` reaches the user. Any other failure lets the call go on (post-write validation still runs).

    Fail-safe on purpose: a statement the parser or the introspection cannot read must not be blocked
    in an opaque way; only a destination proven invalid is refused.
    """
    try:
        return fn(*args)
    except Refused:
        raise
    except Exception as exc:
        errors = STATE.setdefault("errors", [])
        errors.append("precheck %s: %s" % (fn.__name__, type(exc).__name__))
        del errors[:-MAX_ERRORS]
        warn(("precheck", fn.__name__), "a checagem prévia do destino não pôde ser feita; a gravação segue e a validação posterior continua valendo.")
        return None


def sql_text(args, kwargs):
    """Text for `parsePlan` only (the call keeps its own arguments); a DataFrame/other argument stands in as a fixed
    identifier because the destination checked never depends on the source."""
    text = args[0] if args else kwargs.get("sqlQuery")
    if not isinstance(text, str):
        return None
    fields = {k: v if isinstance(v, (str, int, float)) else SOURCE_PLACEHOLDER
              for k, v in kwargs.items() if k not in ("sqlQuery", "args")}
    if fields:
        try:
            text = text.format(**fields)
        except (KeyError, IndexError, ValueError):
            return None
    return text


def before_sql(session, args, kwargs):
    """Checks of a `SparkSession.sql` call; returns the rewritten `(args, kwargs)` for a `CREATE SCHEMA`, else None."""
    text = sql_text(args, kwargs)
    if text is None or not checks_on(session):
        return None
    check_buckets(*(match.group(0) for match in BUCKET_RE.finditer(text)))  # reads and writes alike: any statement
    if not STATEMENT_RE.search(text):
        return None
    try:
        plan = session._jsparkSession.sessionState().sqlParser().parsePlan(text)
    except Exception:
        return None  # Spark reports its own syntax error
    return check_plan(session, plan, args, kwargs)


def writer_session(writer):
    session = getattr(writer, "_spark", None) or current_session()
    return session if checks_on(session) else None


def record_of(obj):
    return obj.__dict__.setdefault("_notisbook", {"opts": {}, "props": {}})


def arg_of(args, kwargs, index, name):
    return args[index] if len(args) > index else kwargs.get(name)


def before_path_write(writer, args, kwargs):
    session = writer_session(writer)
    if session is None:
        return
    path = arg_of(args, kwargs, 0, "path")
    check_path(session, path if path is not None else record_of(writer)["opts"].get("path"))


def before_save_as_table(writer, args, kwargs):
    session = writer_session(writer)
    parts = split_name(arg_of(args, kwargs, 0, "name")) if session is not None else None
    target = resolve_table(session, parts) if parts else None
    if target is not None:
        path = kwargs.get("path", record_of(writer)["opts"].get("path"))
        check_table(session, *target, None if path is None else str(path))


def before_create_v2(writer, args, kwargs):
    session = writer_session(writer)
    rec = record_of(writer)
    parts = split_name(rec.get("table")) if session is not None else None
    target = resolve_table(session, parts) if parts else None
    if target is None:
        return
    # Spike (Spark 3.5.9 and Glue 3.5.4): both Delta and Iceberg honour only `option("path")` and
    # `tableProperty("location")`; `option("location")` and `tableProperty("path")` are ignored in silence.
    locations = [v for v in (rec["opts"].get("path"), rec["props"].get("location")) if v is not None]
    for location in locations or [None]:
        check_table(session, *target, str(location) if location is not None else None)


def before_create_table(catalog, args, kwargs):
    session = getattr(catalog, "_sparkSession", None) or current_session()
    parts = split_name(arg_of(args, kwargs, 0, "tableName")) if checks_on(session) else None
    target = resolve_table(session, parts) if parts else None
    if target is not None:
        path = arg_of(args, kwargs, 1, "path")
        path = kwargs.get("path", path) if path is None else path
        check_table(session, *target, None if path is None else str(path))


def before_read(reader, args, kwargs):
    """DataFrameReader `load`/`parquet`/`json`/`csv`/`orc`/`text`: every s3 path of the call and of `option("path")` must be in a known bucket."""
    if writer_session(reader) is not None:
        check_buckets(*args, *kwargs.values(), *record_of(reader)["opts"].values())


def before_context_read(context, args, kwargs):
    """SparkContext file readers (`textFile`, `wholeTextFiles`, ...): the first argument is the path."""
    if checks_on(current_session()):
        check_buckets(*args, *kwargs.values())


def before_glue_source(context, args, kwargs):
    """`GlueContext.getSource` (what `create_dynamic_frame.from_options` calls): `path`/`paths` arrive as options."""
    if glue_session() is not None:
        check_buckets(*args, *kwargs.values())


def wrap_checked(original, before):
    @functools.wraps(original)
    def method(self, *args, **kwargs):
        pending = []
        try:
            stack = PENDING.stack = getattr(PENDING, "stack", None) or []
            stack.append(pending)  # per thread and per call: a nested wrapped call gets its own list
        except Exception:
            stack = None
        try:
            rewritten = precheck(before, self, args, kwargs)
        finally:
            if stack:
                stack.pop()
        if isinstance(rewritten, tuple) and len(rewritten) == 2:
            args, kwargs = rewritten  # a statement the hook completed (CREATE SCHEMA with its managed LOCATION)
        result = original(self, *args, **kwargs)
        guarded("commit_pending", commit_pending, pending)  # only a statement that returned without error counts for the next checks
        return result
    method._notisbook_original = original
    return method


def wrap_recorded(original, record):
    @functools.wraps(original)
    def method(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        try:
            record(self, args, kwargs)
        except Exception:
            pass  # a missed record only means a missed pre-check
        return result
    method._notisbook_original = original
    return method


def wrap_returned(original, record):
    @functools.wraps(original)
    def method(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        try:
            record(result, args, kwargs)
        except Exception:
            pass  # a missed record only means a missed pre-check
        return result
    method._notisbook_original = original
    return method


def record_option(writer, args, kwargs):
    record_of(writer)["opts"][str(arg_of(args, kwargs, 0, "key")).lower()] = arg_of(args, kwargs, 1, "value")


def record_options(writer, args, kwargs):
    record_of(writer)["opts"].update({str(k).lower(): v for k, v in kwargs.items()})


def record_property(writer, args, kwargs):
    record_of(writer)["props"][str(arg_of(args, kwargs, 0, "property")).lower()] = arg_of(args, kwargs, 1, "value")


def record_table(writer, args, kwargs):
    record_of(writer)["table"] = arg_of(args, kwargs, 1, "table")


def intercepts():
    """`{class name: [(method, wrapper factory)]}`: where each pre-write check hangs."""
    def checked(before):
        return lambda original: wrap_checked(original, before)

    def recorded(record):
        return lambda original: wrap_recorded(original, record)

    def returned(record):
        return lambda original: wrap_returned(original, record)

    writer = [("option", recorded(record_option)), ("options", recorded(record_options)),
              ("save", checked(before_path_write)), ("saveAsTable", checked(before_save_as_table))]
    writer += [(name, checked(before_path_write)) for name in ("parquet", "json", "csv", "orc", "text")]
    reader = [("option", recorded(record_option)), ("options", recorded(record_options))]
    reader += [(name, checked(before_read)) for name in ("load", "parquet", "json", "csv", "orc", "text")]
    context = [(name, checked(before_context_read))
               for name in ("textFile", "wholeTextFiles", "binaryFiles", "binaryRecords", "sequenceFile", "hadoopFile", "newAPIHadoopFile")]
    specs = {
        "DataFrameReader": reader,
        "SparkContext": context,
        "DataFrameWriter": writer,
        "DataFrameWriterV2": [("__init__", recorded(record_table)),
                              ("option", recorded(record_option)), ("options", recorded(record_options)),
                              ("tableProperty", recorded(record_property))]
                             + [(name, checked(before_create_v2)) for name in ("create", "createOrReplace", "replace")],
        "Catalog": [("createTable", checked(before_create_table))],
        "SparkSession": [("sql", checked(before_sql))],
    }
    if GLUE:
        catalog_write = checked(before_glue_catalog_write)
        specs["GlueContext"] = [("getSource", checked(before_glue_source)), ("getSink", returned(record_sink)), ("write_dynamic_frame_from_catalog", catalog_write),
                                ("write_data_frame_from_catalog", catalog_write)]
        specs["DataSink"] = [("setCatalogInfo", recorded(record_catalog_info)),
                             ("writeFrame", checked(before_glue_sink_write)), ("writeDataFrame", checked(before_glue_sink_write))]
    return specs


def unwrap(func):
    while hasattr(func, "_notisbook_original"):
        func = func._notisbook_original
    return func


def wrap_get_or_create(original):
    @functools.wraps(original)
    def get_or_create(self):
        session = original(self)
        guarded("getOrCreate", attach, session)
        return session
    get_or_create._notisbook_original = original
    return get_or_create


def wrap_stop(original):
    @functools.wraps(original)
    def stop(self):
        def before_stop():
            if getattr(self, "_jsparkSession", None) is not None:
                reconcile(self, None)
                STATE.get("attached", set()).discard(session_key(self))
                STATE.get("glue_mode", set()).discard(session_key(self))
                STATE.get("s3a_done", set()).discard(session_key(self))
                for table in ("known", "known_dbs", "ignored", "tombstones", "s3a_status", "s3a_fs", "default_placed", "intent", "dropped"):
                    STATE.get(table, {}).pop(session_key(self), None)
        if session_alive(self):
            guarded("stop", before_stop)
        return original(self)
    stop._notisbook_original = original
    return stop


IVY_PREFIXES = (":: ", "Ivy Default Cache set to", "The jars for the packages stored in",
                "\t:: ", "\tconfs:", "\tfound ", "\tdownloading ", "\t|", "\t-")
IVY_ADDED_RE = re.compile(r"^\S+ added as a dependency$")
IVY_COPIED_RE = re.compile(r"^\s*\d+ artifacts copied, \d+ already retrieved")
IVY_MODULE_RE = re.compile(r"^\t(\S+)#(\S+);(\S+) from (\S+) in \[")
IVY_RESOLVE_RE = re.compile(r"^:: resolution report :: resolve (\d+)ms")
IVY_ORIGINS = {"central": "central", "local-m2-cache": "cache local (m2)", "local-ivy-cache": "cache local (ivy)"}
IVY_EVICTED_RE = re.compile(r"^\t\S+#\S+;\S+ by \[")  # rows under ":: evicted modules:" (the header starts with ":: ")
IVY_FAILURE = (":: problems summary ::", "UNRESOLVED DEPENDENCIES", "unresolved dependency", "[NOT FOUND", "[FAILED", "SERVER ERROR")
IVY_ERROR_RE = re.compile(r"^\s*ERROR:", re.MULTILINE)
IVY_COPIED_MARK = ":: retrieving ::"


def has_ivy_failure(text):
    return any(mark in text for mark in IVY_FAILURE) or bool(IVY_ERROR_RE.search(text))


def ivy_complete(text):
    # The retrieve step is the last thing Ivy prints: its "artifacts copied" line closes the block.
    return IVY_COPIED_MARK in text and any(IVY_COPIED_RE.match(line) for line in text.splitlines())


def is_ivy_line(line):
    # Only known Ivy patterns; anything else is someone else's output and is forwarded untouched.
    return (line.startswith(IVY_PREFIXES) or line.lstrip().startswith("[SUCCESSFUL")
            or bool(IVY_ADDED_RE.match(line) or IVY_COPIED_RE.match(line) or IVY_MODULE_RE.match(line)
                    or IVY_EVICTED_RE.match(line)))


def summarize_ivy(lines):
    """Return `(summary, rest)`: the format-A text and the lines that are not Ivy; `summary` is None when no module line was found (then `rest` is every line)."""
    modules, millis, rest = [], None, []
    for line in lines:
        match = IVY_MODULE_RE.match(line)
        if match:
            modules.append(("%s:%s:%s" % match.group(1, 2, 3), IVY_ORIGINS.get(match.group(4), match.group(4))))
        elif is_ivy_line(line):
            found = IVY_RESOLVE_RE.match(line)
            millis = found.group(1) if found else millis
        else:
            rest.append(line)
    if not modules:
        return None, list(lines)
    took = ", resolvidos em %s ms" % millis if millis else ""
    width = max(len(name) for name, _ in modules)
    rows = ["   %s  %s" % (name.ljust(width), origin) for name, origin in modules]
    return "\n".join(["\U0001F4E6 Pacotes Spark (%d%s)" % (len(modules), took)] + rows), rest


def forward_fd(fd, data):
    # Straight to the kernel's own fd (the pipe ipykernel routes to the current cell); never raises, so a reader keeps draining the JVM.
    view = memoryview(data)
    deadline = time.monotonic() + 2.0
    while view:
        try:
            view = view[os.write(fd, view):]
        except BlockingIOError:
            if time.monotonic() >= deadline:
                note_error("forward_fd", BlockingIOError("fd %d stayed full; %d bytes of JVM output dropped" % (fd, len(view))))
                return
            try:
                select.select([], [fd], [], 0.05)
            except Exception:
                time.sleep(0.01)  # select unsupported for this fd (e.g. Windows): plain polling
        except OSError:
            return


def render_startup(held, failed):
    """Return `(summary, outputs)` for the startup output `held` (`(fd, bytes)` in arrival order).

    `summary` None means "forward `held` raw"; otherwise `outputs` holds only the non-Ivy remainder.
    """
    text = b"".join(data for _, data in held).decode("utf-8", "replace")
    if failed or has_ivy_failure(text):
        return None, held
    streams = {fd: b"".join(data for f, data in held if f == fd).decode("utf-8", "replace").splitlines(True) for fd in (1, 2)}
    summary, _ = summarize_ivy([line.rstrip("\r\n") for lines in streams.values() for line in lines])
    if summary is None:
        return None, held
    outputs = []
    for fd, lines in streams.items():
        rest = "".join(line for line in lines if not is_ivy_line(line.rstrip("\r\n")))
        if rest:
            outputs.append((fd, rest.encode("utf-8")))
    return summary, outputs


def close_quietly(fd):
    try:
        os.close(fd)
    except OSError:
        pass


class JvmNoiseFilter:
    """Drops whole JVM lines that start with a known library-noise marker; everything else passes byte for byte.

    One instance per pipe, used by a single reader thread. The decision is taken at line start, so a partial
    line is held back only while it is still a proper prefix of a marker (at most `len(marker) - 1` bytes).
    """

    MARKERS = (b"SLF4J: ", b"# WARNING: Unable to ")  # relocated slf4j 1.7 in the AWS bundle; JOL (Hudi) attach notices

    def __init__(self):
        self.pending = b""
        self.dropping = False
        self.at_start = True

    def process(self, data):
        data = self.pending + data
        self.pending = b""
        out, pos = bytearray(), 0
        while pos < len(data):
            if self.at_start:
                rest = data[pos:]
                if any(rest.startswith(m) for m in self.MARKERS):
                    self.dropping, self.at_start = True, False
                elif any(m.startswith(rest) for m in self.MARKERS):
                    self.pending = rest  # could still become a marker once more bytes arrive
                    break
                else:
                    self.dropping, self.at_start = False, False
                continue
            newline = data.find(b"\n", pos)
            end = len(data) if newline < 0 else newline + 1
            if not self.dropping:
                out += data[pos:end]
            pos = end
            self.at_start = newline >= 0
        return bytes(out)

    def flush(self):
        # End of stream: a held partial line never completed a marker, so it is real output.
        tail, self.pending = self.pending, b""
        return tail


class GatewayRelay:
    """Owns the pipes of the JVM spawned by `launch_gateway`.

    The JVM keeps the fds it was born with for its whole life, so two daemon readers forward everything
    (stdout to fd 1, stderr to fd 2) forever, minus `JvmNoiseFilter` lines; only the startup output is held back until `finish` has seen the Ivy block.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.buffering = True
        self.held = []  # (fd, bytes) in arrival order
        self.reading = 0  # pump cycles between "pipe had data" and "chunk handed to feed" (select mode only), guarded by `lock`
        self.can_select = True
        pairs, started = {}, set()
        try:
            for fd in (1, 2):
                pairs[fd] = os.pipe()
            self.writers = {fd: pair[1] for fd, pair in pairs.items()}
            self.readers = {fd: pair[0] for fd, pair in pairs.items()}
            for fd, rfd in list(self.readers.items()):
                threading.Thread(target=self.pump, args=(fd, rfd), daemon=True, name="notisbook-jvm-fd%d" % fd).start()
                started.add(fd)
        except BaseException:
            for fd, (rfd, wfd) in pairs.items():
                close_quietly(wfd)  # a started pump sees EOF and closes its own read end
                if fd not in started:
                    close_quietly(rfd)
            raise

    def wait_readable(self, rfd):
        if not self.can_select:
            return
        try:
            select.select([rfd], [], [], None)
        except Exception:
            self.can_select = False  # e.g. Windows: select only works on sockets; fall back to a blocking read

    def pump(self, fd, rfd):
        noise = JvmNoiseFilter()
        try:
            while True:
                self.wait_readable(rfd)
                with self.lock:
                    self.reading += 1  # counted before the chunk leaves the pipe, so `finish` cannot miss it
                try:
                    data = os.read(rfd, 65536)
                    kept = noise.process(data) if data else noise.flush()
                    if kept:
                        self.feed(fd, kept)
                finally:
                    with self.lock:
                        self.reading -= 1
                if not data:
                    return
        except Exception:
            pass
        finally:
            with self.lock:
                self.readers.pop(fd, None)  # so `quiet` never selects on a closed (possibly reused) fd
            close_quietly(rfd)

    def feed(self, fd, data):
        try:
            with self.lock:
                if self.buffering:
                    self.held.append((fd, data))
                    return
        except Exception:
            self.release_raw()  # internal error: plain forwarding, the JVM must never wait on us
        forward_fd(fd, data)

    def release_raw(self):
        held, self.held, self.buffering = self.held, [], False
        for fd, data in held:
            forward_fd(fd, data)

    def close_writers(self):
        # The child has its own copies; closing ours lets a reader see EOF when the JVM dies.
        for wfd in self.writers.values():
            try:
                os.close(wfd)
            except OSError:
                pass

    def quiet(self, started):
        # Caller holds `lock`. True once nothing the JVM already wrote can still be on its way to `held`.
        if self.can_select:
            if self.reading:
                return False  # without select the counter spans the blocking read, so it says nothing there
            try:
                return not select.select(list(self.readers.values()), [], [], 0)[0]
            except Exception:
                self.can_select = False
        # No way to peek at the pipes: rely on the end-of-Ivy marker, or on a short grace period when there is no Ivy block.
        text = b"".join(data for _, data in self.held).decode("utf-8", "replace")
        return ivy_complete(text) or time.monotonic() - started >= 0.3

    def finish(self, failed):
        started = time.monotonic()
        deadline = started + 1.0
        time.sleep(0.05)
        while True:
            with self.lock:
                if self.quiet(started) or time.monotonic() >= deadline:
                    held, self.held, self.buffering = self.held, [], False
                    self.emit(held, failed)
                    return
            time.sleep(0.02)

    def emit(self, held, failed):
        # Runs under `lock` so late lines from the pumps land after the summary; never loses `held`.
        try:
            summary, outputs = render_startup(held, failed)
            if summary is not None:
                print(summary)
        except Exception as exc:
            summary, outputs = None, held
            note_error("launch_gateway", exc)
        for fd, data in (held if summary is None else outputs):
            forward_fd(fd, data)  # failure or unrecognised output: full raw; otherwise just the non-Ivy remainder


def wrap_launch_gateway(original):
    try:
        accepts = "popen_kwargs" in inspect.signature(original).parameters
    except (TypeError, ValueError):
        accepts = False
    if not accepts:
        return original  # unknown signature: behave as before

    @functools.wraps(original)
    def launch_gateway(conf=None, popen_kwargs=None):
        relay = None
        kwargs = popen_kwargs
        if not (popen_kwargs and ("stdout" in popen_kwargs or "stderr" in popen_kwargs)):
            try:
                relay = GatewayRelay()
                kwargs = {**(popen_kwargs or {}), "stdout": relay.writers[1], "stderr": relay.writers[2]}
            except Exception as exc:
                note_error("launch_gateway", exc)
                relay = None
                kwargs = popen_kwargs
        if relay is None:
            return original(conf, kwargs)
        try:
            gateway = original(conf, kwargs)  # deliberately outside `guarded`: its errors belong to the cell
        except BaseException:
            relay.close_writers()
            guarded("launch_gateway", relay.finish, True)
            raise
        relay.close_writers()
        guarded("launch_gateway", relay.finish, False)
        return gateway
    launch_gateway._notisbook_original = original
    return launch_gateway


def patch(module):
    """Wrap, in the classes `module` defines, the session lifecycle and the pre-write checks; `unwrap` first, so never twice."""
    if "launch_gateway" in vars(module):
        module.launch_gateway = wrap_launch_gateway(unwrap(vars(module)["launch_gateway"]))
    cls = getattr(module, "SparkSession", None)
    if cls is not None:
        builder = getattr(cls, "Builder", None)
        if builder is not None and "getOrCreate" in vars(builder):
            builder.getOrCreate = wrap_get_or_create(unwrap(vars(builder)["getOrCreate"]))
        if "stop" in vars(cls):
            cls.stop = wrap_stop(unwrap(vars(cls)["stop"]))
    for name, specs in intercepts().items():
        target = getattr(module, name, None)
        for method, factory in specs if isinstance(target, type) else ():
            if method in vars(target):
                setattr(target, method, factory(unwrap(vars(target)[method])))
    # `show()` patch of the renderer module: this finder may be the one that sees `awsglue.dynamicframe`.
    hook = getattr(sys.modules.get(__DISPLAY_MODULE__), "patch_loaded", None)
    if hook is not None:
        hook(module)


class Finder(importlib.abc.MetaPathFinder):
    _notisbook_finder = True

    def find_spec(self, name, path, target=None):
        if name not in WATCHED or name in BUSY:
            return None
        BUSY.add(name)
        try:
            spec = importlib.util.find_spec(name)
        except Exception:
            return None
        finally:
            BUSY.discard(name)
        loader = getattr(spec, "loader", None)
        if loader is None or not hasattr(loader, "exec_module"):
            return spec
        original_exec = loader.exec_module

        def exec_module(module):
            original_exec(module)
            guarded("patch", patch, module)
        loader.exec_module = exec_module
        return spec


def cell_session(attach_if_needed):
    session = current_session()
    if session is None:
        return None, None
    skey = session_key(session)
    if skey in STATE.setdefault("off", set()) or skey in STATE.get("glue_mode", ()):
        return None, None  # glue mode has no registry to reconcile: the catalog is the backend's
    if skey not in STATE.setdefault("attached", set()):
        if not attach_if_needed:
            return None, None
        attach(session)
        if skey not in STATE["attached"]:
            return None, None
    return session, skey


def glue_cell_session():
    """The attached glue-mode session, else None: it has no registry to reconcile, but its queued deletions still drain."""
    session = current_session()
    return session if session is not None and glue_mode(session) else None


def _pre():
    session, skey = cell_session(True)
    if session is not None:
        sync_registry(session, skey)
    else:
        session = glue_cell_session()
    if session is None:
        return
    opened = STATE.setdefault("drained_open", set())
    key = session_key(session)
    if STATE.get("drain_again") or key not in opened:
        opened.add(key)  # first cell: also drains folders queued by another session/kernel (the queue read is cheap)
        guarded("drain", drain_deletions, session)


def _post(result):
    session, skey = cell_session(True)
    if session is None:
        glue = glue_cell_session()
        if glue is not None:
            for table in ("intent", "dropped"):
                STATE.get(table, {}).pop(session_key(glue), None)
            if STATE.get("drain_again"):
                guarded("drain", drain_deletions, glue)
        return
    dropped_now = bool(STATE.get("dropped", {}).get(skey))
    for table in ("intent", "dropped"):
        STATE.get(table, {}).pop(skey, None)  # the cell is over: its creations and drops are in the session catalog now
    info = getattr(result, "info", None)
    raw_cell = getattr(info, "raw_cell", None)
    reconcile(session, raw_cell)
    if dropped_now or STATE.get("drain_again"):
        guarded("drain", drain_deletions, session)


def on_pre(info=None):
    guarded("pre_run_cell", _pre)


def on_post(result=None):
    guarded("post_run_cell", _post, result)


def register():
    if GLUE:
        guarded("glue-credentials", write_glue_credentials)
    sys.meta_path[:] = [f for f in sys.meta_path if not getattr(f, "_notisbook_finder", False)]
    sys.meta_path.insert(0, Finder())
    for name in WATCHED:
        module = sys.modules.get(name)
        if module is not None:
            guarded("patch", patch, module)
    from IPython import get_ipython
    ip = get_ipython()
    if ip is None:
        return
    for event, callback in STATE.pop("callbacks", []):
        try:
            ip.events.unregister(event, callback)
        except ValueError:
            pass
    STATE["callbacks"] = [("pre_run_cell", on_pre), ("post_run_cell", on_post)]
    for event, callback in STATE["callbacks"]:
        ip.events.register(event, callback)
'''

# Same install pattern as `sql_cell`: exec in a throwaway dict, reinstall only when the version
# differs (STATE, e.g. the known tables, is carried to the new module), `register` always runs.
_ENSURE_TEMPLATE = r'''
import sys, types
mod = sys.modules.get(__MODULE__)
if mod is None or getattr(mod, "VERSION", None) != __VERSION__:
    old_state = getattr(mod, "STATE", None)
    mod = types.ModuleType(__MODULE__)
    mod.VERSION = __VERSION__
    exec(__SOURCE__, mod.__dict__)
    if old_state:
        mod.STATE.update(old_state)
    sys.modules[__MODULE__] = mod
mod.register()
'''


def _render(config: dict[str, object]) -> str:
    # The `registry` functions copied below run via `exec` in a namespace with only what `_KERNEL_TEMPLATE` defines
    # before `__REGISTRY_HELPERS__`: they cannot use other names at definition time (annotations and defaults included).
    locations_source = inspect.getsource(notislake_locations)
    helpers = "\n\n\n".join(
        [f"MAX_DELETE_ATTEMPTS = {MAX_DELETE_ATTEMPTS}"]
        + [inspect.getsource(fn).rstrip()
           for fn in (read_snapshot, iceberg_folder, has_pending_table, enqueue_deletion, folder_key, used_folders,
                      folder_overlaps, folder_in_use, pending_rows,
                      pending_deletions, purge_reused_deletions, finish_deletions, apply_plan)]
    )
    config = {**config, "s3a_closed": closed_options(), "s3_scheme": scheme_options()}
    source = (
        _KERNEL_TEMPLATE.replace("__REGISTRY_HELPERS__", helpers)
        .replace("__LOCATIONS_SOURCE__", repr(locations_source))
        .replace("__DISPLAY_MODULE__", repr(DISPLAY_MODULE_NAME))
        .replace("__CONFIG__", repr(json.dumps(config)))
    )
    version = hashlib.sha1(source.encode()).hexdigest()[:12]
    ensure = (
        _ENSURE_TEMPLATE.replace("__MODULE__", repr(MODULE_NAME))
        .replace("__VERSION__", repr(version))
        .replace("__SOURCE__", repr(source))
    )
    return f"exec({ensure!r}, {{}})"


def _with_s3a(config: dict[str, object], s3a: Mapping[str, str] | None) -> dict[str, object]:
    """Add the resolved `fs.s3a.bucket.notislake.*` options to the config; the secret lives only in the snippet literal."""
    return {**config, "s3a": dict(s3a)} if s3a else config


def build_ensure_code(db_path: str, s3a: Mapping[str, str] | None = None, s3a_scope: str = "notislake") -> str:
    """Return the idempotent snippet that installs the catalog hook with the given catalog path (SQLite transport).

    `s3a_scope` (`sparkconf.s3a_scope`): `any` for the global automatic config, `notislake` (default) for the manual one.
    """
    return _render({**_with_s3a({"db_path": db_path}, s3a), "s3a_scope": s3a_scope})


def build_http_ensure_code(
    base_url: str,
    token: str,
    roots: tuple[str, ...],
    s3a: Mapping[str, str] | None = None,
    glue_access_key: str | None = None,
    s3a_scope: str = "notislake",
) -> str:
    """Snippet for the Docker runtime: the hook talks to the backend API with the session token, never to SQLite.

    The token travels only in the JSON literal of this code (not in env vars nor in the Spark submit args).
    `glue_access_key` (the session id) turns the glue catalog support on: the hook writes the credential file of the
    Glue endpoint with it and the token.
    """
    config: dict[str, object] = {
        "transport": "http",
        "base_url": base_url,
        "token": token,
        "roots": list(roots),
    }
    if glue_access_key:
        config["glue"] = {"access_key": glue_access_key}
    return _render({**_with_s3a(config, s3a), "s3a_scope": s3a_scope})


# `sitecustomize.py` of `spark-pipelines run|dry-run`: runs the hook above (unchanged, rendered by `_render`) inside the
# process of `pyspark/pipelines/cli.py`. `__HOOK__` is the rendered hook snippet. Plain string, no f-string.
_SDP_TEMPLATE = r'''"""sitecustomize do `spark-pipelines` do Notisbook: o catálogo persistente (`catalog.db`) dentro do processo do CLI.

Só age em `pyspark/pipelines/cli.py run|dry-run`; qualquer outro processo (workers, `init`) passa direto. Fases:
1. início: une os chunks `PYSPARK_REMOTE_INIT_CONF_*` (bug do pyspark 4.1.4) e carrega o hook dos notebooks;
2. sessão clássica criada: credencial S3A lida do arquivo 0600 e aplicada tarde, renovando o cache de FileSystem;
3. registro do grafo: recusa de destino (ST Parquet/Delta, Hudi, LOCATION em .sql) antes de qualquer escrita;
4. antes do grafo: hidratação do registro e schema do spec; antes do `start_run`: schemas dos destinos e purge das MVs
   Parquet/Delta do pipeline (schemas e purge só no `run`);
5. `stop` da sessão (também em falha): reconcilia as tabelas novas no `catalog.db` e drena as pastas na fila.
"""
import importlib.abc
import importlib.machinery
import inspect
import json
import os
import re
import stat
import sys

S3A_FILE_ENV = "NOTISBOOK_SDP_S3A_FILE"
HOOK_MODULE = "_notisbook_catalog"
SPARK_CATALOG = "spark_catalog"
ICEBERG = "iceberg"
PURGED_FORMATS = ("parquet", "delta")
HUDI_FORMATS = ("hudi", "org.apache.hudi")
SQL_CREATE = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REFRESH\s+)?(MATERIALIZED\s+VIEW|STREAMING\s+TABLE)\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"((?:`(?:[^`]|``)+`|[\w$]+)(?:\s*\.\s*(?:`(?:[^`]|``)+`|[\w$]+))*)", re.I)
SQL_USING = re.compile(r"\bUSING\s+([\w.]+)", re.I)
SQL_LOCATION = re.compile(r"\bLOCATION\s*['\"]", re.I)
RUN = {"catalog": None, "database": None, "sql_conf": None, "datasets": [], "session": None, "finished": False}
H = None


class SdpError(Exception):
    """Falha do adaptador SDP; `str(exc)` é o texto em pt-BR mostrado ao usuário."""


def refusal(what, cause):
    return SdpError("Notisbook recusou %s antes de qualquer escrita (nada foi alterado): %s." % (what, cause))


def is_pipelines_cli():
    try:
        path = os.path.abspath(sys.argv[0]).replace(os.sep, "/")
        return path.endswith("/pyspark/pipelines/cli.py") and len(sys.argv) > 1 and sys.argv[1] in ("run", "dry-run")
    except Exception:
        return False


def merge_conf_chunks():
    """O pyspark 4.1.4 mantém só o último chunk de `PYSPARK_REMOTE_INIT_CONF_*` (sql/connect/session.py); aqui viram um só."""
    count = int(os.environ.get("PYSPARK_REMOTE_INIT_CONF_LEN", "0") or 0)
    if count <= 1:
        return
    merged = {}
    try:
        for index in range(count):
            merged.update(json.loads(os.environ.pop("PYSPARK_REMOTE_INIT_CONF_%d" % index)))
    except (KeyError, ValueError):
        raise SdpError("a configuração do Spark chegou incompleta ao processo do pipeline; rode o comando de novo pelo terminal do Notisbook") from None
    os.environ["PYSPARK_REMOTE_INIT_CONF_0"] = json.dumps(merged)
    os.environ["PYSPARK_REMOTE_INIT_CONF_LEN"] = "1"


def load_hook():
    """Executa o hook dos notebooks sem os ganchos de notebook: o `register` instala um finder que aqui é retirado."""
    global H
    try:
        exec(__HOOK__, {})
    except ImportError:
        if HOOK_MODULE not in sys.modules:  # o IPython só serve ao `register`; o módulo já existe
            raise
    sys.meta_path[:] = [f for f in sys.meta_path if not getattr(f, "_notisbook_finder", False)]
    H = sys.modules[HOOK_MODULE]


def read_s3a_file(path):
    """Opções S3A do JSON `{"s3a": {...}}`; exige arquivo regular do usuário sem acesso de grupo/outros. Sem eco do conteúdo."""
    problem = "o arquivo de credencial S3A (%s) precisa ser um arquivo comum do usuário com permissão 0600 e JSON válido" % S3A_FILE_ENV
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        raise SdpError(problem) from None
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SdpError(problem)
        try:
            options = json.load(handle).get("s3a")
        except (ValueError, AttributeError):
            raise SdpError(problem) from None
    if not isinstance(options, dict) or not options or not all(isinstance(k, str) and isinstance(v, str) for k, v in options.items()):
        raise SdpError(problem)
    return options


def on_classic(session):
    """Credencial S3A aplicada depois do `getOrCreate`: fora do argv do spark-submit e do env; o segredo não fica em memória."""
    path = os.environ.get(S3A_FILE_ENV)
    if not path:
        raise SdpError("a credencial S3A não foi informada (variável %s); rode o spark-pipelines pelo terminal do Notisbook" % S3A_FILE_ENV)
    options = read_s3a_file(path)
    H.S3A = options
    H.set_s3a(session)
    H.S3A = dict.fromkeys(options, "")
    if H.s3a_status(session) != "ok":
        raise SdpError("não foi possível aplicar a credencial S3A do storage local do Notisbook; confira se o backend está em execução")
    RUN["session"] = session


def resolve(parts):
    """(catalog, schema, table) de um nome do grafo como o SDP resolve; `spark_catalog` não distingue caixa."""
    catalog = (RUN["catalog"] or SPARK_CATALOG).lower()
    schema = RUN["database"] or "default"
    if len(parts) == 1:
        table = parts[0]
    elif len(parts) == 2:
        schema, table = parts
    else:
        catalog, schema, table = parts[0].lower(), ".".join(parts[1:-1]), parts[-1]
    if catalog == SPARK_CATALOG:
        schema, table = schema.lower(), table.lower()
    return catalog, schema, table


def default_format():
    session = RUN["session"]
    return (H.conf_get(session, "spark.sql.sources.default") or "parquet").strip().lower() if session is not None else "parquet"


def declare(kind, name, fmt, where):
    """Registra um destino do grafo e recusa o que o SDP não sustenta (Streaming Table Parquet/Delta e Hudi: o 2º run falharia ou perderia dados); `kind` é `mv` ou `st`."""
    parts = H.split_name(name)
    if parts is None:
        return
    label = "%s '%s' (%s)" % ("a Materialized View" if kind == "mv" else "a Streaming Table", name, where)
    declared = (fmt or "").strip().lower()
    if declared in HUDI_FORMATS:
        raise refusal(label, "o destino Hudi não é aceito no pipeline (o segundo run falha com 'location already exists'); Hudi segue só para leitura")
    if kind == "st":
        effective = declared or (ICEBERG if resolve(parts)[0] == ICEBERG else default_format())
        if effective in PURGED_FORMATS:
            raise refusal(label, "Streaming Table em %s perderia os dados a cada execução; use uma tabela do catálogo iceberg" % effective)
    RUN["datasets"].append((kind, resolve(parts)))


def blank_sql(text):
    """Statements do SQL sem comentários e com o conteúdo dos literais esvaziado (`LOCATION ''` continua detectável)."""
    out, cur, i, size = [], [], 0, len(text)
    while i < size:
        ch, pair = text[i], text[i:i + 2]
        if pair == "--":
            i = text.find("\n", i)
            i = size if i < 0 else i
        elif pair == "/*":
            i = text.find("*/", i + 2)
            i = size if i < 0 else i + 2
        elif ch in "'\"":
            j = i + 1
            while j < size:
                if text[j] == "\\":
                    j += 2
                elif text[j] == ch and text[j + 1:j + 2] == ch:
                    j += 2
                elif text[j] == ch:
                    break
                else:
                    j += 1
            cur.append(ch * 2)
            i = j + 1
        elif ch == "`":
            j = text.find("`", i + 1)
            j = size - 1 if j < 0 else j
            cur.append(text[i:j + 1])
            i = j + 1
        elif ch == ";":
            out.append("".join(cur))
            cur, i = [], i + 1
        else:
            cur.append(ch)
            i += 1
    out.append("".join(cur))
    return [s for s in out if s.strip()]


def check_sql(text, file_path):
    where = str(file_path)
    for statement in blank_sql(text):
        if SQL_LOCATION.search(statement):
            raise refusal("a transformação SQL " + where, "LOCATION não é aceito: toda tabela do pipeline é gerenciada em s3://notisbook-managed/<schema>/<tabela>")
        created = SQL_CREATE.match(statement)
        using = SQL_USING.search(statement)
        fmt = using.group(1) if using else None
        if fmt and fmt.lower() in HUDI_FORMATS:
            raise refusal("a transformação SQL " + where, "o destino Hudi (USING hudi) não é aceito no pipeline: o segundo run falha com 'location already exists'; Hudi segue só para leitura")
        if created:
            kind = "mv" if created.group(1).upper().startswith("MATERIALIZED") else "st"
            declare(kind, created.group(2), fmt, where)


def check_output(output):
    from pyspark.pipelines.output import MaterializedView, StreamingTable
    if isinstance(output, (MaterializedView, StreamingTable)):
        where = "%s:%s" % (os.path.relpath(output.source_code_location.filename), output.source_code_location.line_number)
        declare("mv" if isinstance(output, MaterializedView) else "st", output.name, output.format, where)


def purge_materialized_views(session):
    """Apaga registro e pasta das MVs Parquet/Delta gerenciadas do pipeline: o SDP as recria inteiras e o 2º run falharia com a tabela já registrada.

    São tabelas hidratadas (externas na sessão): o DROP só tira o metadado, o `reconcile` tira a linha do registro e
    enfileira a pasta, e o `drain_deletions` a apaga, como no DROP de um notebook.
    """
    known = H.STATE.get("known", {}).get(H.session_key(session), {})
    wanted = {key[1:] for kind, key in RUN["datasets"] if kind == "mv" and key[0] == SPARK_CATALOG}
    victims = {k: r["loc"] for k, r in sorted(known.items()) if k in wanted and r["type"] == "MANAGED" and r["fmt"] in PURGED_FORMATS}
    for key in victims:
        session.sql("DROP TABLE IF EXISTS " + H.ident(*key))
    if victims:
        H.reconcile(session, "")
    H.drain_deletions(session)  # also clears the queue left by an earlier run
    rows = H.read_registry()[1]
    queued = {H.s3_uri(loc) for _id, loc in H.fetch_pending()}
    stuck = [".".join(k) for k, loc in victims.items() if k in rows or H.s3_uri(loc) in queued]
    if stuck:
        raise SdpError("não foi possível apagar os arquivos antigos das tabelas do pipeline (%s); confira o storage local e rode de novo" % ", ".join(stuck))


def ensure_schemas(session, targets):
    """O `run` cria o schema (ou namespace Iceberg) ausente com a LOCATION gerenciada, para o `run` não falhar com SCHEMA_NOT_FOUND; `targets` são `(catalog, schema)`."""
    dbs = {name.lower() for name in H.list_catalog(session)[0]}
    for catalog, schema in sorted(targets):
        label = "criar o schema " + schema[:60]
        if catalog == SPARK_CATALOG and schema != "default" and schema not in dbs:
            H.check_namespace("create", session, [SPARK_CATALOG, schema])
            try:
                uri = H.LOCATIONS.schema_location(schema)
            except H.LOCATIONS.InvalidLocation as exc:
                raise SdpError(H.refuse_text(label, exc.code)) from None
            if not H.make_schema_folders(session, [(schema, uri)]):
                raise SdpError("o storage local não respondeu ao criar a pasta do schema %s; confira o storage e rode de novo" % schema)
            session.sql("CREATE DATABASE IF NOT EXISTS %s LOCATION '%s'" % (H.ns_ident(schema), uri))
        elif catalog == ICEBERG:
            H.check_namespace("create", session, [ICEBERG, schema])
            session.sql("CREATE NAMESPACE IF NOT EXISTS %s.%s" % (ICEBERG, H.quote_ident(schema)))


def session_or_fail():
    if RUN["session"] is None:
        raise SdpError("a sessão Spark do pipeline não foi alcançada pelo adaptador do Notisbook")
    return RUN["session"]


def before_graph():
    """O servidor exige o schema padrão já na criação do grafo: hidrata o registro e (só `run`) cria o schema do spec."""
    session, dry = session_or_fail(), sys.argv[1] == "dry-run"
    with H.Bypass():
        H.attach(session)
        if not dry and RUN["database"]:
            ensure_schemas(session, {resolve([RUN["database"]])[:2]})


def before_run(storage, dry):
    """Antes de executar o grafo: buckets citados, schemas dos destinos e purge das MVs (nada disso no `dry-run`)."""
    session = session_or_fail()
    buckets = []
    for value in (storage, *(RUN["sql_conf"] or {}).values()):
        bucket = H.LOCATIONS.bucket_of(value) if isinstance(value, str) else None
        if bucket is not None:
            H.check_bucket(value)
            buckets.append(bucket)
    with H.Bypass():
        for bucket in dict.fromkeys(buckets):
            H.prepare_bucket_fs(session, bucket)
        if not dry:
            ensure_schemas(session, {(c, s) for _kind, (c, s, _t) in RUN["datasets"]})
            purge_materialized_views(session)


def finish():
    """Reconcilia as tabelas novas no `catalog.db` e drena as pastas na fila; roda uma vez, também depois de falha."""
    session = RUN["session"]
    if RUN["finished"] or session is None or not H.session_alive(session):
        return
    RUN["finished"] = True
    H.guarded("sdp-reconcile", H.reconcile, session, "")
    H.guarded("sdp-drain", H.drain_deletions, session)


def patch_connect_session(module):
    from pyspark.sql.session import SparkSession as Classic
    connect, original_start, original_stop = module.SparkSession, module.SparkSession._start_connect_server, module.SparkSession.stop

    def start(master, opts):
        token = original_start(master, opts)
        session = Classic._instantiatedSession
        if session is not None:
            on_classic(session)
        return token

    def stop(self, *args, **kwargs):
        finish()
        return original_stop(self, *args, **kwargs)

    connect._start_connect_server = staticmethod(start)
    connect.stop = stop


def patch_pipeline(module):
    original_create, original_start = module.create_dataflow_graph, module.start_run
    create_sig, start_sig = inspect.signature(original_create), inspect.signature(original_start)

    def create_dataflow_graph(*args, **kwargs):
        bound = create_sig.bind(*args, **kwargs)
        RUN["catalog"], RUN["database"] = bound.arguments.get("default_catalog"), bound.arguments.get("default_database")
        RUN["sql_conf"] = bound.arguments.get("sql_conf")
        before_graph()
        return original_create(*args, **kwargs)

    def start_run(*args, **kwargs):
        bound = start_sig.bind(*args, **kwargs)
        before_run(bound.arguments.get("storage"), bool(bound.arguments.get("dry")))
        return original_start(*args, **kwargs)

    module.create_dataflow_graph, module.start_run = create_dataflow_graph, start_run


def patch_registry(module):
    registry = module.SparkConnectGraphElementRegistry
    original_output, original_sql = registry.register_output, registry.register_sql

    def register_output(self, output):
        check_output(output)
        return original_output(self, output)

    def register_sql(self, sql_text, file_path):
        check_sql(sql_text, file_path)
        return original_sql(self, sql_text, file_path)

    registry.register_output, registry.register_sql = register_output, register_sql


PATCHES = {
    "pyspark.sql.connect.session": patch_connect_session,
    "pyspark.pipelines.spark_connect_pipeline": patch_pipeline,
    "pyspark.pipelines.spark_connect_graph_element_registry": patch_registry,
}


class PatchingLoader(importlib.abc.Loader):
    """Delegates to the real loader and patches the module after it runs; the zip importer of pyspark is shared by every module."""

    def __init__(self, loader, patch):
        self.loader, self.patch = loader, patch

    def create_module(self, spec):
        return self.loader.create_module(spec)

    def exec_module(self, module):
        self.loader.exec_module(module)
        self.patch(module)

    def __getattr__(self, name):
        return getattr(self.loader, name)


class Finder(importlib.abc.MetaPathFinder):
    """Aplica o patch logo depois de o módulo executar, antes de qualquer `from ... import` do CLI."""

    def find_spec(self, name, path, target=None):
        patch = PATCHES.get(name)
        if patch is None:
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec is not None and spec.loader is not None:
            spec.loader = PatchingLoader(spec.loader, patch)
        return spec


def install():
    merge_conf_chunks()
    load_hook()
    previous = sys.excepthook

    def report(kind, exc, trace):
        if isinstance(exc, (SdpError, H.Refused)):
            sys.stderr.write("%s\n" % exc)
        else:
            previous(kind, exc, trace)
    sys.excepthook = report
    sys.meta_path.insert(0, Finder())


def abort(message):
    """Recusa o processo sem traceback: `os._exit` evita que o `SystemExit` no `sitecustomize` vire erro fatal do interpretador."""
    sys.stderr.write("%s\n" % message)
    sys.stderr.flush()
    os._exit(1)


if is_pipelines_cli():
    try:
        install()
    except SdpError as exc:
        abort(str(exc))
    except Exception as exc:  # fail closed: a swallowed error here would run the CLI without the catalog
        abort("Notisbook: falha ao preparar o catálogo do pipeline (%s)" % type(exc).__name__)
'''


def build_sdp_sitecustomize(db_path: str, s3a_scope: str = "any") -> str:
    """Código do `sitecustomize.py` que leva o catálogo persistente ao `spark-pipelines run|dry-run` (adaptador SDP do hook).

    Contrato com o launcher: grava o texto como `sitecustomize.py` numa pasta no PYTHONPATH do processo; ele só age em
    `pyspark/pipelines/cli.py run|dry-run`. `NOTISBOOK_SDP_S3A_FILE` aponta para um JSON 0600 do mesmo usuário
    `{"s3a": {"fs.s3a.*": "..."}}` (o segredo só existe ali, nunca em argv, env ou properties). A conf do Spark vem do
    `--properties-file` autocontido, sem segredo. `db_path` é o `catalog.db`; `s3a_scope` segue `sparkconf.s3a_scope`.
    Credencial ausente, recusa de destino ou falha de storage encerram o processo com exit 1 e texto em pt-BR.
    """
    hook = _render({"db_path": db_path, "s3a_scope": s3a_scope})
    return _SDP_TEMPLATE.replace("__HOOK__", repr(hook))
