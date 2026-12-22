"""LLM and embedding wrapper interfaces (stub only in Phase 1B).

Embedding compatibility note:
    PostgreSQL stores resume, job, and Q&A cache embeddings in ``VECTOR(768)``
    columns (defined in ``packages/db``). Any embedding model configured here
    MUST output vectors whose dimension matches ``VECTOR(768)``.

    If a provider model supports Matryoshka Representation Learning (MRL) and
    returns higher-dimensional embeddings that are truncated to 768 dimensions,
    the truncated vector MUST be L2-normalized before storing or computing
    cosine similarity (HNSW ``vector_cosine_ops``).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence

from pydantic import BaseModel, Field

REQUIRED_VECTOR_DIM = 768


class EmbeddingConfig(BaseModel):
    """Configuration for the embedding model used across ingestion and matching.

    ``dimension`` must match the database ``VECTOR(768)`` column size.
    Truncated embeddings MUST be L2-normalized before persistence.
    """

    model_name: str = Field(
        default="text-embedding-004",
        description="Provider embedding model identifier.",
    )
    dimension: int = Field(
        default=REQUIRED_VECTOR_DIM,
        ge=1,
        description=(
            "Output embedding dimension. Must match PostgreSQL VECTOR(768); "
            "truncated embeddings must be L2-normalized."
        ),
    )


class LLMClient(ABC):
    """Abstract interface for text generation and embedding calls."""

    @abstractmethod
    async def generate_text(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        temperature: float = 0.2,
    ) -> str:
        """Generate text from a prompt."""

    @abstractmethod
    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """Return L2-normalized embeddings matching ``EmbeddingConfig.dimension``."""


class GeminiFlashClient(LLMClient):
    """Stub wrapper for Google Gemini Flash (implementation deferred past Phase 1B)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model_name: str = "gemini-2.0-flash",
        embedding_config: EmbeddingConfig | None = None,
    ) -> None:
        self.api_key = api_key
        self.model_name = model_name
        self.embedding_config = embedding_config or EmbeddingConfig()

    async def generate_text(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        temperature: float = 0.2,
    ) -> str:
        raise NotImplementedError("GeminiFlashClient.generate_text is a Phase 1B stub.")

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        raise NotImplementedError(
            "GeminiFlashClient.embed_texts is a Phase 1B stub. "
            "Ensure output dimension matches VECTOR(768) and L2-normalize truncated vectors."
        )


__version__ = "0.1.0"

__all__ = [
    "EmbeddingConfig",
    "GeminiFlashClient",
    "LLMClient",
    "REQUIRED_VECTOR_DIM",
    "__version__",
]
