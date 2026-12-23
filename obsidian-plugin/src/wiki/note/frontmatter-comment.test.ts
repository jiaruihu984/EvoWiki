import { describe, expect, it } from "vitest";
import { entryList } from "./frontmatter";

describe("entryList", () => {
  it("keeps a ` #` inside a quoted flow item and still drops a trailing comment", () => {
    expect(entryList({ key: "k", lines: ['k: ["a #b", "c"]'] })).toEqual(["a #b", "c"]);
    expect(entryList({ key: "k", lines: ["k: [a, b] # note"] })).toEqual(["a", "b"]);
    expect(entryList({ key: "k", lines: ["k: ['x # y']"] })).toEqual(["x # y"]);
  });
});
