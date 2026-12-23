import { describe, expect, it } from "vitest";
import "../../setup-copy";

describe("真题 link failures (pending > 0)", () => {
  it("a done extraction with pending questions is a failure line, so the card offers 重试", async () => {
    const { examLine } = await import("./exam-model");
    const base = { state: "done" as const, items: 12, attached: 9, unattached: 0, pending: 0, unreadable: 0, incomplete: 0, unattached_items: [], detail: null };
    expect(examLine(base)!.failed).toBe(false);
    const bad = examLine({ ...base, pending: 2 })!;
    expect(bad.failed).toBe(true);
    expect(bad.text).toContain("2");
  });
});
