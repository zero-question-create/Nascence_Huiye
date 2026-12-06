import unittest
from unittest import mock

from plugins.desktop import desktop_operator as op


class VisionAndWindowTest(unittest.TestCase):
    def test_new_window_prefers_task_title(self):
        windows = [
            {"hwnd": 2, "title": "Steam", "class": "SDL_app", "visible": True},
            {"hwnd": 3, "title": "魔法少女的魔女审判", "class": "UnityWndClass",
             "visible": True},
        ]
        with mock.patch.object(op.uia, "list_windows", return_value=windows):
            result = op._new_window_after({1}, "打开魔女审判", 1)
        self.assertEqual(result.get("hwnd"), 3)
        self.assertGreater(result.get("score"), 0)

    def test_new_window_ignores_shell_and_old_window(self):
        windows = [
            {"hwnd": 1, "title": "旧窗口", "class": "Notepad", "visible": True},
            {"hwnd": 2, "title": "Program Manager", "class": "Progman",
             "visible": True},
        ]
        with mock.patch.object(op.uia, "list_windows", return_value=windows):
            self.assertEqual(op._new_window_after({1}, "任务", 1), {})

    def test_screenshot_action_returns_vision_description(self):
        with mock.patch.dict(op.config, {"desktop_allow_screenshot": True}), \
             mock.patch.object(op, "_vision_for_window",
                             return_value="画面中间有“开始游戏”按钮"), \
             mock.patch.object(op.uia, "window_title", return_value="Steam"):
            state = {"left": 2}
            result = op._execute(
                None, None, {"action": "screenshot", "reason": "看 Steam 库"},
                window=123, shot_state=state,
            )
        self.assertTrue(result.get("ok"))
        self.assertIn("开始游戏", result.get("description"))
        self.assertEqual(state["left"], 1)

    def test_auto_vision_when_uia_empty(self):
        empty_snap = {
            "ok": True, "hwnd": 1, "title": "Steam", "nodes": 0,
            "text": "[窗口 w1] Steam — SDL_app", "changed": None, "diff": "",
            "elements": [],
        }
        captured = []

        def fake_call(messages, **kwargs):
            captured.append(messages)
            return '{"action":"fail","summary":"看不到"}'

        with mock.patch.dict(op.config, {"desktop_allow_screenshot": True}), \
             mock.patch("plugins.desktop.targets.suggest_names", return_value=[]), \
             mock.patch.object(op, "_snapshot", return_value=empty_snap), \
             mock.patch.object(op.uia, "list_windows", return_value=[]), \
             mock.patch.object(op.uia, "backend", return_value=object()), \
             mock.patch.object(op, "_vision_for_window",
                               return_value="截图里能看到“开始游戏”按钮"), \
             mock.patch.object(op, "call_api_thinking", side_effect=fake_call):
            op.run_task(
                type("P", (), {
                    "action_llm": lambda self: None,
                    "worker_state": lambda self: {},
                    "on_progress": lambda self, text: None,
                    "_find_app_window": lambda self, name, prefer="": 0,
                })(),
                "看看 Steam 库里有什么", goal_id="test_auto_vision",
            )
        self.assertTrue(captured)
        content = captured[0][1]["content"]
        self.assertIn("【截图识别", content)
        self.assertIn("开始游戏", content)

    def test_screenshot_budget_zero_denies(self):
        with mock.patch.dict(op.config, {"desktop_allow_screenshot": True}):
            result = op._execute(
                None, None, {"action": "screenshot"}, window=123,
                shot_state={"left": 0},
            )
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error_class"), "permission_denied")


if __name__ == "__main__":
    unittest.main()
