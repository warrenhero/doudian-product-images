"""lark-cli 登录（控制台调用）：未初始化时先 config init --new，再 auth login。

lark-cli 新版首次使用必须初始化：`config init --new` 会打印授权链接并阻塞，浏览器完成
授权后进程才继续。初始化与登录的输出必须边跑边打印，否则链接会卡在缓冲区里。

日志开头会打印实际使用的 CLI 路径与 workspace 相关环境变量：lark-cli 把配置按 workspace
存放，登录、查状态、发消息必须落在同一份配置上，否则会出现「登录成功但控制台显示未登录」。
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from pipeline.proc import no_window

ENV_KEYS = ("HERMES_HOME", "OPENCLAW_HOME", "LARK_CLI_HOME", "LARK_CLI_WORKSPACE")


def _run(cmd: list[str], timeout: int) -> tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, creationflags=no_window())
    output = (proc.stdout or "") + (proc.stderr or "")
    sys.stdout.write(output)
    sys.stdout.flush()
    return proc.returncode, output


def _stream(cmd: list[str]) -> tuple[int, str]:
    """逐行转发输出：config init 会阻塞等待浏览器授权，链接必须实时可见。"""
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        bufsize=1, creationflags=no_window(),
    )
    lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        lines.append(line)
        sys.stdout.write(line)
        sys.stdout.flush()
    return proc.wait(), "".join(lines)


def _needs_init(output: str) -> bool:
    lowered = output.lower()
    return "not_configured" in lowered or "not configured" in lowered


def _show_env(cli: str) -> None:
    parts = [f"CLI: {cli}"]
    for key in ENV_KEYS:
        value = os.environ.get(key)
        if value:
            parts.append(f"{key}={value}")
    print("[i] " + " | ".join(parts))
    # 登录与控制台的其它 lark-cli 调用必须用同一份 workspace，否则会出现
    # 「登录成功但控制台仍显示未登录」；这里只打印，不改环境。
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    # 控制台任务管道按 UTF-8 读取；lark-cli 的二维码用 ▀ 等字符，不能按 GBK 写
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="lark-cli 登录")
    parser.add_argument("--cli", default="lark-cli", help="lark-cli 可执行文件")
    parser.add_argument("--config", help="工作区 config.yaml；登录后自动补建审核群")
    args = parser.parse_args(argv)

    _show_env(args.cli)
    code, shown = _run([args.cli, "config", "show"], 60)
    if _needs_init(shown):
        print("[i] 未找到应用配置，开始初始化；授权链接稍后打印，浏览器完成后自动继续 …")
        sys.stdout.flush()
        code, _ = _stream([args.cli, "config", "init", "--new"])
        if code != 0:
            print(f"[X] lark-cli 初始化失败（退出码 {code}）")
            return code or 1
        code, shown = _run([args.cli, "config", "show"], 60)
        if _needs_init(shown):
            print("[X] 初始化进程已结束，但当前环境仍读不到配置。"
                  "通常是初始化时的 workspace/profile 与控制台不一致；"
                  "请在本窗口对应的同一用户下重新执行 `lark-cli config init --new`。")
            return 1

    code, _ = _stream([args.cli, "auth", "login"])
    if code != 0:
        print(f"[X] lark-cli 登录失败（退出码 {code}）")
        return code or 1
    _run([args.cli, "auth", "status"], 60)
    print("[i] lark-cli 登录完成。")
    # 登录成功后补建审核群：安装阶段 lark-cli 可能还没装或还没登录，这是最后一道兜底。
    if args.config:
        from pipeline.workspace import create_review_group
        note = create_review_group(Path(args.config), sys.executable)
        if note:
            print(f"[i] {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
