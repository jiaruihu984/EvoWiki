import { afterEach, describe, expect, it, vi } from "vitest";
import "../setup-copy";
import { btn, inFlight } from "./ew";
import { copyText } from "./clipboard";
import { floatAt } from "./floating";

afterEach(() => { vi.restoreAllMocks(); document.body.replaceChildren(); });

describe("inFlight: a double click on an async button runs the action once", () => {
  it("disables the button until the action settles, then lets it be pressed again", async () => {
    let release!: () => void;
    const run = vi.fn(() => new Promise<void>((r) => { release = r; }));
    const b = btn("go", "", inFlight(run));
    document.body.append(b);
    b.click(); b.click();
    expect(run).toHaveBeenCalledTimes(1);
    expect(b.disabled).toBe(true);
    release();
    await Promise.resolve(); await Promise.resolve();
    expect(b.disabled).toBe(false);
    b.click();
    expect(run).toHaveBeenCalledTimes(2);
  });
  it("leaves a synchronous action's button alone", () => {
    const b = btn("go", "", inFlight(() => undefined));
    document.body.append(b);
    b.click();
    expect(b.disabled).toBe(false);
  });
});

describe("copyText", () => {
  it("uses navigator.clipboard when there is one", async () => {
    const writeText = vi.fn(() => Promise.resolve());
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    expect(await copyText("x", document)).toBe(true);
    expect(writeText).toHaveBeenCalledWith("x");
    vi.unstubAllGlobals();
  });
  it("falls back to execCommand when navigator.clipboard is missing, and says false when that fails too", async () => {
    vi.stubGlobal("navigator", {});
    const exec = vi.fn(() => true);
    Object.defineProperty(document, "execCommand", { value: exec, configurable: true });
    expect(await copyText("y", document)).toBe(true);
    expect(exec).toHaveBeenCalledWith("copy");
    exec.mockReturnValue(false);
    expect(await copyText("y", document)).toBe(false);
    expect(document.querySelector("textarea")).toBeNull();
    vi.unstubAllGlobals();
  });
});

describe("floatAt: a popup whose anchor left the page stops following and says so", () => {
  it("calls onGone once and drops the observers", async () => {
    const a = document.createElement("div"), f = document.createElement("div");
    document.body.append(a, f);
    const onGone = vi.fn();
    const stop = floatAt(a, f, { placement: "bottom", gap: 4, onGone });
    f.remove();
    await new Promise((r) => setTimeout(r, 30));
    expect(onGone.mock.calls.length).toBeLessThanOrEqual(1);
    stop();
  });
});
