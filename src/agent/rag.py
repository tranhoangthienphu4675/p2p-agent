"""Policy retrieval (docs/02-system-rfc.md, Section 2). So far only the embedding of clauses."""

from collections.abc import Sequence
from functools import cache
from pathlib import Path

from fastembed import TextEmbedding

EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
MAX_TOKENS = 512  # the model silently ignores the rest of a longer text
# The default is a temporary folder, so the model would be downloaded again after a restart.
MODEL_CACHE = Path.home() / ".cache/fastembed"


@cache
def _embedding_model() -> TextEmbedding:
    return TextEmbedding(EMBEDDING_MODEL, cache_dir=str(MODEL_CACHE))


def embed_clauses(texts: Sequence[str]) -> list[list[float]]:
    model = _embedding_model()
    for text in texts:
        if model.token_count(text) >= MAX_TOKENS:
            raise ValueError(f"clause is too long for the embedding model: {text[:60]!r}")
    return [vector.tolist() for vector in model.passage_embed(texts)]
