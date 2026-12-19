import time
import unittest
from unittest import mock

from core import github_net, plugin_market


class GithubNetTest(unittest.TestCase):
    def test_fetch_first_falls_back_to_fast_source(self):
        calls = []

        def fake_request(url, timeout=6.0, headers=None, user_agent=None):
            calls.append(url)
            if url == "bad":
                time.sleep(0.05)
                raise OSError("connection reset")
            if url == "invalid":
                return b"<html>proxy error</html>"
            return b'NHY_VERSION = "1.2.3"\n'

        sources = [("bad", None), ("invalid", None), ("good", None)]
        with mock.patch.object(github_net, "request_bytes", side_effect=fake_request):
            value, url = github_net.fetch_first(
                sources, timeout=1.0, deadline=2.0,
                validate=lambda data: data if b"NHY_VERSION" in data else None,
            )
        self.assertEqual(url, "good")
        self.assertIn(b"NHY_VERSION", value)
        self.assertIn("bad", calls)

    def test_fetch_first_returns_at_deadline(self):
        def slow(url, **kwargs):
            time.sleep(0.5)
            return b"late"

        start = time.monotonic()
        with mock.patch.object(github_net, "request_bytes", side_effect=slow):
            with self.assertRaises(github_net.FetchError):
                github_net.fetch_first([("slow", None)], timeout=1.0, deadline=0.1)
        self.assertLess(time.monotonic() - start, 0.4)

    def test_market_raw_sources_use_api_and_mirrors(self):
        url = "https://raw.githubusercontent.com/a/b/main/plugin.json"
        with mock.patch.object(
            plugin_market, "_github_headers",
            return_value={"Accept": "application/vnd.github+json",
                          "Authorization": "Bearer x"},
        ):
            sources = plugin_market._raw_request_sources(url)
        urls = [item[0] for item in sources]
        self.assertTrue(any(u.startswith("https://api.github.com/") for u in urls))
        self.assertTrue(any(u.startswith("https://gh-proxy.com/") for u in urls))
        self.assertTrue(any(u == url for u in urls))
        api_headers = next(h for u, h in sources if "api.github.com" in u)
        self.assertEqual(api_headers["Accept"], "application/vnd.github.raw")
        self.assertEqual(api_headers["Authorization"], "Bearer x")
        # Token only goes to api.github.com, never to third-party mirrors.
        for mirror, headers in sources:
            if mirror != url and "api.github.com" not in mirror:
                self.assertIsNone(headers)


if __name__ == "__main__":
    unittest.main()
