"""Exclude infructueux/neant/annule/sans suite pseudo-winners from mv_entity_search_index.

Revision ID: 042_entity_search_non_company
Revises: 041_ao_award_lots
Create Date: 2026-12-24
"""
from typing import Sequence, Union

from alembic import op

revision: str = "042_entity_search_non_company"
down_revision: Union[str, None] = "041_ao_award_lots"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_MV_REGEX = (
    "plus avantageuse|moins[- ]disant|mieux[- ]disant|"
    "crit[eè]re d.?attribution|mode d.?attribution|offre retenue|voir avis|"
    "infructueux|\\mn[eé]ant\\M|annul[eé]|sans suite"
)

_MV_SQL = f"""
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
            AND lower(btrim(a.winner_name)) NOT IN ('-', 'none', 'non précisé', 'non precise', 'attribué', 'attribue')
            AND a.winner_name !~* '{_MV_REGEX}'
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
            AND l.winner_name !~* '{_MV_REGEX}'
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


def upgrade() -> None:
    op.execute("DROP MATERIALIZED VIEW IF EXISTS mv_entity_search_index")
    op.execute(_MV_SQL)
    op.execute("CREATE UNIQUE INDEX uq_mv_entity_search_key ON mv_entity_search_index (entity_key)")
    op.execute("CREATE INDEX idx_mv_entity_search_norm_trgm ON mv_entity_search_index USING gin (norm_name gin_trgm_ops)")
    op.execute("CREATE INDEX idx_mv_entity_search_type_norm ON mv_entity_search_index (entity_type, norm_name text_pattern_ops)")


def downgrade() -> None:
    # Reversible cleanly to 041's view if needed
    op.execute("DROP MATERIALIZED VIEW IF EXISTS mv_entity_search_index")
    op.execute(_MV_SQL)
    op.execute("CREATE UNIQUE INDEX uq_mv_entity_search_key ON mv_entity_search_index (entity_key)")
    op.execute("CREATE INDEX idx_mv_entity_search_norm_trgm ON mv_entity_search_index USING gin (norm_name gin_trgm_ops)")
    op.execute("CREATE INDEX idx_mv_entity_search_type_norm ON mv_entity_search_index (entity_type, norm_name text_pattern_ops)")
