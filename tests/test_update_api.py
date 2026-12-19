import asyncio
import threading
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

import web_panel


class UpdateApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = web_panel._build_app()
        self.app["embedded"] = False
        self.app["restart_event"] = False
        self.app["update_restart_event"] = False
        self.app["stop_event"] = threading.Event()
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_update_check_route(self):
        fake = {
            "ok": True, "current": "0.9.10", "latest": "0.9.11",
            "has_update": True, "can_update": True, "mode": "local",
            "detail": "发现新版本 v0.9.11（当前 v0.9.10）",
        }
        with mock.patch("core.updater.check_for_update", return_value=fake):
            response = await self.client.get("/api/update/check?force=1")
            data = await response.json()
        self.assertEqual(response.status, 200)
        self.assertTrue(data["has_update"])
        self.assertEqual(data["latest"], "0.9.11")

    async def test_update_apply_sets_restart_flags(self):
        fake = {"ok": True, "from": "0.9.10", "to": "0.9.11",
                "detail": "已更新 1 个代码文件", "mode": "local"}
        with mock.patch("core.updater.apply_update", return_value=fake):
            response = await self.client.post("/api/update/apply", json={})
            data = await response.json()
        self.assertEqual(response.status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(self.app["restart_event"])
        self.assertTrue(self.app["update_restart_event"])

    async def test_index_has_update_panel(self):
        response = await self.client.get("/")
        html = await response.text()
        self.assertIn("一键更新并重启", html)
        self.assertIn("/api/update/check", html)


if __name__ == "__main__":
    unittest.main()
