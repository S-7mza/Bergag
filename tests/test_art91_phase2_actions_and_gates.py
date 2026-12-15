"""Phase 2 tests: title action axis, scoped exclusions vs soft negatives, macro calibration, and abstention gate."""
from __future__ import annotations

from src.engine.art91_mapping import (
    detect_title_action,
    load_art91_mappings,
    match_annexe4_signals,
)


def test_detect_title_action_separates_purchase_install_maintenance_and_purpose_clauses():
    assert detect_title_action("Achat d'ordinateurs portables") == "fourniture"
    assert detect_title_action("Fourniture de tuyaux PEHD destinés aux travaux d'entretien") == "fourniture"
    assert detect_title_action("Fourniture et pose d'ascenseurs") == "installation"
    assert detect_title_action("Maintenance du matériel informatique et infogérance") == "maintenance"
    assert detect_title_action("Travaux d'entretien et de réparation des bâtiments administratifs") == "travaux"
    assert detect_title_action("Mission d'AMOA et élaboration des études techniques") == "etude"
    assert detect_title_action("Prestation de nettoyage des locaux et gardiennage") == "service"
    assert detect_title_action("Affermage et exploitation du marché de gros") == "concession"


def test_scoped_exclusions_and_soft_negative_signals_do_not_blindly_delete_detail_hits():
    mini_cat = {
        "annexe4_fourn_bureau_test": {
            "macro_category": "Fournitures",
            "default_work_type": "fourniture",
            "label": "Fournitures de bureau",
            "line_item_signals": {
                "priority": ["fourniture de bureau"],
                "strong": ["notebook", "papier a4"],
            },
            "title_exclusions": ["prestation d'impression"],
            "negative_signals": ["imprimerie"],
            "line_item_exclusions": ["impression de brochures"],
        }
    }

    # If the exclusion only sits in a secondary detail line (not the title), soft penalty applies
    # instead of killing a clear "Achat de fourniture de bureau" title.
    res = match_annexe4_signals(
        "Achat de fourniture de bureau | Notebook A5 et impression de brochures corporate",
        mini_cat,
        title_text="Achat de fourniture de bureau",
        designations_text="Notebook A5 | impression de brochures corporate",
    )
    assert res is not None
    assert res["code"] == "annexe4_fourn_bureau_test"

    # When title itself explicitly triggers title_exclusions or title-level line_item_exclusions, hard veto blocks it.
    vetoed = match_annexe4_signals(
        "Prestation d'impression de brochures | papier A4",
        mini_cat,
        title_text="Prestation d'impression de brochures",
        designations_text="papier A4",
    )
    assert vetoed is None


def test_macro_category_hint_penalizes_cross_macro_but_does_not_hard_block_annexe4():
    load_art91_mappings.cache_clear()
    cat = load_art91_mappings()["annexe4_catalog"]

    # Legal Annexe 4 rule: buying trees/plants is legally Travaux (espaces verts) even when
    # the portal files it under Fournitures. Strong domain evidence overcomes the -2.5 macro penalty.
    trees = match_annexe4_signals(
        "Achat d'arbres et de plantes | Ficus Retusa Nitida",
        cat,
        macro_category_hint="Fournitures",
        title_text="Achat d'arbres et de plantes",
        designations_text="Ficus Retusa Nitida",
    )
    assert trees is not None
    assert trees["code"] == "annexe4_trav_espaces_verts"


def test_abstention_margin_gate_flags_review_and_strict_mode_drops_uncertain():
    mini_cat = {
        "annexe4_cat_x": {
            "macro_category": "Fournitures",
            "label": "Category X",
            "line_item_signals": {"strong": ["equipement audio"]},
            "line_item_exclusions": [],
        },
        "annexe4_cat_y": {
            "macro_category": "Fournitures",
            "label": "Category Y",
            "line_item_signals": {"strong": ["equipement video"]},
            "line_item_exclusions": [],
        },
    }
    # Near tie (margin = 0.0 < 1.5) -> "review" status with runner_up telemetry; strict mode returns None
    near_tie = match_annexe4_signals("Achat equipement audio et equipement video", mini_cat)
    assert near_tie is not None
    assert near_tie["match_status"] == "review"
    assert near_tie["margin"] == 0.0
    assert near_tie["runner_up_code"] in {"annexe4_cat_x", "annexe4_cat_y"}

    strict = match_annexe4_signals(
        "Achat equipement audio et equipement video",
        mini_cat,
        return_review_as_unresolved=True,
    )
    assert strict is None


def test_purpose_clause_split_separates_receptions_stands_and_lab_analyses_from_etudes():
    load_art91_mappings.cache_clear()
    cat = load_art91_mappings()["annexe4_catalog"]

    # Receptions held *during* an audit or training workshop must stay Evenementiel, not Etudes
    for title in (
        "Organisation des réceptions dans le cadre du deuxième audit de suivi de la certification ISO 9001 :2015 du système de management de la qualité",
        "Organisation de Réception dans le cadre de l'audit SEMAC du LSSMM-CR Tanger",
        "Réception dans le cadre de l'atelier de formation sur les techniques d'identification des larves des céphalopodes",
    ):
        assert detect_title_action(title) == "service"
        res = match_annexe4_signals(title, cat, macro_category_hint="Services", title_text=title)
        assert res is not None and res["code"] == "annexe4_serv_impression_evenementiel", (title, res)

    # Stand design/build/fitting belongs in Evenementiel
    stand_title = "Conception, fabrication, aménagement et équipement du stand de l'INRH (Clé en main) de 60 m2 avec montage et démontage"
    stand_res = match_annexe4_signals(stand_title, cat, macro_category_hint="Services", title_text=stand_title)
    assert stand_res is not None and stand_res["code"] == "annexe4_serv_impression_evenementiel"

    # Sanitary/chemical/microbiological lab analyses belong in sante_analyses, not Etudes
    for lab_title in (
        "Demande d'analyse du plomb, du cadmium et de l'arsenic inorganique dans les échantillons de la surveillance sanitaire et de l'étude de zone.",
        "Réalisation d'analyses physico-chimiques et microbiologiques du jus de cuisson avant et après traitement",
    ):
        lab_res = match_annexe4_signals(lab_title, cat, macro_category_hint="Services", title_text=lab_title)
        assert lab_res is not None and lab_res["code"] == "annexe4_serv_sante_analyses", (lab_title, lab_res)

    # Actual training, technical studies, and judicial/conformity audits stay in Etudes
    for study_title in (
        "Organisation d'une formation-Team Building au profit du personnel de l'INRH.",
        "Etude technique et élaboration des TDR relatifs aux travaux de mise en conformité des réseaux gaz",
        "Prestations d'expertise judiciaire maritime pour l'audit de conformité technique des livrables",
    ):
        assert detect_title_action(study_title) == "etude"
        st_res = match_annexe4_signals(study_title, cat, macro_category_hint="Services", title_text=study_title)
        assert st_res is not None and st_res["code"] == "annexe4_serv_etudes_conseil_formation", (study_title, st_res)
        assert st_res["match_status"] == "accepted"

    # Ship/deck mechanical repair (not just contiguous "réparation du navire") hits maintenance of technical equipment
    ship_title = "Visite, inspection, réparation et changement des garnitures des freins de guindeaux Bd/Td du navire AL HASSAN AL MARRAKCHI de l’INRH"
    assert detect_title_action(ship_title) == "maintenance"
    ship_res = match_annexe4_signals(ship_title, cat, macro_category_hint="Services", title_text=ship_title)
    assert ship_res is not None and ship_res["code"] == "annexe4_serv_entretien_clim_elec", ship_res
    assert ship_res["match_status"] == "accepted"

    # Anchor supply still goes to industrial/technical supplies, not ship maintenance
    anchor_title = "fourniture d’ancre pour le navire école Al Mounir de l’ITPM Larache"
    anchor_res = match_annexe4_signals(anchor_title, cat, macro_category_hint="Fournitures", title_text=anchor_title)
    assert anchor_res is not None and anchor_res["code"] == "annexe4_fourn_equipements_techniques_industriels", anchor_res


def test_action_confirmed_contextual_gate_and_macro_nature_layer():
    from src.engine.art91_mapping import infer_macro_nature_layer

    load_art91_mappings.cache_clear()
    cat = load_art91_mappings()["annexe4_catalog"]

    # Action ("Acquisition" -> fourniture) + 1 aligned domain cue ("mobilier") resolves cleanly
    mob_res = match_annexe4_signals("Acquisition de mobilier pour la faculté", cat, title_text="Acquisition de mobilier pour la faculté")
    assert mob_res is not None and mob_res["code"] == "annexe4_fourn_mobilier"
    assert mob_res["action_confirmed"] is True

    # "Achat" + "nettoyage" -> hygiene supplies (Fournitures), whereas "Prestation" + "nettoyage" -> cleaning service
    buy_clean = match_annexe4_signals("Achat de matériel de nettoyage", cat, title_text="Achat de matériel de nettoyage")
    assert buy_clean is not None and buy_clean["code"] == "annexe4_fourn_hygiene_desinfection"
    serv_clean = match_annexe4_signals("Prestation de nettoyage des bureaux", cat, title_text="Prestation de nettoyage des bureaux")
    assert serv_clean is not None and serv_clean["code"] == "annexe4_serv_nettoyage_gardiennage"

    # Residual opaque title with "Achat" returns None for Annexe 4, while macro fallback layer identifies Fournitures
    assert match_annexe4_signals("Achat de matériel pour LSSMM", cat, title_text="Achat de matériel pour LSSMM") is None
    macro_fourn = infer_macro_nature_layer("Achat de matériel pour LSSMM")
    assert macro_fourn["macro_category"] == "Fournitures"
    assert macro_fourn["icon"] == "📦"
    macro_serv = infer_macro_nature_layer("Prestation de support logistique diverse")
    assert macro_serv["macro_category"] == "Services"
    assert macro_serv["icon"] == "🛠️"
    macro_trav = infer_macro_nature_layer("Travaux divers de génie")
    assert macro_trav["macro_category"] == "Travaux"
    assert macro_trav["icon"] == "🏗️"
