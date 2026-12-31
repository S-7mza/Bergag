"""Offline tests for Lighthouse performance optimizations: deferred head scripts,
async Google Fonts, right-sized WebP navbar logo, and immutable static Cache-Control.
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app


def test_base_html_defers_core_scripts_and_async_fonts():
    html = Path("src/api/templates/layouts/base.html").read_text(encoding="utf-8")
    assert 'media="print" onload="this.media=\'all\'"' in html
    assert "<noscript><link href=\"https://fonts.googleapis.com" in html
    for script in (
        "api.js?v=20261230c",
        "labels.js?v=20261225a",
        "icons.js?v=20261230d",
        "ao_types.js?v=20261225a",
        "store.js?v=20261229p8",
        "notifications_center.js?v=20261230d",
        "jobs_center.js?v=20261218b",
        "pwa.js?v=20261231a",
        "markdown.js?v=20261229a",
    ):
        assert f'src="/static/js/core/{script}" defer' in html


def test_navbar_and_landing_use_80px_webp_logo():
    logo = Path("src/api/static/img/mascot/mascot-logo-80.webp")
    assert logo.exists()
    assert logo.stat().st_size <= 5000

    landing = Path("src/api/templates/partials/_landing_subscription.html").read_text(encoding="utf-8")
    assert "/static/icons/icon-192.png" not in landing
    assert "/static/img/mascot/mascot-logo-80.webp" in landing

    navbar = Path("src/api/templates/partials/_navbar.html").read_text(encoding="utf-8")
    assert "/static/icons/icon-192.png" not in navbar
    assert "/static/img/mascot/mascot-logo-80.webp" in navbar

    for tpl in Path("src/api/templates").rglob("*.html"):
        assert 'src="/static/icons/icon-192.png"' not in tpl.read_text(encoding="utf-8"), str(tpl)


def test_static_cache_control_headers():
    client = TestClient(app)

    r_ver = client.get("/static/img/mascot/mascot-logo-80.webp?v=20261230a")
    assert r_ver.status_code == 200
    assert r_ver.headers.get("cache-control") == "public, max-age=31536000, immutable"

    r_img = client.get("/static/img/mascot/mascot-bust-160.webp")
    assert r_img.status_code == 200
    assert r_img.headers.get("cache-control") == "public, max-age=2592000"

    r_sw = client.get("/static/sw.js")
    assert r_sw.status_code == 200
    assert "no-cache" in (r_sw.headers.get("cache-control") or "")

    r_man = client.get("/static/manifest.json")
    assert r_man.status_code == 200
    assert r_man.headers.get("cache-control") == "public, max-age=3600"


def test_mascot_containers_reserve_space_and_preload_lcp():
    dec = Path("src/api/templates/pages/decouvrir.html").read_text(encoding="utf-8")
    assert 'rel="preload" as="image" href="/static/img/mascot/hero/base.webp?v=20261230e" fetchpriority="high"' in dec
    assert "min-height: 204px;" in dec

    qa = Path("src/api/templates/pages/quick_access.html").read_text(encoding="utf-8")
    assert 'rel="preload" as="image" href="/static/img/mascot/mascot-hero-240.webp?v=20261230a" fetchpriority="high"' in qa
    assert 'href="/static/img/mascot/hero/base.webp' not in qa
    assert 'data-defer-mount="idle"' in qa
    assert 'x-if="sectorDropdownOpen"' in qa
    assert "aspect-ratio: 1 / 1;" in qa
    assert Path("src/api/static/img/mascot/mascot-hero-240.webp").stat().st_size <= 20000


def test_self_hosted_alpine_and_landing_skips_app_css():
    alpine = Path("src/api/static/js/vendor/alpine-3.17.6.min.js")
    assert alpine.exists() and alpine.stat().st_size > 30000

    base = Path("src/api/templates/layouts/base.html").read_text(encoding="utf-8")
    assert "/static/js/vendor/alpine-3.17.6.min.js?v=3.17.6" in base
    assert "cdn.jsdelivr.net/npm/alpinejs" not in base

    client = TestClient(app)
    r_alp = client.get("/static/js/vendor/alpine-3.17.6.min.js?v=3.17.6")
    assert r_alp.status_code == 200
    assert r_alp.headers.get("cache-control") == "public, max-age=31536000, immutable"

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "/static/css/app.css" not in r_home.text
    assert "cdn.jsdelivr.net" not in r_home.text


def test_public_landing_pages_skip_authenticated_app_js():
    client = TestClient(app)

    r_home = client.get("/")
    assert r_home.status_code == 200
    home_html = r_home.text
    assert "/static/js/core/api.js" in home_html
    assert "/static/js/core/store.js" in home_html
    for dropped in (
        "htmx.min.js",
        "/static/js/core/pwa.js",
        "/static/js/core/notifications_center.js",
        "/static/js/core/jobs_center.js",
        "/static/js/core/markdown.js",
        "/static/js/core/ux_feedback.js",
        "/static/js/core/title_preview.js",
        "/static/js/core/workspace_history.js",
        "$store.jobs",
        "$store.pwa",
    ):
        assert dropped not in home_html, f"unexpected {dropped} on /"

    r_dec = client.get("/decouvrir")
    assert r_dec.status_code == 200
    dec_html = r_dec.text
    for dropped in (
        "htmx.min.js",
        "/static/js/core/api.js",
        "/static/js/core/store.js",
        "/static/js/core/pwa.js",
        "/static/js/core/notifications_center.js",
        "/static/js/core/jobs_center.js",
        "$store.app.toasts",
        "$store.jobs",
        "$store.pwa",
    ):
        assert dropped not in dec_html, f"unexpected {dropped} on /decouvrir"
