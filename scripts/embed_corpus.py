"""Embed uncached PensionPal chunks in resumable batches.

Examples:
  uv run python scripts/embed_corpus.py --limit 32
  uv run python scripts/embed_corpus.py
  uv run python scripts/embed_corpus.py --model local:BAAI/bge-small-en-v1.5
  uv run python scripts/embed_corpus.py --model local:sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

from pensionpal.config import get_settings
from pensionpal.db.session import make_engine, make_sessionmaker
from pensionpal.ingest.embed import (
    build_embedder,
    cache_counts,
    embed_chunks,
)
from pensionpal.llm.embeddings import EmbeddingError, TokenPace


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    embedder = build_embedder(settings, args.model, args.dims)
    if embedder is None:
        print(
            "Set GEMINI_API_KEY in .env to generate Gemini embeddings.", file=sys.stderr
        )
        return 1
    engine = make_engine(settings)
    started = time.perf_counter()
    strategy = args.strategy or settings.chunk_strategy
    selected_model = args.model or getattr(settings, "embedding_model", "")

    def progress(done: int, total: int) -> None:
        print(f"... {done} of {total}", flush=True)

    try:
        async with make_sessionmaker(engine)() as session:
            before = await cache_counts(session, embedder, strategy)
            print(
                f"{embedder.model} ({embedder.dims} dimensions), strategy {strategy}: "
                f"{before['texts']} unique chunk texts; {before['cached']} cached; "
                f"{before['missing']} missing"
            )
            try:
                made = await embed_chunks(
                    session,
                    embedder,
                    strategy,
                    batch_size=settings.embedding_batch_size,
                    pace=(
                        None
                        if selected_model.startswith("local:")
                        else TokenPace(args.tpm or settings.embedding_tokens_per_minute)
                    ),
                    limit=args.limit,
                    progress=progress,
                )
                after = await cache_counts(session, embedder, strategy)
            except EmbeddingError as error:
                print(f"Stopped: {error}. Completed batches are saved; run again.")
                return 1
    finally:
        await engine.dispose()
        close = getattr(embedder, "aclose", None)
        if close is not None:
            await close()
    seconds = time.perf_counter() - started
    megabytes = made["embedded"] * embedder.dims * 4 / 1_000_000
    total_megabytes = after["cached"] * embedder.dims * 4 / 1_000_000
    requests = getattr(embedder, "requests", made["batches"])
    print(
        f"total_vectors={after['cached']}/{after['texts']} "
        f"embedded={made['embedded']} estimated_tokens={made['tokens']:,} "
        f"requests={requests} seconds={seconds:.0f} "
        f"new_vectors_mb={megabytes:.1f} storage_estimate_mb={total_megabytes:.1f}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--model", help="default: EMBED_MODEL; local:<model> uses FastEmbed"
    )
    parser.add_argument(
        "--dims", type=int, help="vector size; defaults to model settings"
    )
    parser.add_argument("--strategy", choices=("fixed", "structure"))
    parser.add_argument(
        "--limit", type=int, default=0, help="maximum unique chunks (0 = all)"
    )
    parser.add_argument("--tpm", type=int, help="token rate limit per minute")
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit cannot be negative")
    if args.dims is not None and args.dims < 1:
        parser.error("--dims must be positive")
    if args.tpm is not None and args.tpm < 1:
        parser.error("--tpm must be positive")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
