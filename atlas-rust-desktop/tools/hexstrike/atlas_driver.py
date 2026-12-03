"""Turn a finished tool run into an analysis and the next steps the operator can take.

This is the engine behind the guided "driver" in the dashboard: after a job ends, the UI
asks for its analysis and shows (1) what the run found, pulled out of the raw output, and
(2) a short list of suggested next tools, each already filled in with a value from this run,
so the operator reads the result, picks a next step, edits the inputs, and moves on.

Everything here is a pure function of text. It runs no command, opens no socket and needs no
HexStrike import, so it is tested on its own (validation-tests/test_hexstrike_driver.py).

A suggestion only ever names a tool that is actually in the catalogue, and only fills an input
that tool really declares — the caller passes the live tool table, so a suggestion can never
point at a tool or an argument that does not exist.
"""
import re

# --- what we pull out of raw tool output -------------------------------------------------

# "80/tcp   open  http" (nmap / rustscan / masscan verbose).
_PORT = re.compile(r"^\s*(\d{1,5})/(tcp|udp)\s+open\s+([A-Za-z0-9_.\-]+)?", re.MULTILINE)
# "Nmap scan report for scanme.nmap.org (45.33.32.156)" → the host this block is about.
_NMAP_HOST = re.compile(r"Nmap scan report for\s+([^\s()]+)(?:\s+\(([\d.]+)\))?")
# nuclei: "[template-id] [http] [high] https://host/path"
_NUCLEI = re.compile(
    r"\[([A-Za-z0-9][\w.\-]+)\]\s+\[[\w\-]+\]\s+\[(info|low|medium|high|critical)\]\s+(https?://\S+)",
    re.IGNORECASE,
)
# gobuster / dirsearch / feroxbuster path hits, in their several shapes.
_PATH_GOBUSTER = re.compile(r"^(/\S+)\s+\(Status:\s*(\d{3})\)", re.MULTILINE)
_PATH_FEROX = re.compile(r"^\s*(\d{3})\s+\w+\s+.*?\s(https?://\S+)", re.MULTILINE)
_URL = re.compile(r"https?://[^\s'\"<>)\]]+")
_IPV4 = re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")
# A bare hostname on its own line (subfinder / amass / assetfinder output).
_HOSTLINE = re.compile(
    r"^(?:\[[^\]]*\]\s*)?((?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z]{2,})\s*$",
    re.MULTILINE | re.IGNORECASE,
)
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,}\b")
_HASH = re.compile(r"\b([a-fA-F0-9]{32}|[a-fA-F0-9]{40}|[a-fA-F0-9]{64})\b")

# Ports that mean "there is a web app here", even when the service name is blank.
WEB_PORTS = {80, 443, 591, 2082, 2087, 2095, 3000, 5000, 8000, 8008, 8080, 8081, 8088,
             8443, 8834, 8888, 9000, 9090, 9443}
WEB_SERVICES = re.compile(r"http|https|ssl|web|proxy", re.IGNORECASE)
TLS_PORTS = {443, 8443, 9443, 2087, 2083, 2096}

NET_TOOL = re.compile(
    r"nmap|masscan|rustscan|autorecon|amass|subfinder|fierce|dnsenum|dnsrecon|arp|nbtscan|"
    r"enum4linux|smbmap|rpcclient|netexec|responder|nuclei|nikto|gobuster|ffuf|feroxbuster|"
    r"dirsearch|dirb|httpx|katana|hakrawler|sqlmap|wpscan|dalfox|xsser|wafw00f|hydra|gau|wayback",
    re.IGNORECASE,
)


def _dedupe(seq):
    seen, out = set(), []
    for item in seq:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def extract_findings(tool, args, output, result=""):
    """Everything worth acting on, pulled out of a run's text. Order: ports, vulns, paths, hosts."""
    text = "%s\n%s" % (output or "", result or "")
    findings = []

    # Open ports, tied to the host the report names (nmap) or the target we were given.
    host = None
    hosts_seen = {}
    for match in _NMAP_HOST.finditer(text):
        name, ip = match.group(1), match.group(2)
        host = name or ip
        hosts_seen[match.end()] = host
    target_arg = _first_str(args, ("target", "host", "ip", "address", "url", "domain"))
    for match in _PORT.finditer(text):
        port = int(match.group(1))
        if port > 65535:
            continue
        # The nearest "scan report for" above this line names the host; else the target input.
        owner = next((h for end, h in sorted(hosts_seen.items()) if end <= match.start()), None)
        owner = owner or _host_of(target_arg) or "the target"
        findings.append({
            "kind": "open_port", "host": owner, "port": port, "proto": match.group(2),
            "service": (match.group(3) or "").strip() or "unknown",
            "label": "%s:%d %s" % (owner, port, (match.group(3) or "").strip() or match.group(2)),
        })

    # nuclei findings (id + severity + url).
    for tid, sev, url in _NUCLEI.findall(text):
        findings.append({"kind": "vuln", "id": tid, "severity": sev.lower(), "url": url,
                         "label": "%s (%s) on %s" % (tid, sev.lower(), url)})

    # Discovered paths / urls from content discovery.
    for path, status in _PATH_GOBUSTER.findall(text):
        findings.append({"kind": "path", "path": path, "status": int(status), "url": "",
                         "label": "%s (%s)" % (path, status)})
    for status, url in _PATH_FEROX.findall(text):
        findings.append({"kind": "path", "path": _path_of(url), "status": int(status), "url": url,
                         "label": "%s (%s)" % (url, status)})

    # Plain urls and hosts, minus the ones already captured above.
    known_urls = {f.get("url") for f in findings if f.get("url")}
    for url in _dedupe(_URL.findall(text)):
        if url.rstrip("/") in known_urls or url in known_urls:
            continue
        findings.append({"kind": "url", "url": url, "label": url})
    for hostname in _dedupe(_HOSTLINE.findall(text)):
        findings.append({"kind": "host", "host": hostname, "label": hostname})

    # OSINT-ish leftovers.
    for email in _dedupe(_EMAIL.findall(text)):
        findings.append({"kind": "email", "value": email, "label": email})
    for digest in _dedupe(_HASH.findall(text)):
        findings.append({"kind": "hash", "value": digest,
                         "label": "%s… (%d hex)" % (digest[:12], len(digest))})

    return findings


# --- turning findings into the next tool to run ------------------------------------------

# Preferred input name for each kind of value we want to hand to the next tool.
_ARG_PREFERENCE = {
    "url": ("url", "target", "endpoint", "target_url", "host"),
    "host": ("target", "host", "domain", "url", "ip", "address"),
    "ip": ("target", "ip", "host", "address", "url"),
    "domain": ("domain", "target", "host", "url"),
}


def _first_str(args, names):
    for name in names:
        value = (args or {}).get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _host_of(value):
    if not value:
        return None
    value = re.sub(r"^\w+://", "", value).split("/")[0]
    return value.split(":")[0] or None


def _path_of(url):
    m = re.match(r"https?://[^/]+(/\S*)", url or "")
    return m.group(1) if m else "/"


def _web_url(host, port, service):
    scheme = "https" if port in TLS_PORTS or "https" in service or "ssl" in service else "http"
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return "%s://%s" % (scheme, host)
    return "%s://%s:%d" % (scheme, host, port)


def _pick_arg(spec, kind):
    """The real input name on `spec` best suited to carry a value of this kind, or None."""
    props = (spec or {}).get("properties", {}) or {}
    for name in _ARG_PREFERENCE.get(kind, ("target", "url", "host")):
        if name in props:
            return name
    required = (spec or {}).get("required", []) or []
    for name in required:  # fall back to the first required text input
        if props.get(name, {}).get("type", "string") in ("string", None):
            return name
    return None


def _offer(specs, tool, kind, value, reason, confidence, extra=None):
    """Build one suggestion if `tool` exists and can take `value`; else None."""
    spec = specs.get(tool)
    if spec is None:
        return None
    arg = _pick_arg(spec, kind)
    if arg is None:
        return None
    args = {arg: value}
    if extra:
        args.update({k: v for k, v in extra.items() if k in (spec.get("properties") or {})})
    return {"tool": tool, "args": args, "reason": reason, "confidence": confidence,
            "on": value}


# For each open service, the tools worth pointing at it (first that exists wins per role).
_WEB_FOLLOWERS = ("nuclei_scan", "httpx_probe", "wafw00f_scan", "nikto_scan", "gobuster_scan",
                  "feroxbuster_scan", "katana_crawl", "whatweb")
_SMB_FOLLOWERS = ("enum4linux_scan", "enum4linux_ng_advanced", "smbmap_scan", "netexec_scan")
_HOST_FOLLOWERS = ("httpx_probe", "nmap_scan", "nmap_advanced_scan")


def suggest_next(tool, findings, specs, limit=6):
    """A short, ordered list of next tools, each pre-filled from a finding. Highest value first."""
    out = []

    def add(offer):
        if offer and not any(o["tool"] == offer["tool"] and o["on"] == offer["on"] for o in out):
            out.append(offer)

    web_ports = [f for f in findings if f["kind"] == "open_port"
                 and (f["port"] in WEB_PORTS or WEB_SERVICES.search(f["service"]))]
    for f in web_ports[:3]:
        url = _web_url(f["host"], f["port"], f["service"])
        for follower in _WEB_FOLLOWERS:
            add(_offer(specs, follower, "url", url,
                       "Open web service %d/%s — probe it." % (f["port"], f["proto"]), "high"))
            if len([o for o in out if o["on"] == url]) >= 2:
                break

    for f in [x for x in findings if x["kind"] == "open_port" and x["port"] in (139, 445)][:2]:
        for follower in _SMB_FOLLOWERS:
            add(_offer(specs, follower, "host", f["host"],
                       "SMB on %d — enumerate shares and users." % f["port"], "high"))
            break

    for f in [x for x in findings if x["kind"] == "open_port" and x["port"] == 22][:1]:
        add(_offer(specs, "hydra_attack", "host", f["host"],
                   "SSH open — credential testing (needs a wordlist and authorization).", "low"))

    # Subdomains / hosts from passive recon → probe which are alive, then scan.
    for f in [x for x in findings if x["kind"] == "host"][:3]:
        for follower in _HOST_FOLLOWERS:
            add(_offer(specs, follower, "host", f["host"],
                       "Discovered host — check it is alive, then scan it.", "medium"))
            break

    # Content-discovery hits and loose urls → vuln-scan them.
    url_targets = _dedupe([f["url"] for f in findings if f["kind"] in ("path", "url") and f.get("url")])
    for url in url_targets[:3]:
        add(_offer(specs, "nuclei_scan", "url", url, "Discovered URL — scan for known issues.", "medium"))
        if "?" in url:
            add(_offer(specs, "sqlmap_scan", "url", url, "URL has parameters — test for SQL injection.", "medium"))
            add(_offer(specs, "dalfox_xss_scan", "url", url, "URL has parameters — test for XSS.", "medium"))

    # vuln follow-through: a confirmed finding with parameters is worth a targeted tool.
    for f in [x for x in findings if x["kind"] == "vuln" and "?" in x.get("url", "")][:2]:
        add(_offer(specs, "sqlmap_scan", "url", f["url"],
                   "Parametered URL flagged by nuclei — test for SQL injection.", "medium"))

    order = {"high": 0, "medium": 1, "low": 2}
    out.sort(key=lambda o: order.get(o["confidence"], 3))
    return out[:limit]


def summarize(tool, findings):
    """One plain sentence describing what the run turned up."""
    if not findings:
        return "No ports, URLs, hosts or findings were pulled out of this run's output."
    by = {}
    for f in findings:
        by[f["kind"]] = by.get(f["kind"], 0) + 1
    bits = []
    names = {"open_port": "open port", "vuln": "finding", "path": "discovered path",
             "url": "URL", "host": "host", "email": "email", "hash": "hash", "ip": "address"}
    for kind in ("open_port", "vuln", "path", "host", "url", "email", "hash"):
        if by.get(kind):
            n = by[kind]
            bits.append("%d %s%s" % (n, names[kind], "" if n == 1 else "s"))
    web = sum(1 for f in findings if f["kind"] == "open_port"
              and (f["port"] in WEB_PORTS or WEB_SERVICES.search(f["service"])))
    tail = " %d of them web service%s." % (web, "" if web == 1 else "s") if web else ""
    return "Found " + ", ".join(bits) + "." + tail


def analyze(tool, args, output, result="", specs=None):
    """Full driver payload for a finished run: findings, a summary, and the next steps."""
    specs = specs or {}
    findings = extract_findings(tool, args or {}, output or "", result or "")
    return {
        "summary": summarize(tool, findings),
        "findings": findings,
        "suggestions": suggest_next(tool, findings, specs),
    }
