import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

// Obsidian's community directory reads manifest.json and versions.json at the repository root; the build and the
// installer use obsidian-plugin/manifest.json. The two manifests must be the same file, or the directory lists a
// version the release does not ship.
const read = (path: string): Record<string, unknown> => JSON.parse(readFileSync(path, "utf8")) as Record<string, unknown>;

describe("community directory files", () => {
  const plugin = read(join(process.cwd(), "manifest.json"));
  it("the root manifest is the plugin manifest", () => {
    expect(read(join(process.cwd(), "..", "manifest.json"))).toEqual(plugin);
  });
  it("versions.json maps the current version to its minimum Obsidian version", () => {
    expect(read(join(process.cwd(), "..", "versions.json"))[plugin.version as string]).toBe(plugin.minAppVersion);
  });
});
