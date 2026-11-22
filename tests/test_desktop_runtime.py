import threading
import time
import unittest
from unittest import mock

from plugins.desktop.desktop_runtime import DesktopRuntime


class FakePlugin:
    _running = True

    def __init__(self):
        self.calls = []
        self.finished = []
        self.started = threading.Event()
        self.gate = threading.Event()

    def _run_task(self, task, context, goal_id="", cancel_event=None,
                  goal=None, progress_cb=None):
        self.calls.append((task, goal_id))
        self.started.set()
        self.gate.wait(3.0)
        if cancel_event is not None and cancel_event.is_set():
            return {"ok": False, "summary": "已取消", "cancelled": True, "lines": []}
        return {"ok": True, "summary": f"完成 {task}", "lines": []}

    def _mark_goal_running(self, goal_id):
        self.running_id = goal_id

    def _mark_goal_finished(self, goal_id, result, cancelled=False):
        self.finished.append((goal_id, result.get("ok"), cancelled))

    def _push_overview(self):
        self.overview_ticks = getattr(self, "overview_ticks", 0) + 1


class ProgressPlugin(FakePlugin):
    def _run_task(self, task, context, goal_id="", cancel_event=None,
                  goal=None, progress_cb=None):
        self.calls.append((task, goal_id))
        if progress_cb is not None:
            progress_cb(1, "click", {"ok": True}, still_trying=True,
                        summary="已经尝试 6 步，仍在继续；可以随时停止。")
        return {"ok": True, "summary": "完成", "verified": True, "lines": []}


class DesktopRuntimeTest(unittest.TestCase):
    def wait_until(self, condition, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if condition():
                return True
            time.sleep(0.02)
        return False

    def test_submit_and_execute(self):
        plugin = FakePlugin()
        runtime = DesktopRuntime(plugin, idle_interval=1.0)
        runtime.start()
        try:
            result = runtime.submit("做一件小事", "测试")
            self.assertTrue(result.get("ok"))
            plugin.gate.set()
            self.assertTrue(self.wait_until(lambda: bool(plugin.finished)))
            self.assertEqual(len(plugin.calls), 1)
            self.assertEqual(plugin.calls[0][0], "做一件小事")
            self.assertTrue(plugin.finished[0][1])
            self.assertEqual(runtime.status()["state"], "idle")
        finally:
            plugin.gate.set()
            runtime.stop()

    def test_cancel_active_goal(self):
        plugin = FakePlugin()
        runtime = DesktopRuntime(plugin, idle_interval=1.0)
        runtime.start()
        try:
            runtime.submit("长任务", "")
            self.assertTrue(plugin.started.wait(2.0))
            self.assertTrue(runtime.cancel("测试取消"))
            plugin.gate.set()
            self.assertTrue(self.wait_until(lambda: bool(plugin.finished)))
            self.assertTrue(plugin.finished[0][2])
        finally:
            plugin.gate.set()
            runtime.stop()

    def test_duplicate_submit_returns_receipt(self):
        plugin = FakePlugin()
        runtime = DesktopRuntime(plugin, idle_interval=1.0)
        runtime.start()
        try:
            first = runtime.submit("整理一下窗口", "")
            self.assertTrue(first.get("ok"))
            self.assertTrue(plugin.started.wait(2.0))
            same = runtime.submit("整理一下窗口", "")
            self.assertTrue(same.get("ok"))
            self.assertTrue(same.get("busy"))
            self.assertTrue(same.get("duplicate"))
            self.assertEqual(same.get("receipt", {}).get("goal_id"), first.get("goal_id"))
            other = runtime.submit("打开记事本", "")
            self.assertFalse(other.get("ok"))
            self.assertTrue(other.get("busy"))
            self.assertFalse(other.get("duplicate"))
            plugin.gate.set()
        finally:
            plugin.gate.set()
            runtime.stop()

    def test_cancel_drains_queued_goal(self):
        plugin = FakePlugin()
        runtime = DesktopRuntime(plugin, idle_interval=1.0)
        runtime.start()
        try:
            runtime.submit("长任务", "")
            self.assertTrue(plugin.started.wait(2.0))
            queued = runtime.submit("排队任务", "", preempt=True)
            self.assertTrue(queued.get("ok"))
            self.assertTrue(runtime.cancel("全部停止"))
            plugin.gate.set()
            self.assertTrue(self.wait_until(lambda: bool(plugin.finished)))
            time.sleep(0.3)
            # 排队目标不能在停止后又冒出来执行。
            self.assertEqual([call[0] for call in plugin.calls], ["长任务"])
            self.assertEqual(runtime.status()["queued"], 0)
        finally:
            plugin.gate.set()
            runtime.stop()

    def test_wait_idle_after_cancel(self):
        plugin = FakePlugin()
        runtime = DesktopRuntime(plugin, idle_interval=1.0)
        runtime.start()
        try:
            runtime.submit("长任务", "")
            self.assertTrue(plugin.started.wait(2.0))
            runtime.cancel("停止后马上换任务")
            # 目标还没走到步骤边界，wait_idle 不能提前返回 true。
            self.assertFalse(runtime.wait_idle(0.3))
            plugin.gate.set()
            self.assertTrue(runtime.wait_idle(2.0))
            # idle 之前必须已经写回插件侧完成状态，否则新任务会被旧的 running 拒掉。
            self.assertTrue(plugin.finished)
            self.assertEqual(runtime.status()["state"], "idle")
        finally:
            plugin.gate.set()
            runtime.stop()

    def test_step_window_and_done_receipts(self):
        plugin = ProgressPlugin()
        runtime = DesktopRuntime(plugin, idle_interval=1.0)
        receipts = []
        with mock.patch("core.cognition.notify_action_receipt",
                        side_effect=lambda item: receipts.append(dict(item))):
            runtime.start()
            try:
                runtime.submit("做一件小事", "", step_window=6)
                self.assertTrue(self.wait_until(lambda: bool(plugin.finished)))
            finally:
                plugin.gate.set()
                runtime.stop()
        states = [item.get("state") for item in receipts]
        self.assertIn("accepted", states)
        self.assertIn("running", states)
        self.assertIn("still_trying", states)
        self.assertIn("done", states)
        done = next(item for item in receipts if item.get("state") == "done")
        self.assertTrue(done.get("verified"))
        self.assertFalse(done.get("can_stop"))


if __name__ == "__main__":
    unittest.main()
