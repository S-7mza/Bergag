"""Compliance tests for Moroccan Public Procurement Document Generator (Décret 2-22-431)."""

import io
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from docx import Document
from openpyxl import load_workbook


def _sample_tender(portal_id: int = 888101, source_type: str = "ao", mixed_tva: bool = False):
    items = [
        SimpleNamespace(
            item_order=1,
            designation="Serveur Rack 2U",
            technical_specs="2x Xeon, 128 Go RAM",
            quantity=2,
            unit="U",
            tva_rate=20.0,
        ),
        SimpleNamespace(
            item_order=2,
            designation="Prestation d'installation & formation",
            technical_specs="Sur site Rabat",
            quantity=1,
            unit="Forfait",
            tva_rate=10.0 if mixed_tva else 20.0,
        ),
    ]
    ao_detail = (
        SimpleNamespace(
            caution_provisoire_mad=15000.0,
            visite_obligatoire=False,
            visite_date=None,
            estimation_mad=120000.0,
            references_requises=["Attestation bonne exécution"],
            lots=[{"lot_num": 1, "title": "Lot Unique Infrastructure", "estimation_mad": 120000.0}],
            procedure_type="AOO",
            attribution_mode="Offre économiquement la plus avantageuse",
        )
        if source_type == "ao"
        else None
    )
    return SimpleNamespace(
        portal_id=portal_id,
        source_type=source_type,
        reference=f"42/2026/{source_type.upper()}",
        title="Acquisition et déploiement infrastructure serveur",
        buyer=SimpleNamespace(official_name="Agence Nationale Test", name_raw="Agence Test"),
        execution_location="Rabat",
        deadline_at=datetime.now(timezone.utc) + timedelta(days=7),
        portal_url="https://www.marchespublics.gov.ma",
        line_items=items,
        ao_detail=ao_detail,
    )


def _sample_company():
    return {
        "raison_social": "Atlas Solutions SARL",
        "nom": "Bennani",
        "prenom": "Youssef",
        "email": "y.bennani@atlas.ma",
        "tel": "0522001122",
        "adresse": "12 Bd Zerktouni",
        "cp": "20000",
        "ville": "Casablanca",
        "ice": "001122334455667",
        "rc": "123456",
        "rc_ville": "Casablanca",
        "cnss": "9988776",
        "patente": "44556677",
        "identifiant_fiscal": "55443322",
        "representant_qualite": "Gérant",
        "representant_cin": "BK112233",
        "capital_mad": "1 000 000 DH",
        "rib": "007780000123456789012345",
    }


def test_a1_a2_logistics_pro_rata_and_mixed_tva_parity():
    from src.engine.bid_prep import build_initial_preparation, normalize_financials
    from src.engine.doc_generator import generate_acte_engagement_docx, generate_devis_docx

    tender = _sample_tender(mixed_tva=True)
    prep = build_initial_preparation(tender, tender.ao_detail)
    prep["sourcing_items"][0]["buy_price_ht"] = 20000.0
    prep["sourcing_items"][0]["margin_pct"] = 20.0
    prep["sourcing_items"][1]["buy_price_ht"] = 10000.0
    prep["sourcing_items"][1]["margin_pct"] = 20.0
    # Base sell HT = 2*24000 + 1*12000 = 60,000 HT; add 2,500 DH logistics -> +3,000 sell HT
    prep["analysis_meta"]["pricing_override"] = {
        "logistics_cost_mad": 2500.0,
        "target_margin_pct": 20.0,
    }

    fin = normalize_financials(prep["sourcing_items"], analysis_meta=prep["analysis_meta"])
    assert fin["logistics_cost_mad"] == 2500.0
    assert fin["total_sell_ht"] > 60000.0
    assert len(fin["tva_breakdown"]) == 2
    assert sum(Decimal(str(r["tva_mad"])) for r in fin["tva_breakdown"]) == Decimal(str(fin["total_tva_mad"]))

    devis_bytes = generate_devis_docx(tender, prep, _sample_company())
    acte_bytes = generate_acte_engagement_docx(tender, prep, _sample_company())
    devis_txt = "\n".join(p.text for p in Document(io.BytesIO(devis_bytes)).paragraphs)
    acte_txt = "\n".join(p.text for p in Document(io.BytesIO(acte_bytes)).paragraphs)
    # Formatted in French style (space thousands, comma decimal) and matching total HT
    expected_ht = f"{fin['total_sell_ht']:,.2f}".replace(",", " ").replace(".", ",")
    assert expected_ht in devis_txt
    assert expected_ht in acte_txt


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        (0, "ZÉRO DIRHAM"),
        (0.50, "ZÉRO DIRHAM ET CINQUANTE CENTIMES"),
        (80, "QUATRE-VINGTS DIRHAMS"),
        (81, "QUATRE-VINGT-UN DIRHAMS"),
        (100, "CENT DIRHAMS"),
        (80_000, "QUATRE-VINGT MILLE DIRHAMS"),
        (200_000, "DEUX CENT MILLE DIRHAMS"),
        (1_000, "MILLE DIRHAMS"),
        (1_000_000, "UN MILLION DE DIRHAMS"),
        (2_000_000, "DEUX MILLIONS DE DIRHAMS"),
        (1_000_000_000, "UN MILLIARD DE DIRHAMS"),
        (120_000.50, "CENT VINGT MILLE DIRHAMS ET CINQUANTE CENTIMES"),
    ],
)
def test_a3_amount_to_french_words_edge_cases(amount, expected):
    from src.engine.doc_generator import amount_to_french_words

    assert amount_to_french_words(amount) == expected


def test_a4_cross_document_validator_blocks_mismatch():
    from src.engine.bid_prep import build_initial_preparation
    from src.engine.money import validate_bid_pack_consistency

    tender = _sample_tender()
    prep = build_initial_preparation(tender, tender.ao_detail)
    prep["sourcing_items"][0]["buy_price_ht"] = 10000.0
    prep["sourcing_items"][1]["buy_price_ht"] = 5000.0

    # Valid case passes
    report = validate_bid_pack_consistency(tender, prep, _sample_company())
    assert report["valid"] is True

    # Mismatched snapshot / tampered doc total triggers consistency error
    with pytest.raises(ValueError, match="incohérence|mismatch"):
        validate_bid_pack_consistency(
            tender,
            prep,
            _sample_company(),
            doc_totals_override={"acte_docx": {"total_sell_ttc": Decimal("999999.00")}},
        )
