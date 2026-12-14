from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.engine.notification_rules import (
    ensure_user_notification_defaults,
    evaluate_rule_against_tender,
    match_user_rules_for_tender,
)
from src.models.notification import NotificationRule


def _base_tender(**overrides):
    now = datetime.now(timezone.utc)
    data = {
        "portal_id": 88001,
        "source_type": "bdc",
        "reference": "12/2026",
        "title": "Fourniture de serveurs et switches Cisco",
        "buyer_name": "Ministère de la Justice",
        "execution_location": "Rabat-Salé-Kénitra",
        "deadline_at": now + timedelta(days=5),
        "estimation_mad": 180000.0,
    }
    data.update(overrides)
    return data


def test_rule_evaluation_separates_bdc_and_ao_thresholds():
    rule = NotificationRule(
        name="IT Core",
        tier="core",
        profile_ids=["it_hardware", "software_data"],
        source_types=["bdc", "ao"],
        min_score_bdc=Decimal("75.00"),
        min_score_ao=Decimal("65.00"),
        regions=["rabat", "casablanca"],
        min_hours_to_deadline=24,
        include_keywords=[],
        exclude_keywords=["gardiennage"],
        channels=["in_app", "pwa_push"],
        grouping_mode="rollup",
        is_active=True,
    )

    # BDC at 70 fails min_score_bdc=75
    res_bdc_low = evaluate_rule_against_tender(rule, _base_tender(source_type="bdc"), score=70.0, profile_id="it_hardware")
    assert not res_bdc_low.matched
    assert res_bdc_low.reason == "score_below_threshold"

    # AO at 70 passes min_score_ao=65 and becomes P1
    res_ao_ok = evaluate_rule_against_tender(rule, _base_tender(source_type="ao"), score=70.0, profile_id="it_hardware")
    assert res_ao_ok.matched
    assert res_ao_ok.priority == "P1"

    # Excluded keyword blocks match
    res_excl = evaluate_rule_against_tender(
        rule,
        _base_tender(title="Fourniture serveurs et gardiennage"),
        score=92.0,
        profile_id="it_hardware",
    )
    assert not res_excl.matched
    assert res_excl.reason == "excluded_keyword"

    # Region mismatch blocks match
    res_geo = evaluate_rule_against_tender(
        rule,
        _base_tender(execution_location="Dakhla-Oued Ed-Dahab"),
        score=90.0,
        profile_id="it_hardware",
    )
    assert not res_geo.matched
    assert res_geo.reason == "region_mismatch"


def test_rule_evaluation_estimation_and_deadline_guards():
    now = datetime.now(timezone.utc)
    rule = {
        "name": "AO Mid-Size",
        "tier": "core",
        "profile_ids": ["*"],
        "source_types": ["ao"],
        "min_score_bdc": 80,
        "min_score_ao": 60,
        "min_estimation_mad": 100000,
        "max_estimation_mad": 500000,
        "min_hours_to_deadline": 48,
        "include_keywords": ["serveur"],
        "exclude_keywords": [],
        "grouping_mode": "digest",
        "is_active": True,
    }

    assert not evaluate_rule_against_tender(
        rule,
        _base_tender(source_type="ao", estimation_mad=40000),
        score=80,
        profile_id="it_hardware",
        now_utc=now,
    ).matched

    assert not evaluate_rule_against_tender(
        rule,
        _base_tender(source_type="ao", deadline_at=now + timedelta(hours=12)),
        score=80,
        profile_id="it_hardware",
        now_utc=now,
    ).matched

    ok = evaluate_rule_against_tender(
        rule,
        _base_tender(source_type="ao", estimation_mad=320000, deadline_at=now + timedelta(days=4)),
        score=80,
        profile_id="it_hardware",
        now_utc=now,
    )
    assert ok.matched
    assert ok.priority == "P1"  # Core AO promotes to P1


def test_match_user_rules_picks_highest_priority_rule():
    adj = NotificationRule(
        name="Adjacent",
        tier="adjacent",
        profile_ids=["*"],
        source_types=["bdc"],
        min_score_bdc=Decimal("70.00"),
        min_score_ao=Decimal("70.00"),
        grouping_mode="digest",
        is_active=True,
    )
    core = NotificationRule(
        name="Core Sniper",
        tier="core",
        profile_ids=["software_data"],
        source_types=["bdc"],
        min_score_bdc=Decimal("75.00"),
        min_score_ao=Decimal("65.00"),
        grouping_mode="instant",
        is_active=True,
    )
    matched = match_user_rules_for_tender(
        [adj, core],
        _base_tender(source_type="bdc"),
        score=86.0,
        profile_id="software_data",
    )
    assert matched is not None
    assert matched.rule_name == "Core Sniper"
    assert matched.priority == "P1"


@pytest.mark.asyncio
async def test_ensure_user_notification_defaults_seeds_core_and_adjacent():
    mock_session = AsyncMock()
    mock_session.add = MagicMock()

    res_none = MagicMock()
    res_none.scalar_one_or_none.return_value = None
    res_empty_list = MagicMock()
    scalars_empty = MagicMock()
    scalars_empty.all.return_value = []
    res_empty_list.scalars.return_value = scalars_empty

    mock_session.execute.side_effect = [res_none, res_empty_list]

    out = await ensure_user_notification_defaults(
        mock_session,
        user_email="presales@bergag.ma",
        default_profile="it_hardware",
        allowed_profiles=["it_hardware", "software_data"],
    )
    assert out == {"created_pref": True, "created_rules": 2}
    assert mock_session.add.call_count == 3  # 1 pref + 2 rules
    seeded_rules = [call.args[0] for call in mock_session.add.call_args_list if isinstance(call.args[0], NotificationRule)]
    core_rule = next(r for r in seeded_rules if r.tier == "core")
    assert core_rule.min_score_bdc == Decimal("70.00")
    assert core_rule.min_hours_to_deadline == 2
    mock_session.commit.assert_awaited_once()


def test_resolve_profile_slug_maps_display_names_for_watcher_and_preview():
    from src.profiles.loader import resolve_profile_slug

    assert resolve_profile_slug("Solutions Numériques & IA (Profil Hybride Maître)") == "special_ai_hybrid"
    assert resolve_profile_slug("Matériel Informatique, Bureautique & Réseaux") == "it_hardware"
    assert resolve_profile_slug("special_ai_hybrid") == "special_ai_hybrid"


@pytest.mark.asyncio
async def test_evaluate_new_matches_maps_display_name_and_filters_before_top15_cap():
    from unittest.mock import patch
    from types import SimpleNamespace
    from src.engine.notification_watcher import evaluate_new_matches_for_users
    from src.models.profile import CompanyProfile, ProfileMatch
    from src.models.tender import Buyer, Tender

    from src.models.tenant import DEFAULT_TENANT_ID

    now = datetime.now(timezone.utc)
    cp = CompanyProfile(
        id="00000000-0000-0000-0000-000000000010",
        tenant_id=DEFAULT_TENANT_ID,
        profile_slug="special_ai_hybrid",
        profile_name="Solutions Numériques & IA (Profil Hybride Maître)",
        config_yaml="",
        is_active=True,
    )
    core_rule = NotificationRule(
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

    # 16 candidates: ranks 1-15 already notified, rank 16 is brand new
    match_rows = []
    already_deduped = []
    for idx in range(16):
        pid = 500000 + idx
        if idx < 15:
            already_deduped.append(f"new_match:{pid}:special_ai_hybrid")
        tender = Tender(
            portal_id=pid,
            source_type="bdc",
            reference=f"BC-{idx}",
            compound_natural_key=f"b:{idx}:2026",
            title=f"Station calcul IA #{idx}",
            deadline_at=now + timedelta(hours=10),
            status="active",
        )
        tender.buyer = Buyer(slug="ensa", official_name="ENSA Berrechid", buyer_type="etablissement")
        pm = ProfileMatch(
            profile_id=cp.id,
            tender_id=pid,
            overall_score=Decimal(str(95 - idx)),
            coverage_score=Decimal("80.00"),
            semantic_score=Decimal("80.00"),
            feasibility_score=Decimal("80.00"),
            commercial_score=Decimal("80.00"),
            decision_recommendation="GO",
            line_item_matches={},
            evaluated_at=now,
        )
        match_rows.append((pm, cp, tender, None))

    def _scal_res(vals):
        r = MagicMock()
        s = MagicMock()
        s.all.return_value = vals
        r.scalars.return_value = s
        r.all.return_value = vals
        return r

    mock_session = AsyncMock()
    # execute order: rules -> joined rows -> existing_dedupes -> muted_pids -> buyer_watches -> comp_watches
    mock_session.execute.side_effect = [
        _scal_res([core_rule]),
        _scal_res(match_rows),
        _scal_res(already_deduped),
        _scal_res([]),
        _scal_res([]),
        _scal_res([]),
    ]

    users = [{
        "email": "analyst@bergag.ma",
        "role": "admin",
        "default_profile": "special_ai_hybrid",
        "allowed_profiles": ["*"],
    }]

    with patch("src.engine.notification_watcher.resolve_active_notification_users", AsyncMock(return_value=users)), \
         patch("src.engine.notification_watcher.ensure_user_notification_defaults", AsyncMock()), \
         patch("src.engine.notification_watcher.NotificationEngine.emit_notification", AsyncMock(return_value=SimpleNamespace(id="n1"))) as mock_emit:
        res = await evaluate_new_matches_for_users(mock_session, hours_lookback=24, now_utc=now)

    assert res["evaluated_tenders"] == 16
    assert res["emitted"] == 1
    mock_emit.assert_awaited_once()
    assert mock_emit.await_args.kwargs["portal_id"] == 500015
    assert mock_emit.await_args.kwargs["sector"] == "special_ai_hybrid"
