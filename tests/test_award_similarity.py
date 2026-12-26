import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from src.engine.award_similarity import AwardSimilarityEngine, extract_meaningful_tokens


def _make_award(
    *,
    reference: str,
    title: str,
    buyer: str,
    winner: str,
    amount_ttc: float,
    devis_count: int = 3,
    days_ago: int = 30,
    status: str = "Attribué",
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        reference=reference,
        title_raw=title,
        buyer_name_raw=buyer,
        winner_name=winner,
        amount_ttc=Decimal(str(amount_ttc)),
        devis_received_count=devis_count,
        status=status,
        published_at=datetime.now(timezone.utc) - timedelta(days=days_ago),
    )


def test_extract_meaningful_tokens_filters_boilerplate():
    tokens = extract_meaningful_tokens(
        "Achat et fourniture de caméras de vidéosurveillance NVR au profit de la Direction"
    )
    assert "achat" not in tokens
    assert "fourniture" not in tokens
    assert "direction" not in tokens
    assert "cameras" in tokens
    assert "videosurveillance" in tokens
    assert "nvr" in tokens


def test_analyze_candidates_ranks_similarity_prices_and_competitors():
    candidates = [
        _make_award(
            reference="10/2026",
            title="Achat de caméras de vidéosurveillance IP et enregistreur NVR",
            buyer="AGENCE URBAINE DE TAZA",
            winner="SECURITAS MAROC SARL",
            amount_ttc=120000.0,
            devis_count=4,
            days_ago=20,
        ),
        _make_award(
            reference="11/2026",
            title="Fourniture et installation de caméras vidéosurveillance NVR et switch PoE",
            buyer="COMMUNE DE FES",
            winner="SECURITAS MAROC SARL",
            amount_ttc=140000.0,
            devis_count=3,
            days_ago=60,
        ),
        _make_award(
            reference="12/2026",
            title="Acquisition de caméras de surveillance et disque dur NVR",
            buyer="PROVINCE DE GUERCIF",
            winner="TECH VISION SARL",
            amount_ttc=100000.0,
            devis_count=2,
            days_ago=90,
        ),
        _make_award(
            reference="99/2026",
            title="Travaux de peinture et réfection de toiture",
            buyer="COMMUNE DE RABAT",
            winner="BTP ATLAS",
            amount_ttc=450000.0,
            devis_count=5,
            days_ago=15,
        ),
    ]

    result = AwardSimilarityEngine.analyze_candidates(
        tender_title="Achat de caméras de vidéosurveillance et NVR",
        buyer_name="AGENCE URBAINE DE TAZA",
        line_item_titles=["Caméra IP Dôme 4MP", "Enregistreur NVR 16 canaux"],
        candidates=candidates,
        min_similarity=20.0,
        limit=10,
    )

    assert result["total_matched"] == 3
    assert len(result["similar_awards"]) == 3
    # Same buyer + highest overlap should rank first
    assert result["similar_awards"][0]["reference"] == "10/2026"
    assert result["similar_awards"][0]["same_buyer"] is True

    pe = result["price_estimation"]
    assert pe["sample_size"] == 3
    assert pe["min_mad"] == 100000.0
    assert pe["median_mad"] == 120000.0
    assert pe["max_mad"] == 140000.0
    assert pe["avg_devis_count"] == 3.0
    assert pe["competition_level"] == "Modérée"

    comps = result["top_competitors"]
    assert comps[0]["winner_name"] == "SECURITAS MAROC SARL"
    assert comps[0]["wins_count"] == 2
    assert comps[0]["same_buyer_wins"] == 1
    assert comps[0]["avg_amount_mad"] == 130000.0


def test_analyze_candidates_handles_empty_gracefully():
    result = AwardSimilarityEngine.analyze_candidates(
        tender_title="Fourniture de licences cloud",
        buyer_name="MINISTERE",
        line_item_titles=[],
        candidates=[],
    )
    assert result["total_matched"] == 0
    assert result["price_estimation"]["sample_size"] == 0
    assert result["price_estimation"]["confidence"] == "Aucune"
    assert result["top_competitors"] == []
    assert result["similar_awards"] == []


def test_institution_name_does_not_match_unrelated_catering_or_ac():
    """
    Regression for BDC #411863: 'Achat de matériel de bureau pour la Faculté d'Economie et de Gestion de Safi'
    must NOT match 'Restauration ... Faculté d'Economie et de Gestion de Kenitra' just because of institution words.
    """
    candidates = [
        _make_award(
            reference="CATER/2026",
            title="Restauration dans le cadre des concours de master à la Faculté d'Economie et de Gestion de Kenitra",
            buyer="FACULTE D'ECONOMIE ET DE GESTION KENITRA",
            winner="Chraibi Amina",
            amount_ttc=3575.0,
        ),
        _make_award(
            reference="OFFICE/2026",
            title="Achat de fourniture de bureau au profit de la Faculté d'Economie et de Gestion D'EL KELAA DES SRAGHNA",
            buyer="FACULTE D'ECONOMIE ET DE GESTION D'EL KELAA DES SRAGHNA",
            winner="TAJ NOVA SARL",
            amount_ttc=32843.0,
        ),
    ]

    result = AwardSimilarityEngine.analyze_candidates(
        tender_title="Achat de matériel de bureau pour la Faculté d'Economie et de Gestion de Safi",
        buyer_name="FACULTE D'ECONOMIE ET DE GESTION DE SAFI",
        line_item_titles=["Imprimante Multifonction Laser Monochrome A3", "Duplicopieur A4/A3", "Scanner A3"],
        candidates=candidates,
        min_similarity=20.0,
        limit=10,
    )

    matched_refs = [a["reference"] for a in result["similar_awards"]]
    assert "CATER/2026" not in matched_refs
    assert "OFFICE/2026" in matched_refs


def test_ao_similarity_excludes_airport_desks_scales_and_small_bdc():
    """
    Regression: an IT / SI Appel d'Offres must NOT match airport information desk
    outsourcing, baggage scale calibration, or small <150k MAD BDC orders.
    """
    candidates = [
        _make_award(
            reference="BDC-SI/2026",
            title="Maintenance du système d'information de la CCISFM",
            buyer="CHAMBRE DE COMMERCE FES MEKNES",
            winner="FUTURE-FOUNDERS",
            amount_ttc=39600.0,
            devis_count=9,
        ),
        _make_award(
            reference="DESK/2026",
            title="Externalisation des prestations rendues au niveau des comptoirs d'information de l'aéroport de Laâyoune Hassan 1er",
            buyer="ONDA - AEROPORT LAAYOUNE HASSAN 1er",
            winner="ARMONIA FACILITIES",
            amount_ttc=24240.0,
            devis_count=5,
        ),
        _make_award(
            reference="SCALE/2026",
            title="TARAGE, ETALONNAGE ET CERTIFICATION DES BASCULES ÉLECTRONIQUES DU SYSTEME DE TRAITEMENT DE BAGAGE DE L'AÉROPORT NADOR AL AROUI",
            buyer="ONDA - AEROPORT NADOR EL AROUI",
            winner="MAROC PESAGE PRO",
            amount_ttc=190000.0,
            devis_count=3,
        ),
        _make_award(
            reference="GIS-AO/2026",
            title="Entretien des licences ArcGIS et développement du Système d'Information Géographique du Ministère",
            buyer="DIRECTION DES SYSTEMES D'INFORMATION",
            winner="GEOMATIC",
            amount_ttc=432000.0,
            devis_count=6,
        ),
    ]
    # Mark GIS-AO/2026 as an AO award
    candidates[3].compound_ref_key = "AO:845111"

    result = AwardSimilarityEngine.analyze_candidates(
        tender_title="Refonte et maintenance du système d'information et portail web",
        buyer_name="MINISTERE DE LA TRANSITION NUMERIQUE",
        line_item_titles=["Développement du système d'information"],
        candidates=candidates,
        min_similarity=20.0,
        limit=10,
        tender_source_type="ao",
    )

    matched_refs = [a["reference"] for a in result["similar_awards"]]
    assert "DESK/2026" not in matched_refs
    assert "SCALE/2026" not in matched_refs
    assert "BDC-SI/2026" not in matched_refs
    assert "GIS-AO/2026" in matched_refs
    assert result["similar_awards"][0]["is_ao_award"] is True


def test_competitor_name_deduplication():
    from src.ingestion.utils import normalize_company_key

    assert normalize_company_key("STE TERA.MA SARL") == "tera ma"
    assert normalize_company_key("Tera.Ma") == "tera ma"
    assert normalize_company_key("AFOULKI INTERNATIONAL SARL AU") == "afoulki international"

    candidates = [
        _make_award(
            reference="01/2026",
            title="Hébergement et migration des systèmes d'information du site web",
            buyer="Commune A",
            winner="STE TERA.MA SARL",
            amount_ttc=29832.0,
        ),
        _make_award(
            reference="02/2026",
            title="Hébergement et migration du site web communal",
            buyer="Commune B",
            winner="Tera.Ma",
            amount_ttc=24000.0,
        ),
    ]
    res = AwardSimilarityEngine.analyze_candidates(
        tender_title="Hébergement et migration du site web",
        buyer_name="Commune C",
        line_item_titles=[],
        candidates=candidates,
        min_similarity=20.0,
    )
    assert len(res["top_competitors"]) == 1
    assert res["top_competitors"][0]["winner_name"] == "Tera.Ma"
    assert res["top_competitors"][0]["wins_count"] == 2


def test_ao_similarity_excludes_placeholder_winner_and_retains_real_ao_winner():
    cands = [
        _make_award(
            reference="10/2026",
            title="Etude, conception et mise en service d'un progiciel de gestion intégrée (ERP)",
            buyer="AGENCE NATIONALE",
            winner="Attribué (Voir Avis AO)",
            amount_ttc=0.0,
        ),
        _make_award(
            reference="11/2026",
            title="Location de licences et évolution du progiciel ERP",
            buyer="OFFICE PUBLIC",
            winner="KING SYSTEMS",
            amount_ttc=0.0,
        ),
    ]
    cands[0].compound_ref_key = "AO:1047731"
    cands[1].compound_ref_key = "AO:1048233"

    res = AwardSimilarityEngine.analyze_candidates(
        tender_title="LOCATION DE LICENCES ET EVOLUTION DU PROGICIEL DE GESTION INTEGREE (ERP) DU GROUPE AL OMRANE",
        buyer_name="HOLDING AL OMRANE",
        line_item_titles=[],
        candidates=cands,
        min_similarity=20.0,
        tender_source_type="ao",
    )
    assert res["total_matched"] >= 1
    winner_names = [c["winner_name"] for c in res["top_competitors"]]
    assert "Attribué (Voir Avis AO)" not in winner_names
    assert "KING SYSTEMS" in winner_names
    assert "location" not in res["keywords_used"]
    assert "erp" in res["keywords_used"]


def test_award_similarity_tracks_priced_vs_unpriced_and_competitor_priced_wins():
    cands = [
        _make_award(
            reference="20/2026",
            title="Maintenance annuelle de plateforme ERP et développement API",
            buyer="Agence A",
            winner="ALPHA TECH",
            amount_ttc=240000.0,
        ),
        _make_award(
            reference="21/2026",
            title="Extension plateforme ERP et connecteurs API",
            buyer="Agence B",
            winner="ALPHA TECH",
            amount_ttc=0.0,
        ),
    ]
    cands[1].compound_ref_key = "AO:9001"
    res = AwardSimilarityEngine.analyze_candidates(
        tender_title="Maintenance et extension plateforme ERP avec API",
        buyer_name="Agence C",
        line_item_titles=[],
        candidates=cands,
        min_similarity=20.0,
    )
    est = res["price_estimation"]
    assert est is not None
    assert est["sample_size"] == 1
    assert est["unpriced_matched_count"] == 1
    assert est["is_total_order_benchmark"] is True
    alpha = next(c for c in res["top_competitors"] if c["winner_name"] == "ALPHA TECH")
    assert alpha["wins_count"] == 2
    assert alpha["priced_wins_count"] == 1
    assert alpha["avg_amount_mad"] == 240000.0


def test_similarity_rejects_generic_modifier_noise_and_unpriced_placeholder_ao_on_bdc():
    cands = [
        _make_award(
            reference="AO-GAZ/2026",
            title="ACQUISITION DE CARTES ELECTRONIQUES ET DE PIECES DE RECHANGE DES EQUIPEMENTS DE MESURE DE GAZ NATUREL",
            buyer="SOCIETE - ONHYM MIDSTREAM CO S.A",
            winner="Attribué (Voir Avis AO)",
            amount_ttc=0.0,
        ),
        _make_award(
            reference="PHOTOCOP/2026",
            title="ACHAT DES PHOTOCOPIEURS PROFESSIONNELS HAUTE PERFORMANCE : MULTIFONCTION PROFESSIONNEL NOIR ET BLANC POUR LE COMPTE DE LA PRÉSIDENCE DE L’UNIVERSITÉ IBN ZOHR",
            buyer="PRESIDENCE DE L'UNIVERSITE IBN ZOHR AGADIR",
            winner="SELECT BUREAU",
            amount_ttc=80400.0,
            devis_count=15,
        ),
        _make_award(
            reference="AIR-LAB/2026",
            title="Achat de logiciel et matériel informatique (systèmes d’acquisition et station de calcul à haute performance) pour le traitement des données et la modélisation de la qualité de l’air",
            buyer="LABORATOIRE NATIONAL DES ETUDES ET DE SURVEILLANCE DE LA POLUTION",
            winner="UNIVERS LABO",
            amount_ttc=369998.0,
            devis_count=12,
        ),
        _make_award(
            reference="IA-GPU/2026",
            title="Fourniture d'une solution d'intelligence artificielle et serveur GPU haute performance",
            buyer="ENSA TANGER",
            winner="DATA NEXUS SARL",
            amount_ttc=210000.0,
            devis_count=4,
        ),
    ]
    cands[0].compound_ref_key = "AO:1055000"

    res = AwardSimilarityEngine.analyze_candidates(
        tender_title="Acquisition d'une plateforme d'intelligence artificielle et serveur GPU pour travaux pratiques",
        buyer_name="ENSA MARRAKECH",
        line_item_titles=["Serveur GPU 4x cartes graphiques haute performance", "Logiciel d'intelligence artificielle"],
        candidates=cands,
        min_similarity=28.0,
        tender_source_type="bdc",
    )
    matched_refs = [a["reference"] for a in res["similar_awards"]]
    assert "AO-GAZ/2026" not in matched_refs
    assert "PHOTOCOP/2026" not in matched_refs
    assert "AIR-LAB/2026" not in matched_refs
    assert matched_refs == ["IA-GPU/2026"]


def test_price_estimation_iqr_outlier_trimming_and_dispersion_flags():
    cands = [
        _make_award(reference="1/2026", title="Déploiement pare-feu firewall réseau", buyer="Agence 1", winner="W1", amount_ttc=95000.0),
        _make_award(reference="2/2026", title="Fourniture et déploiement pare-feu firewall", buyer="Agence 2", winner="W2", amount_ttc=105000.0),
        _make_award(reference="3/2026", title="Acquisition pare-feu firewall sécurité réseau", buyer="Agence 3", winner="W3", amount_ttc=115000.0),
        _make_award(reference="4/2026", title="Mise en place pare-feu firewall haute disponibilité", buyer="Agence 4", winner="W4", amount_ttc=120000.0),
        _make_award(reference="5/2026", title="Pare-feu firewall datacenter complet", buyer="Agence 5", winner="W5", amount_ttc=490000.0),
    ]
    res = AwardSimilarityEngine.analyze_candidates(
        tender_title="Acquisition pare-feu firewall sécurité réseau",
        buyer_name="Agence 6",
        line_item_titles=[],
        candidates=cands,
        min_similarity=28.0,
    )
    pe = res["price_estimation"]
    assert pe["raw_sample_size"] == 5
    assert pe["outliers_excluded_count"] == 1
    assert pe["sample_size"] == 4
    assert pe["max_mad"] == 120000.0
    assert pe["is_high_dispersion"] is False
    assert pe["reliability_label"] == "Corridor fiable"


def test_hybrid_vector_fusion_recovers_paraphrase_and_blocks_cross_nature():
    paraphrase = _make_award(
        reference="PHOTO/2026",
        title="Relevé photogrammétrique et cartographie numérique par UAV",
        buyer="AGENCE URBAINE DE TAZA",
        winner="GEO DRONE SARL",
        amount_ttc=190000.0,
    )
    wrong_nature = _make_award(
        reference="BTP-WRONG/2026",
        title="Travaux de construction et réhabilitation de route rurale",
        buyer="COMMUNE X",
        winner="BTP CO",
        amount_ttc=900000.0,
    )
    res = AwardSimilarityEngine.analyze_candidates(
        tender_title="Prises de vues aériennes par drone et orthophotoplans",
        buyer_name="AGENCE URBAINE D'AL HOCEIMA",
        line_item_titles=[],
        candidates=[paraphrase, wrong_nature],
        min_similarity=28.0,
        cosine_sim_by_award_id={
            str(paraphrase.id): 0.84,
            str(wrong_nature.id): 0.78,  # blocked if nature conflicts
        },
    )
    refs = [a["reference"] for a in res["similar_awards"]]
    assert "PHOTO/2026" in refs
    p_row = next(a for a in res["similar_awards"] if a["reference"] == "PHOTO/2026")
    assert p_row["match_source"] == "vector"
    assert p_row["similarity_pct"] >= 70.0
    assert p_row["cosine_sim"] == 0.84


def test_single_weak_comparable_labeled_unreliable():
    weak = _make_award(
        reference="WEAK/2026",
        title="Prestations de prises de vues aériennes et plans topographiques communaux très étendus",
        buyer="AGENCE URBAINE",
        winner="SOGETECH",
        amount_ttc=182735.0,
    )
    res = AwardSimilarityEngine.analyze_candidates(
        tender_title="Acquisition de licences SIG et vues aériennes drone",
        buyer_name="MINISTERE",
        line_item_titles=[],
        candidates=[weak],
        min_similarity=20.0,
        cosine_sim_by_award_id={str(weak.id): 0.62},
    )
    pe = res["price_estimation"]
    assert pe["sample_size"] == 1
    assert pe["confidence"] == "Faible"
    assert "non fiable" in pe["reliability_label"].lower() or "insuffisant" in pe["reliability_label"].lower()


def test_al_hoceima_pharma_blocks_it_dasri_medtech_and_infructueux():
    from src.engine.competitor_radar import classify_award_sector

    target_title = (
        "L'ACHAT DE PRODUITS PHARMACEUTIQUES ET CONSOMMABLES MEDICAUX POUR LES BESOINS "
        "DES FORMATIONS SANITAIRES RELEVANT DU DISTRICT SANITAIRE AL HOCEIMA EN 07 LOTS."
    )
    target_buyer = "ESPACE - DISTRICT SANITAIRE AL HOCEIMA"

    # Sector rules: IT classified as it_hardware, GST pharma as medical_pharma, DASRI excluded
    it_title = (
        "Achat des Fourniture informatique pour les besoins du Groupement Sanitaire "
        "Territorial Tanger Tétouan Al-Hoceima en 2 lots."
    )
    chu_pharma_title = (
        "ACHAT PRODUIT PHARMACEUTIQUE POUR L'HOPITAL UNIVERSITAIRE GENERAL MOHAMMED VI "
        "TANGER RELEVANT DU GROUPEMENT SANITAIRE TERRITORIAL TANGER – TETOUAN – AL HOCEIMA EN 74 LOTS"
    )
    dasri_title = "Traitement et élimination des déchets médicaux et pharmaceutiques (DASRI)"

    assert classify_award_sector(it_title)["slug"] == "it_hardware"
    assert classify_award_sector(chu_pharma_title)["slug"] == "medical_pharma"
    assert classify_award_sector(dasri_title)["slug"] != "medical_pharma"

    def _mk_ao(ref: str, title: str, buyer: str, winner: str, amount: float, key: str):
        aw = _make_award(reference=ref, title=title, buyer=buyer, winner=winner, amount_ttc=amount)
        aw.compound_ref_key = key
        return aw

    it_fp = _mk_ao(
        "AO-IT/2026",
        it_title,
        "GROUPEMENT SANITAIRE TERRITORIAL TANGER - TETOUAN - AL HOCEIMA",
        "STE Crimson Ink",
        157800.0,
        "AO:1",
    )
    medtech_fp = _mk_ao(
        "AO-MEDTECH/2026",
        "Achat de matériel médico-technique pour les besoins du CHP Khouribga réparti en 04 lots.",
        "DIRECTEUR CENTRE HOSPITALIER PROVINCIAL DE KHOURIBGA",
        "MAROC LAB",
        4471704.0,
        "AO:2",
    )
    dasri_fp = _mk_ao(
        "AO-DASRI/2026",
        dasri_title,
        "ESPACE - DISTRICT SANITAIRE TETOUAN",
        "TOZONE DASRI",
        315600.0,
        "AO:3",
    )
    infructueux_fp = _mk_ao(
        "AO-INF/2026",
        "ACHAT DE PRODUITS PHARMACEUTIQUES ET DE CONSOMMABLES AU PROFIT DES ETABLISSEMENTS HOSPITALIERS RELEVANT DU DISTRICT SANITAIRE DE TETOUAN",
        "ESPACE - DISTRICT SANITAIRE TETOUAN",
        "Infructueux (Voir Avis AO)",
        0.0,
        "AO:4",
    )
    real_tetouan = _mk_ao(
        "AO-PHARMA-1/2026",
        "Achat de produits pharmaceutiques et de consommables pour l’Hôpital Civil de Tétouan relevant De l’Espace Sanitaire de Tétouan - District Sanitaire de Tétouan.",
        "ESPACE - DISTRICT SANITAIRE TETOUAN",
        "H2SS MED SARL AU",
        915229.0,
        "AO:5",
    )
    real_tanger = _mk_ao(
        "AO-PHARMA-2/2026",
        chu_pharma_title,
        "GROUPEMENT SANITAIRE TERRITORIAL TANGER - TETOUAN - AL HOCEIMA",
        "SOMEPHARM",
        6810462.0,
        "AO:6",
    )

    res = AwardSimilarityEngine.analyze_candidates(
        tender_title=target_title,
        buyer_name=target_buyer,
        line_item_titles=[],
        candidates=[it_fp, medtech_fp, dasri_fp, infructueux_fp, real_tetouan, real_tanger],
        min_similarity=28.0,
        tender_source_type="ao",
        cosine_sim_by_award_id={
            str(it_fp.id): 0.89,
            str(medtech_fp.id): 0.87,
            str(dasri_fp.id): 0.85,
            str(infructueux_fp.id): 0.88,
            str(real_tetouan.id): 0.88,
            str(real_tanger.id): 0.86,
        },
    )

    refs = [a["reference"] for a in res["similar_awards"]]
    assert refs == ["AO-PHARMA-1/2026", "AO-PHARMA-2/2026"]

    winners = [c["winner_name"] for c in res["top_competitors"]]
    assert "Infructueux (Voir Avis AO)" not in winners
    assert "STE Crimson Ink" not in winners
    assert "TOZONE DASRI" not in winners

    for aw in res["similar_awards"]:
        assert "relevant" not in aw["matched_terms"]
        assert "lots" not in aw["matched_terms"]
        assert "sanitaire" not in aw["matched_terms"]
        assert "hoceima" not in aw["matched_terms"]

    # Tétouan district & GST Tanger-Tétouan-Al Hoceima must not falsely match Al Hoceima district on generic/city tokens
    assert all(not aw["same_buyer"] for aw in res["similar_awards"])


def test_same_buyer_generic_phrase_repeat_matches_without_embeddings():
    """
    Regression for /avis/436688 and /avis/432258 (Cité Universitaire Saïss II Fès):
    after stripping buyer tokens ('cite', 'universitaire', 'saiss', 'fes'), only
    ['assistance', 'technique'] remain — both in _GENERIC_SINGLE_MATCH_WORDS.
    Exact/bigram same-buyer repeats must still match WITHOUT embeddings, while
    cross-buyer generic matches and unrelated same-buyer purchases stay rejected.
    """
    buyer = "CITE UNIVERSITAIRE SAISS II FES"
    title = "Assistance technique au profit de la cité universitaire saïss II FES"

    exact_repeat = _make_award(
        reference="24/2026",
        title=title,
        buyer=buyer,
        winner="GOLDEN YAKOUT",
        amount_ttc=69120.0,
        devis_count=17,
    )
    earlier_repeat = _make_award(
        reference="03/2026",
        title="Assistance technique multiservice à l’administration de la cité universitaire SAISS II FES.",
        buyer=buyer,
        winner="GOLDEN YAKOUT",
        amount_ttc=61200.0,
        devis_count=9,
    )
    unrelated_same_buyer = _make_award(
        reference="29/2026",
        title="Achat Des Toners pour la cité Universitaire de Fès .",
        buyer=buyer,
        winner="ELECTRO RISSANI",
        amount_ttc=49302.0,
    )
    cross_buyer_generic = _make_award(
        reference="99/2026",
        title="Assistance technique pour la mise à niveau du portail web",
        buyer="AUTRE ORGANISME PUBLIC RABAT",
        winner="OTHER CO",
        amount_ttc=60000.0,
    )

    res = AwardSimilarityEngine.analyze_candidates(
        tender_title=title,
        buyer_name=buyer,
        line_item_titles=[],
        candidates=[exact_repeat, earlier_repeat, unrelated_same_buyer, cross_buyer_generic],
        min_similarity=28.0,
        limit=5,
        tender_source_type="bdc",
        cosine_sim_by_award_id=None,
    )

    refs = [a["reference"] for a in res["similar_awards"]]
    assert refs == ["24/2026", "03/2026"]
    assert res["similar_awards"][0]["same_buyer"] is True
    assert res["similar_awards"][0]["similarity_pct"] > 74.0
    assert "29/2026" not in refs
    assert "99/2026" not in refs


def test_same_buyer_and_cosine_outrank_newer_capped_vector_matches():
    """
    Regression for /avis/432258: 5 newer unrelated cross-buyer pure-vector matches
    capped at 74% must never push an older same-buyer cos=1.0 match below rank #1.
    """
    from datetime import datetime, timezone

    buyer = "CITE UNIVERSITAIRE SAISS II FES"
    same_buyer_aw = _make_award(
        reference="24/2026",
        title="Prestation administrative annexe",
        buyer=buyer,
        winner="GOLDEN YAKOUT",
        amount_ttc=69120.0,
    )
    same_buyer_aw.published_at = datetime(2026, 12, 7, tzinfo=timezone.utc)
    newer_noise = []
    for i in range(6):
        nw = _make_award(
            reference=f"NOISE-{i}/2026",
            title=f"Mission conseil externe lot {i}",
            buyer=f"AUTRE AGENCE NUMERO {i}",
            winner=f"CABINET {i}",
            amount_ttc=20000.0 + i * 5000.0,
        )
        nw.published_at = datetime(2026, 12, 10 + i, tzinfo=timezone.utc)
        newer_noise.append(nw)

    cos_map = {str(same_buyer_aw.id): 1.0}
    for aw in newer_noise:
        cos_map[str(aw.id)] = 0.815

    res = AwardSimilarityEngine.analyze_candidates(
        tender_title="Assistance technique au profit de la cité universitaire saïss II FES",
        buyer_name=buyer,
        line_item_titles=[],
        candidates=newer_noise + [same_buyer_aw],
        min_similarity=28.0,
        limit=5,
        tender_source_type="bdc",
        cosine_sim_by_award_id=cos_map,
    )

    assert res["similar_awards"][0]["reference"] == "24/2026"
    assert res["similar_awards"][0]["same_buyer"] is True
    assert res["similar_awards"][0]["similarity_pct"] > 74.0


def test_peer_institutions_are_not_marked_same_buyer():
    """
    Other cities' Cités Universitaires share 'cite' + 'universitaire' but are NOT the same buyer.
    They must not set same_buyer=True or bypass the generic-phrase gate to outrank Saïss II Fès history.
    """
    from src.engine.award_similarity import _classify_buyer_relation, normalize_text

    fes = normalize_text("CITE UNIVERSITAIRE SAISS II FES")
    rabat = normalize_text("CITE UNIVERSITAIRE SOUISSI 1 RABAT")
    kenitra = normalize_text("CITE UNIVERSITAIRE KENITRA 2")
    fes_same = normalize_text("Cité Universitaire Saïss II - Fès")

    assert _classify_buyer_relation(fes, fes_same) == (True, False)
    assert _classify_buyer_relation(fes, rabat) == (False, True)
    assert _classify_buyer_relation(fes, kenitra) == (False, True)
    # Branch numeral difference must not collapse two distinct sites into same_buyer
    assert _classify_buyer_relation(normalize_text("CITE UNIVERSITAIRE KENITRA 1"), kenitra)[0] is False

    title = "Assistance technique au profit de la cité universitaire saïss II FES"
    same_24 = _make_award(reference="24/2026", title=title, buyer="CITE UNIVERSITAIRE SAISS II FES", winner="GOLDEN YAKOUT", amount_ttc=69120.0)
    same_03 = _make_award(
        reference="03/2026",
        title="Assistance technique multiservice à l’administration de la cité universitaire SAISS II FES.",
        buyer="CITE UNIVERSITAIRE SAISS II FES",
        winner="GOLDEN YAKOUT",
        amount_ttc=61200.0,
    )
    peer_rabat = _make_award(reference="16/2026", title="assistance technique", buyer="CITE UNIVERSITAIRE SOUISSI 1 RABAT", winner="Morocco innovation energie", amount_ttc=49968.0)

    res = AwardSimilarityEngine.analyze_candidates(
        tender_title=title,
        buyer_name="CITE UNIVERSITAIRE SAISS II FES",
        line_item_titles=[],
        candidates=[peer_rabat, same_03, same_24],
        min_similarity=28.0,
        limit=5,
        tender_source_type="bdc",
        cosine_sim_by_award_id={
            str(same_24.id): 0.9228,
            str(same_03.id): 0.87,
            str(peer_rabat.id): 0.8415,
        },
    )

    refs = [a["reference"] for a in res["similar_awards"]]
    assert refs[:2] == ["24/2026", "03/2026"]
    assert all(a["same_buyer"] is True for a in res["similar_awards"][:2])
    if "16/2026" in refs:
        rabat_hit = next(a for a in res["similar_awards"] if a["reference"] == "16/2026")
        assert rabat_hit["same_buyer"] is False


def test_bdc_benchmark_blocks_over_500k_ao_and_caps_broad_enseignement_match():
    """
    Regressions for Cases 3 & 4:
      - Case 3 (434693): >500k MAD AO awards (e.g. 887k) must not leak into BDC benchmarks.
      - Case 4 (437336): cross-buyer match solely on broad word 'enseignement' must not
        outrank same-buyer history via vector fusion.
    """
    big_ao = _make_award(
        reference="09/BG/2026",
        title="Achat de fournitures pour matériel informatique",
        buyer="WALI DE LA REGION FES-BOULMANE",
        winner="IMPRIMERIE KARAOUIYINE",
        amount_ttc=887176.8,
    )
    big_ao.compound_ref_key = "AO:999999"

    ws_res = AwardSimilarityEngine.analyze_candidates(
        tender_title="Achat d'une station de travail SIG au profit de l'ANRUR.",
        buyer_name="ANRUR",
        line_item_titles=["Station de travail SIG et IA locale"],
        candidates=[big_ao],
        min_similarity=28.0,
        tender_source_type="bdc",
        cosine_sim_by_award_id={str(big_ao.id): 0.85},
    )
    assert all(a["reference"] != "09/BG/2026" for a in ws_res["similar_awards"])

    midelt = _make_award(
        reference="41/BC/2026",
        title="ACHAT DE FOURNITURES D'ENSEIGNEMENT AU PROFIT DE LA DIRECTION PROVINCIALE DE MIDELT",
        buyer="DIRECTION PROVINCIALE DE L'EDUCATION NATIONALE DE MIDELT",
        winner="SM FOURNITURE",
        amount_ttc=144960.0,
    )
    same_lycee = _make_award(
        reference="12/2026",
        title="ACHAT DE FOURNITURE D'ENSEIGNEMENT ET DE PIECE DE RECHANGE",
        buyer="LYCEE QUALIFIANT HASSAN II - MARRAKECH",
        winner="SOCIETE FARAH BUREAU",
        amount_ttc=8068.8,
    )
    res_ens = AwardSimilarityEngine.analyze_candidates(
        tender_title="ACHAT DE FOURNITURE D'ENSEIGNEMENT",
        buyer_name="LYCEE QUALIFIANT HASSAN II - MARRAKECH",
        line_item_titles=["MARQUEUR BLEU", "MARQUEUR NOIR", "BROSSE"],
        candidates=[midelt, same_lycee],
        min_similarity=28.0,
        tender_source_type="bdc",
        cosine_sim_by_award_id={str(midelt.id): 0.9021, str(same_lycee.id): 0.84},
    )
    assert res_ens["similar_awards"][0]["reference"] == "12/2026"
    assert res_ens["similar_awards"][0]["same_buyer"] is True
    midelt_row = next((a for a in res_ens["similar_awards"] if a["reference"] == "41/BC/2026"), None)
    if midelt_row:
        assert midelt_row["similarity_pct"] <= 68.0


def test_address_inflated_same_buyer_vector_below_096_stays_capped_at_74():
    """
    Regression for Fresh B (437092 / 102/FSR/2026): zero-overlap same-buyer awards
    with address-inflated cosine (0.90-0.94) must stay capped at 74% instead of 92%.
    """
    buyer = "FACULTE DES SCIENCES- RABAT"
    raw_mat = _make_award(
        reference="91/FSR/2026",
        title="Achat de matières premières chimiques",
        buyer=buyer,
        winner="MASTERLAB",
        amount_ttc=68984.4,
    )
    res = AwardSimilarityEngine.analyze_candidates(
        tender_title="Achat de matériel informatique dans le cadre du projet SCHISTES",
        buyer_name=buyer,
        line_item_titles=["Article 1"],
        candidates=[raw_mat],
        min_similarity=28.0,
        tender_source_type="bdc",
        cosine_sim_by_award_id={str(raw_mat.id): 0.92},
    )
    assert res["similar_awards"][0]["match_source"] == "vector"
    assert res["similar_awards"][0]["similarity_pct"] <= 74.0




