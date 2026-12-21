import unittest
from unittest import mock

from plugins.qq_napcat import runtime


class MentionContextTest(unittest.TestCase):
    def test_at_mention_adds_extra_context_line(self):
        with mock.patch.object(runtime, "_app_remember") as remember:
            runtime._remember_mention_context(True, real_ts=123.0)
        remember.assert_called_once_with("qq群有人提到了我", real_ts=123.0)

    def test_non_mention_adds_nothing(self):
        with mock.patch.object(runtime, "_app_remember") as remember:
            runtime._remember_mention_context(False, real_ts=123.0)
        remember.assert_not_called()


if __name__ == "__main__":
    unittest.main()
