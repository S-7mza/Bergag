"""Offline regression tests for closed un-awarded AO Pre-Bid mode & Art. 44 corridor (#10001058064)."""

from types import SimpleNamespace

from src.engine.ai_runner import build_api_analysis_payload
from src.engine.v3.post_mortem import (
    compute_ao_prebid_corridor,
    compute_post_mortem_content_hash,
    is_closed_pending_award,
    is_post_mortem_eligible,
)

RAW_OCR_SNIPPET_10001058064 = (
    "L'estimation des coûts des prestations établies par le maître d'ouvrage est fixée à la somme de : "
    "563.880,00 Dirhams toutes taxes comprises ; "
    "Une visite des lieux obligatoire sera organisée aux locaux du Marché de Gros des Fruits et Légumes. "
    "D'un Agent expérimenté en pesage avec 8 (Huit) ans d'expérience minimum."
)


def _ao_10001058064():
    tender = SimpleNamespace(
        portal_id=10001058064,
        reference="22/2026",
        title="ENTRETIEN ET MAINTENANCE DES PONTS BASCULES ELECTRONIQUES",
        source_type="ao",
        status="closed",
        main_category="Services",
        prestation_type=None,
        execution_location="CASABLANCA",
        deadline_at="2026-12-02 10:00:00+00:00",
        line_items=[],
    )
    ao_detail = SimpleNamespace(
        estimation_mad=563880.00,
        caution_provisoire_mad=14000.00,
        attribution_mode="Mieux-disante (Art. 43–44)",
        contract_form="reconductible",
        visite_obligatoire=False,
        visite_date="20/11/2026 10:00",
    )
    return tender, ao_detail


def test_closed_unawarded_ao_defaults_to_prebid_not_post_mortem():
    t, _ = _ao_10001058064()
    assert is_closed_pending_award(t, outcome=None, awards_count=0) is True
    assert is_post_mortem_eligible(t, outcome=None, awards_count=0) is False
    # Explicit overrides always win
    assert is_post_mortem_eligible(t, outcome=None, explicit_mode="post_mortem", awards_count=0) is True
    assert is_post_mortem_eligible(t, outcome=None, explicit_mode="pre_bid", awards_count=0) is False
    # Once awarded or outcome arrives, it becomes post-mortem eligible
    assert is_closed_pending_award(t, outcome=None, awards_count=1) is False
    assert is_post_mortem_eligible(t, outcome=None, awards_count=1) is True
    assert is_post_mortem_eligible(t, outcome=SimpleNamespace(outcome_status="infructueux")) is True
    assert is_post_mortem_eligible(t, outcome=SimpleNamespace(outcome_status="attribue", awarded_amount_ttc=500000)) is True


def test_prebid_corridor_exact_math_and_conflicts_on_10001058064():
    t, ao = _ao_10001058064()
    corr = compute_ao_prebid_corridor(t, ao, outcome=None, awards_count=0, dce_text=RAW_OCR_SNIPPET_10001058064)
    assert corr is not None
    assert corr["estimation_mad_ttc"] == 563880.0
    assert corr["nature_label"] == "Fournitures / Services"
    assert corr["low_threshold_pct"] == -25.0
    assert corr["high_threshold_pct"] == 20.0
    assert corr["art44_floor_ttc"] == 422910.0
    assert corr["art44_ceiling_ttc"] == 676656.0
    assert corr["caution_provisoire_mad"] == 14000.0
    assert corr["caution_pct_of_estimation"] == 2.48
    assert corr["contract_form"] == "reconductible"
    assert corr["contract_note"] is not None
    assert corr["is_closed_pending_award"] is True
    assert corr["awarded_amount_ttc"] is None
    assert corr["ao_art44_status"] is None
    conflicts_joined = " | ".join(corr["conflicts"])
    assert "visite des lieux obligatoire" in conflicts_joined.lower()
    assert "20/11/2026 10:00" in conflicts_joined
    assert "expérience minimale" in conflicts_joined.lower()


def test_travaux_ao_uses_minus_20_art44_threshold():
    t = SimpleNamespace(
        portal_id=1,
        reference="1/2026",
        title="Travaux de réhabilitation",
        main_category="Travaux",
        prestation_type=None,
        status="active",
    )
    ao = SimpleNamespace(
        estimation_mad=1000000.0,
        caution_provisoire_mad=20000.0,
        contract_form="ordinaire",
        visite_obligatoire=False,
        visite_date=None,
        attribution_mode="Mieux-disante (Art. 43–44)",
    )
    corr = compute_ao_prebid_corridor(t, ao)
    assert corr is not None
    assert corr["low_threshold_pct"] == -20.0
    assert corr["art44_floor_ttc"] == 800000.0
    assert corr["art44_ceiling_ttc"] == 1200000.0


def test_build_api_analysis_payload_injects_corridor_and_conflicts():
    t, ao = _ao_10001058064()
    payload, _ = build_api_analysis_payload(
        tender=t,
        source_type="ao",
        ao_detail=ao,
        buyer_name="CASABLANCA PRESTATIONS",
        dce_bundle={
            "files_included": [{"filename": "AVIS.pdf", "role": "avis", "text": RAW_OCR_SNIPPET_10001058064}],
            "files_skipped": [],
        },
        similarity_data={},
        profile=None,
        target_margin_pct=20.0,
        max_input_chars=12000,
    )
    assert "CORRIDOR_ART44" in payload
    assert "422,910.00 MAD TTC" in payload
    assert "676,656.00 MAD TTC" in payload
    assert "2.48% est." in payload
    assert "STATUT_PARTICULIER" in payload
    assert "ALERTE_CONTRADICTION_DCE" in payload


def test_post_mortem_hash_never_collides_with_prebid_hash():
    from src.engine.ai_runner import compute_content_hash

    pm_h = compute_post_mortem_content_hash(10001058064, "closed", None, None, None, "dig")
    pb_h = compute_content_hash(10001058064, "dig", "special_ai_hybrid", 20.0)
    assert pm_h.startswith("pm_")
    assert not pb_h.startswith("pm_")
    assert pm_h != pb_h


def test_extract_dce_texts_for_prompt_includes_text_key(tmp_path):
    """Regression: omitting 'text' from files_included starved all 8 LLM/compliance callers of PDF content."""
    import zipfile
    from src.api.routes.ao_brief import extract_dce_texts_for_prompt

    zp = tmp_path / "tender_10001058064.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("CPS_AO_22.txt", "BORDEREAU DES PRIX N°01\nEtalonnage annuel validé par un organisme agréé.")
    bundle = extract_dce_texts_for_prompt(zp, max_chars=12000, source_type="ao")
    assert len(bundle["files_included"]) == 1
    f0 = bundle["files_included"][0]
    assert "text" in f0 and "BORDEREAU DES PRIX" in f0["text"]


def test_sdl_regulation_cost_drivers_and_no_false_additif_alert():
    from src.engine.cps_extractor import CPSDeterministicExtractor

    rich_dce = (
        "Conformément au règlement des marchés de Casablanca Prestations.\n"
        "Le marché reconductible portera sur une durée d'une année, sans excéder trois années consécutives.\n"
        "Durée de garantie minimale du Kit indicateur est de trois (3) ans.\n"
        "Le paiement sera effectué tous les six mois.\n"
        "Pénalité forfaitaire par jour calendaire de retard de 500,00 Dhs.\n"
        "Etalonnage annuel validé par un organisme agréé.\n"
        "1ère étape : Analyse des dossiers administratif, technique et additif.\n"
    )
    t, ao = _ao_10001058064()
    corr = compute_ao_prebid_corridor(t, ao, dce_text=rich_dce)
    assert corr is not None
    assert corr["regulation_regime"] == "internal_sdl"
    assert "indicatif" in (corr["regulation_note"] or "").lower()
    joined_c = " | ".join(corr["conflicts"])
    assert "organisme agréé" in joined_c.lower()
    assert "semestrielle" in joined_c.lower()
    assert "500,00 dhs" in joined_c.lower()

    findings = CPSDeterministicExtractor.extract(
        {"portal_id": 10001058064, "source_type": "ao", "title": t.title},
        attachment_text=rich_dce,
    )
    alerts_j = " | ".join(findings.blocking_alerts)
    terms_j = " | ".join(findings.commercial_terms)
    assert "Étalonnage par organisme agréé" in alerts_j
    assert "Mention d'Additif" not in alerts_j
    assert "Paiement semestriel" in terms_j
    assert "500,00 dhs" in terms_j.lower()
    assert "3 ans" in terms_j.lower()
    assert "reconductible" in terms_j.lower()


def test_grounded_cost_uses_real_cps_terms_hides_it_presets_and_gates_confidence():
    from src.engine.v3.cost_grounding import compute_grounded_cost_scenarios

    dce = (
        "Le paiement des prestations sera effectué tous les six mois.\n"
        "Durée de garantie minimale du Kit indicateur est de trois (3) ans.\n"
        "Pénalité forfaitaire par jour calendaire de retard de 500,00 Dhs.\n"
    )
    gc = compute_grounded_cost_scenarios(
        line_items=[{"item_order": 1, "designation": "Entretien et maintenance des ponts bascules électroniques", "quantity": 1, "unit": "F"}],
        plan={
            "lines": [{
                "item_order": 1,
                "archetype": "EFFORT_WBS",
                "wbs_tasks": [{"task": "Maintenance préventive", "min_jh": 5, "likely_jh": 10, "max_jh": 15, "profile": "confirmed"}],
            }],
            "cps_terms": {"payment_days": 60, "warranty_months": 12, "caution_pct": 1.5},
        },
        source_type="ao",
        title="ENTRETIEN ET MAINTENANCE DES PONTS BASCULES ELECTRONIQUES",
        delivery_location="CASABLANCA",
        ao_estimation_mad=563880.0,
        ao_caution_provisoire_mad=14000.0,
        dce_text=dce,
    )
    # Real CPS terms override generic defaults
    assert gc.cps_terms["payment_days"] == 180
    assert gc.cps_terms["warranty_months"] == 36
    assert gc.cps_terms["caution_pct"] == 2.48
    assert any("500,00 Dhs/jour" in n for n in gc.indirects.notes)
    # IT/web presets hidden on industrial equipment maintenance AO
    pcodes = [p["code"] for p in gc.presets]
    assert "cms_reuse" not in pcodes
    assert "esn_custom" not in pcodes
    assert "pme_internal" in pcodes
    # Sanity gate downgrades confidence when cost is >50% below estimation MO (563,880 DH)
    assert gc.triangulation_status == "DIVERGENT_LOW"
    assert gc.cost_reliability == "LOW_HEURISTIC"
    assert gc.price_confidence_level == "LOW"
    assert gc.price_confidence_score <= 32


def test_award_similarity_rejects_generic_entretien_cross_domain_matches():
    from datetime import datetime, timezone
    from decimal import Decimal
    import uuid
    from src.engine.award_similarity import AwardSimilarityEngine

    target = "ENTRETIEN ET MAINTENANCE DES PONTS BASCULES ELECTRONIQUES CASABLANCA"
    c_traffic = SimpleNamespace(
        id=uuid.uuid4(), reference="46/25/CR",
        title_raw="ENTRETIEN ET MAINTENANCE DU RESEAU DE LA SIGNALISATION LUMINEUSE TRICOLORE DE RABAT",
        buyer_name_raw="COMMUNE RABAT", winner_name="STE PROMETI",
        amount_ttc=Decimal("17846697.19"), devis_received_count=3,
        status="Attribué", published_at=datetime.now(timezone.utc),
    )
    c_road = SimpleNamespace(
        id=uuid.uuid4(), reference="01/CC/2026",
        title_raw="TRAVAUX D'ENTRETIEN DES INSTALLATIONS ET ABORDS ROUTIERS DE CASABLANCA",
        buyer_name_raw="COMMUNE CASABLANCA", winner_name="STE BOURANIME",
        amount_ttc=Decimal("6781500.00"), devis_received_count=4,
        status="Attribué", published_at=datetime.now(timezone.utc),
    )
    c_water = SimpleNamespace(
        id=uuid.uuid4(), reference="49/DRC/CI/2026",
        title_raw="ENTRETIEN ET SURVEILLANCE DES ADDUCTIONS ENTRE SALE ET CASABLANCA",
        buyer_name_raw="LYDEC", winner_name="RESP",
        amount_ttc=Decimal("1481280.00"), devis_received_count=2,
        status="Attribué", published_at=datetime.now(timezone.utc),
    )
    c_port = SimpleNamespace(
        id=uuid.uuid4(), reference="23/SGPTV/2025",
        title_raw="Maintenance des équipements d’accostage au port de Tanger ville",
        buyer_name_raw="SGPTV", winner_name="X",
        amount_ttc=Decimal("500000.00"), devis_received_count=2,
        status="Attribué", published_at=datetime.now(timezone.utc),
    )
    res = AwardSimilarityEngine.analyze_candidates(
        tender_title=target,
        line_item_titles=[],
        buyer_name="CASABLANCA PRESTATIONS",
        candidates=[c_traffic, c_road, c_water, c_port],
        min_similarity=30.0,
        cosine_sim_by_award_id={
            str(c_traffic.id): 0.8694,
            str(c_road.id): 0.8223,
            str(c_water.id): 0.8221,
            str(c_port.id): 0.8668,
        },
    )
    assert res.get("similar_awards") == []

