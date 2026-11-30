# ADR-0013: Backend como catálogo Iceberg REST e Glue

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Runtimes que não leem `catalog.db` diretamente (DuckDB e o container Glue) precisam do mesmo catálogo.

## Decisão
O backend expõe Iceberg REST em `/iceberg` (commits com `pyiceberg` e compare-and-swap em `metadata_location`), uma API compatível com AWS Glue (JSON 1.1) em `/glue` com SigV4 por sessão e `/api/runtime-catalog` para os hooks de kernels Docker. Tokens de Glue são recusados no Iceberg REST.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Um catálogo lógico para Spark local, DuckDB e Glue.
- O container nunca acessa `catalog.db` diretamente.

### Negativas
- Superfície de API maior a manter compatível com clientes Iceberg/Glue.

### Riscos
- Escrita com credencial S3 diferente da sessão; mitigado pela checagem de fingerprint.

## Validação
- **Evidência no código:** `backend/src/notisbook/api/iceberg_rest.py`, `backend/src/notisbook/api/glue_rest.py`, `backend/src/notisbook/api/runtime_catalog.py`, `backend/src/notisbook/catalog/glue_sigv4.py`
- **Como confirmar:** `grep -n 'prefix=' backend/src/notisbook/api/iceberg_rest.py backend/src/notisbook/api/glue_rest.py`

## Notas de Implementação
`/v1/config` força `io-impl=HadoopFileIO`. Operações Glue suportadas estão em `catalog/glue_ops.py`.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
