# 🧠 EvoWiki — Let AI teach you, not just answer you

[中文](README.md) · English

### 🚫 In the age of AI, stop learning the hard way!

📚 **Textbooks that just recite the material** — Pages of jargon, and you are still lost.

📊 **Slides with a single sentence per page** — Dozens of slides, barely any useful information.

🎥 **Three-hour online lectures** — Plenty of time spent listening, but the part you actually need never seems to arrive.

### 💡 Learning in the age of AI should be better.

**Ask when you are stuck. Learn what you need. Go deeper whenever you want.**

Talk with AI in real time and let your questions guide your learning, instead of following textbook chapters, slide numbers or video progress bars.

But have you noticed that **asking AI directly brings its own frustrations?**

- ❌ **Jargon explaining jargon:** Ask about one unfamiliar concept and get ten harder ones in return.
- ❌ **Too shallow or too deep:** AI never quite knows what you already understand or what you are missing.
- ❌ **Learn it, then lose it:** After hours of questions, it finally clicks. Days later, you cannot even find the explanation that helped.
- ❌ **Knowledge scattered everywhere:** Your chat history grows, but what you learn never becomes a connected body of knowledge.

---

## ✨ EvoWiki: From one-off conversations to a personal knowledge base that keeps evolving

**🎯 Set a goal → 🧠 Understand your starting point → 📖 Get explanations made for you → 💬 Ask as you learn → 🔄 Give feedback and review**

EvoWiki is a desktop AI learning wiki built on **Obsidian**. It does more than generate a textbook: it creates explanation pages around your learning goals and what you already know.

Read directly in your notes, interact with examples, answer questions, ask follow-ups, give feedback, continue learning or review at any time.

**Make every AI explanation part of your personal knowledge system, instead of letting it disappear into chat history.**

---

## 🚀 Ready to use, without wrestling with environments

- 🪟 **Windows 11 x64** · One-click startup
- 🔒 **Local first** · Markdown notes and PostgreSQL learning records stay on your computer
- 🧩 **Runs on CPU** · No dedicated GPU required
- 🤖 **Multiple model providers** · Claude / DeepSeek / OpenAI / Gemini / Kimi / GLM / OpenAI-compatible APIs
- ⚡ **Expand when needed** · GPU, search, local OCR and automatic code changes are optional

📌 First use requires an Internet connection to download dependencies and an API key from at least one supported model provider. Model API charges are billed by that provider.

---

### 🌱 More than answers from AI: turn knowledge into abilities you can use.

**EvoWiki — Learn with AI. Build what you know.**

## What EvoWiki can do

### Start with your goal and find your starting point

Describe what you want to learn and what you already know, confirm a learning path, then take an initial assessment to find the right place to begin. Topics and their connections appear in a knowledge graph.

![Set a learning goal, complete an assessment and explore the knowledge graph](docs/media/goal-onboarding/goal-onboarding.gif)

### Understand by doing, not just reading

EvoWiki goes beyond text. Its innovative UI system lets an LLM generate a wide range of interactive components suited to teaching and understanding.

![Interactive pages for musical scales, language flashcards, sorting algorithms and steel properties](docs/media/interactive-learning/interactive-learning.gif)

### A personal knowledge base that grows as you learn

Explanations stay in Obsidian as Markdown, building your own collection of notes by topic. Return to older pages and connect new knowledge with what you have already learned.

![Learning notes accumulate, with complete articles accessible through the directory](docs/media/growing-library/growing-library.gif)

### Organize knowledge the way you like

Prefer derivations? Read the full formulas. Prefer intuitive explanations? Use charts. With Obsidian, choose fonts, backgrounds, columns and links that make the content and reading experience work together. EvoWiki's powerful memory system remembers your reading preferences.

![Formula derivations, visual explanations and law notes in a warm paper-style two-column layout](docs/media/personal-pages/personal-pages.gif)

### Open it and see what to review today

Start with the review cards in **Today**: recall first, check the answer, then answer questions to see whether you really remember.

![Review today's cards, reveal answers and continue answering questions](docs/media/daily-review/daily-review.gif)

### Turn dissatisfaction into concrete improvements

Point out what you did not understand. The assistant proposes specific changes and, once you confirm, writes them back to the page. Explanations that work for you can become lasting personal preferences.

EvoWiki includes an RSI self-improvement system that helps the whole system understand you better across different dimensions the more you use it!

![Give feedback on an abstract explanation, confirm a matrix calculation example and state a teaching preference](docs/media/feedback-improvement/feedback-improvement.gif)

## Technical overview

### 🎛️ EvoUI: Let AI generate learning material you can interact with

**Why should AI only explain a formula when it could generate an experiment you can try yourself?**

EvoUI takes AI beyond text and static images to interactive teaching interfaces. When learning gradient descent, drag the learning rate and watch the parameters move. When learning matrix transformations, manipulate a shape and see the transformation happen.

AI does not need to build a web page from scratch each time. EvoUI packages interaction logic into reusable components; the model only needs to choose a component and generate its configuration.

- **18 built-in components**, 13 with configurable parameters, covering functions, matrices, graph traversal, random simulations and interactive exercises.
- **Declarative interaction generation** reuses existing logic and styles; more complex interactions can use sandboxed mini-apps.
- **Interaction results feed into the learning system:** answers and interaction feedback can update learning state directly.

Compared with generating standalone HTML, output tokens are reduced by about **72%** and API request latency by about **82%**.

**EvoUI's core value is making interactive software itself into teaching material that AI can quickly generate, combine and reuse.**

### 🧠 K: Let AI know what you have actually learned

**Does answering a question correctly really mean you understand?**

You might apply a formula without understanding why it works, or remember a concept without knowing when to use it. Ordinary chat history struggles to capture these differences accurately. EvoWiki introduces learning state K for this purpose.

For each knowledge point, it tracks abilities such as terminology, uses, formulas, calculation, interpreting results and deriving principles. It distinguishes direct answers, user statements and inferences from related knowledge. Each judgment retains both a mastery estimate and its uncertainty.

Going further, **even the way AI judges your understanding can be tested against data.**

A1 fits evidence weights, guessing, carelessness and forgetting parameters from historical answers. A2 compares alternatives and validates them against records held out by time. FSRS-6 separately manages memory retention and review scheduling.

K grounds teaching decisions in accumulated learning evidence, rather than the model's impression of a conversation.

### 🌙 Dreaming: Let AI build lasting experience

**A longer chat history does not mean AI knows you better.**

After dozens of learning sessions and hundreds of exercises, important information can be scattered across conversations. Putting everything into context is expensive and introduces irrelevant information; simply cutting it short loses key experiences.

Inspired by [Claude Dreaming](https://www.anthropic.com/research/components-of-agent-memory), EvoWiki gives its agents a background memory consolidation mechanism.

- **Remember learning experiences.** Consolidate changes in mastery, past misconceptions and unresolved questions across sessions. New sessions read relevant summaries and trace back to original records when needed.
- **Remember system improvements.** Consolidate the reasons, tests, effects and rollback results of changes, so future improvements can draw on past experience.
- **Keep memories traceable and up to date.** Retain sources and versions, update relevant summaries when original records change, and avoid pointless repeated processing.

### 🧬 RSI: Let AI improve how it works by learning from mistakes

**If AI keeps making the same mistake, why should you have to correct it every time?**

Ordinary AI usually responds to negative feedback by changing the current answer. The next time a similar issue arises, its prompts, tools and execution strategy may be exactly the same.

Drawing on [Harness²](https://arxiv.org/abs/2610.14224), EvoWiki builds a controlled RSI mechanism. The improver can read execution traces, user feedback, current configuration and historical experiments to identify whether a problem comes from prompts, tools, context or the execution process.

It can then propose changes to:

- Prompts, teaching strategies and examples.
- Tool descriptions, invocation steps and context strategies.
- Model configuration, execution budgets, and candidates for new tools or application code.

**Making a change does not automatically make it an improvement.** Candidates can first replay historical tasks and compare results, then go through checks and approval. Results continue to be recorded after adoption, with support for undoing and rolling back changes.

The goal is to turn user feedback into verified system improvements over time, beyond temporary adjustments to the next answer.

### ⚙️ Agent Runtime: One engine for the whole learning system

**Reading, writing, practice, memory consolidation and system improvement do not need five separate agent engines.**

Inspired by [Pi](https://github.com/earendil-works/pi), EvoWiki unifies core execution into:

**Model decision → Tool call → Get results → Continue execution**

Agents have different responsibilities through their prompts, skills, tool permissions and stopping conditions. The shared Runtime handles:

- **Gateway:** Unified model calls, caching, budgets, usage and execution tracing.
- **Skills:** Load tools on demand and check invocation permissions.
- **Context management:** Compress long conversations and tool results while preserving important execution information.
- **Durable execution:** Pause, wait for user replies and resume tasks, using DBOS to save progress.

### 🤖 Bot: Let the same agents take initiative

Bot is the proactive mode of the same runtime, rather than a separate agent architecture. Traditional agents wait for a user message. Bot can also be triggered by learning events or scheduled rules.

Repeated mistakes on a knowledge point can prompt a suggestion for another explanation. Reviews coming due can trigger a recap. Repeated negative feedback can trigger an improvement review when RSI is enabled.

All proactive actions are subject to authorization, deduplication, cooldowns and limits on the number of reminders.

**The same agents can answer your questions and proactively decide what to do next based on your learning state.**

## Data safety

The service is for local use only and is not exposed to the public Internet. The local username distinguishes records; it is not cloud login authentication.

| Action | Data sent and recipient | Default |
|---|---|---|
| Planning, explanations, assistant, feedback interpretation, memory consolidation | Goals, conversations, notes or source excerpts needed for the task go to the currently configured and selected model provider; the entire vault is not uploaded automatically | Required for core model features |
| Vector retrieval | The model is downloaded from a model repository on first use; text embeddings are computed locally | CPU, no cloud embedding API |
| Web search | Search terms go to Tavily, and result websites are accessed | Off without a key |
| Images and scanned pages | Claude vision receives selected images/pages; separate local OCR processes them locally | Depends on capability configuration; not required for plain text |
| Phoenix / OpenTelemetry | Exported traces may contain task content | Off in new configuration, with `EVOWIKI_OTEL_ENDPOINT` empty |
| RSI, tool generation and code changes | When enabled, relevant feedback and change evidence go to the model, and repository checking tools can run | Automatic RSI off; `EVOWIKI_FORGE=off` disables generation/modification |

Forgetting removes corresponding local records and derived content. An external ledger prevents old backups from reviving it. It cannot retract data already received by providers or delete separately saved notes or third-party backups. Provider data retention follows each provider's policy.

## Installation

For Windows 11 x64. You need an API key from at least one model provider. The first start downloads several GB of dependencies.

**1. Install prerequisites** (already-installed packages are skipped; reopen PowerShell afterwards)

```powershell
winget install Git.Git astral-sh.uv OpenJS.NodeJS.LTS Obsidian.Obsidian Microsoft.VCRedist.2015+.x64
```

**2. Download and start**

```powershell
git clone https://github.com/jiaruihu984/EvoWiki.git
cd EvoWiki
.\EvoWiki.exe
```

Once the EvoWiki icon appears in the notification area, it creates the configuration and vault and downloads dependencies. The first start takes a few minutes; a notification appears when it is done.

**3. Finish initial setup in Obsidian**

Right-click the tray icon and choose **Open vault in Obsidian**. In Obsidian, allow community plugins, then in **Initial setup** choose a language and enter your model API key.

From then on, double-click `EvoWiki.exe` to start. If startup fails, run `.\evowiki-cli doctor`; it lists each missing component and how to fix it.

### Install from Obsidian community plugins

The EvoWiki community plugin is only the interface: you still need to install and start the EvoWiki service on this computer as above. It works in desktop Obsidian only. To use an existing vault, set `EVOWIKI_VAULT` in `.env` to that vault's path; the launcher takes over the installed plugin and keeps its settings.

The plugin connects only to the server address in its settings (default `http://127.0.0.1:8002`) and collects no usage statistics. For what the service sends out, see **Data safety** above.

## Everyday use

| Task | How |
|---|---|
| Start, stop, restart, view logs | Right-click the tray icon |
| Upgrade | `.\evowiki-cli down`, `git pull --ff-only`, `.\evowiki-cli up` |
| Status, backup, uninstall | `.\evowiki-cli status` / `backup` / `uninstall` |

For backup and restore, uninstalling, troubleshooting and autostart, see the [operations guide](docs/operations.en.md).

## Configuration

- **Models**: configure them in **Initial setup**, or edit `.env` using `.env.example` as a template. Supported: Claude, DeepSeek, OpenAI, Gemini, Kimi, GLM and any OpenAI-compatible API. For custom models and prices, see [model configuration](docs/multi-api.md).
- **Optional**:
  - web search: set `TAVILY_API_KEY`;
  - GPU embeddings: set `EVOWIKI_EMBED_PROVIDERS=cuda`;
  - local OCR and other platforms: see the [runtime guide](docs/runtime.md).
- Keys stay in your local `.env`. Never paste them into chats, screenshots, issues or Git.

## Development and licensing

Development checks: Ruff, relevant pytest tests, and the plugin's `npm ci`, lint, typecheck, test and build. Windows clean-checkout checks are in `.github/workflows/product-windows.yml`; `uv run --no-sync python scripts/check_secrets.py --download` scans files to be committed and all reachable history. See the [Windows product verification record](docs/product-verification.md) for the tested scope and the [plugin guide](obsidian-plugin/README.md) for plugin details.

Original code is licensed under [MIT](LICENSE); third-party code is listed in [third-party notices](THIRD_PARTY_NOTICES.md). Licenses for Obsidian or model services are not included. `EvoWiki.exe` is unsigned; its source, build instructions and file hashes are in [desktop/README.md](desktop/README.md).
