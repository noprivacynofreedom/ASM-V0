"""Live reasoning on the direct Claude path (cloud_llm): the request Atlas sends and how the stream is read.

Every test uses a fake HTTP stream. No real API call, no key.
"""
import unittest
from unittest import mock

import test_cloud_anthropic_sampling as base  # puts the atlas folder on sys.path and has the fake Anthropic setup

import cloud_llm

SAMPLING = ("temperature", "top_p", "top_k")
STREAM = [
    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Check the units. "}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig-1"}},
    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello"}},
]


class _Streamed(base._FakeAnthropic):
    def stream_chat(self, refuse_thinking=False, **extra):
        """One streamed chat. Returns (completion, payloads sent, answer pieces, reasoning pieces)."""
        payloads, answer, reasoning = [], [], []

        def fake_sse(url, headers, payload, timeout):
            payloads.append(payload)
            if refuse_thinking and "thinking" in payload:
                raise cloud_llm.CloudError("cloud model returned HTTP 400", 400)
            yield from STREAM

        request = {"model": "cloud:anthropic", "temperature": 0.2, "messages": [{"role": "user", "content": "hi"}], **extra}
        with mock.patch.object(cloud_llm, "_post_sse", side_effect=fake_sse):
            completion, _machine = cloud_llm.chat_completion(request, on_delta=answer.append, on_reasoning=reasoning.append)
        return completion, payloads, answer, reasoning


class CurrentModelTests(_Streamed):
    def test_reasoning_and_answer_go_out_on_separate_channels(self):
        completion, payloads, answer, reasoning = self.stream_chat()
        self.assertEqual(reasoning, ["Check the units. "])
        self.assertEqual(answer, ["Hello"])
        self.assertEqual(completion["choices"][0]["message"]["content"], "Hello")
        self.assertTrue(payloads[0]["stream"])

    def test_thinking_is_adaptive_with_no_sampling_field(self):
        _completion, payloads, _answer, _reasoning = self.stream_chat()
        body = payloads[0]
        self.assertEqual(body["model"], "claude-sonnet-5-5")
        self.assertEqual(body["thinking"], {"type": "adaptive", "display": "summarized"})
        self.assertGreaterEqual(body["max_tokens"], cloud_llm.THINKING_FLOOR_TOKENS)
        for field in SAMPLING:
            self.assertNotIn(field, body)

    def test_thinking_off_still_sends_no_sampling_field(self):
        # Sonnet 5.5 answers a temperature with HTTP 400, also when no thinking is asked for.
        _completion, payloads, _answer, reasoning = self.stream_chat(chat_template_kwargs={"enable_thinking": False})
        self.assertNotIn("thinking", payloads[0])
        for field in SAMPLING:
            self.assertNotIn(field, payloads[0])

    def test_a_refused_thinking_setting_is_asked_again_without_it(self):
        completion, payloads, answer, _reasoning = self.stream_chat(refuse_thinking=True)
        self.assertEqual(len(payloads), 2)
        self.assertIn("thinking", payloads[0])
        self.assertNotIn("thinking", payloads[1])
        self.assertEqual(completion["choices"][0]["message"]["content"], "Hello")


class OlderModelTests(_Streamed):
    model_env = "claude-sonnet-4-5"

    def test_thinking_is_a_fixed_budget(self):
        _completion, payloads, _answer, _reasoning = self.stream_chat()
        body = payloads[0]
        self.assertEqual(body["thinking"]["type"], "enabled")
        self.assertGreaterEqual(body["thinking"]["budget_tokens"], 1024)
        self.assertGreater(body["max_tokens"], body["thinking"]["budget_tokens"])
        self.assertNotIn("temperature", body)  # not allowed together with thinking

    def test_thinking_off_keeps_the_temperature(self):
        _completion, payloads, _answer, _reasoning = self.stream_chat(chat_template_kwargs={"enable_thinking": False})
        self.assertNotIn("thinking", payloads[0])
        self.assertEqual(payloads[0]["temperature"], 0.2)


if __name__ == "__main__":
    unittest.main()
