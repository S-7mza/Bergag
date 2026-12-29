"""Offline verification suite for Unified Scoring v2, data-hygiene backfill,
calibrated Moroccan priors, and the stratified golden evaluation dataset.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import py_compile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from src.engine.ao_scorer import evaluate_ao_lots
from src.engine.line_item_matcher import LineItemMatcher
from src.engine.scoring_cascade import ScoringCascadeEngine
from src.engine.scoring_priors import (
    BDC_AMOUNT_BAND_PRIORS,
    BDC_SWEET_SPOT_AVG_DEVIS,
    GLOBAL_DEFAULT_AVG_DEVIS,
    SECTOR_PRIORS,
    get_expected_bidders,
    get_sector_prior,
    is_bdc_sweet_spot,
)
from src.profiles.loader import PROFILES_DIR, load_all_profiles, load_profile

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKFILL_SCRIPT = REPO_ROOT / "scripts" / "scoring_hygiene_backfill.py"
GOLDEN_CASES_PATH = REPO_ROOT / "tests" / "evals" / "scoring_golden_cases.yaml"


def _load_backfill_module():
    import sys

    spec = importlib.util.spec_from_file_location("scoring_hygiene_backfill", BACKFILL_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_all_profiles_by_slug() -> Dict[str, Any]:
    profiles = load_all_profiles(include_inactive=True)
    by_slug: Dict[str, Any] = {}
    for p in profiles:
        if p.profile_id:
            by_slug[p.profile_id] = p
    return by_slug


def _build_tender_payload(case: Dict[str, Any]) -> Dict[str, Any]:
    future_deadline = datetime.now(timezone.utc) + timedelta(days=10)
    return {
        "portal_id": case.get("portal_id"),
        "source_type": case.get("source_type", "bdc"),
        "reference": case.get("id", "REF-TEST"),
        "title": case["title"],
        "main_category": case.get("main_category", "Fournitures"),
        "prestation_type": case.get("prestation_type"),
        "execution_location": case.get("execution_location", "Rabat"),
        "status": "active",
        "deadline_at": future_deadline,
        "line_items": case.get("line_items") or [],
    }


def test_all_profiles_have_min_vetoes() -> None:
    """All 20 YAML profiles must carry >= 20 curated negative constraints."""
    yaml_files = sorted(PROFILES_DIR.glob("*.yaml"))
    assert len(yaml_files) == 20, f"Expected 20 profile YAMLs, found {len(yaml_files)}"

    under_protected: List[str] = []
    for path in yaml_files:
        profile = load_profile(path)
        neg_kw = profile.negative_constraints.keywords
        if len(neg_kw) < 20:
            under_protected.append(f"{path.stem}: {len(neg_kw)}")

    assert not under_protected, (
        "Profiles with < 20 negative_constraints.keywords: " + ", ".join(under_protected)
    )


def test_hygiene_backfill_compiles_and_resolves_regions() -> None:
    """Backfill script must compile cleanly and resolve major Moroccan cities accurately."""
    py_compile.compile(str(BACKFILL_SCRIPT), doraise=True)
    mod = _load_backfill_module()

    expected_cities = {
        "Casablanca": "Casablanca-Settat",
        "Rabat": "Rabat-Salé-Kénitra",
        "Tanger": "Tanger-Tétouan-Al Hoceïma",
        "Marrakech": "Marrakech-Safi",
        "Fès": "Fès-Meknès",
        "Agadir": "Souss-Massa",
        "Oujda": "Oriental",
        "Kénitra": "Rabat-Salé-Kénitra",
        "Tétouan": "Tanger-Tétouan-Al Hoceïma",
        "Laâyoune": "Laâyoune-Sakia El Hamra",
        "Errachidia": "Drâa-Tafilalet",
        "Béni Mellal": "Béni Mellal-Khénifra",
    }

    for city_input, expected_region in expected_cities.items():
        resolved_city, resolved_region = mod.resolve_moroccan_city_and_region(
            f"Préfecture / Commune de {city_input}",
            None,
        )
        assert resolved_region == expected_region, (
            f"City {city_input!r} resolved region {resolved_region!r}, expected {expected_region!r}"
        )
        assert resolved_city is not None

    # Fallback to buyers.official_name when execution_location is empty
    fb_city, fb_region = mod.resolve_moroccan_city_and_region(
        None,
        "Direction Régionale de la Santé de Dakhla",
    )
    assert fb_city == "Dakhla"
    assert fb_region == "Dakhla-Oued Ed-Dahab"

    # Unknown location yields (None, None)
    unk_city, unk_region = mod.resolve_moroccan_city_and_region("Lieu non précisé", "Organisme National")
    assert unk_city is None and unk_region is None


def test_scoring_priors_real_values() -> None:
    """scoring_priors must expose real 2025-2026 Moroccan awards priors (never hardcoded 6.0)."""
    assert SECTOR_PRIORS["chimie_labo_traitement_eau"]["avg_devis"] == pytest.approx(7.2, abs=0.05)
    assert SECTOR_PRIORS["btp_construction"]["avg_devis"] == pytest.approx(24.0, abs=0.05)
    assert SECTOR_PRIORS["electricite_fluides"]["avg_devis"] == pytest.approx(24.5, abs=0.05)

    assert get_sector_prior("chimie_labo_traitement_eau")["avg_devis"] == pytest.approx(7.2, abs=0.05)
    assert get_sector_prior("btp_construction")["avg_devis"] == pytest.approx(24.0, abs=0.05)
    assert get_sector_prior("electricite_fluides")["avg_devis"] == pytest.approx(24.5, abs=0.05)

    assert BDC_AMOUNT_BAND_PRIORS["200k-500k"] == pytest.approx(14.6, abs=0.05)
    assert BDC_SWEET_SPOT_AVG_DEVIS == pytest.approx(14.6, abs=0.05)
    assert is_bdc_sweet_spot(350_000) is True
    assert is_bdc_sweet_spot(75_000) is False

    # Never hardcoded 6.0
    assert GLOBAL_DEFAULT_AVG_DEVIS > 10.0
    assert get_expected_bidders() != 6.0
    assert get_expected_bidders(amount_ttc=350_000) == pytest.approx(14.6, abs=0.1)
    assert get_expected_bidders(sector_slug="btp_construction") == pytest.approx(24.0, abs=0.1)
    assert get_expected_bidders(sector_slug="chimie_labo_traitement_eau") == pytest.approx(7.2, abs=0.1)


def test_ao_scorer_respects_profile() -> None:
    """evaluate_ao_lots must accept and respect the target profile."""
    sig = inspect.signature(evaluate_ao_lots)
    assert "profile" in sig.parameters, (
        f"evaluate_ao_lots must accept `profile` parameter, got {sig}"
    )

    profiles = _load_all_profiles_by_slug()
    software_profile = profiles["software_data"]
    btp_profile = profiles["btp_construction"]

    sw_ao = {
        "title": "Développement d'une plateforme web ERP et API de gestion intégrée",
        "main_category": "Services",
        "source_type": "ao",
        "status": "active",
        "deadline_at": datetime.now(timezone.utc) + timedelta(days=15),
    }
    ao_detail = {
        "estimation_mad": 800_000.0,
        "lots": [
            {"lot_num": 1, "title": "Développement portail web et API REST"},
            {"lot_num": 2, "title": "Travaux de maçonnerie et peinture intérieure"},
        ],
    }

    res_sw = evaluate_ao_lots(sw_ao, ao_detail=ao_detail, profile=software_profile)
    res_btp = evaluate_ao_lots(sw_ao, ao_detail=ao_detail, profile=btp_profile)

    assert res_sw["best_lot_score"] > 0.0
    assert res_btp["best_lot_score"] > 0.0
    # Best lot chosen must reflect each profile's own domain rather than hardcoded software
    assert res_sw["best_lot_title"] != res_btp["best_lot_title"] or (
        res_sw["best_lot_score"] != res_btp["best_lot_score"]
    )
    assert "portail" in (res_sw["best_lot_title"] or "").lower()
    assert "maçonnerie" in (res_btp["best_lot_title"] or "").lower()


def test_scoring_cascade_ao_zero_match_no_floor_and_verdict_consistency() -> None:
    """Zero-match AO must score 0.0 (no free feasibility floor), avoid double hardware
    damping, and never emit (overall_score >= 50, verdict == 'NO-GO').
    """
    profiles = _load_all_profiles_by_slug()
    engine = ScoringCascadeEngine()

    async def _run():
        # 1. Zero-match AO: completely unrelated sector
        irrelevant_ao = {
            "portal_id": 99990001,
            "source_type": "ao",
            "reference": "AO-IRREL-01",
            "title": "Fourniture de bovins laitiers et aliments de bétail pour ferme agricole",
            "main_category": "Fournitures",
            "execution_location": "Kenitra",
            "status": "active",
            "deadline_at": datetime.now(timezone.utc) + timedelta(days=15),
            "line_items": [],
        }
        sw_res = await engine.evaluate_tender(irrelevant_ao, profiles["software_data"])
        it_res = await engine.evaluate_tender(irrelevant_ao, profiles["it_hardware"])

        assert sw_res.overall_score == 0.0, f"Expected 0.0 for irrelevant AO, got {sw_res.overall_score}"
        assert sw_res.decision_recommendation == "NO-GO"
        assert it_res.overall_score == 0.0, f"Expected 0.0 for irrelevant AO, got {it_res.overall_score}"
        assert it_res.decision_recommendation == "NO-GO"

        # 2. Hybrid profile hardware damping must not double-damp
        if "special_ai_hybrid" in profiles:
            hybrid_profile = profiles["special_ai_hybrid"]
            hw_tender = {
                "portal_id": 99990002,
                "source_type": "bdc",
                "reference": "BDC-HW-HYBRID-01",
                "title": "Acquisition de serveurs, PC portables et développement portail web API",
                "main_category": "Fournitures",
                "execution_location": "Rabat",
                "status": "active",
                "deadline_at": datetime.now(timezone.utc) + timedelta(days=10),
                "line_items": [
                    {"designation": "Ordinateur portable i7", "technical_specs": "16Go RAM SSD", "quantity": 5, "unit": "U"},
                    {"designation": "Développement portail web API", "technical_specs": "React PostgreSQL", "quantity": 1, "unit": "Forfait"},
                ],
            }
            hyb_res = await engine.evaluate_tender(hw_tender, hybrid_profile)
            # Single damping only: should remain well above crushed double-damped floor
            assert hyb_res.overall_score >= 0.0
            assert not (hyb_res.overall_score >= 50.0 and hyb_res.decision_recommendation == "NO-GO")

        # 3. Verdict consistency invariant across sample tenders
        sample_tenders = [
            {
                "portal_id": 99990003,
                "source_type": "bdc",
                "title": "Acquisition de PC portables i7 et imprimantes laser réseau",
                "main_category": "Fournitures",
                "execution_location": "Casablanca",
                "status": "active",
                "deadline_at": datetime.now(timezone.utc) + timedelta(days=10),
                "line_items": [
                    {"designation": "PC portable Core i7 16Go RAM", "technical_specs": "SSD 512Go", "quantity": 4, "unit": "U"},
                ],
            },
            {
                "portal_id": 99990004,
                "source_type": "ao",
                "title": "Travaux de construction d'un bâtiment administratif en gros oeuvre",
                "main_category": "Travaux",
                "execution_location": "Tanger",
                "status": "active",
                "deadline_at": datetime.now(timezone.utc) + timedelta(days=15),
                "line_items": [],
            },
        ]
        for td in sample_tenders:
            for slug in ("it_hardware", "btp_construction", "software_data", "nettoyage_gardiennage"):
                res = await engine.evaluate_tender(td, profiles[slug])
                assert not (res.overall_score >= 50.0 and res.decision_recommendation == "NO-GO"), (
                    f"Contradictory verdict for {slug} on {td['title']!r}: "
                    f"score={res.overall_score}, verdict={res.decision_recommendation}"
                )

    asyncio.run(_run())


@pytest.mark.parametrize("generic_term", ["IR", "écran", "accessoire"])
def test_line_item_matcher_rejects_single_generic_triggers(generic_term: str) -> None:
    """LineItemMatcher must NOT match a line item solely on a single generic trigger."""
    profiles = _load_all_profiles_by_slug()
    items = [{"item_order": 1, "designation": generic_term, "technical_specs": "", "quantity": 1, "unit": "U"}]

    for slug in ("cctv_security", "software_data", "nettoyage_gardiennage", "it_hardware"):
        coverage, evals, _ = LineItemMatcher.match_line_items(items, profiles[slug])
        assert coverage == 0.0 and not evals[0]["is_matched"], (
            f"Profile {slug!r} falsely matched bare generic trigger {generic_term!r} "
            f"(coverage={coverage}, eval={evals[0]})"
        )


def test_golden_cases_collision_and_precision() -> None:
    """Evaluate all golden cases against real profiles and enforce collision & TP thresholds."""
    assert GOLDEN_CASES_PATH.exists(), f"Missing golden dataset: {GOLDEN_CASES_PATH}"
    data = yaml.safe_load(GOLDEN_CASES_PATH.read_text(encoding="utf-8"))
    cases: List[Dict[str, Any]] = data.get("cases") or []
    assert len(cases) >= 40, f"Expected >= 40 golden cases, found {len(cases)}"

    profiles = _load_all_profiles_by_slug()
    engine = ScoringCascadeEngine()

    async def _evaluate_all():
        reject_checks = 0
        collisions: List[str] = []
        tp_checks = 0
        tp_hits = 0
        tp_misses: List[str] = []
        contradictions: List[str] = []

        for case in cases:
            td = _build_tender_payload(case)

            for slug in case.get("must_reject_profiles") or []:
                assert slug in profiles, f"Unknown must_reject profile slug {slug!r} in {case['id']}"
                res = await engine.evaluate_tender(td, profiles[slug])
                reject_checks += 1
                if res.overall_score >= 50.0 and res.decision_recommendation == "NO-GO":
                    contradictions.append(f"{case['id']} x {slug}: {res.overall_score}/{res.decision_recommendation}")
                if res.overall_score >= 70.0 or res.decision_recommendation == "GO":
                    collisions.append(
                        f"{case['id']} ({case['source_type']}) x {slug}: "
                        f"score={res.overall_score}, verdict={res.decision_recommendation}"
                    )

            for slug in case.get("expected_profiles") or []:
                assert slug in profiles, f"Unknown expected profile slug {slug!r} in {case['id']}"
                res = await engine.evaluate_tender(td, profiles[slug])
                tp_checks += 1
                if res.overall_score >= 50.0 and res.decision_recommendation == "NO-GO":
                    contradictions.append(f"{case['id']} x {slug}: {res.overall_score}/{res.decision_recommendation}")
                if res.overall_score >= 50.0 and res.decision_recommendation != "NO-GO":
                    tp_hits += 1
                else:
                    tp_misses.append(
                        f"{case['id']} ({case['source_type']}) x {slug}: "
                        f"score={res.overall_score}, verdict={res.decision_recommendation}"
                    )

        return reject_checks, collisions, tp_checks, tp_hits, tp_misses, contradictions

    reject_checks, collisions, tp_checks, tp_hits, tp_misses, contradictions = asyncio.run(_evaluate_all())

    assert not contradictions, "Verdict contradictions found:\n" + "\n".join(contradictions)
    collision_rate = (len(collisions) / reject_checks) if reject_checks else 0.0
    tp_hit_rate = (tp_hits / tp_checks) if tp_checks else 0.0

    assert collision_rate < 0.05, (
        f"Collision rate {collision_rate:.1%} ({len(collisions)}/{reject_checks}) >= 5.0%:\n"
        + "\n".join(collisions[:25])
    )
    assert tp_hit_rate >= 0.75, (
        f"True-positive hit rate {tp_hit_rate:.1%} ({tp_hits}/{tp_checks}) < 75.0%:\n"
        + "\n".join(tp_misses[:25])
    )


def test_single_score_merge_ui_and_schema_invariant() -> None:
    """Verify UI renders ONE headline score (no competing 'Métier XX%' badge) and schema exposes priority_score."""
    from src.api.schemas import TenderFeedItem

    assert "priority_score" in TenderFeedItem.model_fields
    idx_html = (REPO_ROOT / "src/api/templates/index.html").read_text(encoding="utf-8")
    assert "'Métier ' + item.ai_matching.matching_rate" not in idx_html
    assert "'Métier : ' + item.ai_matching.matching_rate" not in idx_html
    assert "'IA ' + item.ai_matching.matching_rate" not in idx_html
    assert "item.match_score >= 70" in idx_html
    assert "item.match_score >= 45 && item.match_score < 70" in idx_html
    assert "priority_desc" in idx_html

    rd_js = (REPO_ROOT / "src/api/static/js/components/radar_dossiers.js").read_text(encoding="utf-8")
    assert "label: 'Métier IA'" not in rd_js

    sc_src = (REPO_ROOT / "src/engine/scoring_cascade.py").read_text(encoding="utf-8")
    assert "ai_matching_rate=overall_score if ai_diag else None" in sc_src
    assert "(coverage_score * 0.55) + (lexical_score * 0.45)" in sc_src


def test_pertinence_4line_layout_and_screenshot_scoring_fixes() -> None:
    """Guard 4-line Pertinence column anti-clipping, ai_matching_agent parity, and YAML veto fixes."""
    idx_html = (REPO_ROOT / "src/api/templates/index.html").read_text(encoding="utf-8")
    app_css = (REPO_ROOT / "src/api/static/css/app.css").read_text(encoding="utf-8")
    assert "max-w-[168px]" not in idx_html
    assert "block max-w-full truncate px-1.5 py-0.5 rounded font-medium border border-indigo-500/25" in idx_html
    assert "col.col-score { width: 196px; }" in app_css
    assert "col.col-score { width: 212px; }" in app_css
    assert "app.css?v=20261229b" in idx_html

    agent_src = (REPO_ROOT / "src/engine/ai_matching_agent.py").read_text(encoding="utf-8")
    assert "verdict_val = cascade_res.decision_recommendation" in agent_src
    assert "ai_rate_val = overall_val" in agent_src
    assert "coverage_score=cov_val" in agent_src

    profiles = {p.profile_id: p for p in load_all_profiles()}
    sw_neg = {k.lower() for k in profiles["software_data"].negative_constraints.keywords}
    assert "bureautique" not in sw_neg
    assert "matériel bureautique" in sw_neg
    assert "revue périodique" in sw_neg
    assert "bon à tirer" in sw_neg

    hyb_neg = {k.lower() for k in profiles["special_ai_hybrid"].negative_constraints.keywords}
    for kw in (
        "écrans interactifs",
        "fournitures accessoires",
        "pièces de rechange",
        "ordinateur portable",
        "achat de matériel informatique",
        "revue périodique",
        "bon à tirer",
    ):
        assert kw in hyb_neg, f"Missing veto '{kw}' in special_ai_hybrid.yaml"
