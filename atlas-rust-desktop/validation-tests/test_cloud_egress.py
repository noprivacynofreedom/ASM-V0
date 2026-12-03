import no_real_keys  # noqa: F401  (must run before cloud_llm is imported)
"""Tunnel kill-switch (ATLAS_CLOUD_PROXY_REQUIRED). Everything is blocked before any connect: no network, no keys."""
import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

APP = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(APP))
import browser_bridge  # noqa: E402
import cloud_llm  # noqa: E402

def _env(**values):
    """Set environment variables for one test and restore them afterwards."""
    return mock.patch.dict(os.environ, values)


class EgressGuard(unittest.TestCase):
    def test_off_by_default(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="", ATLAS_CLOUD_PROXY=""):
            cloud_llm._egress_guard("https://api.example.com/v1")  # no error: nothing is required

    def test_required_without_proxy_blocks_the_call(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="1", ATLAS_CLOUD_PROXY=""):
            with self.assertRaises(cloud_llm.CloudError) as ctx:
                cloud_llm._post("https://api.example.com/v1", {}, {}, 2)
        self.assertTrue(ctx.exception.network)  # a network error: chat falls back to a local model, never a direct call
        self.assertIn("ATLAS_CLOUD_PROXY", str(ctx.exception))

    def test_required_blocks_a_host_that_would_bypass_the_proxy(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="1", ATLAS_CLOUD_PROXY="http://127.0.0.1:8888"), \
                mock.patch.object(cloud_llm.urllib.request, "proxy_bypass", return_value=True):
            with self.assertRaises(cloud_llm.CloudError) as ctx:
                cloud_llm._egress_guard("https://api.example.com/v1")
        self.assertIn("bypass", str(ctx.exception))

    def test_port_qualified_bypass_entry_is_caught(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="1", ATLAS_CLOUD_PROXY="http://127.0.0.1:8888"),                 mock.patch.object(cloud_llm.urllib.request, "proxy_bypass", side_effect=lambda h: h == "api.example.com:443"):
            with self.assertRaises(cloud_llm.CloudError):
                cloud_llm._egress_guard("https://api.example.com:443/v1")
            cloud_llm._egress_guard("https://other.example.com:443/v1")

    def test_redirect_hops_are_checked(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="1", ATLAS_CLOUD_PROXY="http://127.0.0.1:8888"),                 mock.patch.object(cloud_llm.urllib.request, "proxy_bypass", return_value=False):
            self.assertTrue(any(isinstance(h, cloud_llm._GuardedRedirect) for h in cloud_llm._opener().handlers))
            first = cloud_llm.urllib.request.Request("https://api.example.com/v1")
            with self.assertRaises(cloud_llm.CloudError):
                cloud_llm._GuardedRedirect().redirect_request(first, None, 302, "Found", {}, "ftp://elsewhere.example.com/x")
            self.assertIsNotNone(cloud_llm._GuardedRedirect().redirect_request(
                first, None, 302, "Found", {}, "https://api.example.com/v2"))

    def test_blocked_google_call_does_not_wait_and_retry(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="1", ATLAS_CLOUD_PROXY=""),                 mock.patch.object(cloud_llm.time, "sleep") as sleep:
            with self.assertRaises(cloud_llm.CloudError) as ctx:
                cloud_llm._google_call("gemini", "no-key", "hi", 0.1, 10, 2)
        sleep.assert_not_called()
        self.assertTrue(ctx.exception.network)

    def test_required_with_proxy_passes(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="1", ATLAS_CLOUD_PROXY="http://127.0.0.1:8888"), \
                mock.patch.object(cloud_llm.urllib.request, "proxy_bypass", return_value=False):
            cloud_llm._egress_guard("https://api.example.com/v1")

    def test_required_blocks_the_streamed_path_too(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="1", ATLAS_CLOUD_PROXY=""):
            with self.assertRaises(cloud_llm.CloudError) as ctx:
                next(cloud_llm._post_sse("https://api.example.com/v1", {}, {}, 2))
        self.assertIn("blocked", str(ctx.exception))

    def test_required_blocks_the_web_bridge_browser(self):
        with _env(ATLAS_CLOUD_PROXY_REQUIRED="1"):
            with self.assertRaises(browser_bridge.WebBridgeError) as ctx:
                asyncio.run(browser_bridge._Manager()._ensure_context(True))
        self.assertIn("blocked", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
