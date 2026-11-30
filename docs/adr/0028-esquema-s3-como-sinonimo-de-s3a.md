# ADR-0028: Esquema s3:// como sinônimo de s3a://

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
O Spark local não mapeia `s3://`, mas é a forma que usuários escrevem.

## Decisão
`s3://` é aceito na entrada (REST Iceberg, catálogo do runtime e hook do kernel) e gravado na forma interna `s3a://`; `fs.s3.impl` é mapeado para o S3A. `s3n://` é recusado como location. A interface e os exemplos mostram `s3://`.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Notebooks escritos com `s3://` funcionam localmente.

### Negativas
- Duas formas do mesmo caminho exigem normalização em todos os pontos de entrada.

### Riscos
- Cache de FileSystem separado por esquema; mitigado renovando os dois no hook.

## Validação
- **Evidência no código:** `backend/src/notisbook/notislake/locations.py`, `backend/src/notisbook/notislake/sparkconf.py`, `backend/src/notisbook/kernels/catalog_hook.py`
- **Como confirmar:** `sed -n '60,70p' backend/src/notisbook/notislake/locations.py`

## Notas de Implementação
—

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
