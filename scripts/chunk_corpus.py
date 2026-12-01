"""Chunk parsed documents with the selected strategy and persist the results."""

from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import exists, select

from pensionpal.config import get_settings
from pensionpal.db.chunks import ChunkRepository
from pensionpal.db.models import Document, Page
from pensionpal.db.session import make_engine, make_sessionmaker
from pensionpal.ingest.chunk import chunk_fixed, chunk_structure


async def process(args: argparse.Namespace) -> int:
    settings = get_settings()
    strategy = args.strategy or settings.chunk_strategy
    max_tokens = args.tokens or settings.chunk_tokens
    overlap_tokens = settings.chunk_overlap if args.overlap is None else args.overlap
    if max_tokens < 1:
        raise ValueError("--tokens must be positive")
    if overlap_tokens < 0 or overlap_tokens >= max_tokens:
        raise ValueError("--overlap must be non-negative and smaller than --tokens")

    engine = make_engine(settings)
    sessions = make_sessionmaker(engine)
    try:
        async with sessions() as session:
            has_pages = exists().where(Page.document_id == Document.id)
            if args.rebuild:
                stmt = select(Document.id).where(has_pages).order_by(Document.id)
                if args.limit:
                    stmt = stmt.limit(args.limit)
                document_ids = list(await session.scalars(stmt))
            else:
                todo = await ChunkRepository(session).todo(strategy, limit=args.limit)
                document_ids = [document.id for document in todo]

        processed = 0
        skipped = 0
        total_chunks = 0
        for document_id in document_ids:
            async with sessions() as session, session.begin():
                repository = ChunkRepository(session)
                if not args.rebuild and await repository.exists(document_id, strategy):
                    skipped += 1
                    continue
                pages = await repository.pages(document_id)
                if strategy == "fixed":
                    chunks = chunk_fixed(
                        pages,
                        max_tokens=max_tokens,
                        overlap_tokens=overlap_tokens,
                    )
                else:
                    chunks = chunk_structure(pages, max_tokens=max_tokens)
                total_chunks += await repository.replace(document_id, strategy, chunks)
                processed += 1
        print(
            f"strategy={strategy} documents={processed} skipped={skipped} "
            f"chunks={total_chunks} tokens={max_tokens} overlap={overlap_tokens}"
        )
        return 0
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strategy", choices=("structure", "fixed"))
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--tokens", type=int)
    parser.add_argument("--overlap", type=int)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit must be non-negative")
    if args.tokens is not None and args.tokens < 1:
        parser.error("--tokens must be positive")
    try:
        return asyncio.run(process(args))
    except KeyboardInterrupt:
        print("Stopped; completed document transactions remain saved.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
