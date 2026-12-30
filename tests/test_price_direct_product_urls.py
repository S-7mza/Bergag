"""Offline tests for direct product URL resolution and currency formatting in supplier price research."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from src.engine.agent.price_research import (
    _is_deep_product_url,
    _is_safe_public_redirect_target,
    _pick_best_product_url_for_offer,
    resolve_grounding_redirect_urls,
    sanitize_grounded_offers,
)


def test_is_deep_product_url():
    assert _is_deep_product_url("https://digitronics.ma/produit/incl-12-dgc") is True
    assert _is_deep_product_url("https://www.jumia.ma/catalog/?q=x12") is True
    assert _is_deep_product_url("https://digitronics.ma/") is False
    assert _is_deep_product_url("https://digitronics.ma") is False
    assert _is_deep_product_url("https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc") is False


def test_is_safe_public_redirect_target():
    assert _is_safe_public_redirect_target("https://www.biougnach.ma/fr/clim-samsung.html") is True
    assert _is_safe_public_redirect_target("http://127.0.0.1:8000/secret") is False
    assert _is_safe_public_redirect_target("http://192.168.1.3/admin") is False
    assert _is_safe_public_redirect_target("https://localhost/test") is False
    assert _is_safe_public_redirect_target("https://vertexaisearch.cloud.google.com/grounding-api-redirect/xyz") is False


def test_pick_best_product_url_upgrades_homepage_to_matching_product():
    grounding = {
        "https://digitronics.ma/",
        "https://digitronics.ma/produit/tv-oled-55",
        "https://digitronics.ma/produit/climatiseur-inverter-incl-12-dgc",
    }
    upgraded = _pick_best_product_url_for_offer(
        current_url="https://digitronics.ma/",
        model_ref="INCL-12-DGC",
        product_title="Climatiseur Split Inverter 12000 BTU",
        grounding_urls=grounding,
    )
    assert upgraded == "https://digitronics.ma/produit/climatiseur-inverter-incl-12-dgc"

    # Keeps homepage when no deep URL exists for that domain
    fb = _pick_best_product_url_for_offer(
        current_url="https://megalife.ma/",
        model_ref="ABC",
        product_title="Clim",
        grounding_urls=grounding,
    )
    assert fb == "https://megalife.ma/"


def test_sanitize_grounded_offers_upgrades_homepage_automatically():
    raw_offers = [
        {
            "supplier_name": "Biougnach Electro",
            "product_title": "Climatiseur Samsung AR50F12C1RH/R",
            "model_ref": "AR50F12C1RH/R",
            "match_type": "exact",
            "price_raw": 5799,
            "currency": "MAD",
            "tax_basis": "TTC",
            "source_url": "https://www.biougnach.ma/",
        },
        {
            "supplier_name": "Ariha Froid",
            "product_title": "Climatiseur 12000 BTU",
            "model_ref": "climatiseur split 12000",
            "match_type": "exact",
            "price_raw": 4300,
            "currency": "MAD",
            "tax_basis": "UNKNOWN",
            "source_url": "https://climatisationmaroc.com/",
        },
    ]
    grounding = {
        "https://www.biougnach.ma/",
        "https://www.biougnach.ma/fr/climatiseur-samsung-ar50f12c1rh-r.html",
        "https://climatisationmaroc.com/",
    }
    cleaned = sanitize_grounded_offers(raw_offers, grounding, query_ref="12000 BTU")
    assert cleaned[0]["source_url"] == "https://www.biougnach.ma/fr/climatiseur-samsung-ar50f12c1rh-r.html"
    assert cleaned[0]["verification_status"] == "GROUNDED_WEB"
    assert cleaned[1]["source_url"] == "https://climatisationmaroc.com/"


def test_resolve_grounding_redirect_urls_reads_location_header():
    fake_resp = MagicMock()
    fake_resp.status_code = 302
    fake_resp.headers = {"location": "https://www.jumia.ma/sharp-climatiseur-ae-ay-x12ctep-12345.html"}

    fake_client = AsyncMock()
    fake_client.head = AsyncMock(return_value=fake_resp)
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=False)

    raw_urls = {
        "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQ123",
        "https://jumia.ma/",
    }
    with patch("src.engine.agent.price_research.httpx.AsyncClient", return_value=fake_client):
        all_urls, domains, deep_urls = asyncio.run(resolve_grounding_redirect_urls(raw_urls))

    assert "https://www.jumia.ma/sharp-climatiseur-ae-ay-x12ctep-12345.html" in all_urls
    assert "https://www.jumia.ma/sharp-climatiseur-ae-ay-x12ctep-12345.html" in deep_urls
    assert "jumia.ma" in domains


def test_offer_analysis_template_has_produit_fallback_and_currency():
    html = Path("src/api/templates/pages/offer_analysis.html").read_text(encoding="utf-8")
    assert "offer_analysis.js?v=20261230p21" in html
    assert "isDirectProductUrl(ev.source_url)" in html
    assert "'produit ↗' : 'source ↗'" in html
    assert "formatPriceWithCurrency(ev.price_raw, ev.currency)" in html
