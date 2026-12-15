"""启动公网隧道并把地址写给看板。

  python scripts/tunnel.py                              # 默认 tunnelmole，读仓库 config.yaml
  python scripts/tunnel.py --config D:\\ange_doubao_workspace\\config.yaml
  python scripts/tunnel.py --provider serveo
  python scripts/tunnel.py --provider cloudflare --exe D:\\tools\\cloudflared.exe

地址写入配置里 `staging.root/review_public_url.txt`，必须与执行器用的是同一份配置，
否则执行器发卡时读不到，会退回局域网 IP。临时隧道每次启动地址都会变化，退出时删除
`review_public_url.txt`；需要稳定地址请用 Cloudflare 命名隧道或把 `config.yaml` 的
`review.base_url` 固定成自有域名。Cloudflare 免费临时隧道近期常返回 429；serveo 匿名
转发约 10 分钟过期；pinggy 60 分钟过期且传输量稍大会被断开。默认 tunnelmole。

隧道进程掉线后会自动重连：免费隧道常被服务端直接关闭（tunnelmole 免费模式不会自动
重连，进程会静默退出），这里负责重新拉起并把新地址写回文件。重启期间旧地址立即失效，
已经发出去的卡片链接需要重发才会用上新地址。

公网暴露范围：本机 8765 的看板页面与 token 接口。token 即口令，链接不要外传。
"""

import argparse
import dataclasses
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pipeline.config import load_config  # noqa: E402
from pipeline.proc import no_window  # noqa: E402
from pipeline.review_dashboard import public_url_file  # noqa: E402

SSH = ["ssh", "-o", "StrictHostKeyChecking=accept-new",
       "-o", "ServerAliveInterval=30"]
RESTART_DELAY = 5.0        # 掉线后首次重连等待
RESTART_MAX_DELAY = 60.0   # 连续重连失败时的最长等待

PROVIDERS = {
    "tunnelmole": {
        "cmd": ["npx", "-y", "tunnelmole", "{port}"],
        "url": re.compile(r"https://[-\w]+\.tunnelmole\.net"),
        "note": "tunnelmole 免费隧道无 60 分钟限制，浏览器无警告页；进程退出地址即失效。",
    },
    "serveo": {
        "cmd": SSH + ["-R", "80:127.0.0.1:{port}", "serveo.net"],
        "url": re.compile(r"https://[-\w]+\.serveousercontent\.com"),
        "note": "serveo 匿名转发约 10~12 分钟过期；注册 SSH key 可固定子域名。",
    },
    "pinggy": {
        "cmd": SSH + ["-p", "443", "-R0:127.0.0.1:{port}", "qr@a.pinggy.io"],
        "url": re.compile(r"https://[-\w]+\.free\.pinggy\.net"),
        "note": "pinggy 免费隧道 60 分钟后失效，且传输量稍大时会被远端断开。",
    },
    "localhostrun": {
        "cmd": SSH + ["-R", "80:127.0.0.1:{port}", "nokey@localhost.run"],
        "url": re.compile(r"https://[-\w]+\.app\.lhr\.life"),
        "note": "localhost.run 免费隧道带宽很低，大图可能加载缓慢。",
    },
    "cloudflare": {
        "cmd": ["{exe}", "tunnel", "--url", "http://127.0.0.1:{port}", "--no-autoupdate"],
        "url": re.compile(r"https://[-\w]+\.trycloudflare\.com"),
        "note": "Cloudflare 免费临时隧道近期常返回 429，可稍后重试。",
    },
}


def resolve_paths(cfg):
    def absolute(path: Path) -> Path:
        return path if path.is_absolute() else REPO_ROOT / path

    return dataclasses.replace(cfg, staging_root=absolute(cfg.staging_root))


def _clear_url(out_file: Path, public_url: str) -> None:
    """隧道退出后删掉自己写过的地址，避免执行器继续发已经失效的链接。"""
    try:
        if out_file.is_file() and public_url and out_file.read_text(
                encoding="utf-8").strip() == public_url:
            out_file.unlink()
    except OSError:
        pass


def run_provider(cmd: list[str], provider: dict, out_file: Path) -> tuple[str, int]:
    """跑一次隧道进程：流式转发输出、拿到地址就落盘，进程退出时返回 (地址, 退出码)。"""
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", bufsize=1,
                            creationflags=no_window())
    public_url = ""
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stderr.write(line)
            if not public_url:
                match = provider["url"].search(line)
                if match:
                    public_url = match.group(0)
                    out_file.parent.mkdir(parents=True, exist_ok=True)
                    out_file.write_text(public_url + "\n", encoding="utf-8")
                    print(f"\n看板公网地址：{public_url}", flush=True)
                    print(provider["note"], flush=True)
                    print("重新发送审核通知后，链接会使用该地址。", flush=True)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        _clear_url(out_file, public_url)
    return public_url, proc.returncode or 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="看板公网隧道")
    parser.add_argument("--provider", choices=sorted(PROVIDERS), default="tunnelmole")
    parser.add_argument("--exe", default=os.environ.get("CLOUDFLARED", "cloudflared"),
                        help="cloudflared 可执行文件路径（仅 cloudflare 提供方）")
    parser.add_argument("--port", type=int, default=None, help="本地看板端口")
    parser.add_argument("--config", default=str(ROOT / "assets" / "config.yaml"),
                        help="pipeline 配置；须与执行器 --config 一致")
    args = parser.parse_args(argv)

    cfg = resolve_paths(load_config(Path(args.config)))
    port = args.port if args.port is not None else cfg.review.port
    out_file = public_url_file(cfg)
    provider = PROVIDERS[args.provider]
    exe = Path(args.exe)
    if not exe.is_absolute():
        exe = (ROOT / exe).resolve()
    cmd = [part.format(port=port, exe=str(exe)) for part in provider["cmd"]]
    # Windows 的 npx 是 .cmd shim，Popen 不能直接执行，需经 cmd.exe
    if os.name == "nt" and cmd[0] == "npx":
        cmd = ["cmd", "/c", *cmd]

    failures = 0
    while True:
        try:
            public_url, code = run_provider(cmd, provider, out_file)
        except OSError as exc:
            print(f"无法启动隧道进程：{exc}", file=sys.stderr)
            if args.provider == "cloudflare":
                print("请先下载 cloudflared-windows-amd64.exe 并用 --exe 指定路径。",
                      file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("正在停止隧道", file=sys.stderr)
            return 0
        if public_url:
            failures, delay = 0, RESTART_DELAY
        else:
            failures += 1
            delay = min(RESTART_DELAY * 2 ** (failures - 1), RESTART_MAX_DELAY)
        print(f"隧道已断开（退出码 {code}），{delay:.0f} 秒后自动重连；"
              f"免费隧道地址会变，旧链接失效，需要重新发送卡片。", flush=True)
        try:
            time.sleep(delay)
        except KeyboardInterrupt:
            print("正在停止隧道", file=sys.stderr)
            return 0


if __name__ == "__main__":
    sys.exit(main())
