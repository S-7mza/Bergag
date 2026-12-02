from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.db.repositories.tender_repo import TenderRepository
from src.models.profile import ProfileAlertSubscription, ProfileMatch


def test_phase3_models_and_alembic_007_revision_chain():
    mig_src = Path("alembic/versions/007_single_source_search_and_subscriptions.py").read_text(encoding="utf-8")
    assert 'revision: str = "007_single_source_search_and_subscriptions"' in mig_src
    assert 'down_revision: Union[str, None] = "006_add_ao_details"' in mig_src

    assert hasattr(ProfileMatch, "ai_matching_rate")
    assert hasattr(ProfileMatch, "ai_diagnosis")
    assert hasattr(ProfileMatch, "xyz_evaluation")
    assert ProfileAlertSubscription.__tablename__ == "profile_alert_subscriptions"


def test_tender_repository_builds_filtered_sql_statement():
    stmt = TenderRepository.build_search_stmt(
        source_type="ao",
        search="bascule",
        category="Fournitures",
        status_filter="active",
        limit=25,
        offset=50,
    )
    sql = str(stmt)
    assert "tenders.source_type" in sql
    assert "tenders.main_category" in sql
    assert "tenders.status" in sql
    assert "LIMIT" in sql and "OFFSET" in sql


@pytest.mark.asyncio
async def test_repository_fetches_profile_alert_subscriptions():
    sub = ProfileAlertSubscription(
        profile_id="bascule_mondial",
        user_email="info@basculemondial.com",
        digest_enabled=True,
        instant_enabled=True,
        is_active=True,
    )
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = [sub]
    mock_res = MagicMock()
    mock_res.scalars.return_value = mock_scalars

    session = AsyncMock()
    session.execute.return_value = mock_res

    rows = await TenderRepository.get_active_subscriptions_for_profile(
        session, "bascule_mondial", digest_only=True
    )
    assert len(rows) == 1
    assert rows[0].user_email == "info@basculemondial.com"
