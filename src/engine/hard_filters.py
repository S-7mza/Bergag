import logging
from datetime import datetime, timezone
from typing import Tuple, List
from src.profiles.schema import CompanyProfileSchema
from src.engine.cancellation_tracker import is_cancellation_notice

from src.engine.lexical_matcher import strip_accents

logger = logging.getLogger(__name__)

# Moroccan city/province -> official region mapping (accent-stripped lowercase)
_MOROCCO_CITY_TO_REGION = {
    "casablanca": "casablanca-settat", "mohammedia": "casablanca-settat", "settat": "casablanca-settat",
    "el jadida": "casablanca-settat", "berrechid": "casablanca-settat", "nouaceur": "casablanca-settat",
    "benslimane": "casablanca-settat", "mediouna": "casablanca-settat", "sidi bennour": "casablanca-settat",
    "rabat": "rabat-sale-kenitra", "sale": "rabat-sale-kenitra", "kenitra": "rabat-sale-kenitra",
    "temara": "rabat-sale-kenitra", "skhirat": "rabat-sale-kenitra", "khemisset": "rabat-sale-kenitra",
    "sidi kacem": "rabat-sale-kenitra", "sidi slimane": "rabat-sale-kenitra",
    "tanger": "tanger-tetouan-al hoceima", "assilah": "tanger-tetouan-al hoceima",
    "tetouan": "tanger-tetouan-al hoceima", "al hoceima": "tanger-tetouan-al hoceima",
    "hoceima": "tanger-tetouan-al hoceima", "chefchaouen": "tanger-tetouan-al hoceima",
    "larache": "tanger-tetouan-al hoceima", "ouazzane": "tanger-tetouan-al hoceima",
    "marrakech": "marrakech-safi", "safi": "marrakech-safi", "essaouira": "marrakech-safi",
    "al haouz": "marrakech-safi", "haouz": "marrakech-safi", "el kelaa": "marrakech-safi",
    "youssoufia": "marrakech-safi", "chichaoua": "marrakech-safi", "rehamna": "marrakech-safi",
    "fes": "fes-meknes", "meknes": "fes-meknes", "taza": "fes-meknes", "ifrane": "fes-meknes",
    "sefrou": "fes-meknes", "el hajeb": "fes-meknes", "taounate": "fes-meknes", "boulemane": "fes-meknes",
    "agadir": "souss-massa", "inezgane": "souss-massa", "taroudant": "souss-massa",
    "tiznit": "souss-massa", "chtouka": "souss-massa", "tata": "souss-massa",
    "oujda": "oriental", "nador": "oriental", "berkane": "oriental", "driouch": "oriental", "guercif": "oriental",
    "beni mellal": "beni mellal-khenifra", "khenifra": "beni mellal-khenifra", "khouribga": "beni mellal-khenifra",
    "laayoune": "laayoune-sakia el hamra", "dakhla": "dakhla-oued ed-dahab", "oued ed dahab": "dakhla-oued ed-dahab",
    "errachidia": "draa-tafilalet", "ouarzazate": "draa-tafilalet", "tinghir": "draa-tafilalet", "zagora": "draa-tafilalet",
}

def evaluate_hard_filters(tender_data: dict, profile: CompanyProfileSchema) -> Tuple[bool, List[str]]:
    """
    Stage 1: Binary Elimination Gate & Pre-conditions.
    Evaluates mandatory operational criteria: status, submission deadline,
    geographic coverage, and category alignment.
    
    Returns:
        (is_eligible: bool, rejection_reasons: list[str])
    """
    reasons = []

    # 1. Status Filter (both in-place cancellation and published cancellation notices)
    status = (tender_data.get("status") or "active").lower().strip()
    is_cancelled_notice = is_cancellation_notice(tender_data.get("title"), tender_data.get("reference"))
    if status in ("annule", "annulé", "cancelled") or is_cancelled_notice:
        reasons.append("Consultation officiellement annulée par l'acheteur (ou avis de décision d'annulation).")

    # 2. Deadline Remaining Buffer
    deadline_at_str = tender_data.get("deadline_at")
    if deadline_at_str:
        try:
            deadline_dt = datetime.fromisoformat(deadline_at_str)
            now_dt = datetime.now(timezone.utc)
            if deadline_dt.tzinfo is None:
                deadline_dt = deadline_dt.replace(tzinfo=timezone.utc)
            
            hours_remaining = (deadline_dt - now_dt).total_seconds() / 3600.0
            min_hours = profile.macro_filters.minimum_deadline_hours

            if hours_remaining <= 0:
                reasons.append("Date limite de dépôt dépassée (Consultation clôturée).")
            elif hours_remaining < min_hours:
                reasons.append(
                    f"Délai de réponse très court ({hours_remaining:.1f}h restantes - minimum profil: {min_hours}h)."
                )
        except Exception as e:
            logger.warning(f"Error parsing deadline for hard filter: {e}")

    # 3. Geographic Coverage Filter
    geo = profile.macro_filters.geographic_coverage
    preferred_regions = [strip_accents(r) for r in geo.get("preferred_regions", [])]
    exec_loc_raw = tender_data.get("execution_location") or ""
    exec_loc = strip_accents(exec_loc_raw)
    if preferred_regions and exec_loc:
        matched_geo = (
            "national" in exec_loc
            or any(pref in exec_loc for pref in preferred_regions)
            or any(
                city in exec_loc and region in preferred_regions
                for city, region in _MOROCCO_CITY_TO_REGION.items()
            )
        )
        if not matched_geo:
            if geo.get("mode") == "regional":
                reasons.append(
                    f"Lieu d'exécution '{tender_data.get('execution_location')}' "
                    f"en dehors des régions cibles: {geo.get('preferred_regions')}."
                )
            else:
                reasons.append(
                    f"Lieu d'exécution '{tender_data.get('execution_location')}' "
                    f"hors territoire prioritaire ({', '.join(geo.get('preferred_regions', []))})."
                )

    # 4. Main Category Filter
    allowed_categories = [c.lower() for c in (profile.macro_filters.categories or [])]
    tender_cat = (tender_data.get("main_category") or "").lower()
    if allowed_categories and tender_cat:
        if tender_cat not in allowed_categories:
            reasons.append(
                f"Catégorie '{tender_data.get('main_category')}' non ciblée "
                f"(profil: {profile.macro_filters.categories})."
            )

    # 5. Prestation Type Filter (eliminate fundamentally disjoint public procurement categories)
    allowed_prestations = [strip_accents(p) for p in (getattr(profile.macro_filters, "prestation_types", None) or []) if str(p).strip()]
    tender_prestation_raw = tender_data.get("prestation_type") or ""
    tender_prestation = strip_accents(tender_prestation_raw)
    if allowed_prestations and tender_prestation:
        allowed_a4 = set(getattr(profile.macro_filters, "allowed_annexe4_codes", None) or [])
        excluded_a4 = set(getattr(profile.macro_filters, "excluded_annexe4_codes", None) or [])
        if allowed_a4 or excluded_a4:
            from src.engine.art91_mapping import UNRESOLVED_CODE, load_art91_mappings, resolve_legal_nature

            ln_map = load_art91_mappings().get("legal_natures") or {}
            resolved = resolve_legal_nature(nature_raw=tender_prestation_raw, explicit_nature_map=ln_map)
            a4_code = resolved.get("legal_nature_code")
            if a4_code and a4_code != UNRESOLVED_CODE:
                if a4_code in excluded_a4 or (allowed_a4 and a4_code not in allowed_a4):
                    reasons.append(
                        f"Prestation '{tender_prestation_raw}' incompatible avec le profil "
                        f"({', '.join(profile.macro_filters.prestation_types[:2])})."
                    )

        # Build profile's own vocabulary so indicators belonging to the profile itself are never vetoed
        own_vocab = " ".join(
            allowed_prestations
            + [strip_accents(k) for k in (getattr(getattr(profile, "radar", None), "keywords", None) or [])]
            + [
                strip_accents(syn)
                for item in (getattr(profile, "catalog", None) or [])
                for syn in (getattr(item, "synonyms_fr", None) or [])
            ]
        )
        disjoint_indicators = [
            "transport", "engin", "engins", "citerne", "citernes", "vehicule", "vehicules",
            "carburant", "gasoil", "lubrifiant", "alimentation", "denree", "denrees",
            "gardiennage", "securite des locaux", "nettoyage", "jardinage", "espaces verts",
            "construction", "voirie", "assainissement", "plomberie", "peinture", "maconnerie",
        ]
        active_disjoint = [ind for ind in disjoint_indicators if ind not in own_vocab]
        if any(ind in tender_prestation for ind in active_disjoint):
            reasons.append(
                f"Prestation '{tender_prestation_raw}' incompatible avec le profil "
                f"({', '.join(profile.macro_filters.prestation_types[:2])})."
            )

    is_eligible = len(reasons) == 0
    return is_eligible, reasons
