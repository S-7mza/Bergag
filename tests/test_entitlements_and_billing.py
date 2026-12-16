"""Tests for B2B SaaS entitlements, launch-to-freemium transition, onboarding progress, and billing requests."""

from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import uuid

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.auth import create_session_token, invalidate_auth_user_cache
from src.api.main import app
from src.api.routes import auth as auth_routes
from src.config.settings import settings
from src.core.entitlements import (
    check_and_increment_usage,
    check_seat_limit,
    resolve_tenant_entitlements,
)
from src.database.session import get_db_session
from src.models.base import Base
from src.models.tenant import Tenant, TenantBillingRequest, TenantUsageMonthly
from src.models.user import User as DBUser


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


class _SyncToAsyncSession:
    def __init__(self, sync_session):
        self._s = sync_session

    def add(self, obj):
        self._s.add(obj)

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


@pytest.fixture
def sqlite_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    sync_sess = SessionLocal()

    async def _override_db():
        yield _SyncToAsyncSession(sync_sess)

    app.dependency_overrides[get_db_session] = _override_db
    auth_routes._REGISTER_ATTEMPTS.clear()
    try:
        yield sync_sess
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        auth_routes._REGISTER_ATTEMPTS.clear()
        invalidate_auth_user_cache()
        sync_sess.close()
        engine.dispose()


def test_resolve_entitlements_launch_free_vs_soft_downgrade_and_paid():
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)

    # Active launch period -> Pro PME limits unlocked
    t_launch = Tenant(
        id=uuid.uuid4(),
        slug="alpha-sarl",
        company_name="Alpha SARL",
        plan="launch_free",
        plan_status="launch_free",
        trial_ends_at=now + timedelta(days=15),
        cohort="early_adopter_2026",
    )
    ent_launch = resolve_tenant_entitlements(t_launch, active_users_count=2, now=now)
    assert ent_launch.effective_plan == "pro_pme"
    assert ent_launch.is_launch_free is True
    assert ent_launch.days_remaining == 15
    assert ent_launch.max_users == 5
    assert ent_launch.full_radar_access is True

    # Expired launch period -> graceful soft downgrade to starter_free
    t_expired = Tenant(
        id=uuid.uuid4(),
        slug="beta-sarl",
        company_name="Beta SARL",
        plan="launch_free",
        plan_status="launch_free",
        trial_ends_at=now - timedelta(hours=2),
        cohort="early_adopter_2026",
    )
    ent_free = resolve_tenant_entitlements(t_expired, active_users_count=1, now=now)
    assert ent_free.effective_plan == "starter_free"
    assert ent_free.plan_status == "free_tier"
    assert ent_free.is_launch_free is False
    assert ent_free.days_remaining == 0
    assert ent_free.max_users == 1
    assert ent_free.monthly_ai_diagnoses == 3
    assert ent_free.monthly_bid_packs == 2
    assert ent_free.full_radar_access is False

    # Paid Enterprise -> full limits
    t_ent = Tenant(
        id=uuid.uuid4(),
        slug="gamma-corp",
        company_name="Gamma Corp",
        plan="enterprise",
        plan_status="active",
    )
    ent_paid = resolve_tenant_entitlements(t_ent, active_users_count=12, now=now)
    assert ent_paid.effective_plan == "enterprise"
    assert ent_paid.max_users == 50
    assert ent_paid.custom_yaml_tuner is True


@pytest.mark.asyncio
async def test_usage_metering_and_quota_enforcement(sqlite_db):
    tid = uuid.uuid4()
    sqlite_db.add(
        Tenant(
            id=tid,
            slug="quota-co",
            company_name="Quota Co",
            plan="starter_free",
            plan_status="free_tier",
        )
    )
    sqlite_db.add(
        DBUser(
            id=uuid.uuid4(),
            tenant_id=tid,
            email="admin@quota.ma",
            username="admin_quota",
            password_hash="x",
            full_name="Admin Quota",
            role="admin",
        )
    )
    sqlite_db.commit()

    async_sess = _SyncToAsyncSession(sqlite_db)

    # Observation mode (enforce=False) meters without blocking
    for _ in range(3):
        ent = await check_and_increment_usage(async_sess, tid, "bid_packs_count", enforce=False)
    assert ent.usage["bid_packs_count"] == 3

    # Enforced mode (enforce=True) rejects at starter_free limit (2) with 402 structured detail
    with pytest.raises(HTTPException) as exc_info:
        await check_and_increment_usage(async_sess, tid, "bid_packs_count", enforce=True)
    assert exc_info.value.status_code == 402
    assert exc_info.value.detail["code"] == "PLAN_LIMIT_REACHED"
    assert exc_info.value.detail["upgrade_url"] == "/abonnement"

    # Seat cap on starter_free (1 active user already exists)
    with pytest.raises(HTTPException) as seat_exc:
        await check_seat_limit(async_sess, tid, enforce=True)
    assert seat_exc.value.status_code == 402
    assert seat_exc.value.detail["metric"] == "max_users"


def test_b2b_onboarding_billing_requests_and_platform_activation(sqlite_db):
    client = TestClient(app)

    # Discovery and billing pages render cleanly without public MAD price tags
    discover = client.get("/decouvrir")
    assert discover.status_code == 200
    assert "Starter (Offre gratuite)" in discover.text
    assert "Pro PME" in discover.text
    assert "30 jours offerts au lancement" in discover.text
    assert "490 MAD" not in discover.text
    assert "rencontre en personne" in discover.text

    billing_html = client.get("/abonnement")
    assert billing_html.status_code == 200
    assert "billingPage()" in billing_html.text
    assert "490 MAD" not in billing_html.text
    assert "1 490 MAD" not in billing_html.text

    # Register Tenant A and Tenant B
    res_a = client.post(
        "/api/auth/register",
        json={
            "email": "dg@alpha-maroc.ma",
            "password": "Password2026!",
            "company_name": "Alpha Maroc SARL",
            "sector_slug": "btp_construction",
        },
    )
    assert res_a.status_code == 201
    token_a = res_a.json()["token"]
    tid_a = res_a.json()["tenant"]["id"]

    res_b = client.post(
        "/api/auth/register",
        json={
            "email": "dg@beta-maroc.ma",
            "password": "Password2026!",
            "company_name": "Beta Maroc SARL",
            "sector_slug": "software_data",
        },
    )
    assert res_b.status_code == 201
    token_b = res_b.json()["token"]

    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    # Tenant endpoint includes entitlements
    t_res = client.get("/api/tenant", headers=headers_a)
    assert t_res.status_code == 200
    assert t_res.json()["entitlements"]["is_launch_free"] is True

    # Onboarding status initially shows legal_profile_ready=False (1/3 steps done)
    onb1 = client.get("/api/tenant/onboarding-status", headers=headers_a)
    assert onb1.status_code == 200
    assert onb1.json()["legal_profile_ready"] is False
    assert onb1.json()["completed_steps"] == 1

    # Complete ICE & RC on Tenant A
    tenant_obj = sqlite_db.execute(select(Tenant).where(Tenant.id == uuid.UUID(tid_a))).scalar_one()
    tenant_obj.company_details = {**tenant_obj.company_details, "ice": "001234567000089", "rc": "123456"}
    sqlite_db.commit()

    onb2 = client.get("/api/tenant/onboarding-status", headers=headers_a)
    assert onb2.status_code == 200
    assert onb2.json()["legal_profile_ready"] is True
    assert onb2.json()["completed_steps"] == 2

    # Tenant A submits a B2B email / face-to-face alignment request
    br_res = client.post(
        "/api/tenant/billing-requests",
        headers=headers_a,
        json={
            "requested_plan": "pro_pme",
            "billing_cycle": "annual",
            "company_name": "Alpha Maroc SARL",
            "ice": "001234567000089",
            "payment_method": "rencontre",
        },
    )
    assert br_res.status_code == 201
    br_id = br_res.json()["id"]

    # Tenant A sees its request; Tenant B does NOT (strict isolation)
    list_a = client.get("/api/tenant/billing-requests", headers=headers_a)
    assert len(list_a.json()) == 1
    list_b = client.get("/api/tenant/billing-requests", headers=headers_b)
    assert len(list_b.json()) == 0

    # Regular tenant admin cannot self-activate paid plan on platform admin route
    forbidden = client.patch(
        f"/api/admin/platform/tenants/{tid_a}/plan",
        headers=headers_a,
        json={"plan": "enterprise"},
    )
    assert forbidden.status_code == 403

    # Platform super-admin activates Pro PME and marks billing request paid
    pa_token = create_session_token(
        "admin@bergag.ma",
        "admin",
        tenant_id=tid_a,
        is_platform_admin=True,
    )
    pa_headers = {"Authorization": f"Bearer {pa_token}"}
    act_res = client.patch(
        f"/api/admin/platform/tenants/{tid_a}/plan",
        headers=pa_headers,
        json={
            "plan": "pro_pme",
            "plan_status": "active",
            "billing_request_id": br_id,
            "invoice_ref": "FAC-2026-001",
        },
    )
    assert act_res.status_code == 200
    assert act_res.json()["plan"] == "pro_pme"
    assert act_res.json()["plan_status"] == "active"

    br_after = sqlite_db.execute(
        select(TenantBillingRequest).where(TenantBillingRequest.id == uuid.UUID(br_id))
    ).scalar_one()
    assert br_after.status == "paid"
    assert br_after.invoice_ref == "FAC-2026-001"


def test_migration_027_enables_rls_on_postgres():
    fake_op = MagicMock()
    fake_bind = MagicMock()
    fake_bind.dialect.name = "postgresql"
    fake_op.get_bind.return_value = fake_bind
    fake_inspector = MagicMock()
    fake_inspector.get_table_names.return_value = ["tenants"]
    fake_inspector.get_columns.return_value = [{"name": "id"}, {"name": "slug"}, {"name": "plan"}]

    with patch.dict(sys.modules, {"alembic": SimpleNamespace(op=fake_op)}):
        with patch("sqlalchemy.inspect", return_value=fake_inspector):
            mod_027 = SourceFileLoader(
                "m027", "alembic/versions/027_tenant_entitlements_and_usage.py"
            ).load_module()
            assert len(mod_027.revision) <= 32
            mod_027.upgrade()

    executed_sql = " ".join(str(c.args[0]) for c in fake_op.execute.call_args_list if c.args)
    assert "tenant_usage_monthly ENABLE ROW LEVEL SECURITY" in executed_sql
    assert "tenant_billing_requests ENABLE ROW LEVEL SECURITY" in executed_sql


def test_platform_super_admin_can_suspend_delete_and_edit_tenant_profile(sqlite_db):
    client = TestClient(app)

    # /admin/platform page renders cleanly with noindex
    page = client.get("/admin/platform")
    assert page.status_code == 200
    assert "adminPlatformPage" in page.text
    assert page.headers.get("x-robots-tag") == "noindex, nofollow"

    # Register a target tenant via self-serve
    reg = client.post(
        "/api/auth/register",
        json={
            "email": "fraud@target-sarl.ma",
            "password": "Password2026!",
            "company_name": "Target Fraud SARL",
            "sector_slug": "btp_construction",
        },
    )
    assert reg.status_code == 201
    user_tok = reg.json()["token"]
    tid = reg.json()["tenant"]["id"]
    user_headers = {"Authorization": f"Bearer {user_tok}"}

    # Regular tenant admin cannot access platform super-admin endpoints
    assert client.get("/api/admin/platform/tenants", headers=user_headers).status_code == 403
    assert client.patch(
        f"/api/admin/platform/tenants/{tid}/status",
        headers=user_headers,
        json={"is_active": False, "reason": "hack"},
    ).status_code == 403
    assert client.delete(f"/api/admin/platform/tenants/{tid}", headers=user_headers).status_code == 403

    # Platform super-admin token
    pa_tok = create_session_token(
        "admin@bergag.ma",
        "admin",
        tenant_id="00000000-0000-0000-0000-000000000001",
        is_platform_admin=True,
    )
    pa_headers = {"Authorization": f"Bearer {pa_tok}"}

    # 1. List enriched tenants
    tenants_list = client.get("/api/admin/platform/tenants", headers=pa_headers)
    assert tenants_list.status_code == 200
    found = [t for t in tenants_list.json() if t["id"] == tid]
    assert len(found) == 1
    assert found[0]["primary_admin_email"] == "fraud@target-sarl.ma"
    assert found[0]["users_count"] == 1

    # 2. Change target company's profile & sector
    prof_res = client.patch(
        f"/api/admin/platform/tenants/{tid}/profile",
        headers=pa_headers,
        json={
            "company_name": "Target Verified SARL",
            "primary_sector": "software_data",
            "allowed_profiles": ["software_data", "it_hardware"],
            "apply_sector_to_users": True,
            "ice": "009988776600011",
            "ville": "Rabat",
        },
    )
    assert prof_res.status_code == 200
    assert prof_res.json()["company_name"] == "Target Verified SARL"
    assert prof_res.json()["primary_sector"] == "software_data"
    assert prof_res.json()["company_details"]["ice"] == "009988776600011"

    me_res = client.get("/api/auth/me", headers=user_headers)
    assert me_res.status_code == 200
    assert me_res.json()["default_profile"] == "software_data"

    # 3. Suspend fraudulent account -> revokes existing session token immediately
    susp_res = client.patch(
        f"/api/admin/platform/tenants/{tid}/status",
        headers=pa_headers,
        json={"is_active": False, "reason": "Compte frauduleux"},
    )
    assert susp_res.status_code == 200
    assert susp_res.json()["is_active"] is False
    assert susp_res.json()["plan_status"] == "suspended"
    assert client.get("/api/auth/me", headers=user_headers).status_code in (401, 403)

    # Reactivate cleanly
    react_res = client.patch(
        f"/api/admin/platform/tenants/{tid}/status",
        headers=pa_headers,
        json={"is_active": True},
    )
    assert react_res.status_code == 200
    assert react_res.json()["is_active"] is True

    # Cannot suspend or delete the default platform tenant
    assert client.patch(
        "/api/admin/platform/tenants/00000000-0000-0000-0000-000000000001/status",
        headers=pa_headers,
        json={"is_active": False},
    ).status_code == 400
    assert client.delete(
        "/api/admin/platform/tenants/00000000-0000-0000-0000-000000000001",
        headers=pa_headers,
    ).status_code == 400

    # 4. Permanently delete fraudulent tenant
    del_res = client.delete(f"/api/admin/platform/tenants/{tid}", headers=pa_headers)
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] is True
    assert del_res.json()["removed_users"] == 1
    assert client.get("/api/auth/me", headers=user_headers).status_code == 401

