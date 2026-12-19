import time
import unittest
from unittest import mock

from core import behavior, short_term
from core.apps import AppContext
from core.behavior import BehaviorEngine
from core.short_term import ShortTermMemory


class DynamicTimeLabelTest(unittest.TestCase):
    def test_app_context_relabels_on_each_snapshot(self):
        context = AppContext(max_lines=10)
        ts = time.time() - 180
        with mock.patch("core.apps.get_relative_time_phrase", return_value="几分钟前"):
            context.remember("何故之有说：在吗", real_ts=ts)
            first = context.texts()[0]
        self.assertEqual(first, "[几分钟前] 何故之有说：在吗")
        with mock.patch("core.apps.get_relative_time_phrase", return_value="几十分钟前"):
            second = context.texts()[0]
        self.assertEqual(second, "[几十分钟前] 何故之有说：在吗")

    def test_app_context_keeps_timed_content_lines(self):
        context = AppContext(max_lines=10)
        old_ts = time.time() - 1800
        with mock.patch("core.apps.get_relative_time_phrase", return_value="几十分钟前"):
            context._remember_result({
                "ok": True,
                "detail": "我点开了测试群的对话",
                "timed_content_lines": [(old_ts, "何故之有说：旧消息")],
            })
            texts = context.texts()
        self.assertTrue(any("[几十分钟前] 何故之有说：旧消息" in t for t in texts))

    def test_behavior_prompt_relabels_frozen_labels(self):
        captured = {}

        def fake_call(messages, **kwargs):
            captured["messages"] = messages
            return '{"say": false, "text": "嗯"}'

        old_ts = time.time() - 1800
        with mock.patch("core.llm_interface.call_api_thinking", side_effect=fake_call), \
             mock.patch("core.llm_interface.fingerprint_prompt"), \
             mock.patch.object(behavior, "append_log"):
            BehaviorEngine().think(
                memories=[],
                keywords=[],
                pinned=["[现在] 何故之有说：旧消息"],
                pinned_timestamps=[old_ts],
            )
        user_content = captured["messages"][1]["content"]
        self.assertIn("[几十分钟前] 何故之有说：旧消息", user_content)
        self.assertNotIn("[现在] 何故之有说：旧消息", user_content)

    def test_short_term_relabels_without_reinserting(self):
        memory = ShortTermMemory(limit=5)
        old_ts = time.time() - 1800
        with mock.patch.object(short_term.clock, "to_real_time", side_effect=lambda x: x), \
             mock.patch("core.short_term.get_relative_time_phrase", return_value="刚刚"):
            memory.add_thought("旧想法", False, ts=old_ts)
            first = memory.recent()[0][1]
        with mock.patch("core.short_term.get_relative_time_phrase", return_value="几十分钟前"):
            second = memory.recent()[0][1]
        self.assertTrue(first.startswith("[刚刚] 我想："))
        self.assertTrue(second.startswith("[几十分钟前] 我想："))


if __name__ == "__main__":
    unittest.main()
