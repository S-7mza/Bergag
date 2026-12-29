"""Offline unit tests for Phase 1 Source-Grounded OCR Document Reader helpers and templates."""
from pathlib import Path

from src.api.routes.attachments import _detect_ocr_verification_alerts, _split_text_into_pages

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_split_text_into_pages_and_blocks_preserves_wording():
    raw = (
        "--- Page 1 ---\n"
        "AVIS D'ACHAT SUR BONS DE COMMANDE N° 70//2026\n"
        "Article 1 : Objet\n"
        "Prestations d'études techniques.\n"
        "Suite de la phrase sur une autre ligne.\n"
        "- Phase 1 : Études\n"
        "--- Page 2 ---\n"
        "Date limite : 21/10/2 à 16:00\n"
        "Caution provisoire 5 000 DH au bureau d'ordre.\n"
        "Travaux estimés à 4 500 000 DH TTC à titre indicatif.\n"
        "Contact : presidence@um5.ac.ma\n"
    )
    pages = _split_text_into_pages(raw)
    assert [p["page_no"] for p in pages] == [1, 2]
    assert pages[0]["blocks"][0]["type"] == "heading"
    assert any(b["type"] == "bullet" and "Phase 1" in b["text"] for b in pages[0]["blocks"])
    assert any("Prestations d'études techniques. Suite de la phrase" in b["text"] for b in pages[0]["blocks"])


def test_detect_ocr_verification_alerts_sorted_by_impact():
    raw = (
        "--- Page 1 ---\n"
        "Avis n° 70//2026\n"
        "Forfait Qté Désignation\n"
        "--- Page 2 ---\n"
        "Date limite : 21/10/2 à 16:00\n"
        "Caution 5 000 DH dépôt physique au bureau d'ordre.\n"
        "Travaux estimés à 4 500 000 DH TTC.\n"
        "Email : presidence@um5.ac.ma\n"
    )
    pages = _split_text_into_pages(raw)
    alerts = _detect_ocr_verification_alerts(pages, is_scanned=True, has_tables=False)
    codes = [a["code"] for a in alerts]
    assert "ambiguous_date" in codes
    assert "double_slash_ref" in codes
    assert "caution_procedure" in codes
    assert "works_estimate" in codes
    assert "flattened_table" in codes
    assert "ocr_contacts" in codes
    # Strict priority ordering: critical before high before medium
    order = {"critical": 0, "high": 1, "medium": 2}
    assert [order[a["priority"]] for a in alerts] == sorted(order[a["priority"]] for a in alerts)
    # Page pointers retained
    by_code = {a["code"]: a for a in alerts}
    assert by_code["double_slash_ref"]["page_no"] == 1
    assert by_code["ambiguous_date"]["page_no"] == 2


def test_shared_ocr_reader_modal_wired_in_avis_and_ao():
    modal = (REPO_ROOT / "src/api/templates/partials/offer_ocr_reader_modal.html").read_text(encoding="utf-8")
    for token in ("Structuré", "Tableaux", "OCR brut", "Original", "ocr-reader-workspace", "ocr-reader-bidi", "docPreviewData"):
        assert token in modal
    app_css = (REPO_ROOT / "src/api/static/css/app.css").read_text(encoding="utf-8")
    assert "grid-template-columns: 44% 56%;" in app_css
    base_html = (REPO_ROOT / "src/api/templates/layouts/base.html").read_text(encoding="utf-8")
    assert "app.css?v=20261229b" in base_html
    for tpl in ("src/api/templates/pages/avis_detail.html", "src/api/templates/pages/ao_detail.html"):
        html = (REPO_ROOT / tpl).read_text(encoding="utf-8")
        assert 'partials/offer_ocr_reader_modal.html' in html
