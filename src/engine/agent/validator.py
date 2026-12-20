"""Deterministic AO/BDC Validator Mode rubric engine (Slice 2 — Commission d'Ouverture mindset)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import yaml

RUBRICS_DIR = Path(__file__).parent / "data" / "rubrics"
_SEVERITY_RANK = {"blocking": 0, "major": 1, "minor": 2, "info": 3}
_VALID_STATUSES = {"PROVIDED_AND_VALID", "NOT_APPLICABLE"}
_EXPIRED_STATUSES = {"PROVIDED_BUT_EXPIRED", "PROVIDED_BUT_INCOMPLETE", "PROVIDED_BUT_SCOPE_MISMATCH"}


def load_rubric(procedure_type: str) -> Dict[str, Any]:
    fname = "ao_ouvert_v1.yaml" if (procedure_type or "bdc").lower() == "ao" else "bdc_art91_v1.yaml"
    return yaml.safe_load((RUBRICS_DIR / fname).read_text(encoding="utf-8")) or {}


def run_deterministic_validator(
    *,
    procedure_type: str,
    evidence_docs: Sequence[Dict[str, Any]],
    dce_models_detected: Optional[Dict[str, str]] = None,
    portal_max_file_mb: int = 15,
    oversized_files: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Evaluate procedure rubric deterministically; return severity-sorted findings."""
    rubric = load_rubric(procedure_type)
    by_id = {str(d.get("document_id") or ""): d for d in evidence_docs if isinstance(d, dict)}
    findings: List[Dict[str, Any]] = []

    # 1. P1 buyer-supplied official model alert (critical AO/BDC rejection trap)
    models = dce_models_detected or {}
    if models:
        findings.append({
            "finding_id": "P1-BUYER-MODEL",
            "severity": "blocking",
            "category": "form",
            "title": "Modèle officiel de l'acheteur détecté dans le DCE (priorité P1)",
            "rule_source": "DCE",
            "explanation": f"Pièces officielles détectées : {', '.join(f'{k}: {v}' for k, v in models.items())}. Ne pas utiliser un modèle générique à la place.",
            "suggested_fix": "Renseigner en priorité les modèles officiels fournis dans le DCE.",
            "indicatif": True,
        })

    # 2. Portal file size check
    for f in (oversized_files or []):
        findings.append({
            "finding_id": f"SIZE-{f.get('name', 'file')}",
            "severity": "blocking",
            "category": "form",
            "title": f"Fichier supérieur à {portal_max_file_mb} Mo : {f.get('name')}",
            "rule_source": "Portail (limite configurable — à vérifier)",
            "explanation": f"Taille estimée : {f.get('size_mb')} Mo > {portal_max_file_mb} Mo.",
            "suggested_fix": "Compresser le PDF ou scinder les annexes sans altérer la lisibilité.",
            "indicatif": True,
        })

    # 3. Rubric checks against evidence register
    for chk in rubric.get("checks") or []:
        match_ids = list(chk.get("match_doc_ids") or [])
        matched_rows = [by_id[mid] for mid in match_ids if mid in by_id]
        if not matched_rows:
            findings.append({
                "finding_id": chk["id"],
                "severity": chk["severity"],
                "category": chk["category"],
                "title": f"{chk['title']} — non vérifié",
                "rule_source": chk["rule_source"],
                "explanation": "Pièce non renseignée dans le registre des justificatifs.",
                "suggested_fix": chk["fix"],
                "evidence_status": "NOT_PROVIDED",
                "indicatif": True,
            })
            continue

        for row in matched_rows:
            ev_status = str(row.get("evidence_status") or "NOT_PROVIDED")
            if ev_status in _VALID_STATUSES:
                continue
            sev = "blocking" if ev_status in _EXPIRED_STATUSES else chk["severity"]
            findings.append({
                "finding_id": f"{chk['id']}:{row.get('document_id')}",
                "severity": sev,
                "category": chk["category"],
                "title": f"{row.get('document_name') or chk['title']} ({ev_status})",
                "rule_source": chk["rule_source"],
                "explanation": f"Statut actuel : {ev_status}.",
                "suggested_fix": chk["fix"],
                "evidence_status": ev_status,
                "indicatif": True,
            })

    findings.sort(key=lambda f: _SEVERITY_RANK.get(str(f.get("severity")), 9))
    blocking_cnt = sum(1 for f in findings if f["severity"] == "blocking")
    return {
        "procedure_type": (procedure_type or "bdc").lower(),
        "rubric_version": rubric.get("version", "1.0"),
        "rubric_verified": bool(rubric.get("verified", False)),
        "blocking_count": blocking_cnt,
        "ready_for_submission": blocking_cnt == 0,
        "label": "indicatif — ne remplace pas une revue humaine",
        "findings": findings,
    }
