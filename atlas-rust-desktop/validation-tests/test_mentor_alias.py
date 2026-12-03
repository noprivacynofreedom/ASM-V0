"""The shipped code asks llama-swap for a model called "mentor". Keep the four references on that name.

failover_router only picks names that GET /v1/models returns. llama-swap lists model keys there,
not aliases, so in config.yaml "mentor" must be the model key, not an alias of another model.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"))

import failover_router
import headless_dev
import llm
import model_cookbook


class MentorNameTests(unittest.TestCase):
    def test_cloud_cascade_ends_on_mentor(self):
        with mock.patch.dict(llm.config.SETTINGS, {"llm_fallback_models": None}):
            chain = llm._fallback_targets("cloud:auto", None)
        self.assertIn("mentor", chain)

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_headless_review_uses_mentor(self):
        self.assertEqual(headless_dev.DEFAULTS["review_model"], "mentor")

    def test_cookbook_has_a_mentor_recommendation(self):
        self.assertIn("mentor", {m["alias"] for m in model_cookbook.COOKBOOK_CATALOG})

    def test_failover_ranks_a_listed_mentor_above_assist(self):
        info = {"reachable": True, "running": [], "configured": ["assist", "mentor"]}
        failover_router.reset_state()
        with mock.patch.object(failover_router, "probe_local_tiers", return_value=info):
            order = failover_router.ordered_local_candidates("127.0.0.1", 8080)
        self.assertEqual(order[:2], ["mentor", "assist"])


if __name__ == "__main__":
    unittest.main()
