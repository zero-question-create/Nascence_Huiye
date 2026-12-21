# -*- coding: utf-8 -*-
"""离线回归：媒体解析/回写/保存链路修复。不连 NapCat，不写运行时数据。"""
import asyncio
import base64
import os
import shutil
import tempfile
import time
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

from PIL import Image

from core import action_layer as AL
from core import asset_library as A
from core import llm_interface as L
from core import media_store as M
from core.skills.builtin import read_media


def _png_bytes() -> bytes:
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp.close()
    try:
        Image.new("RGB", (8, 8), (255, 0, 0)).save(tmp.name)
        with open(tmp.name, "rb") as handle:
            return handle.read()
    finally:
        try:
            os.remove(tmp.name)
        except OSError:
            pass


class TranscriptUpdateTest(unittest.TestCase):
    def setUp(self):
        import plugins.qq_napcat.runtime as RT
        self.RT = RT
        self.old = (
            RT._app_transcript, RT._app_seen_transcript_ids,
            RT._app_seen_transcript_order, RT._app_read_start,
            RT._app_at_bottom, RT._app_open, RT._app_current_group,
        )
        RT._app_transcript = {}
        RT._app_seen_transcript_ids = set()
        RT._app_seen_transcript_order = deque(maxlen=500)
        RT._app_read_start = {}
        RT._app_at_bottom = {}
        RT._app_open = True
        RT._app_current_group = "g1"

    def tearDown(self):
        RT = self.RT
        (RT._app_transcript, RT._app_seen_transcript_ids,
         RT._app_seen_transcript_order, RT._app_read_start,
         RT._app_at_bottom, RT._app_open, RT._app_current_group) = self.old

    def test_preview_replaced_by_enriched_line(self):
        RT = self.RT
        RT._app_transcript["g1"] = deque([(100.0, "落月说：（发送了1个媒体）", "mid1")])
        RT._app_mark_seen("mid1")
        remembered = []
        with mock.patch.object(RT, "_app_remember", side_effect=lambda line, real_ts=None: remembered.append(line)):
            changed = RT._app_record_message(
                "g1", "mid1", "落月说：（发送了一张图片，内容是“一只猫”）", real_ts=100.0,
            )
        self.assertTrue(changed)
        entry = list(RT._app_transcript["g1"])[0]
        self.assertIn("一只猫", entry[1])
        self.assertEqual(entry[2], "mid1")
        self.assertEqual(remembered, ["落月说：（发送了一张图片，内容是“一只猫”）"])
        # 同一内容重复写入不应重复更新/推送
        with mock.patch.object(RT, "_app_remember", side_effect=lambda line, real_ts=None: remembered.append(line)):
            again = RT._app_record_message(
                "g1", "mid1", "落月说：（发送了一张图片，内容是“一只猫”）", real_ts=100.0,
            )
        self.assertFalse(again)
        self.assertEqual(len(remembered), 1)


class AssetPendingFullTextTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nhy_media_fix_test_"))
        self.old = (
            A.ASSET_ROOT, A.INDEX_FILE, A.STAGING_DIR, A._pending, A._pending_seq,
            M.STORE_FILE, M.MEDIA_DIR, A._index,
        )
        A.ASSET_ROOT = str(self.tmp / "assets")
        A.INDEX_FILE = str(self.tmp / "assets" / "index.json")
        A.STAGING_DIR = str(self.tmp / "staging")
        A._pending = {}
        A._pending_seq = 0
        A._index = None
        M.STORE_FILE = self.tmp / "media_store.json"
        M.MEDIA_DIR = self.tmp / "media"

    def tearDown(self):
        (A.ASSET_ROOT, A.INDEX_FILE, A.STAGING_DIR, A._pending, A._pending_seq,
         M.STORE_FILE, M.MEDIA_DIR, A._index) = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pending_and_asset_keep_full_description_and_media_link(self):
        src = self.tmp / "pic.png"
        Image.new("RGB", (8, 8), (0, 255, 0)).save(src)
        record = M.save_media(
            "image", str(src), caption="一只绿猫", full_description="完整描述：一只绿色的猫坐在窗台上",
        )
        self.assertTrue(record and record["id"].startswith("m_"))
        ref = A.register_pending(
            A.IMAGE, str(src), "一只绿猫",
            full_description="完整描述：一只绿色的猫坐在窗台上",
            media_id=record["id"],
        )
        self.assertTrue(ref)
        pending = A.get_pending(ref)
        self.assertIn("绿色的猫", pending["full_description"])
        self.assertEqual(pending["media_id"], record["id"])
        saved = A.add_asset(
            A.IMAGE, pending["path"], pending["desc"],
            full_description=pending["full_description"], media_id=pending["media_id"],
        )
        self.assertTrue(saved and saved["added"])
        found = A.find_asset(saved["id"])
        self.assertIn("绿色的猫", found["full_description"])
        self.assertEqual(found["media_id"], record["id"])
        # read_media 用收藏编号也能回读全文
        res = read_media.run({"media_id": saved["id"]})
        self.assertTrue(res["ok"])
        self.assertIn("坐在窗台上", res["detail"])
        # media_store 的编号仍可按原路径读取
        res2 = read_media.run({"media_id": record["id"]})
        self.assertTrue(res2["ok"])

    def test_read_media_asset_linked_to_media_store(self):
        src = self.tmp / "pic2.png"
        Image.new("RGB", (8, 8), (0, 0, 255)).save(src)
        record = M.save_media("sticker", str(src), caption="蓝", full_description="完整：蓝色方块表情包")
        saved = A.add_asset(A.STICKER, str(src), "蓝", media_id=record["id"])
        res = read_media.run({"media_id": saved["id"]})
        self.assertTrue(res["ok"])
        self.assertIn("蓝色方块表情包", res["detail"])


class ActionPromptMediaChannelTest(unittest.TestCase):
    def test_no_channel_hides_send_actions_but_keeps_save(self):
        system_prompt = AL._system_prompt(False, None, allow_media_send=False)
        self.assertNotIn('{"action":"image"', system_prompt)
        self.assertNotIn('{"action":"sticker"', system_prompt)
        self.assertIn("save_sticker", system_prompt)
        with mock.patch.object(AL.ASSETS, "list_pending", return_value=[]):
            user_prompt = AL._user_prompt(
                "念头", False, "", [], "", images=[{"id": "S1234567890", "desc": "猫"}],
                stickers=[{"id": "S2234567890", "desc": "狗"}], apps=[],
                allow_media_send=False,
            )
        self.assertNotIn("S1234567890", user_prompt)
        self.assertNotIn("【我的收藏", user_prompt)

    def test_decide_action_rejects_send_when_channel_missing(self):
        with mock.patch.object(AL, "note_enabled", return_value=False), \
             mock.patch.object(AL, "append_log") as logs, \
             mock.patch.object(AL.ASSETS, "list_pending", return_value=[]), \
             mock.patch.object(AL, "call_api_thinking", return_value='{"action":"sticker","id":"S1"}'), \
             mock.patch("core.llm_interface.fingerprint_prompt"):
            result = AL.decide_action(
                "念头", False, "", [], "",
                apps=[{"id": "desktop", "label": "电脑", "open": False, "actionable": True}],
                allow_media_send=False,
            )
        self.assertEqual(result["action"], "none")
        self.assertTrue(any("忽略发送类动作" in str(c) for c in logs.call_args_list))


class VideoMediaTest(unittest.TestCase):
    def test_video_uses_frames_not_video_url(self):
        tmp = tempfile.mkdtemp(prefix="nhy_video_test_")
        frame = os.path.join(tmp, "frame.jpg")
        with open(frame, "wb") as handle:
            handle.write(b"\xff\xd8\xff\xe0" + b"\x00" * 16)
        video = os.path.join(tmp, "fake.mp4")
        with open(video, "wb") as handle:
            handle.write(b"\x00\x00\x00\x18ftypmp42")

        async def fake_describe(path, prompt=None, max_chars=None, timeout=None, **kwargs):
            return "一帧画面：窗外的树"

        try:
            with mock.patch.object(L, "_extract_video_frames", return_value=([frame], tmp)), \
                 mock.patch.object(L, "describe_image_from_path", side_effect=fake_describe):
                result = asyncio.run(L._describe_media_from_path(video, "video", "描述视频"))
            self.assertIn("窗外的树", result)
            self.assertTrue(L.is_media_failure_text("[video识别失败: 422]"))
            self.assertFalse(L.is_media_failure_text("ordinary text"))
            with mock.patch.object(L, "_extract_video_frames", return_value=([], "")):
                failed = asyncio.run(L._describe_media_from_path(video, "video", "描述视频"))
            self.assertTrue(L.is_media_failure_text(failed))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_sniff_image_ext(self):
        import plugins.qq_napcat.runtime as RT
        tmp = tempfile.mkdtemp(prefix="nhy_sniff_test_")
        try:
            p = os.path.join(tmp, "x.bin")
            with open(p, "wb") as handle:
                handle.write(_png_bytes())
            self.assertEqual(RT._sniff_image_ext(p), "png")
            gif = os.path.join(tmp, "g.bin")
            with open(gif, "wb") as handle:
                handle.write(b"GIF89a" + b"\x00" * 16)
            self.assertEqual(RT._sniff_image_ext(gif), "gif")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class MfacePipelineTest(unittest.TestCase):
    def setUp(self):
        import plugins.qq_napcat.runtime as RT
        self.RT = RT
        self.tmp = Path(tempfile.mkdtemp(prefix="nhy_mface_test_"))
        self.old = (
            A.ASSET_ROOT, A.INDEX_FILE, A.STAGING_DIR, A._pending, A._pending_seq, A._index,
            M.STORE_FILE, M.MEDIA_DIR,
            RT._chat_store, RT._app_open, RT._app_current_group, RT._is_duplicate_message,
        )
        A.ASSET_ROOT = str(self.tmp / "assets")
        A.INDEX_FILE = str(self.tmp / "assets" / "index.json")
        A.STAGING_DIR = str(self.tmp / "staging")
        A._pending = {}
        A._pending_seq = 0
        A._index = None
        M.STORE_FILE = self.tmp / "media_store.json"
        M.MEDIA_DIR = self.tmp / "media"
        RT._app_open = False
        RT._app_current_group = ""
        RT._is_duplicate_message = lambda mid: False

    def tearDown(self):
        RT = self.RT
        (A.ASSET_ROOT, A.INDEX_FILE, A.STAGING_DIR, A._pending, A._pending_seq, A._index,
         M.STORE_FILE, M.MEDIA_DIR, RT._chat_store, RT._app_open, RT._app_current_group,
         RT._is_duplicate_message) = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_mface_is_downloaded_described_saved_and_pending(self):
        import plugins.qq_napcat.runtime as RT

        b64 = "base64://" + base64.b64encode(_png_bytes()).decode("ascii")
        data = {
            "group_id": "1108285603",
            "message_id": "mface-test-1",
            "user_id": "123456789",
            "self_id": "999",
            "sender": {"card": "测试者"},
            "raw_message": "",
            "message": [{
                "type": "mface",
                "data": {"summary": "[动画表情]", "emoji_id": "e1",
                         "emoji_package_id": "p1", "url": b64},
            }],
            "time": time.time(),
        }
        described = []
        memories = []
        concepts = []
        archives = []

        async def fake_full(path, timeout=120.0, sticker=False):
            described.append((sticker, os.path.splitext(path)[1].lower()))
            return "一只橘猫歪头看镜头"

        with mock.patch.object(RT, "is_sleeping", return_value=False), \
             mock.patch.object(RT, "describe_image_full", side_effect=fake_full), \
             mock.patch.object(RT.BIORHYTHM, "note_activity"), \
             mock.patch.object(RT, "_archive_preview"), \
             mock.patch.object(RT, "_archive_enriched", side_effect=lambda *a, **k: archives.append(a)), \
             mock.patch.object(RT, "extract_keywords_jieba", return_value=["橘猫"]), \
             mock.patch("core.cognition.inject_keywords"), \
             mock.patch("core.memory_engine.create_memory", side_effect=lambda *a, **k: memories.append(a) or "mem1"), \
             mock.patch("core.memory_engine.add_link"), \
             mock.patch("core.concept_store.record_concept", side_effect=lambda *a, **k: concepts.append(a)), \
             mock.patch("core.llm_interface.add_to_history"), \
             mock.patch("utils.dialogue_state.set_state"), \
             mock.patch("utils.persistence.save_state"):
            asyncio.run(RT._handle_group_message_impl(data))

        self.assertTrue(described)
        self.assertTrue(described[0][0], "mface 必须按表情包解析")
        self.assertTrue(described[0][1] == ".png", "临时文件应按真实格式转为 .png")
        self.assertTrue(memories and "一只橘猫歪头看镜头" in memories[0][0])
        self.assertTrue(concepts and "一只橘猫歪头看镜头" in concepts[0][0])
        self.assertTrue(A._pending, "mface 应登记暂存")
        item = next(iter(A._pending.values()))
        self.assertEqual(item["kind"], A.STICKER)
        self.assertIn("橘猫", item["full_description"])
        self.assertTrue(item["media_id"].startswith("m_"))
        # media_store 已保存完整描述
        store = M.get(item["media_id"])
        self.assertTrue(store and "橘猫" in store["full_description"])
        self.assertTrue(archives)


if __name__ == "__main__":
    unittest.main()
