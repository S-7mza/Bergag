/**
 * Page controller for /chiffrage (Pricing & Margin Simulator - Decree 2-22-431).
 */
function pricingPage() {
    return {
        pricingStudioBaseCost: 150000,
        pricingStudioLogistics: 12000,
        pricingStudioMarginPct: 25,
        pricingStudioTva: 20,
        studioFloorPrice: 0,
        studioRecommendedBid: 0,
        studioGrossMargin: 0,

        async init() {
            await Alpine.store('app').initAuth({ requireAuth: true, allowedRoles: ['admin', 'analyst'] });
            this.recalcStudioPricing();
        },

        recalcStudioPricing() {
            const base = Number(this.pricingStudioBaseCost) || 0;
            const log = Number(this.pricingStudioLogistics) || 0;
            const marginPct = Number(this.pricingStudioMarginPct) || 0;
            const tva = Number(this.pricingStudioTva) || 20;

            const costHT = base + log;
            const tvaFactor = 1 + tva / 100;
            this.studioFloorPrice = costHT * tvaFactor;
            const marginAmountHT = costHT * (marginPct / 100);
            this.studioGrossMargin = marginAmountHT;
            this.studioRecommendedBid = (costHT + marginAmountHT) * tvaFactor;
        },
    };
}
