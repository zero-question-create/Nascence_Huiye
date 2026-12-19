import io
import json
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from core import plugin_market
from core.github_net import FetchError

REPO = {
    "full_name": "zero-question-create/nhy-plugin-demo",
    "name": "nhy-plugin-demo",
    "default_branch": "master",
    "html_url": "https://github.com/zero-question-create/nhy-plugin-demo",
    "stargazers_count": 3,
}
MANIFEST = {
    "id": "demo",
    "name": "Demo",
    "version": "1.0.0",
    "api_version": 1,
    "kind": "tool",
    "description": "demo plugin",
    "author": "tester",
}


def _release_payload():
    return {
        "tag_name": "v1.0.0",
        "published_at": "2026-12-20T00:00:00Z",
        "assets": [
            {
                "name": "nhy-plugin-demo.zip",
                "browser_download_url": "https://github.com/zero-question-create/nhy-plugin-demo/releases/download/v1.0.0/nhy-plugin-demo.zip",
                "digest": "sha256:" + "a" * 64,
            },
            {
                "name": "SHA256SUMS",
                "browser_download_url": "https://github.com/zero-question-create/nhy-plugin-demo/releases/download/v1.0.0/SHA256SUMS",
            },
        ],
    }


class PluginMarketVerifyTest(unittest.TestCase):
    def tearDown(self):
        with plugin_market._CORE_RATE_LOCK:
            plugin_market._CORE_BLOCKED_UNTIL = 0.0

    def test_release_uses_api_digest_without_downloading_sums(self):
        with mock.patch.object(
            plugin_market, "_request_json", return_value=_release_payload()
        ) as request_json, mock.patch.object(
            plugin_market, "_request_text"
        ) as request_text:
            info = plugin_market._release_info(REPO, manifest_version="1.0.0")
        request_json.assert_called_once()
        request_text.assert_not_called()
        self.assertEqual(info["sha256"], "a" * 64)
        self.assertTrue(info["checked_at"] > 0)
        self.assertIn("/releases/download/v1.0.0/", info["download_url"])

    def test_fresh_cached_release_skips_api(self):
        previous = {
            "full_name": REPO["full_name"],
            "version": "1.0.0",
            "download_url": "https://github.com/x/y.zip",
            "asset_name": "y.zip",
            "sha256": "b" * 64,
            "release_tag": "v1.0.0",
            "release_checked_at": time.time(),
        }
        with mock.patch.object(plugin_market, "_request_json") as request_json:
            info = plugin_market._release_info(
                REPO, previous=previous, manifest_version="1.0.0"
            )
        request_json.assert_not_called()
        self.assertEqual(info["sha256"], "b" * 64)

    def test_release_error_preserves_previous_verified_info(self):
        previous = {
            "full_name": REPO["full_name"],
            "version": "1.0.0",
            "download_url": "https://github.com/x/y.zip",
            "asset_name": "y.zip",
            "sha256": "c" * 64,
            "release_tag": "v1.0.0",
            "release_checked_at": time.time() - plugin_market.RELEASE_CACHE_TTL - 10,
        }
        with mock.patch.object(
            plugin_market, "_request_json",
            side_effect=plugin_market.MarketError("GitHub API 限流"),
        ):
            info = plugin_market._release_info(
                REPO, previous=previous, manifest_version="1.0.0"
            )
        self.assertEqual(info["sha256"], "c" * 64)
        self.assertIn("限流", info["error"])

    def test_search_keeps_verified_entry_when_release_lookup_fails(self):
        previous = {
            "id": "demo",
            "full_name": REPO["full_name"],
            "version": "1.0.0",
            "download_url": "https://github.com/x/y.zip",
            "asset_name": "y.zip",
            "sha256": "d" * 64,
            "release_tag": "v1.0.0",
            "release_checked_at": time.time() - plugin_market.RELEASE_CACHE_TTL - 10,
        }
        search_payload = {"items": [REPO]}

        def fake_json(url, timeout=20.0):
            if "/search/repositories" in url:
                return search_payload
            raise plugin_market.MarketError("GitHub API 限流")

        with mock.patch.object(plugin_market, "_request_json", side_effect=fake_json), \
             mock.patch.object(
                 plugin_market, "_request_text",
                 return_value=json.dumps(MANIFEST, ensure_ascii=False),
             ):
            plugins = plugin_market.search_github(previous=[previous])
        self.assertEqual(len(plugins), 1)
        self.assertTrue(plugins[0]["verified"])
        self.assertEqual(plugins[0]["sha256"], "d" * 64)
        self.assertIn("限流", plugins[0]["release_error"])

    def test_raw_mirror_first_and_api_only_as_fallback(self):
        url = "https://raw.githubusercontent.com/a/b/master/plugin.json"
        with mock.patch.object(
            plugin_market, "fetch_first", return_value=("ok", "gh-proxy")
        ) as fetch:
            text = plugin_market._request_text(url)
        self.assertEqual(text, "ok")
        sources = fetch.call_args[0][0]
        self.assertTrue(all("api.github.com" not in src for src, _ in sources))
        self.assertEqual(fetch.call_count, 1)

        calls = []

        def fake_fetch(sources, **kwargs):
            calls.append(sources)
            if len(calls) == 1:
                raise FetchError("mirrors failed")
            return "api-ok", sources[0][0]

        with mock.patch.object(plugin_market, "fetch_first", side_effect=fake_fetch):
            text = plugin_market._request_text(url)
        self.assertEqual(text, "api-ok")
        self.assertEqual(len(calls), 2)
        self.assertIn("api.github.com", calls[1][0][0])

    def test_core_rate_limit_triggers_cooldown(self):
        headers = {
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(int(time.time()) + 300),
        }
        body = io.BytesIO(b'{"message":"API rate limit exceeded"}')
        error = urllib.error.HTTPError(
            "https://api.github.com/repos/a/b/releases/latest",
            403, "Forbidden", headers, body,
        )
        with mock.patch.object(plugin_market.urllib.request, "urlopen", side_effect=error) as opened:
            with self.assertRaises(plugin_market.MarketError):
                plugin_market._request_json(
                    "https://api.github.com/repos/a/b/releases/latest"
                )
            self.assertEqual(opened.call_count, 1)
            with self.assertRaises(plugin_market.MarketError):
                plugin_market._request_json(
                    "https://api.github.com/repos/a/b/releases/latest"
                )
            self.assertEqual(opened.call_count, 1)

    def test_catalog_reports_error_when_every_release_lookup_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            cache_file = Path(temp) / "catalog.json"
            with mock.patch.object(plugin_market, "CACHE_FILE", cache_file), \
                 mock.patch.object(
                     plugin_market, "search_github",
                     return_value=[{
                         "id": "demo", "name": "Demo", "version": "1.0.0",
                         "verified": False, "sha256": "",
                         "release_error": "GitHub API 限流",
                     }],
                 ):
                result = plugin_market.get_catalog(force=True)
                self.assertTrue(result["stale"])
                self.assertIn("限流", result["error"])
                self.assertTrue(cache_file.is_file())

    def test_download_falls_back_to_mirror(self):
        class FakeResponse:
            def __init__(self, data):
                self.data = data

            def read(self, _n=-1):
                chunk, self.data = self.data, b""
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise OSError("direct failed")
            return FakeResponse(b"PK\x03\x04zipdata")

        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "plugin.zip"
            with mock.patch.object(plugin_market.urllib.request, "urlopen", side_effect=fake_urlopen):
                plugin_market._download(
                    "https://github.com/a/b/releases/download/v1/x.zip", target
                )
            self.assertEqual(target.read_bytes(), b"PK\x03\x04zipdata")
        self.assertTrue(calls[0].startswith("https://gh-proxy.com/"))
        self.assertTrue(calls[1].startswith("https://ghproxy.net/"))


if __name__ == "__main__":
    unittest.main()
