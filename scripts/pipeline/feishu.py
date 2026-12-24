"""飞书卡片：构建审核卡片并经 lark-cli 发送。

所有外部调用走参数列表（不拼 shell 字符串），并通过 run_fn 注入以便测试。
"""

import json
import subprocess
from pathlib import Path
from typing import Callable

from pipeline.proc import no_window, resolve_cli
from pipeline.versioning import version_label

SubprocessFn = Callable[[list[str]], tuple[int, str]]

_TIMEOUT = 120


def _run_in(cwd: Path | None) -> SubprocessFn:
    """真实执行 lark-cli；超时映射为 (124, "timeout")，启动失败映射为 (127, 原因)。"""

    def run(cmd: list[str]) -> tuple[int, str]:
        cmd = [resolve_cli(cmd[0]), *cmd[1:]]
        try:
            proc = subprocess.run(
                cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                errors="replace",
                timeout=_TIMEOUT, creationflags=no_window(),
            )
        except subprocess.TimeoutExpired:
            return 124, "timeout"
        except OSError as exc:
            return 127, str(exc)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")

    return run


def _find_key(node, key: str) -> str | None:
    """在 lark-cli 的 JSON 输出中递归查找第一个字符串值，兼容外层包装。"""
    if isinstance(node, dict):
        value = node.get(key)
        if isinstance(value, str):
            return value
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_key(child, key)
        if found:
            return found
    return None


def _parse_key(output: str, key: str) -> str | None:
    """在混合输出中找第一个可解析的 JSON 对象并取 key。

    lark-cli 会在 JSON 前打印 `uploading image: …` 之类的进度行，整段
    `json.loads` 会失败；逐字符起点尝试 raw_decode，跳过非 JSON 噪声。
    """
    decoder = json.JSONDecoder()
    start = output.find("{")
    while start != -1:
        try:
            data, _end = decoder.raw_decode(output, start)
        except json.JSONDecodeError:
            start = output.find("{", start + 1)
            continue
        found = _find_key(data, key)
        if found:
            return found
        start = output.find("{", start + 1)
    return None


def _as_args(identity: str) -> list[str]:
    """`--as` 只在显式配置身份时传；旧版 lark-cli 不支持该 flag 时留空即可。"""
    return ["--as", identity] if identity else []


def _button(label: str, action: str, task_id: str, version: int, style: str,
            review_round: int) -> dict:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": style,
        "value": {"task_id": task_id, "version": version, "round": review_round,
                  "action": action},
    }


def _card(title: str, template: str, text: str, actions: list[dict]) -> dict:
    elements: list[dict] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": text}},
    ]
    if actions:
        elements.append({"tag": "action", "actions": actions})
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": template, "title": {"tag": "plain_text", "content": title}},
        "elements": elements,
    }


def build_review_card(product: str, version: int, stats: dict, summary: str,
                      *, review_url: str | None = None,
                      console_url: str | None = None,
                      archived: bool = False) -> dict:
    """送审卡：只作通知，逐图审核统一走控制台链接（不附预览图、不挂按钮）。

    archived=True 表示成品已自动归档到 03_成图，卡片文案改为「已归档·请复核」。
    """
    lines = [f"原图 {stats.get('orig', '-')} 张 → 精修 {stats.get('refined', '-')} 张"
             f" → 细节图 {stats.get('douyin', '-')} 张"]
    if stats.get("size") and stats["size"] not in ("已生成", "未提供"):
        lines.append(f"尺码表：{stats['size']}")
    if summary:
        lines.append(summary)
    failed = stats.get("failed", 0)
    if failed:
        lines.append(f"成品不完整：本次有 {failed} 张图未通过或未生成。")
    if archived:
        if failed:
            lines.append("部分成品已自动归档到 03_成图；请复核，标为不合格的图会移出成图并重做。")
        else:
            lines.append("成品已自动归档到 03_成图；请复核，标为不合格的图会移出成图并重做。")
    elif failed:
        lines.append("存在未通过的图片，未自动归档；请到控制台查看失败原因并审核。")
    else:
        lines.append("已完成，请审核。")
    if review_url:
        lines.append(f"[逐图审核：选择每张图的最终版本]({review_url})")
        if not archived:
            lines.append("请逐图选择后提交；确认整版合格后再归档。")
    if console_url:
        lines.append(f"[统一控制台：排队、进度与失败原因]({console_url})")
    lines.append("审核只走控制台逐图审核页；卡片仅作通知。")
    title = (f"商品图已归档 · 请复核 · {product} · {version_label(version)}" if archived
             else f"商品图待审 · {product} · {version_label(version)}")
    return _card(title, "blue" if archived else "green", "\n".join(lines), [])


def build_blocked_card(product: str, version: int, failures: list[str], task_id: str,
                       *, review_round: int,
                       console_url: str | None = None, callbacks: bool = False) -> dict:
    """待处理卡：自动重跑用尽仍未通过；callbacks=False 时只引导去控制台。"""
    lines = [f"以下图经自动重跑仍未通过验收（共 {len(failures)} 张）："]
    lines += [f"· {str(item).replace(chr(10), ' ')}" for item in failures]
    if console_url:
        lines.append(f"[统一控制台：继续重跑 / 人工接手 / 暂不处理]({console_url})")
    else:
        lines.append("请在统一控制台里选择继续重跑、人工接手或暂不处理。")
    actions = [
        _button("继续重跑", "retry", task_id, version, "primary", review_round),
        _button("人工接手", "manual", task_id, version, "default", review_round),
        _button("暂不处理", "skip", task_id, version, "default", review_round),
    ] if callbacks else []
    return _card(f"商品图待处理 · {product} · {version_label(version)}", "orange",
                 "\n".join(lines), actions)


def _as_rejected(output: str) -> bool:
    """lark-cli 拒绝 `--as`：旧版不认识该参数，或受限构建不允许指定身份。"""
    text = output.lower()
    return "--as" in text and any(
        hint in text for hint in ("unknown flag", "not permitted", "not supported"))


def _send(cmd_fn, run: SubprocessFn, identity: str) -> tuple[str | None, str]:
    """执行发送；`--as` 被 lark-cli 拒绝时去掉该参数用默认身份重试一次。"""
    code, output = run(cmd_fn(identity))
    message_id = _parse_key(output, "message_id") if code == 0 else None
    if message_id is None and identity and _as_rejected(output):
        code, output = run(cmd_fn(""))
        message_id = _parse_key(output, "message_id") if code == 0 else None
    return message_id, output


def send_card(chat_id: str, card: dict, run_fn: SubprocessFn | None = None,
              *, lark_cli: str = "lark-cli", identity: str = "") -> str:
    """发送交互卡片，返回 message_id。"""
    content = json.dumps(card, ensure_ascii=False)

    def cmd(as_identity: str) -> list[str]:
        return [lark_cli, "im", "+messages-send", *_as_args(as_identity),
                "--chat-id", chat_id, "--msg-type", "interactive", "--content", content]

    message_id, output = _send(cmd, run_fn or _run_in(None), identity)
    if message_id is None:
        raise RuntimeError(f"飞书卡片发送失败: {output}")
    return message_id


def send_text(chat_id: str, text: str, run_fn: SubprocessFn | None = None,
              *, lark_cli: str = "lark-cli", identity: str = "") -> str:
    """发送文本消息，返回 message_id。"""
    def cmd(as_identity: str) -> list[str]:
        return [lark_cli, "im", "+messages-send", *_as_args(as_identity),
                "--chat-id", chat_id, "--text", text]

    message_id, output = _send(cmd, run_fn or _run_in(None), identity)
    if message_id is None:
        raise RuntimeError(f"飞书消息发送失败: {output}")
    return message_id
