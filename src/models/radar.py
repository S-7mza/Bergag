import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import Boolean, DateTime, Float, Index, Integer, JSON, SmallInteger, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base

JSONType = JSON().with_variant(JSONB, "postgresql")


class RadarNicheStat(Base):
    """Precomputed profile-independent Radar niche statistics refreshed post-ingestion."""

    __tablename__ = "radar_niche_stats"
    __table_args__ = (
        UniqueConstraint("source_type", "window_months", "level", "niche_id", name="uq_radar_niche_stats_key"),
        Index("idx_radar_niche_stats_lookup", "source_type", "window_months", "level"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False)  # 'bdc' | 'ao'
    window_months: Mapped[int] = mapped_column(Integer, nullable=False)  # 6 | 12 | 24
    level: Mapped[str] = mapped_column(String(24), nullable=False)  # 'sector' | 'category' | 'region'
    niche_id: Mapped[str] = mapped_column(String(128), nullable=False)
    niche_label: Mapped[str] = mapped_column(String(255), nullable=False)

    n_awards: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    v_mad: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    excluded_amount_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    p25_mad: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    p50_mad: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    p75_mad: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    p995_cap_mad: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    q50: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    q_mean: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    quotes_known_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    v_prev: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    n_prev: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    growth_v: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    growth_n: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    momentum: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    hhi: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    cr3: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    cr10: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    n_winners: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    captive_share: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    active_buyers: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    repeat_buyer_rate: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    top10_buyer_share: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    regularity: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    timing_state: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    payload_json: Mapped[Any] = mapped_column(JSONType, nullable=False, default=dict)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class RadarOppAwardFact(Base):
    """Compact pre-classified, deduplicated award fact table for fast SQL-backed Radar Opportunities.

    Eliminates 37-60 MB Redis `opp_ds` blobs and full-table `awards JOIN tenders JOIN buyers` scans
    on cold cache rebuilds. Profile lexical matches are pre-tagged in `matched_profiles` so
    `title_raw` / `prestation_type` are only stored for unclassified cluster labels.
    """

    __tablename__ = "radar_opp_award_facts"
    __table_args__ = (
        Index("idx_radar_opp_facts_src_ts", "source_type", "published_ts"),
        Index("idx_radar_opp_facts_src_yr_mo", "source_type", "year", "month"),
        Index("idx_radar_opp_facts_src_seg", "source_type", "segment_id"),
        Index("idx_radar_opp_facts_src_sec", "source_type", "sector_id"),
        Index("idx_radar_opp_facts_cat_ver", "source_type", "catalog_version"),
    )

    award_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    source_type: Mapped[str] = mapped_column(String(8), nullable=False)  # 'bdc' | 'ao'
    published_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    year: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    month: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    amount_ttc: Mapped[float] = mapped_column(Float, nullable=False)
    devis_received_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    buyer_key: Mapped[str] = mapped_column(String(180), nullable=False, default="")
    buyer_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    winner_key: Mapped[str] = mapped_column(String(180), nullable=False, default="")
    winner_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    region: Mapped[str] = mapped_column(String(96), nullable=False, default="")
    category_id: Mapped[Optional[str]] = mapped_column(String(96), nullable=True)
    sector_slug: Mapped[Optional[str]] = mapped_column(String(96), nullable=True)
    legal_nature_code: Mapped[Optional[str]] = mapped_column(String(96), nullable=True)

    sector_id: Mapped[str] = mapped_column(String(96), nullable=False)
    sector_label: Mapped[str] = mapped_column(String(180), nullable=False)
    sector_unclassified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    segment_id: Mapped[str] = mapped_column(String(128), nullable=False)
    segment_label: Mapped[str] = mapped_column(String(255), nullable=False)
    segment_unclassified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Populated ONLY when sector_unclassified OR segment_unclassified (for cluster naming).
    unclassified_title: Mapped[Optional[str]] = mapped_column(String(180), nullable=True)
    # Precomputed list of profile_ids matching Stage 2 LexicalMatcher on (title_raw + prestation_type).
    matched_profiles: Mapped[Any] = mapped_column(JSONType, nullable=False, default=list)

    catalog_version: Mapped[str] = mapped_column(String(32), nullable=False)
    refreshed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
