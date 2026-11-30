# ADR-0004: Diretório de kernelspecs exclusivo da aplicação

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Kernels de terceiros instalados no Jupyter global poderiam ser listados e executados sem as garantias da aplicação.

## Decisão
O `KernelSpecManager` varre só `<home>/kernels`, com `ensure_native_kernel=False`. Nomes não gerenciados são recusados no lançamento. A pasta global do Jupyter só é tocada para limpeza de registros legados.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Só runtimes instalados e validados pela aplicação aparecem.
- Desinstalação sabe exatamente o que remover.

### Negativas
- Kernels já existentes no Jupyter global não são reaproveitados.

### Riscos
- Registro legado na pasta global; mitigado pela limpeza em `kernels/service.py` e `maintenance/uninstall.py`.

## Validação
- **Evidência no código:** `backend/src/notisbook/kernels/service.py`, `backend/src/notisbook/spark/kernelspec.py`
- **Como confirmar:** `grep -n 'KernelSpecManager' backend/src/notisbook/kernels/service.py`

## Notas de Implementação
Kernels Spark se chamam `spark<versão sem pontos>`; DuckDB, `duckdb-<maj>-<min>-<patch>`; Glue, `notisbook-docker-glue`.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
