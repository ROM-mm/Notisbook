# ADR-0018: Runtime AWS Glue 6.0 em Docker

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Jobs AWS Glue precisam ser testados localmente com as bibliotecas do Glue.

## Decisão
Um container persistente `notisbook-glue` (imagem `notisbook/glue:6.0` sobre `aws-glue-libs:6.0` fixada por digest) roda com `--network host`, `--cap-drop ALL`, `no-new-privileges`, tmpfs `/run/notisbook` e labels de dono. Montagens usam o mesmo caminho dos dois lados e ficam limitadas a pastas dentro de `$HOME`. O catálogo Glue é atendido pelo backend; credenciais AWS do ambiente são removidas.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Ambiente Glue reproduzível sem conta AWS.
- Container nunca vê `catalog.db` nem `~/.aws`.

### Negativas
- Imagem grande (build exige 15 GiB livres).
- Depende de Docker via Colima/Lima (`host.lima.internal`).

### Riscos
- Container alheio com o mesmo nome; mitigado por tratar containers sem as labels como estrangeiros e nunca tocá-los.

## Validação
- **Evidência no código:** `backend/src/notisbook/runtimes/docker/service.py`, `backend/src/notisbook/runtimes/docker/incontainer.py`, `backend/src/notisbook/runtimes/glue/Dockerfile`, `backend/src/notisbook/config.py`
- **Como confirmar:** `cat backend/src/notisbook/runtimes/glue/Dockerfile`

## Notas de Implementação
No encerramento da aplicação o container é parado, não removido.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
