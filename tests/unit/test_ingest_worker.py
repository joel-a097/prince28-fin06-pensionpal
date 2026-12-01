import httpx
import pytest

from pensionpal.ingest.fetch import USER_AGENT
from pensionpal.llm.embeddings import EmbeddingError
from pensionpal.workers.ingest import (
    Pace,
    Permanent,
    _permanent_embedding_error,
    _retry_defer,
    get_file,
    plan,
)
from pensionpal.workers.main import make_worker_http_client


def record(name: str, digest: str = "a" * 64, **extra) -> dict:
    return {
        "url": f"https://example.test/{name}",
        "path": f"data/raw/{name}",
        "sha256": digest,
        "status": "downloaded",
        "source": "epfo",
        **extra,
    }


def test_plan_filters_source_and_deduplicates_hashes():
    records = [
        record("a"),
        record("b", "b" * 64),
        record("c", "c" * 64, source="other"),
    ]
    todo = plan(records, set(), source="epfo")
    assert [item["path"] for item in todo] == ["data/raw/a", "data/raw/b"]


def test_plan_applies_limit_after_filtering():
    records = [record(str(number), str(number) * 64) for number in range(1, 4)]
    assert len(plan(records, set(), limit=2)) == 2


def test_embedding_quota_without_retry_window_is_not_retried():
    error = EmbeddingError("quota exhausted", status=429)
    error.quota_exhausted = True

    assert _permanent_embedding_error(error)
    assert not _permanent_embedding_error(EmbeddingError("rate limited", status=429))


def test_worker_retry_respects_provider_retry_after():
    error = EmbeddingError("rate limited", status=429)
    error.retry_after = 90.2

    assert _retry_defer(error, attempt=1) == 91
    assert _retry_defer(RuntimeError("temporary"), attempt=2) == 60


@pytest.mark.asyncio
async def test_worker_http_client_uses_polite_download_headers():
    client = make_worker_http_client(1)
    try:
        assert client.headers["User-Agent"] == USER_AGENT
        assert client.headers["Accept"] == "*/*"
        assert client.follow_redirects is False
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_pace_waits_between_calls(monkeypatch):
    now = [0.0]
    waits = []

    async def sleep(delay):
        waits.append(delay)
        now[0] += delay

    monkeypatch.setattr("pensionpal.workers.ingest.asyncio.sleep", sleep)
    pace = Pace(12, clock=lambda: now[0])
    await pace.wait()
    await pace.wait()
    assert waits == [5.0]


@pytest.mark.asyncio
async def test_get_file_returns_local_manifest_file(tmp_path):
    path = tmp_path / "letter.pdf"
    path.write_bytes(b"pdf")
    async with httpx.AsyncClient() as client:
        actual = await get_file(
            {"path": str(path), "url": "https://unused.test"}, tmp_path, client
        )
    assert actual == path


@pytest.mark.asyncio
async def test_get_file_explains_missing_manual_file(tmp_path):
    async with httpx.AsyncClient() as client:
        with pytest.raises(Permanent, match="exists only on the laptop"):
            await get_file(
                {"path": "missing.pdf", "url": "https://unused.test", "via": "manual"},
                tmp_path,
                client,
            )
