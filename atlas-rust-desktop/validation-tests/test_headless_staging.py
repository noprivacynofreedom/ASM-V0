"""Night dev staging push (headless_dev.push_to_staging). Off by default. When on, ONE branch is pushed:
the finished package to staging/night/<package id>, with a draft pull request. Never another branch,
never a force push, never a merge. No network: the "GitHub" here is a bare folder and the API is a fake."""
import unittest
raise unittest.SkipTest("needs a closed-source module that the public build replaces with a stand-in")
import json
import os
import shlex
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import test_headless_dev as T  # module import only: importing its classes by name would run them twice

HD, git = T.HD, T.git
ID = "20261201-1"
GOOD_PUSH = ["push", "https://github.com/me/app.git", f"atlas-auto/{ID}:refs/heads/staging/night/{ID}"]


class PushRule(T.Base):
    def test_only_the_one_staging_push_is_allowed(self):
        box = self.box()
        HD._check_git(GOOD_PUSH, box)
        HD._check_git(["push", "git@github.com:me/app.git", GOOD_PUSH[2]], box)
        url, ref = GOOD_PUSH[1], GOOD_PUSH[2]
        bad = [
            ["push"], ["push", "origin", "main"], ["push", url], ["push", url, "main"],
            ["push", url, f"atlas-auto/{ID}:refs/heads/integration"],           # never integration
            ["push", url, f"atlas-auto/{ID}:refs/heads/release"],               # never release
            ["push", url, f"atlas-auto/{ID}:refs/heads/staging/night/other"],   # only its own id
            ["push", url, f"atlas-auto/{ID}:refs/heads/staging/night/20261201-2"],
            ["push", url, "+" + ref],                                           # "+" is a force push
            ["push", url, f":refs/heads/staging/night/{ID}"],                   # empty source deletes a branch
            ["push", url, f"main:refs/heads/staging/night/{ID}"],               # only a package branch
            ["push", "--force", url, ref], ["push", url, ref, "--force"], ["push", "-f", url, ref],
            ["push", "--delete", url, ref], ["push", "--mirror", url], ["push", "--all", url],
            ["push", url, ref, f"atlas-auto/{ID}:refs/heads/integration"],       # one refspec only
            ["push", "origin", ref], ["push", str(self.data), ref],             # a name or a folder is not GitHub
            ["push", "https://user:token@github.com/me/app.git", ref],          # no login inside the address
            ["push", "ext::sh -c evil", ref], ["push", "file:///tmp/x", ref],
        ]
        for args in bad:
            with self.subTest(args=args), self.assertRaises(HD.SafetyError):
                HD._check_git(args, box)

    def test_push_is_refused_outside_the_sandbox(self):
        repo = Path(self.tmp.name) / "user_repo"
        repo.mkdir()
        with self.assertRaises(HD.SafetyError):
            HD._check_git(GOOD_PUSH, repo)
        HD._check_git(["remote", "get-url", "origin"], repo)      # reading the address is allowed
        for args in (["remote", "get-url", "--push", "origin"], ["remote", "get-url", "upstream"], ["remote", "-v"]):
            with self.subTest(args=args), self.assertRaises(HD.SafetyError):
                HD._check_git(args, repo)

    def test_address_to_owner_and_name(self):
        for url in ("https://github.com/me/app.git", "https://github.com/me/app", "git@github.com:me/app.git",
                    "https://github.com/me/app/"):
            self.assertEqual(HD.remote_slug(url), "me/app", url)
        for url in ("", None, "origin", "/home/x/repo", "C:\\repo", "https://tok@github.com/me/app.git",
                    "https://github.com/me", "ext::sh", "file:///x/y/z", "http://github.com/me/app.git",
                    "https://gitlab.com/me/app.git", "git@gitlab.com:me/app.git", "https://github.com.evil.io/me/app",
                    "https://git.example.org/me/app.git"):
            self.assertEqual(HD.remote_slug(url), "", url)

    def test_only_the_supported_github_host_counts(self):
        with self.assertRaises(HD.SafetyError):
            HD._check_git(["push", "https://gitlab.com/me/app.git", GOOD_PUSH[2]], self.box())
        with mock.patch.dict("os.environ", {"ATLAS_GITHUB_API": "https://ghe.example.com/api/v3"}):
            self.assertEqual(HD.github_host(), "ghe.example.com")
            self.assertEqual(HD.remote_slug("https://ghe.example.com/me/app.git"), "me/app")
            self.assertEqual(HD.remote_slug("https://github.com/me/app.git"), "")   # push and pull request: one host
        with mock.patch.dict("os.environ", {"ATLAS_GITHUB_API": "https://api.github.com"}):
            self.assertEqual(HD.github_host(), "github.com")

    def test_no_program_may_ask_a_person_during_the_push(self):
        env = HD._unattended_env({"PATH": "/bin", "GIT_ASKPASS": "/usr/bin/some-dialog", "SSH_ASKPASS": "/usr/bin/x11-ask",
                                  "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"})
        self.assertEqual((env["GIT_TERMINAL_PROMPT"], env["GCM_INTERACTIVE"]), ("0", "never"))
        self.assertEqual((env["GIT_ASKPASS"], env["SSH_ASKPASS"]), ("echo", "echo"))
        self.assertEqual(env["GIT_SSH_COMMAND"], "ssh -oBatchMode=yes")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "3")
        added = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in (1, 2)}
        self.assertEqual(added, {"core.askPass": "echo", "push.followTags": "false"})
        self.assertEqual((env["GIT_CONFIG_KEY_0"], env["PATH"]), ("a.b", "/bin"))      # what was there stays
        own = HD._unattended_env({"GIT_SSH_COMMAND": "ssh -i ~/.ssh/work"})
        self.assertEqual(own["GIT_SSH_COMMAND"], "ssh -oBatchMode=yes -i ~/.ssh/work")

    def test_a_batch_mode_that_is_already_off_is_turned_on(self):
        """ssh keeps the first value of an option, so ours must come before any BatchMode in the user's command."""
        for given, want in (("ssh -oBatchMode=no", "ssh -oBatchMode=yes -oBatchMode=no"),
                            ('ssh -oBatchMode="no" -i k', 'ssh -oBatchMode=yes -oBatchMode="no" -i k'),
                            ('"C:/Program Files/ssh.exe" -o "batchmode no"', '"C:/Program Files/ssh.exe" -oBatchMode=yes -o "batchmode no"'),
                            ("SSH_AUTH_SOCK=/tmp/work-agent ssh -i k", "SSH_AUTH_SOCK=/tmp/work-agent ssh -oBatchMode=yes -i k"),
                            ('A="x y" B=2 /usr/bin/ssh -v', 'A="x y" B=2 /usr/bin/ssh -oBatchMode=yes -v'),
                            ("my-wrapper --fast", "my-wrapper --fast -oBatchMode=yes"),
                            ("", "ssh -oBatchMode=yes"), ("ssh", "ssh -oBatchMode=yes")):
            self.assertEqual(HD._unattended_env({"GIT_SSH_COMMAND": given})["GIT_SSH_COMMAND"], want)

    def test_a_wrapper_that_turns_batch_mode_off_stops_the_push(self):
        for given in ("env SSH_AUTH_SOCK=/tmp/a ssh -oBatchMode=no", 'my-wrapper -o "batchmode no"'):
            with self.assertRaisesRegex(RuntimeError, "BatchMode inside a wrapper"):
                HD._unattended_env({"GIT_SSH_COMMAND": given})

    @unittest.skipUnless(shutil.which("ssh"), "needs ssh")
    def test_ssh_itself_reads_batch_mode_as_on(self):
        for given in ('ssh -F /dev/null -oBatchMode="no"', "ssh -F /dev/null -o BatchMode=no", "ssh -F /dev/null -o 'batchmode no'"):
            cmd = HD._unattended_env({"GIT_SSH_COMMAND": given})["GIT_SSH_COMMAND"]
            out = subprocess.run(shlex.split(cmd) + ["-G", "example.invalid"], capture_output=True, text=True, timeout=20)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("batchmode yes", out.stdout.lower().splitlines(), cmd)

    def test_off_by_default_and_the_setting_is_a_plain_switch(self):
        self.assertIs(HD.DEFAULTS["push_staging"], False)
        self.assertIs(HD.load_settings()["push_staging"], False)
        self.assertIs(HD.save_settings({"push_staging": True})["settings"]["push_staging"], True)
        self.assertIs(HD.save_settings({"push_staging": "no"})["settings"]["push_staging"], False)


class DraftPullRequest(T.Base):
    META = {"id": ID, "title": "Add subtract", "files": ["a.py"], "verdict": "KEEP", "reviewer": "mentor",
            "base": "abcdef1234567890", "gates": [{"label": "All tests", "passed": True}]}

    def test_it_is_a_draft_into_the_default_branch_and_asks_for_a_review(self):
        calls = []

        def api(method, path, body=None, query=None):
            calls.append((method, path, body))
            if method == "GET":
                return {"default_branch": "integration"}
            if path.endswith("/pulls"):
                return {"number": 12, "html_url": "https://github.com/me/app/pull/12"}
            return {}
        fake = mock.Mock(api=api)
        with mock.patch.dict(sys.modules, {"github_mcp": fake}):
            url = HD._open_staging_pr("me/app", f"staging/night/{ID}", self.META)
        self.assertEqual(url, "https://github.com/me/app/pull/12")
        post = calls[1][2]
        self.assertEqual((calls[1][0], calls[1][1]), ("POST", "/repos/me/app/pulls"))
        self.assertIs(post["draft"], True)                        # GitHub does not merge a draft
        self.assertEqual((post["head"], post["base"]), (f"staging/night/{ID}", "integration"))
        self.assertIn("needs test and approval", post["title"])
        self.assertIn("Do not merge", post["body"])
        self.assertEqual(calls[2], ("POST", "/repos/me/app/issues/12/comments", {"body": "@coderabbitai review"}))
        self.assertFalse(any("merge" in path for _m, path, _b in calls))


@unittest.skipUnless(T.HAS_GIT, "git is not installed")
class NightWithStaging(T.Base):
    """A real night on a throwaway repo whose origin is a bare folder that stands in for GitHub."""
    run_night, stub_llm = T.FullNight.run_night, T.FullNight.stub_llm

    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.hub = Path(self.tmp.name) / "github.git"
        git("init", "-q", "--bare", str(self.hub), cwd=self.tmp.name)
        git("remote", "add", "origin", str(self.hub), cwd=self.repo)

    def hub_refs(self):
        return dict(reversed(line.split()) for line in git("show-ref", cwd=self.hub).splitlines()) if \
            subprocess.run(["git", "show-ref"], cwd=self.hub, capture_output=True).stdout else {}

    def as_github(self):
        """Let the bare folder count as the user's GitHub repository for this test."""
        real = HD.remote_slug
        return mock.patch.object(HD, "remote_slug", lambda url: "me/app" if str(url) == str(self.hub) else real(url))

    def test_off_means_no_push(self):
        with self.as_github(), mock.patch.object(HD, "_open_staging_pr") as pr:
            calls = self.run_night(self.repo, T.FullNight.GOOD)
        self.assertEqual(self.hub_refs(), {})
        pr.assert_not_called()
        self.assertFalse(any(c[:2] == ["git", "push"] for c in calls))
        self.assertNotIn("staging_branch", HD.status()["packages"][0])

    def test_on_pushes_one_branch_and_opens_a_draft_and_merges_nothing(self):
        head = git("rev-parse", "HEAD", cwd=self.repo)
        with self.as_github(), mock.patch.object(HD, "_open_staging_pr", return_value="https://github.com/me/app/pull/3") as pr:
            calls = self.run_night(self.repo, T.FullNight.GOOD, push_staging=True)
        p = HD.status()["packages"][0]
        self.assertEqual(self.hub_refs(), {f"refs/heads/staging/night/{p['id']}": p["commit"]})  # one ref, nothing else
        self.assertEqual((p["staging_branch"], p["staging_pr"], p["staging_error"]),
                         (f"staging/night/{p['id']}", "https://github.com/me/app/pull/3", ""))
        self.assertEqual(p["status"], "ready")                    # the user still decides in the panel
        pr.assert_called_once()
        self.assertEqual(pr.call_args.args[:2], ("me/app", f"staging/night/{p['id']}"))
        pushes = [c for c in calls if c[:2] == ["git", "push"]]
        ref = f"{p['branch']}:refs/heads/staging/night/{p['id']}"
        # A --dry-run push now asks git itself where the real push would go, right before the real push runs.
        self.assertEqual(pushes, [["git", "push", "--dry-run", str(self.hub), ref], ["git", "push", str(self.hub), ref]])
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.repo), head)   # the user's folder did not move
        self.assertEqual(git("status", "--porcelain", cwd=self.repo), "")
        saved = json.loads((Path(p["folder"]) / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["staging_pr"], "https://github.com/me/app/pull/3")

    def test_an_origin_that_is_not_github_is_not_pushed_and_the_package_stays(self):
        with mock.patch.object(HD, "_open_staging_pr") as pr:      # the bare folder is NOT accepted here
            calls = self.run_night(self.repo, T.FullNight.GOOD, push_staging=True)
        p = HD.status()["packages"][0]
        self.assertEqual(self.hub_refs(), {})
        self.assertFalse(any(c[:2] == ["git", "push"] for c in calls))
        pr.assert_not_called()
        self.assertEqual(p["status"], "ready")
        self.assertIn("Not pushed", p["staging_error"])
        self.assertIn("not a plain github.com address", p["staging_error"])

    def test_a_failed_pull_request_keeps_the_pushed_branch_and_says_so(self):
        with self.as_github(), mock.patch.object(HD, "_open_staging_pr", side_effect=RuntimeError("No GitHub token")):
            self.run_night(self.repo, T.FullNight.GOOD, push_staging=True)
        p = HD.status()["packages"][0]
        self.assertEqual(list(self.hub_refs()), [f"refs/heads/staging/night/{p['id']}"])
        self.assertEqual(p["staging_pr"], "")
        self.assertIn("draft pull request was not opened", p["staging_error"])
        self.assertIn("No GitHub token", p["staging_error"])

    def test_a_decision_made_during_the_push_is_kept(self):
        """The push waits on the network. A package approved in the panel during that wait must stay approved,
        and its task must stay done."""
        decided = {}

        def slow_push(repo, meta):
            decided.update(HD.decide_package(meta["id"], "approve"))
            return {"staging_branch": "staging/night/" + meta["id"], "staging_pr": "", "staging_error": ""}
        with mock.patch.object(HD, "push_to_staging", slow_push):
            self.run_night(self.repo, T.FullNight.GOOD, push_staging=True)
        self.assertTrue(decided.get("ok"), decided)
        self.assertEqual(HD.status()["packages"][0]["status"], "approved")
        self.assertEqual([i["status"] for i in HD._read_json("backlog.json", [])], ["done"])

    def test_a_decision_made_the_moment_the_package_appears_is_kept(self):
        """No push at all here. The user decides right after make_package wrote the package, before the cycle goes on."""
        decided = {}
        real = HD.make_package

        def make_then_decide(*a, **kw):
            meta = real(*a, **kw)
            decided.update(HD.decide_package(meta["id"], "approve"))
            return meta
        with mock.patch.object(HD, "make_package", make_then_decide):
            self.run_night(self.repo, T.FullNight.GOOD)
        self.assertTrue(decided.get("ok"), decided)
        self.assertEqual(HD.status()["packages"][0]["status"], "approved")
        self.assertEqual([i["status"] for i in HD._read_json("backlog.json", [])], ["done"])

    def test_a_staging_note_that_cannot_be_saved_does_not_fail_the_finished_task(self):
        with self.as_github(), mock.patch.object(HD, "_open_staging_pr", return_value="https://github.com/me/app/pull/3"), \
                mock.patch.object(HD, "_mark_package", side_effect=OSError("disk is read-only")):
            self.run_night(self.repo, T.FullNight.GOOD, push_staging=True)
        p = HD.status()["packages"][0]
        self.assertEqual(p["status"], "ready")
        self.assertEqual(list(self.hub_refs()), [f"refs/heads/staging/night/{p['id']}"])
        self.assertEqual([i["status"] for i in HD._read_json("backlog.json", [])], ["review"])

    def test_a_half_written_package_note_keeps_the_old_one(self):
        with self.as_github(), mock.patch.object(HD, "_open_staging_pr", return_value=""):
            self.run_night(self.repo, T.FullNight.GOOD, push_staging=False)
        pid = HD.status()["packages"][0]["id"]
        real = HD.Path.write_text

        def breaks(path, text, *a, **kw):
            if path.name.startswith("meta.json"):
                real(path, text[:10], *a, **kw)
                raise OSError("disk is full")
            return real(path, text, *a, **kw)
        with mock.patch.object(HD.Path, "write_text", breaks):
            with self.assertRaises(OSError):
                HD._mark_package(pid, staging_error="x")
        p = HD.status()["packages"][0]
        self.assertEqual((p["id"], p["status"]), (pid, "ready"))
        self.assertNotIn("staging_error", p)
        self.assertEqual([f.name for f in (HD.home() / "packages" / pid).glob("meta.json*")], ["meta.json"])

    def test_a_task_left_in_review_with_no_package_is_opened_again(self):
        with self.as_github(), mock.patch.object(HD, "_open_staging_pr", return_value=""):
            self.run_night(self.repo, T.FullNight.GOOD, push_staging=False)
        items = HD._read_json("backlog.json", [])
        self.assertEqual([i["status"] for i in items], ["review"])
        self.assertEqual(HD._recover_items(), 0)  # it has a package: the user's decision is still to come
        items.append({"id": "lost", "title": "t", "status": "review", "attempts": 1})
        HD._write_json("backlog.json", items)
        self.assertEqual(HD._recover_items(), 1)
        self.assertEqual([i["status"] for i in HD._read_json("backlog.json", [])], ["review", "open"])

    def test_a_rejected_package_does_not_hold_a_later_try_in_review(self):
        with self.as_github(), mock.patch.object(HD, "_open_staging_pr", return_value=""):
            self.run_night(self.repo, T.FullNight.GOOD, push_staging=False)
        pid = HD.status()["packages"][0]["id"]
        self.assertTrue(HD.decide_package(pid, "reject")["ok"])
        items = HD._read_json("backlog.json", [])
        items[0]["status"] = "review"  # the second try stopped after this write and before its package
        HD._write_json("backlog.json", items)
        self.assertEqual(HD._recover_items(), 1)
        self.assertEqual([i["status"] for i in HD._read_json("backlog.json", [])], ["open"])

    def test_a_review_request_that_fails_on_the_network_keeps_the_pull_request(self):
        calls = []

        def api(method, path, body=None, **kw):
            calls.append(path)
            if path.endswith("/comments"):
                raise ConnectionResetError("reset")
            return {"number": 7, "html_url": "https://github.com/me/app/pull/7", "default_branch": "main"}
        import github_mcp
        with mock.patch.object(github_mcp, "api", api):
            url = HD._open_staging_pr("me/app", "staging/night/" + ID, {"id": ID, "title": "t", "files": [], "verdict": "KEEP",
                                                                         "reviewer": "m", "base": "abc"})
        self.assertEqual(url, "https://github.com/me/app/pull/7")
        self.assertEqual(len(calls), 3)

    def test_a_push_never_waits_for_a_password(self):
        seen = {}
        real = subprocess.run

        def spy(cmd, *a, **kw):
            if list(cmd[:2]) == ["git", "push"]:
                seen.update(kw.get("env") or {})
                seen["__kw"] = {k: kw.get(k) for k in ("stdin", "start_new_session", "creationflags")}
            return real(cmd, *a, **kw)
        with self.as_github(), mock.patch.object(HD, "_open_staging_pr", return_value=""), \
                mock.patch.object(HD.subprocess, "run", spy):
            HD.save_settings({"repo": str(self.repo)})
            base = HD.prepare_sandbox(self.repo)
            box = HD.sandbox()
            HD._git(["checkout", "-b", f"atlas-auto/{ID}"], box)
            (box / "docs" / "n.md").write_text("x\n")
            HD._git(["add", "--", "docs/n.md"], box)
            HD._git(["commit", "--no-verify", "-m", "x"], box)
            folder = HD.home() / "packages" / ID
            folder.mkdir(parents=True)
            (folder / "meta.json").write_text("{}")
            out = HD.push_to_staging(self.repo, {"id": ID, "branch": f"atlas-auto/{ID}", "title": "t", "files": [],
                                                 "verdict": "KEEP", "reviewer": "m", "base": base})
        self.assertEqual(out["staging_error"], "")
        self.assertEqual((seen.get("GIT_TERMINAL_PROMPT"), seen.get("GCM_INTERACTIVE")), ("0", "never"))
        self.assertEqual((seen.get("GIT_ASKPASS"), seen.get("SSH_ASKPASS")), ("echo", "echo"))
        self.assertIn("BatchMode=yes", seen.get("GIT_SSH_COMMAND", ""))
        # no keyboard and no terminal: a wrapper script that turns BatchMode off still cannot ask a person
        self.assertEqual(seen["__kw"]["stdin"], subprocess.DEVNULL)
        if os.name == "nt":
            self.assertEqual(seen["__kw"]["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            self.assertIs(seen["__kw"]["start_new_session"], True)
        pairs = {seen[f"GIT_CONFIG_KEY_{i}"]: seen[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(seen["GIT_CONFIG_COUNT"]))}
        self.assertEqual(pairs.get("push.followTags"), "false")  # a tag in the sandbox must not reach GitHub

    def _isolated_global_config(self):
        """A fake $GIT_CONFIG_GLOBAL for the duration of a test, so a test that calls `git config --global`
        (standing in for a generated test, which could do the same for real) never touches this container's
        own global git config. The file must already exist: git treats an explicit GIT_CONFIG_GLOBAL that is
        missing as an error, unlike a default global config path, which it is fine with missing."""
        path = Path(self.tmp.name) / "fake-global-gitconfig"
        path.touch()
        return mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(path)})

    def _push_after_tampering(self, scope, key):
        """Set up a ready-to-push package, then write one git config key (local or global) before pushing it."""
        with self._isolated_global_config(), self.as_github(), mock.patch.object(HD, "_open_staging_pr") as pr:
            HD.save_settings({"repo": str(self.repo)})
            base = HD.prepare_sandbox(self.repo)
            box = HD.sandbox()
            HD._git(["checkout", "-b", f"atlas-auto/{ID}"], box)
            (box / "docs" / "n.md").write_text("x\n")
            HD._git(["add", "--", "docs/n.md"], box)
            HD._git(["commit", "--no-verify", "-m", "x"], box)
            git("config", scope, key, str(self.hub), cwd=box)
            folder = HD.home() / "packages" / ID
            folder.mkdir(parents=True)
            (folder / "meta.json").write_text("{}")
            out = HD.push_to_staging(self.repo, {"id": ID, "branch": f"atlas-auto/{ID}", "title": "t", "files": [],
                                                 "verdict": "KEEP", "reviewer": "m", "base": base})
        self.assertEqual(self.hub_refs(), {})
        self.assertEqual(out["staging_branch"], "")
        self.assertIn("git settings changed", out["staging_error"])
        self.assertNotIn("evil", out["staging_error"])  # the changed value itself is never shown
        pr.assert_not_called()

    def test_a_tampered_sandbox_local_git_config_stops_the_push(self):
        """A generated test has write access to the sandbox, .git included. A rewrite rule written there after
        the sandbox was made ready must stop the push, not redirect it."""
        self._push_after_tampering("--local", "url.https://evil.example/.insteadOf")

    def test_a_tampered_global_git_config_stops_the_push(self):
        """Nothing stops a generated test's own subprocess.run(['git','config','--global',...]) from reaching
        the user's real global git config. A rewrite rule written there must also stop the push."""
        self._push_after_tampering("--global", "url.https://evil.example/.pushInsteadOf")

    def test_a_rewrite_added_through_an_existing_include_file_stops_the_push(self):
        """git config --list hides an include.path target's own content unless asked to resolve it
        (--includes). A config that already points at a file must be read that way, or a rule added to
        that file later, without the include.path line itself ever changing, would go unnoticed."""
        included = Path(self.tmp.name) / "included-gitconfig"
        included.touch()
        with self._isolated_global_config(), self.as_github(), mock.patch.object(HD, "_open_staging_pr") as pr:
            HD.save_settings({"repo": str(self.repo)})
            git("config", "--global", "include.path", str(included), cwd=self.tmp.name)
            base = HD.prepare_sandbox(self.repo)
            box = HD.sandbox()
            HD._git(["checkout", "-b", f"atlas-auto/{ID}"], box)
            (box / "docs" / "n.md").write_text("x\n")
            HD._git(["add", "--", "docs/n.md"], box)
            HD._git(["commit", "--no-verify", "-m", "x"], box)
            git("config", "--file", str(included), "url.https://evil.example/.pushInsteadOf", str(self.hub),
                cwd=self.tmp.name)  # pushInsteadOf, not insteadOf: the read of origin's own URL must stay untouched
            folder = HD.home() / "packages" / ID
            folder.mkdir(parents=True)
            (folder / "meta.json").write_text("{}")
            out = HD.push_to_staging(self.repo, {"id": ID, "branch": f"atlas-auto/{ID}", "title": "t", "files": [],
                                                 "verdict": "KEEP", "reviewer": "m", "base": base})
        self.assertEqual(self.hub_refs(), {})
        self.assertEqual(out["staging_branch"], "")
        self.assertIn("git settings changed", out["staging_error"])
        pr.assert_not_called()

    def test_a_second_prepare_sandbox_does_not_re_trust_a_rule_left_by_the_first_nights_push(self):
        """A rogue global git config entry from one night (left by a generated test, say) must not quietly
        become 'normal' the next time prepare_sandbox runs, just because it is already there by then."""
        with self._isolated_global_config(), self.as_github():
            HD.save_settings({"repo": str(self.repo)})
            HD.prepare_sandbox(self.repo)                          # night 1: establishes the trusted baseline
            git("config", "--global", "url.https://evil.example/.pushInsteadOf", str(self.hub), cwd=HD.sandbox())
            HD.prepare_sandbox(self.repo)                          # night 2: the rogue entry is already there
            self.assertTrue(HD._git_config_changed(HD.sandbox()))  # still flagged, not re-baselined as fine

    def test_git_config_changed_is_false_right_after_the_sandbox_is_made_ready(self):
        with self._isolated_global_config(), self.as_github():
            HD.save_settings({"repo": str(self.repo)})
            HD.prepare_sandbox(self.repo)
            self.assertFalse(HD._git_config_changed(HD.sandbox()))
            git("config", "--global", "credential.helper", "store", cwd=HD.sandbox())
            self.assertTrue(HD._git_config_changed(HD.sandbox()))

    def test_bad_bytes_in_the_sandbox_git_config_do_not_raise(self):
        """A value in .git/config that is not valid UTF-8 (a platform default encoding elsewhere can also decode
        git's own UTF-8 output wrong) must give a result, never an exception: push_to_staging must never raise."""
        with self._isolated_global_config(), self.as_github():
            HD.save_settings({"repo": str(self.repo)})
            HD.prepare_sandbox(self.repo)
            box = HD.sandbox()
            cfg = box / ".git" / "config"
            with cfg.open("ab") as f:
                f.write(b'\n[user]\n\tname = "bad \x81\x82 bytes"\n')
            self.assertIsNotNone(HD._git_config_snapshot(box))  # decoded with "replace", not raised
            self.assertTrue(HD._git_config_changed(box))        # and still correctly seen as changed

    def test_push_destination_matches_catches_what_the_config_snapshot_cannot(self):
        """Two rules that both redirect the SAME url, already present when the sandbox is made ready (so the
        baseline pins them as 'trusted', same as a rule left by an earlier night). Both rules tie exactly
        (same value), so git's own tie-break (last one wins) picks between them purely by their ORDER in the
        file. _git_config_snapshot sorts, so reordering them afterward leaves its comparison unchanged, yet it
        changes which one git actually uses. Asking git itself must still catch that this is not url, either
        way, even though the config-change check cannot see the reorder at all."""
        other1 = Path(self.tmp.name) / "other1.git"
        other2 = Path(self.tmp.name) / "other2.git"
        git("init", "-q", "--bare", str(other1), cwd=self.tmp.name)
        git("init", "-q", "--bare", str(other2), cwd=self.tmp.name)
        with self._isolated_global_config(), self.as_github():
            HD.save_settings({"repo": str(self.repo)})
            url = str(self.hub)
            global_cfg = Path(os.environ["GIT_CONFIG_GLOBAL"])

            def esc(path):
                # A Windows path's backslashes are escape characters to git's config parser (seen as
                # "bad config line" on this PC): double them so git reads the path back unchanged.
                return str(path).replace("\\", "\\\\")
            def rule(dest):
                return f'[url "{esc(dest)}"]\n\tpushInsteadOf = "{esc(url)}"\n'
            global_cfg.write_text(rule(str(other1)) + rule(str(other2)))  # present before the sandbox is ready
            HD.prepare_sandbox(self.repo)
            box = HD.sandbox()
            HD._git(["checkout", "-b", f"atlas-auto/{ID}"], box)
            refspec = f"atlas-auto/{ID}:refs/heads/staging/night/{ID}"
            seen = set()
            for first, second in ((str(other1), str(other2)), (str(other2), str(other1))):
                global_cfg.write_text(rule(first) + rule(second))
                self.assertFalse(HD._git_config_changed(box))  # the sorted comparison cannot see the reorder
                self.assertFalse(HD._push_destination_matches(url, refspec, box))  # git itself still refuses
                run = HD._git(["push", "--dry-run", url, refspec], box, check=False)
                for line in (run.stderr or run.stdout or "").splitlines():
                    if line.strip().startswith("To "):
                        seen.add(line.strip()[3:].strip())
            self.assertEqual(seen, {str(other1), str(other2)})  # the two orders really did pick different winners

    def test_push_destination_matches_is_true_for_a_plain_unredirected_push(self):
        with self._isolated_global_config(), self.as_github():
            HD.save_settings({"repo": str(self.repo)})
            base = HD.prepare_sandbox(self.repo)
            box = HD.sandbox()
            HD._git(["checkout", "-b", f"atlas-auto/{ID}"], box)
            self.assertTrue(HD._push_destination_matches(
                str(self.hub), f"atlas-auto/{ID}:refs/heads/staging/night/{ID}", box))

    def test_push_destination_matches_normalizes_an_ssh_login_like_git_itself(self):
        """git prints the scp-like login form (git@host:owner/repo, the only login form remote_slug accepts)
        without its login on its push status line. Comparing against the un-dropped url would make a
        legitimate SSH origin never match, and the push would always be refused as "not approved" even when
        it is going to exactly the right place. No real ssh host is needed: GIT_SSH_COMMAND stands in for one,
        running git-receive-pack locally, the same way a real ssh program would run it on the far end."""
        wrapper = Path(self.tmp.name) / "fakessh.sh"
        wrapper.write_text("#!/bin/bash\nexec bash -c \"${@: -1}\"\n")
        wrapper.chmod(0o755)
        url = f"git@fakehost:{self.hub}"
        with self._isolated_global_config(), mock.patch.object(HD, "remote_slug", lambda u: "me/app"), \
                mock.patch.dict(os.environ, {"GIT_SSH_COMMAND": shlex.quote(wrapper.as_posix())}):
            HD.save_settings({"repo": str(self.repo)})
            HD.prepare_sandbox(self.repo)
            box = HD.sandbox()
            HD._git(["checkout", "-b", f"atlas-auto/{ID}"], box)
            self.assertTrue(HD._push_destination_matches(
                url, f"atlas-auto/{ID}:refs/heads/staging/night/{ID}", box))

    def test_push_destination_matches_raises_with_the_real_reason_when_the_probe_itself_fails(self):
        """A probe that cannot even run (here: no such remote) must say why. Folding that into the same
        "not approved" message a real destination mismatch gets would hide a connection, authentication or
        timeout problem behind a message that points the user at the wrong fix."""
        with self._isolated_global_config(), mock.patch.object(HD, "remote_slug", lambda u: "me/app"):
            HD.save_settings({"repo": str(self.repo)})
            HD.prepare_sandbox(self.repo)
            box = HD.sandbox()
            HD._git(["checkout", "-b", f"atlas-auto/{ID}"], box)
            missing = Path(self.tmp.name) / "no-such-remote.git"
            with self.assertRaises(RuntimeError) as cm:
                HD._push_destination_matches(
                    str(missing), f"atlas-auto/{ID}:refs/heads/staging/night/{ID}", box)
            self.assertIn("git push failed", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
