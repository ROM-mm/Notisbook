# ADR-0002: Kernels via jupyter_client isolados em um módulo

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Notebooks precisam executar código em kernels Jupyter de vários runtimes.

## Decisão
A gerência de kernels usa `AsyncKernelManager`/`AsyncKernelClient` do `jupyter_client`, e `kernels/service.py` é o único módulo que importa essa biblioteca. Variáveis `SPARK_HOME`, `PYTHONPATH`, `PYSPARK_*` e `SPARK_CONF_DIR` são removidas antes de iniciar o kernel.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Ponto único para trocar o mecanismo de kernels.
- Reaproveita kernelspecs e protocolo Jupyter padrão.

### Negativas
- Dependência de ZMQ e do ciclo de vida do jupyter_client.

### Riscos
- Arquivos de conexão órfãos; mitigado por `cleanup_orphans` na subida.

## Validação
- **Evidência no código:** `backend/src/notisbook/kernels/service.py`
- **Como confirmar:** `grep -rln 'jupyter_client' backend/src/notisbook`

## Notas de Implementação
Liveness a cada 2 s; prontidão em até 60 s; limite de 1 MB de stream por célula.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
