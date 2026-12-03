"""Test-only socket guard: no test may reach a live service.

Why: the tests run on the same PC as the open Atlas app. On 2026-11-28 one test started a real
swarm run, which called a cloud model and loaded a local model on the live llama-swap (port 8080).

What it does while a test run is active:
- A connect to another machine, or to a live Atlas port on this PC (DEFAULT_PORTS), is refused
  before it leaves. The code under test sees a normal "connection refused", the same as in CI.
- The test that made the connect then FAILS, with the address and the call stack.
- A connect made outside a test (setUpClass, tearDownClass, module import, a thread between two
  tests) fails the next test that runs. One made after the last test makes the run exit with code 1.
- A connect to any other port on this PC (the fake servers the tests start) works as before.

How it is turned on:
- `test_00_socket_guard.py` in each test folder calls `install()`. The file name sorts first, so
  `python -m unittest discover` loads it before every other test file.
- Child Python processes get it through PYTHONPATH and `sitecustomize.py` in this folder.
- For a single test file, set it by hand:
  `PYTHONPATH=atlas-rust-desktop/validation-tests/live_port_guard ATLAS_SOCKET_GUARD=1 python -m unittest ...`
  (connects are refused; the "test fails" part needs `test_00_socket_guard.py` in the run).

Settings: `ATLAS_SOCKET_GUARD=0` turns it off. `ATLAS_SOCKET_GUARD_PORTS=5800,5801` adds ports.

Limits: it sees Python sockets only (not node or curl), not asyncio on the Windows proactor loop,
and not a child started with `python -I` or with its own `env=` that drops PYTHONPATH.
"""
from __future__ import annotations

import atexit
import ipaddress
import json
import os
import socket
import sys
import tempfile
import threading
import traceback

ENV_ON = "ATLAS_SOCKET_GUARD"
ENV_LOG = "ATLAS_SOCKET_GUARD_LOG"
ENV_PORTS = "ATLAS_SOCKET_GUARD_PORTS"
# circuit bridge, llama-swap, Atlas backend, hardware proxy
DEFAULT_PORTS = (8001, 8080, 8090, 8091)
MESSAGE = "blocked by the Atlas test socket guard"

_HERE = os.path.dirname(os.path.abspath(__file__))
_STDLIB = os.path.dirname(os.path.abspath(os.__file__))
_lock = threading.Lock()
_state = {"sockets": False, "unittest": False, "depth": 0, "checked_upto": 0}
_lost: list[dict] = []  # rows of this process that could not be written to the shared log


def active() -> bool:
    return _state["sockets"]


def blocked_ports() -> set[int]:
    ports = set(DEFAULT_PORTS)
    for part in os.environ.get(ENV_PORTS, "").split(","):
        if part.strip().isdigit():
            ports.add(int(part))
    return ports


def _is_local(host) -> bool:
    """True for this PC only: `localhost`, the empty host, or a numeric loopback / any-address.

    A name such as `127.remote.example` is not numeric, so it is not local.
    """
    host = str(host).strip().strip("[]").lower().split("%", 1)[0]
    if host in ("", "localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_loopback or ip.is_unspecified


def _is_stdlib(filename: str) -> bool:
    if filename.startswith("<") or os.path.abspath(filename) == os.path.abspath(__file__):
        return True
    return os.path.abspath(filename).startswith(_STDLIB) and "site-packages" not in filename


def _write_row(row: dict) -> None:
    """Add one row to the shared log. A row that cannot be written is kept in memory, never dropped."""
    try:
        with _lock, open(os.environ[ENV_LOG], "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except (OSError, KeyError) as exc:
        with _lock:
            _lost.append(dict(row, log_error=str(exc)))


def _refused(address) -> bool:
    """True when this connect must not happen. Records it when so."""
    if not isinstance(address, tuple) or len(address) < 2 or not isinstance(address[1], int):
        return False
    host, port = address[0], address[1]
    if _is_local(host) and port not in blocked_ports():
        return False
    frames = traceback.extract_stack()[:-2]
    own = [f for f in frames if not _is_stdlib(f.filename)] or frames  # the test and Atlas code, not http.client
    stack = ["%s:%d %s" % (os.path.basename(f.filename), f.lineno, f.name) for f in own][-10:]
    _write_row({"host": str(host), "port": port, "pid": os.getpid(), "argv": sys.argv[:2], "stack": stack})
    return True


def mark() -> int:
    """Position in the shared log. Rows after it are new."""
    try:
        return os.path.getsize(os.environ.get(ENV_LOG) or "")
    except OSError:
        return 0


def violations_since(position: int = 0) -> list[dict]:
    """Rows written to the shared log after `position`. A log that cannot be read counts as a violation."""
    path = os.environ.get(ENV_LOG)
    if not path:
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            fh.seek(position)
            return [json.loads(line) for line in fh if line.strip()]
    except (OSError, ValueError) as exc:
        return [{"host": "socket-guard-log", "port": 0, "pid": os.getpid(),
                 "stack": ["cannot read %s: %s" % (path, exc)]}]


def forgive(test) -> None:
    """For a test that dials a live port on purpose: drop the rows it made so far."""
    test._atlas_guard_start = mark()
    test._atlas_guard_lost = len(_lost)


def describe(rows: list[dict], headline: str = "") -> str:
    lines = [headline or "This test tried to reach a live service. Use a fake server or a patch instead."]
    for row in rows[:5]:
        lines.append("  %s:%s  (pid %s)  %s" % (row.get("host"), row.get("port"), row.get("pid"),
                                                " > ".join(row.get("stack", [])[-6:])))
    if len(rows) > 5:
        lines.append("  ... and %d more" % (len(rows) - 5))
    lines.append("See atlas-rust-desktop/validation-tests/live_port_guard/atlas_socket_guard.py")
    return "\n".join(lines)


def _fail_on_violation(test) -> None:
    test._atlas_guard_checked = True
    before = getattr(test, "_atlas_guard_before", [])
    rows = violations_since(getattr(test, "_atlas_guard_start", 0)) + _lost[getattr(test, "_atlas_guard_lost", 0):]
    if before:
        raise test.failureException(describe(
            before + rows, "A live service was dialled before this test started (setUpClass, tearDownClass, "
                           "module import, or a thread of an earlier test). Use a fake server or a patch instead."))
    if rows:
        raise test.failureException(describe(rows))


def _install_sockets() -> None:
    if not os.environ.get(ENV_LOG):
        fd, path = tempfile.mkstemp(prefix="atlas-socket-guard-", suffix=".jsonl")
        os.close(fd)
        os.environ[ENV_LOG] = path
        atexit.register(lambda: os.path.exists(path) and os.remove(path))
    os.environ[ENV_ON] = "1"
    parts = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    if _HERE not in parts:
        os.environ["PYTHONPATH"] = os.pathsep.join([_HERE] + parts)

    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def connect(self, address):
        if _refused(address):
            raise ConnectionRefusedError(10061, MESSAGE)
        return real_connect(self, address)

    def connect_ex(self, address):
        if _refused(address):
            return 10061
        return real_connect_ex(self, address)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex


def _report_at_exit() -> None:
    """Connects made after the last test (tearDownClass, tearDownModule, late threads) fail the run."""
    rows = violations_since(_state["checked_upto"]) + _lost[_state.get("lost_upto", 0):]
    if not rows:
        return
    sys.stderr.write("\nSOCKET GUARD: " + describe(
        rows, "A live service was dialled after the last test ended. The run fails.") + "\n")
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.remove(os.environ.get(ENV_LOG) or "")
    except OSError:
        pass
    os._exit(1)


def _install_unittest() -> None:
    import unittest

    real_run = unittest.TestCase.run

    def run(self, result=None):
        outermost = _state["depth"] == 0
        if outermost:
            # rows nobody has looked at yet were made outside a test: this test reports them
            self._atlas_guard_before = (violations_since(_state["checked_upto"])
                                        + _lost[_state.get("lost_upto", 0):])
        forgive(self)  # start of this test's own window
        self.addCleanup(_fail_on_violation, self)  # added first, so it runs after the test's own cleanups
        _state["depth"] += 1
        try:
            return real_run(self, result)
        finally:
            _state["depth"] -= 1
            # a skipped test runs no cleanups: leave its rows for the next test
            if outermost and getattr(self, "_atlas_guard_checked", False):
                _state["checked_upto"], _state["lost_upto"] = mark(), len(_lost)

    unittest.TestCase.run = run
    _state["checked_upto"], _state["lost_upto"] = mark(), len(_lost)
    atexit.register(_report_at_exit)


def install(patch_unittest: bool = True) -> bool:
    """Turn the guard on for this process and its child Python processes. Safe to call twice."""
    if os.environ.get(ENV_ON) == "0":
        return False
    if not _state["sockets"]:
        _install_sockets()
        _state["sockets"] = True
    if patch_unittest and not _state["unittest"]:
        _install_unittest()
        _state["unittest"] = True
    return True
