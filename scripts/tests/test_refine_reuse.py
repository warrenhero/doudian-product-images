from types import SimpleNamespace

from PIL import Image

from pipeline.refine import refine_product
from pipeline.select import Selection

IRON = "成品图"


def _cfg():
    return SimpleNamespace(work_max_edge=2000)


def _selection():
    return Selection(main="main.jpg", details=["d1.jpg", "d2.jpg"],
                     has_background={"d1.jpg": True, "d2.jpg": True})


def _seed(work_dir):
    refined = work_dir / "refined"
    refined.mkdir(parents=True)
    Image.new("RGB", (8, 8), (200, 200, 200)).save(refined / f"主图-{IRON}.png")
    for index in (1, 2):
        Image.new("RGB", (8, 8), (180, 180, 180)).save(
            refined / f"细节图-{index}-{IRON}.jpg", "JPEG")
        Image.new("RGB", (6, 8), (180, 180, 180)).save(
            refined / f"细节图-{index}-{IRON}-3x4.jpg", "JPEG")


def _refine(tmp_path, reuse, run_fn):
    work = tmp_path / "work"
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "seedream.md").write_text(
        "{{part}} {{color}} {{background}} {{iron}}", encoding="utf-8")
    return refine_product(tmp_path, _selection(), work, _cfg(), {}, run_fn=run_fn,
                          variants=("iron",), prompts_root=prompts, reuse=reuse)


def _no_call(*_args, **_kwargs):
    raise AssertionError("复用命中的成品不应再调用豆包")


def test_reuse_skips_generation_for_existing_assets(tmp_path):
    _seed(tmp_path / "work")
    result = _refine(tmp_path, True, _no_call)
    assert result.failures == []
    names = {asset.path.name for asset in result.assets}
    assert f"主图-{IRON}.png" in names
    assert f"细节图-1-{IRON}.jpg" in names
    assert f"细节图-1-{IRON}-3x4.jpg" in names
    assert f"细节图-2-{IRON}.jpg" in names
    assert f"细节图-2-{IRON}-3x4.jpg" in names
    assert f"白底图-{IRON}.png" in names
    assert f"规格图-{IRON}.jpg" in names


def test_reuse_regenerates_corrupt_asset(tmp_path):
    _seed(tmp_path / "work")
    (tmp_path / "work" / "refined" / f"主图-{IRON}.png").write_bytes(b"broken")
    Image.new("RGB", (8, 8), (128, 128, 128)).save(tmp_path / "main.jpg", "JPEG")

    def failing(*_args, **_kwargs):
        raise RuntimeError("boom")

    result = _refine(tmp_path, True, failing)
    assert any("boom" in item["reason"] for item in result.failures)
    # 其余已完成的细节图仍然复用
    names = {asset.path.name for asset in result.assets}
    assert f"细节图-1-{IRON}.jpg" in names


def test_without_reuse_existing_assets_are_regenerated(tmp_path):
    _seed(tmp_path / "work")
    result = _refine(tmp_path, False, _no_call)
    # 没有复用：已存在的成品不会跳过生成，豆包仍被调用（这里原图缺失，直接记失败）
    assert any("生成失败" in item["reason"] for item in result.failures)
