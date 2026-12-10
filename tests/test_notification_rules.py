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
    mock_session.commit.assert_awaited_once()
