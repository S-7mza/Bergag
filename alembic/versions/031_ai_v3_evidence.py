"""Add v3 schema_version/stage_metrics to ai_analysis_runs and offer_evidence_documents table.

Revision ID: 031_ai_v3_evidence
Revises: 030_ai_auto_analysis
Create Date: 2026-12-20
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision: str = "031_ai_v3_evidence"
down_revision: Union[str, None] = "030_ai_auto_analysis"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    uuid_type = UUID(as_uuid=True) if is_pg else sa.String(36)
    json_type = sa.dialects.postgresql.JSONB() if is_pg else sa.JSON()

    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "ai_analysis_runs" in tables:
        cols = {c["name"] for c in inspector.get_columns("ai_analysis_runs")}
        if "schema_version" not in cols:
            op.add_column(
                "ai_analysis_runs",
                sa.Column("schema_version", sa.String(length=8), nullable=False, server_default="v2"),
            )
        if "stage_metrics" not in cols:
            op.add_column(
                "ai_analysis_runs",
                sa.Column("stage_metrics", json_type, nullable=True),
            )

    if "offer_evidence_documents" not in tables:
        op.create_table(
            "offer_evidence_documents",
            sa.Column("id", uuid_type, primary_key=True),
            sa.Column(
                "tenant_id",
                uuid_type,
                sa.ForeignKey("tenants.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("portal_id", sa.BigInteger(), nullable=False),
            sa.Column("document_id", sa.String(length=64), nullable=False),
            sa.Column("document_name", sa.String(length=255), nullable=False),
            sa.Column("category", sa.String(length=48), nullable=False, server_default="submission"),
            sa.Column("requirement_status", sa.String(length=32), nullable=False, server_default="UNKNOWN"),
            sa.Column("evidence_status", sa.String(length=32), nullable=False, server_default="NOT_PROVIDED"),
            sa.Column("issuer", sa.String(length=255), nullable=True),
            sa.Column("ref_number", sa.String(length=128), nullable=True),
            sa.Column("issued_at", sa.String(length=32), nullable=True),
            sa.Column("expires_at", sa.String(length=32), nullable=True),
            sa.Column("file_path", sa.String(length=512), nullable=True),
            sa.Column("verified_by_email", sa.String(length=255), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint(
                "tenant_id",
                "portal_id",
                "document_id",
                name="uq_offer_evidence_tenant_portal_doc",
            ),
        )
        op.create_index("ix_offer_evidence_documents_tenant_id", "offer_evidence_documents", ["tenant_id"])
        op.create_index("ix_offer_evidence_documents_portal_id", "offer_evidence_documents", ["portal_id"])
        op.create_index(
            "idx_offer_evidence_tenant_portal",
            "offer_evidence_documents",
            ["tenant_id", "portal_id"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "offer_evidence_documents" in tables:
        op.drop_table("offer_evidence_documents")

    if "ai_analysis_runs" in tables:
        cols = {c["name"] for c in inspector.get_columns("ai_analysis_runs")}
        if "stage_metrics" in cols:
            op.drop_column("ai_analysis_runs", "stage_metrics")
        if "schema_version" in cols:
            op.drop_column("ai_analysis_runs", "schema_version")
