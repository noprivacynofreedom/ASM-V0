"""Run any HexStrike tool as a job with a real state, live output and cancel.

All tools are wired through HexStrike's own MCP functions (`hexstrike_mcp.py`), which already map
every input to its server route. A job calls that function in its own thread and sends its requests
to the server in the same thread, so the commands the tool starts can be tied to the job.

A percentage is reported only when the running program prints one. HexStrike's own `progress` value
is elapsed time divided by the timeout, so it is not used.
"""
import asyncio
import inspect
import itertools
import json
import os
import re
import threading
import time
import uuid

import psutil

import atlas_watch
import atlas_driver

OUTPUT_LIMIT = 20_000
RESULT_LIMIT = 100_000
MAX_RUNNING = 8
KEEP_JOBS = 100
NOT_PROGRAMS = {"echo", "cd", "timeout"}

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
PROGRAM = re.compile(
    r"""(?:command|cmd|[a-z_]*_cmd|[a-z_]*command)\s*=\s*(?:\[\s*)?f?["']\s*([A-Za-z0-9_./-]+)""")
API_CALL = re.compile(r"""safe_(?:post|get)\(\s*f?["'](api/[^"']+)""")
PERCENT_PATTERNS = (
    (re.compile(r"(\d+(?:\.\d+)?)% done"), False),                      # nmap, masscan
    (re.compile(r"Progress\.+:\s*\d+/\d+\s*\((\d+(?:\.\d+)?)%\)"), False),  # hashcat
    (re.compile(r"Progress:\s*\[?(\d+)\s*/\s*(\d+)"), True),            # ffuf, gobuster
)

current = threading.local()


def percent_from(text):
    """The newest progress figure the program printed, or None."""
    best_at, value = -1, None
    for pattern, is_ratio in PERCENT_PATTERNS:
        for match in pattern.finditer(text):
            if match.end() <= best_at:
                continue
            if is_ratio:
                total = int(match.group(2))
                if not total:
                    continue
                number = 100 * int(match.group(1)) / total
            else:
                number = float(match.group(1))
            best_at, value = match.end(), round(min(number, 100.0), 1)
    return value


def kill_tree(process):
    try:
        parent = psutil.Process(process.pid)
        family = parent.children(recursive=True) + [parent]
    except psutil.NoSuchProcess:
        return
    for member in family:
        try:
            member.kill()
        except psutil.NoSuchProcess:
            pass


class Job:
    def __init__(self, number, tool, args, scope, stop_out_of_scope=False):
        self.id = uuid.uuid4().hex[:12]
        self.number, self.tool, self.args = number, tool, args
        self.started, self.ended = time.time(), None
        self.runs = []  # one EnhancedCommandExecutor per command the tool started
        self.cancelled = False
        self.state, self.result, self.error = "running", None, None
        self.stop_reason = None
        # Live "what is being touched" view.
        self.feed = atlas_watch.Feed()
        self.activity = atlas_watch.Activity(scope, self.feed)
        self.stop_out_of_scope = stop_out_of_scope
        self.watch_lock = threading.Lock()
        self.read, self.found, self.pids, self.sockets = {}, set(), set(), {}

    def output(self):
        parts = []
        for run in list(self.runs):
            parts.append("$ %s\n%s%s" % (run.command, run.stdout_data, run.stderr_data))
        text = ANSI.sub("", "\n".join(parts)).replace("\r\n", "\n").replace("\r", "\n")
        return text

    def summary(self):
        runs = list(self.runs)
        return {
            "id": self.id,
            "tool": self.tool,
            "state": self.state,
            "cancel_requested": self.cancelled,
            "elapsed": round((self.ended or time.time()) - self.started, 1),
            "started": self.started,
            "command": runs[-1].command if runs else None,
            "commands_run": len(runs),
            "exit_code": runs[-1].return_code if runs else None,
            "timed_out": any(run.timed_out for run in runs),
            **self.activity.counts(),
        }

    def detail(self):
        output = self.output()
        return {
            **self.summary(),
            "percent": percent_from(output),
            "output": output[-OUTPUT_LIMIT:],
            "output_lines": output.count("\n"),
            "output_truncated": len(output) > OUTPUT_LIMIT,
            "result": self.result,
            "error": self.error,
            "scope": self.activity.scope.entries,
            "activity": self.activity.snapshot(),
            "events": self.feed.tail(),
        }


def outcome(job, result):
    """(state, error text) from what the tool returned."""
    if job.cancelled:
        return "cancelled", job.stop_reason
    exit_code = job.runs[-1].return_code if job.runs else None
    if isinstance(result, dict):
        error = result.get("error")
        success = result.get("success")
        if success is False or (error and success is not True):
            if exit_code == 127:
                error = error or "A program this tool needs is not installed (exit 127)."
            return "failed", str(error) if error else None
        if success is True:
            return "succeeded", None
    return ("failed" if exit_code not in (0, None) else "succeeded"), None


def local_client(mcp_module, server, base_url):
    """HexStrike's MCP client, calling the server's routes in this process and thread."""

    def reply(response):
        body = response.get_json(silent=True)
        if response.status_code >= 400:
            detail = (body or {}).get("error") if isinstance(body, dict) else None
            return {"success": False, "error": "HTTP %d: %s" % (response.status_code, detail or "request failed")}
        return body if body is not None else {"success": True, "text": response.get_data(as_text=True)}

    class Client(mcp_module.HexStrikeClient):
        def __init__(self):  # the original opens a network connection here
            self.server_url, self.timeout = base_url, 300

        def safe_get(self, endpoint, params=None):
            return reply(server.app.test_client().get(
                "/" + endpoint, query_string=params or {}, base_url=base_url))

        def safe_post(self, endpoint, json_data):
            return reply(server.app.test_client().post("/" + endpoint, json=json_data, base_url=base_url))

    return Client()


def describe_tools(mcp, server, installed):
    shape = lambda path: re.sub(r"<[^>]*>|\{[^}]*\}", "<>", "/" + path.lstrip("/"))
    routes = {shape(rule.rule): server.app.view_functions[rule.endpoint]
              for rule in server.app.url_map.iter_rules()}
    tools = []
    for listed in asyncio.run(mcp.list_tools()):
        source = inspect.getsource(mcp._tool_manager.get_tool(listed.name).fn)
        programs, broken = set(), None
        for call in API_CALL.findall(source):
            view = routes.get(shape(call))
            if view is None:
                broken = "HexStrike has no route %s." % shape(call)
                continue
            programs.update(p for p in PROGRAM.findall(inspect.getsource(view))
                            if p not in NOT_PROGRAMS and not p[0].isupper())
        programs = sorted(programs)
        tools.append({
            "name": listed.name,
            "description": " ".join((listed.description or "").split("Args:")[0].split()),
            "input": {"properties": listed.inputSchema.get("properties", {}),
                      "required": listed.inputSchema.get("required", [])},
            "programs": programs,
            "missing": [p for p in programs if not installed(p)],
            "broken": broken,
        })
    return tools


def check_args(schema, args):
    """Return (clean args, error text)."""
    properties = schema.get("properties", {})
    unknown = sorted(set(args) - set(properties))
    if unknown:
        return None, "Unknown input: %s" % ", ".join(unknown)
    missing = [name for name in schema.get("required", []) if args.get(name) in (None, "")]
    if missing:
        return None, "Missing required input: %s" % ", ".join(missing)
    kinds = {"string": str, "boolean": bool, "integer": int, "number": (int, float),
             "object": dict, "array": list}
    for name, value in args.items():
        wanted = kinds.get(properties[name].get("type"))
        if wanted and (not isinstance(value, wanted) or (isinstance(value, bool) and wanted is not bool)):
            return None, "Input %s must be of type %s" % (name, properties[name]["type"])
    return args, None


def install(server, mcp_module, port, installed, capture=None):
    mcp = mcp_module.setup_mcp_server(local_client(mcp_module, server, "http://127.0.0.1:%d" % port))
    jobs, lock, numbers = {}, threading.Lock(), itertools.count(1)
    if capture is None:  # only the container may sniff packets; a normal PC samples connections
        capture = os.environ.get("ATLAS_HEXSTRIKE_CONTAINER") == "1"

    def cancel_job(job, reason=None):
        if job.state != "running":
            return
        if not job.cancelled:
            job.cancelled = True
            if reason:
                job.stop_reason = "Stopped: %s." % reason
                job.feed.add("scope", "STOPPED: %s." % reason)
        # Re-attempt on every call: a kill that failed (e.g. AccessDenied) leaves the process alive,
        # so a later cancel can still stop it. It stays idempotent for processes already gone.
        survived = False
        for run in list(job.runs):
            if run.process is not None and run.process.poll() is None:
                try:
                    kill_tree(run.process)
                except Exception:
                    survived = True
        if survived:
            job.feed.add("scope", "Some processes could not be stopped yet; retry to stop them.")

    monitor = atlas_watch.Monitor(port, lambda: list(jobs.values()), cancel_job, capture)

    execute = server.EnhancedCommandExecutor.execute

    def tracked_execute(executor):
        job = getattr(current, "job", None)
        if job is None:
            return execute(executor)
        if job.cancelled:  # stops retries and the later commands of a multi-step tool
            return {"success": False, "stdout": "", "stderr": "Cancelled", "return_code": -1,
                    "timed_out": False, "execution_time": 0}
        if executor.command.startswith("nmap ") and "--stats-every" not in executor.command:
            executor.command = "nmap --stats-every 3s " + executor.command[5:]  # real progress
        job.runs.append(executor)
        return execute(executor)

    server.EnhancedCommandExecutor.execute = tracked_execute
    run_command = server.execute_command

    def execute_command(command, use_cache=True):
        # A job must really run. A cached reply would look like a run that never happened.
        return run_command(command, use_cache=use_cache and getattr(current, "job", None) is None)

    server.execute_command = execute_command

    def work(job):
        current.job = job
        monitor.label(job)
        scope_line = ", ".join(job.activity.scope.entries) or "none set — nothing judged in or out"
        job.feed.add("run", "Started %s. Scope: %s. %s"
                     % (job.tool, scope_line, job.activity.source_detail))
        if job.activity.scope.unresolved:
            job.feed.add("scope", "These scope names did not resolve: %s"
                         % ", ".join(job.activity.scope.unresolved))
        new_state, new_error, new_result = "failed", None, job.result
        try:
            result = mcp._tool_manager.get_tool(job.tool).fn(**job.args)
            new_state, new_error = outcome(job, result)
            new_result = json.dumps(result, indent=2, default=str)[:RESULT_LIMIT]
        except Exception as error:  # a broken tool must end its job, not hang it
            new_state = "cancelled" if job.cancelled else "failed"
            new_error = job.stop_reason or "%s: %s" % (type(error).__name__, error)
        finally:
            monitor.finish(job)  # flush the last output and any late packets while still "running"
            counts = job.activity.counts()
            job.feed.add("end", "Run %s. %d addresses contacted, %d outside scope."
                         % (new_state, counts["touched"], counts["outside_scope"]))
            job.ended = time.time()
            # Publish the terminal state last, as one snapshot, so a poll cannot see the job as
            # finished before its result, final activity and end event are recorded.
            job.error, job.result = new_error, new_result
            job.state = new_state
            current.job = None

    described = {}

    def tool_table():
        # Checked again after 5 s, so a newly installed program shows up without a restart.
        if time.time() - described.get("at", 0) > 5:
            described.update(at=time.time(), tools=describe_tools(mcp, server, installed))
        return described["tools"]

    app, jsonify, request = server.app, server.jsonify, server.request

    @app.route("/atlas/tools", methods=["GET"])
    def atlas_tools():
        return jsonify({"tools": tool_table()})

    @app.route("/atlas/jobs", methods=["GET"])
    def atlas_jobs():
        with lock:
            rows = sorted(jobs.values(), key=lambda job: job.number, reverse=True)
        return jsonify({"jobs": [job.summary() for job in rows]})

    @app.route("/atlas/jobs", methods=["POST"])
    def atlas_start():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "request body must be a JSON object."}), 400
        tool = next((t for t in tool_table() if t["name"] == data.get("tool")), None)
        if tool is None:
            return jsonify({"error": "Unknown tool: %s" % data.get("tool")}), 404
        if tool["broken"]:
            return jsonify({"error": tool["broken"]}), 409
        raw_args = data.get("args", {})  # [] or null is an error, not "no inputs"
        if not isinstance(raw_args, dict):
            return jsonify({"error": "args must be a JSON object."}), 400
        args, problem = check_args(tool["input"], raw_args)
        if problem:
            return jsonify({"error": problem}), 400
        raw_scope = data.get("scope", [])
        if not isinstance(raw_scope, list):
            return jsonify({"error": "scope must be a list of hosts, addresses, ranges or URLs."}), 400
        try:
            scope = atlas_watch.Scope(raw_scope)
        except atlas_watch.ScopeError as error:
            return jsonify({"error": str(error)}), 400
        with lock:
            if sum(job.state == "running" for job in jobs.values()) >= MAX_RUNNING:
                return jsonify({"error": "%d jobs are already running." % MAX_RUNNING}), 429
            job = Job(next(numbers), tool["name"], args, scope,
                      stop_out_of_scope=bool(data.get("stop_out_of_scope")))
            jobs[job.id] = job
            finished = sorted((j for j in jobs.values() if j.state != "running"), key=lambda j: j.number)
            for old in finished[:max(0, len(jobs) - KEEP_JOBS)]:
                del jobs[old.id]
        threading.Thread(target=work, args=(job,), daemon=True).start()
        return jsonify(job.detail())

    @app.route("/atlas/jobs/<job_id>", methods=["GET"])
    def atlas_job(job_id):
        job = jobs.get(job_id)
        if job is None:
            return jsonify({"error": "No such job"}), 404
        detail = job.detail()
        # A finished run carries its analysis and the next steps for the guided driver. The
        # tool table gives the real input names, so every suggestion is runnable as-is.
        if job.state != "running":
            specs = {t["name"]: t["input"] for t in tool_table()}
            detail["analysis"] = atlas_driver.analyze(
                job.tool, job.args, job.output(), job.result or "", specs)
        return jsonify(detail)

    @app.route("/atlas/jobs/<job_id>/cancel", methods=["POST"])
    def atlas_cancel(job_id):
        job = jobs.get(job_id)
        if job is None:
            return jsonify({"error": "No such job"}), 404
        cancel_job(job)
        return jsonify(job.detail())

    return monitor
