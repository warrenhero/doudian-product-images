"""原图同比例不裁剪版本：Seedream 最高像素输出 + 内置超分到 4K。

每张参与优化的原图（每色主图、细节图、水洗标）各调用一次 Seedream，提示词要求
保持原图宽高比与取景范围，不裁切、不扩画幅；代码不对模型输出比例做硬性拦截。
生成后用内置 ESPCN 超分到长边 4096，按原文件名落盘，供归档到
03_成图/00_新建文件夹/，后续继续走统一验收与视觉自检流程。
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Event, Lock
from typing import Callable

from PIL import Image

from pipeline import imaging, seedream, upscale
from pipeline import prompts as prompt_store
from pipeline.brands import BrandHit
from pipeline.config import DoubaoConfig
from pipeline.doubao import DailyLimitReached, RunResult, run_task
from pipeline.refine import (RefineResult, RefinedAsset, _anchor_color, _groups,
                             _occupied_reason, _parallel_tasks, _tone_rule,
                             _usable_image, _wash_names)
from pipeline.select import Selection

TARGET_LONG_EDGE = 4096
SUBDIR = "uncropped"

RunFn = Callable[..., RunResult]


@dataclass
class _Job:
    kind: str
    label: str
    variant: str
    name: str
    target: Path
    run: Callable[[], RefinedAsset]
    color: str = ""
    index: int = 0
    has_background: bool = True
    brand_avoid: bool = False
    stage: int = 1
    asset: RefinedAsset | None = None
    failure: dict | None = None


def _save_image(img: Image.Image, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.suffix.lower() == ".png":
        img.save(target, "PNG", dpi=(300, 300))
    else:
        img.save(target, "JPEG", quality=95, dpi=(300, 300))


def _process_product(product: Path, original: Path, target: Path,
                     tone: dict, *, anchor: bool = True,
                     subject_only: bool = True) -> None:
    """颜色锚定后用内置超分拉到 4K 并按原后缀保存；不按比例拦截模型输出。"""
    try:
        with Image.open(product) as img:
            img.load()
            rgb = img.convert("RGB")
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"无法读取 Seedream 输出：{exc}") from exc
    if anchor:
        rgb = _anchor_color(rgb, original, subject_only=subject_only, tone=tone)
    rgb = upscale.upscale(rgb, TARGET_LONG_EDGE)
    _save_image(rgb, target)


def _job_main(original: Path, name: str, work_dir: Path, cfg: DoubaoConfig,
              run_fn: RunFn, template: str, feedback: str, variant: str,
              color: str, target: Path, tone: dict,
              reference: Path | None = None,
              shape_reference: Path | None = None,
              base_color: str = "") -> RefinedAsset:
    ref = reference if reference and Path(reference).is_file() else None
    shape = shape_reference if shape_reference and Path(shape_reference).is_file() else None
    prompt = seedream.build_prompt(
        template, part="主图", kind="main", has_background=True,
        iron=variant == "iron", color=color, uncropped=True,
        consistency_ref=ref is not None,
        shape_ref=shape is not None,
        base_color=base_color if shape is not None else "")
    if feedback:
        prompt += f"\n\n## 上次未通过的原因（请针对性修正）\n{feedback}\n"
    tag = f"full-main-{color or 'single'}-{variant}"
    product = seedream.generate(
        original / name, work_dir, prompt, cfg, run_fn, tag,
        reference=ref, shape_reference=shape)
    _process_product(product, original / name, target, tone,
                     anchor=True, subject_only=True)
    return RefinedAsset(SUBDIR, variant, target, name, color, purpose="main")


def _job_detail(original: Path, name: str, work_dir: Path, cfg: DoubaoConfig,
                run_fn: RunFn, template: str, feedback: str, variant: str,
                index: int, target: Path, has_background: bool,
                detail_bg: str, tone: dict,
                brand_hit: BrandHit | None = None,
                reference: Path | None = None) -> RefinedAsset:
    avoid = bool(brand_hit)
    ref = reference if reference and Path(reference).is_file() else None
    prompt = seedream.build_prompt(
        template, part="细节图", kind="detail", has_background=has_background,
        iron=variant == "iron", detail_bg=detail_bg,
        brand_avoid="prompt" if avoid else "", uncropped=True,
        consistency_ref=ref is not None)
    if feedback:
        prompt += f"\n\n## 上次未通过的原因（请针对性修正）\n{feedback}\n"
    tag = f"full-detail-{index}-{variant}"
    # 不裁切、不旋转参考图（含品牌避让）与普通细节图链路不同，原图直接送入
    product = seedream.generate(original / name, work_dir, prompt, cfg, run_fn, tag,
                                reference=ref)
    _process_product(product, original / name, target, tone,
                     anchor=True, subject_only=has_background)
    return RefinedAsset(SUBDIR, variant, target, name, "", index,
                        has_background=has_background, brand_avoid=avoid,
                        purpose="detail")


def _job_wash(original: Path, name: str, work_dir: Path, cfg: DoubaoConfig,
              run_fn: RunFn, template: str, feedback: str, variant: str,
              index: int, target: Path, tone: dict,
              reference: Path | None = None) -> RefinedAsset:
    ref = reference if reference and Path(reference).is_file() else None
    prompt = seedream.build_prompt(
        template, part="水洗标", kind="wash", has_background=True,
        iron=False, uncropped=True, consistency_ref=ref is not None)
    if feedback:
        prompt += f"\n\n## 上次未通过的原因（请针对性修正）\n{feedback}\n"
    tag = f"full-wash-{index}-{variant}"
    product = seedream.generate(original / name, work_dir, prompt, cfg, run_fn, tag,
                                reference=ref)
    _process_product(product, original / name, target, tone,
                     anchor=False)
    return RefinedAsset(SUBDIR, variant, target, name, "", index, purpose="wash")


def plan_items(selection: Selection, only: list[str] | None = None) -> list[str]:
    """本次会调用 Seedream 的原图文件名，顺序为每色主图、细节图、水洗标。"""
    selected = None if only is None else {Path(n).name for n in only}
    names: list[str] = []
    for group in _groups(selection):
        if group.main:
            names.append(Path(group.main).name)
    names += [Path(name).name for name in selection.details]
    names += _wash_names(selection)
    out: list[str] = []
    for name in names:
        if name in out:
            continue
        if selected is None or name in selected:
            out.append(name)
    return out


def generate(original: Path, selection: Selection, out_dir: Path,
             work_dir: Path, cfg: DoubaoConfig, rules: dict,
             run_fn: RunFn = run_task, *, feedback: str = "",
             only: list[str] | None = None,
             variants: tuple[str, ...] = ("iron",),
             prompts_root: Path | None = None,
             progress: Callable[[int, int, str], None] | None = None,
             reuse: bool = False,
             detail_bg: str = "#EFEFEF",
             brand_avoid: dict[str, BrandHit] | None = None,
             refined: RefineResult | None = None) -> RefineResult:
    """为每张原图生成原图同比例不裁切成品，返回 RefineResult（kind=uncropped）。

    refined 为已落盘的普通 1:1 / 3:4 产物：主图/细节图/水洗标原比例版会把对应
    1:1 成品作为 `成品参考.jpg` 锁定材质、走线、部件与文字；多色非主推色主图
    使用主推色原比例成品作为 `版型参考.jpg`，保持各色版型一致。
    """
    original = Path(original)
    out_dir = Path(out_dir)
    work_dir = Path(work_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    variant = "iron" if "iron" in variants else (variants[0] if variants else "iron")
    template = prompt_store.seedream_template(
        Path(prompts_root or prompt_store.DEFAULT_ROOT), selection.category)
    tone = _tone_rule(rules)
    selected = None if only is None else {Path(n).name for n in only}
    avoid_map = {Path(k).name: v for k, v in (brand_avoid or {}).items()}
    ref_map: dict[tuple[str, str, str], Path] = {}
    for asset in (refined.assets if refined is not None else []):
        if asset.kind not in ("main", "detail", "wash") or not asset.original:
            continue
        path = Path(asset.path)
        if path.is_file():
            ref_map[(asset.kind, asset.variant, Path(asset.original).name)] = path

    def finished_ref(kind: str, name: str) -> Path | None:
        return ref_map.get((kind, variant, Path(name).name))

    def wanted(name: str) -> bool:
        return selected is None or Path(name).name in selected

    jobs: list[_Job] = []
    entries: list[tuple[str, str, str, int, bool, bool]] = []

    def entry(kind: str, name: str, color: str = "", index: int = 0,
              has_background: bool = True, brand_avoided: bool = False) -> None:
        entries.append((kind, Path(name).name, color, index, has_background,
                        brand_avoided))

    groups = _groups(selection)
    primary = selection.primary_color or (groups[0].name if groups else "")
    if groups and not any(group.name == primary for group in groups):
        primary = groups[0].name
    multi = bool(selection.multi_color and len(groups) > 1)
    primary_group = next((g for g in groups if g.name == primary), None)
    primary_main = (Path(primary_group.main).name
                    if primary_group is not None and primary_group.main else "")
    for group in groups:
        name = Path(group.main).name if group.main else ""
        if not name:
            continue
        entry("main", name, group.name, 0, True, False)
        if not wanted(name):
            continue
        target = out_dir / name
        stage = 2 if multi and group.name != primary else 1
        shape_ref = (out_dir / primary_main
                     if stage == 2 and primary_main else None)
        jobs.append(_Job(
            "main", "原图比例主图", variant, name, target,
            partial(_job_main, original, name, work_dir, cfg, run_fn, template,
                    feedback, variant, group.name, target, tone,
                    reference=finished_ref("main", name),
                    shape_reference=shape_ref,
                    base_color=primary if stage == 2 else ""),
            color=group.name, stage=stage))

    for index, raw_name in enumerate(selection.details, start=1):
        name = Path(raw_name).name
        has_background = bool(selection.has_background.get(name, True))
        hit = avoid_map.get(name)
        entry("detail", name, "", index, has_background, hit is not None)
        if not wanted(name):
            continue
        target = out_dir / name
        jobs.append(_Job(
            "detail", "原图比例细节图", variant, name, target,
            partial(_job_detail, original, name, work_dir, cfg, run_fn, template,
                    feedback, variant, index, target, has_background, detail_bg,
                    tone, brand_hit=hit, reference=finished_ref("detail", name)),
            index=index, has_background=has_background, brand_avoid=hit is not None))

    wash_names = _wash_names(selection)
    for index, name in enumerate(wash_names, start=1):
        entry("wash", name, "", index, True, False)
        if not wanted(name):
            continue
        target = out_dir / name
        jobs.append(_Job(
            "wash", "原图比例水洗标", variant, name, target,
            partial(_job_wash, original, name, work_dir, cfg, run_fn, template,
                    feedback, variant, index, target, tone,
                    reference=finished_ref("wash", name)),
            index=index))

    total = len(jobs)
    done = 0
    lock = Lock()
    limit_hit = Event()
    failures: list[dict] = []
    assets: list[RefinedAsset] = []

    def report(current: str) -> None:
        if progress is not None:
            with lock:
                progress(done, total, current)

    def finish() -> None:
        nonlocal done
        with lock:
            done += 1
            if progress is not None:
                progress(done, total, "")

    def execute(job: _Job, count: bool = True) -> None:
        if reuse and job.target.exists() and _usable_image(job.target):
            job.asset = RefinedAsset(
                SUBDIR, job.variant, job.target, job.name, job.color, job.index,
                has_background=job.has_background, brand_avoid=job.brand_avoid,
                purpose=job.kind)
            if count:
                finish()
            return
        job.asset = None
        job.failure = None
        if limit_hit.is_set():
            return
        report(job.name)
        try:
            job.asset = job.run()
        except DailyLimitReached:
            limit_hit.set()
            raise
        except Exception as exc:
            job.failure = {"file": job.name, "variant": job.variant,
                           "reason": f"{job.label}生成失败：{exc}"}
        finally:
            if count:
                finish()

    def run_batch(batch: list[_Job]) -> None:
        if not batch:
            return
        workers = min(_parallel_tasks(cfg), len(batch))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(execute, job) for job in batch]
            for future in futures:
                future.result()
        if limit_hit.is_set():
            raise DailyLimitReached("今天的出图次数已达上限")
        for job in batch:
            if job.failure is not None and _occupied_reason(job.failure.get("reason", "")):
                execute(job, count=False)

    report("")
    run_batch([job for job in jobs if job.stage == 1])
    run_batch([job for job in jobs if job.stage == 2])

    seen: set[tuple[str, str]] = set()
    for job in jobs:
        if job.asset is not None:
            assets.append(job.asset)
            seen.add((job.kind, job.name))
        if job.failure is not None:
            failures.append(job.failure)

    # 局部重跑/续跑：磁盘上已有但本次未重跑的原图成品回填，保证结果完整
    failed_names = {item["file"] for item in failures}
    for kind, name, color, index, has_background, brand_avoided in entries:
        if (kind, name) in seen or name in failed_names:
            continue
        path = out_dir / name
        if path.is_file():
            assets.append(RefinedAsset(
                SUBDIR, variant, path, name, color, index,
                has_background=has_background, brand_avoid=brand_avoided,
                purpose=kind))
            seen.add((kind, name))
    return RefineResult(None, [], failures, assets)
