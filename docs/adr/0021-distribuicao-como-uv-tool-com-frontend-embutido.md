# ADR-0021: Distribuição como uv tool com frontend embutido

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
A aplicação precisa ser instalada e atualizada sem compilar código na máquina do usuário.

## Decisão
A release publica um wheel com a SPA embutida em `_frontend`, constraints fixadas, o tarball do storage e `SHA256SUMS`. `install.sh` instala com `uv tool install --managed-python --no-build`; `notisbook update` baixa e confere o instalador; downgrade é recusado.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Instalação reprodutível e verificada por hash.
- Um só artefato Python contém backend e frontend.

### Negativas
- Depende do `uv` (o instalador fixa a versão 0.10.8 quando ausente).

### Riscos
- Asset adulterado; mitigado pela verificação de SHA-256.

## Validação
- **Evidência no código:** `backend/pyproject.toml`, `install.sh`, `scripts/build_release.py`, `scripts/release.sh`, `backend/src/notisbook/maintenance/update.py`
- **Como confirmar:** `grep -n 'artifacts' backend/pyproject.toml`

## Notas de Implementação
A desinstalação preserva lake, catálogo, notebooks e preferências.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
