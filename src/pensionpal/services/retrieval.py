"""Vector retrieval of grounded document passages for chat."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pensionpal.db.models import (
    Chunk,
    Document,
    DocumentChunk,
    EmbeddingCache,
    LocalDocumentChunk,
)
from pensionpal.llm.embeddings import EmbeddingError, GeminiEmbedder
from pensionpal.llm.local_embeddings import LocalFastEmbedder

logger = logging.getLogger("pensionpal.retrieval")


class Retriever(Protocol):
    async def retrieve(self, question: str) -> list[Evidence]: ...


class QueryEmbedder(Protocol):
    model: str
    dims: int

    async def embed_query(self, text: str) -> list[float]: ...


@dataclass(frozen=True)
class Evidence:
    reference: str
    document_id: str
    title: str
    source_url: str | None
    page_no: int
    headings: list[str]
    text: str
    distance: float

    def citation(self) -> dict[str, str | int | list[str] | None]:
        return {
            "reference": self.reference,
            "document_id": self.document_id,
            "title": self.title,
            "source_url": self.source_url,
            "page_no": self.page_no,
            "headings": self.headings,
        }


class EmbeddingCacheIncomplete(RuntimeError):
    """The selected model has not embedded the full searchable chunk set."""


class DocumentRetriever:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        embedder: GeminiEmbedder,
        *,
        limit: int = 5,
        max_distance: float = 0.65,
    ) -> None:
        self.sessions = sessions
        self.embedder = embedder
        self.limit = limit
        self.max_distance = max_distance

    async def retrieve(self, question: str) -> list[Evidence]:
        query_vector = await self.embedder.embed_query(question)
        distance = DocumentChunk.embedding.cosine_distance(query_vector)
        statement = (
            select(DocumentChunk, Document, distance.label("distance"))
            .join(Document, Document.id == DocumentChunk.document_id)
            .where(
                DocumentChunk.embedding_model == self.embedder.model,
                distance <= self.max_distance,
            )
            .order_by(distance)
            .limit(self.limit)
        )
        async with self.sessions() as session:
            rows = (await session.execute(statement)).all()
        return [
            Evidence(
                reference=f"D{index}",
                document_id=document.external_id,
                title=document.title,
                source_url=document.source_url,
                page_no=chunk.page_no,
                headings=list(chunk.headings or []),
                text=chunk.text,
                distance=float(distance_value),
            )
            for index, (chunk, document, distance_value) in enumerate(rows, 1)
        ]


class LocalDocumentRetriever:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        embedder: LocalFastEmbedder,
        *,
        limit: int = 5,
        max_distance: float = 0.65,
    ) -> None:
        self.sessions = sessions
        self.embedder = embedder
        self.limit = limit
        self.max_distance = max_distance

    async def retrieve(self, question: str) -> list[Evidence]:
        query_vector = await self.embedder.embed_query(question)
        distance = LocalDocumentChunk.embedding.cosine_distance(query_vector)
        statement = (
            select(LocalDocumentChunk, Document, distance.label("distance"))
            .join(Document, Document.id == LocalDocumentChunk.document_id)
            .where(
                LocalDocumentChunk.embedding_model == self.embedder.model,
                distance <= self.max_distance,
            )
            .order_by(distance)
            .limit(self.limit)
        )
        async with self.sessions() as session:
            rows = (await session.execute(statement)).all()
        return [
            Evidence(
                reference=f"D{index}",
                document_id=document.external_id,
                title=document.title,
                source_url=document.source_url,
                page_no=chunk.page_no,
                headings=list(chunk.headings or []),
                text=chunk.text,
                distance=float(distance_value),
            )
            for index, (chunk, document, distance_value) in enumerate(rows, 1)
        ]


class CachedVectorRetriever:
    """Exact cosine search over chunks cached for one model and dimension."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        embedder: QueryEmbedder,
        *,
        strategy: str,
        limit: int = 5,
        max_distance: float = 0.65,
    ) -> None:
        self.sessions = sessions
        self.embedder = embedder
        self.strategy = strategy
        self.limit = limit
        self.max_distance = max_distance

    async def retrieve(self, question: str) -> list[Evidence]:
        async with self.sessions() as session:
            filters = (
                Chunk.strategy == self.strategy,
                Chunk.kind != "parent",
            )
            expected = (
                await session.scalar(
                    select(func.count()).select_from(Chunk).where(*filters)
                )
                or 0
            )
            statement = (
                select(Chunk, Document, EmbeddingCache.vector)
                .join(Document, Document.id == Chunk.document_id)
                .join(EmbeddingCache, EmbeddingCache.sha256 == Chunk.sha256)
                .where(
                    *filters,
                    EmbeddingCache.model == self.embedder.model,
                    EmbeddingCache.dims == self.embedder.dims,
                )
            )
            rows = list((await session.execute(statement)).all())
        if len(rows) != expected:
            raise EmbeddingCacheIncomplete(
                f"{self.embedder.model}@{self.embedder.dims} has cached vectors for "
                f"{len(rows)} of {expected} searchable chunks"
            )

        query = await self.embedder.embed_query(question)
        scored = []
        for chunk, document, vector in rows:
            if len(vector) != len(query):
                raise EmbeddingError(
                    "Cached document and query embeddings have different dimensions"
                )
            similarity = sum(
                left * right for left, right in zip(query, vector, strict=True)
            )
            distance = 1 - similarity
            if distance <= self.max_distance:
                scored.append((distance, chunk, document))
        scored.sort(key=lambda result: result[0])
        return [
            Evidence(
                reference=f"D{index}",
                document_id=document.external_id,
                title=document.title,
                source_url=document.source_url,
                page_no=chunk.page_no,
                headings=list(chunk.headings or []),
                text=chunk.text,
                distance=float(distance),
            )
            for index, (distance, chunk, document) in enumerate(scored[: self.limit], 1)
        ]


class FallbackRetriever:
    """Use Gemini only with a complete compatible cache; otherwise use local vectors."""

    def __init__(self, primary: Retriever | None, fallback: Retriever) -> None:
        self.primary = primary
        self.fallback = fallback
        self._primary_disabled = False

    async def retrieve(self, question: str) -> list[Evidence]:
        if self.primary is not None and not self._primary_disabled:
            try:
                return await self.primary.retrieve(question)
            except (EmbeddingCacheIncomplete, EmbeddingError) as error:
                if isinstance(error, EmbeddingError) and error.status == 429:
                    self._primary_disabled = True
                    logger.warning(
                        "Gemini retrieval disabled after HTTP 429; "
                        "using local retrieval until restart"
                    )
                logger.warning(
                    "Gemini retrieval unavailable; using local retrieval: %s", error
                )
        return await self.fallback.retrieve(question)
