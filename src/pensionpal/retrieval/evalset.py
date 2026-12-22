"""Read human-labeled retrieval examples and calculate ranking metrics."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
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


def matching_expectations(case: Case, row: Mapping[str, Any]) -> set[int]:
    """Return labeled source locations represented by a retrieved chunk."""
    searchable = " ".join(
        str(row.get(key, "")) for key in ("document", "url", "path")
    ).casefold()
    located_text = " ".join(
        [
            *(str(value) for value in row.get("headings", [])),
            str(row.get("text", "")),
        ]
    ).casefold()
    matches = set()
    for index, expected in enumerate(case.expected):
        if expected.document.casefold() not in searchable and not (
            expected.source and expected.source.casefold() in searchable
        ):
            continue
        if expected.page is not None:
            start = row.get("page_no")
            end = row.get("page_end", start)
            if not (
                isinstance(start, int)
                and isinstance(end, int)
                and start <= expected.page <= end
            ):
                continue
        if expected.location and expected.location.casefold() not in located_text:
            continue
        matches.add(index)
    return matches


def first_hit(case: Case, results: list[dict[str, Any]]) -> int | None:
    """Return one-based rank for the first chunk matching any expected source."""
    return next(
        (
            rank
            for rank, row in enumerate(results, 1)
            if matching_expectations(case, row)
        ),
        None,
    )


def summarise(ranks: list[int | None], k: int) -> dict[str, float]:
    if k < 1:
        raise ValueError("k must be positive")
    if not ranks:
        return {"hit": 0.0, "mrr": 0.0}
    return {
        "hit": sum(rank is not None and rank <= k for rank in ranks) / len(ranks),
        "mrr": sum(1 / rank if rank is not None else 0 for rank in ranks) / len(ranks),
    }


def relevance_metrics(
    cases: list[Case], results: list[list[dict[str, Any]]], k: int
) -> dict[str, float]:
    """Calculate source-label precision, recall, and NDCG at K."""
    if k < 1:
        raise ValueError("k must be positive")
    if len(cases) != len(results):
        raise ValueError("each evaluation case must have a ranked result list")

    answerable = [(case, rows) for case, rows in zip(cases, results) if case.answerable]
    answerable = [(case, rows[:k]) for case, rows in answerable]
    if not answerable:
        return {"precision": 0.0, "recall": 0.0, "ndcg": 0.0}

    precision = recall = ndcg = 0.0
    for case, rows in answerable:
        matches = [matching_expectations(case, row) for row in rows]
        precision += sum(bool(found) for found in matches) / k
        recall += len(set().union(*matches)) / len(case.expected)
        dcg = sum(
            1 / math.log2(rank + 1) for rank, found in enumerate(matches, 1) if found
        )
        ideal_relevant = min(k, len(case.expected))
        ideal_dcg = sum(
            1 / math.log2(rank + 1) for rank in range(1, ideal_relevant + 1)
        )
        ndcg += dcg / ideal_dcg if ideal_dcg else 0.0

    count = len(answerable)
    return {
        "precision": precision / count,
        "recall": recall / count,
        "ndcg": ndcg / count,
    }
