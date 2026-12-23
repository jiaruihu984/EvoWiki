/** The plugin's command palette and the tabs only a command opens. */
import { type Command } from "obsidian";
import { ASSISTANT_COPY } from "../assistant/copy";
import { setupText } from "../setup-copy";
import { ewNotice } from "../ui/ew-notice";
import { COMMAND_COPY } from "../wiki/copy";
import { PROMPT_VIEW_TYPE, PromptView } from "../wiki/prompt-view";
import { type StartPage, START_PAGE_VIEW_TYPE, StartPageView } from "../wiki/start-page-view";
import { takeSettingsFocus } from "../wiki/wiring";
import type { PluginHost } from "./host";


export class CommandPalette {
  constructor(private readonly host: PluginHost) {}

  /**
   * The palette = app.js COMMANDS, in its order (Obsidian shows 「EvoWiki: <name>」). 恢复为完整页 is not a command: a
   * collapsed page offers it in the note itself (the end block's top line).
   */
  wikiCommands(): Command[] {
    return [
      { id: "initial-setup", name: setupText("title"), callback: () => { void this.host.settingsSide.openInitialSetup().catch((error: unknown) => ewNotice(error instanceof Error ? error.message : setupText("failed"))); } },
      { id: "open-starmap", name: COMMAND_COPY.starMap, callback: () => void this.host.viewOpeners.openStarMap() },
      { id: "open-engine", name: COMMAND_COPY.engine, callback: () => void this.host.settingsSide.openEngine("tab") },
      { id: "open-review", name: COMMAND_COPY.review, callback: () => void this.openReview() },
      { id: "new-goal", name: COMMAND_COPY.newGoal, callback: () => { void this.host.viewOpeners.openLearn("", true); } },
      { id: "open-assistant", name: ASSISTANT_COPY.commandOpen, callback: () => void this.host.viewOpeners.openAssistant() },
      { id: "recent-changes", name: COMMAND_COPY.recentChanges, callback: () => void this.host.settingsSide.openEngine("log") },
      { id: "open-settings", name: COMMAND_COPY.settings, callback: () => void this.host.settingsSide.openSettings(takeSettingsFocus()) },
    ];
  }

  /**
   * 今日复习: opens (or reveals) the wiki sidebar, keeping whichever wiki (real or demo) is open, on its 今天 tab
   * and starts the review in place when there are cards; else it focuses the 下一步 button.
   */
  async openReview(): Promise<void> {
    await this.host.viewOpeners.openWiki(this.host.wiki !== null && this.host.wikiDemo);
    const c = this.host.wikiHost.wikiController();
    c.setTab("today");
    // One read: init fills what is missing, refreshToday joins the re-read openWiki / setTab already started (or is skipped by its TTL).
    await c.init();
    await c.refreshToday();
    // Cards to do: the review starts in place. None: the cursor goes to the 下一步 button (continue learning), once the view has drawn it.
    c.startReview();
    if (!c.state.review.active) {
      const focus = (): void => {
        this.host.viewOpeners.wikiLeaf()?.view.containerEl
          .querySelector<HTMLElement>("[data-section=next] .ew-bigbtn")?.focus();
      };
      if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") window.requestAnimationFrame(focus);
      else focus();
    }
  }

  /** Prompt 设置: opens the editor of a step ("rules" = 讲解方式) in a main-area tab; an open one for the same step is focused instead. */
  async openPromptEditor(key: string): Promise<void> {
    const ws = this.host.app.workspace;
    const same = ws.getLeavesOfType(PROMPT_VIEW_TYPE).find((l) => {
      const v = l.view;
      return v instanceof PromptView ? v.stepKey === key : (l.getViewState().state as { key?: unknown } | undefined)?.key === key;
    });
    if (same) { await ws.revealLeaf(same); return; }
    const leaf = ws.getLeaf("tab");
    await leaf.setViewState({ type: PROMPT_VIEW_TYPE, state: { key }, active: true });
    await ws.revealLeaf(leaf);
  }

  /** A page not written yet: its 开始生成 tab (a new tab; an open one for the same page is focused instead). */
  async openStartPage(p: StartPage): Promise<void> {
    const ws = this.host.app.workspace;
    const same = ws.getLeavesOfType(START_PAGE_VIEW_TYPE).find((l) => l.view instanceof StartPageView && l.view.pageId === p.pageId && l.view.rowKey === p.key);
    if (same) { ws.setActiveLeaf(same, { focus: true }); await ws.revealLeaf(same); return; }
    const leaf = ws.getLeaf("tab");
    await leaf.setViewState({ type: START_PAGE_VIEW_TYPE, state: { ...p }, active: true });
    await ws.revealLeaf(leaf);
  }

  /** onload: the command palette. */
  registerCommands(): void {
    // The command palette = app.js COMMANDS, in its order. Ids kept where they existed, so hotkeys survive.
    for (const c of this.wikiCommands()) this.host.addCommand(c);
  }
}
