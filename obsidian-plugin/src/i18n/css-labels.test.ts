import { afterEach, expect, it } from "vitest";
import "../setup-copy";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { setUiLanguage } from "./index";
import { applyCssLabels } from "./css-labels";
import en from "./en.json";

afterEach(() => { setUiLanguage("zh"); document.body.removeAttribute("style"); });

it("the stylesheet's pseudo-element words are body variables that follow the UI language", () => {
  const off = applyCssLabels(document);
  expect(document.body.style.getPropertyValue("--ew-lbl-drop")).toBe('"放到这里"');
  setUiLanguage("en");
  expect(document.body.style.getPropertyValue("--ew-lbl-drop")).toBe('"Drop here"');
  expect(document.body.style.getPropertyValue("--ew-lbl-known")).toBe('"Known"');
  off();
  expect(document.body.style.getPropertyValue("--ew-lbl-drop")).toBe("");
});

it("styles.css draws no natural-language text of its own", () => {
  const css = readFileSync(join(process.cwd(), "styles.css"), "utf8");
  expect(css.match(/content\s*:\s*"[^"]*\p{Script=Han}[^"]*"/gu)).toBeNull();
});

it("the shaky state reads Familiar everywhere in English", () => {
  const shaky = Object.entries(en).filter(([k]) => /shaky|Shaky/.test(k));
  expect(shaky.length).toBeGreaterThanOrEqual(5);
  for (const [k, v] of shaky) if (/legendShaky|bandShaky|stateWord\.shaky/.test(k)) expect(v, k).toBe("Familiar");
});
