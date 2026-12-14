from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from src.api.auth import User, get_current_user
from src.api.main import app
from src.database.session import get_db_session
from src.engine.competitor_radar import AO_PLACEHOLDER_WINNER, summarize_amount_statuses
from src.engine.data_trust import build_data_trust_summary, classify_winner_identity
from src.engine.pdf_radar import build_radar_entity_pdf_bytes


def test_e2e_eight_case_reconciliation_fixture():
    """
    Deterministic reconciliation across 8 edge cases:
    1. Priced BDC
    2. Unpriced BDC
    3. Priced AO with estimation
    4. Estimated-only AO (must never inflate published totals)
    5. Unpriced AO without estimation
    6. Placeholder winner AO (excluded from leaderboard, counted in market totals)
    7. Winner spelling/spacing variants
    8. BDC > 500k MAD signal
    """
    records = [
        {"source_type": "bdc", "amount_ttc": 150000.0, "amount_status": "published", "estimation_mad": None, "winner_name": "STE ALPHA SARL"},
        {"source_type": "bdc", "amount_ttc": 0.0, "amount_status": "unpublished", "estimation_mad": None, "winner_name": "STE  ALPHA SARL."},
        {"source_type": "ao", "amount_ttc": 1200000.0, "amount_status": "published", "estimation_mad": 1400000.0, "winner_name": "OMNIDATA SA"},
        {"source_type": "ao", "amount_ttc": 950000.0, "amount_status": "estimated", "estimation_mad": 950000.0, "winner_name": "DISWAY"},
        {"source_type": "ao", "amount_ttc": 0.0, "amount_status": "unpublished", "estimation_mad": None, "winner_name": "INWI"},
        {"source_type": "ao", "amount_ttc": 0.0, "amount_status": "unpublished", "estimation_mad": 500000.0, "winner_name": AO_PLACEHOLDER_WINNER},
        {"source_type": "bdc", "amount_ttc": 80000.0, "amount_status": "published", "estimation_mad": None, "winner_name": "STE ALPHA SARL"},
        {"source_type": "bdc", "amount_ttc": 650000.0, "amount_status": "published", "estimation_mad": None, "winner_name": "OVERCAP SARL"},
    ]

    amt_summary = summarize_amount_statuses(records)
    assert amt_summary["published_amount_count"] == 4
    assert amt_summary["estimated_amount_count"] == 2
    assert amt_summary["unpublished_amount_count"] == 2
    assert amt_summary["unknown_amount_count"] == 0
    # Published total = 150k + 1200k + 80k + 650k = 2,080,000 MAD (950k estimate excluded)
    assert amt_summary["total_mad"] == 2080000.0
    assert amt_summary["avg_mad"] == 520000.0
    # Estimation total = 1,400k + 950k + 500k = 2,850,000 MAD
    assert amt_summary["estimated_total_mad"] == 2850000.0

    # Placeholder excluded from leaderboard while real variants merge to same canonical key
    alpha_1 = classify_winner_identity(records[0]["winner_name"])
    alpha_2 = classify_winner_identity(records[1]["winner_name"])
    assert alpha_1["eligible_for_leaderboard"] is True
    assert alpha_1["canonical_key"] == alpha_2["canonical_key"]
    placeholder = classify_winner_identity(AO_PLACEHOLDER_WINNER)
    assert placeholder["eligible_for_leaderboard"] is False

    # Pure summary builder reconciles record count & priced share
    summary = build_data_trust_summary(
        [
            {
                **r,
                "amount_ttc": None if r["amount_status"] == "estimated" else r["amount_ttc"],
                "published_at": datetime(2026, 12, 10, tzinfo=timezone.utc),
            }
            for r in records
        ],
        source_type="all",
        date_basis="award",
        now_utc=datetime(2026, 12, 11, tzinfo=timezone.utc),
    )
    assert summary["coverage"]["total_count"] == 8
    assert summary["coverage"]["published_amount_count"] == 4
    assert summary["coverage"]["estimated_amount_count"] == 2


def test_e2e_api_data_trust_ui_and_pdf_share_markers():
    app.dependency_overrides[get_current_user] = lambda: User(
        id="u-e2e", email="analyst@bergag.ma", full_name="Analyst",
        title="BS", role="analyst", avatar_color="#6366f1", permissions=["view:radar"], is_active=True,
    )
    base_row = MagicMock(
        total=50, not_enriched=0, unclassified=5, stale=0, priced=40, named=48,
        low_confidence=2, raw_winners=22, canonical_winners=20, bdc_over_cap=1,
        missing_required=0, negative_amounts=0, estimated_only=2, future_dated=0,
        classification_conflict=0, distinct_refs=49,
    )
    sess = AsyncMock()
    sess.execute.side_effect = [
        MagicMock(first=MagicMock(return_value=base_row)),
        MagicMock(all=MagicMock(return_value=[("Divers", 5)])),
    ]
    app.dependency_overrides[get_db_session] = lambda: sess
    try:
        client = TestClient(app)
        dq_resp = client.get("/api/analytics/data-quality?source_type=bdc")
        assert dq_resp.status_code == 200
        body = dq_resp.json()
        assert "data_trust" in body
        assert body["data_trust"]["endpoint"] == "/api/analytics/data-quality"
        assert body["data_trust"]["date_basis"] == "award"
        assert body["data_trust"]["coverage"]["total_records"] == 50
        assert "findings" in body

        radar_html = client.get("/radar").text
        assert "Comment est-ce calculé ?" in radar_html
        assert "/static/js/pages/radar.js?v=" in radar_html
        assert "formatTrustScopeLabel()" in radar_html

        from pathlib import Path
        share_html = Path("src/api/templates/pages/radar_share_view.html").read_text(encoding="utf-8")
        assert "Base dates : Attribution" in share_html
        assert "Estimations MO séparées" in share_html
    finally:
        app.dependency_overrides.clear()

    pdf_bytes = build_radar_entity_pdf_bytes(
        entity_type="buyer",
        entity_name="MINISTERE TEST",
        profile_data={
            "source_type": "ao",
            "total_recorded_wins": 4,
            "priced_count": 1,
            "estimated_total_mad": 1200000.0,
            "data_trust": {
                "date_basis": "award",
                "data_as_of": "2026-12-14T12:00:00Z",
                "coverage": {"published_amount_count": 1, "total_records": 4, "estimated_total_mad": 1200000.0},
            },
            "summary_kpis": {"total_contracts": 4, "priced_count": 1, "total_volume_mad": 500000.0, "avg_ticket_mad": 500000.0, "unique_winners_count": 2},
        },
        year=2026,
    )
    assert pdf_bytes.startswith(b"%PDF")


@pytest.mark.asyncio
async def test_scoped_radar_cache_invalidation_preserves_non_radar_keys(monkeypatch):
    from src.core import redis_bus

    stored_keys = [
        "bergag:radar:comp:v3:15:0",
        "bergag:radar:data-quality:v3:bdc",
        "bergag:job:abc-123",
        "bergag:ao_audit_cache",
    ]
    deleted_calls = []

    class FakeRedis:
        async def scan_iter(self, match=None, count=200):
            prefix = (match or "").rstrip("*")
            for k in stored_keys:
                if k.startswith(prefix):
                    yield k

        async def delete(self, *keys):
            deleted_calls.extend(keys)
            return len(keys)

        async def aclose(self):
            return None

    async def _fake_client():
        return FakeRedis()

    monkeypatch.setattr(redis_bus, "get_redis_client", _fake_client)
    deleted_count = await redis_bus.invalidate_radar_caches()
    assert deleted_count == 2
    assert set(deleted_calls) == {"bergag:radar:comp:v3:15:0", "bergag:radar:data-quality:v3:bdc"}
    assert "bergag:job:abc-123" not in deleted_calls
    assert "bergag:ao_audit_cache" not in deleted_calls
