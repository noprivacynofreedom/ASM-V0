import { invoke } from '@tauri-apps/api/core';

// Demo-only placeholder binaries from `rust-tools/` (a separate dev folder, not bundled in the
// installer). Each one prints a line or two and exits; the Rust `rust_tool_run` command only
// ever runs one of these fixed names, built with `cd rust-tools && cargo build --release`.
export const RUST_TOOL_NAMES = [
  'rust-scan',
  'rust-msf',
  'rust-nuclei',
  'rust-exploit',
  'rust-c2',
  'rust-ghost',
  'rust-stealth',
  'rust-shell',
] as const;

export type RustToolName = (typeof RUST_TOOL_NAMES)[number];

export const runRustTool = (tool: RustToolName, args: string[] = []) =>
  invoke<string>('rust_tool_run', { tool, args });
