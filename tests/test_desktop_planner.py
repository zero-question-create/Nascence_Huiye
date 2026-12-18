import json
import unittest
from unittest import mock

from plugins.desktop import planner, verifier


class PlannerTest(unittest.TestCase):
    def test_should_plan(self):
        self.assertFalse(planner.should_plan("打开记事本"))
        self.assertTrue(planner.should_plan("打开记事本，在编辑区写一行字，然后保存"))

    def test_plan_parse_and_advance(self):
        raw = json.dumps({
            "acceptance": ["记事本窗口出现", "文字写进编辑区"],
            "steps": [
                {"text": "打开记事本", "acceptance": "看到记事本窗口"},
                {"text": "写入文字", "acceptance": "编辑区有文字"},
            ],
        }, ensure_ascii=False)
        with mock.patch.object(planner, "find_plan", return_value=None), \
             mock.patch.object(planner, "call_api_thinking", return_value=raw):
            plan = planner.plan_task("打开记事本，在编辑区写一行字，然后保存")
        self.assertIsNotNone(plan)
        self.assertEqual(len(plan.steps), 2)
        self.assertEqual(plan.steps[0].status, "active")
        plan.advance("launch", {"ok": True})
        self.assertEqual(plan.steps[0].status, "done")
        self.assertEqual(plan.steps[1].status, "active")
        self.assertTrue(plan.prompt_text().startswith("【计划】"))

    def test_cached_plan_starts_from_first_step(self):
        cached = {
            "goal": "旧任务",
            "current": 1,
            "acceptance": ["完成"],
            "steps": [
                {"text": "第一步", "acceptance": "看到 A", "status": "done"},
                {"text": "第二步", "acceptance": "看到 B", "status": "active"},
            ],
        }
        with mock.patch.object(planner, "find_plan", return_value=cached):
            plan = planner.plan_task("打开记事本，在编辑区写一行字，然后保存")
        self.assertIsNotNone(plan)
        self.assertEqual(plan.current, 0)
        self.assertEqual(plan.steps[0].status, "active")
        self.assertEqual(plan.steps[1].status, "pending")

    def test_plan_failure_returns_none(self):
        with mock.patch.object(planner, "find_plan", return_value=None), \
             mock.patch.object(planner, "call_api_thinking", side_effect=RuntimeError("x")):
            self.assertIsNone(planner.plan_task("打开记事本，然后写一行字"))


class VerifierTest(unittest.TestCase):
    def test_close_window_still_alive(self):
        action = {"action": "close_window"}
        result = {"ok": True, "hwnd": 123}
        with mock.patch.object(verifier.uia, "window_exists", return_value=True):
            verdict = verifier.verify_action(action, result, backend=None)
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["error_class"], "close_failed")

    def test_done_open_target_missing(self):
        plugin = mock.Mock()
        plugin._find_app_window.return_value = 0
        verdict = verifier.verify_done("打开记事本", "打开了", plugin)
        self.assertFalse(verdict["ok"])

    def test_done_close_target_alive(self):
        plugin = mock.Mock()
        plugin._find_app_window.return_value = 42
        with mock.patch.object(verifier.uia, "window_exists", return_value=True):
            verdict = verifier.verify_done("关闭记事本", "关闭了", plugin)
        self.assertFalse(verdict["ok"])

    def test_done_plain_summary(self):
        plugin = mock.Mock()
        verdict = verifier.verify_done("看看最前面的程序", "是 Cent Browser", plugin)
        self.assertTrue(verdict["ok"])

    def test_done_inspection_task_not_treated_as_open(self):
        plugin = mock.Mock()
        plugin._find_app_window.return_value = 0
        verdict = verifier.verify_done(
            "看看《魔法少女的魔女审判》的窗口有没有打开，把结果告诉我",
            "游戏窗口已经打开，标题是 manosaba",
            plugin,
        )
        self.assertTrue(verdict["ok"])
        plugin._find_app_window.assert_not_called()


if __name__ == "__main__":
    unittest.main()
