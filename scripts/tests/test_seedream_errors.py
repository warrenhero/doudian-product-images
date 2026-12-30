import pytest
from PIL import Image

from pipeline import seedream
from pipeline.doubao import DailyLimitReached, RunResult


def test_run_seedream_maps_errors(tmp_path):
    src = tmp_path / "a.jpg"
    Image.new("RGB", (40, 30), "white").save(src)

    def run_fn(work, prompt, cfg):
        return RunResult(False, [], "crashed", 0.1, 1)

    with pytest.raises(seedream.SeedreamError) as err:
        seedream._run_seedream(src, tmp_path / "w", "p", object(),
                               run_fn, "t")
    assert err.value.code == "crashed"
    assert str(err.value) == "Seedream 失败（crashed）"

    def limit_fn(work, prompt, cfg):
        return RunResult(False, [], "daily_limit", 0.1, 0)

    with pytest.raises(DailyLimitReached):
        seedream._run_seedream(src, tmp_path / "w", "p", object(),
                               limit_fn, "t")


def test_generate_puts_shape_reference_as_banshing_reference(tmp_path):
    from PIL import Image
    orig = tmp_path / "o.jpg"
    Image.new("RGB", (80, 60), "red").save(orig)
    shape = tmp_path / "shape.png"
    Image.new("RGB", (80, 60), "blue").save(shape)
    seen = {}

    def run_fn(work, prompt, cfg):
        seen["files"] = sorted(p.name for p in (work / "in").iterdir())
        out = work / "out" / "成品.jpg"
        out.parent.mkdir(exist_ok=True)
        Image.new("RGB", (80, 60), "green").save(out)
        return RunResult(True, [out], None, 0.1, 1)

    out = seedream.generate(orig, tmp_path / "w", "p", object(), run_fn, "t",
                            shape_reference=shape)
    assert out.is_file()
    assert seen["files"] == ["参考图.jpg", "版型参考.jpg"]


def test_run_seedream_includes_error_detail(tmp_path):
    src = tmp_path / "a.jpg"
    Image.new("RGB", (40, 30), "white").save(src)

    def run_fn(work, prompt, cfg):
        return RunResult(False, [], "service_unavailable", 0.1, 3,
                         "service_unavailable: 连接共享服务超时，请稍后重试")

    with pytest.raises(seedream.SeedreamError) as err:
        seedream._run_seedream(src, tmp_path / "w", "p", object(),
                               run_fn, "t")
    assert err.value.code == "service_unavailable"
    assert "连接共享服务超时" in str(err.value)
