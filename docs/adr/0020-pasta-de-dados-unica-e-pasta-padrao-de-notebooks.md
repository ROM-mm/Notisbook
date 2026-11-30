# ADR-0020: Pasta de dados única e pasta padrão de notebooks

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Ambientes, catálogo, storage e preferências precisam de um local previsível.

## Decisão
Tudo fica em `$NOTISBOOK_HOME` ou `~/.notisbook`; notebooks vão por padrão para `<home>/notebooks`. A raiz resolve por `--root` (fixa na interface) > preferência salva > padrão; raízes perigosas (`/`, ancestrais do home) são recusadas.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Desinstalação e backup sabem o que é dado do usuário.

### Negativas
- Mover a pasta de dados exige variável de ambiente.

### Riscos
- Raiz de notebooks apontando para a pasta de dados; mitigado por `validate_notebooks_root`.

## Validação
- **Evidência no código:** `backend/src/notisbook/config.py`, `backend/src/notisbook/preferences.py`, `backend/src/notisbook/onboarding.py`
- **Como confirmar:** `sed -n '15,35p' backend/src/notisbook/config.py`

## Notas de Implementação
Na primeira execução, os exemplos são copiados para a pasta de notebooks sem sobrescrever arquivos.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
