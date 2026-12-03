"""Turns on the socket guard for the whole backend test run, and tests the guard itself.

Keep the file name: it must sort before every other test file, so `unittest discover` loads it first.
The guard is in `live_port_guard/atlas_socket_guard.py` (read its top comment).
"""
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "live_port_guard"))
import atlas_socket_guard as guard  # noqa: E402

guard.install()


@unittest.skipUnless(guard.active(), "socket guard is off (ATLAS_SOCKET_GUARD=0)")
class SocketGuardTests(unittest.TestCase):
    def test_live_ports_on_this_pc_are_refused(self):
        start = guard.mark()
        for port in sorted(guard.DEFAULT_PORTS):
            with self.assertRaises(ConnectionRefusedError) as ctx:
                socket.create_connection(("127.0.0.1", port), timeout=1)
            self.assertIn(guard.MESSAGE, str(ctx.exception))
        with socket.socket() as sock:
            self.assertNotEqual(sock.connect_ex(("127.0.0.1", 8080)), 0)
        rows = guard.violations_since(start)
        self.assertEqual([r["port"] for r in rows], sorted(guard.DEFAULT_PORTS) + [8080])
        guard.forgive(self)  # these dials were on purpose

    def test_other_machines_are_refused(self):
        start = guard.mark()
        with socket.socket() as sock:
            with self.assertRaises(ConnectionRefusedError):
                sock.connect(("192.0.2.1", 443))  # TEST-NET-1: refused by the guard, nothing is sent
        self.assertEqual(guard.violations_since(start)[0]["host"], "192.0.2.1")
        guard.forgive(self)

    def test_a_fake_server_started_by_a_test_still_works(self):
        start = guard.mark()
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            with socket.create_connection(server.getsockname(), timeout=2):
                pass
        self.assertEqual(guard.violations_since(start), [])

    def test_a_test_that_dials_a_live_port_fails_even_when_the_code_hides_the_error(self):
        class Offender(unittest.TestCase):
            def test_it(self):
                try:
                    socket.create_connection(("127.0.0.1", 8080), timeout=1)
                except OSError:
                    pass  # product code often does this, so the test itself would pass

        result = unittest.TestResult()
        Offender("test_it").run(result)
        self.assertEqual(len(result.failures), 1, result.errors)
        self.assertIn("127.0.0.1:8080", result.failures[0][1])
        self.assertIn("live service", result.failures[0][1])
        guard.forgive(self)

    def test_child_python_processes_are_guarded_too(self):
        start = guard.mark()
        code = ("import socket\n"
                "try:\n"
                "    socket.create_connection(('127.0.0.1', 8090), timeout=1)\n"
                "    print('REACHED')\n"
                "except OSError as exc:\n"
                "    print(exc)\n")
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
        self.assertIn(guard.MESSAGE, done.stdout, done.stderr)
        rows = guard.violations_since(start)
        self.assertEqual([(r["port"], r["pid"] != os.getpid()) for r in rows], [(8090, True)])
        guard.forgive(self)

    def test_names_that_only_start_with_127_are_not_local(self):
        self.assertFalse(guard._is_local("127.remote.example"))
        self.assertFalse(guard._is_local("localhost.example"))
        self.assertTrue(guard._is_local("127.0.0.5"))
        self.assertTrue(guard._is_local("::ffff:127.0.0.1"))
        self.assertTrue(guard._is_local("0.0.0.0"))
        self.assertTrue(guard._is_local("localhost"))

    def test_a_log_that_cannot_be_written_is_kept_not_dropped(self):
        old = os.environ[guard.ENV_LOG]
        try:
            os.environ[guard.ENV_LOG] = tempfile.mkdtemp()  # a directory: opening it for append fails
            lost_before = len(guard._lost)
            guard._write_row({"host": "127.0.0.1", "port": 8080, "pid": 0, "stack": []})
            self.assertEqual(len(guard._lost), lost_before + 1)
            self.assertIn("log_error", guard._lost[-1])
        finally:
            os.environ[guard.ENV_LOG] = old
        guard.forgive(self)  # the failed write was on purpose

    def test_an_unreadable_log_counts_as_a_violation(self):
        old = os.environ[guard.ENV_LOG]
        try:
            os.environ[guard.ENV_LOG] = tempfile.mkdtemp()
            rows = guard.violations_since(0)
        finally:
            os.environ[guard.ENV_LOG] = old
        self.assertEqual(len(rows), 1)
        self.assertIn("cannot read", rows[0]["stack"][0])
        guard.forgive(self)

    def test_a_dial_in_setup_class_fails_the_first_test_that_runs(self):
        # Runs in a child process, so its own unittest run is the one under test.
        script = textwrap.dedent("""
            import socket, sys, unittest
            sys.path.insert(0, sys.argv[1])
            import atlas_socket_guard as guard
            guard.install()
            class Fixture(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    try:
                        socket.create_connection(("127.0.0.1", 8080), timeout=1)
                    except OSError:
                        pass
                def test_first(self):
                    pass
            unittest.main(argv=["x"], exit=True, verbosity=0)
        """)
        done = subprocess.run([sys.executable, "-c", script, guard._HERE], capture_output=True, text=True,
                              timeout=60, env=dict(os.environ, PYTHONPATH=""))
        # The child's dial is logged to the shared log while this test runs. Forgive it now, before any
        # assertion can fail, so this test does not fail itself for the child's dial.
        guard.forgive(self)
        self.assertIn("before this test started", done.stderr, done.stderr)
        self.assertIn("127.0.0.1:8080", done.stderr)
        self.assertNotEqual(done.returncode, 0)


if __name__ == "__main__":
    unittest.main()
