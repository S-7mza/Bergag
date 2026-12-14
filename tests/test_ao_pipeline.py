import pytest
from src.ingestion.ao.spider import AoIngestionSpider, AO_PORTAL_ID_OFFSET
from src.engine.ao_scorer import evaluate_ao_lots
from src.alerts.email_dispatcher import render_daily_digest_html
from src.scraper.client import PortalHttpClient


SAMPLE_AO_LISTING_HTML = """
<table class="table-results">
  <tbody>
    <tr>
      <td>1</td>
      <td class="reference">AO-42/2026/MINT</td>
      <td class="objet">
        <a href="/index.php?page=entreprise.EntrepriseDetailConsultation&refConsultation=845123&orgAcronyme=g8h">
          Refonte du portail web institutionnel et plateforme BI décisionnelle
        </a>
      </td>
      <td class="organisme">Ministère de l'Intérieur</td>
      <td class="date-limite">28/12/2026 10:00</td>
    </tr>
  </tbody>
</table>
"""

SAMPLE_AO_DETAIL_HTML = """
<div class="consultation-detail">
  <p>Mode de passation : Appel d'Offres Ouvert (Mieux-disant — offre économiquement la plus avantageuse)</p>
  <p>Estimation des coûts : 1 450 000,00 DH TTC</p>
  <p>Caution provisoire : 22 000,00 DH</p>
  <p>Visite des lieux obligatoire le 12/12/2026 à 10h00.</p>
  <p>Attestations de référence similaires exigées.</p>
  <a href="/index.php?page=entreprise.EntrepriseDownloadDce&refConsultation=845123">Télécharger le DCE</a>
  <div class="lot-item">Lot n° 1 : Fourniture de mobilier de bureau - Estimation : 250 000 DH</div>
  <div class="lot-item">Lot n° 2 : Développement portail web React FastAPI et Datawarehouse BI PowerBI - Estimation : 1 200 000 DH</div>
</div>
"""


def test_ao_spider_listing_and_detail_parsing():
    spider = AoIngestionSpider(PortalHttpClient())
    cards = spider.parse_ao_listing(SAMPLE_AO_LISTING_HTML)
    assert len(cards) == 1
    card = cards[0]
    assert card["portal_id"] == AO_PORTAL_ID_OFFSET + 845123
    assert card["ref_consultation"] == 845123
    assert card["org_acronyme"] == "g8h"
    assert card["source_type"] == "ao"
    assert card["reference"] == "AO-42/2026/MINT"

    detail = spider.parse_ao_detail(SAMPLE_AO_DETAIL_HTML, ref_consultation=845123, org_acronyme="g8h", base_card=card)
    assert detail["estimation_mad"] == 1450000.0
    assert detail["caution_provisoire_mad"] == 22000.0
    assert detail["attribution_mode"] == "Mieux-disant"
    assert detail["visite_obligatoire"] is True
    assert detail["visite_date"] == "12/12/2026"
    assert detail["dce_url"].endswith("refConsultation=845123")
    assert len(detail["lots"]) == 2


def test_ao_lot_level_scoring():
    tender_dict = {
        "portal_id": AO_PORTAL_ID_OFFSET + 845123,
        "title": "Equipement et solutions informatiques",
        "buyer_name": "Ministère Test",
        "main_category": "Services",
        "prestation_type": "Prestations informatiques",
        "line_items": [],
    }
    ao_detail = {
        "estimation_mad": 1200000.0,
        "caution_provisoire_mad": 18000.0,
        "attribution_mode": "Mieux-disant",
        "visite_obligatoire": False,
        "references_requises": [],
        "lots": [
            {"lot_num": 1, "title": "Fourniture de chaises et tables de bureau"},
            {"lot_num": 2, "title": "Développement portail web React FastAPI API REST PostgreSQL et BI"},
        ],
    }
    res = evaluate_ao_lots(tender_dict, ao_detail)
    assert res["best_lot_score"] >= 70.0
    assert "portail web" in res["best_lot_title"].lower()
    assert res["commercial_value_y"] >= 85.0


def test_daily_digest_renders_separate_bdc_and_ao_sections():
    items = [
        {
            "portal_id": 416955,
            "source_type": "bdc",
            "reference": "BC-10/2026",
            "title": "Développement site web",
            "buyer_name": "Institut X",
            "deadline_at": "2026-12-05T10:00:00+00:00",
            "ai_score": 80.0,
            "cascade_score": 86.0,
            "art91_headroom_mad": 200000.0,
            "line_items": [{"item_order": 1, "designation": "Site web", "quantity": 1, "unit": "F"}],
        },
        {
            "portal_id": AO_PORTAL_ID_OFFSET + 845123,
            "source_type": "ao",
            "reference": "AO-42/2026",
            "title": "Plateforme BI & Portail Web",
            "buyer_name": "Ministère Y",
            "deadline_at": "2026-12-28T10:00:00+00:00",
            "ai_score": 88.0,
            "cascade_score": 82.0,
            "portal_url": "https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDetailConsultation&refConsultation=845123",
            "ao_detail": {
                "ref_consultation": 845123,
                "estimation_mad": 1450000.0,
                "caution_provisoire_mad": 22000.0,
                "attribution_mode": "Mieux-disant",
                "lots": [{"lot_num": 1}, {"lot_num": 2}],
            },
            "line_items": [{"item_order": 2, "designation": "Plateforme BI", "quantity": 1, "unit": "Lot"}],
        },
    ]
    html = render_daily_digest_html(items, digest_date="2026-11-29", min_score=70.0)
    assert "Bons de Commande (BDC)" in html
    assert "Appels d'Offres (AO)" in html
    assert "1,450,000 MAD" in html
    assert "Mieux-disant" in html
    assert "refConsultation=845123" in html


def test_ao_opportunity_xyz_decision_logic():
    from datetime import datetime, timedelta, timezone
    from src.engine.opportunity_xyz import OpportunityXYZEngine

    deadline = (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()
    tender_data = {
        "portal_id": AO_PORTAL_ID_OFFSET + 845999,
        "source_type": "ao",
        "title": "Développement d'une plateforme SI & Data Analytics",
        "deadline_at": deadline,
        "ao_detail": {
            "estimation_mad": 1_250_000.0,
            "caution_provisoire_mad": 20_000.0,
            "visite_obligatoire": True,
            "visite_date": "05/12/2026 10:00",
            "attribution_mode": "Mieux-disant",
        },
    }
    res = OpportunityXYZEngine.evaluate(
        tender_data=tender_data,
        technical_fit_x=85.0,
        hardware_dependency="NONE",
        primary_domain="Data & Web",
        buyer_spent_ytd_mad=490_000.0,  # Would trigger BDC Art.91 saturation penalty if not AO
    )
    labels = [d.label for d in res.attention_drivers]
    assert "Enveloppe AO Majeure" in labels
    assert "Plafond Art. 91 Quasi Saturé" not in labels
    assert "Visite des Lieux Obligatoire (AO)" in labels
    assert "Attribution Mieux-Disant" in labels
    assert res.commercial_value_y >= 80.0
    assert res.priority_tier == "P1"


def test_ao_dce_url_normalization_and_zip_folder_discovery(tmp_path):
    import zipfile
    from src.api.routes.feed import _normalize_ao_dce_url, _build_attachment_files_payload

    spider = AoIngestionSpider(PortalHttpClient())
    atexo_html = (
        '<a id="ctl0_CONTENU_PAGE_linkDownloadDce" '
        'href="index.php?page=entreprise.EntrepriseDemandeTelechargementDce&refConsultation=1051414&orgAcronyme=o8p">'
        'Dossier de consultation - 3,76 Mo</a>'
    )
    det = spider.parse_ao_detail(atexo_html, ref_consultation=1051414, org_acronyme="o8p")
    assert det["dce_url"] == (
        "https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDemandeTelechargementDce"
        "&refConsultation=1051414&orgAcronyme=o8p"
    )
    assert _normalize_ao_dce_url("index.php?page=entreprise.EntrepriseDemandeTelechargementDce&refConsultation=123", None, 10000000123).startswith(
        "https://www.marchespublics.gov.ma/index.php"
    )

    zip_path = tmp_path / "tender_10001051414.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("DCE/CPS_Technique.pdf", b"%PDF-1.4 fake pdf")
        zf.writestr("DCE/BPDE.xlsx", b"PK\x03\x04 fake xlsx")

    payload = _build_attachment_files_payload(zip_path, 10001051414, det["dce_url"])
    assert payload["available"] is True
    assert payload["file_count"] == 2
    assert payload["folders"] == ["DCE"]
    pdf_item = next(f for f in payload["files"] if f["filename"] == "CPS_Technique.pdf")
    assert pdf_item["is_browser_renderable"] is True
    assert pdf_item["is_cps"] is True
    assert pdf_item["action_type"] == "browser"
    xlsx_item = next(f for f in payload["files"] if f["filename"] == "BPDE.xlsx")
    assert xlsx_item["action_type"] == "excel"


def test_extract_ao_award_result_from_text_real_ocr_samples():
    from src.ingestion.ao.spider import extract_ao_award_result_from_text, extract_jal_pdf_links

    sample_rd_58 = """
    Résultats définitifs de l'appel d'offres ouvert international n°58/DGPC/2026
    Lot n°1 l'acquisition des licences logicielles | KING SYSTEMS | 4677 334,36 2115 TTC
    Lot n°2 : l'acquisition des licences logicielles | KING SYSTEMS | 4758 952,62 DHS TTC
    04 Septembre 2026 | 08 Octobre 2026
    """
    res_58 = extract_ao_award_result_from_text(sample_rd_58)
    assert res_58["winner_name"] == "KING SYSTEMS"
    assert abs(res_58["awarded_amount_mad"] - (4677334.36 + 4758952.62)) < 0.05

    sample_ao_43 = """
    RESULTATS DEFINITIFS DE L'APPEL D'OFFRES N° 43/2026
    Concurrent retenu | Montant de l'offre retenue
    Renouvellement de la licence antivirale | 15/09/2026 | Le 08/10/2026 | La société ECS INFORMATIQUE | 3 295 200,00 DH TTC
    """
    res_43 = extract_ao_award_result_from_text(sample_ao_43)
    assert res_43["winner_name"] == "ECS INFORMATIQUE"
    assert res_43["awarded_amount_mad"] == 3295200.0

    # Regression for glued year prefix, boilerplate cells & trailing company legal suffix
    sample_glued = "à 16/06/2026 à  | cs pus la commission  | 2026 463 897,92 DH TTC"
    res_glued = extract_ao_award_result_from_text(sample_glued)
    assert res_glued.get("awarded_amount_mad") == 463897.92
    assert not res_glued.get("winner_name")

    sample_concat = "MISE EN PLACE D'UN PROGICIEL SIRH ET PAIE AGIRH SARL  961 800,00 DH TTC"
    res_concat = extract_ao_award_result_from_text(sample_concat)
    assert res_concat["winner_name"] == "AGIRH SARL"
    assert res_concat["awarded_amount_mad"] == 961800.0

    # Regression for AO 1032183 (02/BF/2026/ENA): dot thousands + Dhs/TTC + multi-line right-column winner
    sample_ena = """
    Maître d'ouvrage : L'Ecole Nationale d'Agriculture de Meknès
    Objet : Achat d'aliment de Bétail pour la Ferme Pédagogique et de Recherche de l'Ecole Nationale d'Agriculture de Meknès.

                                        Date et heure  Date d'achèvement des                Montânt de
                  Objet                                                  Concurrent retenu
                                     d'ouverture des plis travaux de la commission         L'offre retenue
       Achat d'aliment de Bétail pour la Ferme Le mardi 14 juillet 2026 Le mercredi 22 juillet SOCiété ACHMEK
       Pédagogique et de Recherche de l'Ecole                                            277.090,00 Dhs/TTC
                                        à 10heures          2026          SARL-Meknès
        Nationale d'Agriculture de Meknès
    """
    res_ena = extract_ao_award_result_from_text(sample_ena)
    assert res_ena["winner_name"] == "ACHMEK SARL-Meknès"
    assert res_ena["awarded_amount_mad"] == 277090.0

    html = """
    <a href="index.php?page=entreprise.EntrepriseDownloadAvisJAL&refConsultation=1048233&orgAcronyme=w9x&idAvis=536870">Fichier joint</a>
    <a href="index.php?page=entreprise.EntrepriseDownloadAvisJAL&refConsultation=1048233&orgAcronyme=w9x&idAvis=">Vide</a>
    """
    links = extract_jal_pdf_links(html)
    assert links == [
        "https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDownloadAvisJAL&refConsultation=1048233&orgAcronyme=w9x&idAvis=536870"
    ]


def test_fetch_ao_awards_skips_inline_ocr_when_enrich_details_false(monkeypatch):
    import asyncio
    from datetime import datetime, timezone

    spider = AoIngestionSpider(PortalHttpClient())
    fake_cards = [
        {
            "portal_id": 10001099001,
            "ref_consultation": 1099001,
            "org_acronyme": "abc",
            "reference": "12/2026",
            "title": "Progiciel ERP",
            "deadline_at": datetime(2028, 3, 1, tzinfo=timezone.utc),
            "portal_detail_url": "https://example.test/1",
        },
        {
            "portal_id": 10001099002,
            "ref_consultation": 1099002,
            "org_acronyme": "abc",
            "reference": "13/2026",
            "title": "Déjà en base",
            "deadline_at": datetime(2028, 3, 1, tzinfo=timezone.utc),
            "portal_detail_url": "https://example.test/2",
        },
    ]

    async def fake_pages(*args, **kwargs):
        return fake_cards

    async def fail_enrich(*args, **kwargs):
        raise AssertionError("enrich_award_from_url must not run when enrich_details=False")

    monkeypatch.setattr(spider, "_fetch_prado_pages", fake_pages)
    monkeypatch.setattr(spider, "enrich_award_from_url", fail_enrich)

    out = asyncio.run(
        spider.fetch_ao_awards(
            max_pages=300,
            year=2026,
            skip_award_ids={10001099002},
            enrich_details=False,
        )
    )
    assert len(out) == 1
    assert out[0]["portal_id"] == 10001099001
    assert out[0]["status"] == "awarded"
