import html
import re
import unicodedata

# NOTE: "au" is intentionally NOT in _LEGAL_TOKENS unconditionally; it is stripped
# ONLY when paired with a Moroccan legal-form marker (e.g. "SARL AU", "SARL D'AU").
_LEGAL_TOKENS = {
    "ste", "societe", "ets", "etablissement", "etablissements",
    "sarl", "sarlau", "sa", "sas", "snc", "gie", "suarl",
}

# Longest-first normalized Moroccan cities (ASCII, lowercased) used ONLY when preceded
# by an explicit separator/preposition (`,`, `-`, `(`, `de`, `d'`, `à`, `a`, `sis(e) à`).
# Bare trailing cities (e.g. "CLINIQUE LE GRAND TANGER", "DP RABAT") are NEVER stripped.
_MOROCCAN_CITIES = (
    "el kelaa des sraghna", "kelaat sraghna", "ksar el kebir", "fquih ben salah",
    "souk el arbaa", "el jadida", "beni mellal", "bni mallal", "ait melloul",
    "al hoceima", "al hociema", "sidi kacem", "sidi slimane", "sidi bennour",
    "dar bouazza", "ben guerir", "ben slimane", "oued zem", "tan tan", "m diq",
    "casablanca", "rabat", "tanger", "marrakech", "agadir", "meknes", "oujda",
    "kenitra", "tetouan", "fes", "sale", "temara", "settat", "safi", "mohammedia",
    "laayoune", "dakhla", "nador", "errachidia", "ouarzazate", "zagora", "taza",
    "khemisset", "khouribga", "berrechid", "larache", "guelmim", "taroudant",
    "essaouira", "tiznit", "berkane", "skhirat", "inezgane", "taourirt", "dcheira",
    "guercif", "benguerir", "midelt", "azrou", "ifrane", "sefrou", "chichaoua",
    "azilal", "khenifra", "chefchaouen", "smara", "boujdour", "tantan",
    "benslimane", "bouznika", "martil", "fnideq", "mdiq", "assilah", "ouezzane",
    "youssoufia", "tinghir", "boulemane", "taounate", "driouch", "jerada",
    "figuig", "tata",
)
_CITIES_ALT = "|".join(re.escape(c).replace(r"\ ", r"\s+") for c in _MOROCCAN_CITIES)

# Explicit address/location clause (e.g. "sise à 101 rue ..., Kenitra")
_ADDRESS_CLAUSE_RE = re.compile(
    r"\s+\b(?:sis(?:e|es)?|domicili[eé]e?s?)\s+(?:a|au)\b.*$",
    re.IGNORECASE,
)
# Explicit trailing city after comma, dash, parens, or preposition ("de Fès", "à MEKNES", ", CASABLANCA", "-Meknès")
_TRAILING_CITY_RE = re.compile(
    rf"(?:\s*,\s*|\s*-\s*|\s*\(\s*|\s+(?:de|du|a)\s+|\s+d['’\s]\s*)(?:{_CITIES_ALT})\s*\)?\s*\.?$",
    re.IGNORECASE,
)
# Leading article ONLY when immediately introducing a legal/company prefix ("La Société X" -> "Société X")
_LEADING_ARTICLE_PREFIX_RE = re.compile(
    r"^(?:la|le|l)\s+(?=(?:ste|societe|ets|etablissements?|entreprise|cooperative)\b)",
    re.IGNORECASE,
)
# Legal form qualifiers containing "au" or "associe unique"
_LEGAL_AU_RE = re.compile(
    r"\b(sarl|suarl|sas|snc)\s+(?:d\s+)?(?:au|a\s+associe\s+unique|associe\s+unique)\b",
    re.IGNORECASE,
)
_TRAILING_ASSOCIE_UNIQUE_RE = re.compile(r"\ba\s+associe\s+unique\b", re.IGNORECASE)
_TRAILING_DASH_AU_RE = re.compile(r"\s*-\s*au\s*\.?$", re.IGNORECASE)

_NON_COMPANY_WINNER_PHRASES = (
    "economiquement la plus avantageuse",
    "offre financiere la plus avantageuse",
    "offre la plus avantageuse",
    "plus avantageuse",
    "offre la moins disante",
    "moins-disant",
    "moins disant",
    "mieux-disant",
    "mieux disant",
    "critere d'attribution",
    "critere d attribution",
    "mode d'attribution",
    "mode d attribution",
    "mode de passation",
    "voir avis ao",
    "non precise",
    "offre retenue",
    "montant de l'offre",
    "travaux de la commission",
    "testae",
    "ouverture des plis",
    "sans suite",
    "infructueux",
)


def is_non_company_winner(name: str | None) -> bool:
    """Returns True when a `winner_name` value is empty, a placeholder, OCR table garbage, or an attribution rule phrase."""
    if not name:
        return True
    raw = str(name).strip()
    if not raw or raw in ("-", "—", "N/A", "NA", "None", "null"):
        return True
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", raw.lower().replace("’", "'").replace("`", "'"))
        if not unicodedata.combining(c)
    )
    plain = re.sub(r"\s+", " ", plain).strip()
    if plain in ("", "-", "na", "n/a", "none", "null", "neant", "acheteur public", "annule"):
        return True
    if any(p in plain for p in _NON_COMPANY_WINNER_PHRASES):
        return True
    if re.fullmatch(r"[\d\s.,/:-]+", plain):
        return True
    # Detect OCR table-fragment garbage (e.g. "NT ١١ 10 AMENT II 14", "EDICAMENT II 43",
    # "HEURE / VI 07 ZENITH PHARMA 12.800,00 / ...", "Page 1 sur 2", " - > ", "DIRHAMS TTC")
    # without falsely rejecting real companies that carry a leading scraped date/time prefix.
    stripped_dt = re.sub(
        r"^(?:le\s+)?(?:\d{1,2}\s*h(?:\s*\d{2})?\s+)?\d{1,2}[/:]\d{1,2}[/:]\d{2,4}(?:\s+(?:à|a)\s+\d{1,2}\s*h(?:\s*\d{2})?)?\s+",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()
    if re.search(r"\bpage\s+\d+\s*(?:sur|/)\s*\d+\b", stripped_dt, re.IGNORECASE):
        return True
    if re.search(r"\bdirhams?\s*(?:ttc|ht)?\b", stripped_dt, re.IGNORECASE):
        return True
    if " - > " in stripped_dt or " -> " in stripped_dt or stripped_dt.startswith("> "):
        return True
    tokens = re.findall(r"[A-Za-zÀ-ÿ\u0600-\u06FF0-9\u0660-\u0669]+", stripped_dt)
    if len(tokens) >= 4:
        num_or_roman = sum(
            1 for tok in tokens
            if re.fullmatch(r"[\d\u0660-\u0669]+", tok) or tok.upper() in ("I", "II", "III", "IV", "V", "VI", "NT")
        )
        arabic_digits = sum(1 for ch in stripped_dt if "\u0660" <= ch <= "\u0669")
        has_ocr_frag = bool(re.search(r"\b(?:AMENT|EDICAMENT|DICAMENT|NT\s+[I1١]{1,2}\s+\d)\b", stripped_dt))
        has_table_dump = bool(re.search(r"\bHEURE\s*/\s*V[I1]|\d{2}\.\d{3},\d{2}", stripped_dt))
        if (num_or_roman / len(tokens) >= 0.55) or (arabic_digits >= 2 and num_or_roman >= 2) or has_ocr_frag or has_table_dump:
            return True
    return False


def normalize_company_key(name: str) -> str:
    """Normalizes Moroccan company names into a canonical deduplication key.

    Safely strips:
    - HTML entities (`&amp;` -> `&`) and diacritics/accents
    - Dotted legal acronyms (`S.A.R.L.` -> `sarl`, `S.A.R.L AU` -> `sarl au`)
    - Leading `la`/`le`/`l'` ONLY before a legal prefix (`La Société X`)
    - `au` / `d'au` / `à associé unique` ONLY when paired with a legal form (`SARL AU`)
    - Explicit address clauses (`sis(e) à ...`) and explicit trailing city qualifiers
      (`, CASABLANCA`, `-Meknès`, `de Fès`, `à FES`, `(RABAT)`) while NEVER stripping
      bare trailing cities (so `CLINIQUE LE GRAND TANGER` and `DP RABAT` stay intact).
    """
    if not name:
        return ""
    unescaped = html.unescape(str(name)).replace("’", "'").replace("`", "'")
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", unescaped.lower().strip())
        if not unicodedata.combining(c)
    )
    # Collapse dotted or spaced-out legal acronyms ("s.a.r.l." / "s.a.r. l" / "s a r l" -> "sarl", "a.u." -> "au")
    plain = re.sub(r"\bs(?:\s*\.?\s*)a(?:\s*\.?\s*)r(?:\s*\.?\s*)l(?:\s*\.?\s*a(?:\s*\.?\s*)u)?\b\.?", lambda m: "sarl au" if m.group(0).rstrip(".").strip().endswith("u") else "sarl", plain)
    plain = re.sub(r"\b(?:[a-z]\.){2,}[a-z]?\b\.?", lambda m: m.group(0).replace(".", ""), plain)
    plain = re.sub(r"\ba\.u\b\.?", "au", plain)
    plain = re.sub(r"\bs\.a\.r\.l\b\.?", "sarl", plain)
    plain = re.sub(r"\bs\.a\.s\b\.?", "sas", plain)
    plain = re.sub(r"\bs\.a\b\.?", "sa", plain)
    plain = re.sub(r"\bs\.n\.c\b\.?", "snc", plain)
    plain = re.sub(r"\bg\.i\.e\b\.?", "gie", plain)
    plain = re.sub(r"\bsarl\s*au\b", "sarl au", plain)
    plain = re.sub(r"\s+", " ", plain).strip()

    # Strip explicit trailing address clause / trailing city qualifier before punctuation wipe
    # (only accept the strip if at least 1 real name token remains)
    def _strip_if_nonempty(text_in: str, pattern: re.Pattern) -> str:
        cand = pattern.sub("", text_in).strip()
        if not cand:
            return text_in
        cand_clean = re.sub(r"[^a-z0-9]+", " ", cand).strip()
        rem = [t for t in cand_clean.split() if t and t not in _LEGAL_TOKENS]
        return cand if rem else text_in

    # Remove leading "la"/"le" only before "societe"/"ste"/etc.
    base = re.sub(r"[^a-z0-9,()'’\- ]+", " ", plain)
    base = re.sub(r"\s+", " ", base).strip()
    base = _strip_if_nonempty(base, _ADDRESS_CLAUSE_RE)
    # Strip trailing city (run at most twice for edge cases like "X, SARL, Fès" or "X - Fès")
    for _ in range(2):
        updated = _strip_if_nonempty(base, _TRAILING_CITY_RE)
        if updated == base:
            break
        base = updated

    # Strip trailing "-AU" (e.g. "FOREST ATLAS-AU") before wiping dashes
    base = _strip_if_nonempty(base, _TRAILING_DASH_AU_RE)
    # Now flatten remaining punctuation to spaces
    base = re.sub(r"[^a-z0-9]+", " ", base).strip()
    base = _LEADING_ARTICLE_PREFIX_RE.sub("", base).strip()
    # Handle "sarl au", "sarl d'au", "sarl a associe unique" BEFORE dropping standalone tokens
    base = _LEGAL_AU_RE.sub(r"\1", base)
    base = _TRAILING_ASSOCIE_UNIQUE_RE.sub(" ", base)
    # Strip glued unambiguous legal-form suffixes (e.g. "ISOMEDSARL" -> "isomed", "LINDIASARLAU" -> "lindia")
    _glued_suffixes = ("sarlau", "suarl", "sarl", "eurl")
    cleaned_tokens = []
    for t in base.split():
        if not t or t in _LEGAL_TOKENS or t == "sarlau":
            continue
        for suf in _glued_suffixes:
            if t.endswith(suf) and len(t) >= len(suf) + 2:
                t = t[: -len(suf)]
                break
        if t and t not in _LEGAL_TOKENS:
            cleaned_tokens.append(t)
    tokens = cleaned_tokens
    if tokens:
        return " ".join(tokens)
    fallback = re.sub(r"[^a-z0-9]+", " ", plain).strip()
    return fallback


_GROUPEMENT_PREFIX_RE = re.compile(
    r"^(?:groupement(?:\s+(?:d\s*['’]?\s*entreprises|conjoint|solidaire|momentane))?|g\.?m\.?e\.?)\s*[:\-]?\s+",
    re.IGNORECASE,
)
_GROUPEMENT_SPLIT_RE = re.compile(r"\s+(?:et|&)\s+|\s*[/+,]\s*", re.IGNORECASE)


def company_group_key(name: str) -> str:
    """Space-insensitive grouping key (`OMNI DATA` == `OMNIDATA`, `EL AMRANI` == `ELAMRANI`).

    Also canonicalizes `Groupement` / `GPT` / `GROUP` / `GRP` / `GR` / `GME` consortium
    member order alphabetically (stripping `entre`, `mandataire`, city parens) so
    `GPT : NOVAQUA / TSOR` == `Gpt : TSOR / NOVAQUA`, while keeping consortia strictly
    separate from their standalone member companies.
    """
    if name:
        from src.engine.groupement_parser import parse_consortium, strip_arabic_company_prefix

        cleaned_name = strip_arabic_company_prefix(str(name))
        parsed = parse_consortium(cleaned_name)
        if parsed.is_consortium and len(parsed.members) >= 2:
            member_keys = sorted({
                k for m in parsed.members
                if (k := normalize_company_key(m).replace(" ", ""))
            })
            if len(member_keys) >= 2:
                return f"groupement{''.join(member_keys)}"
        return normalize_company_key(cleaned_name).replace(" ", "")
    return normalize_company_key(name).replace(" ", "")


def slugify(text: str) -> str:
    """Normalizes French/Arabic buyer names into a clean URL-safe slug"""
    if not text:
        return "acheteur-inconnu"
    text = text.lower().strip()
    text = re.sub(r'[àáâãäå]', 'a', text)
    text = re.sub(r'[èéêë]', 'e', text)
    text = re.sub(r'[ìíîï]', 'i', text)
    text = re.sub(r'[òóôõö]', 'o', text)
    text = re.sub(r'[ùúûü]', 'u', text)
    text = re.sub(r'[ç]', 'c', text)
    text = re.sub(r'[^a-z0-9]+', '-', text)
    return text.strip('-') or "acheteur-inconnu"
