import { describe, expect, it } from "vitest";
import { titleShownOutside } from "./frame-host";

function tag(name: string, attrs: Record<string, string> = {}, ...kids: (Node | string)[]): HTMLElement {
  const e = document.createElement(name);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  e.append(...kids);
  return e;
}
function note(above: string): HTMLElement {
  const root = tag("div", { id: "root" });
  document.body.replaceChildren(tag("div", {}, tag("h3", {}, above), tag("div", { "data-evoui-block": "a1" }, root)));
  return root;
}

describe("titleShownOutside", () => {
  it("is true when the heading right above the block says the block's title", () => {
    expect(titleShownOutside(note("分散程度 和方差"), { title: "分散程度和方差" })).toBe(true);
  });
  it("is false for another heading or a block without a title", () => {
    expect(titleShownOutside(note("别的标题"), { title: "分散程度和方差" })).toBe(false);
    expect(titleShownOutside(note("x"), {})).toBe(false);
  });
  it("is true inside a card that shows the title itself", () => {
    const root = tag("div");
    document.body.replaceChildren(tag("div", { "data-evoui-titled": "" }, root));
    expect(titleShownOutside(root, { title: "t" })).toBe(true);
  });
});
