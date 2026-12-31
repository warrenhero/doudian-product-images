"""Seedream 图生图调用：为一张原图生成一次原比例成品。

只负责建工作目录、放入参考图、拼提示词、调用豆包并返回产物；
自检、裁切、超分与后处理由 single_pass 完成。
"""

import shutil
from pathlib import Path
from typing import Callable

from PIL import Image, ImageColor

from pipeline import imaging
from pipeline.config import DoubaoConfig
from pipeline.doubao import DailyLimitReached, RunResult

RunFn = Callable[..., RunResult]

_UNCROPPED_PREAMBLE = (
    "调用 Seedream 图生图（最高像素输出：最高分辨率、最高质量档）优化商品图，只输出 1 张成品；"
    "严格保持参考图原始宽高比、取景范围与主体位置，不裁切、不扩画幅、不加边、不拉伸。"
)
_UNCROPPED_EXECUTION_NOTES = (
    "- 调用 Seedream 时使用最高像素输出（最高分辨率与最高质量档）；保持参考图原始宽高比，"
    "不裁切、不扩画幅。\n"
    "- 除把最终成图原样保存到 `out/` 外，禁止调用其他工具、禁止联网搜索、禁止编写或运行任何其他程序或脚本；"
    "保存后不要执行任何后续动作（包括二次缩放、裁切、拼接、抠图、调色、校验、压缩或重跑）。\n"
    "- 生成并保存结束立即返回。"
)
_MAIN_EXECUTION_NOTES = (
    "- 调用 Seedream 图生图时使用最高像素输出（最高分辨率与最高质量档），并显式选择 Seedream 5.5；"
    "保持参考图原始宽高比，不裁切、不扩画幅。\n"
    "- 除保存成图、上传参考图或成图、下载并保存抠图结果、清理临时文件，以及文末流程要求的"
    "专用抠图（MediaKit remove-image-background）外，禁止调用其他工具、禁止联网搜索、"
    "禁止编写或运行任何其他程序或脚本；抠图后不要缩放、裁切、拼接、调色、校验或重跑。\n"
    "- 最终透明 PNG 保存到 `out/成品图.png` 后立即返回。"
)
_UNCROPPED_WASH_PREAMBLE = (
    "本次必须使用最高像素输出；保持参考图原始宽高比，不裁切、不扩画幅、不加边。"
)
_UNCROPPED_CANVAS = {
    "main": (
        "保持参考图原始宽高比与取景范围，不裁切、不扩画幅、不加边、不拉伸；"
        "主体位置与画面占比和参考图一致，使用最高像素输出。"
    ),
    "detail": (
        "保持参考图原始宽高比与取景范围，不裁切、不扩画幅、不加边、不拉伸；"
        "展示部位、主体位置与画面占比和参考图一致，使用最高像素输出。"
    ),
    "wash": (
        "保持参考图原始宽高比与取景范围，不裁切、不扩画幅、不加边、不拉伸；"
        "标签位置与画面占比和参考图一致，使用最高像素输出。"
    ),
}
_UNCROPPED_OUTPUT_MODE = (
    "- 只调用一次 Seedream 图生图，使用最高像素输出，直接产出 1 张成品；"
    "不要反复生成、择优或换参数重试。\n"
    "- 生成完成后必须把最终成图以文件形式保存到当前工作目录的 `out/` 下"
    "（例如 `out/成品图.png`、`out/成品图.jpg`），确认文件已写入后再结束；"
    "只在回复里返回图片链接不算完成。"
)
_MAIN_OUTPUT_MODE = (
    "- 只做一次图生图生成与一次专用抠图，直接产出 1 张透明底成品；不要反复生成、择优或换参数重试。\n"
    "- 最终成图必须保存为当前工作目录下的 `out/成品图.png`（带 Alpha 的透明 PNG），"
    "确认文件已写入且主体外透明后再结束；只返回图片链接不算完成。"
)
_UNCROPPED_COMPOSITION = {
    "main": (
        "4. 构图、主体占比与取景范围与参考图一致，不缩放、不换角度、不裁切、不扩画幅。"
    ),
    "detail": (
        "4. 构图、主体占比与取景范围与参考图一致，不缩放、不换角度、不裁切、不扩画幅；"
        "面料纹理、缝线与部件原样保留（纹理细节图有明显主褶皱时按下方规则调整为左下→右上45°；"
        "已呈45°保持原样不再旋转；织纹方向与连续性不变；完全平整无可见主折痕时保持原样）。"
    ),
    "wash": "4. 标签位置、朝向与画面占比和参考图一致，不缩放、不旋转、不裁切、不扩画幅。",
}
_TEXTURE_MACRO_NOTE = (
    "（纹理细节图有明显主褶皱时按前文规则调整为左下→右上45°、已呈该方向保持原样，"
    "不得熨平，织纹方向与连续性不变；完全平整无可见主折痕时保持原样；不属于改变构图与取景范围）"
)
_UNCROPPED_OVERRIDE = """## 本次输出硬约束（最高优先级，覆盖前文任何冲突要求）

- 必须使用 Seedream 最高像素输出；只输出 1 张成品，保持原图原始宽高比与比例，不裁切、不扩画幅、不加边、不拉伸、不改变构图与取景范围{texture_note}。
- 只调用一次 Seedream 图生图；必须将模型返回的最终成图原样保存到当前工作目录的 `out/` 下（例如 `out/成品图.png`、`out/成品图.jpg`），确认文件已生成后再结束；只返回图片链接不算完成。
- 除保存成图到 `out/` 外，禁止调用其他工具、联网搜索、编写或运行任何程序或脚本；保存后禁止对成图执行任何后续动作（缩放、裁切、拼接、抠图、调色、校验、压缩、重跑等）。"""
_UNCROPPED_MULTI_COLOR_MAIN = """## 多色主图一致性（原图比例版）

- `in/版型参考.jpg` 是主推色「{base_color}」的原图比例成品，只作为服装版型、衣长/袖长等长短比例、轮廓、袖型与下摆形状、褶皱整理、摆放角度的基准；成品这些内容必须与它一致。
- 取景范围、原始宽高比、主体位置与画面占比仍以本颜色 `in/参考图.jpg` 为准；颜色、面料纹理、缝线、部件结构，以及商标、logo、品牌标志、三角标、印花、刺绣、文字、五金刻字等所有图案与细节，一律以本颜色 `in/参考图.jpg` 为准，只把主推色版型的颜色换成该颜色，不沿用主推色颜色，也不要复制 `in/版型参考.jpg` 的取景。
- `in/版型参考.jpg` 上出现但本颜色 `in/参考图.jpg` 没有的商标、logo、品牌标志、三角标、印花、刺绣、文字或图案，禁止复制到成品上。
- 拉链、纽扣、门襟的开合状态与拉头/纽扣位置以本颜色 `in/参考图.jpg` 为准，不得沿用 `in/版型参考.jpg` 的开合状态或拉头位置；版型基准成品上拉链的拉合程度不能当作本颜色的开合状态。"""
_TRANSPARENT_BG = (
    "最终成品是透明背景（alpha=0）；生成阶段先使用均匀纯白（#FFFFFF）纯色底，"
    "不要画任何场景、地面、墙面、阴影、渐变、亮斑、光晕、反光、脏点、纹理或棋盘格。"
)
_TRANSPARENT_MAIN_OVERRIDE = """## 主图透明背景输出流程（最高优先级，覆盖前文冲突要求）

- 最终成品必须是带真实 Alpha 通道的透明 PNG（RGBA，alpha=0）：主体外完全透明，不是用黑色、白色或灰色不透明底填充，不得输出全不透明的黑底/暗底图，不得画棋盘格、地面或阴影；主体轮廓清晰锐利不虚化、不发糊，无宽幅柔边、白边、灰边或光晕。不得为了透明背景删除或改动服装本身的结构、颜色与细节；挂拍道具按「主图专项要求」去除。
- 图生图工具不能直接输出 Alpha 时，不得只在提示词里写「透明背景生成」冒充透明，按以下两步执行：
  1. 生成纯白底成图：调用图生图工具（image_edit）时显式传 `model_version: "seedream_5.5"`；按工具要求上传参考图或成图，把 `in/参考图.jpg` 上传为可访问 URL 再传入，多色主图同时传入 `in/版型参考.jpg`。只生成 1 张均匀纯白 `#FFFFFF` 平涂背景成图（无杂物、阴影、渐变），保存到工作目录根目录（如 `raw.png`），不要放进 `out/`；不要向该工具要求透明通道，也不要在其提示词里写「透明背景生成」。
  2. 专用抠图：对第 1 步纯白底成图（第1步成图本地路径）执行 `mediakit-cli image remove-image-background --image-url "<第1步成图本地路径>" --scene product --output-format png`，下载返回的 `image_url` 透明 PNG 保存为 `out/成品图.png`；不要传 `need-contour` 或 `need-crop-background`。结束后删除临时文件，`out/` 只保留最终透明成品。
- 仅当图生图工具同时支持参考输入和透明输出时才可一步直出：调用参数开启透明输出（如 `transparent=true`），并在生图提示词末尾原样追加「透明背景生成」六个字；只写提示词或只写模型名不算开启。
- 只生成一次、只抠图一次；不得反复生成、择优或换参数重试。"""
DEFAULT_DETAIL_BG = "#EFEFEF"
_GREY_BG = (
    "背景底色为纯色 {hex}（RGB {r},{g},{b}）平涂：远离主体的空白处颜色均匀一致，"
    "不许出现亮斑、光晕、反光、脏点、纹理或杂乱色块；去掉桌面、地板、桌沿、线缆、"
    "书本、墙面脏点等一切杂物，清理后平滑一致，不得留下擦除或补画痕迹，"
    "不要把背景涂到主体或主体边缘。\n"
    "但必须保留参考图中主体平铺/放置在台面上的真实接触阴影与自然投影：不得抹掉或漂白成无影平涂，"
    "不要出现主体外一片死白或只剩生硬抠图边；阴影按棚拍柔光保持浅淡柔和、自然过渡，可适度减淡，"
    "不得过黑、过硬或明显加重；不要新增参考图没有的暗影或脏污。\n"
    "背景必须干净：禁止任何涂抹、笔刷/笔触痕迹、修补块、色块、雾化或突兀的明暗不均；"
    "真实投影形成的连续明暗过渡不属于污渍或明暗不均。"
)
_KEEP_BG = "背景保持参考图原样，不换背景、不重绘背景；只处理面料本身的褶皱。"
_WASH_BG = (
    "背景是干净的中性浅色平涂（接近纯白/浅灰，RGB 约 244,244,244）：任何位置颜色一致，"
    "不要渐变、亮斑、光晕、反光、脏点、纹理。去掉衣服绒面、手指、线头、桌面等一切杂物，"
    "标签四周留出均匀留白。"
)
_STITCH_ZIPPER_RULES = (
    "- 走线保真：车线/缝线/暗线/明线/压线/绗线/锁边线的位置、走向、针距、粗细、数量与颜色必须与参考图一致；"
    "暗线、藏线保持隐蔽不外露，不得把暗线改成明线；明线/压线/绗线/肩缝明线保持明线做法，"
    "不得改成暗线、藏线、消失或弱化；不得把车线提亮、改成撞色线、加粗、描深"
    "或新增明线/装饰线，也不得删除、合并或重排原有车线。\n"
    "- 拉链保真：拉链齿、拉链外侧挡布/门襟布/风琴挡条、拉头、锁头、拉片的数量、位置与形状原样保留，"
    "拉链齿、拉头、锁头、拉片的材质（金属/树脂/尼龙等）、色泽、光泽、齿距与大小比例必须与参考图一致，"
    "深灰、枪黑、藏青、古铜等深色拉链/拉头/锁头/拉片不得提亮成亮银、浅银或发白，银色不得变黑或变金，"
    "哑光不得变亮面；同色哑光树脂/尼龙拉链不得改成亮银金属链或金属锁头，"
    "拉链布带/挡布颜色不变；"
    "不得放大、加粗、改细或改材质；不得去掉、省略、缩短或合并挡布；"
    "拉链头/拉片上的图案、字母、数字、刻纹与压印不得改变，"
    "不重绘、不磨平、不改字、不替换成素面（仅前文另有明确避让要求的标志除外）。\n"
    "- 开合状态保真：参考图里拉链拉到哪个位置、是否闭合，成品必须完全一致；参考图拉链已拉合到领口顶部的，"
    "成品同样拉合到领口顶部、拉头停在领顶原位、立领/领口两侧合拢，不得把拉链拉开、"
    "不得让领口或前襟分开露出更多里布，也不得把拉头下移；参考图拉链敞开的，成品也不得擅自拉合。"
    "纽扣、按扣、门襟、口袋拉链的开合状态同样保持参考图原样。"
)
_EDGE_FINISH_RULES = (
    "- 袖口/下摆收边保真：袖口、裤脚、下摆收边方式（锁边/包边/卷边/折边/罗纹收口）、"
    "锁边线圈针脚、边缘轮廓与织纹延伸按原图保留，不得改成平滑折边或光面无针脚，"
    "不得抹平边缘罗纹；罗纹下摆/袖口/领口等辅料及拼接、包边、毛边颜色、明暗与材质与参考图一致，"
    "不得压暗、偏暖、偏灰或改成其他材质。\n"
)
_COLOR_FIDELITY_RULES = (
    "- 颜色保真（最高优先级）：服装主体颜色必须与参考图一致，保持参考图的色相、冷暖、明度与饱和度；"
    "不得整体压暗、加深、变深灰/炭灰/黑色，不得提亮、偏黄、偏暖、偏棕、提饱和、加对比度或套滤镜，"
    "也不得为了立体感/高级感加深颜色或加重阴影；银灰/香槟/冷灰等中性色不得改成深灰/黑或金黄/暖棕；"
    "罗纹下摆/袖口/领口、拼接、里布等异材质部位同样保持原色原材质，"
    "不得把中性灰罗纹压暗成深灰/暖棕或单独提亮压暗；仅允许光影明暗自然变化。\n"
)
_MATERIAL_FINISH_RULES = (
    "- 面料光泽保真（最高优先级）：哑光面料保持哑光柔和漫反射（如哑光尼龙、棉、呢料、磨砂皮），"
    "不得变成光面、油亮、塑料感或出现镜面高光/强烈反光；光面/漆皮/缎面保持原有光泽与反射，"
    "不得改成哑光或磨砂；不得新增高光、提亮反光或抛光褶皱，褶皱只保留自然明暗。\n"
)
_SOFT_STUDIO_LIGHT_RULES = (
    "- 柔光棚拍（最高优先级）：室内摄影棚柔光漫反射，整体低到中等对比；"
    "亮面不过曝、保留纹理颜色，暗部阴影浅淡柔和、不过黑过硬；"
    "不用强烈侧光/聚光/硬阴影或高对比；颜色材质纹理仍按参考图保真。\n"
)
_COLLAR_PLACKET_RULES = (
    "- 领口与门襟逐边保真：领口/翻领/立领逐边按参考图同侧保留，翻折方向、张开角度、"
    "领高领宽、边缘形状与遮挡关系与同侧一致，不得把左领与右领对调、拉平、合并或重画成其他领型；"
    "不得把参考图敞开的领口强行合拢。"
    "门襟的左右搭叠方向、宽窄、开合状态、敞开宽度、拉链/纽扣位置与露出的内里范围按参考图原样保留，"
    "不得擅自合拢、拉开或改形。\n"
)
_DETAIL_COLLAR_RULES = (
    "- 细节图领口逐边保真：逐边保留同侧领型、翻折方向、"
    "张开角度与高低宽窄，不得镜像、对称化、拉平、合并或重画成其他领型；"
    "参考图领口本身左右不对称敞开的，保持原样不对称，不要强行整理对称。\n"
)
_MAIN_COLLAR_SYMMETRY_RULES = (
    "- 主图领口对称整理（仅主图，覆盖上条对领口外形的保真限制）：保持原领型（立领/翻领/毛领）、领高领宽、"
    "翻折方向与开合状态不变，以衣身中轴为基准把凌乱、歪斜的领口/立领/毛领整理得规整对称："
    "左右领片与毛领的高度、宽度、外翻角度、轮廓弧线、毛量蓬松度左右一致，消除一边高一低、"
    "单侧外翻过大、塌陷或堆叠杂乱；敞开的领口不得借此合拢，门襟搭叠方向不变。\n"
)
_TEXTURE_MACRO_RULE = (
    "- 所有纹理细节图主褶皱走向（最高优先级，覆盖前文保留原图折痕、不熨平、不新增褶皱等要求）："
    "参考图有明显主褶皱/主折痕/波浪起伏时，主褶皱/主折痕必须沿从左下角到右上角的斜45°方向布局"
    "（不得左上→右下、水平或垂直）；主褶皱已呈左下→右上斜45°的，保持该走向与形态原样不动，"
    "不再旋转、翻转、镜像或重排；其余方向必须整体调整为左下→右上斜45°；"
    "允许重排主褶皱的走向、疏密与位置。调整时保留褶皱的立体起伏与自然明暗阴影，不得熨平、压平、抹平、变浅或删除，"
    "也不得新增杂乱碎褶；但只限主褶皱本身：针织/罗纹等竖向织纹、平纹/斜纹/格纹/条纹/灯芯绒等织纹方向必须与参考图一致，"
    "不得随褶皱旋转、斜切、重绘或改向，纱线粗细与行距不变；"
    "织纹必须沿布面连续贯通，不得拉丝、错位、断层、拼接或局部抹平；"
    "光泽、颜色与质感与参考图一致，画幅与取景范围不变。"
    "织纹保真高于褶皱调整：仅当参考图是完全平整的平铺面料微距/满幅织纹特写、没有任何可见主折痕/折线/波浪起伏时，"
    "才保持参考图原样不调整褶皱；只要能看到明显主折痕/隆起/波浪，就按上述规则调整走向，"
    "若调整会改变织纹走向/密度/颗粒则优先保留织纹，仅调整主褶走向与立体形态；"
    "任何情况下不得把斜纹重绘成平纹/针织，不得把细密织纹磨平、变模糊或变成粗纹。\n"
)
_MAIN_GUIDANCE = f"""## 主图专项要求（最高优先级）

- 去除挂拍道具：去掉参考图中的衣架、挂钩、领标上的衣架钩等挂拍道具，成品中不得出现；被衣架/挂钩遮挡的领口内里、肩线与原图服装本身可见的领标按原有结构自然补全，其余暴露处按周围面料素净延续，不得新增参考图没有的领标、标签、织带、挂耳、小标、贴布或装饰片，不得把衣架上的字母/品牌字样画到衣物上；不得因此改动领型、肩线或臆造其他部件，不新增帽中缝、拼缝、压线、帽檐折边、褶皱或新帽型/领型。
- 去除临时固定物：拍照时固定版型用的别针、珠针、定型针、白色小圆点/大头针、夹子、胶带等临时固定物全部去除，按周围面料自然补全；不得误删纽扣、按扣、铆钉、水钻、钻链、钻饰、刺绣、贴布等服装原有部件；原图衣身已有的刺绣字母、同色暗纹logo、织唛小标也须原位保留（浅色款同样清晰），不得误当白色圆点删除。
- 主图开合状态保真：拉链、纽扣、按扣、门襟保持参考图的开合状态与拉头/纽扣位置；参考图拉链拉合到领口顶部的，成品必须仍然拉合到顶部、立领两侧合拢；去除衣架后只自然补全被遮挡的内里，不得借机把拉链拉开、让领口或前襟分开（去除挂钩同理）。
- 样式遵循：遵循参考图与整体观感，不重新设计款式；除上一条去除挂拍道具后的补全外，不生成参考图上看不见或不存在的细节，不臆造、补画。
- 结构保真：缝线、绗线、压线、拉链、门襟、口袋、罗纹等结构的位置、走向、粗细、颜色与参考图一致，不加重、不加粗，不新增或删除缝线。
{_STITCH_ZIPPER_RULES}
{_EDGE_FINISH_RULES}
{_COLLAR_PLACKET_RULES}
{_MAIN_COLLAR_SYMMETRY_RULES}
{_COLOR_FIDELITY_RULES}{_MATERIAL_FINISH_RULES}{_SOFT_STUDIO_LIGHT_RULES}- 版型与比例：版型保持成人款，不画成童装或幼态；衣长、袖长、裤长、裙长与参考图统一，不拉长缩短。整体外轮廓高宽比与参考图一致；挂拍或垂挂保持垂挂轮廓并做左右对称整理（不得只去背景/抠图而原样照搬歪斜版型）：保持原图外轮廓、肩宽、衣宽、袖型外扩角度与下摆位置，只把歪斜不对称的一侧整理对称；原图袖子自然贴衣身垂落、版型窄长直筒的（如针织衫、打底衫），保持袖子顺直贴身下垂、窄长高宽比与完整衣长，不得把袖子/袖口向外撑开、撑宽肩线衣身或缩短衣身，不得修成上窄下宽的A字摆、喇叭摆或伞摆；原图自然外扩/宽松/喇叭袖型保持原外扩角度与宽度，不得以对称为由把袖子收窄拉直或拉长衣身；以衣身中轴为基准，两侧肩线、袖子、袖口、衣身宽度、下摆、领口/立领/毛领、门襟、兜帽、口袋左右一致，整体扶正不歪斜，衣身不一边宽一边窄、不歪斜；不得改成展开平铺，不得额外撑宽或压短。
- 轮廓与垂感：主体轮廓清晰锐利不虚化、不发糊，无宽幅柔边、雾状白边或光晕；衣袖顺原图自然垂落（原图贴身顺直下垂的保持贴身顺直，不得向外张开），原图按设计外扩的保持外扩角度；左右长度、角度、袖口高度一致，不变弧形、鼓包或意外外翘；衣身保持自然下垂感，中轴垂直不硬撑；只纠正歪斜不对称一侧，不改袖型角度、衣宽与长短比例。
- 构图完整：主体居中、完整，不偏居下方或一侧；保持参考图原始取景范围与主体占画面的自然比例，不得为填满画面而拉宽衣身、拉长袖子或改变服装宽高比（1:1/3:4 裁切会由后续裁切自动收紧构图并控制空白）。
- 呈现质量：产品清晰、完整、居中，真实面料质感，不塑料感、不过度平滑；光影通透自然，配色高级克制，画风贴合目标市场审美，不添加原图没有的道具或布景。"""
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
        return _TRANSPARENT_BG
    if kind == "wash":
        return _WASH_BG
    if has_background:
        return _detail_bg_text(detail_bg)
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
                 brand_avoid: str = "", base_color: str = "",
                 shape_ref: bool = False) -> str:
    """只构建原比例单图 Seedream 提示词。"""
    avoid_mode = brand_avoid if (kind == "detail" and
                                 brand_avoid in ("crop", "prompt")) else ""
    texture_rule = _TEXTURE_MACRO_RULE if kind == "detail" else ""
    canvas = _UNCROPPED_CANVAS.get(kind, _UNCROPPED_CANVAS["main"])
    composition = _UNCROPPED_COMPOSITION.get(
        kind, _UNCROPPED_COMPOSITION["main"])
    output_mode = (_MAIN_OUTPUT_MODE if kind == "main"
                   else _UNCROPPED_OUTPUT_MODE)
    preamble = _UNCROPPED_PREAMBLE
    execution_notes = (_MAIN_EXECUTION_NOTES if kind == "main"
                       else _UNCROPPED_EXECUTION_NOTES)
    if kind == "wash":
        rendered = (_wash_template(template)
                    .replace("{{preamble}}", preamble)
                    .replace("{{execution_notes}}", execution_notes)
                    .replace("{{wash_preamble}}", _UNCROPPED_WASH_PREAMBLE)
                    .replace("{{wash_execution_notes}}", _UNCROPPED_EXECUTION_NOTES)
                    .replace("{{part}}", part)
                    .replace("{{color}}", color or "")
                    .replace("{{output_mode}}", output_mode)
                    .replace("{{canvas}}", canvas)
                    .replace("{{canvas_rule}}", "")
                    .replace("{{composition}}", composition)
                    .replace("{{background}}", background_text(kind, has_background)))
        return f"{rendered.rstrip()}\n\n{_UNCROPPED_OVERRIDE.format(texture_note='')}\n"
    iron_text = (
        "先看款式再动图：必须美化整理，保留款式识别度，不得只去背景而原样照搬歪斜版型。明显的褶皱、压痕必须熨平；"
        "正面平铺或挂拍/垂挂、拍到完整衣服时，必须把左右调对称——两侧袖长与角度、领口、门襟、"
        "兜帽、下摆、口袋对齐，不要歪斜、不要一边长一边短；挂拍或垂挂只纠正歪斜不对称一侧，"
        "保持原图垂挂轮廓、袖型原本角度（贴身顺直下垂的保持贴身、不外张；原图外扩的保持外扩角度）"
        "与整体高宽比，不得改成平铺、收窄拉直自然外扩/宽松袖子或撑宽压短。"
        "肩线、门襟、下摆、袖口自然顺直。原图直筒窄长款保持衣身两侧基本竖直平行，"
        "不做成A字摆、喇叭摆或伞摆。收腰款修出清晰腰线，"
        "轮廓利落；宽松款保留松弛轮廓，不要硬收腰。以电商商品图为目标：干净、挺括、有质感、"
        "好看为主，只保留必要的自然立体感，不拉成木板；不改变款式结构、颜色和部件数量。"
        if iron else
        "不要熨平任何褶皱：布料原有的褶皱、堆叠和压迫感保持原样。"
    )
    beautify_text = (
        "必须进行可见的美化整理——明显褶皱熨平、整体扶正；拍到完整衣服时按款式左右对称整理"
        "（两侧袖子角度与长度、领口、门襟、兜帽、下摆、口袋左右一致；挂拍或垂挂只纠正歪斜不对称一侧，"
        "保持原图垂挂轮廓、袖型原本角度（贴身顺直下垂的保持贴身、不外张；原图外扩的保持外扩角度）"
        "与整体长宽比例，不改成平铺、不把自然外扩/宽松的袖子收窄拉直、不撑宽衣身），"
        "收腰款修出腰线；但不得改变款式结构、颜色与部件数量。"
        if iron else
        "保持参考图原样：不熨平褶皱、不调整对称、不修腰线；只允许去掉背景杂物（如适用）。"
    )
    if kind == "detail":
        iron_text = ("细节图以参考图为准：不要整烫、熨平、压平或抹平主褶皱及人工做的展示折痕；"
                     "只整理无关碎褶、线头与杂乱阴影；主褶皱按下方纹理专项规则调整走向并保留立体起伏，"
                     "已呈左下→右上45°的保持原样不再旋转，织纹方向与连续性不变。")
        beautify_text = ("细节图保持参考图原样：不熨平褶皱、不做整衣对称整理、不修腰线；"
                         "只清理背景杂物与杂乱碎褶，主褶皱按下方纹理专项规则处理，不改款式结构、颜色与材质。")
    detail_text = ""
    if kind == "detail":
        background = ("背景与角落平整柔化，只清理杂物、线头与脏影；"
                      "保留台面真实接触阴影与自然投影，保持浅淡柔和，"
                      "不得抹掉阴影或漂白成无影平涂。")
        fidelity = (
            "- 材质保真（最高优先级）：面料材质、织法纹理（平纹/斜纹/针织/绒面等）、"
            "纹理粗细与走向、颗粒感、光泽与颜色必须与参考图完全一致，原样保留；"
            "不得重绘、替换或强化面料纹理，不得把一种织纹改成另一种，"
            "不得新增参考图没有的纹理、压纹、格纹或滤镜感。\n"
            "- 部件与构图保真：严格按参考图还原画面中出现的部件（袖筒、袖口、领口、拉链、"
            "纽扣等）的数量、位置、朝向与遮挡关系，一个部位只出现一次；"
            "不得复制、镜像、拼接或新增部件（例如把一只袖子生成两只），"
            "不得新增参考图没有的领标、标签、织带、挂耳、小标、贴布、搭扣或装饰片；"
            "主体位置与画面占比和参考图一致，不裁切、不扩画幅。\n"
            + _STITCH_ZIPPER_RULES + "\n"
            + _EDGE_FINISH_RULES
            + _COLLAR_PLACKET_RULES
            + _DETAIL_COLLAR_RULES
            + _COLOR_FIDELITY_RULES
            + _MATERIAL_FINISH_RULES
            + _SOFT_STUDIO_LIGHT_RULES
        )
        if avoid_mode:
            fidelity = fidelity.replace("拉链、纽扣等", "拉链等")
        if iron and not has_background:
            detail_text = (fidelity +
                "- 材质特写专项：保持参考图原始朝向、构图、宽高比与取景范围，"
                "不旋转、不裁切、不扩画幅。\n"
                "- 折痕先看参考原图：保留人工特意做的折痕/造型褶皱（最多一两处），"
                "不要熨平、弱化或删除，也不新增多余褶皱；真实质感、配色高级、棚拍柔光、低对比。\n"
                + texture_rule
            )
        elif iron:
            detail_text = (fidelity +
                "- 折痕先看参考原图：保留主褶皱立体起伏，不得熨平、压平或变浅消失；"
                "主褶皱走向按下方纹理专项规则调整（已呈左下→右上45°保持原样）；"
                f"{background}真实质感、配色高级、棚拍柔光、低对比。\n"
                + texture_rule
            )
        else:
            detail_text = (fidelity +
                f"- 背景与边角平整：{background}衣物本身的褶皱保持参考图原样，不额外熨平。\n"
                + texture_rule
            )
        fallback = ""
        if "{{output_mode}}" not in template:
            fallback += f"\n{output_mode}"
        if "{{composition}}" not in template:
            fallback += f"\n{composition}"
        if fallback:
            detail_text += fallback + "\n"
    main_text = _MAIN_GUIDANCE if kind == "main" else ""
    rendered = (_without_wash(template)
                .replace("{{preamble}}", preamble)
                .replace("{{execution_notes}}", execution_notes)
                .replace("{{part}}", part)
                .replace("{{color}}", color or "该颜色")
                .replace("{{output_mode}}", output_mode)
                .replace("{{canvas}}", canvas)
                .replace("{{canvas_rule}}", "")
                .replace("{{composition}}", composition)
                .replace("{{background}}", background_text(kind, has_background,
                                                             detail_bg))
                .replace("{{beautify}}", beautify_text)
                .replace("{{detail}}", detail_text)
                .replace("{{iron}}", iron_text)
                .replace("{{main}}", main_text))
    if main_text and "{{main}}" not in template:
        rendered = f"{rendered.rstrip()}\n\n{main_text}\n"
    if kind == "main":
        blocks = [_TRANSPARENT_MAIN_OVERRIDE]
    elif avoid_mode:
        blocks = [_BRAND_AVOID_UNCROPPED]
    else:
        blocks = [_UNCROPPED_OVERRIDE.format(
            texture_note=_TEXTURE_MACRO_NOTE if kind == "detail" else "")]
    if shape_ref and kind == "main":
        blocks.append(_UNCROPPED_MULTI_COLOR_MAIN.format(
            base_color=base_color or "主推色"))
    return f"{rendered.rstrip()}\n\n" + "\n\n".join(blocks) + "\n"


def _save_reference(source: Path, dest: Path, max_edge: int) -> Path:
    """把参考图转正、铺白（透明 PNG 不能变黑）并缩到 max_edge 存成 JPEG。"""
    with imaging.open_upright(Path(source)) as img:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            canvas = Image.new("RGB", rgba.size, (255, 255, 255))
            canvas.paste(rgba, (0, 0), rgba)
            rgb = canvas
        else:
            rgb = img.convert("RGB")
        rgb.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        rgb.save(dest, "JPEG", quality=95)
    return dest


class SeedreamError(RuntimeError):
    """Seedream 调用未成功；code 为 RunResult.error 枚举值，detail 为 CLI 输出摘要。"""

    def __init__(self, code: str, detail: str = ""):
        self.code = str(code or "unknown")
        self.detail = str(detail or "").strip()
        message = f"Seedream 失败（{self.code}）"
        if self.detail:
            message = f"Seedream 失败（{self.code}：{self.detail}）"
        super().__init__(message)


def _run_seedream(original: Path, work_dir: Path, prompt: str, cfg: DoubaoConfig,
                  run_fn: RunFn, tag: str, max_edge: int = 4000,
                  extra_refs: list[tuple[str, Path]] | None = None) -> RunResult:
    """建工作目录、放参考图并调用一次豆包，返回原始结果。"""
    work = Path(work_dir) / "seedream" / tag
    in_dir, out_dir = work / "in", work / "out"
    for path in (in_dir, out_dir):
        if path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True)
    _save_reference(original, in_dir / "参考图.jpg", max_edge)
    for filename, path in extra_refs or []:
        _save_reference(Path(path), in_dir / Path(filename).name, max_edge)
    result = run_fn(work, prompt, cfg)
    if result.error == "daily_limit":
        raise DailyLimitReached("今天的出图次数已达上限")
    if not result.ok:
        raise SeedreamError(result.error or "unknown",
                            getattr(result, "detail", ""))
    return result


def generate(original: Path, work_dir: Path, prompt: str, cfg: DoubaoConfig,
             run_fn: RunFn, tag: str, max_edge: int = 4000,
             shape_reference: Path | None = None) -> Path:
    """生成一张原比例成品并返回路径；失败抛 SeedreamError / DailyLimitReached。"""
    extra: list[tuple[str, Path]] = []
    if shape_reference is not None:
        extra.append(("版型参考.jpg", Path(shape_reference)))
    result = _run_seedream(original, work_dir, prompt, cfg, run_fn, tag,
                           max_edge=max_edge, extra_refs=extra or None)
    return _pick_product(result.products)


# out/ 可能残留输入参考图副本：只排除与输入同名的参考文件；Seedream 可能按输入名
# 产出 参考图_1x1.jpg / 参考图_3x4.jpg，前缀含“参考”不能当副本排除。
_INPUT_REFERENCE_STEMS = frozenset({"参考图", "成品参考", "版型参考", "颜色参考"})


def _is_reference(path: Path) -> bool:
    return path.stem.strip().lower() in _INPUT_REFERENCE_STEMS


def _pick_product(products: list[Path]) -> Path:
    """成品挑选：排除参考图/输入图副本后取体积最大那张；全被排除时退回全体最大。"""
    candidates = [p for p in products if not _is_reference(p)]
    pool = candidates or products
    return max(pool, key=lambda p: p.stat().st_size)
