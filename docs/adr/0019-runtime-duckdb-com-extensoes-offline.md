# ADR-0019: Runtime DuckDB com kernel próprio e extensões offline

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
DuckDB carrega extensões sob demanda da internet por padrão.

## Decisão
O DuckDB tem ambiente e kernel próprios; as extensões (`httpfs`, `iceberg`, `avro`, `excel`, `sqlite_scanner`, `postgres_scanner`, `spatial`) são baixadas na instalação com dois hashes e carregadas offline, com autoinstall e autoload desligados. O catálogo Iceberg é anexado pelo REST do backend.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Execução sem acesso à rede depois da instalação.
- Mesmas tabelas Iceberg do Spark local.

### Negativas
- Manifesto de extensões só para `osx_arm64` e versões listadas.

### Riscos
- Extensão ausente; a instalação valida carregando todas offline.

## Validação
- **Evidência no código:** `backend/src/notisbook/runtimes/duckdb/extensions.json`, `backend/src/notisbook/runtimes/duckdb/installer.py`, `backend/src/notisbook/runtimes/duckdb/hook.py`
- **Como confirmar:** `cat backend/src/notisbook/runtimes/duckdb/extensions.json`

## Notas de Implementação
Versão padrão `2.0.1` (`runtimes/defaults.py`).

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
