"""Learning harness: verification gate, learn-and-purge lifecycle, store retrieval, live stream."""
import json
import pathlib
import sys
import tempfile
import time
import unittest

ATLAS_DIR = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import learn_gate
import learn_harness
from learn_store import LearnStore

TOOL_TEXT = "llama-swap listens on 127.0.0.1:8080 and the bridge.py process listens on port 8001."
TOOLS = [{"tool": "atlas-commander__read_workspace_file", "ok": True, "text": TOOL_TEXT, "error": ""}]
GOOD = {"kind": "fact", "statement": "llama-swap listens on 127.0.0.1:8080.", "tags": ["ports"],
        "evidence": {"type": "tool_quote", "quote": "llama-swap listens on 127.0.0.1:8080"}}


class GateTests(unittest.TestCase):
    def reason(self, cand, **kw):
        return learn_gate.verify(cand, tool_outputs=kw.pop("tools", TOOLS), **kw)

    def test_grounded_quote_passes(self):
        v = self.reason(GOOD)
        self.assertTrue(v["ok"], v)
        self.assertEqual(v["verified_by"], ["schema", "speculation", "evidence", "grounding"])

    def test_quote_not_in_tool_output_is_rejected(self):
        cand = {**GOOD, "evidence": {"type": "tool_quote", "quote": "llama-swap listens on 127.0.0.1:9999"}}
        self.assertEqual(self.reason(cand)["reason"], "evidence")

    def test_quote_from_failed_tool_is_rejected(self):
        self.assertEqual(self.reason(GOOD, tools=[{**TOOLS[0], "ok": False}])["reason"], "evidence")

    def test_invented_specific_is_rejected(self):
        cand = {**GOOD, "statement": "llama-swap listens on 127.0.0.1:8080 and restarts every 30 seconds."}
        v = self.reason(cand)
        self.assertEqual(v["reason"], "grounding")
        self.assertIn("30", v["checks"][-1]["detail"])

    def test_hedged_statement_is_rejected(self):
        cand = {**GOOD, "statement": "llama-swap probably listens on 127.0.0.1:8080."}
        self.assertEqual(self.reason(cand)["reason"], "speculation")

    def test_no_evidence_is_rejected_in_strict(self):
        cand = {**GOOD, "evidence": {"type": "none"}}
        self.assertEqual(self.reason(cand)["reason"], "evidence")
        self.assertEqual(self.reason({"kind": "fact"})["reason"], "schema")

    def test_expr_evidence(self):
        ok = {"kind": "fact", "statement": "17 times 23 equals 391.", "evidence": {"type": "expr", "expr": "17 * 23 == 391"}}
        self.assertTrue(self.reason(ok)["ok"])
        self.assertEqual(self.reason({**ok, "evidence": {"type": "expr", "expr": "17 * 23 == 390"}})["reason"], "evidence")
        for bad in ("__import__('os').system('x')", "open('x')", "(1).__class__", "9 ** 9 ** 9", "'a' * 10 == 'x'", "x == 1"):
            self.assertFalse(learn_gate.check_expr(bad)[0], bad)

    def test_cross_model_refutation_blocks_a_grounded_candidate(self):
        verifiers = [("m1", lambda p: '{"verdict": "supported"}'), ("m2", lambda p: 'Sure: {"verdict":"refuted"}')]
        v = self.reason(GOOD, verifiers=verifiers)
        self.assertEqual(v["reason"], "cross_model")

    def test_quorum_policy_needs_two_supporters(self):
        cand = {**GOOD, "evidence": {"type": "none"}}
        yes = ("y", lambda p: '{"verdict": "supported"}')
        self.assertFalse(self.reason(cand, policy="quorum", verifiers=[yes])["ok"])
        self.assertTrue(self.reason(cand, policy="quorum", verifiers=[yes, yes])["ok"])
        self.assertFalse(self.reason(cand, policy="strict", verifiers=[yes, yes])["ok"])

    def test_verifier_sees_no_reasoning(self):
        seen = []
        self.reason(GOOD, verifiers=[("v", lambda p: seen.append(p) or '{"verdict": "supported"}')])
        self.assertIn(GOOD["statement"], seen[0])
        self.assertIn(GOOD["evidence"]["quote"], seen[0])


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(pathlib.Path(self.tmp.name) / "learning.sqlite3")
        self.store = LearnStore(self.db_path)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.store.close)

    def harness(self, distill):
        return learn_harness.LearningHarness(self.store, distill_fn=distill, start_worker=False)

    def run_turn(self, h, reasoning="SECRET-RAW-THOUGHT about ports", trace="t1"):
        h.begin(trace, "coder", "which port does llama-swap use?", "code")
        h.thinking(trace, reasoning)
        events = [{"tool": TOOLS[0]["tool"], "status": "VERIFIED", "result": {"stdout": TOOL_TEXT}}]
        h.finish(trace, answer="It uses 8080.", tool_events=events, ok=True, latency_ms=120)
        tid, t = h._queue.get_nowait()
        h.process(tid, t)
        return t

    def test_learn_then_purge(self):
        bogus = {"kind": "fact", "statement": "llama-swap listens on port 4242.", "evidence": {"type": "tool_quote", "quote": "llama-swap listens on port 4242"}}
        h = self.harness(lambda model, prompt: json.dumps({"candidates": [GOOD, bogus]}))
        t = self.run_turn(h)
        self.assertEqual(t, {}, "raw trace must be emptied")
        types = [e["type"] for e in h.bus.snapshot()]
        for needed in ("trace.open", "thinking.delta", "outcome", "distill.candidates", "verify.check", "commit", "reject", "purge"):
            self.assertIn(needed, types)
        self.assertLess(types.index("commit"), types.index("purge"))
        # the raw reasoning is gone from the stream buffer, from RAM and was never on disk
        self.assertNotIn("SECRET-RAW-THOUGHT", json.dumps(h.bus.snapshot()))
        self.assertEqual(h.status()["open_traces"], 0)
        self.store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        on_disk = b"".join(p.read_bytes() for p in pathlib.Path(self.tmp.name).iterdir())
        self.assertNotIn(b"SECRET-RAW-THOUGHT", on_disk)
        purge = next(e for e in h.bus.snapshot() if e["type"] == "purge")
        self.assertEqual((purge["committed"], purge["rejected"]), (1, 1))
        self.assertEqual(len(purge["trace_sha256"]), 64)
        self.assertEqual(self.store.stats()["knowledge"], 1)

    def test_sibling_models_get_the_knowledge(self):
        h = self.harness(lambda model, prompt: json.dumps({"candidates": [GOOD]}))
        self.run_turn(h)
        block = h.context_for("What port is llama-swap on?", model="cloud:gemini")
        self.assertIn("llama-swap listens on 127.0.0.1:8080.", block)
        self.assertEqual(h.context_for("how do I bake bread"), "")
        self.assertEqual(h.bus.snapshot()[-1]["type"], "inject")

    def test_bad_distiller_output_still_purges(self):
        def broken(model, prompt):
            raise RuntimeError("model down")
        h = self.harness(broken)
        self.run_turn(h)
        self.assertEqual(h.bus.snapshot()[-1]["type"], "purge")
        self.assertEqual(self.store.stats()["knowledge"], 0)
        h2 = self.harness(lambda m, p: "not json at all")
        self.run_turn(h2, trace="t2")
        self.assertEqual(self.store.stats()["knowledge"], 0)

    def test_harness_learns_from_measured_outcomes(self):
        for _ in range(6):
            self.store.record_model("code", "assist", False, 900)
            self.store.record_model("code", "coder", True, 400)
        self.assertEqual(self.store.rank_models("code", ["assist", "tasks", "coder"]), ["coder", "tasks", "assist"])
        for _ in range(3):
            self.store.record_tool("browser__open", False, "timeout after 60 s")
        h = self.harness(None)
        self.assertIn("browser__open failed its last 3 calls: timeout after 60 s", h.context_for("open the page"))
        self.store.record_tool("browser__open", True)
        self.assertEqual(h.context_for("open the page"), "")

    def test_duplicate_confirms_instead_of_duplicating(self):
        a = self.store.commit("fact", "Port 8080 is llama-swap.", [], ["schema"], "x")
        b = self.store.commit("fact", "port 8080  is llama-swap.", [], ["schema"], "x")
        self.assertEqual((a[1], b[1], a[0]), (True, False, b[0]))
        self.assertTrue(self.store.retire(a[0]))
        self.assertEqual(self.store.search("llama-swap port"), [])

    def test_retrieval_is_fast(self):
        for i in range(3000):
            self.store.commit("fact", f"Service number {i} uses setting alpha{i} for queue beta{i}.", ["svc"], ["schema"], "x")
        t0 = time.perf_counter()
        for _ in range(50):
            hits = self.store.search("which setting does service alpha1234 use", touch=False)
        per_call_ms = (time.perf_counter() - t0) * 1000 / 50
        self.assertTrue(hits)
        self.assertLess(per_call_ms, 50, f"search took {per_call_ms:.2f} ms")

    def test_sse_tee_copies_reasoning(self):
        h = self.harness(None)
        h.begin("raw", "assist", "hi")
        tee = learn_harness.SseTee(h, "raw")
        tee.feed(b'data: {"choices":[{"delta":{"reasoning_content":"thi')
        tee.feed(b'nk"}}]}\n\ndata: {"choices":[{"delta":{"content":"Hello"}}]}\n\ndata: [DONE]\n\n')
        self.assertEqual("".join(tee.answer), "Hello")
        self.assertEqual([e["text"] for e in h.bus.snapshot() if e["type"] == "thinking.delta"], ["think"])


if __name__ == "__main__":
    unittest.main()
