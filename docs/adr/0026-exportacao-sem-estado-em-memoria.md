# ADR-0026: Exportação sem estado em memória

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Exportar notebooks não deve criar arquivos temporários na máquina.

## Decisão
`POST /api/export/{fmt}` recebe o notebook no corpo (até 50 MiB) e devolve `.py` (formato de fonte Databricks), `.ipynb` ou HTML renderizado em memória, sem ler nem gravar disco.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Nada a limpar depois.
- Exporta o estado atual da interface, inclusive não salvo.

### Negativas
- Notebooks muito grandes ocupam memória durante a renderização.

### Riscos
- Corpo acima do limite; respondido com 413 durante o streaming.

## Validação
- **Evidência no código:** `backend/src/notisbook/api/export.py`, `backend/src/notisbook/export/py_source.py`, `backend/src/notisbook/export/html_report.py`
- **Como confirmar:** `sed -n '1,10p' backend/src/notisbook/api/export.py`

## Notas de Implementação
Células SQL viram `spark.sql(...)`; células DuckDB saem comentadas no `.py`.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
