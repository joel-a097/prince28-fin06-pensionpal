import pytest

from pensionpal.retrieval.retriever import BgeHnswRetriever
from pensionpal.retrieval.vector import BGE_SEARCH_DIMENSIONS, BGE_SEARCH_MODEL


class FakeQueryEmbedder:
    model = BGE_SEARCH_MODEL
    dims = BGE_SEARCH_DIMENSIONS

    async def embed_query(self, _text):
        return [1.0] * self.dims


def test_search_retriever_requires_the_index_model_and_dimensions():
    with pytest.raises(ValueError, match="requires"):
        BgeHnswRetriever(None, type("Embedder", (), {"model": "wrong", "dims": 384})())
    with pytest.raises(ValueError, match="dimensions"):
        BgeHnswRetriever(
            None,
            type(
                "Embedder",
                (),
                {"model": BGE_SEARCH_MODEL, "dims": BGE_SEARCH_DIMENSIONS - 1},
            )(),
        )


def test_search_retriever_rejects_invalid_hnsw_settings():
    with pytest.raises(ValueError, match="ef_search"):
        BgeHnswRetriever(None, FakeQueryEmbedder(), ef_search=0)
