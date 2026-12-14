from datetime import datetime, timezone

from src.engine.buyer_radar import compute_art91_monitor


def test_compute_art91_monitor_separates_legal_dimensions_and_exclusions():
    dt_2026 = datetime(2026, 6, 15, tzinfo=timezone.utc)
    dt_2025 = datetime(2025, 6, 15, tzinfo=timezone.utc)

    records = [
        # 1) Eligible TTC active 2026, Ord A / Nature IT
        {
            "amount_ttc": 300_000.00,
            "tax_basis": "ttc",
            "record_lifecycle_status": "active",
            "authority_scope_key": "ord_a",
            "legal_nature_code": "nat_it",
            "_pub_dt": dt_2026,
        },
        # 2) Eligible TTC active 2026, Ord A / Nature IT -> total 500,000.00 (compliant!)
        {
            "amount_ttc": 200_000.00,
            "tax_basis": "ttc",
            "record_lifecycle_status": "active",
            "authority_scope_key": "ord_a",
            "legal_nature_code": "nat_it",
            "_pub_dt": dt_2026,
        },
        # 3) Different year (2025) -> must NOT aggregate with 2026
        {
            "amount_ttc": 100_000.00,
            "tax_basis": "ttc",
            "record_lifecycle_status": "active",
            "authority_scope_key": "ord_a",
            "legal_nature_code": "nat_it",
            "_pub_dt": dt_2025,
        },
        # 4) HT -> excluded
        {
            "amount_ttc": 150_000.00,
            "tax_basis": "ht",
            "record_lifecycle_status": "active",
            "authority_scope_key": "ord_a",
            "legal_nature_code": "nat_it",
            "_pub_dt": dt_2026,
        },
        # 5) Cancelled -> excluded
        {
            "amount_ttc": 120_000.00,
            "tax_basis": "ttc",
            "record_lifecycle_status": "cancelled",
            "authority_scope_key": "ord_a",
            "legal_nature_code": "nat_it",
            "_pub_dt": dt_2026,
        },
        # 6) Unresolved legal nature (even if commercial sector_slug is known) -> excluded from legal Art. 91
        {
            "amount_ttc": 90_000.00,
            "tax_basis": "ttc",
            "record_lifecycle_status": "active",
            "sector_slug": "it_hardware",
            "authority_scope_key": "ord_a",
            "legal_nature_code": "unresolved",
            "_pub_dt": dt_2026,
        },
    ]

    # Partial / empty coverage -> remaining_mad must be None
    partial_mon = compute_art91_monitor(records, fiscal_year=2026, coverage_rows=[])
    assert partial_mon["eligible_count"] == 3
    assert partial_mon["excluded_count"] == 3
    assert partial_mon["excluded_counts_by_reason"] == {
        "tax_basis_ht": 1,
        "cancelled": 1,
        "unresolved_mapping": 1,
    }
    assert partial_mon["confirmed_ttc_mad"] == 600_000.00
    assert partial_mon["coverage_sufficient"] is False
    g_2026 = next(g for g in partial_mon["groups"] if g["budget_year"] == 2026)
    assert g_2026["confirmed_ttc_mad"] == 500_000.00
    assert g_2026["exceeds_ceiling"] is False
    assert g_2026["remaining_mad"] is None

    # Complete coverage -> remaining_mad is computed
    full_mon = compute_art91_monitor(
        records,
        fiscal_year=2026,
        coverage_rows=[{"source_family": "bdc_results", "fiscal_year": 2026, "coverage_status": "complete", "pages_failed": 0}],
    )
    assert full_mon["coverage_sufficient"] is True
    g_2026_full = next(g for g in full_mon["groups"] if g["budget_year"] == 2026)
    assert g_2026_full["remaining_mad"] == 0.0
