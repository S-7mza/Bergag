import ast
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.engine.data_trust import (
    classify_amount_status,
    evaluate_art91_individual_bdc,
    is_coverage_sufficient_for_art91,
)
from src.ingestion.coverage import record_source_coverage
from src.models.tender import Award, SourceCoverageLedger


def test_migration_022_contract_and_model_fields():
    mig_path = Path("alembic/versions/022_art91_coverage_and_tax_basis.py")
    assert mig_path.exists()
    source = mig_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assigns = {}
    funcs = set()
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and isinstance(node.value, ast.Constant):
            assigns[node.target.id] = node.value.value
        elif isinstance(node, ast.FunctionDef):
            funcs.add(node.name)
    assert assigns.get("revision") == "022_art91_coverage_and_tax_basis"
    assert assigns.get("down_revision") == "021_award_provenance"
    assert {"upgrade", "downgrade"}.issubset(funcs)
    assert hasattr(Award, "tax_basis")
    assert hasattr(Award, "record_lifecycle_status")
    assert hasattr(SourceCoverageLedger, "source_family")
    assert hasattr(SourceCoverageLedger, "coverage_status")


def test_art91_individual_bdc_exact_boundaries():
    b1 = evaluate_art91_individual_bdc(499_999.99, tax_basis="ttc")
    assert b1["assessment"] == "compliant"
    assert b1["exceeds_ceiling"] is False

    b2 = evaluate_art91_individual_bdc(500_000.00, tax_basis="ttc")
    assert b2["assessment"] == "compliant"
    assert b2["exceeds_ceiling"] is False

    b3 = evaluate_art91_individual_bdc(500_000.01, tax_basis="ttc")
    assert b3["assessment"] == "exceeds_ceiling"
    assert b3["exceeds_ceiling"] is True


def test_art91_excludes_ht_unknown_estimated_and_inactive_records():
    for kwargs, expected_reason in [
        ({"tax_basis": "ht"}, "tax_basis_ht"),
        ({"tax_basis": "unknown"}, "tax_basis_unknown"),
        ({"tax_basis": None}, "tax_basis_unknown"),
        ({"tax_basis": "ttc", "amount_status": "estimated"}, "unknown"),
        ({"tax_basis": "ttc", "record_lifecycle_status": "cancelled"}, "cancelled"),
        ({"tax_basis": "ttc", "record_lifecycle_status": "superseded"}, "superseded"),
        ({"tax_basis": "ttc", "record_lifecycle_status": "duplicate"}, "duplicate"),
        ({"tax_basis": "ttc", "award_status": "Annulé"}, "cancelled"),
    ]:
        res = evaluate_art91_individual_bdc(550_000.00, **kwargs)
        assert res["assessment"] == "not_assessable"
        assert res["exceeds_ceiling"] is None
        assert res["exclusion_reason"] == expected_reason

    est_cls = classify_amount_status(0.0, 400_000.0, tax_basis="ttc")
    assert est_cls["eligible_for_art91_ttc"] is False
    assert est_cls["art91_exclusion_reason"] == "estimated"


def test_coverage_sufficiency_gate():
    empty = is_coverage_sufficient_for_art91([], fiscal_year=2026)
    assert empty["sufficient"] is False
    assert "Non trouvé dans les sources collectées" in empty["reason"]

    partial = is_coverage_sufficient_for_art91(
        [{"source_family": "bdc_results", "fiscal_year": 2026, "coverage_status": "partial", "pages_failed": 2}],
        fiscal_year=2026,
    )
    assert partial["sufficient"] is False
    assert partial["status"] == "partial"

    ok = is_coverage_sufficient_for_art91(
        [{"source_family": "bdc_results", "fiscal_year": 2026, "coverage_status": "complete", "pages_failed": 0}],
        fiscal_year=2026,
    )
    assert ok["sufficient"] is True
    assert ok["status"] == "complete"


@pytest.mark.asyncio
async def test_record_source_coverage_upsert():
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    res_none = MagicMock()
    res_none.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=res_none)

    row = await record_source_coverage(
        session,
        source_family="bdc_results",
        fiscal_year=2026,
        pages_fetched=10,
        pages_failed=0,
        records_collected=120,
        coverage_status="complete",
    )
    assert row.source_family == "bdc_results"
    assert row.fiscal_year == 2026
    assert row.coverage_status == "complete"
    assert row.pages_fetched == 10
    assert row.records_collected == 120
