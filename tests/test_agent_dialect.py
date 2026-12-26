"""Offline tests for authentic Moroccan Darija (Arabizi & Arabic-script) style adaptation."""

from src.engine.agent.dialect import (
    build_language_style_instruction,
    has_script_mix_violation,
)
from src.engine.agent.gate import (
    GateDecision,
    detect_script_and_language_hint,
    get_refusal_text,
)
from src.engine.agent.orchestrator import build_system_prompt


def test_detect_arabizi_vs_french_and_english():
    assert detect_script_and_language_hint(
        "Had l'offre li 3titini machi b7al loukhrin, ch7al la marge?"
    ) == ("darija", "latin")
    assert detect_script_and_language_hint("khassek t9elleb 3la les fournisseurs") == ("darija", "latin")
    assert detect_script_and_language_hint("Ma nans7ekch tparticipe daba") == ("darija", "latin")

    # French with codes/refs must NOT false-trigger as Arabizi
    assert detect_script_and_language_hint("Quel est le délai pour le BDC F-001 v3 P4 en 2026 ?") == ("fr", "latin")
    assert detect_script_and_language_hint("L'offre est prête pour le dépôt.") == ("fr", "latin")

    # English detected cleanly
    assert detect_script_and_language_hint("What is the deadline and required margin for this tender?") == ("en", "latin")
    assert detect_script_and_language_hint(
        "I want the list of companies expert in selling applications and AI licences renewel like claude and gemini"
    ) == ("en", "latin")
    assert "I can only help" in get_refusal_text("en", "latin")


def test_detect_arabic_script_darija_even_with_abbreviations():
    # Official Latin abbreviations (BDC, BPDE, HT, TTC, TVA) MUST NOT break Arabic-script detection!
    assert detect_script_and_language_hint("واش هاد BDC فيه BPDE وشنو هو الثمن HT؟") == ("darija", "arabic")
    assert detect_script_and_language_hint("بالنسبة للوثائق المطلوبة فهاد العرض مازال ما تأكدناش") == ("darija", "arabic")
    assert detect_script_and_language_hint("ما هو تاريخ دخول المرسوم رقم 2-22-431 حيز التنفيذ؟") == ("ar", "arabic")

    # Arabic-script Darija with BDC must get Arabic-script refusal, NEVER Latin Arabizi refusal
    lang, script = detect_script_and_language_hint("واش تقدر تعطيني وصفة ديال BDC بيتزا")
    assert (lang, script) == ("darija", "arabic")
    ref = get_refusal_text(lang, script)
    assert "أنا كنعاون" in ref


def test_style_instructions_inject_only_active_mode():
    lat = build_language_style_instruction("darija", "latin")
    assert "LATIN SCRIPT / ARABIZI" in lat
    assert "chnou les documents li talbin" in lat
    assert "Pure Latin script ONLY" in lat
    # Does not dump Arabic-script block into Latin turn
    assert "بالنسبة للوثائق المطلوبة" not in lat

    ar = build_language_style_instruction("darija", "arabic")
    assert "ARABIC SCRIPT" in ar
    assert "بالنسبة للوثائق المطلوبة" in ar
    assert "BDC, AO, BPDE" in ar
    # Does not dump Arabizi block into Arabic-script turn
    assert "Had l'offre li 3titini" not in ar

    fr = build_language_style_instruction("fr", "latin")
    assert "FRENCH" in fr
    assert "Had l'offre" not in fr


def test_script_mix_violation_guard():
    # Mixed token like "Maزال" caught in Latin-script Darija
    assert has_script_mix_violation("Maزال ma 3andnach confirmation", "darija", "latin") == "unexpected_arabic_in_latin_darija"
    # Pure Latin Arabizi + French terms passes cleanly
    assert has_script_mix_violation(
        "Had l'offre mazal fiha bezzaf dl machakil. Khassek t9elleb 3la les fournisseurs.",
        "darija",
        "latin",
    ) is None
    # Arabic-script Darija with official abbreviations passes cleanly
    assert has_script_mix_violation(
        "بالنسبة لـ BDC رقم 057/2026، فيه غير سطر واحد ف BPDE وثمن HT مازال ما مؤكدش.",
        "darija",
        "arabic",
    ) is None
    # Excessive Latin prose inside Arabic-script Darija is flagged
    assert has_script_mix_violation(
        "بالنسبة للوثائق: La liste exact dyal les documents li talbin fi had l'offre mazal mamgourich 3liha",
        "darija",
        "arabic",
    ) == "excessive_latin_in_arabic_darija"


def test_orchestrator_system_prompt_uses_moustashar_dialect_mode():
    gate_lat = GateDecision(tier="tier1_llm", scope="in", intent="offer_qa", language="darija", script="latin")
    p_lat = build_system_prompt(
        profile_card={"user": {"role": "analyst"}, "sector_profile": {"slug": "it_hardware"}, "company": {}},
        gate=gate_lat,
        portal_id=12345,
        lot_num=None,
        ao_award_regime="mieux_disant",
        viewport_hint="mobile",
    )
    assert "Mostachar AI" in p_lat
    assert "ARABIZI" in p_lat
    assert "chnou les documents li talbin" in p_lat

    gate_ar = GateDecision(tier="tier1_llm", scope="in", intent="offer_qa", language="darija", script="arabic")
    p_ar = build_system_prompt(
        profile_card={"user": {"role": "analyst"}, "sector_profile": {"slug": "it_hardware"}, "company": {}},
        gate=gate_ar,
        portal_id=12345,
        lot_num=None,
        ao_award_regime="mieux_disant",
        viewport_hint="desktop",
    )
    assert "بالنسبة للوثائق المطلوبة" in p_ar
    assert "Had l'offre li 3titini" not in p_ar
