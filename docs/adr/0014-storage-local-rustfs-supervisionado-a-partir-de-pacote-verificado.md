# ADR-0014: Storage local RustFS supervisionado a partir de pacote verificado

**Status:** Proposto
**Data:** 2026-11-30 (geração do registro; a data histórica da decisão não é comprovada pelo código)
**Decisores:** Não identificados no material analisado

## Contexto
Os runtimes precisam de um object storage compatível com S3 na máquina do usuário, sem exposição na rede.

## Decisão
O storage local é o RustFS `1.0.7`, definido no bloco `engine` de `storage_manifest.json` (schema 3); o restante do código fala só em "storage". O binário vem de um tarball gerado de forma determinística por `scripts/build_storage.py` a partir do ZIP oficial, conferido por SHA-256 no build, na instalação e na execução, e instalado em `<home>/storage/bin/`. Um supervisor por home (flock) sobe o processo em loopback com credencial gerada localmente, espera `/health/ready` e reinicia com backoff. O docstring de `storage_engine.py` registra que o motor não suporta rollback e só certifica upgrade de versões adjacentes, por isso a versão é fixa e cada atualização é tratada como migração.

Motivação histórica não recuperada do código.

## Alternativas Consideradas
Não identificadas no material analisado.

## Consequências

Análise feita sobre o código atual, não histórico da decisão.

### Positivas
- Trocar de motor é editar o bloco `engine` e regenerar o pacote.
- Credencial nunca em argv nem em `os.environ`.

### Negativas
- Pacote binário de ~260 MB distribuído junto com cada release.
- Só há entrada para `darwin-arm64`.

### Riscos
- Loop de falhas do processo; mitigado pelo estado `failed` (`crash_loop`) com Retry na interface.

## Validação
- **Evidência no código:** `backend/src/notisbook/notislake/storage_manifest.json`, `backend/src/notisbook/notislake/storage_engine.py`, `backend/src/notisbook/notislake/binary.py`, `backend/src/notisbook/notislake/supervisor.py`, `scripts/build_storage.py`
- **Como confirmar:** `cat backend/src/notisbook/notislake/storage_manifest.json`

## Notas de Implementação
Layout `<home>/storage/{bin,data,logs,run,credentials.json}`. Console em `/rustfs/console/`. O commit `ba6c391` removeu a migração do layout anterior: um home com o layout anterior recebe storage vazio e os dados antigos ficam intactos, sem leitura nem remoção pelo supervisor.

---

**Autor:** DataEduca Platform

**Versão:** 20261130191730

**Data:** 2026-11-30 19:17:30

**SKILL:** Document
