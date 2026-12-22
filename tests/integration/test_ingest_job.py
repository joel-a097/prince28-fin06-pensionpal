"""Exercise ingestion state against a migrated PostgreSQL database."""

import asyncio
import hashlib
from types import SimpleNamespace

import httpx
import pytest
from arq import Retry
from sqlalchemy import select

from pensionpal.db.models import (
    BgeSearchVector,
    Chunk,
    Document,
    EmbeddingCache,
    IngestItem,
    IngestJob,
)
from pensionpal.db.session import make_engine, make_sessionmaker
from pensionpal.ingest.embed import FakeEmbedder
from pensionpal.retrieval.vector import BGE_SEARCH_DIMENSIONS, BGE_SEARCH_MODEL
from pensionpal.workers.ingest import ingest_document, process


def context(database_url):
    settings = SimpleNamespace(ingest_max_tries=3, ingest_job_timeout=60)
    engine = make_engine(SimpleNamespace(database_url=database_url))
    return engine, make_sessionmaker(engine), settings


class FakeBgeEmbedder:
    model = BGE_SEARCH_MODEL
    dims = BGE_SEARCH_DIMENSIONS

    def __init__(self):
        self.calls = 0

    async def embed_documents(self, texts):
        self.calls += 1
        return [[1.0, *([0.0] * (self.dims - 1))] for _ in texts]


async def queued_item(sessionmaker, path, *, via="http"):
    payload = path.read_bytes() if path.exists() else b"missing file"
    record = {
        "url": "https://example.test/document",
        "path": str(path),
        "source": "test",
        "licence": "test fixture",
        "title": path.name,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "status": "downloaded",
        "via": via,
    }
    async with sessionmaker() as session:
        job = IngestJob(id=hashlib.md5(str(path).encode()).hexdigest(), requested=1)
        item = IngestItem(job=job, record=record)
        session.add(job)
        await session.flush()
        item_id = item.id
        await session.commit()
    return item_id, record


@pytest.mark.asyncio
async def test_worker_parses_and_persists_manifest_file(database_url, tmp_path):
    path = tmp_path / "notice.md"
    path.write_text(
        "# Test notice\n\nThis document explains a sample pension claim process."
    )
    engine, sessionmaker, settings = context(database_url)
    item_id, _ = await queued_item(sessionmaker, path)
    async with httpx.AsyncClient() as client:
        cache_embedder = FakeEmbedder(model="worker-test", dims=8)
        search_embedder = FakeBgeEmbedder()
        ctx = {
            "settings": settings,
            "sessionmaker": sessionmaker,
            "http": client,
            "extract": None,
            "cache_embedder": cache_embedder,
            "search_embedder": search_embedder,
        }
        result = await ingest_document(ctx, item_id)
        requests_after_first = cache_embedder.calls
        search_calls_after_first = search_embedder.calls
        repeated = await process(ctx, item_id)
        assert repeated[0] == "skipped"
        assert cache_embedder.calls == requests_after_first
        assert search_embedder.calls == search_calls_after_first
    async with sessionmaker() as session:
        item = await session.get(IngestItem, item_id)
    assert result == "done"
    assert item.status == "done"
    assert item.attempts == 1
    assert item.pages >= 1
    async with sessionmaker() as session:
        document = await session.scalar(
            select(Document).where(
                Document.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
            )
        )
        chunks = list(
            await session.scalars(select(Chunk).where(Chunk.document_id == document.id))
        )
        cache_rows = list(
            await session.scalars(
                select(EmbeddingCache).where(EmbeddingCache.model == "worker-test")
            )
        )
        leaf_hashes = {chunk.sha256 for chunk in chunks if chunk.kind != "parent"}
        bge_rows = list(
            await session.scalars(
                select(EmbeddingCache).where(
                    EmbeddingCache.model == BGE_SEARCH_MODEL,
                    EmbeddingCache.sha256.in_(leaf_hashes),
                )
            )
        )
        projected = list(
            await session.scalars(
                select(BgeSearchVector).where(
                    BgeSearchVector.document_id == document.id
                )
            )
        )
    assert chunks
    assert cache_rows
    assert len({chunk.sha256 for chunk in chunks if chunk.kind != "parent"}) == len(
        cache_rows
    )
    assert len(bge_rows) == len(leaf_hashes)
    assert len(projected) == len([chunk for chunk in chunks if chunk.kind != "parent"])
    await engine.dispose()


@pytest.mark.asyncio
async def test_worker_stores_chunks_before_failed_extraction(
    database_url, tmp_path, monkeypatch
):
    from pensionpal.llm.extract import Extraction

    path = tmp_path / "extract-failure.md"
    path.write_text("# Transfer\n\nThis parsed text must still be chunked.")
    engine, sessionmaker, settings = context(database_url)
    item_id, _ = await queued_item(sessionmaker, path)

    async def fail_extraction(*_args, **_kwargs):
        return Extraction(record=None, errors=["invalid metadata"])

    monkeypatch.setattr("pensionpal.workers.ingest.extract", fail_extraction)
    async with httpx.AsyncClient() as client:
        result = await ingest_document(
            {
                "settings": settings,
                "sessionmaker": sessionmaker,
                "http": client,
                "paced_gateway": object(),
                "extract": {
                    "version": "v1",
                    "chars": 1000,
                    "schema": object,
                    "prompt": "extract",
                },
            },
            item_id,
        )
    async with sessionmaker() as session:
        item = await session.get(IngestItem, item_id)
        document = await session.scalar(
            select(Document).where(
                Document.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
            )
        )
        chunks = list(
            await session.scalars(select(Chunk).where(Chunk.document_id == document.id))
        )
    assert result == "failed"
    assert "extract: invalid metadata" in item.error
    assert chunks
    await engine.dispose()


@pytest.mark.asyncio
async def test_reprocessing_same_content_does_not_duplicate_document(
    database_url, tmp_path
):
    path = tmp_path / "same.md"
    path.write_text(
        "# Idempotent\n\nThis content should be stored once by its content hash."
    )
    engine, sessionmaker, settings = context(database_url)
    item_id, _ = await queued_item(sessionmaker, path)
    async with httpx.AsyncClient() as client:
        ctx = {
            "settings": settings,
            "sessionmaker": sessionmaker,
            "http": client,
            "extract": None,
        }
        first = await process(ctx, item_id)
        second = await process(ctx, item_id)
    async with sessionmaker() as session:
        docs = list(
            await session.scalars(
                select(Document).where(
                    Document.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
                )
            )
        )
    assert first[0] == "done"
    assert second[0] == "skipped"
    assert len(docs) == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_same_content_does_not_duplicate_document(
    database_url, tmp_path
):
    first_path = tmp_path / "first.md"
    second_path = tmp_path / "second.md"
    content = "# Concurrent\n\nThe same content is ingested simultaneously."
    first_path.write_text(content)
    second_path.write_text(content)
    engine, sessionmaker, settings = context(database_url)
    first_id, _ = await queued_item(sessionmaker, first_path)
    second_id, _ = await queued_item(sessionmaker, second_path)
    async with httpx.AsyncClient() as client:
        ctx = {
            "settings": settings,
            "sessionmaker": sessionmaker,
            "http": client,
            "extract": None,
        }
        results = await asyncio.gather(
            process(ctx, first_id),
            process(ctx, second_id),
        )
    async with sessionmaker() as session:
        docs = list(
            await session.scalars(
                select(Document).where(
                    Document.sha256
                    == hashlib.sha256(first_path.read_bytes()).hexdigest()
                )
            )
        )
        assert len(docs) == 1
        chunks = list(
            await session.scalars(
                select(Chunk).where(
                    Chunk.document_id == docs[0].id,
                    Chunk.strategy == "structure",
                )
            )
        )
    assert sorted(result[0] for result in results) == ["done", "skipped"]
    assert chunks
    assert len({chunk.ordinal for chunk in chunks}) == len(chunks)
    parent_ids = {chunk.id for chunk in chunks if chunk.kind == "parent"}
    assert all(
        chunk.parent_id in parent_ids for chunk in chunks if chunk.parent_id is not None
    )
    await engine.dispose()


@pytest.mark.asyncio
async def test_missing_manual_file_becomes_dead_letter(database_url, tmp_path):
    path = tmp_path / "missing.pdf"
    engine, sessionmaker, settings = context(database_url)
    item_id, record = await queued_item(sessionmaker, path, via="manual")
    record["path"] = str(path)
    async with sessionmaker() as session:
        item = await session.get(IngestItem, item_id)
        item.record = record
        await session.commit()
    async with httpx.AsyncClient() as client:
        ctx = {
            "settings": settings,
            "sessionmaker": sessionmaker,
            "http": client,
            "extract": None,
        }
        result = await ingest_document(ctx, item_id)
    async with sessionmaker() as session:
        item = await session.get(IngestItem, item_id)
    assert result == "failed"
    assert "exists only on the laptop" in item.error
    await engine.dispose()


@pytest.mark.asyncio
async def test_transient_worker_error_is_rescheduled(
    database_url, tmp_path, monkeypatch
):
    path = tmp_path / "retry.md"
    path.write_text("payload")
    engine, sessionmaker, settings = context(database_url)
    item_id, _ = await queued_item(sessionmaker, path)

    async def fail_once(*_):
        raise OSError("temporary outage")

    monkeypatch.setattr("pensionpal.workers.ingest.process", fail_once)
    async with httpx.AsyncClient() as client:
        ctx = {
            "settings": settings,
            "sessionmaker": sessionmaker,
            "http": client,
            "extract": None,
        }
        with pytest.raises(Retry):
            await ingest_document(ctx, item_id)
    async with sessionmaker() as session:
        item = await session.get(IngestItem, item_id)
    assert item.status == "queued"
    assert item.attempts == 1
    assert "temporary outage" in item.error
    await engine.dispose()
