"""Compare exact PostgreSQL cosine search with pgvector HNSW on the BGE corpus."""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine

from pensionpal.config import Settings
from pensionpal.db.models import BgeSearchVector, Chunk, Document
from pensionpal.db.session import make_sessionmaker
from pensionpal.llm.local_embeddings import LocalFastEmbedder
from pensionpal.retrieval.evalset import (
    first_hit,
    load_cases,
    relevance_metrics,
    summarise,
)
from pensionpal.retrieval.vector import (
    BGE_SEARCH_DIMENSIONS,
    BGE_SEARCH_MODEL,
    SEARCH_CHUNK_STRATEGY,
)


async def ranked_rows(
    sessions,
    vector: list[float],
    *,
    limit: int,
    ef_search: int,
    exact: bool,
) -> tuple[list[dict], float]:
    distance = BgeSearchVector.embedding.cosine_distance(vector)
    statement = (
        select(
            BgeSearchVector.chunk_id,
            Document.title,
            Document.source_url,
            Chunk.metadata_,
            Chunk.page_no,
            Chunk.page_end,
            Chunk.headings,
            Chunk.text,
            distance.label("distance"),
        )
        .join(Chunk, Chunk.id == BgeSearchVector.chunk_id)
        .join(Document, Document.id == BgeSearchVector.document_id)
        .where(
            Chunk.strategy == SEARCH_CHUNK_STRATEGY,
            Chunk.kind != "parent",
        )
        .order_by(distance)
        .limit(limit)
    )
    async with sessions() as session, session.begin():
        await session.execute(
            select(func.set_config("hnsw.ef_search", str(ef_search), True))
        )
        await session.execute(
            select(func.set_config("enable_indexscan", "off" if exact else "on", True))
        )
        await session.execute(
            select(func.set_config("enable_seqscan", "on" if exact else "off", True))
        )
        started = time.perf_counter()
        rows = (await session.execute(statement)).all()
        elapsed_ms = (time.perf_counter() - started) * 1000
    return (
        [
            {
                "chunk_id": row.chunk_id,
                "document": row.title,
                "url": row.source_url or "",
                "path": (row.metadata_ or {}).get("path", ""),
                "page_no": row.page_no,
                "page_end": row.page_end,
                "headings": list(row.headings or []),
                "text": row.text,
                "distance": float(row.distance),
            }
            for row in rows
        ],
        elapsed_ms,
    )


async def run(database_url: str, ef_values: list[int], top_k: int, show: bool) -> int:
    settings = Settings(
        app_env="ci",
        database_url=database_url,
        _env_file=None,
    )
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    sessions = make_sessionmaker(engine)
    embedder = LocalFastEmbedder(
        model=BGE_SEARCH_MODEL,
        cache_dir=settings.local_embedding_cache_dir,
        threads=settings.local_embedding_threads,
    )
    try:
        cases = load_cases(Path("eval/retrieval_set.jsonl"))
        vectors = await embedder.embed_queries([case.question for case in cases])
        if len(vectors) != len(cases) or any(
            len(vector) != BGE_SEARCH_DIMENSIONS for vector in vectors
        ):
            raise ValueError("BGE query embedder returned an invalid vector set")

        async with sessions() as session:
            vector_count = await session.scalar(
                select(func.count()).select_from(BgeSearchVector)
            )
            index_bytes = await session.scalar(
                select(func.pg_relation_size("ix_bge_search_vectors_embedding_hnsw"))
            )
            table_bytes = await session.scalar(
                select(func.pg_table_size("bge_search_vectors"))
            )

        exact_results, exact_latencies = [], []
        for vector in vectors:
            rows, latency = await ranked_rows(
                sessions,
                vector,
                limit=top_k,
                ef_search=max(ef_values),
                exact=True,
            )
            exact_results.append(rows)
            exact_latencies.append(latency)
        print(
            json.dumps(
                {
                    "model": BGE_SEARCH_MODEL,
                    "dimensions": BGE_SEARCH_DIMENSIONS,
                    "vectors": vector_count,
                    "table_bytes": table_bytes,
                    "hnsw_index_bytes": index_bytes,
                    "exact_avg_search_ms": statistics.mean(exact_latencies),
                },
                indent=2,
            )
        )

        for ef_search in ef_values:
            results, latencies, recalls = [], [], []
            for vector, exact_rows in zip(vectors, exact_results, strict=True):
                rows, latency = await ranked_rows(
                    sessions,
                    vector,
                    limit=top_k,
                    ef_search=ef_search,
                    exact=False,
                )
                results.append(rows)
                latencies.append(latency)
                exact_ids = {row["chunk_id"] for row in exact_rows}
                found_ids = {row["chunk_id"] for row in rows}
                recalls.append(
                    len(exact_ids & found_ids) / len(exact_ids) if exact_ids else 1.0
                )

            answerable = [
                (case, rows)
                for case, rows in zip(cases, results, strict=True)
                if case.answerable
            ]
            ranks = [first_hit(case, rows) for case, rows in answerable]
            measurements = {
                "ef_search": ef_search,
                "mean_recall_at_k_vs_exact": statistics.mean(recalls),
                "avg_search_ms": statistics.mean(latencies),
                "median_search_ms": statistics.median(latencies),
                "hit": summarise(ranks, top_k)["hit"],
                "mrr": summarise(ranks, top_k)["mrr"],
                **relevance_metrics(
                    [case for case, _ in answerable],
                    [rows for _, rows in answerable],
                    top_k,
                ),
            }
            print(json.dumps(measurements, indent=2))
            if show:
                for case, rows in zip(cases, results, strict=True):
                    print(
                        json.dumps(
                            {
                                "question": case.question,
                                "ef_search": ef_search,
                                "top": [
                                    {
                                        "title": row["document"],
                                        "page": row["page_no"],
                                        "distance": row["distance"],
                                        "text": row["text"][:240],
                                    }
                                    for row in rows[:5]
                                ],
                            },
                            ensure_ascii=False,
                        )
                    )
        return 0
    finally:
        await embedder.aclose()
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--database-url",
        required=True,
        help="Explicit PostgreSQL URL containing the migrated BGE projection",
    )
    parser.add_argument(
        "--ef-search",
        type=int,
        nargs=3,
        default=[40, 100, 200],
        metavar=("LOW", "MEDIUM", "HIGH"),
    )
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    if any(not 1 <= value <= 1000 for value in args.ef_search):
        parser.error("--ef-search values must be between 1 and 1000")
    if len(set(args.ef_search)) != 3:
        parser.error("--ef-search values must be distinct")
    if not 1 <= args.top_k <= 100:
        parser.error("--top-k must be between 1 and 100")
    return asyncio.run(run(args.database_url, args.ef_search, args.top_k, args.show))


if __name__ == "__main__":
    raise SystemExit(main())
