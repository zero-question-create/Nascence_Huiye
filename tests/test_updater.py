import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from core import updater


class UpdaterTest(unittest.TestCase):
    def test_version_helpers(self):
        self.assertEqual(updater._version_tuple("v0.9.10"), (0, 9, 10))
        self.assertEqual(
            updater._version_from_text('NHY_VERSION = "0.9.11"\n'),
            "0.9.11",
        )
        self.assertGreater(
            updater._version_tuple("0.9.11"),
            updater._version_tuple("0.9.10"),
        )

    def test_check_for_update_compares_github_version(self):
        with mock.patch.object(
            updater, "_request_text",
            return_value='NHY_VERSION = "9.9.9"\n',
        ):
            result = updater.check_for_update(force=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["has_update"])
        self.assertEqual(result["latest"], "9.9.9")
        updater._CHECK_CACHE["data"] = None

    def test_apply_update_keeps_user_data_and_plugins(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            project = root / "project"
            (project / "core").mkdir(parents=True)
            (project / "config").mkdir()
            (project / "plugins" / "desktop").mkdir(parents=True)
            (project / "data").mkdir()
            (project / "run" / "logs").mkdir(parents=True)
            (project / "web_panel.py").write_text("old panel", encoding="utf-8")
            (project / "core" / "old.py").write_text("old", encoding="utf-8")
            (project / "config" / "constants.py").write_text("old", encoding="utf-8")
            (project / "config" / "api_config.json").write_text(
                '{"user": true}', encoding="utf-8"
            )
            (project / "plugins" / "desktop" / "plugin.py").write_text(
                "user plugin", encoding="utf-8"
            )
            (project / "data" / "keep.txt").write_text("keep", encoding="utf-8")
            (project / "run" / "logs" / "keep.log").write_text(
                "log", encoding="utf-8"
            )

            archive = root / "update.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("Nascence_Huiye-main/web_panel.py", "new panel")
                zf.writestr(
                    "Nascence_Huiye-main/core/version.py",
                    'NHY_VERSION = "9.9.9"\nPLUGIN_API_VERSION = 1\n',
                )
                zf.writestr("Nascence_Huiye-main/core/new.py", "new code")
                zf.writestr(
                    "Nascence_Huiye-main/config/constants.py", "new constants"
                )
                zf.writestr(
                    "Nascence_Huiye-main/config/api_config.json",
                    '{"update": "must not overwrite"}',
                )
                zf.writestr(
                    "Nascence_Huiye-main/plugins/desktop/plugin.py",
                    "update must not overwrite plugin",
                )
                zf.writestr(
                    "Nascence_Huiye-main/data/keep.txt", "update must not overwrite"
                )
                zf.writestr(
                    "Nascence_Huiye-main/run/logs/keep.log", "update must not overwrite"
                )

            with mock.patch.object(
                updater, "check_for_update",
                return_value={
                    "ok": True, "current": "0.9.10", "latest": "9.9.9",
                    "has_update": True,
                },
            ):
                result = updater.apply_update(
                    project_dir=project, zip_source=archive,
                    expected_version="9.9.9",
                )
            self.assertTrue(result["ok"], result)
            self.assertEqual((project / "web_panel.py").read_text(), "new panel")
            self.assertEqual((project / "core" / "new.py").read_text(), "new code")
            self.assertEqual(
                (project / "config" / "constants.py").read_text(),
                "new constants",
            )
            self.assertEqual(
                (project / "config" / "api_config.json").read_text(),
                '{"user": true}',
            )
            self.assertEqual(
                (project / "plugins" / "desktop" / "plugin.py").read_text(),
                "user plugin",
            )
            self.assertEqual((project / "data" / "keep.txt").read_text(), "keep")
            self.assertEqual(
                (project / "run" / "logs" / "keep.log").read_text(), "log"
            )


if __name__ == "__main__":
    unittest.main()
