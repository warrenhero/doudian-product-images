"""长连接下请求体必须读干净：POST 的 `{}` 不能被当成下一行请求（否则出现 501）。"""

import http.client
import json
import threading
import time
from types import SimpleNamespace

from pipeline.console_server import ConsoleServer
from pipeline.store import Store


def _serve(tmp_path) -> ConsoleServer:
    staging = tmp_path / "staging"
    staging.mkdir()
    cfg = SimpleNamespace(
        watch_root=tmp_path / "watch", input_dir="01_原始资料",
        staging_root=staging, variants=("iron",),
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
        review=SimpleNamespace(enabled=True, token_hours=72, base_url="",
                               host="127.0.0.1", port=8765),
    )
    db = tmp_path / "db.sqlite"
    store = Store(db)
    try:
        store.init()
    finally:
        store.close()
    server = ConsoleServer(cfg, db, deps=None, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    deadline = time.monotonic() + 10
    while server.httpd is None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.httpd is not None, "控制台没有起来"
    return server


def test_post_body_does_not_break_next_request_on_same_connection(tmp_path):
    server = _serve(tmp_path)
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.httpd.server_port, timeout=10)
        # 前端「立即处理」就是带 `{}` 发 POST，随后在同一连接上拉列表
        conn.request("POST", "/api/tasks/run-all", body=json.dumps({}),
                     headers={"Content-Type": "application/json"})
        first = conn.getresponse()
        first.read()
        assert first.status == 200

        conn.request("GET", "/api/tasks?group=all")
        second = conn.getresponse()
        body = second.read()
        assert second.status == 200, body
        conn.close()
    finally:
        server.httpd.shutdown()
        server.httpd.server_close()
