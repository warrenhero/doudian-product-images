from pathlib import Path

from pipeline.settle import SettleTracker, Snapshot

P = Path("p1")


def test_first_observation_waits_one_round():
    tracker = SettleTracker(120)
    snap = Snapshot(files=3, total_bytes=100, newest_mtime=0.0)
    assert tracker.observe(P, snap, 1000.0) is False
    assert tracker.observe(P, snap, 1120.0) is True


def test_snapshot_change_resets_timer():
    tracker = SettleTracker(120)
    a = Snapshot(files=3, total_bytes=100, newest_mtime=0.0)
    b = Snapshot(files=4, total_bytes=200, newest_mtime=0.0)
    tracker.observe(P, a, 1000.0)
    assert tracker.observe(P, b, 1200.0) is False
    assert tracker.observe(P, b, 1320.0) is True


def test_mtime_seed_settles_idle_folder_on_first_run():
    """单次运行只有一轮扫描：已静置够 settle_seconds 的目录当轮就要落定。"""
    tracker = SettleTracker(120, allow_mtime_seed=True)
    idle = Snapshot(files=3, total_bytes=100, newest_mtime=1000.0)
    assert tracker.observe(P, idle, 5000.0) is True


def test_mtime_seed_waits_for_fresh_files():
    tracker = SettleTracker(120, allow_mtime_seed=True)
    fresh = Snapshot(files=3, total_bytes=100, newest_mtime=4990.0)
    assert tracker.observe(P, fresh, 5000.0) is False
