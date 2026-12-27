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
                const b = Number(ln?.base_cost_ht || 0);
                if (b > 0) {
                    catalogHt += b * (1 - discountPct / 100);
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
        evaluateScenario,
        solveBreakEven,
    };
});
