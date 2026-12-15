from src.engine.art91_mapping import load_art91_mappings, match_annexe4_signals


def test_annexe4_signals_cover_all_major_moroccan_bdc_categories_without_false_positives():
    load_art91_mappings.cache_clear()
    cat = load_art91_mappings()["annexe4_catalog"]

    positive_cases = [
        ("Achat de micro-datacenter et baie informatique", "annexe4_fourn_it_materiel"),
        ("Acquisition d'ordinateurs portables et onduleurs", "annexe4_fourn_it_logiciels"),
        ("Fournitures de bureau et ramettes de papier A4", "annexe4_fourn_bureau_papeterie"),
        ("Achat de mobilier de bureau et armoires métalliques", "annexe4_fourn_mobilier"),
        ("Fourniture de gasoil et lubrifiants pour flotte", "annexe4_fourn_carburants"),
        ("Fournitures de consommables médicaux et réactifs de laboratoire", "annexe4_fourn_medicaments_reactifs"),
        ("Achat de produits désinfectants et détergents", "annexe4_fourn_hygiene_desinfection"),
        ("Achat de ciment, plomberie et petit outillage", "annexe4_fourn_materiaux_outillage"),
        ("Fourniture de tenues de travail et chaussures de sécurité", "annexe4_fourn_habillement"),
        ("Achat de pièces de rechange pour véhicules et engins", "annexe4_fourn_pieces_auto"),
        ("Acquisition de denrées alimentaires pour cantine", "annexe4_fourn_denrees_alimentaires"),
        ("Acquisition de véhicule utilitaire et ambulance", "annexe4_fourn_vehicules_engins"),
        ("Maintenance du matériel informatique et infogérance", "annexe4_serv_entretien_it"),
        ("Maintenance climatisation et ascenseurs", "annexe4_serv_entretien_clim_elec"),
        ("Entretien et réparation des véhicules et vidange", "annexe4_serv_entretien_vehicules"),
        ("Réparation de mobilier de bureau et maintenance photocopieurs", "annexe4_serv_entretien_mobilier_bureau"),
        ("Prestation de nettoyage des locaux et gardiennage", "annexe4_serv_nettoyage_gardiennage"),
        ("Mission d'AMOA et élaboration des études techniques", "annexe4_serv_etudes_conseil_formation"),
        ("Prestation de pause-café, traiteur et impression de brochures", "annexe4_serv_impression_evenementiel"),
        ("Acquisition de billet d'avion pour missions", "annexe4_serv_transport_courrier"),
        ("Travaux de peinture, étanchéité et faux plafond", "annexe4_trav_amenagement_entretien"),
        ("Travaux de VRD, voirie et assainissement liquide", "annexe4_trav_vrd_eau_genie_civil"),
        ("Entretien des espaces verts et élagage", "annexe4_trav_espaces_verts"),
        ("Fourniture et pose d'ascenseurs et système de sécurité incendie", "annexe4_trav_equipements_techniques"),
        ("Affermage et exploitation du marché de gros", "hors_champ_affermage_concession"),
        ("Achat de fourniture de bureau | Coffret Notebook 16x22 cm", "annexe4_fourn_bureau_papeterie"),
        ("Achat de Matériel scientifique | imprimante 3D Bambu Lab", "annexe4_fourn_medicaments_reactifs"),
        ("Achat de produits bruts des carrières | Sable et gravette", "annexe4_fourn_materiaux_outillage"),
        ("Achat d'arbres et de plantes | Ficus Retusa", "annexe4_trav_espaces_verts"),
        ("Prestations d'hôtellerie et d'hébergement | chambre simple", "annexe4_serv_impression_evenementiel"),
        ("Réalisation de levés topographiques | plan situation", "annexe4_serv_etudes_conseil_formation"),
        ("Achat de Pecticides et Insecticides", "annexe4_fourn_hygiene_desinfection"),
        ("Achat de fournitures pour matériel technique et informatique | Tonner Canon", "annexe4_fourn_it_logiciels"),
        ("Achat de Gazoil pour l'aménagement des pistes", "annexe4_fourn_carburants"),
        ("ACHAT D'ARTICLE DE SPORT | SURVETEMENT", "annexe4_fourn_habillement"),
        ("Fourniture de la literie et couvertures", "annexe4_fourn_habillement"),
        ("ACHAT DES DRAPEAUX | Drapeau marocain", "annexe4_fourn_habillement"),
        ("LOCATION D'ENGINS | LOCATION NIVLEUSE AVEC CHAUFFEUR ET GAZOIL", "annexe4_serv_transport_courrier"),
        ("Prestation d’impression | Impression du Guide des métiers", "annexe4_serv_impression_evenementiel"),
        ("Achat de photocopieur | Copieur Konica Minolta Bizhub", "annexe4_fourn_it_logiciels"),
        ("Achat de matériel de cuisine | Bouilloire électrique et réfrigérateur", "annexe4_fourn_cuisine_electromenager"),
        ("Analyses médicales au profit des détenus", "annexe4_serv_sante_analyses"),
        ("Fourniture de Tout-venant destiné à l'aménagement des pistes | GNF1", "annexe4_fourn_materiaux_outillage"),
        ("Achat de produits d'impression pour copieur UTAX | Kit maintenance d'origine", "annexe4_fourn_it_logiciels"),
        ("TRAVAUX D'INSTALLATION D'AUVENTS AU PARKING | ABRI POUR VEHICULES", "annexe4_trav_amenagement_entretien"),
        ("Travaux d’installation et de mise en service d’un système de vidéo surveillance | DISQUE DURE 2TB", "annexe4_trav_equipements_techniques"),
        ("Travaux de remise à niveau de l’installation de la machine frigorifique de la fabrique de glace", "annexe4_serv_entretien_clim_elec"),
        ("Restauration au profit des personnes mobilisées | Sandwiches Fourniture de LUNCH BOX", "annexe4_serv_impression_evenementiel"),
        ("Travaux d’entretien et de réparation courants des bâtiments administratifs", "annexe4_trav_amenagement_entretien"),
        ("Travaux d'entretien, de peinture, de menuiserie et d'aménagement intérieur", "annexe4_trav_amenagement_entretien"),
        ("Fourniture de tuyaux en polyéthylène haute densité (PEHD) destinés aux travaux d'entretien", "annexe4_fourn_materiaux_outillage"),
        ("Travaux d'entretien et de réparation | GROS ŒUVRE - REVETEMENT Démolition de cloisons", "annexe4_trav_amenagement_entretien"),
        ("Achat de fourniture de bureau | Coffret VIP personnalisé avec impression de logo", "annexe4_fourn_bureau_papeterie"),
        ("Formation des enseignants - intelligence artificielle appliquée", "annexe4_serv_etudes_conseil_formation"),
        ("Entretien et réparation du matériel de bureau | Réparation du Photocopieur Canon IR 2425", "annexe4_serv_entretien_mobilier_bureau"),
        ("Entretien, réparation et remplacement des pièces défectueuses de matériels informatiques", "annexe4_serv_entretien_it"),
        ("Acquisition de buses armées | Buses armées Ø 600 Classe 135A", "annexe4_fourn_materiaux_outillage"),
        ("Achat d'enrobé à froid pour les travaux de réfection des voies", "annexe4_fourn_materiaux_outillage"),
        ("Achat de papier blanc laser A4 pour impression pour le compte de la DR", "annexe4_fourn_bureau_papeterie"),
        ("Achat des produits afférents à l'hygiène, à la désinfection et au nettoyage des locaux", "annexe4_fourn_hygiene_desinfection"),
        ("Entretien et réparations des climatiseurs | Recharge en gaz frigorigène", "annexe4_serv_entretien_clim_elec"),
        ("ENTRETIEN ET MAINTENANCE DES PHOTOCOPIEURS", "annexe4_serv_entretien_mobilier_bureau"),
        ("Maintenance et réparation d'échographe de marque GE MEDICAL SYSTEMS", "annexe4_serv_entretien_clim_elec"),
        ("Entretien et réparation des immeubles | Démolition des murs et peinture", "annexe4_trav_amenagement_entretien"),
        ("Achat de produits d'impressions | RICOH SP 330L CARTOUCHE D'IMPRESSION NOIR", "annexe4_fourn_it_logiciels"),
        ("Acquisition de matelas | Matelas à ressorts 90x190 cm", "annexe4_fourn_mobilier"),
        ("Achat des instruments médicaux chirurgicaux", "annexe4_fourn_medicaments_reactifs"),
        ("Impression d'un ouvrage | couverture couleur 300 g", "annexe4_serv_impression_evenementiel"),
    ]

    for title, expected_code in positive_cases:
        res = match_annexe4_signals(title, cat)
        assert res is not None, f"Unclassified: {title}"
        assert res["code"] == expected_code, f"{title} -> {res['code']} (expected {expected_code})"


def test_annexe4_word_boundary_and_exclusion_anti_false_positive_guards():
    load_art91_mappings.cache_clear()
    cat = load_art91_mappings()["annexe4_catalog"]

    # Word boundary: "bureau" must NOT trigger "eau", "ledit" must NOT trigger "LED"
    # Single weak contextual word alone ("fourniture" or "étude") must NOT trigger a match
    assert match_annexe4_signals("Achat de divers articles non précisés", cat) is None
    assert match_annexe4_signals("Dossier administratif ledit marché", cat) is None

    # Disambiguation: vehicle repair must NOT hit building maintenance
    veh = match_annexe4_signals("Entretien et réparation des véhicules de service", cat)
    assert veh is not None and veh["code"] == "annexe4_serv_entretien_vehicules"

    # Disambiguation: medical repair must NOT hit cleaning/gardiennage
    med = match_annexe4_signals("Réparation équipement médical et maintenance biomédicale", cat)
    assert med is not None and med["code"] == "annexe4_serv_entretien_clim_elec"

    # Disambiguation: annual elevator maintenance must NOT hit installation travaux
    elev_maint = match_annexe4_signals("Entretien annuel et maintenance préventive ascenseur", cat)
    assert elev_maint is not None and elev_maint["code"] == "annexe4_serv_entretien_clim_elec"

    # Anti-FP: Pause cafe with "biscuit sablé" must NOT match sand (materiaux)
    pause = match_annexe4_signals("Pause café pour le 20/12/2026 | biscuit sablé", cat)
    assert pause is not None and pause["code"] == "annexe4_serv_impression_evenementiel"

    # Anti-FP: Book/register printing with "couverture" must NOT match habillement
    reg = match_annexe4_signals("IMPRESSION DE REGISTRES ET DE CAHIERS | couverture cartonnée", cat)
    assert reg is not None and reg["code"] == "annexe4_serv_impression_evenementiel"

    # Anti-FP: SUV purchase for "Groupement Sanitaire" with "Transmission / carburant : Essence"
    # must match annexe4_fourn_vehicules_engins (NOT materiaux_outillage via "sanitaire" nor carburants)
    veh_suv = match_annexe4_signals(
        "Achat de véhicule de fonction pour les besoins du Groupement Sanitaire Territorial",
        cat,
        macro_category_hint="Fournitures",
        title_text="Achat de véhicule de fonction pour les besoins du Groupement Sanitaire Territorial",
        designations_text="SUV hybride rechargeable (PHEV), neuf — Transmission / carburant : Intégrale AWD / Essence",
    )
    assert veh_suv is not None
    assert veh_suv["code"] == "annexe4_fourn_vehicules_engins"
    assert veh_suv["match_status"] == "accepted"
