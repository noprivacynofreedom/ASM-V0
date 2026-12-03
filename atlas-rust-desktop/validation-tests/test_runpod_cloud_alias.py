"""The Runpod bridge runs as its own llama-swap alias (`runpod`), labelled cloud, never used as a local fallback."""
import no_real_keys  # noqa: F401  (isolate cloud env before importing cloud_llm)
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ATLAS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src-tauri", "resources", "atlas"))
if ATLAS_DIR not in sys.path:
    sys.path.insert(0, ATLAS_DIR)

import chat_jobs
import cloud_llm
import failover_router
import headless_dev
import llm


class RunpodCloudAliasTests(unittest.TestCase):
    def test_runpod_is_a_swap_cloud_alias_but_not_a_direct_cloud_model(self):
        self.assertTrue(cloud_llm.is_swap_cloud_alias("runpod"))
        self.assertFalse(cloud_llm.is_swap_cloud_alias("tasks"))
        self.assertFalse(cloud_llm.is_cloud_model("runpod"))  # it goes through llama-swap, not cloud_llm

    def test_env_overrides_swap_cloud_aliases(self):
        with patch.dict(os.environ, {"ATLAS_SWAP_CLOUD_ALIASES": "runpod, laptop-cloud"}):
            self.assertEqual(cloud_llm.swap_cloud_aliases(), ("runpod", "laptop-cloud"))
            self.assertTrue(cloud_llm.is_swap_cloud_alias("laptop-cloud"))

    def test_chat_jobs_classifies_runpod_as_cloud(self):
        self.assertEqual(chat_jobs.classify_backend("runpod"), "cloud")
        self.assertEqual(chat_jobs.classify_backend("tasks"), "local")

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_local_chains_have_no_cloud_alias_and_use_role_names(self):
        # Role names (coder/mentor/assist/tasks) are what model_discovery writes on client installs.
        for chain in (failover_router.LOCAL_PRIORITY, llm.LOCAL_CASCADE_MODELS):
            self.assertNotIn("runpod", chain)
            self.assertIn("mentor", chain)
        self.assertEqual(failover_router.LOCAL_PRIORITY[0], "coder")
        self.assertEqual(llm.LOCAL_CASCADE_MODELS[0], "tasks")
        self.assertEqual(headless_dev.DEFAULTS["review_model"], "mentor")

    def test_failover_never_offers_runpod_as_local_even_when_loaded(self):
        info = {"reachable": True, "running": ["runpod", "coder"], "configured": ["coder", "tasks", "runpod", "assist"]}
        with patch.object(failover_router, "probe_local_tiers", return_value=info), \
             patch.object(failover_router, "_is_local_tripped", return_value=False):
            got = failover_router.ordered_local_candidates("127.0.0.1", 8080)
        self.assertNotIn("runpod", got)
        self.assertEqual(got[0], "coder")
        self.assertIn("tasks", got)

    def test_picker_puts_runpod_in_cloud_group(self):
        html = (Path(ATLAS_DIR) / "index.html").read_text(encoding="utf-8")
        self.assertIn('let swapCloud = ["runpod"];', html)
        self.assertIn("filter(m => !isSwapCloud(m))", html)
        self.assertIn('runpod: "☁ Runpod (cloud)', html)


if __name__ == "__main__":
    unittest.main()
