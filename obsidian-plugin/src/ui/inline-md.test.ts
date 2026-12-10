import { describe, expect, it } from "vitest";
import { inlineEl } from "./inline-md";

describe("inlineEl", () => {
  it("draws `code` as <code> and $tex$ through MathJax; prices and spaced dollars stay text", async () => {
    const e = inlineEl("div", "stem", "`120` 是标量，`[120]` 是向量；方差 $s^2$ 花费 $5 和 $10 元");
    expect([...e.querySelectorAll("code")].map((c) => c.textContent)).toEqual(["120", "[120]"]);
    await new Promise((r) => setTimeout(r, 0));
    expect(e.querySelectorAll("mjx-container")).toHaveLength(1);
    expect(e.textContent).toBe("120 是标量，[120] 是向量；方差 [math] s^2 花费 $5 和 $10 元");
    expect(e.className).toBe("ew-stem");
  });
});
