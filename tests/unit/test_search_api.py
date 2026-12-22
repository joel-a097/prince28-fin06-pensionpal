from pensionpal.api.deps import get_search_retriever
from pensionpal.retrieval.retriever import SearchMatch


class FakeSearchRetriever:
    embedder = type("Embedder", (), {"model": "BAAI/bge-small-en-v1.5"})()

    def __init__(self):
        self.args = None

    async def search(self, query, **kwargs):
        self.args = (query, kwargs)
        return [
            SearchMatch(
                chunk_id=8,
                document_id="doc-8",
                title="PF transfer guide",
                source_url="https://example.test/transfer.pdf",
                doc_type="guidance",
                page_no=2,
                page_end=2,
                headings=["Transfer"],
                text="Members can transfer their PF balance.",
                distance=0.12,
            )
        ]


def test_search_get_returns_ranked_results_and_passes_filters(client):
    fake = FakeSearchRetriever()
    client.app.dependency_overrides[get_search_retriever] = lambda: fake

    response = client.get(
        "/v1/search",
        params={
            "query": "  How do I transfer PF?  ",
            "limit": 5,
            "doc_type": "guidance",
            "year": 2024,
            "topic": "Transfer",
            "benefit": "Balance",
        },
    )

    assert response.status_code == 200
    assert fake.args == (
        "How do I transfer PF?",
        {
            "limit": 5,
            "doc_type": "guidance",
            "year": 2024,
            "topic": "transfer",
            "benefit": "balance",
        },
    )
    assert response.json()["results"][0]["similarity"] == 0.88
    assert response.json()["results"][0]["page_no"] == 2


def test_search_rejects_empty_queries_and_invalid_metadata_keys(client):
    assert client.get("/v1/search", params={"query": "  "}).status_code == 422
    assert (
        client.get(
            "/v1/search", params={"query": "PF transfer", "topic": " "}
        ).status_code
        == 422
    )


def test_search_rejects_out_of_range_limit(client):
    assert (
        client.get("/v1/search", params={"query": "PF", "limit": 1000}).status_code
        == 422
    )
