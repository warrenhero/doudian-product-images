"""P0 A/B 探针：用同一张原图、同一套指标比较两条修图路径。

A = 局部修图 + 回贴，B = 整图重绘；所有指标一律以原图为基准，
不拿成品自证（见 design.md 的验收基准一节）。
"""

import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

# 直接 `python scripts/probe_ab.py` 运行时把 tools/ange-pipeline 加入导入路径
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from pipeline import metrics, rules as rules_mod

# 纹理比较前两图统一缩放到的长边像素
_TEXTURE_LONG_EDGE = 2000

# score_pair 返回的指标名，用于统计通过数量
_METRICS = (
    "iou",
    "delta_e",
    "texture_delta",
    "height_ratio",
    "center_offset",
    "corner_mean",
)


def _resize_long_edge(rgb: np.ndarray) -> np.ndarray:
    """把 RGB 图缩放到长边 2000，两图分辨率口径一致后才能比纹理。"""
    height, width = rgb.shape[:2]
    scale = _TEXTURE_LONG_EDGE / max(height, width)
    if scale == 1:
        return rgb
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    method = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
    return cv2.resize(rgb, size, interpolation=method)


def _subject_mask(img: Image.Image) -> np.ndarray:
    """仅用真实透明通道作前景掩膜；无透明信息时按整图处理（已移除内置分割）。"""
    if "A" in img.getbands() or (
            img.mode == "P" and "transparency" in img.info):
        alpha = np.asarray(img.convert("RGBA"))[:, :, 3]
        if int(alpha.min()) < 250:
            return alpha > 0
    return np.ones((img.height, img.width), dtype=bool)


def _fit_mask(mask: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    """把掩膜缩放到目标形状；形状一致时原样返回。"""
    if mask.shape == shape:
        return mask
    resized = cv2.resize(
        mask.astype(np.uint8), (shape[1], shape[0]), interpolation=cv2.INTER_NEAREST
    )
    return resized.astype(bool)


def _lap_variance_in_mask(rgb: np.ndarray, mask: np.ndarray) -> float:
    """掩膜内的拉普拉斯方差，算子口径与 metrics.laplacian_variance 一致。"""
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float64)
    lap = (
        gray[:-2, 1:-1]
        + gray[2:, 1:-1]
        + gray[1:-1, :-2]
        + gray[1:-1, 2:]
        - 4.0 * gray[1:-1, 1:-1]
    )
    inner = mask[1:-1, 1:-1]
    if not inner.any():
        return 0.0
    return float(lap[inner].var())


def _texture_delta(
    orig_rgb: np.ndarray, orig_mask: np.ndarray, cand_rgb: np.ndarray
) -> float | None:
    """|lap(候选)-lap(原图)| / lap(原图)，原图纹理接近平坦时返回 None。"""
    orig = _resize_long_edge(orig_rgb)
    mask = _fit_mask(orig_mask, orig.shape[:2])
    cand = _resize_long_edge(cand_rgb)
    if cand.shape[:2] != orig.shape[:2]:
        cand = cv2.resize(cand, (orig.shape[1], orig.shape[0]))

    orig_lap = _lap_variance_in_mask(orig, mask)
    if orig_lap < 1e-6:
        return None
    return abs(_lap_variance_in_mask(cand, mask) - orig_lap) / orig_lap


def _failed_metrics(score: dict, rules: dict, category: str) -> list[str]:
    """返回越界指标名；None 值表示算不出来，不计入失败。"""
    failed = []
    if score["iou"] < rules["iou_min"][category]:
        failed.append("iou")
    if score["delta_e"] > rules["delta_e_max"]:
        failed.append("delta_e")

    texture = score["texture_delta"]
    if texture is not None and texture > rules["texture_delta_max"]:
        failed.append("texture_delta")

    low, high = rules["compose_height"]
    if not low <= score["height_ratio"] <= high:
        failed.append("height_ratio")
    if score["center_offset"] > rules["center_tolerance"]:
        failed.append("center_offset")

    corner = score["corner_mean"]
    if corner is not None:
        low, high = rules["corner_range"]
        if not low <= corner <= high:
            failed.append("corner_mean")
    return failed


def score_pair(original: Path, candidate: Path, rules: dict, category: str) -> dict:
    """候选图相对原图的各项指标；passed 表示全部可算指标都在阈值内。"""
    orig_img = Image.open(original)
    cand_img = Image.open(candidate)
    orig_rgb = np.asarray(orig_img.convert("RGB"))
    cand_rgb = np.asarray(cand_img.convert("RGB"))

    orig_mask = _subject_mask(orig_img)
    cand_mask = _subject_mask(cand_img)
    cand_comp = metrics.composition(cand_mask)

    score = {
        "iou": metrics.iou(orig_mask, _fit_mask(cand_mask, orig_mask.shape)),
        "delta_e": metrics.delta_e(
            metrics.dominant_color(orig_rgb, orig_mask),
            metrics.dominant_color(cand_rgb, cand_mask),
        ),
        "texture_delta": _texture_delta(orig_rgb, orig_mask, cand_rgb),
        "height_ratio": float(cand_comp.height_ratio),
        "center_offset": float(cand_comp.center_offset),
        "corner_mean": metrics.corner_mean(orig_rgb),
    }
    failed = _failed_metrics(score, rules, category)
    score["passed"] = not failed
    score["failed"] = failed
    return score


def _passed_count(score: dict) -> int:
    """已算出且未越界的指标数量。"""
    checked = sum(1 for name in _METRICS if score[name] is not None)
    return checked - len(score["failed"])


def compare(
    candidates: dict[str, Path], original: Path, rules: dict, category: str
) -> dict:
    """逐个打分并按「通过数 → iou 高 → delta_e 低」选出 winner。"""
    result = {}
    for label, path in candidates.items():
        score = score_pair(original, path, rules, category)
        # 候选相对原图的色偏，报告里按此名字直读
        score["delta_vs_original"] = score["delta_e"]
        result[label] = score
    result["winner"] = min(
        result,
        key=lambda label: (
            -_passed_count(result[label]),
            -result[label]["iou"],
            result[label]["delta_e"],
        ),
    )
    return result


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="P0 A/B 探针打分")
    parser.add_argument("--original", required=True, type=Path, help="原图")
    parser.add_argument("--a", required=True, type=Path, help="路径 A：局部修图 + 回贴")
    parser.add_argument("--b", required=True, type=Path, help="路径 B：整图重绘")
    parser.add_argument("--category", required=True, help="款式类别，如 knit / tie")
    parser.add_argument("--out", required=True, type=Path, help="报告 JSON 路径")
    parser.add_argument(
        "--reference", type=Path, default=None, help="生成时用的参考图，仅记录不参与打分"
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = _parse_args(argv)
    rules_root = Path(__file__).resolve().parents[1] / "assets" / "rules"
    rules = rules_mod.load_rule("verify", rules_root)
    result = compare({"A": args.a, "B": args.b}, args.original, rules, args.category)

    report = {
        "category": args.category,
        "inputs": {
            "original": str(args.original),
            "a": str(args.a),
            "b": str(args.b),
            "reference": str(args.reference) if args.reference else None,
        },
        **result,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    summary = []
    for label in ("A", "B"):
        score = result[label]
        checked = sum(1 for name in _METRICS if score[name] is not None)
        failed = ",".join(score["failed"]) or "-"
        summary.append(
            f"{label} {_passed_count(score)}/{checked} passed "
            f"(iou={score['iou']:.3f}, delta_e={score['delta_e']:.2f}, failed={failed})"
        )
    print(f"winner: {result['winner']}")
    print(" | ".join(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
