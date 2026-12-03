"""Request fields that current Claude models reject must not reach them.

1. Sampling: Claude Sonnet 5.5 (and Opus 4.7+, Sonnet 5, Haiku 5.5, Fable) answer a non-default `temperature`,
   `top_p` or `top_k` with HTTP 400. Sonnet 4.6, Haiku 4.5 and older still accept them. (Direct Anthropic path.)
2. Forced tool choice: Sonnet 5.5, Opus 5.5 and Fable/Mythos 5.1+ answer "required", "any" or one named tool
   with HTTP 400. (OpenAI-compatible path, for example Claude through OpenRouter.)
Every test uses a fake HTTP post. No real API call, no key.
"""
import os
import pathlib
import sys
import unittest
from unittest import mock

ATLAS_DIR = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import cloud_llm

SAMPLING = ("temperature", "top_p", "top_k")
TOOLS = [{
    "type": "function",
    "function": {
        "name": "atlas-commander__read_workspace_file",
        "description": "Read a file",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    },
}]


class _FakeAnthropic(unittest.TestCase):
    """Runs each test with a fake key, an empty Cloud Keys store and a fake `_post` that records the payload."""

    model_env = None  # value for ATLAS_ANTHROPIC_MODEL; None = not set (use the default model)

    def setUp(self):
        self.sent = []
        self.reply = {"content": [{"type": "text", "text": "ANTHROPIC-OK"}]}

        def fake_post(url, headers, body, timeout):
            self.sent.append({"url": url, "headers": headers, "body": body})
            return self.reply

        env = {"ATLAS_CLOUD_SWARM": "1", "ANTHROPIC_API_KEY": "test-ant-key",
               "OPENROUTER_API_KEY": "test-or-key", "GROQ_API_KEY": "test-groq-key"}
        if self.model_env:
            env["ATLAS_ANTHROPIC_MODEL"] = self.model_env
        patches = [
            mock.patch.dict(os.environ, env),
            mock.patch.object(cloud_llm, "_load_store", return_value={"providers": {}}),
            mock.patch.object(cloud_llm, "_post", side_effect=fake_post),
            mock.patch.object(cloud_llm, "record_success"),
            mock.patch.object(cloud_llm, "record_failure"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        if not self.model_env:
            os.environ.pop("ATLAS_ANTHROPIC_MODEL", None)

    def chat(self, tools=None, model="cloud:anthropic", **extra):
        req = {"model": model, "temperature": 0.2,
               "messages": [{"role": "system", "content": "be concise"}, {"role": "user", "content": "hi"}], **extra}
        if tools:
            req["tools"] = tools
        return cloud_llm.chat_completion(req)


class DefaultModelTests(_FakeAnthropic):
    def test_picker_entry_is_sonnet_5_5(self):
        entry = cloud_llm._CLOUD_BY_ID["cloud:anthropic"]
        self.assertEqual(entry["default_model"], "claude-sonnet-5-5")
        self.assertEqual(entry["label"], "☁ Anthropic Claude Sonnet 5.5 (direct)")
        self.assertEqual(entry["context_window"], 1000000)
        self.assertEqual(cloud_llm._SPEC_BY_ID["anthropic"]["default_model"], "claude-sonnet-5-5")

    def test_chat_payload_has_no_sampling_fields(self):
        comp, _machine = self.chat()
        body = self.sent[0]["body"]
        self.assertEqual(body["model"], "claude-sonnet-5-5")
        for field in SAMPLING:
            self.assertNotIn(field, body)
        self.assertEqual(body["system"], "be concise")
        self.assertEqual(body["max_tokens"], 2048)
        self.assertEqual(comp["choices"][0]["message"]["content"], "ANTHROPIC-OK")

    def test_chat_payload_sends_no_thinking_config(self):
        # `thinking: {type: "disabled"}` and `budget_tokens` are also a 400 on Sonnet 5.5. Atlas sends neither.
        self.chat()
        self.assertNotIn("thinking", self.sent[0]["body"])

    def test_tool_call_payload_has_no_sampling_fields(self):
        self.reply = {"content": [{"type": "tool_use", "id": "toolu_1",
                                   "name": "atlas-commander__read_workspace_file", "input": {"path": "a.txt"}}]}
        comp, _machine = self.chat(tools=TOOLS)
        body = self.sent[0]["body"]
        for field in SAMPLING:
            self.assertNotIn(field, body)
        self.assertEqual(body["tools"][0]["name"], "atlas-commander__read_workspace_file")
        self.assertNotIn("tool_choice", body)  # forced tool_choice is a 400 on Sonnet 5.5
        self.assertEqual(comp["choices"][0]["message"]["tool_calls"][0]["id"], "toolu_1")

    def test_swarm_call_payload_has_no_sampling_fields(self):
        text = cloud_llm._call_with_key("anthropic", "test-ant-key", "hi", 0.3, 900, 30)
        body = self.sent[0]["body"]
        self.assertEqual(body["model"], "claude-sonnet-5-5")
        for field in SAMPLING:
            self.assertNotIn(field, body)
        self.assertEqual(text, "ANTHROPIC-OK")


class OlderModelTests(_FakeAnthropic):
    model_env = "claude-sonnet-4-6"

    def test_env_still_overrides_the_default_model(self):
        self.assertEqual(cloud_llm._entry_model(cloud_llm._CLOUD_BY_ID["cloud:anthropic"]), "claude-sonnet-4-6")
        self.assertEqual(cloud_llm.model_name("anthropic"), "claude-sonnet-4-6")

    def test_chat_payload_keeps_temperature(self):
        self.chat()
        body = self.sent[0]["body"]
        self.assertEqual(body["model"], "claude-sonnet-4-6")
        self.assertEqual(body["temperature"], 0.2)

    def test_tool_call_payload_keeps_temperature(self):
        self.reply = {"content": [{"type": "tool_use", "id": "toolu_1",
                                   "name": "atlas-commander__read_workspace_file", "input": {"path": "a.txt"}}]}
        self.chat(tools=TOOLS)
        body = self.sent[0]["body"]
        self.assertEqual(body["temperature"], 0.2)
        self.assertEqual(body["tools"][0]["name"], "atlas-commander__read_workspace_file")

    def test_swarm_call_payload_keeps_temperature(self):
        cloud_llm._call_with_key("anthropic", "test-ant-key", "hi", 0.3, 900, 30)
        body = self.sent[0]["body"]
        self.assertEqual(body["model"], "claude-sonnet-4-6")
        self.assertEqual(body["temperature"], 0.3)


class ModelRuleTests(unittest.TestCase):
    def test_models_that_still_accept_sampling(self):
        for model in ("claude-sonnet-4-6", "claude-opus-4-6", "claude-haiku-4-5", "claude-haiku-4-5-20251001",
                      "claude-sonnet-4-5", "claude-sonnet-4-20250514", "claude-opus-4-1-20250805",
                      "claude-3-7-sonnet-20250219", "claude-3-5-haiku-20241022", "anthropic/claude-sonnet-4.6"):
            self.assertTrue(cloud_llm._anthropic_accepts_sampling(model), model)

    def test_models_that_reject_sampling(self):
        for model in ("claude-sonnet-5-5", "claude-sonnet-5", "claude-haiku-5-5", "claude-opus-5-5", "claude-opus-5",
                      "claude-opus-4-8", "claude-opus-4-7", "claude-fable-5-2", "claude-mythos-5-2",
                      "anthropic/claude-sonnet-5.5", "CLAUDE-SONNET-5-5"):
            self.assertFalse(cloud_llm._anthropic_accepts_sampling(model), model)

    def test_unknown_model_leaves_sampling_out(self):
        # A missing temperature is never an error. A sent one can be. So an unknown name gets none.
        for model in ("", None, "claude-next", "my-proxy-model"):
            self.assertFalse(cloud_llm._anthropic_accepts_sampling(model), model)


NAMED_TOOL = {"type": "function", "function": {"name": "atlas-commander__read_workspace_file"}}


class ForcedToolChoiceTests(_FakeAnthropic):
    def setUp(self):
        super().setUp()
        self.reply = {"choices": [{"message": {"content": "OPENAI-COMPAT-OK"}}]}

    def sent_choice(self, model, **extra):
        self.sent.clear()
        self.chat(tools=TOOLS, model=model, **extra)
        return self.sent[0]["body"].get("tool_choice", "<absent>")

    def test_claude_through_openrouter_gets_auto_for_a_forced_choice(self):
        self.assertEqual(cloud_llm._entry_model(cloud_llm._CLOUD_BY_ID["cloud:claude-openrouter"]),
                         "anthropic/claude-sonnet-5.5")
        for forced in ("required", "any", NAMED_TOOL):
            self.assertEqual(self.sent_choice("cloud:claude-openrouter", tool_choice=forced), "auto", forced)

    def test_claude_through_openrouter_keeps_auto_and_none(self):
        self.assertEqual(self.sent_choice("cloud:claude-openrouter"), "auto")
        self.assertEqual(self.sent_choice("cloud:claude-openrouter", tool_choice="auto"), "auto")
        self.assertEqual(self.sent_choice("cloud:claude-openrouter", tool_choice="none"), "none")

    def test_other_models_keep_a_forced_choice(self):
        self.assertEqual(self.sent_choice("cloud:groq", tool_choice="required"), "required")
        self.assertEqual(self.sent_choice("cloud:groq", tool_choice=NAMED_TOOL), NAMED_TOOL)
        self.assertEqual(self.sent_choice("cloud:kimi-k3", tool_choice="required"), "required")

    def test_direct_anthropic_never_sends_a_tool_choice(self):
        self.reply = {"content": [{"type": "text", "text": "ANTHROPIC-OK"}]}
        self.assertEqual(self.sent_choice("cloud:anthropic", tool_choice="required"), "<absent>")
        self.assertEqual(self.sent_choice("cloud:anthropic", tool_choice=NAMED_TOOL), "<absent>")

    def test_rule_by_model_name(self):
        rejects = ("claude-sonnet-5-5", "anthropic/claude-sonnet-5.5", "claude-opus-5-5", "anthropic/claude-opus-5.5",
                   "claude-fable-5-2", "claude-fable-5-1", "claude-mythos-5-2", "anthropic/claude-sonnet-5.5:beta")
        accepts = ("claude-sonnet-5", "claude-opus-5", "claude-opus-4-8", "claude-haiku-5-5", "claude-sonnet-4-6",
                   "claude-fable-5", "claude-sonnet-4-20250514", "moonshotai/kimi-k3.1-pro", "gpt-4.1-mini", "", None)
        for model in rejects:
            self.assertEqual(cloud_llm._tool_choice_for(model, "required"), "auto", model)
            self.assertEqual(cloud_llm._tool_choice_for(model, NAMED_TOOL), "auto", model)
            self.assertEqual(cloud_llm._tool_choice_for(model, "none"), "none", model)
        for model in accepts:
            self.assertEqual(cloud_llm._tool_choice_for(model, "required"), "required", model)
            self.assertEqual(cloud_llm._tool_choice_for(model, NAMED_TOOL), NAMED_TOOL, model)
        self.assertEqual(cloud_llm._tool_choice_for("claude-sonnet-5-5", None), "auto")


if __name__ == "__main__":
    unittest.main()
