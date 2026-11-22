import threading
import time
import unittest

from plugins.desktop.desktop_runtime import DesktopRuntime


class FakePlugin:
    _running = True

    def __init__(self):
        self.calls = []
        self.finished = []
        self.started = threading.Event()
        self.gate = threading.Event()

    def _run_task(self, task, context, goal_id="", cancel_event=None):
        self.calls.append((task, goal_id))
        self.started.set()
        self.gate.wait(3.0)
        return {"ok": True, "summary": f"完成 {task}", "lines": []}

    def _mark_goal_running(self, goal_id):
        self.running_id = goal_id

    def _mark_goal_finished(self, goal_id, result, cancelled=False):
        self.finished.append((goal_id, result.get("ok"), cancelled))

    def _push_overview(self):
        self.overview_ticks = getattr(self, "overview_ticks", 0) + 1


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


if __name__ == "__main__":
    unittest.main()
