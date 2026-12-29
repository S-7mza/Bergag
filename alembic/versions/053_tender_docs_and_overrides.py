"""Create minimal RLS-protected `tender_documents` and `analysis_override_events` tables.

Blueprint v3 — Phase C (C-3):
- `tender_documents`: 100% ZIP/archive member inventory with parse status, hashes,
  versioning (`supersedes_id`), and sheet/page provenance.
- `analysis_override_events`: immutable audit log for human quote/fact overrides and approvals.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "053_tender_docs_and_overrides"
down_revision = "052_ao_run_safety_status"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.create_table(
        "tender_documents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("portal_id", sa.BigInteger(), nullable=False),
        sa.Column("archive_path", sa.String(length=512), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("mime_detected", sa.String(length=128), nullable=True),
        sa.Column("doc_type", sa.String(length=48), nullable=True),
        sa.Column("language", sa.String(length=16), nullable=True),
        sa.Column("version_label", sa.String(length=64), nullable=True),
        sa.Column("supersedes_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("parse_status", sa.String(length=32), nullable=False, server_default="INVENTORIED"),
        sa.Column("pages_or_sheets_json", _JSON, nullable=True),
        sa.Column("warnings_json", _JSON, nullable=True),
        sa.Column("indexed_span_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("tenant_id", "portal_id", "archive_path", "sha256", name="uq_tender_docs_tenant_portal_path_sha"),
    )
    op.create_index("idx_tender_docs_tenant_portal", "tender_documents", ["tenant_id", "portal_id"])

    op.create_table(
        "analysis_override_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("portal_id", sa.BigInteger(), nullable=False),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("field_key", sa.String(length=128), nullable=False),
        sa.Column("old_value_json", _JSON, nullable=True),
        sa.Column("new_value_json", _JSON, nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("evidence_ref", sa.String(length=512), nullable=True),
        sa.Column("actor_email", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_analysis_overrides_tenant_portal", "analysis_override_events", ["tenant_id", "portal_id"])

    # Force tenant isolation RLS matching `dce_chunks` / `ai_analysis_runs`
    for tbl in ("tender_documents", "analysis_override_events"):
        op.execute(sa.text(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY"))
        op.execute(
            sa.text(
                f"""
                CREATE POLICY tenant_isolation_{tbl} ON {tbl}
                USING (
                    current_setting('app.is_platform_admin', true) = 'true'
                    OR tenant_id::text = current_setting('app.tenant_id', true)
                    OR tenant_id::text = NULLIF(current_setting('app.current_tenant_id', true), '')
                )
                WITH CHECK (
                    current_setting('app.is_platform_admin', true) = 'true'
                    OR tenant_id::text = current_setting('app.tenant_id', true)
                    OR tenant_id::text = NULLIF(current_setting('app.current_tenant_id', true), '')
                )
                """
            )
        )


def downgrade() -> None:
    op.drop_table("analysis_override_events")
    op.drop_table("tender_documents")
