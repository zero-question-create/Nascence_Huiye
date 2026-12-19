import os
import threading
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from config import api_config
import web_panel
import web_page

TOKEN = "test-panel-token-123"
REMOTE = {"X-Forwarded-For": "203.0.113.9"}


class PanelAuthTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.patch = mock.patch.dict(api_config.config, {"panel_token": TOKEN})
        self.patch.start()
        web_panel._PANEL_SESSIONS.clear()
        self.app = web_panel._build_app()
        self.app["embedded"] = False
        self.app["restart_event"] = threading.Event()
        self.app["update_restart_event"] = False
        self.app["stop_event"] = threading.Event()
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        web_panel._PANEL_SESSIONS.clear()
        self.patch.stop()

    def _has_session_cookie(self):
        return any(c.key == "nhy_session" for c in self.client.session.cookie_jar)

    async def test_remote_gets_login_page_and_401_api(self):
        response = await self.client.get("/", headers={"Forwarded": "for=203.0.113.10"})
        html = await response.text()
        self.assertEqual(response.status, 200)
        self.assertIn('id="loginToken"', html)
        self.assertIn("管理员登录", html)
        self.assertNotIn("一键更新并重启", html)

        api = await self.client.get("/api/stats", headers=REMOTE)
        data = await api.json()
        self.assertEqual(api.status, 401)
        self.assertTrue(data["auth_required"])

    async def test_login_session_allows_panel_and_guard_then_logout(self):
        wrong = await self.client.post(
            "/api/auth/login", json={"token": "wrong"}, headers=REMOTE
        )
        self.assertEqual(wrong.status, 401)
        self.assertFalse(self._has_session_cookie())

        login = await self.client.post(
            "/api/auth/login", json={"token": TOKEN}, headers=REMOTE
        )
        self.assertEqual(login.status, 200)
        self.assertTrue(self._has_session_cookie())

        page = await self.client.get("/", headers=REMOTE)
        html = await page.text()
        self.assertEqual(page.status, 200)
        self.assertIn("一键更新并重启", html)
        self.assertNotIn('id="loginToken"', html)

        fake = {"ok": True, "from": "0.9.12", "to": "0.9.13",
                "detail": "已更新 1 个代码文件", "mode": "local"}
        with mock.patch("core.updater.apply_update", return_value=fake):
            applied = await self.client.post(
                "/api/update/apply", json={}, headers=REMOTE
            )
        self.assertEqual(applied.status, 200)
        self.assertTrue(self.app["restart_event"])

        logout = await self.client.post("/api/auth/logout", headers=REMOTE)
        self.assertEqual(logout.status, 200)
        self.assertFalse(self._has_session_cookie())
        after = await self.client.get("/api/stats", headers=REMOTE)
        self.assertEqual(after.status, 401)

    async def test_loopback_also_requires_login_when_token_set(self):
        page = await self.client.get("/")
        html = await page.text()
        self.assertEqual(page.status, 200)
        self.assertIn('id="loginToken"', html)
        self.assertNotIn("一键更新并重启", html)

        stats = await self.client.get("/api/stats")
        data = await stats.json()
        self.assertEqual(stats.status, 401)
        self.assertTrue(data["auth_required"])

        health = await self.client.get("/healthz")
        self.assertEqual(health.status, 200)
        self.assertTrue((await health.json())["ok"])

        status = await self.client.get("/api/auth/status")
        info = await status.json()
        self.assertTrue(info["configured"])
        self.assertTrue(info["requires_login"])
        self.assertFalse(info["authenticated"])
        self.assertFalse(info["local_bypass"])

        login = await self.client.post("/api/auth/login", json={"token": TOKEN})
        self.assertEqual(login.status, 200)
        page = await self.client.get("/")
        html = await page.text()
        self.assertEqual(page.status, 200)
        self.assertIn("一键更新并重启", html)

    async def test_loopback_without_session_cannot_admin(self):
        denied = await self.client.post("/api/update/apply", json={})
        self.assertEqual(denied.status, 401)

        login = await self.client.post("/api/auth/login", json={"token": TOKEN})
        self.assertEqual(login.status, 200)
        fake = {"ok": True, "from": "0.9.13", "to": "0.9.14",
                "detail": "已更新 1 个代码文件", "mode": "local"}
        with mock.patch("core.updater.apply_update", return_value=fake):
            applied = await self.client.post("/api/update/apply", json={})
        self.assertEqual(applied.status, 200)

    async def test_remote_without_configured_token_cannot_admin(self):
        with mock.patch.dict(api_config.config, {"panel_token": ""}):
            page = await self.client.get("/", headers=REMOTE)
            html = await page.text()
            self.assertEqual(page.status, 200)
            self.assertIn("一键更新并重启", html)

            denied = await self.client.post(
                "/api/update/apply", json={}, headers=REMOTE
            )
            data = await denied.json()
            self.assertEqual(denied.status, 403)
            self.assertIn("panel_token", data["error"])

    async def test_config_api_hides_panel_token(self):
        with mock.patch(
            "web_panel.panel.load_panel_config",
            return_value={"panel_token": TOKEN, "primary_api_key": "secret-key",
                          "panel_port": 32123},
        ):
            response = await self.client.get(
                "/api/config", headers={"X-NHY-Token": TOKEN}
            )
            data = await response.json()
        self.assertEqual(response.status, 200)
        self.assertNotIn("panel_token", data)
        self.assertTrue(data["_has_panel_token"])
        self.assertNotIn("primary_api_key", data)

    async def test_public_host_on_loopback_proxy_requires_login(self):
        response = await self.client.get(
            "/", headers={"Host": "huiye-qq.h666h.com"}
        )
        html = await response.text()
        self.assertEqual(response.status, 200)
        self.assertIn('id="loginToken"', html)
        api = await self.client.get(
            "/api/stats", headers={"Host": "huiye-qq.h666h.com"}
        )
        self.assertEqual(api.status, 401)

    async def test_env_token_loader(self):
        with mock.patch.dict(os.environ, {"NHY_PANEL_TOKEN": " env-secret "}):
            with mock.patch.object(api_config.os.path, "exists", return_value=False):
                cfg = api_config.load_config()
        self.assertEqual(cfg["panel_token"], "env-secret")

    async def test_restart_poll_accepts_401_and_login_page_has_logout_hook(self):
        self.assertIn("r.ok || r.status === 401", web_page.PAGE_HTML)
        self.assertIn("initAuthUi()", web_page.PAGE_HTML)
        self.assertIn("NHY_PANEL_TOKEN", web_page.LOGIN_HTML)
        self.assertIn("面板返回了非 JSON 响应", web_page.PAGE_HTML)


if __name__ == "__main__":
    unittest.main()
