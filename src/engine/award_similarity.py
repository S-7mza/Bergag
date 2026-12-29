import math
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import and_, desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.tender import Award, Tender
from src.ingestion.utils import normalize_company_key
from src.engine.competitor_radar import (
    AO_ANNULE_WINNER,
    AO_INFRUCTUEUX_WINNER,
    AO_PLACEHOLDER_WINNER,
    classify_award_nature,
)

_FRENCH_PROCUREMENT_STOPWORDS: Set[str] = {
    "achat", "fourniture", "fournitures", "acquisition", "mise", "place",
    "profit", "travaux", "prestation", "prestations", "service", "services",
    "relatif", "relative", "relatifs", "relatives", "concernant", "cadre",
    "direction", "provinciale", "regionale", "region", "province", "commune",
    "ministere", "academie", "delegation", "etablissement", "centre", "siege",
    "exercice", "annee", "lot", "lots", "unique", "divers", "diverses", "autre",
    "autres", "pour", "dans", "avec", "sans", "sous", "entre", "vers",
    "chez", "sur", "par", "des", "les", "une", "aux", "est", "sont",
    "qui", "que", "dont", "maroc", "marche", "bdc", "bon", "commande",
    "consultation", "avis", "objet", "etc", "suite", "titre", "annuel",
    "annuelle", "besoins", "realisation", "execution", "equipement",
    "equipements", "materiel", "materiels", "compte", "relevant",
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
    "district", "sanitaire", "sanitaires",
    "economie", "gestion", "sciences", "techniques", "lettres", "droit",
    "generale", "general", "national", "regional", "provincial", "local",
    "rabat", "casablanca", "marrakech", "fes", "tanger", "agadir", "meknes",
    "oujda", "kenitra", "tetouan", "safi", "mohammedia", "settat", "el",
    "kelaa", "sraghna", "nador", "laayoune", "dakhla", "errachidia", "taza",
    "hoceima",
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
    "entretien", "reparation", "reparations", "depannage", "curative", "preventive",
    "installation", "installations", "verification", "intervention", "interventions",
    "fourniture", "fournitures", "equipement", "equipements",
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
    "enseignement", "scolaire", "pedagogique", "universitaire", "hospitalier",
}

_ADDRESS_BOILERPLATE_RE = re.compile(
    r"(?:,\s*\d{0,4}\s*|\s+\d{1,4}\s+)"
    r"(?:avenue|av\.?|boulevard|bd\.?|rue|impasse|lotissement|quartier|hay|b\.?\s*p\.?|bo[îi]te\s+postale|immeuble)\b.*$|"
    r"\b(?:b\.?\s*p\.?|bo[îi]te\s+postale)\s*\d+.*$",
    re.IGNORECASE,
)


def strip_address_boilerplate(text: str) -> str:
    """
    Remove trailing street/postal address boilerplate (e.g. '4 Avenue Ibn Battouta, Rabat.')
    while preserving legitimate scope phrases like 'Travaux d'aménagement de l'avenue Mohammed V'.
    """
    if not text:
        return ""
    cleaned = _ADDRESS_BOILERPLATE_RE.sub("", text).strip(" ,.;:-")
    return cleaned or text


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
    "", "—", "-", "n/a",
    "attribue (voir avis ao)", "attribué (voir avis ao)",
    "infructueux (voir avis ao)", "infructueux",
    "annule (voir avis ao)", "annulé (voir avis ao)", "annule", "annulé",
    "sans suite", "neant", "néant",
    AO_PLACEHOLDER_WINNER.lower(),
    AO_INFRUCTUEUX_WINNER.lower(),
    AO_ANNULE_WINNER.lower(),
}

_NON_AWARD_OUTCOME_RE = re.compile(
    r"\b(?:infructueux|infructueuse|annul[ée]e?|sans\s+suite|n[ée]ant)\b",
    re.IGNORECASE,
)

_PHARMA_CONSUMABLE_RE = re.compile(
    r"\b(?:produits?\s+pharmaceutiques?|pharmaceutiques?|m[ée]dicaments?|consommables?\s+m[ée]dic\w*|fongibles?\s+m[ée]dic\w*|pansements?|r[ée]actifs?)\b",
    re.IGNORECASE,
)

_MEDTECH_EQUIP_RE = re.compile(
    r"\b(?:m[ée]dico[\s-]?technique|biom[ée]dic\w*|[ée]chographe|radiologie|scanner|irm|endoscopie|instrumentation\s+chirurgicale|mat[ée]riel\s+m[ée]dical|autoclave|st[ée]rilisation)\b",
    re.IGNORECASE,
)

_MEDICAL_WASTE_RE = re.compile(
    r"\b(?:dasri|d[ée]chets?\s+(?:m[ée]dic\w*|hospitali\w*|pharmaceut\w*|de\s+soins)|incin[ée]ration|[ée]limination\s+des\s+d[ée]chets)\b",
    re.IGNORECASE,
)


def _is_placeholder_winner(name: str) -> bool:
    low = (name or "").strip().lower()
    if low in _PLACEHOLDER_WINNER_NAMES:
        return True
    return bool(low and _NON_AWARD_OUTCOME_RE.search(low) and ("voir avis" in low or len(low) <= 24))


def _is_medical_subdomain_conflict(tender_title: str, award_title: str) -> bool:
    """Prevent pharma/consumable tenders from matching heavy medico-tech equipment or DASRI waste."""
    t_waste = bool(_MEDICAL_WASTE_RE.search(tender_title or ""))
    a_waste = bool(_MEDICAL_WASTE_RE.search(award_title or ""))
    if t_waste != a_waste:
        return True
    t_pharma = bool(_PHARMA_CONSUMABLE_RE.search(tender_title or ""))
    a_pharma = bool(_PHARMA_CONSUMABLE_RE.search(award_title or ""))
    t_equip = bool(_MEDTECH_EQUIP_RE.search(tender_title or ""))
    a_equip = bool(_MEDTECH_EQUIP_RE.search(award_title or ""))
    if (t_pharma and not t_equip and a_equip and not a_pharma) or (
        t_equip and not t_pharma and a_pharma and not a_equip
    ):
        return True
    return False


_INDUSTRIAL_SUBDOMAINS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("weighbridge", re.compile(r"\b(?:ponts?\s+bascules?|p[èe]ses?\s*[\-\s]?palettes?|pesage|bascule[s]?|m[ée]trolog|[ée]talonnage|indicateur\s+de\s+pesage)\b", re.IGNORECASE)),
    ("traffic_signals", re.compile(r"\b(?:signalisation\s+lumineuse|tricolores?|feux\s+(?:de\s+)?carrefour)\b", re.IGNORECASE)),
    ("roadworks", re.compile(r"\b(?:abords?\s+routiers?|chauss[ée]e|voirie|goudronnage|enrob[ée]|piste\s+rurale|route\s+(?:nationale|r[ée]gionale|provinciale|rurale))\b", re.IGNORECASE)),
    ("water_network", re.compile(r"\b(?:adductions?|stations?\s+de\s+pompage|eau\s+potable|assainissement|canalisations?)\b", re.IGNORECASE)),
    ("port_marine", re.compile(r"\b(?:accostage|portuaires?|dragage|balisage\s+maritime)\b", re.IGNORECASE)),
    ("hydromec", re.compile(r"\b(?:hydrom[ée]caniques?|barrages?|vannes?\s+de\s+fond)\b", re.IGNORECASE)),
    ("medical_lab", re.compile(r"\b(?:m[ée]dico[\s\-]?l[ée]gal|h[ôo]pit(?:al|aux)|hospitaliers?|clinique|m[ée]dical(?:e|es)?)\b", re.IGNORECASE)),
    ("hvac_lift", re.compile(r"\b(?:ascenseurs?|monte[\s\-]charges?|climatisation|groupes?\s+[ée]lectrog[èe]nes?)\b", re.IGNORECASE)),
)


def _is_industrial_subdomain_conflict(tender_title: str, award_title: str) -> bool:
    """Block pgvector bleed between disjoint physical/industrial equipment domains sharing generic 'entretien/maintenance'."""
    t_doms = {name for name, pat in _INDUSTRIAL_SUBDOMAINS if pat.search(tender_title or "")}
    a_doms = {name for name, pat in _INDUSTRIAL_SUBDOMAINS if pat.search(award_title or "")}
    if not t_doms or not a_doms:
        return False
    return t_doms.isdisjoint(a_doms)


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


_BUYER_BRANCH_TOKENS_RE = re.compile(r"\b(?:[1-9]\d*|i|ii|iii|iv|v|vi)\b")


def _classify_buyer_relation(tender_buyer_norm: str, award_buyer_norm: str) -> Tuple[bool, bool]:
    """
    Distinguish true `same_buyer` matches from `peer_institution` matches (same type, different city/entity).
    Prevents e.g. 'CITE UNIVERSITAIRE KENITRA 1' or 'CITE UNIVERSITAIRE SOUISSI 1 RABAT'
    from matching 'CITE UNIVERSITAIRE SAISS II FES' just because they share 'cite' + 'universitaire'.
    Returns (same_buyer, peer_institution).
    """
    a = (tender_buyer_norm or "").strip()
    b = (award_buyer_norm or "").strip()
    if not a or not b:
        return False, False
    if a == b:
        return True, False

    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 12 and shorter in longer:
        extra = longer.replace(shorter, " ")
        # Guard against branch/numeral suffix differences (e.g. 'SAISS' vs 'SAISS II', 'KENITRA' vs 'KENITRA 2')
        if not _BUYER_BRANCH_TOKENS_RE.search(extra):
            return True, False

    toks_a = {t for t in a.split() if len(t) >= 4 and t not in _FRENCH_PROCUREMENT_STOPWORDS}
    toks_b = {t for t in b.split() if len(t) >= 4 and t not in _FRENCH_PROCUREMENT_STOPWORDS}
    if toks_a and toks_b:
        inter = toks_a & toks_b
        union = toks_a | toks_b
        if len(inter) >= 3 and (len(inter) / len(union)) >= 0.70:
            nums_a = set(_BUYER_BRANCH_TOKENS_RE.findall(a))
            nums_b = set(_BUYER_BRANCH_TOKENS_RE.findall(b))
            if nums_a == nums_b:
                return True, False
        if len(inter) >= 2:
            return False, True

    return False, False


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
        idf_weights: Optional[Dict[str, float]] = None,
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

        # Compute buyer relation early so exact/same-entity repeats aren't dropped
        # when all non-buyer words happen to be generic (e.g. "Assistance technique"),
        # while peer institutions (different city/entity sharing "cite universitaire")
        # stay same_buyer=False and only get a small soft bonus.
        same_buyer, is_peer_institution = _classify_buyer_relation(tender_buyer_norm, award_buyer_norm)
        if same_buyer:
            buyer_pts = 10.0 if tender_buyer_norm == award_buyer_norm else 9.0
        elif is_peer_institution:
            buyer_pts = 3.0
        else:
            buyer_pts = 0.0

        # Bigram phrase bonus (stemmed bigrams catch plural phrases too)
        tender_subject_bigrams = extract_bigrams([_stem_fr(t) for t in tender_subject_tokens])
        award_bigrams = extract_bigrams([_stem_fr(t) for t in award_subject_tokens])
        shared_bigrams = (tender_subject_bigrams & award_bigrams) if (tender_subject_bigrams and award_bigrams) else set()

        # Reject matches composed strictly of cross-domain generic words (even 2-3 generic words together),
        # UNLESS it is the exact same public buyer repeating the same multi-word phrase/subject.
        specific_matched = [
            t for t in matched
            if t not in _GENERIC_SINGLE_MATCH_WORDS and _stem_fr(t) not in _GENERIC_SINGLE_MATCH_WORDS
        ]
        tender_subj_stems = {_stem_fr(t) for t in tender_subject_tokens}
        is_same_buyer_phrase_repeat = (
            same_buyer
            and len(matched) >= 2
            and (bool(shared_bigrams) or (len(tender_subj_stems) >= 2 and seen_stems >= tender_subj_stems))
        )
        if not specific_matched and not is_same_buyer_phrase_repeat:
            return 0.0, False, []

        if len(matched) == 1 and len(tender_subject_tokens) >= 2:
            if len(matched[0]) < 5 and matched[0] not in _HIGH_SIGNAL_SHORT_TOKENS:
                return 0.0, False, []

        # Specificity weight: combines pool/corpus IDF rarity (when provided) with length/acronym priors
        def _tok_weight(tok: str) -> float:
            if tok in _HIGH_SIGNAL_SHORT_TOKENS:
                base = 1.4
            elif tok in _GENERIC_SINGLE_MATCH_WORDS or _stem_fr(tok) in _GENERIC_SINGLE_MATCH_WORDS:
                base = 0.6
            else:
                base = 1.35 if len(tok) >= 7 else 1.0
            if idf_weights:
                st = _stem_fr(tok)
                idf = idf_weights.get(st) or idf_weights.get(tok)
                if idf is not None:
                    return base * idf
            return base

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

        bigram_pts = min(16.0, len(shared_bigrams) * 8.0) if shared_bigrams else 0.0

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
        # Verified same-buyer phrase repeat (same exact entity repeating the same multi-word title phrase)
        # must not drop behind unverified cross-buyer vector-only guesses due to extra line-item wording.
        if same_buyer and len(matched) >= 2 and shared_bigrams:
            raw_score = max(raw_score, 76.0)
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
        cosine_sim_by_award_id: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        """Pure in-memory hybrid scoring (lexical + optional IDF + optional pgvector cosine), price hygiene & competitors."""
        # Strip trailing postal/street address boilerplate before tokenizing
        tender_title_clean = strip_address_boilerplate(tender_title)
        title_tokens = extract_meaningful_tokens(tender_title_clean)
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
        cos_map = cosine_sim_by_award_id or {}

        # Pool-level smooth IDF rarity weights (zero-LLM): rare technical tokens (e.g. 'drone',
        # 'orthophotoplan') outweigh frequent pool noise ('prise', 'vues', 'plans').
        idf_weights: Optional[Dict[str, float]] = None
        if len(candidates) >= 8:
            df_counts: Dict[str, int] = {}
            for aw in candidates:
                aw_stems = {_stem_fr(t) for t in extract_meaningful_tokens(aw.title_raw or "")}
                for st in aw_stems:
                    df_counts[st] = df_counts.get(st, 0) + 1
            n_docs = len(candidates)
            idf_weights = {
                st: min(2.4, max(0.55, math.log((n_docs + 1.0) / (df + 1.0)) + 0.65))
                for st, df in df_counts.items()
            }

        scored: List[Dict[str, Any]] = []
        for award in candidates:
            amount = float(award.amount_ttc or 0.0)
            comp_key = str(getattr(award, "compound_ref_key", "") or "")
            is_ao_award = comp_key.startswith("AO:")
            winner_raw = (award.winner_name or "").strip()

            # Never treat Infructueux / Annulé / Sans suite outcome labels as awarded comparables
            if amount <= 0 and winner_raw and _NON_AWARD_OUTCOME_RE.search(winner_raw) and _is_placeholder_winner(winner_raw):
                continue
            # Prevent small BDC micro-orders (< 150k MAD) from distorting AO price benchmarks
            if is_ao_tender and not is_ao_award and amount < 150000.0:
                continue
            # On BDC benchmarks, drop unpriced 0-DH placeholder AOs AND >500k MAD AOs (Art. 91 ceiling)
            if not is_ao_tender and is_ao_award and ((amount <= 0 and _is_placeholder_winner(winner_raw)) or amount > 500000.0):
                continue
            # Block pharma vs heavy medico-tech equipment or DASRI waste bleed inside Médical & Pharmacie
            if _is_medical_subdomain_conflict(tender_title, award.title_raw or ""):
                continue
            # Block disjoint industrial/equipment domains sharing only generic 'entretien/maintenance' via pgvector
            if _is_industrial_subdomain_conflict(tender_title, award.title_raw or ""):
                continue

            lex_sim, same_buyer, matched_terms = cls.score_award_similarity(
                tender_tokens=tender_tokens,
                tender_bigrams=tender_bigrams,
                tender_buyer_norm=tender_buyer_norm,
                award_title=strip_address_boilerplate(award.title_raw or ""),
                award_buyer=award.buyer_name_raw or "",
                published_at=award.published_at,
                now=now,
                tender_nature=tender_nature,
                title_tokens=title_tokens,
                idf_weights=idf_weights,
            )

            cos_sim = cos_map.get(str(award.id))
            match_source = "lexical"
            sim_pct = lex_sim
            if cos_sim is not None and cos_sim > 0:
                # Guard against cross-nature semantic hallucinations (e.g. Travaux vs IT)
                award_nature = classify_award_nature(award.title_raw or "")
                nature_conflict = bool(
                    tender_nature
                    and tender_nature != "Autre / Divers"
                    and award_nature != "Autre / Divers"
                    and award_nature != tender_nature
                )
                sem_pct = round(min(98.0, max(0.0, (float(cos_sim) - 0.50) / 0.42) * 100.0), 1)
                if lex_sim > 0:
                    if not nature_conflict:
                        # Hybrid fusion: strong semantic similarity lifts lexical paraphrases; weak cosine dampens false word hits
                        if float(cos_sim) < 0.55 and lex_sim < 55.0:
                            sim_pct = round(lex_sim * 0.72, 1)
                        else:
                            sim_pct = round(min(100.0, max(lex_sim, 0.58 * sem_pct + 0.42 * lex_sim)), 1)
                        # Matches composed strictly of broad/generic category words (e.g. "fourniture",
                        # "enseignement") must not inflate cross-buyer province-wide orders above same-buyer
                        # or item-specific matches via vector fusion.
                        if (
                            not same_buyer
                            and matched_terms
                            and all(
                                m in _BROAD_CATEGORY_SINGLE_WORDS
                                or _stem_fr(m) in _BROAD_CATEGORY_SINGLE_WORDS
                                or m in _GENERIC_SINGLE_MATCH_WORDS
                                or _stem_fr(m) in _GENERIC_SINGLE_MATCH_WORDS
                                for m in matched_terms
                            )
                        ):
                            sim_pct = min(sim_pct, 60.0)
                    match_source = "hybrid"
                elif float(cos_sim) >= 0.75 and not nature_conflict:
                    # Pure vector paraphrase match (zero shared words, high semantic cosine).
                    # Compute same-buyer flag first so exact/near-exact same-buyer repeats
                    # (cos >= 0.90) are not trapped under the 74% cross-buyer vector cap.
                    award_buyer_norm = normalize_text(award.buyer_name_raw or "")
                    same_buyer, _ = _classify_buyer_relation(tender_buyer_norm, award_buyer_norm)
                    # Require near-identical embedding (>= 0.96) before lifting zero-overlap pure-vector
                    # matches above 74%, so address-inflated embeddings (0.90-0.94) cannot bleed across categories.
                    vec_cap = 92.0 if (same_buyer and float(cos_sim) >= 0.96) else 74.0
                    sim_pct = round(min(vec_cap, sem_pct), 1)
                    match_source = "vector"

            if sim_pct < effective_min_sim:
                continue

            entry_dict: Dict[str, Any] = {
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
                "match_source": match_source,
            }
            if cos_sim is not None:
                entry_dict["cosine_sim"] = round(float(cos_sim), 4)
            scored.append(entry_dict)

        scored.sort(
            key=lambda x: (
                x["similarity_pct"],
                1 if x["same_buyer"] else 0,
                float(x.get("cosine_sim") or 0.0),
                1 if x["amount_ttc"] > 0 else 0,
                x["published_iso"] or "",
            ),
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
            med_raw = _percentile(raw_amts, 50)
            iqr = max(0.0, q3 - q1)
            lo_fence = max(0.0, q1 - 1.5 * iqr)
            hi_fence = q3 + 1.5 * iqr
            raw_spread = (raw_amts[-1] / raw_amts[0]) if raw_amts[0] > 0 else 0.0
            if raw_spread >= 8.0 and med_raw > 0:
                lo_fence = max(lo_fence, med_raw / 6.0)
                hi_fence = min(hi_fence, med_raw * 6.0)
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
                top_cos = float(priced[0].get("cosine_sim") or 0.0)
                if top_sim < 58.0 and top_cos < 0.74:
                    reliability_label = "Comparable faible (1 seul, non fiable)"
                else:
                    reliability_label = "Insuffisant (1 seul comparable chiffré)"
            elif spread_ratio >= 5.0:
                reliability_label = f"Dispersion très élevée (×{spread_ratio:g}) — indicatif seulement"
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
            if _is_placeholder_winner(winner):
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
        from sqlalchemy import text as _sa_text
        from src.engine.embeddings import (
            fetch_stored_tender_embedding,
            format_pgvector_literal,
            normalize_l2,
            vector_search_awards,
        )

        try:
            await session.execute(_sa_text("SET LOCAL statement_timeout = '4000'"))
        except Exception:
            pass

        recent_cutoff = datetime.now(timezone.utc) - timedelta(days=540)
        wide_cutoff = datetime.now(timezone.utc) - timedelta(days=1095)
        tender_source_type = getattr(tender, "source_type", "bdc") or "bdc"

        # Hybrid zero-LLM candidate fusion:
        #   Source A: precomputed `awards.embedding` HNSW (direct semantic similarity)
        #   Source B: precomputed `tenders.embedding` HNSW (95.6% coverage) -> JOIN awards
        #   Source C: `pg_trgm` GIN similarity across ALL 376k awards (3-year window)
        #   Source D: keyword ILIKE fallback (catches technical acronyms like ERP/SIG/GED/drone)
        cosine_by_id: Dict[str, float] = {}
        candidate_by_id: Dict[str, Award] = {}
        retrieval_modes: List[str] = []

        query_vec = await fetch_stored_tender_embedding(session, int(tender.portal_id))
        if query_vec is not None:
            # Source A: HNSW on awards.embedding
            vec_awards = await vector_search_awards(
                session,
                query_vec,
                source_type=tender_source_type,
                min_cosine=0.56,
                limit=80,
            )
            for aid, csim in vec_awards:
                cosine_by_id[aid] = max(cosine_by_id.get(aid, 0.0), float(csim))
            if vec_awards:
                retrieval_modes.append("awards_hnsw")

            # Source B: HNSW on tenders.embedding (95.6% populated!) -> linked awards
            try:
                qvec_lit = format_pgvector_literal(normalize_l2(query_vec))
                async with session.begin_nested():
                    src_filter = (
                        "AND (a.compound_ref_key ILIKE 'AO:%' OR a.amount_ttc >= 150000)"
                        if tender_source_type == "ao"
                        else "AND (a.amount_ttc > 0 OR (a.compound_ref_key ILIKE 'AO:%' AND a.winner_name NOT ILIKE '%Voir Avis AO%'))"
                    )
                    rows_t = (
                        await session.execute(
                            _sa_text(
                                f"""
                                SELECT a.id::text AS award_id,
                                       (1.0 - (t.embedding <=> CAST(:qvec AS vector))) AS cosine_sim
                                FROM tenders t
                                JOIN awards a ON a.tender_id = t.portal_id
                                WHERE t.embedding IS NOT NULL
                                  AND t.canonical_tender_id IS NULL
                                  AND t.portal_id <> :excl_pid
                                  AND a.status = 'Attribué'
                                  AND (a.winner_name IS NULL OR (a.winner_name NOT ILIKE '%Infructueux%' AND a.winner_name NOT ILIKE '%Annul%' AND a.winner_name NOT ILIKE '%Sans suite%'))
                                  {src_filter}
                                ORDER BY t.embedding <=> CAST(:qvec AS vector) ASC
                                LIMIT 80
                                """
                            ),
                            {"qvec": qvec_lit, "excl_pid": int(tender.portal_id)},
                        )
                    ).all()
                added_b = 0
                for aid, csim in rows_t:
                    if aid and csim is not None and float(csim) >= 0.56:
                        cosine_by_id[str(aid)] = max(cosine_by_id.get(str(aid), 0.0), round(float(csim), 4))
                        added_b += 1
                if added_b:
                    retrieval_modes.append("tenders_hnsw")
            except Exception:
                pass

        # Fetch Award ORM rows discovered via vector search (Sources A + B)
        if cosine_by_id:
            try:
                import uuid as _uuid
                vec_uuids = [_uuid.UUID(aid) for aid in cosine_by_id.keys()]
                async with session.begin_nested():
                    vec_rows = (
                        await session.execute(select(Award).where(Award.id.in_(vec_uuids)))
                    ).scalars().all()
                for aw in vec_rows:
                    if getattr(aw, "tender_id", None) == tender.portal_id:
                        continue
                    candidate_by_id[str(aw.id)] = aw
            except Exception:
                pass

        # Source C: `pg_trgm` GIN similarity across ALL 376k awards (3-year window, ranked by similarity!)
        # Skip heavy trgm scan when vector HNSW already returned >= 50 strong candidates.
        clean_title_q = re.sub(r"\s+", " ", (tender.title or "").strip())[:240]
        if len(clean_title_q) >= 10 and len(candidate_by_id) < 50:
            try:
                async with session.begin_nested():
                    await session.execute(_sa_text("SET LOCAL pg_trgm.similarity_threshold = '0.32'"))
                    src_filter_c = (
                        "AND (compound_ref_key ILIKE 'AO:%' OR amount_ttc >= 150000)"
                        if tender_source_type == "ao"
                        else "AND (amount_ttc > 0 OR (compound_ref_key ILIKE 'AO:%' AND winner_name NOT ILIKE '%Voir Avis AO%'))"
                    )
                    trgm_rows = (
                        await session.execute(
                            _sa_text(
                                f"""
                                SELECT id::text
                                FROM awards
                                WHERE status = 'Attribué'
                                  AND (winner_name IS NULL OR (winner_name NOT ILIKE '%Infructueux%' AND winner_name NOT ILIKE '%Annul%' AND winner_name NOT ILIKE '%Sans suite%'))
                                  AND tender_id IS DISTINCT FROM :excl_pid
                                  AND published_at >= :wide_cutoff
                                  AND title_raw % :q_title
                                  {src_filter_c}
                                ORDER BY similarity(title_raw, :q_title) DESC
                                LIMIT 80
                                """
                            ),
                            {"q_title": clean_title_q, "wide_cutoff": wide_cutoff, "excl_pid": int(tender.portal_id)},
                        )
                    ).scalars().all()
                if trgm_rows:
                    import uuid as _uuid
                    trgm_uuids = [_uuid.UUID(str(aid)) for aid in trgm_rows if str(aid) not in candidate_by_id]
                    if trgm_uuids:
                        fetched_trgm = (
                            await session.execute(select(Award).where(Award.id.in_(trgm_uuids)))
                        ).scalars().all()
                        for aw in fetched_trgm:
                            if getattr(aw, "tender_id", None) == tender.portal_id:
                                continue
                            candidate_by_id[str(aw.id)] = aw
                    retrieval_modes.append("pg_trgm")
            except Exception:
                pass

        # Source D: existing keyword ILIKE pool (keeps acronym recall + 3-year fallback if sparse)
        if len(candidate_by_id) < 50:
            filters = [Award.title_raw.ilike(f"%{kw}%") for kw in search_keywords]
            stmt = (
                select(Award)
                .where(Award.status == "Attribué")
                .where(
                    or_(
                        Award.winner_name.is_(None),
                        and_(
                            ~Award.winner_name.ilike("%Infructueux%"),
                            ~Award.winner_name.ilike("%Annul%"),
                            ~Award.winner_name.ilike("%Sans suite%"),
                        ),
                    )
                )
                .where(or_(Award.tender_id.is_(None), Award.tender_id != int(tender.portal_id)))
                .where(Award.published_at >= (wide_cutoff if len(candidate_by_id) < 25 else recent_cutoff))
                .where(or_(*filters))
            )
            if tender_source_type == "ao":
                stmt = stmt.where(or_(Award.compound_ref_key.ilike("AO:%"), Award.amount_ttc >= 150000))
            else:
                stmt = stmt.where(
                    or_(
                        Award.amount_ttc > 0,
                        and_(
                            Award.compound_ref_key.ilike("AO:%"),
                            ~Award.winner_name.ilike("%Voir Avis AO%"),
                        ),
                    )
                )
            stmt = stmt.order_by(desc(Award.published_at)).limit(min(candidate_pool_limit, 180))

            try:
                async with session.begin_nested():
                    res = await session.execute(stmt)
                    for aw in res.scalars().all():
                        if getattr(aw, "tender_id", None) == tender.portal_id:
                            continue
                        candidate_by_id.setdefault(str(aw.id), aw)
                retrieval_modes.append("ilike")
            except Exception:
                pass

        # Source E: Always inject recent same-buyer Attribué awards so direct relances/repeats
        # are never dropped when HNSW already returned >= 50 hits or embeddings are still pending.
        buyer_slug = getattr(getattr(tender, "buyer", None), "slug", None) or ""
        buyer_name_clean = (buyer_name or "").strip()
        if buyer_slug or len(buyer_name_clean) >= 8:
            try:
                sb_filters = []
                if buyer_slug:
                    sb_filters.append(Award.compound_ref_key.ilike(f"{buyer_slug}:%"))
                if len(buyer_name_clean) >= 8:
                    sb_filters.append(Award.buyer_name_raw.ilike(f"%{buyer_name_clean}%"))
                sb_stmt = (
                    select(Award)
                    .where(Award.status == "Attribué")
                    .where(
                        or_(
                            Award.winner_name.is_(None),
                            and_(
                                ~Award.winner_name.ilike("%Infructueux%"),
                                ~Award.winner_name.ilike("%Annul%"),
                                ~Award.winner_name.ilike("%Sans suite%"),
                            ),
                        )
                    )
                    .where(or_(Award.tender_id.is_(None), Award.tender_id != int(tender.portal_id)))
                    .where(Award.published_at >= wide_cutoff)
                    .where(or_(*sb_filters))
                )
                if tender_source_type == "ao":
                    sb_stmt = sb_stmt.where(or_(Award.compound_ref_key.ilike("AO:%"), Award.amount_ttc >= 150000))
                else:
                    sb_stmt = sb_stmt.where(
                        or_(
                            Award.amount_ttc > 0,
                            and_(
                                Award.compound_ref_key.ilike("AO:%"),
                                ~Award.winner_name.ilike("%Voir Avis AO%"),
                            ),
                        )
                    )
                sb_stmt = sb_stmt.order_by(desc(Award.published_at)).limit(60)
                async with session.begin_nested():
                    sb_rows = (await session.execute(sb_stmt)).scalars().all()
                    added_e = 0
                    for aw in sb_rows:
                        if getattr(aw, "tender_id", None) == tender.portal_id:
                            continue
                        if str(aw.id) not in candidate_by_id:
                            candidate_by_id[str(aw.id)] = aw
                            added_e += 1
                    if added_e:
                        retrieval_modes.append("same_buyer")
            except Exception:
                pass

        # Final safety filter: never include the tender's own award (closed/post-mortem pages)
        # even if unlinked (matched by normalized exact reference + buyer when tender_id is null).
        self_ref_norm = normalize_text(getattr(tender, "reference", "") or "")
        self_buyer_norm = normalize_text(buyer_name)
        candidates = [
            aw for aw in candidate_by_id.values()
            if getattr(aw, "tender_id", None) != tender.portal_id
            and not (
                getattr(aw, "tender_id", None) is None
                and self_ref_norm
                and normalize_text(getattr(aw, "reference", "") or "") == self_ref_norm
                and self_buyer_norm
                and self_buyer_norm[:12] in normalize_text(getattr(aw, "buyer_name_raw", "") or "")
            )
        ]

        analysis = cls.analyze_candidates(
            tender_title=tender.title or "",
            buyer_name=buyer_name,
            line_item_titles=line_titles,
            candidates=candidates,
            min_similarity=min_similarity,
            limit=limit,
            tender_source_type=tender_source_type,
            cosine_sim_by_award_id=cosine_by_id or None,
        )
        analysis["retrieval_modes"] = retrieval_modes

        # For AOs with sparse (< 3) priced AO award records, include comparable formal AOs
        # carrying official administrative estimation_mad (vector HNSW + ILIKE) for broader budget benchmarking.
        if tender_source_type == "ao" and analysis["price_estimation"]["sample_size"] < 3:
            try:
                from sqlalchemy.orm import selectinload as _selectinload
                from src.models.tender import AoDetail

                est_cos_by_pid: Dict[int, float] = {}
                est_rows_map: Dict[int, Tuple[Tender, AoDetail]] = {}

                if query_vec is not None:
                    try:
                        qvec_lit = format_pgvector_literal(normalize_l2(query_vec))
                        async with session.begin_nested():
                            vec_est_pids = (
                                await session.execute(
                                    _sa_text(
                                        """
                                        SELECT t.portal_id,
                                               (1.0 - (t.embedding <=> CAST(:qvec AS vector))) AS cosine_sim
                                        FROM tenders t
                                        JOIN ao_details ad ON ad.tender_id = t.portal_id
                                        WHERE t.embedding IS NOT NULL
                                          AND t.canonical_tender_id IS NULL
                                          AND t.portal_id <> :excl_pid
                                          AND ad.estimation_mad > 0
                                        ORDER BY t.embedding <=> CAST(:qvec AS vector) ASC
                                        LIMIT 60
                                        """
                                    ),
                                    {"qvec": qvec_lit, "excl_pid": int(tender.portal_id)},
                                )
                            ).all()
                        for pid, csim in vec_est_pids:
                            if pid is not None and csim is not None and float(csim) >= 0.58:
                                est_cos_by_pid[int(pid)] = round(float(csim), 4)
                        if est_cos_by_pid:
                            vec_est_rows = (
                                await session.execute(
                                    select(Tender, AoDetail)
                                    .join(AoDetail, AoDetail.tender_id == Tender.portal_id)
                                    .options(_selectinload(Tender.buyer))
                                    .where(Tender.portal_id.in_(list(est_cos_by_pid.keys())))
                                )
                            ).all()
                            for rt, rao in vec_est_rows:
                                est_rows_map[int(rt.portal_id)] = (rt, rao)
                    except Exception:
                        pass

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
                async with session.begin_nested():
                    for rt, rao in (await session.execute(est_stmt)).all():
                        est_rows_map.setdefault(int(rt.portal_id), (rt, rao))

                tender_bigrams = extract_bigrams(extract_meaningful_tokens(tender.title or ""))
                buyer_norm = normalize_text(buyer_name)
                tender_nature = classify_award_nature(tender.title or "")
                now_utc = datetime.now(timezone.utc)
                est_scored: List[Dict[str, Any]] = []
                for ref_t, ref_ao in est_rows_map.values():
                    est_val = float(ref_ao.estimation_mad or 0.0)
                    if est_val <= 0:
                        continue
                    lex_pct, same_b, m_terms = cls.score_award_similarity(
                        tender_tokens=pool_tokens,
                        tender_bigrams=tender_bigrams,
                        tender_buyer_norm=buyer_norm,
                        award_title=ref_t.title or "",
                        award_buyer=ref_t.buyer.official_name if ref_t.buyer else "",
                        published_at=ref_t.published_at,
                        now=now_utc,
                        tender_nature=tender_nature,
                        title_tokens=title_tokens,
                    )
                    csim = est_cos_by_pid.get(int(ref_t.portal_id))
                    sim_pct = lex_pct
                    if csim is not None:
                        sem_pct = round(min(98.0, max(0.0, (csim - 0.50) / 0.42) * 100.0), 1)
                        award_nature = classify_award_nature(ref_t.title or "")
                        nature_conflict = bool(
                            tender_nature and tender_nature != "Autre / Divers"
                            and award_nature != "Autre / Divers" and award_nature != tender_nature
                        )
                        if lex_pct > 0 and not nature_conflict:
                            sim_pct = round(min(100.0, max(lex_pct, 0.58 * sem_pct + 0.42 * lex_pct)), 1)
                        elif lex_pct == 0 and csim >= 0.75 and not nature_conflict:
                            if not _is_medical_subdomain_conflict(tender.title or "", ref_t.title or ""):
                                sim_pct = round(min(74.0, sem_pct), 1)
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
                            "cosine_sim": csim,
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
