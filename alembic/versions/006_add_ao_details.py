"""Add ao_details table and source_type index for Appels d'Offres isolation

Revision ID: 006_add_ao_details
Revises: 005_add_email_dispatch_logs
Create Date: 2026-11-28 20:35:00

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '006_add_ao_details'
down_revision: Union[str, None] = '005_add_email_dispatch_logs'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = inspector.get_table_names()

    tenders_indexes = {idx['name'] for idx in inspector.get_indexes('tenders')} if 'tenders' in tables else set()
    if 'tenders' in tables and 'idx_tenders_source_type' not in tenders_indexes:
        op.create_index('idx_tenders_source_type', 'tenders', ['source_type'])

    if 'ao_details' not in tables:
        op.create_table(
            'ao_details',
            sa.Column('tender_id', sa.BigInteger(), sa.ForeignKey('tenders.portal_id', ondelete='CASCADE'), primary_key=True),
            sa.Column('ref_consultation', sa.BigInteger(), nullable=False),
            sa.Column('org_acronyme', sa.String(length=64), server_default='', nullable=False),
            sa.Column('procedure_type', sa.String(length=32), server_default='AOO', nullable=False),
            sa.Column('attribution_mode', sa.String(length=32), server_default='Moins-disant', nullable=False),
            sa.Column('estimation_mad', sa.Numeric(15, 2), nullable=True),
            sa.Column('caution_provisoire_mad', sa.Numeric(15, 2), nullable=True),
            sa.Column('lots', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column('visite_obligatoire', sa.Boolean(), server_default='false', nullable=False),
            sa.Column('visite_date', sa.String(length=64), nullable=True),
            sa.Column('references_requises', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column('dce_url', sa.Text(), nullable=True),
            sa.Column('portal_detail_url', sa.Text(), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('NOW()'), nullable=False),
        )
        op.create_index('idx_ao_details_ref_consultation', 'ao_details', ['ref_consultation'])


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = inspector.get_table_names()
    if 'ao_details' in tables:
        op.drop_index('idx_ao_details_ref_consultation', table_name='ao_details')
        op.drop_table('ao_details')
    tenders_indexes = {idx['name'] for idx in inspector.get_indexes('tenders')} if 'tenders' in tables else set()
    if 'idx_tenders_source_type' in tenders_indexes:
        op.drop_index('idx_tenders_source_type', table_name='tenders')
