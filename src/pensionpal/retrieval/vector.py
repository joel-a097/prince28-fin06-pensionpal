"""Projection of model-specific cached vectors into the HNSW search table."""

from __future__ import annotations

from pgvector.sqlalchemy import Vector
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from pensionpal.db.models import BgeSearchVector, Chunk, EmbeddingCache

BGE_SEARCH_MODEL = "BAAI/bge-small-en-v1.5"
BGE_SEARCH_DIMENSIONS = 384
SEARCH_CHUNK_STRATEGY = "structure"


def cached_projection_statement(
    *,
    document_id: int | None = None,
    after_chunk_id: int = 0,
    limit: int | None = None,
):
    source = (
        select(
            Chunk.id,
            Chunk.document_id,
            EmbeddingCache.vector.cast(Vector(BGE_SEARCH_DIMENSIONS)),
        )
        .join(
            EmbeddingCache,
            EmbeddingCache.sha256 == Chunk.sha256,
        )
        .outerjoin(
            BgeSearchVector,
            BgeSearchVector.chunk_id == Chunk.id,
        )
        .where(
            Chunk.strategy == SEARCH_CHUNK_STRATEGY,
            Chunk.kind != "parent",
            Chunk.id > after_chunk_id,
            BgeSearchVector.chunk_id.is_(None),
            EmbeddingCache.model == BGE_SEARCH_MODEL,
            EmbeddingCache.dims == BGE_SEARCH_DIMENSIONS,
        )
        .order_by(Chunk.id)
    )
    if document_id is not None:
        source = source.where(Chunk.document_id == document_id)
    if limit is not None:
        source = source.limit(limit)

    return (
        insert(BgeSearchVector)
        .from_select(["chunk_id", "document_id", "embedding"], source)
        .on_conflict_do_nothing(index_elements=[BgeSearchVector.chunk_id])
    )


async def project_cached_chunks(
    session: AsyncSession,
    *,
    document_id: int | None = None,
    after_chunk_id: int = 0,
    limit: int | None = None,
) -> tuple[int, int]:
    """Idempotently project existing BGE cache rows; makes no embedding requests."""
    if after_chunk_id < 0:
        raise ValueError("after_chunk_id must be non-negative")
    if limit is not None and limit < 1:
        raise ValueError("limit must be positive")
    result = await session.execute(
        cached_projection_statement(
            document_id=document_id,
            after_chunk_id=after_chunk_id,
            limit=limit,
        ).returning(BgeSearchVector.chunk_id)
    )
    chunk_ids = list(result.scalars())
    return len(chunk_ids), max(chunk_ids, default=after_chunk_id)
