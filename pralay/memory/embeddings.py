"""
Local embedding wrapper for entity resolution - runs entirely on-device,
spends zero OpenRouter requests. Unchanged from V1 (storage/embeddings.py) -
this piece already matched the zero-cost requirement.

Requires `pip install sentence-transformers` (one-time, local, free).
Degrades gracefully to exact/alias matching only if not installed.
"""

from pralay.config.settings import LOCAL_EMBEDDING_MODEL

_model = None


class EmbeddingUnavailable(Exception):
    pass


def _get_model():
    global _model
    if _model is not None:
        return _model
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError as e:
        raise EmbeddingUnavailable(
            "sentence-transformers not installed. Run:\n"
            "    pip install sentence-transformers\n"
            "One-time local install, no API key or cost. Entity resolution "
            "falls back to exact/alias matching until this is installed."
        ) from e
    _model = SentenceTransformer(LOCAL_EMBEDDING_MODEL)
    return _model


def embed(text: str) -> list[float]:
    model = _get_model()
    return model.encode(text, normalize_embeddings=True).tolist()


def cosine_similarity(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def is_available() -> bool:
    try:
        _get_model()
        return True
    except EmbeddingUnavailable:
        return False
