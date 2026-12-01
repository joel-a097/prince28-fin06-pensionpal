"""Gemini text embeddings for document and query retrieval."""

from __future__ import annotations

import asyncio
import math
import random
import re
import time
from collections import deque
from collections.abc import Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

EMBEDDING_DIMENSIONS = 768
RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


class EmbeddingError(RuntimeError):
    """Embedding generation failed or returned an invalid response."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after: float | None = None
        self.quota_exhausted = False


def _retry_after_seconds(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if value:
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                retry_time = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                retry_time = None
            if retry_time is not None:
                if retry_time.tzinfo is None:
                    retry_time = retry_time.replace(tzinfo=UTC)
                return max(
                    0.0,
                    (retry_time - datetime.now(UTC)).total_seconds(),
                )

    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error", {})
    if not isinstance(error, dict):
        return None
    details = error.get("details", [])
    if not isinstance(details, list):
        return None
    for detail in details:
        if not isinstance(detail, dict):
            continue
        retry_delay = detail.get("retryDelay")
        if isinstance(retry_delay, (int, float)):
            return max(0.0, float(retry_delay))
        if isinstance(retry_delay, str):
            match = re.fullmatch(r"(\d+(?:\.\d+)?)s", retry_delay.strip())
            if match:
                return float(match.group(1))
    return None


def _quota_exhausted(response: httpx.Response) -> bool:
    try:
        payload = response.json()
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    error = payload.get("error", {})
    if not isinstance(error, dict):
        return False
    message = str(error.get("message", "")).lower()
    if any(
        phrase in message
        for phrase in (
            "exceeded your current quota",
            "quota exceeded",
            "quota has been exceeded",
            "check your plan and billing",
        )
    ):
        return True
    details = error.get("details", [])
    if not isinstance(details, list):
        return False
    return any(
        isinstance(detail, dict)
        and "quotafailure" in str(detail.get("@type", "")).lower()
        for detail in details
    )


def _response_error(
    response: httpx.Response,
    retry_after: float | None = None,
    quota_exhausted: bool = False,
) -> EmbeddingError:
    detail = response.text[:300].replace("\n", " ")
    message = f"Gemini embedding API returned HTTP {response.status_code}: {detail}"
    if quota_exhausted and retry_after is None:
        message += "; quota exhaustion had no retry window, so no automatic retry"
    elif retry_after is not None and retry_after > 60:
        message += f"; retry after {retry_after:.0f} seconds and resume the script"
    error = EmbeddingError(message, response.status_code)
    error.retry_after = retry_after
    error.quota_exhausted = quota_exhausted
    return error


class GeminiEmbedder:
    def __init__(
        self,
        api_key: str,
        *,
        model: str = "gemini-embedding-001",
        dimensions: int = EMBEDDING_DIMENSIONS,
        batch_size: int = 16,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        tokens_per_minute: int = 25000,
        client: httpx.AsyncClient | None = None,
        sleep=asyncio.sleep,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be positive")
        if dimensions < 1:
            raise ValueError("dimensions must be positive")
        self.api_key = api_key
        self.model = model
        self.dims = dimensions
        self.batch_size = batch_size
        self.base_url = base_url.rstrip("/")
        self.manages_rate_limit = True
        self._pace = TokenPace(tokens_per_minute, sleep=sleep)
        self.requests = 0
        self._sleep = sleep
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(60, connect=10)
        )

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._embed(texts, "RETRIEVAL_DOCUMENT")

    async def embed_queries(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._embed(texts, "RETRIEVAL_QUERY")

    async def embed_query(self, text: str) -> list[float]:
        embeddings = await self.embed_queries([text])
        return embeddings[0]

    async def _embed(self, texts: Sequence[str], task_type: str) -> list[list[float]]:
        if not self.api_key:
            raise EmbeddingError(
                "EMBED_API_KEY or GEMINI_API_KEY is required for document retrieval"
            )
        if any(not text.strip() for text in texts):
            raise ValueError("embedding input cannot be empty")
        if not texts:
            return []

        embeddings: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = texts[start : start + self.batch_size]
            await self._pace.wait(sum(max(1, len(text) // 4) for text in batch))
            embeddings.extend(await self._embed_batch(batch, task_type))
        return embeddings

    async def _embed_batch(
        self, texts: Sequence[str], task_type: str
    ) -> list[list[float]]:
        url = f"{self.base_url}/models/{self.model}:batchEmbedContents"
        body = {
            "requests": [
                {
                    "model": f"models/{self.model}",
                    "content": {"parts": [{"text": text}]},
                    "taskType": task_type,
                    "outputDimensionality": self.dims,
                }
                for text in texts
            ]
        }
        quota_retry_used = False
        for attempt in range(1, 5):
            self.requests += 1
            try:
                response = await self._client.post(
                    url,
                    headers={"x-goog-api-key": self.api_key},
                    json=body,
                )
            except httpx.RequestError as error:
                if attempt == 4:
                    raise EmbeddingError(
                        f"Gemini embedding request failed ({type(error).__name__})"
                    ) from error
                await self._sleep(random.uniform(0, min(2 ** (attempt - 1), 30)))
                continue

            if response.status_code in RETRYABLE_STATUS:
                retry_after = _retry_after_seconds(response)
                quota_exhausted = _quota_exhausted(response)
                error = _response_error(response, retry_after, quota_exhausted)
                if quota_exhausted:
                    if retry_after is None or quota_retry_used:
                        raise error
                    if retry_after > 60:
                        raise error
                    await self._sleep(retry_after)
                    quota_retry_used = True
                    continue
                if attempt == 4:
                    raise error
                if retry_after is not None:
                    if retry_after > 60:
                        raise error
                    delay = retry_after
                else:
                    delay = random.uniform(0, min(2 ** (attempt - 1), 30))
                await self._sleep(delay)
                continue
            if response.is_error:
                raise _response_error(response)
            try:
                vectors = response.json()["embeddings"]
                if len(vectors) != len(texts):
                    raise ValueError("embedding count does not match request count")
                values = [item["values"] for item in vectors]
                for vector in values:
                    if len(vector) != self.dims:
                        raise ValueError(
                            f"embedding returned {len(vector)} dimensions; "
                            f"{self.dims} required"
                        )
                return [fit(vector, self.dims) for vector in values]
            except (KeyError, TypeError, ValueError) as error:
                raise EmbeddingError(
                    f"Gemini returned an invalid embedding response: {error}"
                ) from error
        raise EmbeddingError("Gemini embedding retries exhausted")

    @staticmethod
    def _normalize(values: list[float]) -> list[float]:
        return fit(values, EMBEDDING_DIMENSIONS)


def fit(values: Sequence[float], dimensions: int) -> list[float]:
    """Keep the leading dimensions and normalize the resulting vector."""
    if dimensions < 1:
        raise ValueError("dimensions must be positive")
    if len(values) < dimensions:
        raise EmbeddingError(
            f"embedding returned {len(values)} dimensions; {dimensions} required"
        )
    vector = [float(value) for value in values[:dimensions]]
    if not all(math.isfinite(value) for value in vector):
        raise EmbeddingError("embedding contains a non-finite value")
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        raise EmbeddingError("embedding vector has zero magnitude")
    return [value / norm for value in vector]


class TokenPace:
    """Keep estimated request tokens within a rolling 60-second window."""

    def __init__(
        self,
        per_minute: float,
        *,
        clock=time.monotonic,
        sleep=asyncio.sleep,
    ) -> None:
        if per_minute <= 0:
            raise ValueError("per_minute must be positive")
        self._limit = per_minute
        self._clock = clock
        self._sleep = sleep
        self._requests: deque[tuple[float, int]] = deque()

    async def wait(self, tokens: int) -> None:
        if tokens < 0:
            raise ValueError("tokens must be non-negative")
        if tokens > self._limit:
            raise ValueError(
                f"embedding batch uses {tokens} estimated tokens, exceeding the "
                f"{self._limit:g} token-per-minute limit"
            )
        while True:
            now = self._clock()
            while self._requests and self._requests[0][0] <= now - 60:
                self._requests.popleft()
            used = sum(count for _, count in self._requests)
            if used + tokens <= self._limit:
                self._requests.append((now, tokens))
                return
            delay = max(0.0, self._requests[0][0] + 60 - now)
            await self._sleep(delay)
