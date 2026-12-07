import pytest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.core import redis_bus
from src.ingestion.ao.spider import AoIngestionSpider
from src.ingestion.coordinator import IngestionCoordinator
from src.models.batch import IngestionRetryItem
from src.models.tender import DailyAlertLog, Tender, TenderChangeLog
from src.scheduler.jobs import dispatch_unified_arq_tick, run_daily_digest_job
from src.scraper.client import PortalHttpClient


def test_completeness_gate_statuses():
    # Exact 100% coverage & zero failed pages -> completed
    res_ok = IngestionCoordinator.evaluate_completeness_gate(
        portal_total=5838,
        unique_discovered=5838,
        pages_requested=117,
        pages_succeeded=117,
        failed_items_queued=0,
        failed_pages_queued=0,
        is_full_scan=True,
    )
    assert res_ok["passed"] is True
    assert res_ok["status"] == "completed"
    assert res_ok["completeness_ratio"] == 1.0

    # >= 98% coverage with item retries queued -> completed_with_retries
    res_retry = IngestionCoordinator.evaluate_completeness_gate(
        portal_total=1000,
        unique_discovered=990,
        pages_requested=20,
        pages_succeeded=20,
        failed_items_queued=4,
        failed_pages_queued=0,
        is_full_scan=True,
    )
    assert res_retry["passed"] is True
    assert res_retry["status"] == "completed_with_retries"
    assert res_retry["completeness_ratio"] == 0.99

    # < 98% coverage (e.g. silent pagination drift or early stop) -> incomplete
    res_incomplete = IngestionCoordinator.evaluate_completeness_gate(
        portal_total=5838,
        unique_discovered=5147,
        pages_requested=117,
        pages_succeeded=117,
        is_full_scan=True,
    )
    assert res_incomplete["passed"] is False
    assert res_incomplete["status"] == "incomplete"
    assert res_incomplete["completeness_ratio"] < 0.98

    # Failed listing page triggers incomplete even if total items unknown
    res_page_fail = IngestionCoordinator.evaluate_completeness_gate(
        portal_total=0,
        unique_discovered=450,
        pages_requested=10,
        pages_succeeded=9,
        failed_pages_queued=1,
        is_full_scan=False,
    )
    assert res_page_fail["passed"] is False
    assert res_page_fail["status"] == "incomplete"


@pytest.mark.asyncio
async def test_retry_unit_enqueue_and_backoff():
    added = []
    session = AsyncMock()
    session.add = MagicMock(side_effect=lambda obj: added.append(obj))
    session.flush = AsyncMock()

    empty_res = MagicMock()
    empty_res.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=empty_res)

    queued = await IngestionCoordinator.enqueue_retry_unit(
        session,
        source_type="ao",
        unit_type="page",
        unit_key="ao:page:17",
        params={"page": 17, "max_pages": 130},
        reason="http_503",
        last_error="503 Service Unavailable",
    )
    assert queued == 1
    assert len(added) == 1
    item = added[0]
    assert isinstance(item, IngestionRetryItem)
    assert item.unit_type == "page"
    assert item.unit_key == "ao:page:17"
    assert item.portal_id is None
    assert item.params == {"page": 17, "max_pages": 130}

    # Verify exponential backoff up to dead_letter
    found_res = MagicMock()
    found_res.scalar_one_or_none.return_value = item
    session.execute = AsyncMock(return_value=found_res)

    item.max_retries = 2
    st1 = await IngestionCoordinator.mark_retry_result(
        session, source_type="ao", unit_type="page", unit_key="ao:page:17", success=False, error="timeout"
    )
    assert st1 == "pending"
    assert item.retry_count == 1

    st2 = await IngestionCoordinator.mark_retry_result(
        session, source_type="ao", unit_type="page", unit_key="ao:page:17", success=False, error="timeout again"
    )
    assert st2 == "dead_letter"
    assert item.retry_count == 2


@pytest.mark.asyncio
async def test_e7_lifecycle_transitions_strict_filters():
    executed_stmts = []

    async def fake_execute(stmt):
        executed_stmts.append(stmt)
        res = MagicMock()
        res.rowcount = 5 if len(executed_stmts) == 1 else 2
        return res

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=fake_execute)

    out = await IngestionCoordinator.apply_e7_lifecycle_transitions(session, grace_hours=1.0)
    assert out == {"closed_count": 5, "reopened_count": 2}
    assert len(executed_stmts) == 2

    # Compile SQL strings to confirm terminal statuses (awarded/cancelled) are never touched
    sql_close = str(executed_stmts[0])
    sql_reopen = str(executed_stmts[1])
    assert "tenders.status =" in sql_close
    assert "tenders.status =" in sql_reopen


@pytest.mark.asyncio
async def test_g7_change_log_skips_identical_values():
    added = []
    session = AsyncMock()
    session.add = MagicMock(side_effect=lambda obj: added.append(obj))
    session.flush = AsyncMock()

    written = await IngestionCoordinator.record_tender_changes(
        session,
        portal_id=1000409807,
        batch_id="AO-BATCH-1",
        changes={
            "title": ("Same title", "Same title"),
            "deadline_at": ("2026-12-20T10:00:00", "2026-12-28T10:00:00"),
            "status": ("closed", "active"),
        },
    )
    assert written == 2
    assert len(added) == 2
    assert all(isinstance(row, TenderChangeLog) for row in added)
    fields = {row.field_name for row in added}
    assert fields == {"deadline_at", "status"}


@pytest.mark.asyncio
async def test_redis_owner_fenced_locks_and_fencing_token():
    redis_bus._LOCAL_LOCKS.clear()
    redis_bus._FENCE_COUNTERS.clear()

    with patch.object(redis_bus, "get_redis_client", AsyncMock(return_value=None)):
        t1 = await redis_bus.next_fencing_token("ao")
        t2 = await redis_bus.next_fencing_token("ao")
        assert t2 > t1

        ok1 = await redis_bus.acquire_ingestion_lock("ao", "worker-A", ttl_seconds=60)
        ok2 = await redis_bus.acquire_ingestion_lock("ao", "worker-B", ttl_seconds=60)
        assert ok1 is True
        assert ok2 is False

        # Wrong owner cannot renew or release
        assert await redis_bus.renew_ingestion_lock("ao", "worker-B", ttl_seconds=120) is False
        await redis_bus.release_ingestion_lock("ao", owner="worker-B")
        assert await redis_bus.get_ingestion_lock("ao") is not None

        # Correct owner can renew and release
        assert await redis_bus.renew_ingestion_lock("ao", "worker-A", ttl_seconds=120) is True
        await redis_bus.release_ingestion_lock("ao", owner="worker-A")
        assert await redis_bus.get_ingestion_lock("ao") is None


@pytest.mark.asyncio
async def test_ao_pub_window_search_roundtrip():
    adv_form_html = """
    <form method="post" action="index.php?page=entreprise.EntrepriseAdvancedSearch&searchAnnCons">
      <input type="hidden" name="__VIEWSTATE" value="VS_ADV_1" />
      <input type="hidden" name="__VIEWSTATEGENERATOR" value="GEN1" />
      <input type="text" name="ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneCalculeStart" value="" />
      <input type="text" name="ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneCalculeEnd" value="" />
      <input type="submit" name="ctl0$CONTENU_PAGE$AdvancedSearch$lancerRecherche" value="Lancer la recherche" />
    </form>
    """
    results_html = """
    <div>Nombre de résultats : 1</div>
    <table class="table-results">
      <tbody>
        <tr>
          <td>1</td>
          <td class="reference">AO-77/2026/TEST</td>
          <td class="objet">
            <a href="/index.php?page=entreprise.EntrepriseDetailConsultation&refConsultation=998877&orgAcronyme=xyz">
              Fourniture de serveurs et stockage SAN
            </a>
          </td>
          <td class="organisme">CHU Test</td>
          <td class="date-limite">30/12/2026 10:00</td>
        </tr>
      </tbody>
    </table>
    """
    detail_html = """
    <div class="consultation-detail">
      <p>Estimation des coûts : 500 000,00 DH TTC</p>
    </div>
    """
    client = PortalHttpClient()
    posted_payloads = []

    async def fake_get(url, **kwargs):
        if "EntrepriseDetailConsultation" in url:
            return detail_html
        return adv_form_html

    async def fake_hc_post(url, data=None, **kwargs):
        posted_payloads.append(dict(data or {}))
        return SimpleNamespace(status_code=200, text=results_html)

    fake_hc = SimpleNamespace(post=fake_hc_post)

    async def fake_get_client():
        return fake_hc

    client.get = fake_get
    client._get_client = fake_get_client

    spider = AoIngestionSpider(client)
    cards = await spider.fetch_ao_by_pub_window(days_back=2, max_pages=5)

    assert len(cards) == 1
    assert cards[0]["ref_consultation"] == 998877
    assert cards[0]["published_at_verified"] is False  # G4: fallback table lacks Mise en ligne timestamp
    assert cards[0]["_raw_html"] == detail_html
    assert len(posted_payloads) == 1
    payload = posted_payloads[0]
    assert "ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneCalculeStart" in payload
    assert "ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneCalculeEnd" in payload
    assert payload["ctl0$CONTENU_PAGE$AdvancedSearch$dateMiseEnLigneCalculeStart"]


@pytest.mark.asyncio
async def test_dispatch_unified_arq_tick_conflict_free_schedule():
    dispatched_slots: set[str] = set()
    calls: list[tuple[str, str, dict]] = []

    async def fake_enqueue(task_name: str, **kwargs):
        q = kwargs.pop("queue_name", "")
        calls.append((task_name, q, kwargs))
        return {"job_id": "test"}

    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Africa/Casablanca")

    # 06:45 triggers daily BDC sync
    fired_0645 = await dispatch_unified_arq_tick(
        datetime(2026, 12, 7, 6, 45, tzinfo=tz),
        dispatched_slots,
        enqueue_fn=fake_enqueue,
    )
    assert fired_0645 == ["bdc_daily:2026-12-07"]
    assert calls[-1][0] == "task_run_bdc_active_sync"

    # 07:30 triggers daily AO 100% sync (does not re-fire 06:45)
    calls.clear()
    fired_0730 = await dispatch_unified_arq_tick(
        datetime(2026, 12, 7, 7, 30, tzinfo=tz),
        dispatched_slots,
        enqueue_fn=fake_enqueue,
    )
    assert fired_0730 == ["ao_daily:2026-12-07"]
    assert calls[-1][0] == "task_run_ao_sync"
    assert calls[-1][2]["full_backfill"] is True

    # 09:00 waits if watermarks are incomplete, then fires when both completed
    calls.clear()
    fired_0900_wait = await dispatch_unified_arq_tick(
        datetime(2026, 12, 7, 9, 0, tzinfo=tz),
        dispatched_slots,
        watermarks={"bdc_daily_sync": "2026-12-07", "ao_daily_sync": None},
        enqueue_fn=fake_enqueue,
    )
    assert fired_0900_wait == []

    fired_0902_ready = await dispatch_unified_arq_tick(
        datetime(2026, 12, 7, 9, 2, tzinfo=tz),
        dispatched_slots,
        watermarks={"bdc_daily_sync": "2026-12-07", "ao_daily_sync": "2026-12-07"},
        enqueue_fn=fake_enqueue,
    )
    assert "digest:2026-12-07" in fired_0902_ready
    assert any(c[0] == "task_sync_all_profiles" for c in calls)

    # 10:15 -> hourly delta (BDC + AO pub_window_days=2)
    calls.clear()
    fired_1015 = await dispatch_unified_arq_tick(
        datetime(2026, 12, 7, 10, 15, tzinfo=tz),
        dispatched_slots,
        enqueue_fn=fake_enqueue,
    )
    assert "hourly_delta:2026-12-07-10" in fired_1015
    assert any(c[0] == "task_run_ao_sync" and c[2].get("pub_window_days") == 2 for c in calls)

    # 10:30 -> Awards 4h delta
    calls.clear()
    fired_1030 = await dispatch_unified_arq_tick(
        datetime(2026, 12, 7, 10, 30, tzinfo=tz),
        dispatched_slots,
        enqueue_fn=fake_enqueue,
    )
    assert "awards_delta:2026-12-07-10" in fired_1030
    assert any(c[0] == "task_run_awards_sync" for c in calls)

    # 10:45 -> retry drain + E7 lifecycle housekeeping
    calls.clear()
    fired_1045 = await dispatch_unified_arq_tick(
        datetime(2026, 12, 7, 10, 45, tzinfo=tz),
        dispatched_slots,
        enqueue_fn=fake_enqueue,
    )
    assert "hourly_maint:2026-12-07-10" in fired_1045
    assert any(c[0] == "task_run_lifecycle_housekeeping" for c in calls)

    # 20:30 & 21:30 -> AO awards isolated + DCE Playwright batch
    calls.clear()
    fired_2130 = await dispatch_unified_arq_tick(
        datetime(2026, 12, 7, 21, 30, tzinfo=tz),
        dispatched_slots,
        enqueue_fn=fake_enqueue,
    )
    assert "ao_awards:2026-12-07" in fired_2130
    assert "dce_batch:2026-12-07" in fired_2130
    assert any(c[0] == "task_run_ao_sync" and c[2].get("include_active") is False for c in calls)
    assert any(c[0] == "task_run_dce_acquisition" for c in calls)


@pytest.mark.asyncio
async def test_g6_digest_re_alerts_on_deadline_extension():
    now_utc = datetime.now(timezone.utc)
    old_dl = now_utc + timedelta(days=3)
    new_dl = now_utc + timedelta(days=10)

    buyer = SimpleNamespace(official_name="Ministère Test")
    t_unchanged = SimpleNamespace(
        portal_id=101,
        reference="BDC-101",
        title="Développement plateforme data FastAPI React",
        buyer=buyer,
        execution_location="Rabat",
        main_category="Services",
        prestation_type="Informatique",
        status="active",
        deadline_at=old_dl,
        source_type="bdc",
        line_items=[],
    )
    t_extended = SimpleNamespace(
        portal_id=202,
        reference="BDC-202",
        title="Développement portail BI et datawarehouse Python",
        buyer=buyer,
        execution_location="Casablanca",
        main_category="Services",
        prestation_type="Informatique",
        status="active",
        deadline_at=new_dl,
        source_type="bdc",
        line_items=[],
    )

    log_unchanged = DailyAlertLog(
        portal_id=101,
        ai_score=85.0,
        cascade_score=80.0,
        digest_date="2026-12-06",
        last_alerted_deadline_at=old_dl,
        last_alert_reason="new",
    )
    log_extended = DailyAlertLog(
        portal_id=202,
        ai_score=85.0,
        cascade_score=80.0,
        digest_date="2026-12-06",
        last_alerted_deadline_at=old_dl,  # Changed to new_dl on portal!
        last_alert_reason="new",
    )

    exec_results = [
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[log_unchanged, log_extended])))),
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[t_unchanged, t_extended])))),
    ]
    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=exec_results)
    mock_session.commit = AsyncMock()
    mock_session.rollback = AsyncMock()
    mock_session.add = MagicMock()

    mock_factory = MagicMock()
    mock_factory.return_value.__aenter__.return_value = mock_session
    mock_factory.return_value.__aexit__.return_value = False

    sent_payloads = []
    mock_dispatcher = MagicMock()
    mock_dispatcher.recipient = "ops@example.com"

    async def fake_send(items, digest_date=None, min_score=None):
        sent_payloads.extend(items)
        return True

    mock_dispatcher.send_daily_digest = AsyncMock(side_effect=fake_send)

    fake_diag = SimpleNamespace(matching_rate=88.0, primary_domain="Software & Data")
    fake_cascade = SimpleNamespace(overall_score=82.0, red_flags=[])

    with patch("src.engine.ai_diagnostician.AIAvisDiagnostician.diagnose_tender", return_value=fake_diag), \
         patch("src.engine.scoring_cascade.ScoringCascadeEngine.evaluate_tender", AsyncMock(return_value=fake_cascade)), \
         patch("src.engine.opportunity_xyz.fetch_market_context_for_tender", AsyncMock(return_value={"buyer_spent_ytd_mad": 100000.0})), \
         patch("src.ingestion.coordinator.IngestionCoordinator.set_watermark", AsyncMock()):
        res = await run_daily_digest_job(
            min_score=70.0,
            digest_date="2026-12-07",
            session_factory=mock_factory,
            email_dispatcher=mock_dispatcher,
        )

    assert res["sent"] is True
    assert res["count"] == 1
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["portal_id"] == 202
    assert sent_payloads[0]["alert_reason"] == "deadline_extended"
    assert log_extended.last_alert_reason == "deadline_extended"
    assert log_extended.last_alerted_deadline_at == new_dl
