import asyncio
import threading
import unittest

import web_panel
import web_page


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send_json(self, payload):
        await asyncio.sleep(0)
        self.sent.append(payload)


class EventHubTest(unittest.IsolatedAsyncioTestCase):
    async def test_message_history_replays_to_new_subscriber_with_ids(self):
        hub = web_panel.EventHub(connect_bus=False)
        hub.bind_loop(asyncio.get_running_loop())

        # 没有连接时收到的消息也必须进入最近消息缓存
        hub._publish({"type": "message", "sender": "甲", "content": "第一条", "source": "QQ"})
        hub._publish({"type": "message", "sender": "乙", "content": "第二条", "source": "WeChat"})

        ws1 = FakeWS()
        queue1 = hub.subscribe(ws1)
        writer1 = asyncio.create_task(hub.writer(ws1, queue1))
        for _ in range(50):
            if len(ws1.sent) >= 2:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(
            [m["content"] for m in ws1.sent], ["第一条", "第二条"]
        )
        self.assertEqual([m["id"].rsplit("-", 1)[1] for m in ws1.sent], ["1", "2"])
        self.assertNotEqual(ws1.sent[0]["id"], ws1.sent[1]["id"])
        writer1.cancel()
        try:
            await writer1
        except asyncio.CancelledError:
            pass

        # 新的连接（刷新/重连）同样拿到完整最近消息，并继续收到实时消息
        ws2 = FakeWS()
        queue2 = hub.subscribe(ws2)
        writer2 = asyncio.create_task(hub.writer(ws2, queue2))
        for _ in range(50):
            if len(ws2.sent) >= 2:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(
            [m["content"] for m in ws2.sent], ["第一条", "第二条"]
        )
        hub._publish({"type": "message", "sender": "甲", "content": "第三条", "source": "QQ"})
        for _ in range(50):
            if len(ws2.sent) >= 3:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(ws2.sent[-1]["content"], "第三条")
        self.assertEqual(ws2.sent[-1]["id"].rsplit("-", 1)[1], "3")
        writer2.cancel()
        try:
            await writer2
        except asyncio.CancelledError:
            pass

    async def test_messages_from_threads_keep_order_in_single_queue(self):
        hub = web_panel.EventHub(connect_bus=False)
        hub.bind_loop(asyncio.get_running_loop())
        ws = FakeWS()
        queue = hub.subscribe(ws)
        writer = asyncio.create_task(hub.writer(ws, queue))

        def publish_batch():
            for index in range(30):
                hub._publish({
                    "type": "message", "sender": "p",
                    "content": f"m{index}", "source": "QQ",
                })

        thread = threading.Thread(target=publish_batch)
        thread.start()
        while thread.is_alive():
            await asyncio.sleep(0.005)
        for _ in range(100):
            if len(ws.sent) >= 30:
                break
            await asyncio.sleep(0.01)
        self.assertEqual([m["content"] for m in ws.sent], [f"m{i}" for i in range(30)])
        self.assertTrue(all(m["id"].rsplit("-", 1)[1] == str(i + 1) for i, m in enumerate(ws.sent)))
        writer.cancel()
        try:
            await writer
        except asyncio.CancelledError:
            pass

    async def test_queue_overflow_drops_oldest_but_keeps_latest(self):
        hub = web_panel.EventHub(connect_bus=False)
        hub.bind_loop(asyncio.get_running_loop())
        ws = FakeWS()
        queue = hub.subscribe(ws)
        for index in range(web_panel._MAX_EVENT_QUEUE + 5):
            hub._enqueue_nowait(queue, {"type": "message", "id": index, "content": f"m{index}"})
        writer = asyncio.create_task(hub.writer(ws, queue))
        for _ in range(2000):
            if len(ws.sent) >= web_panel._MAX_EVENT_QUEUE:
                break
            await asyncio.sleep(0)
        self.assertEqual(len(ws.sent), web_panel._MAX_EVENT_QUEUE)
        self.assertEqual(ws.sent[-1]["content"], f"m{web_panel._MAX_EVENT_QUEUE + 4}")
        self.assertIn("markFeedSeen", web_page.PAGE_HTML)
        writer.cancel()
        try:
            await writer
        except asyncio.CancelledError:
            pass


if __name__ == "__main__":
    unittest.main()
