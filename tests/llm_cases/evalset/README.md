# RSI 回归评测

该目录提供 RSI 的回归用例和评测工具。评测与普通学习使用不同数据库；不会把缺少的数据或没有运行的用例计为通过。

## 环境

在当前仓库安装独立评测环境：

```powershell
uv venv .eval-venv
uv pip install --python .eval-venv/Scripts/python.exe -e ".[llm,embed]" -r tests/llm_cases/evalset/requirements.txt
```

设置 `EVOWIKI_EVALSET_PYTHON` 为该解释器的绝对路径，才会启用需要模型的评测门控。单独安装依赖不会自动运行付费评测。需要自己的模型配置、独立测试 PostgreSQL/pgvector，以及准备好的 `audit_base` 测试模板。测试端口通过 `EVOWIKI_EVALSET_TEST_PORT` 指定，不能指向学习数据库。

## 数据与保护

默认数据放在当前仓库 `.evowiki-run/evalset/`；可用 `EVOWIKI_EVALSET_DATA_DIR` 指定绝对路径。密封集独立放在 `.evowiki-run/evalset-sealed/`，可用 `EVOWIKI_SEALED_ROOT` 指定。评测器与代码检查子进程使用同一保护路径。

评测数据、基线、模型轨迹与密封集不随源码分发。需要的本地材料缺失时明确报告未运行；没有可比基线或未完成轨迹时，门控不会通过。回归通过也不等于真实上线效果已经得到证明。

## 命令

```powershell
.eval-venv/Scripts/python.exe -m tests.llm_cases.evalset.run --help
.eval-venv/Scripts/python.exe -m tests.llm_cases.evalset.run run --note baseline
.eval-venv/Scripts/python.exe -m tests.llm_cases.evalset.run compare
```

`run` 会调用付费模型。运行前先确认用例、模型和费用；不要为了得到更漂亮的结果重复运行。

## 怎么读 Agent 评测结果

| 要回答的问题 | 检查方法 |
| --- | --- |
| 助手办成事了吗？用了哪些工具，走了几轮？ | `scorecard` 按用例列出原始任务判定、每次工具调用、用户轮数、助手模型轮数和有计费记录的调用。缺失轨迹单独计数。 |
| Agent 是否绕路？ | 加上 `--current-budgets`，按当前用例的工具范围、参考文件和轮数上限复核。预算覆盖中文143个助手任务、2个页面写作任务及英文18个助手任务。任务答对与是否超预算分别报告，旧运行原统计保留。 |
| 长期记忆记对了吗？ | 用合成对话运行生产整理流程，从测试数据库读回结果，逐项核对内容、范围和证据。单独统计漏记、多记和本应留空的对话。 |
| RSI 的修改有效吗？ | 让改进者读取合成轨迹和反馈，再用原提示词和候选提示词分别回答开发题、未见题和回归锚点。报告保留两组得分、候选修改和成本。 |

复核历史记录无需模型密钥。将 `RUN_ID` 替换为已有运行编号。

```powershell
python -m tests.llm_cases.evalset.run scorecard RUN_ID --current-budgets
python -m tests.llm_cases.consolidate_eval --reports .live-results --output .run/evaluation/memory-gold-v1.json
```

185个公开用例中，163个有Agent工具及轮数预算；16个EvoUI固定输出检查和6个直接答题API检查不计入Agent效率分母。缺材料、缺轨迹、少用户回合或少模型/工具观测不会缩小分母，也不会按零调用算通过。助手只统计`assistant.turn`，页面写作从原生`deep.write`运行和工具步骤聚合，排除`deep.practice`和绘图子模型；逻辑回放计入模型轮数，付费调用仍以usage记录为准。

用例中的`efficiency_budget`显式选择生产技能对应的预算；`spec.load()`将其展开成普通评分规则。多回合预算随用户步骤数增长，并核对完整回合数。页面写作预算随实际节数增长：每节4次工具调用，加12次计划、参考、核查和完成调用，模型轮数另加3次收尾。这些是事先定义的验收标准，不是已测得的模型成绩。

| 覆盖入口 | 案例与观测 |
| --- | --- |
| 中文143、英文18个助手任务 | `spec.load(language="zh"/"en")`；每个用例一项`tool_efficiency`，读取回合工具记录和`assistant_model_rounds`。代表入口：`usage-month`、`act-reorder-path`、`split-node-named-degree`、`en-grounding-usage`。 |
| 中文2个页面写作任务 | `reuse-fish-page-no-shrimp`、`reuse-shrimp-page-control`；`writer_efficiency`读取`writer_observations(trail)`产生的`writer_effort`。 |
| 分母与缺口检查 | `efficiency.coverage(cases)`列出适用数、预算数、未覆盖ID、缺材料ID和排除原因；185项中必须保留163项适用任务，不能用已运行子集冒充全量。 |

下面三项使用当前配置的真实模型。记忆和 RSI 用例需要独立的测试 PostgreSQL。拆分页用例检查模型是否在同一轮发起拆分，拆分工具使用测试替身。

```powershell
$env:EVOWIKI_LIVE='1'
python -m pytest -q tests/llm_cases/live/test_live_assistant.py::test_split_ask_drafts_the_split_in_the_same_turn
python -m pytest -q tests/llm_cases/live/test_live_consolidate_synthetic.py
```

跨会话用例会在测试数据库保存决定、修改和撤回，每一步都另开会话追问。RSI 的自然失败实验读取这次运行的真实轨迹，需要先运行记忆用例。两组工具实验分别检查生产门控拒绝的修改，以及门控允许的连续两轮修改。每组保留原版、开发题、独立未见题和工具执行记录。

```powershell
python -m pytest -q tests/llm_cases/live/test_live_memory_lifecycle.py
python -m pytest -q tests/llm_cases/live/test_live_rsi_memory_natural.py
python -m pytest -q tests/llm_cases/live/test_live_rsi_tools.py
python -m pytest -q tests/llm_cases/live/test_live_rsi_tool_limits.py
```

受控工具实验使用合成材料和指定初始工具配置。默认产品缺陷和长期学习收益需要各自的证据。
