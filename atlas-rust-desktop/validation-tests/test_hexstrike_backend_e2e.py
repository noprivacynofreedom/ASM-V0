"""Live end-to-end check of the HexStrike backend, started the way Atlas expects it.

It starts tools/hexstrike_serve.py on a free loopback port and makes the same HTTP calls the CTF
dashboard makes through the Rust `hexstrike_proxy` command.

It skips when the HexStrike checkout (a separate third-party clone, `hexstrike-ai/`) or its Python
packages are not on this machine. Set HEXSTRIKE_DIR to point at another clone.
"""
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

LAUNCHER = Path(__file__).resolve().parents[1] / "tools" / "hexstrike" / "hexstrike_serve.py"
NEEDS = ("flask", "requests", "psutil", "bs4", "selenium", "aiohttp", "mitmproxy")


def find_checkout():
    override = os.environ.get("HEXSTRIKE_DIR")
    if override:
        return Path(override)
    for parent in Path(__file__).resolve().parents:
        if (parent / "hexstrike-ai" / "hexstrike_server.py").is_file():
            return parent / "hexstrike-ai"
    return None


CHECKOUT = find_checkout()
MISSING = [name for name in NEEDS if importlib.util.find_spec(name) is None]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipIf(CHECKOUT is None, "no hexstrike-ai checkout on this machine")
@unittest.skipIf(MISSING, "HexStrike packages missing: %s" % ", ".join(MISSING))
class HexstrikeBackendE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        cls.log = tempfile.TemporaryFile()
        cls.server = subprocess.Popen(
            [sys.executable, "-B", str(LAUNCHER), "--port", str(cls.port), "--dir", str(CHECKOUT)],
            stdout=cls.log, stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 60
        while time.time() < deadline and cls.server.poll() is None:
            try:
                socket.create_connection(("127.0.0.1", cls.port), timeout=0.5).close()
                return
            except OSError:
                time.sleep(0.25)
        cls.log.seek(0)
        tail = cls.log.read()[-1500:].decode("utf-8", "replace")
        cls.tearDownClass()
        raise AssertionError("HexStrike did not start:\n" + tail)

    @classmethod
    def tearDownClass(cls):
        if cls.server.poll() is None:
            cls.server.kill()
            cls.server.wait(10)
        cls.log.close()

    def call(self, path, body=None, headers=None, timeout=30):
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path),
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"{}")

    def test_health_is_fast_enough_for_the_dashboard_poll(self):
        started = time.time()
        status, body = self.call("/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "healthy")
        # The dashboard polls every 6 seconds.
        self.assertLess(time.time() - started, 5)
        # `echo` is not in the tool list; every entry must be a plain yes/no.
        self.assertTrue(all(isinstance(v, bool) for v in body["tools_status"].values()))

    def test_run_command_returns_output_and_exit_code(self):
        status, body = self.call("/api/command", {"command": "echo atlas-e2e", "use_cache": False})
        self.assertEqual(status, 200)
        self.assertTrue(body["success"])
        self.assertEqual(body["stdout"].strip(), "atlas-e2e")
        self.assertEqual(body["return_code"], 0)

    def test_a_running_command_is_listed_and_kill_stops_it(self):
        command = '"%s" -c "import time; time.sleep(40)"' % sys.executable
        finished = {}

        def run():
            finished["reply"] = self.call(
                "/api/command", {"command": command, "use_cache": False}, timeout=60)

        started = time.time()
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        pid, status, body = None, None, None
        while pid is None and time.time() - started < 10:
            time.sleep(0.25)
            status, body = self.call("/api/processes/list")
            self.assertEqual(status, 200, body)
            pid = next((p for p, info in body["active_processes"].items()
                        if "time.sleep(40)" in info["command"]), None)
        self.assertIsNotNone(pid, body)
        self.assertIn("runtime_formatted", body["active_processes"][pid])

        status, body = self.call("/api/processes/terminate/%s" % pid, {})
        self.assertEqual(status, 200, body)
        # The command request must return soon after Kill, not after the full 40 seconds.
        worker.join(15)
        self.assertFalse(worker.is_alive(), "Kill left the command running")
        self.assertFalse(finished["reply"][1]["success"])
        self.assertLess(time.time() - started, 25)

    def test_a_web_page_cannot_use_the_server(self):
        run = {"command": "echo should-not-run", "use_cache": False}
        # A browser sends Origin on cross-site requests. The Rust proxy sends none.
        status, _ = self.call("/api/command", run, headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        # DNS rebinding: the attacker's own host name resolves to 127.0.0.1.
        status, _ = self.call("/api/command", run, headers={"Host": "evil.example:%d" % self.port})
        self.assertEqual(status, 403)

    def wait_for(self, job, test, seconds=20):
        deadline = time.time() + seconds
        while True:
            status, body = self.call("/atlas/jobs/%s" % job)
            self.assertEqual(status, 200, body)
            if test(body):
                return body
            self.assertLess(time.time(), deadline, body)
            time.sleep(0.2)

    def start(self, tool, args):
        status, body = self.call("/atlas/jobs", {"tool": tool, "args": args})
        self.assertEqual(status, 200, body)
        return body["id"]

    def python_command(self, name, source):
        script = Path(tempfile.gettempdir()) / ("atlas_hx_%s.py" % name)
        script.write_text(source, encoding="utf-8")
        return '"%s" -u "%s"' % (sys.executable, script)

    def test_every_dashboard_tool_is_listed_with_its_inputs_and_programs(self):
        status, body = self.call("/atlas/tools", timeout=60)
        self.assertEqual(status, 200)
        tools = {tool["name"]: tool for tool in body["tools"]}
        registry = (LAUNCHER.parents[2] / "src/features/ctf/data/hexstrikeTools.ts").read_text("utf-8")
        shown = set(re.findall(r'"mcpTool": "([^"]+)"', registry))
        self.assertEqual(shown - set(tools), set())
        nmap = tools["nmap_scan"]
        self.assertEqual(nmap["input"]["required"], ["target"])
        self.assertEqual(nmap["programs"], ["nmap"])
        self.assertIsInstance(nmap["missing"], list)
        # HexStrike has no route behind this one. It must say so, not fail on Run.
        self.assertIn("route", tools["burpsuite_scan"]["broken"])

    def test_a_job_shows_live_output_real_progress_and_the_exit_code(self):
        command = self.python_command("progress", (
            "import time\n"
            "print('Progress: [3/10]', flush=True)\n"
            "time.sleep(4)\n"
            "print('atlas-done', flush=True)\n"))
        job = self.start("execute_command", {"command": command, "use_cache": False})
        live = self.wait_for(job, lambda j: "Progress: [3/10]" in j["output"])
        self.assertEqual(live["state"], "running")
        self.assertEqual(live["percent"], 30.0)
        self.assertNotIn("atlas-done", live["output"])
        end = self.wait_for(job, lambda j: j["state"] != "running")
        self.assertEqual((end["state"], end["exit_code"]), ("succeeded", 0))
        self.assertIn("atlas-done", end["output"])
        self.assertGreaterEqual(end["elapsed"], 3.5)

    def test_no_percent_is_invented(self):
        command = self.python_command("quiet", "import time\nprint('hello', flush=True)\ntime.sleep(3)\n")
        job = self.start("execute_command", {"command": command, "use_cache": False})
        live = self.wait_for(job, lambda j: "hello" in j["output"])
        self.assertIsNone(live["percent"])
        self.wait_for(job, lambda j: j["state"] != "running")

    def test_a_failing_command_is_reported_as_failed(self):
        command = self.python_command("fail", "import sys\nsys.exit(3)\n")
        job = self.start("execute_command", {"command": command, "use_cache": False})
        end = self.wait_for(job, lambda j: j["state"] != "running")
        self.assertEqual((end["state"], end["exit_code"]), ("failed", 3))

    def test_cancel_stops_the_job(self):
        command = self.python_command("long", "import time\nprint('up', flush=True)\ntime.sleep(40)\n")
        started = time.time()
        job = self.start("execute_command", {"command": command, "use_cache": False})
        self.wait_for(job, lambda j: "up" in j["output"])
        status, body = self.call("/atlas/jobs/%s/cancel" % job, {})
        self.assertEqual(status, 200, body)
        end = self.wait_for(job, lambda j: j["state"] != "running", 15)
        self.assertEqual(end["state"], "cancelled")
        self.assertLess(time.time() - started, 25)
        status, body = self.call("/atlas/jobs")
        self.assertIn(job, [row["id"] for row in body["jobs"]])

    def test_bad_requests_are_refused(self):
        self.assertEqual(self.call("/atlas/jobs", {"tool": "no_such_tool", "args": {}})[0], 404)
        status, body = self.call("/atlas/jobs", {"tool": "nmap_scan", "args": {}})
        self.assertEqual(status, 400)
        self.assertIn("target", body["error"])
        status, body = self.call("/atlas/jobs", {"tool": "nmap_scan", "args": {"target": "x", "nope": 1}})
        self.assertEqual(status, 400)
        self.assertIn("nope", body["error"])
        self.assertEqual(self.call("/atlas/jobs/unknown")[0], 404)

    def touching_run(self, seconds, **options):
        """A run that really connects to a listener on this PC. Returns (job id, port)."""
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        command = self.python_command("touch_%d" % port, (
            "import socket, time\n"
            "link = socket.create_connection(('127.0.0.1', %d))\n"
            "time.sleep(%d)\n" % (port, seconds)))
        status, body = self.call("/atlas/jobs", {
            "tool": "execute_command", "args": {"command": command, "use_cache": False}, **options})
        self.assertEqual(status, 200, body)
        return body["id"], port

    def test_the_live_view_flags_a_target_outside_scope_while_it_runs(self):
        job, port = self.touching_run(4, scope=["10.9.9.9"])
        live = self.wait_for(job, lambda j: j["activity"]["outside_scope"] == 1)
        self.assertEqual(live["state"], "running")
        self.assertEqual(live["activity"]["source"], "sockets")
        row = live["activity"]["targets"][0]
        self.assertEqual((row["ip"], row["status"]), ("127.0.0.1", "out"))
        self.assertIn("%d/tcp" % port, row["ports"])
        warnings = [e["text"] for e in live["events"] if e["kind"] == "scope"]
        self.assertTrue(any("OUTSIDE SCOPE" in text and "127.0.0.1" in text for text in warnings), live["events"])
        end = self.wait_for(job, lambda j: j["state"] != "running")
        self.assertEqual(end["events"][-1]["kind"], "end")
        self.assertIn("1 outside scope", end["events"][-1]["text"])
        status, body = self.call("/atlas/jobs")
        mine = next(row for row in body["jobs"] if row["id"] == job)
        self.assertEqual((mine["touched"], mine["outside_scope"]), (1, 1))

    def test_a_target_inside_scope_is_not_flagged(self):
        job, _ = self.touching_run(3, scope=["127.0.0.1"])
        end = self.wait_for(job, lambda j: j["state"] != "running")
        self.assertEqual((end["activity"]["touched"], end["activity"]["outside_scope"]), (1, 0))
        console = "\n".join(e["text"] for e in end["events"])
        self.assertIn("Contacting 127.0.0.1 (in scope", console)
        self.assertNotIn("OUTSIDE", console)

    def test_a_run_can_be_stopped_the_moment_it_leaves_scope(self):
        started = time.time()
        job, _ = self.touching_run(40, scope=["10.9.9.9"], stop_out_of_scope=True)
        end = self.wait_for(job, lambda j: j["state"] != "running", 20)
        self.assertEqual(end["state"], "cancelled")
        self.assertIn("outside the scope", end["error"])
        self.assertLess(time.time() - started, 25)

    def test_the_console_narrates_the_run_as_it_happens(self):
        command = self.python_command("find", (
            "import time\n"
            "print('Discovered open port 22/tcp on 10.0.0.5', flush=True)\n"
            "time.sleep(4)\n"))
        job = self.start("execute_command", {"command": command, "use_cache": False})
        live = self.wait_for(job, lambda j: any(
            e["text"] == "Found open port 22/tcp on 10.0.0.5" for e in j["events"]))
        self.assertEqual(live["state"], "running")
        end = self.wait_for(job, lambda j: j["state"] != "running")
        kinds = [e["kind"] for e in end["events"]]
        self.assertEqual((kinds[0], kinds[-1]), ("run", "end"))
        self.assertIn("command", kinds)
        self.assertEqual(sum(e["text"].startswith("Found open port 22") for e in end["events"]), 1)

    def test_a_scope_that_cannot_be_checked_is_refused(self):
        status, body = self.call("/atlas/jobs", {
            "tool": "execute_command", "args": {"command": "echo no"}, "scope": ["*.example.com"]})
        self.assertEqual(status, 400)
        self.assertIn("Wildcards", body["error"])
        status, body = self.call("/atlas/jobs", {
            "tool": "execute_command", "args": {"command": "echo no"}, "scope": "10.0.0.1"})
        self.assertEqual(status, 400)

    def test_outside_the_container_it_cannot_be_opened_to_the_network(self):
        env = {k: v for k, v in os.environ.items() if k != "ATLAS_HEXSTRIKE_CONTAINER"}
        reply = subprocess.run(
            [sys.executable, "-B", str(LAUNCHER), "--dir", str(CHECKOUT),
             "--host", "0.0.0.0", "--port", str(free_port())],
            capture_output=True, text=True, timeout=30, env=env)
        self.assertNotEqual(reply.returncode, 0)
        self.assertIn("only for the container", reply.stderr)

    def test_only_loopback_is_listening(self):
        import psutil
        hosts = {conn.laddr.ip for conn in psutil.net_connections(kind="tcp")
                 if conn.status == psutil.CONN_LISTEN and conn.laddr.port == self.port}
        self.assertEqual(hosts, {"127.0.0.1"})


if __name__ == "__main__":
    unittest.main()
