import pytest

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


def test_annexe4_closed_avis_wave_precision_and_recall():
    load_art91_mappings.cache_clear()
    cat = load_art91_mappings()["annexe4_catalog"]

    cases = [
        ("Achat de consommables dans le cadre du projet APRT 2026 OMAR", "Plaque universelle de prototypage électronique simple face substrat FR-4 pastilles cuivrées", "annexe4_fourn_it_materiel"),
        ("ACHAT DE FOURNITURE TELECOMMUNICATION AU PROFIT DU SECRÉTARIAT GÉNÉRAL", "Poste ALCATEL 4035 | module d'extension | Poste ALCATEL 4020", "annexe4_fourn_it_materiel"),
        ("ACQUISITION ET INSTALLATION D'UN TERMINAL DE COMMUNICATION SATELLITAIRE MARITIME", "Terminal de communication satellitaire maritime Thuraya MarineStar", "annexe4_fourn_it_materiel"),
        ("Fourniture et pose de plaques signalétiques et de signalisation", "Fourniture et pose de plaque signalétique trilingue en support métallique", "annexe4_trav_equipements_techniques"),
        ("Travaux d'installation des fontaines pour L'ESEF-BM", "Travaux d'installation d'une fontaine à eau potable réfrigérée en acier inoxydable", "annexe4_trav_equipements_techniques"),
        ("Achat de Timbre Postaux du Maroc", "Timbre Postaux du Maroc", "annexe4_fourn_bureau_papeterie"),
        ("Souscription d'abonnements annuels à un service cloud", "Creative Cloud Pro Abonnement annuel Photoshop Acrobat Pro", "annexe4_fourn_it_logiciels"),
        ("Envoi de SMS transactionnels et d'OTP depuis la plateforme", "Envoi de SMS transactionnels et d'OTP", "annexe4_fourn_it_logiciels"),
        ("Achat de films destiné au service de radiologie", "FILMS NUMERIQUES POUR DEVELOPPEMENT LASER SEC FUJIFILM", "annexe4_fourn_medicaments_reactifs"),
        ("Achat d'instrumentation médico-technique", "CASSETTE DE STERILISATION A PEROXYDE D'HYDROGENE POUR STERILISATEUR PLASMA", "annexe4_fourn_medicaments_reactifs"),
        ("ACHAT DE CONSOMABLES POUR LE BLOC OPERATOIRE", "Fil résorbable monofilament polydioxanone | Drain de Redon N°16", "annexe4_fourn_medicaments_reactifs"),
        ("Achat de réactif dans le cadre du Projet 1458.", "Réactif Agarose | TAE Buffer | GeneRuler DNA ladder", "annexe4_fourn_medicaments_reactifs"),
        ("Achat de Matières premières.", "Acide sulfurique concentré H2SO4 | Chlorure de sodium | Méthanol pur | Acétone pur", "annexe4_fourn_medicaments_reactifs"),
        ("ACQUISITION D'EXTINCTEURS AU DIOXYDE DE CARBONE (CO2).", "FOURNITURE ET POSE D'EXTINCTEUR DIOXYDE DE CARBONE 10 KG", "annexe4_fourn_equipements_techniques_industriels"),
        ("Acquisition de matériel électroportatif. Meuleuse d'angle sans fil.", "Meuleuse 18V batterie Li-Ion", "annexe4_fourn_equipements_techniques_industriels"),
        ("Acquisition des pompes au profit de la commune", "Fourniture pompe DEVERSO 7.5 kW", "annexe4_fourn_equipements_techniques_industriels"),
        ("ACHAT DE RATICIDES DESTINE AU SERVICE DE SANTE", "RATICIDE ANTICOAGULANT", "annexe4_fourn_hygiene_desinfection"),
        ("acquisition des poubelles.", "acquisition des poubelles en plastique 240 litre", "annexe4_fourn_hygiene_desinfection"),
        ("Entretien et réparation de véhicule de service", "DACIA LOGAN 4 injecteurs Pompe à eau", "annexe4_serv_entretien_vehicules"),
        ("Réparation des motocycles", "Moteur complet de moto DOCKER C90", "annexe4_serv_entretien_vehicules"),
        ("MAINTENANCE PREVENTIVE ET CORRECTIVE DES SYSTEMES DE CLIMATISATION", "Maintenance préventive et corrective des systèmes de climatisation", "annexe4_serv_entretien_clim_elec"),
        ("ENTRETIEN ET LA REPARATION DES INSTALLATIONS DU SYSTEME DE PROTECTION CONTRE L'INCENDIE", "RECHARGE EXTINCTEUR 9 KG A POUDRE", "annexe4_serv_entretien_clim_elec"),
        ("Entretien et réparation des matériels techniques pour l'hôpital provincial d'Azilal.", "Entretien et réparation du AUTOCLAVE 60L SHINVA", "annexe4_serv_entretien_clim_elec"),
        ("Maintenance préventive et corrective des dispositifs de vidéo projection", "Vidéoprojecteur nettoyage optique", "annexe4_serv_entretien_it"),
        ("Entretien et réparation du siège de la DPT à Tétouan", "Réparation cadres en bois | poncer et peindre les murs", "annexe4_trav_amenagement_entretien"),
        ("Fourniture et pose de verre trempé de 10 mm d'épaisseur avec profilés en aluminium", "verre trempé transparent avec profilés en aluminium", "annexe4_trav_amenagement_entretien"),
        ("L'équipe de préparation des repas des élèves de l'IMT", "Équipe de cuisson pour la préparation des repas des élèves", "annexe4_serv_impression_evenementiel"),
        ("LA LOCATION, L'AMENAGEMENT ET L'EQUIPEMENT DE CHAPITEAU DU SALON REGIONAL", "LOCATION ET EQUIPEMENT DE CHAPITEAU", "annexe4_serv_impression_evenementiel"),
        ("Réalisation d'une prise de vues aériennes par drone, établissement des ortho-images", "ortho-images et plans de restitution", "annexe4_serv_etudes_conseil_formation"),
        ("Prestation de collecte, d'évacuation et de traitement réglementaire des déchets dangereux", "Collecte transport traitement déchets dangereux", "annexe4_serv_sante_analyses"),
        ("Location d'une niveleuse pour l'aménagement des pistes", "Location d'une niveleuse avec chauffeur et carburant", "annexe4_serv_transport_courrier"),
        ("Remorquage de la bouée océanographique", "Remorquage à l'aide d'un moyen nautique", "annexe4_serv_transport_courrier"),
        ("ACHAT DE MATERIEL D’ENTRETIEN POINT D’EAU POUR LES PUITS ET POINTS D'EAU DANS DIFFERENTES ZONES DE LA COMMUNAUTE DE BOUKRAA", "", "annexe4_fourn_materiaux_outillage"),
        ("Entretien d'installations d'eau publique", "", "annexe4_trav_vrd_eau_genie_civil"),
        ("REPARATION DES POINTS D'EAU PUBLICS POUR LA COMMUNE BOUKRAA", "", "annexe4_trav_vrd_eau_genie_civil"),
        ("Fourniture, installation et mise en service d'une station de tête et de réseaux d'irrigation.", "", "annexe4_trav_vrd_eau_genie_civil"),
        ("fourniture, installation et mise en service des serres, des cultures plein champ et des cultures arboricultures.", "", "annexe4_trav_espaces_verts"),
        ("Acquisition D'équipements du coworking destines à la CMC MARRAKECH.", "", "annexe4_fourn_mobilier"),
        ("Fourniture administrative et de bureau pour le siège social de l'OFPPT", "", "annexe4_fourn_bureau_papeterie"),
        ("La location de deux stands personnalisés et équipés pour la participation de l'OFPPT", "", "annexe4_serv_impression_evenementiel"),
        ("Demande de prix relative à l'acquisition Système KNX et Automatisation", "", "annexe4_fourn_equipements_techniques_industriels"),
        ("Renouvèlement de certificat SSL", "", "annexe4_serv_entretien_it"),
        ("transit des toolbox mechatronics", "", "annexe4_serv_transport_courrier"),
        ("Fourniture, installation et mise en service d'un système de caméras individuelles", "", "annexe4_trav_equipements_techniques"),
        ("Achat de matériel, de câbles, coffrets de distribution", "", "annexe4_fourn_equipements_techniques_industriels"),
        ("Installation et mise en service d'un ascenseur neuf", "", "annexe4_trav_equipements_techniques"),
        ("Fourniture des sacs à paquetage militaire de sport", "", "annexe4_fourn_habillement"),
        ("Entretien et réparation des installations techniques", "", "annexe4_serv_entretien_clim_elec"),
        ("Achat des consommables d'impression pour la presse numérique Xerox", "", "annexe4_fourn_it_logiciels"),
        ("Achat de produits d'impression pour le compte du Ministère de l'Agriculture", "", "annexe4_fourn_it_logiciels"),
        ("Fourniture de graines, plants et fleurs", "", "annexe4_trav_espaces_verts"),
        ("Fourniture de matériel hydraulique.", "", "annexe4_fourn_equipements_techniques_industriels"),
        ("Fourniture, installation et mise en service des tableaux interactifs.", "", "annexe4_fourn_it_logiciels"),
        ("Réabonnement annuel pour droit d’accès à SAGE.", "", "annexe4_fourn_it_logiciels"),
        ("Campagne publicitaire", "", "annexe4_serv_impression_evenementiel"),
        ("Fourniture et installation d’un logiciel de correction automatique de QCM.", "", "annexe4_fourn_it_logiciels"),
        ("Travaux divers d’impression", "", "annexe4_serv_impression_evenementiel"),
        ("Travaux divers de réparation, de réfection, de fourniture et d’installation de plusieurs équipements endommagés.", "", "annexe4_trav_amenagement_entretien"),
        ("Préparation TOEFL.", "", "annexe4_serv_etudes_conseil_formation"),
        ("Achat de produits de traitement de la piscine de l’ISCAE-Casablanca.", "", "annexe4_fourn_hygiene_desinfection"),
        ("Achat ouvrages", "", "annexe4_fourn_bureau_papeterie"),
        ("Fourniture et installation de portes.", "", "annexe4_trav_amenagement_entretien"),
        ("Entretien, maintenance et configuration du système téléphonique, et transfert de compétences, incluant les équipements nécessaires à son bon fonctionnement.", "", "annexe4_serv_entretien_clim_elec"),
        ("Billet Paris Orly - Casablanca – Paris Orly.", "", "annexe4_serv_transport_courrier"),
    ]
    for title, desig, expected in cases:
        res = match_annexe4_signals(f"{title} {desig}".strip(), cat, title_text=title, designations_text=desig or None)
        assert res is not None, f"Still unclassified: {title}"
        assert res["code"] == expected, f"{title} -> {res['code']} (expected {expected})"


@pytest.mark.asyncio
async def test_unresolved_annexe4_groups_are_structured_without_yaml_jargon_or_fake_500k_cap():
    """Any genuinely unmapped BDCs must group cleanly by macro nature with no art91_mappings.yaml leak and no fake %/500k ceiling."""
    from datetime import datetime, timezone
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    import uuid
    from src.engine.buyer_radar import BuyerRadar

    now = datetime(2026, 6, 15, tzinfo=timezone.utc)
    buyer = "Institut Test Unresolved"
    aw1 = SimpleNamespace(
        id=uuid.uuid4(),
        reference="UNRES-1",
        award_type="bdc",
        title_raw="Achat d'articles divers lot A",
        buyer_name_raw=buyer,
        winner_name="STE A",
        amount_ttc=600_000.0,
        devis_received_count=4,
        published_at=now,
        status="Attribué",
        sector_slug="autre",
        tender_id=None,
        compound_ref_key=None,
        tax_basis="ttc",
        record_lifecycle_status="active",
        amount_status="published",
        authority_scope_key="unresolved",
        legal_nature_code=None,
        legal_nature_source=None,
        legal_nature_match_status=None,
    )
    aw2 = SimpleNamespace(
        id=uuid.uuid4(),
        reference="UNRES-2",
        award_type="bdc",
        title_raw="Prestation d'appui divers lot B",
        buyer_name_raw=buyer,
        winner_name="STE B",
        amount_ttc=120_000.0,
        devis_received_count=3,
        published_at=now,
        status="Attribué",
        sector_slug="autre",
        tender_id=None,
        compound_ref_key=None,
        tax_basis="ttc",
        record_lifecycle_status="active",
        amount_status="published",
        authority_scope_key="unresolved",
        legal_nature_code=None,
        legal_nature_source=None,
        legal_nature_match_status=None,
    )

    sess = AsyncMock()
    sess.execute.side_effect = [
        MagicMock(all=MagicMock(return_value=[SimpleNamespace(yr=2026)])),
        MagicMock(all=MagicMock(return_value=[(aw1, "bdc", None, None, None), (aw2, "bdc", None, None, None)])),
        MagicMock(all=MagicMock(return_value=[])),
        MagicMock(scalar=MagicMock(return_value=0)),
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[])))),
    ]

    prof = await BuyerRadar(sess).get_buyer_dossier(buyer, year=2026, source_type="bdc")
    assert prof["found"] is True
    unres = [ln for ln in (prof.get("art91_yaml_lines") or []) if ln.get("is_unresolved")]
    assert len(unres) == 2
    by_code = {ln["legal_nature_code"]: ln for ln in unres}
    assert "unresolved_fournitures" in by_code
    assert "unresolved_services" in by_code
    for ln in unres:
        assert "art91_mappings.yaml" not in ln["ligne_label"]
        assert "À mapper" not in ln["macro_category"]
        assert ln["exhaustion_pct"] is None
        assert ln["remaining_mad"] is None
        assert ln["cap_mad"] is None
        assert ln["cap_status"] == "unclassified"
    assert prof["art91_summary"]["unresolved_count"] == 2
    assert prof["art91_summary"]["unresolved_mad"] == 720_000.0

    radar_html = Path("src/api/templates/pages/radar.html").read_text(encoding="utf-8")
    assert "Hors plafond · À préciser" in radar_html
    assert "Plafond N/A (mixte)" in radar_html
