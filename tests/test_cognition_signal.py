import asyncio
import unittest
from unittest import mock

from plugins.desktop.plugin import DesktopPlugin
from panel_runtime import Runtime


class DesktopCognitionSignalTest(unittest.TestCase):
    def test_stop_cancels_desktop_goal_and_blocks_new_tasks(self):
        plugin = DesktopPlugin()
        plugin._runtime = mock.Mock()
        with mock.patch("core.cognition.is_cognitive_running", return_value=False):
            plugin.on_cognition_stop("测试停止")
            self.assertTrue(plugin._cognition_stopped)
            plugin._runtime.cancel.assert_called_once()
            result = asyncio.run(plugin.perform_task("打开测试程序"))
        self.assertFalse(result.get("ok"))
        self.assertIn("认知循环已停止", result.get("detail") or "")
        plugin.on_cognition_start()
        self.assertFalse(plugin._cognition_stopped)

    def test_runtime_notifies_plugins_on_cognition_stop(self):
        class FakePlugin:
            def __init__(self):
                self.calls = []

            def on_cognition_stop(self, reason=""):
                self.calls.append(("stop", reason))

            def on_cognition_start(self):
                self.calls.append(("start", ""))

        fake = FakePlugin()
        runtime = Runtime()
        runtime.manage_plugins = True
        with mock.patch("plugins.registry.plugin_ids", return_value=["fake"]), \
             mock.patch("plugins.registry.get_plugin", return_value=fake):
            runtime._notify_plugins_cognition(False, reason="测试")
            runtime._notify_plugins_cognition(True)
        self.assertEqual(fake.calls, [("stop", "测试"), ("start", "")])


if __name__ == "__main__":
    unittest.main()
