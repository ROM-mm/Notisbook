# Notisbook

Notisbook é uma interface local de notebooks com gerenciador de ambientes Spark, pensada para quem desenvolve pipelines de dados no Mac e quer um lakehouse completo rodando na própria máquina: notebooks `.ipynb`, kernels Spark/PySpark, DuckDB e AWS Glue (via Docker), um storage S3 local (RustFS) e um catálogo de tabelas Delta, Iceberg, Hudi e Parquet — tudo sem nuvem e sem servidor compartilhado.

## Problema que Resolve

Montar um ambiente local fiel a um lakehouse costuma exigir a combinação manual de várias peças: versão de Spark compatível com a JDK, jars de Delta/Iceberg/Hudi casados com a linha do Spark, o conector S3A certo para a versão do Hadoop, um object storage compatível com S3, um catálogo de metadados e um editor de notebooks. Cada peça tem sua própria versão, credencial e configuração, e um erro de combinação só aparece em tempo de execução.

O Notisbook empacota essas escolhas: instala runtimes com versões e hashes fixados, sobe e supervisiona o storage local, mantém um catálogo único das tabelas e entrega uma interface web local para escrever e executar os notebooks.

## Como Funciona (conceito)

- **Uma aplicação local, um processo:** o comando `notisbook` sobe um servidor em `127.0.0.1` que serve a interface web e a API, e abre o navegador já autenticado com um token gerado a cada execução.
- **Runtimes isolados e versionados:** cada runtime (Spark local, DuckDB, AWS Glue 6.0 em Docker) é instalado num ambiente próprio, imutável, com seus kernels Jupyter registrados só para o Notisbook.
- **Storage S3 local:** o Notisbook sobe e vigia um servidor RustFS ligado só em loopback, com credencial gerada localmente. Os buckets aparecem no painel **Storage** como `s3://<bucket>`. Também é possível apontar para um endpoint S3 externo (conexão manual).
- **Catálogo único:** as tabelas criadas pelos notebooks são registradas num catálogo local; o painel de catálogo mostra catálogos, schemas e tabelas sem precisar de kernel em execução.
- **Regras de destino:** tabelas gerenciadas ficam no bucket reservado `notisbook-managed`; tabelas externas podem ficar em qualquer outro bucket. Escritas que violariam essas regras são recusadas antes de gravar.

## Benefícios

- Ambiente reproduzível: versões e hashes SHA-256 fixados para runtimes, jars, extensões DuckDB e o pacote do storage.
- Nada é exposto na rede: servidor e storage escutam só em `127.0.0.1`.
- Os dados do usuário (lake, catálogo, notebooks e preferências) são preservados na desinstalação.
- Um só lugar para notebooks, storage e catálogo, com instalação e atualização por linha de comando.

Ganhos de produtividade ou desempenho não são mensurados no código e não são afirmados aqui.

## Casos de Uso

- Desenvolver e testar notebooks PySpark com Delta Lake, Apache Iceberg ou Apache Hudi antes de levá-los para a nuvem.
- Validar jobs no runtime AWS Glue 6.0 localmente, com o catálogo Glue respondido pelo próprio Notisbook.
- Explorar dados com DuckDB lendo as mesmas tabelas Iceberg do catálogo local.
- Organizar arquivos num lake local com as pastas `landing/`, `bronze/`, `silver/` e `gold/` criadas no bucket `notislake`.
- Exportar notebooks como `.ipynb`, `.py` (formato de fonte Databricks) ou relatório HTML estático.

## Para Quem é

Engenheiras e engenheiros de dados e analytics que trabalham num **Mac com Apple silicon** (a aplicação só suporta essa plataforma) e querem um lakehouse local para desenvolvimento.

## Começo Rápido (básico)

Pré-requisitos: macOS em Apple silicon. Para runtimes Spark, uma JDK 17 ou 21; para o runtime AWS Glue, Docker (por exemplo, Colima) em execução.

Instalação a partir da última release publicada:

```bash
curl -LsSf https://github.com/ROM-mm/Notisbook/releases/latest/download/install.sh | sh
```

O instalador usa `uv tool` com Python 3.12, confere o SHA-256 de cada arquivo baixado, instala o pacote do storage em `~/.local/share/notisbook/notislake` e, numa instalação nova, instala os runtimes padrão (DuckDB e Spark local) e os notebooks de exemplo.

Para abrir a aplicação:

```bash
notisbook
```

Para desenvolver a partir do código-fonte, o script `./start.sh` na raiz do repositório compila o frontend quando necessário, gera o pacote do storage e sobe o backend com `uv run` (requer `uv`, `node` e `npm`).

## Exemplos de Uso

```bash
notisbook --port 9000 --no-browser   # outra porta, sem abrir o navegador
notisbook --root ~/meus-notebooks    # fixa a pasta de notebooks nesta execução (a interface não a troca)
notisbook --check-storage            # confere o pacote do storage numa pasta temporária
notisbook --runtimes-summary         # lista os runtimes Spark e DuckDB instalados
notisbook update                     # atualiza para a última release (--version X.Y.Z escolhe outra; downgrade é recusado)
notisbook uninstall                  # remove a aplicação; preserva os dados
```

Num notebook com runtime Spark local, tabelas sem `LOCATION` vão para o bucket gerenciado e caminhos `s3://` são aceitos:

```python
spark.sql("CREATE TABLE bronze.vendas (id INT, valor DOUBLE) USING delta")
spark.read.parquet("s3://notislake/landing/vendas/")
```

## Onde Encontrar Mais Detalhes

- [Arquitetura](docs/ARCHITECTURE.md)
- [Diagramas](docs/arch/) — contexto, containers, componentes, implantação e fluxo de dados
- [Decisões arquiteturais](docs/adr/)
- [Contrato da API HTTP](docs/api/swagger.yaml)
- [Histórico de versões](CHANGELOG.md), [Como contribuir](CONTRIBUTING.md) e [Segurança](SECURITY.md)

## Licença

Apache License 2.0 — ver [LICENSE](LICENSE).

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
