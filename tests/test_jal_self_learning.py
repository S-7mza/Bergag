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
