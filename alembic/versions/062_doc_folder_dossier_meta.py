"""Add nullable dossier_meta JSONB column to doc_folders for AO/BDC & historical dossiers.

Revision ID: 062_doc_folder_dossier_meta
Revises: 061_rls_workspace_and_actions
Create Date: 2027-01-02 19:20:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "062_doc_folder_dossier_meta"
down_revision: Union[str, None] = "061_rls_workspace_and_actions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("doc_folders")}
    if "dossier_meta" not in cols:
        col_type = postgresql.JSONB(astext_type=sa.Text()) if bind.dialect.name == "postgresql" else sa.JSON()
        op.add_column("doc_folders", sa.Column("dossier_meta", col_type, nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("doc_folders")}
    if "dossier_meta" in cols:
        op.drop_column("doc_folders", "dossier_meta")
