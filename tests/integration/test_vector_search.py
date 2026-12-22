import asyncio
import hashlib
import uuid

from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from pensionpal.db.models import (
    BgeSearchVector,
    Chunk,
    Document,
    EmbeddingCache,
)
from pensionpal.db.session import make_engine, make_sessionmaker
from pensionpal.retrieval.retriever import BgeHnswRetriever
from pensionpal.retrieval.vector import (
    BGE_SEARCH_DIMENSIONS,
    BGE_SEARCH_MODEL,
    project_cached_chunks,
)

PARENT_REVISION = "d12e8f4a91b6"  # pragma: allowlist secret (Alembic revision ID)


class FakeBgeEmbedder:
    model = BGE_SEARCH_MODEL
    dims = BGE_SEARCH_DIMENSIONS

    def __init__(self):
        self.calls = 0

    async def embed_query(self, text):
        self.calls += 1
        vector = [0.0] * self.dims
        vector[0 if "transfer" in text.lower() else 1] = 1.0
        return vector


async def test_cached_projection_search_filters_and_duplicate_indexing(database_url):
    engine = make_engine(type("Settings", (), {"database_url": database_url})())
    sessions = make_sessionmaker(engine)
    suffix = uuid.uuid4().hex
    vectors = []
    async with sessions() as session:
        for index, (title, category) in enumerate(
            [("PF transfer guide", "transfer"), ("Pension guide", "pension")]
        ):
            content = f"Document {suffix} chunk {index}"
            digest = hashlib.sha256(content.encode()).hexdigest()
            document = Document(
                external_id=f"{suffix}-{index}",
                title=title,
                source_url=f"https://example.test/{suffix}/{index}",
                doc_type="guidance",
                sha256=hashlib.sha256(f"doc-{suffix}-{index}".encode()).hexdigest(),
                metadata_={
                    "topic": [category],
                    "benefit": ["transfer" if index == 0 else "withdrawal"],
                    "year": 2024 + index,
                },
            )
            session.add(document)
            await session.flush()
            chunk = Chunk(
                document_id=document.id,
                strategy="structure",
                ordinal=0,
                kind="leaf",
                page_no=1,
                page_end=1,
                headings=[title],
                metadata_={"topic": category},
                tokens=5,
                sha256=digest,
                text=content,
            )
            session.add(chunk)
            vector = [0.0] * BGE_SEARCH_DIMENSIONS
            vector[index] = 1.0
            session.add(
                EmbeddingCache(
                    sha256=digest,
                    model=BGE_SEARCH_MODEL,
                    dims=BGE_SEARCH_DIMENSIONS,
                    vector=vector,
                )
            )
            vectors.append((document, chunk, vector))
        await session.commit()

    async with sessions() as session:
        first_count, cursor = await project_cached_chunks(
            session, document_id=vectors[0][0].id
        )
        second_count, _ = await project_cached_chunks(
            session, document_id=vectors[0][0].id
        )
        await session.commit()
        assert first_count == 1
        assert second_count == 0
        assert cursor == vectors[0][1].id
        document_ids = [document.id for document, _, _ in vectors]
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BgeSearchVector)
                .where(BgeSearchVector.document_id == document_ids[0])
            )
            == 1
        )

        count, _ = await project_cached_chunks(session, document_id=document_ids[1])
        await session.commit()
        assert count == 1
        assert (
            await session.scalar(
                select(func.count())
                .select_from(BgeSearchVector)
                .where(BgeSearchVector.document_id.in_(document_ids))
            )
            == 2
        )
        index_exists = await session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_indexes "
                "WHERE indexname = 'ix_bge_search_vectors_embedding_hnsw')"
            )
        )
        assert index_exists

    embedder = FakeBgeEmbedder()
    retriever = BgeHnswRetriever(sessions, embedder, ef_search=40)
    results = await retriever.search(
        "PF transfer",
        limit=2,
        doc_type="guidance",
        year=2024,
        topic="transfer",
        benefit="transfer",
        exact=True,
    )
    assert len(results) == 1
    assert results[0].title == "PF transfer guide"
    assert results[0].similarity > 0.99
    assert embedder.calls == 1
    await engine.dispose()


def test_bge_projection_migration_downgrade_and_upgrade(database_url):
    config = Config("alembic.ini")
    command.downgrade(config, PARENT_REVISION)

    async def projection_table_exists():
        engine = create_async_engine(database_url)
        try:
            async with engine.connect() as connection:
                return await connection.scalar(
                    text("SELECT to_regclass('bge_search_vectors')")
                )
        finally:
            await engine.dispose()

    assert asyncio.run(projection_table_exists()) is None
    command.upgrade(config, "head")
    assert asyncio.run(projection_table_exists()) == "bge_search_vectors"
