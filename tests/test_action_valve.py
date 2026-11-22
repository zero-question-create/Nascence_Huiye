import unittest

from core.action_valve import (
    ACTION_VALVE,
    ActionIntent,
    ActionValve,
    CLICK,
    NAVIGATE,
    SIDE_EFFECT,
)


class ActionValveTest(unittest.TestCase):
    def setUp(self):
        self.valve = ActionValve()
        self.gid = self.valve.begin_goal(text="测试目标")

    def intent(self, action, target="", payload="", override=False):
        return ActionIntent(
            action=action,
            target=target,
            payload=payload,
            goal_id=self.gid,
            user_override=override,
        )

    def test_click_without_progress_escalates(self):
        intent = self.intent("click", "button:save")
        verdict = self.valve.check(intent, "s1")
        self.assertEqual(verdict.decision, "allow")
        self.valve.record(intent, "s1")

        verdict = self.valve.check(intent, "s1")
        self.assertEqual(verdict.decision, "wait")

        self.valve.record(intent, "s1")
        verdict = self.valve.check(intent, "s1")
        self.assertEqual(verdict.decision, "replan")
        self.assertTrue(self.valve.mark_replan(self.gid))
        self.assertTrue(self.valve.mark_replan(self.gid))
        self.assertFalse(self.valve.mark_replan(self.gid))

    def test_click_allowed_when_state_changes(self):
        intent = self.intent("click", "button:next")
        self.valve.check(intent, "s1")
        self.valve.record(intent, "s1")
        verdict = self.valve.check(intent, "s2")
        self.assertEqual(verdict.decision, "allow")

    def test_navigate_allows_repeats_while_content_changes(self):
        intent = self.intent("scroll", "message-list", "down")
        for state in ("s1", "s2", "s3", "s4"):
            verdict = self.valve.check(intent, state)
            self.assertEqual(verdict.decision, "allow")
            self.valve.record(intent, state)

    def test_navigate_stops_at_boundary(self):
        intent = self.intent("scroll", "message-list", "down")
        self.valve.check(intent, "s1")
        self.valve.record(intent, "s1")
        self.assertEqual(self.valve.check(intent, "s1").decision, "wait")
        self.valve.record(intent, "s1")
        self.assertEqual(self.valve.check(intent, "s1").decision, "block")

    def test_side_effect_exactly_once(self):
        intent = self.intent("send", "chat:23顾逸铖", "午饭吃了吗")
        self.assertEqual(self.valve.check(intent, "s1").decision, "allow")
        self.valve.record(intent, "s1")
        self.assertEqual(self.valve.check(intent, "s2").decision, "block")
        self.assertEqual(
            self.valve.check(self.intent("send", "chat:23顾逸铖", "另一句话"), "s2").decision,
            "allow",
        )

    def test_override_allows_explicit_repeat(self):
        intent = self.intent("send", "chat:test", "再说一次")
        self.valve.grant_override(self.gid, budget=2)
        self.assertEqual(self.valve.check(intent, "s1").decision, "allow")
        self.valve.record(intent, "s1")
        self.assertEqual(self.valve.check(intent, "s2").decision, "allow")
        self.valve.record(intent, "s2")
        self.assertEqual(self.valve.check(intent, "s3").decision, "block")

    def test_goal_budget_aborts(self):
        gid = self.valve.begin_goal(text="预算", max_actions=2)
        intent = ActionIntent(action="click", target="a", goal_id=gid)
        self.valve.check(intent, "s1")
        self.valve.record(intent, "s1")
        self.valve.check(intent, "s2")
        self.valve.record(intent, "s2")
        self.assertEqual(self.valve.check(intent, "s3").decision, "abort")

    def test_goal_classification(self):
        self.assertEqual(ActionIntent(action="scroll").signature()[0], NAVIGATE)
        self.assertEqual(ActionIntent(action="send").signature()[0], SIDE_EFFECT)
        self.assertEqual(ActionIntent(action="click").signature()[0], CLICK)


if __name__ == "__main__":
    unittest.main()
