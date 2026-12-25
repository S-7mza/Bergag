from datetime import datetime, timezone
from decimal import Decimal

from src.ingestion.ao.canonical_linker import (
    AoGroupRow,
    is_sentinel_deadline,
    plan_ao_group_links,
)


def _dt(y: int, m: int, d: int) -> datetime:
    return datetime(y, m, d, 10, 0, tzinfo=timezone.utc)


def test_sentinel_deadline_detection():
    assert is_sentinel_deadline(_dt(2026, 12, 17), _dt(2029, 12, 16)) is True
    assert is_sentinel_deadline(_dt(2026, 11, 30), _dt(2028, 7, 16)) is True
    assert is_sentinel_deadline(_dt(2026, 11, 28), _dt(2026, 12, 7)) is False


def test_al_hoceima_pair_links_result_notice_to_consultation():
    rows = [
        AoGroupRow(
            portal_id=10001064209,
            compound_natural_key="espace-district-sanitaire-al-hoceima:50/2026/DSAH:2026",
            title="PRODUITS PHARMACEUTIQUES EN 07 LOTS",
            status="closed",
            published_at=_dt(2026, 11, 28),
            deadline_at=_dt(2026, 12, 7),
        ),
        AoGroupRow(
            portal_id=10001074421,
            compound_natural_key="espace-district-sanitaire-al-hoceima:50/2026/DSAH:2026",
            title="PRODUITS PHARMACEUTIQUES EN 07 LOTS",
            status="awarded",
            published_at=_dt(2026, 12, 17),
            deadline_at=_dt(2029, 12, 16),
            winner_name="STE H2SS MED / STERIFIL / ZENITH PHARMA",
            amount_ttc=Decimal("682330.32"),
            has_award=True,
            has_jal=True,
        ),
    ]
    plan = plan_ao_group_links(rows)
    assert plan[10001064209] == (None, "consultation")
    assert plan[10001074421] == (10001064209, "result_notice")


def test_es_semara_preserves_all_distinct_winning_lots_and_collapses_infructueux():
    rows = [
        AoGroupRow(10001024734, "k", "PLACES PUBLIQUE", "awarded", _dt(2026, 11, 30), _dt(2028, 7, 16), "SOCIETE SS TRAVAUX SARL", Decimal("536562.00"), True, True),
        AoGroupRow(10001024739, "k", "PLACES PUBLIQUE", "awarded", _dt(2026, 11, 30), _dt(2028, 7, 16), "Infructueux (Voir Avis AO)", Decimal("0.00"), True, True),
        AoGroupRow(10001024744, "k", "PLACES PUBLIQUE", "awarded", _dt(2026, 11, 30), _dt(2028, 7, 16), "SOCIETE DRAGONAY SARL", Decimal("396240.00"), True, True),
        AoGroupRow(10001024746, "k", "PLACES PUBLIQUE", "awarded", _dt(2026, 11, 30), _dt(2028, 7, 16), "ETS CHEIKH SIDI AHMED RGUIBI SARL", Decimal("728502.00"), True, True),
        AoGroupRow(10001024747, "k", "PLACES PUBLIQUE", "awarded", _dt(2026, 11, 30), _dt(2028, 7, 16), "STE IZIC GSA SARL", Decimal("878514.00"), True, True),
        AoGroupRow(10001024749, "k", "PLACES PUBLIQUE", "awarded", _dt(2026, 11, 30), _dt(2028, 7, 16), "STE RIO AMENAGEMENT SARL", Decimal("714000.00"), True, True),
    ]
    plan = plan_ao_group_links(rows)
    for winning_pid in (10001024734, 10001024744, 10001024746, 10001024747, 10001024749):
        assert plan[winning_pid] == (None, "result_notice")
    assert plan[10001024739] == (10001024734, "result_notice")


def test_exact_duplicate_award_and_placeholders_collapse():
    rows = [
        AoGroupRow(10001019955, "k", "Audit financier", "awarded", _dt(2026, 11, 30), _dt(2028, 7, 16), "WORLD AUDIT S.A.R.L.", Decimal("41832.00"), True, True),
        AoGroupRow(10001020329, "k", "Audit financier", "awarded", _dt(2026, 11, 30), _dt(2028, 7, 16), "Attribué (Voir Avis AO)", Decimal("0.00"), True, True),
        AoGroupRow(10001020337, "k", "Audit financier", "awarded", _dt(2026, 11, 30), _dt(2028, 7, 16), "WORLD AUDIT S.A.R.L.", Decimal("41832.00"), True, True),
    ]
    plan = plan_ao_group_links(rows)
    assert plan[10001019955] == (None, "result_notice")
    assert plan[10001020329] == (10001019955, "result_notice")
    assert plan[10001020337] == (10001019955, "result_notice")


def test_all_infructueux_sentinels_keep_single_canonical():
    rows = [
        AoGroupRow(10001035384, "k", "Maintenance banc", "awarded", _dt(2026, 11, 30), _dt(2028, 8, 27), "Infructueux (Voir Avis AO)", Decimal("0.00"), True, True),
        AoGroupRow(10001049673, "k", "Maintenance banc", "awarded", _dt(2026, 11, 30), _dt(2028, 10, 13), "Infructueux (Voir Avis AO)", Decimal("0.00"), True, True),
    ]
    plan = plan_ao_group_links(rows)
    assert plan[10001049673] == (None, "result_notice")
    assert plan[10001035384] == (10001049673, "result_notice")


def test_tilougguite_relaunch_rounds_keep_latest_active():
    rows = [
        AoGroupRow(10001063360, "k", "AFFERMAGE ABATTOIR", "closed", _dt(2026, 11, 28), _dt(2026, 12, 7)),
        AoGroupRow(10001070122, "k", "AFFERMAGE ABATTOIR", "closed", _dt(2026, 12, 7), _dt(2026, 12, 14)),
        AoGroupRow(10001075663, "k", "AFFERMAGE ABATTOIR", "active", _dt(2026, 12, 22), _dt(2026, 12, 28)),
    ]
    plan = plan_ao_group_links(rows)
    assert plan[10001075663] == (None, "consultation")
    assert plan[10001063360] == (10001075663, "relaunch")
    assert plan[10001070122] == (10001075663, "relaunch")


def test_singleton_sentinel_stays_visible_as_result_notice():
    plan = plan_ao_group_links([
        AoGroupRow(999, "solo", "Archive AO", "awarded", _dt(2025, 10, 1), _dt(2028, 10, 1), "STE X", Decimal("100000"), True, True)
    ])
    assert plan[999] == (None, "result_notice")
