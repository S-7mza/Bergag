"""Tests for Radar « Où jouer ? » overall, full-year, and live active Avis/AO modes."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from src.api.auth import User, get_current_user
from src.api.main import app
from src.database.session import get_db_session
from src.engine.radar_opportunities import evaluate_opportunities_from_records


def _make_award(idx: int, year: int, month: int, title: str, amt: float, buyer: str = "CHU Rabat", winner: str = "SOLVACHIM"):
    return {
        "id": f"aw-{year}-{idx}",
        "source_type": "bdc",
        "compound_ref_key": f"chu:{idx}:{year}",
        "buyer_name_raw": buyer,
        "title_raw": title,
        "winner_name": f"{winner} {idx % 5}",
        "amount_ttc": Decimal(str(amt)),
        "devis_received_count": 5 + (idx % 4),
        "status": "Attribué",
        "published_at": datetime(year, month, 10, 10, 0, tzinfo=timezone.utc),
        "legal_nature_code": "annexe4_fourn_medicaments_reactifs",
        "buyer_region": "Rabat-Salé-Kénitra",
        "buyer_city": "Rabat",
    }


def test_overall_and_year_modes_aggregate_and_compare_cleanly():
    records = []
    # 2024: 32 awards of 10,000 MAD = 320,000 MAD
    for i in range(32):
        records.append(_make_award(i, 2024, (i % 12) + 1, "Achat réactifs laboratoire médicaux", 10_000.0))
    # 2025: 35 awards of 20,000 MAD = 700,000 MAD
    for i in range(35):
        records.append(_make_award(100 + i, 2025, (i % 12) + 1, "Achat réactifs laboratoire médicaux", 20_000.0))
    # 2026: 36 awards of 30,000 MAD = 1,080,000 MAD
    for i in range(36):
        records.append(_make_award(200 + i, 2026, (i % 11) + 1, "Achat réactifs laboratoire médicaux", 30_000.0))

    now_utc = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

    overall_res = evaluate_opportunities_from_records(
        records,
        source_type="bdc",
        mode="overall",
        level="segment",
        scope="all",
        now_utc=now_utc,
    )
    assert overall_res["meta"]["mode"] == "overall"
    assert overall_res["meta"]["available_years"] == [2026, 2025, 2024]
    assert not any("Historique N-1 incomplet" in g for g in overall_res["data_gaps"])
    niche_ov = next(n for n in overall_res["niches"] if n["id"] == "annexe4_fourn_medicaments_reactifs")
    assert niche_ov["kpis"]["n"] == 103
    assert round(niche_ov["kpis"]["v"]) == 2_100_000

    yr2026_res = evaluate_opportunities_from_records(
        records,
        source_type="bdc",
        mode="year",
        year=2026,
        level="segment",
        scope="all",
        now_utc=now_utc,
    )
    assert yr2026_res["meta"]["mode"] == "year"
    assert yr2026_res["meta"]["year"] == 2026
    niche_26 = next(n for n in yr2026_res["niches"] if n["id"] == "annexe4_fourn_medicaments_reactifs")
    assert niche_26["kpis"]["n"] == 36
    assert round(niche_26["kpis"]["v"]) == 1_080_000
    # Growth compares 2026 (1,080,000) vs 2025 (700,000)
    assert niche_26["kpis"]["growth_v"] is not None
    assert round(niche_26["kpis"]["growth_v"], 3) == round((1_080_000 - 700_000) / 700_000, 3)

    yr2025_res = evaluate_opportunities_from_records(
        records,
        source_type="bdc",
        mode="year",
        year=2025,
        level="segment",
        scope="all",
        now_utc=now_utc,
    )
    niche_25 = next(n for n in yr2025_res["niches"] if n["id"] == "annexe4_fourn_medicaments_reactifs")
    assert niche_25["kpis"]["n"] == 35
    assert round(niche_25["kpis"]["v"]) == 700_000


def test_active_mode_ranks_by_live_potential_and_estimates_bdc_from_p50():
    records = [_make_award(i, 2026, (i % 11) + 1, "Achat réactifs laboratoire médicaux", 25_000.0) for i in range(32)]
    now_utc = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

    active_summaries = {
        "annexe4_fourn_medicaments_reactifs": {
            "count": 12,
            "niche_label": "Produits pharmaceutiques, consommables médicaux, matériel scientifique et réactifs",
            "urgent_72h_count": 3,
            "go_count": 5,
            "consider_count": 4,
            "avg_score": 82.0,
            "estimated_volume_mad": None,
            "estimation_source": "none",
            "active_buyers_count": 7,
        },
        "annexe4_fourn_it_materiel": {
            "count": 4,
            "niche_label": "Matériel informatique, terminaux et consommables",
            "urgent_72h_count": 0,
            "go_count": 0,
            "consider_count": 1,
            "avg_score": 45.0,
            "estimated_volume_mad": None,
            "estimation_source": "none",
            "active_buyers_count": 3,
        },
    }

    res = evaluate_opportunities_from_records(
        records,
        source_type="bdc",
        mode="active",
        level="segment",
        scope="all",
        active_offers_summary_by_niche=active_summaries,
        now_utc=now_utc,
    )
    assert res["meta"]["mode"] == "active"
    assert len(res["niches"]) == 2
    # Higher active potential niche ranks #1, and even zero-award active niche stays ranked!
    top = res["niches"][0]
    second = res["niches"][1]
    assert top["id"] == "annexe4_fourn_medicaments_reactifs"
    assert top["active_summary"]["count"] == 12
    assert top["active_summary"]["estimated_volume_mad"] == 300_000.0  # 12 * 25,000 p50
    assert top["active_summary"]["estimation_source"] == "bdc_p50_estimate"
    assert top["verdict"] == "Prioriser"
    assert second["id"] == "annexe4_fourn_it_materiel"
    assert second["ranked"] is True
    assert second["score"] < top["score"]


def test_radar_opportunities_active_offers_endpoint_and_ui_wiring():
    now_utc = datetime.now(timezone.utc)
    fake_rows = [
        SimpleNamespace(
            portal_id=430101,
            source_type="bdc",
            reference="99/2026/CHU",
            title="Achat de réactifs de laboratoire et consommables médicaux",
            main_category="Fournitures",
            prestation_type="Fourniture de réactifs",
            normalized_region="Rabat-Salé-Kénitra",
            normalized_city="Rabat",
            execution_location="Rabat",
            published_at=now_utc - timedelta(days=2),
            deadline_at=now_utc + timedelta(hours=18),
            line_item_count=14,
            attachment_available=True,
            buyer_name="CHU IBN SINA RABAT",
            estimation_mad=None,
            caution_provisoire_mad=None,
            procedure_type=None,
            visite_obligatoire=False,
            portal_detail_url=None,
        ),
        SimpleNamespace(
            portal_id=430102,
            source_type="bdc",
            reference="100/2026/CHU",
            title="Acquisition de médicaments et réactifs biologiques",
            main_category="Fournitures",
            prestation_type="Produits pharmaceutiques",
            normalized_region="Casablanca-Settat",
            normalized_city="Casablanca",
            execution_location="Casablanca",
            published_at=now_utc - timedelta(days=1),
            deadline_at=now_utc + timedelta(days=6),
            line_item_count=8,
            attachment_available=False,
            buyer_name="CHU IBN ROCHD CASABLANCA",
            estimation_mad=None,
            caution_provisoire_mad=None,
            procedure_type=None,
            visite_obligatoire=False,
            portal_detail_url=None,
        ),
    ]

    async def _override_db():
        mock_sess = AsyncMock()
        res_rows = MagicMock()
        res_rows.all.return_value = fake_rows
        res_empty = MagicMock()
        res_empty.all.return_value = []
        res_scalar = MagicMock()
        res_scalar.scalar_one_or_none.return_value = None
        mock_sess.execute = AsyncMock(side_effect=[res_rows, res_empty, res_empty, res_scalar])
        yield mock_sess

    def _override_user():
        return User(
            id="u-analyst-1",
            username="analyst@test.ma",
            full_name="Analyst Test",
            title="Ingénieur Avant-Vente",
            role="analyst",
            avatar_color="#10b981",
            permissions=["radar:view_all", "radar:view_competitors"],
            email="analyst@test.ma",
        )

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    try:
        client = TestClient(app)
        res = client.get(
            "/api/radar/opportunities/active-offers"
            "?type=bdc&level=segment&niche_id=annexe4_fourn_medicaments_reactifs&sort=deadline_asc"
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["meta"]["niche_id"] == "annexe4_fourn_medicaments_reactifs"
        assert data["meta"]["total"] >= 1
        assert data["meta"]["urgent_72h_count"] == 1
        assert data["offers"][0]["portal_id"] == 430101
        assert data["offers"][0]["is_urgent_72h"] is True
        assert data["offers"][0]["detail_url"] == "/avis/430101"
        assert data["offers"][0]["prep_url"] == "/dossier/430101/preparer"
    finally:
        app.dependency_overrides.clear()

    # Check UI wiring in radar.html & partial
    root = Path(__file__).resolve().parents[1]
    radar_html = (root / "src/api/templates/pages/radar.html").read_text(encoding="utf-8")
    cockpit_html = (root / "src/api/templates/partials/_radar_active_offers_cockpit.html").read_text(encoding="utf-8")
    assert "setOppMode('overall')" in radar_html
    assert "setOppMode('year')" in radar_html
    assert "setOppMode('active')" in radar_html
    assert "_radar_active_offers_cockpit.html" in radar_html
    assert "filteredNicheActiveOffers()" in cockpit_html
    assert "shortlistActiveOffer(of)" in cockpit_html
