import time
import unittest
from unittest import mock

from core import behavior, cognition
import panel_runtime


class MaintenanceFakeThinkTest(unittest.TestCase):
    def test_generate_response_internal_does_not_trigger_global_loop(self):
        captured = {}

        def fake_verbalize(memories, keywords=None, new_state=None, user_input=None, **kwargs):
            captured["user_input"] = user_input
            captured["keywords"] = list(keywords or [])
            return {"say": True, "text": "这是伪造出来的想法"}

        with mock.patch.object(cognition, "decompose_input", return_value=(
                ["片段"], "普通", None, ["关键词"], "", "none")), \
             mock.patch.object(cognition, "retrieve_by_concept", return_value=([], [], False)), \
             mock.patch.object(cognition, "retrieve_similar", return_value=[]), \
             mock.patch.object(cognition, "retrieve_by_exact_keywords", return_value=[]), \
             mock.patch.object(cognition, "pathfind_activation", return_value=[]), \
             mock.patch.object(cognition, "verbalize", side_effect=fake_verbalize), \
             mock.patch.object(cognition, "create_memory", return_value="m1"), \
             mock.patch.object(cognition, "inject_user_input") as inject_input, \
             mock.patch.object(cognition, "inject_keywords") as inject_keywords, \
             mock.patch.object(cognition, "inject_time_intent") as inject_time, \
             mock.patch.object(cognition, "add_link"), \
             mock.patch.object(cognition.OUTPUT_GUARD, "is_repeat", return_value=False), \
             mock.patch.object(cognition.OUTPUT_GUARD, "add"), \
             mock.patch.object(cognition.SHORT_TERM, "add_thought") as add_thought:
            reply, _, mem_ids, should_speak = cognition.generate_response(
                "请思考一下明天要做什么", internal=True
            )

        self.assertEqual(reply, "这是伪造出来的想法")
        self.assertFalse(should_speak)
        self.assertEqual(captured["user_input"], "请思考一下明天要做什么")
        self.assertEqual(mem_ids, ["m1"])
        add_thought.assert_called_once_with("这是伪造出来的想法", False)
        # 内部推演不得提前向认知循环投递输入/关键词
        inject_input.assert_not_called()
        inject_keywords.assert_not_called()
        inject_time.assert_not_called()

    def test_behavior_prompt_contains_current_input(self):
        captured = {}

        def fake_call(messages, **kwargs):
            captured["messages"] = messages
            return '{"say": false, "text": "想一想"}'

        with mock.patch("core.llm_interface.call_api_thinking", side_effect=fake_call), \
             mock.patch("core.llm_interface.fingerprint_prompt"), \
             mock.patch.object(behavior, "append_log"):
            result = behavior.BehaviorEngine().think(
                memories=[], keywords=[], user_input="请思考量子纠缠",
                pinned=["[刚刚] 我想：先休息"],
            )

        self.assertEqual(result["text"], "想一想")
        user_content = captured["messages"][1]["content"]
        self.assertIn("请思考量子纠缠", user_content)
        self.assertIn("先休息", user_content)

    def test_runtime_fake_think_writes_history_and_queues_next_round(self):
        runtime = panel_runtime.Runtime()
        with mock.patch.object(runtime, "initialize"), \
             mock.patch.object(
                 cognition, "generate_response",
                 return_value=("今晚早点睡", "x", [], False),
             ) as generate, \
             mock.patch("utils.message_history.add_message") as add_message, \
             mock.patch.object(cognition, "inject_user_input"), \
             mock.patch.object(cognition, "inject_keywords") as inject_keywords, \
             mock.patch.object(
                 cognition, "extract_keywords_jieba",
                 return_value=["早点睡"],
             ), \
             mock.patch("utils.persistence.save_all_data"), \
             mock.patch("utils.persistence.save_state"):
            reply = runtime.fake_think("今晚要做什么")

        self.assertEqual(reply, "今晚早点睡")
        generate.assert_called_once_with("今晚要做什么", internal=True)
        add_message.assert_called_once_with(
            mock.ANY, "我想：今晚早点睡", "伪造思考"
        )
        inject_keywords.assert_called_once_with(["早点睡"], "fake_think")


class MaintenanceInjectMemoryTest(unittest.TestCase):
    def test_inject_memory_adds_pinned_context_and_keywords(self):
        runtime = panel_runtime.Runtime()
        with mock.patch.object(runtime, "initialize"), \
             mock.patch(
                 "core.memory_engine.create_memory", return_value="mem-1"
             ) as create_memory, \
             mock.patch.object(cognition, "inject_chat_message") as inject_chat, \
             mock.patch.object(cognition, "inject_user_input") as inject_input, \
             mock.patch.object(cognition, "inject_keywords") as inject_keywords, \
             mock.patch.object(
                 cognition, "extract_keywords_jieba",
                 return_value=["管理员", "消息"],
             ), \
             mock.patch("utils.persistence.save_all_data"):
            mid = runtime.inject_memory("管理员注入的消息")

        self.assertEqual(mid, "mem-1")
        create_memory.assert_called_once_with("管理员注入的消息")
        inject_chat.assert_called_once()
        args, kwargs = inject_chat.call_args
        self.assertEqual(args[0], ["管理员注入的消息"])
        self.assertIn("real_ts", kwargs)
        inject_input.assert_called_once_with("管理员注入的消息")
        inject_keywords.assert_called_once_with(["管理员", "消息"], "admin_inject")


if __name__ == "__main__":
    unittest.main()
