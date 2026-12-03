import no_real_keys  # noqa: F401  (isolate cloud env before importing cloud_llm)
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

DATA_TMP = tempfile.mkdtemp(prefix="atlas-conductor-test-")
os.environ.setdefault("ATLAS_DATA_DIR", DATA_TMP)
os.environ.setdefault("ATLAS_OBSERVABILITY_DB", os.path.join(DATA_TMP, "obs.sqlite3"))

ATLAS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src-tauri", "resources", "atlas"))
if ATLAS_DIR not in sys.path:
    sys.path.insert(0, ATLAS_DIR)

import cloud_llm
import compute_peers as CP
import config
import ctx_sync
import llm
import memory_sync


class _FakeResp:
    def __init__(self, body: dict):
        self._raw = json.dumps(body).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _git_cmd(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "safe.directory=*", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Atlas Test",
            "GIT_AUTHOR_EMAIL": "test@atlas.local",
            "GIT_COMMITTER_NAME": "Atlas Test",
            "GIT_COMMITTER_EMAIL": "test@atlas.local",
        },
    )


class ConductorMeshAndSyncTests(unittest.TestCase):
    def setUp(self):
        CP.reset_peer_health()
        cloud_llm.reset_health()
        self._old_data_dir = os.environ.get("ATLAS_DATA_DIR")
        self._tmp = tempfile.mkdtemp(prefix="atlas-case-")
        os.environ["ATLAS_DATA_DIR"] = self._tmp
        self._old_host = config.SETTINGS.get("upstream_host")
        self._old_port = config.SETTINGS.get("upstream_port")
        self._old_fb = config.SETTINGS.get("llm_fallback_models")
        config.SETTINGS["upstream_host"] = "127.0.0.1"
        config.SETTINGS["upstream_port"] = 18080
        config.SETTINGS.pop("llm_fallback_models", None)

    def tearDown(self):
        CP.reset_peer_health()
        cloud_llm.reset_health()
        if self._old_data_dir is not None:
            os.environ["ATLAS_DATA_DIR"] = self._old_data_dir
        else:
            os.environ.pop("ATLAS_DATA_DIR", None)
        if self._old_host is not None:
            config.SETTINGS["upstream_host"] = self._old_host
        if self._old_port is not None:
            config.SETTINGS["upstream_port"] = self._old_port
        if self._old_fb is not None:
            config.SETTINGS["llm_fallback_models"] = self._old_fb
        else:
            config.SETTINGS.pop("llm_fallback_models", None)

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_tailscale_cgnat_peer_accepted_while_public_ip_rejected(self):
        self.assertEqual(CP.parse_url("http://100.64.0.15:8080"), ("100.64.0.15", 8080, ""))
        self.assertEqual(CP.parse_url("100.64.0.1:9000"), ("100.64.0.1", 9000, ""))
        # Outside 100.64.0.0/10 (e.g. 100.128.0.1 is public space) must still be blocked by default.
        self.assertTrue(CP.parse_url("http://100.128.0.1:8080")[2])
        self.assertTrue(CP.parse_url("http://8.8.8.8:8080")[2])

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_shared_peer_failure_falls_back_to_local_swap_and_cools_down_peer(self):
        with open(os.path.join(self._tmp, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({
                "compute_peers": [{
                    "name": "Laptop",
                    "url": "http://100.64.0.20:8080",
                    "models": ["coder"],
                    "share": True,
                }]
            }, f)

        seen_urls = []

        def fake_urlopen(req, timeout=None):
            seen_urls.append(req.full_url)
            if "100.64.0.20:8080" in req.full_url:
                raise urllib.error.URLError("peer unreachable")
            return _FakeResp({"choices": [{"message": {"content": "local-ok:coder"}}]})

        with patch.object(llm, "_urlopen", side_effect=fake_urlopen):
            ans = llm.call_llm("ping", model="coder", timeout=2)

        self.assertEqual(ans, "local-ok:coder")
        self.assertEqual(len(seen_urls), 2)
        self.assertIn("100.64.0.20:8080", seen_urls[0])
        self.assertIn("127.0.0.1:18080", seen_urls[1])
        self.assertFalse(CP.peer_healthy("100.64.0.20", 8080))
        self.assertEqual(CP.route("coder"), (None, None, None))

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_cloud_multi_key_pool_rotates_on_429_without_leaking_keys(self):
        keys_file = os.path.join(self._tmp, "cloud_keys.json")
        old_keys_env = os.environ.get("ATLAS_CLOUD_KEYS_FILE")
        old_cloud_on = os.environ.get("ATLAS_CLOUD_SWARM")
        os.environ["ATLAS_CLOUD_KEYS_FILE"] = keys_file
        os.environ["ATLAS_CLOUD_SWARM"] = "1"
        seen_auth: list[str] = []

        class _FakeOpener:
            def open(self, req, timeout=None):
                auth = req.get_header("Authorization") or req.headers.get("Authorization") or ""
                seen_auth.append(auth)
                if auth == "Bearer key-rate-limited":
                    raise urllib.error.HTTPError(
                        req.full_url, 429, "Too Many Requests", {},
                        io.BytesIO(b'{"error":{"message":"rate limit reached"}}'),
                    )
                if auth == "Bearer key-live-2":
                    return _FakeResp({"choices": [{"message": {"content": "cloud rotated ok"}}]})
                raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))

        try:
            cloud_llm.save_keys({
                "cloud_enabled": True,
                "providers": {
                    "groq": {
                        "enabled": True,
                        "api_key": "key-rate-limited, key-live-2",
                        "url": "http://127.0.0.1:18080/cloud/chat",
                    }
                },
            })
            view = cloud_llm.keys_view()
            groq_row = next(p for p in view["providers"] if p["id"] == "groq")
            self.assertEqual(groq_row["key_count"], 2)
            self.assertIn("(+1)", groq_row["key_hint"])
            self.assertNotIn("key-live-2", json.dumps(view))

            with patch.object(cloud_llm, "_opener", return_value=_FakeOpener()):
                reply = cloud_llm.call("groq", "hello", timeout=5)
                self.assertEqual(reply, "cloud rotated ok")
                self.assertEqual(seen_auth, ["Bearer key-rate-limited", "Bearer key-live-2"])

                # Next call starts directly on key-live-2 because key-rate-limited is in cooldown.
                seen_auth.clear()
                self.assertEqual(cloud_llm.call("groq", "hello again", timeout=5), "cloud rotated ok")
                self.assertEqual(seen_auth, ["Bearer key-live-2"])
        finally:
            if old_keys_env is None:
                os.environ.pop("ATLAS_CLOUD_KEYS_FILE", None)
            else:
                os.environ["ATLAS_CLOUD_KEYS_FILE"] = old_keys_env
            if old_cloud_on is None:
                os.environ.pop("ATLAS_CLOUD_SWARM", None)
            else:
                os.environ["ATLAS_CLOUD_SWARM"] = old_cloud_on

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_llm_multi_tier_fallback_chain_recovers_from_cloud_and_broken_tier(self):
        old_cloud_on = os.environ.get("ATLAS_CLOUD_SWARM")
        os.environ["ATLAS_CLOUD_SWARM"] = "0"  # force cloud:auto to fail immediately
        tried_models: list[str] = []

        def fake_urlopen(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            model = payload.get("model", "")
            tried_models.append(model)
            if model == "tasks":
                raise urllib.error.HTTPError(req.full_url, 503, "Runpod sleeping", {}, io.BytesIO(b"pod stopped"))
            return _FakeResp({"choices": [{"message": {"content": f"local-ok:{model}"}}]})

        try:
            with patch.object(llm, "_urlopen", side_effect=fake_urlopen):
                ans = llm.call_llm(
                    "solve task",
                    model="cloud:auto",
                    fallback_models=["tasks", "coder"],
                    timeout=3,
                )
            self.assertEqual(ans, "local-ok:coder")
            self.assertEqual(tried_models, ["tasks", "coder"])
        finally:
            if old_cloud_on is None:
                os.environ.pop("ATLAS_CLOUD_SWARM", None)
            else:
                os.environ["ATLAS_CLOUD_SWARM"] = old_cloud_on

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_memory_sync_reconciles_drift_and_rescues_wip_without_switching_branch(self):
        repo = tempfile.mkdtemp(prefix="atlas-mem-repo-")
        _git_cmd(repo, "init", "-b", "main")

        Path(repo, "README.md").write_text("# Test\n", encoding="utf-8")
        Path(repo, "HANDOFF.md").write_bytes(
            b"# Handoff\x00\nUse atlas-commander__test_suite_list and `ClaudeContextMonitor/Program.cs`.\n"
        )
        dup_sec = "## Canonical Paths\n- Path A\n\n"
        Path(repo, "AGENTS.md").write_text("# Agents\n\n" + dup_sec + dup_sec, encoding="utf-8")
        _git_cmd(repo, "add", "-A")
        _git_cmd(repo, "commit", "-m", "init")

        # Create dirty uncommitted tracked + untracked changes
        Path(repo, "README.md").write_text("# Test Updated Uncommitted\n", encoding="utf-8")
        Path(repo, "untracked_feature.py").write_text("VALUE = 42\n", encoding="utf-8")

        # 1. Read-only scan detects dirty worktree + memory issues without altering files
        scan_out = memory_sync.run(repo_root=repo, data_dir=self._tmp, project="atlas", mode="scan")
        self.assertTrue(scan_out["ok"])
        self.assertEqual(scan_out["scan"]["dirty_count"], 1)
        kinds = {f["kind"] for f in scan_out["memories"]["findings"]}
        self.assertEqual(kinds, {"encoding", "duplicate_section", "stale_tool", "missing_path"})
        self.assertIn(b"\x00", Path(repo, "HANDOFF.md").read_bytes())

        # 2. Full run rescues WIP onto rescue/* branch AND reconciles memory files
        full_out = memory_sync.run(repo_root=repo, data_dir=self._tmp, project="atlas", mode="full")
        self.assertTrue(full_out["ok"])
        self.assertEqual(len(full_out["rescue"]["rescued"]), 1)
        rescue_branch = full_out["rescue"]["rescued"][0]["branch"]
        self.assertTrue(rescue_branch.startswith("rescue/"))

        # Active branch is STILL main and working files are untouched
        cur_branch = _git_cmd(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        self.assertEqual(cur_branch, "main")
        self.assertEqual(Path(repo, "untracked_feature.py").read_text(encoding="utf-8"), "VALUE = 42\n")

        # Rescue branch commit holds the untracked file snapshot
        rescued_file = _git_cmd(repo, "show", f"{rescue_branch}:untracked_feature.py").stdout
        self.assertEqual(rescued_file, "VALUE = 42\n")

        # Memory files are cleaned and logged to ctx_sync + SYNC_REPORT.md
        fixed_handoff = Path(repo, "HANDOFF.md").read_bytes()
        self.assertNotIn(b"\x00", fixed_handoff)
        self.assertIn(b"test_suite__test_suite_list", fixed_handoff)
        fixed_agents = Path(repo, "AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(fixed_agents.count("## Canonical Paths"), 1)
        self.assertTrue(Path(self._tmp, ".atlas", "SYNC_REPORT.md").is_file())
        notes = ctx_sync.read_log(self._tmp, "atlas")
        self.assertTrue(any(n["source"] == "memory-sync" for n in notes))

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_sync_panel_ui_and_routes_wired(self):
        html = Path(ATLAS_DIR, "index.html").read_text(encoding="utf-8")
        for needle in ('id="syncScanBtn"', 'id="syncReconcileBtn"', 'id="syncRescueBtn"', '"/api/sync/scan"', '"/api/sync/run"'):
            self.assertIn(needle, html)

    @unittest.skip("needs a closed-source module that the public build replaces with a stand-in")
    def test_server_cloud_chat_cascades_to_tasks_then_coder(self):
        import server

        tried_local: list[str] = []

        class _FakeHTTPConn:
            def __init__(self, host, port, timeout=45):
                self._model = ""

            def request(self, method, path, body=None, headers=None):
                self._model = json.loads(body.decode("utf-8")).get("model", "")
                tried_local.append(self._model)

            def getresponse(self):
                model = self._model

                class _R:
                    status = 503 if model == "tasks" else 200

                    def read(self_inner):
                        if model == "tasks":
                            return b"tasks busy"
                        return json.dumps({"choices": [{"message": {"content": f"cascade:{model}"}}]}).encode("utf-8")

                return _R()

            def close(self):
                pass

        with patch.object(cloud_llm, "chat_completion", side_effect=cloud_llm.CloudError("quota exceeded", 429)), \
             patch("http.client.HTTPConnection", _FakeHTTPConn):
            dummy = object.__new__(server.Handler)
            comp, label = dummy._cascade_cloud_chat({
                "model": "cloud:gemini",
                "messages": [{"role": "user", "content": "hi"}],
            })
        self.assertEqual(comp["choices"][0]["message"]["content"], "cascade:coder")
        self.assertEqual(label, "Local Fallback (coder)")
        self.assertEqual([m for m in tried_local if m], ["tasks", "coder"])


if __name__ == "__main__":
    unittest.main()
