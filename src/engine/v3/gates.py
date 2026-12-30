"""Deterministic G1–G10 Release Gates for Mostachar AO Analysis (Blueprint v3 Phase D).

Any failed S0 gate prevents `READY_FOR_HUMAN_APPROVAL` and hides unverified prices,
while keeping extracted facts, unread files, and next actions visible (never a blank screen).
Passing all technical gates makes a run eligible for human approval — NEVER auto-approved.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional

from src.engine.v3.reconcile import validate_report_invariants


def _gate(
    status: str,
    severity: str,
    reason: str,
    failed: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "status": status,  # PASS | FAIL | NOT_APPLICABLE | MANUAL_REVIEW
        "severity": severity,  # S0 | S1 | S2
        "reason": reason,
        "assertions_failed": list(failed or []),
    }


def evaluate_release_gates(
    report: Dict[str, Any],
    *,
    archive_coverage: Optional[Dict[str, Any]] = None,
    request_spans: Optional[Dict[str, Any]] = None,
    tenant_scoped: bool = True,
    dce_wrapped_untrusted: bool = True,
    human_approved: bool = False,
    privacy_metadata_present: bool = True,
    doc_verification_status: Optional[str] = None,
    doc_verification_error: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate G1–G10 deterministically and return publication state + price visibility."""
    pl = report.get("pricing_limits") if isinstance(report.get("pricing_limits"), dict) else {}
    rr = pl.get("rule_resolution") if isinstance(pl.get("rule_resolution"), dict) else {}
    ca = report.get("commercial_analysis") if isinstance(report.get("commercial_analysis"), dict) else {}
    rec = ca.get("recommended_price") if isinstance(ca.get("recommended_price"), dict) else {}
    opp = report.get("opportunity") if isinstance(report.get("opportunity"), dict) else {}
    dec = report.get("decision") if isinstance(report.get("decision"), dict) else {}
    cov = archive_coverage if isinstance(archive_coverage, dict) else {}

    gates: Dict[str, Dict[str, Any]] = {}

    # G1 — Regime & rule applicability (S0)
    g1_fail: List[str] = []
    reg = str(rr.get("legal_regime") or pl.get("regulation_regime") or "UNKNOWN").upper()
    if reg in ("", "UNKNOWN"):
        g1_fail.append("legal_regime_unknown")
    award_mode = str(pl.get("award_mode") or "unknown").lower()
    if rr.get("pricing_applicability") != "NOT_APPLICABLE" and award_mode == "unknown":
        g1_fail.append("award_mode_unconfirmed")
    if rr.get("thresholds_status") == "SDL_INTERNAL_RULE_REQUIRED" and pl.get("thresholds_source") != "DOCUMENT_EXPLICIT":
        g1_fail.append("sdl_thresholds_not_confirmed_in_rc")
    gates["G1"] = (
        _gate("PASS", "S0", "Régime juridique, catégorie et règle d'attribution résolus.")
        if not g1_fail
        else _gate("FAIL", "S0", "Régime ou mode d'attribution non confirmé.", g1_fail)
    )

    # G2 — Price readiness & Art. 44 safety (S0)
    p_app = str(rr.get("pricing_applicability") or pl.get("pricing_applicability") or "APPLICABLE").upper()
    sell_ttc = rec.get("selling_price_ttc")
    if p_app == "NOT_APPLICABLE":
        gates["G2"] = _gate("NOT_APPLICABLE", "S0", "Aucune offre financière requise à ce stade (ex. AMI).")
    else:
        g2_fail: List[str] = []
        bpde_lines = [b for b in (pl.get("bpde_lines") or []) if isinstance(b, dict)]
        rollup = pl.get("bpde_cost_rollup") if isinstance(pl.get("bpde_cost_rollup"), dict) else {}
        if sell_ttc is not None and float(sell_ttc or 0) > 0:
            if not bpde_lines and not (ca.get("line_costs") or []):
                g2_fail.append("price_with_zero_lines")
            if not rollup.get("complete") and not (ca.get("price_status") == "READY_FOR_REVIEW"):
                g2_fail.append("cost_basis_unverified")
            elif rollup.get("complete") and rollup.get("grounded_spend_pct") is not None:
                # Never certify blind AI guesses as verified cost basis!
                g_pct = float(rollup.get("grounded_spend_pct") or 0.0)
                top_ungrounded = list(rollup.get("ungrounded_top_lines") or [])
                has_big_ungrounded = any(float(u.get("share_pct") or 0.0) > 25.0 for u in top_ungrounded if isinstance(u, dict))
                if g_pct < 60.0 or has_big_ungrounded:
                    g2_fail.append("cost_basis_unverified")
                    g2_fail.append("needs_quote_verification")
            low_b = pl.get("legal_low_ttc")
            hi_b = pl.get("hard_ceiling_ttc") or pl.get("legal_ceiling_ttc")
            if low_b is not None and float(sell_ttc) < float(low_b):
                g2_fail.append("art44_abnormally_low_breach")
            if hi_b is not None and float(sell_ttc) > float(hi_b):
                g2_fail.append("art44_excessive_breach")
        else:
            g2_fail.append("price_not_ready")
        gates["G2"] = (
            _gate("PASS", "S0", "Prix fondé sur une base de coûts complète et conforme aux bornes.")
            if not g2_fail
            else _gate("FAIL", "S0", "Prix non prêt ou hors bornes légales.", g2_fail)
        )

    # G3 — Coverage, 100% archive accounting & mandatory document verification (S0)
    g3_fail: List[str] = []
    if cov.get("unread_zip_files"):
        g3_fail.append(f"unread_zip_files:{len(cov['unread_zip_files'])}")
    if cov.get("unsupported_files"):
        g3_fail.append(f"unsupported_files:{len(cov['unsupported_files'])}")
    if cov.get("truncated_bpde_pages"):
        g3_fail.append(f"bpde_present_unparsed_pages:{','.join(str(p) for p in cov['truncated_bpde_pages'])}")
    if not cov and not request_spans:
        g3_fail.append("no_archive_or_span_manifest")
    doc_ver_failed = str(doc_verification_status or "").upper() in ("FAILED", "ERROR")
    if doc_ver_failed:
        g3_fail.append("doc_verification_failed")
    gates["G3"] = (
        _gate("PASS", "S0", "100% des pièces du dossier comptabilisées et vérifiées.")
        if not g3_fail
        else _gate(
            "FAIL",
            "S0",
            (
                f"Vérification des pièces obligatoires échouée ({doc_verification_error})."
                if doc_ver_failed and doc_verification_error
                else (
                    "Vérification des pièces obligatoires incomplète."
                    if doc_ver_failed
                    else "Pièce(s) non lue(s) ou non prise(s) en charge."
                )
            ),
            g3_fail,
        )
    )

    # G4 — Evidence / request-span provenance (S0)
    g4_fail: List[str] = []
    if request_spans is None or not request_spans.get("payload_sha256"):
        g4_fail.append("missing_request_spans_sha256")
    gates["G4"] = (
        _gate("PASS", "S0", "Empreinte des extraits réellement transmis enregistrée.")
        if not g4_fail
        else _gate("FAIL", "S0", "Preuve des extraits transmis absente.", g4_fail)
    )

    # G5 — Single source of truth & invariants (S0)
    inv_issues = validate_report_invariants(report)
    gates["G5"] = (
        _gate("PASS", "S0", "Tous les montants et textes dérivent d'une source unique cohérente.")
        if not inv_issues
        else _gate("FAIL", "S0", "Contradictions internes détectées.", inv_issues)
    )

    # G6 — Critical dates & milestones (S1)
    g6_fail: List[str] = []
    if not opp.get("submission_deadline"):
        g6_fail.append("submission_deadline_missing")
    if (rr.get("site_visit_rule") or {}).get("schedule_anomaly"):
        g6_fail.append("site_visit_schedule_anomaly")
    gates["G6"] = (
        _gate("PASS", "S1", "Dates critiques présentes sans anomalie de calendrier.")
        if not g6_fail
        else _gate("FAIL", "S1", "Date critique manquante ou anomalie de calendrier.", g6_fail)
    )

    # G7 — Tenant isolation (S0)
    gates["G7"] = (
        _gate("PASS", "S0", "Isolation locataire (tenant_id / RLS) confirmée.")
        if tenant_scoped
        else _gate("FAIL", "S0", "Contexte locataire manquant.", ["tenant_scope_missing"])
    )

    # G8 — Prompt-injection & untrusted DCE wrapping (S0)
    gates["G8"] = (
        _gate("PASS", "S0", "Texte DCE isolé via wrap_untrusted_dce.")
        if dce_wrapped_untrusted
        else _gate("FAIL", "S0", "Texte DCE non isolé contre l'injection de prompt.", ["unwrapped_dce"])
    )

    # G9 — Privacy / data-handling metadata (S1)
    gates["G9"] = (
        _gate("PASS", "S1", "Traçabilité des données transmises au fournisseur enregistrée.")
        if privacy_metadata_present
        else _gate("FAIL", "S1", "Métadonnées confidentialité / fournisseur incomplètes.", ["privacy_meta_missing"])
    )

    # G10 — Human approval (NEVER automatic)
    gates["G10"] = (
        _gate("PASS", "S0", "Approbation humaine explicite enregistrée.")
        if human_approved
        else _gate("MANUAL_REVIEW", "S0", "Approbation humaine requise avant soumission.")
    )

    s0_failed = [gid for gid, g in gates.items() if g["severity"] == "S0" and g["status"] == "FAIL"]
    s1_failed = [gid for gid, g in gates.items() if g["severity"] == "S1" and g["status"] == "FAIL"]

    if doc_ver_failed:
        pub_status = "INCOMPLETE"
    elif s0_failed:
        pub_status = "REVIEW_REQUIRED"
    elif s1_failed:
        pub_status = "REVIEW_REQUIRED"
    elif human_approved:
        pub_status = "APPROVED"
    else:
        pub_status = "READY_FOR_HUMAN_APPROVAL"

    price_visible = (
        gates["G2"]["status"] == "PASS"
        and gates["G3"]["status"] == "PASS"
        and gates["G5"]["status"] == "PASS"
        and gates["G7"]["status"] == "PASS"
    )

    canonical_bytes = json.dumps(
        {
            "portal_id": (report.get("meta") or {}).get("portal_id"),
            "verdict": dec.get("verdict"),
            "recommended_price": rec,
            "s0_failed": s0_failed,
            "s1_failed": s1_failed,
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    snapshot_sha256 = hashlib.sha256(canonical_bytes).hexdigest()

    return {
        "gates": gates,
        "s0_failed": s0_failed,
        "s1_failed": s1_failed,
        "all_s0_passed": len(s0_failed) == 0,
        "publication_status": pub_status,
        "price_visible": price_visible,
        "snapshot_sha256": snapshot_sha256,
    }
