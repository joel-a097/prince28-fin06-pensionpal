from pensionpal.config import Settings


def test_embedding_settings_support_embed_environment_names(monkeypatch):
    values = {
        "EMBED_MODEL": "gemini-test-embed",
        "EMBED_DIMS": "256",
        "EMBED_BASE_URL": "https://embed.example.test/v1beta",
        "EMBED_API_KEY": "separate-key",  # pragma: allowlist secret
        "EMBED_BATCH": "8",
        "EMBED_TPM": "12000",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)

    settings = Settings(app_env="ci", _env_file=None)

    assert settings.embedding_model == "gemini-test-embed"
    assert settings.embedding_dimensions == 256
    assert settings.embedding_base_url == "https://embed.example.test/v1beta"
    effective_key = settings.effective_embedding_api_key  # pragma: allowlist secret
    assert effective_key == "separate-key"
    assert settings.embedding_batch_size == 8
    assert settings.embedding_tokens_per_minute == 12000


def test_embedding_settings_default_to_gemini_key_and_batch_of_sixteen():
    settings = Settings(
        app_env="ci",
        gemini_api_key="existing-gemini-key",  # pragma: allowlist secret
        _env_file=None,
    )

    assert settings.embedding_model == "gemini-embedding-001"
    assert settings.embedding_dimensions == 768
    assert settings.embedding_batch_size == 16
    assert settings.embedding_tokens_per_minute == 25000
    effective_key = settings.effective_embedding_api_key  # pragma: allowlist secret
    assert effective_key == "existing-gemini-key"


def test_legacy_embedding_environment_names_remain_supported(monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL", "legacy-embedding-model")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "3072")

    settings = Settings(app_env="ci", _env_file=None)

    assert settings.embedding_model == "legacy-embedding-model"
    assert settings.embedding_dimensions == 3072


def test_local_cached_retrieval_model_is_configurable(monkeypatch):
    monkeypatch.setenv("LOCAL_CACHE_EMBEDDING_MODEL", "local-test-model")

    settings = Settings(app_env="ci", _env_file=None)

    assert settings.local_cache_embedding_model == "local-test-model"
