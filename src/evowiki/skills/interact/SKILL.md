---
key: interact
name: 教学交互
when: 在聊天里给他一张能拖、能点的图，给已经写好的页面加练习题、记忆卡、交互
order: 50
tools: [add_practice, show_visual]
refs:
  evoui: {when: 写 show_visual 的 markup 前必读的语法与示例}
---
- `add_practice` 用于把练习题、记忆卡或动手交互写进页面（草稿直接显示在那一页里，他确认后才加进页面；不要说已经加好了）。
- `show_visual` 用于在聊天里直接展示一张**真正可操作**的 EvoUI 互动图示预览卡片（零写页；用户可手动点「插入当前页面」）。第一次写 `markup` 前，先用 `read_ref("interact/evoui")` 读写法。每次调用成功都会马上显示给他，所以只交完整的图，不要用它试语法。图只能由这个工具给他：不要自己在回答里写 evoui 代码块。
- 聊天里随口出题不用 `add_practice`；做复习卡走 `assess`，给某节配示意图用 `read_ref` 读 `edit-wiki/pages`。
