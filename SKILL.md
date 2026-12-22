---
name: doudian-product-images
description: 抖店商品图自动处理链路（薄封装）：首次运行自动建工作区、安装依赖、检查豆包/飞书登录；每次运行处理 1~N 款，产出主图、主图3:4、白底图、细节图、细节图3:4、水洗标并送飞书审核。当用户要求跑某个商品的图、定时处理、检查环境或排查链路时使用。
---

# 抖店商品图自动处理（编排入口）

本 skill 做三件事：**准备环境 → 启动统一控制台 / 单次处理 → 回报结果**。
生图、验收、归档逻辑都在 `scripts/pipeline/`，不要重写、绕过或手工拼提示词替代。
目录按 Claude Skill 标准组织：`scripts/`（代码）、`references/`（文档）、`assets/`（规则与模板）。

> 下面的命令都在技能根目录（`SKILL.md` 所在目录）执行；不确定时先 `cd` 到该目录。

## 用户常用口令（小白直接说，你负责执行）

用户（尤其是第一次用的运营/客服）不需要记命令，也不应该被要求自己敲命令。只要用户表达出
下面的意思，就由你在技能根目录直接执行对应动作，用大白话回报结果；不要原样贴大段日志或报错。

| 用户可能会说 | 你执行 | 回报要点 |
|---|---|---|
| “帮我安装 / 首次部署 / 把程序装好并启动” | Windows：`cmd /c app.bat install`，成功后 `cmd /c app.bat start --no-open`（Python 已在 PATH 时也可用 `python scripts/app.py ...`）；失败按下文「安装依赖全自动」自行修复后重试 | 工作区位置、控制台链接、需要扫码的登录 |
| “打开控制台 / 控制台链接是什么” | `python scripts/app.py open`（没运行先 `python scripts/app.py start`） | 控制台地址 |
| “重启控制台 / 控制台打不开了” | `python scripts/app.py restart`；仍失败看 `python scripts/app.py logs --lines 80` 和 `doctor` | 是否已重启、失败原因 |
| “停止控制台” | `python scripts/app.py stop` | 等当前款完成后退出 |
| “现在什么状态 / 有没有在跑 / 做到哪了” | `python scripts/app.py status`；需要队列细节用 `python scripts/work_api.py status` | 执行器状态、当前款、队列概况 |
| “今天做了几款 / 有没有失败” | `python scripts/work_api.py progress`（提示控制台未启动就先 `python scripts/app.py start --no-open` 再重试） | 今日完成/失败数、失败款和原因 |
| “开始自动做图 / 打开自动处理” | `python scripts/work_api.py start` | 已请求启动及当前状态 |
| “暂停 / 停止自动做图” | `python scripts/work_api.py stop`（用户明确要求立刻停才加 `--force`） | 默认当前款完成后停 |
| “细节图背景色改成 #FFFFFF / 上下留白改成 12 像素” | `python scripts/work_api.py set-detail --background ... --top ... --bottom ...`，只传用户提到的项 | 已保存的值 |
| “细节图加水印‘店铺名’ / 去掉水印 / 改水印字号颜色” | `python scripts/work_api.py set-watermark --text ... --size ... --color ...`；去掉水印传 `--text ""` | 已保存的值 |
| “看看有没有新版本 / 检查更新” | `python scripts/work_api.py update-check` | 当前/最新版本、是否有更新、GitHub 仓库地址 |
| “帮我更新程序 / 升级到最新版” | `python scripts/work_api.py update`；若提示“请通过启动控制台入口运行后再更新”，先 `python scripts/app.py stop` 再 `python scripts/app.py start --no-open`，然后重试 | 已开始下载；当前款完成后自动重启控制台 |
| “环境有没有问题 / 缺什么依赖” | `python scripts/app.py doctor --json` | 把 `required=true` 且 `ok=false` 的项和 `hint` 翻译成大白话 |
| “看看日志 / 为什么没出图” | `python scripts/app.py logs --lines 80` | 提炼原因和下一步，不贴整段日志 |
| “豆包 / 飞书登录过期了、账号不对” | `doubao auth logout` + `doubao auth login` / `lark-cli auth logout` + `lark-cli auth login`，让用户扫码；或引导到控制台「系统设置」点重新登录 | 登录结果与当前账号 |
| “帮我看表格 / 跑一轮表格模式” | `python scripts/tick.py` | 本轮处理款数、状态 |

安装与依赖原则：

- 安装 Python、Python 依赖、Node、豆包 CLI、lark-cli 全部由你自动完成。**不要对用户说“请先安装 Python 并勾选 Add to PATH”“找管理员装一下”“手动装 Node”之类的话**，也不要把安装命令丢给用户自己执行；只有需要本人扫码登录时才请用户操作。
- Windows 上如果 `python` 命令不存在或版本低于 3.10，直接执行 `cmd /c app.bat install`：`app.bat` 会自动从国内镜像静默安装 Python 3.11（失败再试 winget），然后继续装齐所有依赖。镜像安装脚本也可单独执行：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install_python.ps1`。
- 刚自动装完 Python 的当前终端可能还没刷新 PATH：不要要求用户重开窗口或改 PATH，继续用 `cmd /c app.bat <命令>` 执行启动/重启/自检（`app.bat` 会自己找到用户目录里的 Python）；`work_api.py` 则用 `%LOCALAPPDATA%\Programs\Python\Python3*\python.exe` 中版本 ≥3.10 的绝对路径执行。
- 任何一步失败先看 `cmd /c app.bat doctor --json` 或 `scripts/install_all.py` 的输出定位缺项，然后重跑安装（幂等，会只补缺）：缺 Python 依赖时检查 pip 源/网络后重试；缺 Node 时重跑安装脚本；豆包 CLI 或 lark-cli 失败时检查 C 盘空间（豆包 CLI 解压需约 2 GB）、网络并重试；把真实原因用大白话告诉用户“我正在处理”，不要贴整段日志。只有系统权限/策略导致确实无法继续时，才把具体卡点和已尝试的方法简短告诉用户。
- 涉及修改工作区、更新程序、停止执行器时，先按上表执行并检查返回结果，再告诉用户“已完成 / 正在等当前款结束”。

## 表模式（推荐：一个技能 + 一张表）

审核与队列都在飞书多维表格里，不再依赖控制台/托盘/浏览器。整张表只有一张
**「商品图工作台」**：一行一款，状态列驱动，按工种（精修师 → 产品摄影师 → 视觉设计师）
分列放成品图和审核列，像案例 55 / 340 / 273 那样用表当工作台。

1. **首次初始化**（一次就够，幂等；已建过只校验并补缺字段）：

   ```bash
   python scripts/setup_board.py
   ```

   在登录的飞书账号下建「抖店商品图工作台」和一张「商品图工作台」表，整理好列顺序与行高，把
   `base_token`、表 ID、工作台链接写回 `<工作区>/config.yaml` 的 `board:` 段。
   已有 Base 用 `--base-token <token>` 绑定；只校验用 `--check`；重排视图用 `--polish`；
   从旧版两张表迁移加 `--drop-legacy`。

2. **表长什么样**（每行一款）：
   - 基础列：`款名`、`状态`、`商品信息`、`原始主图`、`更新时间`、`失败原因`、`备注`
   - 精修师：`精修师 · 主图`、`精修师 · 主图3:4`、`精修师 · 白底图`、`精修师 · 规格图`，配 `主图审核` / `主图不合格理由`
   - 产品摄影师：`产品摄影师 · 细节图`、`产品摄影师 · 细节图3:4`，配 `细节图审核` / `细节图不合格理由`
   - 视觉设计师：`视觉设计师 · 水洗标`、`视觉设计师 · 尺码图`，配 `水洗标审核` / `水洗标不合格理由`

   `状态` 取值：待处理 / 处理中 / 待审核 / 已完成 / 需返工 / 失败 / 需人工 / 已过期 / 已驳回。
   没有对应产出的小组，审核列默认 `不适用`。

3. **日常巡视**（定时任务和对话里都用它，跑完即退，无常驻进程）：

   ```bash
   python scripts/tick.py                 # 默认读 config.board.max_tasks（2）款，遵守运行窗口
   python scripts/tick.py --max-tasks 3   # 晚间一轮多跑几款
   python scripts/tick.py --max-tasks 0   # 只同步表：拉决策 + 推状态，不跑新图
   python scripts/tick.py --force         # 忽略运行窗口，白天用户明确要求时
   ```

   一次巡视 = 读表里三组审核结论 → `reject_items` / `approve` 回放为审核决策 →
   推进 ≤N 款 → 把状态、成品图（按列）和审核列写回表。与常驻执行器共用
   `.state/executor.lock`，已有执行器在跑时本轮自动跳过。

4. **人怎么审**：打开工作台（`board.review_view_url`）——
   成品图直接在各角色附件列；把要审的组 `主图审核` / `细节图审核` / `水洗标审核` 改成
   `合格` 或 `不合格`：
   - 三组合格（不适用的组填 `不适用`）→ 本轮结案，状态变 `已完成`；
   - 任一组 `不合格` **必须在该组「不合格理由」写原因**（不写原因不提交）→ 只重做这一组，
     版本不变、轮次 +1；重跑后表里该组换成新图，三组审核自动重置回 `待审核`；
   - 若本轮已结案后又在表里改成 `不合格`：不生效，「备注」会写
     「本轮已按「合格」结案…未生效；要重做请说「重做 <款名>」」。

5. **定时巡视**：用豆包工作的定时任务（建议每 30 分钟一次，夜间窗口内生效），
   任务内容就是跑 `python scripts/tick.py`。不需要常驻控制台，也不需要 Windows 任务计划。
   客户端没开时定时任务是否触发由宿主决定——没触发就下次开着的定时补上即可，
   前一天的素材仍在 `商品素材库/` 里。

6. **回退开关**：`config.yaml` 的 `board.enabled: false` 即切回旧控制台审核；
   表可以删掉重建（`setup_board.py`），`state.db` 与 `03_成图/` 不受影响。

## 每次运行

1. **自检**（首次运行会自动建工作区、拷模板、装依赖）：

   ```bash
   python scripts/check_env.py --json
   ```

   - 退出码 0：继续。
   - 退出码 1：把 `checks` 里 `required=true` 且 `ok=false` 的项连 `hint` 原样告诉用户，处理完再重跑；不要继续生成。

2. **处理**（三选一）：

   - 表模式（推荐，见上一节）：`python scripts/tick.py`。

   - 常驻控制台（旧方式，双轨期保留）：启动统一控制台，队列、服务开关、账号与审核都在一个页面里：

     ```bash
     python scripts/console.py --config <工作区>/config.yaml
     ```

     控制台固定 `8765`，默认 **不自动处理**；需要自动跑时在「系统设置」打开
     `自动处理`，或点「立即处理」选择单款/全部未完成。执行器由控制台按需拉起，
     停止默认等当前款完成。

   - 单次：

     ```bash
     python scripts/run_once.py --max-tasks 3
     ```

   默认工作区 `D:\ange_doubao_workspace`（macOS/Linux 为 `~/ange_doubao_workspace`，可用 `PRODUCT_IMAGE_WORKSPACE` 覆盖）。
   素材放在 `<工作区>/商品素材库/<商品编码>/01_原始资料/`，平铺，不要建子目录。

3. **回报**：说明本次处理了哪几款、停在什么状态、产出了什么，并带上控制台地址。结果以
   `check_env.py --json` 的 `service` 字段和 `<工作区>/.state/state.db`（旧配置在 `staging.root/state.db`）为准，不要编造。

## 首次运行与登录

`check_env.py` / `run_once.py` 自动完成，无需用户输入：

- 建工作区：`_商品图片模板/`（含 `00_说明/` 契约）、`商品素材库/_通用图/`（默认 9 张图）、`_参考图库/`、`prompts/`（提示词与品类补丁）、`.state/`（`staging/` 暂存产物 + 状态文件）、`config.yaml`
- 检查依赖：系统 Python 已有 Pillow/numpy/opencv-contrib/PyYAML 就直接用；缺则在 `.venv/` 建环境，走清华镜像安装
- 检查连接器：`doubao auth status`、`lark-cli auth status`，未登录时给出提示

登录方式：

- 豆包：`doubao auth login`（或 `doubao login`）
- 飞书：`lark-cli auth login`

本程序是独立运行的本机服务，不需要宿主环境；账号由本机 CLI 自己维护，以 `check_env.py`
的检查结果为准。工具缺失（`doubao` / `lark-cli` / `npx`）会在 `checks` 里列出；
### 安装依赖全自动

程序目标是**一键装齐所有依赖**，不需要用户预先装 Python 或配置 PATH：

- 首次安装（`安装.bat` / `cmd /c app.bat install`）在没有 Python 3.10+ 时，
  按顺序尝试：`scripts/install_python.ps1`（从华为云 / npmmirror / python.org 镜像下载，静默安装到当前用户）
  → `winget install Python.Python.3.11 --scope user`；随后自动装 Python 依赖（`.venv` + 镜像）、
  Node（便携版或 winget）、豆包 CLI、lark-cli，并注册登录自启。
- 启动/重启等其它 `app.bat` 命令在找不到 Python 时也会先自动安装，不会直接报错让用户处理。
- 控制台「环境与依赖」的「一键安装」可补齐 Python 依赖、Node、豆包 CLI 与 lark-cli。
- 自动安装失败时由豆包工作继续排查：先 `doctor --json` 定位，再重跑 `install_all.py`；
  这样仍解决不了时才需要看具体网络/磁盘/系统权限原因。
- 需要手工兜底时（仅由豆包工作执行，不要让用户手敲）：在 **cmd** 里运行
  `npm install -g @bytedance/doubao-cli --registry=https://registry.npmmirror.com`
  与 `npx --yes @larksuite/cli@latest install`；PowerShell 执行策略会拦截 `npm.ps1`，
  包名**不要加引号**（加引号会被 npm 当成 GitHub 仓库简写去调 git）。

豆包 CLI 首次安装会从豆包 CDN 下载约 214 MB、解压约 2 GB，C 盘空间不足会失败；
装完用 `doubao --version` 验证。`lark-cli` 首次使用需要 `lark-cli config init --new`
（输出授权链接并阻塞），完成后再 `lark-cli auth login`；控制台「重新登录」已自动处理这一步。

### 账号不对

`check_env.py --json` 的 `checks` 里，`doubao` 和 `feishu` 带 `account`：
豆包是用户 ID 后 6 位，飞书是登录人名。用户说「登录错账号」时：

1. `doubao auth logout` 或 `lark-cli auth logout`；
2. `doubao auth login` / `lark-cli auth login`，让用户扫码；
3. 重跑 `check_env.py --json`，确认 `account` 变成预期账号。

用户口语说「豆包登录的账号不对，帮我退出重新登录」或「飞书登录的账号不对，帮我重新授权」
时按上面三步执行即可；控制台「系统设置」也显示当前账号并提供登录/退出按钮，登录输出
（含链接、二维码文本）会原样显示在页面上。

## 定时任务

优先用统一控制台的执行器调度：在「系统设置」打开 `自动处理`，按运行窗口自动启动/保持执行器，
不需要另建系统定时任务。`install_tasks.ps1` 只负责登录时用 pythonw 启动 `supervisor.py`
（默认 dry run，加 `-Apply` 才注册），不再注册业务定时任务。

需要单次处理时用 `python scripts/app.py run-once`（或 `run_once.py`）；与控制台执行器共用
`.state/executor.lock` 文件锁，已有执行器在跑时会提示互斥，不会重复处理同一款。

日常控制统一用 `python scripts/app.py <command>`（根目录 `app.bat` 会定位 Python 后转发）：
`install` / `start` / `stop` / `restart` / `status` / `open` / `logs` / `doctor` / `run-once`。
旧入口 `start_console.py` / `restart_console.py` 与根目录 bat 保留为兼容转发。

## 统一控制台

`scripts/console.py` 是唯一常驻 Web 入口，固定 `http://<局域网IP>:8765/?token=…`，
手机同网可打开。四个页签：

- **队列**：款的状态、失败原因与重试；排队中的款可「继续处理」（保留已生成的图，只补缺失）或「重新处理」（清空本款中间产物全部重来）；
- **成品总览**：按款并列浏览 `03_成图/` 的成品；
- **逐图审核**：默认列最近 24 小时动过的款，按“待审核 / 已完成·可复核”分组折叠，
  右上角可切历史批次（按日期）；水洗标也可标不合格，自动重跑用尽的款可「继续重跑 / 人工接手」；
- **系统设置**：执行器启停/调度、豆包与飞书登录、飞书审核群 `chat_id`、公网访问（优先填固定域名 `review.base_url`，保存后所有分享链接长期有效并自动停用临时隧道；临时隧道仅作兜底，地址会变，掉线自动重连后需重发审核通知）、细节图（背景色默认 `#EFEFEF`、上下留白默认各 10px）、水印（文案/字体/字号/颜色/垂直位置；留空不加水印，只作用于细节图）、品牌与商标（查看/新增受限品牌、上传或替换商标图片，保存到工作区 `brands/`，下一款生效）、提示词（五段品类表单 + 官方模板文件对比/合并/恢复 + 豆包修改建议）、版本与更新（显示当前版本和 GitHub 仓库链接，页面打开时自动检查 GitHub Release，发现新版本在顶部弹出提醒条，也可手动检查并一键更新重启）、豆包会话记录（按款汇总，可单款或批量清理已结束款）；「立即处理」可选单款或全部未完成。

默认自动处理关闭，控制台常驻但不会自己开跑；点「启动执行器」手动常驻，
点「停止」会在当前款完成后退出。访问口令首次启动时生成，并固定写回 `config.yaml` 的
`console.token`（同时备份到状态目录的 `console_token.txt`），链接里的
`?token=` 即是它，之后不再变化；首次访问后写入 cookie，之后不带也能用。
审核链接也走同一个 8765，不再有第二个端口。

控制台启动后右下角会有独立进程的托盘图标（蓝底「图」，退出托盘不影响控制台）：双击用带口令
的链接打开页面，右键可复制链接、重启控制台、打开日志目录、退出控制台、退出托盘。
忘了链接时重新双击 `启动控制台.bat` 也会直接打开页面——控制台已在运行就只补开托盘并打开页面。
`start --no-tray` 可关掉托盘。

后台由 `scripts/supervisor.py` 托管（pythonw，无黑窗口）：拉起并守护 `console.py`、托盘与
临时隧道；控制台重启时以退出码 42 退出，由 supervisor 重新拉起（当前款完成后才重启，
隧道保持运行）；正常停止供 supervisor 退出。日志由 console 进程内接管写到 `<state>/console.log`
（2 MB×3 轮转，口令已脱敏），supervisor 日志在 `<state>/supervisor.log`。
执行器运行在控制台进程内的后台线程，没有独立的 `run.py` 子进程与心跳/停止标记文件。

## 提示词与品类

- 运行用的提示词在工作区 `<工作区>/prompts/`（首次运行从技能 `assets/prompts/` 复制，升级补缺失文件，
  未改动的官方模板自动同步更新，改过的文件不覆盖）；`prompts/categories/` 下是外套、裤子、上衣、连衣裙、配饰五个品类补丁。
- 客户改提示词一律走控制台「系统设置 → 提示词」：选品类、填五个字段（材质纹理、不可改部件、
  版型要求、禁止内容、补充说明）、保存即生效；保存后自动留档，最多留 6 份，可一键回滚。
  不要自己去手拼提示词或改技能里的 `assets/prompts/`。
- **官方模板文件**（`seedream.md`、`classify.md`、`size.md`、`retouch.md`、`visual_check.md`、
  `suggest.md` 等）在控制台同一卡片下方维护：按 `prompts/.official.json` 记录官方基线，
  显示“已是最新 / 官方有更新 / 本地已修改 / 双方都有修改 / 与官方不同（无基线）”；
  可查看与官方默认的差异、直接编辑保存（自动留档）、一键恢复官方默认；
  「合并官方更新」按行三方合并，冲突处保留本地内容并提示数量，合并前自动留快照。
  旧工作区首次记录时无法判断差异来源，标为“与官方不同（无基线）”，需手动编辑或恢复默认。
  本地未改过（仍等于官方基线）的官方模板会自动同步官方更新；改过的不会覆盖。
- `visual_check.md`（豆包视觉自检）与 `suggest.md`（提示词修改建议）也属于官方模板；
  `select.md` 当前无代码读取，选图规则在 `assets/rules/select.yaml`。
- 改提示词会改规则指纹：排队/待审核/失败的款按新内容新开一版重做，已归档且有 `03_成图/`
  成品的款不自动重做；官方对基础模板的更新不会静默覆盖本地改过的客户文件，由客户在控制台对比后合并或恢复。
- 品类同时决定选图数量与处理方式（`assets/rules/select.yaml`）：领带保留 90° 朝向校正，
  包袋与其余配饰都自动出图，不再转人工。
- 打回原因由审核人手动填写，自动验收/视觉自检失败也会记入 `verify_failed` 事件；
  控制台「提示词」卡片按当前品类汇总最近两类原因，可点「写入」追加到补充说明，
  也可点「让豆包给修改建议」生成最小字段修改建议，人工确认后填入表单再保存（不会自动保存）。
  飞书一键打回记为「未标注」，不参与统计。

## 视觉自检（豆包）

- 生图与验收后，`deps.visual_verify_fn` 把原图与主图/细节图成品成对缩小后交给豆包；
  细节图 3:4 额外附上对应 1:1 成品作对照，按工作区 `prompts/visual_check.md` 检查材质织纹、部件数量、
  缝线细节、版型比例、背景与画面完整（含画面充实、无大片空白/纯色条带、扩画幅处由主体细节补齐），
  并要求 3:4 与 1:1 的颜色、材质纹理与细节统一；
  返回未通过的图与具体问题（3:4 以 `原图名（3:4）` 标识）；开关 `config.yaml` 的 `verify.visual_check`（默认 `true`）。
- 未通过的图并入该图验收结论（`visual` 指标不通过），在重试上限内带具体问题作为 feedback
  重做对应图（`verify_failed` 事件记录原因）；自动重跑用尽仍不通过则走原有待审核/人工流程，不阻断交付。
- 视觉自检与分类/尺码/精修/提示词建议共用同一个豆包每日调用上限；调用失败或额度用尽只写审计并跳过，不影响出图。

## 品牌识别与商标（受限品牌避让）

- 默认内置受限品牌：annandelman、MIUMIU、PRADA、YSL、alexanderwang、celine、alo、dior、香奈儿；
  商标参考图与清单随技能放在 `assets/brands/`，首次使用自动复制到工作区 `<工作区>/brands/`（含 `brands.json`）。
- 处理流程：选图校验通过后、精修之前，`deps.brand_fn` 用 `prompts/brand_check.md` 让豆包逐个检查细节图，
  返回命中品牌与带标志纽扣的归一化外接框；没有细节图时不调用豆包。识别失败或输出无法解析会重试 1 次，
  仍失败则该款失败，避免漏检后继续展示品牌标志。
- 避让规则：只调整**命中且带标志的那几张细节图**——有坐标框时先按框移动/放大取景重新裁剪参考图
  （`brands.avoid_crop_box`），再交给 Seedream；无框时由提示词要求通过移动或放大构图避开。不抠图、不涂抹像素。
  其余细节图与主图流程不变。
- 客户在控制台「系统设置 → 品牌与商标」可新增品牌名称及商标、替换任意品牌商标图片；
  新增品牌未上传商标时先按品牌名称/别名参与识别，可之后补传或替换。图片支持 PNG/JPG/WEBP（≤8MB），
  保存后下一款生效，无需重启；替换只新增图片文件，不删除旧文件。
- 视觉自检特殊规则：避让项成品不显示原图里带品牌标志的纽扣不算部件缺失；但被避让位置出现带品牌标志的
  纽扣判不合格并带反馈重做。拉链头/拉片等五金上的普通图案、字母、数字、刻纹不按品牌标志排查，成品须原样保留。

## 豆包工作侧接口（work_api.py）

供豆包工作或脚本以自然语言映射到本地控制台 API（需要控制台已在运行；`--config` 可指定工作区）：

```bash
python scripts/work_api.py status          # 控制台 / 执行器 / 队列概况
python scripts/work_api.py progress        # 今日完成/失败数与当前队列
python scripts/work_api.py start|stop|restart
python scripts/work_api.py settings        # 查看水印与细节图
python scripts/work_api.py set-detail --background "#EFEFEF" --top 10 --bottom 10
python scripts/work_api.py set-watermark --text "店铺名" --size 68 --color "#FFFFFF"
python scripts/work_api.py update-check   # 检查 GitHub 仓库是否有新版本
python scripts/work_api.py update         # 下载并应用新版本（等当前款完成后自动重启）
python scripts/work_api.py api GET /api/summary   # 任意 /api/ 路径透传
```

所有子命令支持 `--json` 输出原始 JSON；连接失败会提示先执行 `python scripts/app.py start`。

## 尺码表

`01_原始资料/` 里的手写/截图尺码表会被分类为 `model_size`，自动识别成表格数据，
按内嵌于 `scripts/pipeline/size_chart.py` 的 `TEMPLATE`（版式取自客户 PSD，字段/字体/间距保持一致，
约 2.9KB 声明式 JSON 结构，不使用 PSD/位图）加 `assets/rules/size.yaml` 可调字段渲染两张成品到
`03_成图/模特尺码图/`：`尺码图.jpg`（750×1000，商详第 1 张）与 `尺码图_方图.jpg`（1000×1000）。
尺码按商品 SKU 动态增减（如 XS/S/M/L），内容整体居中且上下、左右留白相等；长图本身就是 3:4，
归档时同时复制一份到 `03_成图/模特尺码图3x4/尺码图.jpg`（不重新渲染）。
数字由 `assets/prompts/size.md` 识别、`scripts/pipeline/size_chart.py` 校验与本地渲染，不经生图模型改写。
识别出的数据在暂存 `size/尺码表数据.json`，手写原图会随成品一起送审，核对数字以原图为准。
识别存疑（列数对不上、数值越界等）仍会出图，审核通知补一行「尺码表：请核对：…」，
以原图为准；只有完全读不到尺码或数值时才不出图，通知标「生成失败」，补拍后重跑即可。

## 细节图版式

- 细节图背景统一为 `#EFEFEF`（RGB 239,239,239）：有背景的细节图由 Seedream 按配置色生成底图，
  排版层再按主体掩膜把主体外背景/阴影归一到同一颜色；满幅面料特写不改内容像素。
- 上下留白默认各 10px，留白区域固定填纯白 `#FFFFFF`，1:1 与 3:4 细节图共用同一套 `detail` 留白标准；
  背景色与上下留白均可在控制台「系统设置 → 水印与字体」调整，
  保存写回工作区 `config.yaml` 的 `detail` 段（`background` / `padding_top` / `padding_bottom`，0–300）。
- 细节图保真（高于美化）：材质特写以“材质保真 + 部件与构图保真”为最高优先级——面料材质、
  织法纹理（平纹/斜纹/针织/绒面等）、粗细走向、光泽与颜色必须与参考图一致，不得重绘、替换或强化纹理；
  部件（袖筒、袖口、领口、拉链、纽扣等）数量/位置/朝向与参考图一一对应，不复制、不镜像、不拼接。
- 细节图参考取景：非方形原图先裁成 1:1 重点取景（优先可信主体中心，否则居中），不补纯色空白；
  3:4 扩出的上下画幅由 Seedream 用同一衣物/面料的连续细节补齐（延续纹理、褶皱、缝线、部件），
  不得只填纯色背景或留白，也不得把主体缩成中间一条。
- 材质细节特写提示词（`seedream.py` 的 `{{detail}}`）：先看参考原图，保留为展示材质细节人工特意做的折痕/造型褶皱，
  不要熨平、弱化或删除，也不额外新增褶皱；折痕走向为斜对角 45°（从左下到右上），
  主折痕完整、清晰、顺畅、居中；真实质感、配色高级、光影通透。

## 水印

- 细节图可叠加文字水印，文案、字体、字号、颜色与垂直位置在控制台「系统设置 → 水印与字体」编辑，
  保存写回工作区 `config.yaml` 的 `watermark` 段（字段 `text` / `font` / `size` / `color` / `position_y`）。
  文案默认空=不加水印；只作用于细节图，白底主图不叠加文字。
- 同一页签支持上传自定义字体（TTF/TTC/OTF，保存到工作区与 `config.yaml` 同级的 `fonts/`）并设置
  尺码图字体（`config.yaml` 的 `fonts.size_chart`，留空沿用 `assets/rules/size.yaml` 默认字体）。
- 保存后下一款生效；执行器运行中会在当前款完成后重启生效。旧工作区升级后默认无水印，
  需要时由用户在控制台首次设置。

## 水洗标与细节图 3:4

- 分类为 `wash_label` 的水洗标/成分标逐张走 Seedream 美化：摆正压平、去透视与反光、
  干净中性背景，**标签文字原样保留**；成品等比 contain 到 1200×1200，落 `03_成图/水洗标/01_水洗标.jpg`。
- 细节图 3:4 与 1:1 同次由 Seedream 生成：一次任务按提示词直接产出 1:1 方形与 3:4 竖版两张原生分辨率成品，
  3:4 围绕视觉主体独立构图、完整保留关键展示部位，扩出的画幅用同一主体的连续细节补齐（不留大片空白/纯色条带），
  不从 1:1 裁切、截取或拉伸；模型只负责画幅构图，画布降到 1200×1200 / 900×1200 由流水线脚本裁切/缩放完成，
  不因像素数不符重跑模型。
  3:4 成品落盘时按 1:1 同一 `detail` 留白标准在上下加纯白留白边（默认各 10px，成品仍为 900×1200）。
  3:4 与 1:1 一样走细节图验收（比例 0.75±1%、JPG 900×1200，并按原图校验曝光、高光、
  四角、色偏、色差、纹理与部件计数，画面指标按剥去标准白边后的内容区计算）。
  文件名与 `细节图/` 同名同序，落 `03_成图/细节图3x4/`，不单独送审、不单独选择版本。
- 1:1 成品统一 1200×1200（主图/细节图/白底图/规格图/组合图/水洗标），Seedream 产物不做超分；
  主图、主图3x4、白底图统一保存为透明背景 PNG（白底图主体居中、不铺白底）。
  主图 3:4 同样由 1:1 主图按主体 alpha 自动裁切为 900×1200，保持透明背景。

## 自动归档与复核

- 验收通过后先把成品复制到 `03_成图/`，任务置为 `archived`（控制台显示“已完成·可复核”），
  再在群里发一张送审通知卡片（款名 + 批次 + 原图/精修/细节图数量 + 逐图审核链接 + 控制台链接）：
  不附预览图、不带按钮，审核一律在控制台逐图审核页完成。
- 复核时标为不合格的图，其成品（含 3:4 等派生图）移到
  `04_存档/不合格/<批次>-r<轮次>/`，同版本只重做这些图，完成后自动重新归档。
- 自动归档失败时保持待审核并照常发通知，不影响人工复核。
- 同一款内最多 `doubao.parallel_tasks`（默认 3）个 Seedream 会话并发；商品之间仍串行。

## 边界

- 不改 `01_原始资料/`，不删除、不移动用户文件。
- 分类选图、尺码识别、排版、验收、飞书通知不并发。
- 详细生图规格与验收口径：`references/image-rules.md`。
- 操作手册：`抖店商品图自动处理-使用说明-v1.6.10.md`；代码结构：`README.md`（均在技能根目录）。
