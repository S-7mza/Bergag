from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
import pytest

from src.api.auth import create_session_token
from src.api.main import app
from src.ingestion.ao.pipeline import AoIngestionPipeline, ao_ingestion_manager
from src.ingestion.ao.service import AoIngestionService
from src.models.tender import Buyer, Tender


@pytest.mark.asyncio
async def test_upsert_ao_missing_deadline_future_and_reactivates_withdrawn():
    now = datetime.now(timezone.utc)
    future_dl = now + timedelta(days=15)
    buyer = MagicMock(spec=Buyer, id="buyer-uuid-1", slug="commune-test", official_name="Commune Test")

    # 1) Create path with missing deadline_at=None -> must default to ~now+15d, NOT now_utc
    mock_session_create = AsyncMock()
    added_objs = []
    mock_session_create.add = MagicMock(side_effect=added_objs.append)

    buyer_res = MagicMock()
    buyer_res.scalar_one_or_none.return_value = buyer
    no_tender_res = MagicMock()
    no_tender_res.scalar_one_or_none.return_value = None
    empty_li_res = MagicMock()
    empty_li_res.scalars.return_value.all.return_value = []
    no_det_res = MagicMock()
    no_det_res.scalar_one_or_none.return_value = None
    mock_session_create.execute.side_effect = [buyer_res, no_tender_res, empty_li_res, no_det_res]

    with patch("src.ingestion.ao.service.save_ao_extra_cache"):
        svc_create = AoIngestionService(mock_session_create)
        created = await svc_create.upsert_ao(
            {
                "portal_id": 990001,
                "title": "Test AO sans date limite",
                "buyer_name": "Commune Test",
                "deadline_at": None,
            },
            batch_id="AO-TEST-1",
        )
    assert created.status == "active"
    assert created.deadline_at > now + timedelta(days=10)

    # 2) Update path: existing Tender stuck in 'withdrawn' with future deadline & missing incoming status/deadline
    existing_tender = SimpleNamespace(
        portal_id=990001,
        reference="AO-990001",
        title="Test AO sans date limite",
        deadline_at=future_dl,
        published_at=now - timedelta(days=2),
        published_at_verified=True,
        status="withdrawn",
        missing_scan_strikes=2,
        attachment_url=None,
        attachment_available=False,
        last_seen_on_portal_at=now - timedelta(days=1),
    )
    mock_session_upd = AsyncMock()
    mock_session_upd.add = MagicMock()
    buyer_res2 = MagicMock()
    buyer_res2.scalar_one_or_none.return_value = buyer
    existing_res = MagicMock()
    existing_res.scalar_one_or_none.return_value = existing_tender
    empty_li_res2 = MagicMock()
    empty_li_res2.scalars.return_value.all.return_value = []
    no_det_res2 = MagicMock()
    no_det_res2.scalar_one_or_none.return_value = None
    mock_session_upd.execute.side_effect = [buyer_res2, existing_res, empty_li_res2, no_det_res2]

    with patch("src.ingestion.ao.service.IngestionCoordinator.record_tender_changes", new=AsyncMock()), \
         patch("src.ingestion.ao.service.save_ao_extra_cache"):
        svc_upd = AoIngestionService(mock_session_upd)
        reup = await svc_upd.upsert_ao(
            {
                "portal_id": 990001,
                "title": "Test AO sans date limite",
                "buyer_name": "Commune Test",
                "deadline_at": None,
                "status": None,
            },
            batch_id="AO-TEST-2",
        )
    assert reup.status == "active"
    assert reup.missing_scan_strikes == 0
    assert reup.deadline_at == future_dl


def test_deadlines_materially_differ_ignores_tz_and_sub_hour_noise():
    naive = datetime(2026, 12, 20, 10, 0, 0)
    aware_same = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
    aware_1h = datetime(2026, 12, 20, 11, 0, 0, tzinfo=timezone.utc)
    aware_prorogated = datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)

    assert AoIngestionPipeline._deadlines_materially_differ(naive, aware_same) is False
    assert AoIngestionPipeline._deadlines_materially_differ(naive, aware_1h) is False
    assert AoIngestionPipeline._deadlines_materially_differ(naive, aware_prorogated) is True


@pytest.mark.asyncio
async def test_heal_and_diagnose_ao_status_recovers_withdrawn_and_fallback_deadlines():
    now = datetime.now(timezone.utc)
    yesterday = now - timedelta(days=1)

    t1001 = SimpleNamespace(portal_id=1001, status="withdrawn", deadline_at=now + timedelta(days=12), last_seen_on_portal_at=yesterday, missing_scan_strikes=2)
    t1002 = SimpleNamespace(portal_id=1002, status="active", deadline_at=yesterday, last_seen_on_portal_at=yesterday, missing_scan_strikes=0)
    t1003 = SimpleNamespace(portal_id=1003, status="awarded", deadline_at=now + timedelta(days=5), last_seen_on_portal_at=None, missing_scan_strikes=0)
    t1004 = SimpleNamespace(portal_id=1004, status="active", deadline_at=now - timedelta(days=30), last_seen_on_portal_at=now - timedelta(days=40), missing_scan_strikes=0)

    def _current_rows():
        return [
            (t.portal_id, t.status, t.deadline_at, t.last_seen_on_portal_at)
            for t in (t1001, t1002, t1003, t1004)
        ]

    class _FakeSession:
        def __init__(self):
            self._call = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, stmt):
            self._call += 1
            res = MagicMock()
            if self._call == 1:
                res.scalars.return_value.all.return_value = [1003]
            elif self._call == 2:
                res.all.return_value = _current_rows()
            elif self._call == 3:
                res.scalars.return_value.all.return_value = [t1001, t1002]
            else:
                res.all.return_value = _current_rows()
            return res

        async def commit(self):
            return None

    with patch("src.ingestion.ao.pipeline.async_session_factory", side_effect=lambda: _FakeSession()), \
         patch.object(AoIngestionPipeline, "_invalidate_audit_cache", new=AsyncMock()) as mock_inv:
        diag = await ao_ingestion_manager.heal_and_diagnose_ao_status(apply_heal=False)
        assert diag["db_active_ao_before"] == 0
        assert diag["healable_now"] == 2
        mock_inv.assert_not_awaited()

        healed = await ao_ingestion_manager.heal_and_diagnose_ao_status(apply_heal=True)
        assert healed["healed_withdrawn"] == 1
        assert healed["healed_fallback_deadlines"] == 1
        assert healed["total_healed"] == 2
        assert healed["db_active_ao_before"] == 0
        assert healed["db_active_ao_after"] == 2
        assert t1001.status == "active"
        assert t1001.missing_scan_strikes == 0
        assert t1002.deadline_at > now + timedelta(days=10)
        assert healed["breakdown_after"]["awarded"] == 1
        assert healed["breakdown_after"]["active_expired"] == 1
        mock_inv.assert_awaited_once()


def test_ao_heal_endpoint_and_audit_response_shape():
    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    headers = {"Authorization": f"Bearer {token}"}

    mock_heal = {
        "success": True,
        "applied": True,
        "healed_withdrawn": 300,
        "healed_fallback_deadlines": 422,
        "total_healed": 722,
        "healable_now": 0,
        "db_active_ao_before": 500,
        "db_active_ao_after": 1222,
        "breakdown_before": {"active_unexpired": 500, "withdrawn": 300, "active_expired": 422},
        "breakdown_after": {"active_unexpired": 1222, "withdrawn": 0, "active_expired": 0},
    }
    with patch("src.ingestion.ao.pipeline.ao_ingestion_manager.heal_and_diagnose_ao_status", new=AsyncMock(return_value=mock_heal)):
        res = client.post("/api/admin/ao/heal-active", headers=headers)
        assert res.status_code == 200
        body = res.json()
        assert body["total_healed"] == 722
        assert body["db_active_ao_after"] == 1222

    with patch("src.ingestion.ao.pipeline.ao_ingestion_manager.heal_and_diagnose_ao_status", new=AsyncMock(return_value=mock_heal)), \
         patch("src.core.redis_bus.get_cached_json", new=AsyncMock(return_value={"ts": 9999999999.0, "portal_total_active": 1222})), \
         patch("src.api.routes.batches._AO_AUDIT_CACHE", {"ts": 9999999999.0, "portal_total_active": 1222}):
        res_audit = client.get("/api/admin/ao/audit?force=false", headers=headers)
        assert res_audit.status_code == 200
        a_body = res_audit.json()
        assert "db_status_breakdown" in a_body
        assert "healable_now" in a_body


def test_live_progress_and_ao_status_ignore_missing_batch_id_and_stale_state():
    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    headers = {"Authorization": f"Bearer {token}"}

    stale_ts = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()

    async def _fake_live(dom: str):
        if dom == "ao":
            # Missing batch_id -> must be ignored (prevents "terminé (undefined)" & "BATCH-AO")
            return {"status": "in_progress", "phase": "running", "progress_pct": 5}
        if dom == "bdc":
            # Stale (>5 min) -> must be ignored
            return {"batch_id": "BATCH-OLD", "status": "in_progress", "updated_at": stale_ts}
        return None

    with patch("src.core.redis_bus.get_live_ingestion_state", side_effect=_fake_live):
        res_lp = client.get("/api/admin/ingestion/live-progress", headers=headers)
        assert res_lp.status_code == 200
        lp = res_lp.json()
        assert lp["has_active"] is False
        assert lp["primary"] is None

        res_ao = client.get("/api/admin/ao/status", headers=headers)
        assert res_ao.status_code == 200
        ao_st = res_ao.json()
        assert ao_st["is_running"] is False


def test_classify_ao_ingest_reason_marks_missing_and_excludes_existing_and_duplicates():
    now = datetime.now(timezone.utc)
    existing_statuses = {
        100002: "withdrawn",
        100003: "active",
        100004: "active",
    }
    existing_deadlines = {
        100002: now + timedelta(days=10),
        100003: now + timedelta(days=10),
        100004: now + timedelta(days=10),
    }
    has_detail_ids = {100004}
    batch_ingested_ids = {100009}

    # 1. Brand new missing AO -> marks & counts as missing (+1)
    r1, c1 = AoIngestionPipeline._classify_ao_ingest_reason(
        pid=100001,
        card={"portal_id": 100001, "deadline_at": now + timedelta(days=5)},
        existing_statuses=existing_statuses,
        existing_deadlines=existing_deadlines,
        has_detail_ids=has_detail_ids,
        batch_ingested_ids=batch_ingested_ids,
    )
    assert (r1, c1) == ("new_missing", True)

    # 2. Already ingested earlier in this same batch -> excluded from count
    r2, c2 = AoIngestionPipeline._classify_ao_ingest_reason(
        pid=100009,
        card={"portal_id": 100009, "deadline_at": now + timedelta(days=5)},
        existing_statuses=existing_statuses,
        existing_deadlines=existing_deadlines,
        has_detail_ids=has_detail_ids,
        batch_ingested_ids=batch_ingested_ids,
    )
    assert (r2, c2) == ("already_ingested_in_batch", False)

    # 3. Withdrawn in DB -> reactivated with clear reason, excluded from new-missing count
    r3, c3 = AoIngestionPipeline._classify_ao_ingest_reason(
        pid=100002,
        card={"portal_id": 100002, "deadline_at": now + timedelta(days=10)},
        existing_statuses=existing_statuses,
        existing_deadlines=existing_deadlines,
        has_detail_ids=has_detail_ids,
        batch_ingested_ids=batch_ingested_ids,
    )
    assert (r3, c3) == ("reactivated_from_withdrawn", False)

    # 4. Active in DB without AoDetail -> tagged missing_detail, excluded from new-missing count
    r4, c4 = AoIngestionPipeline._classify_ao_ingest_reason(
        pid=100003,
        card={"portal_id": 100003, "deadline_at": now + timedelta(days=10)},
        existing_statuses=existing_statuses,
        existing_deadlines=existing_deadlines,
        has_detail_ids=has_detail_ids,
        batch_ingested_ids=batch_ingested_ids,
    )
    assert (r4, c4) == ("missing_detail", False)

    # 5. Active in DB with amended deadline (+5d) -> tagged deadline_amended, excluded from count
    r5, c5 = AoIngestionPipeline._classify_ao_ingest_reason(
        pid=100004,
        card={"portal_id": 100004, "deadline_at": now + timedelta(days=15)},
        existing_statuses=existing_statuses,
        existing_deadlines=existing_deadlines,
        has_detail_ids=has_detail_ids,
        batch_ingested_ids=batch_ingested_ids,
    )
    assert (r5, c5) == ("deadline_amended", False)


@pytest.mark.asyncio
async def test_probe_and_bisect_windows_emits_on_probe_telemetry():
    from datetime import date
    from src.ingestion.window_reconciler import probe_and_bisect_windows

    events = []

    async def _probe(s, e):
        return (10, [101, 102])

    async def _db(s, e):
        return 8

    rep = await probe_and_bisect_windows(
        [(date(2026, 12, 8), date(2026, 12, 15))],
        None,
        _db,
        leaf_threshold=150,
        probe_portal_with_ids=_probe,
        on_probe=events.append,
    )
    assert len(rep["incomplete_windows"]) == 1
    assert any(ev.get("phase") == "probing" for ev in events)
    assert any(ev.get("phase") == "probed" and ev.get("portal_count") == 10 for ev in events)


def test_live_progress_normalizes_ao_count_and_verifies_last_batch_id():
    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    headers = {"Authorization": f"Bearer {token}"}
    fresh_ts = datetime.now(timezone.utc).isoformat()

    # 1) Live AO snapshot in Redis with `ingested=14` but missing `tenders_ingested`
    async def _fake_live_running(dom: str):
        if dom == "ao":
            return {
                "batch_id": "AO-2026-LIVE-1",
                "status": "in_progress",
                "ingested": 14,
                "updated_at": fresh_ts,
            }
        return None

    with patch("src.core.redis_bus.get_live_ingestion_state", side_effect=_fake_live_running):
        res = client.get("/api/admin/ingestion/live-progress", headers=headers)
        assert res.status_code == 200
        body = res.json()
        assert body["has_active"] is True
        assert body["primary"]["tenders_ingested"] == 14

    # 2) Redis empty while `last_batch_id` is passed -> must return authoritative DB resolution
    fake_batch_row = SimpleNamespace(
        batch_id="AO-2026-LIVE-1",
        domain="ao",
        status="in_progress",
        tenders_ingested=14,
        errors_count=0,
        reconciliation_summary={"missing_ao_ids_count": 14, "excluded_existing_count": 3},
    )

    class _FakeSess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, stmt):
            res = MagicMock()
            s = str(stmt).lower()
            res.scalar_one_or_none.return_value = fake_batch_row if "ingestion_batches" in s else None
            return res

        async def commit(self):
            return None

        async def rollback(self):
            return None

    with patch("src.core.redis_bus.get_live_ingestion_state", new=AsyncMock(return_value=None)), \
         patch("src.database.session.async_session_factory", side_effect=lambda: _FakeSess()):
        res2 = client.get("/api/admin/ingestion/live-progress?last_batch_id=AO-2026-LIVE-1", headers=headers)
        assert res2.status_code == 200
        b2 = res2.json()
        assert b2["has_active"] is False
        assert b2["last_batch_resolution"]["status"] == "in_progress"
        assert b2["last_batch_resolution"]["tenders_ingested"] == 14


@pytest.mark.asyncio
async def test_same_day_ao_active_cutoff_reopens_closed_same_day_ao_and_keeps_yesterday_expired():
    from src.ingestion.coordinator import ao_active_cutoff_utc

    day_start = ao_active_cutoff_utc()
    same_day_morning = day_start + timedelta(hours=2)
    yesterday = day_start - timedelta(days=1)

    t_same_day = SimpleNamespace(
        portal_id=2001,
        status="closed",
        deadline_at=same_day_morning,
        last_seen_on_portal_at=day_start + timedelta(minutes=10),
        missing_scan_strikes=0,
    )
    t_yesterday = SimpleNamespace(
        portal_id=2002,
        status="closed",
        deadline_at=yesterday,
        last_seen_on_portal_at=yesterday - timedelta(days=2),
        missing_scan_strikes=0,
    )

    def _rows():
        return [
            (t.portal_id, t.status, t.deadline_at, t.last_seen_on_portal_at)
            for t in (t_same_day, t_yesterday)
        ]

    class _FakeSession:
        def __init__(self):
            self._call = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, stmt):
            self._call += 1
            res = MagicMock()
            if self._call == 1:
                res.scalars.return_value.all.return_value = []
            elif self._call == 2:
                res.all.return_value = _rows()
            elif self._call == 3:
                res.scalars.return_value.all.return_value = [t_same_day]
            else:
                res.all.return_value = _rows()
            return res

        async def commit(self):
            return None

    with patch("src.ingestion.ao.pipeline.async_session_factory", side_effect=lambda: _FakeSession()), \
         patch.object(AoIngestionPipeline, "_invalidate_audit_cache", new=AsyncMock()):
        res = await ao_ingestion_manager.heal_and_diagnose_ao_status(apply_heal=True)
        assert res["total_healed"] == 1
        assert t_same_day.status == "active"
        assert t_yesterday.status == "closed"
        assert res["db_active_ao_after"] == 1
        assert res["breakdown_after"]["closed"] == 1


@pytest.mark.asyncio
async def test_awards_tgr_audit_endpoint_reports_coverage_and_missing_samples():
    from src.api.routes import awards_ingestion as aw_route

    client = TestClient(app)
    token = create_session_token("admin@bergag.ma", "admin")
    headers = {"Authorization": f"Bearer {token}"}

    # Fake DB session returning: total_awards=1050, ao_awards=50 => db_bdc_awards=1000,
    # and page-1 matched portal_id=[501], reference=["REF-501"]
    class _FakeAwSess:
        async def execute(self, stmt):
            res = MagicMock()
            s = str(stmt)
            if "count(" in s.lower() and "compound_ref_key" in s:
                res.scalar.return_value = 50
            elif "count(" in s.lower():
                res.scalar.return_value = 1050
            elif "awards.tender_id" in s:
                res.scalars.return_value.all.return_value = [501]
            elif "awards.reference" in s:
                res.scalars.return_value.all.return_value = ["REF-501"]
            else:
                res.scalar.return_value = 0
                res.scalars.return_value.all.return_value = []
            return res

    app.dependency_overrides[aw_route.get_db_session] = lambda: _FakeAwSess()
    p1_cards = [
        {"portal_id": 501, "reference": "REF-501", "winner_name": "STE A", "award_date": "2026-12-08"},
        {"portal_id": 502, "reference": "REF-502", "winner_name": "STE B", "award_date": "2026-12-08"},
    ]
    try:
        with patch("src.core.redis_bus.get_cached_json", new=AsyncMock(return_value=None)), \
             patch("src.core.redis_bus.set_cached_json", new=AsyncMock()), \
             patch("src.scraper.results_spider.ResultsSpider.fetch_results", new=AsyncMock(return_value=(None, p1_cards, 1200))), \
             patch("src.scraper.client.PortalHttpClient.close", new=AsyncMock()):
            resp = client.get("/api/admin/ingestion/awards/audit?force=true", headers=headers)
            assert resp.status_code == 200
            data = resp.json()
            assert data["db_bdc_awards"] == 1000
            assert data["tgr_total_bdc_awards"] == 1200
            assert data["missing_bdc_awards"] == 200
            assert data["coverage_pct"] == 83.3
            assert data["page1_total"] == 2
            assert data["page1_matched"] == 1
            assert data["page1_missing_count"] == 1
            assert data["page1_missing_samples"][0]["reference"] == "REF-502"
            assert data["pages_needed"] >= 5
    finally:
        app.dependency_overrides.pop(aw_route.get_db_session, None)




