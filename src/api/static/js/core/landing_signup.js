/**
 * Interactive 3-Step Social-Style Subscription & Landing Page Controller.
 * Works both embedded on `/` (unauthenticated view) and standalone on `/inscription`.
 */
(function () {
    const FALLBACK_SECTORS = [
        { id: 'special_ai_hybrid', name: 'Solutions Numériques & IA', icon: '⚡', icon_key: 'sparkles', tone: 'emerald', description: 'Digital, logiciels, matériel IT & services hybrides' },
        { id: 'software_data', name: 'Logiciels, Web & Data', icon: '💻', icon_key: 'code', tone: 'emerald', description: 'Développement applicatif, cloud, ERP & cybersécurité' },
        { id: 'it_hardware', name: 'Matériel Informatique & Réseaux', icon: '🖥️', icon_key: 'server', tone: 'emerald', description: 'Serveurs, postes de travail, switches & infrastructure' },
        { id: 'cctv_security', name: 'Vidéosurveillance & Contrôle d’Accès', icon: '📹', icon_key: 'video', tone: 'indigo', description: 'Caméras IP, NVR, alarmes & sécurité électronique' },
        { id: 'btp_construction', name: 'BTP, Génie Civil & Aménagement', icon: '🏗️', icon_key: 'hard-hat', tone: 'amber', description: 'Travaux publics, gros œuvre, voirie & réhabilitation' },
        { id: 'electricite_fluides', name: 'Électricité, Éclairage & Fluides', icon: '⚡', icon_key: 'zap', tone: 'amber', description: 'Câblage, solaire, climatisation & groupes électrogènes' },
        { id: 'medical_pharma', name: 'Médical, Laboratoire & Pharma', icon: '🏥', icon_key: 'heart-pulse', tone: 'sky', description: 'Équipements hospitaliers, réactifs & consommables' },
        { id: 'transport_vehicules', name: 'Transport, Véhicules & Logistique', icon: '🚚', icon_key: 'truck', tone: 'slate', description: 'Flotte auto, location, maintenance & acheminement' },
        { id: 'nettoyage_gardiennage', name: 'Nettoyage, Hygiène & Gardiennage', icon: '🧹', icon_key: 'shield', tone: 'slate', description: 'Propreté des locaux, sécurité privée & espaces verts' },
        { id: 'bureau_mobilier', name: 'Fournitures & Mobilier de Bureau', icon: '📑', icon_key: 'package', tone: 'slate', description: 'Papeterie, mobilier ergonomique & impression' },
        { id: 'etudes_conseil', name: 'Études, Audit & Conseil', icon: '📊', icon_key: 'compass', tone: 'indigo', description: 'Assistance technique, maîtrise d’œuvre & formation' },
        { id: 'communication_event', name: 'Communication & Événementiel', icon: '📢', icon_key: 'megaphone', tone: 'indigo', description: 'Impression, signalétique, régie & campagnes' },
    ];

    const FALLBACK_REGIONS = [
        'Tout le Maroc',
        'Casablanca-Settat',
        'Rabat-Salé-Kénitra',
        'Tanger-Tétouan-Al Hoceïma',
        'Marrakech-Safi',
        'Fès-Meknès',
        'Souss-Massa',
        'Oriental',
    ];

    const REGION_LABELS_AR = {
        'Tout le Maroc': 'كل المغرب',
        'Casablanca-Settat': 'الدار البيضاء - سطات',
        'Rabat-Salé-Kénitra': 'الرباط - سلا - القنيطرة',
        'Tanger-Tétouan-Al Hoceïma': 'طنجة - تطوان - الحسيمة',
        'Marrakech-Safi': 'مراكش - آسفي',
        'Fès-Meknès': 'فاس - مكناس',
        'Souss-Massa': 'سوس - ماسة',
        'Oriental': 'الشرق',
        'Béni Mellal-Khénifra': 'بني ملال - خنيفرة',
        'Drâa-Tafilalet': 'درعة - تافيلالت',
        'Laâyoune-Sakia El Hamra': 'العيون - الساقية الحمراء',
        'Guelmim-Oued Noun': 'كلميم - واد نون',
        'Dakhla-Oued Ed-Dahab': 'الداخلة - وادي الذهب',
    };

    window.landingSignupWidget = function ({ standalone = false, lang = 'fr' } = {}) {
        return {
            standalone,
            lang: lang === 'ar' ? 'ar' : 'fr',
            mode: 'signup', // 'signup' | 'login'
            step: 1,
            loading: false,
            error: '',
            showPassword: false,
            showAllSectors: false,
            sectorExplicitlyChosen: false,
            sectorQuery: '',

            form: {
                email: '',
                password: '',
                company_name: '',
                sector_slug: 'special_ai_hybrid',
                secondary_sectors: [],
                region: 'Tout le Maroc',
                alerts_enabled: true,
                website: '', // honeypot
            },

            loginForm: {
                username_or_email: '',
                password: '',
                showPassword: false,
            },

            sectors: FALLBACK_SECTORS,
            regions: FALLBACK_REGIONS,
            pulse: {
                active_bdc: null,
                active_ao: null,
                closing_24h: null,
                total_awards: null,
            },

            init() {
                try {
                    const params = new URLSearchParams(window.location.search);
                    const reqMode = (params.get('mode') || '').toLowerCase();
                    if (reqMode === 'login') this.mode = 'login';
                    const reqSector = (params.get('sector') || '').trim();
                    if (reqSector) {
                        this.form.sector_slug = reqSector;
                        this.sectorExplicitlyChosen = true;
                    }
                } catch (e) {}
                this.loadLandingData();
            },

            async loadLandingData() {
                try {
                    const [optRes, pulseRes] = await Promise.allSettled([
                        fetch('/api/auth/signup-options'),
                        fetch('/api/analytics/market-pulse'),
                    ]);
                    if (optRes.status === 'fulfilled' && optRes.value.ok) {
                        const opts = await optRes.value.json();
                        if (Array.isArray(opts.sectors) && opts.sectors.length > 0) {
                            this.sectors = opts.sectors;
                        }
                        if (Array.isArray(opts.regions) && opts.regions.length > 0) {
                            this.regions = opts.regions;
                        }
                    }
                    if (pulseRes.status === 'fulfilled' && pulseRes.value.ok) {
                        const p = await pulseRes.value.json();
                        this.pulse = {
                            active_bdc: p.active_bdc ?? null,
                            active_ao: p.active_ao ?? null,
                            closing_24h: p.closing_24h ?? null,
                            total_awards: p.total_awards ?? null,
                        };
                    }
                } catch (e) {}
            },

            visibleSectors() {
                const picker = window.MostacharSectorPicker;
                if (picker) {
                    const ranked = picker.rankSectors(this.sectors, this.sectorQuery);
                    if ((this.sectorQuery || '').trim()) return ranked;
                    return this.showAllSectors ? ranked : ranked.slice(0, 8);
                }
                if (this.showAllSectors) return this.sectors;
                return this.sectors.slice(0, 8);
            },
            sectorDisplayName(sec) {
                if (!sec) return '';
                return this.lang === 'ar' ? (sec.name_ar || sec.name) : sec.name;
            },
            sectorDisplayDesc(sec) {
                if (!sec) return '';
                return this.lang === 'ar' ? (sec.description_ar || sec.description || '') : (sec.description || '');
            },
            sectorLiveBadge(sec) {
                return window.MostacharSectorPicker ? window.MostacharSectorPicker.formatLiveBadge(sec, this.lang) : '';
            },
            selectionSummary() {
                if (!window.MostacharSectorPicker) {
                    return { count: 1, names: [this.selectedSectorMeta().name], hasCounts: false, bdc: 0, ao: 0, total: 0, samples: [] };
                }
                return window.MostacharSectorPicker.summarizeSelection(this.sectors, this.form.sector_slug, this.form.secondary_sectors, this.lang);
            },
            selectPrimarySector(id) {
                this.form.sector_slug = id;
                this.sectorExplicitlyChosen = true;
                this.form.secondary_sectors = (this.form.secondary_sectors || []).filter((s) => s !== id);
            },
            toggleSecondarySector(id) {
                if (id === this.form.sector_slug) return;
                const cur = Array.isArray(this.form.secondary_sectors) ? [...this.form.secondary_sectors] : [];
                const idx = cur.indexOf(id);
                if (idx >= 0) {
                    cur.splice(idx, 1);
                } else if (cur.length < 2) {
                    cur.push(id);
                    this.sectorExplicitlyChosen = true;
                }
                this.form.secondary_sectors = cur;
            },
            isSecondarySector(id) {
                return Array.isArray(this.form.secondary_sectors) && this.form.secondary_sectors.includes(id);
            },
            applyBestSectorMatch() {
                const ranked = this.visibleSectors();
                if (ranked.length && ranked[0]._matchScore > 0) {
                    this.selectPrimarySector(ranked[0].id);
                }
            },

            regionLabel(reg) {
                if (this.lang === 'ar' && REGION_LABELS_AR[reg]) return REGION_LABELS_AR[reg];
                return reg;
            },

            selectedSectorMeta() {
                return (
                    this.sectors.find((s) => s.id === this.form.sector_slug)
                    || this.sectors[0]
                    || { id: this.form.sector_slug, name: this.lang === 'ar' ? 'القطاع الرئيسي' : 'Secteur principal', icon: '🏷️' }
                );
            },

            passwordStrength() {
                const pwd = this.form.password || '';
                if (!pwd) return { label: '', pct: 0, color: 'bg-slate-700' };
                let score = 0;
                if (pwd.length >= 8) score += 40;
                if (pwd.length >= 12) score += 20;
                if (/[A-Z]/.test(pwd) && /[a-z]/.test(pwd)) score += 20;
                if (/[0-9]/.test(pwd) || /[^A-Za-z0-9]/.test(pwd)) score += 20;
                const isAr = this.lang === 'ar';
                if (score >= 80) return { label: isAr ? 'كلمة مرور قوية' : 'Mot de passe solide', pct: 100, color: 'bg-emerald-500' };
                if (score >= 50) return { label: isAr ? 'متوسطة' : 'Correct', pct: 66, color: 'bg-amber-400' };
                return { label: isAr ? '8 أحرف على الأقل' : '8 caractères minimum', pct: 33, color: 'bg-rose-500' };
            },

            switchMode(nextMode) {
                this.mode = nextMode;
                this.error = '';
            },

            pickSectorAndFocus(sectorId) {
                this.form.sector_slug = sectorId;
                this.mode = 'signup';
                if (this.step < 2 && this.isValidEmail(this.form.email) && this.form.password.length >= 8) {
                    this.step = 2;
                }
                const el = document.getElementById('signup-card');
                if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
            },

            isValidEmail(val) {
                const cleaned = String(val || '').trim();
                const at = cleaned.indexOf('@');
                return at > 0 && cleaned.indexOf('.', at) > at + 1 && !cleaned.includes(' ');
            },

            nextStep() {
                this.error = '';
                const isAr = this.lang === 'ar';
                if (this.step === 1) {
                    if (!this.isValidEmail(this.form.email)) {
                        this.error = isAr
                            ? 'يرجى إدخال بريد إلكتروني مهني صحيح.'
                            : 'Veuillez saisir une adresse email professionnelle valide.';
                        return;
                    }
                    if ((this.form.password || '').length < 8) {
                        this.error = isAr
                            ? 'يجب أن تتكون كلمة المرور من 8 أحرف على الأقل.'
                            : 'Le mot de passe doit contenir au moins 8 caractères.';
                        return;
                    }
                    this.step = 2;
                    return;
                }
                if (this.step === 2) {
                    if ((this.form.company_name || '').trim().length < 2) {
                        this.error = isAr
                            ? 'يرجى إدخال اسم مقاولتك.'
                            : 'Veuillez indiquer le nom de votre entreprise.';
                        return;
                    }
                    this.step = 3;
                }
            },

            prevStep() {
                this.error = '';
                if (this.step > 1) this.step -= 1;
            },

            _completeAuth(data) {
                if (window.BergagAPI?.syncUserSession) {
                    window.BergagAPI.syncUserSession(data.user, data.token);
                    if (data.user?.default_profile) {
                        window.BergagAPI.setActiveProfile(data.user.default_profile);
                    }
                } else {
                    try {
                        localStorage.setItem('bergag_user', JSON.stringify(data.user));
                        localStorage.setItem('bergag_token', data.token);
                    } catch (e) {}
                }

                if (this.standalone) {
                    window.location.href = '/app';
                    return;
                }
                window.dispatchEvent(new CustomEvent('bergag:auth-success', { detail: data }));
            },

            async submitRegister() {
                this.error = '';
                const isAr = this.lang === 'ar';
                if (!this.isValidEmail(this.form.email)) {
                    this.step = 1;
                    this.error = isAr
                        ? 'يرجى إدخال بريد إلكتروني مهني صحيح.'
                        : 'Veuillez saisir une adresse email professionnelle valide.';
                    return;
                }
                if ((this.form.password || '').length < 8) {
                    this.step = 1;
                    this.error = isAr
                        ? 'يجب أن تتكون كلمة المرور من 8 أحرف على الأقل.'
                        : 'Le mot de passe doit contenir au moins 8 caractères.';
                    return;
                }
                if ((this.form.company_name || '').trim().length < 2) {
                    this.step = 2;
                    this.error = isAr
                        ? 'يرجى إدخال اسم مقاولتك.'
                        : 'Veuillez indiquer le nom de votre entreprise.';
                    return;
                }

                this.loading = true;
                try {
                    const res = await fetch('/api/auth/register', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        credentials: 'same-origin',
                        body: JSON.stringify({
                            email: this.form.email.trim(),
                            password: this.form.password,
                            company_name: this.form.company_name.trim(),
                            sector_slug: this.form.sector_slug,
                            secondary_sectors: Array.isArray(this.form.secondary_sectors) ? this.form.secondary_sectors : [],
                            region: this.form.region,
                            alerts_enabled: Boolean(this.form.alerts_enabled),
                            website: this.form.website || '',
                        }),
                    });
                    const data = await res.json().catch(() => ({}));
                    if (!res.ok) {
                        this.error = data.detail || (isAr ? `تعذر إنشاء الحساب (HTTP ${res.status}).` : `Inscription impossible (HTTP ${res.status}).`);
                        if (res.status === 409) {
                            this.loginForm.username_or_email = this.form.email.trim();
                        }
                        return;
                    }
                    this._completeAuth(data);
                } catch (e) {
                    this.error = isAr
                        ? 'حدث خطأ في الشبكة أثناء إنشاء حسابك.'
                        : 'Erreur réseau lors de la création de votre espace.';
                } finally {
                    this.loading = false;
                }
            },

            async submitLogin() {
                this.error = '';
                const isAr = this.lang === 'ar';
                const identifier = (this.loginForm.username_or_email || '').trim();
                const password = this.loginForm.password || '';
                if (!identifier || !password) {
                    this.error = isAr
                        ? 'يرجى إدخال البريد الإلكتروني (أو اسم المستخدم) وكلمة المرور.'
                        : 'Veuillez saisir votre email (ou identifiant) et votre mot de passe.';
                    return;
                }

                this.loading = true;
                try {
                    const res = await fetch('/api/auth/login', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        credentials: 'same-origin',
                        body: JSON.stringify({ username_or_email: identifier, password }),
                    });
                    const data = await res.json().catch(() => ({}));
                    if (!res.ok) {
                        this.error = data.detail || (isAr ? 'بيانات الدخول غير صحيحة.' : 'Identifiants incorrects.');
                        return;
                    }
                    this._completeAuth(data);
                } catch (e) {
                    this.error = isAr
                        ? 'حدث خطأ في الشبكة أثناء تسجيل الدخول.'
                        : 'Erreur réseau lors de la connexion.';
                } finally {
                    this.loading = false;
                }
            },

            formatStat(val, fallbackLabel) {
                if (val === null || val === undefined) return fallbackLabel;
                return Number(val).toLocaleString('fr-FR');
            },
        };
    };
})();
