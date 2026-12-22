"""Semantic search over the BGE HNSW projection."""

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy.exc import SQLAlchemyError

from pensionpal.api.deps import SearchRetrieverDep
from pensionpal.llm.embeddings import EmbeddingError

router = APIRouter(prefix="/v1", tags=["search"])


@router.get("/search")
async def search(
    retriever: SearchRetrieverDep,
    query: str = Query(min_length=1, max_length=2000),
    limit: int = Query(default=10, ge=1, le=50),
    doc_type: str | None = Query(default=None, min_length=1, max_length=50),
    year: int | None = Query(default=None, ge=1, le=9999),
    topic: str | None = Query(default=None, min_length=1, max_length=80),
    benefit: str | None = Query(default=None, min_length=1, max_length=80),
) -> dict:
    query = query.strip()
    if not query:
        raise HTTPException(
            status_code=422, detail="query cannot be empty or whitespace"
        )

    filters = {
        "doc_type": doc_type,
        "topic": topic,
        "benefit": benefit,
    }
    for key, value in filters.items():
        if value is not None:
            filters[key] = value.strip().casefold()
            if not filters[key]:
                raise HTTPException(status_code=422, detail=f"{key} cannot be empty")

    try:
        results = await retriever.search(
            query,
            limit=limit,
            doc_type=filters["doc_type"],
            year=year,
            topic=filters["topic"],
            benefit=filters["benefit"],
        )
    except ValueError as error:
        raise HTTPException(
            status_code=503, detail="Vector search produced an invalid embedding."
        ) from error
    except (EmbeddingError, SQLAlchemyError) as error:
        raise HTTPException(
            status_code=503, detail="Vector search is temporarily unavailable."
        ) from error

    return {
        "query": query,
        "model": retriever.embedder.model,
        "count": len(results),
        "results": [
            {
                "chunk_id": row.chunk_id,
                "document_id": row.document_id,
                "title": row.title,
                "source_url": row.source_url,
                "doc_type": row.doc_type,
                "page_no": row.page_no,
                "page_end": row.page_end,
                "headings": row.headings,
                "text": row.text,
                "distance": row.distance,
                "similarity": row.similarity,
            }
            for row in results
        ],
    }
