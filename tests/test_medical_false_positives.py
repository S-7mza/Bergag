"""Regression tests for polysemous sewing/confection false positives in `medical_pharma`."""

from pathlib import Path

from src.engine.ai_diagnostician import AIAvisDiagnostician
from src.engine.lexical_matcher import LexicalMatcher
from src.profiles.loader import load_profile


def _load_medical():
    return load_profile("medical_pharma")


def _blob(tender: dict) -> str:
    parts = [tender["title"]] + [it.get("designation", "") for it in tender.get("line_items", [])]
    return " ".join(parts)


def test_sewing_machines_bdc_438634_is_rejected_by_medical_pharma():
    profile = _load_medical()
    tender = {
        "title": "Acquisition de machines de confection au profit des centres sociaux relevant de la Direction Régionale de l'Entraide Nationale de la Région Marrakech-Safi.",
        "buyer_name": "DIRECTION REGIONALE DE L'ENTRAIDE NATIONALE - MARRAKECH - SAFI",
        "main_category": "Fournitures",
        "line_items": [
            {"designation": "Machine Piqueuse plat à 1 Aiguille mécanique", "technical_specs": ""},
            {"designation": "Machine surjeteuse", "technical_specs": ""},
            {"designation": "Machine à broder professionnelle", "technical_specs": ""},
        ],
    }
    passed, veto_reason, _ = LexicalMatcher.evaluate(_blob(tender), profile)
    assert passed is False
    assert veto_reason

    diag = AIAvisDiagnostician._diagnose_for_profile(tender, profile)
    assert diag.verdict == "NO-GO"
    assert diag.matching_rate <= 18.0
    assert "aiguille" not in [t.lower() for t in diag.detected_technologies]


def test_confection_material_bdc_437736_is_rejected_by_medical_pharma():
    profile = _load_medical()
    tender = {
        "title": "Acquisition de matériel de confection pour les CEF relevant de la direction provinciale de l'Entraide Nationale",
        "buyer_name": "Entraide Nationale",
        "main_category": "Fournitures",
        "line_items": [
            {"designation": "Aiguilles pour machine à coudre", "technical_specs": ""},
        ],
    }
    passed, veto_reason, _ = LexicalMatcher.evaluate(_blob(tender), profile)
    assert passed is False
    assert veto_reason

    diag = AIAvisDiagnostician._diagnose_for_profile(tender, profile)
    assert diag.verdict == "NO-GO"
    assert diag.matching_rate <= 18.0


def test_real_medical_needle_tender_still_matches_medical_pharma():
    profile = _load_medical()
    tender = {
        "title": "Achat d'aiguilles hypodermiques stériles et seringues à usage unique pour l'hôpital",
        "buyer_name": "Centre Hospitalier Provincial",
        "main_category": "Fournitures",
        "line_items": [
            {"designation": "Aiguille hypodermique stérile 21G usage unique", "technical_specs": ""},
            {"designation": "Seringue stérile 5ml sans latex", "technical_specs": ""},
        ],
    }
    passed, _, _ = LexicalMatcher.evaluate(_blob(tender), profile)
    assert passed is True

    diag = AIAvisDiagnostician._diagnose_for_profile(tender, profile)
    assert diag.verdict in ("CONSIDER", "GO")
    assert diag.matching_rate >= 60.0
