# Notisbook

Notisbook is a local notebook UI with a Spark environment manager, built for people who develop data pipelines on a Mac and want a complete lakehouse running on their own machine: `.ipynb` notebooks, Spark/PySpark, DuckDB and AWS Glue (via Docker) kernels, a local S3 storage (RustFS) and a catalog of Delta, Iceberg, Hudi and Parquet tables — no cloud and no shared server.

## The Problem It Solves

Building a local environment that behaves like a lakehouse usually means wiring several pieces together by hand: a Spark version that matches the JDK, Delta/Iceberg/Hudi jars that match the Spark line, the right S3A connector for the Hadoop version, an S3-compatible object storage, a metadata catalog and a notebook editor. Each piece has its own version, credential and configuration, and a bad combination only shows up at runtime.

Notisbook packages those choices: it installs runtimes with pinned versions and hashes, starts and supervises the local storage, keeps a single catalog of tables and provides a local web UI to write and run notebooks.

## How It Works (concept)

- **One local app, one process:** the `notisbook` command starts a server on `127.0.0.1` that serves the web UI and the API, and opens the browser already authenticated with a token generated on every run.
- **Isolated, versioned runtimes:** each runtime (local Spark, DuckDB, AWS Glue 6.0 on Docker) is installed in its own immutable environment, with Jupyter kernels registered only for Notisbook.
- **Local S3 storage:** Notisbook starts and watches a RustFS server bound to loopback only, with a locally generated credential. Buckets show up in the **Storage** panel as `s3://<bucket>`. You can also point to an external S3 endpoint (manual connection).
- **Single catalog:** tables created by notebooks are registered in a local catalog; the catalog panel shows catalogs, schemas and tables without a running kernel.
- **Destination rules:** managed tables live in the reserved `notisbook-managed` bucket; external tables can live in any other bucket. Writes that would break these rules are refused before anything is written.

## Benefits

- Reproducible environment: pinned versions and SHA-256 hashes for runtimes, jars, DuckDB extensions and the storage package.
- Nothing is exposed to the network: the server and the storage listen only on `127.0.0.1`.
- User data (lake, catalog, notebooks and preferences) is kept on uninstall.
- One place for notebooks, storage and catalog, installed and updated from the command line.

Productivity or performance gains are not measured in the code and are not claimed here.

## Use Cases

- Develop and test PySpark notebooks with Delta Lake, Apache Iceberg or Apache Hudi before moving them to the cloud.
- Validate jobs on the AWS Glue 6.0 runtime locally, with the Glue catalog served by Notisbook itself.
- Explore data with DuckDB reading the same Iceberg tables as the local catalog.
- Organize files in a local lake with the `landing/`, `bronze/`, `silver/` and `gold/` folders created in the `notislake` bucket.
- Export notebooks as `.ipynb`, `.py` (Databricks source format) or a static HTML report.

## Who It Is For

Data and analytics engineers working on a **Mac with Apple silicon** (the only supported platform) who want a local lakehouse for development.

## Quick Start

Requirements: macOS on Apple silicon. For Spark runtimes, a JDK 17 or 21; for the AWS Glue runtime, Docker (for example, Colima) running.

Install from the latest published release:

```bash
curl -LsSf https://github.com/ROM-mm/Notisbook/releases/latest/download/install.sh | sh
```

The installer uses `uv tool` with Python 3.12, checks the SHA-256 of every downloaded file, installs the storage package into `~/.local/share/notisbook/notislake` and, on a fresh install, installs the default runtimes (DuckDB and local Spark) and the sample notebooks.

To open the app:

```bash
notisbook
```

To develop from source, `./start.sh` at the repository root builds the frontend when needed, builds the storage package and starts the backend with `uv run` (requires `uv`, `node` and `npm`).

## Usage Examples

```bash
notisbook --port 9000 --no-browser   # another port, without opening the browser
notisbook --root ~/my-notebooks      # pin the notebooks folder for this run (the UI cannot change it)
notisbook --check-storage            # verify the storage package in a temporary folder
notisbook --runtimes-summary         # list the installed Spark and DuckDB runtimes
notisbook update                     # update to the latest release (--version X.Y.Z picks another; downgrades are refused)
notisbook uninstall                  # remove the app; keeps your data
```

In a notebook on the local Spark runtime, tables without `LOCATION` go to the managed bucket and `s3://` paths are accepted:

```python
spark.sql("CREATE TABLE bronze.sales (id INT, amount DOUBLE) USING delta")
spark.read.parquet("s3://notislake/landing/sales/")
```

## Where to Find More Details

- [Changelog](CHANGELOG.md)
- [Contributing](CONTRIBUTING.md)
- [Security](SECURITY.md)

## License

Apache License 2.0 — see [LICENSE](LICENSE).

---

**Author:** Romerito Morais

**Version:** 20261130191730

**Date:** 2026-11-30 19:17:30

**SKILL:** Document
