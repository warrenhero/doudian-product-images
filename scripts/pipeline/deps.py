"""编排器外部依赖：Deps 签名、真实实现 build_deps，以及豆包调用辅助。

从 orchestrator.py 拆出，避免编排核心文件继续膨胀；orchestrator 仍重导出这些名字，
既有 `from pipeline.orchestrator import build_deps/Deps` 写法保持有效。
"""

from __future__ import annotations

import json
import shutil
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from pipeline import (audit, brands, classify, feishu, imaging, intake, layout,
                      refine, size_chart, staging, uncropped, verify, visual_verify)
from pipeline import prompts as prompt_store
from pipeline.config import Config
from pipeline.doubao import (DailyLimit, DailyLimitReached, _default_exec, command,
                             is_occupied, is_quota_exhausted,
                             is_service_unavailable, run_task)
from pipeline.refine import RefineResult
from pipeline.rules import load_rule
from pipeline.select import Selection, parse_selection, render_prompt
from pipeline.settle import input_root
from pipeline.state_paths import DAILY_LIMIT_FILE as _STATE_DAILY_LIMIT_FILE, state_file
from pipeline.verify import Verdict

ROOT = Path(__file__).resolve().parents[2]
OCCUPIED_ATTEMPTS = 3
OCCUPIED_WAIT_SECONDS = 10
DAILY_LIMIT_FILE = "daily_limit.json"  # 豆包每日出图计数，落在 staging.root 下


def batch_of(version: int) -> str:
    """批次号：<YYYYMMDD>-<两位版本号>。"""
    return f"{datetime.now():%Y%m%d}-{version:02d}"


def product_key(product_dir: Path) -> Path:
    """暂存目录的款键 <日期>/<款名>（spec §5.4），用于 staging、_work、_select 三处。"""
    product_dir = Path(product_dir)
    return Path(product_dir.parent.name) / product_dir.name


class DoubaoOccupied(RuntimeError):
    """豆包连续被占用、选图放弃；该款记 failed，原因 doubao_occupied，计入连续失败暂停。"""




def _fresh_dir(path: Path) -> Path:
    """每次调用都得到一个空目录，避免豆包产物串款或串版。"""
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    return path


def _failure_detail(output: str) -> str:
    """把 CLI 输出首行附在报错后，便于判断是暂时故障还是配置问题。"""
    line = next((ln.strip() for ln in (output or "").splitlines() if ln.strip()), "")
    return f"：{line[:200]}" if line else ""


def _exec_doubao(cmd: list[str], cwd: Path, timeout: int, remind: Callable[[], None],
                 stdin_text: str | None = None,
                 limit: DailyLimit | None = None) -> tuple[int, str]:
    """调用豆包；被占用或共享服务超时则等待 10 秒重试，共 3 次。

    被占用 3 次仍占用则提醒群并抛 DoubaoOccupied；共享服务超时 3 次仍失败则
    返回最后一次 (code, output)，由调用方报错（属暂时故障，不触发群提醒）。
    limit 非空时先取一个当日额度，今天的出图次数已用完则抛 DailyLimitReached。
    """
    if limit is not None and not limit.take():
        raise DailyLimitReached("今天的出图次数已达上限")
    for attempt in range(1, OCCUPIED_ATTEMPTS + 1):
        code, output = _default_exec(cmd, cwd, timeout, stdin_text)
        if is_service_unavailable(output):
            if attempt == OCCUPIED_ATTEMPTS:
                return code, output
        elif not is_occupied(output):
            return code, output
        if attempt < OCCUPIED_ATTEMPTS:
            time.sleep(OCCUPIED_WAIT_SECONDS)
            if limit is not None and not limit.take():
                raise DailyLimitReached("今天的出图次数已达上限")
    remind()
    raise DoubaoOccupied("豆包连续被占用")


@dataclass
class Deps:
    """编排器的外部依赖，真实实现见 build_deps，测试替换为桩。

    select_fn(product_dir, version) -> Selection（豆包占用由它内部重试，仍占用则抛 DoubaoOccupied）
    refine_fn(product_dir, selection, version, *, feedback, only, progress, reuse) -> RefineResult
        （逐图失败记入 failures，不抛；progress(done, total, current) 上报逐张进度；
          reuse 为真时复用已有成品，只补缺失的图）
    verify_main_fn(product, original, category) -> Verdict
    verify_detail_fn(product, original) -> Verdict
    layout_fn(refined, out_dir, category, material) -> list[Path]
    size_fn(product_dir, selection, out_dir) -> list[Path]
        （无尺码表返回 []；识别/渲染失败抛异常，由编排器记录后继续送审）
    archive_fn(staging_dir, product_dir, backup_dir, category) -> 任意（归档由它完成，不写 .status）
    notify_fn(card) -> message_id（发送卡片）
    run_doubao: 豆包执行函数，真实实现把它交给 refine/select 作为 run_fn；编排器本身不调用
    send_text_fn(text) -> message_id
    """

    select_fn: Callable[[Path, int], Selection]
    refine_fn: Callable[..., RefineResult]
    verify_main_fn: Callable[[Path, Path, str], Verdict]
    verify_detail_fn: Callable[[Path, Path], Verdict]
    layout_fn: Callable[[RefineResult, Path, str, str], list[Path]]
    archive_fn: Callable[[Path, Path, Path, str | None], object]
    notify_fn: Callable[[dict], str]
    run_doubao: Callable[..., object]
    send_text_fn: Callable[[str], str]
    archive_selected_fn: Callable[..., object] | None = None
    archive_finals_fn: Callable[..., object] | None = None
    size_fn: Callable[[Path, Selection, Path], list[Path]] | None = None
    visual_verify_fn: Callable[..., dict[str, str]] | None = None
    """visual_verify_fn(product_dir, selection, refined, work_dir, version) -> {原图文件: 问题描述}"""
    brand_fn: Callable[..., dict[str, brands.BrandHit]] | None = None
    """brand_fn(product_dir, selection, version) -> {细节原图文件名: 品牌命中}；未命中为空"""
    uncropped_fn: Callable[..., RefineResult] | None = None
    """uncropped_fn(product_dir, selection, version, *, feedback, only, progress, reuse,
    brand_avoid, refined) -> RefineResult：原图同比例不裁剪版本（03_成图/00_新建文件夹）"""


def build_deps(cfg: Config, rules_root: Path | None = None,
               prompts_root: Path | None = None,
               limit: DailyLimit | None = None) -> Deps:
    """真实依赖：cfg/rules 在此绑定，Orchestrator 只看到 Deps 的签名。

    limit 为豆包每日出图计数；不传时按 cfg 在暂存目录下新建，分类选图、尺码识别与
    精修生图共用同一个计数。rules_root/prompts_root 不传时按 cfg 取：规则随技能，
    提示词在工作区（客户可改）。
    """
    if limit is None:
        limit = DailyLimit(state_file(cfg, _STATE_DAILY_LIMIT_FILE),
                           cfg.doubao.daily_task_limit)
    rules_root = Path(rules_root or ROOT / "assets" / "rules")
    prompts_root = Path(prompts_root or prompt_store.root_of(cfg))
    # 升级上来的工作区可能还没有 prompts/：缺什么补什么，已改过的文件不覆盖
    try:
        prompt_store.ensure_prompts(prompts_root)
    except OSError as exc:  # 工作区不可写时退回技能默认模板，别让控制台起不来
        sys.stderr.write(f"提示词初始化失败，改用默认模板：{exc!r}\n")
        prompts_root = prompt_store.DEFAULT_ROOT

    def limited(work_dir: Path, prompt: str, doubao_cfg, *args, **kwargs):
        return run_task(work_dir, prompt, doubao_cfg, *args, limit=limit, **kwargs)
    select_rules = load_rule("select", rules_root)
    layout_rules = load_rule("layout", rules_root)
    size_rules = load_rule("size", rules_root)
    chat_id = cfg.feishu.chat_id
    lark_cli = cfg.feishu.lark_cli
    identity = getattr(cfg.feishu, "identity", "")

    def remind_occupied() -> None:
        try:
            feishu.send_text(chat_id, "豆包连续被占用，选图已放弃，请有人在豆包端释放后再处理",
                             lark_cli=lark_cli, identity=identity)
        except Exception as exc:
            sys.stderr.write(f"豆包占用提醒发送失败: {exc!r}\n")

    def select_fn(product_dir: Path, version: int) -> Selection:
        """前处理 + 分类选图：表格归类、缩略图、一次视觉调用、分类副本落盘。"""
        source = input_root(product_dir, cfg.input_dir)
        batch = batch_of(version)
        report = intake.run(product_dir, source, cfg.intake)
        audit.append(product_dir, batch, product_dir.name, "intake", {
            "tables": report.tables,
            "images": [{k: v for k, v in item.items() if k != "sha256"}
                       for item in report.images],
            "skipped": report.skipped,
        })
        if not report.images:
            raise RuntimeError("原始资料里没有可用的图片")

        thumbs = [Path(item["thumb"]) for item in report.images]
        work = _fresh_dir(Path(cfg.staging_root) / "_classify"
                          / product_key(product_dir) / f"v{version}")
        (work / "in").mkdir()
        for thumb in thumbs:
            shutil.copy2(thumb, work / "in" / thumb.name)

        inputs = [source / item["file"] for item in report.images]
        image_paths = {item["file"]: Path(item["thumb"]) for item in report.images}
        feedback = ""
        selection: Selection | None = None
        for attempt in range(1, 3):  # 校验失败重试 1 次，仍失败即报错（不猜）
            prompt = render_prompt(prompt_store.read(prompts_root, "classify.md"),
                                   thumbs, select_rules, feedback=feedback)
            code, output = _exec_doubao(command(work, cfg.doubao),
                                        work, cfg.doubao.timeout_seconds, remind_occupied,
                                        stdin_text=prompt, limit=limit)
            raw_path = work / f"classify-attempt-{attempt}.txt"
            raw_path.write_text(output, encoding="utf-8")
            if code != 0:
                raise RuntimeError(f"分类调用失败（code={code}）{_failure_detail(output)}")
            if is_quota_exhausted(output):
                raise RuntimeError("豆包额度用尽，分类无法完成")
            try:
                selection = parse_selection(output)
            except ValueError as exc:
                feedback = f"上次输出无法解析：{exc}"
                audit.append(product_dir, batch, product_dir.name, "classify_attempt", {
                    "attempt": attempt, "raw": str(raw_path), "error": feedback,
                })
                continue
            classify.canonicalize_selection(selection, inputs)
            rule = select_rules.get(selection.category) or {"details": [4, 7]}
            errors = classify.validate_classification(
                selection, inputs, rule, image_paths=image_paths)
            if not errors:
                feedback = ""
                break
            feedback = "；".join(errors)
            audit.append(product_dir, batch, product_dir.name, "classify_attempt", {
                "attempt": attempt, "raw": str(raw_path), "errors": errors,
                "main": selection.main, "details": selection.details,
                "category": selection.category,
            })
        if selection is None or feedback:
            raise RuntimeError(f"分类校验未通过：{feedback}")

        identified, classified = classify.materialize(
            product_dir, batch, selection, report, source)
        audit.append(product_dir, batch, product_dir.name, "materialize", {
            "identified": str(identified),
            "classify": {
                "main": selection.main,
                "details": selection.details,
                "category": selection.category,
                "material": selection.material,
                "multi_color": selection.multi_color,
                "primary_color": selection.primary_color,
                "colors": [{"name": c.name, "main": c.main} for c in selection.colors],
                "duplicates": selection.duplicates,
                "unknown": sorted(n for n, p in selection.purposes.items() if p == "unknown"),
            },
            "classified": classified,
        })
        return selection

    def brand_fn(product_dir: Path, selection: Selection,
                 version: int) -> dict[str, brands.BrandHit]:
        """品牌识别：把细节图与商标参考图交给豆包，只返回命中品牌的细节图。

        没有细节图或品牌库为空时直接返回 {}，不消耗豆包额度；输出无法解析时重试一次，
        仍失败抛 RuntimeError（宁可失败也不静默漏检而展示品牌标志）。
        """
        names = list(selection.details or [])
        if not names:
            return {}
        library = brands.load_library(brands.brands_dir_of(cfg))
        if not library:
            return {}
        source = input_root(product_dir, cfg.input_dir)
        work = _fresh_dir(Path(cfg.staging_root) / "_brands"
                          / product_key(product_dir) / f"v{version}")
        in_dir = work / "in"
        in_dir.mkdir(parents=True, exist_ok=True)
        images: list[tuple[str, str]] = []
        for index, name in enumerate(names, start=1):
            src = source / Path(name).name
            if not src.is_file():
                continue
            rel = f"in/detail-{index:02d}.jpg"
            try:
                with imaging.open_upright(src) as img:
                    rgb = img.convert("RGB")
                    rgb.thumbnail((1000, 1000))
                    rgb.save(work / rel, "JPEG", quality=90)
            except (OSError, ValueError):
                continue
            images.append((str(name), rel))
        if not images:
            return {}
        refs: dict[str, str] = {}
        for brand in library:
            if brand.image_path is None or not brand.image_path.is_file():
                continue
            rel = f"in/brand-{brand.id}.jpg"
            try:
                with imaging.open_upright(brand.image_path) as img:
                    rgb = img.convert("RGB")
                    rgb.thumbnail((800, 800))
                    rgb.save(work / rel, "JPEG", quality=92)
            except (OSError, ValueError):
                continue
            refs[brand.id] = rel
        base_prompt = brands.build_prompt(
            prompt_store.read(prompts_root, "brand_check.md"),
            library, images, refs)
        expected = [name for name, _ in images]
        feedback = ""
        hits: dict[str, brands.BrandHit] | None = None
        for attempt in range(1, 3):
            prompt = base_prompt
            if feedback:
                prompt += (f"\n\n## 上次输出无法解析\n{feedback}\n"
                           "请只输出要求的 JSON 对象，不要附加解释。\n")
            code, output = _exec_doubao(
                command(work, cfg.doubao), work, cfg.doubao.timeout_seconds,
                remind_occupied, stdin_text=prompt, limit=limit)
            (work / f"brand-attempt-{attempt}.txt").write_text(
                output or "", encoding="utf-8")
            if code != 0:
                raise RuntimeError(f"品牌识别调用失败（code={code}）{_failure_detail(output)}")
            if is_quota_exhausted(output):
                raise RuntimeError("豆包额度用尽，品牌识别无法完成")
            parsed = brands.parse_results(output, expected, library)
            if parsed is not None:
                hits = parsed
                break
            feedback = "输出不是包含 results 数组的 JSON"
        if hits is None:
            raise RuntimeError("品牌识别结果无法解析，请稍后重试或检查提示词模板")
        audit.append(product_dir, batch_of(version), product_dir.name, "brand_check", {
            "checked": expected,
            "matched": {name: hit.as_dict() for name, hit in hits.items()},
        })
        return hits

    def refine_fn(product_dir: Path, selection: Selection, version: int, *,
                  feedback: str | None = None, only: list[str] | None = None,
                  progress: Callable[[int, int, str], None] | None = None,
                  reuse: bool = False,
                  brand_avoid: dict[str, brands.BrandHit] | None = None) -> RefineResult:
        work = _fresh_dir(Path(cfg.staging_root) / "_work" / product_key(product_dir) / f"v{version}")
        if only is not None or reuse:
            # 部分重跑或续跑：把本版本已有成品带入工作目录，refine 只重做缺失/指定的图，
            # 其余由 add_existing 回填。
            prior = (Path(cfg.staging_root) / product_key(product_dir)
                     / f"v{version}" / "refined")
            if prior.is_dir():
                seeded = work / "refined"
                seeded.mkdir(parents=True, exist_ok=True)
                for src in prior.iterdir():
                    if src.is_file():
                        shutil.copy2(src, seeded / src.name)
                # 3:4 成品暂存在 vdir/detail3x4/，续跑/局部重跑时还原成精修层缓存名
                tall_prior = prior.parent / "detail3x4"
                if tall_prior.is_dir():
                    for src in tall_prior.iterdir():
                        if not src.is_file():
                            continue
                        cached = seeded / f"{src.stem}-3x4{src.suffix}"
                        if not cached.exists():
                            shutil.copy2(src, cached)
        rule = select_rules.get(selection.category, {})
        detail_cfg = getattr(cfg, "detail", None)
        detail_options = asdict(detail_cfg) if detail_cfg is not None else None
        return refine.refine_product(input_root(product_dir, cfg.input_dir), selection, work,
                                     cfg.doubao, rule, run_fn=limited,
                                     feedback=feedback, only=only,
                                     variants=cfg.variants,
                                     prompts_root=prompts_root,
                                     progress=progress, reuse=reuse,
                                     detail_bg=getattr(detail_cfg, "background",
                                                       "#EFEFEF"),
                                     detail_padding=layout.detail_padding(detail_options),
                                     brand_avoid=brand_avoid)

    def uncropped_fn(product_dir: Path, selection: Selection, version: int, *,
                     feedback: str | None = None, only: list[str] | None = None,
                     progress: Callable[[int, int, str], None] | None = None,
                     reuse: bool = False,
                     brand_avoid: dict[str, brands.BrandHit] | None = None,
                     refined: RefineResult | None = None
                     ) -> RefineResult:
        vdir = Path(cfg.staging_root) / product_key(product_dir) / f"v{version}"
        out_dir = vdir / staging.UNCROPPED_SUBDIR
        work = _fresh_dir(Path(cfg.staging_root) / "_work" / product_key(product_dir)
                          / f"v{version}-uncropped")
        rule = select_rules.get(selection.category, {})
        detail_cfg = getattr(cfg, "detail", None)
        return uncropped.generate(
            input_root(product_dir, cfg.input_dir), selection, out_dir, work,
            cfg.doubao, rule, run_fn=limited, feedback=feedback or "", only=only,
            variants=cfg.variants, prompts_root=prompts_root, progress=progress,
            reuse=reuse, detail_bg=getattr(detail_cfg, "background", "#EFEFEF"),
            brand_avoid=brand_avoid, refined=refined)

    def size_fn(product_dir: Path, selection: Selection, out_dir: Path) -> list[Path]:
        """识别手写尺码表并按模板渲染；没有 model_size 原图时直接返回空。"""
        names = size_chart.size_sources(selection)
        if not names:
            return []
        source = input_root(product_dir, cfg.input_dir)
        work = _fresh_dir(out_dir / "work")
        table = size_chart.recognize(
            [source / Path(name).name for name in names], work,
            prompt_store.read(prompts_root, "size.md"), size_rules,
            run=lambda prompt: _exec_doubao(command(work, cfg.doubao), work,
                                            cfg.doubao.timeout_seconds, remind_occupied,
                                            stdin_text=prompt, limit=limit))
        table = size_chart.normalize_size_table(table, size_rules)
        blocker = size_chart.render_blocker(table)
        if blocker:
            raise size_chart.SizeChartError(blocker)
        # 控制台可选自定义尺码图字体；空或文件缺失时沿用 rules/size.yaml 默认
        chosen_font = str(getattr(getattr(cfg, "fonts", None), "size_chart", "") or "").strip()
        resolved_font = layout.resolve_font(chosen_font) if chosen_font else None
        active_rules = size_chart.with_font(size_rules, resolved_font)
        outputs = size_chart.render(table, active_rules, out_dir)
        (out_dir / "尺码表数据.json").write_text(
            json.dumps(size_chart.describe(table, active_rules), ensure_ascii=False, indent=2),
            encoding="utf-8")
        return outputs

    def verify_main_fn(product: Path, original: Path, category: str) -> Verdict:
        return verify.verify_main(product, original, cfg.verify, category)

    def verify_detail_fn(product: Path, original: Path) -> Verdict:
        return verify.verify_detail(product, original, cfg.verify)

    def visual_verify_fn(product_dir: Path, selection: Selection,
                         refined: RefineResult, work_dir: Path,
                         version: int) -> dict[str, str]:
        """豆包视觉自检：把原图与主图/细节图成品成对对比，返回未通过的图与原因。

        提示词在 `prompts/visual_check.md`；任何调用/解析异常都只记审计，不阻断交付。
        """
        if not bool((cfg.verify or {}).get("visual_check", True)):
            return {}
        source = input_root(product_dir, cfg.input_dir)
        entries: list[tuple[str, str, Path, Path, Path | None, bool]] = []
        seen: set[str] = set()

        def add(name: str, kind: str, original: Path, generated: Path,
                reference: Path | None = None, brand_avoid: bool = False) -> None:
            key = Path(name).name
            if key in seen or not original.is_file() or not Path(generated).is_file():
                return
            ref = Path(reference) if reference is not None else None
            if ref is not None and not ref.is_file():
                ref = None
            seen.add(key)
            entries.append((key, kind, original, Path(generated), ref, brand_avoid))

        if refined.assets:
            detail_1x1 = {
                (asset.variant, Path(asset.original).name): asset.path
                for asset in refined.assets
                if asset.kind == "detail" and asset.original
            }
            color_names = [c.name for c in selection.colors] if selection.colors else []
            primary = selection.primary_color or (color_names[0] if color_names else "")
            if primary not in color_names:
                primary = color_names[0] if color_names else ""
            multi = bool(selection.multi_color and len(color_names) > 1)
            wash_names = {
                Path(name).name for name, purpose
                in (selection.purposes or {}).items() if purpose == "wash_label"
            }
            main_names = {Path(g.main).name for g in selection.colors if g.main} \
                if selection.colors else set()
            if selection.main:
                main_names.add(Path(selection.main).name)
            one_refs = {
                (asset.kind, asset.variant, Path(asset.original).name): asset.path
                for asset in refined.assets
                if asset.kind in ("main", "detail", "wash") and asset.original
            }
            primary_mains = {
                asset.variant: asset.path for asset in refined.assets
                if asset.kind == "main" and asset.color == primary
            }
            for asset in refined.assets:
                avoid = bool(getattr(asset, "brand_avoid", False))
                if asset.kind == "main" and asset.original:
                    ref = None
                    if multi and asset.color and asset.color != primary:
                        ref = primary_mains.get(asset.variant)
                    add(asset.original, "主图", source / asset.original, asset.path,
                        reference=ref)
                elif asset.kind == "detail" and asset.original:
                    add(asset.original, "细节图", source / asset.original, asset.path,
                        brand_avoid=avoid)
                elif asset.kind == "detail3x4" and asset.original:
                    base = Path(asset.original).name
                    add(f"{base}{visual_verify.SUFFIX_3X4}", "细节图3:4",
                        source / asset.original, asset.path,
                        reference=detail_1x1.get((asset.variant, base)),
                        brand_avoid=avoid)
                elif asset.kind == "uncropped" and asset.original:
                    base = Path(asset.original).name
                    purpose = getattr(asset, "purpose", "")
                    is_wash = purpose == "wash" or (not purpose and base in wash_names)
                    if not is_wash:  # 水洗标沿用基础验收，不做画面视觉自检
                        is_main = purpose == "main" or (
                            not purpose and base in main_names)
                        ref = one_refs.get(
                            ("main" if is_main else "detail", asset.variant, base))
                        add(f"{base}{visual_verify.SUFFIX_UNCROPPED}", "原图比例",
                            source / asset.original, asset.path,
                            reference=ref, brand_avoid=avoid)
        else:
            if refined.main_png is not None and selection.main:
                add(selection.main, "主图", source / Path(selection.main).name,
                    refined.main_png)
            by_name = {p.name: p for p in refined.detail_jpgs}
            for index, name in enumerate(selection.details, start=1):
                target = by_name.get(f"细节图-{index}.jpg")
                if target is not None:
                    add(Path(name).name, "细节图", source / Path(name).name, target)
        if not entries:
            return {}
        work = _fresh_dir(Path(work_dir))
        (work / "in").mkdir(parents=True, exist_ok=True)
        pair_defs = []
        for index, (file, kind, original, generated, reference, avoid) in enumerate(
                entries, start=1):
            orig_rel, gen_rel, ref_rel = visual_verify.prepare_pair(
                original, generated, work / "in", index, reference=reference)
            item = {"file": file, "kind": kind,
                    "original": orig_rel, "generated": gen_rel}
            if ref_rel:
                item["reference"] = ref_rel
            if avoid:
                item["brand_avoid"] = True
            pair_defs.append(item)
        batch = batch_of(version)
        try:
            template = prompt_store.read(prompts_root, "visual_check.md")
            prompt = visual_verify.build_prompt(template, selection.category, pair_defs)
            code, output = _exec_doubao(
                command(work, cfg.doubao), work, cfg.doubao.timeout_seconds,
                lambda: None, stdin_text=prompt, limit=limit)
        except Exception as exc:
            audit.append(product_dir, batch, product_dir.name, "visual_check",
                         {"skipped": f"{type(exc).__name__}: {exc}"})
            return {}
        if code != 0 or is_quota_exhausted(output):
            audit.append(product_dir, batch, product_dir.name, "visual_check", {
                "skipped": "额度用尽" if is_quota_exhausted(output) else f"code={code}",
                "checked": [p["file"] for p in pair_defs],
            })
            return {}
        failures = visual_verify.parse_results(output, [p["file"] for p in pair_defs])
        audit.append(product_dir, batch, product_dir.name, "visual_check", {
            "checked": [p["file"] for p in pair_defs], "failures": failures,
        })
        return {name: "；".join(issues) for name, issues in failures.items()}

    def layout_fn(refined: RefineResult, out_dir: Path, category: str, material: str) -> list[Path]:
        detail_cfg = getattr(cfg, "detail", None)
        return layout.render_all(refined, out_dir, category, material, layout_rules,
                                 asdict(cfg.watermark),
                                 detail=asdict(detail_cfg) if detail_cfg is not None else None)

    def archive_fn(staging_dir: Path, product_dir: Path, backup_dir: Path,
                   category: str | None) -> object:
        return staging.archive(staging_dir, product_dir, backup_dir, category=category)

    def archive_selected_fn(staging_dir: Path, product_dir: Path, backup_dir: Path,
                            category: str | None, selected: dict[str, str],
                            selection: Selection) -> object:
        return staging.archive_selected(staging_dir, product_dir, backup_dir, category,
                                        selection, selected, cfg.variants)

    def archive_finals_fn(staging_dir: Path, product_dir: Path, backup_dir: Path,
                          selection: Selection, selected: dict[str, str]) -> object:
        return staging.archive_finals(staging_dir, product_dir, backup_dir,
                                      selection, selected, cfg.variants)

    def notify_fn(card: dict) -> str:
        return feishu.send_card(chat_id, card, lark_cli=lark_cli, identity=identity)

    def send_text_fn(text: str) -> str:
        return feishu.send_text(chat_id, text, lark_cli=lark_cli, identity=identity)

    return Deps(
        select_fn=select_fn,
        brand_fn=brand_fn,
        refine_fn=refine_fn,
        uncropped_fn=uncropped_fn,
        verify_main_fn=verify_main_fn,
        verify_detail_fn=verify_detail_fn,
        visual_verify_fn=visual_verify_fn,
        layout_fn=layout_fn,
        archive_fn=archive_fn,
        archive_selected_fn=archive_selected_fn,
        archive_finals_fn=archive_finals_fn,
        size_fn=size_fn,
        notify_fn=notify_fn,
        run_doubao=limited,
        send_text_fn=send_text_fn,
    )
