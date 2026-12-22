"""工作区：首次运行自动建目录、拷模板、装依赖、检查登录。

默认位置：Windows 优先 ``D:\\ange_doubao_workspace``（无 D 盘时用用户目录），
macOS/Linux 用 ``~/ange_doubao_workspace``；环境变量 ``PRODUCT_IMAGE_WORKSPACE`` 可覆盖。
所有操作幂等：已存在的文件不覆盖，重复运行只补缺失项。
"""

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from pipeline.proc import find_cli, no_window
from pipeline.prompts import ensure_prompts

SKILL_ROOT = Path(__file__).resolve().parents[2]
ASSETS = SKILL_ROOT / "assets" / "workspace"
WORKSPACE_ENV = "PRODUCT_IMAGE_WORKSPACE"
WORKSPACE_NAME = "ange_doubao_workspace"
TEMPLATE_DIR = "_商品图片模板"
LIBRARY_DIR = "商品素材库"
REFERENCE_DIR = "_参考图库"
VENV_DIR = ".venv"
STAGING_SUBDIR = Path(".state") / "staging"
STATE_SUBDIR = Path(".state")
REQUIREMENTS = SKILL_ROOT / "scripts" / "requirements.txt"
# 依次尝试的 pip 源：环境变量优先，然后是常用国内镜像，最后官方源
PIP_INDEXES = (
    os.environ.get("PIP_INDEX_URL", "https://pypi.tuna.tsinghua.edu.cn/simple"),
    "https://mirrors.aliyun.com/pypi/simple",
    "https://mirrors.ustc.edu.cn/pypi/simple",
    "",
)

# 模板里的占位文件不搬进工作区
_SKIP_NAMES = {".gitkeep", "bash.exe.stackdump", "desktop.ini", "Thumbs.db"}


@dataclass
class BootstrapResult:
    """首次运行/补齐工作的结果；notes 是给用户看的提示（登录、缺失工具等）。"""

    root: Path
    created: list[str] = field(default_factory=list)
    copied: list[str] = field(default_factory=list)
    config_path: Path | None = None
    first_run: bool = False
    python: Path | None = None
    deps_ok: bool = False
    deps_installed: bool = False
    tools: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def default_root() -> Path:
    """Windows 取 D 盘根目录（无 D 盘退用户目录），其他系统取用户主目录。"""
    override = os.environ.get(WORKSPACE_ENV)
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        base = Path("D:/") if Path("D:/").exists() else Path.home()
    else:
        base = Path.home()
    return (base / WORKSPACE_NAME).resolve()


def default_config_path() -> Path:
    """默认工作区的 config.yaml 路径（模板 assets/config.yaml 只用于首次生成，不能直接运行）。"""
    return default_root() / "config.yaml"


def venv_python(root: Path) -> Path:
    """工作区虚拟环境里的 python 路径（不保证存在）。"""
    root = Path(root)
    if os.name == "nt":
        return root / VENV_DIR / "Scripts" / "python.exe"
    return root / VENV_DIR / "bin" / "python"


def _copy_tree(src: Path, dst: Path, result: BootstrapResult) -> None:
    """按相对路径复制模板：目录全部建出，文件只补缺失项，占位文件不复制。"""
    for path in sorted(src.rglob("*")):
        if path.is_dir():
            (dst / path.relative_to(src)).mkdir(parents=True, exist_ok=True)
            continue
        if path.name in _SKIP_NAMES or path.name.startswith("."):
            continue
        target = dst / path.relative_to(src)
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        result.copied.append(str(target.relative_to(result.root)))


def _patch_config_text(text: str, library: str, staging: str, reference: str,
                       state: str = "") -> str:
    """没有 PyYAML 时按模板文本替换路径，保证首装能生成 config。"""
    def quote(value: str) -> str:
        return f'"{Path(value).as_posix()}"'

    text = re.sub(r'(?m)^(\s+root:\s*)"[^"]*"',
                  lambda m: m.group(1) + quote(library), text, count=1)
    text = re.sub(r'(?m)^(staging:\s*\{root:\s*)"[^"]*"',
                  lambda m: m.group(1) + quote(staging), text, count=1)
    if state:
        text = re.sub(r'(?m)^(state:\s*\{root:\s*)"[^"]*"',
                      lambda m: m.group(1) + quote(state), text, count=1)
    return re.sub(r'(archive_root:\s*)"[^"]*"',
                  lambda m: m.group(1) + quote(reference), text, count=1)


def _write_config(root: Path, result: BootstrapResult) -> Path:
    """按模板生成工作区 config.yaml；已存在则不覆盖。

    当前解释器没有 PyYAML 时按文本替换路径写入，不依赖第三方库。
    """
    path = root / "config.yaml"
    if path.exists():
        result.config_path = path
        return path
    template = SKILL_ROOT / "assets" / "config.yaml"
    library = str(root / LIBRARY_DIR)
    staging = str(root / STAGING_SUBDIR)
    state = str(root / STATE_SUBDIR)
    reference = str(root / REFERENCE_DIR)
    try:
        import yaml
    except ImportError:
        try:
            text = _patch_config_text(template.read_text(encoding="utf-8"),
                                      library, staging, reference, state)
            path.write_text(text, encoding="utf-8", newline="\n")
        except OSError as exc:
            raise RuntimeError(f"生成 config.yaml 失败：{exc}") from exc
    else:
        data = yaml.safe_load(template.read_text(encoding="utf-8"))
        data["watch"]["root"] = library
        data["staging"]["root"] = staging
        data.setdefault("state", {})["root"] = state
        data["reference"]["archive_root"] = reference
        path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                        encoding="utf-8", newline="\n")
    result.config_path = path
    return path


def _import_check(platform: str | None = None) -> str:
    """依赖探测脚本；Windows 托盘还需要 pystray，缺它时控制台正常但托盘不显示。"""
    names = "PIL, numpy, cv2, yaml"
    if (platform or sys.platform) == "win32":
        names += ", pystray"
    return f"import {names}"


def _deps_probe(python: Path) -> tuple[bool, str]:
    """检查依赖是否可导入；不可用时返回最后一个错误行，便于告诉用户卡在哪。"""
    try:
        proc = subprocess.run([str(python), "-c", _import_check()],
                              capture_output=True, timeout=120, creationflags=no_window())
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if proc.returncode == 0:
        return True, ""
    detail = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    return False, detail[-1] if detail else f"exit {proc.returncode}"


def _deps_ok(python: Path) -> bool:
    return _deps_probe(python)[0]


def _ensure_venv(root: Path, result: BootstrapResult) -> Path | None:
    python = venv_python(root)
    if python.exists():
        return python
    try:
        proc = subprocess.run([sys.executable, "-m", "venv", str(root / VENV_DIR)],
                              capture_output=True, timeout=300, creationflags=no_window())
    except (OSError, subprocess.SubprocessError) as exc:
        result.notes.append(f"创建虚拟环境失败：{exc}")
        return None
    if proc.returncode != 0 or not python.exists():
        result.notes.append("创建虚拟环境失败，将使用系统 Python 安装依赖。")
        return None
    result.created.append(VENV_DIR)
    return python


def _pip_install(python: Path, result: BootstrapResult, *, user: bool = False) -> bool:
    """按镜像顺序装 requirements；失败时把最后一个错误留给 notes。"""
    base = [str(python), "-m", "pip", "install", "--disable-pip-version-check",
            "--retries", "2", "--timeout", "30",
            "-r", str(REQUIREMENTS)]
    if user:
        base.append("--user")
    errors: list[str] = []
    seen: set[str] = set()
    for index in PIP_INDEXES:
        if index in seen:
            continue
        seen.add(index)
        cmd = base + (["-i", index] if index else [])
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=1800,
                                  creationflags=no_window())
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"{index or 'PyPI'}: {exc}")
            continue
        if proc.returncode == 0:
            result.deps_installed = True
            return True
        detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
        lines = detail.splitlines()
        errors.append(f"{index or 'PyPI'}: {lines[-1] if lines else f'exit {proc.returncode}'}")
    shown = "；".join(errors[-2:]) if errors else "未知错误"
    result.notes.append(f"依赖安装失败：{shown}")
    return False


def ensure_dependencies(root: Path, result: BootstrapResult, install: bool) -> None:
    """确保 Pillow/numpy/opencv/PyYAML 可用；系统 Python 够用就不建 venv。"""
    if _deps_ok(Path(sys.executable)):
        result.python = Path(sys.executable)
        result.deps_ok = True
        return
    if not install:
        result.notes.append("依赖不完整，且指定了 --no-install；未创建虚拟环境。")
        return
    python = _ensure_venv(root, result)
    target = python or Path(sys.executable)
    if _pip_install(target, result) and _deps_ok(target):
        result.python = target
        result.deps_ok = True
        return
    system = Path(sys.executable)
    if target != system and _pip_install(system, result, user=True) and _deps_ok(system):
        result.python = system
        result.deps_ok = True
        return
    result.python = target
    _, why = _deps_probe(target)
    result.notes.append(f"依赖仍不可用（{why}）：请点「一键安装」重试，或让豆包工作修复安装环境。")


def check_tools() -> dict[str, str]:
    """查找外部命令行：豆包与飞书。

    用 find_cli 而不是 shutil.which：npx 安装的 lark-cli 落在 ~/.lark-cli/bin，
    装完没重开窗口时不在 PATH 里，用 which 会误判为未安装而跳过建群。
    """
    tools: dict[str, str] = {}
    for key, names in (("doubao", ("doubao", "doubao.cmd")),
                       ("lark", ("lark-cli", "lark-cli.cmd"))):
        for name in names:
            found = find_cli(name)
            if found:
                tools[key] = found
                break
    return tools


def _login_notes(result: BootstrapResult) -> None:
    """首次运行提醒登录；工具缺失时给出安装/检查方式。"""
    doubao = result.tools.get("doubao")
    lark = result.tools.get("lark")
    if doubao:
        result.notes.append("请确认豆包已登录：终端执行 doubao login（按提示扫码/授权）。")
    else:
        result.notes.append("未找到豆包 CLI（doubao/doubao.cmd）：安装并登录后才能生图。")
    if lark:
        result.notes.append("请确认飞书已登录：终端执行 lark-cli auth login。")
    else:
        result.notes.append("未找到 lark-cli：送审卡片与群消息不可用，安装后重新运行。")


def ensure_workspace(root: Path | None = None, *, install_deps: bool = True) -> BootstrapResult:
    """创建/补齐工作区并返回结果；首次运行会自动生成模板、目录与 config。"""
    root = Path(root).resolve() if root else default_root()
    result = BootstrapResult(root=root)
    if not ASSETS.is_dir():
        raise FileNotFoundError(f"缺少模板资源目录：{ASSETS}")
    result.first_run = not root.exists()
    root.mkdir(parents=True, exist_ok=True)

    for sub in (TEMPLATE_DIR, LIBRARY_DIR, REFERENCE_DIR, STAGING_SUBDIR, STATE_SUBDIR):
        path = root / sub
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
            result.created.append(str(sub))

    _copy_tree(ASSETS / TEMPLATE_DIR, root / TEMPLATE_DIR, result)
    _copy_tree(ASSETS / LIBRARY_DIR, root / LIBRARY_DIR, result)
    if (ASSETS / REFERENCE_DIR).is_dir():
        _copy_tree(ASSETS / REFERENCE_DIR, root / REFERENCE_DIR, result)

    # 提示词落到工作区：之后客户可直接在控制台改，升级只补缺失文件
    prompts_dir = root / "prompts"
    if not prompts_dir.exists():
        result.created.append("prompts")
    for rel in ensure_prompts(prompts_dir):
        result.copied.append(f"prompts/{rel}")

    result.tools = check_tools()
    # 先备好依赖再写 config：干净环境里 PyYAML 可能还没装
    ensure_dependencies(root, result, install_deps)
    _write_config(root, result)
    _ensure_feishu_group(result)
    if result.first_run:
        _login_notes(result)
    return result


def create_review_group(config_path: Path, python: str | Path | None = None) -> str:
    """调用 ensure_group.py 建群并写回 chat_id；返回一句提示，失败或无输出返回空串。

    用已装好依赖的解释器执行，避免系统 Python 缺 PyYAML。
    """
    if not config_path:
        return ""
    script = SKILL_ROOT / "scripts" / "ensure_group.py"
    try:
        proc = subprocess.run(
            [str(python or sys.executable), str(script), "--config", str(config_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=180, creationflags=no_window(),
            # ensure_group.py 写管道默认用系统 locale（中文 Windows 是 GBK），
            # 这里固定 UTF-8，避免中文提示乱码
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def _ensure_feishu_group(result: BootstrapResult) -> None:
    """config 没有 chat_id 时建群并写回；用已装好依赖的解释器跑，失败只记提示。"""
    if not result.config_path or not result.python:
        return
    if not (result.tools.get("lark")):
        result.notes.append("未找到 lark-cli，暂未创建审核群；装好后重新运行会自动创建。")
        return
    note = create_review_group(result.config_path, result.python)
    if note:
        result.notes.append(note)
