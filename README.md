# 🧠 EvoWiki — 让 AI 真正教会你，而不只是回答你
[English](README.en.md) · 中文

> **EvoWiki** is a desktop AI learning wiki built on Obsidian. Set a learning goal, and it finds out what you already know, writes explanation pages made for you, answers follow-up questions in your notes, and schedules reviews, so every explanation becomes part of your personal knowledge base instead of disappearing into chat history. Windows 11 x64, local first, works with Claude, DeepSeek, OpenAI, Gemini, Kimi, GLM and OpenAI-compatible APIs. Full English guide: [README.en.md](README.en.md).

### 🚫 AI 时代，别再用低效的方式学习了！

📚 **照本宣科的教材** —— 满篇术语，看了半天还是一头雾水。

📊 **一页只有一句话的 PPT** —— 翻了几十页，真正有用的信息却寥寥无几。

🎥 **动辄 3 小时的网课** —— 时间花了不少，废话听了一大堆，真正想知道的却迟迟讲不到。

### 💡 AI 时代，学习本该有更好的方式。

**不懂就问，哪里不会学哪里，想深入就深入。**

与 AI 实时交流，让学习围绕你的疑问展开，而不是被教材的章节、PPT 的页数和视频的进度条牵着走。

但你是否发现，**直接问 AI，也有新的烦恼？**

- ❌ **术语套术语**：问一个不懂的概念，AI 却用十个更难的概念来解释。
- ❌ **讲得太浅或太深**：AI 总是不知道你已经懂什么、还缺什么。
- ❌ **学完就忘**：花几个小时追问，终于弄懂了，过几天却连当时怎么理解的都找不到。
- ❌ **知识散落各处**：聊天记录越来越长，学到的东西却始终没有形成自己的知识体系。

---

## ✨ EvoWiki：从「一次性对话」到「持续进化的个人知识库」

**🎯 设定目标 → 🧠 了解你的基础 → 📖 生成专属讲解 → 💬 边学边问 → 🔄 反馈与复习**

EvoWiki 是一款基于 **Obsidian** 的桌面端 AI 学习 Wiki。

它不只是生成一篇教材，而是围绕你的学习目标和已有知识，生成适合你的讲解页面。

你可以直接在笔记中阅读、操作示例、答题、追问、反馈，继续学习或随时复习。

**让 AI 的每一次讲解，都成为你个人知识体系的一部分，而不是淹没在聊天记录里。**

---

## 🚀 开箱即用，不折腾环境

- 🪟 **Windows 11 x64** · 一键启动
- 🔒 **本地优先** · Markdown 笔记与 PostgreSQL 学习记录保存在本机
- 🧩 **纯 CPU 可运行** · 无需独立显卡
- 🤖 **多模型支持** · Claude / DeepSeek / OpenAI / Gemini / Kimi / GLM / OpenAI 兼容接口
- ⚡ **按需扩展** · GPU、搜索、本地 OCR、自动修改代码均为可选功能

📌 首次使用需要联网下载依赖，并自备至少一家支持的模型 API Key。模型 API 费用由相应服务商收取。

---

### 🌱 不只是让 AI 回答你的问题，而是让知识真正成为你的能力。

**EvoWiki — Learn with AI. Build what you know.**
## EvoWiki 能做什么

### 从目标出发，先摸清起点

说出想学什么、已经会什么，确认学习路径，再通过摸底找到适合自己的起点。学习主题和它们的联系会呈现在知识图谱中。

![输入学习目标、完成摸底并展开知识图谱](docs/media/goal-onboarding/goal-onboarding.gif)

### 动手理解，不只阅读

Evowiki不止文字，创新UI系统可以让LLM生成多种多样适合教学理解的可操作组件帮助学习。

![音阶、语言闪卡、排序算法和钢材性能的互动页面](docs/media/interactive-learning/interactive-learning.gif)

### 越学越完整的个人知识库

讲解以 Markdown 留在 Obsidian 中，按主题积累成自己的笔记目录。随时切回旧页面，把新知识和已经学过的内容连起来。

![学习笔记逐步积累，并按目录切换完整文章](docs/media/growing-library/growing-library.gif)

### 按自己的习惯组织知识

喜欢推导，就看完整公式；喜欢直观解释，就用图表。依托obsidian，你可以采用不同的字体、背景、分列与链接，让内容和阅读方式相互适应。
Evowiki具有强大的记忆系统，可以记住你的阅读偏好

![公式推导、图表讲解和暖纸双列法学笔记](docs/media/personal-pages/personal-pages.gif)

### 今天该复习什么，打开就知道

从“今天”的复习卡片开始，先回忆、再核对答案，并用答题检查自己是否真正记住。

![从今天的卡片开始复习、查看答案并继续答题](docs/media/daily-review/daily-review.gif)

### 把不满意变成具体改进

直接指出哪里没讲懂，让助手提出具体改法，确认后写回页面。合适的讲解方式也可以留下来，作为以后的个人偏好。
Evowiki配有RSI自进化系统，让整个系统从各个维度上越用越懂你！

![反馈抽象讲解、确认添加矩阵计算例子并提出讲解偏好](docs/media/feedback-improvement/feedback-improvement.gif)

## 技术简介

### 🎛️ EvoUI：让 AI 生成可以操作的教材

**AI 为什么只能解释一个公式，而不能直接生成一个实验，让你亲手验证？**

EvoUI 让 AI 从生成文字和静态图片，进一步变成生成可交互的教学界面。

学习梯度下降时，你可以拖动学习率，观察参数如何移动；学习矩阵变换时，可以直接操作图形，看到变换过程。

实现这一点，不需要 AI 每次从零编写网页。EvoUI 将交互逻辑封装为可复用组件，模型只需选择组件并生成配置。

- **18 个内置组件**，13 个支持参数配置，覆盖函数、矩阵、图遍历、随机模拟及互动练习。
- **声明式交互生成**，复用已有逻辑与样式；复杂交互还可以通过沙箱小程序实现。
- **互动结果接入学习系统**，答题和操作反馈可以直接更新学习状态。

相比独立生成 HTML，输出 Token 减少约 **72%**，API 请求耗时缩短约 **82%**

**EvoUI 的核心价值，是让交互软件本身成为 AI 可以快速生成、组合和复用的教学内容。**

### 🧠 K：让 AI 知道你究竟学会了什么

**答对一道题，真的代表理解了吗？**

你可能会套公式，却不明白原理；记得一个概念，却不知道什么时候使用。普通聊天记录很难准确表达这些差异。

EvoWiki 为此设计了学习状态 K。

它按知识点分别记录术语、用途、公式、计算、结果解读和原理推导等能力，并区分直接答题、用户声明和关联推断。每项判断同时保留掌握估计与不确定度。

更进一步，**连 AI 判断你是否掌握知识的方法，也能接受数据检验。**

A1 根据历史答题记录拟合证据权重、猜中率、粗心和遗忘参数；A2 比较不同方案，并使用按时间留出的记录验证效果。FSRS-6 则单独管理记忆保持和复习安排。

K 让教学决策建立在持续积累的学习证据上，而不只是模型对聊天内容的印象。

### 🌙 Dreaming：让 AI 真正积累长期经验

**聊天记录越来越长，不代表 AI 越来越了解你。**

经过几十次学习、数百道练习后，重要信息可能散落在大量会话中。全部塞进上下文既昂贵，也容易引入无关信息；简单截断又会丢失关键经历。

EvoWiki 为 Agent 增加了后台记忆整理机制。

- **记住学习经历。** 跨会话整理知识掌握的变化、曾经的误解、尚未解决的问题。新会话读取相关概要，需要时再追溯原始记录。
- **记住系统改进经历。** 整理每次修改的原因、测试、效果和回滚结果，让后续改进能够参考过去的经验。
- **让记忆可追溯、可更新。** 保留来源和版本，原始记录变化时更新相关概要，避免无意义的重复整理。

### 🧬 RSI：让 AI 从错误中改进自己的工作方法

**如果 AI 总是犯同一种错误，为什么只能让用户一次次纠正？**

普通 AI 收到负反馈，通常只会调整当前回答。下一次遇到类似问题，背后的提示词、工具和执行策略可能完全没变。

EvoWiki 构建了受控的 RSI 机制。

改进者可以读取执行轨迹、用户反馈、当前配置和历史实验，分析问题究竟出在提示词、工具、上下文还是执行流程。

然后提出修改方案，包括：

- 提示词、教学策略和示例。
- 工具说明、调用步骤和上下文策略。
- 模型配置、执行预算，以及新工具或业务代码候选。

**改进不是改完就算成功。** 候选方案可以先回放历史任务、比较效果，再经过检查和批准。采用后的效果继续记录，支持撤销和回退。

它的目标是让用户反馈逐渐转化为经过验证的系统改进，而不只是下一次回答里的临时调整。

### ⚙️ Agent Runtime：一套引擎，支撑整个学习系统

**阅读、写作、练习、记忆整理和系统改进，其实不需要五套 Agent。**

EvoWiki 将核心执行统一为：

**模型判断 → 工具调用 → 获取结果 → 继续执行**

不同 Agent 通过提示词、技能、工具权限和结束条件区分职责。共用 Runtime 则负责：

- **Gateway：** 统一模型调用、缓存、预算、用量和执行追踪。
- **技能系统：** 按需加载工具，并检查调用权限。
- **上下文管理：** 压缩长对话和工具结果，保留重要执行信息。
- **持久执行：** 支持暂停、等待用户回复、恢复任务；利用 DBOS 保存任务进度。

### 🤖 Bot：让同一套 Agent 主动行动

Bot 不是独立的 Agent 架构，而是同一套运行机制的主动模式。

传统 Agent 等用户发消息；Bot 还可以由学习事件或定时规则触发。

知识点反复答错，可以建议补讲；复习到期，可以主动安排回顾；连续负反馈，可以在启用 RSI 后触发改进审查。

所有主动操作都受授权、去重、冷却和提醒数量限制。

**同一套 Agent，既能响应你的问题，也能根据学习状态主动决定下一步行动。**

## 数据安全

服务只供本机使用，不会暴露到公网。本地用户名用于区分记录，并非云端登录认证。

| 行为 | 外发内容及接收方 | 默认 |
|---|---|---|
| 规划、讲解、助手、反馈判断、记忆整理 | 本次任务需要的目标、对话、笔记或资料片段发给当前配置和选择的模型供应商，不自动上传整库 | 基础模型功能需要 |
| 向量检索 | 首次从模型仓库下载模型，正文在本机计算向量 | CPU，无云端嵌入 API |
| 联网搜索 | 搜索词发给 Tavily，并访问结果网站 | 无密钥时关闭 |
| 图片和扫描页 | Claude 视觉接收所选图片/页；独立本地 OCR 在本机处理 | 按能力配置，纯文本不要求 |
| Phoenix / OpenTelemetry | 导出轨迹可能含任务内容 | 新配置 `EVOWIKI_OTEL_ENDPOINT` 空，关闭 |
| RSI、工具生成和代码修改 | 启用后向模型发相关反馈及改动证据，可执行仓库检查工具 | 自动 RSI 关闭，`EVOWIKI_FORGE=off` 禁用生成/修改 |

遗忘清理对应本地记录及派生内容，外部账本防止旧备份复活它们；不能撤回供应商已收到的数据，也不删除用户另存笔记或第三方备份。供应商的数据保留由其政策规定。

## 安装

适用于 Windows 11 x64。需要至少一家模型服务的 API Key。首次启动会下载数 GB 依赖。

**1. 安装依赖**（已安装的会自动跳过；安装完成后重新打开 PowerShell）

```powershell
winget install Git.Git astral-sh.uv OpenJS.NodeJS.LTS Obsidian.Obsidian Microsoft.VCRedist.2015+.x64
```

**2. 下载并启动**

```powershell
git clone https://github.com/jiaruihu984/EvoWiki.git
cd EvoWiki
.\EvoWiki.exe
```

EvoWiki 图标出现在右下角托盘后，会自动创建配置，在安装目录下创建名为 `EvoWiki` 的笔记库，并下载依赖。首次启动的时间取决于网速：依赖要从 PyPI、npm 和 Hugging Face 下载，网络慢时可能要半小时以上，期间不要退出托盘；完成后托盘会弹出通知。

**3. 在 Obsidian 中完成首次设置**

右键托盘图标，选择「在 Obsidian 打开笔记库」。在 Obsidian 中允许社区插件，然后在「首次设置」里选择语言、填写模型 API Key。

以后双击 `EvoWiki.exe` 即可启动。启动失败时运行 `.\evowiki-cli doctor`，它会逐项列出缺少的组件和修复方法。

### 从 Obsidian 社区插件安装

社区插件里的 EvoWiki 只是界面，仍需按上面的步骤在本机安装并启动 EvoWiki 服务，仅支持桌面版 Obsidian。想用已有的笔记库时，在 `.env` 中把 `EVOWIKI_VAULT` 设为该笔记库的路径，启动器会接管已安装的插件并保留其设置。

插件只连接设置中的服务器地址（默认 `http://127.0.0.1:8002`），不收集使用统计；服务会向外发送什么，见上面的「数据安全」。

## 日常使用

| 操作 | 方法 |
|---|---|
| 启动、停止、重启，查看日志 | 右键托盘图标 |
| 更新 | 右键托盘图标，点击「更新 EvoWiki」；或运行 `.\evowiki-cli update` |
| 查看状态、备份、卸载 | `.\evowiki-cli status` / `backup` / `uninstall` |

备份恢复、卸载、排错和开机自启动见 [运维手册](docs/operations.md)。

## 配置

- **模型**：在「首次设置」中配置，也可以参照 `.env.example` 编辑 `.env`。支持 Claude、DeepSeek、OpenAI、Gemini、Kimi、GLM 和 OpenAI 兼容接口；自定义模型和价格见 [模型配置](docs/multi-api.md)。
- **选配**：
  - 联网搜索：填写 `TAVILY_API_KEY`；
  - GPU 向量：设置 `EVOWIKI_EMBED_PROVIDERS=cuda`；
  - 本地 OCR 和其他平台：见 [运行说明](docs/runtime.md)。
- 密钥只保存在本机 `.env` 中，不要发到聊天、截图、issue 或 Git。

## 开发与许可

开发校验：Ruff、相关 pytest，插件 `npm ci`、lint、typecheck、test、build。Windows 干净 checkout 检查在 `.github/workflows/product-windows.yml`；`uv run --no-sync python scripts/check_secrets.py --download` 扫描拟提交文件和全部可达历史。实测范围见 [Windows 产品验证记录](docs/product-verification.md)，插件说明见 [obsidian-plugin/README.md](obsidian-plugin/README.md)。

自有代码按 [MIT](LICENSE) 授权，第三方代码见 [第三方声明](THIRD_PARTY_NOTICES.md)。不包含 Obsidian 或模型服务授权。`EvoWiki.exe` 尚未签名，源码、构建方法和文件哈希见 [desktop/README.md](desktop/README.md)。
