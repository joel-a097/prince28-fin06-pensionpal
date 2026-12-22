# PensionPal

[![CI](https://github.com/joel-a097/prince28-fin06-pensionpal/actions/workflows/ci.yml/badge.svg)](https://github.com/joel-a097/prince28-fin06-pensionpal/actions/workflows/ci.yml)
[![Live](https://img.shields.io/website?url=https%3A%2F%2Fpensionpal.onrender.com%2Fhealth&label=live)](https://pensionpal.onrender.com/docs)
[![Uptime (30 days)](https://img.shields.io/uptimerobot/ratio/m804788735-8d5ee678cf0027320218fdc2)](https://pensionpal.onrender.com/health)

Answers provident fund and pension questions for workers: withdrawals, transfers, EPS pension eligibility and claim forms, citing EPFO rules and circulars.

**Status:** Week 1 is deployed at https://pensionpal.onrender.com; UptimeRobot monitoring still needs account setup.

**Live:** https://pensionpal.onrender.com · [API docs](https://pensionpal.onrender.com/docs) · [health](https://pensionpal.onrender.com/health)

## Who it's for

Machine operator at an auto-parts factory in Hosur who changed jobs twice and wants to transfer PF and understand pension eligibility.

## The problem

EPF, EPS and EDLI rules are spread across schemes, circulars and FAQs. Workers may find it difficult to understand which rules apply to their situation, especially after changing jobs. Withdrawal procedures and eligibility conditions can also depend on service history and the reason for the claim.

## Data sources

EPF Scheme 1952, EPS 1995, EDLI 1976, EPFO circulars, FAQs, claim form instructions and the citizen charter.

- https://www.epfindia.gov.in/

Terms: Public EPFO documents. Cite scheme paragraph or circular number and date.

## Hardest problem (my interview story)

Rules over time and member-specific conditions: withdrawal eligibility depends on service years, reason and the latest circular, and the EPS pension estimate must be computed in code from pensionable salary and service.

## Signature feature

Claim path finder: answer 5 questions and see exactly which form to file, which documents to keep and the cited rule.

## Target metric

Correct form and rule for 90%+ of 40 member scenarios.

## Run it locally

```bash
uv sync
copy .env.example .env
```

## Run locally in one command

You need Docker Desktop running. From a fresh clone:

```bash
docker compose up --build
```

This starts Postgres (with pgvector), Redis, runs the migrations and loads the
sample data once, then starts the API.

- API docs: http://localhost:8000/docs
- Liveness: http://localhost:8000/health
- Readiness (checks the database): http://localhost:8000/ready

Stop with `Ctrl+C`, then `docker compose down`. Add `-v` to also delete the
database volume.

For Windows PowerShell queue, worker, and crash-recovery commands, see
[docs/QUEUE_WORKER.md](docs/QUEUE_WORKER.md).

## Develop and test

| Task | Mac / Linux | Windows |
|---|---|---|
| Run the API with reload | `make dev` | `uv run poe dev` |
| Unit tests (no network) | `make test` | `uv run poe test` |
| Integration tests (needs `docker compose up`) | `make test-integration` | `uv run poe test-integration` |
| Coverage report | `make cov` | `uv run poe cov` |
| Lint and format check | `make lint` | `uv run poe lint` |

For the PowerShell Redis/worker queue and recovery drill, see
[docs/QUEUE_WORKER.md](docs/QUEUE_WORKER.md).

## Embeddings and retrieval evaluation

The worker stores model-specific vectors for structure-aware leaf chunks in
`embedding_cache`, keyed by the chunk text hash, model, and dimensions. Applying
the normal Alembic migration creates the cache table. When `EMBED_API_KEY` or
`GEMINI_API_KEY` is configured, new worker-ingested chunks are embedded in paced,
committed batches; without either key, ingestion still stores chunks and
continues without cache embeddings. Existing Gemini retrieval and local
FastEmbed indexes remain available.

Embedding configuration uses `EMBED_MODEL`, `EMBED_DIMS` (768),
`EMBED_BASE_URL`, `EMBED_API_KEY`, `EMBED_BATCH` (16), and `EMBED_TPM` (25,000).
`EMBED_API_KEY` is optional and falls back to the existing `GEMINI_API_KEY`.
Legacy `EMBEDDING_*` variable names remain accepted.

To backfill or compare models, start with a small limit because these commands
can send paid or quota-limited requests to Gemini:

```powershell
uv run python scripts/embed_corpus.py --limit 32
uv run python scripts/embed_corpus.py
uv run python scripts/compare_embeddings.py gemini-embedding-001 local:BAAI/bge-small-en-v1.5 --show
uv run python scripts/vector_capacity.py --full-pages 2000
```

The corpus embedder is restartable: a repeated run skips hashes already cached
for that model and dimension. The comparison script reads
`eval/retrieval_set.jsonl`, reports Hit@5 and MRR, and records the model table in
`NOTES.md`; `vector_capacity.py` scales measured database chunks to the target
in `docs/CAPACITY.md`. The recorded Gemini backfill is partial (304 of 1,847
unique texts) because the provider returned HTTP 429 for exhausted quota. Do not
expect Gemini retrieval to activate until its cache covers all searchable
chunks; chat falls back to the configured local serving index in the meantime.
Resume the backfill with `uv run python scripts/embed_corpus.py` only after
checking the Gemini project's current quota and retry window in
[AI Studio](https://aistudio.google.com/). The script skips vectors already
cached; it does not substitute local embeddings for Gemini.

The local model comparison is in [docs/EMBEDDING_MODELS.md](docs/EMBEDDING_MODELS.md).
The retrieval evaluation found BGE best among the two locally evaluated models.
Chat tries the configured `LOCAL_CACHE_EMBEDDING_MODEL` (BGE by default)
against its complete shared cache, then falls back to the existing configured
MiniLM serving index if that cache is incomplete. Both paths filter stored
vectors by exact model identity; cached retrieval also requires matching
dimensions and a complete cache.

PostgreSQL integration tests use a real, disposable PostgreSQL database with
### BGE vector search (Day 13)

The opt-in `/v1/search` endpoint retrieves structure-aware chunks with the
384-dimensional `BAAI/bge-small-en-v1.5` model and pgvector cosine distance.
Call it with `GET /v1/search?query=...`; optional filters are `doc_type`,
`year`, `topic`, and `benefit`. Year matches `published_on` or extracted
document date metadata, while topic and benefit match extracted metadata.
Apply Alembic migrations before using it. To copy already-cached BGE vectors
into the HNSW projection without embedding again, run:

```powershell
uv run python scripts/index_bge_cache.py --batch-size 250
```

The configured database has the Day 13 migration applied and all 1,872
cache-backed chunk vectors projected. New environments must apply migrations
and run the cache-only projection command before search results are available.

The projection command reads only the configured database and writes only the
dedicated `bge_search_vectors` table. Do not point it at a production database
until its migration and data-load operation are approved. Run exact-vs-HNSW
benchmarks against an explicitly selected, migrated, isolated database. To
stage the existing BGE cache into a fresh benchmark database, use:

```powershell
uv run python scripts/prepare_bge_benchmark.py --target-database-url <isolated-test-database-url>
uv run python eval/index_bench.py --database-url <isolated-test-database-url> --show
```

The preparation script reads the configured source database in a read-only
transaction, verifies cached BGE dimensions and normalization, and requires an
empty target database named `test_*` or `pensionpal_bench_*`. Measured results
and limitations are recorded in [docs/CAPACITY.md](docs/CAPACITY.md); the small
corpus timings are not production capacity guarantees.

pgvector. Set `TEST_DATABASE_URL` only to a server/role reserved for testing;
the test fixture creates and drops a uniquely named database and requires
`CREATEDB`. Never point it at the application database. Run
`uv run poe test-integration` when a suitable isolated server is available.
