# ADR-0009: Conector S3A escolhido pela versão do Hadoop embutida

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
O `hadoop-aws` e o SDK AWS precisam casar com o Hadoop do pyspark instalado.

## Decisão
A versão do Hadoop é lida do `hadoop-client-api-*.jar` do pyspark e seleciona o conjunto S3A (3.3.4, 3.4.1, 3.4.2, 3.5.0). Versão desconhecida falha fechada.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Independe do bundle de formatos.
- Erro explícito em vez de classpath incompatível.

### Negativas
- Hadoop novo exige atualizar a tabela de conjuntos.

### Riscos
- Nenhum adicional identificado.

## Validação
- **Evidência no código:** `backend/src/notisbook/spark/bundles.py`, `backend/src/notisbook/spark/installer.py`
- **Como confirmar:** `grep -n 'hadoop-client-api' backend/src/notisbook/spark/bundles.py`

## Notas de Implementação
A validação da instalação carrega `S3AFileSystem` e monta `s3a://notislake/` com a configuração fechada.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
