from pensionpal.ingest.chunk import (
    Block,
    chunk_fixed,
    chunk_pages,
    chunk_structure,
    heading_marks,
    split_long,
    split_rows,
    to_blocks,
    tokens,
)
from pensionpal.ingest.parse import ParsedPage


def test_chunk_pages_preserves_page_and_heading_citations():
    pages = [
        ParsedPage(1, "transfer " * 30, ["EPF", "Transfer"]),
        ParsedPage(2, "claim " * 30, ["Claims"]),
    ]

    chunks = chunk_pages(pages, max_chars=50, overlap_chars=8)

    assert len(chunks) > 2
    assert {chunk.page_no for chunk in chunks} == {1, 2}
    assert all(len(chunk.text) <= 50 for chunk in chunks)
    assert all(chunk.headings == pages[chunk.page_no - 1].headings for chunk in chunks)
    assert [chunk.chunk_index for chunk in chunks] == list(range(len(chunks)))
    assert chunks == chunk_pages(pages, max_chars=50, overlap_chars=8)


def test_fixed_chunking_respects_word_limit_overlap_and_page_span():
    pages = [
        ParsedPage(1, "one two three", ["Root"]),
        ParsedPage(2, "four five six seven", ["Next"]),
    ]

    chunks = chunk_fixed(pages, max_tokens=4, overlap_tokens=1)

    assert all(tokens(chunk.text) <= 4 for chunk in chunks)
    assert all(
        word in "one two three four five six seven"
        for chunk in chunks
        for word in chunk.text.split()
    )
    assert chunks[0].page_no == 1
    assert chunks[0].page_end == 2
    assert chunks[0].headings == ["Root"]
    assert chunks[1].headings == ["Next"]
    assert set(chunks[0].text.split()) & set(chunks[1].text.split())


def test_heading_marks_ignore_code_fences_and_remove_parser_anchor():
    marks = heading_marks("# Top\n\n```md\n## not a heading\n```\n## Child { #child }")

    assert [(mark.level, mark.title) for mark in marks] == [
        (1, "Top"),
        (2, "Child"),
    ]


def test_structure_chunks_keep_heading_paths_and_page_references():
    pages = [
        ParsedPage(
            3,
            "# Transfers\n\n## Moving accounts\n\n"
            "Submit the transfer request online. The new employer approves it.",
            [],
        ),
        ParsedPage(4, "Keep the UAN unchanged.", ["Transfers", "Moving accounts"]),
    ]

    chunks = chunk_structure(pages, max_tokens=12, parent_tokens=24, tiny_tokens=0)
    children = [chunk for chunk in chunks if chunk.parent_ordinal is not None]

    assert any(chunk.headings == ["Transfers", "Moving accounts"] for chunk in children)
    assert any(chunk.page_no == 3 and chunk.page_end == 4 for chunk in children)
    assert all(chunk.kind != "parent" for chunk in children)


def test_long_paragraph_splits_at_sentence_boundary():
    block = Block(
        "paragraph",
        "First sentence has four words. Second sentence has four words.",
        1,
        1,
        (),
    )

    parts = split_long(block, max_tokens=6)

    assert len(parts) == 2
    assert parts[0].text.endswith("words.")
    assert parts[1].text.startswith("Second sentence")


def test_long_list_splits_between_items():
    block = Block(
        "list",
        "- First item has four words\n- Second item has four words",
        1,
        1,
        (),
    )

    parts = split_long(block, max_tokens=6)

    assert len(parts) == 2
    assert all(part.text.startswith("- ") for part in parts)
    assert "First item" in parts[0].text
    assert "Second item" in parts[1].text


def test_tables_and_code_are_preserved_or_split_only_when_oversized():
    table = "| Name | Value |\n|---|---|\n| PF | transfer |"
    code = "```python\nvalue = 1\nprint(value)\n```"
    table_block = to_blocks([ParsedPage(1, table, [])])[0]
    code_block = to_blocks([ParsedPage(1, code, [])])[0]

    assert table_block.kind == "table"
    assert split_rows(table, max_tokens=30) == [table]
    assert code_block.kind == "code"
    assert split_long(code_block, max_tokens=30) == [code_block]
    assert all(
        part.text.startswith("```") and part.text.endswith("```")
        for part in split_long(code_block, 2)
    )


def test_structure_outputs_parent_chunks_before_their_children():
    pages = [ParsedPage(1, "# Rules\n\n" + "A sentence with enough context. " * 20, [])]

    chunks = chunk_structure(pages, max_tokens=10, parent_tokens=25, tiny_tokens=0)
    parent_indexes = [i for i, chunk in enumerate(chunks) if chunk.kind == "parent"]
    child_indexes = [
        i for i, chunk in enumerate(chunks) if chunk.parent_ordinal is not None
    ]

    assert parent_indexes and child_indexes
    assert max(parent_indexes) < min(child_indexes)
    assert all(chunks[index].parent_ordinal is not None for index in child_indexes)
