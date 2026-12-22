"""Read human-labeled retrieval examples and calculate ranking metrics."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Expected:
    document: str
    page: int | None = None
    source: str | None = None
    location: str | None = None


@dataclass(frozen=True)
class Case:
    question: str
    expected: tuple[Expected, ...]
    answer: str | None = None

    @property
    def answerable(self) -> bool:
        return bool(self.expected)


def load_cases(path: Path) -> list[Case]:
    cases = []
    for line_number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), 1
    ):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise TypeError("each evaluation entry must be an object")
            if "TODO" in json.dumps(row).upper():
                continue
            question = row["q"]
            expected_rows = row["expect"]
            if not isinstance(question, str) or not isinstance(expected_rows, list):
                raise TypeError("q must be text and expect must be a list")
            expected = []
            for item in expected_rows:
                if not isinstance(item, dict) or not isinstance(item.get("doc"), str):
                    raise TypeError("each expected result needs a document string")
                page = item.get("page")
                if page is not None and (not isinstance(page, int) or page < 1):
                    raise ValueError("expected page must be a positive integer")
                source = item.get("source")
                location = item.get("location")
                if source is not None and not isinstance(source, str):
                    raise TypeError("expected source must be text")
                if location is not None and not isinstance(location, str):
                    raise TypeError("expected location must be text")
                if page is None and not location:
                    raise ValueError("expected result needs a page or source location")
                expected.append(Expected(item["doc"], page, source, location))
            answer = row.get("answer")
            if expected_rows and (not isinstance(answer, str) or not answer.strip()):
                raise ValueError("answerable question needs a known answer")
            cases.append(Case(question, tuple(expected), answer))
        except (KeyError, TypeError, json.JSONDecodeError, ValueError) as error:
            raise ValueError(
                f"{path}:{line_number}: invalid evaluation row: {error}"
            ) from error
    return cases


def first_hit(case: Case, results: list[dict[str, Any]]) -> int | None:
    """Return one-based rank for the first chunk matching any expected source."""
    for rank, row in enumerate(results, 1):
        searchable = " ".join(
            str(row.get(key, "")) for key in ("document", "url", "path")
        ).casefold()
        for expected in case.expected:
            if expected.document.casefold() not in searchable and not (
                expected.source and expected.source.casefold() in searchable
            ):
                continue
            if expected.page is None:
                page_matches = True
            else:
                start = row.get("page_no")
                end = row.get("page_end", start)
                page_matches = (
                    isinstance(start, int)
                    and isinstance(end, int)
                    and start <= expected.page <= end
                )
            if not page_matches:
                continue
            if expected.location:
                located_text = " ".join(
                    [
                        *(str(value) for value in row.get("headings", [])),
                        str(row.get("text", "")),
                    ]
                ).casefold()
                if expected.location.casefold() not in located_text:
                    continue
            return rank
    return None


def summarise(ranks: list[int | None], k: int) -> dict[str, float]:
    if k < 1:
        raise ValueError("k must be positive")
    if not ranks:
        return {"hit": 0.0, "mrr": 0.0}
    return {
        "hit": sum(rank is not None and rank <= k for rank in ranks) / len(ranks),
        "mrr": sum(1 / rank if rank is not None else 0 for rank in ranks) / len(ranks),
    }
