"""
Golden offline tests for src/engine/procurement_episode.py and AI/cancellation wiring.
Reproduces the Cité Universitaire Saïss II Fès chain (19/2024 -> 36/2026) without network/DB.
"""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
import uuid

from src.engine.ai_runner import build_api_analysis_payload, build_api_system_instruction
from src.engine.procurement_episode import (
    build_procurement_episode,
    detect_internal_qty_mismatch,
    format_episode_for_ai_prompt,
)


def _li(designation: str, qty: float, unit: str = "Agent x mois"):
    return SimpleNamespace(
        designation=designation,
        technical_specs=None,
        quantity=Decimal(str(qty)),
        unit=unit,
        warranty_required=None,
        extracted_brand=None,
    )


def _tender(pid: int, ref: str, title: str, status: str, pub: datetime, line_items=None, att_url=None):
    return SimpleNamespace(
        portal_id=pid,
        reference=ref,
        title=title,
        status=status,
        source_type="bdc",
        published_at=pub,
        deadline_at=pub,
        line_items=line_items or [],
        line_item_count=len(line_items or []),
        attachment_url=att_url,
    )


def _award(ref: str, title: str, winner: str, amount: float, pub: datetime, tid=None, status="Attribué", devis=10):
    return SimpleNamespace(
        id=uuid.uuid4(),
        tender_id=tid,
        reference=ref,
        title_raw=title,
        winner_name=winner,
        amount_ttc=Decimal(str(amount)),
        devis_received_count=devis,
        status=status,
        published_at=pub,
    )


def _saiss_fixture():
    buyer = "CITE UNIVERSITAIRE SAISS II FES"
    desc_full = (
        "Assistance au service des affaires estudiantines et service économique. "
        "L'assistance doit être assurée par un personnel qualifié disposant de diplômes en informatique, "
        "minimum 6 agents. La prestation s'étend sur une durée de cinq mois."
    )
    desc_rewritten = (
        "La présente prestation a pour objet la mise à disposition d'une équipe qualifiée pour assurer "
        "l'assistance technique, administrative, documentaire et numérique."
    )

    t24 = _tender(416584, "24/2026", "Assistance technique au profit de la cité universitaire saïss II FES", "attribue",
                  datetime(2026, 12, 3, 9, 59, tzinfo=timezone.utc), [_li(desc_full, 24)], "/bdc/download/416584")
    t32 = _tender(432157, "32/2026", "Décision d'Annulation du Bon de Commande 24/2026", "withdrawn",
                  datetime(2026, 12, 16, 15, 55, tzinfo=timezone.utc), [_li("l'annulation du BC 24/2026", 1, "U")],
                  "/bdc/entreprise/consultation/download/432157/57814706")
    t33 = _tender(432240, "33/2026", "Assistance technique au profit de la cité universitaire saïss II FES", "withdrawn",
                  datetime(2026, 12, 16, 17, 52, tzinfo=timezone.utc), [_li(desc_full, 24)])
    t34 = _tender(432258, "34/2026", "Assistance technique au profit de la cité universitaire saïss II FES", "withdrawn",
                  datetime(2026, 12, 17, 8, 16, tzinfo=timezone.utc), [_li(desc_full, 30)])
    t36 = _tender(436688, "36/2026", "Assistance technique au profit de la cité universitaire saïss II FES", "active",
                  datetime(2026, 12, 26, 15, 20, tzinfo=timezone.utc), [_li(desc_rewritten, 30)])
    t_toners = _tender(428266, "29/2026", "Achat Des Toners pour la cité Universitaire de Fès .", "attribue",
                       datetime(2026, 12, 11, 13, 25, tzinfo=timezone.utc), [_li("Toners laser", 5, "U")])
    t_tools = _tender(429625, "31/2026", "Achat de Matériels et Outillage pour la cité Universitaire Saïss II FES", "attribue",
                      datetime(2026, 12, 13, 8, 46, tzinfo=timezone.utc), [_li("Outillage", 1, "Lot")])

    awards = [
        _award("24/2026", t24.title, "GOLDEN YAKOUT", 69120.0, datetime(2026, 12, 7, 8, 53, tzinfo=timezone.utc), tid=416584, devis=17),
        _award("03/2026", "Assistance technique multiservice à l'administration de la cité universitaire SAISS II FES.",
               "GOLDEN YAKOUT", 61200.0, datetime(2026, 6, 15, 13, 38, tzinfo=timezone.utc), tid=None, devis=9),
        _award("49/2025", "Assistance technique aux différents services de la cité universitaire saïss II FES",
               "MOBIDATA", 29880.0, datetime(2025, 12, 30, 9, 26, tzinfo=timezone.utc), tid=None, devis=8),
        _award("22/2025", "Assistance technique aux différents services de la cité universitaire saïss II FES",
               "ELECTRO RISSANI", 79992.0, datetime(2025, 6, 16, 13, 42, tzinfo=timezone.utc), tid=None, devis=11),
        _award("68/2024", "Assistance technique aux différents services de la cité universitaire saïss II FES",
               "ELECTRO RISSANI", 59940.0, datetime(2024, 12, 15, 20, 13, tzinfo=timezone.utc), tid=None, devis=12),
        _award("19/2024", "Assistance technique aux différents services de la cité universitaire saïss II FES",
               "MOBIDATA", 39960.0, datetime(2024, 6, 26, 14, 36, tzinfo=timezone.utc), tid=None, devis=10),
        _award("29/2026", t_toners.title, "ELECTRO RISSANI", 49302.0, datetime(2026, 12, 17, 15, 40, tzinfo=timezone.utc), tid=428266),
    ]
    return buyer, t36, [t24, t32, t33, t34, t_toners, t_tools], awards


def test_saiss_ii_golden_episode_chain_diffs_unit_rate_and_epistemic_tags():
    buyer, t36, same_buyer_tenders, awards = _saiss_fixture()

    ep = build_procurement_episode(
        target_tender=t36,
        buyer_name=buyer,
        same_buyer_tenders=same_buyer_tenders,
        same_buyer_awards=awards,
    )

    refs = [e["reference"] for e in ep["events"]]
    # Full 10-event chronological chain present, unrelated same-buyer purchases excluded
    assert refs == [
        "19/2024", "68/2024", "22/2025", "49/2025", "03/2026",
        "24/2026", "32/2026", "33/2026", "34/2026", "36/2026",
    ]
    assert "29/2026" not in refs
    assert "31/2026" not in refs

    by_ref = {e["reference"]: e for e in ep["events"]}
    assert by_ref["24/2026"]["role"] == "cancelled_award"
    assert by_ref["24/2026"]["stale_status_conflict"] is True
    assert by_ref["24/2026"]["evidence_level"] == "missing_pdf"
    assert by_ref["24/2026"]["internal_mismatches"], "Expected 6 agents x 5 mois = 30 vs qty 24 mismatch"

    assert by_ref["32/2026"]["role"] == "cancellation_notice"
    assert by_ref["32/2026"]["targets_ref"] == "24/2026"
    assert by_ref["32/2026"]["evidence_level"] == "missing_pdf"
    assert by_ref["32/2026"]["attachment_url"].endswith("/432157/57814706")

    assert by_ref["33/2026"]["internal_mismatches"], "33/2026 still carried qty=24 mismatch"
    assert any("24 → 30" in d for d in by_ref["34/2026"]["deltas"])
    assert any("réécrit" in d or "ajusté" in d for d in by_ref["36/2026"]["deltas"])

    upr = ep["unit_price_reference"]
    assert upr is not None
    assert upr["unit_rate_ttc"] == 2880.0
    assert upr["projected_amount_ttc"] == 86400.0
    assert upr["is_cancelled_reference"] is True

    # Summary checks
    s = ep["summary"]
    assert s["show_panel"] is True
    assert s["cancellation_count"] == 1
    assert s["has_qty_change"] is True
    assert s["stale_conflicts_count"] == 1
    assert s["incumbent_winner"] == "GOLDEN YAKOUT"


def test_verified_pdf_motive_upgrades_evidence_level():
    buyer, t36, same_buyer_tenders, awards = _saiss_fixture()
    ep = build_procurement_episode(
        target_tender=t36,
        buyer_name=buyer,
        same_buyer_tenders=same_buyer_tenders,
        same_buyer_awards=awards,
        cached_pdf_motives={432157: "Erreur matérielle sur le nombre d'agents-mois (24 au lieu de 30)."},
    )
    by_ref = {e["reference"]: e for e in ep["events"]}
    assert by_ref["32/2026"]["evidence_level"] == "verified_pdf"
    assert by_ref["24/2026"]["evidence_level"] == "verified_pdf"
    assert "Erreur matérielle" in by_ref["32/2026"]["motive_text"]


def test_internal_qty_mismatch_helper():
    assert detect_internal_qty_mismatch(24.0, "Agent x mois", "minimum 6 agents, durée de cinq mois")
    assert not detect_internal_qty_mismatch(30.0, "Agent x mois", "minimum 6 agents, durée de cinq mois")
    assert not detect_internal_qty_mismatch(24.0, "U", "minimum 6 agents, durée de cinq mois")


def test_ai_runner_prompt_injects_episode_with_epistemic_guardrail():
    buyer, t36, same_buyer_tenders, awards = _saiss_fixture()
    ep = build_procurement_episode(
        target_tender=t36,
        buyer_name=buyer,
        same_buyer_tenders=same_buyer_tenders,
        same_buyer_awards=awards,
    )
    ep_txt = format_episode_for_ai_prompt(ep)
    assert "EPISODE_HISTORIQUE" in ep_txt
    assert "24 → 30" in ep_txt
    assert "86\u202f400 DH" in ep_txt
    assert "NE PAS inventer de motif" in ep_txt

    payload, _ = build_api_analysis_payload(
        tender=t36,
        source_type="bdc",
        ao_detail=None,
        buyer_name=buyer,
        dce_bundle=None,
        similarity_data={},
        profile=None,
        target_margin_pct=20.0,
        max_input_chars=12000,
        episode_data=ep,
    )
    assert "EPISODE_HISTORIQUE" in payload
    sys_inst = build_api_system_instruction()
    assert "EPISODE_HISTORIQUE" in sys_inst
    assert "missing_pdf" in sys_inst


def test_cancellation_tracker_has_no_global_cross_buyer_fallback():
    """Verify the unsafe global fallback on short refs across unrelated buyers was removed."""
    import inspect
    from src.engine.cancellation_tracker import reconcile_database_cancellations

    src = inspect.getsource(reconcile_database_cancellations)
    assert "Fallback to global reference match" not in src
    assert "targets = []" in src


def test_address_boilerplate_does_not_collapse_unrelated_fsr_tenders():
    """
    Regression for Case 1 (437121 / 114/FSR/2026): '4 Avenue Ibn Battouta, Rabat.' must be
    stripped so 'Achat d'outillages' never pulls 'Achat de matériel technique' (78/FSR/2026)
    into its episode, while real 'outillages' repeats remain linked.
    """
    from src.engine.award_similarity import strip_address_boilerplate

    assert "Battouta" not in strip_address_boilerplate(
        "Achat d'outillages pour les besoins de la Faculté des Sciences 4 Avenue Ibn Battouta, Rabat."
    )
    # Legitimate scope containing 'avenue' must be preserved
    assert "avenue Mohammed V" in strip_address_boilerplate("Travaux d'aménagement de l'avenue Mohammed V")

    buyer = "FACULTE DES SCIENCES- RABAT"
    t114 = _tender(
        437121, "114/FSR/2026",
        "Achat d'outillages pour les besoins de la Faculté des Sciences 4 Avenue Ibn Battouta, Rabat.",
        "active", datetime(2026, 12, 26, tzinfo=timezone.utc), [_li("Article 1", 1, "U")],
    )
    t78 = _tender(
        432731, "78/FSR/2026",
        "Achat de matériel technique pour les besoins de la Faculté des Sciences 4 Avenue Ibn Battouta, Rabat.",
        "attribue", datetime(2026, 12, 15, tzinfo=timezone.utc), [_li("Système d'électrophorèse horizontal", 1, "U")],
    )
    t79 = _tender(
        432740, "79/FSR/2026",
        "Achat d'outillages pour les besoins de la Faculté des Sciences 4 Avenue Ibn Battouta, Rabat.",
        "attribue", datetime(2026, 12, 16, tzinfo=timezone.utc), [_li("Outillage", 1, "U")],
    )
    t17 = _tender(
        410001, "17/FSR/2026",
        "Achat de petits outillages pour les besoins de la Faculté des Sciences 4 Avenue Ibn Battouta, Rabat.",
        "attribue", datetime(2026, 6, 10, tzinfo=timezone.utc), [_li("Petit outillage", 1, "U")],
    )
    awards = [
        _award("78/FSR/2026", t78.title, "PROFFESSIONAL LABO", 12480.0, datetime(2026, 12, 20, tzinfo=timezone.utc), tid=432731),
        _award("79/FSR/2026", t79.title, "MARCHES LAB", 39492.0, datetime(2026, 12, 21, tzinfo=timezone.utc), tid=432740),
        _award("17/FSR/2026", t17.title, "T4U", 9182.4, datetime(2026, 6, 15, tzinfo=timezone.utc), tid=410001),
    ]
    ep = build_procurement_episode(
        target_tender=t114,
        buyer_name=buyer,
        same_buyer_tenders=[t78, t79, t17],
        same_buyer_awards=awards,
    )
    refs = [e["reference"] for e in ep["events"]]
    assert "78/FSR/2026" not in refs
    assert "79/FSR/2026" in refs
    assert "17/FSR/2026" in refs
    assert ep["unit_price_reference"]["source_reference"] == "79/FSR/2026"


def test_ai_payload_includes_technical_specs_and_retenue_de_garantie_rule():
    """
    Regression for Case 3 (434693): technical_specs must be forwarded into BORDEREAU
    (affecting 670/826 active BDCs), and standard 7% retenue de garantie must not be
    treated as a blocking certification defect.
    """
    ws_li = SimpleNamespace(
        designation="Station de travail SIG et IA locale",
        technical_specs="Processeur 24 coeurs, 64 Go DDR5 ECC RDIMM, GPU NVIDIA Blackwell 32 Go GDDR7 ECC, SSD 1 To + 2 To NVMe.",
        quantity=Decimal("1.0"),
        unit="U",
        warranty_required="3 ans",
        extracted_brand=None,
    )
    t_ws = _tender(434693, "35/2026/ANRUR", "Achat d'une station de travail SIG au profit de l'ANRUR.",
                   "active", datetime(2026, 12, 22, tzinfo=timezone.utc), [ws_li])
    payload, _ = build_api_analysis_payload(
        tender=t_ws,
        source_type="bdc",
        ao_detail=None,
        buyer_name="ANRUR",
        dce_bundle=None,
        similarity_data={},
        profile=None,
        target_margin_pct=25.0,
        max_input_chars=12000,
    )
    assert "Blackwell 32 Go GDDR7" in payload
    assert "64 Go DDR5 ECC" in payload

    sys_inst = build_api_system_instruction()
    assert "retenue de garantie" in sys_inst
    assert "7%" in sys_inst


def test_unit_rate_projection_skipped_for_multi_line_tenders():
    """
    Regression for Fresh C (437387 / 144/2026/ENSAO): dividing a multi-line furniture
    contract total (35 739 DH) by line_items[0].quantity (5 UNITE) produces a bogus unit rate.
    """
    buyer = "ECOLE NATIONALE DES SCIENCES APPLIQUEES - OUJDA"
    t_prev = _tender(
        430001, "116/2026/ENSAO", "Achat de matériel et mobilier de bureau", "attribue",
        datetime(2026, 11, 10, tzinfo=timezone.utc),
        [_li("Fauteuil président", 5, "UNITE"), _li("Bureau direction", 2, "UNITE")],
    )
    t_curr = _tender(
        437387, "144/2026/ENSAO", "Achat de matériel et mobilier de bureau", "active",
        datetime(2026, 12, 26, tzinfo=timezone.utc),
        [_li("Fauteuil président", 1, "UNITE"), _li("Chaise visiteur", 20, "UNITE")],
    )
    awards = [
        _award("116/2026/ENSAO", t_prev.title, "HADDOPHY", 35739.0, datetime(2026, 11, 20, tzinfo=timezone.utc), tid=430001),
    ]
    ep = build_procurement_episode(
        target_tender=t_curr,
        buyer_name=buyer,
        same_buyer_tenders=[t_prev],
        same_buyer_awards=awards,
    )
    assert ep["summary"]["show_panel"] is True
    assert ep["unit_price_reference"] is None


def test_single_line_long_specs_not_truncated_at_2200_chars():
    """Regression for Case 3 (434693): 3,559-char 1-line specs must pass through intact."""
    long_spec = ("Spec workstation " * 200) + "Windows 11 Professionnel 64 bits garantie 3 ans."
    assert len(long_spec) > 3400
    t_ws = _tender(
        434693, "35/2026/ANRUR", "Achat d'une station de travail SIG", "active",
        datetime(2026, 12, 22, tzinfo=timezone.utc),
        [SimpleNamespace(designation="Station SIG", technical_specs=long_spec, quantity=Decimal("1"), unit="U", warranty_required=None, extracted_brand=None)],
    )
    payload, _ = build_api_analysis_payload(
        tender=t_ws, source_type="bdc", ao_detail=None, buyer_name="ANRUR",
        dce_bundle=None, similarity_data={}, profile=None,
        target_margin_pct=25.0, max_input_chars=12000,
    )
    assert "Windows 11 Professionnel 64 bits garantie 3 ans." in payload


