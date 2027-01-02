"""Public SEO routes for Arabic SSR landing pages (/ar/*), Sector hubs (/secteurs/*),
and Décret 2-22-431 pillar guides (/guides/*).

All pages render pure semantic HTML with zero client-side JS bloat, proper
canonicals, hreflang pairs, BreadcrumbList / FAQPage / Article JSON-LD, and
graceful DB fallback for offline tests.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.database.session import get_db_session

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

CANONICAL_BASE = "https://mostachar.ma"
SITEMAP_LASTMOD = "2026-12-30"
LEGAL_NOTICE = "Indicatif — ne constitue pas un avis juridique"
INDEXNOW_KEY = (os.getenv("INDEXNOW_KEY") or "mostachar2026indexnow8f4c9a1e7b3").strip()

router = APIRouter(include_in_schema=False)

# Simple in-memory TTL cache for live anonymized sector stats (1 hour)
_SECTOR_STATS_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_CACHE_TTL_SECONDS = 3600.0


def _base_ctx(
    *,
    title: str,
    description: str,
    canonical_url: str,
    html_lang: str = "fr",
    html_dir: str = "ltr",
    og_locale: str = "fr_MA",
    hreflangs: Optional[List[Tuple[str, str]]] = None,
    schemas: Optional[List[Dict[str, Any]]] = None,
    active_section: str = "",
) -> Dict[str, Any]:
    return {
        "title": title,
        "description": description,
        "canonical_url": canonical_url,
        "html_lang": html_lang,
        "html_dir": html_dir,
        "og_locale": og_locale,
        "hreflangs": hreflangs or [],
        "schemas": schemas or [],
        "active_section": active_section,
        "has_compiled_tailwind": (STATIC_DIR / "css" / "tailwind.min.css").exists(),
        "legal_notice": LEGAL_NOTICE,
    }


def _breadcrumb_schema(items: List[Tuple[str, str]]) -> Dict[str, Any]:
    return {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": idx, "name": name, "item": url}
            for idx, (name, url) in enumerate(items, start=1)
        ],
    }


def _faq_schema(faqs: List[Dict[str, str]]) -> Dict[str, Any]:
    return {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {
                "@type": "Question",
                "name": f["q"],
                "acceptedAnswer": {"@type": "Answer", "text": f["a"]},
            }
            for f in faqs
        ],
    }


# ---------------------------------------------------------------------------
# Tier 2 — High-Intent Sector Pages (/secteurs & /secteurs/{slug})
# ---------------------------------------------------------------------------

SEO_SECTORS: List[Dict[str, Any]] = [
    {
        "slug": "informatique-digital",
        "signup_sector_id": "special_ai_hybrid",
        "icon": "💻",
        "icon_key": "sparkles",
        "name": "Informatique, Digital & IA",
        "short_label": "Informatique & IT",
        "h1": "Appels d'offres Informatique, Digital & IA au Maroc",
        "title": "Appels d'offres Informatique Maroc | Mostachar",
        "description": "Suivez les appels d'offres IT, logiciels, cybersécurité, serveurs et bons de commande informatique publiés sur marchespublics.gov.ma.",
        "intro": "Les administrations, ministères et établissements publics marocains publient chaque semaine des appels d'offres et bons de commande en matériel informatique, développement logiciel, cloud, réseaux, cybersécurité et maintenance IT.",
        "query_terms": ["informatique", "logiciel", "serveur", "réseau", "numérique", "application", "cybersécurité", "imprimante"],
        "typical_types": [
            "Acquisition de serveurs, PC portables, imprimantes et licences logicielles",
            "Développement et refonte de portails web, applications métiers et API",
            "Maintenance préventive/corrective du parc informatique et infogérance",
            "Prestations de cybersécurité, audit SI, sauvegarde et cloud souverain",
        ],
        "buyers_profile": "Ministères, universités, CHU, agences nationales, collectivités territoriales, offices et établissements publics lançant à la fois des BDC matériels/licences (délai court 48h) et des AO ouverts de développement ou d'infogérance.",
        "pricing_tips": "Séparez clairement matériel, licences, installation, formation et garantie 12–36 mois : sur les BDC IT, les variations de change et de stock fournisseur impactent directement la marge. Comparez vos prix unitaires HT aux attributions récentes avant de soumissionner.",
        "required_docs": [
            "Attestations CNSS, DGI, Modèle J et signature électronique Barid eSign valides.",
            "Attestations de références similaires en développement SI, réseaux ou cybersécurité (souvent éliminatoires en AO).",
            "Certificats de partenariat constructeur / distributeur agréé et fiches techniques officielles pour le matériel.",
            "CV et certifications des profils clés (développeurs, chefs de projet, ingénieurs sécurité/cloud).",
        ],
        "faqs": [
            {"q": "Quels acheteurs publics publient le plus de marchés IT au Maroc ?", "a": "Les ministères, universités, CHU, agences publiques, banques/institutions para-publiques et collectivités territoriales publient régulièrement des AO ouverts et BDC informatiques sur marchespublics.gov.ma."},
            {"q": "Les bons de commande informatiques sont-ils soumis à un plafond ?", "a": "Oui, dans le cadre de l'article 91 du Décret n° 2-22-431, les achats par bon de commande de fournitures et services courants suivent des plafonds annuels réglementaires par acheteur (indicatif — ne constitue pas un avis juridique)."},
            {"q": "Comment estimer ses prix face aux concurrents sur un marché IT ?", "a": "Mostachar agrège l'historique des prix attribués et les PV d'attribution publiés afin de comparer vos coûts unitaires BPDE aux repères du marché marocain."},
        ],
    },
    {
        "slug": "btp-travaux",
        "signup_sector_id": "btp_construction",
        "icon": "🏗️",
        "icon_key": "hard-hat",
        "name": "BTP, Travaux & Construction",
        "short_label": "BTP & Travaux",
        "h1": "Appels d'offres BTP, Travaux & Construction au Maroc",
        "title": "Appels d'offres BTP & Travaux Maroc | Mostachar",
        "description": "Alertes appels d'offres BTP, routes, gros œuvre, aménagement et bons de commande travaux publics au Maroc avec historique des prix attribués.",
        "intro": "Le BTP représente le premier volume en valeur des marchés publics au Maroc : construction et réhabilitation de bâtiments, voirie, assainissement, aménagements extérieurs et entretien courant via appels d'offres ouverts et bons de commande.",
        "query_terms": ["travaux", "construction", "aménagement", "réhabilitation", "bâtiment", "voirie", "peinture", "plomberie"],
        "typical_types": [
            "Construction, extension et réhabilitation d'établissements publics et écoles",
            "Travaux de voirie, éclairage public, assainissement et réseaux divers (VRD)",
            "Travaux de second œuvre : peinture, étanchéité, menuiserie et plomberie",
            "Entretien courant et réparations urgentes par bon de commande",
        ],
        "buyers_profile": "Communes, conseils provinciaux/régionaux, AREF, directions provinciales de l'Équipement, offices (ONEE, agences urbaines) et ministères avec forte concentration d'appels d'offres allotis et de BDC d'entretien courant.",
        "pricing_tips": "Dans les travaux, le seuil d'offre anormalement basse (-20 % sous l'estimation selon l'Art. 44) et la cohérence du sous-détail de prix sont critiques. Intégrez les frais d'installation de chantier, essais laboratoire, sécurité et transport des matériaux.",
        "required_docs": [
            "Certificat de qualification et de classification BTP conforme aux secteurs et classes exigés au RC.",
            "Cautionnement provisoire (montant exact et référence d'AO vérifiés) pour la majorité des AO travaux.",
            "Attestation de visite des lieux lorsque celle-ci est rendue obligatoire par le règlement de consultation.",
            "Liste du matériel de chantier, moyens humains encadrants et attestations de bonne exécution récentes.",
        ],
        "faqs": [
            {"q": "Comment suivre les appels d'offres BTP par région au Maroc ?", "a": "Configurez votre zone géographique (Casablanca-Settat, Rabat-Salé-Kénitra, Tanger, Marrakech, etc.) dans Mostachar pour ne recevoir que les chantiers pertinents."},
            {"q": "Pourquoi surveiller le seuil d'offre anormalement basse (Article 44) ?", "a": "Dans les travaux, une offre trop basse par rapport à l'estimation peut être écartée ou nécessiter un sous-détail de prix justificatif. Vérifiez systématiquement vos marges et prix unitaires."},
            {"q": "Les marchés travaux nécessitent-ils une qualification/classification ?", "a": "De nombreux AO travaux exigent un certificat de qualification et de classification (ou références similaires). Vérifiez toujours le règlement de consultation (RC) avant de soumissionner."},
        ],
    },
    {
        "slug": "fournitures-bureau",
        "signup_sector_id": "bureau_mobilier",
        "icon": "📦",
        "icon_key": "package",
        "name": "Fournitures & Mobilier de Bureau",
        "short_label": "Fournitures & Mobilier",
        "h1": "Bons de commande & Appels d'offres Fournitures de Bureau",
        "title": "Bons de commande Fournitures Bureau | Mostachar",
        "description": "Repérez les bons de commande et appels d'offres de fournitures de bureau, consommables et mobilier publiés au Maroc.",
        "intro": "Les fournitures de bureau, consommables d'impression, papeterie et mobilier font partie des consultations les plus fréquentes en bons de commande (BDC) sur marchespublics.gov.ma, avec des délais de réponse très courts.",
        "query_terms": ["fourniture", "mobilier", "bureau", "papeterie", "consommable", "toner", "cartouche", "impression"],
        "typical_types": [
            "Fournitures de bureau, papeterie et consommables informatiques (toners, cartouches)",
            "Acquisition et livraison de mobilier de bureau, rayonnages et fauteuils",
            "Travaux d'impression, reprographie et édition de supports institutionnels",
            "Marchés-cadres annuels de fournitures courantes multi-sites",
        ],
        "faqs": [
            {"q": "Pourquoi les alertes rapides sont-elles critiques sur les BDC fournitures ?", "a": "Les délais de dépôt d'un bon de commande sont souvent courts (parfois 48h ouvrables). Être alerté dès la publication permet d'obtenir vos devis fournisseurs à temps."},
            {"q": "Peut-on consulter les prix unitaires attribués pour le mobilier ?", "a": "Oui, Mostachar centralise les historiques d'attribution pour vous aider à calibrer vos prix sur les bordereaux de prix (BPDE)."},
            {"q": "Les PME et coopératives peuvent-elles répondre facilement ?", "a": "Oui, les BDC et marchés allotis favorisent l'accès des TPME locales et jeunes entreprises innovantes au Maroc."},
        ],
    },
    {
        "slug": "climatisation-electrique",
        "signup_sector_id": "electricite_fluides",
        "icon": "❄️",
        "icon_key": "zap",
        "name": "Climatisation, Électricité & Maintenance",
        "short_label": "HVAC & Électricité",
        "h1": "Appels d'offres Climatisation, Électricité & Maintenance",
        "title": "Appels d'offres Climatisation & Élec | Mostachar",
        "description": "Alertes appels d'offres et bons de commande climatisation split, HVAC, électricité, groupes électrogènes et maintenance technique au Maroc.",
        "intro": "Acquisition et pose de climatiseurs split inverter, tableaux électriques, onduleurs, groupes électrogènes, éclairage LED et contrats de maintenance préventive/corrective constituent un gisement régulier de BDC et d'appels d'offres au Maroc.",
        "query_terms": ["climatisation", "climatiseur", "électricité", "électrique", "groupe électrogène", "onduleur", "maintenance", "ascenseur"],
        "typical_types": [
            "Fourniture, installation et mise en service de climatiseurs split et VRV",
            "Travaux d'installation électrique BT/MT, éclairage LED et mise à la terre",
            "Acquisition et maintenance de groupes électrogènes et onduleurs UPS",
            "Contrats annuels de maintenance multi-technique des bâtiments publics",
        ],
        "faqs": [
            {"q": "Quels coûts annexes faut-il vérifier dans un CPS climatisation ?", "a": "Vérifiez les longueurs de liaisons frigorifiques, goulottes, câblage électrique, perçages, évacuation condensats, levage, garantie et SAV sur site avant de figer un forfait."},
            {"q": "Quelle saisonnalité observe-t-on sur les marchés HVAC ?", "a": "Les consultations d'acquisition et d'entretien des systèmes de climatisation s'intensifient généralement avant et pendant la période estivale ainsi qu'en fin d'exercice budgétaire."},
            {"q": "Comment suivre les marchés récurrents de maintenance ?", "a": "Grâce au Radar Acheteurs de Mostachar, vous identifiez les entités qui renouvellent leurs contrats d'entretien chaque année."},
        ],
    },
    {
        "slug": "nettoyage-gardiennage",
        "signup_sector_id": "nettoyage_gardiennage",
        "icon": "🛡️",
        "icon_key": "shield",
        "name": "Nettoyage, Gardiennage & Sécurité",
        "short_label": "Nettoyage & Gardiennage",
        "h1": "Appels d'offres Nettoyage, Gardiennage & Sécurité au Maroc",
        "title": "Appels d'offres Nettoyage & Sécurité | Mostachar",
        "description": "Consultez les appels d'offres et marchés-cadres de nettoyage, gardiennage, sécurité privée et jardinage des entités publiques au Maroc.",
        "intro": "Le nettoyage, le gardiennage et l'entretien des espaces verts font l'objet de marchés publics annuels ou pluriannuels (marchés reconductibles) sur tout le Royaume, soumis à des exigences strictes en matière de conformité sociale et de prix.",
        "query_terms": ["nettoyage", "gardiennage", "sécurité", "hygiène", "jardinage", "espaces verts", "désinsectisation"],
        "typical_types": [
            "Prestations de nettoyage courant et vitrerie des locaux administratifs",
            "Gardiennage, surveillance humaine et sécurité incendie 24h/24",
            "Entretien des espaces verts, arrosage et aménagement paysager",
            "Travaux de désinsectisation, dératisation et désinfection (3D)",
        ],
        "faqs": [
            {"q": "Quelles pièces administratives sont critiques dans ce secteur ?", "a": "L'attestation CNSS à jour, la régularité fiscale, le respect du SMIG et des charges sociales dans le sous-détail des prix sont systématiquement vérifiés."},
            {"q": "Pourquoi l'analyse des prix attribués est-elle vitale en gardiennage ?", "a": "Les marges étant encadrées par les coûts salariaux et charges, connaître les offres historiques des concurrents évite à la fois de sur-tarifer et de tomber sous le seuil d'offre anormalement basse."},
            {"q": "S'agit-il souvent de marchés reconductibles ?", "a": "Oui, beaucoup de marchés de nettoyage et gardiennage sont conclus pour 1 an reconductible 2 à 3 fois, ce qui rend leur suivi annuel très rentable."},
        ],
    },
    {
        "slug": "medical-sante",
        "signup_sector_id": "medical_pharma",
        "icon": "🏥",
        "icon_key": "heart-pulse",
        "name": "Médical, Santé & Laboratoire",
        "short_label": "Médical & Santé",
        "h1": "Appels d'offres Matériel Médical, Santé & Laboratoire au Maroc",
        "title": "Appels d'offres Matériel Médical Maroc | Mostachar",
        "description": "Alertes appels d'offres matériel médical, dispositifs, réactifs de laboratoire et équipements hospitaliers (CHU, Ministère de la Santé).",
        "intro": "Les CHU, hôpitaux provinciaux, délégations de la Santé et laboratoires publics publient continuellement des appels d'offres et bons de commande pour les dispositifs médicaux, équipements biomédicaux, réactifs et consommables.",
        "query_terms": ["médical", "santé", "hospitalier", "laboratoire", "réactif", "médicament", "biomédical", "chirurgical"],
        "typical_types": [
            "Acquisition d'équipements biomédicaux, imagerie et diagnostic",
            "Fourniture de réactifs de laboratoire, kits d'analyse et consommables",
            "Dispositifs médicaux stériles et équipements de protection",
            "Maintenance des appareils biomédicaux et calibration",
        ],
        "buyers_profile": "CHU, centres hospitaliers provinciaux et régionaux, délégations du Ministère de la Santé, laboratoires publics et cliniques mutualistes — forte récurrence sur les réactifs, consommables et contrats de maintenance.",
        "pricing_tips": "L'allotissement est la norme dans la santé : ciblez les lots où vous détenez l'autorisation et le stock direct. Tenez compte de la chaîne du froid, des dates de péremption minimales exigées au CPS et des coûts de calibration/sav.",
        "required_docs": [
            "Certificats d'enregistrement / autorisations sanitaires (DMP) et marquage CE / ISO selon le dispositif.",
            "Catalogues originaux, notices techniques et parfois échantillons physiques déposés avant l'ouverture des plis.",
            "Engagement de disponibilité des pièces de rechange et garantie constructeur / service après-vente local.",
            "Socle permanent complet (DGI, CNSS, RC conforme à l'activité médicale, Barid eSign actif).",
        ],
        "faqs": [
            {"q": "Quels documents techniques sont souvent demandés ?", "a": "Les catalogues originaux, certificats CE/ISO, autorisations sanitaires / enregistrements DMP selon la nature du produit, et parfois des échantillons physiques."},
            {"q": "Les marchés hospitaliers sont-ils souvent allotis ?", "a": "Oui, l'allotissement est très courant dans la santé, permettant aux fournisseurs spécialisés de soumissionner sur des lots précis."},
            {"q": "Comment anticiper les besoins récurrents des CHU ?", "a": "Suivez les programmes prévisionnels et l'historique des achats de chaque hôpital ou délégation dans le Radar Acheteurs."},
        ],
    },
    {
        "slug": "etudes-conseil",
        "signup_sector_id": "etudes_conseil",
        "icon": "📊",
        "icon_key": "compass",
        "name": "Études, Conseil, Audit & Formation",
        "short_label": "Études & Conseil",
        "h1": "Appels d'offres Études, Conseil, Audit & Formation au Maroc",
        "title": "Appels d'offres Études & Conseil Maroc | Mostachar",
        "description": "Suivez les appels d'offres et bons de commande d'études techniques, conseil, audit, assistance à maîtrise d'ouvrage et formation au Maroc.",
        "intro": "Cabinets de conseil, bureaux d'études, auditeurs et organismes de formation trouvent sur marchespublics.gov.ma un flux continu de prestations intellectuelles, d'AMO et de renforcement de capacités.",
        "query_terms": ["étude", "conseil", "audit", "formation", "assistance", "ingénierie", "diagnostic", "stratégie"],
        "typical_types": [
            "Études stratégiques, organisationnelles, juridiques et financières",
            "Audit comptable, financier, organisationnel et évaluation de projets",
            "Assistance à maîtrise d'ouvrage (AMO) et maîtrise d'œuvre technique",
            "Actions de formation continue, coaching et renforcement de capacités",
        ],
        "faqs": [
            {"q": "Quel est le critère de sélection dominant sur les prestations d'études ?", "a": "L'évaluation combine souvent une note technique (méthodologie, références, CV de l'équipe clé) et une note financière selon la pondération fixée au règlement de consultation (RC)."},
            {"q": "Les prestations intellectuelles utilisent-elles aussi les bons de commande ?", "a": "Oui, pour les missions ponctuelles respectant le plafond réglementaire applicable aux prestations intellectuelles et la mise en concurrence électronique."},
            {"q": "Comment gagner du temps sur la lecture des termes de référence (TDR/CPS) ?", "a": "Mostachar extrait automatiquement les livrables clés, profils exigés, pénalités et pièces justificatives depuis les documents PDF du dossier."},
        ],
    },
    {
        "slug": "transport-logistique",
        "signup_sector_id": "transport_vehicules",
        "icon": "🚚",
        "icon_key": "truck",
        "name": "Transport, Véhicules & Logistique",
        "short_label": "Transport & Logistique",
        "h1": "Appels d'offres Transport, Location Véhicules & Logistique",
        "title": "Appels d'offres Transport & Véhicules | Mostachar",
        "description": "Alertes appels d'offres et bons de commande location de véhicules, transport de personnel, fret, carburant et entretien automobile au Maroc.",
        "intro": "Acquisition et location longue durée (LLD) de véhicules, transport de personnel ou d'élèves, manutention, déménagement administratif et maintenance automobile sont des besoins récurrents des entités publiques marocaines.",
        "query_terms": ["transport", "véhicule", "location", "voiture", "logistique", "carburant", "pneumatique", "ambulance"],
        "typical_types": [
            "Location longue durée (LLD) ou courte durée de véhicules avec ou sans chauffeur",
            "Acquisition de véhicules utilitaires, ambulances et engins de service",
            "Entretien, réparation, pièces de rechange et pneumatiques",
            "Transport logistique, déménagement de bureaux et affrètement",
        ],
        "faqs": [
            {"q": "Les contrats de location de véhicules sont-ils pluriannuels ?", "a": "Beaucoup de contrats LLD couvrent plusieurs années ou sont reconductibles, ce qui offre une bonne visibilité budgétaire."},
            {"q": "Quelles exigences techniques vérifier dans le CPS transport ?", "a": "Âge maximum des véhicules, kilométrage annuel, assurance tous risques, véhicule de remplacement, délai d'intervention et entretien inclus."},
            {"q": "Comment suivre les renouvellements de flotte publique ?", "a": "Le Radar Acheteurs identifie les entités publiques ayant déjà attribué des marchés véhicules afin d'anticiper les prochains lancements."},
        ],
    },
    {
        "slug": "communication-event",
        "signup_sector_id": "communication_event",
        "icon": "🎬",
        "icon_key": "megaphone",
        "name": "Communication, Impression & Événementiel",
        "short_label": "Comm & Événementiel",
        "h1": "Appels d'offres Communication, Impression & Événementiel",
        "title": "Appels d'offres Impression & Événementiel | Mostachar",
        "description": "Alertes appels d'offres et bons de commande impression, tirage, audiovisuel, sonorisation, stands et événementiel au Maroc.",
        "intro": "Les ministères, universités, agences publiques et collectivités territoriales lancent continuellement des bons de commande et appels d'offres en impression, reprographie, production audiovisuelle, sonorisation, éclairage et organisation d'événements.",
        "query_terms": ["impression", "imprimerie", "audiovisuel", "événement", "sonorisation", "photographie", "communication", "signalétique"],
        "typical_types": [
            "Prestations d'impression, tirage, reliure, affiches et supports institutionnels",
            "Organisation de conférences, séminaires, salons, stands et forums",
            "Production audiovisuelle, capsules vidéo, sonorisation, écrans LED et lumière",
            "Signalétique, badges, drapeaux, kakémonos et goodies événementiels",
        ],
        "faqs": [
            {"q": "Les marchés d'impression et d'événementiel passent-ils souvent en BDC ?", "a": "Oui, une grande partie des prestations d'impression, photographie, badges et petits événements sont lancées par bon de commande (Art. 91) avec des délais de réponse très courts."},
            {"q": "Quels éléments techniques faut-il vérifier dans le CPS impression/événementiel ?", "a": "Grammage papier, finitions, quantités exactes, délais de livraison sur site, montage/démontage et présence d'un technicien son/lumière."},
            {"q": "Comment estimer ses tarifs face aux agences concurrentes ?", "a": "Mostachar centralise les prix attribués historiques pour vous permettre de positionner vos prix unitaires avec précision."},
        ],
    },
    {
        "slug": "hotellerie-restauration",
        "signup_sector_id": "communication_event",
        "icon": "🍽️",
        "icon_key": "utensils",
        "name": "Hôtellerie, Restauration & Traiteur",
        "short_label": "Hôtellerie & Traiteur",
        "h1": "Bons de commande Hôtellerie, Restauration & Traiteur",
        "title": "Bons de commande Restauration & Hôtellerie | Mostachar",
        "description": "Suivez les bons de commande et appels d'offres restauration, traiteur, pauses-café, hébergement et réceptions publiques au Maroc.",
        "intro": "Les prestations d'hôtellerie, d'hébergement, de réception, de pauses-café et de restauration collective ou événementielle représentent l'un des plus forts volumes de bons de commande (Annexe 4) sur marchespublics.gov.ma.",
        "query_terms": ["restauration", "traiteur", "hôtellerie", "hébergement", "réception", "pause-café", "repas", "buffet"],
        "typical_types": [
            "Prestations de restauration, déjeuners, dîners et pauses-café pour séminaires",
            "Hébergement hôtelier et location de salles de réunion et conférences",
            "Services traiteur pour réceptions officielles et journées d'études",
            "Restauration collective pour internats, campus, centres et établissements",
        ],
        "faqs": [
            {"q": "Pourquoi les traiteurs et hôtels ont-ils intérêt à automatiser la veille BDC ?", "a": "Les avis d'achat en restauration et hébergement sont publiés tout au long de l'année avec des délais courts (souvent 48h). Une alerte ciblée par ville évite de manquer des prestations locales rentables."},
            {"q": "Quelles exigences sanitaires ou administratives sont courantes ?", "a": "Autorisation/agrément ONSSA selon la prestation, attestation CNSS et régularité fiscale à jour, ainsi que la capacité d'accueil et la proximité géographique."},
            {"q": "Puis-je filtrer uniquement ma ville (Rabat, Casablanca, Marrakech, Tanger) ?", "a": "Oui, Mostachar filtre les consultations par ville et région afin de ne recevoir que les réceptions et séminaires dans votre zone."},
        ],
    },
]

_SECTOR_BY_SLUG = {s["slug"]: s for s in SEO_SECTORS}


async def _get_sector_live_stats(sector: Dict[str, Any], session: AsyncSession) -> Dict[str, Any]:
    """Return cached anonymized count + up to 4 open sample tenders for a sector page."""
    slug = sector["slug"]
    now = time.monotonic()
    cached = _SECTOR_STATS_CACHE.get(slug)
    if cached and (now - cached[0]) < _CACHE_TTL_SECONDS:
        return cached[1]

    result: Dict[str, Any] = {"open_count": 0, "bdc_count": 0, "ao_count": 0, "samples": [], "latest_date": SITEMAP_LASTMOD}
    try:
        from src.models.tender import Tender

        conds = [Tender.title.ilike(f"%{t}%") for t in sector["query_terms"]]
        base_filter = Tender.status.in_(("active", "open")) & or_(*conds)

        count_q = select(
            Tender.source_type,
            func.count(Tender.portal_id),
            func.max(Tender.published_at),
        ).where(base_filter).group_by(Tender.source_type)
        rows = (await session.execute(count_q)).all()
        latest_pub = None
        for src_type, cnt, max_pub in rows:
            if src_type == "bdc":
                result["bdc_count"] = int(cnt or 0)
            elif src_type == "ao":
                result["ao_count"] = int(cnt or 0)
            if max_pub and (latest_pub is None or max_pub > latest_pub):
                latest_pub = max_pub
        result["open_count"] = result["bdc_count"] + result["ao_count"]
        if latest_pub:
            result["latest_date"] = latest_pub.strftime("%Y-%m-%d")

        sample_q = (
            select(
                Tender.source_type,
                Tender.title,
                Tender.normalized_city,
                Tender.execution_location,
                Tender.deadline_at,
            )
            .where(base_filter)
            .order_by(Tender.published_at.desc().nullslast())
            .limit(4)
        )
        for src_type, title, norm_city, loc, deadline_at in (await session.execute(sample_q)).all():
            clean_title = (title or "").strip()
            if len(clean_title) > 130:
                clean_title = clean_title[:127].rstrip() + "…"
            place = (norm_city or loc or "Maroc").strip()
            if len(place) > 60:
                place = place[:57].rstrip() + "…"
            result["samples"].append({
                "source_label": "Appel d'offres" if src_type == "ao" else "Bon de commande",
                "source_type": src_type or "bdc",
                "title": clean_title,
                "location": place,
                "deadline": deadline_at.strftime("%d/%m/%Y") if deadline_at else "À vérifier",
            })
        _SECTOR_STATS_CACHE[slug] = (now, result)
    except Exception as exc:
        logger.debug("SEO sector stats unavailable for %s: %s", slug, exc)
    return result


# ---------------------------------------------------------------------------
# Tier 4 — Décret 2-22-431 Pillar Guides (/guides & /guides/{slug})
# ---------------------------------------------------------------------------

SEO_GUIDES: List[Dict[str, Any]] = [
    {
        "slug": "decret-2-22-431-marches-publics",
        "title": "Décret 2-22-431 Marchés Publics Maroc : Guide Pratique",
        "description": "Résumé opérationnel du décret n° 2-22-431 relatif aux marchés publics au Maroc : seuils, bons de commande, TPME, dématérialisation et prix.",
        "h1": "Décret n° 2-22-431 relatif aux marchés publics au Maroc : guide pratique",
        "kicker": "Réglementation & Stratégie",
        "reading_time": "7 min",
        "updated_at": "2026-12-30",
        "lead": "Le décret n° 2-22-431 constitue le cadre de référence des marchés publics au Maroc. Il modernise les procédures d'achat, renforce la dématérialisation sur marchespublics.gov.ma et introduit des leviers concrets en faveur des TPME et de la transparence des prix.",
        "sections": [
            {
                "heading": "1. Généralisation de la dématérialisation sur le PMMP",
                "paragraphs": [
                    "Les consultations, le retrait des dossiers (DCE/CPS/RC), le dépôt électronique des plis ainsi que la publication des résultats passent par le Portail Marocain des Marchés Publics (marchespublics.gov.ma).",
                    "Les entreprises soumissionnaires doivent disposer d'une inscription active, d'un certificat de signature électronique valide et d'une organisation interne permettant de respecter strictement les dates et heures limites de dépôt.",
                ],
            },
            {
                "heading": "2. Bons de commande (Article 91) et transparence accrue",
                "paragraphs": [
                    "Le recours aux bons de commande obéit à des règles de mise en concurrence électronique préalable et à des plafonds annuels réglementaires par acheteur public.",
                    "Pour les PME, ces consultations représentent un volume quotidien élevé d'opportunités accessibles — à condition d'être alerté rapidement et d'envoyer un devis conforme avant la clôture.",
                ],
            },
            {
                "heading": "3. Soutien aux TPME, coopératives et préférence nationale",
                "paragraphs": [
                    "Le texte consacre des mesures incitatives pour les très petites, petites et moyennes entreprises (TPME), les coopératives, les auto-entrepreneurs et les entreprises nationales, notamment via l'allotissement et les parts réservées dans les programmes prévisionnels.",
                ],
            },
            {
                "heading": "4. Encadrement des prix et offre anormalement basse",
                "paragraphs": [
                    "Le mécanisme d'évaluation financière encadre à la fois les offres excessives et les offres anormalement basses afin de protéger la qualité d'exécution des marchés. Avant tout dépôt, il est recommandé de comparer votre chiffrage aux estimations et aux prix attribués précédents.",
                ],
            },
        ],
        "faqs": [
            {"q": "Le guide remplace-t-il le texte officiel du décret n° 2-22-431 ?", "a": "Non. Ce contenu est indicatif et ne constitue pas un avis juridique. Référez-vous toujours au Bulletin Officiel et au règlement de consultation (RC) de chaque marché."},
            {"q": "Où sont publiés officiellement les marchés soumis au décret ?", "a": "Sur le Portail Marocain des Marchés Publics officiel (marchespublics.gov.ma) géré par la Trésorerie Générale du Royaume (TGR)."},
        ],
        "cta_label": "Tester Mostachar gratuitement (30 jours)",
        "cta_href": "/inscription",
    },
    {
        "slug": "bons-de-commande-article-91",
        "title": "Bons de Commande Article 91 Maroc : Plafond & Délais",
        "description": "Guide complet des bons de commande (BDC) au Maroc (Article 91, Décret 2-22-431) : plafond 500 000 DH TTC, délai 48h, projet 2-26-435 (800 000 DH) et checklist devis.",
        "h1": "Bons de commande publics (Article 91) : plafond, procédure et projet de réforme 2-26-435",
        "kicker": "Bons de Commande (BDC)",
        "reading_time": "9 min",
        "updated_at": "2027-01-02",
        "lead": "Les bons de commande (BDC) représentent l'accès le plus rapide à la commande publique pour les PME, TPE et prestataires marocains. Encadrés par l'article 91 du décret n° 2-22-431 (et au cœur du projet de réforme n° 2-26-435), ils se jouent souvent en 48 heures : une veille ciblée et un chiffrage discipliné font toute la différence.",
        "sections": [
            {
                "heading": "1. Comment fonctionne le bon de commande public au Maroc (Article 91) ?",
                "paragraphs": [
                    "Le bon de commande est une procédure simplifiée de mise en concurrence électronique prévue par l'article 91 du décret n° 2-22-431 relatif aux marchés publics (entré en vigueur le 1er septembre 2023).",
                    "L'acheteur public publie un avis d'achat sur le Portail Marocain des Marchés Publics (marchespublics.gov.ma) en précisant la nature des prestations, les quantités, le lieu de livraison et la date limite de remise des devis. Les entreprises soumissionnent directement par voie électronique.",
                    "Dans la majorité des cas, l'attribution revient au concurrent présentant l'offre la moins-disante conforme aux spécifications exigées — sans passer par la lourdeur d'un appel d'offres ouvert classique.",
                ],
                "bullets": [
                    "Prestations éligibles : uniquement celles figurant sur la liste de l'annexe n° 4 du décret n° 2-22-431 (fournitures, services courants, petits travaux d'entretien, etc.).",
                    "Publication obligatoire sur marchespublics.gov.ma afin de garantir la transparence et la concurrence.",
                    "Absence habituelle de cautionnement provisoire (toujours vérifier les mentions particulières de chaque avis d'achat).",
                    "Exécution encadrée par un bon de commande notifié et une facture conforme soumise aux délais de paiement réglementaires.",
                ],
            },
            {
                "heading": "2. Plafond annuel de 500 000 DH TTC : comment se calcule-t-il ?",
                "paragraphs": [
                    "La règle en vigueur fixe un plafond annuel de 500 000 DH TTC par année budgétaire, par ordonnateur (ou sous-ordonnateur) et par nature de prestations de même espèce inscrites à l'annexe n° 4.",
                    "Deux erreurs fréquentes font perdre du temps ou créent des risques de rejet : confondre le montant HT et TTC (le plafond s'apprécie TTC), et croire que le plafond s'applique par ministère entier alors qu'il s'apprécie au niveau de chaque ordonnateur/sous-ordonnateur.",
                    "Exemple concret : une direction provinciale peut émettre plusieurs BDC dans l'année pour du matériel informatique tant que le cumul TTC pour cette même nature de prestation ne dépasse pas 500 000 DH TTC sur l'exercice. Au-delà, l'acheteur doit basculer vers un appel d'offres.",
                ],
                "callout": "Astuce terrain : avec le Radar Acheteurs de Mostachar, vous visualisez le cumul estimé par acheteur et par famille de prestations pour repérer les administrations encore actives sous le plafond — et anticiper celles qui devront lancer un appel d'offres.",
            },
            {
                "heading": "3. En vigueur (2-22-431) vs. Avant-projet de réforme (2-26-435)",
                "paragraphs": [
                    "Un avant-projet de décret modificatif (projet n° 2-26-435) a été soumis à la consultation publique via le Secrétariat général du gouvernement (SGG) afin d'ajuster plusieurs paramètres du décret n° 2-22-431.",
                    "Attention : tant que ce texte n'est pas officiellement adopté et publié au Bulletin Officiel, ce sont exclusivement les règles actuelles du décret n° 2-22-431 (500 000 DH TTC et délai minimal de 48h) qui s'appliquent.",
                ],
                "table": {
                    "headers": ["Critère", "En vigueur (Décret n° 2-22-431)", "Avant-projet n° 2-26-435 (à l'étude)"],
                    "rows": [
                        ["Plafond annuel BDC", "500 000 DH TTC / an / ordonnateur", "Proposition : 800 000 DH TTC / an"],
                        ["Délai minimal de publicité", "48 heures sur le portail officiel", "Proposition : 5 jours d'avis préalable"],
                        ["Statut juridique", "Texte pleinement applicable", "Avant-projet non encore publié au B.O."],
                        ["Préférence locale / rabais", "Dispositions Art. 44 & préférence nationale actuelles", "Pistes d'ajustement des seuils de rabais (~15 %) et préférence locale"],
                    ],
                },
            },
            {
                "heading": "4. Délai de 48 heures : pourquoi la rapidité décide du gagnant",
                "paragraphs": [
                    "Un avis d'achat BDC peut rester en ligne seulement 48 heures. Les entreprises qui consultent manuellement le portail une fois par semaine ratent l'essentiel des consultations publiées en milieu de semaine.",
                    "La meilleure méthode consiste à recevoir des alertes filtrées dès la publication (par secteur, ville et nature de prestation), puis à vérifier immédiatement la disponibilité stock et le prix fournisseur avant de déposer un devis réaliste.",
                ],
            },
            {
                "heading": "5. Checklist chiffrage & erreurs fatales avant d'envoyer un devis BDC",
                "paragraphs": [
                    "Même sur un petit bon de commande, un oubli de coût annexe ou une erreur de TVA peut transformer un marché gagné en perte nette. Avant toute soumission électronique, contrôlez systématiquement :",
                ],
                "bullets": [
                    "Conformité technique exacte : marques, dimensions, références équivalentes ou normes exigées dans la désignation de chaque ligne.",
                    "Clarté HT / TVA / TTC : vérifiez le taux de TVA applicable (souvent 20 %, parfois exonéré ou réduit selon la prestation) et l'absence d'erreur de multiplication quantité × PU.",
                    "Coûts logistiques cachés : transport, manutention, déchargement, installation, mise en service, formation et garantie sur site.",
                    "Validité de l'offre & délai de livraison : confirmez que votre fournisseur garantit le stock dans le délai demandé par l'acheteur.",
                    "Régularité administrative : attestations fiscales (DGI), CNSS et registre de commerce à jour pour éviter un blocage au moment de la liquidation.",
                ],
            },
            {
                "heading": "6. Comment gagner plus de BDC sans casser ses marges ?",
                "paragraphs": [
                    "Répondre au prix le plus bas à l'aveugle est le piège numéro 1 des BDC. Comparez toujours votre devis aux prix historiquement attribués sur des objets similaires et aux habitudes de chaque acheteur public.",
                    "Vérifiez aussi la ponctualité de paiement et le nombre moyen de soumissionnaires sur la même catégorie : un BDC moins disputé à marge saine vaut mieux qu'une guerre de prix à 3 % de marge brute.",
                ],
            },
        ],
        "faqs": [
            {"q": "Quel est le plafond annuel des bons de commande au Maroc aujourd'hui ?", "a": "En vertu de l'article 91 du décret n° 2-22-431 actuellement en vigueur, le plafond est de 500 000 DH TTC par année budgétaire, par ordonnateur/sous-ordonnateur et par nature de prestation de l'annexe n° 4."},
            {"q": "Le plafond des BDC est-il déjà passé à 800 000 DH TTC ?", "a": "Non. Le passage à 800 000 DH TTC (avec publicité de 5 jours) figure dans l'avant-projet de décret n° 2-26-435 en cours de discussion. Il ne s'appliquera que s'il est officiellement adopté et publié au Bulletin Officiel."},
            {"q": "Combien de temps ai-je pour répondre à un bon de commande ?", "a": "Le délai minimal de publicité est de 48 heures selon la réglementation actuelle. Une alerte quotidienne ciblée évite de découvrir la consultation après sa clôture."},
            {"q": "Faut-il une caution provisoire pour répondre à un BDC ?", "a": "En règle générale, non : les bons de commande suivent une procédure simplifiée sans cautionnement provisoire. Lisez toutefois chaque avis d'achat attentivement."},
            {"q": "Ces explications constituent-elles un avis juridique ?", "a": "Non — ce guide est strictement indicatif et ne constitue pas un avis juridique. Vérifiez toujours les textes officiels et les conditions de chaque avis sur marchespublics.gov.ma."},
        ],
        "cta_label": "Recevoir les alertes BDC & suivre le plafond Art. 91",
        "cta_href": "/inscription",
    },
    {
        "slug": "comment-repondre-appel-offres-maroc",
        "title": "Comment Répondre à un Appel d'Offres au Maroc | Guide",
        "description": "Étapes concrètes pour répondre à un appel d'offres public au Maroc : retrait du DCE, lecture du RC/CPS, chiffrage BPDE et dépôt électronique.",
        "h1": "Comment répondre à un appel d'offres public au Maroc : étapes clés",
        "kicker": "Méthode & Préparation",
        "reading_time": "8 min",
        "updated_at": "2026-12-30",
        "lead": "Réussir un appel d'offres ouvert sur marchespublics.gov.ma ne dépend pas seulement du prix le plus bas : la rigueur administrative, la compréhension du CPS et la maîtrise du chiffrage font toute la différence.",
        "sections": [
            {
                "heading": "1. Filtrer les opportunités à fort potentiel (Go / No-Go)",
                "paragraphs": [
                    "Avant d'investir du temps dans la lecture d'un dossier, qualifiez la consultation : adéquation métier, zone géographique, capacité financière, délai d'exécution, concurrence habituelle et références exigées.",
                ],
            },
            {
                "heading": "2. Lire le RC et le CPS sans manquer les clauses éliminatoires",
                "paragraphs": [
                    "Le Règlement de Consultation (RC) précise les pièces obligatoires, les critères d'évaluation et les causes d'élimination. Le CPS détaille les spécifications techniques, les livrables, les pénalités de retard et les modalités de paiement.",
                ],
            },
            {
                "heading": "3. Bâtir le chiffrage BPDE et anticiper les coûts cachés",
                "paragraphs": [
                    "Rassemblez vos devis fournisseurs, intégrez le transport, la pose, la garantie, les charges sociales et votre marge cible. Comparez chaque prix unitaire aux prix attribués du marché marocain.",
                ],
            },
            {
                "heading": "4. Contrôler, signer électroniquement et déposer avant la deadline",
                "paragraphs": [
                    "Préparez un dossier administratif réutilisable (attestations fiscale, CNSS, RC, modèle J, statuts) et anticipez le dépôt électronique au moins 24 heures avant la clôture pour éviter tout blocage technique.",
                ],
            },
        ],
        "faqs": [
            {"q": "Mostachar dépose-t-il l'offre à ma place ?", "a": "Non, le dépôt réglementaire s'effectue toujours par votre entreprise sur le portail officiel marchespublics.gov.ma. Mostachar accélère le tri, la lecture CPS, le chiffrage et la vérification des pièces."},
            {"q": "Ce guide est-il officiel ?", "a": "Indicatif — ne constitue pas un avis juridique. Fiez-vous toujours au RC et au CPS de chaque consultation."},
        ],
        "cta_label": "Préparer mon prochain dossier avec Mostachar",
        "cta_href": "/inscription",
    },
    {
        "slug": "offre-anormalement-basse-article-44",
        "title": "Offre Anormalement Basse (Article 44) Maroc : Calcul",
        "description": "Comprendre l'offre anormalement basse selon l'article 44 du décret 2-22-431 au Maroc : seuil indicatif, risques de rejet et sous-détail des prix.",
        "h1": "Offre anormalement basse (Article 44) : comment sécuriser votre chiffrage",
        "kicker": "Prix & Chiffrage BPDE",
        "reading_time": "6 min",
        "updated_at": "2026-12-30",
        "lead": "Proposer un prix trop agressif peut conduire au rejet de votre offre ou à un marché déficitaire. Bien comprendre les repères d'offre anormalement basse protège à la fois votre recevabilité et votre rentabilité.",
        "sections": [
            {
                "heading": "1. Pourquoi les commissions contrôlent les offres très basses",
                "paragraphs": [
                    "Une offre nettement inférieure à l'estimation de l'acheteur public fait peser un risque sur la qualité, les délais ou la conformité sociale d'exécution. La commission peut demander des justifications détaillées avant d'écarter ou d'admettre l'offre.",
                ],
            },
            {
                "heading": "2. Préparer un sous-détail de prix crédible",
                "paragraphs": [
                    "Lorsque votre offre bénéficie d'un avantage réel (stock, productivité, partenariat fabricant, proximité géographique), documentez chaque composante : achat matière/équipement, main-d'œuvre, logistique, frais généraux et marge.",
                ],
            },
            {
                "heading": "3. Ancrer vos prix unitaires sur les attributions réelles",
                "paragraphs": [
                    "Comparer chaque ligne de votre bordereau de prix (BPDE) aux médianes et fourchettes attribuées sur des consultations similaires au Maroc limite les erreurs de chiffrage à la hausse comme à la baisse.",
                ],
            },
        ],
        "faqs": [
            {"q": "Quels sont les seuils indicatifs d'offre anormalement basse au Maroc ?", "a": "Dans le cadre du décret n° 2-22-431, une offre est généralement considérée comme anormalement basse au-delà de -20 % sous l'estimation pour les travaux et -25 % pour les fournitures et services (hors études). Indicatif — ne constitue pas un avis juridique."},
            {"q": "Que risque une offre située sous le seuil global d'anormalité ?", "a": "Selon la réglementation applicable et le règlement de consultation (RC), une offre globale anormalement basse ou excessive (+20 %) peut être écartée par la commission d'appel d'offres."},
            {"q": "Le calcul affiché dans Mostachar garantit-il la validation par la commission ?", "a": "Non. Indicatif — ne constitue pas un avis juridique. La décision d'appréciation relève exclusivement de la commission d'appel d'offres conformément aux textes en vigueur."},
        ],
        "cta_label": "Simuler mes prix BPDE gratuitement",
        "cta_href": "/inscription",
    },
    {
        "slug": "dossier-administratif-technique-pieces",
        "title": "Pièces Dossier Administratif Marché Public | Mostachar",
        "description": "Checklist complète des pièces du dossier administratif et technique au Maroc : CNSS, DGI, Modèle J, déclaration sur l'honneur, Barid eSign et caution provisoire.",
        "h1": "Dossier administratif et technique d'un marché public au Maroc : pièces et checklist gratuite",
        "kicker": "Conformité & Coffre Documentaire",
        "reading_time": "9 min",
        "updated_at": "2027-01-02",
        "lead": "Chaque semaine au Maroc, des offres techniquement solides et bien chiffrées sont éliminées pour une attestation expirée, un certificat mal signé ou une pièce absente du dossier. Préparer et surveiller les échéances de vos documents en permanence sécurise chaque soumission BDC ou Appel d'Offres.",
        "sections": [
            {
                "heading": "1. Différence entre dossier BDC et dossier Appel d'Offres (AO)",
                "paragraphs": [
                    "Les pièces demandées varient fortement selon la procédure et le règlement de consultation (RC). Utilisez le tableau ci-dessous comme repère indicatif avant de vérifier systématiquement les exigences exactes du marché visé.",
                ],
                "table": {
                    "headers": ["Pièce / Exigence", "Bon de Commande (BDC)", "Appel d'Offres (AO)"],
                    "rows": [
                        ["Déclaration sur l'honneur", "Selon avis d'achat", "Obligatoire au dépôt"],
                        ["Attestation fiscale (DGI)", "Recommandée / exigée à la commande", "Obligatoire (< 1 an, vérifier validité)"],
                        ["Attestation CNSS", "Recommandée / exigée à la commande", "Obligatoire (< 1 an, vérifier validité)"],
                        ["Extrait RC (Modèle J / 7)", "Souvent demandé à la notification", "Obligatoire selon RC"],
                        ["Cautionnement provisoire", "En général non requis", "Obligatoire si prévu au RC"],
                        ["Dossier technique (réf., CV, qualif.)", "Simplifié ou fiches techniques", "Fréquemment exigé (note éliminatoire)"],
                        ["Signature électronique (Barid eSign)", "Dépôt électronique portail", "Indispensable pour signer les enveloppes"],
                    ],
                },
            },
            {
                "heading": "2. Le socle permanent (à garder valide toute l'année)",
                "paragraphs": [
                    "Ces documents reviennent sur la quasi-totalité des marchés publics marocains. Les stocker dans un coffre centralisé avec alertes d'expiration évite la course de dernière minute la veille d'une clôture.",
                ],
                "bullets": [
                    "Attestation de régularité fiscale (DGI) en cours de validité — renouvellement anticipé via SIMPL.",
                    "Attestation de situation régulière envers la CNSS — vérifier l'absence de cotisations impayées avant toute échéance.",
                    "Extrait du Registre de Commerce (Modèle J / Modèle 7) daté récemment et cohérent avec votre objet social.",
                    "Statuts mis à jour, PV de nomination et pouvoirs conférés au signataire si le déposant n'est pas le gérant statutaire.",
                    "Certificat de signature électronique Barid eSign actif (attention aux dates d'expiration du token / clé).",
                    "Attestation de RIB bancaire cachetée pour la notification et le paiement TGR.",
                ],
            },
            {
                "heading": "3. Pièces spécifiques à préparer pour chaque consultation",
                "paragraphs": [
                    "En plus de votre socle permanent, chaque consultation impose des documents propres à l'objet du marché, au secteur et au montant estimé :",
                ],
                "bullets": [
                    "Cautionnement provisoire ou attestation de caution personnelle et solidaire (montant exact et bénéficiaire conformes au RC).",
                    "Règlement de consultation (RC) et Cahier des Prescriptions Spéciales (CPS) téléchargés, vérifiés et signés électroniquement.",
                    "Acte d'engagement rempli sans rature ni incohérence entre prix en chiffres et prix en lettres.",
                    "Bordereau des Prix – Détail Estimatif (BPDE) parfaitement aligné avec le nombre de lignes et les unités du DCE.",
                    "Dossier technique : attestations de bonne exécution / références similaires, certificats de qualification et classification (BTP), autorisations sectorielles (ONSSA, santé/AMM, etc.), CV et diplômes clés.",
                    "Échantillons, prospectus ou fiches techniques détaillées si exigés avant la séance d'ouverture des plis.",
                ],
            },
            {
                "heading": "4. Les 5 motifs de rejet administratif les plus fréquents",
                "paragraphs": [
                    "Dans la pratique, l'essentiel des rejets évitables provient d'erreurs de dernière minute plutôt que du prix :",
                ],
                "bullets": [
                    "Attestation CNSS ou fiscale expirée de quelques jours seulement à la date d'ouverture des plis.",
                    "Montant ou libellé erroné sur la caution provisoire (erreur de référence d'appel d'offres ou de lot).",
                    "Certificat Barid eSign expiré ou non reconnu sur le poste de dépôt le jour J.",
                    "Oubli d'une pièce sectorielle exigée dans le RC (qualification, agrément, attestation de visite des lieux).",
                    "Écart entre le total du BPDE, l'acte d'engagement et le montant saisi sur le portail.",
                ],
                "callout": "Comment Mostachar élimine ce risque : son Coffre Documents centralise vos attestations (CNSS, DGI, Modèle 9/J, Barid eSign, agréments), vous alerte avant chaque expiration et vérifie automatiquement les pièces manquantes pour chaque dossier.",
            },
        ],
        "checklist": {
            "title": "Checklist gratuite : Documents pour un marché public au Maroc",
            "subtitle": "Cochez chaque pièce avant votre dépôt sur marchespublics.gov.ma — cliquez sur « Imprimer / PDF » pour la garder sous la main.",
            "groups": [
                {
                    "label": "A. Dossier administratif (socle permanent)",
                    "items": [
                        {"name": "Déclaration sur l'honneur", "note": "Modèle conforme au RC, daté et signé"},
                        {"name": "Attestation de régularité fiscale (DGI)", "note": "En cours de validité"},
                        {"name": "Attestation CNSS", "note": "En cours de validité"},
                        {"name": "Extrait RC (Modèle J / 7)", "note": "Activité conforme à l'objet du marché"},
                        {"name": "Pouvoirs / Statuts", "note": "Si le signataire agit par délégation"},
                        {"name": "Cautionnement provisoire", "note": "Obligatoire pour AO si prévu au RC"},
                    ],
                },
                {
                    "label": "B. Dossier technique & sectoriel",
                    "items": [
                        {"name": "Attestations de références similaires", "note": "Signées par les maîtres d'ouvrage"},
                        {"name": "Qualification / agrément sectoriel", "note": "BTP, ONSSA, IT, médical selon RC"},
                        {"name": "Fiches techniques / catalogues", "note": "Conformes aux exigences du CPS"},
                        {"name": "Attestation de visite des lieux", "note": "Uniquement si visite obligatoire"},
                    ],
                },
                {
                    "label": "C. Offre financière & dépôt électronique",
                    "items": [
                        {"name": "Acte d'engagement", "note": "Total TTC cohérent en chiffres et en lettres"},
                        {"name": "BPDE complet", "note": "Toutes lignes chiffrées, unités vérifiées"},
                        {"name": "Signature électronique Barid eSign", "note": "Clé valide testée avant J-1"},
                        {"name": "Vérification finale de la taille des ZIP", "note": "Dépôt réalisé au moins 3h avant clôture"},
                    ],
                },
            ],
        },
        "faqs": [
            {"q": "Quelles attestations expirent le plus souvent avant un dépôt ?", "a": "L'attestation de régularité fiscale (DGI), l'attestation CNSS, le certificat Barid eSign et le modèle J du registre de commerce sont les pièces qui bloquent le plus souvent un dépôt urgent."},
            {"q": "Faut-il déposer un cautionnement provisoire pour un bon de commande ?", "a": "En général, les bons de commande suivent une procédure allégée sans cautionnement provisoire, mais vérifiez toujours les exigences précises mentionnées dans l'avis d'achat."},
            {"q": "Puis-je réutiliser les mêmes pièces administratives pour plusieurs appels d'offres ?", "a": "Oui pour les pièces permanentes tant qu'elles sont valides (CNSS, DGI, RC, statuts). En revanche, la déclaration sur l'honneur, la caution provisoire, l'acte d'engagement et le BPDE doivent être préparés pour chaque marché."},
            {"q": "Quand faut-il tester sa signature électronique Barid eSign ?", "a": "Au minimum 48 heures avant la date limite de dépôt afin de pouvoir résoudre un problème de pilote, de navigateur ou de renouvellement de certificat sans manquer la clôture."},
            {"q": "Cette checklist remplace-t-elle le règlement de consultation (RC) ?", "a": "Jamais. Indicatif — ne constitue pas un avis juridique. Seul le RC de la consultation définit les pièces exactes exigées à peine de rejet."},
        ],
        "cta_label": "Centraliser mon coffre documentaire & alertes d'expiration",
        "cta_href": "/inscription",
    },
    {
        "slug": "marchespublics-gov-ma-mode-emploi",
        "title": "marchespublics.gov.ma : Guide Entreprises & Alertes",
        "description": "Bien utiliser le Portail Marocain des Marchés Publics (marchespublics.gov.ma) : recherche, retrait DCE, signature électronique et veille efficace.",
        "h1": "Guide pratique de marchespublics.gov.ma pour les entreprises au Maroc",
        "kicker": "Portail Officiel (PMMP)",
        "reading_time": "5 min",
        "updated_at": "2026-12-30",
        "lead": "Le Portail Marocain des Marchés Publics (marchespublics.gov.ma) géré par la TGR est la source officielle obligatoire. Voici comment l'utiliser efficacement — et gagner des heures chaque semaine.",
        "sections": [
            {
                "heading": "1. Préparer son accès fournisseur",
                "paragraphs": [
                    "Créez le compte de votre entreprise avec votre ICE, vérifiez le bon fonctionnement de votre certificat de signature électronique et testez votre poste avant toute échéance importante.",
                ],
            },
            {
                "heading": "2. Ce qui prend le plus de temps en veille manuelle",
                "paragraphs": [
                    "Parcourir manuellement des centaines d'avis quotidiens (AO et BDC), ouvrir chaque PDF de CPS/RC pour vérifier l'éligibilité, et compiler les PV d'attribution des concurrents consomme rapidement plusieurs heures par semaine.",
                ],
            },
            {
                "heading": "3. Compléter le portail officiel avec une veille intelligente",
                "paragraphs": [
                    "Mostachar ne remplace pas le dépôt officiel sur marchespublics.gov.ma : il trie les opportunités par secteur, synthétise les documents clés, met en perspective les prix attribués et prépare votre dossier avant le dépôt final.",
                ],
            },
        ],
        "faqs": [
            {"q": "Qu'est-ce qui est nécessaire pour déposer un pli électronique sur marchespublics.gov.ma ?", "a": "Un compte fournisseur validé avec votre ICE ainsi qu'un certificat de signature électronique délivré par un prestataire agréé au Maroc (ex. Barid e-Sign)."},
            {"q": "Peut-on consulter les procès-verbaux (PV) d'attribution sur le portail ?", "a": "Oui, le PMMP publie les extraits de PV et résultats d'attribution. Mostachar agrège ces données publiques pour faciliter votre veille prix et concurrents."},
            {"q": "Mostachar est-il un site gouvernemental ?", "a": "Non. Mostachar est une plateforme SaaS privée éditée par NexenFlow qui exploite les données publiques du portail officiel pour faciliter la veille et la préparation des entreprises."},
        ],
        "cta_label": "Essayer la veille automatisée gratuitement",
        "cta_href": "/inscription",
    },
]

_GUIDE_BY_SLUG = {g["slug"]: g for g in SEO_GUIDES}


# ---------------------------------------------------------------------------
# Phase 2 — Real SSR Arabic SEO Pages (/ar/*)
# ---------------------------------------------------------------------------

AR_PAGES: Dict[str, Dict[str, Any]] = {
    "": {
        "fr_path": "/",
        "ar_path": "/ar/",
        "title": "مستشار الصفقات العمومية — طلبات العروض وسندات الطلب بالمغرب",
        "description": "منصة Mostachar لتتبع الصفقات العمومية وسندات الطلب بالمغرب مع تنبيهات يومية، نتائج الصفقات، الأسعار الممنوحة وتحليل المنافسين.",
        "h1": "مستشار الصفقات العمومية بالمغرب: طلبات العروض وسندات الطلب باستهداف أدق",
        "lead": "تساعدك منصة Mostachar (مستشار الصفقات العمومية، من تطوير NexenFlow) على تتبع طلبات العروض المفتوحة وسندات الطلب المنشورة يومياً على البوابة المغربية للصفقات العمومية (marchespublics.gov.ma)، والاطلاع على تاريخ الأسعار الممنوحة والمنافسين وتحضير ملفات المشاركة بسرعة ودقة في جميع جهات المملكة.",
        "primary_cta": "جرب المنصة مجاناً لمدة 30 يوماً",
        "primary_href": "/ar/inscription",
        "secondary_cta": "اكتشف المميزات والباقات",
        "secondary_href": "/ar/decouvrir",
        "features": [
            {"title": "تنبيهات يومية موجهة حسب القطاع والجهة", "body": "استقبل يومياً طلبات العروض وسندات الطلب (ذات الآجال القصيرة التي قد لا تتعدى 48 ساعة) المطابقة لنشاط مقاولتك وجهتك في المغرب دون إضاعة ساعات في البحث اليدوي."},
            {"title": "الأسعار الممنوحة ورادار المشترين والمنافسين", "body": "استفد من قاعدة بيانات تضم مئات الآلاف من نتائج الصفقات الممنوحة وآلاف المشترين العموميين لمقارنة أثمانك الوحدوية (BPDE) وتفادي العرض المنخفض بصفة غير عادية."},
            {"title": "قراءة دفتر التحملات وإعداد الملف الإداري", "body": "استخرج المتطلبات التقنية الأساسية والوثائق المطلوبة والضمانات ومواعيد انتهاء صلاحية شواهدك (الضرائب، CNSS، السجل التجاري) قبل إيداع العرض على البوابة الرسمية."},
        ],
        "faqs": [
            {"q": "ما الفرق بين Mostachar وبوابة marchespublics.gov.ma الرسمية؟", "a": "بوابة marchespublics.gov.ma هي المنصة الحكومية الرسمية للخزينة العامة للمملكة حيث يتم الإيداع القانوني للعروض. أما Mostachar فهي منصة ذكية خاصة تساعد المقاولات على فرز الفرص، تحليل الأسعار الممنوحة والمنافسين، وقراءة دفتر التحملات بسرعة."},
            {"q": "هل تشمل المنصة سندات الطلب وطلبات العروض معاً؟", "a": "نعم، تغطي المنصة طلبات العروض المفتوحة وسندات الطلب وفق إطار المرسوم رقم 2-22-431 (معلومات استرشادية ولا تُعد استشارة قانونية)."},
            {"q": "هل يمكنني تجربة المنصة مجاناً قبل الاشتراك؟", "a": "نعم، تتوفر فترة تجريبية مجانية كاملة لمدة 30 يوماً دون بطاقة بنكية ودون أي تجديد تلقائي مدفوع."},
            {"q": "هل بيانات التسعير وعروض الأثمان سرية؟", "a": "نعم، لكل مقاولة مساحة عمل معزولة بالكامل ولا يمكن لأي مستخدم خارج شركتك الاطلاع على تكاليفك أو هوامش ربحك."},
        ],
    },
    "decouvrir": {
        "fr_path": "/decouvrir",
        "ar_path": "/ar/decouvrir",
        "title": "مميزات مستشار الصفقات العمومية | تنبيهات ونتائج الصفقات بالمغرب",
        "description": "اكتشف كيف تبسّط Mostachar تتبع الصفقات العمومية وسندات الطلب بالمغرب: تنبيهات، أسعار ممنوحة، رادار المشترين وتجهيز الملفات.",
        "h1": "اعثر على الصفقات العمومية التي تناسب شركتك فعلاً في المغرب",
        "lead": "من رصد الفرصة في البوابة المغربية للصفقات العمومية إلى تحليل دفتر الشروط الخاصة (CPS) ومقارنة أثمان المنافسين وتحضير الملف الإداري — منصة واحدة متكاملة للمقاولات الصغرى والمتوسطة والمكاتب والفرق التجارية.",
        "primary_cta": "ابدأ التجربة المجانية (30 يوماً)",
        "primary_href": "/ar/inscription",
        "secondary_cta": "طلب عرض توضيحي مباشر",
        "secondary_href": "/ar/contact",
        "features": [
            {"title": "رصد يومي ذكي لطلبات العروض وسندات الطلب", "body": "تصنيف وتقييم آلي للفرص حسب كلماتك المفتاحية وقطاعاتك (التكنولوجيا، الأشغال والبناء، التكييف والكهرباء، التجهيزات المكتبية، النظافة والحراسة، الطب، الدراسات، النقل) في جميع جهات المغرب الاثنتي عشرة."},
            {"title": "رادار المشترين والمنافسين والأسعار الممنوحة", "body": "تتبع وتيرة الشراء لدى الإدارات والوزارات والمؤسسات العمومية والجماعات الترابية، وراجع محاضر فتح الأظرفة ونتائج إسناد الصفقات لتحديد تسعير تنافسي ومربح."},
            {"title": "خزنة الوثائق الإدارية ومتابعة الصلاحية", "body": "نظم شواهد الوضعية الجبائية والضمان الاجتماعي (CNSS) ونموذج J والملف التقني مع تنبيهات استباقية قبل انتهاء الصلاحية لتفادي أي إقصاء شكلي."},
        ],
        "faqs": [
            {"q": "ماذا يحدث بعد انتهاء 30 يوماً من التجربة المجانية؟", "a": "لا يوجد أي خصم تلقائي. يمكنك اختيار الخطة التي تناسب حجم فريقك أو البقاء على العرض الأساسي المجاني مع الاحتفاظ بجميع ملفاتك."},
            {"q": "هل بيانات التسعير والهوامش خاصة بشركتي فقط؟", "a": "نعم، لكل شركة مساحة معزولة بالكامل ولا تطلع أي شركة أخرى على تكاليفك أو عروضك أو وثائقك القانونية."},
            {"q": "هل تغطي المنصة جميع جهات المغرب؟", "a": "نعم، تشمل التغطية الرباط-سلا-القنيطرة، الدار البيضاء-سطات، مراكش-آسفي، طنجة-تطوان-الحسيمة، فاس-مكناس، سوس-ماسة، الشرق وباقي جهات المملكة."},
        ],
    },
    "contact": {
        "fr_path": "/contact",
        "ar_path": "/ar/contact",
        "title": "تواصل معنا وعرض توضيحي — مستشار الصفقات العمومية",
        "description": "اطلب عرضاً توضيحياً مجانياً أو عرض أسعار مخصصاً لشركتك لتتبع طلبات العروض وسندات الطلب وتحليل المنافسين بالمغرب.",
        "h1": "لنتحدث عن احتياجات مقاولتك في الصفقات العمومية بالمغرب",
        "lead": "فريق Mostachar (مستشار الصفقات العمومية — NexenFlow) متاح لتقديم عرض عملي مباشر على فرص حقيقية من قطاع نشاطك، ومواكبة فريقك التجاري في إعداد التنبيهات، قراءة دفاتر التحملات، ومراقبة الأسعار الممنوحة والمنافسين.",
        "primary_cta": "الانتقال إلى استمارة التواصل",
        "primary_href": "/contact",
        "secondary_cta": "إنشاء حساب مجاني (30 يوماً)",
        "secondary_href": "/ar/inscription",
        "features": [
            {"title": "عرض مباشر (عن بُعد أو حضوري)", "body": "نستعرض معك طلبات عروض وسندات طلب مفتوحة حالياً في قطاع نشاطك مع أمثلة من نتائج الصفقات الممنوحة سابقاً في السوق المغربية."},
            {"title": "باقات مخصصة للمقاولات والفرق", "body": "عروض مرنة للمقاولات الصغرى والمتوسطة والشركات متعددة المستخدمين مع تحديد واضح للأدوار والصلاحيات داخل مساحة العمل."},
            {"title": "دعم ومواكبة محلية بالمغرب", "body": "تواصل مباشر باللغتين العربية والفرنسية عبر البريد الإلكتروني contact@mostachar.ma أو عبر استمارة التواصل التجارية."},
        ],
        "faqs": [
            {"q": "كم يستغرق الرد على طلب العرض التوضيحي؟", "a": "يتواصل معك فريقنا عادةً خلال يوم عمل واحد لبرمجة جلسة عملية مدتها 20 إلى 30 دقيقة مخصصة لقطاع شركتك."},
            {"q": "هل يمكن تجربة المنصة أولاً قبل حجز موعد؟", "a": "بالتأكيد، يمكنك فتح حساب تجريبي مجاني لمدة 30 يوماً مباشرة بدون بطاقة بنكية واختبار التنبيهات وتحليل الصفقات فوراً."},
            {"q": "هل تقدمون دعماً باللغتين العربية والفرنسية؟", "a": "نعم، فريق Mostachar يواكب المقاولات المغربية باللغتين العربية والفرنسية عبر contact@mostachar.ma."},
        ],
    },
    "inscription": {
        "fr_path": "/inscription",
        "ar_path": "/ar/inscription",
        "title": "تسجيل مجاني 30 يوماً — مستشار الصفقات العمومية بالمغرب",
        "description": "أنشئ حسابك مجاناً في Mostachar لمدة 30 يوماً دون بطاقة بنكية واستقبل طلبات العروض وسندات الطلب الخاصة بقطاعك بالمغرب.",
        "h1": "أنشئ مساحة عملك في مستشار الصفقات العمومية مجاناً",
        "lead": "في دقيقتين فقط، حدد قطاع نشاط مقاولتك وجهات العمل المفضلة لديك وابدأ في تلقي تنبيهات طلبات العروض المفتوحة وسندات الطلب من marchespublics.gov.ma مع تحليلات الأسعار الممنوحة والمشترين العموميين — مجاناً لمدة 30 يوماً دون بطاقة بنكية.",
        "primary_cta": "إتمام التسجيل المجاني الآن",
        "primary_href": "/ar/inscription#signup-form",
        "secondary_cta": "طلب عرض توضيحي أولاً",
        "secondary_href": "/ar/contact",
        "features": [
            {"title": "تجربة كاملة بدون بطاقة بنكية", "body": "استفد من 30 يوماً من الولوج الكامل لاكتشاف قيمة المنصة على صفقات حقيقية دون أي التزام أو اقتطاع تلقائي."},
            {"title": "تخصيص فوري حسب القطاع والجهة", "body": "اختر من بين القطاعات الجاهزة (المعلوميات، الأشغال والبناء، التكييف والكهرباء، التجهيزات المكتبية، النظافة والحراسة، الطب، الدراسات، النقل) وعدّل كلماتك المفتاحية في أي وقت."},
            {"title": "حماية كاملة لبيانات مقاولتك", "body": "مساحة مستقلة ومشفرة لحفظ ملفاتك الإدارية، تقديرات الأثمان، وعروض الموردين بسرية تامة."},
        ],
        "faqs": [
            {"q": "هل أحتاج إلى بطاقة بنكية لبدء التجربة المجانية؟", "a": "لا، التسجيل مجاني بالكامل لمدة 30 يوماً ولا يتطلب أي وسيلة دفع."},
            {"q": "ما هي المعلومات المطلوبة لإنشاء الحساب؟", "a": "فقط اسم المقاولة، بريدك الإلكتروني المهني، قطاع نشاطك، والجهة التي تشتغل بها في المغرب."},
            {"q": "هل يمكنني تعديل قطاعات المراقبة والكلمات المفتاحية لاحقاً؟", "a": "نعم، يمكنك تحديث إعدادات مقاولتك وقطاعاتك وتنبيهاتك في أي لحظة من داخل مساحة العمل."},
        ],
    },
}


# ---------------------------------------------------------------------------
# Helpers used by sitemap.xml, robots.txt & llms.txt in src/api/main.py
# ---------------------------------------------------------------------------

AR_GUIDES: List[Dict[str, Any]] = [
    {
        "slug": "bons-de-commande-article-91",
        "fr_slug": "bons-de-commande-article-91",
        "title": "سندات الطلب بالمغرب (المادة 91) : السقف والآجال | مستشار",
        "description": "دليل شامل حول سندات الطلب في الصفقات العمومية بالمغرب حسب المادة 91 من المرسوم 2-22-431: سقف 500 ألف درهم، أجل 48 ساعة، مشروع 2-26-435 وقائمة التحقق.",
        "h1": "سندات الطلب بالمغرب (المادة 91): السقف القانوني وآجال 48 ساعة ومشروع 2-26-435",
        "kicker": "سندات الطلب (BDC)",
        "reading_time": "10 دقائق",
        "updated_at": "2027-01-02",
        "lead": "تُعد سندات الطلب (Bons de Commande) أسرع بوابة لولوج الطلبيات العمومية بالنسبة للمقاولات الصغرى والمتوسطة والمقاولين الذاتيين بالمغرب. نظراً لأن إعلاناتها تُنشر إلكترونياً على بوابة marchespublics.gov.ma بآجال قصيرة قد لا تتجاوز 48 ساعة، فإن اليقظة اليومية والتسعير الدقيق يصنعان الفارق بين الفوز وتفويت الفرصة.",
        "sections": [
            {
                "heading": "1. كيف تعمل مسطرة سند الطلب العمومي بالمغرب (المادة 91)؟",
                "paragraphs": [
                    "سند الطلب مسطرة مبسطة للتنافس الإلكتروني أقرّتها المادة 91 من المرسوم رقم 2-22-431 المتعلق بالصفقات العمومية (الداخل حيز التنفيذ في فاتح شتنبر 2023). ينشر المشتري العمومي إعلان الشراء على البوابة الرسمية مع تحديد طبيعة الأعمال والكميات ومكان التسليم وآخر أجل لتلقي بيانات الأثمان.",
                    "تقدّم المقاولات عروضها المالية إلكترونياً مباشرة عبر البوابة، ويُسنَد سند الطلب في الغالب إلى أقل عرض مطابق للمواصفات التقنية المطلوبة، دون تعقيد مساطر طلبات العروض المفتوحة.",
                ],
                "bullets": [
                    "الأعمال المؤهلة: تقتصر حصراً على اللائحة الواردة في الملحق رقم 4 من المرسوم رقم 2-22-431 (توريدات، خدمات جارية، أشغال صيانة بسيطة).",
                    "إشهار إلكتروني إلزامي على marchespublics.gov.ma لضمان الشفافية والمنافسة.",
                    "في الغالب لا يُطلب ضمان مؤقت (Caution provisoire)، لكن يجب دائماً التأكد من نص كل إعلان على حدة.",
                    "يتم الأداء بعد التنفيذ والتسليم وفق فاتورة مطابقة وآجال الأداء التنظيمية.",
                ],
            },
            {
                "heading": "2. كيف يُحسب سقف 500,000 درهم مع احتساب الرسوم (TTC)؟",
                "paragraphs": [
                    "يُحدَّد السقف القانوني الساري حالياً في 500,000 درهم مع احتساب الرسوم (TTC) عن كل سنة مالية، وعن كل آمر بالصرف (أو آمر بالصرف مساعد)، وعن كل نوع من الأعمال المتشابهة المدرجة في الملحق رقم 4.",
                    "تقع العديد من المقاولات في خطأين شائعين: الخلط بين المبلغ بدون رسوم (HT) ومع احتساب الرسوم (TTC)، أو الاعتقاد بأن السقف يُحسب على مستوى الوزارة كاملة بدل كل آمر بالصرف على حدة. فإذا تجاوز المجموع السنوي للإدارة المعنية هذا السقف، تصبح ملزمة باللجوء إلى طلب عروض.",
                ],
                "callout": "نصيحة عملية: يتيح لك رادار المشترين في Mostachar متابعة وتيرة شراء كل إدارة عمومية وتقدير الرصيد المتاح تحت السقف السنوي قبل استنفاده.",
            },
            {
                "heading": "3. القاعدة السارية حالياً مقابل مشروع التعديل رقم 2-26-435",
                "paragraphs": [
                    "طُرح مشروع مرسوم تعديلي (رقم 2-26-435) للتشاور العمومي قصد مراجعة بعض عتبات المرسوم 2-22-431. لكن إلى حين اعتماده رسمياً ونشره في الجريدة الرسمية، تبقى قواعد المادة 91 الحالية (500,000 درهم وأجل 48 ساعة) هي السارية بالكامل.",
                ],
                "table": {
                    "headers": ["المعيار", "ساري حالياً (المرسوم 2-22-431)", "مشروع التعديل (2-26-435 — قيد الدراسة)"],
                    "rows": [
                        ["السقف السنوي لسندات الطلب", "500,000 درهم TTC سنوياً / آمر بالصرف", "مقترح: 800,000 درهم TTC سنوياً"],
                        ["المدة الدنيا للإشهار الإلكتروني", "48 ساعة على البوابة الرسمية", "مقترح: 5 أيام قبل آخر أجل"],
                        ["الوضعية القانونية", "ساري المفعول بالكامل", "مشروع لم يُنشر بعد بالجريدة الرسمية"],
                        ["الأفضلية المحلية والتخفيض", "مقتضيات المادة 44 والأفضلية الوطنية الحالية", "مقترحات لتعديل حدود التخفيض (~15%) وتعزيز الأفضلية المحلية"],
                    ],
                },
            },
            {
                "heading": "4. أجل 48 ساعة: كيف تتجنب تفويت أفضل الفرص؟",
                "paragraphs": [
                    "قد يبقى إعلان الشراء بسند الطلب مفتوحاً لمدة 48 ساعة فقط. المقاولات التي تتصفح البوابة يدوياً مرة واحدة في الأسبوع تفقد معظم الفرص المنشورة منتصف الأسبوع.",
                    "الطريقة الأكثر فعالية هي تفعيل تنبيهات يومية موجهة حسب قطاع نشاطك ومدينتك، ثم التحقق الفوري من توفر المخزون وثمن المورد قبل إرسال عرض ثمن واقعي ومربح.",
                ],
            },
            {
                "heading": "5. قائمة التحقق قبل إرسال عرض ثمن سند الطلب",
                "paragraphs": [
                    "حتى في سندات الطلب الصغيرة، قد يحوّل خطأ واحد في الضريبة أو تكلفة النقل صفقة رابحة إلى خسارة. تحقق دائماً مما يلي قبل الإيداع:",
                ],
                "bullets": [
                    "المطابقة التقنية التامة: العلامات التجارية، الأبعاد، المعايير أو المواصفات المكافئة المطلوبة في كل سطر.",
                    "الدقة في HT و TVA و TTC: تأكد من نسبة الضريبة على القيمة المضافة وصحة جداء الكمية × الثمن الوحدوي.",
                    "التكاليف الخفية: النقل، التفريغ، التركيب، التشغيل، التكوين والضمان في عين المكان.",
                    "توفر المخزون وأجل التسليم: لا تلتزم بأجل لا يضمنه لك موردك كتابياً.",
                    "سلامة الوثائق الإدارية: شهادة الضريبة (DGI)، شهادة CNSS والسجل التجاري سارية المفعول لتفادي أي تعثر عند الأداء.",
                ],
            },
            {
                "heading": "6. كيف تربح سندات الطلب دون حرق هوامش الربح؟",
                "paragraphs": [
                    "المنافسة على أقل ثمن بشكل عشوائي هي الفخ الأول في سندات الطلب. قارن دائماً أثمانك بالأسعار الممنوحة سابقاً في نفس الإدارة ونفس القطاع، وخذ بعين الاعتبار عدد المتنافسين المتوسط وآجال التسليم قبل تقديم عرضك.",
                ],
            },
        ],
        "faqs": [
            {"q": "ما هو السقف السنوي لسندات الطلب في المغرب حالياً؟", "a": "حدد المرسوم رقم 2-22-431 (المادة 91) سقف 500,000 درهم TTC سنوياً حسب الآمر بالصرف ونوع الأعمال المدرجة في الملحق 4 (معلومات استرشادية — لا تُعد استشارة قانونية)."},
            {"q": "هل ارتفع سقف سندات الطلب إلى 800,000 درهم فعلياً؟", "a": "لا، هذا المقترح ورد ضمن مشروع المرسوم رقم 2-26-435 الذي لا يزال قيد الدراسة ولم يُنشر بعد في الجريدة الرسمية."},
            {"q": "كم تبلغ مدة الإشهار الأدنى لسند الطلب؟", "a": "48 ساعة على الأقل على بوابة marchespublics.gov.ma وفق المرسوم الساري حالياً."},
            {"q": "هل يتطلب سند الطلب ضماناً مؤقتاً؟", "a": "بصفة عامة، تخضع سندات الطلب لمسطرة مبسطة دون ضمان مؤقت، لكن يُنصح دائماً بمراجعة شروط كل إعلان شراء على حدة."},
            {"q": "كيف أتجنب تفويت سندات الطلب ذات أجل 48 ساعة؟", "a": "عبر تفعيل التنبيهات اليومية الموجهة حسب القطاع والمدينة في Mostachar للتوصل بالفرص فور نشرها."},
        ],
    },
    {
        "slug": "marchespublics-gov-ma-mode-emploi",
        "fr_slug": "marchespublics-gov-ma-mode-emploi",
        "title": "بوابة الصفقات العمومية بالمغرب : دليل الاستعمال والتنبيهات | مستشار",
        "description": "دليل عملي مفصل لاستعمال بوابة الصفقات العمومية المغربية (marchespublics.gov.ma): البحث عن طلبات العروض وسندات الطلب، سحب الملفات، التوقيع الإلكتروني والتنبيهات.",
        "h1": "دليل استعمال بوابة الصفقات العمومية بالمغرب (marchespublics.gov.ma)",
        "kicker": "بوابة الصفقات العمومية",
        "reading_time": "10 دقائق",
        "updated_at": "2027-01-02",
        "lead": "تُعتبر بوابة الصفقات العمومية المغربية (marchespublics.gov.ma) المنصة الرسمية الوحيدة لنشر طلبات العروض وسندات الطلب وإيداع العروض إلكترونياً. يشرح لك هذا الدليل العملي خطوة بخطوة كيفية البحث الفعال، سحب ملفات الاستشارة، تجنب أخطاء الإيداع وتوفير ساعات طويلة من المتابعة اليدوية.",
        "sections": [
            {
                "heading": "1. ما هي بوابة الصفقات العمومية وما الذي تنشره رسمياً؟",
                "paragraphs": [
                    "تدير الخزينة العامة للمملكة (TGR) البوابة الرسمية marchespublics.gov.ma بهدف توحيد نشر الطلبيات العمومية للوزارات، الجماعات الترابية، المؤسسات العمومية، الجامعات، المستشفيات والمراكز الاستشفائية الجامعية.",
                    "الولوج إلى الإعلانات وسحب دفاتر التحملات مجاني تماماً لأي مقاولة مغربية أو أجنبية.",
                ],
                "bullets": [
                    "إعلانات طلبات العروض المفتوحة والمبسطة (AO) مع كامل ملف الاستشارة (DCE).",
                    "إعلانات الشراء بواسطة سندات الطلب (BDC) ذات الآجال القصيرة.",
                    "برامج التوقعات السنوية للإدارات العمومية التي تساعدك على الاستعداد مبكراً.",
                    "الإعلانات التصحيحية (Rectificatifs) التي تعدّل الكميات أو الآجال أو الشروط التقنية.",
                    "محاضر فتح الأظرفة ونتائج الإسناد والأسعار الممنوحة للشركات الفائزة.",
                ],
            },
            {
                "heading": "2. خطوات البحث وسحب ملف طلب العروض (DCE) بطريقة صحيحة",
                "paragraphs": [
                    "بعد الدخول إلى البوابة، اختر نوع المسطرة (طلب عروض أو سند طلب)، ثم استعمل فلاتر الجهة أو المشتري العمومي أو آخر أجل للإيداع لتضييق النتائج. عند العثور على فرصة مناسبة، قم بتحميل جميع مرفقات الملف ولا تكتفِ بقراءة عنوان الإعلان فقط.",
                ],
                "bullets": [
                    "اقرأ نظام الاستشارة (RC) أولاً: يحدد شروط القبول، الضمان المؤقت، والوثائق المطلوبة تحت طائلة الإقصاء.",
                    "راجع دفتر الشروط الخاصة (CPS): المواصفات التقنية، آجال التنفيذ، غرامات التأخير وشروط الضمان.",
                    "افحص جدول الأثمان (BPDE) للتأكد من عدد البنود، الوحدات والكميات الدقيقة قبل طلب عروض الموردين.",
                    "عد إلى صفحة الإعلان قبل الإيداع بيوم واحد للتحقق من عدم صدور أي إعلان تصحيحي أو تأجيل.",
                ],
            },
            {
                "heading": "3. الإيداع الإلكتروني وشهادة التوقيع (Barid eSign)",
                "paragraphs": [
                    "يتم إيداع الأظرفة إلكترونياً عبر البوابة باستعمال شهادة التوقيع الإلكتروني المعتمدة (Barid eSign). أي خطأ في التوقيع أو انتهاء صلاحية المفتاح الإلكتروني قد يمنعك من الإيداع في الدقيقة الأخيرة.",
                ],
                "table": {
                    "headers": ["الخطوة", "التوقيت الموصى به", "ما يجب التحقق منه"],
                    "rows": [
                        ["اختبار شهادة Barid eSign", "قبل 48 ساعة على الأقل", "تاريخ صلاحية المفتاح، تعرف المتصفح، والتطبيق المساعد"],
                        ["تجهيز الأظرفة والملفات PDF", "قبل 24 ساعة", "حجم الملفات، الوضوح، وتسمية الملفات بدون رموز خاصة"],
                        ["مطابقة الأثمان النهائية", "قبل الرفع مباشرة", "تطابق وثيقة التعهد مع BPDE والمبلغ المدخل على البوابة"],
                        ["رفع العرض وحفظ الوصل", "قبل 3 ساعات من الإغلاق", "تحميل وصل الإيداع الإلكتروني والاحتفاظ به في ملف الصفقة"],
                    ],
                },
            },
            {
                "heading": "4. الأخطاء الشائعة التي تُفشل الإيداع الإلكتروني",
                "paragraphs": [
                    "تُستبعد كثير من المقاولات بسبب أخطاء تقنية أو تنظيمية بسيطة يسهل تفاديها بالتحضير المسبق:",
                ],
                "bullets": [
                    "الانتظار حتى آخر 30 دقيقة قبل الإغلاق حين يزداد الضغط على البوابة أو ينقطع الاتصال.",
                    "نسيان توقيع وثيقة واحدة إلزامية أو رفع نسخة غير موقعة إلكترونياً.",
                    "إدخال مبلغ بدون رسوم (HT) مكان المبلغ مع احتساب الرسوم (TTC) أو العكس.",
                    "استعمال شهادة ضريبة (DGI) أو شهادة CNSS منتهية الصلاحية ولو بيوم واحد.",
                ],
            },
            {
                "heading": "5. كيف تكمل البوابة الرسمية بمنصة Mostachar؟",
                "paragraphs": [
                    "تبقى البوابة الرسمية هي المكان القانوني الوحيد لسحب الملفات وإيداع العروض. غير أن متابعة عشرات القطاعات والإدارات يدوياً يومياً يستهلك وقت الفريق التجاري. تعمل Mostachar كطبقة ذكاء ومراقبة فوق البوابة الرسمية: ترسل لك تنبيهات يومية مطابقة لمجالك، تحلّل ملفات CPS بالذكاء الاصطناعي، تقارن الأسعار الممنوحة سابقاً وتنبهك قبل انتهاء صلاحية وثائقك الإدارية.",
                ],
                "callout": "خلاصة عملية: خصّص البوابة الرسمية لسحب الملفات والإيداع الإلكتروني، واستعمل Mostachar لاكتشاف الفرص المناسبة وتحليلها وتجهيز ملفك بسرعة أكبر.",
            },
        ],
        "faqs": [
            {"q": "هل التسجيل والبحث في بوابة الصفقات العمومية مجاني؟", "a": "نعم، الولوج إلى الإعلانات وسحب ملفات طلبات العروض مجاني على البوابة الرسمية marchespublics.gov.ma."},
            {"q": "ما هو الفرق بين طلب العروض وسند الطلب على البوابة؟", "a": "طلبات العروض مخصصة غالباً للمبالغ الكبيرة وتخضع لآجال وضمانات أوسع، بينما سندات الطلب مسطرة مبسطة سريعة بآجال قد تبدأ من 48 ساعة وفي حدود سقف 500,000 درهم TTC سنوياً حالياً."},
            {"q": "ما الذي أفعله إذا نسيت تاريخ صلاحية شهادة Barid eSign؟", "a": "يمكنك تسجيل تواريخ انتهاء Barid eSign وCNSS وDGI داخل خزنة الوثائق في Mostachar لتتوصل بتنبيه مسبق قبل موعد التجديد."},
            {"q": "هل تحل منصة Mostachar محل البوابة الرسمية؟", "a": "لا. البوابة الرسمية هي الجهة القانونية الوحيدة للإيداع، بينما تعمل Mostachar كطبقة ذكاء وتنبيه وتحليل لمساعدتك على اختيار الفرص وتجهيز ملفاتك بشكل أسرع."},
            {"q": "كيف أعرف إن صدر إعلان تصحيحي بعد تحميل الملف؟", "a": "تحقق دائماً من صفحة الإعلان على البوابة قبل الإيداع، أو تتبع التنبيهات التلقائية للتغيرات داخل مساحة عملك."},
        ],
    },
    {
        "slug": "decret-2-22-431-marches-publics",
        "fr_slug": "decret-2-22-431-marches-publics",
        "title": "مرسوم الصفقات العمومية 2-22-431 بالمغرب : أهم المستجدات | مستشار",
        "description": "دليل شامل لأهم قواعد مرسوم الصفقات العمومية المغربي رقم 2-22-431: سندات الطلب المادة 91، العروض المنخفضة المادة 44، حصة المقاولات الصغرى ومشروع 2-26-435.",
        "h1": "مرسوم الصفقات العمومية رقم 2-22-431 بالمغرب: دليل عملي للمقاولات",
        "kicker": "الإطار القانوني",
        "reading_time": "10 دقائق",
        "updated_at": "2027-01-02",
        "lead": "يُعد المرسوم رقم 2-22-431 (الداخل حيز التنفيذ في فاتح شتنبر 2023) النص المرجعي المنظم للصفقات العمومية بالمغرب. يشرح هذا الدليل العملي أهم المواد التي تؤثر يومياً على أهلية مقاولتك، تسعير عروضك وحقوقك أمام الإدارات العمومية.",
        "sections": [
            {
                "heading": "1. أبرز أهداف ومستجدات المرسوم رقم 2-22-431",
                "paragraphs": [
                    "وحّد المرسوم رقم 2-22-431 قواعد الشراء العمومي للدولة والجماعات الترابية والمؤسسات العمومية في إطار قانوني أكثر شفافية ورقمنة.",
                    "ركز النص بشكل خاص على فتح الطلبيات العمومية أمام المقاولات الصغرى والمتوسطة، الشباب حاملي المشاريع، المقاولين الذاتيين والتعاونيات، مع تشجيع الإنتاج الوطني.",
                ],
                "bullets": [
                    "تخصيص نسبة من الصفقات العمومية للمقاولات الصغرى والمتوسطة والتعاونيات والمقاولين الذاتيين.",
                    "تعزيز الأفضلية الوطنية لصالح المنتجات والخدمات ذات المنشأ المغربي عند تقييم العروض.",
                    "الاعتماد الكامل على بوابة marchespublics.gov.ma للإشهار وسحب الملفات والإيداع ونشر النتائج.",
                    "تحديث آلية حساب الثمن المرجعي لتقليص حرب الأسعار غير الواقعية وضمان جودة التنفيذ.",
                ],
            },
            {
                "heading": "2. مقارنة سريعة لأهم المواد العملية للمقاولات",
                "paragraphs": [
                    "توضح هذه الخلاصة المواد الأكثر تأثيراً على قرار المشاركة والتسعير في السوق المغربية:",
                ],
                "table": {
                    "headers": ["الموضوع", "المرجع القانوني", "الأثر العملي على المقاولة"],
                    "rows": [
                        ["سندات الطلب (BDC)", "المادة 91 والملحق 4", "سقف 500,000 درهم TTC سنوياً وإشهار إلكتروني لمدة لا تقل عن 48 ساعة."],
                        ["العرض المنخفض بصفة غير عادية", "المادة 44", "احتمال استبعاد العروض المنخفضة جداً (-20% أشغال، -25% توريدات/خدمات) أو المفرطة (+20%) دون تبرير مقبول."],
                        ["الثمن المرجعي", "المادتان 40–44", "يُحتسب وفق تقدير الإدارة ومتوسط العروض المالية المقبولة لاختيار العرض الأقرب والأكثر واقعية."],
                        ["حصة المقاولات الصغرى", "مقتضيات التفضيل بالمرسوم", "فرص محجوزة أو مشجَّعة للمقاولات الصغرى والمتوسطة والتعاونيات حسب نوع المشروع."],
                    ],
                },
            },
            {
                "heading": "3. كيف يؤثر الثمن المرجعي والعرض المنخفض على تسعيرك؟",
                "paragraphs": [
                    "في طلبات العروض الخاضعة لمنطق الثمن المرجعي، لا يفوز دائماً العرض الأقل ثمناً. تقديم تخفيض مفرط قد يؤدي إلى استبعاد عرضك باعتباره منخفضاً بصفة غير عادية إذا لم تستطع إثبات واقعية تكلفتك.",
                    "لهذا السبب، ينبغي دراسة الأسعار الممنوحة تاريخياً وتكاليفك الحقيقية (شراء، نقل، يد عاملة، ضمان وهامش ربح) واستخدام أدوات حساب العتبات قبل تثبيت المبلغ النهائي.",
                ],
            },
            {
                "heading": "4. مشروع التعديل رقم 2-26-435: ما الذي يجب مراقبته؟",
                "paragraphs": [
                    "يخضع حالياً مشروع مرسوم تعديلي (رقم 2-26-435) للمشاورات العمومية، ويقترح تعديل بعض العتبات العملية مثل رفع سقف سندات الطلب إلى 800,000 درهم TTC، تمديد أجل الإشهار إلى 5 أيام، ومراجعة حدود التخفيض والأفضلية المحلية.",
                    "إلى حين النشر الرسمي في الجريدة الرسمية، يظل المرسوم 2-22-431 هو النص القانوني الوحيد المعمول به.",
                ],
                "callout": "تنبيه مهم: لا تغيّر استراتيجيتك القانونية بناءً على أخبار غير منشورة بالجريدة الرسمية — اعتمد دائماً على النص الساري ونظام الاستشارة (RC) لكل صفقة.",
            },
            {
                "heading": "5. كيف تساعدك Mostachar على تطبيق قواعد المرسوم بسرعة؟",
                "paragraphs": [
                    "تقرأ منصة Mostachar ملفات الاستشارة (RC و CPS) تلقائياً، وتنبهك إلى عتبات العرض المنخفض، والضمان المؤقت، والوثائق الإدارية الناقصة، ورصيد سقف سندات الطلب لدى كل مشتري عمومي قبل الإيداع.",
                ],
            },
        ],
        "faqs": [
            {"q": "هل لا يزال المرسوم رقم 2-22-431 سارياً في المغرب؟", "a": "نعم، هو النص المرجعي الساري حالياً لتنظيم الصفقات العمومية بالمغرب إلى حين صدور أي تعديل رسمي في الجريدة الرسمية."},
            {"q": "ما هو المقصود بالعرض المنخفض بصفة غير عادية؟", "a": "هو العرض الذي يقل بشكل ملموس عن تقدير الإدارة (عادة أكثر من 20% في الأشغال أو 25% في التوريدات والخدمات)، ما قد يؤدي إلى استبعاده ما لم يبرر المتنافس كلفته."},
            {"q": "هل يمنح المرسوم أفضلية للمقاولات المغربية؟", "a": "نعم، يتضمن المرسوم مقتضيات واضحة لدعم الأفضلية الوطنية والمقاولات الصغرى والمتوسطة والتعاونيات عند تقييم العروض."},
            {"q": "هل يتطابق المرسوم مع جميع المؤسسات العمومية؟", "a": "يطبق على الدولة والجماعات الترابية والمؤسسات العمومية الخاضعة له، مع ضرورة الانتباه لبعض الهيئات أو المقاولات العمومية التي قد تعتمد أنظمة مشتريات خاصة بها."},
            {"q": "هل يُعتبر هذا الدليل استشارة قانونية؟", "a": "لا — هذه المعلومات استرشادية فقط ولا تُعد استشارة قانونية. يُرجى دائماً مراجعة النص الرسمي للمرسوم ونظام الاستشارة لكل صفقة."},
        ],
    },
    {
        "slug": "dossier-administratif-technique-pieces",
        "fr_slug": "dossier-administratif-technique-pieces",
        "title": "وثائق الملف الإداري والتقني للصفقات العمومية بالمغرب | مستشار",
        "description": "قائمة التحقق الكاملة لوثائق الملف الإداري والتقني في الصفقات العمومية بالمغرب: شهادة الضريبة DGI، CNSS، السجل التجاري، الضمان المؤقت و Barid eSign.",
        "h1": "وثائق الملف الإداري والتقني للصفقات العمومية بالمغرب (قائمة تحقق قابلة للطباعة)",
        "kicker": "الوثائق والمطابقة",
        "reading_time": "9 دقائق",
        "updated_at": "2027-01-02",
        "lead": "كثيراً ما تُستبعد عروض قوية تقنياً ومالياً بسبب وثيقة منتهية الصلاحية، أو ضمان مؤقت غير مطابق، أو نسيان توقيع إلكتروني. يجمع هذا الدليل العملي جميع الوثائق الأساسية مع قائمة تحقق مجانية قابلة للطباعة قبل كل إيداع.",
        "sections": [
            {
                "heading": "1. الفرق بين وثائق سند الطلب (BDC) وطلب العروض (AO)",
                "paragraphs": [
                    "تختلف الوثائق المطلوبة حسب نوع المسطرة ونظام الاستشارة (RC). يوضح الجدول التالي المقارنة الاسترشادية الأساسية:",
                ],
                "table": {
                    "headers": ["الوثيقة / الشرط", "سند الطلب (BDC)", "طلب العروض (AO)"],
                    "rows": [
                        ["التصريح بالشرف", "حسب إعلان الشراء", "إلزامي عند الإيداع"],
                        ["شهادة الوضعية الجبائية (DGI)", "موصى بها / عند الأمر بالشراء", "إلزامية وسارية المفعول"],
                        ["شهادة CNSS", "موصى بها / عند الأمر بالشراء", "إلزامية وسارية المفعول"],
                        ["مستخرج السجل التجاري (النموذج J)", "غالباً عند الإسناد", "إلزامي حسب RC"],
                        ["الضمان المؤقت (Caution provisoire)", "غالباً غير مطلوب", "إلزامي إذا نص عليه RC"],
                        ["الملف التقني (مراجع، شهادات، سيرة ذاتية)", "مبسط أو بطاقات تقنية", "مطلوب غالباً وقد يكون إقصائياً"],
                        ["التوقيع الإلكتروني (Barid eSign)", "إيداع إلكتروني عبر البوابة", "ضروري لتوقيع جميع الأظرفة"],
                    ],
                },
            },
            {
                "heading": "2. الوثائق الدائمة التي يجب إبقاؤها سارية طوال السنة",
                "paragraphs": [
                    "الاحتفاظ بهذه الوثائق محينة داخل خزنة مركزية مع تنبيهات قبل تاريخ انتهاء صلاحيتها يمنع أي ارتباك ليلة الإغلاق:",
                ],
                "bullets": [
                    "شهادة الوضعية الجبائية الصادرة عن المديرية العامة للضرائب (DGI).",
                    "شهادة الوضعية القانونية تجاه الصندوق الوطني للضمان الاجتماعي (CNSS).",
                    "مستخرج حديث من السجل التجاري (النموذج J أو 7) مطابق لنشاط المقاولة.",
                    "القانون الأساسي للمقاولة ومحاضر تعيين المسيرين أو تفويضات التوقيع عند الاقتضاء.",
                    "شهادة التوقيع الإلكتروني Barid eSign سارية ومختبرة مسبقاً.",
                    "شهادة التعريف البنكي (RIB) مختومة من البنك.",
                ],
            },
            {
                "heading": "3. أكثر 5 أسباب إدارية تؤدي إلى إقصاء العروض",
                "paragraphs": [
                    "تجنب هذه الأخطاء المتكررة قبل رفع ملفك على البوابة الرسمية:",
                ],
                "bullets": [
                    "انتهاء صلاحية شهادة CNSS أو DGI بأيام قليلة قبل جلسة فتح الأظرفة.",
                    "خطأ في مرجع الصفقة أو اسم الجهة المستفيدة في وثيقة الضمان المؤقت.",
                    "عدم اشتغال مفتاح Barid eSign يوم الإيداع بسبب انتهاء الصلاحية أو إعدادات المتصفح.",
                    "نسيان وثيقة قطاعية مطلوبة في RC (تصنيف البناء BTP، ترخيص صحي، أو شهادة زيارة الموقع).",
                    "تضارب المبالغ المالية بين جدول الأثمان BPDE ووثيقة التعهد والمبلغ المسجل على البوابة.",
                ],
                "callout": "في Mostachar، تنبّهك خزنة الوثائق تلقائياً قبل انتهاء صلاحية CNSS و DGI و Barid eSign وتربط الوثائق الناقصة بكل صفقة قبل الإيداع.",
            },
        ],
        "checklist": {
            "title": "قائمة تحقق مجانية: وثائق المشاركة في الصفقات العمومية بالمغرب",
            "subtitle": "علّم على كل وثيقة قبل الإيداع في marchespublics.gov.ma — اضغط « طباعة / PDF » للاحتفاظ بها.",
            "groups": [
                {
                    "label": "أ. الملف الإداري (الوثائق الأساسية)",
                    "items": [
                        {"name": "التصريح بالشرف", "note": "مطابق لنموذج RC وموقّع"},
                        {"name": "شهادة الوضعية الجبائية (DGI)", "note": "سارية المفعول"},
                        {"name": "شهادة CNSS", "note": "سارية المفعول"},
                        {"name": "مستخرج السجل التجاري (النموذج J)", "note": "مطابق لطبيعة الصفقة"},
                        {"name": "تفويض التوقيع / القانون الأساسي", "note": "إذا لم يكن المسير القانوني هو الموقع"},
                        {"name": "الضمان المؤقت (Caution provisoire)", "note": "إلزامي في طلبات العروض عند النص عليه"},
                    ],
                },
                {
                    "label": "ب. الملف التقني والوثائق القطاعية",
                    "items": [
                        {"name": "شهادات المراجع المماثلة", "note": "موقعة من أصحاب المشاريع السابقين"},
                        {"name": "شهادات التأهيل والتصنيف / التراخيص", "note": "BTP، الصحة، ONSSA أو تكنولوجيا المعلومات"},
                        {"name": "البطاقات التقنية والكتالوجات", "note": "مطابقة لمواصفات دفتر الشروط CPS"},
                        {"name": "شهادة زيارة الموقع", "note": "إذا كانت الزيارة إجبارية حسب RC"},
                    ],
                },
                {
                    "label": "ج. العرض المالي والإيداع الإلكتروني",
                    "items": [
                        {"name": "وثيقة التعهد (Acte d'engagement)", "note": "تطابق المبلغ بالأرقام والحروف"},
                        {"name": "جدول الأثمان BPDE كامل", "note": "جميع البنود مسعّرة والوحدات مراجَعة"},
                        {"name": "التوقيع الإلكتروني Barid eSign", "note": "مختبر قبل 48 ساعة على الأقل"},
                        {"name": "رفع الملفات وحفظ وصل الإيداع", "note": "قبل 3 ساعات على الأقل من الإغلاق"},
                    ],
                },
            ],
        },
        "faqs": [
            {"q": "ما هي الوثائق التي تنتهي صلاحيتها غالباً قبل الإيداع؟", "a": "شهادة الضريبة (DGI)، شهادة CNSS، شهادة Barid eSign، ومستخرج السجل التجاري (النموذج J) هي الأكثر عرضة لانتهاء الصلاحية."},
            {"q": "هل يجب تقديم ضمان مؤقت لسند الطلب؟", "a": "في الغالب لا، لأن سندات الطلب مسطرة مبسطة، لكن تحقق دائماً من شروط الإعلان نفسه."},
            {"q": "هل يمكن إعادة استعمال نفس الوثائق الإدارية في عدة صفقات؟", "a": "نعم بالنسبة للوثائق الدائمة ما دامت سارية (CNSS، DGI، السجل التجاري). أما التصريح بالشرف، الضمان المؤقت، وثيقة التعهد وBPDE فتُعدّ لكل صفقة على حدة."},
            {"q": "متى أختبر شهادة التوقيع الإلكتروني Barid eSign؟", "a": "قبل 48 ساعة على الأقل من موعد الإغلاق لتفادي أي مشكل تقني أو تأخر في التجديد."},
            {"q": "هل تعوّض هذه القائمة نظام الاستشارة (RC)؟", "a": "لا أبداً. معلومات استرشادية — لا تُعد استشارة قانونية. نظام الاستشارة الخاص بكل صفقة هو المرجع القانوني الملزم."},
        ],
    },
    {
        "slug": "resultats-marches-publics",
        "fr_slug": None,
        "title": "نتائج الصفقات العمومية ومحاضر فتح الأظرفة بالمغرب | مستشار",
        "description": "كيفية تتبع نتائج الصفقات العمومية، محاضر فتح الأظرفة، إعلانات الإسناد والأسعار الممنوحة على marchespublics.gov.ma.",
        "h1": "نتائج الصفقات العمومية بالمغرب: كيف تقرأ محاضر فتح الأظرفة والأسعار الممنوحة",
        "kicker": "النتائج والمنافسة",
        "reading_time": "5 دقائق",
        "updated_at": "2026-12-30",
        "lead": "نشر نتائج الصفقات العمومية ومستخرجات محاضر فتح الأظرفة على البوابة الرسمية (marchespublics.gov.ma) يمثل كنزاً من المعطيات التجارية لفهم أسعار المنافسين وبناء عروض أكثر دقة.",
        "sections": [
            {
                "heading": "1. ماذا تتضمن محاضر فتح الأظرفة وإعلانات الإسناد؟",
                "paragraphs": [
                    "تُظهر مستخرجات المحاضر لائحة المتنافسين، العروض المقبولة أو المستبعدة، المبالغ المالية المقترحة، والشركة التي تم إسناد الصفقة إليها مع المبلغ النهائي الممنوح.",
                ],
            },
            {
                "heading": "2. كيف تستثمر تاريخ الأسعار الممنوحة في تسعيرك القادم؟",
                "paragraphs": [
                    "بدل التسعير العشوائي، تمنحك مقارنة أثمانك الوحدوية (BPDE) بالأسعار الممنوحة سابقاً في نفس القطاع والجهة صورة واقعية عن مستوى المنافسة، وتساعدك على تفادي خطر العرض المنخفض بصفة غير عادية.",
                ],
            },
            {
                "heading": "3. اختصار الوقت مع Mostachar",
                "paragraphs": [
                    "تجمع منصة Mostachar مئات الآلاف من نتائج الإسناد التاريخية وآلاف المشترين العموميين في لوحة تحليل واضحة تساعدك على اتخاذ قرار المشاركة والتسعير بسرعة.",
                ],
            },
        ],
        "faqs": [
            {"q": "أين تُنشر نتائج الصفقات العمومية رسمياً في المغرب؟", "a": "تُنشر رسمياً على البوابة المغربية للصفقات العمومية (marchespublics.gov.ma) التي تديرها الخزينة العامة للمملكة (TGR)."},
            {"q": "هل يمكنني معرفة المنافسين الذين يفوزون بصفقات قطاعي؟", "a": "نعم، تتيح بيانات الإسناد العمومية ورادار المنافسين في Mostachar رصد أبرز الفاعلين والأسعار المرجعية في قطاع نشاطك."},
            {"q": "هل هذه المعلومات تُعد استشارة قانونية؟", "a": "لا، جميع المعطيات استرشادية ولا تُعد استشارة قانونية. يُرجى دائماً الرجوع إلى البوابة الرسمية والوثائق الأصلية."},
        ],
    },
]

_AR_GUIDE_BY_SLUG = {g["slug"]: g for g in AR_GUIDES}
_FR_TO_AR_GUIDE = {g["fr_slug"]: g["slug"] for g in AR_GUIDES if g.get("fr_slug")}


def get_sitemap_entries() -> List[Dict[str, Any]]:
    """Return all canonical public URLs with optional hreflang alternates."""
    entries: List[Dict[str, Any]] = [
        {"loc": f"{CANONICAL_BASE}/", "alternates": [("fr-MA", f"{CANONICAL_BASE}/"), ("ar-MA", f"{CANONICAL_BASE}/ar/"), ("x-default", f"{CANONICAL_BASE}/")]},
        {"loc": f"{CANONICAL_BASE}/ar/", "alternates": [("fr-MA", f"{CANONICAL_BASE}/"), ("ar-MA", f"{CANONICAL_BASE}/ar/"), ("x-default", f"{CANONICAL_BASE}/")]},
        {"loc": f"{CANONICAL_BASE}/decouvrir", "alternates": [("fr-MA", f"{CANONICAL_BASE}/decouvrir"), ("ar-MA", f"{CANONICAL_BASE}/ar/decouvrir"), ("x-default", f"{CANONICAL_BASE}/decouvrir")]},
        {"loc": f"{CANONICAL_BASE}/ar/decouvrir", "alternates": [("fr-MA", f"{CANONICAL_BASE}/decouvrir"), ("ar-MA", f"{CANONICAL_BASE}/ar/decouvrir"), ("x-default", f"{CANONICAL_BASE}/decouvrir")]},
        {"loc": f"{CANONICAL_BASE}/contact", "alternates": [("fr-MA", f"{CANONICAL_BASE}/contact"), ("ar-MA", f"{CANONICAL_BASE}/ar/contact"), ("x-default", f"{CANONICAL_BASE}/contact")]},
        {"loc": f"{CANONICAL_BASE}/ar/contact", "alternates": [("fr-MA", f"{CANONICAL_BASE}/contact"), ("ar-MA", f"{CANONICAL_BASE}/ar/contact"), ("x-default", f"{CANONICAL_BASE}/contact")]},
        {"loc": f"{CANONICAL_BASE}/inscription", "alternates": [("fr-MA", f"{CANONICAL_BASE}/inscription"), ("ar-MA", f"{CANONICAL_BASE}/ar/inscription"), ("x-default", f"{CANONICAL_BASE}/inscription")]},
        {"loc": f"{CANONICAL_BASE}/ar/inscription", "alternates": [("fr-MA", f"{CANONICAL_BASE}/inscription"), ("ar-MA", f"{CANONICAL_BASE}/ar/inscription"), ("x-default", f"{CANONICAL_BASE}/inscription")]},
        {"loc": f"{CANONICAL_BASE}/secteurs"},
        {"loc": f"{CANONICAL_BASE}/guides"},
        {"loc": f"{CANONICAL_BASE}/guides/barometre-marches-publics-maroc", "lastmod": "2027-01-02"},
        {"loc": f"{CANONICAL_BASE}/guides/quand-consulter-bons-de-commande-maroc", "lastmod": "2027-01-02"},
        {"loc": f"{CANONICAL_BASE}/conditions"},
        {"loc": f"{CANONICAL_BASE}/confidentialite"},
    ]
    for s in SEO_SECTORS:
        cached = _SECTOR_STATS_CACHE.get(s["slug"])
        lm = cached[1].get("latest_date") if cached else SITEMAP_LASTMOD
        entries.append({"loc": f"{CANONICAL_BASE}/secteurs/{s['slug']}", "lastmod": lm})
    for g in SEO_GUIDES:
        item: Dict[str, Any] = {"loc": f"{CANONICAL_BASE}/guides/{g['slug']}", "lastmod": g.get("updated_at") or SITEMAP_LASTMOD}
        ar_slug = _FR_TO_AR_GUIDE.get(g["slug"])
        if ar_slug:
            item["alternates"] = [
                ("fr-MA", f"{CANONICAL_BASE}/guides/{g['slug']}"),
                ("ar-MA", f"{CANONICAL_BASE}/ar/guides/{ar_slug}"),
                ("x-default", f"{CANONICAL_BASE}/guides/{g['slug']}"),
            ]
        entries.append(item)
    for ag in AR_GUIDES:
        ar_url = f"{CANONICAL_BASE}/ar/guides/{ag['slug']}"
        ar_entry: Dict[str, Any] = {
            "loc": ar_url,
            "lastmod": ag.get("updated_at") or SITEMAP_LASTMOD,
        }
        if ag.get("fr_slug"):
            fr_url = f"{CANONICAL_BASE}/guides/{ag['fr_slug']}"
            ar_entry["alternates"] = [("fr-MA", fr_url), ("ar-MA", ar_url), ("x-default", fr_url)]
        entries.append(ar_entry)
    return entries


def get_llms_extra_lines() -> List[str]:
    """Return Markdown lines describing Arabic pages, sectors, and guides for /llms.txt."""
    lines = [
        "",
        "## Version Arabe (ar-MA)",
        "- [الصفحة الرئيسية](https://mostachar.ma/ar/): تتبع الصفقات العمومية وطلبات العروض وسندات الطلب بالمغرب.",
        "- [المميزات](https://mostachar.ma/ar/decouvrir): تنبيهات، أسعار ممنوحة ورادار المشترين.",
    ]
    for ag in AR_GUIDES:
        lines.append(f"- [{ag['title']}]({CANONICAL_BASE}/ar/guides/{ag['slug']}): {ag['description']}")
    lines.extend(["", "## Secteurs couverts"])
    for s in SEO_SECTORS:
        lines.append(f"- [{s['name']}]({CANONICAL_BASE}/secteurs/{s['slug']}): {s['description']}")
    lines.append("")
    lines.append("## Guides Décret n° 2-22-431 (indicatifs)")
    for g in SEO_GUIDES:
        lines.append(f"- [{g['title']}]({CANONICAL_BASE}/guides/{g['slug']}): {g['description']}")
    return lines


# ---------------------------------------------------------------------------
# Route Handlers
# ---------------------------------------------------------------------------

@router.get("/secteurs", response_class=HTMLResponse)
async def seo_secteurs_index(request: Request):
    canonical = f"{CANONICAL_BASE}/secteurs"
    schemas = [
        _breadcrumb_schema([("Accueil", f"{CANONICAL_BASE}/"), ("Secteurs", canonical)]),
        {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": "Appels d'offres par secteur au Maroc",
            "url": canonical,
            "inLanguage": "fr-MA",
        },
    ]
    ctx = _base_ctx(
        title="Appels d'offres par Secteur au Maroc | Mostachar",
        description="Explorez les appels d'offres et bons de commande publics au Maroc par secteur : IT, BTP, fournitures, climatisation, nettoyage, santé et conseil.",
        canonical_url=canonical,
        schemas=schemas,
        active_section="secteurs",
    )
    ctx["sectors"] = SEO_SECTORS
    return templates.TemplateResponse(request, "pages/seo/secteurs_index.html", ctx)


@router.get("/secteurs/{slug}", response_class=HTMLResponse)
async def seo_secteur_detail(
    request: Request,
    slug: str,
    session: AsyncSession = Depends(get_db_session),
):
    sector = _SECTOR_BY_SLUG.get(slug)
    if not sector:
        raise HTTPException(status_code=404, detail="Secteur introuvable")
    stats = await _get_sector_live_stats(sector, session)
    canonical = f"{CANONICAL_BASE}/secteurs/{slug}"
    schemas = [
        _breadcrumb_schema([
            ("Accueil", f"{CANONICAL_BASE}/"),
            ("Secteurs", f"{CANONICAL_BASE}/secteurs"),
            (sector["short_label"], canonical),
        ]),
        {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": sector["h1"],
            "description": sector["description"],
            "url": canonical,
            "inLanguage": "fr-MA",
        },
    ]
    if sector.get("faqs"):
        schemas.append(_faq_schema(sector["faqs"]))
    ctx = _base_ctx(
        title=sector["title"],
        description=sector["description"],
        canonical_url=canonical,
        schemas=schemas,
        active_section="secteurs",
    )
    idx = next((i for i, s in enumerate(SEO_SECTORS) if s["slug"] == slug), 0)
    n_sec = len(SEO_SECTORS)
    other_sectors = [SEO_SECTORS[(idx + offset) % n_sec] for offset in range(1, min(5, n_sec))]
    ctx.update({
        "sector": sector,
        "stats": stats,
        "other_sectors": other_sectors,
    })
    return templates.TemplateResponse(request, "pages/seo/secteur_detail.html", ctx)


@router.get("/guides", response_class=HTMLResponse)
async def seo_guides_index(request: Request):
    canonical = f"{CANONICAL_BASE}/guides"
    schemas = [
        _breadcrumb_schema([("Accueil", f"{CANONICAL_BASE}/"), ("Guides", canonical)]),
        {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": "Guides Marchés Publics Maroc — Décret n° 2-22-431",
            "url": canonical,
            "inLanguage": "fr-MA",
        },
    ]
    ctx = _base_ctx(
        title="Guides Marchés Publics Maroc (Décret 2-22-431) | Mostachar",
        description="Guides pratiques sur les marchés publics au Maroc : décret 2-22-431, bons de commande (Art. 91), offre anormalement basse (Art. 44) et dossier.",
        canonical_url=canonical,
        schemas=schemas,
        active_section="guides",
    )
    ctx["guides"] = SEO_GUIDES
    return templates.TemplateResponse(request, "pages/seo/guides_index.html", ctx)


_BAROMETER_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_BAROMETER_TTL_SECONDS = 6 * 3600


def _fmt_int_fr(val: int) -> str:
    return f"{int(val):,}".replace(",", " ")


def _fmt_mad_fr(val: float) -> str:
    if val >= 1_000_000_000:
        return f"{val / 1_000_000_000:.2f} Md DH".replace(".", ",")
    if val >= 1_000_000:
        return f"{val / 1_000_000:.1f} M DH".replace(".", ",")
    return f"{_fmt_int_fr(round(val))} DH"


async def _get_barometer_stats(session: AsyncSession) -> Dict[str, Any]:
    """Return cached anonymized public procurement stats across Tender + Award (never exposes tenant data)."""
    now = time.monotonic()
    cached = _BAROMETER_CACHE.get("main")
    if cached and (now - cached[0]) < _BAROMETER_TTL_SECONDS:
        return cached[1]

    result: Dict[str, Any] = {
        "has_live_data": False,
        "updated_at": "2027-01-02",
        "open_total": 0,
        "open_bdc": 0,
        "open_ao": 0,
        "open_total_fmt": "—",
        "open_bdc_fmt": "0",
        "open_ao_fmt": "0",
        "bdc_share_pct": 50,
        "ao_share_pct": 50,
        "awards_count": 0,
        "awards_count_fmt": "—",
        "avg_award_fmt": "—",
        "total_award_volume_fmt": "—",
        "avg_devis_fmt": "—",
        "top_cities": [],
        "top_sectors": [],
    }
    try:
        from src.models.tender import Award, Tender

        # 1. Open consultations split (BDC vs AO)
        open_filter = Tender.status.in_(("active", "open"))
        open_rows = (
            await session.execute(
                select(Tender.source_type, func.count(Tender.portal_id), func.max(Tender.published_at))
                .where(open_filter)
                .group_by(Tender.source_type)
            )
        ).all()
        latest_pub = None
        for src_type, cnt, max_pub in open_rows:
            if src_type == "bdc":
                result["open_bdc"] = int(cnt or 0)
            elif src_type == "ao":
                result["open_ao"] = int(cnt or 0)
            if max_pub and (latest_pub is None or max_pub > latest_pub):
                latest_pub = max_pub
        total_open = result["open_bdc"] + result["open_ao"]
        result["open_total"] = total_open
        if total_open > 0:
            result["open_total_fmt"] = _fmt_int_fr(total_open)
            result["open_bdc_fmt"] = _fmt_int_fr(result["open_bdc"])
            result["open_ao_fmt"] = _fmt_int_fr(result["open_ao"])
            bdc_pct = int(round((result["open_bdc"] / total_open) * 100))
            result["bdc_share_pct"] = bdc_pct
            result["ao_share_pct"] = max(0, 100 - bdc_pct)
        if latest_pub:
            result["updated_at"] = latest_pub.strftime("%d/%m/%Y")

        # 2. Historical BDC awarded stats (strictly positive amounts, attributed only)
        award_row = (
            await session.execute(
                select(
                    func.count(Award.id),
                    func.avg(Award.amount_ttc),
                    func.sum(Award.amount_ttc),
                    func.avg(Award.devis_received_count),
                ).where(
                    Award.amount_ttc > 0,
                    Award.status.ilike("%attribu%"),
                )
            )
        ).one()
        aw_cnt = int(award_row[0] or 0)
        if aw_cnt > 0:
            result["awards_count"] = aw_cnt
            result["awards_count_fmt"] = _fmt_int_fr(aw_cnt)
            result["avg_award_fmt"] = _fmt_mad_fr(float(award_row[1] or 0))
            result["total_award_volume_fmt"] = _fmt_mad_fr(float(award_row[2] or 0))
            if award_row[3] is not None:
                result["avg_devis_fmt"] = f"{float(award_row[3]):.1f} devis".replace(".", ",")

        # 3. Top 8 cities by open tenders
        city_rows = (
            await session.execute(
                select(Tender.normalized_city, func.count(Tender.portal_id).label("cnt"))
                .where(open_filter, Tender.normalized_city.is_not(None), Tender.normalized_city != "")
                .group_by(Tender.normalized_city)
                .order_by(func.count(Tender.portal_id).desc())
                .limit(8)
            )
        ).all()
        if city_rows:
            max_city = int(city_rows[0][1] or 1)
            result["top_cities"] = [
                {
                    "city": str(c).strip().title(),
                    "count": _fmt_int_fr(int(cnt)),
                    "pct": max(6, int(round((int(cnt) / max_city) * 100))),
                }
                for c, cnt in city_rows
                if c
            ]

        # 4. Sector open counts (reuse _get_sector_live_stats cache safely)
        sector_items = []
        for s in SEO_SECTORS:
            st = await _get_sector_live_stats(s, session)
            tot = int(st.get("open_count") or 0)
            if tot > 0:
                sector_items.append({
                    "slug": s["slug"],
                    "name": s["short_label"],
                    "count_num": tot,
                    "count": _fmt_int_fr(tot),
                    "bdc": _fmt_int_fr(int(st.get("bdc_count") or 0)),
                    "ao": _fmt_int_fr(int(st.get("ao_count") or 0)),
                })
        sector_items.sort(key=lambda x: x["count_num"], reverse=True)
        if sector_items:
            max_sec = sector_items[0]["count_num"] or 1
            for it in sector_items:
                it["pct"] = max(6, int(round((it["count_num"] / max_sec) * 100)))
            result["top_sectors"] = sector_items

        result["has_live_data"] = total_open > 0 or aw_cnt > 0
        _BAROMETER_CACHE["main"] = (now, result)
    except Exception as exc:
        logger.debug("Barometer live stats unavailable: %s", exc)
    return result


@router.get("/guides/barometre-marches-publics-maroc", response_class=HTMLResponse)
async def seo_barometer_page(request: Request, session: AsyncSession = Depends(get_db_session)):
    canonical = f"{CANONICAL_BASE}/guides/barometre-marches-publics-maroc"
    title = "Baromètre Marchés Publics Maroc : BDC, AO & Prix | Mostachar"
    description = (
        "Données agrégées et actualisées des marchés publics au Maroc (marchespublics.gov.ma) : "
        "consultations BDC/AO ouvertes, montants attribués, concurrence et villes actives."
    )
    stats = await _get_barometer_stats(session)
    faqs = [
        {
            "q": "D'où proviennent les chiffres du baromètre Mostachar ?",
            "a": "Toutes les statistiques sont agrégées à partir des avis publics et résultats d'attribution publiés sur le portail officiel marchespublics.gov.ma. Aucune donnée privée d'entreprise n'est utilisée.",
        },
        {
            "q": "À quelle fréquence le baromètre est-il mis à jour ?",
            "a": "Les indicateurs sont recalculés automatiquement depuis l'index Mostachar et mis en cache pendant 6 heures afin d'assurer un affichage rapide et fiable.",
        },
        {
            "q": "Puis-je citer ces chiffres dans un article ou une présentation ?",
            "a": "Oui, avec la mention « Source : Baromètre des marchés publics au Maroc — Mostachar (mostachar.ma), données publiques marchespublics.gov.ma ».",
        },
        {
            "q": "Ces chiffres constituent-ils un conseil juridique ou financier ?",
            "a": "Non. Indicatif — ne constitue pas un avis juridique. Les moyennes historiques sont fournies à titre de repère statistique.",
        },
    ]
    schemas = [
        _breadcrumb_schema([
            ("Accueil", f"{CANONICAL_BASE}/"),
            ("Guides", f"{CANONICAL_BASE}/guides"),
            ("Baromètre", canonical),
        ]),
        {
            "@context": "https://schema.org",
            "@type": "Dataset",
            "name": "Baromètre des marchés publics au Maroc (BDC, AO & Prix attribués)",
            "description": description,
            "url": canonical,
            "inLanguage": "fr-MA",
            "isAccessibleForFree": True,
            "creator": {"@type": "Organization", "name": "Mostachar (NexenFlow)", "url": f"{CANONICAL_BASE}/"},
            "spatialCoverage": {"@type": "Country", "name": "Morocco"},
        },
        _faq_schema(faqs),
    ]
    ctx = _base_ctx(
        title=title,
        description=description,
        canonical_url=canonical,
        html_lang="fr",
        html_dir="ltr",
        og_locale="fr_MA",
        hreflangs=[("fr-MA", canonical)],
        schemas=schemas,
        active_section="guides",
    )
    ctx.update({"stats": stats, "faqs": faqs})
    return templates.TemplateResponse(request, "pages/seo/barometer.html", ctx)


_BDC_TIMING_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_BDC_TIMING_FB_VIDEO_URL = "https://www.facebook.com/share/v/14y656WoJ83/"
_DOW_LABELS_FR = {
    1: "Lundi",
    2: "Mardi",
    3: "Mercredi",
    4: "Jeudi",
    5: "Vendredi",
    6: "Samedi",
    7: "Dimanche",
}


async def _get_public_bdc_timing_stats(session: AsyncSession) -> Dict[str, Any]:
    """Return cached national BDC publication timing & Friday BDC audit (zero tenant/private data)."""
    now = time.monotonic()
    cached = _BDC_TIMING_CACHE.get("main")
    if cached and (now - cached[0]) < _BAROMETER_TTL_SECONDS:
        return cached[1]

    result: Dict[str, Any] = {
        "has_live_data": False,
        "updated_at": "2027-01-02",
        "scope_label": "Avis BDC horodatés",
        "total_bdc": 0,
        "total_bdc_fmt": "—",
        "peak_day_label": "—",
        "peak_day_share": "—",
        "peak_hour_label": "—",
        "peak_hour_share": "—",
        "friday_count_fmt": "—",
        "friday_share_pct": "—",
        "weekday_count_fmt": "—",
        "weekday_avg_win": "—",
        "friday_avg_win": "—",
        "weekday_short_pct": "—",
        "friday_short_pct": "—",
        "dow_rows": [],
        "hour_rows": [],
    }
    try:
        from sqlalchemy import text

        # Prefer verified timestamps; fallback to all BDCs with non-null published_at if sparse.
        ver_cnt = int(
            (await session.execute(text(
                "SELECT COUNT(*) FROM tenders WHERE source_type = 'bdc' AND published_at_verified = true AND published_at IS NOT NULL"
            ))).scalar() or 0
        )
        where_clause = (
            "source_type = 'bdc' AND published_at_verified = true AND published_at IS NOT NULL"
            if ver_cnt >= 200
            else "source_type = 'bdc' AND published_at IS NOT NULL"
        )
        result["scope_label"] = "Horodatages vérifiés" if ver_cnt >= 200 else "Avis BDC publiés"

        # 1. Day-of-week distribution in Africa/Casablanca
        dow_q = await session.execute(text(f"""
            SELECT EXTRACT(ISODOW FROM (published_at AT TIME ZONE 'Africa/Casablanca'))::int AS iso_dow,
                   COUNT(*)::int AS cnt,
                   MAX(published_at) AS max_pub
            FROM tenders
            WHERE {where_clause}
            GROUP BY iso_dow
            ORDER BY iso_dow ASC
        """))
        dow_map: Dict[int, int] = {}
        latest_pub = None
        for iso_dow, cnt, max_pub in dow_q.all():
            dow_map[int(iso_dow)] = int(cnt or 0)
            if max_pub and (latest_pub is None or max_pub > latest_pub):
                latest_pub = max_pub
        total_bdc = sum(dow_map.values())
        if total_bdc > 0:
            result["total_bdc"] = total_bdc
            result["total_bdc_fmt"] = _fmt_int_fr(total_bdc)
            if latest_pub:
                result["updated_at"] = latest_pub.strftime("%d/%m/%Y")
            max_d = max(dow_map.values()) or 1
            peak_d = max(dow_map, key=lambda k: dow_map[k])
            result["peak_day_label"] = _DOW_LABELS_FR.get(peak_d, "—")
            result["peak_day_share"] = f"{(dow_map[peak_d] / total_bdc) * 100:.1f}".replace(".", ",")
            result["dow_rows"] = [
                {
                    "label": _DOW_LABELS_FR[d],
                    "count_fmt": _fmt_int_fr(dow_map.get(d, 0)),
                    "share_pct": f"{(dow_map.get(d, 0) / total_bdc) * 100:.1f}".replace(".", ","),
                    "bar_pct": max(2, int(round((dow_map.get(d, 0) / max_d) * 100))) if dow_map.get(d, 0) else 0,
                    "is_friday": d == 5,
                }
                for d in range(1, 8)
            ]

            fri_cnt = dow_map.get(5, 0)
            result["friday_count_fmt"] = _fmt_int_fr(fri_cnt)
            result["friday_share_pct"] = f"{(fri_cnt / total_bdc) * 100:.1f}".replace(".", ",")

        # 2. Top 8 publication hours in Africa/Casablanca
        hr_q = await session.execute(text(f"""
            SELECT EXTRACT(HOUR FROM (published_at AT TIME ZONE 'Africa/Casablanca'))::int AS hr,
                   COUNT(*)::int AS cnt
            FROM tenders
            WHERE {where_clause}
            GROUP BY hr
            ORDER BY cnt DESC
            LIMIT 8
        """))
        hr_rows = hr_q.all()
        if hr_rows and total_bdc > 0:
            max_h = int(hr_rows[0][1] or 1)
            result["peak_hour_label"] = f"{int(hr_rows[0][0]):02d}h – {int(hr_rows[0][0]) + 1:02d}h"
            result["peak_hour_share"] = f"{(int(hr_rows[0][1]) / total_bdc) * 100:.1f}".replace(".", ",")
            result["hour_rows"] = sorted(
                [
                    {
                        "hr": int(hr),
                        "label": f"{int(hr):02d}h00 – {int(hr):02d}h59",
                        "count_fmt": _fmt_int_fr(int(cnt)),
                        "share_pct": f"{(int(cnt) / total_bdc) * 100:.1f}".replace(".", ","),
                        "bar_pct": max(5, int(round((int(cnt) / max_h) * 100))),
                    }
                    for hr, cnt in hr_rows
                ],
                key=lambda x: x["hr"],
            )

        # 3. Friday vs Mon-Thu window audit (deadline_at - published_at)
        win_q = await session.execute(text(f"""
            SELECT CASE WHEN EXTRACT(ISODOW FROM (published_at AT TIME ZONE 'Africa/Casablanca'))::int = 5
                        THEN 'fri' ELSE 'wk' END AS grp,
                   COUNT(*)::int AS cnt,
                   AVG(EXTRACT(EPOCH FROM (deadline_at - published_at)) / 3600.0) AS avg_h,
                   AVG(CASE WHEN EXTRACT(EPOCH FROM (deadline_at - published_at)) / 3600.0 <= 72 THEN 100.0 ELSE 0.0 END) AS pct_le_72
            FROM tenders
            WHERE {where_clause}
              AND deadline_at IS NOT NULL
              AND deadline_at > published_at
              AND EXTRACT(EPOCH FROM (deadline_at - published_at)) / 3600.0 <= 720
              AND EXTRACT(ISODOW FROM (published_at AT TIME ZONE 'Africa/Casablanca'))::int BETWEEN 1 AND 5
            GROUP BY grp
        """))
        for grp, cnt, avg_h, pct_72 in win_q.all():
            if grp == "fri":
                result["friday_avg_win"] = f"{float(avg_h):.0f} h" if avg_h is not None else "—"
                result["friday_short_pct"] = f"{float(pct_72):.1f} %".replace(".", ",") if pct_72 is not None else "—"
            else:
                result["weekday_count_fmt"] = _fmt_int_fr(int(cnt or 0))
                result["weekday_avg_win"] = f"{float(avg_h):.0f} h" if avg_h is not None else "—"
                result["weekday_short_pct"] = f"{float(pct_72):.1f} %".replace(".", ",") if pct_72 is not None else "—"

        result["has_live_data"] = total_bdc > 0
        _BDC_TIMING_CACHE["main"] = (now, result)
    except Exception as exc:
        logger.debug("Public BDC timing stats unavailable: %s", exc)
    return result


@router.get("/guides/quand-consulter-bons-de-commande-maroc", response_class=HTMLResponse)
async def seo_bdc_timing_study(request: Request, session: AsyncSession = Depends(get_db_session)):
    canonical = f"{CANONICAL_BASE}/guides/quand-consulter-bons-de-commande-maroc"
    title = "Quand consulter les BDC au Maroc ? Étude & Vendredi | Mostachar"
    description = (
        "Meilleurs jours et heures pour consulter les bons de commande (BDC) sur marchespublics.gov.ma, "
        "et vérité statistique sur les BDC publiés le vendredi."
    )
    stats = await _get_public_bdc_timing_stats(session)
    faqs = [
        {
            "q": "Quel est le meilleur moment pour consulter les bons de commande au Maroc ?",
            "a": "La majorité des BDC étant publiée en semaine pendant les heures de bureau, un contrôle matin (09h30–10h30), après-midi (15h00–16h30) et vendredi fin de journée maximise vos chances de répondre à temps.",
        },
        {
            "q": "Les bons de commande du vendredi sont-ils une bonne opportunité ?",
            "a": "Oui si votre organisation est prête : beaucoup d'entreprises relâchent leur veille le vendredi après-midi, ce qui vous permet d'anticiper les devis fournisseurs dès le lundi matin à la première heure.",
        },
        {
            "q": "Pourquoi le délai de 48h rend-il la veille horaire critique ?",
            "a": "Sous l'article 91 du décret n° 2-22-431, un avis d'achat BDC peut être publié avec un délai minimal de 48 heures. Une consultation hebdomadaire fait manquer l'essentiel des opportunités.",
        },
        {
            "q": "Ces horaires s'appliquent-ils à tous les secteurs ?",
            "a": "Il s'agit d'une distribution nationale agrégée. Chaque secteur et acheteur public possède ses propres habitudes, consultables dans le Radar Timing BDC de Mostachar.",
        },
    ]
    schemas = [
        _breadcrumb_schema([
            ("Accueil", f"{CANONICAL_BASE}/"),
            ("Guides", f"{CANONICAL_BASE}/guides"),
            ("Meilleur moment BDC", canonical),
        ]),
        {
            "@context": "https://schema.org",
            "@type": "Dataset",
            "name": "Étude horaire des bons de commande publics au Maroc & BDC du vendredi",
            "description": description,
            "url": canonical,
            "inLanguage": "fr-MA",
            "isAccessibleForFree": True,
            "creator": {"@type": "Organization", "name": "Mostachar (NexenFlow)", "url": f"{CANONICAL_BASE}/"},
            "spatialCoverage": {"@type": "Country", "name": "Morocco"},
        },
        _faq_schema(faqs),
    ]
    ctx = _base_ctx(
        title=title,
        description=description,
        canonical_url=canonical,
        html_lang="fr",
        html_dir="ltr",
        og_locale="fr_MA",
        hreflangs=[("fr-MA", canonical)],
        schemas=schemas,
        active_section="guides",
    )
    ctx.update({"stats": stats, "faqs": faqs, "video_url": _BDC_TIMING_FB_VIDEO_URL})
    return templates.TemplateResponse(request, "pages/seo/bdc_timing_study.html", ctx)


@router.get("/guides/{slug}", response_class=HTMLResponse)
async def seo_guide_detail(request: Request, slug: str):
    guide = _GUIDE_BY_SLUG.get(slug)
    if not guide:
        raise HTTPException(status_code=404, detail="Guide introuvable")
    canonical = f"{CANONICAL_BASE}/guides/{slug}"
    schemas = [
        _breadcrumb_schema([
            ("Accueil", f"{CANONICAL_BASE}/"),
            ("Guides", f"{CANONICAL_BASE}/guides"),
            (guide["kicker"], canonical),
        ]),
        {
            "@context": "https://schema.org",
            "@type": "Article",
            "headline": guide["h1"],
            "description": guide["description"],
            "image": [f"{CANONICAL_BASE}/og-image.png"],
            "dateModified": guide["updated_at"],
            "datePublished": guide["updated_at"],
            "inLanguage": "fr-MA",
            "mainEntityOfPage": canonical,
            "author": {"@type": "Organization", "name": "Mostachar (NexenFlow)"},
            "publisher": {
                "@type": "Organization",
                "name": "Mostachar",
                "url": f"{CANONICAL_BASE}/",
                "logo": {"@type": "ImageObject", "url": f"{CANONICAL_BASE}/static/icons/icon-512.png"},
            },
        },
    ]
    if guide.get("faqs"):
        schemas.append(_faq_schema(guide["faqs"]))
    has_oab_calc = slug == "offre-anormalement-basse-article-44"
    if has_oab_calc:
        schemas.append({
            "@context": "https://schema.org",
            "@type": "WebApplication",
            "name": "Calculateur Offre Anormalement Basse & Prix de Référence (Art. 44 Maroc)",
            "applicationCategory": "BusinessApplication",
            "operatingSystem": "Web",
            "url": canonical,
            "inLanguage": "fr-MA",
            "offers": {"@type": "Offer", "price": "0", "priceCurrency": "MAD"},
        })
    hreflangs: List[Tuple[str, str]] = []
    ar_slug = _FR_TO_AR_GUIDE.get(slug)
    if ar_slug:
        hreflangs = [
            ("fr-MA", canonical),
            ("ar-MA", f"{CANONICAL_BASE}/ar/guides/{ar_slug}"),
            ("x-default", canonical),
        ]
    ctx = _base_ctx(
        title=guide["title"],
        description=guide["description"],
        canonical_url=canonical,
        hreflangs=hreflangs,
        schemas=schemas,
        active_section="guides",
    )
    idx = next((i for i, g in enumerate(SEO_GUIDES) if g["slug"] == slug), 0)
    n_g = len(SEO_GUIDES)
    other_guides = [SEO_GUIDES[(idx + offset) % n_g] for offset in range(1, min(4, n_g))]
    ctx.update({
        "guide": guide,
        "other_guides": other_guides,
        "has_oab_calculator": has_oab_calc,
    })
    return templates.TemplateResponse(request, "pages/seo/guide_detail.html", ctx)


@router.api_route("/ar/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def seo_ar_home(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
):
    from src.api.main import render_quick_access_home

    return await render_quick_access_home(
        request,
        session,
        initial_lang="ar",
        ar_page=AR_PAGES[""],
        ar_guides=AR_GUIDES,
    )


@router.get("/ar/guides/{slug}", response_class=HTMLResponse)
async def seo_ar_guide_detail(request: Request, slug: str):
    guide = _AR_GUIDE_BY_SLUG.get(slug)
    if not guide:
        raise HTTPException(status_code=404, detail="الدليل غير موجود")
    canonical = f"{CANONICAL_BASE}/ar/guides/{slug}"
    fr_url = f"{CANONICAL_BASE}/guides/{guide['fr_slug']}" if guide.get("fr_slug") else None
    schemas = [
        _breadcrumb_schema([
            ("الرئيسية", f"{CANONICAL_BASE}/ar/"),
            (guide["kicker"], canonical),
        ]),
        {
            "@context": "https://schema.org",
            "@type": "Article",
            "headline": guide["h1"],
            "description": guide["description"],
            "image": [f"{CANONICAL_BASE}/og-image.png?v=20270102a"],
            "dateModified": guide["updated_at"],
            "datePublished": guide["updated_at"],
            "inLanguage": "ar-MA",
            "mainEntityOfPage": canonical,
            "author": {"@type": "Organization", "name": "Mostachar (NexenFlow)"},
            "publisher": {
                "@type": "Organization",
                "name": "Mostachar",
                "url": f"{CANONICAL_BASE}/",
                "logo": {"@type": "ImageObject", "url": f"{CANONICAL_BASE}/static/icons/icon-512.png"},
            },
        },
    ]
    if guide.get("faqs"):
        schemas.append(_faq_schema(guide["faqs"]))
    hreflangs = [("fr-MA", fr_url), ("ar-MA", canonical), ("x-default", fr_url)] if fr_url else [("ar-MA", canonical)]
    ctx = _base_ctx(
        title=guide["title"],
        description=guide["description"],
        canonical_url=canonical,
        html_lang="ar",
        html_dir="rtl",
        og_locale="ar_MA",
        hreflangs=hreflangs,
        schemas=schemas,
        active_section="ar",
    )
    ctx.update({
        "guide": guide,
        "fr_url": fr_url,
        "other_ar_guides": [g for g in AR_GUIDES if g["slug"] != slug],
    })
    return templates.TemplateResponse(request, "pages/seo/ar_guide_detail.html", ctx)


@router.get("/ar/{subpath}", response_class=HTMLResponse)
async def seo_ar_subpage(request: Request, subpath: str):
    if subpath not in AR_PAGES or subpath == "":
        raise HTTPException(status_code=404, detail="الصفحة غير موجودة")
    if subpath == "inscription":
        from src.api.routes.pages import STATIC_DIR

        return templates.TemplateResponse(
            request,
            "pages/signup.html",
            {
                "ssr_user": None,
                "active_nav": "signup",
                "initial_lang": "ar",
                "html_lang": "ar",
                "html_dir": "rtl",
                "ar_page": AR_PAGES["inscription"],
                "has_compiled_tailwind": (STATIC_DIR / "css" / "tailwind.min.css").exists(),
            },
        )
    return _render_ar_page(request, subpath)


def _render_ar_page(request: Request, key: str) -> HTMLResponse:
    page = AR_PAGES[key]
    canonical = f"{CANONICAL_BASE}{page['ar_path']}"
    fr_url = f"{CANONICAL_BASE}{page['fr_path']}"
    hreflangs = [
        ("fr-MA", fr_url),
        ("ar-MA", canonical),
        ("x-default", fr_url),
    ]
    schemas: List[Dict[str, Any]] = []
    if key == "":
        schemas.append({
            "@context": "https://schema.org",
            "@type": "SoftwareApplication",
            "name": "Mostachar — مستشار",
            "applicationCategory": "BusinessApplication",
            "operatingSystem": "Web",
            "url": canonical,
            "inLanguage": "ar-MA",
            "description": page["description"],
            "offers": {"@type": "Offer", "price": "0", "priceCurrency": "MAD"},
        })
    else:
        schemas.append(_breadcrumb_schema([
            ("الرئيسية", f"{CANONICAL_BASE}/ar/"),
            (page["h1"][:48], canonical),
        ]))
    if page.get("faqs"):
        schemas.append(_faq_schema(page["faqs"]))
    ctx = _base_ctx(
        title=page["title"],
        description=page["description"],
        canonical_url=canonical,
        html_lang="ar",
        html_dir="rtl",
        og_locale="ar_MA",
        hreflangs=hreflangs,
        schemas=schemas,
        active_section="ar",
    )
    ctx.update({"page": page, "fr_url": fr_url, "sectors": SEO_SECTORS[:6], "ar_guides": AR_GUIDES})
    return templates.TemplateResponse(request, "pages/seo/ar_page.html", ctx)
