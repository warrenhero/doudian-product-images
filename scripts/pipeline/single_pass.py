"""单链路生图：原比例生成 → 程序/视觉自检 → 裁切规划 → 按框裁切与按需超分。

每张原图独立完成全流程；单图失败写入失败记录，不影响同款其他图片。
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Lock
from typing import Callable

from PIL import Image, ImageColor

from pipeline import (brands, crop_plan, imaging, main_repair,
                      prompts as prompt_store, seedream, upscale, verify,
                      visual_verify)
from pipeline.brands import BrandHit
from pipeline.config import DoubaoConfig
from pipeline.doubao import (DailyLimitReached, DoubaoOccupied,
                             is_quota_exhausted)
from pipeline.refine import (RefineResult, RefinedAsset, _anchor_color,
                             _combo_png, _groups, _parallel_tasks, _spec_jpg,
                             _tone_rule, _usable_image, _wash_jpg, _wash_names,
                             _white_png, variant_label)
from pipeline.select import Selection
from pipeline.staging import main_uncropped_name

MAX_REVISIONS = 3
MAX_GENERATIONS = 8
MAX_LOCAL_REPAIRS = 3
TARGET_LONG_EDGE = 4096
MARKER = ".single_pass_v1"
FAILURES_FILE = "failures.json"
NOTES_FILE = "notes.json"
MAIN_3X4_DIR = "main3x4"
DETAIL_3X4_DIR = "detail3x4"
UNCROPPED_DIR = "uncropped"
REFINED_DIR = "refined"

MAIN_CANVAS = (1200, 1200)
MAIN_3X4_CANVAS = (900, 1200)
DETAIL_CANVAS = (1200, 1200)
DETAIL_3X4_CANVAS = (900, 1200)
WASH_CANVAS = 1200

# 旧版细节图链路把模型原生像素数/双画幅配对当成失败；单链路已改为本地裁切缩放对齐
_LEGACY_DETAIL_FAILURE_MARKERS = (
    "成品比例/像素不符",
    "Seedream 未同时产出 1:1 与 3:4 两张细节图成品",
)


def is_legacy_detail_failure(reason: str) -> bool:
    """是否为旧版细节图链路的历史正常失败原因（当前链路不再产生，不计入打回）。"""
    text = str(reason or "")
    return any(marker in text for marker in _LEGACY_DETAIL_FAILURE_MARKERS)

_GEN_INFRA_CODES = frozenset({"occupied", "quota_exhausted", "timeout", "crashed",
                                   "service_unavailable"})
_FEEDBACK_HEADER = "\n\n## 上次未通过的原因（请针对性修正）\n"

GenerateFn = Callable[..., Path]
VisionFn = Callable[[str, list[Path], Path], tuple[int, str]]


def _sanitize(tag: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", tag) or "job"


def _feedback_block(text: str) -> str:
    return f"{_FEEDBACK_HEADER}{text}\n" if text else ""


def _save_jpeg(img: Image.Image, target: Path, quality: int = 95) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    img.convert("RGB").save(target, "JPEG", quality=quality, dpi=(300, 300))


def _save_by_suffix(img: Image.Image, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.suffix.lower() == ".png":
        img.save(target, "PNG", dpi=(300, 300))
    else:
        img.convert("RGB").save(target, "JPEG", quality=95, dpi=(300, 300))


def _failure_verdict(name: str, reason: str) -> verify.Verdict:
    return verify.Verdict(False, [verify.MetricResult(name, 0.0, False, reason)],
                          [name], [])


@dataclass
class _Job:
    kind: str
    label: str
    variant: str
    name: str
    key: str
    stem: str
    original: Path
    color: str = ""
    index: int = 0
    has_background: bool = True
    brand_avoid: bool = False
    brand_boxes: tuple[tuple[float, float, float, float], ...] = ()
    brand_crops: dict[str, tuple[float, float, float, float]] = field(default_factory=dict)
    base_color: str = ""
    shape_ref: Path | None = None
    visual_ref: Path | None = None
    stage: int = 1


@dataclass
class _Outcome:
    assets: list[RefinedAsset] = field(default_factory=list)
    failure: dict | None = None
    verdict: tuple[str, verify.Verdict] | None = None
    notes: list[str] = field(default_factory=list)


def _job_asset(job: _Job, kind: str, path: Path, **extra) -> RefinedAsset:
    return RefinedAsset(
        kind, job.variant, path, job.name, job.color, job.index,
        has_background=job.has_background, brand_avoid=job.brand_avoid,
        purpose=job.kind if kind == "uncropped" else "",
        **extra,
    )


def _failure(job: _Job, stage: str, reason: str, attempts: int,
             assets: list[RefinedAsset] | None = None,
             verdict: verify.Verdict | None = None,
             verdict_name: str | None = None,
             uncropped_failed: bool = False,
             attempt_reasons: list[str] | None = None) -> _Outcome:
    record = {
        "file": job.name,
        "variant": job.variant,
        "key": job.key,
        "stage": stage,
        "reason": reason,
        "attempts": attempts,
    }
    if uncropped_failed:
        record["uncropped_failed"] = True
    if attempt_reasons:
        record["attempt_reasons"] = list(attempt_reasons)
    if verdict is None:
        verdict = _failure_verdict(verdict_name or ("crop" if stage == "crop" else "visual"),
                                   reason)
    return _Outcome(assets=list(assets or []), failure=record,
                    verdict=(job.name, verdict))


def failure_text(item: dict) -> str:
    """失败记录展示文本：原因之外附上历次尝试，便于追查被覆盖的过程原因。"""
    reason = str(item.get("reason") or "")
    history = item.get("attempt_reasons")
    if isinstance(history, list):
        attempts = [str(text) for text in history if str(text).strip()]
        if any(text != reason for text in attempts):
            return f"{reason}（历次尝试：{' → '.join(attempts)}）"
    return reason


def _verdict_feedback(verdict: verify.Verdict) -> str:
    parts = []
    for name in verdict.failed:
        detail = next((r.detail for r in verdict.results if r.name == name), "")
        parts.append(f"{verify._CN_NAMES.get(name, name)}：{detail}")
    return "；".join(parts) or "程序验收未通过"


def _vision_call(vision_fn: VisionFn, prompt: str, images: list, work_dir: Path) -> str:
    try:
        code, output = vision_fn(prompt, images, work_dir)
    except (DailyLimitReached, DoubaoOccupied):
        raise
    output = output or ""
    if is_quota_exhausted(output):
        raise RuntimeError("豆包额度用尽")
    if code != 0:
        first = next((line.strip() for line in output.splitlines() if line.strip()), "")
        raise RuntimeError(f"豆包识图调用失败（code={code}）：{first[:200]}")
    return output


def _require_format(path: Path, size: tuple[int, int], suffixes: tuple[str, ...],
                    *, alpha: bool = False) -> None:
    verdict = verify.verify_format(path, size, suffixes, alpha=alpha)
    if not verdict.passed:
        detail = next((r.detail for r in verdict.results if r.passed is False),
                      "格式校验未通过")
        raise ValueError(f"{path.name} {detail}")


def _build_jobs(selection: Selection, variants: tuple[str, ...],
                original_root: Path, vdir: Path,
                brand_avoid: dict[str, BrandHit] | None) -> list[_Job]:
    hits: dict[str, BrandHit] = {}
    for key, hit in (brand_avoid or {}).items():
        hits[Path(key).name] = hit
    groups = _groups(selection)
    primary = selection.primary_color or (groups[0].name if groups else "")
    if groups and primary not in {g.name for g in groups}:
        primary = groups[0].name
    multi = bool(selection.multi_color and len(groups) > 1)
    jobs: list[_Job] = []
    for group in groups:
        name = Path(group.main).name if group.main else ""
        if not name:
            continue
        for variant in variants:
            label = variant_label(variant)
            stem = (f"主图-{group.name}-{label}" if group.name
                    else f"主图-{label}")
            jobs.append(_Job(
                kind="main", label="主图", variant=variant, name=name,
                key=f"main:{group.name}" if group.name else "main",
                stem=stem, original=Path(original_root) / name,
                color=group.name, base_color=primary if multi else "",
                stage=2 if multi and group.name != primary else 1,
            ))
    for index, raw in enumerate(selection.details, start=1):
        name = Path(raw).name
        background = selection.has_background.get(
            name, selection.has_background.get(raw, True))
        hit = hits.get(name)
        # 未配置徽章（emblem）只保留原样和识别记录，不作为裁切硬避让障碍，
        # 否则会把取景推离拉链等主体焦点
        crop_hit = (hit if hit is not None
                    and hit.brand_id != brands.UNLISTED_BRAND_ID else None)
        for variant in variants:
            jobs.append(_Job(
                kind="detail", label="细节图", variant=variant, name=name,
                key=f"detail:{index}", stem=f"细节图-{index}-{variant_label(variant)}",
                original=Path(original_root) / name, index=index,
                has_background=bool(background), brand_avoid=hit is not None,
                brand_boxes=crop_hit.boxes if crop_hit else (),
                brand_crops=dict(crop_hit.crops) if crop_hit else {},
            ))
    for index, raw in enumerate(_wash_names(selection), start=1):
        name = Path(raw).name
        for variant in variants:
            jobs.append(_Job(
                kind="wash", label="水洗标", variant=variant, name=name,
                key=f"wash:{index}", stem=f"水洗标-{index}-{variant_label(variant)}",
                original=Path(original_root) / name, index=index,
                has_background=False,
            ))
    return jobs


def _pick_repair_region(feedback: str,
                        structure: main_repair.StructureResult | None,
                        counts: dict[str, int]) -> str | None:
    regions = [region for region
               in main_repair.choose_regions(feedback, structure)
               if main_repair.repairable(region)]
    if not regions:
        return None
    return min(regions, key=lambda region: counts.get(region, 0))


# 视觉自检问题里属于“变软/变暗/发亮/偏色”的主观描述：候选与原图接近逐像素
# 一致时（ΔRGB 均值很小）这些说法与像素事实矛盾，不采信，避免自检锚定误杀。
_NEAR_IDENTICAL_LIMIT = 4.0
_SUBJECTIVE_SOFT_OR_TINT = (
    "弱化", "不清晰", "不够清楚", "模糊", "平滑", "发亮", "偏亮", "缎面",
    "高光", "反光", "光面", "油亮", "塑料感", "光滑",
    "偏暖", "偏黄", "奶油", "泛黄", "发黄", "色偏", "偏冷",
)
# 涉及收边、边缘针脚或织构改变的问题属于结构设计改动，不能因图接近原图就过滤
_EDGE_OR_STRUCTURE_CHANGE = (
    "袖口", "下摆", "裤脚", "布边", "边缘", "收边", "锁边", "包边", "卷边",
    "折边", "针脚", "线圈", "缝线", "车线", "消失", "抹平", "断层", "错位",
    "结构",
)


def _visual_issue_contradicted(issue: str, candidate: Path,
                               original: Path) -> bool:
    if any(word in issue for word in _EDGE_OR_STRUCTURE_CHANGE):
        return False
    if not any(word in issue for word in _SUBJECTIVE_SOFT_OR_TINT):
        return False
    return verify.near_identical(candidate, original, _NEAR_IDENTICAL_LIMIT)


def _generate_candidate(job: _Job, *, base_prompt: str, feedback: str,
                        root: Path, selection: Selection, work_dir: Path,
                        tone: dict, generate_fn: GenerateFn,
                        detail_bg: str, verify_rules: dict,
                        vision_fn: VisionFn) -> tuple[
                            Image.Image | Path | None, verify.Verdict | None,
                            str, list[str]]:
    """生成循环：返回 (通过候选图，主图为 RGBA PNG 其余为 RGB, 通过时 Verdict,
    失败原因, 历次失败原因列表)。

    失败时第二项为最后 Verdict。主图优先使用模型输出 alpha；模型返回不透明
    纯黑/纯白等纯色底时，程序兜底抠图转真透明，避免反复重试。主图结构校验
    或视觉自检不通过时优先针对问题区域局部修补（最多 MAX_LOCAL_REPAIRS 次），
    其余情况整图重跑。
    """
    tag = job.stem
    last_feedback = ""
    last_verdict: verify.Verdict | None = None
    attempt_reasons: list[str] = []
    visual_template = (prompt_store.read(root, "visual_check.md")
                       if job.kind != "wash" else "")
    check_visual = bool(job.kind != "wash" and verify_rules.get("visual_check", True))
    original = job.original
    last_candidate: Path | None = None
    last_structure: main_repair.StructureResult | None = None
    repair_counts: dict[str, int] = {}
    repairs_done = 0
    for attempt in range(1, MAX_GENERATIONS + 1):
        fb = feedback if attempt == 1 else last_feedback
        region = None
        if (job.kind == "main" and attempt > 1 and last_candidate is not None
                and last_candidate.is_file()
                and repairs_done < MAX_LOCAL_REPAIRS):
            region = _pick_repair_region(last_feedback, last_structure,
                                         repair_counts)
        if region is not None:
            repairs_done += 1
            repair_counts[region] = repair_counts.get(region, 0) + 1
            repair_dir = work_dir / "repair" / f"{_sanitize(tag)}-a{attempt}"
            candidate = (work_dir / "candidates"
                         / f"{_sanitize(tag)}-a{attempt}.png")
            try:
                repaired = main_repair.local_repair(
                    last_candidate, original, region, last_feedback,
                    generate_fn, repair_dir,
                    f"{_sanitize(tag)}-r{attempt}", candidate)
            except (DailyLimitReached, DoubaoOccupied):
                raise
            except seedream.SeedreamError as exc:
                if exc.code in _GEN_INFRA_CODES:
                    raise
                last_feedback = f"上次局部修补失败：{exc}"
                attempt_reasons.append(last_feedback)
                last_candidate = None
                last_structure = None
                continue
            except Exception as exc:
                last_feedback = f"上次局部修补失败：{exc}"
                attempt_reasons.append(last_feedback)
                last_candidate = None
                last_structure = None
                continue
            if repaired is None or not Path(repaired).is_file():
                last_feedback = "上次局部修补失败：修补区域不允许、主体过浅、补丁未对齐或无法分离主体，改回整图重新生成"
                attempt_reasons.append(last_feedback)
                last_candidate = None
                last_structure = None
                continue
            with imaging.open_upright(candidate) as img:
                rgb = img.convert("RGBA")
        else:
            prompt = base_prompt + _feedback_block(fb)
            try:
                product = generate_fn(
                    original, work_dir / "seedream" / f"{_sanitize(tag)}-a{attempt}",
                    prompt, tag, shape_reference=job.shape_ref)
                with imaging.open_upright(Path(product)) as img:
                    if job.kind == "main":
                        rgba = img.convert("RGBA")
                        if not imaging.has_real_alpha(rgba):
                            keyed = imaging.key_plain_background(rgba)
                            if keyed is not None:
                                rgba = keyed
                        rgb = _anchor_color(rgba, original, subject_only=True,
                                            tone=tone)
                        candidate = (work_dir / "candidates"
                                     / f"{_sanitize(tag)}-a{attempt}.png")
                        candidate.parent.mkdir(parents=True, exist_ok=True)
                        rgb.save(candidate, "PNG", dpi=(300, 300))
                    else:
                        rgb = img.convert("RGB")
                        if job.kind == "detail":
                            rgb = _anchor_color(
                                rgb, original, subject_only=job.has_background,
                                tone=tone)
                        candidate = (work_dir / "candidates"
                                     / f"{_sanitize(tag)}-a{attempt}.jpg")
                        _save_jpeg(rgb, candidate)
            except (DailyLimitReached, DoubaoOccupied):
                raise
            except seedream.SeedreamError as exc:
                if exc.code in _GEN_INFRA_CODES:
                    raise
                last_feedback = f"上次生成失败：{exc}"
                attempt_reasons.append(last_feedback)
                last_candidate = None
                last_structure = None
                continue
            except Exception as exc:
                last_feedback = f"上次生成失败：{exc}"
                attempt_reasons.append(last_feedback)
                last_candidate = None
                last_structure = None
                continue

        if job.kind == "main":
            verdict = verify.verify_main_original(
                candidate, original, verify_rules, selection.category)
        elif job.kind == "detail":
            verdict = verify.verify_detail_original(
                candidate, original, verify_rules,
                whole_image=not job.has_background)
        else:
            verdict = verify.verify_static(candidate, square=False)
        if not verdict.passed:
            last_verdict = verdict
            last_feedback = _verdict_feedback(verdict)
            if job.kind == "main" and "exposure" in verdict.failed:
                last_feedback = ("主图透明背景必须为真实 alpha=0 透明，不得用黑色或深色不透明底填充；"
                                 + last_feedback)
            attempt_reasons.append(last_feedback)
            last_candidate = None
            last_structure = None
            continue

        structure: main_repair.StructureResult | None = None
        if job.kind == "main":
            structure = main_repair.check_structure(candidate, original)
            if structure.checked and not structure.passed:
                last_verdict = verify.with_structure_failure(
                    verdict, structure.detail)
                last_feedback = structure.detail
                attempt_reasons.append(last_feedback)
                last_candidate = candidate
                last_structure = structure
                continue

        if check_visual:
            check_dir = work_dir / "selfcheck" / f"{_sanitize(tag)}-a{attempt}"
            reference = (job.visual_ref if job.visual_ref
                         and Path(job.visual_ref).is_file() else None)
            orig_rel, gen_rel, ref_rel = visual_verify.prepare_pair(
                original, candidate, check_dir / "in", 1, reference=reference)
            item = {"file": job.name, "kind": job.label,
                    "original": orig_rel, "generated": gen_rel}
            if ref_rel:
                item["reference"] = ref_rel
            if job.brand_avoid:
                item["brand_avoid"] = True
            check_prompt = visual_verify.build_prompt(
                visual_template, selection.category, [item])
            rels = [orig_rel, gen_rel] + ([ref_rel] if ref_rel else [])
            image_paths = [str(check_dir / rel) for rel in rels]
            output = _vision_call(vision_fn, check_prompt, image_paths, check_dir)
            issues = visual_verify.parse_results(output, [job.name])
            if issues is None:
                output = _vision_call(vision_fn, check_prompt, image_paths, check_dir)
                issues = visual_verify.parse_results(output, [job.name])
                if issues is None:
                    attempt_reasons.append("自检结果无法解析")
                    return (None, _failure_verdict("visual", "自检结果无法解析"),
                            "自检结果无法解析", attempt_reasons)
            if job.name in issues:
                kept = [text for text in issues[job.name]
                        if not _visual_issue_contradicted(
                            text, candidate, original)]
                dropped = [text for text in issues[job.name] if text not in kept]
                if dropped:
                    (check_dir / "filtered_issues.json").write_text(
                        json.dumps(dropped, ensure_ascii=False), encoding="utf-8")
                if kept:
                    last_feedback = "；".join(kept)
                    last_verdict = verify.with_visual_failure(verdict, last_feedback)
                    attempt_reasons.append(last_feedback)
                    last_candidate = candidate
                    last_structure = structure
                    continue
        return rgb, verdict, "", attempt_reasons
    return None, last_verdict, last_feedback or "生图失败", attempt_reasons


def _detail_rgb(detail_bg: str) -> tuple[int, int, int]:
    """解析细节图背景色；非法值回落默认 #EFEFEF。"""
    try:
        rgb = ImageColor.getrgb(str(detail_bg or "").strip())
        if len(rgb) == 3:
            return rgb
    except (ValueError, AttributeError):
        pass
    return ImageColor.getrgb(seedream.DEFAULT_DETAIL_BG)


def _key_requires_extend(size: tuple[int, int], box: crop_plan.CropBox,
                         foreground: tuple[int, int, int, int],
                         key: tuple[int, int, int, int],
                         band_ratio: float) -> bool:
    """模型框是否切到顶部关键部件带（领口/帽檐/袖口）。"""
    width, height = size
    fx0, fy0, fx1, fy1 = foreground
    kx0, ky0, kx1, ky1 = key
    if kx1 <= kx0:
        return False
    band_bottom = fy0 + max(1, round((fy1 - fy0) * float(band_ratio)))
    left, top, right, bottom = box.pixel_box(width, height)
    if top > band_bottom:
        return False
    overlap = max(0, min(right, kx1) - max(left, kx0))
    if overlap < 0.5 * (kx1 - kx0):
        return False
    return not crop_plan.box_contains_subject(size, box, key)


def _subject_crop(rgb: Image.Image, box: crop_plan.CropBox,
                  canvas: tuple[int, int],
                  subject: tuple[int, int, int, int] | None,
                  background: tuple[int, int, int] | None = None
                  ) -> Image.Image:
    """主体完整优先的裁切：模型框未完整包含主体时先扩框，放不下时铺满裁切或扩画布。

    主体原本贴边的一侧允许继续裁掉（该侧本来就没有可保护留白，也不补空白）；
    非贴边侧尽量完整保留。扩画布时空白不超过画幅 1/3，不透明背景按原图边缘
    拟合自然明暗渐变。background 为 None 时按图片自身透明/纯色背景扩展。
    """
    target = canvas
    ratio = canvas[0] / canvas[1]
    if subject is None:
        return crop_plan.crop_to(rgb, box, target)
    width, height = rgb.size
    sx0, sy0, sx1, sy1 = subject
    touches = crop_plan._edge_touches(rgb.size, subject)
    touch_l, touch_t, touch_r, touch_b = touches
    left, top, right, bottom = box.pixel_box(width, height)

    def visible_coverage(l, t, r, b) -> float:
        iw = max(0, min(r, sx1) - max(l, sx0))
        ih = max(0, min(b, sy1) - max(t, sy0))
        area = max(1, (r - l) * (b - t))
        return iw * ih / area

    key = crop_plan.key_band_box(
        rgb, subject, background, crop_plan.MAIN_KEY_BAND_RATIO)
    if key is not None and _key_requires_extend(
            rgb.size, box, subject, key, crop_plan.MAIN_KEY_BAND_RATIO):
        return crop_plan.extend_for_required(
            rgb, key, target, margin=crop_plan.KEY_REQUIRED_MARGIN,
            background=background)
    if not crop_plan.box_contains_subject(rgb.size, box, subject):
        fixed = crop_plan.expand_box_for_subject(
            rgb.size, box, subject, ratio)
        if fixed is not None:
            fl, ft, fr, fb = fixed.pixel_box(width, height)
            if visible_coverage(fl, ft, fr, fb) >= 1.0 - crop_plan.MAX_BLANK_RATIO - 0.01:
                return crop_plan.crop_to(rgb, fixed, target)
        req = (
            left if touch_l else min(left, sx0),
            top if touch_t else min(top, sy0),
            right if touch_r else max(right, sx1),
            bottom if touch_b else max(bottom, sy1),
        )
        fitted = crop_plan.fit_box_covering_req(
            rgb.size, req, ratio, touches)
        if fitted is not None:
            fl, ft, fr, fb = fitted.pixel_box(width, height)
            if visible_coverage(fl, ft, fr, fb) >= 1.0 - crop_plan.MAX_BLANK_RATIO - 0.01:
                return crop_plan.crop_to(rgb, fitted, target)
        return crop_plan.extend_main_canvas(
            rgb, subject, target, background=background)
    if visible_coverage(left, top, right, bottom) >= 1.0 - crop_plan.MAX_BLANK_RATIO - 0.01:
        return crop_plan.crop_to(rgb, box, target)
    req = (
        left if touch_l else min(left, sx0),
        top if touch_t else min(top, sy0),
        right if touch_r else max(right, sx1),
        bottom if touch_b else max(bottom, sy1),
    )
    fitted = crop_plan.fit_box_covering_req(rgb.size, req, ratio, touches)
    if fitted is not None:
        fl, ft, fr, fb = fitted.pixel_box(width, height)
        if visible_coverage(fl, ft, fr, fb) >= 1.0 - crop_plan.MAX_BLANK_RATIO - 0.01:
            return crop_plan.crop_to(rgb, fitted, target)
    return crop_plan.extend_main_canvas(
        rgb, subject, target, background=background)


def _detail_crop(rgb: Image.Image, box: crop_plan.CropBox,
                 canvas: tuple[int, int],
                 foreground: tuple[int, int, int, int],
                 background: tuple[int, int, int],
                 padding: tuple[int, int]) -> Image.Image:
    """细节图裁切：保护非贴边前景边界，贴边侧保持取景且不补空白。

    前景贴住原图边缘的边视为本来就没有空白：该侧不额外加空白画布，也允许
    模型框按视觉焦点继续裁切；未贴边的一侧若会被裁掉前景，先尝试在原图内
    扩框或平移裁切（利用贴边侧可裁的余量），原图确实放不下再扩展背景画布。
    扩展背景时保持桌面色调与明暗过渡，空白不超过对应画幅的 1/3。3:4 按上下
    留白后的内容区尺寸计算，并把最终白边计入空白面积。
    """
    target = canvas
    pad_top, pad_bottom = imaging.normalize_vertical_padding(padding)
    if canvas == DETAIL_3X4_CANVAS:
        target = (canvas[0], max(1, canvas[1] - pad_top - pad_bottom))
    ratio = target[0] / target[1]
    width, height = rgb.size
    left, top, right, bottom = box.pixel_box(width, height)
    fg_left, fg_top, fg_right, fg_bottom = foreground
    tol_x = max(2.0, width * crop_plan.MAIN_EDGE_TOUCH_TOLERANCE)
    tol_y = max(2.0, height * crop_plan.MAIN_EDGE_TOUCH_TOLERANCE)
    touch_l = fg_left <= tol_x
    touch_t = fg_top <= tol_y
    touch_r = fg_right >= width - tol_x
    touch_b = fg_bottom >= height - tol_y
    key = crop_plan.key_band_box(
        rgb, foreground, background, crop_plan.DETAIL_KEY_BAND_RATIO)
    if key is not None and _key_requires_extend(
            rgb.size, box, foreground, key, crop_plan.DETAIL_KEY_BAND_RATIO):
        return crop_plan.extend_for_required(
            rgb, key, target, margin=crop_plan.KEY_REQUIRED_MARGIN,
            background=background)
    cuff = crop_plan.cuff_band_box(
        rgb, foreground, background, crop_plan.DETAIL_CUFF_BAND_RATIO)
    if cuff is not None:
        box = crop_plan.snap_box_to_key(rgb.size, box, cuff)
        left, top, right, bottom = box.pixel_box(width, height)

    def _fill_ratio(cur: crop_plan.CropBox) -> crop_plan.CropBox:
        # 保持袖口关键带完整的前提下按目标比例外扩取景，避免拉伸与丢失周边内容
        if cuff is None:
            return cur
        return crop_plan.fit_box_to_ratio_keeping_key(
            rgb.size, cur, cuff, ratio)

    req = (
        left if touch_l else min(left, fg_left),
        top if touch_t else min(top, fg_top),
        right if touch_r else max(right, fg_right),
        bottom if touch_b else max(bottom, fg_bottom),
    )
    if req == (left, top, right, bottom):
        return crop_plan.crop_to(rgb, _fill_ratio(box), target)
    planned_px = (left, top, right, bottom)
    mask = crop_plan._foreground_mask(rgb, background)

    def cuts_interior(cand: crop_plan.CropBox) -> bool:
        if crop_plan.inward_cut_hits_interior(
                mask, rgb.size, planned_px, cand.pixel_box(width, height),
                tol_x, tol_y):
            return True
        if cuff is None:
            return False
        cl, ct, cr, cb = cand.pixel_box(width, height)
        kx0, ky0, kx1, ky1 = cuff
        contains = (cl <= kx0 + 0.5 and cr >= kx1 - 0.5
                    and ct <= ky0 + 0.5 and cb >= ky1 - 0.5)
        disjoint = (cr <= kx0 + 0.5 or cl >= kx1 - 0.5
                    or cb <= ky0 + 0.5 or ct >= ky1 - 0.5)
        return not contains and not disjoint

    fixed = crop_plan.expand_box_for_subject(
        rgb.size, box, req, ratio)
    if fixed is not None and not cuts_interior(fixed):
        return crop_plan.crop_to(rgb, fixed, target)
    fitted = crop_plan.fit_box_covering_req(
        rgb.size, req, ratio, (touch_l, touch_t, touch_r, touch_b))
    if fitted is not None and not cuts_interior(fitted):
        return crop_plan.crop_to(rgb, fitted, target)
    if fixed is not None or fitted is not None:
        # 扩框需要把贴边一侧向内收并切到画面内完整前景（如完整袖口）时，
        # 保留计划框取景，交由裁切质检复核修正
        return crop_plan.crop_to(rgb, _fill_ratio(box), target)
    if canvas == DETAIL_3X4_CANVAS:
        pad_total = pad_top + pad_bottom
        max_blank = (canvas[1] * crop_plan.MAX_BLANK_RATIO - pad_total) / max(1, target[1])
        max_blank = max(0.0, max_blank)
    else:
        max_blank = crop_plan.MAX_BLANK_RATIO
    return crop_plan.extend_main_canvas(
        rgb, foreground, target, background=background, max_blank=max_blank)


def _render_detail_crops(crop_source: Image.Image,
                         boxes: dict[str, crop_plan.CropBox],
                         detail_subject: tuple[int, int, int, int] | None,
                         detail_rgb: tuple[int, int, int],
                         detail_padding: tuple[int, int],
                         trusted=()
                         ) -> tuple[Image.Image, Image.Image]:
    """按裁切框渲染细节图 1:1 与 3:4 成品（不含最终保存）。

    trusted 为裁切质检/反馈重规划明确给出的修正框：直接按框取景，不再经
    _detail_crop 的前景保护扩框改写，避免修正框被扩框逻辑再次裁到关键部位。
    """
    cuff = (crop_plan.cuff_band_box(
        crop_source, detail_subject, detail_rgb, crop_plan.DETAIL_CUFF_BAND_RATIO)
        if detail_subject is not None else None)

    def plain(key: str, canvas: tuple[int, int], pad: bool) -> Image.Image:
        box = boxes[key]
        if cuff is not None:
            box = crop_plan.snap_box_to_key(crop_source.size, box, cuff)
            target = canvas
            if canvas == DETAIL_3X4_CANVAS:
                pt, pb = imaging.normalize_vertical_padding(detail_padding)
                target = (canvas[0], max(1, canvas[1] - pt - pb))
            box = crop_plan.fit_box_to_ratio_keeping_key(
                crop_source.size, box, cuff, target[0] / target[1])
        img = crop_plan.crop_to(crop_source, box, canvas)
        return imaging.pad_detail_image(img, detail_padding) if pad else img

    if detail_subject is None or crop_plan.CROP_1X1 in trusted:
        img1 = plain(crop_plan.CROP_1X1, DETAIL_CANVAS, False)
    else:
        img1 = _detail_crop(
            crop_source, boxes[crop_plan.CROP_1X1], DETAIL_CANVAS,
            detail_subject, detail_rgb, detail_padding)
    if detail_subject is None or crop_plan.CROP_3X4 in trusted:
        img2 = plain(crop_plan.CROP_3X4, DETAIL_3X4_CANVAS, True)
    else:
        img2 = _detail_crop(
            crop_source, boxes[crop_plan.CROP_3X4], DETAIL_3X4_CANVAS,
            detail_subject, detail_rgb, detail_padding)
        img2 = imaging.detail_canvas(img2, DETAIL_3X4_CANVAS, detail_padding)
    return img1, img2


def _same_crop_box(a: crop_plan.CropBox, b: crop_plan.CropBox,
                   tol: float = 0.005) -> bool:
    return (abs(a.x - b.x) <= tol and abs(a.y - b.y) <= tol
            and abs(a.w - b.w) <= tol and abs(a.h - b.h) <= tol)


def _check_detail_crops(crop_source: Image.Image,
                        boxes: dict[str, crop_plan.CropBox],
                        detail_subject: tuple[int, int, int, int] | None,
                        detail_rgb: tuple[int, int, int],
                        detail_padding: tuple[int, int],
                        crop_dir: Path, preview_rel: str,
                        crop_prompt: str,
                        vision_fn: VisionFn, root: Path,
                        brand_boxes=()
                        ) -> tuple[dict[str, crop_plan.CropBox], set[str]]:
    """裁切质检回环：视觉复核裁切成品，发现切到关键部位/过度放大时修正裁切框。

    仅细节图启用；解析失败、调用失败或无法给出修正时保留当前有效框，绝不因此失败。
    最多两轮：首轮可按质检返回的修正框直接更新或把问题反馈给裁切规划重试，
    第二轮复核仍不合格时保留现有框。返回 (最终裁切框, 需按框直接取景的修正键)。
    """
    try:
        template = prompt_store.read(root, "crop_check.md")
    except OSError:
        return boxes, set()
    check_dir = crop_dir / "check"
    current = dict(boxes)
    trusted: set[str] = set()
    aspect = crop_source.width / crop_source.height
    source_size = crop_source.size

    def avoid(planned: dict[str, crop_plan.CropBox]) -> dict[str, crop_plan.CropBox]:
        if not brand_boxes:
            return planned
        return {
            crop_plan.CROP_1X1: _avoid_brand_crop(
                source_size, planned[crop_plan.CROP_1X1], brand_boxes,
                crop_plan.RATIO_1X1),
            crop_plan.CROP_3X4: _avoid_brand_crop(
                source_size, planned[crop_plan.CROP_3X4], brand_boxes,
                crop_plan.RATIO_3X4),
        }

    for attempt in range(2):
        img1, img2 = _render_detail_crops(
            crop_source, current, detail_subject, detail_rgb, detail_padding,
            trusted=trusted)
        p1 = check_dir / "preview_1x1.jpg"
        p2 = check_dir / "preview_3x4.jpg"
        _save_jpeg(img1, p1, quality=88)
        _save_jpeg(img2, p2, quality=88)
        # 视觉调用的工作目录用 crop_dir：提示词里的源图路径 preview_rel 相对它解析，
        # 预览图放在其 check/ 子目录下，确保质检时能同时看到原图与候选成品
        prompt = (template.replace("{{kind}}", "细节图")
                  .replace("{{source}}", preview_rel)
                  .replace("{{preview_1x1}}", "check/preview_1x1.jpg")
                  .replace("{{preview_3x4}}", "check/preview_3x4.jpg"))
        images = [str(crop_dir / preview_rel), str(p1), str(p2)]
        try:
            output = _vision_call(vision_fn, prompt, images, crop_dir)
            ok, issues, fixes = crop_plan.parse_crop_check(output, aspect=aspect)
        except (DailyLimitReached, DoubaoOccupied):
            raise
        except RuntimeError as exc:
            if "额度用尽" in str(exc):
                raise
            return current, trusted
        except (crop_plan.CropPlanError, ValueError, OSError):
            return current, trusted
        if ok:
            return current, trusted
        updated = dict(current)
        changed = False
        fixed_keys = set()
        for key, fixed in fixes.items():
            if key in updated:
                fixed_keys.add(key)
                if not _same_crop_box(updated[key], fixed):
                    updated[key] = fixed
                    changed = True
        if changed:
            updated = avoid(updated)
            if all(_same_crop_box(current[key], updated[key]) for key in current):
                return current, trusted
            current = updated
            trusted |= fixed_keys
            continue
        if attempt == 1 or not issues:
            return current, trusted
        feedback = (crop_prompt + "\n\n## 裁切质检反馈（必须修正）\n"
                    + "\n".join(f"- {text}" for text in issues[:6]))
        try:
            replanned_raw = _vision_call(
                vision_fn, feedback, [str(crop_dir / preview_rel)], crop_dir)
            replanned = crop_plan.parse_plan(
                replanned_raw, need_3x4=True, aspect=aspect,
                align_3x4=True, min_area=crop_plan.MIN_AREA)
        except (DailyLimitReached, DoubaoOccupied):
            raise
        except RuntimeError as exc:
            if "额度用尽" in str(exc):
                raise
            return current, trusted
        except (crop_plan.CropPlanError, ValueError, OSError):
            return current, trusted
        replanned = avoid({key: replanned[key]
                           for key in current if key in replanned})
        if (len(replanned) != len(current)
                or all(_same_crop_box(current[key], replanned[key])
                       for key in current)):
            return current, trusted
        current = replanned
        trusted |= set(replanned)
    return current, trusted


def _avoid_brand_crop(size: tuple[int, int], box: crop_plan.CropBox,
                      brand_boxes, ratio: float) -> crop_plan.CropBox:
    """细节图裁切避开品牌商标：原框已避开则不动，否则平移或收紧取景。"""
    left, top, right, bottom = box.pixel_box(*size)
    fixed = brands.avoid_crop_box(
        size, brand_boxes, ratio=ratio, preferred_box=(left, top, right, bottom))
    l, t, r, b = fixed
    return crop_plan.CropBox(l / size[0], t / size[1],
                             (r - l) / size[0], (b - t) / size[1])


def _preplanned_brand_crops(job: _Job, size: tuple[int, int]):
    """裁切规划失败时使用品牌识别阶段预生成的构图框，按裁切源图尺寸校正画幅比例。"""
    if job.kind != "detail" or not job.brand_crops:
        return None
    out = {}
    for key, ratio in ((crop_plan.CROP_1X1, crop_plan.RATIO_1X1),
                       (crop_plan.CROP_3X4, crop_plan.RATIO_3X4)):
        raw = job.brand_crops.get(key)
        if not raw or len(raw) < 4:
            return None
        try:
            out[key] = crop_plan.normalize_box(
                raw, ratio, aspect=size[0] / size[1])
        except (TypeError, ValueError):
            return None
    return out


def _brand_detail_original(job: _Job) -> Image.Image | None:
    """品牌规避命中的细节图直接基于原图裁切，返回原图 RGB；读取失败返回 None。"""
    if job.kind != "detail" or not job.brand_boxes:
        return None
    try:
        with imaging.open_upright(job.original) as img:
            return img.convert("RGB")
    except (OSError, ValueError):
        return None


def _run_job(job: _Job, *, vdir: Path, work_dir: Path, selection: Selection,
             rules: dict, generate_fn: GenerateFn, vision_fn: VisionFn,
             feedback: str, root: Path, detail_bg: str,
             detail_padding: tuple[int, int], verify_rules: dict) -> _Outcome:
    template = prompt_store.seedream_template(root, selection.category)
    base_prompt = seedream.build_prompt(
        template, part=job.label, kind=job.kind,
        has_background=job.has_background, iron=job.variant == "iron",
        color=job.color, detail_bg=detail_bg,
        base_color=job.base_color, shape_ref=job.shape_ref is not None)
    tone = _tone_rule(rules)
    rgb, verdict, reason, attempt_reasons = _generate_candidate(
        job, base_prompt=base_prompt, feedback=feedback, root=root,
        selection=selection, work_dir=work_dir, tone=tone,
        generate_fn=generate_fn, detail_bg=detail_bg,
        verify_rules=verify_rules, vision_fn=vision_fn)
    if rgb is None:
        return _failure(job, "generate", reason, MAX_GENERATIONS,
                        verdict=verdict or _failure_verdict("visual", reason),
                        attempt_reasons=attempt_reasons)

    # 原比例归档单独超分；此图只用于 uncropped 落盘，不参与下面的裁切
    uncropped_filename = (main_uncropped_name(job.name)
                          if job.kind == "main" else job.name)
    uncropped_target = vdir / UNCROPPED_DIR / uncropped_filename
    uncropped_asset: RefinedAsset | None = None
    uncropped_error = ""
    try:
        uncropped_img = upscale.upscale(rgb, TARGET_LONG_EDGE)
        _save_by_suffix(uncropped_img, uncropped_target)
    except Exception as exc:
        uncropped_target.unlink(missing_ok=True)
        uncropped_error = f"原比例超分校验失败：{exc}"
    else:
        uncropped_verdict = verify.verify_uncropped(uncropped_target)
        if not uncropped_verdict.passed:
            uncropped_target.unlink(missing_ok=True)
            detail = "；".join(r.detail for r in uncropped_verdict.results
                               if r.passed is False)
            uncropped_error = f"原比例超分校验失败：{detail}"
        else:
            uncropped_asset = _job_asset(job, "uncropped", uncropped_target)
    base_assets = [uncropped_asset] if uncropped_asset is not None else []

    # 裁切规划：基于裁切源图缩出 1280 预览。品牌规避命中的细节图从原图缩预览并
    # 在原图上全分辨率裁切，避免生成图裁切后再放大导致画质模糊
    brand_original = _brand_detail_original(job)
    crop_source = brand_original if brand_original is not None else rgb
    tag = job.stem
    crop_dir = work_dir / "crop" / _sanitize(tag)
    preview = crop_source.copy()
    preview.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
    if brand_original is not None:
        preview = crop_plan.mark_brand_boxes(preview, job.brand_boxes)
    preview_rel = "in/原图比例.jpg"
    _save_jpeg(preview, crop_dir / preview_rel, quality=90)
    crop_template = prompt_store.read(root, "crop_plan.md")
    crop_prompt = crop_plan.build_prompt(
        crop_template, job.label, preview_rel, brand_boxes=job.brand_boxes)
    boxes = None
    crop_error: Exception | None = None
    for _ in range(2):
        output = _vision_call(vision_fn, crop_prompt,
                              [str(crop_dir / preview_rel)], crop_dir)
        try:
            boxes = crop_plan.parse_plan(
                output, need_3x4=(job.kind != "wash"),
                aspect=crop_source.width / crop_source.height,
                align_3x4=(job.kind == "detail"),
                min_area=(crop_plan.BRAND_AVOID_MIN_AREA
                          if job.brand_boxes else crop_plan.MIN_AREA))
            break
        except crop_plan.CropPlanError as exc:
            crop_error = exc
    if boxes is None:
        boxes = _preplanned_brand_crops(job, crop_source.size)
    if boxes is None:
        reason = f"裁切规划失败：{crop_error}"
        if uncropped_error:
            reason = f"{uncropped_error}；{reason}"
        return _failure(job, "crop", reason, 1, assets=base_assets,
                        uncropped_failed=bool(uncropped_error))

    written: list[Path] = []
    assets: list[RefinedAsset] = list(base_assets)
    try:
        if job.kind == "main":
            subject = imaging.subject_bbox(rgb)
            stem_name = f"{job.stem}.png"
            target = vdir / REFINED_DIR / stem_name
            if not target.parent.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
            img1 = _subject_crop(
                rgb, boxes[crop_plan.CROP_1X1], MAIN_CANVAS, subject)
            if img1.mode != "RGBA":
                img1 = img1.convert("RGBA")
            img1 = imaging.sharpen_alpha_edges(img1)
            img1.save(target, "PNG", dpi=(300, 300))
            written.append(target)
            _require_format(target, MAIN_CANVAS, (".png",), alpha=True)
            tall_target = vdir / REFINED_DIR / MAIN_3X4_DIR / stem_name
            if not tall_target.parent.exists():
                tall_target.parent.mkdir(parents=True, exist_ok=True)
            img2 = _subject_crop(
                rgb, boxes[crop_plan.CROP_3X4], MAIN_3X4_CANVAS, subject)
            if img2.mode != "RGBA":
                img2 = img2.convert("RGBA")
            img2 = imaging.sharpen_alpha_edges(img2)
            img2.save(tall_target, "PNG", dpi=(300, 300))
            written.append(tall_target)
            _require_format(tall_target, MAIN_3X4_CANVAS, (".png",), alpha=True)
            assets.append(_job_asset(job, "main", target))
            assets.append(_job_asset(job, "main3x4", tall_target))
        elif job.kind == "detail":
            if job.brand_boxes:
                boxes = {
                    crop_plan.CROP_1X1: _avoid_brand_crop(
                        crop_source.size, boxes[crop_plan.CROP_1X1], job.brand_boxes,
                        crop_plan.RATIO_1X1),
                    crop_plan.CROP_3X4: _avoid_brand_crop(
                        crop_source.size, boxes[crop_plan.CROP_3X4], job.brand_boxes,
                        crop_plan.RATIO_3X4),
                }
            detail_subject = None
            detail_rgb = _detail_rgb(detail_bg)
            if not job.brand_boxes:
                # 没有品牌硬避让时围绕模型框中心取原图内比例精确的最大裁切框，
                # 尽量多保留原图内容、避免把局部过度放大
                boxes = {
                    crop_plan.CROP_1X1: crop_plan.maximize_box(
                        boxes[crop_plan.CROP_1X1], crop_source.size,
                        crop_plan.RATIO_1X1),
                    crop_plan.CROP_3X4: crop_plan.maximize_box(
                        boxes[crop_plan.CROP_3X4], crop_source.size,
                        crop_plan.RATIO_3X4),
                }
            if job.has_background and not job.brand_boxes:
                detail_subject = imaging.foreground_bbox(
                    crop_source, bg_color=detail_rgb)
            trusted: set[str] = set()
            if job.has_background:
                boxes, trusted = _check_detail_crops(
                    crop_source, boxes, detail_subject, detail_rgb,
                    detail_padding, crop_dir, preview_rel, crop_prompt,
                    vision_fn, root, brand_boxes=job.brand_boxes)
                if job.brand_boxes:
                    boxes = {
                        crop_plan.CROP_1X1: _avoid_brand_crop(
                            crop_source.size, boxes[crop_plan.CROP_1X1],
                            job.brand_boxes, crop_plan.RATIO_1X1),
                        crop_plan.CROP_3X4: _avoid_brand_crop(
                            crop_source.size, boxes[crop_plan.CROP_3X4],
                            job.brand_boxes, crop_plan.RATIO_3X4),
                    }
            img1, img2 = _render_detail_crops(
                crop_source, boxes, detail_subject, detail_rgb, detail_padding,
                trusted=trusted)
            target = vdir / REFINED_DIR / f"{job.stem}.jpg"
            _save_jpeg(img1, target)
            written.append(target)
            _require_format(target, DETAIL_CANVAS, (".jpg",))
            tall_target = vdir / DETAIL_3X4_DIR / f"{job.stem}.jpg"
            _save_jpeg(img2, tall_target)
            written.append(tall_target)
            _require_format(tall_target, DETAIL_3X4_CANVAS, (".jpg",))
            assets.append(_job_asset(job, "detail", target))
            assets.append(_job_asset(job, "detail3x4", tall_target))
        else:
            cropped = crop_plan.crop_raw(rgb, boxes[crop_plan.CROP_1X1])
            if max(cropped.size) < WASH_CANVAS:
                cropped = upscale.upscale(cropped, WASH_CANVAS)
            target = vdir / REFINED_DIR / f"{job.stem}.jpg"
            target.parent.mkdir(parents=True, exist_ok=True)
            _wash_jpg(cropped, target)
            written.append(target)
            _require_format(target, (WASH_CANVAS, WASH_CANVAS), (".jpg",))
            assets.append(_job_asset(job, "wash", target))
    except Exception as exc:
        for path in written:
            path.unlink(missing_ok=True)
        reason = f"裁切/后处理失败：{exc}"
        if uncropped_error:
            reason = f"{uncropped_error}；{reason}"
        return _failure(job, "crop", reason, 1, assets=base_assets,
                        uncropped_failed=bool(uncropped_error))
    if uncropped_error:
        return _failure(job, "crop", uncropped_error, 1, assets=assets,
                        uncropped_failed=True)
    return _Outcome(assets=assets, verdict=(job.name, verdict))


def plan_items(selection: Selection, variants: tuple[str, ...] = ("iron",)) -> list[str]:
    groups = _groups(selection)

    def unique(values: list[str]) -> list[str]:
        return list(dict.fromkeys(values))

    items: list[str] = []
    for group in groups:
        if group.main:
            for variant in variants:
                label = variant_label(variant)
                items.append(f"主图-{group.name}-{label}" if group.name
                             else f"主图-{label}")
    for index, _name in enumerate(selection.details, start=1):
        for variant in variants:
            items.append(f"细节图-{index}-{variant_label(variant)}")
    for index, _name in enumerate(_wash_names(selection), start=1):
        for variant in variants:
            items.append(f"水洗标-{index}-{variant_label(variant)}")
    return unique(items)


def _primary_name(selection: Selection, groups: list) -> str:
    primary = selection.primary_color or (groups[0].name if groups else "")
    if groups and primary not in {g.name for g in groups}:
        primary = groups[0].name
    return primary


def _existing_assets(job: _Job, vdir: Path) -> list[RefinedAsset] | None:
    """磁盘上该作业的完整成品资产；缺任一文件或不可读返回 None。"""
    if job.kind == "main":
        pairs = [
            ("uncropped", vdir / UNCROPPED_DIR / main_uncropped_name(job.name)),
            ("main", vdir / REFINED_DIR / f"{job.stem}.png"),
            ("main3x4", vdir / REFINED_DIR / MAIN_3X4_DIR / f"{job.stem}.png"),
        ]
    elif job.kind == "detail":
        pairs = [
            ("uncropped", vdir / UNCROPPED_DIR / job.name),
            ("detail", vdir / REFINED_DIR / f"{job.stem}.jpg"),
            ("detail3x4", vdir / DETAIL_3X4_DIR / f"{job.stem}.jpg"),
        ]
    else:
        pairs = [
            ("uncropped", vdir / UNCROPPED_DIR / job.name),
            ("wash", vdir / REFINED_DIR / f"{job.stem}.jpg"),
        ]
    if not all(path.is_file() and _usable_image(path) for _, path in pairs):
        return None
    return [_job_asset(job, kind, path) for kind, path in pairs]


def _asset_key(asset: RefinedAsset) -> tuple:
    return (asset.kind, asset.variant, asset.color, asset.index,
            asset.original, asset.purpose)


def _ticker(progress: Callable[[int, int, str], None] | None, total: int):
    lock = Lock()
    state = {"done": 0}

    def tick(current: str) -> None:
        if progress is None:
            return
        with lock:
            state["done"] += 1
            done = state["done"]
        progress(done, total, current)

    return tick


def _execute_batch(pairs: list[tuple[int, _Job]], *, tick, parallel: int,
                   worker_kwargs: dict) -> dict[int, _Outcome]:
    """并发执行一批作业；按声明顺序返回，不因任何一张图失败抛出普通异常。"""
    if not pairs:
        return {}
    stop = Event()
    results: dict[int, _Outcome] = {}

    def one(idx: int, job: _Job) -> None:
        if stop.is_set():
            return
        try:
            outcome = _run_job(job, **worker_kwargs)
        except Exception:
            stop.set()
            raise
        results[idx] = outcome
        tick(job.stem)

    workers = max(1, min(max(1, int(parallel)), len(pairs)))
    if workers == 1:
        for idx, job in pairs:
            if stop.is_set():
                break
            one(idx, job)
        return results
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, idx, job) for idx, job in pairs]
        try:
            for future in futures:
                future.result()
        except Exception:
            stop.set()
            for future in futures:
                future.cancel()
            raise
    return results


def _read_failure_list(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _main_job_of(all_jobs: list[_Job], variant: str, color: str) -> _Job | None:
    for job in all_jobs:
        if job.kind == "main" and job.variant == variant and job.color == color:
            return job
    return None


def _record_derive_failure(job: _Job, prefix: str, exc: Exception, *,
                           assets: list[RefinedAsset], verdicts: list,
                           failures: list[dict], combo: bool) -> None:
    reason = f"{prefix}：{exc}"
    kill: set[Path] = set()
    for asset in assets:
        path = Path(asset.path)
        if asset.variant != job.variant:
            continue
        if asset.kind in {"main", "main3x4"} and asset.color == job.color:
            kill.add(path)
        elif asset.kind in {"white", "spec"} and asset.color == job.color:
            kill.add(path)
        elif combo and asset.kind == "combo":
            kill.add(path)
    for path in kill:
        path.unlink(missing_ok=True)
    assets[:] = [a for a in assets if Path(a.path) not in kill]
    failures[:] = [f for f in failures if f.get("file") != job.name]
    failures.append({
        "file": job.name,
        "variant": job.variant,
        "key": job.key,
        "stage": "crop",
        "reason": reason,
        "attempts": 1,
    })
    for index, (name, _verdict) in enumerate(verdicts):
        if name == job.name:
            verdicts[index] = (job.name, _failure_verdict("crop", reason))


def _combo_3x4(source: Path, target: Path) -> None:
    """组合图 3:4：1:1 组合图按旧规则居中放进 900×1200 透明画布（不切画面主体）。"""
    with Image.open(source) as img:
        rgba = img.convert("RGBA")
    width, height = rgba.size
    crop_w = max(1, round(height * 0.75))
    box = rgba.getchannel("A").getbbox() or (0, 0, width, height)
    left, right = box[0], box[2]
    subject_w = right - left
    if crop_w >= width:
        canvas = Image.new("RGBA", (crop_w, height), (255, 255, 255, 0))
        canvas.paste(rgba, ((crop_w - width) // 2, 0))
    elif subject_w > crop_w:
        scale = crop_w / subject_w
        scaled = rgba.resize((max(1, round(width * scale)),
                              max(1, round(height * scale))), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (crop_w, height), (255, 255, 255, 0))
        canvas.paste(scaled, ((crop_w - scaled.width) // 2,
                              (height - scaled.height) // 2))
    else:
        center = (left + right) // 2
        x0 = min(max(center - crop_w // 2, 0), width - crop_w)
        canvas = rgba.crop((x0, 0, x0 + crop_w, height))
    target.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(target, "PNG", dpi=(300, 300))


def _derive(vdir: Path, variants: tuple[str, ...], multi: bool, groups: list,
            primary: str, assets: list[RefinedAsset], verdicts: list,
            failures: list[dict], all_jobs: list[_Job]) -> None:
    refined = vdir / REFINED_DIR
    dead: set[tuple[str, str]] = set()

    def source_for(variant: str, color: str):
        if (variant, color) in dead:
            return None
        for asset in assets:
            if asset.kind == "main" and asset.variant == variant and asset.color == color:
                return asset.path
        return None

    def fail(variant: str, color: str, prefix: str, exc: Exception, target: Path,
             combo: bool = False) -> None:
        target.unlink(missing_ok=True)
        dead.add((variant, color))
        job = _main_job_of(all_jobs, variant, color)
        if job is None:
            return
        _record_derive_failure(job, prefix, exc, assets=assets, verdicts=verdicts,
                               failures=failures, combo=combo)

    for variant in variants:
        source = source_for(variant, primary)
        if source is None:
            continue
        target = refined / f"白底图-{variant_label(variant)}.png"
        try:
            with Image.open(source) as img:
                _white_png(img.convert("RGBA"), target)
            assets.append(RefinedAsset("white", variant, target, str(source), primary))
        except Exception as exc:
            fail(variant, primary, "白底图生成失败", exc, target)

    for group in groups:
        for variant in variants:
            source = source_for(variant, group.name)
            if source is None:
                continue
            stem = (f"规格图-{group.name}-{variant_label(variant)}"
                    if multi and group.name
                    else f"规格图-{variant_label(variant)}")
            target = refined / f"{stem}.jpg"
            try:
                with Image.open(source) as img:
                    _spec_jpg(img.convert("RGBA"), target)
                assets.append(RefinedAsset("spec", variant, target, str(source),
                                           group.name))
            except Exception as exc:
                fail(variant, group.name, "规格图生成失败", exc, target)

    if multi:
        for variant in variants:
            sources = [source_for(variant, group.name) for group in groups]
            target = refined / f"主图-组合-{variant_label(variant)}.png"
            tall = refined / MAIN_3X4_DIR / target.name
            if not all(sources):
                target.unlink(missing_ok=True)
                tall.unlink(missing_ok=True)
                continue
            try:
                images = []
                for path in sources:
                    with Image.open(path) as img:
                        images.append(img.convert("RGBA"))
                _combo_png(images, target)
                _combo_3x4(target, tall)
                for path, canvas in ((target, (1200, 1200)),
                                     (tall, (900, 1200))):
                    _require_format(path, canvas, (".png",), alpha=True)
                    with Image.open(path) as img:
                        if not imaging.has_real_alpha(img):
                            raise ValueError(f"{path.name} 背景不是透明底")
                assets.append(RefinedAsset("combo", variant, target, "", ""))
            except Exception as exc:
                tall.unlink(missing_ok=True)
                fail(variant, primary, "组合图生成失败", exc, target, combo=True)


def generate(original_root: Path, selection: Selection, vdir: Path, work_dir: Path,
             cfg: DoubaoConfig, rules: dict, *, generate_fn: GenerateFn,
             vision_fn: VisionFn, feedback: str = "", only: list[str] | None = None,
             variants: tuple[str, ...] = ("iron",),
             prompts_root: Path | None = None,
             progress: Callable[[int, int, str], None] | None = None,
             reuse: bool = False, detail_bg: str = "#EFEFEF",
             detail_padding: tuple[int, int] = (10, 10),
             brand_avoid: dict[str, BrandHit] | None = None,
             verify_rules: dict | None = None) -> RefineResult:
    vdir = Path(vdir)
    work_dir = Path(work_dir)
    original_root = Path(original_root)
    root = Path(prompts_root) if prompts_root else prompt_store.root_of(cfg)
    verify_rules = dict(verify_rules or {})
    all_jobs = _build_jobs(selection, variants, original_root, vdir, brand_avoid)
    groups = _groups(selection)
    primary = _primary_name(selection, groups)
    multi = bool(selection.multi_color and len(groups) > 1)
    primary_main_name = next(
        (Path(g.main).name for g in groups if g.name == primary and g.main), "")
    selected = None if only is None else {Path(n).name for n in only}
    jobs = [job for job in all_jobs
            if selected is None or job.name in selected]
    total = len(jobs)
    tick = _ticker(progress, total)
    if progress is not None:
        progress(0, total, "")

    outcomes: dict[int, _Outcome] = {}
    pending: list[tuple[int, _Job]] = []
    for idx, job in enumerate(jobs):
        if reuse:
            existing = _existing_assets(job, vdir)
            if existing is not None:
                outcomes[idx] = _Outcome(
                    assets=existing,
                    verdict=(job.name, verify.Verdict(True, [], [], [])))
                tick(job.stem)
                continue
        pending.append((idx, job))

    worker_kwargs = dict(
        vdir=vdir, work_dir=work_dir, selection=selection, rules=rules,
        generate_fn=generate_fn, vision_fn=vision_fn, feedback=feedback,
        root=root, detail_bg=detail_bg, detail_padding=detail_padding,
        verify_rules=verify_rules)
    parallel = _parallel_tasks(cfg)
    stage1 = [(idx, job) for idx, job in pending if job.stage == 1]
    stage2 = [(idx, job) for idx, job in pending if job.stage != 1]
    outcomes.update(_execute_batch(stage1, tick=tick, parallel=parallel,
                                   worker_kwargs=worker_kwargs))
    notes: list[str] = []
    if stage2:
        ref = (vdir / UNCROPPED_DIR / main_uncropped_name(primary_main_name)
               if primary_main_name else None)
        if ref is not None and ref.is_file():
            for _, job in stage2:
                job.shape_ref = ref
                job.visual_ref = ref
        else:
            for _, job in stage2:
                job.shape_ref = None
                job.visual_ref = None
            notes.append("主推色主图未通过，非主推色主图已降级为无版型参考生成")
        outcomes.update(_execute_batch(stage2, tick=tick, parallel=parallel,
                                       worker_kwargs=worker_kwargs))

    current_failures: list[dict] = []
    for idx in range(len(jobs)):
        outcome = outcomes.get(idx)
        if outcome is not None and outcome.failure is not None:
            current_failures.append(outcome.failure)

    scope = {job.name for job in jobs}
    full_rerun = only is None and not reuse
    if full_rerun:
        final_failures = current_failures
    else:
        by_file: dict = {}
        for item in _read_failure_list(vdir / FAILURES_FILE):
            if item.get("file") not in scope:
                by_file[item.get("file")] = item
        for item in current_failures:
            by_file[item["file"]] = item
        final_failures = list(by_file.values())

    failed_files = {item.get("file") for item in final_failures}
    executed = {id(jobs[idx]): outcomes[idx]
                for idx in range(len(jobs)) if idx in outcomes}
    assets: list[RefinedAsset] = []
    verdicts: list = []
    have: set[tuple] = set()
    for job in all_jobs:
        outcome = executed.get(id(job))
        if outcome is not None:
            job_assets = outcome.assets
            if outcome.verdict is not None:
                verdicts.append(outcome.verdict)
        else:
            job_assets = ([] if job.name in failed_files
                          else (_existing_assets(job, vdir) or []))
            if job_assets:
                verdicts.append((job.name, verify.Verdict(True, [], [], [])))
        for asset in job_assets:
            key = _asset_key(asset)
            if key in have:
                continue
            have.add(key)
            assets.append(asset)

    _derive(vdir, variants, multi, groups, primary, assets, verdicts,
            final_failures, all_jobs)
    notes = list(dict.fromkeys(notes))

    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / FAILURES_FILE).write_text(
        json.dumps(final_failures, ensure_ascii=False, indent=2),
        encoding="utf-8")
    if notes:
        (vdir / NOTES_FILE).write_text(
            json.dumps(notes, ensure_ascii=False, indent=2), encoding="utf-8")
    elif full_rerun:
        (vdir / NOTES_FILE).unlink(missing_ok=True)
    (vdir / MARKER).write_text("1", encoding="utf-8")
    return RefineResult(
        main_png=next((a.path for a in assets if a.kind == "main"), None),
        detail_jpgs=[a.path for a in assets if a.kind == "detail"],
        failures=final_failures,
        assets=assets,
        verdicts=verdicts,
        notes=notes,
    )
