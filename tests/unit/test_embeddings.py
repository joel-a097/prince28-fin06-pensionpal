import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from pensionpal.llm.embeddings import (
    EMBEDDING_DIMENSIONS,
    EmbeddingError,
    GeminiEmbedder,
    TokenPace,
    fit,
)


def response_vector():
    return [1.0, *([0.0] * (EMBEDDING_DIMENSIONS - 1))]


@pytest.mark.asyncio
async def test_gemini_embeddings_batch_as_documents_and_queries():
    requests = []

    def respond(request):
        body = json.loads(request.read())
        requests.append((body, request.headers["x-goog-api-key"]))
        return httpx.Response(
            200,
            json={
                "embeddings": [
                    {
                        "values": [
                            float(
                                {"first": 1, "second": 2, "third": 3, "question": 4}[
                                    item["content"]["parts"][0]["text"]
                                ]
                            ),
                            1.0,
                            *([0.0] * (EMBEDDING_DIMENSIONS - 2)),
                        ]
                    }
                    for item in body["requests"]
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    embedder = GeminiEmbedder("not-a-real-key", batch_size=2, client=client)
    try:
        vectors = await embedder.embed_documents(["first", "second", "third"])
        query = await embedder.embed_query("question")
    finally:
        await embedder.aclose()
        await client.aclose()

    assert len(vectors) == 3
    assert all(len(vector) == EMBEDDING_DIMENSIONS for vector in vectors)
    assert vectors[0][0] < vectors[1][0] < vectors[2][0]
    assert len(requests) == 3
    assert requests[0][1] == "not-a-real-key"
    assert requests[0][0]["requests"][0]["taskType"] == "RETRIEVAL_DOCUMENT"
    assert requests[0][0]["requests"][0]["outputDimensionality"] == 768
    assert requests[2][0]["requests"][0]["taskType"] == "RETRIEVAL_QUERY"
    assert query[0] == pytest.approx(4 / (17**0.5))
    assert query[1] == pytest.approx(1 / (17**0.5))


@pytest.mark.asyncio
async def test_gemini_embedding_retries_transient_status(monkeypatch):
    calls = 0
    delays = []
    jitter_ranges = []

    def respond(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"embeddings": [{"values": response_vector()}]})

    async def record_delay(delay):
        delays.append(delay)

    def jitter(low, high):
        jitter_ranges.append((low, high))
        return high / 2

    monkeypatch.setattr("pensionpal.llm.embeddings.random.uniform", jitter)
    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    embedder = GeminiEmbedder("not-a-real-key", client=client, sleep=record_delay)
    try:
        vector = await embedder.embed_query("question")
    finally:
        await embedder.aclose()
        await client.aclose()

    assert calls == 2
    assert len(vector) == EMBEDDING_DIMENSIONS
    assert jitter_ranges == [(0, 1)]
    assert delays == [0.5]


@pytest.mark.asyncio
async def test_gemini_quota_exhaustion_without_retry_guidance_fails_immediately():
    calls = 0

    def respond(_request):
        nonlocal calls
        calls += 1
        return httpx.Response(
            429,
            json={
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": "You exceeded your current quota; check billing.",
                }
            },
        )

    async def unexpected_sleep(_delay):
        raise AssertionError("quota exhaustion without a retry window must stop")

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    embedder = GeminiEmbedder("test-key", client=client, sleep=unexpected_sleep)
    try:
        with pytest.raises(EmbeddingError, match="no automatic retry") as error:
            await embedder.embed_query("question")
    finally:
        await embedder.aclose()
        await client.aclose()

    assert calls == 1
    assert error.value.quota_exhausted
    assert error.value.retry_after is None


@pytest.mark.asyncio
async def test_gemini_honors_retry_after_for_quota_once():
    calls = 0
    delays = []

    def respond(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "3"},
                json={
                    "error": {
                        "message": "You exceeded your current quota.",
                        "status": "RESOURCE_EXHAUSTED",
                    }
                },
            )
        return httpx.Response(200, json={"embeddings": [{"values": response_vector()}]})

    async def record_delay(delay):
        delays.append(delay)

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    embedder = GeminiEmbedder("test-key", client=client, sleep=record_delay)
    try:
        vector = await embedder.embed_query("question")
    finally:
        await embedder.aclose()
        await client.aclose()

    assert len(vector) == EMBEDDING_DIMENSIONS
    assert calls == 2
    assert delays == [3]


@pytest.mark.asyncio
async def test_gemini_does_not_repeat_quota_retry_after_guided_retry():
    calls = 0
    delays = []

    def respond(_request):
        nonlocal calls
        calls += 1
        return httpx.Response(
            429,
            headers={"Retry-After": "3"},
            json={
                "error": {
                    "message": "You exceeded your current quota.",
                    "status": "RESOURCE_EXHAUSTED",
                }
            },
        )

    async def record_delay(delay):
        delays.append(delay)

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    embedder = GeminiEmbedder("test-key", client=client, sleep=record_delay)
    try:
        with pytest.raises(EmbeddingError) as error:
            await embedder.embed_query("question")
    finally:
        await embedder.aclose()
        await client.aclose()

    assert calls == 2
    assert delays == [3]
    assert error.value.quota_exhausted


@pytest.mark.asyncio
async def test_gemini_honors_http_date_retry_after():
    calls = 0
    delays = []
    retry_at = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)

    def respond(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, headers={"Retry-After": retry_at})
        return httpx.Response(200, json={"embeddings": [{"values": response_vector()}]})

    async def record_delay(delay):
        delays.append(delay)

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    embedder = GeminiEmbedder("test-key", client=client, sleep=record_delay)
    try:
        await embedder.embed_query("question")
    finally:
        await embedder.aclose()
        await client.aclose()

    assert calls == 2
    assert 28 <= delays[0] <= 30


@pytest.mark.asyncio
async def test_gemini_parses_provider_retry_info():
    calls = 0
    delays = []

    def respond(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                503,
                json={
                    "error": {
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.RetryInfo",
                                "retryDelay": "2.5s",
                            }
                        ]
                    }
                },
            )
        return httpx.Response(200, json={"embeddings": [{"values": response_vector()}]})

    async def record_delay(delay):
        delays.append(delay)

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    embedder = GeminiEmbedder("test-key", client=client, sleep=record_delay)
    try:
        await embedder.embed_query("question")
    finally:
        await embedder.aclose()
        await client.aclose()

    assert calls == 2
    assert delays == [2.5]


@pytest.mark.asyncio
async def test_gemini_long_retry_after_stops_without_retrying_early():
    calls = 0

    def respond(_request):
        nonlocal calls
        calls += 1
        return httpx.Response(503, headers={"Retry-After": "3600"})

    async def unexpected_sleep(_delay):
        raise AssertionError("long retry windows must be reported, not ignored")

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    embedder = GeminiEmbedder("test-key", client=client, sleep=unexpected_sleep)
    try:
        with pytest.raises(EmbeddingError, match="retry after 3600 seconds") as error:
            await embedder.embed_query("question")
    finally:
        await embedder.aclose()
        await client.aclose()

    assert calls == 1
    assert error.value.retry_after == 3600


@pytest.mark.asyncio
async def test_gemini_embedding_does_not_retry_permanent_credentials_error():
    calls = 0

    def respond(_request):
        nonlocal calls
        calls += 1
        return httpx.Response(401, text="invalid credentials")

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    embedder = GeminiEmbedder("test-key", client=client)
    try:
        with pytest.raises(EmbeddingError) as error:
            await embedder.embed_query("question")
    finally:
        await embedder.aclose()
        await client.aclose()

    assert calls == 1
    assert error.value.status == 401


@pytest.mark.asyncio
async def test_gemini_embedding_uses_requested_dimension_and_renormalizes():
    bodies = []

    def respond(request):
        body = json.loads(request.read())
        bodies.append(body)
        return httpx.Response(
            200,
            json={"embeddings": [{"values": [3.0, 4.0]}]},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    embedder = GeminiEmbedder(
        "test-key", dimensions=2, client=client, sleep=lambda _delay: None
    )
    try:
        vector = await embedder.embed_query("question")
    finally:
        await embedder.aclose()
        await client.aclose()

    assert bodies[0]["requests"][0]["outputDimensionality"] == 2
    assert vector == [0.6, 0.8]


@pytest.mark.asyncio
async def test_gemini_embedding_retries_too_early_status_and_uses_base_url():
    calls = []

    def respond(request):
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(425)
        return httpx.Response(200, json={"embeddings": [{"values": [1.0, 0.0]}]})

    async def no_wait(_delay):
        pass

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    embedder = GeminiEmbedder(
        "test-key",
        model="custom-model",
        dimensions=2,
        base_url="https://embed.example.test/v1beta/",
        client=client,
        sleep=no_wait,
    )
    try:
        vector = await embedder.embed_query("question")
    finally:
        await embedder.aclose()
        await client.aclose()

    assert len(calls) == 2
    assert calls[0] == (
        "https://embed.example.test/v1beta/models/custom-model:batchEmbedContents"
    )
    assert vector == [1.0, 0.0]


@pytest.mark.asyncio
async def test_gemini_embedding_rejects_unexpected_dimensions():
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200, json={"embeddings": [{"values": [1.0, 0.0, 0.0]}]}
            )
        )
    )
    embedder = GeminiEmbedder("test-key", dimensions=2, client=client)
    try:
        with pytest.raises(EmbeddingError, match="3 dimensions; 2 required"):
            await embedder.embed_query("question")
    finally:
        await embedder.aclose()
        await client.aclose()


def test_fit_rejects_short_or_non_finite_vectors():
    with pytest.raises(EmbeddingError):
        fit([1.0], 2)
    with pytest.raises(EmbeddingError):
        fit([float("nan"), 1.0], 2)


@pytest.mark.asyncio
async def test_token_pacer_enforces_a_rolling_minute_limit():
    now = [0.0]
    delays = []

    async def sleep(seconds):
        delays.append(seconds)
        now[0] += seconds

    pace = TokenPace(100, clock=lambda: now[0], sleep=sleep)
    await pace.wait(70)
    await pace.wait(40)

    assert delays == [60]
    assert now[0] == 60
    with pytest.raises(ValueError, match="exceeding"):
        await pace.wait(101)
