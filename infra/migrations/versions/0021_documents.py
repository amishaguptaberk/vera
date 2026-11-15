"""Stored documents: the original's storage key on its attachment, extraction runs, and the
passage index (full-text search plus a stored embedding) that specialists retrieve from.

Extraction and indexing never write an evidence version, so they never change the evidence
snapshot or an approval's authority. Passages point at the exact (record, version) they were
extracted from.

Revision ID: 0021
Revises: 0020
"""

from alembic import op

revision = "0021"
down_revision = "0020"


def upgrade() -> None:
    op.execute(
        """
        alter table attachments add column storage_key text;
        alter table attachments add column document_type text;

        create table document_extractions (
            id bigserial primary key,
            attachment_id bigint not null references attachments(id),
            case_id text not null references cases(id),
            record_id text not null,
            record_version integer not null,
            parser_version text not null,
            status text not null check (status in ('queued', 'running', 'succeeded', 'failed')),
            method text,
            page_count integer,
            passage_count integer,
            error text,
            attempts integer not null default 0,
            queued_at timestamptz not null,
            started_at timestamptz,
            finished_at timestamptz,
            extraction_ms integer,
            indexing_ms integer,
            unique (attachment_id, parser_version),
            foreign key (record_id, record_version)
                references evidence_versions(record_id, version)
        );

        create table document_passages (
            id text primary key,
            extraction_id bigint not null references document_extractions(id),
            attachment_id bigint not null references attachments(id),
            case_id text not null references cases(id),
            record_id text not null,
            record_version integer not null,
            page integer not null,
            passage_index integer not null,
            char_start integer not null,
            char_end integer not null,
            text text not null,
            content_hash text not null,
            method text not null,
            embedding real[] not null,
            embedder text not null,
            tsv tsvector generated always as (to_tsvector('english', text)) stored,
            foreign key (record_id, record_version)
                references evidence_versions(record_id, version)
        );
        create index document_passages_tsv on document_passages using gin (tsv);
        create index document_passages_scope
            on document_passages (case_id, record_id, record_version);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        drop table document_passages;
        drop table document_extractions;
        alter table attachments drop column document_type;
        alter table attachments drop column storage_key;
        """
    )
