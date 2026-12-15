"""Read-only sampler to build `tests/fixtures/art91_gold_set.jsonl` (~200 stratified BDCs)."""
from __future__ import annotations

import asyncio
from collections import defaultdict
import json
from pathlib import Path
import random
import sys
from typing import Any, Dict, List

from sqlalchemy import desc, select

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.database.session import async_session_factory  # noqa: E402
from src.engine.art91_mapping import (  # noqa: E402
    ART91_MAPPING_VERSION,
    load_art91_mappings,
    match_annexe4_signals,
)
from src.models.tender import Award, LineItem, Tender  # noqa: E402

GOLD_PATH = REPO_ROOT / "tests" / "fixtures" / "art91_gold_set.jsonl"

CURATED_VERIFIED_TRAPS: List[Dict[str, Any]] = [
    {
        "id": "curated_01_it_materiel",
        "title": "Achat de micro-datacenter et baie informatique",
        "detail": "",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_it_materiel",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_02_it_pc",
        "title": "Acquisition d'ordinateurs portables et onduleurs",
        "detail": "",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_it_logiciels",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_03_papeterie_logo_trap",
        "title": "Achat de fourniture de bureau",
        "detail": "Coffret VIP personnalisé avec impression de logo | Ramettes papier A4",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_bureau_papeterie",
        "label_status": "verified",
        "bucket": "curated_trap",
    },
    {
        "id": "curated_04_pause_sable_trap",
        "title": "Pause café pour séminaire institutionnel",
        "detail": "Assortiment biscuit sablé et thé à la menthe",
        "main_category": "Services",
        "prestation_type": None,
        "expected_code": "annexe4_serv_impression_evenementiel",
        "label_status": "verified",
        "bucket": "curated_trap",
    },
    {
        "id": "curated_05_registre_couverture_trap",
        "title": "IMPRESSION DE REGISTRES ET DE CAHIERS",
        "detail": "Registre A4 couverture cartonnée et reliure dos toilé",
        "main_category": "Services",
        "prestation_type": None,
        "expected_code": "annexe4_serv_impression_evenementiel",
        "label_status": "verified",
        "bucket": "curated_trap",
    },
    {
        "id": "curated_06_pehd_travaux_trap",
        "title": "Fourniture de tuyaux en polyéthylène haute densité (PEHD) destinés aux travaux d'entretien",
        "detail": "Tuyau PEHD PN16 DN63",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_materiaux_outillage",
        "label_status": "verified",
        "bucket": "curated_trap",
    },
    {
        "id": "curated_07_gros_oeuvre",
        "title": "Travaux d'entretien et de réparation du laboratoire régional",
        "detail": "GROS ŒUVRE - REVETEMENT Démolition de cloisons | Rénovation peinture et plomberie",
        "main_category": "Travaux",
        "prestation_type": None,
        "expected_code": "annexe4_trav_amenagement_entretien",
        "label_status": "verified",
        "bucket": "curated_trap",
    },
    {
        "id": "curated_08_clim_maint",
        "title": "Travaux de remise à niveau de l'installation de la machine frigorifique de la fabrique de glace",
        "detail": "Remplacement du régulateur de capacité et capteur de pression",
        "main_category": "Services",
        "prestation_type": None,
        "expected_code": "annexe4_serv_entretien_clim_elec",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_09_ascenseur_maint_vs_pose",
        "title": "Entretien annuel et maintenance préventive ascenseur",
        "detail": "Visite mensuelle et dépannage 24/7",
        "main_category": "Services",
        "prestation_type": None,
        "expected_code": "annexe4_serv_entretien_clim_elec",
        "label_status": "verified",
        "bucket": "curated_trap",
    },
    {
        "id": "curated_10_ascenseur_pose",
        "title": "Fourniture et pose d'ascenseurs et système de sécurité incendie",
        "detail": "Dépose ancien appareil, installation cabine 8 personnes et SSI",
        "main_category": "Travaux",
        "prestation_type": None,
        "expected_code": "annexe4_trav_equipements_techniques",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_11_videosurveillance_install",
        "title": "Travaux d'installation et de mise en service d'un système de vidéo surveillance",
        "detail": "Enregistreur NVR XVR 4CH | Caméra 5MP | Disque dur 2TB",
        "main_category": "Travaux",
        "prestation_type": None,
        "expected_code": "annexe4_trav_equipements_techniques",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_12_vehicule_repair",
        "title": "Entretien et réparation des véhicules de service",
        "detail": "Vidange moteur, filtres à huile, plaquettes de frein",
        "main_category": "Services",
        "prestation_type": None,
        "expected_code": "annexe4_serv_entretien_vehicules",
        "label_status": "verified",
        "bucket": "curated_trap",
    },
    {
        "id": "curated_13_copieur_repair",
        "title": "Entretien et réparation du matériel de bureau",
        "detail": "Réparation du Photocopieur Canon IR 2425 et remplacement tambour",
        "main_category": "Services",
        "prestation_type": None,
        "expected_code": "annexe4_serv_entretien_mobilier_bureau",
        "label_status": "verified",
        "bucket": "curated_trap",
    },
    {
        "id": "curated_14_espaces_verts_achat_macro",
        "title": "Achat d'arbres et de plantes",
        "detail": "Ficus Retusa Nitida hauteur 2,20 à 2,60 m",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_trav_espaces_verts",
        "label_status": "verified",
        "bucket": "curated_macro_mismatch",
    },
    {
        "id": "curated_15_hors_champ_affermage",
        "title": "Affermage et exploitation du marché de gros et abattoir communal",
        "detail": "Redevance annuelle d'occupation du domaine public",
        "main_category": "Services",
        "prestation_type": None,
        "expected_code": "hors_champ_affermage_concession",
        "label_status": "verified",
        "bucket": "curated_hors_champ",
    },
    {
        "id": "curated_16_ledit_boundary_unres",
        "title": "Dossier administratif ledit marché",
        "detail": "Achat de divers articles non précisés",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "unresolved",
        "label_status": "verified",
        "bucket": "curated_trap_unres",
    },
    {
        "id": "curated_17_mobilier",
        "title": "Achat de mobilier de bureau et armoires métalliques",
        "detail": "Bureau direction et fauteuil ergonomique",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_mobilier",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_18_carburants",
        "title": "Fourniture de gasoil et lubrifiants pour flotte",
        "detail": "Vignettes carburant et huile moteur 10W40",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_carburants",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_19_medicaments",
        "title": "Fournitures de consommables médicaux et réactifs de laboratoire",
        "detail": "Réactif HBsAg et tubes prélèvement sous vide",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_medicaments_reactifs",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_20_hygiene",
        "title": "Achat de produits désinfectants et détergents",
        "detail": "Eau de javel, pecticides et gel hydroalcoolique",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_hygiene_desinfection",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_21_habillement",
        "title": "Fourniture de tenues de travail et chaussures de sécurité",
        "detail": "Blouse de travail et gilet haute visibilité",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_habillement",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_22_pieces_auto",
        "title": "Achat de pièces de rechange pour véhicules et engins",
        "detail": "Kit embrayage, batterie 12V et pneumatiques",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_pieces_auto",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_23_denrees",
        "title": "Acquisition de denrées alimentaires pour cantine",
        "detail": "Huile de table, farine, sucre et lentilles",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_denrees_alimentaires",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_24_vehicules_achat",
        "title": "Acquisition de véhicule utilitaire et ambulance",
        "detail": "Fourgonnette diesel équipée ambulance type B",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_vehicules_engins",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_25_cuisine",
        "title": "Achat de matériel de cuisine",
        "detail": "Bouilloire électrique, cuisinière et réfrigérateur",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_cuisine_electromenager",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_26_indus_eclairage",
        "title": "Achat de matériel d'éclairage public LED",
        "detail": "Lampadaire solaire LED 100W et candélabre galvanisé",
        "main_category": "Fournitures",
        "prestation_type": None,
        "expected_code": "annexe4_fourn_equipements_techniques_industriels",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_27_maint_it",
        "title": "Maintenance du matériel informatique et infogérance",
        "detail": "Assistance applicative annuelle et entretien serveurs",
        "main_category": "Services",
        "prestation_type": None,
        "expected_code": "annexe4_serv_entretien_it",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_28_nettoyage",
        "title": "Prestation de nettoyage des locaux et gardiennage",
        "detail": "Agents d'entretien et vigiles de sécurité 24h/24",
        "main_category": "Services",
        "prestation_type": None,
        "expected_code": "annexe4_serv_nettoyage_gardiennage",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_29_sante_analyses",
        "title": "Analyses médicales au profit des détenus",
        "detail": "Bilan biologique complet et sérologie",
        "main_category": "Services",
        "prestation_type": None,
        "expected_code": "annexe4_serv_sante_analyses",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_30_etudes_formation",
        "title": "Mission d'AMOA et élaboration des études techniques",
        "detail": "Formation des cadres et conduite du changement",
        "main_category": "Services",
        "prestation_type": None,
        "expected_code": "annexe4_serv_etudes_conseil_formation",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_31_transport",
        "title": "Acquisition de billet d'avion pour missions",
        "detail": "Transport aérien aller-retour Casablanca-Paris",
        "main_category": "Services",
        "prestation_type": None,
        "expected_code": "annexe4_serv_transport_courrier",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_32_voirie_vrd",
        "title": "Travaux de VRD, voirie et assainissement liquide",
        "detail": "Pose de conduites d'eau potable et élargissement chaussée",
        "main_category": "Travaux",
        "prestation_type": None,
        "expected_code": "annexe4_trav_vrd_eau_genie_civil",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
    {
        "id": "curated_33_voirie_entretien",
        "title": "Travaux d'entretien et de réparation des voies, réseaux et ouvrages",
        "detail": "Rebouchage nids de poule et curage des regards",
        "main_category": "Travaux",
        "prestation_type": None,
        "expected_code": "annexe4_trav_voirie_reseaux",
        "label_status": "verified",
        "bucket": "curated_verified",
    },
]


async def _fetch_bdc_sample(limit_scan: int = 2500) -> List[Dict[str, Any]]:
    load_art91_mappings.cache_clear()
    cat = load_art91_mappings()["annexe4_catalog"]

    async with async_session_factory() as s:
        stmt = (
            select(Award, Tender.main_category, Tender.prestation_type)
            .outerjoin(Tender, Award.tender_id == Tender.portal_id)
            .where(Award.source_category == "bdc")
            .order_by(desc(Award.published_at))
            .limit(limit_scan)
        )
        rows = (await s.execute(stmt)).all()
        tender_ids = sorted({a.tender_id for a, _, _ in rows if a.tender_id is not None})
        items_by_tid: Dict[int, List[str]] = defaultdict(list)
        if tender_ids:
            li_stmt = (
                select(LineItem.tender_id, LineItem.designation, LineItem.technical_specs)
                .where(LineItem.tender_id.in_(tender_ids))
                .order_by(LineItem.tender_id, LineItem.item_order)
            )
            for tid, desig, specs in (await s.execute(li_stmt)).all():
                txt = " ".join(p for p in (desig or "", specs or "") if p).strip()
                if txt:
                    items_by_tid[int(tid)].append(txt[:200])

    rng = random.Random(42)
    by_code: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    macro_mismatches: List[Dict[str, Any]] = []
    unresolved_rows: List[Dict[str, Any]] = []

    seen_titles: set[str] = set()
    for award, main_cat, prest_type in rows:
        title = (award.title_raw or "").strip()
        if not title or title.lower() in seen_titles:
            continue
        seen_titles.add(title.lower())
        detail = " | ".join(items_by_tid.get(int(award.tender_id), [])[:8])[:1200]
        combined = f"{title} {detail}".strip()
        m = match_annexe4_signals(combined, cat, macro_category_hint=main_cat, title_text=title)
        rec = {
            "id": str(award.id),
            "title": title,
            "detail": detail,
            "main_category": main_cat or "",
            "prestation_type": prest_type or "",
            "amount_ttc": float(award.amount_ttc or 0),
            "baseline_v6_code": m["code"] if m else "unresolved",
            "baseline_v6_score": m["score"] if m else 0,
            "baseline_v6_signals": m["matched_signals"] if m else [],
            "expected_code": None,
            "label_status": "needs_review",
        }
        if not m:
            unresolved_rows.append(rec)
        else:
            by_code[m["code"]].append(rec)
            if main_cat and m.get("macro_category") and m["macro_category"] != "Hors_Champ":
                if main_cat.strip().lower() != str(m["macro_category"]).strip().lower():
                    macro_mismatches.append(rec)

    selected: List[Dict[str, Any]] = list(CURATED_VERIFIED_TRAPS)
    selected_ids = {r["id"] for r in selected}

    # 1) Up to 4 samples per matched category (~100-115 rows)
    for code in sorted(by_code.keys()):
        pool = list(by_code[code])
        rng.shuffle(pool)
        taken = 0
        for r in pool:
            if r["id"] in selected_ids:
                continue
            r_copy = dict(r, bucket=f"stratum_{code}")
            selected.append(r_copy)
            selected_ids.add(r["id"])
            taken += 1
            if taken >= 4:
                break

    # 2) Up to 30 macro mismatches
    rng.shuffle(macro_mismatches)
    for r in macro_mismatches:
        if len([x for x in selected if x.get("bucket") == "stratum_macro_mismatch"]) >= 30:
            break
        if r["id"] not in selected_ids:
            selected.append(dict(r, bucket="stratum_macro_mismatch"))
            selected_ids.add(r["id"])

    # 3) Up to 20 unresolved rows
    rng.shuffle(unresolved_rows)
    for r in unresolved_rows:
        if len([x for x in selected if x.get("bucket") == "stratum_unresolved"]) >= 20:
            break
        if r["id"] not in selected_ids:
            selected.append(dict(r, bucket="stratum_unresolved"))
            selected_ids.add(r["id"])

    # 4) Top up to 200 total rows randomly across remaining classified rows
    remaining_pool: List[Dict[str, Any]] = []
    for code, pool in sorted(by_code.items()):
        for r in pool:
            if r["id"] not in selected_ids:
                remaining_pool.append(dict(r, bucket="stratum_random_fill"))
    rng.shuffle(remaining_pool)
    for r in remaining_pool:
        if len(selected) >= 200:
            break
        selected.append(r)
        selected_ids.add(r["id"])

    return selected[:200]


def main() -> int:
    GOLD_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        rows = asyncio.run(_fetch_bdc_sample())
    except Exception as exc:
        print(f"DB unreachable ({exc}); writing curated subset only.")
        rows = list(CURATED_VERIFIED_TRAPS)

    with GOLD_PATH.open("w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    verified_n = sum(1 for r in rows if r.get("label_status") == "verified")
    review_n = sum(1 for r in rows if r.get("label_status") != "verified")
    print(f"Wrote {len(rows)} rows to {GOLD_PATH} ({verified_n} verified, {review_n} needs_review) using {ART91_MAPPING_VERSION}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
