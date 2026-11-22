import unittest

from core import cognition as C


class ActionReceiptTest(unittest.TestCase):
    def tearDown(self):
        C.APP_CONTEXT.remember_state("desktop_receipt", "")

    def test_receipt_written_to_app_context(self):
        C.notify_action_receipt({
            "goal_id": "g1",
            "state": "still_trying",
            "task": "打开记事本",
            "step": 10,
            "step_window": 10,
            "elapsed": 12.5,
            "can_stop": True,
            "summary": "还在尝试，可以停止",
        })
        text = C.APP_CONTEXT.state_text("desktop_receipt")
        self.assertIn("电脑回执", text)
        self.assertIn("still_trying", text)
        self.assertIn("打开记事本", text)
        self.assertIn("可停止=是", text)


if __name__ == "__main__":
    unittest.main()
