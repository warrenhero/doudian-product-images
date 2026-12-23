from types import SimpleNamespace

from pipeline import deps as deps_mod
from pipeline.config import (Config, DoubaoConfig, FeishuConfig, ReferenceConfig)
from pipeline.doubao import DailyLimit
from pipeline.orchestrator import build_deps
from pipeline.select import Selection


def _cfg(tmp_path):
    doubao = DoubaoConfig(cli="doubao.cmd", timeout_seconds=60, occupied_retries=0,
                          occupied_retry_delay=0, kill_gui=False, kill_image="",
                          work_max_edge=2000, daily_task_limit=10)
    return Config(
        watch_root=tmp_path / "watch", staging_root=tmp_path / "staging",
        settle_seconds=0, run_window=(None, None),
        doubao=doubao,
        feishu=FeishuConfig(chat_id="", review_timeout_hours=12, expire_hours=24,
                            lark_cli="lark"),
        verify={"visual_check": True},
        reference=ReferenceConfig(enabled=False, max_images=2,
                                  archive_root=tmp_path / "ref"),
        input_dir="01_原始资料", variants=("iron",),
        prompts_root=tmp_path / "prompts")


def test_generate_fn_wires_single_pass_and_doubao_helpers(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    limit = DailyLimit(tmp_path / "daily.json", limit=5, day_fn=lambda now: "20261219")
    deps = build_deps(cfg, limit=limit)
    product = tmp_path / "watch" / "2026-12-19" / "p1"
    (product / "01_原始资料").mkdir(parents=True)
    selection = Selection(main="m.jpg", details=["d.jpg"], category="top")
    hits = {"d.jpg": object()}
    calls = {}

    def fake_generate(*args, **kwargs):
        calls["generate"] = (args, kwargs)
        return SimpleNamespace(assets=[], failures=[], notes=[], verdicts=[])

    monkeypatch.setattr(deps_mod.single_pass, "generate", fake_generate)
    progress = lambda *a: None
    result = deps.generate_fn(product, selection, 2, feedback="f",
                              only=["a.jpg"], reuse=True, brand_avoid=hits,
                              progress=progress)

    args, kwargs = calls["generate"]
    original_root, sel, vdir, work = args[:4]
    assert original_root == product / "01_原始资料"
    assert sel is selection
    assert vdir == tmp_path / "staging" / "2026-12-19" / "p1" / "v2"
    assert work.name == "v2-single"
    assert kwargs["feedback"] == "f"
    assert kwargs["only"] == ["a.jpg"]
    assert kwargs["reuse"] is True
    assert kwargs["brand_avoid"] == hits
    assert kwargs["progress"] is progress
    assert kwargs["variants"] == ("iron",)
    assert kwargs["verify_rules"] == cfg.verify
    assert kwargs["detail_bg"] == "#EFEFEF"
    assert isinstance(args[5], dict)
    assert result.assets == []

    # 识图回调：透传 prompt 与每日额度
    seen_vision = {}

    def fake_exec(cmd, cwd, timeout, remind, stdin_text=None, limit=None):
        seen_vision.update(cmd=cmd, cwd=cwd, timeout=timeout,
                           stdin_text=stdin_text, limit=limit)
        return 0, "{}"

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    assert kwargs["vision_fn"]("p", [], work_dir) == (0, "{}")
    assert seen_vision["stdin_text"] == "p"
    assert seen_vision["limit"] is limit
    assert seen_vision["cwd"] == work_dir

    # 生图回调：透传 cfg.doubao、额度包装的 run_fn 与 shape_reference
    seen_seedream = {}

    def fake_seedream(original, work_dir, prompt, doubao_cfg, run_fn, tag, **kw):
        seen_seedream.update(original=original, work_dir=work_dir, prompt=prompt,
                             cfg=doubao_cfg, run_fn=run_fn, tag=tag, kw=kw)
        return work_dir / "out.jpg"

    monkeypatch.setattr(deps_mod.seedream, "generate", fake_seedream)
    seen_run = {}

    def fake_run_task(work_dir, prompt, doubao_cfg, *args, **kwargs):
        seen_run.update(work_dir=work_dir, prompt=prompt, cfg=doubao_cfg,
                        kwargs=kwargs)
        return "ok"

    monkeypatch.setattr(deps_mod, "run_task", fake_run_task)
    shape = tmp_path / "shape.jpg"
    out = kwargs["generate_fn"](tmp_path / "o.jpg", work_dir, "p", "tag",
                               shape_reference=shape)
    assert out == work_dir / "out.jpg"
    assert seen_seedream["cfg"] is cfg.doubao
    assert seen_seedream["tag"] == "tag"
    assert seen_seedream["kw"] == {"shape_reference": shape}
    seen_seedream["run_fn"](work_dir, "p", cfg.doubao)
    assert seen_run["kwargs"]["limit"] is limit
