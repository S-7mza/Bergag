-- Idempotent materialized view powering unified Home search ("Acheteurs et entreprises · tous secteurs").
-- Uses translate() instead of unaccent extension (not installed on prod).
-- Refreshed CONCURRENTLY after scrape/ingestion in src/workers/tasks.py.

DROP MATERIALIZED VIEW IF EXISTS mv_entity_search_index;

CREATE MATERIALIZED VIEW mv_entity_search_index AS
WITH buyer_active AS (
    SELECT buyer_id, COUNT(*)::int AS active_offers
    FROM tenders
    WHERE status = 'active'
      AND deadline_at > NOW()
      AND buyer_id IS NOT NULL
    GROUP BY buyer_id
),
buyer_awards AS (
    SELECT
        LOWER(BTRIM(buyer_name_raw)) AS bn_norm,
        COUNT(*)::int AS past_publications,
        COALESCE(SUM(amount_ttc), 0)::numeric(18,2) AS total_spent_mad
    FROM awards
    WHERE status = 'Attribué'
      AND buyer_name_raw IS NOT NULL
      AND LENGTH(BTRIM(buyer_name_raw)) > 0
    GROUP BY LOWER(BTRIM(buyer_name_raw))
),
buyers_part AS (
    SELECT
        ('buyer:' || b.id::text) AS entity_key,
        'buyer'::text AS entity_type,
        b.id::text AS entity_id,
        b.official_name AS display_name,
        TRANSLATE(
            REPLACE(REPLACE(LOWER(BTRIM(b.official_name)), 'œ', 'oe'), 'æ', 'ae'),
            'àáâãäåçèéêëìíîïñòóôõöùúûüýÿ’ʼ`',
            'aaaaaaceeeeiiiinooooouuuuyy''' || '''' || ''''
        ) AS norm_name,
        COALESCE(ba.active_offers, 0)::int AS active_offers,
        COALESCE(baw.past_publications, 0)::int AS past_publications,
        0::int AS total_wins,
        COALESCE(baw.total_spent_mad, 0)::numeric(18,2) AS total_awarded_mad
    FROM buyers b
    LEFT JOIN buyer_active ba ON ba.buyer_id = b.id
    LEFT JOIN buyer_awards baw ON baw.bn_norm = LOWER(BTRIM(b.official_name))
    WHERE b.official_name IS NOT NULL
      AND LENGTH(BTRIM(b.official_name)) > 0
),
companies_part AS (
    SELECT
        ('company:' || gkey) AS entity_key,
        'company'::text AS entity_type,
        NULL::text AS entity_id,
        display_name,
        TRANSLATE(
            REPLACE(REPLACE(LOWER(BTRIM(display_name)), 'œ', 'oe'), 'æ', 'ae'),
            'àáâãäåçèéêëìíîïñòóôõöùúûüýÿ’ʼ`',
            'aaaaaaceeeeiiiinooooouuuuyy''' || '''' || ''''
        ) AS norm_name,
        0::int AS active_offers,
        0::int AS past_publications,
        total_wins,
        total_awarded_mad
    FROM (
        SELECT
            COALESCE(NULLIF(winner_key, ''), winner_name) AS gkey,
            MAX(winner_name) AS display_name,
            COUNT(*)::int AS total_wins,
            COALESCE(SUM(amount_ttc), 0)::numeric(18,2) AS total_awarded_mad
        FROM awards
        WHERE status = 'Attribué'
          AND winner_name IS NOT NULL
          AND LENGTH(BTRIM(winner_name)) > 0
          AND LOWER(BTRIM(winner_name)) NOT IN (
              'infructueux', '-', 'none', 'non précisé', 'non precise',
              'attribué (voir avis ao)', 'attribue (voir avis ao)', 'attribué'
          )
          AND LOWER(winner_name) NOT LIKE '%voir avis%'
        GROUP BY COALESCE(NULLIF(winner_key, ''), winner_name)
    ) c
)
SELECT * FROM buyers_part
UNION ALL
SELECT * FROM companies_part;

CREATE UNIQUE INDEX uq_mv_entity_search_key ON mv_entity_search_index (entity_key);
CREATE INDEX idx_mv_entity_search_norm_trgm ON mv_entity_search_index USING gin (norm_name gin_trgm_ops);
CREATE INDEX idx_mv_entity_search_type_norm ON mv_entity_search_index (entity_type, norm_name text_pattern_ops);
