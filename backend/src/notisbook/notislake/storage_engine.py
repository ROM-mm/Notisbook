"""Perfil único do motor de storage local.

Os fatos do motor (binário, URLs upstream, variáveis de ambiente, console) vivem no bloco `engine`
de `storage_manifest.json`; este módulo só define o tipo e monta `PROFILE` a partir dele.
Trocar de motor é editar o bloco `engine` e regenerar o pacote com `scripts/build_storage.py`,
que preserva o bloco. O restante do código fala só em "storage".
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

MANIFEST_PATH = Path(__file__).with_name("storage_manifest.json")


@dataclass(frozen=True)
class EngineProfile:
    """Fatos do motor: distribuição (`upstream_*`) e execução (argv, env, prontidão, console)."""

    version: str
    binary_name: str
    upstream_zip_url: str
    upstream_zip_sha256: str
    upstream_source_url: str
    health_path: str
    # Variáveis do motor que o ambiente do operador não pode injetar no processo filho.
    env_prefixes: tuple[str, ...]
    access_key_env: str
    secret_key_env: str
    # Caminho (a partir da raiz do console) da página de login.
    console_path: str
    version_args: tuple[str, ...]

    def server_argv(self, binary: str, data_dir: str, api_addr: str, console_addr: str) -> list[str]:
        """Linha de comando do servidor; os endereços são `host:porta` e a credencial nunca entra aqui."""
        return [
            binary, "server", data_dir,
            "--address", api_addr,
            "--console-enable",
            "--console-address", console_addr,
        ]  # fmt: skip

    def credential_env(self, user: str, password: str) -> dict[str, str]:
        return {self.access_key_env: user, self.secret_key_env: password}


def load_profile(path: Path = MANIFEST_PATH) -> EngineProfile:
    """Monta o perfil a partir do manifesto; manifesto ilegível, JSON inválido ou chave ausente vira `ValueError`."""
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        engine = dict(manifest["engine"])
        engine["env_prefixes"] = tuple(engine["env_prefixes"])
        engine["version_args"] = tuple(engine["version_args"])
        return EngineProfile(version=manifest["version"], **engine)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"perfil do motor inválido em {path}: {exc!r}") from exc


# Versão fixa: o motor não suporta rollback e só certifica upgrade de versões adjacentes,
# então cada atualização é tratada como migração.
PROFILE = load_profile()
