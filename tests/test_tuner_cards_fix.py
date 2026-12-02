from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from src.api.auth import create_session_token
from src.api.main import app
from src.database.session import get_db_session


def test_tuner_cards_handles_bascule_mondial_fast_without_502():
    now_utc = datetime.now(timezone.utc)
    fake_tender = SimpleNamespace(
        portal_id=417972,
        reference="AO-99/2026",
        title="Fourniture et étalonnage de pont-bascule 60T",
        buyer=SimpleNamespace(official_name="Commune Test"),
        execution_location="Casablanca",
        main_category="Fournitures",
        prestation_type="Pesage",
        status="active",
        published_at=now_utc - timedelta(days=2),
        deadline_at=now_utc + timedelta(days=10),
        line_items=[
            SimpleNamespace(item_order=1, designation="Pont-bascule 60T", quantity=1, unit="U", technical_specs=""),
        ],
    )
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = [fake_tender]
    mock_res = MagicMock()
    mock_res.scalars.return_value = mock_scalars
    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_res
    app.dependency_overrides[get_db_session] = lambda: mock_session

    client = TestClient(app)
    try:
        token = create_session_token("info@basculemondial.com", "analyst")
        res = client.get(
            "/api/tuner/cards?profile_id=bascule_mondial&scope=all&limit=12",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert res.status_code == 200
        data = res.json()
        assert data["profile_id"] == "bascule_mondial"
        assert len(data["cards"]) == 1
    finally:
        app.dependency_overrides.pop(get_db_session, None)
