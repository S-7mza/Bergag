from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.alerts.email_dispatcher import (
    render_daily_digest_html,
    render_daily_digest_text,
    render_decision_card_html,
    render_decision_card_text,
)
from src.engine.opportunity_xyz import fetch_market_context_for_tender


def _future_iso(days: int = 5) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def test_digest_gates_ao_visite_unreadable_prolongation_and_threshold():
    ao_item = {
        "portal_id": 10001075880,
        "reference": "45/2026/PORTNET",
        "source_type": "ao",
        "title": "Refonte plateforme & support cybersécurité",
        "buyer_name": "SOCIETE PORTNET SA",
        "execution_location": "CASABLANCA",
        "ai_score": 67.0,
        "cascade_score": 59.0,
        "ai_domain": "Cybersécurité & IT",
        "deadline_at": _future_iso(6),
        "alert_reason": "deadline_extended",
        "ao_detail": {
            "ref_consultation": "1075880",
            "estimation_mad": 1200000.0,
            "caution_provisoire_mad": 20000.0,
            "procedure_type": "AOO",
            "attribution_mode": "Offre éco. la + avantageuse",
            "visite_obligatoire": True,
            "visite_date": "2026-12-28T10:00:00+00:00",
            "dce_status": "pending_auto",
        },
        "buyer_sector_ao": 3,
        "buyer_total_ao": 12,
        "buyer_top_competitors": [{"name": "A & B <CYBER> SARL", "wins": 4, "share_pct": 33.3}],
        "incumbent_share_pct": 33.3,
        "red_flags": ["Visite des lieux obligatoire (2026-12-28)"],
        "unreadable_files": ["DCE non lu (vérifier RC/CPS)", "Pièce jointe RC manquante"],
    }

    html = render_daily_digest_html([ao_item], "2026-12-24", min_score=70.0, min_score_ao=55.0)
    text = render_daily_digest_text([ao_item], "2026-12-24", min_score=70.0, min_score_ao=55.0)

    # Header threshold must reflect AO-only threshold (NOT 70%)
    assert "Seuil AO actif : ≥ 55 %" in html
    assert "Seuil de pertinence actif : ≥ 70 %" not in html
    assert ">= 55 % (AO)" in text

    # Prolongation badge
    assert "PROLONGATION" in html

    # Gate 1: visite obligatoire + date
    assert "Visite obligatoire · 2026-12-28" in html

    # Gate 2: AO procedure_type & attribution_mode
    assert "AOO" in html
    assert "Offre éco. la + avantageuse" in html

    # Gate 3: sector count + escaped competitor name + share %
    assert "3 AO (même secteur)" in html
    assert "A &amp; B &lt;CYBER&gt; SARL" in html
    assert "(33%)" in html

    # Gate 4: total count = 1 red flag + 2 unreadable = 3 points de vigilance
    assert "3 points de vigilance" in html
    assert "Aucun blocage détecté" not in html


def test_digest_gates_bdc_art91_sector_unreadable_and_mixed_threshold():
    bdc_item = {
        "portal_id": 435993,
        "reference": "28/2026/AUT",
        "source_type": "bdc",
        "title": "Fourniture de matériel informatique et consommables",
        "buyer_name": "AGENCE URBAINE DE TAZA",
        "execution_location": "TAZA",
        "ai_score": 82.0,
        "cascade_score": 78.0,
        "ai_domain": "Matériel IT",
        "deadline_at": _future_iso(4),
        "art91_sector_pct": 36.0,
        "art91_sector_remaining_mad": 320000.0,
        "art91_sector_label": "Matériel informatique",
        "buyer_total_bdc": 55,
        "buyer_ytd_bdc": 18,
        "buyer_top_competitors": [{"name": "TECH TAZA", "wins": 10, "share_pct": 18.2}],
        "red_flags": [],
        "unreadable_files": ["Pièce jointe / avis officiel à lire"],
    }
    ao_item = {
        "portal_id": 10001075881,
        "reference": "46/2026",
        "source_type": "ao",
        "title": "Audit sécurité SI",
        "buyer_name": "MINISTERE X",
        "execution_location": "RABAT",
        "ai_score": 60.0,
        "cascade_score": 58.0,
        "ai_domain": "IT",
        "deadline_at": _future_iso(7),
        "ao_detail": {"procedure_type": "AOO", "attribution_mode": "Mieux-disant"},
    }

    html = render_daily_digest_html([bdc_item, ao_item], "2026-12-24", min_score=70.0, min_score_ao=55.0)
    text = render_daily_digest_text([bdc_item, ao_item], "2026-12-24", min_score=70.0, min_score_ao=55.0)

    # Mixed threshold header
    assert "Seuils actifs : BDC ≥ 70 % · AO ≥ 55 %" in html
    assert "BDC >= 70 % · AO >= 55 %" in text

    # Gate 2 BDC: sector % + remaining + label
    assert "36 % consommé" in html
    assert "320 000 DH rest." in html
    assert "Matériel informatique" in html

    # Gate 3 BDC: total + YTD + top competitor
    assert "55 BDC observés (18 cette année)" in html
    assert "TECH TAZA" in html

    # Gate 4 BDC: unread attachment triggers amber vigilance
    assert "1 point de vigilance" in html
    assert "Pièce jointe / avis officiel à lire" in html


def test_decision_card_uses_ao_path_and_preserves_bdc_hash():
    profile = SimpleNamespace(profile_name="IT Profile", id="it")
    result = SimpleNamespace(
        overall_score=84.0,
        decision_recommendation="GO",
        llm_reasoning="Bon alignement",
        coverage_score=100.0,
        line_item_matches=[
            {"item_order": 1, "designation": "Prestation", "quantity": 1, "unit": "F", "is_matched": True, "matched_catalog_sku": "SKU-1"}
        ],
        red_flags=[],
    )

    ao_data = {
        "portal_id": 10001075880,
        "source_type": "ao",
        "reference": "45/2026",
        "buyer_name": "PORTNET",
        "title": "Plateforme SI",
        "deadline_at": _future_iso(5),
        "ao_detail": {
            "ref_consultation": "1075880",
            "portal_detail_url": "https://www.marchespublics.gov.ma/ao/custom/1075880",
        },
    }
    ao_html = render_decision_card_html(ao_data, result, profile)
    ao_text = render_decision_card_text(ao_data, result, profile)
    assert "/ao/10001075880" in ao_html
    assert "#tender=10001075880" not in ao_html
    assert "https://www.marchespublics.gov.ma/ao/custom/1075880" in ao_html
    assert "/ao/10001075880" in ao_text

    bdc_data = {
        "portal_id": 435993,
        "source_type": "bdc",
        "reference": "28/2026",
        "buyer_name": "AGENCE URBAINE DE TAZA",
        "title": "Fourniture PC",
        "deadline_at": _future_iso(5),
    }
    bdc_html = render_decision_card_html(bdc_data, result, profile)
    bdc_text = render_decision_card_text(bdc_data, result, profile)
    assert "#tender=435993" in bdc_html
    assert "#tender=435993" in bdc_text
    assert "/bdc/entreprise/consultation/show/435993" in bdc_html


@pytest.mark.asyncio
async def test_fetch_market_context_resolves_bdc_nature_and_buyer_aggregates():
    tender = SimpleNamespace(
        portal_id=435993,
        source_type="bdc",
        published_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
        buyer=SimpleNamespace(official_name="AGENCE URBAINE DE TAZA"),
        prestation_type=None,
        main_category="Fournitures",
        title="Acquisition d'ordinateurs portables et imprimantes laser",
        line_items=[
            SimpleNamespace(designation="Ordinateur portable i7 16GB RAM", technical_specs="SSD 512Go"),
            SimpleNamespace(designation="Imprimante laser multifonction", technical_specs="Réseau"),
        ],
    )

    agg_row = SimpleNamespace(
        bdc_all=55,
        bdc_ytd=18,
        ao_all=4,
        bdc_ytd_mad=1587298.0,
        bdc_nat_all=6,
        ao_nat_all=1,
        bdc_nat_ytd_mad=180000.0,
    )
    top_rows = [
        SimpleNamespace(winner_name="INFO TAZA SARL", wins=5, vol=320000.0),
    ]

    agg_res = MagicMock()
    agg_res.first.return_value = agg_row
    top_res = MagicMock()
    top_res.all.return_value = top_rows

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[agg_res, top_res])

    with patch(
        "src.engine.award_similarity.AwardSimilarityEngine.find_similar_awards",
        new=AsyncMock(return_value={
            "similar_awards": [],
            "price_estimation": {},
            "top_competitors": [
                {"winner_name": "Montant de", "wins": 0},
                {"winner_name": "L’offre financière économiquement la plus avantageuse", "wins": 0},
            ],
        }),
    ):
        ctx = await fetch_market_context_for_tender(session, tender)

    assert ctx["buyer_total_bdc"] == 55
    assert ctx["buyer_ytd_bdc"] == 18
    assert ctx["buyer_total_ao"] == 4
    assert ctx["buyer_sector_bdc"] == 6
    assert ctx["art91_sector_spent_mad"] == 180000.0
    assert ctx["art91_sector_remaining_mad"] == 320000.0
    assert ctx["art91_sector_pct"] == 36.0
    assert ctx["art91_sector_label"] is not None
    assert ctx["buyer_top_competitors"][0]["name"] == "INFO TAZA SARL"
    assert ctx["incumbent_share_pct"] == round((5 / 55) * 100.0, 1)


@pytest.mark.asyncio
async def test_fetch_market_context_filters_junk_fallback_competitors():
    tender = SimpleNamespace(
        portal_id=10001075880,
        source_type="ao",
        published_at=datetime(2026, 12, 20, tzinfo=timezone.utc),
        buyer=SimpleNamespace(official_name="SOCIETE PORTNET SA"),
        prestation_type=None,
        main_category="Services",
        title="Audit sécurité SI",
        line_items=[],
    )
    agg_row = SimpleNamespace(bdc_all=0, bdc_ytd=0, ao_all=38, bdc_ytd_mad=0.0)
    agg_res = MagicMock()
    agg_res.first.return_value = agg_row
    top_res = MagicMock()
    top_res.all.return_value = []
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[agg_res, top_res])

    with patch(
        "src.engine.award_similarity.AwardSimilarityEngine.find_similar_awards",
        new=AsyncMock(return_value={
            "similar_awards": [],
            "price_estimation": {},
            "top_competitors": [
                {"winner_name": "DEVINK", "wins": 0},
                {"winner_name": "Montant de", "wins": 2},
                {"winner_name": "L’offre financière économiquement la plus avantageuse", "wins": 1},
                {"winner_name": "CYBER MAROC", "wins": 2},
            ],
        }),
    ):
        ctx = await fetch_market_context_for_tender(session, tender)

    assert [c["name"] for c in ctx["buyer_top_competitors"]] == ["CYBER MAROC"]
