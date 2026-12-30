"""Contract tests for P0 + P1 + P2 analysis CTA flow, async 202 guard,
DCE modal progress-above-the-fold layout, non-admin copy, and unified entry routes.
"""

from __future__ import annotations

from pathlib import Path


def test_offer_analysis_async_202_finally_guard():
    js = Path("src/api/static/js/pages/offer_analysis.js").read_text(encoding="utf-8")
    assert "let attachedAsync = false;" in js
    assert "attachedAsync = true;" in js
    assert "const stillRunningOnServer = Boolean(" in js
    assert "if (!attachedAsync || !stillRunningOnServer)" in js
    assert "analysisMascotClass" in js
    assert "toggleDceGuide()" in js


def test_offer_analysis_cta_hierarchy_and_error_gating():
    html = Path("src/api/templates/pages/offer_analysis.html").read_text(encoding="utf-8")
    # runError must never show while actively running or when the single bar is active
    assert 'x-show="runError && !running && !showSingleBar"' in html
    # Manual prompt button gated on admin role + terminal/quota failure
    assert "x-show=\"$store.app.currentUser?.role === 'admin'" in html
    assert "copyManualPrompt()" in html
    # Header CTA hierarchy: Relancer demoted, Préparer l'offre promoted to emerald primary
    relancer_idx = html.index("↻ Relancer")
    relancer_chunk = html[max(0, relancer_idx - 550) : relancer_idx]
    assert "bg-emerald-600" not in relancer_chunk
    assert "x-show=\"report && !running\"" in relancer_chunk
    preparer_idx = html.index("Préparer l'offre →")
    preparer_chunk = html[max(0, preparer_idx - 350) : preparer_idx]
    assert "bg-emerald-500" in preparer_chunk
    # Readiness strip & optional quick prompt hidden while single bar is active
    assert '!isPostMortemReport && !isPostMortemEligible && !showSingleBar' in html
    assert 'x-show="optionalQuickPrompt && !showSingleBar"' in html
    # Compact mascot inside sticky single bar
    assert "analysisMascotClass" in html


def test_dce_modal_and_wizard_progress_precedes_visual_guide():
    oa_html = Path("src/api/templates/pages/offer_analysis.html").read_text(encoding="utf-8")
    assert "Étape 1/2" not in oa_html
    assert "3 · 📤 Importer le .ZIP DCE" not in oa_html
    assert "2 · 📤 Importer le .ZIP DCE" in oa_html
    assert oa_html.index("dceUploadPhase") < oa_html.index('partials/_dce_visual_guide.html')
    assert 'x-show="!dceUploading" @click="continueWithoutDce()"' in oa_html

    w_html = Path("src/api/templates/partials/expert_prompt_tools.html").read_text(encoding="utf-8")
    upload_idx = w_html.index("attachmentUploadPhase")
    ocr_idx = w_html.index("Extraction OCR :")
    files_idx = w_html.index("Pièces détectées (")
    guide_idx = w_html.index('partials/_dce_visual_guide.html')
    assert upload_idx < guide_idx
    assert ocr_idx < guide_idx
    assert files_idx < guide_idx
    # Step 1 continue button must not nudge skipping DCE with primary gradient
    assert "Continuer sans DCE (Étape 2) →" not in w_html
    assert "Continuer sans DCE (métadonnées seules)" in w_html
    assert ':disabled="attachmentUploading"' in w_html
    # Non-admin users never told to use hidden manual controls
    assert "Contactez un administrateur si besoin." in w_html
    assert "x-show=\"aiAutoStatus?.reason !== 'viewer' && $store.app.user?.role === 'admin'\"" in w_html
    # Step 2 manual button gated when auto-run is active
    assert "!aiAutoRunning && !fullAnalysisRunning && (manualModeOpen" in w_html
    # Step 3 footer switches cleanly to Terminer when no JSON proposals detected
    assert 'x-show="analysisWizardNoProposalsNotice" @click="closeAnalysisWizard()"' in w_html
    assert 'x-show="!analysisWizardNoProposalsNotice" @click="saveAoBrief()"' in w_html


def test_radar_dossiers_upload_uses_xhr_progress():
    js = Path("src/api/static/js/components/radar_dossiers.js").read_text(encoding="utf-8")
    up_idx = js.index("async uploadDceZip(")
    up_chunk = js[up_idx : up_idx + 2400]
    assert "new XMLHttpRequest()" in up_chunk
    assert "xhr.upload.onprogress" in up_chunk
    assert "this.attachmentUploadPct" in up_chunk
    assert "this.dceGuideOpen = false;" in up_chunk


def test_entry_ctas_route_to_unified_analyse_page():
    toolbar = Path("src/api/templates/partials/offer_top_toolbar.html").read_text(encoding="utf-8")
    assert "autorun=1" in toolbar
    assert "mode=post_mortem" in toolbar
    assert "runFullOfferAnalysis()" not in toolbar

    reasoning = Path("src/api/templates/partials/offer_ai_reasoning.html").read_text(encoding="utf-8")
    assert "autorun=1" in reasoning
    assert "mode=post_mortem" in reasoning
    assert "runFullOfferAnalysis()" not in reasoning


def test_offer_analysis_flat_underline_mobile_tabs():
    html = Path("src/api/templates/pages/offer_analysis.html").read_text(encoding="utf-8")
    assert 'id="analysis-tabs-nav"' in html
    assert "overflow-x-auto no-scrollbar" in html
    assert "selectTab('synthesis', $el)" in html
    assert "selectTab('documents', $el)" in html
    assert "selectTab('pricing', $el)" in html
    assert "selectTab('timeline', $el)" in html
    assert "selectTab('risks', $el)" in html
    assert "selectTab('audit', $el)" in html
    assert "hasMissingDocsFlag" in html
    assert "hasHighRiskFlag" in html
    assert "1 · Décision &amp; Q/R" not in html
    assert "bg-emerald-500 text-slate-950 font-bold border-emerald-400" not in html

    js = Path("src/api/static/js/pages/offer_analysis.js").read_text(encoding="utf-8")
    assert "selectTab(tabId" in js
    assert "get hasMissingDocsFlag()" in js
    assert "get hasHighRiskFlag()" in js


def test_bpde_line_simulator_decision_first_hierarchy():
    html = Path("src/api/templates/partials/cost_simulator_module.html").read_text(encoding="utf-8")
    # Deduplicated stepper labels
    assert "bpdeSimStepLabel(ln, idx)" in html
    assert "ln.ref || ('L' + (idx + 1))" not in html
    # Tier 1 price & validation core precedes blocking gaps, chips, and raw PDF excerpts
    pu_idx = html.index("PU achat HT retenu")
    val_idx = html.index("validateCurrentBpdeLineAndNext()")
    gaps_idx = html.index("À confirmer avant offre")
    wbs_idx = html.index("bpdeSimHasWbs && bpdeSimCurrentPlan?.previous_plan_summary")
    excerpts_idx = html.index("Preuves PDF brutes")
    assert pu_idx < val_idx < gaps_idx < excerpts_idx
    assert "bpdeSimHasWbs" in html
    assert wbs_idx > gaps_idx
    # Compact source badge helper replaces giant raw inline filename
    assert "bpdeSimShortSource(" in html
    # Market delta badge beside median
    assert "bpdeSimMarketDeltaPct" in html

    js = Path("src/api/static/js/pages/offer_analysis.js").read_text(encoding="utf-8")
    assert "bpdeSimExcerptsOpen: false" in js
    assert "bpdeSimRequirementsOpen: false" in js
    assert "bpdeSimStepLabel(ln, idx)" in js
    assert "bpdeSimShortSource(file, article)" in js
    assert "get bpdeSimMarketDeltaPct()" in js

    # Ensure valid Tailwind v3 opacity utilities and busted CSS cache tag
    assert "bg-rose-500/8" not in html
    assert "whitespace-nowrap tabular-nums" in html
    base = Path("src/api/templates/layouts/base.html").read_text(encoding="utf-8")
    assert "tailwind.min.css?v=20261226a" not in base
    assert "tailwind.min.css?v=20261230b" in base
