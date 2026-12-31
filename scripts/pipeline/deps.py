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
                      seedream, single_pass, size_chart, staging)
from pipeline import prompts as prompt_store
from pipeline.config import Config
from pipeline.doubao import (DailyLimit, DailyLimitReached, DoubaoOccupied,
                             _default_exec, command, is_occupied,
                             is_quota_exhausted, is_service_unavailable, run_task)
from pipeline.refine import RefineResult
from pipeline.rules import load_rule
from pipeline.select import Selection, parse_selection, render_prompt
from pipeline.settle import input_root
from pipeline.state_paths import DAILY_LIMIT_FILE as _STATE_DAILY_LIMIT_FILE, state_file

ROOT = Path(__file__).resolve().parents[2]
OCCUPIED_ATTEMPTS = 5
OCCUPIED_WAIT_SECONDS = 10
DAILY_LIMIT_FILE = "daily_limit.json"  # 豆包每日出图计数，落在 staging.root 下


def batch_of(version: int) -> str:
    """批次号：<YYYYMMDD>-<两位版本号>。"""
    return f"{datetime.now():%Y%m%d}-{version:02d}"


def product_key(product_dir: Path) -> Path:
    """暂存目录的款键 <日期>/<款名>（spec §5.4），用于 staging、_work、_select 三处。"""
    product_dir = Path(product_dir)
    return Path(product_dir.parent.name) / product_dir.name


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
    """调用豆包；被占用或共享服务超时则等待 10 秒重试，共 5 次。

    被占用 5 次仍占用则提醒群并抛 DoubaoOccupied；共享服务超时 5 次仍失败则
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
    generate_fn(product_dir, selection, version, *, feedback, only, progress, reuse, brand_avoid) -> RefineResult
        （单链路生图与本地裁切：逐图失败记入 failures，不抛；progress(done, total, current)
          上报逐张进度；reuse 为真时复用已有成品，只补缺失的图）
    layout_fn(refined, out_dir, category, material) -> list[Path]
    size_fn(product_dir, selection, out_dir) -> list[Path]
        （无尺码表返回 []；识别/渲染失败抛异常，由编排器记录后继续送审）
    archive_fn(staging_dir, product_dir, backup_dir, category) -> 任意（归档由它完成，不写 .status）
    notify_fn(card) -> message_id（发送卡片）
    run_doubao: 豆包执行函数，真实实现把它交给单链路生图作为 run_fn；编排器本身不调用
    send_text_fn(text) -> message_id
    """

    select_fn: Callable[[Path, int], Selection]
    generate_fn: Callable[..., RefineResult]
    layout_fn: Callable[[RefineResult, Path, str, str], list[Path]]
    archive_fn: Callable[[Path, Path, Path, str | None], object]
    notify_fn: Callable[[dict], str]
    run_doubao: Callable[..., object]
    send_text_fn: Callable[[str], str]
    archive_selected_fn: Callable[..., object] | None = None
    archive_finals_fn: Callable[..., object] | None = None
    size_fn: Callable[[Path, Selection, Path], list[Path]] | None = None
    brand_fn: Callable[..., dict[str, brands.BrandHit]] | None = None
    """brand_fn(product_dir, selection, version) -> {细节原图文件名: 品牌命中}；未命中为空"""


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
        """品牌识别（两阶段）：先扫描细节图候选标识区域，再放大候选拼图精确识别。

        阶段一用整图细节预览找出所有可能带标识的部位；阶段二把每个候选从原图按
        全分辨率裁出放大编号成拼图，对照商标参考图判断命中品牌与候选编号。命中后
        按命中候选的原图框预生成 1:1 / 3:4 构图框，并在原图预览上标注避让位置与
        构图框。没有细节图或品牌库为空时直接返回 {}，不消耗豆包额度；任一阶段输出
        无法解析时重试一次，仍失败抛 RuntimeError（宁可失败也不静默漏检）。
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
        sources: dict[str, Path] = {}
        for index, name in enumerate(names, start=1):
            src = source / Path(name).name
            if not src.is_file():
                continue
            rel = f"in/detail-{index:02d}.jpg"
            try:
                with imaging.open_upright(src) as img:
                    rgb = img.convert("RGB")
                    rgb.thumbnail((1280, 1280))
                    rgb.save(work / rel, "JPEG", quality=90)
            except (OSError, ValueError):
                continue
            images.append((str(name), rel))
            sources[str(name)] = src
        if not images:
            return {}
        refs: dict[str, list[str]] = {}
        for brand in library:
            rels: list[str] = []
            for slot, image_path in enumerate(brand.image_paths, start=1):
                if image_path is None or not image_path.is_file():
                    continue
                rel = f"in/brand-{brand.id}-{slot}.jpg"
                try:
                    with imaging.open_upright(image_path) as img:
                        rgb = img.convert("RGB")
                        rgb.thumbnail((800, 800))
                        rgb.save(work / rel, "JPEG", quality=92)
                except (OSError, ValueError):
                    continue
                rels.append(rel)
            if rels:
                refs[brand.id] = rels
        expected = [name for name, _ in images]

        def ask(prompt: str, tag: str) -> str:
            code, output = _exec_doubao(
                command(work, cfg.doubao), work, cfg.doubao.timeout_seconds,
                remind_occupied, stdin_text=prompt, limit=limit)
            (work / f"{tag}.txt").write_text(output or "", encoding="utf-8")
            if code != 0:
                raise RuntimeError(
                    f"品牌识别调用失败（code={code}）{_failure_detail(output)}")
            if is_quota_exhausted(output):
                raise RuntimeError("豆包额度用尽，品牌识别无法完成")
            return output or ""

        # 阶段一：整图扫描候选标识区域
        scan_base = brands.build_scan_prompt(
            prompt_store.read(prompts_root, "brand_scan.md"), images)
        feedback = ""
        scan: dict[str, tuple] | None = None
        for attempt in range(1, 3):
            prompt = scan_base
            if feedback:
                prompt += (f"\n\n## 上次输出无法解析\n{feedback}\n"
                           "请只输出要求的 JSON 对象，不要附加解释。\n")
            output = ask(prompt, f"brand-scan-attempt-{attempt}")
            parsed = brands.parse_scan_results(output, expected)
            if parsed is not None:
                scan = parsed
                break
            feedback = "输出不是包含 results 数组的 JSON"
        if scan is None:
            raise RuntimeError("品牌扫描结果无法解析，请稍后重试或检查提示词模板")

        # 阶段二：原图全分辨率裁出候选区域放大并编号拼图，逐格对照商标参考图
        zoom_images: list[tuple] = []
        zoom_boxes: dict[str, tuple] = {}
        for index, (name, _rel) in enumerate(images, start=1):
            boxes = scan.get(name, ())
            if not boxes:
                continue
            try:
                pages = brands.make_zoom_sheets(
                    sources[name], boxes, work / "in", f"zoom-{index:02d}")
            except (OSError, ValueError):
                continue
            if not pages:
                continue
            combined: list = []
            for path, used, start in pages:
                rel = f"in/{path.name}"
                zoom_images.append((name, rel, len(used), start))
                combined.extend(used)
            zoom_boxes[name] = tuple(combined)

        hits: dict[str, brands.BrandHit] = {}
        if zoom_images:
            check_base = brands.build_prompt(
                prompt_store.read(prompts_root, "brand_check.md"),
                library, zoom_images, refs)
            expected_zoom = list(dict.fromkeys(name for name, *_ in zoom_images))
            feedback = ""
            matched: dict[str, tuple] | None = None
            for attempt in range(1, 3):
                prompt = check_base
                if feedback:
                    prompt += (f"\n\n## 上次输出无法解析\n{feedback}\n"
                               "请只输出要求的 JSON 对象，不要附加解释。\n")
                output = ask(prompt, f"brand-check-attempt-{attempt}")
                parsed = brands.parse_candidate_results(
                    output, expected_zoom, library)
                if parsed is not None:
                    matched = parsed
                    break
                feedback = "输出不是包含 results 数组的 JSON"
            if matched is None:
                raise RuntimeError("品牌识别结果无法解析，请稍后重试或检查提示词模板")
            name_index = {name: index for index, (name, _rel) in enumerate(images, start=1)}
            for name, (brand, tiles) in matched.items():
                candidates = zoom_boxes[name]
                if tiles:
                    chosen = [candidates[i - 1] for i in tiles
                              if 1 <= i <= len(candidates)]
                else:
                    chosen = list(candidates)
                boxes = tuple(dict.fromkeys(chosen))
                if not boxes:
                    continue
                src = sources[name]
                size = (0, 0)
                try:
                    with imaging.open_upright(src) as img:
                        size = img.size
                except (OSError, ValueError):
                    pass
                crops = brands.plan_crops(size, boxes) if size[0] and size[1] else {}
                marked_rel = f"marked/marked-{name_index[name]:02d}.jpg"
                try:
                    brands.annotate_original(
                        src, work / marked_rel, boxes, brand.name, crops)
                except (OSError, ValueError):
                    marked_rel = ""
                hits[name] = brands.BrandHit(
                    file=name, brand_id=brand.id, brand_name=brand.name,
                    boxes=boxes, crops=crops, marked=marked_rel)

        audit.append(product_dir, batch_of(version), product_dir.name, "brand_check", {
            "checked": expected,
            "candidates": {name: [list(b) for b in scan.get(name, ())]
                           for name in expected},
            "matched": {name: hit.as_dict() for name, hit in hits.items()},
        })
        return hits

    def generate_fn(product_dir: Path, selection: Selection, version: int, *,
                    feedback: str | None = None, only: list[str] | None = None,
                    progress: Callable[[int, int, str], None] | None = None,
                    reuse: bool = False,
                    brand_avoid: dict[str, brands.BrandHit] | None = None
                    ) -> RefineResult:
        vdir = Path(cfg.staging_root) / product_key(product_dir) / f"v{version}"
        work = _fresh_dir(Path(cfg.staging_root) / "_work" / product_key(product_dir)
                          / f"v{version}-single")

        def seedream_generate(original: Path, work_dir: Path, prompt: str, tag: str,
                              **kwargs) -> Path:
            return seedream.generate(original, work_dir, prompt, cfg.doubao,
                                     limited, tag, **kwargs)

        def vision_fn(prompt: str, images: list, work_dir: Path) -> tuple[int, str]:
            return _exec_doubao(command(work_dir, cfg.doubao), work_dir,
                                cfg.doubao.timeout_seconds, remind_occupied,
                                stdin_text=prompt, limit=limit)

        rule = select_rules.get(selection.category, {})
        detail_cfg = getattr(cfg, "detail", None)
        detail_options = asdict(detail_cfg) if detail_cfg is not None else None
        return single_pass.generate(
            input_root(product_dir, cfg.input_dir), selection, vdir, work,
            cfg.doubao, rule, generate_fn=seedream_generate, vision_fn=vision_fn,
            feedback=feedback or "", only=only, variants=cfg.variants,
            prompts_root=prompts_root, progress=progress, reuse=reuse,
            detail_bg=getattr(detail_cfg, "background", "#EFEFEF"),
            detail_padding=layout.detail_padding(detail_options),
            brand_avoid=brand_avoid, verify_rules=cfg.verify)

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
        generate_fn=generate_fn,
        layout_fn=layout_fn,
        archive_fn=archive_fn,
        archive_selected_fn=archive_selected_fn,
        archive_finals_fn=archive_finals_fn,
        size_fn=size_fn,
        notify_fn=notify_fn,
        run_doubao=limited,
        send_text_fn=send_text_fn,
    )
