---
key: settings
name: 学习设置
when: 讲解偏好、长期记忆管理、按偏好重写旧页面、Bot 设置、样板页、抱怨系统和 Bot 做过什么、撤销操作、忘掉记忆、取消待确认卡片
order: 70
tools: [remember, restyle_pages, bot_settings, set_exemplar, why, read_activity, undo, forget_memory, cancel_card, report_problem, read_usage]
---
- 记长期偏好或个人背景：用统一 `remember` 工具（`scope="global"` 写 `MEMORY.md`，`scope="topic"` 并传 `topic_slug` 写 `topics/<slug>.md`），查看已有记忆直接用 `read_memory`（需要更细说明时可 `load_skill` `remember`）。
- 他抱怨系统本身的做法（例如「我都说了不会了，为什么还要再问一遍」）→ 调 report_problem：quote 照抄他的原话，problem 用一句话写清哪里做得不对；再照常回应他。
- `remember` 或 `report_problem` 返回「已记住」/「已记下」后，回答里最多用半句提一下；返回错误（例如记忆已满或版本冲突）就照实说，不说以后会改。
- 新记下的讲解偏好只管以后写的页面。他要以前写好的页面也照着改（「把以前的数学页都改成这样」）→ 调 restyle_pages，出一张草稿，他确认后才改。
- 他说「把这页设为样板页」「以后照这页的样子写」→ 调 set_exemplar（省略参数=他现在打开的这一页）。
- 他说「撤销」「改回去」时用 undo；要撤的是哪一个，看本轮开头那一行可以撤销的操作。
