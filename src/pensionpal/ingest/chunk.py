"""Pure-Python chunking for parsed pages."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple, Protocol

from pensionpal.ingest.parse import FENCE, HEADING, heading_title


class PageText(Protocol):
    page_no: int
    text: str
    headings: list[str]


@dataclass(frozen=True)
class TextChunk:
    """Character-window chunk retained for the existing embedding pipeline."""

    chunk_index: int
    page_no: int
    text: str
    headings: list[str]
    content_hash: str


@dataclass(frozen=True)
class ChunkData:
    """Token-based chunk output. Parent ordinals point to another output row."""

    ordinal: int
    page_no: int
    page_end: int
    kind: str
    text: str
    headings: list[str]
    tokens: int
    sha256: str
    parent_ordinal: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def chunk_index(self) -> int:
        return self.ordinal

    @property
    def content_hash(self) -> str:
        return self.sha256


class HeadingMark(NamedTuple):
    line_no: int
    level: int
    title: str


@dataclass(frozen=True)
class Block:
    kind: str
    text: str
    page_no: int
    page_end: int
    headings: tuple[str, ...] = ()


def tokens(text: str) -> int:
    """Count whitespace-separated word tokens without an external tokenizer."""
    return len(text.split())


def heading_marks(text: str) -> list[HeadingMark]:
    """Return Markdown heading locations, ignoring heading-like lines in fences."""
    marks: list[HeadingMark] = []
    in_code = False
    for line_no, line in enumerate(text.splitlines()):
        if FENCE.match(line):
            in_code = not in_code
        elif not in_code and (match := HEADING.match(line)):
            marks.append(
                HeadingMark(
                    line_no,
                    len(match.group(1)),
                    heading_title(match.group(2)),
                )
            )
    return marks


def _kind(line: str) -> str | None:
    stripped = line.strip()
    if not stripped:
        return None
    if FENCE.match(line):
        return "code"
    if HEADING.match(line):
        return "heading"
    if stripped.startswith("|"):
        return "table"
    if re.match(r"^\s*(?:[-*+]|\d+[.)])\s+", line):
        return "list"
    return "paragraph"


def split_blocks(
    text: str, *, page_no: int = 1, headings: Sequence[str] = ()
) -> list[Block]:
    """Split Markdown-like text into headings, paragraphs, lists, tables and fences."""
    lines = text.splitlines()
    blocks: list[Block] = []
    i = 0
    while i < len(lines):
        kind = _kind(lines[i])
        if kind is None:
            i += 1
            continue
        group = [lines[i]]
        i += 1
        if kind == "code":
            while i < len(lines):
                group.append(lines[i])
                closing = bool(FENCE.match(lines[i]))
                i += 1
                if closing:
                    break
        elif kind == "heading":
            pass
        else:
            while i < len(lines):
                next_kind = _kind(lines[i])
                if next_kind is None:
                    break
                if kind == "list":
                    if next_kind not in {"list", "paragraph"}:
                        break
                elif kind == "table":
                    if next_kind != kind:
                        break
                elif next_kind != "paragraph":
                    break
                group.append(lines[i])
                i += 1
        blocks.append(
            Block(kind, "\n".join(group).strip(), page_no, page_no, tuple(headings))
        )
    return blocks


def to_blocks(pages: Iterable[PageText]) -> list[Block]:
    """Convert parser pages to blocks with current section paths and page numbers."""
    result: list[Block] = []
    for page in pages:
        path = list(page.headings)
        pending_headings: list[str] = []
        for block in split_blocks(page.text, page_no=page.page_no):
            if block.kind == "heading":
                match = HEADING.match(block.text)
                if match:
                    level = len(match.group(1))
                    path = path[: level - 1] + [heading_title(match.group(2))]
                    pending_headings.append(block.text)
                continue
            text = "\n".join([*pending_headings, block.text])
            pending_headings.clear()
            result.append(
                Block(
                    block.kind,
                    text,
                    page.page_no,
                    page.page_no,
                    tuple(path),
                )
            )
    return result


def _word_parts(text: str, maximum: int) -> list[str]:
    words = text.split()
    return [
        " ".join(words[start : start + maximum])
        for start in range(0, len(words), maximum)
    ]


def split_rows(text: str, max_tokens: int = 400) -> list[str]:
    """Split an oversized Markdown table between rows, repeating its header."""
    if max_tokens < 1:
        raise ValueError("max_tokens must be positive")
    lines = [line for line in text.splitlines() if line.strip()]
    if tokens(text) <= max_tokens or len(lines) < 2:
        return [text]
    header_count = 2 if re.match(r"^\s*\|?\s*:?-{3,}", lines[1]) else 1
    header = lines[:header_count]
    body = lines[header_count:]
    header_text = "\n".join(header)
    parts: list[str] = []
    current: list[str] = []
    for row in body:
        candidate = "\n".join([*header, *current, row])
        if current and tokens(candidate) > max_tokens:
            parts.append("\n".join([*header, *current]))
            current = []
        if tokens("\n".join([*header, row])) > max_tokens:
            if current:
                parts.append("\n".join([*header, *current]))
                current = []
            cells = _word_parts(row, max(1, max_tokens - tokens(header_text)))
            parts.extend("\n".join([*header, cell]) for cell in cells)
        else:
            current.append(row)
    if current:
        parts.append("\n".join([*header, *current]))
    return parts or [text]


def _split_code(text: str, max_tokens: int) -> list[str]:
    lines = text.splitlines()
    opening = lines[0] if lines and FENCE.match(lines[0]) else ""
    closing = lines[-1] if len(lines) > 1 and FENCE.match(lines[-1]) else ""
    body = lines[1:] if opening else lines
    if closing:
        body = body[:-1]
    fence_cost = tokens(opening) + tokens(closing)
    capacity = max(1, max_tokens - fence_cost)
    pieces: list[str] = []
    current: list[str] = []
    for line in body:
        if tokens(line) > capacity:
            if current:
                pieces.append("\n".join(current))
                current = []
            pieces.extend(_word_parts(line, capacity))
        elif current and tokens("\n".join([*current, line])) > capacity:
            pieces.append("\n".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        pieces.append("\n".join(current))
    return [
        "\n".join(part for part in (opening, piece, closing) if part)
        for piece in pieces
    ] or [text]


def split_long(block: Block, max_tokens: int = 400) -> list[Block]:
    """Split one oversized block at structural boundaries before word boundaries."""
    if max_tokens < 1:
        raise ValueError("max_tokens must be positive")
    if tokens(block.text) <= max_tokens:
        return [block]
    if block.kind == "table":
        pieces = split_rows(block.text, max_tokens)
    elif block.kind == "code":
        pieces = _split_code(block.text, max_tokens)
    elif block.kind == "list":
        items = re.split(r"(?m)(?=^\s*(?:[-*+]|\d+[.)])\s+)", block.text)
        pieces = []
        current: list[str] = []
        for item in (item for item in items if item.strip()):
            if tokens(item) > max_tokens:
                if current:
                    pieces.append("\n".join(current))
                    current = []
                pieces.extend(_word_parts(item, max_tokens))
            elif current and tokens("\n".join([*current, item])) > max_tokens:
                pieces.append("\n".join(current))
                current = [item]
            else:
                current.append(item)
        if current:
            pieces.append("\n".join(current))
    else:
        sentences = re.split(r"(?<=[.!?])\s+", block.text.strip())
        pieces = []
        current: list[str] = []
        for sentence in sentences:
            if tokens(sentence) > max_tokens:
                if current:
                    pieces.append(" ".join(current))
                    current = []
                pieces.extend(_word_parts(sentence, max_tokens))
            elif current and tokens(" ".join([*current, sentence])) > max_tokens:
                pieces.append(" ".join(current))
                current = [sentence]
            else:
                current.append(sentence)
        if current:
            pieces.append(" ".join(current))
    return [
        Block(block.kind, piece, block.page_no, block.page_end, block.headings)
        for piece in pieces
        if piece.strip()
    ]


def section_units(blocks: Iterable[Block], max_tokens: int = 400) -> list[list[Block]]:
    """Pack adjacent blocks under one heading path without exceeding the target."""
    if max_tokens < 1:
        raise ValueError("max_tokens must be positive")
    units: list[list[Block]] = []
    current: list[Block] = []
    for block in blocks:
        if current and (
            block.headings != current[-1].headings
            or tokens("\n".join(item.text for item in [*current, block])) > max_tokens
        ):
            units.append(current)
            current = []
        current.append(block)
    if current:
        units.append(current)
    return units


def merge_tiny(
    units: list[list[Block]], *, min_tokens: int = 80, max_tokens: int = 400
) -> list[list[Block]]:
    """Merge small neighboring units when the heading path and size permit."""
    if min_tokens < 0 or max_tokens < 1:
        raise ValueError("min_tokens must be non-negative and max_tokens positive")
    merged: list[list[Block]] = []
    for unit in units:
        if merged:
            previous = merged[-1]
            combined = [*previous, *unit]
            same_section = previous[-1].headings == unit[0].headings
            combined_tokens = tokens("\n".join(block.text for block in combined))
            previous_tokens = tokens("\n".join(block.text for block in previous))
            unit_tokens = tokens("\n".join(block.text for block in unit))
            adjacent_pages = (
                min(block.page_no for block in unit)
                <= max(block.page_end for block in previous) + 1
            )
            if (
                adjacent_pages
                and (
                    (
                        same_section
                        and (previous_tokens < min_tokens or unit_tokens < min_tokens)
                    )
                    or (previous_tokens < min_tokens and unit_tokens < min_tokens)
                )
                and combined_tokens <= max_tokens
            ):
                merged[-1] = combined
                continue
        merged.append(list(unit))
    return merged


def _chunk(
    ordinal: int,
    text: str,
    *,
    page_no: int,
    page_end: int,
    kind: str,
    headings: Sequence[str],
    parent_ordinal: int | None = None,
) -> ChunkData:
    clean = text.strip()
    return ChunkData(
        ordinal=ordinal,
        page_no=page_no,
        page_end=page_end,
        kind=kind,
        text=clean,
        headings=list(headings),
        tokens=tokens(clean),
        sha256=hashlib.sha256(clean.encode("utf-8")).hexdigest(),
        parent_ordinal=parent_ordinal,
    )


def chunk_fixed(
    pages: Iterable[PageText],
    *,
    max_tokens: int = 400,
    overlap_tokens: int = 60,
) -> list[ChunkData]:
    """Create overlapping token windows while retaining page and section paths."""
    if max_tokens < 1 or overlap_tokens < 0 or overlap_tokens >= max_tokens:
        raise ValueError(
            "max_tokens must be positive and overlap smaller than max_tokens"
        )
    entries: list[tuple[str, int, tuple[str, ...]]] = []
    for page in pages:
        path = list(page.headings)
        marks = {mark.line_no: mark for mark in heading_marks(page.text)}
        for line_no, line in enumerate(page.text.splitlines()):
            mark = marks.get(line_no)
            if mark:
                path = path[: mark.level - 1] + [mark.title]
            entries.extend((word, page.page_no, tuple(path)) for word in line.split())
    chunks: list[ChunkData] = []
    step = max_tokens - overlap_tokens
    for start in range(0, len(entries), step):
        window = entries[start : start + max_tokens]
        if not window:
            continue
        text = " ".join(word for word, _, _ in window)
        chunks.append(
            _chunk(
                len(chunks),
                text,
                page_no=window[0][1],
                page_end=window[-1][1],
                kind="text",
                headings=window[0][2],
            )
        )
        if start + max_tokens >= len(entries):
            break
    return chunks


def chunk_structure(
    pages: Iterable[PageText],
    *,
    max_tokens: int = 400,
    parent_tokens: int = 1200,
    tiny_tokens: int = 80,
) -> list[ChunkData]:
    """Chunk by document structure and emit parent sections before their children."""
    if max_tokens < 1 or parent_tokens < 1:
        raise ValueError("max_tokens and parent_tokens must be positive")
    blocks = [
        part for block in to_blocks(pages) for part in split_long(block, max_tokens)
    ]
    units = merge_tiny(
        section_units(blocks, max_tokens),
        min_tokens=tiny_tokens,
        max_tokens=max_tokens,
    )
    children = [
        _chunk(
            index,
            "\n\n".join(block.text for block in unit),
            page_no=min(block.page_no for block in unit),
            page_end=max(block.page_end for block in unit),
            kind=unit[0].kind
            if len({block.kind for block in unit}) == 1
            else "section",
            headings=_common_headings(unit),
        )
        for index, unit in enumerate(units)
    ]

    parent_groups: list[list[ChunkData]] = []
    current: list[ChunkData] = []
    for child in children:
        if current and (
            child.headings != current[-1].headings
            or sum(item.tokens for item in [*current, child]) > parent_tokens
        ):
            parent_groups.append(current)
            current = []
        current.append(child)
    if current:
        parent_groups.append(current)

    parents: list[ChunkData] = []
    child_parent: dict[int, int] = {}
    for parent_ordinal, group in enumerate(parent_groups):
        parents.append(
            _chunk(
                parent_ordinal,
                "\n\n".join(child.text for child in group),
                page_no=min(child.page_no for child in group),
                page_end=max(child.page_end for child in group),
                kind="parent",
                headings=group[0].headings,
            )
        )
        for child in group:
            child_parent[child.ordinal] = parent_ordinal
    offset = len(parents)
    children = [
        ChunkData(
            ordinal=offset + child.ordinal,
            page_no=child.page_no,
            page_end=child.page_end,
            kind=child.kind,
            text=child.text,
            headings=child.headings,
            tokens=child.tokens,
            sha256=child.sha256,
            parent_ordinal=child_parent[child.ordinal],
        )
        for child in children
    ]
    return [*parents, *children]


def _common_headings(blocks: Sequence[Block]) -> tuple[str, ...]:
    if not blocks:
        return ()
    common = list(blocks[0].headings)
    for block in blocks[1:]:
        shared = 0
        while (
            shared < min(len(common), len(block.headings))
            and common[shared] == block.headings[shared]
        ):
            shared += 1
        common = common[:shared]
    return tuple(common)


def _windows(text: str, max_chars: int, overlap_chars: int) -> list[str]:
    if max_chars < 1 or overlap_chars < 0 or overlap_chars >= max_chars:
        raise ValueError(
            "max_chars must be positive and overlap smaller than max_chars"
        )
    text = text.strip()
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + max_chars, len(text))
        if end < len(text):
            boundary = text.rfind(" ", start + max_chars // 2, end)
            if boundary > start:
                end = boundary
        chunk_text = text[start:end].strip()
        if chunk_text:
            chunks.append(chunk_text)
        if end == len(text):
            break
        start = max(start + 1, end - overlap_chars)
        while start < len(text) and text[start].isspace():
            start += 1
    return chunks


def chunk_pages(
    pages: Iterable[PageText],
    *,
    max_chars: int = 2000,
    overlap_chars: int = 200,
    strategy: Literal["fixed", "structure"] | None = None,
    max_tokens: int = 400,
    overlap_tokens: int = 60,
    parent_tokens: int = 1200,
) -> list[TextChunk] | list[ChunkData]:
    """Keep the original character API; opt into token strategies by name."""
    page_list = list(pages)
    if strategy == "fixed":
        return chunk_fixed(
            page_list, max_tokens=max_tokens, overlap_tokens=overlap_tokens
        )
    if strategy == "structure":
        return chunk_structure(
            page_list, max_tokens=max_tokens, parent_tokens=parent_tokens
        )
    if strategy is not None:
        raise ValueError(f"unknown chunking strategy: {strategy}")
    chunks: list[TextChunk] = []
    for page in page_list:
        for text in _windows(page.text, max_chars, overlap_chars):
            identity = "\n".join([str(page.page_no), *page.headings, text]).encode(
                "utf-8"
            )
            chunks.append(
                TextChunk(
                    chunk_index=len(chunks),
                    page_no=page.page_no,
                    text=text,
                    headings=list(page.headings),
                    content_hash=hashlib.sha256(identity).hexdigest(),
                )
            )
    return chunks
