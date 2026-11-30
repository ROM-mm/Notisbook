# ADR-0008: Matriz de formatos fixada com SHA-256 e cache de jars por conteúdo

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Delta, Iceberg e Hudi exigem jars casados com a linha do Spark e da Scala.

## Decisão
`spark/bundles.py` define bundles por linha (`3.5.0-3.5.2`, `3.5`, `4.1`) com versão e SHA-256 de cada jar. Linhas sem entrada recebem só S3A. Os jars ficam num cache endereçado por conteúdo (`<home>/jars/<sha256>/`), somente leitura, com coleta por referência.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Combinações testáveis e reprodutíveis.
- Jars compartilhados entre ambientes sem duplicar download.

### Negativas
- Nova linha do Spark só ganha formatos após atualizar a matriz.

### Riscos
- Download corrompido; mitigado pela verificação de SHA-256.

## Validação
- **Evidência no código:** `backend/src/notisbook/spark/bundles.py`, `backend/src/notisbook/spark/jar_cache.py`
- **Como confirmar:** `grep -n 'sha256' backend/src/notisbook/spark/bundles.py | head`

## Notas de Implementação
Base Maven `https://repo1.maven.org/maven2`, sobrescrevível por `NOTISBOOK_MAVEN_URL`.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
