"""Built-in Gmail MCP tools: gmail_mcp.py over stdio against a fake local IMAP4 server + fake
notification HTTP receiver (Slack, ntfy push, Twilio SMS, Signal), approval tiers, server.py wiring
(off by default, /api/gmail), and installer bundle check. No real Gmail or external network calls."""
import email.message
import json
import os
import re
import socketserver
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from test_browser_wiring import ATLAS, ROOT, server_probe

sys.path.insert(0, str(ATLAS))
import gmail_mcp  # noqa: E402
import mcp_chat  # noqa: E402


def _make_email(sender, to, subject, body, msg_id="<msg-1@example.com>", html_body=None, attachment=None):
    msg = email.message.EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = "Fri, 27 Nov 2026 09:00:00 +1300"
    msg["Message-ID"] = msg_id
    if html_body and not body:
        msg.set_content(html_body, subtype="html")
    else:
        msg.set_content(body or "")
        if html_body:
            msg.add_alternative(html_body, subtype="html")
    if attachment:
        fname, data = attachment
        msg.add_attachment(data, maintype="application", subtype="octet-stream", filename=fname)
    return msg.as_bytes()


class FakeIMAPState:
    def __init__(self):
        self.reset()

    def reset(self):
        self.valid_user = "owner@example.co.nz"
        self.valid_pass = "abcd1234efgh5678"
        self.mailboxes = {
            "INBOX": {
                "101": {
                    "flags": [],
                    "raw": _make_email(
                        "sarah@customer.co.nz", "owner@example.co.nz",
                        "Urgent callout needed — office server down",
                        "Hi Sam, our office network is down. Can you do an urgent on-site callout today?",
                        msg_id="<callout-101@customer.co.nz>",
                    ),
                },
                "102": {
                    "flags": [],
                    "raw": _make_email(
                        "noreply@example.co.nz", "owner@example.co.nz",
                        "New Contact Form Submission — Website Booking",
                        "",
                        msg_id="<form-102@example.co.nz>",
                        html_body="<html><body><p>Name: Mark</p><p>Request: Book an appointment for Wi-Fi setup.</p></body></html>",
                        attachment=("floorplan.pdf", b"%PDF-1.4 fake"),
                    ),
                },
                "103": {
                    "flags": ["\\Seen"],
                    "raw": _make_email(
                        "newsletter@promo.example", "owner@example.co.nz",
                        "Weekly Deals",
                        "Save 10% on office chairs this Friday.",
                        msg_id="<promo-103@promo.example>",
                    ),
                },
                "104": {
                    "flags": [],
                    "raw": _make_email(
                        "alex@localbiz.co.nz", "owner@example.co.nz",
                        "Website quote enquiry",
                        "Hi, could I get a quote for a small business website redesign?",
                        msg_id="<enq-104@localbiz.co.nz>",
                    ),
                },
            },
            "[Gmail]/Drafts": {
                "201": {
                    "flags": ["\\Draft", "\\Seen"],
                    "raw": _make_email(
                        "owner@example.co.nz", "old@customer.co.nz",
                        "Re: Previous enquiry",
                        "Thanks for reaching out!",
                        msg_id="<draft-201@example.co.nz>",
                    ),
                },
            },
        }
        self.next_uid = 202
        self.appended = []


IMAP_STATE = FakeIMAPState()


class FakeIMAPHandler(socketserver.StreamRequestHandler):
    def _send(self, line):
        self.wfile.write((line + "\r\n").encode("utf-8"))
        self.wfile.flush()

    def _unquote(self, token):
        token = token.strip()
        if token.startswith('"') and token.endswith('"'):
            token = token[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        return token

    def handle(self):
        self._send("* OK FakeIMAP ready")
        selected = None
        while True:
            raw = self.rfile.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            parts = line.split(" ", 2)
            if len(parts) < 2:
                continue
            tag, cmd = parts[0], parts[1].upper()
            rest = parts[2] if len(parts) > 2 else ""

            if cmd == "CAPABILITY":
                self._send("* CAPABILITY IMAP4rev1 LITERAL+")
                self._send(f"{tag} OK CAPABILITY completed")
            elif cmd == "LOGIN":
                tokens = re.findall(r'"(?:\\.|[^"])*"|\S+', rest)
                user = self._unquote(tokens[0]) if len(tokens) > 0 else ""
                pwd = self._unquote(tokens[1]) if len(tokens) > 1 else ""
                if user == IMAP_STATE.valid_user and pwd == IMAP_STATE.valid_pass:
                    self._send(f"{tag} OK LOGIN completed")
                else:
                    self._send(f"{tag} NO Invalid credentials")
            elif cmd in ("SELECT", "EXAMINE"):
                box = self._unquote(rest)
                if box in IMAP_STATE.mailboxes:
                    selected = box
                    n = len(IMAP_STATE.mailboxes[box])
                    self._send(f"* {n} EXISTS")
                    self._send(f"{tag} OK [READ-ONLY] {cmd} completed")
                else:
                    self._send(f"{tag} NO Mailbox not found")
            elif cmd == "UID":
                subparts = rest.split(" ", 1)
                sub = subparts[0].upper()
                arg = subparts[1] if len(subparts) > 1 else ""
                box_msgs = IMAP_STATE.mailboxes.get(selected or "", {})
                if sub == "SEARCH":
                    upper_arg = arg.upper()
                    want_unseen = "UNSEEN" in upper_arg
                    text_match = re.search(r'TEXT\s+"([^"]*)"', arg, re.I)
                    needle = text_match.group(1).lower() if text_match else ""
                    uids = []
                    for u in sorted(box_msgs.keys(), key=int):
                        m = box_msgs[u]
                        if want_unseen and "\\Seen" in m["flags"]:
                            continue
                        if needle and needle not in m["raw"].decode("utf-8", errors="replace").lower():
                            continue
                        uids.append(u)
                    self._send(f"* SEARCH {' '.join(uids)}".rstrip())
                    self._send(f"{tag} OK SEARCH completed")
                elif sub == "FETCH":
                    uid_tok = arg.split(" ", 1)[0].strip()
                    if uid_tok in box_msgs:
                        m = box_msgs[uid_tok]
                        raw_bytes = m["raw"]
                        flags = " ".join(m["flags"])
                        hdr = f"* 1 FETCH (UID {uid_tok} FLAGS ({flags}) RFC822 {{{len(raw_bytes)}}}\r\n".encode("utf-8")
                        self.wfile.write(hdr + raw_bytes + b")\r\n")
                        self.wfile.flush()
                        self._send(f"{tag} OK FETCH completed")
                    else:
                        self._send(f"{tag} NO UID not found")
                else:
                    self._send(f"{tag} BAD Unsupported UID subcommand")
            elif cmd == "APPEND":
                # Example: "[Gmail]/Drafts" (\Draft) "27-Nov-2026 09:00:00 +1300" {123}
                lit = re.search(r"\{(\d+)\}\s*$", rest)
                box_m = re.match(r'^("(?:\\.|[^"])*"|\S+)\s+(.*)$', rest)
                box = self._unquote(box_m.group(1)) if box_m else "[Gmail]/Drafts"
                flags_m = re.search(r"\(([^)]*)\)", rest)
                flags = flags_m.group(1).split() if flags_m else []
                size = int(lit.group(1)) if lit else 0
                self._send("+ Ready for literal data")
                data = self.rfile.read(size)
                # consume trailing CRLF after literal
                self.rfile.readline()
                new_uid = str(IMAP_STATE.next_uid)
                IMAP_STATE.next_uid += 1
                IMAP_STATE.mailboxes.setdefault(box, {})[new_uid] = {"flags": flags, "raw": data}
                IMAP_STATE.appended.append({"folder": box, "flags": flags, "raw": data})
                self._send(f"{tag} OK APPEND completed")
            elif cmd == "LOGOUT":
                self._send("* BYE FakeIMAP logging out")
                self._send(f"{tag} OK LOGOUT completed")
                break
            else:
                self._send(f"{tag} BAD Unknown command {cmd}")


class FakeNotifyHTTP(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", errors="replace")
        FakeNotifyHTTP.calls.append({
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": raw,
        })
        resp = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


class ThreadingTCPServerReuse(socketserver.ThreadingTCPServer):
    allow_reuse_address = True


def mcp(requests, env_extra):
    lines = "\n".join(json.dumps(r) for r in requests) + "\n"
    strip_keys = (
        "ATLAS_GMAIL_ADDRESS", "GMAIL_ADDRESS", "ATLAS_GMAIL_APP_PASSWORD", "GMAIL_APP_PASSWORD",
        "ATLAS_SLACK_WEBHOOK_URL", "ATLAS_NTFY_URL", "ATLAS_NTFY_TOKEN",
        "ATLAS_TWILIO_ACCOUNT_SID", "ATLAS_TWILIO_AUTH_TOKEN", "ATLAS_TWILIO_FROM", "ATLAS_TWILIO_TO",
        "ATLAS_SIGNAL_API_URL", "ATLAS_SIGNAL_FROM", "ATLAS_SIGNAL_TO",
    )
    env = {k: v for k, v in os.environ.items() if k not in strip_keys}
    env.update(env_extra)
    out = subprocess.run([sys.executable, str(ATLAS / "gmail_mcp.py")], input=lines, capture_output=True,
                         text=True, env=env, timeout=60)
    return {r["id"]: r for r in map(json.loads, out.stdout.splitlines())}


def call(i, name, args):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}


def text(resp):
    return resp["result"]["content"][0]["text"]


class StdioServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.imapd = ThreadingTCPServerReuse(("127.0.0.1", 0), FakeIMAPHandler)
        threading.Thread(target=cls.imapd.serve_forever, daemon=True).start()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeNotifyHTTP)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base_http = f"http://127.0.0.1:{cls.httpd.server_port}"
        cls.env = {
            "ATLAS_GMAIL_ADDRESS": "owner@example.co.nz",
            "ATLAS_GMAIL_APP_PASSWORD": "abcd 1234 efgh 5678",  # spaces should be stripped
            "ATLAS_GMAIL_IMAP_HOST": "127.0.0.1",
            "ATLAS_GMAIL_IMAP_PORT": str(cls.imapd.server_address[1]),
            "ATLAS_GMAIL_IMAP_SSL": "0",
        }

    @classmethod
    def tearDownClass(cls):
        cls.imapd.shutdown()
        cls.imapd.server_close()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        IMAP_STATE.reset()
        FakeNotifyHTTP.calls.clear()

    def test_initialize_tools_and_no_send_tool(self):
        r = mcp([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            {"jsonrpc": "2.0", "id": 4, "method": "bogus/method"},
            call(5, "gmail_send_email", {}),
        ], self.env)
        self.assertEqual(r[1]["result"]["serverInfo"]["name"], "atlas-gmail")
        tool_names = {t["name"] for t in r[2]["result"]["tools"]}
        self.assertEqual(tool_names, set(gmail_mcp._FN))
        self.assertFalse(any("send" in n for n in tool_names), "Must never expose an auto-send email tool")
        self.assertEqual(r[3]["result"], {})
        self.assertEqual(r[4]["error"]["code"], -32601)
        self.assertEqual(r[5]["error"]["code"], -32602)

    def test_list_search_and_get_messages(self):
        r = mcp([
            call(1, "gmail_list_messages", {"unread_only": True}),
            call(2, "gmail_search_requests", {"category": "all", "unread_only": False}),
            call(3, "gmail_search_requests", {"category": "callout", "unread_only": True}),
            call(4, "gmail_get_message", {"uid": "102"}),
            call(5, "gmail_list_drafts", {}),
        ], self.env)
        # Unread list contains 101, 102, 104 but not read promo 103
        self.assertIn("UID 101", text(r[1]))
        self.assertIn("[callout]", text(r[1]))
        self.assertNotIn("UID 103", text(r[1]))
        # Request search skips general promo 103 even when unread_only=False
        self.assertIn("UID 101", text(r[2]))
        self.assertIn("UID 102", text(r[2]))
        self.assertIn("UID 104", text(r[2]))
        self.assertNotIn("Weekly Deals", text(r[2]))
        # Filtered callout search returns only 101
        self.assertIn("UID 101", text(r[3]))
        self.assertNotIn("UID 104", text(r[3]))
        # HTML-only message 102 is stripped to readable text + lists attachment
        msg102 = text(r[4])
        self.assertIn("Name: Mark", msg102)
        self.assertIn("floorplan.pdf", msg102)
        self.assertNotIn("<html>", msg102)
        # Drafts list shows existing draft 201
        self.assertIn("UID 201", text(r[5]))

    def test_create_draft_threads_reply_and_rejects_header_injection(self):
        r = mcp([
            call(1, "gmail_create_draft", {
                "to": "sarah@customer.co.nz",
                "subject": "Re: Urgent callout needed — office server down",
                "body": "Hi Sarah, I can be on-site at 2pm today.",
                "reply_to_uid": "101",
            }),
            call(2, "gmail_create_draft", {
                "to": "bad@example.com\r\nBcc: evil@example.com",
                "subject": "Hi",
                "body": "Test",
            }),
            call(3, "gmail_get_message", {"uid": "not-a-number"}),
        ], self.env)
        self.assertIn("Saved draft in [Gmail]/Drafts", text(r[1]))
        self.assertIn("Not sent", text(r[1]))
        self.assertEqual(len(IMAP_STATE.appended), 1)
        appended = IMAP_STATE.appended[0]
        self.assertEqual(appended["folder"], "[Gmail]/Drafts")
        self.assertIn("\\Draft", appended["flags"])
        raw_str = appended["raw"].decode("utf-8")
        self.assertIn("In-Reply-To: <callout-101@customer.co.nz>", raw_str)
        self.assertIn("References: <callout-101@customer.co.nz>", raw_str)
        # Injection & bad UID rejected
        self.assertTrue(r[2]["result"]["isError"])
        self.assertIn("newline", text(r[2]))
        self.assertTrue(r[3]["result"]["isError"])
        self.assertIn("numeric IMAP UID", text(r[3]))

    def test_notify_request_all_channels_and_secret_safety(self):
        notify_env = {
            **self.env,
            "ATLAS_SLACK_WEBHOOK_URL": f"{self.base_http}/slack/SUPER_SECRET_HOOK",
            "ATLAS_NTFY_URL": f"{self.base_http}/ntfy/alpine-alerts",
            "ATLAS_NTFY_TOKEN": "ntfy-secret-tok",
            "ATLAS_TWILIO_API": self.base_http,
            "ATLAS_TWILIO_ACCOUNT_SID": "AC12345",
            "ATLAS_TWILIO_AUTH_TOKEN": "twilio-secret-auth",
            "ATLAS_TWILIO_FROM": "+6421000001",
            "ATLAS_TWILIO_TO": "+6421000002",
            "ATLAS_SIGNAL_API_URL": f"{self.base_http}/v2/send",
            "ATLAS_SIGNAL_FROM": "+6421000001",
            "ATLAS_SIGNAL_TO": "+6421000002",
        }
        r = mcp([
            call(1, "gmail_notify_request", {
                "title": "Urgent Callout from Sarah",
                "message": "Office server down — draft reply saved in Gmail Drafts.",
                "category": "callout",
                "priority": "urgent",
            }),
            call(2, "gmail_notify_request", {
                "title": "Unconfigured test",
                "message": "Should skip gracefully",
                "channels": ["slack", "signal"],
            }),
        ], notify_env)
        out = text(r[1])
        self.assertIn("4/4 delivered", out)
        # Verify no secrets leaked into JSON-RPC response
        dumped = json.dumps(r)
        for secret in ("SUPER_SECRET_HOOK", "ntfy-secret-tok", "twilio-secret-auth", "abcd1234efgh5678"):
            self.assertNotIn(secret, dumped)
        # Verify each channel received the expected payload
        paths = [c["path"] for c in FakeNotifyHTTP.calls]
        self.assertIn("/slack/SUPER_SECRET_HOOK", paths)
        self.assertIn("/ntfy/alpine-alerts", paths)
        self.assertIn("/2010-04-01/Accounts/AC12345/Messages.json", paths)
        self.assertIn("/v2/send", paths)
        tw = [c for c in FakeNotifyHTTP.calls if "Messages.json" in c["path"]][0]
        form = parse_qs(tw["body"])
        self.assertEqual(form["To"], ["+6421000002"])
        self.assertIn("[CALLOUT]", form["Body"][0])
        sig = [c for c in FakeNotifyHTTP.calls if c["path"] == "/v2/send"][0]
        sig_json = json.loads(sig["body"])
        self.assertEqual(sig_json["recipients"], ["+6421000002"])

        # Unconfigured channels skip cleanly
        r_unconf = mcp([call(1, "gmail_notify_request", {"title": "New Lead", "message": "Check inbox"})], self.env)
        self.assertIn("0/4 delivered", text(r_unconf[1]))
        self.assertIn("skipped", text(r_unconf[1]))

    def test_missing_credentials_clear_error_and_no_leak(self):
        r = mcp([call(1, "gmail_list_messages", {})], {**self.env, "ATLAS_GMAIL_APP_PASSWORD": ""})
        self.assertTrue(r[1]["result"]["isError"])
        self.assertIn("No Gmail App Password", text(r[1]))
        r2 = mcp([call(1, "gmail_list_messages", {})], {**self.env, "ATLAS_GMAIL_APP_PASSWORD": "wrong-password-xyz"})
        self.assertTrue(r2[1]["result"]["isError"])
        self.assertIn("IMAP authentication failed", text(r2[1]))
        self.assertNotIn("wrong-password-xyz", json.dumps(r2))


class Tiers(unittest.TestCase):
    def test_reads_run_freely_and_writes_always_ask(self):
        for name in gmail_mcp._FN:
            want = "read" if name.startswith(("gmail_list_", "gmail_search_", "gmail_get_")) else "consequential"
            self.assertEqual(mcp_chat.tool_tier(name), want, name)


class Wiring(unittest.TestCase):
    def test_off_by_default(self):
        names = server_probe("print(json.dumps([s['name'] for s in server._mcp_specs()]))")
        self.assertNotIn("gmail", names)

    def test_on_registers_it_passes_address_and_user_entry_wins(self):
        specs = server_probe(
            "print(json.dumps(server._mcp_specs()))",
            {"gmail_enabled": True, "gmail_address": "owner@example.co.nz"},
        )
        gm = [s for s in specs if s["name"] == "gmail"]
        self.assertEqual(len(gm), 1)
        self.assertEqual(Path(gm[0]["command"][-1]).name, "gmail_mcp.py")
        self.assertEqual(gm[0].get("env", {}).get("ATLAS_GMAIL_ADDRESS"), "owner@example.co.nz")

        own = {"name": "gmail", "command": ["{python}", "my_gmail.py"]}
        specs2 = server_probe("print(json.dumps(server._mcp_specs()))", {"gmail_enabled": True, "mcp_servers": [own]})
        self.assertTrue([s["command"][-1] for s in specs2 if s["name"] == "gmail"][0].endswith("my_gmail.py"))

    def test_set_gmail_validates_saves_and_keeps_other_settings(self):
        out = server_probe(
            "r={}\n"
            "try: server._set_gmail({'enabled':'yes'})\n"
            "except ValueError as e: r['err']=str(e)\n"
            "r['saved']=server._set_gmail({'enabled':True, 'address':'owner@example.co.nz'})\n"
            "r['names']=[s['name'] for s in server._mcp_specs()]\n"
            "r['file']=json.load(open(server.SETTINGS_PATH))\n"
            "server._MCP.stop_all()\nprint(json.dumps(r))",
            {"browser_mode": "sandbox"},
        )
        self.assertIn("true or false", out["err"])
        self.assertEqual(out["saved"], {"enabled": True, "address": "owner@example.co.nz"})
        self.assertIn("gmail", out["names"])
        self.assertEqual(out["file"]["gmail_enabled"], True)
        self.assertEqual(out["file"]["gmail_address"], "owner@example.co.nz")
        self.assertEqual(out["file"]["browser_mode"], "sandbox")


class Bundle(unittest.TestCase):
    def test_ships_as_a_plain_script(self):
        self.assertIn("gmail_mcp.py", (ROOT / "check-bundle.py").read_text(encoding="utf-8"))
        self.assertNotIn("gmail_mcp", (ROOT / "core-files.txt").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
