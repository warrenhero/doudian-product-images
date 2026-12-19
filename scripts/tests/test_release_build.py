"""发布包构建：受控文件、清单哈希、校验文件与排除规则。"""

import hashlib
import json
import zipfile

import build_release


def _make_root(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "VERSION").write_text("1.6.0", encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts" / "app.py").write_text("print('app')\n", encoding="utf-8")
    (root / "scripts" / ".env").write_text("SECRET=1", encoding="utf-8")
    (root / "scripts" / "tests").mkdir()
    (root / "scripts" / "tests" / "test_x.py").write_text("", encoding="utf-8")
    (root / "scripts" / "__pycache__").mkdir()
    (root / "scripts" / "__pycache__" / "x.pyc").write_bytes(b"x")
    (root / "安装.bat").write_text("@echo off\n", encoding="utf-8")
    (root / "assets").mkdir()
    (root / "assets" / "config.yaml").write_text("update: {repo: ''}\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "x.md").write_text("x", encoding="utf-8")
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "release.yml").write_text("x", encoding="utf-8")
    (root / ".tmp").mkdir()
    (root / ".tmp" / "a.txt").write_text("x", encoding="utf-8")
    (root / ".hidden").write_text("x", encoding="utf-8")
    (root / "ange.bat").write_text("legacy", encoding="utf-8")
    (root / "old.stackdump").write_text("dump", encoding="utf-8")
    return root


def test_build_release_writes_verified_zip_and_manifest(tmp_path):
    root = _make_root(tmp_path)
    res = build_release.build_release(root, tmp_path / "out", "1.6.0")
    with zipfile.ZipFile(res["zip"]) as zf:
        names = set(zf.namelist())
        manifest = json.loads(zf.read(".release-manifest.json"))
        assert {"VERSION", "scripts/app.py", "安装.bat", "assets/config.yaml"} <= names
        assert "scripts/.env" not in names
        assert "old.stackdump" not in names
        assert not any(n.startswith(("docs/", ".github/", "scripts/tests/", ".tmp/")) for n in names)
        assert "ange.bat" not in names
        assert manifest["version"] == "1.6.0"
        assert manifest["files"]["VERSION"] == hashlib.sha256(b"1.6.0").hexdigest()
        assert "ange.bat" in manifest["remove"] and "scripts/ange.py" in manifest["remove"]
        assert ".release-manifest.json" not in manifest["files"]
    line = res["sums"].read_text(encoding="utf-8").strip()
    assert line == f"{hashlib.sha256(res['zip'].read_bytes()).hexdigest()}  doudian-product-images.zip"
    assert res["version"] == "1.6.0"
    assert "scripts/app.py" in res["files"]


def test_build_release_keeps_workspace_template_placeholder_dirs(tmp_path):
    root = _make_root(tmp_path)
    keep_dir = root / "assets" / "workspace" / "_商品图片模板" / "01_原始资料"
    keep_dir.mkdir(parents=True)
    (keep_dir / ".gitkeep").write_text("", encoding="utf-8")
    (root / ".gitkeep").write_text("", encoding="utf-8")

    res = build_release.build_release(root, tmp_path / "out", "1.6.0")

    rel = "assets/workspace/_商品图片模板/01_原始资料/.gitkeep"
    with zipfile.ZipFile(res["zip"]) as zf:
        names = set(zf.namelist())
        manifest = json.loads(zf.read(".release-manifest.json"))
        assert rel in names and rel in manifest["files"]
        assert ".gitkeep" not in names
        extract = tmp_path / "extract"
        zf.extractall(extract)
    assert (extract / rel).parent.is_dir()
    assert rel in res["files"]


def test_build_release_normalizes_bat_line_endings(tmp_path):
    root = _make_root(tmp_path)
    (root / "app.bat").write_text("@echo off\ncall :x\nexit /b\n:x\necho ok\n",
                                  encoding="utf-8", newline="\n")

    res = build_release.build_release(root, tmp_path / "out", "1.6.0")

    with zipfile.ZipFile(res["zip"]) as zf:
        data = zf.read("app.bat")
        manifest = json.loads(zf.read(".release-manifest.json"))
    assert b"\n" not in data.replace(b"\r\n", b"")
    assert data == b"@echo off\r\ncall :x\r\nexit /b\r\n:x\r\necho ok\r\n"
    assert manifest["files"]["app.bat"] == hashlib.sha256(data).hexdigest()


def test_repo_batch_files_are_ascii_with_crlf():
    for path in sorted(build_release.ROOT.glob("*.bat")):
        data = path.read_bytes()
        data.decode("ascii")
        assert b"\n" not in data.replace(b"\r\n", b""), path.name


def test_build_release_allows_output_dir_above_repo(tmp_path):
    root = _make_root(tmp_path)
    (root / "dist").mkdir()
    (root / "dist" / "old.zip").write_bytes(b"old")
    res = build_release.build_release(root, tmp_path, "1.6.0")
    with zipfile.ZipFile(res["zip"]) as zf:
        names = set(zf.namelist())
    assert {"VERSION", "scripts/app.py", "安装.bat", "assets/config.yaml"} <= names
    assert not any(n.startswith("dist/") for n in names)


def test_build_release_rejects_missing_required_files(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "VERSION").write_text("1.6.0", encoding="utf-8")
    try:
        build_release.build_release(root, tmp_path / "out", "1.6.0")
    except ValueError:
        pass
    else:
        raise AssertionError("缺少必需文件时应抛 ValueError")


def test_repo_workspace_template_keeps_archive_04_dirs_in_release(tmp_path):
    """图片处理模板不能跳过 04_存档：发布包必须带上占位文件，工作区复制才会建出目录。"""
    rels = {
        path.relative_to(build_release.ROOT).as_posix()
        for path in build_release._collect(build_release.ROOT, tmp_path / "out")
    }
    for rel in (
        "assets/workspace/_商品图片模板/04_存档/.gitkeep",
        "assets/workspace/_商品图片模板/04_存档/历史成图/.gitkeep",
        "assets/workspace/_商品图片模板/04_存档/驳回/.gitkeep",
    ):
        assert (build_release.ROOT / rel).is_file(), rel
        assert rel in rels, rel
