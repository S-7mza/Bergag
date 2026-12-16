import uuid
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from src.api.auth import create_session_token
from src.api.main import app
from src.database.session import get_db_session
from src.models.notification import EntityWatch, Notification, NotificationPreference, NotificationRule


def _mock_session_with_scalars(scalar_items=None, scalar_one=None, scalar_count=0):
    session = AsyncMock()
    session.add = MagicMock()
    res = MagicMock()
    scalars = MagicMock()
    scalars.all.return_value = scalar_items or []
    scalars.first.return_value = (scalar_items or [None])[0]
    res.scalars.return_value = scalars
    res.scalar_one_or_none.return_value = scalar_one
    res.scalar.return_value = scalar_count
    session.execute.return_value = res
    return session


def test_notifications_inbox_list_and_unread_count():
    n1 = Notification(
        id=uuid.uuid4(),
        user_email="analyst@bergag.ma",
        priority="P0",
        category="dossier_outcome",
        event_type="DOSSIER_AWARDED_COMPETITOR",
        dedupe_key="d1",
        grouped_count=1,
        portal_id=101,
        source_type="ao",
        title="Attribué à OMNIDATA — 184 500 MAD TTC",
        body="Votre offre : 195 000 MAD",
        payload={"winner_name": "OMNIDATA", "awarded_amount_ttc": 184500.0},
        action_url="/radar?competitor=OMNIDATA",
        is_read=False,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    pref = NotificationPreference(user_email="analyst@bergag.ma")

    res_list = MagicMock()
    sc = MagicMock()
    sc.all.return_value = [n1]
    res_list.scalars.return_value = sc

    res_cnt1 = MagicMock()
    res_cnt1.scalar.return_value = 3
    res_cnt2 = MagicMock()
    res_cnt2.scalar.return_value = 1
    res_pref = MagicMock()
    res_pref.scalar_one_or_none.return_value = pref

    res_user = MagicMock()
    res_user.scalar_one_or_none.return_value = None

    mock_session = AsyncMock()
    mock_session.execute.side_effect = [res_user, res_list, res_cnt1, res_cnt2, res_pref]
    app.dependency_overrides[get_db_session] = lambda: mock_session

    client = TestClient(app)
    try:
        tok = create_session_token("analyst@bergag.ma", "analyst")
        resp = client.get("/api/notifications?tab=dossiers", headers={"Authorization": f"Bearer {tok}"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["unread_count"] == 3
        assert data["p0_unread_count"] == 1
        assert len(data["items"]) == 1
        assert data["items"][0]["event_type"] == "DOSSIER_AWARDED_COMPETITOR"
    finally:
        app.dependency_overrides.pop(get_db_session, None)


def test_create_rule_enforces_sector_rbac_and_allows_self_service():
    mock_session = _mock_session_with_scalars()
    app.dependency_overrides[get_db_session] = lambda: mock_session
    client = TestClient(app)
    try:
        bm_tok = create_session_token("info@basculemondial.com", "analyst")

        # Forbidden to subscribe to an unauthorized sector
        deny = client.post(
            "/api/notifications/rules",
            json={
                "name": "Sneaky IT",
                "tier": "core",
                "profile_ids": ["software_data"],
                "source_types": ["bdc"],
                "min_score_bdc": 75,
                "min_score_ao": 65,
            },
            headers={"Authorization": f"Bearer {bm_tok}"},
        )
        assert deny.status_code == 403

        # Allowed on own sector (self-service, no admin needed!)
        ok = client.post(
            "/api/notifications/rules",
            json={
                "name": "Pesage Sniper",
                "tier": "core",
                "profile_ids": ["bascule_mondial"],
                "source_types": ["bdc", "ao"],
                "min_score_bdc": 70,
                "min_score_ao": 60,
                "include_keywords": ["pont-bascule"],
            },
            headers={"Authorization": f"Bearer {bm_tok}"},
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body["success"] is True
        assert body["rule"]["profile_ids"] == ["bascule_mondial"]
        assert body["rule"]["min_score_ao"] == 60.0
    finally:
        app.dependency_overrides.pop(get_db_session, None)


def test_rule_preview_and_watch_toggle():
    mock_session = _mock_session_with_scalars(scalar_one=None)
    app.dependency_overrides[get_db_session] = lambda: mock_session
    client = TestClient(app)
    try:
        tok = create_session_token("analyst@bergag.ma", "analyst")
        with patch(
            "src.api.routes.notifications.preview_rule_matches",
            AsyncMock(return_value={"days": 7, "matched_count": 4, "bdc_count": 3, "ao_count": 1, "sample_items": []}),
        ):
            prev = client.post(
                "/api/notifications/rules/preview?days=7",
                json={"name": "Test", "profile_ids": ["it_hardware"], "source_types": ["bdc", "ao"]},
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert prev.status_code == 200
            assert prev.json()["matched_count"] == 4

        tog = client.post(
            "/api/notifications/watches/toggle",
            json={"entity_type": "buyer", "entity_key": "onee-branche-eau", "entity_label": "ONEE Branche Eau"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert tog.status_code == 200
        assert tog.json()["following"] is True
        assert tog.json()["watch"]["entity_type"] == "buyer"
    finally:
        app.dependency_overrides.pop(get_db_session, None)


def test_home_page_includes_notification_bell_without_p0_strip():
    client = TestClient(app)
    resp = client.get("/app")
    assert resp.status_code == 200
    assert "notifications_center.js" in resp.text
    assert "$store.notifications.togglePopover()" in resp.text
    assert "bergag-bell-badge" in resp.text
    assert "sm:w-[500px] md:w-[560px]" in resp.text
    assert "latestP0" not in resp.text
    assert "Centre d'alertes" in resp.text
    # Ensure home bell wrapper does NOT trap clicks outside teleported body popover
    assert '<div x-show="isAuthenticated" x-cloak class="relative">' in resp.text
    assert 'closest(\'.bergag-bell-btn, .bergag-notif-popover\')' in resp.text


def test_profile_page_exposes_tous_secteurs_uncheck_controls():
    client = TestClient(app)
    resp = client.get("/profil")
    assert resp.status_code == 200
    assert "🌐 Tous secteurs" in resp.text
    assert "Tout décocher" in resp.text
    assert "toggleRuleArray('profile_ids', '*')" in resp.text


def test_clear_all_notifications_archives_and_advances_cursor():
    pref = NotificationPreference(user_email="analyst@bergag.ma", last_seen_at=None)
    mock_session = _mock_session_with_scalars(scalar_one=pref)
    app.dependency_overrides[get_db_session] = lambda: mock_session
    client = TestClient(app)
    try:
        tok = create_session_token("analyst@bergag.ma", "analyst")
        resp = client.post("/api/notifications/clear-all", headers={"Authorization": f"Bearer {tok}"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert pref.last_seen_at is not None
    finally:
        app.dependency_overrides.pop(get_db_session, None)


def test_bridge_feed_alerts_emits_bell_notification_and_updates_unread():
    from datetime import timedelta
    from src.models.tender import Buyer, Tender

    now = datetime.now(timezone.utc)
    tender = Tender(
        portal_id=425550,
        source_type="bdc",
        reference="84-BC-ENSA-2026",
        compound_natural_key="ensa:84:2026",
        title="Station de calcul haute performance GPU & IA",
        execution_location="Berrechid",
        deadline_at=now + timedelta(hours=12),
        status="active",
    )
    tender.buyer = Buyer(slug="ensa-berrechid", official_name="ENSA Berrechid", buyer_type="etablissement")

    core_rule = NotificationRule(
        id=uuid.uuid4(),
        user_email="analyst@bergag.ma",
        name="Secteur Principal — Sniper BDC & AO",
        tier="core",
        profile_ids=["special_ai_hybrid"],
        source_types=["bdc", "ao"],
        min_score_bdc=Decimal("70.00"),
        min_score_ao=Decimal("65.00"),
        regions=[],
        min_hours_to_deadline=2,
        include_keywords=[],
        exclude_keywords=[],
        channels=["in_app"],
        grouping_mode="rollup",
        is_active=True,
    )

    def _scal_res(vals, one=None):
        r = MagicMock()
        s = MagicMock()
        s.all.return_value = vals
        r.scalars.return_value = s
        r.all.return_value = vals
        r.scalar_one_or_none.return_value = one
        return r

    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    # get_current_user lookup -> rules -> existing_keys -> muted_pids -> joined (Tender, AoDetail) rows
    mock_session.execute.side_effect = [
        _scal_res([], one=None),
        _scal_res([core_rule]),
        _scal_res([]),
        _scal_res([]),
        _scal_res([(tender, None)]),
    ]
    app.dependency_overrides[get_db_session] = lambda: mock_session
    client = TestClient(app)
    try:
        tok = create_session_token("analyst@bergag.ma", "analyst")
        with patch("src.api.routes.notifications.ensure_user_notification_defaults", AsyncMock()), \
             patch("src.api.routes.notifications.NotificationEngine.emit_notification", AsyncMock(return_value=MagicMock())) as mock_emit:
            resp = client.post(
                "/api/notifications/bridge-alerts",
                json={
                    "profile_name": "special_ai_hybrid",
                    "items": [{"portal_id": 425550, "score": 74.0, "source_type": "bdc"}],
                },
                headers={"Authorization": f"Bearer {tok}"},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["emitted"] == 1
        mock_emit.assert_awaited_once()
        assert mock_emit.await_args.kwargs["dedupe_key"] == "new_match:425550:special_ai_hybrid"
    finally:
        app.dependency_overrides.pop(get_db_session, None)


def test_pwa_js_bridges_fallback_alerts_to_bell_center():
    client = TestClient(app)
    pwa_js = client.get("/static/js/core/pwa.js").text
    assert "/api/notifications/bridge-alerts" in pwa_js
    assert "_bridgeToBellCenter" in pwa_js
    assert "refreshUnreadCount" in pwa_js


def test_bell_notifications_use_direct_page_urls_instead_of_popup():
    from src.api.routes.notifications import _serialize_notification

    legacy_bdc = Notification(
        id=uuid.uuid4(),
        user_email="analyst@bergag.ma",
        priority="P1",
        category="new_match",
        event_type="NEW_MATCH_SNIPER",
        dedupe_key="k1",
        grouped_count=2,
        portal_id=425550,
        source_type="bdc",
        title="Station GPU",
        body="ENSA",
        payload={
            "items": [
                {"portal_id": 425550, "source_type": "bdc", "action_url": "/?tender=425550"},
                {"portal_id": 990001, "source_type": "ao", "action_url": "/?tender=990001"},
            ]
        },
        action_url="/?tender=425550",
        is_read=False,
    )
    ser = _serialize_notification(legacy_bdc)
    assert ser["action_url"] == "/avis/425550"
    assert ser["payload"]["items"][0]["action_url"] == "/avis/425550"
    assert ser["payload"]["items"][1]["action_url"] == "/ao/990001"

    client = TestClient(app)
    nc_js = client.get("/static/js/core/notifications_center.js").text
    assert "resolveUrl(" in nc_js
    assert "/?tender=" not in nc_js
    home_html = client.get("/app").text
    assert "$store.notifications.resolveUrl(it)" in home_html
    assert "$store.notifications.resolveUrl(it, sub)" in home_html


def test_list_notifications_refreshes_stale_bell_scores_from_feed_cache():
    from types import SimpleNamespace
    from src.api.routes.feed import _FEED_SCORED_CACHE

    n_match = Notification(
        id=uuid.uuid4(),
        user_email="analyst@bergag.ma",
        priority="P1",
        category="new_match",
        event_type="NEW_MATCH_SNIPER",
        dedupe_key="new_match:425550:special_ai_hybrid",
        grouped_count=2,
        portal_id=425550,
        source_type="bdc",
        sector="special_ai_hybrid",
        title="Station GPU",
        body="ENSA",
        payload={
            "score": 82.0,  # stale inflated score
            "items": [
                {"portal_id": 425550, "source_type": "bdc", "score": 82.0, "action_url": "/avis/425550"},
                {"portal_id": 990001, "source_type": "ao", "score": 55.0, "action_url": "/ao/990001"},
            ],
        },
        action_url="/avis/425550",
        is_read=False,
    )
    pref = NotificationPreference(user_email="analyst@bergag.ma")

    def _scal_res(vals, one=None, cnt=0):
        r = MagicMock()
        s = MagicMock()
        s.all.return_value = vals
        r.scalars.return_value = s
        r.scalar_one_or_none.return_value = one
        r.scalar.return_value = cnt
        return r

    mock_session = AsyncMock()
    mock_session.execute.side_effect = [
        _scal_res([], one=None),         # get_current_user
        _scal_res([n_match]),            # rows
        _scal_res([], cnt=1),            # unread_count
        _scal_res([], cnt=0),            # p0_unread_count
        _scal_res([], one=pref),         # pref
    ]
    app.dependency_overrides[get_db_session] = lambda: mock_session

    _FEED_SCORED_CACHE[("special_ai_hybrid", "bdc")] = (9999999999.0, [SimpleNamespace(portal_id=425550, match_score=64.0)])
    _FEED_SCORED_CACHE[("special_ai_hybrid", "ao")] = (9999999999.0, [SimpleNamespace(portal_id=990001, match_score=78.5)])

    client = TestClient(app)
    try:
        tok = create_session_token("analyst@bergag.ma", "analyst")
        resp = client.get("/api/notifications?tab=unread", headers={"Authorization": f"Bearer {tok}"})
        assert resp.status_code == 200
        item = resp.json()["items"][0]
        assert item["payload"]["score"] == 64.0
        assert item["payload"]["items"][0]["score"] == 64.0
        assert item["payload"]["items"][1]["score"] == 78.5
    finally:
        _FEED_SCORED_CACHE.pop(("special_ai_hybrid", "bdc"), None)
        _FEED_SCORED_CACHE.pop(("special_ai_hybrid", "ao"), None)
        app.dependency_overrides.pop(get_db_session, None)


def test_serialize_notification_deduplicates_legacy_rollup_items():
    from src.api.routes.notifications import _serialize_notification

    corrupted_rollup = Notification(
        id=uuid.uuid4(),
        user_email="analyst@bergag.ma",
        priority="P2",
        category="new_match",
        event_type="NEW_MATCH_ROLLUP",
        dedupe_key="new_match:1001:it_hardware",
        grouped_count=6,
        portal_id=1001,
        source_type="bdc",
        sector="it_hardware",
        title="6 nouvelles offres · Matériel IT",
        body="Avis A · Avis B (+4 autres)",
        payload={
            "items": [
                {"portal_id": 1001, "source_type": "bdc", "title": "Avis A"},
                {"portal_id": 1002, "source_type": "bdc", "title": "Avis B"},
                {"portal_id": 1002, "source_type": "bdc", "title": "Avis B"},
                {"portal_id": 1002, "source_type": "bdc", "title": "Avis B"},
                {"portal_id": 1002, "source_type": "bdc", "title": "Avis B"},
                {"portal_id": 1002, "source_type": "bdc", "title": "Avis B"},
            ]
        },
        action_url="/notifications?tab=matches&sector=it_hardware",
        is_read=False,
    )
    ser = _serialize_notification(corrupted_rollup)
    assert ser["grouped_count"] == 2
    assert ser["title"] == "2 nouvelles offres · Matériel IT"
    assert len(ser["payload"]["items"]) == 2
    assert [x["portal_id"] for x in ser["payload"]["items"]] == [1001, 1002]


def test_pwa_and_sw_auto_sync_bell_badge_without_clicking():
    client = TestClient(app)
    pwa_js = client.get("/static/js/core/pwa.js").text
    nc_js = client.get("/static/js/core/notifications_center.js").text
    sw_js = client.get("/static/sw.js").text

    assert "applyInboxPayload" in pwa_js
    assert "bergag:pwa-alert" in pwa_js
    assert "silentRefresh" in pwa_js
    assert "applyInboxPayload(" in nc_js
    assert "silentRefresh(" in nc_js
    assert "bergag:pwa-alert" in nc_js
    assert "BERGAG_NOTIFICATION_SYNC" in nc_js
    assert "BERGAG_NOTIFICATION_SYNC" in sw_js


def test_competitor_award_notification_links_to_avis_or_ao_page():
    from src.api.routes.notifications import _serialize_notification

    legacy_award_bdc = Notification(
        id=uuid.uuid4(),
        user_email="analyst@bergag.ma",
        priority="P0",
        category="dossier_outcome",
        event_type="DOSSIER_AWARDED_COMPETITOR",
        dedupe_key="dossier_award_comp:423653:concurrent",
        grouped_count=1,
        portal_id=423653,
        source_type="bdc",
        title="CONCURRENT SARL · 140 000 MAD TTC",
        body="BDC 12/2026 · Acheteur Public",
        payload={"portal_id": 423653, "winner_name": "CONCURRENT SARL", "awarded_amount_ttc": 140000.0},
        action_url="/radar?competitor=CONCURRENT%20SARL",
        is_read=False,
    )
    ser = _serialize_notification(legacy_award_bdc)
    assert ser["action_url"] == "/avis/423653"

    legacy_award_ao = Notification(
        id=uuid.uuid4(),
        user_email="analyst@bergag.ma",
        priority="P0",
        category="dossier_outcome",
        event_type="DOSSIER_AWARDED_COMPETITOR",
        dedupe_key="dossier_award_comp:10001058786:concurrent",
        grouped_count=1,
        portal_id=10001058786,
        source_type="ao",
        title="CONCURRENT SARL · 490 000 MAD TTC",
        body="AO 99/2026 · Ministère",
        payload={"portal_id": 10001058786, "winner_name": "CONCURRENT SARL", "awarded_amount_ttc": 490000.0},
        action_url="/radar?competitor=CONCURRENT%20SARL",
        is_read=False,
    )
    ser_ao = _serialize_notification(legacy_award_ao)
    assert ser_ao["action_url"] == "/ao/10001058786"

    client = TestClient(app)
    nc_js = client.get("/static/js/core/notifications_center.js").text
    assert "isLegacyAwardRadar" in nc_js
    assert "DOSSIER_AWARDED_COMPETITOR" in nc_js


def test_new_match_notification_includes_and_renders_published_at():
    from src.api.routes.notifications import _serialize_notification

    n_iso = Notification(
        id=uuid.uuid4(),
        user_email="analyst@bergag.ma",
        priority="P1",
        category="new_match",
        event_type="NEW_MATCH_SNIPER",
        dedupe_key="new_match:425999:it_hardware",
        grouped_count=1,
        portal_id=425999,
        source_type="bdc",
        sector="it_hardware",
        title="Fourniture PC portables",
        body="BDC 99/2026 · ENSA",
        payload={
            "portal_id": 425999,
            "score": 88.0,
            "published_at": "2026-12-10T09:24:00+00:00",
        },
        action_url="/avis/425999",
        is_read=False,
    )
    ser = _serialize_notification(n_iso)
    assert ser["payload"]["published_at"] == "10/12/2026 10:24"

    legacy_rollup = Notification(
        id=uuid.uuid4(),
        user_email="analyst@bergag.ma",
        priority="P2",
        category="new_match",
        event_type="NEW_MATCH_ROLLUP",
        dedupe_key="new_match:425998:it_hardware",
        grouped_count=2,
        portal_id=425998,
        source_type="ao",
        sector="it_hardware",
        title="2 nouvelles offres · Matériel IT",
        body="AO 1 · AO 2",
        payload={
            "portal_id": 425998,
            "items": [
                {"portal_id": 425998, "source_type": "ao", "title": "AO 1"},
                {"portal_id": 425997, "source_type": "bdc", "title": "BDC 2"},
            ],
        },
        action_url="/notifications?tab=matches&sector=it_hardware",
        is_read=False,
    )
    ser_legacy = _serialize_notification(
        legacy_rollup,
        live_published_at={425998: "10/12/2026 10:24", 425997: "09/12/2026 16:05"},
    )
    assert ser_legacy["payload"]["published_at"] == "10/12/2026 10:24"
    assert ser_legacy["payload"]["items"][0]["published_at"] == "10/12/2026 10:24"
    assert ser_legacy["payload"]["items"][1]["published_at"] == "09/12/2026 16:05"

    client = TestClient(app)
    nc_js = client.get("/static/js/core/notifications_center.js").text
    assert "formatPublishedAt(" in nc_js
    assert "getPublishedAt(" in nc_js
    home_html = client.get("/app").text
    assert "Date mise en ligne" in home_html
    assert "getPublishedAt(" in home_html
    notif_html = client.get("/notifications").text
    assert "Date mise en ligne" in notif_html
    assert "getPublishedAt(" in notif_html


def test_notifications_list_and_unread_count_filter_by_selected_sector():
    n_it = Notification(
        id=uuid.uuid4(),
        user_email="analyst@bergag.ma",
        priority="P1",
        category="new_match",
        event_type="NEW_MATCH_SNIPER",
        dedupe_key="new_match:501:it_hardware",
        grouped_count=1,
        portal_id=501,
        source_type="bdc",
        sector="it_hardware",
        title="Serveurs Rack",
        body="ENSA",
        payload={"portal_id": 501, "score": 85.0},
        action_url="/avis/501",
        is_read=False,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    pref = NotificationPreference(user_email="analyst@bergag.ma")

    def _scal_res(vals, one=None, cnt=0):
        r = MagicMock()
        s = MagicMock()
        s.all.return_value = vals
        r.scalars.return_value = s
        r.scalar_one_or_none.return_value = one
        r.scalar.return_value = cnt
        return r

    executed_sql = []

    async def _side_effect(stmt, *args, **kwargs):
        executed_sql.append(str(stmt))
        idx = len(executed_sql)
        if idx == 1:
            return _scal_res([], one=None)  # get_current_user
        if idx == 2:
            return _scal_res([n_it])        # list rows
        if idx == 3:
            return _scal_res([], cnt=2)     # unread_count
        if idx == 4:
            return _scal_res([], cnt=0)     # p0_unread_count
        return _scal_res([], one=pref)      # pref

    mock_session = AsyncMock()
    mock_session.execute.side_effect = _side_effect
    app.dependency_overrides[get_db_session] = lambda: mock_session

    client = TestClient(app)
    try:
        tok = create_session_token("analyst@bergag.ma", "analyst")
        resp = client.get("/api/notifications?tab=unread&sector=it_hardware", headers={"Authorization": f"Bearer {tok}"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["sector"] == "it_hardware"
        assert data["unread_count"] == 2
        assert len(data["items"]) == 1
        assert data["items"][0]["sector"] == "it_hardware"
        # Both rows query and unread_count/p0_unread_count queries must filter by notifications.sector
        assert "notifications.sector" in executed_sql[1]
        assert "notifications.sector" in executed_sql[2]
        assert "notifications.sector" in executed_sql[3]

        # Now verify /api/notifications/unread-count?sector=btp_construction
        executed_sql.clear()

        async def _count_side_effect(stmt, *args, **kwargs):
            executed_sql.append(str(stmt))
            idx = len(executed_sql)
            if idx == 1:
                return _scal_res([], one=None)
            if idx == 2:
                return _scal_res([], cnt=1)
            if idx == 3:
                return _scal_res([], cnt=1)
            return _scal_res([], one=n_it)

        mock_session.execute.side_effect = _count_side_effect
        cnt_resp = client.get("/api/notifications/unread-count?sector=btp_construction", headers={"Authorization": f"Bearer {tok}"})
        assert cnt_resp.status_code == 200
        cnt_data = cnt_resp.json()
        assert cnt_data["sector"] == "btp_construction"
        assert cnt_data["unread_count"] == 1
        assert cnt_data["p0_unread_count"] == 1
        assert "notifications.sector" in executed_sql[1]
        assert "notifications.sector" in executed_sql[2]
        assert "notifications.sector" in executed_sql[3]
    finally:
        app.dependency_overrides.pop(get_db_session, None)


def test_sync_now_uses_selected_sector_and_frontend_force_refreshes():
    pref = NotificationPreference(user_email="analyst@bergag.ma", last_seen_at=None)
    mock_session = _mock_session_with_scalars(scalar_one=pref)
    app.dependency_overrides[get_db_session] = lambda: mock_session

    client = TestClient(app)
    try:
        tok = create_session_token("analyst@bergag.ma", "analyst")
        with patch("src.engine.notification_watcher.watch_tracked_dossiers", AsyncMock(return_value={"dossiers_checked": 0, "notifications_emitted": 0})), \
             patch("src.engine.notification_watcher.check_deadline_countdowns", AsyncMock(return_value={"checked": 0, "emitted": 0})), \
             patch("src.engine.notification_watcher.evaluate_new_matches_for_users", AsyncMock(return_value={"evaluated_tenders": 0, "emitted": 0})), \
             patch("src.api.routes.feed.get_high_score_alerts", AsyncMock(return_value={"profile_used": "btp_construction", "items": [{"portal_id": 777, "score": 81.0, "source_type": "ao"}]})) as mock_alerts, \
             patch("src.api.routes.notifications._bridge_items_to_bell", AsyncMock(return_value=1)) as mock_bridge:
            resp = client.post("/api/notifications/sync-now?sector=btp_construction", headers={"Authorization": f"Bearer {tok}"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["sector"] == "btp_construction"
        assert body["matches"]["emitted"] == 1
        assert mock_alerts.await_args.kwargs["profile_name"] == "btp_construction"
        assert mock_bridge.await_args.kwargs["profile_name"] == "btp_construction"
    finally:
        app.dependency_overrides.pop(get_db_session, None)

    home_html = client.get("/app").text
    assert "selectProfile('all')" in home_html
    assert "selectProfile(p.id)" in home_html
    assert "latestP0" not in home_html

    feed_js = client.get("/static/js/pages/feed.js").text
    assert "async selectProfile(" in feed_js
    assert "fetchFeed({ forceRefresh: true })" in feed_js
    assert "setSector(nextProfile, { forceRefresh: true })" in feed_js

    nc_js = client.get("/static/js/core/notifications_center.js").text
    assert "async setSector(" in nc_js
    assert "cache: 'no-store'" in nc_js
    assert "params.set('sector', this.sector)" in nc_js

    pwa_js = client.get("/static/js/core/pwa.js").text
    assert "refreshSectorAlerts(" in pwa_js
    assert "notifQs.set('sector', cleanProfile)" in pwa_js

    notif_js = client.get("/static/js/pages/notifications.js").text
    assert "async onSectorChange(" in notif_js
    notif_html = client.get("/notifications").text
    assert "onSectorChange()" in notif_html

