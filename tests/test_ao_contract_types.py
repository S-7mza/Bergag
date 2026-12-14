from types import SimpleNamespace

from src.api.routes.feed import _matches_ao_type, _serialize_ao_detail_dict
from src.engine.ao_classifier import classify_ao_contract, normalize_procedure_type
from src.engine.cps_extractor import CPSDeterministicExtractor
from src.ingestion.ao.spider import AoIngestionSpider
from src.scraper.client import PortalHttpClient


def test_unverified_without_dce_defaults_to_presumed_ordinary():
    res = classify_ao_contract(
        title="Fourniture de matériel informatique et serveurs",
        procedure_raw="Appel d'offres ouvert",
        lots=[],
        dce_text="",
    )
    assert res["procedure_type"] == "AOO"
    assert res["contract_form"] == "non_determine"
    assert res["is_alloti"] is None
    assert res["is_offre_spontanee"] is False
    assert res["ao_type_meta"]["confidence"] == "unverified"
    assert res["ao_type_meta"]["form_display"] == "Ordinaire (présumé — DCE non lu)"
    assert res["ao_type_meta"]["form_short"] == "À vérifier (DCE)"
    assert "non_determine" in res["ao_type_tags"]


def test_verified_ordinary_when_dce_present_without_special_clauses():
    res = classify_ao_contract(
        title="Acquisition d'équipements réseau",
        procedure_raw="Appel d'offres ouvert",
        lots=[{"lot_num": 1, "title": "Lot unique"}],
        dce_text="Règlement de consultation et CPS : le présent marché est passé à prix unitaires pour la fourniture et l'installation des équipements réseau selon le bordereau des prix.",
    )
    assert res["contract_form"] == "ordinaire"
    assert res["is_alloti"] is False
    assert res["lots_count"] == 1
    assert res["ao_type_meta"]["dce_verified"] is True
    assert res["ao_type_meta"]["confidence"] == "dce_verified"
    assert res["ao_type_meta"]["form_display"] == "Marché ordinaire"


def test_marche_cadre_and_alloti_compound_detection():
    res = classify_ao_contract(
        title="Marché-cadre relatif à l'approvisionnement en denrées alimentaires",
        procedure_raw="Appel d'offres ouvert",
        lots=[
            {"lot_num": 1, "title": "Viandes et volailles"},
            {"lot_num": 2, "title": "Fruits et légumes"},
            {"lot_num": 3, "title": "Produits laitiers"},
        ],
        dce_text=(
            "Article 5 : Le présent marché-cadre est conclu avec un montant minimum de 400 000,00 DH "
            "et un montant maximum de 1 200 000,00 DH TTC."
        ),
    )
    assert res["contract_form"] == "cadre"
    assert res["is_alloti"] is True
    assert res["lots_count"] == 3
    assert "marche_cadre" in res["ao_type_tags"]
    assert "alloti" in res["ao_type_tags"]
    assert res["ao_type_meta"]["details"].get("min_raw") == "400 000,00"
    assert res["ao_type_meta"]["details"].get("max_raw") == "1 200 000,00"


def test_reconductible_with_negation_guard():
    neg = classify_ao_contract(
        title="Prestations de nettoyage des locaux administratifs",
        dce_text="Durée du marché : 12 mois. Le présent marché est non reconductible et sans tacite reconduction.",
    )
    assert neg["contract_form"] == "ordinaire"
    assert "marche_reconductible" not in neg["ao_type_tags"]

    pos = classify_ao_contract(
        title="Prestations de gardiennage et surveillance",
        dce_text="Il s'agit d'un marché reconductible par tacite reconduction dans la limite d'une durée totale de 3 ans.",
    )
    assert pos["contract_form"] == "reconductible"
    assert pos["ao_type_meta"]["details"].get("duration_hint") == "3 ans"
    assert "marche_reconductible" in pos["ao_type_tags"]


def test_tranches_conditionnelles_detection():
    res = classify_ao_contract(
        title="Aménagement du complexe sportif en tranches conditionnelles",
        dce_text=(
            "Le marché comporte une tranche ferme relative aux terrassements et deux tranches conditionnelles : "
            "tranche conditionnelle 1 et tranche conditionnelle 2 soumises à affermissement."
        ),
    )
    assert res["contract_form"] == "tranches_conditionnelles"
    assert "tranches_conditionnelles" in res["ao_type_tags"]
    assert res["ao_type_meta"]["details"].get("tranches_cond_count") == 2


def test_conception_realisation_avoids_it_false_positive():
    it_normal = classify_ao_contract(
        title="Conception et réalisation d'un portail web institutionnel et application mobile",
        procedure_raw="Appel d'offres ouvert",
        dce_text="Le prestataire assure la conception et réalisation du portail web, l'hébergement et la formation des utilisateurs.",
    )
    assert it_normal["contract_form"] == "ordinaire"
    assert "conception_realisation" not in it_normal["ao_type_tags"]

    art10 = classify_ao_contract(
        title="Marché de conception-réalisation d'un barrage hydraulique complexe",
        procedure_raw="Concours",
        dce_text="Passé en application de l'article 10 avec un groupement d'entreprises pour la conception-réalisation de l'ouvrage.",
    )
    assert art10["procedure_type"] == "CONCOURS"
    assert art10["contract_form"] == "conception_realisation"
    assert "conception_realisation" in art10["ao_type_tags"]


def test_dialogue_competitif_and_offre_spontanee_detection():
    res = classify_ao_contract(
        title="Projet innovant de jumeau numérique urbain (suite à offre spontanée)",
        procedure_raw="Dialogue compétitif",
        dce_text=(
            "Procédure de dialogue compétitif (Art. 12). Ce projet fait suite à une offre spontanée "
            "retenue selon les articles 92 à 95 du décret 2-22-431."
        ),
    )
    assert res["procedure_type"] == "DIALOGUE_COMPETITIF"
    assert res["is_offre_spontanee"] is True
    assert "dialogue_competitif" in res["ao_type_tags"]
    assert "offre_spontanee" in res["ao_type_tags"]


def test_spider_preserves_dialogue_competitif_and_procedure_label():
    listing_html = """
    <div class="generalBox">
      <a href="/index.php?page=entreprise.EntrepriseDetailsConsultation&refConsultation=991234&orgAcronyme=abc">Détail</a>
      <div class="status p-card">Référence : AO-99/2026</div>
      <div class="p-objet">Objet : Plateforme IA par dialogue compétitif</div>
      <div class="a-card">Acheteur public : Ministère Test</div>
      <div class="verticalText">Dialogue compétitif</div>
    </div>
    """
    spider = AoIngestionSpider(PortalHttpClient())
    cards = spider.parse_ao_listing(listing_html)
    assert len(cards) == 1
    assert cards[0]["procedure_type"] == "DIALOGUE_COMPETITIF"
    assert cards[0]["procedure_label"] == "Dialogue compétitif"

    detail_html = """
    <html><body>
      <div id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_typeProcedure">Dialogue compétitif</div>
      <div id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_modePassation">Mieux-disant</div>
      <div id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_objet">Plateforme IA complexe</div>
    </body></html>
    """
    detail = spider.parse_ao_detail(detail_html, ref_consultation=991234, org_acronyme="abc", base_card=cards[0])
    assert detail["procedure_type"] == "DIALOGUE_COMPETITIF"
    assert detail["procedure_label"] == "Dialogue compétitif"
    assert detail["mode_passation_raw"] == "Mieux-disant"
    assert detail["attribution_mode"] == "Mieux-disant"
    assert "dialogue_competitif" in detail["ao_type_tags"]


def test_normalize_procedure_type_variants():
    assert normalize_procedure_type("Appel d'offres ouvert simplifié") == "AOOS"
    assert normalize_procedure_type("Appel d'offres avec présélection") == "PRESELECTION"
    assert normalize_procedure_type("Procédure négociée") == "NEGOCIE"
    assert normalize_procedure_type("Appel d'offres restreint") == "AOR"


def test_serialize_ao_detail_keeps_types_in_slim_mode_and_filters():
    aod = SimpleNamespace(
        ref_consultation=555111,
        org_acronyme="xyz",
        procedure_type="AOO",
        procedure_label="Appel d'offres ouvert",
        mode_passation_raw="Sur offre de prix",
        attribution_mode="Moins-disant",
        contract_form="cadre",
        is_alloti=True,
        lots_count=4,
        is_offre_spontanee=False,
        ao_type_tags=["marche_cadre", "alloti"],
        ao_type_meta={"confidence": "dce_verified", "dce_verified": True, "form_display": "Marché-cadre"},
        estimation_mad=900000.0,
        caution_provisoire_mad=15000.0,
        lots=[{"lot_num": 1, "title": "Lot 1"}, {"lot_num": 2, "title": "Lot 2"}],
        visite_obligatoire=False,
        visite_date=None,
        references_requises=["Classe A"],
        dce_url="https://www.marchespublics.gov.ma/dce",
        portal_detail_url="https://www.marchespublics.gov.ma/det",
    )
    slim_payload = _serialize_ao_detail_dict(aod, {}, slim=True, tender_title="Test")
    assert slim_payload["lots"] == []
    assert slim_payload["lots_count"] == 4
    assert slim_payload["contract_form"] == "cadre"
    assert slim_payload["is_alloti"] is True
    assert _matches_ao_type(slim_payload, "cadre") is True
    assert _matches_ao_type(slim_payload, "alloti") is True
    assert _matches_ao_type(slim_payload, "reconductible") is False
    assert _matches_ao_type(slim_payload, "lot_unique") is False


def test_cps_extractor_populates_ao_classification():
    findings = CPSDeterministicExtractor.extract(
        {
            "portal_id": 1000999888,
            "source_type": "ao",
            "title": "Maintenance des équipements",
            "ao_detail": {"procedure_type": "AOO", "lots": []},
        },
        attachment_text="Article 6 : Marché reconductible annuellement pour une durée maximale de 3 ans.",
    )
    assert findings.ao_classification is not None
    assert findings.ao_classification["contract_form"] == "reconductible"
    assert findings.ao_classification["ao_type_meta"]["dce_verified"] is True


def test_backfill_ao_contract_types_reparses_raw_html_and_dce_text(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    from src.ingestion.ao import dce_inbox
    from src.engine import cps_extractor

    extracted_dir = tmp_path / "extracted"
    extracted_dir.mkdir()
    (extracted_dir / "1000888111.txt").write_text(
        "Cahier des prescriptions spéciales : marché-cadre avec minimum de 100 000 DH et maximum de 400 000 DH.",
        encoding="utf-8",
    )
    monkeypatch.setattr(cps_extractor, "EXTRACTED_CACHE_DIR", extracted_dir)
    monkeypatch.setattr(dce_inbox, "AO_EXTRA_CACHE_DIR", tmp_path / "ao_cache")

    tender = SimpleNamespace(portal_id=1000888111, title="Approvisionnement continu", source_type="ao")
    ao_row = SimpleNamespace(
        tender_id=1000888111,
        ref_consultation=888111,
        org_acronyme="abc",
        procedure_type="AOO",
        procedure_label=None,
        mode_passation_raw=None,
        lots=[],
        contract_form="non_determine",
        is_alloti=None,
        lots_count=0,
        is_offre_spontanee=False,
        ao_type_tags=[],
        ao_type_meta={},
    )
    raw_html = """
    <html><body>
      <div id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_typeProcedure">Dialogue compétitif</div>
      <div id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_modePassation">Mieux-disant</div>
    </body></html>
    """

    call_idx = {"n": 0}

    async def fake_execute(stmt):
        call_idx["n"] += 1
        res = MagicMock()
        if call_idx["n"] == 1:
            res.all.return_value = [(tender, ao_row)]
        else:
            res.all.return_value = [(1000888111, raw_html)]
        return res

    sess = AsyncMock()
    sess.execute = fake_execute

    stats = asyncio.run(dce_inbox.backfill_ao_contract_types(sess, reparse_raw_html=True))
    assert stats["total_ao"] == 1
    assert stats["updated"] == 1
    assert stats["dce_verified_count"] == 1
    assert ao_row.procedure_type == "DIALOGUE_COMPETITIF"
    assert ao_row.procedure_label == "Dialogue compétitif"
    assert ao_row.contract_form == "cadre"
    assert "marche_cadre" in ao_row.ao_type_tags
    assert "dialogue_competitif" in ao_row.ao_type_tags
