"""Synthetic counter tests and disposable cgroup-file simulations."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import cpu_windows as cpu


HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "sample_cpu_windows.json"


def cli(*args):
    return subprocess.run(
        [sys.executable, str(HERE / "cpu_windows.py"), *args],
        capture_output=True, text=True, timeout=10,
    )


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.rows = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def test_bursty_and_smooth_have_equal_averages(self):
        first, second = cpu.compare(self.rows)
        self.assertEqual(first, {
            "elapsed_usec": 10_000_000, "limit_cpus": 0.5, "average_cpus": 0.25,
            "periods": 100, "throttles": 20,
        })
        self.assertEqual(second, {**first, "throttles": 0})

    def test_elapsed_time_and_multi_cpu_limit(self):
        a, b = self.rows[:2]
        a["cpu.max"] = b["cpu.max"] = "200000 100000"
        b.update(at_usec=2_000_000, nr_periods=820, nr_throttled=42)
        window, = cpu.compare([a, b])
        self.assertEqual(window["average_cpus"], 1.25)
        self.assertEqual(window["limit_cpus"], 2)

    def test_unlimited_idle_group_with_old_throttles(self):
        a = {**self.rows[0], "cpu.max": "max 100000"}
        b = {**a, "at_usec": 1_000_000}
        window, = cpu.compare([a, b])
        self.assertIsNone(window["limit_cpus"])
        self.assertEqual((window["periods"], window["throttles"]), (0, 0))
        with self.assertRaisesRegex(cpu.SampleError, "max quota"):
            cpu.compare([a, {**b, "nr_throttled": 43}])

    def test_rejects_counter_resets(self):
        a, b = self.rows[:2]
        for key in cpu.COUNTERS:
            with self.subTest(key=key), self.assertRaisesRegex(cpu.SampleError, "decreased"):
                cpu.compare([a, {**b, key: a[key] - 1}])

    def test_rejects_missing_extra_and_bad_fields(self):
        a, b = self.rows[:2]
        for bad in [None, {}, {**b, "tag": 1}, {k: v for k, v in b.items() if k != "nr_periods"}]:
            with self.assertRaises(cpu.SampleError):
                cpu.compare([a, bad])
        for value in (False, -1, "2", 1.5, 2**64, None):
            with self.assertRaises(cpu.SampleError):
                cpu.compare([a, {**b, "usage_usec": value}])

    def test_needs_two_ordered_samples(self):
        a, b = self.rows[:2]
        for series in (None, [], [a], [a, a], [b, a]):
            with self.assertRaises(cpu.SampleError):
                cpu.compare(series)

    def test_refuses_changed_quota_or_period_even_if_ratio_matches(self):
        a, b = self.rows[:2]
        for limit in ("100000 100000", "25000 50000", "max 100000"):
            with self.assertRaisesRegex(cpu.SampleError, "changed"):
                cpu.compare([a, {**b, "cpu.max": limit}])

    def test_rejects_malformed_limits(self):
        for limit in (None, "50000", "max 0", "0 123", "one 100", "-1 100", "2_0 10", "1 2 3"):
            with self.assertRaises(cpu.SampleError):
                cpu.parse_limit(limit)

    def test_cli_output_and_exit_match_the_guide(self):
        run = cli("--snapshot", FIXTURE)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(run.stderr, "")
        self.assertIn(run.stdout, (HERE / "README.md").read_text(encoding="utf-8"))
        self.assertEqual(run.stdout.splitlines()[-1].split()[-1], "NO_INCREASE")

    def test_quiet_window_ignores_past_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "replay.json"
            path.write_text(json.dumps(self.rows[1:]), encoding="utf-8")
            run = cli("--snapshot", path)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("NO_INCREASE", run.stdout)
            self.assertNotIn("REVIEW", run.stdout)

    def test_invalid_last_sample_never_prints_partial_report_or_private_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fictional-location.json"
            self.rows[-1]["usage_usec"] = 0
            for text in (json.dumps(self.rows), '{"x":1,"x":2}', "fictional-content"):
                path.write_text(text, encoding="utf-8")
                run = cli("--snapshot", path)
                self.assertEqual(run.returncode, 2)
                self.assertEqual(run.stdout, "")
                self.assertNotIn("fictional", run.stderr)
                self.assertNotIn("Traceback", run.stderr)


class LocalReadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "demo"
        self.root.mkdir()
        (self.root / "cpu.max").write_text("50000 100000\n", encoding="ascii")
        self.stats = self.root / "cpu.stat"
        self.stats.write_text("usage_usec 10\nuser_usec 9\nnr_periods 3\nnr_throttled 1\n")

    def test_two_file_reads_use_actual_elapsed_time_and_ignore_extra_keys(self):
        def advance(seconds):
            self.assertEqual(seconds, 2)
            self.stats.write_text("nr_throttled 3\nnr_periods 28\nusage_usec 1000010\n")

        with patch.object(cpu.time, "sleep", advance), patch.object(
            cpu.time, "monotonic_ns", side_effect=[2_000, 2_500_002_000]
        ):
            window, = cpu.compare(cpu.collect(self.root))
        self.assertEqual(window["elapsed_usec"], 2_500_000)
        self.assertEqual(window["average_cpus"], 0.4)
        self.assertEqual(window["throttles"], 2)

    def test_changed_directory_rejected_even_if_counters_look_valid(self):
        def replace(_seconds):
            old = self.root.rename(self.root.with_name("older"))
            self.root.mkdir()
            for path in old.iterdir():
                (self.root / path.name).write_bytes(path.read_bytes())

        with patch.object(cpu.time, "sleep", replace), self.assertRaisesRegex(cpu.SampleError, "directory"):
            cpu.collect(self.root)

    def test_unavailable_or_ambiguous_counters_do_not_become_zero(self):
        self.stats.write_text("usage_usec 10\n")
        row = cpu.read_sample(self.root)
        with self.assertRaisesRegex(cpu.SampleError, "controller"):
            cpu.compare([row, row])
        for text in ("nr_periods 1\nnr_periods 2", "usage_usec x", "nr_throttled"):
            self.stats.write_text(text)
            with self.assertRaises(cpu.SampleError):
                cpu.read_sample(self.root)

    def test_missing_file_does_not_leak_path(self):
        self.stats.unlink()
        run = cli("--cgroup", self.root)
        self.assertEqual(run.returncode, 2)
        self.assertNotIn(str(self.root), run.stderr)
        self.assertEqual(run.stdout, "")


if __name__ == "__main__":
    unittest.main()
