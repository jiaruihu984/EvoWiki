import type { UsageClient } from "./wiki/usage";
/** The account gate delegates to one setup flow; no separate budget modal. */
/** True when the budget is confirmed afterwards; false when the setup was closed unfinished. */
export async function prepareBudget(client: Pick<UsageClient, "settings">, setup: (required: boolean) => Promise<boolean>, signal?: AbortSignal, reopen = false): Promise<boolean> {
  signal?.throwIfAborted();
  const settings = await client.settings();
  signal?.throwIfAborted();
  if (settings.budget_confirmed && !reopen) return true;
  const done = await setup(!settings.budget_confirmed);
  signal?.throwIfAborted();
  return done || settings.budget_confirmed;
}
