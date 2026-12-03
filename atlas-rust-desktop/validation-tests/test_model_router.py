"""The model id "auto": Atlas picks the model per message by rules (model_router.py).

Unit tests for the rules, plus HTTP tests through the real server.Handler against a fake llama-swap
(installed: assist, coder; loaded: assist).
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src-tauri", "resources", "atlas"))
_DATA = tempfile.TemporaryDirectory(prefix="atlas-model-router-test-")
os.environ.setdefault("ATLAS_DATA_DIR", _DATA.name)  # never touch real chats, memory or library
os.environ.setdefault("ATLAS_OBSERVABILITY_DB", os.path.join(_DATA.name, "observability.sqlite3"))

import fake_llama_swap  # noqa: E402
import llm  # noqa: E402
import model_router  # noqa: E402
import server  # noqa: E402

ALL = {"coder", "tasks", "assist", "mentor"}


def req(*texts, model="auto", **extra):
    request = {"model": model, "messages": [{"role": "user", "content": t} for t in texts]}
    request.update(extra)
    return request


def pick(*texts, local=ALL, loaded=(), settings=None, **kw):
    extra = {k: kw.pop(k) for k in ("response_format",) if k in kw}
    return model_router.pick(req(*texts, **extra), local, loaded, settings, **kw)


class Rules(unittest.TestCase):
    def test_only_the_auto_id_is_touched(self):
        self.assertEqual(model_router.pick(req("fix my code", model="mentor"), ALL), (None, "not_auto"))
        self.assertEqual(model_router.pick(req("fix my code", model="cloud:auto"), ALL), (None, "not_auto"))
        self.assertEqual(model_router.pick("nonsense", ALL), (None, "not_auto"))

    def test_code_goes_to_coder(self):
        for text in ("why does this function return None?", "fix `parse_port` please",
                     "what's wrong in server.py", "```py\nprint(1)\n```", "write a python script that renames photos",
                     "there is a bug in my regex"):
            self.assertEqual(pick(text)[0], "coder", text)

    def test_structured_goes_to_tasks(self):
        for text in ("give me a checklist for moving house", "summarize the plot of Hamlet",
                     "put the pros and cons in a table", "break it down step by step"):
            self.assertEqual(pick(text)[0], "tasks", text)
        self.assertEqual(pick("three facts about owls", response_format={"type": "json_schema"})[0], "tasks")

    def test_plain_chat_goes_to_assist(self):
        for text in ("why is the sky blue?", "hello", "I feel stuck today", "what should I cook tonight?"):
            self.assertEqual(pick(text), ("assist", "plain_chat"), text)

    def test_plain_chat_keeps_the_loaded_model_to_avoid_a_swap(self):
        self.assertEqual(pick("why is the sky blue?", loaded={"tasks"}), ("tasks", "chat_keep_loaded"))
        self.assertEqual(pick("why is the sky blue?", loaded={"coder"}), ("coder", "chat_keep_loaded"))
        self.assertEqual(pick("why is the sky blue?", loaded={"assist", "coder"})[0], "assist")
        # a loaded cloud alias or unknown model is never "kept"
        self.assertEqual(pick("why is the sky blue?", loaded={"runpod"})[0], "assist")

    def test_code_does_not_keep_a_loaded_general_model(self):
        self.assertEqual(pick("fix this function", loaded={"assist"})[0], "coder")

    def test_code_is_sticky_for_the_rest_of_the_chat(self):
        self.assertEqual(pick("fix `load_cfg` in app.py", "thanks, why did that work?"),
                         ("coder", "earlier_turn_was_code"))

    def test_a_model_that_is_not_installed_falls_back(self):
        self.assertEqual(pick("why is the sky blue?", local={"coder", "mentor"})[0], "mentor")
        self.assertEqual(pick("fix this function", local={"assist"})[0], "assist")
        self.assertEqual(pick("fix this function", local={"my-own-model"})[0], "my-own-model")
        # llama-swap did not answer: trust the map
        self.assertEqual(pick("fix this function", local=None), ("coder", "code_word"))

    def test_settings_can_remap_and_switch_off(self):
        self.assertEqual(pick("why is the sky blue?", settings={"model_router": {"chat": "mentor"}})[0], "mentor")
        self.assertEqual(pick("hi", settings={"model_router_enabled": False}), (None, "router_off"))

    def test_env_switch(self):
        os.environ["ATLAS_MODEL_ROUTER"] = "off"
        try:
            self.assertFalse(model_router.enabled({}))
        finally:
            del os.environ["ATLAS_MODEL_ROUTER"]
        self.assertTrue(model_router.enabled({}))

    def test_image_message_does_not_crash_and_uses_the_vision_slot(self):
        content = [{"type": "text", "text": "what is this?"}, {"type": "image_url", "image_url": {"url": "data:x"}}]
        request = {"model": "auto", "messages": [{"role": "user", "content": content}]}
        self.assertEqual(model_router.pick(request, ALL)[0], "assist")
        self.assertEqual(model_router.pick(request, ALL, settings={"model_router": {"vision": "mentor"}})[0], "mentor")


class Cloud(unittest.TestCase):
    LONG = "I have been thinking about whether to move my family abroad next year. " * 6

    def test_no_cloud_alias_means_nothing_leaves_this_pc(self):
        asked = []
        model, _ = pick("fix this function", ask=lambda t: asked.append(t) or "hard")
        self.assertEqual(model, "coder")
        self.assertEqual(asked, [])

    def test_code_goes_to_the_pod_when_it_is_online(self):
        self.assertEqual(pick("fix this function", cloud_alias="runpod"), ("runpod", "cloud_code_word"))

    def test_short_plain_chat_stays_local_and_is_not_sent_to_the_pod(self):
        asked = []
        model, _ = pick("why is the sky blue?", cloud_alias="runpod", ask=lambda t: asked.append(t) or "hard")
        self.assertEqual(model, "assist")
        self.assertEqual(asked, [])

    def test_long_plain_chat_follows_the_pod_verdict(self):
        self.assertEqual(pick(self.LONG, cloud_alias="runpod", ask=lambda t: " Hard.\n")[0], "runpod")
        self.assertEqual(pick(self.LONG, cloud_alias="runpod", ask=lambda t: "structured")[0], "tasks")
        self.assertEqual(pick(self.LONG, cloud_alias="runpod", ask=lambda t: "chat")[0], "assist")
        self.assertEqual(pick(self.LONG, cloud_alias="runpod", ask=lambda t: "banana")[0], "assist")

    def test_a_failing_pod_call_falls_back_to_the_rules(self):
        self.assertEqual(pick(self.LONG, cloud_alias="runpod", ask=lambda t: 1 / 0)[0], "assist")


class FallbackOrder(unittest.TestCase):
    def test_tasks_first(self):
        self.assertEqual(model_router.cloud_fallback_order(), ("tasks", "coder", "mentor"))
        self.assertEqual(llm.LOCAL_CASCADE_MODELS, ("tasks", "coder", "mentor"))

    def test_a_loaded_model_goes_first(self):
        self.assertEqual(model_router.cloud_fallback_order({"coder"}), ("coder", "tasks", "mentor"))
        self.assertEqual(model_router.cloud_fallback_order({"mentor", "assist"}), ("mentor", "tasks", "coder"))


class Http(unittest.TestCase):
    """Real server.Handler -> fake llama-swap (installed: assist, coder; loaded: assist)."""

    @classmethod
    def setUpClass(cls):
        cls.fake = fake_llama_swap.serve(0, 8192)
        cls.fake_port = cls.fake.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.fake.shutdown()
        cls.fake.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (server.UPSTREAM_PORT, server.DATA_DIR, dict(server.SETTINGS))
        server.UPSTREAM_PORT = self.fake_port
        server.DATA_DIR = self.tmp.name
        server.SETTINGS["embedding_model"] = ""
        server.SETTINGS["mcp_auto_tools"] = False
        server.SETTINGS.pop("model_router_enabled", None)
        server.SETTINGS.pop("model_router_cloud", None)
        server._ROUTER_CACHE.clear()
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        server.UPSTREAM_PORT, server.DATA_DIR, settings = self.saved
        server.SETTINGS.clear()
        server.SETTINGS.update(settings)
        server._ROUTER_CACHE.clear()
        self.tmp.cleanup()

    def chat(self, text, model="auto"):
        body = {"model": model, "stream": True, "messages": [{"role": "user", "content": text}]}
        request = urllib.request.Request(self.base + "/v1/chat/completions", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=20) as resp:
            resp.read()
            return resp.status

    def upstream_model(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.fake_port}/_last", timeout=5) as r:
            return json.loads(r.read())["chat"]["model"]

    def models(self):
        with urllib.request.urlopen(self.base + "/v1/models", timeout=10) as r:
            return [row["id"] for row in json.loads(r.read())["data"]]

    def test_auto_is_offered_in_the_model_list(self):
        self.assertEqual(self.models(), ["auto", "assist", "coder"])

    def test_auto_is_hidden_when_the_router_is_off(self):
        server.SETTINGS["model_router_enabled"] = False
        self.assertEqual(self.models(), ["assist", "coder"])

    def test_auto_sends_code_to_coder(self):
        self.assertEqual(self.chat("fix the bug in this function"), 200)
        self.assertEqual(self.upstream_model(), "coder")

    def test_auto_sends_plain_chat_to_the_loaded_general_model(self):
        self.assertEqual(self.chat("why is the sky blue?"), 200)
        self.assertEqual(self.upstream_model(), "assist")

    def test_auto_uses_what_is_installed_when_tasks_is_missing(self):
        self.assertEqual(self.chat("give me a checklist for moving house"), 200)
        self.assertEqual(self.upstream_model(), "assist")   # tasks is not installed on the fake

    def test_an_explicit_model_is_never_rerouted(self):
        self.assertEqual(self.chat("fix the bug in this function", model="assist"), 200)
        self.assertEqual(self.upstream_model(), "assist")

    def test_router_error_still_answers_with_the_default_model(self):
        saved = model_router.pick
        model_router.pick = lambda *a, **k: 1 / 0
        server.SETTINGS["llm_model"] = "coder"
        try:
            self.assertEqual(self.chat("hello"), 200)
            self.assertEqual(self.upstream_model(), "coder")
        finally:
            model_router.pick = saved

    def test_cloud_routing_is_off_unless_switched_on(self):
        self.assertIsNone(server._cloud_pod_alias())

    def test_cloud_routing_needs_the_switch_and_an_online_pod(self):
        saved = (server._upstream_json, server.cloud_llm.swap_cloud_aliases)
        server.cloud_llm.swap_cloud_aliases = lambda: ("runpod",)
        asked = []
        try:
            server._upstream_json = lambda method, path, payload=None, timeout=3.0: asked.append(path) or {"online": True}
            self.assertIsNone(server._cloud_pod_alias())          # switch off: the pod is not even asked
            self.assertEqual(asked, [])
            server.SETTINGS["model_router_cloud"] = True
            self.assertEqual(server._cloud_pod_alias(), "runpod")
            self.assertEqual(asked, ["/upstream/runpod/pod"])
            server._ROUTER_CACHE.clear()
            server._upstream_json = lambda *a, **k: {"online": False}
            self.assertIsNone(server._cloud_pod_alias())          # switch on, pod offline
            server._ROUTER_CACHE.clear()
            server._upstream_json = lambda *a, **k: None           # bridge not answering
            self.assertIsNone(server._cloud_pod_alias())
        finally:
            server._upstream_json, server.cloud_llm.swap_cloud_aliases = saved


if __name__ == "__main__":
    unittest.main()
