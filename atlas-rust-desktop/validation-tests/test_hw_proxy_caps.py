"""hw_proxy: a bad /api/hardware answer is retried later, never cached as "no dedicated VRAM"."""
import importlib.util
import json
import pathlib
import unittest
from unittest import mock

ATLAS = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"


def load():
    spec = importlib.util.spec_from_file_location("hw_proxy_under_test", ATLAS / "hw_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def connection(body):
    conn = mock.MagicMock()
    conn.getresponse.return_value = mock.MagicMock(status=200, **{"read.return_value": body})
    return conn


class DedicatedCapsTests(unittest.TestCase):
    def test_a_bad_200_body_is_not_cached(self):
        hw = load()
        card = {"memory": {"kind": "dedicated", "capacity_bytes": 16}}
        with mock.patch.object(hw.http.client, "HTTPConnection", return_value=connection(b"<html>")):
            self.assertEqual(hw._dedicated_caps("127.0.0.1", 1), [])
        self.assertIsNone(hw._gpu_caps)
        hw._gpu_caps_retry_at = 0.0  # the 30 s wait is over
        good = json.dumps({"accelerators": [card]}).encode()
        with mock.patch.object(hw.http.client, "HTTPConnection", return_value=connection(good)):
            self.assertEqual(hw._dedicated_caps("127.0.0.1", 1), [16])


if __name__ == "__main__":
    unittest.main()
