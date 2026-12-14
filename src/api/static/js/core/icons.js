/**
 * Vector Icon Registry (Lucide-derived SVG symbols in partials/_icon_sprite.html, ISC license).
 * Resolves sector `icon_key`, legacy emoji glyphs, or profile IDs to a symbol href (`#i-<key>`).
 */
window.BergagIcons = {
    KEYS: new Set([
        'globe', 'monitor', 'code', 'zap', 'video', 'building', 'file-text',
        'flask', 'megaphone', 'sprout', 'bar-chart', 'snowflake', 'flame',
        'heart-pulse', 'shield', 'wrench', 'utensils', 'shirt', 'truck',
        'scale', 'tag', 'settings',
    ]),
    EMOJI_TO_KEY: {
        '🌐': 'globe',
        '🖥': 'monitor',
        '💻': 'code',
        '⚡': 'zap',
        '📹': 'video',
        '🏗': 'building',
        '📑': 'file-text',
        '🧪': 'flask',
        '📢': 'megaphone',
        '🌱': 'sprout',
        '📊': 'bar-chart',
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
        it_hardware: 'monitor',
        software_data: 'code',
        special_ai_hybrid: 'zap',
        electricite_fluides: 'zap',
        cctv_security: 'video',
        btp_construction: 'building',
        bureau_mobilier: 'file-text',
        chimie_labo_traitement_eau: 'flask',
        communication_event: 'megaphone',
        equipement_agriculture_irrig: 'sprout',
        etudes_conseil: 'bar-chart',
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
    href(input) {
        return `#i-${this.resolveKey(input)}`;
    },
};
