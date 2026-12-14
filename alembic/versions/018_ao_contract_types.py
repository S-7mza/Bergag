"""Add Decree 2-22-431 AO contract type classification columns to ao_details

Revision ID: 018_ao_contract_types
Revises: 017_radar_performance_indexes
Create Date: 2026-12-14 12:40:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "018_ao_contract_types"
down_revision: Union[str, None] = "017_radar_performance_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _col_names(inspector, table: str) -> set[str]:
    return {c["name"] for c in inspector.get_columns(table)}


def _idx_names(inspector, table: str) -> set[str]:
    return {i["name"] for i in inspector.get_indexes(table)}


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = set(inspector.get_table_names())
    if "ao_details" not in tables:
        return

    cols = _col_names(inspector, "ao_details")
    if "procedure_label" not in cols:
        op.add_column("ao_details", sa.Column("procedure_label", sa.Text(), nullable=True))
    if "mode_passation_raw" not in cols:
        op.add_column("ao_details", sa.Column("mode_passation_raw", sa.Text(), nullable=True))
    if "contract_form" not in cols:
        op.add_column(
            "ao_details",
            sa.Column("contract_form", sa.String(32), server_default="non_determine", nullable=False),
        )
    if "is_alloti" not in cols:
        op.add_column("ao_details", sa.Column("is_alloti", sa.Boolean(), nullable=True))
    if "lots_count" not in cols:
        op.add_column(
            "ao_details",
            sa.Column("lots_count", sa.Integer(), server_default="0", nullable=False),
        )
    if "is_offre_spontanee" not in cols:
        op.add_column(
            "ao_details",
            sa.Column("is_offre_spontanee", sa.Boolean(), server_default="false", nullable=False),
        )
    if "ao_type_tags" not in cols:
        op.add_column(
            "ao_details",
            sa.Column("ao_type_tags", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        )
    if "ao_type_meta" not in cols:
        op.add_column(
            "ao_details",
            sa.Column("ao_type_meta", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        )

    idxs = _idx_names(inspector, "ao_details")
    if "idx_ao_details_procedure_type" not in idxs:
        op.create_index("idx_ao_details_procedure_type", "ao_details", ["procedure_type"])
    if "idx_ao_details_contract_form" not in idxs:
        op.create_index("idx_ao_details_contract_form", "ao_details", ["contract_form"])
    if "idx_ao_details_is_alloti" not in idxs:
        op.create_index("idx_ao_details_is_alloti", "ao_details", ["is_alloti"])
    if "idx_ao_details_is_offre_spontanee" not in idxs:
        op.create_index("idx_ao_details_is_offre_spontanee", "ao_details", ["is_offre_spontanee"])

    if conn.dialect.name == "postgresql":
        try:
            with conn.begin_nested():
                op.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ao_details_ao_type_tags_gin "
                    "ON ao_details USING gin (ao_type_tags)"
                )
        except Exception:
            pass


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if "ao_details" not in inspector.get_table_names():
        return

    if conn.dialect.name == "postgresql":
        try:
            with conn.begin_nested():
                op.execute("DROP INDEX IF EXISTS idx_ao_details_ao_type_tags_gin")
        except Exception:
            pass

    idxs = _idx_names(inspector, "ao_details")
    for idx_name in (
        "idx_ao_details_is_offre_spontanee",
        "idx_ao_details_is_alloti",
        "idx_ao_details_contract_form",
        "idx_ao_details_procedure_type",
    ):
        if idx_name in idxs:
            op.drop_index(idx_name, table_name="ao_details")

    cols = _col_names(inspector, "ao_details")
    for col_name in (
        "ao_type_meta",
        "ao_type_tags",
        "is_offre_spontanee",
        "lots_count",
        "is_alloti",
        "contract_form",
        "mode_passation_raw",
        "procedure_label",
    ):
        if col_name in cols:
            op.drop_column("ao_details", col_name)
