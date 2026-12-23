/**
 * The plugin class is main.ts plus its parts under src/bootstrap/ (sub-controllers it composes). Source guards that name
 * "main.ts" mean that one class: they read it whole here, and count a bootstrap/ file as main.ts.
 */
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";

const SRC = join(__dirname, "..", "src");

/** main.ts and every non-test file under src/bootstrap/, joined. */
export function pluginClassSource(): string {
  const parts = readdirSync(join(SRC, "bootstrap")).filter((f) => f.endsWith(".ts") && !f.endsWith(".test.ts")).sort();
  return [readFileSync(join(SRC, "main.ts"), "utf8"), ...parts.map((f) => readFileSync(join(SRC, "bootstrap", f), "utf8"))].join("\n");
}

/** A path relative to src/ as the guards name it: a bootstrap/ part is main.ts. */
export const asClassPath = (rel: string): string => (rel.startsWith("bootstrap/") ? "main.ts" : rel);
