"""Unified Moroccan BDC relation classifier (relances, expanded/reduced replacements, companions, recurring orders).

Designed from real production BDC patterns on marchespublics.gov.ma:
1. Generic-title collisions ("Achat de matériel informatique", "matériel scientifique") are rejected
   via a HARD line-item product-overlap gate whenever both BDCs have extracted `line_items`.
2. Funding-program boilerplate ("dans le cadre de renforcement des effectifs...") is stripped before
   object scoring, and preserved only as a `same_program` hint for simultaneous companion lots.
3. Directional line-level containment detects:
   - `relaunch_identical` (same items & quantities)
   - `relaunch_adjusted`  (same items, modified quantities/specs)
   - `relaunch_expanded`  (replaces earlier BDC while adding new products: e.g. 21 -> 26 lines)
   - `relaunch_reduced`   (trimmed / split relaunch: e.g. 5 -> 4 lines)
4. Lifecycle & timing gate (with -2h hourly-crawl lag margin):
   - `withdrawn` / `annule`: compared against `last_seen_on_portal_at` (early withdrawals are common!)
   - `closed` / `infructueux`: compared against `deadline_at`
   - `active` / overlapping window: NEVER labeled as a relaunch -> `companion` (`Lot / BDC connexe`)
   - `attribue` / `awarded`: NEVER labeled as a relaunch -> `recurring_award` (price benchmark!)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
import unicodedata

from src.engine.award_similarity import _stem_fr

_BOILERPLATE_CUT_RE = re.compile(
    r"\b(?:"
    r"dans\s+le\s+cadre\s+d[e'u’]|"
    r"au\s+titre\s+d[e'u’]|"
    r"relatif\s+[aà]\b|"
    r"relative\s+[aà]\b|"
    r"au\s+profit\s+d[e'u’]|"
    r"pour\s+le\s+compte\s+d[e'u’]|"
    r"pour\s+les\s+besoins\s+d[e'u’]|"
    r"destin[eé]e?s?\s+[aà]\b"
    r")",
    re.IGNORECASE,
)

_EXPLICIT_RELAUNCH_RE = re.compile(
    r"\b(?:relance|2[eè]me\s+fois|2eme\s+fois|deuxi[eè]me\s+fois|bis|rectificatif)\b",
    re.IGNORECASE,
)

_SUBJECT_STOPWORDS: Set[str] = {
    "achat", "achats", "fourniture", "fournitures", "acquisition", "acquisitions",
    "prestation", "prestations", "travaux", "service", "services", "mise", "place",
    "installation", "livraison", "pose", "lot", "lots", "unique", "divers", "diverses",
    "pour", "dans", "avec", "sans", "sous", "entre", "sur", "par", "des", "les", "une",
    "aux", "est", "sont", "qui", "que", "dont", "maroc", "bdc", "bon", "commande",
    "materiel", "materiels", "equipement", "equipements", "produit", "produits",
    "article", "articles", "compte", "profit", "besoins", "relance", "bis", "fois",
    "2eme", "deuxieme", "rectificatif", "ecole", "nationale", "sciences", "appliquees",
    "faculte", "universite", "institut", "superieure", "commune", "province", "region",
    "urbaine", "rurale", "direction", "provinciale", "regionale", "berrechid", "berrchid",
    "hoceima", "oujda", "safi", "tanger", "tetouan", "rabat", "casablanca", "fes",
    "marrakech", "agadir", "meknes", "kenitra", "mohammedia", "settat", "nador",
}

_LINE_NOISE_RE = re.compile(
    r"\b(?:"
    r"fourniture\s+et\s+installation\s+(?:d['’]|de|du|des|d\s+un|d\s+une)?|"
    r"avec\s+les\s+caract[eé]ristiques\s+suivantes|"
    r"ou\s+similaire|ou\s+[eé]quivalent|similaire|[eé]quivalent|"
    r"r[eé]f\.?|format|pack\s+de|boite\s+de|paquet\s+de|"
    r"inclus[e]?|dans\s+le\s+pack|pour\s+imprimante"
    r")\b",
    re.IGNORECASE,
)

_LINE_STOPWORDS: Set[str] = {
    "de", "du", "des", "la", "le", "les", "un", "une", "et", "ou", "en", "au", "aux",
    "pour", "dans", "avec", "sans", "sur", "par", "d", "l", "a", "est", "sont",
    "fourniture", "installation", "achat", "acquisition", "unite", "unites", "forfait",
    "caracteristiques", "suivantes", "similaire", "equivalent", "original", "originale",
    "marque", "reconnu", "reconnue", "mondialement", "integre", "integree", "modele",
    "type", "couleur", "noir", "blanc", "bleu", "rouge", "vert", "pro", "plus",
}

# Generic hardware nouns that must NOT count as a "shared brand/model" for companion lots
_COMMON_TECH_NOUNS: Set[str] = {
    "ordinateur", "bureau", "portable", "imprimante", "laser", "laserjet", "scanner",
    "ecran", "tactile", "interactif", "disque", "dur", "cable", "module", "optique",
    "alimentation", "licence", "pare", "feu", "clavier", "souris", "ramette", "papier",
    "stylo", "crayon", "toner", "cartouche", "kit", "nettoyage", "carte", "vierge",
    "multifonction", "redondante", "interne", "externe", "multimode", "metre",
    "wifi", "hdmi", "usb", "ssd", "hdd", "led", "pvc", "android", "intel", "core",
    "geforce", "windows", "office", "performance", "scientifique", "informatique",
    "enseignement", "bureautique", "fourniture", "materiel", "logiciel",
}

_BRAND_TOKEN_RE = re.compile(r"^[a-z][a-z0-9-]{3,}$")


@dataclass(frozen=True)
class BdcLineItem:
    designation: str
    quantity: Optional[Decimal] = None
    unit: Optional[str] = None
    technical_specs: Optional[str] = None


def _line_match_text(item: BdcLineItem) -> str:
    desig = (item.designation or "").strip()
    specs = (item.technical_specs or "").strip()
    if not specs or specs.lower() == desig.lower():
        return desig
    if not desig:
        return specs
    return f"{desig}\n{specs}"


@dataclass(frozen=True)
class BdcRelationRow:
    portal_id: int
    reference: str
    title: str
    status: str
    published_at: Optional[datetime]
    deadline_at: Optional[datetime]
    last_seen_on_portal_at: Optional[datetime] = None
    source_type: str = "bdc"
    line_items: Sequence[BdcLineItem] = field(default_factory=tuple)


def _norm_ascii(text: str) -> str:
    if not text:
        return ""
    dec = unicodedata.normalize("NFKD", text.lower())
    ascii_s = "".join(ch for ch in dec if not unicodedata.combining(ch))
    ascii_s = re.sub(r"['’]", " ", ascii_s)
    return re.sub(r"\s+", " ", ascii_s).strip()


def _to_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def strip_title_boilerplate(title: str) -> Tuple[str, str]:
    """Split a Moroccan procurement title into (subject_head, program_suffix)."""
    raw = (title or "").strip()
    if not raw:
        return "", ""
    m = _BOILERPLATE_CUT_RE.search(raw)
    if m and m.start() >= 8:
        return raw[: m.start()].strip(" ,.-;:"), raw[m.start() :].strip(" ,.-;:")
    return raw, ""


def _subject_stems(text: str, buyer_tokens: Set[str]) -> Set[str]:
    norm = re.sub(r"[^a-z0-9]+", " ", _norm_ascii(text))
    stems: Set[str] = set()
    for tok in norm.split():
        if len(tok) < 3 or tok.isdigit():
            continue
        st = _stem_fr(tok)
        if tok in _SUBJECT_STOPWORDS or st in _SUBJECT_STOPWORDS:
            continue
        if tok in buyer_tokens or st in buyer_tokens:
            continue
        stems.add(st)
    return stems


def _extract_line_tokens(designation: str) -> Tuple[Set[str], Set[str]]:
    """Return (content_tokens, specific_codes_and_brands) for a single BPDE line."""
    cleaned = _LINE_NOISE_RE.sub(" ", designation or "")
    norm = re.sub(r"[^a-z0-9-]+", " ", _norm_ascii(cleaned))
    tokens: Set[str] = set()
    codes: Set[str] = set()
    for raw_tok in norm.split():
        tok = raw_tok.strip("-")
        if not tok:
            continue
        # Preserve SKU/model codes with digits + letters or hyphens (e.g. rg-cf50xs, acl001, m254)
        if len(tok) >= 4 and re.search(r"[a-z]", tok) and re.search(r"[0-9]", tok):
            codes.add(tok)
            tokens.add(tok)
            continue
        parts = [p for p in tok.split("-") if p]
        for p in parts:
            if len(p) < 2:
                continue
            if p.isdigit():
                # Keep meaningful numeric specs like 85", 117, 500, 1080
                if len(p) >= 2 and int(p) not in (10, 12, 20, 24, 30, 50):
                    tokens.add(p)
                continue
            st = _stem_fr(p)
            if p in _LINE_STOPWORDS or st in _LINE_STOPWORDS:
                continue
            tokens.add(st)
            if len(p) >= 5 and _BRAND_TOKEN_RE.match(p) and p not in _COMMON_TECH_NOUNS and st not in _COMMON_TECH_NOUNS:
                codes.add(p)
    return tokens, codes


def _line_pair_score(toks_a: Set[str], codes_a: Set[str], toks_b: Set[str], codes_b: Set[str]) -> float:
    if not toks_a or not toks_b:
        return 0.0
    # Exact alphanumeric SKU/model code match is strong evidence
    shared_sku = [c for c in (codes_a & codes_b) if re.search(r"[0-9]", c)]
    if shared_sku:
        return max(0.85, len(toks_a & toks_b) / max(min(len(toks_a), len(toks_b)), 1))
    shared = toks_a & toks_b
    if not shared:
        return 0.0
    min_sz = min(len(toks_a), len(toks_b))
    max_sz = max(len(toks_a), len(toks_b))
    contain = len(shared) / max(min_sz, 1)
    jaccard = len(shared) / max(len(toks_a | toks_b), 1)
    # Require >= 2 shared tokens unless the line itself is a single specific word (e.g. "Déjeuner", "Disques")
    if len(shared) < 2 and max_sz > 2:
        return 0.0
    score = 0.65 * contain + 0.35 * jaccard
    # Long prose service lines (e.g. 1-line assistance technique rewritten/expanded from 1.2k -> 4k chars)
    # should score on containment when the shorter scope is clearly preserved inside the expanded rewrite.
    if max_sz >= 30 and min_sz >= 15 and len(shared) >= 10 and contain >= 0.60:
        return max(score, contain)
    return score


def match_line_items(
    earlier_items: Sequence[BdcLineItem],
    later_items: Sequence[BdcLineItem],
    *,
    match_threshold: float = 0.55,
) -> Dict[str, Any]:
    """Greedy 1-to-1 line matching & qty diff from earlier BDC A -> later BDC B."""
    if not earlier_items or not later_items:
        return {
            "has_both": False,
            "matched_count": 0,
            "prev_in_next": 0.0,
            "next_in_prev": 0.0,
            "added_count": 0,
            "removed_count": 0,
            "qty_changed_count": 0,
            "shared_brands": [],
            "added_samples": [],
        }

    # Extract brand/SKU codes strictly from `designation` (never from verbose `technical_specs`
    # headers like "Maximale", "Reference", "Capacite", "Frequence", "Securite").
    use_specs_tokens = len(earlier_items) <= 2 and len(later_items) <= 2
    e_feats: List[Tuple[Set[str], Set[str]]] = []
    for it in earlier_items:
        dtoks, dcodes = _extract_line_tokens(it.designation)
        if use_specs_tokens and it.technical_specs:
            stoks, _ = _extract_line_tokens(_line_match_text(it))
            e_feats.append((dtoks | stoks, dcodes))
        else:
            e_feats.append((dtoks, dcodes))
    l_feats: List[Tuple[Set[str], Set[str]]] = []
    for it in later_items:
        dtoks, dcodes = _extract_line_tokens(it.designation)
        if use_specs_tokens and it.technical_specs:
            stoks, _ = _extract_line_tokens(_line_match_text(it))
            l_feats.append((dtoks | stoks, dcodes))
        else:
            l_feats.append((dtoks, dcodes))

    candidates: List[Tuple[float, int, int]] = []
    for i, (ta, ca) in enumerate(e_feats):
        for j, (tb, cb) in enumerate(l_feats):
            sc = _line_pair_score(ta, ca, tb, cb)
            if sc >= match_threshold:
                candidates.append((sc, i, j))
    candidates.sort(key=lambda x: x[0], reverse=True)

    used_e: Set[int] = set()
    used_l: Set[int] = set()
    matched_pairs: List[Tuple[int, int, float]] = []
    for sc, i, j in candidates:
        if i in used_e or j in used_l:
            continue
        used_e.add(i)
        used_l.add(j)
        matched_pairs.append((i, j, sc))

    qty_changed = 0
    for i, j, _ in matched_pairs:
        qa = earlier_items[i].quantity
        qb = later_items[j].quantity
        if qa is not None and qb is not None and float(qa) != float(qb):
            qty_changed += 1

    # Specific shared brand tokens (e.g. 'ruijie', 'evolis', 'lenovo') — ignore generic chemistry/materials
    all_e_brands: Set[str] = set()
    all_l_brands: Set[str] = set()
    for _, ca in e_feats:
        all_e_brands.update(c for c in ca if len(c) >= 5 and re.fullmatch(r"[a-z]+", c))
    for _, cb in l_feats:
        all_l_brands.update(c for c in cb if len(c) >= 5 and re.fullmatch(r"[a-z]+", c))
    shared_brands = sorted(all_e_brands & all_l_brands)

    added_idxs = [j for j in range(len(later_items)) if j not in used_l]
    added_samples = [
        (later_items[j].designation or "").strip()[:52]
        for j in added_idxs[:2]
        if (later_items[j].designation or "").strip()
    ]

    return {
        "has_both": True,
        "matched_count": len(matched_pairs),
        "prev_in_next": len(matched_pairs) / max(len(earlier_items), 1),
        "next_in_prev": len(matched_pairs) / max(len(later_items), 1),
        "added_count": len(added_idxs),
        "removed_count": len(earlier_items) - len(used_e),
        "qty_changed_count": qty_changed,
        "shared_brands": shared_brands[:4],
        "added_samples": added_samples,
    }


def _build_diff_summary(
    rel_kind: str,
    li_stats: Dict[str, Any],
    earlier_cnt: int,
    later_cnt: int,
) -> str:
    if not li_stats.get("has_both"):
        if rel_kind.startswith("relaunch"):
            return "Sans bordereau extrait sur l'un des avis — à vérifier"
        return ""
    matched = int(li_stats["matched_count"])
    added = int(li_stats["added_count"])
    removed = int(li_stats["removed_count"])
    qchg = int(li_stats["qty_changed_count"])
    if matched == 0 and li_stats.get("shared_brands"):
        return "Marque/écosystème commun : " + ", ".join(b.capitalize() for b in li_stats["shared_brands"][:2])
    parts: List[str] = []
    if matched > 0:
        parts.append(f"{matched}/{earlier_cnt} postes communs")
    if added > 0:
        parts.append(f"+{added} ajouté(s)")
    if removed > 0:
        parts.append(f"−{removed} retiré(s)")
    if qchg > 0:
        parts.append(f"{qchg} qté(s) modifiée(s)")
    return " · ".join(parts)


def classify_bdc_pair(
    target: BdcRelationRow,
    peer: BdcRelationRow,
    buyer_name: str = "",
    *,
    max_relaunch_days: int = 45,
    crawl_lag_hours: float = 2.0,
) -> Optional[Dict[str, Any]]:
    """Classify relationship between `target` and same-buyer `peer`, or None if unrelated noise."""
    if int(target.portal_id) == int(peer.portal_id):
        return None

    buyer_tokens = {
        _stem_fr(t)
        for t in re.findall(r"[a-z0-9]{3,}", _norm_ascii(buyer_name or ""))
    }

    t_pub = _to_utc(target.published_at)
    p_pub = _to_utc(peer.published_at)
    if t_pub and p_pub and abs((p_pub - t_pub).days) > max_relaunch_days:
        return None

    # Order chronologically: earlier = A, later = B
    is_peer_newer = (
        (p_pub > t_pub)
        if (t_pub and p_pub and p_pub != t_pub)
        else (int(peer.portal_id) > int(target.portal_id))
    )
    earlier, later = (target, peer) if is_peer_newer else (peer, target)
    e_pub = _to_utc(earlier.published_at)
    l_pub = _to_utc(later.published_at)
    e_dl = _to_utc(earlier.deadline_at)
    e_seen = _to_utc(earlier.last_seen_on_portal_at)
    e_st = (earlier.status or "").lower().strip()

    # 1. Boilerplate-stripped title similarity + program suffix check
    t_head, t_prog = strip_title_boilerplate(target.title)
    p_head, p_prog = strip_title_boilerplate(peer.title)
    t_h_stems = _subject_stems(t_head, buyer_tokens)
    p_h_stems = _subject_stems(p_head, buyer_tokens)
    head_union = t_h_stems | p_h_stems
    head_jaccard = (len(t_h_stems & p_h_stems) / len(head_union)) if head_union else 0.0
    head_exact = bool(_norm_ascii(t_head) and _norm_ascii(t_head) == _norm_ascii(p_head))
    head_contain = (
        (len(t_h_stems & p_h_stems) / max(min(len(t_h_stems), len(p_h_stems)), 1))
        if (t_h_stems and p_h_stems)
        else 0.0
    )

    same_program = False
    if t_prog and p_prog:
        tp_stems = _subject_stems(t_prog, buyer_tokens)
        pp_stems = _subject_stems(p_prog, buyer_tokens)
        if len(tp_stems) >= 3 and len(pp_stems) >= 3:
            prog_j = len(tp_stems & pp_stems) / max(len(tp_stems | pp_stems), 1)
            same_program = prog_j >= 0.70

    # 2. Directional line-item matching (HARD gate when both have line_items!)
    li_stats = match_line_items(earlier.line_items, later.line_items)
    has_both_li = bool(li_stats["has_both"])
    prev_in_next = float(li_stats["prev_in_next"])
    next_in_prev = float(li_stats["next_in_prev"])
    shared_brands = li_stats["shared_brands"]

    # 3. Lifecycle & timing gate for real relaunch/replacement sequence
    valid_relaunch_timing = False
    if e_st in ("withdrawn", "annule", "annulé", "cancelled"):
        ref_dt = e_seen or e_pub
        if l_pub and ref_dt:
            gap_hrs = (l_pub - ref_dt).total_seconds() / 3600.0
            valid_relaunch_timing = gap_hrs >= -crawl_lag_hours
        else:
            valid_relaunch_timing = True
    elif e_st in ("closed", "cloture", "clôturé", "infructueux"):
        ref_dt = e_dl or e_seen
        if l_pub and ref_dt:
            gap_hrs = (l_pub - ref_dt).total_seconds() / 3600.0
            valid_relaunch_timing = gap_hrs >= -crawl_lag_hours
        else:
            valid_relaunch_timing = True

    is_earlier_awarded = e_st in ("attribue", "attribué", "awarded")
    is_earlier_active = e_st in ("active", "open")
    pub_gap_hrs = abs((l_pub - e_pub).total_seconds()) / 3600.0 if (l_pub and e_pub) else 999.0

    # 4. Compute similarity % (product-weighted when both have line_items)
    if has_both_li:
        prod_sim = max(prev_in_next, next_in_prev)
        sim_pct = int(round(min(100.0, (0.78 * prod_sim + 0.22 * (1.0 if head_exact else head_jaccard)) * 100.0)))
    else:
        base_s = 1.0 if head_exact else max(head_jaccard, 0.85 * head_contain if len(t_h_stems & p_h_stems) >= 2 else 0.0)
        sim_pct = int(round(min(100.0, base_s * 100.0)))

    # 5. Classify relation
    rel_kind: Optional[str] = None
    explicit_marker = bool(_EXPLICIT_RELAUNCH_RE.search(later.title or "") or _EXPLICIT_RELAUNCH_RE.search(later.reference or ""))

    if has_both_li:
        strong_prod = prev_in_next >= 0.30 or next_in_prev >= 0.30
        if strong_prod:
            if is_earlier_awarded:
                rel_kind = "recurring_award"
            elif valid_relaunch_timing:
                added_c = int(li_stats["added_count"])
                removed_c = int(li_stats["removed_count"])
                qchg_c = int(li_stats["qty_changed_count"])
                if prev_in_next >= 0.65 and added_c > 0 and removed_c == 0:
                    rel_kind = "relaunch_expanded"
                elif next_in_prev >= 0.65 and removed_c > 0 and added_c == 0:
                    rel_kind = "relaunch_reduced"
                elif prev_in_next >= 0.70 and next_in_prev >= 0.70:
                    rel_kind = "relaunch_adjusted" if (qchg_c > 0 or added_c > 0 or removed_c > 0) else "relaunch_identical"
                elif prev_in_next >= 0.65 and len(later.line_items) > len(earlier.line_items):
                    rel_kind = "relaunch_expanded"
                elif next_in_prev >= 0.65 and len(later.line_items) < len(earlier.line_items):
                    rel_kind = "relaunch_reduced"
                elif prev_in_next >= 0.50 or next_in_prev >= 0.50:
                    rel_kind = "relaunch_adjusted"
                else:
                    rel_kind = "companion"
            elif pub_gap_hrs <= 72.0:
                rel_kind = "companion"
        else:
            # 0% product overlap: HARD REJECT from relaunches even if title is 100% identical!
            # Only keep as a simultaneous companion lot if published close together AND sharing specific brand/model (e.g. Ruijie)
            if shared_brands and pub_gap_hrs <= 48.0:
                rel_kind = "companion"
                sim_pct = max(sim_pct, 55)
            else:
                return None
    else:
        # Fallback when line items are missing on at least one side: require stripped subject_head match!
        title_ok = head_exact or head_jaccard >= 0.70 or (head_contain >= 0.99 and len(t_h_stems & p_h_stems) >= 2)
        if not title_ok and not (explicit_marker and head_jaccard >= 0.45):
            return None
        if is_earlier_awarded:
            rel_kind = "recurring_award"
        elif valid_relaunch_timing:
            rel_kind = "relaunch_unverified"
        elif (is_earlier_active or pub_gap_hrs <= 48.0) and (same_program or head_exact):
            rel_kind = "companion"
        else:
            return None

    # 6. Human-readable directional label
    added = int(li_stats["added_count"])
    removed = int(li_stats["removed_count"])
    label_map: Dict[str, str] = {}
    if is_peer_newer:
        label_map = {
            "relaunch_identical": "Relance identique",
            "relaunch_adjusted": "Relance ajustée",
            "relaunch_expanded": f"Relance élargie (+{added} poste{'s' if added > 1 else ''})",
            "relaunch_reduced": f"Relance réduite (−{removed} poste{'s' if removed > 1 else ''})",
            "relaunch_unverified": "Relance probable (sans bordereau)",
            "companion": "Lot / BDC connexe",
            "recurring_award": "Achat suivant (attribué)",
        }
    else:
        label_map = {
            "relaunch_identical": "Tentative antérieure (identique)",
            "relaunch_adjusted": "Tentative antérieure (ajustée)",
            "relaunch_expanded": f"Version antérieure (−{added} poste{'s' if added > 1 else ''})",
            "relaunch_reduced": f"Version antérieure (+{removed} poste{'s' if removed > 1 else ''})",
            "relaunch_unverified": "Tentative antérieure (sans bordereau)",
            "companion": "Lot / BDC connexe",
            "recurring_award": "Achat précédent (attribué)",
        }

    p_st = (peer.status or "").lower().strip()
    p_dl = _to_utc(peer.deadline_at)
    diff_summary = _build_diff_summary(rel_kind, li_stats, len(earlier.line_items), len(later.line_items))

    return {
        "portal_id": int(peer.portal_id),
        "reference": peer.reference or f"#{peer.portal_id}",
        "title": peer.title or "",
        "status": p_st,
        "status_label": {
            "active": "Active",
            "open": "Active",
            "withdrawn": "Retirée",
            "closed": "Clôturée",
            "attribue": "Attribuée",
            "awarded": "Attribuée",
            "infructueux": "Infructueuse",
            "annule": "Annulée",
        }.get(p_st, p_st or "—"),
        "date_label": p_pub.strftime("%d/%m/%Y") if p_pub else "",
        "published_ts": p_pub.timestamp() if p_pub else 0.0,
        "deadline_at": p_dl.strftime("%d/%m/%Y %H:%M") if p_dl else None,
        "similarity_pct": sim_pct,
        "relation_kind": rel_kind,
        "relation_label": label_map.get(rel_kind, "Consultation liée"),
        "is_relaunch": rel_kind.startswith("relaunch_"),
        "is_newer": is_peer_newer,
        "diff_summary": diff_summary,
        "has_both_line_items": has_both_li,
        "prev_in_next": round(prev_in_next, 3),
        "next_in_prev": round(next_in_prev, 3),
        "shared_brands": shared_brands,
        "detail_url": f"/ao/{peer.portal_id}" if (peer.source_type or "bdc").lower() == "ao" else f"/avis/{peer.portal_id}",
    }


def classify_bdc_relations(
    target: BdcRelationRow,
    candidates: Sequence[BdcRelationRow],
    buyer_name: str = "",
    *,
    max_results: int = 8,
    max_relaunch_days: int = 45,
) -> List[Dict[str, Any]]:
    """Classify and rank all meaningful same-buyer BDC relations for `target`."""
    def _sort_tier(x: Dict[str, Any]) -> int:
        rk = x["relation_kind"]
        if x["is_relaunch"] and x["is_newer"] and x["status"] in ("active", "open"):
            return 0  # Active replacement always surfaces first
        if x["is_relaunch"] or rk == "cancellation_notice":
            return 1  # Chronological relaunch + cancellation timeline
        if rk == "companion":
            return 2
        if rk == "recurring_award":
            return 3
        return 4
    scored: List[Dict[str, Any]] = []
    seen_pids: Set[int] = set()
    for cand in candidates:
        res = classify_bdc_pair(target, cand, buyer_name=buyer_name, max_relaunch_days=max_relaunch_days)
        if res is not None:
            scored.append(res)
            seen_pids.add(int(res["portal_id"]))

    # Attach standalone cancellation-decision notices (e.g. "Décision d'Annulation du Bon de Commande 24/2026")
    # that explicitly reference target or any matched relaunch predecessor.
    tracked_refs: Dict[str, str] = {}
    if (target.reference or "").strip() and len((target.reference or "").strip()) >= 4:
        tracked_refs[(target.reference or "").strip().lower()] = target.reference.strip()
    for item in scored:
        ref = (item.get("reference") or "").strip()
        if ref and len(ref) >= 4:
            tracked_refs[ref.lower()] = ref

    if tracked_refs:
        for cand in candidates:
            if int(cand.portal_id) in seen_pids or int(cand.portal_id) == int(target.portal_id):
                continue
            cst = (cand.status or "").lower().strip()
            title_l = _norm_ascii(cand.title or "")
            if "annulation" not in title_l and cst not in ("annule", "annulé", "cancelled"):
                continue
            if "annul" not in title_l:
                continue
            matched_ref = None
            for ref_low, ref_orig in tracked_refs.items():
                if re.search(rf"(?<![a-z0-9]){re.escape(ref_low)}(?![a-z0-9])", title_l):
                    matched_ref = ref_orig
                    break
            if not matched_ref:
                continue
            p_pub = _to_utc(cand.published_at)
            p_dl = _to_utc(cand.deadline_at)
            scored.append({
                "portal_id": int(cand.portal_id),
                "reference": cand.reference or f"#{cand.portal_id}",
                "title": cand.title or "",
                "status": cst,
                "status_label": "Annulée" if cst in ("annule", "annulé", "cancelled") else (cst or "—"),
                "date_label": p_pub.strftime("%d/%m/%Y") if p_pub else "",
                "published_ts": p_pub.timestamp() if p_pub else 0.0,
                "deadline_at": p_dl.strftime("%d/%m/%Y %H:%M") if p_dl else None,
                "similarity_pct": 100,
                "relation_kind": "cancellation_notice",
                "relation_label": "Décision d'annulation liée",
                "is_relaunch": False,
                "is_newer": bool(
                    _to_utc(cand.published_at)
                    and _to_utc(target.published_at)
                    and _to_utc(cand.published_at) > _to_utc(target.published_at)
                ),
                "diff_summary": f"Annule la consultation {matched_ref}",
                "has_both_line_items": False,
                "prev_in_next": 0.0,
                "next_in_prev": 0.0,
                "shared_brands": [],
                "detail_url": f"/ao/{cand.portal_id}" if (cand.source_type or "bdc").lower() == "ao" else f"/avis/{cand.portal_id}",
            })
            seen_pids.add(int(cand.portal_id))

    scored.sort(
        key=lambda x: (
            _sort_tier(x),
            -float(x.get("published_ts") or 0.0),
            -int(x["portal_id"]),
        )
    )
    return scored[:max_results]
