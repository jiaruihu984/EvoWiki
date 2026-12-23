import { i18n, tr } from "./i18n";
import type { ProviderStatus } from "./local-setup";
const messages = {
  modelKeyRejected: ["厂商拒绝了此 API 密钥。请检查密钥和访问权限后重试。", "The provider rejected the API key. Check the key and its permissions, then retry."],
  modelServiceUnreachable: ["无法连接模型服务。请检查网络或代理设置后重试。", "Could not reach the model service. Check your network or proxy settings, then retry."],
  modelListUnsupported: ["此接口不支持获取模型列表。请检查接口地址，或选择已有模型。", "This endpoint does not support listing models. Check the endpoint or select a known model."],
  modelListInvalid: ["服务未返回可用的对话模型列表。请检查接口地址后重试。", "The service returned no usable chat model list. Check the endpoint and retry."],
  modelListFailed: ["无法获取模型列表，请重试。", "Could not load the model list. Try again."],
  invalidProvider: ["请选择有效的厂商。", "Select a valid provider."],
  chooseFolder: ["选择文件夹", "Choose folder"], invalidFolder: ["请选择当前 Obsidian 库内的目录。", "Choose a folder inside the current Obsidian vault."],
  helperRunning: ["本机配置仍在运行，请稍后重试。", "Native setup is still running. Try again shortly."], helperTimeout: ["等待配置助手超时，暂时无法确认保存结果。请稍后重试。", "The setup helper timed out. The save could not be confirmed. Try again shortly."],
  toolDisabled: ["此实例尚未允许生成工具。", "Generated tools are disabled on this instance."], patchDisabled: ["此实例尚未允许修改代码。", "Code changes are disabled on this instance."],
  invalidConfiguration: ["现有配置读不出来。请重新填写 API 设置，点击下一步保存。", "The existing configuration cannot be read. Enter the API settings again and click Next to save them."],
  priorKnowledge: ["已有基础与个人背景", "Prior experience and background"], learningGoal: ["想学什么", "What I want to learn"], teachingStyle: ["讲解偏好", "Explanation preferences"],
  tool: ["生成工具", "Generate tools"], patch: ["修改代码", "Modify code"],
  forgeDisabled: ["此实例尚未允许生成工具或修改代码。可在模型 API 的高级设置中允许，然后分别选择权限。", "This instance does not allow generated tools or code changes yet. Allow them in the advanced Model API settings, then select each permission."],
  globalForge: ["允许此实例生成工具和修改代码", "Allow generated tools and code changes on this instance"],
  backgroundWorkHelp: ["此开关暂停主动建议，不影响后台记忆整理和对话中读取历史。空闲写页也需要打开此开关。", "Pauses proactive suggestions. Background memory organization and reading history in conversations continue. Idle page writing also requires this switch."],
  labDisabled: ["当前实例未开启实验室（自动改进）功能", "Lab (auto-improvement) is disabled on this instance."],
  learningModelMissing: ["尚未配置学习模型", "No learning model is configured"], judgeModelMissing: ["尚未配置独立判分模型", "No independent judge model is configured"],
  daily: ["每日预算（美元）", "Daily budget (USD)"], monthly: ["每月预算（美元）", "Monthly budget (USD)"], unlimited: ["不限", "Unlimited"], retain: ["保留份数", "Copies retained"], advanced: ["高级设置", "Advanced settings"], backupDirectory: ["备份目录", "Backup directory"], saveLocal: ["保存本机设置并重启", "Save local settings and restart"],
  title: ["首次设置", "Initial setup"], language: ["语言", "Language"], api: ["模型 API", "Model API"], background: ["我的背景", "My background"], budgets: ["费用与后台整理", "Budget and background work"], automation: ["自动改进权限", "Automatic improvement permissions"], summary: ["检查并开始", "Review and start"],
  next: ["下一步", "Next"], back: ["上一步", "Back"], retry: ["重试", "Retry"], finish: ["开始学习", "Start learning"], skip: ["跳过", "Skip"], checking: ["正在检查…", "Checking…"], missing: ["未配置", "Not configured"],
  provider: ["厂商", "Provider"], kimi: ["Kimi（月之暗面）", "Kimi"], glm: ["智谱 GLM", "Zhipu GLM"], openai_compatible: ["兼容 OpenAI 的服务", "OpenAI-compatible"],
  endpoint: ["接口地址", "API endpoint"], key: ["API 密钥", "API key"], keySaved: ["已保存密钥", "API key saved"], keyMissing: ["尚未保存密钥", "No API key saved"],
  keyKeep: ["留空保留已有密钥", "Leave empty to keep the saved key"], keyPaste: ["粘贴 API 密钥", "Paste your API key"],
  model: ["具体模型", "Model"], reasoning: ["思考强度", "Reasoning level"], getModels: ["获取模型", "Get models"], loadingModels: ["正在读取模型列表…", "Loading models…"],
  restarting: ["正在保存配置并重启后端服务…", "Saving configuration and restarting the backend…"],
  "level.default": ["默认", "Default"], "level.none": ["关闭", "Off"], "level.minimal": ["极低", "Minimal"], "level.low": ["低", "Low"],
  "level.medium": ["中", "Medium"], "level.high": ["高", "High"], "level.xhigh": ["很高", "Extra high"], "level.max": ["最高", "Maximum"],
  nativeUnavailable: ["请在电脑上用 EvoWiki 启动器打开此笔记库后填写 API 设置。", "Open this vault through the EvoWiki launcher on your computer to enter the API settings."], apiRequired: ["请先配置一家模型服务。", "Configure at least one model provider first."], apiHelp: ["密钥只保存在此实例的 .env，通过本机进程保存。页面、助手及后台整理会使用所选服务。获取模型和保存前的检查不调用付费模型。", "Keys are saved only in this instance's .env through a local process. Pages, the assistant and background organization use the selected services. Loading models and the check before saving do not call a paid model."],
  rsi: ["自动改进讲解和助手", "Improve explanations and the assistant automatically"], confirm: ["改进应用前确认", "Confirm before applying improvements"], proactive: ["开启 Bot", "Enable Bot"], idle: ["空闲时写页", "Write pages while idle"], timezone: ["提醒时区", "Reminder time zone"], time: ["每日提醒时间", "Daily reminder time"], backup: ["备份", "Backup"], budgetZone: ["预算重置时区", "Budget reset time zone"],
  cancel: ["首次设置尚未完成。", "Initial setup is unfinished."], failed: ["设置没有完成，请重试。", "Setup could not finish. Try again."], unknown: ["尚未读取", "Not loaded"], saving: ["正在保存…", "Saving…"], enabled: ["开启", "On"], disabled: ["关闭", "Off"], revise: ["重新打开首次设置", "Reopen initial setup"], conflict: ["配置已在别处修改，已读取最新配置，请重试。", "Configuration changed elsewhere. The latest configuration was loaded; try again."], invalidPrice: ["模型价格配置不完整或无效。", "Model prices are missing or invalid."], invalidModel: ["请选择有效的具体模型。", "Choose a valid model."], invalidKey: ["请填写有效的 API 密钥。", "Enter a valid API key."], invalidEndpoint: ["请填写有效的接口地址。", "Enter a valid API endpoint."], invalidInstance: ["本机实例信息无效，请通过启动器重新安装插件。", "Local instance information is invalid. Reinstall the plugin using the launcher."], processFailed: ["无法运行本机配置助手。", "The native setup helper could not run."], restartFailed: ["服务重启失败，请修复配置后重试。", "The service could not restart. Fix the configuration and try again."], dailyBackup: ["每日备份，保留 14 份", "Daily backups; retain 14 copies"],
  nativeBind: ["将下面这一行写入 EvoWiki 文件夹的 .env，然后重新启动 EvoWiki，再回到这里填写 API 设置。", "Add the line below to the .env file in the EvoWiki folder, restart EvoWiki, then return here to enter the API settings."],
  copy: ["复制", "Copy"], copied: ["已复制。", "Copied."], copyFailed: ["无法复制，请手动选中这一行。", "Could not copy. Select the line manually."], details: ["详情", "Details"],
  instanceMissing: ["找不到 EvoWiki 文件夹 {{path}}。移动过此文件夹时，请在新位置重新启动 EvoWiki。", "The EvoWiki folder {{path}} was not found. If you moved it, restart EvoWiki from the new location."],
  helperNotStarted: ["无法启动 {{path}}。请确认此程序仍然存在，然后重新启动 EvoWiki。", "Could not start {{path}}. Check that the program still exists, then restart EvoWiki."],
  helperInvalidResponse: ["配置助手没有返回有效结果，请重试。", "The setup helper returned no valid result. Try again."],
  continue: ["继续设置", "Continue setup"],
  switchUser: ["切换到账号 {{id}}？", "Switch to account {{id}}?"], switchUserConfirm: ["切换", "Switch"], switchUserCancel: ["取消", "Cancel"],
} as const;
for (const [locale, index] of [["zh", 0], ["en", 1]] as const) i18n.addResourceBundle(locale, "translation", Object.fromEntries(Object.entries(messages).map(([key, pair]) => [`setup.${key}`, pair[index]])), true, true);
export const setupText = (key: keyof typeof messages, values?: Record<string, unknown>): string => tr(`setup.${key}`, values);
export const setupLevelName = (id: string): string => tr(`setup.level.${id}`);
export function setupProviderName({ id, provider_name }: Pick<ProviderStatus, "id" | "provider_name">): string {
  if (id === "kimi" || id === "glm" || id === "openai_compatible") return setupText(id);
  return provider_name;
}
