/** Minimal functional fallback for headless/jsdom tests; full theme rules live in styles.css. */
export const POINTS_CSS = `
.evowiki-points-on .evowiki-points-hide:not(.evowiki-points-open .evowiki-points-hide) { display: none !important; }
.evowiki-points-on .evowiki-points-partial:not(.evowiki-points-open) { font-size: 0; line-height: 0; visibility: hidden; }
.evowiki-points-on .evowiki-key,
.evowiki-points-on .evowiki-points-keep { visibility: visible; }
`;
