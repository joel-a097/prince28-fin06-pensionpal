from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from pensionpal.db.url import to_asyncpg_url


class Settings(BaseSettings):
    app_name: str = "pensionpal"
    app_env: Literal["local", "ci", "production"]
    log_level: str = "INFO"
    data_file: Path = Path("data/sample_records.json")
    database_url: str = "postgresql://localhost:5432/pensionpal"
    # CI embeds the source commit in each image; local runs identify as dev.
    git_sha: str = "dev"

    # LLM gateway (Day 8). Keys default to empty so tests and CI need no credentials.
    gemini_api_key: str = ""
    groq_api_key: str = ""
    llm_primary_model: str = "gemini-3.8-flash"
    llm_fallback_model: str = "openai/gpt-oss-20b"
    llm_primary_base_url: str = (
        "https://generativelanguage.googleapis.com/v1beta/openai"
    )
    llm_fallback_base_url: str = "https://api.groq.com/openai/v1"
    llm_timeout_seconds: float = 30.0
    embedding_model: str = "gemini-embedding-001"
    embedding_batch_size: int = 32
    local_embedding_model: str = (
        "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    )
    local_embedding_cache_dir: Path = Path.home() / ".cache" / "pensionpal-fastembed"
    local_embedding_threads: int = 2
    local_embedding_token_limit: int = 120
    chunk_strategy: Literal["fixed", "structure"] = "structure"
    chunk_tokens: int = 400
    chunk_overlap: int = 60
    chunk_max_chars: int = 2000
    chunk_overlap_chars: int = 200
    retrieval_limit: int = 5
    retrieval_max_distance: float = 0.65
    usd_inr: float = 95.0
    prompts_dir: Path = Path("prompts")

    # Ingestion queue (Day 10).
    redis_url: str = "redis://localhost:6379"
    manifest_file: Path = Path("data/manifest.jsonl")
    admin_token: str = ""
    worker_in_api: bool = False
    ingest_concurrency: int = 2
    ingest_rpm: float = 12.0
    ingest_job_timeout: int = 60
    ingest_max_tries: int = 3
    ingest_extract_enabled: bool = True

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("database_url", mode="before")
    @classmethod
    def _fix_db_url(cls, v: str) -> str:
        return to_asyncpg_url(v)

    @field_validator("chunk_tokens")
    @classmethod
    def _positive_chunk_tokens(cls, value: int) -> int:
        if value < 1:
            raise ValueError("chunk_tokens must be positive")
        return value

    @model_validator(mode="after")
    def _valid_chunk_overlap(self) -> Self:
        if self.chunk_overlap < 0 or self.chunk_overlap >= self.chunk_tokens:
            raise ValueError(
                "chunk_overlap must be non-negative and smaller than chunk_tokens"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


# keep backward-compatible import
settings = get_settings()
