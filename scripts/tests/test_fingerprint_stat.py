"""输入指纹走文件 stat（名称+大小+修改时间），不再逐文件读内容算 sha256。"""

import os

from pipeline.orchestrator import fingerprint


def _product(tmp_path):
    product = tmp_path / "wt26101392"
    origin = product / "01_原始资料"
    origin.mkdir(parents=True)
    image = origin / "主图原图.jpg"
    image.write_bytes(b"input")
    return product, image


def test_fingerprint_stable_without_changes(tmp_path):
    product, _image = _product(tmp_path)
    assert fingerprint(product, "rules", "01_原始资料") == fingerprint(
        product, "rules", "01_原始资料")


def test_fingerprint_changes_when_mtime_changes(tmp_path):
    product, image = _product(tmp_path)
    before = fingerprint(product, "rules", "01_原始资料")
    stat = image.stat()
    os.utime(image, (stat.st_mtime + 10, stat.st_mtime + 10))
    assert fingerprint(product, "rules", "01_原始资料") != before


def test_fingerprint_changes_with_rules(tmp_path):
    product, _image = _product(tmp_path)
    assert fingerprint(product, "r1", "01_原始资料") != fingerprint(
        product, "r2", "01_原始资料")
