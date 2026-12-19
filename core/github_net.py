# core/github_net.py
# GitHub 文本/文件请求：多源并行竞速 + 总时限，避免国内网络单源超时拖死接口。

from __future__ import annotations

import queue
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Iterable, Optional, Tuple

USER_AGENT = "Nascence-Huiye/1.0"


class FetchError(RuntimeError):
    pass


def request_bytes(url: str, timeout: float = 6.0, headers: dict = None,
                  user_agent: str = None) -> bytes:
    merged = {"User-Agent": user_agent or USER_AGENT}
    if headers:
        merged.update(headers)
    request = urllib.request.Request(url, headers=merged)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def fetch_first(sources: Iterable[Tuple[str, Optional[dict]]],
                timeout: float = 5.0, deadline: float = 7.0,
                validate: Optional[Callable[[bytes], object]] = None,
                user_agent: str = None) -> Tuple[object, str]:
    """并发请求所有源，返回第一个通过 validate 的结果 (value, url)。

    每个请求有 socket 超时；整体最多等待 deadline 秒，过期立即返回，
    未完成的 daemon 线程会随自身超时退出，不会拖住调用方。
    """
    entries = list(sources)
    if not entries:
        raise FetchError("没有可用的请求地址")
    results: "queue.Queue[tuple]" = queue.Queue()

    def worker(url: str, headers: Optional[dict]) -> None:
        try:
            data = request_bytes(url, timeout=timeout, headers=headers,
                                 user_agent=user_agent)
            value = validate(data) if validate is not None else data
            if value is None:
                raise ValueError("响应内容不匹配")
            results.put(("ok", value, url, ""))
        except urllib.error.HTTPError as exc:
            results.put(("err", None, url, f"HTTP {exc.code}"))
        except Exception as exc:
            results.put(("err", None, url, str(exc) or type(exc).__name__))

    for url, headers in entries:
        threading.Thread(
            target=worker, args=(url, headers), daemon=True,
            name="nhy-gh-fetch",
        ).start()

    end_at = time.monotonic() + max(0.1, float(deadline))
    pending = len(entries)
    errors = []
    while pending > 0:
        left = end_at - time.monotonic()
        if left <= 0:
            break
        try:
            kind, value, url, detail = results.get(timeout=left)
        except queue.Empty:
            break
        pending -= 1
        if kind == "ok":
            return value, url
        errors.append(detail or "未知错误")

    detail = errors[-1] if errors else "请求超时"
    raise FetchError(f"所有更新源均不可用（最近错误：{detail}）")
