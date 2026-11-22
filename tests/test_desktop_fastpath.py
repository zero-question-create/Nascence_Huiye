import unittest
from unittest import mock

from plugins.desktop import desktop_runtime


class FakeBackend:
    def __init__(self):
        self.launched = []
        self.closed = []
        self.clicked = []

    def launch_app(self, name, args=None):
        self.launched.append(name)
        return {"ok": True, "pid": 123}

    def close_window(self, hwnd):
        self.closed.append(hwnd)
        return {"ok": True, "hwnd": hwnd}

    def click(self, ref):
        self.clicked.append(ref)
        return {"ok": True, "ref": ref, "via": "invoke"}


class FakePlugin:
    def __init__(self, existing=0):
        self.existing = existing

    def _find_app_window(self, name, prefer=""):
        return self.existing


class DesktopFastPathTest(unittest.TestCase):
    def test_open_app_launches_and_finds_window(self):
        backend = FakeBackend()
        with mock.patch.object(desktop_runtime.uia, "list_windows", return_value=[]), \
             mock.patch.object(desktop_runtime.uia, "backend", return_value=backend), \
             mock.patch("plugins.desktop.desktop_operator._find_new_window",
                        return_value=42):
            result = desktop_runtime.try_fast_task(FakePlugin(), "打开测试程序")
        self.assertTrue(result.get("ok"))
        self.assertEqual(result.get("hwnd"), 42)
        self.assertEqual(backend.launched, ["测试程序"])

    def test_open_desktop_icon_uses_cached_list(self):
        backend = FakeBackend()
        with mock.patch.object(
            desktop_runtime.uia, "desktop_icons",
            return_value=[{"ref": "icon_ref", "name": "QQ"}],
        ), mock.patch.object(
            desktop_runtime.uia, "list_windows", return_value=[]
        ), mock.patch.object(
            desktop_runtime.uia, "backend", return_value=backend
        ), mock.patch("plugins.desktop.desktop_operator._find_new_window",
                      return_value=7):
            result = desktop_runtime.try_fast_task(FakePlugin(), "打开桌面上的QQ")
        self.assertTrue(result.get("ok"))
        self.assertEqual(result.get("hwnd"), 7)
        self.assertEqual(backend.clicked, ["icon_ref"])

    def test_close_app(self):
        backend = FakeBackend()
        with mock.patch.object(desktop_runtime.uia, "list_windows", return_value=[]), \
             mock.patch.object(desktop_runtime.uia, "backend", return_value=backend), \
             mock.patch.object(desktop_runtime.uia, "window_exists", return_value=False):
            result = desktop_runtime.try_fast_task(FakePlugin(existing=42), "关闭测试程序")
        self.assertTrue(result.get("ok"))
        self.assertEqual(backend.closed, [42])

    def test_complex_task_does_not_fast_path(self):
        result = desktop_runtime.try_fast_task(
            FakePlugin(), "打开测试程序并输入一段文字",
        )
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
