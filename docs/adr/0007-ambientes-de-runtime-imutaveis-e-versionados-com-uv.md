# ADR-0007: Ambientes de runtime imutáveis e versionados com uv

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Instalar ou atualizar um runtime não pode deixar o ambiente em uso num estado intermediário.

## Decisão
Spark e DuckDB são instalados em ambientes novos `<home>/envs/<runtime>-<versão>-<hash>`, criados com `uv` e Python 3.12. O kernelspec só é trocado depois da validação; falha descarta o ambiente novo e preserva o anterior.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Troca atômica do ponto de vista do kernelspec.
- Rollback natural em caso de falha.

### Negativas
- Ocupa disco com um ambiente por versão até a limpeza.

### Riscos
- `uv` ausente; mitigado pela checagem de pré-requisitos antes de instalar.

## Validação
- **Evidência no código:** `backend/src/notisbook/spark/installer.py`, `backend/src/notisbook/runtimes/duckdb/installer.py`, `backend/src/notisbook/spark/packages.py`
- **Como confirmar:** `sed -n '1,10p' backend/src/notisbook/spark/installer.py`

## Notas de Implementação
Bibliotecas do usuário usam `uv pip --no-config` com variáveis `UV_*` em allowlist; bibliotecas base ficam fixadas.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
