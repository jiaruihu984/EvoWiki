# 模型配置

「设置 · 模型」为页面撰写、助手回答、后台处理（资料、摸底、复习、整理和 Bot 自身的调用）、RSI 自我改进四块分别选择具体型号和思考强度；对话输入框下方的模型菜单就是「助手回答」这一块，首次设置一次设置全部四块。选择按账号保存，重开后恢复。预算仍需首次确认，密钥保留在后端 `.env`，不会写入插件或返回给界面。

| 厂商 | 密钥 | 接口地址覆盖 | 默认型号 |
|---|---|---|---|
| Anthropic | ANTHROPIC_API_KEY | ANTHROPIC_BASE_URL | claude-sonnet-5-5 |
| DeepSeek | DEEPSEEK_API_KEY | DEEPSEEK_BASE_URL | deepseek-v4-pro |
| OpenAI | OPENAI_API_KEY | OPENAI_BASE_URL | gpt-5.2 |
| Google Gemini | GEMINI_API_KEY | GEMINI_BASE_URL | gemini-3-flash-preview |
| Kimi | MOONSHOT_API_KEY | MOONSHOT_BASE_URL | kimi-k3.1-pro |
| 智谱 GLM | ZAI_API_KEY | ZAI_BASE_URL | glm-5.3 |
| OpenAI 兼容服务 | EVOWIKI_COMPATIBLE_API_KEY | EVOWIKI_COMPATIBLE_BASE_URL，必填 | EVOWIKI_COMPATIBLE_MODEL，必填 |

只配置需要的厂商即可。`EVOWIKI_RUNTIME_PROVIDER=auto` 按表中的顺序选择已配置项，也可显式指定 `anthropic/deepseek/openai/gemini/kimi/glm/openai_compatible`；显式指定缺配置时会报错。不同平台、区域、按量付费和 Coding 服务可能有不同地址，使用你的平台提供的地址和授权型号。

增加型号如 `EVOWIKI_OPENAI_MODELS=gpt-5.2,your-other-model`；默认型号用 `EVOWIKI_OPENAI_MODEL`。其余厂商对应 ANTHROPIC、DEEPSEEK、GEMINI、KIMI、GLM、COMPATIBLE 前缀（Anthropic 的默认型号变量是 `EVOWIKI_RUNTIME_MODEL`，没有 `EVOWIKI_ANTHROPIC_MODEL`），完整示例在根目录 `.env.example`。已知厂商的中转服务可设置该厂商的 BASE_URL，沿用其协议与模型能力；协议和能力未知的自定义服务只提供 API 默认思考，不擅自发送高强度或图片参数。

设置 → 模型会显示每个型号能否接收图片，以及不可用的具体原因。图片标记表示本项目已接通的聊天图片能力；未知型号不会因名称带有厂商前缀就被认作支持图片，语音、图像生成型号也不使用聊天附件接口。已保存但从目录移除的型号仍显示原选择并要求重新选择，避免界面显示另一型号而实际调用失败。

2026-11-19 核对：[Claude effort](https://platform.claude.com/docs/en/build-with-claude/effort) 确认 Sonnet/Opus/Haiku 5.5 的五档强度，Haiku 可关闭思考；[GLM-5.3](https://docs.z.ai/guides/llm/glm-5.3) 确认仅文本输入、始终思考及 low/high/max；[DeepSeek thinking](https://api-docs.deepseek.com/guides/thinking_mode/) 确认 low/high/max 的实际档位。以上核对没有调用付费 API。

思考档位按型号提供。例如 GPT-5.2 有关闭/低/中/高/很高，GLM-5.3 和 Kimi K3 有低/高/最高，后两者不能完全关闭。新型号没有核验能力时只显示“默认”。目标规划和拆分保留原有的最低思考要求；整理、压缩等明确要求关闭思考的步骤使用该型号允许的最低档，不支持关闭的型号仍会产生思考费用。它们保持同一具体型号，不偷偷换厂商。RSI 改进者及明确指定的视觉专业模型继续按固定规则运行。旧的页面“快/好”开关已移除，统一在模型菜单选择。

## 价格和预算

没有价格的型号（包括自定义兼容服务、Kimi 和新发布型号）照常可选可用：调用记录 token 数，费用记为未知，不计入美元预算；模型菜单标出未配置单价的型号，用量页单独列出未计价的调用数。带日期后缀的快照型号（如 `claude-sonnet-5-5-20261001`）按其基础型号计价。启动时先用上次缓存的 LiteLLM 公开价格，后台再刷新，不等待网络。供应商实际结算以它的账单为准。

要计入预算，在本地 TOML 文件填写供应商的实际美元/百万 token 价格（免费型号填 0），然后设置 `EVOWIKI_PRICES_FILE=该文件路径`（任意位置；相对路径从仓库根目录算起，建议放在仓库外或 `.evowiki-run/` 下，避免改动仓库文件），重启服务。字段格式见 `src/evowiki/llm/prices.toml`，键为 `provider:实际模型ID`；自定义服务使用 `openai_compatible:实际模型ID`。额外文件覆盖同名价格并补充其他型号。官方价格来源：[OpenAI GPT-5.2](https://developers.openai.com/api/docs/models/gpt-5.2)、[Gemini](https://ai.google.dev/gemini-api/docs/pricing)、[GLM](https://docs.z.ai/guides/overview/pricing)。

升级需正常停止、更新并启动后端，再重载插件。本次接口协议为 4，旧插件与新后端不混用；已保存的旧厂商级选择需要手动重新选具体型号，原会话保留。

## 验证范围

用真实 SDK 连接本地假接口，验证具体模型、思考参数、流式文本、工具往返、图片和用量；真实 PostgreSQL 验证保存、重启读取、只有一家新厂商时的服务构造、未计价型号的记账及模型权限错误的隔离。原生 Obsidian 的选择器与持久化另有实际走查记录。本轮不代表七家供应商的真实账户、额度及区域访问均已验证；没有为模型矩阵发付费请求。

2026-11-09 原生走查完成七类接口的 46 项 UI/请求检查，确认具体型号和思考参数实际到达本地接口，并验证重载后的持久化。矩阵初轮使用协议 1；接口变更升为协议 2 后，又实际验证账号门控、插件重载及 Kimi/Gemini 后台提炼。初次后台提炼因思考参数冲突失败，修复后分别发送最低允许档位，两条有效空提炼经 DBOS 发布、无失败 wrapup。有效空提炼只验证链路，不代表记忆提取质量；本轮实际付费调用 0、$0，假接口账目单独标为合成数据。原始证据保存在本机忽略目录 `.evowiki-run/multi-api-20261109/evidence/`。
