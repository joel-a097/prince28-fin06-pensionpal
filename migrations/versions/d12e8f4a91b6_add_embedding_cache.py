"""add model-aware embedding cache

Revision ID: d12e8f4a91b6
Revises: b67d4e2a91c0
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d12e8f4a91b6"  # pragma: allowlist secret (Alembic revision ID)
down_revision: str | Sequence[str] | None = "b67d4e2a91c0"  # pragma: allowlist secret (Alembic revision ID)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "embedding_cache",
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=120), nullable=False),
        sa.Column("dims", sa.Integer(), nullable=False),
        sa.Column("vector", postgresql.ARRAY(sa.REAL()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("dims > 0", name="dims_positive"),
        sa.CheckConstraint(
            "cardinality(vector) = dims",
            name="vector_matches_dims",
        ),
        sa.PrimaryKeyConstraint(
            "sha256", "model", "dims", name=op.f("pk_embedding_cache")
        ),
    )


def downgrade() -> None:
    op.drop_table("embedding_cache")
