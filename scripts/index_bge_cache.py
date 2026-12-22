"""Project existing 384-dimensional BGE cache rows into the pgvector HNSW table."""

from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import func, select

from pensionpal.config import get_settings
from pensionpal.db.models import BgeSearchVector, Chunk, EmbeddingCache
from pensionpal.db.session import make_engine, make_sessionmaker
from pensionpal.retrieval.vector import (
    BGE_SEARCH_DIMENSIONS,
    BGE_SEARCH_MODEL,
    SEARCH_CHUNK_STRATEGY,
    project_cached_chunks,
)


async def run(batch_size: int) -> int:
    settings = get_settings()
    engine = make_engine(settings)
    try:
        async with make_sessionmaker(engine)() as session:
            total = await session.scalar(
                select(func.count())
                .select_from(Chunk)
                .join(EmbeddingCache, EmbeddingCache.sha256 == Chunk.sha256)
                .where(
                    Chunk.strategy == SEARCH_CHUNK_STRATEGY,
                    Chunk.kind != "parent",
                    EmbeddingCache.model == BGE_SEARCH_MODEL,
                    EmbeddingCache.dims == BGE_SEARCH_DIMENSIONS,
                )
            )
            existing = await session.scalar(
                select(func.count()).select_from(BgeSearchVector)
            )
            print(
                f"{BGE_SEARCH_MODEL}@{BGE_SEARCH_DIMENSIONS}: "
                f"{existing or 0} projected; {total or 0} cache-backed chunks"
            )
            cursor = 0
            projected = 0
            while True:
                count, next_cursor = await project_cached_chunks(
                    session,
                    after_chunk_id=cursor,
                    limit=batch_size,
                )
                if count == 0:
                    break
                await session.commit()
                projected += count
                cursor = next_cursor
                print(
                    f"... projected {projected} of cache-backed rows "
                    f"(through chunk {cursor})",
                    flush=True,
                )
            final_count = await session.scalar(
                select(func.count()).select_from(BgeSearchVector)
            )
            print(
                f"projection_complete={final_count or 0} "
                f"available_cache_rows={total or 0}"
            )
            return int((final_count or 0) < (total or 0))
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--batch-size", type=int, default=250)
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")
    return asyncio.run(run(args.batch_size))


if __name__ == "__main__":
    raise SystemExit(main())
