"""Unit tests for Blueprint v3 Sprint 1 Phase A — Containment (A-1, A-2, A-3)."""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import uuid
import zipfile

from src.engine.agent.analysis_bridge import (
    build_analysis_opening_brief,
    classify_offer_scope,
    extract_compact_analysis_digest,
    inspect_archive_coverage,
    resolve_run_safety_status,
)
from src.engine.ai_runner import estimate_cost_usd, merge_runtime_config
from src.models.ai_auto import AiAnalysisRun, DEFAULT_AI_RUNTIME_CONFIG


def _make_run(
    *,
    portal_id: int = 10001068769,
    source_type: str = "ao",
    publication_status: str = "REVIEW_REQUIRED",
    verification_status: str = "LEGACY_UNVERIFIED",
    verdict: str = "NO_GO",
    selling_ttc: float = 803322.73,
    result_extra: dict | None = None,
) -> SimpleNamespace:
    rj = {
        "opportunity": {
            "reference": "17/2026",
            "title": "Maintenance et renouvellement licences gouvernance des données",
            "buyer": "Cour des Comptes",
            "delivery_location": "RABAT",
            "submission_deadline": "2026-12-25T11:00:00+00:00",
        },
        "decision": {
            "verdict": verdict,
            "priority_tier": "P4",
            "confidence": "MEDIUM",
            "one_sentence_recommendation": "Ne pas participer.",
            "critical_blockers": [{"detail": "BPDE absent des pièces lues"}],
        },
        "commercial_analysis": {
            "recommended_price": {
                "selling_price_ht": round(selling_ttc / 1.2, 2),
                "selling_price_ttc": selling_ttc,
                "full_cost_ht": 502076.71,
                "margin_pct": 25.0,
            },
            "expected_value": 27518.15,
            "line_costs": [],
        },
        "meta": {"data_completeness": "PARTIAL"},
    }
    if result_extra:
        rj.update(result_extra)
    return SimpleNamespace(
        id=uuid.uuid4(),
        portal_id=portal_id,
        source_type=source_type,
        schema_version="3.0",
        model="gemini-3.5-flash-lite",
        publication_status=publication_status,
        verification_status=verification_status,
        gate_results_json=None,
        created_at=datetime(2026, 12, 22, 0, 39, tzinfo=timezone.utc),
        result_json=rj,
    )


def test_a1_ai_analysis_run_has_separated_status_columns():
    cols = set(AiAnalysisRun.__table__.columns.keys())
    assert "publication_status" in cols
    assert "verification_status" in cols
    assert "gate_results_json" in cols
    assert "snapshot_sha256" in cols
    assert AiAnalysisRun.__table__.columns["publication_status"].default.arg == "DRAFT"
    assert AiAnalysisRun.__table__.columns["verification_status"].default.arg == "CURRENT"


def test_a2_archive_coverage_detects_unread_pdf_and_xlsx_ignoring_model_files_read(tmp_path: Path):
    zpath = tmp_path / "tender_10001068769.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("RC AOON 17-2026.pdf", b"%PDF")
        zf.writestr("CPS RECTIFIE AOON N°17-2026.pdf", b"%PDF")
        zf.writestr("BP A REMPLIR AOON N°17 2026.xlsx", b"PK")

    # Model falsely claims all files were read in stage1, but only RC is in dce_chunks
    cov = inspect_archive_coverage(
        10001068769,
        {"coverage": {"files_read": ["RC AOON 17-2026.pdf", "CPS RECTIFIE AOON N°17-2026.pdf"]}},
        indexed_files=["RC AOON 17-2026.pdf"],
        zip_path=zpath,
    )
    assert cov["archive_accounting_ok"] is False
    assert "CPS RECTIFIE AOON N°17-2026.pdf" in cov["unread_zip_files"]
    assert "BP A REMPLIR AOON N°17 2026.xlsx" in cov["unsupported_files"]
    assert len(cov["coverage_warnings"]) == 2


def test_a2_opening_brief_and_digest_hide_unverified_price_and_warn_on_legacy(tmp_path: Path):
    zpath = tmp_path / "tender_10001068769.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("RC AOON 17-2026.pdf", b"%PDF")
        zf.writestr("BP A REMPLIR AOON N°17 2026.xlsx", b"PK")

    run = _make_run(publication_status="REVIEW_REQUIRED", verification_status="LEGACY_UNVERIFIED")
    digest = extract_compact_analysis_digest(
        run, portal_id=10001068769, source_type="ao", indexed_files=["RC AOON 17-2026.pdf"], zip_path=zpath
    )
    assert digest["publication_status"] == "REVIEW_REQUIRED"
    assert digest["verification_status"] == "LEGACY_UNVERIFIED"
    assert digest["is_unverified"] is True
    assert digest["price_visible"] is False
    assert digest["recommended_price"] is None
    assert digest["expected_value"] is None
    assert "BP A REMPLIR AOON N°17 2026.xlsx" in digest["unsupported_files"]

    brief = build_analysis_opening_brief(
        run,
        portal_id=10001068769,
        source_type="ao",
        indexed_files=["RC AOON 17-2026.pdf"],
        zip_path=zpath,
    )
    assert "PROVISOIRE" in brief
    assert "LEGACY_UNVERIFIED" in brief
    assert "BP A REMPLIR AOON N°17 2026.xlsx" in brief
    assert "803 322" not in brief
    assert "masqué" in brief.lower()


def test_a2_approved_complete_run_allows_price_visibility(tmp_path: Path):
    zpath = tmp_path / "tender_1.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("RC.pdf", b"%PDF")
    cov = inspect_archive_coverage(1, {}, indexed_files=["RC.pdf"], zip_path=zpath)
    run = _make_run(portal_id=1, publication_status="APPROVED", verification_status="REVALIDATED")
    safety = resolve_run_safety_status(run, cov)
    assert safety["is_unverified"] is False
    assert safety["price_visible"] is True


def test_a2_classify_offer_scope_it_platform_not_product():
    miatnra = classify_offer_scope(
        main_category=None,
        title="Mise en place de la plateforme de mesure de la maturité numérique des registres administratifs",
    )
    assert miatnra["code"] == "SERVICE"

    cour = classify_offer_scope(
        main_category=None,
        title="La maintenance des solutions et le renouvellement des licences d’analyse et d’intégration des données, ainsi que l’acquisition d’une solution de gouvernance des données",
    )
    assert cour["code"] in ("SERVICE", "MIXED")
    assert cour["code"] != "PRODUCT"


def test_a3_config_defaults_and_gemini_35_flash_lite_pricing():
    assert DEFAULT_AI_RUNTIME_CONFIG["ao_award_regime"] == "unknown"
    assert DEFAULT_AI_RUNTIME_CONFIG["pricing_table_version"] == "2026-12-28"
    assert DEFAULT_AI_RUNTIME_CONFIG["price_in_per_1m"]["gemini-3.5-flash-lite"] == 0.30
    assert DEFAULT_AI_RUNTIME_CONFIG["price_out_per_1m"]["gemini-3.5-flash-lite"] == 2.50

    cfg = merge_runtime_config({})
    # Verified Douanes token reconciliation: 27,280 in / 2,342 out -> ~$0.014039
    cost = estimate_cost_usd("gemini-3.5-flash-lite", 27280, 2342, 0, cfg)
    assert abs(cost - 0.014039) < 0.0002
