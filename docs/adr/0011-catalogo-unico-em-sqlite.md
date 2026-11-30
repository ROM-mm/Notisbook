# ADR-0011: Catálogo único em SQLite

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Tabelas criadas por runtimes diferentes precisam aparecer num só catálogo, inclusive sem kernel ativo.

## Decisão
Um arquivo `<home>/catalog.db` em WAL guarda as famílias `nb_*`, `iceberg_*` (compatível com o `JdbcCatalog` do Iceberg) e `glue_*`. Migrações rodam sob `BEGIN IMMEDIATE` e são controladas por `user_version`; só o backend cria ou altera DDL.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Painel de catálogo lê sem depender de kernel.
- Nome `<schema>.<tabela>` único entre catálogos.

### Negativas
- Concorrência limitada a um escritor por vez.

### Riscos
- Downgrade da aplicação com schema mais novo; mitigado pela recusa de downgrade em `notisbook update`.

## Validação
- **Evidência no código:** `backend/src/notisbook/catalog/store.py`, `backend/src/notisbook/maintenance/update.py`
- **Como confirmar:** `grep -n 'CREATE TABLE' backend/src/notisbook/catalog/store.py`

## Notas de Implementação
Banco novo nasce com schemas `default`, `bronze`, `silver`, `gold` em `s3://notisbook-managed/<schema>`.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
