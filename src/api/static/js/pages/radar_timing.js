/**
 * BDC Timing & Preparation Optimization Dashboard (/radar/timing)
 * Dual-theme safe (Light & Dark), mobile-first action view + desktop 7x17 heatmap.
 */
function radarTimingPage() {
    return {
        loading: true,
        error: '',
        data: null,

        // Filters (persisted sector default in localStorage)
        filters: {
            profile_slug: 'all',
            verified_only: true,
            wom: '',
            category: 'all',
            size_bucket: 'all',
            deposit_filter: 'all', // all | deposit | no_deposit | trap_4h
            bank_schedule: '08:30-16:30', // 08:30-16:30 | 08:30-15:30 | 09:00-14:30
            period_preset: 'all', // all | 7d | 14d | 30d | dec2026 | custom
            date_from: '',
            date_to: '',
        },
        defaultSectorSlug: 'all',
        hasGuaranteeFacility: false,

        // Interactive UI state
        heatmapMetric: 'per_day', // per_day | share_pct | pct_le_52h | pct_l_xl | priority_score
        selectedKeys: [], // multi-select keys e.g. ['5_15', '1_11']
        mobileSelectedDow: 5, // Friday default
        mobileHeatmapOpen: false,
        hours: [7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23],
        days: [
            { id: 1, short: 'Lun', full: 'Lundi' },
            { id: 2, short: 'Mar', full: 'Mardi' },
            { id: 3, short: 'Mer', full: 'Mercredi' },
            { id: 4, short: 'Jeu', full: 'Jeudi' },
            { id: 5, short: 'Ven', full: 'Vendredi' },
            { id: 6, short: 'Sam', full: 'Samedi' },
            { id: 7, short: 'Dim', full: 'Dimanche' },
        ],

        async init() {
            // Read saved default sector & optional URL params
            try {
                const saved = localStorage.getItem('bergag_timing_default_sector');
                if (saved) {
                    this.defaultSectorSlug = saved;
                    this.filters.profile_slug = saved;
                }
                this.hasGuaranteeFacility = localStorage.getItem('bergag_has_guarantee_facility') === '1';
            } catch {}
            const sp = new URLSearchParams(window.location.search);
            if (sp.get('sector')) this.filters.profile_slug = sp.get('sector');
            if (sp.get('wom')) this.filters.wom = sp.get('wom');
            if (sp.get('category')) this.filters.category = sp.get('category');

            await this.fetchData();
            // Highlight today's weekday on mobile if Mon..Fri, else Friday
            const jsDow = new Date().getDay();
            const isoDow = jsDow === 0 ? 7 : jsDow;
            if (isoDow >= 1 && isoDow <= 5) {
                this.mobileSelectedDow = isoDow;
            }
        },

        saveDefaultSector(slug) {
            this.defaultSectorSlug = slug || 'all';
            try {
                localStorage.setItem('bergag_timing_default_sector', this.defaultSectorSlug);
            } catch {}
            Alpine.store?.('app')?.showToast?.(
                this.defaultSectorSlug === 'all' ? 'Secteur par défaut : Tous les secteurs' : 'Secteur par défaut mémorisé',
                'success'
            );
        },

        toggleGuaranteeFacility() {
            this.hasGuaranteeFacility = !this.hasGuaranteeFacility;
            try {
                localStorage.setItem('bergag_has_guarantee_facility', this.hasGuaranteeFacility ? '1' : '0');
            } catch {}
        },

        async fetchData() {
            this.loading = true;
            this.error = '';
            try {
                const qs = new URLSearchParams();
                if (this.filters.profile_slug && this.filters.profile_slug !== 'all') {
                    qs.set('profile_slug', this.filters.profile_slug);
                }
                qs.set('verified_only', this.filters.verified_only ? 'true' : 'false');
                if (this.filters.wom) qs.set('wom', this.filters.wom);
                if (this.filters.category && this.filters.category !== 'all') {
                    qs.set('category', this.filters.category);
                }
                if (this.filters.size_bucket && this.filters.size_bucket !== 'all') {
                    qs.set('size_bucket', this.filters.size_bucket);
                }
                if (this.filters.date_from) qs.set('date_from', this.filters.date_from);
                if (this.filters.date_to) qs.set('date_to', this.filters.date_to);
                if (this.filters.deposit_filter && this.filters.deposit_filter !== 'all') {
                    qs.set('deposit_filter', this.filters.deposit_filter);
                }
                if (this.filters.bank_schedule && this.filters.bank_schedule.includes('-')) {
                    const [bo, bc] = this.filters.bank_schedule.split('-');
                    qs.set('bank_open', bo);
                    qs.set('bank_close', bc);
                }
                const res = await fetch(`/api/analytics/bdc-timing?${qs.toString()}`, {
                    credentials: 'same-origin',
                });
                if (!res.ok) {
                    throw new Error(`HTTP ${res.status}`);
                }
                const payload = await res.json();
                this.data = payload;
                this.selectedKeys = [];
            } catch (err) {
                this.error = 'Impossible de charger l\'analyse Timing BDC.';
            } finally {
                this.loading = false;
            }
        },

        applyPeriodPreset(preset) {
            this.filters.period_preset = preset;
            const iso = (d) => d.toISOString().slice(0, 10);
            const today = new Date();
            if (preset === 'all') {
                this.filters.date_from = '';
                this.filters.date_to = '';
            } else if (preset === '7d' || preset === '14d' || preset === '30d') {
                const days = preset === '7d' ? 6 : (preset === '14d' ? 13 : 29);
                const from = new Date(today.getTime() - days * 86400000);
                this.filters.date_from = iso(from);
                this.filters.date_to = iso(today);
            } else if (preset === 'dec2026') {
                this.filters.date_from = '2026-12-01';
                this.filters.date_to = '2026-12-31';
            } else if (preset === 'custom') {
                if (!this.filters.date_from && this.data?.meta?.min_date) {
                    this.filters.date_from = this.data.meta.min_date;
                }
                if (!this.filters.date_to && this.data?.meta?.max_date) {
                    this.filters.date_to = this.data.meta.max_date;
                }
                return;
            }
            this.fetchData();
        },

        setFilter(key, val) {
            this.filters[key] = val;
            this.fetchData();
        },

        resetFilters() {
            this.filters.wom = '';
            this.filters.category = 'all';
            this.filters.size_bucket = 'all';
            this.filters.deposit_filter = 'all';
            this.filters.period_preset = 'all';
            this.filters.date_from = '';
            this.filters.date_to = '';
            this.filters.verified_only = true;
            this.filters.profile_slug = this.defaultSectorSlug || 'all';
            this.fetchData();
        },

        get sectorName() {
            if (!this.filters.profile_slug || this.filters.profile_slug === 'all') return 'Tous mes secteurs';
            const found = (this.data?.sectors || []).find(s => s.slug === this.filters.profile_slug);
            return found ? found.name : this.filters.profile_slug;
        },

        get nextCheckin() {
            // Compute countdown against current Morocco (Africa/Casablanca) wall clock
            const slots = [
                { time: '09:15', mins: 9 * 60 + 15, id: 'morning' },
                { time: '13:00', mins: 13 * 60, id: 'midday' },
                { time: '16:45', mins: 16 * 60 + 45, id: 'afternoon' },
            ];
            let nowMins = 12 * 60;
            try {
                const fmt = new Intl.DateTimeFormat('en-GB', {
                    timeZone: 'Africa/Casablanca',
                    hour: '2-digit',
                    minute: '2-digit',
                    hour12: false,
                });
                const parts = fmt.format(new Date()).split(':');
                nowMins = Number(parts[0]) * 60 + Number(parts[1]);
            } catch {}
            let pick = slots.find(s => s.mins > nowMins);
            let delta = pick ? (pick.mins - nowMins) : ((24 * 60 - nowMins) + slots[0].mins);
            if (!pick) pick = slots[0];
            const h = Math.floor(delta / 60);
            const m = delta % 60;
            const inText = h > 0 ? `${h}h ${String(m).padStart(2, '0')}m` : `${m} min`;
            const detail = (this.data?.checkin_slots || []).find(s => s.id === pick.id) || null;
            return { ...pick, inText, detail };
        },

        cellMap() {
            const m = {};
            for (const c of (this.data?.heatmap_7x17 || [])) {
                m[`${c.isodow}_${c.hr}`] = c;
            }
            return m;
        },

        getCell(dow, hr) {
            return (this.data?.heatmap_7x17 || []).find(c => c.isodow === dow && c.hr === hr) || null;
        },

        get heatmapMax() {
            const key = this.heatmapMetric;
            let mx = 0.001;
            for (const c of (this.data?.heatmap_7x17 || [])) {
                const v = Number(c[key] || 0);
                if (v > mx) mx = v;
            }
            return mx;
        },

        cellStyle(cell) {
            if (!cell || !cell.n) {
                return 'background: rgba(148,163,184,0.08); color: #94a3b8;';
            }
            const val = Number(cell[this.heatmapMetric] || 0);
            const ratio = Math.max(0.08, Math.min(1, val / this.heatmapMax));
            let rgb = '16, 185, 129'; // emerald for volume
            if (this.heatmapMetric === 'share_pct') rgb = '13, 148, 136'; // teal for % share
            else if (this.heatmapMetric === 'pct_deposit') rgb = '225, 29, 72'; // rose for mandatory bank deposit
            else if (this.heatmapMetric === 'pct_le_52h') rgb = '245, 158, 11'; // amber for urgency
            else if (this.heatmapMetric === 'pct_l_xl') rgb = '139, 92, 246'; // violet for complexity
            else if (this.heatmapMetric === 'priority_score') rgb = '14, 165, 233'; // sky for priority
            const alpha = (0.14 + ratio * 0.78).toFixed(2);
            const darkText = ratio < 0.55;
            return `background: rgba(${rgb}, ${alpha}); color: ${darkText ? 'inherit' : '#ffffff'};`;
        },

        cellLabel(cell) {
            if (!cell || !cell.n) return '·';
            if (this.heatmapMetric === 'per_day') return cell.per_day >= 10 ? Math.round(cell.per_day) : cell.per_day.toFixed(1);
            if (this.heatmapMetric === 'share_pct') {
                return cell.share_pct >= 1 ? `${cell.share_pct.toFixed(1)}%` : `${cell.share_pct.toFixed(2)}%`;
            }
            if (this.heatmapMetric === 'pct_deposit') {
                return cell.n_deposit > 0 ? `${Math.round(cell.pct_deposit)}%` : '0%';
            }
            if (this.heatmapMetric === 'pct_le_52h') return `${Math.round(cell.pct_le_52h)}%`;
            if (this.heatmapMetric === 'pct_l_xl') return `${Math.round(cell.pct_l_xl)}%`;
            return Math.round(cell.priority_score);
        },

        cellKey(dow, hr) {
            return `${dow}_${hr}`;
        },

        isSelected(dow, hr) {
            return this.selectedKeys.includes(`${dow}_${hr}`);
        },

        toggleCell(dow, hr) {
            const c = this.getCell(dow, hr);
            if (!c || !c.n) return;
            const k = `${dow}_${hr}`;
            if (this.selectedKeys.includes(k)) {
                this.selectedKeys = this.selectedKeys.filter(x => x !== k);
            } else {
                this.selectedKeys = [...this.selectedKeys, k];
            }
        },

        toggleDayRow(dow) {
            const rowKeys = (this.data?.heatmap_7x17 || [])
                .filter(c => c.isodow === dow && c.n > 0)
                .map(c => `${c.isodow}_${c.hr}`);
            if (!rowKeys.length) return;
            const allSelected = rowKeys.every(k => this.selectedKeys.includes(k));
            if (allSelected) {
                this.selectedKeys = this.selectedKeys.filter(k => !rowKeys.includes(k));
            } else {
                this.selectedKeys = Array.from(new Set([...this.selectedKeys, ...rowKeys]));
            }
        },

        toggleHourCol(hr) {
            const colKeys = (this.data?.heatmap_7x17 || [])
                .filter(c => c.hr === hr && c.n > 0)
                .map(c => `${c.isodow}_${c.hr}`);
            if (!colKeys.length) return;
            const allSelected = colKeys.every(k => this.selectedKeys.includes(k));
            if (allSelected) {
                this.selectedKeys = this.selectedKeys.filter(k => !colKeys.includes(k));
            } else {
                this.selectedKeys = Array.from(new Set([...this.selectedKeys, ...colKeys]));
            }
        },

        selectPresetCells(preset) {
            const grid = (this.data?.heatmap_7x17 || []).filter(c => c.n > 0);
            if (preset === 'clear') {
                this.selectedKeys = [];
            } else if (preset === 'top5') {
                this.selectedKeys = [...grid].sort((a, b) => b.n - a.n).slice(0, 5).map(c => `${c.isodow}_${c.hr}`);
            } else if (preset === 'core') {
                this.selectedKeys = grid.filter(c => c.hr >= 10 && c.hr <= 16).map(c => `${c.isodow}_${c.hr}`);
            } else if (preset === 'morning') {
                this.selectedKeys = grid.filter(c => c.hr >= 7 && c.hr <= 12).map(c => `${c.isodow}_${c.hr}`);
            } else if (preset === 'afternoon') {
                this.selectedKeys = grid.filter(c => c.hr >= 13 && c.hr <= 16).map(c => `${c.isodow}_${c.hr}`);
            }
        },

        rowTotalShare(dow) {
            return (this.data?.heatmap_7x17 || [])
                .filter(c => c.isodow === dow)
                .reduce((s, c) => s + Number(c.share_pct || 0), 0);
        },

        rowTotalPerDay(dow) {
            return (this.data?.heatmap_7x17 || [])
                .filter(c => c.isodow === dow)
                .reduce((s, c) => s + Number(c.per_day || 0), 0);
        },

        colTotalShare(hr) {
            return (this.data?.heatmap_7x17 || [])
                .filter(c => c.hr === hr)
                .reduce((s, c) => s + Number(c.share_pct || 0), 0);
        },

        colTotalN(hr) {
            return (this.data?.heatmap_7x17 || [])
                .filter(c => c.hr === hr)
                .reduce((s, c) => s + Number(c.n || 0), 0);
        },

        get selectionSummary() {
            if (!this.selectedKeys.length) return null;
            const cells = this.selectedKeys
                .map(k => {
                    const [d, h] = k.split('_').map(Number);
                    return this.getCell(d, h);
                })
                .filter(Boolean)
                .sort((a, b) => (b.n - a.n) || (a.isodow - b.isodow) || (a.hr - b.hr));
            if (!cells.length) return null;

            const totalN = cells.reduce((s, c) => s + Number(c.n || 0), 0);
            const totalShare = cells.reduce((s, c) => s + Number(c.share_pct || 0), 0);
            const totalPerDay = cells.reduce((s, c) => s + Number(c.per_day || 0), 0);
            const totalUrg = cells.reduce((s, c) => s + Number(c.n_urgent ?? Math.round((c.pct_le_52h / 100) * c.n)), 0);
            const totalXL = cells.reduce((s, c) => s + Number(c.n_l_xl ?? Math.round((c.pct_l_xl / 100) * c.n)), 0);
            const totalAtt = cells.reduce((s, c) => s + Number(c.n_att ?? Math.round((c.pct_att / 100) * c.n)), 0);
            const totalDep = cells.reduce((s, c) => s + Number(c.n_deposit || 0), 0);
            const wins = cells.filter(c => c.med_win_h != null).map(c => Number(c.med_win_h));
            const winWeighted = cells.filter(c => c.med_win_h != null).reduce((s, c) => s + Number(c.med_win_h) * c.n, 0);
            const winDenom = cells.filter(c => c.med_win_h != null).reduce((s, c) => s + c.n, 0);
            const denom = Math.max(1, totalN);
            return {
                count: cells.length,
                cells,
                total_n: totalN,
                share_pct: Math.round(totalShare * 10) / 10,
                per_day: Math.round(totalPerDay * 10) / 10,
                pct_le_52h: Math.round((100 * totalUrg / denom) * 10) / 10,
                pct_l_xl: Math.round((100 * totalXL / denom) * 10) / 10,
                pct_att: Math.round((100 * totalAtt / denom) * 10) / 10,
                total_deposit: totalDep,
                pct_deposit: Math.round((100 * totalDep / denom) * 10) / 10,
                avg_med_win_h: winDenom > 0 ? Math.round((winWeighted / winDenom) * 10) / 10 : null,
                min_win_h: wins.length ? Math.min(...wins) : null,
                max_win_h: wins.length ? Math.max(...wins) : null,
            };
        },

        get maxDowPerDay() {
            return Math.max(1, ...(this.data?.dow_rows || []).map(r => Number(r.per_day || 0)));
        },

        get maxWomPerDay() {
            return Math.max(1, ...(this.data?.wom_rows || []).map(r => Number(r.per_day || 0)));
        },

        get maxClosingShare() {
            return Math.max(1, ...(this.data?.closing_hours || []).map(r => Number(r.share_pct || 0)));
        },

        get mobileSelectedDayInfo() {
            const row = (this.data?.dow_rows || []).find(r => r.isodow === this.mobileSelectedDow) || null;
            const tops = (this.data?.dow_top_hours || {})[String(this.mobileSelectedDow)] || (this.data?.dow_top_hours || {})[this.mobileSelectedDow] || [];
            return { row, tops };
        },

        get activeOffersUrl() {
            const qs = new URLSearchParams({ source: 'bdc', status: 'active' });
            if (this.filters.profile_slug && this.filters.profile_slug !== 'all') {
                qs.set('profile', this.filters.profile_slug);
            }
            if (this.filters.category && this.filters.category !== 'all') {
                qs.set('category', this.filters.category);
            }
            return `/?${qs.toString()}`;
        },

        metricDescription() {
            if (this.heatmapMetric === 'per_day') return 'Nombre moyen de BDC publiés par jour (normalisé par nombre de jours distincts).';
            if (this.heatmapMetric === 'share_pct') return 'Contribution en % de chaque créneau sur 100% du total des BDC filtrés (immunisé aux jours rares).';
            if (this.heatmapMetric === 'pct_deposit') return 'Part des BDC exigeant une caution provisoire / bancaire / chèque certifié (exclut la retenue de garantie).';
            if (this.heatmapMetric === 'pct_le_52h') return 'Part des BDC clôturant en ≤ 52 h — plus élevé = urgence critique de consultation.';
            if (this.heatmapMetric === 'pct_l_xl') return 'Part des BDC à forte charge (6+ lignes) nécessitant plus de temps ou devis fournisseur.';
            return 'Score composite (0–100) combinant Volume normalisé (65%) et Urgence ≤ 52 h (35%).';
        },

        confidenceClass(level) {
            if (level === 'FIABLE') return 'bg-emerald-500/15 border-emerald-500/40 text-emerald-700 dark:text-emerald-300';
            if (level === 'PROVISOIRE') return 'bg-amber-500/15 border-amber-500/40 text-amber-800 dark:text-amber-300';
            return 'bg-rose-500/15 border-rose-500/40 text-rose-700 dark:text-rose-300';
        },
    };
}
