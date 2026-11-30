# ADR-0024: Acesso local por loopback, tokens e checagem de Host/Origin

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Um servidor local pode ser alcançado por outras páginas do navegador ou por DNS rebinding.

## Decisão
O servidor só escuta em `127.0.0.1`, sem opção de configurar. Um token por processo é exigido (Bearer, cookie `HttpOnly`/`SameSite=Strict` ou `?token=`), o `Host` é conferido contra allowlist e WebSockets também conferem `Origin`. Tokens de runtime por sessão e o token de ciclo de vida são credenciais separadas.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Páginas de outras origens não alcançam a API.
- Log de acesso desligado para não gravar o token.

### Negativas
- Abrir a interface exige a URL com token impressa pelo comando.

### Riscos
- Token na URL inicial; mitigado pela troca por cookie e remoção via `history.replaceState`.

## Validação
- **Evidência no código:** `backend/src/notisbook/security.py`, `backend/src/notisbook/config.py`, `frontend/src/api/auth.ts`
- **Como confirmar:** `grep -n 'def require_\|def guard_websocket' backend/src/notisbook/security.py`

## Notas de Implementação
Comparações de token em tempo constante.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
