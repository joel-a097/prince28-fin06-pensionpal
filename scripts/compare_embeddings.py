"""Compare embedding models on PensionPal's labeled questions using exact cosine search.

Examples:
  uv run python scripts/compare_embeddings.py gemini-embedding-001 local:BAAI/bge-small-en-v1.5 --show
  uv run python scripts/compare_embeddings.py gemini-embedding-001 gemini-embedding-001@256
  uv run python scripts/compare_embeddings.py local:sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import sys
import time
from pathlib import Path

from sqlalchemy import select

from pensionpal.config import get_settings
from pensionpal.db.models import Chunk, Document, EmbeddingCache
from pensionpal.db.session import make_engine, make_sessionmaker
from pensionpal.ingest.embed import (
    Embedder,
    build_embedder,
    cosine,
    embed_chunks,
)
from pensionpal.llm.embeddings import RETRYABLE_STATUS, EmbeddingError, TokenPace
from pensionpal.retrieval.evalset import Case, first_hit, load_cases, summarise

START, END = "<!-- embeddings:start -->", "<!-- embeddings:end -->"


async def load_vectors(
    session, embedder: Embedder, strategy: str
) -> list[tuple[dict, list[float]]]:
    statement = (
        select(Chunk, Document.title, Document.source_url, EmbeddingCache.vector)
        .join(Document, Document.id == Chunk.document_id)
        .join(EmbeddingCache, EmbeddingCache.sha256 == Chunk.sha256)
        .where(
            Chunk.strategy == strategy,
            Chunk.kind != "parent",
            EmbeddingCache.model == embedder.model,
            EmbeddingCache.dims == embedder.dims,
        )
    )
    rows = []
    for chunk, title, url, vector in await session.execute(statement):
        rows.append(
            (
                {
                    "document": title,
                    "url": url or "",
                    "path": chunk.metadata_.get("path", ""),
                    "chunk_hash": chunk.sha256,
                    "page_no": chunk.page_no,
                    "page_end": chunk.page_end,
                    "headings": list(chunk.headings or []),
                    "text": chunk.text,
                    "tokens": chunk.tokens,
                },
                vector,
            )
        )
    return rows


def top(
    question: list[float], rows: list[tuple[dict, list[float]]], k: int
) -> list[dict]:
    scored = sorted(
        ((cosine(question, vector), row) for row, vector in rows),
        key=lambda item: item[0],
        reverse=True,
    )
    return [{**row, "score": round(score, 4)} for score, row in scored[:k]]


async def run_model(session, settings, spec: str, cases: list[Case], args) -> dict:
    name, separator, raw_dims = spec.partition("@")
    if separator:
        try:
            dimensions = int(raw_dims)
        except ValueError as error:
            raise ValueError(f"{spec!r} must use a positive integer after @") from error
        if dimensions < 1:
            raise ValueError("embedding dimensions must be positive")
    else:
        dimensions = None
    embedder = build_embedder(settings, name, dimensions)
    if embedder is None:
        raise EmbeddingError("GEMINI_API_KEY is missing from .env")
    try:
        made = await embed_chunks(
            session,
            embedder,
            settings.chunk_strategy,
            batch_size=settings.embedding_batch_size,
            pace=(
                None
                if name.startswith("local:")
                else TokenPace(settings.embedding_tokens_per_minute)
            ),
        )
        rows = await load_vectors(session, embedder, settings.chunk_strategy)
        await session.commit()
        started = time.perf_counter()
        questions = await embedder.embed_queries([case.question for case in cases])
        millis = (time.perf_counter() - started) * 1000 / max(1, len(cases))
        if len(questions) != len(cases):
            raise EmbeddingError(
                f"asked for {len(cases)} query vectors, received {len(questions)}"
            )
        ranks: list[int | None] = []
        best: dict[str, list[float]] = {"yes": [], "no": []}
        best_scores = []
        lists = []
        for case, vector in zip(cases, questions, strict=True):
            results = top(vector, rows, len(rows))
            lists.append(results[: args.k])
            best_score = results[0]["score"] if results else 0.0
            best_scores.append(best_score)
            best["yes" if case.answerable else "no"].append(best_score)
            if case.answerable:
                ranks.append(first_hit(case, results))
        unique_tokens = {row["chunk_hash"]: row["tokens"] for row, _ in rows}
        vector_count = len(unique_tokens)
        total_tokens = sum(unique_tokens.values())
        return {
            "label": (
                f"{'local:' if name.startswith('local:') else ''}"
                f"{embedder.model} @ {embedder.dims}"
            ),
            "new": made["embedded"],
            "chunks": vector_count,
            "tokens": total_tokens,
            "cost_inr": (
                0.0
                if name.startswith("local:")
                else (
                    total_tokens
                    / 1_000_000
                    * settings.embedding_usd_per_million_tokens
                    * settings.usd_inr
                )
            ),
            "mb": vector_count * embedder.dims * 4 / 1_000_000,
            "ms": millis,
            "ranks": ranks,
            "lists": lists,
            "best_scores": best_scores,
            "best_yes": statistics.median(best["yes"]) if best["yes"] else 0.0,
            "best_no": max(best["no"]) if best["no"] else 0.0,
            **summarise(ranks, args.k),
        }
    finally:
        close = getattr(embedder, "aclose", None)
        if close is not None:
            await close()


def report(results: list[dict], cases: list[Case], k: int) -> str:
    lines = [
        (
            f"| Model @ size | Hit@{k} | MRR | Vectors | MB | ms/question | "
            "Est. provider embedding cost (INR) | Best score: answerable (median) | "
            "unanswerable (max) |"
        ),
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for result in results:
        if "error" in result:
            lines.append(
                f"| {result['label']} | FAILED: {result['error']} | - | - | - | - | - | - | - |"
            )
            continue
        lines.append(
            f"| {result['label']} | {result['hit']:.0%} | {result['mrr']:.2f} "
            f"| {result['chunks']:,} | {result['mb']:.1f} | {result['ms']:.0f} "
            f"| {result['cost_inr']:.2f} | {result['best_yes']:.3f} "
            f"| {result['best_no']:.3f} |"
        )
    answerable = [case for case in cases if case.answerable]
    successful = [result for result in results if "error" not in result]
    lines += [
        "",
        "Rank of the first matching chunk across all cached chunks for each answerable question:",
        "",
        "| # | Question | "
        + " | ".join(result["label"] for result in successful)
        + " |",
        "|---|---|" + "---|" * len(successful),
    ]
    for index, case in enumerate(answerable):
        ranks = " | ".join(str(result["ranks"][index] or "-") for result in successful)
        lines.append(
            f"| {index + 1} | {case.question[:70].replace('|', '/')} | {ranks} |"
        )
    for result in successful:
        answerable_scores = [
            (result["best_scores"][index], case.question)
            for index, case in enumerate(cases)
            if case.answerable
        ]
        unanswerable_scores = [
            (result["best_scores"][index], case.question)
            for index, case in enumerate(cases)
            if not case.answerable
        ]
        if answerable_scores:
            score, question = min(answerable_scores)
            lines.append(
                f"\nLowest answerable score for {result['label']}: "
                f"{score:.3f} - {question}"
            )
        if unanswerable_scores:
            score, question = max(unanswerable_scores)
            lines.append(
                f"Unanswerable best score for {result['label']}: "
                f"{score:.3f} - {question}"
            )
    if len(successful) >= 2:
        both_missed = [
            case.question
            for index, case in enumerate(answerable)
            if all(
                result["ranks"][index] is None or result["ranks"][index] > k
                for result in successful[:2]
            )
        ]
        if both_missed:
            lines.append(f"\nQuestion both models missed at Hit@{k}: {both_missed[0]}")
        else:
            lines.append(f"\nQuestion both models missed at Hit@{k}: none")
        selected = max(
            successful,
            key=lambda result: (
                result["hit"],
                result["mrr"],
                -result["cost_inr"],
                -result["mb"],
                -result["ms"],
            ),
        )
        lines.append(
            f"\nSelected model: {selected['label']} (best Hit@{k}, then MRR; "
            "ties broken by estimated cost, storage, and query latency)."
        )
        lines.append(
            "API cost uses the configured per-million-token estimate; confirm "
            "model-specific vendor pricing before deployment. Local rows exclude "
            "compute costs."
        )
    else:
        lines.append(
            "\nSelected model: none; at least two models must complete evaluation."
        )
    failures = [result for result in results if "error" in result]
    if failures:
        lines += ["", "Model failures:", ""]
        lines.extend(f"- {result['label']}: {result['error']}" for result in failures)
    return "\n".join(lines)


def write_notes(path: Path, block: str) -> None:
    text = (
        path.read_text(encoding="utf-8") if path.exists() else "# Engineering notes\n"
    )
    body = f"{START}\n{block}\n{END}"
    if START in text and END in text:
        before, remainder = text.split(START, 1)
        _, after = remainder.split(END, 1)
        text = f"{before}{body}{after}"
    else:
        text = text.rstrip("\n") + f"\n\n## D12 - Embedding models compared\n\n{body}\n"
    path.write_text(text, encoding="utf-8")


async def run(args: argparse.Namespace) -> int:
    cases = load_cases(Path(args.set))
    if not any(case.answerable for case in cases):
        print(f"{args.set} has no labeled answerable question.", file=sys.stderr)
        return 1
    settings = get_settings()
    engine = make_engine(settings)
    results = []
    try:
        async with make_sessionmaker(engine)() as session:
            for index, spec in enumerate(args.models):
                failure: Exception | None = None
                try:
                    result = await run_model(session, settings, spec, cases, args)
                except (EmbeddingError, ValueError) as error:
                    failure = error
                    result = {"label": spec, "error": str(error)}
                results.append(result)
                if "error" in result:
                    print(f"{result['label']}: failed: {result['error']}")
                    if isinstance(failure, EmbeddingError) and (
                        failure.status in RETRYABLE_STATUS
                        or failure.status in {None, 401, 403}
                    ):
                        results.extend(
                            {
                                "label": remaining,
                                "error": (
                                    f"not attempted after non-recoverable provider "
                                    f"failure for {spec!r}"
                                ),
                            }
                            for remaining in args.models[index + 1 :]
                        )
                        break
                else:
                    print(f"{result['label']}: embedded {result['new']} new chunk(s)")
    finally:
        await engine.dispose()
    if args.show:
        for index, case in enumerate(cases):
            print(f"\nQ{index + 1}. {case.question}")
            for result in results:
                if "error" in result:
                    print(f"  {result['label']}: unavailable ({result['error']})")
                    continue
                print(f"  {result['label']}")
                for row in result["lists"][index]:
                    excerpt = " ".join(row["text"].split())[:70]
                    print(
                        f"    {row['score']:.3f} {row['document'][:32]} "
                        f"p.{row['page_no']} {excerpt}"
                    )
    block = report(results, cases, args.k)
    print(f"\n{block}")
    write_notes(Path(args.notes), block)
    print(f"\nWritten to {args.notes} between the embeddings markers.")
    return int(sum("error" not in result for result in results) < 2)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "models", nargs="+", help="at least two model names; name@256 sets dimensions"
    )
    parser.add_argument("--set", default="eval/retrieval_set.jsonl")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--show", action="store_true")
    parser.add_argument("--notes", default="NOTES.md")
    args = parser.parse_args()
    if len(args.models) < 2:
        parser.error("provide at least two model specs")
    if args.k < 1:
        parser.error("--k must be positive")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
