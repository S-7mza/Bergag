import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from src.engine.ai_diagnostician import AIAvisDiagnostician
from src.engine.lexical_matcher import matches_normalized_term, strip_accents, tokenize
from src.engine.scoring_cascade import ScoringCascadeEngine
from src.profiles.loader import load_profile


def test_matches_normalized_term_preserves_two_char_domain_acronyms():
    txt_ultrasound = strip_accents(
        "Réparation d'échographe portable marque SONOSCAPE avec changement des pièces défectueuses"
    )
    toks_ultrasound = tokenize(txt_ultrasound)
    assert matches_normalized_term("pc portable", txt_ultrasound, toks_ultrasound) is False
    assert matches_normalized_term("reparation pc", txt_ultrasound, toks_ultrasound) is False
    assert matches_normalized_term("pc de bureau", txt_ultrasound, toks_ultrasound) is False
    assert matches_normalized_term("reparation pc bureau", txt_ultrasound, toks_ultrasound) is False

    txt_ge_med = strip_accents("maintenance et réparation d'échographe portable GE MEDICAL SYSTEMS LOGIQ V2")
    toks_ge_med = tokenize(txt_ge_med)
    assert matches_normalized_term("pc portable", txt_ge_med, toks_ge_med) is False
    assert matches_normalized_term("ce medical", txt_ge_med, toks_ge_med) is False

    # Legitimate IT phrases (including French stopwords like 'de' and 'd'') MUST still match
    txt_laptop = strip_accents("Acquisition de 10 PC portables Dell Latitude i7 16 Go")
    assert matches_normalized_term("pc portable", txt_laptop, tokenize(txt_laptop)) is True

    txt_repair = strip_accents("Entretien et réparation de PC de bureau et cartouches d'encre")
    toks_repair = tokenize(txt_repair)
    assert matches_normalized_term("reparation pc", txt_repair, toks_repair) is True
    assert matches_normalized_term("pc de bureau", txt_repair, toks_repair) is True
    assert matches_normalized_term("cartouche d'encre", txt_repair, toks_repair) is True

    txt_radio = strip_accents("Réparation de poste radio portable VHF")
    assert matches_normalized_term("pc portable", txt_radio, tokenize(txt_radio)) is False

    txt_cam = strip_accents("Fourniture de caméras thermiques industrielles")
    assert matches_normalized_term("camera ip", txt_cam, tokenize(txt_cam)) is False
    txt_cam_ip = strip_accents("Fourniture et pose de caméras IP PoE")
    assert matches_normalized_term("camera ip", txt_cam_ip, tokenize(txt_cam_ip)) is True


def test_sonoscape_and_ge_ultrasound_score_zero_on_it_and_high_on_medical():
    future = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
    it_prof = load_profile("it_hardware")
    med_prof = load_profile("medical_pharma")
    engine = ScoringCascadeEngine()
    diag = AIAvisDiagnostician()

    for idx, title in enumerate([
        "Réparation d'échographe portable marque SONOSCAPE avec changement des pièces défectueuses",
        "maintenance et réparation d’échographe portable de marque GE MEDICAL SYSYTEMS modèle LOGIQ V2",
    ], 1):
        tender = {
            "portal_id": 980000 + idx,
            "reference": f"MED-{idx}/2026",
            "title": title,
            "main_category": "Services",
            "prestation_type": "Entretien et réparation de matériel technique, de mobilier et des installations techniques",
            "execution_location": "Rabat",
            "deadline_at": future,
            "line_items": [{"item_order": 1, "designation": title, "technical_specs": title, "quantity": 1, "unit": "unité"}],
        }
        it_res = asyncio.run(engine.evaluate_tender(tender, it_prof))
        it_ai = diag.diagnose_tender(tender, profile=it_prof)
        assert it_res.coverage_score == 0.0
        assert it_res.overall_score < 25.0
        assert it_ai.matching_rate == 0.0
        assert it_ai.detected_technologies == []

        med_ai = diag.diagnose_tender(tender, profile=med_prof)
        assert med_ai.matching_rate >= 65.0
        assert "ce medical" not in med_ai.detected_technologies

    # Legitimate hospital IT tender for radiology department must still score high on IT
    hosp_it = {
        "portal_id": 980010,
        "reference": "IT-HOSP/2026",
        "title": "Acquisition de matériel informatique (PC et imprimantes) pour le service de radiologie",
        "main_category": "Fournitures",
        "prestation_type": "Achat de matériel technique, de logiciels et de matériel informatique",
        "execution_location": "Rabat",
        "deadline_at": future,
        "line_items": [{"item_order": 1, "designation": "PC portable et imprimante laser", "technical_specs": "i7 SSD", "quantity": 5, "unit": "unité"}],
    }
    hosp_res = asyncio.run(engine.evaluate_tender(hosp_it, it_prof))
    hosp_ai = diag.diagnose_tender(hosp_it, profile=it_prof)
    assert hosp_res.coverage_score == 100.0
    assert hosp_ai.matching_rate >= 70.0
