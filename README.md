# 抖店商品图自动处理

员工把商品原图平铺放进 `D:/ange_doubao_workspace/商品素材库/<商品编码>/01_原始资料/`，服务自动发现并依次完成：
图片缩略图 → 一次视觉调用做分类选图 → 单链路生图（Seedream 一次生成原比例成品 → 程序指标 + 豆包视觉自检最多修改 3 次 → 识图给 1:1/3:4 裁切框 → 本地裁切、缩放与后处理，同款内最多 3 路并发）→ 排版 → **自动归档** → 飞书送审；
验收通过后先按商详命名复制到该款的 `03_成图/`（00_新建文件夹/主图/主图3x4/白底图/规格图/细节图/细节图3x4/模特尺码图/模特尺码图3x4/水洗标），任务显示“已完成·可复核”，人工复核时标为不合格的图会移出成图并局部重做。

`scripts/console.py` 是唯一常驻 Web 入口（固定 8765）：队列、成品总览、逐图审核、执行器与账号设置
都在同一个面板里。执行器运行在控制台进程内（后台线程），不再拉起 `run.py` 子进程，也不再用 PID/心跳/停止标记文件；`scripts/run.py` 仅保留为独立调试 CLI（不启动 HTTP）。自动处理默认关闭，可在面板里打开。

设计文档：`docs/superpowers/specs/2026-12-01-商品图自动处理链路-design.md`

日常操作、配置项与依赖清单见 `抖店商品图自动处理-使用说明-v1.6.17.md`。

## 目录约定（单品）

```
<商品编码>/
  00_说明/                    模板自带说明与机器可读规则
  01_原始资料/                用户唯一要管的目录：全部原图，平铺，只读
  02_图片处理/
    01_识别/                  识别清单_<批次>.json
    02_已分类/<用途>/         main/white_bg/detail/wash_label/model_size/spec/unknown 的中文目录副本
    03_待审核/                预留
    04_加工中间/缩略图/       1280px 缩略图，只给视觉模型看
    05_审核记录/              预留
  03_成图/                    验收通过后自动按商详顺序归档的成品；人工复核可标不合格后移出
    00_新建文件夹/            原图同比例不裁剪版：每色主图/细节图/水洗标各一张；主图为去原后缀的透明背景 PNG（<原文件名去后缀>.png），细节图/水洗标保留原文件名；单链路原比例成品单独经内置 ESPCN 超分到长边 4096
    主图/                     01_组合图.png、02_<颜色>.png（单色为 01_主图.png）
    主图3x4/                  与主图同名同序的 3:4 成品（透明背景 PNG 900×1200；由识图裁切框从未超分原比例成品直接裁切缩放，含多色组合图）
    白底图/                   白底图.png（透明背景 PNG）；多色为 白底图_<主推色>.png
    规格图/                   <颜色>.jpg；单色为 规格图.jpg
    细节图/                   01_细节图.jpg、02_细节图.jpg…（1200×1200）
    细节图3x4/                与细节图同名同序的 3:4 成品（从未超分原比例成品按框裁切缩放至 900×1200，再按 detail 标准上下加纯白留白）
    模特尺码图/               尺码图.jpg（1000×1000，1:1）
    模特尺码图3x4/            尺码图.jpg（750×1000，3:4）
    水洗标/                   01_水洗标.jpg（Seedream 美化，1200×1200，文字原样保留）
  04_存档/驳回/<批次>/        每次不合格重跑前保留 refined/layout/preview
  04_存档/不合格/<批次>-r<轮次>/  人工复核标为不合格的成品（保留 03_成图 相对结构）
  05_日志/<批次>.json         每步追加审计（intake/materialize/brand_check/generate/layout/size_chart/review/auto_archive）
```

旧版归档目录 `新建文件夹/`、`抖音/` 不再写入；已存在的文件保持原样，不迁移、不删除。
`_通用图/` 在库根，flat 扫描时跳过下划线目录，不参与单品处理，也不会复制进款目录。

## 链路

1. `intake`：图片生成 1280 长边缩略图；psd/pdf 等记入 skipped，原件不动。
2. `classify`：缩略图交给豆包做一次视觉调用，输出每张图的用途、是否有背景、品类、材质、颜色分组；
   仅近重复连拍图在这一步去重（同色同衣、几乎同一角度与构图），只保留最好的一张，其余记入 `duplicates`
   不参与后续处理；不同角度/朝向、平铺/挂拍、不同颜色都不算重复，多色款每个颜色至少保留一张主图。
   模型的重复判定还要经过代码的图像相似度复核（dHash + 颜色缩略图差），明显不同角度或颜色的重复判定会被拒绝；
   校验失败（含重复判定不可靠、不同颜色共用主图等）带反馈重试 1 次，仍失败直接报错，不猜。
3. `materialize`：按用途把原图复制到 `02_已分类/`（重复图只记录、不复制），
   并写 `01_识别/识别清单_<批次>.json`。
4. `brand`：选图校验通过后、进入精修前，把细节图与工作区品牌商标库交给豆包识别是否命中受限品牌；
   仅对命中且带标志的**那几张细节图**启用提示词避让（不裁切参考图，由提示词要求保持构图、
   把带品牌标志的纽扣呈现为无标识素面纽扣），不抠图；未命中的细节图流程不变。识别调用失败或输出无法解析重试 1 次，
   仍失败则本款失败，避免漏检后继续展示品牌标志。
5. `single_pass`（单链路生图，入口 `deps.generate_fn`）：同款内最多 `doubao.parallel_tasks`（默认 3）个
   Seedream 会话并发，每张原图独立完成全流程，单图失败写入 `failures.json` 不影响同款其他图片。
   每张原图（每色主图、每张细节图、每张水洗标）先由 Seedream **一次生成原比例成品**（最高像素输出，提示词要求保持
   原图比例与取景、禁止调用工具/写程序/任何后续处理）；生成时附带对应原图，多色非主推色主图再把主推色原比例成品
   作为版型基准图，只锁定版型、轮廓、姿势与构图，颜色、纹理、部件结构及商标、logo、三角标、印花、文字等均以本颜色原图为准，版型基准上有而本颜色原图没有的商标或图案禁止复制；命中的品牌细节图只走提示词避让（不裁参考图、不抠图）。主图提示词要求模型
   直接输出透明背景 PNG（RGBA，主体外 alpha=0），全程保留 alpha；细节图仍为纯色背景、水洗标仍为白底，不做透明背景改造。
   随后对原比例成品做颜色锚定（仅成品与参考图都有真实透明通道时按 alpha>0 主体锚定，否则原样返回）、程序指标验收
   （主图原比例只查可读/曝光/高光，不拦截不透明输出；细节图查曝光/高光/四角/色偏/ΔE/纹理；水洗标查可读与长边）
   和豆包视觉自检（`verify.visual_check`，默认开，按 `visual_check.md` 检查材质、部件数量（含拉链挡布/拉头/拉片）、缝线、版型、
   背景与多色版型一致性，禁止把版型基准上的商标/logo/三角标/印花复制到本颜色原图没有的位置，严格防止一只衣袖变成两只这类部件复制）；自检不通过带具体原因反馈重做，最多修改 3 次
   （含首次共 4 次生成），仍不通过记该图失败日志并继续其他图；自检结果无法解析重试一次后记失败。
   自检通过后由识图模型基于长边 1280 预览决定 `crop_1x1` / `crop_3x4` 裁切框（`prompts/crop_plan.md`），程序按
   `aspect=原图宽/高` 校验并做中心外扩/夹回校正；规划失败重试一次，仍失败保留该图原比例成品并记 `stage="crop"` 失败。
   裁切与后处理：直接从**未超分**的原比例成品按框裁出 1:1 / 3:4 并 LANCZOS 缩放到 1200×1200 / 900×1200；只有裁切块
   小于目标、确实需要放大时，才对该裁切块调用 ESPCN（不足由 Lanczos 补足）；原比例归档则单独走 ESPCN 超分到
   长边 4096 落 `vdir/uncropped/<主图去后缀>.png`（细节图与水洗标仍沿用原文件名）；主图只对 RGB 走 ESPCN、alpha 同步放大，
   仅做可读性与长边检查（不调用模型）。程序不再内置抠图/掩膜/去背景：主图透明背景由提示词直出，1:1/3:4 裁切全程保留
   alpha（模型返回不透明图也照常归档，不拦截）；细节图留白（`pad_detail_image`）、水洗标 contain 到 1200×1200 白底等
   后处理都在最终目标尺寸完成。
   1:1 主图产出后本地派生白底图（主推色）、规格图（每色）与多色组合图（1:1 及对应 3:4）；派生渲染异常按该主图失败
   处理并清理其 1:1/3:4/派生文件，保留原比例成品。多色款分两阶段：先跑主推色主图、全部细节图与水洗标，再跑其余颜色
   主图（把主推色原比例成品作版型基准图，仅约束版型/轮廓/姿势/构图；商标、logo、印花、文字等只按本颜色原图，主推色失败时降级为无版型参考并在报告里说明）。
   `only`（局部重跑/驳回）只重跑指定原图并合并失败记录；`reuse`（续跑）复用已有完整成品，只补缺失的图。
   所有主图/细节图提示词硬约束走线与拉链保真：暗线/藏线不得改成明线/亮线/撞色线，车线颜色、针距、粗细与数量不变；
   拉链外侧挡布/门襟布与拉头/拉片不得省略，拉链头/拉片上的图案、字母、数字、刻纹原样保留。
6. `layout`：细节图按版本各出一张 1200×1200：按画面中心裁 1:1（不再做主体分割取景或本地统一背景色，细节图背景由
   Seedream 按 `#EFEFEF`（可配置）生成）并默认上下各留 10px 纯白边 + 可配置文字水印（默认留空不加水印）。
   `detail3x4`：单链路从原比例成品按 3:4 框裁切并缩放至 900×1200 后，直接按 1:1 同一 `detail` 留白标准在上下
   加纯白留白边（默认各 10px），落 `vdir/detail3x4/`；不从 1:1 细节图派生。
   `size_chart`：分类为 `model_size` 的原图交给豆包读成表格 JSON，校验后用 Pillow
   按内嵌精简模板（`scripts/pipeline/size_chart.py` 的 `TEMPLATE`，版式取自客户 PSD：
   MODEL / 模特信息 / 小美胶囊 / 两行模特数据 / 【选择尺码】/ 黑底表头与隔行浅灰表格 / 底部提示）
   渲染 750×1000 与 1000×1000 两张尺码表；尺码按 SKU 动态增减（XS/S/M/L 等），内容整体居中，
   上下及左右留白相等；数字原样搬运，不生图。
7. `verify`：单链路已把程序指标验收与豆包视觉自检前移到原比例成品生成阶段（见第 5 步），自检不通过的图带反馈
   在原图级重做，不再对 1:1/3:4 成品单独调用模型；最终 1:1/3:4 与派生产物只做程序尺寸/格式校验
   （主图 1200×1200 RGBA、3:4 900×1200 RGBA、细节图 1200×1200 与 3:4 900×1200 JPG、原比例长边≥4096、
   白底/规格/组合/水洗标可读与规格）。视觉自检同时核对多色版型一致性与品牌避让例外。
8. `review`：生成完成后先**自动归档**到 `03_成图/` 并置为 `archived`（控制台显示“已完成·可复核”），
   再发飞书卡片和逐图看板；看板逐图确认成品图，标不合格并写原因后，把对应成品移到
   `04_存档/不合格/<批次>-r<轮次>/`，同版本只重做这些图并重新归档。失败图片记录在 `vdir/failures.json`
   并写入 `report.json` 与审核清单（缺图占位显示失败原因），自动归档校验只要求通过的目标成品，失败目标跳过；
   所有图片全部失败时本款置为失败并记录原因，不发审核卡。
9. `archive`：按看板选择归档到 `03_成图/`，未选择时使用唯一版本（成品图）；人工点“合格”只记录决策，
   若选择了非默认版本则按选择幂等重归档。`主图3x4/` 直接复制单链路 `refined/main3x4/` 的 3:4 成品（不再从
   1:1 主图二次裁切）；`细节图3x4/` 直接复制 `detail3x4/` 的 900×1200 成品；
   识别出的尺码表按画幅分目录：1:1 方图落 `模特尺码图/`，3:4 长图落 `模特尺码图3x4/`
   （两张都是 `尺码图.jpg`）；水洗标美化成品落到 `水洗标/`；原图同比例不裁剪版落到 `00_新建文件夹/`：
   主图存为去原后缀的 `<原文件名去后缀>.png` 透明背景 PNG，细节图与水洗标保留原文件名。
对外展示的版本号在正式发布前统一为 `0.<版本>.0`（首版 0.1.0），
内部与暂存目录仍用整数版本 `v<version>`；映射见 `scripts/pipeline/versioning.py`。

命名平铺在 `refined/` 与 `layout/`：
`主图-<颜色>-成品图.png`、`白底图-成品图.png`、`规格图-<颜色>-成品图.jpg`、
`主图-组合-成品图.png`、`细节图-<i>-成品图.jpg`（单色款省略颜色段）。
当前 `config.yaml` 的 `variants` 只配置 `iron`，版本标签为 `成品图`。

## 提示词与品类

### 提示词目录

运行用的提示词都在工作区 `config.yaml` 同级的 `prompts/`（默认 `D:\ange_doubao_workspace\prompts\`；
`config.yaml` 的 `prompts_root` 可显式指定别的目录，相对路径按技能仓库根解析）：

```
<工作区>/prompts/
├─ classify.md        # 分类与选图（视觉模型，整份模板）
├─ retouch.md         # 局部修图 / 去背景（整份模板）
├─ size.md            # 水洗标 / 尺码表识别（整份模板）
├─ seedream.md        # Seedream 生图基础模板（含可覆盖 block 与水洗标分支）
├─ visual_check.md    # 豆包视觉自检（原比例成品与原图对比，返回未通过图与问题）
├─ crop_plan.md       # 裁切规划（基于长边 1280 预览返回 crop_1x1 / crop_3x4 归一化框）
├─ brand_check.md     # 细节图品牌识别（按商标参考图返回命中品牌与标志外接框）
├─ suggest.md         # 豆包提示词修改建议（输入原因，输出字段建议）
├─ select.md          # 随包附带，当前没有代码读取（编辑不生效）
├─ categories/        # 品类补丁：outerwear / pants / top / dress / accessory.md
├─ .official.json     # 各官方模板的官方基线（哈希 + 全文），用于判断本地/官方改动与三方合并
└─ .versions/         # 控制台保存提示词时的自动快照（最多保留最近 6 份）
```

- 首次运行/升级时从技能自带 `assets/prompts/` 复制**缺失**文件到工作区，已存在的文件不覆盖；
  同时在 `.official.json` 记录官方基线：本地内容等于官方则记基线，旧工作区已有差异且无基线时标为
  “与官方不同（无基线）”。本地未改过（仍等于基线）的官方模板在升级后自动同步官方更新；
  本地改过的文件不会静默覆盖，由客户在控制台查看差异后合并或恢复默认。
- `select.md` 随包附带但当前没有代码读取（选图数量与朝向在 `assets/rules/select.yaml`），
  编辑它不生效。
- 所有官方 `.md` 模板（含 `classify.md` / `size.md` / `retouch.md`）均可在控制台「提示词」卡片下方
  的「官方模板文件」直接编辑、查看与官方差异、合并官方更新或恢复官方默认；品类补丁仍走上方五段表单。
- 合并规则：基础模板里可覆盖的段落用 `<!-- block: 名称 -->…<!-- /block -->` 包住，
  品类文件只写要改的 block（`texture` / `parts` / `shape` / `forbid` / `extra`），
  没写的沿用基础版，写成空 block 表示删除该段。旧品类 `knit`/`woven` 归到 `top`，
  `bag`/`tie` 归到 `accessory`；手工新增的 `categories/<新品类>.md` 也会出现在控制台下拉框。
- 占位符在运行时由代码填充：`{{part}} {{color}} {{canvas}} {{background}} {{beautify}}
  {{iron}} {{detail}} {{main}}`，其中 `{{detail}}`（细节图以原图为准保留为展示材质人工特意做的折痕、
  主折痕斜对角 45° 从左下到右上并居中完整、背景边角平整）与
  `{{main}}`（主图遵循原图样式、成人版型与长短比例、衣袖自然下垂、真实质感与目标市场审美）文案写在
  `pipeline/seedream.py` 的 `build_prompt` 里，客户改不了；水洗标走 `_wash_template` 独立分支
  （`seedream.md` 里的 `<!-- wash:begin -->…<!-- wash:end -->`）。`classify.md` / `retouch.md` /
  `size.md` 同样含 `{{inputs}} {{rule}} {{feedback}}` 等占位符，手工编辑时需保留。
- 品类同时决定选图数量（`assets/rules/select.yaml`）：外套/裤子/上衣/连衣裙 4–7 张细节图，
  配饰/领带 4–6 张；领带额外做 90° 朝向校正，包袋已改为自动出图。

### 更新与维护

- **常规维护（控制台）**：`系统设置 → 提示词` 选品类后编辑五个字段（材质纹理、不可改部件、
  版型要求、禁止内容、补充说明），可预览合并后的最终提示词；每字段最多 2000 字、至少填一项。
  保存时只重写 `categories/<品类>.md` 的这五个 block，并立即对下一次生图生效（按 mtime+size
  热加载，不需要重启控制台或执行器）。若在品类文件里手写了额外 block 或注释，再经控制台保存会被丢弃。
- **版本与回滚（控制台）**：每次保存**完成后**把整套提示词快照到 `.versions/<时间戳>/`，只保留最近 6 份，
  可一键回滚；回滚前也会先给当前内容留一份。首次保存前工作区里的出厂品类补丁不单独留档，
  需要保留就先复制 `categories/<品类>.md`。回滚只还原提示词文件，不会删除已有版本记录。
- **手工维护**：直接编辑工作区 `prompts/` 下的文件，下一次生图自动读取新内容（无需重启）。
  改品类补丁时保留 `<!-- block: 名称 -->…<!-- /block -->` 标记，否则整份文件会被当成「补充说明」；
  改 `seedream.md` 时保留 `<!-- block -->` 与 `<!-- wash:begin/end -->` 标记，否则对应段落无法被
  品类覆盖或分支解析失败；改任何模板都要保留 `{{...}}` 占位符。手工修改**不会**自动生成版本快照，
  改前请备份原文件（例如同目录另存为 `classify.md.bak-<日期>`，不要用 `.md` 后缀，避免计入快照与指纹）。
- **官方模板管理（控制台）**：卡片下方「官方模板文件」按 `.official.json` 基线显示状态
  （已是最新 / 官方有更新 / 本地已修改 / 双方都有修改 / 与官方不同（无基线）），展示与官方默认的
  unified diff；可直接编辑保存、一键恢复官方默认、合并官方更新（行级三方合并，冲突保留本地并提示数量）。
  所有操作前自动留一份 `.versions/` 快照，可与回滚互用；保存/合并/恢复后下一次生图生效。
  本地未改过（仍等于官方基线）的文件启动时自动同步官方更新；本地改过的文件不自动覆盖。
- **提示词修改建议（豆包）**：审核原因区点「让豆包给修改建议」，把当前品类字段、合并预览与最近
  打回/自检失败原因交给豆包（`suggest.md`），只返回摘要与建议字段；点「采用建议填入表单」仅填入
  表单，仍需人工检查后点「保存提示词」（保存时自动留快照）；与生图共用豆包每日调用计数（`doubao.daily_task_limit`，默认 `0` 不限制）。
- **反哺**：审核页打回原因与自动验收/视觉自检失败（`verify_failed`）按品类记入事件；提示词卡片
  下方列出当前品类最近的高频原因（原因 + 次数），可手动点「写入」追加到补充说明，或交给豆包生成修改建议。
- **影响面**：`rules_fingerprint` 计入 `prompts/**/*.md` 与 `prompts/categories/*.md`（不含
  `.versions/`），改提示词后排队/待审核/失败的款会按新内容新开一版重做；已归档且 `03_成图/`
  有成品的款不再自动重做。

## 品牌与商标（受限品牌避让）

- 默认内置 9 个受限品牌及其商标参考图：annandelman、MIUMIU、PRADA、YSL、alexanderwang、
  celine、alo、dior、香奈儿；素材在技能 `assets/brands/`（`defaults.json` + 9 张白底 PNG）。
- 工作区商标库在 `<工作区>/brands/`（与 `prompts/` 同级）：首次使用时自动从内置默认复制图片并生成
  `brands.json`，之后由控制台管理；每次处理/打开设置都读取磁盘，修改后下一款生效，不需要重启。
- 品牌识别：`deps.brand_fn` 把每个细节图缩略图与各品牌商标参考图放进 `<staging>/_brands/<款>/v<版本>/in/`，
  按 `prompts/brand_check.md` 由豆包返回命中品牌与归一化标志框 `[x,y,w,h]`（模型输出 JSON，兼容别名/大小写，
  忽略 `none` 与未知品牌）；没有细节图时不调用豆包。识别结果写入 `brand_detected` 事件与 `brand_check` 审计。
- 标志避让：只处理命中的细节图，不抠图、不做像素涂抹，也不裁切参考图。单链路统一使用原始参考图，
  `seedream.build_prompt(..., brand_avoid="prompt")` 会在末尾追加
  “品牌标志避让（最高优先级）”段（保持参考图原比例、取景与构图不变，将带标志纽扣呈现为无任何文字、
  字母、logo、商标图案的素面纽扣），覆盖前文保留纽扣/完整参考图的要求，并去掉画幅文案里的“纽扣”。
  视觉自检提示词会注明这些图成品不显示带标志纽扣不算部件缺失，但被避让的纽扣位置出现带标志纽扣判不合格；
  拉链头/拉片等五金上的普通图案、字母、数字、刻纹不属于排查范围（不判品牌命中），成品须原样保留。
- 控制台：`系统设置 → 品牌与商标` 可查看全部品牌与商标预览、新增品牌（名称必填，图片可选）、
  为任意品牌替换商标图片（PNG/JPG/WEBP，最大 8MB）。新增未上传图片的品牌先按名称/别名参与识别，
  并提示“未上传”；后续可随时补传或替换。替换图片生成新文件名、保留旧文件，不修改 `id`/`name`。
- 接口：`GET /api/settings` 的 `brands` 字段返回列表与目录；`GET /api/brands/image?id=<id>` 返回当前商标 PNG；
  `POST /api/settings/brands` 支持 `{"action":"add","name":...,"data":...}` 与
  `{"action":"replace","id":...,"data":...}`（`data` 为 base64 或 data URL）。失败返回 400 且不改动清单。

## 目录结构

按 Claude Skill 标准组织：根目录放 `SKILL.md` 与两份人读文档，代码、其余文档、静态资源各归一个目录（运行产物落在工作区的 `.state/`，不属于技能结构）。

```
SKILL.md                   技能入口
README.md                  本文件（技术细节）
抖店商品图自动处理-使用说明-v1.6.17.md   使用手册
交付清单.md                 交给客户/管理员时的打包与装机清单
VERSION                    当前版本号（1.6.17，发布 tag 为 vX.Y.Z）
.github/workflows/release.yml  推送 v*.*.* tag 时自动测试、构建并发布 GitHub Release
app.bat                   统一命令行入口（转发到 scripts/app.py，按需定位 Python）
安装.bat                   一键安装（依赖 + 工作区 + 计划任务；转发 app.bat install）
启动控制台.bat             双击启动控制台（后台运行、窗口可关；已在运行就直接打开页面）
重启控制台.bat             双击重启控制台（先等执行器处理完当前款；转发 app.bat restart）
scripts/                   可执行入口
  app.py                  统一 CLI：install / start / stop / restart / status / open / logs / doctor / run-once
  supervisor.py            后台托管进程：拉起并守护控制台、独立托盘与临时隧道（退出码 42 重启）
  tray_app.py              独立托盘进程入口（退出托盘不影响控制台）
  check_env.py             环境自检
  bootstrap.py             建/补齐工作区
  install_all.py           一键安装：Python 依赖 + 工作区 + 外部 CLI
  ensure_group.py          首次运行创建飞书审核群（bootstrap 子进程调用）
  console_url.py           打印带口令的控制台链接（--open：已在运行就直接打开页面）
  start_console.py         兼容入口：转发到统一 CLI 的 start 流程
  restart_console.py       兼容入口：转发到统一 CLI 的 restart
  run_once.py              单次入口（与控制台执行器互斥，可拉起控制台）
  run.py                   独立执行器调试 CLI（不监听 HTTP；与控制台执行器互斥）
  review_server.py         兼容入口：转发到统一控制台（原单独审核看板已合并）
  console.py               统一常驻控制台（唯一 Web 入口 + 进程内执行器，固定 8765）
  tunnel.py                公网隧道（通常由 supervisor 按配置托管）
  build_release.py         构建发布包 doudian-product-images.zip + SHA256SUMS.txt（带清单）
  work_api.py              豆包工作侧薄封装：CLI 调用本机控制台 API（status/progress/start/stop/set-detail/set-watermark/update-check/update/api）
  resend_card.py           刷新卡片链接
  install_tasks.ps1        计划任务（只注册 ProductImageConsole：登录时用 pythonw 启动 supervisor）
  probe_ab.py              A/B 探针
  requirements.txt         依赖清单
  pipeline/                业务模块（settle、orchestrator、deps、executor、intake、classify、
                           audit、doubao、seedream、upscale、refine、verify、layout、
                           size_chart、staging、feishu、feishu_group、install_cli、store,
                           state_paths、logging_setup、sanitize、health、workspace、prompts、
                           review_dashboard、review_routes、console_server、console_launcher、
                           lifecycle、exec_lock、console_ui.html、review_ui.html、
                           static/（CSS/JS）、jobs、service_manager、proc、tray、
                           app_version、updater、visual_verify、prompt_advice、brands、
                           single_pass、crop_plan）
references/                文档
  image-rules.md           生图规格与验收口径
assets/                    静态资源
  config.yaml              工作区配置模板（不含 chat_id，首启自动建群后写入）
  prompts/                 classify.md、size.md、seedream.md、retouch.md、select.md、
                           visual_check.md、crop_plan.md、brand_check.md、suggest.md、categories/*.md（五个品类补丁）
  brands/                  defaults.json + 9 个默认受限品牌商标 PNG（首次使用时复制到工作区 brands/）
  rules/                   intake.yaml、select.yaml、tone.yaml、layout.yaml、verify.yaml、size.yaml
  sr/                      ESPCN_x2.pb、ESPCN_x4.pb（超分模型：原比例归档超分到长边 4096，裁切块不足目标尺寸时按需超分）
  workspace/               工作区目录模板
```

## 运行

日常统一用 `scripts/app.py`（根目录 `app.bat` 会定位 Python 后转发）：

```powershell
python scripts/app.py install              # 依赖 + 工作区 + 注册登录自启
python scripts/app.py start [--no-tray] [--no-open]   # 启动或打开控制台
python scripts/app.py stop                 # 当前款完成后退出（supervisor 随之结束）
python scripts/app.py restart              # 当前款完成后重启控制台
python scripts/app.py status               # 控制台 / 托管 / 执行器 / 公网访问状态
python scripts/app.py open                 # 浏览器打开控制台
python scripts/app.py logs [--lines 50]    # 查看控制台日志
python scripts/app.py doctor               # 环境自检
python scripts/app.py run-once [--max-tasks 1]  # 单次处理（与控制台执行器互斥）
```

底层入口仍可直接使用（旧批处理与脚本保留为兼容薄壳）：

```powershell
python scripts/console.py --config D:/ange_doubao_workspace/config.yaml
                                     # 唯一常驻入口：统一控制台 + 执行器调度（8765）
python scripts/console.py --config D:/ange_doubao_workspace/config.yaml --host 127.0.0.1
                                     # 只允许本机访问

python scripts/run.py --config D:/ange_doubao_workspace/config.yaml
                                     # 独立执行器调试 CLI（不启动 HTTP；与控制台执行器互斥）
python scripts/run.py --once         # 跑一轮后退出（扫描+入队+执行一款）
python scripts/run.py --scan-only    # 只扫描入队，不执行、不收卡片
python scripts/run.py --requeue TASK # failed 的款重新排队
python scripts/run.py --reopen TASK  # manual_required/handed_off 重新排队
python scripts/run.py --resume-queue # 解除连续失败暂停

python scripts/run_once.py           # 自动建工作区 + 跑一轮（自动拉起控制台）
python scripts/run_once.py --open-console
                                     # 交互调用：拉起控制台并打开浏览器
```

- 后台运行模型：`supervisor.py` 负责拉起并守护 `console.py`、独立托盘（`tray_app.py`）
  与临时隧道；控制台重启时返回退出码 `42`，由 supervisor 重新拉起（临时隧道不断），
  正常停止返回 `0`，supervisor 随之结束。`stop` / `restart` 直接调用控制台 HTTP 接口，
  当前款完成后才退出/重启。
- 执行器互斥：控制台内执行器与 `run.py` / `run_once.py` 共用 `.state/executor.lock`
  文件锁；已有执行器在跑时另一个入口会明确提示并退出，不会重复处理同一批款。

- 统一控制台固定 `0.0.0.0:8765`，链接形如 `http://192.168.x.x:8765/?token=…`，手机同网可开。
  页面四个页签：
  - **队列**：状态分组、失败原因与重试；排队中的款可「继续处理」（保留已生成的图）或「重新处理」（清空重来）；
    「系统设置 → 立即处理」可下拉选择某一款，或「全部未完成」批量串行处理；
  - **成品总览**：按款并列浏览 `03_成图/`（缩略图服务端生成，点击看原图）；
  - **逐图审核**：默认列最近 24 小时动过的款，按“待审核 / 已完成·可复核”分组折叠，
    右上角可切到某个历史批次（按日期）；水洗标也可标不合格；自动重跑用尽的款可「继续重跑 / 人工接手」；
  - **系统设置**：执行器启停/调度、水印（文案/字体/字号/颜色/垂直位置）、品牌与商标（受限品牌识别与商标库管理）、版本与更新（显示当前版本与 GitHub 仓库链接，自动检查新版本并提醒，也可手动检查并安装远程更新）、豆包与飞书登录、飞书审核群 `chat_id`、环境与依赖自检。
    每项是一张可折叠卡片：点标题展开/收起，收起时标题行保留关键状态胶囊；
    右上角「全部展开 / 收起」一键切换，状态存在浏览器 `localStorage`（每台机器各自记忆）。
  页面、`/api/*` 与图片都要求访问口令（`?token=` 或首次访问写入的 cookie），
  口令首次启动时生成并固定写入 `config.yaml` 的 `console.token`（同时备份到
  `<state>/console_token.txt`，`<state>` 默认是 `<工作区>/.state`，旧配置沿用 `staging.root`），换链接后一直有效；链接即权限，不要外传。
- 左栏「环境与依赖」是常驻自检区：运行依赖（Pillow、numpy、opencv、PyYAML，Windows 另加托盘依赖 pystray，逐项列出）、
  豆包、飞书、工作区、执行器、公网访问各成一张折叠卡片。展开可看完整账号、安装与登录命令，
  卡片内的「一键安装 / 修复」直接运行 `scripts/install_all.py`；豆包/飞书默认只显示尾号，
  折叠展开或点击「系统设置」里的账号状态胶囊可看完整 ID / 名称。
  窄屏（≤900px）下该栏收成一行总状态（如「6/6 正常」），点标题展开/收起，选择记在 `localStorage`。
- 控制台右上角「刷新」= 立即扫描监听目录一次（`POST /api/scan`）：复用执行器 `Watcher`
  的落定规则（有效图校验 + `settle_seconds`，单次扫描按文件 mtime 起算），已登记款跳过，
  落定新款直接入队，未落定计 pending；结束时调用 `service.tick()` 让执行器按调度规则起步。
  执行器只在运行窗口内自动扫描，关闭自动处理时刷新也能看到新放的款。
- 输入指纹 `orchestrator.fingerprint` 改为文件 `名称 + 大小 + mtime_ns` 的摘要，不再逐文件读内容算
  sha256，扫描大批素材时不再卡顿；文件被改动（大小或修改时间变化）仍会触发新版本。
- `ServiceManager.set_config` 在 `auto_enabled` 由关变开时清除 `_paused`：之前手动停止留下的
  暂停标记不再导致重新打开自动处理后到点不启动。
- 执行器「未运行」是正常状态：执行器按需启动，运行在控制台进程内的后台线程里，
  状态直接从内存与状态库读取；环境自检不再把它当作异常，自检也不检查上品技能。
- 默认 **自动处理关闭**，在「系统设置」打开后才会按运行窗口启动。
  停止是“当前款跑完再退出”（单进程内线程无法强杀，强制停止同样在当前豆包调用返回后生效）。
- 执行窗口 `19:00–08:00`（跨午夜），可在「系统设置」修改。窗口外新入队的款只排队；
  用户打回的款（飞书不合格 / 看板不合格）带 `immediate` 标记，不受窗口限制；
  控制台「立即处理」按款写入 `run_now` 事件，单款或全部未完成都可越窗优先执行。
- 首次启动时已存在的款登记为历史，不自动处理；历史款放 `_ready.flag` 只做暂存（不推卡、不归档）。
  控制台「立即处理 → 全部未完成」会把历史里 `03_成图/` 为空的款强制入队，已有成品的历史/已完成款跳过。
- 生成并发：同一款内最多 3 个豆包会话并发生图；不同商品之间仍串行，一次只推进一款。
- 控制台由 supervisor 用 **pythonw 后台拉起**：`启动控制台.bat` / 开机自启都不留黑窗口，
  脚本确认 `/healthz` 起来后自动打开页面就退出，窗口可以直接关掉；
  日志由 console 进程内 `logging_setup.setup_logging` 独占接管（非终端即接管），
  写到 `<state>/console.log`（UTF-8，轮转：单文件 2 MB，保留 3 份历史），
  supervisor 日志在 `<state>/supervisor.log`；日志与启动打印中的访问口令会被脱敏为 `***`。
- 右下角托盘是独立小进程（`scripts/tray_app.py`，单实例互斥）：双击图标用带口令的链接
  打开页面，右键可复制链接、重启控制台、打开日志目录、退出控制台、退出托盘；
  退出托盘不影响控制台继续运行，`start --no-tray` 可关闭托盘。
  忘了链接时重新双击 `启动控制台.bat` 也行——控制台已在运行就只补开托盘并打开页面。
  supervisor 在确认控制台已可访问后才拉起托盘，启动/重启较慢或更新重启期间不会出现托盘看门狗先退出、之后没人补的情况。
  若右下角仍没有图标：Windows 11 新图标可能收在任务栏「^」隐藏区；确认没有后看 `<state>/tray.log`
  是否记录了缺 `pystray` 等失败原因，到控制台「环境与依赖」点「一键安装」补齐依赖，再重启控制台。
  安装依赖探测（`scripts/pipeline/workspace.py`）与自检（`envcheck.py`）都会检查 `pystray`，避免控制台能用但托盘一直起不来。
- 登录自启：`powershell -ExecutionPolicy Bypass -File scripts/install_tasks.ps1 -Apply`
  只注册 `ProductImageConsole`（登录时用 pythonw 启动 `supervisor.py`）；不带 `-Apply` 只打印定义。
  重新安装会自动清理旧版同功能计划任务；更早的 `AngePipeline` / `AngePipelineWatchdog` / `AngeWatchdog` 看门狗任务需要到任务计划程序手动删除。
- 分类选图、尺码识别、排版、验收、飞书通知仍串行，不并发。
- `config.yaml` 的相对路径以仓库根解析，任意工作目录执行均可。

## 豆包工作常用指令（小白用户直接说，豆包工作执行）

面向第一次使用的用户，不需要记命令；把下面的说法直接告诉豆包工作，它会按 `SKILL.md`
的映射在技能根目录执行对应命令并回报结果：

| 用户说法（示例） | 豆包工作执行 |
|---|---|
| 帮我安装 / 首次部署 / 装好并启动 | `cmd /c app.bat install`，再 `cmd /c app.bat start --no-open`（自动装 Python 与全部依赖）；失败先 `app.bat doctor --json` 并继续修复 |
| 打开控制台 / 控制台链接是什么 | `python scripts/app.py open`（没运行先 `start`） |
| 重启控制台 / 控制台卡住了 | `python scripts/app.py restart`，必要时 `app.py logs --lines 80` |
| 现在什么状态 / 做到哪了 | `python scripts/app.py status` 或 `python scripts/work_api.py status` |
| 今天做了几款 / 有没有失败 | `python scripts/work_api.py progress` |
| 开始 / 停止自动做图 | `python scripts/work_api.py start` / `stop`（`stop --force` 立即停） |
| 改细节图背景色或上下留白 | `python scripts/work_api.py set-detail --background ... --top ... --bottom ...` |
| 给细节图加水印 / 去掉水印 | `python scripts/work_api.py set-watermark --text "店铺名"` / `--text ""` |
| 检查有没有新版本 / 帮我更新 | `python scripts/work_api.py update-check` / `update` |
| 检查环境 / 缺什么依赖 | `python scripts/app.py doctor --json` |
| 看日志 / 为什么没出图 | `python scripts/app.py logs --lines 80` |

约束：Python（如缺失）、Python 依赖、Node、豆包 CLI 与 lark-cli 全部由安装程序自动安装，
不要让小白用户手敲安装命令或手动配置 PATH；任何一步失败由豆包工作按 `SKILL.md` 的
「安装依赖全自动」继续排查和重试。`work_api.py` 要求控制台已运行，连接失败时先执行
`cmd /c app.bat start --no-open`。
`work_api.py update` 只允许 supervisor 托管模式（通过 `app.py start` / `启动控制台.bat` /
开机自启运行）；直接调试启动 `console.py` 时先 `stop` 再 `start --no-open` 后重试。
完整自然语言映射见 `SKILL.md`「用户常用口令」，面向最终用户的通俗版本见
`抖店商品图自动处理-使用说明-v1.6.17.md`。

## 交付与安装

本程序是独立运行的本机服务，不依赖豆包工作或任何云端技能宿主。发布与首次安装走 GitHub Releases：
管理员修改 `VERSION` → 提交并打 tag `vX.Y.Z` → 推送 tag 触发 `.github/workflows/release.yml`（Windows 上跑全量测试、
校验 tag 与 `VERSION` 一致、构建 `doudian-product-images.zip` 与 `SHA256SUMS.txt` 并创建 Release）。客户从
Releases 下载 zip 解压一次后双击 `安装.bat` 即可，不需要执行命令行；之后直接在控制台「系统设置 → 版本与更新」
检查并安装新版本，无需管理员每次发压缩包。本地需要出包时也可执行 `python scripts/build_release.py --out dist`。

Windows 目标机不需要预先安装 Python：`安装.bat` / `app.bat` 在找不到 Python 3.10+ 时，
会先通过 `scripts/install_python.ps1` 从国内镜像静默安装 Python 3.11（失败再用
`winget install Python.Python.3.11 --scope user`），然后自动补齐其余全部组件；
用户只需双击一次，不会看到让人手动装 Python 的提示。自动安装失败时交给豆包工作处理
（`SKILL.md` 的「安装依赖全自动」有重试与兜底命令）。其余组件由安装流程自动补齐：

| 组件 | 安装方式 | 来源 |
|---|---|---|
| Node | `scripts/install_node.ps1` 下载便携版解压到 `%LOCALAPPDATA%\product_image_node`，失败再 `winget install --id OpenJS.NodeJS.LTS -e --silent` | npmmirror / winget |
| 豆包 CLI | `npm install -g @bytedance/doubao-cli --registry=https://registry.npmjs.org/` | 官方 npm 源，失败回退 npmmirror |
| lark-cli | `npx --yes @larksuite/cli@latest install` | 飞书官方 CLI |

Node 采用便携版而不是 MSI：不需要管理员权限、不会弹 UAC，脚本会把目录追加到用户 PATH。
lark-cli 装到 `~/.lark-cli/bin`、豆包装到 `%APPDATA%\npm` 后当前进程的 PATH 不会立刻刷新，
所以 `pipeline/proc.find_cli` 会直接查这几个目录。

手动执行这些命令时注意：在 **cmd** 里跑（PowerShell 执行策略会拦 `npm.ps1`），包名不要加引号
（`'@bytedance/doubao-cli'` 会被 npm 当成 GitHub 仓库简写去调 git）。豆包安装包约 214 MB，
解压后约 2 GB，C 盘空间不足会失败，装完用 `doubao --version` 验证；
lark-cli 首次使用要先 `lark-cli config init --new`（输出授权链接），再 `lark-cli auth login`。

`安装.bat` 依次执行：`app.bat install` → `install_all.py` → `install_tasks.ps1 -Apply` → 打印控制台链接。
`install_tasks.ps1 -Apply` 只注册一个计划任务：

| 任务 | 触发 | 作用 |
|---|---|---|
| `ProductImageConsole` | 登录时 | 用 pythonw 启动 `supervisor.py`（无窗口）；由 supervisor 拉起并守护控制台、托盘、临时隧道；进程退出 1 分钟内重启 |

首次 bootstrap 时若 `config.yaml` 的 `feishu.chat_id` 为空且 lark-cli 已登录，
`ensure_group.py` 会用机器人建群（群名 `商品图审核-<计算机名>`）、把当前登录用户拉进群
并直接设为群主，然后写回 `config.yaml`。Python 缺 PyYAML 时这一步由虚拟环境解释器执行。

## 远程更新

- 版本号在根目录 `VERSION`（当前 `1.6.17`）；`scripts/pipeline/updater.py` 的
  `GITHUB_REPO` 已配置为公开仓库 `warrenhero/doudian-product-images`，也可在工作区 `config.yaml`
  的 `update.repo` 填写其他仓库（优先于代码常量）。仓库未配置或仍是占位 `OWNER/REPO` 时控制台检查更新会直接提示「未配置更新仓库」。
- 控制台「系统设置 → 版本与更新」和页面右上角显示 GitHub 仓库链接（`update.repo` 可覆盖），
  卡片显示当前版本与最近一次检查缓存。控制台页面打开时立即自动检查一次，此后每 5 分钟检查一次
  （同一浏览器 `localStorage` 节流；自动检查失败保持静默，不打扰正常使用）；发现新版本时页面顶部显示
  黄色提醒条（含版本号、发布时间、大小、「查看更新说明」「查看并更新」「稍后」），卡片摘要显示
  「有新版本 vX.Y.Z」，可点击「更新到 vX.Y.Z」安装；也可手动点「检查更新」强制刷新。
  有更新时显示新版本号、发布时间、大小和 Release 说明。只允许在
  supervisor 托管模式（通过 `启动控制台.bat` / 计划任务正常运行）下触发；直接调试启动
  `python scripts/console.py` 时会被拒绝，不会在后台静默升级。豆包工作侧可用
  `python scripts/work_api.py update-check` / `update` 走同一套检查与安装接口。
- 更新流程：点击「更新到 vX.Y.Z」→ 下载 Release 的 `SHA256SUMS.txt` 与 `doudian-product-images.zip`
  到 `<state>/updates/`（默认 `D:\ange_doubao_workspace\.state\updates\`）→ 校验大小、SHA256、
  zip 路径安全与 `.release-manifest.json` 版本/文件哈希/必需文件 → 等执行器处理完当前款并停止后
  应用更新。应用时先备份将被覆盖/删除的文件与旧清单到 `<state>/updates/backup-<旧版本>-<时间戳>/`，
  逐文件临时写入 + `os.replace`，删除旧清单已移除的文件与 `manifest["remove"]` 里的遗留文件
  （如 `ange.bat`、`scripts/ange.py`），再写入新清单。
- 应用更新只改程序目录；`requirements.txt` 变化时不在旧控制台进程内升级依赖，而是写待安装标记，重启后由新控制台在加载业务模块前用当前 Python 环境执行 pip（`PIP_INDEXES` 顺序尝试镜像）；安装成功才清理标记，失败则回滚程序文件并由 supervisor 拉起旧版本。
- 任一环节失败都会尝试回滚到更新前文件，回滚结果（`rollback_ok`、`rollback_error`）与备份路径写入 `<state>/updates/last_result.json`；若自动回滚未能完成，卡片会显示未完成原因和备份位置，需要按备份手工恢复。更新成功后清理本次暂存目录并只保留最近 1 份备份（更新失败时保留暂存与备份便于排查）；控制台下次启动/刷新时在「版本与更新」显示上次结果与失败原因。更新只改程序目录，不覆盖工作区
  `config.yaml`、`prompts/`、素材、成品和日志；更新成功后控制台自动重启（退出码 42 由 supervisor 拉起），
  `supervisor.py` 与托盘程序本身仍由旧进程运行，需下次完整停止并重新启动控制台后生效。
- 客户机不需要 Git 或 GitHub token；GitHub 访问失败（网络/代理/限流/503）时控制台会给出可读错误，
  可稍后重试，或由管理员从 Releases 手动下载 zip 覆盖程序目录（先停止控制台并保留工作区）。

## 逐图审核

审核页已并入统一控制台，不再单独监听端口。每完成一款（含自动归档）只在群里发一张
送审通知卡片（无按钮、不附预览图）：标题为「商品图待审 / 商品图已归档 · 请复核 · 款名 · 批次」，
正文含原图/精修/细节图数量、尺码表提示（如有）、`逐图审核：选择每张图的最终版本` 链接和
统一控制台链接；审核一律在控制台逐图审核页完成。`resend_card.py` 重发同一张卡片。
一次性 token 写入 `review_link` 事件，也可以从控制台「逐图审核」页进入。链接默认指向 `http://<局域网IP>:8765/r/<token>`；
只有配置了固定域名 `review.base_url`，或 `review.tunnel_enabled` 开启且隧道正在运行时，才用公网地址。

远端（手机不在同一局域网）优先用**固定域名**，临时隧道只作兜底。控制台「系统设置 → 公网访问」
第一行就是「固定域名（推荐）」：填自己的域名（需自备反向代理或命名隧道）保存后写入
`review.base_url`，所有分享链接都走它，链接长期不变，同时自动停用临时隧道
（写 `review.tunnel_enabled: false`）。未配固定域名时，才用下方的「临时隧道（兜底）」：
点「启动临时隧道」只把 `review.tunnel_enabled` 的期望状态写入配置，由 supervisor 实际拉起；
`review.tunnel_enabled` 默认 `false`，配置了固定域名时 supervisor 不会运行临时隧道。
临时隧道每次重连都会换地址，失效后需要重新发送审核通知；长期使用请配固定域名。

也可以手动运行（调试用；`PRODUCT_IMAGE_SUPERVISED=1` 或控制台由 supervisor 托管时不要重复起）：

```powershell
# 默认 tunnelmole；也可 --provider serveo / pinggy / cloudflare
python scripts/tunnel.py --config D:\ange_doubao_workspace\config.yaml
# 终端出现 https://xxx.tunnelmole.net 后，重发当前轮次审核通知
python scripts/resend_card.py wt26101392 --config D:\ange_doubao_workspace\config.yaml
```

隧道脚本把地址写到配置里 `staging.root/review_public_url.txt`，仅在 `review.tunnel_enabled`
开启且未配置 `review.base_url` 时才会被用于生成审核链接。
`--config` 必须与执行器一致（本机是 `D:\ange_doubao_workspace\config.yaml`），
否则执行器读不到地址，链接会退回局域网 IP。
免费隧道被服务端断开是常态（tunnelmole 免费模式不会自己重连，进程会静默退出）；
`tunnel.py` 会守着子进程，掉线后 5 秒起按退避自动重连并把新地址写回文件，
supervisor 托管时发现隧道退出会间隔 5 秒重新拉起；控制台状态会先显示「启动中…」直到新地址就绪。
tunnelmole 免费隧道无 60 分钟上限，浏览器也没有警告页，兜底时优先用它。
pinggy 免费隧道首次用浏览器打开会先出现一次 “Caution” 页，点 **Enter site** 即可；
60 分钟后失效，传输量稍大还会被远端断开。serveo 匿名转发约 10~12 分钟过期。
Cloudflare 免费临时隧道近期常返回 429；localhost.run 带宽极低，大图会卡住。
固定域名也可以在控制台「系统设置 → 公网访问 → 固定域名」直接填，保存即写回该项。
看板缩略图 600px、点开大图 1600px，不直接传成品原图，避免公网隧道超时。
注意：token 即审核口令，公网链接不要转发；长期使用建议再加一层登录。

- 每张图展示：原图、成品图；主图额外展示 3:4 衍生图，细节图额外展示成品图排版图，均可点开大图；
  水洗标单独分组展示原图与美化成品，也可标为不合格重做。
- 单选某个版本作为最终交付；白底/规格/组合跟随对应主图的版本。
- 验收通过后成品已自动归档；复核页勾选“本图不合格”并写原因，提交后把对应成品移到
  `04_存档/不合格/<批次>-r<轮次>/`，同版本只重做这些图并重新归档。
- 审核以控制台逐图审核页为准；飞书只发一张送审通知卡片，不带图片预览、不带按钮。
  选择非默认版本时按选择幂等重归档到 `03_成图/`。
- `python scripts/review_server.py` 保留为兼容入口，转发到统一控制台（`console.py --no-tray`）。

## 配置

- 工作区由 `scripts/bootstrap.py` / `scripts/run_once.py` 首次运行自动生成：
  `D:/ange_doubao_workspace/`（无 D 盘退用户目录，`PRODUCT_IMAGE_WORKSPACE` 可覆盖），
  内含 `_商品图片模板/`、`商品素材库/_通用图/`、`_参考图库/`、`.state/`（`staging/` 暂存产物 + 状态文件）和 config。
  旧工作区的 `.tmp/p1b/staging/` 配置继续兼容；可把 `staging.root` 改为 `.state/staging` 并新增 `state.root: .state` 迁移。
- `config.yaml`：工作区里自动生成的那份才是运行配置（`watch.root`、`staging.root`、
  `reference.archive_root` 均为工作区绝对路径）；程序目录的 `assets/config.yaml` 只作模板。
- `config.yaml` 的 `verify` 段与 `assets/rules/verify.yaml` 必须完全一致（当前没有自动校验脚本，
  改一处要同步另一处）。
- `console` / `review` 段：控制台与审核页已合并，端口固定 `8765`（配置里的 port 会被忽略）；
  `console` 控制 `enabled`、`host`、`token`、`token_required`，绑非回环地址时自动要求访问口令；
  口令留空时首次启动会生成并**写回 `console.token`**，之后固定不变（暂存目录被清也不会换新口令），
  生成的文件仍在 `<state>/console_token.txt` 作备份；
  `token_required: false` 可强制关闭（不建议）。旧配置没有这一段时按默认值启用。
- `service` 段控制执行器调度：`auto_enabled`（默认 `false`）、`run_window`（默认 `19:00–08:00`，
  缺省时回退到 `watch.run_window`）、`scan_seconds`（默认 5）。面板保存设置会写回工作区
  `config.yaml`，并保留一份 `.bak-<时间戳>` 备份；YAML 注释不会保留。
- `detail` 段控制细节图版式：`background`（主体外背景统一色 `#RRGGBB`，默认 `#EFEFEF`）、
  `padding_top` / `padding_bottom`（上下纯白留白像素 0–300，默认各 10，留白固定 `#FFFFFF`）。背景色同时写入 Seedream
  细节图提示词并在排版层把背景归一到该颜色；控制台「系统设置 → 水印与字体」保存会写回工作区
  `config.yaml` 并留备份，执行器运行中会在当前款完成后重启生效；旧工作区缺省按默认值生效。
- `watermark` 段控制细节图文字水印：`text`（文案，默认空=不加水印，最多 60 字）、`font`
  （字体文件名或绝对路径，默认 `msyh.ttc`）、`size`（字号 12–300，默认 68）、`color`
  （`#RRGGBB`，默认 `#FFFFFF`）、`position_y`（垂直位置 0–1，默认 0.5 居中）。水印只叠加在
  细节图上，主图不加字；控制台「系统设置 → 水印与字体」保存会写回工作区 `config.yaml` 并留备份，
  执行器运行中会在当前款完成后重启生效。旧工作区升级后默认无水印，需要时在控制台首次设置。
- `fonts` 段控制尺码图字体：`size_chart`（字体文件名或绝对路径，留空沿用 `rules/size.yaml` 默认）；
  水印字体与尺码图字体都可在控制台「系统设置 → 水印与字体」上传自定义 TTF/TTC/OTF 字体，
  文件保存在工作区与 `config.yaml` 同级的 `fonts/` 目录，保存后写回 `config.yaml` 并留备份；
  尺码图字体变化会使旧尺码图缓存失效并按新字体重做。
- `update` 段可选 `repo`（默认空串，如 `"owner/repo"`）：覆盖 `scripts/pipeline/updater.py` 内的
  `GITHUB_REPO`（当前为 `warrenhero/doudian-product-images`），用于把客户机指向其他公开 GitHub 仓库；
  留空时使用代码常量，常量仍是占位 `OWNER/REPO` 时检查更新会提示未配置。工作区配置里的修改优先，不需要改程序文件即可切换仓库。
- `feishu` 段：`identity` 默认 `bot`（机器人身份发消息）；写 `user` 用用户身份，
  旧版或受限 lark-cli 拒绝 `--as` 时会自动去掉该参数按默认身份重发，也可显式留空；`callbacks` 默认 `true`，执行器启动时自动探测
  `card.action.trigger` 订阅：探测成功待处理卡带「继续重跑 / 人工接手 / 暂不处理」按钮，
  飞书应用没订阅时自动降级为带控制台链接的纯通知、审核走控制台（不需要客户改任何配置），
  探测结果落在 `<state>/lark_callbacks.enabled`；送审通知卡片始终不带按钮。
- `review.base_url`（推荐优先配置的固定域名）；`review.tunnel_enabled`（默认 `false`，
  作为临时隧道兜底开关）；`review.tunnel_provider` 默认 `tunnelmole`，可选 `serveo` / `pinggy` /
  `cloudflare` / `localhostrun`。supervisor 只在 `tunnel_enabled=true` 且 `base_url` 为空时运行
  临时隧道；配置固定域名后所有分享链接都走它，不再依赖临时隧道。未配置时退回临时隧道/局域网自动地址。
- 提示词目录默认是 `config.yaml` 同级的 `prompts/`（不写在 config 里也能用）；
  `prompts_root` 可显式指定别的路径，相对路径按技能仓库根解析。
- 豆包提示词一律经 stdin 传（`-p -`）：Windows 的 `doubao.cmd` 是 cmd.exe shim，命令行参数里的换行会被截断。

### 飞书应用权限与卡片回调

待处理卡按钮依赖 lark-cli 消费 `card.action.trigger` 回调（送审通知卡片无按钮，不受影响）。需在飞书开发者后台配置：

- 应用能力 → 机器人：开启。
- 权限管理：`im:message:readonly`（lark-cli 消费 `card.action.trigger` 要求）、
  `im:message:send_as_bot`（机器人发消息；`feishu.identity` 默认 `bot`）。改用 `identity: user`
  时另需 `im:message.send_as_user` 和 `im:message`。
- 事件与回调 → 回调配置：订阅方式选「使用长连接接收事件/回调」，并添加回调
  `card.action.trigger`（卡片回传交互）；长连接不需要公网回调 URL、Encrypt Key、Verification Token。
- 修改后创建版本并发布、管理员审核通过；机器人需已在目标群内；重启执行器重新探测
  （探测结果写入 `<state>/lark_callbacks.enabled`）。未订阅或权限不足时日志提示
  「卡片按钮不可用（…），审核请走控制台」，卡片自动降级为无按钮、带控制台链接。
- 本地 lark-cli 未初始化或需重新授权时执行 `lark-cli config init --new` / `lark-cli auth login`。

## 验收指标

阻断项：原比例主图曝光/高光；原比例细节图曝光/高光/中性色偏；水洗标可读与长边；原比例成品长边 ≥4096；
1:1/3:4 及派生产物尺寸/格式（主图类为 RGBA PNG，细节与水洗标为 JPG，主图 1:1/3:4 校验 PNG 带 alpha 通道）。
顾问项：细节图四角亮度、ΔE、纹理差只记录数值，不参与整体通过。
程序不再做主体分割/掩膜结构比对，也不拦截不透明主图；透明背景由提示词控制，结构、部件数量与版型保真靠豆包视觉自检。

## 自检

技能目录带自动化测试（`scripts/tests/`，pytest），改动后至少跑全量测试并用小批量实跑：

```powershell
cd scripts && python -m pytest tests -q
python scripts/run_once.py --max-tasks 1
```

## 版本变更记录

### v1.6.17（2026-12-24）

- 主图原比例验收改为按 `alpha > 0` 可见像素统计曝光与高光，忽略透明区域，修复真透明主图被铺白后误判高光过曝；成品全透明时判 `exposure` 失败，不透明暗底图仍按曝光拦截。
- 生成失败记录新增 `attempt_reasons` 保留每次尝试的失败原因；`failures.json`、`report.json` 和看板失败提示展示历次原因，`reason` 仍保留最后一次原因。
- 细节图背景提示词去掉接触阴影要求，明确衣服边缘外不画投影、接触阴影或地面阴影；视觉自检只拦截肉眼明显的涂抹、色块、渐变或大片阴影，轻微明暗过渡与很窄的柔和阴影不再判不合格。
- 补充对应回归测试。

### v1.6.16（2026-12-24）

- 裁切规划解析跳过豆包 CLI 的 `session` 元数据，优先提取包含 `crop_1x1` / `crop_3x4` 的 JSON 对象，修复裁切规划全部报未知字段失败。
- 豆包仅返回 `[Image](https://...byteimg.com/...)` 链接未落盘时，自动下载图片到 `out/` 作为兜底；提示词要求将最终成图保存到 `out/`，禁止只返回图片链接。
- 主图提示词强化真实 `alpha=0` 透明背景要求，禁止黑/白/灰不透明底填充；曝光验收失败重试时反馈透明背景要求。
- 存在失败且没有任何精修成品时不再自动归档，保留待审核并记录 `auto_archive_failed`；部分失败归档时 `report.json` 标记 `incomplete`，送审卡片提示成品不完整。
- 修复送审摘要汇总 `(文件名, Verdict)` 元组时取 `.passed` 报错导致送审卡片发不出的问题。

### v1.6.15（2026-12-24）

- 取消每日出图次数限制：`assets/config.yaml` 模板的 `doubao.daily_task_limit` 默认由 `100` 改为 `0`（`0` 表示不限制）；已有工作区按自身 `config.yaml` 运行，把同名项设为 `0` 并重启控制台即可，旧 `daily_limit.json` 计数会被忽略。
- 使用说明同步更新：不再提示每日 100 张上限，并说明仍可通过 `doubao.daily_task_limit` 设为正整数启用每日限额。
- 补充默认模板不限制每日次数的回归测试。

### v1.6.14（2026-12-24）

- 多色主图提示词收窄版型基准用途：`in/版型参考.jpg` 只约束版型、衣长/袖长比例、轮廓、袖型与下摆、褶皱整理和摆放角度；颜色、面料纹理、缝线、部件结构及商标、logo、品牌标志、三角标、印花、刺绣、文字、五金刻字等一律以本颜色原图为准，禁止把版型基准上本颜色原图没有的商标或图案复制到成品。
- 视觉自检加强：`visual_check.md` 第 8 条与 `visual_verify.py` 配对说明明确，商标、logo、三角标、印花、文字等只按本项原图判断，不得以版型基准成品为准；版型基准上有而本项原图没有的标志出现在成品中视为凭空新增，判不合格并要求在 `issues` 写明位置。
- 补充多色主图防商标/图案泄漏的提示词与视觉自检测试。

### v1.6.13（2026-12-23）

- 细节图背景提示词加强：`seedream.py` 的有背景细节图提示词新增禁止涂抹、笔刷/笔触痕迹、修补块、色块、雾化与明暗不均，要求清理杂物后背景平滑一致、无擦除或补画痕迹且不把背景色涂到主体边缘。
- 视觉自检加强：`visual_check.md` 第 5 条要求细节图背景颜色均匀一致，出现明显涂抹、修补、渐变、色块或边缘擦除/补画痕迹直接判不合格，并要求在 `issues` 中写明具体位置。
- 补充细节图背景提示词与视觉自检回归测试。

### v1.6.12（2026-12-23）

- 单链路生图重构：Seedream 一次生成原比例成品，程序指标 + 豆包视觉自检（最多修改 3 次）后由识图模型决定 1:1 / 3:4 裁切框，本地从未超分原比例成品直接裁切缩放，仅在裁切块不足目标时局部超分；新增 `single_pass.py`、`crop_plan.py` 与 `crop_plan.md`，原比例成品 ESPCN 超分到长边 4096 归档到 `00_新建文件夹/`。
- 主图类（主图原比例、1:1、3:4、白底图、组合图）透明背景改由 Seedream 提示词直出 PNG，全程保留模型 alpha；删除内置 `softkey.py`、`segment.py` 抠图/掩膜流程，验收改为无掩膜口径（原比例主图只查曝光/高光，细节图保留曝光/高光/色偏与顾问项四角/ΔE/纹理）；模型返回不透明主图照常归档不拦截。
- 主图原比例归档改存 `<原文件名去后缀>.png`，细节图与水洗标保留原文件名；白底图由 1:1 主图透明结果居中派生，细节图 3:4 从原比例成品按框裁切后留白。
- 更新提示词 `seedream.md`、`visual_check.md`，删除旧链路模块与对应测试，补齐单链路、裁切、验证与透明背景测试。

### v1.6.11（2026-12-23）

- 豆包分类、品牌识别调用遇到 `service_unavailable`（共享服务连接超时，退出码 3）时自动等待重试（共 3 次），仍失败则在报错中附带 CLI 输出首行，且不触发占用群提醒。
- 新增 `03_成图/00_新建文件夹/`：每张参与优化的原图（每色主图、细节图、水洗标）额外生成一张原图同比例不裁剪的优化版，保留原文件名，归档与必需成品校验/局部重跑/驳回保留/控制台成品总览同步支持。
- 生图模型调用要求使用最高像素输出，提示词要求保持原图比例并明确禁止豆包调用工具、联网、编写/运行程序或对成图做任何后续处理；输出比例仅由提示词约束，不做硬性拦截，生成后由内置 ESPCN 超分模型拉到长边 4096（4K），并继续走统一验收与视觉自检流程。
- 三版一致性增强：原比例版主图/细节图/水洗标生成时附带对应普通 1:1 成品作为细节参考（只锁材质、纹理、走线、部件与文字，构图仍按原图取景）；多色非主推色原比例主图附带主推色原比例成品作为版型基准；视觉自检对原比例版同时给出原图与 1:1 成品，核对细节一致性。
- 常规 1:1 / 3:4 成品链路、普通提示词与验收口径保持不变。

### v1.6.10（2026-12-22）

- 尺码图 PSD 模板内嵌化：不引入 PSD 或大位图，把 1000×1000 / 750×1000 两套 PSD 的字段、
  字体风格、颜色与间距精简为约 2.9KB 的 `TEMPLATE` 声明内嵌在 `size_chart.py`；尺码按商品
  SKU 动态增减（XS/S/M/L 等），表格行高与内容整体居中，上下及左右留白相等；内嵌模板变化会
  使旧尺码图缓存失效并按新版式重做。
- 细节图 3:4 留白补齐：3:4 成品上下同样按 1:1 `detail` 留白标准加纯白留白边（默认各 10px），
  画面指标按剥去上下白边后的内容区验收，视觉自检不再把标准留白误判为空白条带。

### v1.6.9（2026-12-22）

- 受限品牌细节图避让：内置 annandelman、MIUMIU、PRADA、YSL、alexanderwang、celine、alo、dior、香奈儿
  9 个品牌及商标参考图；精修前仅对细节图识别是否命中受限品牌，命中的图片通过移动/放大取景或提示词避让
  带标志纽扣，不抠图；控制台「系统设置 → 品牌与商标」支持查看、新增品牌/商标、替换商标图片。
  品牌识别不把拉链头/拉片等五金上的普通图案、字母、数字、刻纹当作命中，拉链头原有图案保留不变。
- 多色主图：识别并保留每种颜色的主图；先出主推色主图作版型基准，其余颜色以主推色成品为版型参考、
  对应颜色原图为颜色参考，只换色不改变版型/构图；视觉自检核对多色版型一致，局部重跑非主推色主图时联动重做组合图。
- 分类去重：提示词收紧为仅同色同衣近重复连拍去重，不同角度/颜色不判重复；新增 dHash + 颜色缩略图
  图像相似度复核，拒绝明显不同角度/颜色的重复判定；修复校验重试成功后仍报分类失败的问题。
- 走线与拉链保真：主图/细节图提示词与视觉自检约束暗线不得改成明线、车线颜色/针距/粗细不变，
  拉链外侧挡布/门襟布与拉头/拉片不得省略，拉链头/拉片上的图案、字母、数字、刻纹原样保留；
  品牌标志避让收窄到被避让的标志/纽扣位置，避免误删拉链五金图案。
- 托盘与依赖修复：Windows 安装探测与 `doctor` 自检补充 `pystray`；supervisor 等控制台就绪后再拉起托盘，
  托盘失败写入 `<state>/tray.log`，修复装完重启后没有托盘图标的问题。
- 飞书兼容：`lark-cli` 不再传 `--as bot`，支持仅控制台/远程环境；送审通知失败记 `notify_failed` 后仍进入待审核，
  不再误标商品失败。
- 补充品牌避让、多色主图、去重复核、托盘依赖与提示词保真等回归测试。

### v1.6.8（2026-12-20）

- 细节图取景修复：非方形细节图参考图不再上下/左右补纯色空白，改为按可信主体中心裁成 1:1
  重点取景（掩膜不可信时居中），避免成品出现大片空白带和生硬截断；满幅衣身/面料特写不再被
  “背景占比不足”误判。
- 细节图扩画幅补齐：提示词取消“延展同色背景与留白”，要求 3:4 扩出的画幅用同一件衣物/面料的
  连续细节补齐（延续纹理、褶皱、缝线、罗纹等），禁止只填纯色背景、空白条带或把主体缩成中间一条；
  视觉自检新增“画面充实”检查拦截大片空白/纯色条带。
- 细节图 3:4 验收补全：在比例（0.75±1%）与 JPG 900×1200 基础上，按原图校验曝光、高光、四角、
  色偏、色差、纹理与部件计数；豆包视觉自检加入 3:4 对比项（附 1:1 成品对照，要求颜色、材质纹理
  与细节统一），失败以 `原图名（3:4）` 标识并支持局部重跑。
- 细节图背景统一取色改为主体掩膜外（排除 3px 光晕）中位色，不再只从四角取色。
- 补充细节图裁剪/扩画幅、3:4 验收与视觉自检、背景取色等回归测试。

### v1.6.7（2026-12-20）

- 修复细节图 Seedream 默认原生分辨率（1:1 `1536×1536`、3:4 `1330×1773`）被判像素不符而不断重跑：
  `refine._require_detail_image` 改为只校验画幅比例（±1%），比例达标后由流水线 `_fit_detail_to`
  规格化到 `1200×1200` 与 `900×1200`，不再因像素数要求模型重跑。
- 修复豆包自检把旧“像素不符”失败原因反复回灌 Seedream 提示词导致的自循环：
  `orchestrator._rerun_scope` 过滤历史 `成品比例/像素不符` 反馈但继续重跑对应图片；
  细节图提示词不再要求固定像素尺寸，`visual_check.md` 明确视觉自检不检查文件规格。
- 工作区官方提示词模板升级：本地未改动（仍等于官方基线）的模板自动同步官方更新，
  本地改过的文件不覆盖；旧工作区遗留的固定像素提示词随升级自动更新。
- 补充细节图默认像素规格化、旧失败反馈过滤与官方模板自动同步回归测试。

### v1.6.6（2026-12-20）

- 系统设置「细节图」「水印」两个页签合并为「水印与字体」：统一设置水印文案/字体/字号/颜色/位置、
  细节图背景色与上下留白、尺码图字体；支持上传自定义 TTF/TTC/OTF 字体（保存在工作区 `fonts/`）。
  新增 `fonts.size_chart` 配置，尺码图字体变化会使旧尺码图缓存失效并按新字体重做。
- 审核历史与逐图审核：每次已提交的审核决策都保留在「审核历史」（含打回后正在重做、旧轮次与已完成款），
  已审核款可点「再次审核」重新发起；修复提交审核后返回列表记录消失、iframe 下空状态重叠等问题。
- 主体保护：`softkey.subject_protect_mask` 在去底前识别不含透明度的主体掩膜，`soft_key` 对保护区域恢复
  原始 RGB 并强制不透明；排版取主体时已有 alpha 的抠图不再按颜色距离二次分割，避免高光/阴影被误伤偏色。
- 细节图 3:4 改为 Seedream 一次调用按提示词同次生成 1:1（1200×1200）与 3:4（900×1200）两张成品，
  3:4 独立构图保留完整主体，不再从 1:1 裁切派生；`verify_detail_3x4` 只校验比例（0.75±1%）与像素数。
- 主图、主图3x4、白底图统一为透明背景 PNG：白底图由铺白底 JPG 改为 1200×1200 RGBA 透明 PNG
  （主体居中、不铺白底），暂存与归档扩展名同步为 `.png`；`crop_main_3x4` 显式按 PNG 保存。
- 工作区模板补齐 `04_存档/`（含 `历史成图/`、`驳回/`）占位目录并纳入发布包；扫描与处理前幂等补齐
  `02_图片处理/` 目录结构，修复新旧款目录缺文件夹的问题。
- 新增字体、审核历史、细节图双画幅、主体保护、透明 PNG 与模板占位等回归测试。

### v1.6.5（2026-12-20）

- 已完成列表新增「重新运行」：每款已完成商品可直接整款从头重做，旧成品先移入 `04_存档/重新运行/<批次>/`，
  无需到审批面板逐张填写原因；读取队列、刷新素材和审核接口前自动对账，已完成但 `03_成图` 被手动删除或
  清空的款会转为失败并可重试/重新运行（`FinalsMissing` 不自动重试）。
- Seedream 成品颜色锚定：主图与细节图生成后按原图主体稳健分位数（p5/p50/p95）映射校正色偏、发灰与
  明暗偏移，主体掩膜可信时只改主体保留背景；`assets/rules/tone.yaml` 新增 `anchor` / `anchor_strength`
  配置并接入当前 Seedream 链路。
- 细节图预取景与构图保护：带背景的非方形细节图先等比放入方形画布、四周补目标背景色再送 Seedream，
  无背景材质特写先按主体位置裁好方形参考图；提示词增加取景保真约束；成品背景占比过低时判为过度放大或
  裁切并触发重试。
- 验收口径修正：细节图色差改为直接比较成品主体与原图主体，主体掩膜增加四角均匀性/边界可信度判断；
  新增高光溢出指标拦截成品大面积近白。
- 新增颜色锚定、细节图预取景/裁切保护、色差与高光验收、已完成款对账/重新运行等回归测试。

### v1.6.4（2026-12-19）

- 修复抖音排版成图颜色失真：细节图背景统一前增加四角中位色与边缘环均匀性校验，紧裁衣身/满幅面料
  不再被误当纯色背景整体平移；无背景材质特写跳过背景统一，保留精修原图颜色。
- 材质图折痕方向校正：无背景材质特写先逆时针旋转 45° 并裁中心内接正方形再交 Seedream 补全细节；
  45° 折痕要求限定到无背景材质图，同步移除材质特写的「明显褶皱必须熨平」冲突文案。
- 尺码图加入逐图审核看板：展示尺码表原图与 1:1 / 3:4 两张尺码图，支持标为不合格并填写原因；
  打回后移出已归档尺码图并清复用标记，只重做尺码图，不重跑主图/细节图也不清空已有精修产物。
- 修复控制台重试的断点续跑竞态：`requeue`/`reopen` 与 `start_task` 先写入 `run_now`、`resume_request`
  等标记再切到 queued，避免执行器抢先取任务时缺少续跑标记导致重新生图。
- 新增排版颜色失真、材质图旋转与提示词、尺码图看板/局部重做、重试续跑标记等回归测试。

### v1.6.3（2026-12-19）

- 修复大图抠图内存溢出：`segment_subject` 改为按行分块计算与四角背景色的颜色距离，
  不再把 6000×4000 原图整张转成 `float64`（单数组约 549 MiB），同时避免生成整图 `int64` 掩膜
  与重复的 RGB 副本；6000×4000 分割峰值内存从约 1533 MiB 降到约 206 MiB，掩膜结果保持一致。
- 新增 6000×4000 大图分割内存回归测试。

### v1.6.2（2026-12-19）

- 失败自动重试：开启自动定时处理后，临时运行异常（豆包占用、超时、网络等）的失败款按 2 分钟 / 10 分钟
  退避自动重新入队，单款单版本最多重试 2 次；续跑保留已生成成品，只补缺失或失败的图。开启自动处理前
  遗留的失败款也会自动纳入；`NameError`、`ImportError` 等代码级错误不自动重试。首次失败提示一次
  「将自动重试」，重试额度用尽后发送最终失败通知。
- 失败图片支持局部重跑：验收未通过仍只重跑未通过图片；待处理款「继续重跑」补上立即执行标记，
  窗口外也能马上执行。
- 队列熔断不再永久卡死：自动模式下连续 3 款失败暂停后冷却 30 分钟自动恢复（同一自然日最多自动恢复
  2 次，次日重新允许恢复）；自动关闭时仍保持人工恢复。
- 修复：控制台「重试」立即执行并启动执行器；HTTP/1.1 长连接复用请求体缓存导致的 501/参数串台；
  `deps.select_fn` 缺少 `parse_selection` 导入导致的选图阶段 `NameError`；控制台运行窗口与执行器
  判断窗口不一致（统一以 `service.run_window` 为准）。

### v1.6.1（2026-12-19）

- 控制台更新体验：页面右上角与「版本与更新」卡片显示 GitHub 仓库链接；页面打开时及每 5 分钟自动检查
  GitHub Release，发现新版本显示顶部提醒条与卡片摘要（可「稍后」关闭该版本提醒，新版本再次提醒）；
  `update_status` 返回 `repo`/`repo_url`/`latest` 缓存，手动检查仍可强制刷新。
- 豆包工作侧更新能力：`work_api.py` 新增 `update-check` / `update` 子命令（仅 supervisor 托管模式可安装），
  `SKILL.md`、README 与使用说明补充面向小白的「豆包工作常用指令」。
- 使用说明重写为小白易懂版（`抖店商品图自动处理-使用说明-v1.6.1.md`），新增直接对豆包工作说的常用口令。
- 安装依赖全自动：`app.bat` 在任意命令（`install` / `start` / `restart` 等）找不到 Python 3.10+ 时
  都会先自动安装 Python（`scripts/install_python.ps1` 国内镜像静默安装，失败再试 winget），
  目录候选解释器也会校验版本；失败提示改为交给豆包工作继续修复，不再要求用户手动安装 Python /
  配置 PATH / 找管理员。`SKILL.md`、README 与使用说明同步补充「安装失败由豆包自动排查重试」流程；
  安装提示文案改为引导点「一键安装」或交给豆包处理。
- 说明清理：README、SKILL、references、使用说明与工作区模板文档移除 ERP 表格相关说明，仅保留
  全部原图平铺 + 自动分类归档能力；`references/image-rules.md`、工作区模板说明与 `整理规则.json` 同步。

### v1.6.0（2026-12-19）

- 运行方式收口：新增统一入口 `scripts/app.py` / `app.bat`（install/start/stop/restart/status/
  open/logs/doctor/run-once），旧 `start_console.py` / `restart_console.py` 与根目录 bat 保留为
  转发薄壳；新增 `supervisor.py` 拉起并守护控制台、独立托盘与临时隧道，控制台重启以退出码 `42`
  通知 supervisor 重新拉起（当前款完成后才退出/重启，隧道不断）。
- 托盘改为独立进程 `scripts/tray_app.py`（单实例互斥、控制台健康检查），退出托盘不影响控制台；
  菜单补齐「打开日志目录」「退出控制台」「退出托盘」。
- 日志由 console 进程内 `setup_logging` 独占接管（非终端即接管，强制 UTF-8、2 MB×3 轮转、
  口令脱敏），supervisor 日志单独写 `<state>/supervisor.log`。
- 公网访问改为固定域名优先、临时隧道兜底：控制台「系统设置 → 公网访问」固定域名前置并标推荐，
  保存固定域名时自动关闭临时隧道；临时隧道期望状态写入配置，由 supervisor 托管启停。
- 新增跨进程执行锁 `pipeline/exec_lock.py`（`.state/executor.lock`）：控制台内执行器与
  `run.py` / `run_once.py` 互斥，避免重复处理同一批款。
- 计划任务改用 pythonw 启动 `supervisor.py`（修复 Apply 时误用 python 弹黑窗），只注册
  `ProductImageConsole` 一个任务，删除旧看门狗死分支；相对路径统一按技能根目录解析。
- 执行器并入控制台进程（`pipeline/executor.py` + 进程内 `ServiceManager`）：去掉 `run.py` 子进程、
  PID/心跳/停止标记文件与外部看门狗计划任务；`restart_console.py` 全部走 HTTP 接口优雅重启。
- 口令脱敏（`pipeline/sanitize.py`）：控制台日志与启动打印中的 `token`/审核路径一律替换为 `***`。
- 删除重复的审核服务实现，`review_server.py` 改为转发统一控制台的兼容入口；
  `config.yaml` 备份只保留最近 10 份。
- 拆分大文件：`review_routes.py`、`deps.py`、`executor.py`，控制台与审核页的 CSS/JS 抽到
  `pipeline/static/`，HTML 仅保留页面骨架。
- 文档：README 与使用说明补充提示词目录结构（工作区 `prompts/`、`categories/`、`.versions/`）
  及更新维护方法（控制台维护、手工修改约束、版本回滚与备份、升级覆盖边界）。
- 选图与逐图版本选择结果落 `selections` 表（查询优先读表，事件流水保留作审计并兼容旧库回退）。
- 统一日志（`logging_setup.py`，2 MB × 3 轮转并脱敏）与状态目录（`state_paths.py`）：
  新工作区默认 `.state/`（状态文件）与 `.state/staging/`（暂存产物），配置 `state.root` 可覆盖，
  旧配置继续沿用 `staging.root`。
- 水印通用化：文案、字体、字号、颜色、垂直位置改由工作区 `config.yaml` 的 `watermark` 段控制，
  控制台「系统设置 → 水印」可直接编辑保存并在执行器运行中热重启生效；留空不加水印，只作用于细节图，
  旧工作区默认无水印。
- 去品牌命名：入口改为根目录 `app.bat` / `scripts/app.py`，环境变量改为 `PRODUCT_IMAGE_WORKSPACE` /
  `PRODUCT_IMAGE_SUPERVISED` / `PIP_INDEX_URL`，计划任务改为 `ProductImageConsole`，内部 Cookie、响应头、
  托盘标识与便携 Node 目录同步通用化（旧 `ange_node` 仍兼容读取，旧同功能任务重装自动清理）；
  默认工作区目录名保留 `ange_doubao_workspace`。
- 远程更新：新增 `VERSION`（1.6.0）、`pipeline/app_version.py`、`pipeline/updater.py`、
  `scripts/build_release.py`、`.github/workflows/release.yml` 与控制台「系统设置 → 版本与更新」卡片；
  支持 GitHub Releases 检查、下载校验（SHA256 / 清单 / zip 路径安全）、等待当前款完成后平滑重启安装、
  requirements 变化在重启后新进程启动阶段自动 pip、失败回滚与 `last_result.json`（含回滚结果与备份路径）记录；暂存/备份统一在
  `<state>/updates/`，成功应用后清理暂存并按策略保留最近 1 份备份；`update.repo` 可覆盖仓库地址（`updater.GITHUB_REPO` 默认指向公开仓库 `warrenhero/doudian-product-images`）。
  控制台首次从旧版本升级到 1.6.0 仍建议重新运行一次 `安装.bat` 以迁移计划任务名。
- 修复 `app.bat` 使用 LF 换行且包含 UTF-8 中文内容导致 Windows 下批处理入口无响应：
  `app.bat` 改为 CRLF + 纯 ASCII，新增 `.gitattributes` 固定 `*.bat`/`*.cmd` 为 CRLF，
  发布包构建时统一把 `.bat`/`.cmd` 规范为 CRLF 并补充回归测试。
- 出图规格调整：Seedream 产物不再做超分；1:1 成品统一 1200×1200（主图/领带/细节图/白底图/规格图/组合图/水洗标），
  3:4 成品 900×1200 由 1:1 成品自动识别主体裁切派生（按主体位置取宽，主体完整不裁切）；
  旧工作区 `config.yaml` 里的旧尺寸验收规则在加载时自动迁移，提示词画布说明同步改为 1200×1200。
- 内置提示词补充主图专项要求：遵循原图样式、不生成看不见的细节、成人款版型与长短比例统一、
  衣袖自然顺垂不变弧形、产品清晰居中真实质感、场景贴合目标市场审美、配色高级光影通透。
- 细节图版式新增「细节图」设置：背景统一 `#EFEFEF`（默认，可在控制台自定义）、上下默认各留 10px 纯白边
  （可自定义）；材质图提示词改为以原图为准保留为展示材质人工特意做的折痕，折痕走向斜对角 45°
  （从左下到右上），主折痕完整清晰顺畅居中、真实质感、配色高级、光影通透。
- 修复白底软键把深色中性部件（深蓝拉链、内衬、扣子、五金）当阴影抠掉导致白底图出现白色缺口：
  主体判定纳入暗色中性像素，外圈只清浅中性灰投影；保留浅色衣身带深色 logo 的明度兜底。
- 强化细节图提示词：材质保真（织法/纹理/颜色原样保留，不得把平纹改成斜纹等）、
  部件与构图保真（不复制、不镜像、不拼接部件，避免一只袖子变两只）；
  主图补充结构保真，要求缝线/绗线/拉链位置与粗细不变。
- 豆包视觉自检：`pipeline/visual_verify.py` + `assets/prompts/visual_check.md`，验收后成对对比原图与成品，
  未通过并入 `Verdict`（`visual` 指标）并带问题重做，`verify.visual_check` 可关；失败只记审计不阻断交付；
  与分类/尺码/精修共用豆包每日调用计数（`doubao.daily_task_limit`，默认 `0` 不限制）。
- 提示词官方模板机制：`prompts.py` 新增 `.official.json` 基线与 `template_status` / `template_detail` /
  `save_template` / `apply_official` / `three_way_merge` / `merge_official`，控制台提示词卡片支持官方模板
  状态/差异/编辑/合并/恢复默认；`classify.md`、`size.md`、`retouch.md` 等纳入控制台编辑。
- 提示词效果闭环：`pipeline/prompt_advice.py` + `assets/prompts/suggest.md` + `/api/prompts/suggest`，
  按品类汇总打回与自动验收/视觉自检失败原因（`verify_failed`），由豆包生成最小字段修改建议，
  人工确认后填入表单保存，不自动改写提示词。
- 豆包工作侧薄封装：新增 `scripts/work_api.py`（status/progress/start/stop/restart/settings/set-detail/
  set-watermark/api），用 CLI 或自然语言映射调用本机控制台 API，`--json` 方便豆包继续处理。
- 使用说明同步更新为 `抖店商品图自动处理-使用说明-v1.6.0.md`。

### v1.5.7（2026-12-12）

- 提示词搬到工作区 `prompts/`（首次运行自动落盘，升级只补缺失文件），支持品类补丁与热加载；
  控制台「系统设置」新增「提示词」卡片：五个字段表单、合并预览、保存校验、最近 6 份版本与回滚，
  保存后下一次生图即生效，不需要重启控制台或执行器。
- 品类改为外套、裤子、上衣、连衣裙、配饰（领带作为配饰特例保留 90° 朝向校正），
  包袋不再转人工、改为自动出图；`classify.md` 与 `select.yaml` 同步调整。
- 打回原因仍由人工填写；控制台「提示词」卡片按当前品类汇总最近打回原因（原因 + 次数），
  点「写入」把「避免出现：…」追加到该品类的补充说明，由用户保存后生效；
  飞书一键打回没有逐图原因，记为「未标注」，不参与统计。
- 规则指纹把 `prompts/categories/*.md` 计入，`.versions/` 不计入。
- 控制台「系统设置 → 豆包账号」新增「生图会话记录」：按款汇总豆包 CLI 会话条数与占用空间，
  可单款「清理」或「清理全部已结束款」（运行中的款自动跳过）。豆包 CLI 没有项目概念，
  归组靠编排器单槽运行：每款开始前后会话目录的差集即该款的会话，记录在
  `<staging>/doubao_sessions.json`；删除的是本机缓存，不影响登录与后续生图。
- 公网隧道默认关闭（`review.tunnel_enabled` 默认 `false`），需要时在控制台手动开启；
  托盘左键单击和右键「打开控制台」改为打开本机地址 `http://127.0.0.1:8765/`，
  隧道地址失效不再影响本机打开页面；「复制访问链接」复制局域网地址，给同一 Wi-Fi 下的其他机器用。
- 公网隧道掉线自动重连：免费隧道常被服务端静默断开（tunnelmole 免费模式不自动重连），
  `tunnel.py` 改为守护子进程，退出后按 5s→60s 退避重新拉起并更新公网地址文件。
- 提示词新增「画面干净与颜色」：材质细节特写只保留最突出的褶皱，背景与边角做平整美化；
  所有图要求颜色干净通透，不加显灰、显脏的对比色（保真版不熨平衣物本身褶皱）。
- 已归档且有成品的款不再因提示词/规则变化自动重新入队：之前改提示词会让规则指纹变化，
  把已交付的款整款重做（表现为「打开控制台就在重跑已完成的款」）；现在保留已交付成品，
  归档但没有成品的异常款仍可自动补跑。
- 审核通知简化为一条纯文本：每完成一款只在群里发 `款名 · 批次 已完成并归档，请复核`
  加一行 `逐图审核：<链接>`，不再抽两张原图做预览、不再发带按钮的卡片；
  审核链接用局域网地址（`review.tunnel_enabled` 关闭时不读隧道地址）。
- 版本标签「熨烫版」改为「成品图」，审核页与文件名同步。
- 修复控制台「立即处理」返回 HTTP 501（长连接下 POST 请求体未读完，下一请求被解析成 `{}GET`）。
- 修复队列进度条「已耗时」恒为 00:00（进度快照时间戳误用带时区偏移的 `local_now`）。
- 修复「重启控制台」偶发杀完旧进程后脚本自身也没了、新控制台没起来（窗口停在
  「正在结束旧控制台进程…」）：结束旧进程前排除脚本自身及其父进程链，再按 8765 端口
  占用者补杀命令行匹配不到的 python 实例；每一步追加写到 `<staging>/restart.log`，
  异常会打印堆栈并以非 0 退出码结束，失败时提示端口占用者 PID 与 `console.log` 位置。
- 控制台「刷新」改为立即扫描监听目录：落定新款直接登记入队并提示数量，未落定（仍在复制）
  提示「资料还在写入」；解决自动处理关闭或窗口外新放素材刷新看不到的问题。
- 打开「自动处理」并保存时清除之前的暂停标记，并立即按运行窗口调度执行器；修复重新打开
  自动处理或改运行窗口后到点不启动的问题。
- 扫描提速：输入指纹不再逐文件读内容算 sha256，改为 stat（名称+大小+mtime_ns）摘要。
- 文档：使用说明新增「按品类调教提示词」一节（操作步骤、回滚、打回原因反哺、影响面）；
  README/SKILL 补提示词的生效范围（品类补丁只影响生图）、版本留档时机与升级不覆盖的边界。
- 使用说明同步更新为 `抖店商品图自动处理-使用说明-v1.5.7.md`。

### v1.5.6（2026-12-12）

- 控制台「系统设置」改为卡片式：6 项各成一张可折叠卡片，点标题展开/收起，
  收起时标题行保留状态胶囊（已登录 / 已停止 / 未运行）；右上角「全部展开 / 收起」一键切换，
  展开状态存 `localStorage`，刷新后保持
- 卡片内按钮收敛为三档：品牌色浅底 + 实心图标 = 该卡最常用的操作（立即处理、重新登录、
  保存群 ID、启动隧道、一键安装），灰框 = 次要操作，红框 = 不可逆（强制停止）；
  并按运行状态禁用无效按钮（隧道运行中不能再点「启动隧道」，执行器未运行时停止 / 重启置灰）
- 窄屏（≤900px）「环境与依赖」收成一行总状态（如「6/6 正常」），点标题展开/收起并记住选择；
  卡片标题、摘要、状态胶囊分行排列，修复折叠后残留大片空白（grid 行被 stretch 拉伸）
- 修复「公网隧道」状态说明显示 HTTP 访问日志（如 `[200 OK] GET /api/service Mozilla/5.0…`）：
  说明只取日志中真正的报错行，过滤访问日志和 `AggregateError:` 这类无上下文的行
- 使用说明同步更新为 `抖店商品图自动处理-使用说明-v1.5.6.md`

### v1.5.5（2026-12-12）

- 逐图审核页改为「最近 24 小时」口径，右上角新增时间下拉框，可按日期翻历史批次；
  列表按“待审核 / 已完成·可复核”分组折叠，自动重跑用尽的款可直接在控制台
  「继续重跑 / 人工接手」（与飞书卡片走同一条决策通道，按轮次去重）
- 飞书卡片按钮改为零配置自适应：`feishu.callbacks` 默认开启，执行器启动时自动探测
  `card.action.trigger` 订阅，收到 ready 标记才让卡片带按钮；未订阅时记一次日志后
  停止重试，卡片降级为纯通知，审核走控制台
- 修复即使订阅成功也收不到点击：`parse_action` 原来只认嵌套事件结构，
  lark-cli 输出的是扁平字段（`action_value` / `form_value` / `operator_id` / `timestamp`），现已两种都兼容
- 每日生图上限 100 张：调用层按本地自然日计数并加文件锁，额度用尽的款回到队列
  （保留已生成的图、不计失败），次日自动继续
- 审核提醒/过期时间改读 `feishu.review_timeout_hours` / `expire_hours`，不再写死
- 审核 token 改为按事件索引直查（`events_review_link` 索引），不再全表倒序扫描
- 尺码表输入未变化时复用上次识别结果，不再重复调用豆包
- `assets/config.yaml` 模板只保留相对路径，运行配置一律取工作区 `config.yaml`，交付包不带开发机路径
- 清理 `console_server.py` 里 `on_done` 重复定义（pyflakes redefinition）
- 控制台「系统设置 → 公网隧道」新增「固定域名」：填了写回 `review.base_url`，
  所有分享链接（卡片、看板、控制台）都改走该域名，且不再依赖临时隧道；留空恢复自动地址
- 访问口令固定：首次启动把口令写回 `config.yaml` 的 `console.token`，暂存目录被清也不再换新；
  控制台收到对不上的口令时会按口令文件重读一次，避免页面拿着新链接一直 401
- `restart_console.py` 除本目录的 `console.py` 外，也认「`console.py` + 同一个 `config.yaml`」
  的进程：程序装在两个位置时不会再出现「重启了但旧实例还占着 8765」
- 修复「lark-cli 明明已登录、控制台却显示飞书未登录」：自检和后台任务原来会把
  `HERMES_HOME` / `OPENCLAW_HOME` 从子进程环境里删掉，lark-cli 因此读到另一份（空的）
  workspace 配置；现在统一沿用控制台自己的环境，登录、查状态、发卡片落在同一份配置上
- 控制台改为 pythonw 后台启动：`启动控制台.bat` 起来后自动退出、不留黑窗口，
  日志写到 `<staging>/console.log`；开机自启（计划任务 / Run 键）与看门狗也用 pythonw
- 右下角新增托盘图标：双击用带口令的链接打开控制台，右键可复制链接 / 重启 / 退出；
  重复双击 `启动控制台.bat` 时若控制台已在运行，直接打开页面而不是报端口占用
- 修复非管理员机器上开机自启丢条目：`Add-RunEntry` 对已存在的 Run 键执行
  `New-Item -Force` 会清空整个键，连写两条时前一条被抹掉；改为键不存在才创建，
  并加写后回读校验；`schtasks` 兜底 `/TR` 引号也按它的规则转义
- 使用说明同步更新为 `抖店商品图自动处理-使用说明-v1.5.5.md`

### v1.5.4（2026-12-11）

- 出图口径收敛为单版本（美观导向）：不再区分保真版/熨烫版，只出熨平褶皱、左右对称、
  收腰款修腰线的一版，以电商观感为准；保真/熨烫两段提示词仍分开占位，避免同一份
  提示词既要求保真又授权熨烫
- 细节图 6000×4000 裁 1:1 改为按主体 bbox 中心取窗口，贴边的袖口/领口不再被居中裁掉
- 主图与主图3x4 都保持透明背景 PNG（新增画布区 RGB 恒为白），白底图仍单独铺白生成；
  归档时不对透明通道做拍平
- 使用说明同步更新为 `抖店商品图自动处理-使用说明-v1.5.4.md`

### v1.5.3（2026-12-11）

- 修复全新机器装完没有飞书审核群、chat_id 一直为空：`install_all.py` 在第 1 步建工作区时
  lark-cli 还没装，建群被跳过；现在第 4 步装好 lark-cli 后会补建一次
- 查找 lark-cli 改用 `find_cli`，能识别 npx 装到 `~/.lark-cli/bin`、尚未进入 PATH 的情况；
  之前 `shutil.which` 找不到会误判“未安装”并跳过建群
- 控制台「重新登录」飞书成功后自动补建审核群并写回 chat_id；已有安装升级后，
  控制台启动时若 chat_id 为空也会尝试补建一次
- 修复公网控制台链接远程打开被 401 挡住：系统设置里展示的公网地址现在自动带
  `?token=` 访问口令；送审卡里的控制台链接也优先使用隧道公网地址
- 审核群建好后，审核卡片发送失败不再影响自动归档；失败会记录 `notify_failed` 事件
- 修复成品总览里主图/主图3x4 显示成黑底：透明 PNG 的透明区域 RGB 可能是黑色，
  控制台缩略图现在先合成白底再转 RGB；3:4 新增画布区 RGB 固定为白，继续保留透明背景
- 细节图验收新增「整体亮度」硬性项：原图明亮、成品却近黑或出现大面积纯黑时判失败，
  自动带原因重跑该张，不再把黑图/半成品送审
- Seedream 产物目录里同时有预览图、蒙版或参考图副本时，按文件体积取最大那张，
  避免误把蒙版当成品
- 修复队列连续失败自动暂停后，控制台没有恢复入口：状态栏显示「队列已暂停」并给出
  「恢复队列」按钮，调用 `/api/service/resume-queue`
- 修复审核看板提交失败或提交空表单后这一款从待审核列表永久消失：动作未生效时撤销
  本轮决策占位；空 selections/rejections 现在直接返回 400 提示
- 修复看板打回后执行器没在运行、任务一直停在排队：提交打回会顺带启动执行器
- 修复看板「提交重做」丢失未标不合格图的版本选择，下一轮归档会退回默认版本
- 「全部未完成」现在先扫描监听目录，把执行器还没入库的新素材也拉进队列
- 修复浅色主体（白/米白/浅灰）被整片清成透明：soft key 在暖色掩膜落空时退回明度
  掩膜；构图归一不再用颜色距离掩膜清不透明输入的 alpha（只借它定位 bbox）
- 主图 3:4 保留透明背景（PNG，与 1:1 主图一致），新增画布区 RGB 恒为白，
  避免丢 alpha 的查看器/平台渲染成黑边
- 领带主图按规则出 5982×5982，不再统一压到 4000（此前会被尺寸验收打回）
- 安装.bat 在 install_all 建好 .venv 后重新探测解释器，后续步骤统一用 venv 里的 Python
- 控制台默认找到工作区 `config.yaml`（不再指向技能目录）；一键安装的工作区根取
  config.yaml 所在目录，监听目录改到网络盘也不会装错地方
- 修复单次运行（`run_once.py` / `run.py --once`）永远不入队新素材：单轮没有第二次扫描，
  已静置够 `settle_seconds` 的目录现在按文件 mtime 当轮落定；常驻执行器行为不变
- 用户原图统一按 EXIF 方向转正（`pipeline/imaging.open_upright`）：手机竖拍照片不再
  横向进入参考图、缩略图与面料裁切
- Seedream 产物挑选排除名字像参考图/输入图的副本后取最大，避免把参考图当成品
- 分割兜底：白底上的米白/浅灰主体颜色距离不过阈值时改用明度差，且只接受不贴四边的
  整块区域，满幅面料纹理不会被误判为主体
- 执行器重启保留原手动/自动语义：自动模式重启后仍由运行窗口决定启停，不再变成永久手动
- 出图口径回归单版本：只出美观导向的一版（熨平褶皱、左右对称、修腰线，以电商观感为准），
  不再区分保真版/熨烫版；保真/熨烫两段提示词彻底分开占位，避免同一份提示词既要求保真
  又授权熨烫
- 细节图 6000×4000 裁 1:1 时按主体 bbox 中心取窗口，贴着画面边缘的袖口/领口不再被
  居中裁掉

### v1.5.2（2026-12-09）

- 修复安装最后一步失败：`requirements.txt` 的中文注释在中文 Windows 上被 pip 按 GBK 读取，
  报 `UnicodeDecodeError`，导致所有镜像都装不上；注释改为 ASCII，并加回归测试
- 修复 npm / npx 调用失败（`WinError 2`）：Windows 上它们是 `.CMD` shim，必须传解析后的
  完整路径；同时会到 `%APPDATA%\npm` 与 `~/.lark-cli/bin` 查找刚装好的豆包 / lark-cli，
  PATH 未刷新也能识别
- 新增 Node.js 自动安装：`scripts/install_node.ps1` 从 npmmirror 下载 LTS 便携版解压到
  `%LOCALAPPDATA%\product_image_node`（免管理员、不弹 UAC），失败再走 winget
- 豆包 CLI 安装后先验证能实际运行（`doubao --version`）；shim 存在但包文件缺失时
  自动卸载重装
- 飞书登录兼容新版 lark-cli：未初始化时自动执行 `config init --new`，把授权链接打印到
  控制台任务日志，授权完成后继续 `auth login`
- 修复子进程中文输出解码：统一 `errors="replace"`，避免 `ensure_group.py` 等输出触发
  `UnicodeDecodeError` 导致建群/发卡静默失败
- 计划任务注册被拒（`0x80070005`）时自动回退：先 `schtasks`，再写 HKCU Run 开机自启；
  看门狗新增 `--loop 120` 常驻模式，供注册表自启使用
- 豆包 npm 安装加 `--foreground-scripts`；失败时读取 npm debug 日志末尾输出（含 errno），
  C 盘可用空间不足 3GB 时给出提示

### v1.5.1（2026-12-09）

- 修复全新机器安装卡死：`安装.bat` 不再依赖 winget 的 Microsoft Store 源，优先从华为云 /
  npmmirror 镜像静默安装 Python 3.11（新增 `scripts/install_python.ps1`），失败再用
  `--source winget` 兜底
- 首次运行生成 `config.yaml` 不再强依赖 PyYAML：缺少 yaml 时按模板文本替换路径写入
- Python 依赖安装依次尝试清华 / 阿里 / 中科大 / 官方源，失败时把 pip 的最后一个错误写进日志；
  venv 安装失败会回退到系统 Python `--user` 再试一次
- 依赖导入失败时报告具体缺失模块，便于定位

### v1.5（2026-12-09）

- 同款内最多 3 个 Seedream 会话并发生图；商品之间仍串行
- 验收通过后先自动归档到 `03_成图/`，任务显示“已完成·可复核”；复核标为不合格的图移到
  `04_存档/不合格/<批次>-r<轮次>/`，同版本只重做这些图并重新归档
- 控制台「立即处理」支持选单款或全部未完成（`POST /api/tasks/run-all`）
- 审核正式只走控制台：`feishu.callbacks` 默认关闭，卡片只通知、不带按钮
- 控制台「系统设置」新增公网隧道卡片，`review.tunnel_enabled` 默认开启，控制台启动自动拉起
- 尺码图按画幅分目录：1:1 方图放 `模特尺码图/`，3:4 长图放 `模特尺码图3x4/`
- `feishu.identity` 默认 `bot`；旧版或受限 lark-cli 拒绝 `--as` 时自动去掉该参数重发，也可显式留空
- 使用说明改名为 `抖店商品图自动处理-使用说明-v1.5.md`

### v1.4（2026-12-05）

- 统一控制台：`scripts/console.py` 成为唯一 Web 入口，固定 `8765`；队列、成品总览、
  逐图审核、系统设置四个页签合并，原 8767 管理面板与独立审核端口不再使用
- 执行器与 Web 分离：`scripts/run.py` 只做扫描、执行、心跳与卡片回调，不再启动 HTTP；
  控制台可启动/停止/重启/立即处理，停止默认等当前款完成，`强制停止` 才中断进程树
- 自动处理默认关闭：控制台常驻但不开跑，需在「系统设置」打开 `auto_enabled`；
  运行窗口、扫描间隔可在面板修改，保存后原子写回 `config.yaml` 并备份
- 系统设置新增豆包/飞书账号状态、登录、退出（后台任务原样显示链接/二维码），
  以及飞书审核群 `chat_id` 保存与测试消息
- `install_tasks.ps1` 只注册登录时启动 `ProductImageConsole`，不再注册业务定时任务与看门狗
- 送审只发审批卡片，不再逐张推送图片；每轮审核全量展示磁盘上的成品（含水印的排版图）
- 部分重跑不再清空整个 `layout/`，未重做的排版图保留；主图部分重跑会带入其他颜色旧主图，
  用于重算白底、规格与组合图
- 新增 `03_成图/细节图3x4/`：由已审核的 1:1 细节图居中裁切派生 3:4（900×1200），
  保持全高、左右各裁 150px；文件名与 `细节图/` 同名同序，不单独送审
- 分类新增 `wash_label`（水洗标/成分标）；`model_size` 明确覆盖手写尺码表与混拍桌面杂物；
  水洗标走 Seedream 美化（摆正、去透视反光、干净背景，文字原样保留）后落到 `03_成图/水洗标/`
- 新增 `03_成图/模特尺码图3x4/`：尺码长图本身就是 750×1000（3:4），归档时复制一份，
  内容与 `模特尺码图/尺码图.jpg` 相同，供按 3:4 位置取图
- 交付形态改为独立程序：提供 `安装.bat`（依赖 + 工作区 + 计划任务）与 `启动控制台.bat`；
  使用说明不再要求导入豆包工作
- 首次运行自动创建飞书审核群：机器人建群、拉当前用户进群、直接把用户设为群主，
  写回 `config.yaml`；`assets/config.yaml` 的 `chat_id` 改为空，避免把开发群带到客户环境
- 新增看门狗 `scripts/watchdog.py` + 计划任务 `AngeWatchdog`（每 2 分钟），
  控制台崩溃或卡死后自动拉起；`envcheck` 的「一键安装」升级为 `install_all.py`，
  自动补 Node、豆包 CLI（官方 npm 源，失败回退镜像）和 lark-cli（`npx @larksuite/cli@latest install`）
- 使用说明改名为 `抖店商品图自动处理-使用说明-v1.4.md`
- 控制台左栏改为「环境与依赖」折叠卡片：运行依赖逐项列出 Pillow/numpy/opencv/PyYAML，
  豆包/飞书显示账号简称、展开可见完整 ID/名称；每张卡片内含安装/登录命令与
  「一键安装 / 修复」按钮，不再只在设置页提供全局入口
- 执行器「心跳已过期」改为「未运行 · N 分钟前」：执行器按需启动，停止后心跳文件仍在，
  不再按异常告警；环境自检移除上品技能（`doudian-listing`）检测
- 修复登录任务详情轮询的 `UnboundLocalError`：点击「重新登录」不再报错，二维码与
  终端输出恢复正常轮询
- 系统设置卡片统一为白底 + 角色化图标，取消整块橘黄底色；字号整体调大、分区更清晰
- 新增 `pipeline/upscale.py`：Seedream 只能出 1–2K，主图/细节图生成后先用内置 ESPCN 超分
  模型（`assets/sr/`）补到画布长边（4000 / 6000），再裁切构图，避免把 2K 图硬拉到 4K；
  模型缺失或 cv2 无 `dnn_superres` 时退回 Lanczos，不影响出图
- 依赖由 `opencv-python` 改为 `opencv-contrib-python>=4.10,<5`：超分模型是 TensorFlow
  冻结图，OpenCV 5.x 移除了 TensorFlow importer

### v1.3（2026-12-05）

- 目录结构对齐 Claude Skill 标准：入口脚本与 `pipeline/` 并入 `scripts/`，依赖清单放
  `scripts/requirements.txt`；`references/` 只放生图规则；`prompts/`、`rules/`、配置模板
  与工作区模板移入 `assets/`；`README.md` 与使用说明保留在根目录方便查阅
- 使用说明文件名带版本号（v1.3 时为 `抖店商品图自动处理-使用说明-v1.3.md`），
  `README.md`、`SKILL.md` 内的引用一并更新
- 删除根目录旧版《安歌商品图技能使用说明 v1.0》，使用说明只保留技能内一份，避免版本不一致
- 分类阶段新增同色同构图去重：只保留最好的一张，其余记入 `duplicates`，不复制、不参与后续处理
- Seedream 熨烫版允许适度美化：明显褶皱熨平，正面平铺完整衣服尽量左右对称
  （袖长、领口、门襟、兜帽等），收腰款修出腰线，不改变款式结构

### v1.1（2026-12-05）

- 新增模特尺码图：`model_size` 原图交给豆包识别成表格 JSON，本地校验后用 Pillow 渲染
  750×1000 与 1000×1000 两张，归档到 `03_成图/模特尺码图/`；数字只搬运不重绘，
  识别存疑仍出图，送审卡提示核对
- 新增管理面板：队列、状态分组、失败原因与重试、成品总览；随常驻服务启动，
  `run_once.py --open-console` 可交互拉起并打开浏览器
- 管理面板改为局域网可访问（`0.0.0.0:8767`）并加访问口令，飞书送审卡同时带
  审核看板与管理面板链接
- 面板左栏精简，移除「账号不对？这样换」帮助块
- 技能更名为「抖店商品图自动处理」，`name` 改为 `doudian-product-images`，
  说明中去掉公司名

### v1.0（2026-12-05）

- 商品图自动处理全链路：缩略图 → 视觉分类选图 → 熨烫版精修 → 排版 → 验收
  → 飞书送审 → 归档 `03_成图/`（主图、主图3x4、白底图、规格图、细节图、细节图3x4、水洗标）
- 首次运行自动建工作区、安装依赖、检查豆包/飞书登录；规则指纹变化会触发老款重跑
- 逐图审核看板（一次性 token）与公网隧道，支持逐图选版、标不合格只重做该图
- 与 `doudian-listing` 0.4.1 共用模板契约
