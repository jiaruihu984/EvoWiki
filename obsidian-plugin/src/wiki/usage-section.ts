/**
 * 设置 → 用量 (app.js renderSettings): 「今日花费 $x · 本月 $y」, one `.ew-muted` line per purpose group that spent
 * something (「页面：今日 $… · 本月 $…」), then `.ew-srow`s: 每日费用上限（美元） / 每月费用上限（美元） (text inputs; empty = no
 * limit). Appended to the section the caller made. Two reads on open; one PATCH per
 * change, carrying only the changed field; changes queue in order (the other field stays editable); never retried. Saved → notice 已保存。; a
 * failed read or save → a `.ew-muted` line in the section (with 重新读取 for a read) and a notice.
 */
import { btn, el } from "../ui/ew";
import { ewNotice } from "../ui/ew-notice";
import { setStatus, settingRow, statusLine, textInput } from "../ui/settings-rows";
import { ApiError, OfflineError } from "../api/errors";
import { USAGE_COPY, WIKI_COPY } from "./copy";
import { errorText } from "./format";
import { formatUsd, GROUP_LABEL, parseLimit, type UsageClient } from "./usage";
import { PURPOSE_GROUPS, type UsageOut, type UsageSettingsIn, type UsageSettingsOut } from "../generated/service";

/** How long the read may take before 加载中 shows. */
const LOADING_DELAY_MS = 150;

interface UsageSectionDeps { client: UsageClient; configured: () => boolean; confirmed?: () => void; deferConfirmation?: boolean }
type LimitField = "daily_limit_usd" | "monthly_limit_usd";

const limitText = (v: number | null): string => (v === null ? "" : String(v));

export function renderUsageSection(sec: HTMLElement, deps: UsageSectionDeps): { dispose(): void; settled(): Promise<void> } {
  let alive = true;
  let pendingSave: Promise<void> = Promise.resolve();
  let saveError: Error | null = null;
  const body = el("div");
  sec.append(body);
  let invalid = (): boolean => false;
  const handle = { dispose(): void { alive = false; }, async settled(): Promise<void> {
    await pendingSave; if (saveError) throw saveError; if (invalid()) throw new Error(USAGE_COPY.invalidLimit);
  } };
  if (!deps.configured()) {
    body.append(el("div", "muted", () => (USAGE_COPY.needsSettings)));
    return handle;
  }
  const { client } = deps;
  const startIdentity = typeof client.identity === "function" ? client.identity() : null;
  const boundClient = typeof client.bound === "function" ? client.bound() : client;
  const active = (): boolean => {
    if (!alive) return false;
    if (!startIdentity || typeof client.identity !== "function") return true;
    const now = client.identity();
    return now.baseUrl === startIdentity.baseUrl && now.userId === startIdentity.userId;
  };

  const readFailed = (target: HTMLElement, e: unknown, again: () => void): void => {
    const r = el("div", "row");
    r.append(el("span", "muted", () => (e instanceof OfflineError ? WIKI_COPY.offline : USAGE_COPY.readFailed)), btn(() => (USAGE_COPY.reread), "link", again));
    target.replaceChildren(r);
  };

  const drawSummary = (target: HTMLElement, u: UsageOut): void => {
    const unpriced = Object.values(u.month.by_group).reduce((count, group) => count + group.unpriced_calls, 0);
    const groups = PURPOSE_GROUPS.filter((g) => (u.today.by_group[g]?.cost_usd ?? 0) > 0 || (u.month.by_group[g]?.cost_usd ?? 0) > 0);
    target.replaceChildren(
      el("div", "", () => (USAGE_COPY.totals(formatUsd(u.today.total_usd), formatUsd(u.month.total_usd)))),
      ...(unpriced > 0 ? [el("div", "muted", () => (USAGE_COPY.unpriced(unpriced)))] : []),
      ...(groups.length === 0 && unpriced === 0 ? [el("div", "muted", () => (USAGE_COPY.noSpend))] : groups.map((g) => el("div", "muted", () => (USAGE_COPY.groupLine(GROUP_LABEL[g], formatUsd(u.today.by_group[g]?.cost_usd ?? 0), formatUsd(u.month.by_group[g]?.cost_usd ?? 0)))))),
    );
  };

  const drawForm = (u: UsageOut, first: UsageSettingsOut): void => {
    let settings = first;
    let inFlight = 0;
    const summary = el("div");
    const rows = el("div");
    const status = statusLine();
    const inputs = {} as Record<LimitField, HTMLInputElement>;
    const lines = {} as Record<LimitField, HTMLElement>;
    const fieldSeq: Record<LimitField, number> = { daily_limit_usd: 0, monthly_limit_usd: 0 };
    for (const [f, name] of [["daily_limit_usd", () => USAGE_COPY.daily], ["monthly_limit_usd", () => USAGE_COPY.monthly]] as const) {
      const i = textInput("", name);
      i.inputMode = "decimal";
      i.dataset.limit = f;
      lines[f] = settingRow(rows, name, null, i).left.appendChild(statusLine());
      inputs[f] = i;
    }
    const confirm = btn(() => (USAGE_COPY.confirmBudget), "primary", () => save({ confirm_budget: true }, null));
    invalid = () => Object.values(inputs).some((input) => parseLimit(input.value) === undefined);
    const fill = (s: UsageSettingsOut): void => {
      for (const f of ["daily_limit_usd", "monthly_limit_usd"] as const) {
        inputs[f].value = limitText(s[f]);
        inputs[f].removeAttribute("aria-invalid");
      }
      confirm.hidden = deps.deferConfirmation === true || s.budget_confirmed;
    };

    const refreshUsage = (): void => {
      if (!active()) return;
      boundClient.usage().then((v) => { if (active()) drawSummary(summary, v); },
        (e: unknown) => { if (active()) readFailed(summary, e, refreshUsage); });
    };

    /** One PATCH, queued after any in flight; on failure the reason and the field's saved value again, no retry. */
    const save = (patch: UsageSettingsIn, field: LimitField | null): void => {
      if (!active()) return;
      saveError = null;
      inFlight++;
      confirm.disabled = true;
      setStatus(status, USAGE_COPY.saving);
      const submitted = field ? { text: inputs[field].value, seq: ++fieldSeq[field] } : null;
      const fieldUntouched = (): boolean =>
        submitted !== null && field !== null && fieldSeq[field] === submitted.seq && inputs[field].value === submitted.text;
      pendingSave = pendingSave.then(() => (active() ? boundClient.patch(patch) : null)).then((s) => {
        if (s === null) return;
        settings = s;
        saveError = null;
        if (!active()) return;
        if (fieldUntouched()) { inputs[field!].value = limitText(s[field!]); inputs[field!].removeAttribute("aria-invalid"); }
        confirm.hidden = deps.deferConfirmation === true || s.budget_confirmed;
        ewNotice(USAGE_COPY.saved);
        refreshUsage();
        if (patch.confirm_budget && s.budget_confirmed) deps.confirmed?.();
      }, (e: unknown) => {
        saveError = e instanceof Error ? e : new Error(String(e));
        if (!active()) return;
        if (fieldUntouched()) inputs[field!].value = limitText(settings[field!]);
        const text = e instanceof ApiError ? e.detail : errorText(e);
        setStatus(status, text);
        ewNotice(text);
      }).finally(() => {
        if (--inFlight > 0 || !active()) return;
        confirm.disabled = false;
        if (saveError === null) setStatus(status, "");
      });
    };

    for (const f of ["daily_limit_usd", "monthly_limit_usd"] as const) {
      const input = inputs[f];
      input.addEventListener("input", () => { fieldSeq[f]++; });
      input.addEventListener("change", () => {
        const v = parseLimit(input.value);
        if (v === undefined) {
          input.setAttribute("aria-invalid", "true");
          setStatus(lines[f], USAGE_COPY.invalidLimit);
          ewNotice(USAGE_COPY.invalidLimit);
          return;
        }
        input.removeAttribute("aria-invalid");
        setStatus(lines[f], "");
        save(f === "daily_limit_usd" ? { daily_limit_usd: v } : { monthly_limit_usd: v }, f);
      });
    }

    fill(settings);
    drawSummary(summary, u);
    body.replaceChildren(summary, el("p", "", () => (USAGE_COPY.billingNotice)), rows, ...(deps.deferConfirmation ? [] : [confirm]), status);
  };

  const load = (): void => {
    if (!active()) return;
    // 加载中 only for a slow read: shown at once, it made the section jump on every 设置 open (the read is usually quick)
    const slow = window.setTimeout(() => { if (active()) body.replaceChildren(el("div", "muted", () => (USAGE_COPY.loading))); }, LOADING_DELAY_MS);
    Promise.all([boundClient.usage(), boundClient.settings()]).then(([u, s]) => { window.clearTimeout(slow); if (active()) drawForm(u, s); },
      (e: unknown) => { window.clearTimeout(slow); if (active()) readFailed(body, e, load); });
  };
  load();
  return handle;
}
