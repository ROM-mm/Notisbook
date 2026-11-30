# ADR-0001: Processo local único FastAPI servindo API e SPA

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
A aplicação precisa entregar interface web, API HTTP/WebSocket e orquestração de kernels numa máquina de usuário único.

## Decisão
Um único processo Python (FastAPI + Uvicorn) serve a API, os WebSockets e a SPA React embutida, com a SPA montada por último e rotas `/api` nunca caindo no fallback do `index.html`. As rotas de OpenAPI/docs estão desligadas.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Um só processo para instalar, iniciar e encerrar.
- Mesma origem para API e SPA, o que simplifica cookie e CSP.

### Negativas
- Falha do processo derruba interface, API e supervisão do storage juntas.
- Sem documentação interativa da API embutida.

### Riscos
- Bloqueio do event loop afeta todas as rotas; mitigado por trabalhos longos em jobs e threads.

## Validação
- **Evidência no código:** `backend/src/notisbook/app.py`, `backend/src/notisbook/static.py`, `backend/src/notisbook/__main__.py`
- **Como confirmar:** `grep -n 'include_router\|docs_url' backend/src/notisbook/app.py`

## Notas de Implementação
O socket é pré-ligado em `127.0.0.1` antes do Uvicorn (`__main__.py:_bind_listener`). Toda resposta leva `X-Notisbook: 1`.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
