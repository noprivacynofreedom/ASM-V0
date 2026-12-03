"""Item 25: the pod state shown in CONTROL // LIVE must be the real state, not only the wanted one.

Runpod's `desiredStatus` is what the pod is asked to be. Right after START it says RUNNING while the
container is still booting (`runtime` is null), so a badge built from it alone can say RUNNING while a
chat still gets "cloud pod not running". `status()` now also returns a `state` that looks at `runtime`.
No network: the GraphQL call is faked.
"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(APP))

import cloud_ops  # noqa: E402


def _status(pod):
    ctl = cloud_ops.RunpodController(api_url="http://127.0.0.1:9/never")
    with patch.object(ctl, "_graphql", return_value={"ok": True, "data": {"pod": pod}}):
        return ctl.status("abc123")


class PodState(unittest.TestCase):
    def test_exited_is_stopped(self):
        res = _status({"id": "abc123", "desiredStatus": "EXITED", "runtime": None})
        self.assertEqual(res["state"], "stopped")

    def test_running_wanted_but_no_runtime_is_still_starting(self):
        res = _status({"id": "abc123", "desiredStatus": "RUNNING", "runtime": None})
        self.assertEqual(res["state"], "starting")
        self.assertIn("not ready", res["state_note"])

    def test_running_with_runtime_is_running(self):
        res = _status({"id": "abc123", "desiredStatus": "RUNNING", "runtime": {"uptimeInSeconds": 95, "gpus": []}})
        self.assertEqual(res["state"], "running")

    def test_terminated_and_unknown_are_named_as_they_are(self):
        self.assertEqual(_status({"id": "abc123", "desiredStatus": "TERMINATED"})["state"], "terminated")
        self.assertEqual(_status({"id": "abc123", "desiredStatus": "SOMETHING_NEW"})["state"], "unknown")

    def test_the_raw_status_is_kept_for_the_page(self):
        res = _status({"id": "abc123", "desiredStatus": "EXITED"})
        self.assertEqual(res["pod"]["desiredStatus"], "EXITED")


if __name__ == "__main__":
    unittest.main()
