import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from health_audit import DEFAULT_THRESHOLDS, Snapshot, evaluate, parse_meminfo, validate_thresholds

ROOT = Path(__file__).resolve().parent
EXAMPLE = json.loads((ROOT / "sample_incident.json").read_text())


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
        self.assertEqual(json.loads(result.stdout)["overall"], "critical")

    def test_cli_invalid_input(self):
        with tempfile.TemporaryDirectory() as folder:
            bad = Path(folder) / "bad.json"
            bad.write_text('{"load_1m": -1}', encoding="utf-8")
            result = subprocess.run([sys.executable, str(ROOT / "health_audit.py"), "--snapshot", str(bad)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn(str(bad), result.stderr)


if __name__ == "__main__":
    unittest.main()
