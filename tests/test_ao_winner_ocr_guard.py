"""Unit tests for AO winner OCR garbage quarantine & date-prefix stripping at ingest."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.ingestion.ao.service import AoIngestionService
from src.ingestion.utils import is_non_company_winner


def test_is_non_company_winner_catches_ocr_dumps_not_date_prefixed_firms():
    assert is_non_company_winner(
        "NT ١١ 10 AMENT II 14 AMENT II NT ١١ 34 NT II 35 / NT ١١ 34 NT II 35"
    )
    assert is_non_company_winner(
        "HEURE / VI 07 ZENITH PHARMA 12.800,00 / nts VI 10 / re de Médicaments VI 16 SOTHEMA"
    )
    assert is_non_company_winner(
        "ZENITH PHARMA / Page 1 sur 2 / COOPERPHARMA / SOPHAFAS COOPERPHARMA - > POLYMEDIC - LAPROPHAN"
    )
    assert is_non_company_winner("DIRHAMS TTC")
    for real in [
        "Le 24/12/2026 ASTATRAM",
        "10h00 04/12/2026 HYDROLEADER",
        "10h30 04/12/2026 CID",
        "04/12:2026 MECANIFER",
        "PROMAMEC SA",
        "AFRIC PHAR",
        "SOTHEMA",
    ]:
        assert not is_non_company_winner(real), f"False positive on {real}"


@pytest.mark.asyncio
async def test_upsert_ao_award_quarantines_garbage_result_card_and_strips_date_prefix():
    sess = AsyncMock()
    svc = AoIngestionService(sess)
    fake_tender = SimpleNamespace(
        portal_id=10001076733,
        reference="11/2026/DAPM",
        title="ACHAT DE MEDICAMENTS II",
        published_at=None,
        portal_url="https://example.com/ao",
        main_category="sante",
    )
    svc.upsert_ao = AsyncMock(return_value=fake_tender)

    # 1. Garbled ao_result_card -> winner cleared AND inflated amount quarantined to 0.00
    r_none = MagicMock()
    r_none.scalar_one_or_none.return_value = None
    sess.execute.return_value = r_none
    captured = []
    sess.add = MagicMock(side_effect=captured.append)

    await svc.upsert_ao_award({
        "portal_id": 10001076733,
        "ref_consultation": 1076733,
        "winner_name": "NT ١١ 10 AMENT II 14 AMENT II NT ١١ 34 NT II 35",
        "awarded_amount_mad": 63285910.0,
        "extraction_method": "ao_result_card",
    })
    aw1 = captured[0]
    assert aw1.winner_name == "Attribué (Voir Avis AO)"
    assert aw1.amount_ttc == Decimal("0.00")
    assert aw1.amount_status == "unpublished"
    assert aw1.tax_basis == "unknown"

    # 2. Valid winner with leading date/time -> prefix stripped & amount preserved
    captured.clear()
    await svc.upsert_ao_award({
        "portal_id": 10001070947,
        "ref_consultation": 1070947,
        "winner_name": "10h00 04/12/2026 HYDROLEADER",
        "awarded_amount_mad": 450000.0,
        "extraction_method": "ao_result_card",
    })
    aw2 = captured[0]
    assert aw2.winner_name == "HYDROLEADER"
    assert aw2.amount_ttc == Decimal("450000.0")
    assert aw2.amount_status == "published"
