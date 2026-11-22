"""
test_cli_chat.py
本地聊天室链路：输入入库/概念归档、关键词与可见消息注入、
本地行为通道优先级，以及同步回复不再丢失精确关键词召回。
"""
import asyncio
import os
import shutil
import sys
import time
import unittest
from unittest.mock import patch

import numpy as np

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from core import chat_pipeline as CP
from core import cognition as C
from core import concept_store as CS
from core import memory_engine as ME


class ChatPipelineTest(unittest.TestCase):
    def setUp(self):
        C._clear_chat_messages()

    def test_ingest_writes_memory_concept_and_injections(self):
        calls = {}

        def fake_create(fragment, half_life=None, occurred_at=None):
            calls.setdefault("memories", []).append(
                (fragment, half_life, occurred_at)
            )
            return f"m{len(calls['memories'])}"

        with patch.object(CP, "decompose_input", return_value=(
                ["你告诉我，今天很累", "你希望我早点休息"],
                "普通", {"参与者": ["辉夜"], "最近话题": "累"},
                ["很累", "休息"], "你说今天很累", "none")), \
             patch.object(CP, "_write_memory", side_effect=fake_create), \
             patch.object(CP, "inject_keywords") as inj_kw, \
             patch.object(CP, "inject_user_input") as inj_input, \
             patch.object(CP, "inject_time_intent") as inj_time, \
             patch.object(CP, "inject_chat_message") as inj_chat, \
             patch.object(CP, "add_to_history") as add_hist, \
             patch.object(CP, "set_state") as set_state, \
             patch.object(CP, "save_state"), \
             patch("core.concept_store.record_concept") as record_concept, \
             patch("core.biorhythm.BIORHYTHM.is_asleep", return_value=False):
            result = CP.ingest_user_message("今天很累，想早点休息")

        self.assertEqual(len(calls["memories"]), 2)
        for fragment, half_life, occurred_at in calls["memories"]:
            self.assertTrue(fragment)
            self.assertIsNotNone(half_life)
            self.assertIsNotNone(occurred_at)
        record_concept.assert_called_once()
        args, kwargs = record_concept.call_args
        self.assertEqual(args[0], "你说今天很累")
        self.assertEqual(args[1], ["m1", "m2"])
        self.assertEqual(kwargs.get("alias"), "今天很累，想早点休息")
        inj_kw.assert_called_once()
        inj_input.assert_called_once_with("今天很累，想早点休息")
        inj_time.assert_called_once_with("none")
        inj_chat.assert_called_once()
        # pinned 消息使用理解层片段；没有片段时由原文兜底
        self.assertEqual(
            inj_chat.call_args[0][0],
            ["你告诉我，今天很累", "你希望我早点休息"],
        )
        add_hist.assert_called_once_with(
            "你", "今天很累，想早点休息", None, source="CLI"
        )
        set_state.assert_called_once()
        self.assertEqual(result["memory_ids"], ["m1", "m2"])

    def test_ingest_falls_back_when_no_fragment(self):
        with patch.object(CP, "decompose_input", return_value=(
                [], "普通", None, [], "", "none")), \
             patch.object(CP, "_write_memory", return_value=None), \
             patch.object(CP, "inject_keywords"), \
             patch.object(CP, "inject_user_input"), \
             patch.object(CP, "inject_time_intent"), \
             patch.object(CP, "inject_chat_message") as inj_chat, \
             patch.object(CP, "add_to_history"), \
             patch("core.biorhythm.BIORHYTHM.is_asleep", return_value=False):
            CP.ingest_user_message("你好呀")

        inj_chat.assert_called_once()
        self.assertEqual(inj_chat.call_args[0][0], ["你告诉我，你好呀"])

    def test_ingest_records_wake_when_asleep(self):
        with patch.object(CP, "decompose_input", return_value=(
                ["你告诉我，醒醒"], "普通", None, [], "", "none")), \
             patch.object(CP, "_write_memory", return_value="m1"), \
             patch.object(CP, "inject_keywords"), \
             patch.object(CP, "inject_user_input"), \
             patch.object(CP, "inject_time_intent"), \
             patch.object(CP, "inject_chat_message"), \
             patch.object(CP, "add_to_history"), \
             patch("core.biorhythm.BIORHYTHM.is_asleep", return_value=True), \
             patch("core.biorhythm.BIORHYTHM.wake") as wake:
            CP.ingest_user_message("醒醒")

        wake.assert_called_once_with("local_chat")


class ChatMessageChannelTest(unittest.TestCase):
    def tearDown(self):
        C.set_local_channel(None)
        C._clear_chat_messages()

    def test_inject_and_consume_once(self):
        C.inject_chat_message(["你告诉我，明天要早起"], real_ts=time.time())
        self.assertTrue(C._has_pending_chat())
        items = C._consume_chat_messages()
        self.assertEqual(len(items), 1)
        self.assertIn("你告诉我，明天要早起", items[0][1])
        self.assertTrue(items[0][1].startswith("["))
        self.assertFalse(C._has_pending_chat())
        self.assertEqual(C._consume_chat_messages(), [])

    def test_local_channel_wins_without_touching_plugins(self):
        class FakeChannel:
            local_chat = True

        channel = FakeChannel()
        C.set_local_channel(channel)
        # 本地聊天模式直接返回本地通道，不能去查软件/插件状态
        with patch.object(C.APP_CONTEXT, "any_app_open",
                          side_effect=AssertionError("本地聊天不应检查插件")):
            self.assertIs(C._round_channel(), channel)
            self.assertTrue(C.is_local_chat_active())

        # 注销后恢复原有优先级：打开软件时跟随软件通道
        C.set_local_channel(None)
        app_channel = object()
        with patch.object(C.APP_CONTEXT, "any_app_open", return_value=True), \
             patch.object(C.APP_CONTEXT, "current_channel", return_value=app_channel):
            self.assertIs(C._round_channel(), app_channel)

    def test_local_channel_send_prints(self):
        from core.cli_chat import LocalChatChannel

        class FakeConsole:
            def __init__(self):
                self.lines = []

            def bot_message(self, text):
                self.lines.append(text)

        console = FakeConsole()
        channel = LocalChatChannel(console)
        ok = asyncio.run(channel.send_text("local", "晚上好"))
        self.assertTrue(ok)
        self.assertEqual(console.lines, ["晚上好"])


class GenerateResponseRecallTest(unittest.TestCase):
    """同步回复路径必须包含精确关键词命中的记忆（旧实现会丢掉它们）。"""

    def test_exact_keyword_results_reach_prompt(self):
        mem = {
            "id": "old-memory",
            "content": "你告诉我，周三要交实验报告",
            "creation_time": time.time() - 3600,
        }
        captured = {}

        def fake_verbalize(memories, keywords=None, new_state=None, user_input=None, **kwargs):
            captured["memories"] = list(memories)
            return {"say": False, "text": ""}

        with patch.object(C, "decompose_input", return_value=(
                [], "普通", None, ["实验报告"], "", "none")), \
             patch.object(C, "retrieve_by_concept", return_value=([], [], False)), \
             patch.object(C, "retrieve_similar", return_value=[]), \
             patch.object(C, "retrieve_by_exact_keywords", return_value=[(0.85, mem)]), \
             patch.object(C, "pathfind_activation", return_value=[]), \
             patch.object(C, "verbalize", side_effect=fake_verbalize), \
             patch.object(C, "inject_keywords"), \
             patch.object(C, "inject_user_input"), \
             patch.object(C, "inject_time_intent"):
            reply, _, _, should_speak = C.generate_response("实验报告什么时候交")

        self.assertEqual(reply, "")
        self.assertFalse(should_speak)
        self.assertTrue(
            any("周三要交实验报告" in m for m in captured["memories"]),
            f"精确关键词命中的记忆应进入提示词，实际: {captured['memories']}",
        )


class ChatPipelineIntegrationTest(unittest.TestCase):
    """用临时数据库跑真实的 create_memory/词网/概念层，验证入库与召回。"""

    TMP = os.path.join(PROJECT_DIR, "data", "test", "_cli_chat_integration")

    def setUp(self):
        shutil.rmtree(self.TMP, ignore_errors=True)
        os.makedirs(self.TMP, exist_ok=True)
        db_path = os.path.join(self.TMP, "memory.db")

        self._saved_module = {}
        # 记忆引擎的全局容器与索引
        self._saved_me = {}
        for name, factory in (
            ("memories", dict), ("hot_ids", set), ("links", dict),
            ("wordweb", dict), ("word_to_memories", dict),
            ("pending_deletion", set),
        ):
            self._saved_me[name] = getattr(ME, name)
            setattr(ME, name, factory())
        self._saved_faiss = (ME._faiss_index, ME._faiss_to_mem, ME._mem_to_faiss)
        self._saved_me_db = ME.DB_FILE
        self._saved_me_conn = ME._db_conn
        ME.DB_FILE = db_path
        ME._db_conn = None
        ME._init_faiss_index()

        # 概念层数据库与索引
        self._saved_cs_db = CS.DB_FILE
        self._saved_cs_conn = CS._db_conn
        self._saved_cs_faiss = (
            CS._concept_faiss, CS._faiss_to_concept, CS._concept_to_faiss
        )
        self._saved_last_concept = CS._last_concept_id
        CS.DB_FILE = db_path
        CS._db_conn = None
        CS._concept_faiss = None
        CS._faiss_to_concept = []
        CS._concept_to_faiss = {}
        CS._last_concept_id = None

        C._clear_chat_messages()

    def tearDown(self):
        C._clear_chat_messages()
        if ME._db_conn is not None:
            ME._db_conn.close()
        ME._db_conn = self._saved_me_conn
        ME.DB_FILE = self._saved_me_db
        for name, value in self._saved_me.items():
            setattr(ME, name, value)
        ME._faiss_index, ME._faiss_to_mem, ME._mem_to_faiss = self._saved_faiss

        if CS._db_conn is not None:
            CS._db_conn.close()
        CS._db_conn = self._saved_cs_conn
        CS.DB_FILE = self._saved_cs_db
        CS._concept_faiss, CS._faiss_to_concept, CS._concept_to_faiss = self._saved_cs_faiss
        CS._last_concept_id = self._saved_last_concept
        shutil.rmtree(self.TMP, ignore_errors=True)

    @staticmethod
    def _axis_vec(index: int):
        vec = np.zeros(ME.EMBED_DIM, dtype=np.float32)
        vec[index % ME.EMBED_DIM] = 1.0
        return vec

    def test_message_is_stored_and_recallable(self):
        fragment = "你告诉我，作业明天要交"
        concept_name = "物理作业要交"
        vectors = {
            fragment: self._axis_vec(0),
            "作业": self._axis_vec(0),
            concept_name: self._axis_vec(1),
        }

        def fake_vector(text):
            return vectors.get(str(text or "").strip(), self._axis_vec(2))

        def fake_embed(text):
            return np.asarray(fake_vector(text), dtype=np.float32).reshape(1, -1)

        with patch.object(CP, "decompose_input", return_value=(
                [fragment], "普通", None, ["作业"], concept_name, "none")), \
             patch.object(CP, "add_to_history"), \
             patch.object(CP, "inject_keywords"), \
             patch.object(CP, "inject_user_input"), \
             patch.object(CP, "inject_time_intent"), \
             patch.object(CP, "inject_chat_message"), \
             patch.object(ME, "text_to_vector", side_effect=fake_vector), \
             patch.object(CS, "_embed", side_effect=fake_embed), \
             patch("core.biorhythm.BIORHYTHM.is_asleep", return_value=False):
            result = CP.ingest_user_message("作业明天要交", occurred_at=time.time())

            self.assertEqual(len(result["memory_ids"]), 1)
            mem_id = result["memory_ids"][0]
            self.assertIn(mem_id, ME.memories)
            self.assertTrue(any("作业" in m["content"] for m in ME.memories.values()))

            # 精确关键词召回（旧 CLI 路径丢掉精确结果，这里必须命中）
            exact = ME.retrieve_by_exact_keywords(["作业"], k=5)
            self.assertTrue(any("作业" in mem["content"] for _, mem in exact))

            # 向量召回
            similar = ME.retrieve_similar("作业", k=5)
            self.assertTrue(any("作业" in mem["content"] for _, mem in similar))

            # 概念层归档与召回
            cid = CS.get_last_concept_id()
            self.assertIsNotNone(cid)
            events, _ = CS.select_episodes(cid, "none")
            members = CS.fetch_members(events)
            self.assertIn(mem_id, [mem["id"] for mem, _ in members])
            matches = CS.match_concepts("", ["作业"])
            self.assertTrue(any(m["id"] == cid for m in matches))


class CognitiveLoopLocalChatTest(unittest.TestCase):
    """后台认知循环在没有打开软件时，也能把主动消息送到本地聊天通道。"""

    def setUp(self):
        C.KEYWORDS.clear()
        C._keyword_queue.clear()
        C._clear_chat_messages()
        C._graceful_stop = False

    def tearDown(self):
        C.set_local_channel(None)
        C._clear_chat_messages()
        C.KEYWORDS.clear()
        C._keyword_queue.clear()
        C._graceful_stop = False
        C._cognitive_running = False

    def test_background_loop_sends_to_local_chat(self):
        captured = {}

        class FakeChannel:
            local_chat = True
            source = "CLI"

            def __init__(self):
                self.sent = []

            def resolve_target(self, fallback=None):
                return "local"

            def outbound_options(self, target):
                return {}

            async def send_text(self, target, text, **kwargs):
                self.sent.append(text)
                return True

            def emit_outbound(self, text, kind="text"):
                return None

            def action_llm_profile(self):
                return None

            def action_include_reasoning(self):
                return False

        class FakeBehavior:
            def __init__(self, *args, **kwargs):
                pass

            def think(self, memories, keywords=None, new_state=None, user_input=None,
                      pinned=None, timestamps=None, pinned_timestamps=None,
                      body_state=None, include_reasoning=False):
                captured["pinned"] = list(pinned or [])
                return {"say": True, "text": "我在呢"}

        channel = FakeChannel()

        async def fake_action(*args, **kwargs):
            return None

        async def scenario():
            C.set_local_channel(channel)
            task = asyncio.create_task(C.cognitive_loop())
            # 等循环启动并进入第一轮休眠，再模拟用户说话
            await asyncio.sleep(0.05)
            C.inject_chat_message(["你告诉我，在吗"], real_ts=time.time())
            C.inject_keywords(["在吗"], "test")
            for _ in range(100):
                if channel.sent:
                    break
                await asyncio.sleep(0.02)
            C.request_graceful_stop()
            C._wake_cognitive_loop()
            await asyncio.wait_for(task, timeout=5.0)

        from contextlib import ExitStack

        with ExitStack() as stack:
            patches = [
                patch.object(C, "BehaviorEngine", FakeBehavior),
                patch.object(C, "_run_action_decision", fake_action),
                patch.object(C, "create_memory", return_value="reply-mem"),
                patch.object(C, "retrieve_by_concept", return_value=([], [], False)),
                patch.object(C, "retrieve_and_diffuse", return_value=[]),
                patch.object(C, "_pick_seed_text", return_value=None),
                patch.object(C, "append_log"),
                patch.object(C.OUTPUT_GUARD, "is_repeat", return_value=False),
                patch.object(C.OUTPUT_GUARD, "add"),
                patch.object(C.APP_CONTEXT, "refresh",
                             side_effect=AssertionError("本地聊天不应刷新插件状态")),
                patch.object(C.APP_CONTEXT, "has_context", return_value=False),
                patch.object(C.APP_CONTEXT, "any_app_open",
                             side_effect=AssertionError("本地聊天不应检查插件")),
                patch.object(C.APP_CONTEXT, "current_plugin",
                             side_effect=AssertionError("本地聊天不应读取插件")),
                patch.object(C.APP_CONTEXT, "snapshot", return_value=[]),
                patch.object(C.APP_CONTEXT, "latest_line", return_value=""),
                patch.object(C.BIORHYTHM, "tick"),
                patch.object(C.BIORHYTHM, "is_asleep", return_value=False),
                patch.object(C.BIORHYTHM, "body_state_text", return_value=None),
                patch("core.llm_interface.add_to_history"),
                patch("core.concept_store.append_member", return_value=True),
                patch("core.concept_store.get_last_concept_id", return_value=None),
            ]
            for item in patches:
                stack.enter_context(item)
            asyncio.run(scenario())

        self.assertEqual(channel.sent, ["我在呢"])
        self.assertTrue(
            any("在吗" in p for p in captured.get("pinned", [])),
            f"用户刚说的话应作为 pinned 记忆进入本轮，实际: {captured.get('pinned')}",
        )


class RuntimeShutdownTest(unittest.TestCase):
    def test_shutdown_always_stops_runtime(self):
        from core.cli_chat import _shutdown_runtime

        class FakeRuntime:
            def __init__(self):
                self.stopped = False

            def shutdown(self):
                self.stopped = True

        runtime = FakeRuntime()
        _shutdown_runtime(runtime)
        self.assertTrue(runtime.stopped)
        self.assertFalse(hasattr(runtime, "keep_ollama"))


if __name__ == "__main__":
    unittest.main()
