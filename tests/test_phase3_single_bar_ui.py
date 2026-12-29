"""Phase 3 offline tests: one screen, one 8px bar, accessibility, zero fake timer,
progressive 3-card notice view, wake lock, cancel confirmation, and modal-to-page handoff.
"""

from __future__ import annotations

from pathlib import Path


def test_offer_analysis_has_single_8px_bar_and_a11y_contract():
    html = Path("src/api/templates/pages/offer_analysis.html").read_text(encoding="utf-8")
    # One 8px (h-2) sticky bar with role="progressbar" and live polite region
    assert 'role="progressbar"' in html
    assert ':aria-valuenow="barTotalPct"' in html
    assert ':aria-valuetext="barAriaValueText"' in html
    assert 'aria-live="polite"' in html
    assert 'x-text="stageAnnouncement"' in html
    # 3 segment labels matching the 3 progressive cards
    assert "Éligibilité" in html and "Prix" in html and "Dossier" in html
    assert "Puis-je soumissionner ?" in html
    assert "À quel prix ?" in html
    assert "Que préparer ?" in html
    # Stopped & Incomplete actions
    assert "Reprendre" in html
    assert "resumeActiveRun()" in html
    assert "Vérifier" in html
    # Overflow cancel with confirmation
    assert "Annuler l’analyse" in html
    assert "cancelConfirmOpen" in html
    assert "cancelActiveRun()" in html
    # Old fake-percent spinner block removed
    assert "runningProgress || 25" not in html
    assert "runningElapsed || 0" not in html
    # Zero truncation in the 3-line bar status
    bar_idx = html.index('role="progressbar"')
    bar_chunk = html[bar_idx : bar_idx + 3500]
    assert "truncate" not in bar_chunk


def test_offer_analysis_js_removes_fake_ramp_and_uses_server_state():
    js = Path("src/api/static/js/pages/offer_analysis.js").read_text(encoding="utf-8")
    # Fake linear ramp removed
    assert "18 + this.runningElapsed * 3" not in js
    # Real server-derived bar, monotonic clamp, 10s shimmer, coarse ETA, wake lock, SSE + visibility refetch
    assert "this._barMaxPct" in js
    assert "this._serverClockOffsetMs" in js
    assert "barIsShimmering" in js
    assert "barIsSlow" in js
    assert "formatCoarseEta" in js
    assert "navigator.wakeLock" in js
    assert "new EventSource(" in js
    assert "visibilitychange" in js
    assert "attachServerRun(" in js
    assert "urlParams.get('run_id')" in js
    # 60s blocking OCR poll removed from uploadDceAndRun
    up_idx = js.index("async uploadDceAndRun(")
    up_chunk = js[up_idx : up_idx + 3200]
    assert "ocr-status" not in up_chunk


def test_radar_dossiers_hands_off_straight_to_analyse_page():
    js = Path("src/api/static/js/components/radar_dossiers.js").read_text(encoding="utf-8")
    assert "/dossier/${portalId}/analyse?run_id=" in js


def test_css_shimmer_respects_prefers_reduced_motion():
    css = Path("src/api/static/css/moustashar.css").read_text(encoding="utf-8")
    assert ".ms-bar-shimmer" in css
    assert "prefers-reduced-motion: reduce" in css
    assert ".ms-bar-shimmer::after" in css
