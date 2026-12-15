"""飞书卡片：构建审核卡片并经 lark-cli 发送。

所有外部调用走参数列表（不拼 shell 字符串），并通过 run_fn 注入以便测试。
"""

import json
import subprocess
import sys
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


def _card(title: str, template: str, text: str, actions: list[dict], img_key: str | None) -> dict:
    elements: list[dict] = []
    if img_key:
        elements.append({"tag": "img", "img_key": img_key,
                         "alt": {"tag": "plain_text", "content": "对照图"}})
    elements.append({"tag": "div", "text": {"tag": "lark_md", "content": text}})
    if actions:
        elements.append({"tag": "action", "actions": actions})
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": template, "title": {"tag": "plain_text", "content": title}},
        "elements": elements,
    }


def build_review_card(product: str, version: int, stats: dict, summary: str,
                      task_id: str, *, img_key: str | None = None, review_round: int,
                      review_url: str | None = None,
                      console_url: str | None = None,
                      archived: bool = False, callbacks: bool = False) -> dict:
    """送审卡：逐图审核链接；callbacks=True 时才附带卡片按钮。

    archived=True 表示成品已自动归档到 03_成图，卡片文案改为「已归档·请复核」。
    """
    lines = [f"原图 {stats.get('orig', '-')} 张 → 精修 {stats.get('refined', '-')} 张"
             f" → 细节图 {stats.get('douyin', '-')} 张"]
    if stats.get("size"):
        lines.append(f"尺码表：{stats['size']}")
    if summary:
        lines.append(summary)
    if archived:
        lines.append("成品已自动归档到 03_成图；请复核，标为不合格的图会移出成图并重做。")
    if review_url:
        lines.append(f"[逐图审核：选择每张图的最终版本]({review_url})")
        if not archived:
            lines.append("请逐图选择后提交；确认整版合格后再归档。")
    if console_url:
        lines.append(f"[统一控制台：排队、进度与失败原因]({console_url})")
    if not callbacks:
        lines.append("审核只走控制台逐图审核页；卡片仅作通知。")
    actions = [
        _button("整版合格", "approve", task_id, version, "primary", review_round),
        _button("不合格", "reject", task_id, version, "danger", review_round),
    ] if callbacks else []
    title = (f"商品图已归档 · 请复核 · {product} · {version_label(version)}" if archived
             else f"商品图待审 · {product} · {version_label(version)}")
    return _card(title, "blue" if archived else "green", "\n".join(lines),
                 actions, img_key)


def build_blocked_card(product: str, version: int, failures: list[str], task_id: str,
                       *, img_key: str | None = None, review_round: int,
                       console_url: str | None = None, callbacks: bool = False) -> dict:
    """待处理卡：自动重跑用尽仍未通过；callbacks=False 时只引导去控制台。"""
    lines = ["以下图经自动重跑仍未通过验收："] + [f"· {item}" for item in failures]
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
                 "\n".join(lines), actions, img_key)


def build_reject_form(product: str, version: int, images: list[str], task_id: str,
                      *, review_round: int) -> dict:
    """不合格后的表单卡：勾选需重做的图 + 修改意见，提交动作仍为 reject。"""
    options = [{"text": {"tag": "plain_text", "content": name}, "value": name}
               for name in images]
    form = {
        "tag": "form",
        "name": "reject_form",
        "elements": [
            {"tag": "multi_select_static", "name": "checker",
             "placeholder": {"tag": "plain_text", "content": "勾选需重做的图"},
             "options": options},
            {"tag": "input", "name": "input", "input_type": "multiline_text",
             "placeholder": {"tag": "plain_text", "content": "修改意见（可选）"}},
            {"tag": "button", "name": "submit", "form_action_type": "submit",
             "type": "primary", "text": {"tag": "plain_text", "content": "提交"},
             "value": {"task_id": task_id, "version": version, "round": review_round,
                       "action": "reject"}},
        ],
    }
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "red",
                   "title": {"tag": "plain_text",
                             "content": f"不合格 · {product} · {version_label(version)}"}},
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md",
                                    "content": "选择需重做的图并填写修改意见后提交"}},
            form,
        ],
    }


def upload_image(path: Path, run_fn: SubprocessFn | None = None,
                 *, lark_cli: str = "lark-cli", identity: str = "") -> str:
    """上传图片取得 img_key（供卡片内嵌）。lark-cli 拒绝绝对路径，故在文件所在目录执行。"""
    run = run_fn or _run_in(path.parent)
    cmd = [lark_cli, "im", "images", "create", *_as_args(identity),
           "--data", '{"image_type":"message"}', "--file", path.name]
    code, output = run(cmd)
    key = _parse_key(output, "image_key") if code == 0 else None
    if key is None:
        raise RuntimeError(f"图片上传失败 {path.name}: {output}")
    return key


def send_card(chat_id: str, card: dict, run_fn: SubprocessFn | None = None,
              *, lark_cli: str = "lark-cli", identity: str = "") -> str:
    """发送交互卡片，返回 message_id。"""
    cmd = [lark_cli, "im", "+messages-send", *_as_args(identity), "--chat-id", chat_id,
           "--msg-type", "interactive", "--content", json.dumps(card, ensure_ascii=False)]
    code, output = (run_fn or _run_in(None))(cmd)
    message_id = _parse_key(output, "message_id") if code == 0 else None
    if message_id is None:
        raise RuntimeError(f"飞书卡片发送失败: {output}")
    return message_id


def send_text(chat_id: str, text: str, run_fn: SubprocessFn | None = None,
              *, lark_cli: str = "lark-cli", identity: str = "") -> str:
    """发送文本消息，返回 message_id。"""
    cmd = [lark_cli, "im", "+messages-send", *_as_args(identity), "--chat-id", chat_id,
           "--text", text]
    code, output = (run_fn or _run_in(None))(cmd)
    message_id = _parse_key(output, "message_id") if code == 0 else None
    if message_id is None:
        raise RuntimeError(f"飞书消息发送失败: {output}")
    return message_id


def send_images(chat_id: str, paths: list[Path], run_fn: SubprocessFn | None = None,
                *, lark_cli: str = "lark-cli", identity: str = "") -> list[str]:
    """按顺序逐张发送图片消息，返回成功的 message_id 列表；单张失败只记 stderr 并跳过。"""
    message_ids: list[str] = []
    for path in paths:
        run = run_fn or _run_in(path.parent)
        cmd = [lark_cli, "im", "+messages-send", *_as_args(identity), "--chat-id", chat_id,
               "--image", path.name]
        code, output = run(cmd)
        message_id = _parse_key(output, "message_id") if code == 0 else None
        if message_id is None:
            sys.stderr.write(f"飞书图片发送失败 {path.name}: {output}\n")
            continue
        message_ids.append(message_id)
    return message_ids
