"""Canonical clean, human-readable URL slug helpers (zero query-string noise)."""
from __future__ import annotations

import unicodedata
from typing import Optional
from urllib.parse import quote

# Bidirectional canonical URL slugs for Annexe 4 legal procurement segments
SEGMENT_TO_SLUG: dict[str, str] = {
    "annexe4_trav_amenagement_entretien": "amenagement-entretien-batiments",
    "annexe4_trav_voirie_reseaux": "entretien-voies-reseaux-ouvrages",
    "annexe4_trav_vrd_eau_genie_civil": "vrd-eau-assainissement-genie-civil",
    "annexe4_trav_espaces_verts": "espaces-verts-jardinage",
    "annexe4_trav_equipements_techniques": "installation-equipements-techniques",
    "annexe4_fourn_bureau_papeterie": "fournitures-bureau-imprimes",
    "annexe4_fourn_it_logiciels": "logiciels-progiciels",
    "annexe4_fourn_it_materiel": "materiel-it-datacenter",
    "annexe4_fourn_mobilier": "mobilier-bureau-equipement",
    "annexe4_fourn_cuisine_electromenager": "cuisine-electromenager-froid",
    "annexe4_fourn_carburants": "carburants-lubrifiants-pneus",
    "annexe4_fourn_medicaments_reactifs": "medicaments-medical-reactifs",
    "annexe4_fourn_hygiene_desinfection": "hygiene-nettoyage-desinfection",
    "annexe4_fourn_materiaux_outillage": "materiaux-outillage-quincaillerie",
    "annexe4_fourn_equipements_techniques_industriels": "equipements-hydrauliques-industriels",
    "annexe4_fourn_habillement": "habillement-tenues-sport",
    "annexe4_fourn_pieces_auto": "pieces-auto-engins",
    "annexe4_fourn_denrees_alimentaires": "denrees-alimentaires-fourrage",
    "annexe4_fourn_vehicules_engins": "vehicules-motocycles-engins",
    "annexe4_serv_entretien_it": "maintenance-it-logiciels",
    "annexe4_serv_entretien_clim_elec": "maintenance-clim-ascenseurs-technique",
    "annexe4_serv_entretien_vehicules": "entretien-reparation-vehicules",
    "annexe4_serv_entretien_mobilier_bureau": "entretien-mobilier-materiel-bureau",
    "annexe4_serv_nettoyage_gardiennage": "nettoyage-locaux-gardiennage",
    "annexe4_serv_sante_analyses": "prestations-medicales-analyses",
    "annexe4_serv_etudes_conseil_formation": "etudes-conseil-audit-formation",
    "annexe4_serv_impression_evenementiel": "impression-restauration-evenementiel",
    "annexe4_serv_transport_courrier": "transport-location-courrier",
}

SLUG_TO_SEGMENT: dict[str, str] = {slug: code for code, slug in SEGMENT_TO_SLUG.items()}


def slugify_clean(text: Optional[str]) -> str:
    """Normalizes a human label into a clean ASCII kebab-case slug."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    plain = "".join(
        ch for ch in unicodedata.normalize("NFKD", raw) if not unicodedata.combining(ch)
    ).lower()
    out: list[str] = []
    prev_dash = False
    for ch in plain:
        if ch.isalnum():
            out.append(ch)
            prev_dash = False
        elif not prev_dash:
            out.append("-")
            prev_dash = True
    return "".join(out).strip("-")


def segment_to_slug(segment_code: str) -> str:
    code = (segment_code or "").strip()
    if code in SEGMENT_TO_SLUG:
        return SEGMENT_TO_SLUG[code]
    return slugify_clean(code)


def slug_to_segment(slug: str) -> str:
    s = (slug or "").strip().lower()
    if s in SLUG_TO_SEGMENT:
        return SLUG_TO_SEGMENT[s]
    if s.startswith("annexe4_"):
        return s
    return slug.strip()


def profile_to_slug(profile_id: Optional[str]) -> str:
    pid = (profile_id or "").strip().lower()
    if not pid or pid in ("all", "tous", "*"):
        return "tous"
    return pid.replace("_", "-")


def category_to_slug(category: Optional[str]) -> str:
    s = slugify_clean(category)
    if s in ("fourniture", "fournitures", "materiel"):
        return "fournitures"
    if s in ("service", "services"):
        return "services"
    if s in ("travaux", "travail"):
        return "travaux"
    if "materiel" in s and "service" in s:
        return "materiel-services"
    return s or "toutes"


def build_clean_offers_url(
    *,
    source_type: str = "bdc",
    profile_id: Optional[str] = None,
    segment_code: Optional[str] = None,
    region: Optional[str] = None,
    category: Optional[str] = None,
    search: Optional[str] = None,
) -> str:
    """Builds a clean RESTful `/offres/...` URL without variable query clutter."""
    st = "ao" if (source_type or "bdc").strip().lower() == "ao" else ("all" if (source_type or "").strip().lower() == "all" else "bdc")
    base = "/offres" if st == "all" else f"/offres/{st}"

    if segment_code:
        url = f"{base}/segment/{quote(segment_to_slug(segment_code))}"
    elif region:
        url = f"{base}/region/{quote(slugify_clean(region))}"
    elif category:
        url = f"{base}/categorie/{quote(category_to_slug(category))}"
    elif profile_id and profile_id.strip().lower() not in ("all", "tous", "*"):
        url = f"{base}/secteur/{quote(profile_to_slug(profile_id))}"
    else:
        url = base

    q_clean = (search or "").strip()
    if q_clean:
        url += f"?q={quote(q_clean)}"
    return url
