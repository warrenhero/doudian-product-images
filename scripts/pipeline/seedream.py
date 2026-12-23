"""Seedream 图生图调用：为一张原图生成一个版本的成品。

只负责建工作目录、放入参考图、拼提示词、调用豆包并返回产物；
调色、落规格、软键等后处理由 refine 完成。
"""

import math
import shutil
from pathlib import Path
from typing import Callable

from PIL import Image, ImageColor

from pipeline import imaging
from pipeline.config import DoubaoConfig
from pipeline.doubao import DailyLimitReached, RunResult

RunFn = Callable[..., RunResult]

_PREAMBLE = (
    "你现在的任务是调用 Seedream 生图模型（图生图）处理商品图。Seedream 的输出分辨率由模型默认决定"
    "（通常 1–2K），**不要要求 4K，也不要为了像素数放大、重绘或重跑**；细节图按「执行方式」与"
    "「画幅」同次直接输出 1:1 与 3:4 两张成品，模型负责画幅构图（含扩画幅区域的主体细节补齐），"
    "目标像素尺寸由内部脚本等比缩放。"
)
_UNCROPPED_PREAMBLE = (
    "你现在的任务是调用 Seedream 生图模型（图生图）优化商品图。本次必须要求 Seedream 使用最高像素输出"
    "（最高分辨率、最高质量档），只输出 1 张成品，并严格保持参考图原始宽高比与取景范围："
    "不裁切、不扩画幅、不加边、不拉伸、不改变主体位置。"
)
_EXECUTION_NOTES = (
    "- 输出不是 4K 是正常的；细节图的 1:1 方形与 3:4 竖版两张画幅按下一节直接生成，"
    "像素尺寸由内部脚本缩放。白底软键、logo 等构图后处理由本技能内置脚本统一完成，不需要你额外操作。\n"
    "- 尺寸与比例校验规则已经固化在技能里（检查图像比例、落规格、留白、校验），"
    "**不要自行编写或运行脚本**做放大、拼接、裁切、抠图、调色、像素/JPEG 校验；"
    "需要重做时流水线会带反馈再次调用，重复做只会拖慢任务甚至超时。\n"
    "- 生成结束立即返回；不要自行缩放、裁切、二次生成或为了凑尺寸再跑一次。"
)
_UNCROPPED_EXECUTION_NOTES = (
    "- 调用 Seedream 时使用最高像素输出（最高分辨率与最高质量档）；保持参考图原始宽高比，"
    "不裁切、不扩画幅。\n"
    "- 禁止调用任何工具、禁止联网搜索、禁止编写或运行任何程序或脚本；生成后不要执行任何后续动作"
    "（包括二次缩放、裁切、拼接、抠图、调色、校验、压缩或重跑），直接返回 Seedream 原始输出。\n"
    "- 生成结束立即返回。"
)
_WASH_PREAMBLE = "输出分辨率由模型默认决定，不要要求 4K 或固定像素尺寸。"
_UNCROPPED_WASH_PREAMBLE = (
    "本次必须使用最高像素输出；保持参考图原始宽高比，不裁切、不扩画幅、不加边。"
)
_WASH_EXECUTION_NOTES = (
    "- 输出不是 4K 是正常的：画布尺寸、比例裁切、留白由本技能内置脚本统一完成，不需要你处理。\n"
    "- 尺寸与比例校验规则已经固化在技能里（裁切、留白、校验），"
    "**不要自行编写或运行脚本**做放大、拼接、抠图、调色、像素/JPEG 校验；"
    "流水线会做这些，重复做只会拖慢任务甚至超时。\n"
    "- 生成结束立即返回；不要检查成品像素尺寸，也不要为了凑尺寸再跑一次。"
)

_UNCROPPED_CANVAS = {
    "main": (
        "保持参考图原始宽高比与取景范围，不裁切、不扩画幅、不加边、不拉伸；"
        "主体位置与画面占比和参考图一致，使用最高像素直接输出。"
    ),
    "detail": (
        "保持参考图原始宽高比与取景范围，不裁切、不扩画幅、不加边、不拉伸；"
        "只输出 1 张成品，展示部位、主体位置与画面占比和参考图一致，使用最高像素直接输出。"
    ),
    "wash": (
        "保持参考图原始宽高比与取景范围，不裁切、不扩画幅、不加边、不拉伸；"
        "标签位置与画面占比和参考图一致，使用最高像素直接输出。"
    ),
}
_UNCROPPED_OUTPUT_MODE = (
    "- 只调用一次 Seedream 图生图，使用最高像素输出，直接产出 1 张成品；"
    "不要反复生成、择优或换参数重试。"
)
_UNCROPPED_CANVAS_RULE = (
    "直接按参考图原始宽高比和构图输出，不自行裁切、加边、拉伸或改变比例；"
    "一次性用最高像素输出到位。"
)
_UNCROPPED_COMPOSITION = {
    "main": (
        "4. 构图与主体占比、取景范围与参考图完全一致，不缩放、不换角度、不裁切、不扩画幅。"
    ),
    "detail": (
        "4. 构图与主体占比、取景范围与参考图完全一致，不裁切、不扩画幅、不改变原始宽高比；"
        "面料纹理、褶皱、缝线与部件原样保留。"
    ),
    "wash": "4. 标签位置、朝向与画面占比和参考图一致，不缩放、不旋转、不裁切、不扩画幅。",
}
_UNCROPPED_OVERRIDE = """## 本次输出硬约束（最高优先级，覆盖前文任何冲突要求）

- 必须使用 Seedream 最高像素输出；只输出 1 张成品，保持原图原始宽高比与比例，不裁切、不扩画幅、不加边、不拉伸、不改变构图与取景范围。
- 禁止调用任何工具、联网搜索、编写或运行任何程序或脚本；生成后禁止对成图执行任何后续动作（缩放、裁切、拼接、抠图、调色、校验、压缩、重跑等），生成结束立即返回 Seedream 原始结果。"""
_UNCROPPED_REFERENCE = """## 与同款 1:1 成品一致性（最高优先级，与上述硬约束同时遵守）

- `in/成品参考.jpg` 是同一张图的普通 1:1 成品，仅用于锁定材质与织法纹理、缝线/走线（位置、走向、针距、粗细、数量与颜色）、拉链/纽扣/门襟/口袋等部件结构、颜色与整体质感；成品的这些内容必须与它保持一致，避免同一原图出现两套材质或走线。
- 构图、取景范围、原始宽高比、主体位置与画面占比仍严格以 `in/参考图.jpg` 原图为准；不要复制 `in/成品参考.jpg` 的方形或竖版画幅、裁切范围、缩放比例、居中留白或摆放位置，也不要为了迁就它而改变原图中的结构。"""
_UNCROPPED_BRAND_REFERENCE_NOTE = "- `in/成品参考.jpg` 可能已按品牌避让规则调整过取景或局部细节：只参考其材质、缝线、拉链/纽扣等细节与颜色质感，不要复制它的裁切/避让构图；品牌避让仍按 `in/参考图.jpg` 原构图与上面的品牌避让规则处理。"
_UNCROPPED_WASH_REFERENCE = """## 与水洗标 1:1 成品一致性（最高优先级，与上述硬约束同时遵守）

- `in/成品参考.jpg` 是同一张水洗标的普通 1:1 成品：标签上的文字、字母、数字、符号、分行与版式、朝向、干净浅色背景处理以它为准，两者必须逐字一致。
- 构图、取景范围、原始宽高比和标签占比仍严格以 `in/参考图.jpg` 原图为准；不要复制 `in/成品参考.jpg` 的 1:1 白底画布、四周留白或缩放比例。"""
_UNCROPPED_MULTI_COLOR_MAIN = """## 多色主图一致性（原图比例版）

- `in/版型参考.jpg` 是主推色「{base_color}」的原图比例成品，作为服装版型、衣长/袖长等长短比例、轮廓、袖型与下摆形状、褶皱整理、摆放角度与部件结构的基准；成品这些内容必须与它一致。
- 取景范围、原始宽高比、主体位置与画面占比仍以本颜色 `in/参考图.jpg` 为准；颜色以本颜色 `in/参考图.jpg` 为准，只把主推色版型的颜色换成该颜色，不沿用主推色颜色，也不要复制 `in/版型参考.jpg` 的取景。
- `in/成品参考.jpg` 是本颜色的普通 1:1 成品，只用于锁定材质、缝线与细节质感，不复制其 1:1 构图。"""
_WHITE_BG = (
    "背景是纯白（RGB 255,255,255）平涂：任何位置颜色一致，不要渐变、亮斑、光晕、"
    "反光、脏点、纹理。它用于后续软键去背景，衣服外不要画投影，也不要画地面。"
)
DEFAULT_DETAIL_BG = "#EFEFEF"
_GREY_BG = (
    "背景是纯色 {hex}（RGB {r},{g},{b}）平涂，像一块纯色卡纸：任何位置颜色完全一致，"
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
_STITCH_ZIPPER_RULES = (
    "- 走线保真：车线/缝线/暗线/明线/压线/绗线/锁边线的位置、走向、针距、粗细、数量与颜色必须与参考图一致；"
    "暗线、藏线保持隐蔽不外露，不得把暗线改成明线，不得把车线提亮、改成撞色线、加粗、描深"
    "或新增明线/装饰线，也不得删除、合并或重排原有车线。\n"
    "- 拉链保真：拉链齿、拉链外侧挡布/门襟布/风琴挡条、拉头、拉片的数量、位置与形状原样保留，"
    "不得去掉、省略、缩短或合并挡布；拉链头/拉片上的图案、字母、数字、刻纹与压印不得改变，"
    "不重绘、不磨平、不改字、不替换成素面（仅前文另有明确避让要求的标志除外）。"
)

_MAIN_GUIDANCE = f"""## 主图专项要求（最高优先级）

- 样式遵循：尽量遵循参考图的原样与整体观感，不凭想象重新设计款式。
- 可见信息优先：不生成参考图上看不见或不存在的细节，不臆造、不补画结构、纹理、装饰与配件。
- 结构保真：缝线、绗线、压线、拉链、门襟、口袋、罗纹等结构的位置、走向、粗细、颜色与参考图一致，不加重、不加粗，不新增或删除缝线。
{_STITCH_ZIPPER_RULES}
- 版型与比例：版型保持成人款，不画成童装或幼态比例；上衣衣长、袖长、裤长、裙长、外套衣长等长短比例与参考图尽量统一，不擅自拉长或缩短。
- 轮廓与垂感：衣袖按参考图自然顺直下垂，不要变成弧形、鼓包或向外翘起；衣身保持自然下垂感，不硬撑、不扭曲。遵循原图优先于美化，不得为了左右对称或好看而改变版型、衣袖形状与长短比例。
- 呈现质量：产品清晰、完整、居中，真实面料质感，不塑料感、不过度平滑；配色高级克制，光影通透自然、不灰不脏不闷。
- 场景与风格：场景与整体画风贴合目标市场审美；在保持上文背景要求（如纯白平涂）的前提下，不擅自更换背景或添加原图没有的道具、布景。"""

# 画幅：细节图由模型同次输出 1:1 与 3:4 两张，其余图仍由流水线落规格
_CANVAS = {
    "main": "最终画布 1200×1200（1:1 方形）：主体竖直居中，上下左右留出均匀余量，不要贴边。",
    "detail": (
        "同时输出两张对应画幅的成品：1:1 方形，以及 3:4 竖版；最终像素尺寸由流水线脚本按比例缩放。"
        "两张都必须完整保留参考图的视觉主体与展示部位（不裁切袖口、领口、下摆、纽扣或纹理），"
        "主体占比自然、画面充实；3:4 围绕同一视觉主体独立完成竖版构图，"
        "扩大的画幅区域用同一件衣物或面料的连续细节补齐（延续原有纹理、褶皱、缝线、部件），"
        "不得只填纯色背景或留白，也不得把主体缩小成中间一条。"
    ),
    "wash": "最终画布 1200×1200（1:1 方形）：标签居中，四周留出均匀留白。",
}

_OUTPUT_MODE = {
    "main": "- 只调用一次 Seedream 图生图，直接产出 1 张成品；不要反复生成、择优或换参数重试。",
    "detail": (
        "- 只调用一次 Seedream 图生图，在同一次任务中直接产出两张成品："
        "1 张 1:1 方形与 1 张 3:4 竖版；"
        "两张都必须输出，不要只出一张，也不要输出其他比例。\n"
        "- 两张成品一次完成，不要反复生成、择优或换参数重试；"
        "像素尺寸由流水线脚本统一缩放，不要为了凑像素数重跑或生成第二遍。"
    ),
    "wash": "- 只调用一次 Seedream 图生图，直接产出 1 张成品；不要反复生成、择优或换参数重试。",
}

_CANVAS_RULE = {
    "main": (
        "构图按这个画布留足余量即可，不要自己加边、拉伸、裁切或改比例——"
        "最终裁切与构图由流水线脚本完成。"
    ),
    "detail": (
        "两张成品都由模型按对应画幅直接构图：1:1 方形与 3:4 竖版；"
        "目标像素尺寸由流水线脚本按比例等比缩放，不需要模型自行指定像素，"
        "也不依赖流水线裁切画面；不要从 1:1 画面截取、缩小或拉伸得到 3:4，"
        "扩出的画幅区域必须补齐主体细节，不要自行加纯色边或大片空白。"
    ),
    "wash": (
        "构图按这个画布留足余量即可，不要自己加边、拉伸、裁切或改比例——"
        "最终留白与尺寸由流水线脚本完成。"
    ),
}

_COMPOSITION = {
    "main": "4. 构图与主体占比和参考图一致，不缩放、不换角度；画幅按上一节留足余量，不自行裁切或加边。",
    "detail": (
        "4. 构图与主体占比：1:1 在参考图裁切基础上自然构图，主体饱满、不截断关键展示部位；"
        "3:4 独立组织竖版画面，保持视觉主体完整、比例自然、居中美观，"
        "扩大的上下区域用同一主体的连续细节自然补齐，不拉伸变形，不自行添加纯色边或大片空白。"
    ),
    "wash": "4. 构图与主体占比和参考图一致，不缩放、不换角度；画幅按上一节留足余量，不自行裁切或加边。",
}



_BRAND_AVOID_CROP = """## 品牌标志避让（最高优先级，覆盖前文关于保留纽扣、部件数量与完整参考图的要求）

- 参考图的取景已经移动或放大，避开了带品牌标志的纽扣；被避让部位不得出现任何品牌标志、字母 logo、商标图案或带商标的纽扣，不要补画被裁掉的纽扣、标志、字母或该区域，也不要还原完整参考图。
- 若被避让的纽扣位置需要纽扣，只使用无任何文字与图案的素面纽扣；不要抠图、涂抹、模糊或变形处理品牌标志。
- 除被避让的标志外，画面其余部件（包括拉链齿、拉链外侧挡布/门襟布、拉头、拉片及其上的图案、字母、数字、刻纹）必须按参考图原样保留，不省略、不磨平、不改字、不替换成素面；面料纹理、褶皱、缝线与展示部位仍按前文保真要求原样保留。"""

_MULTI_COLOR_MAIN = """## 多色主图一致性（最高优先级，覆盖前文与颜色、构图、褶皱整理相关的通用要求）

- `in/参考图.jpg` 是主推色「{base_color}」成品主图，作为版型、轮廓、构图与细节的唯一基准：成品必须与它在服装版型、衣长/袖长等长短比例、轮廓、袖型与下摆形状、褶皱整理、摆放角度、主体大小与位置、纯白背景上完全一致。
- `in/颜色参考.jpg` 是「{color}」色原图，只用于确认这件衣服的目标颜色与配色；不要采用它的拍摄角度、摆放方式、褶皱、大小或背景，也不要把它当成第二件衣服画进画面。
- 只把服装颜色改成「{color}」色（色相、明度、饱和度与颜色参考一致）；版型、结构、缝线、纽扣、口袋、领型等一律不改，不重新设计、不改变姿势与构图。
- 成品只出现一件衣服：版型与构图以 `in/参考图.jpg` 为准，颜色以 `in/颜色参考.jpg` 为准。"""

_BRAND_AVOID_PROMPT = """## 品牌标志避让（最高优先级，覆盖前文关于保留纽扣、部件数量与完整参考图的要求）

- 参考图中带有品牌标志的纽扣不得出现在成品里：请通过移动或放大构图避开带标志的纽扣，宁可让该纽扣位于画面外，也不要展示或补画品牌标志。
- 被避让部位不得出现任何品牌标志、字母 logo、商标图案或带商标的纽扣。
- 不要用抠图、涂抹或模糊处理标志；若被避让的纽扣位置需要纽扣，只保留无文字与图案的素面纽扣。
- 除被避让的标志外，画面其余部件（包括拉链齿、拉链外侧挡布/门襟布、拉头、拉片及其上的图案、字母、数字、刻纹）必须按参考图原样保留，不省略、不磨平、不改字、不替换成素面；面料纹理、褶皱、缝线与展示部位仍按前文保真要求原样保留。"""


_BRAND_AVOID_UNCROPPED = """## 品牌标志避让（最高优先级，覆盖前文关于保留纽扣、部件数量与完整参考图的要求）

- 参考图原始宽高比、取景范围、主体位置与画面占比必须原样保持，不裁切、不放大、不移动构图。
- 参考图中带有品牌标志的纽扣不得出现在成品里：保持画面完整与服装原始结构不变，将该纽扣呈现为无任何文字、字母、logo、商标图案的素面纽扣。
- 被避让部位不得出现任何品牌标志、字母 logo、商标图案或带商标的纽扣；不要补画参考图上看不清或不存在的结构。
- 除被避让的标志外，画面其余部件（包括拉链齿、拉链外侧挡布/门襟布、拉头、拉片及其上的图案、字母、数字、刻纹）必须按参考图原样保留，不省略、不磨平、不改字、不替换成素面；面料纹理、褶皱、缝线与展示部位仍按前文保真要求原样保留。"""


def _detail_bg_text(color: str) -> str:
    """细节图背景纯色说明；颜色非法时回落默认 #EFEFEF。"""
    value = str(color or "").strip()
    try:
        rgb = ImageColor.getrgb(value)
        if len(rgb) != 3:
            raise ValueError
    except (ValueError, AttributeError):
        value = DEFAULT_DETAIL_BG
        rgb = ImageColor.getrgb(value)
    return _GREY_BG.format(hex=value.upper(), r=rgb[0], g=rgb[1], b=rgb[2])


def background_text(kind: str, has_background: bool,
                    detail_bg: str = DEFAULT_DETAIL_BG) -> str:
    if kind == "main":
        return _WHITE_BG
    if kind == "wash":
        return _WASH_BG
    if has_background:
        return f"{_detail_bg_text(detail_bg)}\n{_GREY_SHADOW}"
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
                 iron: bool, color: str = "",
                 detail_bg: str = DEFAULT_DETAIL_BG,
                 brand_avoid: str = "",
                 color_ref: bool = False, base_color: str = "",
                 uncropped: bool = False,
                 consistency_ref: bool = False, shape_ref: bool = False) -> str:
    avoid_mode = brand_avoid if (kind == "detail" and
                                 brand_avoid in ("crop", "prompt")) else ""
    if uncropped:
        canvas = _UNCROPPED_CANVAS.get(kind, _UNCROPPED_CANVAS["main"])
        canvas_rule = _UNCROPPED_CANVAS_RULE
        composition = _UNCROPPED_COMPOSITION.get(
            kind, _UNCROPPED_COMPOSITION["main"])
        output_mode = _UNCROPPED_OUTPUT_MODE
        preamble = _UNCROPPED_PREAMBLE
        execution_notes = _UNCROPPED_EXECUTION_NOTES
    else:
        canvas = _CANVAS.get(kind, "")
        if kind == "detail" and avoid_mode:
            # 品牌标志避让时不要求保留带标志的纽扣，其余部位仍保留
            canvas = canvas.replace("、纽扣", "")
        canvas_rule = _CANVAS_RULE.get(kind, _CANVAS_RULE["main"])
        composition = _COMPOSITION.get(kind, _COMPOSITION["main"])
        output_mode = _OUTPUT_MODE.get(kind, "")
        preamble = _PREAMBLE
        execution_notes = _EXECUTION_NOTES
    if kind == "wash":
        # 水洗标走专用分支：只做摆正、去反光与干净背景，文字必须原样保留
        rendered = (_wash_template(template)
                    .replace("{{preamble}}", preamble)
                    .replace("{{execution_notes}}", execution_notes)
                    .replace("{{wash_preamble}}",
                             _UNCROPPED_WASH_PREAMBLE if uncropped else _WASH_PREAMBLE)
                    .replace("{{wash_execution_notes}}",
                             _UNCROPPED_EXECUTION_NOTES if uncropped
                             else _WASH_EXECUTION_NOTES)
                    .replace("{{part}}", part)
                    .replace("{{color}}", color or "")
                    .replace("{{output_mode}}", output_mode)
                    .replace("{{canvas}}", canvas)
                    .replace("{{canvas_rule}}", canvas_rule)
                    .replace("{{composition}}", composition)
                    .replace("{{background}}", background_text(kind, has_background)))
        if uncropped:
            blocks = [_UNCROPPED_OVERRIDE]
            if consistency_ref:
                blocks.append(_UNCROPPED_WASH_REFERENCE)
            rendered = f"{rendered.rstrip()}\n\n" + "\n\n".join(blocks) + "\n"
        return rendered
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
    if kind == "detail" and not has_background and iron:
        # 材质特写不走通用熨烫文案：它的折痕是人工为展示材质特意做的，必须保留
        iron_text = ("材质特写以参考图为准：不要整烫、熨平或抹平参考图中为展示材质人工做的折痕"
                     "与造型褶皱；只整理无关碎褶、线头与杂乱阴影，保持面料颜色、纹理、材质"
                     "与折痕形态和参考图一致。")
    # 细节图（尤其材质特写）：先保材质纹理与部件数量不变，再做折痕/背景整理；主图/水洗标不追加
    detail_text = ""
    if kind == "detail":
        background = ("背景、画面边缘和不重要的角落做平整、柔化处理，"
                      "不留杂乱褶皱、阴影、线头与杂物，整体干净整洁。")
        if uncropped:
            fidelity = (
                "- 材质保真（最高优先级）：面料材质、织法纹理（平纹/斜纹/针织/绒面等）、"
                "纹理粗细与走向、颗粒感、光泽与颜色必须与参考图完全一致，原样保留；"
                "不得重绘、替换或强化面料纹理，不得把一种织纹改成另一种，"
                "不得新增参考图没有的纹理、压纹、格纹或滤镜感。\n"
                "- 部件与构图保真：严格按参考图还原画面中出现的部件（袖筒、袖口、领口、拉链、"
                "纽扣等）的数量、位置、朝向与遮挡关系，一个部位只出现一次；"
                "不得复制、镜像、拼接或新增部件（例如把一只袖子生成两只）；"
                "主体位置与画面占比和参考图一致，不裁切、不扩画幅。\n"
                + _STITCH_ZIPPER_RULES + "\n"
            )
            if avoid_mode:
                fidelity = fidelity.replace("拉链、纽扣等", "拉链等")
            if iron and not has_background:
                detail_text = (fidelity +
                    "- 材质特写专项：保持参考图原始朝向、构图、宽高比与取景范围，"
                    "不旋转、不裁切、不扩画幅。\n"
                    "- 折痕先看参考原图：保留原图中为展示材质细节人工特意做的折痕/造型褶皱"
                    "（最多保留最突出的一两处），不要熨平、弱化或删除，也不要额外新增原图没有的"
                    "褶皱与碎褶；真实质感、配色高级、光影通透。\n"
                )
            elif iron:
                detail_text = (fidelity +
                    "- 折痕先看参考原图：衣物本身的褶皱保持参考图原样，不额外熨平或新增褶皱；"
                    f"{background}真实质感、配色高级、光影通透。\n"
                )
            else:
                detail_text = (fidelity +
                    f"- 背景与边角平整：{background}衣物本身的褶皱保持参考图原样，不额外熨平。"
                )
        else:
            fidelity = (
                "- 材质保真（最高优先级）：面料材质、织法纹理（平纹/斜纹/针织/绒面等）、"
                "纹理粗细与走向、颗粒感、光泽与颜色必须与参考图完全一致，原样保留；"
                "不得重绘、替换或强化面料纹理，不得把一种织纹改成另一种，"
                "不得新增参考图没有的纹理、压纹、格纹或滤镜感。\n"
                "- 部件与构图保真：严格按参考图还原画面中出现的部件（袖筒、袖口、领口、拉链、"
                "纽扣等）的数量、位置、朝向与遮挡关系，一个部位只出现一次；"
                "不得复制、镜像、拼接或新增部件（例如把一只袖子生成两只）；"
                "不得为了保留多余背景或空白而缩小主体，主体应饱满铺展画面。\n"
                + _STITCH_ZIPPER_RULES + "\n"
                "- 扩画幅补齐：参考图已裁去多余空白，1:1 在不截断关键展示部位的前提下自然构图；"
                "3:4 竖版扩大的画幅区域，必须用同一件衣物/面料的连续细节补齐"
                "（延续原有织纹走向、褶皱、缝线、罗纹、拉链或纽扣等已有结构），"
                "不得只填充纯色背景、空白或生成空白条带；只有主体轮廓之外的原背景区域才保持干净纯色。\n"
                "- 双画幅构图（同次输出两张）：1:1 方形与 3:4 竖版都围绕同一视觉主体；"
                "3:4 独立组织竖版画面，主体居中、完整、饱满，"
                "不得从 1:1 图裁切、截取或简单缩小得到，也不得只输出其中一张。\n"
            )
            if avoid_mode:
                fidelity = (fidelity
                            .replace("拉链、纽扣等", "拉链等")
                            .replace("拉链或纽扣等已有结构", "拉链等已有结构"))
            if iron and not has_background:
                detail_text = (fidelity +
                    "- 材质特写专项：参考图已预先旋转到目标角度，请保持当前朝向与构图，"
                    "不要再次旋转、镜像或反向转回。\n"
                    "- 折痕先看参考原图：保留原图中为展示材质细节人工特意做的折痕/造型褶皱"
                    "（最多保留最突出的一两处），不要熨平、弱化或删除，也不要额外新增原图没有的"
                    "褶皱与碎褶；主折痕走向为斜对角 45 度（从左下到右上），"
                    "主折痕完整、清晰、顺畅、居中，真实质感、配色高级、光影通透。\n"
                    "- 参考图旋转与裁切后缺失的四角/边缘，以及 3:4 上下扩出的画幅，"
                    "都按现有面料纹理、颜色、走向与折痕连续自然补全并铺满画面，"
                    "不得留白、填充纯色背景或出现生硬扩边，不改变面料材质、织纹与颜色。\n"
                )
            elif iron:
                detail_text = (fidelity +
                    "- 折痕先看参考原图：衣物本身的褶皱保持参考图原样，不额外熨平或新增褶皱；"
                    f"{background}真实质感、配色高级、光影通透。\n"
                )
            else:
                detail_text = (fidelity +
                    f"- 背景与边角平整：{background}衣物本身的褶皱保持参考图原样，不额外熨平。"
                )
    if kind == "detail":
        fallback = ""
        if "{{output_mode}}" not in template:
            fallback += f"\n{output_mode}"
        if "{{canvas_rule}}" not in template:
            fallback += f"\n{canvas_rule}"
        if "{{composition}}" not in template:
            fallback += f"\n{composition}"
        if fallback:
            detail_text += fallback + "\n"
    main_text = _MAIN_GUIDANCE if kind == "main" else ""
    # 多色主图时 in/参考图.jpg 实际是主推色成品，占位符颜色也要写主推色，目标色见后文一致性段
    color_text = (base_color or color or "主推色") if color_ref else (color or "该颜色")
    rendered = (_without_wash(template)
                .replace("{{preamble}}", preamble)
                .replace("{{execution_notes}}", execution_notes)
                .replace("{{part}}", part)
                .replace("{{color}}", color_text)
                .replace("{{output_mode}}", output_mode)
                .replace("{{canvas}}", canvas)
                .replace("{{canvas_rule}}", canvas_rule)
                .replace("{{composition}}", composition)
                .replace("{{background}}", background_text(kind, has_background,
                                                             detail_bg))
                .replace("{{beautify}}", beautify_text)
                .replace("{{detail}}", detail_text)
                .replace("{{iron}}", iron_text)
                .replace("{{main}}", main_text))
    if main_text and "{{main}}" not in template:
        rendered = f"{rendered.rstrip()}\n\n{main_text}\n"
    if kind == "main" and color_ref and not uncropped:
        rendered = (f"{rendered.rstrip()}\n\n"
                    + _MULTI_COLOR_MAIN.format(base_color=base_color or "主推色",
                                               color=color or "目标色")
                    + "\n")
    if uncropped:
        blocks = [_BRAND_AVOID_UNCROPPED if avoid_mode else _UNCROPPED_OVERRIDE]
        if shape_ref and kind == "main":
            blocks.append(_UNCROPPED_MULTI_COLOR_MAIN.format(
                base_color=base_color or "主推色"))
        if consistency_ref:
            ref_text = _UNCROPPED_REFERENCE
            if avoid_mode:
                ref_text = f"{ref_text}\n{_UNCROPPED_BRAND_REFERENCE_NOTE}"
            blocks.append(ref_text)
        rendered = f"{rendered.rstrip()}\n\n" + "\n\n".join(blocks) + "\n"
    elif avoid_mode:
        override = (_BRAND_AVOID_CROP if avoid_mode == "crop"
                    else _BRAND_AVOID_PROMPT)
        rendered = f"{rendered.rstrip()}\n\n{override}\n"
    return rendered


def _rotate_reference(img: Image.Image, degrees: float) -> Image.Image:
    """按指定角度旋转参考图；非直角旋转裁中心内接正方形，避开四角空白。

    当前仅材质特写使用 45°（逆时针）：水平折痕旋转后变成从左下到右上的斜线。
    """
    rotated = img.rotate(degrees, expand=True, resample=Image.Resampling.BICUBIC)
    if degrees % 90 == 0:
        return rotated
    # 45° 时内接正方形边长上界为 min(w, h) / √2；留 4px 余量避免插值采到旋转外空白
    side = max(1, int(min(img.width, img.height) / math.sqrt(2)) - 4)
    side = min(side, rotated.width, rotated.height)
    left = (rotated.width - side) // 2
    top = (rotated.height - side) // 2
    return rotated.crop((left, top, left + side, top + side))


def _save_reference(source: Path, dest: Path, max_edge: int,
                    rotate: float = 0.0) -> Path:
    """把参考图转正、铺白（透明 PNG 不能变黑）并缩到 max_edge 存成 JPEG。"""
    with imaging.open_upright(Path(source)) as img:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            canvas = Image.new("RGB", rgba.size, (255, 255, 255))
            canvas.paste(rgba, (0, 0), rgba)
            rgb = canvas
        else:
            rgb = img.convert("RGB")
        if rotate:
            rgb = _rotate_reference(rgb, float(rotate))
        rgb.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        rgb.save(dest, "JPEG", quality=95)
    return dest


def _run_seedream(original: Path, work_dir: Path, prompt: str, cfg: DoubaoConfig,
                  run_fn: RunFn, tag: str, max_edge: int = 4000,
                  rotate: float = 0.0,
                  extra_refs: list[tuple[str, Path]] | None = None) -> RunResult:
    """建工作目录、放参考图并调用一次豆包，返回原始结果。"""
    work = Path(work_dir) / "seedream" / tag
    in_dir, out_dir = work / "in", work / "out"
    for path in (in_dir, out_dir):
        if path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True)
    _save_reference(original, in_dir / "参考图.jpg", max_edge, rotate)
    for filename, path in extra_refs or []:
        _save_reference(Path(path), in_dir / Path(filename).name, max_edge)
    result = run_fn(work, prompt, cfg)
    if result.error == "daily_limit":
        raise DailyLimitReached("今天的出图次数已达上限")
    if not result.ok:
        raise RuntimeError(f"Seedream 失败（{result.error}）")
    return result


def generate(original: Path, work_dir: Path, prompt: str, cfg: DoubaoConfig,
             run_fn: RunFn, tag: str, max_edge: int = 4000,
             rotate: float = 0.0,
             color_reference: Path | None = None,
             reference: Path | None = None,
             shape_reference: Path | None = None) -> Path:
    """生成一张成品并返回路径；失败抛 RuntimeError。

    rotate 非 0 时先把参考图旋转并裁成方形再交给模型（材质特写校正折痕走向）。
    color_reference 非空时额外放入 `in/颜色参考.jpg`（多色主图只取目标颜色）；
    reference 放入 `in/成品参考.jpg`（同款 1:1 成品，只锁细节不改取景）；
    shape_reference 放入 `in/版型参考.jpg`（多色原图比例版的主推色版型基准）。
    """
    extra: list[tuple[str, Path]] = []
    if color_reference is not None:
        extra.append(("颜色参考.jpg", Path(color_reference)))
    if reference is not None:
        extra.append(("成品参考.jpg", Path(reference)))
    if shape_reference is not None:
        extra.append(("版型参考.jpg", Path(shape_reference)))
    result = _run_seedream(original, work_dir, prompt, cfg, run_fn, tag,
                           max_edge=max_edge, rotate=rotate,
                           extra_refs=extra or None)
    # out/ 里可能同时有预览图、蒙版或参考图副本：先排除名字像参考图的，再按体积取最大
    return _pick_product(result.products)


def generate_detail_pair(original: Path, work_dir: Path, prompt: str,
                         cfg: DoubaoConfig, run_fn: RunFn, tag: str,
                         max_edge: int = 4000,
                         rotate: float = 0.0) -> tuple[Path, Path]:
    """一次 Seedream 调用产出细节图 1:1 与 3:4 两张成品，返回 (方形, 竖版)。

    按图片宽高比分组挑选（不裁切、不缩放）；缺少任一比例或同时出现多张时
    取该比例中体积最大的一张。比例 1% 内的容差只用于分组，目标像素由 refine 等比缩放。
    """
    result = _run_seedream(original, work_dir, prompt, cfg, run_fn, tag,
                           max_edge=max_edge, rotate=rotate)
    pairs = _classify_products(result.products)
    missing = [label for label, found in pairs.items() if not found]
    if missing:
        seen = "、".join(f"{p.name}({_size_text(p)})" for p in result.products) or "无"
        raise RuntimeError(
            f"Seedream 未同时产出 1:1 与 3:4 两张细节图成品（缺少 {'、'.join(missing)}，"
            f"收到：{seen}）"
        )
    return (_largest(pairs["1:1"]), _largest(pairs["3:4"]))


_REFERENCE_HINTS = ("参考", "reference", "ref_", "input", "原图")
_RATIO_TOLERANCE = 0.01


def _is_reference(path: Path) -> bool:
    return any(hint in path.stem.lower() for hint in _REFERENCE_HINTS)


def _size_text(path: Path) -> str:
    try:
        with Image.open(path) as img:
            return f"{img.width}×{img.height}"
    except Exception:
        return "无法读取"


def _ratio_of(path: Path) -> float | None:
    try:
        with Image.open(path) as img:
            width, height = img.size
            return width / height if width > 0 and height > 0 else None
    except Exception:
        return None


def _ratio_bucket(ratio: float | None) -> str | None:
    if ratio is None:
        return None
    if abs(ratio - 1.0) <= _RATIO_TOLERANCE:
        return "1:1"
    if abs(ratio - 0.75) <= _RATIO_TOLERANCE:
        return "3:4"
    return None


def _classify_products(products: list[Path]) -> dict[str, list[Path]]:
    """排除参考图副本后按宽高比分成 1:1 / 3:4 两组。"""
    pairs: dict[str, list[Path]] = {"1:1": [], "3:4": []}
    for path in products:
        if _is_reference(path):
            continue
        bucket = _ratio_bucket(_ratio_of(path))
        if bucket is not None:
            pairs[bucket].append(path)
    return pairs


def _largest(products: list[Path]) -> Path:
    return max(products, key=lambda p: p.stat().st_size)


def _pick_product(products: list[Path]) -> Path:
    """成品挑选：排除参考图/输入图副本后取体积最大那张；全被排除时退回全体最大。"""
    candidates = [p for p in products if not _is_reference(p)]
    pool = candidates or products
    return max(pool, key=lambda p: p.stat().st_size)
