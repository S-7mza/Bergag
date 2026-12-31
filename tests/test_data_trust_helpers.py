"""Unit tests for pure Data Trust helpers (Task 2 — zero DB side effects)."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.engine.data_trust import (
    AO_PLACEHOLDER_WINNER,
    build_data_trust_summary,
    classify_amount_status,
    classify_source_evidence,
    classify_winner_identity,
    compute_count_and_value_shares,
    compute_priced_average,
    normalize_optional_float,
    published_award_amount,
)


def test_amount_status_classification_and_decimal_handling():
    # 1. Positive published amount (Decimal & rounding)
    res_pub = classify_amount_status(Decimal("125000.456"))
    assert res_pub["status"] == "published"
    assert res_pub["published_amount"] == 125000.46
    assert res_pub["eligible_for_published_stats"] is True
    assert published_award_amount(Decimal("125000.456")) == 125000.46

    # 2. Explicitly unpublished amount (0.00 under Award convention, no estimate)
    res_unpub = classify_amount_status(Decimal("0.00"))
    assert res_unpub["status"] == "unpublished"
    assert res_unpub["published_amount"] is None
    assert res_unpub["eligible_for_published_stats"] is False

    # 2b. Zero when zero_means_unpublished=False stays unknown (never assumes unpublished)
    res_zero_unknown = classify_amount_status(Decimal("0.00"), zero_means_unpublished=False)
    assert res_zero_unknown["status"] == "unknown"
    assert res_zero_unknown["published_amount"] is None

    # 3. Estimate available but published amount missing / 0.00
    res_est_only = classify_amount_status(None, Decimal("900000.00"))
    assert res_est_only["status"] == "estimated"
    assert res_est_only["published_amount"] is None
    assert res_est_only["estimated_amount"] == 900000.0
    assert res_est_only["eligible_for_published_stats"] is False

    # 4. Published amount and estimate both present (never overwrites published with estimate)
    res_both = classify_amount_status(Decimal("850000.00"), Decimal("1000000.00"))
    assert res_both["status"] == "published"
    assert res_both["published_amount"] == 850000.0
    assert res_both["estimated_amount"] == 1000000.0

    # 5. Missing amount and missing estimate (must NOT become 0)
    res_missing = classify_amount_status(None, None)
    assert res_missing["status"] == "unknown"
    assert res_missing["published_amount"] is None
    assert normalize_optional_float(None) is None
    assert normalize_optional_float("") is None

    # 6. Invalid / negative amount
    res_neg = classify_amount_status(Decimal("-150.00"), Decimal("200.00"))
    assert res_neg["status"] == "invalid"
    assert res_neg["published_amount"] is None
    assert res_neg["eligible_for_published_stats"] is False


def test_ao_classification_signals_and_conflicts():
    # 7a. Tender.source_type == 'ao'
    ev1 = classify_source_evidence(tender_source_type="ao")
    assert ev1["source_type"] == "ao"
    assert ev1["classification_reason"] == "tender_source_type_ao"
    assert ev1["conflict"] is False

    # 7b. compound_ref_key LIKE 'AO:%'
    ev2 = classify_source_evidence(compound_ref_key="AO:1068769")
    assert ev2["source_type"] == "ao"
    assert ev2["classification_reason"] == "compound_ref_key_ao_prefix"
    assert ev2["conflict"] is False

    # 7c. Synthetic AO portal_id >= 10_000_000_000
    ev3 = classify_source_evidence(tender_id=10_001_068_769)
    assert ev3["source_type"] == "ao"
    assert ev3["classification_reason"] == "synthetic_ao_portal_id"
    assert ev3["conflict"] is False

    # 8a. Conflicting signals: Tender says 'bdc' while compound_ref_key says 'AO:'
    ev_conflict_1 = classify_source_evidence(tender_source_type="bdc", compound_ref_key="AO:555")
    assert ev_conflict_1["source_type"] == "ao"
    assert ev_conflict_1["conflict"] is True
    assert ev_conflict_1["verification_status"] == "needs_review"

    # 8b. Conflicting signal: BDC > 500,000 MAD Art. 91 ceiling
    ev_conflict_2 = classify_source_evidence(tender_source_type="bdc", amount_ttc=Decimal("750000.00"))
    assert ev_conflict_2["source_type"] == "bdc"
    assert ev_conflict_2["conflict"] is True
    assert ev_conflict_2["conflict_reason"] == "bdc_above_art91_ceiling"
    assert ev_conflict_2["verification_status"] == "needs_review"


def test_averages_shares_winner_identity_and_trust_summary():
    # 9. Empty dataset coverage (no divide-by-zero)
    empty_avg = compute_priced_average([])
    assert empty_avg == {"total_mad": 0.0, "priced_count": 0, "avg_mad": None}
    empty_shares = compute_count_and_value_shares(part_count=0, total_count=0, part_mad=0, total_mad=0)
    assert empty_shares == {"share_count_pct": 0.0, "share_mad_pct": 0.0}

    # 10. Priced-only average denominator (excludes None, 0, and negative)
    avg_res = compute_priced_average([Decimal("200000.00"), Decimal("0.00"), None, Decimal("-50"), Decimal("400000.00")])
    assert avg_res["priced_count"] == 2
    assert avg_res["total_mad"] == 600000.0
    assert avg_res["avg_mad"] == 300000.0

    # 11. Count share and value share use independent denominators
    shares = compute_count_and_value_shares(part_count=3, total_count=10, part_mad=Decimal("100000"), total_mad=Decimal("500000"))
    assert shares["share_count_pct"] == 30.0
    assert shares["share_mad_pct"] == 20.0

    # Winner identity classification
    assert classify_winner_identity(AO_PLACEHOLDER_WINNER)["winner_status"] == "placeholder"
    assert classify_winner_identity("L'offre la moins disante")["winner_status"] == "criterion_or_invalid"
    w_ok = classify_winner_identity("OMNI DATA SARL")
    assert w_ok["eligible_for_leaderboard"] is True
    assert w_ok["canonical_key"] == "omnidata"

    # Full summary check
    now = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
    summary = build_data_trust_summary(
        [
            {"amount_ttc": Decimal("500000"), "winner_name": "TECH SA", "tender_source_type": "ao"},
            {"amount_ttc": Decimal("0"), "estimation_mad": Decimal("900000"), "winner_name": AO_PLACEHOLDER_WINNER, "compound_ref_key": "AO:2"},
            {"amount_ttc": Decimal("0"), "winner_name": "ALPHA SARL", "compound_ref_key": "AO:3"},
        ],
        source_type="ao",
        last_ingested_at=now - timedelta(hours=4),
        latest_publication_at=now - timedelta(days=1),
        now_utc=now,
    )
    assert summary["coverage"]["total_count"] == 3
    assert summary["coverage"]["published_amount_count"] == 1
    assert summary["coverage"]["estimated_amount_count"] == 1
    assert summary["coverage"]["unpublished_amount_count"] == 1
    assert summary["coverage"]["priced_ratio_pct"] == pytest.approx(33.3, abs=0.1)
    assert summary["coverage"]["identified_winner_count"] == 2
    assert summary["coverage"]["unidentified_winner_count"] == 1
    assert summary["freshness"]["status"] == "current"
    assert summary["quality"]["status"] == "partial"
    assert summary["methodology"]["average_denominator"] == "published_amount_count"


def test_is_portal_test_record_detects_tgr_sandbox_notices():
    from src.engine.data_trust import (
        is_portal_test_record,
        non_test_award_sql_clause,
        non_test_tender_sql_clause,
    )
    from src.ingestion.utils import is_non_company_winner

    # Real TGR sandbox notices observed on marchespublics.gov.ma (#401888, #401887)
    assert is_portal_test_record(reference="TEST/TEST2", title="TEST NE PAS REPONDRE", buyer_name="TESTPDCP", winner_name="TESTAE") is True
    assert is_portal_test_record(reference="TEST/TEST", title="TEST ne pas reponds") is True
    assert is_portal_test_record(buyer_name="TESTPDCP") is True
    assert is_portal_test_record(winner_name="TESTAE") is True
    assert is_portal_test_record(title="TEST") is True
    assert is_non_company_winner("TESTAE") is True

    # Real Moroccan procurement notices containing 'test' MUST NOT be flagged
    assert is_portal_test_record(reference="BC 42/2026", title="Achat de tests rapides médicaux", buyer_name="CHU Ibn Sina") is False
    assert is_portal_test_record(reference="12/2026/DPA", title="Tests et essais de laboratoire géotechnique", buyer_name="DPA Beni Mellal", winner_name="LABO TEST MAROC SARL") is False
    assert is_portal_test_record(reference="05/2026", title="Test de pression et contrôle des réseaux d'eau") is False

    # SQL predicates target the expected table alias
    assert "t.reference" in non_test_tender_sql_clause("t")
    assert "NE PAS REPOND" in non_test_tender_sql_clause("t")
    assert "TESTPDCP" in non_test_award_sql_clause("a")
    assert "TESTAE" in non_test_award_sql_clause("a")
