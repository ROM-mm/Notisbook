# ADR-0012: Delta e Hudi no catálogo de sessão e Iceberg em catálogo JDBC nomeado

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
No Spark local, `SparkSessionCatalog` do Iceberg e `DeltaCatalog` não podem ocupar o mesmo slot de sessão.

## Decisão
`spark_catalog` é o `DeltaCatalog` em memória, reidratado a partir de `nb_tables` a cada sessão; Iceberg usa o catálogo nomeado `iceberg`, `type=jdbc` sobre `catalog.db`, com `init-catalog-tables=false` e warehouse `s3a://notisbook-managed`.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Delta, Hudi e Iceberg coexistem no mesmo kernel.

### Negativas
- Tabelas Iceberg exigem o prefixo `iceberg.` nas consultas.

### Riscos
- Divergência entre memória e registro; mitigado pela reidratação e reconciliação no hook.

## Validação
- **Evidência no código:** `backend/src/notisbook/spark/bundles.py`, `backend/src/notisbook/kernels/catalog_hook.py`
- **Como confirmar:** `grep -n 'spark.sql.catalog' backend/src/notisbook/spark/bundles.py`

## Notas de Implementação
O schema `default` é reapontado para `s3a://notisbook-managed/default` em cada sessão.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
