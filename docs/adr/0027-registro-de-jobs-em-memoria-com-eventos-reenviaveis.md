# ADR-0027: Registro de jobs em memória com eventos reenviáveis

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Instalações longas precisam de progresso ao vivo, mesmo após reconexão da interface.

## Decisão
`JobRegistry` mantém até 100 jobs e 10 000 eventos por job em memória. O WebSocket `/api/jobs/{id}/events` reenvia o log acumulado e segue com eventos ao vivo até o `done`.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Reconexão não perde progresso.
- Sem persistência a manter.

### Negativas
- Jobs somem ao reiniciar o processo.

### Riscos
- Crescimento de memória; mitigado pelos limites e pela evicção de jobs encerrados.

## Validação
- **Evidência no código:** `backend/src/notisbook/jobs.py`, `backend/src/notisbook/api/jobs.py`, `frontend/src/ws/jobs.ts`
- **Como confirmar:** `grep -n 'MAX_' backend/src/notisbook/jobs.py`

## Notas de Implementação
Fechar o diálogo de instalação não cancela o job.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
