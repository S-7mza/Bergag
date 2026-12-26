"""Standalone, versioned Moroccan public procurement legal compliance engine.

Strictly separated from Annexe A commercial costing arithmetic (`cost_estimator.py`):
- `PRICING_SANITY_WARNING`: commercial plausibility alert when a *simulated* amount
  exceeds a configured threshold (never implies a legal violation on its own).
- `ARTICLE_91_COMPLIANCE_RISK`: legal risk under Decree n° 2-22-431 Art. 91 assessed
  across budget year × authorising officer/sub-authorising officer × same nature +
  Annex 4 eligibility.
- AO Art. 43–44 zones: excessive (> +20%) and abnormally low (OAB: < -20% travaux,
  < -25% fournitures/services; Art. 44 exception for études).
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

COMPLIANCE_ENGINE_VERSION = "1.0.0"
ART_91_ANNUAL_CAP_TTC = 500000.0


class ProcurementComplianceEngine:
    """Versioned legal compliance evaluator consumed by Annexe A (CostEstimator)."""

    VERSION = COMPLIANCE_ENGINE_VERSION

    @classmethod
    def evaluate(
        cls,
        *,
        source_type: str,
        recommended_bid_ttc: float,
        ao_estimation_mad: Optional[float] = None,
        category_hint: str = "",
        buyer_cumulative_year_mad: Optional[float] = None,
        annex4_eligible: Optional[bool] = None,
        ao_zone_builder: Optional[Callable[[Optional[float], str], Optional[Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        st = (source_type or "bdc").strip().lower()
        bid = float(recommended_bid_ttc or 0.0)
        warnings: List[str] = []

        if st == "ao":
            zones = ao_zone_builder(ao_estimation_mad, category_hint) if ao_zone_builder else None
            return {
                "engine_version": cls.VERSION,
                "statutory_cap_mad": None,
                "is_within_statutory_cap": True,
                "pricing_warning_type": None,
                "article_91_compliance": None,
                "price_zone_rules": zones,
                "warnings": warnings,
            }

        # --- BDC (Decree n° 2-22-431, Art. 91 + Annex 4) ---
        pricing_warning_type: Optional[str] = None
        if bid > ART_91_ANNUAL_CAP_TTC:
            pricing_warning_type = "PRICING_SANITY_WARNING"
            warnings.append(
                f"Simulation TTC ({bid:,.0f} DH) supérieure à 500 000 DH "
                "(alerte de vraisemblance commerciale — vérifier le cumul annuel Art. 91 et l'annexe 4)."
            )

        # Evaluate cumulative Art. 91 risk separately from commercial sanity check
        projected_cumulative: Optional[float] = None
        risk_flags: List[str] = []
        if annex4_eligible is False:
            risk_flags.append("OUTSIDE_ANNEX_4")
            status = "ARTICLE_91_COMPLIANCE_RISK"
            note = "Prestation signalée hors liste éligible de l'annexe 4 (Décret n° 2-22-431 Art. 91)."
            warnings.append(note)
        elif buyer_cumulative_year_mad is not None:
            projected_cumulative = round(float(buyer_cumulative_year_mad) + bid, 2)
            if projected_cumulative > ART_91_ANNUAL_CAP_TTC:
                risk_flags.append("CUMULATIVE_CAP_EXCEEDED")
                status = "ARTICLE_91_COMPLIANCE_RISK"
                note = (
                    f"Cumul annuel projeté ({projected_cumulative:,.0f} DH TTC = "
                    f"{float(buyer_cumulative_year_mad):,.0f} déjà attribué + {bid:,.0f} simulé) "
                    "supérieur au plafond légal Art. 91 de 500 000 DH TTC (même nature / ordonnateur)."
                )
                warnings.append(note)
            elif annex4_eligible is True:
                status = "WITHIN_CAP"
                note = (
                    f"Cumul annuel projeté ({projected_cumulative:,.0f} DH TTC) ≤ 500 000 DH TTC "
                    "et éligibilité annexe 4 confirmée."
                )
            else:
                status = "NEEDS_ANNEX4_VERIFICATION"
                note = (
                    f"Cumul annuel projeté ({projected_cumulative:,.0f} DH TTC) ≤ 500 000 DH TTC — "
                    "confirmer l'éligibilité au titre de l'annexe 4."
                )
        else:
            status = "NOT_EVALUATED_HERE"
            note = (
                "La conformité Art. 91 dépend du cumul annuel par ordonnateur, de la même nature "
                "et de l'annexe 4 (voir Radar Acheteur)."
            )

        return {
            "engine_version": cls.VERSION,
            "statutory_cap_mad": ART_91_ANNUAL_CAP_TTC,
            "is_within_statutory_cap": (
                projected_cumulative <= ART_91_ANNUAL_CAP_TTC
                if projected_cumulative is not None
                else bid <= ART_91_ANNUAL_CAP_TTC
            ),
            "pricing_warning_type": pricing_warning_type,
            "article_91_compliance": {
                "engine_version": cls.VERSION,
                "status": status,
                "scope": "cumulative_year_authorising_officer_nature_annex4",
                "cap_mad_ttc": ART_91_ANNUAL_CAP_TTC,
                "buyer_cumulative_year_mad": (
                    round(float(buyer_cumulative_year_mad), 2)
                    if buyer_cumulative_year_mad is not None
                    else None
                ),
                "projected_cumulative_mad": projected_cumulative,
                "annex4_eligible": annex4_eligible,
                "risk_flags": risk_flags,
                "note": note,
            },
            "price_zone_rules": None,
            "warnings": warnings,
        }
