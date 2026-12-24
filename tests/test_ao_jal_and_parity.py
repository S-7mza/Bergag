"""Offline regression & parity tests for AO JAL OCR extraction, backfill safety, and Radar counts."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.engine.competitor_radar import AO_PLACEHOLDER_WINNER, CompetitorRadar
from src.ingestion.ao.spider import (
    JAL_PARSER_VERSION,
    extract_ao_award_result_from_text,
    extract_jal_pdf_links,
)


def test_jal_parser_real_prod_samples_1075889_1075590_1075617_and_garbage_native():
    from src.scraper.attachment_worker import _is_usable_native_text

    # 1) 10001075889: bare amount (no DH/TTC suffix) + inline "Société CK2L"
    sample_889 = """
    RESULTAT DEFINITIF DE L’APPEL 115
    N° 35/2026/DRAITRSK/BG
    Objet : la fourniture et la pose de moquettes pour des mosquées dans la région de Rabat Salé Kénitra, en lot unique.
    Date et heure d'ouverture des plis | Date d'achèvement | Concurrent retenu | Montant de l'offre retenue
    15/10/2026
    mosquées dans la région 25/11/2026 Société CK2L 913 548,48
    de Rabat Salé Kénitra, en lot unique.
    Fait à Rabat, le 26/11/2026
    """
    r889 = extract_ao_award_result_from_text(sample_889)
    assert r889["winner_name"] == "CK2L"
    assert r889["awarded_amount_mad"] == 913548.48
    assert r889["tax_basis"] == "unknown"  # header didn't state TTC/HT

    # 2) 10001075590: BiDi marks + wrapped header with DH/TTC + winner wrapped below bare amount
    sample_590 = (
        "\u200eCadre des résultats définitifs d'appel d'offres\n"
        "\u200eAppel d'offres N° : 10012823\n"
        "\u200eConcurrent Montant de\n"
        "\u200eretenue!) L'offre retenue en\n"
        "\u200eDH/TTC\n"
        "\u200e1 693 609,34\n"
        "\u200eMYZ (avec une\n"
        "\u200eGARDIENNAGE majoration de\n"
        "\u200e0,01%)\n"
        "\u200eFait à Driouch: 94 /19/ 5656\n"
    )
    r590 = extract_ao_award_result_from_text(sample_590)
    assert r590["tax_basis"] == "ttc"
    assert r590["awarded_amount_mad"] == 1693609.34
    assert "MYZ" in r590["winner_name"] and "GARDIENNAGE" in r590["winner_name"]

    # 3) 10001075617: partial infructueux lot list must NOT mark whole AO infructueux
    sample_617 = """
    Résultat définitif d’appel d'offres ouvert international sur offres de prix n°11/2026/DAGI du 07/12/2026
    CONCURRENTRETENU | RETENUE EN DHS TTC
    BOITE DE CHIRURGIE DU MEMBRE SUPERIEUR 804.988,80
    LES LOTS INFRUCTUEUX : 03-04-05-06-08-10-11-13-18-24 et 28
    """
    r617 = extract_ao_award_result_from_text(sample_617)
    assert not r617.get("infructueux_detected")
    assert r617["tax_basis"] == "ttc"

    # 4) Broken embedded scanner OCR layer (from 10001075596) must be rejected so Tesseract runs
    garbage = (
        ')            \n'
        '           \\ 3 c ; -: 5 F , - ? _= .3 -Z - î r 3 -:: Ë -ll , < . - I : : : " 1 l * f i - r J! -;e J -: ; . : '
        '- à -:- i * t - - : - f - f i - q i -â _ _+ , _ ; r, î â : - E ê= à J_ i -J ; , * q--p1_\\\n'
        + (" " * 400)
        + "s.'{iété [..ég1io*arre ]Vr.rrtise^,ices r,'()rir:nterr -sÂ"
    )
    assert _is_usable_native_text(garbage) is False
    assert _is_usable_native_text("Résultat définitif de l'appel d'offres n°35/2026 : Société CK2L, montant 913 548,48 DH TTC.") is True

    # 5) Precision guards discovered by the controlled 25-AO prod batch
    from src.ingestion.ao.spider import _clean_award_winner_text
    assert _clean_award_winner_text("1 commission") == ""
    assert _clean_award_winner_text("14fi2/2026") == ""
    assert _clean_award_winner_text("BOITE DE CHIRURGIE DU MEMBRE SUPERIEUR") == ""
    assert _clean_award_winner_text("22 BOITE CHIRURGIE DE L'EPAULE") == ""
    assert _clean_award_winner_text("plis Des travaux de") == ""
    assert _clean_award_winner_text("Montant de") == ""
    assert _clean_award_winner_text("Groupemenl") == ""
    assert _clean_award_winner_text("tot") == ""
    assert _clean_award_winner_text("RETENU MONTANT") == ""
    assert _clean_award_winner_text("a Le Maitre d'Ouvrage Délégué") == ""
    assert _clean_award_winner_text("1134 Kasba Tadla") == ""
    assert _clean_award_winner_text("101 N°2 KENITRA - TRANCHE 2 EN SOCIETE") == ""
    assert _clean_award_winner_text("de l’Ecole Nationale Supérieure des Mines de 2026 Mardi 15 décembre 2026") == ""
    assert _clean_award_winner_text("10/12/2026 Sté ESTING à") == "Sté ESTING"
    assert _clean_award_winner_text("VILTRAD à") == "VILTRAD"
    assert _clean_award_winner_text("09h00 21/12/2026 CAE AFRICA") == "CAE AFRICA"
    # Bare dot-decimal space-grouped amount (from 10001072665: "AMINAS 684 600.00")
    r_dot = extract_ao_award_result_from_text("Résultat définitif\nConcurrent retenu | Montant de l'offre retenue\n24/11/2026 | 08/12/2026 AMINAS 684 600.00")
    assert r_dot["awarded_amount_mad"] == 684600.0
    assert r_dot["winner_name"] == "AMINAS"


def test_jal_parser_separates_ht_from_ttc_and_drops_total_row():
    # Mixed HT + TTC: must pick TTC only and never sum HT + TTC together
    mixed_text = """
    Résultats définitifs de l'appel d'offres n°12/2026
    Concurrent retenu | Montant de l'offre retenue
    Lot n°1 : Serveurs | OMNIDATA SA | 1 000 000,00 DH HT
    Lot n°1 : Serveurs | OMNIDATA SA | 1 200 000,00 DH TTC
    """
    res_mixed = extract_ao_award_result_from_text(mixed_text)
    assert res_mixed["winner_name"] == "OMNIDATA SA"
    assert res_mixed["tax_basis"] == "ttc"
    assert res_mixed["awarded_amount_mad"] == 1_200_000.0
    assert "awarded_amount_ht_mad" not in res_mixed
    assert res_mixed["doc_type"] == "resultat_definitif"
    assert res_mixed["parser_version"] == JAL_PARSER_VERSION

    # Strictly HT-only: must never populate awarded_amount_mad (TTC slot)
    ht_only_text = """
    Avis d'attribution AO n°33/2026
    Concurrent retenu | Montant de l'offre retenue
    Maintenance réseau | DISWAY MAROC | 500 000,00 DH HT
    """
    res_ht = extract_ao_award_result_from_text(ht_only_text)
    assert res_ht["tax_basis"] == "ht"
    assert "awarded_amount_mad" not in res_ht
    assert res_ht["awarded_amount_ht_mad"] == 500_000.0

    # Total row must not double-count lot rows
    total_row_text = """
    Résultats définitifs AO n°44/2026
    Lot n°1 | ALPHA SARL | 200 000,00 DH TTC
    Lot n°2 | BETA SARL | 300 000,00 DH TTC
    Total général | 500 000,00 DH TTC
    """
    res_tot = extract_ao_award_result_from_text(total_row_text)
    assert res_tot["awarded_amount_mad"] == 500_000.0
    assert res_tot["is_multi_winner"] is True
    assert res_tot["winner_names"] == ["ALPHA SARL", "BETA SARL"]
    assert len(res_tot["lots"]) == 2
    assert [lt["lot_no"] for lt in res_tot["lots"]] == [1, 2]


def test_jal_parser_arabic_and_infructueux_and_link_priority():
    ar_text = """
    النتائج النهائية لطلب العروض رقم 09/2026
    المتنافس الفائز : شركة الأمل للتكنولوجيا
    """
    res_ar = extract_ao_award_result_from_text(ar_text)
    assert res_ar["doc_type"] == "resultat_definitif"
    assert "الأمل" in res_ar["winner_name"]

    infructueux_text = """
    Résultats définitifs AO n°77/2026
    Appel d'offres déclaré infructueux faute d'offre conforme.
    """
    res_inf = extract_ao_award_result_from_text(infructueux_text)
    assert res_inf.get("infructueux_detected") is True
    assert not res_inf.get("winner_name")

    html = """
    <div><a href="index.php?page=entreprise.EntrepriseDownloadAvisJAL&idAvis=1001">Avis d'appel d'offres</a></div>
    <div><a href="index.php?page=entreprise.EntrepriseDownloadAvisJAL&idAvis=1002">Rectificatif n°1</a></div>
    <div><a href="index.php?page=entreprise.EntrepriseDownloadAvisJAL&idAvis=1003">Extrait du PV - Résultats définitifs</a></div>
    """
    links = extract_jal_pdf_links(html)
    assert links[0].endswith("idAvis=1003")
    assert len(links) == 3


@pytest.mark.asyncio
async def test_ao_service_reingest_preserves_verified_published_amount():
    from src.ingestion.ao.service import AoIngestionService

    existing_tender = MagicMock(
        portal_id=10_000_000_555,
        reference="AO-555/2026",
        title="Fourniture serveurs",
        published_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
        portal_url="https://www.marchespublics.gov.ma/?ref=555",
        main_category="Fournitures",
    )
    existing_award = MagicMock(
        winner_name="OMNIDATA SA",
        amount_ttc=Decimal("1200000.00"),
        amount_status="published",
        tax_basis="ttc",
        record_lifecycle_status="active",
        source_category="ao_attribution",
        source_url="https://www.marchespublics.gov.ma/?ref=555",
        extraction_method="jal_ocr",
        verification_status="verified_source",
    )

    sess = AsyncMock()
    svc = AoIngestionService(sess)
    # Stub upsert_ao & award lookup
    svc.upsert_ao = AsyncMock(return_value=existing_tender)
    sess.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=existing_award))

    with patch("src.engine.award_enrichment.enrich_award"), patch("src.ingestion.ao.service.save_ao_extra_cache"):
        await svc.upsert_ao_award({
            "portal_id": 10_000_000_555,
            "ref_consultation": 555,
            "title": "Fourniture serveurs",
            "buyer_name": "CHU Rabat",
            "awarded_amount_mad": 0,  # summary card lacks price!
            "amount_status": "unpublished",
            "tax_basis": "unknown",
            "winner_name": "",
        })

    assert existing_award.amount_ttc == Decimal("1200000.00")
    assert existing_award.amount_status == "published"
    assert existing_award.tax_basis == "ttc"
    assert existing_award.extraction_method == "jal_ocr"
    assert existing_award.verification_status == "verified_source"


@pytest.mark.asyncio
async def test_get_ao_awards_uses_unlimited_sql_total_when_truncated():
    aw1 = MagicMock(
        id="id-1", tender_id=10_000_000_001, reference="01/2026", title_raw="Lot serveurs",
        buyer_name_raw="Ministère A", winner_name=AO_PLACEHOLDER_WINNER, amount_ttc=Decimal("0.00"),
        extraction_method="jal_no_pdf", tax_basis="unknown", source_url=None,
        published_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
    )
    aw2 = MagicMock(
        id="id-2", tender_id=10_000_000_002, reference="02/2026", title_raw="Maintenance IT",
        buyer_name_raw="Ministère B", winner_name="ALPHA / BETA", amount_ttc=Decimal("800000.00"),
        extraction_method="jal_ocr", tax_basis="ttc", source_url=None,
        published_at=datetime(2026, 9, 2, tzinfo=timezone.utc),
    )
    page_rows = [
        (aw1, 10_000_000_001, Decimal("900000.00"), "AOO", 1, "https://example.test/1"),
        (aw2, 10_000_000_002, Decimal("950000.00"), "AOO", 2, "https://example.test/2"),
    ]
    agg_row = MagicMock(
        total_cnt=125, priced_cnt=40, named_cnt=60, est_cnt=90,
        sum_mad=Decimal("45000000.00"), sum_est_mad=Decimal("98000000.00"),
    )

    sess = AsyncMock()
    sess.bind = None
    sess.execute.side_effect = [
        MagicMock(all=MagicMock(return_value=page_rows)),
        MagicMock(first=MagicMock(return_value=agg_row)),
    ]

    res = await CompetitorRadar(sess).get_ao_awards(limit=2)
    assert res["total_count"] == 125
    assert res["returned_count"] == 2
    assert res["truncated"] is True
    assert res["priced_count"] == 40
    assert res["unpriced_count"] == 85
    assert res["named_winner_count"] == 60
    assert res["unnamed_winner_count"] == 65
    assert res["items"][0]["attribution_status"] == "jal_no_pdf"
    assert res["items"][1]["attribution_status"] == "multi_lot"
    assert res["items"][1]["tax_basis"] == "ttc"


@pytest.mark.asyncio
async def test_backfill_ao_awards_does_not_stamp_verified_on_suffix_cleanup_and_bumps_cache():
    from src.ingestion.ao.pipeline import AoIngestionPipeline

    aw_row = MagicMock(
        id="aw-1", tender_id=10_000_000_777, reference="77/2026",
        winner_name="STE TEST SARL Acheteur Public",
        amount_ttc=Decimal("0.00"), amount_status="unpublished",
        tax_basis="unknown", extraction_method=None, verification_status=None,
        source_url=None,
    )
    det_row = MagicMock(
        tender_id=10_000_000_777, ref_consultation=777, org_acronyme="abc",
        portal_detail_url="https://www.marchespublics.gov.ma/?refConsultation=777&orgAcronyme=abc",
        ao_type_meta={},
    )

    # First session returns rows; second session reads aw_row + det_row and commits
    s_select = AsyncMock()
    s_select.execute.return_value = MagicMock(all=MagicMock(return_value=[(aw_row, det_row, None)]))
    s_upd = AsyncMock()
    s_upd.execute.side_effect = [
        MagicMock(scalar_one_or_none=MagicMock(return_value=aw_row)),
        MagicMock(scalar_one_or_none=MagicMock(return_value=det_row)),
    ]

    class _Ctx:
        def __init__(self, sess):
            self._sess = sess
        async def __aenter__(self):
            return self._sess
        async def __aexit__(self, *a):
            return False

    sessions = iter([_Ctx(s_select), _Ctx(s_upd)])
    fake_client = MagicMock(close=AsyncMock())
    fake_spider = MagicMock()
    fake_spider.enrich_award_from_url = AsyncMock(return_value={
        "winner_name": None,
        "awarded_amount_mad": None,
        "awarded_amount_ht_mad": None,
        "tax_basis": "unknown",
        "jal_status": "no_jal_link",
        "parser_version": JAL_PARSER_VERSION,
    })

    pipe = AoIngestionPipeline()
    with (
        patch("src.ingestion.ao.pipeline.async_session_factory", side_effect=lambda: next(sessions)),
        patch("src.ingestion.ao.pipeline.PortalHttpClient", return_value=fake_client),
        patch("src.ingestion.ao.pipeline.AoIngestionSpider", return_value=fake_spider),
        patch("src.core.redis_bus.invalidate_radar_caches", new_callable=AsyncMock) as mock_inv,
    ):
        res = await pipe.backfill_ao_awards(limit=10)

    assert res["success"] is True
    # Suffix cleanup alone must NOT claim jal_ocr / verified_source
    assert aw_row.winner_name == "STE TEST SARL"
    assert aw_row.extraction_method == "jal_no_pdf"
    assert aw_row.verification_status is None
    assert det_row.ao_type_meta["jal_check"]["status"] == "no_jal_link"
    assert det_row.ao_type_meta["jal_check"]["parser_version"] == JAL_PARSER_VERSION
    mock_inv.assert_awaited_once()


def test_batch_a_non_company_regex_and_migration_042_chain():
    import ast
    import re
    from pathlib import Path
    from src.engine.competitor_radar import _NON_COMPANY_WINNER_PG_REGEX

    # Translate PostgreSQL word boundaries (\m, \M) to Python \b for unit check
    py_pat = _NON_COMPANY_WINNER_PG_REGEX.replace(r"\m", r"\b").replace(r"\M", r"\b")
    rx = re.compile(py_pat, re.IGNORECASE)
    for bad in ("Infructueux", "Infructueux (Voir Avis AO)", "NEANT", "néant (AO jugé infructueux)", "Annulé (Voir Avis AO)", "Sans suite"):
        assert rx.search(bad) is not None, f"Should block pseudo-winner: {bad}"
    for good in ("STE AMALIA DES ETOILES D'OR", "HS INFRA", "VIAS SA", "FENEANTO SARL"):
        assert rx.search(good) is None, f"Must NOT block real company: {good}"

    assert len("Mieux-disante (Art. 43–44)") <= 32

    mig_src = Path("alembic/versions/042_entity_search_non_company.py").read_text(encoding="utf-8")
    tree = ast.parse(mig_src)
    assigns = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and isinstance(node.value, ast.Constant):
            assigns[node.target.id] = node.value.value
    assert assigns.get("revision") == "042_entity_search_non_company"
    assert assigns.get("down_revision") == "041_ao_award_lots"
