/**
 * Centralized Moroccan Procurement UI Label Dictionary (French-first, zero SaaS anglicisms).
 * Maps canonical backend enums (GO / CONSIDER / NO-GO / EXCELLENT_MATCH / HIGH...) to clear business labels.
 */
(function () {
    const VERDICT_LABELS = {
        'GO': 'Pertinent',
        'CONSIDER': 'À étudier',
        'NO-GO': 'Écarté',
        'CLÔTURÉ': 'Clôturé',
        'CLOTURE': 'Clôturé',
        'ANNULÉ': 'Annulé',
        'ANNULE': 'Annulé',
    };

    const RATING_LABELS = {
        'EXCELLENT_MATCH': 'Très forte adéquation',
        'STRONG_MATCH': 'Forte adéquation',
        'MODERATE_MATCH': 'Adéquation partielle',
        'LOW_MATCH': 'Faible adéquation',
        'MISMATCH': 'Hors secteur',
    };

    const SHORT_RATING_TAGS = {
        'EXCELLENT_MATCH': 'Très adapté',
        'STRONG_MATCH': 'Adapté',
        'MODERATE_MATCH': 'Partiel',
        'LOW_MATCH': 'Faible',
        'MISMATCH': 'Hors cible',
    };

    const RISK_LEVEL_LABELS = {
        'HIGH': 'Élevé',
        'MEDIUM': 'Moyen',
        'LOW': 'Faible',
        'NONE': 'Aucun',
        'CRITICAL': 'Critique',
    };

    const TIER_LABELS = {
        'P1': 'Priorité 1',
        'P2': 'Priorité 2',
        'P3': 'Priorité 3',
    };

    function verdict(code) {
        if (!code) return 'À étudier';
        const key = String(code).trim().toUpperCase();
        return VERDICT_LABELS[key] || String(code);
    }

    function ratingLabel(code) {
        if (!code) return 'Profil';
        const key = String(code).trim().toUpperCase();
        return RATING_LABELS[key] || String(code);
    }

    function shortRatingTag(code) {
        if (!code) return '';
        const key = String(code).trim().toUpperCase();
        return SHORT_RATING_TAGS[key] || '';
    }

    function riskLevel(level) {
        if (!level) return 'Aucun';
        const key = String(level).trim().toUpperCase();
        return RISK_LEVEL_LABELS[key] || String(level);
    }

    function priorityTier(tier) {
        if (!tier) return 'Standard';
        const key = String(tier).trim().toUpperCase();
        return TIER_LABELS[key] || String(tier);
    }

    function _parseDeadlineMs(raw) {
        if (!raw) return NaN;
        const s = String(raw).trim();
        const m = s.match(/^(\d{2})\/(\d{2})\/(\d{4})(?:[ T]+(\d{2}):(\d{2})(?::(\d{2}))?)?/);
        if (m) {
            const [, dd, mm, yyyy, hh = '23', mi = '59', ss = '59'] = m;
            // Morocco local time (UTC+1)
            return Date.parse(`${yyyy}-${mm}-${dd}T${hh}:${mi}:${ss}+01:00`);
        }
        return Date.parse(s);
    }

    function isClosedTender(item) {
        if (!item) return false;
        if (item.is_closed_award) return true;
        const outStatus = String(item.outcome?.status || '').trim().toLowerCase();
        if (['attribue', 'annule', 'infructueux', 'replaced'].includes(outStatus)) return true;
        const st = String(item.status || '').trim().toLowerCase();
        if (['attribue', 'awarded', 'annule', 'annulé', 'cancelled', 'infructueux', 'clôturé', 'cloture', 'closed'].includes(st)) return true;
        const v = String(item.decision_verdict || '').trim().toUpperCase();
        if (v === 'CLÔTURÉ' || v === 'CLOTURE' || v === 'ANNULÉ' || v === 'ANNULE') return true;
        if (item.deadline_at) {
            const dlMs = _parseDeadlineMs(item.deadline_at);
            if (!isNaN(dlMs) && dlMs <= Date.now()) return true;
        }
        return false;
    }

    function closedOutcome(item) {
        if (!item) return { label: 'Clôturé', tone: 'purple', icon: '⏳' };
        const outStatus = String(item.outcome?.status || '').trim().toLowerCase();
        const st = String(item.status || '').trim().toLowerCase();
        const v = String(item.decision_verdict || '').trim().toUpperCase();
        if (outStatus === 'annule' || st === 'annule' || st === 'annulé' || st === 'cancelled' || v === 'ANNULÉ' || v === 'ANNULE') {
            return { label: 'Annulé', tone: 'rose', icon: '🚫' };
        }
        if (outStatus === 'replaced') {
            return { label: 'Remplacé', tone: 'rose', icon: '🔄' };
        }
        if (outStatus === 'infructueux' || st === 'infructueux') {
            return { label: 'Infructueux', tone: 'amber', icon: '⚠️' };
        }
        if (item.is_closed_award || outStatus === 'attribue' || st === 'attribue' || st === 'awarded') {
            return { label: 'Attribué', tone: 'emerald', icon: '🏆' };
        }
        return { label: 'Clôturé', tone: 'purple', icon: '⏳' };
    }

    function sectorFitLabel(score) {
        const s = Number(score);
        if (!Number.isFinite(s)) return '';
        const pct = Math.round(s);
        if (pct >= 75) return `Réf. secteur · ${pct}%`;
        if (pct >= 40) return `Proche · ${pct}%`;
        return `Hors secteur · ${pct}%`;
    }

    function sectorFitShort(score) {
        const s = Number(score);
        if (!Number.isFinite(s)) return '';
        const pct = Math.round(s);
        if (pct >= 75) return `Réf. ${pct}%`;
        if (pct >= 40) return `Proche ${pct}%`;
        return `Hors secteur ${pct}%`;
    }

    window.BergagLabels = {
        verdict,
        ratingLabel,
        shortRatingTag,
        riskLevel,
        priorityTier,
        isClosedTender,
        closedOutcome,
        sectorFitLabel,
        sectorFitShort,
    };
})();
