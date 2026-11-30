# ADR-0003: Protocolo WebSocket próprio versionado (v1)

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
A interface precisa enviar execuções e receber saídas do kernel em tempo real.

## Decisão
Canal `/api/sessions/{id}/channel` com frames JSON contendo `v: 1` e `type`. Cliente envia `execute`, `interrupt`, `restart`; servidor envia `status`, `execute_input`, `output`, `clear_output`, `execute_reply`, `error`. Fechamentos 4404 (sessão desconhecida) e 4409 (conexão substituída).

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Contrato pequeno e explícito entre frontend e backend.
- Versão no frame permite evolução.

### Negativas
- Protocolo próprio, não reaproveita o protocolo de mensagens do Jupyter no navegador.

### Riscos
- Divergência entre `kernels/protocol.py` e `frontend/src/ws/protocol.ts`; mitigado por manter os dois lados no mesmo repositório.

## Validação
- **Evidência no código:** `backend/src/notisbook/kernels/protocol.py`, `backend/src/notisbook/api/sessions.py`, `frontend/src/ws/protocol.ts`
- **Como confirmar:** `grep -n 'type' backend/src/notisbook/kernels/protocol.py`

## Notas de Implementação
Frames inválidos geram `error bad_message`. Uma conexão nova substitui a anterior.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
