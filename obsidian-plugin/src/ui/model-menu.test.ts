import { expect, it, vi } from "vitest";
import type { ModelOut } from "../generated/assistant";
import { fillModelMenu, providerGroups } from "./model-menu";

it("keeps a rejected provider visible, with disabled models and reasoning, and folds only missing keys", () => {
  const rejected: ModelOut = {
    id: "openai/a", name: "A", label: "A", provider: "openai", provider_name: "OpenAI", configured: true,
    available: false, reason: "HTTP 401", disabled_reason: "HTTP 401", vision: false, supports_vision: false, priced: true,
    levels: [{ reasoning: "low", name: "Low" }], reasoning_levels: ["low"],
  };
  const list = [rejected, { ...rejected, provider: "gemini", provider_name: "Gemini", id: "gemini/b", configured: false, reason: "No key" }];
  expect(providerGroups(list).unconfigured.map((g) => g.id)).toEqual(["gemini"]);
  const menu = document.createElement("div");
  const actions = { browse: vi.fn(), level: vi.fn(), pick: vi.fn(), toggleUnconfigured: vi.fn() };
  fillModelMenu(menu, { list, current: rejected.id, reasoning: "low", provider: null, pending: false, unconfiguredOpen: false }, actions);
  expect(menu.textContent).toContain("OpenAI");
  expect(menu.textContent).not.toContain("Gemini");
  expect(menu.textContent).toContain("HTTP 401");
  for (const name of ["A", "Low"]) {
    const button = [...menu.querySelectorAll("button")].find((b) => b.textContent === name)!;
    expect(button.disabled).toBe(true);
    button.click();
  }
  expect(actions.level).not.toHaveBeenCalled();
  expect(actions.pick).not.toHaveBeenCalled();
});
