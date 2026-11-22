# tools/desktop_benchmark.py
# ========================================================================
# 桌面 Agent 回归集最小实现。
#
# 默认只跑只读任务，不会打开/关闭/点击真实软件；加 --all 才跑破坏性任务。
# 每个任务走真实的 Plugin.perform_task → DesktopRuntime → 操作手/快路径。
# 结果写入 run/logs/desktop_benchmark.json，供阶段 0/1 对比。
# ========================================================================

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from plugins.desktop.plugin import PLUGIN  # noqa: E402

TASKS = [
    # 只读任务：默认运行
    {"id": "desktop_icons", "task": "看看桌面上有哪些图标", "safe": True,
     "expect": ["桌面上的图标"]},
    {"id": "window_list", "task": "列出当前打开的窗口", "safe": True,
     "expect": ["当前打开的窗口"]},
    {"id": "window_list_2", "task": "看看现在有哪些窗口", "safe": True,
     "expect": ["当前打开的窗口"]},
    # 只读但需要模型：加 --all --only foreground_window 运行
    {"id": "foreground_window", "task": "看看现在最前面的是哪个程序", "safe": False,
     "expect": []},
    {"id": "foreground_plan", "task": "看看现在最前面的是哪个程序，然后告诉我当前标签页", "safe": False,
     "expect": []},
    # 以下会动真实窗口/程序，默认不跑
    {"id": "open_notepad", "task": "打开记事本", "safe": False, "expect": ["记事本"]},
    {"id": "notepad_write", "task": "打开记事本，在编辑区写一行「自测成功」，然后结束，不要保存",
     "safe": False, "expect": ["自测成功"]},
    {"id": "close_notepad", "task": "关闭记事本", "safe": False, "expect": ["关闭"]},
    {"id": "open_taskmgr", "task": "打开任务管理器", "safe": False, "expect": ["任务管理器"]},
    {"id": "arrange_windows", "task": "把窗口平铺整理一下", "safe": False, "expect": ["平铺", "整理"]},
    {"id": "open_desktop_qq", "task": "打开桌面上的QQ", "safe": False, "expect": ["QQ"]},
    {"id": "close_qq", "task": "关闭QQ", "safe": False, "expect": ["关闭"]},
    {"id": "search_bilibili", "task": "在B站搜索影色舞", "safe": False, "expect": ["影色舞"]},
]


def _wait_done(plugin, timeout: float) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with plugin._lock:
            task = dict(plugin._task or {})
        status = str(task.get("status") or "")
        if status in ("done", "failed", "cancelled", "still_trying"):
            return task
        time.sleep(0.2)
    with plugin._lock:
        task = dict(plugin._task or {})
    task["status"] = "timeout"
    return task


def run(tasks: list, timeout: float) -> list:
    plugin = PLUGIN()
    results = []
    asyncio.run(plugin.start())
    try:
        for item in tasks:
            task_text = item["task"]
            started = time.time()
            submit = asyncio.run(plugin.perform_task(task_text, "回归测试"))
            if not submit.get("ok"):
                results.append({
                    "id": item["id"], "task": task_text, "ok": False,
                    "status": "rejected", "duration": 0.0,
                    "summary": submit.get("detail") or "",
                })
                continue
            final = _wait_done(plugin, timeout)
            summary = str(final.get("summary") or "")
            paused = final.get("status") == "still_trying"
            ok = bool(final.get("status") == "done")
            if ok and item.get("expect"):
                ok = all(word in summary for word in item["expect"])
            results.append({
                "id": item["id"], "task": task_text, "ok": ok,
                "paused": paused,
                "status": final.get("status") or "",
                "duration": round(time.time() - started, 2),
                "summary": summary[:500],
            })
            label = "OK" if ok else ("PAUSE" if paused else "FAIL")
            print(
                f"[{label}] {item['id']} "
                f"{results[-1]['duration']}s — {summary[:120]}"
            )
    finally:
        asyncio.run(plugin.stop())
    return results


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true", help="也运行会动真实窗口的任务")
    parser.add_argument("--only", default="", help="只跑指定 id，逗号分隔")
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--out", default=str(PROJECT_DIR / "run" / "logs" / "desktop_benchmark.json"))
    args = parser.parse_args()

    selected = TASKS if args.all else [item for item in TASKS if item.get("safe")]
    if args.only:
        wanted = {item.strip() for item in args.only.split(",") if item.strip()}
        selected = [item for item in selected if item["id"] in wanted]
    if not selected:
        print("没有选中的任务")
        return 1

    results = run(selected, args.timeout)
    passed = sum(1 for item in results if item["ok"])
    print(f"\n结果：{passed}/{len(results)} 通过")
    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps({"generated_at": time.time(), "results": results},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"写入 {output}")
    return 0 if passed == len(results) else 2


if __name__ == "__main__":
    raise SystemExit(main())
