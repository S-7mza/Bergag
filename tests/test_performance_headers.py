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
        "icons.js?v=20261214a",
        "ao_types.js?v=20261225a",
        "store.js?v=20261229p8",
        "notifications_center.js?v=20261230d",
        "jobs_center.js?v=20261218b",
        "pwa.js?v=20261223b",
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
    assert 'rel="preload" as="image" href="/static/img/mascot/hero/base.webp?v=20261230e" fetchpriority="high"' in qa
    assert "aspect-ratio: 1 / 1;" in qa
