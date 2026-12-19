"""远程更新核心：检查 GitHub Release、校验暂存、应用更新与失败回滚。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Callable, NoReturn

from pipeline import app_version

GITHUB_REPO = "warrenhero/doudian-product-images"
API_BASE = "https://api.github.com"
ASSET_ZIP = "doudian-product-images.zip"
ASSET_SUMS = "SHA256SUMS.txt"
MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
MAX_EXTRACTED_BYTES = 600 * 1024 * 1024
MAX_ZIP_ENTRIES = 5000
DOWNLOAD_CHUNK = 1024 * 1024
PENDING_PIP_FILE = "pending_pip.json"
BACKUP_KEEP = 1

MANIFEST_NAME = ".release-manifest.json"
REQUIRED_FILES = ("VERSION", "scripts/app.py", "安装.bat")

_SHA_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_S_IFLNK = 0o120000
_RESERVED_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

RunFn = Callable[[list[str], int], tuple[int, str]]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _open_url(url: str, *, timeout: float = 10, accept: str = "*/*"):
    req = urllib.request.Request(url, headers={
        "User-Agent": "product-image-updater/1.0",
        "Accept": accept,
    })
    return urllib.request.urlopen(req, timeout=timeout)


def _http_get(url: str, timeout: float = 10, accept: str = "*/*") -> bytes:
    with _open_url(url, timeout=timeout, accept=accept) as resp:
        return resp.read()


def _raise_download_error(exc: BaseException) -> NoReturn:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 403:
            raise RuntimeError("GitHub 下载受限（403 限流或权限不足），请稍后重试") from exc
        if exc.code == 404:
            raise RuntimeError("更新包下载地址不存在（404）") from exc
        raise RuntimeError(f"下载更新包失败（HTTP {exc.code}）") from exc
    if isinstance(exc, (TimeoutError, socket.timeout)):
        raise RuntimeError("连接 GitHub 超时，请检查网络或代理后重试") from exc
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower():
            raise RuntimeError("连接 GitHub 超时，请检查网络或代理后重试") from exc
        raise RuntimeError(f"无法连接 GitHub：{reason}") from exc
    if isinstance(exc, OSError):
        raise RuntimeError(f"无法连接 GitHub：{exc}") from exc
    raise RuntimeError(f"下载更新包失败：{exc}") from exc


def _download_file(url: str, dest: Path, *, timeout: float,
                   max_bytes: int | None = None) -> tuple[int, str]:
    """流式下载到临时文件并增量计算 sha256，超限立即中止。"""
    digest = hashlib.sha256()
    size = 0
    try:
        with _open_url(url, timeout=timeout) as resp, dest.open("wb") as out:
            while True:
                chunk = resp.read(DOWNLOAD_CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if max_bytes is not None and size > max_bytes:
                    raise RuntimeError("更新包过大（超过 200 MB 限制）")
                digest.update(chunk)
                out.write(chunk)
    except RuntimeError:
        raise
    except Exception as exc:
        _raise_download_error(exc)
    return size, digest.hexdigest()


def _resolve_repo(repo: str | None) -> str:
    value = (repo if repo else GITHUB_REPO).strip()
    if not value or value.upper() == "OWNER/REPO" or "/" not in value:
        raise RuntimeError("未配置更新仓库")
    owner, _, name = value.partition("/")
    if not owner or not name or "/" in name:
        raise RuntimeError("未配置更新仓库")
    return value


def repo_slug(repo: str | None = None) -> str:
    """返回有效的 owner/repo；未配置或仍是占位时返回空串。"""
    try:
        return _resolve_repo(repo)
    except RuntimeError:
        return ""


def repo_url(repo: str | None = None) -> str:
    slug = repo_slug(repo)
    return f"https://github.com/{slug}" if slug else ""


def check_update(repo: str | None = None, timeout: float = 10) -> dict:
    full_repo = _resolve_repo(repo)
    url = f"{API_BASE}/repos/{full_repo}/releases/latest"
    try:
        raw = _http_get(url, timeout, accept="application/vnd.github+json")
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise RuntimeError("GitHub API 访问受限（403 限流或权限不足），请稍后重试") from exc
        if exc.code == 404:
            raise RuntimeError(f"仓库或 Release 不存在（404）：{full_repo}") from exc
        raise RuntimeError(f"GitHub 请求失败（HTTP {exc.code}）") from exc
    except (TimeoutError, socket.timeout) as exc:
        raise RuntimeError("连接 GitHub 超时，请检查网络或代理后重试") from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower():
            raise RuntimeError("连接 GitHub 超时，请检查网络或代理后重试") from exc
        raise RuntimeError(f"无法连接 GitHub：{reason}") from exc
    except OSError as exc:
        raise RuntimeError(f"无法连接 GitHub：{exc}") from exc

    try:
        data = json.loads(bytes(raw).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError("GitHub 返回内容无法解析") from exc
    if not isinstance(data, dict):
        raise RuntimeError("GitHub 返回内容无法解析")

    raw_tag = str(data.get("tag_name") or "").strip()
    parsed = app_version.parse_version(raw_tag)
    if parsed is None:
        raise RuntimeError(f"GitHub Release 标签不是有效版本号：{raw_tag or '空'}")
    latest = ".".join(str(part) for part in parsed)
    current = app_version.current_version()
    available = app_version.is_newer(latest, current)

    asset_url = ""
    checksums_url = ""
    size = 0
    assets = data.get("assets")
    if isinstance(assets, list):
        for item in assets:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if name == ASSET_ZIP:
                asset_url = str(item.get("browser_download_url") or "")
                try:
                    size = int(item.get("size") or 0)
                except (TypeError, ValueError):
                    size = 0
            elif name == ASSET_SUMS:
                checksums_url = str(item.get("browser_download_url") or "")

    if available and (not asset_url or not checksums_url):
        raise RuntimeError("Release 缺少更新包或校验文件")

    return {
        "current": current,
        "latest": latest,
        "available": available,
        "notes": str(data.get("body") or ""),
        "published_at": str(data.get("published_at") or ""),
        "size": size,
        "asset_url": asset_url,
        "checksums_url": checksums_url,
        "tag": raw_tag,
    }


def _safe_rel(text: object, *, what: str = "路径") -> str:
    if not isinstance(text, str) or not text:
        raise RuntimeError(f"更新包包含非法{what}：{text!r}")
    if text.startswith(("/", "\\")) or "\\" in text or ":" in text:
        raise RuntimeError(f"更新包包含非法{what}：{text!r}")
    parts = text.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise RuntimeError(f"更新包包含非法{what}：{text!r}")
        if part != part.rstrip(" ."):
            raise RuntimeError(f"更新包包含非法{what}：{text!r}")
        if part.split(".", 1)[0].upper() in _RESERVED_DEVICE_NAMES:
            raise RuntimeError(f"更新包包含非法{what}：{text!r}")
    return "/".join(parts)


def _parse_checksum(sums_data: bytes) -> str:
    text = sums_data.decode("utf-8", errors="replace")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA_RE.match(line)
        if match and match.group(2).strip() == ASSET_ZIP:
            return match.group(1).lower()
    raise RuntimeError("校验文件中缺少更新包记录")


def _extract_zip(archive: bytes | Path, extract_dir: Path) -> None:
    try:
        source = io.BytesIO(archive) if isinstance(archive, (bytes, bytearray)) else archive
        with zipfile.ZipFile(source) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise RuntimeError("更新包条目过多，已拒绝解压")
            total_bytes = 0
            for info in infos:
                rel = _safe_rel(info.filename.rstrip("/") if info.filename.endswith("/") else info.filename)
                if (info.external_attr >> 16) & 0o170000 == _S_IFLNK:
                    raise RuntimeError(f"更新包包含非法路径：{info.filename!r}")
                dest = extract_dir / rel
                if info.is_dir() or info.filename.endswith("/"):
                    dest.mkdir(parents=True, exist_ok=True)
                    continue
                remaining = MAX_EXTRACTED_BYTES - total_bytes
                if info.file_size > remaining:
                    raise RuntimeError("更新包解压后过大，已拒绝解压")
                dest.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with zf.open(info) as src, dest.open("wb") as dst:
                    while True:
                        chunk = src.read(DOWNLOAD_CHUNK)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > remaining:
                            raise RuntimeError("更新包解压后过大，已拒绝解压")
                        dst.write(chunk)
                total_bytes += written
    except zipfile.BadZipFile as exc:
        raise RuntimeError("更新包不是有效的压缩文件") from exc


def _validate_manifest(extract_dir: Path, version: str) -> dict:
    manifest_path = extract_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        raise RuntimeError("更新包缺少发布清单")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("发布清单无法解析") from exc
    if not isinstance(manifest, dict):
        raise RuntimeError("发布清单无法解析")
    if str(manifest.get("version") or "") != version:
        raise RuntimeError("发布清单版本与 Release 不一致")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise RuntimeError("发布清单文件列表无效")
    normalized: dict[str, str] = {}
    for rel, expected in files.items():
        safe = _safe_rel(rel, what="清单路径")
        src = extract_dir / safe
        if not src.is_file():
            raise RuntimeError(f"更新包缺少文件：{rel}")
        if not isinstance(expected, str) or expected.lower() != _sha256_file(src):
            raise RuntimeError(f"文件哈希校验失败：{rel}")
        normalized[safe] = expected.lower()
    remove_raw = manifest.get("remove", [])
    if not isinstance(remove_raw, list):
        raise RuntimeError("发布清单 remove 无效")
    remove = [_safe_rel(rel, what="清单路径") for rel in remove_raw]
    for rel in REQUIRED_FILES:
        if rel not in normalized:
            raise RuntimeError(f"更新包缺少必需文件：{rel}")
    return {"version": version, "files": normalized, "remove": remove}


def download_and_stage(info: dict, state_root: Path, timeout: float = 60) -> dict:
    version = str((info or {}).get("latest") or "").strip()
    if app_version.parse_version(version) is None:
        raise RuntimeError("更新版本号无效")
    asset_url = str((info or {}).get("asset_url") or "").strip()
    checksums_url = str((info or {}).get("checksums_url") or "").strip()
    if not asset_url or not checksums_url:
        raise RuntimeError("发布信息缺少下载地址")

    updates_dir = Path(state_root) / "updates"
    updates_dir.mkdir(parents=True, exist_ok=True)
    work_dir = updates_dir / f".stage-{version}-tmp"
    stage_dir = updates_dir / f"stage-{version}"
    stage_moved = False
    try:
        if work_dir.exists():
            shutil.rmtree(work_dir)
        work_dir.mkdir(parents=True)

        sums_file = work_dir / ASSET_SUMS
        _download_file(checksums_url, sums_file, timeout=timeout)
        expected_sha = _parse_checksum(sums_file.read_bytes())
        archive_src = work_dir / ASSET_ZIP
        _size, actual_sha = _download_file(
            asset_url, archive_src, timeout=timeout, max_bytes=MAX_ARCHIVE_BYTES)
        if actual_sha != expected_sha:
            raise RuntimeError("更新包校验失败（SHA256 不一致）")

        extract_dir = work_dir / "extract"
        extract_dir.mkdir()
        _extract_zip(archive_src, extract_dir)
        manifest = _validate_manifest(extract_dir, version)

        if stage_dir.exists():
            shutil.rmtree(stage_dir)
        os.replace(extract_dir, stage_dir)
        stage_moved = True
        archive_dst = stage_dir / ASSET_ZIP
        os.replace(archive_src, archive_dst)
        return {
            "stage_dir": stage_dir,
            "version": version,
            "manifest": manifest,
            "archive": archive_dst,
        }
    except Exception:
        if stage_moved:
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _read_old_manifest(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _manifest_files(manifest: object) -> dict[str, str]:
    if not isinstance(manifest, dict):
        raise RuntimeError("发布清单无法解析")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise RuntimeError("发布清单文件列表无效")
    out: dict[str, str] = {}
    for rel, digest in files.items():
        safe = _safe_rel(rel, what="清单路径")
        out[safe] = str(digest)
    return out


def _manifest_remove(manifest: object) -> list[str]:
    if not isinstance(manifest, dict):
        raise RuntimeError("发布清单无法解析")
    raw = manifest.get("remove", [])
    if not isinstance(raw, list):
        raise RuntimeError("发布清单 remove 无效")
    out: list[str] = []
    for rel in raw:
        safe = _safe_rel(rel, what="清单路径")
        if safe not in out:
            out.append(safe)
    return out


def _default_run(cmd: list[str], timeout: int = 300) -> tuple[int, str]:
    try:
        from pipeline.proc import no_window
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=no_window(),
        )
    except subprocess.TimeoutExpired:
        return 124, f"pip 安装超时（{timeout} 秒）"
    except OSError as exc:
        return 127, str(exc)
    output = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, output.strip()


def _run_pip(requirements: Path, python_exe: str, run: RunFn | None) -> None:
    from pipeline import workspace

    runner: RunFn = run or _default_run
    base = [python_exe, "-m", "pip", "install", "-r", str(requirements)]
    indexes = tuple(getattr(workspace, "PIP_INDEXES", ()) or ("",))
    last_output = ""
    for index in indexes:
        cmd = base + (["-i", index] if index else [])
        code, output = runner(cmd, 300)
        if code == 0:
            return
        last_output = str(output or "").strip()
    detail = last_output.splitlines()[-1] if last_output else "pip 返回非零"
    raise RuntimeError(f"依赖安装失败：{detail}")


def _rollback(program_root: Path, backup_dir: Path, added: list[str],
              had_old_manifest: bool, new_manifest_written: bool,
              temp_paths: list[Path]) -> list[str]:
    errors: list[str] = []
    for rel in added:
        target = program_root / rel
        if target.is_file():
            try:
                target.unlink()
            except OSError as exc:
                errors.append(f"删除新增文件失败（{rel}）：{exc}")
    if backup_dir.is_dir():
        for src in sorted(backup_dir.rglob("*")):
            if not src.is_file():
                continue
            rel = src.relative_to(backup_dir)
            dest = program_root / rel
            tmp = dest.with_name(dest.name + ".rollback-tmp")
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, tmp)
                os.replace(tmp, dest)
            except OSError as exc:
                try:
                    if tmp.is_file():
                        tmp.unlink()
                except OSError:
                    pass
                errors.append(f"恢复备份失败（{rel.as_posix()}）：{exc}")
    if not had_old_manifest and new_manifest_written:
        manifest = program_root / MANIFEST_NAME
        try:
            if manifest.is_file():
                manifest.unlink()
        except OSError as exc:
            errors.append(f"清理新发布清单失败：{exc}")
    for tmp in temp_paths:
        try:
            if tmp.is_file():
                tmp.unlink()
        except OSError as exc:
            errors.append(f"清理临时文件失败（{tmp.name}）：{exc}")
    return errors


def _write_last_result(updates_dir: Path, version: str, status: str,
                       error: str, backup: str, *, rollback_ok: bool = True,
                       rollback_error: str = "", pip_pending: bool = False) -> None:
    payload = {
        "version": version,
        "status": status,
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "error": error,
        "backup": backup,
        "rollback_ok": bool(rollback_ok),
        "rollback_error": rollback_error,
        "pip_pending": bool(pip_pending),
    }
    try:
        updates_dir.mkdir(parents=True, exist_ok=True)
        (updates_dir / "last_result.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def last_result(state_root: Path) -> dict | None:
    path = Path(state_root) / "updates" / "last_result.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def rollback_applied(program_root: Path, backup_dir: Path, added: list[str],
                     had_old_manifest: bool) -> list[str]:
    """启动阶段依赖安装失败时，把已替换的程序文件恢复为更新前版本。"""
    return _rollback(Path(program_root), Path(backup_dir), list(added),
                     bool(had_old_manifest), True, [])


def _prune_backups(updates_dir: Path, keep: int = BACKUP_KEEP) -> None:
    try:
        backups = [p for p in updates_dir.glob("backup-*") if p.is_dir()]
        backups.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    except OSError:
        return
    for old in backups[keep:]:
        try:
            shutil.rmtree(old)
        except OSError:
            pass


def apply_staged(stage_dir: Path, manifest: dict, program_root: Path,
                 state_root: Path, python_exe: str = "",
                 run: RunFn | None = None) -> dict:
    # python_exe / run 保留签名兼容；依赖安装已延后到重启后的新进程启动阶段。
    stage_dir = Path(stage_dir).resolve()
    program_root = Path(program_root).resolve()
    state_root = Path(state_root).resolve()
    updates_dir = state_root / "updates"
    if stage_dir.parent != updates_dir.resolve() or not stage_dir.name.startswith("stage-"):
        raise RuntimeError("更新暂存目录无效（仅允许从 updates/stage-* 写回）")
    updates_dir.mkdir(parents=True, exist_ok=True)

    version = str((manifest or {}).get("version") or app_version.current_version()) \
        if isinstance(manifest, dict) else app_version.current_version()
    old_manifest_path = program_root / MANIFEST_NAME
    had_old_manifest = old_manifest_path.is_file()
    old_manifest = _read_old_manifest(old_manifest_path)
    old_version = str(old_manifest.get("version") or app_version.current_version())
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_dir = updates_dir / f"backup-{old_version}-{stamp}"
    old_req = program_root / "scripts" / "requirements.txt"
    old_req_hash = _sha256_file(old_req) if old_req.is_file() else None

    added: list[str] = []
    removed: list[str] = []
    requirements_changed = False
    pending_written = False
    new_manifest_written = False
    temp_paths: list[Path] = []
    pending_path = updates_dir / PENDING_PIP_FILE

    try:
        if not stage_dir.is_dir():
            raise RuntimeError("更新暂存目录不存在")
        files = _manifest_files(manifest)
        remove_list = _manifest_remove(manifest)
        new_files = set(files)
        for rel in sorted(new_files):
            if not (stage_dir / rel).is_file():
                raise RuntimeError(f"暂存文件缺失：{rel}")
        for rel in sorted(new_files):
            if _sha256_file(stage_dir / rel) != str(files[rel]).lower():
                raise RuntimeError(f"暂存文件哈希校验失败：{rel}")

        if had_old_manifest:
            try:
                old_files = set(_manifest_files(old_manifest))
            except RuntimeError as exc:
                raise RuntimeError(f"当前安装的旧发布清单无效：{exc}") from exc
        else:
            old_files = set()
        stale = {rel for rel in old_files if rel not in new_files}
        deletes = {rel for rel in (stale | set(remove_list)) if rel not in new_files}
        delete_targets = sorted(deletes)

        added = sorted(rel for rel in new_files if not (program_root / rel).is_file())

        backup_dir.mkdir(parents=True, exist_ok=True)
        for rel in sorted(new_files | set(delete_targets)):
            src = program_root / rel
            if src.is_file():
                dst = backup_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        if had_old_manifest:
            shutil.copy2(old_manifest_path, backup_dir / MANIFEST_NAME)

        for rel in sorted(new_files):
            src = stage_dir / rel
            dest = program_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".update-tmp")
            temp_paths.append(tmp)
            shutil.copyfile(src, tmp)
            os.replace(tmp, dest)

        for rel in delete_targets:
            target = program_root / rel
            if target.is_file():
                os.remove(target)
                removed.append(rel)

        temp_manifest = program_root / (MANIFEST_NAME + ".update-tmp")
        temp_paths.append(temp_manifest)
        temp_manifest.write_text(json.dumps({
            "version": version,
            "files": {k: files[k] for k in sorted(files)},
            "remove": remove_list,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp_manifest, old_manifest_path)
        new_manifest_written = True

        new_req = program_root / "scripts" / "requirements.txt"
        new_req_hash = _sha256_file(new_req) if new_req.is_file() else None
        requirements_changed = (new_req_hash is not None
                                and new_req_hash != old_req_hash)
        if requirements_changed:
            marker_tmp = updates_dir / (PENDING_PIP_FILE + ".tmp")
            temp_paths.append(marker_tmp)
            marker_tmp.write_text(json.dumps({
                "version": version,
                "program_root": str(program_root),
                "backup": str(backup_dir),
                "added": added,
                "had_old_manifest": had_old_manifest,
                "requirements": "scripts/requirements.txt",
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(marker_tmp, pending_path)
            pending_written = True
        else:
            try:
                if pending_path.is_file():
                    pending_path.unlink()
            except OSError:
                pass
    except Exception as exc:
        errors = _rollback(program_root, backup_dir, added, had_old_manifest,
                           new_manifest_written, temp_paths)
        if pending_written:
            try:
                if pending_path.is_file():
                    pending_path.unlink()
            except OSError as clean_exc:
                errors.append(f"清理待安装依赖标记失败：{clean_exc}")
        rollback_ok = not errors
        rollback_error = "；".join(errors)
        backup_value = str(backup_dir) if backup_dir.exists() else ""
        detail = str(exc)
        if not rollback_ok:
            detail = f"{detail}；自动回滚失败：{rollback_error}"
            if backup_value:
                detail += f"。请从备份恢复：{backup_value}"
        _write_last_result(updates_dir, version, "failed", detail, backup_value,
                           rollback_ok=rollback_ok, rollback_error=rollback_error)
        if isinstance(exc, RuntimeError) and rollback_ok:
            raise
        raise RuntimeError(detail if not rollback_ok
                           else (str(exc) if isinstance(exc, RuntimeError)
                                 else f"更新失败：{exc}")) from exc

    _write_last_result(updates_dir, version, "success", "", str(backup_dir),
                       rollback_ok=True, pip_pending=requirements_changed)
    shutil.rmtree(stage_dir, ignore_errors=True)
    _prune_backups(updates_dir)
    return {
        "backup": backup_dir,
        "version": version,
        "added": added,
        "removed": sorted(removed),
        "requirements_changed": requirements_changed,
    }


def run_pending_requirements(state_root: Path, python_exe: str,
                             program_root: Path | None = None,
                             run: RunFn | None = None) -> dict | None:
    """新控制台加载业务模块前执行待安装依赖；失败则回滚已应用的文件。"""
    updates_dir = Path(state_root).resolve() / "updates"
    marker = updates_dir / PENDING_PIP_FILE
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        try:
            marker.unlink()
        except OSError:
            pass
        raise RuntimeError(f"待安装依赖标记无法解析：{exc}") from exc
    if not isinstance(data, dict):
        try:
            marker.unlink()
        except OSError:
            pass
        raise RuntimeError("待安装依赖标记无效")
    version = str(data.get("version") or "")
    raw_backup = str(data.get("backup") or "")
    backup_dir = Path(raw_backup)
    root = Path(program_root).resolve() if program_root is not None else Path(
        str(data.get("program_root") or "")).resolve()
    try:
        if not backup_dir.resolve().is_relative_to(updates_dir):
            raise RuntimeError("待安装依赖标记中的备份路径无效")
        raw_added = data.get("added") or []
        if not isinstance(raw_added, list):
            raise RuntimeError("待安装依赖标记中的文件列表无效")
        added = [_safe_rel(item, what="待安装文件") for item in raw_added]
        requirements_rel = _safe_rel(str(data.get("requirements") or "scripts/requirements.txt"),
                                     what="依赖文件路径")
        had_old_manifest = bool(data.get("had_old_manifest"))
    except RuntimeError:
        try:
            marker.unlink()
        except OSError:
            pass
        raise
    requirements = root / requirements_rel
    try:
        if not requirements.is_file():
            raise RuntimeError(f"依赖文件不存在：{requirements}")
        _run_pip(requirements, python_exe, run)
    except Exception as exc:
        errors = rollback_applied(root, backup_dir, added, had_old_manifest)
        try:
            if marker.is_file():
                marker.unlink()
        except OSError as clean_exc:
            errors.append(f"清理待安装依赖标记失败：{clean_exc}")
        rollback_ok = not errors
        rollback_error = "；".join(errors)
        backup_value = str(backup_dir) if backup_dir.exists() else ""
        detail = str(exc)
        if not rollback_ok:
            detail = f"{detail}；自动回滚失败：{rollback_error}"
            if backup_value:
                detail += f"。请从备份恢复：{backup_value}"
        _write_last_result(updates_dir, version, "failed", detail, backup_value,
                           rollback_ok=rollback_ok, rollback_error=rollback_error)
        raise RuntimeError(detail) from exc
    try:
        if marker.is_file():
            marker.unlink()
    except OSError:
        pass
    _write_last_result(updates_dir, version, "success", "", str(backup_dir),
                       rollback_ok=True, pip_pending=False)
    _prune_backups(updates_dir)
    return {"version": version, "requirements_changed": True,
            "backup": backup_dir, "pip_ran": True}
