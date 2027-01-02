"""Canonical 12-category document taxonomy, sector packs, and YAML rulebook loader."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

RULES_YAML_PATH = Path(__file__).parent / "data" / "rules_morocco_v1.yaml"

# Canonical enums shared across DB, services, API, and UI
BIDDER_TYPES = (
    "standard",
    "auto_entrepreneur",
    "cooperative",
    "public_establishment",
    "foreign",
    "consortium",
)

REQUIRED_STAGES = (
    "bid_submission",
    "provisional_award",
    "pre_mobilisation",
    "execution",
    "renewal",
)

VALIDITY_RULE_TYPES = (
    "fixed_expiry",
    "max_age_from_event",
    "periodic_review",
    "recurring_compliance",
    "event_driven",
    "tender_specific",
    "contract_period",
    "no_fixed_expiry_status_check",
    "issuer_dependent",
    "scoped_entity",
)

SOURCE_CATEGORIES = (
    "legal_rule",
    "authority_requirement",
    "tender_specific",
    "observed_practice",
    "internal_policy",
)

COMPLIANCE_STATUSES = (
    "compliant",
    "missing_from_hub",
    "not_uploaded_unknown",
    "expired",
    "max_age_exceeded",
    "expiring_before_required_stage",
    "wrong_legal_entity",
    "wrong_activity_or_scope",
    "wrong_subject_scope",
    "awaiting_verification",
    "pending_issuance_or_renewal",
    "not_applicable",
    "conflicting_requirements",
)

ACQUISITION_STATUSES = (
    "to_prepare",
    "ready_for_submission",
    "submitted",
    "awaiting_info",
    "under_review",
    "issued",
    "rejected",
    "cancelled",
)

# 12 stable top-level taxonomy categories (decoupled from user-renamable display names)
TOP_LEVEL_CATEGORIES: List[Dict[str, Any]] = [
    {"taxonomy_code": "legal_corporate", "display_name": "Identité juridique & statuts", "sort_order": 10},
    {"taxonomy_code": "tax_social", "display_name": "Fiscalité & sécurité sociale (CNSS)", "sort_order": 20},
    {"taxonomy_code": "qualifications_approvals", "display_name": "Qualifications, agréments & autorisations", "sort_order": 30},
    {"taxonomy_code": "insurance_finance", "display_name": "Assurances & documents financiers", "sort_order": 40},
    {"taxonomy_code": "hr_qualifications", "display_name": "Ressources humaines & qualifications", "sort_order": 50},
    {"taxonomy_code": "technical_references", "display_name": "Références techniques & expérience", "sort_order": 60},
    {"taxonomy_code": "equipment_vehicles", "display_name": "Équipements, véhicules & parc matériel", "sort_order": 70},
    {"taxonomy_code": "products_manufacturers", "display_name": "Produits, constructeurs & conformité", "sort_order": 80},
    {"taxonomy_code": "sites_facilities", "display_name": "Sites, établissements & locaux", "sort_order": 90},
    {"taxonomy_code": "hse_environment", "display_name": "Hygiène, sécurité & environnement (HSE)", "sort_order": 100},
    {"taxonomy_code": "declarations_templates", "display_name": "Déclarations & modèles réutilisables", "sort_order": 110},
    {"taxonomy_code": "tender_working_docs", "display_name": "Documents de travail par marché", "sort_order": 120},
]

# Dynamic sector-specific subfolders proposed based on company profile sectors/activities
SECTOR_SUBFOLDERS: Dict[str, List[Dict[str, str]]] = {
    "btp": [
        {"parent": "qualifications_approvals", "taxonomy_code": "btp_qualification", "display_name": "Qualification & classification BTP"},
        {"parent": "insurance_finance", "taxonomy_code": "btp_insurances", "display_name": "Assurances TRC / RC / Accidents du travail"},
        {"parent": "equipment_vehicles", "taxonomy_code": "btp_equipment_checks", "display_name": "Contrôles engins & levage"},
        {"parent": "technical_references", "taxonomy_code": "btp_references", "display_name": "Attestations de travaux BTP"},
    ],
    "it_telecom": [
        {"parent": "qualifications_approvals", "taxonomy_code": "it_passi_dgssi", "display_name": "Qualification PASSI (DGSSI)"},
        {"parent": "products_manufacturers", "taxonomy_code": "it_oem_letters", "display_name": "Lettres constructeurs / OEM & revendeur"},
        {"parent": "products_manufacturers", "taxonomy_code": "it_anrt_approvals", "display_name": "Agréments équipements ANRT"},
        {"parent": "technical_references", "taxonomy_code": "it_references", "display_name": "Références IT & télécoms"},
    ],
    "cleaning_security": [
        {"parent": "qualifications_approvals", "taxonomy_code": "security_wali_permit", "display_name": "Autorisation Wali (gardiennage)"},
        {"parent": "hr_qualifications", "taxonomy_code": "agent_cards_records", "display_name": "Cartes professionnelles & dossiers agents"},
        {"parent": "tax_social", "taxonomy_code": "social_bds_payroll", "display_name": "BDS, paiements CNSS & paie"},
        {"parent": "insurance_finance", "taxonomy_code": "cleaning_security_insurance", "display_name": "Assurances AT & RC prestation"},
    ],
    "food_catering": [
        {"parent": "qualifications_approvals", "taxonomy_code": "food_onssa", "display_name": "Agréments & autorisations ONSSA"},
        {"parent": "hr_qualifications", "taxonomy_code": "food_handler_medical", "display_name": "Visites médicales manipulateurs (6 mois)"},
        {"parent": "equipment_vehicles", "taxonomy_code": "food_vehicles_hygiene", "display_name": "Agrément véhicules & chaîne du froid"},
        {"parent": "hse_environment", "taxonomy_code": "food_hygiene_logs", "display_name": "Registres hygiène & étalonnage sondes"},
    ],
    "healthcare_medical": [
        {"parent": "sites_facilities", "taxonomy_code": "medical_establishment_decl", "display_name": "Déclarations établissements (AMMPS / DM)"},
        {"parent": "products_manufacturers", "taxonomy_code": "medical_device_reg", "display_name": "Enregistrements DM & AMM"},
        {"parent": "hse_environment", "taxonomy_code": "medical_waste_auth", "display_name": "Déchets médicaux & pharmaceutiques"},
    ],
    "bet_lab_architecture": [
        {"parent": "qualifications_approvals", "taxonomy_code": "bet_agrement", "display_name": "Agrément BET"},
        {"parent": "qualifications_approvals", "taxonomy_code": "lab_semac", "display_name": "Qualification labo BTP & accréditations SEMAC"},
        {"parent": "qualifications_approvals", "taxonomy_code": "architect_order", "display_name": "Inscriptions Ordre des Architectes / IGT"},
        {"parent": "equipment_vehicles", "taxonomy_code": "lab_calibration", "display_name": "Certificats d'étalonnage"},
    ],
    "transport_logistics": [
        {"parent": "equipment_vehicles", "taxonomy_code": "transport_vehicle_auth", "display_name": "Cartes d'autorisation & visites techniques"},
        {"parent": "hr_qualifications", "taxonomy_code": "transport_drivers", "display_name": "Permis, qualifications & matières dangereuses"},
        {"parent": "insurance_finance", "taxonomy_code": "transport_insurance", "display_name": "Assurances flotte & marchandises"},
    ],
    "waste_management": [
        {"parent": "hse_environment", "taxonomy_code": "waste_collection_auth", "display_name": "Autorisations collecte & transport (Loi 28-00)"},
        {"parent": "hse_environment", "taxonomy_code": "waste_tracking_registers", "display_name": "Bordereaux de suivi & registre annuel"},
        {"parent": "insurance_finance", "taxonomy_code": "waste_rc_insurance", "display_name": "RC professionnelle déchets"},
    ],
}

SECTOR_LABELS: Dict[str, str] = {
    "general": "Général / Tous secteurs",
    "btp": "BTP & Travaux Publics",
    "it_telecom": "IT, Télécoms & Cybersécurité",
    "cleaning_security": "Nettoyage, Gardiennage & Facility",
    "food_catering": "Alimentation, Restauration & Traiteur",
    "healthcare_medical": "Santé & Dispositifs Médicaux",
    "bet_lab_architecture": "BET, Laboratoires & Architecture",
    "transport_logistics": "Transport & Logistique",
    "waste_management": "Déchets Dangereux & Médicaux",
}

# Canonical document type -> default taxonomy folder code & sensitivity level
DOC_TYPE_META: Dict[str, Dict[str, str]] = {
    "declaration_honneur": {"folder": "declarations_templates", "sensitivity": "standard", "label": "Déclaration sur l'honneur (Art. 29)"},
    "statuts_societe": {"folder": "legal_corporate", "sensitivity": "financial_legal", "label": "Statuts de la société"},
    "pv_nomination": {"folder": "legal_corporate", "sensitivity": "financial_legal", "label": "PV / décision de nomination"},
    "procuration_pouvoirs": {"folder": "legal_corporate", "sensitivity": "financial_legal", "label": "Procuration / délégation de pouvoir"},
    "rc_modele_9": {"folder": "legal_corporate", "sensitivity": "standard", "label": "Registre de commerce — Modèle 9"},
    "convention_groupement": {"folder": "tender_working_docs", "sensitivity": "financial_legal", "label": "Convention constitutive de groupement"},
    "cautionnement_provisoire": {"folder": "insurance_finance", "sensitivity": "financial_legal", "label": "Cautionnement provisoire (Art. 24)"},
    "rib": {"folder": "insurance_finance", "sensitivity": "financial_legal", "label": "Relevé d'identité bancaire (RIB)"},
    "taxe_professionnelle": {"folder": "tax_social", "sensitivity": "standard", "label": "Inscription à la taxe professionnelle"},
    "attestation_fiscale": {"folder": "tax_social", "sensitivity": "financial_legal", "label": "Attestation de régularité fiscale"},
    "attestation_cnss": {"folder": "tax_social", "sensitivity": "financial_legal", "label": "Attestation CNSS"},
    "attestation_regime_social_alt": {"folder": "tax_social", "sensitivity": "financial_legal", "label": "Attestation régime social alternatif"},
    "auto_entrepreneur_reg": {"folder": "legal_corporate", "sensitivity": "standard", "label": "Immatriculation registre auto-entrepreneur"},
    "cooperative_reg": {"folder": "legal_corporate", "sensitivity": "standard", "label": "Immatriculation registre local coopératives"},
    "public_est_auth_text": {"folder": "legal_corporate", "sensitivity": "standard", "label": "Texte légal d'habilitation établissement public"},
    "foreign_origin_equiv": {"folder": "legal_corporate", "sensitivity": "financial_legal", "label": "Attestations équivalentes pays d'origine"},
    "esign_certificate_meta": {"folder": "legal_corporate", "sensitivity": "standard", "label": "Métadonnées certificat signature électronique"},
    "bds_cnss": {"folder": "tax_social", "sensitivity": "strict_hr_payroll", "label": "Bordereau de déclaration des salaires (BDS)"},
    "paiement_cnss": {"folder": "tax_social", "sensitivity": "financial_legal", "label": "Bordereau de paiement cotisations CNSS"},
    "liste_nominative_salaries": {"folder": "hr_qualifications", "sensitivity": "strict_hr_payroll", "label": "Liste nominative des salariés déclarés"},
    "bulletins_paie_virements": {"folder": "hr_qualifications", "sensitivity": "strict_hr_payroll", "label": "Bulletins de paie / virements salaires"},
    "btp_qualification": {"folder": "btp_qualification", "sensitivity": "standard", "label": "Certificat qualification & classification BTP"},
    "btp_provisional_qual": {"folder": "btp_qualification", "sensitivity": "standard", "label": "Qualification BTP provisoire (1 an)"},
    "assurance_accidents_travail": {"folder": "insurance_finance", "sensitivity": "standard", "label": "Assurance accidents du travail"},
    "assurance_trc": {"folder": "btp_insurances", "sensitivity": "financial_legal", "label": "Assurance Tous Risques Chantier (TRC)"},
    "assurance_rc_pro": {"folder": "insurance_finance", "sensitivity": "standard", "label": "Assurance RC professionnelle / décennale"},
    "lab_btp_qualification": {"folder": "lab_semac", "sensitivity": "standard", "label": "Qualification laboratoire BTP"},
    "semac_iso_17025": {"folder": "lab_semac", "sensitivity": "standard", "label": "Accréditation SEMAC ISO/IEC 17025"},
    "semac_iso_15189": {"folder": "lab_semac", "sensitivity": "standard", "label": "Accréditation SEMAC ISO 15189"},
    "semac_iso_17020": {"folder": "lab_semac", "sensitivity": "standard", "label": "Accréditation SEMAC ISO/IEC 17020"},
    "bet_agrement": {"folder": "bet_agrement", "sensitivity": "standard", "label": "Agrément BET"},
    "architect_order_attestation": {"folder": "architect_order", "sensitivity": "standard", "label": "Attestation Ordre des Architectes"},
    "gardiennage_autorisation": {"folder": "security_wali_permit", "sensitivity": "standard", "label": "Autorisation Wali — gardiennage"},
    "agent_carte_pro": {"folder": "agent_cards_records", "sensitivity": "bid_technical_hr", "label": "Carte professionnelle d'agent"},
    "onssa_approval": {"folder": "food_onssa", "sensitivity": "standard", "label": "Agrément / autorisation sanitaire ONSSA"},
    "food_handler_medical": {"folder": "food_handler_medical", "sensitivity": "bid_technical_hr", "label": "Certificat médical manipulateur d'aliments (6 mois)"},
    "food_vehicle_sanitary": {"folder": "food_vehicles_hygiene", "sensitivity": "standard", "label": "Agrément sanitaire véhicule alimentaire"},
    "temp_logger_calibration": {"folder": "food_hygiene_logs", "sensitivity": "standard", "label": "Étalonnage enregistreur température"},
    "medical_establishment_decl": {"folder": "medical_establishment_decl", "sensitivity": "standard", "label": "Déclaration établissement dispositifs médicaux"},
    "medical_device_reg": {"folder": "medical_device_reg", "sensitivity": "standard", "label": "Certificat d'enregistrement dispositif médical"},
    "pharma_amm": {"folder": "medical_device_reg", "sensitivity": "standard", "label": "AMM produit pharmaceutique"},
    "waste_hazardous_auth": {"folder": "waste_collection_auth", "sensitivity": "standard", "label": "Autorisation collecte/transport déchets dangereux"},
    "waste_medical_auth": {"folder": "waste_collection_auth", "sensitivity": "standard", "label": "Autorisation collecte/transport déchets médicaux"},
    "waste_tracking_slip": {"folder": "waste_tracking_registers", "sensitivity": "standard", "label": "Bordereau de suivi des déchets"},
    "passi_provider": {"folder": "it_passi_dgssi", "sensitivity": "standard", "label": "Qualification prestataire PASSI (DGSSI)"},
    "passi_auditor": {"folder": "it_passi_dgssi", "sensitivity": "bid_technical_hr", "label": "Qualification auditeur individuel PASSI"},
    "anrt_equipment_approval": {"folder": "it_anrt_approvals", "sensitivity": "standard", "label": "Agrément équipement ANRT"},
    "oem_authorization": {"folder": "it_oem_letters", "sensitivity": "standard", "label": "Lettre d'autorisation constructeur (OEM)"},
    "reseller_certificate": {"folder": "it_oem_letters", "sensitivity": "standard", "label": "Certificat revendeur / partenaire officiel"},
    "transport_vehicle_auth": {"folder": "transport_vehicle_auth", "sensitivity": "standard", "label": "Carte d'autorisation véhicule de transport"},
    "visite_technique": {"folder": "transport_vehicle_auth", "sensitivity": "standard", "label": "Certificat de visite technique"},
    "assurance_vehicule": {"folder": "transport_insurance", "sensitivity": "standard", "label": "Attestation d'assurance véhicule"},
    "driver_license_hazmat": {"folder": "transport_drivers", "sensitivity": "bid_technical_hr", "label": "Permis / qualification chauffeur"},
    "technical_reference": {"folder": "technical_references", "sensitivity": "standard", "label": "Attestation de référence technique"},
    "cv_diploma": {"folder": "hr_qualifications", "sensitivity": "bid_technical_hr", "label": "CV / diplôme personnel clé"},
    "calibration_certificate": {"folder": "lab_calibration", "sensitivity": "standard", "label": "Certificat d'étalonnage"},
    "iso_certificate": {"folder": "qualifications_approvals", "sensitivity": "standard", "label": "Certificat ISO"},
    "financial_statements": {"folder": "insurance_finance", "sensitivity": "financial_legal", "label": "États de synthèse / capacité financière"},
    "devis_bdc": {"folder": "tender_working_docs", "sensitivity": "financial_legal", "label": "Devis chiffré BDC (Art. 91)"},
    "acte_engagement": {"folder": "tender_working_docs", "sensitivity": "financial_legal", "label": "Acte d'engagement"},
    "bpde": {"folder": "tender_working_docs", "sensitivity": "financial_legal", "label": "Bordereau des prix — Détail estimatif (BPDE)"},
    "cps_rc_signed": {"folder": "tender_working_docs", "sensitivity": "financial_legal", "label": "CPS / RC signé"},
    "technical_offer": {"folder": "tender_working_docs", "sensitivity": "standard", "label": "Offre technique / méthodologie"},
    "memoire_technique_depose": {"folder": "tender_working_docs", "sensitivity": "standard", "label": "Mémoire technique déposé"},
    "offre_financiere_signee": {"folder": "tender_working_docs", "sensitivity": "financial_legal", "label": "Offre financière signée"},
    "bon_commande_signe": {"folder": "tender_working_docs", "sensitivity": "financial_legal", "label": "Bon de commande (BC) signé / notifié"},
    "marche_signe": {"folder": "tender_working_docs", "sensitivity": "financial_legal", "label": "Marché signé / approuvé"},
    "ordre_service": {"folder": "tender_working_docs", "sensitivity": "financial_legal", "label": "Ordre de service (OS)"},
    "cautionnement_definitif": {"folder": "insurance_finance", "sensitivity": "financial_legal", "label": "Cautionnement définitif"},
    "mainlevee_caution": {"folder": "insurance_finance", "sensitivity": "financial_legal", "label": "Mainlevée de caution"},
    "pv_reception_provisoire": {"folder": "technical_references", "sensitivity": "standard", "label": "PV de réception provisoire"},
    "pv_reception_definitive": {"folder": "technical_references", "sensitivity": "standard", "label": "PV de réception définitive"},
    "decompte_facture": {"folder": "tender_working_docs", "sensitivity": "financial_legal", "label": "Décompte / facture / attachement"},
    "equipment_inspection": {"folder": "equipment_vehicles", "sensitivity": "standard", "label": "Rapport de contrôle équipement / levage"},
    "product_conformity": {"folder": "products_manufacturers", "sensitivity": "standard", "label": "Certificat de conformité produit"},
}


@lru_cache(maxsize=1)
def load_moroccan_compliance_rules() -> List[Dict[str, Any]]:
    """Loads the versioned Moroccan procurement compliance rulebook from YAML."""
    if not RULES_YAML_PATH.exists():
        return []
    data = yaml.safe_load(RULES_YAML_PATH.read_text(encoding="utf-8")) or {}
    rules = data.get("rules") or []
    return [r for r in rules if isinstance(r, dict) and r.get("rule_code")]


def get_folder_code_for_doc_type(document_type_code: str) -> str:
    meta = DOC_TYPE_META.get(document_type_code) or {}
    return meta.get("folder") or "tender_working_docs"


SENSITIVITY_TIERS = ("standard", "bid_technical_hr", "financial_legal", "strict_hr_payroll")


def normalize_sensitivity(level: Optional[str]) -> str:
    """Normalize legacy or free-form sensitivity tags to the 4 canonical tiers."""
    raw = (level or "standard").strip().lower()
    if raw == "sensitive_hr":
        return "strict_hr_payroll"
    if raw in SENSITIVITY_TIERS:
        return raw
    return "standard"


def get_sensitivity_for_doc_type(document_type_code: str) -> str:
    meta = DOC_TYPE_META.get(document_type_code) or {}
    return normalize_sensitivity(meta.get("sensitivity") or "standard")


def get_label_for_doc_type(document_type_code: str) -> str:
    meta = DOC_TYPE_META.get(document_type_code) or {}
    return meta.get("label") or document_type_code.replace("_", " ").title()


def build_proposed_folder_plan(sectors: List[str]) -> List[Dict[str, Any]]:
    """Builds the dynamic initial folder tree for a company based on its declared sectors."""
    plan: List[Dict[str, Any]] = []
    for cat in TOP_LEVEL_CATEGORIES:
        plan.append({
            "taxonomy_code": cat["taxonomy_code"],
            "display_name": cat["display_name"],
            "parent_taxonomy_code": None,
            "sector_code": None,
            "sort_order": cat["sort_order"],
        })
    seen_sub = set()
    sort_idx = 200
    for sec in sectors or []:
        for sub in SECTOR_SUBFOLDERS.get(sec, []):
            code = sub["taxonomy_code"]
            if code in seen_sub:
                continue
            seen_sub.add(code)
            sort_idx += 10
            plan.append({
                "taxonomy_code": code,
                "display_name": sub["display_name"],
                "parent_taxonomy_code": sub["parent"],
                "sector_code": sec,
                "sort_order": sort_idx,
            })
    return plan


def normalize_sector_codes(raw_sectors: Optional[List[str]]) -> List[str]:
    """Maps free-form company/profile sector labels to canonical sector pack keys."""
    if not raw_sectors:
        return []
    mapping = {
        "btp": ("btp", "travaux", "construction", "génie civil", "genie civil", "batiment", "bâtiment", "voirie"),
        "it_telecom": ("it", "info", "logiciel", "telecom", "télécom", "cyber", "passi", "réseau", "reseau", "digital", "ia"),
        "cleaning_security": ("nettoyage", "gardiennage", "sécurité", "securite", "surveillance", "jardinage", "facility", "propreté", "proprete"),
        "food_catering": ("aliment", "restaur", "traiteur", "onssa", "denrée", "denree", "repas", "catering", "food"),
        "healthcare_medical": ("médic", "medic", "santé", "sante", "pharma", "hopital", "hôpital", "dispositif", "ammps"),
        "bet_lab_architecture": ("bet", "étude", "etude", "laboratoire", "labo", "semac", "architect", "topograph", "géomètre"),
        "transport_logistics": ("transport", "logist", "véhicule", "vehicule", "livraison", "fret", "flotte"),
        "waste_management": ("déchet", "dechet", "assainiss", "environnement", "biomed"),
    }
    out: List[str] = []
    for raw in raw_sectors:
        low = str(raw or "").lower().strip()
        if not low:
            continue
        if low in SECTOR_SUBFOLDERS:
            if low not in out:
                out.append(low)
            continue
        for code, kws in mapping.items():
            if any(k in low for k in kws) and code not in out:
                out.append(code)
    return out
