from types import SimpleNamespace

from PIL import Image

from pipeline import state
from pipeline.orchestrator import Orchestrator
from pipeline.select import Selection
from pipeline.store import Store, Task


def _build(tmp_path):
    product = tmp_path / "p1"
    product.mkdir()
    Image.new("RGB", (50, 50), (1, 2, 3)).save(product / "size.png")
    vdir = tmp_path / "vdir"
    vdir.mkdir()
    store = Store(tmp_path / "db.sqlite")
    store.init()
    store.upsert_task(Task("t1", "p1", str(product), state.REFINING, 1, "fp", 0.0))
    calls = []

    def size_fn(product_dir, selection, out_dir):
        calls.append(1)
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / "尺码图.jpg"
        out.write_bytes(b"x" * len(calls))
        return [out]

    cfg = SimpleNamespace(input_dir="", staging_root=tmp_path / "staging")
    orch = Orchestrator(cfg, store, SimpleNamespace(size_fn=size_fn), rules_fp="r1",
                        clock=lambda: 1.0)
    selection = Selection("m.png", [], purposes={"size.png": "model_size"})
    return orch, product, vdir, selection, calls


def test_size_chart_reused_when_source_unchanged(tmp_path):
    orch, product, vdir, selection, calls = _build(tmp_path)

    first, err1 = orch._run_size("t1", product, selection, vdir, 1.0)
    second, err2 = orch._run_size("t1", product, selection, vdir, 2.0)

    assert (err1, err2) == ("", "")
    assert len(calls) == 1  # 第二次没有再调豆包
    assert [p.name for p in second] == ["尺码图.jpg"]
    assert second[0].read_bytes() == b"x"  # 沿用已核对过的成品，没被覆盖


def test_size_chart_recognized_again_when_source_changes(tmp_path):
    orch, product, vdir, selection, calls = _build(tmp_path)
    orch._run_size("t1", product, selection, vdir, 1.0)
    Image.new("RGB", (50, 50), (9, 9, 9)).save(product / "size.png")

    orch._run_size("t1", product, selection, vdir, 2.0)

    assert len(calls) == 2


def test_size_chart_failure_is_not_cached(tmp_path):
    orch, product, vdir, selection, calls = _build(tmp_path)
    boom = {"on": True}
    real = orch.deps.size_fn

    def flaky(product_dir, sel, out_dir):
        if boom["on"]:
            raise RuntimeError("识别失败")
        return real(product_dir, sel, out_dir)

    orch.deps.size_fn = flaky
    outputs, error = orch._run_size("t1", product, selection, vdir, 1.0)
    assert outputs == [] and "识别失败" in error

    boom["on"] = False
    outputs, error = orch._run_size("t1", product, selection, vdir, 2.0)
    assert error == "" and len(outputs) == 1
