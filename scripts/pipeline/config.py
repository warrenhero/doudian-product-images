import dataclasses
import os
import re
import shutil
import time as _time
from dataclasses import dataclass
from datetime import time
from pathlib import Path

import yaml

_WATERMARK_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

# 统一控制台端口：审核看板、管理面板、服务控制都在同一个 Web 应用里。
UNIFIED_PORT = 8765
# config.yaml 每次保存前的备份最多保留份数（按时间保留最新的）。
CONFIG_BACKUP_KEEP = 10


@dataclass(frozen=True)
class DoubaoConfig:
    cli: str
    timeout_seconds: int
    occupied_retries: int
    occupied_retry_delay: int
    kill_gui: bool
    kill_image: str
    work_max_edge: int
    daily_task_limit: int
    parallel_tasks: int = 3        # 同款内并发生图数（线程池上限）
    model: str | None = None       # None/空 表示用账号默认模型；"Auto" 为自动选型
    effort: str | None = None      # None/空 表示思考深度自动（客户端决定）
    permission_mode: str | None = None  # always_allow 免弹窗；None 交给客户端默认


@dataclass(frozen=True)
class FeishuConfig:
    chat_id: str
    review_timeout_hours: int
    expire_hours: int
    lark_cli: str
    identity: str = "bot"
    """lark-cli 身份：bot（默认，机器人发消息）/ user / 空 = 用 CLI 默认身份。"""

    callbacks: bool = False
    """是否消费卡片按钮回调；默认关闭，审核只走控制台。"""


@dataclass(frozen=True)
class ReferenceConfig:
    enabled: bool
    max_images: int
    archive_root: Path


@dataclass(frozen=True)
class IntakeConfig:
    table_ext: tuple[str, ...]
    thumb_edge: int
    thumb_quality: int


@dataclass(frozen=True)
class ReviewConfig:
    """逐图审核页：路由并入统一控制台（端口与 console 相同）。"""

    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = UNIFIED_PORT
    base_url: str = ""        # 留空时自动用局域网 IP；填公网/内网穿透地址可跨网访问
    token_hours: int = 72
    auto_archive: bool = True   # 审核通过的成品是否自动归档
    tunnel_enabled: bool = False    # 公网隧道默认关闭，需要时在控制台手动开启
    tunnel_provider: str = "tunnelmole"


@dataclass(frozen=True)
class ConsoleConfig:
    """统一控制台：队列/成品/逐图审核/系统设置，绑非回环地址时必须带访问口令。"""

    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = UNIFIED_PORT
    token: str = ""                  # 留空时自动生成到 <staging>/console_token.txt
    token_required: bool | None = None  # None＝非回环监听时自动要求口令


@dataclass(frozen=True)
class BoardConfig:
    """飞书多维表格控制面：审核结论从表里回流，任务状态投影到表里。

    base_token / task_table_id / prompt_table_id 由 scripts/setup_board.py 首次建表后写回；
    identity 用 user（base 命令按登录用户身份读写，与 feishu.identity=bot 并存）。
    """

    enabled: bool = False
    base_token: str = ""
    task_table_id: str = ""
    prompt_table_id: str = ""       # 「品类提示词」表；空时只用本地提示词文件
    prompt_view_url: str = ""       # 品类提示词表直达链接
    image_table_id: str = ""        # 已弃用：旧版两表模式兼容保留
    review_view_url: str = ""      # 群通知里带的审核表链接
    upload_images: bool = True     # false = 只写审核结论，成品图不上云
    lark_cli: str = "lark-cli"
    identity: str = "user"
    max_tasks: int = 2             # 一次巡视最多处理几款（豆包工作定时任务约 30 分钟一次）


@dataclass(frozen=True)
class ServiceConfig:
    """执行器调度：自动处理默认关闭，只在运行窗口内启动/保持执行器。"""

    auto_enabled: bool = False
    run_window: tuple[time, time] = (time(19, 0), time(8, 0))
    scan_seconds: int = 5


@dataclass(frozen=True)
class WatermarkConfig:
    """细节图水印：文案为空不绘制；字号/位置按 1200×1200 画布定义。"""

    text: str = ""
    font: str = "msyh.ttc"
    size: int = 68
    color: str = "#FFFFFF"
    position_y: float = 0.5


@dataclass(frozen=True)
class DetailConfig:
    """细节图版式：统一背景色与上下留白像素（默认 #EFEFEF，上下各 10px）。"""

    background: str = "#EFEFEF"
    padding_top: int = 10
    padding_bottom: int = 10


@dataclass(frozen=True)
class FontsConfig:
    """字体设置：size_chart 为尺码图字体（空表示沿用 rules/size.yaml 默认）。"""

    size_chart: str = ""


@dataclass(frozen=True)
class Config:
    watch_root: Path
    staging_root: Path
    settle_seconds: int
    run_window: tuple[time, time]
    doubao: DoubaoConfig
    feishu: FeishuConfig
    verify: dict
    reference: ReferenceConfig
    watch_layout: str = "dated"
    input_dir: str = ""
    intake: IntakeConfig = IntakeConfig((".xlsx", ".xls", ".csv"), 1280, 85)
    variants: tuple[str, ...] = ("iron",)
    review: ReviewConfig = ReviewConfig()
    console: ConsoleConfig = ConsoleConfig()
    board: BoardConfig = BoardConfig()
    service: ServiceConfig = ServiceConfig()
    watermark: WatermarkConfig = WatermarkConfig()
    detail: DetailConfig = DetailConfig()
    fonts: FontsConfig = FontsConfig()
    update_repo: str = ""             # GitHub Releases 仓库 owner/repo；留空用 updater 常量
    prompts_root: Path | None = None  # 留空时用技能自带 assets/prompts（只读默认）
    state_root: Path | None = None    # 运行时状态目录；None 时沿用 staging_root（兼容旧配置）


def _parse_time(text: str) -> time:
    hour, minute = text.split(":")
    return time(int(hour), int(minute))


def _watermark_config(data: dict) -> WatermarkConfig:
    """读取并清洗水印配置；旧工作区没有该段或值非法时回落默认值。"""
    raw = data.get("watermark") if isinstance(data.get("watermark"), dict) else {}
    text = str(raw.get("text") or "").strip()
    font = str(raw.get("font") or "").strip() or "msyh.ttc"
    try:
        size = int(raw.get("size", 68))
    except (TypeError, ValueError):
        size = 68
    size = min(300, max(12, size))
    color = str(raw.get("color") or "").strip()
    if not _WATERMARK_COLOR_RE.match(color):
        color = "#FFFFFF"
    try:
        position_y = float(raw.get("position_y", 0.5))
    except (TypeError, ValueError):
        position_y = 0.5
    position_y = min(1.0, max(0.0, position_y))
    return WatermarkConfig(text=text, font=font, size=size, color=color,
                           position_y=position_y)


def _detail_config(data: dict) -> DetailConfig:
    """读取并清洗细节图设置；缺失或非法值回落默认（#EFEFEF，上下各 10px）。"""
    raw = data.get("detail") if isinstance(data.get("detail"), dict) else {}
    background = str(raw.get("background") or "").strip()
    if not _WATERMARK_COLOR_RE.match(background):
        background = "#EFEFEF"
    background = background.upper()

    def padding(key: str) -> int:
        value = raw.get(key, 10)
        if isinstance(value, bool):
            return 10
        if isinstance(value, int):
            number = value
        elif isinstance(value, float) and value.is_integer():
            number = int(value)
        elif isinstance(value, str):
            text = value.strip()
            if not (text.isascii() and text.isdigit() and len(text) <= 4):
                return 10
            number = int(text)
        else:
            return 10
        return number if 0 <= number <= 300 else 10

    return DetailConfig(background=background,
                        padding_top=padding("padding_top"),
                        padding_bottom=padding("padding_bottom"))


def _fonts_config(data: dict) -> FontsConfig:
    """读取字体设置；缺失或非法时回落默认（尺码图字体使用规则默认）。"""
    raw = data.get("fonts") if isinstance(data.get("fonts"), dict) else {}
    size_chart = str(raw.get("size_chart") or "").strip()
    return FontsConfig(size_chart=size_chart)


_LEGACY_VERIFY_SIZES = {
    "size_default": ([4000, 4000], [1200, 1200]),
    "size_tie": ([5982, 5982], [1200, 1200]),
    "detail_size": ([6000, 4000], [1200, 1200]),
}


def _migrate_verify(verify: dict) -> dict:
    """旧工作区 config.yaml 仍写着旧成品尺寸时迁移到 1200×1200；自定义尺寸保留。"""
    if not isinstance(verify, dict):
        return verify
    migrated = dict(verify)
    for key, (legacy, current) in _LEGACY_VERIFY_SIZES.items():
        value = migrated.get(key)
        try:
            size = [int(v) for v in value] if isinstance(value, (list, tuple)) else None
        except (TypeError, ValueError):
            size = None
        if size == legacy:
            migrated[key] = list(current)
    return migrated


def load_config(path: Path) -> Config:
    """读取 config.yaml，缺任何一段或字段都抛 KeyError。"""
    path = Path(path)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    watch = data["watch"]
    staging = data["staging"]
    doubao = data["doubao"]
    reference = data["reference"]
    feishu = data["feishu"]
    verify = _migrate_verify(data["verify"])

    start, end = watch["run_window"]
    try:
        parallel_tasks = max(1, int(doubao.get("parallel_tasks", 3)))
    except (TypeError, ValueError):
        parallel_tasks = 3
    intake = data.get("intake") or {}
    review = data.get("review") or {}
    console = data.get("console") or {}
    board = data.get("board") if isinstance(data.get("board"), dict) else {}
    service = data.get("service") or {}
    update = data.get("update") if isinstance(data.get("update"), dict) else {}
    service_start, service_end = service.get("run_window") or (start, end)
    return Config(
        watch_root=Path(watch["root"]),
        staging_root=Path(staging["root"]),
        settle_seconds=watch["settle_seconds"],
        run_window=(_parse_time(start), _parse_time(end)),
        watch_layout=str(watch.get("layout", "dated")),
        input_dir=str(watch.get("input_dir", "")),
        intake=IntakeConfig(
            table_ext=tuple(str(e).lower() for e in intake.get(
                "table_ext", [".xlsx", ".xls", ".csv"])),
            thumb_edge=int(intake.get("thumb_edge", 1280)),
            thumb_quality=int(intake.get("thumb_quality", 85)),
        ),
        variants=tuple(str(v) for v in (data.get("variants") or ["iron"])),
        review=ReviewConfig(
            enabled=bool(review.get("enabled", True)),
            host=str(review.get("host", "0.0.0.0")),
            port=UNIFIED_PORT,
            base_url=str(review.get("base_url", "")),
            token_hours=int(review.get("token_hours", 72)),
            auto_archive=bool(review.get("auto_archive", True)),
            tunnel_enabled=bool(review.get("tunnel_enabled", False)),
            tunnel_provider=str(review.get("tunnel_provider", "tunnelmole")),
        ),
        console=ConsoleConfig(
            enabled=bool(console.get("enabled", True)),
            host=str(console.get("host", "0.0.0.0")),
            port=UNIFIED_PORT,
            token=str(console.get("token", "")),
            token_required=(None if console.get("token_required") is None
                            else bool(console.get("token_required"))),
        ),
        board=BoardConfig(
            enabled=bool(board.get("enabled", False)),
            base_token=str(board.get("base_token") or "").strip(),
            task_table_id=str(board.get("task_table_id") or "").strip(),
            prompt_table_id=str(board.get("prompt_table_id") or "").strip(),
            prompt_view_url=str(board.get("prompt_view_url") or "").strip(),
            image_table_id=str(board.get("image_table_id") or "").strip(),
            review_view_url=str(board.get("review_view_url") or "").strip(),
            upload_images=bool(board.get("upload_images", True)),
            lark_cli=str(board.get("lark_cli") or feishu.get("lark_cli") or "lark-cli"),
            identity=str(board.get("identity") or "user"),
            max_tasks=max(1, int(board.get("max_tasks", 2))),
        ),
        service=ServiceConfig(
            auto_enabled=bool(service.get("auto_enabled", False)),
            run_window=(_parse_time(service_start), _parse_time(service_end)),
            scan_seconds=max(1, int(service.get("scan_seconds", 5))),
        ),
        doubao=DoubaoConfig(
            cli=doubao["cli"],
            timeout_seconds=doubao["timeout_seconds"],
            occupied_retries=doubao["occupied_retries"],
            occupied_retry_delay=doubao["occupied_retry_delay"],
            kill_gui=doubao["kill_gui"],
            kill_image=doubao["kill_image"],
            work_max_edge=doubao["work_max_edge"],
            daily_task_limit=doubao["daily_task_limit"],
            parallel_tasks=parallel_tasks,
            model=doubao.get("model"),
            effort=doubao.get("effort"),
            permission_mode=doubao.get("permission_mode"),
        ),
        feishu=FeishuConfig(
            chat_id=feishu["chat_id"],
            review_timeout_hours=feishu["review_timeout_hours"],
            expire_hours=feishu["expire_hours"],
            lark_cli=feishu["lark_cli"],
            identity=("bot" if feishu.get("identity") is None
                      else str(feishu.get("identity"))),
            # 默认开着：执行器启动时会自动探测，飞书应用没订阅回调就自动降级成纯通知
            callbacks=bool(feishu.get("callbacks", True)),
        ),
        verify=verify,
        watermark=_watermark_config(data),
        detail=_detail_config(data),
        fonts=_fonts_config(data),
        update_repo=str(update.get("repo") or "").strip(),
        reference=ReferenceConfig(
            enabled=reference["enabled"],
            max_images=reference["max_images"],
            archive_root=Path(reference["archive_root"]),
        ),
        # 提示词放在工作区（config.yaml 同级的 prompts/），首次运行由安装流程落盘
        prompts_root=Path(data.get("prompts_root") or path.resolve().parent / "prompts"),
        state_root=(Path(data["state"]["root"])
                    if isinstance(data.get("state"), dict) and data["state"].get("root")
                    else None),
    )


def resolve_paths(cfg: Config, repo_root: Path) -> Config:
    """把 config.yaml 里的相对路径按技能仓库根解析成绝对路径。"""
    repo_root = Path(repo_root)

    def absolute(path: Path) -> Path:
        return path if path.is_absolute() else repo_root / path

    return dataclasses.replace(
        cfg,
        watch_root=absolute(cfg.watch_root),
        staging_root=absolute(cfg.staging_root),
        state_root=absolute(cfg.state_root) if cfg.state_root else None,
        prompts_root=absolute(cfg.prompts_root) if cfg.prompts_root else None,
        reference=dataclasses.replace(cfg.reference,
                                      archive_root=absolute(cfg.reference.archive_root)),
    )


def patch_config_file(path: Path, mutate) -> Path:
    """备份后用 YAML 原子写回 config.yaml，返回备份文件路径。

    mutate(data) 直接修改解析后的字典；写入采用同目录临时文件 + os.replace，
    避免控制台保存设置时留下半截配置。
    """
    path = Path(path)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("config.yaml 顶层必须是对象")
    mutate(data)

    stamp = _time.strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    index = 1
    while backup.exists():
        backup = path.with_name(f"{path.name}.bak-{stamp}-{index}")
        index += 1
    shutil.copy2(path, backup)

    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                       encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    _prune_backups(path)
    return backup


def _prune_backups(path: Path, keep: int = CONFIG_BACKUP_KEEP) -> None:
    """只保留最近 keep 份 .bak-* 备份，避免每次保存设置都在工作区堆积。"""
    try:
        backups = sorted(
            path.parent.glob(f"{path.name}.bak-*"),
            key=lambda item: item.stat().st_mtime, reverse=True)
        for old in backups[max(1, keep):]:
            old.unlink(missing_ok=True)
    except OSError:
        pass
