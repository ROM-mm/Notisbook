# ADR-0022: Suporte exclusivo a Apple silicon

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Binários e extensões fixados por hash existem por plataforma.

## Decisão
Só macOS em Apple silicon é suportado (nativo ou sob Rosetta). Os manifestos do storage e das extensões DuckDB só têm entrada `darwin-arm64`/`osx_arm64`, e `install.sh` recusa outras plataformas.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Matriz de teste e de hashes pequena.

### Negativas
- Linux e Windows não são atendidos.

### Riscos
- Em outra plataforma o storage não instala e o servidor não sobe (inferência pelo caminho de exceção).

## Validação
- **Evidência no código:** `backend/src/notisbook/platform_support.py`, `backend/src/notisbook/notislake/binary.py`, `install.sh`
- **Como confirmar:** `cat backend/src/notisbook/platform_support.py`

## Notas de Implementação
—

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
