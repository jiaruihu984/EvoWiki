// styles.css is assembled from styles/*.css in the order styles/order.json gives (the partials are cut from the one
// stylesheet at its section markers, so the order IS the cascade). esbuild.config.mjs runs this on every build, dev and
// production; the root styles.css stays committed because the release, the test vault and the tests read it, and
// src/styles-assembly.test.ts fails when it is not exactly the partials joined.
// It lives here, not in scripts/, because the public source export ships styles/ but not scripts/.
// Run by hand from obsidian-plugin/: node styles/assemble.mjs
import { readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const DIR = dirname(fileURLToPath(import.meta.url));
const ROOT = join(DIR, "..");

/** The partials' file names, in cascade order. */
export const styleParts = () => JSON.parse(readFileSync(join(DIR, "order.json"), "utf8"));

/** The partials joined byte for byte. */
export function assembleStyles() {
  return Buffer.concat(styleParts().map((name) => readFileSync(join(DIR, name))));
}

/** Writes styles.css only when it differs (a watch build does not touch an unchanged file); true when written. */
export function writeStyles() {
  const out = assembleStyles();
  const target = join(ROOT, "styles.css");
  let current = null;
  try { current = readFileSync(target); } catch { /* first build */ }
  if (current !== null && current.equals(out)) return false;
  writeFileSync(target, out);
  return true;
}

export const STYLES_DIR = DIR;

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  console.log(writeStyles() ? "styles.css assembled" : "styles.css unchanged");
}
