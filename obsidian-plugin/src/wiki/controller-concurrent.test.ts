import { describe, expect, it, vi } from "vitest";
import { firstPage, setup, until } from "./controller-test-kit";
import type { WriteEvent } from "./schema";
import { stageText, writingText } from "./learn/page-progress";

describe("per-page writes (writingPages)", () => {
  it("a page's write holds that page, not reading another page", async () => {
    const { c } = setup({ delayMs: 15 });
    await firstPage(c);
    const p = c.organize();
    await until(() => c.state.writingPages.has("p1"));
    // the derived busy still holds every other kind of write
    expect(c.state.busy?.what).toBe("organize");
    const core = (c as unknown as { core: { pageToken: number } }).core;
    const token = core.pageToken;
    await c.openWikiPage("p2");
    expect(core.pageToken).toBeGreaterThan(token);       // the open went through (it used to do nothing while a write ran)
    await p;
    expect(c.state.writingPages.size).toBe(0);
    expect(c.state.busy).toBeNull();
  });

  it("the same page cannot be written twice at once, another page can queue", async () => {
    const { api, c } = setup({ delayMs: 15 });
    await firstPage(c);
    const p = c.organize();
    await until(() => c.state.writingPages.has("p1"));
    const n = api.calls.length;
    await c.organize();                                       // same page: nothing sent
    expect(api.calls.length).toBe(n);
    await p;
  });
});

describe("a write keeps going while another page is open", () => {
  it("its progress and its note's per-section sync go on after the user opens another page mid-write", async () => {
    const s = setup();
    await firstPage(s.c);
    const progress: { pageId: string; done: number; of: number; ended: boolean }[] = [];
    s.c.onWriteProgress((p) => progress.push(p));
    const orig = s.api.organize.bind(s.api);
    s.api.organize = (id, on, o) => orig(id, (e) => {
      if (e.event === "outline") void s.c.openWikiPage("p2");   // the user opens another page before the outline lands
      on(e);
    }, o);
    const before = s.sync.streamed.length;
    await s.c.organize();
    const shown = s.c.state.page;
    expect(shown.kind === "open" ? shown.page.page_id : shown.kind === "none" ? null : shown.pageId).toBe("p2");
    const mine = progress.filter((p) => p.pageId === "p1" && !p.ended);
    const last = mine[mine.length - 1]!;
    expect(last.of).toBeGreaterThan(0);
    expect(last.done).toBe(last.of);
    // p1's note kept getting its sections while p2 was open
    expect(s.sync.streamed.slice(before).some((r) => r.pageId === "p1")).toBe(true);
  });
});

describe("what a write says it is doing", () => {
  it("says 正在生成 until the stream names a stage, never a frozen 0%", () => {
    expect(writingText(0, undefined)).toBe("正在生成");
    expect(writingText(0, { stage: "outline" })).toBe("正在规划大纲");
    expect(writingText(40, { stage: "section_delta" })).toBe("正在撰写正文 40%");
    expect(stageText("visual")).toBe("正在绘制插图");
    expect(stageText("retrying", 3)).toBe("上游繁忙，第 3 次重试");
    expect(stageText("slow_warning")).toContain("仍在等待");
  });
});

describe("stream stage frames (contract C7)", () => {
  it("reach the page card as the write's stage and attempt; the planning frame says 规划大纲 first", async () => {
    const { api, c } = setup();
    await firstPage(c);
    const seen: { stage?: string | null; attempt?: number | null; ended: boolean }[] = [];
    c.onWriteProgress((p) => seen.push({ stage: p.stage, attempt: p.attempt, ended: p.ended }));
    vi.spyOn(api, "organize").mockImplementation(((_id: string, on: (e: WriteEvent) => void) => {
      on({ event: "stage", data: { stage: "retrying", attempt: 2 } });
      on({ event: "stage", data: { stage: "visual" } });
      on({ event: "done", data: { llm_calls: 1 } as never });
      return Promise.resolve();
    }) as never);
    await c.organize();
    expect(seen.filter((x) => !x.ended).map((x) => [x.stage, x.attempt])).toContainEqual(["retrying", 2]);
    expect(seen.filter((x) => !x.ended).map((x) => x.stage)).toContain("visual");
    expect(seen[seen.length - 1]).toMatchObject({ ended: true, stage: null });
  });
});
