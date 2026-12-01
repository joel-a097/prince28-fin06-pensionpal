"""Chunk persistence against migrated PostgreSQL."""

import asyncio
import hashlib

import pytest
from sqlalchemy import select

from pensionpal.db.chunks import ChunkRepository
from pensionpal.db.models import Chunk, Document, Page
from pensionpal.ingest.chunk import chunk_fixed, chunk_structure


@pytest.mark.asyncio
async def test_replace_is_idempotent_and_copies_filtered_metadata(database_url):
    from pensionpal.db.session import make_engine, make_sessionmaker

    engine = make_engine(type("Settings", (), {"database_url": database_url})())
    sessions = make_sessionmaker(engine)
    async with sessions() as session, session.begin():
        document = Document(
            external_id=hashlib.sha256(b"chunk-test").hexdigest(),
            title="Chunk test",
            doc_type="corpus",
            sha256=hashlib.sha256(b"chunk-test-document").hexdigest(),
            metadata_={
                "source": "official",
                "category": "scheme",
                "pages": 1,
                "parser": "plain",
                "tables": 2,
                "chars": 90,
                "summary": "internal",
                "extract": {"prompt": "v1"},
            },
        )
        session.add(document)
        await session.flush()
        document_id = document.id
        session.add(
            Page(
                document_id=document_id,
                page_no=1,
                text="# Transfer\n\n"
                + "Transfer details remain under this heading. " * 12,
                headings=[],
            )
        )
        await session.flush()
        chunks = chunk_structure(
            await ChunkRepository(session).pages(document_id),
            max_tokens=10,
            parent_tokens=24,
            tiny_tokens=0,
        )
        repository = ChunkRepository(session)
        first_count = await repository.replace(document_id, "structure", chunks)
        second_count = await repository.replace(document_id, "structure", chunks)
        document.metadata_ = {
            **document.metadata_,
            "member_category": "employee",
            "extract": {"prompt": "v2"},
        }
        refreshed = await repository.refresh_metadata(document_id)

    async with sessions() as session:
        rows = list(
            await session.scalars(
                select(Chunk)
                .where(Chunk.document_id == document_id)
                .order_by(Chunk.ordinal)
            )
        )
        parents = {row.id for row in rows if row.kind == "parent"}
        children = [row for row in rows if row.parent_id is not None]
        assert first_count == second_count == len(rows)
        assert refreshed == len(rows)
        assert children and all(row.parent_id in parents for row in children)
        assert all(
            row.metadata_
            == {
                "source": "official",
                "category": "scheme",
                "member_category": "employee",
            }
            for row in rows
        )
        assert await ChunkRepository(session).exists(document_id, "structure")
        stats = await ChunkRepository(session).stats("structure", max_tokens=10)
        assert stats["chunks"] == len(children)
        samples_a = await ChunkRepository(session).sample("structure", count=3, seed=7)
        samples_b = await ChunkRepository(session).sample("structure", count=3, seed=7)
        assert [row.id for row in samples_a] == [row.id for row in samples_b]
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["fixed", "structure"])
async def test_concurrent_replacements_are_serialized(database_url, strategy):
    from pensionpal.db.session import make_engine, make_sessionmaker

    engine = make_engine(type("Settings", (), {"database_url": database_url})())
    sessions = make_sessionmaker(engine)
    async with sessions() as session, session.begin():
        digest = hashlib.sha256(f"parallel-{strategy}".encode()).hexdigest()
        document = Document(
            external_id=digest,
            title="Concurrent chunk replacement",
            doc_type="corpus",
            sha256=digest,
            metadata_={"source": "official"},
        )
        session.add(document)
        await session.flush()
        document_id = document.id
        session.add(
            Page(
                document_id=document_id,
                page_no=1,
                text="# Transfer\n\n"
                + "Online transfer requires a verified UAN and member details. " * 24,
                headings=[],
            )
        )
        await session.flush()
        pages = await ChunkRepository(session).pages(document_id)
        if strategy == "fixed":
            chunks = chunk_fixed(pages, max_tokens=12, overlap_tokens=3)
        else:
            chunks = chunk_structure(
                pages,
                max_tokens=12,
                parent_tokens=24,
                tiny_tokens=0,
            )
        expected_count = len(chunks)

    async def replace_concurrently():
        async with sessions() as session, session.begin():
            return await ChunkRepository(session).replace(document_id, strategy, chunks)

    for _ in range(3):
        counts = await asyncio.gather(*(replace_concurrently() for _ in range(3)))
        assert counts == [expected_count] * 3

    async with sessions() as session:
        rows = list(
            await session.scalars(
                select(Chunk)
                .where(
                    Chunk.document_id == document_id,
                    Chunk.strategy == strategy,
                )
                .order_by(Chunk.ordinal)
            )
        )
    assert len(rows) == expected_count
    assert len({row.ordinal for row in rows}) == expected_count
    parent_ids = {row.id for row in rows if row.kind == "parent"}
    assert all(row.parent_id in parent_ids for row in rows if row.parent_id is not None)
    if strategy == "structure":
        assert parent_ids
        assert any(row.parent_id is not None for row in rows)
    await engine.dispose()
