from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from health_audit import (
    DEFAULT_THRESHOLDS, INODE_METRIC, Snapshot, collect, evaluate, main,
    parse_meminfo, validate_thresholds,
)

ROOT = Path(__file__).resolve().parent
EXAMPLE = json.loads((ROOT / "sample_incident.json").read_text())
INODE_EXAMPLE = json.loads((ROOT / "sample_inode_pressure.json").read_text())


class HealthAuditTests(unittest.TestCase):
    def test_sample_incident(self):
        result = evaluate(Snapshot.from_mapping(EXAMPLE))
        self.assertEqual(result["overall"], "critical")
        self.assertEqual([v["status"] for v in result["checks"]], ["warning", "critical", "warning"])
        self.assertEqual(result["checks"][0]["value"], 1.5)

    def test_healthy(self):
        data = {**EXAMPLE, "load_1m": 0.5, "memory_available_bytes": EXAMPLE["memory_total_bytes"] // 2,
                "filesystem_used_bytes": EXAMPLE["filesystem_total_bytes"] // 2}
        self.assertEqual(evaluate(Snapshot.from_mapping(data))["overall"], "ok")

    def test_threshold_boundaries_inclusive(self):
        data = {**EXAMPLE, "load_1m": 4, "memory_total_bytes": 100, "memory_available_bytes": 20,
                "filesystem_total_bytes": 100, "filesystem_used_bytes": 90}
        self.assertEqual([v["status"] for v in evaluate(Snapshot.from_mapping(data))["checks"]],
                         ["warning", "warning", "critical"])

    def test_reject_bad_memory(self):
        with self.assertRaises(ValueError):
            Snapshot.from_mapping({**EXAMPLE, "memory_available_bytes": EXAMPLE["memory_total_bytes"] + 1})

    def test_reject_bad_cpu_count_and_nan(self):
        for updates in ({"logical_cpus": 0}, {"logical_cpus": True}, {"load_1m": float("nan")}):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                Snapshot.from_mapping({**EXAMPLE, **updates})

    def test_reject_extra_identifiers(self):
        with self.assertRaises(ValueError):
            Snapshot.from_mapping({**EXAMPLE, "hostname": "not-a-metric"})

    def test_parse_meminfo(self):
        self.assertEqual(parse_meminfo("MemTotal: 1000 kB\nMemFree: 200 kB\nMemAvailable: 400 kB\n"),
                         (1024000, 409600))

    def test_missing_memavailable_not_guessed(self):
        with self.assertRaises(ValueError):
            parse_meminfo("MemTotal: 1000 kB\nMemFree: 200 kB\n")

    def test_threshold_validation(self):
        with self.assertRaises(ValueError):
            validate_thresholds({**DEFAULT_THRESHOLDS, "memory_busy_percent": {"warning": 95, "critical": 90}})

    def test_custom_thresholds(self):
        limits = {**DEFAULT_THRESHOLDS, "load_per_cpu": {"warning": 2, "critical": 3}}
        self.assertEqual(evaluate(Snapshot.from_mapping(EXAMPLE), limits)["checks"][0]["status"], "ok")

    def test_cli_example(self):
        result = subprocess.run([sys.executable, str(ROOT / "health_audit.py"), "--snapshot",
                                 str(ROOT / "sample_incident.json")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, (ROOT / "example_report.json").read_text(encoding="utf-8"))

    def test_cli_invalid_input(self):
        with tempfile.TemporaryDirectory() as folder:
            bad = Path(folder) / "bad.json"
            bad.write_text('{"load_1m": -1}', encoding="utf-8")
            result = subprocess.run([sys.executable, str(ROOT / "health_audit.py"), "--snapshot", str(bad)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn(str(bad), result.stderr)


class InodePressureTests(unittest.TestCase):
    def test_inode_pressure_with_ample_byte_capacity(self):
        report = evaluate(Snapshot.from_mapping(INODE_EXAMPLE))
        self.assertEqual(report["overall"], "critical")
        self.assertEqual([c["status"] for c in report["checks"]], ["ok", "ok", "ok", "critical"])
        self.assertEqual(report["checks"][2]["value"], 12.0)
        self.assertEqual(report["checks"][3]["metric"], INODE_METRIC)
        self.assertEqual(report["checks"][3]["value"], 99.8)

    def test_inode_warning_boundary_is_inclusive(self):
        data = {**INODE_EXAMPLE, "filesystem_free_inodes": 2000}
        report = evaluate(Snapshot.from_mapping(data))
        self.assertEqual(report["overall"], "warning")
        self.assertEqual(report["checks"][-1]["value"], 80.0)

    def test_no_free_inodes_is_critical(self):
        data = {**INODE_EXAMPLE, "filesystem_free_inodes": 0}
        report = evaluate(Snapshot.from_mapping(data))
        self.assertEqual(report["checks"][-1]["value"], 100.0)
        self.assertEqual(report["overall"], "critical")

    def test_rejects_partial_and_invalid_inode_counts(self):
        for data in (
            {**EXAMPLE, "filesystem_free_inodes": 12},
            {**EXAMPLE, "filesystem_total_inodes": 100},
            {**INODE_EXAMPLE, "filesystem_total_inodes": 0},
            {**INODE_EXAMPLE, "filesystem_total_inodes": True},
            {**INODE_EXAMPLE, "filesystem_free_inodes": -1},
            {**INODE_EXAMPLE, "filesystem_free_inodes": 10001},
            {**INODE_EXAMPLE, "filesystem_free_inodes": None},
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                Snapshot.from_mapping(data)

    def test_legacy_thresholds_use_default_inode_limits(self):
        thresholds = {k: v for k, v in DEFAULT_THRESHOLDS.items() if k != INODE_METRIC}
        report = evaluate(Snapshot.from_mapping(INODE_EXAMPLE), thresholds)
        self.assertEqual(report["checks"][-1]["warning_at"], 80)
        self.assertEqual(report["checks"][-1]["critical_at"], 90)

    def test_custom_inode_thresholds(self):
        thresholds = {**DEFAULT_THRESHOLDS, INODE_METRIC: {"warning": 95, "critical": 100}}
        report = evaluate(Snapshot.from_mapping(INODE_EXAMPLE), thresholds)
        self.assertEqual(report["overall"], "warning")

    def test_live_collection_uses_filesystem_counters(self):
        for inode_total, inode_free, expected in (
            (10000, 20, (10000, 20)),
            (10000, 0, (10000, 0)),
            (0, 0, (None, None)),
            (100, 101, (None, None)),
        ):
            disk = SimpleNamespace(f_blocks=1000, f_bfree=880, f_frsize=4096,
                                   f_files=inode_total, f_ffree=inode_free)
            with (
                self.subTest(inode_total=inode_total, inode_free=inode_free),
                patch("health_audit.sys.platform", "linux"),
                patch("health_audit.Path.read_text", return_value="MemTotal: 1000 kB\nMemAvailable: 750 kB\n"),
                patch("health_audit.os.cpu_count", return_value=4),
                patch("health_audit.os.getloadavg", return_value=(0.4, 0.0, 0.0), create=True),
                patch("health_audit.os.statvfs", return_value=disk, create=True) as statvfs,
            ):
                snapshot = collect(Path("/"))
                statvfs.assert_called_once_with(Path("/"))
                self.assertEqual(snapshot.filesystem_total_bytes, 4096000)
                self.assertEqual(snapshot.filesystem_used_bytes, 491520)
                self.assertEqual((snapshot.filesystem_total_inodes, snapshot.filesystem_free_inodes), expected)

    def test_live_output_names_unavailable_inode_data(self):
        output = io.StringIO()
        snapshot = Snapshot.from_mapping(EXAMPLE)
        with patch("health_audit.collect", return_value=snapshot), redirect_stdout(output):
            self.assertEqual(main(["--collect"]), 1)
        report = json.loads(output.getvalue())
        self.assertEqual(report["unavailable_metrics"], [INODE_METRIC])
        self.assertEqual(len(report["checks"]), 3)

    def test_cli_reproduces_inode_report(self):
        result = subprocess.run([sys.executable, str(ROOT / "health_audit.py"), "--snapshot",
                                 str(ROOT / "sample_inode_pressure.json")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, (ROOT / "example_inode_report.json").read_text(encoding="utf-8"))

    def test_cli_returns_healthy_after_simulated_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            recovered = Path(folder) / "recovered.json"
            data = {**INODE_EXAMPLE, "filesystem_free_inodes": 3000}
            recovered.write_text(json.dumps(data), encoding="utf-8")
            result = subprocess.run([sys.executable, str(ROOT / "health_audit.py"), "--snapshot", str(recovered)],
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        report = json.loads(result.stdout)
        self.assertEqual(report["overall"], "ok")
        self.assertEqual(report["checks"][2]["value"], 12.0)
        self.assertEqual(report["checks"][3]["value"], 70.0)


if __name__ == "__main__":
    unittest.main()
