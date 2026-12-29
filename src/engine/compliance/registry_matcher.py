"""Deterministic 3-tier document matcher & rich preparation guides (Vault / Tender-Specific / External).

Connects every row in the 4+1 Document Register to:
1. Canonical `document_type_code` (from `taxonomy.py`)
2. Tier: `VAULT` (permanent reusable), `TENDER_GEN` (1 file per piece for this AO/BDC), or `EXTERNAL` (portal/bank/OEM)
3. Electronic envelope (`env1_admin`, `env1_tech`, `env2_tech_offer`, `env3_financial`, `post_award`, `execution`, `internal`)
4. Real Vault status from `company_documents` (`PRESENT_VALID`, `EXPIRING_SOON`, `EXPIRED`, `MISSING_IN_VAULT`)
5. Exact downloadable template routes (zero misleading generic fallbacks!)
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Dict, List, Optional, Tuple


_ENVELOPE_LABELS: Dict[str, str] = {
    "env1_admin": "Env. 1 · Administratif",
    "env1_tech": "Env. 1 · Technique",
    "env2_tech_offer": "Env. 2 · Offre Technique",
    "env3_financial": "Env. 3 · Financière",
    "post_award": "Après attribution",
    "execution": "Exécution & Paiement",
    "internal": "Interne",
}

_TIER_LABELS: Dict[str, str] = {
    "VAULT": "Coffre · Permanent",
    "TENDER_GEN": "À générer · Ce marché",
    "EXTERNAL": "Externe · Portail / Tiers",
}


def _tpl(doc_type: str, label: str, portal_id: int) -> Dict[str, str]:
    return {"doc_type": doc_type, "label": label, "url": f"/api/dossier/{portal_id}/preparer/download/{doc_type}"}


def match_document_entry(doc: Dict[str, Any], *, portal_id: int = 0) -> Dict[str, Any]:
    """Deterministically classify a single register entry and attach exact guide + templates."""
    did = str(doc.get("document_id") or "").upper()
    name = str(doc.get("document_name") or "").lower()
    art = str(doc.get("legal_article") or "").lower()
    combined = f"{did.lower()} {name} {art}"

    # Helper to construct clean output
    def _res(
        *,
        code: str,
        tier: str,
        envelope: str,
        what: str,
        contents: str,
        how: str,
        trap: str,
        templates: List[Dict[str, str]],
        validity: Optional[str] = None,
        portal_url: Optional[str] = None,
        portal_label: Optional[str] = None,
    ) -> Dict[str, Any]:
        return {
            "canonical_code": code,
            "tier": tier,
            "tier_label": _TIER_LABELS[tier],
            "envelope": envelope,
            "envelope_label": _ENVELOPE_LABELS[envelope],
            "guide": {
                "what": what,
                "contents": contents,
                "how": how,
                "trap": trap,
                "validity": validity,
                "portal_url": portal_url,
                "portal_label": portal_label,
                "templates": templates,
            },
            "templates": templates,
        }

    # --- 1. Specific Offre Technique Pièces (Art. 9-E — 1 file per piece per Arrêté 1692-23 Art. 12!) ---
    if re.search(r"pi[èe]ce\s*1\b|d[ée]marche\s+et\s+m[ée]thodologie|m[ée]moire\s+technique|m[ée]thodologie", name):
        return _res(
            code="technical_offer",
            tier="TENDER_GEN",
            envelope="env2_tech_offer",
            what="Mémoire technique présentant votre compréhension du besoin, votre organisation projet et votre méthodologie d'exécution.",
            contents="Compréhension du CPS, phasage, organisation, livrables, tests/recette, transfert de compétences, dispositif éditeur et moyens mobilisés.",
            how="Téléchargez le modèle autonome pré-rempli, adaptez-le aux exigences exactes du CPS (sans copier-coller générique), exportez en PDF et signez électroniquement.",
            trap="Déposer un document commercial générique ou fusionner cette pièce avec le planning/CV (l'Arrêté 1692-23 exige 1 fichier séparé par pièce).",
            templates=[_tpl("tech_methodologie_docx", "Pièce 1 · Méthodologie DOCX", portal_id)],
            validity="Spécifique à ce marché",
        )

    if re.search(r"pi[èe]ce\s*2\b|planning\s+de\s+r[ée]alisation|chronogramme", name):
        return _res(
            code="technical_offer",
            tier="TENDER_GEN",
            envelope="env2_tech_offer",
            what="Planning détaillé des étapes, livrables, jalons de validation et ressources mobilisées.",
            contents="Phases du projet, tâches détaillées, durée (semaines/jours), dépendances, jalons de recette MO, distinction des lots/portails si applicable.",
            how="Remplissez le modèle Excel pré-structuré, vérifiez la cohérence avec le délai contractuel du CPS, puis exportez en PDF signé.",
            trap="Dépasser le délai d'exécution du CPS ou oublier les jalons de validation / recette du Maître d'Ouvrage.",
            templates=[_tpl("tech_planning_xlsx", "Pièce 2 · Planning XLSX", portal_id)],
            validity="Spécifique à ce marché",
        )

    if re.search(r"pi[èe]ce\s*3\b|note\s+sur\s+les\s+r[ée]f[ée]rences|r[ée]f[ée]rences\s+similaires", name):
        return _res(
            code="technical_reference",
            tier="TENDER_GEN",
            envelope="env2_tech_offer",
            what="Note récapitulative détaillée de vos projets similaires réalisés (distincte des attestations brutes du dossier technique).",
            contents="Client, coordonnées vérifiables, année, objet, montant, nature, fonctionnalités, technologies et durée de réalisation.",
            how="Alimentez ce tableau à partir de vos attestations du Coffre en ne retenant que les références conformes aux seuils et à la période demandée.",
            trap="Omettre les coordonnées clients ou présenter une référence hors période/domaine demandé.",
            templates=[
                _tpl("tech_references_docx", "Pièce 3 · Note Références DOCX", portal_id),
                _tpl("reference_demande_docx", "Lettre demande d'attestation", portal_id),
            ],
            validity="Références récentes (vérifier fenêtre RC)",
        )

    if re.search(r"pi[èe]ce\s*4\b|dipl[ôo]me", name):
        return _res(
            code="cv_diploma",
            tier="VAULT",
            envelope="env2_tech_offer",
            what="Copies certifiées conformes des diplômes des ressources clés proposées pour le marché.",
            contents="Diplômes d'ingénieur / Master / Licence correspondant aux profils exigés par le RC/CPS (Chef de projet, Architecte, Développeurs, etc.).",
            how="Archivez chaque diplôme certifié conforme dans le Coffre RH une seule fois, puis assemblez uniquement les profils affectés à ce marché.",
            trap="Diplômes non certifiés conformes, illisibles ou profil manquant par rapport à la liste exigée au RC.",
            templates=[],
            validity="Permanent (stocké au Coffre RH)",
        )

    if re.search(r"pi[èe]ce\s*5\b|\bcv\b|curriculum\s+vitae|liste\s+r[ée]capitulative\s+des\s+ressources", name):
        return _res(
            code="cv_diploma",
            tier="TENDER_GEN",
            envelope="env2_tech_offer",
            what="Liste récapitulative des ressources mobilisées + CV détaillés et signés par chaque intervenant ET par l'entreprise.",
            contents="Nom, profil affecté, années d'expérience (vérifier minimums RC), dates début/fin de chaque mission, technologies, tâches exécutées, double signature.",
            how="Partez du modèle normalisé (tableau de correspondance + fiches CV), complétez depuis votre bibliothèque RH et faites signer chaque CV avant scan/signature électronique.",
            trap="CV non signé par l'intéressé, dates d'expérience floues (empêchant de vérifier le minimum d'années) ou nombre de CV inférieur au minimum exigé.",
            templates=[_tpl("tech_cvs_docx", "Pièce 5 · Liste & CV DOCX", portal_id)],
            validity="À signer & actualiser pour ce marché",
        )

    if re.search(r"pi[èe]ce\s*6\b|matrice\s+de\s+certification|certifications?\s+technologique", name):
        return _res(
            code="iso_certificate",
            tier="VAULT",
            envelope="env2_tech_offer",
            what="Certificats officiels vérifiables en ligne des ressources clés + matrice récapitulative.",
            contents="Nom de la ressource, technologie certifiée, organisme éditeur officiel, numéro / lien de vérification en ligne, date d'expiration.",
            how="Complétez la matrice Excel et joignez les PDF officiels des éditeurs stockés dans votre Coffre RH.",
            trap="Certification expirée, organisme non agréé par l'éditeur ou absence de lien/code vérifiable en ligne.",
            templates=[_tpl("tech_certifs_xlsx", "Pièce 6 · Matrice Certifs XLSX", portal_id)],
            validity="Selon date d'expiration de chaque certif.",
        )

    if re.search(r"pi[èe]ce\s*7\b|attestation\s+de\s+l.?[ée]diteur|autorisation\s+constructeur|\boem\b|revendeur\s+agr", name):
        return _res(
            code="oem_authorization",
            tier="EXTERNAL",
            envelope="env2_tech_offer",
            what="Lettre officielle de l'éditeur/constructeur confirmant votre habilitation à intégrer, livrer et supporter la solution proposée.",
            contents="En-tête éditeur, référence exacte de l'AO, désignation de votre société, solution couverte, signature habilitée. (1 attestation par solution si plusieurs solutions distinctes.)",
            how="Téléchargez la lettre de demande pré-remplie et adressez-la au canal partenaire/éditeur dès que possible (délai fréquent : 3 à 10 jours ouvrés).",
            trap="Attestation générique sans référence à l'AO, non signée, ou une seule attestation alors que 2 solutions distinctes sont proposées.",
            templates=[_tpl("oem_demande_docx", "Demande attestation éditeur/OEM DOCX", portal_id)],
            validity="Spécifique à ce marché",
        )

    # --- 2. Enveloppe 1 : Dossier Administratif (Art. 9-A-1) ---
    if re.search(r"d[ée]claration\s+sur\s+l.?honneur", name):
        return _res(
            code="declaration_honneur",
            tier="TENDER_GEN",
            envelope="env1_admin",
            what="Engagement légal attestant que votre entreprise remplit les conditions de l'Art. 27 et ne fait l'objet d'aucune exclusion (Arrêté 1689-23, modèle 9-1).",
            contents="Identité légale complète (Raison sociale, ICE, RC, CNSS, IF, Taxe Pro, capital, adresse), qualité du signataire, statut juridique, 8 engagements réglementaires.",
            how="Générez le modèle 9-1 officiel pré-rempli, relisez chaque identifiant (exacte concordance avec le RC/statuts), puis signez électroniquement.",
            trap="Modèle obsolète (Décret 2013 au lieu de 2-22-431), erreur d'ICE/RC, absence de date ou de signature électronique individuelle.",
            templates=[
                _tpl("declaration_pdf", "Modèle 9-1 PDF", portal_id),
                _tpl("declaration_docx", "Modèle 9-1 DOCX", portal_id),
            ],
            validity="Spécifique à ce marché",
        )

    if re.search(r"pouvoirs|procuration|d[ée]l[ée]gation\s+de\s+pouvoir|statuts", name):
        return _res(
            code="procuration_pouvoirs",
            tier="VAULT",
            envelope="env1_admin",
            what="Preuve juridique que la personne qui signe et dépose l'offre a le pouvoir d'engager la société.",
            contents="Extrait des statuts et/ou PV d'AG/nomination (personne morale) + procuration légalisée en cas de délégation à un tiers.",
            how="Conservez les statuts et le PV de nomination dans le Coffre permanent. Si un salarié/tiers signe, utilisez le modèle de procuration à légaliser.",
            trap="Oublier le PV de renouvellement du gérant ou déposer une procuration non légalisée.",
            templates=[_tpl("procuration_docx", "Modèle Procuration / Pouvoirs DOCX", portal_id)],
            validity="Permanent (MAJ si changement de gérance)",
        )

    if re.search(r"cautionnement\s+provisoire|r[ée]c[ée]piss[ée]\s+du\s+cautionnement", name):
        return _res(
            code="cautionnement_provisoire",
            tier="EXTERNAL",
            envelope="env1_admin",
            what="Garantie financière temporaire exigée pour soumissionner — à constituer OBLIGATOIREMENT de manière dématérialisée via le portail si le RC l'impose.",
            contents="Montant exact indiqué dans l'Avis/RC, référence de l'AO, dénomination de l'acheteur public, émission par banque agréée via flux dématérialisé.",
            how="Téléchargez la lettre de demande bancaire pré-remplie, transmettez-la à votre banque partenaire, puis rattachez la caution dématérialisée sur marchespublics.gov.ma.",
            trap="Constituer une caution papier hors portail (= ÉLIMINATION immédiate quand la dématérialisation est exigée) ou erreur sur le montant/numéro d'AO.",
            templates=[_tpl("caution_banque_docx", "Demande Caution Banque DOCX", portal_id)],
            validity="Valable pendant la durée de validité des offres",
            portal_url="https://www.marchespublics.gov.ma",
            portal_label="Portail des Marchés Publics (e-caution)",
        )

    if re.search(r"groupement|convention\s+constitutive", name):
        return _res(
            code="convention_groupement",
            tier="TENDER_GEN",
            envelope="env1_admin",
            what="Convention constitutive de groupement (conjoint ou solidaire) exigée uniquement si vous soumissionnez à plusieurs entreprises (Art. 150 Décret 2-22-431).",
            contents="Objet, nature (conjoint/solidaire), mandataire désigné, durée, comptes bancaires, répartition précise des prestations/montants.",
            how="Complétez le modèle avec tous les cotraitants, faites signer chaque membre légalement habilité et insérez-la dans l'Enveloppe 1.",
            trap="Absence de désignation du mandataire ou omission du compte bancaire/répartition.",
            templates=[_tpl("convention_groupement_docx", "Convention Groupement DOCX", portal_id)],
            validity="Spécifique à ce marché (si groupement)",
        )

    if re.search(r"dossier\s+administratif", name) and "compl" not in name:
        return _res(
            code="declaration_honneur",
            tier="TENDER_GEN",
            envelope="env1_admin",
            what="Regroupement des pièces d'identité légale, pouvoirs, déclaration sur l'honneur et caution provisoire (Art. 9-A-1).",
            contents="Pouvoirs du signataire, Déclaration sur l'honneur (modèle 9-1), Cautionnement provisoire dématérialisé, plus pièces de statut si applicables.",
            how="Chaque pièce doit être insérée individuellement et signée électroniquement dans l'Enveloppe 1 (Arrêté 1692-23 Art. 12).",
            trap="Fusionner toutes les pièces en un seul PDF alors que le portail/RC demande un dépôt individuel.",
            templates=[
                _tpl("declaration_pdf", "Modèle 9-1 PDF", portal_id),
                _tpl("procuration_docx", "Procuration DOCX", portal_id),
                _tpl("caution_banque_docx", "Demande Caution DOCX", portal_id),
                _tpl("etat_pieces_docx", "État des pièces DOCX", portal_id),
            ],
        )

    # --- 3. Enveloppe 1 : Dossier Technique & Pièces contractuelles (Art. 9-B / C / D) ---
    if re.search(r"dossier\s+technique|attestations?\s+de\s+r[ée]f[ée]rence", name):
        return _res(
            code="technical_reference",
            tier="VAULT",
            envelope="env1_tech",
            what="Note sur les moyens humains et techniques + attestations de bonne exécution délivrées par des clients publics ou privés (Art. 9-B).",
            contents="Vérifier les seuils exacts du RC (nombre min., montant individuel, montant cumulé, années). Chaque attestation indique : nature, montant, année, nom/qualité du signataire, appréciation.",
            how="Stockez vos attestations signées dans le Coffre permanent. Utilisez le courrier de demande pour obtenir de nouvelles attestations auprès de vos clients satisfaits.",
            trap="Attestation sans montant, sans appréciation, sans qualité du signataire ou hors période exigée.",
            templates=[
                _tpl("tech_references_docx", "Note Références DOCX", portal_id),
                _tpl("reference_demande_docx", "Demande d'attestation client DOCX", portal_id),
                _tpl("technique_docx", "Dossier Technique complet DOCX", portal_id),
            ],
            validity="Permanent (filtrer selon période exigée au RC)",
        )

    if re.search(r"\bcps\b|cahier\s+des\s+prescriptions|\brc\b|r[èe]glement\s+de\s+la\s+consultation|additif", name):
        return _res(
            code="cps_rc_signed",
            tier="TENDER_GEN",
            envelope="env1_tech",
            what="Pièce contractuelle officielle publiée par l'acheteur à retourner paraphée et signée (« lu et accepté »).",
            contents="Dernière version publiée sur marchespublics.gov.ma intégrant impérativement tous les additifs/rectificatifs éventuels.",
            how="Téléchargez la version exacte du dossier DCE (onglet Pièces), ajoutez la mention « lu et accepté » si exigée, puis signez électroniquement le PDF.",
            trap="Signer une ancienne version avant un additif, modifier une clause du CPS/RC ou oublier le paraphe/signature électronique.",
            templates=[_tpl("etat_pieces_docx", "État des pièces DOCX", portal_id)],
            validity="Spécifique à ce marché",
        )

    # --- 4. Enveloppe 3 : Offre Financière (Art. 9-F / BDC Devis) ---
    if re.search(r"acte\s+d.?engagement", name):
        return _res(
            code="acte_engagement",
            tier="TENDER_GEN",
            envelope="env3_financial",
            what="Engagement financier officiel et irrévocable fixant le montant global HT, TVA et TTC en chiffres ET en toutes lettres.",
            contents="Partie A (Administration), Partie B (Concurrent), montant HT/TVA/TTC exact, montant en lettres, RIB, délai d'exécution et validité d'offre.",
            how="Vérifiez vos prix dans le BPDE, générez l'Acte d'engagement synchronisé, contrôlez chiffres vs lettres puis signez électroniquement.",
            trap="Écart entre le total en chiffres et en lettres, ou entre l'Acte d'engagement et le BPDE.",
            templates=[
                _tpl("acte_pdf", "Acte d'engagement PDF", portal_id),
                _tpl("acte_docx", "Acte d'engagement DOCX", portal_id),
            ],
            validity="Spécifique à ce marché",
        )

    if re.search(r"bpde|bpu|bordereau\s+des\s+prix|d[ée]tail\s+estimatif|devis\s+chiffr", name):
        return _res(
            code="bpde",
            tier="TENDER_GEN",
            envelope="env3_financial",
            what="Tableau officiel détaillant les prix unitaires HT et montants totaux par ligne (exacte conformité aux quantités et unités de l'acheteur).",
            contents="N° de prix, désignation exacte, unité, quantité inchangée, PU HT, sous-total HT, total HT, TVA par taux et total TTC.",
            how="Générez l'Excel/PDF synchronisé depuis votre simulation, ne modifiez jamais les désignations/quantités, puis signez électroniquement.",
            trap="Quantité modifiée, ligne vide ou omission de prix unitaire (= offre écartée).",
            templates=[
                _tpl("devis_xlsx", "BPDE / Devis XLSX", portal_id),
                _tpl("devis_pdf", "Devis Officiel PDF", portal_id),
                _tpl("devis_docx", "Devis Officiel DOCX", portal_id),
            ],
            validity="Spécifique à ce marché",
        )

    if re.search(r"signature\s+[ée]lectronique", name):
        return _res(
            code="esign_certificate_meta",
            tier="VAULT",
            envelope="env1_admin",
            what="Certificat de signature électronique qualifié (ex. Barid e-Sign / Token) indispensable pour signer chaque pièce déposée sur le portail.",
            contents="Certificat valide au nom du représentant légal ou du mandataire habilité + clé cryptographique fonctionnelle.",
            how="Testez votre token et la date d'expiration au moins 48h avant la clôture du marché sur marchespublics.gov.ma.",
            trap="Certificat expiré le jour du dépôt ou au nom d'une personne sans pouvoir de signature.",
            templates=[],
            validity="Renouvelable (1 à 3 ans — alerte J-30)",
            portal_url="https://www.marchespublics.gov.ma",
            portal_label="Tester sur marchespublics.gov.ma",
        )

    # --- 5. Après Attribution (Art. 43 / Art. 15 / CPS) ---
    if re.search(r"attestation\s+fiscale|r[ée]gularit[ée]\s+fiscale", name):
        return _res(
            code="attestation_fiscale",
            tier="EXTERNAL",
            envelope="post_award",
            what="Attestation officielle de la DGI / Percepteur certifiant une situation fiscale régulière (exigée de l'attributaire pressenti, Art. 43).",
            contents="Mention de l'activité imposée, date d'émission < 1 an, cachet / QR code vérifiable DGI.",
            how="Téléchargez-la en ligne sur le portail Simpl-DGI (`tax.gov.ma`) et archivez-la immédiatement dans votre Coffre permanent.",
            trap="Attestation > 1 an à la date de production ou activité mentionnée incohérente avec l'objet du marché.",
            templates=[],
            validity="Moins d'1 an (renouvellement annuel)",
            portal_url="https://www.tax.gov.ma",
            portal_label="Portail DGI / Simpl",
        )

    if re.search(r"attestation\s+cnss|s[ée]curit[ée]\s+sociale", name):
        return _res(
            code="attestation_cnss",
            tier="EXTERNAL",
            envelope="post_award",
            what="Attestation officielle de la CNSS certifiant une situation sociale régulière (exigée de l'attributaire pressenti, Art. 43).",
            contents="Numéro d'affiliation CNSS, date d'émission < 1 an, code de vérification en ligne.",
            how="Générez-la instantanément via `damancom.ma` (ou `cnss.ma`) et archivez-la dans votre Coffre permanent.",
            trap="Attestation expirée (> 1 an) ou cotisations impayées bloquant l'émission.",
            templates=[],
            validity="Moins d'1 an (renouvellement annuel)",
            portal_url="https://www.damancom.ma",
            portal_label="Portail Damancom / CNSS",
        )

    if re.search(r"mod[èe]le\s*9|registre\s+(?:de|du)\s+commerce|immatriculation.*commerce", name):
        return _res(
            code="rc_modele_9",
            tier="EXTERNAL",
            envelope="post_award",
            what="Extrait officiel du Registre du Commerce (Modèle 9) attestant l'immatriculation active et les dirigeants déclarés.",
            contents="Numéro RC, ville/tribunal, dénomination, capital, objet social, gérant(s) / administrateurs.",
            how="Retirez un Modèle 9 récent auprès du Tribunal de Commerce ou via DirectInfo / OMPIC, puis archivez-le dans le Coffre.",
            trap="Modèle trop ancien ou objet social/gérant ne correspondant plus aux statuts actuels.",
            templates=[],
            validity="Recommandé < 3 mois (archiver au Coffre)",
            portal_url="https://www.directinfo.ma",
            portal_label="DirectInfo / OMPIC",
        )

    if re.search(r"cautionnement\s+d[ée]finitif", name):
        return _res(
            code="cautionnement_definitif",
            tier="EXTERNAL",
            envelope="post_award",
            what="Garantie de bonne exécution (généralement 3% du montant initial du marché) exigée après notification de l'approbation.",
            contents="Montant exact (3% du marché TTC), référence du marché approuvé, banque agréée / flux dématérialisé.",
            how="Envoyez le courrier de demande pré-rempli à votre banque et demandez en parallèle la mainlevée de la caution provisoire.",
            trap="Dépasser le délai légal de constitution (généralement 20 jours après notification de l'approbation).",
            templates=[_tpl("caution_definitive_docx", "Demande Caution Définitive & Mainlevée DOCX", portal_id)],
            validity="Jusqu'à réception définitive",
        )

    if re.search(r"assurance", name):
        return _res(
            code="assurance_rc_pro",
            tier="EXTERNAL",
            envelope="post_award",
            what="Attestations d'assurances couvrant les risques professionnels, accidents du travail et responsabilité civile liés à l'exécution (CPS Art. 14).",
            contents="Police active, période couverte ≥ durée d'exécution, garanties conformes au CPS (AT, RC Pro, TRC si travaux).",
            how="Archivez vos attestations annuelles au Coffre. Si le CPS exige une police spécifique au marché, envoyez la demande pré-remplie à votre courtier.",
            trap="Police arrivant à échéance avant la fin d'exécution du marché ou plafond insuffisant.",
            templates=[_tpl("assurance_execution_docx", "Demande Assurance Courtier DOCX", portal_id)],
            validity="Annuel / durée du marché",
        )

    if re.search(r"confidentialit[ée]|\bnda\b", name):
        return _res(
            code="cps_rc_signed",
            tier="TENDER_GEN",
            envelope="post_award",
            what="Engagement de confidentialité et non-divulgation (ex. CPS Annexe 1) protégeant les données et systèmes de l'Administration.",
            contents="Raison sociale, représentant légal, engagement de non-stockage cloud sensible (si applicable), date, signature et cachet.",
            how="Complétez l'annexe exacte du CPS (ou ce modèle pré-rempli), faites signer par le représentant légal et les intervenants concernés.",
            trap="Omettre la signature individuelle des intervenants quand le CPS l'exige.",
            templates=[_tpl("engagement_confidentialite_docx", "Engagement Confidentialité DOCX", portal_id)],
            validity="Durée du marché + post-contrat",
        )

    if re.search(r"confirmation\s+[ée]lectronique.*24h", name):
        return _res(
            code="devis_bdc",
            tier="EXTERNAL",
            envelope="post_award",
            what="Validation obligatoire sur marchespublics.gov.ma dans les 24h lorsqu'un BDC électronique est classé 1er (Arrêté 1692-23 Art. 45).",
            contents="Accusé de confirmation électronique émis depuis le compte entreprise sur le portail.",
            how="Surveillez la boîte email et le portail dès la clôture ; confirmez immédiatement pour éviter le basculement vers le 2e classé.",
            trap="Délai dépassé (> 24h ouvrées) = perte automatique du BDC.",
            templates=[],
            validity="24h après classement",
            portal_url="https://www.marchespublics.gov.ma",
            portal_label="Confirmer sur marchespublics.gov.ma",
        )

    if re.search(r"bon\s+de\s+commande.*notifi|march[ée]\s+notifi", name):
        return _res(
            code="devis_bdc",
            tier="EXTERNAL",
            envelope="post_award",
            what="Acte contractuel officiel signé et notifié par l'acheteur public déclenchant le démarrage du délai d'exécution.",
            contents="Numéro de marché/BC, montant exact validé, date de notification, ordre de service éventuel.",
            how="Archiver dans le dossier du marché dès réception — ne jamais engager de lourdes dépenses avant notification écrite.",
            trap="Livrer ou démarrer avant réception du BC/OS officiel.",
            templates=[],
            validity="Base contractuelle d'exécution",
        )

    # --- 6. Exécution, Réception & Paiement ---
    if re.search(r"bon\s+de\s+livraison|\bbl\b", name):
        return _res(
            code="bon_livraison",
            tier="TENDER_GEN",
            envelope="execution",
            what="Preuve matérielle de livraison conforme des fournitures/livrables signée et cachetée par le bénéficiaire.",
            contents="N° BC/Marché, désignations & quantités exactes livrées, date, lieu, nom/qualité/cachet du réceptionnaire, case réserves.",
            how="Générez le BL Excel pré-rempli avec les lignes exactes du BPDE, imprimez en 2 exemplaires et faites signer/cacheter à la remise.",
            trap="BL sans date, sans cachet de l'établissement ou libellés différents du BPDE.",
            templates=[_tpl("bon_livraison_xlsx", "Bon de Livraison XLSX", portal_id)],
            validity="À émettre à chaque livraison",
        )

    if re.search(r"facture", name):
        return _res(
            code="facture",
            tier="TENDER_GEN",
            envelope="execution",
            what="Facture réglementaire conforme à l'Art. 145 du CGI permettant le mandatement et le paiement par la TGR/trésorerie.",
            contents="N° facture séquentiel, date, ICE/IF/RC/CNSS/TP, RIB, N° marché/BC, lignes HT, décomposition TVA, TTC en chiffres et lettres.",
            how="Utilisez le modèle Excel pré-rempli, vérifiez que chaque montant correspond exactement au BL et au PV de réception.",
            trap="Omission d'ICE ou RIB, erreur de TVA ou incohérence avec les quantités réceptionnées (rejet trésorerie).",
            templates=[_tpl("facture_proforma_xlsx", "Facture Conforme XLSX", portal_id)],
            validity="À émettre après réception/service fait",
        )

    if re.search(r"pv\s+de\s+r[ée]ception|service\s+fait|r[ée]ception\s+(?:provisoire|d[ée]finitive)", name):
        return _res(
            code="pv_reception",
            tier="TENDER_GEN",
            envelope="execution",
            what="Procès-verbal officiel attestant la conformité des travaux/livrables (déclenche la facturation et le délai de garantie).",
            contents="N° marché/BC, nature de la réception (provisoire/définitive), date, membres commission, conformité ou réserves, signatures.",
            how="Préparez le projet de PV pré-rempli pour accélérer la validation auprès du Maître d'Ouvrage.",
            trap="Absence de PV daté = impossible de lancer le délai légal de paiement ou la mainlevée de retenue de garantie.",
            templates=[_tpl("pv_reception_docx", "Projet PV de Réception DOCX", portal_id)],
            validity="À établir à chaque jalon / clôture",
        )

    # --- 7. Fallback honnête (ZERO faux modèle Devis/Déclaration !) ---
    if re.search(r"agent|carte\s+pro", name):
        return _res(
            code="agent_carte_pro",
            tier="TENDER_GEN",
            envelope="post_award",
            what="Liste nominative des agents affectés avec justificatifs réglementaires (CNSS, carte pro, casier judiciaire si exigé).",
            contents="Nom, CIN, N° CNSS, poste, site d'affectation, date d'entrée.",
            how="Utilisez le modèle pré-rempli et joignez les pièces RH correspondantes.",
            trap="Agent non déclaré à la CNSS ou affecté sans carte pro valide.",
            templates=[_tpl("agent_list_docx", "Liste Nominative Agents DOCX", portal_id)],
        )

    # True external / unknown doc fallback: honest guide, NO wrong templates
    is_post_or_exec = str(doc.get("document_category") or "") in ("after_award", "delivery_acceptance_payment")
    return _res(
        code="tender_working_doc",
        tier="EXTERNAL" if is_post_or_exec else "TENDER_GEN",
        envelope="execution" if str(doc.get("document_category") or "") == "delivery_acceptance_payment" else ("post_award" if is_post_or_exec else "env1_tech"),
        what="Pièce spécifique demandée dans les clauses du présent dossier.",
        contents="Relire exactement la clause source indiquée ci-dessus pour confirmer la forme, les mentions obligatoires et l'autorité émettrice.",
        how="Télécharger le modèle officiel du RC/CPS s'il est annexé, sinon préparer un PDF daté et signé électroniquement.",
        trap="Pièce incomplète, non signée ou non conforme à l'intitulé exact du RC/CPS.",
        templates=[],
    )


def enrich_documentation_register_with_tiers(
    documentation: Optional[Dict[str, Any]],
    *,
    portal_id: int,
    vault_docs: Optional[List[Dict[str, Any]]] = None,
    allowed_sensitivities: Optional[set] = None,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Enrich every document entry in the 4+1 register with tier, envelope, guide, templates, and live Vault status."""
    from src.engine.compliance.taxonomy import get_sensitivity_for_doc_type, normalize_sensitivity

    reg = dict(documentation or {})
    if not reg:
        return reg
    ref_today = today or date.today()
    norm_allowed = {normalize_sensitivity(s) for s in allowed_sensitivities} if allowed_sensitivities is not None else None

    # Build Vault lookup by canonical document_type_code (keep best status if multiple versions)
    vault_by_code: Dict[str, Dict[str, Any]] = {}
    for vd in (vault_docs or []):
        code = str(vd.get("document_type_code") or "").strip()
        if not code:
            continue
        exp = vd.get("expiry_date")
        exp_date: Optional[date] = None
        if isinstance(exp, date):
            exp_date = exp
        elif isinstance(exp, str) and len(exp) >= 10:
            try:
                exp_date = date.fromisoformat(exp[:10])
            except ValueError:
                exp_date = None
        v_status = str(vd.get("verification_status") or "pending_review").lower()
        if exp_date and exp_date < ref_today:
            st = "EXPIRED"
        elif v_status in ("rejected", "invalid"):
            st = "EXPIRED"
        elif v_status not in ("confirmed", "verified"):
            st = "AWAITING_VERIFICATION"
        elif exp_date and (exp_date - ref_today).days <= 30:
            st = "EXPIRING_SOON"
        else:
            st = "PRESENT_VALID"

        doc_sens = normalize_sensitivity(vd.get("sensitivity_level") or get_sensitivity_for_doc_type(code))
        is_restricted = norm_allowed is not None and doc_sens not in norm_allowed

        prev = vault_by_code.get(code)
        rank = {"PRESENT_VALID": 4, "EXPIRING_SOON": 3, "AWAITING_VERIFICATION": 2, "EXPIRED": 1}
        if prev is None or rank.get(st, 0) > rank.get(prev["status"], 0):
            vault_by_code[code] = {
                "id": None if is_restricted else (str(vd.get("id")) if vd.get("id") else None),
                "status": st,
                "verification_status": v_status,
                "sensitivity_level": doc_sens,
                "access_restricted": is_restricted,
                "title": None if is_restricted else vd.get("title"),
                "expiry_date": exp_date.isoformat() if exp_date else None,
            }

    summary = {
        "vault_total": 0,
        "vault_present": 0,
        "vault_pending": 0,
        "vault_missing": 0,
        "vault_expired": 0,
        "tender_gen_total": 0,
        "external_total": 0,
    }

    for key in (
        "submission_documents",
        "conditional_eligibility_documents",
        "after_award_documents",
        "delivery_acceptance_payment_documents",
        "internal_pre_sales_documents",
    ):
        items = reg.get(key)
        if not isinstance(items, list):
            continue
        enriched_list: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            m = match_document_entry(item, portal_id=int(portal_id))
            out = dict(item)
            out["canonical_code"] = m["canonical_code"]
            out["tier"] = m["tier"]
            out["tier_label"] = m["tier_label"]
            out["envelope"] = m["envelope"]
            out["envelope_label"] = m["envelope_label"]
            out["guide"] = m["guide"]
            out["templates"] = m["templates"]

            default_sens = get_sensitivity_for_doc_type(m["canonical_code"])
            vinfo = vault_by_code.get(m["canonical_code"])
            # Check vault status for VAULT items AND external reusable docs (fiscale, cnss, modele 9, assurances)
            checks_vault = m["tier"] == "VAULT" or m["canonical_code"] in (
                "attestation_fiscale",
                "attestation_cnss",
                "rc_modele_9",
                "assurance_rc_pro",
                "technical_reference",
                "esign_certificate_meta",
            )
            if checks_vault:
                if vinfo:
                    out["vault_status"] = vinfo["status"]
                    out["vault_expiry_date"] = vinfo["expiry_date"]
                    out["vault_doc_title"] = vinfo["title"]
                    out["matched_vault_doc_id"] = vinfo["id"]
                    out["vault_verification_status"] = vinfo["verification_status"]
                    out["vault_sensitivity_level"] = vinfo["sensitivity_level"]
                    out["access_restricted"] = vinfo["access_restricted"]
                else:
                    out["vault_status"] = "MISSING_IN_VAULT"
                    out["vault_expiry_date"] = None
                    out["vault_doc_title"] = None
                    out["matched_vault_doc_id"] = None
                    out["vault_verification_status"] = None
                    out["vault_sensitivity_level"] = default_sens
                    out["access_restricted"] = bool(norm_allowed is not None and default_sens not in norm_allowed)
            else:
                out["vault_status"] = "NOT_APPLICABLE"
                out["matched_vault_doc_id"] = None
                out["vault_sensitivity_level"] = default_sens
                out["access_restricted"] = False

            if m["tier"] == "VAULT":
                summary["vault_total"] += 1
                if out["vault_status"] == "PRESENT_VALID":
                    summary["vault_present"] += 1
                elif out["vault_status"] == "AWAITING_VERIFICATION":
                    summary["vault_pending"] += 1
                elif out["vault_status"] in ("EXPIRED", "EXPIRING_SOON"):
                    summary["vault_expired"] += 1
                else:
                    summary["vault_missing"] += 1
            elif m["tier"] == "TENDER_GEN":
                summary["tender_gen_total"] += 1
            else:
                summary["external_total"] += 1

            enriched_list.append(out)
        reg[key] = enriched_list

    reg["tier_summary"] = summary
    return reg
