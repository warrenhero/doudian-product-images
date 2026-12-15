from pathlib import Path
from types import SimpleNamespace

from pipeline import orchestrator
from pipeline.orchestrator import build_deps
from pipeline.select import Selection


def _deps(tmp_path, monkeypatch):
    cfg = SimpleNamespace(
        staging_root=tmp_path / "staging",
        input_dir="01_原始资料",
        doubao=SimpleNamespace(daily_task_limit=100),
        variants=("iron",),
        feishu=SimpleNamespace(chat_id="", lark_cli="lark"),
    )
    captured = {}

    def fake_refine(original, selection, work, cfg2, rules, run_fn=None, **kwargs):
        refined = Path(work) / "refined"
        captured["seeded"] = sorted(p.name for p in refined.iterdir()) if refined.is_dir() else []
        captured["reuse"] = kwargs.get("reuse")
        return SimpleNamespace(assets=[], failures=[], main_png=None, detail_jpgs=[])

    monkeypatch.setattr(orchestrator.refine, "refine_product", fake_refine)
    return build_deps(cfg), cfg, captured


def _product(tmp_path):
    product = tmp_path / "watch" / "2026-12-09" / "p1"
    (product / "01_原始资料").mkdir(parents=True)
    return product


def test_reuse_seeds_prior_products_into_work_dir(tmp_path, monkeypatch):
    deps, cfg, captured = _deps(tmp_path, monkeypatch)
    product = _product(tmp_path)
    prior = Path(cfg.staging_root) / "2026-12-09" / "p1" / "v1" / "refined"
    prior.mkdir(parents=True)
    (prior / "主图-成品图.png").write_bytes(b"x")

    deps.refine_fn(product, Selection(main="m.jpg"), 1, reuse=True)
    assert captured == {"seeded": ["主图-成品图.png"], "reuse": True}


def test_without_reuse_work_dir_starts_empty(tmp_path, monkeypatch):
    deps, cfg, captured = _deps(tmp_path, monkeypatch)
    product = _product(tmp_path)
    prior = Path(cfg.staging_root) / "2026-12-09" / "p1" / "v1" / "refined"
    prior.mkdir(parents=True)
    (prior / "主图-成品图.png").write_bytes(b"x")

    deps.refine_fn(product, Selection(main="m.jpg"), 1)
    assert captured == {"seeded": [], "reuse": False}
