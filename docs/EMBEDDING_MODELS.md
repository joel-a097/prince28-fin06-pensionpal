# Embedding model comparison

## Evaluation setup

Results below were measured against the same ten-question dataset and 1,847
unique structure-aware chunk texts. Retrieval uses exact cosine similarity.
`ms/question` is the elapsed time to embed the ten evaluation queries divided
by ten; it is not corpus indexing throughput. Local provider cost is shown as
zero and excludes machine/compute cost. Gemini cost is a planning estimate using
the project setting of USD 0.20 per million whitespace-counted chunk tokens and
USD/INR 95, not a provider quote.

| Model | Dimensions | Hit@5 | MRR | Vectors | Raw storage | Query embed latency | Median best score (answerable) | Max best score (unanswerable) | Estimated corpus API cost |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | 384 | 44% | 0.30 | 1,847 | 2.8 MB | 178 ms/question | 0.659 | 0.471 | INR 0.00 |
| `BAAI/bge-small-en-v1.5` | 384 | 56% | 0.39 | 1,847 | 2.8 MB | 51 ms/question | 0.798 | 0.714 | INR 0.00 |
| `gemini-embedding-001` | 768 | Not measured | Not measured | 304 / 1,847 | 0.93 MB raw, partial | Not measured | Not measured | Not measured | Full corpus estimate: ~INR 5.95 |

The two local models were evaluated on the full corpus and all ten questions.
BGE ranked first among the locally evaluated models by Hit@5 and MRR, with the
lower measured query embedding latency. Both missed the EPF-balance/withdrawal
question at Hit@5. Neither result should be treated as proof that the
unanswerable question is safe to answer: its best BGE cosine score was 0.714,
and the lowest answerable best score was 0.775. For MiniLM those scores were
0.471 and 0.610.

Gemini comparison is incomplete. The resumable corpus operation has 304 valid
cache entries for 1,847 unique chunk texts; the remaining 1,543 were not
embedded because Gemini returned HTTP 429 quota exceeded without a
`Retry-After` header or Google `RetryInfo` delay, even after quota availability
was confirmed by the user. No Gemini retrieval metrics, query latency, or model
ranking are claimed. Its cost estimate uses the
measured 313,294 whitespace-counted chunk tokens and configured planning price;
the provider tokenizer and current project billing/quota were not measured.

## Operational configuration

The chat retriever uses Gemini only when every searchable chunk has a cached
vector for the configured model and dimensions. Otherwise it queries the
configured `LOCAL_CACHE_EMBEDDING_MODEL` (default `BAAI/bge-small-en-v1.5`)
against the complete shared cache. If that model cache is incomplete, it uses
the existing local MiniLM index. Each retrieval path constrains stored vectors
to its exact model; cached retrieval additionally checks dimensions and
completeness. Do not mix vectors from different embedding spaces.

Live checks of the local cache retrievers (without Gemini calls) returned the
expected EPFO annual report page 37 for an EPS eligibility query. BGE returned
the Transfer Claims FAQ for a PF-transfer query and EPFO FAQ passages for
EPF-balance/withdrawal; the legacy MiniLM index instead ranked an unrelated
administrative transfer circular first. The balance results still include
general passages, so relevance gaps remain despite model-space compatibility.

Gemini uses the existing `GEMINI_API_KEY` unless `EMBED_API_KEY` is set. Quotas
are project/tier dependent; check the actual project limits in
[Google AI Studio](https://aistudio.google.com/) before retrying. Backfill is
safe to resume with `uv run python scripts/embed_corpus.py`: committed batches
remain cached, and only missing hashes are sent. Retry handling honors
`Retry-After`/Google `RetryInfo` and uses bounded exponential backoff with
jitter; quota exhaustion without a retry window stops rather than hammering the
API. The ingestion worker also defers retries by at least the provider's stated
delay; a quota-exhaustion response without retry guidance marks that ingestion
item failed instead of automatically retrying it.

For reproducibility, rerun the local comparison with:

```powershell
uv run python scripts/compare_embeddings.py local:sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 local:BAAI/bge-small-en-v1.5 --show
```

The script writes measured results between the stable embedding markers in
`NOTES.md`. To compare Gemini, wait until quota is available and include
`gemini-embedding-001`; until its cache is complete and query embeddings can be
generated, its row remains an incomplete/failed comparison rather than a
substitute-model result.

## Day 13 ? pgvector search

`GET /v1/search?query=...` uses only `BAAI/bge-small-en-v1.5` at 384 dimensions
and accepts optional `doc_type`, `year`, `topic`, and `benefit` filters. Year
matches `published_on` or extracted document date metadata; topic and benefit
match extracted document metadata. Its
`bge_search_vectors` table is a dimension-specific projection of existing
`embedding_cache` rows and has a cosine HNSW index. Search query vectors are
generated locally by the same BGE model; Gemini is not used by this endpoint.
The ingestion worker reuses matching BGE cache rows and idempotently adds new
vectors to the projection.

Apply the additive Alembic migration before serving search. Use
`scripts/index_bge_cache.py` to project already-cached vectors in committed
batches; it makes no embedding requests. Exact-vs-HNSW evaluation is available
in `eval/index_bench.py`, which compares the same query vectors and candidates,
reports Recall@10 against exact top-k, query latency across `ef_search` values,
and measured table/index storage. It compares three settings by default:
`ef_search=40`, `100`, and `200`.

The first isolated full-corpus run used 1,872 chunks, 1,847 unique BGE cache
vectors, and the ten-question retrieval set on PostgreSQL 17.12 + pgvector
0.8.7. PostgreSQL confirmed that the HNSW index was used. Exact search averaged
6.92 ms. HNSW mean Recall@10 vs exact was 99% at `ef_search=40` and `100`,
and 100% at `ef_search=200`; mean latency was 1.84, 1.82, and 4.38 ms,
respectively. The HNSW index measured 3.77 MB and the projection table 3.11 MB.
Labeled source-location Hit@10 was 55.6%, MRR@10 0.37, Precision@10 6.7%,
Recall@10 50.0%, and NDCG@10 0.38. These ten-query measurements are specific
to the test database and are not production performance guarantees. Gemini
comparison remains pending and these BGE measurements do not substitute for it.

The configured database was subsequently migrated to `e13b9a2c6d40` and
populated with 1,872 BGE projection rows from the existing 1,847-vector cache.
Read-only checks confirmed all projected rows have 384 dimensions and unit norm
within 0.001. No Gemini request was made.
