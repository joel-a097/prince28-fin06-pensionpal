"""Persistence and reporting for token-based document chunks."""

from __future__ import annotations

import random
from copy import deepcopy
from typing import Any

from sqlalchemy import delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from pensionpal.db.models import Chunk, Document, Page
from pensionpal.ingest.chunk import ChunkData, tokens

EXCLUDED_METADATA = {
    "extract",
    "parser",
    "pages",
    "tables",
    "chars",
    "summary",
}


def copied_metadata(document: Document) -> dict[str, Any]:
    return {
        key: deepcopy(value)
        for key, value in document.metadata_.items()
        if key not in EXCLUDED_METADATA
    }


class ChunkRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def pages(self, document_id: int) -> list[Page]:
        rows = await self.session.scalars(
            select(Page).where(Page.document_id == document_id).order_by(Page.page_no)
        )
        return list(rows)

    async def exists(self, document_id: int, strategy: str) -> bool:
        return (
            await self.session.scalar(
                select(
                    exists().where(
                        Chunk.document_id == document_id,
                        Chunk.strategy == strategy,
                    )
                )
            )
        ) is True

    async def todo(self, strategy: str, *, limit: int = 0) -> list[Document]:
        has_pages = exists().where(Page.document_id == Document.id)
        has_chunks = exists().where(
            Chunk.document_id == Document.id,
            Chunk.strategy == strategy,
        )
        stmt = select(Document).where(has_pages, ~has_chunks).order_by(Document.id)
        if limit:
            stmt = stmt.limit(limit)
        return list(await self.session.scalars(stmt))

    async def replace(
        self, document_id: int, strategy: str, chunks: list[ChunkData]
    ) -> int:
        """Replace one strategy while holding the document row lock until commit."""
        document = await self.session.scalar(
            select(Document).where(Document.id == document_id).with_for_update()
        )
        if document is None:
            raise ValueError(f"document {document_id} does not exist")
        await self.session.execute(
            delete(Chunk).where(
                Chunk.document_id == document_id,
                Chunk.strategy == strategy,
            )
        )
        await self.session.flush()
        metadata = copied_metadata(document)
        parents = [chunk for chunk in chunks if chunk.parent_ordinal is None]
        children = [chunk for chunk in chunks if chunk.parent_ordinal is not None]
        parent_ids: dict[int, int] = {}
        parent_rows: list[Chunk] = []
        for chunk in parents:
            row = self._row(document_id, strategy, chunk, metadata)
            self.session.add(row)
            parent_rows.append(row)
        await self.session.flush()
        for chunk, row in zip(parents, parent_rows):
            parent_ids[chunk.ordinal] = row.id

        child_rows: list[Chunk] = []
        for chunk in children:
            parent_id = parent_ids.get(chunk.parent_ordinal)
            if parent_id is None:
                raise ValueError(
                    f"chunk {chunk.ordinal} references missing parent "
                    f"{chunk.parent_ordinal}"
                )
            row = self._row(document_id, strategy, chunk, metadata, parent_id=parent_id)
            self.session.add(row)
            child_rows.append(row)
        await self.session.flush()
        return len(parent_rows) + len(child_rows)

    @staticmethod
    def _row(
        document_id: int,
        strategy: str,
        chunk: ChunkData,
        metadata: dict[str, Any],
        *,
        parent_id: int | None = None,
    ) -> Chunk:
        return Chunk(
            document_id=document_id,
            parent_id=parent_id,
            strategy=strategy,
            ordinal=chunk.ordinal,
            kind=chunk.kind,
            page_no=chunk.page_no,
            page_end=chunk.page_end,
            headings=list(chunk.headings),
            metadata_=deepcopy(metadata),
            tokens=chunk.tokens or tokens(chunk.text),
            sha256=chunk.sha256,
            text=chunk.text,
        )

    async def refresh_metadata(self, document_id: int) -> int:
        document = await self.session.get(Document, document_id)
        if document is None:
            raise ValueError(f"document {document_id} does not exist")
        metadata = copied_metadata(document)
        chunks = await self.session.scalars(
            select(Chunk).where(Chunk.document_id == document_id)
        )
        rows = list(chunks)
        for chunk in rows:
            chunk.metadata_ = deepcopy(metadata)
        await self.session.flush()
        return len(rows)

    async def stats(self, strategy: str, *, max_tokens: int = 400) -> dict[str, Any]:
        rows = await self.session.execute(
            select(Chunk.tokens, Chunk.sha256)
            .where(Chunk.strategy == strategy, Chunk.kind != "parent")
            .order_by(Chunk.document_id, Chunk.ordinal)
        )
        values = list(rows)
        lengths = sorted(row.tokens for row in values)
        hashes = [row.sha256 for row in values]
        return {
            "strategy": strategy,
            "chunks": len(lengths),
            "median": _percentile(lengths, 50),
            "p10": _percentile(lengths, 10),
            "p90": _percentile(lengths, 90),
            "min": lengths[0] if lengths else 0,
            "max": lengths[-1] if lengths else 0,
            "tiny": sum(length < max_tokens * 0.25 for length in lengths),
            "oversized": sum(length > max_tokens for length in lengths),
            "duplicates": len(hashes) - len(set(hashes)),
        }

    async def sample(
        self, strategy: str, *, count: int = 5, seed: int = 11
    ) -> list[Chunk]:
        if count < 0:
            raise ValueError("count must be non-negative")
        rows = list(
            await self.session.scalars(
                select(Chunk)
                .where(Chunk.strategy == strategy, Chunk.kind != "parent")
                .order_by(Chunk.document_id, Chunk.ordinal)
            )
        )
        return random.Random(seed).sample(rows, min(count, len(rows)))


def _percentile(values: list[int], percentile: int) -> float:
    if not values:
        return 0
    position = (len(values) - 1) * percentile / 100
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    fraction = position - lower
    return values[lower] + (values[upper] - values[lower]) * fraction
