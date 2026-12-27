from datetime import datetime, timezone
from decimal import Decimal

from src.engine.bdc_relations import (
    BdcLineItem,
    BdcRelationRow,
    classify_bdc_pair,
    classify_bdc_relations,
    strip_title_boilerplate,
)


def _dt(d: int, h: int, m: int = 0) -> datetime:
    return datetime(2026, 12, d, h, m, tzinfo=timezone.utc)


def _li(desig: str, qty: float = 1.0, unit: str = "U") -> BdcLineItem:
    return BdcLineItem(designation=desig, quantity=Decimal(str(qty)), unit=unit)


def test_strip_title_boilerplate_removes_program_suffix():
    t = (
        "Achat de matériel informatique et de logiciels dans le cadre de renforcement des effectifs "
        "des étudiants inscrits dans les domaines de technologie d’information de communication."
    )
    head, suffix = strip_title_boilerplate(t)
    assert head == "Achat de matériel informatique et de logiciels"
    assert suffix.lower().startswith("dans le cadre")


def test_fst_al_hoceima_drops_unrelated_and_tags_ruijie_companion():
    buyer = "FACULTE DES SCIENCES ET TECHNIQUES D'AL HOCEIMA"
    prog = (
        "dans le cadre de renforcement des effectifs des étudiants inscrits dans les domaines "
        "de technologie d’information de communication et de digitalisation au sein des universités publiques marocaines."
    )
    t_95 = BdcRelationRow(
        437363, "95-2026-BF", f"Achat de matériel informatique et de logiciels {prog}",
        "active", _dt(26, 15, 9), _dt(28, 15, 15), _dt(26, 15, 16),
        line_items=[
            _li("Fourniture et installation d’un Pare-feu NGFW Ruijie RG-CF50XS – RG-CF50XS-2.5G-Bundle-3Y", 1),
            _li("Licence Ruijie incluse dans le pack pour 3 ans", 1),
            _li("Licence de performance Ruijie de 500 Mbit/s – RG-CF50XS-500M-LIC", 1),
        ],
    )
    t_01 = BdcRelationRow(
        437139, "01-2026-BI", f"Achat de matériel informatique {prog}",
        "withdrawn", _dt(25, 16, 44), _dt(28, 10, 20), _dt(25, 17, 18),
        line_items=[_li("Lenovo Yoga Pro 9 16IMH9 Intel Core Ultra 9 185H 64 Go 1 To SSD", 2)],
    )
    t_92 = BdcRelationRow(
        437090, "92-2026-BF", f"Achat de matériel d’enseignement {prog}",
        "withdrawn", _dt(25, 16, 11), _dt(28, 10, 15), _dt(25, 16, 19),
        line_items=[_li('Écran interactif tactile LED 85" – Android 14 intégré', 3)],
    )
    t_96 = BdcRelationRow(
        437369, "96-2026-BF", f"Achat de fournitures informatiques {prog}",
        "active", _dt(26, 15, 35), _dt(28, 15, 45), _dt(26, 16, 17),
        line_items=[
            _li("Fourniture et installation des Modules optiques multimodes 10G Ruijie XG-SFP-SR-MM850", 20),
            _li("Fourniture et installation des Jarretières optiques multimodes de 1 mètre", 30),
            _li("Fourniture et installation d’une Alimentation redondante du pare-feu Ruijie RG-PA150IB-F", 1),
            _li("Fourniture et installation d’un Disque dur interne Ruijie RG-NSEC-HDD-1T-B", 1),
        ],
    )

    rels = classify_bdc_relations(t_95, [t_01, t_92, t_96], buyer_name=buyer)
    pids = [r["portal_id"] for r in rels]
    assert 437139 not in pids  # Lenovo Yoga rejected
    assert 437090 not in pids  # 85" interactive screen rejected
    assert pids == [437369]
    assert rels[0]["relation_kind"] == "companion"
    assert rels[0]["is_relaunch"] is False
    assert rels[0]["relation_label"] == "Lot / BDC connexe"


def test_ensa_safi_generic_title_collision_rejected():
    buyer = "ENSA Safi"
    a = BdcRelationRow(
        436766, "223/2026", "Achat de fourniture informatique au profit de l'ENSA Safi",
        "withdrawn", _dt(25, 10, 0), _dt(28, 10, 0), _dt(25, 11, 0),
        line_items=[
            _li("Ruban couleur YMCKOO Evolis Primacy 2 ou similaire", 2),
            _li("Kit de nettoyage normal (réf. ACL001 ou similaire)", 1),
            _li("Cartes vierges NFC (format CR80, PVC blanc)", 3000),
        ],
    )
    b = BdcRelationRow(
        437313, "236/2026", "Achat de fourniture informatique au profit de l'ENSA Safi",
        "active", _dt(26, 10, 30), _dt(29, 10, 0), _dt(26, 11, 0),
        line_items=[
            _li("Jeux de toner original pour imprimante HP Color LaserJet Pro M254", 2),
            _li("Jeux de toner original pour imprimante HP Color LaserJet Pro M454", 2),
            _li("Toner noir original pour imprimante Canon i-SENSYS LBP 6670dn", 2),
        ],
    )
    assert classify_bdc_pair(a, b, buyer_name=buyer) is None


def test_expanded_replacement_bdc_detected_with_added_count():
    buyer = "FACULTE DES SCIENCES"
    a = BdcRelationRow(
        100, "10/2026", "Achat de matériel informatique",
        "withdrawn", _dt(20, 9, 0), _dt(23, 10, 0), _dt(20, 14, 0),
        line_items=[
            _li("Ordinateur portable Core i7 16Go 512Go SSD", 2),
            _li("Imprimante multifonction laser monochrome A4", 1),
        ],
    )
    # Reposted 1h after withdrawal (and before original deadline!) with 3 extra items
    b = BdcRelationRow(
        105, "12/2026", "Achat de matériel informatique",
        "active", _dt(20, 15, 0), _dt(24, 10, 0), _dt(20, 16, 0),
        line_items=[
            _li("Ordinateur portable Core i7 16Go 512Go SSD", 2),
            _li("Imprimante multifonction laser monochrome A4", 1),
            _li("Vidéoprojecteur HD 4000 lumens", 1),
            _li("Switch réseau 24 ports Gigabit manageable", 2),
            _li("Onduleur Line-Interactive 1500VA", 2),
        ],
    )
    rel_ab = classify_bdc_pair(a, b, buyer_name=buyer)
    assert rel_ab is not None
    assert rel_ab["relation_kind"] == "relaunch_expanded"
    assert rel_ab["relation_label"] == "Relance élargie (+3 postes)"
    assert rel_ab["is_relaunch"] is True
    assert "2/2 postes communs" in rel_ab["diff_summary"]
    assert "+3 ajouté(s)" in rel_ab["diff_summary"]

    rel_ba = classify_bdc_pair(b, a, buyer_name=buyer)
    assert rel_ba is not None
    assert rel_ba["relation_label"] == "Version antérieure (−3 postes)"


def test_dranef_reduced_relaunch_and_qty_bump():
    a = BdcRelationRow(
        437269, "21/2026/DRANEF-TTA", "Achat de matériel informatique",
        "withdrawn", _dt(25, 9, 0), _dt(28, 10, 0), _dt(25, 11, 0),
        line_items=[
            _li("Ordinateur de bureau avec les caractéristiques suivantes :", 10),
            _li("Ordinateur portable avec les caractéristiques suivantes :", 6),
            _li("IMPRIMANTE MULTIFONCTION LASERJET A4 avec les caractéristiques suivantes :", 6),
            _li("Imprimante Multifonction Laser Couleur avec les caractéristiques suivantes :", 2),
        ],
    )
    b = BdcRelationRow(
        437287, "22/2026/DRANEF-TTA", "Achat de matériel informatique",
        "active", _dt(25, 12, 36), _dt(28, 12, 0), _dt(25, 13, 0),
        line_items=[
            _li("Ordinateur de bureau avec les caractéristiques suivantes :", 10),
            _li("Ordinateur portable avec les caractéristiques suivantes :", 7),
            _li("IMPRIMANTE MULTIFONCTION LASERJET A4 avec les caractéristiques suivantes :", 6),
        ],
    )
    rel = classify_bdc_pair(a, b, buyer_name="DRANEF-TTA")
    assert rel is not None
    assert rel["relation_kind"] == "relaunch_reduced"
    assert rel["relation_label"] == "Relance réduite (−1 poste)"
    assert "1 qté(s) modifiée(s)" in rel["diff_summary"]


def test_fstm_qty_adjusted_with_punctuation_changes():
    a = BdcRelationRow(
        437141, "387FSTM/2026", "Achat de consommables chimiques",
        "withdrawn", _dt(25, 8, 0), _dt(28, 10, 0), _dt(25, 10, 0),
        line_items=[
            _li("Mousse de nickel (Nickel foam) ( Ni)", 1),
            _li("Feuille de zinc (Zn)", 1),
            _li("Nafion 117 (PFSA polymère),", 1),
            _li("Sustainion X37-50 (Polymère échangeur d’anions),", 1),
        ],
    )
    b = BdcRelationRow(
        437271, "388FSTM/2026", "Achat de consommables chimiques",
        "withdrawn", _dt(25, 14, 54), _dt(28, 11, 0), _dt(25, 16, 0),
        line_items=[
            _li("Mousse de nickel (Nickel foam)", 5),
            _li("Feuille de zinc", 1),
            _li("Nafion 117 : PFSA (polymère)", 2),
            _li("Sustainion X37-50", 2),
        ],
    )
    rel = classify_bdc_pair(a, b, buyer_name="FSTM")
    assert rel is not None
    assert rel["relation_kind"] == "relaunch_adjusted"
    assert "3 qté(s) modifiée(s)" in rel["diff_summary"]


def test_awarded_earlier_order_is_recurring_award_never_relaunch():
    a = BdcRelationRow(
        200, "10/2026", "Achat de fournitures de bureau",
        "attribue", _dt(1, 9, 0), _dt(4, 10, 0), _dt(4, 10, 0),
        line_items=[_li("Ramette papier A4 80g", 500)],
    )
    b = BdcRelationRow(
        210, "25/2026", "Achat de fournitures de bureau",
        "active", _dt(20, 9, 0), _dt(23, 10, 0), _dt(20, 10, 0),
        line_items=[_li("Ramette papier A4 80g", 400)],
    )
    rel = classify_bdc_pair(b, a, buyer_name="COMMUNE")
    assert rel is not None
    assert rel["relation_kind"] == "recurring_award"
    assert rel["is_relaunch"] is False
    assert rel["relation_label"] == "Achat précédent (attribué)"


def test_crawl_lag_margin_allows_repost_within_2h_of_last_seen():
    a = BdcRelationRow(
        300, "50/2026", "Achat d'une station de calcul",
        "withdrawn", _dt(10, 9, 0), _dt(13, 10, 0), _dt(10, 14, 0),
        line_items=[_li("Station de calcul graphique GPU RTX", 1)],
    )
    # Appeared 1.5h before last_seen (hourly crawl saw B right before marking A withdrawn)
    b = BdcRelationRow(
        301, "51/2026", "Achat d'une station de calcul",
        "active", _dt(10, 12, 30), _dt(14, 10, 0), _dt(10, 14, 0),
        line_items=[_li("Station de calcul graphique GPU RTX", 1)],
    )
    rel = classify_bdc_pair(a, b, buyer_name="ENSA")
    assert rel is not None
    assert rel["relation_kind"] == "relaunch_identical"


def test_service_bdc_matches_technical_specs_and_links_cancellation_notice():
    """Regression for #436688 (Cité Universitaire Saïss II Fès): scope moved from designation to technical_specs."""
    buyer = "CITE UNIVERSITAIRE SAISS II FES"
    old_scope = (
        "Assistance au service des affaires estudiantines : Assurer l'accueil, le traitement des dossiers, "
        "l'élaboration des cartes magnétiques, organiser le classement et l'archivage, assurer la gestion de base "
        "de données. Coordination et suivi des activités organisées ; assister le centre médico-universitaire. "
        "Assistance au service économique : préparation et insertion des avis d'achat et des appels d'offres ; "
        "classement et archivage des dossiers ; organisation du bureau d'ordre économique ; suivi administratif "
        "des paiements ; pilotage de l'organisation numérique et gestion des données du service. "
        "Personnel qualifié et expérimenté disposant de diplômes en informatique."
    )
    expanded_specs = (
        old_scope
        + " Gestion des dossiers et archivage chronologique thématique physique et numérique des résidentes. "
        "Production de supports tableaux de bord canevas fiches de suivi états statistiques périodiques notes de synthèse. "
        "Préparation édition contrôle encodage suivi de remise des cartes magnétiques des étudiantes résidentes. "
        "Appui logistique organisation réunions ateliers manifestations culturelles sportives scientifiques. "
        "Suivi des bons de commande engagements facturation liquidations marchés publics tableaux de suivi budgétaire. "
        "Maintenance préventive corrective parc informatique réseau local sauvegarde sécurité postes utilisateurs. "
        "Communication institutionnelle mise à jour contenus numériques portail web messagerie professionnelle "
        "assistance technique continue auprès des différents responsables administratifs techniques pédagogiques."
    )
    t_36 = BdcRelationRow(
        436688, "36/2026", "Assistance technique au profit de la cité universitaire saïss II FES",
        "active", _dt(26, 15, 20), _dt(28, 15, 30), _dt(26, 16, 16),
        line_items=[
            BdcLineItem(
                designation="La présente prestation a pour objet la mise à disposition d'une équipe qualifiée :",
                quantity=Decimal("30"),
                unit="Agent x mois",
                technical_specs=expanded_specs,
            )
        ],
    )
    t_34 = BdcRelationRow(
        432258, "34/2026", "Assistance technique au profit de la cité universitaire saïss II FES",
        "withdrawn", _dt(17, 8, 16), _dt(19, 12, 0), _dt(17, 9, 17),
        line_items=[BdcLineItem(designation=old_scope, quantity=Decimal("30"), unit="Agent x mois", technical_specs=old_scope)],
    )
    t_24 = BdcRelationRow(
        416584, "24/2026", "Assistance technique au profit de la cité universitaire saïss II FES",
        "annule", _dt(3, 9, 59), _dt(5, 11, 0), None,
        line_items=[BdcLineItem(designation=old_scope, quantity=Decimal("24"), unit="Agent x mois", technical_specs=old_scope)],
    )
    t_32_cancel = BdcRelationRow(
        432157, "32/2026", "Décision d'Annulation du Bon de Commande 24/2026",
        "annule", _dt(16, 15, 55), _dt(18, 16, 0), _dt(16, 15, 57),
        line_items=[BdcLineItem(designation="l'annulation du Bon de commande N°24/2026 relatif à l'assistance technique.", quantity=Decimal("1"), unit="U")],
    )

    rels = classify_bdc_relations(t_36, [t_34, t_24, t_32_cancel], buyer_name=buyer, max_results=6)
    by_id = {r["portal_id"]: r for r in rels}
    assert 432258 in by_id and by_id[432258]["is_relaunch"] is True
    assert 416584 in by_id and by_id[416584]["is_relaunch"] is True
    assert by_id[416584]["relation_kind"] == "relaunch_adjusted"
    assert 432157 in by_id and by_id[432157]["relation_kind"] == "cancellation_notice"
    assert "24/2026" in by_id[432157]["diff_summary"]
    # Strict reverse-chronological timeline: 34/2026 (Dec 17) -> 32/2026 cancel notice (Dec 16) -> 24/2026 (Dec 03)
    assert [r["portal_id"] for r in rels] == [432258, 432157, 416584]


def test_hardware_technical_specs_do_not_leak_fake_shared_brands():
    """Verbose spec-sheet headers ('Maximale', 'Reference', 'Capacite') in technical_specs must NOT match hardware lots."""
    buyer = "FACULTE DES SCIENCES ET TECHNIQUES D'AL HOCEIMA"
    t_95 = BdcRelationRow(
        437363, "95-2026-BF", "Achat de matériel informatique et de logiciels",
        "active", _dt(26, 15, 9), _dt(28, 15, 15), _dt(26, 15, 16),
        line_items=[
            BdcLineItem(
                designation="Pare-feu NGFW Ruijie RG-CF50XS",
                quantity=Decimal("1"),
                unit="U",
                technical_specs="Capacite maximale : 10 Gbps. Reference constructeur. Frequence : 50Hz. Securite renforcee.",
            ),
            BdcLineItem(designation="Licence Ruijie 3 ans", quantity=Decimal("1"), unit="U"),
            BdcLineItem(designation="Licence performance 500M", quantity=Decimal("1"), unit="U"),
        ],
    )
    t_01 = BdcRelationRow(
        437139, "01-2026-BI", "Achat de matériel informatique",
        "withdrawn", _dt(25, 16, 44), _dt(28, 10, 20), _dt(25, 17, 18),
        line_items=[
            BdcLineItem(
                designation="Lenovo Yoga Pro 9 16IMH9 Intel Core Ultra 9",
                quantity=Decimal("2"),
                unit="U",
                technical_specs="Capacite maximale : 64 Go. Reference : 83DN. Frequence : 5.1 GHz. Securite TPM.",
            )
        ],
    )
    assert classify_bdc_pair(t_95, t_01, buyer_name=buyer) is None
