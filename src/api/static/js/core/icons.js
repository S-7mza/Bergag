/**
 * Vector Icon Registry (Lucide-derived SVG symbols in partials/_icon_sprite.html, ISC license).
 * Resolves sector `icon_key`, legacy emoji glyphs, or profile IDs to a symbol href (`#i-<key>`).
 */
window.BergagIcons = {
    KEYS: new Set([
        'globe', 'monitor', 'server', 'code', 'zap', 'sparkles', 'video',
        'building', 'hard-hat', 'file-text', 'package', 'flask', 'megaphone',
        'sprout', 'bar-chart', 'compass', 'snowflake', 'flame', 'heart-pulse',
        'shield', 'wrench', 'utensils', 'shirt', 'truck', 'scale', 'tag',
        'settings',
    ]),
    EMOJI_TO_KEY: {
        '🌐': 'globe',
        '🖥': 'server',
        '💻': 'code',
        '⚡': 'zap',
        '🔌': 'zap',
        '📹': 'video',
        '🏗': 'hard-hat',
        '📑': 'package',
        '🧪': 'flask',
        '📢': 'megaphone',
        '🌱': 'sprout',
        '📊': 'compass',
        '❄': 'snowflake',
        '🧯': 'flame',
        '🏥': 'heart-pulse',
        '🧹': 'shield',
        '🔧': 'wrench',
        '🍽': 'utensils',
        '🦺': 'shirt',
        '🚚': 'truck',
        '⚖': 'scale',
        '🏷': 'tag',
        '⚙': 'settings',
    },
    PROFILE_TO_KEY: {
        all: 'globe',
        tous: 'globe',
        it_hardware: 'server',
        software_data: 'code',
        special_ai_hybrid: 'sparkles',
        electricite_fluides: 'zap',
        cctv_security: 'video',
        btp_construction: 'hard-hat',
        bureau_mobilier: 'package',
        chimie_labo_traitement_eau: 'flask',
        communication_event: 'megaphone',
        equipement_agriculture_irrig: 'sprout',
        etudes_conseil: 'compass',
        froid_cuisines_equipement_hotelier: 'snowflake',
        incendie_securite_industrielle: 'flame',
        medical_pharma: 'heart-pulse',
        nettoyage_gardiennage: 'shield',
        outillage_quincaillerie_atelier: 'wrench',
        restauration_alimentaire: 'utensils',
        textile_habillement_epi: 'shirt',
        transport_vehicules: 'truck',
        bascule_mondial: 'scale',
    },
    PROFILE_TO_TONE: {
        special_ai_hybrid: 'emerald',
        software_data: 'emerald',
        it_hardware: 'emerald',
        electricite_fluides: 'amber',
        btp_construction: 'amber',
        outillage_quincaillerie_atelier: 'amber',
        incendie_securite_industrielle: 'amber',
        medical_pharma: 'sky',
        chimie_labo_traitement_eau: 'sky',
        froid_cuisines_equipement_hotelier: 'sky',
        cctv_security: 'indigo',
        etudes_conseil: 'indigo',
        bascule_mondial: 'indigo',
        communication_event: 'indigo',
        transport_vehicules: 'slate',
        nettoyage_gardiennage: 'slate',
        bureau_mobilier: 'slate',
        equipement_agriculture_irrig: 'emerald',
        restauration_alimentaire: 'amber',
        textile_habillement_epi: 'slate',
    },
    resolveKey(input) {
        if (!input) return 'tag';
        if (typeof input === 'object') {
            const explicitKey = String(input.icon_key || '').trim().toLowerCase();
            if (explicitKey && this.KEYS.has(explicitKey)) return explicitKey;
            const idHint = String(input.id || input.profile_id || input.tenant_id || '').trim().toLowerCase();
            if (idHint && this.PROFILE_TO_KEY[idHint]) return this.PROFILE_TO_KEY[idHint];
            if (input.icon) return this.resolveKey(input.icon);
            return 'tag';
        }
        const raw = String(input).trim();
        const lower = raw.toLowerCase();
        if (this.KEYS.has(lower)) return lower;
        if (this.PROFILE_TO_KEY[lower]) return this.PROFILE_TO_KEY[lower];
        const stripped = raw.replace(/\uFE0F/g, '');
        if (this.EMOJI_TO_KEY[stripped]) return this.EMOJI_TO_KEY[stripped];
        if (this.EMOJI_TO_KEY[raw]) return this.EMOJI_TO_KEY[raw];
        return 'tag';
    },
    resolveTone(input) {
        if (!input) return 'emerald';
        if (typeof input === 'object') {
            const explicit = String(input.tone || '').trim().toLowerCase();
            if (explicit) return explicit;
            const idHint = String(input.id || input.profile_id || '').trim().toLowerCase();
            return this.PROFILE_TO_TONE[idHint] || 'emerald';
        }
        const lower = String(input).trim().toLowerCase();
        return this.PROFILE_TO_TONE[lower] || 'emerald';
    },
    href(input) {
        return `#i-${this.resolveKey(input)}`;
    },
};
