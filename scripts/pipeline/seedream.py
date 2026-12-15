"""Seedream 图生图调用：为一张原图生成一个版本的成品。

只负责建工作目录、放入参考图、拼提示词、调用豆包并返回产物；
调色、落规格、软键等后处理由 refine 完成。
"""

import shutil
from pathlib import Path
from typing import Callable

from PIL import Image

from pipeline import imaging
from pipeline.config import DoubaoConfig
from pipeline.doubao import DailyLimitReached, RunResult

RunFn = Callable[..., RunResult]

_WHITE_BG = (
    "背景是纯白（RGB 255,255,255）平涂：任何位置颜色一致，不要渐变、亮斑、光晕、"
    "反光、脏点、纹理。它用于后续软键去背景，衣服外不要画投影，也不要画地面。"
)
_GREY_BG = (
    "背景是纯色 #DCDBD5（RGB 220,219,213）平涂，像一块纯色卡纸：任何位置颜色完全一致，"
    "不许出现渐变、亮斑、光晕、反光、脏点、纹理、明暗变化。去掉桌面、地板、桌沿、线缆、"
    "书本、墙面脏点等一切杂物。"
)
_GREY_SHADOW = (
    "阴影只在外沿很小范围：衣服边缘外只保留一圈很窄的接触阴影，从边缘向外快速、平滑地"
    "淡出到完全消失；阴影边缘羽化值要高，过渡自然，不能有硬边或明显界线；禁止大面积投影、"
    "禁止拉长阴影、禁止发黑的暗块。"
)
_KEEP_BG = (
    "背景保持参考图原样，不换背景、不重绘背景；只处理面料本身的褶皱。"
)
_WASH_BG = (
    "背景是干净的中性浅色平涂（接近纯白/浅灰，RGB 约 244,244,244）：任何位置颜色一致，"
    "不要渐变、亮斑、光晕、反光、脏点、纹理。去掉衣服绒面、手指、线头、桌面等一切杂物，"
    "标签四周留出均匀留白。"
)

# 最终画布由流水线脚本裁切，这里只告诉模型按什么构图留余量，不要求它输出该像素尺寸
_CANVAS = {
    "main": "最终画布 4000×4000（1:1 方形）：主体竖直居中，上下左右留出均匀余量，不要贴边。",
    "detail": "最终画布 6000×4000（3:2 横向）：主体居中，四周留出余量，不要贴边。",
    "wash": "最终画布 1200×1200（1:1 方形）：标签居中，四周留出均匀留白。",
}



def background_text(kind: str, has_background: bool) -> str:
    if kind == "main":
        return _WHITE_BG
    if kind == "wash":
        return _WASH_BG
    if has_background:
        return f"{_GREY_BG}\n{_GREY_SHADOW}"
    return _KEEP_BG


def _section(template: str, name: str) -> str:
    """取出 seedream.md 里指定名称的专用分支（<!-- name:begin -->…<!-- name:end -->）。"""
    start_mark = f"<!-- {name}:begin -->"
    end_mark = f"<!-- {name}:end -->"
    start = template.find(start_mark)
    end = template.find(end_mark)
    if start < 0 or end <= start:
        raise ValueError(f"seedream.md 缺少 {name} 提示词分支（{name}:begin/{name}:end）")
    return template[start + len(start_mark):end].strip()


def _wash_template(template: str) -> str:
    """水洗标专用分支。"""
    return _section(template, "wash")


def _without_wash(template: str) -> str:
    """去掉水洗标分支：主图/细节图不能带上「标签摆正、文字逐字保留」这类无关要求。"""
    start_mark, end_mark = "<!-- wash:begin -->", "<!-- wash:end -->"
    start = template.find(start_mark)
    end = template.find(end_mark)
    if start < 0 or end <= start:
        return template
    return template[:start] + template[end + len(end_mark):]


def build_prompt(template: str, *, part: str, kind: str, has_background: bool,
                 iron: bool, color: str = "") -> str:
    canvas = _CANVAS.get(kind, "")
    if kind == "wash":
        # 水洗标走专用分支：只做摆正、去反光与干净背景，文字必须原样保留
        return (_wash_template(template)
                .replace("{{part}}", part)
                .replace("{{color}}", color or "")
                .replace("{{canvas}}", canvas)
                .replace("{{background}}", background_text(kind, has_background)))
    iron_text = (
        "先看款式和版型再动图：允许适度美化，但要保留款式识别度。明显的褶皱、压痕必须熨平；"
        "正面平铺、拍到完整衣服时，尽量把左右调对称——袖长、领口、门襟、兜帽、下摆等版型细节"
        "对齐，不要歪斜、不要一边长一边短。肩线、门襟、下摆、袖口自然顺直。收腰款修出清晰腰线，"
        "轮廓利落；宽松款保留松弛轮廓，不要硬收腰。以电商商品图为目标：干净、挺括、有质感、"
        "好看为主，只保留必要的自然立体感，不拉成木板；不改变款式结构、颜色和部件数量。"
        if iron else
        "不要熨平任何褶皱：布料原有的褶皱、堆叠和压迫感保持原样。"
    )
    # 保真/熨烫必须彻底分开：同一份提示词里既要求保真又授权熨烫，模型会顺手重画
    beautify_text = (
        "可适度美化——明显褶皱熨平；正面平铺完整衣服时按款式尽量左右对称"
        "（袖长、领口、门襟、兜帽等），收腰款修出腰线；但不得改变款式结构、颜色与部件数量。"
        if iron else
        "保持参考图原样：不熨平褶皱、不调整对称、不修腰线；只允许去掉背景杂物（如适用）。"
    )
    # 材质细节特写：只留最突出的褶皱，背景与边角做平整处理；主图/水洗标不追加这段
    detail_text = ""
    if kind == "detail":
        background = ("背景、画面边缘和不重要的角落做平整、柔化处理，"
                      "不留杂乱褶皱、阴影、线头与杂物，整体干净整洁。")
        detail_text = (
            f"- 褶皱只留最突出的：只保留最突出的一两处自然褶皱，其余褶皱弱化、抚平，"
            f"不要满图碎褶与压痕。\n- {background}"
            if iron else
            f"- 背景与边角平整：{background}衣物本身的褶皱保持参考图原样，不额外熨平。"
        )
    return (_without_wash(template)
            .replace("{{part}}", part)
            .replace("{{color}}", color or "该颜色")
            .replace("{{canvas}}", canvas)
            .replace("{{background}}", background_text(kind, has_background))
            .replace("{{beautify}}", beautify_text)
            .replace("{{detail}}", detail_text)
            .replace("{{iron}}", iron_text))


def generate(original: Path, work_dir: Path, prompt: str, cfg: DoubaoConfig,
             run_fn: RunFn, tag: str, max_edge: int = 4000) -> Path:
    """生成一张成品并返回路径；失败抛 RuntimeError。"""
    work = Path(work_dir) / "seedream" / tag
    in_dir, out_dir = work / "in", work / "out"
    for path in (in_dir, out_dir):
        if path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True)
    with imaging.open_upright(original) as img:
        img = img.convert("RGB")
        img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        img.save(in_dir / "参考图.jpg", "JPEG", quality=95)
    result = run_fn(work, prompt, cfg)
    if result.error == "daily_limit":
        raise DailyLimitReached("今天的出图次数已达上限")
    if not result.ok:
        raise RuntimeError(f"Seedream 失败（{result.error}）")
    # out/ 里可能同时有预览图、蒙版或参考图副本：先排除名字像参考图的，再按体积取最大
    return _pick_product(result.products)


_REFERENCE_HINTS = ("参考", "reference", "ref_", "input", "原图")


def _pick_product(products: list[Path]) -> Path:
    """成品挑选：排除参考图/输入图副本后取体积最大那张；全被排除时退回全体最大。"""
    candidates = [p for p in products
                  if not any(hint in p.stem.lower() for hint in _REFERENCE_HINTS)]
    pool = candidates or products
    return max(pool, key=lambda p: p.stat().st_size)
