import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from core import plugin_config, plugin_install


def _make_plugin_zip(path: Path, version: str, template: dict,
                     templates: dict = None) -> None:
    templates = templates if templates is not None else {
        "demo_config.json": "defaults/demo_config.json"
    }
    manifest = {
        "id": "demo_plugin",
        "name": "Demo",
        "version": version,
        "api_version": 1,
        "min_host_version": "0.9.0",
        "kind": "tool",
        "entry": "plugin.py:PLUGIN",
        "config_templates": templates,
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("demo/plugin.json", json.dumps(manifest))
        archive.writestr("demo/plugin.py", "PLUGIN = object()\n")
        archive.writestr(
            "demo/defaults/demo_config.json",
            json.dumps(template),
        )


class PluginConfigLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        self.plugin_root = self.root / "plugins"
        self.plugin_root.mkdir()
        self.staging = self.root / "data" / "staging"
        self.patches = [
            mock.patch.object(plugin_install, "PROJECT_DIR", self.root),
            mock.patch.object(plugin_install, "PLUGIN_ROOT", self.plugin_root),
            mock.patch.object(plugin_install, "CONFIG_DIR", self.config_dir),
            mock.patch.object(
                plugin_install, "LOCK_FILE", self.config_dir / "plugins.lock.json"
            ),
            mock.patch.object(plugin_install, "STAGING_ROOT", self.staging),
            mock.patch.object(
                plugin_install, "_smoke_import", return_value=(True, "")
            ),
            mock.patch.object(plugin_config, "CONFIG_DIR", self.config_dir),
            mock.patch.object(
                plugin_config,
                "PLUGINS_CONFIG_FILE",
                self.config_dir / "plugins.json",
            ),
        ]
        for item in self.patches:
            item.start()
        self.plugins_file = self.config_dir / "plugins.json"
        self.plugins_file.write_text(
            json.dumps({"active": "demo_plugin", "plugins": {
                "existing": {"enabled": True}
            }}),
            encoding="utf-8",
        )

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def _install(self, version: str, template: dict, templates: dict = None) -> dict:
        zip_path = self.root / f"plugin_{version}.zip"
        _make_plugin_zip(zip_path, version, template, templates)
        return plugin_install.install_from_zip(zip_path, expected_id="demo_plugin")

    def test_install_update_uninstall_manage_config_and_entry(self):
        result = self._install("1.0.0", {"mode": "default"})
        self.assertTrue(result["ok"], result)
        config_file = self.config_dir / "demo_config.json"
        self.assertEqual(
            json.loads(config_file.read_text(encoding="utf-8")),
            {"mode": "default"},
        )
        cfg = json.loads(self.plugins_file.read_text(encoding="utf-8"))
        self.assertIn("demo_plugin", cfg["plugins"])
        self.assertFalse(cfg["plugins"]["demo_plugin"]["enabled"])
        self.assertTrue(cfg["plugins"]["existing"]["enabled"])

        # 用户修改配置并启用插件
        config_file.write_text(
            json.dumps({"mode": "user", "secret": "keep"}), encoding="utf-8"
        )
        cfg["plugins"]["demo_plugin"]["enabled"] = True
        self.plugins_file.write_text(json.dumps(cfg), encoding="utf-8")

        # 更新：模板变化但不得覆盖用户配置，用户设置保留
        updated = self._install("1.0.1", {"mode": "template-v2"})
        self.assertTrue(updated["ok"], updated)
        self.assertEqual(
            json.loads(config_file.read_text(encoding="utf-8")),
            {"mode": "user", "secret": "keep"},
        )
        cfg = json.loads(self.plugins_file.read_text(encoding="utf-8"))
        self.assertTrue(cfg["plugins"]["demo_plugin"]["enabled"])

        # 卸载：配置移入卸载备份并移除活跃文件与 plugins.json 条目
        removed = plugin_install.uninstall_plugin("demo_plugin")
        self.assertTrue(removed["ok"], removed)
        self.assertIn("demo_config.json", removed["config_files"])
        self.assertFalse(config_file.exists())
        cfg = json.loads(self.plugins_file.read_text(encoding="utf-8"))
        self.assertNotIn("demo_plugin", cfg["plugins"])
        self.assertTrue(cfg["plugins"]["existing"]["enabled"])
        self.assertNotEqual(cfg["active"], "demo_plugin")
        backups = list(self.staging.glob("removed/*/_config/demo_config.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(
            json.loads(backups[0].read_text(encoding="utf-8")),
            {"mode": "user", "secret": "keep"},
        )

    def test_unsafe_template_destination_is_ignored(self):
        result = self._install(
            "1.0.0",
            {"bad": True},
            templates={"../outside.json": "defaults/demo_config.json"},
        )
        self.assertTrue(result["ok"], result)
        self.assertFalse((self.root / "outside.json").exists())
        self.assertFalse((self.config_dir.parent / "outside.json").exists())


if __name__ == "__main__":
    unittest.main()
