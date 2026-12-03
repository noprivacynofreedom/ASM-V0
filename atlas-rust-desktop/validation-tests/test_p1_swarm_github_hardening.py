"""P1.1-P1.3 regression tests: coding-swarm host-exec gate, tsc/rust/smoke fixes, github_mcp hardening."""
import unittest
raise unittest.SkipTest("needs a file that is not part of the public build")
import importlib.util, os, subprocess, sys, tempfile, unittest, urllib.request
from pathlib import Path
from unittest import mock

ATLAS_DIR = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
sys.path.insert(0, str(ATLAS_DIR))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m


SW = _load("swarm_p1_test", ATLAS_DIR / "agents" / "atlas_coding_swarm.py")


class CodingSwarmFixes(unittest.TestCase):
    def test_tester_role_generates(self):
        seen = []
        def fake(request, plan, task, paths, model):
            seen.append(task["role"]); return [{"path": f"{task['role']}.py", "content": "x=1"}]
        plan = {"tasks": [{"role": "coder"}, {"role": "tester"}]}
        with mock.patch.object(SW, "_generate_one_task", fake), mock.patch.object(SW, "_validate_files", lambda f: None):
            SW.generate_project("r", plan)
        self.assertIn("tester", seen)

    def test_scrubbed_env_drops_secrets(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "x", "MY_API_KEY": "y", "PATH_OK": "1"}):
            env = SW._scrubbed_env()
        self.assertNotIn("GITHUB_TOKEN", env); self.assertNotIn("MY_API_KEY", env); self.assertIn("PATH_OK", env)

    def test_scrubbed_env_drops_well_known_credential_names(self):
        creds = {"AZURE_STORAGE_KEY": "k", "AWS_ACCESS_KEY_ID": "k", "AZURE_STORAGE_CONNECTION_STRING": "c",
                 "SENTRY_DSN": "d", "DATABASE_URL": "u", "SSH_KEYS": "s"}
        keep = {"PATH": "p", "SYSTEMROOT": "s", "TEMP": "t", "KEYBOARD_LAYOUT": "us", "MONKEY": "m"}
        with mock.patch.dict(os.environ, {**creds, **keep}):
            env = SW._scrubbed_env()
        self.assertFalse(set(creds) & set(env), set(creds) & set(env))
        self.assertTrue(set(keep) <= set(env), set(keep) - set(env))

    def test_tsc_project_config_keeps_allowjs(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(SW.shutil, "which", lambda n: n), \
                mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            (Path(td) / "a.ts").write_text("let a=1"); (Path(td) / "tsconfig.json").write_text("{}")
            SW.smoke_check(td)
            with_cfg = [c.args[0] for c in run.call_args_list if c.args[0][0] == "tsc"][0]
            (Path(td) / "tsconfig.json").unlink(); run.reset_mock()
            SW.smoke_check(td)
            bare = [c.args[0] for c in run.call_args_list if c.args[0][0] == "tsc"][0]
        self.assertNotIn("--allowJs", with_cfg); self.assertIn("--noEmit", with_cfg)
        self.assertIn("--allowJs", bare); self.assertIn("--noEmit", bare)

    def test_run_allowed_tests_uses_scrubbed_env(self):
        profile = next(iter(SW.ALLOWED_COMMANDS))
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"GITHUB_TOKEN": "x"}), \
                mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            SW.run_allowed_tests(td, profile)
        self.assertNotIn("GITHUB_TOKEN", run.call_args.kwargs["env"])

    def _session(self, smoke_ok=True, autorun="0", profile=None):
        calls = []
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"ATLAS_SWARM_AUTORUN_TESTS": autorun}), \
                mock.patch.object(SW, "plan_task", lambda r, m: {"project_name": "p"}), \
                mock.patch.object(SW, "generate_project", lambda r, p, m: {"files": []}), \
                mock.patch.object(SW, "_write_files", lambda *a: {"workspace": td, "files": ["t.py"]}), \
                mock.patch.object(SW, "smoke_check", lambda w: {"ok": smoke_ok, "checked": [], "errors": []}), \
                mock.patch.object(SW, "_detect_test_profile", lambda f: "pytest"), \
                mock.patch.object(SW, "_model", lambda *a, **k: "{}"), \
                mock.patch.object(SW, "_json_from_model", lambda r: {"approved": True}), \
                mock.patch.object(SW, "repair_project", lambda *a, **k: calls.append(a) or {"history": [{"passed": True}]}):
            out = SW.run_coding_session("req", td, test_profile=profile)
        return out, calls

    def test_no_autorun_by_default(self):
        out, calls = self._session()
        self.assertEqual(calls, []); self.assertTrue(out["tests_skipped_needs_approval"])

    def test_autorun_needs_opt_in_and_smoke(self):
        _, calls = self._session(autorun="1"); self.assertEqual(len(calls), 1)
        _, calls = self._session(autorun="1", smoke_ok=False); self.assertEqual(calls, [])

    def test_explicit_profile_runs(self):
        _, calls = self._session(profile="pytest"); self.assertEqual(len(calls), 1)

    def test_tsc_uses_tsconfig(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(SW.shutil, "which", lambda n: n), \
                mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            (Path(td) / "a.ts").write_text("let a=1"); (Path(td) / "tsconfig.json").write_text("{}")
            SW.smoke_check(td)
        tsc = [c.args[0] for c in run.call_args_list if c.args[0][0] == "tsc"][0]
        self.assertIn("-p", tsc); self.assertNotIn(str(Path(td) / "a.ts"), tsc)

    def test_tsc_solution_config_reports_referenced_projects_unverified(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(SW.shutil, "which", lambda n: n if n == "tsc" else None), \
                mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            root = Path(td)
            (root / "tsconfig.json").write_text('{"files": [], "references": [{"path": "./app"}, {"path": "lib/tsconfig.json"}]}')
            for d in ("app", "lib", "shared"):
                (root / d).mkdir(); (root / d / "x.ts").write_text("let a=1")
            # a referenced project can include files outside its own folder
            (root / "app" / "tsconfig.json").write_text('{"include": ["./**/*.ts", "../shared/x.ts"]}')
            r = SW.smoke_check(td)
        ts_unverified = [u for u in r["unverified"] if u["check"] == "ts"]
        self.assertEqual(len(ts_unverified), 1, r["unverified"])
        names = {Path(f).parent.name for f in ts_unverified[0]["files"]}
        self.assertEqual(names, {"app", "lib", "shared"})  # shared/x.ts is pulled in by app, so it is unverified too

    def test_tsc_plain_config_has_no_ts_unverified(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(SW.shutil, "which", lambda n: n if n == "tsc" else None), \
                mock.patch.object(subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            (Path(td) / "a.ts").write_text("let a=1"); (Path(td) / "tsconfig.json").write_text('{"compilerOptions": {}}')
            r = SW.smoke_check(td)
        self.assertFalse([u for u in r["unverified"] if u["check"] == "ts"])

    def test_cargo_rs_reported_unverified(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(SW.shutil, "which", lambda n: n if n == "rustc" else None):
            (Path(td) / "Cargo.toml").write_text("[package]"); (Path(td) / "lib.rs").write_text("fn a(){}")
            r = SW.smoke_check(td)
        self.assertNotIn("rust:rustc-parse", r["checked"]); self.assertTrue(r["unverified"])


class GithubMcpHardening(unittest.TestCase):
    def test_http_api_rejected(self):
        with mock.patch.dict(os.environ, {"ATLAS_GITHUB_API": "http://evil.example"}):
            with self.assertRaises(RuntimeError):
                _load("gh_bad", ATLAS_DIR / "github_mcp.py")

    def test_loopback_http_ok_and_redirect_blocked(self):
        with mock.patch.dict(os.environ, {"ATLAS_GITHUB_API": "http://127.0.0.1:9"}):
            gh = _load("gh_ok", ATLAS_DIR / "github_mcp.py")
        self.assertIsNone(gh._NoRedirect().redirect_request(None, None, 302, "", {}, "http://x"))

    def test_gh_token_scoped_to_host(self):
        gh = _load("gh_host", ATLAS_DIR / "github_mcp.py"); gh._TOKEN = None
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "", "GH_TOKEN": ""}), \
                mock.patch.object(gh.shutil, "which", lambda n: "gh"), mock.patch.object(gh.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="tok\n"); gh.token()
        self.assertEqual(run.call_args.args[0][-2:], ["--hostname", "github.com"])  # gh's login host, not api.

    def test_gh_token_enterprise_host_kept(self):
        with mock.patch.dict(os.environ, {"ATLAS_GITHUB_API": "https://ghe.example.com/api/v3"}):
            gh = _load("gh_ghe", ATLAS_DIR / "github_mcp.py")
        gh._TOKEN = None
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "", "GH_TOKEN": ""}), \
                mock.patch.object(gh.shutil, "which", lambda n: "gh"), mock.patch.object(gh.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout="tok\n"); gh.token()
        self.assertEqual(run.call_args.args[0][-2:], ["--hostname", "ghe.example.com"])

    def test_write_timeout_is_uncertain(self):
        gh = _load("gh_to", ATLAS_DIR / "github_mcp.py"); gh._TOKEN = "t"
        with mock.patch.object(gh._OPENER, "open", side_effect=TimeoutError()):
            with self.assertRaisesRegex(RuntimeError, "UNCERTAIN"):
                gh.api("POST", "/x", {})


if __name__ == "__main__":
    unittest.main()
