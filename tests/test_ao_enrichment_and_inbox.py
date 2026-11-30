import zipfile
from pathlib import Path

from src.ingestion.ao import dce_inbox
from src.ingestion.ao.spider import AoIngestionSpider
from src.scraper.client import PortalHttpClient


SAMPLE_AO_DETAIL_HTML = """
<html><body>
  <div id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_reference">13/ANRF/2026</div>
  <div id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_typeProcedure">Appel d'offres ouvert</div>
  <div id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_modePassation">| Sur offre de prix</div>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_lieuxExecutions">RABAT</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_cautionProvisoire">8 000,00 MAD</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_idReferentielZoneText_RepeaterReferentielZoneText_ctl0_labelReferentielZoneText">402 000,00</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_idRefRadio_RepeaterReferentielRadio_ctl0_labelReferentielRadio">Non</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_idRefRadio_RepeaterReferentielRadio_ctl1_labelReferentielRadio">Non</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_domainesActiviteComplet">Services / IT / Développement informatique et IA</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_modalitesReponse">Réponse électronique obligatoire avec signature électronique requise</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_lieuOuverturePlis">Salle de réunion ANRF, Rabat-Souissi</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_qualification">Classe A</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_agrements">-</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_dateEchantillons">-</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_dateReunion">-</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_panelPasVisitelieu">-</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_panelVisitesLieux">Visites des lieux : -</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_varianteValeur">Non</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_contactAdministratif">Souad NOUAITI</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_email">nouaiti@utrf.gov.ma</span>
  <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_telephone">0538003475</span>
  <a id="ctl0_CONTENU_PAGE_linkDownloadDce" href="index.php?page=entreprise.EntrepriseDemandeTelechargementDce&refConsultation=1047164&orgAcronyme=a1t">Dossier de consultation - 32,05 Mo</a>
</body></html>
"""


def test_parse_ao_detail_extracts_rich_atex_fields():
    spider = AoIngestionSpider(PortalHttpClient())
    parsed = spider.parse_ao_detail(SAMPLE_AO_DETAIL_HTML, ref_consultation=1047164, org_acronyme="a1t")

    assert parsed["estimation_mad"] == 402000.0
    assert parsed["caution_provisoire_mad"] == 8000.0
    assert parsed["execution_location"] == "RABAT"
    assert parsed["domaines_activite"] == "Services / IT / Développement informatique et IA"
    assert "signature électronique" in parsed["modalites_reponse"]
    assert parsed["lieu_ouverture_plis"] == "Salle de réunion ANRF, Rabat-Souissi"
    assert parsed["tpe_pme_reserved"] == "Non"
    assert parsed["qualifications"] == "Classe A"
    assert parsed["agrements"] is None
    assert parsed["visite_obligatoire"] is False
    assert parsed["dce_size_label"] == "32,05 Mo"
    assert parsed["contact_administratif"]["name"] == "Souad NOUAITI"
    assert parsed["contact_administratif"]["email"] == "nouaiti@utrf.gov.ma"
    assert parsed["references_requises"] == ["Qualifications : Classe A"]


def test_dce_inbox_auto_matches_by_ref_consultation_and_reference(tmp_path, monkeypatch):
    inbox = tmp_path / "dce_inbox"
    attachments = tmp_path / "attachments"
    cache_dir = tmp_path / "ao_cache"
    inbox.mkdir()

    monkeypatch.setattr(dce_inbox, "DEFAULT_DCE_INBOX_DIR", inbox)
    monkeypatch.setattr(dce_inbox, "ATTACHMENTS_CACHE_DIR", attachments)
    monkeypatch.setattr(dce_inbox, "AO_EXTRA_CACHE_DIR", cache_dir)

    zip_file = inbox / "DCE_Consultation_1047164.zip"
    with zipfile.ZipFile(zip_file, "w") as zf:
        zf.writestr("CPS_13_ANRF_2026.pdf", b"%PDF-1.4 fake cps")

    matched = dce_inbox.scan_and_match_dce_for_tender(
        portal_id=10001047164,
        ref_consultation=1047164,
        reference="13/ANRF/2026",
    )
    assert matched is not None
    assert matched == attachments / "tender_10001047164.zip"
    assert matched.exists()
    assert zipfile.is_zipfile(matched)

    # Second ZIP matched strictly via normalized reference inside member names
    zip_file2 = inbox / "dossier_anrf.zip"
    with zipfile.ZipFile(zip_file2, "w") as zf:
        zf.writestr("RC_22_2026_CHA.pdf", b"%PDF-1.4 fake rc")

    matched2 = dce_inbox.scan_and_match_dce_for_tender(
        portal_id=10001065517,
        ref_consultation=1065517,
        reference="22/2026/CHA",
    )
    assert matched2 is not None
    assert matched2 == attachments / "tender_10001065517.zip"


def test_company_profile_save_and_userscript_generation(tmp_path, monkeypatch):
    from src.api.routes import company_profile as cp

    monkeypatch.setattr(cp, "COMPANY_PROFILE_PATH", tmp_path / "company_profile.json")

    payload = cp.CompanyProfilePayload(
        nom="Senhaji",
        prenom="Hamza",
        email="contact@bergag.ma",
        raison_social="BERGAG SOLUTIONS SARL",
        ice="001234567000089",
        ville="Casablanca",
        dce_inbox_dir=str(tmp_path / "Downloads"),
    )
    saved = cp.save_company_profile(payload)
    assert saved["raison_social"] == "BERGAG SOLUTIONS SARL"

    loaded = cp.load_company_profile()
    assert loaded["nom"] == "Senhaji"
    assert loaded["ice"] == "001234567000089"

    script = cp._render_userscript(loaded)
    assert "BERGAG SOLUTIONS SARL" in script
    assert "ctl0_CONTENU_PAGE_EntrepriseFormulaireDemande_accepterConditions" in script
    assert "ctl0_CONTENU_PAGE_EntrepriseDownloadDce_completeDownload" in script


def test_fetch_active_ao_skips_existing_detail_ids(monkeypatch):
    import asyncio
    from src.ingestion.ao.spider import AO_PORTAL_ID_OFFSET

    spider = AoIngestionSpider(PortalHttpClient())
    detail_calls = []

    async def fake_prado(*args, **kwargs):
        return [
            {
                "portal_id": AO_PORTAL_ID_OFFSET + 1001,
                "ref_consultation": 1001,
                "org_acronyme": "a1",
                "reference": "1/2026",
                "title": "Already in DB",
                "portal_detail_url": "https://example.com/1001",
            },
            {
                "portal_id": AO_PORTAL_ID_OFFSET + 1002,
                "ref_consultation": 1002,
                "org_acronyme": "a1",
                "reference": "2/2026",
                "title": "New missing AO",
                "portal_detail_url": "https://example.com/1002",
            },
        ]

    async def fake_get(url):
        detail_calls.append(url)
        return SAMPLE_AO_DETAIL_HTML

    monkeypatch.setattr(spider, "_fetch_prado_pages", fake_prado)
    monkeypatch.setattr(spider.client, "get", fake_get)

    results = asyncio.run(
        spider.fetch_active_ao(
            max_pages=2,
            skip_detail_ids={AO_PORTAL_ID_OFFSET + 1001},
        )
    )
    assert len(results) == 2
    assert detail_calls == ["https://example.com/1002"]
