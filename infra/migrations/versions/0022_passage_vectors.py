"""Passage embeddings as pgvector vectors, with an HNSW cosine index.

0021 stored embeddings as real[] and ranked them in Python. This moves the column to
vector(256), so similarity is computed by Postgres (`<=>`, cosine distance) next to the
full-text rank. Every embedder Vera ships produces 256 dimensions; the embedder that wrote each
row stays in `document_passages.embedder`, and search compares only rows written by the same
embedder as the query.

The extension must exist or be creatable: CI and docker-compose use the pgvector/pgvector:pg16
image (the migration user is superuser there); infra/dev-db.sh creates it as superuser.

Revision ID: 0022
Revises: 0021
"""

from alembic import op

revision = "0022"
down_revision = "0021"


def upgrade() -> None:
    op.execute(
        """
        create extension if not exists vector;
        alter table document_passages
            alter column embedding type vector(256) using embedding::vector(256);
        create index document_passages_embedding_hnsw
            on document_passages using hnsw (embedding vector_cosine_ops);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        drop index document_passages_embedding_hnsw;
        alter table document_passages
            alter column embedding type real[] using embedding::real[];
        """
    )
