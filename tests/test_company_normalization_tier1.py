from src.ingestion.utils import company_group_key, normalize_company_key


def test_trailing_city_qualifiers_merge_cleanly():
    # Exact ZARIDECO & INFODIX prod cases
    assert company_group_key("Société ZARIDECO SARL AU de Fès") == "zarideco"
    assert company_group_key("ZARIDECO") == "zarideco"
    assert company_group_key("Société INFODIX SARL de Rabat") == "infodix"
    assert company_group_key("INFODIX") == "infodix"

    # Explicit "à <city>"
    assert company_group_key("Sté ATOURRATE (S.A.R.L) à FES") == "atourrate"
    assert company_group_key("ATOURRATE") == "atourrate"
    assert company_group_key("Sté KARMO TRAV à MEKNES") == "karmotrav"

    # Explicit ", <city>" + leading "La Société"
    assert company_group_key("STE GADMAY CONSO SARL AU, CASABLANCA") == "gadmayconso"
    assert company_group_key("GADMAY CONSO") == "gadmayconso"
    assert company_group_key("La Société BIG INJAZ, Safi") == "biginjaz"
    assert company_group_key("BIG INJAZ") == "biginjaz"
    assert company_group_key("La Société LGCI SARL, Agadir") == "lgci"
    assert company_group_key("LGCI") == "lgci"

    # Explicit "- <city>" and "(<city>)"
    assert company_group_key("STE ZAH BUSINESS SARL -Meknès") == "zahbusiness"
    assert company_group_key("ZAH BUSINESS") == "zahbusiness"
    assert company_group_key("STE ATLAS PRO (CASABLANCA)") == "atlaspro"

    # Explicit "sise à <address>" clause
    assert (
        normalize_company_key(
            "Société GRANDE SOCIETE DES EQUIPEMENTS SARL sise à 101 RUE MLY ABDELAZIZ, bureau N°4 - Kenitra"
        )
        == "grande des equipements"
    )


def test_au_preserved_unless_paired_with_legal_form():
    # Real French brand names MUST keep "au"
    assert normalize_company_key("AU BON PAIN") == "au bon pain"
    assert normalize_company_key("AU FIL DE L'EAU SARL") == "au fil de l eau"
    # Legal form variants MUST drop "au" / "d'au" / "à associé unique"
    assert company_group_key("ALPHA TECH SARL AU") == "alphatech"
    assert company_group_key("ALPHA TECH S.A.R.L. A.U.") == "alphatech"
    assert company_group_key("ALPHA TECH SARL D'AU") == "alphatech"
    assert company_group_key("ALPHA TECH SARL A ASSOCIE UNIQUE") == "alphatech"
    assert company_group_key("ALPHA TECH SARLAU") == "alphatech"
    assert company_group_key("FOREST ATLAS-AU") == "forestatlas"


def test_bare_city_names_and_brand_names_are_never_stripped():
    # Bare trailing cities MUST stay intact (often part of legal name!)
    assert company_group_key("CLINIQUE LE GRAND TANGER") == "cliniquelegrandtanger"
    assert company_group_key("CHATEAU SAFI") == "chateausafi"
    assert company_group_key("CABINET VETERINAIRE DAKHLA") == "cabinetveterinairedakhla"
    assert company_group_key("DP RABAT") == "dprabat"
    assert company_group_key("CASABLANCA AMÉNAGEMENT") == "casablancaamenagement"
    assert company_group_key("RABAT REGION AMENAGEMENT") == "rabatregionamenagement"

    # Leading article kept when NOT introducing a legal prefix
    assert company_group_key("LA BANQUE CENTRALE") == "labanquecentrale"

    # City alone MUST NOT be erased to empty string
    assert company_group_key("FES") == "fes"
    assert company_group_key("STE DE FES") == "defes"

    # HTML entities unescaped cleanly
    assert company_group_key("2SR SERVICES &amp; SUPPLIES RABAT") == company_group_key(
        "2SR SERVICES & SUPPLIES RABAT"
    )


def test_single_dot_legal_acronyms_merge_without_touching_domains():
    assert company_group_key("STE PROMAMEC S.A") == "promamec"
    assert company_group_key("STE PROMAMEC SA") == "promamec"
    assert company_group_key("STE PROMAMEC S.A.") == "promamec"
    assert company_group_key("ACME S.A.S") == "acme"
    assert company_group_key("ACME S.N.C") == "acme"
    assert company_group_key("ACME G.I.E") == "acme"
    # Domain names MUST stay intact
    assert normalize_company_key("STE TERA.MA SARL") == "tera ma"
    assert company_group_key("tera.ma") == "terama"


def test_groupement_member_order_normalized_and_separate_from_solo():
    g1 = company_group_key("GROUPEMENT PROMAMEC ET BRONCAMED")
    g2 = company_group_key("Groupement BRONCAMED et PROMAMEC")
    g3 = company_group_key("GME STE BRONCAMED SARL & STE PROMAMEC S.A.")
    g4 = company_group_key("Groupement conjoint PROMAMEC / BRONCAMED")
    assert g1 == g2 == g3 == g4 == "groupementbroncamedpromamec"
    # Consortium revenue MUST remain separate from standalone member companies
    assert g1 != company_group_key("PROMAMEC")
    assert g1 != company_group_key("BRONCAMED")



def test_glued_and_spaced_legal_form_suffixes_unify():
    assert company_group_key("STE ISOMED SARL") == "isomed"
    assert company_group_key("STE ISOMEDSARL") == "isomed"
    assert company_group_key("ISOMED") == "isomed"
    assert company_group_key("STE SONACER TRAVSARL") == company_group_key("SONACER TRAV")
    assert company_group_key("LINDIASARLAU") == "lindia"
    assert company_group_key("NMNsarl") == "nmn"
    assert company_group_key("SMAILIA STRUCTURE S A R L AU") == "smailiastructure"
    assert company_group_key("Société SMAILIA STRUCTURE, S A R L AU") == "smailiastructure"
    assert company_group_key("F.R.E.T.E.L S.A.R. L") == "fretel"
    assert company_group_key("STE LIBRAIRIE IQRAE S.A.R. L") == "librairieiqrae"
    # Bare "SARL AU" falls back cleanly without crashing
    assert normalize_company_key("SARL AU") != ""
