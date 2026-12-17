# 抖店商品图自动处理

员工把 ERP 表格和原图平铺放进 `D:/ange_doubao_workspace/商品素材库/<商品编码>/01_原始资料/`，服务自动发现并依次完成：
表格归类 → 图片缩略图 → 一次视觉调用做分类选图 → 成品图生成（单版本，同款内最多 3 路并发）→ 排版 → 验收 → **自动归档** → 飞书送审；
验收通过后先按商详命名复制到该款的 `03_成图/`（主图/主图3x4/白底图/规格图/细节图/细节图3x4/模特尺码图/模特尺码图3x4/水洗标），任务显示“已完成·可复核”，人工复核时标为不合格的图会移出成图并局部重做。

`scripts/console.py` 是唯一常驻 Web 入口（固定 8765）：队列、成品总览、逐图审核、执行器与账号设置
都在同一个面板里。执行器运行在控制台进程内（后台线程），不再拉起 `run.py` 子进程，也不再用 PID/心跳/停止标记文件；`scripts/run.py` 仅保留为独立调试 CLI（不启动 HTTP）。自动处理默认关闭，可在面板里打开。

设计文档：`docs/superpowers/specs/2026-12-01-商品图自动处理链路-design.md`

日常操作、配置项与依赖清单见 `抖店商品图自动处理-使用说明-v1.5.7.md`。

## 目录约定（单品）

```
<商品编码>/
  00_说明/                    模板自带说明与机器可读规则
  01_原始资料/                用户唯一要管的目录：ERP 表格 + 全部原图，平铺，只读
  02_图片处理/
    00_表格/                  intake 复制的表格
    01_识别/                  识别清单_<批次>.json
    02_已分类/<用途>/         main/white_bg/detail/wash_label/model_size/spec/unknown 的中文目录副本
    03_待审核/                预留
    04_加工中间/缩略图/       1280px 缩略图，只给视觉模型看
    05_审核记录/              预留
  03_成图/                    验收通过后自动按商详顺序归档的成品；人工复核可标不合格后移出
    主图/                     01_组合图.png、02_<颜色>.png（单色为 01_主图.png）
    主图3x4/                  与主图同名同序的 3:4 成品（由 1:1 主图裁切，3000×4000）
    白底图/                   白底图.jpg；多色为 白底图_<主推色>.jpg
    规格图/                   <颜色>.jpg；单色为 规格图.jpg
    细节图/                   01_细节图.jpg、02_细节图.jpg…
    细节图3x4/                与细节图同名同序的 3:4 成品（由 1:1 细节图居中裁切，900×1200）
    模特尺码图/               尺码图.jpg（1000×1000，1:1）
    模特尺码图3x4/            尺码图.jpg（750×1000，3:4）
    水洗标/                   01_水洗标.jpg（Seedream 美化，1200×1200，文字原样保留）
  04_存档/驳回/<批次>/        每次不合格重跑前保留 refined/layout/preview
  04_存档/不合格/<批次>-r<轮次>/  人工复核标为不合格的成品（保留 03_成图 相对结构）
  05_日志/<批次>.json         每步追加审计（intake/materialize/refine/layout/verify/review/archive）
```

旧版归档目录 `新建文件夹/`、`抖音/` 不再写入；已存在的文件保持原样，不迁移、不删除。
`_通用图/` 在库根，flat 扫描时跳过下划线目录，不参与单品处理，也不会复制进款目录。

## 链路

1. `intake`：表格按扩展名复制到 `00_表格/`；图片生成 1280 长边缩略图；psd/pdf 等记入 skipped，原件不动。
2. `classify`：缩略图交给豆包做一次视觉调用，输出每张图的用途、是否有背景、品类、材质、颜色分组；
   同色同构图的重复图在这一步去重，只保留最好的一张，其余记入 `duplicates` 不参与后续处理；
   校验失败带反馈重试 1 次，仍失败直接报错，不猜。
3. `materialize`：按用途把原图复制到 `02_已分类/`（重复图只记录、不复制），
   并写 `01_识别/识别清单_<批次>.json`。
4. `refine`：同款内最多 `doubao.parallel_tasks`（默认 3）个 Seedream 会话并发；每个颜色每版本一张主图（Seedream → ESPCN 超分补到画布长边 → 4000×4000 → soft key RGBA）；主推色白底；
   每色规格图；多色组合图；细节图逐张走模型整理版型与褶皱；
   水洗标逐张走 Seedream 摆正、去反光与干净背景，等比 contain 到 1200×1200（文字原样保留）。
   某个会话被判定为占用时，线程池结束后串行补跑一次；仍失败才记该图失败。
5. `layout`：细节图按版本各出一张 1200×1200，灰底 `#DCDBD5` + 白色品牌字。
   `detail3x4`：归档时把排版好的 1:1 细节图按 3:4 居中裁切（保持全高、左右各裁
   150px，900×1200），不调生成模型。
   `size_chart`：分类为 `model_size` 的原图交给豆包读成表格 JSON，校验后用 Pillow
   按 `assets/rules/size.yaml` 渲染 750×1000 与 1000×1000 两张尺码表（数字原样搬运，不生图）。
6. `verify`：主图按构图/宽度/IoU 验收，细节图按尺寸/部件/ΔE/纹理验收，派生产物只查可打开与 1:1。
7. `review`：验收通过后**先自动归档**到 `03_成图/` 并置为 `archived`（控制台显示“已完成·可复核”），
   再发飞书卡片和逐图看板；看板逐张确认成品图，标不合格并写原因后，把对应成品移到
   `04_存档/不合格/<批次>-r<轮次>/`，同版本只重做这些图并重新归档。自动重跑超过上限仍不过的，
   发“待处理”卡片；自动归档失败则保持待审核，不影响人工复核。
8. `archive`：按看板选择归档到 `03_成图/`，未选择时使用唯一版本（成品图）；人工点“合格”只记录决策，
   若选择了非默认版本则按选择幂等重归档。每张 1:1 主图同时裁出同名 3:4（3000×4000，主体不裁切）
   落到 `主图3x4/`；细节图 3:4（900×1200，居中裁切不切主体）随 1:1 一起落到 `细节图3x4/`；
   识别出的尺码表按画幅分目录：1:1 方图落 `模特尺码图/`，3:4 长图落 `模特尺码图3x4/`
   （两张都是 `尺码图.jpg`）；水洗标美化成品落到 `水洗标/`。

对外展示的版本号在正式发布前统一为 `0.<版本>.0`（首版 0.1.0），
内部与暂存目录仍用整数版本 `v<version>`；映射见 `scripts/pipeline/versioning.py`。

命名平铺在 `refined/` 与 `layout/`：
`主图-<颜色>-成品图.png`、`白底图-成品图.jpg`、`规格图-<颜色>-成品图.jpg`、
`主图-组合-成品图.png`、`细节图-<i>-成品图.jpg`（单色款省略颜色段）。
当前 `config.yaml` 的 `variants` 只配置 `iron`，版本标签为 `成品图`。

## 提示词与品类

- 工作区 `config.yaml` 同级的 `prompts/` 是运行用提示词：`classify.md`（分类）、`retouch.md`
  （抠图/修图）、`seedream.md`（生图）、`size.md`（尺码识别）加 `categories/`（外套、裤子、上衣、
  连衣裙、配饰五个品类补丁）。首次运行时从技能里的 `assets/prompts/` 复制；升级只补缺失文件，
  客户改过的内容不会被覆盖；`config.yaml` 的 `prompts_root` 可显式指定别的目录。
- `select.md` 随包附带但当前没有代码读取（选图数量与朝向在 `assets/rules/select.yaml`），
  编辑它不生效。
- 品类补丁只作用于 Seedream 生图提示词（`prompts.seedream_template` → `refine.py`）；
  分类、抠图、尺码识别的提示词只能直接改工作区对应 `.md`，控制台没有入口。
- 合并规则：基础模板里可覆盖的段落用 `<!-- block: 名称 -->…<!-- /block -->` 包住，
  品类文件只写要改的 block（`texture` / `parts` / `shape` / `forbid` / `extra`），
  没写的沿用基础版，写成空 block 表示删除该段。旧品类 `knit`/`woven` 归到 `top`，
  `bag`/`tie` 归到 `accessory`。
- 占位符在运行时由代码填充：`{{part}} {{color}} {{canvas}} {{background}} {{beautify}}
  {{iron}} {{detail}}`，其中 `{{detail}}`（细节图只留最突出褶皱、背景边角平整）文案写在
  `pipeline/seedream.py` 的 `build_prompt` 里，客户改不了；水洗标走 `_wash_template` 独立分支。
- 热加载：按文件 mtime+size 缓存，保存后下一次生图就用新内容，不用重启控制台或执行器。
- 版本：控制台「系统设置 → 提示词」保存**完成后**把整套提示词留档一份，只保留最近 6 份，可一键
  回滚；回滚前也会先给当前内容留一份。首次保存前工作区里的出厂品类补丁不单独留档，需要保留就先
  复制 `categories/<品类>.md`。
- 反哺：审核页打回原因按品类记入事件；提示词卡片下方列出当前品类最近的高频原因，
  点「写入」把「避免出现：…」追加到补充说明，由用户确认保存后生效。
- 影响面：`rules_fingerprint` 计入 `prompts/**/*.md` 与 `prompts/categories/*.md`（不含
  `.versions/`），改提示词后排队/待审核/失败的款会按新内容新开一版重做；已归档且 `03_成图/`
  有成品的款不再自动重做。
- 品类同时决定选图数量（`assets/rules/select.yaml`）：外套/裤子/上衣/连衣裙 4–7 张细节图，
  配饰/领带 4–6 张；领带额外做 90° 朝向校正，包袋已改为自动出图。

## 目录结构

按 Claude Skill 标准组织：根目录放 `SKILL.md` 与两份人读文档，代码、其余文档、静态资源各归一个目录（运行产物落在工作区的 `.state/`，不属于技能结构）。

```
SKILL.md                   技能入口
README.md                  本文件（技术细节）
抖店商品图自动处理-使用说明-v1.5.7.md   使用手册
交付清单.md                 交给客户/管理员时的打包与装机清单
安装.bat                   一键安装（依赖 + 工作区 + 计划任务）
启动控制台.bat             双击启动控制台（后台运行、窗口可关；已在运行就直接打开页面）
重启控制台.bat             双击重启控制台（先等执行器处理完当前款）
scripts/                   可执行入口
  check_env.py             环境自检
  bootstrap.py             建/补齐工作区
  install_all.py           一键安装：Python 依赖 + 工作区 + 外部 CLI
  ensure_group.py          首次运行创建飞书审核群（bootstrap 子进程调用）
  console_url.py           打印带口令的控制台链接（--open：已在运行就直接打开页面）
  start_console.py         双击「启动控制台」的实际入口：后台拉起控制台再开页面
  restart_console.py       重启控制台（全部走 HTTP：优雅停执行器 → 旧进程退出 → 拉起新进程）
  run_once.py              单次入口（自动拉起控制台）
  run.py                   独立执行器调试 CLI（不监听 HTTP；默认由控制台进程内线程运行）
  review_server.py         兼容入口：转发到统一控制台（原单独审核看板已合并）
  console.py               统一常驻控制台（唯一 Web 入口 + 进程内执行器，固定 8765）
  tunnel.py                公网隧道
  resend_card.py           刷新卡片链接
  install_tasks.ps1        计划任务（只注册 AngeConsole 登录自启；不再注册看门狗）
  probe_ab.py              A/B 探针
  requirements.txt         依赖清单
  pipeline/                业务模块（settle、orchestrator、deps、executor、intake、classify、
                           audit、doubao、seedream、upscale、softkey、refine、verify、layout、
                           size_chart、staging、feishu、feishu_group、install_cli、store、
                           state_paths、logging_setup、sanitize、health、workspace、prompts、
                           review_dashboard、review_routes、console_server、console_launcher、
                           console_ui.html、review_ui.html、static/（CSS/JS）、jobs、
                           service_manager、proc、tray）
references/                文档
  image-rules.md           生图规格与验收口径
assets/                    静态资源
  config.yaml              工作区配置模板（不含 chat_id，首启自动建群后写入）
  prompts/                 classify.md、size.md、seedream.md、retouch.md、select.md
                           categories/*.md（五个品类补丁）
  rules/                   intake.yaml、select.yaml、tone.yaml、layout.yaml、verify.yaml、size.yaml
  sr/                      ESPCN_x2.pb、ESPCN_x4.pb（超分模型，缺任一文件则退回 Lanczos）
  workspace/               工作区目录模板
```

## 运行

```powershell
python scripts/console.py --config D:/ange_doubao_workspace/config.yaml
                                     # 唯一常驻入口：统一控制台 + 执行器调度（8765）
python scripts/console.py --config D:/ange_doubao_workspace/config.yaml --host 127.0.0.1
                                     # 只允许本机访问

python scripts/run.py --config D:/ange_doubao_workspace/config.yaml
                                     # 独立执行器调试 CLI（不启动 HTTP；不要与控制台同时跑）
python scripts/run.py --once         # 跑一轮后退出（扫描+入队+执行一款）
python scripts/run.py --scan-only    # 只扫描入队，不执行、不收卡片
python scripts/run.py --requeue TASK # failed 的款重新排队
python scripts/run.py --reopen TASK  # manual_required/handed_off 重新排队
python scripts/run.py --resume-queue # 解除连续失败暂停

python scripts/run_once.py           # 自动建工作区 + 跑一轮（自动拉起控制台）
python scripts/run_once.py --open-console
                                     # 交互调用：拉起控制台并打开浏览器
```

- 统一控制台固定 `0.0.0.0:8765`，链接形如 `http://192.168.x.x:8765/?token=…`，手机同网可开。
  页面四个页签：
  - **队列**：状态分组、失败原因与重试；排队中的款可「继续处理」（保留已生成的图）或「重新处理」（清空重来）；
    「系统设置 → 立即处理」可下拉选择某一款，或「全部未完成」批量串行处理；
  - **成品总览**：按款并列浏览 `03_成图/`（缩略图服务端生成，点击看原图）；
  - **逐图审核**：默认列最近 24 小时动过的款，按“待审核 / 已完成·可复核”分组折叠，
    右上角可切到某个历史批次（按日期）；水洗标也可标不合格；自动重跑用尽的款可「继续重跑 / 人工接手」；
  - **系统设置**：执行器启停/调度、豆包与飞书登录、飞书审核群 `chat_id`、环境与依赖自检。
    每项是一张可折叠卡片：点标题展开/收起，收起时标题行保留关键状态胶囊；
    右上角「全部展开 / 收起」一键切换，状态存在浏览器 `localStorage`（每台机器各自记忆）。
  页面、`/api/*` 与图片都要求访问口令（`?token=` 或首次访问写入的 cookie），
  口令首次启动时生成并固定写入 `config.yaml` 的 `console.token`（同时备份到
  `<state>/console_token.txt`，`<state>` 默认是 `<工作区>/.state`，旧配置沿用 `staging.root`），换链接后一直有效；链接即权限，不要外传。
- 左栏「环境与依赖」是常驻自检区：运行依赖（Pillow、numpy、opencv、PyYAML 逐项列出）、
  豆包、飞书、工作区、执行器、公网隧道各成一张折叠卡片。展开可看完整账号、安装与登录命令，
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
- 控制台以 **pythonw 后台进程** 运行：双击 `启动控制台.bat` / 开机自启都不会留黑窗口，
  脚本确认 `/healthz` 起来后自动打开页面就退出，窗口可以直接关掉；
  输出写到 `<state>/console.log`（轮转：单文件 2 MB，保留 3 份历史），排查问题看这个文件；
  日志与启动打印中的访问口令会被脱敏为 `***`。
- 右下角托盘图标（`pipeline/tray.py`，控制台绑定端口成功后拉起）：双击图标用带口令的链接
  打开页面，右键可复制链接、重启控制台、退出托盘；`console.py --no-tray` 可关闭。
  忘了链接时重新双击 `启动控制台.bat` 也行——控制台已在运行就直接打开页面（退出码 2），
  不会再提示「端口被占用 / 启动失败」。
- 登录自启：`powershell -ExecutionPolicy Bypass -File scripts/install_tasks.ps1 -Apply`
  只注册 `AngeConsole`（登录时启动控制台）；不带 `-Apply` 只打印定义。旧的
  `AngePipeline` / `AngePipelineWatchdog` / `AngeWatchdog` 需要到任务计划程序手动删除。
- 分类选图、尺码识别、排版、验收、飞书通知仍串行，不并发。
- `config.yaml` 的相对路径以仓库根解析，任意工作目录执行均可。

## 交付与安装

本程序是独立运行的本机服务，不依赖豆包工作或任何云端技能宿主。交给客户时打包整个
技能目录，客户解压后双击 `安装.bat` 即可，不需要执行命令行。

管理员一侧只需要提前保证一件事：目标机有 **Python ≥3.10**（勾选 Add to PATH）。
其余组件由 `安装.bat` 里的 `scripts/install_all.py` 自动补齐：

| 组件 | 安装方式 | 来源 |
|---|---|---|
| Node | `scripts/install_node.ps1` 下载便携版解压到 `%LOCALAPPDATA%\ange_node`，失败再 `winget install --id OpenJS.NodeJS.LTS -e --silent` | npmmirror / winget |
| 豆包 CLI | `npm install -g @bytedance/doubao-cli --registry=https://registry.npmjs.org/` | 官方 npm 源，失败回退 npmmirror |
| lark-cli | `npx --yes @larksuite/cli@latest install` | 飞书官方 CLI |

Node 采用便携版而不是 MSI：不需要管理员权限、不会弹 UAC，脚本会把目录追加到用户 PATH。
lark-cli 装到 `~/.lark-cli/bin`、豆包装到 `%APPDATA%\npm` 后当前进程的 PATH 不会立刻刷新，
所以 `pipeline/proc.find_cli` 会直接查这几个目录。

手动执行这些命令时注意：在 **cmd** 里跑（PowerShell 执行策略会拦 `npm.ps1`），包名不要加引号
（`'@bytedance/doubao-cli'` 会被 npm 当成 GitHub 仓库简写去调 git）。豆包安装包约 214 MB，
解压后约 2 GB，C 盘空间不足会失败，装完用 `doubao --version` 验证；
lark-cli 首次使用要先 `lark-cli config init --new`（输出授权链接），再 `lark-cli auth login`。

`安装.bat` 依次执行：`install_all.py` → `install_tasks.ps1 -Apply` → 打印控制台链接。
`install_tasks.ps1 -Apply` 注册两个计划任务：

| 任务 | 触发 | 作用 |
|---|---|---|
| `AngeConsole` | 登录时 | 启动控制台（pythonw，无窗口）；RestartCount=999，进程退出 1 分钟内重启 |
| `AngeWatchdog` | 每 2 分钟 | 检查 8765 健康；不响应就用启动标记防抖后重新拉起控制台 |

首次 bootstrap 时若 `config.yaml` 的 `feishu.chat_id` 为空且 lark-cli 已登录，
`ensure_group.py` 会用机器人建群（群名 `商品图审核-<计算机名>`）、把当前登录用户拉进群
并直接设为群主，然后写回 `config.yaml`。Python 缺 PyYAML 时这一步由虚拟环境解释器执行。

## 逐图审核

审核页已并入统一控制台，不再单独监听端口。每完成一款（含自动归档）只在群里发一条
纯文本通知：`款名 · 批次 已完成并归档，请复核` + `逐图审核：<链接>`，不附预览图、
不带卡片按钮（卡片回调依赖后台订阅，默认不可用）。一次性 token 写入 `review_link`
事件，也可以从控制台「逐图审核」页进入。链接默认指向 `http://<局域网IP>:8765/r/<token>`；
只有 `review.tunnel_enabled` 开启时才用隧道公网地址。

远端（手机不在同一局域网）用公网隧道。控制台「系统设置 → 公网隧道」有启动/停止按钮，
`review.tunnel_enabled` 默认 `false`（按需手动开启），开启后控制台启动时会自动拉起，地址直接显示在卡片里；
也可以手动运行：

```powershell
# 默认 tunnelmole；也可 --provider serveo / pinggy / cloudflare
python scripts/tunnel.py --config D:\ange_doubao_workspace\config.yaml
# 终端出现 https://xxx.tunnelmole.net 后，重发当前轮次审核通知
python scripts/resend_card.py wt26101392 --config D:\ange_doubao_workspace\config.yaml
```

隧道脚本把地址写到配置里 `staging.root/review_public_url.txt`，仅在 `review.tunnel_enabled`
开启时才会被用于生成审核链接；关闭时即使文件里有残留地址也一律用局域网 IP。
`--config` 必须与执行器一致（本机是 `D:\ange_doubao_workspace\config.yaml`），
否则执行器读不到地址，链接会退回局域网 IP。
免费隧道被服务端断开是常态（tunnelmole 免费模式不会自己重连，进程会静默退出）；
`tunnel.py` 现在会守着子进程，掉线后 5 秒起按退避自动重连并把新地址写回文件，
控制台状态会先显示「启动中…」直到新地址就绪。地址每次重连都会变化，
需要重新执行 `resend_card.py` 重发通知，旧链接不会恢复。
tunnelmole 免费隧道无 60 分钟上限，浏览器也没有警告页，日常优先用它。
pinggy 免费隧道首次用浏览器打开会先出现一次 “Caution” 页，点 **Enter site** 即可；
60 分钟后失效，传输量稍大还会被远端断开。serveo 匿名转发约 10~12 分钟过期。
Cloudflare 免费临时隧道近期常返回 429；localhost.run 带宽极低，大图会卡住。
需要稳定地址时把 `config.yaml` 的 `review.base_url` 固定为自有域名/命名隧道
（也可以在控制台「系统设置 → 公网隧道 → 固定域名」直接填，保存即写回该项）。
看板缩略图 600px、点开大图 1600px，不直接传 4000/6000px 原件，避免公网隧道超时。
注意：token 即审核口令，公网链接不要转发；长期使用建议再加一层登录。

- 每张图展示：原图、成品图；主图额外展示 3:4 衍生图，细节图额外展示成品图排版图，均可点开大图；
  水洗标单独分组展示原图与美化成品，也可标为不合格重做。
- 单选某个版本作为最终交付；白底/规格/组合跟随对应主图的版本。
- 验收通过后成品已自动归档；复核页勾选“本图不合格”并写原因，提交后把对应成品移到
  `04_存档/不合格/<批次>-r<轮次>/`，同版本只重做这些图并重新归档。
- 审核以控制台逐图审核页为准；飞书只发一条纯文本通知，不带图片预览、不带按钮。
  选择非默认版本时按选择幂等重归档到 `03_成图/`。
- `python scripts/review_server.py` 保留为兼容入口，转发到统一控制台（`console.py --no-tray`）。

## 配置

- 工作区由 `scripts/bootstrap.py` / `scripts/run_once.py` 首次运行自动生成：
  `D:/ange_doubao_workspace/`（无 D 盘退用户目录，`ANGE_WORKSPACE` 可覆盖），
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
- `feishu` 段：`identity` 默认 `bot`（机器人身份发消息）；写 `user` 用用户身份，
  旧版 lark-cli 不支持 `--as` 时显式留空；`callbacks` 默认 `true`，执行器启动时自动探测
  `card.action.trigger` 订阅：探测成功卡片带按钮，飞书应用没订阅时自动降级为纯通知、
  审核走控制台（不需要客户改任何配置），探测结果落在 `<state>/lark_callbacks.enabled`。
- `review.tunnel_enabled`（默认 `false`，需要开机自动拉起时设为 `true`）；
  `review.tunnel_provider` 默认 `tunnelmole`，可选 `serveo` / `pinggy` / `cloudflare` / `localhostrun`。
  临时隧道每次重启都会换地址；需要固定链接就在控制台「系统设置 → 公网隧道 → 固定域名」
  填自己的域名（写入 `review.base_url`，需自备反代或命名隧道），填了所有分享链接都走它，
  留空则回到临时隧道/局域网自动地址。
- 提示词目录默认是 `config.yaml` 同级的 `prompts/`（不写在 config 里也能用）；
  `prompts_root` 可显式指定别的路径，相对路径按技能仓库根解析。
- 豆包提示词一律经 stdin 传（`-p -`）：Windows 的 `doubao.cmd` 是 cmd.exe shim，命令行参数里的换行会被截断。

## 验收指标

阻断项：主图尺寸/透明边比例/构图占比/宽度区间/部件计数/针织 IoU；细节图尺寸/部件/ΔE/纹理差。
顾问项：细节图四角亮度等只记录数值，不参与整体通过。
阈值来自 `20261201` 7 款 47 张美工成品校准。

## 自检

技能目录带自动化测试（`scripts/tests/`，pytest），改动后至少跑全量测试并用小批量实跑：

```powershell
cd scripts && python -m pytest tests -q
python scripts/run_once.py --max-tasks 1
```

## 版本变更记录

### 未发布（单进程与工程化整改）

- 执行器并入控制台进程（`pipeline/executor.py` + 进程内 `ServiceManager`）：去掉 `run.py` 子进程、
  PID/心跳/停止标记文件与外部看门狗计划任务；`restart_console.py` 全部走 HTTP 接口优雅重启。
- 口令脱敏（`pipeline/sanitize.py`）：控制台日志与启动打印中的 `token`/审核路径一律替换为 `***`。
- 删除重复的审核服务实现，`review_server.py` 改为转发统一控制台的兼容入口；
  `config.yaml` 备份只保留最近 10 份。
- 拆分大文件：`review_routes.py`、`deps.py`、`executor.py`，控制台与审核页的 CSS/JS 抽到
  `pipeline/static/`，HTML 仅保留页面骨架。
- 选图与逐图版本选择结果落 `selections` 表（查询优先读表，事件流水保留作审计并兼容旧库回退）。
- 统一日志（`logging_setup.py`，2 MB × 3 轮转并脱敏）与状态目录（`state_paths.py`）：
  新工作区默认 `.state/`（状态文件）与 `.state/staging/`（暂存产物），配置 `state.root` 可覆盖，
  旧配置继续沿用 `staging.root`。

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
  `%LOCALAPPDATA%\ange_node`（免管理员、不弹 UAC），失败再走 winget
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
- `feishu.identity` 默认 `bot`；旧版 lark-cli 不支持 `--as` 时显式留空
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
- `install_tasks.ps1` 只注册登录时启动 `AngeConsole`，不再注册业务定时任务与看门狗
- 送审只发审批卡片，不再逐张推送图片；每轮审核全量展示磁盘上的成品（含加 logo 的排版图）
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

- 商品图自动处理全链路：表格归类 → 缩略图 → 视觉分类选图 → 熨烫版精修 → 排版 → 验收
  → 飞书送审 → 归档 `03_成图/`（主图、主图3x4、白底图、规格图、细节图、细节图3x4、水洗标）
- 首次运行自动建工作区、安装依赖、检查豆包/飞书登录；规则指纹变化会触发老款重跑
- 逐图审核看板（一次性 token）与公网隧道，支持逐图选版、标不合格只重做该图
- 与 `doudian-listing` 0.4.1 共用模板契约
