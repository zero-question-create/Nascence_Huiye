import unittest

from plugins.desktop.panel import DesktopPanelProvider


class FakePlugin:
    def __init__(self, running=True):
        self.running = running

    def is_running(self):
        return self.running


class DesktopPanelPagesTest(unittest.TestCase):
    def test_page_only_when_running(self):
        provider = DesktopPanelProvider()
        self.assertTrue(provider.pages(FakePlugin(True)))
        self.assertEqual(provider.pages(FakePlugin(False)), [])

    def test_page_schema_and_data(self):
        provider = DesktopPanelProvider()
        page = provider.pages(FakePlugin(True))[0]
        self.assertEqual(page["id"], "desktop_tasks")
        self.assertEqual(page["kind"], "cards")
        data = provider.page_data(FakePlugin(True), "desktop_tasks", {})
        self.assertTrue(data["ok"])
        self.assertIn("tasks", data["data"])
        self.assertFalse(provider.page_data(FakePlugin(False), "desktop_tasks", {})["ok"])


if __name__ == "__main__":
    unittest.main()
