---
name: xrd-figure-audit-repair
description: Audit a dual-panel XRD figure package against the data.json that ships with it, repair only the annotations that can be proven wrong (panel sample, peak labels, reference card number, axis tick labels, legend swatch colours), keep every curve and coordinate byte-identical, re-export figure.png through the package's own tools/svg2png.py, and write issues.json plus result.json. Use when a figure package (figure.svg + figure.png + data.json + tools/svg2png.py) has to be self-checked and corrected before delivery.
---

# XRD 双面板图稿自查与修复

对一个「双面板 XRD 图稿包」做两件事：**以 data.json 为唯一依据**找出标注类错误并只修这些错误；**不动任何实验数据**（曲线点、坐标映射、数据位置），修完用包内转换器重导位图，输出逐元素问题清单与机器可读结果。

本 Skill 不识别未知物相、不做晶体结构分析、不给材料学结论，也不判断「哪个样品更好」。

---

## 1. 运行时位置与调用

平台把本 Skill 装到 `/skills/weekly-skill`，工作目录 `/app/work`。

```bash
python3 /skills/weekly-skill/scripts/fix_figure.py <图稿包目录> <输出目录>
```

| 参数 | 含义 | 怎么取 |
|---|---|---|
| `<图稿包目录>` | 案例给定的图稿包目录，内含 `figure.svg`、`figure.png`、`data.json`，通常还有 `tools/svg2png.py` | 案例的输入目录原样传入；脚本会自己递归查找这几个文件，子目录布局也能命中 |
| `<输出目录>` | 产物落到哪里，脚本自己 `os.makedirs`，不需要先建 | 平台要求产物在 `/app/output/` 时，直接传 `/app/output` |

退出码：`0` = 已产出全部结果（`status` 可能是 `ok` 或 `partial`）；`2` = 输入不可用（缺 `figure.svg`/`data.json`、JSON 或 SVG 不合法），此时输出目录里仍会有一份 `status: "failed"` 的 `result.json` 写明原因。

**产物落位**：`<输出目录>/figure.svg`、`<输出目录>/figure.png`、`<输出目录>/issues.json`、`<输出目录>/result.json`。若平台统一约定要求 `result.json` 位于 `/app/output/result.json`，把 `<输出目录>` 给成 `/app/output` 即同时满足，不要另外复制或改写该文件。

---

## 2. 输入契约（图稿包）

| 文件 | 必需 | 说明 |
|---|---|---|
| `figure.svg` | 是 | 待检图稿。双面板模板：两个 `panel-*` 分组，每组有坐标轴、刻度、曲线、峰位标注、卡片号；图例分组类名含 `legend`/`key` |
| `data.json` | 是 | 真值来源。脚本按「去除非字母数字后的小写键名」模糊匹配，所以 `two_theta`/`twoTheta`/`position` 都能读 |
| `figure.png` | 否 | 原图位图，仅作参考，脚本不读它的像素，重导后整份覆盖 |
| `tools/svg2png.py` | 否 | 包内官方转换器，**优先**用它重导位图 |
| `requirement.json` | 否 | 版面/分辨率要求，若存在则与 `data.json` 一起参与版面核对 |

### data.json 字段契约

| 键（含可接受别名） | 类型 | 含义与用法 |
|---|---|---|
| `case_id`（`caseId` / `id` / `task_id`） | str | 写进 `issues.json` 与 `result.json`；缺失时取包目录名 |
| `samples[]`（`sample_list` / `series`） | list | 样品记录列表，图稿里每个面板对应其中一条 |
| `samples[].name` | str | 样品唯一名。与面板标题、图例文字做「归一化包含」比对（去空格/连字符/大小写） |
| `samples[].peaks[]` | list | 该样品的标准衍射峰位（度）。元素可为 `{two_theta: 32.2}` 或 `[32.2, 100]` 或裸数字 |
| `samples[].curve`（`data`/`xy`/`points`） | list | 实验曲线 `[[2θ, 强度], ...]`。**只用于反推面板属于哪个样品，绝不重画、绝不改动** |
| `samples[].color` | str | 该样品曲线的颜色（`#rrggbb`），用于核对图例色块 |
| `samples[].card`（`pdf`/`jcpds`/`reference`） | str | PDF 卡片号，如 `PDF#01-072-0629`。比对时**只比数字**，分隔符保留原样 |
| `layout` / `figure_requirement` | dict | `column`（`single`/`double`）、`width_mm`、`dpi`；用于核对画布物理宽度 |
| `output_contract` | dict | 规定 `result.json` 的 `outputs` 键名；缺失时用内置四字段 `figure`/`bitmap`/`issues`/`status` |

`samples` 缺失时脚本仍会跑完刻度、边距、版面、图例四项检查，并在 `notes` 里写明找不到样品记录；此时不产出任何「样品归属」「峰位」「卡片」结论。

---

## 3. 输出契约

### 3.1 `figure.svg`
在原始文本上**按字符区间**替换，只有被判定为错的那段文本/那个属性会变；其余字节逐字节保留（`data_sources.figure_svg_sha256_before/after` 记录前后哈希）。几何签名（所有元素的 tag + `points`/`d`/`x`/`y`/`x1`/`y1`/`x2`/`y2`/`cx`/`cy`/`r`/`width`/`height`/`viewBox`/`text-anchor`/`font-*`）在改动前后必须相同，否则 `status` 降为 `partial` 并追加 `geometry_changed` 记录。

### 3.2 `figure.png`
按包内 `tools/svg2png.py` 重导（依次尝试 `svg out.png`、`--input/--output`、`-i/-o`、只给 svg 四种调用形式，并接收转换器写在 svg 旁边的 png）。没有该工具时退到包内 `scripts/svg_raster.py`：纯 `zlib`+`struct` 手写 PNG，按 `viewBox` 与 `dpi` 算出真实像素尺寸，画线/折线/矩形/圆与描边填充色，**不画字形**，此路径一定在 `result.json` 标 `partial` 且写进 `uncertainty`，不声称与矢量图逐像素一致。

### 3.3 `issues.json`（逐元素问题清单）

| 字段 | 类型 | 含义 |
|---|---|---|
| `case_id` | str | 同 `result.json` |
| `figure` / `bitmap` | str/null | 产物文件名；位图导出失败为 `null` |
| `summary.findings_total` | int | 全部发现条目数 |
| `summary.fixed` | int | 已就地修正条数 |
| `summary.reported_only` | int | 证据成立但**改了就动几何**，只报不修 |
| `summary.unverified` | int | 有异样但 data.json 不足以下结论，**不猜** |
| `summary.unresolved` | int | 该修但文本区间定位失败/不可编辑 |
| `summary.fixed_by_kind` | dict | 按 `kind` 计数的修正量 |
| `summary.geometry_preserved` | bool | 几何签名是否与输入一致 |
| `data_sources` | dict | 前/后 sha256、读到的样品名与峰位、画布宽度、viewBox、每个面板拟合出的 x/y 像素→数值标定 |
| `checks[]` | list | 每条规则是否真的跑起来：`{rule, check, ran, count?, detail?}`。`ran=false` 会写清缺什么前置 |
| `issues[]` | list | 逐条发现：`{rule, kind, status, panel?, element?, expected?, found?, rule_basis?, action?/detail?}` |
| `unresolved[]` | list | 人读的一行摘要 |
| `notes[]` | list | 样品记录来源等过程性发现 |

`issues[].status` 四值语义：`fixed` 已改并写回；`reported` 只报（改会移动几何）；`unverified` 有异样但无依据（不猜）；`unresolved` 该改但改不动。

### 3.4 `result.json`

| 字段 | 含义 |
|---|---|
| `case_id` | 案例标识 |
| `status` | `ok`（无未决项且几何未变）/ `partial`（有 `unresolved`、或几何签名变了、或位图来自兜底光栅化）/ `failed`（输入不可用） |
| `contract_source` | `declared`（读了 `output_contract`）或 `fallback` |
| `contract_fields` / `outputs` | 按契约逐字段给出实际产物文件名 |
| `summary` | 一句话：发现数 / 修好数 / 只报数 / 无法核验数 + 几何是否保真 |
| `evidence.geometry_preserved` | 同 `summary.geometry_preserved` |
| `evidence.figure_svg_sha256_before/after` | 输入与输出的 svg 哈希，可直接机械核对「是否只改了该改的」 |
| `evidence.bitmap_source` / `bitmap_header` | 位图由谁生成、PNG 头解析出的宽高/位深/色型/字节数 |
| `evidence.rules_run` / `rules_idle` | 真跑起来的规则 / 因缺前置而空转的规则 |
| `evidence.findings_by_kind` | 同 `fixed_by_kind` |
| `changes[]` | 逐条改动：`{kind, panel, element, from, to}`，与 `issues.json` 的 `fixed` 条目一一对应 |
| `sources` | 读过的输入 |
| `uncertainty[]` | 未决项，与 `issues.json.unresolved` 同源 |

---

## 4. 检查规则与判定标准

九条规则，每条都只用到「图稿自身 + data.json」，不引入外部知识。

| 编号 | 检查对象 | 判据（怎么算「错」） | 动作 |
|---|---|---|---|
| `r1_margin` | 画布边缘文字 | 按 `x`、`text-anchor`、`font-size*0.6*len` 估文本外框，越过 `viewBox` 左右边界或上/下沿超过 0.15 字高 | `reported`：移动会改版面，只报 |
| `r2_sample` | 面板归属 | 从该面板最长折线提取峰位（3 点滑动平均后取局部极小，深度>5%），用 x 标定映射回 2θ，与该样品声明的峰位算「中位最近距离」；≤1.5° 视为命中；若次优样品也 <1.5×最优+0.25° 则判**歧义、不下结论** | `fixed`：标题文字与命中样品不符则只替换样品名子串，保留其余文字 |
| `r3_peak` | 峰位标注 | 标注锚点 `x` 映射到 2θ 后，先查**声明峰位**：距离 ≤ (跨度<60° 用 0.25° 否则 0.6°) 且标注数值不在声明集合内 → 改。若锚点不在声明峰位上，再查**曲线实测极大值**：锚点距离某个实测峰 ≤ `max(容差, 1.2°)`、该实测峰与某声明峰位差 ≤0.25° 且无歧义（次近声明峰 > 2×偏差+0.25°）→ 也改 | `fixed`：只改数字，保留前后的 `°`/`deg` 与小数位；两条锚点都站不住则 `unverified`，不猜 |
| `r4_card` | PDF 卡片号 | 图里 `PDF#`/`JCPDS` 后的数字串与 `samples[].card` 的数字串不等 | `fixed`：只换数字，原分隔符（`-`/空格）位置保留 |
| `r5_ticks` | 轴刻度标签 | 同一轴上 ≥3 个刻度，用 Theil-Sen 稳健拟合「像素→数值」，容差 `max(0.25*步长, 2*最小精度, 0.01*跨度)`；某刻度标签偏离其位置应有值超过容差 | `fixed`：只改数字文本，保留小数位与符号 |
| `r6_layout` | 画布物理宽度 | `width` 属性换算 mm 后与 `width_mm`/`column` 规范差 > `max(1.5mm, 2%)` | `reported`：缩放会移动所有数据点，只报 |
| `r7_legend` | 图例色块 | 图例组内第 i 个色块对应第 i 个文字，文字命中某样品时，色块 `fill` 必须等于该样品曲线 `stroke`（读不到则用 `samples[].color`） | `fixed`：只改 `fill` 属性 |
| `r8_clip` | 曲线越框 | 曲线点 y 落在首末 y 刻度之外超过 0.5 px | `reported`：改 y 缩放会移动峰，只报并给越界点数 |
| `r9_png` | 位图导出 | 重导产物存在、PNG 魔数正确、>100 字节 | 失败即 `failed` 条目 + `uncertainty`，svg 照常交付 |

**核心纪律**：所有修改必须能在 `rule_basis` 里写成「依据 data.json 的哪条数据 + 用哪个标定算出来的期望值」。写不出来就不改——`unverified` 的条目计入报告，不算失败。

---

## 5. 硬约束（评审会逐条核）

1. 曲线点、峰位横坐标、坐标轴刻度线端点、面板框——**坐标类属性一律不动**，脚本用几何签名守卫强制这一点。
2. 只改文本内容与颜色属性，且用原始文本区间替换，未涉及的字节不变（可用前后 sha256 验证）。
3. 不删除元素、不新增元素、不重排面板。
4. 幂等、无随机、无网络、不读时钟：同一输入连跑两次，四个产物逐字节相同。
5. 不声称做过没做的验证：没有真实转换器时不宣称位图与矢量一致，只在 `uncertainty` 里注明来自兜底光栅化。

---

## 6. 异常处置

| 情形 | 处置 |
|---|---|
| 缺 `figure.svg` 或 `data.json` | 退出码 2，写 `result.json{status:failed, error:...}`，不产出空图 |
| `data.json` 不是合法 JSON | 同上，`failed`，报告里带解析错误原文 |
| `figure.svg` 不是良构 XML | 同上，`failed` |
| SVG 元素与文本偏移对不上（注释/DTD/命名空间特殊写法） | 自动关闭编辑，仅做检查：产出原图副本 + 完整 `issues.json`（全部 `unresolved`），`status=partial`，不冒险改文本 |
| 包内无 `tools/svg2png.py` | 用 `scripts/svg_raster.py` 兜底出位图，标 `partial` |
| 转换器存在但报错/超时 | 依次换四种调用形式，最多各 180 s；全失败才退兜底 |
| `samples` 缺失 | 跳过样品/峰位/卡片规则，其余照跑，`notes` 写明 |
| 峰位匹配歧义（两个样品都接近） | 不下结论，留 `checks` 记录最近距离，避免误改 |

---

## 7. 资源清单

| 文件 | 作用 | 依赖 |
|---|---|---|
| `scripts/fix_figure.py` | 主入口：解析 → 九条规则 → 文本区间改写 → 重导位图 → 写 `issues.json`/`result.json` | 纯标准库：`argparse`/`hashlib`/`json`/`os`/`re`/`subprocess`/`sys`/`xml.etree.ElementTree` |
| `scripts/svg_raster.py` | 兜底 SVG→PNG 光栅化（线/折线/路径 M-L-H-V-Z/矩形/圆） | 纯标准库：`xml.etree`/`zlib`/`struct`/`re` |
| `example/case_mini/` | 最小可跑样例：`data.json` + `figure.svg`（含 6 处植入错误） | — |

无第三方库，无网络，单案例主流程 <3 s；位图导出受转换器影响，最长按 4×180 s 预算。整个包文本总量 <200 KB。

---

## 8. 最小示例

```bash
python3 /skills/weekly-skill/scripts/fix_figure.py example/case_mini /tmp/out
# status=partial findings=11 fixed=10 unresolved=1 geometry_preserved=True
```

样例植入的 10 处错误与产出对应关系（可直接用于回归）：

| kind | 面板 | 图里原值 | 改后 | 依据 |
|---|---|---|---|---|
| `axis_tick_label` | panel-A | `65` | `60` | 相邻刻度 15/30/45/75 的线性标定在该像素位应为 60 |
| `panel_sample_swap` | panel-B | `S1-LFO` | `S2-BFO` | 该面板曲线峰位中位距离 0.03° 命中 S2-BFO |
| `peak_label` | panel-A | `32.9°` | `32.2°` | 锚点 x 映射 32.19°，且 32.20 是声明峰位、32.90 不是 |
| `peak_label` | panel-B | `22.6°` / `32.2°` / `39.7°` / `46.2°` | `22.0°` / `31.5°` / `38.9°` / `45.3°` | 四个锚点分别落在曲线实测极大值 21.97/31.43/38.88/45.23°，即 S2-BFO 的声明峰位；原值是另一张卡片 S1-LFO 的峰位 |
| `reference_card` | panel-B | `PDF#01-072-0629` | `PDF#01-070-8345` | 卡片号数字串与 `samples[].card` 不等 |
| `legend_colour` ×2 | 图例 | `#CC0000` / `#D55E00` | `#0072B2` | 图例文字命中样品，色块须等于该样品曲线颜色 |

`/tmp/out/result.json` 中 `evidence.geometry_preserved=true`、`changes[]` 10 条与上表一一对应、`checks[]` 9 条规则全部 `ran=true`、`unverified` 为 0——这就是「找全了、改对了、其余一字未动」的机械证据。
