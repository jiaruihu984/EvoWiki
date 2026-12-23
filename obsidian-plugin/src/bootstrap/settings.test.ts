import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/errors";
import { MemoryFilesClient } from "../wiki/memory-files";
import type { MemoryVaultSync } from "../wiki/memory-sync";
import { requestUrl } from "obsidian";
import type { ModelPort } from "../assistant/client";
import type { ModelsOut } from "../generated/assistant";
import { renderModelSection } from "../model-section";
import { broadcastModelsRefreshed, onModelsRefreshed } from "./shared";
import { SettingsSide } from "./settings";
import type { PluginHost } from "./host";
import { SETTINGS_VIEW_TYPE } from "../settings-view";

afterEach(() => {
  document.body.replaceChildren();
  vi.restoreAllMocks();
});

function deferred<T>(): { promise: Promise<T>; resolve(value: T): void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => { resolve = r; });
  return { promise, resolve };
}

function sampleCatalog(): ModelsOut {
  const visionModel = {
    id: "openai/gpt-5.2",
    name: "gpt-5.2",
    label: "gpt-5.2",
    provider: "openai",
    provider_name: "OpenAI",
    vision: true,
    supports_vision: true,
    priced: true,
    configured: true,
    available: true,
    reason: "",
    disabled_reason: null,
    levels: [{ reasoning: "low", name: "Low" }],
    reasoning_levels: ["low"],
  };
  return {
    current: visionModel.id,
    reasoning: "low",
    areas: [
      { area: "assistant", current: visionModel.id, reasoning: "low" },
      { area: "planner", current: visionModel.id, reasoning: "low" },
      { area: "page", current: visionModel.id, reasoning: "low" },
      { area: "vision", current: null, reasoning: null },
      { area: "background", current: visionModel.id, reasoning: "low" },
      { area: "rsi", current: visionModel.id, reasoning: "low" },
    ],
    models: [visionModel],
    by_provider: { openai: [visionModel] },
  };
}

function makeHostWithSettingsLeaf(containerEl: HTMLElement): { host: PluginHost; leaf: { view: { containerEl: HTMLElement }; setViewState: ReturnType<typeof vi.fn> } } {
  const leaf = {
    view: { containerEl },
    setViewState: vi.fn().mockResolvedValue(undefined),
  };
  const host = {
    app: {
      workspace: {
        getLeavesOfType: vi.fn((type: string) => (type === SETTINGS_VIEW_TYPE ? [leaf] : [])),
        getLeaf: vi.fn(() => leaf),
        revealLeaf: vi.fn().mockResolvedValue(undefined),
      },
    },
  } as unknown as PluginHost;
  return { host, leaf };
}

it("ignores an old memory 404 before attempting migration with a new identity", async () => {
  const host = { folderReady: Promise.resolve(), data: { settings: { serverUrl: "test", userId: "A" } } } as unknown as PluginHost;
  const side = new SettingsSide(host);
  const migrate = vi.spyOn(MemoryFilesClient.prototype, "executeMigration").mockRejectedValue(new Error("unexpected migration"));
  side.memorySync = {
    reset: vi.fn(),
    pullFile: () => {
      side.dispose();
      host.data.settings.userId = "B";
      return Promise.reject(new ApiError(404, "missing"));
    },
  } as unknown as MemoryVaultSync;
  await side.openMemoryFile("MEMORY");
  expect(migrate).not.toHaveBeenCalled();
});

describe("SettingsSide.openSettings model focus", () => {
  it("waits for async listModels() rendering before scrolling and focusing [data-area='vision']", async () => {
    const container = document.createElement("div");
    const section = document.createElement("section");
    container.append(section);
    document.body.append(container);

    const pending = deferred<ModelsOut>();
    const client: ModelPort = {
      listModels: vi.fn(() => pending.promise),
      pickModel: vi.fn(() => pending.promise),
    };
    const handle = renderModelSection(section, { client, configured: () => true });

    // Before listModels() resolves, [data-model-settings] is mounted, but [data-area="vision"] is not yet in DOM.
    expect(container.querySelector("[data-model-settings]")).not.toBeNull();
    expect(container.querySelector('[data-area="vision"]')).toBeNull();

    const scrollSpy = vi.fn();
    Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
      configurable: true,
      writable: true,
      value: scrollSpy,
    });

    const { host } = makeHostWithSettingsLeaf(container);
    const side = new SettingsSide(host);

    await side.openSettings("vision-model");
    // Still waiting for async listModels() — outer section must not steal focus prematurely.
    expect(scrollSpy).not.toHaveBeenCalled();

    // Now listModels() resolves asynchronously and mounts all 6 model area controls.
    pending.resolve(sampleCatalog());
    await handle.settled();

    const visionControl = container.querySelector<HTMLElement>('[data-area="vision"]');
    expect(visionControl).not.toBeNull();
    await vi.waitFor(() => {
      expect(scrollSpy).toHaveBeenCalledWith({ block: "center" });
      expect(document.activeElement).toBe(visionControl);
    });

    handle.dispose();
  });

  it("scrolls and focuses [data-area='page'] immediately when model rows are already rendered", async () => {
    const container = document.createElement("div");
    const section = document.createElement("section");
    container.append(section);
    document.body.append(container);

    const client: ModelPort = {
      listModels: vi.fn(() => Promise.resolve(sampleCatalog())),
      pickModel: vi.fn(() => Promise.resolve(sampleCatalog())),
    };
    const handle = renderModelSection(section, { client, configured: () => true });
    await handle.settled();

    const pageControl = container.querySelector<HTMLElement>('[data-area="page"]')!;
    const scrollSpy = vi.fn();
    pageControl.scrollIntoView = scrollSpy;

    const { host } = makeHostWithSettingsLeaf(container);
    const side = new SettingsSide(host);
    await side.openSettings("page-model");

    expect(scrollSpy).toHaveBeenCalledWith({ block: "center" });
    expect(document.activeElement).toBe(pageControl);

    handle.dispose();
  });
});

describe("SettingsSide probe refresh, broadcast, and health capabilities", () => {
  it("providerClient().refreshModels(true) sends POST /assistant/models/refresh?probe=true", async () => {
    const reqSpy = vi.mocked(requestUrl).mockResolvedValueOnce({
      status: 200,
      text: JSON.stringify(sampleCatalog()),
      headers: {},
      arrayBuffer: new ArrayBuffer(0),
      json: sampleCatalog(),
    });
    const host = {
      fixture: null,
      data: { settings: { serverUrl: "http://127.0.0.1:8002", userId: "me", allowSelectionContext: true, notesFolder: "EvoWiki" } },
    } as unknown as PluginHost;
    const side = new SettingsSide(host);
    const port = side.providerClient()!;
    const out = await port.refreshModels();
    expect(out.current).toBe("openai/gpt-5.2");
    expect(reqSpy).toHaveBeenCalledWith(expect.objectContaining({
      method: "POST",
      url: "http://127.0.0.1:8002/assistant/models/refresh",
    }));
  });

  it("broadcastModelsRefreshed notifies subscribed listeners until unsubscribed", () => {
    const got: ModelsOut[] = [];
    const off = onModelsRefreshed((out) => got.push(out));
    const catalog = sampleCatalog();
    broadcastModelsRefreshed(catalog);
    expect(got).toEqual([catalog]);
    off();
    broadcastModelsRefreshed(catalog);
    expect(got).toEqual([catalog]);
  });
});
