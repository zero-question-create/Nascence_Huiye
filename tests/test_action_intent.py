import unittest

from core.cognition import _looks_like_action_intent


class ActionIntentGateTest(unittest.TestCase):
    def test_action_verbs_trigger_action_decision(self):
        self.assertTrue(_looks_like_action_intent("写着让我打开，图标就在桌面上，点开试试"))
        self.assertTrue(_looks_like_action_intent("你打开魔法少女的魔女审判"))
        self.assertTrue(_looks_like_action_intent("在 Steam 里搜一下 KARDS"))

    def test_plain_observation_does_not_trigger(self):
        self.assertFalse(_looks_like_action_intent("我在想今天天气怎么样"))
        self.assertFalse(_looks_like_action_intent("看看窗外，天色暗了"))
        self.assertFalse(_looks_like_action_intent(""))


if __name__ == "__main__":
    unittest.main()
