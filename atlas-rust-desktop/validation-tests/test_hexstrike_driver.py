"""The guided driver: pull findings out of a finished run and suggest the next tool.

Pure checks: no HexStrike, no network, no Docker. Mirrors test_hexstrike_scope.py.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "hexstrike"))

import atlas_driver as d

# A tiny stand-in for the live tool table: name -> its declared inputs.
SPECS = {
    "nmap_scan": {"properties": {"target": {"type": "string"}}, "required": ["target"]},
    "nuclei_scan": {"properties": {"url": {"type": "string"}, "severity": {"type": "string"}},
                    "required": ["url"]},
    "httpx_probe": {"properties": {"target": {"type": "string"}}, "required": ["target"]},
    "gobuster_scan": {"properties": {"url": {"type": "string"}}, "required": ["url"]},
    "wafw00f_scan": {"properties": {"url": {"type": "string"}}, "required": ["url"]},
    "enum4linux_scan": {"properties": {"target": {"type": "string"}}, "required": ["target"]},
    "sqlmap_scan": {"properties": {"url": {"type": "string"}}, "required": ["url"]},
    "dalfox_xss_scan": {"properties": {"url": {"type": "string"}}, "required": ["url"]},
    "hydra_attack": {"properties": {"target": {"type": "string"}}, "required": ["target"]},
}

NMAP_OUT = """Starting Nmap 7.94
Nmap scan report for app.example.com (203.0.113.10)
Host is up (0.012s latency).
PORT     STATE SERVICE
22/tcp   open  ssh
80/tcp   open  http
443/tcp  open  https
445/tcp  open  microsoft-ds
Nmap done: 1 IP address (1 host up)
"""


class ExtractTests(unittest.TestCase):
    def test_open_ports_are_tied_to_the_reported_host(self):
        found = d.extract_findings("nmap_scan", {"target": "app.example.com"}, NMAP_OUT)
        ports = {(f["port"], f["service"], f["host"]) for f in found if f["kind"] == "open_port"}
        self.assertIn((80, "http", "app.example.com"), ports)
        self.assertIn((445, "microsoft-ds", "app.example.com"), ports)
        self.assertIn((22, "ssh", "app.example.com"), ports)

    def test_nuclei_findings_keep_id_severity_and_url(self):
        out = "[CVE-2021-44228] [http] [critical] https://app.example.com/api?q=1\n"
        found = d.extract_findings("nuclei_scan", {}, out)
        vulns = [f for f in found if f["kind"] == "vuln"]
        self.assertEqual(len(vulns), 1)
        self.assertEqual(vulns[0]["id"], "CVE-2021-44228")
        self.assertEqual(vulns[0]["severity"], "critical")

    def test_gobuster_paths_and_status(self):
        out = "/admin               (Status: 200)\n/login               (Status: 302)\n"
        found = d.extract_findings("gobuster_scan", {"url": "http://x"}, out)
        paths = {(f["path"], f["status"]) for f in found if f["kind"] == "path"}
        self.assertEqual(paths, {("/admin", 200), ("/login", 302)})

    def test_bare_hostnames_become_host_findings(self):
        out = "api.example.com\ndev.example.com\nmail.example.com\n"
        hosts = {f["host"] for f in d.extract_findings("subfinder_scan", {}, out) if f["kind"] == "host"}
        self.assertEqual(hosts, {"api.example.com", "dev.example.com", "mail.example.com"})


class SuggestTests(unittest.TestCase):
    def test_web_port_suggests_web_tools_with_a_real_url_and_real_arg(self):
        found = d.extract_findings("nmap_scan", {"target": "app.example.com"}, NMAP_OUT)
        picks = d.suggest_next("nmap_scan", found, SPECS)
        web = [p for p in picks if p["on"].startswith("http")]
        self.assertTrue(web)
        # Port 80 is found first, so the first nuclei pick targets the bare http URL; port 443
        # also appears, collapsed to the bare https URL. Both use nuclei's real `url` input.
        nuclei_urls = {p["args"]["url"] for p in picks if p["tool"] == "nuclei_scan"}
        self.assertEqual(nuclei_urls, {"http://app.example.com", "https://app.example.com"})

    def test_smb_port_suggests_enumeration_on_the_host(self):
        found = d.extract_findings("nmap_scan", {"target": "app.example.com"}, NMAP_OUT)
        picks = d.suggest_next("nmap_scan", found, SPECS)
        enum = next((p for p in picks if p["tool"] == "enum4linux_scan"), None)
        self.assertIsNotNone(enum)
        self.assertEqual(enum["args"], {"target": "app.example.com"})

    def test_parametered_url_offers_sqlmap_and_xss(self):
        out = "/search?q=1          (Status: 200)\nhttp://app.example.com/search?q=1\n"
        found = d.extract_findings("gobuster_scan", {"url": "http://app.example.com"}, out)
        tools = {p["tool"] for p in d.suggest_next("gobuster_scan", found, SPECS)}
        self.assertIn("sqlmap_scan", tools)
        self.assertIn("dalfox_xss_scan", tools)

    def test_a_suggestion_never_names_a_tool_absent_from_the_table(self):
        found = d.extract_findings("nmap_scan", {"target": "app.example.com"}, NMAP_OUT)
        picks = d.suggest_next("nmap_scan", found, {"nuclei_scan": SPECS["nuclei_scan"]})
        self.assertTrue(all(p["tool"] == "nuclei_scan" for p in picks))

    def test_no_findings_means_no_suggestions_and_an_honest_summary(self):
        payload = d.analyze("whoami", {}, "root\n", specs=SPECS)
        self.assertEqual(payload["suggestions"], [])
        self.assertIn("No ports", payload["summary"])


class SummaryTests(unittest.TestCase):
    def test_summary_counts_ports_and_web_services(self):
        found = d.extract_findings("nmap_scan", {"target": "app.example.com"}, NMAP_OUT)
        text = d.summarize("nmap_scan", found)
        self.assertIn("open port", text)
        self.assertIn("web service", text)


if __name__ == "__main__":
    unittest.main()
