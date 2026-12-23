/**
 * styles.css is assembled at build (styles/assemble.mjs) from styles/*.css in styles/order.json's order. The root
 * file stays committed (the release, the test vault and the other style tests read it): it must be exactly the partials
 * joined, so nothing is edited in the root file alone and the cascade order is the partials' order.
 */
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import order from "../styles/order.json";

const root = process.cwd();
const lf = (s: string): string => s.replace(/\r\n/g, "\n");
const part = (name: string): string => lf(readFileSync(join(root, "styles", name), "utf8"));

describe("styles.css assembly", () => {
  it("lists every partial under styles/ exactly once", () => {
    const files = readdirSync(join(root, "styles")).filter((f) => f.endsWith(".css")).sort();
    expect([...order].sort()).toEqual(files);
    expect(new Set(order).size).toBe(order.length);
  });

  it("styles.css is the partials joined in order, byte for byte (line ends aside); run `node styles/assemble.mjs` after editing a partial", () => {
    expect(lf(readFileSync(join(root, "styles.css"), "utf8"))).toBe(order.map(part).join(""));
  });

  it("every partial ends with a line break, so no rule is glued to the next partial's first line", () => {
    for (const name of order) expect(part(name).endsWith("\n"), name).toBe(true);
  });
});
