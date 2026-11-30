# ADR-0017: Padrões S3A fechados e credencial injetada por sessão

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Uma sessão Spark sem configuração não pode acessar endpoints ou credenciais do ambiente por acaso.

## Decisão
Todo runtime nasce com endpoint `http://127.0.0.1:1`, credencial anônima e sem retries. A conexão real (storage local ou conexão manual) é aplicada por sessão, depois do `getOrCreate`, para não aparecer em `ps`. No modo automático as chaves `fs.s3a.*` são globais; no manual, só por bucket para `notislake` e `notisbook-managed`.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Falha fechada em vez de vazar acesso.
- Segredo fora de argv e variáveis de ambiente.

### Negativas
- Reinício do kernel precisa resolver a conexão de novo.

### Riscos
- Conexão indisponível; o reinício é recusado e o kernel antigo continua rodando.

## Validação
- **Evidência no código:** `backend/src/notisbook/notislake/sparkconf.py`, `backend/src/notisbook/notislake/objectstore.py`, `backend/src/notisbook/kernels/catalog_hook.py`
- **Como confirmar:** `sed -n '55,75p' backend/src/notisbook/notislake/sparkconf.py`

## Notas de Implementação
Para Docker, o host de loopback é reescrito para `host.lima.internal`.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
