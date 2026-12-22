"""Offline tests for SupplierPriceEvidence + Gemini google_search grounding guards."""

import ast
from pathlib import Path
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.api.main import app
from src.engine.agent import price_research as pr
from src.engine.agent.tools import PriceResearchToolArgs, ToolContext, _tool_research_product_price
from src.models import Base

TENANT_A = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
TENANT_B = uuid.UUID("bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee")


class _SyncAsAsyncSession:
    def __init__(self, s: Session):
        self._s = s

    async def execute(self, stmt):
        return self._s.execute(stmt)

    def add(self, obj):
        self._s.add(obj)

    async def flush(self):
        self._s.flush()


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return engine, _SyncAsAsyncSession(Session(engine))


def test_normalize_price_ht():
    assert pr.normalize_price_ht(120, "MAD", "TTC") == 100.0
    assert pr.normalize_price_ht(100, "MAD", "HT") == 100.0
    assert pr.normalize_price_ht(100, "MAD", "UNKNOWN") is None
    assert pr.normalize_price_ht(100, "EUR", "HT") is None
    assert pr.normalize_price_ht(0, "MAD", "HT") is None


def test_sanitize_drops_fabricated_urls():
    offers = [
        {"supplier_name": "A", "match_type": "exact", "price_raw": 120, "currency": "MAD",
         "tax_basis": "TTC", "source_url": "https://real.ma/p/1"},
        {"supplier_name": "B", "match_type": "exact", "price_raw": 90, "currency": "MAD",
         "tax_basis": "HT", "source_url": "https://fake.example/x"},
    ]
    out = pr.sanitize_grounded_offers(offers, {"https://real.ma/p/1"}, query_ref="x")
    assert out[0]["verification_status"] == "GROUNDED_WEB" and out[0]["source_url"]
    assert out[1]["verification_status"] == "SNIPPET_ONLY" and out[1]["source_url"] is None


def test_summary_exact_only():
    rows = [
        {"match_type": "exact", "price_ht_normalized": 100.0, "verification_status": "GROUNDED_WEB"},
        {"match_type": "exact", "price_ht_normalized": 200.0, "verification_status": "GROUNDED_WEB"},
        {"match_type": "equivalent", "price_ht_normalized": 1.0, "verification_status": "GROUNDED_WEB"},
        {"match_type": "exact", "price_ht_normalized": 5.0, "verification_status": "REJECTED"},
    ]
    s = pr.summarize_evidence_prices(rows)
    assert (s["min_ht_mad"], s["median_ht_mad"], s["max_ht_mad"]) == (100.0, 150.0, 200.0)


def test_migration_033_ast():
    src = Path("alembic/versions/033_supplier_price_evidence.py").read_text(encoding="utf-8")
    ast.parse(src)
    assert "032_agent_foundation_and_rls_fix" in src
    assert "FORCE ROW LEVEL SECURITY" in src
    assert "app.current_tenant_id" in src


def test_routes_mounted():
    paths = set(app.openapi()["paths"].keys())
    for p in (
        "/api/tenders/{portal_id}/price-evidence",
        "/api/tenders/{portal_id}/price-evidence/research",
        "/api/tenders/{portal_id}/price-evidence/{evidence_id}/select",
        "/api/tenders/{portal_id}/price-evidence/{evidence_id}",
    ):
        assert p in paths


@pytest.mark.asyncio
async def test_store_list_and_tenant_isolation():
    engine, session = _session()
    try:
        async def caller(**kw):
            return {"offers": [{"supplier_name": "S", "match_type": "exact", "price_raw": 60,
                                "currency": "MAD", "tax_basis": "TTC", "source_url": "https://s.ma/a"}],
                    "grounding_urls": {"https://s.ma/a"}}

        res = await pr.run_and_store_price_research(
            session, tenant_id=TENANT_A, portal_id=1, query_ref="ref1", search_caller=caller
        )
        assert res["saved_count"] == 1 and res["items"][0]["price_ht_normalized"] == 50.0
        assert (await pr.list_price_evidence(session, tenant_id=TENANT_A, portal_id=1))["count"] == 1
        assert (await pr.list_price_evidence(session, tenant_id=TENANT_B, portal_id=1))["count"] == 0
    finally:
        engine.dispose()


def _ctx(session):
    return ToolContext(tenant_id=TENANT_A, user_id=None, role="admin", allowed_profiles=[],
                       active_profile_slug=None, portal_id=1, lot_num=None, session=session)


@pytest.mark.asyncio
async def test_tool_disabled_and_cache_hit(monkeypatch):
    import src.engine.ai_runner as runner

    async def _cfg(_s):
        return {"price_research_enabled": False}

    monkeypatch.setattr(runner, "load_ai_runtime_config", _cfg)
    engine, session = _session()
    try:
        args = PriceResearchToolArgs(portal_id=1, query_ref="ref1")
        res = await _tool_research_product_price(_ctx(session), args)
        assert res["available"] is False and res["reason"] == "price_research_disabled"

        async def caller(**kw):
            return {"offers": [{"supplier_name": "S", "match_type": "exact", "price_raw": 10,
                                "currency": "MAD", "tax_basis": "HT"}], "grounding_urls": set()}

        await pr.run_and_store_price_research(
            session, tenant_id=TENANT_A, portal_id=1, query_ref="ref1", search_caller=caller
        )
        res2 = await _tool_research_product_price(_ctx(session), args)
        assert res2["cache_hit"] is True and len(res2["items"]) == 1
    finally:
        engine.dispose()


def test_internal_xlsx_includes_sources_prix_and_devis_stays_clean():
    import io
    from types import SimpleNamespace
    from openpyxl import load_workbook
    from src.engine.doc_generator import generate_devis_xlsx, generate_internal_pricing_xlsx

    tender = SimpleNamespace(portal_id=433839, reference="057/2026", title="Écran 75", source_type="bdc")
    prep = {"sourcing_items": [{"item_order": 1, "designation": "Écran", "unit": "U", "quantity": 1, "buy_price_ht": 1000, "margin_pct": 25, "tva_rate": 20}]}
    company = {"raison_social": "Acme SARL"}
    evidence = [{
        "line_order": 1,
        "query_ref": "Hikvision DS-D5B75RB/FP",
        "supplier_name": "Distributeur Maroc",
        "match_type": "exact",
        "price_raw": 1200.0,
        "currency": "MAD",
        "tax_basis": "TTC",
        "price_ht_normalized": 1000.0,
        "availability": "in_stock",
        "verification_status": "GROUNDED_WEB",
        "is_selected": True,
        "source_url": "https://dist.ma/screen",
        "checked_at": "2026-12-20T12:00:00+00:00",
    }]
    internal_wb = load_workbook(io.BytesIO(generate_internal_pricing_xlsx(tender, prep, company, price_evidence=evidence)))
    assert "Sources Prix" in internal_wb.sheetnames
    ws = internal_wb["Sources Prix"]
    assert ws.cell(row=4, column=3).value == "Distributeur Maroc"
    assert ws.cell(row=4, column=8).value == 1000.0
    assert ws.cell(row=4, column=12).value == "https://dist.ma/screen"

    devis_wb = load_workbook(io.BytesIO(generate_devis_xlsx(tender, prep, company)))
    assert "Sources Prix" not in devis_wb.sheetnames


def test_price_research_candidate_models_and_503_error_mapping(monkeypatch):
    """Verifies candidate model fallback order, clean 503 mapping on upstream transient faults, and UI wiring."""
    from fastapi.testclient import TestClient
    from src.api.auth import User, get_current_user
    from src.database.session import get_db_session

    cands = pr._build_price_research_candidate_models("gemini-3.5-flash-lite", "gemini-2.5-flash-lite")
    assert cands == ["gemini-3.5-flash-lite", "gemini-2.5-flash-lite", "gemini-2.5-flash"]

    import src.api.routes.price_evidence as pe_route

    async def _cfg(_s):
        return {"price_research_enabled": True, "price_research_model": "gemini-2.5-flash", "fallback_model": "gemini-2.5-flash-lite"}

    async def _boom(*args, **kwargs):
        raise TimeoutError("Délai dépassé (25s) lors de la recherche Google Search (gemini-2.5-flash).")

    monkeypatch.setattr(pe_route, "load_ai_runtime_config", _cfg)
    monkeypatch.setattr(pe_route, "run_and_store_price_research", _boom)

    async def _fake_db():
        yield object()

    def _fake_user():
        return User(
            id="u-pe-1",
            username="analyst@test.ma",
            email="analyst@test.ma",
            full_name="Analyst",
            title="Ingénieur",
            role="analyst",
            avatar_color="#10b981",
            permissions=["*"],
            tenant_id=str(TENANT_A),
        )

    app.dependency_overrides[get_db_session] = _fake_db
    app.dependency_overrides[get_current_user] = _fake_user
    try:
        client = TestClient(app)
        res = client.post("/api/tenders/435206/price-evidence/research", json={"query_ref": "Switch 24 ports"})
        assert res.status_code == 503
        body = res.json()
        assert "saturé" in body["detail"].lower() or "indisponible" in body["detail"].lower()
    finally:
        app.dependency_overrides.clear()

    oa_js = Path("src/api/static/js/pages/offer_analysis.js").read_text(encoding="utf-8")
    oa_html = Path("src/api/templates/pages/offer_analysis.html").read_text(encoding="utf-8")
    assert "researchError" in oa_js and "researchError" in oa_html
    assert "if (this.researchingPrices) return;" in oa_js
