# Changelog

All notable changes to Notisbook are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.22.0] - 2026-12-03

Settings now opens as a full-screen window over the current screen, with Appearance, Runtimes and Integrations tabs,
and the Runtimes tab shows which notebooks are using each runtime.

### Added

- **Settings window with tabs.** Settings is no longer a separate page: it opens as a full-screen window over the
  notebook or document you are on, from the **Settings** button in the menu bar or with `⌘,` / `Ctrl+,`, on the tab
  you last used (Appearance after a reload). The tabs are **Appearance**, **Runtimes** and **Integrations**, which is
  disabled and marked "Coming soon". The window also opens from the URL: `/settings` shows Runtimes,
  `/settings/appearance` shows Appearance, and `/settings?runtime=docker` jumps to the Docker runtime (`local` and
  `duckdb` work too). The browser Back button closes it, and the app's global shortcuts do nothing while it is open.
- **"In use by" on runtimes.** In **Settings › Runtimes**, a runtime with an open notebook session shows "In use by"
  followed by the notebook file names, with the full paths on hover, and says to close their tabs to change or remove
  the runtime. The Docker details dialog shows the same note before you stop or restart the container. Home and the
  kernel picker refresh when the Settings window closes.

### Changed

- **Unapplied Appearance changes wait for your decision.** A change you have not applied stays when you switch tabs,
  and the Appearance tab shows ● while it is pending. Closing the window with ✕, Esc, F3 or the browser Back button
  asks **Keep editing**, **Discard** or **Apply**; reloading or closing the browser tab shows the browser's own
  confirmation.
- **The Settings menu is now a button.** The **Appearance…** and **Runtimes…** menu items are gone, and the
  **Settings** button opens the window. Links to `/spark` still work and open the Runtimes tab.
- **`/clean` keeps the latest build.** In `backend/dist`, `scripts/clean.py` keeps the packages and `local-*` folders
  of the highest build version, compared by version number and not by date, and removes those of older versions. With
  `--deep`, the uv cache cleanup is part of the single confirmation.

## [0.21.0] - 2026-12-03

Notisbook now has an integrated terminal, a text file editor and file management in the FILES tree, and runs Spark
Declarative Pipelines (`spark-pipelines`) on local Spark 4.1+ with a one-click deploy to the local storage.

### Added

- **Integrated terminal.** A terminal dock with tabs opens next to the notebooks, toggled from the top bar or with
  `⌃` + `` ` ``. Each notebook gets its own shell session, and a root session follows the FILES root. The local Spark
  or DuckDB environment is activated after your shell rc, and the AWS Glue terminal opens inside the existing Glue
  container without starting it. A session keeps the last 256 KiB of output to replay when you come back, and a
  session with no viewer is closed after 30 minutes.
- **Text file editor.** `.txt`, `.sql`, `.yaml`, `.yml`, `.json` and `.py` files open in a document tab (`/edit`) with
  syntax highlighting, **Save** and **Cancel**, and a read-only mode. New files can be created from a template.
- **File management in FILES.** The tree lists every file with an icon by format, refreshes by itself, and has a
  context menu to create folders, files and notebooks, and to rename or delete any item. An item can be renamed
  without closing its tab, and deleting an open item asks for confirmation inside the app.
- **Spark Declarative Pipelines in the terminal.** Installing Spark 4.1 or newer adds the `pyspark[pipelines]` extra,
  and the terminal of a local Spark 4.1+ notebook gets `spark-pipelines`. `dry-run` and `run` use the Notisbook
  catalog and storage: each run gets a temporary configuration with Spark Connect on loopback port 15002, missing
  schemas are created, and new tables are registered in the catalog when the run stops. Settings that Notisbook
  manages (catalog, S3A, Spark Connect, `spark.master`, `spark.remote`) are refused in `--conf` and in the spec.
- **SDP deploy.** The folder context menu in FILES has **SDP deploy**, which publishes a pipeline project to the
  `s3://` target set in `configuration.notisbook.deploy.target`. A preview with the target and the files comes first,
  and nothing is sent until you confirm. A `.notisbook-deploy.json` manifest lets the next deploy remove only the files
  it published before, and a preview that no longer matches the project is rebuilt instead of deployed. A project can
  have up to 2 000 files, 16 MB per file and 64 MB in total.

### Changed

- **Spark 4.1+ runtimes installed before 0.21.0 do not have `spark-pipelines`.** The command is refused with a message
  that asks you to reinstall the Spark version in **Settings › Runtimes** and open a new terminal.
- **The FILES card no longer shows success messages,** and a successful SDP deploy is silent. Failures still open a
  card with the reason.
- **Documentation.** `README.md` has a "Spark Declarative Pipelines (SDP)" section and notes that the Kafka integration
  is available only on macOS with Apple silicon.

## [0.20.0] - 2026-12-02

Notisbook can now run a local Apache Kafka broker in Docker, manage its topics, load sample or your own data into it,
and read it from the local Spark and AWS Glue notebooks without any connector configuration.

### Added

- **Local Kafka integration.** A single-node Apache Kafka 4.4.0 broker (KRaft) runs in Docker at `127.0.0.1:9092`,
  managed with `notisbook integrations list` and `notisbook integrations kafka deploy|status|enable|disable|remove`.
  It lives outside the runtimes catalog: the app recreates the container when it opens and removes it when it closes,
  and topics, offsets and the cluster id are kept in `<home>/integrations/kafka/data`. Docker commands need the app
  open and use the app's Docker engine. `remove --delete-data` also empties the data folder after a confirmation.
- **Topic commands.** `notisbook integrations kafka topic list|create|describe|delete` work only on Notisbook's own
  running container. Topic names are checked before Docker is called (letters, digits, `.`, `_` and `-`, up to 249
  characters, no leading `__`). Topics take 1 to 8 partitions, `create --if-not-exists` makes the command idempotent,
  and `delete` asks for confirmation unless `--yes` is given.
- **Data loading with `topic produce`.** JSONL (one JSON object per line) comes from `--file PATH`, from stdin with
  `--file -`, or from the bundled `orders` sample (200 synthetic orders, no personal data) with `--sample orders`.
  `--key-field id` uses a top-level field as the message key, and `--create` with `--partitions N` creates the topic
  first. The whole input is validated before anything is published (10 MiB of input, 100 000 records, 512 KiB per
  record, errors reported by line number). The result is confirmed from the topic offsets, for example
  `200/200 confirmadas no tópico orders.`.
- **Kafka connector for the local Spark runtime.** Installing or reinstalling Spark downloads
  `spark-sql-kafka-0-10`, its token provider, `kafka-clients` and `commons-pool2` for the exact pyspark version, with
  pinned sha256, into the shared jar cache, and runs a `kafka-smoke-ok` check. The jars go into `spark.jars`, so a
  notebook reads Kafka with `spark.read.format("kafka")` and no configuration, and `spark.jars.packages` still works.
  The API reports `kafka_status` for each installed Spark version.
- **Kafka connector for the AWS Glue runtime.** The Glue kernel adds the Kafka connector jars that ship in the AWS
  image to `spark.jars` at launch, merged with the image's own `spark-defaults.conf`. The Glue image is unchanged.

### Changed

- **The broker does not create topics automatically.** A typo in `subscribe`, `writeStream` or `produce` no longer
  creates an empty topic: create topics with `topic create` or `topic produce --create`.
- **Spark versions installed before 0.20.0 report `kafka_status: missing`.** Reinstall them in
  **Settings › Runtimes** to get the Kafka connector. A kernel whose connector is missing or incomplete still opens,
  without Kafka, and the app log says why.
- **Documentation.** `README.md` has a full CLI reference and a "Kafka Integration" section, tested on Docker Desktop
  and Colima.

## [0.19.0] - 2026-12-01

The AWS Glue 6.0 runtime on macOS now runs on Docker Desktop as well as on Colima. Notisbook detects which engine is
running and checks the host networking setting that Docker Desktop requires.

### Added

- **Docker Desktop support for the AWS Glue runtime.** Notisbook picks the Docker engine in this order: the
  `NOTISBOOK_DOCKER_ENGINE` override (`desktop` or `colima`), an explicit `DOCKER_HOST`/`DOCKER_CONTEXT`, Docker
  Desktop, then Colima. Your active Docker context is never changed. The engine reaches every `docker` call only
  through `DOCKER_HOST`. On Docker Desktop the container gets `--add-host host.lima.internal:host-gateway`, so the
  kernel reaches the backend at the same address it uses on Colima.
- **Host networking check on Docker Desktop.** The Glue container runs with `--network host`, which Docker Desktop
  only allows with **Settings › Resources › Network › Enable host networking** (Docker Desktop 4.34+). Notisbook
  tests this setting during runtime validation, when a Glue kernel opens, when a kernel fails to start and when it
  describes the runtime. When the setting is off, it tells you to turn it on and click **Apply and restart**.
- **Engine details in Settings › Runtimes.** The Install and Installed lists and the Docker dialogs show the detected
  engine (Docker Desktop or Colima) and the engine each runtime was installed on. They warn about an unsupported
  engine, host networking turned off, a runtime installed on another engine (with **Recreate here**) and a container
  missing the host alias.

### Changed

- **The Glue runtime follows the selected engine.** Install, validation, start, stop, sweep/prune and uninstall run
  on the selected engine. The kernelspec and the API record the engine, and `DOCKER_HOST` is passed to the kernel.
  Stop and uninstall reach every engine that answers. The Glue runtime is refused on an engine that is neither Docker
  Desktop nor Colima.
- **Older Glue kernelspecs record their engine.** A kernelspec created before this version, without an engine, now
  records the engine when it opens. If the runtime cannot be found on the selected engine, Notisbook checks the other
  engines.
- **Documentation.** `README.md` lists Docker Desktop 4.34+ with host networking as a requirement for the AWS Glue
  runtime and explains how to turn it on.

### Fixed

- **Glue driver JVM on Docker Desktop.** With `--network host`, Docker Desktop refuses IPv6 connections on loopback.
  The driver JVM now starts with `-Djava.net.preferIPv4Stack=true`, both in the kernel and in runtime validation.
- **Invalid engine override.** An invalid `NOTISBOOK_DOCKER_ENGINE` no longer crashes the app. The error is returned
  as `engine_error`, and Settings › Runtimes shows "Docker engine selection is invalid: …" instead of
  "No Docker engine is running".
- **Shutdown and uninstall with Docker.** App shutdown now has a total deadline and handles errors per runtime and
  engine. Uninstall continues when one engine fails. Pinning and unpinning a runtime no longer wait for the engine
  probes.
- **Engine survey.** An engine set by an explicit `DOCKER_HOST` that does not answer is now listed as stopped or
  absent. The selected engine is removed from that list by endpoint instead of by label. Absent or stopped engines are
  no longer probed twice. The host networking check in the runtime description only runs on Notisbook's own
  containers.
- **Recreate warning in the Installed list.** The warning now gives the actual reason, such as a missing host alias,
  instead of always saying that the data folders are out of date.

## [0.18.0] - 2026-12-01

Notisbook now installs on Linux (glibc 2.28 or newer, arm64 and x86_64) from Debian-based and Fedora-based
distributions, with the same `install.sh` used on macOS.

### Added

- **Linux support.** The installer, the storage package and the DuckDB extensions now cover three platforms:
  `darwin-arm64`, `linux-arm64` and `linux-x86_64`. On Linux it runs on Debian-based distributions (Ubuntu,
  Linux Mint, elementary OS, Pop!_OS) and Fedora-based ones (Fedora, Fedora KDE). musl distributions such as Alpine
  and systems with a glibc older than 2.28 are refused before anything is downloaded.
- **Storage packages for Linux.** `storage_manifest.json` moves to schema 4 with one entry per platform, so a release
  ships `notisbook-storage-1.0.7-linux-arm64.tar.gz` and `notisbook-storage-1.0.7-linux-x86_64.tar.gz` (RustFS
  1.0.7 musl builds) next to the existing `notisbook-storage-1.0.7-darwin-arm64.tar.gz`. The macOS entry is unchanged.
- **DuckDB extensions for Linux.** `scripts/build_duckdb_extensions.py` downloads the extensions and records their
  hashes for `linux_amd64` and `linux_arm64`; with `--check` it verifies the pinned hashes, including the existing
  `osx_arm64` ones.
- **Host platform in the app.** `/api/system/prereqs` now returns `platform` and `family` (`macos`, `debian`,
  `fedora` or `generic`), and the Runtimes prerequisites panel shows a "Host" line such as
  "Debian/Ubuntu · linux-arm64".
- **JDK discovery on Linux.** Spark runtimes find JDKs under `/usr/lib/jvm` and from the `java` on the `PATH`, so
  `JAVA_HOME` is optional on Linux and only forces a specific JDK. The scanned folder can be overridden with
  `NOTISBOOK_JVM_ROOT`.

### Changed

- **Installer checks and hints per distribution.** Before downloading, `install.sh` checks for `curl` (or `wget`),
  `tar`, `gzip` and `sha256sum` (with a `shasum` fallback). When something is missing it prints the `apt-get` or
  `dnf` command for the distribution family and never runs `sudo` itself. When no JDK 17 or 21 is found it suggests
  `openjdk-17-jdk` on Debian-based systems and `java-17-openjdk-devel` on Fedora-based ones.
- **PATH hint per family.** When `~/.local/bin` is not on the `PATH`, the installer prints the `export` line and, on
  Debian-based systems, tells you to add it to `~/.bashrc` or `~/.zshrc`. On Fedora-based systems no extra note is
  printed, since their default shell setup already adds `~/.local/bin`.
- **Prerequisite hints per platform.** The Runtimes panel shows `brew` hints on macOS and `apt-get`/`dnf` hints on
  Linux, and recommends JDK 17 on Linux for both Spark 3.x and 4.x.
- **AWS Glue runtime is macOS-only.** The AWS Glue 6.0 (Docker) runtime depends on Colima's `host.lima.internal`
  and is now refused outside macOS on Apple silicon; on Linux the install dialog says so instead of asking you to
  start Colima or Docker Desktop.
- **Release wheel gate.** `scripts/build_release.py` now also requires wheels for `aarch64-manylinux_2_28` and
  `x86_64-manylinux_2_28`, next to `aarch64-apple-darwin`.
- **Documentation.** `README.md`, `CONTRIBUTING.md`, `SECURITY.md` and `CODE_OF_CONDUCT.md` describe the Linux
  support, and `SECURITY.md` now names RustFS as the local storage.

### Fixed

- **`uv` outside the `PATH`.** A server started without `~/.local/bin` on the `PATH` (a service, a container or a
  non-login shell) could not find the `uv` installed by `install.sh`. Notisbook now also looks in `UV_INSTALL_DIR`,
  `XDG_BIN_HOME` and `~/.local/bin` and always uses an absolute path.
- **JDK scan in `/usr/lib/jvm`.** Symlink loops under `/usr/lib/jvm` are now ignored during the scan.
- **Installer PATH check.** The PATH warning now checks the user's original `PATH`, not the one the installer
  extends to find `uv`, and the `uv tool update-shell` suggestion uses the absolute path to `uv`. An empty
  `JAVA_HOME` no longer makes the JDK hint test `/bin/java`.

## [0.17.1] - 2026-11-30

The README is now in English, and the generated architecture documentation stays local.

### Changed

- **README in English.** `README.md` is now written in English and credits Romerito Morais as the author. It links
  only to `CHANGELOG.md`, `CONTRIBUTING.md`, `SECURITY.md` and `LICENSE`.
- **Architecture documentation is local only.** The `docs/` folder (architecture, diagrams, ADRs and `swagger.yaml`)
  is no longer versioned and is listed in `.gitignore`. In an existing clone, pulling this version removes those
  files from disk; copy the folder beforehand to keep it.

## [0.17.0] - 2026-11-30

RustFS replaces MinIO as the local storage, with a new storage layout, a Storage panel and `s3://` paths everywhere.
This is a breaking change: objects kept by the previous MinIO storage are not migrated.

### Added

- **RustFS as the local storage.** The local S3 storage behind the Storage panel is now RustFS 1.0.7, supervised by
  Notisbook on loopback ports with a credential generated on the first run. The engine facts (binary, upstream
  download, environment variables, console and readiness paths) live in the `engine` block of
  `storage_manifest.json`, so the rest of the app only talks about "storage". The package
  `notisbook-storage-1.0.7-darwin-arm64.tar.gz` is built by `scripts/build_storage.py` from the official RustFS ZIP,
  checked against a pinned SHA-256 and repackaged deterministically, with no Docker or Go needed.
- **`--check-storage`.** `notisbook --check-storage` installs the bundled storage package into a temporary folder,
  runs it with `--version` and exits, without starting the app or touching the data folder. The installer runs it
  after copying the package.

### Changed

- **Breaking: new storage layout, no migration.** The storage now lives in `<home>/storage/` (`bin/`, `data/`,
  `logs/`, `run/` and `credentials.json`). Objects kept by the previous MinIO storage are not migrated: a data folder
  from an earlier version starts with an empty storage, and the old files stay where they were, neither read nor
  deleted. One supervisor per data folder, guarded by a lock, restarts the storage after 1, 2, 4, 8 and 16 seconds;
  after five failures in a row the panel shows the error and a Retry button.
- **Storage panel.** The Notislake panel is now called Storage, and the "MinIO UI" menu item is now "Storage console",
  which opens the RustFS console at `/rustfs/console/`. Messages, placeholders and tooltips no longer name the vendor.
- **`s3://` everywhere.** `s3://` is accepted as a synonym of `s3a://` in the Iceberg REST catalog, the runtime catalog
  and the kernel hook, and is stored in the internal `s3a://` form. Table and catalog locations in the panels, sample
  notebooks and messages show `s3://`, and kernel warnings say "S3" instead of "S3A". The catalog info panel no longer
  shows URI and FileIO, and shows the warehouse as `s3://`.
- **Storage package in release, install, start and clean.** `NOTISBOOK_STORAGE_DIST` points to the storage package;
  the `NOTISBOOK_MINIO_DIST` alias is gone. `./start.sh` builds the package when it is missing and only warns if the
  build fails.
- **Uninstall keeps the storage data.** `notisbook uninstall` removes `storage/bin`, `storage/logs` and `storage/run`,
  and keeps `storage/data` and `storage/credentials.json` along with the catalog, notebooks and preferences.
- **No more `<home>/warehouse`.** The folder is no longer created nor mounted in the AWS Glue container. Uninstall
  still finds an older Glue container through the `notisbook.home` label or that legacy mount.
- **Removed.** The `--check-notislake` alias, the `glue/catalog_tables` and `glue/s3_formats` sample notebooks and
  `assets/banner.png`.
- **Documentation.** The README, the architecture document, the diagrams, the ADRs and `docs/api/swagger.yaml` were
  regenerated from the current code.

### Fixed

- **Slow bulk deletes on the local storage.** Deleting a bucket or a folder from the Storage panel now sends batches
  of 100 keys with a 60-second read timeout and no automatic retry, instead of 1000-key batches that could time out.
  Spark sessions on the local storage set `fs.s3a.bulk.delete.page.size` to 100, so deleting the folder of a dropped
  table stays within the timeout too.
- **Creating a bucket that already exists.** The local storage accepts creating an existing bucket, so the panel now
  checks first and answers that the bucket already exists.
- **Overlapping table-folder deletes.** While a kernel is still deleting the folders of dropped tables, the next cell
  no longer starts another delete nor counts a failed attempt.
- **`OPTIONS` colored as a keyword.** In Spark SQL cells `OPTIONS` takes the keyword color only when followed by `(`,
  so a column named `options` stays neutral.

## [0.16.0] - 2026-11-30

Colored syntax highlighting with a smoother VT323, optional Colorized themes with brand-colored icons, and a refreshed
landing page.

### Added

- **Light Colorized and Dark Colorized themes.** The View menu offers two new themes, saved separately from Light, Dark
  and System. They keep the light or dark background, text and borders, and color the icons: technology and format
  logos use their brand color, CSV is green, Notebook is orange and every schema in the Catalog panel uses the same
  silver-gray. The other themes keep monochrome icons, and folders are drawn as outlines in every theme.

### Changed

- **Colored syntax highlighting.** Python and Spark SQL cells, in both the light and the dark theme, follow a colored
  syntax palette instead of the grayscale scale. A chained method at the start of a line, such as `.filter(...)`,
  takes the keyword color; attributes of known classes take the type color; classes are recognized from a known list
  instead of by CamelCase; SQL tables, aliases and columns stay neutral; and `NULL`, `TRUE` and `FALSE` are constants.
  Only keywords and chained methods are drawn in bold, and `*`, `**` and f-string format specs no longer inherit the
  keyword style.
- **Brand green for strings in the dark theme.** Strings in code cells move from `#90EE90` to `#BBF7D0`, with 11.4:1
  contrast on the `#2d2d2b` background. The light theme keeps `#008000`.
- **VT323 Smooth.** The VT323 font is replaced by VT323 Smooth, an OFL-licensed derivative with smoothed outlines,
  generated by `scripts/fonts/smooth_vt323.py`. The font family is still named "VT323", so saved font choices keep
  working.
- **Refreshed landing page.** The project site matches the current app: VT323 Smooth, the new syntax palette, a
  replica of the app in the hero, examples, the Catalog and Notislake panels, and an install section that points to
  AWS Glue 6.0 pinned by digest. The 1970s workstation theme is gone in English and Portuguese: the hero now reads
  "Build data pipelines locally. Ship them to AWS.", and the only platform requirement listed is Apple silicon.

### Fixed

- **Spark SQL names highlighted as functions.** CTE names after a comma, aliases after `AS`, names in
  `WITH RECURSIVE` and CTEs named after a keyword (`result`, `data`, `map`) followed by a column list are no longer
  colored as functions. Calls such as `struct(...)` and `map(...)` are colored as functions, while `struct<...>` and
  `map<...>` stay types, and functions that need parentheses only get the function color when called. `OPTIONS` and
  `SERDEPROPERTIES` are now Spark SQL keywords.

## [0.15.0] - 2026-11-26

A local AWS Glue catalog for the Glue runtime, a clear split between managed and external tables, and bucket
management in the Notislake panel.

### Added

- **Local AWS Glue catalog.** Notebooks on the AWS Glue runtime now read and write tables with the same code as on
  AWS: `glueContext.create_dynamic_frame.from_catalog`, `getSink` with `enableUpdateCatalog`,
  `write_dynamic_frame.from_catalog`, `spark.sql` and SQL cells. The backend serves the Glue JSON 1.1 protocol at
  `/glue`, signed with SigV4 per session and accepted only from the Glue runtime, and keeps the tables in
  `catalog.db`. Spark uses a Hive + Glue catalog, and Iceberg goes through `glue_catalog`. Delta, Hudi and Iceberg
  tables are accepted, and a table name or location cannot be reused across the Spark, Iceberg and Glue catalogs.
  The Glue node of the Catalog panel shows each table as MANAGED or EXTERNAL, with its format and what a `DROP` does
  with its files.
- **`s3://notislake` paths.** `s3://notislake/...` works as an alias of `s3a://notislake/...` in local Spark, in the
  Glue runtime and in DuckDB, so code copied from AWS runs unchanged.
- **Remove a table from the catalog.** Table info has a "Remove from catalog" button for Spark, Glue and Iceberg
  tables. A preview shows the location and the effect: the folder of a managed table is queued for deletion, while
  external tables and folders still used by another table keep their files. If the effect changes before you
  confirm, the removal is refused with `catalog_changed` and the preview is read again.
- **Create and delete Glue schemas in the panel.** Deleting a schema removes its tables with the same rules as a
  table `DROP`; the `default` schema cannot be deleted (`cannot_drop_default`).
- **Bucket management in Notislake.** The panel header has a refresh button and "Create bucket" (local MinIO only),
  and buckets, folders and files have a context menu to refresh or delete. A deletion first counts what will be
  removed and only goes ahead if that count still matches when you confirm.
- **`show()` renders as a table.** `DataFrame.show()` and the Glue `DynamicFrame.show()` display the same table as
  `echo(df)`. The original text output is kept for `vertical=True`, `n` outside 1..1000, invalid arguments, streaming
  and environments without IPython display.
- **New Glue samples.** `samples/glue/catalog_tables.ipynb` covers managed and external tables in the Glue catalog
  (it replaces `catalog.ipynb`), and `samples/glue/s3_formats.ipynb` writes and reads files directly on S3 with Spark
  and `DynamicFrame`, without the catalog.

### Changed

- **Managed and external tables.** A table created without `LOCATION` is managed and lives in
  `s3a://notisbook-managed/<schema>/<table>`; a `DROP` deletes its files through a durable queue that the kernel
  drains, including Iceberg tables. A table with `LOCATION` is external, may live in any local MinIO bucket except
  the reserved one, and keeps its files on `DROP`. The type is derived from the location: MANAGED only in the table's
  own managed folder. `catalog.db` migrates on startup, recomputing the type of existing tables, and legacy Glue
  `MANAGED_TABLE` entries outside their own folder become `EXTERNAL_TABLE` so a `DROP` no longer deletes their data.
  The decision is recorded in ADR-0027.
- **Free schemas instead of bronze/silver/gold layers.** Schema names are no longer tied to a layer. A new
  `catalog.db` seeds `default`, `bronze`, `silver` and `gold` as ordinary schemas that can be deleted. `CREATE SCHEMA`
  without `LOCATION` goes to the reserved bucket, and a schema `LOCATION` outside it is refused. The
  `notisbook-managed` bucket is created on every boot, hidden and protected in the Notislake panel.
- **Hudi tables under the Spark node.** The separate Hudi node of the Catalog panel is gone: Hudi tables appear under
  the Spark node with their format icon, and the catalog API no longer accepts `hudi` as a catalog.
- **Glue runtime requires the backend.** The Glue runtime no longer falls back to an in-memory catalog: without the
  backend port, the launch fails before the container starts.
- **Global S3A configuration for the local MinIO.** With the automatic Notislake connection, the S3A settings of
  local Spark and the Docker runtimes are global instead of per bucket, so notebooks can read and write files in any
  local bucket, including one created after the kernel started. A manual connection to an external S3 keeps the
  per-bucket settings.
- **Graphite dark theme.** The dark theme background moves from `#121212` to `#2d2d2b`, with lighter elevated
  surfaces and syntax comments in `#999999` to keep AA contrast. The HTML export and the landing page follow it.

### Fixed

- **Refused tables are evaluated again.** A table refused by the catalog hook (for example, written in ORC) is
  checked again when a batch cell writes it as a destination, so it enters the catalog once rewritten in a supported
  format.
- **Notislake deletions with large buckets.** Bucket and folder summaries and deletions page through the keys with
  bounded memory, a failed bucket creation is rolled back, and keys with an empty segment (`a//b.csv`) are accepted.
- **Glue request checks.** `/glue` checks the host and the signature header before reading the request body.

## [0.14.0] - 2026-11-25

A grayscale look for the app and the HTML export, and a first install that leaves Notisbook ready to use, with the
default runtimes and the sample notebooks in place.

### Added

- **Default runtimes on the first install.** `install.sh` now runs `notisbook --install-default-runtimes`, which
  installs Spark 4.1.4 and DuckDB 2.0.1. Updates (`notisbook update`) and reinstalls skip this step and say so: add
  runtimes in Settings › Runtimes, or run the flag yourself.
- **Sample notebooks on the first run.** `notisbook --seed-samples` copies the missing samples into the active
  notebooks folder without overwriting anything; with `--if-missing` it does nothing when the folder already exists.
  `install.sh` and `start.sh` call it with `--if-missing`, but not when you pass your own `--root`, run a maintenance
  command or use `update`/`uninstall`. If the seed fails, the app still starts and the warning goes to stderr. The
  Spark samples now point to Spark 4.1.4.
- **Runtimes summary.** `notisbook --runtimes-summary` lists the installed Spark and DuckDB runtimes, read-only. The
  installer ends with a block showing the version, the binary path and the installed runtimes, and explains why Spark
  is missing when there is no JDK 21 or 17.
- **Repository link in the HTML export.** The footer of an exported notebook reads "Exported by Notisbook" with the
  current app icon (light and dark) and a clickable link to the GitHub repository, with no time stamp.

### Changed

- **Grayscale syntax highlighting.** Python and SQL cells use a single grayscale scale, one for each theme, and tell
  roles apart by color only: no italic strings or bold keywords, even with a code font other than VT323. SQL is read
  statement by statement, so tables, aliases (including subqueries, comma joins, `MERGE USING` and table functions) and
  the column in `alias.column` each get their own shade.
- **Stronger contrast in both themes.** The dark theme moves to a neutral palette on `#121212`, with white text,
  highlights and focus; the light theme uses black for the main text. Every syntax role reaches at least 4.5:1.
- **HTML export matches the app.** Exported notebooks use the app colors and the fonts chosen in Settings ›
  Appearance (VT323 and Roboto by default). The bundled fonts are embedded, so the file works offline.
- **Consistent selection and panels.** Notebooks and Notislake highlight the selected item as the Catalog does, the
  active cell is marked only by its border, the shortcuts footer shows Ctrl+Enter, and opening Catalog info or Table
  info closes the Notebooks sidebar.
- **Clearer command line.** Passing two action flags together (for example `--runtimes-summary` and
  `--seed-samples`) is now a usage error with exit code 2 instead of running only one of them.

### Fixed

- **Markdown cells render when you leave them.** A markdown cell renders again when focus moves away or another cell
  becomes active, and inserting a new cell ends the editing of the previous one.
- **Spark words used as column names.** `CLUSTER`, `DISTRIBUTE` and `SORT` are keywords only before `BY`, `VERSION`
  only before `AS OF` and `RETAIN` only before a number, so `SELECT version, operation` keeps the column color.
  `USING` marks a file format only in `CREATE`/`REPLACE`; in `DELETE ... USING other` it is a table.
- **Spark runtime discovery.** A permission error on an old Spark runtime's jars folder, or a `kernel.json` containing
  a null byte, no longer breaks the runtime list, the runtimes summary or the startup.
- **Installer interruptions.** Ctrl+C and SIGTERM stop the installer cleanly, and the final screen no longer wipes the
  terminal scrollback or the Homebrew warnings printed earlier.
- **Docker cleanup.** Removing orphan containers continues past a container that fails and still prunes the images.

## [0.13.2] - 2026-11-24

A security release: local Spark kernels stop listening on the local network.

### Fixed

- **Local Spark kernels bound to loopback.** The Spark driver and its Web UI used to listen on all network
  interfaces, so anyone on the same network could reach the SQL tab, the query plans and the job controls of a
  running notebook. Every local Spark runtime now sets `spark.driver.bindAddress` and `spark.driver.host` to
  `127.0.0.1` and starts the kernel with `SPARK_LOCAL_IP=127.0.0.1`, which is what the Web UI actually follows. The
  Web UI still opens on the Mac itself, without the buttons that kill jobs and stages. Existing runtimes keep the old
  settings: reinstall each local Spark runtime in Settings › Runtimes to apply the fix. The AWS Glue runtime is not
  covered by this change.

### Changed

- **Architecture guide.** `docs/ARCHITECTURE.md` and the five diagrams in `docs/arch/` were regenerated from the
  current code and now describe the loopback binding of local Spark kernels. The guide is now written in Portuguese.

## [0.13.1] - 2026-11-24

A documentation release: the project documentation is rewritten from the current code, with no change to the app.

### Added

- **Architecture guide.** `docs/ARCHITECTURE.md` describes how Notisbook works today: the single local process on
  `127.0.0.1`, the Spark, DuckDB and AWS Glue 6.0 runtimes, the SQLite catalog, the local MinIO storage, the security
  controls and the release pipeline, each point pointing to the source file it comes from.
- **Diagrams.** Five Mermaid diagrams in `docs/arch/`: system context, containers, backend components, deployment on
  the Mac and the path of a cell execution.
- **HTTP API reference.** `docs/api/swagger.yaml` is an OpenAPI 3.0 description of the backend API, including the
  three WebSocket endpoints and the three kinds of token (UI, runtime and shutdown).
- **Decision records.** 26 architecture decision records in `docs/adr/`, from the WebSocket protocol to the Apple
  silicon–only support. Where the code does not show why a choice was made, the record says so.

### Changed

- **README.** Rewritten around what Notisbook does, who it is for, the requirements and a quick start, now citing
  AWS Glue 6.0.

## [0.13.0] - 2026-11-24

The AWS Glue runtime moves to Glue 6.0 (Spark 4.1, Scala 2.13, Python 3.13), and only the latest Glue version is
offered from now on, because each image takes more than 10 GB.

### Changed

- **AWS Glue 6.0.** The Docker runtime is built on `public.ecr.aws/glue/aws-glue-libs:6.0`, pinned by digest: Spark
  4.1.1, Scala 2.13, Python 3.13, Delta 4.2.0, Iceberg 1.11.0 and Hudi 1.1.1. Delta, Iceberg and Hudi keep working in
  SQL and DataFrames, with Spark 4's default ANSI mode, as in AWS Glue itself.
- **Only the latest Glue version.** Glue 5.0 was removed from Settings › Runtimes; there is a single AWS Glue
  runtime.
- **Version-free names.** The runtime, its container and its kernel are now `glue`, `notisbook-glue` and
  `notisbook-docker-glue`; the version shows only in the label ("AWS Glue 6.0"), so future Glue upgrades no longer
  break saved notebooks. Notebooks saved with the Glue 5.0 kernel ask for a kernel once: pick "AWS Glue 6.0".
- **Glue examples.** `glue/delta`, `glue/hudi` and `glue/iceberg` open on the new kernel.

### Removed

- **Glue 5.0 leftovers, automatically.** On startup, Notisbook removes the kernel, container and `notisbook/*` image
  of runtimes that left the catalog, such as Glue 5.0. Only items marked as Notisbook's are touched, and a failure
  never stops the app from starting. The AWS base image `public.ecr.aws/glue/aws-glue-libs:5` (about 12 GB) is not
  Notisbook's and stays: remove it with `docker rmi public.ecr.aws/glue/aws-glue-libs:5`. If you had already removed
  the Glue 5.0 runtime, also run `docker image rm notisbook/glue:5.0`.

### Fixed

- **Clear error without Delta.** If the Delta jar is missing from the Glue image, the kernel stops with a clear error
  instead of starting a session without Delta.

## [0.12.0] - 2026-11-24

DuckDB now has managed versions with their own libraries, like Spark; kernels live inside the Notisbook data folder;
Spark jars are downloaded once and shared; and the example notebooks are organized by runtime.

### Added

- **Managed DuckDB versions.** Several DuckDB versions can be installed side by side (2.0.1 and 1.5.6 are in the
  catalog), each with its own kernel (`duckdb-<major>-<minor>-<patch>`). Installing or removing one leaves the others
  untouched.
- **Libraries per DuckDB version.** Each DuckDB version has its own PyPI libraries (add, upgrade, uninstall), with the
  same rules as Spark; `duckdb` and `ipykernel` are protected.
- **Shared jar cache.** Spark jars are stored once in `~/.notisbook/jars/<sha256>/` and referenced by every
  environment, so installing another Spark version no longer downloads the AWS SDK again. Each jar is checked against
  its sha256, and jars no environment uses anymore are removed automatically.
- **S3A for every Spark version.** The S3A jars now follow the Hadoop shipped inside pyspark, so Spark versions without
  a Delta/Iceberg/Hudi bundle install and open sessions with S3A, without the table formats.
- **One install picker in Settings › Runtimes.** A single combo groups Spark (Data processing), DuckDB (Analytics) and
  Docker (AWS Glue), shows what is installed or installing, labels the supported table formats and works from the
  keyboard.
- **Grouped kernel selector.** Kernels are grouped by runtime: Spark, DuckDB, Docker and Other.
- **Examples by runtime.** New `spark/` and `glue/` notebooks for Delta, Hudi and Iceberg, plus `duckdb/duckdb.ipynb`.
  The Home lists `spark/delta`, `duckdb/duckdb` and `glue/iceberg`.

### Changed

- **Kernels live in the data folder.** Kernelspecs are written to `~/.notisbook/kernels` (or `$NOTISBOOK_HOME/kernels`)
  instead of the global Jupyter folder. On startup, Notisbook moves its own kernels from the global folder, and removes
  kernels whose environment no longer exists.
- **Only Notisbook kernels are listed.** Jupyter kernels installed outside Notisbook no longer appear in the app and
  cannot be started from it. Notisbook kernels also no longer appear in other Jupyter tools.
- **DuckDB API by version.** The `/api/duckdb` routes now take a version: `POST /versions`, `DELETE /versions/{v}`,
  `GET /versions/{v}/extensions`, and `GET`/`POST /versions/{v}/packages` with `/upgrade` and `/uninstall`.
  `GET /api/duckdb` returns lists for `installed` and `installing`, plus the `catalog`.
- **Spark catalog.** The catalog offers the latest patch of 3.5 and of each 4.x line; lines before 3.5 are no longer
  offered.
- **Settings › Runtimes.** A single Installed list covers Spark, DuckDB and Docker, and "Reload catalog" refreshes the
  three. The separate DuckDB section was removed.
- **`notisbook uninstall`** also removes `~/.notisbook/kernels`, `~/.notisbook/jars` and this data folder's kernels
  left in the global Jupyter folder.
- **Busy DuckDB versions.** Opening a session is refused while that DuckDB version is being installed or its libraries
  are changing.

### Removed

- **Old DuckDB routes.** `GET /api/duckdb/extensions`, `POST /api/duckdb/install` and `DELETE /api/duckdb` were
  replaced by the versioned routes above.
- **Old loose examples.** `delta.ipynb`, `glue.ipynb`, `hudi.ipynb` and `iceberg.ipynb` were replaced by the
  per-runtime notebooks.

### Fixed

- **Spark install check.** The install smoke test no longer fails when the Spark progress bar shares a line with the
  success marker.
- **Missing runtimes.** Opening a notebook whose kernel was removed now returns `runtime_not_installed`, pointing to
  Settings › Runtimes, and notebooks saved with the `duckdb` kernel open on the newest installed DuckDB version.
- **Orphan kernels on uninstall.** `notisbook uninstall` also removes kernels whose environment was already gone.
- **Docker hint.** The message for a missing Docker container points to "Recreate" in Settings › Runtimes.

## [0.11.0] - 2026-11-24

The AWS Glue runtime now reads and writes Apache Hudi tables, its cell output is no longer flooded by Spark logs, and
the Catalog tree is lighter: tables are leaves and their columns live in the Table info panel.

### Added

- **Hudi in the AWS Glue runtime.** The Glue Spark session loads the Hudi extension
  (`HoodieSparkSessionExtension`) with the Kryo serializer Hudi requires, in the same order as the local Spark
  runtime, and the catalog registry and layer check accept Hudi tables created in the Docker runtime.
- **Iceberg and Hudi class check in the Glue container.** Validating the Glue runtime now confirms that the Iceberg
  and Hudi classes actually load inside the container, so a broken image is reported before the first notebook runs.
- **Hudi tables in the Glue example.** `glue.ipynb` creates a managed and an external Hudi table; the load into the
  external table uses `MERGE INTO`, so running the whole notebook twice finishes without errors.
- **Community files.** The repository now has a contributing guide (`CONTRIBUTING.md`), a pull request template, a
  code of conduct (`CODE_OF_CONDUCT.md`) and a security policy (`SECURITY.md`).

### Changed

- **Tables are leaves in the Catalog tree.** Expanding a table no longer lists its columns; a click or Enter opens
  Table info, whose Columns tab shows them. The `GET /api/catalog/columns` route was removed (it served only the
  tree); Table info keeps using `GET /api/catalog/table`.
- **Layers always visible on `spark` and `hudi`.** Both catalog nodes always show `bronze`, `silver` and `gold`, and
  an empty `default` schema is hidden.
- **`tornado` 6.6.1.** The backend dependency was bumped from 6.6 to 6.6.1.

### Fixed

- **Quiet Spark output in the Glue runtime.** The Spark driver now logs only errors, through a log4j2 configuration
  added after any existing `SPARK_SUBMIT_OPTS`, and the kernel relay drops SLF4J lines and JOL warnings, matching the
  local Spark runtime.
- **No "0 rows" on load cells.** The load cells of `glue.ipynb` no longer print an empty "0 rows" result.
- **`landing/` prefix in Notislake.** The MinIO bootstrap now creates `landing/` alongside `bronze/`, `silver/` and
  `gold/`.
- **Exact names in the Catalog.** Layer and `default` names are compared with their exact spelling when the tree
  labels schemas, while the check for an existing `default` schema ignores letter case.

## [0.10.0] - 2026-11-23

Notisbook can now update and uninstall itself from the command line, and a release can be rehearsed on your own Mac
before it is published.

### Added

- **`notisbook update`.** Installs the latest release, or a specific one with `notisbook update --version X.Y.Z`,
  through the release's own `install.sh`. It says "already up to date" when there is nothing newer, refuses to go back
  to an older version so `catalog.db` is never opened by a version that predates it, and only runs `install.sh` when
  its checksum is listed in the release's `SHA256SUMS`.
- **`notisbook uninstall`.** Lists what will be removed and what will be kept, with sizes, and asks
  `Proceed with the uninstall? [y/N]` (only `y` or `yes` confirms; `--yes` skips the question). It removes the app, the bundled MinIO package, the Spark and
  DuckDB environments, the Jupyter kernels and the AWS Glue container of this data folder, and keeps your data:
  the Notislake lake (`minio/data`), its credentials, `catalog.db`, the warehouse folders, your notebooks and your
  preferences, so a later reinstall picks up where you left off. Docker images are left in place.
- **Local release rehearsal.** `./scripts/release.sh --local-install X.Y.Z` runs the same checks as `--dry-run`,
  builds version X.Y.Z and installs it on this Mac from `backend/dist/local-X.Y.Z/`, without committing, tagging,
  pushing or creating a GitHub release. It reuses the MinIO tarball already built (or the one from the latest
  release) and only compiles MinIO when neither is available.

### Changed

- **`install.sh --uninstall` does the full cleanup.** On installs that ship `notisbook uninstall`, the installer hands
  the removal over to it; older installs fall back to the previous behaviour and warn that environments, kernels and
  the container were left behind.
- **`install.sh` is checksummed.** Every release now lists `install.sh` in `SHA256SUMS`, and `release.sh` checks that
  the listed checksum matches the script before publishing.

### Fixed

- **`--port` is refused with `update` and `uninstall`.** Any explicit `--port`, including the default value, is now
  rejected when combined with a subcommand instead of being silently ignored.
- **`notisbook update` reports disk errors.** A `SHA256SUMS` or `install.sh` that cannot be read, or a temporary
  folder that cannot be created, now ends the update with a short error message instead of a Python traceback.
- **Data folder comparison respects case.** `notisbook uninstall` compares data folder paths by identity
  (`os.path.samefile`) instead of lowercasing them, so two folders that differ only in case are not mistaken for
  each other on a case-sensitive volume.
- **Clearer Intel Mac message.** `install.sh` now stops on an Intel Mac with "Notisbook supports Apple silicon only
  (detected x86_64)".
- **Sturdier `/clean` script.** `scripts/clean.py` no longer hangs on a slow `uv cache dir` or uv cache measurement
  (both now time out), keeps the bundled MinIO tarballs in `backend/dist` when `backend/dist/notislake` is missing,
  matches protected paths regardless of letter case, and shows the uv cache size as "≥ X" when part of it cannot be
  read. The list of what it removes is unchanged.

## [0.9.0] - 2026-11-23

Notisbook now supports Apple silicon Macs only: releases ship a single arm64 build of the bundled object store and
Intel Macs are refused at install time.

### Changed

- **Apple silicon only (breaking).** Releases no longer build or publish the Intel (`darwin-amd64`) MinIO tarball,
  the wheel gate only checks `aarch64-apple-darwin`, and the DuckDB runtime only downloads `osx_arm64` extensions.
  `install.sh` stops on an Intel Mac with "Notisbook supports Apple silicon only" before installing `uv`. Intel Macs
  are no longer supported.
- **Rosetta keeps working.** A Python process running under Rosetta on an Apple silicon Mac is detected through
  `sysctl.proc_translated` and still uses the arm64 MinIO binaries and DuckDB extensions, so existing installs that
  run an x86_64 Python keep starting.

## [0.8.0] - 2026-11-23

A Home screen that separates the bundled examples from your own notebooks and guides a first run to a runtime, a
cleanup script for build and release leftovers, and a landing page that presents Spark and DuckDB side by side.

### Added

- **Examples row and first-run setup on Home.** The Home screen shows the bundled sample notebooks in their own row,
  with the kernel and runtime each one needs, and keeps them out of "Your notebooks". While no runtime is installed
  it shows a "Get started" block; afterwards it offers "New notebook" and "Runtimes". Opening an example whose
  runtime is missing takes you straight to that runtime's section in Settings › Runtimes.
- **Runtime deep links.** `/settings?runtime=local`, `/settings?runtime=docker` and `/settings?runtime=duckdb` open
  Settings › Runtimes scrolled to that runtime's section and highlight it once the panels above have loaded.
- **Cleanup script.** `python3 scripts/clean.py` lists build and release leftovers with their sizes and asks before
  deleting: frontend builds, lint, type and test caches, `__pycache__`, copied MinIO tarballs and artifacts of
  versions older than the current one. `--deep` adds `node_modules`, `backend/.venv` and a separate question for
  `uv cache clean`, which can be skipped with `--skip-uv`; `--dry-run` only lists and `--yes` skips the question.
  Git-tracked paths and the MinIO source tree in `backend/dist/notislake` are never touched.

### Changed

- **Engine-agnostic landing page.** The landing page presents Spark (local and AWS Glue) and DuckDB side by side,
  with a DuckDB example tab, a new Metadata section mocking the Catalog info, Table info and Notislake panels, and
  colors synced with the app's light and dark themes, in English and Portuguese.
- **Stacked Home rows on small windows.** The examples and setup rows stack vertically on windows up to 640px wide.

### Fixed

- **Side panels when opening a notebook.** Opening a notebook from Home (a sample, a recent notebook or Browse) or
  creating a new one shows the Catalog, Notislake and Notebooks panels with focus mode off.
- **AWS Glue 5.0 install.** The Docker runtime no longer sends a hidden local folder as `connections_dir`, which made
  the Glue 5.0 install fail with "connections_dir: Pasta não encontrada".
- **"Your notebooks" flicker.** The Home cards and the recents list come from a single samples request per root, so
  "Your notebooks" no longer flickers while two requests race.

## [0.7.0] - 2026-11-23

A DuckDB runtime next to Spark, info panels for tables and catalogs in the Catalog, a monochrome theme with
monochrome SVG icons, and an Appearance screen rebuilt on the Runtimes layout.

### Added

- **DuckDB runtime.** Settings › Runtimes has a DuckDB section that installs DuckDB 2.0.1 as a background job, shows
  its status and extensions, and removes it. The extensions (httpfs, iceberg, avro, excel, sqlite_scanner,
  postgres_scanner and spatial) are downloaded once and checked against SHA-256 hashes, so sessions load them
  offline. A DuckDB session starts with an S3 secret for the local object store and the Notislake Iceberg REST
  catalog attached, and the kernel selector shows the runtime with its own icon. A bundled DuckDB sample notebook
  creates `notislake.bronze`, builds an Iceberg table, exports it to Parquet in `s3a://notislake/landing` and reads
  it back with `read_parquet`.
- **Table info panel.** Clicking a table name in the Catalog (or pressing Enter on it) opens a docked panel with
  Overview, Columns, History and Properties. Delta, Parquet and Hudi tables are read from the catalog, Iceberg tables
  from their `metadata.json` with snapshots and stats, and the panel says whether `DROP` deletes the files: managed
  Delta, Parquet and Hudi tables do, Iceberg tables only drop the registration unless `PURGE` is used.
- **Catalog info panel.** Clicking a catalog name opens a panel with Overview, Config and Namespaces, including exact
  namespace and table counts and the local Spark configuration of that catalog. Sensitive keys, values and URI
  credentials are masked by the server.
- **File-format icons in the trees.** The file tree and the Notislake tree show icons for Parquet, Delta, ORC, Avro,
  CSV, PSV, TSV, JSON and TXT files, and both use the same folder icon.
- **Appearance in the shortcut list.** The keyboard shortcut list includes Cmd+, (Ctrl+, elsewhere) for Appearance.

### Changed

- **Monochrome theme.** Light mode is white with black lines and text, and dark mode uses `#2d2d2b`, `#4a4a47` and
  `#f2f1ec`. The green and red status colors and the syntax colors are brighter in both themes while text keeps
  WCAG AA contrast, scrollbars are hidden while scrolling still works, and the active cell has its own background.
- **Monochrome SVG logos.** The runtime selector, Catalog, file tree and Notislake root draw Spark, Iceberg, Hudi,
  S3, Delta, Parquet and Glue as monochrome SVG icons in the text color instead of PNG logos, and the landing page
  uses the same icons.
- **Cell languages follow the kernel.** The cell language menu only offers the languages the active kernel can run,
  labeled Python, Spark SQL and DuckDB, and the HTML report uses the same labels.
- **Panels sized to their content.** The Notebooks panel opens at 256px and widens to fit the longest name, up to
  600px or half the window, until it is resized by hand; a double click on its edge hands sizing back. Table info
  keeps identifiers and paths on one line and widens between 400px and 45% of the window.
- **Appearance screen on the Runtimes layout.** Settings › Appearance now uses the centered Fonts and Preview blocks
  of Runtimes, with font comboboxes grouped into Bundled and System, pending and invalid badges, and Cancel and
  Apply buttons. The ISPF command line is gone, the keyboard shortcuts still work, and Reset to defaults only fills
  the fields until Apply is pressed.
- **Leaner Catalog rows.** Catalog tree rows no longer show the table format and MANAGED/EXTERNAL label, which moved
  to the table info panel.

### Fixed

- **Unavailable cell languages on R and Julia kernels.** Running a cell in a language the kernel does not support
  now returns an error output instead of sending Python code that broke non-Python kernels.
- **Appearance shortcuts.** F1, F3, F4 and Esc only act while focus is inside the Appearance page and F12 is no
  longer intercepted, while F5 and Cmd+S (Ctrl+S elsewhere) always apply instead of reloading the page or opening
  the browser's save dialog.
- **Kernel selector.** The technical kernel name stays visible when two runtimes share a display name, and messages
  about a missing runtime point to Settings › Runtimes.
- **Catalog info after deleting a schema.** The catalog info panel reloads once after a schema is deleted.
- **Notebooks panel on window resize.** The Notebooks panel refits its width when the window is resized and once web
  fonts finish loading.
- **Light theme states.** The active state is distinct from hover in the light theme, and a running Spark job keeps
  its highlighted background.

## [0.6.0] - 2026-11-22

A Settings menu with an Appearance screen to pick the interface, code and markdown fonts, and "Runtimes" as the
name for the place where Spark and AWS Glue runtimes are managed.

### Added

- **Settings menu with an Appearance screen.** A new Settings menu, between Run and Help, opens Appearance
  (Cmd+, on macOS, Ctrl+, elsewhere) and Runtimes. The ISPF-style `/settings/appearance` screen chooses the
  Interface, Code cell (and outputs) and Markdown fonts with a live preview, and F5 applies the choice. It is kept
  only in the browser's local storage, under `notisbook.appearance`, and applied before the first render; without
  a saved choice the interface looks exactly as before. Markdown cells being edited use the Markdown font for text
  and the Code font for inline and fenced code.
- **System fonts in the font picker.** On macOS the font list shows the installed font families next to the
  bundled ones, grouped into Bundled and System and each drawn in its own font; a click or F4 opens it. The list
  comes from a new read-only `GET /api/appearance/system-fonts` route, which asks the system once (with a 5-second
  timeout) and caches the result. On other systems, or if the query fails, the picker offers the bundled fonts and
  accepts a typed name. Font names containing backslashes are rejected.

### Changed

- **"Spark environments" is now "Runtimes".** The area that manages Spark and AWS Glue runtimes is called Runtimes
  throughout the interface and is reached from Settings › Runtimes, which is also where backend error messages now
  point. The kernel selector drops its duplicate "Manage environments…" item and hides the technical kernel name,
  showing it as a muted suffix only when two runtimes share the same display name. Routes, URLs and API paths are
  unchanged.

### Fixed

- **Full font names in the font list.** The font list sizes itself to its content within the settings panel, never
  scrolls sideways and shows each name in a tooltip, so long family names are no longer cut mid-word.

## [0.5.0] - 2026-11-20

A retro terminal look in VT323, `echo(df)` for showing DataFrames, a button to clear every output, and a steadier
home screen.

### Added

- **Clear all outputs.** The kernel toolbar has a "Clear all outputs" button that empties the outputs of every code
  cell in one step. Execution counts and each cell's run time and status are kept, and the button is disabled while
  a cell is running or queued.

### Changed

- **`echo(df)` replaces `display(df)` in cells.** DataFrames are now shown with `echo(df)`, which also takes a row
  limit such as `echo(df, n=50)`; `display` is no longer available in cells. The bundled sample notebooks use
  `echo`, and exporting to a Databricks `.py` file turns `echo(...)` back into `display(...)` without the `n=`
  argument, skipping occurrences inside strings and comments.
- **VT323 interface.** The interface uses the VT323 pixel font, scaled to 140% so it stays readable, and the brand
  mark, favicon and panel and focus-mode icons are redrawn as pixel art. Cell code, outputs and code inside markdown
  use VT323 too, without synthesized bold or italic; markdown prose stays in Roboto, now with real 600 and 700
  italics.
- **Landing page as a Data Workstation.** The landing page presents Notisbook as a 1970s-style Data Workstation
  running Spark, with VT323 for the brand, headings and terminal and Monocode for body text.

### Fixed

- **Blank screen in focus mode.** Turning on focus mode while browsing notebooks with no tab open no longer leaves
  an empty screen; it returns to the home screen.
- **Browse from a folder link.** Opening `/tree/<folder>`, directly or through "Browse notebooks…", expands the
  notebook tree down to that folder.
- **Recent notebooks across browser tabs.** Recent notebooks are shared between tabs instead of one tab
  overwriting the other's list, and they stay in memory for the session when the browser blocks local storage.
- **Missing recent notebooks.** Opening a recent notebook that no longer exists removes it from the list and returns
  to the home screen, instead of listing the whole folder first or leaving a broken tab open.

## [0.4.0] - 2026-11-20

A redesigned interface with a single top bar and framed cells, keyboard-driven cell runs, and a public landing page.

### Added

- **Landing page.** A static landing page in English and Portuguese, under `site/`, presents the persistent
  catalog with Spark, Delta, Iceberg and Hudi, the AWS Glue 5.0 Docker runtime and the local notislake (MinIO). It
  ships its fonts and icons locally, loads no external resources and is published to GitHub Pages on every push
  to `main`.
- **Run and advance with Shift+Enter.** Shift+Enter runs a code cell (or renders a markdown one) and moves the
  cursor into the next code cell below, skipping markdown cells and creating a new code cell at the end when there
  is none. Cmd+Enter (Ctrl+Enter on Windows and Linux) runs the cell and keeps the cursor in it.
- **Runtime icon and version in the kernel selector.** The selector shows the Spark or AWS Glue icon with the
  runtime version, such as `3.5.9` for Spark or `5.0` for AWS Glue, and the kernel state as a small square: green
  when idle, gray while busy, red on error. The full state is in the tooltip and the accessible label, and each
  environment in the list shows its icon. Other kernels keep their full display name.

### Changed

- **Single top bar.** The header and the tab bar are merged into one bar: the colored N mark with the wordmark,
  then the open notebooks, each with a small square that is green when active. The File, Edit, View, Run and Help
  menus appear on hover or click of the mark and close with Escape or a click outside. The save state, kernel
  controls (selector, run all, interrupt, restart and "Restart and run all") and panel toggles stay on the right.
- **Reorganized sidebars.** The Notislake card moves to the left sidebar under the Catalog, leaving Notebooks
  alone on the right. Notislake shows the `s3a://` root and always lists `landing`, `bronze`, `silver` and `gold`
  in that order, even before a prefix exists; Catalog schemas follow the same order and show per-format table
  icons. Machine usage moves to the shortcut bar at the bottom.
- **Framed cells.** Each cell has a thin border that strengthens on the active cell, a header with the language
  on the left and the run status, interrupt and cell menu on the right, and a dashed rule before the output. Line
  numbers, the header run button and the blue edge on the cell being edited are gone, and the notebook scrollbar
  is hidden while scrolling still works by wheel, trackpad and keyboard.
- **Blue accent and colored syntax.** The accent color is now blue, syntax highlighting is colored in both dark
  themes, and the add-cell bar is always visible, with a small green square in its "code" and "markdown" buttons.

### Fixed

- **Stale run status after a language change.** A cell's run status is cleared when its language changes.

## [0.3.0] - 2026-11-19

Quieter cell output: Spark keeps its log noise to itself, and package downloads show up as a short list.

### Added

- **Spark package summary.** When a notebook sets `spark.jars.packages` (for example with
  `configure_spark_with_delta_pip`), the cell no longer shows the whole Ivy resolution log. It shows one block,
  "📦 Pacotes Spark", with one line per resolved package, such as `io.delta:delta-spark_2.12:3.3.3`, and where it
  came from (`central` or the local cache). If a package cannot be resolved, the full log is shown together with
  the error.

### Changed

- **Only errors, prints and results in cell output.** Spark `WARN` and `INFO` log lines, such as plan truncation
  warnings, no longer appear under the cells; Spark `ERROR` lines still do. The "Setting default log level"
  message at session start is gone in the local runtime. To see warnings again in a session, run
  `spark.sparkContext.setLogLevel("WARN")`; the level you set is kept for the rest of the session.
- **Requirements before installation.** The README lists the system requirements before Quick start, including
  the AWS Glue 5.0 base image (`public.ecr.aws/glue/aws-glue-libs:5`, pinned by digest) to pull before using the
  Docker runtime.

## [0.2.0] - 2026-11-19

A cleaner start screen with your recent notebooks, and sample notebooks that show the notislake lakehouse layout.

### Added

- **Recent notebooks on the start screen.** With no tab open, Notisbook shows only the brand, "New notebook" and
  the five most recently opened notebooks, each with its full path on disk. Recents are kept per notebooks folder,
  drop files that no longer exist and follow renames and deletes made in the file browser. A "Browse notebooks…"
  link opens the Notebooks panel.

### Changed

- **Start screen without the app chrome.** The full interface appears once a notebook is open; with tabs open, the
  start screen is shown inside it so your notebooks stay visible. The "Open notebooks" button was removed.
- **New brand mark and tagline.** The start screen shows the app icon in color, the "notisbook" wordmark and the
  tagline "Process anything. Locally.", which also replaces "Spark it up locally." in the header.
- **Sample notebooks write external tables to notislake.** The Delta, Hudi, Iceberg and Glue samples now register
  only external tables in the `bronze` schema, with their files in `s3a://notislake/bronze/<table>_files`, and can
  be run again without errors. The Glue sample was reduced to a single Delta table, in the same format as the
  others. Samples are copied only on the first run, so existing installations keep their current notebooks.

### Fixed

- **Sample notebooks on a fresh install.** The samples no longer query tables they do not create, so every cell
  runs on a new installation.

## [0.1.0] - 2026-11-17

First public release of Notisbook: local Spark notebooks for macOS, with versioned Spark environments and a local
lakehouse in one browser UI.

### Added

- **Notebook editor.** Browser UI for `.ipynb` notebooks in a local folder, with Python, Spark SQL and DuckDB SQL
  cells run in Jupyter kernels. The first run seeds the notebooks folder with Delta, Hudi, Iceberg and Glue samples.
- **Versioned Spark environments.** Each Spark version is installed in its own isolated environment (Python 3.12
  via `uv`, `pyspark`, `ipykernel`, `duckdb`) and registered as a kernel. A failed reinstall keeps the previous
  environment.
- **Delta Lake, Apache Iceberg and Apache Hudi.** A bundle matrix per Spark line (3.5 and 4.1) pins the Delta,
  Iceberg, Hudi and Hadoop/S3A jars, each verified by sha256.
- **Automatic JDK selection.** Picks a JDK per Spark line (17 for Spark 3.x; 21 or 17 for Spark 4.x) and writes
  it to the kernelspec.
- **Persistent table catalog.** Tables created by notebooks are registered in a local SQLite catalog and shown in
  the Catalog panel without an open Spark session. Iceberg tables live in a separate `iceberg` catalog.
- **notislake: local MinIO integration.** A local MinIO, started and supervised by Notisbook, serves the
  `notislake` bucket with `bronze`, `silver` and `gold` layers. The schema decides the layer, and a write to the
  wrong layer fails before any data is written. A manual S3 endpoint can be configured instead.
- **AWS Glue 5.0 runtime (Docker).** Optional runtime based on the AWS Glue 5.0 image, with Delta and Iceberg,
  running in a local container. The image is built once from Settings: it downloads the AWS base image and needs
  about 15 GiB of free disk space. The container reaches the catalog only through the backend API.
- **Library management.** Install, upgrade and remove Python libraries in a Spark environment from the UI, with
  `uv pip`.
- **Export.** Notebooks export to `.py` (Databricks notebook source), `.ipynb` and an HTML report without
  JavaScript.
- **Local-only access.** The backend binds to `127.0.0.1` only, with a random token per startup, `Host`/`Origin`
  checks and a strict CSP with sanitized HTML outputs.
- **One-line installer.** `install.sh` verifies the sha256 of every release asset, installs Notisbook with
  `uv tool` and places the bundled MinIO; running it again updates, and `--uninstall` keeps your data.
