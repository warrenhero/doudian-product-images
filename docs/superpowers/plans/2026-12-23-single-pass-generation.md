# 单链路生图与本地裁切 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 每张原图只调用一次 Seedream 生成原比例成品，完成自检（最多修改 3 次）后由识图模型给出裁切框，程序超分并按框裁出 1:1 / 3:4 归档，删除旧的两套生图链路。

**Architecture:** 新建 `scripts/pipeline/single_pass.py` 作为唯一生图入口，内部注入 `generate_fn`（Seedream 原比例生成）与 `vision_fn`（豆包识图，自检/裁切规划共用）；`crop_plan.py` 负责裁切 JSON 解析与精确比例校正；`deps.py` 组装单一 `generate_fn` 交给编排器。编排器不再做整款验收重试循环，只写失败日志、排版、尺码图与送审归档；`staging` 与审核清单直接读取新链路产物与失败原因。

**Tech Stack:** Python 3.12、Pillow、OpenCV/NumPy、pytest、现有 ESPCN 超分 `pipeline.upscale`、现有豆包 CLI 调用层。

**Spec:** `docs/superpowers/specs/2026-12-23-single-pass-generation-design.md`

## Global Constraints

- 所有测试在 `scripts/` 目录执行：`python -m pytest tests -q`（从仓库根直接跑会 `ModuleNotFoundError: pipeline`）。
- 不新增第三方依赖、不新增配置项；最多修改次数 `MAX_REVISIONS = 3`（总生成次数 4）为模块常量。
- 固定数值：原比例归档超分长边 `4096`；主图 1:1 `1200×1200` RGBA PNG、主图 3:4 `900×1200` RGBA PNG；细节图 1:1 `1200×1200` JPEG、细节图 3:4 `900×1200` JPEG 且经 `imaging.pad_detail_image`；水洗标 1:1 `1200×1200` 白底 JPEG；裁切框面积下限 `0.10`、边界容差 `0.01`；版本标记 `.single_pass_v1`；失败日志 `vdir/failures.json`。1:1/3:4 必须从未超分的原比例成品按框裁切，仅当裁切块宽或高小于目标尺寸时才只对该裁切块做 ESPCN 超分，够大时直接 LANCZOS 缩小不调超分。
- 不自动 commit / push：每个任务只运行测试并保留工作区改动，提交等用户明确要求；红线删除操作（`uncropped.py`、旧测试文件）执行前需再次向用户确认。
- 回复与提交说明使用简体中文；代码、路径、变量名用英文；只做需求相关修改，不顺手重构无关代码。
- 水洗标沿用旧规则：不做豆包视觉自检，只归档 1:1 `水洗标/` 与原比例 `00_新建文件夹/`；派生后的 1:1 / 3:4 只做程序格式校验，不再调模型自检。
- 失败隔离：单图最终失败只记日志、不产出该图归档文件，不影响同款其他图；豆包额度/占用/共享服务不可用/CLI 崩溃按基础设施错误整款中止，不计入单图 4 次额度；零可用成品时整款失败，不归档空目录、不发审核卡。

## Review Focus

1. **旧工作区提示词不更新**：客户工作区已有旧 `visual_check.md`，`ensure_prompts` 只补缺失文件会让新链路继续用过时规则。期望：未修改过的官方模板随升级自动更新并刷新基线，客户手动改过的保留原样。测试在 Task 1。
2. **非正方形水洗标被方形校验误杀**：水洗标原比例图不是 1:1，直接调用旧 `verify_static`（要求 `width == height`）会全部失败。期望：水洗标原比例自检只查可打开与最小边，派生 1:1 仍按 1200×1200 方形检查。测试在 Task 3。
3. **基础设施错误与单图失败混淆**：`SeedreamError("crashed"/"timeout"/"occupied"/"quota_exhausted")`、`DailyLimitReached`、`DoubaoOccupied`、识图非零退出必须整款中止；`no_products`、产物缺失/无法读取才占一次修改额度。期望：前者只调用 1 次就抛出，后者最多 4 次后记单图失败。测试在 Task 5、Task 6。
4. **自检输出无法解析被静默当作通过**：旧 `parse_results` 对无 JSON 返回 `{}`。期望：解析失败先重试识图 1 次，仍失败只重试解析不重跑 Seedream，直接判该图失败并写明“自检结果无法解析”。测试在 Task 4、Task 6。
5. **裁切阶段误用超分图、裁切规划失败或主推色失败引发连带损失**：1:1/3:4 必须从未超分的原比例成品按框裁切，仅裁切块小于目标尺寸时才对该裁切块超分，不能整图先超分再裁切后降采样；裁切失败必须保留已通过自检的原比例成品并归档到 `00_新建文件夹/`，只跳过该图 1:1/3:4 及依赖它的派生；多色非主推色主图在主推色失败时降级为无版型参考，不连带失败。归档校验需按失败键跳过对应目标。测试在 Task 2、Task 6、Task 7、Task 9。

---

### Task 1: 重写视觉自检提示词、新增裁切规划提示词与模板升级

**Files:**
- Modify: `assets/prompts/visual_check.md`
- Create: `assets/prompts/crop_plan.md`
- Modify: `scripts/pipeline/prompts.py`（`ensure_prompts` 内自动升级未修改的官方模板）
- Test: `scripts/tests/test_single_pass_prompts.py`

**Interfaces:**
- Consumes: 无
- Produces: `assets/prompts/crop_plan.md` 使用占位符 `{{kind}}`、`{{image}}`；`visual_check.md` 为原比例单图自检专用；`prompts.ensure_prompts(root, source)` 行为：官方模板不存在则复制；本地存在且基线 hash 等于本地内容（说明未改过）且官方已变化时用官方覆盖并更新基线；本地内容与旧基线不同则保留不动。

- [ ] **Step 1: Write the failing tests**

```python
# scripts/tests/test_single_pass_prompts.py
from pathlib import Path
from pipeline import prompts

ROOT = Path(__file__).resolve().parents[2]

def test_visual_check_has_severe_structure_rules_and_no_old_pairs():
    text = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    assert "严重结构错误" in text
    assert "一只袖子变成两只" in text
    for word in ("衣袖", "袖口", "领口", "下摆", "口袋", "拉链", "纽扣",
                 "第二个主体", "重影", "拼接", "passed:false"):
        assert word in text
    assert "3:4" not in text and "原图比例" not in text and "同款 1:1 成品" not in text

def test_crop_plan_prompt_requires_normalized_json_without_outpaint():
    text = (ROOT / "assets/prompts/crop_plan.md").read_text(encoding="utf-8")
    for word in ("{{kind}}", "{{image}}", "crop_1x1", "crop_3x4",
                 "只输出一个 JSON", "不扩画幅", "0", "1"):
        assert word in text
    assert "[x, y, w, h]" in text

def test_ensure_prompts_upgrades_unmodified_official_template_but_keeps_edits(tmp_path):
    old = tmp_path / "old"; old.mkdir()
    (old / "visual_check.md").write_text("旧规则\n", encoding="utf-8")
    root = tmp_path / "work" / "prompts"
    prompts.ensure_prompts(root, old)
    assert (root / "visual_check.md").read_text(encoding="utf-8") == "旧规则\n"

    new = tmp_path / "new"; new.mkdir()
    (new / "visual_check.md").write_text("新规则\n", encoding="utf-8")
    prompts.ensure_prompts(root, new)
    assert (root / "visual_check.md").read_text(encoding="utf-8") == "新规则\n"

    (root / "visual_check.md").write_text("客户自定义\n", encoding="utf-8")
    newer = tmp_path / "newer"; newer.mkdir()
    (newer / "visual_check.md").write_text("再新版\n", encoding="utf-8")
    prompts.ensure_prompts(root, newer)
    assert (root / "visual_check.md").read_text(encoding="utf-8") == "客户自定义\n"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_single_pass_prompts.py -q`
Expected: FAIL（`crop_plan.md` 不存在、旧提示词缺少条款、`ensure_prompts` 不升级）

- [ ] **Step 3: Rewrite prompts and template upgrade**

`visual_check.md`：只保留原图与成品两图对比（多色主图额外给「版型基准成品」）；删除所有 3:4、1:1 成品对照、留白说明、原图比例文件名后缀条款。置顶新增「严重结构错误（最高优先级，命中任意一条直接 `passed:false`）」：单件商品只能有一件衣物/与参考图相同的袖子数量；逐项核对衣袖、袖口、领口、下摆、口袋、拉链、纽扣数量与位置；出现多出的衣袖、复制/镜像部件、第二个主体、重影、拼接直接判失败并写明位置；要求模型先逐项核对部件数量再给结论。保留材质保真、部件数量与结构、缝线细节、版型比例、背景、画面完整、细节图画面充实、多色主图一致性、品牌避让例外，以及 JSON 输出格式（`file` 为原图文件名，不再带后缀）。

`crop_plan.md`：说明输入 `{{image}}` 为长边约 1280 的原比例生成图，类型 `{{kind}}` 为主图/细节图/水洗标；要求只输出一个 JSON 对象，`[x, y, w, h]` 为左上角归一化坐标与宽高（0–1）；`crop_1x1` 必填，主图/细节图还须给 `crop_3x4`，水洗标只给 `crop_1x1`；规则：主体清晰完整、不截断袖口/领口/下摆/纽扣/标签，主体居中饱满、构图美观高级，背景细节图保留适当背景，不得扩画幅、补画或超出原图。

`prompts.py` 的 `ensure_prompts`：在复制缺失模板前，读取 meta 中该模板基线；若本地文件存在、基线非空、`_sha(本地文本) == baseline_hash` 且本地文本 != 官方文本，则用官方文本覆盖本地并更新基线；其余情况保持现有逻辑（缺失复制、已修改保留）。

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_single_pass_prompts.py tests/test_prompt_templates.py tests/test_prompts.py -q`
Expected: PASS

---

### Task 2: 裁切规划解析与精确比例校正模块

**Files:**
- Create: `scripts/pipeline/crop_plan.py`
- Test: `scripts/tests/test_crop_plan.py`

**Interfaces:**
- Consumes: 无
- Produces:
  - `CropBox(x, y, w, h)`（`frozen dataclass`，归一化 float）；`CropBox.pixel_box(width:int, height:int) -> tuple[int,int,int,int]`
  - `CROP_1X1 = "crop_1x1"`、`CROP_3X4 = "crop_3x4"`、`RATIO_1X1 = 1.0`、`RATIO_3X4 = 0.75`、`MIN_AREA = 0.10`、`EDGE_TOLERANCE = 0.01`
  - `CropPlanError(ValueError)`
  - `normalize_box(box: Sequence[float], ratio: float, *, aspect: float = 1.0) -> CropBox`（`aspect = 原图宽/高`，按像素比例外扩）
  - `parse_plan(raw: str, *, need_3x4: bool = True, aspect: float = 1.0) -> dict[str, CropBox]`（返回已归一化、像素比例精确等于目标比例的框；水洗标仅 `crop_1x1`）
  - `crop_raw(img: Image.Image, box: CropBox) -> Image.Image`（按像素框直接裁切）
  - `fit_size(img: Image.Image, size: tuple[int, int], *, upscale_fn: Callable[[Image.Image, int], Image.Image] | None = None) -> Image.Image`：仅当 `img.width < size[0] or img.height < size[1]` 时调用 `upscale_fn(img, max(size))`（默认 `pipeline.upscale.upscale`，ESPCN，不足时内部 Lanczos 补足），再 LANCZOS 调整到精确 `size`；裁切块已够大时绝不调用超分，直接 LANCZOS 缩小
  - `crop_to(img: Image.Image, box: CropBox, size: tuple[int, int], *, upscale_fn=None) -> Image.Image`（`fit_size(crop_raw(img, box), size, upscale_fn=upscale_fn)`）
  - `build_prompt(template: str, kind: str, image_rel: str) -> str`（替换 `{{kind}}`、`{{image}}`）

- [ ] **Step 1: Write the failing tests**

```python
# scripts/tests/test_crop_plan.py
import pytest
from PIL import Image
from pipeline import crop_plan as cp

RAW = '{"crop_1x1":[0.2,0.2,0.5,0.2],"crop_3x4":[0.2,0.2,0.5,0.5]}'

def test_parse_plan_returns_exact_ratio_boxes_expanding_only():
    boxes = cp.parse_plan(RAW)
    sq, tall = boxes["crop_1x1"], boxes["crop_3x4"]
    assert (sq.x, sq.y, sq.w, sq.h) == pytest.approx((0.2, 0.05, 0.5, 0.5))
    assert tall.w == pytest.approx(tall.h * 0.75)
    assert tall.y == pytest.approx(0.0)
    assert tall.h == pytest.approx(0.5 / 0.75)

def test_parse_plan_scales_overflow_then_clamps_center():
    boxes = cp.parse_plan(
        '{"crop_1x1":[0.05,0.1,0.9,0.6],"crop_3x4":[0.05,0.1,0.9,0.6]}')
    tall = boxes["crop_3x4"]
    assert tall.h == pytest.approx(1.0)
    assert tall.w == pytest.approx(0.75)
    assert tall.y == pytest.approx(0.0)
    assert tall.x == pytest.approx(0.125)

@pytest.mark.parametrize("raw", [
    '不是JSON', '{}', '{"crop_1x1":[0.5,0.5,0.6,0.6],"crop_3x4":[0,0,0.5,0.5]}',
    '{"crop_1x1":[0,0,0.2,0.2],"crop_3x4":[0,0,0.5,0.5]}',
    '{"crop_1x1":[0,0,0.5,0.5],"crop_3x4":[0,0,0.5,0.5],"x":true}',
    '{"crop_1x1":[0,0,0.5,0.5]}',
])
def test_parse_plan_rejects_invalid(raw):
    with pytest.raises(cp.CropPlanError):
        cp.parse_plan(raw)

def test_parse_plan_clamps_one_percent_edge_tolerance_and_wash_only_1x1():
    boxes = cp.parse_plan('{"crop_1x1":[-0.005,0,0.5,0.5]}', need_3x4=False)
    assert boxes["crop_1x1"].x == 0.0
    assert "crop_3x4" not in boxes

def test_normalize_box_uses_image_aspect_ratio_for_pixel_ratio():
    # 800×600（aspect=4/3）原图里取 1:1 像素框：归一化 h 必须是 w*aspect
    box = cp.normalize_box([0.25, 0.25, 0.25, 0.25], 1.0, aspect=4 / 3)
    assert box.w == pytest.approx(0.25)
    assert box.h == pytest.approx(0.25 * 4 / 3)
    boxes = cp.parse_plan('{"crop_1x1":[0.1,0.1,0.5,0.5],"crop_3x4":[0.1,0.1,0.5,0.5]}',
                          aspect=4 / 3)
    for ratio, key in ((1.0, "crop_1x1"), (0.75, "crop_3x4")):
        b = boxes[key]
        assert (b.w / b.h) * (4 / 3) == pytest.approx(ratio)

def test_crop_to_returns_target_size_and_uses_pixel_box():
    img = Image.new("RGB", (400, 300), "red")
    out = cp.crop_to(img, cp.CropBox(0.25, 0.25, 0.5, 0.5 / 1.0), (100, 100))
    assert out.size == (100, 100)

def test_crop_to_downscales_large_crop_without_calling_upscaler():
    img = Image.new("RGB", (3000, 3000), "red")
    calls = []
    def fake_up(crop, long_edge):
        calls.append((crop.size, long_edge))
        return crop
    out = cp.crop_to(img, cp.CropBox(0.25, 0.25, 0.5, 0.5), (1200, 1200),
                     upscale_fn=fake_up)
    assert out.size == (1200, 1200)
    assert calls == []

def test_crop_to_upscales_only_the_crop_block_when_smaller_than_target():
    img = Image.new("RGB", (800, 800), "red")
    calls = []
    def fake_up(crop, long_edge):
        calls.append((crop.size, long_edge))
        return crop.resize((long_edge, long_edge), Image.Resampling.LANCZOS)
    out = cp.crop_to(img, cp.CropBox(0, 0, 0.25, 0.25), (1200, 1200),
                     upscale_fn=fake_up)
    assert out.size == (1200, 1200)
    assert calls == [((200, 200), 1200)]

def test_build_prompt_replaces_placeholders():
    text = cp.build_prompt("{{kind}}|{{image}}|crop_1x1", "主图", "in/a.jpg")
    assert text == "主图|in/a.jpg|crop_1x1"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_crop_plan.py -q`
Expected: FAIL（模块不存在）

- [ ] **Step 3: Implement `crop_plan.py`**

解析：去掉 Markdown 围栏，用 `json.JSONDecoder.raw_decode` 从第一个 `{` 起找合法对象；取对象中 `crop_1x1`，`need_3x4=True` 时还取 `crop_3x4`。每框须为长度 4 的数值序列（拒绝 `bool`、非有限数）：`x < -0.01` 或 `y < -0.01` 或 `x+w > 1.01` 或 `y+h > 1.01` 或 `w <= 0` 或 `h <= 0` 即 `CropPlanError`；把边界夹回 `[0,1]`；夹回后 `w*h < 0.10` 即 `CropPlanError`。缺少必需键、输出非对象均为 `CropPlanError`。

`normalize_box`：`cx=x+w/2, cy=y+h/2`；按**像素比例**外扩：`aspect` 为原图宽/高，当前像素比例 `(w/h)*aspect`；若 `(w/h)*aspect >= ratio` 则 `w1=w, h1=w*aspect/ratio`，否则 `h1=h, w1=ratio*h/aspect`；若 `w1 > 1 or h1 > 1`，`k=min(1/w1,1/h1)`，`w2=w1*k, h2=h1*k`，否则 `w2=w1,h2=h1`；`x2=clamp(cx-w2/2, 0, 1-w2)`，`y2=clamp(cy-h2/2, 0, 1-h2)`。只扩不缩模型原框，溢出先等比缩小再平移夹回，不二次缩放。`parse_plan` 把 `aspect` 透传给 `normalize_box`。

`pixel_box`：`left=round(x*width)`、`top=round(y*height)`、`right=max(left+1, round((x+w)*width))`、`bottom=max(top+1, round((y+h)*height))`，并夹到图像边界。`crop_raw` 用 `img.crop(pixel_box)`。`fit_size`：`if img.width < size[0] or img.height < size[1]: img = (upscale_fn or upscale.upscale)(img, max(size))`；`if img.size != size: img = img.resize(size, Image.Resampling.LANCZOS)`；返回 `img`。模块顶部 `from pipeline import upscale`。`crop_to` 先 `crop_raw` 再 `fit_size`。

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_crop_plan.py -q`
Expected: PASS

---

### Task 3: 原比例图程序验收与派生格式校验

**Files:**
- Modify: `scripts/pipeline/verify.py`
- Test: `scripts/tests/test_verify_original.py`

**Interfaces:**
- Consumes: 现有 `verify._verdict`、`_iou_result`、`_parts_result`、`_texture_result`、`_delta_e_result`、`_detail_metric_results`、`verify_uncropped`、`verify_static`
- Produces:
  - `verify_static(path: Path, min_side: int = 800, *, square: bool = True) -> Verdict`（默认行为不变；`square=False` 时只查可打开且 `min(width,height) >= min_side`）
  - `verify_main_original(product: Path, original: Path, rules: dict, category: str) -> Verdict`：可读性去掉固定像素/PNG 要求，指标含 `subject`（成品主体掩膜非空且 `_reliable_mask` 可信）、`background`（四角中位色接近纯白：亮度中位 ≥245 且三通道极差 ≤10）、`iou`、`parts`、`texture`、`delta_e`（指标名沿用 `color` 或 `delta_e` 由实现固定为 `delta_e`）
  - `verify_detail_original(product: Path, original: Path, rules: dict) -> Verdict`：只跑 `_detail_metric_results`（曝光、高光、四角、色偏、ΔE、纹理、部件计数），不查固定尺寸/比例
  - `verify_format(path: Path, size: tuple[int, int], suffixes: tuple[str, ...], *, alpha: bool = False) -> Verdict`：可读、后缀在允许集合、尺寸等于 `size`；`alpha=True` 时要求 `"A" in img.getbands()`

- [ ] **Step 1: Write the failing tests**

```python
# scripts/tests/test_verify_original.py
from PIL import Image, ImageDraw
from pipeline import verify

def _scene(path, bg, shape=(30, 40, 220), size=(800, 600), box=(200, 150, 500, 450)):
    img = Image.new("RGB", size, bg)
    ImageDraw.Draw(img).rectangle(box, fill=shape)
    img.save(path)
    return path

def test_verify_static_non_square_wash_original_allowed(tmp_path):
    p = tmp_path / "wash.jpg"
    Image.new("RGB", (800, 600), (240, 240, 240)).save(p)
    assert verify.verify_static(p).passed is False      # 默认仍是方形检查
    assert verify.verify_static(p, square=False).passed is True

def test_verify_main_original_metrics_and_white_background(tmp_path):
    orig = _scene(tmp_path / "orig.jpg", (255, 255, 255))
    good = _scene(tmp_path / "good.jpg", (255, 255, 255))
    bad = _scene(tmp_path / "bad.jpg", (120, 120, 120))
    rules = {}  # 传空规则：缺阈值项按 skipped 处理，不影响主体/背景检查
    v = verify.verify_main_original(good, orig, rules, "shirt")
    assert {"subject", "background", "parts", "texture", "delta_e", "iou"} <= {m.name for m in v.results}
    assert verify.verify_main_original(bad, orig, rules, "shirt").passed is False

def test_verify_detail_original_has_no_size_gate(tmp_path):
    orig = _scene(tmp_path / "orig.jpg", (239, 239, 239))
    prod = _scene(tmp_path / "prod.jpg", (239, 239, 239), size=(600, 800))
    v = verify.verify_detail_original(prod, orig, {})
    names = {m.name for m in v.results}
    assert {"exposure", "highlight", "corner", "ab", "delta_e", "texture", "parts"} <= names
    assert "size" not in names

def test_verify_format_checks_size_suffix_and_alpha(tmp_path):
    png = tmp_path / "主图.png"
    Image.new("RGBA", (1200, 1200), (0, 0, 0, 0)).save(png)
    assert verify.verify_format(png, (1200, 1200), (".png",), alpha=True).passed is True
    jpg = tmp_path / "x.jpg"
    Image.new("RGB", (1199, 1200), "white").save(jpg)
    assert verify.verify_format(jpg, (1200, 1200), (".jpg",)).passed is False
    rgb_png = tmp_path / "rgb.png"
    Image.new("RGB", (1200, 1200), "white").save(rgb_png)
    assert verify.verify_format(rgb_png, (1200, 1200), (".png",), alpha=True).passed is False
```

（`verify_main_original` 的 `rules` 传入现有验证规则时 `_ADVISORY` 语义不变；`background` 为非顾问阻断项，`subject` 为空直接失败。）

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_verify_original.py -q`
Expected: FAIL（函数不存在 / `verify_static` 不支持 `square`）

- [ ] **Step 3: Implement in `verify.py`**

新增 `_white_background_result(img)`：缩到 800 后取四角各 8% 区域，逐通道中位色；`min(channel_median) >= 245` 且 `max(median)-min(median) <= 10` 判通过，指标名 `"background"`，详情写四角中位色。`verify_main_original`：读图失败返回 `Verdict(False, [MetricResult("size", None, False, str(exc))], ["size"], [])`；否则 `product_mask = segment.segment_subject(product_img)`、`original_mask = segment.segment_subject(original_img)`；`subject` 通过条件 `product_mask.any() and _reliable_mask(product_img, product_mask)`；结果列表为 `subject`、`background`、`_iou_result`、`_parts_result`、`_texture_result`、`_delta_e_result`，交给 `_verdict`。`verify_detail_original`：读图失败同上；否则 `_verdict(_detail_metric_results(product_img, original_img, rules))`。`verify_format`：读图异常/后缀不符/尺寸不符/要求 alpha 却无 A 均输出 `MetricResult("size", None, False, detail)`，否则 `True`，用 `_verdict([result])`。`verify_static` 增加 `square` 关键字参数，`ok = min(width,height) >= min_side and (not square or width == height)`；现有调用保持默认。

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_verify_original.py tests/test_verify_color.py tests/test_verify_exposure.py -q`
Expected: PASS

---

### Task 4: 视觉自检辅助改为单图原比例与严格解析

**Files:**
- Modify: `scripts/pipeline/visual_verify.py`
- Test: `scripts/tests/test_visual_verify.py`（重写为仅覆盖辅助函数，旧 `deps.visual_verify_fn` 测试删除，由 Task 6/8 新测试替代）

**Interfaces:**
- Consumes: `assets/prompts/visual_check.md`、`imaging`
- Produces:
  - `build_prompt(template: str, category: str, pairs: list[dict]) -> str`：只支持 `kind` 为 `"主图"`/`"细节图"`；`reference` 字段仅用于多色主图的「版型基准成品」并追加多色一致性说明；`brand_avoid` 追加品牌避让说明
  - `parse_results(raw: str, expected_files: list[str]) -> dict[str, list[str]] | None`：找不到含 `results` 数组的 JSON 对象、缺少任一 `expected_files` 对应结果、`passed` 不是布尔值均返回 `None`；全部通过返回 `{}`；未通过返回 `{文件名: [问题...]}`（空 issues 补默认文案）
  - `prepare_pair(original, generated, dest_dir, index, edge=1280, reference=None) -> tuple[str, str, str | None]`：保持现有实现（原图、可选参考、成品缩到长边 `edge` 的 JPEG，返回相对路径）

- [ ] **Step 1: Write the failing tests**

```python
# scripts/tests/test_visual_verify.py
import json
from pathlib import Path
from PIL import Image
from pipeline import visual_verify

ROOT = Path(__file__).resolve().parents[2]

def test_parse_results_strict_none_for_unparseable_or_missing_file():
    passed = json.dumps({"results": [{"file": "a.jpg", "passed": True, "issues": []}]})
    assert visual_verify.parse_results(passed, ["a.jpg"]) == {}
    assert visual_verify.parse_results("不是JSON", ["a.jpg"]) is None
    assert visual_verify.parse_results('{"results": []}', ["a.jpg"]) is None
    assert visual_verify.parse_results(
        json.dumps({"results": [{"file": "a.jpg", "passed": "yes"}]}), ["a.jpg"]) is None

def test_parse_results_returns_failures():
    raw = "```json\n" + json.dumps({"results": [
        {"file": "a.jpg", "passed": False, "issues": ["一只袖子变成两只"]}]}) + "\n```"
    assert visual_verify.parse_results(raw, ["a.jpg"]) == {"a.jpg": ["一只袖子变成两只"]}

def test_build_prompt_original_only_and_marks_multicolor_baseline():
    template = (ROOT / "assets/prompts/visual_check.md").read_text(encoding="utf-8")
    prompt = visual_verify.build_prompt(template, "top", [{
        "file": "蓝.jpg", "kind": "主图", "original": "in/01_orig.jpg",
        "generated": "in/01_gen.jpg", "reference": "in/01_ref.jpg"}])
    assert "版型基准成品" in prompt and "版型基准成品：in/01_ref.jpg" in prompt
    assert "多色版型一致性" in prompt
    assert "3:4" not in prompt

def test_prepare_pair_writes_three_images_when_reference_given(tmp_path):
    orig, gen, ref = tmp_path / "o.jpg", tmp_path / "g.jpg", tmp_path / "r.jpg"
    for p in (orig, gen, ref):
        Image.new("RGB", (2000, 1500), "white").save(p)
    rels = visual_verify.prepare_pair(orig, gen, tmp_path / "work",
                                      1, reference=ref)
    assert rels == ("in/01_orig.jpg", "in/01_gen.jpg", "in/01_ref.jpg")
    with Image.open(tmp_path / "work" / rels[1]) as img:
        assert max(img.size) == 1280
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_visual_verify.py -q`
Expected: FAIL（`parse_results` 返回 `{}` 而不是 `None`、旧 prompt 仍含 3:4 等）

- [ ] **Step 3: Implement in `visual_verify.py`**

`build_prompt`：删除 `elif item["kind"] == "原图比例"` 分支与 1:1 成品标签；主图有 `reference` 用「版型基准成品」并追加 `｜多色版型一致性：是（...）`；`brand_avoid` 文案保持现有。 `parse_results`：沿用 JSON 提取；对每个 `expected` 文件名都必须找到一条结果且 `passed` 为 `bool`；`passed is True` 跳过；`passed is False` 收集 issues；结构不完整返回 `None`。 `prepare_pair` 保持现有实现；只删除 `SUFFIX_3X4`/`SUFFIX_UNCROPPED` 用于旧对比项的逻辑（常量如 `orchestrator._issue_base_name` 仍需兼容历史失败文本可临时保留，Task 10 清理）。

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_visual_verify.py tests/test_single_pass_prompts.py -q`
Expected: PASS

---

### Task 5: 精简 Seedream 为原比例单图生成并区分错误类型

**Files:**
- Modify: `scripts/pipeline/seedream.py`
- Modify: `scripts/pipeline/doubao.py`（移入 `DoubaoOccupied`）
- Modify: `scripts/pipeline/deps.py`（改为从 `doubao` 重导出 `DoubaoOccupied`，删除类定义）
- Test: `scripts/tests/test_seedream_prompt.py`、`scripts/tests/test_seedream_product.py`（重写旧双画幅/参考图测试）；新增 `scripts/tests/test_seedream_errors.py`

**Interfaces:**
- Consumes: `doubao.DailyLimitReached`、`RunResult`
- Produces:
  - `pipeline.doubao.DoubaoOccupied(RuntimeError)`；`pipeline.deps.DoubaoOccupied` 保持同名重导出
  - `seedream.SeedreamError(RuntimeError)`：构造 `SeedreamError(code: str)`，`str(exc) == f"Seedream 失败（{code}）"`，属性 `.code`
  - `seedream.build_prompt(template: str, *, part: str, kind: str, has_background: bool, iron: bool, color: str = "", detail_bg: str = DEFAULT_DETAIL_BG, brand_avoid: str = "", base_color: str = "", shape_ref: bool = False) -> str`：始终生成原比例单图提示词
  - `seedream.generate(original: Path, work_dir: Path, prompt: str, cfg: DoubaoConfig, run_fn: RunFn, tag: str, max_edge: int = 4000, shape_reference: Path | None = None) -> Path`
  - 异常映射：`_run_seedream` 中 `result.error == "daily_limit"` 抛 `DailyLimitReached`；其他 `not result.ok` 抛 `SeedreamError(result.error or "unknown")`；成功但候选为空/无法挑选时让 `_pick_product` 抛出（由单图链路记为一次生成失败）

- [ ] **Step 1: Write the failing tests**

```python
# scripts/tests/test_seedream_errors.py
import pytest
from pipeline import seedream
from pipeline.doubao import DailyLimitReached, RunResult

def test_run_seedream_maps_errors(tmp_path, monkeypatch):
    def run_fn(work, prompt, cfg):
        return RunResult(False, [], "crashed", 0.1, 1)
    with pytest.raises(seedream.SeedreamError) as err:
        seedream._run_seedream(tmp_path / "a.jpg", tmp_path / "w", "p", object(),
                               run_fn, "t")
    assert err.value.code == "crashed"

    def limit_fn(work, prompt, cfg):
        return RunResult(False, [], "daily_limit", 0.1, 0)
    with pytest.raises(DailyLimitReached):
        seedream._run_seedream(tmp_path / "a.jpg", tmp_path / "w", "p", object(),
                               limit_fn, "t")

def test_generate_puts_shape_reference_as_banshing_reference(tmp_path, monkeypatch):
    from PIL import Image
    orig = tmp_path / "o.jpg"; Image.new("RGB", (80, 60), "red").save(orig)
    shape = tmp_path / "shape.png"; Image.new("RGB", (80, 60), "blue").save(shape)
    seen = {}
    def run_fn(work, prompt, cfg):
        seen["files"] = sorted(p.name for p in (work / "in").iterdir())
        out = work / "out" / "成品.jpg"; out.parent.mkdir(exist_ok=True)
        Image.new("RGB", (80, 60), "green").save(out)
        return RunResult(True, [out], None, 0.1, 1)
    out = seedream.generate(orig, tmp_path / "w", "p", object(), run_fn, "t",
                            shape_reference=shape)
    assert out.is_file()
    assert seen["files"] == ["参考图.jpg", "版型参考.jpg"]
```

`test_seedream_prompt.py`：`_build` 改为 `build_prompt(template, part=..., kind=..., has_background=..., iron=...)`（无 `uncropped` 参数）；断言所有 prompt 无 `{{`、含 `最高像素输出`、`不裁切、不扩画幅`、`禁止调用任何工具`、`只输出 1 张成品`；不含 `1:1 方形与 3:4 竖版`、`in/成品参考.jpg`；`kind="wash"` 文案含 `水洗标` 且不泄漏到主图/细节图；`brand_avoid="prompt"` 含 `品牌标志避让`；`shape_ref=True` 含 `in/版型参考.jpg`。`test_seedream_product.py` 删除 `generate_detail_pair` 用例，保留/改写“输出命名为 参考图_1x1.jpg 时仍选为成品”用例（用 `generate`）。

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_seedream_errors.py tests/test_seedream_prompt.py tests/test_seedream_product.py -q`
Expected: FAIL（`SeedreamError` 不存在、`build_prompt` 仍要求 `uncropped`、`generate` 不认 `shape_reference` 或仍带 `rotate`）

- [ ] **Step 3: Implement simplification**

`seedream.py`：保留原比例常量 `_UNCROPPED_*`、`_WASH_*` 中仍被原比例分支使用的 `_UNCROPPED_WASH_PREAMBLE`、`_BRAND_AVOID_UNCROPPED`、`_MAIN_GUIDANCE`、`_STITCH_ZIPPER_RULES`、`_detail_bg_text`/`background_text`/`_wash_template`/`_without_wash`/`_section`；删除非原比例常量与分支（`_CANVAS`、`_OUTPUT_MODE`、`_CANVAS_RULE`、`_COMPOSITION`、`_BRAND_AVOID_CROP`、`_BRAND_AVOID_PROMPT`、`_MULTI_COLOR_MAIN`、`_UNCROPPED_REFERENCE`、`_UNCROPPED_BRAND_REFERENCE_NOTE`、`_UNCROPPED_WASH_REFERENCE`、`_WASH_PREAMBLE`、`_WASH_EXECUTION_NOTES` 等）。`build_prompt` 始终走原比例分支：`preamble=_UNCROPPED_PREAMBLE`、`output_mode=_UNCROPPED_OUTPUT_MODE`、`canvas=_UNCROPPED_CANVAS[kind]`、`canvas_rule=_UNCROPPED_CANVAS_RULE`、`composition=_UNCROPPED_COMPOSITION[kind]`、`execution_notes=_UNCROPPED_EXECUTION_NOTES`；水洗标用 `_UNCROPPED_WASH_PREAMBLE`；细节图保真文案只保留原比例分支（不旋转、不裁切、不扩画幅），`brand_avoid` 为真时把“拉链、纽扣等”改为“拉链等”；末尾追加块：`_BRAND_AVOID_UNCROPPED if brand_avoid else _UNCROPPED_OVERRIDE`，`shape_ref and kind == "main"` 追加 `_UNCROPPED_MULTI_COLOR_MAIN.format(base_color=base_color or "主推色")`；删除正文里 `in/成品参考.jpg` 相关句子。删除 `generate_detail_pair`、`_classify_products`、`_largest`、`_ratio_of`、`_ratio_bucket`、`_RATIO_TOLERANCE`、`_rotate_reference` 及 `_save_reference` 的 `rotate` 参数；`_run_seedream` 删除 `rotate`/`extra_refs` 之外不需要的参考图分支：只接受 `shape_reference`，`generate` 内部 `extra = [("版型参考.jpg", Path(shape_reference))] if shape_reference is not None else None`。`_pick_product` 与 `_is_reference` 保留。`doubao.py` 定义 `DoubaoOccupied`（docstring 同原 deps 版本），`deps.py` 删除类定义并 import 重导出。

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_seedream_errors.py tests/test_seedream_prompt.py tests/test_seedream_product.py tests/test_doubao_retry.py -q`
Expected: PASS

---

### Task 6: `single_pass.py` 单图全流程（生图→自检→裁切规划→按框裁切/按需超分→失败记录）

**Files:**
- Create: `scripts/pipeline/single_pass.py`
- Modify: `scripts/pipeline/refine.py`（仅给 `RefineResult` 追加字段 `verdicts: list = field(default_factory=list)`、`notes: list[str] = field(default_factory=list)`）
- Test: `scripts/tests/test_single_pass_job.py`

**Interfaces:**
- Consumes: Task 2 `crop_plan.crop_to/crop_raw/fit_size/parse_plan/build_prompt`、Task 3 `verify.verify_main_original/verify_detail_original/verify_static(square=False)/verify_format/verify_uncropped`、Task 4 `visual_verify.prepare_pair/build_prompt/parse_results`、Task 5 `seedream.build_prompt`/`SeedreamError`、`doubao.DailyLimitReached/DoubaoOccupied/is_quota_exhausted`、`refine._anchor_color/_tone_rule/_groups/_wash_names/variant_label/_wash_jpg/RefineResult/RefinedAsset`、`upscale.upscale`、`softkey.to_rgba`、`imaging.pad_detail_image`、`prompts.read/seedream_template`
- Produces:
  - 常量：`MAX_REVISIONS = 3`、`MAX_GENERATIONS = 4`、`TARGET_LONG_EDGE = 4096`、`MARKER = ".single_pass_v1"`、`FAILURES_FILE = "failures.json"`、`MAIN_3X4_DIR = "main3x4"`
  - 类型：`GenerateFn = Callable[..., Path]`、`VisionFn = Callable[[str, list[Path], Path], tuple[int, str]]`
  - `generate(original_root: Path, selection: Selection, vdir: Path, work_dir: Path, cfg: DoubaoConfig, rules: dict, *, generate_fn: GenerateFn, vision_fn: VisionFn, feedback: str = "", only: list[str] | None = None, variants: tuple[str, ...] = ("iron",), prompts_root: Path | None = None, progress: Callable[[int, int, str], None] | None = None, reuse: bool = False, detail_bg: str = "#EFEFEF", detail_padding: tuple[int, int] = (10, 10), brand_avoid: dict[str, BrandHit] | None = None, verify_rules: dict | None = None) -> RefineResult`
  - 失败记录 dict：`{"file": 原图名, "variant": 变体, "key": 审阅键, "stage": "generate"|"crop", "reason": 文本, "attempts": 整数}`；`key` 规则：主图 `"main"` 或 `"main:<颜色>"`，细节图 `"detail:<序号>"`，水洗标 `"wash:<序号>"`
  - 产物布局：`vdir/uncropped/<原文件名>`（原后缀，长边≥4096）、`vdir/refined/主图-<label>.png` 或 `主图-<颜色>-<label>.png`、`vdir/refined/main3x4/<同 stem>.png`、`vdir/refined/细节图-<序号>-<label>.jpg`、`vdir/detail3x4/细节图-<序号>-<label>.jpg`、`vdir/refined/水洗标-<序号>-<label>.jpg`；`vdir/failures.json` 与 `vdir/.single_pass_v1`

- [ ] **Step 1: Write the failing tests**

```python
# scripts/tests/test_single_pass_job.py
import json
import re
from pathlib import Path
from PIL import Image, ImageDraw
from pipeline import single_pass
from pipeline.config import DoubaoConfig
from pipeline.select import Selection

CROP = '{"crop_1x1":[0.1,0.1,0.8,0.8],"crop_3x4":[0.1,0.1,0.8,0.8]}'

def _cfg():
    return DoubaoConfig(cli="doubao.cmd", timeout_seconds=60, occupied_retries=0,
                        occupied_retry_delay=0, kill_gui=False, kill_image="",
                        work_max_edge=2000, daily_task_limit=10)

def _image(path, bg=(255, 255, 255), size=(800, 600)):
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, bg)
    ImageDraw.Draw(img).rectangle((200, 150, 600, 450), fill=(30, 60, 200))
    img.save(path)
    return path

def _run(tmp_path, prod, **kw):
    orig_root = tmp_path / "src"; prod(orig_root)
    name = kw.pop("name")
    sel = Selection(main=name if kw.pop("main", False) else "",
                    details=[name] if kw.pop("detail", False) else [],
                    purposes={name: "wash_label"} if kw.pop("wash", False) else {},
                    category="top", material="cotton", has_background={name: True})
    calls = {"gen": 0, "vision": [], "shape": []}
    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        calls["gen"] += 1
        calls["shape"].append(shape_reference)
        return kw.get("output") or original
    def vision_fn(prompt, images, work_dir):
        kind = "crop" if "crop_1x1" in prompt else "check"
        calls["vision"].append((kind, prompt))
        if kind == "crop":
            n = sum(1 for k, _ in calls["vision"] if k == "crop")
            return kw["crop_fn"](n) if "crop_fn" in kw else (0, CROP)
        n = sum(1 for k, _ in calls["vision"] if k == "check")
        return kw["check_fn"](prompt, n) if "check_fn" in kw else (0, json.dumps(
            {"results": [{"file": name, "passed": True, "issues": []}]}))
    vdir = tmp_path / "vdir"
    work = tmp_path / "work"
    result = single_pass.generate(
        orig_root, sel, vdir, work, _cfg(), {}, generate_fn=generate_fn,
        vision_fn=vision_fn, variants=("iron",), progress=None, reuse=False,
        verify_rules={"visual_check": True})
    return result, calls, vdir

def test_main_full_path_outputs_and_call_counts(tmp_path):
    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                               name="m.jpg", main=True)
    assert calls["gen"] == 1
    assert [k for k, _ in calls["vision"]] == ["check", "crop"]
    assert result.failures == []
    with Image.open(vdir / "uncropped/m.jpg") as img:
        assert max(img.size) >= 4096
    with Image.open(vdir / "refined/主图-成品图.png") as img:
        assert img.size == (1200, 1200) and "A" in img.getbands()
        assert img.getpixel((0, 0))[3] == 0
    with Image.open(vdir / "refined/main3x4/主图-成品图.png") as img:
        assert img.size == (900, 1200) and "A" in img.getbands()
    assert (vdir / single_pass.MARKER).is_file()
    assert json.loads((vdir / "failures.json").read_text(encoding="utf-8")) == []

def test_main_3x4_is_cropped_directly_from_original_ratio_not_from_1x1(tmp_path):
    def make(r):
        p = r / "m.jpg"; p.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGB", (800, 600), "white")
        ImageDraw.Draw(img).rectangle((0, 0, 199, 599), fill=(255, 0, 0))
        ImageDraw.Draw(img).rectangle((600, 0, 799, 599), fill=(0, 0, 255))
        img.save(p)
    result, _, vdir = _run(
        tmp_path, make, name="m.jpg", main=True,
        crop_fn=lambda n: (0, '{"crop_1x1":[0,0,0.25,0.3333],"crop_3x4":[0.75,0,0.25,0.3333]}'))
    with Image.open(vdir / "refined/main3x4/主图-成品图.png") as tall:
        r, g, b, a = tall.convert("RGBA").getpixel((450, 600))
        assert b > 150 and r < 100 and a > 0

def test_upscale_runs_once_for_uncropped_and_only_on_small_crop_blocks(
        tmp_path, monkeypatch):
    from pipeline import single_pass as sp_mod
    calls = []
    def fake_up(img, min_long_edge):
        calls.append(img.size)
        if max(img.size) >= min_long_edge:
            return img
        scale = min_long_edge / max(img.size)
        return img.resize((max(1, round(img.width * scale)),
                           max(1, round(img.height * scale))),
                          Image.Resampling.LANCZOS)
    monkeypatch.setattr(sp_mod.upscale, "upscale", fake_up)
    # 3000×3000 原比例成品，裁切区域 2100×2100 已大于目标尺寸：只有 uncropped 调用超分
    _run(tmp_path / "big", lambda r: _image(r / "m.jpg", size=(3000, 3000)),
         name="m.jpg", main=True,
         crop_fn=lambda n: (0, '{"crop_1x1":[0.1,0.1,0.7,0.7],"crop_3x4":[0.1,0.1,0.7,0.7]}'))
    assert calls == [(3000, 3000)]
    calls.clear()
    # 800×600 原比例成品，裁切区域 640×480 小于目标：uncropped + 1:1 裁切块 + 3:4 裁切块各一次
    _run(tmp_path / "small", lambda r: _image(r / "m.jpg"),
         name="m.jpg", main=True,
         crop_fn=lambda n: (0, '{"crop_1x1":[0.1,0.1,0.8,0.8],"crop_3x4":[0.1,0.1,0.8,0.8]}'))
    assert calls.count((640, 480)) == 2
    assert (800, 600) in calls and len(calls) == 3

def test_uncropped_verify_failure_records_crop_stage_without_assets(
        tmp_path, monkeypatch):
    from pipeline import single_pass as sp_mod
    monkeypatch.setattr(sp_mod.upscale, "upscale", lambda img, edge: img)
    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                               name="m.jpg", main=True,
                               check_fn=lambda p, n: (0, json.dumps(
                                   {"results": [{"file": "m.jpg", "passed": True,
                                                 "issues": []}]})))
    assert calls["gen"] == 1
    assert result.assets == []
    assert result.failures[0]["stage"] == "crop"
    assert "原比例" in result.failures[0]["reason"]
    assert not (vdir / "uncropped/m.jpg").exists()

def test_detail_and_wash_paths_and_wash_skips_visual_check(tmp_path):
    res_d, calls_d, vdir_d = _run(tmp_path, lambda r: _image(r / "d.jpg", (239, 239, 239)),
                                  name="d.jpg", detail=True)
    assert [k for k, _ in calls_d["vision"]] == ["check", "crop"]
    assert res_d.failures == []
    with Image.open(vdir_d / "refined/细节图-1-成品图.jpg") as img:
        assert img.size == (1200, 1200)
    with Image.open(vdir_d / "detail3x4/细节图-1-成品图.jpg") as img:
        assert img.size == (900, 1200)

    res_w, calls_w, vdir_w = _run(tmp_path, lambda r: _image(r / "w.jpg", (240, 240, 240)),
                                  name="w.jpg", wash=True)
    assert [k for k, _ in calls_w["vision"]] == ["crop"]
    assert res_w.failures == []
    with Image.open(vdir_w / "refined/水洗标-1-成品图.jpg") as img:
        assert img.size == (1200, 1200)

def test_self_check_failure_regenerates_with_feedback(tmp_path):
    def check(prompt, n):
        if n == 1:
            return 0, json.dumps({"results": [{"file": "m.jpg", "passed": False,
                                               "issues": ["一只衣袖变成两只"]}]})
        return 0, json.dumps({"results": [{"file": "m.jpg", "passed": True, "issues": []}]})
    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                               name="m.jpg", main=True, check_fn=check)
    assert calls["gen"] == 2
    assert "一只衣袖变成两只" in calls["vision"][2][1]  # 第 2 次生图的 check prompt
    assert result.failures == [] and (vdir / "refined/主图-成品图.png").is_file()

def test_four_failures_record_stage_generate_without_assets(tmp_path):
    fail = lambda p, n: (0, json.dumps({"results": [{"file": "m.jpg",
                                                      "passed": False, "issues": ["纹理错误"]}]}))
    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                               name="m.jpg", main=True, check_fn=fail)
    assert calls["gen"] == 4
    assert result.assets == []
    f = result.failures[0]
    assert (f["stage"], f["key"], f["attempts"]) == ("generate", "main", 4)
    assert "纹理错误" in f["reason"]
    data = json.loads((vdir / "failures.json").read_text(encoding="utf-8"))
    assert data == result.failures

def test_unparseable_self_check_retries_once_then_fails_without_regenerating(tmp_path):
    result, calls, _ = _run(tmp_path, lambda r: _image(r / "m.jpg"), name="m.jpg",
                            main=True, check_fn=lambda p, n: (0, "无法解析"))
    assert calls["gen"] == 1
    assert [k for k, _ in calls["vision"]] == ["check", "check"]
    assert result.assets == []
    assert result.failures[0]["reason"] == "自检结果无法解析"

def test_program_failure_regenerates_and_wash_tiny_image_fails_after_four(tmp_path):
    tiny = tmp_path / "tiny.jpg"; Image.new("RGB", (40, 40), "white").save(tiny)
    result, calls, _ = _run(tmp_path, lambda r: _image(r / "w.jpg", (240, 240, 240)),
                            name="w.jpg", wash=True, output=tiny)
    assert calls["gen"] == 4 and calls["vision"] == []
    assert result.assets == [] and result.failures[0]["attempts"] == 4

def test_infrastructure_vision_error_aborts_without_burning_attempts(tmp_path):
    import pytest
    with pytest.raises(RuntimeError, match="code=3"):
        _run(tmp_path, lambda r: _image(r / "m.jpg"), name="m.jpg", main=True,
             check_fn=lambda p, n: (3, "service_unavailable"))
    # 只调用一次生图：不会对同一张图空跑 4 次

def test_crop_plan_retry_and_failure_keeps_uncropped_only(tmp_path):
    result, calls, vdir = _run(tmp_path, lambda r: _image(r / "m.jpg"),
                               name="m.jpg", main=True,
                               crop_fn=lambda n: (0, CROP if n == 2 else "bad"))
    assert result.failures == [] and (vdir / "refined/主图-成品图.png").is_file()

    result2, calls2, vdir2 = _run(tmp_path / "b", lambda r: _image(r / "m.jpg"),
                                  name="m.jpg", main=True,
                                  crop_fn=lambda n: (0, "bad"))
    assert [k for k, _ in calls2["vision"]].count("crop") == 2
    assert result2.failures[0]["stage"] == "crop"
    assert (vdir2 / "uncropped/m.jpg").is_file()
    assert not (vdir2 / "refined/主图-成品图.png").exists()
    assert result2.assets[0].kind == "uncropped"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_single_pass_job.py -q`
Expected: FAIL（`single_pass` 模块不存在）

- [ ] **Step 3: Implement single-image flow in `single_pass.py`**

1. `_run_job` 按原图类型构建原比例提示词：`seedream.build_prompt(template, part=job.label, kind=job.kind, has_background=job.has_background, iron=job.variant == "iron", color=job.color, detail_bg=detail_bg, brand_avoid="prompt" if job.brand_avoid else "", base_color=base_color, shape_ref=job.shape_ref is not None)`；`job.label` 固定 `"主图"`/`"细节图"`/`"水洗标"`。外部 `feedback` 与每轮 `last_feedback` 以 `\n\n## 上次未通过的原因（请针对性修正）\n...\n` 追加（首轮用外部 feedback，之后用上一轮失败原因）。
2. 生成循环 `for attempt in range(1, MAX_GENERATIONS + 1)`：调用 `generate_fn(original, work_dir / "seedream" / f"{tag}-a{attempt}", prompt, tag, shape_reference=job.shape_ref)`；`DailyLimitReached`、`DoubaoOccupied` 直接上抛；`SeedreamError` 的 `code in {"occupied","quota_exhausted","timeout","crashed"}` 直接上抛，其余（含 `no_products`）与打开/读取图像异常、其他普通异常记为本次尝试失败并进入下一轮（`last_feedback = f"上次生成失败：{exc}"`）。注意 `pytest.raises(RuntimeError, match="code=3")` 由 `_vision_call` 抛出；`SeedreamError` 本身是 `RuntimeError`。
3. 颜色锚定：读取为 RGB 后，主图 `_anchor_color(rgb, original, subject_only=True, tone=tone)`；细节图 `subject_only=job.has_background`；水洗标不锚定。保存候选图到 `work_dir/candidates/<sanitize(tag)>-a<attempt>.jpg`（JPEG q95）供验收/自检/裁切预览。
4. 程序自检：主图 `verify.verify_main_original(candidate, original, verify_rules or {}, selection.category)`；细节图 `verify.verify_detail_original(candidate, original, verify_rules or {})`；水洗标 `verify.verify_static(candidate, square=False)`。把 `verdict.failed` 对应 `results` 的 `f"{CN_NAMES.get(name, name)}：{detail}"` 拼为反馈；程序失败时该轮结束（不调用视觉自检），最多 4 次后 `_fail(stage="generate", reason=反馈, attempts=4)`。
5. 视觉自检（仅主图/细节图且 `verify_rules.get("visual_check", True)` 为真）：在工作目录 `work_dir/selfcheck/<tag>-a<attempt>` 下创建 `in/`，调用 `visual_verify.prepare_pair(original, candidate, work / "in", 1, reference=job.visual_ref)`；`item = {"file": job.name, "kind": job.label, "original": orig_rel, "generated": gen_rel}`，有参考图加 `"reference": ref_rel`，`brand_avoid` 为真加 `"brand_avoid": True`；`prompt = visual_verify.build_prompt(prompt_store.read(root, "visual_check.md"), selection.category, [item])`。`_vision_call` 处理：`code, output = vision_fn(prompt, [image_paths...], work)`；`is_quota_exhausted(output)` 抛 `RuntimeError("豆包额度用尽")`；`code != 0` 抛 `RuntimeError(f"豆包识图调用失败（code={code}）：{首行输出[:200]}")`；`DailyLimitReached`/`DoubaoOccupied` 原样上抛。`parse_results(output, [job.name])` 为 `None` 时再调用 `_vision_call` 一次重试解析；仍 `None` 立即返回失败 `stage="generate", reason="自检结果无法解析", attempts=attempt`（不再生成 Seedream）。解析通过但有该图 issues 时作为反馈进入下一轮；4 次后失败 `reason=最后反馈`。
6. 自检通过后，**原比例归档单独超分**：`uncropped_img = upscale.upscale(rgb, TARGET_LONG_EDGE)` 保存到 `vdir/uncropped/<job.name>`（按原后缀 PNG 或 JPEG q95 dpi300，先建父目录）；`verify.verify_uncropped(target)` 不通过时删除该文件并返回 `assets=[]` 与 `failure(stage="crop", reason="原比例超分校验失败：" + "；".join(r.detail for r in verdict.results if r.passed is False), attempts=1)`；通过则追加 `RefinedAsset("uncropped", variant, target, job.name, job.color, job.index, has_background=job.has_background, brand_avoid=job.brand_avoid, purpose=job.kind)`。注意此超分图只用于 uncropped 归档，不参与下面的裁切。
7. 裁切规划：取**未超分**候选 RGB 缩到长边 1280 存到 `work_dir/crop/<tag>/in/原图比例.jpg`；`template = prompt_store.read(root, "crop_plan.md")`；最多尝试 2 次调用 `crop_plan.build_prompt(template, job.label, "in/原图比例.jpg")` + `_vision_call` + `crop_plan.parse_plan(output, need_3x4=(job.kind != "wash"), aspect=rgb.width / rgb.height)`；`CropPlanError` 重试一次，仍失败返回 `assets=[uncropped_asset]` 与 `failure(stage="crop", reason=f"裁切规划失败：{exc}", attempts=1)`。
8. 裁切与落盘（直接从**未超分的 `rgb`** 按框裁切，只有裁切块小于目标尺寸时由 `crop_plan.fit_size`/`upscale.upscale` 对该裁切块按需超分；任一步异常或 `verify.verify_format` 不通过 → 删除本图已写的 1:1/3:4 文件，保留 `uncropped` 并返回 `failure(stage="crop", reason=f"裁切/后处理失败：{exc}", attempts=1)`）：
   - 主图 1:1：`crop_plan.crop_to(rgb, boxes["crop_1x1"], (1200, 1200))` → `softkey.to_rgba(...)` → 保存 `vdir/refined/<stem>.png`，`verify_format((1200,1200), (".png",), alpha=True)`；3:4：`crop_to(rgb, boxes["crop_3x4"], (900, 1200))` → `softkey.to_rgba(...)` → 保存 `vdir/refined/main3x4/<stem>.png`，`verify_format((900,1200), (".png",), alpha=True)`。
   - 细节图 1:1：`crop_to(rgb, boxes["crop_1x1"], (1200, 1200))` 保存 JPEG q95 dpi300 到 `vdir/refined/细节图-<index>-<label>.jpg`；3:4：`crop_to(rgb, boxes["crop_3x4"], (900, 1200))` → `imaging.pad_detail_image(img, detail_padding)` → 保存 `vdir/detail3x4/细节图-<index>-<label>.jpg`；两者均 `verify_format`。
   - 水洗标 1:1：`cropped = crop_plan.crop_raw(rgb, boxes["crop_1x1"])`；若 `max(cropped.size) < 1200` 只对该裁切块 `cropped = upscale.upscale(cropped, 1200)`；再 `refine._wash_jpg(cropped, target)` 保存 `vdir/refined/水洗标-<index>-<label>.jpg`，`verify_format((1200,1200), (".jpg",))`；不裁 3:4。
   - 资产顺序：uncropped → 1:1 → 3:4（水洗标仅 uncropped → 1:1）；`main_png` 取首个 `kind=="main"`，`detail_jpgs` 取所有 `kind=="detail"`；`verdicts` 记录 `(job.name, 自检通过时的程序 Verdict 或失败构造的 Verdict)`。
9. 收尾：`vdir.mkdir(parents=True, exist_ok=True)`；写 `failures.json`（JSON 数组，ensure_ascii=False, indent=2）与 `MARKER` 文本 `"1"`；返回 `RefineResult`。无可用成品由编排器处理（见 Task 8）。

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_single_pass_job.py -q`
Expected: PASS

---

### Task 7: 单链路作业编排（多色版型参考与降级、派生、并发、局部重跑/续跑、失败合并）

**Files:**
- Modify: `scripts/pipeline/single_pass.py`
- Test: `scripts/tests/test_single_pass_plan.py`

**Interfaces:**
- Consumes: Task 6 `single_pass` 内部 `_Job`/`_run_job`、`refine._white_png/_spec_jpg/_combo_png/_parallel_tasks/_groups/_wash_names/_usable_image`、`staging` 不需要（单链路直接写 vdir）
- Produces:
  - `plan_items(selection: Selection, variants: tuple[str, ...] = ("iron",)) -> list[str]`（按声明顺序：每色主图、细节图、水洗标，去重）
  - `generate` 完整行为：阶段 1 并发跑主推色主图 + 全部细节图 + 水洗标，阶段 2 跑其余颜色主图；线程池上限 `refine._parallel_tasks(cfg)`，结果按作业声明顺序收集，`progress(done, total, current)` 线程安全上报
  - 多色：非主推色主图 `job.shape_ref = vdir/uncropped/<主推色原图名>`（仅当该文件存在），`job.visual_ref` 同路径（视觉自检作为「版型基准成品」）；主推色主图失败（无 uncropped）时阶段 2 的 `shape_ref=None`、`visual_ref=None`，不连带失败，`result.notes` 追加 `"主推色主图未通过，非主推色主图已降级为无版型参考生成"`；每色主图各自单独裁切规划，不跨颜色复用裁切框
  - 派生（在 1:1 主图产出后）：主推色 `白底图-<label>.png`（`_white_png`，输入主推色 1:1 RGBA）；每色 `规格图-<label>.jpg`（单色）或 `规格图-<颜色>-<label>.jpg`（`_spec_jpg`）；多色且所有颜色 1:1 主图齐全时 `主图-组合-<label>.png`（`_combo_png`，按分组声明顺序）。对应 `RefinedAsset` kind 为 `"white"`/`"spec"`/`"combo"`。派生输入缺失则跳过对应派生；派生渲染异常按该主图 key 的 `stage="crop"` 后处理失败处理（移除该 key 已写 1:1/3:4/派生文件，保留 uncropped）
  - `only` 与 `reuse`：`only` 非空只执行文件名在集合中的作业（按原图文件名匹配）；执行结束后扫描 vdir 标准输出，把未被本次执行的已有完整成品回填为资产（与旧 `add_existing` 等价），保证排版/验收看到全量成品；`reuse=True` 时单个作业若其全部目标文件存在且 `_usable_image` 通过，则跳过 Seedream 与识图调用，直接登记已有资产（still 重建派生产物若缺失）；`only`/`reuse` 下 `failures.json` 合并：只替换本次重跑范围内的 `file` 对应旧记录，其余旧失败保留；本次成功的文件移除旧失败
  - `brand_avoid`: 传 `BrandHit` 的细节图设置 `job.brand_avoid=True`，提示词走品牌避让，不裁参考图、不旋转参考图；自检 item 带 `brand_avoid` 说明
  - `RefineResult.notes` 写入降级说明；`verdicts` 包含每个作业（按声明顺序）

- [ ] **Step 1: Write the failing tests**

```python
# scripts/tests/test_single_pass_plan.py
import json
from pathlib import Path
from PIL import Image, ImageDraw
import pytest
from pipeline import single_pass
from pipeline.brands import BrandHit
from pipeline.refine import RefineResult
from pipeline.select import ColorGroup, Selection
from tests.test_single_pass_job import CROP, _cfg, _image

def _noop_vision(seen):
    def vision(prompt, images, work_dir):
        kind = "crop" if "crop_1x1" in prompt else "check"
        seen.append((kind, prompt))
        if kind == "crop":
            return 0, CROP
        return 0, '{"results":[{"file":"x","passed":true,"issues":[]}]}'
    return vision

def _sel(**kw):
    base = dict(main="main.jpg", details=[], category="top", material="cotton")
    base.update(kw)
    return Selection(**base)

def test_multicolor_primary_first_shape_ref_and_visual_reference(tmp_path):
    src = tmp_path / "src"
    for n in ("red.jpg", "blue.jpg"):
        _image(src / n)
    sel = _sel(main="", multi_color=True, primary_color="红色",
               colors=[ColorGroup("红色", "red.jpg"), ColorGroup("蓝色", "blue.jpg")])
    order, gen_kwargs, vision_prompts = [], {}, []
    def generate_fn(original, work_dir, prompt, tag, shape_reference=None):
        order.append(Path(original).name)
        gen_kwargs[Path(original).name] = shape_reference
        return original
    def vision_fn(prompt, images, work_dir):
        vision_prompts.append(prompt)
        if "crop_1x1" in prompt:
            return 0, CROP
        return 0, json.dumps({"results": [{"file": "x", "passed": True, "issues": []}]})
    vdir = tmp_path / "vdir"
    result = single_pass.generate(src, sel, vdir, tmp_path / "work", _cfg(), {},
        generate_fn=generate_fn, vision_fn=vision_fn, variants=("iron",))
    assert order.index("red.jpg") < order.index("blue.jpg")
    assert gen_kwargs["red.jpg"] is None
    assert gen_kwargs["blue.jpg"] == vdir / "uncropped/red.jpg"
    blue_checks = [p for p in vision_prompts if "crop_1x1" not in p and "blue.jpg" in p]
    assert blue_checks and "版型基准成品" in blue_checks[0]
    assert (vdir / "refined/主图-红色-成品图.png").is_file()
    assert (vdir / "refined/主图-蓝色-成品图.png").is_file()
    assert (vdir / "refined/白底图-成品图.png").is_file()
    assert (vdir / "refined/规格图-红色-成品图.jpg").is_file()
    assert (vdir / "refined/规格图-蓝色-成品图.jpg").is_file()
    assert (vdir / "refined/主图-组合-成品图.png").is_file()
    assert result.failures == []
```

其余新增用例（同一文件，复用 `_image/_run` 风格与上面的 fake 生成/识图，逐个实现）：
- `test_multicolor_primary_failure_degrades_secondary_without_cascade`：主推色 `red.jpg` 自检永远失败；`blue.jpg` 正常。断言 `blue.jpg` 的 `shape_reference is None`，视觉自检 prompt 不含「版型基准成品」，`result` 中 blue 资产存在、`result.failures` 只有 red，`any("降级" in n for n in result.notes)`；且 red 与 blue 的裁切规划分别调用（crop 调用 2 次）。
- `test_failed_detail_isolated_and_failures_merge_on_only_rerun`：main 正常、details=[d1.jpg,d2.jpg]，d2 自检永远失败；断言 main/d1 资产存在、d2 失败记录 key `detail:2`、`failures.json` 只有 d2；修改 fake 让 d2 通过后以 `only=["d2.jpg"], reuse=False` 再跑，断言 `d2` 生成成功、结果资产回填 d1/main（`{a.kind for a in result.assets} >= {"main","detail","uncropped"}`）、`failures.json` 不再含 d2；再次让 d1 失败并 `only=["d1.jpg"]`，旧 d2 不复活失败记录（验证只替换本次范围）。
- `test_reuse_skips_seedream_and_vision_calls_and_backfills_assets`：完整跑一次后清空计数器，再次 `reuse=True` 调用；断言 `generate_fn` 与 `vision_fn` 调用次数均 0，`result.assets` 覆盖主图/细节/水洗标/uncropped，`result.failures == []`。
- `test_progress_and_declaration_order_under_concurrency`：cfg.parallel_tasks=2（若 DoubaoConfig 支持该字段则设置；否则用 SimpleNamespace(parallel_tasks=2) 传入），fake generate 对第一张 sleep 0.05；断言 `progress` 最终 `done == total == 作业数`，assets/failures 顺序与声明顺序一致（main、detail 1..N、wash）。
- `test_brand_avoid_prompt_and_no_reference_crop(tmp_path)`：细节图 brand_avoid 传 `BrandHit(file="d.jpg", brand_id="b", brand_name="B", boxes=((0.1,0.1,0.2,0.2),))`；断言首次生成 prompt 含 `品牌标志避让`，生成的参考图仍完整原图尺寸/比例（不裁不旋转，fake generate 记录的 original 路径尺寸不变），视觉自检 prompt 含 `品牌标志避让`。
- `test_crop_failure_preserves_uncropped_and_other_images_continue`：main 正常、d1 裁切永远非法；断言 main 1:1/3:4 与 d1 uncropped 存在、d1 无 1:1/3:4、`failures` 只有 d1 stage crop、main 派生（白底/规格）仍生成。

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_single_pass_plan.py -q`
Expected: FAIL（多色阶段、派生、复用、合并尚未实现）

- [ ] **Step 3: Implement orchestration**

作业规划：`groups = refine._groups(selection)`；`primary = selection.primary_color or (groups[0].name if groups else "")`，不在 groups 内退回 `groups[0].name`；`multi = bool(selection.multi_color and len(groups) > 1)`，`multi` 时非主推色 job `stage=2`，否则 `stage=1`。主图 job：`key = f"main:{group.name}" if group.name else "main"`，`color=group.name`；细节图 `key=f"detail:{index}"`，`index=1..`，`has_background=selection.has_background.get(name, True)`，品牌命中取 `brand_avoid` 规范化文件名映射后 `brand_avoid=True`；水洗标 `key=f"wash:{index}"`，只归档 1:1。`plan_items` 用于测试/日志：返回每色主图、细节、水洗原文件名去重顺序。

并发：`ThreadPoolExecutor(max_workers=min(parallel_tasks, len(batch)))`；worker 调 `_run_job`；`DailyLimitReached` 设置事件并 `future.result()` 重新抛出（其余未开始作业不再调用）；`DoubaoOccupied` 同样上抛；结果按 `jobs` 声明顺序汇总；`progress` 在锁内递增并回调 `(done, total, current)`，开始时回调 `(0,total,"")`。

多色阶段：先跑 stage1（主推色主图 + 细节图 + 水洗标）；完成后检查主推色 `vdir/uncropped/<primary_main>` 是否存在，存在则设置各非主推色主图 `shape_ref=visual_ref=该路径` 再跑 stage2；否则 `shape_ref=visual_ref=None` 并向 `notes` 追加降级说明（只加一次，按 lines dedupe）。所有阶段完成后按声明顺序构造总 assets（包含失败作业在 `_run_job` 返回的 uncropped 资产）。

派生：遍历 variant，收集 `main_paths[(variant, color)] = vdir/refined/<main stem>.png`（仅存在文件）；主推色存在则 `_white_png` 生成白底；每个存在 1:1 的颜色用 `_spec_jpg` 生成规格图；`multi` 且所有颜色主图 1:1 存在则 `_combo_png` 生成组合图（按 groups 顺序加载 RGBA）；派生异常与所属主图 key 关联，按上述后处理失败规则回收文件并更新结果/failures。派生资产追加到结果 assets；`result.failures` 仅保留最终失败；失败的 `file` 用原文件名（组合图错误记在主推色主图文件名并在 reason 前加 `组合图生成失败：`）。

`only`/回填/复用：`selected = None if only is None else {Path(n).name for n in only}`；筛选作业；`reuse` 时 `_reusable(job)` 检查：main 需 `refined/<stem>.png`、`refined/main3x4/<stem>.png`、`uncropped/<name>` 均 `_usable_image`；detail 需 `refined/细节图-<i>-<label>.jpg`、`detail3x4/...`、`uncropped/<name>`；wash 需 `refined/水洗标-<i>-<label>.jpg`、`uncropped/<name>`。可复用 job 不经 `_run_job`，直接生成对应 `RefinedAsset` 列表（含 uncropped、1:1、3:4）并计入进度/结果（与其他 job 同声明顺序合并）。全部作业处理后，按 `plan_items`/groups 顺序扫描磁盘已有完整成品回填资产：main（1:1+3:4+uncropped）、detail、wash；`have` 以 `(kind, variant, color, index)` 去重；回填不重复失败记录，失败文件若存在旧产物不计入（失败优先）。派生在回填之后按 `main_paths` 重新生成/覆盖。`failures.json` 合并：`scope = {job.name for job in jobs if job selected}`；如果 `only is None and not reuse` 直接写本次 `failures`；否则读旧列表，保留 `item["file"] not in scope` 的旧记录，加上本次 `failures`，写回并按 `file` 去重（本次优先）。`notes` 在 `RefineResult` 返回并在 `failures.json` 同目录写 `notes.json`（JSON 数组）供编排器审计（可选但需在此实现并测试/断言文件存在当 notes 非空）。

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_single_pass_job.py tests/test_single_pass_plan.py -q`
Expected: PASS

（Task 7 补充约定：`only`/`reuse` 合并后的完整失败列表同时作为 `RefineResult.failures` 返回并写入 `failures.json`，保证编排器写 report 与审核清单一致。）

---

### Task 8: 归档与审核清单适配单链路产物

**Files:**
- Modify: `scripts/pipeline/staging.py`
- Modify: `scripts/pipeline/review_dashboard.py`
- Modify: `scripts/pipeline/static/review.js`
- Test: `scripts/tests/test_staging_rejected.py`、`scripts/tests/test_review_single_pass.py`（新增）、`scripts/tests/test_orchestrator_auto_archive.py`（fixture 补充 `refined/main3x4` 文件）

**Interfaces:**
- Consumes: 单链路产物布局（Task 6/7）
- Produces:
  - `staging.required_finals(selection, variants: tuple[str, ...], failed_keys: Iterable[str] = (), crop_failed_keys: Iterable[str] = ()) -> list[str]`：排除 `size`；`key in failed_keys` 跳过该 key 全部目标；`key in crop_failed_keys` 仅保留 `sub == UNCROPPED_SUBDIR` 的目标，跳过其余（`refined`/`refined_3x4`/`layout`/`detail3x4`）
  - `staging.archive_finals`：`sub == "refined_3x4"` 时源为 `staging_dir / "refined" / MAIN_3X4_DIR / src_name`，存在则直接复制，不再 `crop_main_3x4`；`detail3x4` 保持直接复制
  - `review_dashboard._main_3x4_path(vdir, stem) -> Path | None`：直接返回 `vdir / "refined" / staging_mod.MAIN_3X4_DIR / f"{stem}.png"`（存在才返回，不重裁）
  - `review_dashboard.build_manifest`：读取 `vdir/failures.json`（JSON 数组），生成 `{(key, variant): reason}`；每个 item 增加 `"failure"`（该 key+variant 的失败原因，无则 `""`），每个 card 增加 `"failure"`（该 key 任一 variant 的失败原因拼接，无则 `""`）；顶层保留现有字段
  - 审核页 `review.js`：`shot(ref, tag, hint)` 在 `ref` 为空时显示 `hint || '暂无'`；主图/细节图卡片把 `it.failure || g.failure` 传入成品/3:4 占位，水洗标卡片把 `it.failure || g.failure` 传入成品占位

- [ ] **Step 1: Write the failing tests**

```python
# scripts/tests/test_review_single_pass.py
import json
from pathlib import Path
from types import SimpleNamespace
from PIL import Image
from pipeline import staging, state
from pipeline.review_dashboard import build_manifest, media_path
from pipeline.select import ColorGroup, Selection
from pipeline.store import Store, Task

ROOT = Path(__file__).resolve().parents[2]

def test_required_finals_skips_failed_and_crop_failed_keys():
    sel = Selection(main="main.jpg", details=["d1.jpg", "d2.jpg"],
                    purposes={"w.jpg": "wash_label"})
    required = staging.required_finals(
        sel, ("iron",), failed_keys={"main", "detail:1"},
        crop_failed_keys={"detail:2", "wash:1"})
    assert not any(r.startswith(("主图/", "主图3x4/", "白底图/", "规格图/",
                                 "细节图/", "水洗标/")) for r in required)
    assert "00_新建文件夹/d2.jpg" in required and "00_新建文件夹/w.jpg" in required
    assert "00_新建文件夹/main.jpg" not in required and "00_新建文件夹/d1.jpg" not in required

def test_archive_finals_copies_main3x4_directly(tmp_path):
    vdir = tmp_path / "v1"
    Image.new("RGBA", (120, 120), (255, 0, 0, 255)).save(vdir / "refined" / "主图-成品图.png")
    Image.new("RGBA", (90, 120), (0, 0, 255, 255)).save(
        vdir / "refined" / "main3x4" / "主图-成品图.png")
    product = tmp_path / "p"
    sel = Selection(main="main.jpg", details=[])
    staging.archive_finals(vdir, product, tmp_path / "backup", sel, {}, ("iron",))
    dst = product / "03_成图/主图3x4/01_主图.png"
    with Image.open(dst) as img:
        assert img.getpixel((45, 60))[:3] == (0, 0, 255)

def test_manifest_reads_main3x4_and_failure_reason(tmp_path):
    product = tmp_path / "20261219" / "p1"
    vdir = tmp_path / "staging/20261219/p1/v1"
    (vdir / "refined").mkdir(parents=True)
    Image.new("RGBA", (1200, 1200), (0, 0, 0, 0)).save(vdir / "refined/主图-成品图.png")
    Image.new("RGBA", (900, 1200), (0, 0, 0, 0)).save(
        vdir / "refined/main3x4/主图-成品图.png")
    (vdir / "failures.json").write_text(json.dumps([{
        "file": "d.jpg", "variant": "iron", "key": "detail:1",
        "stage": "generate", "reason": "一只衣袖变成两只", "attempts": 4}],
        ensure_ascii=False), encoding="utf-8")
    store = Store(tmp_path / "db.sqlite"); store.init()
    store.upsert_task(Task("t1", "p1", str(product), state.AWAITING_REVIEW, 1, "fp", 0.0,
                           review_round=1))
    sel = Selection(main="main.jpg", details=["d.jpg"])
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": sel.__dict__}), 1.0)
    cfg = SimpleNamespace(staging_root=tmp_path / "staging", input_dir="",
                          variants=("iron",),
                          review=SimpleNamespace(auto_archive=False, enabled=False),
                          console=SimpleNamespace(enabled=False))
    try:
        data = build_manifest(cfg, store, store.get_task("t1"), {"token": "t", "round": 1})
        task = store.get_task("t1")
    finally:
        store.close()
    main_card = next(c for c in data["groups"] if c["kind"] == "main")
    assert main_card["items"][0]["main3x4"]["thumb"].startswith("/media/t/main3x4/")
    detail_card = next(c for c in data["groups"] if c["kind"] == "detail")
    assert detail_card["failure"] == "一只衣袖变成两只"
    assert detail_card["items"][0]["failure"] == "一只衣袖变成两只"
    assert media_path(cfg, task, "main3x4", "主图-成品图.png") == \
        vdir / "refined/main3x4/主图-成品图.png"

def test_review_js_shows_failure_hint_instead_of_generic_empty():
    js = (ROOT / "scripts/pipeline/static/review.js").read_text(encoding="utf-8")
    assert "hint || '暂无'" in js
    assert "it.failure || g.failure" in js
```

同时在 `test_staging_rejected.py` 追加 `required_finals` 默认行为不变断言（`failed_keys`/`crop_failed_keys` 传空等于原结果），并更新 `test_orchestrator_auto_archive.py` 的 `_build`：创建 `vdir/refined/main3x4/主图-成品图.png`（因为归档不再从 1:1 裁切）。

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_review_single_pass.py tests/test_staging_rejected.py tests/test_review_detail3x4.py -q`
Expected: FAIL（`required_finals` 不接受新参数、归档仍走 `crop_main_3x4`、清单不读 failures、JS 只有“暂无”）

- [ ] **Step 3: Implement staging、manifest 与 JS**

`staging.py`：`required_finals` 过滤集合；`archive_finals` 的 `refined_3x4` 分支改为 `source = staging_dir / "refined" / MAIN_3X4_DIR / src_name` 后与 `detail3x4` 同样的存在判断与直接复制；`crop_main_3x4`/`crop_detail_3x4` 函数留到 Task 10 删除。`review_dashboard.py`：删除 `_main_3x4_path` 内重裁逻辑；新增 `_failure_map(vdir: Path) -> dict[tuple[str, str], str]` 读取 `failures.json`（缺失/损坏返回 `{}`）；在 main/detail/wash 三处 cards 构造时为 item/card 填 `failure`（主图 key 与 detail/wash key 按 `_final_items` 键；variant 用 item 的 variant）。`review.js`：修改 `shot` 签名与文案，并替换所有成品占位调用：主图/细节图 `shot(it.refined, it.label, it.failure || g.failure)` 与 3:4/layout 占位同样传 hint；水洗标同样传 hint；尺码图与衍生图无 failure 保持原样（传 undefined）。

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_review_single_pass.py tests/test_staging_rejected.py tests/test_review_detail3x4.py tests/test_orchestrator_auto_archive.py tests/test_review_size.py tests/test_console_thumb.py -q`
Expected: PASS（若 `test_console_thumb` 仍测 `crop_main_3x4` 保持原函数即可）

---

### Task 9: `Deps` 单一生成入口与编排器集成

**Files:**
- Modify: `scripts/pipeline/deps.py`
- Modify: `scripts/pipeline/orchestrator.py`
- Test: `scripts/tests/test_orchestrator_single_pass.py`（新增）；更新 `scripts/tests/test_brand_avoid.py`、`scripts/tests/test_daily_limit_queue.py`、`scripts/tests/test_progress_epoch.py`、`scripts/tests/test_deps_select.py`（按需改断言）

**Interfaces:**
- Consumes: Task 6/7 `single_pass.generate`、Task 8 `staging.required_finals/archive_finals`
- Produces:
  - `Deps` 字段：`select_fn`、`generate_fn`（必填）、`brand_fn`、`layout_fn`、`archive_fn`、`archive_selected_fn`、`archive_finals_fn`、`size_fn`、`notify_fn`、`run_doubao`、`send_text_fn`；移除 `refine_fn`、`uncropped_fn`、`visual_verify_fn`、`verify_main_fn`、`verify_detail_fn`
  - `generate_fn(product_dir: Path, selection: Selection, version: int, *, feedback: str | None = None, only: list[str] | None = None, progress: Callable[[int, int, str], None] | None = None, reuse: bool = False, brand_avoid: dict[str, BrandHit] | None = None) -> RefineResult`
  - `build_deps` 的 `generate_fn` 闭包：构造 `vdir = staging_root/product_key(product_dir)/v{version}` 与 `work = _fresh_dir(staging_root/"_work"/product_key(product_dir)/f"v{version}-single")`；内部 `seedream_generate(original, work_dir, prompt, tag, **kwargs)` 调 `seedream.generate(original, work_dir, prompt, cfg.doubao, limited, tag, **kwargs)`；`vision_fn(prompt, images, work_dir)` 调 `_exec_doubao(command(work_dir, cfg.doubao), work_dir, cfg.doubao.timeout_seconds, remind_occupied, stdin_text=prompt, limit=limit)` 返回 `(code, output)`；调用 `single_pass.generate(input_root(product_dir, cfg.input_dir), selection, vdir, work, cfg.doubao, select_rules.get(selection.category, {}), generate_fn=seedream_generate, vision_fn=vision_fn, feedback=feedback or "", only=only, variants=cfg.variants, prompts_root=prompts_root, progress=progress, reuse=reuse, detail_bg=getattr(detail_cfg,"background","#EFEFEF"), detail_padding=layout.detail_padding(...), brand_avoid=brand_avoid, verify_rules=cfg.verify)`
  - `orchestrator._process`：版本目录无 `.single_pass_v1` 且本次为续跑/局部重跑时按整款重跑（`resume=False, names=None, feedback=None`，清空旧 `refined`/`detail3x4`/`uncropped` 与 `failures.json`/`notes.json`）；调用一次 `generate_fn`；零资产抛 `RuntimeError`；写 `failures.json`；不调用 `_verify`；布局后直接送审 `_review(..., notes=result.notes)`；`_review`/`_report` 读取并写入失败与降级说明
  - `orchestrator._validate_archived`：读取 `vdir/failures.json`，`failed_keys = {key for stage=="generate"}`、`crop_failed_keys = {key for stage=="crop"}` 传给 `staging.required_finals`
  - 局部重跑清理补充 `refined/main3x4/主图-*.png`；`PRESERVE` 旧 `_stage_refined`/`_stage_uncropped`/`_verify` 暂留至 Task 10 删除

- [ ] **Step 1: Write the failing tests**

```python
# scripts/tests/test_orchestrator_single_pass.py
import json
from pathlib import Path
from types import SimpleNamespace
from PIL import Image
import pytest
from pipeline import single_pass, staging, state
from pipeline.brands import BrandHit
from pipeline.orchestrator import Orchestrator
from pipeline.refine import RefineResult, RefinedAsset
from pipeline.select import Selection
from pipeline.store import Store, Task


def _cfg(tmp_path, auto_archive=False):
    return SimpleNamespace(
        staging_root=tmp_path / "staging", input_dir="", variants=("iron",),
        review=SimpleNamespace(auto_archive=auto_archive, enabled=False, base_url="",
                               token_hours=72, host="127.0.0.1", tunnel_enabled=False),
        console=SimpleNamespace(enabled=False),
        feishu=SimpleNamespace(callbacks=False))


def _task(tmp_path, product="p1", status=state.QUEUED):
    product_dir = tmp_path / "20261209" / product
    product_dir.mkdir(parents=True)
    store = Store(tmp_path / "db.sqlite"); store.init()
    store.upsert_task(Task("t1", product, str(product_dir), status, 1, "fp", 0.0))
    return store, product_dir


def test_process_uses_single_generate_entry_with_brand_avoid(tmp_path):
    store, product_dir = _task(tmp_path)
    hit = BrandHit(file="d.jpg", brand_id="b", brand_name="B", boxes=())
    seen = {}
    def generate_fn(product_dir, selection, version, **kw):
        seen.update(kw)
        vdir = tmp_path / "staging/20261209/p1/v1"
        (vdir / "refined").mkdir(parents=True, exist_ok=True)
        (vdir / single_pass.MARKER).write_text("1", encoding="utf-8")
        return RefineResult(assets=[RefinedAsset("main", "iron",
                                                 vdir / "refined/m.png", "m.jpg")],
                            verdicts=[])
    deps = SimpleNamespace(
        select_fn=lambda pd, v: Selection("m.jpg", ["d.jpg"], category="top",
                                          material="cotton"),
        brand_fn=lambda pd, s, v: {"d.jpg": hit},
        generate_fn=generate_fn,
        layout_fn=lambda refined, out_dir, category, material: [],
        size_fn=None,
        archive_finals_fn=None,
        notify_fn=lambda card: "m",
        send_text_fn=lambda text: "ok")
    cards = []
    deps.notify_fn = lambda card: cards.append(card) or "m"
    orch = Orchestrator(_cfg(tmp_path), store, deps, rules_fp="x", clock=lambda: 0.0)

    orch.run_cycle(0.0)

    assert seen["brand_avoid"] == {"d.jpg": hit}
    assert "only" in seen and "reuse" in seen and "progress" in seen
    task = store.get_task("t1")
    assert task.status == state.AWAITING_REVIEW
    assert len(cards) == 1


def test_zero_usable_assets_fails_product_without_review_card(tmp_path):
    store, product_dir = _task(tmp_path)
    cards = []
    deps = SimpleNamespace(
        select_fn=lambda pd, v: Selection("m.jpg", [], category="top", material="cotton"),
        generate_fn=lambda *a, **k: RefineResult(failures=[{
            "file": "m.jpg", "variant": "iron", "key": "main",
            "stage": "generate", "reason": "一只衣袖变成两只", "attempts": 4}]),
        layout_fn=lambda *a: [], size_fn=None, notify_fn=lambda card: cards.append(card) or "m",
        send_text_fn=lambda text: "ok")
    orch = Orchestrator(_cfg(tmp_path), store, deps, rules_fp="x", clock=lambda: 0.0)

    orch.run_cycle(0.0)

    task = store.get_task("t1")
    assert task.status == state.FAILED
    assert cards == []
    reason = json.loads(store.list_events("t1")[-1].payload)["reason"]
    assert "全部图片生成失败" in reason and "一只衣袖变成两只" in reason


def test_old_staging_without_marker_forces_full_rerun(tmp_path):
    store, product_dir = _task(tmp_path)
    vdir = tmp_path / "staging/20261209/p1/v1"
    (vdir / "refined").mkdir(parents=True)
    stale = vdir / "refined/主图-成品图.png"; stale.write_bytes(b"old")
    store.append_event("t1", "resume_request", json.dumps({"version": 1}), 0.0)
    seen = {}
    def generate_fn(product_dir, selection, version, **kw):
        seen.update(kw)
        seen["stale_exists"] = stale.exists()
        (vdir / single_pass.MARKER).write_text("1", encoding="utf-8")
        return RefineResult(assets=[RefinedAsset("main", "iron",
                                                 vdir / "refined/m.png", "m.jpg")])
    deps = SimpleNamespace(
        select_fn=lambda pd, v: Selection("m.jpg", [], category="top", material="cotton"),
        generate_fn=generate_fn, layout_fn=lambda *a: [], size_fn=None,
        notify_fn=lambda card: "m", send_text_fn=lambda text: "ok")
    orch = Orchestrator(_cfg(tmp_path), store, deps, rules_fp="x", clock=lambda: 0.0)

    orch.run_cycle(0.0)

    assert seen["reuse"] is False and seen["only"] is None
    assert seen["stale_exists"] is False


def test_partial_failures_archive_skips_failed_targets_and_reports(tmp_path):
    store, product_dir = _task(tmp_path, status=state.VERIFYING)
    vdir = tmp_path / "staging/20261209/p1/v1"
    for rel in ("refined/主图-成品图.png", "refined/白底图-成品图.png",
                "refined/规格图-成品图.jpg", "refined/main3x4/主图-成品图.png",
                "uncropped/main.jpg"):
        p = vdir / rel; p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGBA" if p.suffix == ".png" else "RGB", (120, 120), "white").save(p)
    (vdir / "failures.json").write_text(json.dumps([{
        "file": "d.jpg", "variant": "iron", "key": "detail:1",
        "stage": "generate", "reason": "袖口复制", "attempts": 4}], ensure_ascii=False),
        encoding="utf-8")
    sel = Selection(main="main.jpg", details=["d.jpg"])
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": sel.__dict__}), 0.0)
    cards = []
    deps = SimpleNamespace(
        archive_finals_fn=lambda sd, pd, bd, s, chosen: staging.archive_finals(
            sd, pd, bd, s, chosen, ("iron",)),
        notify_fn=lambda card: cards.append(card) or "m", send_text_fn=lambda text: "ok")
    orch = Orchestrator(_cfg(tmp_path, auto_archive=True), store, deps, rules_fp="x",
                        clock=lambda: 0.0)

    orch._review(store.get_task("t1"), sel, [], vdir, 0.0)

    assert store.get_task("t1").status == state.ARCHIVED
    assert (product_dir / "03_成图/主图/01_主图.png").is_file()
    assert not (product_dir / "03_成图/细节图/01_细节图.jpg").exists()
    assert (product_dir / "03_成图/00_新建文件夹/main.jpg").is_file()
    report = json.loads((vdir / "report.json").read_text(encoding="utf-8"))
    assert any("袖口复制" in f for f in report["failures"])


def test_crop_failure_archives_only_uncropped(tmp_path):
    store, product_dir = _task(tmp_path, status=state.VERIFYING)
    vdir = tmp_path / "staging/20261209/p1/v1"
    p = vdir / "uncropped/main.jpg"; p.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (120, 120), "white").save(p)
    (vdir / "failures.json").write_text(json.dumps([{
        "file": "main.jpg", "variant": "iron", "key": "main",
        "stage": "crop", "reason": "裁切规划失败：bad", "attempts": 1}],
        ensure_ascii=False), encoding="utf-8")
    sel = Selection(main="main.jpg", details=[])
    store.append_event("t1", "selected", json.dumps(
        {"version": 1, "selection": sel.__dict__}), 0.0)
    deps = SimpleNamespace(
        archive_finals_fn=lambda sd, pd, bd, s, chosen: staging.archive_finals(
            sd, pd, bd, s, chosen, ("iron",)),
        notify_fn=lambda card: "m", send_text_fn=lambda text: "ok")
    orch = Orchestrator(_cfg(tmp_path, auto_archive=True), store, deps, rules_fp="x",
                        clock=lambda: 0.0)

    orch._review(store.get_task("t1"), sel, [], vdir, 0.0)

    assert store.get_task("t1").status == state.ARCHIVED
    assert (product_dir / "03_成图/00_新建文件夹/main.jpg").is_file()
    assert not (product_dir / "03_成图/主图/01_主图.png").exists()
```

另需更新既有测试：`test_brand_avoid.py` 编排器用例改用 `generate_fn` 并改断言调用名；删除其中 `deps.visual_verify_fn` 用例与 `refine.refine_product` 用例（旧链路 Task 10 统一清理时移除后者也可，确保本任务定向测试通过）；`test_daily_limit_queue.py` 的 `_build(tmp_path, refine)` 键改 `generate_fn`；`test_progress_epoch.py` 的 `deps` 键改 `generate_fn`；`test_deps_select.py` 如有依赖旧字段按新 `Deps` 更新。新增 `tests/test_deps_single_pass.py`：monkeypatch `deps_mod.single_pass.generate` 捕获参数，调用 `build_deps(cfg).generate_fn(pd, sel, 1, feedback="f", only=["a.jpg"], reuse=True, brand_avoid=hits, progress=cb)`，断言传入 `input_root`、`vdir` 路径、`rules` 为对应品类规则、`variants`、`verify_rules==cfg.verify`、`brand_avoid` 透传；再在捕获的 `vision_fn("p", [], work)` 上 monkeypatch `deps_mod._exec_doubao` 返回 `(0, "{}")`，断言 `stdin_text=="p"` 且 `limit` 为传入额度；在捕获的 `generate_fn(orig, work, "p", "tag", shape_reference=shape)` 上 monkeypatch `seedream.generate`，断言以 `cfg.doubao` 与额度包装的 `run_fn` 调用并透传 `shape_reference`。

- [ ] **Step 2: Run tests to verify they fail**

Run: `python -m pytest tests/test_orchestrator_single_pass.py tests/test_deps_single_pass.py -q`
Expected: FAIL（`Deps` 无 `generate_fn`、`_process` 仍找 `refine_fn`/`uncropped_fn`、无 marker 兼容、零资产不失败、验证仍扣 detail）

- [ ] **Step 3: Implement deps 与 orchestrator 集成**

`deps.py`：删除 `refine`/`uncropped`/`visual_verify` 相关 import 与闭包（`refine_fn`、`uncropped_fn`、`visual_verify_fn`、`verify_main_fn`、`verify_detail_fn`），新增 `single_pass` import 与上述 `generate_fn`；`Deps` dataclass 同步字段与文档字符串；`build_deps` 返回新字段。`orchestrator.py`：`_process` 中替换两段生图与 `_stage_*` 为一次 `generate_fn` 调用；在计算 `names, feedback` 后、清目录前加入 marker 兼容逻辑（`if (resume or names is not None) and not (vdir / single_pass.MARKER).is_file(): resume, names, feedback = False, None, None`）；整款重跑清理增加删除 `failures.json`、`notes.json`；局部 `_delete_refined_products` 对主图额外清理 `vdir/refined/main3x4/` 下匹配主图 pattern 的文件；调用 `generate_fn` 后把 `result.failures` 写入 `vdir/failures.json`（JSON 数组，ensure_ascii=False, indent=2）并写 `result.notes` 到 `vdir/notes.json`（notes 非空或始终写均可）；零资产抛 `RuntimeError("全部图片生成失败：" + "；".join(f"{f['file']}：{f['reason']}" for f in result.failures))`；audit `"generate"` 事件含 outputs/variants/failures/notes；删除 `_process` 中 `_verify`/`_failed_round` 分支；`verdicts = list(getattr(result, "verdicts", []) or [])`；调用 `_review(task, selection, verdicts, vdir, now, size_outputs, size_error, notes=list(getattr(result, "notes", [])))`；`_review` 读取 `vdir/failures.json` 转成 `["file：reason", ...]`，传给 `_report`，`_report` 增加 `notes` 字段并写入 `report.json`；`_validate_archived` 读取 `failures.json` 构造 `failed_keys`/`crop_failed_keys` 调 `staging.required_finals(selection, self.cfg.variants, failed_keys=..., crop_failed_keys=...)`。旧 `_stage_refined`/`_stage_uncropped`/`_verify` 暂不删除（Task 10 统一删），新流程不再调用。

- [ ] **Step 4: Run tests to verify they pass**

Run: `python -m pytest tests/test_orchestrator_single_pass.py tests/test_deps_single_pass.py tests/test_brand_avoid.py tests/test_daily_limit_queue.py tests/test_progress_epoch.py tests/test_orchestrator_auto_archive.py tests/test_orchestrator_rerun_combo.py tests/test_review_single_pass.py tests/test_daily_limit_deps.py tests/test_doubao_retry.py tests/test_brand_recognition.py -q`
Expected: PASS

---

### Task 10: 删除旧链路与旧测试、更新文档并跑全量测试

**Files:**
- Modify: `scripts/pipeline/refine.py`（精简为共享工具模块）
- Modify: `scripts/pipeline/orchestrator.py`（删除未用旧方法与 import）
- Delete: `scripts/pipeline/uncropped.py`（需用户确认后删除）
- Delete/Update: 旧测试（见 Step 1/3）
- Modify: `README.md`、`SKILL.md`（及 `抖店商品图自动处理-使用说明-v1.6.11.md` 中提及旧链路/提示词清单处）

**Interfaces:**
- Consumes: Task 1-9 全部实现
- Produces: 仓库只剩一条生图链路：`deps.generate_fn -> single_pass.generate`；共享工具仍从 `pipeline.refine` 导入（`RefineResult`、`RefinedAsset`、`variant_label`、`_groups`、`_wash_names`、`_usable_image`、`_tone_rule`、`_anchor_color`、`_white_png`、`_spec_jpg`、`_combo_png`、`_wash_jpg`、`_reliable_mask`、`_parallel_tasks`）

- [ ] **Step 1: 确认删除范围并删除旧模块**

执行前向用户确认以下红线删除（已包含在设计评审通过范围内，但按约定单独确认一次）：
- 删除 `scripts/pipeline/uncropped.py`。
- 删除纯旧链路测试：`test_refine_parallel.py`、`test_refine_plan.py`、`test_refine_reuse.py`、`test_refine_seed.py`、`test_refine_detail_size.py`、`test_detail_framing.py`、`test_detail_style.py`、`test_light_subject.py`、`test_white_transparent_png.py`、`test_multicolor_main.py`、`test_uncropped_folder.py`、`test_detail_3x4_generation.py`、`test_crop_3x4.py`。
- 从 `test_console_thumb.py` 移除 `crop_main_3x4` 用例；从 `test_brand_avoid.py` 移除 `refine.refine_product` 用例；从 `test_feishu_cards.py`/`test_retry_immediate_carryover.py`/`test_auto_retry.py` 移除直接调用已删除 `_failed_round` 的用例（保留 `build_blocked_card` 与回调/状态流转测试）。

- [ ] **Step 2: 精简 `refine.py` 与清理 orchestrator/staging 死代码**

`refine.py` 只保留：模块 docstring 改说明“共享图像工具与结果数据结构（单链路生图共用）”；`RefineResult`（含 `verdicts`/`notes`）、`RefinedAsset`、`variant_label`、`_groups`、`_wash_names`、`_usable_image`、`_parallel_tasks`、`_occupied_reason`、`_tone_rule`、`_anchor_config/_uniform_corners/_reliable_mask/_reliable_subject_mask/_anchor_stats/_load_small_reference/_resize_mask/_map_channel/_anchor_color`、`_paste_fit/_white_png/_spec_jpg/_wash_jpg/_combo_png` 及其必需常量；删除 `plan_refine_items`、`_square_crop_box`、`_prepare_detail_reference`、`_mask_bbox`、`normalize_composition`、`apply_tone`、`paste_back`、`make_work_copy`、`rotate_subject`、`_diff_mask`、`_paste_model_patch`、`_cleanup_patch`、`_is_tie`、`_refine_main`、`_fit_detail_to/_fit_detail/_fit_detail_3x4/_detail_3x4_target/_require_detail_image/_balance_background`、`_job_main/_job_detail/_job_wash`、`_Job`、`_refine_variants`、`refine_product` 及随之无用的 import/常量。`staging.py`：删除 `crop_main_3x4`/`crop_detail_3x4` 及 `_corner_color/_subject_span/_fit_...` 等仅它们使用的辅助函数（先 `grep` 确认无其他调用）；`_final_items` 注释更新（主图 3:4 直接取 `refined/main3x4/`，细节图 3:4 取 `detail3x4/`）。`orchestrator.py`：删除 `_stage_refined`、`_stage_uncropped`、`_verify`、`_failed_round`、`_preserve_rejected`（若仅被 `_failed_round` 使用）、`_refined_names` 如无调用；删除不再使用的 `refine`/`verify`/`visual_verify` import 与常量（`UNCROPPED_SUFFIX` 若 `_issue_base_name` 仍用则保留兼容或改字面量）；删除 `_report` 中旧 retry/blocked 参数如不再使用但保持 `_review`/`_finish_staging` 调用兼容。`deps.py` 清理 `RefineResult` import 如仅用于类型注解保留。`grep -rn "refine_product\|_refine_variants\|generate_detail_pair\|uncropped\.generate\|visual_verify_fn\|uncropped_fn\|refine_fn\|_stage_refined\|_stage_uncropped\|_failed_round\|_verify(" scripts/pipeline` 确认生产代码无残留。

- [ ] **Step 3: 更新测试与文档**

运行 `grep -rn "refine_product\|generate_detail_pair\|uncropped\|crop_main_3x4\|crop_detail_3x4\|_failed_round\|visual_verify_fn" scripts/tests` 清理剩余引用（保留测试共享工具的正向用例）。文档更新：`README.md` 的流程/目录/提示词清单/测试说明（加入 `crop_plan.md`，描述“每张原图一次 Seedream 原比例 → 自检最多改 3 次 → 识图给 1:1/3:4 裁切框 → 从未超分成品按框裁切（仅裁切块小于目标时按需超分），原比例归档单独超分 4096”，删除旧双画幅、1:1 成品参考、旧 3:4 二次裁切描述）；`SKILL.md` 的官方提示词列表、生图与视觉自检说明同步；使用说明文档中对应提示词清单/流程说明同步（不要求改历史版本号记录）。

- [ ] **Step 4: 全量验证**

Run: `cd scripts && python -m pytest tests -q`
Expected: 全部通过（期望 0 failed；若仍有旧链路测试引用失败，按 Step 1/3 处理）

Run: `grep -rn "refine_product\|generate_detail_pair\|uncropped\.generate\|visual_verify_fn\|uncropped_fn\|refine_fn" scripts/pipeline tests --include=*.py`
Expected: 无输出（旧链路彻底移除）

- [ ] **Step 5: 展示变更摘要（不自动提交）**

汇总 `git status` 与 `git diff --stat` 给用户确认；未经用户要求不执行 commit/push。
