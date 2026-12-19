# core/updater.py
# ========================================================================
# 核心一键更新：扫描 GitHub 最新版本 -> 下载源码压缩包 -> 仅覆盖代码文件 -> 重启面板。
#
# 更新时刻意不碰用户数据：config/*.json、plugins 下的已安装插件、
# data/、run/logs/、ollama/、venv/ 等都不在覆盖白名单内。
# ========================================================================

from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from core.github_net import FetchError, fetch_first
from core.version import NHY_VERSION

PROJECT_DIR = Path(__file__).resolve().parent.parent
REPO = os.environ.get("NHY_UPDATE_REPO", "zero-question-create/Nascence_Huiye").strip("/")
BRANCH = os.environ.get("NHY_UPDATE_BRANCH", "main").strip() or "main"
USER_AGENT = "Nascence-Huiye-Updater/1.0"
CHECK_TTL = 300.0
ERROR_TTL = 15.0

_UPDATE_LOCK = threading.Lock()
_CHECK_CACHE = {"at": 0.0, "data": None}

# 白名单：只有这些源码路径允许被更新覆盖。
_UPDATE_DIRS = {"core", "utils", "assets", "tools", "tests"}
_CONFIG_CODE_FILES = {
    "constants.py", "api_config.py", "plugin_bootstrap.json",
}
_PLUGIN_CORE_FILES = {
    "__init__.py", "base.py", "chat_store.py", "panel.py", "registry.py",
}
_RUN_CODE_FILES = {
    "install_git.ps1", "install_ollama.ps1",
    "启动控制面板.bat", "启动控制面板.sh",
}


class UpdateError(RuntimeError):
    pass


def is_container() -> bool:
    return os.path.exists("/.dockerenv") or os.environ.get("CONTAINER") == "docker"


def _headers() -> dict:
    return {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }


def _github_token() -> str:
    try:
        from config.api_config import config
        return str(config.get("community_github_token") or "").strip()
    except Exception:
        return ""


def _request_bytes(url: str, timeout: float = 30.0, headers: dict = None) -> bytes:
    merged = _headers()
    if headers:
        merged.update(headers)
    request = urllib.request.Request(url, headers=merged)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"GitHub 请求失败：HTTP {exc.code}") from exc
    except Exception as exc:
        raise UpdateError(f"GitHub 请求失败：{exc}") from exc


def _request_text(url: str, timeout: float = 30.0) -> str:
    return _request_bytes(url, timeout=timeout).decode("utf-8", errors="replace")


def _version_tuple(version: str) -> tuple:
    numbers = []
    for part in str(version or "").strip().lstrip("vV").split("."):
        match = re.match(r"\d+", part)
        numbers.append(int(match.group(0)) if match else 0)
    while len(numbers) < 3:
        numbers.append(0)
    return tuple(numbers[:3])


def _version_from_text(text: str) -> str:
    match = re.search(
        r"NHY_VERSION\s*=\s*[\"']([0-9]+(?:\.[0-9]+){1,3})[\"']",
        str(text or ""),
    )
    return match.group(1) if match else ""


def _raw_version_url() -> str:
    return f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/core/version.py"


def _archive_url() -> str:
    return f"https://codeload.github.com/{REPO}/zip/refs/heads/{BRANCH}"


def _version_sources() -> list:
    """版本检查源：GitHub API 与镜像并行竞速（不放会拖满超时的串行链）。"""
    raw = _raw_version_url()
    api_headers = {"Accept": "application/vnd.github.raw"}
    token = _github_token()
    if token:
        api_headers["Authorization"] = f"Bearer {token}"
    ref = urllib.parse.quote(BRANCH, safe="")
    return [
        (
            f"https://api.github.com/repos/{REPO}/contents/core/version.py?ref={ref}",
            api_headers,
        ),
        (f"https://gh-proxy.com/{raw}", None),
        (f"https://ghproxy.net/{raw}", None),
        (raw, None),
        (
            f"https://github.com/{REPO}/raw/refs/heads/{BRANCH}/core/version.py",
            None,
        ),
        (f"https://cdn.jsdelivr.net/gh/{REPO}@{BRANCH}/core/version.py", None),
    ]


def _validate_version_bytes(data: bytes):
    return _version_from_text(data.decode("utf-8", errors="replace")) or None


def _fetch_latest_version() -> str:
    try:
        version, _url = fetch_first(
            _version_sources(),
            timeout=5.0,
            deadline=7.5,
            validate=_validate_version_bytes,
            user_agent=USER_AGENT,
        )
        return str(version)
    except FetchError as exc:
        raise UpdateError(f"GitHub 请求失败：{exc}") from exc


def check_for_update(force: bool = False) -> dict:
    """扫描 GitHub 分支上的 core/version.py，判断是否存在更新版本。"""
    now = time.time()
    if not force:
        cached = _CHECK_CACHE.get("data")
        if cached:
            ttl = CHECK_TTL if cached.get("ok") else ERROR_TTL
            if now - float(_CHECK_CACHE.get("at") or 0) < ttl:
                return dict(cached)
    current = NHY_VERSION
    try:
        latest = _fetch_latest_version()
        if not latest:
            raise UpdateError("GitHub 返回的 core/version.py 中没有 NHY_VERSION")
        has_update = _version_tuple(latest) > _version_tuple(current)
        data = {
            "ok": True,
            "current": current,
            "latest": latest,
            "has_update": has_update,
            "can_update": has_update,
            "mode": "docker" if is_container() else "local",
            "repo": REPO,
            "branch": BRANCH,
            "html_url": f"https://github.com/{REPO}",
            "checked_at": now,
            "detail": (
                f"发现新版本 v{latest}（当前 v{current}）"
                if has_update else f"已是最新版本 v{current}"
            ),
        }
        _CHECK_CACHE["at"] = now
        _CHECK_CACHE["data"] = dict(data)
        return data
    except Exception as exc:
        data = {
            "ok": False,
            "current": current,
            "latest": "",
            "has_update": False,
            "can_update": False,
            "mode": "docker" if is_container() else "local",
            "repo": REPO,
            "branch": BRANCH,
            "html_url": f"https://github.com/{REPO}",
            "checked_at": now,
            "error": str(exc),
        }
        _CHECK_CACHE["at"] = now
        _CHECK_CACHE["data"] = dict(data)
        return data


def _allowed(rel: str) -> bool:
    parts = Path(rel).parts
    if not parts:
        return False
    # 顶层文件（archive 中只有仓库跟踪的源码/脚本），不包含运行时目录。
    if len(parts) == 1:
        return not parts[0].startswith(".")
    top = parts[0]
    if top in _UPDATE_DIRS:
        return "__pycache__" not in parts
    if top == "config":
        return len(parts) == 2 and (
            parts[1] in _CONFIG_CODE_FILES
            or parts[1].endswith(".example.json")
        )
    if top == "plugins":
        return len(parts) == 2 and parts[1] in _PLUGIN_CORE_FILES
    if top == "run":
        return len(parts) == 2 and parts[1] in _RUN_CODE_FILES
    return False


def _extract_archive(zip_path: Path, dest: Path) -> None:
    with zipfile.ZipFile(zip_path, "r") as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in Path(name).parts:
                raise UpdateError("更新包包含不安全路径")
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info, "r") as source, target.open("wb") as sink:
                shutil.copyfileobj(source, sink)


def _find_extracted_root(extract_dir: Path) -> Path:
    for child in extract_dir.iterdir():
        if (child / "web_panel.py").is_file() and (child / "core" / "version.py").is_file():
            return child
    raise UpdateError("更新包结构异常：未找到 web_panel.py / core/version.py")


def _apply_tree(source_root: Path, project_dir: Path) -> list:
    files = []
    for path in sorted(source_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(source_root).as_posix()
        if not _allowed(rel):
            continue
        files.append((path, project_dir / rel, rel))
    if not files:
        raise UpdateError("更新包没有可更新的代码文件")

    backup_root = Path(tempfile.mkdtemp(prefix="nhy_update_backup_"))
    backups = []
    created = []
    try:
        for _src, dst, rel in files:
            if dst.exists():
                backup = backup_root / rel
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, backup)
                backups.append((backup, dst))
            else:
                created.append(dst)
        for src, dst, _rel in files:
            dst.parent.mkdir(parents=True, exist_ok=True)
            temp = dst.with_name(f".{dst.name}.nhy_update_tmp")
            shutil.copy2(src, temp)
            os.replace(temp, dst)
    except Exception:
        for backup, dst in backups:
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(backup, dst)
            except Exception:
                pass
        for dst in created:
            try:
                dst.unlink()
            except OSError:
                pass
        raise
    finally:
        shutil.rmtree(backup_root, ignore_errors=True)
    return [rel for _src, _dst, rel in files]


def apply_update(project_dir: Path = None, zip_source: Path = None,
                 expected_version: str = "") -> dict:
    """下载并应用更新；只覆盖白名单源码，失败时回滚。"""
    target = Path(project_dir or PROJECT_DIR).resolve()
    with _UPDATE_LOCK:
        info = check_for_update(force=True)
        if not info.get("ok"):
            return {"ok": False, "error": info.get("error") or "检查更新失败"}
        if not info.get("has_update"):
            return {"ok": False, "error": info.get("detail") or "当前已是最新版本"}
        wanted = expected_version or info["latest"]
        temp_root = Path(tempfile.mkdtemp(prefix="nhy_update_"))
        try:
            zip_path = Path(zip_source) if zip_source else temp_root / "update.zip"
            if zip_source is None:
                last_error = None
                api_headers = _headers()
                token = _github_token()
                if token:
                    api_headers["Authorization"] = f"Bearer {token}"
                archive = f"https://github.com/{REPO}/archive/refs/heads/{BRANCH}.zip"
                for url, headers in (
                    (_archive_url(), None),
                    (f"https://gh-proxy.com/{_archive_url()}", None),
                    (
                        f"https://api.github.com/repos/{REPO}/zipball/{BRANCH}",
                        api_headers,
                    ),
                    (f"https://gh-proxy.com/{archive}", None),
                    (archive, None),
                ):
                    try:
                        zip_path.write_bytes(
                            _request_bytes(url, timeout=25.0, headers=headers)
                        )
                        if zipfile.is_zipfile(zip_path):
                            last_error = None
                            break
                        last_error = UpdateError("更新包不是有效 ZIP")
                    except Exception as exc:
                        last_error = exc
                if last_error is not None:
                    raise UpdateError(f"下载更新包失败：{last_error}")
            extract_dir = temp_root / "extract"
            extract_dir.mkdir(parents=True, exist_ok=True)
            _extract_archive(zip_path, extract_dir)
            source_root = _find_extracted_root(extract_dir)
            packaged = _version_from_text(
                (source_root / "core" / "version.py").read_text(encoding="utf-8")
            )
            if not packaged or _version_tuple(packaged) < _version_tuple(wanted):
                raise UpdateError(
                    f"更新包版本异常：期望至少 {wanted}，实际 {packaged or '未知'}"
                )
            changed = _apply_tree(source_root, target)
            return {
                "ok": True,
                "from": NHY_VERSION,
                "to": packaged,
                "changed": len(changed),
                "mode": "docker" if is_container() else "local",
                "detail": f"已更新 {len(changed)} 个代码文件：v{NHY_VERSION} → v{packaged}",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)
