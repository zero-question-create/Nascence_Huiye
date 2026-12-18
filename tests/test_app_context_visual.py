import unittest

from core.apps import AppContext


class AppContextVisualTest(unittest.TestCase):
    def test_visual_reading_reaches_snapshot_not_action_line(self):
        context = AppContext(max_lines=20)
        context.remember_visual(
            "manosaba", "昨天是春假的最后一天。", "紫发少女站在石墙边。",
        )
        texts = context.texts()
        self.assertTrue(any("画面文字" in text for text in texts))
        self.assertTrue(any("昨天是春假的最后一天" in text for text in texts))
        self.assertEqual(context.latest_line(), "")
        self.assertTrue(context.has_context())

    def test_visual_reading_dedupes_and_clears(self):
        context = AppContext(max_lines=20)
        context.remember_visual("manosaba", "同一句台词", "同一画面")
        context.remember_visual("manosaba", "同一句台词", "同一画面")
        self.assertEqual(len(context.texts()), 1)
        context.clear()
        self.assertFalse(context.has_context())


if __name__ == "__main__":
    unittest.main()
