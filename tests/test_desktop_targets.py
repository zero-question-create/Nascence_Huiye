import unittest
from types import SimpleNamespace
from unittest import mock

from plugins.desktop import desktop_operator, targets


class DesktopTargetTest(unittest.TestCase):
    def test_normalize_strips_task_wrappers(self):
        self.assertEqual(targets.normalize_name("打开游戏《魔女审判》"), "魔女审判")
        self.assertEqual(targets.normalize_name("双击桌面上的“魔女审判”图标"), "魔女审判")
        self.assertEqual(targets.normalize_name("打开魔法少女的魔女审判"), "魔法少女的魔女审判")

    def test_resolve_uses_fuzzy_alias(self):
        fake = [targets.Target(
            kind="desktop", name="魔法少女的魔女审判",
            path=r"C:\fake\魔法少女的魔女审判.url",
            url="steam://rungameid/3101040", appid=3101040,
        )]
        with mock.patch.object(targets, "read_targets", return_value=fake):
            result = targets.resolve_target("打开游戏《魔女审判》", include_windows=False)
        self.assertTrue(result["ok"])
        self.assertEqual(result["target"].name, "魔法少女的魔女审判")
        self.assertEqual(result["target"].appid, 3101040)

    def test_resolve_dedupes_same_appid(self):
        fake = [
            targets.Target(kind="desktop", name="KARDS - 二战卡牌游戏",
                           appid=544810, path=r"C:\fake\kards.url"),
            targets.Target(kind="steam", name="KARDS - The WWII Card Game",
                           appid=544810),
        ]
        with mock.patch.object(targets, "read_targets", return_value=fake):
            result = targets.resolve_target("KARDS", include_windows=False)
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["candidates"]), 1)

    def test_resolve_marks_ambiguous_targets(self):
        fake = [
            targets.Target(kind="desktop", name="Alpha Game", path="a.lnk"),
            targets.Target(kind="desktop", name="Beta Game", path="b.lnk"),
        ]
        with mock.patch.object(targets, "read_targets", return_value=fake):
            result = targets.resolve_target("Game", include_windows=False)
        self.assertFalse(result["ok"])
        self.assertTrue(result["ambiguous"])
        self.assertGreaterEqual(len(result["candidates"]), 2)

    def test_launch_existing_window_focuses(self):
        target = targets.Target(kind="window", name="Steam", hwnd=7)
        with mock.patch.object(targets, "_focus") as focus:
            result = targets.launch_target(target)
        self.assertTrue(result["ok"])
        self.assertEqual(result["hwnd"], 7)
        focus.assert_called_once_with(7)

    def test_launcher_window_is_not_reported_as_success(self):
        target = targets.Target(
            kind="desktop", name="魔法少女的魔女审判",
            path=r"C:\fake\魔法少女的魔女审判.url",
            appid=3101040,
        )
        runtime = targets._runtime()
        with mock.patch.object(targets.uia, "list_windows", return_value=[]), \
             mock.patch.object(runtime, "_launch_desktop_shortcut",
                               return_value={"ok": True}), \
             mock.patch.object(targets, "_wait_target_window",
                               return_value={
                                   "hwnd": 5, "title": "启动中...", "launcher": True,
                               }):
            result = targets.launch_target(target)
        self.assertFalse(result.get("ok"))
        self.assertTrue(result.get("pending"))
        self.assertIn("启动中", result.get("summary") or "")

    def test_operator_launch_resolves_before_literal_launch(self):
        plugin = SimpleNamespace(worker_state=lambda: {})
        target = targets.Target(
            kind="desktop", name="魔法少女的魔女审判",
            path=r"C:\fake\魔法少女的魔女审判.url",
            appid=3101040,
        )
        with mock.patch.object(
            targets, "resolve_target",
            return_value={"ok": True, "target": target, "candidates": [],
                          "ambiguous": False},
        ), mock.patch.object(
            targets, "launch_target",
            return_value={"ok": True, "hwnd": 88},
        ):
            result = desktop_operator._execute(
                plugin, None,
                {"action": "launch", "name": "打开游戏《魔女审判》"},
            )
        self.assertTrue(result.get("ok"))
        self.assertEqual(result.get("hwnd"), 88)
        self.assertEqual(result.get("matched", {}).get("name"), "魔法少女的魔女审判")


if __name__ == "__main__":
    unittest.main()
