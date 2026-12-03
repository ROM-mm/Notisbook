"""Catálogo fixo das integrações Docker; separado de `runtimes.docker.catalog.CATALOG` de propósito.

As limpezas de runtime (`_prune_stale_*`, varreduras do shutdown) presumem que todo container/imagem do
Notisbook é runtime; por isso as integrações usam imagem `notisbook-integrations/*` e labels próprias.
"""

from dataclasses import dataclass
from pathlib import Path

from ..runtimes.docker.service import glue_supported

INTEGRATIONS_PACKAGE_DIR = Path(__file__).resolve().parent

# Porta fixa do listener CONTROLLER do Kafka dentro do container; a porta pública do usuário não pode coincidir.
KAFKA_CONTROLLER_PORT = 9093

LABEL_INTEGRATION = "notisbook.integration"
LABEL_HOME = "notisbook.home"
LABEL_DOCKERFILE_SHA256 = "notisbook.dockerfile.sha256"


@dataclass(frozen=True)
class Integration:
    key: str
    label: str
    image: str
    container: str

    @property
    def assets_dir(self) -> Path:
        """Pasta empacotada com o `Dockerfile` e o `config.env` padrão."""
        return INTEGRATIONS_PACKAGE_DIR / self.key


INTEGRATIONS: tuple[Integration, ...] = (
    Integration(
        key="kafka",
        label="Apache Kafka",
        image="notisbook-integrations/kafka:local",
        container="notisbook-kafka",
    ),
)


def get(key: str) -> Integration | None:
    return next((integration for integration in INTEGRATIONS if integration.key == key), None)


def integrations_supported() -> bool:
    """Mesma regra do runtime Glue: só macOS Apple silicon."""
    return glue_supported()
