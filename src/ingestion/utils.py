import re
import unicodedata

_LEGAL_TOKENS = {
    "ste", "societe", "ets", "etablissement", "etablissements",
    "sarl", "sarlau", "au", "sa", "sas", "snc", "gie", "suarl",
}


def normalize_company_key(name: str) -> str:
    """Normalizes Moroccan company names into a canonical deduplication key."""
    if not name:
        return ""
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", name.lower().strip())
        if not unicodedata.combining(c)
    )
    plain = re.sub(r"[^a-z0-9]+", " ", plain)
    tokens = [t for t in plain.split() if t and t not in _LEGAL_TOKENS]
    return " ".join(tokens) if tokens else plain.strip()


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
