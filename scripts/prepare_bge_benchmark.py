"""Copy the read-only BGE cache into a fresh isolated database for benchmarking."""

from __future__ import annotations

import argparse
import asyncio
import math

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import create_async_engine

from pensionpal.config import get_settings
from pensionpal.db.models import BgeSearchVector, Chunk, Document, EmbeddingCache
from pensionpal.db.session import make_engine, make_sessionmaker
from pensionpal.retrieval.vector import (
    BGE_SEARCH_DIMENSIONS,
    BGE_SEARCH_MODEL,
    project_cached_chunks,
)


def _chunk_row(chunk: Chunk) -> dict:
    return {
        "id": chunk.id,
        "document_id": chunk.document_id,
        "parent_id": None,
        "strategy": chunk.strategy,
        "ordinal": chunk.ordinal,
        "kind": chunk.kind,
        "page_no": chunk.page_no,
        "page_end": chunk.page_end,
        "headings": chunk.headings,
        "metadata_": chunk.metadata_,
        "tokens": chunk.tokens,
        "sha256": chunk.sha256,
        "text": chunk.text,
    }


def _document_row(document: Document) -> dict:
    return {
        "id": document.id,
        "external_id": document.external_id,
        "title": document.title,
        "source_url": document.source_url,
        "licence": document.licence,
        "doc_type": document.doc_type,
        "published_on": document.published_on,
        "sha256": document.sha256,
        "metadata_": document.metadata_,
        "created_at": document.created_at,
        "updated_at": document.updated_at,
    }


async def prepare(target_url: str, batch_size: int) -> None:
    target_engine = create_async_engine(target_url, pool_pre_ping=True)
    source_engine = make_engine(get_settings())
    target_db = target_engine.url.database or ""

    if not target_db.startswith(("test_", "pensionpal_bench_")):
        raise ValueError(
            "target database name must start with 'test_' or 'pensionpal_bench_'"
        )
    if source_engine.url == target_engine.url:
        raise ValueError("source and target database URLs must be different")

    try:
        source_sessions = make_sessionmaker(source_engine)
        async with source_sessions() as source, source.begin():
            await source.execute(text("SET TRANSACTION READ ONLY"))
            rows = (
                await source.execute(
                    select(Chunk, Document, EmbeddingCache)
                    .join(Document, Document.id == Chunk.document_id)
                    .join(EmbeddingCache, EmbeddingCache.sha256 == Chunk.sha256)
                    .where(
                        Chunk.strategy == "structure",
                        Chunk.kind != "parent",
                        EmbeddingCache.model == BGE_SEARCH_MODEL,
                        EmbeddingCache.dims == BGE_SEARCH_DIMENSIONS,
                    )
                    .order_by(Chunk.id)
                )
            ).all()

        if not rows:
            raise RuntimeError("no cache-backed BGE chunks were found in source")

        documents = {}
        chunks = []
        embeddings = {}
        for chunk, document, cache in rows:
            vector = [float(value) for value in cache.vector]
            if len(vector) != BGE_SEARCH_DIMENSIONS or not all(
                math.isfinite(value) for value in vector
            ):
                raise ValueError(f"invalid BGE vector for chunk {chunk.id}")
            norm = math.sqrt(sum(value * value for value in vector))
            if not math.isclose(norm, 1.0, rel_tol=1e-3, abs_tol=1e-3):
                raise ValueError(f"non-normalized BGE vector for chunk {chunk.id}")
            documents[document.id] = _document_row(document)
            chunks.append(_chunk_row(chunk))
            embeddings[cache.sha256] = {
                "sha256": cache.sha256,
                "model": cache.model,
                "dims": cache.dims,
                "vector": vector,
                "created_at": cache.created_at,
            }

        target_sessions = make_sessionmaker(target_engine)
        async with target_sessions() as target, target.begin():
            extension = await target.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_extension "
                    "WHERE extname = 'vector')"
                )
            )
            if not extension:
                raise RuntimeError("target database does not have pgvector enabled")
            occupied = {
                "documents": await target.scalar(
                    select(func.count()).select_from(Document)
                ),
                "chunks": await target.scalar(select(func.count()).select_from(Chunk)),
                "projection": await target.scalar(
                    select(func.count()).select_from(BgeSearchVector)
                ),
            }
            if any(occupied.values()):
                raise RuntimeError(
                    f"target database must be empty; existing row counts: {occupied}"
                )

            await target.execute(insert(Document), list(documents.values()))
            await target.execute(insert(Chunk), chunks)
            await target.execute(insert(EmbeddingCache), list(embeddings.values()))

            cursor = 0
            projected = 0
            while True:
                count, next_cursor = await project_cached_chunks(
                    target, after_chunk_id=cursor, limit=batch_size
                )
                if not count:
                    break
                projected += count
                cursor = next_cursor

        print(
            f"Prepared isolated BGE benchmark corpus: "
            f"documents={len(documents)} chunks={len(chunks)} "
            f"unique_vectors={len(embeddings)} projected={projected}"
        )
    finally:
        await source_engine.dispose()
        await target_engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target-database-url", required=True)
    parser.add_argument("--batch-size", type=int, default=250)
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")
    asyncio.run(prepare(args.target_database_url, args.batch_size))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
