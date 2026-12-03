"""What each HexStrike run is touching, as it happens: targets, scope and a console feed.

Two sources, and the screen always says which one is in use:

  packets  Inside the Kali container. `tcpdump` sees every packet the container sends, raw
           scans included. Only used in the container: on a normal PC it would see all traffic.
  sockets  Without the container. The open connections of the run's processes, sampled twice a
           second. It can miss short connections and cannot see raw-packet scans.

This reports what happened. It does not block traffic: stopping a run on a scope breach takes
effect after the first packet has left.
"""
import ipaddress
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
from collections import deque
from urllib.parse import urlsplit

import psutil

FEED_LIMIT = 2000
MAX_TARGETS = 2000
ROW_LIMIT = 200
PORT_LIMIT = 64
SAMPLE_SECONDS = 0.5
LATE_PACKET_SECONDS = 1.5

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
HOSTNAME = re.compile(r"^(?!-)[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*\.?$")

# ---------------------------------------------------------------- packets

LINE = re.compile(r"^\S+\s+(?P<iface>\S+)\s+(?P<way>In|Out|B|M|P)\s+(?P<rest>.+)$")
IP_PACKET = re.compile(r"^IP6? (?P<src>\S+) > (?P<dst>\S+): (?P<info>.*)$")
ARP_REQUEST = re.compile(r"^ARP, Request who-has (?P<who>\S+) (?:\([^)]*\) )?tell ")
ARP_REPLY = re.compile(r"^ARP, Reply (?P<who>\S+) is-at ")
LENGTH = re.compile(r"(?:^tcp|length) (\d+)")


def split_address(text):
    """'203.0.113.1.80' -> ('203.0.113.1', 80). The port is absent for ICMP."""
    try:
        ipaddress.ip_address(text)
        return text, None
    except ValueError:
        host, _, port = text.rpartition(".")
        ipaddress.ip_address(host)
        return host, int(port)


def parse_packet(line, api_port):
    """One `tcpdump -i any -nn -q -tt` line -> (way, peer ip, peer port, protocol, bytes)."""
    match = LINE.match(line.strip())
    if not match or match["iface"] == "lo":
        return None
    way = "out" if match["way"] == "Out" else "in"
    rest = match["rest"]
    arp = ARP_REQUEST.match(rest) if way == "out" else ARP_REPLY.match(rest)
    length = LENGTH.search(rest)
    try:
        if arp:
            size = int(length[1]) if length else 0
            return way, str(ipaddress.ip_address(arp["who"])), None, "arp", size
        packet = IP_PACKET.match(rest)
        if not packet:
            return None
        source, source_port = split_address(packet["src"])
        target, target_port = split_address(packet["dst"])
    except ValueError:
        return None
    # Atlas talking to this server is not something a tool touched.
    if (way == "out" and source_port == api_port) or (way == "in" and target_port == api_port):
        return None
    peer, port = (target, target_port) if way == "out" else (source, source_port)
    if ipaddress.ip_address(peer).is_loopback:
        return None
    info = packet["info"]
    length = LENGTH.search(info)
    if info.startswith("tcp"):
        protocol = "tcp"
    elif info.startswith("ICMP"):
        protocol = "icmp"
    else:
        protocol = "udp"
    return way, peer, port, protocol, int(length[1]) if length else 0


# ---------------------------------------------------------------- scope


class ScopeError(ValueError):
    pass


def resolve_addresses(host):
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(host, None)})
    except (OSError, UnicodeError):
        return []


class Scope:
    """The targets a run is allowed to touch: addresses, ranges, host names and URLs."""

    def __init__(self, entries, resolve=resolve_addresses):
        for entry in entries:
            if not isinstance(entry, str):
                raise ScopeError(f"scope entries must be text, not {type(entry).__name__}")
        self.entries = [entry.strip() for entry in entries if entry.strip()]
        self.networks, self.hosts, self.names, self.unresolved = [], [], {}, []
        self.resolve, self.resolved_at = resolve, time.time()
        for entry in self.entries:
            network = self._network(entry)
            if network is not None:
                self.networks.append(network)
                continue
            try:
                host = urlsplit(entry if "://" in entry else "//" + entry).hostname or ""
            except ValueError:
                host = ""
            network = self._network(host)
            if network is not None:
                self.networks.append(network)
            elif "*" in entry:
                raise ScopeError("Wildcards cannot be checked against addresses (%s). "
                                 "List host names, addresses or ranges." % entry)
            elif not HOSTNAME.match(host) or any(c.isspace() for c in entry):
                raise ScopeError("Not a host, address, range or URL: %s" % entry)
            else:
                self.hosts.append(host)
                if not self._learn(host):
                    self.unresolved.append(host)

    @staticmethod
    def _network(text):
        try:
            return ipaddress.ip_network(text, strict=False)
        except ValueError:
            return None

    def _learn(self, host):
        addresses = self.resolve(host)
        for address in addresses:
            self.names.setdefault(address, host)
        return bool(addresses)

    def name_of(self, ip):
        return self.names.get(ip)

    def status(self, ip):
        if not self.entries:
            return "unscoped"
        address = ipaddress.ip_address(ip)
        if ip in self.names or any(address in network for network in self.networks):
            return "in"
        # A host behind several addresses can hand out new ones. Look again, not too often.
        if self.hosts and time.time() - self.resolved_at > 30:
            self.resolved_at = time.time()
            for host in self.hosts:
                self._learn(host)
            if ip in self.names:
                return "in"
        return "out"


# ---------------------------------------------------------------- console feed


class Feed:
    """The console lines of one run, oldest dropped first."""

    def __init__(self, sink=None):
        self.events, self.total, self.sink = deque(maxlen=FEED_LIMIT), 0, sink
        self.lock = threading.Lock()

    def add(self, kind, text):
        with self.lock:
            event = {"seq": self.total, "at": time.time(), "kind": kind, "text": text}
            self.total += 1
            self.events.append(event)
        if self.sink:
            self.sink(event)

    def tail(self, count=400):
        with self.lock:
            return list(self.events)[-count:]


def describe_address(ip, notes):
    if ip in notes:
        return notes[ip]
    address = ipaddress.ip_address(ip)
    if address.is_multicast or ip == "255.255.255.255":
        return "broadcast or multicast"
    return "private network" if address.is_private else "public internet"


class Activity:
    """Every address one run touched."""

    def __init__(self, scope, feed, notes=None, infra=None):
        self.scope, self.feed, self.notes = scope, feed, notes or {}
        self.targets, self.overflow = {}, set()
        self.outside = 0
        self.shared = False  # another run was active, so some traffic may belong to it
        self.source = "sockets"       # the watcher sets this to "packets" in the container
        self.source_detail = ""
        # DNS resolver and default gateway: the container must use these to reach any target,
        # so they are shown but never counted as a scope breach and never trigger a stop.
        self.infra = set(infra or [])
        self.lock = threading.Lock()

    def status_of(self, ip):
        return "infra" if ip in self.infra else self.scope.status(ip)

    def counts(self):
        return {"touched": len(self.targets) + len(self.overflow), "outside_scope": self.outside}

    def _announce(self, ip, status):
        """Say that an address is new. A big sweep is summarised instead of listed."""
        where = describe_address(ip, self.notes)
        name = self.scope.name_of(ip)
        label = "%s (%s)" % (ip, name) if name else ip
        total = len(self.targets) + len(self.overflow)
        if status == "out":
            self.outside += 1
            if self.outside <= 100:
                self.feed.add("scope", "OUTSIDE SCOPE: contacting %s, %s" % (label, where))
            elif self.outside % 100 == 0:
                self.feed.add("scope", "OUTSIDE SCOPE: %d addresses so far" % self.outside)
        elif status == "infra":
            self.feed.add("target", "Using %s (%s)" % (label, where))
        elif total <= 200:
            judged = "in scope, " if status == "in" else ""
            self.feed.add("target", "Contacting %s (%s%s)" % (label, judged, where))
        elif total % 100 == 0:
            self.feed.add("target", "%d addresses contacted so far" % total)

    def packet(self, way, ip, port, protocol, size):
        """Record one packet. True when it is the first one sent to an address outside scope."""
        with self.lock:
            now = time.time()
            row = self.targets.get(ip)
            if row is None:
                if ip in self.overflow:
                    return False
                status = self.status_of(ip)
                if len(self.targets) >= MAX_TARGETS:
                    self.overflow.add(ip)
                    self._announce(ip, status)
                    return status == "out" and way == "out"
                row = self.targets[ip] = {
                    "ip": ip, "status": status, "ports": {}, "sent": 0, "received": 0,
                    "bytes_sent": 0, "first": now, "last": now}
                self._announce(ip, status)
                new_breach = status == "out" and way == "out"
            else:
                new_breach = row["status"] == "out" and way == "out" and not row["sent"]
            row["last"] = now
            if way == "in":
                if not row["received"]:
                    self.feed.add("found", "%s answered: something is there" % ip)
                row["received"] += 1
                return False
            row["sent"] += 1
            row["bytes_sent"] += size
            if port is not None:
                key = "%d/%s" % (port, protocol)
                if key not in row["ports"]:
                    row["ports"][key] = True
                    count = len(row["ports"])
                    if count <= 5 and len(self.targets) <= 20:
                        self.feed.add("target", "Probing %s port %s" % (ip, key))
                    elif count % 100 == 0:
                        self.feed.add("target", "%s: %d ports probed so far" % (ip, count))
            return new_breach

    def snapshot(self):
        with self.lock:
            rows = sorted(self.targets.values(), key=lambda r: (r["status"] != "out", r["first"]))
            return {
                "touched": len(self.targets) + len(self.overflow),
                "outside_scope": self.outside,
                "source": self.source,
                "source_detail": self.source_detail,
                "scope": self.scope.entries,
                "unresolved": self.scope.unresolved,
                "answered": sum(1 for r in rows if r["received"]),
                "targets_hidden": max(0, len(rows) - ROW_LIMIT) + len(self.overflow),
                "targets": [{
                    **row,
                    "name": self.scope.name_of(row["ip"]),
                    "note": describe_address(row["ip"], self.notes),
                    "ports": list(row["ports"])[:PORT_LIMIT],
                    "port_count": len(row["ports"]),
                } for row in rows[:ROW_LIMIT]],
            }


# --------------------------------------------- the console line for a result the tool printed
#
# These turn a tool's own output line into one short, plain console line ("Found open port
# 22/tcp on 203.0.113.5"). They never invent anything: every result is the tool's own words,
# reworded for the live console. The job's full raw output is still served verbatim by
# atlas_jobs (GET /atlas/jobs/<id>) so you can always check a line against the real output.
# A credential line points at the raw output rather than repeating the password into the feed.


def _service(m):
    return "Service on %s/%s: %s" % (m[1], m[2], " ".join(("%s %s" % (m[3], m[4])).split()))


FINDINGS = [(re.compile(pattern, re.IGNORECASE), build) for pattern, build in (
    (r"^Scanning (.+?) \[(\d+) ports?\]", lambda m: "Scanning %s (%s ports)" % (m[1], m[2])),
    (r"^Initiating (.+?) at \d", lambda m: "Starting %s" % m[1]),
    (r"^Discovered open port (\d+/\w+) on (\S+)", lambda m: "Found open port %s on %s" % (m[1], m[2])),
    (r"^Open (\S+):(\d+)$", lambda m: "Found open port %s on %s" % (m[2], m[1])),
    (r"^(\d+)/(tcp|udp)\s+open\s+(\S+)(.*)$", _service),
    (r"^(\d{1,3}(?:\.\d{1,3}){3})\s+((?:[0-9a-f]{2}:){5}[0-9a-f]{2})\s+(.*)$",
     lambda m: "Found device %s (%s) %s" % (m[1], m[2], m[3].strip())),
    (r"^(/?[\w./%~-]+)\s+\(Status: (\d{3})\)", lambda m: "Found %s (HTTP %s)" % (m[1], m[2])),
    (r"^(\S+)\s+\[Status: (\d{3}), Size:", lambda m: "Found %s (HTTP %s)" % (m[1], m[2])),
    (r"^\+ (https?://\S+) \(CODE:(\d{3})", lambda m: "Found %s (HTTP %s)" % (m[1], m[2])),
    (r"^(\d{3})\s+(?:GET|POST|HEAD)\s+\d+l\s+\d+w\s+\d+c\s+(\S+)",
     lambda m: "Found %s (HTTP %s)" % (m[2], m[1])),
    (r"^\[([\w:.-]+)\] \[\w+\] \[(info|low|medium|high|critical|unknown)\] (\S+)",
     lambda m: "nuclei %s: %s at %s" % (m[2], m[1], m[3])),
    (r"^\[(\d+)\]\[([\w-]+)\] host: (\S+)\s+login: (\S*)",
     lambda m: "Working login found on %s (%s, port %s) for user %s. Password is in the raw output."
     % (m[3], m[2], m[1], m[4])),
    (r"^Parameter: (\S+) \((\w+)\)", lambda m: "sqlmap: injectable parameter %s (%s)" % (m[1], m[2])),
    (r"^Found: (\S+)", lambda m: "Found %s" % m[1]),
)]


def finding(line):
    """A console line for something the tool says it found, or None."""
    text = ANSI.sub("", line).strip()
    for pattern, build in FINDINGS:
        match = pattern.search(text)
        if match:
            return build(match)[:300]
    return None


# ---------------------------------------------------------------- watching


def default_gateway():
    try:
        with open("/proc/net/route") as table:
            for row in list(table)[1:]:
                fields = row.split()
                if fields[1] == "00000000":
                    return socket.inet_ntoa(struct.pack("<L", int(fields[2], 16)))
    except (OSError, IndexError, ValueError):
        pass
    return None


def dns_servers():
    servers = []
    try:
        with open("/etc/resolv.conf") as conf:
            for row in conf:
                if row.startswith("nameserver"):
                    parts = row.split()
                    if len(parts) > 1:
                        servers.append(parts[1])
    except OSError:
        pass
    return servers


class Monitor:
    """Feeds packets (or sampled connections), new output and new processes into the runs."""

    def __init__(self, api_port, runs, stop, capture):
        self.api_port, self.runs, self.stop = api_port, runs, stop
        self.source, self.gateway, self.notes = "sockets", None, {}
        self.infra = set()  # DNS resolver + gateway: shown, never a scope breach
        if capture:
            self._start_capture()
        threading.Thread(target=self._sample_forever, daemon=True).start()

    def _start_capture(self):
        if os.name == "nt" or not shutil.which("tcpdump"):
            return
        process = subprocess.Popen(
            ["tcpdump", "-i", "any", "-p", "-nn", "-q", "-tt", "-l", "--immediate-mode"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        time.sleep(1)
        if process.poll() is not None:
            print("Packet capture did not start. Using sampled connections.", flush=True)
            return
        self.source, self.gateway = "packets", default_gateway()
        if self.gateway:
            self.notes[self.gateway] = "network gateway (how the container reaches any target)"
            self.infra.add(self.gateway)
        for server in dns_servers():
            self.notes.setdefault(server, "DNS resolver (name lookups)")
            self.infra.add(server)
        for address in resolve_addresses("host.docker.internal"):
            self.notes[address] = "YOUR WINDOWS PC"
        threading.Thread(target=self._read_packets, args=(process,), daemon=True).start()

    def _read_packets(self, process):
        for line in process.stdout:
            try:
                packet = parse_packet(line, self.api_port)
                if packet and not (packet[3] == "arp" and packet[1] == self.gateway):
                    self._deliver(*packet)
            except Exception as error:  # one odd line must not end the capture
                print("Packet line skipped: %s" % error, flush=True)
        self.source = "sockets"
        print("Packet capture ended. Using sampled connections.", flush=True)
        # Capture dropped mid-run: update any running job so its live view stops claiming full packet
        # capture, and record when coverage changed.
        detail = self.describe_source()
        for job in self._active():
            job.activity.source = self.source
            job.activity.source_detail = detail
            job.feed.add("note", "Packet capture stopped — monitoring fell back to sampled "
                                 "connections; coverage may be incomplete.")

    def _active(self):
        jobs = self.runs()
        running = [job for job in jobs if job.state == "running"]
        # Packets can arrive just after a run ends.
        late = [job for job in jobs
                if job.ended and time.time() - job.ended < LATE_PACKET_SECONDS]
        return running or late

    def _deliver(self, way, ip, port, protocol, size):
        jobs = self._active()
        shared = len(jobs) > 1
        for job in jobs:
            if shared:
                job.activity.shared = True
            # With more than one run active, a container packet cannot be attributed to a single run,
            # so each run is only marked as shared: the packet is not counted and never stops a run.
            self._record(job, way, ip, port, protocol, size, enforce=not shared)

    def label(self, job):
        """Tell a run where its live view's facts come from. Called when a run starts."""
        job.activity.source = self.source
        job.activity.source_detail = self.describe_source()
        job.activity.notes.update(self.notes)
        job.activity.infra.update(self.infra)

    def _record(self, job, way, ip, port, protocol, size, enforce=True):
        if not enforce:
            # Unattributable packet (overlapping runs): do not record it against this run, so it
            # cannot consume the first-breach marker and leave a later attributable packet unable to stop.
            return
        if job.activity.packet(way, ip, port, protocol, size) and job.stop_out_of_scope:
            self.stop(job, "it contacted %s, which is outside the scope" % ip)

    def _sample_forever(self):
        while True:
            time.sleep(SAMPLE_SECONDS)
            for job in self.runs():
                if job.state == "running":
                    try:
                        self.sample(job)
                    except Exception as error:
                        print("Watching a run failed: %s" % error, flush=True)

    def sample(self, job, final=False):
        with job.watch_lock:
            for run in list(job.runs):
                self._read_output(job, run, final)
                if run.process is not None and run.process.poll() is None:
                    self._look_at_processes(job, run)

    def _read_output(self, job, run, final):
        offsets = job.read.get(id(run))
        if offsets is None:
            offsets = job.read[id(run)] = {"stdout_data": 0, "stderr_data": 0}
            job.feed.add("command", "$ %s" % run.command)
        for name in offsets:
            chunk = getattr(run, name)[offsets[name]:]
            if not final:  # keep a half-written line for the next look
                chunk = chunk[:max(chunk.rfind("\n"), chunk.rfind("\r")) + 1]
            offsets[name] += len(chunk)
            for line in re.split(r"[\r\n]+", chunk):
                text = finding(line)
                if text and text not in job.found:
                    job.found.add(text)
                    job.feed.add("found", text)

    def _look_at_processes(self, job, run):
        try:
            shell = psutil.Process(run.process.pid)
            family = [shell] + shell.children(recursive=True)
        except psutil.Error:
            return
        for member in family:
            try:
                if member.pid not in job.pids:
                    job.pids.add(member.pid)
                    command = " ".join(member.cmdline())
                    if member.pid != shell.pid and command and not run.command.endswith(command):
                        job.feed.add("process", "Process started: %s" % command[:200])
                if self.source == "sockets":
                    self._look_at_sockets(job, member)
            except psutil.Error:
                continue

    def _look_at_sockets(self, job, member):
        listing = getattr(member, "net_connections", None) or member.connections
        for conn in listing(kind="inet"):
            if not conn.raddr:
                continue
            ip, port = conn.raddr.ip, conn.raddr.port
            if port == self.api_port and ipaddress.ip_address(ip).is_loopback:
                continue
            protocol = "tcp" if conn.type == socket.SOCK_STREAM else "udp"
            key = (ip, port, protocol)
            if key not in job.sockets:
                job.sockets[key] = False
                self._record(job, "out", ip, port, protocol, 0)
            if conn.status == psutil.CONN_ESTABLISHED and not job.sockets[key]:
                job.sockets[key] = True
                self._record(job, "in", ip, port, protocol, 0)

    def finish(self, job):
        """Read what is left before the run is reported as over."""
        self.sample(job, final=True)
        if self.source == "packets":
            time.sleep(0.5)

    def describe_source(self):
        if self.source == "packets":
            return "Packet capture inside the Kali container: every address its traffic reached."
        return ("Sampled connections of the run's processes. Short connections and raw-packet scans "
                "can be missed. Start HexStrike with --docker for full capture.")
