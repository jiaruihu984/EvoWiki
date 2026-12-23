# EvoUI 块的通用写法（core）

一个交互块是一个 JSON 对象。它不是 HTML，也不能含脚本；渲染器只认识下面列出的节点和表达式（唯一的例外是
沙盒里的小程序 `app`，见 evoui/app）。
所有文字都按纯文字显示（写 `<b>` 就会原样显示成 `<b>`）。不合规则的块不会被放到页面上。

## 块

```json
{"type": "evoui", "title": "标题", "question": "这个交互的用处：解决的理解障碍 / 要练熟的东西 / 回答的学习问题",
 "state": {"名字": 初始值},
 "derived": {"名字": "表达式"},
 "body": 节点,
 "fallback": "渲染不了时显示的一段文字",
 "probes": [{"set": {"名字": 值}}]}
```

- `state`：读者能改的值（数字、字符串、布尔、对象）。只能被控件改。名字用字母、数字、下划线或汉字，
  不能和内置函数同名。
- `derived`：由 state 和其他 derived 算出的值，按书写顺序计算，只能用前面已经有的名字。
- `fallback`：一段完整的纯文字，渲染不了时（或读者的环境不支持时）代替整个交互，要把结论讲清楚。
- `probes`（可选）：检查用的试操作：「把这些 state 设成这些值之后，块里的文字或图应该变」。不写时，系统给每个控件各试两个值
  （最小和最大、第一项和最后一项、开和关），所以每个控件都要真的影响块里显示的东西。
- 除 `probes` 外所有字段都必填（`derived` 可以是 `{}`）。不能有表里没列的字段。

## 节点

每个节点是 `{"kind": "...", ...}`。「模板」是可以带 `{表达式}` 的文字。

布局：

| kind | 字段 | 说明 |
|---|---|---|
| `box` | `children`、`gap`(0–4)、`border`(bool)、`tone`("plain"/"surface") | 竖排容器；surface 是浅底卡片 |
| `row` | `children`、`gap`、`justify`("start"/"between"/"center"/"end")、`wrap`(bool) | 横排容器 |
| `grid` | `children`、`columns`(1–4)、`gap` | 网格；很窄时 3、4 列自动变成 1 列 |
| `grid-item` | `children`、`span`(1–4)、`gap`、`border`、`tone`("plain"/"surface") | 网格里占几列的一格 |
| `divider` | （无） | 分隔线 |

文字：

| kind | 字段 | 说明 |
|---|---|---|
| `text` | `text`（模板）、`size`("sm"/"md"/"lg")、`weight`("normal"/"medium"/"bold")、`tone` | 一段文字 |
| `title` | `text`（模板）、`size`("md"/"lg"/"xl"/"2xl")、`tone` | 大号数字或结论（等宽数字） |
| `caption` | `text`（模板） | 小号灰字：说明、数值的名称 |
| `badge` | `text`（模板）、`tone` | 小标签（随状态变的结论标签） |
| `math` | `tex`（LaTeX，纯文字，不是模板）、`display`(bool，单独一行) | 公式；只写不变的公式，变化的数用 text |
| `icon` | `name`、`tone` | 小图标：`arrow-down` `arrow-up` `arrow-left` `arrow-right` `check` `cross` `dot` `plus` `minus` `info` `warning` |
| `table` | `columns`（列名）、`rows`、`caption`（模板） | 表格；`rows` 是行的数组（每行每列一个模板），或一个算出 `[[…], …]` 的表达式（只显示前 200 行） |

控件（`bind` 是 state 名）：

| kind | 字段 | 说明 |
|---|---|---|
| `slider` | `bind`（数字）、`min`、`max`、`step`、`label`（模板） | 滑块 |
| `input` | `bind`（数字）、`min`、`max`、`step`、`label` | 数字输入框，输入会夹在 min–max 之间 |
| `choice` | `bind`、`options`：`[{"label": "...", "value": 值}]`、`style`("segmented"/"buttons") | 分段选择或一排预设按钮 |
| `select` | `bind`、`options`、`label` | 下拉选择（选项多时用） |
| `toggle` | `bind`（布尔）、`label` | 开关 |
| `checkbox` | `bind`（布尔）、`label` | 勾选框 |
| `button` | `label`（模板）、`set`：`{"state 名": 表达式}`、`tone` | 按一下把几个 state 设成这些值（预设、重置、下一步） |

逻辑和图：

| kind | 字段 | 说明 |
|---|---|---|
| `if` | `cond`（表达式）、`then`（节点）、`else`（节点或 null） | 条件显示 |

图和测验等学习节点：`chart` `plot`（evoui/chart）、`timeline` `deep-dive`（evoui/timeline）。`chart` / `plot` 是画概念的图：有配图流程时（默认），write_block 不收带它们的块，画图走 draw_visual。

字段写在各自的类别参考里，写到哪个就读哪个：`quiz`（evoui/quiz）、`flashcards`（evoui/flashcard）、`reveal` `animate` `transition` `celebrate` `timer`（evoui/reveal）、`player`（evoui/player）、`sentence` `pager` `route`（evoui/practice）、`app`（evoui/app）。

自绘图和循环（用来画概念的是 draw_visual，这里是节点本身）：

| kind | 字段 | 说明 |
|---|---|---|
| `svg` | `viewBox`("0 0 640 300")、`children`（图形）、`tween`（ms） | 里面每项 `{"el": "rect", "x": "{i*5}", "width": 9, "fill": "{i<3?'blue':'gray-soft'}", "click": {"状态": 表达式}, "drag": {"状态": "clamp(mx,0,9)"}}`；`el` 是 path rect circle ellipse line polyline polygon text image g node arrow plot；也可以放 `each`、`if`；必填：rect `width` `height`，circle `r`，ellipse `rx` `ry`，path `d`，polyline / polygon `points`，text `text`，image `src` `width` `height`，arrow `x1` `y1` `x2` `y2`，node `width` `height` |
| `each` | `in`（表达式，结果是列表）、`as`（默认 d）、`index`（默认 i）、`children` | 每项一份 `children`，放在 box、row 或 svg 里都行；不能放带状态的学习节点（flashcards、reveal、timer、player、sentence、pager、route、app、quiz） |

`box` `row` `grid-item` 还可以有 `background` `width` `height` `flex` `radius` `padding` `color`（样式，可以是表达式），`align`（"start"/"center"/"end"/"stretch"）、`clip`(bool)、`click`（`{"state 名": 表达式}`，点一下把 state 设成这些值，写法同 `button` 的 `set`）。`text` 还可以有 `color`、`align`（"start"/"center"/"end"）、`rich`(bool，`**粗体**`)；`caption` 可以有 `align`。

`tone` 只能是 `"default"` `"secondary"` `"accent"` `"success"` `"warning"` `"danger"`（box / grid-item
只能是 "plain" / "surface"）。不能写颜色值，也不能是模板。

## 表达式

- 字面量：数字、`"字符串"`、`true` `false`、数组 `[a, b]`、对象 `{k: v}`（键不加引号）。
- 名字：state 和 derived 的名字。
- 运算：`+ - * / % **`、`== != < <= > >=`、`&& || !`、`条件 ? a : b`、`a.b`、`a[i]`。
- 箭头函数：`x => 表达式`（`fold` 用 `(acc, x) => 表达式`），只能直接写在函数调用的参数里。
- 函数：`sin cos tan asin acos atan atan2 sqrt hypot abs sign min max clamp lerp remap round floor ceil exp log log2 log10 pow rand`、常量 `PI`；
  `fmt(x, 位数)`（保留小数的字符串）；`range(n)`（0..n-1）；`map(数组, f)`；`filter(数组, f)`；`fold(数组, 初值, f)`；`sum(数组)`；`slice / concat / reverse / sort / join / str / indexOf / has`；`put(数组, i, 值)` `swap(数组, i, j)` `repeat(值, n)`（返回新数组）；`remap(x, a, b, c, d)`；`rand(i)`（同一个 i 永远给同一个 0–1 的数）；`arc(cx, cy, r, 起角, 止角)`（给 svg 的 path 当 `d`）；
  `iterate(n, 初值, f)`（返回 `[初值, f(初值), f(f(初值)), ...]` 共 n 项）；`len(数组)`；`deg2rad(度)`。
- 不能访问任何别的东西（没有 window、document、网络）。
- 读者那边有安全检查，不通过就只显示 fallback（检查结果会说哪里不行）：`iterate` / `fold` 的表达式里不能有字符串；值里有文字的名字只能写
  `名字.字段`、`名字[0]`，不能传给 `map` / `iterate` / `fold`，不能用变量下标（只含数字的数组可以，如 `map(range(5), i => dx[i] * dy[i])`）；所以选项值能用数字就用数字。
- 块被拒时换一种写法继续计算；换不出来就不要把结果写成死数字冒充在算：算不了的部分用文字讲。

## 上限

以下为校验器硬上限：一个块最多 400 个节点、嵌套 16 层、32 个 state、48 个 derived、6 个 probes；单个表达式或模板最多 500 字，纯文字字段最多 600 字（`title` ≤ 120、`question` ≤ 300、`fallback` ≤ 1500）；
`choice` / `select` 1–8 个选项；`plot` 最多 60 项；`timeline` 至少 2 项；`deep-dive` 至少 1 个子节点；各学习节点的数量上限写在它们的类别参考里；整个块 JSON 不超过 40000 字（不算 `app.html`）；一个块最多一个 `app`，其 `html` 最多 60000 字、`items` 最多 40 项。

## 写好一个交互的规则

1. 一个交互只做一件事（练熟一项内容、分清一组易混点，或一个轻量补充），数字要真实合理。
2. 有控件的块，控件要真的改变显示的内容，并给出随状态变化的反馈或结论（用 `if`、条件表达式或 `badge`）；检查结果里有试操作后的
   屏幕读数，拿它核对块和正文写的结论。
3. 模板只看结构，内容、数字和题目全换成这一页的；模板里的 `cell` 只是占位，换成这一页给出的格子，没有就不写。
