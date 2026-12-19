"""控制台「刷新即扫描」：点击刷新立即扫一次监听目录，落定的新款直接入队。"""

import os
from types import SimpleNamespace

from PIL import Image

from pipeline.console_server import ConsoleServer
from pipeline.store import Store
from pipeline.orchestrator import task_id_of


def _image(path, size=(600, 600)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, "white").save(path)
    return path


def _make(tmp_path, now=5000.0):
    watch = tmp_path / "watch"
    watch.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()
    cfg = SimpleNamespace(
        watch_root=watch, watch_layout="dated", settle_seconds=120,
        input_dir="", staging_root=staging,
        console=SimpleNamespace(host="127.0.0.1", token="", token_required=False),
        review=SimpleNamespace(enabled=True, token_hours=72, base_url="",
                               host="127.0.0.1"),
    )
    clock = lambda: now
    server = ConsoleServer(cfg, tmp_path / "state.db", None, rules_fp="fp",
                           clock=clock)
    return server, watch, tmp_path / "state.db"


def _product(watch, name, *, old=True, now=5000.0):
    product = watch / "2026-12-15" / name
    image = _image(product / "a.png")
    if old:
        ts = now - 3600
        os.utime(image, (ts, ts))
    return product


def _task(db, product):
    store = Store(db)
    try:
        return store.get_task(task_id_of(product))
    finally:
        store.close()


def test_settled_new_product_is_queued_on_refresh(tmp_path):
    server, watch, db = _make(tmp_path)
    product = _product(watch, "新款A", old=True)

    result = server.scan_watch()

    assert result["ok"] is True
    assert result["found"] == 1
    assert result["queued"] == 1
    assert result["pending"] == 0
    assert _task(db, product) is not None


def test_fresh_folder_counts_as_pending_not_queued(tmp_path):
    server, watch, db = _make(tmp_path)
    product = _product(watch, "写入中", old=False)

    result = server.scan_watch()

    assert result["queued"] == 0
    assert result["pending"] == 1
    assert _task(db, product) is None


def test_ready_flag_settles_immediately(tmp_path):
    server, watch, db = _make(tmp_path)
    product = _product(watch, "已标记", old=False)
    (product / "_ready.flag").touch()

    result = server.scan_watch()

    assert result["queued"] == 1
    assert result["pending"] == 0
    assert _task(db, product) is not None


def test_second_refresh_skips_registered_product(tmp_path):
    server, watch, db = _make(tmp_path)
    _product(watch, "新款A", old=True)
    assert server.scan_watch()["queued"] == 1

    again = server.scan_watch()

    assert again["queued"] == 0
    assert again["skipped"] == 1
    assert again["pending"] == 0


def test_scan_backfills_02_process_layout_for_existing_product(tmp_path):
    """刷新扫描时幂等补齐 02_图片处理，老款/沿用选图的款也不会缺该目录。"""
    server, watch, _db = _make(tmp_path)
    product = _product(watch, "老款B", old=True)
    assert not (product / "02_图片处理").exists()

    server.scan_watch()

    assert (product / "02_图片处理" / "01_识别").is_dir()
    assert (product / "02_图片处理" / "02_已分类" / "主图").is_dir()
    assert (product / "02_图片处理" / "04_加工中间" / "缩略图").is_dir()
