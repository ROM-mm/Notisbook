"""Perfil único do motor de storage local.

Único módulo, junto de `storage_manifest.json` e `legacy_storage.json`, onde o nome do fornecedor
aparece. Trocar de motor é editar este perfil e regenerar o manifesto com `scripts/build_storage.py`.
O restante do código fala só em "storage". Carregável sem dependências do backend: o script de build
o importa por caminho de arquivo.
"""

from __future__ import annotations

from dataclasses import dataclass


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


# Versão fixa: o motor não suporta rollback e só certifica upgrade de versões adjacentes,
# então cada atualização é tratada como migração.
PROFILE = EngineProfile(
    version="1.0.7",
    binary_name="rustfs",
    upstream_zip_url="https://github.com/rustfs/rustfs/releases/download/1.0.7/rustfs-macos-aarch64-v1.0.7.zip",
    upstream_zip_sha256="4b8c7cf06c9b1c640bf48efdb92f0ab6857cac2836f591f3642c81d2d2f0813f",
    upstream_source_url="https://github.com/rustfs/rustfs/tree/1.0.7",
    health_path="/health/ready",
    env_prefixes=("RUSTFS_",),
    access_key_env="RUSTFS_ACCESS_KEY",
    secret_key_env="RUSTFS_SECRET_KEY",
    console_path="/rustfs/console/",
    version_args=("--version",),
)

# Pasta do motor anterior dentro do home (layout da v0.16.0); só a migração a lê.
LEGACY_HOME_DIR = "minio"
