"""Report chunk quality and write its generated section into NOTES.md."""

from __future__ import annotations

import argparse
import asyncio
import random
from pathlib import Path

from sqlalchemy import select

from pensionpal.config import get_settings
from pensionpal.db.chunks import ChunkRepository
from pensionpal.db.models import Chunk, Document
from pensionpal.db.session import make_engine, make_sessionmaker

ROOT = Path(__file__).resolve().parents[1]
START = "<!-- chunks:start -->"
END = "<!-- chunks:end -->"
BUCKETS = (
    ("0-49", lambda size: size < 50),
    ("50-99", lambda size: 50 <= size < 100),
    ("100-199", lambda size: 100 <= size < 200),
    ("200-299", lambda size: 200 <= size < 300),
    ("300-400", lambda size: 300 <= size <= 400),
    (">400", lambda size: size > 400),
)


def histogram(values: list[int]) -> list[tuple[str, int]]:
    return [
        (label, sum(predicate(value) for value in values))
        for label, predicate in BUCKETS
    ]


async def report(args: argparse.Namespace) -> str:
    settings = get_settings()
    engine = make_engine(settings)
    sessions = make_sessionmaker(engine)
    strategies = ("fixed", "structure")
    try:
        async with sessions() as session:
            repository = ChunkRepository(session)
            lines = [
                "| Strategy | Chunks | Median | p10 | p90 | Min | Max | Tiny (<25%) | Oversized | Duplicates |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
            data: dict[str, list[Chunk]] = {}
            for strategy in strategies:
                stats = await repository.stats(
                    strategy, max_tokens=settings.chunk_tokens
                )
                lines.append(
                    "| {strategy} | {chunks} | {median:.1f} | {p10:.1f} | "
                    "{p90:.1f} | {min} | {max} | {tiny} | {oversized} | "
                    "{duplicates} |".format(**stats)
                )
                rows = list(
                    await session.scalars(
                        select(Chunk)
                        .where(
                            Chunk.strategy == strategy,
                            Chunk.kind != "parent",
                        )
                        .order_by(Chunk.document_id, Chunk.ordinal)
                    )
                )
                data[strategy] = rows
                bins = histogram([chunk.tokens for chunk in rows])
                lines.extend(
                    [
                        "",
                        f"**{strategy} token histogram**",
                        "",
                        "| Tokens | Chunks |",
                        "|---:|---:|",
                    ]
                )
                lines.extend(f"| {label} | {count} |" for label, count in bins)
                lines.append("")

            if args.spot:
                selected = (args.strategy,) if args.strategy else strategies
                lines.extend(["### Reproducible spot checks", ""])
                for strategy in selected:
                    rows = data[strategy]
                    samples = random.Random(args.seed).sample(
                        rows, min(args.spot, len(rows))
                    )
                    lines.append(f"**{strategy}**")
                    for number, chunk in enumerate(samples, 1):
                        title = await session.scalar(
                            select(Document.title).where(
                                Document.id == chunk.document_id
                            )
                        )
                        headings = " > ".join(chunk.headings) or "(no heading)"
                        body = chunk.text.replace("\n", " ").replace("|", "\\|")
                        lines.extend(
                            [
                                "",
                                (
                                    f"{number}. **{title}**, pages {chunk.page_no}–"
                                    f"{chunk.page_end}, {chunk.tokens} tokens; "
                                    f"`{headings}`"
                                ),
                                f"   > {body}",
                            ]
                        )
                    lines.append("")
        return "\n".join(lines).rstrip() + "\n"
    finally:
        await engine.dispose()


def update_notes(path: Path, section: str) -> None:
    text = path.read_text(encoding="utf-8")
    if text.count(START) != 1 or text.count(END) != 1:
        raise ValueError(f"{path} must contain exactly one chunk marker pair")
    start = text.index(START) + len(START)
    end = text.index(END)
    if end < start:
        raise ValueError(f"{path} has reversed chunk markers")
    path.write_text(
        text[:start] + "\n" + section.rstrip() + "\n" + text[end:],
        encoding="utf-8",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spot", type=int, default=0)
    parser.add_argument("--strategy", choices=("fixed", "structure"))
    parser.add_argument("--seed", type=int, default=11)
    parser.add_argument("--notes", type=Path, default=ROOT / "NOTES.md")
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args()
    if args.spot < 0:
        parser.error("--spot must be non-negative")
    section = asyncio.run(report(args))
    print(section, end="")
    if not args.no_write:
        update_notes(args.notes, section)
        print(f"\nUpdated {args.notes}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
