"""Offline conservation & archetype tests for the universal AO/BDC Payment & Cashflow Calendar."""

from src.engine.v3.payment_calendar import compute_payment_calendar
from src.engine.v3.reconcile import reconcile_v3_report, validate_report_invariants


def _assert_conservation(cal: dict, expected_ttc: float, expected_rg_pct: float) -> None:
    assert cal["conservation_ok"] is True
    for sc in ("base", "stress"):
        sim = cal[sc]
        assert abs(sim["total_inflows_ttc"] - expected_ttc) <= 0.05
        expected_withheld = round(expected_ttc * (expected_rg_pct / 100.0), 2)
        assert abs(sim["total_withheld_retenue"] - expected_withheld) <= 0.05
        assert abs(sim["total_released_retenue"] - expected_withheld) <= 0.05
        assert sim["last_payment_day"] >= max(e["invoice_day"] for e in sim["events"])
    assert cal["stress"]["first_payment_day"] == cal["base"]["first_payment_day"] + 60
    assert cal["stress"]["peak_bfr_mad"] >= cal["base"]["peak_bfr_mad"]
    # Every parameter must be explicitly provenance-tagged
    for tag in cal["evidence_tags"].values():
        assert tag in ("PDF_VERBATIM", "REGLE_LEGALE", "HYPOTHESE")


def test_archetype_1_sparse_bdc_supply_flags_hypotheses_and_conserves_totals():
    cal = compute_payment_calendar(
        source_type="bdc",
        contract_total_ttc=120000.0,
        cost_total_ht=80000.0,
        dce_text="Avis d'achat sur bons de commande : fourniture de 10 ordinateurs.",
        regulation_regime="decree_2_22_431",
    )
    assert cal["procedure"] == "BDC"
    assert cal["cadence"] == "single_delivery"
    assert cal["retenue_garantie_pct"] == 0.0
    assert cal["evidence_tags"]["execution_days"] == "HYPOTHESE"
    assert cal["evidence_tags"]["payment_delay_after_invoice_days"] == "REGLE_LEGALE"
    assert len(cal["buyer_questions"]) >= 1
    _assert_conservation(cal, 120000.0, 0.0)


def test_archetype_2_bdc_service_with_explicit_10_days_and_caution():
    cal = compute_payment_calendar(
        source_type="bdc",
        contract_total_ttc=96000.0,
        cost_total_ht=60000.0,
        dce_text="Délai d'exécution ou date de livraison de la prestation : 10 jours. Cautionnement provisoire.",
        caution_provisoire_mad=2500.0,
        regulation_regime="decree_2_22_431",
    )
    assert cal["execution_days"] == 10
    assert cal["evidence_tags"]["execution_days"] == "PDF_VERBATIM"
    # 10 (exec) + 15 (validation hypothesis) + 60 (decree rule) = 85 days
    assert cal["effective_first_cash_days"] == 85
    _assert_conservation(cal, 96000.0, 0.0)


def test_archetype_3_standard_decree_ao_travaux_monthly_avance_and_retenue():
    cal = compute_payment_calendar(
        source_type="ao",
        contract_total_ttc=2_400_000.0,
        cost_total_ht=1_600_000.0,
        dce_text=(
            "Délai d'exécution : 6 mois. Facturation mensuelle par décomptes provisoires. "
            "Avance de 10%. Retenue de garantie fixée à 7%, pouvant être remplacée par une caution bancaire. "
            "Nantissement autorisé."
        ),
        regulation_regime="decree_2_22_431",
        retenue_garantie_pct=7.0,
        warranty_months=12,
        caution_definitive_pct=3.0,
    )
    assert cal["cadence"] == "monthly"
    assert cal["execution_days"] == 180
    assert cal["avance_pct"] == 10.0
    assert cal["retenue_substitution_allowed"] is True
    assert cal["nantissement_allowed"] is True
    assert any(e["type"] == "avance" for e in cal["base"]["events"])
    assert any(e["type"] == "retenue_release" for e in cal["base"]["events"])
    _assert_conservation(cal, 2_400_000.0, 7.0)


def test_archetype_4_sdl_10001058064_semi_annual_retenue_36m_and_mixed_kits():
    cal = compute_payment_calendar(
        source_type="ao",
        contract_total_ttc=453366.10,
        cost_total_ht=266600.0,
        dce_text=(
            "Durée d'une année. Paiement tous les six mois. "
            "La retenue de garantie est fixée à 7%. Article 18 : Nantissement."
        ),
        regulation_regime="internal_sdl",
        payment_days_hint=180,
        warranty_months=36,
        retenue_garantie_pct=7.0,
        caution_provisoire_mad=14000.0,
        caution_definitive_pct=3.0,
        bpde_lines=[
            {"ref": "BPDE01-P1", "designation": "Entretien systématique ponts bascules", "qty": 36},
            {"ref": "BPDE01-P4", "designation": "Fourniture de Kit Indicateur Mettler Toledo", "qty": 1},
        ],
    )
    assert cal["cadence"] == "semi_annual"
    assert cal["evidence_tags"]["cadence"] == "PDF_VERBATIM"
    assert cal["evidence_tags"]["payment_delay_after_invoice_days"] == "HYPOTHESE"  # SDL internal rule
    # S1: 180 (worked) + 30 (PV) + 60 (payment) = 270 days; stress = 330 days
    assert cal["effective_first_cash_days"] == 270
    assert cal["effective_stress_cash_days"] == 330
    assert cal["base"]["peak_bfr_mad"] > 100000.0
    assert any("facturables dès livraison" in q for q in cal["buyer_questions"])
    assert any("remplacée par une caution bancaire" in q for q in cal["buyer_questions"])
    _assert_conservation(cal, 453366.10, 7.0)


def test_reconcile_syncs_payment_calendar_and_catches_broken_conservation():
    cal = compute_payment_calendar(
        source_type="ao",
        contract_total_ttc=453366.10,
        cost_total_ht=266600.0,
        regulation_regime="internal_sdl",
        payment_days_hint=180,
        retenue_garantie_pct=7.0,
    )
    rep = {
        "pricing_limits": {
            "regulation_regime": "internal_sdl",
            "payment_days": 180,
            "payment_calendar": cal,
        },
        "commercial_analysis": {},
        "opportunity": {"payment_terms_days": 180},
        "procurement_compliance": {},
    }
    fixed = reconcile_v3_report(rep)
    assert fixed["commercial_analysis"]["working_capital"]["effective_first_cash_days"] == cal["effective_first_cash_days"]
    assert fixed["commercial_analysis"]["working_capital"]["peak_bfr_mad"] == cal["base"]["peak_bfr_mad"]
    assert validate_report_invariants(fixed) == []

    # Tampered conservation flag must fail invariant gate
    fixed["pricing_limits"]["payment_calendar"]["conservation_ok"] = False
    assert "payment_calendar_conservation_failed" in validate_report_invariants(fixed)


def test_project_timeline_monotonic_order_challenges_and_t0_shift():
    from datetime import date

    cal = compute_payment_calendar(
        source_type="ao",
        contract_total_ttc=453366.10,
        cost_total_ht=266600.0,
        dce_text=(
            "Durée d'une année. Paiement tous les six mois. "
            "La retenue de garantie est fixée à 7%. Préavis de deux (2) mois. Article 18 : Nantissement."
        ),
        regulation_regime="internal_sdl",
        payment_days_hint=180,
        warranty_months=36,
        retenue_garantie_pct=7.0,
        caution_provisoire_mad=14000.0,
        caution_definitive_pct=3.0,
        deadline_at="2026-12-02 10:00:00+00:00",
        published_at="2026-11-10",
        visite_date="20/11/2026 10:00",
        visite_obligatoire=True,
        contract_form="reconductible",
        reconductible_max_years=3,
        penalty_per_day_mad=500.0,
        penalty_cap_pct=10.0,
        today=date(2026, 12, 27),
    )
    tl = cal["project_timeline"]
    by_id = {m["id"]: m for m in tl["milestones"]}

    # Strict chronological ordering
    assert by_id["PUB"]["date_iso"] <= by_id["VISITE"]["date_iso"]
    assert by_id["VISITE"]["date_iso"] <= by_id["DEADLINE"]["date_iso"]
    assert by_id["DEADLINE"]["date_iso"] <= by_id["AWARD"]["date_iso"]
    assert by_id["AWARD"]["date_iso"] <= by_id["START_T0"]["date_iso"]
    assert by_id["START_T0"]["date_iso"] <= by_id["RENEWAL_NOTICE"]["date_iso"]
    assert by_id["RENEWAL_NOTICE"]["date_iso"] <= by_id["EXEC_END"]["date_iso"]
    assert by_id["EXEC_END"]["date_iso"] <= by_id["REC_DEF"]["date_iso"]

    # Every PAYMENT milestone matches payment_calendar cash_day offset from T0
    for pm in tl["payment_milestones"]:
        assert pm["category"] == "PAYMENT"
        assert pm["criticality"] == "CRITICAL"
        assert pm["stress_day_from_t0"] == pm["day_from_t0"] + 60

    # Challenges detected on real SDL calendar
    codes = {c["code"] for c in tl["challenges"]}
    assert "QUOTE_EXPIRY_DEAD_ZONE" in codes
    assert "LONG_RETENUE_LOCKUP" in codes
    assert "RECONDUCTION_NOTICE" in codes

    # Shifting T0 by +30 days MUST freeze pre-bid dates & shift every downstream date by exactly +30 days
    cal_shifted = compute_payment_calendar(
        source_type="ao",
        contract_total_ttc=453366.10,
        cost_total_ht=266600.0,
        dce_text="Durée d'une année. Paiement tous les six mois. Retenue de garantie fixée à 7%.",
        regulation_regime="internal_sdl",
        payment_days_hint=180,
        warranty_months=36,
        retenue_garantie_pct=7.0,
        deadline_at="2026-12-02 10:00:00+00:00",
        visite_date="20/11/2026 10:00",
        visite_obligatoire=True,
        start_date_override="2027-03-02",
        today=date(2026, 12, 27),
    )
    sb = {m["id"]: m for m in cal_shifted["project_timeline"]["milestones"]}
    assert sb["VISITE"]["date_iso"] == by_id["VISITE"]["date_iso"]
    assert sb["DEADLINE"]["date_iso"] == by_id["DEADLINE"]["date_iso"]
    assert sb["START_T0"]["date_iso"] == "2027-03-02"
    assert sb["START_T0"]["certainty"] == "EXACT"
    assert sb["EXEC_END"]["date_iso"] > by_id["EXEC_END"]["date_iso"]
    assert sb["PAY_1"]["date_iso"] > by_id["PAY_1"]["date_iso"]


def test_sdl_10001058064_art11_2_rc_art13_and_split_invoices():
    """Verbatim CPS Art. 11.2, Art. 13 & RC Art. 13 fixes on #10001058064."""
    from datetime import date

    dce = (
        "Durée d'une année. "
        "ARTICLE 11.2 : Réception définitive. Après la réception provisoire de l'ensemble des interventions "
        "durant l'année, il sera procédé à la réception définitive des prestations réalisées à la fin du marché. "
        "ARTICLE 13 : MODALITES DE REGLEMENT. Le paiement sera effectué tous les six mois après dépôt d'une facture "
        "dument valable accompagné d'un PV de réception. Le prestataire doit libeller deux factures séparées en 3 exemplaires. "
        "La retenue de garantie est fixée à 7%. "
        "RC ARTICLE 13 : DELAI DE VALIDITE DES 01118155 : Les soumissionnaires restent engagés par leurs offres "
        "pendant quatre-vingt-dix (90) jours, à compter de la date d'ouverture des plis."
    )
    cal = compute_payment_calendar(
        source_type="ao",
        contract_total_ttc=524778.14,
        cost_total_ht=317000.0,
        dce_text=dce,
        regulation_regime="internal_sdl",
        payment_days_hint=180,
        warranty_months=36,
        retenue_garantie_pct=7.0,
        caution_provisoire_mad=14000.0,
        caution_definitive_pct=3.0,
        deadline_at="2026-12-02 10:00:00+00:00",
        published_at="2026-11-10",
        visite_date="20/11/2026 10:00",
        visite_obligatoire=True,
        today=date(2026, 12, 27),
    )
    assert cal["conservation_ok"] is True
    # CPS Art. 11.2 releases retenue at end of 12m market, NOT +36m hardware-only warranty
    assert cal["retenue_release_months"] == 0
    assert "Art. 11.2" in cal["retenue_release_note"]
    assert cal["billing_split_note"] and "2 factures séparées" in cal["billing_split_note"]
    # Buyer clarification added for 12m vs 36m kit warranty
    assert any("12 m" in q and "36 m" in q for q in cal["buyer_questions"])

    tl = cal["project_timeline"]
    assert tl["offer_validity_days"] == 90
    assert tl["reception_definitive_iso"] == tl["execution_end_iso"]
    assert tl["first_invoice_day_from_t0"] == 180
    assert tl["first_invoice_iso"] == "2027-07-30"
    assert tl["first_payment_iso"] == "2027-10-28"
    assert tl["billing_lag_note"] == "+30 j PV +60 j paie"
    # No bogus 36-month lockup challenge or 3-year warranty bar
    assert "LONG_RETENUE_LOCKUP" not in {c["code"] for c in tl["challenges"]}
    assert not any(p["id"] == "warranty" for p in tl["phases"])
    assert tl["last_payment_iso"] < "2028-06-01"


def test_pricing_limits_payment_calendar_fixed_point_parity():
    """compute_pricing_limits converges so payment_calendar.contract_total_ttc == recommended selling_price_ttc."""
    from types import SimpleNamespace
    from src.engine.v3.pricing_limits import compute_pricing_limits, sync_commercial_analysis_from_bpde
    from src.engine.v3.reconcile import validate_report_invariants

    bpde_lines = [
        {"ref": "BPDE01-P1", "designation": "Entretien pont bascule", "qty": 12, "unit": "Intervention", "qty_ocr_status": "verified_vision", "pu_ht": 15000.0, "pu_source": "ai_estimate"},
        {"ref": "BPDE02-P1", "designation": "Etalonnage organisme agréé", "qty": 4, "unit": "Intervention", "qty_ocr_status": "verified_vision", "pu_ht": 30000.0, "pu_source": "ai_estimate"},
    ]
    pl = compute_pricing_limits(
        source_type="ao",
        ao_detail=SimpleNamespace(estimation_mad=563880.0, caution_provisoire_mad=14000.0, retenue_garantie_pct=7.0, visite_obligatoire=True, visite_date="20/11/2026 10:00"),
        dce_text="Règlement des marchés de Casablanca Prestations. Durée d'une année. Paiement tous les six mois. Retenue de garantie fixée à 7%. Réception définitive à la fin du marché.",
        llm_evidence={"bpde_lines": bpde_lines, "retenue_garantie_pct": 7.0, "payment_days": 180, "warranty_months": 36},
        bpde_overrides=[
            {"ref": "BPDE01-P1", "qty": 12, "pu_ht": 15000.0, "pu_source": "ai_estimate"},
            {"ref": "BPDE02-P1", "qty": 4, "pu_ht": 30000.0, "pu_source": "ai_estimate"},
        ],
    )
    ca = sync_commercial_analysis_from_bpde({"recommended_price": {"margin_pct": 25.0}}, pl)
    pcal_tot = float(pl["payment_calendar"]["contract_total_ttc"])
    sell_ttc = float(ca["recommended_price"]["selling_price_ttc"])
    assert abs(pcal_tot - sell_ttc) <= 1.0, f"drift: pcal={pcal_tot} vs sell={sell_ttc}"

    # Verify invariant catches drift
    bad_pl = {**pl, "payment_calendar": {**pl["payment_calendar"], "contract_total_ttc": sell_ttc + 5735.62}}
    issues = validate_report_invariants({"pricing_limits": bad_pl, "commercial_analysis": ca, "executive_summary": {"recommended_price_ttc": sell_ttc}})
    assert any("payment_calendar_total_drift" in i for i in issues)


def test_execution_months_parens_cadence_guard_and_timeline_labels():
    """Fixes for #10001047944: six (06) mois -> 180j, confidentiality 'trimestrielle' != quarterly billing, Avance -> P1 (not P2), labeled lanes & bfr_curve."""
    from datetime import date
    from src.engine.v3.payment_calendar import _extract_execution_days, _detect_cadence

    dce = (
        "Délai d’exécution : Le délai d’exécution est de six (06) mois pour chacun des 2 portails. "
        "Fournir sur base trimestrielle, un engagement du respect des clauses de confidentialités et des obligations de sécurité. "
        "Une avance de 10% est accordée. Retenue de garantie fixée à 7%."
    )
    ed, etag, _ = _extract_execution_days(dce, is_bdc=False)
    assert ed == 180
    assert etag == "PDF_VERBATIM"

    cad, _, _ = _detect_cadence(dce, is_bdc=False, llm_ev={}, payment_days_hint=None)
    assert cad == "single_delivery"  # NOT false-positive "quarterly" from confidentiality clause!

    cal = compute_payment_calendar(
        source_type="ao",
        contract_total_ttc=6049378.50,
        cost_total_ht=3950000.0,
        dce_text=dce,
        regulation_regime="decree_2_22_431",
        retenue_garantie_pct=7.0,
        caution_provisoire_mad=60000.0,
        caution_definitive_pct=3.0,
        deadline_at="2027-02-10 10:00:00+00:00",
        published_at="2026-12-25",
        today=date(2026, 12, 27),
    )
    tl = cal["project_timeline"]
    shorts = [p["short_label"] for p in tl["payment_milestones"]]
    assert shorts[0] == "Avance"
    assert shorts[1] == "P1"  # Never skips P1!
    assert len(tl["bfr_curve"]) >= 4
    for m in tl["milestones"]:
        if m["category"] != "PAYMENT":
            assert m.get("short_label")
            assert m.get("lane") in (0, 1)
