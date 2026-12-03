"""Provider fallback order in llm.call_llm: cloud: keys -> tasks (A100) -> coder -> mentor.

No network and no GPU: the cloud bridge and urlopen are fakes.
"""
from __future__ import annotations

import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ATLAS = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(ATLAS))

import compute_peers
import config
import llm


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _reply(text):
    return _Resp(json.dumps({"choices": [{"message": {"content": text}}]}).encode())


class FallbackOrderTests(unittest.TestCase):
    def setUp(self):
        self.tried: list[str] = []   # every tier, in the order it was asked
        self.wire: list[str] = []    # model names that reached llama-swap (:8080)
        self.up: set[str] = set()    # tiers that answer
        self._old_fb = config.SETTINGS.pop("llm_fallback_models", None)

        def fake_cloud(target, *a, **k):
            self.tried.append(target)
            if target in self.up:
                return f"ok:{target}"
            raise RuntimeError(f"down:{target}")

        def fake_urlopen(req, timeout=None):
            model = json.loads(req.data.decode())["model"]
            self.tried.append(model)
            self.wire.append(model)
            if model in self.up:
                return _reply(f"ok:{model}")
            raise urllib.error.HTTPError(req.full_url, 503, "down", {}, io.BytesIO(f"down:{model}".encode()))

        for p in (patch.object(llm, "_call_cloud_target", fake_cloud),
                  patch.object(llm, "_urlopen", fake_urlopen),
                  patch.object(compute_peers, "route", lambda *a, **k: (None, None, None))):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        config.SETTINGS.pop("llm_fallback_models", None)
        if self._old_fb is not None:
            config.SETTINGS["llm_fallback_models"] = self._old_fb

    def test_cloud_model_tries_other_cloud_keys_then_tasks_coder_mentor(self):
        self.up = {"mentor"}
        self.assertEqual(llm.call_llm("p", model="cloud:groq"), "ok:mentor")
        self.assertEqual(self.tried, ["cloud:groq", "cloud:auto", "tasks", "coder", "mentor"])
        self.assertEqual(self.wire, ["tasks", "coder", "mentor"])

    def test_another_live_cloud_key_answers_before_any_local_model(self):
        self.up = {"cloud:auto"}
        self.assertEqual(llm.call_llm("p", model="cloud:groq"), "ok:cloud:auto")
        self.assertEqual(self.wire, [])

    def test_cloud_auto_is_not_asked_twice(self):
        self.up = {"tasks"}
        self.assertEqual(llm.call_llm("p", model="cloud:auto"), "ok:tasks")
        self.assertEqual(self.tried, ["cloud:auto", "tasks"])

    def test_tasks_falls_back_to_coder_then_mentor_when_the_a100_is_offline(self):
        self.up = {"mentor"}
        self.assertEqual(llm.call_llm("p", model="tasks"), "ok:mentor")
        self.assertEqual(self.tried, ["tasks", "coder", "mentor"])

    def test_other_local_models_get_no_default_fallback(self):
        for model in ("coder", "mentor", "vision"):
            self.tried.clear()
            with self.assertRaises(RuntimeError):
                llm.call_llm("p", model=model)
            self.assertEqual(self.tried, [model])

    def test_cloud_id_never_reaches_llama_swap_with_json_schema(self):
        self.up = {"tasks"}
        self.assertEqual(llm.call_llm("p", model="cloud:groq", json_schema={"type": "object"}), "ok:tasks")
        self.assertEqual(self.tried, ["tasks"])

    def test_local_only_skips_every_cloud_tier(self):
        self.up = {"coder"}
        self.assertEqual(llm.call_llm("p", model="cloud:groq", local_only=True), "ok:coder")
        self.assertEqual(self.tried, ["tasks", "coder"])

    def test_cloud_only_request_that_may_not_use_cloud_fails_without_a_call(self):
        with self.assertRaisesRegex(RuntimeError, "cloud:groq"):
            llm.call_llm("p", model="cloud:groq", local_only=True, fallback_models=[])
        self.assertEqual(self.tried, [])

    def test_all_tiers_failing_raises_the_first_error(self):
        with self.assertRaisesRegex(RuntimeError, "down:cloud:groq"):
            llm.call_llm("p", model="cloud:groq")
        self.assertEqual(self.tried[-1], "mentor")

    def test_settings_list_replaces_the_default_order(self):
        config.SETTINGS["llm_fallback_models"] = ["mentor"]
        self.up = {"mentor"}
        self.assertEqual(llm.call_llm("p", model="tasks"), "ok:mentor")
        self.assertEqual(self.tried, ["tasks", "mentor"])


class StreamFallbackTests(unittest.TestCase):
    def _run(self, first_chunk):
        got: list[tuple[str, str]] = []
        tried: list[str] = []

        class _Broken:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def __iter__(self):
                yield ("data: " + json.dumps({"choices": [{"delta": first_chunk}]}) + "\n").encode()
                raise OSError("connection dropped")

        def fake_urlopen(req, timeout=None):
            model = json.loads(req.data.decode())["model"]
            tried.append(model)
            if model == "tasks":
                return _Broken()
            return _Resp(b'data: {"choices":[{"delta":{"content":"second"}}]}\ndata: [DONE]\n')

        with patch.object(llm, "_urlopen", fake_urlopen), \
             patch.object(compute_peers, "route", lambda *a, **k: (None, None, None)):
            try:
                result = llm.call_llm("p", model="tasks", fallback_models=["coder"],
                                      on_text=lambda kind, piece: got.append((kind, piece)))
            except RuntimeError:
                result = None
        return result, tried, got

    def test_no_fallback_after_answer_text_was_shown(self):
        result, tried, got = self._run({"content": "first"})
        self.assertIsNone(result)
        self.assertEqual(tried, ["tasks"])
        self.assertEqual(got, [("text", "first")])

    def test_fallback_still_works_when_only_thinking_was_shown(self):
        result, tried, got = self._run({"reasoning_content": "hmm"})
        self.assertEqual(result, "second")
        self.assertEqual(tried, ["tasks", "coder"])


if __name__ == "__main__":
    unittest.main()
