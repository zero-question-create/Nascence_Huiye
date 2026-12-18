import unittest
from types import SimpleNamespace
from unittest import mock

from plugins.desktop import desktop_operator


class FakePlugin:
    def action_llm(self):
        return None

    def worker_state(self):
        return {}

    def on_progress(self, text):
        self.last_progress = text

    def _find_app_window(self, name, prefer=""):
        return 0


class FakeBackend:
    def __init__(self):
        self.clicked = []

    def apps(self):
        return {}

    def element_info(self, ref):
        return {"ok": True, "ref": ref, "role": "Button", "name": "同一个按钮"}

    def click(self, ref):
        self.clicked.append(ref)
        return {"ok": True, "ref": ref, "via": "invoke"}


class DesktopOperatorValveTest(unittest.TestCase):
    def test_click_coordinates_have_distinct_targets(self):
        first = desktop_operator._valve_target(
            None, {"action": "click_at", "x": 10, "y": 20},
        )
        second = desktop_operator._valve_target(
            None, {"action": "click_at", "x": 30, "y": 40},
        )
        self.assertEqual(first, "point:10,20")
        self.assertNotEqual(first, second)

    def test_only_task_can_authorize_repeat(self):
        self.assertTrue(desktop_operator._explicit_repeat_task("继续玩这个游戏"))
        self.assertTrue(desktop_operator._explicit_repeat_task("再试一次"))
        self.assertFalse(desktop_operator._explicit_repeat_task("打开记事本"))

    def setUp(self):
        # 单测不读真实桌面/Steam 清单，避免测试时抢用户前台。
        self._suggest = mock.patch(
            "plugins.desktop.targets.suggest_names", return_value=[]
        )
        self._suggest.start()
        self.addCleanup(self._suggest.stop)

    def test_aci_id_resolves_to_ref(self):
        actions = [
            '{"action":"click","id":"e1"}',
            '{"action":"done","summary":"完成"}',
        ]
        captured = []
        backend = FakeBackend()

        fake_snap = {
            "ok": True, "hwnd": 1, "title": "测试窗口", "nodes": 2,
            "text": 'r1 Button "发送" actions=invoke',
            "changed": None, "diff": "",
            "elements": [{
                "ref": "r1", "role": "Button", "name": "发送", "value": "",
                "actions": ["invoke"], "automation_id": "", "bounds": [1, 2, 3, 4],
                "enabled": True, "depth": 1,
            }],
        }

        def fake_call(messages, **kwargs):
            captured.append(messages)
            return actions.pop(0)

        with mock.patch.object(desktop_operator, "call_api_thinking", side_effect=fake_call), \
             mock.patch.object(desktop_operator, "_snapshot", return_value=fake_snap), \
             mock.patch.object(desktop_operator.uia, "backend", return_value=backend):
            result = desktop_operator.run_task(
                FakePlugin(), "测试 ACI", goal_id="test_aci_goal",
            )

        self.assertTrue(result.get("ok"))
        self.assertEqual(backend.clicked, ["r1"])
        self.assertIn("界面摘要", captured[0][1]["content"])

    def test_done_verification_rejects_missing_window(self):
        actions = ['{"action":"done","summary":"完成"}'] * 3
        fake_snap = {
            "ok": True, "hwnd": 1, "text": "界面", "changed": None,
            "diff": "", "nodes": 1, "elements": [],
        }
        with mock.patch.object(desktop_operator, "call_api_thinking",
                               side_effect=actions), \
             mock.patch.object(desktop_operator, "_snapshot",
                               return_value=fake_snap), \
             mock.patch.object(desktop_operator.uia, "backend",
                               return_value=FakeBackend()):
            result = desktop_operator.run_task(
                FakePlugin(), "打开测试程序", goal_id="test_verify_goal",
            )
        self.assertFalse(result.get("ok"))
        self.assertIn("验收", result.get("summary") or "")

    def test_step_window_pauses_without_failing(self):
        fake_snap = {
            "ok": True, "hwnd": 1, "title": "测试窗口", "nodes": 2,
            "text": 'r1 Button "发送" actions=invoke',
            "changed": None, "diff": "",
            "elements": [{
                "ref": "r1", "role": "Button", "name": "发送", "value": "",
                "actions": ["invoke"], "automation_id": "", "bounds": [1, 2, 3, 4],
                "enabled": True, "depth": 1,
            }],
        }
        goal = SimpleNamespace(step_window=1, deadline=60.0)
        with mock.patch.object(desktop_operator, "call_api_thinking",
                               return_value='{"action":"click","id":"e1"}'), \
             mock.patch.object(desktop_operator, "_snapshot", return_value=fake_snap), \
             mock.patch.object(desktop_operator.uia, "backend",
                               return_value=FakeBackend()):
            result = desktop_operator.run_task(
                FakePlugin(), "测试暂停", goal_id="test_window_goal", goal=goal,
            )
        self.assertFalse(result.get("ok"))
        self.assertTrue(result.get("pending"))
        self.assertTrue(result.get("still_trying"))
        self.assertIn("暂停", result.get("summary") or "")

    def test_repeated_click_without_change_is_blocked(self):
        actions = [
            '{"action":"click","ref":"r1"}',
            '{"action":"click","ref":"r1"}',
            '{"action":"click","ref":"r1"}',
            '{"action":"done","summary":"完成"}',
        ]
        executed = []

        def fake_execute(plugin, backend, action, window=0, prefer="", registry=None,
                         shot_state=None):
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
