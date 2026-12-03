"""model_fit.py: choose -ngl / --n-cpu-moe / -c from llama.cpp's own memory estimate, check a measured run,
save the fit in model-map.json, and model_discovery writes it into the generated llama-swap config.
No GPU and no llama.cpp are needed: the estimate, the device list and the measured run are faked."""
import contextlib
import io
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"))
import model_discovery as md  # noqa: E402
import model_fit as mf  # noqa: E402

CARD = [{"id": "Vulkan0", "name": "Test GPU", "total_mib": 16000, "free_mib": 15000}]


def write_gguf(path, values):
    def text(s):
        raw = s.encode("utf-8")
        return struct.pack("<Q", len(raw)) + raw

    body = b""
    for key, value in values.items():
        body += text(key)
        if isinstance(value, bool):
            body += struct.pack("<I?", 7, value)
        elif isinstance(value, int):
            body += struct.pack("<II", 4, value)
        elif isinstance(value, str):
            body += struct.pack("<I", 8) + text(value)
        elif value and isinstance(value[0], str):
            body += struct.pack("<IIQ", 9, 8, len(value)) + b"".join(text(v) for v in value)
        else:
            body += struct.pack("<IIQ", 9, 5, len(value)) + b"".join(struct.pack("<i", v) for v in value)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 0, len(values)) + body)
    return path


def fake_est(n_layer=40, layer=300, experts=None, kv_per_k=10, compute=500, batch=2000):
    """A small memory model: `layer` MiB per block of which `experts` MiB (default 80%) can move to the CPU,
    KV grows with the context, and CPU experts cost `batch` MiB more compute (the -ub 2048 rule)."""
    calls = []
    experts = int(layer * 0.8) if experts is None else experts

    def est(ngl, moe, ctx):
        calls.append((ngl, moe, ctx))
        blocks = max(min(ngl, n_layer + 1) - 1, 0)
        first_gpu = n_layer - blocks
        on_cpu = max(min(moe, n_layer) - first_gpu, 0)
        gpu = blocks * layer - on_cpu * experts + (ctx // 1024) * kv_per_k * blocks // n_layer + (compute if blocks else 0)
        if moe and blocks:
            gpu += batch
        return {"gpu": {"Vulkan0": gpu} if blocks else {}, "host": (n_layer - blocks) * layer + on_cpu * experts, "skipped": []}

    est.calls = calls
    return est


def budget(reserve=0):
    return CARD[0]["free_mib"] - mf.TARGET_FREE_MIB - mf.EST_MARGIN_MIB - reserve


class GgufHeaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_numbers_and_skips_arrays(self):
        f = write_gguf(self.root / "m.gguf", {
            "general.architecture": "qwen35moe", "tokenizer.ggml.tokens": ["a", "bb", "ccc"],
            "tokenizer.ggml.token_type": [1, 2, 3], "qwen35moe.block_count": 41,
            "qwen35moe.context_length": 262144, "qwen35moe.expert_count": 256, "general.file_type": 15})
        meta = mf.gguf_meta(f)
        self.assertEqual(meta["qwen35moe.block_count"], 41)
        self.assertNotIn("tokenizer.ggml.tokens", meta)
        info = mf.model_info(f)
        self.assertEqual((info["arch"], info["n_layer"], info["n_ctx_train"], info["experts"]), ("qwen35moe", 41, 262144, 256))
        self.assertEqual(info["size_bytes"], f.stat().st_size)

    def test_dense_model_has_no_experts_and_bad_file_gives_zeros(self):
        dense = write_gguf(self.root / "d.gguf", {"general.architecture": "qwen3", "qwen3.block_count": 40, "qwen3.context_length": 40960})
        self.assertEqual(mf.model_info(dense)["experts"], 0)
        bad = self.root / "bad.gguf"
        bad.write_bytes(b"not a model")
        info = mf.model_info(bad)
        self.assertEqual((info["n_layer"], info["experts"]), (0, 0))


class ToolOutputTests(unittest.TestCase):
    def test_device_list(self):
        text = "Available devices:\n  Vulkan0: AMD Radeon RX 9070 XT (16304 MiB, 15427 MiB free)\n  Vulkan1: AMD Radeon(TM) Graphics (16126 MiB, 15320 MiB free)\n"
        devices = mf.parse_devices(text)
        self.assertEqual([d["id"] for d in devices], ["Vulkan0", "Vulkan1"])
        self.assertEqual((devices[0]["name"], devices[0]["total_mib"], devices[0]["free_mib"]), ("AMD Radeon RX 9070 XT", 16304, 15427))
        self.assertEqual(devices[1]["name"], "AMD Radeon(TM) Graphics")

    def test_estimate_adds_up_rows_and_drops_flags_the_tool_rejects(self):
        seen = []

        def run(argv, timeout=0):
            argv = [str(a) for a in argv]
            seen.append(argv)
            for bad in ("--jinja", "--spec-type"):
                if bad in argv:
                    return 1, "", f"error: invalid argument: {bad}\n"
            return 0, "Vulkan0 8808 402 2688 \nHost 11366 0 160 \n", "I llama_fit_params: printing estimated memory ...\n"

        extra = [("-fa", "on"), ("--jinja", None), ("--spec-type", "draft-mtp"), ("-ub", "2048"), ("--mmproj", "p.gguf")]
        e = mf.estimate("fit.exe", "m.gguf", 99, 24, 32768, extra, run=run)
        self.assertEqual(e["gpu"], {"Vulkan0": 8808 + 402 + 2688})
        self.assertEqual(e["host"], 11366 + 160)
        self.assertEqual(e["skipped"], ["--jinja", "--spec-type"])
        last = seen[-1]
        self.assertEqual(last[last.index("--n-cpu-moe") + 1], "24")
        self.assertEqual(last[last.index("-ub") + 1], "2048")
        for gone in ("--jinja", "--spec-type", "draft-mtp", "--mmproj", "p.gguf"):
            self.assertNotIn(gone, last)

    def test_estimate_is_none_when_the_tool_fails(self):
        self.assertIsNone(mf.estimate("fit.exe", "m.gguf", 99, 0, 4096, [], run=lambda argv, timeout=0: (1, "", "failed to load model")))


class PlanTests(unittest.TestCase):
    def test_small_model_goes_fully_on_the_gpu_at_the_wanted_context(self):
        chosen = mf.plan({"n_layer": 40, "experts": 0, "n_ctx_train": 40960}, CARD, fake_est(layer=200))
        self.assertEqual((chosen["ngl"], chosen["n_cpu_moe"], chosen["ctx"]), (99, 0, 32768))

    def test_moe_model_keeps_the_context_and_moves_the_fewest_experts(self):
        est = fake_est(layer=500)  # 20 GB of weights: cannot all be on a 16 GB card
        chosen = mf.plan({"n_layer": 40, "experts": 256, "n_ctx_train": 262144}, CARD, est)
        self.assertEqual((chosen["ngl"], chosen["ctx"]), (99, 32768))
        moe = chosen["n_cpu_moe"]
        self.assertGreater(moe, 0)
        self.assertLessEqual(est(99, moe, 32768)["gpu"]["Vulkan0"], budget())
        self.assertGreater(est(99, moe - 1, 32768)["gpu"]["Vulkan0"], budget())   # one layer fewer would not fit
        self.assertEqual(chosen["estimate"]["gpu_mib"], est(99, moe, 32768)["gpu"]["Vulkan0"])
        self.assertEqual(chosen["estimate"]["free_before_mib"], {"Vulkan0": 15000})

    def test_a_bigger_reserve_moves_more_experts(self):
        info = {"n_layer": 40, "experts": 256, "n_ctx_train": 262144}
        first = mf.plan(info, CARD, fake_est(layer=500))
        second = mf.plan(info, CARD, fake_est(layer=500), reserve=900)
        self.assertGreater(second["n_cpu_moe"], first["n_cpu_moe"])

    def test_dense_model_shrinks_the_context_before_it_gives_up_gpu_layers(self):
        est = fake_est(layer=290, kv_per_k=40)  # fits whole only with a smaller KV cache
        chosen = mf.plan({"n_layer": 40, "experts": 0, "n_ctx_train": 131072}, CARD, est)
        self.assertEqual(chosen["ngl"], 99)
        self.assertLess(chosen["ctx"], 32768)
        self.assertGreaterEqual(chosen["ctx"], mf.CTX_MIN)
        bigger = [c for c in mf.CTX_LADDER if c > chosen["ctx"]][-1]
        self.assertGreater(est(99, 0, bigger)["gpu"]["Vulkan0"], budget())

    def test_dense_model_too_big_for_the_card_gets_the_most_layers_that_fit(self):
        est = fake_est(layer=400)  # 16 GB of weights
        chosen = mf.plan({"n_layer": 40, "experts": 0, "n_ctx_train": 131072}, CARD, est)
        self.assertEqual(chosen["ctx"], mf.CTX_MIN)
        self.assertLess(chosen["ngl"], 41)
        self.assertLessEqual(est(chosen["ngl"], 0, mf.CTX_MIN)["gpu"]["Vulkan0"], budget())
        self.assertGreater(est(chosen["ngl"] + 1, 0, mf.CTX_MIN)["gpu"]["Vulkan0"], budget())

    def test_context_never_passes_what_the_model_was_trained_for(self):
        chosen = mf.plan({"n_layer": 40, "experts": 0, "n_ctx_train": 4096}, CARD, fake_est(layer=100))
        self.assertEqual(chosen["ctx"], 4096)

    def test_projector_memory_counts(self):
        info = {"n_layer": 40, "experts": 256, "n_ctx_train": 262144}
        plain = mf.plan(info, CARD, fake_est(layer=500))
        with_projector = mf.plan(info, CARD, fake_est(layer=500), extra_gpu_mib=800)
        self.assertGreater(with_projector["n_cpu_moe"], plain["n_cpu_moe"])

    def test_no_estimate_means_no_plan(self):
        self.assertIsNone(mf.plan({"n_layer": 40, "experts": 0, "n_ctx_train": 0}, CARD, lambda ngl, moe, ctx: None))

    def test_asks_llama_cpp_only_a_few_times(self):
        est = fake_est(layer=500)
        mf.plan({"n_layer": 40, "experts": 256, "n_ctx_train": 262144}, CARD, est)
        self.assertLessEqual(len(est.calls), 12)


class MeasuredRunTests(unittest.TestCase):
    def test_verdict(self):
        ok, problems = mf.verdict({"vram_mib": 12000, "shared_mib": 20, "card_used_mib": 13000}, 16000)
        self.assertTrue(ok)
        self.assertEqual(problems, [])
        ok, problems = mf.verdict({"vram_mib": 14000, "shared_mib": 20, "card_used_mib": 15000}, 16000)
        self.assertFalse(ok)
        self.assertIn("1000 MiB VRAM left free", problems[0])
        self.assertEqual(mf.verdict({"error": "llama-server stopped during load (exit 1)"}, 16000)[0], False)
        self.assertIsNone(mf.verdict({"tok_s": 40.0}, 16000)[0])   # no GPU counters: cannot judge, not a pass

    def test_cpu_part_in_shared_memory_is_not_a_spill(self):
        # Measured 2026-11-28, coder with --n-cpu-moe 24: 11776 MiB shared, of which llama.cpp put 11526 MiB there on purpose.
        run = {"vram_mib": 11337, "shared_mib": 11776, "card_used_mib": 14000}
        ok, problems = mf.verdict(run, 16304, host_est_mib=11526)
        self.assertTrue(ok, problems)
        self.assertEqual(run["spill_mib"], 250)
        run = {"vram_mib": 15000, "shared_mib": 3000, "card_used_mib": 14000}   # a model that should be all on the GPU
        ok, problems = mf.verdict(run, 16304, host_est_mib=300)
        self.assertFalse(ok)
        self.assertIn("2700 MiB more shared GPU memory than the CPU part needs (spill)", problems[0])

    def test_low_ram_is_a_warning(self):
        run = {"vram_mib": 9000, "shared_mib": 0, "card_used_mib": 12000, "ram_free_mib": 400}
        ok, _ = mf.verdict(run, 16000)
        self.assertTrue(ok)
        self.assertIn("RAM is nearly full", run["warnings"][0])

    def test_free_vram_comes_from_the_windows_counters_when_the_card_is_known(self):
        devices = [{"id": "Vulkan0", "name": "AMD Radeon RX 9070 XT", "total_mib": 16304, "free_mib": 15427},
                   {"id": "Vulkan1", "name": "Other GPU", "total_mib": 8000, "free_mib": 7000}]
        cards = [{"name": "AMD Radeon RX 9070 XT", "total_mib": 16304, "luid": "luid_0x00000000_0x00011DDD_phys_0"}]
        sample = {"adapter_dedicated": {"luid_0x00000000_0x00011DDD_phys_0": 3223}}
        fixed = mf.real_free(devices, sample, cards)
        self.assertEqual((fixed[0]["free_mib"], fixed[0]["free_reported_mib"], fixed[0]["used_mib"]), (13081, 15427, 3223))
        self.assertEqual(fixed[1], devices[1])                       # no counter for this one: llama.cpp's number stays
        self.assertEqual(devices[0]["free_mib"], 15427)              # the input list is not changed

    def test_gpu_use_reads_the_model_process_and_its_card(self):
        sample = {
            "proc_dedicated": {"pid_42_luid_0x0_0xD1E3_phys_0": 12000, "pid_42_luid_0x0_0xAAAA_phys_0": 3, "pid_7_luid_0x0_0xD1E3_phys_0": 900},
            "proc_shared": {"pid_42_luid_0x0_0xD1E3_phys_0": 30, "pid_7_luid_0x0_0xD1E3_phys_0": 500},
            "adapter_dedicated": {"luid_0x0_0xD1E3_phys_0": 12950, "luid_0x0_0xAAAA_phys_0": 100},
            "adapter_shared": {"luid_0x0_0xD1E3_phys_0": 600},
        }
        use = mf.gpu_use(sample, 42)
        self.assertEqual((use["vram_mib"], use["shared_mib"], use["card_used_mib"]), (12003, 30, 12950))
        self.assertEqual(use["card"], "luid_0x0_0xD1E3_phys_0")
        self.assertEqual(mf.gpu_use(sample, 99), {})

    def test_server_command(self):
        argv = mf.server_argv("llama-server.exe", 9001, "m.gguf", {"ngl": 99, "n_cpu_moe": 22, "ctx": 32768},
                              [("-fa", "on"), ("--jinja", None), ("--mmproj", '"C:/a b/p.gguf"')])
        self.assertEqual(argv[:4], ["llama-server.exe", "--host", "127.0.0.1", "--port"])
        text = " ".join(argv)
        self.assertIn("-ngl 99 --n-cpu-moe 22 -c 32768 -fa on --jinja --mmproj C:/a b/p.gguf", text)

    def test_missed_target_is_tried_again_with_more_room(self):
        est = fake_est(layer=500)
        tried = []

        def measurer(fit):  # real use is 1000 MiB above the estimate (a draft head, driver overhead)
            tried.append(fit["n_cpu_moe"])
            e = est(fit["ngl"], fit["n_cpu_moe"], fit["ctx"])
            used = e["gpu"]["Vulkan0"] + 1000 + 1000  # + other programs
            return {"vram_mib": used - 1000, "shared_mib": e["host"] + 12, "card_used_mib": used, "tok_s": 40.0}

        with tempfile.TemporaryDirectory() as tmp:
            model = write_gguf(Path(tmp) / "big.gguf", {"general.architecture": "x", "x.block_count": 40, "x.expert_count": 64})
            entry = mf.fit_model(model, [("-fa", "on")], {}, CARD, do_measure=True, estimator=est, measurer=measurer)
        self.assertTrue(entry["ok"])
        self.assertEqual(entry["tries"], 2)
        self.assertGreater(tried[1], tried[0])
        self.assertGreaterEqual(entry["measured"]["vram_free_mib"], mf.TARGET_FREE_MIB)
        self.assertEqual(entry["flags"], "-b 2048 -fa on -ub 2048")   # Atlas adds -ub/-b 2048 next to --n-cpu-moe

    def tighten_run(self, second_ok):
        """Real use is 600 MiB under the estimate (measured on the RX 9070 XT: 561 and 564 MiB)."""
        est = fake_est(layer=500)
        tried = []

        def measurer(fit):
            tried.append(fit["n_cpu_moe"])
            e = est(fit["ngl"], fit["n_cpu_moe"], fit["ctx"])
            real = e["gpu"]["Vulkan0"] - 600 + (0 if second_ok or len(tried) == 1 else 900)
            return {"vram_mib": real, "shared_mib": e["host"], "card_used_mib": real + 1000, "tok_s": 60.0 + len(tried)}

        with tempfile.TemporaryDirectory() as tmp:
            model = write_gguf(Path(tmp) / "big.gguf", {"general.architecture": "x", "x.block_count": 40, "x.expert_count": 64})
            entry = mf.fit_model(model, [("-fa", "on")], {}, CARD, do_measure=True, estimator=est, measurer=measurer)
        return entry, tried

    def test_a_pass_with_spare_vram_is_tightened_and_checked_again(self):
        entry, tried = self.tighten_run(second_ok=True)
        self.assertEqual(len(tried), 2)
        self.assertLess(tried[1], tried[0])                      # fewer expert layers on the CPU
        self.assertEqual(entry["n_cpu_moe"], tried[1])
        self.assertTrue(entry["ok"])
        self.assertGreaterEqual(entry["measured"]["vram_free_mib"], mf.TARGET_FREE_MIB)
        self.assertEqual(entry["first_pass"]["args"], f"-ngl 99 --n-cpu-moe {tried[0]} -c 32768")
        self.assertEqual(entry["tries"], 2)

    def test_dense_model_gets_the_bigger_context_back_when_the_measured_run_allows_it(self):
        # The blind 256 MiB margin picks 12288. The measured run shows the estimate is exact, so 16384 fits too.
        est = fake_est(layer=291, kv_per_k=40)
        tried = []

        def measurer(fit):
            tried.append(fit["ctx"])
            real = est(fit["ngl"], 0, fit["ctx"])["gpu"]["Vulkan0"]
            return {"vram_mib": real, "shared_mib": 0, "card_used_mib": real + 1000, "tok_s": 50.0}

        with tempfile.TemporaryDirectory() as tmp:
            model = write_gguf(Path(tmp) / "dense.gguf", {"general.architecture": "x", "x.block_count": 40})
            entry = mf.fit_model(model, [("-fa", "on")], {}, CARD, do_measure=True, estimator=est, measurer=measurer)
        self.assertEqual(tried, [12288, 16384])
        self.assertEqual((entry["ngl"], entry["ctx"], entry["ok"]), (99, 16384, True))
        self.assertGreaterEqual(entry["measured"]["vram_free_mib"], mf.TARGET_FREE_MIB)

    def test_a_looser_second_plan_is_never_loaded(self):
        est = fake_est(layer=500)
        tried = []

        def measurer(fit):  # real use is 200 MiB above the estimate, the 256 MiB margin still covers it
            tried.append(fit["n_cpu_moe"])
            e = est(fit["ngl"], fit["n_cpu_moe"], fit["ctx"])
            return {"vram_mib": e["gpu"]["Vulkan0"] + 200, "shared_mib": e["host"], "card_used_mib": e["gpu"]["Vulkan0"] + 1200}

        with tempfile.TemporaryDirectory() as tmp:
            model = write_gguf(Path(tmp) / "big.gguf", {"general.architecture": "x", "x.block_count": 40, "x.expert_count": 64})
            entry = mf.fit_model(model, [("-fa", "on")], {}, CARD, do_measure=True, estimator=est, measurer=measurer)
        self.assertEqual(len(tried), 1)
        self.assertTrue(entry["ok"])
        self.assertNotIn("first_pass", entry)

    def test_a_tighter_fit_that_misses_is_not_kept(self):
        entry, tried = self.tighten_run(second_ok=False)
        self.assertEqual(len(tried), 2)
        self.assertEqual(entry["n_cpu_moe"], tried[0])           # the first, passing fit stays
        self.assertTrue(entry["ok"])
        self.assertIn("tighter_failed", entry)
        self.assertNotIn("first_pass", entry)

    def test_load_error_is_a_fail_and_is_not_tried_again(self):
        calls = []

        def measurer(fit):
            calls.append(fit)
            return {"error": "llama-server stopped during load (exit 1)"}

        with tempfile.TemporaryDirectory() as tmp:
            model = write_gguf(Path(tmp) / "m.gguf", {"general.architecture": "x", "x.block_count": 40})
            entry = mf.fit_model(model, [], {}, CARD, do_measure=True, estimator=fake_est(layer=100), measurer=measurer)
        self.assertIs(entry["ok"], False)
        self.assertEqual(len(calls), 1)

    def test_as_is_checks_the_given_flags_once(self):
        est = fake_est(layer=500)
        with tempfile.TemporaryDirectory() as tmp:
            model = write_gguf(Path(tmp) / "m.gguf", {"general.architecture": "x", "x.block_count": 40, "x.expert_count": 64})
            entry = mf.fit_model(model, [("-ub", "2048"), ("-b", "2048")], {}, CARD, do_measure=True, estimator=est, batch_rule=False,
                                 fixed={"ngl": 99, "n_cpu_moe": 30, "ctx": 32768},
                                 measurer=lambda fit: {"vram_mib": 9000, "shared_mib": 12005, "card_used_mib": 15500})
        self.assertEqual((entry["ngl"], entry["n_cpu_moe"], entry["ctx"], entry["tries"]), (99, 30, 32768, 1))
        self.assertIs(entry["ok"], False)   # only 500 MiB left: reported, not silently re-planned


class SaveAndApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.runtime = self.root / "install" / "resources" / "atlas"
        exe = self.runtime / "runtime" / "llama-vulkan" / "llama-server.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"x")

    def tearDown(self):
        self.tmp.cleanup()

    def fit(self, file="big.gguf", flags="-fa on -np 1", **more):
        return {"file": file, "ngl": 99, "n_cpu_moe": 0, "ctx": 16384, "flags": flags, "ok": True, **more}

    def test_fit_and_alias_choices_share_one_file_without_losing_each_other(self):
        gguf = self.root / "m" / "a.gguf"
        gguf.parent.mkdir()
        gguf.write_bytes(b"x")
        md.save_overrides(self.data, {"coder": str(gguf)})
        mf.save_fit(self.data, self.fit(file="Big.gguf"))
        self.assertEqual(md.load_overrides(self.data), {"coder": str(gguf)})
        self.assertIn("big.gguf", md.load_fits(self.data))
        md.save_overrides(self.data, {"mentor": str(gguf)})          # the Models screen saves again
        self.assertIn("big.gguf", md.load_fits(self.data))
        self.assertEqual(md.load_overrides(self.data), {"mentor": str(gguf)})

    def test_failed_or_broken_fits_are_not_used(self):
        mf.save_fit(self.data, self.fit(file="bad.gguf", ok=False))
        mf.save_fit(self.data, self.fit(file="odd.gguf", ctx="big"))
        mf.save_fit(self.data, self.fit(file="good.gguf"))
        self.assertEqual(list(md.load_fits(self.data)), ["good.gguf"])

    def test_signature_ignores_order_spelling_and_flags_that_use_no_memory(self):
        a = md.parse_cmd('x.exe --port ${PORT} -m "C:/my models/a.gguf" -ngl 99 --n-cpu-moe 24 -c 32768 -fa on -ctk q8_0 -ctv q8_0 '
                         "-ub 2048 -b 2048 -np 1 --jinja --load-mode none --spec-type draft-mtp")
        b = md.parse_cmd("y.exe --port ${PORT} --model b.gguf --ctx-size 8192 --gpu-layers 20 --spec-type draft-mtp --parallel 1 "
                         "--cache-type-v q8_0 --cache-type-k q8_0 --flash-attn on --batch-size 2048 --ubatch-size 2048 -t 8")
        self.assertEqual((a["model"], a["ngl"], a["n_cpu_moe"], a["ctx"]), ("C:/my models/a.gguf", 99, 24, 32768))
        self.assertEqual((b["model"], b["ngl"], b["n_cpu_moe"], b["ctx"]), ("b.gguf", 20, None, 8192))
        self.assertEqual(md.fit_signature(a["extra"], 24), md.fit_signature(b["extra"], 0))
        self.assertNotEqual(md.fit_signature(a["extra"], 24), md.fit_signature(a["extra"] + [("-kvu", None)], 24))
        # a block with CPU experts and no batch flags gets -ub/-b 2048 from Atlas: that is part of the signature
        self.assertEqual(md.fit_signature([("-fa", "on")], 5), "-b 2048 -fa on -ub 2048")
        self.assertEqual(md.fit_signature([("-fa", "on")], 0), "-fa on")

    TUNED = (
        "healthCheckTimeout: 300\n\nmodels:\n"
        '  "coder":\n'
        "    # comment stays\n"
        "    cmd: >\n"
        "      C:/llama/llama-server.exe --port ${PORT}\n"
        "      -m D:/llm/big/Big.gguf\n"
        "      -ngl 99 --n-cpu-moe 24 -c 32768 -fa on -ctk q8_0 -ctv q8_0 -ub 2048 -b 2048 -np 1 --jinja --load-mode none\n"
        "      --spec-type draft-mtp --spec-draft-n-max 6\n"
        '    aliases: ["agent"]\n'
        "    ttl: 900\n\n"
        '  "assist":\n'
        "    cmd: >\n"
        "      C:/llama/llama-server.exe --port ${PORT}\n"
        "      -m D:/llm/small/small.gguf\n"
        "      -ngl 99 -c 16384 -fa on -np 1 --jinja --load-mode none\n"
        "    ttl: 900\n\n"
        "groups:\n"
        '  "cloud":\n'
        "    swap: false\n"
    )

    def test_apply_writes_the_three_flags_and_nothing_else(self):
        sig = "--spec-draft-n-max 6 --spec-type draft-mtp -b 2048 -ctk q8_0 -ctv q8_0 -fa on -np 1 -ub 2048"
        fits = {"big.gguf": {"ngl": 99, "n_cpu_moe": 21, "ctx": 32768, "flags": sig}}
        text, applied = md.apply_fits(self.TUNED, fits)
        self.assertEqual(applied, ["coder"])
        self.assertIn("      -ngl 99 --n-cpu-moe 21 -c 32768 -fa on -ctk q8_0 -ctv q8_0 -ub 2048 -b 2048 -np 1 --jinja --load-mode none\n", text)
        self.assertEqual(text.replace("--n-cpu-moe 21", "--n-cpu-moe 24"), self.TUNED)   # every other byte is the same

    def test_apply_skips_a_block_that_runs_with_other_flags(self):
        fits = {"big.gguf": {"ngl": 99, "n_cpu_moe": 21, "ctx": 32768, "flags": "-fa on -np 1"}}   # measured without q8 KV and MTP
        text, applied = md.apply_fits(self.TUNED, fits)
        self.assertEqual((text, applied), (self.TUNED, []))

    def test_apply_can_drop_and_add_cpu_experts(self):
        fits = {"small.gguf": {"ngl": 30, "n_cpu_moe": 0, "ctx": 8192, "flags": "-fa on -np 1"}}
        text, applied = md.apply_fits(self.TUNED, fits)
        self.assertEqual(applied, ["assist"])
        self.assertIn("      -ngl 30 -c 8192 -fa on -np 1 --jinja --load-mode none\n", text)
        fits = {"small.gguf": {"ngl": 99, "n_cpu_moe": 7, "ctx": 16384, "flags": "-b 2048 -fa on -np 1 -ub 2048"}}
        text, applied = md.apply_fits(self.TUNED, fits)
        self.assertIn("      -ngl 99 --n-cpu-moe 7 -c 16384 -fa on -np 1 --jinja --load-mode none\n", text)
        self.assertIn('  "cloud":\n    swap: false\n', text)   # the groups section after the models is untouched

    def test_apply_handles_a_one_line_command_and_a_command_without_the_flags(self):
        one = 'models:\n  "a":\n    cmd: x.exe --port ${PORT} -m m/one.gguf -c 4096 -ngl 10 -fa on\n    ttl: 5\n'
        text, applied = md.apply_fits(one, {"one.gguf": {"ngl": 99, "n_cpu_moe": 0, "ctx": 8192, "flags": "-fa on"}})
        self.assertEqual(applied, ["a"])
        self.assertIn("    cmd: x.exe --port ${PORT} -m m/one.gguf -ngl 99 -c 8192 -fa on\n    ttl: 5\n", text)
        bare = 'models:\n  "b":\n    cmd: >\n      x.exe --port ${PORT}\n      -m m/two.gguf -fa on\n    ttl: 5\n'
        text, applied = md.apply_fits(bare, {"two.gguf": {"ngl": 99, "n_cpu_moe": 0, "ctx": 8192, "flags": "-fa on"}})
        self.assertIn("      -m m/two.gguf -fa on -ngl 99 -c 8192\n    ttl: 5\n", text)

    def test_generated_config_uses_the_saved_fit_at_the_next_start(self):
        tuned_model = self.data / "models" / "a.gguf"
        tuned_model.parent.mkdir(parents=True)
        tuned_model.write_bytes(b"x")
        new_model = self.data / "models" / "new-moe" / "New-MoE.gguf"
        new_model.parent.mkdir()
        new_model.write_bytes(b"x" * 60)
        cfg = self.runtime / "runtime" / "llama-swap" / "config.yaml"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(f'models:\n  "coder":\n    cmd: >\n      x.exe --port ${{PORT}} -m {md.arg(tuned_model)} -ngl 1\n    ttl: 900\n', encoding="utf-8")
        before = md.choose(self.runtime, self.data, cfg)
        self.assertNotIn("fit", before["mode"])
        mf.save_fit(self.data, {"file": "New-MoE.gguf", "ngl": 99, "n_cpu_moe": 9, "ctx": 32768, "ok": True,
                                "flags": md.fit_signature(md.effective_extra(mf.DEFAULT_EXTRA, 9), 0)})
        after = md.choose(self.runtime, self.data, cfg)
        self.assertIn("+fit", after["mode"])
        self.assertEqual(after["fit"], ["new-moe"])
        text = Path(after["config"]).read_text(encoding="utf-8")
        self.assertIn("-ngl 99 --n-cpu-moe 9 -c 32768 -fa on -np 1 --jinja --load-mode none -ub 2048 -b 2048", text)
        self.assertIn("-ngl 1", text)   # the tuned block has no fit: unchanged
        self.assertEqual(md.choose(self.runtime, self.data, cfg)["fit"], ["new-moe"])   # stable on the start after that


class CommandLineTests(unittest.TestCase):
    def test_plan_only_run_saves_the_fit_and_never_writes_the_users_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model = write_gguf(root / "models" / "big" / "Big.gguf", {"general.architecture": "x", "x.block_count": 40, "x.expert_count": 64})
            config = root / "my-config.yaml"
            config.write_text('models:\n  "coder":\n    cmd: >\n      x.exe --port ${PORT}\n'
                              f"      -m {md.arg(model)}\n      -ngl 99 --n-cpu-moe 39 -c 8192 -fa on -ub 2048 -b 2048 --jinja\n    ttl: 900\n", encoding="utf-8")
            original = config.read_bytes()
            est = fake_est(layer=500)
            out = io.StringIO()
            with mock.patch.object(mf, "llama_tools", return_value={"server": "llama-server", "fit": "llama-fit-params"}), \
                    mock.patch.object(mf, "gpu_state", return_value=CARD), \
                    mock.patch.object(mf, "estimate", side_effect=lambda exe, m, ngl, moe, ctx, extra, run=None: est(ngl, moe, ctx)), \
                    contextlib.redirect_stdout(out):
                code = mf.main(["--runtime", str(root / "rt"), "--data", str(root / "data"), "--config", str(config), "--model", "coder"])
            self.assertEqual(code, 0)
            self.assertEqual(config.read_bytes(), original)
            saved = json.loads((root / "data" / "model-map.json").read_text(encoding="utf-8"))["fit"]["big.gguf"]
            self.assertEqual((saved["ngl"], saved["ctx"], saved["ok"]), (99, 32768, None))
            self.assertEqual(saved["flags"], "-b 2048 -fa on -ub 2048")
            text = out.getvalue()
            self.assertIn('"coder" has -ngl 99 --n-cpu-moe 39 -c 8192', text)
            self.assertIn("(not written: that file is yours)", text)
            self.assertIn("not measured", text)

    def test_unknown_model_name_is_an_error_not_a_guess(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(mf, "llama_tools", return_value={"server": "s", "fit": "f"}), \
                mock.patch.object(mf, "gpu_state", return_value=CARD), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = mf.main(["--runtime", tmp, "--data", tmp, "--model", "no-such-model"])
        self.assertEqual(code, 1)
        self.assertIn("not found", out.getvalue())


if __name__ == "__main__":
    unittest.main()
