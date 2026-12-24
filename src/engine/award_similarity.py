import math
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import and_, desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.tender import Award, Tender
from src.ingestion.utils import normalize_company_key
from src.engine.competitor_radar import classify_award_nature

_FRENCH_PROCUREMENT_STOPWORDS: Set[str] = {
    "achat", "fourniture", "fournitures", "acquisition", "mise", "place",
    "profit", "travaux", "prestation", "prestations", "service", "services",
    "relatif", "relative", "relatifs", "relatives", "concernant", "cadre",
    "direction", "provinciale", "regionale", "region", "province", "commune",
    "ministere", "academie", "delegation", "etablissement", "centre", "siege",
    "exercice", "annee", "lot", "unique", "divers", "diverses", "autre",
    "autres", "pour", "dans", "avec", "sans", "sous", "entre", "vers",
    "chez", "sur", "par", "des", "les", "une", "aux", "est", "sont",
    "qui", "que", "dont", "maroc", "marche", "bdc", "bon", "commande",
    "consultation", "avis", "objet", "etc", "suite", "titre", "annuel",
    "annuelle", "besoins", "realisation", "execution", "equipement",
    "equipements", "materiel", "materiels", "compte",
    "pose", "installation", "entretien", "reparation", "renovation",
    "amenagement", "dotation", "livraison", "confection", "edition",
    "location", "locations", "evolution", "evolutions", "integree", "integre",
    "integrees", "integres", "groupe", "groupes",
    # Generic quality/modifier adjectives that cause false cross-domain matches
    "haut", "haute", "hauts", "hautes", "performance", "performances",
    "performant", "performante", "professionnel", "professionnels",
    "professionnelle", "professionnelles", "intelligent", "intelligente",
    "intelligents", "intelligentes", "pedagogique", "pedagogiques",
    "scientifique", "scientifiques", "noir", "blanc", "couleur", "couleurs",
    "standard", "specifique", "specifiques", "adapte", "adaptee",
    "complementaire", "complementaires", "annexe", "annexes",
    "neuf", "neufs", "neuve", "neuves", "moderne", "modernes",
    # Institutional / geographic words that belong to buyer identity, not prestation subject
    "faculte", "universite", "institut", "ecole", "superieure", "nationale",
    "hopital", "hospitalier", "chu", "office", "agence", "conseil",
    "economie", "gestion", "sciences", "techniques", "lettres", "droit",
    "generale", "general", "national", "regional", "provincial", "local",
    "rabat", "casablanca", "marrakech", "fes", "tanger", "agadir", "meknes",
    "oujda", "kenitra", "tetouan", "safi", "mohammedia", "settat", "el",
    "kelaa", "sraghna", "nador", "laayoune", "dakhla", "errachidia", "taza",
}

# Generic cross-domain words that must NEVER trigger a similarity match on their own
# (prevents e.g. 'comptoirs d'information', 'mesure gaz', or 'station de calcul' matching unrelated AI/IT).
_GENERIC_SINGLE_MATCH_WORDS: Set[str] = {
    "information", "informations", "systeme", "systemes", "traitement", "traitements",
    "gestion", "solution", "solutions", "technique", "techniques", "electronique",
    "electroniques", "numerique", "numeriques", "exploitation", "niveau", "sein",
    "public", "publique", "publiques", "reseau", "reseaux", "controle", "controles",
    "assistance", "support", "maintenance", "projet", "projets", "programme",
    "activite", "activites", "appareil", "appareils", "unite", "unites", "base",
    "donnees", "poste", "postes", "zone", "zones", "bloc", "blocs", "phase",
    "accompagnement", "suivi", "mise", "jour", "renforcement", "modernisation",
    "carte", "cartes", "piece", "pieces", "rechange", "composant", "composants",
    "station", "stations", "calcul", "mesure", "mesures", "modelisation",
    "surveillance", "capture", "acquisition", "module", "modules",
    "accessoire", "accessoires", "interface", "interfaces", "outil", "outils",
    "dispositif", "dispositifs", "capteur", "capteurs", "boitier", "boitiers",
    "coffret", "coffrets", "kit", "kits", "pack", "element", "elements",
    "qualite", "securite", "etude", "etudes", "formation",
}

_HIGH_SIGNAL_SHORT_TOKENS: Set[str] = {
    "erp", "sig", "ged", "crm", "gmao", "vpn", "nvr", "iam", "soc", "siem",
    "bim", "rpa", "cloud", "saas", "wifi", "lan", "wan", "voip", "pacs", "ris",
    "gpu", "llm", "ocr", "api", "nas", "san", "ups", "led", "gis", "iot",
}

# Broad category nouns that should NOT inflate a single-word match to ~70% similarity on their own.
_BROAD_CATEGORY_SINGLE_WORDS: Set[str] = {
    "informatique", "bureautique", "mobilier", "materiel", "fourniture",
    "vehicule", "travaux", "equipement", "logiciel", "medical", "electricite",
    "construction", "amenagement", "nettoyage", "gardiennage", "location",
    "impression", "transport", "climatisation", "plomberie", "peinture",
    "restauration", "reprographie", "consommable",
}


def _stem_fr(tok: str) -> str:
    """Lightweight French singular/feminine suffix normalization for matching (preserves display tokens)."""
    if not tok or len(tok) < 5:
        return tok
    if tok.endswith("eaux") and len(tok) > 5:
        return tok[:-1]
    if tok.endswith("aux") and len(tok) > 5:
        return tok[:-3] + "al"
    if tok.endswith(("ss", "us", "is", "os")):
        return tok
    if tok.endswith("s"):
        return tok[:-1]
    if tok.endswith("x") and len(tok) > 5:
        return tok[:-1]
    return tok

_PLACEHOLDER_WINNER_NAMES: Set[str] = {
    "", "—", "-", "n/a", "attribue (voir avis ao)", "attribué (voir avis ao)",
}


def normalize_text(text: str) -> str:
    """Lowercase, strip accents, and normalize punctuation to spaces."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_str = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", ascii_str.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_meaningful_tokens(text: str, extra_texts: Optional[List[str]] = None) -> List[str]:
    """Extract ordered unique domain tokens, filtering French procurement boilerplate."""
    combined = normalize_text(text)
    if extra_texts:
        combined = f"{combined} " + " ".join(normalize_text(t) for t in extra_texts if t)
    seen: Set[str] = set()
    tokens: List[str] = []
    for tok in combined.split():
        if len(tok) < 3 or tok.isdigit() or tok in _FRENCH_PROCUREMENT_STOPWORDS:
            continue
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return tokens


def extract_bigrams(tokens: List[str]) -> Set[str]:
    """Build adjacent token bigrams for phrase-level similarity."""
    if len(tokens) < 2:
        return set()
    return {f"{tokens[i]} {tokens[i + 1]}" for i in range(len(tokens) - 1)}


def _percentile(sorted_vals: List[float], pct: float) -> float:
    """Compute linear-interpolated percentile from a sorted non-empty list."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(sorted_vals[int(k)])
    return float(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f))


class AwardSimilarityEngine:
    """
    Measures similarity between a consultation (active or closed) and historical
    awarded notices (`awards` table) to derive:
      1. Statistical & similarity-weighted price estimation corridor (MAD TTC)
      2. Recurring winning competitors on similar notices
      3. Ranked comparable awards with similarity breakdown
    """

    @staticmethod
    def score_award_similarity(
        tender_tokens: List[str],
        tender_bigrams: Set[str],
        tender_buyer_norm: str,
        award_title: str,
        award_buyer: str,
        published_at: Optional[datetime],
        now: Optional[datetime] = None,
        tender_nature: Optional[str] = None,
        title_tokens: Optional[List[str]] = None,
    ) -> Tuple[float, bool, List[str]]:
        """
        Compute similarity percentage (0..100), same-buyer flag, and matched terms.
        Uses stemmed French subject tokens, rejects all-generic matches, prevents
        recency from rescuing weak lexical coincidences, and suppresses cross-nature noise.
        """
        award_tokens = extract_meaningful_tokens(award_title)
        # Strip buyer-name tokens from both sides so matching institution names in titles
        # (e.g. "Faculté d'Economie et de Gestion") never inflate subject similarity.
        tender_buyer_norm = tender_buyer_norm or ""
        award_buyer_norm = normalize_text(award_buyer)
        buyer_noise = set(tender_buyer_norm.split()) | set(award_buyer_norm.split())
        tender_subject_tokens = [t for t in tender_tokens if t not in buyer_noise] or tender_tokens
        award_subject_tokens = [t for t in award_tokens if t not in buyer_noise] or award_tokens

        if not tender_subject_tokens or not award_subject_tokens:
            return 0.0, False, []

        award_stems = {_stem_fr(t) for t in award_subject_tokens}
        matched: List[str] = []
        seen_stems: Set[str] = set()
        for t in tender_subject_tokens:
            st = _stem_fr(t)
            if st in award_stems and st not in seen_stems:
                seen_stems.add(st)
                matched.append(t)

        if not matched:
            return 0.0, False, []

        # Reject matches composed strictly of cross-domain generic words (even 2-3 generic words together)
        specific_matched = [
            t for t in matched
            if t not in _GENERIC_SINGLE_MATCH_WORDS and _stem_fr(t) not in _GENERIC_SINGLE_MATCH_WORDS
        ]
        if not specific_matched:
            return 0.0, False, []

        if len(matched) == 1 and len(tender_subject_tokens) >= 2:
            if len(matched[0]) < 5 and matched[0] not in _HIGH_SIGNAL_SHORT_TOKENS:
                return 0.0, False, []

        # Specificity weight: longer technical words and short acronyms carry more signal
        def _tok_weight(tok: str) -> float:
            if tok in _HIGH_SIGNAL_SHORT_TOKENS:
                return 1.35
            if tok in _GENERIC_SINGLE_MATCH_WORDS or _stem_fr(tok) in _GENERIC_SINGLE_MATCH_WORDS:
                return 0.65
            return 1.35 if len(tok) >= 7 else 1.0

        tender_stems = {_stem_fr(t) for t in tender_subject_tokens}
        matched_w = sum(_tok_weight(t) for t in matched)
        tender_w = sum(_tok_weight(t) for t in tender_subject_tokens)
        award_w = sum(_tok_weight(t) for t in award_subject_tokens)
        combined_dice = (2.0 * matched_w) / max(tender_w + award_w, 1e-6)

        # Title-first check so multi-line item specs do not dilute short, exact title matches
        effective_dice = combined_dice
        if title_tokens:
            title_subj = [t for t in title_tokens if t not in buyer_noise] or title_tokens
            if title_subj:
                t_matched = [t for t in title_subj if _stem_fr(t) in award_stems]
                if t_matched:
                    t_matched_w = sum(_tok_weight(t) for t in t_matched)
                    t_w = sum(_tok_weight(t) for t in title_subj)
                    title_dice = (2.0 * t_matched_w) / max(t_w + award_w, 1e-6)
                    effective_dice = max(combined_dice, 0.75 * title_dice + 0.25 * combined_dice)
                elif tender_stems:
                    # Only line-item terms matched (not the title itself) -> dampen slightly
                    effective_dice = combined_dice * 0.80

        lexical_pts = min(68.0, effective_dice * 78.0)

        # Single broad category word (e.g. "informatique" alone) must not inflate similarity to ~74%.
        if len(matched) == 1:
            m_stem = _stem_fr(matched[0])
            if matched[0] in _BROAD_CATEGORY_SINGLE_WORDS or m_stem in _BROAD_CATEGORY_SINGLE_WORDS:
                lexical_pts = min(lexical_pts, 28.0)

        # Bigram phrase bonus (stemmed bigrams catch plural phrases too)
        tender_subject_bigrams = extract_bigrams([_stem_fr(t) for t in tender_subject_tokens])
        award_bigrams = extract_bigrams([_stem_fr(t) for t in award_subject_tokens])
        bigram_pts = 0.0
        if tender_subject_bigrams and award_bigrams:
            shared_bigrams = tender_subject_bigrams & award_bigrams
            if shared_bigrams:
                bigram_pts = min(16.0, len(shared_bigrams) * 8.0)

        # Same public buyer bonus (only when real subject signal matched)
        same_buyer = False
        buyer_pts = 0.0
        if tender_buyer_norm and award_buyer_norm:
            if tender_buyer_norm == award_buyer_norm or (
                len(tender_buyer_norm) >= 8
                and (tender_buyer_norm in award_buyer_norm or award_buyer_norm in tender_buyer_norm)
            ):
                same_buyer = True
                buyer_pts = 10.0
            else:
                b_toks_a = {t for t in tender_buyer_norm.split() if len(t) >= 4 and t not in _FRENCH_PROCUREMENT_STOPWORDS}
                b_toks_b = {t for t in award_buyer_norm.split() if len(t) >= 4 and t not in _FRENCH_PROCUREMENT_STOPWORDS}
                if b_toks_a and b_toks_b and len(b_toks_a & b_toks_b) >= 2:
                    same_buyer = True
                    buyer_pts = 7.0

        # Recency only reinforces genuine lexical matches (prevents 14% noise + 6% recency from crossing floor)
        recency_pts = 0.0
        if lexical_pts >= 16.0:
            recency_pts = 3.0
            if published_at is not None:
                ref_now = now or datetime.now(timezone.utc)
                pub = published_at if published_at.tzinfo else published_at.replace(tzinfo=timezone.utc)
                age_days = max(0.0, (ref_now - pub).total_seconds() / 86400.0)
                if age_days <= 180:
                    recency_pts = 6.0
                elif age_days <= 365:
                    recency_pts = 5.0
                elif age_days <= 730:
                    recency_pts = 3.5
                else:
                    recency_pts = 1.5

        raw_score = lexical_pts + bigram_pts + buyer_pts + recency_pts
        # Strong cross-nature suppression: reject/suppress mismatched categories (e.g. Travaux vs IT)
        if tender_nature and tender_nature != "Autre / Divers":
            award_nature = classify_award_nature(award_title)
            if award_nature != "Autre / Divers" and award_nature != tender_nature:
                if lexical_pts < 26.0:
                    return 0.0, False, []
                raw_score *= 0.45
        total_score = round(min(100.0, raw_score), 1)
        return total_score, same_buyer, matched[:6]

    @classmethod
    def analyze_candidates(
        cls,
        tender_title: str,
        buyer_name: str,
        line_item_titles: List[str],
        candidates: List[Award],
        min_similarity: float = 28.0,
        limit: int = 12,
        tender_source_type: str = "bdc",
    ) -> Dict[str, Any]:
        """Pure in-memory similarity scoring, price hygiene (IQR trim + dispersion metrics) & competitor aggregation."""
        title_tokens = extract_meaningful_tokens(tender_title)
        item_tokens = extract_meaningful_tokens(" ".join(line_item_titles[:6]))
        # Enrich title tokens with up to 4 non-generic line-item terms not already in the title
        seen_t = {_stem_fr(t) for t in title_tokens}
        extra_item_tokens = [
            t for t in item_tokens
            if _stem_fr(t) not in seen_t and t not in _GENERIC_SINGLE_MATCH_WORDS and _stem_fr(t) not in _GENERIC_SINGLE_MATCH_WORDS
        ][:4]
        tender_tokens = title_tokens + extra_item_tokens if title_tokens else item_tokens[:8]
        tender_bigrams = extract_bigrams(title_tokens)
        tender_buyer_norm = normalize_text(buyer_name)
        tender_nature = classify_award_nature(tender_title)
        now = datetime.now(timezone.utc)
        is_ao_tender = (tender_source_type or "bdc").lower() == "ao"
        effective_min_sim = max(min_similarity, 30.0) if is_ao_tender else min_similarity

        scored: List[Dict[str, Any]] = []
        for award in candidates:
            amount = float(award.amount_ttc or 0.0)
            comp_key = str(getattr(award, "compound_ref_key", "") or "")
            is_ao_award = comp_key.startswith("AO:")
            winner_raw = (award.winner_name or "").strip()

            # Prevent small BDC micro-orders (< 150k MAD) from distorting AO price benchmarks
            if is_ao_tender and not is_ao_award and amount < 150000.0:
                continue
            # On BDC benchmarks, drop unpriced 0-DH placeholder AOs ("Attribué (Voir Avis AO)")
            if not is_ao_tender and is_ao_award and amount <= 0 and winner_raw.lower() in _PLACEHOLDER_WINNER_NAMES:
                continue

            sim_pct, same_buyer, matched_terms = cls.score_award_similarity(
                tender_tokens=tender_tokens,
                tender_bigrams=tender_bigrams,
                tender_buyer_norm=tender_buyer_norm,
                award_title=award.title_raw or "",
                award_buyer=award.buyer_name_raw or "",
                published_at=award.published_at,
                now=now,
                tender_nature=tender_nature,
                title_tokens=title_tokens,
            )
            if sim_pct < effective_min_sim:
                continue

            scored.append({
                "award_id": str(award.id),
                "tender_id": getattr(award, "tender_id", None),
                "is_ao_award": is_ao_award,
                "reference": award.reference,
                "title": award.title_raw,
                "buyer_name": award.buyer_name_raw,
                "winner_name": award.winner_name,
                "amount_ttc": round(amount, 2),
                "devis_received_count": award.devis_received_count,
                "status": award.status,
                "published_at": award.published_at.strftime("%d/%m/%Y") if award.published_at else "—",
                "published_iso": award.published_at.isoformat() if award.published_at else None,
                "similarity_pct": sim_pct,
                "same_buyer": same_buyer,
                "matched_terms": matched_terms,
            })

        scored.sort(
            key=lambda x: (x["similarity_pct"], 1 if x["amount_ttc"] > 0 else 0, x["published_iso"] or ""),
            reverse=True,
        )

        # Price estimation over Attribué awards with positive amount
        priced = [s for s in scored if s["amount_ttc"] > 0 and s["status"] == "Attribué"]
        unpriced_matched_count = sum(1 for s in scored if s["amount_ttc"] <= 0 and s["status"] == "Attribué")
        raw_sample_size = len(priced)
        outliers_excluded_count = 0

        if len(priced) >= 5:
            raw_amts = sorted(s["amount_ttc"] for s in priced)
            q1 = _percentile(raw_amts, 25)
            q3 = _percentile(raw_amts, 75)
            iqr = max(0.0, q3 - q1)
            lo_fence = max(0.0, q1 - 1.5 * iqr)
            hi_fence = q3 + 1.5 * iqr
            inliers = [s for s in priced if lo_fence <= s["amount_ttc"] <= hi_fence]
            if len(inliers) >= 3 and len(inliers) < len(priced):
                outliers_excluded_count = len(priced) - len(inliers)
                priced = inliers

        amounts_sorted = sorted(s["amount_ttc"] for s in priced)

        if priced:
            weight_sum = sum(s["similarity_pct"] for s in priced) or 1.0
            weighted_avg = sum(s["amount_ttc"] * s["similarity_pct"] for s in priced) / weight_sum
            devis_vals = [s["devis_received_count"] for s in priced if s["devis_received_count"] and s["devis_received_count"] > 0]
            avg_devis = round(sum(devis_vals) / len(devis_vals), 1) if devis_vals else None

            if avg_devis is None:
                comp_level = "Inconnue"
            elif avg_devis <= 2.2:
                comp_level = "Faible"
            elif avg_devis <= 4.5:
                comp_level = "Modérée"
            else:
                comp_level = "Forte"

            min_mad = round(amounts_sorted[0], 2)
            p25_mad = round(_percentile(amounts_sorted, 25), 2)
            median_mad = round(_percentile(amounts_sorted, 50), 2)
            p75_mad = round(_percentile(amounts_sorted, 75), 2)
            max_mad = round(amounts_sorted[-1], 2)

            spread_ratio = round(max_mad / min_mad, 1) if min_mad > 0 else 0.0
            iqr_ratio = round(p75_mad / p25_mad, 1) if p25_mad > 0 else 0.0
            is_high_dispersion = bool(len(priced) < 2 or spread_ratio >= 3.0 or iqr_ratio >= 2.5)

            top_sim = priced[0]["similarity_pct"]
            if len(priced) >= 6 and top_sim >= 55.0 and not is_high_dispersion:
                confidence = "Élevée"
            elif len(priced) >= 3 and top_sim >= 35.0 and spread_ratio < 3.5:
                confidence = "Moyenne"
            else:
                confidence = "Faible"

            if len(priced) < 2:
                reliability_label = "Insuffisant (1 seul comparable chiffré)"
            elif is_high_dispersion and len(priced) < 4:
                reliability_label = f"Dispersion élevée (×{spread_ratio:g}) — indicatif seulement"
            elif len(priced) >= 4 and spread_ratio <= 2.2:
                reliability_label = "Corridor fiable"
            else:
                reliability_label = "Indicatif (vérifier quantités BPDE)"

            price_estimation = {
                "sample_size": len(priced),
                "raw_sample_size": raw_sample_size,
                "outliers_excluded_count": outliers_excluded_count,
                "unpriced_matched_count": unpriced_matched_count,
                "is_total_order_benchmark": True,
                "confidence": confidence,
                "reliability_label": reliability_label,
                "spread_ratio": spread_ratio,
                "is_high_dispersion": is_high_dispersion,
                "min_mad": min_mad,
                "p25_mad": p25_mad,
                "median_mad": median_mad,
                "weighted_avg_mad": round(weighted_avg, 2),
                "p75_mad": p75_mad,
                "max_mad": max_mad,
                "avg_devis_count": avg_devis,
                "competition_level": comp_level,
            }
        else:
            price_estimation = {
                "sample_size": 0,
                "raw_sample_size": 0,
                "outliers_excluded_count": 0,
                "unpriced_matched_count": unpriced_matched_count,
                "is_total_order_benchmark": True,
                "confidence": "Aucune",
                "reliability_label": "Aucune donnée chiffrée",
                "spread_ratio": 0.0,
                "is_high_dispersion": True,
                "min_mad": 0.0,
                "p25_mad": 0.0,
                "median_mad": 0.0,
                "weighted_avg_mad": 0.0,
                "p75_mad": 0.0,
                "max_mad": 0.0,
                "avg_devis_count": None,
                "competition_level": "Inconnue",
            }

        # Competitor aggregation across similar awarded notices (deduplicated by canonical key)
        # Include real AO winners even when amount_ttc == 0, while excluding placeholder winners.
        comp_map: Dict[str, Dict[str, Any]] = {}
        for s in scored:
            if s["status"] != "Attribué":
                continue
            winner = (s["winner_name"] or "").strip()
            if winner.lower() in _PLACEHOLDER_WINNER_NAMES:
                continue
            if s["amount_ttc"] <= 0 and not s["is_ao_award"]:
                continue
            canon_key = normalize_company_key(winner) or winner.lower()
            entry = comp_map.get(canon_key)
            if entry is None:
                entry = {
                    "winner_name": winner,
                    "wins_count": 0,
                    "same_buyer_wins": 0,
                    "amounts": [],
                    "max_similarity_pct": 0.0,
                    "devis_counts": [],
                }
                comp_map[canon_key] = entry
            elif len(winner) < len(entry["winner_name"]):
                # Prefer cleaner/concise display name (e.g. 'Tera.Ma' over 'STE TERA.MA SARL')
                entry["winner_name"] = winner
            entry["wins_count"] += 1
            if s["same_buyer"]:
                entry["same_buyer_wins"] += 1
            if s["amount_ttc"] > 0:
                entry["amounts"].append(s["amount_ttc"])
            if s["similarity_pct"] > entry["max_similarity_pct"]:
                entry["max_similarity_pct"] = s["similarity_pct"]
            if s["devis_received_count"]:
                entry["devis_counts"].append(s["devis_received_count"])

        top_competitors: List[Dict[str, Any]] = []
        for entry in comp_map.values():
            amts = entry["amounts"]
            d_cnts = entry["devis_counts"]
            top_competitors.append({
                "winner_name": entry["winner_name"],
                "wins_count": entry["wins_count"],
                "priced_wins_count": len(amts),
                "same_buyer_wins": entry["same_buyer_wins"],
                "avg_amount_mad": round(sum(amts) / len(amts), 2) if amts else 0.0,
                "min_amount_mad": round(min(amts), 2) if amts else 0.0,
                "max_amount_mad": round(max(amts), 2) if amts else 0.0,
                "max_similarity_pct": entry["max_similarity_pct"],
                "avg_devis_count": round(sum(d_cnts) / len(d_cnts), 1) if d_cnts else None,
            })

        top_competitors.sort(
            key=lambda c: (c["wins_count"], c["same_buyer_wins"], c["max_similarity_pct"]),
            reverse=True,
        )

        return {
            "keywords_used": tender_tokens[:6],
            "total_matched": len(scored),
            "price_estimation": price_estimation,
            "top_competitors": top_competitors[:8],
            "similar_awards": scored[:limit],
        }

    @classmethod
    async def find_similar_awards(
        cls,
        session: AsyncSession,
        tender: Tender,
        min_similarity: float = 28.0,
        limit: int = 12,
        candidate_pool_limit: int = 300,
    ) -> Dict[str, Any]:
        """Query candidate historical awards from DB and score similarity for a tender."""
        line_titles = [li.designation for li in (tender.line_items or []) if getattr(li, "designation", None)]
        buyer_name = tender.buyer.official_name if tender.buyer else ""
        title_tokens = extract_meaningful_tokens(tender.title or "")
        specific_title_tokens = [
            t for t in title_tokens
            if t not in _GENERIC_SINGLE_MATCH_WORDS and _stem_fr(t) not in _GENERIC_SINGLE_MATCH_WORDS
        ]
        # Fall back to line-item tokens only when title alone lacks >= 3 specific keywords
        if len(specific_title_tokens) < 3:
            item_tokens = extract_meaningful_tokens(" ".join(line_titles[:6]))
            specific_item_tokens = [
                t for t in item_tokens
                if t not in _GENERIC_SINGLE_MATCH_WORDS and _stem_fr(t) not in _GENERIC_SINGLE_MATCH_WORDS
            ]
            pool_tokens = list(dict.fromkeys(specific_title_tokens + specific_item_tokens + title_tokens))
        else:
            pool_tokens = specific_title_tokens

        # Prioritize high-signal technical acronyms (e.g. erp, sig, ged, ia) alongside longer specific terms
        search_keywords = sorted(
            pool_tokens,
            key=lambda tok: (
                1 if tok in _HIGH_SIGNAL_SHORT_TOKENS else 0,
                1 if (tok not in _GENERIC_SINGLE_MATCH_WORDS and _stem_fr(tok) not in _GENERIC_SINGLE_MATCH_WORDS) else 0,
                len(tok),
            ),
            reverse=True,
        )[:6]
        if not search_keywords:
            return {
                "portal_id": tender.portal_id,
                "tender_title": tender.title,
                **cls.analyze_candidates(
                    tender_title=tender.title or "",
                    buyer_name=buyer_name,
                    line_item_titles=line_titles,
                    candidates=[],
                    min_similarity=min_similarity,
                    limit=limit,
                    tender_source_type=getattr(tender, "source_type", "bdc") or "bdc",
                ),
            }

        from datetime import timedelta
        recent_cutoff = datetime.now(timezone.utc) - timedelta(days=540)
        tender_source_type = getattr(tender, "source_type", "bdc") or "bdc"
        filters = [Award.title_raw.ilike(f"%{kw}%") for kw in search_keywords]
        stmt = (
            select(Award)
            .where(Award.status == "Attribué")
            .where(Award.published_at >= recent_cutoff)
            .where(or_(*filters))
        )
        if tender_source_type == "ao":
            stmt = stmt.where(or_(Award.compound_ref_key.ilike("AO:%"), Award.amount_ttc >= 150000))
        else:
            # On BDC benchmarks, exclude unpriced 0-DH placeholder AOs so they don't clog the SQL window
            stmt = stmt.where(
                or_(
                    Award.amount_ttc > 0,
                    and_(
                        Award.compound_ref_key.ilike("AO:%"),
                        ~Award.winner_name.ilike("%Voir Avis AO%"),
                    ),
                )
            )
        stmt = stmt.order_by(desc(Award.published_at)).limit(candidate_pool_limit)

        try:
            from sqlalchemy import text as _sa_text
            await session.execute(_sa_text("SET LOCAL statement_timeout = '4000'"))
        except Exception:
            pass

        try:
            res = await session.execute(stmt)
            candidates = list(res.scalars().all())
        except Exception:
            candidates = []

        analysis = cls.analyze_candidates(
            tender_title=tender.title or "",
            buyer_name=buyer_name,
            line_item_titles=line_titles,
            candidates=candidates,
            min_similarity=min_similarity,
            limit=limit,
            tender_source_type=tender_source_type,
        )

        # For AOs with sparse (< 3) priced AO award records, include comparable formal AOs
        # carrying official administrative estimation_mad for broader budget benchmarking.
        if tender_source_type == "ao" and analysis["price_estimation"]["sample_size"] < 3:
            try:
                from sqlalchemy.orm import selectinload as _selectinload
                from src.models.tender import AoDetail

                est_filters = [Tender.title.ilike(f"%{kw}%") for kw in search_keywords]
                est_stmt = (
                    select(Tender, AoDetail)
                    .join(AoDetail, AoDetail.tender_id == Tender.portal_id)
                    .options(_selectinload(Tender.buyer))
                    .where(Tender.portal_id != tender.portal_id)
                    .where(AoDetail.estimation_mad > 0)
                    .where(or_(*est_filters))
                    .order_by(desc(Tender.published_at))
                    .limit(120)
                )
                est_rows = (await session.execute(est_stmt)).all()
                tender_bigrams = extract_bigrams(extract_meaningful_tokens(tender.title or ""))
                buyer_norm = normalize_text(buyer_name)
                tender_nature = classify_award_nature(tender.title or "")
                now_utc = datetime.now(timezone.utc)
                est_scored: List[Dict[str, Any]] = []
                for ref_t, ref_ao in est_rows:
                    est_val = float(ref_ao.estimation_mad or 0.0)
                    if est_val <= 0:
                        continue
                    sim_pct, same_b, m_terms = cls.score_award_similarity(
                        tender_tokens=tokens,
                        tender_bigrams=tender_bigrams,
                        tender_buyer_norm=buyer_norm,
                        award_title=ref_t.title or "",
                        award_buyer=ref_t.buyer.official_name if ref_t.buyer else "",
                        published_at=ref_t.published_at,
                        now=now_utc,
                        tender_nature=tender_nature,
                    )
                    if sim_pct >= max(min_similarity, 30.0):
                        est_scored.append({
                            "portal_id": ref_t.portal_id,
                            "reference": ref_t.reference,
                            "title": ref_t.title,
                            "buyer_name": ref_t.buyer.official_name if ref_t.buyer else "Organisme Public",
                            "estimation_mad": round(est_val, 2),
                            "similarity_pct": sim_pct,
                            "same_buyer": same_b,
                            "matched_terms": m_terms,
                            "published_at": ref_t.published_at.strftime("%d/%m/%Y") if ref_t.published_at else "—",
                        })
                est_scored.sort(key=lambda x: x["similarity_pct"], reverse=True)
                if est_scored:
                    analysis["estimation_comparables"] = est_scored[:6]
                    if analysis["price_estimation"]["sample_size"] == 0:
                        est_vals = sorted(x["estimation_mad"] for x in est_scored)
                        w_sum = sum(x["similarity_pct"] for x in est_scored) or 1.0
                        w_avg = sum(x["estimation_mad"] * x["similarity_pct"] for x in est_scored) / w_sum
                        analysis["price_estimation"] = {
                            "sample_size": len(est_scored),
                            "confidence": "Estimation AO",
                            "is_estimation_benchmark": True,
                            "min_mad": round(est_vals[0], 2),
                            "p25_mad": round(_percentile(est_vals, 25), 2),
                            "median_mad": round(_percentile(est_vals, 50), 2),
                            "weighted_avg_mad": round(w_avg, 2),
                            "p75_mad": round(_percentile(est_vals, 75), 2),
                            "max_mad": round(est_vals[-1], 2),
                            "avg_devis_count": None,
                            "competition_level": "Estimations AO",
                        }
            except Exception:
                pass

        return {
            "portal_id": tender.portal_id,
            "tender_title": tender.title,
            **analysis,
        }
