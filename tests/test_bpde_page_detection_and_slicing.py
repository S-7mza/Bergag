"""Offline regression tests reproducing AO #10001059427 missed-BPDE bugs."""

from __future__ import annotations

from src.api.routes.ao_brief import _smart_slice_procurement_text
from src.engine.v3.bpde_vision import find_bpde_pages_in_ocr_text
from src.engine.v3.gates import evaluate_release_gates


_REAL_10001059427_OCR_SNIPPET = """
--- File: AO n°23-2026/RC AO n°23-2026.pdf ---
--- Page 1 ---
Règlement de consultation Article 1: Objet du marché.
--- Page 7 ---
Bordereau des prix-détail estimatif dont le modèle figure dans le dossier d'appel d'offres.

--- File: AO n°23-2026/CPS AO n°23-2026_compressed.pdf ---
--- Page 1 ---
Cahier des prescriptions spéciales.
--- Page 3 ---
Article 3 : Pièces constitutives du marché. 3. Le bordereau des prix détail estimatif.
--- Page 33 ---
BORDEREAU DES PRIX-DETAIL ESTIMATIF Appel d'offres ouvert simplifié sur offres de prix n° 23/2026/MIATNRA. Objet : Acquisition et installation des climatiseurs. N° UNITE DE Prix unitaire Quantité en DH (HT) | Total | 1 CLIMATISEUR SPLIT SYSTEME MURAL INVERTER 9 000 BTU/H Unité 05 2 CLIMATISEUR SPLIT SYSTEME MURAL INVERTER 12 000 BTU/H Unité 05 3 CLIMATISEUR SPLIT SYSTEME MURAL INVERTER 18 000 BTU/H Unité 05 4 CLIMATISEUR SPLIT SYSTEME MURAL INVERTER 24 000 BTU/H Unité 02 5 CLIMATISEUR ARMOIRE DE PRÉCISION 20,1 kW Unité 01 Total HT Taux TVA (20%) Total TTC Signature et cachet du concurrent « CPS » 3
--- Page 34 ---
MAITRE D'OUVRAGE TITULAIRE (lu et accepté manuscrite)
"""


def test_find_bpde_pages_in_ocr_text_finds_page_33_not_prose():
    pages = find_bpde_pages_in_ocr_text(
        _REAL_10001059427_OCR_SNIPPET,
        pdf_filename="AO n°23-2026/CPS AO n°23-2026_compressed.pdf",
        total_pages=34,
        max_pages=4,
    )
    assert 33 in pages
    assert 3 not in pages  # Prose mention "Article 3: Le bordereau des prix" must NOT false-positive
    assert 7 not in pages  # RC PDF mention must NOT leak into CPS PDF scope


def test_smart_slice_preserves_late_bpde_even_after_heavy_article_boilerplate():
    # Simulate 25 pages of "Article N" boilerplate (~25,000 chars) followed by the real BPDE on Page 33
    boilerplate = "\n\n".join(
        f"Article {i} : Clauses administratives générales et obligations diverses du titulaire du marché n°23/2026. " * 6
        for i in range(1, 36)
    )
    bpde_block = (
        "--- Page 33 ---\n"
        "BORDEREAU DES PRIX-DETAIL ESTIMATIF N° Désignation Unité Quantité Prix unitaire HT Total HT "
        "1 CLIMATISEUR SPLIT INVERTER 9 000 BTU/H Unité 05 "
        "2 CLIMATISEUR SPLIT INVERTER 12 000 BTU/H Unité 05 "
        "5 CLIMATISEUR ARMOIRE DE PRECISION 20,1 kW Unité 01 Total TTC"
    )
    full_cps = f"CPS INTRO.\n\n{boilerplate}\n\n{bpde_block}\n\nPage 34 Fin."
    assert len(full_cps) > 20000

    sliced, truncated = _smart_slice_procurement_text(full_cps, slice_limit=6000)
    assert truncated is True
    assert "BORDEREAU DES PRIX-DETAIL ESTIMATIF" in sliced
    assert "9 000 BTU/H" in sliced
    assert "20,1 kW" in sliced


def test_gate_g3_fails_honestly_when_bpde_exists_but_unparsed():
    report = {
        "regulatory_regime": {"regime_code": "DECREE_2_22_431", "award_mode": "mieux_disante"},
        "commercial_analysis": {"price_status": "NEEDS_REVIEW", "recommended_price": {"selling_price_ttc": 1000.0}},
        "pricing_limits": {"pricing_applicability": "APPLICABLE"},
        "invariants": {"reconciled": True, "drifts": []},
    }
    res = evaluate_release_gates(
        report,
        archive_coverage={"unread_zip_files": [], "unsupported_files": [], "truncated_bpde_pages": [33]},
        request_spans={"payload_sha256": "abc"},
    )
    assert res["gates"]["G3"]["status"] == "FAIL"
    assert "bpde_present_unparsed_pages:33" in res["gates"]["G3"]["assertions_failed"]
