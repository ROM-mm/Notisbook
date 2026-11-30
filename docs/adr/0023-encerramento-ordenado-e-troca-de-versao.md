# ADR-0023: Encerramento ordenado e troca de versão

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Duas versões da aplicação não podem disputar a mesma pasta de dados.

## Decisão
`<home>/run/backend.json` (0600) registra pid, porta, versão e um token de ciclo de vida. Uma instância viva de outra versão recebe `POST /api/lifecycle/shutdown` (só loopback, com o token) e tem até 60 s para sair; a mesma versão viva é recusada. No encerramento, containers próprios param, o storage para e o registro é removido.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Atualização sem processo órfão segurando arquivos.

### Negativas
- Instância travada exige `--stop-running`.

### Riscos
- Porta silenciosa com pid vivo; tratado como erro após 10 s.

## Validação
- **Evidência no código:** `backend/src/notisbook/api/lifecycle.py`, `backend/src/notisbook/__main__.py`
- **Como confirmar:** `grep -n 'EXIT_WAIT_S\|SILENT_PORT_GRACE_S' backend/src/notisbook/api/lifecycle.py`

## Notas de Implementação
O flock do storage garante um único supervisor por home, também usado por `uninstall` e pelo bootstrap de runtimes.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
