# Arquitetura do Notisbook

Este documento descreve a estrutura observada no código do repositório `Notisbook-app` (versão `0.16.0` em `backend/pyproject.toml`). Caminhos curtos como `kernels/service.py` são relativos a `backend/src/notisbook/`. O que é inferência está marcado como tal; desempenho, carga e topologia de produção não são estabelecidos pelo código.

## 1. Visão geral

O Notisbook é uma aplicação **local, de usuário único, para macOS em Apple silicon** (`platform_support.py`). Um único processo Python (FastAPI + Uvicorn) serve a SPA React embutida e a API HTTP/WebSocket, gerencia kernels Jupyter, instala runtimes, mantém o catálogo de tabelas em SQLite e supervisiona um servidor de object storage S3 local (**RustFS**). Tudo escuta só em `127.0.0.1`.

Diagramas (fonte Mermaid):

| Vista | Arquivo |
|---|---|
| Contexto | [docs/arch/context.mmd](arch/context.mmd) |
| Containers | [docs/arch/container.mmd](arch/container.mmd) |
| Componentes do backend | [docs/arch/component.mmd](arch/component.mmd) |
| Implantação (máquina local) | [docs/arch/deployment.mmd](arch/deployment.mmd) |
| Fluxo de dados de uma escrita de tabela | [docs/arch/data-flow.mmd](arch/data-flow.mmd) |

## 2. Estrutura do repositório

| Caminho | Conteúdo |
|---|---|
| `backend/src/notisbook/` | Pacote Python: servidor, API, kernels, runtimes, catálogo, storage, exportação, manutenção |
| `frontend/src/` | SPA React 19 + zustand + CodeMirror 6, compilada pelo Vite |
| `scripts/` | `release.sh`, `build_release.py`, `build_storage.py`, `clean.py` |
| `install.sh`, `start.sh` | Instalador de release e lançador de desenvolvimento |
| `site/`, `.github/workflows/pages.yml` | Página estática publicada no GitHub Pages (único workflow de CI) |

## 3. Processo e servidor

- **CLI** (`__main__.py`): `notisbook [--port N] [--root DIR] [--no-browser]`, ações exclusivas `--check-storage`, `--stop-running`, `--install-default-runtimes`, `--runtimes-summary`, `--seed-samples [--if-missing]` e subcomandos `update [--version X.Y.Z]` e `uninstall [--yes]`.
- **Endereço:** `HOST = "127.0.0.1"`, sem forma de configurar (`config.py:10-11`); porta padrão `8765` (`config.py:12`). O socket é pré-ligado antes do Uvicorn e a aplicação sai com código 1 se a porta estiver ocupada (`__main__.py:304-319`).
- **Pasta de dados:** `$NOTISBOOK_HOME` ou `~/.notisbook` (`config.py:22-25`); pasta padrão de notebooks `<home>/notebooks` (`config.py:17-19`). A raiz de notebooks resolve por `--root` (fixa na interface) > preferência salva > padrão (`__main__.py:_resolve_root`).
- **Ordem de subida** (`__main__.py:_serve`): cria o home → garante `catalog.db` → onboarding (exemplos) → resolve a raiz → encerra instância anterior de outra versão → liga o socket → sobe o storage → grava `run/backend.json` → `uvicorn.Server.run`.
- **Encerramento:** para os containers próprios (sem removê-los), para o storage e remove o registro (`__main__.py:400-414`). SIGTERM/SIGHUP disparam o encerramento ordenado.
- **App FastAPI** (`app.py`): sem rotas de OpenAPI/docs (`docs_url=None, redoc_url=None, openapi_url=None`); toda resposta leva o cabeçalho `X-Notisbook: 1`, usado por `start.sh` e pela sonda de ciclo de vida para reconhecer o serviço. A SPA é montada por último (`static.py`).
- **Troca de versão** (`api/lifecycle.py`): `<home>/run/backend.json` (0600) guarda `{pid, port, version, token}`. Uma instância viva de outra versão recebe `POST /api/lifecycle/shutdown` com o token do registro e tem até 60 s para sair; a mesma versão viva é recusada.

## 4. Segurança e acesso local

| Controle | Implementação | Evidência |
|---|---|---|
| Só loopback | Servidor e storage ligados em `127.0.0.1` | `config.py:10-11`, `notislake/storage_engine.py`, `notislake/ports.py` |
| Token da interface | Gerado por processo (`token_urlsafe(32)`); aceito como Bearer, cookie `notisbook_token` ou `?token=`, que vira cookie `HttpOnly`/`SameSite=Strict` | `config.py:64`, `security.py:31-47` |
| Anti DNS rebinding | Cabeçalho `Host` precisa estar na allowlist; WebSockets também conferem `Origin` | `security.py:109-137` |
| Credenciais disjuntas | Token da UI, token de runtime por sessão (Docker/DuckDB, em memória) e token de ciclo de vida são independentes | `security.py:1-6,65-106`, `api/lifecycle.py` |
| Log de acesso | Desligado, porque o token trafega em `?token=` na primeira carga | `__main__.py:387-395` |
| CSP da SPA | `default-src 'self'` com `frame-ancestors 'none'`, `object-src 'none'` | `static.py:10-16` |
| Saídas de células | DOMPurify + Shadow DOM; imagens (inclusive SVG) só como `data:` em `<img>`; `dangerouslySetInnerHTML` restrito a `components/outputs/` | `frontend/src/components/outputs/` |
| Relatório HTML exportado | Sem JavaScript, sanitizado com `nh3`, CSP restritiva | `export/html_report.py`, `api/export.py` |
| Segredos | Credencial do storage só no `env` do processo filho; variáveis `RUSTFS_*` herdadas são removidas; `repr` mascara segredos | `notislake/supervisor.py`, `notislake/credentials.py` |

No frontend, o token é trocado por cookie em `/api/health?token=`, mantido só em memória e retirado da URL (`frontend/src/api/auth.ts`). Esses controles são configurados no código; não substituem a segurança do próprio sistema operacional do usuário.

## 5. Kernels e protocolo

- **Gerência:** `jupyter_client` (`AsyncKernelManager`) isolado em `kernels/service.py`. Só kernelspecs de `<home>/kernels` são listados ou lançados; kernels de terceiros ficam de fora.
- **Protocolo WebSocket v1** (`kernels/protocol.py`): canal `/api/sessions/{id}/channel`; cliente envia `execute`, `interrupt`, `restart`; servidor envia `status`, `execute_input`, `output`, `clear_output`, `execute_reply`, `error`. Códigos de fechamento 4404 (sessão desconhecida) e 4409 (conexão substituída).
- **Linguagens por kernel** (`kernels/service.py:217-223`), recusadas no backend quando não permitidas:

| Kernel | Células |
|---|---|
| Spark local | python, sql, duckdb |
| DuckDB | python, duckdb |
| Docker (Glue) | python, sql |

- **Módulos ocultos:** uma execução silenciosa instala `_notisbook_display` (células SQL, `display`/`echo`, limite de 1000 linhas) e `_notisbook_catalog` (hook de catálogo) no kernel (`kernels/sql_cell.py`, `kernels/catalog_hook.py`). Segredos trafegam só dentro do literal do código injetado, nunca em variáveis de ambiente ou argv.
- **Limite de saída:** 1 MB de stream por célula, depois aviso de truncamento.

## 6. Runtimes

### Spark local (`spark/`)
- Ambientes **imutáveis e versionados** em `<home>/envs/spark-<versão>-<hash>`, criados com `uv` (Python 3.12). Falha na instalação descarta o ambiente novo e preserva o anterior.
- Versão padrão `4.1.4` (`runtimes/defaults.py`); oferta da linha 3.5 e linhas ≥ 4.0 a partir do PyPI.
- **Matriz de formatos** com SHA-256 por jar (`spark/bundles.py`): linhas `3.5` e `4.1` têm Delta, Iceberg e Hudi; outras linhas recebem só S3A.
- **Conector S3A** escolhido pela versão do Hadoop embutida no pyspark (3.3.4, 3.4.1, 3.4.2, 3.5.0); versão desconhecida falha fechada.
- **JDK:** Spark 3 → 17; demais → 21, depois 17 (`spark/prereqs.py`).
- **Cache de jars** endereçado por conteúdo em `<home>/jars/<sha256>/`, somente leitura, com coleta por referência (`spark/jar_cache.py`).

### DuckDB (`runtimes/duckdb/`)
- Ambiente próprio `<home>/envs/duckdb-<versão>-<hash>`; versão padrão `2.0.1`.
- Extensões (`httpfs`, `iceberg`, `avro`, `excel`, `sqlite_scanner`, `postgres_scanner`, `spatial`) baixadas uma vez com dois hashes e carregadas **offline**, com autoinstall desligado (`runtimes/duckdb/extensions.json`, `installer.py`).
- Lê o catálogo Iceberg pelo endpoint REST do backend (`ATTACH 'notislake' (TYPE iceberg, ENDPOINT 'http://127.0.0.1:<porta>/iceberg')`).

### AWS Glue 6.0 em Docker (`runtimes/docker/`, `runtimes/glue/Dockerfile`)
- Imagem `notisbook/glue:6.0` sobre `public.ecr.aws/glue/aws-glue-libs:6.0` fixada por digest; container persistente `notisbook-glue` com `--network host`, `--cap-drop ALL`, `no-new-privileges`, tmpfs `/run/notisbook` e labels `notisbook.owner`/`notisbook.runtime`/`notisbook.home`.
- Montagens no mesmo caminho dos dois lados, limitadas a pastas dentro de `$HOME` (sem `.aws`, `.ssh`, a pasta de dados etc.). O container nunca enxerga `catalog.db` nem `~/.aws`.
- O container alcança o backend por `host.lima.internal` (Docker via Colima/Lima — `config.py:13-14`). O catálogo Glue é respondido pelo backend em `/glue`, autenticado com SigV4 (access key = id da sessão, secret = token de runtime).

## 7. Catálogo de tabelas

- **Um arquivo SQLite** `<home>/catalog.db` em WAL (`catalog/store.py`) com três famílias: `nb_*` (registro próprio de Delta/Parquet/Hudi e fila de remoção), `iceberg_*` (compatível com o `JdbcCatalog` do Iceberg) e `glue_*` (bancos, tabelas e partições do catálogo Glue).
- Um banco novo nasce com os schemas `default`, `bronze`, `silver` e `gold` em `s3://notisbook-managed/<schema>`.

| Runtime | Delta / Parquet / Hudi | Iceberg |
|---|---|---|
| Spark local | `spark_catalog` (DeltaCatalog em memória, reidratado de `nb_tables`) | catálogo nomeado `iceberg`, JDBC sobre `catalog.db` |
| Glue (Docker) | `spark_catalog` via Glue → backend `/glue` | `glue_catalog` → backend `/glue` |
| DuckDB | — | `notislake` via Iceberg REST → backend `/iceberg` |

- **Backend como servidor de catálogo:** Iceberg REST em `/iceberg` (commits com `pyiceberg` e compare-and-swap; tokens de Glue recusados), API compatível com Glue em `/glue` e `/api/runtime-catalog` para os hooks de kernels Docker.
- **Regras de destino** (`notislake/locations.py`, `catalog/registry.py`), checadas no kernel antes da escrita e de novo no registro:
  - tabela gerenciada (sem `LOCATION`) → `s3a://notisbook-managed/<schema>/<tabela>`;
  - tabela externa → qualquer outro bucket, sem sobrepor outra tabela nem pasta com remoção pendente;
  - nome `<schema>.<tabela>` único entre os três catálogos;
  - o tipo (MANAGED/EXTERNAL) é **derivado da location**, não declarado pelo cliente.
- **Remoção:** o backend nunca apaga arquivos. DROP de tabela gerenciada enfileira a pasta em `nb_pending_deletions`; kernels Spark/Glue drenam a fila entre células, reconferindo o uso.
- **Esquema `s3://`:** aceito como sinônimo na entrada; a forma interna gravada é sempre `s3a://`. `s3n://` é recusado.

## 8. Storage local (RustFS)

- **Motor:** RustFS `1.0.7`, definido no bloco `engine` de `notislake/storage_manifest.json` (schema 3); `notislake/storage_engine.py` monta o perfil a partir dele e o resto do código fala só em "storage". A versão é fixa: o docstring registra que o motor não suporta rollback e só certifica upgrade de versões adjacentes, então cada atualização é tratada como migração.
- **Pacote:** tarball `notisbook-storage-1.0.7-darwin-arm64.tar.gz` gerado por `scripts/build_storage.py` a partir do ZIP oficial do RustFS (SHA-256 conferido) e reempacotado de forma determinística. É procurado em `$NOTISBOOK_STORAGE_DIST` ou em `${XDG_DATA_HOME:-~/.local/share}/notisbook/notislake`; tarball e binário são conferidos contra o manifesto antes de instalar em `<home>/storage/bin/rustfs-1.0.7` (`notislake/binary.py`).
- **Layout** (`notislake/paths.py`): `<home>/storage/{bin, data, logs, run, credentials.json}`.
- **Supervisor** (`notislake/supervisor.py`):
  - um único supervisor por home via `flock` em `storage/run/notislake.lock` (o mesmo lock é usado por `--install-default-runtimes` e `uninstall`);
  - credencial root gerada uma vez (`storage/credentials.json`, 0600), passada só no `env` do processo;
  - duas portas livres em loopback (API e console), com até 3 tentativas;
  - prontidão em `/health/ready` em até 30 s;
  - reinício com backoff 1, 2, 4, 8, 16 s; após 5 falhas seguidas o estado vai a `failed` (`crash_loop`), com botão **Retry** na interface;
  - órfãos de execuções anteriores são encerrados via pidfile e varredura `psutil`.
- **Buckets** (`notislake/bootstrap.py`): na primeira subida, `notislake` com as pastas vazias `landing/`, `bronze/`, `silver/`, `gold/` (só organização; o catálogo não as impõe); a cada subida, o bucket reservado `notisbook-managed` é garantido.
- **Conexão manual:** `<home>/notislake-connection.json` (0600) aponta para um endpoint S3 externo e tem precedência sobre o storage local (`notislake/objectstore.py`). Nesse modo o painel é só leitura.
- **Credenciais por sessão** (`notislake/sparkconf.py`): os runtimes nascem com padrões S3A **fechados** (endpoint morto `http://127.0.0.1:1`, credencial anônima) e recebem a conexão real por sessão, depois do `getOrCreate`. No modo automático as chaves `fs.s3a.*` são globais; no manual, só por bucket para `notislake` e `notisbook-managed`.
- **Interface:** card **Storage** no Explorer com árvore `s3://<bucket>`, criação/remoção de buckets e pastas (só no modo local), cópia da credencial e item **Storage console**, que abre o console do RustFS em `http://127.0.0.1:<porta>/rustfs/console/` (`frontend/src/components/data/FilesSection.tsx`, `api/notislake.py`).
- **Layout anterior de storage:** não há migração no código atual. O supervisor só olha `<home>/storage/`; um home com o layout anterior recebe storage vazio e os dados antigos ficam onde estavam, sem leitura nem remoção (inferência a partir da ausência de código e do commit `ba6c391`).

## 9. Notebooks, arquivos e exportação

- **Notebooks** (`notebooks/store.py`): armazenamento confinado a uma raiz; rejeita caminhos absolutos, `..` e symlinks que escapam; grava `.ipynb` (nbformat ≥ 4.5) de forma atômica. Mutações conferem `X-Notisbook-Root-Generation` e respondem 409 `root_changed` se a raiz mudou.
- **Navegador de arquivos** (`files/`): lista metadados por caminho absoluto; remoção de pasta só dentro do home do usuário ou de volumes, recusando pastas protegidas, a pasta de dados, a raiz ativa e pastas usadas por tabelas. Seletor nativo via `osascript`.
- **Exportação sem estado** (`api/export.py`): o notebook vem no corpo (até 50 MiB) e é renderizado em memória como `.py` (formato de fonte Databricks), `.ipynb` ou HTML.
- **Jobs** (`jobs.py`): registro em memória (até 100 jobs, 10 000 eventos por job) de instalações; o WebSocket `/api/jobs/{id}/events` reenvia o log acumulado e segue ao vivo.

## 10. Frontend

React 19, zustand, CodeMirror 6, `marked`, DOMPurify e `ansi_up`, compilados pelo Vite (`frontend/package.json`). Estrutura: `api/` (clientes HTTP por domínio), `ws/` (sockets com backoff), `state/` (stores zustand) e `components/` (`shell`, `notebook`, `kernel`, `outputs`, `data`, `files`, `spark`, `settings`, `appearance`). O Explorer empilha os cards de notebooks, **Storage** e catálogo; Configurações → Runtimes instala Spark local, DuckDB ou Docker Glue. No desenvolvimento, o Vite (porta 5173) faz proxy de `/api` para `127.0.0.1:8765` e recusa upgrades WebSocket com `Origin` alheio.

## 11. Distribuição e operação

- **Pacote:** wheel `notisbook` (hatchling) com o frontend embutido em `_frontend`; Python ≥ 3.12; licença Apache-2.0.
- **Instalação** (`install.sh`): macOS Apple silicon; `uv tool install --managed-python --no-build` com constraints fixadas; todos os assets conferidos por `SHA256SUMS`; pacote do storage copiado para `~/.local/share/notisbook/notislake` e verificado com `notisbook --check-storage`; numa instalação nova, runtimes padrão e exemplos.
- **Atualização** (`maintenance/update.py`): baixa `install.sh` e `SHA256SUMS` por HTTPS, confere o hash e reexecuta o instalador; downgrade é recusado porque `catalog.db` pode ter schema mais novo.
- **Desinstalação** (`maintenance/uninstall.py`): remove container e kernelspecs do home, `envs/`, `jars/`, `storage/{bin,logs,run}`, `run/` e o pacote do storage; **preserva** `storage/data`, `storage/credentials.json`, `catalog.db`, notebooks, preferências e conexão manual.
- **Release** (`scripts/release.sh`): a partir de `main` sincronizada; atualiza versões, commita `chore(release): vX.Y.Z`, cria a tag, gera wheel, constraints e pacote do storage, faz o push e publica a release no GitHub com `SHA256SUMS` e `install.sh`. Modos `--dry-run` e `--local-install` para teste.
- **CI:** só o deploy do `site/` no GitHub Pages; não há workflow de testes ou build.

## 12. Resiliência e limites conhecidos

- Supervisor do storage com reinício e backoff limitado; falha persistente fica visível na interface com **Retry**.
- Reinício de kernel reabre a conexão S3 **antes** de matar o kernel antigo; se falhar, o reinício é recusado e o kernel continua rodando.
- Jobs e tokens de runtime vivem só em memória e somem ao reiniciar o processo.
- Plataforma única: o manifesto do storage e o das extensões DuckDB só têm entrada para `darwin-arm64`/`osx_arm64`.
- Latência, throughput e limites de volume de dados: não identificados no código analisado.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
