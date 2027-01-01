/**
 * Read-only controller for /share/radar/{token} (Company & Buyer 360° External View).
 * Intentionally isolated from authenticated Radar navigation and internal tuning/portal routes.
 */
function sharedRadarView(token, initialState, pinRequired) {
    return {
        token,
        shareState: initialState,
        needsPin: pinRequired,
        pinInput: '',
        pinError: '',
        unlocking: false,
        loading: true,
        reloading: false,
        loaded: false,
        theme: 'light',
        shareMeta: null,
        effectiveFilters: { source_type: 'all', year: null, nature: 'all' },
        profile: null,
        pdfUrl: `/api/share/radar/${token}/export-pdf`,

        // Shared limited analytical filters (100% scoped to tokenized entity)
        chartMetric: 'mad',
        subTab: '',
        contractSearch: '',
        sourceFilter: 'all',
        sectorFilter: 'all',
        monthFilter: null,
        amountBandFilter: null,
        devisBandFilter: null,
        discountBandFilter: null,
        awardSort: 'date',
        awardSortDir: 'desc',
        expandedLine: 0,
        expandedBdcLines: {},

        get isBuyer() {
            return this.shareMeta?.entity_type === 'buyer';
        },
        get activeSourceType() {
            return (this.effectiveFilters?.source_type || this.shareMeta?.source_type || 'all').toLowerCase();
        },
        get activeYear() {
            const yr = this.effectiveFilters?.year !== undefined ? this.effectiveFilters.year : this.shareMeta?.year;
            return (yr && Number(yr) > 0) ? Number(yr) : null;
        },
        get canSwitchPeriod() {
            return Boolean(this.shareMeta?.allow_period_switch);
        },
        get canExportPdf() {
            return Boolean(this.shareMeta?.allow_pdf !== false && this.pdfUrl);
        },
        get expiresText() {
            if (!this.shareMeta?.expires_at) return '';
            try {
                return new Date(this.shareMeta.expires_at).toLocaleString('fr-FR');
            } catch (e) {
                return '';
            }
        },
        get blockedReason() {
            return this.shareState !== 'ok' ? this.shareState : '';
        },
        get blockedTitle() {
            if (this.shareState === 'revoked') return 'Lien révoqué';
            if (this.shareState === 'expired') return 'Lien expiré';
            return 'Lien introuvable';
        },
        get blockedDetail() {
            if (this.shareState === 'revoked') return 'Ce lien de partage a été révoqué par son auteur.';
            if (this.shareState === 'expired') return 'La durée de validité de ce lien a expiré.';
            return 'Ce lien de partage est invalide ou n’existe plus.';
        },

        _applyTheme() {
            this.theme = 'light';
            try {
                const html = document.documentElement;
                html.classList.remove('dark', 'bg-[#0a0c10]', 'text-slate-100');
                html.classList.add('light', 'bg-slate-100', 'text-slate-900');
            } catch (e) {}
        },

        insightIconId(icon) {
            const map = {
                '🎯': '#i-target',
                '📉': '#i-trending-down',
                '📈': '#i-trending-up',
                '🏛️': '#i-landmark',
                '🏛': '#i-landmark',
                '🔀': '#i-sliders',
                '📊': '#i-bar-chart',
                '⚡': '#i-zap',
                '⚖️': '#i-scale',
                '⚖': '#i-scale',
                '🔒': '#i-lock',
                '🚨': '#i-alert-triangle',
                '⚠️': '#i-alert-triangle',
                '⚠': '#i-alert-triangle',
                '💳': '#i-coins',
                '📅': '#i-calendar',
                '📦': '#i-package',
                '🏷️': '#i-tag',
                '🏷': '#i-tag',
                '⏰': '#i-clock',
                '🔑': '#i-key',
                '📄': '#i-file-text',
            };
            return map[String(icon || '').trim()] || '#i-target';
        },

        companyInitials(name) {
            const parts = String(name || '').trim().split(/\s+/).filter(Boolean);
            if (!parts.length) return 'BG';
            if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
            return (parts[0][0] + parts[1][0]).toUpperCase();
        },

        fmtMad(val) {
            const num = Number(val || 0);
            if (!isFinite(num) || num <= 0) return '0 DH';
            if (num >= 1000000) return (num / 1000000).toFixed(num >= 10000000 ? 1 : 2).replace('.', ',') + ' M DH';
            if (num >= 1000) return Math.round(num / 1000).toLocaleString('fr-FR') + ' k DH';
            return Math.round(num).toLocaleString('fr-FR') + ' DH';
        },

        monthShortLabel(m) {
            const map = { 1: 'Jan', 2: 'Fév', 3: 'Mar', 4: 'Avr', 5: 'Mai', 6: 'Juin', 7: 'Juil', 8: 'Août', 9: 'Sep', 10: 'Oct', 11: 'Nov', 12: 'Déc' };
            return map[Number(m)] || String(m || '');
        },

        devisBandLabel(bandKey) {
            if (bandKey === 'low') return '1–2 devis';
            if (bandKey === 'mid') return '3–4 devis';
            if (bandKey === 'high') return '5+ devis';
            return bandKey || '';
        },

        discountBandLabel(bandKey) {
            if (bandKey === 'deep') return 'Décote > 15%';
            if (bandKey === 'tight') return '-15% à -5%';
            if (bandKey === 'aligned') return '-5% à +5%';
            if (bandKey === 'over') return '> Est. MO';
            return bandKey || '';
        },

        _awardMonth(awardedAt) {
            const parts = String(awardedAt || '').split('/');
            if (parts.length !== 3) return null;
            const m = parseInt(parts[1], 10);
            return (m >= 1 && m <= 12) ? m : null;
        },

        _parseFrDateNum(ddmmyyyy) {
            const m = String(ddmmyyyy || '').match(/^(\d{2})\/(\d{2})\/(\d{4})$/);
            return m ? Number(`${m[3]}${m[2]}${m[1]}`) : 0;
        },

        _matchesAmountBand(amountTtc, bandLabel) {
            if (!bandLabel) return true;
            const amt = Number(amountTtc || 0);
            if (bandLabel === 'Montant non publié') return !(amt > 0);
            if (!(amt > 0)) return false;
            if (bandLabel === '< 50k DH') return amt < 50000;
            if (bandLabel === '50k–150k DH') return amt >= 50000 && amt < 150000;
            if (bandLabel === '150k–300k DH') return amt >= 150000 && amt < 300000;
            if (bandLabel === '300k–500k (Art. 91)' || bandLabel === '300k–500k DH TTC') return amt >= 300000 && amt < 500000.01;
            if (bandLabel === '> 500k (AO)' || bandLabel === '> 500k DH TTC') return amt >= 500000.01;
            if (bandLabel === '≤ 500k DH') return amt < 500000.01;
            if (bandLabel === '500k–2M DH' || bandLabel === '500k–2M (AO)' || bandLabel === '500k–2M DH TTC') return amt >= 500000.01 && amt < 2000000;
            if (bandLabel === '2M–5M DH') return amt >= 2000000 && amt < 5000000;
            if (bandLabel === '5M–15M DH') return amt >= 5000000 && amt < 15000000;
            if (bandLabel === '> 15M DH') return amt >= 15000000;
            if (bandLabel === '< 100k DH') return amt < 100000;
            if (bandLabel === '100k–300k DH') return amt >= 100000 && amt < 300000;
            if (bandLabel === '> 2M (AO)' || bandLabel === '> 2M DH TTC') return amt >= 2000000;
            return true;
        },

        _matchesDevisBand(devisCount, bandKey) {
            if (!bandKey) return true;
            const d = Number(devisCount);
            if (!Number.isFinite(d) || d <= 0) return false;
            if (bandKey === 'low') return d <= 2;
            if (bandKey === 'mid') return d >= 3 && d <= 4;
            if (bandKey === 'high') return d >= 5;
            return true;
        },

        _matchesDiscountBand(discPct, bandKey) {
            if (!bandKey) return true;
            if (discPct === null || discPct === undefined) return false;
            const d = Number(discPct);
            if (!Number.isFinite(d)) return false;
            if (bandKey === 'deep') return d < -15;
            if (bandKey === 'tight') return d >= -15 && d < -5;
            if (bandKey === 'aligned') return d >= -5 && d <= 5;
            if (bandKey === 'over') return d > 5;
            return true;
        },

        maxMonthlyCount() {
            const arr = this.profile?.monthly_trend?.months || [];
            let maxVal = 1;
            for (const m of arr) {
                const c = Number(m?.count || 0);
                if (c > maxVal) maxVal = c;
            }
            return maxVal;
        },

        maxMonthlyMad() {
            const arr = this.profile?.monthly_trend?.months || [];
            let maxVal = 1;
            for (const m of arr) {
                const v = Number(m?.total_mad || 0);
                if (v > maxVal) maxVal = v;
            }
            return maxVal;
        },

        monthlyBarHeight(m) {
            const cnt = Number(m?.count || 0);
            if (cnt === 0) return 4;
            if (this.chartMetric === 'count' || !(Number(m?.total_mad || 0) > 0 && this.maxMonthlyMad() > 1)) {
                return Math.max(14, Math.round((cnt / this.maxMonthlyCount()) * 100));
            }
            return Math.max(12, Math.round((Number(m.total_mad || 0) / this.maxMonthlyMad()) * 100));
        },

        maxTicketBucketCount() {
            const buckets = this.profile?.ticket_distribution || [];
            let maxVal = 1;
            for (const b of buckets) {
                const c = Number(b?.count || 0);
                if (c > maxVal) maxVal = c;
            }
            return maxVal;
        },

        toggleChartFilter(kind, value) {
            if (kind === 'month') {
                const m = Number(value);
                this.monthFilter = this.monthFilter === m ? null : m;
            } else if (kind === 'amount') {
                this.amountBandFilter = this.amountBandFilter === value ? null : value;
            } else if (kind === 'devis') {
                this.devisBandFilter = this.devisBandFilter === value ? null : value;
            } else if (kind === 'discount') {
                this.discountBandFilter = this.discountBandFilter === value ? null : value;
            } else if (kind === 'sector') {
                this.sectorFilter = this.sectorFilter === value ? 'all' : value;
            }
            this.subTab = 'contracts';
        },

        setAwardSort(key) {
            if (this.awardSort === key) {
                this.awardSortDir = this.awardSortDir === 'desc' ? 'asc' : 'desc';
                return;
            }
            this.awardSort = key;
            this.awardSortDir = key === 'devis' ? 'asc' : 'desc';
        },

        toggleBdcLines(key) {
            this.expandedBdcLines = {
                ...this.expandedBdcLines,
                [key]: !this.expandedBdcLines[key],
            };
        },

        resetLocalFilters() {
            this.contractSearch = '';
            this.sourceFilter = 'all';
            this.sectorFilter = 'all';
            this.monthFilter = null;
            this.amountBandFilter = null;
            this.devisBandFilter = null;
            this.discountBandFilter = null;
        },

        get buyerArt91Lines() {
            if (!this.isBuyer || this.activeSourceType === 'ao') return [];
            const yamlLines = this.profile?.art91_yaml_lines;
            if (Array.isArray(yamlLines) && yamlLines.length > 0) return yamlLines;
            return Array.isArray(this.profile?.lignes_budgetaires) ? this.profile.lignes_budgetaires : [];
        },

        get filteredContracts() {
            const p = this.profile || {};
            const list = this.isBuyer ? (p.recent_awards || []) : (p.recent_wins || []);
            const src = this.sourceFilter || 'all';
            const sec = this.sectorFilter || 'all';
            const mo = this.monthFilter;
            const band = this.amountBandFilter;
            const dBand = this.devisBandFilter;
            const discBand = this.discountBandFilter;
            const q = String(this.contractSearch || '').trim().toLowerCase();

            const filtered = list.filter((w) => {
                if (src !== 'all' && (w.source_type || 'bdc') !== src) return false;
                if (sec && sec !== 'all') {
                    const secField = this.isBuyer ? w.ligne_label : w.nature;
                    if (secField !== sec) return false;
                }
                if (mo && this._awardMonth(w.awarded_at) !== mo) return false;
                if (band && !this._matchesAmountBand(w.amount_ttc, band)) return false;
                if (dBand && !this._matchesDevisBand(w.devis_count, dBand)) return false;
                if (discBand && !this._matchesDiscountBand(w.discount_vs_est_pct, discBand)) return false;
                if (q) {
                    const partner = this.isBuyer ? w.winner_name : w.buyer;
                    const hay = `${w.title || ''} ${partner || ''} ${w.reference || ''} ${w.nature || ''} ${w.ligne_label || ''}`.toLowerCase();
                    if (!hay.includes(q)) return false;
                }
                return true;
            });

            const sortKey = this.awardSort || 'date';
            const dir = this.awardSortDir === 'asc' ? 1 : -1;
            const valAmt = (x) => (Number(x?.amount_ttc || 0) > 0 ? Number(x.amount_ttc) : Number(x?.estimation_mad || 0));

            return [...filtered].sort((a, b) => {
                if (sortKey === 'amount') {
                    const diff = valAmt(a) - valAmt(b);
                    if (diff !== 0) return diff * dir;
                    return this._parseFrDateNum(b.awarded_at) - this._parseFrDateNum(a.awarded_at);
                }
                if (sortKey === 'devis') {
                    const da = a.devis_count !== null && a.devis_count !== undefined ? Number(a.devis_count) : null;
                    const db = b.devis_count !== null && b.devis_count !== undefined ? Number(b.devis_count) : null;
                    if (da === null && db !== null) return 1;
                    if (da !== null && db === null) return -1;
                    if (da !== null && db !== null && da !== db) return (da - db) * dir;
                    return valAmt(b) - valAmt(a);
                }
                const dDiff = this._parseFrDateNum(a.awarded_at) - this._parseFrDateNum(b.awarded_at);
                if (dDiff !== 0) return dDiff * dir;
                return valAmt(b) - valAmt(a);
            });
        },

        async init() {
            this._applyTheme();

            if (this.shareState !== 'ok' || this.needsPin) {
                this.loading = false;
                return;
            }
            await this.loadData();
        },

        async unlockWithPin() {
            this.unlocking = true;
            this.pinError = '';
            try {
                const res = await fetch(`/api/share/radar/${this.token}/unlock`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ pin: this.pinInput }),
                });
                if (!res.ok) {
                    const err = await res.json().catch(() => ({}));
                    this.pinError = err.detail || 'Code PIN incorrect.';
                    return;
                }
                this.needsPin = false;
                await this.loadData();
            } finally {
                this.unlocking = false;
            }
        },

        async switchPeriod(nextYear = undefined, nextSourceType = undefined) {
            if (!this.canSwitchPeriod || this.reloading) return;
            const yr = nextYear !== undefined ? nextYear : (this.activeYear || 0);
            const st = nextSourceType !== undefined ? nextSourceType : this.activeSourceType;
            this.resetLocalFilters();
            await this.loadData({ year: yr, sourceType: st });
        },

        async loadData(opts = null) {
            const isPeriodReload = Boolean(opts && (opts.year !== undefined || opts.sourceType !== undefined));
            if (isPeriodReload) {
                this.reloading = true;
            } else {
                this.loading = true;
            }
            try {
                const qs = new URLSearchParams();
                if (isPeriodReload) {
                    if (opts.year !== undefined && opts.year !== null) qs.set('year', String(opts.year));
                    if (opts.sourceType) qs.set('source_type', String(opts.sourceType));
                }
                const suffix = qs.toString() ? `?${qs.toString()}` : '';
                const res = await fetch(`/api/share/radar/${this.token}/data${suffix}`);
                if (res.status === 401) {
                    this.needsPin = true;
                    return;
                }
                if (res.status === 410) {
                    this.shareState = 'expired';
                    return;
                }
                if (!res.ok) {
                    if (!isPeriodReload) this.shareState = 'not_found';
                    return;
                }
                const data = await res.json();
                this.shareMeta = data.share;
                this.effectiveFilters = data.effective_filters || {
                    source_type: data.share?.source_type || 'all',
                    year: data.share?.year ?? null,
                    nature: data.share?.nature || 'all',
                };
                this.profile = data.profile;
                this.pdfUrl = data.pdf_url || '';
                this.chartMetric = data.profile?.default_metric || 'mad';
                if (!this.subTab) {
                    this.subTab = this.isBuyer ? 'winners' : 'partners';
                }
                this.loaded = true;
            } finally {
                this.loading = false;
                this.reloading = false;
            }
        },
    };
}
