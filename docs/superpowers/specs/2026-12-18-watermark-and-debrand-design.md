# 水印可配置与去品牌化设计

日期：2026-12-18
状态：待确认

## 1. 意图

软件要交付给不同商家使用，不能把当前商家的名称、字体和颜色写死在程序里。商家应能在控制台里设置出图水印；同时除默认工作区目录名外，去掉程序内部对 `ange` 品牌的绑定。

## 2. 目标与非目标

目标：

- 水印文案、字体、字号、颜色、垂直位置存到工作区 `config.yaml`，控制台可视化编辑。
- 文案留空即不绘制水印。
- 水印只作用于细节图，保持现有交付规格。
- 移除 `ANGE_*` 环境变量、`ange.bat`、`scripts/ange.py` 等品牌命名；默认工作区目录名 `ange_doubao_workspace` 暂时保留。
- 旧工作区能直接升级：缺少 `watermark` 配置时按“无水印”默认值加载，不报错。
- 同步文档、测试、`references/image-rules.md`。

非目标：

- 不改主图、白底图、功能图加字规则。
- 不做水印图片 logo、多行排版、水平位置、旋转、透明度等能力。
- 不改工作区目录名，不做旧环境变量/旧 bat 的双写兼容。

## 3. 已确认决策

1. 水印配置写入工作区 `config.yaml`；控制台新增「水印」设置卡片，支持内容、字体（常见系统字体下拉或字体文件路径）、字号、颜色、位置；内容留空不画水印。
2. 只在细节图上绘制，白底图和主图不加字。
3. 工作区目录名 `ange_doubao_workspace` 保留；环境变量、bat 名去掉 `ange`。
4. 本次一并去掉其他用户可见/活动代码中的 `ange` 标识（统一入口脚本、计划任务名、Cookie、服务标识、托盘互斥名、Node 便携目录）。

## 4. 配置设计

### 4.1 工作区 `config.yaml`

新增顶层段：

```yaml
watermark:
  text: ""              # 留空 = 不画水印
  font: "msyh.ttc"      # 常见系统字体文件名，或字体文件绝对路径
  size: 68              # 1200×1200 画布上的字号 px，范围 12–300
  color: "#FFFFFF"      # #RRGGBB
  position_y: 0.5       # 垂直中心位置比例：0=顶部，0.5=居中，1=底部；水平始终居中
```

- `assets/config.yaml` 模板加入以上默认段，不再包含任何商家名；`text` 默认空。
- 旧工作区没有 `watermark` 段时，`load_config` 使用默认值（空文案，不绘制水印）。不会自动把旧的 `ANGE SUNNY` 迁入配置，升级后由商家在控制台填一次。
- `config.py` 新增不可变 dataclass `WatermarkConfig(text, font, size, color, position_y)`，挂到 `Config.watermark`，带默认值以兼容旧配置。
- `load_config` 做容错：非字符串/空字体回落 `msyh.ttc`；字号非法回落 68；颜色不符合 `^#[0-9A-Fa-f]{6}$` 回落 `#FFFFFF`；`position_y` 非数字或越界则夹到 0–1；文案 `strip()` 后保存。

### 4.2 `assets/rules/layout.yaml`

删除商家相关字段：`logo_text`、`logo_width`、`logo_color`、`logo_y_default`、`logo_y_single`。保留 `canvas`、`dpi`、`backgrounds`、`notes`。水印不再从 layout 规则读取。

## 5. 渲染设计

`scripts/pipeline/layout.py`：

- 删除 `_LOGO_FONT_NAME`、`_LOGO_FONT_SIZE`；注释字体保持不变。
- 新增 `resolve_font(font) -> Path | None`：
  - 如果是已存在的绝对路径，直接使用；
  - 否则在系统字体目录按文件名查找（Windows `%WINDIR%\Fonts`、`%LOCALAPPDATA%\Microsoft\Windows\Fonts`；macOS `/System/Library/Fonts`、`/Library/Fonts`；Linux `/usr/share/fonts` 递归查找）；
  - 用 `lru_cache` 缓存结果。
- 新增 `font_available(font) -> bool` 与 `common_fonts() -> list[dict]`，供控制台下拉使用（微软雅黑 `msyh.ttc`、微软雅黑粗体 `msyhbd.ttc`、黑体 `simhei.ttf`、宋体 `simsun.ttc`、Arial `arial.ttf`、Arial Bold `arialbd.ttf`；仅返回本机可解析的字体）。
- `_draw_watermark(canvas, watermark, rule)`：
  - `text = str(watermark.get("text") or "").strip()`；为空直接返回，不绘制任何像素。
  - 用 `font` 对应字体、`size` 字号直接栅格化文本并裁到墨迹 bbox；仅当墨迹宽度超过画布宽度减两侧安全边距（各 40px）时，才等比缩小到可用宽度，避免长文案溢出。不再沿用旧版“强制缩放到固定 451px 宽”的逻辑。
  - 颜色用 `ImageColor.getrgb(color)`，水平居中，纵向中心 `round(canvas.height * position_y)`；绘制结果夹在画布内。
  - 字体文件在渲染时找不到时回退到 `msyh.ttc` / 系统默认字体，不中断出图。
- `render_detail(src, out, bg, watermark, rule)` 改为接收 watermark 字典并调用 `_draw_watermark`。
- `render_all(refined, out_dir, category, material, rule, watermark)`：细节图（含 `refined.assets` 分支和旧流程 `detail_jpgs`）传 watermark；`render_white_main` 不加字。
- `render_single_main` 当前无调用方，改为同样接收 watermark 字典（不再读取 `logo_y_single`），保持函数可用。
- `scripts/pipeline/deps.py` 的 `layout_fn` 调用 `layout.render_all(..., layout_rules, dataclasses.asdict(cfg.watermark))`。

## 6. 控制台设计

### 6.1 接口

- `GET /api/settings` 增加：
  - `watermark`: `{text, font, size, color, position_y}`（当前生效值）；
  - `watermark_fonts`: `[{value, label}]`（`layout.common_fonts()`；若当前配置字体不在列表中，前端仍保留为自定义项）。
- 新增 `POST /api/settings/watermark`，请求体 `{text, font, size, color, position_y}`：
  - 校验文案 ≤ 60 字；字体必须可用（`layout.font_available`），否则返回 400 `字体不可用：...`；字号 12–300 整数；颜色 `#RRGGBB`；`position_y` 0–1 数字；
  - 通过 `patch_config_file` 写入 `watermark` 段，并调用现有 `_save_config` / `_reload_config`；
  - 配置相同则返回 `changed: false`；
  - 保存后如果执行器正在运行，调用 `self.service.restart()`，让当前款跑完后用新配置重新启动执行器；未运行则下一款直接生效。响应返回 `{ok, changed, restarting, backup, message, watermark, watermark_fonts}`。
- 热生效修正：`ServiceManager.set_config(cfg, deps=None)` 支持同时更新 `_deps`；`ConsoleServer._reload_config` 在重建 deps 后传入，保证 `service.restart()` 拉起的执行器拿到新 `layout` 配置。

### 6.2 「水印」设置卡片

位置：系统设置页新增折叠卡片「水印」，样式沿用现有 `.card` / `.tile` / `.field` 体系：

- 文案：文本框，placeholder「留空则不加水印」；
- 字体：下拉（`watermark_fonts`）+「自定义字体文件…」选项；选自定义时显示路径输入框（可填绝对路径或字体文件名）；
- 字号：数字输入 12–300；
- 颜色：颜色选择器 `<input type="color">`（内部值 `#RRGGBB`）；
- 垂直位置：0–100% 滑杆，默认 50%，提交时除以 100；
- 保存按钮「保存水印设置」；保存成功 toast 提示；若当前款处理中提示“当前款完成后生效”；
- 卡片摘要：`未启用（不加水印）` 或 `已启用：<文案>`；
- 表单输入纳入现有 `settingsDirty` 机制；保存后刷新摘要与解析到的字体/自定义路径状态。

## 7. 去品牌化清单

保留：默认工作区目录 `ange_doubao_workspace`（`workspace.WORKSPACE_NAME`）。

替换：

| 现状 | 新值 |
|---|---|
| `ange.bat` | `app.bat` |
| `scripts/ange.py`（`prog="ange"`） | `scripts/app.py`（`prog="app"`） |
| `ANGE_WORKSPACE` | `PRODUCT_IMAGE_WORKSPACE` |
| `ANGE_SUPERVISED` | `PRODUCT_IMAGE_SUPERVISED` |
| `ANGE_PIP_INDEX` | `PIP_INDEX_URL`（标准 pip 环境变量） |
| 计划任务 `AngeConsole` | `ProductImageConsole` |
| Cookie `ange_console` | `product_image_console` |
| HTTP 标识 `ange-console/1.0` | `product-image-console/1.0` |
| 托盘互斥名/图标 ID/线程名 `ange_*` | `product_image_*` |
| 便携 Node 目录 `%LOCALAPPDATA%\ange_node` | `%LOCALAPPDATA%\product_image_node`；读取时若新目录不存在、旧目录存在则沿用旧目录，避免已有机器重装 Node |

安装脚本迁移：`install_tasks.ps1` 注册 `ProductImageConsole` 成功后，尝试注销旧 `AngeConsole` 任务并删除 HKCU Run 中的同名值；失败则打印提示。已有安装通过远程更新只替换文件，计划任务改名在用户下次运行 `安装.bat` 时完成（旧任务指向的 `scripts\supervisor.py` 路径不变，不影响旧任务继续拉起）。根目录 `安装.bat`、`启动控制台.bat`、`重启控制台.bat` 改调 `app.bat`；文档、测试、`references/image-rules.md`（改为“细节图按水印配置叠加文字”）同步更新。旧任务的清理字符串作为迁移代码保留。

## 8. 测试与验收

- 单元测试：
  - `test_layout_detail_crop.py` 适配新签名，断言空文案不改变像素、非空文案按配置颜色/位置绘制、长文案自动缩宽。
  - 新增水印配置加载测试：缺省段默认值、非法值容错、保存读取往返。
  - 新增水印保存接口测试：合法保存写入 config 并热更新；空文案允许；非法字体/字号/颜色/位置返回 400。
  - 入口/计划任务/环境变量测试改为新命名（`import app`、`PRODUCT_IMAGE_*`、`ProductImageConsole`）。
- 回归：现有测试全通过。
- 手工验收：控制台设置水印文案/字体/字号/颜色/位置并保存，出细节图确认生效、白底主图无字；清空文案后新图无水印；重启后配置仍生效；旧配置无 `watermark` 段可正常启动控制台和出图。
- 文档：README、使用说明、SKILL.md 更新命令、环境变量、水印设置章节；删除用户可见的 `ANGE SUNNY` 描述。

## 9. 留给实现者的决定

- 具体 CSS 细节复用现有卡片样式，不新增视觉体系。
- 字体渲染时的具体回退顺序与 `common_fonts` 的展示顺序可按实现调整，但必须保证校验与渲染使用同一套 `resolve_font`。
- 自定义字体路径的展示/省略方式按现有输入框宽度处理。
