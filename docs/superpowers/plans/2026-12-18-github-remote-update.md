# GitHub Releases 远程更新实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在公开 GitHub 仓库上用 Releases 发布版本，客户在控制台内检查、下载、校验并安装更新，更新在当前款结束后由 supervisor 平滑重启生效，失败自动回滚。

**Architecture:** 新增 `VERSION`、发布构建脚本和 GitHub Actions 工作流产出带清单的 zip；`pipeline/updater.py` 负责检查/下载/校验/应用/回滚；控制台通过新增接口和设置卡片驱动更新，复用现有 supervisor 退出码 42 与执行器“当前款完成后停止”的机制，在服务停止后的退出回调里应用文件。

**Tech Stack:** Python 标准库（`urllib.request`、`zipfile`、`hashlib`、`subprocess`）、现有 ThreadingHTTPServer/原生 JS、GitHub Actions。

**Spec:** `docs/superpowers/specs/2026-12-18-github-remote-update-design.md`

**前置依赖：** 先完成 `2026-12-18-watermark-and-debrand.md`（`VERSION` 包内路径、去品牌改名后的 `LEGACY_REMOVE` 与 `app.bat`/`scripts/app.py` 均以该计划结果为准）。

## Global Constraints

- 公开仓库、无需客户机 Git/token；只从固定 GitHub Releases 地址下载。
- 更新只改程序目录，不覆盖工作区（`config.yaml`、`prompts/`、素材、成品、日志）；暂存/备份统一放工作区状态目录 `.state/updates/`。
- 不自动后台静默升级；只允许 supervisor 托管模式下由用户点击触发。
- 不新增第三方运行时依赖。
- 不自动 `git commit` / `git push`；创建 `.github/workflows/release.yml` 前必须再次向用户确认（CI 配置）；创建 GitHub 仓库、填 `GITHUB_REPO`、首次推送都要用户确认后做。
- 测试命令从仓库根执行：`cd scripts && python -m pytest tests/<file>.py -q`。
- 应用更新前先等当前款处理完并停止执行器；更新失败必须回滚到更新前文件。

## Review Focus

1. GitHub 返回无更新、非语义化 tag、限流或网络超时：控制台给出可读错误且不影响正常使用。
2. 下载文件被截断/篡改、zip 含 `../` 或绝对路径、清单版本/哈希不匹配：拒绝并清理暂存，不写程序目录。
3. 当前款处理中点击更新：当前款完整跑完再应用更新并重启，不中断、不混用新旧代码；更新失败后旧版本仍能正常启动。
4. 旧安装没有 `.release-manifest.json`：升级只覆盖/新增清单文件并删除 `remove` 中的旧遗留文件，不误删未受管文件。
5. 未托管模式（直接 `python scripts/console.py`）点更新：拒绝并给出提示；重复点击安装或版本不匹配：拒绝。

---

### Task 1: 版本元数据

**Files:**
- Create: `VERSION`
- Create: `scripts/pipeline/app_version.py`
- Test: `scripts/tests/test_app_version.py`

**Interfaces:**
- Produces:
  - `VERSION` 文件内容：`1.6.0`
  - `app_version.current_version() -> str`：读取程序根 `VERSION`，缺失/空返回 `"0.0.0"`
  - `app_version.parse_version(text: str) -> tuple[int, int, int] | None`：接受 `1.2.3`/`v1.2.3`，其余 None
  - `app_version.is_newer(latest: str, current: str) -> bool`
- Modify: `scripts/pipeline/config.py`（`Config.update_repo: str = ""`；`load_config` 读取顶层 `update.repo`，缺省空串）；`assets/config.yaml` 增加 `update: {repo: ""}`。

- [ ] **Step 1: 写失败测试**

```python
from pipeline import app_version

def test_parse_version_accepts_v_prefix_and_rejects_garbage():
    assert app_version.parse_version("v1.2.3") == (1, 2, 3)
    assert app_version.parse_version("1.2.3") == (1, 2, 3)
    assert app_version.parse_version("latest") is None

def test_is_newer_compares_numerically():
    assert app_version.is_newer("1.10.0", "1.9.9") is True
    assert app_version.is_newer("1.6.0", "1.6.0") is False
    assert app_version.is_newer("bad", "1.6.0") is False

def test_current_version_reads_version_file():
    assert app_version.current_version() == "1.6.0"

def test_update_repo_defaults_empty_and_reads_override(tmp_path):
    # 模板 load_config(...).update_repo == ""；写入 {"update": {"repo": "me/app"}} 后为 "me/app"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd scripts && python -m pytest tests/test_app_version.py -q`
Expected: FAIL（模块不存在）

- [ ] **Step 3: 实现**

创建根目录 `VERSION`；`app_version.py` 用 `Path(__file__).resolve().parents[2] / "VERSION"` 读取当前版本。

- [ ] **Step 4: 运行测试确认通过**

Run: `cd scripts && python -m pytest tests/test_app_version.py tests/test_watermark_config.py -q`
Expected: PASS

---

### Task 2: 发布包构建脚本

**Files:**
- Create: `scripts/build_release.py`
- Test: `scripts/tests/test_release_build.py`

**Interfaces:**
- Produces:
  - `LEGACY_REMOVE = ("ange.bat", "scripts/ange.py")`
  - `build_release(root: Path, out_dir: Path, version: str | None = None) -> dict`：返回 `{"zip": Path, "sums": Path, "version": str, "files": list[str]}`
  - 产物：`<out_dir>/doudian-product-images.zip`、`<out_dir>/SHA256SUMS.txt`；zip 根目录含 `.release-manifest.json`，格式 `{"version": str, "files": {rel_path: sha256}, "remove": list[str]}`（清单本身不计入 `files`）。
  - 包含：`VERSION`、README、SKILL、交付清单、使用说明、`app.bat`、`安装.bat`、`启动控制台.bat`、`重启控制台.bat`、`scripts/`（不含 `scripts/tests/`）、`assets/`、`references/`。
  - 排除目录：`.git`、`.github`、`docs`、`.tmp`、`.state`、`.playwright-mcp`、`__pycache__`、`.pytest_cache`、`scripts/tests`；排除文件：隐藏文件（点开头）、`*.pyc`、`*.stackdump`、`.release-manifest.json`。
  - 缺少 `VERSION`、`scripts/app.py`、`安装.bat`、`assets/config.yaml` 之一时抛 `ValueError`。
  - CLI：`python scripts/build_release.py [--out dist] [--version 1.6.0]`。

- [ ] **Step 1: 写失败测试**

`test_release_build.py` 在 `tmp_path` 构造最小程序树（必需文件 + `docs/`、`.github/`、`scripts/tests/`、`__pycache__/`、`.tmp/`、`ange.bat`），调用 `build_release(root, out, "1.6.0")` 后断言：

```python
def test_build_release_writes_verified_zip_and_manifest(tmp_path):
    res = build_release(root, tmp_path / "out", "1.6.0")
    with zipfile.ZipFile(res["zip"]) as zf:
        names = set(zf.namelist())
        manifest = json.loads(zf.read(".release-manifest.json"))
        assert {"VERSION", "scripts/app.py", "安装.bat", "assets/config.yaml"} <= names
        assert not any(n.startswith(("docs/", ".github/", "scripts/tests/", ".tmp/")) for n in names)
        assert "ange.bat" not in names
        assert manifest["version"] == "1.6.0"
        assert manifest["files"]["VERSION"] == hashlib.sha256(b"1.6.0").hexdigest()
        assert "ange.bat" in manifest["remove"] and "scripts/ange.py" in manifest["remove"]
    line = res["sums"].read_text(encoding="utf-8").strip()
    assert line == f"{hashlib.sha256(res['zip'].read_bytes()).hexdigest()}  doudian-product-images.zip"

def test_build_release_rejects_missing_required_files(tmp_path):
    # 只放 VERSION 时 build_release 抛 ValueError
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd scripts && python -m pytest tests/test_release_build.py -q`
Expected: FAIL（模块不存在）

- [ ] **Step 3: 实现**

`build_release.py` 按上述规则收集文件、计算 sha256、写 manifest 与 zip（条目使用 POSIX 相对路径，按路径排序），再计算 zip 哈希写 `SHA256SUMS.txt`。`--version` 传入时校验与根 `VERSION` 一致或直接使用传入值并校验 semver；实现以 spec 为准。

- [ ] **Step 4: 运行测试确认通过**

Run: `cd scripts && python -m pytest tests/test_release_build.py -q`
Expected: PASS

---

### Task 3: 更新器核心模块

**Files:**
- Create: `scripts/pipeline/updater.py`
- Test: `scripts/tests/test_updater.py`

**Interfaces:**
- Produces（供控制台调用）：
  - 常量：`GITHUB_REPO = "OWNER/REPO"`、`API_BASE = "https://api.github.com"`、`ASSET_ZIP = "doudian-product-images.zip"`、`ASSET_SUMS = "SHA256SUMS.txt"`、`MAX_ARCHIVE_BYTES = 200 * 1024 * 1024`
  - `_http_get(url: str, timeout: float) -> bytes`（实现用 `urllib.request.urlopen`，读取全部字节；测试可 monkeypatch）
  - `check_update(repo: str | None = None, timeout: float = 10) -> dict`：返回 `{"current": str, "latest": str, "available": bool, "notes": str, "published_at": str, "size": int, "asset_url": str, "checksums_url": str, "tag": str}`；无可用新版本时 `available=False` 且 `asset_url` 可为空；错误抛 `RuntimeError` 带可读信息（含 403 限流）。
  - `download_and_stage(info: dict, state_root: Path, timeout: float = 60) -> dict`：返回 `{"stage_dir": Path, "version": str, "manifest": dict, "archive": Path}`；任何校验失败抛 `RuntimeError` 并清理 unfinished 文件。
  - `apply_staged(stage_dir: Path, manifest: dict, program_root: Path, state_root: Path, python_exe: str, run=None) -> dict`：返回 `{"backup": Path, "version": str, "added": list[str], "removed": list[str], "pip_ran": bool}`；失败自动回滚、写 `last_result.json` 后重新抛异常。
  - `last_result(state_root: Path) -> dict | None`
  - 状态文件：`<state_root>/updates/last_result.json`，字段 `{version, status, time, error, backup}`。

- [ ] **Step 1: 写失败测试**

`test_updater.py` 用 monkeypatch 替换 `updater._http_get`，用 `zipfile` 在内存/临时目录造测试包，断言：

```python
def test_check_update_detects_newer_and_handles_errors(monkeypatch): ...
    # releases/latest 返回 tag v1.6.1 + assets；available True, latest "1.6.1"
    # 返回 tag v1.6.0 -> available False
    # _http_get 抛 OSError / HTTPError 403 -> RuntimeError 且含可读提示

def test_download_rejects_bad_checksum_and_cleans_up(tmp_path, monkeypatch): ...
    # SHA256SUMS 与 zip 不匹配 -> RuntimeError；stage 目录不残留成功产物

def test_download_rejects_zip_path_traversal(tmp_path, monkeypatch): ...
    # zip 含 "../evil.txt" -> RuntimeError

def test_download_rejects_manifest_version_or_hash_mismatch(tmp_path, monkeypatch): ...

def test_apply_staged_replaces_files_removes_legacy_and_backs_up(tmp_path): ...
    # 程序目录含旧文件、旧 .release-manifest.json、未受管文件 user.txt
    # 新清单含 scripts/app.py 新内容 + remove ["ange.bat"]；旧清单含 stale.txt
    # 断言 app.py 更新、stale.txt 与 ange.bat 被删、user.txt 保留、
    # backup 中能找回旧 app.py 与 stale.txt、新 .release-manifest.json 已写入

def test_apply_staged_rolls_back_when_requirements_pip_fails(tmp_path): ...
    # 新旧 requirements.txt 不同，run 假函数返回 (1, "pip failed")
    # 断言抛 RuntimeError、旧 app.py 恢复、新增文件移除、last_result status=failed

def test_apply_without_old_manifest_still_works(tmp_path): ...
```

签名以 Interfaces 为准；`run` 默认调用 `subprocess.run([python_exe, "-m", "pip", "install", "-r", str(program_root / "scripts" / "requirements.txt")], ...)`，返回 `(code, output)`，在 `PIP_INDEXES` 环境变量/参数下工作。

- [ ] **Step 2: 运行测试确认失败**

Run: `cd scripts && python -m pytest tests/test_updater.py -q`
Expected: FAIL（模块不存在）

- [ ] **Step 3: 实现更新器**

按设计文档第 5 节实现：
- `check_update` 请求 `f"{API_BASE}/repos/{repo or GITHUB_REPO}/releases/latest"`，解析 `tag_name`、`body`、`published_at`、`assets`（按 `name` 找固定资产名），比较 `is_newer`；`repo` 为空或等于占位符时抛 `RuntimeError("未配置更新仓库")`。
- `download_and_stage` 创建 `<state_root>/updates/`，下载 `SHA256SUMS.txt` 和 zip，校验大小与 sha256；解压时拒绝绝对路径、`..`、`\` 路径与非法条目；读取 `.release-manifest.json`，校验版本等于 `latest`、清单文件存在且哈希一致、必需文件 `VERSION`/`scripts/app.py`/`安装.bat` 存在；成功后返回，失败清理临时目录/文件。
- `apply_staged` 按设计顺序备份 → 写入（临时文件 + `os.replace`）→ 删除旧清单多余文件与 `manifest["remove"]` → 写新清单 → requirements 哈希变化时执行 pip → 写 `last_result` 成功；任一异常执行回滚（恢复备份、删除本次新增文件、恢复旧清单）并写 `last_result` 失败。
- 所有路径都做相对路径越界检查，拒绝绝对路径与 `..`。

- [ ] **Step 4: 运行测试确认通过**

Run: `cd scripts && python -m pytest tests/test_updater.py -q`
Expected: PASS

---

### Task 4: 控制台更新接口与平滑重启回调

**Files:**
- Modify: `scripts/pipeline/console_server.py`（`__init__` 更新状态、`begin_exit`/`_finish_exit`、`settings` 返回值不变、新增 `update_status`/`check_update`/`start_update`/`_update_worker`/`_apply_update`、GET/POST 路由）
- Test: `scripts/tests/test_update_api.py`

**Interfaces:**
- Consumes: `app_version.current_version()`、`updater.check_update/download_and_stage/apply_staged/last_result`、`state_root(self.cfg)`。
- Produces:
  - `ConsoleServer.begin_exit(self, *, restart: bool, after_service_stop=None) -> bool`：保存回调；`_finish_exit` 在服务停止（`request_stop()` 并等 `running` 为假）后执行回调（异常写 stderr，不阻止关闭），再 `request_shutdown()`。
  - `ConsoleServer.update_status() -> dict`：`{"current_version": str, "state": {"phase", "version", "message", "error"}, "last_result": dict | None}`；初始 phase 为 `idle`。
  - `ConsoleServer.check_update() -> dict`：调 `updater.check_update(repo=getattr(self.cfg, "update_repo", "") or None)`，成功则缓存到 `self._update_latest`。
  - `ConsoleServer.start_update(version: str) -> dict`：
    - 必须 `_supervised()`，否则抛 `ValueError("请通过启动控制台入口运行后再更新")`；
    - 更新中再次调用抛 `ValueError("更新正在进行")`；
    - 未检查或 `version != self._update_latest["latest"]` 或 `available` 为假时抛 `ValueError("请先检查更新")`；
    - 设置 phase `downloading`，启动 daemon 线程 `name="console-update"`，返回 `{"ok": True, "message": "开始下载更新…"}`。
  - worker：`download_and_stage` → phase `waiting` → `begin_exit(restart=True, after_service_stop=apply_cb)`；`apply_cb` 内 phase `applying`，用工作区 venv Python（不存在则 `sys.executable`）调 `apply_staged`，成功后 phase `restarting`；任何异常 phase `failed` 并记 error/message（回滚由 updater 完成）。
  - 路由：GET `/api/update/status`；POST `/api/update/check`；POST `/api/update/install`（body `{"version": ...}`）。

- [ ] **Step 1: 写失败测试**

`test_update_api.py`：

```python
def test_update_status_has_current_version_and_idle_state(): ...
def test_check_update_caches_latest(monkeypatch): ...
    # monkeypatch updater.check_update 返回 available True；调用后 _update_latest 被缓存
def test_start_update_requires_supervised(monkeypatch): ...
    # delenv PRODUCT_IMAGE_SUPERVISED -> ValueError
def test_start_update_rejects_unchecked_or_mismatched_version(monkeypatch): ...
def test_start_update_rejects_while_busy(monkeypatch): ...
    # 将 _update_state["phase"] 置为 "downloading"，再调用应抛 ValueError("更新正在进行")
def test_begin_exit_runs_callback_after_service_stops():
    # 假 service：status()["running"] 初始 True；request_stop 把 running 置 False 并记录顺序
    # 假 httpd：shutdown 记录顺序并 set event
    # begin_exit(restart=True, after_service_stop=cb) 后等待 event，断言顺序 service-stop < cb < shutdown
def test_begin_exit_continues_shutdown_when_callback_raises(): ...
```

夹具按 `test_console_public_url.py` 方式构造 `ConsoleServer.__new__`（或真实构造），补齐 `_update_lock`、`_update_state`、`_update_latest`、`_exit_lock`、`_exit_started`、`restart_requested`、`httpd`、`service`、`cfg`、`config_path`。

- [ ] **Step 2: 运行测试确认失败**

Run: `cd scripts && python -m pytest tests/test_update_api.py -q`
Expected: FAIL（方法/参数不存在）

- [ ] **Step 3: 实现接口与路由**

- `ConsoleServer.__init__` 初始化：
  `self._update_lock = threading.Lock()`、`self._update_state = {"phase": "idle", "version": "", "message": "", "error": ""}`、`self._update_latest = None`、`self._after_service_stop = None`。
- `begin_exit` 增加 `after_service_stop=None` 参数并赋值给 `self._after_service_stop`；`_finish_exit` 在服务停止后、`request_shutdown()` 前调用它（用 `getattr` 兼容测试夹具；捕获异常写 `sys.stderr` 并记录日志）。
- 实现 `update_status`/`check_update`/`start_update`/`_update_worker`/`_apply_update`，使用 `ROOT` 作为 `program_root`。
- 在 `do_GET` 的 `/api/settings` 附近加 `/api/update/status`；在 `do_POST` 的 `/api/settings/...` 附近加 `/api/update/check` 与 `/api/update/install`，`ValueError` 走现有 400 错误处理方式（参照相邻路由）。

- [ ] **Step 4: 运行测试确认通过**

Run: `cd scripts && python -m pytest tests/test_update_api.py tests/test_entry_cli.py -q`
Expected: PASS

---

### Task 5: 控制台「版本与更新」卡片

**Files:**
- Modify: `scripts/pipeline/console_ui.html`（`card-prompts` 或 `card-watermark` 后新增 `card-update`）
- Modify: `scripts/pipeline/static/console.js`
- Modify: `scripts/pipeline/static/console.css`（仅按需补充）
- Verify: 运行控制台 + 浏览器检查

**Interfaces:**
- Consumes: `GET /api/update/status`、`POST /api/update/check`、`POST /api/update/install`。
- DOM id：`card-update`、`sum-update`、`update-state`、`update-current`、`update-check`、`update-notes`、`update-install`、`update-message`。

- [ ] **Step 1: 添加 HTML 卡片**

新增卡片（`data-card="update"`、`data-open="false"`）：标题「版本与更新」，摘要 `sum-update`，当前版本 `update-current`，状态胶囊 `update-state`，「检查更新」按钮 `update-check`，更新说明区 `update-notes`（默认 hidden，纯文本 `textContent` 填充），「更新到 vX.Y.Z」按钮 `update-install`（默认 disabled），状态/结果提示 `update-message`。

- [ ] **Step 2: 添加 JS 逻辑**

- `loadSettings` 末尾调用 `loadUpdateStatus()`。
- `loadUpdateStatus`：GET `/api/update/status`，显示 `当前 v{current_version}`；摘要显示当前版本或检测到的可用版本；若 `state.phase` 为 `downloading/waiting/applying/restarting` 则继续轮询并显示 `state.message`；读取 `last_result` 在空闲时显示上一次更新结果/失败原因。
- `checkUpdate`：POST `/api/update/check`，成功后显示 `latest`、`notes`（`textContent`）、`size`（KB/MB），启用 `update-install`，摘要显示「有新版本 vX」；失败 toast。
- `installUpdate`：`confirm("更新到 vX？会在当前款处理完成后自动重启控制台。")` 后 POST `/api/update/install`，启动 1 秒轮询 `loadUpdateStatus`；当请求失败或 phase 为 `restarting` 时显示「控制台正在重启更新…」，轮询 `/api/console/info` 记录旧 `boot_id`，检测到新 boot_id 或恢复后 `location.reload()`。
- 事件：`update-check` 点击检查；`update-install` 点击安装；卡片加入现有 `setupCards` 自动折叠体系。

- [ ] **Step 3: 验证**

Run: `cd scripts && python -m pytest tests -q`
Expected: PASS

再重启控制台并用浏览器确认：设置页出现「版本与更新」卡片、显示当前版本 `v1.6.0`、无重复 id、0 个 JS 报错；检查更新在无网络/占位仓库时给出可读错误而非崩溃（mock 或真实调用）。

---

### Task 6: GitHub Actions 发布工作流与仓库配置（需先确认）

**Files:**
- Create: `.github/workflows/release.yml`（写之前向用户确认 CI 配置）
- Modify: `scripts/pipeline/updater.py`（填入用户提供的 `GITHUB_REPO`）

**Interfaces:**
- 触发 `push.tags: ["v*.*.*"]`，`permissions: contents: write`，`windows-latest`；步骤：
  1. `actions/checkout@v4`（fetch-depth 0 可选）
  2. `actions/setup-python@v5`（3.11）
  3. `python -m pip install -r scripts/requirements.txt pytest`
  4. 校验 tag：`v${GITHUB_REF_NAME#v}` 去掉 `v` 后等于 `VERSION` 内容，否则失败
  5. `working-directory: scripts` 运行 `python -m pytest tests -q`
  6. `python scripts/build_release.py --out dist`
  7. 用 `gh release create "${{ github.ref_name }}" dist/doudian-product-images.zip dist/SHA256SUMS.txt --generate-notes --title "${{ github.ref_name }}"`（`GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}`）创建 Release

- [ ] **Step 1: 向用户确认工作流文件**

按用户规则，写 `.github/workflows/release.yml` 前展示上述内容并取得明确同意；未确认前不创建该文件、不推送。

- [ ] **Step 2: 获取仓库地址并填入**

向用户确认目标公开仓库 `owner/repo`，把 `updater.GITHUB_REPO` 的 `OWNER/REPO` 替换为真实值；若暂未提供则保留占位并在完成报告中标明。

- [ ] **Step 3: 创建或更新工作流文件并验证 YAML**

写入确认后的 `.github/workflows/release.yml`；用 `python -c "import yaml; yaml.safe_load(open('.github/workflows/release.yml', encoding='utf-8'))"` 验证语法（如本地有 PyYAML）。

- [ ] **Step 4: 本地构建与测试验证**

Run: `python scripts/build_release.py --out .tmp/release-check`
Expected: 生成 `.tmp/release-check/doudian-product-images.zip` 与 `SHA256SUMS.txt`，退出码 0。
Run: `cd scripts && python -m pytest tests -q`
Expected: PASS

---

### Task 7: 安装、使用与交付文档更新

**Files:**
- Modify: `README.md`、`抖店商品图自动处理-使用说明-v1.5.7.md`、`交付清单.md`

- [ ] **Step 1: 更新文档**

- README/使用说明新增「检查更新」章节：控制台「系统设置 → 版本与更新」操作步骤、更新在当前款完成后自动重启、备份位于工作区 `.state\updates\`、失败自动回滚、`supervisor.py`/托盘更新下次完整重启生效、GitHub 访问失败时可稍后重试或手动下载。
- 交付清单改为：管理员改 `VERSION` → 打 tag `vX.Y.Z` → 推送触发 Actions 发布 Release；客户首次安装解压一次 Release zip 并运行 `安装.bat`，以后通过控制台更新；验收增加「版本与更新显示当前版本」与一次测试更新检查。
- 在文档中注明首次从旧版本升级到 1.6.0 仍建议重新运行一次 `安装.bat` 以迁移计划任务名。

- [ ] **Step 2: 全量测试**

Run: `cd scripts && python -m pytest tests -q`
Expected: PASS
