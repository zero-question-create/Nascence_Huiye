# core/plugin_market.py
# ========================================================================
# 插件社区后端：GitHub topic 检索、清单/README 获取、发布包校验与安装。
#
# 设计原则：
# - 只从 GitHub Release 的 ZIP 安装，不从任意分支/源码目录直接执行；
# - 优先使用 release asset 的 SHA256（GitHub digest 或 SHA256SUMS）；
# - catalog 只缓存元数据，网络失败时回落到上次缓存；
# - 所有写操作最终交给 core.plugin_install（安全解压/回滚/冒烟）。
# ========================================================================

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

from config.api_config import config
from core.github_net import FetchError, fetch_first
from core.plugin_install import (
    installed_plugin_dir,
    installed_version,
    install_from_git,
    install_from_zip,
    is_installed,
    load_lock,
    sha256_file,
    uninstall_plugin,
)
from core.plugin_manifest import (
    normalize_manifest,
    read_manifest,
    validate_manifest,
    version_at_least,
)

PROJECT_DIR = Path(__file__).resolve().parent.parent
CACHE_FILE = PROJECT_DIR / "data" / "test" / "plugin_catalog.json"
README_CACHE_DIR = PROJECT_DIR / "data" / "test" / "plugin_readmes"
DEFAULT_TOPIC = "nhy-plugin"
USER_AGENT = "Nascence-Huiye-Plugin-Market/1.0"
RELEASE_CACHE_TTL = 6 * 3600.0      # Release 校验信息缓存 6 小时，避免每次扫描耗尽 API 配额
RELEASE_NEGATIVE_TTL = 600.0        # 尚无发布包的检查结果缓存 10 分钟
_CORE_RATE_LOCK = threading.Lock()
_CORE_BLOCKED_UNTIL = 0.0           # GitHub 核心 API 配额耗尽后的冷却截止时间


class MarketError(RuntimeError):
    pass


def _cfg(key: str, default=None):
    try:
        value = config.get(key)
    except Exception:
        value = None
    return default if value in (None, "") else value


def _github_headers() -> dict:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = str(_cfg("community_github_token", "") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _is_core_api(url: str) -> bool:
    return "api.github.com/" in url and "/search/" not in url


def _header_int(headers, name: str, default: int = -1) -> int:
    try:
        return int(str(headers.get(name) or "").strip())
    except (TypeError, ValueError, AttributeError):
        return default


def _core_blocked_until() -> float:
    with _CORE_RATE_LOCK:
        return _CORE_BLOCKED_UNTIL


def _block_core_api(headers=None, fallback: float = 600.0) -> None:
    now = time.time()
    reset = 0.0
    try:
        reset = float(str(headers.get("X-RateLimit-Reset") or "0"))
    except (TypeError, ValueError, AttributeError):
        reset = 0.0
    until = reset if reset > now else now + fallback
    with _CORE_RATE_LOCK:
        global _CORE_BLOCKED_UNTIL
        _CORE_BLOCKED_UNTIL = max(_CORE_BLOCKED_UNTIL, until)


def _note_rate_headers(headers) -> None:
    if _header_int(headers, "X-RateLimit-Remaining", 1) == 0:
        _block_core_api(headers)


def _request_json(url: str, timeout: float = 20.0) -> dict:
    is_core = _is_core_api(url)
    if is_core and time.time() < _core_blocked_until():
        raise MarketError("GitHub API 核心配额暂时用尽，将复用缓存并在配额恢复后重试")
    request = urllib.request.Request(url, headers=_github_headers())
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if is_core:
                _note_rate_headers(response.headers)
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        headers = getattr(exc, "headers", None)
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            pass
        rate_limited = (
            _header_int(headers, "X-RateLimit-Remaining", 1) == 0
            or "rate limit" in body.lower()
            or exc.code == 429
        )
        if is_core and rate_limited and exc.code in (403, 429):
            _block_core_api(headers)
            raise MarketError(
                "GitHub API 限流；将复用缓存并在配额恢复后重试（可配置 community_github_token 提高额度）"
            ) from exc
        if exc.code == 403:
            raise MarketError("GitHub API 限流；请在控制面板配置 community_github_token") from exc
        raise MarketError(f"GitHub 请求失败：HTTP {exc.code}") from exc
    except Exception as exc:
        raise MarketError(f"GitHub 请求失败：{exc}") from exc


def _raw_mirror_sources(url: str) -> list:
    """raw 读取优先走镜像/直连，避免消耗 GitHub 核心 API 配额。"""
    return [
        (f"https://gh-proxy.com/{url}", None),
        (f"https://ghproxy.net/{url}", None),
        (url, None),
    ]


def _raw_api_source(url: str):
    """镜像全部失败时的最后兜底：GitHub contents API。"""
    if not url.startswith("https://raw.githubusercontent.com/"):
        return None
    tail = url[len("https://raw.githubusercontent.com/"):]
    parts = tail.split("/", 3)
    if len(parts) != 4:
        return None
    owner, repo, branch, path = parts
    headers = _github_headers()
    headers["Accept"] = "application/vnd.github.raw"
    api_url = (
        f"https://api.github.com/repos/{owner}/{repo}/contents/"
        f"{urllib.parse.quote(path, safe='/')}"
        f"?ref={urllib.parse.quote(branch, safe='')}"
    )
    return (api_url, headers)


def _raw_request_sources(url: str) -> list:
    if not url.startswith("https://raw.githubusercontent.com/"):
        return [(url, None)]
    sources = _raw_mirror_sources(url)
    api_source = _raw_api_source(url)
    if api_source:
        sources.append(api_source)
    return sources


def _request_text(url: str, timeout: float = 20.0) -> str:
    total = max(1.0, float(timeout or 20.0))
    validator = lambda data: data.decode("utf-8", errors="replace") or None
    if url.startswith("https://raw.githubusercontent.com/"):
        mirror_timeout = min(total, 4.5)
        mirror_deadline = min(total, 6.0)
        try:
            value, _source = fetch_first(
                _raw_mirror_sources(url),
                timeout=mirror_timeout,
                deadline=mirror_deadline,
                validate=validator,
                user_agent=USER_AGENT,
            )
            return str(value)
        except FetchError as mirror_error:
            api_source = _raw_api_source(url)
            if not api_source:
                raise MarketError(f"GitHub 请求失败：{mirror_error}") from mirror_error
            try:
                value, _source = fetch_first(
                    [api_source],
                    timeout=min(total, 4.5),
                    deadline=min(total, 5.0),
                    validate=validator,
                    user_agent=USER_AGENT,
                )
                return str(value)
            except FetchError as api_error:
                raise MarketError(f"GitHub 请求失败：{api_error}") from api_error
    if url.startswith("https://github.com/"):
        sources = [
            (f"https://gh-proxy.com/{url}", None),
            (f"https://ghproxy.net/{url}", None),
            (url, None),
        ]
        try:
            value, _source = fetch_first(
                sources,
                timeout=min(total, 4.5),
                deadline=min(total, 6.0),
                validate=validator,
                user_agent=USER_AGENT,
            )
            return str(value)
        except FetchError as exc:
            raise MarketError(f"GitHub 请求失败：{exc}") from exc
    request = urllib.request.Request(url, headers=_github_headers())
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def _raw_url(repo: dict, path: str) -> str:
    branch = str(repo.get("default_branch") or "main")
    full_name = str(repo.get("full_name") or "").strip()
    return f"https://raw.githubusercontent.com/{full_name}/{branch}/{path}"


def _repo_expected_id(repo: dict) -> str:
    name = str(repo.get("name") or "").strip()
    for prefix in ("nhy-plugin-", "nhy_plugin_", "nhy-"):
        if name.startswith(prefix):
            return name[len(prefix):].replace("-", "_")
    return ""


def _release_from_cache(previous: dict) -> dict:
    return {
        "tag": str(previous.get("release_tag") or ""),
        "published_at": str(previous.get("release_at") or ""),
        "download_url": str(previous.get("download_url") or ""),
        "asset_name": str(previous.get("asset_name") or ""),
        "sha256": str(previous.get("sha256") or "").lower(),
        "sums_asset": str(previous.get("sums_asset") or ""),
        "checked_at": float(previous.get("release_checked_at") or 0),
    }


def _release_info(repo: dict, previous: dict = None,
                  manifest_version: str = "") -> dict:
    """查询最新 Release 校验信息；失败时复用旧缓存，绝不把已验证条目清空。"""
    full_name = str(repo.get("full_name") or "").strip()
    if not full_name:
        return {}
    now = time.time()
    prev = None
    if isinstance(previous, dict):
        prev_name = str(previous.get("full_name") or "").strip()
        if prev_name.lower() == full_name.lower():
            prev = previous
    prev_version = str(prev.get("version") or "") if prev else ""
    same_version = bool(prev) and (
        not manifest_version or prev_version == str(manifest_version)
    )
    prev_checked = 0.0
    if prev:
        try:
            prev_checked = float(prev.get("release_checked_at") or 0)
        except (TypeError, ValueError):
            prev_checked = 0.0
    prev_has_release = bool(prev and prev.get("download_url") and prev.get("sha256"))
    if prev and same_version and prev_checked:
        ttl = RELEASE_CACHE_TTL if prev_has_release else RELEASE_NEGATIVE_TTL
        if now - prev_checked < ttl:
            return _release_from_cache(prev)
    try:
        release = _request_json(
            f"https://api.github.com/repos/{full_name}/releases/latest"
        )
    except MarketError as exc:
        if prev and same_version and (prev_has_release or prev_checked):
            cached = _release_from_cache(prev)
            cached["error"] = str(exc)
            return cached
        return {"error": str(exc), "checked_at": 0}
    assets = release.get("assets") or []
    zip_asset = next(
        (item for item in assets if str(item.get("name") or "").lower().endswith(".zip")),
        None,
    )
    sums_asset = next(
        (item for item in assets if str(item.get("name") or "").lower() == "sha256sums"),
        None,
    )
    digest = ""
    if zip_asset:
        raw_digest = str(zip_asset.get("digest") or "")
        if raw_digest.startswith("sha256:"):
            digest = raw_digest.split(":", 1)[1].strip().lower()
    if zip_asset and not digest and sums_asset:
        # 只有 API 未提供 digest 时才下载 SHA256SUMS，避免额外 GitHub 直连超时。
        try:
            sums_text = _request_text(
                str(sums_asset.get("browser_download_url") or ""),
                timeout=6.0,
            )
        except Exception:
            sums_text = ""
        if sums_text:
            name = str(zip_asset.get("name") or "")
            for line in sums_text.splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and parts[-1].lstrip("*") == name:
                    digest = parts[0].lower()
                    break
    return {
        "tag": str(release.get("tag_name") or ""),
        "published_at": release.get("published_at") or "",
        "download_url": str(zip_asset.get("browser_download_url") or "") if zip_asset else "",
        "asset_name": str(zip_asset.get("name") or "") if zip_asset else "",
        "sha256": digest,
        "sums_asset": str(sums_asset.get("browser_download_url") or "") if sums_asset else "",
        "checked_at": now,
    }


def _candidate_from_repo(repo: dict, previous: dict = None) -> Optional[dict]:
    full_name = str(repo.get("full_name") or "").strip()
    if not full_name:
        return None
    try:
        manifest_raw = _request_text(_raw_url(repo, "plugin.json"))
        manifest = normalize_manifest(json.loads(manifest_raw))
    except Exception:
        return None
    expected = _repo_expected_id(repo)
    errors = validate_manifest(manifest, expected_id=expected or manifest["id"])
    if errors:
        return None
    readme = ""
    try:
        readme = _request_text(_raw_url(repo, manifest.get("readme") or "README.md"))
    except Exception:
        readme = ""
    release = _release_info(
        repo,
        previous=previous,
        manifest_version=str(manifest.get("version") or ""),
    )
    return {
        "id": manifest["id"],
        "name": manifest["name"],
        "version": manifest["version"],
        "kind": manifest["kind"],
        "description": manifest["description"],
        "author": manifest["author"],
        "homepage": manifest["homepage"] or str(repo.get("html_url") or ""),
        "repo": str(repo.get("html_url") or ""),
        "full_name": full_name,
        "platforms": manifest["platforms"],
        "permissions": manifest["permissions"],
        "dependencies": manifest["dependencies"],
        "readme": readme[:200000],
        "readme_url": _raw_url(repo, manifest.get("readme") or "README.md"),
        "download_url": release.get("download_url") or "",
        "asset_name": release.get("asset_name") or "",
        "sha256": release.get("sha256") or "",
        "release_tag": release.get("tag") or "",
        "release_at": release.get("published_at") or "",
        "release_checked_at": float(release.get("checked_at") or 0),
        "release_error": release.get("error") or "",
        "stars": int(repo.get("stargazers_count") or 0),
        "verified": bool(release.get("download_url") and release.get("sha256")),
        "source": "github",
    }


def search_github(topic: str = "", user: str = "", limit: int = 100,
                  previous: list = None) -> list[dict]:
    topic = str(topic or _cfg("community_topic", DEFAULT_TOPIC) or DEFAULT_TOPIC).strip()
    user = str(user or _cfg("community_github_user", "") or "").strip()
    query = f"topic:{topic} fork:false archived:false"
    if user:
        query += f" user:{user}"
    url = (
        "https://api.github.com/search/repositories?"
        + urllib.parse.urlencode({
            "q": query,
            "sort": "updated",
            "order": "desc",
            "per_page": max(1, min(int(limit or 100), 100)),
        })
    )
    data = _request_json(url)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    previous_by_name = {}
    previous_by_repo = {}
    for entry in previous or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("full_name") or "").strip().lower()
        if name:
            previous_by_name[name] = entry
        repo_url = str(entry.get("repo") or "").strip().rstrip("/").lower()
        if repo_url:
            previous_by_repo[repo_url] = entry
    result = []
    for repo in items:
        full_name = str(repo.get("full_name") or "").strip().lower()
        repo_url = str(repo.get("html_url") or "").strip().rstrip("/").lower()
        previous_entry = previous_by_name.get(full_name) or previous_by_repo.get(repo_url)
        candidate = _candidate_from_repo(repo, previous=previous_entry)
        if candidate:
            result.append(candidate)
    result.sort(key=lambda item: (-int(item.get("stars") or 0), item.get("name") or ""))
    return result


def _load_cache() -> dict:
    try:
        if CACHE_FILE.is_file():
            with CACHE_FILE.open("r", encoding="utf-8-sig") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"plugins": [], "fetched_at": 0}


def _save_cache(plugins: list[dict]) -> None:
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"plugins": plugins, "fetched_at": time.time()}
    tmp = CACHE_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(tmp, CACHE_FILE)


def get_catalog(force: bool = False) -> dict:
    """返回 catalog；网络失败时使用缓存，并标记 stale/error。"""
    cache = _load_cache()
    max_age = int(_cfg("community_cache_seconds", 600) or 600)
    cache_fresh = bool(cache.get("plugins")) and time.time() - float(cache.get("fetched_at") or 0) < max_age
    # 面板首屏优先返回本地缓存：GitHub 慢时不能让社区页空白等待。
    # 只有用户点“刷新目录”或缓存不存在时才联网。
    if cache.get("plugins") and not force:
        return {
            "plugins": cache["plugins"],
            "fetched_at": cache.get("fetched_at"),
            "stale": not cache_fresh,
        }
    try:
        plugins = search_github(previous=cache.get("plugins") or [])
        if plugins:
            _save_cache(plugins)
            result = {"plugins": plugins, "fetched_at": time.time(), "stale": False}
            release_errors = [
                str(item.get("release_error") or "")
                for item in plugins if item.get("release_error")
            ]
            if release_errors:
                result["warning"] = release_errors[0]
                if len(release_errors) == len(plugins):
                    result["stale"] = True
                    result["error"] = release_errors[0]
            return result
        return {"plugins": cache.get("plugins") or [], "fetched_at": cache.get("fetched_at"), "stale": True}
    except Exception as exc:
        return {
            "plugins": cache.get("plugins") or [],
            "fetched_at": cache.get("fetched_at"),
            "stale": True,
            "error": str(exc),
        }


def find_plugin(plugin_id: str, force: bool = False) -> Optional[dict]:
    plugin_id = str(plugin_id or "").strip()
    catalog = get_catalog(force=force)
    for item in catalog.get("plugins") or []:
        if item.get("id") == plugin_id:
            return item
    return None


def read_readme(plugin_id: str) -> str:
    item = find_plugin(plugin_id)
    if not item:
        return ""
    readme = str(item.get("readme") or "")
    if readme:
        return readme
    url = str(item.get("readme_url") or "")
    if not url:
        return ""
    try:
        text = _request_text(url)
        README_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        (README_CACHE_DIR / f"{plugin_id}.md").write_text(text, encoding="utf-8")
        return text
    except Exception:
        cached = README_CACHE_DIR / f"{plugin_id}.md"
        return cached.read_text(encoding="utf-8") if cached.is_file() else ""


def _download_sources(url: str) -> list:
    if url.startswith("https://github.com/"):
        return [
            f"https://gh-proxy.com/{url}",
            f"https://ghproxy.net/{url}",
            url,
        ]
    return [url]


def _download(url: str, target: Path, timeout: float = 60.0) -> None:
    last_error = None
    for candidate in _download_sources(url):
        request = urllib.request.Request(candidate, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=min(float(timeout), 30.0)) as response:
                with target.open("wb") as handle:
                    while True:
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        handle.write(block)
            if target.is_file() and target.stat().st_size > 0:
                return
            last_error = OSError("下载结果为空")
        except Exception as exc:
            last_error = exc
    if last_error is not None:
        raise last_error
    raise OSError("没有可用的下载地址")


def install_plugin(plugin_id: str, force: bool = False) -> dict:
    # 优先使用已缓存的 catalog（即使过期也先信它）；安装按钮不应该每次
    # 重新扫全部仓库，否则 GitHub API 一慢就会把安装请求拖到超时。
    item = next(
        (entry for entry in (_load_cache().get("plugins") or [])
         if entry.get("id") == plugin_id),
        None,
    )
    if not item:
        item = find_plugin(plugin_id, force=True)
    if not item:
        return {"ok": False, "error": "社区里找不到这个插件"}
    download_url = str(item.get("download_url") or "")
    expected_sha = str(item.get("sha256") or "").lower()
    if not download_url:
        if bool(_cfg("community_allow_git", True)) and item.get("repo"):
            return install_from_git(
                str(item.get("repo")),
                expected_id=plugin_id,
                ref=str(item.get("release_tag") or ""),
            )
        return {"ok": False, "error": "这个插件还没有发布 Release ZIP，且未启用 git 后备安装"}
    if not expected_sha:
        return {"ok": False, "error": "发布包缺少 SHA256，拒绝安装"}
    if is_installed(plugin_id) and not force:
        installed_ver = installed_version(plugin_id)
        if installed_ver and not version_at_least(item.get("version") or "0.0.0", installed_ver):
            return {"ok": True, "detail": "已经是最新版本", "version": installed_ver}

    temp_dir = PROJECT_DIR / "data" / "test" / "plugin_downloads"
    temp_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(str(item.get("asset_name") or "plugin.zip")).suffix or ".zip"
    target = temp_dir / f"{plugin_id}_{int(time.time())}{suffix}"
    try:
        _download(download_url, target)
        actual = sha256_file(target)
        if actual.lower() != expected_sha:
            return {"ok": False, "error": f"SHA256 不匹配（期望 {expected_sha[:12]}…，实际 {actual[:12]}…）"}
        result = install_from_zip(
            target,
            expected_id=plugin_id,
            source=str(item.get("repo") or "github"),
            version=str(item.get("version") or ""),
            sha256=actual,
        )
        if result.get("ok"):
            result["restart_required"] = True
            result["source"] = item.get("repo")
        return result
    except Exception as exc:
        return {"ok": False, "error": f"下载/安装失败：{exc}"}
    finally:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass


def update_plugin(plugin_id: str) -> dict:
    return install_plugin(plugin_id, force=True)


def uninstall(plugin_id: str, purge: bool = False) -> dict:
    return uninstall_plugin(plugin_id, purge=purge)


def installed_summary() -> dict:
    """本机已安装插件摘要：核心目录里的旧插件也算已安装。"""
    result = {}
    try:
        for child in (PROJECT_DIR / "plugins").iterdir():
            if not child.is_dir():
                continue
            manifest = read_manifest(child)
            if not manifest:
                continue
            data = normalize_manifest(manifest, fallback_id=child.name)
            result[data["id"]] = {
                "version": data.get("version") or "",
                "source": data.get("source") or "local",
                "sha256": "",
                "installed": True,
                "updated_at": None,
                "path": str(child),
            }
    except Exception:
        pass
    lock = load_lock()
    for plugin_id, entry in (lock.get("plugins") or {}).items():
        directory = installed_plugin_dir(plugin_id)
        manifest_version = ""
        manifest_source = ""
        if directory.is_dir():
            try:
                manifest = read_manifest(directory)
                if manifest:
                    data = normalize_manifest(manifest, fallback_id=plugin_id)
                    manifest_version = str(data.get("version") or "")
                    manifest_source = str(data.get("source") or "")
            except Exception:
                pass
        result[plugin_id] = {
            # 磁盘上的 plugin.json 才是实际运行代码的版本；lock 只是安装记录。
            "version": (manifest_version
                        or entry.get("version")
                        or result.get(plugin_id, {}).get("version", "")),
            "source": (entry.get("source")
                       or manifest_source
                       or result.get(plugin_id, {}).get("source", "")),
            "sha256": entry.get("sha256") or "",
            "installed": directory.is_dir(),
            "updated_at": entry.get("updated_at"),
            "path": str(directory),
        }
    return result
