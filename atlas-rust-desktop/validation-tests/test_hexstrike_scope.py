"""The live scope view of the HexStrike backend: packets, scope rules and console lines.

Pure checks: no HexStrike, no network and no Docker needed.
"""
import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "hexstrike"))


@unittest.skipIf(importlib.util.find_spec("psutil") is None, "psutil missing")
class PacketTests(unittest.TestCase):
    def setUp(self):
        import atlas_watch
        self.parse = lambda line: atlas_watch.parse_packet(line, api_port=8888)

    def test_traffic_we_send_names_the_target_and_its_port(self):
        packet = self.parse("1795.1 eth0  Out IP 172.19.0.2.40000 > 172.19.0.3.80: tcp 12")
        self.assertEqual(packet, ("out", "172.19.0.3", 80, "tcp", 12))

    def test_an_answer_names_the_machine_that_answered(self):
        packet = self.parse("1795.1 eth0  In  IP 93.184.216.34.443 > 172.19.0.2.40000: tcp 0")
        self.assertEqual(packet, ("in", "93.184.216.34", 443, "tcp", 0))

    def test_udp_icmp_arp_and_ipv6(self):
        self.assertEqual(
            self.parse("1.1 eth0  Out IP 172.19.0.2.5000 > 1.1.1.1.53: UDP, length 29"),
            ("out", "1.1.1.1", 53, "udp", 29))
        self.assertEqual(
            self.parse("1.1 eth0  Out IP 172.19.0.2 > 10.0.0.7: ICMP echo request, id 3, seq 1, length 64"),
            ("out", "10.0.0.7", None, "icmp", 64))
        self.assertEqual(
            self.parse("1.1 eth0  Out ARP, Request who-has 172.19.0.3 tell 172.19.0.2, length 28"),
            ("out", "172.19.0.3", None, "arp", 28))
        self.assertEqual(
            self.parse("1.1 eth0  In  ARP, Reply 172.19.0.3 is-at 02:42:ac:13:00:03, length 28"),
            ("in", "172.19.0.3", None, "arp", 28))
        self.assertEqual(
            self.parse("1.1 eth0  Out IP6 fd00::2.546 > 2001:db8::5.80: tcp 0"),
            ("out", "2001:db8::5", 80, "tcp", 0))

    def test_atlas_own_traffic_loopback_and_noise_are_ignored(self):
        for line in (
            "1.1 eth0  In  IP 172.19.0.1.51000 > 172.19.0.2.8888: tcp 300",   # Atlas asking
            "1.1 eth0  Out IP 172.19.0.2.8888 > 172.19.0.1.51000: tcp 900",   # Atlas reply
            "1.1 lo    In  IP 127.0.0.1.41000 > 127.0.0.11.53: UDP, length 30",
            "1.1 eth0  In  ARP, Request who-has 172.19.0.2 tell 172.19.0.1, length 28",
            "tcpdump: listening on any",
            "",
        ):
            self.assertIsNone(self.parse(line), line)

    def test_a_scan_of_port_8888_on_a_target_is_not_hidden(self):
        packet = self.parse("1.1 eth0  Out IP 172.19.0.2.40000 > 172.19.0.3.8888: tcp 0")
        self.assertEqual(packet[:3], ("out", "172.19.0.3", 8888))


@unittest.skipIf(importlib.util.find_spec("psutil") is None, "psutil missing")
class ScopeTests(unittest.TestCase):
    def scope(self, *entries, names=None):
        import atlas_watch
        table = names or {}
        return atlas_watch.Scope(list(entries), resolve=lambda host: table.get(host, []))

    def test_addresses_and_ranges(self):
        scope = self.scope("10.0.0.5", "192.168.1.0/24")
        self.assertEqual(scope.status("10.0.0.5"), "in")
        self.assertEqual(scope.status("192.168.1.200"), "in")
        self.assertEqual(scope.status("10.0.0.6"), "out")

    def test_hosts_and_urls_are_matched_by_their_addresses(self):
        names = {"shop.example.com": ["93.184.216.34"], "api.example.com": ["93.184.216.35"]}
        scope = self.scope("https://shop.example.com:8443/login", "api.example.com:80", names=names)
        self.assertEqual(scope.status("93.184.216.34"), "in")
        self.assertEqual(scope.status("93.184.216.35"), "in")
        self.assertEqual(scope.name_of("93.184.216.34"), "shop.example.com")
        self.assertEqual(scope.status("8.8.8.8"), "out")

    def test_no_scope_means_nothing_is_called_in_or_out(self):
        self.assertEqual(self.scope().status("8.8.8.8"), "unscoped")

    def test_a_name_that_does_not_resolve_is_reported_and_matches_nothing(self):
        scope = self.scope("typo.example.invalid")
        self.assertEqual(scope.unresolved, ["typo.example.invalid"])
        self.assertEqual(scope.status("8.8.8.8"), "out")

    def test_entries_that_cannot_be_checked_are_refused(self):
        import atlas_watch
        for bad in ("*.example.com", "not a host", "10.0.0.1; rm -rf /"):
            with self.assertRaises(atlas_watch.ScopeError, msg=bad):
                self.scope(bad)


@unittest.skipIf(importlib.util.find_spec("psutil") is None, "psutil missing")
class ConsoleTests(unittest.TestCase):
    def setUp(self):
        import atlas_watch
        self.watch = atlas_watch
        self.feed = atlas_watch.Feed()
        scope = atlas_watch.Scope(["10.0.0.5"], resolve=lambda host: [])
        self.activity = atlas_watch.Activity(scope, self.feed)

    def lines(self):
        return [event["text"] for event in self.feed.tail()]

    def test_the_console_says_what_is_contacted_and_what_answers(self):
        self.assertFalse(self.activity.packet("out", "10.0.0.5", 80, "tcp", 0))
        self.activity.packet("in", "10.0.0.5", 80, "tcp", 0)
        self.activity.packet("in", "10.0.0.5", 80, "tcp", 0)
        text = "\n".join(self.lines())
        self.assertIn("Contacting 10.0.0.5", text)
        self.assertIn("in scope", text)
        self.assertEqual(text.count("10.0.0.5 answered"), 1)

    def test_leaving_the_scope_is_flagged_once(self):
        self.assertTrue(self.activity.packet("out", "8.8.8.8", 53, "udp", 20))
        self.assertFalse(self.activity.packet("out", "8.8.8.8", 53, "udp", 20))
        warnings = [e for e in self.feed.tail() if e["kind"] == "scope"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("OUTSIDE", warnings[0]["text"])
        view = self.activity.snapshot()
        self.assertEqual(view["outside_scope"], 1)
        row = view["targets"][0]
        self.assertEqual((row["ip"], row["status"], row["sent"]), ("8.8.8.8", "out", 2))
        self.assertEqual(row["ports"], ["53/udp"])

    def test_dns_and_gateway_are_infrastructure_not_a_breach(self):
        self.activity.infra.add("172.17.0.1")  # the gateway
        # Scanning something out of scope still reaches the gateway to get there.
        self.assertFalse(self.activity.packet("out", "172.17.0.1", 53, "tcp", 0))
        self.assertTrue(self.activity.packet("out", "8.8.8.8", 443, "tcp", 0))
        view = self.activity.snapshot()
        self.assertEqual(view["outside_scope"], 1)  # only 8.8.8.8, not the gateway
        gateway = next(r for r in view["targets"] if r["ip"] == "172.17.0.1")
        self.assertEqual(gateway["status"], "infra")
        text = "\n".join(self.lines())
        self.assertIn("Using 172.17.0.1", text)
        self.assertNotIn("OUTSIDE SCOPE: contacting 172.17.0.1", text)

    def test_a_port_scan_does_not_flood_the_console(self):
        for port in range(1, 1001):
            self.activity.packet("out", "10.0.0.5", port, "tcp", 0)
        self.assertLess(len(self.lines()), 25)
        self.assertIn("1000 ports", "\n".join(self.lines()))
        row = self.activity.snapshot()["targets"][0]
        self.assertEqual(row["port_count"], 1000)
        self.assertLessEqual(len(row["ports"]), 64)

    def test_a_huge_sweep_is_still_scope_checked_past_the_table_limit(self):
        for number in range(self.watch.MAX_TARGETS + 5):
            self.activity.packet("out", "11.%d.%d.%d" % (number >> 16, (number >> 8) & 255, number & 255),
                                 None, "icmp", 0)
        view = self.activity.snapshot()
        self.assertEqual(view["touched"], self.watch.MAX_TARGETS + 5)
        self.assertEqual(view["outside_scope"], self.watch.MAX_TARGETS + 5)

    def test_findings_are_the_tools_own_output_reworded(self):
        cases = {
            "Scanning 10.0.0.5 [1000 ports]": "Scanning 10.0.0.5 (1000 ports)",
            "Discovered open port 22/tcp on 10.0.0.5": "Found open port 22/tcp on 10.0.0.5",
            "80/tcp open  http    nginx 1.24.0": "Service on 80/tcp: http nginx 1.24.0",
            "10.0.0.7\t02:42:ac:11:00:07\tRaspberry Pi": "Found device 10.0.0.7 (02:42:ac:11:00:07) Raspberry Pi",
            "/admin                (Status: 301) [Size: 0]": "Found /admin (HTTP 301)",
            "login      [Status: 200, Size: 12, Words: 3]": "Found login (HTTP 200)",
            "+ http://10.0.0.5/cgi-bin/ (CODE:403|SIZE:10)": "Found http://10.0.0.5/cgi-bin/ (HTTP 403)",
            "[CVE-2021-41773] [http] [critical] http://10.0.0.5": "nuclei critical: CVE-2021-41773 at http://10.0.0.5",
        }
        for line, expected in cases.items():
            self.assertEqual(self.watch.finding(line), expected, line)

    def test_a_credential_line_points_at_the_raw_output_not_the_password(self):
        line = self.watch.finding("[22][ssh] host: 10.0.0.5   login: root   password: toor")
        self.assertIn("Working login found on 10.0.0.5", line)
        self.assertIn("raw output", line)
        self.assertNotIn("toor", line)

    def test_ordinary_output_is_not_called_a_finding(self):
        for line in ("Starting Nmap 7.95", "22/tcp closed ssh", "", "Progress: [3/10]", "hello"):
            self.assertIsNone(self.watch.finding(line), line)


if __name__ == "__main__":
    unittest.main()
