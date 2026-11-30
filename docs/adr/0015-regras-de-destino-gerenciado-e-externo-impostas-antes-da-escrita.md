# ADR-0015: Regras de destino gerenciado e externo impostas antes da escrita

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Escritas de tabelas podem sobrepor dados de outras tabelas ou ocupar o bucket reservado.

## Decisão
Tabelas gerenciadas (sem `LOCATION`) vão para `s3a://notisbook-managed/<schema>/<tabela>`; tabelas externas podem usar qualquer outro bucket, sem sobrepor outra tabela nem pasta com remoção pendente. As regras rodam como pré-checagem no kernel e de novo no registro, com recusa em pt-BR antes de gravar.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Mesma regra em todos os runtimes.
- Erro antes de qualquer arquivo ser escrito.

### Negativas
- As pastas `landing/`, `bronze/`, `silver/`, `gold/` do bucket `notislake` são só organização; o catálogo não as impõe.

### Riscos
- Escrita por caminho fora do hook; mitigado pelos padrões S3A fechados e pela rechecagem no registro.

## Validação
- **Evidência no código:** `backend/src/notisbook/notislake/locations.py`, `backend/src/notisbook/kernels/catalog_hook.py`, `backend/src/notisbook/catalog/registry.py`
- **Como confirmar:** `grep -n 'reserved_bucket\|overlaps_table' backend/src/notisbook/notislake/locations.py`

## Notas de Implementação
`CREATE SCHEMA` sem `LOCATION` é reescrito para o bucket gerenciado.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
