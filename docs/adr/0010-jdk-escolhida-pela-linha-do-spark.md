# ADR-0010: JDK escolhida pela linha do Spark

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Linhas diferentes do Spark suportam versões diferentes da JDK.

## Decisão
Spark 3.x usa JDK 17; demais linhas preferem 21 e depois 17. A busca segue `$JAVA_HOME`, `/usr/libexec/java_home -v <major>` e o keg Homebrew `openjdk@<major>`.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Sem configuração manual de `JAVA_HOME` na maioria dos casos.

### Negativas
- A JDK é pré-requisito externo; a aplicação não a instala.

### Riscos
- JDK ausente bloqueia a instalação do Spark; o bootstrap de runtimes padrão pula o Spark nesse caso.

## Validação
- **Evidência no código:** `backend/src/notisbook/spark/prereqs.py`
- **Como confirmar:** `sed -n '125,140p' backend/src/notisbook/spark/prereqs.py`

## Notas de Implementação
O kernelspec fixa `JAVA_HOME` e `SPARK_LOCAL_IP=127.0.0.1`.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
