import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearEwNotices } from "../test/ew-notices";
import type { ModelsOut } from "./generated/assistant";
import { setUiLanguage } from "./i18n";
import { renderProviderKeys } from "./provider-keys";
import type { ProviderKeyIn, ProviderKeyOut, ProviderKeyPort } from "./setup-service";

const EMPTY_CATALOG: ModelsOut = { models: [], by_provider: {}, current: null, reasoning: null, areas: [] };

let box: HTMLElement;
beforeEach(() => {
  setUiLanguage("zh");
  box = document.createElement("div");
  document.body.append(box);
  clearEwNotices();
});
afterEach(() => {
  box.remove();
  setUiLanguage("zh");
});

describe("incomplete providers in renderProviderKeys", () => {
  it("renders status='incomplete' providers with badge, missing-fields hint, and working edit & delete actions", async () => {
    let providers: ProviderKeyOut[] = [
      {
        id: "openai_compatible",
        provider_name: "OpenAI 兼容接口",
        configured: false,
        key_tail: "sk-...9999",
        status: "incomplete",
        status_detail: "missing_required_fields",
        base_url: null,
        model: null,
      },
      {
        id: "openai",
        provider_name: "OpenAI",
        configured: false,
        key_tail: null,
        status: "unchecked",
      },
    ];
    const sent: ProviderKeyIn[] = [];
    const onModels = vi.fn();
    const refreshModels = vi.fn(() => Promise.resolve(EMPTY_CATALOG));
    const port: ProviderKeyPort = {
      listProviders: vi.fn(() => Promise.resolve({ providers })),
      saveProvider: vi.fn((body: ProviderKeyIn) => {
        sent.push(body);
        if (body.remove) {
          providers = providers.map((p) => (p.id === body.provider
            ? { ...p, configured: false, key_tail: null, status: "unchecked" as const, base_url: null, model: null }
            : p));
        } else {
          providers = providers.map((p) => (p.id === body.provider
            ? {
                ...p,
                configured: true,
                key_tail: p.key_tail ?? "sk-...1111",
                status: "unchecked" as const,
                status_detail: null,
                base_url: body.base_url ?? p.base_url ?? null,
                model: body.model ?? p.model ?? null,
              }
            : p));
        }
        return Promise.resolve({ providers });
      }),
      refreshModels,
    };

    const handle = renderProviderKeys(box, { port, catalog: () => EMPTY_CATALOG, onModels });
    await handle.settled();

    // Only the incomplete provider is shown (the plain unconfigured OpenAI provider stays hidden in Add dialog).
    const rows = [...box.querySelectorAll<HTMLElement>(".ew-pkey")];
    expect(rows.map((r) => r.dataset.provider)).toEqual(["openai_compatible"]);
    const row = rows[0]!;
    expect(row.querySelector(".ew-pstate")?.textContent).toBe("配置未完成");
    expect(row.querySelector('[data-role="provider-missing"]')?.textContent).toBe("缺少：接口地址、默认模型");

    // Edit action opens dialog, validates missing endpoint/model, and saves completion while keeping existing key.
    row.querySelector<HTMLButtonElement>('[data-action="edit-provider"]')!.click();
    const dlg = box.querySelector<HTMLElement>(".ew-pdialog")!;
    expect(dlg).not.toBeNull();
    const saveBtn = dlg.querySelector<HTMLButtonElement>('[data-action="save-provider"]')!;
    saveBtn.click();
    expect(sent).toEqual([]);
    expect(dlg.textContent).toContain("接口地址和默认模型");

    (dlg.querySelector("[data-field=base-url]") as HTMLInputElement).value = "https://proxy.example/v1";
    (dlg.querySelector("[data-field=model]") as HTMLInputElement).value = "qwen-max";
    saveBtn.click();
    await handle.settled();
    expect(sent).toEqual([{ provider: "openai_compatible", base_url: "https://proxy.example/v1", model: "qwen-max" }]);
    expect(refreshModels).toHaveBeenCalledTimes(1);
    expect(onModels).toHaveBeenCalledWith(EMPTY_CATALOG);
    expect(box.querySelector('[data-role="provider-missing"]')).toBeNull();

    // Delete action also works cleanly (two-click confirm).
    const freshRow = box.querySelector<HTMLElement>('.ew-pkey[data-provider="openai_compatible"]')!;
    freshRow.querySelector<HTMLButtonElement>('[data-action="remove-provider"]')!.click();
    expect(sent).toHaveLength(1);
    box.querySelector<HTMLButtonElement>('[data-action="remove-provider"]')!.click();
    await handle.settled();
    expect(sent[1]).toEqual({ provider: "openai_compatible", remove: true });
    expect(box.querySelectorAll(".ew-pkey")).toHaveLength(0);
    handle.dispose();
  });

  it("allows deleting an incomplete provider directly without editing first (and localizes in English)", async () => {
    setUiLanguage("en");
    let providers: ProviderKeyOut[] = [
      {
        id: "openai_compatible",
        provider_name: "OpenAI-compatible",
        configured: false,
        key_tail: null,
        status: "incomplete",
        status_detail: "missing_required_fields",
        base_url: "https://proxy.example/v1",
        model: null,
      },
    ];
    const sent: ProviderKeyIn[] = [];
    const port: ProviderKeyPort = {
      listProviders: vi.fn(() => Promise.resolve({ providers })),
      saveProvider: vi.fn((body: ProviderKeyIn) => {
        sent.push(body);
        providers = [];
        return Promise.resolve({ providers });
      }),
      refreshModels: vi.fn(() => Promise.resolve(EMPTY_CATALOG)),
    };

    const handle = renderProviderKeys(box, { port, catalog: () => EMPTY_CATALOG, onModels: vi.fn() });
    await handle.settled();

    const row = box.querySelector<HTMLElement>('.ew-pkey[data-provider="openai_compatible"]')!;
    expect(row.querySelector(".ew-pstate")?.textContent).toBe("Incomplete setup");
    expect(row.querySelector('[data-role="provider-missing"]')?.textContent).toBe("Missing: API key, Default model");

    row.querySelector<HTMLButtonElement>('[data-action="remove-provider"]')!.click();
    box.querySelector<HTMLButtonElement>('[data-action="remove-provider"]')!.click();
    await handle.settled();
    expect(sent).toEqual([{ provider: "openai_compatible", remove: true }]);
    expect(box.querySelectorAll(".ew-pkey")).toHaveLength(0);
    handle.dispose();
  });
});
