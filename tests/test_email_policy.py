"""Tests for Company-wide & Personal Email Notification Policies, Timing Scheduler, and Admin UI."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.auth import create_session_token, invalidate_auth_user_cache
from src.api.main import app
from src.database.session import get_db_session
from src.engine.email_policy import (
    CompanyEmailPolicy,
    UserEmailOverride,
    is_digest_slot_due,
    resolve_effective_email_config,
    tender_matches_effective_policy,
)
from src.models.base import Base
from src.models.notification import NotificationPreference
from src.models.tenant import Tenant
from src.models.tender import AoDetail, Buyer, DailyAlertLog, LineItem, Tender
from src.models.user import User as DBUser
from src.scheduler.jobs import run_daily_digest_job


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


class _SyncToAsyncSession:
    def __init__(self, sync_session):
        self._s = sync_session

    def add(self, obj):
        self._s.add(obj)

    def add_all(self, objs):
        self._s.add_all(objs)

    async def execute(self, stmt, params=None):
        return self._s.execute(stmt, params or {})

    async def flush(self):
        self._s.flush()

    async def commit(self):
        self._s.commit()

    async def rollback(self):
        self._s.rollback()

    async def refresh(self, obj):
        self._s.refresh(obj)


@pytest.fixture()
def email_sqlite_env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(
        engine,
        tables=[
            Tenant.__table__,
            DBUser.__table__,
            NotificationPreference.__table__,
            Buyer.__table__,
            Tender.__table__,
            LineItem.__table__,
            AoDetail.__table__,
            DailyAlertLog.__table__,
        ],
    )
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    sync_sess = SessionLocal()

    class _SessionCtx:
        async def __aenter__(self):
            return _SyncToAsyncSession(sync_sess)

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def _override_db():
        yield _SyncToAsyncSession(sync_sess)

    app.dependency_overrides[get_db_session] = _override_db
    try:
        yield lambda: _SessionCtx(), engine
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        sync_sess.close()
        engine.dispose()


def test_email_policy_inheritance_schedule_and_matching():
    policy = CompanyEmailPolicy(
        enabled=True,
        override_mode="allow_user_override",
        digest_frequency="twice_daily",
        digest_hour=8,
        digest_minute=30,
        secondary_digest_hour=16,
        digest_days=[0, 1, 2, 3, 4],  # Mon-Fri
        quiet_hours_enabled=True,
        quiet_start="20:00",
        quiet_end="07:30",
        source_types=["bdc", "ao"],
        min_score_bdc=75.0,
        min_score_ao=65.0,
        regions=["Casablanca"],
        min_hours_to_deadline=24,
        include_keywords=["serveur", "cloud"],
        exclude_keywords=["peinture"],
    )

    # Inheriting user gets company schedule
    eff_inherit = resolve_effective_email_config(policy, UserEmailOverride(inherit_company_policy=True))
    assert eff_inherit["source_scope"] == "company_policy"
    assert eff_inherit["digest_hour"] == 8
    assert eff_inherit["secondary_digest_hour"] == 16

    # Enforce company policy blocks personal overrides even if inherit=False
    enforced_policy = policy.model_copy(update={"override_mode": "enforce_company_policy"})
    custom_ovr = UserEmailOverride(inherit_company_policy=False, digest_hour=11, min_score_bdc=50.0)
    eff_enforced = resolve_effective_email_config(enforced_policy, custom_ovr)
    assert eff_enforced["source_scope"] == "company_policy"
    assert eff_enforced["digest_hour"] == 8
    assert eff_enforced["min_score_bdc"] == 75.0

    # Flexible mode allows personal override
    eff_personal = resolve_effective_email_config(policy, custom_ovr)
    assert eff_personal["source_scope"] == "personal_override"
    assert eff_personal["digest_hour"] == 11
    assert eff_personal["min_score_bdc"] == 50.0

    # Schedule checks (Monday 2026-12-14)
    due_835, slot_8 = is_digest_slot_due(eff_inherit, datetime(2026, 12, 14, 8, 35))
    assert due_835 is True and slot_8 == "2026-12-14:08"
    # Idempotency skips already-sent slot
    due_dup, _ = is_digest_slot_due(eff_inherit, datetime(2026, 12, 14, 9, 10), {"u@co.ma": "2026-12-14:08"}, "u@co.ma")
    assert due_dup is False
    # Secondary afternoon slot triggers at 16:35
    due_1635, slot_16 = is_digest_slot_due(eff_inherit, datetime(2026, 12, 14, 16, 35), {"u@co.ma": "2026-12-14:08"}, "u@co.ma")
    assert due_1635 is True and slot_16 == "2026-12-14:16"
    # Saturday skipped for Mon-Fri schedule
    due_sat, _ = is_digest_slot_due(eff_inherit, datetime(2026, 12, 19, 8, 35))
    assert due_sat is False

    # Matching filter checks
    now_utc = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
    t_ok = {
        "title": "Fourniture de serveur rack et infrastructure cloud",
        "buyer_name": "CHU Ibn Rochd",
        "normalized_region": "Casablanca-Settat",
        "execution_location": "Casablanca",
        "line_items": [],
    }
    assert tender_matches_effective_policy(
        t_ok, source_type="bdc", best_score=80.0, deadline_dt=now_utc + timedelta(hours=36), effective_cfg=eff_inherit, now_utc=now_utc
    ) is True
    # Excluded keyword blocks match
    assert tender_matches_effective_policy(
        {**t_ok, "title": "Serveur + peinture façade"},
        source_type="bdc", best_score=90.0, deadline_dt=now_utc + timedelta(hours=36), effective_cfg=eff_inherit, now_utc=now_utc
    ) is False
    # Wrong region blocks match
    assert tender_matches_effective_policy(
        {**t_ok, "normalized_region": "Souss-Massa", "execution_location": "Agadir"},
        source_type="bdc", best_score=90.0, deadline_dt=now_utc + timedelta(hours=36), effective_cfg=eff_inherit, now_utc=now_utc
    ) is False
    # Deadline too close blocks match (< 24h)
    assert tender_matches_effective_policy(
        t_ok, source_type="bdc", best_score=90.0, deadline_dt=now_utc + timedelta(hours=10), effective_cfg=eff_inherit, now_utc=now_utc
    ) is False


@pytest.mark.asyncio
async def test_email_policy_apis_and_scheduler_delivery(email_sqlite_env):
    session_factory, _engine = email_sqlite_env
    tid = uuid.UUID("11111111-1111-1111-1111-111111111111")
    now_utc = datetime.now(timezone.utc)

    async with session_factory() as sess:
        sess.add(Tenant(id=tid, slug="acme-maroc", company_name="ACME Maroc SARL", plan="pro", plan_status="active", is_active=True))
        sess.add_all([
            DBUser(
                id=uuid.uuid4(),
                tenant_id=tid,
                email="admin@acme.ma",
                username="karim_admin",
                password_hash="x",
                full_name="Karim Admin",
                role="admin",
                default_profile="it_hardware",
                allowed_profiles=["it_hardware", "software_data"],
                is_active=True,
                is_platform_admin=False,
            ),
            DBUser(
                id=uuid.uuid4(),
                tenant_id=tid,
                email="analyst@acme.ma",
                username="salma_analyst",
                password_hash="x",
                full_name="Salma Analyst",
                role="analyst",
                default_profile="software_data",
                allowed_profiles=["software_data"],
                is_active=True,
                is_platform_admin=False,
            ),
        ])
        buyer = Buyer(id=uuid.uuid4(), slug="chu-casa", official_name="CHU Casablanca", region="Casablanca-Settat", city="Casablanca")
        sess.add(buyer)
        await sess.flush()
        t1 = Tender(
            portal_id=77001,
            source_type="bdc",
            reference="BC-77/2026",
            compound_natural_key="chu-casa:BC-77/2026:2026",
            buyer_id=buyer.id,
            title="Développement plateforme cloud BI & Datawarehouse Python FastAPI",
            main_category="Services",
            execution_location="Casablanca",
            normalized_region="Casablanca-Settat",
            published_at=now_utc - timedelta(hours=3),
            deadline_at=now_utc + timedelta(days=4),
            status="active",
            line_item_count=1,
        )
        sess.add(t1)
        sess.add(LineItem(tender_id=77001, item_order=1, designation="Plateforme décisionnelle cloud BI Python", technical_specs="FastAPI PostgreSQL ETL", quantity=1, unit="F"))
        await sess.commit()

    invalidate_auth_user_cache("admin@acme.ma")
    invalidate_auth_user_cache("analyst@acme.ma")
    admin_tok = create_session_token("admin@acme.ma", "admin", tenant_id=str(tid))
    analyst_tok = create_session_token("analyst@acme.ma", "analyst", tenant_id=str(tid))

    client = TestClient(app)

    # 1) Admin emails page contains Company & Personal tabs
    page = client.get("/admin/emails")
    assert page.status_code == 200
    assert "Entreprise" in page.text and "Mon Compte" in page.text and "admin_emails.js?v=20261218a" in page.text

    # 2) Analyst cannot overwrite company policy
    deny = client.put("/api/tenant/email-policy", json={"enabled": False}, headers={"Authorization": f"Bearer {analyst_tok}"})
    assert deny.status_code == 403

    # 3) Admin cannot add out-of-tenant member emails
    bad = client.put(
        "/api/tenant/email-policy",
        json={"recipient_mode": "selected_members", "selected_member_emails": ["outsider@other.ma"]},
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert bad.status_code == 400

    # 4) Admin updates company policy (timing + filters + recipients)
    from zoneinfo import ZoneInfo
    now_casa = datetime.now(ZoneInfo("Africa/Casablanca"))
    cur_h = now_casa.hour
    cur_day = now_casa.weekday()
    res_put = client.put(
        "/api/tenant/email-policy",
        json={
            "enabled": True,
            "override_mode": "allow_user_override",
            "recipient_mode": "selected_members",
            "selected_member_emails": ["admin@acme.ma", "analyst@acme.ma"],
            "cc_emails": ["direction@acme.ma"],
            "digest_frequency": "daily",
            "digest_hour": cur_h,
            "digest_minute": 0,
            "digest_days": [cur_day],
            "quiet_hours_enabled": False,
            "profile_ids": ["software_data"],
            "source_types": ["bdc"],
            "min_score_bdc": 60.0,
            "regions": ["Casablanca"],
            "min_hours_to_deadline": 12,
        },
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert res_put.status_code == 200
    body = res_put.json()
    assert body["policy"]["recipient_mode"] == "selected_members"
    assert len(body["members"]) == 2

    # 5) Admin saves personal override (custom inbox + custom hour)
    other_hour = (cur_h + 6) % 24
    res_me = client.put(
        "/api/tenant/email-policy/personal",
        json={
            "inherit_company_policy": False,
            "target_email": "karim.perso@acme.ma",
            "digest_frequency": "daily",
            "digest_hour": other_hour,
            "digest_minute": 0,
            "digest_days": [cur_day],
            "quiet_hours_enabled": False,
            "profile_ids": ["software_data"],
            "source_types": ["bdc"],
            "min_score_bdc": 60.0,
        },
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert res_me.status_code == 200
    assert res_me.json()["personal_override"]["inherit_company_policy"] is False
    assert res_me.json()["effective_for_me"]["digest_hour"] == other_hour

    # Verify NotificationPreference row mirrored cleanly
    async with session_factory() as sess:
        pref = (await sess.execute(select(NotificationPreference).where(NotificationPreference.tenant_id == tid, NotificationPreference.user_email == "admin@acme.ma"))).scalar_one()
        assert pref.digest_hour == other_hour

    # 6) Preview returns matched consultation #77001
    prev = client.post("/api/tenant/email-policy/preview", json={"scope": "company"}, headers={"Authorization": f"Bearer {admin_tok}"})
    assert prev.status_code == 200
    assert prev.json()["matched_count"] == 1
    assert prev.json()["sample_items"][0]["portal_id"] == 77001

    # 7) Test-send targets caller's personal address without writing DailyAlertLog
    mock_disp = MagicMock()
    mock_disp.recipient = "fallback@bergag.ma"
    mock_disp.send_daily_digest = AsyncMock(return_value=True)
    with patch("src.alerts.email_dispatcher.EmailDispatcher", return_value=mock_disp):
        ts = client.post("/api/tenant/email-policy/test-send", json={"scope": "personal"}, headers={"Authorization": f"Bearer {admin_tok}"})
    assert ts.status_code == 200
    assert ts.json()["sent"] is True
    assert ts.json()["recipient"] == "karim.perso@acme.ma"

    # 8) Scheduled digest respects cur_h: delivers to analyst & CC (due now), skips admin (scheduled at other_hour)
    sched_disp = MagicMock()
    sched_disp.recipient = "fallback@bergag.ma"
    sched_disp.send_daily_digest = AsyncMock(return_value=True)
    res_job = await run_daily_digest_job(
        tenant_id=str(tid),
        session_factory=session_factory,
        email_dispatcher=sched_disp,
        scheduled_only=True,
    )
    assert res_job["sent"] is True
    recipients_called = [call.kwargs["recipient_override"] for call in sched_disp.send_daily_digest.call_args_list]
    assert "analyst@acme.ma" in recipients_called
    assert "direction@acme.ma" in recipients_called
    assert "karim.perso@acme.ma" not in recipients_called
