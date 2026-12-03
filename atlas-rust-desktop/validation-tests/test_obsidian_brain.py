"""Tests for Unified Obsidian Vault + SQLite FTS5 Brain (`brain_indexer.py` & `brain_mcp.py`)."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ATLAS_DIR = Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
if str(ATLAS_DIR) not in sys.path:
    sys.path.insert(0, str(ATLAS_DIR))

import brain_indexer  # noqa: E402
import brain_mcp  # noqa: E402
import cloud_llm  # noqa: E402
import failover_router  # noqa: E402
import mcp_chat  # noqa: E402


def _make_mini_epub(title: str, chapters: list[tuple[str, str]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        items_xml = []
        spine_xml = []
        for idx, (ch_title, ch_body) in enumerate(chapters, 1):
            fname = f"ch{idx}.xhtml"
            items_xml.append(f'<item id="c{idx}" href="{fname}" media-type="application/xhtml+xml"/>')
            spine_xml.append(f'<itemref idref="c{idx}"/>')
            z.writestr(
                f"OEBPS/{fname}",
                f'<html xmlns="http://www.w3.org/1999/xhtml"><body><h1>{ch_title}</h1><p>{ch_body}</p></body></html>',
            )
        z.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            f"<metadata><title>{title}</title></metadata>"
            f"<manifest>{''.join(items_xml)}</manifest>"
            f"<spine>{''.join(spine_xml)}</spine></package>",
        )
    return buf.getvalue()



FAKE_KEY = "sk" + "-" + "1234567890abcdefghijklmnop"  # split so it is not a key-shaped literal

class ObsidianBrainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="atlas-brain-test-")
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.data = self.root / "data"
        self.repo.mkdir(parents=True)
        self.data.mkdir(parents=True)
        subprocess.run(["git", "-c", "safe.directory=*", "init"], cwd=str(self.repo), capture_output=True, check=True)
        (self.repo / "REPO_MAP.md").write_text("# Repo Map\n- Canonical path: `atlas-rust-desktop/src-tauri/resources/atlas/`\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_mcp_tool_tiers_all_registered(self):
        for tool in brain_mcp.TOOLS:
            name = tool["name"]
            self.assertIn(name, mcp_chat.TOOL_TIERS, f"{name} missing from mcp_chat.TOOL_TIERS")
            self.assertIn(mcp_chat.TOOL_TIERS[name], ("read", "write"))

    def test_hybrid_vault_and_epub_book_fts5_isolation(self):
        # Write an architecture note to repo vault
        note_res = brain_indexer.write_vault_note(
            title="Event Sourcing Strategy",
            content="Use append-only WAL logs with [[Zero-Copy]] projections and #cqrs.",
            folder="01-Architecture",
            target="repo",
            tags=["architecture", "events"],
            data_dir=self.data,
            repo_root=self.repo,
        )
        self.assertTrue(note_res["ok"])
        self.assertEqual(note_res["vault"], "repo")

        # Drop a synthetic EPUB book into data_vault/_raw_books
        paths = brain_indexer.resolve_paths(data_dir=self.data, repo_root=self.repo)
        raw_books = paths["data_vault"] / "03-Books" / "_raw_books"
        raw_books.mkdir(parents=True, exist_ok=True)
        epub_bytes = _make_mini_epub(
            "Designing Kleppmann Systems",
            [
                ("Chapter 1: Reliable Replication", "Leaderless quorum replication prevents split-brain anomalies using version vectors."),
                ("Chapter 2: B-Trees and LSM", "Log-structured merge trees optimize write throughput via compaction."),
            ],
        )
        (raw_books / "kleppmann.epub").write_bytes(epub_bytes)

        sync_res = brain_indexer.sync_index(data_dir=self.data, repo_root=self.repo)
        self.assertTrue(sync_res["ok"])
        self.assertGreaterEqual(sync_res["indexed"], 1)
        self.assertGreaterEqual(sync_res["total_sources"], 3)

        # Second incremental sync skips unchanged files
        sync_res2 = brain_indexer.sync_index(data_dir=self.data, repo_root=self.repo)
        self.assertEqual(sync_res2["indexed"], 0)
        self.assertGreaterEqual(sync_res2["unchanged"], 3)

        # Scope='books' finds the EPUB chapter and excludes architecture notes
        book_hits = brain_indexer.search_knowledge(
            "quorum replication version vectors", scope="books", data_dir=self.data, repo_root=self.repo, auto_sync=False
        )
        self.assertEqual(book_hits["count"], 1)
        self.assertIn("Kleppmann", book_hits["results"][0]["title"])
        self.assertIn("Ch.1", book_hits["results"][0]["section"])

        # Scope='notes' finds the Obsidian note and excludes book chapters
        note_hits = brain_indexer.search_knowledge(
            "Zero-Copy cqrs projections", scope="notes", data_dir=self.data, repo_root=self.repo, auto_sync=False
        )
        self.assertGreaterEqual(note_hits["count"], 1)
        self.assertEqual(note_hits["results"][0]["title"], "Event Sourcing Strategy")

        # repo_state stays <2 KB and NEVER contains book text
        state = brain_indexer.repo_state(data_dir=self.data, repo_root=self.repo)
        self.assertLessEqual(state["bytes"], 2048)
        self.assertNotIn("Kleppmann", state["markdown"])

    def test_task_locks_conflict_and_devlog_rotation(self):
        c1 = brain_indexer.claim_task(
            "audit-llm", "agent-a", files=["server.py", "llm.py"], summary="Refactoring fallback", data_dir=self.data, repo_root=self.repo
        )
        self.assertTrue(c1["ok"])
        self.assertFalse(c1["conflict"])

        # Conflicting agent on overlapping file is blocked
        c2 = brain_indexer.claim_task(
            "other-task", "agent-b", files=["llm.py"], summary="Touching llm.py", data_dir=self.data, repo_root=self.repo
        )
        self.assertFalse(c2["ok"])
        self.assertTrue(c2["conflict"])
        self.assertEqual(c2["conflicts"][0]["agent"], "agent-a")

        # Release with devlog summary + verify 15-entry rolling archive
        rel = brain_indexer.release_task(
            "audit-llm",
            devlog_summary="Completed multi-provider fallback with secret key " + FAKE_KEY,
            verification="PASS (unittest)",
            next_step="Check UI",
            data_dir=self.data,
            repo_root=self.repo,
        )
        self.assertTrue(rel["ok"])
        self.assertTrue(rel["released"])
        devlog_txt = (self.repo / "DEVLOG.md").read_text(encoding="utf-8")
        self.assertNotIn(FAKE_KEY, devlog_txt)
        self.assertIn("[REDACTED]", devlog_txt)

        for idx in range(18):
            brain_indexer.prepend_devlog(
                agent=f"bot-{idx}", summary=f"Turn {idx} work", data_dir=self.data, repo_root=self.repo
            )
        final_devlog = (self.repo / "DEVLOG.md").read_text(encoding="utf-8")
        archive_devlog = (self.repo / "DEVLOG_ARCHIVE.md").read_text(encoding="utf-8")
        self.assertEqual(len([ln for ln in final_devlog.splitlines() if ln.startswith("## ")]), 15)
        self.assertIn("Turn 0 work", archive_devlog)

    def test_dead_code_reference_gate_detects_dynamic_bindings(self):
        src_dir = self.repo / "src"
        src_dir.mkdir()
        (src_dir / "commands.py").write_text("def orphan_helper():\n    return 42\n\ndef wired_action():\n    return 1\n", encoding="utf-8")
        (src_dir / "index.html").write_text('<button onclick="wired_action()">Run</button>\n', encoding="utf-8")

        r_orphan = brain_indexer.check_references("orphan_helper", repo_root=self.repo)
        self.assertTrue(r_orphan["safe_to_quarantine"])
        self.assertEqual(r_orphan["live_reference_count"], 0)
        self.assertEqual(r_orphan["definition_count"], 1)

        r_wired = brain_indexer.check_references("wired_action", repo_root=self.repo)
        self.assertFalse(r_wired["safe_to_quarantine"])
        self.assertGreaterEqual(r_wired["live_reference_count"], 1)
        self.assertIn("dom_inline_or_selector_binding", r_wired["dynamic_binding_risks"])

    def test_passive_idea_and_pivot_capture_and_mcp_rpc(self):
        r1 = brain_indexer.passive_capture_message(
            "Let's add a dark-mode graph view for book chapters later", data_dir=self.data, repo_root=self.repo
        )
        self.assertIsNotNone(r1)
        self.assertEqual(r1["tag"], "IDEA")

        r2 = brain_indexer.passive_capture_message(
            "Actually scrap that, don't do the graph view anymore", data_dir=self.data, repo_root=self.repo
        )
        self.assertIsNotNone(r2)
        self.assertEqual(r2["tag"], "DROPPED")

        stream_txt = (self.repo / "IDEA_STREAM.md").read_text(encoding="utf-8")
        self.assertIn("[IDEA]", stream_txt)
        self.assertIn("[DROPPED]", stream_txt)

        # Test JSON-RPC roundtrip through brain_mcp
        with mock.patch.dict(os.environ, {"ATLAS_DATA_DIR": str(self.data), "ATLAS_BRAIN_REPO": str(self.repo)}):
            init_resp = brain_mcp.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "atlas-brain")
            call_resp = brain_mcp.handle_rpc({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "brain_repo_state", "arguments": {"refresh": True}},
            })
            self.assertFalse(call_resp["result"]["isError"])
            self.assertIn("00 LIVE STATE", call_resp["result"]["content"][0]["text"])

    def test_four_tier_circuit_breaker_local_failover_and_vram_clamp(self):
        failover_router.reset_state()
        huge_messages = [
            {"role": "system", "content": "System rules."},
            {"role": "user", "content": "A" * 25_000},
            {"role": "assistant", "content": "B" * 25_000},
            {"role": "user", "content": "Fix the bug in server.py"},
        ]
        clamped = failover_router.clamp_for_local_vram(
            {"model": "cloud:openai", "max_tokens": 16000, "messages": huge_messages},
            target_model="coder",
            max_input_chars=12_000,
            max_tokens=2048,
        )
        self.assertEqual(clamped["model"], "coder")
        self.assertEqual(clamped["max_tokens"], 2048)
        total_chars = sum(len(m["content"]) for m in clamped["messages"])
        self.assertLessEqual(total_chars, 13_000)
        self.assertEqual(clamped["messages"][-1]["content"], "Fix the bug in server.py")

        # Simulate HTTP 402 Out-of-Credits on cloud -> automatic failover to warm local VRAM model ('mentor')
        fake_local_reply = {
            "id": "local-1",
            "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Answered locally at $0/hr"}, "finish_reason": "stop"}],
        }
        with mock.patch.object(cloud_llm, "chat_completion", side_effect=cloud_llm.CloudError("HTTP 402: Insufficient balance", 402)), \
             mock.patch.object(cloud_llm, "live_providers", return_value=[]), \
             mock.patch.object(failover_router, "probe_local_tiers", return_value={"reachable": True, "running": ["mentor"], "configured": ["coder", "mentor", "assist"]}), \
             mock.patch.object(failover_router, "_call_local_completion", return_value=fake_local_reply) as local_call:
            comp, machine = failover_router.complete_with_failover(
                {"model": "cloud:openai", "messages": [{"role": "user", "content": "Hi"}]},
                "127.0.0.1",
                8080,
            )
            self.assertEqual(machine, "Local Failover (mentor)")
            self.assertEqual(comp["choices"][0]["message"]["content"], "Answered locally at $0/hr")
            self.assertEqual(local_call.call_args[0][2]["model"], "mentor")


if __name__ == "__main__":
    unittest.main()
