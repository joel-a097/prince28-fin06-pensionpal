"""add BGE pgvector HNSW search projection

Revision ID: e13b9a2c6d40
Revises: d12e8f4a91b6
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision: str = "e13b9a2c6d40"  # pragma: allowlist secret (Alembic revision ID)
down_revision: str | Sequence[str] | None = "d12e8f4a91b6"  # pragma: allowlist secret (Alembic revision ID)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bge_search_vectors",
        sa.Column("chunk_id", sa.Integer(), nullable=False),
        sa.Column("document_id", sa.Integer(), nullable=False),
        sa.Column("embedding", Vector(384), nullable=False),
        sa.Column(
            "indexed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["chunk_id"],
            ["chunks.id"],
            name=op.f("fk_bge_search_vectors_chunk_id_chunks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name=op.f("fk_bge_search_vectors_document_id_documents"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("chunk_id", name=op.f("pk_bge_search_vectors")),
    )
    op.create_index(
        "ix_bge_search_vectors_embedding_hnsw",
        "bge_search_vectors",
        ["embedding"],
        unique=False,
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
        postgresql_with={"m": 16, "ef_construction": 64},
    )
    op.create_index(
        "ix_bge_search_vectors_document_id",
        "bge_search_vectors",
        ["document_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_bge_search_vectors_document_id",
        table_name="bge_search_vectors",
    )
    op.drop_index(
        "ix_bge_search_vectors_embedding_hnsw",
        table_name="bge_search_vectors",
        postgresql_using="hnsw",
    )
    op.drop_table("bge_search_vectors")
