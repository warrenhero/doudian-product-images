"""更新器核心：检查更新、校验暂存、应用/回滚与上次结果。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import urllib.error
import zipfile
from pathlib import Path

import pytest

from pipeline import app_version, updater


def _zip_bytes(entries: dict[str, bytes], *, symlinks: list[str] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        for name in symlinks or []:
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o120777 << 16
            zf.writestr(info, "scripts/app.py")
    return buf.getvalue()


def _good_zip(version="1.6.1", *, files=None, manifest=None, extra=None,
              symlinks=None) -> bytes:
    files = dict(files or {
        "VERSION": version.encode(),
        "scripts/app.py": b"print('new')\n",
        "安装.bat": b"@echo off\n",
    })
    hashes = {rel: hashlib.sha256(data).hexdigest() for rel, data in files.items()}
    entries = dict(files)
    entries[".release-manifest.json"] = json.dumps(
        manifest if manifest is not None else {"version": version, "files": hashes,
                                               "remove": ["ange.bat", "scripts/ange.py"]},
        ensure_ascii=False).encode()
    entries.update(extra or {})
    return _zip_bytes(entries, symlinks=symlinks)


def _sums(zip_data: bytes, name: str = updater.ASSET_ZIP) -> bytes:
    return f"{hashlib.sha256(zip_data).hexdigest()}  {name}\n".encode()


def _info(version="1.6.1"):
    return {"latest": version, "current": app_version.current_version(), "available": True,
            "asset_url": "https://example.test/zip", "checksums_url": "https://example.test/sums",
            "tag": "v" + version, "size": 0, "notes": "", "published_at": ""}


def _current_parts() -> tuple[int, int, int]:
    parsed = app_version.parse_version(app_version.current_version())
    assert parsed is not None, "VERSION 必须是合法语义化版本"
    return parsed


class _FakeResponse:
    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0
        self.read_sizes: list[int] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        if size is None or size < 0:
            size = len(self._data) - self._pos
        chunk = self._data[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk


def _patch_network(monkeypatch, *, zip_data: bytes | Exception,
                   sums_data: bytes | Exception):
    responses = {"zip": zip_data, "sums": sums_data}
    seen = []

    def fake_open(url, timeout=10, **kwargs):
        seen.append(url)
        payload = responses["sums"] if "sums" in url else responses["zip"]
        if isinstance(payload, Exception):
            raise payload
        return _FakeResponse(payload)

    monkeypatch.setattr(updater, "_open_url", fake_open, raising=False)
    return seen


def test_check_update_detects_newer_and_handles_errors(monkeypatch):
    major, minor, patch = _current_parts()
    current = f"{major}.{minor}.{patch}"
    newer = f"{major}.{minor}.{patch + 1}"
    payload = {
        "tag_name": f"v{newer}",
        "body": "修复若干问题",
        "published_at": "2026-12-18T00:00:00Z",
        "assets": [
            {"name": updater.ASSET_ZIP, "browser_download_url": "https://example.test/zip", "size": 123},
            {"name": updater.ASSET_SUMS, "browser_download_url": "https://example.test/sums"},
        ],
    }
    seen = []

    def fake_get(url, timeout, *, accept="*/*"):
        seen.append((url, timeout, accept))
        return json.dumps(payload).encode()

    monkeypatch.setattr(updater, "_http_get", fake_get)
    out = updater.check_update(repo="me/app")
    assert out["current"] == current
    assert out["latest"] == newer and out["available"] is True
    assert out["notes"] == "修复若干问题" and out["size"] == 123
    assert out["asset_url"] == "https://example.test/zip"
    assert out["checksums_url"] == "https://example.test/sums"
    assert out["tag"] == f"v{newer}"
    assert out["published_at"] == "2026-12-18T00:00:00Z"
    assert "repos/me/app/releases/latest" in seen[0][0]
    assert seen[0][2] == "application/vnd.github+json"

    payload["tag_name"] = f"v{current}"
    assert updater.check_update(repo="me/app")["available"] is False

    payload["tag_name"] = "latest"
    with pytest.raises(RuntimeError, match="版本"):
        updater.check_update(repo="me/app")

    def fail_get(url, timeout, **kwargs):
        raise OSError("network down")

    monkeypatch.setattr(updater, "_http_get", fail_get)
    with pytest.raises(RuntimeError, match="GitHub"):
        updater.check_update(repo="me/app")

    def fail_403(url, timeout, **kwargs):
        raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(updater, "_http_get", fail_403)
    with pytest.raises(RuntimeError, match="限流"):
        updater.check_update(repo="me/app")


def test_check_update_rejects_unconfigured_placeholder(monkeypatch):
    monkeypatch.setattr(updater, "GITHUB_REPO", "OWNER/REPO")
    with pytest.raises(RuntimeError, match="未配置更新仓库"):
        updater.check_update(repo="")


def test_download_succeeds_and_returns_stage(tmp_path, monkeypatch):
    data = _good_zip()
    _patch_network(monkeypatch, zip_data=data, sums_data=_sums(data))

    out = updater.download_and_stage(_info(), tmp_path / "state")

    assert out["version"] == "1.6.1"
    assert out["stage_dir"].is_dir()
    assert (out["stage_dir"] / "scripts" / "app.py").read_bytes() == b"print('new')\n"
    assert out["manifest"]["version"] == "1.6.1"
    assert out["archive"].is_file()


def test_download_rejects_bad_checksum_and_cleans_up(tmp_path, monkeypatch):
    data = _good_zip()
    bad_sums = f"{'0' * 64}  {updater.ASSET_ZIP}\n".encode()
    _patch_network(monkeypatch, zip_data=data, sums_data=bad_sums)
    state = tmp_path / "state"

    with pytest.raises(RuntimeError, match="校验"):
        updater.download_and_stage(_info(), state)

    updates = state / "updates"
    assert not (updates / "stage-1.6.1").exists()
    assert not list(updates.glob("*tmp*"))


def test_download_rejects_zip_path_traversal(tmp_path, monkeypatch):
    data = _good_zip(extra={"../evil.txt": b"bad"})
    _patch_network(monkeypatch, zip_data=data, sums_data=_sums(data))
    state = tmp_path / "state"

    with pytest.raises(RuntimeError, match="路径"):
        updater.download_and_stage(_info(), state)

    assert not (tmp_path / "evil.txt").exists()
    assert not (state / "updates" / "stage-1.6.1").exists()


def test_download_rejects_absolute_and_symlink_zip_entries(tmp_path, monkeypatch):
    state = tmp_path / "state"
    cases = [
        _good_zip(extra={"/abs.txt": b"bad"}),
        _good_zip(symlinks=["scripts/link"]),
    ]
    for data in cases:
        _patch_network(monkeypatch, zip_data=data, sums_data=_sums(data))
        with pytest.raises(RuntimeError, match="路径"):
            updater.download_and_stage(_info(), state)
        assert not (state / "updates" / "stage-1.6.1").exists()


@pytest.mark.parametrize("raw", [
    "CON", "nul.txt", "scripts/COM1.log", "LPT9", "CONIN$", "foo.", "foo ",
    "scripts/aux.py",
])
def test_safe_rel_rejects_windows_reserved_and_trailing_names(raw):
    with pytest.raises(RuntimeError, match="路径"):
        updater._safe_rel(raw)


def test_download_rejects_windows_reserved_zip_entry(tmp_path, monkeypatch):
    data = _good_zip(extra={"scripts/CON.py": b"bad"})
    _patch_network(monkeypatch, zip_data=data, sums_data=_sums(data))
    state = tmp_path / "state"

    with pytest.raises(RuntimeError, match="路径"):
        updater.download_and_stage(_info(), state)

    assert not (state / "updates" / "stage-1.6.1").exists()


def test_download_rejects_too_many_zip_entries(tmp_path, monkeypatch):
    data = _good_zip()
    monkeypatch.setattr(updater, "MAX_ZIP_ENTRIES", 2)
    _patch_network(monkeypatch, zip_data=data, sums_data=_sums(data))
    state = tmp_path / "state"

    with pytest.raises(RuntimeError, match="条目"):
        updater.download_and_stage(_info(), state)

    assert not (state / "updates" / "stage-1.6.1").exists()


def test_download_rejects_oversized_extracted_total(tmp_path, monkeypatch):
    data = _good_zip()
    monkeypatch.setattr(updater, "MAX_EXTRACTED_BYTES", 10)
    _patch_network(monkeypatch, zip_data=data, sums_data=_sums(data))
    state = tmp_path / "state"

    with pytest.raises(RuntimeError, match="过大"):
        updater.download_and_stage(_info(), state)

    assert not (state / "updates" / "stage-1.6.1").exists()


def test_download_rejects_manifest_version_or_hash_mismatch(tmp_path, monkeypatch):
    # 版本不一致
    data = _good_zip(manifest={"version": "1.6.0", "files": {}, "remove": []})
    _patch_network(monkeypatch, zip_data=data, sums_data=_sums(data))
    with pytest.raises(RuntimeError, match="版本"):
        updater.download_and_stage(_info(), tmp_path / "state")

    # 清单哈希不一致
    data = _good_zip(manifest={"version": "1.6.1",
                               "files": {"VERSION": "0" * 64}, "remove": []})
    _patch_network(monkeypatch, zip_data=data, sums_data=_sums(data))
    with pytest.raises(RuntimeError, match="哈希|校验"):
        updater.download_and_stage(_info(), tmp_path / "state")


def test_download_rejects_oversized_archive_while_streaming(tmp_path, monkeypatch):
    data = _good_zip()
    monkeypatch.setattr(updater, "MAX_ARCHIVE_BYTES", 16)
    _patch_network(monkeypatch, zip_data=data, sums_data=_sums(data))
    state = tmp_path / "state"

    with pytest.raises(RuntimeError, match="过大"):
        updater.download_and_stage(_info(), state)

    updates = state / "updates"
    assert not (updates / "stage-1.6.1").exists()
    assert not list(updates.glob("*tmp*"))


def test_download_maps_network_errors_to_readable_chinese(tmp_path, monkeypatch):
    data = _good_zip()
    forbidden = urllib.error.HTTPError("https://example.test/zip", 403, "Forbidden", {}, None)
    _patch_network(monkeypatch, zip_data=forbidden, sums_data=_sums(data))
    with pytest.raises(RuntimeError, match="限流"):
        updater.download_and_stage(_info(), tmp_path / "state")

    _patch_network(monkeypatch, zip_data=data,
                   sums_data=urllib.error.URLError("timed out"))
    with pytest.raises(RuntimeError, match="超时|无法连接 GitHub"):
        updater.download_and_stage(_info(), tmp_path / "state")


def _program(tmp_path, *, with_manifest=True, requirements="a\n"):
    root = tmp_path / "program"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "app.py").write_text("old\n", encoding="utf-8")
    (root / "scripts" / "requirements.txt").write_text(requirements, encoding="utf-8")
    (root / "scripts" / "stale.txt").write_text("stale\n", encoding="utf-8")
    (root / "ange.bat").write_text("legacy\n", encoding="utf-8")
    (root / "user.txt").write_text("keep\n", encoding="utf-8")
    if with_manifest:
        (root / ".release-manifest.json").write_text(json.dumps({
            "version": "1.5.0",
            "files": {"scripts/app.py": "x", "scripts/stale.txt": "y",
                      "scripts/requirements.txt": "z"},
            "remove": [],
        }), encoding="utf-8")
    return root


def _stage(tmp_path, *, requirements="a\n", state_root=None):
    state_root = state_root or tmp_path / "state"
    stage = state_root / "updates" / "stage-1.6.1"
    (stage / "scripts").mkdir(parents=True)
    files = {
        "scripts/app.py": "new\n",
        "scripts/new.py": "new file\n",
        "scripts/requirements.txt": requirements,
    }
    for rel, content in files.items():
        (stage / rel).write_text(content, encoding="utf-8")
    manifest = {
        "version": "1.6.1",
        "files": {rel: hashlib.sha256((stage / rel).read_bytes()).hexdigest()
                  for rel in files},
        "remove": ["ange.bat", "scripts/ange.py"],
    }
    return stage, manifest


def test_apply_staged_replaces_files_removes_legacy_and_backs_up(tmp_path):
    root = _program(tmp_path)
    stage, manifest = _stage(tmp_path, requirements="a\n")
    calls = []
    res = updater.apply_staged(stage, manifest, root, tmp_path / "state", "python",
                               run=lambda cmd, timeout=300: calls.append(cmd) or (0, "ok"))

    assert (root / "scripts" / "app.py").read_text(encoding="utf-8") == "new\n"
    assert (root / "scripts" / "new.py").is_file()
    assert not (root / "scripts" / "stale.txt").exists()
    assert not (root / "ange.bat").exists()
    assert (root / "user.txt").read_text(encoding="utf-8") == "keep\n"
    assert json.loads((root / ".release-manifest.json").read_text(encoding="utf-8"))["version"] == "1.6.1"
    assert "stale.txt" in " ".join(res["removed"]) or "scripts/stale.txt" in res["removed"]
    assert "ange.bat" in res["removed"]
    assert "scripts/new.py" in res["added"]
    assert res["requirements_changed"] is False and calls == []
    assert not (tmp_path / "state" / "updates" / "pending_pip.json").exists()
    backup = res["backup"]
    assert (backup / "scripts" / "app.py").read_text(encoding="utf-8") == "old\n"
    assert (backup / "scripts" / "stale.txt").is_file()
    assert updater.last_result(tmp_path / "state")["status"] == "success"


def test_apply_staged_defers_pip_failure_rollback_to_startup(tmp_path):
    state = tmp_path / "state"
    root = _program(tmp_path, requirements="a\n")
    stage, manifest = _stage(tmp_path, requirements="b\n")

    def never_run(cmd, timeout=300):
        raise AssertionError("apply_staged 不应在旧进程中执行 pip")

    res = updater.apply_staged(stage, manifest, root, state, "python", run=never_run)
    assert res["requirements_changed"] is True
    marker = state / "updates" / "pending_pip.json"
    assert marker.is_file()
    assert (root / "scripts" / "app.py").read_text(encoding="utf-8") == "new\n"

    with pytest.raises(RuntimeError, match="pip failed"):
        updater.run_pending_requirements(state, "python", root,
                                         run=lambda cmd, timeout=300: (1, "pip failed"))

    assert (root / "scripts" / "app.py").read_text(encoding="utf-8") == "old\n"
    assert (root / "scripts" / "requirements.txt").read_text(encoding="utf-8") == "a\n"
    assert (root / "scripts" / "stale.txt").is_file()
    assert (root / "ange.bat").is_file()
    assert not (root / "scripts" / "new.py").exists()
    assert json.loads((root / ".release-manifest.json").read_text(encoding="utf-8"))["version"] == "1.5.0"
    result = updater.last_result(state)
    assert result["status"] == "failed" and "pip failed" in result["error"]
    assert result["version"] == "1.6.1" and result["backup"]
    assert result["rollback_ok"] is True and result["rollback_error"] == ""
    assert not marker.exists()


def test_pending_pip_runs_at_startup_when_requirements_changed(tmp_path):
    state = tmp_path / "state"
    root = _program(tmp_path, requirements="a\n")
    stage, manifest = _stage(tmp_path, requirements="b\n")
    calls = []

    res = updater.apply_staged(
        stage, manifest, root, state, "python",
        run=lambda cmd, timeout=300: (_ for _ in ()).throw(AssertionError("不应在 apply 中跑 pip")))
    assert res["requirements_changed"] is True

    def ok_run(cmd, timeout=300):
        calls.append(cmd)
        return 0, "ok"

    done = updater.run_pending_requirements(state, "python", root, run=ok_run)
    assert done["requirements_changed"] is True
    assert calls and calls[0][:4] == ["python", "-m", "pip", "install"]
    assert not (state / "updates" / "pending_pip.json").exists()
    assert updater.last_result(state)["status"] == "success"


def test_apply_without_old_manifest_still_works(tmp_path):
    root = _program(tmp_path, with_manifest=False)
    stage, manifest = _stage(tmp_path, requirements="a\n")
    res = updater.apply_staged(stage, manifest, root, tmp_path / "state", "python",
                               run=lambda cmd, timeout=300: (0, "ok"))

    assert (root / "scripts" / "app.py").read_text(encoding="utf-8") == "new\n"
    assert (root / "user.txt").is_file()
    assert json.loads((root / ".release-manifest.json").read_text(encoding="utf-8"))["version"] == "1.6.1"
    assert res["backup"].is_dir()
    assert updater.last_result(tmp_path / "state") is not None


def test_apply_rollback_failure_is_recorded_and_reported(tmp_path, monkeypatch):
    root = _program(tmp_path)
    stage, manifest = _stage(tmp_path, requirements="a\n")
    real_replace = updater.os.replace

    def flaky_replace(src, dst):
        if Path(dst) == root / ".release-manifest.json":
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(updater.os, "replace", flaky_replace)

    with pytest.raises(RuntimeError, match="回滚"):
        updater.apply_staged(stage, manifest, root, tmp_path / "state", "python",
                             run=lambda cmd, timeout=300: (0, "ok"))

    result = updater.last_result(tmp_path / "state")
    assert result["status"] == "failed"
    assert result["rollback_ok"] is False
    assert "disk full" in result["rollback_error"]
    assert result["backup"]


def test_apply_staged_rejects_stage_outside_updates_dir(tmp_path):
    root = _program(tmp_path)
    stage, manifest = _stage(tmp_path)
    outside = tmp_path / "outside-stage"
    stage.rename(outside)

    with pytest.raises(RuntimeError, match="暂存"):
        updater.apply_staged(outside, manifest, root, tmp_path / "state", "python")

    assert (root / "scripts" / "app.py").read_text(encoding="utf-8") == "old\n"
    assert not (root / "scripts" / "new.py").exists()
    assert json.loads((root / ".release-manifest.json").read_text(encoding="utf-8"))["version"] == "1.5.0"


def test_apply_staged_rejects_tampered_stage_file(tmp_path):
    root = _program(tmp_path)
    stage, manifest = _stage(tmp_path, requirements="a\n")
    (stage / "scripts" / "app.py").write_text("tampered\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="哈希|校验"):
        updater.apply_staged(stage, manifest, root, tmp_path / "state", "python")

    assert (root / "scripts" / "app.py").read_text(encoding="utf-8") == "old\n"
    assert not (root / "scripts" / "new.py").exists()
    assert json.loads((root / ".release-manifest.json").read_text(encoding="utf-8"))["version"] == "1.5.0"


def test_apply_staged_reports_invalid_old_manifest_clearly(tmp_path):
    root = _program(tmp_path)
    (root / ".release-manifest.json").write_text(json.dumps({
        "version": "1.5.0", "files": ["bad"], "remove": [],
    }), encoding="utf-8")
    stage, manifest = _stage(tmp_path)

    with pytest.raises(RuntimeError, match="旧发布清单"):
        updater.apply_staged(stage, manifest, root, tmp_path / "state", "python")

    assert (root / "scripts" / "app.py").read_text(encoding="utf-8") == "old\n"


def test_apply_staged_cleans_stage_and_prunes_old_backups(tmp_path):
    state = tmp_path / "state"
    updates = state / "updates"
    old_backup = updates / "backup-1.4.0-20260101-000000"
    old_backup.mkdir(parents=True)
    (old_backup / "old.txt").write_text("old\n", encoding="utf-8")
    os.utime(old_backup, (1, 1))
    root = _program(tmp_path)
    stage, manifest = _stage(tmp_path)

    res = updater.apply_staged(stage, manifest, root, state, "python",
                               run=lambda cmd, timeout=300: (0, "ok"))

    assert not stage.exists()
    assert not old_backup.exists()
    assert res["backup"].is_dir()
    assert [p.name for p in updates.glob("backup-*")] == [res["backup"].name]


def test_run_pending_requirements_prunes_old_backups_after_success(tmp_path):
    state = tmp_path / "state"
    updates = state / "updates"
    root = _program(tmp_path, requirements="a\n")
    stage, manifest = _stage(tmp_path, requirements="b\n")
    res = updater.apply_staged(stage, manifest, root, state, "python")
    old_backup = updates / "backup-1.4.0-20260101-000000"
    old_backup.mkdir(parents=True)
    os.utime(old_backup, (1, 1))

    updater.run_pending_requirements(state, "python", root,
                                     run=lambda cmd, timeout=300: (0, "ok"))

    assert not old_backup.exists()
    assert res["backup"].is_dir()


def test_apply_failure_during_write_rolls_back_replaced_files(tmp_path, monkeypatch):
    root = _program(tmp_path)
    stage, manifest = _stage(tmp_path, requirements="a\n")
    real_replace = updater.os.replace

    def flaky_replace(src, dst):
        if Path(dst) == root / "scripts" / "new.py":
            raise OSError("write failed")
        return real_replace(src, dst)

    monkeypatch.setattr(updater.os, "replace", flaky_replace)

    with pytest.raises(RuntimeError, match="write failed"):
        updater.apply_staged(stage, manifest, root, tmp_path / "state", "python")

    assert (root / "scripts" / "app.py").read_text(encoding="utf-8") == "old\n"
    assert not (root / "scripts" / "new.py").exists()
    assert (root / "scripts" / "stale.txt").is_file()
    assert (root / "ange.bat").is_file()
    assert json.loads((root / ".release-manifest.json").read_text(encoding="utf-8"))["version"] == "1.5.0"
    result = updater.last_result(tmp_path / "state")
    assert result["status"] == "failed" and result["rollback_ok"] is True


def test_apply_without_old_manifest_failure_removes_new_manifest(tmp_path, monkeypatch):
    state = tmp_path / "state"
    root = _program(tmp_path, with_manifest=False, requirements="a\n")
    stage, manifest = _stage(tmp_path, requirements="b\n")
    real_replace = updater.os.replace

    def flaky_replace(src, dst):
        if Path(dst).name == updater.PENDING_PIP_FILE:
            raise OSError("marker failed")
        return real_replace(src, dst)

    monkeypatch.setattr(updater.os, "replace", flaky_replace)

    with pytest.raises(RuntimeError, match="marker failed"):
        updater.apply_staged(stage, manifest, root, state, "python")

    assert not (root / ".release-manifest.json").exists()
    assert (root / "scripts" / "app.py").read_text(encoding="utf-8") == "old\n"
    assert not (root / "scripts" / "new.py").exists()
    assert (root / "scripts" / "requirements.txt").read_text(encoding="utf-8") == "a\n"
    assert (root / "ange.bat").is_file()
    result = updater.last_result(state)
    assert result["status"] == "failed" and result["rollback_ok"] is True
