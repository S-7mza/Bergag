"""Tests for P0+P1 Competitor 360° Brief analytical accuracy, BESTMARK PDF 2-page layout, and evidence tags."""
from __future__ import annotations

from datetime import datetime, timezone
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.engine.competitor_radar import (
    CompetitorRadar,
    _classify_product_family,
    _compute_ticket_distribution,
)
from src.engine.pdf_radar import (
    build_competitor_brief_model,
    build_radar_entity_pdf_bytes,
)
from src.models.tender import Award


def _bestmark_awards() -> list:
    specs = [
        ("aw-1", "23/2026", "Direction Régionale Emploi", "Fourniture d'imprimantes laser multifonctions", 3380.0, 28, datetime(2026, 12, 9, tzinfo=timezone.utc)),
        ("aw-2", "58/COD/2026", "Commune Oulad Dahou", "Acquisition de matériel informatique", 26448.0, 27, datetime(2026, 12, 8, tzinfo=timezone.utc)),
        ("aw-3", "100/2026", "ONSSA", "Achat d'imprimantes couleur A4", 5736.0, 25, datetime(2026, 11, 30, tzinfo=timezone.utc)),
        ("aw-4", "2/10/INV/2026", "ENCG Agadir", "Fourniture d'une imprimante réseau", 1580.0, 26, datetime(2026, 10, 12, tzinfo=timezone.utc)),
        ("aw-5", "37/2026/CRISM", "CRI Souss-Massa", "Acquisition d'un vidéoprojecteur haute luminosité", 55908.0, 30, datetime(2026, 10, 3, tzinfo=timezone.utc)),
        ("aw-6", "09/IMANOR/2026", "IMANOR", "Acquisition de matériel informatique et ordinateurs", 463529.0, 32, datetime(2026, 9, 18, tzinfo=timezone.utc)),
        ("aw-7", "38/PMY/2026", "Gouverneur Province Moulay Yacoub", "Équipement informatique de poste de commandement", 218592.0, 29, datetime(2026, 7, 21, tzinfo=timezone.utc)),
        ("aw-8", "18FCT-FSAC/2026", "Faculté Aïn Chock", "Matériel informatique pour salle TD", 6344.0, 26, datetime(2026, 5, 20, tzinfo=timezone.utc)),
        ("aw-9", "015/2026", "Université Hassan II", "Fourniture de tablettes tactiles", 23904.0, 25, datetime(2026, 4, 24, tzinfo=timezone.utc)),
    ]
    out = []
    for i, (aid, ref, buyer, title, amt, devs, dt) in enumerate(specs, 1):
        out.append(
            MagicMock(
                spec=Award,
                id=aid,
                tender_id=50000 + i,
                compound_ref_key=f"b:{ref}:2026",
                reference=ref,
                title_raw=title,
                buyer_name_raw=buyer,
                amount_ttc=amt,
                devis_received_count=devs,
                published_at=dt,
                winner_name="BESTMARK",
            )
        )
    return out


@pytest.mark.asyncio
async def test_bestmark_p0_analytics_fix_no_price_fighter_chronological_and_families():
    awards = _bestmark_awards()
    mock_sess = AsyncMock()
    years_res = MagicMock()
    years_res.all.return_value = [SimpleNamespace(yr=2026)]
    main_res = MagicMock()
    main_res.all.return_value = [(a, "bdc") for a in awards]
    rival_res = MagicMock()
    rival_res.all.return_value = []
    mock_sess.execute.side_effect = [years_res, main_res, rival_res]

    radar = CompetitorRadar(mock_sess)
    prof = await radar.get_competitor_profile("BESTMARK", source_type="bdc")
    # Simulate live prod case having 8 co-awarded rivals to ensure Page 2 never overflows to Page 3
    prof["rivals_summary"] = [
        {"winner_name": f"CONCURRENT IT {k} SARL", "wins_count": 3 + k, "same_sector_wins": 2, "total_mad": 150000.0 * k}
        for k in range(1, 9)
    ]

    assert prof["found"] is True
    assert prof["total_recorded_wins"] == 9
    assert round(prof["total_awarded_mad"]) == 805421

    # 1. Competition intensity must NOT claim "Combatif Prix" or "Concurrent agressif"
    cp = prof["competition_profile"]
    assert "Combatif Prix" not in cp["style_label"]
    assert "Concurrence élevée observée" in cp["style_label"]
    assert all("Concurrent agressif" not in ins["title"] for ins in prof["before_sales_insights"])
    assert all("Dépendance acheteur" not in ins["title"] for ins in prof["before_sales_insights"])
    assert all(ins["tone"] != "rose" for ins in prof["before_sales_insights"])

    # 2. Top-2 Pareto concentration & 0 repeat buyers
    bc = prof["buyer_concentration"]
    assert bc["top1_share_pct"] == 57.6
    assert bc["top2_share_pct"] == 84.7
    assert bc["top3_share_pct"] == 91.6
    assert bc["repeat_buyers_count"] == 0

    # 3. Single year observed -> insufficient_history (NOT "stable")
    assert prof["yearly_trend"]["momentum"] == "insufficient_history"
    assert "une seule année" in prof["yearly_trend"]["momentum_label"].lower()

    # 4. Bracket labels never assume Art. 91 / AO from amount alone
    bracket_labels = [b["label"] for b in prof["ticket_distribution"]]
    assert not any("(Art. 91)" in lbl or "(AO)" in lbl for lbl in bracket_labels)
    assert "300k–500k DH TTC" in bracket_labels

    # 5. Chronological ordering (newest first: 09/12/2026 down to 24/04/2026)
    dates = [w["awarded_at"] for w in prof["recent_wins"]]
    assert dates[0] == "09/12/2026"
    assert dates[-1] == "24/04/2026"

    # 6. Product families extracted cleanly
    fams = {f["family"] for f in prof["product_families"]}
    assert "Équipement informatique" in fams
    assert "Impression & consommables" in fams
    assert "Tablettes & mobilité" in fams
    assert "Affichage & audiovisuel" in fams

    # 7. Insufficient bracket variation -> compression must stay None (all 9 contracts have >=5 devis)
    assert prof["price_compression_pct"] is None


@pytest.mark.asyncio
async def test_bestmark_two_page_brief_pdf_layout_and_sections():
    awards = _bestmark_awards()
    mock_sess = AsyncMock()
    years_res = MagicMock()
    years_res.all.return_value = [SimpleNamespace(yr=2026)]
    main_res = MagicMock()
    main_res.all.return_value = [(a, "bdc") for a in awards]
    rival_res = MagicMock()
    rival_res.all.return_value = []
    mock_sess.execute.side_effect = [years_res, main_res, rival_res]

    radar = CompetitorRadar(mock_sess)
    prof = await radar.get_competitor_profile("BESTMARK", source_type="bdc")
    # Simulate live prod case having 8 co-awarded rivals to ensure Page 2 never overflows to Page 3
    prof["rivals_summary"] = [
        {"winner_name": f"CONCURRENT IT {k} SARL", "wins_count": 3 + k, "same_sector_wins": 2, "total_mad": 150000.0 * k}
        for k in range(1, 9)
    ]

    model = build_competitor_brief_model(entity_type="company", entity_name="BESTMARK", profile_data=prof)
    assert model["tot_cnt"] == 9
    assert model["top2_pct"] == 84.7
    assert len(model["verdicts"]) == 3
    assert len(model["actions"]) == 3
    assert "échantillon" in model["sample_conf_label"].lower()

    pdf_bytes = build_radar_entity_pdf_bytes(entity_type="company", entity_name="BESTMARK", profile_data=prof)
    assert pdf_bytes.startswith(b"%PDF-")

    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(pdf_bytes))
    assert len(reader.pages) == 2
    p1_text = reader.pages[0].extract_text() or ""
    p2_text = reader.pages[1].extract_text() or ""
    assert "BESTMARK" in p1_text
    assert "Verdicts exécutifs" in p1_text
    assert "Empreinte commerciale" in p1_text
    assert "NON ÉVALUABLE" in p1_text
    assert "Combatif Prix" not in p1_text
    # Full buyer name on Pareto (not truncated at 14 chars like "Gouverneur Pro…") + monthly DH values
    assert "Gouverneur Province Moulay Yacoub" in p1_text
    assert "464k" in p1_text
    assert "219k" in p1_text
    assert "Registre chronologique" in p2_text
    assert "Spécialisation par famille" in p2_text
    assert "Méthodologie" in p2_text
    assert p2_text.index("09/12/2026") < p2_text.index("24/04/2026")


@pytest.mark.asyncio
async def test_pdf_pareto_long_moroccan_names_untruncated():
    """Ensures long buyer/company names wrap onto 2 lines in Pareto instead of clipping at 2 boilerplate words."""
    long_buyer_1 = "INSTITUT MAROCAIN DE NORMALISATION ET CERTIFICATION INDUSTRIELLE"
    long_buyer_2 = "GOUVERNEUR DE LA PROVINCE DE KHOURIBGA CABINET ET LOGISTIQUE"
    profile_data = {
        "found": True,
        "total_recorded_wins": 4,
        "bdc_summary": {"count": 4, "total_mad": 400000.0, "priced_count": 4},
        "ao_summary": {"count": 0, "total_mad": 0.0, "priced_count": 0},
        "total_awarded_mad": 400000.0,
        "priced_count": 4,
        "buyer_concentration": {"top1_share_pct": 62.5, "top2_share_pct": 90.0, "top3_share_pct": 100.0},
        "top_client_buyers_detail": [
            {"buyer_name": long_buyer_1, "total_mad": 250000.0, "wins_count": 2, "share_pct": 62.5},
            {"buyer_name": long_buyer_2, "total_mad": 110000.0, "wins_count": 1, "share_pct": 27.5},
            {"buyer_name": "CENTRE REGIONAL D'INVESTISSEMENT BENI MELLAL KHENIFRA", "total_mad": 40000.0, "wins_count": 1, "share_pct": 10.0},
        ],
        "monthly_trend": {
            "months": [
                {"month": m, "count": 1 if m in (3, 10, 11, 12) else 0, "total_mad": 100000.0 if m in (3, 10, 11, 12) else 0.0}
                for m in range(1, 13)
            ],
            "peak_month": 11,
            "q4_count_pct": 75.0,
            "q4_mad_pct": 75.0,
        },
        "ticket_distribution": [{"label": "50k-150k DH", "count": 4, "is_unpriced": False}],
        "recent_wins": [],
    }
    pdf_bytes = build_radar_entity_pdf_bytes(entity_type="company", entity_name="TEST SARL", profile_data=profile_data)
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(pdf_bytes))
    assert len(reader.pages) == 2
    p1_norm = " ".join((reader.pages[0].extract_text() or "").split())
    assert "CERTIFICATION INDUSTRIELLE" in p1_norm
    assert "KHOURIBGA CABINET ET LOGISTIQUE" in p1_norm
    assert "BENI MELLAL KHENIFRA" in p1_norm
    assert "100k" in p1_norm


def test_product_family_and_ticket_brackets_semantics():
    assert _classify_product_family("Acquisition d'un vidéoprojecteur 4K") == "Affichage & audiovisuel"
    assert _classify_product_family("Fourniture de switchs Cisco Wi-Fi") == "Réseaux, télécoms & sécurité"
    bkts = _compute_ticket_distribution([{"amount_ttc": 463529.0}], total_mad=463529.0, source_type="bdc")
    assert bkts[3]["label"] == "300k–500k DH TTC"
    assert bkts[3]["count"] == 1
