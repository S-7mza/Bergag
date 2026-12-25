"""Offline unit tests for the self-improving AO JAL rule-distillation engine."""
from __future__ import annotations

from pathlib import Path

from src.ingestion.ao.jal_rules import (
    GoldenCase,
    JalExtraction,
    JalRule,
    JalRuleRegistry,
    TemplateSignature,
    apply_learned_rules,
    check_evidence_anchor,
    extract_deterministic,
    sha256_text,
    validate_safe_regex,
    verify_candidate_rule,
)


def test_redos_and_unsafe_regex_rejected():
    assert validate_safe_regex(r"(.*)+")[0] is False
    assert validate_safe_regex(r"(\s+)+")[0] is False
    assert validate_safe_regex(r"(abc)\1")[0] is False
    assert validate_safe_regex("a" * 350)[0] is False
    assert validate_safe_regex(r"(?P<winner>[A-Z0-9 ]+)\s+(?P<amount>\d[\d\s]+,\d{2})")[0] is True


def test_evidence_anchor_blocks_llm_hallucinations():
    ocr = "RESULTAT DEFINITIF AREP MARRAKECH\nAttributaire # ALPHA TECH SARL >> 450 000,00"
    real = JalExtraction(outcome="attribue", winner_names=["ALPHA TECH SARL"], amount_mad=450000.0, tax_basis="unknown")
    ok_real, reasons_real = check_evidence_anchor(ocr, real)
    assert ok_real is True and reasons_real == []

    fake_winner = JalExtraction(outcome="attribue", winner_names=["IMAGINARY CORP"], amount_mad=450000.0)
    ok_fw, r_fw = check_evidence_anchor(ocr, fake_winner)
    assert ok_fw is False and any("winner_not_in_ocr" in x for x in r_fw)

    fake_amt = JalExtraction(outcome="attribue", winner_names=["ALPHA TECH SARL"], amount_mad=999999.0)
    ok_fa, r_fa = check_evidence_anchor(ocr, fake_amt)
    assert ok_fa is False and any("amount_not_in_ocr" in x for x in r_fa)


def test_golden_corpus_regression_gate_rejects_breaking_rule():
    # Golden case from a different layout that happens to share the two signature words
    golden = [
        GoldenCase(
            tender_id=101,
            ocr_text_sha256="abc",
            ocr_text="RESULTAT DEFINITIF AREP MS\nREAL WINNER SARL === 250 000,00",
            outcome="attribue",
            winner_names=["REAL WINNER SARL"],
            amount_mad=250000.0,
        )
    ]
    trigger_text = "RESULTAT DEFINITIF AREP MS\nNEW WINNER SA === 600 000,00"
    trigger_exp = JalExtraction(outcome="attribue", winner_names=["NEW WINNER SA"], amount_mad=600000.0)

    # Bad rule matches trigger text correctly, but emits wrong winner on golden case
    bad_rule = JalRule(
        rule_id="bad_overbroad_rule",
        template_signature=TemplateSignature(must_contain_all=["resultat definitif", "arep ms"]),
        extraction_strategy="amount_pattern_only",
        winner_pattern=r"(?P<winner>NEW WINNER SA|WRONG)",
        amount_pattern=r"(?P<amount>\d[\d\s]+,\d{2})",
    )
    ver = verify_candidate_rule(bad_rule, trigger_text, trigger_exp, golden)
    assert ver.accepted is False
    assert ver.reason.startswith("golden_regression:")
    assert ver.conflicts[0]["tender_id"] == 101


def test_self_learning_loop_promotes_rule_and_eliminates_third_llm_call(tmp_path: Path):
    reg = JalRuleRegistry(base_dir=tmp_path)

    # Synthetic recurring ministry layout that jal_v3 misses (custom ">>>" marker, no DH/TTC suffix)
    doc1 = "CADRE SPECIAL AREP-MS\nOFFRE RETENUE >>> ALPHA BTP SARL :: 1 250 000,00"
    doc2 = "CADRE SPECIAL AREP-MS\nOFFRE RETENUE >>> BETA ROUTES SA :: 840 500,00"
    doc3 = "CADRE SPECIAL AREP-MS\nOFFRE RETENUE >>> GAMMA GENIE SARL :: 2 100 000,00"

    # Before learning, deterministic extraction misses doc1
    _, ok1, _ = extract_deterministic(doc1, reg.rules)
    assert ok1 is False

    # Teacher proposes a safe declarative rule after inspecting doc1
    exp1 = JalExtraction(outcome="attribue", winner_names=["ALPHA BTP SARL"], amount_mad=1250000.0, tax_basis="unknown")
    rule = JalRule(
        rule_id="arep_ms_arrow_v1",
        template_signature=TemplateSignature(must_contain_all=["cadre special", "offre retenue >>>"]),
        extraction_strategy="regex_table_rows",
        row_pattern=r"OFFRE RETENUE >>>\s*(?P<winner>[A-Z0-9\s.&'-]{3,60}?)\s*::\s*(?P<amount>\d[\d\s]+,\d{2})",
        tax_basis_from_header="unknown",
        created_from_tender_id=1,
    )
    ver = verify_candidate_rule(rule, doc1, exp1, reg.golden_cases)
    assert ver.accepted is True
    reg.register_verified_rule(rule)
    reg.append_golden(GoldenCase(
        tender_id=1, ocr_text_sha256=sha256_text(doc1), ocr_text=doc1,
        outcome="attribue", winner_names=exp1.winner_names, amount_mad=exp1.amount_mad,
    ))
    assert reg.find_rule("arep_ms_arrow_v1").status == "candidate"

    # doc2 hits the candidate rule WITHOUT calling LLM -> auto-promotes to 'promoted' (hits == 2)
    res2, ok2, _ = extract_deterministic(doc2, reg.rules)
    assert ok2 is True
    assert res2["extraction_source"] == "learned_rule"
    assert res2["winner_name"] == "BETA ROUTES SA"
    assert res2["awarded_amount_mad"] == 840500.0
    reg.record_hit(res2["matched_rule_id"], promote_at=2)
    assert reg.find_rule("arep_ms_arrow_v1").status == "promoted"

    # doc3 is solved solely by PROMOTED rule (include_candidates=False) -> 0 LLM tokens!
    res3 = apply_learned_rules(doc3, reg.rules, include_candidates=False)
    assert res3 is not None
    assert res3["winner_name"] == "GAMMA GENIE SARL"
    assert res3["awarded_amount_mad"] == 2100000.0


def test_generic_signature_without_buyer_anchor_is_rejected():
    generic_rule = JalRule(
        rule_id="too_generic_v1",
        template_signature=TemplateSignature(
            must_contain_all=["resultat definitif", "appel d'offres ouvert national sur offres de prix"]
        ),
        extraction_strategy="winner_pattern_only",
        winner_pattern=r"Sté\s+(?P<winner>[A-Z\s]+)",
    )
    txt = "RESULTAT DEFINITIF APPEL D'OFFRES OUVERT NATIONAL SUR OFFRES DE PRIX\nSté ALPHA TECH\n500 000,00 DH TTC"
    exp = JalExtraction(outcome="attribue", winner_names=["ALPHA TECH"], amount_mad=500000.0)
    ver = verify_candidate_rule(generic_rule, txt, exp, [])
    assert ver.accepted is False
    assert ver.reason == "signature_too_generic"


def test_greedy_fallback_without_legal_suffix_is_low_confidence():
    from src.ingestion.ao.jal_rules import score_extraction_confidence

    ocr = "Résultat définitif de l'appel d'offres n°01/2026\nTexte de test suffisant pour le contrôle de longueur OCR."
    # Greedy fallback without legal suffix -> MUST be flagged low confidence (routed to learned rule / LLM)
    ok_fb, r_fb = score_extraction_confidence(
        {"winner_name": "QUARTIER HASSAN", "winner_source": "fallback", "awarded_amount_mad": 500000.0},
        ocr,
    )
    assert ok_fb is False
    assert "unverified_fallback_winner" in r_fb

    # Greedy fallback WITH explicit legal suffix -> trusted
    ok_legal, _ = score_extraction_confidence(
        {"winner_name": "ALPHA TECH SARL", "winner_source": "fallback", "awarded_amount_mad": 500000.0},
        ocr,
    )
    assert ok_legal is True

    # Structural inline_societe match -> trusted
    ok_struct, _ = score_extraction_confidence(
        {"winner_name": "CK2L", "winner_source": "inline_societe", "awarded_amount_mad": 913548.48},
        ocr,
    )
    assert ok_struct is True


def test_batch_extractor_parser_maps_indices_and_filters_anchors():
    from src.ingestion.ao.jal_teacher import parse_batch_extractions_for_test

    items = [
        {"tender_id": 1001, "ocr_text": "SRM-MS RESULTAT DEFINITIF\nALPHA SARL 500 000,00 DH TTC"},
        {"tender_id": 1002, "ocr_text": "SRM-MS RESULTAT DEFINITIF\nBETA SA 750 000,00 DH HT"},
        {"tender_id": 1003, "ocr_text": "SRM-MS\nAppel d'offres déclaré infructueux."},
    ]
    payload = {
        "results": [
            {"index": 1, "outcome": "attribue", "winner_names": ["ALPHA SARL"], "amount_mad": 500000.0, "tax_basis": "ttc"},
            {"index": 2, "outcome": "attribue", "winner_names": ["FAKE CORP"], "amount_mad": 750000.0, "tax_basis": "ht"},
            {"index": 3, "outcome": "infructueux", "winner_names": [], "amount_mad": None, "tax_basis": "unknown"},
            {"index": 99, "outcome": "attribue", "winner_names": ["OOB"], "amount_mad": 1000.0, "tax_basis": "ttc"},
        ]
    }
    ext_map = parse_batch_extractions_for_test(payload, items)
    assert set(ext_map.keys()) == {1001, 1002, 1003}
    assert check_evidence_anchor(items[0]["ocr_text"], ext_map[1001])[0] is True
    assert check_evidence_anchor(items[1]["ocr_text"], ext_map[1002])[0] is False  # blocks hallucinated winner!
    assert check_evidence_anchor(items[2]["ocr_text"], ext_map[1003])[0] is True
    assert ext_map[1002].tax_basis == "ht"


def test_ao_jal_archive_date_bounds_and_migration_chain():
    import ast
    from datetime import date, timedelta, datetime, timezone
    from pathlib import Path
    from scripts.run_jal_archive_wave import parse_safe_iso_date, _record_to_extraction
    from src.models import AoJalExtraction

    assert parse_safe_iso_date("2025-11-18") == date(2025, 11, 18)
    assert parse_safe_iso_date("2026-01-05T12:00:00Z") == date(2026, 1, 5)
    assert parse_safe_iso_date("2014-12-31") is None
    future_str = (datetime.now(timezone.utc).date() + timedelta(days=5)).isoformat()
    assert parse_safe_iso_date(future_str) is None
    assert parse_safe_iso_date("2026-02-30") is None
    assert parse_safe_iso_date("invalid") is None
    assert parse_safe_iso_date(None) is None

    ext_low = _record_to_extraction({"outcome": "attribue", "winner_names": ["ALPHA SARL"], "amount_mad": 500, "tax_basis": "ttc"}, "llm_text")
    assert ext_low.amount_mad is None
    ext_ht = _record_to_extraction({"outcome": "attribue", "winner_names": ["ALPHA SARL"], "amount_mad": 125000.5, "tax_basis": "ht"}, "llm_vision")
    assert ext_ht.tax_basis == "ht"
    assert ext_ht.amount_mad == 125000.5
    assert ext_ht.source == "llm_vision"

    # ORM table & index names match migration 040_ao_jal_extractions
    assert AoJalExtraction.__tablename__ == "ao_jal_extractions"
    model_indexes = {idx.name for idx in AoJalExtraction.__table__.indexes}
    assert model_indexes == {
        "idx_ao_jal_ext_tender_created",
        "idx_ao_jal_ext_sha_prompt",
        "idx_ao_jal_ext_outcome_award_dt",
        "idx_ao_jal_ext_ref_consultation",
        "idx_ao_jal_ext_pdf_sha256",
        "idx_ao_jal_ext_raw_json_gin",
    }

    mig_src = Path("alembic/versions/040_ao_jal_extractions.py").read_text(encoding="utf-8")
    tree = ast.parse(mig_src)
    assigns = {}
    mig_indexes = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and isinstance(node.value, ast.Constant):
            assigns[node.target.id] = node.value.value
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "create_index"
            and node.args
            and isinstance(node.args[0], ast.Constant)
        ):
            mig_indexes.add(node.args[0].value)
    assert assigns.get("revision") == "040_ao_jal_extractions"
    assert assigns.get("down_revision") == "039_radar_opp_award_facts"
    assert mig_indexes == model_indexes


def test_deterministic_lot_sum_and_infructueux_outcome_serializer():
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from scripts.run_jal_archive_wave import _record_to_extraction
    from src.engine.dossier_followup import _serialize_outcome

    # Regression for AO #10001076252: LLM returned 19,076,862.80 instead of 88,994,170.80 + 101,773,692.00
    ext = _record_to_extraction(
        {
            "outcome": "attribue",
            "amount_mad": 19076862.80,
            "tax_basis": "unknown",
            "is_multi_lot": True,
            "winner_names": ["Groupement SNI TRAVAUX-EGCA"],
            "lots": [
                {"lot_no": 1, "title": "LOT 1", "winner_name": "Groupement SNI TRAVAUX-EGCA", "amount_mad": 88994170.80, "tax_basis": "ttc", "status": "attribue"},
                {"lot_no": 2, "title": "LOT 2", "winner_name": "VIAS SA", "amount_mad": 101773692.00, "tax_basis": "ttc", "status": "attribue"},
                {"lot_no": None, "title": "Total général TTC", "winner_name": None, "amount_mad": 190767862.80, "tax_basis": "ttc", "status": "attribue"},
            ],
        },
        "llm_vision",
    )
    assert ext.amount_mad == 190767862.80
    assert ext.tax_basis == "ttc"
    assert ext.winner_names == ["Groupement SNI TRAVAUX-EGCA", "VIAS SA"]

    # Regression for AO #10001075827: partial infructueux lot excluded from sum & winners
    ext_partial = _record_to_extraction(
        {
            "outcome": "attribue",
            "amount_mad": 999999.0,
            "tax_basis": "unknown",
            "is_multi_lot": True,
            "lots": [
                {"lot_no": 1, "title": "Lot 1", "winner_name": None, "amount_mad": None, "status": "infructueux"},
                {"lot_no": 2, "title": "Lot 2", "winner_name": "SOCIETE SOMAPADIVE", "amount_mad": 6760543.92, "status": "attribue"},
            ],
        },
        "llm_vision",
    )
    assert ext_partial.amount_mad == 6760543.92
    assert ext_partial.winner_names == ["SOCIETE SOMAPADIVE"]

    # Regression for jal_infructueux outcome serializer
    aw_inf = SimpleNamespace(
        status="Attribué",
        extraction_method="jal_infructueux",
        winner_name="Infructueux (Voir Avis AO)",
        amount_ttc=0.0,
        devis_received_count=None,
        published_at=datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc),
    )
    out = _serialize_outcome(None, tender=None, award=aw_inf)
    assert out["status"] == "infructueux"
    assert out["winner_name"] is None
    assert out["awarded_at"] == "22/12/2026"


def test_ao_award_lots_builder_and_migration_041_chain():
    import ast
    import uuid
    from datetime import date
    from decimal import Decimal
    from pathlib import Path
    from src.ingestion.ao.award_lots import build_ao_award_lot_dicts
    from src.models import AoAwardLot

    aid = uuid.uuid4()
    eid = uuid.uuid4()
    # Multi-lot + Groupement + Total row skip + observations note
    lots_1076252 = build_ao_award_lot_dicts(
        {
            "outcome": "attribue",
            "tax_basis": "ttc",
            "observations": "Non cumulables",
            "lots": [
                {"lot_no": 1, "title": "LOT 1", "winner_name": "Groupement SNI TRAVAUX-EGCA", "amount_mad": 88994170.80, "tax_basis": "ttc", "status": "attribue"},
                {"lot_no": 2, "title": "LOT 2", "winner_name": "VIAS SA", "amount_mad": 101773692.00, "tax_basis": "ttc", "status": "attribue"},
                {"lot_no": None, "title": "Total général", "winner_name": None, "amount_mad": 190767862.80, "tax_basis": "ttc", "status": "attribue"},
            ],
        },
        award_id=aid,
        tender_id=10001076252,
        jal_extraction_id=eid,
        source_url="https://example.com/pv.pdf",
        award_date=date(2026, 12, 23),
    )
    assert len(lots_1076252) == 2
    assert lots_1076252[0]["is_groupement"] is True
    assert lots_1076252[0]["amount_mad"] == Decimal("88994170.80")
    assert lots_1076252[1]["winner_name"] == "VIAS SA"
    assert lots_1076252[1]["amount_mad"] == Decimal("101773692.00")
    assert lots_1076252[1]["is_groupement"] is False
    assert lots_1076252[1]["notes"] == "Non cumulables"
    assert lots_1076252[0]["winner_key"] != lots_1076252[1]["winner_key"]

    # Partial infructueux: infructueux lot keeps winner_name=None & amount_mad=None
    lots_1075827 = build_ao_award_lot_dicts(
        {
            "outcome": "attribue",
            "tax_basis": "unknown",
            "lots": [
                {"lot_no": 1, "title": "Lot 1", "winner_name": "SHOULD BE DROPPED", "amount_mad": 100000, "status": "infructueux"},
                {"lot_no": 2, "title": "Lot 2", "winner_name": "SOCIETE SOMAPADIVE", "amount_mad": 6760543.92, "status": "attribue"},
            ],
        },
        award_id=aid,
        tender_id=10001075827,
    )
    assert len(lots_1075827) == 2
    assert lots_1075827[0]["lot_status"] == "infructueux"
    assert lots_1075827[0]["winner_name"] is None
    assert lots_1075827[0]["amount_mad"] is None
    assert lots_1075827[1]["winner_name"] == "SOCIETE SOMAPADIVE"
    assert lots_1075827[1]["amount_mad"] == Decimal("6760543.92")

    # Multi-winner avis with empty `lots[]` (e.g. CHUIS summary tables without amounts)
    lots_chuis = build_ao_award_lot_dicts(
        {
            "outcome": "attribue",
            "is_multi_lot": True,
            "tax_basis": "unknown",
            "lots": [],
            "winner_names": ["PROMAMEC", "CHIRURGIE MED", "STE PROMAMEC S.A", "STERIFIL"],
            "observations": "Lots 1..40",
        },
        award_id=aid,
        tender_id=10001022053,
    )
    assert len(lots_chuis) == 3  # STE PROMAMEC S.A deduplicated with PROMAMEC
    assert all(l["amount_mad"] is None for l in lots_chuis)
    assert {l["winner_key"] for l in lots_chuis} == {"promamec", "chirurgiemed", "sterifil"}
    assert all("Multi-attributaires" in (l["notes"] or "") for l in lots_chuis)

    # 2-company non-multi-lot entry must NOT be split (likely a consortium)
    lots_gme_2 = build_ao_award_lot_dicts(
        {
            "outcome": "attribue",
            "is_multi_lot": False,
            "lots": [],
            "winner_names": ["MFA ARCHITECTURES", "PUNTO ARCHITECTURE"],
        },
        award_id=aid,
        tender_id=10001045509,
    )
    assert lots_gme_2 == []

    # Migration 041 chain check
    assert AoAwardLot.__tablename__ == "ao_award_lots"
    mig_src = Path("alembic/versions/041_ao_award_lots.py").read_text(encoding="utf-8")
    tree = ast.parse(mig_src)
    assigns = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and isinstance(node.value, ast.Constant):
            assigns[node.target.id] = node.value.value
    assert assigns.get("revision") == "041_ao_award_lots"
    assert assigns.get("down_revision") == "040_ao_jal_extractions"


def test_date_guard_annule_outcome_and_vision_max_tokens():
    from datetime import date, datetime, timezone
    from pathlib import Path
    from types import SimpleNamespace
    from scripts.run_jal_archive_wave import is_plausible_award_date
    from src.engine.dossier_followup import _serialize_outcome

    # Inverted dates caught (regressions from Wave 1A 200-AO diagnostic)
    assert is_plausible_award_date(date(2016, 12, 15), date(2026, 7, 31)) is False
    assert is_plausible_award_date(date(2026, 2, 17), date(2026, 12, 15)) is False
    assert is_plausible_award_date(date(2025, 12, 21), date(2026, 12, 21)) is False
    assert is_plausible_award_date(date(2026, 12, 21), date(2026, 12, 24)) is False
    # Same-day & 1-day tolerance & missing opening_date pass
    assert is_plausible_award_date(date(2026, 12, 22), date(2026, 12, 22)) is True
    assert is_plausible_award_date(date(2026, 12, 21), date(2026, 12, 22)) is True
    assert is_plausible_award_date(date(2026, 12, 23), date(2026, 12, 11)) is True
    assert is_plausible_award_date(date(2026, 12, 22), None) is True
    assert is_plausible_award_date(None, date(2026, 12, 22)) is False

    # jal_annule serializer surfaces status='annule' without leaking placeholder winner
    aw_ann = SimpleNamespace(
        status="Attribué",
        extraction_method="jal_annule",
        winner_name="Annulé (Voir Avis AO)",
        amount_ttc=0.0,
        devis_received_count=None,
        published_at=datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc),
    )
    out = _serialize_outcome(None, tender=None, award=aw_ann)
    assert out["status"] == "annule"
    assert out["winner_name"] is None
    assert out["cancellation_mode"] == "in_place"

    # ask_jal_enriched_vision raised to 8192 with 16384 minified retry for huge multi-lot tables
    src = Path("src/ingestion/ao/jal_teacher.py").read_text(encoding="utf-8")
    assert "8192" in src and "16384" in src
    assert "max(2400, 900 * len(items))" in src

    # _safe_parse_json tolerates trailing commas and unescaped control chars
    from src.ingestion.ao.jal_teacher import _safe_parse_json
    parsed = _safe_parse_json('{"results": [{"index": 1, "observations": "ligne1\nligne2",}],}')
    assert parsed["results"][0]["index"] == 1
    assert "ligne1" in parsed["results"][0]["observations"]
