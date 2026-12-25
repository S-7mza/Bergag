"""Add optional document_type_code, offset_days, and last_deadline_at to dossier_reminders.

Supports relative reminders (e.g., 14 days before AO deadline), automatic shift on
prorogation (deadline extension), and linking to a Documents Hub document type.
"""

from alembic import op
import sqlalchemy as sa


revision = "045_dossier_reminders_doc_offset"
down_revision = "044_company_documents_hub"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("dossier_reminders", sa.Column("document_type_code", sa.String(length=96), nullable=True))
    op.add_column("dossier_reminders", sa.Column("offset_days", sa.Integer(), nullable=True))
    op.add_column("dossier_reminders", sa.Column("last_deadline_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("dossier_reminders", "last_deadline_at")
    op.drop_column("dossier_reminders", "offset_days")
    op.drop_column("dossier_reminders", "document_type_code")
