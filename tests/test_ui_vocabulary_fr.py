"""Guard against untranslated SaaS/English UI jargon on Moroccan user pages."""

from html.parser import HTMLParser
import re
from fastapi.testclient import TestClient

from src.api.main import app


client = TestClient(app)

USER_ROUTES = [
    "/",
    "/decouvrir",
    "/app",
    "/radar",
    "/pipeline",
    "/tuner",
    "/avis/409807",
    "/ao/10001065517",
    "/dossier/409807/preparer",
]

FORBIDDEN_VISIBLE_TERMS = [
    "Dashboard",
    "Checklist",
    "Sourcing",
    "RFQ",
    "Ticket typique",
    "Ticket moy.",
    "Swipe & Tune",
    "Benchmark",
    "Studio Expert",
    "EXCELLENT_MATCH",
    "GOOD_MATCH",
    "PARTIAL_MATCH",
    "LOW_MATCH",
    "NO-GO",
    "CONSIDER",
]


class _VisibleTextExtractor(HTMLParser):
    """Collect visible text nodes and human-facing attributes without breaking on `>=` inside attributes."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth == 0:
            for k, v in attrs:
                if k in ("title", "placeholder", "aria-label") and v:
                    if not v.lstrip().startswith(("{", "[")):
                        self.parts.append(v)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data.strip():
            self.parts.append(data)


def _extract_visible_text(raw_html: str) -> str:
    parser = _VisibleTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return re.sub(r"\s+", " ", " ".join(parser.parts)).strip()


def test_labels_js_helper_is_served_with_moroccan_french_mappings():
    res = client.get("/static/js/core/labels.js")
    assert res.status_code == 200
    body = res.text
    for expected in (
        "window.BergagLabels",
        "Pertinent",
        "À étudier",
        "Écarté",
        "Très forte adéquation",
        "Priorité 1",
    ):
        assert expected in body


def test_key_pages_load_labels_helper_and_avoid_english_saas_jargon():
    for route in USER_ROUTES:
        res = client.get(route)
        assert res.status_code == 200, f"{route} returned {res.status_code}"
        if route not in ("/", "/decouvrir"):
            assert "/static/js/core/labels.js" in res.text, f"{route} missing labels.js include"

        visible = _extract_visible_text(res.text)
        for term in FORBIDDEN_VISIBLE_TERMS:
            pattern = re.compile(r"\b" + re.escape(term) + r"\b")
            assert not pattern.search(visible), (
                f"Untranslated UI term {term!r} found in visible text of {route}"
            )
