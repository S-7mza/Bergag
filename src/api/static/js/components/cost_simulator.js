/**
 * Deterministic Parametric Cost & Moroccan Operating-Model Simulator (v3.1).
 * Exact formula parity with `src/engine/v3/cost_grounding.py`.
 * Works in both browser (`window.BergagCostSim`) and Node.js (`module.exports`) for automated parity tests.
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) {
        module.exports = api;
    }
    if (root) {
        root.BergagCostSim = api;
    }
})(typeof window !== 'undefined' ? window : globalThis, function () {
    'use strict';

    const DEFAULT_TJM_GRID_HT = {
        junior: 600,
        confirmed: 1000,
        senior: 1500,
        lead: 2000,
    };

    function r2(val) {
        return Math.round((Number(val) + Number.EPSILON) * 100) / 100;
    }

    const FREIGHT_ZONES = {
        hub: [0.02, 500, 6000],
        regional: [0.025, 750, 9000],
        remote: [0.04, 1800, 14000],
        south: [0.055, 3000, 20000],
    };

    function computeMoroccanIndirectsHt(opts) {
        const direct = Number(opts?.direct_base_cost_ht || 0);
        if (direct <= 0) {
            return {
                logistics_ht: 0,
                caution_bank_fee_ht: 0,
                bfr_financing_ht: 0,
                sav_warranty_reserve_ht: 0,
                total_indirects_ht: 0,
            };
        }
        const isAo = String(opts?.source_type || 'bdc').toLowerCase() === 'ao';
        const annualRate = Number(opts?.annual_financing_rate ?? 0.075);
        const requiresSite = opts?.requires_site_delivery !== false;
        const warrantyMonths = Math.max(0, Math.min(parseInt(opts?.warranty_months ?? 12, 10) || 12, 60));
        const paymentDays = Math.max(0, Math.min(parseInt(opts?.payment_days ?? 90, 10) || 90, 240));
        const rawCautionPct = Number(opts?.caution_pct || 0);
        const rawRgPct = Number(opts?.retenue_garantie_pct || 0);
        const hasEffortWbs = Boolean(opts?.has_effort_wbs);

        let logistics = 0;
        if (requiresSite) {
            const zKey = Object.prototype.hasOwnProperty.call(FREIGHT_ZONES, opts?.freight_zone)
                ? opts.freight_zone
                : 'hub';
            const [ratePct, minHt, maxHt] = FREIGHT_ZONES[zKey];
            if (opts?.cold_chain) {
                logistics = r2(Math.min(Math.max(direct * ratePct * 1.25 + 1200, minHt + 1200), maxHt + 4000));
            } else {
                logistics = r2(Math.min(Math.max(direct * ratePct, minHt), maxHt));
            }
        }

        const effCautionPct = rawCautionPct > 0 ? rawCautionPct : (isAo ? 1.5 : 0);
        const cautionFee = effCautionPct > 0 ? r2(Math.max(direct * (effCautionPct / 100) * 0.025, 250)) : 0;

        const bfrBase = r2(direct * annualRate * (paymentDays / 365));
        const rgPct = (isAo && rawRgPct <= 0) ? 7.0 : rawRgPct;
        const rgMonths = Math.max(12, warrantyMonths);
        const bfrRg = rgPct > 0 ? r2(direct * (rgPct / 100) * annualRate * (rgMonths / 12)) : 0;
        const bfrTotal = r2(bfrBase + bfrRg);

        const savRate = hasEffortWbs ? 0.02 : 0.015;
        const savReserve = warrantyMonths > 0 ? r2(direct * savRate * (warrantyMonths / 12)) : 0;

        return {
            logistics_ht: logistics,
            caution_bank_fee_ht: cautionFee,
            bfr_financing_ht: bfrTotal,
            sav_warranty_reserve_ht: savReserve,
            total_indirects_ht: r2(logistics + cautionFee + bfrTotal + savReserve),
        };
    }

    const FTE_FACTORS = {
        '24_7': 3.8,
        day_6d: 1.15,
        day_5d: 1.08,
    };
    const SMIG_2026_EMPLOYER_HT = 4144.56;
    const SMIG_2026_LOADED_HT = 4560.0;

    function computeArchetypeLineHt(ln, overrides, discountPct) {
        const ai = (ln && ln.archetype_inputs) || null;
        if (!ai || !ai.kind) return null;
        const ov = (overrides && typeof overrides === 'object') ? overrides : {};
        const disc = Math.max(-30, Math.min(60, Number(discountPct || 0)));
        if (ai.kind === 'ad_media') {
            const vol = Math.max(0, Number(ov.target_volume ?? ai.target_volume ?? 0));
            const rate = Math.max(0, Number(ov.unit_rate_ht ?? ai.unit_rate_ht ?? 0));
            const fee = Math.max(0, Number(ov.agency_fee_ht ?? ai.agency_fee_ht ?? 0));
            const crea = Math.max(0, Number(ov.creative_ht ?? ai.creative_ht ?? 0));
            if (vol <= 0 || rate <= 0) return { cost_ht: 0, legal_floor_ht: 0, kind: 'ad_media' };
            const units = ai.metric === 'impression_1k' ? (vol / 1000) : vol;
            const mediaHt = units * rate * (1 - disc / 100);
            return { cost_ht: r2(mediaHt + fee + crea), legal_floor_ht: 0, kind: 'ad_media' };
        }
        if (ai.kind === 'labor_fte') {
            const postes = Math.max(0, Number(ov.postes ?? ai.postes ?? 0));
            const cov = Object.prototype.hasOwnProperty.call(FTE_FACTORS, ov.coverage || ai.coverage)
                ? (ov.coverage || ai.coverage)
                : '24_7';
            const factor = FTE_FACTORS[cov];
            const months = Math.max(1, Math.min(60, Number(ov.months ?? ai.months ?? 12)));
            const nightPct = Math.max(0, Math.min(40, Number(ov.night_pct ?? ai.night_pct ?? 0)));
            const consMo = Math.max(0, Number(ov.consumables_monthly_ht ?? ai.consumables_monthly_ht ?? 0));
            const uniUnit = Math.max(0, Number(ai.uniforms_per_fte_ht ?? 600));
            const floorMonthly = Number(ai.smig_floor_monthly ?? SMIG_2026_EMPLOYER_HT);
            const loadedMonthly = Number(ai.loaded_monthly ?? SMIG_2026_LOADED_HT);
            if (postes <= 0) return { cost_ht: 0, legal_floor_ht: 0, kind: 'labor_fte' };
            const fte = postes * factor;
            const legalFloor = r2((fte * floorMonthly * months) + (consMo * months) + (fte * uniUnit));
            const baseHt = r2(((fte * loadedMonthly * (1 + nightPct / 100) * months) + (consMo * months) + (fte * uniUnit)) * (1 - disc / 100));
            return { cost_ht: baseHt, legal_floor_ht: legalFloor, kind: 'labor_fte', fte: Math.round(fte * 10) / 10 };
        }
        if (ai.kind === 'per_diem') {
            const hc = Math.max(0, Number(ov.headcount ?? ai.headcount ?? 0));
            const days = Math.max(1, Number(ov.days ?? ai.days ?? 1));
            const rate = Math.max(0, Number(ov.unit_rate_ht ?? ai.unit_rate_ht ?? 0));
            const fixed = Math.max(0, Number(ov.fixed_logistics_ht ?? ai.fixed_logistics_ht ?? 0));
            if (hc <= 0 || rate <= 0) return { cost_ht: 0, legal_floor_ht: 0, kind: 'per_diem' };
            return { cost_ht: r2((hc * days * rate * (1 - disc / 100)) + fixed), legal_floor_ht: 0, kind: 'per_diem' };
        }
        return null;
    }

    function checkComplianceWarnings(groundedCost, simEval, opts) {
        const warnings = [];
        if (!simEval) return warnings;
        const gc = groundedCost || {};
        const domArch = String(gc.dominant_archetype || '');
        const isAo = String(opts?.source_type || 'bdc').toLowerCase() === 'ao';
        const isEtudes = Boolean(opts?.is_etudes);
        const tvaRate = Number(opts?.tva_rate ?? gc.tva_rate_used ?? 20);
        const estimateTtc = Number(opts?.estimate_ttc || 0);
        const refPriceHt = Number(opts?.awarded_amount_ht || 0);
        const refPriceTtc = refPriceHt > 0 ? refPriceHt * (1 + tvaRate / 100) : 0;

        // 1. SMIG 2026 legal employer floor violation
        if (simEval.legal_floor_ht > 0 && simEval.direct_ht > 0 && simEval.direct_ht < simEval.legal_floor_ht) {
            warnings.push({
                code: 'SMIG_FLOOR_VIOLATION',
                severity: 'critical',
                title: 'Sous le plancher légal SMIG 2026',
                detail: `Votre coût direct (${Math.round(simEval.direct_ht).toLocaleString('fr-FR')} DH HT) est inférieur au minimum légal employeur (${Math.round(simEval.legal_floor_ht).toLocaleString('fr-FR')} DH HT — SMIG 3 423 DH brut + CNSS/AMO + relève).`,
            });
        } else if (domArch === 'LABOR_FTE_FLOOR' && refPriceHt > 0 && simEval.legal_floor_ht > 0 && refPriceHt < simEval.legal_floor_ht) {
            warnings.push({
                code: 'SMIG_PRICE_VIOLATION',
                severity: 'critical',
                title: 'Prix cible inférieur au plancher légal SMIG 2026',
                detail: `Le prix de référence (${Math.round(refPriceHt).toLocaleString('fr-FR')} DH HT) ne couvre pas le minimum légal SMIG + CNSS/AMO (${Math.round(simEval.legal_floor_ht).toLocaleString('fr-FR')} DH HT).`,
            });
        }

        // 2. Moroccan Decree 2-22-431 Art. 44 abnormally low bid (OAB) warning on AO (excluding études)
        if (isAo && !isEtudes && estimateTtc > 0 && refPriceTtc > 0) {
            const isWorks = domArch === 'WORKS_SDP' || Boolean(opts?.is_works);
            const dropPct = isWorks ? 20 : 25;
            const oabFloorTtc = estimateTtc * (1 - dropPct / 100);
            if (refPriceTtc < oabFloorTtc) {
                warnings.push({
                    code: 'OAB_ART44_RISK',
                    severity: 'warning',
                    title: `Risque d'offre anormalement basse (-${dropPct}% sous l'estimation)`,
                    detail: `Ce montant (${Math.round(refPriceTtc).toLocaleString('fr-FR')} DH TTC) passe sous le seuil indicatif de l'article 44 (${Math.round(oabFloorTtc).toLocaleString('fr-FR')} DH TTC). Préparez un sous-détail de prix justificatif.`,
                });
            }
        }
        return warnings;
    }

    function evaluateScenario(groundedCost, params, opts) {
        const gc = groundedCost || {};
        const lines = Array.isArray(gc.lines) ? gc.lines : [];
        const domArch = String(gc.dominant_archetype || 'SKU_HARDWARE');
        const baseTerms = Object.assign({}, gc.cps_terms || {});
        const baseGrid = Object.assign({}, DEFAULT_TJM_GRID_HT, gc.tjm_grid_used || {});
        const p = params || {};

        const tjmGrid = Object.assign({}, baseGrid, p.tjm_grid_ht || {});
        const jhMult = Math.max(0.1, Number(p.jh_multiplier ?? 1.0));
        const overheadMult = Math.max(0.5, Number(p.overhead_multiplier ?? 1.0));
        const infraMult = Math.max(0.0, Number(p.infra_multiplier ?? 1.0));
        const discountPct = Math.max(-30.0, Math.min(60.0, Number(p.discount_pct ?? 0.0)));
        const taskOverrides = p.task_jh_overrides || null;

        const paymentDays = p.payment_days !== undefined && p.payment_days !== null && p.payment_days !== ''
            ? Number(p.payment_days)
            : Number(baseTerms.payment_days ?? 90);
        const warrantyMonths = p.warranty_months !== undefined && p.warranty_months !== null && p.warranty_months !== ''
            ? Number(p.warranty_months)
            : Number(baseTerms.warranty_months ?? 12);
        const rgPct = p.retenue_garantie_pct !== undefined && p.retenue_garantie_pct !== null && p.retenue_garantie_pct !== ''
            ? Number(p.retenue_garantie_pct)
            : Number(baseTerms.retenue_garantie_pct ?? 0);

        const sourceType = String(opts?.source_type || 'bdc');
        const tvaRate = Number(opts?.tva_rate ?? 20);
        const awardedHt = opts?.awarded_amount_ht ? Number(opts.awarded_amount_ht) : null;

        let laborHt = 0;
        let infraHt = 0;
        let catalogHt = 0;
        let totalJh = 0;
        let legalFloorHt = 0;
        const archOverrides = p.archetype_overrides || null;

        for (const ln of lines) {
            const arch = String(ln?.archetype || 'SKU_HARDWARE');
            const tasks = Array.isArray(ln?.wbs_tasks) ? ln.wbs_tasks : [];
            if (arch === 'EFFORT_WBS' && tasks.length > 0) {
                let taskBaseSum = 0;
                tasks.forEach((wt, idx) => {
                    const prof = String(wt?.profile || 'confirmed').toLowerCase();
                    const tjm = Number(tjmGrid[prof] ?? tjmGrid.confirmed ?? 1000);
                    const overrideKey = `${ln.item_order || 1}:${idx}`;
                    const baseJh = (taskOverrides && taskOverrides[overrideKey] !== undefined)
                        ? Number(taskOverrides[overrideKey])
                        : Number(wt?.likely_jh || 0);
                    const jh = Math.max(0, baseJh) * jhMult;
                    totalJh += jh;
                    laborHt += jh * tjm * overheadMult;
                    taskBaseSum += Number(wt?.base_ht || 0);
                });
                const lineBase = Number(ln?.base_cost_ht || 0);
                const infraBase = Math.max(0, lineBase - taskBaseSum);
                infraHt += infraBase * infraMult;
            } else {
                const archRes = computeArchetypeLineHt(ln, archOverrides, discountPct);
                if (archRes !== null) {
                    catalogHt += archRes.cost_ht;
                    legalFloorHt += Number(archRes.legal_floor_ht || 0);
                } else {
                    const b = Number(ln?.base_cost_ht || 0);
                    if (b > 0) {
                        catalogHt += b * (1 - discountPct / 100);
                    }
                }
            }
        }

        const directHt = r2(laborHt + infraHt + catalogHt);
        const indirects = computeMoroccanIndirectsHt({
            direct_base_cost_ht: directHt,
            source_type: sourceType,
            warranty_months: warrantyMonths,
            payment_days: paymentDays,
            retenue_garantie_pct: rgPct,
            caution_pct: Number(baseTerms.caution_pct || 0),
            has_effort_wbs: domArch === 'EFFORT_WBS',
            requires_site_delivery: baseTerms.requires_site_delivery !== false && !['SAAS_LICENSE', 'AD_MEDIA_SPEND', 'LABOR_FTE_FLOOR'].includes(domArch),
            freight_zone: baseTerms.freight_zone || 'hub',
            cold_chain: Boolean(baseTerms.cold_chain),
        });
        const totalHt = r2(directHt + indirects.total_indirects_ht);
        const totalTtc = r2(totalHt * (1 + tvaRate / 100));
        const marginDh = (awardedHt !== null && awardedHt > 0) ? r2(awardedHt - totalHt) : null;
        const grossMarginPct = (marginDh !== null && awardedHt > 0) ? Math.round(((marginDh / awardedHt) * 100) * 10) / 10 : null;
        const markupPct = (marginDh !== null && totalHt > 0) ? Math.round(((marginDh / totalHt) * 100) * 10) / 10 : null;
        const avgEffectiveTjm = totalJh > 0 ? Math.round(laborHt / totalJh) : null;

        return {
            labor_ht: r2(laborHt),
            infra_ht: r2(infraHt),
            catalog_ht: r2(catalogHt),
            direct_ht: directHt,
            indirects,
            indirects_ht: indirects.total_indirects_ht,
            total_ht: totalHt,
            total_ttc: totalTtc,
            margin_dh: marginDh,
            gross_margin_pct: grossMarginPct,
            markup_pct: markupPct,
            total_jh: Math.round(totalJh * 10) / 10,
            avg_effective_tjm: avgEffectiveTjm,
            legal_floor_ht: r2(legalFloorHt),
        };
    }

    function solveBreakEven(groundedCost, params, opts, targetMarginPct) {
        const awardedHt = opts?.awarded_amount_ht ? Number(opts.awarded_amount_ht) : null;
        if (!awardedHt || awardedHt <= 0) return null;

        const baseEv = evaluateScenario(groundedCost, params, opts);
        const indirectRatio = baseEv.direct_ht > 0 ? (baseEv.indirects_ht / baseEv.direct_ht) : 0;
        const fixedInfra = baseEv.infra_ht;
        const tGm = Number(targetMarginPct ?? 0);

        const targetTotalHt = awardedHt * (1 - tGm / 100);
        const maxDirectHt = Math.max(0, targetTotalHt / (1 + indirectRatio));
        const maxVariableHt = Math.max(0, maxDirectHt - fixedInfra);

        const out = {
            target_gross_margin_pct: tGm,
            max_total_cost_ht: r2(targetTotalHt),
            max_direct_cost_ht: r2(maxDirectHt),
            fixed_infra_ht: r2(fixedInfra),
        };
        if (baseEv.labor_ht > 0 && baseEv.total_jh > 0) {
            const mult = maxVariableHt / baseEv.labor_ht;
            out.required_tjm_ht_avg = Math.round((baseEv.avg_effective_tjm || 0) * mult);
            out.required_jh_total = Math.round(baseEv.total_jh * mult * 10) / 10;
            out.required_multiplier = Math.round(mult * 1000) / 1000;
        } else if (baseEv.catalog_ht > 0) {
            out.required_discount_pct = Math.round((1 - maxVariableHt / baseEv.catalog_ht) * 1000) / 10;
        }
        return out;
    }

    return {
        DEFAULT_TJM_GRID_HT,
        computeMoroccanIndirectsHt,
        computeArchetypeLineHt,
        checkComplianceWarnings,
        evaluateScenario,
        solveBreakEven,
    };
});
