import re
import unicodedata

_LEGAL_TOKENS = {
    "ste", "societe", "ets", "etablissement", "etablissements",
    "sarl", "sarlau", "au", "sa", "sas", "snc", "gie", "suarl",
}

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
    "ouverture des plis",
    "sans suite",
    "infructueux",
)


def is_non_company_winner(name: str | None) -> bool:
    """Returns True when a `winner_name` value is empty, a placeholder, or an attribution rule phrase."""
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
    return False


def normalize_company_key(name: str) -> str:
    """Normalizes Moroccan company names into a canonical deduplication key."""
    if not name:
        return ""
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", name.lower().strip())
        if not unicodedata.combining(c)
    )
    # Collapse dotted acronyms ("s.a.r.l." -> "sarl") but keep "tera.ma" style names intact
    plain = re.sub(r"\b(?:[a-z]\.){2,}[a-z]?\b\.?", lambda m: m.group(0).replace(".", ""), plain)
    plain = re.sub(r"[^a-z0-9]+", " ", plain)
    tokens = [t for t in plain.split() if t and t not in _LEGAL_TOKENS]
    return " ".join(tokens) if tokens else plain.strip()


def company_group_key(name: str) -> str:
    """Space-insensitive grouping key (`OMNI DATA` == `OMNIDATA`, `EL AMRANI` == `ELAMRANI`)."""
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
