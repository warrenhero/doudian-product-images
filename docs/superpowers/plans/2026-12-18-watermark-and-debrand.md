# 水印可配置与去品牌化实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让水印可在工作区 `config.yaml` 与控制台中配置（仅细节图），并去掉除默认工作区目录名外的 `ange` 品牌命名。

**Architecture:** 配置层新增 `Config.watermark` 并由 `deps.build_deps` 注入排版函数；`layout.py` 用同一套 `resolve_font` 完成渲染与控制台校验；控制台通过现有 `_save_config`/`_reload_config` 热更新并在执行器运行中重启执行器；其余品牌命名统一替换为通用名，计划任务在安装时迁移。

**Tech Stack:** Python 3.10+、Pillow、PyYAML、ThreadingHTTPServer、原生 HTML/CSS/JS。

**Spec:** `docs/superpowers/specs/2026-12-18-watermark-and-debrand-design.md`

## Global Constraints

- 默认工作区目录名保留为 `ange_doubao_workspace`；不要改工作区数据格式之外的既有文件。
- 不新增第三方运行时依赖；字体查找使用 Pillow + 系统字体目录。
- 所有测试命令从仓库根执行：`cd scripts && python -m pytest tests/<file>.py -q`。
- 不自动 `git commit` / `git push`；每个任务以本地修改和测试通过结束，用户要求提交时再展示摘要并提交。
- 界面与文档使用简体中文；代码、文件名、变量名用英文。
- 水印只画在细节图；白底主图不画字。

## Review Focus

1. 文案为空或只有空白：任何图都不能出现水印像素。
2. 旧工作区 `config.yaml` 缺少 `watermark` 段或字段类型非法：按默认值加载且不崩，不自动写入旧商家名。
3. 自定义字体文件不存在、长文案超宽：保存时拒绝非法字体；渲染时自动缩宽且不越界。
4. 保存水印时执行器正在处理当前款：当前款用旧配置跑完，之后执行器用新配置重启；空闲时下一款生效。
5. 旧安装的 `AngeConsole` 任务、旧环境变量、旧 `ange_node` 目录：安装脚本迁移旧任务不重复自启，旧便携 Node 仍可被找到。

---

### Task 1: 水印配置结构与模板

**Files:**
- Modify: `scripts/pipeline/config.py:94-110`（`Config`）、`scripts/pipeline/config.py:120-207`（`load_config`）
- Modify: `assets/config.yaml`
- Modify: `assets/rules/layout.yaml`
- Test: `scripts/tests/test_watermark_config.py`（新建）

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class WatermarkConfig: text: str = ""; font: str = "msyh.ttc"; size: int = 68; color: str = "#FFFFFF"; position_y: float = 0.5`
  - `Config.watermark: WatermarkConfig = WatermarkConfig()`
  - `load_config(path)` 读取顶层 `watermark`：`text.strip()`；`font` 为空回落 `"msyh.ttc"`；`size` 转 int 并对 12–300 夹取，非法回落 68；`color` 必须匹配 `^#[0-9A-Fa-f]{6}$`，否则 `#FFFFFF`；`position_y` 转 float 并夹到 0–1，非法回落 0.5。

- [ ] **Step 1: 写失败测试**

```python
from pathlib import Path
import yaml
from pipeline.config import WatermarkConfig, load_config

TEMPLATE = Path(__file__).resolve().parents[2] / "assets" / "config.yaml"

def test_template_has_empty_watermark_defaults():
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    assert data["watermark"] == {"text": "", "font": "msyh.ttc", "size": 68,
                                 "color": "#FFFFFF", "position_y": 0.5}

def test_layout_rule_has_no_brand_logo_fields():
    data = yaml.safe_load((TEMPLATE.parent / "rules" / "layout.yaml").read_text(encoding="utf-8"))
    assert not any(key.startswith("logo_") for key in data)

def test_missing_watermark_section_uses_defaults(tmp_path):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data.pop("watermark", None)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert load_config(path).watermark == WatermarkConfig(text="", font="msyh.ttc", size=68,
                                                          color="#FFFFFF", position_y=0.5)

def test_invalid_watermark_values_fall_back(tmp_path):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data["watermark"] = {"text": "  ACME  ", "font": "", "size": "x",
                         "color": "white", "position_y": 2}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    wm = load_config(path).watermark
    assert (wm.text, wm.font, wm.size, wm.color, wm.position_y) == (
        "ACME", "msyh.ttc", 68, "#FFFFFF", 1.0)

def test_watermark_valid_values_and_clamp(tmp_path):
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    data["watermark"] = {"text": "Brand", "font": "arialbd.ttf", "size": 500,
                         "color": "#123abc", "position_y": -1}
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    wm = load_config(path).watermark
    assert (wm.font, wm.size, wm.color, wm.position_y) == ("arialbd.ttf", 300, "#123abc", 0.0)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd scripts && python -m pytest tests/test_watermark_config.py -q`
Expected: FAIL（`ImportError: WatermarkConfig` / 缺 `watermark` 段）

- [ ] **Step 3: 实现配置与模板**

在 `config.py` 加 `WatermarkConfig` 与 `Config.watermark` 字段；在 `load_config` 末尾解析 `data.get("watermark") or {}`，用上方规则清洗。`assets/config.yaml` 增加 `watermark` 段；`assets/rules/layout.yaml` 删除 `logo_text`、`logo_width`、`logo_color`、`logo_y_default`、`logo_y_single`。

- [ ] **Step 4: 运行测试确认通过**

Run: `cd scripts && python -m pytest tests/test_watermark_config.py tests/test_config_tunnel_default.py tests/test_workspace_config.py -q`
Expected: PASS

---

### Task 2: 排版渲染改为读取水印配置

**Files:**
- Modify: `scripts/pipeline/layout.py`（font/logo 绘制、`render_detail`、`render_white_main` 不动、`render_single_main`、`render_all`）
- Modify: `scripts/pipeline/deps.py:287-288`（`layout_fn`）
- Modify: `scripts/tests/test_layout_detail_crop.py`
- Test: `scripts/tests/test_layout_watermark.py`（新建）

**Interfaces:**
- Consumes: `Config.watermark`（Task 1）。
- Produces:
  - `resolve_font(font: str) -> Path | None`
  - `font_available(font: str) -> bool`
  - `common_fonts() -> list[dict[str, str]]`（元素 `{"value": "msyh.ttc", "label": "微软雅黑"}`，只返回本机可解析字体）
  - `render_detail(src, out, bg, watermark: dict, rule: dict) -> Path`
  - `render_single_main(png, out, bg, watermark: dict, rule: dict) -> Path`
  - `render_all(refined, out_dir, category, material, rule: dict, watermark: dict) -> list[Path]`
- `deps.build_deps` 的 `layout_fn` 调用 `layout.render_all(refined, out_dir, category, material, layout_rules, dataclasses.asdict(cfg.watermark))`。

- [ ] **Step 1: 写失败测试**

修改 `test_layout_detail_crop.py`：`RULE` 去掉 `logo_*` 字段，调用改为
`layout.render_detail(path, tmp_path / "out.jpg", "#DCDBD5", WATERMARK, RULE)`，其中
`WATERMARK = {"text": "TEST", "font": "arialbd.ttf", "size": 40, "color": "#FFFFFF", "position_y": 0.5}`。

新建 `test_layout_watermark.py`：

```python
from types import SimpleNamespace
from PIL import Image, ImageDraw
from pipeline import layout

RULE = {"canvas": [400, 400], "dpi": 72,
        "backgrounds": {"light": "#DCDBD5", "dark": "#FDFDFB", "regular": "#EFEFEF", "white": "#FFFFFF"}}

def _font():
    fonts = layout.common_fonts()
    assert fonts, "当前系统应有可用字体"
    return fonts[0]["value"]

def _red_pixels(path):
    with Image.open(path) as img:
        rgb = img.convert("RGB")
        return [(x, y) for y in range(rgb.height) for x in range(rgb.width)
                if rgb.getpixel((x, y))[0] > 180 and rgb.getpixel((x, y))[1] < 100]

def test_empty_or_blank_text_draws_nothing(tmp_path):
    src = Image.new("RGB", (400, 400), (128, 128, 128))
    path = tmp_path / "src.jpg"; src.save(path)
    for text in ("", "   "):
        wm = {"text": text, "font": _font(), "size": 80, "color": "#FF0000", "position_y": 0.5}
        out = layout.render_detail(path, tmp_path / "out.jpg", "#808080", wm, RULE)
        assert _red_pixels(out) == []

def test_text_rendered_at_configured_position_and_color(tmp_path):
    src = Image.new("RGB", (400, 400), (128, 128, 128))
    path = tmp_path / "src.jpg"; src.save(path)
    wm = {"text": "BRAND", "font": _font(), "size": 40, "color": "#FF0000", "position_y": 0.25}
    out = layout.render_detail(path, tmp_path / "out.jpg", "#808080", wm, RULE)
    pts = _red_pixels(out)
    assert pts and sum(y for _, y in pts) / len(pts) < 200

def test_long_text_shrinks_inside_margins(tmp_path):
    src = Image.new("RGB", (400, 400), (128, 128, 128))
    path = tmp_path / "src.jpg"; src.save(path)
    wm = {"text": "VERY LONG WATERMARK TEXT " * 3, "font": _font(), "size": 300,
          "color": "#FF0000", "position_y": 0.5}
    out = layout.render_detail(path, tmp_path / "out.jpg", "#808080", wm, RULE)
    pts = _red_pixels(out)
    assert pts and all(40 <= x < 360 for x, _ in pts)

def test_white_main_has_no_watermark(tmp_path):
    detail = Image.new("RGB", (400, 400), (220, 220, 220))
    detail_path = tmp_path / "d.jpg"; detail.save(detail_path)
    main = Image.new("RGBA", (400, 400), (200, 200, 200, 255))
    main_path = tmp_path / "m.png"; main.save(main_path)
    refined = SimpleNamespace(assets=[], detail_jpgs=[detail_path], main_png=main_path)
    wm = {"text": "BRAND", "font": _font(), "size": 60, "color": "#FF0000", "position_y": 0.5}
    outs = layout.render_all(refined, tmp_path / "out", "top", "", RULE, wm)
    assert any(_red_pixels(p) for p in outs[:-1])
    assert _red_pixels(outs[-1]) == []
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd scripts && python -m pytest tests/test_layout_detail_crop.py tests/test_layout_watermark.py -q`
Expected: FAIL（签名不匹配 / `common_fonts` 不存在）

- [ ] **Step 3: 实现字体解析与水印绘制**

- `layout.py` 删除 `_LOGO_FONT_NAME`、`_LOGO_FONT_SIZE`；新增 `resolve_font`（绝对路径存在则用；否则在 Windows `%WINDIR%\Fonts`、`%LOCALAPPDATA%\Microsoft\Windows\Fonts`，macOS `/System/Library/Fonts`、`/Library/Fonts`，Linux `/usr/share/fonts` 查找文件名，`lru_cache` 缓存）、`font_available`、`common_fonts`（按设计文档 6 个候选过滤）。
- `_draw_watermark(canvas, watermark, rule)`：空/空白文案直接 return；按配置字体与字号栅格化并裁到墨迹 bbox；宽度超过 `canvas.width - 80` 时等比缩到该宽度；颜色用 `ImageColor.getrgb`；x 水平居中、y 中心为 `round(canvas.height * position_y)` 并夹在画布内；字体缺失回退 `resolve_font("msyh.ttc")`，仍无则 Pillow 默认字体。
- 更新 `render_detail`、`render_single_main`、`render_all` 签名与调用；`render_white_main` 保持不变；更新 `deps.py` 传入 `dataclasses.asdict(cfg.watermark)`。

- [ ] **Step 4: 运行测试确认通过**

Run: `cd scripts && python -m pytest tests/test_layout_detail_crop.py tests/test_layout_watermark.py -q`
Expected: PASS

---

### Task 3: 控制台水印接口与热更新

**Files:**
- Modify: `scripts/pipeline/console_server.py:760-810`（`_reload_config`/`settings`）、`:865-960` 附近（新增 `save_watermark`）、`:1441-1450`（POST 路由）
- Modify: `scripts/pipeline/service_manager.py:229-238`（`set_config`）
- Test: `scripts/tests/test_console_watermark.py`（新建）
- Modify: `scripts/tests/test_console_public_url.py`（夹具补 `watermark` 字段）

**Interfaces:**
- Consumes: `layout.common_fonts()`、`layout.font_available()`、`WatermarkConfig`、`ConsoleServer._save_config`。
- Produces:
  - `ServiceManager.set_config(self, cfg, deps=None) -> None`：同步更新 `self.cfg`，传入 `deps` 时更新 `self._deps`。
  - `ConsoleServer.settings()` 返回追加 `watermark`（dict）与 `watermark_fonts`（list）。
  - `ConsoleServer.save_watermark(body: dict) -> dict`：校验通过后写 `watermark` 段；非法抛 `ValueError`；返回 `{ok, changed, restarting, backup, message, watermark, watermark_fonts}`。
  - POST `/api/settings/watermark` 调 `save_watermark(self._read_body())`。

- [ ] **Step 1: 写失败测试**

`test_console_watermark.py` 构造与 `test_console_public_url.py` 相同的轻量 `ConsoleServer.__new__` 夹具（`cfg` 带 `watermark=WatermarkConfig()`、`service` 用假对象记录 `restart()`，`_save_config` 应用 mutate 并更新 `cfg.watermark`），断言：

```python
def test_settings_exposes_watermark_and_fonts(tmp_path): ...
def test_save_watermark_writes_config_and_restarts_running_service(tmp_path):
    # body {"text": " ACME ", "font": font, "size": 80, "color": "#112233", "position_y": 0.75}
    # 断言 saved["watermark"] 为清洗后的值；假 service.restart_calls == 1；restarting True
def test_save_blank_watermark_allowed_and_disables(tmp_path):
    # text "  " -> 保存 text == ""，message 提示未启用水印
def test_save_watermark_unchanged_skips_write(tmp_path): ...
def test_save_watermark_rejects_invalid_values(tmp_path):
    # 字体 "no-such-font.ttf"、size 5/301、"abc"、color "white"、position_y -0.1/1.1、text 61 字
    # 每个都应 ValueError 且 saved == {}
def test_service_set_config_updates_deps():
    # ServiceManager(cfg, tmp_path/"config.yaml", deps=old)，set_config(new_cfg, deps=sentinel)
    # 断言 _deps is sentinel 且 cfg is new_cfg
```

并在 `test_console_public_url.py` 的 `_server` 夹具里给 `cfg` 加 `watermark=WatermarkConfig()`。

- [ ] **Step 2: 运行测试确认失败**

Run: `cd scripts && python -m pytest tests/test_console_watermark.py tests/test_console_public_url.py -q`
Expected: FAIL（`save_watermark` / `set_config` 参数不支持）

- [ ] **Step 3: 实现接口与热更新**

- `save_watermark` 按设计校验：文案 `strip()` 后 ≤60 字；字体非空且 `layout.font_available(font)`；size 为 12–300 的 int；颜色 `^#[0-9A-Fa-f]{6}$` 归一为大写；position_y 为 0–1 的 float。相同则 `changed: False`。
- mutate 写入 `data["watermark"] = {"text":..., "font":..., "size":..., "color":..., "position_y":...}`。
- `_save_config` 后若 `self.service.status().get("running")` 为真，调用 `self.service.restart()`；message 区分“当前款完成后生效”与“下一款生效”。
- `_reload_config` 中 `self.service.set_config(cfg)` 改为 `self.service.set_config(cfg, deps=self.deps)`。
- 在 `do_POST` 的 `/api/settings/chat-id` 附近加 `/api/settings/watermark` 路由；`settings()` 返回水印值与 `layout.common_fonts()`。

- [ ] **Step 4: 运行测试确认通过**

Run: `cd scripts && python -m pytest tests/test_console_watermark.py tests/test_console_public_url.py tests/test_console_prompts.py -q`
Expected: PASS

---

### Task 4: 控制台「水印」设置卡片

**Files:**
- Modify: `scripts/pipeline/console_ui.html`（`card-prompts` 之后新增 `card-watermark`）
- Modify: `scripts/pipeline/static/console.js`（`loadSettings`、新增水印渲染/保存函数与监听）
- Modify: `scripts/pipeline/static/console.css`（仅在需要时补充样式，复用现有 `.set-row/.row-main/.row-ctl/.tile`）
- Verify: 运行控制台 + 浏览器检查

**Interfaces:**
- Consumes: `GET /api/settings` 的 `watermark`、`watermark_fonts`；`POST /api/settings/watermark`。
- DOM id：`card-watermark`、`sum-watermark`、`wm-state`、`wm-text`、`wm-font`、`wm-font-custom`、`wm-size`、`wm-color`、`wm-position`、`wm-position-value`、`wm-save`。

- [ ] **Step 1: 添加 HTML 卡片**

在 `card-prompts` 的 `</section>` 后插入卡片（`data-card="watermark"`、`data-open="false"`），包含：文案输入框（maxlength 60、placeholder「留空则不加水印」）、字体下拉、自定义字体路径输入框（默认 hidden）、字号数字输入（min 12 max 300）、颜色 `<input type="color">`、垂直位置滑杆（0–100，默认 50）与百分比显示、`wm-save` 保存按钮；卡片摘要 `sum-watermark` 与状态胶囊 `wm-state`。

- [ ] **Step 2: 添加 JS 逻辑**

- `loadSettings` 拿到 `settings` 后调用 `applyWatermark(settings.watermark, settings.watermark_fonts || [])`。
- `applyWatermark`：回填文案/字号/颜色/位置（`Math.round(position_y * 100)`）；填充字体下拉；当前字体不在列表时追加 `__custom__` 并显示输入框；`setChips("sum-watermark", [{text: text ? "已启用：" + text : "未启用（不加水印）", tone: text ? "ok" : "warn"}])`；状态胶囊显示已保存/未启用。
- `saveWatermark`：读取表单（`__custom__` 时取 `wm-font-custom`），`position_y = Number(wm-position.value) / 100`，POST `/api/settings/watermark`；成功后回填返回的 watermark/fonts、更新摘要、toast `out.message`，失败 toast 错误。
- 事件监听：`wm-save` 点击保存；`wm-font` change 切换自定义输入框显示；`wm-position` input 更新百分比文字；文本/字号/颜色/滑杆/自定义路径输入置 `settingsDirty = true`；纳入现有 `["svc-auto", ...]` 监听列表风格。

- [ ] **Step 3: 校验与验证**

Run: `cd scripts && python -m pytest tests -q`
Expected: PASS

再启动/重启控制台并用浏览器打开「系统设置 → 水印」：确认卡片无重复 id、控制台 0 个 JS 报错、保存后 `D:\ange_doubao_workspace\config.yaml` 出现 `watermark` 段、摘要变为「已启用：…」；留空保存后摘要为「未启用（不加水印）」。

---

### Task 5: 去品牌命名（环境变量、入口、内部标识）

**Files:**
- Rename: `ange.bat` → `app.bat`；`scripts/ange.py` → `scripts/app.py`
- Modify: `安装.bat`、`启动控制台.bat`、`重启控制台.bat`
- Modify: `scripts/pipeline/workspace.py`（`WORKSPACE_ENV`、`PIP_INDEXES`）
- Modify: `scripts/supervisor.py:42`、`scripts/pipeline/console_server.py:67,96,1057`、`scripts/pipeline/logging_setup.py:96`
- Modify: `scripts/pipeline/tray.py`（互斥名、线程名、图标 id）
- Modify: `scripts/pipeline/proc.py`、`scripts/pipeline/install_cli.py`、`scripts/install_node.ps1`
- Modify tests: `scripts/tests/test_entry_cli.py`、`test_workspace_config.py`、`test_runtime_lifecycle.py`、`test_console_public_url.py`（如涉及 cookie/header）
- Test: `scripts/tests/test_debrand_names.py`（新建）

**Interfaces:**
- Produces:
  - `workspace.WORKSPACE_ENV = "PRODUCT_IMAGE_WORKSPACE"`
  - 环境变量 `PRODUCT_IMAGE_SUPERVISED`（supervisor 设置；console_server/logging_setup 读取）
  - `proc.portable_node_dirs(local_appdata: str | None = None) -> list[Path]`：依次返回 `%LOCALAPPDATA%/product_image_node/node`、`%LOCALAPPDATA%/ange_node/node`（旧目录兼容）；`install_cli._prepend_node_path` 与 `proc._extra_cli_dirs` 使用它。
  - `app.bat` 调 `scripts\app.py`；`scripts/app.py` 的 argparse `prog="app"`；bat 读取 `PRODUCT_IMAGE_WORKSPACE`。

- [ ] **Step 1: 写失败测试**

`test_debrand_names.py` 断言：

```python
from pathlib import Path
from pipeline import workspace
SCRIPT_DIR = Path(__file__).resolve().parents[1]
ROOT = SCRIPT_DIR.parent

def test_no_legacy_env_or_entry_names_in_active_files():
    files = [ROOT / "app.bat", ROOT / "安装.bat", ROOT / "启动控制台.bat",
             ROOT / "重启控制台.bat", SCRIPT_DIR / "app.py",
             SCRIPT_DIR / "supervisor.py", SCRIPT_DIR / "pipeline" / "workspace.py",
             SCRIPT_DIR / "pipeline" / "console_server.py",
             SCRIPT_DIR / "pipeline" / "logging_setup.py",
             SCRIPT_DIR / "pipeline" / "tray.py"]
    for path in files:
        assert path.is_file(), path
        text = path.read_text(encoding="utf-8")
        for bad in ("ANGE_", "scripts\\ange.py", "scripts/ange.py", "ange.bat",
                    "ange_console", "ange-console", "ange-tray"):
            assert bad not in text, f"{path} 仍含 {bad}"

def test_workspace_env_is_generic(monkeypatch, tmp_path):
    monkeypatch.setenv("PRODUCT_IMAGE_WORKSPACE", str(tmp_path))
    assert workspace.default_root() == tmp_path.resolve()

def test_legacy_node_dir_still_found(tmp_path, monkeypatch):
    old = tmp_path / "ange_node" / "node"
    old.mkdir(parents=True)
    (old / "node.exe").write_bytes(b"")
    dirs = __import__("pipeline.proc", fromlist=["portable_node_dirs"]).portable_node_dirs(tmp_path)
    assert dirs[0] == tmp_path / "product_image_node" / "node"
    assert old in dirs
```

更新现有测试：`test_entry_cli.py` 改 `import app` 并调 `app.main`；env 名改为 `PRODUCT_IMAGE_SUPERVISED`；`test_workspace_config.py` 使用 `PRODUCT_IMAGE_WORKSPACE`；`test_runtime_lifecycle.py` 改 env 名。

- [ ] **Step 2: 运行测试确认失败**

Run: `cd scripts && python -m pytest tests/test_debrand_names.py tests/test_entry_cli.py tests/test_workspace_config.py -q`
Expected: FAIL（旧文件名/旧环境变量仍存在）

- [ ] **Step 3: 完成重命名与替换**

- 重命名入口文件，更新 3 个中文 bat 转发到 `app.bat`；`app.bat` 中 `WS` 读取 `PRODUCT_IMAGE_WORKSPACE`，调用 `scripts\app.py`；`app.py` 文档/`prog` 改通用名。
- 替换环境变量：`workspace.WORKSPACE_ENV`、`PIP_INDEX_URL`；`supervisor.py` 与 `console_server.py`/`logging_setup.py` 使用 `PRODUCT_IMAGE_SUPERVISED`；`console_server.py` Cookie `product_image_console`、响应头 `product-image-console/1.0`；`tray.py` 互斥名/图标 id/线程名改 `product_image_*`。
- Node 目录：`proc.portable_node_dirs` 新目录优先、旧目录兜底；`install_cli._prepend_node_path` 按该列表找第一个存在 `node.exe` 的目录；`install_node.ps1` 默认 Root 改 `product_image_node`。
- `scripts/start_console.py`、`restart_console.py` 的 docstring 改指 `app.py`。

- [ ] **Step 4: 运行测试确认通过**

Run: `cd scripts && python -m pytest tests/test_debrand_names.py tests/test_entry_cli.py tests/test_workspace_config.py tests/test_runtime_lifecycle.py tests/test_logging_ownership.py tests/test_tray_behavior.py -q`
Expected: PASS

---

### Task 6: 计划任务更名与旧任务迁移

**Files:**
- Modify: `scripts/install_tasks.ps1`（`$TaskName`、env 变量、注释、注册后清理旧任务）
- Modify: `scripts/tests/test_install_tasks_supervisor.py`、`scripts/tests/test_install_tasks_runkey.py`
- Test: 在上述测试中追加断言

**Interfaces:**
- Produces: 计划任务名 `ProductImageConsole`；环境变量读取 `PRODUCT_IMAGE_WORKSPACE`；注册成功（计划任务或 HKCU Run 兜底）后尝试 `Unregister-ScheduledTask -TaskName 'AngeConsole'` 并移除其 Run 值，失败打印提示不抛错。

- [ ] **Step 1: 写失败测试**

在 `test_install_tasks_supervisor.py` 追加：

```python
def test_task_registers_generic_console_name_and_cleans_legacy():
    text = _text()
    assert "$TaskName = 'ProductImageConsole'" in text
    assert "PRODUCT_IMAGE_WORKSPACE" in text
    assert "Unregister-ScheduledTask" in text and "AngeConsole" in text
```

- [ ] **Step 2: 运行测试确认失败**

Run: `cd scripts && python -m pytest tests/test_install_tasks_supervisor.py -q`
Expected: FAIL

- [ ] **Step 3: 实现任务迁移**

改 `$TaskName = 'ProductImageConsole'`、env 读取与注释；把 `Register-AngeTask` 函数改名为 `Register-ConsoleTask`；新增 `Remove-LegacyTask` 函数（存在 `AngeConsole` 时 `Unregister-ScheduledTask -Confirm:$false`，并 `Remove-RunEntry 'AngeConsole'`；捕获异常仅提示）；在 `$consoleOk` 或 HKCU Run 写入成功分支后调用。保留旧 `AngePipeline*` 提示循环与 Run 键保护写法。

- [ ] **Step 4: 运行测试确认通过**

Run: `cd scripts && python -m pytest tests/test_install_tasks_supervisor.py tests/test_install_tasks_runkey.py -q`
Expected: PASS

---

### Task 7: 文档与引用同步

**Files:**
- Modify: `README.md`、`SKILL.md`、`交付清单.md`、`抖店商品图自动处理-使用说明-v1.5.7.md`、`references/image-rules.md`
- Modify: 文档中所有命令/目录/任务名示例（`ange.bat`、`scripts/ange.py`、`ANGE_*`、`AngeConsole`）

- [ ] **Step 1: 全量更新文档**

- 命令统一为 `app.bat` / `python scripts/app.py`；任务名 `ProductImageConsole`；环境变量 `PRODUCT_IMAGE_WORKSPACE`、`PRODUCT_IMAGE_SUPERVISED`、`PIP_INDEX_URL`；便携 Node 目录写作 `%LOCALAPPDATA%\product_image_node`；工作区目录仍写 `ange_doubao_workspace`。
- 新增水印说明：位置（控制台「系统设置 → 水印」与工作区 `config.yaml` 的 `watermark` 段）、字段含义、留空不加字、只作用于细节图、保存后当前款完成后生效、旧工作区默认无水印需首次设置。
- `references/image-rules.md` 把 `叠白色 ANGE SUNNY` 改为“按水印配置叠加文字（默认不加水印，仅细节图）”。
- `交付清单.md` 未发布条目补一行本次变更摘要。

- [ ] **Step 2: 验证无残留品牌引用**

Run: `grep -rniE "ANGE SUNNY|ANGE_|ange\.bat|scripts/ange\.py|AngeConsole" README.md SKILL.md 交付清单.md 抖店商品图自动处理-使用说明-v1.5.7.md references assets *.bat`
Expected: 无输出（`install_tasks.ps1` 的迁移代码与测试夹具中的旧名除外）。

- [ ] **Step 3: 跑全量测试**

Run: `cd scripts && python -m pytest tests -q`
Expected: PASS
