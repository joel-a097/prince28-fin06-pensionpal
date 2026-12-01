# Corpus capacity estimate

Planning assumptions and measured corpus size are generated from the local provenance manifest.

<!-- generated:start -->
## Measured sample and full-corpus estimate

| Measure | Observed sample | Full target estimate |
|---|---:|---:|
| Files | 110 | scales by pages |
| Pages / text files | 1099 | 2000 |
| Text tokens (characters / 4) | 419,279 | 763,020 |
| Tokens per page | 382 | based on measured sample |
| Chunks at 500 tokens | 839 | 1,527 |
| Embedding estimate at $0.2/million tokens | n/a | INR 14.50 (USD/INR 95) |
| Raw float32 vectors at 768 dimensions | n/a | 4.47 MiB |

Full target input: **2,000 pages**. Token count is an estimate from extracted characters, not tokenizer output. Vector storage excludes database indexes, row metadata, and text chunks.

Embedding estimate formula: 763,020 tokens / 1,000,000 x $0.2 x INR 95/USD. Vector estimate: 1,527 chunks x 768 dimensions x 4 bytes.
<!-- generated:end -->

## Planning notes

- **Sample:** `data/sources.csv` lists 110 official EPFO sources: the original 10 scheme, FAQ, and guidance documents plus 100 recent circular PDFs from the official circular index. EPFO robots.txt allows crawling; the older Day 06 file paths returned 404 and were replaced.
- The planning target is 2,000 pages, above the measured 1,099-page starter corpus; it is not a complete EPFO inventory.
- The source report counts 1,095 PDF pages and 4 HTML documents. Postgres currently stores 1,027 parsed page rows; 57 downloaded circular PDFs have no extractable text and remain unindexed.
- **Expansion:** the initial 100 circulars are from EPFO's current public index; expand to older circulars and related member guidance after checking each host's robots.txt and recording reuse terms.
- **Text and storage:** the report measures extracted characters, estimates tokens as characters / 4, then estimates 500-token chunks and 768-dimensional float32 vector bytes. It excludes text, metadata, indexes, and database overhead.
- **Embedding estimate:** after measuring a sample, estimate at USD 0.20 per million tokens and USD/INR 95 by default. These are configurable planning inputs, not vendor pricing guidance.
- Estimated token count uses extracted characters divided by four. It is not tokenizer output.
- Embedding cost uses a configurable price and USD/INR conversion; it is an estimate, not a quote.
- Vector storage assumes float32 and excludes text, metadata, indexes, and database overhead.

## D12 · Database-measured vector estimate

The documented target is 2,000 pages. The checked-in sample estimate above uses
manifest-derived counts and a fixed 500-token chunk assumption; the report below
uses live PostgreSQL measurements. `TEST_DATABASE_URL` is still not configured,
so the isolated PostgreSQL integration tests remain skipped.

Run `uv run python scripts/vector_capacity.py --full-pages 2000` after the
PostgreSQL migration and selected chunk strategy are available. The script
measures actual database documents, pages, leaf chunks, and chunk tokens, then
estimates the full target at 768, 3,072, and 256 dimensions. Index overhead and
full-target storage/cost are explicitly estimates.

<!-- vectors:start -->
Measured today: 1,872 leaf chunks from 1,230 pages = 1.5 chunks per page, 313,294 tokens.

| Measure | Measured today | Full target estimate (2,000 pages) |
|---|---:|---:|
| Eligible leaf chunks | 1,872 | 3,044 |
| Whitespace chunk tokens | 313,294 | 509,438 |
| Vector count at 256 dimensions | 1,872 | 3,044 |
| Raw vectors at 256 dimensions | 1.92 MB | 3.12 MB |
| Approx. index overhead at 256 dimensions | ~1.92 MB | ~3.12 MB |
| Vector count at 768 dimensions | 1,872 | 3,044 |
| Raw vectors at 768 dimensions | 5.75 MB | 9.35 MB |
| Approx. index overhead at 768 dimensions | ~5.75 MB | ~9.35 MB |
| Vector count at 3,072 dimensions | 1,872 | 3,044 |
| Raw vectors at 3,072 dimensions | 23.00 MB | 37.40 MB |
| Approx. index overhead at 3,072 dimensions | ~23.00 MB | ~37.40 MB |
| One-time embedding cost (estimate) | INR 5.95 | INR 9.68 |

Cost uses USD 0.2 per million tokens and USD/INR 95; confirm current provider pricing before use.
Chunk tokens are whitespace counts, not provider tokenizer usage; cost is a rough estimate.
Measured corpus: 127 documents and 1,230 pages; 107 documents and 1,230 pages contribute to the selected chunk strategy.
The index overhead is an estimate, not a measured PostgreSQL index size.
Rule: raw vector memory = vector count x dimensions x 4 bytes.
For 1,000,000 chunks at 768 dimensions: 3.1 GB of raw vectors.
<!-- vectors:end -->

## D12 · Measured embedding-cache state

The selected `structure` strategy has 1,847 unique searchable chunk texts.
Current cache counts are:

| Model | Dimensions | Cached vectors | Raw vector bytes (approx.) | Status |
|---|---:|---:|---:|---|
| `gemini-embedding-001` | 768 | 304 / 1,847 | 0.93 MB | Partial; 1,543 missing after HTTP 429 quota exhaustion |
| `BAAI/bge-small-en-v1.5` | 384 | 1,847 / 1,847 | 2.83 MB | Complete |
| `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | 384 | 1,847 / 1,847 | 2.83 MB | Complete |

These are raw float32 vector-size estimates (`count × dimensions × 4`), not
measured PostgreSQL table sizes; row, text, and index overhead is additional.
All 304 Gemini entries were checked for matching source hashes, finite values,
expected dimensions, and unit norm. Gemini backfill resumes with
`uv run python scripts/embed_corpus.py` after checking the project quota in AI
Studio; the script skips the existing cache. The current chat fallback first
uses the configured BGE cache model, with the MiniLM local index as fallback if
the BGE cache is incomplete.

PostgreSQL integration tests have not run. The dedicated test database was
confirmed available, but `TEST_DATABASE_URL` was absent from the process
environment and ignored `.env`. The local PostgreSQL 18/19 installations lack
the pgvector server extension. Do not use the application database as a test
target.
