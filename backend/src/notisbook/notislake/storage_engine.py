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
    """Fatos do motor. Distribuição usa os campos `upstream_*`; o supervisor (T2) estende os demais."""

    version: str
    binary_name: str
    upstream_zip_url: str
    upstream_zip_sha256: str
    upstream_source_url: str
    health_path: str


# Versão fixa: o motor não suporta rollback e só certifica upgrade de versões adjacentes,
# então cada atualização é tratada como migração.
PROFILE = EngineProfile(
    version="1.0.7",
    binary_name="rustfs",
    upstream_zip_url="https://github.com/rustfs/rustfs/releases/download/1.0.7/rustfs-macos-aarch64-v1.0.7.zip",
    upstream_zip_sha256="4b8c7cf06c9b1c640bf48efdb92f0ab6857cac2836f591f3642c81d2d2f0813f",
    upstream_source_url="https://github.com/rustfs/rustfs/tree/1.0.7",
    health_path="/health/ready",
)
