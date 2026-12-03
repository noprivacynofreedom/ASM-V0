"""Built-in GitHub MCP tools: github_mcp.py over stdio against a fake GitHub API, the approval tiers,
the server.py wiring (off by default, /api/github), the UI control and the installer bundle.
No real GitHub call and no real token."""
import base64
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from test_browser_wiring import ATLAS, HTML, ROOT, server_probe

sys.path.insert(0, str(ATLAS))
import github_mcp  # noqa: E402
import mcp_chat  # noqa: E402


class FakeGitHub(BaseHTTPRequestHandler):
    calls = []
    heads = 0            # head reads of pull request 12 so far
    polls = 0            # check-run reads of pull request 5 so far
    running_polls = 0    # the review of pull request 5 is "in_progress" for this many reads

    def log_message(self, *a):
        pass

    def _reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the tool gave up on a slow answer, which is what the slow-GitHub test checks

    def _handle(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n)) if n else None
        FakeGitHub.calls.append((self.command, self.path, body, self.headers.get("Authorization")))
        p = unquote(self.path.split("?")[0])
        if p == "/repos/me/app/issues" and self.command == "GET":
            return self._reply(200, [{"number": 1, "state": "open", "title": "Bug", "user": {"login": "me"}},
                                     {"number": 2, "state": "open", "title": "A PR", "user": {"login": "me"}, "pull_request": {}}])
        if p == "/repos/me/app/issues" and self.command == "POST":
            return self._reply(201, {"number": 7, "html_url": "https://github.com/me/app/issues/7"})
        if p == "/repos/me/app/contents/docs/a b.md":
            return self._reply(200, {"path": "docs/a b.md", "sha": "abc123", "content": base64.b64encode(b"hello").decode()})
        if p == "/repos/me/app/pulls/9":
            return self._reply(404, {"message": "Not Found"})
        # --- pull request 5: head sha "newsha1234", reviewed by coderabbitai[bot] ---
        bot, me = {"login": "coderabbitai[bot]"}, {"login": "me"}
        if p == "/repos/me/app/pulls" and self.command == "POST":
            return self._reply(201, {"number": 6, "html_url": "https://github.com/me/app/pull/6"})
        if p == "/repos/me/app/pulls/5":
            return self._reply(200, {"number": 5, "draft": False, "head": {"sha": "newsha1234"}})
        if p == "/repos/me/app/pulls/5/reviews":
            return self._reply(200, [
                {"user": bot, "state": "COMMENTED", "commit_id": "oldsha", "body": "old summary"},
                {"user": bot, "state": "COMMENTED", "commit_id": "newsha1234", "body": "<!-- hidden -->Actionable comments: 1"},
                {"user": me, "state": "COMMENTED", "commit_id": "newsha1234", "body": "my own note"}])
        if p == "/repos/me/app/pulls/5/comments":
            return self._reply(200, [
                {"id": 1, "user": bot, "path": "a.py", "line": 12, "body": "<!-- x --><picture><img src=\"https://x/icon.svg\"></picture>Potential issue: <details><summary>unchecked None</summary>" + "!" * 3000},
                {"id": 2, "user": bot, "path": "a.py", "line": None, "body": "outdated finding"},
                {"id": 3, "user": me, "path": "a.py", "line": 12, "body": "a human reply", "in_reply_to_id": 1},
                {"id": 4, "user": bot, "path": "a.py", "line": 12, "body": "bot reply in a thread", "in_reply_to_id": 1}])
        if p == "/repos/me/app/commits/newsha1234/check-runs":
            FakeGitHub.polls += 1
            running = FakeGitHub.polls <= FakeGitHub.running_polls
            return self._reply(200, {"check_runs": [
                {"name": "CodeRabbit", "app": {"slug": "coderabbitai"}, "started_at": "2",
                 "status": "in_progress" if running else "completed", "conclusion": None if running else "success"},
                {"name": "backend", "app": {"slug": "github-actions"}, "started_at": "1", "status": "completed", "conclusion": "failure"},
                {"name": "backend", "app": {"slug": "github-actions"}, "started_at": "2", "status": "completed", "conclusion": "success"},
                {"name": "promote", "app": {"slug": "github-actions"}, "started_at": "2", "status": "completed", "conclusion": "skipped"}]})
        # --- pull request 7: a long one. 150 reviews and 150 comments, the newest on page 2 ---
        q = dict(part.split("=") for part in self.path.split("?")[1].split("&")) if "?" in self.path else {}
        page = int(q.get("page", 1))
        if p == "/repos/me/app/pulls/7":
            return self._reply(200, {"number": 7, "draft": False, "head": {"sha": "longsha777"}})
        if p == "/repos/me/app/pulls/7/reviews":
            rows = [{"user": bot, "state": "COMMENTED", "commit_id": "oldsha", "body": f"old {i}"} for i in range(149)]
            rows.append({"user": bot, "state": "COMMENTED", "commit_id": "longsha777",
                         "body": "intro " + "x" * 7000 + " FINDING_AT_THE_END outside the changed lines"})
            return self._reply(200, rows[(page - 1) * 100:page * 100])
        if p == "/repos/me/app/pulls/7/comments":
            rows = [{"id": i, "user": bot, "path": "a.py", "line": None, "body": f"outdated {i}"} for i in range(148)]
            rows.append({"id": 900, "user": bot, "path": "b.py", "line": 3, "body": "NEWEST_LINE_FINDING"})
            rows.append({"id": 901, "user": bot, "path": "c.py", "line": None, "subject_type": "file", "body": "WHOLE_FILE_FINDING"})
            return self._reply(200, rows[(page - 1) * 100:page * 100])
        if p == "/repos/me/app/commits/longsha777/check-runs":
            return self._reply(200, {"check_runs": [{"name": "CodeRabbit", "app": {"slug": "coderabbitai"},
                                                     "started_at": "1", "status": "completed", "conclusion": "success"}]})
        # --- pull request 11: GitHub is slow. Every review read takes 4 s ---
        if p == "/repos/me/app/pulls/11":
            return self._reply(200, {"number": 11, "draft": False, "head": {"sha": "slowsha11"}})
        if p in ("/repos/me/app/pulls/11/reviews", "/repos/me/app/pulls/11/comments", "/repos/me/app/commits/slowsha11/check-runs"):
            time.sleep(4)
            return self._reply(200, {"check_runs": []} if p.endswith("check-runs") else [])
        # --- pull request 12: a new commit arrives while the first review is read ---
        if p == "/repos/me/app/pulls/12":
            FakeGitHub.heads += 1
            return self._reply(200, {"number": 12, "draft": False, "head": {"sha": "firstsha12" if FakeGitHub.heads == 1 else "secondsha12"}})
        if p in ("/repos/me/app/pulls/12/reviews", "/repos/me/app/pulls/12/comments"):
            return self._reply(200, [])
        if p in ("/repos/me/app/commits/firstsha12/check-runs", "/repos/me/app/commits/secondsha12/check-runs"):
            return self._reply(200, {"check_runs": [{"name": "CodeRabbit", "app": {"slug": "coderabbitai"},
                                                     "started_at": "1", "status": "completed", "conclusion": "success"}]})
        # --- pull request 13: more review comments than the tool reads. Every page is full ---
        if p == "/repos/me/app/pulls/13":
            return self._reply(200, {"number": 13, "draft": False, "head": {"sha": "hugesha13"}})
        if p == "/repos/me/app/pulls/13/reviews":
            return self._reply(200, [])
        if p == "/repos/me/app/pulls/13/comments":
            return self._reply(200, [{"id": page * 1000 + i, "user": bot, "path": "a.py", "line": None, "body": "old"}
                                     for i in range(100)])
        # --- pull request 14: 30 long line findings and a summary with a finding of its own ---
        if p == "/repos/me/app/pulls/14":
            return self._reply(200, {"number": 14, "draft": False, "head": {"sha": "manysha14"}})
        if p == "/repos/me/app/pulls/14/reviews":
            return self._reply(200, [{"user": bot, "state": "COMMENTED", "commit_id": "manysha14",
                                      "body": "SUMMARY_ONLY_FINDING outside the changed lines"}])
        if p == "/repos/me/app/pulls/14/comments":
            return self._reply(200, [{"id": i, "user": bot, "path": "a.py", "line": i + 1,
                                      "body": f"LINE_FINDING_{i:02d}_ " + "y" * 3000} for i in range(30)])
        # --- pull request 15: the review is finished, then the second head read takes 5 s ---
        if p == "/repos/me/app/pulls/15":
            FakeGitHub.heads += 1
            if FakeGitHub.heads > 1:
                time.sleep(5)
            return self._reply(200, {"number": 15, "draft": False, "head": {"sha": "latesha15"}})
        # --- pull request 16: the answer comes one byte at a time, so no socket timeout ever fires ---
        if p == "/repos/me/app/pulls/16":
            return self._reply(200, {"number": 16, "draft": False, "head": {"sha": "dripsha16"}})
        if p == "/repos/me/app/pulls/16/reviews":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "100")
            try:
                self.end_headers()
                for _ in range(40):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.25)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return None
        if p in ("/repos/me/app/pulls/14/reviews", "/repos/me/app/pulls/15/reviews", "/repos/me/app/pulls/15/comments",
                 "/repos/me/app/pulls/16/comments"):
            return self._reply(200, [])
        if p.split("/")[-2] in ("hugesha13", "manysha14", "latesha15", "dripsha16") and p.endswith("/check-runs"):
            return self._reply(200, {"check_runs": [{"name": "CodeRabbit", "app": {"slug": "coderabbitai"},
                                                     "started_at": "1", "status": "completed", "conclusion": "success"}]})
        # --- pull request 8: a draft that nobody reviewed ---
        if p == "/repos/me/app/pulls/8":
            return self._reply(200, {"number": 8, "draft": True, "head": {"sha": "draftsha99"}})
        if p in ("/repos/me/app/pulls/8/reviews", "/repos/me/app/pulls/8/comments"):
            return self._reply(200, [])
        if p == "/repos/me/app/commits/draftsha99/check-runs":
            return self._reply(200, {"check_runs": []})
        if p == "/repos/me/app/commits/redsha/check-runs":
            return self._reply(200, {"check_runs": [
                {"name": "backend", "started_at": "1", "status": "completed", "conclusion": "failure"},
                {"name": "e2e", "started_at": "1", "status": "queued", "conclusion": None}]})
        return self._reply(500, {"message": "unexpected " + self.command + " " + p})

    do_GET = do_POST = do_PUT = _handle


def mcp(requests, env_extra):
    lines = "\n".join(json.dumps(r) for r in requests) + "\n"
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
    env.update(env_extra)
    out = subprocess.run([sys.executable, str(ATLAS / "github_mcp.py")], input=lines, capture_output=True,
                         text=True, env=env, timeout=60)
    return {r["id"]: r for r in map(json.loads, out.stdout.splitlines())}


def call(i, name, args):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}


def text(resp):
    return resp["result"]["content"][0]["text"]


class StdioServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.env = {"ATLAS_GITHUB_API": f"http://127.0.0.1:{cls.httpd.server_port}", "GITHUB_TOKEN": "test-token"}

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def setUp(self):
        FakeGitHub.calls.clear()
        FakeGitHub.polls = FakeGitHub.running_polls = FakeGitHub.heads = 0

    def test_a_long_pull_request_is_read_to_its_last_page(self):
        t = text(mcp([call(1, "github_get_pr_review", {"repo": "me/app", "number": 7})], self.env)[1])
        self.assertIn("Findings on current code: 2. Findings on lines that changed since: 148.", t)
        self.assertIn("--- b.py:3\nNEWEST_LINE_FINDING", t)
        self.assertIn("--- c.py (whole file)\nWHOLE_FILE_FINDING", t)       # a file comment has no line and is current
        self.assertNotIn("old 1", t)
        pages = sorted(c[1] for c in FakeGitHub.calls if "/pulls/7/" in c[1])
        self.assertEqual(len(pages), 4, pages)                                # 2 pages of reviews, 2 of comments

    def test_a_long_review_summary_comes_in_parts_and_loses_nothing(self):
        first = text(mcp([call(1, "github_get_pr_review", {"repo": "me/app", "number": 7})], self.env)[1])
        self.assertIn("--- review summary (commented)\nintro xxx", first)
        self.assertNotIn("FINDING_AT_THE_END", first)
        self.assertIn(f"summary_offset={github_mcp.MAX_SUMMARY} to read on", first)
        rest = text(mcp([call(1, "github_get_pr_review", {"repo": "me/app", "number": 7,
                                                          "summary_offset": github_mcp.MAX_SUMMARY})], self.env)[1])
        self.assertIn("FINDING_AT_THE_END outside the changed lines", rest)
        self.assertNotIn("to read on", rest)

    def test_the_grace_period_cannot_be_set_past_the_tool_limit(self):
        for raw in ("30", "1e9", "inf", "nan", "-inf", "abc"):
            with mock.patch.dict(os.environ, {"ATLAS_GITHUB_WAIT_GRACE_S": raw}):
                grace = github_mcp._grace_s()
            self.assertGreaterEqual(grace, 0.5, raw)
            self.assertLessEqual(grace, github_mcp.WAIT_GRACE_S, raw)
            self.assertLess(github_mcp.MAX_WAIT_S + grace, github_mcp.TOOL_LIMIT_S, raw)

    def test_a_slow_github_cannot_carry_the_wait_past_its_limit(self):
        began = time.monotonic()
        r = mcp([call(1, "github_wait_for_review", {"repo": "me/app", "number": 11, "wait_s": 1})],
                {**self.env, "ATLAS_GITHUB_WAIT_GRACE_S": "2", "ATLAS_GITHUB_POLL_S": "0.2"})
        took = time.monotonic() - began
        self.assertLess(took, 6.5, took)                  # 1 s wait + 2 s grace; three 4 s reads would be 12 s
        self.assertFalse(r[1]["result"].get("isError"))
        self.assertIn("GitHub answered too slowly to finish inside 1 s. Call github_wait_for_review again.", text(r[1]))
        self.assertLess(github_mcp.MAX_WAIT_S + github_mcp.WAIT_GRACE_S, github_mcp.TOOL_LIMIT_S)

    def test_a_list_longer_than_the_page_limit_is_reported_as_incomplete(self):
        t = text(mcp([call(1, "github_get_pr_review", {"repo": "me/app", "number": 13})], self.env)[1])
        limit = github_mcp.MAX_PAGES * 100
        self.assertIn(f"INCOMPLETE: this pull request has more than {limit} review comments.", t)
        self.assertEqual(sum("/pulls/13/comments" in c[1] for c in FakeGitHub.calls), github_mcp.MAX_PAGES)
        ok = text(mcp([call(1, "github_get_pr_review", {"repo": "me/app", "number": 7})], self.env)[1])
        self.assertNotIn("INCOMPLETE", ok)

    def test_many_long_findings_cannot_hide_the_summary_or_each_other(self):
        seen, offset, t = set(), 0, ""
        for turn in range(6):
            t = text(mcp([call(1, "github_get_pr_review", {"repo": "me/app", "number": 14, "finding_offset": offset})], self.env)[1])
            self.assertLessEqual(len(t), github_mcp.MAX_TEXT)
            self.assertNotIn("[truncated]", t)
            if turn == 0:
                self.assertIn("SUMMARY_ONLY_FINDING outside the changed lines", t)   # 30 x 1500 characters follow it
                self.assertLess(t.index("SUMMARY_ONLY_FINDING"), t.index("LINE_FINDING_00_"))
            seen.update(i for i in range(30) if f"LINE_FINDING_{i:02d}_" in t)
            if "more findings do not fit" not in t:
                break
            offset = int(t.split("finding_offset=")[1].split(" ")[0])
        self.assertEqual(seen, set(range(30)))
        self.assertGreater(offset, 0)

    def test_a_head_check_that_runs_out_of_time_does_not_call_the_review_checked(self):
        r = mcp([call(1, "github_wait_for_review", {"repo": "me/app", "number": 15, "wait_s": 1})],
                {**self.env, "ATLAS_GITHUB_WAIT_GRACE_S": "1", "ATLAS_GITHUB_POLL_S": "0.2"})
        t = text(r[1])
        self.assertTrue(t.startswith("NOT VERIFIED: GitHub answered too slowly to check that latesha1 is still the newest commit"), t)
        self.assertIn("Call github_wait_for_review again.", t)

    def test_a_slow_stream_cannot_carry_the_wait_past_its_limit(self):
        began = time.monotonic()
        r = mcp([call(1, "github_wait_for_review", {"repo": "me/app", "number": 16, "wait_s": 1})],
                {**self.env, "ATLAS_GITHUB_WAIT_GRACE_S": "1", "ATLAS_GITHUB_POLL_S": "0.2"})
        took = time.monotonic() - began
        self.assertLess(took, 5.5, took)                  # the stream itself lasts 10 s and never stalls for 1 s
        self.assertIn("GitHub answered too slowly to finish inside 1 s.", text(r[1]))

    @unittest.skipIf(os.name == "nt", "the fake gh is a shell script")
    def test_a_slow_token_lookup_cannot_carry_the_wait_past_its_limit(self):
        with tempfile.TemporaryDirectory() as d:
            gh = Path(d) / "gh"
            gh.write_text("#!/bin/sh\nsleep 6\necho late-token\n")
            gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
            env = {"ATLAS_GITHUB_API": self.env["ATLAS_GITHUB_API"], "PATH": d + os.pathsep + os.environ.get("PATH", ""),
                   "ATLAS_GITHUB_WAIT_GRACE_S": "1", "ATLAS_GITHUB_POLL_S": "0.2"}
            began = time.monotonic()
            r = mcp([call(1, "github_wait_for_review", {"repo": "me/app", "number": 5, "wait_s": 1})], env)
            took = time.monotonic() - began
        self.assertLess(took, 5.5, took)
        self.assertIn("GitHub answered too slowly to finish inside 1 s.", text(r[1]))
        self.assertFalse(FakeGitHub.calls)                # no request went out after the deadline

    def test_a_commit_that_arrives_during_the_read_is_not_reported_as_reviewed(self):
        r = mcp([call(1, "github_wait_for_review", {"repo": "me/app", "number": 12, "wait_s": 20})],
                {**self.env, "ATLAS_GITHUB_POLL_S": "0.05"})
        t = text(r[1])
        self.assertIn("head secondsh. Review by coderabbitai: finished.", t)
        self.assertNotIn("firstsha", t)
        self.assertGreaterEqual(FakeGitHub.heads, 4)      # read, look again (changed), read, look again (same)

    def test_review_findings_are_short_current_and_only_from_the_reviewer(self):
        r = mcp([call(1, "github_get_pr_review", {"repo": "me/app", "number": 5})], self.env)
        t = text(r[1])
        self.assertIn("head newsha12. Review by coderabbitai: finished.", t)
        self.assertIn("Findings on current code: 1. Findings on lines that changed since: 1.", t)
        self.assertIn("--- a.py:12\nPotential issue: unchecked None", t)
        self.assertIn("...[cut]", t)                      # one long finding is capped
        self.assertIn("Actionable comments: 1", t)        # the summary of THIS commit
        for gone in ("hidden", "icon.svg", "<details>", "<summary>", "old summary", "outdated finding", "my own note", "a human reply", "bot reply in a thread"):
            self.assertNotIn(gone, t)
        self.assertLess(len(t), 2500)

    def test_wait_returns_when_the_review_ends(self):
        FakeGitHub.running_polls = 2
        r = mcp([call(1, "github_wait_for_review", {"repo": "me/app", "number": 5, "wait_s": 20})],
                {**self.env, "ATLAS_GITHUB_POLL_S": "0.05"})
        self.assertIn("Review by coderabbitai: finished.", text(r[1]))
        self.assertEqual(FakeGitHub.polls, 3)

    def test_wait_gives_up_inside_its_budget_and_says_call_again(self):
        FakeGitHub.running_polls = 10 ** 6
        r = mcp([call(1, "github_wait_for_review", {"repo": "me/app", "number": 5, "wait_s": 1})],
                {**self.env, "ATLAS_GITHUB_POLL_S": "0.2"})
        self.assertIn("is not finished after 1 s. Call github_wait_for_review again.", text(r[1]))
        self.assertLess(github_mcp.MAX_WAIT_S + github_mcp.WAIT_GRACE_S, github_mcp.TOOL_LIMIT_S)

    def test_the_tool_limit_here_is_the_one_the_chat_tool_loop_uses(self):
        import inspect
        default = inspect.signature(mcp_chat.run_tool_loop).parameters["tool_timeout"].default
        self.assertEqual(github_mcp.TOOL_LIMIT_S, default)
        self.assertLess(github_mcp.READ_BUDGET_S, default)

    def test_a_slow_github_cannot_carry_a_plain_review_read_past_its_budget(self):
        began = time.monotonic()
        with mock.patch.object(github_mcp, "READ_BUDGET_S", 1), mock.patch.object(github_mcp, "API", self.env["ATLAS_GITHUB_API"]), \
                mock.patch.object(github_mcp, "token", return_value="t"):
            out = github_mcp.github_get_pr_review({"repo": "me/app", "number": 11})
        self.assertLess(time.monotonic() - began, 4)
        self.assertIn("INCOMPLETE: GitHub answered too slowly", out)
        self.assertIsNone(github_mcp._DEADLINE)

    def test_draft_without_a_review_says_how_to_ask_for_one(self):
        r = mcp([call(1, "github_wait_for_review", {"repo": "me/app", "number": 8, "wait_s": 0})], self.env)
        self.assertIn("(draft). Review by coderabbitai: not started.", text(r[1]))
        self.assertIn('comment "@coderabbitai review" with github_comment', text(r[1]))

    def test_checks_grade_the_newest_run_of_each_name(self):
        r = mcp([call(1, "github_get_checks", {"repo": "me/app", "number": 5}),
                 call(2, "github_get_checks", {"repo": "me/app", "ref": "redsha"}),
                 call(3, "github_get_checks", {"repo": "me/app", "ref": "draftsha99"}),
                 call(4, "github_get_checks", {"repo": "me/app"})], self.env)
        self.assertIn("Checks on newsha12: PASSED", text(r[1]))  # the failed first run of "backend" was re-run
        self.assertIn("skipped: promote", text(r[1]))
        self.assertIn("Checks on redsha: FAILED", text(r[2]))
        self.assertIn("queued: e2e", text(r[2]))
        self.assertIn("CI has not started", text(r[3]))
        self.assertTrue(r[4]["result"]["isError"])

    def test_create_pr_can_open_a_draft(self):
        r = mcp([call(1, "github_create_pr", {"repo": "me/app", "title": "T", "head": "h", "base": "integration", "draft": True}),
                 call(2, "github_create_pr", {"repo": "me/app", "title": "T", "head": "h", "base": "integration"})], self.env)
        self.assertIn("Opened draft PR #6", text(r[1]))
        self.assertIn("Opened PR #6", text(r[2]))
        bodies = [c[2] for c in FakeGitHub.calls if c[0] == "POST"]
        self.assertEqual([b.get("draft") for b in bodies], [True, None])

    def test_list_tools_and_read_calls(self):
        r = mcp([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                 call(3, "github_list_issues", {"repo": "me/app"}),
                 call(4, "github_get_file", {"repo": "me/app", "path": "docs/a b.md"})], self.env)
        self.assertEqual(r[1]["result"]["serverInfo"]["name"], "atlas-github")
        self.assertEqual({t["name"] for t in r[2]["result"]["tools"]}, set(github_mcp._FN))
        self.assertIn("#1 [open] Bug", text(r[3]))
        self.assertNotIn("A PR", text(r[3]))  # the issues endpoint also returns PRs; they are filtered out
        self.assertIn("sha abc123", text(r[4]))
        self.assertIn("hello", text(r[4]))
        self.assertTrue(all(c[3] == "Bearer test-token" for c in FakeGitHub.calls))

    def test_write_sends_the_right_body_and_errors_are_tool_errors(self):
        r = mcp([call(1, "github_create_issue", {"repo": "me/app", "title": "New", "body": "Text"}),
                 call(2, "github_get_pr", {"repo": "me/app", "number": 9}),
                 call(3, "github_list_issues", {"repo": "../etc"}),
                 call(4, "nope", {}),
                 call(5, "github_get_file", {"repo": "me/app", "path": "docs/../../../user"}),
                 call(6, "github_list_repos", {"owner": "x/../../admin"})], self.env)
        self.assertIn("no '.' or '..' parts", text(r[5]))
        self.assertTrue(any(c[1].startswith("/users/x%2F..%2F..%2Fadmin/") for c in FakeGitHub.calls))
        self.assertIn("Created issue #7", text(r[1]))
        self.assertIn(("POST", "/repos/me/app/issues", {"title": "New", "body": "Text"}, "Bearer test-token"), FakeGitHub.calls)
        self.assertTrue(r[2]["result"]["isError"])
        self.assertIn("GitHub 404: Not Found", text(r[2]))
        self.assertIn('owner/name', text(r[3]))  # bad repo never reaches the API
        self.assertEqual(r[4]["error"]["code"], -32602)
        self.assertFalse(any("etc" in c[1] for c in FakeGitHub.calls))

    def test_no_token_gives_a_clear_error_and_never_leaks_one(self):
        r = mcp([call(1, "github_list_repos", {})], {**self.env, "GITHUB_TOKEN": "", "PATH": ""})  # no gh on PATH
        self.assertIn("No GitHub token", text(r[1]))
        r = mcp([call(1, "github_create_issue", {"repo": "me/app", "title": "x"})], self.env)
        self.assertNotIn("test-token", json.dumps(r))


class Tiers(unittest.TestCase):
    def test_reads_run_freely_and_writes_always_ask(self):
        for name in github_mcp._FN:
            want = "read" if name.startswith(("github_list_", "github_get_", "github_wait_")) else "consequential"
            self.assertEqual(mcp_chat.tool_tier(name), want, name)


class Wiring(unittest.TestCase):
    def test_off_by_default(self):
        names = server_probe("print(json.dumps([s['name'] for s in server._mcp_specs()]))")
        self.assertNotIn("github", names)
        self.assertIn("browser", names)

    def test_on_registers_it_and_user_entry_wins(self):
        specs = server_probe("print(json.dumps(server._mcp_specs()))", {"github_enabled": True})
        gh = [s for s in specs if s["name"] == "github"]
        self.assertEqual(len(gh), 1)
        self.assertTrue(Path(gh[0]["command"][-1]).name == "github_mcp.py")
        own = {"name": "github", "command": ["{python}", "mine.py"]}
        specs = server_probe("print(json.dumps(server._mcp_specs()))", {"github_enabled": True, "mcp_servers": [own]})
        self.assertEqual([s["command"][-1] for s in specs if s["name"] == "github"][0].split(os.sep)[-1][-7:], "mine.py")

    def test_set_github_validates_saves_and_keeps_other_settings(self):
        out = server_probe(
            "r={}\n"
            "try: server._set_github({'enabled':'yes'})\n"
            "except ValueError as e: r['err']=str(e)\n"
            "r['saved']=server._set_github({'enabled':True})\n"
            "r['names']=[s['name'] for s in server._mcp_specs()]\n"
            "r['file']=json.load(open(server.SETTINGS_PATH))\n"
            "server._MCP.stop_all()\nprint(json.dumps(r))", {"browser_mode": "sandbox"})
        self.assertIn("true or false", out["err"])
        self.assertEqual(out["saved"], {"enabled": True})
        self.assertIn("github", out["names"])
        self.assertEqual(out["file"]["github_enabled"], True)
        self.assertEqual(out["file"]["browser_mode"], "sandbox")  # shared writer keeps the other keys


class UiAndBundle(unittest.TestCase):
    def test_control_keyboard_and_phone_width(self):
        for s in ('id="ghBtn" type="button"', '<dialog id="ghDlg" aria-labelledby="ghTitle">', 'id="ghOn"', "/api/github", "#ghBtn:focus-visible"):
            self.assertIn(s, HTML)
        self.assertRegex(HTML, r"(?m)^#brDlg,#ghDlg\{[^}]*max-height[^}]*overflow:auto")
        self.assertRegex(HTML, r"@media \(max-width:600px\)\{#brDlg,#ghDlg")

    def test_ships_as_a_plain_script(self):
        self.assertIn("github_mcp.py", (ROOT / "check-bundle.py").read_text(encoding="utf-8"))
        self.assertNotIn("github_mcp", (ROOT / "core-files.txt").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
