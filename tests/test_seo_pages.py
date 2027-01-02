"""Offline tests for Phase 0, Phase 2 (Arabic SSR + hreflang), and Phase 3
(Sector hubs + Décret 2-22-431 pillar guides + dynamic sitemap / llms.txt).
"""

from __future__ import annotations

import re
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.routes.seo_pages import INDEXNOW_KEY, LEGAL_NOTICE, SEO_GUIDES, SEO_SECTORS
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
        if path == "/ar/":
            assert "submitLogin()" in html
            assert "qa-sec-badge" in html
        elif path == "/ar/inscription":
            assert "landingSignupWidget" in html
            assert "إتمام التسجيل المجاني الآن" in html
        else:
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


def test_phase_a_redirects_favicon_indexnow_and_rich_results_gates(client):
    # A1: trailing slashes, /ar, /bienvenue, /fonctionnalites, /tarifs all return 301 HTTPS (zero 307/302)
    for bad_path, expected_suffix in (
        ("/decouvrir/", "/decouvrir"),
        ("/secteurs/", "/secteurs"),
        ("/guides/", "/guides"),
        ("/contact/", "/contact"),
        ("/ar", "/ar/"),
    ):
        r = client.get(bad_path, headers={"x-forwarded-host": "mostachar.ma"}, follow_redirects=False)
        assert r.status_code == 301, f"{bad_path} returned {r.status_code}"
        assert r.headers["location"] == f"https://mostachar.ma{expected_suffix}"

    r_b = client.get("/bienvenue?sector=etudes_conseil", follow_redirects=False)
    assert r_b.status_code == 301
    assert r_b.headers["location"] == "/inscription?sector=etudes_conseil"

    for alias in ("/fonctionnalites", "/tarifs"):
        r_a = client.get(alias, follow_redirects=False)
        assert r_a.status_code == 301

    # A4: /favicon.ico returns real 200 icon, not 204; /login header matches meta noindex, follow
    r_fav = client.get("/favicon.ico")
    assert r_fav.status_code == 200
    assert r_fav.headers["content-type"] == "image/png"
    assert len(r_fav.content) > 100

    r_login = client.get("/login")
    assert r_login.headers.get("x-robots-tag") == "noindex, follow"

    # A6: IndexNow key file served at /{INDEXNOW_KEY}.txt
    r_in = client.get(f"/{INDEXNOW_KEY}.txt")
    assert r_in.status_code == 200
    assert r_in.text.strip() == INDEXNOW_KEY

    # A4: Article JSON-LD includes image and >= 3 FAQs per guide (except 2-FAQ intro guides)
    for g in SEO_GUIDES:
        r_g = client.get(f"/guides/{g['slug']}")
        assert '"image": ["https://mostachar.ma/og-image.png"]' in r_g.text
        assert len(g["faqs"]) >= 2

    # A3: /ar/inscription is linked from /ar/ and /ar/decouvrir (no longer an orphan)
    assert 'href="/ar/inscription"' in client.get("/ar/").text
    assert 'href="/ar/inscription"' in client.get("/ar/decouvrir").text

    # A5: /contact, /inscription, /conditions, /confidentialite drop heavy authenticated assets
    for pub in ("/contact", "/inscription", "/conditions", "/confidentialite"):
        html = client.get(pub).text
        assert "/static/js/core/pwa.js" not in html, pub
        assert "htmx.min.js" not in html, pub
        assert "/static/css/app.css" not in html, pub

    # A7: homepage has no dev 'cactus' placeholder, has contactPoint, and links to /ar/
    home_html = client.get("/").text
    assert "ex: cactus" not in home_html
    assert '"ContactPoint"' in home_html
    assert 'href="/ar/"' in home_html


def test_phase_c_new_sectors_oab_calculator_and_arabic_guides(client):
    # 2 new high-volume DB sectors
    for slug in ("communication-event", "hotellerie-restauration"):
        r = client.get(f"/secteurs/{slug}")
        assert r.status_code == 200
        assert f"https://mostachar.ma/secteurs/{slug}" in r.text
        assert LEGAL_NOTICE in r.text

    # Art. 44 interactive OAB & Prix de Référence calculator + WebApplication schema
    r_oab = client.get("/guides/offre-anormalement-basse-article-44")
    assert r_oab.status_code == 200
    assert 'id="calculateur-oab"' in r_oab.text
    assert '"WebApplication"' in r_oab.text
    assert LEGAL_NOTICE in r_oab.text

    # 5 Arabic pillar guides: 4 pair 1:1 with matching FR guides; Award results stays AR-only
    for ar_slug in (
        "bons-de-commande-article-91",
        "marchespublics-gov-ma-mode-emploi",
        "decret-2-22-431-marches-publics",
        "dossier-administratif-technique-pieces",
    ):
        r_ar = client.get(f"/ar/guides/{ar_slug}")
        assert r_ar.status_code == 200
        assert 'lang="ar" dir="rtl"' in r_ar.text
        assert '"image": ["https://mostachar.ma/og-image.png?v=20270102a"]' in r_ar.text
        assert f'hreflang="fr-MA" href="https://mostachar.ma/guides/{ar_slug}"' in r_ar.text
        assert LEGAL_NOTICE in r_ar.text

        r_fr = client.get(f"/guides/{ar_slug}")
        assert r_fr.status_code == 200
        assert f'hreflang="ar-MA" href="https://mostachar.ma/ar/guides/{ar_slug}"' in r_fr.text

    # Printable checklists live in both FR and AR
    r_ar_docs = client.get("/ar/guides/dossier-administratif-technique-pieces")
    assert 'id="checklist-documents-ar"' in r_ar_docs.text and "window.print()" in r_ar_docs.text

    # Upgraded FR guides include reform table (2-26-435) and printable checklist
    r_fr_bdc = client.get("/guides/bons-de-commande-article-91")
    assert "2-26-435" in r_fr_bdc.text and "800 000 DH" in r_fr_bdc.text
    r_fr_docs = client.get("/guides/dossier-administratif-technique-pieces")
    assert 'id="checklist-documents"' in r_fr_docs.text and "window.print()" in r_fr_docs.text

    r_ar_res = client.get("/ar/guides/resultats-marches-publics")
    assert r_ar_res.status_code == 200
    assert 'lang="ar" dir="rtl"' in r_ar_res.text
    assert '"image": ["https://mostachar.ma/og-image.png?v=20270102a"]' in r_ar_res.text
    assert 'hreflang="fr-MA"' not in r_ar_res.text
    assert LEGAL_NOTICE in r_ar_res.text

    assert client.get("/ar/guides/inexistant").status_code == 404

    sm = client.get("/sitemap.xml").text
    assert "<loc>https://mostachar.ma/secteurs/communication-event</loc>" in sm
    assert "<loc>https://mostachar.ma/secteurs/hotellerie-restauration</loc>" in sm
    assert "<loc>https://mostachar.ma/ar/guides/bons-de-commande-article-91</loc>" in sm
    assert "<loc>https://mostachar.ma/ar/guides/marchespublics-gov-ma-mode-emploi</loc>" in sm
    assert "<loc>https://mostachar.ma/ar/guides/decret-2-22-431-marches-publics</loc>" in sm
    assert "<loc>https://mostachar.ma/ar/guides/dossier-administratif-technique-pieces</loc>" in sm
    assert "<loc>https://mostachar.ma/ar/guides/resultats-marches-publics</loc>" in sm
    assert "<loc>https://mostachar.ma/guides/barometre-marches-publics-maroc</loc>" in sm
    assert "<loc>https://mostachar.ma/guides/quand-consulter-bons-de-commande-maroc</loc>" in sm

    r_baro = client.get("/guides/barometre-marches-publics-maroc")
    assert r_baro.status_code == 200
    assert '"@type": "Dataset"' in r_baro.text or '"Dataset"' in r_baro.text
    assert "https://mostachar.ma/guides/barometre-marches-publics-maroc" in r_baro.text
    assert LEGAL_NOTICE in r_baro.text

    r_timing = client.get("/guides/quand-consulter-bons-de-commande-maroc")
    assert r_timing.status_code == 200
    assert "14y656WoJ83" in r_timing.text
    assert "vendredi" in r_timing.text.lower()
    assert LEGAL_NOTICE in r_timing.text


