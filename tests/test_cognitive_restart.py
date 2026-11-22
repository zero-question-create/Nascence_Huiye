import asyncio
import threading
import time
import unittest

import core.cognition as cog
import panel_runtime


async def _quick_loop():
    while True:
        await asyncio.sleep(0.05)


class CognitiveRestartTest(unittest.TestCase):
    def setUp(self):
        self._real_loop = cog.cognitive_loop
        cog.cognitive_loop = _quick_loop
        self.rt = panel_runtime.Runtime()
        self.rt.initialized = True

    def tearDown(self):
        try:
            self.rt.stop_cognitive()
        finally:
            cog.cognitive_loop = self._real_loop
            cog._graceful_stop = False
            cog._cognitive_running = False

    def _wait_for(self, predicate, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False

    def test_start_stop_start(self):
        self.assertEqual(self.rt.start_cognitive(), "started")
        self.assertTrue(self._wait_for(
            lambda: self.rt.cognitive_thread and self.rt.cognitive_thread.is_alive()
        ))
        self.assertTrue(self._wait_for(lambda: self.rt.cognitive_task is not None))

        self.assertEqual(self.rt.stop_cognitive(), "stopped")
        self.assertFalse(self.rt.cognitive_thread and self.rt.cognitive_thread.is_alive())

        self.assertEqual(self.rt.start_cognitive(), "started")
        self.assertTrue(self._wait_for(
            lambda: self.rt.cognitive_thread and self.rt.cognitive_thread.is_alive()
        ))

    def test_stop_right_after_start(self):
        """启动窗口内立即停止：此时 task 可能还没建好，停止请求不能丢。"""
        self.assertEqual(self.rt.start_cognitive(), "started")
        self.assertEqual(self.rt.stop_cognitive(), "stopped")
        self.assertFalse(self.rt.cognitive_thread and self.rt.cognitive_thread.is_alive())

    def test_start_while_stopping_is_queued(self):
        # 模拟 join 超时的旧线程：还活着，但已经收到停止信号。
        old = threading.Thread(target=lambda: time.sleep(0.6), daemon=True)
        old.start()
        self.rt.cognitive_thread = old
        self.rt._cognitive_stopping.set()

        self.assertEqual(self.rt.start_cognitive(), "restart_pending")
        self.assertTrue(self._wait_for(
            lambda: self.rt.cognitive_thread
            and self.rt.cognitive_thread is not old
            and self.rt.cognitive_thread.is_alive(),
            timeout=3.0,
        ))

    def test_stop_cancels_pending_restart(self):
        old = threading.Thread(target=lambda: time.sleep(0.6), daemon=True)
        old.start()
        self.rt.cognitive_thread = old
        self.rt._cognitive_stopping.set()
        self.assertEqual(self.rt.start_cognitive(), "restart_pending")

        self.assertIn(self.rt.stop_cognitive(), ("stopped", "stopping"))
        old.join(2.0)
        time.sleep(0.8)
        self.assertFalse(self.rt.cognitive_thread and self.rt.cognitive_thread.is_alive())


if __name__ == "__main__":
    unittest.main()
