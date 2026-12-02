from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
import pytest

from src.api.auth import create_session_token
from src.api.main import app
from src.database.session import get_db_session
from src.models.profile import ProfileAlertSubscription
from src.profiles.loader import load_profile
from src.engine.scoring_cascade import CascadeEvaluationResult
from src.services.alert_service import AlertRoutingService


@pytest.mark.asyncio
async def test_alert_routing_service_routes_to_profile_subscribers():
    sub = ProfileAlertSubscription(
        profile_id="bascule_mondial",
        user_email="info@basculemondial.com",
        min_score=Decimal("65.00"),
        digest_enabled=True,
        instant_enabled=True,
        is_active=True,
    )
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = [sub]
    mock_res = MagicMock()
    mock_res.scalars.return_value = mock_scalars
    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_res

    mock_dispatcher = MagicMock()
    mock_dispatcher.recipient = "global@bergag.ma"
    mock_dispatcher.send_decision_card = AsyncMock(return_value=True)

    svc = AlertRoutingService(dispatcher=mock_dispatcher)
    prof = load_profile("bascule_mondial")
    result = CascadeEvaluationResult(
        overall_score=82.0,
        decision_recommendation="GO",
        coverage_score=85.0,
        lexical_score=80.0,
        feasibility_score=90.0,
        line_item_matches=[],
        red_flags=[],
        llm_reasoning="Alignement pesage industriel",
    )
    tender = {
        "portal_id": 991001,
        "reference": "AO-20/2026",
        "title": "Fourniture pont-bascule 60T",
        "deadline_at": (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
    }

    sent_count = await svc.dispatch_profile_decision_card(mock_session, tender, result, prof)
    assert sent_count == 1
    mock_dispatcher.send_decision_card.assert_awaited_once()
    assert mock_dispatcher.send_decision_card.call_args.kwargs["recipient_override"] == "info@basculemondial.com"


def test_subscriptions_api_rbac_enforced():
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = []
    mock_res = MagicMock()
    mock_res.scalars.return_value = mock_scalars
    mock_res.scalar_one_or_none.return_value = None
    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_res
    app.dependency_overrides[get_db_session] = lambda: mock_session

    client = TestClient(app)
    try:
        bm_token = create_session_token("info@basculemondial.com", "analyst")
        admin_token = create_session_token("admin@bergag.ma", "admin")

        # Bascule Mondial can inspect its own subscriptions, forbidden on software_data
        ok_res = client.get("/api/profiles/bascule_mondial/subscriptions", headers={"Authorization": f"Bearer {bm_token}"})
        assert ok_res.status_code == 200

        deny_res = client.get("/api/profiles/software_data/subscriptions", headers={"Authorization": f"Bearer {bm_token}"})
        assert deny_res.status_code == 403

        # Only admin can upsert subscriptions
        adm_res = client.post(
            "/api/profiles/bascule_mondial/subscriptions",
            json={"user_email": "info@basculemondial.com", "min_score": 70.0},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert adm_res.status_code == 200
        assert adm_res.json()["profile_id"] == "bascule_mondial"
    finally:
        app.dependency_overrides.pop(get_db_session, None)
