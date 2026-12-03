# syntax=docker/dockerfile:1
# HexStrike server plus the programs its tools run, for the Atlas CTF dashboard.
# Build and start it with:  python atlas-rust-desktop/tools/hexstrike_serve.py --docker
#
# Nothing from Windows is mounted. Sources: Kali apt, PyPI, Go modules, crates.io, RubyGems.
#
# Left out on purpose:
#   falco                  needs the host kernel
#   docker-bench-security  needs the host's Docker socket (that is control of the host)
#   clair                  needs its own server and database
#   stegsolve              desktop GUI with no official package
#   vol.py (Volatility 2)  needs Python 2; Volatility 3 is installed as `vol` and `volatility3`
FROM kalilinux/kali-rolling

ENV DEBIAN_FRONTEND=noninteractive \
    PIPX_HOME=/opt/pipx PIPX_BIN_DIR=/usr/local/bin \
    GOBIN=/usr/local/bin GOPATH=/opt/go \
    CARGO_HOME=/opt/cargo

RUN apt-get update && apt-get install -y --no-install-recommends \
    nmap masscan rustscan autorecon amass subfinder fierce dnsenum arp-scan nbtscan responder \
    netexec enum4linux enum4linux-ng smbmap smbclient samba-common-bin \
    gobuster dirb dirsearch ffuf feroxbuster nikto sqlmap wpscan wafw00f whatweb nuclei \
    httpx-toolkit katana hakrawler getallurls arjun paramspider dalfox dotdotpwn xsser wfuzz \
    zaproxy burpsuite wireshark tshark tcpdump \
    hydra john hashcat hashcat-utils medusa patator hash-identifier ophcrack \
    gdb radare2 ghidra binwalk checksec binutils ropper python3-ropgadget python3-pwntools \
    foremost steghide stegseek libimage-exiftool-perl xxd file testdisk scalpel bulk-extractor \
    autopsy sleuthkit trivy pacu metasploit-framework exploitdb \
    theharvester sherlock recon-ng maltego spiderfoot qsreplace uro \
    curlie curl wget httpie jq netcat-traditional socat whois bind9-dnsutils iputils-ping \
    ruby-full golang-go pipx python3-venv python3-dev build-essential git cargo libssl-dev \
    pkg-config chromium chromium-driver wordlists seclists ca-certificates \
  && apt-get clean && rm -rf /var/lib/apt/lists/*

# Optional tools. One that fails to install is recorded, not hidden, and the build goes on.
RUN printf '#!/bin/sh\nname="$1"; shift\n"$@" || echo "$name" >> /opt/atlas-install-failed.txt\n' \
      > /usr/local/bin/try && chmod +x /usr/local/bin/try && touch /opt/atlas-install-failed.txt

RUN try waybackurls go install github.com/tomnomnom/waybackurls@latest
RUN try anew        go install github.com/tomnomnom/anew@latest
RUN try unfurl      go install github.com/tomnomnom/unfurl@latest
RUN try jaeles      go install github.com/jaeles-project/jaeles@latest
RUN try kube-bench  go install github.com/aquasecurity/kube-bench@latest
RUN try terrascan   go install github.com/tenable/terrascan/cmd/terrascan@latest
RUN try x8          cargo install --locked --root /usr/local x8
RUN try pwninit     cargo install --locked --root /usr/local pwninit
RUN try one_gadget  gem install --no-document one_gadget
RUN try zsteg       gem install --no-document zsteg
RUN try volatility3 pipx install volatility3
RUN try prowler     pipx install prowler
RUN try scoutsuite  pipx install scoutsuite
RUN try checkov     pipx install checkov
RUN try kube-hunter pipx install kube-hunter
RUN try shodan      pipx install shodan
RUN try censys      pipx install censys
RUN try social-analyzer pipx install social-analyzer

# Names the HexStrike server uses that differ from the Kali package names.
RUN ln -sf "$(command -v httpx-toolkit)" /usr/local/bin/httpx; \
    ln -sf /usr/share/ghidra/support/analyzeHeadless /usr/local/bin/analyzeHeadless; \
    command -v vol >/dev/null && ln -sf "$(command -v vol)" /usr/local/bin/volatility3; \
    command -v getallurls >/dev/null && ln -sf "$(command -v getallurls)" /usr/local/bin/gau; \
    [ -f /usr/share/wordlists/rockyou.txt.gz ] && gunzip -k /usr/share/wordlists/rockyou.txt.gz; \
    true
RUN try nuclei-templates nuclei -update-templates -silent

# The server's own Python packages.
RUN python3 -m venv /opt/hexstrike-venv && /opt/hexstrike-venv/bin/pip install --no-cache-dir \
    "flask>=2.3,<4" "requests>=2.31,<3" "psutil>=5.9" "fastmcp>=0.2,<1" "mcp>=1.2" \
    "beautifulsoup4>=4.12,<5" "selenium>=4.15,<5" "webdriver-manager>=4,<5" "aiohttp>=3.8,<4" \
    mitmproxy
RUN try angr /opt/hexstrike-venv/bin/pip install --no-cache-dir angr

# Code last, so that a code change rebuilds in seconds. `hexstrike` is the HexStrike checkout.
COPY --from=hexstrike hexstrike_server.py hexstrike_mcp.py /opt/hexstrike/
COPY . /opt/atlas/
ENV ATLAS_HEXSTRIKE_CONTAINER=1 PATH=/opt/hexstrike-venv/bin:$PATH PYTHONUTF8=1
EXPOSE 8888
CMD ["python3", "-B", "/opt/atlas/hexstrike_serve.py", "--dir", "/opt/hexstrike", "--host", "0.0.0.0"]
