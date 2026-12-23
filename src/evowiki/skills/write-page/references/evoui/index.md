# EvoUI 索引

看懂（把看不见的画出来、动手看到变化）走配图 / draw_visual 流程，不要自己写块来画概念。练熟、辨析和轻量补充（时间线、计算器、「深入一点」）用下面的（正文默认不出选择题）：
- EvoUI 块用节点拼：闪卡、先遮后揭、拼句、数字输入加条件反馈、翻页、计时、播放器、选择路线这些学习节点，或者状态 → 控件 → chart 或 plot → 实时读数。

EvoUI 块是声明式 JSON，渲染器只认识列出的节点。写块之前用 read_ref 读 evoui/core（通用写法，读一次），再读你要用的那一类（每类带它的模板）：
- evoui/chart：chart / plot 的写法（有配图流程时 write_block 不收带它们的块，画图走 draw_visual）；参数实验室、计算器模板
- evoui/flashcard：闪卡
- evoui/timeline：时间线、「深入一点」；情景切换 + 时序图
- evoui/reveal：先遮后揭、分步揭开例题、动效、计时；限时练习
- evoui/player：播放器；步骤动画、播放参数扫描
- evoui/practice：拼句、自己算一个数、翻页练习、选择学习方式
- evoui/quiz：选择题（仅当学习者明确要求加选择题时读，正文默认不用）
- evoui/app：小程序（app）的写法
- evoui/progress：进度和作答结果
