/**
 * What the plugin's parts (this folder) may touch on the plugin: the state they share, Obsidian's registration API, and
 * each other, plus the plugin's SettingsHost face (the 设置 views are given the plugin). A part's own state is private to it.
 */
import type EvoWikiPlugin from "../main";
import type { SettingsHost } from "../settings-view";

export type PluginHost = SettingsHost & Pick<EvoWikiPlugin,
  "account" | "addCommand" | "addRibbonIcon" | "addSettingTab" | "app" | "assets" | "assistant" | "checkHub" |
  "client" | "commandPalette" | "conn" | "data" | "draftDecisions" | "editWatch" | "fixture" | "folderReady" |
  "lastActivePath" | "leaveTimers" | "manifest" | "noteActivation" | "noteBlocks" | "pendingFollow" | "register" |
  "registerDomEvent" | "registerEditorExtension" | "registerEvent" | "registerInterval" |
  "registerMarkdownCodeBlockProcessor" | "registerMarkdownPostProcessor" | "registerView" | "saveData" |
  "settingsSide" | "updateSettings" | "viewOpeners" | "wiki" | "wikiDemo" | "wikiHost" | "workspaceEvents" |
  "writesRelay">;
