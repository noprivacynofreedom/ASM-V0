import React from 'react';
import { ToolingLabView } from '../components/ToolingLabView';
import {
  CidrTool,
  HashToolkit,
  PassiveRecon,
  PayloadLibrary,
  RecipeBench,
  RevShellBuilder,
  UrlAnalyzer,
} from '../components/OpTools';
import { RustToolPanel } from '../components/RustToolPanel';

// Interactive, in-browser tools that render their own live UI (no MCP backend call).
// To ADD an interactive tool: write a component, then append one entry here. Nothing
// else to wire — DashboardView renders every entry automatically.
export interface ClientTool {
  id: string;
  name: string;
  category: string;
  description: string;
  render: () => React.ReactNode;
}

export const CLIENT_TOOLS: ClientTool[] = [
  {
    id: 'binary-exploitation-toolkit',
    name: 'Binary Exploitation Toolkit',
    category: 'Interactive',
    description:
      'De Bruijn cyclic pattern & crash-offset finder, p32/p64 address packer, multi-format encoder (hex/Base64/ROT-13), and SHA-256 flag digest with System V printf stack indexer.',
    render: () => <ToolingLabView />,
  },
  {
    id: 'recipe-transformer',
    name: 'Recipe Transformer',
    category: 'Interactive',
    description:
      'Chain Base64/32, hex, URL, binary, ROT-13, reverse and XOR as an ordered recipe — each step feeds the next, with live output and a clear error on any failing stage.',
    render: () => <RecipeBench />,
  },
  {
    id: 'hash-toolkit',
    name: 'Hash Toolkit',
    category: 'Interactive',
    description:
      'Identify a hash by its shape (MD5/NTLM, SHA family, bcrypt, crypt variants) and compute MD5, CRC-32 and the SHA-1/256/512 digests of any text.',
    render: () => <HashToolkit />,
  },
  {
    id: 'passive-osint-recon',
    name: 'Passive OSINT Recon',
    category: 'Interactive',
    description:
      'Build passive reconnaissance links for a domain — certificate logs, web archives, search dorks, DNS history, Shodan/Censys — that query third parties only and never touch the target. Includes OPSEC notes.',
    render: () => <PassiveRecon />,
  },
  {
    id: 'url-param-analyzer',
    name: 'URL & Parameter Analyzer',
    category: 'Interactive',
    description:
      'Break a URL into parts, decode every query parameter, and flag likely injection points (SSRF/open-redirect, LFI/traversal, SQLi, command injection) per parameter.',
    render: () => <UrlAnalyzer />,
  },
  {
    id: 'cidr-scope-builder',
    name: 'CIDR & Scope Builder',
    category: 'Interactive',
    description:
      'Subnet math — network, broadcast, host range, netmask and count — plus a capped, copy-ready address list to paste straight into a scan scope.',
    render: () => <CidrTool />,
  },
  {
    id: 'reverse-shell-builder',
    name: 'Reverse Shell & msfvenom Builder',
    category: 'Interactive',
    description:
      'Generate a reverse-shell callback (bash, python3, nc, php, powershell, perl) and the matching msfvenom command from an LHOST/LPORT. Builds the string only — nothing runs here.',
    render: () => <RevShellBuilder />,
  },
  {
    id: 'payload-library',
    name: 'Payload Polyglot Library',
    category: 'Interactive',
    description:
      'Curated detector payloads for authorized testing — XSS, SQLi, LFI/traversal, SSTI and command injection — each one copy-ready for a parameter probe.',
    render: () => <PayloadLibrary />,
  },
  // Compiled demo placeholders from rust-tools/ (a dev folder, not bundled in the installer).
  // Each one is inert: it prints a line or two and exits. Build them first:
  //   cd rust-tools && cargo build --release
  {
    id: 'rust-scan',
    name: 'Rust Port Assessment (demo)',
    category: 'Rust Tools',
    description: 'Placeholder: prints a simulated port-scan line for a host and thread count. Scans nothing.',
    render: () => (
      <RustToolPanel
        tool="rust-scan"
        fields={[
          { flag: '--host', label: 'Host', placeholder: '203.0.113.5' },
          { flag: '--threads', label: 'Threads', placeholder: '10' },
        ]}
      />
    ),
  },
  {
    id: 'rust-msf',
    name: 'Rust Module Orchestration (demo)',
    category: 'Rust Tools',
    description: 'Placeholder: prints one fixed demo module as JSON. Loads and runs nothing.',
    render: () => <RustToolPanel tool="rust-msf" />,
  },
  {
    id: 'rust-nuclei',
    name: 'Rust Vulnerability Template (demo)',
    category: 'Rust Tools',
    description: 'Placeholder: prints one fixed demo template. Fetches and scans nothing.',
    render: () => <RustToolPanel tool="rust-nuclei" />,
  },
  {
    id: 'rust-exploit',
    name: 'Rust Exploit Assessment (demo)',
    category: 'Rust Tools',
    description: 'Placeholder: prints a byte count for a made-up buffer against an IP and port. Sends nothing.',
    render: () => (
      <RustToolPanel
        tool="rust-exploit"
        fields={[
          { flag: '--ip', label: 'IP', placeholder: '203.0.113.5' },
          { flag: '--port', label: 'Port', placeholder: '443' },
        ]}
      />
    ),
  },
  {
    id: 'rust-c2',
    name: 'Rust Beacon Demo',
    category: 'Rust Tools',
    description: 'Placeholder: prints one fake beacon id, then a heartbeat line once a second until stopped after 3s. Opens no connection.',
    render: () => <RustToolPanel tool="rust-c2" />,
  },
  {
    id: 'rust-ghost',
    name: 'Rust File Hash Demo',
    category: 'Rust Tools',
    description: 'Placeholder: writes one temp file, SHA-256 hashes it, deletes it. The only one that touches disk, and only a throwaway temp file.',
    render: () => <RustToolPanel tool="rust-ghost" />,
  },
  {
    id: 'rust-stealth',
    name: 'Rust Packet Encode Demo',
    category: 'Rust Tools',
    description: 'Placeholder: Base64-encodes one fixed demo string and prints it. Sends no packets.',
    render: () => <RustToolPanel tool="rust-stealth" />,
  },
  {
    id: 'rust-shell',
    name: 'Rust Command Echo Demo',
    category: 'Rust Tools',
    description: 'Placeholder: prints the text you give it back, labelled as a demo result. Runs no command.',
    render: () => (
      <RustToolPanel
        tool="rust-shell"
        fields={[{ flag: '--cmd', label: 'Text to echo back', placeholder: 'whoami' }]}
      />
    ),
  },
];
