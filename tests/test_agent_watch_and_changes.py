"""Offline tests for TenderChangeLog summary surfacing and NotificationRule watch proposal."""

from datetime import datetime, timezone
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.engine.agent.tools import (
    OfferIdArgs,
    ToolContext,
    WatchProposalArgs,
    _tool_get_offer_summary,
    _tool_propose_notification_watch,
    get_tool_subset,
)
from src.models import Base, Buyer, Tender
from src.models.tender import TenderChangeLog


class _SyncAsAsyncSession:
    def __init__(self, s: Session):
        self._s = s

    async def execute(self, stmt):
        return self._s.execute(stmt)


@pytest.mark.asyncio
async def test_offer_summary_includes_recent_changes():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    s = Session(engine)
    try:
        buyer = Buyer(id=uuid.uuid4(), slug="chu-casa", official_name="CHU Ibn Rochd")
        tender = Tender(
            portal_id=433839,
            source_type="bdc",
            reference="057/2026",
            compound_natural_key="chu-casa:057/2026:2026",
            title="Écran interactif 75 pouces",
            buyer_id=buyer.id,
            published_at=datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc),
            deadline_at=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
        )
        chg = TenderChangeLog(
            portal_id=433839,
            field_name="deadline_at",
            old_value="2026-12-25 12:00",
            new_value="2026-12-28 12:00",
        )
        s.add_all([buyer, tender, chg])
        s.commit()

        ctx = ToolContext(
            tenant_id=uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
            user_id=None,
            role="admin",
            allowed_profiles=["*"],
            active_profile_slug=None,
            portal_id=433839,
            lot_num=None,
            session=_SyncAsAsyncSession(s),
        )
        out = await _tool_get_offer_summary(ctx, OfferIdArgs(portal_id=433839))
        assert out["found"] is True
        assert len(out["recent_changes"]) == 1
        assert out["recent_changes"][0]["field"] == "deadline_at"
        assert "changelog:433839" in ctx.retrieved_source_refs
    finally:
        s.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_propose_notification_watch_is_read_only_and_bounded():
    assert "propose_notification_watch" in get_tool_subset("radar_qa")
    assert len(get_tool_subset("radar_qa")) <= 4

    ctx = ToolContext(
        tenant_id=uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
        user_id=None,
        role="admin",
        allowed_profiles=["*"],
        active_profile_slug=None,
        portal_id=None,
        lot_num=None,
        session=None,  # confirms ZERO DB calls
    )
    out = await _tool_propose_notification_watch(
        ctx,
        WatchProposalArgs(
            name="BDC caméras Casa",
            include_keywords=["caméra", "vidéosurveillance"],
            regions=["Casablanca-Settat"],
            source_types=["bdc"],
            max_estimation_mad=50000,
        ),
    )
    assert out["status"] == "proposed"
    assert out["requires_confirmation"] is True
    assert out["target_endpoint"] == "/api/notifications/rules"
    assert out["rule_payload"]["source_types"] == ["bdc"]
    assert out["rule_payload"]["max_estimation_mad"] == 50000.0
