import logging
from dataclasses import dataclass
from typing import Dict, Any, List, Optional, Tuple
from src.profiles.schema import CompanyProfileSchema
from src.engine.hard_filters import evaluate_hard_filters
from src.engine.lexical_matcher import LexicalMatcher
from src.engine.line_item_matcher import LineItemMatcher
from src.engine.llm_judge import LLMJudge
from src.engine.cancellation_tracker import is_cancellation_notice, extract_target_cancelled_reference
from src.engine.feedback_manager import feedback_manager
from src.engine.cps_extractor import CPSDeterministicExtractor
from src.engine.opportunity_xyz import OpportunityXYZEngine, OpportunityXYZResult, AttentionDriver
from src.engine.antigravity_study import antigravity_study_manager, AntigravityStudyRecord

logger = logging.getLogger(__name__)

@dataclass
class CascadeEvaluationResult:
    overall_score: float
    decision_recommendation: str  # 'GO', 'CONSIDER', 'NO-GO', 'CLÔTURÉ', 'ANNULÉ'
    coverage_score: float
    lexical_score: float
    feasibility_score: float
    line_item_matches: List[Dict[str, Any]]
    red_flags: List[str]
    llm_reasoning: str
    alignment_feedback: Optional[str] = None # 'aligned', 'misaligned', or None
    learned_exemplar_bonus: float = 0.0
    ai_matching_rate: Optional[float] = None
    primary_domain: Optional[str] = None
    detected_technologies: Optional[List[str]] = None
    hardware_dependency: Optional[str] = None
    xyz_evaluation: Optional[Dict[str, Any]] = None
    antigravity_study: Optional[Dict[str, Any]] = None

# In-memory evaluation cache: (portal_id, profile_name) -> (passed_lexical, veto_reason, lexical_score, coverage_score, item_evals, unmatched_items)
_STAGE23_CACHE: Dict[Tuple[int, str], Tuple[bool, Optional[str], float, float, List[Dict[str, Any]], List[str]]] = {}

def invalidate_tender_cache(portal_id: int, profile_name: Optional[str] = None):
    """Invalidates cached scoring results when feedback or tender data changes"""
    keys_to_delete = [
        k for k in _STAGE23_CACHE.keys() 
        if k[0] == portal_id and (profile_name is None or k[1] == profile_name)
    ]
    for k in keys_to_delete:
        del _STAGE23_CACHE[k]

class ScoringCascadeEngine:
    """
    Unified 4-Stage Cascade Scoring Engine:
    Stage 1: Hard Binary Elimination Gate & Pre-conditions
    Stage 2: Lexical Veto & BM25/Token Match
    Stage 3: Line-Item BOM Catalog Coverage %
    Stage 4: LLM Judge & Margin Estimation
    
    Guarantees:
    - Business relevance (BOM coverage & lexical match) is always accurately computed.
    - Operational timing constraints (expired deadlines, urgent deadlines) produce
      clear, informative decision verdicts ('CLÔTURÉ', 'CONSIDER (Urgent)', 'GO', 'NO-GO').
    """
    def __init__(self, llm_judge: LLMJudge | None = None):
        self.llm_judge = llm_judge or LLMJudge()

    async def evaluate_tender(
        self, 
        tender_data: Dict[str, Any], 
        profile: CompanyProfileSchema
    ) -> CascadeEvaluationResult:
        # --- Stage 1: Operational Gates & Pre-conditions ---
        is_eligible, hard_reasons = evaluate_hard_filters(tender_data, profile)

        # Cancelled tenders (or cancellation notices) are immediately dropped at Stage 1
        is_cancelled = (
            any("annul" in r.lower() for r in hard_reasons)
            or (tender_data.get("status") or "").lower().strip() in ("annule", "annulé", "cancelled")
            or is_cancellation_notice(tender_data.get("title"), tender_data.get("reference"))
        )
        if is_cancelled:
            target_ref = extract_target_cancelled_reference(tender_data.get("title"), tender_data.get("reference"))
            target_msg = f" (Avis d'annulation visant réf: {target_ref})" if target_ref else ""
            return CascadeEvaluationResult(
                overall_score=0.0,
                decision_recommendation="NO-GO",
                coverage_score=0.0,
                lexical_score=0.0,
                feasibility_score=0.0,
                line_item_matches=[],
                red_flags=[f"Tender is officially cancelled ('Annulé'){target_msg}."],
                llm_reasoning=f"Disqualified at Stage 1 (Hard Gate): Tender is officially cancelled ('Annulé'){target_msg}."
            )

        # Incompatible prestation family (e.g. transport, engins, travaux, alimentation) dropped immediately at Stage 1
        is_expired_early = (
            any("dépassée" in r.lower() or "clôturé" in r.lower() for r in hard_reasons)
            or (tender_data.get("status") or "").lower().strip() in ("cloture", "clôturé", "closed", "attribue", "awarded", "infructueux")
        )
        is_incompatible_prestation = any("incompatible" in r.lower() for r in hard_reasons)
        if is_incompatible_prestation:
            prestation_msg = next((r for r in hard_reasons if "incompatible" in r.lower()), "Prestation hors secteur")
            return CascadeEvaluationResult(
                overall_score=0.0,
                decision_recommendation="CLÔTURÉ" if is_expired_early else "NO-GO",
                coverage_score=0.0,
                lexical_score=0.0,
                feasibility_score=0.0,
                line_item_matches=[],
                red_flags=hard_reasons,
                llm_reasoning=f"Disqualifié au Stage 1 (Hard Gate / Veto Prestation) : {prestation_msg}"
            )

        # --- Stages 2 & 3: Lexical Matching & BOM Catalog Coverage (with in-memory cache) ---
        line_items = tender_data.get("line_items", [])
        portal_id = tender_data.get("portal_id")
        cache_key = (portal_id, profile.profile_name) if portal_id else None

        cached_stage23 = _STAGE23_CACHE.get(cache_key) if cache_key else None
        is_ao = (tender_data.get("source_type") or "bdc").lower() in ("ao", "marche_public")

        if cached_stage23 is not None:
            passed_lexical, veto_reason, lexical_score, coverage_score, item_evals, unmatched_items = cached_stage23
        else:
            # Build full text for lexical search
            full_text = f"{tender_data.get('title', '')} {tender_data.get('prestation_type', '')}"
            for item in line_items:
                full_text += f" {item.get('designation', '')} {item.get('technical_specs', '')}"

            # --- Stage 2: Lexical Match & Negative Keyword Veto ---
            passed_lexical, veto_reason, lexical_score = LexicalMatcher.evaluate(full_text, profile)

            # AO multi-lot fallback: surface the highest-matching lot when structured lots exist
            ao_lots = (tender_data.get("ao_detail") or {}).get("lots") or []
            if passed_lexical and is_ao and isinstance(ao_lots, list) and ao_lots:
                base_title = tender_data.get("title") or ""
                best_lot_lexical = lexical_score
                for lot in ao_lots:
                    if not isinstance(lot, dict):
                        continue
                    lot_title = (lot.get("title") or "").strip()
                    if not lot_title:
                        continue
                    lot_passed, _, lot_lex = LexicalMatcher.evaluate(f"{base_title} {lot_title}".strip(), profile)
                    if lot_passed and lot_lex > best_lot_lexical:
                        best_lot_lexical = lot_lex
                lexical_score = best_lot_lexical

            coverage_score, item_evals, unmatched_items = 0.0, [], []
            if passed_lexical:
                # --- Stage 3: Line-Item Catalog Mapping (BOM Coverage) ---
                coverage_score, item_evals, unmatched_items = LineItemMatcher.match_line_items(
                    line_items, 
                    profile
                )

            if cache_key:
                _STAGE23_CACHE[cache_key] = (passed_lexical, veto_reason, lexical_score, coverage_score, item_evals, unmatched_items)

        # If hard negative keyword veto (e.g. gardiennage, traiteur, maçonnerie): instant elimination
        # unless an explicit Antigravity manual study has overridden it
        ag_override_early = antigravity_study_manager.get_study(portal_id) if portal_id else None
        if not passed_lexical and ag_override_early is None:
            return CascadeEvaluationResult(
                overall_score=0.0,
                decision_recommendation="CLÔTURÉ" if is_expired_early else "NO-GO",
                coverage_score=0.0,
                lexical_score=0.0,
                feasibility_score=0.0,
                line_item_matches=[],
                red_flags=[veto_reason or "Veto par mot-clé négatif exclu"],
                llm_reasoning=f"Disqualifié par exclusion négative : {veto_reason}"
            )

        weights = profile.scoring_weights
        has_geo_issue = any("région" in r.lower() or "territoire" in r.lower() for r in hard_reasons)
        feasibility_score = 40.0 if has_geo_issue else 100.0

        # Technical Alignment Score (X): pure coverage + lexical fit ONLY
        # (no flat feasibility=100 inflation and no dead commercial_attractiveness weight).
        # Use BOM coverage for BDCs with line items and for AOs with >= 2 real line items.
        use_bom_coverage = bool(line_items) and not (is_ao and len(line_items) <= 1)
        if use_bom_coverage:
            cov_lex_w = weights.line_item_coverage + weights.semantic_similarity
            if cov_lex_w > 0:
                w_cov = weights.line_item_coverage / cov_lex_w
                w_lex = weights.semantic_similarity / cov_lex_w
                tech_alignment_score = (coverage_score * w_cov) + (lexical_score * w_lex)
            else:
                tech_alignment_score = (coverage_score + lexical_score) / 2.0
        else:
            tech_alignment_score = lexical_score

        if has_geo_issue:
            tech_alignment_score *= 0.85
        tech_alignment_score = min(100.0, max(0.0, tech_alignment_score))

        # Check if profile enables Unified Hybrid AI mode
        is_hybrid = (
            getattr(profile, "scoring_mode", "cascade_only") == "hybrid" 
            or getattr(weights, "ai_engine_weight", 0.0) > 0.0
        )

        ai_diag = None
        if is_hybrid:
            from src.engine.ai_diagnostician import AIAvisDiagnostician
            ai_diag = AIAvisDiagnostician.diagnose_tender(tender_data, profile)

            ai_weight = getattr(weights, "ai_engine_weight", 0.50)
            cas_weight = getattr(weights, "cascade_weight", 0.50)
            total_w = ai_weight + cas_weight
            if total_w <= 0:
                ai_weight, cas_weight, total_w = 0.50, 0.50, 1.0
            w_ai = ai_weight / total_w
            w_cas = cas_weight / total_w

            # Blended Technical Score (AIAvisDiagnostician already applies hardware damping
            # to ai_diag.matching_rate, so do NOT damp blended_score a second time here.)
            blended_score = (tech_alignment_score * w_cas) + (ai_diag.matching_rate * w_ai)

            if getattr(weights, "enable_hardware_damping", True):
                if ai_diag.hardware_dependency == "HIGH":
                    hard_reasons.append("Marché à forte dominance de matériel physique.")
                elif ai_diag.hardware_dependency == "MEDIUM":
                    hard_reasons.append("Mixte matériel & services : partenariat grossiste suggéré.")

            tech_alignment_score = min(100.0, max(0.0, blended_score))

        # --- Stage 4: Decision Synthesis & Operational Verdict ---
        red_flags = list(hard_reasons)
        if is_hybrid and ai_diag:
            red_flags.extend(ai_diag.red_flags_and_gaps)
        is_cancelled = any("annulée" in r.lower() for r in hard_reasons)
        is_expired = is_expired_early or any("dépassée" in r.lower() or "clôturé" in r.lower() for r in hard_reasons)
        is_urgent = any("court" in r.lower() or "urgent" in r.lower() for r in hard_reasons)
        hw_blocks_go = bool(
            is_hybrid and ai_diag and ai_diag.hardware_dependency not in ("NONE", "LOW")
        )

        def _canonical_verdict(score: float) -> str:
            if score >= 70.0 and not is_urgent and not hw_blocks_go:
                return "GO"
            if score >= 45.0:
                return "CONSIDER"
            return "NO-GO"

        if is_cancelled:
            overall_score = round(tech_alignment_score, 1)
            verdict = "ANNULÉ"
            reasoning = "Consultation officiellement annulée par l'acheteur public."
        elif is_expired:
            overall_score = round(tech_alignment_score, 1)
            verdict = "CLÔTURÉ"
            covered_count = len(line_items) - len(unmatched_items)
            reasoning = (
                f"Date limite de dépôt dépassée. Alignement technique du catalogue : "
                f"{coverage_score:.0f}% d'articles couverts ({covered_count}/{len(line_items)} articles)."
            )
        elif is_hybrid and ai_diag:
            overall_score = round(tech_alignment_score, 1)
            verdict = _canonical_verdict(overall_score)

            techs_detected = ", ".join(ai_diag.detected_technologies[:4]) or "Standard"
            reasoning = (
                f"⚡ Moteur Hybride Unifié (Score: {overall_score:.0f}%, IA: {ai_diag.matching_rate:.0f}%, Bordereau: {coverage_score:.0f}%) — "
                f"Domaine : {ai_diag.primary_domain}. Technologies : {techs_detected}. "
                f"{ai_diag.strategic_recommendation}"
            )
            if is_urgent and overall_score >= 70.0 and not hw_blocks_go:
                red_flags.append("Délai de soumission très court (< 24h)")
        elif use_bom_coverage and tech_alignment_score >= 65.0:
            # High-confidence candidate with real BOM line items: Evaluate with LLM judge or structured heuristics
            judge_res = await self.llm_judge.evaluate_candidate(
                tender_data, profile, coverage_score, unmatched_items
            )
            overall_score = round((tech_alignment_score * 0.7) + (judge_res["fit_score"] * 0.3), 1)
            verdict = _canonical_verdict(overall_score)
            reasoning = judge_res["deliverability_analysis"]
            red_flags.extend(judge_res.get("red_flags", []))

            if is_urgent and overall_score >= 70.0 and not hw_blocks_go:
                red_flags.append("Délai de soumission très court (< 24h)")
        else:
            overall_score = round(tech_alignment_score, 1)
            verdict = _canonical_verdict(overall_score)
            reasoning = f"Évaluation catalogue : {coverage_score:.0f}% d'articles couverts, score lexical {lexical_score:.0f}%."
            if unmatched_items:
                red_flags.append(f"Articles non couverts : {', '.join(unmatched_items[:3])}")
            if is_urgent and overall_score >= 70.0 and not hw_blocks_go:
                red_flags.append("Délai de soumission très court (< 24h)")

        # --- Stage 5: Domain Expert Reinforcement (RLHF) & Active Learning Adjustment ---
        feedback_profile_key = getattr(profile, "profile_id", None) or profile.profile_name
        feedback = feedback_manager.get_feedback(portal_id, feedback_profile_key) if portal_id else None
        feedback_status = None
        learned_bonus = 0.0
        raw_fit_x_before_cap: Optional[float] = None

        if feedback is not None:
            if feedback.get("is_aligned"):
                feedback_status = "aligned"
                if not is_cancelled and not is_expired:
                    overall_score = max(88.0, min(100.0, round(overall_score + 15.0, 1)))
                    verdict = "GO"
                    reasoning = f"✅ Alignement confirmé par l'expert ({feedback.get('user_name', 'Analyste')}) : score bonifié (+15%)."
            else:
                feedback_status = "misaligned"
                if overall_score > 20.0:
                    raw_fit_x_before_cap = overall_score
                overall_score = min(20.0, overall_score)
                if not is_cancelled and not is_expired:
                    verdict = "NO-GO"
                reasoning = f"❌ Signalé hors secteur par l'expert ({feedback.get('user_name', 'Analyste')}) : Faux positif exclu."
                red_flags.append("Signalé hors secteur par l'analyste métier.")
        else:
            # Active Learning vocabulary adjustment for unreviewed tenders
            full_tender_text = f"{tender_data.get('title', '')} {tender_data.get('prestation_type', '')}"
            learned_delta, matched_terms = feedback_manager.calculate_active_learning_adjustment(full_tender_text, feedback_profile_key)
            if learned_delta != 0.0 and not is_cancelled and not is_expired:
                overall_score = min(100.0, max(0.0, round(overall_score + learned_delta, 1)))
                learned_bonus = learned_delta
                verdict = _canonical_verdict(overall_score)
                if matched_terms:
                    reasoning += f" • 🧠 Modèle calibré par retours d'expérience (+{learned_delta}% sur: {', '.join(matched_terms[:3])})"

            # Category Weights (YAML) & Swipe Tuner Category Bias (Matériel vs Services vs Travaux)
            if not is_cancelled and not is_expired:
                main_cat = (tender_data.get("main_category") or "").strip()
                cat_weights = getattr(getattr(profile, "macro_filters", None), "category_weights", None) or {}
                if cat_weights and main_cat:
                    cw = next((float(v) for k, v in cat_weights.items() if k.lower() == main_cat.lower()), None)
                    if cw is not None and cw != 1.0:
                        overall_score = min(100.0, max(0.0, round(overall_score * max(0.0, cw), 1)))
                        reasoning += f" • ⚖️ Pondération nature ({main_cat}: ×{cw:.2f})"
                try:
                    from src.engine.active_learning import active_tuner
                    prof_key = getattr(profile, "profile_id", None) or profile.profile_name
                    cat_delta = active_tuner.get_category_adjustment_pct(prof_key, main_cat)
                    if cat_delta != 0.0:
                        overall_score = min(100.0, max(0.0, round(overall_score + cat_delta, 1)))
                        reasoning += f" • 🎯 Préférence Swipe ({main_cat}: {'+' if cat_delta > 0 else ''}{cat_delta:.0f}%)"
                except Exception:
                    pass
                verdict = _canonical_verdict(overall_score)

        # Strict invariant: NO-GO tenders must never carry a score above 44.0
        if not is_cancelled and not is_expired and verdict == "NO-GO" and overall_score > 44.0:
            raw_fit_x_before_cap = overall_score
            overall_score = 44.0

        # --- Stage 6: CPS Extraction, X/Y/Z Opportunity Drivers & Antigravity Manual Study ---
        cps_findings = CPSDeterministicExtractor.extract(tender_data)
        show_hw = getattr(profile, "show_hardware_dependency", None)
        if show_hw is None:
            show_hw = bool(getattr(getattr(profile, "scoring_weights", None), "enable_hardware_damping", False))
        xyz_res = OpportunityXYZEngine.evaluate(
            tender_data=tender_data,
            technical_fit_x=overall_score,
            hardware_dependency=(ai_diag.hardware_dependency if ai_diag else "NONE"),
            primary_domain=(ai_diag.primary_domain if ai_diag else ""),
            cps_findings=cps_findings,
            profile_name=getattr(profile, "profile_name", None),
            show_hardware_dependency=bool(show_hw),
        )

        raw_engine_x = overall_score
        raw_engine_verdict = verdict
        ag_study: Optional[AntigravityStudyRecord] = (
            antigravity_study_manager.get_study(portal_id) if portal_id else None
        )
        has_ag_override = ag_study is not None and not is_cancelled and not is_expired
        if has_ag_override:
            overall_score = round(ag_study.opportunity_score, 1)
            verdict = ag_study.verdict
            if ag_study.why_reasons:
                reasoning = f"🧠 Étude Experte ({ag_study.priority_tier}) : " + " • ".join(ag_study.why_reasons[:3])
            xyz_res = OpportunityXYZResult(
                opportunity_score=ag_study.opportunity_score,
                technical_fit_x=ag_study.technical_fit_x or overall_score,
                commercial_value_y=ag_study.commercial_value_y or xyz_res.commercial_value_y,
                win_probability_z=ag_study.win_probability_z or xyz_res.win_probability_z,
                priority_tier=ag_study.priority_tier,
                attention_drivers=[
                    AttentionDriver(axis="X", impact="EXPERT", label="Analyse Experte", detail=r)
                    for r in ag_study.why_reasons[:5]
                ] or xyz_res.attention_drivers,
                cps_findings=cps_findings,
                source="expert_study",
            )

        xyz_dict = xyz_res.model_dump()
        if raw_fit_x_before_cap is not None:
            xyz_dict["raw_fit_x"] = raw_fit_x_before_cap
        if has_ag_override:
            xyz_dict["raw_engine_x"] = raw_engine_x
            xyz_dict["raw_engine_verdict"] = raw_engine_verdict

        return CascadeEvaluationResult(
            overall_score=overall_score,
            decision_recommendation=verdict,
            coverage_score=coverage_score,
            lexical_score=lexical_score,
            feasibility_score=feasibility_score,
            line_item_matches=item_evals,
            red_flags=red_flags,
            llm_reasoning=reasoning,
            alignment_feedback=feedback_status,
            learned_exemplar_bonus=learned_bonus,
            ai_matching_rate=ai_diag.matching_rate if ai_diag else None,
            primary_domain=ai_diag.primary_domain if ai_diag else None,
            detected_technologies=ai_diag.detected_technologies if ai_diag else None,
            hardware_dependency=ai_diag.hardware_dependency if ai_diag else None,
            xyz_evaluation=xyz_dict,
            antigravity_study=ag_study.model_dump() if ag_study else None,
        )
