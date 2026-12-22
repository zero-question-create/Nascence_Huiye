import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import panel_runtime
from plugins import registry
from plugins.qq_napcat.plugin import QQNapCatPlugin
from plugins.skills.panel import SkillsPanel
from plugins.skills.plugin import SkillsPlugin


class FakeAliveThread:
    def is_alive(self):
        return True


class PluginSwitchStateTest(unittest.TestCase):
    def test_napcat_running_uses_real_thread_not_enabled_flag(self):
        plugin = QQNapCatPlugin({"enabled": True})
        with mock.patch.object(panel_runtime.RUNTIME, "qq_thread", None):
            self.assertFalse(plugin.is_running())
            self.assertFalse(plugin.status()["running"])
        with mock.patch.object(panel_runtime.RUNTIME, "qq_thread", FakeAliveThread()):
            self.assertTrue(plugin.is_running())
            self.assertTrue(plugin.status()["running"])

    def test_skills_switch_follows_enabled_state(self):
        plugin = SkillsPlugin({"enabled": False})
        self.assertFalse(plugin.is_running())
        self.assertFalse(plugin.available_for_actions())
        self.assertEqual(plugin.extra_actions(), {})
        provider = SkillsPanel()
        self.assertIsNone(provider.running(plugin))

        plugin.settings["enabled"] = True
        with mock.patch("plugins.skills.plugin.skill_registry.enabled_actions",
                        return_value={"read_media": "读媒体"}):
            self.assertTrue(plugin.is_running())
            self.assertTrue(plugin.available_for_actions())
            self.assertIn("read_media", plugin.extra_actions())

    def test_autostart_restores_enabled_and_autostart_plugin(self):
        runtime = panel_runtime.Runtime()
        started = []
        plugin = mock.Mock()
        plugin.implemented = True
        plugin.is_running.return_value = False

        async def fake_start():
            started.append("demo")

        plugin.start = fake_start
        config = {
            "plugins": {
                "demo": {"enabled": True, "autostart": True},
                "stopped": {"enabled": False, "autostart": False},
            }
        }
        with mock.patch("plugins.registry.load_config", return_value=config), \
             mock.patch("plugins.registry.plugin_ids", return_value=["demo", "stopped"]), \
             mock.patch("plugins.registry.get_plugin", side_effect=lambda pid: plugin if pid == "demo" else None):
            runtime._start_autostart_plugins()
            for _ in range(100):
                if started:
                    break
                time.sleep(0.01)
        self.assertEqual(started, ["demo"])

    def test_update_from_panel_persists_enabled_and_autostart(self):
        old_cache = registry._config_cache
        old_classes = registry._plugin_classes
        old_panel_cache = dict(registry._panel_cache)
        old_manifest_cache = dict(registry._manifest_cache)
        try:
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                config_file = root / "plugins.json"
                config_file.write_text(json.dumps({
                    "active": "qq_napcat",
                    "plugins": {
                        "qq_napcat": {"enabled": False, "autostart": False},
                    },
                }), encoding="utf-8")
                with mock.patch.object(registry, "CONFIG_FILE", config_file), \
                     mock.patch.object(registry, "EXAMPLE_FILE", root / "missing.json"), \
                     mock.patch.object(registry, "_classes", return_value={"qq_napcat": object}), \
                     mock.patch.object(registry, "list_plugins", return_value=[]):
                    registry._config_cache = None
                    registry.update_from_panel({
                        "plugin_id": "qq_napcat",
                        "enabled": True,
                        "autostart": True,
                    })
                    saved = json.loads(config_file.read_text(encoding="utf-8"))
                    self.assertTrue(saved["plugins"]["qq_napcat"]["enabled"])
                    self.assertTrue(saved["plugins"]["qq_napcat"]["autostart"])

                    # 模拟重启后重新读盘
                    registry._config_cache = None
                    loaded = registry.load_config()
                    self.assertTrue(loaded["plugins"]["qq_napcat"]["enabled"])
                    self.assertTrue(loaded["plugins"]["qq_napcat"]["autostart"])

                    registry.update_from_panel({
                        "plugin_id": "qq_napcat",
                        "enabled": False,
                        "autostart": False,
                    })
                    saved = json.loads(config_file.read_text(encoding="utf-8"))
                    self.assertFalse(saved["plugins"]["qq_napcat"]["enabled"])
                    self.assertFalse(saved["plugins"]["qq_napcat"]["autostart"])
        finally:
            registry._config_cache = old_cache
            registry._plugin_classes = old_classes
            registry._panel_cache.clear()
            registry._panel_cache.update(old_panel_cache)
            registry._manifest_cache.clear()
            registry._manifest_cache.update(old_manifest_cache)


if __name__ == "__main__":
    unittest.main()
