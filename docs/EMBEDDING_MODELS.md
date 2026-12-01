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
| `gemini-embedding-001` | 768 | Not measured | Not measured | 96 / 1,847 | 0.29 MB raw, partial | Not measured | Not measured | Not measured | Full corpus estimate: ~INR 5.95 |

The two local models were evaluated on the full corpus and all ten questions.
BGE ranked first among the locally evaluated models by Hit@5 and MRR, with the
lower measured query embedding latency. Both missed the EPF-balance/withdrawal
question at Hit@5. Neither result should be treated as proof that the
unanswerable question is safe to answer: its best BGE cosine score was 0.714,
and the lowest answerable best score was 0.775. For MiniLM those scores were
0.471 and 0.610.

Gemini comparison is incomplete. The resumable corpus operation has valid cache
entries for 96 of 1,847 unique chunk texts; the remaining 1,751 were not
embedded because Gemini returned HTTP 429 quota exceeded without a
`Retry-After` header or Google `RetryInfo` delay. No Gemini retrieval metrics,
query latency, or model ranking are claimed. Its cost estimate uses the
measured 313,294 whitespace-counted chunk tokens and configured planning price;
the provider tokenizer and current project billing/quota were not measured.

## Operational configuration

The chat retriever uses Gemini only when every searchable chunk has a cached
vector for the configured model and dimensions. Otherwise it uses the local
serving index, configured by `LOCAL_EMBEDDING_MODEL` and currently populated
with MiniLM vectors. Both retrieval paths constrain stored vectors to the
selected model; Gemini additionally constrains dimensions. The comparison's
winning BGE vectors live in the shared embedding cache, not the separate local
serving index, so MiniLM remains the active local fallback until a BGE index is
built and verified. Do not mix vectors from different embedding spaces.

An actual local-serving retrieval check (without Gemini calls) returned the
expected EPFO annual report page 37 for an EPS eligibility query. A PF-transfer
question ranked an unrelated administrative transfer circular first; an
EPF-balance/withdrawal question returned general FAQ/contribution passages
instead of precise evidence. The serving path is operational and model-space
compatible, but these results confirm relevance gaps beyond the aggregate
evaluation metrics.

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
