"""Generate and cache embeddings for persisted document chunks."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Sequence
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from pensionpal.config import Settings
from pensionpal.db.models import Chunk, EmbeddingCache
from pensionpal.llm.embeddings import (
    EMBEDDING_DIMENSIONS,
    EmbeddingError,
    GeminiEmbedder,
    TokenPace,
    fit,
)
from pensionpal.llm.local_embeddings import (
    LOCAL_EMBEDDING_DIMENSIONS,
    LocalFastEmbedder,
)


class Embedder(Protocol):
    model: str
    dims: int

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...
    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]: ...


class FakeEmbedder:
    """Deterministic word-hash embeddings for tests; makes no network requests."""

    def __init__(self, model: str = "fake-embed", dims: int = 64) -> None:
        if dims < 1:
            raise ValueError("dims must be positive")
        self.model, self.dims = model, dims
        self.calls = 0
        self.texts: list[str] = []

    def _one(self, text: str) -> list[float]:
        values = [0.0] * self.dims
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            index = int.from_bytes(
                hashlib.blake2b(word.encode(), digest_size=4).digest(), "big"
            )
            values[index % self.dims] += 1.0
        if not any(values):
            values[0] = 1.0
        return fit(values, self.dims)

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        self.texts.extend(texts)
        return [self._one(text) for text in texts]

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        return await self.embed_documents(texts)

    async def embed_query(self, text: str) -> list[float]:
        return (await self.embed_queries([text]))[0]


class _DimensionLimitedLocalEmbedder:
    def __init__(self, engine: LocalFastEmbedder, dims: int) -> None:
        if not 1 <= dims <= LOCAL_EMBEDDING_DIMENSIONS:
            raise ValueError(
                f"local embedding dimensions must be between 1 and "
                f"{LOCAL_EMBEDDING_DIMENSIONS}"
            )
        self._engine = engine
        self.model = engine.model
        self.dims = dims

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = await self._engine.embed_documents(texts)
        return [fit(vector, self.dims) for vector in vectors]

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = await self._engine.embed_queries(texts)
        return [fit(vector, self.dims) for vector in vectors]

    async def aclose(self) -> None:
        await self._engine.aclose()


def uncached_subset(
    candidates: list[tuple[str, str]],
    cached_hashes: set[str],
    *,
    limit: int = 0,
) -> list[tuple[str, str]]:
    """Choose a stable corpus prefix, then remove vectors already cached."""
    if limit < 0:
        raise ValueError("limit must be non-negative")
    selected = candidates[:limit] if limit else candidates
    return [item for item in selected if item[0] not in cached_hashes]


def build_embedder(
    settings: Settings,
    model: str | None = None,
    dims: int | None = None,
) -> Embedder | None:
    """Build a Gemini or local embedder, returning None when Gemini has no key."""
    name = model or settings.embedding_model
    if name.startswith("local:"):
        local = LocalFastEmbedder(
            model=name.removeprefix("local:"),
            cache_dir=settings.local_embedding_cache_dir,
            threads=settings.local_embedding_threads,
        )
        size = dims or LOCAL_EMBEDDING_DIMENSIONS
        if size == LOCAL_EMBEDDING_DIMENSIONS:
            return local
        return _DimensionLimitedLocalEmbedder(local, size)
    if not settings.effective_embedding_api_key:
        return None
    return GeminiEmbedder(
        settings.effective_embedding_api_key,
        model=name,
        dimensions=dims or settings.embedding_dimensions or EMBEDDING_DIMENSIONS,
        batch_size=settings.embedding_batch_size,
        base_url=settings.embedding_base_url,
        tokens_per_minute=settings.embedding_tokens_per_minute,
    )


async def missing(
    session: AsyncSession,
    embedder: Embedder,
    strategy: str,
    *,
    document_id: int | None = None,
    limit: int = 0,
) -> list[tuple[str, str]]:
    """Return unique, uncached leaf chunk text hashes in stable database order."""
    if limit < 0:
        raise ValueError("limit must be non-negative")
    statement = (
        select(Chunk.sha256, func.min(Chunk.text))
        .where(
            Chunk.strategy == strategy,
            Chunk.kind != "parent",
        )
        .group_by(Chunk.sha256)
        .order_by(func.min(Chunk.id))
    )
    if document_id is not None:
        statement = statement.where(Chunk.document_id == document_id)
    candidates = [(sha, text) for sha, text in await session.execute(statement)]
    selected_hashes = [sha for sha, _ in (candidates[:limit] if limit else candidates)]
    if not selected_hashes:
        return []
    cached_hashes = set(
        await session.scalars(
            select(EmbeddingCache.sha256).where(
                EmbeddingCache.model == embedder.model,
                EmbeddingCache.dims == embedder.dims,
                EmbeddingCache.sha256.in_(selected_hashes),
            )
        )
    )
    return uncached_subset(candidates, cached_hashes, limit=limit)


async def embed_chunks(
    session: AsyncSession,
    embedder: Embedder,
    strategy: str,
    *,
    batch_size: int = 16,
    pace: TokenPace | None = None,
    limit: int = 0,
    document_id: int | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, int]:
    """Embed uncached chunk text and commit each batch so interrupted runs resume."""
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    if limit < 0:
        raise ValueError("limit must be non-negative")
    todo = await missing(
        session, embedder, strategy, document_id=document_id, limit=limit
    )
    await session.commit()
    counts = {"embedded": 0, "tokens": 0, "batches": 0}
    for start in range(0, len(todo), batch_size):
        group = todo[start : start + batch_size]
        estimated_tokens = sum(max(1, len(text) // 4) for _, text in group)
        if pace is not None and not getattr(embedder, "manages_rate_limit", False):
            await pace.wait(estimated_tokens)
        vectors = await embedder.embed_documents([text for _, text in group])
        if len(vectors) != len(group):
            raise EmbeddingError(
                f"asked for {len(group)} vectors, received {len(vectors)}"
            )
        rows = [
            {
                "sha256": sha,
                "model": embedder.model,
                "dims": embedder.dims,
                "vector": vector,
            }
            for (sha, _), vector in zip(group, vectors, strict=True)
        ]
        statement = (
            insert(EmbeddingCache)
            .values(rows)
            .on_conflict_do_nothing(
                index_elements=[
                    EmbeddingCache.sha256,
                    EmbeddingCache.model,
                    EmbeddingCache.dims,
                ]
            )
        )
        try:
            await session.execute(statement)
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        counts["embedded"] += len(group)
        counts["tokens"] += estimated_tokens
        counts["batches"] += 1
        if progress is not None:
            progress(counts["embedded"], len(todo))
    return counts


async def cache_counts(
    session: AsyncSession, embedder: Embedder, strategy: str
) -> dict[str, int]:
    """Count unique leaf texts and cache hits for one model and dimension."""
    total = await session.scalar(
        select(func.count(func.distinct(Chunk.sha256))).where(
            Chunk.strategy == strategy,
            Chunk.kind != "parent",
        )
    )
    uncached = len(await missing(session, embedder, strategy))
    count = total or 0
    return {"texts": count, "cached": count - uncached, "missing": uncached}


def cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right):
        raise ValueError("vectors must have the same dimensions")
    left_norm = sum(value * value for value in left) ** 0.5
    right_norm = sum(value * value for value in right) ** 0.5
    if not left_norm or not right_norm:
        raise ValueError("cosine similarity is undefined for a zero vector")
    return sum(a * b for a, b in zip(left, right, strict=True)) / (
        left_norm * right_norm
    )
