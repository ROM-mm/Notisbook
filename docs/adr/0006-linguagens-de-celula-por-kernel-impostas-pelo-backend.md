# ADR-0006: Linguagens de célula por kernel impostas pelo backend

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Nem todo runtime executa todas as linguagens de célula.

## Decisão
O backend define as linguagens permitidas por tipo de kernel (Spark local: python, sql, duckdb; DuckDB: python, duckdb; Docker Glue: python, sql) e recusa a execução sem enviar código ao kernel.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Erro previsível antes da execução.

### Negativas
- A interface precisa refletir a mesma tabela para não oferecer opções inválidas.

### Riscos
- Tabela desatualizada ao adicionar runtime; mitigado por ficar num único ponto (`kernels/service.py`).

## Validação
- **Evidência no código:** `backend/src/notisbook/kernels/service.py`, `backend/src/notisbook/kernels/languages.py`
- **Como confirmar:** `sed -n '215,225p' backend/src/notisbook/kernels/service.py`

## Notas de Implementação
Kernelspecs não Python aceitam só `python`.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
