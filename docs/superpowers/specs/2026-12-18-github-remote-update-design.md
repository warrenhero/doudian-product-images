# GitHub Releases 远程更新设计

日期：2026-12-18
状态：待确认

## 1. 意图

程序上传到公开 GitHub 仓库后，客户首次安装一次，以后在控制台内检查并安装更新；不再由管理员反复发送 zip、客户手动解压覆盖，也不需要为了覆盖文件手动关闭正在运行的控制台或打断当前正在处理的款。

## 2. 已选方案

- 公开 GitHub 仓库。
- GitHub Releases 承载版本包；控制台内置更新器下载、校验、应用并平滑重启。
- 客户机不需要安装 Git，不需要配置 token。
- 不采用 Git 拉取更新，不采用多版本目录切换（后续如需要可再演进）。

选择原因：当前工作区（配置、提示词、素材、成品、`.state`）与程序目录天然分离，更新只改程序目录；程序又是纯 Python 源码/静态资源，运行中的进程不会锁住 `.py`，配合现有 supervisor 退出码 42 重启机制即可在不打断当前款的前提下完成更新。

## 3. 目标与非目标

目标：

- 打 tag 推送后由 GitHub Actions 自动生成可发布的 zip、清单和校验文件并创建 Release。
- 控制台显示当前版本，可手动「检查更新」，展示新版本说明，一键更新。
- 更新在当前款处理完后应用；控制台由 supervisor 自动重新拉起；工作区用户数据不被覆盖。
- 下载校验失败、应用失败能回到更新前状态并给出原因。
- 国内网络/代理环境访问 GitHub 失败时保留旧版本并提示，不阻塞正常出图。

非目标：

- 不做自动后台静默升级；更新由用户点击触发。
- 不做灰度渠道、增量补丁、强制升级、多语言发布说明。
- 不自动重启 supervisor、托盘或重新登录系统；`supervisor.py`/托盘自身的新版本在下次完整重启后生效（正常业务更新只涉及 console/pipeline/static，重启控制台即生效）。
- 不上传客户配置、提示词、素材或成品。

## 4. 版本与发布

### 4.1 版本元数据

- 根目录新增 `VERSION`，内容为语义化版本号（如 `1.6.0`），作为程序唯一对外版本来源；首版带更新器的发布定为 `1.6.0`。
- 新增 `scripts/pipeline/app_version.py`：
  - `current_version()` 读取程序根目录 `VERSION`；
  - `parse_version(text)` 解析 `v1.2.3` / `1.2.3`，非法返回 None；
  - `is_newer(latest, current)` 按 `(major, minor, patch)` 比较。
- 更新仓库标识放在 `scripts/pipeline/updater.py` 常量 `GITHUB_REPO = "owner/repo"`，创建仓库时填入；允许 `config.yaml` 的 `update.repo` 覆盖（测试/镜像用途，不在控制台暴露）。
- 内部暂存版本号 `pipeline/versioning.py` 保持不变，与对外发布版本无关。

### 4.2 Release 包结构

发布 zip 命名为 `doudian-product-images.zip`，内容为程序目录（不含程序目录之外的任何东西）：

- 包含：`VERSION`、`README.md`、`SKILL.md`、`交付清单.md`、使用说明、`app.bat`、`安装.bat`、`启动控制台.bat`、`重启控制台.bat`、`scripts/`（不含 `scripts/tests/`）、`assets/`、`references/`。
- 不包含：`.git/`、`.github/`、`docs/`、`.tmp/`、`.state/`、`.playwright-mcp/`、`__pycache__/`、`.pytest_cache/`、`*.stackdump`、`.env*`、测试文件。
- 包内根目录带 `.release-manifest.json`：

```json
{
  "version": "1.6.0",
  "files": {"相对路径": "sha256", "...": "..."},
  "remove": ["ange.bat", "scripts/ange.py"]
}
```

- `files` 列出包内所有受管文件及哈希（不包含 `.release-manifest.json` 自身）；`remove` 来自 `build_release.py` 中维护的 `LEGACY_REMOVE` 列表，是旧版本遗留、升级时应删除的相对路径（用于首次带更新器的版本清理去品牌化改名后的旧文件；后续版本可继续追加）。
- 同时生成 `SHA256SUMS.txt`，包含 zip 的 sha256；作为第二个 Release 资产上传。
- 新增 `scripts/build_release.py`：使用受控文件清单（基于 `git ls-files` 或仓库内显式扫描）生成 zip、`.release-manifest.json`、`SHA256SUMS.txt`，本地可复现，CI 中调用。

### 4.3 GitHub Actions

新增 `.github/workflows/release.yml`（属于 CI 配置，动手前按红线规则再次向用户确认）：

- 触发：推送 tag `v*.*.*`。
- 步骤：检出 → 校验 tag 与 `VERSION` 一致 → 安装依赖并运行测试（或至少做语法检查；按仓库现有测试成本决定）→ 运行 `scripts/build_release.py` → 用 `GITHUB_TOKEN` 创建 Release，上传 zip 与 `SHA256SUMS.txt`，Release 正文写更新说明。
- 发布流程：改 `VERSION` 和文档版本说明 → 提交 → 打 tag `vX.Y.Z` → 推送 tag，由 Actions 产出 Release。仓库首次创建、remote 添加和推送/发布需用户另行确认后执行。

## 5. 更新器模块

新增 `scripts/pipeline/updater.py`，不依赖第三方库（`urllib.request`、`zipfile`、`hashlib`）：

### 5.1 检查更新

- `check_update(repo=None, timeout=10)`：
  - 请求 `https://api.github.com/repos/{repo}/releases/latest`，带 `User-Agent` 和 `Accept: application/vnd.github+json`；
  - 取 `tag_name`、`body`、`assets`；按固定资产名找 `doudian-product-images.zip` 和 `SHA256SUMS.txt`；
  - 返回 `{current, latest, available, notes, published_at, size, asset_url, checksums_url}`；
  - HTTP 错误、超时、JSON 解析失败转成用户可读错误（包括 GitHub API 限流提示）；一律遵循系统/环境变量代理设置。
- 只做检查，不下载、不改文件。

### 5.2 下载与暂存

- `download_and_stage(info, state_root, timeout=60)`：
  - 临时目录 `<state_root>/updates/`（即工作区 `.state/updates/`）；
  - 下载 `SHA256SUMS.txt` 与 zip 到临时文件，同时计算 sha256，与校验文件比对；大小上限 200 MB；不一致抛错并清理；
  - 解压到 `<state_root>/updates/stage-<latest>/`，逐项拒绝绝对路径、`..`、符号链接/非法条目（含 Windows 保留设备名与结尾点/空格），限制压缩包条目数（`MAX_ZIP_ENTRIES`）与解压后总字节数（`MAX_EXTRACTED_BYTES`）；
  - 读取 `.release-manifest.json`，校验 `version == latest`、清单内每个文件存在且哈希一致、必需文件存在（`VERSION`、`scripts/app.py`、`安装.bat`）；
  - 返回暂存目录、版本、清单信息。

### 5.3 应用更新

- `apply_staged(stage_dir, manifest, program_root, state_root, python_exe)`：
  1. 校验更新仅允许从暂存目录写回程序目录（暂存目录必须位于 `<state_root>/updates/stage-*`，写回前按清单复核暂存文件哈希）。
  2. 在 `<state_root>/updates/backup-<old_version>-<timestamp>/` 备份将被覆盖或删除的文件（保留相对路径）及旧 `.release-manifest.json`；记录新增文件列表。
  3. 按新清单把文件逐个写回 `program_root`：先写同目录临时文件再 `os.replace` 覆盖；创建新目录。
  4. 删除旧清单中不在新清单里的受管文件，以及新清单 `remove` 中列出的旧遗留文件（仅允许程序根目录内的相对路径，不删除新清单仍存在的路径）。
  5. 写入新的 `.release-manifest.json`。
  6. 若 `scripts/requirements.txt` 内容哈希变化，不在旧控制台进程内执行 pip，而是写入 `<state_root>/updates/pending_pip.json`（记录版本、程序根目录、备份目录、新增文件列表与旧清单状态）；控制台重启后，新进程在加载业务模块（numpy/Pillow 等）之前调用 `updater.run_pending_requirements`，用当前运行控制台的 Python 执行 `-m pip install -r scripts/requirements.txt`（沿用 `workspace.PIP_INDEXES` 的镜像顺序，超时 300 秒）。成功则清理标记并更新 `last_result.json`；失败则回滚已替换的程序文件、清理标记、写入失败结果并让进程以退出码 42 让 supervisor 拉起回滚后的版本。
  7. 写入 `<state_root>/updates/last_result.json`：`{version, status, time, error, backup, rollback_ok, rollback_error, pip_pending}`。成功后清理本次暂存目录并按保留策略只保留最近 1 份 `backup-*`；失败时保留暂存与备份便于排查。
- 失败回滚：任一步抛错时，把备份文件恢复回程序目录、删除本次新增文件、恢复旧清单；回滚结果（`rollback_ok`、`rollback_error`）写入 `last_result.json`；回滚失败时在错误信息与结果里给出备份路径，前端不得声称已自动回滚；重新抛出错误给调用方记录日志。`backup` 目录保留便于人工排查或回退。
- 旧安装没有 `.release-manifest.json`：按“只覆盖/新增清单内文件 + 执行新清单 `remove`”处理，不因缺少旧清单失败。

## 6. 控制台集成

### 6.1 应用时机与平滑重启

- 更新由控制台里用户点击「更新」触发；仅允许在 supervisor 托管模式下执行（`/api/console/info` 的 `supervised` 为真），独立调试启动时返回提示“请通过启动控制台入口运行后更新”。
- 流程：
  1. 后台线程调用 `download_and_stage`（下载/校验期间不打扰正在处理的款）；
  2. 暂存成功后调用现有退出链路：`ConsoleServer.begin_exit(restart=True, after_service_stop=apply_callback)`；
  3. `_finish_exit` 先让执行器处理完当前款并停止（复用现有“退出码 42，由 supervisor 重新拉起”逻辑与执行器恢复标记）；
  4. 调用 `after_service_stop` 执行 `updater.apply_staged`；失败时 updater 尝试自动回滚并记录 `last_result.json`，控制台仍正常重启回旧版本；
  5. 关闭 HTTP，`console.py` 返回 42，supervisor 拉起新控制台加载新代码。
- 不做文件应用前的强杀或手动关程序；隧道、托盘由 supervisor 保持运行。
- 并发保护：同一时间只允许一个更新任务；更新中再次请求返回“更新正在进行”。

### 6.2 接口

- `GET /api/update/status` → `{current_version, state: {phase, version, message, error}, last_result}`；`phase` 取值 `idle`、`downloading`、`waiting`、`applying`、`restarting`、`failed`。
- `POST /api/update/check` → 调用 `updater.check_update`，返回最新版本信息并暂存在服务端（限制检查频率或直接调用均可）。
- `POST /api/update/install`，请求体 `{version}`：
  - 校验 `version` 与最近一次检查到的可用版本一致、当前不在更新中、处于托管模式；
  - 启动后台更新线程，立即返回 `{ok: true, message: "开始下载更新…"}`；后续状态通过 `/api/update/status` 轮询。

### 6.3 「版本与更新」设置卡片

系统设置页新增折叠卡片：

- 显示当前版本 `vX.Y.Z`；摘要显示「当前 vX.Y.Z」或「有新版本 vX.Y.Z」；
- 「检查更新」按钮：调用检查接口，显示新版本号、发布时间、大小、Release 说明（纯文本安全渲染）；
- 有新版本时显示「更新到 vX.Y.Z」按钮；
- 更新中显示阶段提示（下载中 / 等待当前款完成 / 正在应用 / 正在重启）；请求断开时提示正在重启并轮询 `/api/console/info`，检测到 `boot_id` 变化后刷新页面；若旧实例以同一 `boot_id` 重新响应（瞬时请求失败），不提前刷新而是恢复更新状态轮询；检查更新失败时清空已失效的新版本信息与 Release 说明；
- 完成后显示 `last_result` 中的结果或失败原因。

## 7. 安装与文档

- 首次安装保持不变：客户解压一次 Release zip（或管理员提供的一次性安装包），双击 `安装.bat`；之后更新全部走控制台。
- 首次从旧版本升级到 `1.6.0`：仍需人工覆盖一次（或重新解压 `1.6.0` 包）；包/清单中的 `remove` 负责清理 `ange.bat`、`scripts/ange.py` 等遗留文件。
- 更新 `交付清单.md`：管理员打包改为「打 tag 由 Actions 发布 Release」；客户首次安装改为一句话；验收加入「系统设置 → 版本与更新显示当前版本」。
- 更新 README、使用说明：新增「检查更新」操作说明、更新备份位置（工作区 `.state/updates/`）、失败处理、supervisor/托盘更新下次完整重启生效的说明。
- 不把客户配置、提示词、素材、`.state` 放入发布包或上传仓库。

## 8. 测试与验收

- `test_updater.py`：
  - 版本解析/比较；
  - 检查更新（monkeypatch 网络响应，含无更新、有更新、HTTP 错误/限流）；
  - 校验和失败、zip 路径穿越、清单版本/哈希不符均被拒绝；
  - 应用更新：临时程序根目录写入新文件、删除旧清单多余文件与 `remove` 文件、生成备份、保留未受管文件、写入新清单；
  - 应用中途失败触发回滚并恢复原文件（回滚失败时记录 `rollback_ok=false` 与备份路径）；
  - `requirements.txt` 变化时先写待安装标记，重启后新进程启动阶段调用 pip（桩替换 subprocess），失败触发回滚。
- `test_update_api.py`：
  - 未托管模式拒绝安装；重复安装被拒；`version` 不匹配被拒；
  - 后台更新成功后调用 `begin_exit(restart=True, after_service_stop=...)`，回调在服务停止后执行；
  - `/api/update/status` 返回结构正确。
- `test_release_build.py`：构建脚本产出的 zip 含必需文件、不含禁止路径、清单哈希与文件一致。
- 手工验收（本地用临时目录模拟 GitHub 响应或测试仓库）：
  - 控制台检查更新 → 下载校验 → 当前款处理中时等待当前款结束 → 自动重启 → 页面显示新版本且工作区配置/提示词/素材未变；
  - 断开网络/篡改校验文件时提示失败且旧版本继续可用；
  - 更新失败时程序文件恢复原状并正常启动。
- 发布后验收：打 tag 后 Actions 成功创建 Release，客户机从旧版更新到新版成功。

## 9. 留给实现者的决定

- 更新检查缓存时长、下载分块大小、Release 说明的 Markdown 展示方式可按实现选择，但不得引入第三方运行时依赖。
- `scripts/app.py` 是否增加 `update check` 调试命令由实现决定，非必需。
- Actions 中测试步骤的具体范围按当前依赖安装成本决定，至少保证 `build_release.py` 产物校验通过。
- 首个 `1.6.0` 发布前需拿到实际 GitHub 仓库 `owner/repo` 填入 `updater.GITHUB_REPO`；创建工作流和首次推送需用户确认。
