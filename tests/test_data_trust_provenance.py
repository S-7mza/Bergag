import ast
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.ingestion.ao.service import AoIngestionService
from src.ingestion.awards.service import AwardsIngestionService
from src.models.raw import RawIngestionLog
from src.models.tender import Award, Tender


def _scalar_result(value):
    res = MagicMock()
    res.scalar_one_or_none.return_value = value
    return res


def test_award_model_provenance_columns_are_nullable():
    aw = Award(
        compound_ref_key="buyer:1-2026:2026",
        reference="1/2026",
        buyer_name_raw="Buyer",
        title_raw="Test",
        winner_name="ACME",
        amount_ttc=Decimal("10000.00"),
        status="Attribué",
        published_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    for col in (
        "raw_log_id",
        "source_category",
        "source_url",
        "extraction_method",
        "amount_status",
        "verification_status",
    ):
        assert hasattr(Award, col)
        assert getattr(aw, col) is None


def test_migration_021_metadata_and_contract():
    mig_path = Path("alembic/versions/021_award_provenance.py")
    assert mig_path.exists()
    source = mig_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assigns = {}
    funcs = set()
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and isinstance(node.value, ast.Constant):
            assigns[node.target.id] = node.value.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Constant):
            assigns[node.targets[0].id] = node.value.value
        elif isinstance(node, ast.FunctionDef):
            funcs.add(node.name)
    assert assigns.get("revision") == "021_award_provenance"
    assert assigns.get("down_revision") == "020_enable_rls"
    assert {"upgrade", "downgrade"}.issubset(funcs)
    assert "alembic downgrade 020_enable_rls" in source


@pytest.mark.asyncio
async def test_ingest_award_records_provenance_from_raw_log_only():
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    session.execute = AsyncMock(side_effect=[_scalar_result(None), _scalar_result(None)])

    svc = AwardsIngestionService(session)
    svc.matcher.find_matching_tender = AsyncMock(return_value=None)

    raw_log = RawIngestionLog(
        source_url="https://www.marchespublics.gov.ma/bdc/entreprise/consultation/resultat?page=1",
        portal_id=None,
        page_type="result",
        http_status=200,
        html_content="<html></html>",
        content_hash="abc123",
        scraper_version="v1",
    )

    award = await svc.ingest_award(
        {
            "reference": "12/2026",
            "buyer_name": "COMMUNE TEST",
            "title": "Fourniture matériel informatique",
            "winner_name": "STE ALPHA SARL",
            "amount_ttc": "45000.00",
            "status": "Attribué",
            "published_at": "10/12/2026",
        },
        raw_log=raw_log,
    )

    assert award.raw_log_id == raw_log.id
    assert award.source_category == "bdc_result"
    assert award.source_url == raw_log.source_url
    assert award.extraction_method == "structured_html"
    assert award.amount_status == "published"
    assert award.verification_status == "verified_source"


@pytest.mark.asyncio
async def test_ingest_award_without_raw_log_does_not_fabricate_provenance():
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    session.execute = AsyncMock(side_effect=[_scalar_result(None), _scalar_result(None)])

    svc = AwardsIngestionService(session)
    svc.matcher.find_matching_tender = AsyncMock(return_value=None)

    award = await svc.ingest_award(
        {
            "reference": "13/2026",
            "buyer_name": "COMMUNE TEST",
            "title": "Prestation",
            "winner_name": "STE BETA",
            "amount_ttc": "0.00",
            "status": "Infructueux",
            "published_at": "10/12/2026",
        },
        raw_log=None,
    )

    assert award.raw_log_id is None
    assert award.source_url is None
    assert award.extraction_method is None
    assert award.verification_status is None
    assert award.amount_status == "unpublished"


@pytest.mark.asyncio
async def test_upsert_ao_award_separates_estimation_from_published_amount(monkeypatch):
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()

    detail_url = "https://www.marchespublics.gov.ma/index.php?page=entreprise.EntrepriseDetailsConsultation&refConsultation=999001"
    tender = Tender(
        portal_id=999001,
        reference="AO-99/2026",
        title="Acquisition serveurs",
        buyer_id=1,
        status="awarded",
        source_type="ao",
        published_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
    )

    svc = AoIngestionService(session)
    svc.upsert_ao = AsyncMock(return_value=tender)
    session.execute = AsyncMock(return_value=_scalar_result(None))
    monkeypatch.setattr("src.ingestion.ao.service.save_ao_extra_cache", lambda *a, **kw: None)

    await svc.upsert_ao_award(
        {
            "portal_id": 999001,
            "ref_consultation": 999001,
            "buyer_name": "MINISTERE TEST",
            "estimation_mad": 850000.0,
            "winner_name": "STE GAMMA",
            "portal_detail_url": detail_url,
        }
    )

    added_awards = [
        call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], Award)
    ]
    assert len(added_awards) == 1
    aw = added_awards[0]
    assert aw.amount_ttc == Decimal("0.00")
    assert aw.amount_status == "estimated"
    assert aw.source_category == "ao_attribution"
    assert aw.source_url == detail_url
    assert aw.verification_status == "verified_source"
