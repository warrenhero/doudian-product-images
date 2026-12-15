"""真实依赖 build_deps 里，每日上限对精修生图与分类选图两条调用路径都生效。"""

from PIL import Image

from pipeline.config import (_parse_time, Config, DoubaoConfig, FeishuConfig,
                             ReferenceConfig)
from pipeline.doubao import DailyLimit, DailyLimitReached
from pipeline.orchestrator import build_deps


def _build(tmp_path, limit: int):
    doubao = DoubaoConfig(cli="doubao.cmd", timeout_seconds=900, occupied_retries=0,
                          occupied_retry_delay=0, kill_gui=False, kill_image="",
                          work_max_edge=2000, daily_task_limit=limit)
    cfg = Config(
        watch_root=tmp_path / "watch", staging_root=tmp_path / "staging", settle_seconds=0,
        run_window=(_parse_time("19:00"), _parse_time("08:00")), doubao=doubao,
        feishu=FeishuConfig(chat_id="", review_timeout_hours=12, expire_hours=24, lark_cli="lark"),
        verify={}, reference=ReferenceConfig(enabled=False, max_images=2,
                                             archive_root=tmp_path / "ref"),
        input_dir="01_原始资料", variants=("iron",))
    limit_ = DailyLimit(tmp_path / "daily.json", limit=limit, day_fn=lambda now: "20261212")
    return build_deps(cfg, limit=limit_), limit_, doubao


def test_refine_calls_take_one_slot_each(tmp_path):
    """精修的 run_doubao 每次真实调用占 1 个额度；用完后返回 daily_limit。"""
    deps, limit, doubao = _build(tmp_path, limit=1)

    def ok_exec(cmd, cwd, timeout, stdin_text=None):
        (tmp_path / "out").mkdir(exist_ok=True)
        (tmp_path / "out" / "a.png").write_bytes(b"png")
        return 0, "done"

    assert deps.run_doubao(tmp_path, "p", doubao, exec_fn=ok_exec).ok
    result = deps.run_doubao(
        tmp_path, "p", doubao,
        exec_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("额度用完不该再调用")))

    assert limit.used() == 1
    assert (result.ok, result.error) == (False, "daily_limit")


def test_classify_raises_when_limit_reached(tmp_path):
    """分类选图在额度用完后抛 DailyLimitReached，不再调用豆包。"""
    deps, limit, _ = _build(tmp_path, limit=1)
    limit.take()
    product = tmp_path / "watch" / "2026-12-12" / "p1"
    (product / "01_原始资料").mkdir(parents=True)
    Image.new("RGB", (64, 64), (200, 200, 200)).save(product / "01_原始资料" / "a.jpg")

    try:
        deps.select_fn(product, 1)
    except DailyLimitReached:
        pass
    else:
        raise AssertionError("额度用完时分类应抛 DailyLimitReached")
