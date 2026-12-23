/**
 * WCAG 2.x contrast for the theme an HTML interactive is handed (html-frame.ts themeStyle). Obsidian's `--text-faint`
 * (#ababab on white: 2.3:1) and its default accent under white text (4.26:1) are fine for Obsidian's own hints and buttons
 * but not for a component's tick labels, legends and filled chips, which read them as body text (found by the real-Chromium
 * e2e sweep, test/e2e/test_components.py). A token that falls short is moved toward a reference colour until it reaches AA.
 */
export type Rgb = readonly [number, number, number];

/** WCAG AA for body text. */
export const AA = 4.5;

const channel = (v: number): number => { const s = v / 255; return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4; };
const luminance = (c: Rgb): number => 0.2126 * channel(c[0]) + 0.7152 * channel(c[1]) + 0.0722 * channel(c[2]);
export function contrast(a: Rgb, b: Rgb): number {
  const x = luminance(a), y = luminance(b);
  return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
}
const mix = (a: Rgb, b: Rgb, t: number): Rgb => [0, 1, 2].map((i) => Math.round(a[i]! + (b[i]! - a[i]!) * t)) as unknown as Rgb;

/**
 * `color` itself when it reaches `min` against every colour in `against`, else the first step from it toward `toward`
 * (5% at a time) that does; `toward` when nothing on the way does.
 */
export function readable(color: Rgb, against: readonly Rgb[], toward: Rgb, min = AA): Rgb {
  for (let step = 0; step <= 20; step++) {
    const c = mix(color, toward, step / 20);
    if (against.every((b) => contrast(c, b) >= min)) return c;
  }
  return toward;
}

/** `rgb(r, g, b)` / `rgba(r, g, b, a)` / `color(srgb r g b)` (a computed colour) → its channels; null for anything else. */
export function parseRgb(s: string): Rgb | null {
  const rgb = /^rgba?\(\s*([\d.]+)[\s,]+([\d.]+)[\s,]+([\d.]+)/.exec(s.trim());
  if (rgb) return [Number(rgb[1]), Number(rgb[2]), Number(rgb[3])];
  const srgb = /^color\(srgb\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)/.exec(s.trim());
  if (srgb) return [Number(srgb[1]) * 255, Number(srgb[2]) * 255, Number(srgb[3]) * 255].map(Math.round) as unknown as Rgb;
  return null;
}

export const cssRgb = (c: Rgb): string => `rgb(${c.map((v) => String(Math.round(v))).join(", ")})`;
