# ADR-0005: Módulos ocultos instalados por execução silenciosa

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Células SQL, renderização de DataFrames e o controle de catálogo precisam de código dentro do kernel.

## Decisão
Uma execução silenciosa instala os módulos `_notisbook_display` e `_notisbook_catalog`, versionados por hash. O hook de catálogo registra handlers `pre_run_cell`/`post_run_cell` e um finder em `sys.meta_path`. Token e credencial S3 trafegam só no literal do código injetado.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Nenhum pacote extra no ambiente do kernel.
- Mesmas regras de destino no kernel e no backend (código compartilhado via `inspect.getsource`).

### Negativas
- Monkey-patching de APIs do Spark/Glue acopla o hook às versões suportadas.

### Riscos
- Mudança de API do Spark quebrar o patch; mitigado pela matriz fixada de versões e pela validação na instalação.

## Validação
- **Evidência no código:** `backend/src/notisbook/kernels/sql_cell.py`, `backend/src/notisbook/kernels/catalog_hook.py`, `backend/src/notisbook/kernels/service.py`
- **Como confirmar:** `grep -n '_notisbook_catalog\|_notisbook_display' backend/src/notisbook/kernels/*.py`

## Notas de Implementação
SQL Spark usa `SparkSession.getActiveSession()`, nunca `getOrCreate`; resultados limitados a 1000 linhas.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
