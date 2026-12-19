"""真实依赖 build_deps 的选图路径：模型输出应能被解析并完成校验、分类落盘。"""

import json
from types import SimpleNamespace

from PIL import Image

from pipeline import deps as deps_mod
from pipeline.config import IntakeConfig
from pipeline.doubao import DailyLimit
from pipeline.orchestrator import build_deps


PAYLOAD = {
    "images": [
        {"file": "2d690b1d546ea353239d1d43a7cf2bb9.jpg", "purpose": "model_size",
         "has_background": True},
        {"file": "_DSC0189.jpg", "purpose": "main", "has_background": True},
        {"file": "_DSC0197.jpg", "purpose": "detail", "has_background": True},
        {"file": "_DSC0199.jpg", "purpose": "detail", "has_background": True},
        {"file": "_DSC0204.jpg", "purpose": "detail", "has_background": True},
        {"file": "_DSC0207.jpg", "purpose": "detail", "has_background": False},
        {"file": "_DSC0208.jpg", "purpose": "detail", "has_background": False},
        {"file": "img_v3_0217u_991fe068-fdb9-4355-9377-4be67325085g.jpg",
         "purpose": "wash_label", "has_background": False},
    ],
    "main": "_DSC0189.jpg",
    "details": ["_DSC0197.jpg", "_DSC0199.jpg", "_DSC0204.jpg",
                "_DSC0207.jpg", "_DSC0208.jpg"],
    "category": "outerwear",
    "material": "cotton",
    "multi_color": False,
    "primary_color": "",
    "colors": [],
    "dropped": {},
    "duplicates": {},
}


def _product(tmp_path):
    product = tmp_path / "watch" / "2026-12-19" / "wt26101392"
    source = product / "01_原始资料"
    source.mkdir(parents=True)
    for item in PAYLOAD["images"]:
        Image.new("RGB", (64, 64), (180, 180, 180)).save(source / item["file"])
    return product


def test_select_fn_parses_doubao_output_and_materializes(tmp_path, monkeypatch):
    cfg = SimpleNamespace(
        staging_root=tmp_path / "staging",
        input_dir="01_原始资料",
        doubao=SimpleNamespace(cli="doubao.cmd", timeout_seconds=60,
                                daily_task_limit=100, model=None, effort=None,
                                permission_mode=None),
        feishu=SimpleNamespace(chat_id="", lark_cli="lark"),
        intake=IntakeConfig(table_ext=(".xlsx",), thumb_edge=128, thumb_quality=80),
    )
    limit = DailyLimit(tmp_path / "daily.json", limit=100,
                       day_fn=lambda now: "20261219")
    deps = build_deps(cfg, limit=limit)
    product = _product(tmp_path)

    calls = []

    def fake_exec(cmd, cwd, timeout, remind, stdin_text=None, limit=None):
        calls.append(stdin_text)
        return 0, "输出如下：\n" + json.dumps(PAYLOAD, ensure_ascii=False)

    monkeypatch.setattr(deps_mod, "_exec_doubao", fake_exec)

    selection = deps.select_fn(product, 1)

    assert len(calls) == 1
    assert selection.main == "_DSC0189.jpg"
    assert selection.details == PAYLOAD["details"]
    assert selection.category == "outerwear"
    assert selection.material == "cotton"
    assert selection.purposes["2d690b1d546ea353239d1d43a7cf2bb9.jpg"] == "model_size"
    identified = product / "02_图片处理" / "01_识别"
    assert list(identified.glob("识别清单_*.json"))
    assert (product / "02_图片处理" / "02_已分类" / "主图" / "_DSC0189.jpg").is_file()
