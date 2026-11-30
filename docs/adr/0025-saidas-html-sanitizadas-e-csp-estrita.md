# ADR-0025: Saídas HTML sanitizadas e CSP estrita

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Saídas de células podem conter HTML arbitrário vindo de dados ou bibliotecas.

## Decisão
No cliente, saídas HTML passam por DOMPurify e são montadas em Shadow DOM, imagens (inclusive SVG) só como `data:` em `<img>`, e `dangerouslySetInnerHTML` fica restrito a `components/outputs/`. A SPA tem CSP `default-src 'self'`. O relatório HTML exportado não tem JavaScript, é sanitizado com `nh3` e leva CSP restritiva.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Reduz XSS por saída de notebook.

### Negativas
- Widgets interativos com script não são renderizados.

### Riscos
- `style-src 'unsafe-inline'` necessário para o CodeMirror e o Shadow DOM.

## Validação
- **Evidência no código:** `frontend/src/components/outputs/purify.ts`, `frontend/src/components/outputs/HtmlOutput.tsx`, `backend/src/notisbook/static.py`, `backend/src/notisbook/export/html_report.py`
- **Como confirmar:** `grep -rn 'dangerouslySetInnerHTML' frontend/src`

## Notas de Implementação
A CSP é aplicada ao `index.html` e à página 503.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
