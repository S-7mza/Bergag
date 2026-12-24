"""Add ao_award_lots child table and update mv_entity_search_index for per-lot winners.

Revision ID: 041_ao_award_lots
Revises: 040_ao_jal_extractions
Create Date: 2026-12-24
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "041_ao_award_lots"
down_revision: Union[str, None] = "040_ao_jal_extractions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_MV_OLD_SQL = """
CREATE MATERIALIZED VIEW mv_entity_search_index AS
 WITH buyer_active AS (
         SELECT tenders.buyer_id,
            count(*)::integer AS active_offers
           FROM tenders
          WHERE tenders.status::text = 'active'::text AND tenders.deadline_at > now() AND tenders.buyer_id IS NOT NULL
          GROUP BY tenders.buyer_id
        ), buyer_awards AS (
         SELECT lower(btrim(awards.buyer_name_raw)) AS bn_norm,
            count(*)::integer AS past_publications,
            COALESCE(sum(awards.amount_ttc), 0::numeric)::numeric(18,2) AS total_spent_mad
           FROM awards
          WHERE awards.status::text = 'Attribué'::text AND awards.buyer_name_raw IS NOT NULL AND length(btrim(awards.buyer_name_raw)) > 0
          GROUP BY (lower(btrim(awards.buyer_name_raw)))
        ), buyers_part AS (
         SELECT 'buyer:'::text || b.id::text AS entity_key,
            'buyer'::text AS entity_type,
            b.id::text AS entity_id,
            b.official_name AS display_name,
            translate(replace(replace(lower(btrim(b.official_name)), 'œ'::text, 'oe'::text), 'æ'::text, 'ae'::text), 'àáâãäåçèéêëìíîïñòóôõöùúûüýÿ’ʼ`'::text, ('aaaaaaceeeeiiiinooooouuuuyy'''::text || ''''::text) || ''''::text) AS norm_name,
            COALESCE(ba.active_offers, 0) AS active_offers,
            COALESCE(baw.past_publications, 0) AS past_publications,
            0 AS total_wins,
            COALESCE(baw.total_spent_mad, 0::numeric)::numeric(18,2) AS total_awarded_mad
           FROM buyers b
             LEFT JOIN buyer_active ba ON ba.buyer_id = b.id
             LEFT JOIN buyer_awards baw ON baw.bn_norm = lower(btrim(b.official_name))
          WHERE b.official_name IS NOT NULL AND length(btrim(b.official_name)) > 0
        ), companies_part AS (
         SELECT 'company:'::text || c.gkey AS entity_key,
            'company'::text AS entity_type,
            NULL::text AS entity_id,
            c.display_name,
            translate(replace(replace(lower(btrim(c.display_name)), 'œ'::text, 'oe'::text), 'æ'::text, 'ae'::text), 'àáâãäåçèéêëìíîïñòóôõöùúûüýÿ’ʼ`'::text, ('aaaaaaceeeeiiiinooooouuuuyy'''::text || ''''::text) || ''''::text) AS norm_name,
            0 AS active_offers,
            0 AS past_publications,
            c.total_wins,
            c.total_awarded_mad
           FROM ( SELECT COALESCE(NULLIF(awards.winner_key::text, ''::text), awards.winner_name) AS gkey,
                    max(awards.winner_name) AS display_name,
                    count(*)::integer AS total_wins,
                    COALESCE(sum(awards.amount_ttc), 0::numeric)::numeric(18,2) AS total_awarded_mad
                   FROM awards
                  WHERE awards.status::text = 'Attribué'::text AND awards.winner_name IS NOT NULL AND length(btrim(awards.winner_name)) > 0 AND (lower(btrim(awards.winner_name)) <> ALL (ARRAY['infructueux'::text, '-'::text, 'none'::text, 'non précisé'::text, 'non precise'::text, 'attribué (voir avis ao)'::text, 'attribue (voir avis ao)'::text, 'attribué'::text])) AND lower(awards.winner_name) !~~ '%voir avis%'::text
                  GROUP BY (COALESCE(NULLIF(awards.winner_key::text, ''::text), awards.winner_name))) c
        )
 SELECT * FROM buyers_part
UNION ALL
 SELECT * FROM companies_part;
"""

_MV_NEW_SQL = """
CREATE MATERIALIZED VIEW mv_entity_search_index AS
 WITH buyer_active AS (
         SELECT tenders.buyer_id,
            count(*)::integer AS active_offers
           FROM tenders
          WHERE tenders.status::text = 'active'::text AND tenders.deadline_at > now() AND tenders.buyer_id IS NOT NULL
          GROUP BY tenders.buyer_id
        ), buyer_awards AS (
         SELECT lower(btrim(awards.buyer_name_raw)) AS bn_norm,
            count(*)::integer AS past_publications,
            COALESCE(sum(awards.amount_ttc), 0::numeric)::numeric(18,2) AS total_spent_mad
           FROM awards
          WHERE awards.status::text = 'Attribué'::text AND awards.buyer_name_raw IS NOT NULL AND length(btrim(awards.buyer_name_raw)) > 0
          GROUP BY (lower(btrim(awards.buyer_name_raw)))
        ), buyers_part AS (
         SELECT 'buyer:'::text || b.id::text AS entity_key,
            'buyer'::text AS entity_type,
            b.id::text AS entity_id,
            b.official_name AS display_name,
            translate(replace(replace(lower(btrim(b.official_name)), 'œ'::text, 'oe'::text), 'æ'::text, 'ae'::text), 'àáâãäåçèéêëìíîïñòóôõöùúûüýÿ’ʼ`'::text, ('aaaaaaceeeeiiiinooooouuuuyy'''::text || ''''::text) || ''''::text) AS norm_name,
            COALESCE(ba.active_offers, 0) AS active_offers,
            COALESCE(baw.past_publications, 0) AS past_publications,
            0 AS total_wins,
            COALESCE(baw.total_spent_mad, 0::numeric)::numeric(18,2) AS total_awarded_mad
           FROM buyers b
             LEFT JOIN buyer_active ba ON ba.buyer_id = b.id
             LEFT JOIN buyer_awards baw ON baw.bn_norm = lower(btrim(b.official_name))
          WHERE b.official_name IS NOT NULL AND length(btrim(b.official_name)) > 0
        ), company_attr_rows AS (
         SELECT COALESCE(NULLIF(a.winner_key::text, ''::text), a.winner_name) AS gkey,
            a.winner_name AS display_name,
            COALESCE(a.amount_ttc, 0::numeric)::numeric(18,2) AS amount_mad
           FROM awards a
          WHERE a.status::text = 'Attribué'::text
            AND a.winner_name IS NOT NULL
            AND length(btrim(a.winner_name)) > 0
            AND (lower(btrim(a.winner_name)) <> ALL (ARRAY['infructueux'::text, '-'::text, 'none'::text, 'non précisé'::text, 'non precise'::text, 'attribué (voir avis ao)'::text, 'attribue (voir avis ao)'::text, 'infructueux (voir avis ao)'::text, 'attribué'::text]))
            AND lower(a.winner_name) !~~ '%voir avis%'::text
            AND NOT EXISTS (
                SELECT 1 FROM ao_award_lots l
                WHERE l.award_id = a.id AND l.lot_status = 'attribue'
            )
         UNION ALL
         SELECT COALESCE(NULLIF(l.winner_key::text, ''::text), l.winner_name) AS gkey,
            l.winner_name AS display_name,
            CASE WHEN l.tax_basis = 'ht' THEN 0::numeric(18,2) ELSE COALESCE(l.amount_mad, 0::numeric)::numeric(18,2) END AS amount_mad
           FROM ao_award_lots l
           JOIN awards a ON a.id = l.award_id
          WHERE a.status::text = 'Attribué'::text
            AND l.lot_status = 'attribue'
            AND l.winner_name IS NOT NULL
            AND length(btrim(l.winner_name)) > 0
            AND lower(l.winner_name) !~~ '%voir avis%'::text
        ), companies_part AS (
         SELECT 'company:'::text || c.gkey AS entity_key,
            'company'::text AS entity_type,
            NULL::text AS entity_id,
            c.display_name,
            translate(replace(replace(lower(btrim(c.display_name)), 'œ'::text, 'oe'::text), 'æ'::text, 'ae'::text), 'àáâãäåçèéêëìíîïñòóôõöùúûüýÿ’ʼ`'::text, ('aaaaaaceeeeiiiinooooouuuuyy'''::text || ''''::text) || ''''::text) AS norm_name,
            0 AS active_offers,
            0 AS past_publications,
            c.total_wins,
            c.total_awarded_mad
           FROM ( SELECT car.gkey,
                    max(car.display_name) AS display_name,
                    count(*)::integer AS total_wins,
                    COALESCE(sum(car.amount_mad), 0::numeric)::numeric(18,2) AS total_awarded_mad
                   FROM company_attr_rows car
                  GROUP BY car.gkey) c
        )
 SELECT * FROM buyers_part
UNION ALL
 SELECT * FROM companies_part;
"""


def _recreate_mv(sql: str) -> None:
    op.execute("DROP MATERIALIZED VIEW IF EXISTS mv_entity_search_index")
    op.execute(sql)
    op.execute("CREATE UNIQUE INDEX uq_mv_entity_search_key ON mv_entity_search_index (entity_key)")
    op.execute("CREATE INDEX idx_mv_entity_search_norm_trgm ON mv_entity_search_index USING gin (norm_name gin_trgm_ops)")
    op.execute("CREATE INDEX idx_mv_entity_search_type_norm ON mv_entity_search_index (entity_type, norm_name text_pattern_ops)")


def upgrade() -> None:
    op.create_table(
        "ao_award_lots",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("award_id", UUID(as_uuid=True), sa.ForeignKey("awards.id", ondelete="CASCADE"), nullable=False),
        sa.Column("tender_id", sa.BigInteger(), sa.ForeignKey("tenders.portal_id", ondelete="CASCADE"), nullable=False),
        sa.Column("jal_extraction_id", UUID(as_uuid=True), sa.ForeignKey("ao_jal_extractions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("lot_no", sa.Integer(), nullable=True),
        sa.Column("lot_title", sa.Text(), nullable=True),
        sa.Column("lot_status", sa.String(length=24), nullable=False, server_default="attribue"),
        sa.Column("winner_name", sa.Text(), nullable=True),
        sa.Column("winner_key", sa.String(length=255), nullable=True),
        sa.Column("is_groupement", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("groupement_members", JSONB(), nullable=True),
        sa.Column("amount_mad", sa.Numeric(15, 2), nullable=True),
        sa.Column("tax_basis", sa.String(length=16), nullable=False, server_default="unknown"),
        sa.Column("award_date", sa.Date(), nullable=True),
        sa.Column("source_url", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_ao_award_lots_award_id", "ao_award_lots", ["award_id"])
    op.create_index("idx_ao_award_lots_tender_lot", "ao_award_lots", ["tender_id", "lot_no"])
    op.create_index("idx_ao_award_lots_winner_key", "ao_award_lots", ["winner_key"])
    op.create_index("idx_ao_award_lots_status_tax", "ao_award_lots", ["lot_status", "tax_basis"])
    op.execute("CREATE INDEX idx_ao_award_lots_winner_trgm ON ao_award_lots USING gin (winner_name gin_trgm_ops)")
    op.execute("CREATE INDEX idx_ao_award_lots_title_trgm ON ao_award_lots USING gin (lot_title gin_trgm_ops)")
    _recreate_mv(_MV_NEW_SQL)


def downgrade() -> None:
    _recreate_mv(_MV_OLD_SQL)
    op.execute("DROP INDEX IF EXISTS idx_ao_award_lots_title_trgm")
    op.execute("DROP INDEX IF EXISTS idx_ao_award_lots_winner_trgm")
    op.drop_index("idx_ao_award_lots_status_tax", table_name="ao_award_lots")
    op.drop_index("idx_ao_award_lots_winner_key", table_name="ao_award_lots")
    op.drop_index("idx_ao_award_lots_tender_lot", table_name="ao_award_lots")
    op.drop_index("idx_ao_award_lots_award_id", table_name="ao_award_lots")
    op.drop_table("ao_award_lots")
