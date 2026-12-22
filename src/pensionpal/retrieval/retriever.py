"""Approximate BGE retrieval using the pgvector HNSW projection."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import extract, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pensionpal.db.models import BgeSearchVector, Chunk, Document
from pensionpal.retrieval.vector import BGE_SEARCH_DIMENSIONS, BGE_SEARCH_MODEL


class QueryEmbedder(Protocol):
    model: str
    dims: int

    async def embed_query(self, text: str) -> list[float]: ...


@dataclass(frozen=True)
class SearchMatch:
    chunk_id: int
    document_id: str
    title: str
    source_url: str | None
    doc_type: str
    page_no: int
    page_end: int
    headings: list[str]
    text: str
    distance: float

    @property
    def similarity(self) -> float:
        return 1.0 - self.distance


class BgeHnswRetriever:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        embedder: QueryEmbedder,
        *,
        ef_search: int = 100,
    ) -> None:
        if embedder.model != BGE_SEARCH_MODEL:
            raise ValueError(
                f"search index requires {BGE_SEARCH_MODEL}, got {embedder.model}"
            )
        if embedder.dims != BGE_SEARCH_DIMENSIONS:
            raise ValueError(
                f"search index requires {BGE_SEARCH_DIMENSIONS} dimensions, "
                f"got {embedder.dims}"
            )
        if not 1 <= ef_search <= 1000:
            raise ValueError("ef_search must be between 1 and 1000")
        self.sessions = sessions
        self.embedder = embedder
        self.ef_search = ef_search

    async def search(
        self,
        query: str,
        *,
        limit: int = 10,
        doc_type: str | None = None,
        year: int | None = None,
        topic: str | None = None,
        benefit: str | None = None,
        ef_search: int | None = None,
        exact: bool = False,
    ) -> list[SearchMatch]:
        if not query.strip():
            raise ValueError("query cannot be empty")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        search_effort = self.ef_search if ef_search is None else ef_search
        if not 1 <= search_effort <= 1000:
            raise ValueError("ef_search must be between 1 and 1000")

        vector = await self.embedder.embed_query(query)
        if len(vector) != BGE_SEARCH_DIMENSIONS or not all(
            math.isfinite(value) for value in vector
        ):
            raise ValueError("query embedder returned an invalid vector")

        distance = BgeSearchVector.embedding.cosine_distance(vector)
        statement = (
            select(
                BgeSearchVector.chunk_id,
                Document.external_id,
                Document.title,
                Document.source_url,
                Document.doc_type,
                Chunk.page_no,
                Chunk.page_end,
                Chunk.headings,
                Chunk.text,
                distance.label("distance"),
            )
            .join(Chunk, Chunk.id == BgeSearchVector.chunk_id)
            .join(Document, Document.id == BgeSearchVector.document_id)
            .where(
                Chunk.strategy == "structure",
                Chunk.kind != "parent",
            )
            .order_by(distance)
            .limit(limit)
        )
        if doc_type is not None:
            statement = statement.where(Document.doc_type == doc_type)
        if year is not None:
            statement = statement.where(
                or_(
                    extract("year", Document.published_on) == year,
                    Document.metadata_["year"].astext == str(year),
                    Document.metadata_["date"].astext.like(f"{year}%"),
                )
            )
        if topic is not None:
            statement = statement.where(
                or_(
                    Document.metadata_["topic"].contains([topic]),
                    Document.metadata_["topic"].astext == topic,
                )
            )
        if benefit is not None:
            statement = statement.where(
                or_(
                    Document.metadata_["benefit"].contains([benefit]),
                    Document.metadata_["benefit"].astext == benefit,
                )
            )

        async with self.sessions() as session, session.begin():
            await session.execute(
                select(func.set_config("hnsw.ef_search", str(search_effort), True))
            )
            await session.execute(
                select(func.set_config("hnsw.iterative_scan", "strict_order", True))
            )
            if exact:
                await session.execute(
                    select(func.set_config("enable_indexscan", "off", True))
                )
            rows = (await session.execute(statement)).all()

        return [
            SearchMatch(
                chunk_id=row.chunk_id,
                document_id=row.external_id,
                title=row.title,
                source_url=row.source_url,
                doc_type=row.doc_type,
                page_no=row.page_no,
                page_end=row.page_end,
                headings=list(row.headings or []),
                text=row.text,
                distance=float(row.distance),
            )
            for row in rows
        ]
