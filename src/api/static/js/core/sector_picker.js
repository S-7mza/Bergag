/**
 * Shared smart sector picker helpers for /login (Google onboarding) and /inscription (3-step & Google).
 * Supports:
 * - Idea 1: Plain-French/Arabic visual cards (zero jargon, complete descriptions)
 * - Idea 2: Multi-sector selection (1 primary + up to 2 secondary) + live AO/BDC preview counts
 * - Idea 3: Free-text "Décrivez votre activité en 1 phrase" accent-insensitive auto-matching
 */
(function () {
    const FALLBACK_SECTORS = [
        { id: 'special_ai_hybrid', name: 'IT, Digital & Services Multi-activités', name_ar: 'المعلوميات والرقمنة والخدمات المتعددة', icon_key: 'sparkles', tone: 'emerald', description: 'Projets IT, logiciels, matériel, IA et prestations techniques combinées.', description_ar: 'مشاريع تكنولوجيا المعلومات والبرمجيات والعتاد والذكاء الاصطناعي.', keywords: ['it', 'digital', 'numérique', 'ia', 'système', 'informatique', 'multi'], examples: ['Transformation digitale & portail web', 'Fourniture & intégration IT'] },
        { id: 'software_data', name: 'Logiciels, Web & Data', name_ar: 'البرمجيات والويب والبيانات', icon_key: 'code', tone: 'emerald', description: 'Développement applicatif, ERP, cloud, cybersécurité et BI.', description_ar: 'تطوير التطبيقات والمواقع والبيانات والأمن السيبراني.', keywords: ['logiciel', 'web', 'application', 'erp', 'cloud', 'data', 'cybersécurité', 'site'], examples: ['Développement application métier', 'Licence logiciel & hébergement'] },
        { id: 'it_hardware', name: 'Matériel IT & Réseaux', name_ar: 'عتاد المعلوميات والشبكات', icon_key: 'server', tone: 'emerald', description: 'PC, serveurs, switches, imprimantes, onduleurs et câblage réseau.', description_ar: 'حواسيب، خوادم، طابعات، شبكات وكابلات.', keywords: ['pc', 'ordinateur', 'serveur', 'switch', 'wifi', 'imprimante', 'onduleur', 'réseau', 'câblage'], examples: ['Acquisition ordinateurs & imprimantes', 'Câblage réseau & switches'] },
        { id: 'cctv_security', name: "Vidéosurveillance & Contrôle d'accès", name_ar: 'كاميرات المراقبة والتحكم في الولوج', icon_key: 'video', tone: 'indigo', description: 'Caméras IP, NVR, alarmes, interphones, pointeuses et sécurité électronique.', description_ar: 'كاميرات المراقبة، أجهزة الإنذار، البصمة والتحكم في الدخول.', keywords: ['caméra', 'cctv', 'vidéosurveillance', 'nvr', 'alarme', 'contrôle accès', 'pointeuse', 'interphone'], examples: ['Installation caméras IP & NVR', "Système alarme & contrôle d'accès"] },
        { id: 'btp_construction', name: 'BTP, Génie civil & Travaux', name_ar: 'البناء والأشغال العمومية', icon_key: 'hard-hat', tone: 'amber', description: 'Construction, rénovation, voirie, assainissement et aménagement.', description_ar: 'البناء، الترميم، الطرق، التطهير والتهيئة.', keywords: ['btp', 'construction', 'travaux', 'génie civil', 'voirie', 'route', 'assainissement', 'rénovation', 'bâtiment'], examples: ['Travaux de réhabilitation bâtiment', 'Aménagement voirie & trottoirs'] },
        { id: 'electricite_fluides', name: 'Électricité, Clim & Solaire', name_ar: 'الكهرباء والتكييف والطاقة الشمسية', icon_key: 'zap', tone: 'amber', description: 'Éclairage public, câblage, climatisation, plomberie et groupes électrogènes.', description_ar: 'الإنارة العمومية، التكييف، الترصيص والطاقة الشمسية.', keywords: ['électricité', 'éclairage', 'solaire', 'climatisation', 'clim', 'cvc', 'plomberie', 'groupe électrogène'], examples: ['Acquisition & pose climatiseurs', 'Éclairage public LED / solaire'] },
        { id: 'medical_pharma', name: 'Médical, Labo & Pharma', name_ar: 'الطب والمختبرات والصيدلة', icon_key: 'heart-pulse', tone: 'sky', description: 'Dispositifs médicaux, réactifs, équipements hospitaliers et consommables.', description_ar: 'المعدات الطبية، الكواشف والمستلزمات الاستشفائية.', keywords: ['médical', 'biomédical', 'hôpital', 'chu', 'pharma', 'réactif', 'laboratoire', 'consommable', 'dentaire'], examples: ['Fourniture dispositifs médicaux', 'Réactifs & consommables de laboratoire'] },
        { id: 'transport_vehicules', name: 'Véhicules, Engins & Pièces', name_ar: 'المركبات والآليات وقطع الغيار', icon_key: 'truck', tone: 'slate', description: 'Voitures, utilitaires, pièces de rechange, pneus, carburant et location.', description_ar: 'السيارات، الشاحنات، قطع الغيار، الإطارات والوقود.', keywords: ['véhicule', 'voiture', 'camion', 'engin', 'pièce', 'rechange', 'pneu', 'carburant', 'location', 'transport'], examples: ['Pièces de rechange & pneumatiques', 'Entretien & location de véhicules'] },
        { id: 'nettoyage_gardiennage', name: 'Nettoyage, Gardiennage & Hygiène', name_ar: 'النظافة والحراسة والحدائق', icon_key: 'shield', tone: 'slate', description: 'Gardiennage, propreté des locaux, désinfection et espaces verts.', description_ar: 'خدمات الحراسة، النظافة، التعقيم وصيانة المساحات الخضراء.', keywords: ['nettoyage', 'gardiennage', 'sécurité', 'hygiène', 'désinfection', 'espace vert', 'jardinage'], examples: ['Prestation de nettoyage des locaux', 'Gardiennage & sécurité des sites'] },
        { id: 'bureau_mobilier', name: 'Fournitures & Mobilier de bureau', name_ar: 'اللوازم والمفروشات المكتبية', icon_key: 'package', tone: 'slate', description: 'Papeterie, mobilier ergonomique, rayonnages et fournitures courantes.', description_ar: 'الوراقة، الأثاث المكتبي واللوازم الإدارية.', keywords: ['fourniture', 'bureau', 'papeterie', 'mobilier', 'chaise', 'fauteuil', 'armoire', 'cartouche'], examples: ['Fournitures de bureau & papeterie', 'Mobilier administratif & chaises'] },
        { id: 'etudes_conseil', name: 'Études, Audit & Formation', name_ar: 'الدراسات والتدقيق والتكوين', icon_key: 'compass', tone: 'indigo', description: 'Conseil, ingénierie, assistance technique, topographie et formation.', description_ar: 'الاستشارة، الدراسات التقنية، الطبوغرافيا والتكوين.', keywords: ['étude', 'conseil', 'audit', 'formation', 'assistance', 'ingénierie', 'topographie', 'bet', 'architecture'], examples: ['Étude technique / assistance maîtrise', 'Formation continue & audit'] },
        { id: 'communication_event', name: 'Communication, Event & Impression', name_ar: 'التواصل والتظاهرات والطباعة', icon_key: 'megaphone', tone: 'indigo', description: 'Événementiel, stands, signalétique, impression et audiovisuel.', description_ar: 'تنظيم التظاهرات، الطباعة، الإشهار والسمعي البصري.', keywords: ['communication', 'événement', 'stand', 'impression', 'imprimerie', 'signalétique', 'audiovisuel', 'traiteur'], examples: ["Travaux d'impression & signalétique", 'Organisation séminaire & stands'] },
    ];

    function normText(s) {
        return String(s || '')
            .toLowerCase()
            .normalize('NFD')
            .replace(/[\u0300-\u036f]/g, '')
            .trim();
    }

    function scoreSector(sec, rawQuery) {
        const q = normText(rawQuery);
        if (!q) return 0;
        const tokens = q.split(/[^a-z0-9\u0600-\u06ff]+/).filter((t) => t.length >= 2);
        const haystack = normText([
            sec.name || '',
            sec.name_ar || '',
            sec.description || '',
            sec.description_ar || '',
            (sec.keywords || []).join(' '),
            (sec.examples || []).join(' '),
        ].join(' '));
        let score = 0;
        if (haystack.includes(q)) score += 6;
        for (const t of tokens) {
            const kwHit = (sec.keywords || []).some((k) => {
                const nk = normText(k);
                return nk === t || nk.includes(t) || (t.length >= 4 && t.includes(nk));
            });
            if (kwHit) score += 4;
            else if (normText(sec.name).includes(t) || normText(sec.name_ar).includes(t)) score += 3;
            else if (haystack.includes(t)) score += 1;
        }
        return score;
    }

    function rankSectors(sectors, query) {
        const list = Array.isArray(sectors) && sectors.length ? sectors : FALLBACK_SECTORS;
        const q = String(query || '').trim();
        if (!q) return list.map((s) => ({ ...s, _matchScore: 0, _recommended: false }));
        const scored = list.map((s) => ({ ...s, _matchScore: scoreSector(s, q) }));
        scored.sort((a, b) => b._matchScore - a._matchScore);
        const best = scored[0]?._matchScore || 0;
        const matched = scored.filter((s) => s._matchScore > 0);
        if (!matched.length) return [];
        return matched.map((s, idx) => ({
            ...s,
            _recommended: best >= 3 && idx < 2 && s._matchScore >= Math.max(3, best - 2),
        }));
    }

    function summarizeSelection(sectors, primaryId, secondaryIds, lang) {
        const list = Array.isArray(sectors) && sectors.length ? sectors : FALLBACK_SECTORS;
        const chosen = [primaryId, ...(Array.isArray(secondaryIds) ? secondaryIds : [])]
            .filter(Boolean)
            .filter((v, i, arr) => arr.indexOf(v) === i);
        let bdc = 0;
        let ao = 0;
        let hasCounts = false;
        const names = [];
        const samples = [];
        for (const id of chosen) {
            const s = list.find((x) => x.id === id);
            if (!s) continue;
            names.push(lang === 'ar' ? (s.name_ar || s.name) : s.name);
            if (s.live_counts && s.live_counts.total > 0) {
                hasCounts = true;
                bdc += Number(s.live_counts.active_bdc || 0);
                ao += Number(s.live_counts.active_ao || 0);
                for (const st of (s.live_counts.sample_titles || [])) {
                    if (samples.length < 2 && !samples.includes(st)) samples.push(st);
                }
            }
        }
        return {
            count: chosen.length,
            names,
            hasCounts,
            bdc,
            ao,
            total: bdc + ao,
            samples,
        };
    }

    function formatLiveBadge(sec, lang) {
        const lc = sec?.live_counts;
        if (!lc || !lc.total) return '';
        if (lang === 'ar') {
            return `${lc.active_bdc} سند طلب · ${lc.active_ao} صفقة مفتوحة`;
        }
        const parts = [];
        if (lc.active_bdc > 0) parts.push(`${lc.active_bdc} BDC`);
        if (lc.active_ao > 0) parts.push(`${lc.active_ao} AO`);
        return parts.length ? `${parts.join(' · ')} ouvert(s)` : '';
    }

    window.MostacharSectorPicker = {
        FALLBACK_SECTORS,
        MAX_SECONDARY: 2,
        normText,
        rankSectors,
        summarizeSelection,
        formatLiveBadge,
    };
})();
