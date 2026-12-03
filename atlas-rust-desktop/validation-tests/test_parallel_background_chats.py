"""End-to-end tests for Phase 4 detachable non-cancelling background chats and parallel
Local + Cloud lane execution (chat_jobs.py).

Verifies:
  (a) Disconnecting a client mid-stream does NOT kill the backend job.
  (b) Re-attaching via subscribe(after=seq) replays missed events in exact order with no duplicates.
  (c) Explicit stop(request_id) stops ONLY the targeted job; sibling jobs keep running.
  (d) Running 3 models at once (1 local GPU + 2 cloud) executes concurrently without clobbering
      state, while a 2nd local request queues cleanly behind the local GPU slot (no VRAM thrash)
      and cloud requests run unblocked in parallel.
"""
import sys
import threading
import time
import unittest

from test_browser_wiring import ATLAS

sys.path.insert(0, str(ATLAS))
import chat_jobs  # noqa: E402


class ParallelBackgroundChatTests(unittest.TestCase):
    def test_disconnect_does_not_kill_job_and_reattach_replays_cleanly(self):
        reg = chat_jobs.ChatJobRegistry(local_max_concurrent=1, cloud_max_concurrent=4)
        gate = threading.Event()

        def worker(job: chat_jobs.ChatJob):
            job.emit("step", {"title": "Reading repo", "status": "running"})
            job.emit("token", {"text": "Hello "})
            gate.wait(timeout=3.0)
            job.emit("token", {"text": "world!"})
            job.emit("step", {"title": "Reading repo", "status": "done"})
            job.emit("final", {"text": "Hello world!"})

        job = reg.start_job(worker, conversation_id="conv-A", model="cloud:gemini-2.5-pro", request_id="req-A")

        # Client 1 connects, reads first 3 events (queued, running, step) + first token, then disconnects!
        sub1 = job.subscribe(after=0, heartbeat_seconds=1.0)
        seen_first = []
        for ev in sub1:
            seen_first.append(ev)
            if ev["type"] == "token":
                break
        sub1.close()  # simulates browser tab switch / socket disconnect

        last_seq = seen_first[-1]["seq"]
        # Let worker finish in background while NOBODY is attached
        gate.set()
        deadline = time.time() + 3.0
        while not job.is_terminal() and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(job.summary()["status"], "done")
        self.assertEqual(job.summary()["partial_text"], "Hello world!")

        # Client 2 re-attaches with after=last_seq -> replays ONLY missed events in exact order
        replayed = list(job.subscribe(after=last_seq, heartbeat_seconds=1.0))
        self.assertTrue(all(ev["seq"] > last_seq for ev in replayed))
        types = [ev["type"] for ev in replayed]
        self.assertIn("token", types)
        self.assertIn("final", types)
        self.assertEqual(types[-1], "done")
        self.assertEqual(reg.latest_for_conversation("conv-A").request_id, "req-A")

    def test_explicit_stop_only_cancels_targeted_request(self):
        reg = chat_jobs.ChatJobRegistry(local_max_concurrent=1, cloud_max_concurrent=4)
        started_both = threading.Barrier(2, timeout=3.0)

        def long_worker(job: chat_jobs.ChatJob):
            started_both.wait()
            for i in range(40):
                if job.cancel.is_set():
                    return
                job.emit("token", {"text": f"{i} "})
                time.sleep(0.02)
            job.emit("final", {"text": "completed"})

        j1 = reg.start_job(long_worker, conversation_id="conv-1", model="cloud:claude", request_id="req-stop-me")
        j2 = reg.start_job(long_worker, conversation_id="conv-2", model="cloud:gemini", request_id="req-keep-going")

        time.sleep(0.1)
        self.assertTrue(reg.stop("req-stop-me"))

        deadline = time.time() + 4.0
        while (not j1.is_terminal() or not j2.is_terminal()) and time.time() < deadline:
            time.sleep(0.02)

        self.assertEqual(j1.summary()["status"], "stopped")
        self.assertEqual(j2.summary()["status"], "done")
        self.assertEqual(j2.summary()["partial_text"], "completed")

    def test_three_models_parallel_local_plus_two_cloud_and_local_slot_serialization(self):
        """1 Local GPU + 2 Cloud models run truly in parallel (3 at once); a 2nd Local model
        queues cleanly behind the 1st Local GPU slot so VRAM never thrashes."""
        reg = chat_jobs.ChatJobRegistry(local_max_concurrent=1, cloud_max_concurrent=4)
        local_active = 0
        local_peak = 0
        cloud_active = 0
        cloud_peak = 0
        lock = threading.Lock()
        all_three_running = threading.Barrier(3, timeout=3.0)

        def local_worker(job: chat_jobs.ChatJob):
            nonlocal local_active, local_peak
            with lock:
                local_active += 1
                local_peak = max(local_peak, local_active)
            try:
                if job.request_id == "loc-1":
                    all_three_running.wait()  # proves loc-1 + cloud-1 + cloud-2 overlap!
                time.sleep(0.08)
                job.emit("final", {"text": f"local:{job.request_id}"})
            finally:
                with lock:
                    local_active -= 1

        def cloud_worker(job: chat_jobs.ChatJob):
            nonlocal cloud_active, cloud_peak
            with lock:
                cloud_active += 1
                cloud_peak = max(cloud_peak, cloud_active)
            try:
                all_three_running.wait()  # proves cloud-1 + cloud-2 overlap with loc-1!
                time.sleep(0.08)
                job.emit("final", {"text": f"cloud:{job.request_id}"})
            finally:
                with lock:
                    cloud_active -= 1

        j_loc1 = reg.start_job(local_worker, conversation_id="c-loc-1", model="qwen3-coder-local", request_id="loc-1")
        j_loc2 = reg.start_job(local_worker, conversation_id="c-loc-2", model="qwen3-mentor-local", request_id="loc-2")
        j_cld1 = reg.start_job(cloud_worker, conversation_id="c-cld-1", model="cloud:gemini-2.5-pro", request_id="cld-1")
        j_cld2 = reg.start_job(cloud_worker, conversation_id="c-cld-2", model="cloud:runpod-l40s", request_id="cld-2")

        deadline = time.time() + 5.0
        for j in (j_loc1, j_loc2, j_cld1, j_cld2):
            while not j.is_terminal() and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(j.summary()["status"], "done")

        # Local GPU never exceeded 1 concurrent model (no VRAM thrashing), while 2 Cloud + 1 Local overlapped!
        self.assertEqual(local_peak, 1)
        self.assertEqual(cloud_peak, 2)
        self.assertEqual(j_loc1.summary()["partial_text"], "local:loc-1")
        self.assertEqual(j_loc2.summary()["partial_text"], "local:loc-2")
        self.assertEqual(j_cld1.summary()["partial_text"], "cloud:cld-1")
        self.assertEqual(j_cld2.summary()["partial_text"], "cloud:cld-2")

    def test_sse_formatting_and_list_active(self):
        reg = chat_jobs.ChatJobRegistry()
        gate = threading.Event()

        def worker(job: chat_jobs.ChatJob):
            job.emit("step", {"title": "Calling tool"})
            gate.wait(timeout=3.0)
            job.emit("final", {"text": "done"})

        job = reg.start_job(worker, conversation_id="conv-sse", model="cloud:gemini", request_id="req-sse")
        time.sleep(0.05)
        active = reg.list_active()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["conversation_id"], "conv-sse")
        self.assertEqual(active[0]["backend"], "cloud")

        gate.set()
        events = list(job.subscribe(after=0))
        frame = chat_jobs.format_sse(events[0]).decode("utf-8")
        self.assertIn("id: 1\n", frame)
        self.assertIn("event: status\n", frame)
        self.assertTrue(frame.endswith("\n\n"))


if __name__ == "__main__":
    unittest.main()
