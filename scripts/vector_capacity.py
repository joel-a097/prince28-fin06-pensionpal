"""Scale measured database chunks to a full-corpus vector storage and cost estimate.

Examples:
  uv run python scripts/vector_capacity.py --full-pages 2000
  uv run python scripts/vector_capacity.py --full-files 500
"""

from __future__ import annotations

import argparse
import asyncio
import math
import sys
from pathlib import Path

from sqlalchemy import func, select

from pensionpal.config import get_settings
from pensionpal.db.models import Chunk, Document, Page
from pensionpal.db.session import make_engine, make_sessionmaker

START, END = "<!-- vectors:start -->", "<!-- vectors:end -->"


def megabytes(chunks: float, dimensions: int) -> float:
    return chunks * dimensions * 4 / 1_000_000


def build_block(
    measured: dict[str, int],
    *,
    unit: str,
    full: int,
    dimensions: int,
    usd_per_million_tokens: float,
    usd_inr: float,
) -> str:
    if full < 1:
        raise ValueError("full target must be positive")
    units = measured[unit]
    if units < 1 or measured["chunks"] < 1:
        raise ValueError(f"no chunked {unit} are available to measure")
    per_unit = measured["chunks"] / units
    scaled_chunks = math.ceil(per_unit * full)
    tokens = math.ceil(measured["tokens"] / measured["chunks"] * scaled_chunks)
    total_cost = tokens / 1_000_000 * usd_per_million_tokens * usd_inr
    dimensions_to_report = sorted({768, 3072, 256, dimensions})
    vector_rows = []
    for dims in dimensions_to_report:
        current_mb = megabytes(measured["chunks"], dims)
        target_mb = megabytes(scaled_chunks, dims)
        vector_rows.extend(
            [
                f"| Vector count at {dims:,} dimensions | {measured['chunks']:,} | {scaled_chunks:,} |",
                f"| Raw vectors at {dims:,} dimensions | {current_mb:.2f} MB | {target_mb:.2f} MB |",
                f"| Approx. index overhead at {dims:,} dimensions | ~{current_mb:.2f} MB | ~{target_mb:.2f} MB |",
            ]
        )
    return "\n".join(
        [
            (
                f"Measured today: {measured['chunks']:,} leaf chunks from {units:,} {unit} "
                f"= {per_unit:.1f} chunks per {unit[:-1]}, {measured['tokens']:,} tokens."
            ),
            "",
            f"| Measure | Measured today | Full target estimate ({full:,} {unit}) |",
            "|---|---:|---:|",
            f"| Eligible leaf chunks | {measured['chunks']:,} | {scaled_chunks:,} |",
            f"| Whitespace chunk tokens | {measured['tokens']:,} | {tokens:,} |",
            *vector_rows,
            f"| One-time embedding cost (estimate) | INR {measured['tokens'] / 1_000_000 * usd_per_million_tokens * usd_inr:.2f} | INR {total_cost:.2f} |",
            "",
            (
                f"Cost uses USD {usd_per_million_tokens:g} per million tokens and USD/INR {usd_inr:g}; "
                "confirm current provider pricing before use."
            ),
            "Chunk tokens are whitespace counts, not provider tokenizer usage; cost is a rough estimate.",
            (
                f"Measured corpus: {measured.get('database_documents', measured['files']):,} "
                f"documents and {measured.get('database_pages', measured['pages']):,} pages; "
                f"{measured['files']:,} documents and {measured['pages']:,} pages contribute to "
                f"the selected chunk strategy."
            ),
            "The index overhead is an estimate, not a measured PostgreSQL index size.",
            "Rule: raw vector memory = vector count x dimensions x 4 bytes.",
            (
                f"For 1,000,000 chunks at {dimensions} dimensions: "
                f"{megabytes(1_000_000, dimensions) / 1000:.1f} GB of raw vectors."
            ),
        ]
    )


def write_block(path: Path, block: str) -> None:
    text = path.read_text(encoding="utf-8") if path.exists() else "# Capacity\n"
    body = f"{START}\n{block}\n{END}"
    if START in text and END in text:
        before, remainder = text.split(START, 1)
        _, after = remainder.split(END, 1)
        text = f"{before}{body}{after}"
    else:
        text = text.rstrip("\n") + f"\n\n## D12 - Vector capacity\n\n{body}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


async def measure(strategy: str) -> dict[str, int]:
    settings = get_settings()
    engine = make_engine(settings)
    try:
        async with make_sessionmaker(engine)() as session:
            leaf = (Chunk.strategy == strategy, Chunk.kind != "parent")
            chunks = (
                await session.scalar(
                    select(func.count()).select_from(Chunk).where(*leaf)
                )
                or 0
            )
            tokens = (
                await session.scalar(
                    select(func.coalesce(func.sum(Chunk.tokens), 0)).where(*leaf)
                )
                or 0
            )
            files = (
                await session.scalar(
                    select(func.count(func.distinct(Chunk.document_id))).where(*leaf)
                )
                or 0
            )
            doc_ids = select(Chunk.document_id).where(*leaf).distinct()
            pages = (
                await session.scalar(
                    select(func.count())
                    .select_from(Page)
                    .where(Page.document_id.in_(doc_ids))
                )
                or 0
            )
            database_documents = (
                await session.scalar(select(func.count()).select_from(Document)) or 0
            )
            database_pages = (
                await session.scalar(select(func.count()).select_from(Page)) or 0
            )
    finally:
        await engine.dispose()
    return {
        "chunks": int(chunks),
        "tokens": int(tokens),
        "files": int(files),
        "pages": int(pages),
        "database_documents": int(database_documents),
        "database_pages": int(database_pages),
    }


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    data = await measure(args.strategy or settings.chunk_strategy)
    unit, target = (
        ("pages", args.full_pages)
        if args.full_pages is not None
        else ("files", args.full_files)
    )
    try:
        block = build_block(
            data,
            unit=unit,
            full=target,
            dimensions=settings.embedding_dimensions,
            usd_per_million_tokens=settings.embedding_usd_per_million_tokens,
            usd_inr=settings.usd_inr,
        )
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    print(block)
    write_block(Path(args.out), block)
    print(f"\nWritten to {args.out} between the vector markers.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--full-pages", type=int)
    target.add_argument("--full-files", type=int)
    parser.add_argument("--strategy", choices=("fixed", "structure"))
    parser.add_argument("--out", default="docs/CAPACITY.md")
    args = parser.parse_args()
    if (args.full_pages is not None and args.full_pages < 1) or (
        args.full_files is not None and args.full_files < 1
    ):
        parser.error("full target must be positive")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
