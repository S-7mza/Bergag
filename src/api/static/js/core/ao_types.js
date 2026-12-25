/**
 * Shared Decree 2-22-431 (2023) AO contract classification formatter and filter matcher.
 */
window.BergagAoTypes = {
    PROC_SHORT: {
        AOO: 'AOO',
        AOOS: 'AOOS',
        AOR: 'AOR',
        PRESELECTION: 'Présélection',
        CONCOURS: 'Concours',
        DIALOGUE_COMPETITIF: 'Dialogue comp.',
        NEGOCIE: 'Négocié',
        AUTRE: 'Autre',
    },
    PROC_FULL: {
        AOO: "Appel d'offres ouvert",
        AOOS: "Appel d'offres ouvert simplifié",
        AOR: "Appel d'offres restreint",
        PRESELECTION: "Appel d'offres avec présélection",
        CONCOURS: 'Concours',
        DIALOGUE_COMPETITIF: 'Dialogue compétitif',
        NEGOCIE: 'Procédure négociée',
        AUTRE: 'Autre procédure',
    },
    FORM_SHORT: {
        cadre: 'Marché-cadre',
        reconductible: 'Reconductible',
        tranches_conditionnelles: 'Tranches cond.',
        conception_realisation: 'Conception-Réal.',
        ordinaire: 'Ordinaire',
        non_determine: 'À vérifier (DCE)',
    },
    FORM_FULL: {
        cadre: 'Marché-cadre (Art. 5 — Min/Max)',
        reconductible: 'Marché reconductible (Art. 6)',
        tranches_conditionnelles: 'Marché à tranches conditionnelles (Art. 7)',
        conception_realisation: 'Marché de conception-réalisation (Art. 10)',
        ordinaire: 'Marché ordinaire',
        non_determine: 'Ordinaire (présumé — DCE non lu)',
    },
    FORM_CLASS: {
        cadre: 'bg-amber-500/15 text-amber-300 border-amber-500/35',
        reconductible: 'bg-indigo-500/15 text-indigo-300 border-indigo-500/35',
        tranches_conditionnelles: 'bg-purple-500/15 text-purple-300 border-purple-500/35',
        conception_realisation: 'bg-rose-500/15 text-rose-300 border-rose-500/35',
        ordinaire: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/30',
        non_determine: 'bg-slate-800/80 text-slate-400 border-slate-700/70',
    },
    describe(tender) {
        const ao = tender?.ao_detail || {};
        const meta = ao.ao_type_meta || {};
        const proc = (ao.procedure_type || 'AOO').toUpperCase();
        const cform = ao.contract_form || 'non_determine';
        let isAlloti = ao.is_alloti;
        let lotsCount = Number(ao.lots_count || (Array.isArray(ao.lots) ? ao.lots.length : 0) || 0);
        const outcomeLots = Array.isArray(tender?.outcome?.award_lots) ? tender.outcome.award_lots : [];
        if ((isAlloti === null || isAlloti === undefined) && outcomeLots.length > 0) {
            isAlloti = outcomeLots.length > 1;
            if (!lotsCount) lotsCount = outcomeLots.length;
        }
        const isSpont = Boolean(ao.is_offre_spontanee);
        const conf = meta.confidence || 'unverified';
        const confMap = {
            dce_verified: 'Vérifié dans DCE/CPS',
            ai_verified: 'Vérifié IA / CPS',
            portal_confirmed: 'Confirmé portail Atexo',
            title_inferred: 'Inféré depuis titre/lots',
            unverified: 'DCE non lu',
        };
        const isRareProc = ['DIALOGUE_COMPETITIF', 'CONCOURS', 'AOR', 'NEGOCIE', 'PRESELECTION'].includes(proc);
        let allotmentShort = null;
        let allotmentClass = 'bg-slate-800/80 text-slate-300 border-slate-700/70';
        if (isAlloti === true) {
            allotmentShort = `Alloti (${lotsCount > 1 ? lotsCount : '2+'} lots)`;
            allotmentClass = 'bg-sky-500/15 text-sky-300 border-sky-500/35';
        } else if (isAlloti === false) {
            allotmentShort = 'Lot unique';
            allotmentClass = 'bg-slate-800/80 text-slate-300 border-slate-700/70';
        }
        return {
            procedureCode: proc,
            procedureShort: this.PROC_SHORT[proc] || proc,
            procedureFull: ao.procedure_label || meta.procedure_display || this.PROC_FULL[proc] || proc,
            procedureClass: isRareProc
                ? 'bg-purple-500/15 text-purple-300 border-purple-500/40'
                : 'bg-cyan-500/15 text-cyan-300 border-cyan-500/35',
            contractForm: cform,
            formShort: meta.form_short || this.FORM_SHORT[cform] || cform,
            formFull: meta.form_display || this.FORM_FULL[cform] || cform,
            formClass: this.FORM_CLASS[cform] || this.FORM_CLASS.non_determine,
            isAlloti,
            lotsCount,
            allotmentShort,
            allotmentClass,
            isOffreSpontanee: isSpont,
            confidence: conf,
            confidenceLabel: confMap[conf] || 'DCE non lu',
            dceVerified: Boolean(meta.dce_verified),
            evidence: meta.evidence || null,
            details: meta.details || {},
        };
    },
    matches(tender, key) {
        if (!key || key === 'all') return true;
        const ao = tender?.ao_detail;
        if (!ao || typeof ao !== 'object') return false;
        const k = String(key).toLowerCase();
        const cform = String(ao.contract_form || '').toLowerCase();
        const proc = String(ao.procedure_type || '').toLowerCase();
        const tags = Array.isArray(ao.ao_type_tags) ? ao.ao_type_tags.map(t => String(t).toLowerCase()) : [];
        if (k === 'cadre' || k === 'marche_cadre') return cform === 'cadre' || tags.includes('marche_cadre');
        if (k === 'reconductible' || k === 'marche_reconductible') return cform === 'reconductible' || tags.includes('marche_reconductible');
        if (k === 'tranches_conditionnelles') return cform === 'tranches_conditionnelles' || tags.includes('tranches_conditionnelles');
        if (k === 'conception_realisation') return cform === 'conception_realisation' || tags.includes('conception_realisation');
        if (k === 'alloti') return ao.is_alloti === true || tags.includes('alloti');
        if (k === 'lot_unique') return ao.is_alloti === false || tags.includes('lot_unique');
        if (k === 'dialogue_competitif') return proc === 'dialogue_competitif' || tags.includes('dialogue_competitif');
        if (k === 'offre_spontanee') return Boolean(ao.is_offre_spontanee) || tags.includes('offre_spontanee');
        if (k === 'ordinaire') return cform === 'ordinaire';
        if (k === 'non_determine') return !cform || cform === 'non_determine';
        return proc === k || tags.includes(k) || cform === k;
    },
};
