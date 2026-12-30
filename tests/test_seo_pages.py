"""Offline tests for Phase 0, Phase 2 (Arabic SSR + hreflang), and Phase 3
(Sector hubs + Décret 2-22-431 pillar guides + dynamic sitemap / llms.txt).
"""

from __future__ import annotations

import re
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.routes.seo_pages import LEGAL_NOTICE, SEO_GUIDES, SEO_SECTORS
from src.database.session import get_db_session


@pytest.fixture
def client():
    mock_session = AsyncMock()
    mock_session.execute.side_effect = RuntimeError("offline test db")
    app.dependency_overrides[get_db_session] = lambda: mock_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db_session, None)


def test_mirror_host_and_private_routes_are_noindexed(client):
    r_mirror_robots = client.get("/robots.txt", headers={"x-forwarded-host": "bergag.nexenflow.com"})
    assert r_mirror_robots.status_code == 200
    assert "Disallow: /" in r_mirror_robots.text
    assert "Sitemap:" not in r_mirror_robots.text
    assert r_mirror_robots.headers.get("x-robots-tag") == "noindex, nofollow"

    r_mirror_home = client.get("/", headers={"x-forwarded-host": "bergag.nexenflow.com"})
    assert r_mirror_home.status_code == 200
    assert r_mirror_home.headers.get("x-robots-tag") == "noindex, nofollow"

    r_radar = client.get("/radar")
    assert r_radar.headers.get("x-robots-tag") == "noindex, nofollow"

    r_docs = client.get("/documents")
    assert r_docs.headers.get("x-robots-tag") == "noindex, nofollow"

    r_canon_robots = client.get("/robots.txt", headers={"x-forwarded-host": "mostachar.ma"})
    assert "Allow: /secteurs" in r_canon_robots.text
    assert "Allow: /guides" in r_canon_robots.text
    assert "Allow: /ar/" in r_canon_robots.text
    assert "Sitemap: https://mostachar.ma/sitemap.xml" in r_canon_robots.text


def test_core_fr_meta_lengths_hreflang_and_breadcrumbs(client):
    for path, ar_alt in (
        ("/", "https://mostachar.ma/ar/"),
        ("/decouvrir", "https://mostachar.ma/ar/decouvrir"),
        ("/contact", "https://mostachar.ma/ar/contact"),
        ("/inscription", "https://mostachar.ma/ar/inscription"),
    ):
        r = client.get(path)
        assert r.status_code == 200, path
        html = r.text
        m_desc = re.search(r'<meta[^>]+name="description"[^>]+content="([^"]+)"', html)
        assert m_desc is not None, path
        assert 90 <= len(m_desc.group(1)) <= 160, f"{path}: desc len={len(m_desc.group(1))}"
        assert f'hreflang="ar-MA" href="{ar_alt}"' in html
        assert 'hreflang="fr-MA"' in html
        if path != "/":
            assert '"BreadcrumbList"' in html


def test_arabic_ssr_pages_render_rtl_with_hreflang(client):
    for path, fr_path in (
        ("/ar/", "https://mostachar.ma/"),
        ("/ar/decouvrir", "https://mostachar.ma/decouvrir"),
        ("/ar/contact", "https://mostachar.ma/contact"),
        ("/ar/inscription", "https://mostachar.ma/inscription"),
    ):
        r = client.get(path)
        assert r.status_code == 200, path
        html = r.text
        assert 'lang="ar" dir="rtl"' in html
        assert f'hreflang="fr-MA" href="{fr_path}"' in html
        assert f'hreflang="ar-MA" href="https://mostachar.ma{path}"' in html
        assert "/static/js/core/pwa.js" not in html
        assert "alpine-3.17.6" not in html

    assert client.get("/ar/inexistant").status_code == 404


def test_sector_and_guide_pages_render_cleanly_with_legal_invariant(client):
    assert client.get("/secteurs").status_code == 200
    assert client.get("/secteurs/inconnu").status_code == 404
    for s in SEO_SECTORS:
        r = client.get(f"/secteurs/{s['slug']}")
        assert r.status_code == 200, s["slug"]
        assert f'<link rel="canonical" href="https://mostachar.ma/secteurs/{s["slug"]}">' in r.text
        assert '"BreadcrumbList"' in r.text
        assert '"CollectionPage"' in r.text
        assert LEGAL_NOTICE in r.text

    assert client.get("/guides").status_code == 200
    assert client.get("/guides/inconnu").status_code == 404
    for g in SEO_GUIDES:
        r = client.get(f"/guides/{g['slug']}")
        assert r.status_code == 200, g["slug"]
        assert f'<link rel="canonical" href="https://mostachar.ma/guides/{g["slug"]}">' in r.text
        assert '"Article"' in r.text
        assert '"BreadcrumbList"' in r.text
        assert LEGAL_NOTICE in r.text


def test_sitemap_and_llms_txt_cover_all_seo_urls(client):
    r_sm = client.get("/sitemap.xml", headers={"x-forwarded-host": "bergag.nexenflow.com"})
    assert r_sm.status_code == 200
    sm = r_sm.text
    assert "bergag.nexenflow.com" not in sm
    assert 'xmlns:xhtml="http://www.w3.org/1999/xhtml"' in sm
    assert 'hreflang="ar-MA" href="https://mostachar.ma/ar/"' in sm
    assert "<loc>https://mostachar.ma/secteurs/informatique-digital</loc>" in sm
    assert "<loc>https://mostachar.ma/guides/decret-2-22-431-marches-publics</loc>" in sm

    r_llms = client.get("/llms.txt")
    assert r_llms.status_code == 200
    llms = r_llms.text
    assert "https://mostachar.ma/ar/" in llms
    assert "https://mostachar.ma/secteurs/informatique-digital" in llms
    assert "https://mostachar.ma/guides/bons-de-commande-article-91" in llms
