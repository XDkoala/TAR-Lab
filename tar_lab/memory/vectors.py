"""Optional local sentence embeddings for a large, already access-filtered candidate pool."""
from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from .store import Entry


@lru_cache(maxsize=1)
def _model(directory: Path) -> Any:
    if not directory.is_dir():
        raise ValueError(f"local embedding model directory missing: {directory}")
    from sentence_transformers import SentenceTransformer
    return SentenceTransformer(str(directory.resolve()), local_files_only=True, device="cpu")


def nearest(directory: Path, entries: Sequence[Entry], query: str, limit: int) -> list[Entry]:
    model = _model(directory)
    rows = model.encode([query, *(f"{e.title} {e.text}" for e in entries)],
                        normalize_embeddings=True, show_progress_bar=False)
    scores = rows[1:] @ rows[0]
    indices = sorted(range(len(entries)), key=lambda i: -float(scores[i]))
    return [entries[i] for i in indices[:limit] if scores[i] > 0]
