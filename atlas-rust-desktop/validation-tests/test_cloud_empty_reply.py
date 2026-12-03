"""Item 24: a cloud reply with reasoning and no answer must end in a clear error, never in DONE.

Every test uses a fake HTTP stream. No real API call, no key. The 2026-12-02 timing row for the
`cloud:auto` reply in the report shows the page dropped the connection (Stop), so that one was not an
empty finish; these tests pin the case where the model itself finishes with thinking only.
"""
import unittest
from unittest import mock

import test_cloud_anthropic_sampling as base  # noqa: F401  (puts the atlas folder on sys.path)

import cloud_llm

MODEL = next(m["id"] for m in cloud_llm.CLOUD_MODELS if m["provider"] == "openrouter")


def _think_only(finish):
    return [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "reasoning": "Let me think. "}}]},
        {"choices": [{"index": 0, "delta": {"reasoning": "Then respond: I"}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
    ]


class ThinkingOnlyReply(unittest.TestCase):
    def chat(self, finish):
        shown = []
        with mock.patch.object(cloud_llm, "enabled", return_value=True), \
             mock.patch.object(cloud_llm, "_entry_key", return_value="test-key"), \
             mock.patch.object(cloud_llm, "_resolve_keys", return_value=(["test-key"], "test")), \
             mock.patch.object(cloud_llm, "record_success"), mock.patch.object(cloud_llm, "record_failure"), \
             mock.patch.object(cloud_llm, "_post_sse", side_effect=lambda *a, **k: iter(_think_only(finish))):
            with self.assertRaises(RuntimeError) as caught:
                cloud_llm.chat_completion({"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
                                          on_delta=shown.append, on_reasoning=shown.append)
        return str(caught.exception)

    def test_finish_stop_with_thinking_only_is_an_error(self):
        text = self.chat("stop")
        self.assertIn("sent back no text", text)
        self.assertIn("stop", text)

    def test_finish_length_says_the_tokens_went_into_thinking(self):
        text = self.chat("length")
        self.assertIn("sent back no text", text)
        self.assertIn("ran out of tokens while thinking", text)


class AnyProviderEnds(unittest.TestCase):
    def test_auto_without_tools_cannot_return_a_blank_answer(self):
        auto = next(m["id"] for m in cloud_llm.CLOUD_MODELS if m["provider"] == "auto")
        with mock.patch.object(cloud_llm, "enabled", return_value=True), \
             mock.patch.object(cloud_llm, "_entry_key", return_value="test-key"), \
             mock.patch.object(cloud_llm, "call_dynamic", return_value=("  ", "openrouter", "some-model")):
            with self.assertRaisesRegex(RuntimeError, "sent back no text"):
                cloud_llm.chat_completion({"model": auto, "messages": [{"role": "user", "content": "hi"}]})


if __name__ == "__main__":
    unittest.main()
