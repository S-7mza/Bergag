from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.engine.ao_scorer import evaluate_ao_lots
from src.engine.buyer_radar import BuyerRadar
from src.ingestion.ao.spider import AoIngestionSpider
from tests.test_buyer_radar_awaiting_tenders import _FakeSqlAlchemyRow


def test_parse_ao_detail_ignores_footer_moins_disant_and_uses_decree_default():
    spider = AoIngestionSpider(MagicMock())
    html = """
    <html><body>
      <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_modePassation">| Sur offre de prix</span>
      <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_typeProcedure">Appel d'offres ouvert</span>
      <span id="ctl0_CONTENU_PAGE_idEntrepriseConsultationSummary_objet">Fourniture de matériel</span>
      <footer>Guide: offre la moins-disante selon l'ancien régime.</footer>
    </body></html>
    """
    out = spider.parse_ao_detail(html, 10001, "d0q", {"portal_id": 100010001, "procedure_type": "AOO"})
    assert out["attribution_mode"] == "Mieux-disante (Art. 43–44)"

    out_conc = spider.parse_ao_detail(html, 10002, "d0q", {"portal_id": 100010002, "procedure_type": "CONCOURS"})
    assert out_conc["attribution_mode"] == "À vérifier (RC)"

    html_explicit = html.replace("| Sur offre de prix", "| Offre économiquement la plus avantageuse (mieux-disant)")
    out_mieux = spider.parse_ao_detail(html_explicit, 10003, "d0q", {"portal_id": 100010003, "procedure_type": "AOO"})
    assert out_mieux["attribution_mode"] == "Mieux-disant"


def test_ao_scorer_only_boosts_explicit_mieux_disant_not_default_art43():
    base_tender = {"title": "Fourniture de serveurs", "source_type": "ao", "line_items": []}
    s_default = evaluate_ao_lots(base_tender, {"attribution_mode": "Mieux-disante (Art. 43–44)", "estimation_mad": 600_000})
    s_moins = evaluate_ao_lots(base_tender, {"attribution_mode": "Moins-disant", "estimation_mad": 600_000})
    s_mieux = evaluate_ao_lots(base_tender, {"attribution_mode": "Mieux-disant", "estimation_mad": 600_000})
    assert s_default["commercial_value_y"] == s_moins["commercial_value_y"]
    assert s_default["win_probability_z"] == s_moins["win_probability_z"]
    assert s_mieux["commercial_value_y"] > s_default["commercial_value_y"]
    assert s_mieux["win_probability_z"] > s_default["win_probability_z"]


@pytest.mark.asyncio
async def test_buyer_radar_uses_published_date_instead_of_sentinel_2029_deadline():
    t_ann = SimpleNamespace(
        portal_id=10001062622,
        reference="12/INDH/2026",
        title="TRAVAUX TEST",
        source_type="ao",
        deadline_at=datetime(2029, 11, 18, 10, 33, tzinfo=timezone.utc),
        published_at=datetime(2026, 11, 30, 14, 7, tzinfo=timezone.utc),
    )
    to_ann = SimpleNamespace(
        outcome_status="annule",
        cancellation_reason="Appel d'offres annulé",
        cancellation_mode="in_place",
        superseded_by_portal_id=None,
        check_source="jal_llm_verified",
        last_checked_at=datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc),
    )
    empty_res = MagicMock()
    empty_res.all.return_value = []
    cnt_res = MagicMock()
    cnt_res.scalar.return_value = 0
    out_res = MagicMock()
    out_res.all.return_value = [_FakeSqlAlchemyRow(to_ann, t_ann, 500_000.0, None)]

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[empty_res, empty_res, empty_res, cnt_res, cnt_res, out_res, empty_res])
    prof = await BuyerRadar(session).get_buyer_dossier("TEST BUYER", year=2026, source_type="ao")
    assert prof["reconciliation"]["annule_outcome_count"] == 1
    assert prof["outcome_tenders"][0]["date_label"] == "30/11/2026"
