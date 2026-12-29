from typing import Any, Literal
from pydantic import BaseModel, Field

class MacroFilters(BaseModel):
    categories: list[str] = Field(default_factory=list)
    category_weights: dict[str, float] = Field(default_factory=dict)
    prestation_types: list[str] = Field(default_factory=list)
    allowed_annexe4_codes: list[str] = Field(default_factory=list)
    excluded_annexe4_codes: list[str] = Field(default_factory=list)
    geographic_coverage: dict[str, Any] = Field(default_factory=dict)
    financial_bands: dict[str, float] = Field(default_factory=dict)
    minimum_deadline_hours: int = 24

class CatalogItem(BaseModel):
    id: str
    label: str
    weight: float = 1.0
    synonyms_fr: list[str] = Field(default_factory=list)
    synonyms_ar: list[str] = Field(default_factory=list)
    technical_keywords: list[str] = Field(default_factory=list)

class NegativeConstraints(BaseModel):
    keywords: list[str] = Field(default_factory=list)
    disallowed_buyer_types: list[str] = Field(default_factory=list)

class ScoringWeights(BaseModel):
    line_item_coverage: float = 0.40
    semantic_similarity: float = 0.30
    feasibility_proximity: float = 0.15
    commercial_attractiveness: float = 0.15
    # Unified Hybrid AI Scoring weights
    ai_engine_weight: float = 0.0          # Weight given to deep AI diagnostic engine (0.0 to 1.0)
    cascade_weight: float = 1.0            # Weight given to sector catalog cascade engine (0.0 to 1.0)
    enable_hardware_damping: bool = True   # Automatically mitigate score when heavy hardware dominates

class PricingDefaults(BaseModel):
    default_margin_pct: float = 25.0
    min_margin_pct: float = 10.0
    max_margin_pct: float = 55.0
    default_logistics_mad: float = 1500.0
    default_tva_rate: float = 20.0
    default_base_cost_ht: float = 25000.0
    # Configurable pre-sales Radar viability defaults (section 5 K14)
    viability_margin_pct: float = 15.0
    hours_per_bid: float = 2.0
    hourly_cost_mad: float = 250.0
    # 3D Specialist TJM & Wholesale Channel Overrides (per tenant / sector)
    tjm_utilization_rate: float = 0.78
    tjm_overhead_pct: float = 0.12
    internal_roles: list[str] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    role_rate_card_ht: dict[str, dict[str, float]] = Field(default_factory=dict)
    wholesale_discount_overrides: dict[str, float] = Field(default_factory=dict)


class RadarConfig(BaseModel):
    enabled: bool = True
    display_label: str | None = None
    short_label: str | None = None
    order: int = 100
    legacy_aliases: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    # Art. 91-style tiered signals (priority / strong / contextual)
    signals: dict[str, list[str]] = Field(default_factory=dict)
    # Titles containing any of these phrases are never classified in this sector.
    exclude_keywords: list[str] = Field(default_factory=list)
    title_exclusions: list[str] = Field(default_factory=list)
    line_item_exclusions: list[str] = Field(default_factory=list)
    negative_signals: list[str] = Field(default_factory=list)
    # Dominant procurement action priors (fourniture, installation, maintenance, travaux, service, etude)
    work_types: list[str] = Field(default_factory=list)
    # Unambiguous one-way Annexe 4 codes that boost/fallback to this commercial sector
    annexe4_codes: list[str] = Field(default_factory=list)
    use_catalog_phrases: bool = True
    # Minimum weighted signal score required to accept this sector.
    min_score: float = 0.0


class CompanyProfileSchema(BaseModel):
    version: str = "1.0"
    tenant_id: str
    profile_id: str | None = None
    profile_name: str
    is_active: bool = True
    icon: str | None = None
    description: str | None = None
    contact_email: str | None = None
    scoring_mode: Literal["cascade_only", "ai_only", "hybrid"] = "cascade_only"
    macro_filters: MacroFilters
    catalog: list[CatalogItem]
    negative_constraints: NegativeConstraints
    scoring_weights: ScoringWeights
    pricing_defaults: PricingDefaults = Field(default_factory=PricingDefaults)
    radar: RadarConfig = Field(default_factory=RadarConfig)
    show_hardware_dependency: bool | None = None
    expert_prompt: str | None = None
