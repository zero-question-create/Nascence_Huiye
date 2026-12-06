import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import plugin_install, plugin_market


def _write_manifest(directory: Path, plugin_id: str, version: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.json").write_text(
        json.dumps({
            "id": plugin_id,
            "name": plugin_id,
            "version": version,
            "api_version": 1,
            "kind": "tool",
        }, ensure_ascii=False),
        encoding="utf-8",
    )


class PluginInstalledVersionTest(unittest.TestCase):
    def test_installed_version_prefers_manifest_over_stale_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / "desktop"
            _write_manifest(directory, "desktop", "1.4.0")
            with mock.patch.object(
                plugin_install, "installed_plugin_dir", return_value=directory
            ), mock.patch.object(
                plugin_install, "load_lock",
                return_value={"plugins": {"desktop": {"version": "1.0.0"}}},
            ):
                self.assertEqual(plugin_install.installed_version("desktop"), "1.4.0")

    def test_installed_summary_uses_manifest_version(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            plugin_dir = root / "plugins" / "desktop"
            _write_manifest(plugin_dir, "desktop", "1.4.0")
            with mock.patch.object(plugin_market, "PROJECT_DIR", root), \
                 mock.patch.object(
                     plugin_market, "installed_plugin_dir",
                     side_effect=lambda pid: root / "plugins" / pid,
                 ), mock.patch.object(
                     plugin_market, "load_lock",
                     return_value={"plugins": {"desktop": {
                         "version": "1.0.0", "source": "local-bootstrap",
                     }}},
                 ):
                summary = plugin_market.installed_summary()
        self.assertEqual(summary["desktop"]["version"], "1.4.0")
        self.assertTrue(summary["desktop"]["installed"])


if __name__ == "__main__":
    unittest.main()
