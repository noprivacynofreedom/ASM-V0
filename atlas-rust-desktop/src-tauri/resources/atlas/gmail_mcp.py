"""Atlas Gmail MCP server (stdio, newline-delimited JSON-RPC). Standard library only.

Run:  python gmail_mcp.py

Auth (stdlib IMAP + Google App Password — zero external dependencies, no OAuth2 browser dance):
  ATLAS_GMAIL_ADDRESS (or GMAIL_ADDRESS)            e.g. you@example.com
  ATLAS_GMAIL_APP_PASSWORD (or GMAIL_APP_PASSWORD)  16-character Google App Password

Optional IMAP overrides (primarily for testing / custom IMAP):
  ATLAS_GMAIL_IMAP_HOST      default: imap.gmail.com
  ATLAS_GMAIL_IMAP_PORT      default: 993
  ATLAS_GMAIL_IMAP_SSL       default: 1  (set 0 for plain IMAP in localhost tests)
  ATLAS_GMAIL_DRAFTS_FOLDER  default: [Gmail]/Drafts

Optional multi-channel notification env vars (for gmail_notify_request):
  Slack:   ATLAS_SLACK_WEBHOOK_URL
  Push:    ATLAS_NTFY_URL  (+ optional ATLAS_NTFY_TOKEN)
  SMS:     ATLAS_TWILIO_ACCOUNT_SID, ATLAS_TWILIO_AUTH_TOKEN, ATLAS_TWILIO_FROM, ATLAS_TWILIO_TO
           (+ optional ATLAS_TWILIO_API for tests)
  Signal:  ATLAS_SIGNAL_API_URL (e.g. http://127.0.0.1:8080/v2/send), ATLAS_SIGNAL_FROM, ATLAS_SIGNAL_TO

Safety:
  - Strictly DRAFT-ONLY: there is intentionally no SMTP / send_email tool. Drafts are saved to
    [Gmail]/Drafts via IMAP APPEND with the \\Draft flag for human review before sending.
  - Credentials, app passwords, tokens, and webhook URLs are never returned in tool results.

Tools:
  read:          gmail_list_messages, gmail_search_requests, gmail_get_message, gmail_list_drafts
  consequential: gmail_create_draft, gmail_notify_request
Approval tiers live in mcp_chat.TOOL_TIERS.
"""
from __future__ import annotations

import base64
import email
import email.header
import email.message
import email.policy
import email.utils
import html
import imaplib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_TEXT = 20000
_UID_RE = re.compile(r"\d+")
_CRLF_RE = re.compile(r"[\r\n]")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t]+")

# Keyword patterns for Alpine Tech customer request triage
_CATEGORY_RULES = (
    ("callout", re.compile(r"\b(call[- ]?out|urgent|emergency|on[- ]?site|outage|down|broken|repair|technician)\b", re.I)),
    ("booking", re.compile(r"\b(book(?:ing|ed)?|reserv(?:e|ation)|schedule|slot)\b", re.I)),
    ("appointment", re.compile(r"\b(appointment|consult(?:ation)?|meeting|visit|time slot)\b", re.I)),
    ("form_submission", re.compile(r"\b(form submission|contact form|website form|new submission|web enquiry|wordpress|wpforms|gravity forms|tally|typeform|netlify form)\b", re.I)),
    ("enquiry", re.compile(r"\b(enquir(?:y|ies)|inquir(?:y|ies)|quote|pricing|price|estimate|help with|question|service|support|website)\b", re.I)),
)
_VALID_CATEGORIES = ("all", "booking", "appointment", "callout", "enquiry", "form_submission")
_VALID_CHANNELS = ("slack", "push", "sms", "signal")


def log(msg):
    sys.stderr.write(f"[gmail_mcp] {msg}\n")
    sys.stderr.flush()


def _creds():
    addr = (os.environ.get("ATLAS_GMAIL_ADDRESS") or os.environ.get("GMAIL_ADDRESS") or "").strip()
    pwd = (os.environ.get("ATLAS_GMAIL_APP_PASSWORD") or os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()
    if not addr:
        raise RuntimeError("No Gmail address configured: set ATLAS_GMAIL_ADDRESS (or gmail_address in settings).")
    if not pwd:
        raise RuntimeError("No Gmail App Password configured: set ATLAS_GMAIL_APP_PASSWORD (16-char Google App Password).")
    return addr, pwd


def _imap_config():
    host = (os.environ.get("ATLAS_GMAIL_IMAP_HOST") or "imap.gmail.com").strip()
    port = int(os.environ.get("ATLAS_GMAIL_IMAP_PORT") or "993")
    use_ssl = (os.environ.get("ATLAS_GMAIL_IMAP_SSL") or "1").strip().lower() not in ("0", "false", "no")
    drafts = (os.environ.get("ATLAS_GMAIL_DRAFTS_FOLDER") or "[Gmail]/Drafts").strip()
    return host, port, use_ssl, drafts


def _connect():
    addr, pwd = _creds()
    host, port, use_ssl, _ = _imap_config()
    try:
        conn = imaplib.IMAP4_SSL(host, port, timeout=30) if use_ssl else imaplib.IMAP4(host, port, timeout=30)
    except OSError as exc:
        raise RuntimeError(f"Cannot connect to IMAP server {host}:{port}: {exc}") from None
    try:
        typ, _ = conn.login(addr, pwd)
        if typ != "OK":
            raise RuntimeError("IMAP login failed: check ATLAS_GMAIL_ADDRESS and ATLAS_GMAIL_APP_PASSWORD.")
    except imaplib.IMAP4.error:
        try:
            conn.logout()
        except Exception:
            pass
        raise RuntimeError("IMAP authentication failed: verify your Google App Password and IMAP access.") from None
    return conn, addr


def _clean_header(value, field_name):
    text = str(value or "").strip()
    if _CRLF_RE.search(text):
        raise ValueError(f"{field_name} must not contain newline characters")
    return text


def _need(a, key):
    v = str(a.get(key) or "").strip()
    if not v:
        raise ValueError(f"{key} is required")
    return v


def _folder(a, default="INBOX"):
    f = _clean_header(a.get("folder") or default, "folder")
    if not f:
        return default
    return f


def _uid(a, key="uid"):
    raw = str(a.get(key) or "").strip()
    if not _UID_RE.fullmatch(raw):
        raise ValueError(f"{key} must be a numeric IMAP UID")
    return raw


def _lim(a, default=20):
    try:
        return max(1, min(100, int(a.get("limit") or default)))
    except (TypeError, ValueError):
        return default


def _cut(text):
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "\n...[truncated]"


def _decode_hdr(val):
    if not val:
        return ""
    parts = []
    for chunk, charset in email.header.decode_header(str(val)):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def _strip_html(raw_html):
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw_html)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [_WS_RE.sub(" ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _extract_body_and_attachments(msg):
    plain_parts = []
    html_parts = []
    attachments = []
    if msg.is_multipart():
        for part in msg.walk():
            cdisp = str(part.get_content_disposition() or "").lower()
            fname = part.get_filename()
            if fname or cdisp == "attachment":
                attachments.append(_decode_hdr(fname) or "(unnamed attachment)")
                continue
            ctype = (part.get_content_type() or "").lower()
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload is not None:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if (msg.get_content_type() or "").lower() == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)
    body = "\n".join(p.strip() for p in plain_parts if p.strip())
    if not body and html_parts:
        body = _strip_html("\n".join(html_parts))
    return body.strip(), attachments


def _classify(subject, sender="", snippet=""):
    blob = f"{subject}\n{sender}\n{snippet}"
    for cat, rx in _CATEGORY_RULES:
        if rx.search(blob):
            return cat
    return "general"


def _quote_folder(folder):
    escaped = folder.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _select_folder(conn, folder, readonly=True):
    typ, _ = conn.select(_quote_folder(folder), readonly=readonly)
    if typ != "OK":
        raise RuntimeError(f"Could not open mailbox folder: {folder}")


def _search_uids(conn, criteria):
    typ, data = conn.uid("SEARCH", None, *criteria)
    if typ != "OK" or not data or not data[0]:
        return []
    raw = data[0].decode("ascii", errors="ignore").strip()
    return [u for u in raw.split() if _UID_RE.fullmatch(u)]


def _fetch_message(conn, uid):
    typ, data = conn.uid("FETCH", uid, "(FLAGS RFC822)")
    if typ != "OK" or not data:
        raise RuntimeError(f"Message UID {uid} not found.")
    raw_bytes = None
    flags = ""
    for item in data:
        if isinstance(item, tuple) and len(item) >= 2:
            meta = item[0].decode("ascii", errors="ignore") if isinstance(item[0], bytes) else str(item[0])
            flags += meta
            if isinstance(item[1], (bytes, bytearray)):
                raw_bytes = bytes(item[1])
    if raw_bytes is None:
        raise RuntimeError(f"Message UID {uid} could not be read.")
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    seen = "\\Seen" in flags
    return msg, seen


def _fetch_summary(conn, uid):
    msg, seen = _fetch_message(conn, uid)
    subj = _decode_hdr(msg.get("Subject")) or "(no subject)"
    sender = _decode_hdr(msg.get("From")) or "(unknown sender)"
    to = _decode_hdr(msg.get("To")) or ""
    date = _decode_hdr(msg.get("Date")) or ""
    body, attachments = _extract_body_and_attachments(msg)
    snippet = " ".join(body.split())[:160]
    cat = _classify(subj, sender, snippet)
    return {
        "uid": uid,
        "seen": seen,
        "from": sender,
        "to": to,
        "date": date,
        "subject": subj,
        "category": cat,
        "snippet": snippet,
        "body": body,
        "attachments": attachments,
        "message_id": _decode_hdr(msg.get("Message-ID")),
        "reply_to": _decode_hdr(msg.get("Reply-To")),
    }


# ---- read tools ----
def gmail_list_messages(a):
    folder = _folder(a, "INBOX")
    unread_only = bool(a.get("unread_only", True))
    limit = _lim(a, 20)
    query = _clean_header(a.get("query") or "", "query")

    conn, _ = _connect()
    try:
        _select_folder(conn, folder, readonly=True)
        criteria = ["UNSEEN"] if unread_only else ["ALL"]
        if query:
            safe_q = query.replace("\\", "\\\\").replace('"', '\\"')
            criteria.extend(["TEXT", f'"{safe_q}"'])
        uids = _search_uids(conn, criteria)
        if not uids:
            return "(no matching messages)"
        recent = list(reversed(uids[-limit:]))
        rows = []
        for u in recent:
            m = _fetch_summary(conn, u)
            state = "read" if m["seen"] else "UNREAD"
            rows.append(f"UID {m['uid']} [{state}] [{m['category']}] {m['subject']} — {m['from']} ({m['date']})")
        return _cut("\n".join(rows))
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def gmail_search_requests(a):
    folder = _folder(a, "INBOX")
    unread_only = bool(a.get("unread_only", True))
    limit = _lim(a, 20)
    category = str(a.get("category") or "all").strip().lower()
    if category not in _VALID_CATEGORIES:
        raise ValueError(f"category must be one of: {', '.join(_VALID_CATEGORIES)}")

    conn, _ = _connect()
    try:
        _select_folder(conn, folder, readonly=True)
        uids = _search_uids(conn, ["UNSEEN"] if unread_only else ["ALL"])
        if not uids:
            return "(no matching customer requests)"
        # Scan up to max(limit * 3, 60) newest messages so we don't miss requests
        scan_uids = list(reversed(uids[-max(limit * 3, 60):]))
        matches = []
        for u in scan_uids:
            m = _fetch_summary(conn, u)
            if m["category"] == "general":
                continue
            if category != "all" and m["category"] != category:
                continue
            state = "read" if m["seen"] else "UNREAD"
            matches.append(
                f"UID {m['uid']} [{state}] [{m['category']}] {m['subject']}\n"
                f"  From: {m['from']} | Date: {m['date']}\n"
                f"  Preview: {m['snippet'] or '(empty body)'}"
            )
            if len(matches) >= limit:
                break
        return _cut("\n\n".join(matches)) if matches else "(no matching customer requests)"
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def gmail_get_message(a):
    folder = _folder(a, "INBOX")
    uid = _uid(a, "uid")
    conn, _ = _connect()
    try:
        _select_folder(conn, folder, readonly=True)
        m = _fetch_summary(conn, uid)
        lines = [
            f"UID: {m['uid']} ({'read' if m['seen'] else 'UNREAD'})",
            f"Category: {m['category']}",
            f"From: {m['from']}",
        ]
        if m["reply_to"]:
            lines.append(f"Reply-To: {m['reply_to']}")
        if m["to"]:
            lines.append(f"To: {m['to']}")
        lines.append(f"Date: {m['date']}")
        lines.append(f"Subject: {m['subject']}")
        if m["message_id"]:
            lines.append(f"Message-ID: {m['message_id']}")
        if m["attachments"]:
            lines.append(f"Attachments: {', '.join(m['attachments'])}")
        lines.append("")
        lines.append(m["body"] or "(empty body)")
        return _cut("\n".join(lines))
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def gmail_list_drafts(a):
    _, _, _, drafts_folder = _imap_config()
    limit = _lim(a, 20)
    conn, _ = _connect()
    try:
        _select_folder(conn, drafts_folder, readonly=True)
        uids = _search_uids(conn, ["ALL"])
        if not uids:
            return "(no drafts)"
        rows = []
        for u in reversed(uids[-limit:]):
            m = _fetch_summary(conn, u)
            rows.append(f"UID {m['uid']} [DRAFT] To: {m['to'] or '(none)'} | {m['subject']} ({m['date']})")
        return _cut("\n".join(rows))
    finally:
        try:
            conn.logout()
        except Exception:
            pass


# ---- write / consequential tools (never auto-send email!) ----
def gmail_create_draft(a):
    to_addr = _clean_header(_need(a, "to"), "to")
    subject = _clean_header(_need(a, "subject"), "subject")
    body = str(a.get("body") or "").strip()
    if not body:
        raise ValueError("body is required")
    reply_uid = str(a.get("reply_to_uid") or "").strip()
    if reply_uid and not _UID_RE.fullmatch(reply_uid):
        raise ValueError("reply_to_uid must be a numeric IMAP UID")
    src_folder = _folder(a, "INBOX")
    _, _, _, drafts_folder = _imap_config()

    conn, my_addr = _connect()
    try:
        in_reply_to = ""
        references = ""
        if reply_uid:
            _select_folder(conn, src_folder, readonly=True)
            orig = _fetch_summary(conn, reply_uid)
            if orig["message_id"]:
                in_reply_to = orig["message_id"]
                references = orig["message_id"]

        msg = email.message.EmailMessage()
        msg["From"] = my_addr
        msg["To"] = to_addr
        msg["Subject"] = subject
        msg["Date"] = email.utils.formatdate(localtime=True)
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = references
        msg.set_content(body)

        typ, _ = conn.append(
            _quote_folder(drafts_folder),
            r"(\Draft)",
            imaplib.Time2Internaldate(time.time()),
            msg.as_bytes(),
        )
        if typ != "OK":
            raise RuntimeError(f"Failed to save draft into {drafts_folder}.")
        thread_note = f" (threaded reply to UID {reply_uid})" if reply_uid else ""
        return f"Saved draft in {drafts_folder} to {to_addr} — Subject: {subject}{thread_note}. Not sent (review in Gmail Drafts)."
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _post_http(url, data, headers, timeout=15):
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} {exc.reason}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"connection error: {exc.reason}") from None


def _send_slack(title, message, category):
    url = (os.environ.get("ATLAS_SLACK_WEBHOOK_URL") or "").strip()
    if not url:
        return "skipped (ATLAS_SLACK_WEBHOOK_URL not set)"
    payload = json.dumps({"text": f"*[{category.upper()}] {title}*\n{message}"}).encode("utf-8")
    code = _post_http(url, payload, {"Content-Type": "application/json", "User-Agent": "atlas-chat"})
    return f"sent (HTTP {code})"


def _send_push_ntfy(title, message, category, priority):
    url = (os.environ.get("ATLAS_NTFY_URL") or "").strip()
    if not url:
        return "skipped (ATLAS_NTFY_URL not set)"
    headers = {
        "Title": _clean_header(f"[{category.upper()}] {title}", "title"),
        "Priority": _clean_header(priority or "default", "priority"),
        "Tags": "envelope",
        "User-Agent": "atlas-chat",
    }
    tok = (os.environ.get("ATLAS_NTFY_TOKEN") or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    code = _post_http(url, message.encode("utf-8"), headers)
    return f"sent (HTTP {code})"


def _send_sms_twilio(title, message, category):
    sid = (os.environ.get("ATLAS_TWILIO_ACCOUNT_SID") or "").strip()
    tok = (os.environ.get("ATLAS_TWILIO_AUTH_TOKEN") or "").strip()
    src = (os.environ.get("ATLAS_TWILIO_FROM") or "").strip()
    dst = (os.environ.get("ATLAS_TWILIO_TO") or "").strip()
    if not (sid and tok and src and dst):
        return "skipped (ATLAS_TWILIO_ACCOUNT_SID/AUTH_TOKEN/FROM/TO not set)"
    base = (os.environ.get("ATLAS_TWILIO_API") or "https://api.twilio.com").rstrip("/")
    url = f"{base}/2010-04-01/Accounts/{urllib.parse.quote(sid, safe='')}/Messages.json"
    body = urllib.parse.urlencode({
        "From": src,
        "To": dst,
        "Body": f"[{category.upper()}] {title}: {message}"[:1500],
    }).encode("utf-8")
    auth = base64.b64encode(f"{sid}:{tok}".encode("utf-8")).decode("ascii")
    code = _post_http(url, body, {
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "atlas-chat",
    })
    return f"sent (HTTP {code})"


def _send_signal(title, message, category):
    url = (os.environ.get("ATLAS_SIGNAL_API_URL") or "").strip()
    src = (os.environ.get("ATLAS_SIGNAL_FROM") or "").strip()
    dst = (os.environ.get("ATLAS_SIGNAL_TO") or "").strip()
    if not (url and src and dst):
        return "skipped (ATLAS_SIGNAL_API_URL/FROM/TO not set)"
    payload = json.dumps({
        "message": f"[{category.upper()}] {title}\n{message}",
        "number": src,
        "recipients": [dst],
    }).encode("utf-8")
    code = _post_http(url, payload, {"Content-Type": "application/json", "User-Agent": "atlas-chat"})
    return f"sent (HTTP {code})"


def gmail_notify_request(a):
    title = _clean_header(_need(a, "title"), "title")
    message = _need(a, "message")
    category = str(a.get("category") or "enquiry").strip().lower() or "enquiry"
    priority = str(a.get("priority") or "default").strip().lower()
    if priority not in ("min", "low", "default", "high", "urgent"):
        priority = "default"

    req_channels = a.get("channels")
    if req_channels is None:
        channels = list(_VALID_CHANNELS)
    else:
        if not isinstance(req_channels, list) or not req_channels:
            raise ValueError("channels must be a non-empty list of: slack, push, sms, signal")
        channels = [str(c).strip().lower() for c in req_channels]
        bad = [c for c in channels if c not in _VALID_CHANNELS]
        if bad:
            raise ValueError(f"unsupported channels: {', '.join(bad)} (allowed: {', '.join(_VALID_CHANNELS)})")

    dispatch = {
        "slack": lambda: _send_slack(title, message, category),
        "push": lambda: _send_push_ntfy(title, message, category, priority),
        "sms": lambda: _send_sms_twilio(title, message, category),
        "signal": lambda: _send_signal(title, message, category),
    }

    results = []
    sent_count = 0
    for ch in channels:
        try:
            status = dispatch[ch]()
            if status.startswith("sent"):
                sent_count += 1
            results.append(f"- {ch}: {status}")
        except Exception as exc:  # noqa: BLE001
            results.append(f"- {ch}: error ({exc})")

    header = f"Notification [{category}] {title} ({sent_count}/{len(channels)} delivered):"
    return "\n".join([header, *results])


def _s(props=None, required=None):
    return {"type": "object", "properties": props or {}, "required": required or []}


_STR, _INT, _BOOL = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
_CAT = {"type": "string", "enum": list(_VALID_CATEGORIES)}
_PRIO = {"type": "string", "enum": ["min", "low", "default", "high", "urgent"]}
_CHANNELS = {"type": "array", "items": {"type": "string", "enum": list(_VALID_CHANNELS)}}

TOOLS = [
    ("gmail_list_messages",
     "List unread or recent emails from a Gmail folder (default INBOX) with auto-detected request category.",
     _s({"folder": _STR, "unread_only": _BOOL, "limit": _INT, "query": _STR})),
    ("gmail_search_requests",
     "Find unread or recent customer requests (bookings, appointments, callouts, enquiries, form submissions).",
     _s({"category": _CAT, "unread_only": _BOOL, "limit": _INT, "folder": _STR})),
    ("gmail_get_message",
     "Read the full headers, body, and attachment names of one email by its IMAP UID.",
     _s({"uid": _STR, "folder": _STR}, ["uid"])),
    ("gmail_list_drafts",
     "List existing draft replies in [Gmail]/Drafts to avoid duplicate drafts.",
     _s({"limit": _INT})),
    ("gmail_create_draft",
     "Save a draft reply into [Gmail]/Drafts (NEVER auto-sends). Optionally pass reply_to_uid to thread the reply.",
     _s({"to": _STR, "subject": _STR, "body": _STR, "reply_to_uid": _STR, "folder": _STR}, ["to", "subject", "body"])),
    ("gmail_notify_request",
     "Notify the owner of a new customer request via configured channels (slack, push/ntfy, sms/twilio, signal).",
     _s({"title": _STR, "message": _STR, "category": _STR, "priority": _PRIO, "channels": _CHANNELS}, ["title", "message"])),
]
_FN = {name: globals()[name] for name, _, _ in TOOLS}


def handle(msg):
    """Return a response dict, or None for notifications."""
    method, rid = msg.get("method"), msg.get("id")
    if rid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2024-11-05",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "atlas-gmail", "version": "1.0"}}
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
