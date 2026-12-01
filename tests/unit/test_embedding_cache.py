import hashlib
import json
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from pensionpal.ingest.embed import (
    FakeEmbedder,
    cosine,
    embed_chunks,
    uncached_subset,
)
from pensionpal.llm.embeddings import EmbeddingError
from pensionpal.retrieval.evalset import (
    Case,
    Expected,
    first_hit,
    load_cases,
    summarise,
)
from pensionpal.services.retrieval import (
    CachedVectorRetriever,
    DocumentRetriever,
    EmbeddingCacheIncomplete,
    FallbackRetriever,
    LocalDocumentRetriever,
)
from scripts import embed_corpus
from scripts.compare_embeddings import report
from scripts.vector_capacity import build_block


@pytest.mark.asyncio
async def test_fake_embedder_is_stable_and_uses_word_overlap():
    embedder = FakeEmbedder(dims=64)
    left = await embedder.embed_documents(["PF transfer claim"])
    right = await embedder.embed_queries(["claim transfer PF"])
    unrelated = await embedder.embed_documents(["pension contribution"])

    assert left == await embedder.embed_documents(["PF transfer claim"])
    assert cosine(left[0], right[0]) > cosine(left[0], unrelated[0])


def test_evalset_skips_todos_and_scores_answerable_cases(tmp_path):
    path = tmp_path / "eval.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps({"q": "TODO question", "expect": [{"doc": "TODO"}]}),
                json.dumps(
                    {
                        "q": "PF transfer?",
                        "answer": "Use the online transfer procedure.",
                        "expect": [
                            {
                                "doc": "Transfer FAQ",
                                "page": 3,
                                "location": "online transfer",
                            }
                        ],
                    }
                ),
                json.dumps({"q": "Private balance?", "expect": []}),
            ]
        ),
        encoding="utf-8",
    )
    cases = load_cases(path)
    assert len(cases) == 2
    assert (
        first_hit(
            cases[0],
            [
                {
                    "document": "Transfer FAQ",
                    "page_no": 2,
                    "page_end": 4,
                    "text": "Q.5: online transfer",
                }
            ],
        )
        == 1
    )
    assert (
        first_hit(
            cases[0],
            [
                {
                    "document": "Transfer FAQ",
                    "page_no": 4,
                    "text": "Other section",
                }
            ],
        )
        is None
    )
    assert summarise([1, None, 2], 2) == pytest.approx({"hit": 2 / 3, "mrr": 0.5})


def test_capacity_scales_measured_vectors_and_embedding_cost():
    output = build_block(
        {"chunks": 100, "tokens": 10_000, "files": 4, "pages": 20},
        unit="pages",
        full=2000,
        dimensions=768,
        usd_per_million_tokens=0.2,
        usd_inr=95,
    )
    assert "| 10,000 |" in output
    assert "30.72 MB" in output
    assert "INR 19.00" in output
    assert "| Vector count at 3,072 dimensions | 100 | 10,000 |" in output
    assert "| Vector count at 256 dimensions | 100 | 10,000 |" in output


def test_limit_selects_a_stable_prefix_before_filtering_cache_hits():
    candidates = [("a", "first"), ("b", "second"), ("c", "third")]

    assert uncached_subset(candidates, set(), limit=2) == candidates[:2]
    assert uncached_subset(candidates, {"a"}, limit=2) == candidates[1:2]
    assert uncached_subset(candidates, {"a", "b"}, limit=2) == []


@pytest.mark.asyncio
async def test_limited_embedding_run_is_cached_and_second_run_makes_no_calls(
    monkeypatch,
):
    candidates = [
        (hashlib.sha256(text.encode()).hexdigest(), text)
        for text in ("transfer claim", "pension rules", "EPF balance")
    ]

    class CacheSession:
        def __init__(self):
            self.cached = set()
            self.embedder = None
            self.commits = 0

        async def execute(self, _statement):
            self.cached.update(
                hashlib.sha256(text.encode()).hexdigest()
                for text in self.embedder.texts
            )

        async def commit(self):
            self.commits += 1

        async def rollback(self):
            raise AssertionError("unexpected rollback")

    session = CacheSession()
    embedder = FakeEmbedder(dims=8)
    session.embedder = embedder

    async def find_missing(_session, _embedder, _strategy, *, limit=0, **_kwargs):
        return uncached_subset(candidates, session.cached, limit=limit)

    monkeypatch.setattr("pensionpal.ingest.embed.missing", find_missing)

    first = await embed_chunks(session, embedder, "structure", limit=2)
    calls_after_first = embedder.calls
    second = await embed_chunks(session, embedder, "structure", limit=2)

    assert first["embedded"] == 2
    assert second["embedded"] == 0
    assert second["batches"] == 0
    assert embedder.calls == calls_after_first == 1
    assert session.commits == 3


@pytest.mark.asyncio
async def test_corpus_script_second_limited_run_reports_zero_requests(
    monkeypatch, capsys
):
    candidates = [
        (hashlib.sha256(text.encode()).hexdigest(), text)
        for text in ("transfer claim", "pension rules", "EPF balance")
    ]
    embedder = FakeEmbedder(dims=8)

    class CacheSession:
        def __init__(self):
            self.cached = set()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, _statement):
            self.cached.update(
                hashlib.sha256(text.encode()).hexdigest() for text in embedder.texts
            )

        async def commit(self):
            pass

        async def rollback(self):
            raise AssertionError("unexpected rollback")

    class Engine:
        async def dispose(self):
            pass

    session = CacheSession()
    settings = SimpleNamespace(
        chunk_strategy="structure",
        embedding_batch_size=16,
        embedding_tokens_per_minute=25000,
    )

    async def find_missing(_session, _embedder, _strategy, *, limit=0, **_kwargs):
        return uncached_subset(candidates, session.cached, limit=limit)

    async def counts(_session, _embedder, _strategy):
        cached = len(session.cached)
        return {
            "texts": len(candidates),
            "cached": cached,
            "missing": len(candidates) - cached,
        }

    monkeypatch.setattr("pensionpal.ingest.embed.missing", find_missing)
    monkeypatch.setattr(embed_corpus, "get_settings", lambda: settings)
    monkeypatch.setattr(
        embed_corpus, "build_embedder", lambda *_args, **_kwargs: embedder
    )
    monkeypatch.setattr(embed_corpus, "make_engine", lambda _settings: Engine())
    monkeypatch.setattr(
        embed_corpus, "make_sessionmaker", lambda _engine: lambda: session
    )
    monkeypatch.setattr(embed_corpus, "cache_counts", counts)
    args = SimpleNamespace(model=None, dims=None, strategy=None, tpm=None, limit=2)

    assert await embed_corpus.run(args) == 0
    first_output = capsys.readouterr().out
    calls_after_first = embedder.calls
    assert await embed_corpus.run(args) == 0
    second_output = capsys.readouterr().out

    assert "embedded=2" in first_output
    assert "requests=1" in first_output
    assert "embedded=0" in second_output
    assert "requests=0" in second_output
    assert embedder.calls == calls_after_first == 1


@pytest.mark.asyncio
async def test_failed_cache_write_rolls_back_and_propagates(monkeypatch):
    class FailedWriteSession:
        def __init__(self):
            self.rollbacks = 0

        async def execute(self, _statement):
            raise RuntimeError("cache write failed")

        async def commit(self):
            pass

        async def rollback(self):
            self.rollbacks += 1

    async def find_one(*_args, **_kwargs):
        return [("hash", "text")]

    monkeypatch.setattr("pensionpal.ingest.embed.missing", find_one)
    session = FailedWriteSession()

    with pytest.raises(RuntimeError, match="cache write failed"):
        await embed_chunks(session, FakeEmbedder(dims=8), "structure")

    assert session.rollbacks == 1


def test_evaluation_dataset_has_ten_complete_questions():
    from pathlib import Path

    cases = load_cases(Path("eval/retrieval_set.jsonl"))

    assert len(cases) == 10
    assert sum(case.answerable for case in cases) == 9
    assert cases[-1].expected == ()
    assert all(case.answer for case in cases if case.answerable)
    assert all(
        expected.page or expected.location
        for case in cases
        for expected in case.expected
    )


def test_comparison_report_records_misses_and_extreme_scores():
    cases = [
        Case("Answerable question", (Expected("Doc A", page=2),), "Known answer"),
        Case("Unanswerable question", (), None),
    ]
    results = [
        {
            "label": "model-a @ 768",
            "hit": 0.0,
            "mrr": 0.0,
            "chunks": 2,
            "mb": 0.006,
            "ms": 10.0,
            "cost_inr": 1.0,
            "ranks": [None],
            "best_yes": 0.31,
            "best_no": 0.42,
            "best_scores": [0.31, 0.42],
        },
        {
            "label": "model-b @ 768",
            "hit": 0.0,
            "mrr": 0.0,
            "chunks": 2,
            "mb": 0.006,
            "ms": 12.0,
            "cost_inr": 1.0,
            "ranks": [None],
            "best_yes": 0.28,
            "best_no": 0.45,
            "best_scores": [0.28, 0.45],
        },
    ]

    output = report(results, cases, 5)

    assert "Question both models missed at Hit@5: Answerable question" in output
    assert "Lowest answerable score for model-b @ 768: 0.280" in output
    assert "Unanswerable best score for model-a @ 768: 0.420" in output
    assert "Selected model: model-a @ 768" in output


@pytest.mark.asyncio
async def test_retrieval_falls_back_without_mixing_models():
    class BrokenPrimary:
        async def retrieve(self, _question):
            raise EmbeddingError("Gemini unavailable")

    class LocalFallback:
        async def retrieve(self, question):
            return [question]

    retriever = FallbackRetriever(BrokenPrimary(), LocalFallback())
    assert await retriever.retrieve("question") == ["question"]


@pytest.mark.asyncio
async def test_incomplete_gemini_cache_is_checked_before_query_embedding():
    class Rows:
        def all(self):
            return []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def scalar(self, _statement):
            return 1

        async def execute(self, _statement):
            return Rows()

    class Embedder:
        model = "gemini-model"
        dims = 8
        query_calls = 0

        async def embed_query(self, _question):
            self.query_calls += 1
            raise AssertionError("an incomplete cache must not call Gemini")

    embedder = Embedder()
    retriever = CachedVectorRetriever(lambda: Session(), embedder, strategy="structure")

    with pytest.raises(EmbeddingCacheIncomplete):
        await retriever.retrieve("question")

    assert embedder.query_calls == 0


@pytest.mark.asyncio
async def test_cached_vector_retriever_accepts_local_bge_query_embeddings():
    chunk = SimpleNamespace(page_no=7, headings=["EPS"], text="Pension eligibility")
    document = SimpleNamespace(
        external_id="eps-document",
        title="EPS Scheme",
        source_url="https://example.test/eps",
    )

    class Rows:
        def all(self):
            return [(chunk, document, [1.0, 0.0])]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def scalar(self, _statement):
            return 1

        async def execute(self, _statement):
            return Rows()

    class LocalEmbedder:
        model = "BAAI/bge-small-en-v1.5"
        dims = 2

        async def embed_query(self, _question):
            return [1.0, 0.0]

    retriever = CachedVectorRetriever(
        lambda: Session(), LocalEmbedder(), strategy="structure"
    )

    evidence = await retriever.retrieve("EPS eligibility")

    assert len(evidence) == 1
    assert evidence[0].title == "EPS Scheme"
    assert evidence[0].distance == 0


@pytest.mark.asyncio
async def test_quota_failure_disables_gemini_until_retriever_restart():
    class QuotaLimitedPrimary:
        calls = 0

        async def retrieve(self, _question):
            self.calls += 1
            raise EmbeddingError("quota exhausted", status=429)

    class LocalFallback:
        calls = 0

        async def retrieve(self, question):
            self.calls += 1
            return [question]

    primary = QuotaLimitedPrimary()
    fallback = LocalFallback()
    retriever = FallbackRetriever(primary, fallback)

    assert await retriever.retrieve("first") == ["first"]
    assert await retriever.retrieve("second") == ["second"]

    assert primary.calls == 1
    assert fallback.calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retriever_type", "model", "dims", "table"),
    [
        (DocumentRetriever, "gemini-model", 768, "document_chunks"),
        (
            LocalDocumentRetriever,
            "sentence-transformers/local-model",
            384,
            "document_chunks_local",
        ),
    ],
)
async def test_vector_retriever_filters_to_its_embedding_model(
    retriever_type, model, dims, table
):
    class Rows:
        def all(self):
            return []

    class Session:
        statement = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def execute(self, statement):
            self.statement = statement
            return Rows()

    class Embedder:
        def __init__(self):
            self.model = model

        async def embed_query(self, _question):
            return [1.0, *([0.0] * (dims - 1))]

    session = Session()
    retriever = retriever_type(lambda: session, Embedder())

    assert await retriever.retrieve("question") == []

    compiled = session.statement.compile(dialect=postgresql.dialect())
    assert f"{table}.embedding_model" in str(compiled)
    assert model in compiled.params.values()
