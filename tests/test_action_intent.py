import asyncio
import unittest
from unittest import mock

from core import action_layer
from core import cognition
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

    def test_action_decision_uses_context_hint_without_name_error(self):
        apps = [{
            "id": "desktop", "label": "电脑", "open": False,
            "actionable": True, "unread": 0, "conversations": [],
        }]

        async def run():
            loop = asyncio.get_running_loop()
            with mock.patch.object(action_layer, "action_enabled", return_value=True), \
                 mock.patch.object(action_layer, "note_enabled", return_value=True), \
                 mock.patch.object(
                     action_layer, "decide_action",
                     return_value={"action": "none", "detail": ""},
                 ), mock.patch.object(
                     cognition.APP_CONTEXT, "prompt_state", return_value=apps,
                 ), mock.patch.object(
                     cognition.APP_CONTEXT, "action_llm_profile", return_value=None,
                 ), mock.patch.object(
                     cognition.APP_CONTEXT, "action_include_reasoning",
                     return_value=False,
                 ), mock.patch(
                     "core.asset_library.list_pending", return_value=[]
                 ), mock.patch(
                     "core.asset_library.available_kinds", return_value=[]
                 ), mock.patch(
                     "plugins.registry.plugin_ids", return_value=[]
                 ):
                    return await cognition._run_action_decision(
                        loop, "点开试试", False, False, [], None, None,
                        context_hint="你打开魔法少女的魔女审判",
                    )

        self.assertIsNone(asyncio.run(run()))


if __name__ == "__main__":
    unittest.main()
