"""Comprehensive Multi-Tenant Data Isolation & PostgreSQL RLS Verification Suite."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.auth import (
    SYSTEM_USERS,
    User,
    _bind_tenant_context_from_user,
    create_session_token,
    get_current_user,
    invalidate_auth_user_cache,
)
from src.api.main import app
from src.core.tenant_context import (
    get_current_tenant_context,
    get_current_tenant_id,
    tenant_scoped_dir,
    tenant_scoped_path,
    use_tenant_context,
)
from src.database.session import _apply_pg_rls_after_begin, get_db_session
from src.models.base import Base
from src.models.notification import Notification
from src.models.profile import CompanyProfile, UserTenderAction
from src.models.tender import Buyer, Tender, TenderOutcome
from src.models.tenant import DEFAULT_TENANT_ID, Tenant
from src.models.user import User as DBUser


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(type_, compiler, **kw):
    """Map PostgreSQL UUID columns to TEXT-affinity CHAR(32) in SQLite test DBs."""
    return "CHAR(32)"


TENANT_A_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
TENANT_B_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")


def _make_user(
    *,
    tenant_id: uuid.UUID,
    email: str,
    role: str = "admin",
    is_platform_admin: bool = False,
    token_version: int = 1,
    default_profile: str = "it_hardware",
    allowed_profiles=None,
) -> User:
    return User(
        id=f"uid-{email}",
        email=email,
        username=email.split("@")[0],
        full_name=f"User {email}",
        title="Admin" if role == "admin" else "Analyst",
        role=role,
        avatar_color="emerald",
        permissions=["*"],
        tenant_id=str(tenant_id),
        is_platform_admin=is_platform_admin,
        token_version=token_version,
        default_profile=default_profile,
        allowed_profiles=allowed_profiles or ["*"],
    )


def _as_user(user: User):
    """Dependency override callable that binds TenantContext just like real JWT auth."""
    async def _dep() -> User:
        return _bind_tenant_context_from_user(user)
    return _dep


class _SyncTxAsyncWrapper:
    def __init__(self, tx):
        self._tx = tx

    async def __aenter__(self):
        self._tx.__enter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return self._tx.__exit__(exc_type, exc, tb)


class _SyncToAsyncSession:
    """Offline async adapter over a real SQLite-backed SQLAlchemy Session (no aiosqlite needed)."""

    def __init__(self, sync_session):
        self._sync = sync_session

    @property
    def bind(self):
        return self._sync.bind

    @property
    def info(self):
        return self._sync.info

    def add(self, instance):
        return self._sync.add(instance)

    def add_all(self, instances):
        return self._sync.add_all(instances)

    def expire_all(self):
        return self._sync.expire_all()

    def expunge(self, instance):
        return self._sync.expunge(instance)

    def expunge_all(self):
        return self._sync.expunge_all()

    def begin(self):
        return _SyncTxAsyncWrapper(self._sync.begin())

    def begin_nested(self):
        return _SyncTxAsyncWrapper(self._sync.begin_nested())

    async def execute(self, statement, params=None, **kwargs):
        return self._sync.execute(statement, params, **kwargs)

    async def scalar(self, statement, params=None, **kwargs):
        return self._sync.scalar(statement, params, **kwargs)

    async def scalars(self, statement, params=None, **kwargs):
        return self._sync.scalars(statement, params, **kwargs)

    async def get(self, entity, ident, **kwargs):
        return self._sync.get(entity, ident, **kwargs)

    async def delete(self, instance):
        return self._sync.delete(instance)

    async def flush(self, objects=None):
        return self._sync.flush(objects=objects)

    async def refresh(self, instance, attribute_names=None):
        return self._sync.refresh(instance, attribute_names=attribute_names)

    async def commit(self):
        return self._sync.commit()

    async def rollback(self):
        return self._sync.rollback()

    async def close(self):
        return self._sync.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self._sync.rollback()
        self._sync.close()
        return False


class _SyncToAsyncSessionFactory:
    def __init__(self, engine, maker):
        self._engine = engine
        self._maker = maker

    def __call__(self):
        return _SyncToAsyncSession(self._maker())


def _create_sqlite_session_factory():
    """Creates an isolated in-memory SQLite engine & async-compatible session factory."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tables = [t for t in Base.metadata.sorted_tables if t.name != "tender_embeddings"]
    Base.metadata.create_all(engine, tables=tables)
    maker = sessionmaker(bind=engine, expire_on_commit=False)
    sf = _SyncToAsyncSessionFactory(engine, maker)
    return engine, sf


def test_tenant_context_propagation_and_scoped_paths(tmp_path):
    assert get_current_tenant_context() is None
    assert get_current_tenant_id() == DEFAULT_TENANT_ID

    with use_tenant_context(TENANT_A_ID, email="a@alpha.ma", role="admin"):
        assert get_current_tenant_id() == TENANT_A_ID
        base_file = tmp_path / "data" / "company_profile.json"
        scoped_a = tenant_scoped_path(base_file, preserve_default=True)
        assert "tenants" in str(scoped_a) and str(TENANT_A_ID) in str(scoped_a)

        with use_tenant_context(TENANT_B_ID, email="b@beta.ma", role="analyst"):
            assert get_current_tenant_id() == TENANT_B_ID
            scoped_b = tenant_scoped_dir(tmp_path / "data" / "cache", preserve_default=True)
            assert str(TENANT_B_ID) in str(scoped_b)

        # Outer context restored cleanly
        assert get_current_tenant_id() == TENANT_A_ID

    assert get_current_tenant_context() is None
    default_file = tenant_scoped_path(tmp_path / "data" / "company_profile.json", preserve_default=True)
    assert default_file == tmp_path / "data" / "company_profile.json"


def test_rls_guc_listener_and_migration_020_coverage():
    from importlib.machinery import SourceFileLoader

    fake_op = MagicMock()
    with patch.dict(sys.modules, {"alembic": SimpleNamespace(op=fake_op)}):
        mod_020 = SourceFileLoader("m020", "alembic/versions/020_enable_rls.py").load_module()

    expected_tables = {
        "users",
        "company_profiles",
        "profile_matches",
        "user_tender_actions",
        "profile_alert_subscriptions",
        "tender_preparations",
        "tender_share_links",
        "notification_preferences",
        "notification_rules",
        "entity_watches",
        "notifications",
        "notification_deliveries",
        "daily_alert_logs",
        "email_dispatch_logs",
        "tender_studies",
        "profile_feedbacks",
        "tuner_states",
        "radar_share_links",
    }
    assert expected_tables.issubset(set(mod_020.TENANT_RLS_TABLES))

    # Simulate PostgreSQL SQLAlchemy Session + Transaction GUC application
    executed_sql = []

    class FakeConn:
        dialect = SimpleNamespace(name="postgresql")

        def execute(self, stmt, params=None):
            executed_sql.append((str(stmt), dict(params or {})))

    fake_conn = FakeConn()

    # Unset context MUST fail-closed ('' tenant UUID, admin=false)
    _apply_pg_rls_after_begin(None, None, fake_conn)
    assert "app.is_platform_admin = 'false'" in executed_sql[-2][0]
    assert "app.current_tenant_id = ''" in executed_sql[-1][0]

    # Active tenant context propagates exact UUID
    with use_tenant_context(TENANT_A_ID, is_platform_admin=False):
        _apply_pg_rls_after_begin(None, None, fake_conn)
        assert executed_sql[-2][1] == {"flag": "false"}
        assert executed_sql[-1][1] == {"tid": str(TENANT_A_ID)}

    # Platform admin context sets flag='true'
    with use_tenant_context(DEFAULT_TENANT_ID, is_platform_admin=True):
        _apply_pg_rls_after_begin(None, None, fake_conn)
        assert executed_sql[-2][1] == {"flag": "true"}
        assert executed_sql[-1][1] == {"tid": str(DEFAULT_TENANT_ID)}


@pytest.mark.asyncio
async def test_auth_token_version_revocation_and_tenant_provisioning_rbac():
    engine, sf = _create_sqlite_session_factory()
    try:
        async with sf() as session:
            session.add_all([
                Tenant(id=TENANT_A_ID, slug="alpha", company_name="Alpha SARL", plan="pro", is_active=True),
                Tenant(id=TENANT_B_ID, slug="beta", company_name="Beta SA", plan="pro", is_active=True),
                DBUser(
                    id=uuid.uuid4(),
                    tenant_id=TENANT_A_ID,
                    email="ceo@alpha.ma",
                    username="ceoalpha",
                    full_name="CEO Alpha",
                    role="admin",
                    is_active=True,
                    is_platform_admin=False,
                    token_version=2,
                    password_hash="x",
                    default_profile="it_hardware",
                    allowed_profiles=["*"],
                ),
            ])
            await session.commit()

        async def _override_db():
            async with sf() as s:
                yield s

        invalidate_auth_user_cache()
        app.dependency_overrides[get_db_session] = _override_db

        try:
            client = TestClient(app)

            # 1. Stale JWT (tv=1 < DB token_version=2) MUST be rejected with 401
            stale_tok = create_session_token(
                email="ceo@alpha.ma",
                role="admin",
                tenant_id=str(TENANT_A_ID),
                token_version=1,
            )
            with patch("src.api.auth.system_db_session", sf), \
                 patch("src.database.session.async_session_factory", sf), \
                 patch("src.api.routes.tenants.system_db_session", sf):
                res_stale = client.get("/api/tenant", headers={"Authorization": f"Bearer {stale_tok}"})
                assert res_stale.status_code == 401

                # Fresh JWT (tv=2) succeeds and resolves Tenant A
                fresh_tok = create_session_token(
                    email="ceo@alpha.ma",
                    role="admin",
                    tenant_id=str(TENANT_A_ID),
                    token_version=2,
                )
                res_ok = client.get("/api/tenant", headers={"Authorization": f"Bearer {fresh_tok}"})
                assert res_ok.status_code == 200
                assert res_ok.json()["slug"] == "alpha"

                # 2. Normal Tenant Admin CANNOT list or provision platform tenants (403)
                res_list_forbidden = client.get(
                    "/api/admin/platform/tenants",
                    headers={"Authorization": f"Bearer {fresh_tok}"},
                )
                assert res_list_forbidden.status_code == 403

                res_prov_forbidden = client.post(
                    "/api/admin/platform/tenants",
                    json={"slug": "gamma", "company_name": "Gamma SARL"},
                    headers={"Authorization": f"Bearer {fresh_tok}"},
                )
                assert res_prov_forbidden.status_code == 403

                # 3. Tenant Admin creating a user binds new user strictly to Tenant A
                res_create = client.post(
                    "/api/auth/users",
                    json={
                        "full_name": "Analyst Alpha",
                        "email": "analyst@alpha.ma",
                        "role": "analyst",
                        "password": "Password123!",
                        "default_profile": "it_hardware",
                        "allowed_profiles": ["it_hardware"],
                    },
                    headers={"Authorization": f"Bearer {fresh_tok}"},
                )
                assert res_create.status_code in (200, 201)
                assert res_create.json()["tenant_id"] == str(TENANT_A_ID)

                # 4. Platform Super-Admin CAN provision Tenant C cleanly
                super_admin = _make_user(
                    tenant_id=DEFAULT_TENANT_ID,
                    email="super@bergag.ma",
                    is_platform_admin=True,
                )
                app.dependency_overrides[get_current_user] = _as_user(super_admin)
                res_prov = client.post(
                    "/api/admin/platform/tenants",
                    json={"slug": "gamma", "company_name": "Gamma Tech"},
                )
                assert res_prov.status_code == 201
                assert res_prov.json()["slug"] == "gamma"
        finally:
            app.dependency_overrides.clear()
            invalidate_auth_user_cache()
            SYSTEM_USERS.pop("analyst@alpha.ma", None)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_company_profile_and_userscript_isolated_per_tenant(tmp_path, monkeypatch):
    from src.api.routes import company_profile as cp_mod

    monkeypatch.setattr(cp_mod, "COMPANY_PROFILE_PATH", tmp_path / "company_profile.json")
    engine, sf = _create_sqlite_session_factory()
    try:
        async with sf() as s:
            s.add_all([
                Tenant(id=TENANT_A_ID, slug="alpha", company_name="Alpha", plan="pro"),
                Tenant(id=TENANT_B_ID, slug="beta", company_name="Beta", plan="pro"),
            ])
            await s.commit()

        user_a = _make_user(tenant_id=TENANT_A_ID, email="admin@alpha.ma")
        user_b = _make_user(tenant_id=TENANT_B_ID, email="admin@beta.ma")

        client = TestClient(app)
        with patch("src.database.session.async_session_factory", sf):
            try:
                app.dependency_overrides[get_current_user] = _as_user(user_a)
                res_a = client.put("/api/admin/company-profile", json={"raison_social": "ALPHA TECH SARL", "ice": "001111111000011"})
                assert res_a.status_code == 200

                app.dependency_overrides[get_current_user] = _as_user(user_b)
                res_b = client.put("/api/admin/company-profile", json={"raison_social": "BETA INFRA SA", "ice": "002222222000022"})
                assert res_b.status_code == 200

                # Verify zero cross-tenant bleed on GET and Tampermonkey script
                app.dependency_overrides[get_current_user] = _as_user(user_a)
                assert client.get("/api/admin/company-profile").json()["profile"]["raison_social"] == "ALPHA TECH SARL"
                script_a = client.get("/api/admin/company-profile/userscript.user.js").text
                assert "ALPHA TECH SARL" in script_a
                assert "BETA INFRA SA" not in script_a

                app.dependency_overrides[get_current_user] = _as_user(user_b)
                assert client.get("/api/admin/company-profile").json()["profile"]["raison_social"] == "BETA INFRA SA"
                script_b = client.get("/api/admin/company-profile/userscript.user.js").text
                assert "BETA INFRA SA" in script_b
                assert "ALPHA TECH SARL" not in script_b
            finally:
                app.dependency_overrides.clear()
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_preparation_pipeline_studies_and_briefs_isolated_in_db(tmp_path, monkeypatch):
    from src.api.routes import ao_brief as brief_mod
    from src.engine import antigravity_study as study_mod
    from src.engine import bid_prep as prep_mod
    from src.engine import pipeline_manager as pm_mod

    monkeypatch.setattr(prep_mod, "PREPARATIONS_FALLBACK_DIR", tmp_path / "prep")
    monkeypatch.setattr(pm_mod, "STORAGE_FILE", tmp_path / "pipeline.json")
    monkeypatch.setattr(study_mod, "ANTIGRAVITY_LEDGER_PATH", tmp_path / "studies.json")
    monkeypatch.setattr(brief_mod, "AO_BRIEFS_DIR", tmp_path / "ai_briefs")
    monkeypatch.setattr(brief_mod, "AI_BRIEF_IMAGES_DIR", tmp_path / "ai_brief_images")
    study_mod.antigravity_study_manager._base_ledger_path = tmp_path / "studies.json"
    study_mod.antigravity_study_manager._tenant_studies.clear()
    study_mod.antigravity_study_manager._loaded_tenants.clear()
    pm_mod.pipeline_manager._tenant_pipelines.clear()
    pm_mod.pipeline_manager._loaded_tenants.clear()

    engine, sf = _create_sqlite_session_factory()
    try:
        buyer_id = uuid.uuid4()
        now = datetime.now(timezone.utc)
        async with sf() as s:
            s.add_all([
                Tenant(id=TENANT_A_ID, slug="alpha", company_name="Alpha", plan="pro"),
                Tenant(id=TENANT_B_ID, slug="beta", company_name="Beta", plan="pro"),
                CompanyProfile(
                    id=uuid.uuid4(),
                    tenant_id=TENANT_A_ID,
                    profile_name="Matériel IT Alpha",
                    profile_slug="it_hardware",
                    config_yaml="profile_name: Matériel IT Alpha",
                ),
                CompanyProfile(
                    id=uuid.uuid4(),
                    tenant_id=TENANT_B_ID,
                    profile_name="Matériel IT Beta",
                    profile_slug="it_hardware",
                    config_yaml="profile_name: Matériel IT Beta",
                ),
                Buyer(id=buyer_id, slug="ministere-x", official_name="Ministère X", buyer_type="etat"),
                Tender(
                    portal_id=700001,
                    source_type="bdc",
                    reference="BC-700/2026",
                    compound_natural_key="ministere-x:BC-700/2026:2026",
                    buyer_id=buyer_id,
                    title="Fourniture serveurs & stockage",
                    main_category="Fournitures",
                    execution_location="Rabat",
                    published_at=now - timedelta(days=1),
                    deadline_at=now + timedelta(days=6),
                    status="active",
                ),
            ])
            await s.commit()

        async def _override_db():
            async with sf() as s:
                yield s

        user_a = _make_user(tenant_id=TENANT_A_ID, email="a@alpha.ma")
        user_b = _make_user(tenant_id=TENANT_B_ID, email="b@beta.ma")

        app.dependency_overrides[get_db_session] = _override_db
        with patch("src.database.session.async_session_factory", sf):
            try:
                client = TestClient(app)

                # 1. Bid Preparation isolation
                app.dependency_overrides[get_current_user] = _as_user(user_a)
                res_get_a = client.get("/api/dossier/700001/preparer")
                assert res_get_a.status_code == 200
                prep_payload_a = res_get_a.json()["preparation"]
                res_put_a = client.put(
                    "/api/dossier/700001/preparer",
                    json={"notes": "Note confidentielle Alpha", "checklist": prep_payload_a.get("checklist", [])},
                )
                assert res_put_a.status_code == 200

                app.dependency_overrides[get_current_user] = _as_user(user_b)
                res_get_b = client.get("/api/dossier/700001/preparer")
                assert res_get_b.status_code == 200
                assert "Note confidentielle Alpha" not in (res_get_b.json()["preparation"].get("notes") or "")

                # 2. Pipeline isolation
                app.dependency_overrides[get_current_user] = _as_user(user_a)
                res_act_a = client.post(
                    "/api/actions",
                    json={"tender_id": 700001, "action": "bidded", "bid_amount_mad": 185000.0},
                )
                assert res_act_a.status_code == 200

                app.dependency_overrides[get_current_user] = _as_user(user_b)
                pipe_b = client.get("/api/pipeline").json()
                assert pipe_b == []
                res_act_b = client.post(
                    "/api/actions",
                    json={"tender_id": 700001, "action": "shortlisted", "bid_amount_mad": 140000.0},
                )
                assert res_act_b.status_code == 200

                app.dependency_overrides[get_current_user] = _as_user(user_a)
                pipe_a = client.get("/api/pipeline").json()
                assert len(pipe_a) == 1 and pipe_a[0]["bid_amount_mad"] == 185000.0

                app.dependency_overrides[get_current_user] = _as_user(user_b)
                pipe_b2 = client.get("/api/pipeline").json()
                assert len(pipe_b2) == 1 and pipe_b2[0]["bid_amount_mad"] == 140000.0

                # 3. Expert Study & AI Brief isolation
                app.dependency_overrides[get_current_user] = _as_user(user_a)
                res_st_a = client.post(
                    "/api/agent/expert/study/700001",
                    json={"verdict": "GO", "priority_tier": "P1", "opportunity_score": 92.0, "why_reasons": ["Alpha synergy"]},
                )
                assert res_st_a.status_code == 200
                res_br_a = client.post(
                    "/api/tenders/700001/ai-brief",
                    json={"decision": "GO", "summary": "Synthèse confidentielle Alpha"},
                )
                assert res_br_a.status_code == 200

                app.dependency_overrides[get_current_user] = _as_user(user_b)
                res_br_b = client.get("/api/tenders/700001/ai-brief")
                assert res_br_b.status_code == 200
                assert res_br_b.json()["summary"] == ""
                assert client.get("/api/agent/expert/study/700001").status_code == 404
                with use_tenant_context(TENANT_B_ID):
                    assert study_mod.antigravity_study_manager.get_study(700001) is None
                with use_tenant_context(TENANT_A_ID):
                    assert study_mod.antigravity_study_manager.get_study(700001).verdict == "GO"

                # 4. AI Brief Image isolation
                app.dependency_overrides[get_current_user] = _as_user(user_a)
                res_img = client.post(
                    "/api/tenders/700001/ai-brief/image",
                    files={"file": ("secret.png", b"\x89PNG\r\n\x1a\nalpha", "image/png")},
                )
                assert res_img.status_code == 200
                img_name = res_img.json()["filename"]
                assert client.get(f"/api/tenders/700001/ai-brief/image/{img_name}").status_code == 200

                app.dependency_overrides[get_current_user] = _as_user(user_b)
                assert client.get(f"/api/tenders/700001/ai-brief/image/{img_name}").status_code == 404
            finally:
                app.dependency_overrides.clear()
    finally:
        engine.dispose()


def test_feedback_active_tuner_and_custom_profiles_isolation(tmp_path, monkeypatch):
    from src.engine import active_learning as al_mod
    from src.engine import feedback_manager as fm_mod
    from src.profiles import loader as prof_mod

    monkeypatch.setattr(fm_mod, "STORAGE_FILE", tmp_path / "feedbacks.json")
    monkeypatch.setattr(al_mod, "TUNER_LEDGER_FILE", tmp_path / "tuner.json")
    monkeypatch.setattr(prof_mod, "TENANT_PROFILES_ROOT", tmp_path / "tenant_profiles")
    fm_mod.feedback_manager._tenant_feedbacks.clear()
    fm_mod.feedback_manager._tenant_aligned_terms.clear()
    fm_mod.feedback_manager._tenant_rejected_terms.clear()
    fm_mod.feedback_manager._loaded_tenants.clear()
    al_mod.active_tuner._tenant_sessions.clear()
    al_mod.active_tuner._loaded_tenants.clear()
    prof_mod.invalidate_profile_loader_cache()

    # Feedback isolation
    fm_mod.feedback_manager.record_feedback(
        portal_id=88001,
        profile_name="it_hardware",
        is_aligned=True,
        tender_title="Fourniture switches Cisco Catalyst",
        tenant_id=TENANT_A_ID,
    )
    assert 88001 in fm_mod.feedback_manager.get_aligned_portal_ids("it_hardware", tenant_id=TENANT_A_ID)
    assert 88001 not in fm_mod.feedback_manager.get_aligned_portal_ids("it_hardware", tenant_id=TENANT_B_ID)
    assert fm_mod.feedback_manager.get_profile_stats("it_hardware", tenant_id=TENANT_B_ID)["aligned_count"] == 0

    # Active tuner isolation
    with use_tenant_context(TENANT_A_ID):
        al_mod.active_tuner.record_swipe(
            portal_id=88001,
            profile_id="it_hardware",
            decision="accept",
            tender_data={"title": "Switches Cisco"},
            score_before=60.0,
        )
        assert al_mod.active_tuner.get_stats("it_hardware")["metrics"]["accepted_count"] == 1
    with use_tenant_context(TENANT_B_ID):
        assert al_mod.active_tuner.get_stats("it_hardware")["metrics"]["accepted_count"] == 0

    # Custom YAML profile isolation (never pollutes config/profiles)
    base_it = prof_mod.load_profile("it_hardware", tenant_id=TENANT_A_ID)
    custom_data = base_it.model_dump(exclude={"profile_id"})
    custom_data["profile_name"] = "Quantum Alpha"
    saved_prof = prof_mod.save_profile(custom_data, "custom_quantum_a", tenant_id=TENANT_A_ID)
    assert saved_prof.profile_id == "custom_quantum_a"
    expected_yaml = tmp_path / "tenant_profiles" / str(TENANT_A_ID) / "profiles" / "custom_quantum_a.yaml"
    assert expected_yaml.exists()
    assert prof_mod.load_profile("custom_quantum_a", tenant_id=TENANT_A_ID).profile_name == "Quantum Alpha"
    with pytest.raises(FileNotFoundError):
        prof_mod.load_profile("custom_quantum_a", tenant_id=TENANT_B_ID)


@pytest.mark.asyncio
async def test_share_links_and_radar_shares_cross_tenant_isolation(tmp_path, monkeypatch):
    from src.api.routes import radar_shares as rs_mod
    from src.engine import antigravity_study as study_mod
    from src.engine import bid_prep as prep_mod
    from src.engine import pipeline_manager as pm_mod

    monkeypatch.setattr(rs_mod, "_SHARES_PATH", tmp_path / "radar_shares.json")
    monkeypatch.setattr(prep_mod, "PREPARATIONS_FALLBACK_DIR", tmp_path / "prep")
    monkeypatch.setattr(pm_mod, "STORAGE_FILE", tmp_path / "pipeline.json")
    monkeypatch.setattr(study_mod, "ANTIGRAVITY_LEDGER_PATH", tmp_path / "studies.json")
    study_mod.antigravity_study_manager._base_ledger_path = tmp_path / "studies.json"
    study_mod.antigravity_study_manager._tenant_studies.clear()
    study_mod.antigravity_study_manager._loaded_tenants.clear()
    pm_mod.pipeline_manager._tenant_pipelines.clear()
    pm_mod.pipeline_manager._loaded_tenants.clear()

    engine, sf = _create_sqlite_session_factory()
    try:
        buyer_id = uuid.uuid4()
        now = datetime.now(timezone.utc)
        async with sf() as s:
            s.add_all([
                Tenant(id=TENANT_A_ID, slug="alpha", company_name="Alpha", plan="pro"),
                Tenant(id=TENANT_B_ID, slug="beta", company_name="Beta", plan="pro"),
                Buyer(id=buyer_id, slug="agence-z", official_name="Agence Z", buyer_type="etablissement"),
                Tender(
                    portal_id=700099,
                    source_type="bdc",
                    reference="BC-SHARE/2026",
                    compound_natural_key="agence-z:BC-SHARE/2026:2026",
                    buyer_id=buyer_id,
                    title="Audit cybersécurité SI",
                    main_category="Services",
                    execution_location="Casablanca",
                    published_at=now - timedelta(days=1),
                    deadline_at=now + timedelta(days=4),
                    status="active",
                ),
            ])
            await s.commit()

        async def _override_db():
            async with sf() as s:
                yield s

        user_a = _make_user(tenant_id=TENANT_A_ID, email="a@alpha.ma")
        user_b = _make_user(tenant_id=TENANT_B_ID, email="b@beta.ma")

        app.dependency_overrides[get_db_session] = _override_db
        with patch("src.database.session.system_db_session", sf), \
             patch("src.database.session.async_session_factory", sf):
            try:
                client = TestClient(app)

                # Tenant A creates tender share link & radar share link
                app.dependency_overrides[get_current_user] = _as_user(user_a)
                res_tshare = client.post(
                    "/api/tenders/700099/shares",
                    json={"profile_name": "it_hardware", "expires_hours": 24},
                )
                assert res_tshare.status_code == 201
                t_token = res_tshare.json()["token"]

                res_rshare = client.post(
                    "/api/analytics/shares",
                    json={"entity_type": "buyer", "entity_name": "Agence Z", "expires_hours": 24},
                )
                assert res_rshare.status_code == 201
                r_token = res_rshare.json()["token"]

                # Tenant B cannot list or revoke Tenant A's share links
                app.dependency_overrides[get_current_user] = _as_user(user_b)
                assert client.get("/api/tenders/700099/shares").json()["shares"] == []
                assert client.delete(f"/api/shares/{t_token}").status_code == 404
                assert client.get("/api/analytics/shares?entity_type=buyer&entity_name=Agence%20Z").json() == []
                assert client.delete(f"/api/analytics/shares/{r_token}").status_code == 404

                # Anonymous public access still resolves Tenant A's share across tenants via system_db_session
                app.dependency_overrides.pop(get_current_user, None)
                res_pub = client.get(f"/api/share/{t_token}/data")
                assert res_pub.status_code == 200
                assert res_pub.json()["tender"]["portal_id"] == 700099
            finally:
                app.dependency_overrides.clear()
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_feed_cache_and_redis_jobs_isolated_per_tenant(tmp_path, monkeypatch):
    from src.api.routes import feed as feed_mod
    from src.api.schemas import TenderFeedItem
    from src.core import redis_bus

    monkeypatch.setattr(feed_mod, "FEED_DISK_CACHE_DIR", tmp_path / "feed_cache")
    feed_mod._FEED_SCORED_CACHE.clear()
    dl = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%d/%m/%Y %H:%M")

    def _item(pid):
        return TenderFeedItem(
            portal_id=pid,
            source_type="bdc",
            reference=f"R-{pid}",
            title=f"Item {pid}",
            buyer_name="Buyer",
            execution_location="Rabat",
            main_category="Services",
            published_at="01/12/2026 09:00",
            deadline_at=dl,
            status="active",
            match_score=82.0,
            decision_verdict="GO",
            line_item_count=1,
            portal_url=f"https://example.com/{pid}",
        )

    feed_mod._save_disk_feed_cache_sync("it_hardware", "bdc", [_item(111)], tid_str=str(TENANT_A_ID))
    feed_mod._save_disk_feed_cache_sync("it_hardware", "bdc", [_item(222)], tid_str=str(TENANT_B_ID))
    feed_mod._FEED_SCORED_CACHE[(str(TENANT_A_ID), "it_hardware", "bdc")] = (1e12, [_item(111)])
    feed_mod._FEED_SCORED_CACHE[(str(TENANT_B_ID), "it_hardware", "bdc")] = (1e12, [_item(222)])

    # Invalidating Tenant A keeps Tenant B both in RAM and on disk
    feed_mod.invalidate_feed_cache("it_hardware", prewarm=False, tenant_id=TENANT_A_ID)
    assert (str(TENANT_A_ID), "it_hardware", "bdc") not in feed_mod._FEED_SCORED_CACHE
    assert feed_mod._load_disk_feed_cache("it_hardware", "bdc", tenant_id=TENANT_A_ID) is None
    assert (str(TENANT_B_ID), "it_hardware", "bdc") in feed_mod._FEED_SCORED_CACHE
    assert [i.portal_id for i in feed_mod._load_disk_feed_cache("it_hardware", "bdc", tenant_id=TENANT_B_ID)] == [222]

    # Redis memory jobs isolation
    redis_bus._LOCAL_JOBS.clear()
    with patch("src.core.redis_bus.get_redis_client", AsyncMock(return_value=None)):
        await redis_bus.update_job_state("job-a", status="in_progress", tenant_id=str(TENANT_A_ID))
        await redis_bus.update_job_state("job-b", status="in_progress", tenant_id=str(TENANT_B_ID))
        await redis_bus.update_job_state("job-global", status="in_progress", tenant_id=None)

        jobs_a = await redis_bus.list_active_jobs(tenant_id=str(TENANT_A_ID), is_platform_admin=False)
        assert [j["job_id"] for j in jobs_a] == ["job-a"]

        jobs_all = await redis_bus.list_active_jobs(tenant_id=str(DEFAULT_TENANT_ID), is_platform_admin=True)
        assert {j["job_id"] for j in jobs_all} == {"job-a", "job-b", "job-global"}


@pytest.mark.asyncio
async def test_notification_watcher_daily_digest_and_email_history_isolated(tmp_path, monkeypatch):
    from src.alerts import email_dispatcher as ed_mod
    from src.alerts.email_dispatcher import EmailHistoryManager
    from src.api.routes import company_profile as cp_mod
    from src.engine import pipeline_manager as pm_mod
    from src.engine.notification_watcher import watch_tracked_dossiers
    from src.scheduler.jobs import _run_daily_digest_for_tenant

    monkeypatch.setattr(cp_mod, "COMPANY_PROFILE_PATH", tmp_path / "company_profile.json")
    monkeypatch.setattr(pm_mod, "STORAGE_FILE", tmp_path / "pipeline.json")
    monkeypatch.setattr(ed_mod, "EMAIL_HISTORY_LEDGER_PATH", tmp_path / "email_history.json")
    pm_mod.pipeline_manager._tenant_pipelines.clear()
    pm_mod.pipeline_manager._loaded_tenants.clear()

    cp_mod.save_company_profile(cp_mod.CompanyProfilePayload(raison_social="ALPHA SOLUTIONS SARL"), tenant_id=TENANT_A_ID)
    cp_mod.save_company_profile(cp_mod.CompanyProfilePayload(raison_social="BETA LOGISTIQUE SA"), tenant_id=TENANT_B_ID)

    engine, sf = _create_sqlite_session_factory()
    try:
        buyer_id = uuid.uuid4()
        cp_a_id = uuid.uuid4()
        cp_b_id = uuid.uuid4()
        now = datetime.now(timezone.utc)
        async with sf() as s:
            s.add_all([
                Tenant(id=TENANT_A_ID, slug="alpha", company_name="Alpha Solutions", plan="pro"),
                Tenant(id=TENANT_B_ID, slug="beta", company_name="Beta Logistique", plan="pro"),
                DBUser(
                    id=uuid.uuid4(),
                    tenant_id=TENANT_A_ID,
                    email="alerts@alpha.ma",
                    username="alerts_a",
                    full_name="Alerts A",
                    role="admin",
                    is_active=True,
                    password_hash="x",
                    default_profile="it_hardware",
                    allowed_profiles=["*"],
                ),
                DBUser(
                    id=uuid.uuid4(),
                    tenant_id=TENANT_B_ID,
                    email="alerts@beta.ma",
                    username="alerts_b",
                    full_name="Alerts B",
                    role="admin",
                    is_active=True,
                    password_hash="x",
                    default_profile="it_hardware",
                    allowed_profiles=["*"],
                ),
                Buyer(id=buyer_id, slug="min-test", official_name="Ministère Test", buyer_type="etat"),
                Tender(
                    portal_id=700555,
                    source_type="bdc",
                    reference="BC-WIN/2026",
                    compound_natural_key="min-test:BC-WIN/2026:2026",
                    buyer_id=buyer_id,
                    title="Fourniture PC & serveurs Linux FastAPI",
                    main_category="Fournitures",
                    execution_location="Rabat",
                    published_at=now - timedelta(hours=2),
                    deadline_at=now + timedelta(days=4),
                    status="active",
                ),
                TenderOutcome(
                    tender_id=700555,
                    outcome_status="attribue",
                    winner_name="ALPHA SOLUTIONS SARL",
                    awarded_amount_ttc=150000.0,
                    devis_count=4,
                    awarded_at=now,
                ),
                CompanyProfile(
                    id=cp_a_id,
                    tenant_id=TENANT_A_ID,
                    profile_slug="it_hardware",
                    profile_name="Matériel IT Alpha",
                    config_yaml="profile_name: Matériel IT Alpha",
                    is_active=True,
                ),
                CompanyProfile(
                    id=cp_b_id,
                    tenant_id=TENANT_B_ID,
                    profile_slug="it_hardware",
                    profile_name="Matériel IT Beta",
                    config_yaml="profile_name: Matériel IT Beta",
                    is_active=True,
                ),
                UserTenderAction(
                    id=uuid.uuid4(),
                    tenant_id=TENANT_A_ID,
                    profile_id=cp_a_id,
                    tender_id=700555,
                    action="bidded",
                    extra_data={"portal_id": 700555, "action": "bidded", "bid_amount_mad": 150000.0},
                ),
                UserTenderAction(
                    id=uuid.uuid4(),
                    tenant_id=TENANT_B_ID,
                    profile_id=cp_b_id,
                    tender_id=700555,
                    action="bidded",
                    extra_data={"portal_id": 700555, "action": "bidded", "bid_amount_mad": 165000.0},
                ),
            ])
            await s.commit()

        with patch("src.database.session.async_session_factory", sf):
            async with sf() as s:
                await watch_tracked_dossiers(s, now_utc=now)
                from sqlalchemy import select
                notifs_a = (await s.execute(select(Notification).where(Notification.tenant_id == TENANT_A_ID))).scalars().all()
                notifs_b = (await s.execute(select(Notification).where(Notification.tenant_id == TENANT_B_ID))).scalars().all()
                assert len(notifs_a) == 1 and notifs_a[0].event_type == "DOSSIER_AWARDED_SELF"
                assert len(notifs_b) == 1 and notifs_b[0].event_type == "DOSSIER_AWARDED_COMPETITOR"

            # Daily digest isolation: Tenant A sent does NOT suppress Tenant B
            disp_a = MagicMock(recipient="a@alpha.ma", send_daily_digest=AsyncMock(return_value=True))
            disp_b = MagicMock(recipient="b@beta.ma", send_daily_digest=AsyncMock(return_value=True))
            fake_diag = SimpleNamespace(matching_rate=91.0, primary_domain="IT")
            fake_cascade = SimpleNamespace(overall_score=88.0, red_flags=[])

            with patch("src.engine.ai_diagnostician.AIAvisDiagnostician.diagnose_tender", return_value=fake_diag), \
                 patch("src.engine.scoring_cascade.ScoringCascadeEngine.evaluate_tender", AsyncMock(return_value=fake_cascade)), \
                 patch("src.engine.opportunity_xyz.fetch_market_context_for_tender", AsyncMock(return_value={"buyer_spent_ytd_mad": 100000.0})), \
                 patch("src.ingestion.coordinator.IngestionCoordinator.set_watermark", AsyncMock()):
                res_a = await _run_daily_digest_for_tenant(
                    tenant_id=TENANT_A_ID,
                    min_score=70.0,
                    digest_date="2026-12-14",
                    session_factory=sf,
                    email_dispatcher=disp_a,
                )
                assert res_a["sent"] is True and res_a["count"] == 1

                # Second run for Tenant A is deduplicated, while Tenant B still receives its digest
                res_a2 = await _run_daily_digest_for_tenant(
                    tenant_id=TENANT_A_ID,
                    min_score=70.0,
                    digest_date="2026-12-14",
                    session_factory=sf,
                    email_dispatcher=disp_a,
                )
                assert res_a2["sent"] is False and res_a2["count"] == 0

                res_b = await _run_daily_digest_for_tenant(
                    tenant_id=TENANT_B_ID,
                    min_score=70.0,
                    digest_date="2026-12-14",
                    session_factory=sf,
                    email_dispatcher=disp_b,
                )
                assert res_b["sent"] is True and res_b["count"] == 1

            # EmailHistoryManager isolation across BOTH SQLite EmailDispatchLog and JSON ledger
            mgr = EmailHistoryManager()
            with use_tenant_context(TENANT_A_ID):
                await mgr.record("daily_digest", "a@alpha.ma", "Digest Alpha", "sent", "<p>A</p>", "A", [700555])
            with use_tenant_context(TENANT_B_ID):
                assert [h["subject"] for h in await mgr.list_history()] == []
                await mgr.record("daily_digest", "b@beta.ma", "Digest Beta", "sent", "<p>B</p>", "B", [700555])
                assert [h["subject"] for h in await mgr.list_history()] == ["Digest Beta"]
            with use_tenant_context(TENANT_A_ID):
                assert [h["subject"] for h in await mgr.list_history()] == ["Digest Alpha"]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_alert_service_delivery_tenant_isolation():
    from src.models.notification import NotificationDelivery, NotificationPreference
    from src.services.alert_service import dispatch_pending_notification_deliveries

    engine, sf = _create_sqlite_session_factory()
    try:
        nid_a = uuid.uuid4()
        nid_b = uuid.uuid4()
        did_a_email = uuid.uuid4()
        did_a_hook = uuid.uuid4()
        did_b_email = uuid.uuid4()
        did_b_hook = uuid.uuid4()

        async with sf() as s:
            s.add_all([
                Tenant(id=TENANT_A_ID, slug="alpha", company_name="Alpha", plan="pro"),
                Tenant(id=TENANT_B_ID, slug="beta", company_name="Beta", plan="pro"),
                NotificationPreference(
                    id=uuid.uuid4(),
                    tenant_id=TENANT_A_ID,
                    user_email="shared@firm.ma",
                    webhook_url="https://hooks.alpha.ma/alert",
                ),
                NotificationPreference(
                    id=uuid.uuid4(),
                    tenant_id=TENANT_B_ID,
                    user_email="shared@firm.ma",
                    webhook_url="https://hooks.beta.ma/alert",
                ),
                Notification(
                    id=nid_a,
                    tenant_id=TENANT_A_ID,
                    user_email="shared@firm.ma",
                    priority="P0",
                    category="dossier_outcome",
                    event_type="DOSSIER_AWARDED_SELF",
                    dedupe_key="k_a",
                    title="Alpha Notification",
                    body="Alpha Body",
                ),
                Notification(
                    id=nid_b,
                    tenant_id=TENANT_B_ID,
                    user_email="shared@firm.ma",
                    priority="P0",
                    category="dossier_outcome",
                    event_type="DOSSIER_AWARDED_COMPETITOR",
                    dedupe_key="k_b",
                    title="Beta Notification",
                    body="Beta Body",
                ),
                NotificationDelivery(
                    id=did_a_email,
                    tenant_id=TENANT_A_ID,
                    notification_id=nid_a,
                    channel="email_instant",
                    status="pending",
                ),
                NotificationDelivery(
                    id=did_a_hook,
                    tenant_id=TENANT_A_ID,
                    notification_id=nid_a,
                    channel="webhook",
                    status="pending",
                ),
                NotificationDelivery(
                    id=did_b_email,
                    tenant_id=TENANT_B_ID,
                    notification_id=nid_b,
                    channel="email_instant",
                    status="pending",
                ),
                NotificationDelivery(
                    id=did_b_hook,
                    tenant_id=TENANT_B_ID,
                    notification_id=nid_b,
                    channel="webhook",
                    status="pending",
                ),
            ])
            await s.commit()

        seen_emails = []
        seen_hooks = []

        async def _fake_email(self, notif_dict, recipient):
            seen_emails.append((str(get_current_tenant_id()), notif_dict["title"], recipient))
            return True

        async def _fake_hook(self, url, notif_dict):
            seen_hooks.append((str(get_current_tenant_id()), url, notif_dict["title"]))
            return True

        with patch("src.alerts.email_dispatcher.EmailDispatcher.send_notification_alert", _fake_email), \
             patch("src.services.alert_service.WebhookDispatcher.send_lifecycle_notification", _fake_hook):
            async with sf() as s:
                res_a = await dispatch_pending_notification_deliveries(s, tenant_id=TENANT_A_ID)
                assert res_a == {"processed": 2, "sent": 2, "failed": 0}
                assert seen_emails == [(str(TENANT_A_ID), "Alpha Notification", "shared@firm.ma")]
                assert seen_hooks == [(str(TENANT_A_ID), "https://hooks.alpha.ma/alert", "Alpha Notification")]

                # Tenant B deliveries remain pending until explicitly dispatched for Tenant B
                deliv_b = await s.get(NotificationDelivery, did_b_hook)
                assert deliv_b.status == "pending"

                res_b = await dispatch_pending_notification_deliveries(s, tenant_id=TENANT_B_ID)
                assert res_b == {"processed": 2, "sent": 2, "failed": 0}
                assert seen_hooks[-1] == (str(TENANT_B_ID), "https://hooks.beta.ma/alert", "Beta Notification")
    finally:
        engine.dispose()

