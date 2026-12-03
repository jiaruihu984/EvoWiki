/** Minimal functional fallback for headless/jsdom tests; full theme rules live in styles.css. */
export const POINTS_CSS = `
.evowiki-points .evowiki-points-hide:not(.evowiki-points-open .evowiki-points-hide) { display: none !important; }
.evowiki-points .evowiki-points-partial:not(.evowiki-points-open) { font-size: 0; line-height: 0; visibility: hidden; }
.evowiki-points .evowiki-key,
.evowiki-points .evowiki-points-keep { visibility: visible; }
`;
