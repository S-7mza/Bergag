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


def test_fire_extinguisher_437202_is_rejected():
    profile = _load_medical()
    tender = {
        "title": "Recharge et Entretien des extincteurs installés dans les établissements de formation",
        "buyer_name": "OFPPT",
        "main_category": "Fournitures",
        "line_items": [
            {"designation": "Extincteur à poudre ABC 6kg sans poudre agglomérée", "technical_specs": ""},
        ],
    }
    passed, veto_reason, _ = LexicalMatcher.evaluate(_blob(tender), profile)
    assert passed is False
    assert veto_reason
    diag = AIAvisDiagnostician._diagnose_for_profile(tender, profile)
    assert diag.verdict == "NO-GO"
    assert diag.matching_rate <= 18.0


def test_hospital_immunology_lab_and_medtech_tenders_are_kept():
    profile = _load_medical()
    for tender in (
        {
            "title": "Achat d'un automate d'immunologie multiparamétrique pour l'hôpital Mohamed VI",
            "buyer_name": "CHU",
            "main_category": "Fournitures",
            "line_items": [
                {"designation": "Automate d'immunologie avec imprimante intégrée", "technical_specs": ""},
            ],
        },
        {
            "title": "Achat des fongibles de laboratoire pour l'hôpital Moulay Abdellah de Salé",
            "buyer_name": "Hôpital",
            "main_category": "Fournitures",
            "line_items": [
                {"designation": "Fongibles de laboratoire divers", "technical_specs": ""},
            ],
        },
        {
            "title": "Achat d'instrumentation médico-technique",
            "buyer_name": "Ministère de la Santé",
            "main_category": "Fournitures",
            "line_items": [
                {"designation": "Lot d'instrumentation médico-technique", "technical_specs": ""},
            ],
        },
    ):
        passed, veto, _ = LexicalMatcher.evaluate(_blob(tender), profile)
        assert passed is True, f"Unexpected veto on {tender['title']}: {veto}"
        diag = AIAvisDiagnostician._diagnose_for_profile(tender, profile)
        assert diag.verdict in ("CONSIDER", "GO"), f"Unexpected NO-GO on {tender['title']}: {diag.matching_rate}"


def test_single_body_keyword_low_coverage_is_capped():
    profile = _load_medical()
    tender = {
        "title": "Fourniture d'équipements d'atelier polyvalent",
        "buyer_name": "Association",
        "main_category": "Fournitures",
        "line_items": [
            {"designation": "Gants en latex bricolage", "technical_specs": ""},
            {"designation": "Tournevis plat", "technical_specs": ""},
            {"designation": "Marteau de menuisier", "technical_specs": ""},
        ],
    }
    diag = AIAvisDiagnostician._diagnose_for_profile(tender, profile)
    assert diag.verdict == "NO-GO"
    assert diag.matching_rate <= 38.0
    assert any("1 seul mot-clé hors titre" in rf for rf in diag.red_flags_and_gaps)

