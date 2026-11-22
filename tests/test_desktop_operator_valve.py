import unittest
from unittest import mock

from plugins.desktop import desktop_operator


class FakePlugin:
    def action_llm(self):
        return None

    def worker_state(self):
        return {}

    def on_progress(self, text):
        self.last_progress = text


class FakeBackend:
    def apps(self):
        return {}

    def element_info(self, ref):
        return {"ok": True, "ref": ref, "role": "Button", "name": "同一个按钮"}


class DesktopOperatorValveTest(unittest.TestCase):
    def test_repeated_click_without_change_is_blocked(self):
        actions = [
            '{"action":"click","ref":"r1"}',
            '{"action":"click","ref":"r1"}',
            '{"action":"click","ref":"r1"}',
            '{"action":"done","summary":"完成"}',
        ]
        executed = []

        def fake_execute(plugin, backend, action, window=0, prefer=""):
            executed.append(action)
            return {"ok": True, "ref": action.get("ref"), "detail": "执行了"}

        fake_snap = {
            "ok": True, "hwnd": 1, "text": "界面没有变化",
            "changed": None, "diff": "", "nodes": 1,
        }
        with mock.patch.object(desktop_operator, "call_api_thinking",
                               side_effect=actions), \
             mock.patch.object(desktop_operator, "_snapshot",
                               return_value=fake_snap), \
             mock.patch.object(desktop_operator, "_execute",
                               side_effect=fake_execute), \
             mock.patch.object(desktop_operator.uia, "backend",
                               return_value=FakeBackend()):
            result = desktop_operator.run_task(
                FakePlugin(), "测试重复点击", goal_id="test_valve_goal",
            )

        self.assertTrue(result.get("ok"))
        self.assertEqual(len(executed), 2)
        self.assertTrue(any("换动作" in line for line in result.get("lines") or []))


if __name__ == "__main__":
    unittest.main()
