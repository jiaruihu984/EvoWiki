import { expect, it, vi } from "vitest";
import { DEFAULT_SETTINGS } from "../settings";
import { resolveProfilePath } from "./profile-path";
it("creates a background path directly in the account root and preserves its chosen language", async () => {
  const data = { settings: DEFAULT_SETTINGS, profileBases: {}, profilePaths: {} };
  const rename = vi.fn(); const save = vi.fn(() => Promise.resolve());
  const path = await resolveProfilePath(data, "zh", { exists: () => false, rename, save });
  expect(path).toBe("EvoWiki/我的背景.md");
  expect(await resolveProfilePath(data, "en", { exists: () => false, rename, save })).toBe(path);
  expect(save).toHaveBeenCalledOnce(); expect(rename).not.toHaveBeenCalled();
});
it("another account's background uses its independent root", async () => {
  const data = { settings: { ...DEFAULT_SETTINGS, userId: "bob", notesFolder: "EvoWiki (bob)" }, profileBases: {} };
  expect(await resolveProfilePath(data, "en", { exists: () => false, rename: vi.fn(), save: async () => {} })).toBe("EvoWiki (bob)/My background.md");
});
it("a changed notes folder moves the background note along under its name", async () => {
  const data = { settings: { ...DEFAULT_SETTINGS, notesFolder: "Learn" }, profileBases: {},
    profilePaths: { [JSON.stringify([DEFAULT_SETTINGS.serverUrl, DEFAULT_SETTINGS.userId])]: "EvoWiki/我的背景.md" } };
  const rename = vi.fn(() => Promise.resolve()); const save = vi.fn(() => Promise.resolve());
  const path = await resolveProfilePath(data, "en", { exists: (p) => p === "EvoWiki/我的背景.md", rename, save });
  expect(path).toBe("Learn/我的背景.md");
  expect(rename).toHaveBeenCalledWith("EvoWiki/我的背景.md", "Learn/我的背景.md");
  expect(save).toHaveBeenCalledOnce();
});
