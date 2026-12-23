# EvoUI：图表

有配图流程时（默认），write_block 不收带 `chart` / `plot` 的块：画图走 draw_visual；下面是没有配图流程时的写法。

| kind | 字段 | 说明 |
|---|---|---|
| `plot` | `xmin` `xmax` `ymin` `ymax`（数字）、`grid`(bool)、`height`(160–420)、`items`、`legend`：`[{"label","tone"}]` | 坐标平面：向量、几何、时序图、递归树（evoui/chart） |
| `chart` | `chart`("line"/"area"/"bar"/"scatter"/"pie")、`data`（表达式，结果是对象数组）、`x`（字段名）、`series`：`[{"key","label"}]`（至少 1 个；pie 只能 1 个）、`x_label` `y_label` `caption`（模板）、`y_min`（数字）；可选 `stack` `curve` `gradient` `hover` `visible_points` `annotations` `donut`（evoui/chart） | 图表；scatter 的 x 字段要是数字；pie 用 x 字段做名称、series 的字段做数值 |

- `"line"` 折线、`"area"` 面积（折线下面填色）、`"bar"` 柱状、`"scatter"` 散点、`"pie"` 饼图。
- `stack`（bool，bar / area）：多个系列叠起来（柱子叠成一根，面积一层叠一层），y 轴按叠起来的总数。用于「总量由几部分组成」。
- `curve`（line / area）：`"linear"`（默认，折线）、`"smooth"`（平滑曲线，不会冲过数据点）、`"step"`（阶梯：值保持到下一个点才跳，
  用于分段计费、离散状态）。
- `gradient`（bool，area）：面积从上到下渐渐变淡。
- `hover`（line / area / bar）：一个数字 state 的名字（初值写 -1）。读者把鼠标移到图上（或聚焦图后按 ← →）时，它等于最近那个
  数据点在 `data` 里的序号，离开时变回 -1。图上会显示竖线和提示框（这一点的 x 和每个系列的值）。用它让图外的大数字或说明跟着悬停的点变（`h < 0` 时显示最新值）。
- `visible_points`（line / area / bar，整数 ≥ 3）：数据点比它多时，一次只显示这么多个（先显示最后的），其余拖动查看。用于很长的时间序列。
- `annotations`（line / area / bar，最多 8 个）：`{"x": 表达式, "label": 模板, "tone"}` 在这个 x 画一条竖的虚线（x 写 `data` 里
  某个点的 x 值；是数字且没有点的 x 等于它时，当作序号），`{"y": 表达式, "label", "tone"}` 画一条横的虚线（如目标线、平均值），
  标签在右端。用于标出关键时刻、阈值。
- `donut`（bool，pie）：环形图，中间显示合计；悬停扇区或图例时这块突出、中间显示它的名称和占比。

`plot.items` 每项 `{"shape": ..., ...}`，shape 有 arrow segment point polyline rect circle text label，坐标都是数据坐标（可以是表达式），颜色用 `tone`。时序图：竖的虚线 `segment` 当参与方，`arrow` 当报文；plot 保持 360 × `height` 的比例。
