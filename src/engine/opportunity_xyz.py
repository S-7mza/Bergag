from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from src.engine.cps_extractor import CPSFindings
from src.engine.scoring_priors import (
    BDC_CROWDED_BAND_AVG_DEVIS,
    BDC_SWEET_SPOT_AVG_DEVIS,
    GLOBAL_DEFAULT_AVG_DEVIS,
    get_competition_adjustment_z,
    get_expected_bidders,
    get_sector_prior,
    is_bdc_sweet_spot,
    resolve_sector_slug,
)


class AttentionDriver(BaseModel):
    axis: str = Field(..., description="X (Technical), Y (Commercial), Z (Win/Risk), or RISK")
    impact: str = Field(..., description="e.g. +25 pts, -15 pts, INFO")
    label: str
    detail: str


class OpportunityXYZResult(BaseModel):
    opportunity_score: float = Field(..., ge=0.0, le=100.0)
    technical_fit_x: float = Field(..., ge=0.0, le=100.0)
    commercial_value_y: float = Field(..., ge=0.0, le=100.0)
    win_probability_z: float = Field(..., ge=0.0, le=100.0)
    priority_tier: str = Field(..., description="P1, P2, P3, ARCHIVE")
    attention_drivers: List[AttentionDriver] = Field(default_factory=list)
    cps_findings: Optional[CPSFindings] = None
    source: str = Field(default="engine", description="'engine' or 'antigravity'")


class OpportunityXYZEngine:
    """
    Explains WHY an offer deserves attention via the 3-axis Bid/No-Bid framework:
      - X (50%): Technical & Scope Fit (pillars, custom vs COTS, single hardware damping, CPS deliverables)
      - Y (25%): Commercial & Budget Potential (Art. 91 headroom, BDC 200k–500k sweet spot, award corridor, AO scale)
      - Z (25%): Win Probability & Execution Risk (deadline buffer, DB-calibrated competition priors, infructueux risk, incumbent HHI, CPS hurdles)
    """

    @staticmethod
    def evaluate(
        tender_data: Dict[str, Any],
        technical_fit_x: float,
        hardware_dependency: str = "NONE",
        primary_domain: str = "",
        cps_findings: Optional[CPSFindings] = None,
        buyer_spent_ytd_mad: Optional[float] = None,
        similar_awards_median_mad: Optional[float] = None,
        similar_awards_count: int = 0,
        incumbent_share_pct: Optional[float] = None,
        profile_name: Optional[str] = None,
        show_hardware_dependency: bool = False,
        buyer_avg_devis: Optional[float] = None,
    ) -> OpportunityXYZResult:
        drivers: List[AttentionDriver] = []
        x_score = round(max(0.0, min(100.0, technical_fit_x)), 1)
        sector_slug = resolve_sector_slug(profile_name) or resolve_sector_slug(primary_domain)
        # Keep missing normalized_region strictly neutral (0 bonus, 0 penalty)
        _ = tender_data.get("normalized_region")

        # --- Axis X Drivers ---
        if x_score >= 75.0 and (not show_hardware_dependency or hardware_dependency in ("NONE", "LOW")):
            domain_label = primary_domain or profile_name or "Périmètre du profil"
            hw_note = f" (dépendance matérielle : {hardware_dependency})" if show_hardware_dependency else ""
            drivers.append(AttentionDriver(
                axis="X",
                impact="+25 pts",
                label="Adéquation Technique Forte",
                detail=f"{domain_label} aligné à {x_score:.0f}%{hw_note}.",
            ))
        elif show_hardware_dependency and hardware_dependency == "HIGH":
            drivers.append(AttentionDriver(
                axis="RISK",
                impact="-30 pts",
                label="Forte Dominance Matérielle",
                detail="Marché orienté fourniture physique ; marge faible sans partenariat grossiste.",
            ))

        if cps_findings and cps_findings.deliverables:
            drivers.append(AttentionDriver(
                axis="X",
                impact="+10 pts",
                label="Livrables & Exigences Identifiés (CPS)",
                detail=", ".join(cps_findings.deliverables[:4]),
            ))

        # --- Axis Y: Commercial & Budget Potential ---
        y_score = 55.0  # Neutral baseline when historical award context isn't loaded
        source_type = (tender_data.get("source_type") or "bdc").lower()
        is_ao = source_type in ("ao", "marche_public")
        ao_detail = tender_data.get("ao_detail") or {}

        if is_ao:
            est_mad = ao_detail.get("estimation_mad")
            if est_mad is not None and float(est_mad) > 0:
                est_val = float(est_mad)
                if est_val >= 1_000_000.0:
                    y_score += 30.0
                    drivers.append(AttentionDriver(
                        axis="Y",
                        impact="+30 pts",
                        label="Enveloppe AO Majeure",
                        detail=f"Estimation officielle publiée : {est_val:,.0f} MAD (Appel d'Offres Formel).",
                    ))
                elif est_val >= 300_000.0:
                    y_score += 20.0
                    drivers.append(AttentionDriver(
                        axis="Y",
                        impact="+20 pts",
                        label="Enveloppe AO Attractive",
                        detail=f"Estimation officielle publiée : {est_val:,.0f} MAD (Appel d'Offres Formel).",
                    ))
                else:
                    y_score += 8.0
                    drivers.append(AttentionDriver(
                        axis="Y",
                        impact="+8 pts",
                        label="Appel d'Offres Formel (AO)",
                        detail=f"Estimation publiée : {est_val:,.0f} MAD.",
                    ))
            else:
                y_score += 20.0
                drivers.append(AttentionDriver(
                    axis="Y",
                    impact="+20 pts",
                    label="Appel d'Offres Formel (AO)",
                    detail="Enveloppe budgétaire supérieure au plafond BDC (Art. 91 > 500k MAD).",
                ))

        if similar_awards_median_mad is not None and similar_awards_median_mad > 0:
            if similar_awards_median_mad >= 200000.0:
                y_score += 25.0
                drivers.append(AttentionDriver(
                    axis="Y",
                    impact="+25 pts",
                    label="Forte Valeur Estimée",
                    detail=f"Médiane historique sur avis similaires ({similar_awards_count} cas) : {similar_awards_median_mad:,.0f} MAD TTC.",
                ))
            elif similar_awards_median_mad >= 80000.0:
                y_score += 12.0
                drivers.append(AttentionDriver(
                    axis="Y",
                    impact="+12 pts",
                    label="Enveloppe Commerciale Attractrice",
                    detail=f"Corridor historique estimé : ~{similar_awards_median_mad:,.0f} MAD TTC.",
                ))
            else:
                y_score -= 10.0
                drivers.append(AttentionDriver(
                    axis="Y",
                    impact="-10 pts",
                    label="Petit Ticket Historique",
                    detail=f"Médiane historique modeste ({similar_awards_median_mad:,.0f} MAD TTC).",
                ))

        if not is_ao and is_bdc_sweet_spot(similar_awards_median_mad):
            y_score += 10.0
            drivers.append(AttentionDriver(
                axis="Y",
                impact="+10 pts",
                label="Zone Optimale BDC (200k–500k DH)",
                detail=(
                    f"Concurrence réduite ({BDC_SWEET_SPOT_AVG_DEVIS:.1f} soumissionnaires en moyenne vs "
                    f"{BDC_CROWDED_BAND_AVG_DEVIS:.1f} sur la tranche 50k–100k DH) avec marge unitaire supérieure."
                ),
            ))

        if buyer_spent_ytd_mad is not None and not is_ao:
            headroom = max(0.0, 500000.0 - buyer_spent_ytd_mad)
            if headroom >= 200000.0:
                y_score += 15.0
                drivers.append(AttentionDriver(
                    axis="Y",
                    impact="+15 pts",
                    label="Marge Art. 91 Confortable",
                    detail=f"L'acheteur dispose encore de {headroom:,.0f} MAD sur son plafond annuel BDC.",
                ))
            elif headroom < 60000.0:
                y_score -= 15.0
                drivers.append(AttentionDriver(
                    axis="RISK",
                    impact="-15 pts",
                    label="Plafond Art. 91 Quasi Saturé",
                    detail=f"Seulement {headroom:,.0f} MAD restants avant le seuil d'AO obligatoire.",
                ))

        if cps_findings and any("TMA" in d or "Maintenance" in d for d in cps_findings.deliverables):
            y_score += 10.0
            drivers.append(AttentionDriver(
                axis="Y",
                impact="+10 pts",
                label="Potentiel Récurrent (TMA)",
                detail="Prestation de maintenance applicative / évolutive favorisant la récurrence.",
            ))

        y_score = round(max(0.0, min(100.0, y_score)), 1)

        # --- Axis Z: Win Probability & Execution Risk ---
        z_score = 70.0
        is_expired = False
        dl_str = tender_data.get("deadline_at")
        if dl_str:
            try:
                dl_dt = datetime.fromisoformat(str(dl_str).replace("Z", "+00:00"))
                if dl_dt.tzinfo is None:
                    dl_dt = dl_dt.replace(tzinfo=timezone.utc)
                hours_left = (dl_dt - datetime.now(timezone.utc)).total_seconds() / 3600.0
                if hours_left <= 0:
                    z_score = 0.0
                    is_expired = True
                elif hours_left < 24.0:
                    z_score -= 35.0
                    drivers.append(AttentionDriver(
                        axis="RISK",
                        impact="-35 pts",
                        label="Délai Critique (< 24h)",
                        detail=f"Plus que {hours_left:.1f}h avant clôture : risque élevé de dossier incomplet.",
                    ))
                elif hours_left >= 120.0:
                    z_score += 15.0
                    drivers.append(AttentionDriver(
                        axis="Z",
                        impact="+15 pts",
                        label="Fenêtre de Préparation Optimale",
                        detail=f"{hours_left / 24.0:.0f} jours disponibles pour chiffrer et soigner le mémoire technique.",
                    ))
            except Exception:
                pass

        if incumbent_share_pct is not None:
            if incumbent_share_pct >= 60.0:
                z_score -= 20.0
                drivers.append(AttentionDriver(
                    axis="RISK",
                    impact="-20 pts",
                    label="Forte Concentration Concurrentielle",
                    detail=f"Un titulaire sortant capte {incumbent_share_pct:.0f}% des marchés similaires de cet acheteur.",
                ))
            elif incumbent_share_pct <= 30.0:
                z_score += 12.0
                drivers.append(AttentionDriver(
                    axis="Z",
                    impact="+12 pts",
                    label="Concurrence Ouverte",
                    detail="Historique d'attribution diversifié sans monopole dominant.",
                ))

        if cps_findings:
            if cps_findings.site_visit_required:
                z_score -= 10.0
                drivers.append(AttentionDriver(
                    axis="RISK",
                    impact="-10 pts",
                    label="Visite des Lieux Obligatoire",
                    detail="Exigence logistique détectée dans le dossier.",
                ))
            if cps_findings.certifications_required:
                z_score -= 5.0
                drivers.append(AttentionDriver(
                    axis="RISK",
                    impact="-5 pts",
                    label="Qualifications / Certifications",
                    detail=", ".join(cps_findings.certifications_required[:3]),
                ))

        if is_ao and ao_detail:
            if ao_detail.get("visite_obligatoire") and not (cps_findings and cps_findings.site_visit_required):
                z_score -= 10.0
                visite_date = ao_detail.get("visite_date") or "Date à vérifier au RC"
                drivers.append(AttentionDriver(
                    axis="RISK",
                    impact="-10 pts",
                    label="Visite des Lieux Obligatoire (AO)",
                    detail=f"Présence requise ({visite_date}) sous peine de rejet du dossier.",
                ))
            caut = ao_detail.get("caution_provisoire_mad")
            if caut is not None and float(caut) > 0:
                caut_val = float(caut)
                if caut_val >= 50_000.0:
                    z_score -= 5.0
                    drivers.append(AttentionDriver(
                        axis="RISK",
                        impact="-5 pts",
                        label="Caution Provisoire Élevée",
                        detail=f"Garantie bancaire requise : {caut_val:,.0f} MAD.",
                    ))
                else:
                    drivers.append(AttentionDriver(
                        axis="Z",
                        impact="INFO",
                        label="Caution Provisoire",
                        detail=f"Garantie bancaire requise : {caut_val:,.0f} MAD.",
                    ))
            attr_mode = str(ao_detail.get("attribution_mode") or "").strip()
            if attr_mode:
                attr_low = attr_mode.lower()
                if "mieux-disant" in attr_low and "art. 43" not in attr_low:
                    z_score += 5.0
                    drivers.append(AttentionDriver(
                        axis="Z",
                        impact="+5 pts",
                        label="Attribution Mieux-Disant",
                        detail="La qualité du mémoire technique pèse dans la notation (pas uniquement le prix).",
                    ))
                elif "art. 43" in attr_low or "mieux-disante" in attr_low:
                    drivers.append(AttentionDriver(
                        axis="Z",
                        impact="INFO",
                        label=f"Mode : {attr_mode}",
                        detail="Régime Décret 2-22-431 (prix de référence) ; vérifier le RC pour éventuelle note technique.",
                    ))
                elif "vérifier" in attr_low:
                    drivers.append(AttentionDriver(
                        axis="Z",
                        impact="INFO",
                        label="Mode d'attribution : À vérifier (RC)",
                        detail="Consulter le Règlement de Consultation (RC) pour confirmer le critère d'attribution.",
                    ))
                else:
                    drivers.append(AttentionDriver(
                        axis="Z",
                        impact="INFO",
                        label=f"Mode : {attr_mode}",
                        detail="Compétitivité prix déterminante sur le bordereau des prix.",
                    ))

        if not is_expired:
            amount_hint_mad: Optional[float] = None
            if is_ao and ao_detail.get("estimation_mad"):
                try:
                    est_candidate = float(ao_detail["estimation_mad"])
                    if est_candidate > 0:
                        amount_hint_mad = est_candidate
                except (TypeError, ValueError):
                    pass
            if amount_hint_mad is None and similar_awards_median_mad and similar_awards_median_mad > 0:
                amount_hint_mad = float(similar_awards_median_mad)

            expected_bidders = get_expected_bidders(
                sector_slug=sector_slug,
                amount_ttc=amount_hint_mad,
                buyer_avg_devis=buyer_avg_devis,
            )
            comp_adj = get_competition_adjustment_z(expected_bidders)
            z_score += comp_adj
            if comp_adj >= 2.0:
                drivers.append(AttentionDriver(
                    axis="Z",
                    impact=f"+{comp_adj:.1f} pts",
                    label="Concurrence Modérée (Prior DB)",
                    detail=(
                        f"Environ {expected_bidders:.1f} soumissionnaires attendus "
                        f"(moyenne nationale : {GLOBAL_DEFAULT_AVG_DEVIS:.1f})."
                    ),
                ))
            elif comp_adj <= -2.0:
                drivers.append(AttentionDriver(
                    axis="RISK",
                    impact=f"{comp_adj:.1f} pts",
                    label="Forte Concurrence Sectorielle",
                    detail=(
                        f"Environ {expected_bidders:.1f} soumissionnaires attendus "
                        f"(moyenne nationale : {GLOBAL_DEFAULT_AVG_DEVIS:.1f})."
                    ),
                ))

            if sector_slug and sector_slug != "autre":
                sector_prior = get_sector_prior(sector_slug)
                infruct_pct = float(sector_prior.get("infruct_pct", 0.0))
                if infruct_pct >= 20.0:
                    z_score -= 6.0
                    drivers.append(AttentionDriver(
                        axis="RISK",
                        impact="-6 pts",
                        label="Risque Infructueux Élevé",
                        detail=(
                            f"Taux historique sectoriel d'infructuosité : {infruct_pct:.1f}% "
                            "(calibré sur 378k attributions)."
                        ),
                    ))

        z_score = 0.0 if is_expired else round(max(0.0, min(100.0, z_score)), 1)

        # Unified Composite Opportunity Score: 0.50*X + 0.25*Y + 0.25*Z
        opp_score = round(max(0.0, min(100.0, (x_score * 0.50) + (y_score * 0.25) + (z_score * 0.25))), 1)

        if x_score >= 70.0 and opp_score >= 68.0:
            tier = "P1"
        elif x_score >= 45.0 and opp_score >= 45.0:
            tier = "P2"
        elif x_score >= 45.0:
            tier = "P3"
        else:
            tier = "ARCHIVE"

        return OpportunityXYZResult(
            opportunity_score=opp_score,
            technical_fit_x=x_score,
            commercial_value_y=y_score,
            win_probability_z=z_score,
            priority_tier=tier,
            attention_drivers=drivers[:8],
            cps_findings=cps_findings,
            source="engine",
        )


async def fetch_market_context_for_tender(session: Any, tender: Any) -> Dict[str, Any]:
    """
    Safely fetches strictly separated (BDC vs AO) Art. 91 per-nature/sector spend,
    buyer historical contract counts, top incumbent competitors, and similar awards
    for a Tender ORM object (used by detail pages AND notification emails).
    """
    ctx: Dict[str, Any] = {
        "buyer_spent_ytd_mad": None,
        "art91_sector_spent_mad": None,
        "art91_sector_remaining_mad": None,
        "art91_sector_pct": None,
        "art91_sector_label": None,
        "buyer_total_bdc": None,
        "buyer_sector_bdc": None,
        "buyer_ytd_bdc": None,
        "buyer_total_ao": None,
        "buyer_sector_ao": None,
        "buyer_top_competitors": [],
        "similar_awards_median_mad": None,
        "similar_awards_count": 0,
        "incumbent_share_pct": None,
    }
    if not session or not tender:
        return ctx

    try:
        from datetime import datetime, timezone
        from sqlalchemy import select, func, extract, or_, desc
        from src.models.tender import Award
        from src.engine.award_similarity import AwardSimilarityEngine
        from src.engine.art91_mapping import (
            build_art91_text_bundle,
            load_art91_mappings,
            match_annexe4_signals,
            resolve_art91_dimensions,
        )

        t_source = str(getattr(tender, "source_type", "bdc") or "bdc").strip().lower()
        is_ao_tender = t_source == "ao"
        buyer_name = tender.buyer.official_name if getattr(tender, "buyer", None) else ""
        yr = datetime.now(timezone.utc).year

        # Resolve Art. 91 legal nature for sector-scoped BDC ceiling & buyer history
        nature_code = None
        nature_label = None
        if buyer_name:
            try:
                maps = load_art91_mappings()
                annexe4_cat = maps.get("annexe4_catalog") or {}
                prestation_raw = getattr(tender, "prestation_type", None)
                category_raw = getattr(tender, "main_category", None)
                dims = resolve_art91_dimensions(
                    published_at=getattr(tender, "published_at", None) or datetime.now(timezone.utc),
                    buyer_name_raw=buyer_name,
                    ordonnateur_hint=None,
                    nature_raw=prestation_raw,
                    category_raw=category_raw,
                    explicit_authority_map=maps.get("authority_scopes") or {},
                    explicit_nature_map=maps.get("legal_natures") or {},
                    mapping_version=maps.get("version") or "v1",
                )
                nc = (dims.get("legal_nature_code") or "").strip()
                if nc and nc != "unresolved":
                    nature_code = nc
                    cat_entry = annexe4_cat.get(nc) if isinstance(annexe4_cat, dict) else None
                    nature_label = (
                        (cat_entry.get("label") if isinstance(cat_entry, dict) else None)
                        or (dims.get("legal_nature") or {}).get("legal_nature_label")
                        or nc
                    )
                else:
                    # Fallback to title + bordereau line-item matching (same engine as Buyer Radar)
                    line_items_list = list(getattr(tender, "line_items", None) or [])[:15]
                    bundle = build_art91_text_bundle(
                        title_text=getattr(tender, "title", None) or "",
                        line_items=line_items_list,
                    )
                    matched = match_annexe4_signals(
                        bundle["combined_text"],
                        annexe4_cat,
                        macro_category_hint=category_raw or None,
                        title_text=bundle["title_text"] or None,
                        designations_text=bundle["designations_text"] or None,
                        specs_text=bundle["specs_text"] or None,
                    )
                    if matched and matched.get("code"):
                        nature_code = str(matched["code"]).strip()
                        nature_label = str(matched.get("label") or nature_code).strip()
            except Exception:
                nature_code = None

        if buyer_name:
            buyer_like = f"%{buyer_name[:40]}%"
            is_ao_expr = func.coalesce(Award.compound_ref_key, "").like("AO:%")
            is_bdc_expr = or_(Award.compound_ref_key.is_(None), ~is_ao_expr)
            in_cur_yr = extract("year", Award.published_at) == yr

            agg_cols = [
                func.count(Award.id).filter(is_bdc_expr).label("bdc_all"),
                func.count(Award.id).filter(is_bdc_expr & in_cur_yr).label("bdc_ytd"),
                func.count(Award.id).filter(is_ao_expr).label("ao_all"),
                func.coalesce(func.sum(Award.amount_ttc).filter(is_bdc_expr & in_cur_yr), 0).label("bdc_ytd_mad"),
            ]
            if nature_code:
                same_nat = Award.legal_nature_code == nature_code
                agg_cols.extend([
                    func.count(Award.id).filter(is_bdc_expr & same_nat).label("bdc_nat_all"),
                    func.count(Award.id).filter(is_ao_expr & same_nat).label("ao_nat_all"),
                    func.coalesce(func.sum(Award.amount_ttc).filter(is_bdc_expr & in_cur_yr & same_nat), 0).label("bdc_nat_ytd_mad"),
                ])
            try:
                agg_row = (
                    await session.execute(
                        select(*agg_cols)
                        .where(Award.status == "Attribué")
                        .where(Award.buyer_name_raw.ilike(buyer_like))
                    )
                ).first()
            except Exception:
                # SQLite / mocked session fallback without FILTER clause
                agg_row = None
                spent_val = await session.scalar(
                    select(func.sum(Award.amount_ttc))
                    .where(Award.status == "Attribué")
                    .where(extract("year", Award.published_at) == yr)
                    .where(Award.buyer_name_raw.ilike(buyer_like))
                )
                if spent_val is not None:
                    ctx["buyer_spent_ytd_mad"] = float(spent_val)

            if agg_row is not None:
                bdc_all = int(getattr(agg_row, "bdc_all", 0) or 0)
                bdc_ytd = int(getattr(agg_row, "bdc_ytd", 0) or 0)
                ao_all = int(getattr(agg_row, "ao_all", 0) or 0)
                bdc_ytd_mad = float(getattr(agg_row, "bdc_ytd_mad", 0.0) or 0.0)
                ctx["buyer_total_bdc"] = bdc_all
                ctx["buyer_ytd_bdc"] = bdc_ytd
                ctx["buyer_total_ao"] = ao_all
                ctx["buyer_spent_ytd_mad"] = bdc_ytd_mad
                if nature_code:
                    ctx["buyer_sector_bdc"] = int(getattr(agg_row, "bdc_nat_all", 0) or 0)
                    ctx["buyer_sector_ao"] = int(getattr(agg_row, "ao_nat_all", 0) or 0)
                    if not is_ao_tender:
                        nat_ytd_mad = float(getattr(agg_row, "bdc_nat_ytd_mad", 0.0) or 0.0)
                        ctx["art91_sector_spent_mad"] = round(nat_ytd_mad, 2)
                        ctx["art91_sector_remaining_mad"] = round(max(0.0, 500000.0 - nat_ytd_mad), 2)
                        ctx["art91_sector_pct"] = round(min(999.0, (nat_ytd_mad / 500000.0) * 100.0), 1)
                        ctx["art91_sector_label"] = nature_label

            # Top named competitors at this buyer for the matching source_type
            try:
                src_cond = is_ao_expr if is_ao_tender else is_bdc_expr
                top_rows = (
                    await session.execute(
                        select(
                            Award.winner_name,
                            func.count(Award.id).label("wins"),
                            func.coalesce(func.sum(Award.amount_ttc), 0).label("vol"),
                        )
                        .where(Award.status == "Attribué")
                        .where(Award.buyer_name_raw.ilike(buyer_like))
                        .where(src_cond)
                        .where(Award.winner_name.isnot(None))
                        .where(Award.winner_name.notin_(["", "-", "—", "Attribué (Voir Avis AO)"]))
                        .group_by(Award.winner_name)
                        .order_by(desc("wins"), desc("vol"))
                        .limit(3)
                    )
                ).all()
                total_for_share = (ctx["buyer_total_ao"] if is_ao_tender else ctx["buyer_total_bdc"]) or 0
                if isinstance(top_rows, list) and top_rows:
                    ctx["buyer_top_competitors"] = [
                        {
                            "name": str(r.winner_name).strip(),
                            "wins": int(r.wins or 0),
                            "volume_mad": round(float(r.vol or 0.0), 2),
                            "share_pct": round((int(r.wins or 0) / total_for_share) * 100.0, 1) if total_for_share > 0 else None,
                        }
                        for r in top_rows
                    ]
                    if total_for_share >= 2:
                        ctx["incumbent_share_pct"] = ctx["buyer_top_competitors"][0]["share_pct"]
            except Exception:
                pass

        sim = await AwardSimilarityEngine.find_similar_awards(session, tender, min_similarity=25.0, limit=10)
        est = sim.get("price_estimation") or {}
        matches = sim.get("similar_awards") or []
        ctx["similar_awards_count"] = len(matches)
        if est.get("median_mad") and len(matches) >= 2:
            ctx["similar_awards_median_mad"] = float(est["median_mad"])

        competitors = sim.get("top_competitors") or []
        if competitors and len(matches) >= 2 and ctx["incumbent_share_pct"] is None:
            top_wins = competitors[0].get("wins", 0)
            ctx["incumbent_share_pct"] = round((top_wins / len(matches)) * 100.0, 1)
        if not ctx["buyer_top_competitors"] and competitors:
            _junk_substrings = (
                "montant",
                "offre financ",
                "avantageuse",
                "moins-disant",
                "mieux-disant",
                "voir avis",
                "non attrib",
                "infructueu",
                "annul",
            )
            cleaned_comps = []
            for c in competitors:
                c_name = str(c.get("winner_name") or c.get("name") or "").strip()
                c_wins = int(c.get("wins") or 0)
                if not c_name or c_wins <= 0 or len(c_name) > 45:
                    continue
                if any(j in c_name.lower() for j in _junk_substrings):
                    continue
                cleaned_comps.append({
                    "name": c_name,
                    "wins": c_wins,
                    "share_pct": round((c_wins / max(len(matches), 1)) * 100.0, 1),
                })
                if len(cleaned_comps) >= 3:
                    break
            ctx["buyer_top_competitors"] = cleaned_comps
    except Exception:
        pass

    return ctx
