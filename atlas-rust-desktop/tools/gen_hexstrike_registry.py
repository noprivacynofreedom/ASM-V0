#!/usr/bin/env python3
"""Parse hexstrike_mcp.py and emit a TS catalog of all MCP tools."""
import re, sys, json

src_path, out_path = sys.argv[1], sys.argv[2]
with open(src_path, "r", encoding="utf-8", errors="replace") as f:
    text = f.read()

# Match @mcp.tool()/@app.tool ... def NAME(ARGS) -> ...: then docstring
pat = re.compile(
    r"@(?:mcp|app)\.tool\(\)\s*\n\s*def\s+([a-zA-Z0-9_]+)\s*\((.*?)\)\s*->.*?:\s*\n\s*\"\"\"\s*\n?\s*(.*?)\n",
    re.DOTALL,
)

CATEGORY_RULES = [
    ("Platform / Monitoring", ["cache", "telemetry", "dashboard", "system_metrics",
                               "server_health", "error_handling", "error_recovery",
                               "format_tool_output", "monitor_cve", "vulnerability_intelligence",
                               "get_live", "health", "_metrics", "statistics", "cve_feeds"]),
    ("Network Recon", ["nmap", "masscan", "rustscan", "autorecon", "amass", "subfinder",
                        "fierce", "dnsenum", "dnsrecon", "arp_scan", "nbtscan", "responder",
                        "netexec", "enum4linux", "rpcclient", "smbmap", "snmp", "crackmapexec",
                        "ping", "traceroute", "host_", "discovery", "port"]),
    ("Web", ["gobuster", "dirb", "dirsearch", "ffuf", "feroxbuster", "nikto", "nuclei",
             "sqlmap", "wpscan", "wafw00f", "whatweb", "katana", "gau", "hakrawler", "arjun",
             "paramspider", "dalfox", "xss", "httpx", "http_", "web_", "crawl", "fuzzer", "burp",
             "api", "graphql", "jaeles", "zap_scan", "wfuzz", "dotdotpwn", "jwt", "qsreplace",
             "uro_url", "browser_agent"]),
    ("Cloud / Container", ["prowler", "trivy", "scout", "cloudmapper", "pacu", "kube", "docker",
                           "clair", "falco", "checkov", "terrascan", "cloudsplaining",
                           "cloud", "container", "k8s", "iac", "aws", "azure", "gcp"]),
    ("Binary / RE", ["gdb", "radare2", "ghidra", "binwalk", "ropgadget", "checksec", "objdump",
                     "pwntools", "one_gadget", "libc", "strings", "xxd", "readelf", "nm_",
                     "ltrace", "strace", "angr", "pwninit", "ropper", "elf", "disasm",
                     "decompile", "reverse", "binary"]),
    ("Password / Crypto", ["john", "hashcat", "hydra", "medusa", "hash_", "hash-identifier",
                           "cewl", "crunch", "crack", "patator", "brute", "hashpump"]),
    ("Exploitation", ["metasploit", "msfvenom", "msf_", "searchsploit", "exploit", "payload",
                      "shellcode", "generate_payload"]),
    ("Forensics", ["volatility", "foremost", "steghide", "exiftool", "stegseek", "scalpel",
                   "forensic", "memory", "carve", "stego"]),
    ("OSINT", ["theharvester", "sherlock", "recon-ng", "reconng", "shodan", "censys",
               "spiderfoot", "osint", "harvest", "email_", "social"]),
    ("Files / Runtime", ["create_file", "modify_file", "delete_file", "list_files", "read_file",
                         "write_file", "install_python", "execute_python", "execute_command",
                         "run_command", "file_", "process", "upload", "download"]),
    ("AI / Orchestration", ["ai_", "_ai", "workflow", "attack_chain", "attack_suite",
                            "smart_scan", "intelligent", "threat_hunt", "correlate_threat",
                            "discover_attack", "analyze_target", "select_optimal",
                            "optimize_tool", "scan_summary", "bugbounty"]),
]

def categorize(name: str) -> str:
    low = name.lower()
    for cat, keys in CATEGORY_RULES:
        for k in keys:
            if k in low:
                return cat
    return "General"

tools = []
seen = set()
for m in pat.finditer(text):
    name = m.group(1)
    if name in seen:
        continue
    seen.add(name)
    desc = m.group(3).strip().rstrip(".")
    # collapse whitespace
    desc = re.sub(r"\s+", " ", desc)
    if not desc:
        desc = f"hexstrike-ai tool: {name}"
    tools.append({
        "id": name,
        "name": name.replace("_", " ").title(),
        "mcpTool": name,
        "category": categorize(name),
        "description": desc,
    })

tools.sort(key=lambda t: (t["category"], t["name"]))

# Summary to stderr
from collections import Counter
cats = Counter(t["category"] for t in tools)
print(f"Parsed {len(tools)} tools", file=sys.stderr)
for c, n in sorted(cats.items()):
    print(f"  {c}: {n}", file=sys.stderr)

header = """// AUTO-GENERATED from hexstrike-ai/hexstrike_mcp.py — do not hand-edit tool rows.
// Regenerate: python gen_hexstrike_registry.py hexstrike_mcp.py hexstrikeTools.ts
// To add a NEW tool to the dashboard, append an entry to HEXSTRIKE_MCP_TOOLS below
// (or register an interactive client tool in clientTools.tsx). Nothing else to wire.

import type { HexstrikeToolMeta } from '../types';

export const HEXSTRIKE_MCP_TOOLS: HexstrikeToolMeta[] = """

body = json.dumps(tools, indent=2, ensure_ascii=False)
with open(out_path, "w", encoding="utf-8") as f:
    f.write(header + body + ";\n")
print(f"Wrote {out_path}", file=sys.stderr)
