"""Contract tests for Mostachar Mascot Tiered Assets, PWA icons, and T3 component."""

from pathlib import Path
import json


STATIC = Path("src/api/static")
TEMPLATES = Path("src/api/templates")


def test_mascot_asset_tiers_and_size_budgets():
    # T0: PWA icons & notification badge
    for rel, max_kb in [
        ("icons/icon-180.png", 40),
        ("icons/icon-192.png", 40),
        ("icons/icon-512.png", 100),
        ("icons/icon-maskable-512.png", 80),
        ("icons/badge-96.png", 10),
        ("icons/favicon-64.png", 15),
        # T1 & T2
        ("img/mascot/mascot-bust-160.webp", 20),
        ("img/mascot/mascot-med-384.webp", 45),
        # T3 lazy hero layers (~90 KB total)
        ("img/mascot/hero/base.webp", 75),
        ("img/mascot/hero/head.webp", 40),
        ("img/mascot/hero/pen.webp", 20),
        ("img/mascot/hero/point.webp", 20),
    ]:
        p = STATIC / rel
        assert p.exists(), f"Missing mascot asset: {p}"
        size_kb = p.stat().st_size / 1024
        assert size_kb <= max_kb, f"{rel} too large: {size_kb:.1f} KB > {max_kb} KB"


def test_pwa_manifest_and_sw_precache_mascot():
    manifest = json.loads((STATIC / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["background_color"] == "#0f172a"
    assert manifest["theme_color"] == "#0f172a"

    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    for asset in (
        "/static/icons/badge-96.png",
        "/static/icons/favicon-64.png",
        "/static/img/mascot/mascot-bust-160.webp",
        "/static/img/mascot/mascot-med-384.webp",
    ):
        assert asset in sw, f"{asset} missing from sw.js PRECACHE_ASSETS"
    assert "badge: '/static/icons/badge-96.png'" in sw


def test_t3_mascot_component_invariants():
    js = (STATIC / "js/components/mostachar_mascot.js").read_text(encoding="utf-8")
    # Zero WebGL contexts, zero global button mutations
    assert "getContext('webgl')" not in js
    assert 'getContext("webgl")' not in js
    assert "document.querySelectorAll('button')" not in js
    assert 'document.querySelectorAll("button")' not in js
    # Scoped visibility/motion pausing & reduced motion support
    assert "IntersectionObserver" in js
    assert "visibilitychange" in js
    assert "prefers-reduced-motion: reduce" in js
    # Public API & trust-safe celebration
    assert "window.MostacharMascot" in js
    assert "celebrate" in js
    assert "Indicatif" in js or "Vérifiez chaque pièce" in js
    # All 9 states mapped
    for st in ("idle", "listening", "thinking", "researching", "comparing", "speaking", "ready", "uncertain", "signing"):
        assert st in js


def test_no_legacy_b_logo_headers_and_mobile_bar_wired():
    # Ensure mobile bottom bar now mounts T1 mascot avatar
    drawer = (TEMPLATES / "partials/agent_chat_drawer.html").read_text(encoding="utf-8")
    assert "ms-mobile-bar-avatar" in drawer
    assert "ms-desktop-launcher-avatar" in drawer

    # Ensure key public/auth pages have retired the old '>B</div>' brand mark
    for rel in (
        "partials/_navbar.html",
        "partials/_landing_subscription.html",
        "pages/quick_access.html",
        "pages/decouvrir.html",
        "pages/login.html",
        "pages/signup.html",
        "pages/forgot_password.html",
        "pages/contact.html",
        "pages/conditions.html",
        "pages/confidentialite.html",
        "pages/share_view.html",
        "pages/radar_share_view.html",
        "index.html",
    ):
        txt = (TEMPLATES / rel).read_text(encoding="utf-8")
        assert ">B</div>" not in txt, f"Legacy B logo found in {rel}"
        assert ">M</div>" not in txt, f"Legacy M logo found in {rel}"
