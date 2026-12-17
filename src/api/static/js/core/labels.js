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

    window.BergagLabels = {
        verdict,
        ratingLabel,
        shortRatingTag,
        riskLevel,
        priorityTier,
    };
})();
