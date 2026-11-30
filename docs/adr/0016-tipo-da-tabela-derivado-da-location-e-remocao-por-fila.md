# ADR-0016: Tipo da tabela derivado da location e remoção por fila

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Remover a pasta de uma tabela compartilhada ou externa apagaria dados de terceiros.

## Decisão
Uma tabela é MANAGED só quando está na própria pasta gerenciada; qualquer outra location é EXTERNAL. O backend nunca apaga arquivos: DROP de tabela gerenciada enfileira a pasta em `nb_pending_deletions`, e kernels Spark/Glue drenam a fila entre células, reconferindo o uso, com até 5 tentativas por linha.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Cliente não consegue declarar uma tabela externa como gerenciada.
- Remoção de dados só quando é seguro.

### Negativas
- Os arquivos só somem quando um kernel Spark/Glue roda células.

### Riscos
- Pasta voltar a ser usada antes da remoção; mitigado pela reconferência e expurgo da fila.

## Validação
- **Evidência no código:** `backend/src/notisbook/notislake/locations.py`, `backend/src/notisbook/catalog/registry.py`, `backend/src/notisbook/catalog/tables.py`
- **Como confirmar:** `grep -n 'pending_deletions' backend/src/notisbook/catalog/registry.py`

## Notas de Implementação
No Glue, tabelas Iceberg são sempre `EXTERNAL_TABLE`.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
