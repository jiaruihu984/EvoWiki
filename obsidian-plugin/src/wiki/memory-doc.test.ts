import { describe, expect, it } from "vitest";
import {
  AUTO_END,
  AUTO_START,
  PINNED_END,
  PINNED_START,
  readMemorySetupFields,
  renderCanonicalMemoryDoc,
  writeMemorySetupFields,
  editPinned,
  pinnedEntries,
} from "./memory-doc";

describe("memory-doc (MEMORY.md onboarding helpers)", () => {
  it("writes onboarding fields inside user_pinned while preserving custom pinned sections and auto_dreamed", () => {
    const existing = renderCanonicalMemoryDoc(
      "全局记忆",
      "## 个人备注\n- 保留这条自定义笔记\n\n## 我是谁\n- 旧身份",
      "- AutoDream 总结的知识点",
    );
    expect(readMemorySetupFields(existing)).toEqual({ who: "旧身份", want: "", how: "" });

    const next = writeMemorySetupFields(
      existing,
      { who: "后端工程师", want: "概率论\n统计学", how: "先给直观例子再推公式" },
      "zh",
    );
    expect(next).toContain(PINNED_START);
    expect(next).toContain(PINNED_END);
    expect(next).toContain(AUTO_START);
    expect(next).toContain("- AutoDream 总结的知识点");
    expect(next).toContain(AUTO_END);
    expect(next).toContain("## 个人备注\n- 保留这条自定义笔记");
    expect(readMemorySetupFields(next)).toEqual({
      who: "后端工程师",
      want: "概率论\n统计学",
      how: "先给直观例子再推公式",
    });
  });

  it("creates a canonical MEMORY.md document with English headings when starting from null", () => {
    const doc = writeMemorySetupFields(null, { who: "Physics student", want: "Quantum mechanics", how: "Visual intuition first" }, "en");
    expect(doc).toContain("# Memory");
    expect(doc).toContain("## About me\n- Physics student");
    expect(doc).toContain("## What I want to learn\n- Quantum mechanics");
    expect(doc).toContain("## How I learn best\n- Visual intuition first");
    expect(doc).toContain(AUTO_START);
    expect(readMemorySetupFields(doc)).toEqual({
      who: "Physics student",
      want: "Quantum mechanics",
      how: "Visual intuition first",
    });
  });
});

describe("memory-doc: one entry of the user_pinned region", () => {
  const doc = "# 全局记忆\n\n<!-- user_pinned:start -->\n## 我是谁\n- 护士 <!-- sid:s1 -->\n\n- 先举例\n  再讲定义\n1. 早上学\n一段话\n<!-- user_pinned:end -->\n\n<!-- auto_dreamed:start -->\n- 自动整理的\n<!-- auto_dreamed:end -->\n";

  it("lists his entries without markers, headings, sources or the automatic part", () => {
    expect(pinnedEntries(doc).map((e) => e.text)).toEqual(["护士", "先举例 再讲定义", "早上学", "一段话"]);
    expect(pinnedEntries("# 没有分区\n- x\n")).toEqual([]);
  });

  it("changes only the entry: its bullet and source stay, and a marker cannot be typed in", () => {
    const [nurse, , , para] = pinnedEntries(doc);
    expect(editPinned(doc, { kind: "change", entry: nurse!, text: "医生\n<!-- user_pinned:end -->" }))
      .toBe(doc.replace("- 护士 <!--", "- 医生 user_pinned:end <!--"));
    expect(editPinned(doc, { kind: "add", text: "新的" })).toBe(doc.replace("一段话\n", "一段话\n- 新的\n"));
    expect(editPinned(doc, { kind: "delete", entry: para! })).toBe(doc.replace("一段话\n", ""));
  });

  it("a deleted entry goes back where it was; one that is gone is not guessed", () => {
    const entry = pinnedEntries(doc)[1]!;
    const without = editPinned(doc, { kind: "delete", entry })!;
    expect(without).toBe(doc.replace("- 先举例\n  再讲定义\n", ""));
    expect(editPinned(without, { kind: "restore", entry })).toBe(doc);
    expect(editPinned(without, { kind: "delete", entry })).toBeNull();
  });

  it("adds to an empty region and to a document without one, keeping the rest", () => {
    const empty = "# M\n\n<!-- user_pinned:start -->\n<!-- user_pinned:end -->\n";
    const once = editPinned(empty, { kind: "add", text: "a" })!;
    expect(once).toBe("# M\n\n<!-- user_pinned:start -->\n- a\n<!-- user_pinned:end -->\n");
    expect(editPinned(editPinned(once, { kind: "delete", entry: pinnedEntries(once)[0]! })!, { kind: "add", text: "a" })).toBe(once);
    const bare = editPinned("# M\n他写的\n", { kind: "add", text: "a" })!;
    expect(pinnedEntries(bare).map((e) => e.text)).toEqual(["a"]);
    expect(bare).toContain("他写的\n");
  });
});
