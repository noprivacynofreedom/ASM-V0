"""Atlas GitHub MCP server (stdio, newline-delimited JSON-RPC). Standard library only.

Run:  python github_mcp.py

Token: GITHUB_TOKEN or GH_TOKEN, else the output of `gh auth token` (GitHub CLI login).
The token is only sent to api.github.com (or ATLAS_GITHUB_API for GitHub Enterprise / tests).
It is never returned in a tool result.

Tools (repo = "owner/name"):
  read:  github_list_repos, github_list_issues, github_get_issue, github_list_prs, github_get_pr,
         github_get_file, github_list_branches, github_get_checks, github_get_pr_review,
         github_wait_for_review
  write: github_create_issue, github_comment, github_create_branch, github_put_file, github_create_pr
Approval tiers live in mcp_chat.TOOL_TIERS (reads = read, writes = consequential: they post on GitHub).
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode, urlparse

API = os.environ.get("ATLAS_GITHUB_API", "https://api.github.com").rstrip("/")
MAX_TEXT = 20000
MAX_FINDING = 1500          # one review finding, so a few long ones cannot push the others out of the result
MAX_SUMMARY = 6000          # one part of a review summary; the result says how to read the next part
TOOL_LIMIT_S = 60           # the chat tool loop gives a tool call 60 s (run_tool_loop, tool_timeout default)
MAX_WAIT_S = 45             # so one wait, with its grace period, stays below that
READ_BUDGET_S = 45          # github_get_pr_review: all its requests together
WAIT_GRACE_S = 8            # the last read of a wait may run this long past the wait, still below 60 s
MAX_PAGES = 20              # 2000 reviews or comments: more than any real pull request, and it ends a bad loop
_DEADLINE = None            # set by github_wait_for_review: no request starts or runs past this moment
DEFAULT_REVIEWER = "coderabbitai"
CI_PASS = ("success", "skipped", "neutral")
REPO_RE = re.compile(r"(?!\.+/)[A-Za-z0-9_.-]{1,100}/(?!\.+$)[A-Za-z0-9_.-]{1,100}")  # no "." / ".." parts
_TOKEN = None


class _TimeUp(RuntimeError):
    """The wait of github_wait_for_review is over. Raised before a request, never in the middle of a write."""


def _check_api_url(url):
    """The bearer token may only go over https (loopback http allowed for local tests) - CWE-319."""
    u = urlparse(url)
    if u.scheme == "https" and u.hostname:
        return url
    if u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1"):
        return url
    raise RuntimeError("ATLAS_GITHUB_API must be an https:// URL (http:// only for loopback)")


_check_api_url(API)
API_HOST = urlparse(API).hostname
# gh stores logins under the web host (github.com), and its keyring lookup does not map api.github.com to it.
GH_LOGIN_HOST = "github.com" if API_HOST == "api.github.com" else API_HOST


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects with the Authorization header attached - CWE-201."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def log(msg):
    sys.stderr.write(f"[github_mcp] {msg}\n")
    sys.stderr.flush()


def token():
    global _TOKEN
    if _TOKEN is None:
        _TOKEN = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
        if not _TOKEN and shutil.which("gh"):
            try:
                _TOKEN = subprocess.run(["gh", "auth", "token", "--hostname", GH_LOGIN_HOST], capture_output=True, text=True, timeout=15).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                _TOKEN = ""
    if not _TOKEN:
        raise RuntimeError("No GitHub token: set GITHUB_TOKEN, or run `gh auth login` on this PC.")
    return _TOKEN


def api(method, path, body=None, query=None):
    """One GitHub request. Inside github_wait_for_review the whole request (token lookup, connect, and every
    byte of the answer) ends at the deadline by the wall clock: a socket timeout alone does not do that, because
    a server that sends a few bytes now and then never trips it."""
    if _DEADLINE is None:
        return _request(method, path, body, query, 30)
    left = _DEADLINE - time.monotonic()
    if left <= 0:
        raise _TimeUp("the wait is over")
    box = {}

    def run():
        try:
            box["value"] = _request(method, path, body, query, max(1.0, min(30.0, left)), _DEADLINE)
        except BaseException as e:  # handed to the caller below
            box["error"] = e

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(left)
    if worker.is_alive():
        raise _TimeUp("the wait is over")  # the wait only reads, so a request left behind changes nothing
    if "error" in box:
        raise box["error"]
    return box["value"]


def _request(method, path, body, query, timeout, deadline=None):
    url = API + path + ("?" + urlencode(query) if query else "")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + token(), "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "atlas-chat", "Content-Type": "application/json"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            if deadline is None:
                raw = r.read()
            else:  # in parts, so a slow stream stops at the deadline and not at its own end
                parts = []
                while True:
                    if time.monotonic() >= deadline:
                        raise _TimeUp("the wait is over")
                    part = r.read1(65536)
                    if not part:
                        break
                    parts.append(part)
                raw = b"".join(parts)
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("message", "")
        except (ValueError, AttributeError):
            msg = ""
        raise RuntimeError(f"GitHub {e.code}: {msg or e.reason}") from None
    except (TimeoutError, urllib.error.URLError) as e:
        if deadline is not None and method.upper() == "GET" and time.monotonic() >= deadline - 0.5:
            raise _TimeUp("the wait is over") from None  # a read that ran into the end of the wait, not an error
        if method.upper() != "GET":
            raise RuntimeError("GitHub write outcome UNCERTAIN (timeout/connection lost); check GitHub before retrying "
                               "so the action is not duplicated") from None
        raise RuntimeError(f"GitHub request failed: {getattr(e, 'reason', e)}") from None
    return json.loads(raw) if raw else {}


def repo(a):
    r = str(a.get("repo") or "").strip()
    if not REPO_RE.fullmatch(r):
        raise ValueError('repo must be "owner/name"')
    return "/repos/" + r


def num(a, key="number"):
    try:
        n = int(a.get(key))
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number") from None
    if n < 1:
        raise ValueError(f"{key} must be 1 or more")
    return n


def need(a, key):
    v = str(a.get(key) or "").strip()
    if not v:
        raise ValueError(f"{key} is required")
    return v


def file_path(a):
    p = need(a, "path").strip("/")
    if any(part in ("", ".", "..") for part in p.split("/")):
        raise ValueError("path must be a plain repo path, no '.' or '..' parts")
    return quote(p)


def lim(a):
    try:
        return max(1, min(100, int(a.get("limit") or 30)))
    except (TypeError, ValueError):
        return 30


def lines(items, fmt):
    return "\n".join(fmt(x) for x in items) or "(none)"


def cut(text):
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "\n...[truncated]"


# ---- read tools ----
def github_list_repos(a):
    owner = str(a.get("owner") or "").strip()
    q = {"per_page": lim(a), "sort": "updated"}
    rows = api("GET", f"/users/{quote(owner, safe='')}/repos" if owner else "/user/repos", query=q)
    return lines(rows, lambda r: f"{r['full_name']}{' (private)' if r.get('private') else ''} - {r.get('description') or ''}")


def github_list_issues(a):
    q = {"state": a.get("state") or "open", "per_page": lim(a)}
    rows = [r for r in api("GET", repo(a) + "/issues", query=q) if "pull_request" not in r]
    return lines(rows, lambda r: f"#{r['number']} [{r['state']}] {r['title']} ({r['user']['login']})")


def github_get_issue(a):
    base = repo(a) + f"/issues/{num(a)}"
    i = api("GET", base)
    comments = api("GET", base + "/comments", query={"per_page": 50})
    out = f"#{i['number']} [{i['state']}] {i['title']}\nby {i['user']['login']}\n\n{i.get('body') or ''}"
    for c in comments:
        out += f"\n\n--- {c['user']['login']}:\n{c.get('body') or ''}"
    return cut(out)


def github_list_prs(a):
    rows = api("GET", repo(a) + "/pulls", query={"state": a.get("state") or "open", "per_page": lim(a)})
    return lines(rows, lambda r: f"#{r['number']} [{r['state']}] {r['title']} ({r['head']['ref']} -> {r['base']['ref']})")


def github_get_pr(a):
    base = repo(a) + f"/pulls/{num(a)}"
    p = api("GET", base)
    files = api("GET", base + "/files", query={"per_page": 100})
    out = (f"#{p['number']} [{p['state']}{', merged' if p.get('merged') else ''}] {p['title']}\n"
           f"{p['head']['ref']} -> {p['base']['ref']} by {p['user']['login']}\n\n{p.get('body') or ''}\n\nFiles:\n")
    out += lines(files, lambda f: f"{f['status']} {f['filename']} (+{f['additions']} -{f['deletions']})")
    return cut(out)


def github_get_file(a):
    q = {"ref": a["ref"]} if a.get("ref") else None
    f = api("GET", repo(a) + "/contents/" + file_path(a), query=q)
    if isinstance(f, list):
        return lines(f, lambda x: f"{x['type']} {x['path']}")
    text = base64.b64decode(f.get("content") or "").decode("utf-8", "replace")
    return cut(f"{f['path']} (sha {f['sha']})\n\n{text}")


def github_list_branches(a):
    rows = api("GET", repo(a) + "/branches", query={"per_page": lim(a)})
    return lines(rows, lambda b: f"{b['name']} {b['commit']['sha'][:8]}{' (protected)' if b.get('protected') else ''}")


def _grace_s():
    # Never above WAIT_GRACE_S: a larger or non-finite value would carry the call past the 60 s tool limit.
    try:
        value = float(os.environ.get("ATLAS_GITHUB_WAIT_GRACE_S", WAIT_GRACE_S))
    except ValueError:
        return float(WAIT_GRACE_S)
    if value != value:  # nan
        return float(WAIT_GRACE_S)
    return min(float(WAIT_GRACE_S), max(0.5, value))


def _poll_s():
    try:
        return max(0.05, float(os.environ.get("ATLAS_GITHUB_POLL_S", "10")))
    except ValueError:
        return 10.0


def _clean(text, limit=MAX_FINDING):
    """Review text for a model: no hidden HTML comments, icons or layout tags, no blank-line runs, capped per finding
    (limit=None: not capped here, the caller pages it)."""
    text = re.sub(r"<!--.*?-->|<picture>.*?</picture>", "", str(text or ""), flags=re.S)
    text = re.sub(r"</?(?:details|summary|dl|dd|br|sub|sup|blockquote)\b[^>]*>", "", text)  # layout tags, keep their text
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip()
    return text if limit is None or len(text) <= limit else text[:limit] + " ...[cut]"


def _is(login, who):
    """True when a GitHub login is the reviewer: "coderabbitai" matches "coderabbitai[bot]"."""
    return str(login or "").lower().replace("[bot]", "") == str(who or "").lower().replace("[bot]", "")


def _newest_checks(r, sha):
    """The newest check run of each name on one commit."""
    rows = api("GET", r + f"/commits/{quote(sha, safe='')}/check-runs", query={"per_page": 100}).get("check_runs", [])
    newest = {}
    for c in rows:
        name = c.get("name") or "?"
        if name not in newest or (c.get("started_at") or "") >= (newest[name].get("started_at") or ""):
            newest[name] = c
    return newest


def _all_pages(path):
    """Every row of a GitHub list. GitHub gives reviews and comments oldest first, 100 a page, so the newest
    finding of a long pull request is on the last page. Returns (rows, complete): complete is False when the
    list is longer than MAX_PAGES pages, so the caller can say that the newest rows are missing."""
    rows = []
    for page in range(1, MAX_PAGES + 1):
        batch = api("GET", path, query={"per_page": 100, "page": page})
        rows.extend(batch)
        if len(batch) < 100:
            return rows, True
    return rows, False


def _pr_head(a):
    p = api("GET", repo(a) + f"/pulls/{num(a)}")
    return p, p["head"]["sha"]


def github_get_checks(a):
    """CI result of a pull request's newest commit (or of a branch, tag or commit in `ref`)."""
    r = repo(a)
    sha = str(a.get("ref") or "").strip() or _pr_head(a)[1]
    newest = _newest_checks(r, sha)
    if not newest:
        return f"No checks on {sha[:8]} yet. CI has not started."
    failed = sorted(n for n, c in newest.items() if c.get("status") == "completed" and c.get("conclusion") not in CI_PASS)
    running = sorted(n for n, c in newest.items() if c.get("status") != "completed")
    verdict = "FAILED" if failed else "RUNNING" if running else "PASSED"
    rows = sorted(newest.items())
    return f"Checks on {sha[:8]}: {verdict}\n" + lines(
        rows, lambda nc: f"{nc[1].get('conclusion') or nc[1].get('status')}: {nc[0]}")


def _review_state(r, sha, who, reviews):
    """'running', 'done' or 'none' for the reviewer on this commit. The reviewer's check run is the live signal
    (CodeRabbit posts one named CodeRabbit); a review left on this exact commit also counts as done."""
    mine = [c for n, c in _newest_checks(r, sha).items()
            if _is((c.get("app") or {}).get("slug"), who) or n.lower() == str(who).lower()]
    if any(c.get("status") != "completed" for c in mine):
        return "running"
    if mine or any(_is((v.get("user") or {}).get("login"), who) and v.get("commit_id") == sha for v in reviews):
        return "done"
    return "none"


def _review_text(a, who):
    """(state, text, head sha) of the reviewer's findings on the pull request's newest commit."""
    r, n = repo(a), num(a)
    p, sha = _pr_head(a)
    base = r + f"/pulls/{n}"
    reviews, all_reviews = _all_pages(base + "/reviews")
    state = _review_state(r, sha, who, reviews)
    comments, all_comments = _all_pages(base + "/comments")
    inline = [c for c in comments
              if _is((c.get("user") or {}).get("login"), who) and not c.get("in_reply_to_id")]
    # A comment on a whole file has no line and is current. A line comment loses its line once that code changed.
    whole_file = [c for c in inline if c.get("subject_type") == "file"]
    on_lines = [c for c in inline if c.get("subject_type") != "file" and c.get("line") is not None]
    outdated = len(inline) - len(whole_file) - len(on_lines)
    summaries = [v for v in reviews if _is((v.get("user") or {}).get("login"), who)
                 and v.get("commit_id") == sha and (v.get("body") or "").strip()]
    label = {"running": "still running", "done": "finished", "none": "not started"}[state]
    out = (f"PR #{p['number']} head {sha[:8]}{' (draft)' if p.get('draft') else ''}. Review by {who}: {label}.\n"
           f"Findings on current code: {len(on_lines) + len(whole_file)}. Findings on lines that changed since: {outdated}.")
    if not (all_reviews and all_comments):
        what = " and ".join(w for w, ok in (("reviews", all_reviews), ("review comments", all_comments)) if not ok)
        out += (f"\nINCOMPLETE: this pull request has more than {MAX_PAGES * 100} {what}. Only the oldest "
                f"{MAX_PAGES * 100} were read, so the newest findings and the counts above may be missing or wrong. "
                "Read the pull request on GitHub.")

    def offset_of(key):
        try:
            return max(0, int(a.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    # A review summary can hold findings that are nowhere else (code outside the changed lines), so it is never
    # cut silently. All summaries of this commit are one text that comes in parts, and it comes BEFORE the line
    # findings, so a pile of long line findings cannot push it out of the result.
    offset = offset_of("summary_offset")
    whole = "\n\n".join(f"--- review summary ({v.get('state', '').lower()})\n{_clean(v.get('body'), limit=None)}"
                        for v in summaries)
    part = whole[offset:offset + MAX_SUMMARY]
    if part:
        out += "\n\n" + (f"--- review summary, from character {offset}\n" if offset else "") + part
        if offset + MAX_SUMMARY < len(whole):
            out += (f"\n...[the summary goes on: {len(whole) - offset - MAX_SUMMARY} more characters. Call "
                    f"github_get_pr_review again with summary_offset={offset + MAX_SUMMARY} to read on.]")
    # Line findings fill what is left of the result. The ones that do not fit are named, not dropped.
    blocks = ([f"\n\n--- {c['path']}:{c['line']}\n{_clean(c.get('body'))}" for c in on_lines]
              + [f"\n\n--- {c['path']} (whole file)\n{_clean(c.get('body'))}" for c in whole_file])
    first = min(offset_of("finding_offset"), len(blocks))
    shown = first
    while shown < len(blocks) and len(out) + len(blocks[shown]) <= MAX_TEXT - 500:
        out += blocks[shown]
        shown += 1
    if first:
        out += f"\n\n[Findings {first + 1} to {shown} of {len(blocks)} are shown.]"
    if shown < len(blocks):
        out += (f"\n\n...[{len(blocks) - shown} more findings do not fit. Call github_get_pr_review again with "
                f"finding_offset={shown} to read them.]")
    if state == "none":
        out += ("\n\nNo review has started on this commit. A draft pull request is not reviewed by itself: "
                f"comment \"@{who} review\" with github_comment to ask for one.")
    return state, cut(out), sha


def github_get_pr_review(a):
    """The reviewer's findings on a pull request, as they are now. Does not wait.
    All its requests together end inside READ_BUDGET_S, so a slow GitHub cannot carry the call past the tool limit."""
    global _DEADLINE
    _DEADLINE = time.monotonic() + READ_BUDGET_S
    try:
        return _review_text(a, str(a.get("reviewer") or DEFAULT_REVIEWER).strip())[1]
    except _TimeUp:
        return (f"INCOMPLETE: GitHub answered too slowly to read the review inside {READ_BUDGET_S} s. "
                "Nothing was read to its end. Call github_get_pr_review again.")
    finally:
        _DEADLINE = None


def github_wait_for_review(a):
    """Wait (at most MAX_WAIT_S) until the reviewer has finished on the newest commit, then return the findings.
    The whole call, its last read included, ends inside MAX_WAIT_S + WAIT_GRACE_S."""
    global _DEADLINE
    who = str(a.get("reviewer") or DEFAULT_REVIEWER).strip()
    try:
        budget = max(0, min(MAX_WAIT_S, int(a.get("wait_s") if a.get("wait_s") is not None else MAX_WAIT_S)))
    except (TypeError, ValueError):
        budget = MAX_WAIT_S
    end = time.monotonic() + budget
    again = "Call github_wait_for_review again."
    text = ""
    _DEADLINE = end + _grace_s()
    try:
        while True:
            state, text, sha = _review_text(a, who)
            if state == "done":
                # A push during these reads makes the result a review of an older commit. Look once more.
                try:
                    head = _pr_head(a)[1]
                except _TimeUp:
                    return (f"NOT VERIFIED: GitHub answered too slowly to check that {sha[:8]} is still the newest "
                            f"commit, so the review below may be of an older commit. {again}\n\n" + text)
                if head == sha:
                    return text
                state, text = "running", (f"A new commit arrived while the review of {sha[:8]} was read, "
                                          "so that review is out of date.")
            if time.monotonic() + _poll_s() > end:
                if state == "running":
                    return text + f"\n\nThe review of the newest commit is not finished after {budget} s. {again}"
                return text
            time.sleep(_poll_s())
    except _TimeUp:
        return (text + "\n\n" if text else "") + f"GitHub answered too slowly to finish inside {budget} s. {again}"
    finally:
        _DEADLINE = None


# ---- write tools (approval: consequential) ----
def github_create_issue(a):
    i = api("POST", repo(a) + "/issues", {"title": need(a, "title"), "body": str(a.get("body") or "")})
    return f"Created issue #{i['number']}: {i['html_url']}"


def github_comment(a):
    c = api("POST", repo(a) + f"/issues/{num(a)}/comments", {"body": need(a, "body")})
    return f"Commented: {c['html_url']}"


def github_create_branch(a):
    r = repo(a)
    src = str(a.get("from") or "").strip() or api("GET", r)["default_branch"]
    sha = api("GET", r + "/git/ref/heads/" + quote(src))["object"]["sha"]
    api("POST", r + "/git/refs", {"ref": "refs/heads/" + need(a, "branch"), "sha": sha})
    return f"Created branch {a['branch']} from {src} ({sha[:8]})"


def github_put_file(a):
    body = {"message": need(a, "message"), "branch": need(a, "branch"),
            "content": base64.b64encode(str(a.get("content", "")).encode("utf-8")).decode()}
    if a.get("sha"):
        body["sha"] = str(a["sha"])  # needed to update an existing file (from github_get_file)
    out = api("PUT", repo(a) + "/contents/" + file_path(a), body)
    return f"Committed {a['path']} to {a['branch']}: {out['commit']['sha'][:8]}"


def github_create_pr(a):
    body = {"title": need(a, "title"), "head": need(a, "head"), "base": need(a, "base"), "body": str(a.get("body") or "")}
    if a.get("draft") is True:
        body["draft"] = True
    p = api("POST", repo(a) + "/pulls", body)
    return f"Opened {'draft ' if body.get('draft') else ''}PR #{p['number']}: {p['html_url']}"


def _s(props=None, required=None):
    return {"type": "object", "properties": props or {}, "required": required or []}


_STR, _INT = {"type": "string"}, {"type": "integer"}
_R = {"repo": {"type": "string", "description": 'owner/name, e.g. "octocat/hello-world"'}}
_STATE = {"type": "string", "enum": ["open", "closed", "all"]}
TOOLS = [
    ("github_list_repos", "List repositories of the signed-in user, or of an owner.", _s({"owner": _STR, "limit": _INT})),
    ("github_list_issues", "List issues (not PRs) of a repo.", _s({**_R, "state": _STATE, "limit": _INT}, ["repo"])),
    ("github_get_issue", "Read one issue with its comments.", _s({**_R, "number": _INT}, ["repo", "number"])),
    ("github_list_prs", "List pull requests of a repo.", _s({**_R, "state": _STATE, "limit": _INT}, ["repo"])),
    ("github_get_pr", "Read one pull request with its changed files.", _s({**_R, "number": _INT}, ["repo", "number"])),
    ("github_get_file", "Read a file (or list a folder) at a branch, tag or commit.", _s({**_R, "path": _STR, "ref": _STR}, ["repo", "path"])),
    ("github_list_branches", "List branches of a repo.", _s({**_R, "limit": _INT}, ["repo"])),
    ("github_get_checks", "CI result (PASSED, RUNNING or FAILED) of a pull request's newest commit. Pass number, or ref for a branch or commit.", _s({**_R, "number": _INT, "ref": _STR}, ["repo"])),
    ("github_get_pr_review", "Read the code review findings on a pull request (CodeRabbit by default). Does not wait. A long review comes in parts: pass summary_offset or finding_offset as the result says.", _s({**_R, "number": _INT, "reviewer": _STR, "summary_offset": _INT, "finding_offset": _INT}, ["repo", "number"])),
    ("github_wait_for_review", "Wait up to 45 seconds for the code review of a pull request's newest commit, then return the findings. Call again while it says still running.", _s({**_R, "number": _INT, "reviewer": _STR, "wait_s": _INT}, ["repo", "number"])),
    ("github_create_issue", "Open a new issue.", _s({**_R, "title": _STR, "body": _STR}, ["repo", "title"])),
    ("github_comment", "Comment on an issue or pull request.", _s({**_R, "number": _INT, "body": _STR}, ["repo", "number", "body"])),
    ("github_create_branch", "Create a branch from another branch (default: the repo's default branch).", _s({**_R, "branch": _STR, "from": _STR}, ["repo", "branch"])),
    ("github_put_file", "Create or update one file with a commit on a branch. Pass sha to update an existing file.", _s({**_R, "path": _STR, "content": _STR, "message": _STR, "branch": _STR, "sha": _STR}, ["repo", "path", "content", "message", "branch"])),
    ("github_create_pr", "Open a pull request from head into base.", _s({**_R, "title": _STR, "head": _STR, "base": _STR, "body": _STR, "draft": {"type": "boolean"}}, ["repo", "title", "head", "base"])),
]
_FN = {name: globals()[name] for name, _, _ in TOOLS}


def handle(msg):
    """Return a response dict, or None for notifications."""
    method, rid = msg.get("method"), msg.get("id")
    if rid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2024-11-05",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "atlas-github", "version": "1.0"}}
    elif method == "tools/list":
        result = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, d, s in TOOLS]}
    elif method == "tools/call":
        params = msg.get("params") or {}
        fn = _FN.get(params.get("name"))
        if fn is None:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": f"unknown tool {params.get('name')}"}}
        try:
            result = {"content": [{"type": "text", "text": str(fn(params.get("arguments") or {}))}]}
        except Exception as exc:  # noqa: BLE001
            result = {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def main():
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict):
            resp = handle(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    main()
