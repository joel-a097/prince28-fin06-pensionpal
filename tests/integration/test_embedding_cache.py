import hashlib

import pytest
from sqlalchemy import select

from pensionpal.db.models import Chunk, Document, EmbeddingCache
from pensionpal.db.session import make_engine, make_sessionmaker
from pensionpal.ingest.embed import FakeEmbedder, cache_counts, embed_chunks
from pensionpal.services.retrieval import (
    CachedVectorRetriever,
    EmbeddingCacheIncomplete,
)


@pytest.mark.asyncio
async def test_cache_deduplicates_text_and_separates_models(database_url):
    engine = make_engine(type("Settings", (), {"database_url": database_url})())
    sessions = make_sessionmaker(engine)
    text = "Transfer a provident fund account to the new employer."
    digest = hashlib.sha256(text.encode()).hexdigest()
    async with sessions() as session:
        for index in range(2):
            document = Document(
                external_id=f"cache-test-{index}",
                title=f"Test document {index}",
                source_url=None,
                licence=None,
                doc_type="corpus",
                published_on=None,
                sha256=f"document-hash-{index}",
                metadata_={},
            )
            session.add(document)
            await session.flush()
            session.add(
                Chunk(
                    document_id=document.id,
                    strategy="structure",
                    ordinal=0,
                    kind="leaf",
                    page_no=1,
                    page_end=1,
                    headings=[],
                    metadata_={},
                    tokens=9,
                    sha256=digest,
                    text=text,
                )
            )
        await session.commit()

    embedder = FakeEmbedder(model="fake-a", dims=8)
    async with sessions() as session:
        counts = await embed_chunks(session, embedder, "structure", batch_size=1)
        cached = await cache_counts(session, embedder, "structure")
    assert counts == {"embedded": 1, "tokens": len(text) // 4, "batches": 1}
    assert embedder.calls == 1
    assert cached == {"texts": 1, "cached": 1, "missing": 0}

    other_model = FakeEmbedder(model="fake-b", dims=8)
    async with sessions() as session:
        separate = await embed_chunks(session, other_model, "structure")
        rows = list(await session.scalars(select(EmbeddingCache)))
    assert separate["embedded"] == 1
    assert {row.model for row in rows} == {"fake-a", "fake-b"}

    retriever = CachedVectorRetriever(
        sessions, FakeEmbedder(model="fake-a", dims=8), strategy="structure"
    )
    evidence = await retriever.retrieve("Transfer a provident account")
    assert len(evidence) == 2
    assert {item.title for item in evidence} == {"Test document 0", "Test document 1"}

    incompatible = CachedVectorRetriever(
        sessions, FakeEmbedder(model="fake-a", dims=4), strategy="structure"
    )
    with pytest.raises(EmbeddingCacheIncomplete):
        await incompatible.retrieve("Transfer a provident account")
    await engine.dispose()
