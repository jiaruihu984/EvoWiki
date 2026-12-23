# EvoUI：小程序（app）

`app` 是一个完整的 HTML 小程序，放在沙盒 iframe 里运行，是唯一能写 HTML 和脚本的节点。把概念画出来让人看懂的用 draw_visual；这里手写的是像小游戏一样的练习，翻面记忆的卡片用 `flashcards`，不要为它写 app。块的 `question` 写清用处，`fallback` 要能代替它（小程序 8 秒内没准备好或跑不了时显示在它下面）。

| 字段 | 说明 |
|---|---|
| `html` | 必填，1–60000 字的完整小程序：样式、标记和脚本都写在里面 |
| `height` | 初始高度（200–900 的整数，默认 420）；`evowiki.resize()` 可改成 200–1200 |
| `items` | 会回报的可评分项，0–40 个 `{"id", "label", "cell"}`：`id` 小写字母 / 数字 / `-` / `_`，1–32 字，不重复；`label` 纯文字（≤ 120 字）；`cell` 可选，只能用这一页给出的格子，回报的对错记作学习证据 |
| `id` | 可选，小写字母 / 数字 / `-` / `_`，1–32 字，块内唯一 |

一个块里最多一个 `app`；块的 40000 字上限不算 `html`。

小程序里能用的：
- 内联的 `<style>` 和 `<script>`（含 `type="module"`）、`data:` / `blob:` 图片、canvas、SVG、CSS 动画和 3D 变换。
- 外部的脚本、样式、字体只能从这三个 CDN 加载：`https://cdn.jsdelivr.net/`、`https://unpkg.com/`、`https://cdnjs.cloudflare.com/`。没有 `eval` / `new Function`（靠它们编译代码的库跑不起来）；不能 `fetch`、不能联网、不能用别的外部图片 / 字体 / 样式，数据都写在小程序里。
- 不能写 `<iframe>` `<object>` `<embed>` `<base>` `<meta http-equiv>`，不能用 `document.cookie`、`localStorage`、`sessionStorage`、`indexedDB`、WebRTC，不能碰 `window.parent` / `window.top`、改 `location`（这些词也不要当变量名）；弹窗、表单提交、跳转页面都会被拦下（跳走时小程序被移除，显示 `fallback`）。和页面打交道只通过 `window.evowiki`。
- 颜色用页面的变量，深色模式自动跟着变：`--viz-1`（蓝，主数据色）、`--viz-2`（橙）、`--known` / `--shaky` / `--gap`（绿 / 黄 / 红：对、半对、错）、`--text`、`--text-2`、`--bg`、`--surface`、`--line`、`--accent`。换主题时触发 `evowiki:theme` 事件（画布要重画），背景透明。
- `matchMedia("(prefers-reduced-motion: reduce)")` 为真时不放动画。最窄的窗格里内容只有约 238 像素宽，不能横向溢出。

`window.evowiki`（脚本一开始就能用）：
- `evowiki.ready()`：画好、可以操作了就调用一次。**必须调用**，否则 8 秒后页面显示 `fallback`，检查也不会通过。
- `evowiki.item(id, response, correct, hintUsed, latencyMs)`：读者完成了 `items` 里的一项。`id` 必须是声明过的；`response` 是作答（任意 JSON，≤ 2000 字）；`correct` 是 `true` / `false`，判不了写 `null`（只记下，不算分）；`hintUsed`、`latencyMs`（0–3600000）可选。同一项每次打开最多记 3 次，和上一次完全相同的回报会被跳过。
- `evowiki.summary({total, right, missed})`：一轮做完时调用一次（`missed` 是没做对的项的 `id` 列表），之后的回报算第二轮。
- `evowiki.save(progress)` 保存进度（任意 JSON，≤ 16000 字）；下次打开时 `evowiki.onInit(fn)` 的 `fn(progress)` 拿回它（没存过是 `null`）。
- 高度自动跟着内容走（200–1200）；`evowiki.resize(h)` 定成 `h` 像素。
- `evowiki.image(id)`：draw_visual 放进来的真实图片，Promise 给出能放进 `<img>` 的地址。
- 格式不对、项没声明、太大的消息会被丢掉；最多回报 500 条。

最小的例子：

```json
{"kind": "app", "id": "spin", "height": 300,
 "items": [{"id": "turn", "label": "把箭头转到 90°", "cell": "c1.interpret"}],
 "html": "<style>#a{transition:transform .3s;transform-origin:50% 100%}</style><svg width=\"120\" height=\"120\"><line id=\"a\" x1=\"60\" y1=\"110\" x2=\"60\" y2=\"20\" stroke=\"var(--viz-1)\" stroke-width=\"6\"/></svg><p id=\"t\">0°</p><button id=\"b\">转 30°</button><script>let deg = 0; const a = document.getElementById('a'), t = document.getElementById('t'); function show() { a.style.transform = 'rotate(' + deg + 'deg)'; t.textContent = deg + '°'; } document.getElementById('b').onclick = () => { deg = (deg + 30) % 360; show(); evowiki.save({deg}); if (deg === 90) evowiki.item('turn', deg, true); }; evowiki.onInit(p => { if (p) { deg = p.deg; show(); } }); evowiki.ready();</script>"}
```
